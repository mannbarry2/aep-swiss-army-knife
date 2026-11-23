#!/usr/bin/env python3
"""
platform_access_and_audit/analytics_logins_last_30_and_90_days.py  (AEP Swiss Army Knife)
=======================================================================================
Who has logged in to Adobe Analytics in the last 30 and 90 days, and who
holds Analytics access but has not logged in at all.

Adobe Analytics keeps its own usage log, separate from the AEP audit log that
external_access_entitlement_and_usage_audit.py reads, so this is a separate
tool (house rule 27: a new capability starts standalone).

WHERE THE NUMBERS COME FROM -- Analytics 2.0 API, read-only
-----------------------------------------------------------
  * GET https://analytics.adobe.io/discovery/me
        the Analytics company (global company id) the credential can reach
  * GET https://analytics.adobe.io/api/{company}/auditlogs/usage
        the usage log, filtered to eventType=2 ("Login successful"),
        startDate..endDate no more than 3 months apart (Adobe's limit),
        1,000 rows a page, pages counted from 0
  * GET https://analytics.adobe.io/api/{company}/users
        everyone with an Analytics login, so the people with NO logins show
        too. Best effort: if the credential can't list users, the workbook
        says so and lists only the people who logged in.

HONEST LIMITS, stated on the Summary tab
----------------------------------------
  * 90 days is the furthest back one request may reach; "no login" means none
    in that window, not never.
  * Only interactive logins (event type 2). Logins from the Excel add-in and
    mobile app carry other event types and are not counted.
  * The credential needs the Adobe Analytics API added to its Developer
    Console project, and its technical account must be an Analytics admin or
    hold the "Logs - Web Services" permission. Without them Adobe answers 403
    and this says so rather than reporting nobody.

Output: ONE workbook in $AEP_AUDIT_OUT (else output/aep-user-logs/):
  "Adobe Analytics logins - <client> - <YYYY-MM-DD>.xlsx"
  Summary   the counts and the limits above
  Logins    one row per person: logins in 30 days, in 90 days, last login

Usage:
    python platform_access_and_audit/analytics_logins_last_30_and_90_days.py "t mann"
    python ... "t mann" --days=30          (window; default 90, max 90)
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from toolkit_internals import credential_loader, output_paths          # noqa: E402
from toolkit_internals.house_style_excel_writer import Book            # noqa: E402
from platform_access_and_audit import user_activity_log_from_audit_events as ul   # noqa: E402
from platform_access_and_audit.external_access_entitlement_and_usage_audit import (  # noqa: E402
    install_readonly_guard)

SCRIPT_NAME = "analytics_logins_last_30_and_90_days.py"
SCRIPT_VERSION = "0.3.1"
SCRIPT_DATE = "2026-11-23"
SCRIPT_AUTHOR = "Barry Mann (barrymann.com)"

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_DIR = Path(os.environ.get("AEP_AUDIT_OUT") or ROOT / "output" / "aep-user-logs")
AA = "https://analytics.adobe.io"
LOGIN_OK = "2"            # Adobe's usage-log event type for "Login successful"
MAX_DAYS = 90             # Adobe allows at most 3 months per request
PAGE = 1000               # Adobe's maximum page size


class AccessDenied(Exception):
    pass


# ---- Cull list (v0.2.0) -------------------------------------------------------
# The Analytics admin can remove a person's Analytics rights but not delete them
# from the Admin Console, so accounts that can no longer log in pile up beside
# the ones nobody uses. --cull-list joins three lists -- who logged in (usage
# log), the Analytics user list, and the Admin Console (IMS) roster -- and marks
# each person Cull Yes / No / Check with a plain reason.
ANALYTICS_PRODUCT = re.compile(r"\banalytics\b", re.I)
NOT_ANALYTICS = re.compile(r"customer journey analytics|\bcja\b", re.I)


# Shared / non-person logins (not allowed). Judged on the email's local part and the
# display name. Numbers alone don't count: "james.brown44" is a person.
_SHARED_LOCAL = re.compile(r"^\d|_|\+|^test\.|\.test$", re.I)
_SHARED_NAME = re.compile(r"\b(team|test ?user\d*|test|support|developer|domain)\b|_", re.I)
_SHARED_DOMAIN = re.compile(r"@(adobetest\.com|omniture\.com)$", re.I)


def is_shared_login(email: str, name: str = "") -> bool:
    local = (email or "").split("@")[0]
    return bool(_SHARED_LOCAL.search(local) or _SHARED_NAME.search(name or "")
                or _SHARED_DOMAIN.search(email or ""))


def analytics_profiles(groups: list[dict]) -> set[str]:
    """Names of the Admin Console product profiles that grant Adobe Analytics
    (not Customer Journey Analytics, which is a different product)."""
    out = set()
    for g in groups:
        both = f"{g.get('productName') or ''} {g.get('groupName') or ''}"
        if g.get("productName") and ANALYTICS_PRODUCT.search(g["productName"]) \
                and not NOT_ANALYTICS.search(both):
            out.add(g.get("groupName") or "")
    return out - {""}


def cull_rows(events: list[dict], aa_users: list[dict], ims_users: list[dict],
              ims_groups: list[dict], now: datetime, days: int = MAX_DAYS) -> list[list]:
    """One row per person who holds Analytics in either list:
    [Cull, Cull reason, Name, Email, Logins in window, Last login, Days since,
     Disabled in Analytics, Admin Console account, Analytics profiles held,
     Other Adobe access]."""
    aa_prof = analytics_profiles(ims_groups)
    # "Acrobat Standard DC (ETLA - 0EDA...)" -> "Acrobat Standard DC": the licence code means nothing to a reader
    product_of = {g.get("groupName"): re.sub(r"\s*\(.*\)\s*$", "", g.get("productName") or "").strip()
                  for g in ims_groups}
    logins = defaultdict(lambda: [0, None])
    for e in events:
        who, t = (e.get("login") or "").strip().lower(), when(e.get("dateCreated"))
        if who and t:
            logins[who][0] += 1
            logins[who][1] = max(filter(None, (logins[who][1], t)))
    ims = {}
    for u in ims_users:
        for k in (u.get("email"), u.get("username")):
            if k:
                ims[k.strip().lower()] = u
    people = {}
    for u in aa_users:
        k = (u.get("login") or u.get("email") or "").strip().lower()
        if k:
            people[k] = {"aa": u}
        em = (u.get("email") or "").strip().lower()
        if em and em != k:
            people[k]["alt"] = em
    for k, u in ims.items():            # Analytics in the Admin Console, never set up in Analytics
        if set(u.get("groups") or []) & aa_prof and k == (u.get("email") or "").strip().lower():
            if not any(k in (p, v.get("alt")) for p, v in people.items()):
                people[k] = {"aa": None}
    rows = []
    for k, v in people.items():
        aa = v["aa"] or {}
        email = (aa.get("email") or (k if "@" in k else "")).strip().lower()
        n, last = logins.get(k) or logins.get(email) or [0, None]
        iu = ims.get(email) or ims.get(k)
        held = sorted(set((iu or {}).get("groups") or []) & aa_prof)
        other = sorted(set((iu or {}).get("groups") or []) - aa_prof)
        disabled = bool(aa.get("disabled"))
        active = bool(iu) and str(iu.get("status", "active")).lower() == "active"
        tech = "techacct" in k or "techacct" in email
        name = aa.get("fullName") or " ".join(x for x in (aa.get("firstName"), aa.get("lastName")) if x) \
            or " ".join(x for x in ((iu or {}).get("firstname"), (iu or {}).get("lastname")) if x)
        if tech:
            cull, why = "Check", "API (technical) account – check with its owner"
        elif is_shared_login(email or k, name):
            # Shared and non-person logins are not allowed (Barry 2026-11-23): they go
            # even when they are in use.
            cull, why = "Yes", ("Shared or non-person login – not allowed"
                                + (f" (used {n} time{'s' if n != 1 else ''} in {days} days)" if n else ""))
        elif n:
            cull, why = "No", f"Logged in {n} time{'s' if n != 1 else ''} in the last {days} days"
        elif disabled:
            cull, why = "Yes", "Disabled in Analytics – cannot log in"
        elif iu is None:
            cull, why = "Yes", "No Adobe account in the Admin Console – cannot log in"
        elif not active:
            cull, why = "Yes", "Adobe account disabled in the Admin Console – cannot log in"
        elif not held:
            cull, why = "Yes", "Analytics rights removed (no Analytics product profile) – cannot log in"
        elif not v["aa"]:
            cull, why = "Yes", f"Has Analytics rights but has never been set up in Analytics; no login in {days} days"
        else:
            cull, why = "Yes", f"No login in {days} days"
        # Only Adobe Analytics is ever taken away. The Adobe account stays: the
        # person may still need Workfront, AEP or anything else (Barry 2026-11-23).
        products = sorted({product_of[g] for g in other if product_of.get(g)})
        keep = (f" Keep their Adobe account: they also have {'; '.join(products)}." if products
                else " They have nothing else in Adobe, but leave their Adobe account alone.")
        if cull == "No":
            todo = "Nothing – keep."
        elif cull == "Check":
            todo = "Ask the account's owner before changing anything."
        elif why.startswith("Shared") and n:
            todo = ("Shared login in use: give each person who uses it their own login first, "
                    "then remove its Analytics access and delete the Analytics user.")
        elif held:
            todo = (f"Remove from the Analytics product profile{'s' if len(held) > 1 else ''} only: "
                    f"{', '.join(held)}." + (" Then delete their Analytics user." if v["aa"] else "") + keep)
        else:
            todo = "Delete their Analytics user (Analytics > Admin > Users) only." + (keep if iu else "")
        rows.append([cull, why, todo, name, email or k, n,
                     last.replace(tzinfo=None) if last else None,
                     (now - last).days if last else None,
                     "Yes" if disabled else ("No" if v["aa"] else "Not in Analytics"),
                     ("Active" if active else "Disabled") if iu else "Not found",
                     "; ".join(held), "; ".join(products)])
    order = {"Yes": 0, "Check": 1, "No": 2}
    rows.sort(key=lambda r: (order[r[0]], r[1], r[4]))
    return rows


def get(token: str, conf: dict, url: str, company: str = "") -> dict:
    headers = {"Authorization": f"Bearer {token}",
               "x-api-key": conf.get("api_key") or conf["client_id"],
               "x-gw-ims-org-id": conf["org_id"], "Accept": "application/json"}
    if company:
        headers["x-proxy-global-company-id"] = company
    for attempt in range(1, 5):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                        timeout=120) as r:
                return json.loads(r.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            if e.code in (401, 403):
                raise AccessDenied(f"HTTP {e.code} from {url.split('?')[0]}: {body}")
            if e.code in (429, 500, 502, 503, 504) and attempt < 4:
                time.sleep(5 * attempt)
                continue
            raise RuntimeError(f"HTTP {e.code} from {url.split('?')[0]}: {body}")
    raise RuntimeError("unreachable")


def companies(token: str, conf: dict) -> list[dict]:
    me = get(token, conf, f"{AA}/discovery/me")
    return [c for org in me.get("imsOrgs", []) for c in org.get("companies", [])
            if c.get("globalCompanyId")]


def logins(token: str, conf: dict, company: str, start: datetime, end: datetime,
           event_type: str | None = LOGIN_OK) -> list[dict]:
    """Every successful login between start and end, all pages; event_type=None
    gives the whole usage log (every event Adobe records)."""
    out, page = [], 0
    fmt = "%Y-%m-%dT%H:%M:%S-00"
    while True:
        params = {"startDate": start.strftime(fmt), "endDate": end.strftime(fmt),
                  "limit": PAGE, "page": page}
        if event_type:
            params["eventType"] = event_type
        q = urllib.parse.urlencode(params)
        data = get(token, conf, f"{AA}/api/{company}/auditlogs/usage?{q}", company)
        rows = data.get("content") or []
        out.extend(rows)
        print(f"  usage log page {page}: {len(rows)} {'logins' if event_type else 'events'} "
              f"(of {data.get('totalElements', '?')})", flush=True)
        if data.get("lastPage", True) or not rows:
            return out
        page += 1


def users(token: str, conf: dict, company: str) -> list[dict]:
    out, page = [], 0
    while True:
        q = urllib.parse.urlencode({"limit": PAGE, "page": page})
        data = get(token, conf, f"{AA}/api/{company}/users?{q}", company)
        rows = data.get("content") if isinstance(data, dict) else data
        rows = rows or []
        out.extend(rows)
        if (isinstance(data, dict) and data.get("lastPage", True)) or not isinstance(data, dict) or len(rows) < PAGE:
            return out
        page += 1


def when(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def build_rows(events: list[dict], roster: list[dict] | None, now: datetime,
               days: int = MAX_DAYS) -> list[list]:
    cut30 = now - timedelta(days=30)
    per = defaultdict(lambda: {"n30": 0, "n90": 0, "last": None})
    for e in events:
        who = (e.get("login") or "").strip().lower()
        t = when(e.get("dateCreated"))
        if not who or not t:
            continue
        p = per[who]
        p["n90"] += 1
        if t >= cut30:
            p["n30"] += 1
        if not p["last"] or t > p["last"]:
            p["last"] = t
    people = {}
    for u in roster or []:
        key = (u.get("login") or u.get("email") or "").strip().lower()
        if key:
            people[key] = u
    keys = set(per) | set(people)
    rows = []
    for k in keys:
        u, p = people.get(k, {}), per.get(k, {"n30": 0, "n90": 0, "last": None})
        name = u.get("fullName") or " ".join(x for x in (u.get("firstName"), u.get("lastName")) if x)
        last = p["last"]
        rows.append([name or "", k, u.get("email") or (k if "@" in k else ""),
                     p["n30"], p["n90"],
                     last.replace(tzinfo=None) if last else None,
                     (now - last).days if last else None,
                     ("Yes" if u.get("disabled") else "No") if u else "",
                     "Logged in" if p["n30"] else ("Not in 30 days" if p["n90"] else f"No login in {days} days")])
    rows.sort(key=lambda r: (-r[4], -r[3], r[1]))
    return rows


def write_usage_log(token, conf, label, cid, start, now, days) -> int:
    """Adobe's Analytics usage log as Adobe records it: every event, every field."""
    from collections import Counter
    events = logins(token, conf, cid, start, now, event_type=None)
    rows = sorted(([when(e.get("dateCreated")), (e.get("login") or "").strip().lower(),
                    e.get("eventType") or "", e.get("eventDescription") or "",
                    e.get("ipAddress") or "", e.get("rsid") or ""]
                   for e in events if when(e.get("dateCreated"))), key=lambda r: r[0], reverse=True)
    kinds = Counter(r[3] for r in rows)
    book = Book(title=f"Adobe Analytics usage log – {label}",
                subtitle=f"Everything Adobe Analytics recorded, {start:%Y-%m-%d} to {now:%Y-%m-%d} (UTC)",
                generator=f"{SCRIPT_NAME} v{SCRIPT_VERSION}")
    book.sheet("Summary", cols=["Event", "Count"], rows=[[k, v] for k, v in kinds.most_common()],
               widths=[60, 12], number_formats={2: "#,##0"},
               facts=[("Events", f"{len(rows):,}"), ("People", f"{len({r[1] for r in rows if r[1]}):,}"),
                      ("Window", f"last {days} days, to {now:%Y-%m-%d %H:%M} UTC"),
                      ("Source", "Adobe Analytics usage log (Analytics 2.0 API, auditlogs/usage), unfiltered")])
    book.sheet("Usage log", cols=["When (UTC)", "Login", "Event type", "Event", "IP address", "Report suite"],
               rows=[[r[0].replace(tzinfo=None)] + r[1:] for r in rows],
               widths=[18, 40, 10, 50, 16, 22], number_formats={1: "yyyy-mm-dd hh:mm:ss"},
               note=f"Every event in Adobe's Analytics usage log, newest first ({len(rows):,} events).")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    path = book.save(OUTPUT_DIR / f"Adobe Analytics usage log - last {days} days - {label} - {now:%Y-%m-%d}.xlsx")
    print(f"\n{len(rows):,} events.\nwritten: {path}")
    return 0


