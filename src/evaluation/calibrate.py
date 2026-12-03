"""
Confidence calibration + STP threshold analysis.

WHAT: the model's raw confidence (softmax max-prob) tends to be overconfident
-- "95% sure" may be right only ~80% of the time (common neural-net
behaviour). Making straight-through-processing (STP, auto-approve) decisions
directly on raw confidence would auto-approve wrong predictions too.

WHY TEMPERATURE SCALING: learns a single scalar T (on the dev set, minimizing
NLL via grid search) that divides all logits before softmax. It is MONOTONIC
(it does not change predictions or ranking, it only sharpens or softens
confidence). It is the simplest and most widely used post-hoc calibration
method (Guo et al., 2017); a nonparametric method such as isotonic
regression would be overkill for a dev set this small (100 + 25 examples).

METHODOLOGY (leakage-free):
- T is fitted on token-level logits from the dev set (CORD dev + synthetic
  dev, combined).
- ECE, the reliability diagram and the STP table are reported on the TEST
  SET, which was never touched during training or checkpoint selection, so
  it is genuinely held out -- the most honest yardstick for the final
  calibration claim.

FIELD-LEVEL CONFIDENCE (for the STP table): a field (e.g. TOTAL.TOTAL_PRICE)
can span several tokens. The MIN confidence across the field's tokens is used
(weakest link): if the model is unsure about any token, the whole field is
treated as risky for STP. This is the conservative choice for production
(averaging could inflate over-optimistic auto-approvals).

The output answers "what share of fields can be processed with no human
touch, at what measured error rate" -- the "honest per-field confidence
score" part of the project's problem statement.
"""
import sys

import numpy as np
import torch
from peft import PeftModel
from transformers import AutoModelForTokenClassification

sys.path.insert(0, "src/data")
sys.path.insert(0, "src/models")
sys.path.insert(0, "src/evaluation")
from cord_torch_dataset import ID2LABEL, LABEL2ID, PROCESSOR
from load_cord import LABELS, load_split as load_cord_split
from load_synthetic import load_split as load_synthetic_split
from train_lora import MODEL_NAME

from PIL import Image

ADAPTER_DIR = "models/lora_combined_v1"
OUT_DIR = "docs"


def load_model(device):
    print(f"Loading base model + adapter ({ADAPTER_DIR})...")
    base = AutoModelForTokenClassification.from_pretrained(
        MODEL_NAME, num_labels=len(LABELS), id2label=ID2LABEL, label2id=LABEL2ID,
    )
    model = PeftModel.from_pretrained(base, ADAPTER_DIR)
    model = model.to(device)
    model.eval()
    return model


def collect_token_logits(model, device, split):
    """
    Runs the model on every example and records, for VALID token positions
    only (those with word_labels other than -100, i.e. the first sub-token of
    each word, excluding padding/continuation tokens), the logits, true
    label, word text and example id.

    One pass serves BOTH purposes -- token-level ECE/reliability
    (calibration) AND the field-level STP table (after decoding) -- which is
    why the full record is stored, not just the max-prob.
    """
    model.eval()
    examples = load_cord_split(split) + load_synthetic_split(split)
    records = []  # each: dict(example_idx, word_idx, word, true_label_id, logits(np array))

    for ex_idx, ex in enumerate(examples):
        image = Image.open(ex["image_path"]).convert("RGB")
        words = ex["words"]
        boxes = ex["bboxes"]
        label_ids = [LABEL2ID[tag] for tag in ex["ner_tags"]]

        encoding = PROCESSOR(
            image, words, boxes=boxes, word_labels=label_ids,
            truncation=True, padding="max_length", max_length=320,
            return_tensors="pt",
        )
        labels = encoding.pop("labels")[0]  # [seq_len], -100 for non-first-subtoken/padding
        word_ids = None
        # PROCESSOR's tokenizer output still exposes word_ids via the batch encoding
        # before popping tensors out - recompute via a parallel call without word_labels
        # to get word_ids cleanly (word_labels path doesn't retain BatchEncoding methods
        # after return_tensors="pt" squeeze-free access in this transformers version).
        enc_for_ids = PROCESSOR(
            image, words, boxes=boxes, truncation=True,
            padding="max_length", max_length=320, return_tensors="pt",
        )
        word_ids = enc_for_ids.word_ids(batch_index=0)

        encoding = {k: v.to(device) for k, v in encoding.items()}
        with torch.no_grad():
            outputs = model(**encoding)
        logits = outputs.logits.squeeze(0).cpu().numpy()  # [seq_len, num_labels]

        labels_np = labels.numpy()
        valid_positions = np.where(labels_np != -100)[0]
        for pos in valid_positions:
            w_id = word_ids[pos]
            word_text = words[w_id] if w_id is not None else ""
            records.append({
                "example_idx": ex_idx,
                "word_idx": w_id,
                "word": word_text,
                "true_label_id": int(labels_np[pos]),
                "logits": logits[pos],
            })

    return records, examples


