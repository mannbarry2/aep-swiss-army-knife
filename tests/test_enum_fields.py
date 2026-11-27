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
# v3.5.0: a field's note (meta:note) and its valid values (meta:enum / enum),
# shaped like a real field (Delivery Saver subscription status, 2026-11-27).
status = {"type": "string", "title": "subscriptionStatus", "minLength": 1,
          "description": "**States**\r\n- **Active** \u2013 live\n\n\n\n- Stopped  ",
          "meta:note": "x" * 829,
          "meta:enum": {"INACTIVE": "Inactive", "ACTIVE": "Active", "PENDING_STOP": "Pending stop", "X": "X"},
          "meta:excludeMetaEnum": {"INACTIVE": "Inactive"}}
sch = {"properties": {"_acme": {"type": "object", "properties": {
    "subs": {"type": "object", "properties": {"status": status}},
    "plain": {"type": "string", "description": "Description for furnished object"},
    "codes": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}},
    "rows": {"type": "array", "items": {"type": "object", "properties": {
        "kind": {"type": "string", "meta:note": "row note"}}}}}}}}
ex = dd.field_extras(sch)
st = ex.get("_acme.subs.status", {})
check("note read from meta:note", st.get("note") == "x" * 829, st)
check("valid values as CODE = Label, excluded codes left out, same label not repeated",
      st.get("values") == "ACTIVE = Active; PENDING_STOP = Pending stop; X", st.get("values"))
check("an enforced enum's codes are valid values too", ex.get("_acme.codes[]", {}).get("values") == "a; b", ex)
check("a note inside an array of objects keeps the [] path", ex.get("_acme.rows[].kind", {}).get("note") == "row note", ex)
check("a field with neither has no entry", "_acme.plain" not in ex, ex)
rows = {r[0]: r for r in dd.flatten_fields(sch)}
desc = rows["_acme.subs.status"][4]
check("description keeps paragraphs and bullets", desc == "**States**\n- **Active** \u2013 live\n\n- Stopped", repr(desc))
check("the UI's placeholder description still reads blank", rows["_acme.plain"][4] == "", rows["_acme.plain"])
check("note and valid values are columns on both field tables",
      all(c in cols for c in (dd.NOTE_COLUMN, dd.VALUES_COLUMN) for cols in (dd.FIELD_INDEX_COLUMNS, dd.SCHEMA_FIELD_COLUMNS)))
check("they sit right after the enum column, before the data columns",
      dd.FIELD_INDEX_COLUMNS.index(dd.VALUES_COLUMN) == dd.FIELD_INDEX_COLUMNS.index("Coverage %") - 1
      and dd.SCHEMA_FIELD_COLUMNS[-2:] == [dd.NOTE_COLUMN, dd.VALUES_COLUMN])

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
