from datasets import load_dataset

# CORD (receipt parsing benchmark) - LayoutLMv3-ready version, already has
# words + bounding boxes + labels aligned per token (that alignment work is
# already done; otherwise OCR + label matching would be needed here)
dataset = load_dataset("nielsr/cord-layoutlmv3", trust_remote_code=True)

print("=" * 60)
print("DATASET OBJECT (splits and their sizes):")
print(dataset)

print("=" * 60)
print("ONE RAW EXAMPLE (first record of the train split):")
example = dataset["train"][0]
for key, value in example.items():
    if key == "image":
        print(f"{key}: <PIL Image, size={value.size}>")
    else:
        # show only the first 15 items to keep output short
        preview = value[:15] if isinstance(value, list) else value
        print(f"{key}: {preview}")

print("=" * 60)
print("COLUMN NAMES:", dataset["train"].column_names)
