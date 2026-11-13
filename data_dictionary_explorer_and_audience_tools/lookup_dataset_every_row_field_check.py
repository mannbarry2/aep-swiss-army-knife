#!/usr/bin/env python3
"""
data_dictionary_explorer_and_audience_tools/lookup_dataset_every_row_field_check.py  (AEP Swiss Army Knife)
=====================================================================================
Does any record at all carry a value in this field?

The Data Dictionary judges coverage from a sample (1,000 records), which is the
right way to say how FULL a field is but misses a field that only a handful of
records carry -- one test product in 1.9 million reads as 0%. This tool reads
EVERY row of the live data in each lookup / record dataset (not event
datasets: they are far too big) and counts, per field, how many rows have a
value. It lists every field the schema has, so a field that is in the schema
but in no row at all is shown as such.

Read-only. Only GETs: Catalog (datasets, batches), the Schema Registry, and the
Data Access API to download the dataset's files. No Query Service (its API
returns no SELECT results, and its PostgreSQL route is not permitted).

Which rows: a dataset's batches that are live (status success, not superseded,
not Adobe's internal Profile batches). A dataset with more live rows than
--max-rows is skipped and said so.

Work in progress: writes one workbook to the repo's private output only, never
to a client's shared folder:
    output/_Working files - private, never shared/<Client> <Sandbox> - every-row field check (work in progress)/

Usage:
    python data_dictionary_explorer_and_audience_tools/lookup_dataset_every_row_field_check.py "<credential>" --sandbox=uk-ppe
    ... --dataset=<substring of the dataset or table name>     only matching datasets
    ... --max-rows=5000000                                     size limit per dataset
"""
from __future__ import annotations

import json
import sys
import time
import urllib.parse
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import data_dictionary_v3 as dd                                   # http, auth, batch-file helpers
from toolkit_internals import credential_loader, output_paths

SCRIPT_NAME = "lookup_dataset_every_row_field_check"
SCRIPT_VERSION = "0.1.0"
SCRIPT_DATE = "2026-11-13"
SCRIPT_AUTHOR = "Barry Mann (barrymann.com)"

REG = f"{dd.PLATFORM}/data/foundation/schemaregistry/tenant"
CATALOG = f"{dd.PLATFORM}/data/foundation/catalog"
DEFAULT_MAX_ROWS = 5_000_000
WORKING_DIR = Path(__file__).resolve().parents[1] / "output" / "_Working files - private, never shared"
logger = dd.logger


def opt(name, default=None):
    return next((a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith(f"--{name}=")), default)


def get(url, headers, timeout=120):
    return json.loads(dd.http(url, headers=headers, timeout=timeout)[0])


# ---- what to read -------------------------------------------------------------
def schema_info(headers, schema_id, cache):
    """(is_record, [(field path, type)]) for a schema; cached per run."""
    if schema_id not in cache:
        h = {**headers, "Accept": "application/vnd.adobe.xed-full+json; version=1"}
        try:
            s = get(f"{REG}/schemas/{urllib.parse.quote(schema_id, safe='')}", h)
        except Exception as e:
            logger.warning(f"  schema {schema_id[-24:]}: {type(e).__name__}; skipped")
            cache[schema_id] = (False, [])
            return cache[schema_id]
        behaviour = " ".join(str(x) for x in (s.get("meta:extends") or []))
        is_record = "data/record" in behaviour and "time-series" not in behaviour
        cache[schema_id] = (is_record, _leaves(s))
    return cache[schema_id]


def _leaves(node, prefix=""):
    out = []
    for k, v in (node.get("properties") or {}).items():
        p = f"{prefix}.{k}" if prefix else k
        if v.get("type") == "object" and v.get("properties"):
            out += _leaves(v, p)
        elif v.get("type") == "array" and isinstance(v.get("items"), dict) and v["items"].get("properties"):
            out.append((p, "array"))                 # counted as 'has any item'
        else:
            out.append((p, v.get("type") or "?"))
    return out


