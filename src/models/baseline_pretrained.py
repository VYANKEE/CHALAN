"""
Baseline B: an off-the-shelf model with NO training done in this project.
A community LayoutLMv3 checkpoint already fine-tuned on CORD (by Niels Rogge,
a well-known Hugging Face contributor) is downloaded and run on our dev set
to see how well an "off-the-shelf" model performs.

No OCR is needed here: CORD's own ground-truth words + boxes are used (as in
real LayoutLMv3 training, where words/boxes come from an OCR step that the
dataset has already provided).
"""
import sys
import time

import torch
from PIL import Image
from transformers import AutoProcessor, AutoModelForTokenClassification

sys.path.insert(0, "src/data")
sys.path.insert(0, "src/evaluation")
from load_cord import load_split
from metrics import bio_tags_to_fields, evaluate_fields

MODEL_NAME = "nielsr/layoutlmv3-finetuned-cord"

print("Downloading/loading model (first run takes a while, ~500MB)...")
processor = AutoProcessor.from_pretrained(MODEL_NAME, apply_ocr=False)
model = AutoModelForTokenClassification.from_pretrained(MODEL_NAME)
model.eval()

device = "cuda" if torch.cuda.is_available() else "cpu"
model = model.to(device)
print(f"Model load ho gaya, device: {device}")

id2label = model.config.id2label

dev = load_split("dev")
n = len(dev)
print(f"\nRunning on {n} dev receipts...")

all_pred = {}
all_true = {}
start = time.time()

for i, ex in enumerate(dev):
    image = Image.open(ex["image_path"]).convert("RGB")
    words = ex["words"]
    boxes = ex["bboxes"]

    encoding = processor(
        image, words, boxes=boxes, is_split_into_words=True,
        return_tensors="pt", truncation=True, padding="max_length", max_length=512,
    )
    # word_ids must be read BEFORE moving to the device (after that it becomes
    # a plain dict and the .word_ids() method is gone)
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
            pred_tags.append(id2label[predictions[idx]])
            prev_word_id = word_id

    # truncate the word list to the number of pred_tags (if it exceeded 512 tokens)
    words_truncated = words[:len(pred_tags)]

    pred_fields = bio_tags_to_fields(words_truncated, pred_tags)
    true_fields = bio_tags_to_fields(ex["words"], ex["ner_tags"])

    for field, values in true_fields.items():
        all_true.setdefault(field, []).extend(values)
        all_pred.setdefault(field, []).extend(pred_fields.get(field, [""] * len(values))[:len(values)] + [""] * max(0, len(values) - len(pred_fields.get(field, []))))

    if (i + 1) % 20 == 0:
        print(f"  {i + 1}/{n} done ({time.time() - start:.0f}s)")

result = evaluate_fields(all_pred, all_true)
print("\n" + "=" * 50)
print("BASELINE B RESULT (pretrained, zero-shot from OUR side):")
print("=" * 50)
print("Overall:", result["overall"])
print("\nTop fields:")
for field, scores in sorted(result["per_field"].items(), key=lambda x: -x[1]["count"])[:8]:
    print(f"  {field}: {scores}")

print(f"\nTotal time: {time.time() - start:.0f}s")
