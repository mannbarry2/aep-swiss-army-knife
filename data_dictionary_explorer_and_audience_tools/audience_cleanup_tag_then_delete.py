#!/usr/bin/env python3
"""
data_dictionary_explorer_and_audience_tools/audience_cleanup_tag_then_delete.py  (AEP Swiss Army Knife)
=======================================================================================================
Question it answers: of the audiences on a clean-up list, which can safely be
deleted -- and then, in careful stages, tag them and delete them.

You are handed a spreadsheet of audience NAMES to delete. This tool:

  1. reads the list (columns "Sandbox", "Audience name", "DELETE" -- rows whose
     DELETE cell is y / yes / true / x);
  2. finds each name among every audience in the sandbox (inactive ones too --
     Adobe's default listing hides them);
  3. checks each one is safe to delete. An audience is BLOCKED when it is:
       * a system audience,
       * read by an AJO journey version that is live or still a draft (Adobe
         does not check journeys before a delete -- its own docs say so -- so
         this tool does). Stopped and Finished journeys do not block; they are
         named in the Note column,
       * activated in any destination dataflow, switched on or off,
       * built on by another audience (Adobe refuses that delete anyway; when
         that audience is on the list too, delete it first and the next run
         frees this one),
       * published, ONLY with --block-published (published audiences may be
         deleted by default: Adobe allows it when nothing depends on them);
  4. writes one workbook saying, row by row, what it found and why.

That is the default run, and it is READ-ONLY. Two flags write to AEP, each in
its own run, each saying exactly what it will change first:

  --tag              add the tag (default DESTROY) to every audience that is
                     safe to delete, so a person can review them in the UI.
                     Creates the tag (Uncategorized) if the org has none by
                     that name. Existing tags on the audience are kept.
  --delete --limit=N delete at most N audiences. Only ones that are on the
                     list, safe to delete on THIS run's fresh checks, AND
                     already carry the tag -- so nothing is deleted that was
                     not first tagged and looked at. Each is re-read just
                     before its delete (name unchanged, tag still there), its
                     full definition is saved to a backup file first, and a
                     404 afterwards confirms it is gone.

--limit also works with --tag (try one first: --tag --limit=1).

If the audience list, the journeys or the destinations cannot be read in full,
both writers refuse to run: "nothing found using it" is never claimed on a
partial read.

Writes ONE workbook, overwritten each run, beside the input list unless --out
is given: "Audience clean-up - <client sandbox title>.xlsx". Deleted audiences'
full definitions are appended to output/audience_cleanup_deleted_<sandbox>.jsonl
in the repo (run-to-run state, never synced, gitignored).

Usage (from the repo root):
    python data_dictionary_explorer_and_audience_tools/audience_cleanup_tag_then_delete.py "<credential>" --sandbox=prod --list="<path to list.xlsx>"
    ... --tag --limit=1          # tag one, look at it in the UI
    ... --tag                    # tag every audience that is safe to delete
    ... --delete --limit=10      # delete ten tagged audiences

Times are UTC. Credentials come from the credential loader (keyring first).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from toolkit_internals import credential_loader, output_paths  # noqa: E402
from toolkit_internals.house_style_excel_writer import Book, stable_name  # noqa: E402
from data_dictionary_explorer_and_audience_tools import lineage_sources_journeys_and_destinations as lineage  # noqa: E402

SCRIPT_NAME = "audience_cleanup_tag_then_delete"
SCRIPT_VERSION = "1.0.0"
SCRIPT_DATE = "2026-11-27"
SCRIPT_AUTHOR = "Barry Mann (barrymann.com)"

REPO = Path(__file__).resolve().parents[1]
STATE_DIR = REPO / "output"
IMS_URL = "https://ims-na1.adobelogin.com/ims/token"
DEFAULT_SCOPES = "openid,AdobeID,read_organizations,additional_info.projectedProductContext,session"
AUDIENCES_URL = "https://platform.adobe.io/data/core/ups/audiences"
TAGS_URL = "https://experience.adobe.io/unifiedtags/tags"
YES = {"y", "yes", "true", "x", "1"}
# Journey statuses that no longer use an audience. Everything else (live,
# closed -- still running for those already in it --, draft) blocks a delete.
ENDED_JOURNEY = {"stopped", "finished"}

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger(SCRIPT_NAME)
SSL_CTX = ssl.create_default_context()


class Fatal(Exception):
    pass


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------
class Api:
    def __init__(self, conf: dict, sandbox: str):
        self.conf, self.sandbox = conf, sandbox
        self.token = self._token()

    def _token(self) -> str:
        data = urllib.parse.urlencode({
            "grant_type": "client_credentials", "client_id": self.conf["client_id"],
            "client_secret": self.conf["client_secret"],
            "scope": self.conf.get("scopes") or DEFAULT_SCOPES}).encode()
        req = urllib.request.Request(self.conf.get("oauth_url") or IMS_URL, data=data, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, context=SSL_CTX, timeout=60) as r:
            return json.load(r)["access_token"]

    def headers(self, extra: dict | None = None) -> dict:
        return {"Authorization": f"Bearer {self.token}",
                "x-api-key": self.conf.get("api_key") or self.conf["client_id"],
                "x-gw-ims-org-id": self.conf["org_id"], "x-sandbox-name": self.sandbox,
                "Accept": "application/json", **(extra or {})}

    def call(self, method: str, url: str, body=None, timeout: int = 90, attempts: int = 3):
        """(status, parsed json or None). Reads retry on 5xx / no answer and
        name the endpoint; writes are sent once (a retried write could act
        twice). Raises urllib.error.HTTPError for 4xx."""
        endpoint = url.split("?")[0].replace("https://", "")
        data = json.dumps(body).encode() if body is not None else None
        extra = {"Content-Type": "application/json"} if data is not None else None
        tries = attempts if method == "GET" else 1
        for i in range(1, tries + 1):
            try:
                req = urllib.request.Request(url, data=data, method=method, headers=self.headers(extra))
                with urllib.request.urlopen(req, context=SSL_CTX, timeout=timeout) as r:
                    raw = r.read()
                    return r.status, (json.loads(raw) if raw.strip() else None)
            except urllib.error.HTTPError as e:
                if e.code < 500 or i == tries:
                    raise
                why = f"HTTP {e.code}"
            except (TimeoutError, OSError) as e:
                if i == tries:
                    raise
                why = "no answer in time" if "timed out" in str(e).lower() else type(e).__name__
            log.warning(f"    {endpoint}: {why}; retry {i}/{tries - 1} in {8 * i}s")
            time.sleep(8 * i)

    def get(self, url: str):
        return self.call("GET", url)[1] or {}


def err_text(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        try:
            detail = " ".join(e.read().decode(errors="replace").split())[:240]
        except Exception:
            detail = ""
        return f"HTTP {e.code} {detail}".strip()
    return f"{type(e).__name__}: {e}"


# ----------------------------------------------------------------------------
# Reads
# ----------------------------------------------------------------------------
def read_list(path: Path, sandbox: str) -> list[dict]:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    rows = list(wb.worksheets[0].iter_rows(values_only=True))
    head = None
    for i, r in enumerate(rows[:10]):
        cells = [str(c or "").strip().lower() for c in r]
        if "audience name" in cells:
            head = (i, cells)
            break
    if not head:
        raise Fatal(f"{path.name}: no 'Audience name' column in the first sheet")
    i0, cells = head
    c_name = cells.index("audience name")
    c_sb = cells.index("sandbox") if "sandbox" in cells else None
    c_del = next((j for j, c in enumerate(cells) if c in ("delete", "delete?")), None)
    out = []
    for n, r in enumerate(rows[i0 + 1:], start=i0 + 2):
        name = r[c_name] if c_name < len(r) else None
        if name is None or str(name).strip() == "":
            continue
        listed_sb = str(r[c_sb] or "").strip() if c_sb is not None else ""
        flag = str(r[c_del] or "").strip().lower() if c_del is not None else "y"
        item = {"row": n, "name": str(name), "listed_sandbox": listed_sb, "flag": flag}
        if flag not in YES:
            item["skip"] = f"DELETE column says {flag or '(blank)'!r}"
        elif listed_sb and listed_sb.lower().replace(" ", "-") != sandbox.lower():
            item["skip"] = f"list says sandbox {listed_sb!r}, this run is {sandbox!r}"
        out.append(item)
    return out


def read_audiences(api: Api) -> tuple[list[dict], bool]:
    """Every audience: the default listing (published + draft) plus the
    inactive ones it hides. (audiences, complete)."""
    seen, out, complete = set(), [], True
    for extra in ("", "&property=" + urllib.parse.quote("lifecycleState==inactive")):
        start, total, got, guard = None, None, 0, 0
        while guard < 500:
            guard += 1
            url = f"{AUDIENCES_URL}?limit=100{extra}" + (f"&start={urllib.parse.quote(str(start))}" if start is not None else "")
            page = api.get(url)
            kids = page.get("children") or []
            meta = page.get("_page") or {}
            total = meta.get("totalCount") if total is None else total
            got += len(kids)
            for a in kids:
                if a.get("id") and a["id"] not in seen:
                    seen.add(a["id"])
                    out.append(a)
            start = meta.get("next")
            if not kids or start is None:
                break
        if total is not None and got < int(total):
            log.warning(f"  audience listing{' (inactive)' if extra else ''}: {got} of {total} -- INCOMPLETE")
            complete = False
    return out, complete


def read_tags(api: Api) -> list[dict]:
    tags, start = [], None
    for _ in range(100):
        page = api.get(f"{TAGS_URL}?limit=100" + (f"&start={urllib.parse.quote(str(start))}" if start else ""))
        items = page.get("tags") or []
        tags += items
        start = (page.get("_page") or {}).get("next")
        if not items or not start:
            break
    return tags


UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
QUOTED = re.compile(r"""["']([^"'
]{1,400})["']""")


