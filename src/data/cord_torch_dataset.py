"""
Converts CORD data into the PyTorch training format.

WHY: load_cord.py returns only words/boxes/tags (Python strings and lists)
that are readable by people. The model needs numbers: tokenized input_ids,
bboxes on the 0-1000 scale (already done), image pixel values and labels
(integer IDs correctly aligned with sub-word tokens).

LABELS is 75 long (61 CORD + 14 new synthetic Indian-invoice fields,
appended at the END). CordDataset (CORD-only, 800 examples) is kept as-is
for the original 61-class comparison. CombinedDataset merges CORD and
synthetic examples into one list; the combined fine-tune runs on it so that
fields such as vendor / GSTIN / invoice no. / date (absent from CORD) can
also be learned.
"""
import sys
import torch
from torch.utils.data import Dataset
from PIL import Image
from transformers import LayoutLMv3TokenizerFast, LayoutLMv3ImageProcessor, LayoutLMv3Processor

sys.path.insert(0, "src/data")
from load_cord import load_split as load_cord_split, LABELS
from load_synthetic import load_split as load_synthetic_split

LABEL2ID = {label: i for i, label in enumerate(LABELS)}
ID2LABEL = {i: label for i, label in enumerate(LABELS)}

_tokenizer = LayoutLMv3TokenizerFast.from_pretrained("microsoft/layoutlmv3-base")
_image_processor = LayoutLMv3ImageProcessor.from_pretrained("microsoft/layoutlmv3-base", apply_ocr=False)
PROCESSOR = LayoutLMv3Processor(_image_processor, _tokenizer)


class _TokenClsDataset(Dataset):
    """Shared tokenization logic: takes a list of examples (CORD-only,
    synthetic-only or a mix) and encodes them with PROCESSOR."""

    def __init__(self, examples, max_length=320):
        self.examples = examples
        self.max_length = max_length

    def __len__(self):
        return len(self.examples)

    def __getitem__(self, idx):
        ex = self.examples[idx]
        image = Image.open(ex["image_path"]).convert("RGB")
        words = ex["words"]
        boxes = ex["bboxes"]
        label_ids = [LABEL2ID[tag] for tag in ex["ner_tags"]]

        # Passing word_labels makes the processor do sub-word alignment itself:
        # the first sub-token of each word gets the label, the rest get -100
        # (ignored by the loss function during training)
        encoding = PROCESSOR(
            image, words, boxes=boxes, word_labels=label_ids,
            truncation=True,
            padding="max_length", max_length=self.max_length,
            return_tensors="pt",
        )
        # drop the batch dimension (Dataset returns one example; DataLoader builds batches)
        return {k: v.squeeze(0) for k, v in encoding.items()}


class CordDataset(_TokenClsDataset):
    """CORD-only (800 receipts). Kept as-is for the baseline comparison."""

    def __init__(self, split, max_length=320):
        super().__init__(load_cord_split(split), max_length=max_length)


class SyntheticDataset(_TokenClsDataset):
    """Synthetic-only (Indian invoices). For ablation/debugging."""

    def __init__(self, split, max_length=320):
        super().__init__(load_synthetic_split(split), max_length=max_length)


class CombinedDataset(_TokenClsDataset):
    """CORD + synthetic Indian invoices merged -- the combined training runs on this."""

    def __init__(self, split, max_length=320):
        examples = load_cord_split(split) + load_synthetic_split(split)
        super().__init__(examples, max_length=max_length)


if __name__ == "__main__":
    print("Loading dataset (test)...")
    train_ds = CombinedDataset("train")
    print(f"Combined train set size: {len(train_ds)} "
          f"(CORD {len(load_cord_split('train'))} + synthetic {len(load_synthetic_split('train'))})")

    print("\nFetching one example (tokenization test)...")
    item = train_ds[0]
    for key, val in item.items():
        print(f"  {key}: shape={val.shape}, dtype={val.dtype}")

    # how many labels are -100 (ignored) vs real labels
    labels = item["labels"]
    ignored = (labels == -100).sum().item()
    real = (labels != -100).sum().item()
    print(f"\nLabels: {real} real (used in the loss), {ignored} ignored (-100, sub-word continuations + padding)")

    # also test the last (synthetic) example to confirm the new label ids
    # (61-74) tokenize correctly
    print("\nTesting the last (synthetic) example too...")
    item_last = train_ds[len(train_ds) - 1]
    labels_last = item_last["labels"]
    unique_label_ids = sorted(set(labels_last[labels_last != -100].tolist()))
    print(f"  unique label ids in this example: {unique_label_ids}")
    print(f"  corresponding labels: {[ID2LABEL[i] for i in unique_label_ids]}")