def write_cull_list(token, conf, label, events, roster, now, start, days) -> int:
    from platform_access_and_audit.external_access_entitlement_and_usage_audit import fetch_roster
    if roster is None:
        print("The cull list needs the Analytics user list, which could not be read. Nothing was written.")
        return 2
    try:
        ims_users, ims_groups = fetch_roster(token, conf)
    except RuntimeError as e:
        print(f"The Admin Console could not be read ({e}). Nothing was written.")
        return 2
    print(f"  Admin Console: {len(ims_users)} accounts, {len(analytics_profiles(ims_groups))} Analytics product profiles")
    rows = cull_rows(events, roster, ims_users, ims_groups, now, days)
    from collections import Counter
    by = Counter((r[0], r[1].split(" – ")[0] if r[0] != "No" else "Logged in") for r in rows)
    n = Counter(r[0] for r in rows)
    book = Book(title=f"Adobe Analytics cull list – {label}",
                subtitle=f"Everyone with Adobe Analytics, and whether to remove them. Logins "
                         f"{start:%Y-%m-%d} to {now:%Y-%m-%d} (UTC).",
                generator=f"{SCRIPT_NAME} v{SCRIPT_VERSION}")
    facts = [("People with Analytics (either list)", f"{len(rows):,}"),
             ("Cull: Yes", f"{n['Yes']:,}"),
             ("Cull: Check (API accounts)", f"{n['Check']:,}"),
             ("Cull: No (logged in)", f"{n['No']:,}")]
    facts += [(f"   {c}: {why}", f"{k:,}") for (c, why), k in sorted(by.items(), key=lambda x: -x[1])
              if c == "Yes"]
    facts += [("Window", f"last {days} days, to {now:%Y-%m-%d %H:%M} UTC"),
              ("Where from", "Analytics usage log (successful logins), the Analytics user list, and "
                             "the Admin Console user list and product profiles"),
              ("Limits", f"Web logins only (Excel add-in and mobile app logins are not counted). "
                         f"'No login' means none in the last {days} days, not never."),
              ("Only Adobe Analytics is removed",
               "Never remove anyone from the Admin Console from this list: they may still need "
               "Workfront, AEP or another product. 'What to do' says exactly what to take away; "
               "the last column shows the other Adobe products each person keeps.")]
    book.sheet("Summary", cols=["", ""], rows=[], facts=facts, widths=[60, 90])
    book.sheet("Cull list",
               cols=["Cull", "Cull reason", "What to do (Analytics only)", "Name", "Email",
                     f"Logins, last {days} days", "Last login (UTC)", "Days since last login",
                     "Disabled in Analytics", "Admin Console account",
                     "Analytics product profiles held", "Other Adobe products (keep)"],
               rows=rows, widths=[8, 50, 70, 28, 38, 12, 18, 12, 14, 14, 40, 44],
               number_formats={6: "#,##0", 7: "yyyy-mm-dd hh:mm", 8: "#,##0"},
               wrap_cols=(3,), row_height=30,
               red_when={1: "Yes"},
               note="One row per person. Cull = Yes first, grouped by reason.")
    # The evidence: every login the counts came from, newest first.
    log = sorted(([when(e.get("dateCreated")), (e.get("login") or "").strip().lower(),
                   e.get("eventDescription") or "", e.get("rsid") if e.get("rsid") not in (None, "N/A") else ""]
                  for e in events if when(e.get("dateCreated"))), key=lambda r: r[0], reverse=True)
    book.sheet("Login log",
               cols=["When (UTC)", "Login", "Event", "Report suite"],
               rows=[[t.replace(tzinfo=None), who, ev, rs] for t, who, ev, rs in log],
               widths=[18, 40, 44, 20], number_formats={1: "yyyy-mm-dd hh:mm"},
               note=f"Every successful Analytics login in the last {days} days, newest first, "
                    f"as Adobe's usage log records it ({len(log):,} logins).")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    path = book.save(OUTPUT_DIR / f"Adobe Analytics cull list - last {days} days - {label} - {now:%Y-%m-%d}.xlsx")
    print(f"\nCull Yes {n['Yes']}, Check {n['Check']}, No {n['No']}.")
    for (c, why), k in sorted(by.items(), key=lambda x: -x[1]):
        print(f"  {c:5} {k:5}  {why}")
    print(f"written: {path}")
    return 0


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    days = min(MAX_DAYS, int(next((a.split("=", 1)[1] for a in sys.argv[1:]
                                   if a.startswith("--days=")), MAX_DAYS)))
    if "-h" in sys.argv or "--help" in sys.argv:
        print(__doc__)
        return 0
    install_readonly_guard()
    service = credential_loader.resolve_service(args[0] if args else None)
    conf = credential_loader.load_creds(service)
    # The client's name from config.json (by org id), e.g. 'Acme' -- never the credential name.
    client = output_paths.client_for(conf.get("org_id", ""))
    label = output_paths.client_label(client) if client else credential_loader.client_label(conf, service)
    print(f"{SCRIPT_NAME} v{SCRIPT_VERSION} ({SCRIPT_DATE})  by {SCRIPT_AUTHOR}")
    token = ul.authenticate(conf)
    # An API-only (server-to-server) credential can't use Adobe's discovery call
    # (it answers 500, "getGlobalCompanyId() is null"), so the company id can be
    # given: --company-id=<id>, or AA_GLOBAL_COMPANY_ID. Analytics shows it under
    # Admin > Company Settings > API Access. It names the client: never commit it.
    given = (next((a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--company-id=")), "")
             or os.environ.get("AA_GLOBAL_COMPANY_ID", "")).strip()
    try:
        comps = ([{"globalCompanyId": given, "companyName": "(given on the command line)"}]
                 if given else companies(token, conf))
    except RuntimeError as e:
        print(f"\nAdobe could not say which Analytics company this credential belongs to ({e}).\n"
              "Give it: --company-id=<Global Company ID> (Analytics: Admin > Company Settings > "
              "API Access). Nothing was written.")
        return 2
    except AccessDenied as e:
        print(f"\nAdobe Analytics refused this credential: {e}\n"
              "The credential's Developer Console project needs the Adobe Analytics API "
              "added, and its technical account must be an Analytics admin or hold "
              "'Logs - Web Services'. Nothing was written.")
        return 2
    if not comps:
        print("This credential reaches no Adobe Analytics company. Nothing was written.")
        return 2
    want = next((a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--company=")), "")
    if want:
        comps = [c for c in comps if want.lower() in (c.get("companyName") or "").lower()] or comps
    company = comps[0]
    cid = company["globalCompanyId"]
    print(f"Analytics company: {company.get('companyName')}"
          + (f"  (first of {len(comps)}; choose with --company=<name>)" if len(comps) > 1 else ""))

    now = datetime.now(timezone.utc).replace(microsecond=0)
    start = now - timedelta(days=days)
    try:
        events = logins(token, conf, cid, start, now)
    except AccessDenied as e:
        print(f"\nThe usage log refused this credential: {e}\n"
              "Its technical account needs Analytics admin, or 'Logs - Web Services'. "
              "Nothing was written.")
        return 2
    roster, roster_note = None, ""
    try:
        roster = users(token, conf, cid)
        print(f"  {len(roster)} people hold an Analytics login")
    except (AccessDenied, RuntimeError) as e:
        roster_note = f"Could not list Analytics users ({e}); only people who logged in are shown."
        print("  " + roster_note)

    if "--usage-log" in sys.argv:
        return write_usage_log(token, conf, label, cid, start, now, days)
    if "--cull-list" in sys.argv:
        return write_cull_list(token, conf, label, events, roster, now, start, days)

    rows = build_rows(events, roster, now, days)
    n30 = sum(1 for r in rows if r[3])
    n90 = sum(1 for r in rows if r[4])
    never = sum(1 for r in rows if not r[4])
    short = days <= 30            # a 30-day window: a second count would repeat the first
    if short:
        rows = [r[:4] + r[5:] for r in rows]
    book = Book(title=f"Adobe Analytics logins – {label}",
                subtitle=f"Successful logins to Adobe Analytics, {start:%Y-%m-%d} to {now:%Y-%m-%d} (UTC)",
                generator=f"{SCRIPT_NAME} v{SCRIPT_VERSION}")
    facts = [("Analytics company", company.get("companyName") or ""),
             ("Window", f"last {days} days, to {now:%Y-%m-%d %H:%M} UTC"),
             ("Logins counted", f"{len(events):,}"),
             *([] if short else [("People who logged in, last 30 days", f"{n30:,}")]),
             (f"People who logged in, last {days} days", f"{n90:,}"),
             (f"People with access and no login in {days} days",
              f"{never:,}" if roster is not None else "unknown – users could not be listed"),
             ("Counted", "interactive logins only (Adobe event type 2); Excel add-in and mobile "
                         "logins are not counted"),
             ("Limit", f"Adobe keeps the usage log, but one request reaches back at most 3 months; "
                       f"'no login' means none in the last {days} days, not never")]
    if roster_note:
        facts.append(("Note", roster_note))
    book.sheet("Summary", cols=["", ""], rows=[], facts=facts, widths=[44, 90])
    book.sheet("Logins",
               cols=["Name", "Login", "Email"] + ([] if short else ["Logins, last 30 days"])
                    + [f"Logins, last {days} days", "Last login (UTC)", "Days since last login",
                       "Disabled in Analytics", "Status"],
               rows=rows, widths=[28, 36, 36] + ([] if short else [14]) + [14, 18, 12, 12, 22],
               number_formats=({4: "#,##0", 5: "yyyy-mm-dd hh:mm", 6: "#,##0"} if short else
                               {4: "#,##0", 5: "#,##0", 6: "yyyy-mm-dd hh:mm", 7: "#,##0"}),
               note="One row per person. Sorted by most logins first.")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    path = book.save(OUTPUT_DIR / f"Adobe Analytics logins - last {days} days - {label} - {now:%Y-%m-%d}.xlsx")
    print((f"\n{n90} people logged in in the last {days} days" if short else
           f"\n{n30} people logged in in the last 30 days, {n90} in the last {days} days")
          + (f"; {never} with access have not logged in" if roster is not None else "")
          + f".\nwritten: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