def read_lineage(api: Api) -> tuple[dict, list[dict], list[str]]:
    """({audience id: usage}, [journey], [what could not be read]) from every
    journey version and destination dataflow. Each journey also carries the
    ids and quoted strings found anywhere in its definition, for the
    belt-and-braces text check (a condition step can name an audience as
    inAudience('name') without the id ever appearing)."""
    errors, journeys, dests, texts = [], [], [], {}

    def get_json(url):
        d = api.get(url)
        if url.startswith(lineage.JOURNEYS_URL + "/"):
            raw = json.dumps(d).replace('\\"', '"')
            texts[urllib.parse.unquote(url.rsplit("/", 1)[1])] = (
                set(m.lower() for m in UUID.findall(raw)), set(QUOTED.findall(raw)))
        return d

    try:
        fs = lineage.read_flow_service(api.get)
        dests = lineage.read_destinations(api.get, fs)
    except Exception as e:
        errors.append(f"destinations: {err_text(e)}")
    try:
        journeys, unreadable = lineage.read_journeys(get_json)
        if unreadable:
            errors.append(f"{unreadable} journey definition(s) could not be read")
    except Exception as e:
        errors.append(f"journeys: {err_text(e)}")
    for j in journeys:
        j["ids"], j["strings"] = texts.get(j["id"], (set(), set()))
    log.info(f"  {len(journeys)} journey version(s) ({sum(j['live'] for j in journeys)} live), "
             f"{len(dests)} destination dataflow(s) read")
    return lineage.usage_by_audience(journeys, dests), journeys, errors


