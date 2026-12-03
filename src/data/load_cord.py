"""
Custom CORD loader that does not depend on Hugging Face's flaky loading
script. The data is already downloaded to data/raw/CORD/{train,dev,test}/
{image,json}, so those local files are parsed directly.

Format: each receipt's json has a "valid_line" list, where each item is a
"line" (e.g. one receipt row) with:
  - "words": the words on that line, each with its own quad (4-corner box)
  - "category": the label for the whole line (e.g. "menu.nm" = item name,
    "total.total_price" = total amount, "other" = nothing important)

Every WORD becomes a token, labelled with the BIO tagging scheme:
  - words in the "other" category -> "O" (Outside)
  - the first word of a field -> "B-<FIELD>" (Beginning)
  - the following words of the same field -> "I-<FIELD>" (Inside)
The model predicts a tag per word and fields are rebuilt from these BIO
tags -- the format LayoutLMv3 token classification is trained on.
"""
import json
import os
from pathlib import Path

from PIL import Image

RAW_DIR = Path("data/raw/CORD")

LABELS = [
    "O", "B-MENU.NM", "B-MENU.NUM", "B-MENU.UNITPRICE", "B-MENU.CNT",
    "B-MENU.DISCOUNTPRICE", "B-MENU.PRICE", "B-MENU.ITEMSUBTOTAL",
    "B-MENU.VATYN", "B-MENU.ETC", "B-MENU.SUB_NM", "B-MENU.SUB_UNITPRICE",
    "B-MENU.SUB_CNT", "B-MENU.SUB_PRICE", "B-MENU.SUB_ETC",
    "B-VOID_MENU.NM", "B-VOID_MENU.PRICE", "B-SUB_TOTAL.SUBTOTAL_PRICE",
    "B-SUB_TOTAL.DISCOUNT_PRICE", "B-SUB_TOTAL.SERVICE_PRICE",
    "B-SUB_TOTAL.OTHERSVC_PRICE", "B-SUB_TOTAL.TAX_PRICE", "B-SUB_TOTAL.ETC",
    "B-TOTAL.TOTAL_PRICE", "B-TOTAL.TOTAL_ETC", "B-TOTAL.CASHPRICE",
    "B-TOTAL.CHANGEPRICE", "B-TOTAL.CREDITCARDPRICE", "B-TOTAL.EMONEYPRICE",
    "B-TOTAL.MENUTYPE_CNT", "B-TOTAL.MENUQTY_CNT",
    "I-MENU.NM", "I-MENU.NUM", "I-MENU.UNITPRICE", "I-MENU.CNT",
    "I-MENU.DISCOUNTPRICE", "I-MENU.PRICE", "I-MENU.ITEMSUBTOTAL",
    "I-MENU.VATYN", "I-MENU.ETC", "I-MENU.SUB_NM", "I-MENU.SUB_UNITPRICE",
    "I-MENU.SUB_CNT", "I-MENU.SUB_PRICE", "I-MENU.SUB_ETC",
    "I-VOID_MENU.NM", "I-VOID_MENU.PRICE", "I-SUB_TOTAL.SUBTOTAL_PRICE",
    "I-SUB_TOTAL.DISCOUNT_PRICE", "I-SUB_TOTAL.SERVICE_PRICE",
    "I-SUB_TOTAL.OTHERSVC_PRICE", "I-SUB_TOTAL.TAX_PRICE", "I-SUB_TOTAL.ETC",
    "I-TOTAL.TOTAL_PRICE", "I-TOTAL.TOTAL_ETC", "I-TOTAL.CASHPRICE",
    "I-TOTAL.CHANGEPRICE", "I-TOTAL.CREDITCARDPRICE", "I-TOTAL.EMONEYPRICE",
    "I-TOTAL.MENUTYPE_CNT", "I-TOTAL.MENUQTY_CNT",
    # --- New fields from the synthetic Indian invoices (not present in CORD) ---
    # Appended AFTER the original 61 labels (not in between) so their ids stay
    # the same and the trained classifier head's first 61 output dims keep their meaning.
    "B-HEADER.VENDOR", "B-HEADER.GSTIN", "B-HEADER.INVOICENO",
    "B-HEADER.INVOICEDATE", "B-MENU.HSN", "B-SUB_TOTAL.CGST_PRICE",
    "B-SUB_TOTAL.SGST_PRICE",
    "I-HEADER.VENDOR", "I-HEADER.GSTIN", "I-HEADER.INVOICENO",
    "I-HEADER.INVOICEDATE", "I-MENU.HSN", "I-SUB_TOTAL.CGST_PRICE",
    "I-SUB_TOTAL.SGST_PRICE",
]


def quad_to_box(quad):
    box = (max(0, quad["x1"]), max(0, quad["y1"]), quad["x3"], quad["y3"])
    x0, y0, x1, y1 = box
    if y1 < y0:
        y0, y1 = y1, y0
    if x1 < x0:
        x0, x1 = x1, x0
    return (x0, y0, x1, y1)


def normalize_bbox(bbox, size):
    # LayoutLM expects bboxes on a 0-1000 scale (independent of image size)
    w, h = size
    return [
        int(1000 * bbox[0] / w), int(1000 * bbox[1] / h),
        int(1000 * bbox[2] / w), int(1000 * bbox[3] / h),
    ]


def load_split(split):
    """split: 'train', 'dev' or 'test'. Returns a list of dict records."""
    json_dir = RAW_DIR / split / "json"
    image_dir = RAW_DIR / split / "image"
    examples = []

    for json_file in sorted(json_dir.glob("*.json")):
        with open(json_file, "r", encoding="utf-8") as f:
            data = json.load(f)

        image_path = image_dir / (json_file.stem + ".png")
        image = Image.open(image_path).convert("RGB")
        size = image.size

        words, bboxes, ner_tags = [], [], []
        for line in data["valid_line"]:
            line_words = [w for w in line["words"] if w["text"].strip() != ""]
            if not line_words:
                continue
            label = line["category"]
            for idx, w in enumerate(line_words):
                words.append(w["text"])
                box = normalize_bbox(quad_to_box(w["quad"]), size)
                bboxes.append(box)
                if label == "other":
                    ner_tags.append("O")
                elif idx == 0:
                    ner_tags.append("B-" + label.upper())
                else:
                    ner_tags.append("I-" + label.upper())

        examples.append({
            "id": json_file.stem,
            "words": words,
            "bboxes": bboxes,
            "ner_tags": ner_tags,
            "image_path": str(image_path),
        })

    return examples


if __name__ == "__main__":
    train = load_split("train")
    dev = load_split("dev")
    test = load_split("test")

    print(f"train: {len(train)} examples")
    print(f"dev:   {len(dev)} examples")
    print(f"test:  {len(test)} examples")

    print("\n=== First training example ===")
    ex = train[0]
    print("id:", ex["id"])
    print("words (first 15):", ex["words"][:15])
    print("bboxes (first 3):", ex["bboxes"][:3])
    print("ner_tags (first 15):", ex["ner_tags"][:15])
    print("total words in this example:", len(ex["words"]))

    # label distribution - which fields appear more or less often
    from collections import Counter
    all_tags = Counter()
    for ex in train:
        all_tags.update(ex["ner_tags"])
    print("\n=== Top 10 labels (train set, by count) ===")
    for label, count in all_tags.most_common(10):
        print(f"  {label}: {count}")
