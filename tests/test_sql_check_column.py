"""Offline tests for the 'SQL to check it' column (DD v3.4.30): one read-only
Query Service query per table in the shape proven in prod, never a UNION ALL;
'field not in this table' where a table's files lack the field; coverage
counted only over the tables that have the field; newest batch first for
record data. Run: python tests/test_sql_check_column.py"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # the repo root
import data_dictionary_v3 as dd  # noqa: E402

results = []


def check(name, ok, got=""):
    results.append(bool(ok))
    print(("PASS" if ok else "FAIL"), name, "" if ok else got)


def k(kind, profile=True, tables=("t_one",), held=None):
    out = {"kind": kind, "profile_enabled": profile,
           "tables": [(f"Acme {t.replace('_', ' ')}, copy", t, f"id-{t}") for t in tables]}
    if held is not None:
        out["table_fields"] = held
    return out


PATH = "_acme.buyerHierarchy.commercialAreaCode"
want = """-- commercialareacode values in acme t one copy
-- counts per value
select
  _acme.buyerhierarchy.commercialareacode as field_value,
  count(1) as records
from
  t_one
group by
  _acme.buyerhierarchy.commercialareacode
order by
  records desc"""
one = dd._sql_check(k("Custom"), PATH, "string", None)
check("the proven shape, exactly", one == want, "\n" + str(one))

both = dd._sql_check(k("Custom", tables=("t_one", "t_two")), PATH, "string", None)
check("one query per table, never a UNION ALL",
      both.count("-- counts per value") == 2 and "union" not in both.lower()
      and "\n\n" in both, both)

held = {"t_one": {"_acme", "_acme.buyerhierarchy", "_acme.buyerhierarchy.commercialareacode"},
        "t_two": {"_acme", "_acme.productdetails", "_acme.productdetails.gtin"}}
part = dd._sql_check(k("Custom", tables=("t_one", "t_two"), held=held), PATH, "string", None)
blocks = part.split("\n\n")
check("a table lacking the field: 'field not in this table', no SQL",
      blocks[0].startswith("-- commercialareacode values in acme t one copy")
      and blocks[1] == "-- acme t two copy: field not in this table", part)
check("a table not sampled still gets its query",
      dd._sql_check(k("Custom", tables=("t_one", "t_three"), held=held), PATH, "string", None)
      .count("-- counts per value") == 2)

ev = dd._sql_check(k("Event", tables=("t_one",)), "a.p[].g", "string", None)
check("event field: the same shape, '[]' dropped",
      "  a.p.g as field_value," in ev and "timestamp" not in ev, ev)
pr = dd._sql_check(k("Profile"), "a.b", "string", "profile_snapshot_export_x")
check("Profile field: the default merge policy's table",
      "  profile_snapshot_export_x" in pr and "t_one" not in pr
      and pr.startswith("-- b values in profile (default merge policy)"), pr)
check("Profile schema not in Profile: its own tables",
      "  t_one" in dd._sql_check(k("Profile", profile=False), "a.b", "string",
                                 "profile_snapshot_export_x"))
check("no table: no SQL", dd._sql_check(k("Event", tables=()), "a.b", "string", None) is None)
check("a map: no SQL", dd._sql_check(k("Custom"), "identityMap", "map", None) is None)

for name, sql in (("one", one), ("two", both), ("part", part), ("event", ev), ("profile", pr)):
    lines = [ln for ln in sql.splitlines() if ln.strip()]
    body = [ln for ln in lines if not ln.startswith("--")]
    check(f"{name}: the template rules",
          sql == sql.lower()
          and not re.search(r"\blimit\b", sql)
          and not re.search(r"\bas (value|namespace|snapshot)\b", sql)
          and not re.search(r"group by\s+(1|field_value)\b", sql)
          and all("," not in ln for ln in lines if ln.startswith("-- ") and "values in" in ln)
          and not re.search(r"\b(insert|create|drop|delete|update|alter)\b", " ".join(body)), sql)

# What a table really holds: its Parquet structure
import pyarrow as pa  # noqa: E402
sch = pa.schema([("_acme", pa.struct([("productDetails", pa.struct([("gtin", pa.string())])),
                                      ("lines", pa.list_(pa.struct([("sku", pa.string())])))])),
                 ("identityMap", pa.map_(pa.string(), pa.list_(pa.struct([("id", pa.string())]))))])
paths = dd._arrow_paths(sch)
check("structure: nested and array members, lower case",
      {"_acme", "_acme.productdetails", "_acme.productdetails.gtin", "_acme.lines.sku"} <= paths, paths)
check("structure: present / absent / under a map",
      dd._table_has(paths, "_acme.productDetails.gtin") and dd._table_has(paths, "_acme.lines[].sku")
      and not dd._table_has(paths, PATH) and dd._table_has(paths, "identityMap.ECID[].id"))

# Coverage: only the tables that have the field count
rows = ([{"_acme": {"buyerHierarchy": {"commercialAreaCode": "HOME"}}}] * 4
        + [{"_acme": {"productDetails": {"gtin": "1"}}}] * 4)
row_ds = ["d1"] * 4 + ["d2"] * 4
fields = [(PATH,), ("_acme.productDetails.gtin",)]
old = dd.build_data_dict(rows, fields)
new = dd.build_data_dict(rows, fields, row_ds=row_ds,
                         structure={"d1": held["t_one"], "d2": held["t_two"]})
check("pooled coverage halves a field one table lacks (the old way)", old[PATH]["coverage"] == 50)
check("coverage over the tables that have it", new[PATH]["coverage"] == 100
      and new["_acme.productDetails.gtin"]["coverage"] == 100 and "HOME 100%" in new[PATH]["top"], new)

# Record data: newest batch first, not the biggest
batches = {"last_week": {"status": "success", "created": 1, "metrics": {"outputRecordCount": 1261911}},
           "this_week": {"status": "success", "created": 2, "metrics": {"outputRecordCount": 1235326}}}
check("biggest first picks last week's load (the 0% cause)", dd._readable_richest(batches)[0] == "last_week",
      dd._readable_richest(batches))
check("newest first picks this week's", dd._readable_newest(batches)[0] == "this_week")

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