def dependents_map(auds: list[dict]) -> dict[str, set]:
    """{audience id: ids of audiences built on it}: Adobe's own dependents /
    dependencies lists, plus any rule that mentions the id (inSegment,
    segmentMembership)."""
    ids = {a["id"] for a in auds}
    dep: dict[str, set] = {i: set() for i in ids}
    for a in auds:
        for d in a.get("dependents") or []:
            d = str(d.get("id") if isinstance(d, dict) else d)
            if d in ids and d != a["id"]:
                dep[a["id"]].add(d)
        for d in a.get("dependencies") or []:
            d = str(d.get("id") if isinstance(d, dict) else d)
            if d in dep and d != a["id"]:
                dep[d].add(a["id"])
    # A rule that names another audience's id builds on it.
    texts = {a["id"]: json.dumps(a.get("expression") or {}) for a in auds}
    for i in ids:
        for j, t in texts.items():
            if j != i and i in t:
                dep[i].add(j)
    return dep


def eval_type(a: dict) -> str:
    ei = a.get("evaluationInfo") or {}
    for k, label in (("continuous", "Streaming"), ("synchronous", "Edge"), ("batch", "Batch")):
        if (ei.get(k) or {}).get("enabled"):
            return label
    return ""


def utc(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return ""


# ----------------------------------------------------------------------------
# The verdict
# ----------------------------------------------------------------------------
def assess(items, auds, use, journeys, deps, tag_id, block_published):
    by_name: dict[str, list] = {}
    for a in auds:
        by_name.setdefault(a.get("name") or "", []).append(a)
    by_stripped: dict[str, list] = {}
    for a in auds:
        by_stripped.setdefault((a.get("name") or "").strip(), []).append(a)
    names = {a["id"]: a.get("name") or a["id"] for a in auds}
    listed_ids = set()
    for it in items:
        it.update(aud=None, verdict="", why="", note="")
        if it.get("skip"):
            it["verdict"], it["why"] = "SKIPPED", it["skip"]
            continue
        hits = by_name.get(it["name"]) or []
        if not hits:
            hits = by_stripped.get(it["name"].strip()) or []
            if hits:
                it["note"] = "matched ignoring spaces at the ends of the name"
        if not hits:
            it["verdict"], it["why"] = "NOT FOUND", "no audience by this name (already deleted, or renamed)"
            continue
        if len(hits) > 1:
            it["verdict"] = "AMBIGUOUS"
            it["why"] = f"{len(hits)} audiences share this name: " + ", ".join(h["id"] for h in hits)
            continue
        it["aud"] = hits[0]
        listed_ids.add(hits[0]["id"])
    active = [j for j in journeys if str(j["status"]).lower() not in ENDED_JOURNEY]

    def jname(j):
        return f"{j['name']} v{j['version']} ({j['status']})" if j["version"] else f"{j['name']} ({j['status']})"

    for it in items:
        a = it["aud"]
        if not a:
            continue
        why = []
        if a.get("isSystem"):
            why.append("system audience")
        if (a.get("lifecycleState") or "") == "published" and block_published:
            why.append("published")
        u = use.get(a["id"], {})
        jv = u.get("live", []) + u.get("other", [])
        it["live_j"] = list(dict.fromkeys(jname(j) for j in jv if j["live"]))
        it["draft_j"] = list(dict.fromkeys(jname(j) for j in jv if not j["live"]
                                           and str(j["status"]).lower() not in ENDED_JOURNEY))
        it["ended_j"] = list(dict.fromkeys(jname(j) for j in jv if str(j["status"]).lower() in ENDED_JOURNEY))
        # Second check: the id or the exact name anywhere in a journey that has not ended.
        seen = {j["id"] for j in jv}
        nm = a.get("name") or ""
        named = [j for j in active if j["id"] not in seen
                 and (a["id"].lower() in j["ids"] or (nm.strip() and (nm in j["strings"] or nm.strip() in j["strings"])))]
        it["text_live"] = list(dict.fromkeys(jname(j) for j in named if j["live"]))
        it["text_j"] = list(dict.fromkeys(jname(j) for j in named))
        if it["live_j"]:
            why.append(f"feeds {len(it['live_j'])} LIVE journey version(s)")
        if it["draft_j"]:
            why.append(f"read by {len(it['draft_j'])} draft / paused journey version(s)")
        if it["text_live"]:
            why.append(f"named in {len(it['text_live'])} LIVE journey version(s) (text check)")
        if it["text_j"]:
            why.append(f"named in {len(it['text_j'])} journey version(s) that have not ended")
        it["dests"] = [f"{f['destination']} - {f['name']}" + ("" if f["live"] else " (switched off)")
                       for f in u.get("dest_on", []) + u.get("dest_off", [])]
        if it["dests"]:
            why.append(f"activated in {len(it['dests'])} destination dataflow(s)")
        kids = sorted(deps.get(a["id"]) or ())
        it["kids"] = [names.get(k, k) for k in kids]
        it["kids_off"] = [names.get(k, k) for k in kids if k not in listed_ids]
        it["kids_listed"] = sum(k in listed_ids for k in kids)
        if kids:
            why.append(f"built on by {len(kids)} audience(s)"
                       + (f", {it['kids_listed']} of them also on this list -- delete those first"
                          if it["kids_listed"] else ""))
        it["verdict"] = "BLOCKED" if why else "OK TO DELETE"
        it["why"] = " | ".join(why)
        it["tagged"] = bool(tag_id and tag_id in (a.get("tags") or []))
    return items


# ----------------------------------------------------------------------------
# Writes
# ----------------------------------------------------------------------------
def ensure_tag(api: Api, tags: list[dict], name: str) -> str:
    live = [t for t in tags if t.get("name") == name and not t.get("archived")]
    if len(live) > 1:
        raise Fatal(f"{len(live)} tags are named {name!r}; tidy them up in the UI first")
    if live:
        return live[0]["id"]
    log.info(f"  creating tag {name!r} (Uncategorized)")
    try:
        _, made = api.call("POST", TAGS_URL, {"name": name})
    except Exception as e:
        raise Fatal(f"could not create tag {name!r} ({err_text(e)}). Create it once in the UI "
                    f"(any audience > Manage tags) and run again.")
    tid = (made or {}).get("id")
    if not tid:
        raise Fatal(f"tag create returned no id: {made}")
    return tid


def fresh(api: Api, aid: str) -> dict:
    return api.get(f"{AUDIENCES_URL}/{urllib.parse.quote(aid, safe='')}")


def tag_one(api: Api, it: dict, tag_id: str) -> str:
    a = it["aud"]
    try:
        cur = fresh(api, a["id"])
    except Exception as e:
        return f"FAILED to re-read: {err_text(e)}"
    if (cur.get("name") or "") != (a.get("name") or ""):
        return "SKIPPED: name changed since the listing"
    tags = [str(t) for t in cur.get("tags") or []]
    if tag_id in tags:
        return "ALREADY TAGGED"
    try:
        api.call("PATCH", f"{AUDIENCES_URL}/{urllib.parse.quote(a['id'], safe='')}",
                 [{"op": "add", "path": "/tags", "value": tags + [tag_id]}])
        after = fresh(api, a["id"])
    except Exception as e:
        return f"FAILED: {err_text(e)}"
    got = [str(t) for t in after.get("tags") or []]
    if tag_id not in got:
        return "FAILED: tag not there after the PATCH"
    if not set(tags) <= set(got):
        return "TAGGED -- WARNING: an earlier tag went missing, check it in the UI"
    if (after.get("lifecycleState") or "") != (cur.get("lifecycleState") or ""):
        return f"TAGGED -- WARNING: state changed {cur.get('lifecycleState')} -> {after.get('lifecycleState')}"
    return "TAGGED"


def delete_one(api: Api, it: dict, tag_id: str, backup: Path) -> str:
    a = it["aud"]
    url = f"{AUDIENCES_URL}/{urllib.parse.quote(a['id'], safe='')}"
    try:
        cur = fresh(api, a["id"])
    except Exception as e:
        return f"FAILED to re-read: {err_text(e)}"
    if (cur.get("name") or "") != (a.get("name") or ""):
        return "SKIPPED: name changed since the listing"
    if tag_id not in [str(t) for t in cur.get("tags") or []]:
        return "SKIPPED: tag has been taken off"
    if cur.get("dependents"):
        return "SKIPPED: has dependents now"
    backup.parent.mkdir(parents=True, exist_ok=True)
    with backup.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"deleted_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                             "audience": cur}, ensure_ascii=False) + "\n")
    try:
        status, _ = api.call("DELETE", url)
    except Exception as e:
        return f"FAILED: {err_text(e)}"
    try:
        api.call("GET", url, attempts=1)
        return f"DELETE answered {status} but the audience can still be read -- check the UI"
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "DELETED"
        return f"DELETE answered {status}; re-read gave HTTP {e.code}"
    except Exception as e:
        return f"DELETE answered {status}; re-read failed ({type(e).__name__})"


# ----------------------------------------------------------------------------
# Workbook
# ----------------------------------------------------------------------------
def risk(it: dict) -> tuple[str, str, str]:
    """(risk verdict, RAG, question for whoever made the list), worst risk first."""
    v = it["verdict"]
    if v == "NOT FOUND":
        return "NOT FOUND", "GREY", "Not in the sandbox under this name. Already deleted, or renamed?"
    if v == "AMBIGUOUS":
        return "CHECK - name not unique", "AMBER", "Several audiences have this name. Which one (audience id)?"
    if v == "SKIPPED":
        return "SKIPPED", "GREY", it["why"]
    a = it["aud"]
    live_dest = [d for d in it["dests"] if not d.endswith("(switched off)")]
    kids_off_list = len(it["kids"]) - it["kids_listed"]
    if it["live_j"]:
        return ("RISK - feeds a LIVE journey", "RED",
                f"Feeds {len(it['live_j'])} live journey version(s): {it['live_j'][0]}"
                + (" and others" if len(it["live_j"]) > 1 else "") + ". Deleting it breaks a running journey. Why is it on the list?")
    if it.get("text_live"):
        return ("RISK - named in a LIVE journey", "RED",
                f"Named in live journey {it['text_live'][0]} (for example a condition step). "
                f"Deleting it could break that journey. Why is it on the list?")
    if live_dest:
        return ("RISK - sent to a live destination", "RED",
                f"Activated in {live_dest[0]}. Deleting it stops that feed. Is that intended?")
    if a.get("isSystem"):
        return "RISK - system audience", "RED", "A system audience. These are not ours to delete."
    if it["draft_j"]:
        return ("RISK - a draft or paused journey reads it", "RED",
                f"Read by {it['draft_j'][0]}" + (" and others" if len(it["draft_j"]) > 1 else "")
                + ". Is someone still building or pausing that journey?")
    if it["text_j"]:
        return ("RISK - named in a journey that has not ended", "RED",
                f"Named in {it['text_j'][0]} (for example a condition step). Check that journey before deleting.")
    if kids_off_list:
        return ("RISK - other audiences are built on it", "RED",
                f"{kids_off_list} audience(s) NOT on the list are built on it (e.g. "
                f"{it['kids_off'][0]}). Adobe will refuse the delete. Delete or keep those too?")
    if it["dests"]:
        return ("CHECK - in a switched-off destination", "AMBER",
                f"Mapped to {it['dests'][0]}. Adobe refuses the delete while it is mapped; unmap it first?")
    if it["kids"]:
        return ("WAIT - delete the audiences built on it first", "AMBER",
                "Every audience built on it is also on the list. It can go once they have.")
    if v == "BLOCKED":                       # --block-published
        return f"BLOCKED - {it['why']}", "AMBER", ""
    if it["ended_j"]:
        return ("SAFE - only in ended journeys", "GREEN", "")
    return "SAFE", "GREEN", ""


def write_book(path: Path, items, facts, done, tag_name) -> Path | None:
    rows = []
    for it in items:
        a = it.get("aud") or {}
        rv, rr, question = risk(it)
        rows.append([it["row"], it["name"], rv, rr, question, it["verdict"], it["why"],
                     "yes" if it.get("tagged") else ("" if not a else "no"), done.get(a.get("id"), ""),
                     a.get("lifecycleState") or "", eval_type(a) if a else "", a.get("originName") or "",
                     utc(a.get("creationTime")),
                     utc(a.get("updateTime")),
                     len(it.get("live_j") or []), "; ".join(it.get("live_j") or []),
                     "; ".join(it.get("draft_j") or []), "; ".join(it.get("text_j") or []),
                     "; ".join(it.get("ended_j") or []), "; ".join(it.get("dests") or []),
                     "; ".join(it.get("kids") or []), it.get("kids_listed", "") if it.get("kids") else "",
                     a.get("id") or "", it.get("note", "")])
    book = Book(title=f"Audience clean-up -- {facts[0][1]}",
                subtitle=f"Each audience on the clean-up list, and whether it is safe to delete. "
                         f"Only OK TO DELETE audiences are tagged {tag_name} or deleted. Times UTC.")
    tally = Counter(r[2] for r in rows)
    order = sorted(tally, key=lambda k: (["RED", "AMBER", "GREEN", "GREY"].index(
        next(r[3] for r in rows if r[2] == k)), k))
    book.sheet("Summary", cols=["Risk verdict", "RAG", "Audiences"],
               rows=[[k, next(r[3] for r in rows if r[2] == k), tally[k]] for k in order],
               widths=[48, 9, 12], facts=facts, rag_col=2)
    book.sheet("Audiences", cols=["List row", "Audience name", "Risk verdict", "RAG",
                                  "Question for whoever made the list", "Can delete?", "Why (all reasons)",
                                  f"Tagged {tag_name}",
                                  "This run", "Lifecycle", "Evaluation", "Origin", "Created (UTC)",
                                  "Last changed (UTC)", "Live journeys (count)", "Live journeys",
                                  "Draft / paused journeys", "Named in a journey not ended (text check)",
                                  "Ended journeys (Stopped / Finished) -- do not block",
                                  "Destinations", "Built on by (audiences)", "...of those, on this list",
                                  "Audience id", "Note"],
               rows=rows, widths=[8, 50, 40, 9, 60, 15, 50, 10, 26, 11, 11, 16, 17, 17, 10, 45, 45, 40,
                                  45, 40, 40, 10, 38, 30],
               rag_col=4, wrap_cols=(5, 7))
    return book.save(path)


# ----------------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("Usage")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("credential", nargs="?", help="credential name in the keyring")
    ap.add_argument("--sandbox", required=True)
    ap.add_argument("--list", required=True, type=Path, help="the clean-up list (.xlsx)")
    ap.add_argument("--tag-name", default="DESTROY")
    ap.add_argument("--tag", action="store_true", help="WRITES: tag every audience that is safe to delete")
    ap.add_argument("--delete", action="store_true", help="WRITES: delete tagged, safe audiences (needs --limit)")
    ap.add_argument("--limit", type=int, default=0, help="at most this many writes this run")
    ap.add_argument("--block-published", action="store_true", help="also block published audiences")
    ap.add_argument("--out", type=Path, help="folder for the workbook (default: beside the list)")
    a = ap.parse_args(argv)
    if a.tag and a.delete:
        ap.error("--tag and --delete are separate runs")
    if a.delete and a.limit < 1:
        ap.error("--delete needs --limit=N")
    if not a.list.exists():
        ap.error(f"no such file: {a.list}")

    service = credential_loader.resolve_service(a.credential)
    conf = credential_loader.load_creds(service)
    # 'Acme UK Prod' from config.json's client list; the credential name says nothing about the data.
    client = output_paths.sandbox_title(conf["org_id"], a.sandbox)
    mode = "DELETE" if a.delete else ("TAG" if a.tag else "read-only check")
    log.info(f"{SCRIPT_NAME} v{SCRIPT_VERSION} -- {mode} -- sandbox {a.sandbox} -- credential {service}")
    log.info("  about 1,500 reads (audiences, tags, every journey version, destination dataflows): a few minutes")

    items = read_list(a.list, a.sandbox)
    log.info(f"  list: {len(items)} row(s), {sum(not i.get('skip') for i in items)} to check")
    api = Api(conf, a.sandbox)
    auds, complete = read_audiences(api)
    log.info(f"  {len(auds)} audience(s) in {a.sandbox}{'' if complete else ' -- INCOMPLETE'}")
    tags = read_tags(api)
    tag = next((t for t in tags if t.get("name") == a.tag_name and not t.get("archived")), None)
    use, journeys, lineage_errors = read_lineage(api)
    deps = dependents_map(auds)
    assess(items, auds, use, journeys, deps, tag and tag["id"], a.block_published)

    problems = ([] if complete else ["audience list incomplete"]) + lineage_errors
    done: dict[str, str] = {}
    ok = [it for it in items if it["verdict"] == "OK TO DELETE"]
    if (a.tag or a.delete) and problems:
        log.error("  REFUSING TO WRITE -- could not read everything: " + "; ".join(problems))
        mode += " (refused)"
    elif a.tag:
        todo = [it for it in ok if not it.get("tagged")][: a.limit or None]
        log.info(f"  WILL ADD tag {a.tag_name!r} to {len(todo)} audience(s) (existing tags kept):")
        for it in todo:
            log.info(f"    {it['aud']['id']}  {it['name']}")
        tag_id = tag["id"] if tag else ensure_tag(api, tags, a.tag_name)
        for n, it in enumerate(todo, 1):
            done[it["aud"]["id"]] = r = tag_one(api, it, tag_id)
            it["tagged"] = it.get("tagged") or r.startswith(("TAGGED", "ALREADY"))
            log.info(f"  [{n}/{len(todo)}] {r}: {it['name']}")
    elif a.delete:
        if not tag:
            log.error(f"  no tag {a.tag_name!r} in the org -- nothing has been tagged, so nothing is deleted")
        else:
            todo = [it for it in ok if it.get("tagged")][: a.limit]
            backup = STATE_DIR / f"audience_cleanup_deleted_{a.sandbox}.jsonl"
            log.info(f"  WILL DELETE {len(todo)} audience(s) (tagged {a.tag_name}, safe on this run's checks); "
                     f"definitions backed up to {backup}:")
            for it in todo:
                log.info(f"    {it['aud']['id']}  {it['name']}")
            for n, it in enumerate(todo, 1):
                done[it["aud"]["id"]] = r = delete_one(api, it, tag["id"], backup)
                log.info(f"  [{n}/{len(todo)}] {r}: {it['name']}")

    tally = Counter(it["verdict"] for it in items)
    facts = [("Sandbox", f"{client} ({a.sandbox})"), ("List", a.list.name), ("Run", mode),
             ("When (UTC)", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")),
             ("Audiences in sandbox", len(auds)),
             ("Journey versions checked", f"{len(journeys)} ({sum(j['live'] for j in journeys)} live)"),
             ("On the list AND feeding a live journey", sum(1 for it in items if it.get("live_j") or it.get("text_live"))),
             ("On the list AND named in a journey not ended (text check)", sum(1 for it in items if it.get("text_j"))),
             ("Tagged " + a.tag_name, sum(1 for it in items if it.get("tagged"))),
             ("Written this run", ", ".join(f"{k} {v}" for k, v in Counter(
                 v.split(":")[0].split(" --")[0] for v in done.values()).items()) or "nothing"),
             ("Could not read", "; ".join(problems) or "nothing -- full read"),
             ("Tool", f"{SCRIPT_NAME} v{SCRIPT_VERSION} ({SCRIPT_AUTHOR})")]
    out_dir = a.out or a.list.parent
    path = write_book(out_dir / f"{stable_name(f'Audience clean-up - {client}')}.xlsx",
                      items, facts, done, a.tag_name)
    log.info("  " + ", ".join(f"{k} {v}" for k, v in tally.most_common()))
    log.info(f"  workbook: {path}")
    return 1 if problems and (a.tag or a.delete) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Fatal as e:
        log.error(f"STOPPED: {e}")
        sys.exit(2)
