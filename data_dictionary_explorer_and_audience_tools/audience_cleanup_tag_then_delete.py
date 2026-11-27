#!/usr/bin/env python3
"""
data_dictionary_explorer_and_audience_tools/audience_cleanup_tag_then_delete.py  (AEP Swiss Army Knife)
=======================================================================================================
Question it answers: of the audiences on a clean-up list, which can be
unpublished or deleted without breaking anything live -- and then, in careful
stages, tag them, unpublish them, and delete them.

You are handed a spreadsheet of audience NAMES to delete. This tool:

  1. reads the list (columns "Sandbox", "Audience name", "DELETE" -- rows whose
     DELETE cell is y / yes / true / x);
  2. finds each name among every audience in the sandbox (inactive ones too --
     Adobe's default listing hides them);
  3. checks each one against what is LIVE. An audience is BLOCKED when:
       * a live AJO journey uses it -- read directly (Read Audience, Audience
         Qualification) or named anywhere in the definition, such as an
         inAudience("name") condition, which carries no audience id. Adobe does
         not check journeys before an unpublish or delete; this tool does;
       * an audience built on it, at ANY depth, feeds a live journey (the chain
         is written out: audience <- built on by ... <- journey);
       * it is activated in a destination dataflow;
       * an active audience NOT on the list is built on it (Adobe refuses), or
         one on the list that is built on it is blocked itself;
       * a system audience; or published, ONLY with --block-published.
     Journeys that are not live (draft, stopped, finished, paused) do not
     block; they are listed in their own column. Live = Live/Deployed, and
     Closed (no new entrants, still running for those already in it);
  4. writes one workbook: a risk verdict per row and a question to put back to
     whoever made the list.

That is the default run, and it is READ-ONLY. These flags write to AEP, each in
its own run, each saying exactly what it will change first:

  --tag              add the tag (default DESTROY) to every CLEAR audience, so
                     a person can review them in the UI. Creates the tag
                     (Uncategorized) if the org has none. Other tags are kept.
  --unpublish        make tagged CLEAR audiences inactive (Adobe's
                     lifecycleState PATCH), audiences built on others first.
                     Each one's previous state is written to
                     output/audience_cleanup_unpublished_<sandbox>.jsonl
                     BEFORE the change.
  --republish        undo: put every audience in that file back to the state
                     it had. Needs no list.
  --delete --limit=N delete at most N tagged CLEAR audiences that are already
                     unpublished and have nothing built on them. Each is re-read first, its full definition saved
                     to output/audience_cleanup_deleted_<sandbox>.jsonl, and a
                     404 afterwards confirms it is gone.
  --unblock          Adobe will not unpublish an audience while ANY audience
                     is built on it, even an inactive one. For each tagged
                     CLEAR audience still published whose whole family below
                     it is on the list (tagged, CLEAR): delete the unpublished
                     audiences at the bottom, then unpublish the one above,
                     in rounds until nothing changes. A family with any
                     audience NOT on the list is left entirely alone. Top
                     parents are unpublished, not deleted.

--limit works with every writer (try one first: --unpublish --limit=1).

If the audience list, the journeys or the destinations cannot be read in full,
the writers refuse to run.

Writes ONE workbook, overwritten each run, beside the input list unless --out
is given: "Audience clean-up - <client sandbox title>.xlsx".

Usage (from the repo root):
    python data_dictionary_explorer_and_audience_tools/audience_cleanup_tag_then_delete.py "<credential>" --sandbox=prod --list="<path to list.xlsx>"
    ... --tag                    # tag every CLEAR audience
    ... --unpublish --limit=1    # unpublish one, look at it
    ... --unpublish              # unpublish the rest
    ... --republish              # undo the unpublish
    ... --delete --limit=10      # delete ten
    ... --unblock                # clear the children that hold parents published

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
SCRIPT_VERSION = "1.2.0"
SCRIPT_DATE = "2026-11-27"
SCRIPT_AUTHOR = "Barry Mann (barrymann.com)"

REPO = Path(__file__).resolve().parents[1]
STATE_DIR = REPO / "output"
IMS_URL = "https://ims-na1.adobelogin.com/ims/token"
DEFAULT_SCOPES = "openid,AdobeID,read_organizations,additional_info.projectedProductContext,session"
AUDIENCES_URL = "https://platform.adobe.io/data/core/ups/audiences"
TAGS_URL = "https://experience.adobe.io/unifiedtags/tags"
YES = {"y", "yes", "true", "x", "1"}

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
def jname(j: dict) -> str:
    return f"{j['name']} v{j['version']} ({j['status']})" if j.get("version") else f"{j['name']} ({j['status']})"


def live_use(auds, use, journeys) -> dict[str, list]:
    """{audience id: [live journey versions that use it]} for EVERY audience in
    the sandbox -- read directly (Read Audience / Audience Qualification) or
    named anywhere in the definition (an inAudience("name") condition)."""
    live = [j for j in journeys if j["live"]]
    out: dict[str, list] = {}
    for a in auds:
        u = use.get(a["id"], {})
        direct = {x["id"] for x in u.get("live", [])}
        hits = [jname(j) for j in u.get("live", [])]
        nm = a.get("name") or ""
        for j in live:
            if j["id"] in direct:
                continue
            if a["id"].lower() in j["ids"] or (nm.strip() and (nm in j["strings"] or nm.strip() in j["strings"])):
                hits.append(jname(j) + " -- named in a condition")
        if hits:
            out[a["id"]] = list(dict.fromkeys(hits))
    return out


def chain_to_live(aid: str, deps: dict, live: dict, names: dict, state: dict) -> list[str]:
    """Shortest chain from an audience, up through the audiences built on it
    (any depth), to one that a live journey uses -- or [] when none does.
    Inactive audiences are skipped: they are not evaluated, so feed nothing."""
    from collections import deque
    prev, q = {aid: None}, deque([aid])
    while q:
        cur = q.popleft()
        for k in sorted(deps.get(cur) or ()):
            if k in prev or state.get(k) == "inactive":
                continue
            prev[k] = cur
            if k in live:
                path, n = [], k
                while n is not None:
                    path.append(names.get(n, n))
                    n = prev[n]
                return list(reversed(path)) + [live[k][0].split(" -- ")[0]]
            q.append(k)
    return []


def assess(items, auds, use, journeys, deps, tag_id, block_published):
    """Match each list row to one audience and decide CLEAR or BLOCKED.

    BLOCKED (each is a risk to put back to whoever made the list):
      * a LIVE journey uses it -- read directly or named in a condition;
      * an audience built on it, at any depth, feeds a live journey;
      * it is activated in a destination dataflow;
      * an active audience NOT on the list is built on it (Adobe refuses);
      * an audience on the list that is built on it is itself blocked;
      * a system audience; published, with --block-published.
    Journeys that are not live (draft, stopped, finished, paused) do not block."""
    by_name: dict[str, list] = {}
    by_stripped: dict[str, list] = {}
    for a in auds:
        by_name.setdefault(a.get("name") or "", []).append(a)
        by_stripped.setdefault((a.get("name") or "").strip(), []).append(a)
    names = {a["id"]: a.get("name") or a["id"] for a in auds}
    state = {a["id"]: a.get("lifecycleState") or "" for a in auds}
    live = live_use(auds, use, journeys)
    listed: dict[str, dict] = {}
    for it in items:
        it.update(aud=None, verdict="", why="", note="", reasons=[])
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
        listed[hits[0]["id"]] = it

    for aid, it in listed.items():
        a, r = it["aud"], it["reasons"]
        u = use.get(aid, {})
        jv = u.get("live", []) + u.get("other", [])
        it["live_j"] = live.get(aid, [])
        it["other_j"] = list(dict.fromkeys(jname(j) for j in jv if not j["live"]))
        it["chain"] = [] if it["live_j"] else chain_to_live(aid, deps, live, names, state)
        it["dests"] = [f"{f['destination']} - {f['name']}" + ("" if f["live"] else " (switched off)")
                       for f in u.get("dest_on", []) + u.get("dest_off", [])]
        kids = [k for k in sorted(deps.get(aid) or ()) if state.get(k) != "inactive"]
        it["kids"] = [names.get(k, k) for k in kids]
        it["kid_ids"] = [k for k in kids if k in listed]
        it["kids_off"] = [names.get(k, k) for k in kids if k not in listed]
        if it["live_j"]:
            r.append(("live", f"used by {len(it['live_j'])} LIVE journey version(s)"))
        if it["chain"]:
            r.append(("chain", "an audience built on it feeds a LIVE journey: " + " <- ".join(it["chain"])))
        if any(not d.endswith("(switched off)") for d in it["dests"]):
            r.append(("dest", "sent to a live destination"))
        elif it["dests"]:
            r.append(("dest_off", "mapped to a switched-off destination"))
        if a.get("isSystem"):
            r.append(("system", "system audience"))
        if it["kids_off"]:
            r.append(("kids_off", f"{len(it['kids_off'])} active audience(s) NOT on the list are built on it"))
        if state.get(aid) == "published" and block_published:
            r.append(("published", "published"))

    # Builders all on the list: this one is clear only when every one of them is.
    changed = True
    while changed:
        changed = False
        for aid, it in listed.items():
            if it["reasons"] or it.get("_blocked_by_kid"):
                continue
            bad = [k for k in it["kid_ids"] if listed[k]["reasons"] or listed[k].get("_blocked_by_kid")]
            if bad:
                it["_blocked_by_kid"] = names.get(bad[0], bad[0])
                changed = True
    for it in listed.values():
        if it.get("_blocked_by_kid"):
            it["reasons"].append(("kid_blocked", f"built on by {it['_blocked_by_kid']}, which is at risk"))
        it["verdict"] = "BLOCKED" if it["reasons"] else "CLEAR"
        it["why"] = " | ".join(w for _, w in it["reasons"])
        it["tagged"] = bool(tag_id and tag_id in (it["aud"].get("tags") or []))
    return items


def risk(it: dict) -> tuple[str, str, str]:
    """(risk verdict, RAG, question for whoever made the list), worst first."""
    v = it["verdict"]
    if v == "NOT FOUND":
        return "NOT FOUND", "GREY", "Not in the sandbox under this name. Already deleted, or renamed?"
    if v == "AMBIGUOUS":
        return "CHECK - name not unique", "AMBER", "Several audiences have this name. Which one (audience id)?"
    if v == "SKIPPED":
        return "SKIPPED", "GREY", it["why"]
    k = {kind for kind, _ in it["reasons"]}
    if "live" in k:
        j = it["live_j"][0]
        how = "names it in a condition step" if "named in a condition" in j else "uses it"
        return ("RISK - used by a LIVE journey", "RED",
                f"Live journey {j.split(' -- ')[0]} {how}"
                + (f" (and {len(it['live_j']) - 1} more)" if len(it["live_j"]) > 1 else "")
                + ". Unpublishing it breaks a running journey. Why is it on the list?")
    if "chain" in k:
        return ("RISK - feeds a LIVE journey through another audience", "RED",
                "Feeds a live journey through: " + " <- ".join(it["chain"])
                + ". Unpublishing it breaks that journey. Why is it on the list?")
    if "dest" in k:
        return ("RISK - sent to a live destination", "RED",
                "Activated to a live destination. Is stopping that feed intended?")
    if "system" in k:
        return "RISK - system audience", "RED", "A system audience. Not ours to remove."
    if "kids_off" in k:
        return ("RISK - other audiences are built on it", "RED",
                f"{len(it['kids_off'])} active audience(s) NOT on the list are built on it "
                f"(e.g. {it['kids_off'][0]}). Adobe will refuse. Remove those too, or keep this one?")
    if "kid_blocked" in k:
        return ("RISK - built on by an audience at risk", "RED",
                f"{it['_blocked_by_kid']} is built on it and is at risk itself. Resolve that one first.")
    if "dest_off" in k:
        return "CHECK - in a switched-off destination", "AMBER", "Still mapped to a destination. Unmap it first?"
    if "published" in k:
        return "BLOCKED - published", "AMBER", ""
    if (it["aud"].get("lifecycleState") or "") == "inactive":
        return "CLEAR - already unpublished", "GREEN", ""
    if it["kid_ids"]:
        return "CLEAR - after the audiences built on it", "GREEN", ""
    return "CLEAR", "GREEN", ""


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


def aud_url(aid: str) -> str:
    return f"{AUDIENCES_URL}/{urllib.parse.quote(aid, safe='')}"


def fresh(api: Api, aid: str) -> dict:
    return api.get(aud_url(aid))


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
        api.call("PATCH", aud_url(a["id"]), [{"op": "add", "path": "/tags", "value": tags + [tag_id]}])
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


def set_state(api: Api, aid: str, value: str) -> str:
    """PATCH lifecycleState (Adobe's own documented example) and read it back."""
    try:
        api.call("PATCH", aud_url(aid), [{"op": "add", "path": "/lifecycleState", "value": value}])
        got = fresh(api, aid).get("lifecycleState") or ""
    except Exception as e:
        return f"FAILED: {err_text(e)}"
    return "OK" if got == value else f"FAILED: state is {got!r} after the PATCH"


def unpublish_one(api: Api, it: dict, tag_id: str, record: Path) -> str:
    a = it["aud"]
    try:
        cur = fresh(api, a["id"])
    except Exception as e:
        return f"FAILED to re-read: {err_text(e)}"
    if (cur.get("name") or "") != (a.get("name") or ""):
        return "SKIPPED: name changed since the listing"
    if tag_id not in [str(t) for t in cur.get("tags") or []]:
        return "SKIPPED: tag has been taken off"
    before = cur.get("lifecycleState") or ""
    if before == "inactive":
        return "ALREADY UNPUBLISHED"
    record.parent.mkdir(parents=True, exist_ok=True)
    with record.open("a", encoding="utf-8") as fh:            # written BEFORE the change
        fh.write(json.dumps({"utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                             "id": a["id"], "name": a.get("name"), "previous": before},
                            ensure_ascii=False) + "\n")
    r = set_state(api, a["id"], "inactive")
    return "UNPUBLISHED" if r == "OK" else r


def unpublish_in_order(api: Api, todo: list[dict], tag_id: str, record: Path, limit: int) -> dict:
    """Audiences built on others go first: Adobe will not deactivate an
    audience while an active audience is built on it."""
    done, pending, out, n = set(), {it["aud"]["id"]: it for it in todo}, {}, 0
    while pending and (not limit or n < limit):
        ready = [aid for aid, it in pending.items() if all(k in done for k in it["kid_ids"])]
        if not ready:
            break
        for aid in ready:
            if limit and n >= limit:
                break
            it = pending.pop(aid)
            n += 1
            out[aid] = r = unpublish_one(api, it, tag_id, record)
            if r in ("UNPUBLISHED", "ALREADY UNPUBLISHED"):
                done.add(aid)
            log.info(f"  [{n}] {r}: {it['name']}")
    if not limit or n < limit:
        for aid in pending:
            out[aid] = "SKIPPED: an audience built on it was not unpublished"
    return out


def republish(api: Api, record: Path, limit: int) -> dict:
    """Undo --unpublish: put each audience back to the state it had, newest
    first, so an audience goes back before the ones built on it."""
    if not record.exists():
        raise Fatal(f"nothing to undo: {record} does not exist")
    rows = [json.loads(x) for x in record.read_text(encoding="utf-8").splitlines() if x.strip()]
    out, seen = {}, set()
    for r in reversed(rows):
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        if limit and len(out) >= limit:
            break
        res = set_state(api, r["id"], r["previous"] or "published")
        out[r["id"]] = f"PUT BACK to {r['previous']}" if res == "OK" else res
        log.info(f"  {out[r['id']]}: {r['name']}")
    return out


def delete_one(api: Api, it: dict, tag_id: str, backup: Path) -> str:
    a = it["aud"]
    url = aud_url(a["id"])
    try:
        cur = fresh(api, a["id"])
    except Exception as e:
        return f"FAILED to re-read: {err_text(e)}"
    if (cur.get("name") or "") != (a.get("name") or ""):
        return "SKIPPED: name changed since the listing"
    if tag_id not in [str(t) for t in cur.get("tags") or []]:
        return "SKIPPED: tag has been taken off"
    if cur.get("dependents"):
        return "SKIPPED: other audiences are built on it"
    if (cur.get("lifecycleState") or "") != "inactive":
        return "SKIPPED: not unpublished yet (--unpublish first)"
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


def descendants(aid: str, deps: dict) -> set:
    seen, todo = set(), list(deps.get(aid) or ())
    while todo:
        k = todo.pop()
        if k not in seen and k != aid:
            seen.add(k)
            todo += list(deps.get(k) or ())
    return seen


def unblock(api: Api, mine: list[dict], tag_id: str, record: Path, backup: Path, rounds: int = 8) -> dict:
    """Clear what holds a listed parent published: delete the listed,
    unpublished audiences at the bottom of its family, then unpublish the
    audiences above them, round by round. A family that reaches ANY audience
    not in `mine` (tagged, CLEAR, on the list) is never touched. `mine` is the
    only set written to."""
    listed = {it["aud"]["id"]: it for it in mine}
    out: dict[str, str] = {}
    for rnd in range(1, rounds + 1):
        auds, complete = read_audiences(api)
        if not complete:
            log.error(f"  round {rnd}: audience list incomplete -- stopping")
            break
        state = {a["id"]: a.get("lifecycleState") or "" for a in auds}
        deps = dependents_map(auds)
        held = [i for i in listed if state.get(i) not in (None, "inactive") and deps.get(i)]
        fams = {}
        for p in held:
            fam = descendants(p, deps)
            off = [k for k in fam if k not in listed]
            if off:
                out[p] = f"LEFT: {len(off)} audience(s) built on it are not on the list"
                continue
            fams[p] = fam
        doomed = sorted({k for fam in fams.values() for k in fam
                         if state.get(k) == "inactive" and not deps.get(k)},
                        key=lambda k: listed[k]["name"])
        ready = sorted([p for p, fam in fams.items() if all(k in doomed for k in fam)],
                       key=lambda p: listed[p]["name"])
        if not doomed:
            break
        log.info(f"  ROUND {rnd}: WILL DELETE {len(doomed)} unpublished audience(s) at the bottom of a family, "
                 f"then UNPUBLISH up to {len(ready)} above them (backups: {backup.name}, {record.name})")
        gone = set()
        for n, k in enumerate(doomed, 1):
            out[k] = r = delete_one(api, listed[k], tag_id, backup)
            if r == "DELETED":
                gone.add(k)
            log.info(f"    del [{n}/{len(doomed)}] {r}: {listed[k]['name']}")
        moved = 0
        for p in ready:
            if not all(k in gone for k in fams[p]):
                out[p] = "SKIPPED: an audience built on it was not deleted"
                continue
            out[p] = r = unpublish_one(api, listed[p], tag_id, record)
            moved += r == "UNPUBLISHED"
            log.info(f"    unpub {r}: {listed[p]['name']}")
        if not gone and not moved:
            break
    return out


# ----------------------------------------------------------------------------
# Workbook
# ----------------------------------------------------------------------------
def write_book(path: Path, items, facts, done, tag_name) -> Path | None:
    rows = []
    for it in items:
        a = it.get("aud") or {}
        rv, rr, question = risk(it)
        rows.append([it["row"], it["name"], rv, rr, question, it["why"],
                     "yes" if it.get("tagged") else ("" if not a else "no"), done.get(a.get("id"), ""),
                     a.get("lifecycleState") or "", eval_type(a) if a else "", a.get("originName") or "",
                     utc(a.get("creationTime")), utc(a.get("updateTime")),
                     len(it.get("live_j") or []), "; ".join(it.get("live_j") or []),
                     " <- ".join(it.get("chain") or []),
                     "; ".join(it.get("other_j") or []), "; ".join(it.get("dests") or []),
                     "; ".join(it.get("kids") or []), len(it.get("kid_ids") or []) if it.get("kids") else "",
                     a.get("id") or "", it.get("note", "")])
    book = Book(title=f"Audience clean-up -- {facts[0][1]}",
                subtitle=f"Each audience on the clean-up list and whether it can be unpublished without "
                         f"breaking a live journey. Only CLEAR audiences are tagged {tag_name}, unpublished "
                         f"or deleted. Times UTC.")
    tally = Counter(r[2] for r in rows)
    rank = ["RED", "AMBER", "GREEN", "GREY"]
    order = sorted(tally, key=lambda k: (rank.index(next(r[3] for r in rows if r[2] == k)), k))
    book.sheet("Summary", cols=["Risk verdict", "RAG", "Audiences"],
               rows=[[k, next(r[3] for r in rows if r[2] == k), tally[k]] for k in order],
               widths=[52, 9, 12], facts=facts, rag_col=2)
    book.sheet("Audiences", cols=["List row", "Audience name", "Risk verdict", "RAG",
                                  "Question for whoever made the list", "Why (all reasons)",
                                  f"Tagged {tag_name}", "This run", "Lifecycle", "Evaluation", "Origin",
                                  "Created (UTC)", "Last changed (UTC)", "Live journeys (count)",
                                  "Live journeys using it",
                                  "Feeds a live journey through (audience <- built on by ... <- journey)",
                                  "Journeys not live (do not block)", "Destinations",
                                  "Active audiences built on it", "...of those, on this list",
                                  "Audience id", "Note"],
               rows=rows, widths=[8, 50, 44, 9, 60, 50, 10, 26, 11, 11, 16, 17, 17, 10, 50, 60, 45, 40,
                                  40, 10, 38, 30],
               rag_col=4, wrap_cols=(5, 6))
    return book.save(path)


# ----------------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("Usage")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("credential", nargs="?", help="credential name in the keyring")
    ap.add_argument("--sandbox", required=True)
    ap.add_argument("--list", type=Path, help="the clean-up list (.xlsx)")
    ap.add_argument("--tag-name", default="DESTROY")
    ap.add_argument("--tag", action="store_true", help="WRITES: tag every CLEAR audience")
    ap.add_argument("--unpublish", action="store_true", help="WRITES: make tagged CLEAR audiences inactive")
    ap.add_argument("--republish", action="store_true", help="WRITES: undo --unpublish from its record file")
    ap.add_argument("--delete", action="store_true", help="WRITES: delete tagged CLEAR audiences (needs --limit)")
    ap.add_argument("--unblock", action="store_true",
                    help="WRITES: delete listed children that hold a listed parent published, then unpublish it")
    ap.add_argument("--limit", type=int, default=0, help="at most this many writes this run")
    ap.add_argument("--block-published", action="store_true", help="also block published audiences")
    ap.add_argument("--out", type=Path, help="folder for the workbook (default: beside the list)")
    a = ap.parse_args(argv)
    if sum((a.tag, a.unpublish, a.republish, a.delete, a.unblock)) > 1:
        ap.error("--tag, --unpublish, --republish, --delete and --unblock are separate runs")
    if a.delete and a.limit < 1:
        ap.error("--delete needs --limit=N")
    if not a.republish and (not a.list or not a.list.exists()):
        ap.error(f"--list is needed and must exist: {a.list}")

    service = credential_loader.resolve_service(a.credential)
    conf = credential_loader.load_creds(service)
    # 'Acme UK Prod' from config.json's client list; the credential name says nothing about the data.
    client = output_paths.sandbox_title(conf["org_id"], a.sandbox)
    record = STATE_DIR / f"audience_cleanup_unpublished_{a.sandbox}.jsonl"
    api = Api(conf, a.sandbox)
    if a.republish:
        log.info(f"{SCRIPT_NAME} v{SCRIPT_VERSION} -- REPUBLISH (undo) -- sandbox {a.sandbox} -- from {record}")
        out = republish(api, record, a.limit)
        log.info(f"  {len(out)} audience(s) handled")
        return 0

    mode = "UNBLOCK" if a.unblock else "DELETE" if a.delete else "UNPUBLISH" if a.unpublish else "TAG" if a.tag else "read-only check"
    log.info(f"{SCRIPT_NAME} v{SCRIPT_VERSION} -- {mode} -- sandbox {a.sandbox} -- credential {service}")
    log.info("  about 1,500 reads (audiences, tags, every journey version, destination dataflows): a few minutes")
    items = read_list(a.list, a.sandbox)
    log.info(f"  list: {len(items)} row(s), {sum(not i.get('skip') for i in items)} to check")
    auds, complete = read_audiences(api)
    log.info(f"  {len(auds)} audience(s) in {a.sandbox}{'' if complete else ' -- INCOMPLETE'}")
    tags = read_tags(api)
    tag = next((t for t in tags if t.get("name") == a.tag_name and not t.get("archived")), None)
    use, journeys, lineage_errors = read_lineage(api)
    deps = dependents_map(auds)
    assess(items, auds, use, journeys, deps, tag and tag["id"], a.block_published)

    problems = ([] if complete else ["audience list incomplete"]) + lineage_errors
    done: dict[str, str] = {}
    clear = [it for it in items if it["verdict"] == "CLEAR"]
    writing = a.tag or a.unpublish or a.delete or a.unblock
    if writing and problems:
        log.error("  REFUSING TO WRITE -- could not read everything: " + "; ".join(problems))
        mode += " (refused)"
    elif a.tag:
        todo = [it for it in clear if not it.get("tagged")][: a.limit or None]
        log.info(f"  WILL ADD tag {a.tag_name!r} to {len(todo)} audience(s) (existing tags kept):")
        for it in todo:
            log.info(f"    {it['aud']['id']}  {it['name']}")
        tag_id = tag["id"] if tag else ensure_tag(api, tags, a.tag_name)
        for n, it in enumerate(todo, 1):
            done[it["aud"]["id"]] = r = tag_one(api, it, tag_id)
            it["tagged"] = it.get("tagged") or r.startswith(("TAGGED", "ALREADY"))
            log.info(f"  [{n}/{len(todo)}] {r}: {it['name']}")
    elif (a.unpublish or a.delete or a.unblock) and not tag:
        log.error(f"  no tag {a.tag_name!r} in the org -- nothing has been tagged, so nothing is changed")
    elif a.unblock:
        backup = STATE_DIR / f"audience_cleanup_deleted_{a.sandbox}.jsonl"
        mine = [it for it in clear if it.get("tagged")]
        log.info(f"  UNBLOCK: only the {len(mine)} audience(s) on the list, tagged {a.tag_name} and CLEAR are "
                 f"touched; any family reaching an audience outside them is left alone.")
        done = unblock(api, mine, tag["id"], record, backup)
        left = sum(1 for r in done.values() if r.startswith("LEFT"))
        log.info(f"  deleted {sum(r == 'DELETED' for r in done.values())}, unpublished "
                 f"{sum(r == 'UNPUBLISHED' for r in done.values())}, left alone (family not all on the list) {left}")
    elif a.unpublish:
        todo = [it for it in clear if it.get("tagged") and (it["aud"].get("lifecycleState") or "") != "inactive"]
        log.info(f"  WILL UNPUBLISH (make inactive) up to {a.limit or len(todo)} of {len(todo)} audience(s), "
                 f"tagged {a.tag_name} and CLEAR on this run's checks. Previous states go to {record}; "
                 f"--republish puts them back.")
        done = unpublish_in_order(api, todo, tag["id"], record, a.limit)
    elif a.delete:
        todo = [it for it in clear if it.get("tagged") and not it["kids"]
                and (it["aud"].get("lifecycleState") or "") == "inactive"][: a.limit]
        backup = STATE_DIR / f"audience_cleanup_deleted_{a.sandbox}.jsonl"
        log.info(f"  WILL DELETE {len(todo)} audience(s) (tagged {a.tag_name}, CLEAR, unpublished, nothing "
                 f"built on them); "
                 f"definitions backed up to {backup}:")
        for it in todo:
            log.info(f"    {it['aud']['id']}  {it['name']}")
        for n, it in enumerate(todo, 1):
            done[it["aud"]["id"]] = r = delete_one(api, it, tag["id"], backup)
            log.info(f"  [{n}/{len(todo)}] {r}: {it['name']}")

    facts = [("Sandbox", f"{client} ({a.sandbox})"), ("List", a.list.name), ("Run", mode),
             ("When (UTC)", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")),
             ("Audiences in sandbox", len(auds)),
             ("Journey versions checked", f"{len(journeys)} ({sum(j['live'] for j in journeys)} live)"),
             ("On the list AND used by a live journey", sum(1 for it in items if it.get("live_j"))),
             ("On the list AND feeding a live journey through another audience",
              sum(1 for it in items if it.get("chain"))),
             ("Tagged " + a.tag_name, sum(1 for it in items if it.get("tagged"))),
             ("Written this run", ", ".join(f"{k} {v}" for k, v in Counter(
                 v.split(":")[0].split(" --")[0] for v in done.values()).items()) or "nothing"),
             ("Could not read", "; ".join(problems) or "nothing -- full read"),
             ("Tool", f"{SCRIPT_NAME} v{SCRIPT_VERSION} ({SCRIPT_AUTHOR})")]
    out_dir = a.out or a.list.parent
    path = write_book(out_dir / f"{stable_name(f'Audience clean-up - {client}')}.xlsx", items, facts, done,
                      a.tag_name)
    log.info("  " + ", ".join(f"{k} {v}" for k, v in Counter(risk(it)[0] for it in items).most_common()))
    log.info(f"  workbook: {path}")
    return 1 if problems and writing else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Fatal as e:
        log.error(f"STOPPED: {e}")
        sys.exit(2)