def live_batches(headers, dsid):
    out, start = [], 0
    while start < 5000:
        page = get(f"{CATALOG}/batches?dataSet={dsid}&orderBy=desc:created&limit=100&start={start}", headers)
        out += [{**v, "id": k} for k, v in page.items() if isinstance(v, dict)]
        if len(page) < 100:
            break
        start += 100
    return [b for b in out if b.get("status") == "success" and dd._batch_record_count(b) > 0
            and not str(b.get("createdUser") or "").startswith("acp_core_ups")
            and not dd._is_consolidation_batch(b)]


# ---- counting -----------------------------------------------------------------
def count_file(raw: bytes, counts: Counter) -> int:
    """Add, per leaf column, how many rows have a value. Returns rows in the file."""
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    pf = pq.ParquetFile(pa.BufferReader(raw))
    rows = 0
    for batch in pf.iter_batches(batch_size=65536):
        t = pa.Table.from_batches([batch])
        while any(pa.types.is_struct(c.type) for c in t.columns):
            t = t.flatten()
        for name in t.column_names:
            col = t[name]
            if pa.types.is_list(col.type) or pa.types.is_large_list(col.type):
                n = pc.sum(pc.greater(pc.fill_null(pc.list_value_length(col), 0), 0)).as_py() or 0
            elif pa.types.is_string(col.type) or pa.types.is_large_string(col.type):
                n = pc.sum(pc.and_(pc.is_valid(col), pc.not_equal(pc.fill_null(col, ""), ""))).as_py() or 0
            else:
                n = col.length() - col.null_count
            counts[name] += n
        rows += t.num_rows
    return rows


def read_dataset(headers, batches, counts, unread):
    """Every file of every live batch. A batch Adobe no longer serves (404) is
    noted in `unread` and the rest are still read."""
    rows, files, t0 = 0, 0, time.perf_counter()
    for b in batches:
        try:
            listing = dd._list_batch_parquet_files(headers, b["id"], max_entries=100)
        except Exception as e:
            unread.append((b["id"], dd._batch_record_count(b), f"{type(e).__name__} {getattr(e, 'code', '')}".strip()))
            continue
        for fid, name, _ in listing:
            raw = dd.http(f"{dd.EXPORT_URL}/files/{fid}?path={urllib.parse.quote(name)}",
                          headers=headers, timeout=300)[0]
            rows += count_file(raw, counts)
            files += 1
            if files % 10 == 0:
                logger.info(f"      {files} file(s), {rows:,} rows so far ({time.perf_counter() - t0:.0f}s)")
    return rows, files


