"""
ONNX export + INT8 dynamic quantization + latency/accuracy trade-off.

WHAT: turns models/lora_combined_v1 (a LoRA adapter) into a deployable format:
(1) MERGE the LoRA weights into the base model (PeftModel.merge_and_unload),
removing the PEFT wrapper and leaving a standard HF model. (2) Export to ONNX
(torch.onnx.export, traced graph -- the standard, well-proven route for this
HF model family; no heavyweight extra library such as optimum, just onnx +
onnxruntime). (3) Apply dynamic INT8 quantization with
onnxruntime.quantization (weights in INT8, activations quantized dynamically
at runtime -- no calibration dataset needed; the simplest scheme).

WHY: (a) PyTorch + the PEFT wrapper + CUDA is a heavy dependency for a
production server and needs a GPU. ONNX Runtime runs on CPU, is lightweight
and is cheaper than a cloud GPU instance. (b) INT8 makes the model ~4x
smaller (most of it is linear-layer weights), and INT8 matmul on CPU is often
faster than FP32 (x86 VNNI instructions), so latency can stay acceptable even
on a cheap CPU-only server.

METHODOLOGY: latency and accuracy are both measured on the TEST SET (CORD test
+ synthetic test -- the same genuinely held-out set used for calibration)
across 4 backends: PyTorch fp32 GPU, PyTorch fp32 CPU, ONNX fp32 CPU and
ONNX INT8 CPU. Each backend gets its own latency and accuracy, so "how much
faster did quantization make it, and how much accuracy did it cost" are
answered separately instead of being hidden in one number.

This fp32-GPU vs INT8-CPU table mirrors a real deployment decision for
invoice-automation systems: GPU inference is costly, and if INT8 on CPU gives
acceptable accuracy and latency, the per-document cost drops sharply.
"""
import os
import sys
import time

import numpy as np
import torch
from PIL import Image
from peft import PeftModel
from transformers import AutoModelForTokenClassification

sys.path.insert(0, "src/data")
sys.path.insert(0, "src/evaluation")
from cord_torch_dataset import ID2LABEL, LABEL2ID, PROCESSOR
from load_cord import LABELS, load_split as load_cord_split
from load_synthetic import load_split as load_synthetic_split
from train_lora import MODEL_NAME
from metrics import bio_tags_to_fields, evaluate_fields

ADAPTER_DIR = "models/lora_combined_v1"
MERGED_DIR = "models/merged_fp32"
ONNX_DIR = "models/onnx"
ONNX_FP32_PATH = os.path.join(ONNX_DIR, "model_fp32.onnx")
ONNX_INT8_PATH = os.path.join(ONNX_DIR, "model_int8.onnx")
MAX_LENGTH = 320
WARMUP = 3


class _LogitsWrapper(torch.nn.Module):
    """torch.onnx.export expects a plain nn.Module whose forward takes
    positional tensors and returns a tensor. The HF model returns a
    dict/ModelOutput, hence this thin wrapper."""

    def __init__(self, model):
        super().__init__()
        self.model = model

    def forward(self, input_ids, attention_mask, bbox, pixel_values):
        return self.model(
            input_ids=input_ids, attention_mask=attention_mask,
            bbox=bbox, pixel_values=pixel_values,
        ).logits


def merge_lora():
    print(f"Loading base model + adapter ({ADAPTER_DIR}) and merging LoRA weights...")
    base = AutoModelForTokenClassification.from_pretrained(
        MODEL_NAME, num_labels=len(LABELS), id2label=ID2LABEL, label2id=LABEL2ID,
    )
    peft_model = PeftModel.from_pretrained(base, ADAPTER_DIR)
    merged = peft_model.merge_and_unload()
    merged.eval()
    os.makedirs(MERGED_DIR, exist_ok=True)
    merged.save_pretrained(MERGED_DIR)
    PROCESSOR.save_pretrained(MERGED_DIR)
    print(f"Merged (LoRA-folded) fp32 model saved: {MERGED_DIR}")
    return merged


def load_test_examples():
    return load_cord_split("test") + load_synthetic_split("test")


