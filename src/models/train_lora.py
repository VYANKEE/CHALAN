"""
LoRA fine-tuning of LayoutLMv3 for invoice/receipt field extraction.

WHAT: fine-tunes microsoft/layoutlmv3-base (133M params, pretrained on
images + text, with no knowledge of CORD or invoices) on receipts/invoices so
it performs well on the field-extraction task (vendor / GSTIN / invoice no. /
date / items / total).

WHY LoRA (not a full fine-tune): on 6 GB of VRAM, 133M params + Adam
optimizer states (~2-3x the memory of the params) + activations do not fit
if EVERY weight is trained. LoRA trains only small rank-r matrices next to
the query/value attention weights while the base model stays FROZEN.
Benefits: (a) fits in VRAM, (b) checkpoints are a few MB instead of the full
~500 MB model, (c) less catastrophic forgetting of the base model's general
knowledge.

WHY the HF Trainer (not a hand-written PyTorch loop): writing mixed precision,
gradient accumulation and checkpointing by hand is bug-prone. The Trainer
handles them in a battle-tested way, leaving the focus on the LoRA config
and evaluation.

DATA MODES: --data selects CORD-only (61 classes) or combined CORD +
synthetic Indian invoices (75 classes, adding new fields such as vendor /
GSTIN / invoice no. / date). The default is "combined". The CORD-only run is
already saved in models/lora_cord_v1 (86.8% exact match / 88.1% ANLS) and is
never overwritten: the combined run writes to its own output_dir
(models/lora_combined_v1), so the two can be compared like-for-like and the
before/after result is recorded honestly.
"""
import argparse
import sys
import time

import numpy as np
import torch
from PIL import Image
from transformers import AutoModelForTokenClassification, Trainer, TrainingArguments
from peft import LoraConfig, TaskType, get_peft_model

sys.path.insert(0, "src/data")
sys.path.insert(0, "src/evaluation")
from cord_torch_dataset import CordDataset, CombinedDataset, ID2LABEL, LABEL2ID, PROCESSOR
from load_cord import LABELS, load_split as load_cord_split
from load_synthetic import load_split as load_synthetic_split
from metrics import bio_tags_to_fields, evaluate_fields

MODEL_NAME = "microsoft/layoutlmv3-base"


def build_model():
    print(f"Loading base model (pretrained, {len(LABELS)} labels, "
          f"no prior knowledge of invoices)...")
    model = AutoModelForTokenClassification.from_pretrained(
        MODEL_NAME, num_labels=len(LABELS), id2label=ID2LABEL, label2id=LABEL2ID,
    )

    # query/value: the standard LoRA choice (as in the original LoRA paper);
    # a low-rank adapter on query and value is enough, there is no need to
    # train every attention weight.
    # classifier: this head is brand new, so it goes in modules_to_save (not
    # target_modules) and is trained fully rather than through LoRA.
    lora_config = LoraConfig(
        task_type=TaskType.TOKEN_CLS,
        r=8,
        lora_alpha=16,
        lora_dropout=0.1,
        target_modules=["query", "value"],
        modules_to_save=["classifier"],
    )
    model = get_peft_model(model, lora_config)
    model.print_trainable_parameters()
    return model


def compute_metrics(eval_pred):
    # This is only a quick sanity signal during TRAINING (token-level
    # accuracy, ignoring -100 labels). The reported number is the field-level
    # ANLS / exact match computed separately by run_field_evaluation() after
    # training, which is directly comparable with Baselines A and B.
    logits, labels = eval_pred
    preds = np.argmax(logits, axis=-1)
    mask = labels != -100
    correct = (preds == labels) & mask
    accuracy = correct.sum() / max(mask.sum(), 1)
    return {"token_accuracy": float(accuracy)}


