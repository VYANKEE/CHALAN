"""
Loads the synthetic Indian invoices in the same dict format as
load_cord.load_split() ({id, words, bboxes, ner_tags, image_path}), so the
training code can mix CORD and synthetic examples directly.

WHY a separate file (not inside load_cord.py): the synthetic source format is
already normalized (generate_synthetic.py saves words/bboxes/ner_tags/
image_size as JSON itself), so none of CORD's quad-based raw-format parsing
is needed. Keeping them separate keeps both loaders simple and keeps CORD's
quad parsing out of the synthetic path.
"""
import json
from pathlib import Path

SYNTH_DIR = Path("data/synthetic")


def normalize_bbox(bbox, size):
    # Same as load_cord.py: LayoutLM expects a 0-1000 scale.
    w, h = size
    x0, y0, x1, y1 = bbox
    return [
        int(1000 * x0 / w), int(1000 * y0 / h),
        int(1000 * x1 / w), int(1000 * y1 / h),
    ]


def load_split(split):
    """split: 'train', 'dev', ya 'test'. load_cord.load_split() jaisa hi format."""
    json_dir = SYNTH_DIR / split / "json"
    image_dir = SYNTH_DIR / split / "image"
    examples = []

    if not json_dir.exists():
        return examples

    for json_file in sorted(json_dir.glob("*.json")):
        with open(json_file, "r", encoding="utf-8") as f:
            data = json.load(f)

        size = tuple(data["image_size"])
        bboxes = [normalize_bbox(b, size) for b in data["bboxes"]]

        examples.append({
            "id": data["id"],
            "words": data["words"],
            "bboxes": bboxes,
            "ner_tags": data["ner_tags"],
            "image_path": str(image_dir / (data["id"] + ".png")),
        })

    return examples


if __name__ == "__main__":
    for split in ["train", "dev", "test"]:
        examples = load_split(split)
        print(f"{split}: {len(examples)} examples")
        if examples:
            ex = examples[0]
            print("  id:", ex["id"])
            print("  words (first 10):", ex["words"][:10])
            print("  bboxes (first 2, normalized 0-1000):", ex["bboxes"][:2])
            print("  ner_tags (first 10):", ex["ner_tags"][:10])

    from collections import Counter
    train = load_split("train")
    all_tags = Counter()
    for ex in train:
        all_tags.update(ex["ner_tags"])
    print("\n=== Label distribution (synthetic train) ===")
    for label, count in all_tags.most_common(20):
        print(f"  {label}: {count}")
