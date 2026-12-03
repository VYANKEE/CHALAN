"""
Sanity check -- confirms the evaluation harness itself works correctly
before any model is built.
"""
import sys
sys.path.insert(0, "src/data")
from load_cord import load_split
from metrics import bio_tags_to_fields, evaluate_fields

train = load_split("train")
example = train[0]

true_fields = bio_tags_to_fields(example["words"], example["ner_tags"])

print("=== Fields built from ground truth (a few examples) ===")
for k in list(true_fields.keys())[:5]:
    print(f"  {k}: {true_fields[k]}")

# TEST 1: prediction = ground truth (perfect model) -> every score should be 1.0
print("\n=== TEST 1: Perfect prediction (compared with itself) ===")
result = evaluate_fields(true_fields, true_fields)
print("Overall:", result["overall"])
assert result["overall"]["exact_match"] == 1.0, "FAIL: perfect prediction did not give exact match 1.0!"
print("PASS - perfect prediction scored 100%, as expected")

# TEST 2: slightly wrong prediction (typos added) -> score should drop, but not to 0
print("\n=== TEST 2: Slightly wrong prediction (typos) ===")
bad_fields = {}
for k, values in true_fields.items():
    bad_fields[k] = [v + "X" for v in values]  # always corrupt, even short values
result_bad = evaluate_fields(bad_fields, true_fields)
print("Overall:", result_bad["overall"])
assert 0 < result_bad["overall"]["anls"] < 1.0, "FAIL: ANLS for the typo prediction is not between 0 and 1!"
assert result_bad["overall"]["exact_match"] == 0.0, "FAIL: exact match for the typo prediction should be 0!"
print("PASS - exact_match is 0 (correct, every value has a typo) while ANLS gives partial credit")

print("\nAll tests PASS - the evaluation harness works correctly.")