# ---- main ---------------------------------------------------------------------
def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if "--help" in sys.argv or "-h" in sys.argv or not args or not opt("sandbox"):
        print(__doc__)
        return
    sandbox, only = opt("sandbox"), (opt("dataset") or "").lower()
    max_rows = int(opt("max-rows", DEFAULT_MAX_ROWS))
    conf = credential_loader.load_creds(credential_loader.pick_service(args[0]))
    token = dd.authenticate(conf)["access_token"]
    headers = dd.aep_headers(token, conf, sandbox)
    ok, sbs = dd.list_sandboxes(token, conf)
    api_title = next((s.get("title", "") for s in (sbs or []) if s.get("name") == sandbox), "")
    title = output_paths.sandbox_title(conf["org_id"], sandbox, api_title)
    print(f"{SCRIPT_NAME} v{SCRIPT_VERSION} ({SCRIPT_DATE})  by {SCRIPT_AUTHOR}")
    print(f"  {title}: every row of each lookup / record dataset, read-only; max {max_rows:,} rows per dataset")
    dd.keep_awake(True)
    try:
        dsets, start = {}, 0
        while True:
            page = get(f"{CATALOG}/dataSets?limit=100&start={start}&properties=name,schemaRef,tags", headers)
            dsets.update({k: v for k, v in page.items() if isinstance(v, dict)})
            if len(page) < 100:
                break
            start += 100
        cache, results, skipped = {}, [], []
        for dsid, ds in sorted(dsets.items(), key=lambda kv: kv[1].get("name") or ""):
            name = ds.get("name") or dsid
            table = ((ds.get("tags") or {}).get("adobe/pqs/table") or [""])[0]
            if only and only not in name.lower() and only not in table.lower():
                continue
            sid = (ds.get("schemaRef") or {}).get("id")
            if not sid or "/tenant/" not in sid and "/schemas/" not in sid:
                continue
            is_record, fields = schema_info(headers, sid, cache)
            if not is_record or not fields:
                continue
            batches = live_batches(headers, dsid)
            total = sum(dd._batch_record_count(b) for b in batches)
            if not batches:
                continue
            if total > max_rows:
                skipped.append((name, table, f"{total:,} live rows, over the {max_rows:,} limit"))
                logger.info(f"  {name}: {total:,} rows -- over the limit, skipped")
                continue
            logger.info(f"  {name} ({table}): reading {total:,} rows in {len(batches)} batch(es) ...")
            counts, unread = Counter(), []
            try:
                rows, files = read_dataset(headers, batches, counts, unread)
            except Exception as e:
                skipped.append((name, table, f"could not read: {type(e).__name__}: {str(e)[:80]}"))
                logger.warning(f"    could not read ({type(e).__name__}); skipped")
                continue
            if unread:
                lost = sum(max(0, n) for _, n, _ in unread)
                skipped.append((name, table, f"{len(unread)} of {len(batches)} batch(es) not served by Adobe "
                                f"({lost:,} rows; {unread[0][2]}) -- the rest were read"))
                logger.info(f"    {len(unread)} batch(es) not served by Adobe ({lost:,} rows); read the rest")
            if not rows:
                continue
            for path, typ in fields:
                n = counts.get(path, 0)
                verdict = ("empty: in no row" if n == 0 else
                           "RARE: in under 0.1% of rows" if n / max(rows, 1) < 0.001 else "")
                results.append([title, name, table, path, typ, rows, n,
                                round(100 * n / rows, 4) if rows else 0, verdict])
            rare = sum(1 for r in results if r[1] == name and r[8].startswith("RARE"))
            logger.info(f"    {rows:,} rows in {files} file(s): {rare} rare field(s), "
                        f"{sum(1 for r in results if r[1] == name and r[8].startswith('empty'))} empty")
        write_book(title, results, skipped, conf)
    finally:
        dd.keep_awake(False)


def write_book(title, results, skipped, conf):
    from toolkit_internals.house_style_excel_writer import Book
    # Work in progress: NEVER into a client's shared folder (a client's SharePoint
    # folder has ~150 readers). The repo's own output/ only, until this check is
    # folded into the Data Dictionary itself.
    folder = WORKING_DIR / f"{title} - every-row field check (work in progress)"
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    rare = [r for r in results if r[8].startswith("RARE")]
    book = Book(f"Every-row field check -- {title}",
                "Every row of each lookup / record dataset read (not a sample): how many rows "
                "carry each field. RARE = in under 0.1% of rows -- the kind of field a sampled "
                "coverage figure shows as 0%. Times UTC.")
    cols = ["Sandbox", "Dataset", "SQL table", "Field (dot notation)", "Type", "Rows read",
            "Rows with a value", "% of rows", "Note"]
    widths = [16, 40, 36, 70, 9, 12, 14, 10, 28]
    book.sheet("Rare fields", cols, rare, widths=widths,
               facts=[("Read", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")),
                      ("What", "Fields with a value in under 0.1% of rows (but at least one)")],
               number_formats={6: "#,##0", 7: "#,##0"}, tab_colour="C00000")
    book.sheet("Every field", cols, results, widths=widths, number_formats={6: "#,##0", 7: "#,##0"})
    book.sheet("Not read", ["Dataset", "SQL table", "Why"], skipped, widths=[40, 36, 80])
    path = book.save(folder / f"Every-row field check - {title} - {day}.xlsx")
    print(f"\n{len(rare)} rare field(s) found; workbook: {path}")
    for r in rare[:40]:
        print(f"  RARE  {r[1][:34]:<34} {r[3][:70]:<70} {r[6]:>6,} of {r[5]:,}")


if __name__ == "__main__":
    main()
