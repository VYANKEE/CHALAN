"""
Baseline A: OCR + rules (deliberately weak).
Scope: ONLY the TOTAL_PRICE field. Extracting all 30 CORD fields with regex
would be over-engineering; the point is to show why a simple rule-based
approach does not work, and one field makes that clear.
"""
import re
import sys
import time

import numpy as np
import pytesseract
from PIL import Image, ImageOps, ImageFilter
from scipy import ndimage

sys.path.insert(0, "src/data")
sys.path.insert(0, "src/evaluation")
from load_cord import load_split
from metrics import bio_tags_to_fields, evaluate_fields

pytesseract.pytesseract.tesseract_cmd = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
KERNEL = 31


def otsu_threshold(arr):
    hist, _ = np.histogram(arr, bins=256, range=(0, 256))
    total = arr.size
    sum_total = np.dot(np.arange(256), hist)
    sum_b, w_b, max_var, threshold = 0, 0, 0, 0
    for t in range(256):
        w_b += hist[t]
        if w_b == 0:
            continue
        w_f = total - w_b
        if w_f == 0:
            break
        sum_b += t * hist[t]
        m_b, m_f = sum_b / w_b, (sum_total - sum_b) / w_f
        var_between = w_b * w_f * (m_b - m_f) ** 2
        if var_between > max_var:
            max_var, threshold = var_between, t
    return threshold


def crop_to_receipt(image):
    gray = ImageOps.grayscale(image)
    arr = np.array(gray)
    bright_mask = (arr > 150).astype(np.uint8) * 255
    mask_img = Image.fromarray(bright_mask, mode="L")
    opened = mask_img.filter(ImageFilter.MinFilter(KERNEL)).filter(ImageFilter.MaxFilter(KERNEL))
    opened_arr = np.array(opened) > 0
    labeled, num_features = ndimage.label(opened_arr)
    if num_features == 0:
        return gray
    sizes = ndimage.sum(opened_arr, labeled, range(1, num_features + 1))
    largest_label = int(np.argmax(sizes)) + 1
    component_mask = labeled == largest_label
    rows = np.any(component_mask, axis=1)
    cols = np.any(component_mask, axis=0)
    y0, y1 = np.where(rows)[0][[0, -1]]
    x0, x1 = np.where(cols)[0][[0, -1]]
    padding = 10
    x0, y0 = max(0, x0 - padding), max(0, y0 - padding)
    x1, y1 = min(arr.shape[1], x1 + padding), min(arr.shape[0], y1 + padding)
    return gray.crop((x0, y0, x1, y1))


def ocr_text(image_path):
    image = Image.open(image_path)
    cropped = crop_to_receipt(image)
    w, h = cropped.size
    upscaled = cropped.resize((w * 3, h * 3), Image.LANCZOS)
    up_arr = np.array(upscaled)
    t = otsu_threshold(up_arr)
    binary = np.where(up_arr < t, 0, 255).astype(np.uint8)
    final = Image.fromarray(binary, mode="L")
    return pytesseract.image_to_string(final, config="--psm 4")


def extract_total_regex(text):
    """Rule: find the 'total' line (but not 'sub-total') and take its last
    number. This is the typical first naive attempt."""
    for line in text.split("\n"):
        low = line.lower()
        if "total" in low and "sub" not in low:
            numbers = re.findall(r"[\d,]+\.?\d*", line)
            if numbers:
                return numbers[-1]
    return ""


if __name__ == "__main__":
    dev = load_split("dev")
    n = len(dev)
    print(f"Running Baseline A on {n} dev receipts (TOTAL_PRICE field)...")

    all_pred = {"TOTAL.TOTAL_PRICE": []}
    all_true = {"TOTAL.TOTAL_PRICE": []}

    start = time.time()
    for i, ex in enumerate(dev):
        text = ocr_text(ex["image_path"])
        pred_total = extract_total_regex(text)

        true_fields = bio_tags_to_fields(ex["words"], ex["ner_tags"])
        true_total = true_fields.get("TOTAL.TOTAL_PRICE", [""])[0] if true_fields.get("TOTAL.TOTAL_PRICE") else ""

        all_pred["TOTAL.TOTAL_PRICE"].append(pred_total)
        all_true["TOTAL.TOTAL_PRICE"].append(true_total)

        if (i + 1) % 10 == 0:
            elapsed = time.time() - start
            print(f"  {i + 1}/{n} done ({elapsed:.0f}s)")

    result = evaluate_fields(all_pred, all_true)
    print("\n" + "=" * 50)
    print("BASELINE A RESULT (TOTAL_PRICE field, dev set):")
    print("=" * 50)
    print(result["per_field"]["TOTAL.TOTAL_PRICE"])
    print(f"\nTotal time: {time.time() - start:.0f}s")