def softmax(x):
    x = x - np.max(x, axis=-1, keepdims=True)
    e = np.exp(x)
    return e / np.sum(e, axis=-1, keepdims=True)


def nll_at_temperature(records, T):
    total_nll, n = 0.0, 0
    for r in records:
        probs = softmax(r["logits"] / T)
        p_true = max(probs[r["true_label_id"]], 1e-12)
        total_nll += -np.log(p_true)
        n += 1
    return total_nll / n


def fit_temperature(records):
    """Grid search over T in [0.5, 5.0] in steps of 0.05, minimizing NLL on
    the dev set. Grid search (rather than an optimizer like LBFGS) because it
    is simple, predictable and fast at this scale (~15-20k tokens), with no
    risk of convergence quirks."""
    grid = np.arange(0.5, 5.01, 0.05)
    best_T, best_nll = 1.0, float("inf")
    for T in grid:
        nll = nll_at_temperature(records, T)
        if nll < best_nll:
            best_nll = nll
            best_T = T
    return best_T, best_nll


def compute_ece(records, T, n_bins=15):
    """Expected Calibration Error: put confidences into n_bins equal-width
    bins and take the weighted average of |accuracy - mean_confidence| per bin."""
    confidences, corrects = [], []
    for r in records:
        probs = softmax(r["logits"] / T)
        pred = int(np.argmax(probs))
        conf = float(probs[pred])
        confidences.append(conf)
        corrects.append(1 if pred == r["true_label_id"] else 0)
    confidences = np.array(confidences)
    corrects = np.array(corrects)

    bin_edges = np.linspace(0, 1, n_bins + 1)
    ece = 0.0
    bin_stats = []
    n = len(confidences)
    for i in range(n_bins):
        lo, hi = bin_edges[i], bin_edges[i + 1]
        if i == n_bins - 1:
            mask = (confidences >= lo) & (confidences <= hi)
        else:
            mask = (confidences >= lo) & (confidences < hi)
        count = mask.sum()
        if count == 0:
            bin_stats.append((lo, hi, count, None, None))
            continue
        bin_acc = corrects[mask].mean()
        bin_conf = confidences[mask].mean()
        ece += (count / n) * abs(bin_acc - bin_conf)
        bin_stats.append((lo, hi, count, bin_conf, bin_acc))
    return ece, bin_stats


def plot_reliability(bin_stats_before, bin_stats_after, out_path):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("matplotlib not found - skipping reliability diagram (pip install matplotlib to enable; the table above is in text).")
        return

    fig, axes = plt.subplots(1, 2, figsize=(11, 5))
    for ax, bin_stats, title in zip(axes, [bin_stats_before, bin_stats_after], ["Before calibration (T=1.0)", f"After calibration"]):
        xs, accs, confs = [], [], []
        for lo, hi, count, conf, acc in bin_stats:
            if count == 0:
                continue
            xs.append((lo + hi) / 2)
            accs.append(acc)
            confs.append(conf)
        ax.plot([0, 1], [0, 1], "k--", alpha=0.4, label="perfect calibration")
        ax.bar(xs, accs, width=1 / len(bin_stats), alpha=0.7, edgecolor="black", label="accuracy")
        ax.scatter(confs, accs, color="red", zorder=5, s=20, label="bin (conf, acc)")
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 1)
        ax.set_xlabel("Confidence")
        ax.set_ylabel("Accuracy")
        ax.set_title(title)
        ax.legend(fontsize=8)
    plt.tight_layout()
    import os
    os.makedirs(OUT_DIR, exist_ok=True)
    plt.savefig(out_path, dpi=120)
    print(f"Reliability diagram saved: {out_path}")


def decode_fields_with_confidence(words, tags, confidences):
    """Same BIO-decode logic as bio_tags_to_fields(), but also tracks the MIN
    confidence of each field's tokens."""
    from collections import defaultdict
    fields = defaultdict(list)
    current_field, current_words, current_confs = None, [], []

    def flush():
        if current_field and current_words:
            fields[current_field].append((" ".join(current_words), min(current_confs)))

    for word, tag, conf in zip(words, tags, confidences):
        if tag == "O":
            flush()
            current_field, current_words, current_confs = None, [], []
        elif tag.startswith("B-"):
            flush()
            current_field, current_words, current_confs = tag[2:], [word], [conf]
        elif tag.startswith("I-"):
            if current_field == tag[2:]:
                current_words.append(word)
                current_confs.append(conf)
            else:
                flush()
                current_field, current_words, current_confs = tag[2:], [word], [conf]
    flush()
    return dict(fields)


