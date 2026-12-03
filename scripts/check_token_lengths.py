"""
Pre-flight sanity check: is max_length=256 really enough?

WHY: max_length was reduced from 512 to 256 (to save VRAM) based on WORD
counts (max 135 in train). But the model actually sees sub-word BPE TOKENS,
which outnumber words (one word can split into several tokens, e.g.
"GSTIN123456" or long names). If a receipt's token count exceeds 256, it is
TRUNCATED -- and an important field such as TOTAL near the end of a receipt
could silently disappear from the training data. So this is checked BEFORE
training instead of guessed.
"""
import sys
from transformers import LayoutLMv3TokenizerFast

sys.path.insert(0, "src/data")
from load_cord import load_split

tokenizer = LayoutLMv3TokenizerFast.from_pretrained("microsoft/layoutlmv3-base")

for split in ["train", "dev", "test"]:
    examples = load_split(split)
    lengths = []
    truncated_count = 0
    for ex in examples:
        enc = tokenizer(ex["words"], boxes=ex["bboxes"], truncation=False, add_special_tokens=True)
        length = len(enc["input_ids"])
        lengths.append(length)
        if length > 256:
            truncated_count += 1
    lengths.sort()
    n = len(lengths)
    print(f"{split}: n={n} min={lengths[0]} p50={lengths[n//2]} p95={lengths[int(n*0.95)-1]} "
          f"max={lengths[-1]} | over 256 (would be truncated): {truncated_count}")

print("\nIf 'would be truncated' is 0 for every split -> max_length=256 is SAFE, no data loss.")
print("If it is above 0 -> some words in those examples (potentially the TOTAL field) never reach training.")