def run_field_evaluation(model, device, split="dev", data="combined"):
    """
    Same methodology as baseline_pretrained.py: get word-level predictions,
    rebuild fields from the BIO tags and compare them with evaluate_fields().
    With data="combined", evaluation runs on both the CORD and synthetic
    dev/test examples, so the new fields (vendor / GSTIN / invoice no. / date)
    also get an honest number.
    """
    model.eval()
    if data == "combined":
        examples = load_cord_split(split) + load_synthetic_split(split)
    elif data == "synthetic":
        examples = load_synthetic_split(split)
    else:
        examples = load_cord_split(split)
    all_pred, all_true = {}, {}

    for ex in examples:
        image = Image.open(ex["image_path"]).convert("RGB")
        words = ex["words"]
        boxes = ex["bboxes"]

        encoding = PROCESSOR(
            image, words, boxes=boxes, truncation=True,
            padding="max_length", max_length=320, return_tensors="pt",
        )
        word_ids = encoding.word_ids(batch_index=0)
        encoding = {k: v.to(device) for k, v in encoding.items()}

        with torch.no_grad():
            outputs = model(**encoding)
        predictions = outputs.logits.argmax(-1).squeeze().tolist()

        pred_tags, prev_word_id = [], None
        for idx, word_id in enumerate(word_ids):
            if word_id is None:
                continue
            if word_id != prev_word_id:
                pred_tags.append(ID2LABEL[predictions[idx]])
                prev_word_id = word_id

        words_truncated = words[:len(pred_tags)]
        pred_fields = bio_tags_to_fields(words_truncated, pred_tags)
        true_fields = bio_tags_to_fields(ex["words"], ex["ner_tags"])

        for field, values in true_fields.items():
            all_true.setdefault(field, []).extend(values)
            got = pred_fields.get(field, [])
            padded = got[:len(values)] + [""] * max(0, len(values) - len(got))
            all_pred.setdefault(field, []).extend(padded)

    return evaluate_fields(all_pred, all_true)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--trial", action="store_true",
                         help="50 train / 20 dev examples, 2 epochs - a quick bug-check run")
    parser.add_argument("--epochs", type=int, default=20)
    parser.add_argument("--data", choices=["cord", "combined"], default="combined",
                         help="cord = Phase 4 (800 CORD receipts, 61 classes actually used). "
                              "combined = Phase 5 (CORD + synthetic Indian invoices, 75 classes).")
    args = parser.parse_args()

    device = "cuda" if torch.cuda.is_available() else "cpu"
    print(f"Device: {device}")
    print(f"Data mode: {args.data}")

    model = build_model()
    model = model.to(device)

    DatasetCls = CombinedDataset if args.data == "combined" else CordDataset
    train_ds = DatasetCls("train")
    dev_ds = DatasetCls("dev")

    output_dir_base = f"models/lora_{args.data}_v1"

    if args.trial:
        print("\n*** TRIAL MODE: 50 train / 20 dev, 2 epochs ***\n")
        from torch.utils.data import Subset
        train_ds = Subset(train_ds, range(min(50, len(train_ds))))
        dev_ds = Subset(dev_ds, range(min(20, len(dev_ds))))
        epochs = 2
        output_dir = output_dir_base + "_trial"
    else:
        epochs = args.epochs
        output_dir = output_dir_base

    # 6GB VRAM budget: batch_size=1 (per step) + grad accumulation=8 =>
    # effective batch 8. gradient_checkpointing is NOT supported by
    # LayoutLMv3ForTokenClassification in this transformers version (checked
    # source - no _supports_gradient_checkpointing flag), so max_length was
    # reduced from 512 to 320 (verified with scripts/check_token_lengths.py:
    # train max 296 tokens, dev max 153, test max 175 - 320 covers all).
    training_args = TrainingArguments(
        output_dir=output_dir,
        per_device_train_batch_size=1,
        per_device_eval_batch_size=2,
        gradient_accumulation_steps=8,
        num_train_epochs=epochs,
        learning_rate=1e-4,       # higher than a full fine-tune (2e-5) because far fewer params are trained
        bf16=True,   # not fp16: the trial run hit grad_norm=nan (fp16's narrow dynamic range let the
                     # fresh classifier head's large-ish logits overflow). bf16 has the same exponent
                     # range as fp32 (natively supported on the RTX 4050 / Ada Lovelace), so training
                     # is more stable at roughly the same VRAM cost as fp16.
        eval_strategy="epoch",
        save_strategy="epoch",
        save_total_limit=2,
        load_best_model_at_end=True,
        metric_for_best_model="token_accuracy",
        logging_steps=10,
        dataloader_num_workers=0,   # multiprocessing DataLoader has pickling issues on Windows
        remove_unused_columns=False,
        report_to="none",
    )

    trainer = Trainer(
        model=model,
        args=training_args,
        train_dataset=train_ds,
        eval_dataset=dev_ds,
        compute_metrics=compute_metrics,
    )

    print("\nStarting training...\n")
    start = time.time()
    trainer.train()
    print(f"\nTraining complete: {time.time() - start:.0f}s")

    print("\nSaving adapter...")
    model.save_pretrained(output_dir)
    print(f"Saved to {output_dir}")

    if not args.trial:
        print(f"\nField-level evaluation (dev set, data={args.data}, same methodology as Baselines A/B)...")
        result = run_field_evaluation(model, device, split="dev", data=args.data)
        print("\n" + "=" * 50)
        print("LORA FINE-TUNED RESULT:")
        print("=" * 50)
        print("Overall:", result["overall"])
        print("\nAll fields:")
        for field, scores in sorted(result["per_field"].items(), key=lambda x: -x[1]["count"]):
            print(f"  {field}: {scores}")


if __name__ == "__main__":
    main()
