"""Fields with a fixed list of allowed values (XDM 'enum') are flagged, because a
value not on the list is rejected at ingestion (v3.4.29).
Run: python tests/test_enum_fields.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import data_dictionary_v3 as dd

results = []


def check(name, ok, got=""):
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} {name} {'' if ok else got}")


schema = {"properties": {
    "_acme": {"type": "object", "properties": {
        "service": {"type": "string", "enum": ["bakery", "cafe", "pharmacy"]},
        "label": {"type": "string", "meta:enum": {"a": "A"}},
        "free": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string", "enum": ["x"]}},
        "lines": {"type": "array", "items": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": list("abcdefghij")}}}},
    }}}}
got = dd.enum_fields(schema)
check("an enum field is flagged", "_acme.service" in got, got)
check("it lists the allowed values", got.get("_acme.service", "").endswith("bakery, cafe, pharmacy"), got.get("_acme.service"))
check("meta:enum alone (labels only) is not flagged", "_acme.label" not in got, got)
check("a free-text field is not flagged", "_acme.free" not in got)
check("an array of enum strings is flagged", got.get("_acme.tags[]", "").startswith("Yes – only 1 value"), got.get("_acme.tags[]"))
check("inside an array of objects, the path has []", "_acme.lines[].kind" in got, got)
check("a long list is cut short with the total", "(10 in all)" in got.get("_acme.lines[].kind", ""), got.get("_acme.lines[].kind"))
check("the column says what it is", dd.ENUM_COLUMN in dd.FIELD_INDEX_COLUMNS and dd.ENUM_COLUMN in dd.SCHEMA_FIELD_COLUMNS)
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
