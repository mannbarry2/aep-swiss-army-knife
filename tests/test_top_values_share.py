"""Top values read as each value's share of the records sampled ('ACME 23%'),
not a raw count (v3.4.28). Run: python tests/test_top_values_share.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import data_dictionary_v3 as dd

results = []


def check(name, ok, got=""):
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} {name} {'' if ok else got}")


check("23 in 100 is 23%", dd.share_text(23, 100) == "23%", dd.share_text(23, 100))
check("a rare value is <1%", dd.share_text(1, 1000) == "<1%", dd.share_text(1, 1000))
check("under 1% reads <1%, never 0%", dd.share_text(5, 1000) == "<1%", dd.share_text(5, 1000))
check("15 in 1000 rounds to 2%", dd.share_text(15, 1000) == "2%", dd.share_text(15, 1000))
check("all of them is 100%", dd.share_text(500, 500) == "100%")
check("nothing sampled does not divide by zero", dd.share_text(0, 0) == "0%", dd.share_text(0, 0))
rows = [{"b": "ACME"}] * 231 + [{"b": "BRAND B"}] * 165 + [{"b": "X"}] + [{}] * 603
got = dd.build_data_dict(rows, [("b",)])["b"]
check("the cell reads as shares", got["top"] == "ACME 23% | BRAND B 16% | X <1%", got["top"])
check("coverage is unchanged", got["coverage"] == 40, got["coverage"])
check("the column says what the numbers are",
      dd.TOP_VALUES_COLUMN == "Top values (share of records sampled)")
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