def stp_threshold_table(model, device, T, split="test"):
    """
    On the TEST set: get the predicted value, confidence (post-temperature)
    and true value for every field instance, then compute at several
    thresholds the STP% (share auto-approved) and the error rate among those
    auto-approved fields.
    """
    from metrics import bio_tags_to_fields

    model.eval()
    examples = load_cord_split(split) + load_synthetic_split(split)
    all_records = []  # (pred_value, true_value, confidence)

    for ex in examples:
        image = Image.open(ex["image_path"]).convert("RGB")
        words = ex["words"]
        boxes = ex["bboxes"]

        encoding = PROCESSOR(
            image, words, boxes=boxes, truncation=True,
            padding="max_length", max_length=320, return_tensors="pt",
        )
        word_ids = encoding.word_ids(batch_index=0)
        encoding_dev = {k: v.to(device) for k, v in encoding.items()}

        with torch.no_grad():
            outputs = model(**encoding_dev)
        logits = outputs.logits.squeeze(0).cpu().numpy()
        probs_all = softmax(logits / T)

        pred_tags, pred_confs, prev_word_id = [], [], None
        for idx, word_id in enumerate(word_ids):
            if word_id is None:
                continue
            if word_id != prev_word_id:
                pred_id = int(np.argmax(probs_all[idx]))
                pred_tags.append(ID2LABEL[pred_id])
                pred_confs.append(float(probs_all[idx][pred_id]))
                prev_word_id = word_id

        words_truncated = words[:len(pred_tags)]
        pred_fields = decode_fields_with_confidence(words_truncated, pred_tags, pred_confs)
        true_fields = bio_tags_to_fields(ex["words"], ex["ner_tags"])

        for field, true_values in true_fields.items():
            got = pred_fields.get(field, [])
            for i, true_val in enumerate(true_values):
                if i < len(got):
                    pred_val, conf = got[i]
                else:
                    pred_val, conf = "", 0.0
                all_records.append((pred_val.strip().lower(), true_val.strip().lower(), conf))

    thresholds = [0.50, 0.60, 0.70, 0.80, 0.90, 0.95, 0.99]
    print(f"\nTotal field instances (test set): {len(all_records)}")
    print(f"{'Threshold':>10} | {'STP %':>8} | {'#Auto-approved':>15} | {'Error rate (auto)':>18} | {'#Errors (auto)':>15}")
    print("-" * 78)
    for t in thresholds:
        approved = [(p, tr) for p, tr, c in all_records if c >= t]
        n_approved = len(approved)
        stp_pct = 100.0 * n_approved / len(all_records) if all_records else 0.0
        if n_approved:
            errors = sum(1 for p, tr in approved if p != tr)
            error_rate = 100.0 * errors / n_approved
        else:
            errors, error_rate = 0, 0.0
        print(f"{t:>10.2f} | {stp_pct:>7.1f}% | {n_approved:>15} | {error_rate:>17.2f}% | {errors:>15}")


def main():
    device = "cuda" if torch.cuda.is_available() else "cpu"
    print(f"Device: {device}")

    model = load_model(device)

    print("\nCollecting token logits on the dev set (CORD dev + synthetic dev) for temperature fitting...")
    dev_records, _ = collect_token_logits(model, device, "dev")
    print(f"  {len(dev_records)} valid token positions collected.")

    T, best_nll = fit_temperature(dev_records)
    print(f"\nFitted temperature: T = {T:.2f} (dev NLL at this T = {best_nll:.4f})")
    nll_before = nll_at_temperature(dev_records, 1.0)
    print(f"  (dev NLL at T=1.0/uncalibrated = {nll_before:.4f} -> lower NLL after calibration = {'better' if best_nll < nll_before else 'WARNING: not better, check'})")

    print("\nCollecting token logits on the test set (CORD test + synthetic test, genuinely held-out) for the final ECE/reliability report...")
    test_records, _ = collect_token_logits(model, device, "test")
    print(f"  {len(test_records)} valid token positions collected.")

    ece_before, bins_before = compute_ece(test_records, T=1.0)
    ece_after, bins_after = compute_ece(test_records, T=T)
    print(f"\nECE on TEST set, BEFORE calibration (T=1.0): {ece_before:.4f}")
    print(f"ECE on TEST set, AFTER calibration (T={T:.2f}):  {ece_after:.4f}")

    plot_reliability(bins_before, bins_after, f"{OUT_DIR}/calibration_reliability.png")

    print("\n" + "=" * 78)
    print("STP THRESHOLD TABLE (test set, field-level, confidence AFTER calibration)")
    print("=" * 78)
    stp_threshold_table(model, device, T, split="test")


if __name__ == "__main__":
    main()