def prepare_encoding(ex):
    image = Image.open(ex["image_path"]).convert("RGB")
    encoding = PROCESSOR(
        image, ex["words"], boxes=ex["bboxes"], truncation=True,
        padding="max_length", max_length=MAX_LENGTH, return_tensors="pt",
    )
    word_ids = encoding.word_ids(batch_index=0)
    return encoding, word_ids


def export_onnx(merged_model):
    print("\nExporting to ONNX (torch.onnx.export, traced graph)...")
    os.makedirs(ONNX_DIR, exist_ok=True)
    examples = load_test_examples()
    encoding, _ = prepare_encoding(examples[0])

    wrapped = _LogitsWrapper(merged_model)
    wrapped.eval()

    torch.onnx.export(
        wrapped,
        (encoding["input_ids"], encoding["attention_mask"], encoding["bbox"], encoding["pixel_values"]),
        ONNX_FP32_PATH,
        input_names=["input_ids", "attention_mask", "bbox", "pixel_values"],
        output_names=["logits"],
        dynamic_axes={
            "input_ids": {0: "batch", 1: "sequence"},
            "attention_mask": {0: "batch", 1: "sequence"},
            "bbox": {0: "batch", 1: "sequence"},
            "pixel_values": {0: "batch"},
            "logits": {0: "batch", 1: "sequence"},
        },
        opset_version=14,
        do_constant_folding=True,
    )
    print(f"ONNX fp32 model saved: {ONNX_FP32_PATH}")

    print("\nSanity-checking with ONNX Runtime (one example, compared against the "
          "PyTorch logits to confirm the export is correct)...")
    import onnxruntime as ort
    sess = ort.InferenceSession(ONNX_FP32_PATH, providers=["CPUExecutionProvider"])
    feed = {name: encoding[name].numpy() for name in ["input_ids", "attention_mask", "bbox", "pixel_values"]}
    onnx_logits = sess.run(None, feed)[0]

    with torch.no_grad():
        torch_logits = wrapped(
            encoding["input_ids"], encoding["attention_mask"], encoding["bbox"], encoding["pixel_values"],
        ).numpy()

    max_diff = float(np.abs(onnx_logits - torch_logits).max())
    print(f"  Max abs logit difference (ONNX vs PyTorch, same input): {max_diff:.6f}")
    if max_diff > 0.01:
        print("  WARNING: difference is larger than expected (>0.01) - export might have an issue. "
              "Proceeding anyway, check the accuracy numbers in the final table carefully.")
    else:
        print("  Looks good - export is numerically consistent with PyTorch.")


def quantize_int8():
    from onnxruntime.quantization import quantize_dynamic, QuantType
    print("\nRunning dynamic INT8 quantization (weights in INT8, activations "
          "quantized dynamically at runtime - no calibration dataset needed)...")
    quantize_dynamic(
        model_input=ONNX_FP32_PATH,
        model_output=ONNX_INT8_PATH,
        weight_type=QuantType.QInt8,
    )
    print(f"ONNX INT8 model saved: {ONNX_INT8_PATH}")


def decode_and_score(logits, word_ids, ex, all_pred, all_true):
    preds = logits.argmax(-1)
    pred_tags, prev_word_id = [], None
    for idx, word_id in enumerate(word_ids):
        if word_id is None:
            continue
        if word_id != prev_word_id:
            pred_tags.append(ID2LABEL[int(preds[idx])])
            prev_word_id = word_id
    words_truncated = ex["words"][:len(pred_tags)]
    pred_fields = bio_tags_to_fields(words_truncated, pred_tags)
    true_fields = bio_tags_to_fields(ex["words"], ex["ner_tags"])
    for field, values in true_fields.items():
        all_true.setdefault(field, []).extend(values)
        got = pred_fields.get(field, [])
        padded = got[:len(values)] + [""] * max(0, len(values) - len(got))
        all_pred.setdefault(field, []).extend(padded)


def benchmark(name, predict_fn, examples, warmup=WARMUP):
    all_pred, all_true = {}, {}
    latencies = []
    for i, ex in enumerate(examples):
        encoding, word_ids = prepare_encoding(ex)
        start = time.perf_counter()
        logits = predict_fn(encoding)
        elapsed = time.perf_counter() - start
        if i >= warmup:
            latencies.append(elapsed)
        decode_and_score(logits, word_ids, ex, all_pred, all_true)

    result = evaluate_fields(all_pred, all_true)
    avg_ms = 1000.0 * sum(latencies) / len(latencies) if latencies else float("nan")
    return {
        "name": name,
        "avg_latency_ms": avg_ms,
        "exact_match": result["overall"]["exact_match"],
        "anls": result["overall"]["anls"],
    }


