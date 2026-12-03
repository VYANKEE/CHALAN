"""Why is Baseline A so low (2%)? Compares predicted vs true on 10 examples."""
import sys
sys.path.insert(0, "src/data")
sys.path.insert(0, "src/models")
from load_cord import load_split
from baseline_ocr_rules import ocr_text, extract_total_regex
from metrics import bio_tags_to_fields

dev = load_split("dev")[:10]
for ex in dev:
    text = ocr_text(ex["image_path"])
    pred = extract_total_regex(text)
    true_fields = bio_tags_to_fields(ex["words"], ex["ner_tags"])
    true = true_fields.get("TOTAL.TOTAL_PRICE", ["<missing>"])[0]
    print(f"id={ex['id']}  PRED='{pred}'  TRUE='{true}'")
    if not pred:
        print(f"    ('total' not found in OCR text. First 5 OCR lines: {text.strip().splitlines()[:5]})")