def pytorch_predict_fn(model, device):
    def predict(encoding):
        enc = {k: v.to(device) for k, v in encoding.items()}
        with torch.no_grad():
            out = model(
                input_ids=enc["input_ids"], attention_mask=enc["attention_mask"],
                bbox=enc["bbox"], pixel_values=enc["pixel_values"],
            )
        return out.logits.squeeze(0).cpu().numpy()
    return predict


def onnx_predict_fn(session):
    def predict(encoding):
        feed = {name: encoding[name].numpy() for name in ["input_ids", "attention_mask", "bbox", "pixel_values"]}
        logits = session.run(None, feed)[0]
        return logits[0]
    return predict


def get_size_mb(path):
    if os.path.isdir(path):
        total = 0
        for root, _, files in os.walk(path):
            for f in files:
                total += os.path.getsize(os.path.join(root, f))
        return total / 1e6
    total = os.path.getsize(path)
    # Large ONNX weights are sometimes stored as "external data" in a separate
    # file (torch's dynamo exporter does this automatically for big models).
    # In that case the .onnx file alone looks tiny and misleading (verified
    # 2026-09-29: model_fp32.onnx showed 1.8 MB while the real weights were in
    # model_fp32.onnx.data, 504 MB), so the sibling ".data" file is counted too.
    data_path = path + ".data"
    if os.path.exists(data_path):
        total += os.path.getsize(data_path)
    return total / 1e6


def main():
    device = "cuda" if torch.cuda.is_available() else "cpu"
    print(f"GPU available: {device == 'cuda'}")

    merged_model = merge_lora()
    export_onnx(merged_model)
    quantize_int8()

    print("\nLoading test set (CORD test + synthetic test, held-out)...")
    examples = load_test_examples()
    print(f"  {len(examples)} examples.")

    results = []
    sizes = {}

    if device == "cuda":
        model_gpu = merged_model.to("cuda")
        model_gpu.eval()
        results.append(benchmark("PyTorch fp32 (GPU)", pytorch_predict_fn(model_gpu, "cuda"), examples))
        sizes["PyTorch fp32 (GPU)"] = get_size_mb(MERGED_DIR)

    model_cpu = merged_model.to("cpu")
    model_cpu.eval()
    results.append(benchmark("PyTorch fp32 (CPU)", pytorch_predict_fn(model_cpu, "cpu"), examples))
    sizes["PyTorch fp32 (CPU)"] = get_size_mb(MERGED_DIR)

    import onnxruntime as ort
    sess_fp32 = ort.InferenceSession(ONNX_FP32_PATH, providers=["CPUExecutionProvider"])
    results.append(benchmark("ONNX fp32 (CPU)", onnx_predict_fn(sess_fp32), examples))
    sizes["ONNX fp32 (CPU)"] = get_size_mb(ONNX_FP32_PATH)

    sess_int8 = ort.InferenceSession(ONNX_INT8_PATH, providers=["CPUExecutionProvider"])
    results.append(benchmark("ONNX INT8 (CPU)", onnx_predict_fn(sess_int8), examples))
    sizes["ONNX INT8 (CPU)"] = get_size_mb(ONNX_INT8_PATH)

    print("\n" + "=" * 95)
    print(f"LATENCY / ACCURACY / SIZE TRADEOFF (test set, {len(examples)} examples, first {WARMUP} excluded as warmup)")
    print("=" * 95)
    header = f"{'Backend':<20} | {'Size (MB)':>10} | {'Avg latency (ms)':>18} | {'Exact match':>12} | {'ANLS':>8}"
    print(header)
    print("-" * len(header))
    for r in results:
        size_mb = sizes.get(r["name"], float("nan"))
        print(f"{r['name']:<20} | {size_mb:>10.1f} | {r['avg_latency_ms']:>18.2f} | {r['exact_match']*100:>11.2f}% | {r['anls']*100:>7.2f}%")


if __name__ == "__main__":
    main()
