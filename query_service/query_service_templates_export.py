#!/usr/bin/env python3
"""
query_service/query_service_templates_export.py
==========================
Read-only fork of query_service_templates_renamer. Lists and SAVES AEP Query
Service /query-templates -- it never writes back to AEP. No PUT, no
rename, no name suggestions, no prompts. Just pulls every accessible
query down into local files and one cross-tenant Markdown file.

These are the named/saved queries you see in the AEP Query Editor's
"Templates" panel -- NOT the execution history (which lives at /queries).

Credentials come from the OS keyring (Windows Credential Manager) via the
shared credential_loader module, falling back to plaintext creds/<service>.json only
where keyring is unavailable. Manage them with platform_access_and_audit/credential_keyring_manager_and_access_probe.py;
service names are the keys you stored (run `platform_access_and_audit/credential_keyring_manager_and_access_probe.py list`).
On a normal run it prompts you to:
    1. Pick which credential set (service) to use (e.g. acme-insurance).
    2. Pick which sandbox(es) to fetch from.
Both can be supplied on the command line to run unattended (see Usage).

Usage:
    python query_service/query_service_templates_export.py                 # interactive menus
    python query_service/query_service_templates_export.py acme-insurance   # cred set by service name
    python query_service/query_service_templates_export.py acme-alpha --sandbox prod
    python query_service/query_service_templates_export.py --all           # every stored credential set
    python query_service/query_service_templates_export.py acme --scheduled-only   # only scheduled queries
    python query_service/query_service_templates_export.py acme --dd-audiences     # only audience-authoring queries

Optional filters (combinable; default -- no flags -- is unchanged):
    --scheduled-only   Keep only templates that have a schedule in Query
                       Service (GET /query/schedules, matched on templateId).
    --dd-audiences     Keep only templates whose SQL creates or populates an
                       audience (CREATE AUDIENCE ... / INSERT INTO <audience>).
                       Each kept query gains an "Audience: <name>" metadata
                       line in the mega Markdown file.

Any plaintext creds/*.json fallback files are gitignored -- never commit
them. They contain the client_secret, which is a credential; prefer keyring
(platform_access_and_audit/credential_keyring_manager_and_access_probe.py migrate). An `output\\sql\\` folder (also
gitignored) is created next to the script for the SQL exports, with one
subfolder per tenant and per sandbox.

Output:
    output/sql/<tenant>/<sandbox>/<name>.sql   one file per template
    output/sql/<tenant>/_snapshot.json         this run's full list (per tenant)
    output/sql/all_queries_mega_file.md        every tenant, from snapshots
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlencode

# Repo root on the path, so toolkit_internals/ and the other tool folders import when
# this file is run directly (python <folder>/<tool>.py).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from toolkit_internals import credential_loader  # keyring-backed credential store (replaces creds/*.json)

# ============================================================================
# CONFIG -- shared credential bank (keyring vault, creds/ fallback)
# ----------------------------------------------------------------------------
# Credentials are resolved by service name through credential_loader (keyring first,
# plaintext creds/<service>.json fallback), picked interactively or by name on
# the CLI. Recognised keys per credential set:
#   client_id          -- Adobe IMS client ID
#   client_secret      -- IMS client_credentials secret (REQUIRED -- mints a
#                         fresh token every run)
#   api_key            -- x-api-key, if different from client_id (optional)
#   org_id             -- Adobe org ID (e.g. "ABC@AdobeOrg")
#   oauth_url          -- IMS token endpoint (optional -- sensible default)
#   scopes             -- IMS scopes, comma-separated (optional -- default)
#   sandbox            -- "all" or a specific sandbox name (optional)
#   sandbox_names      -- fallback list when sandbox-management API is denied
# Optional keys (read for display only -- this script never renames):
#   org_labels         -- {org_id: friendly label} for sql/<tenant>/ folders
#   my_user_ids        -- labelled owner IDs; used only to annotate output
#   bearer_token       -- pasted access token; fallback when no client_secret
# Keys "_"-prefixed are treated as comments and ignored. Keys the renamer used
# (anthropic_*, naming_config) are ignored here.
# ============================================================================

SCRIPT_DIR  = Path(__file__).resolve().parents[1]

DEFAULT_OAUTH_URL = "https://ims-na1.adobelogin.com/ims/token"
DEFAULT_SCOPES    = (
    "openid,AdobeID,read_organizations,"
    "additional_info.projectedProductContext,session"
)


def cred_menu(services: list[str]) -> list[str]:
    """Interactive picker for the credential bank. Mirrors the look of
    platform_access_and_audit/credential_keyring_manager_and_access_probe.py's menu, over keyring service names. Returns the
    chosen service name(s) (possibly several), or [] to quit."""
    bar = f"{ANSI['bold']}{ANSI['cyan']}{'=' * 70}{ANSI['reset']}"
    print()
    print(bar)
    print("  Credential bank   (OS keyring vault, creds/ fallback)")
    print("-" * 70)
    for i, name in enumerate(services, 1):
        print(f"  {i:>2}  {name}")
    print(bar)
    raw = input("\nPick set(s) by number (e.g. 1, 1,3, or 'all'), "
                "blank to quit: ").strip()
    if not raw:
        return []
    if raw.lower() == "all":
        return list(services)
    chosen: list[str] = []
    for tok in raw.replace(",", " ").split():
        if tok.isdigit() and 1 <= int(tok) <= len(services):
            chosen.append(services[int(tok) - 1])
        else:
            logger.warning(f"Ignoring invalid choice: {tok}")
    return chosen


def _normalize_user_ids(raw: list) -> list[dict]:
    """Accept either ['abc', 'def'] (legacy) or [{'id': 'abc', 'label': '...'}]
    (preferred). Returns a uniform list of dicts. Used only to label owners in
    the output -- this script never filters or renames by owner."""
    out: list[dict] = []
    for entry in raw or []:
        if isinstance(entry, str):
            out.append({"id": entry, "label": ""})
        elif isinstance(entry, dict) and entry.get("id"):
            out.append({"id": entry["id"], "label": (entry.get("label") or "").strip()})
    return out


# These are populated per-run by apply_config() once a credential set has been
# chosen, rather than at import time. A run targets exactly one credential set;
# when several are selected, main() loops and re-applies for each.
CRED_SERVICE: str    = ""
_CFG: dict           = {}
BEARER_TOKEN         = ""
CLIENT_ID            = ""
CLIENT_SECRET        = ""
API_KEY              = ""
ORG_ID               = ""
OAUTH_URL            = DEFAULT_OAUTH_URL
SCOPES               = DEFAULT_SCOPES
SANDBOX              = "all"
SANDBOX_NAMES: list[str] = []
MY_USER_IDS: list[dict]  = []
_LABELS_BY_ID: dict  = {}
TENANT               = ""
SQL_DIR: Path | None = None
_CLIENT = ""
CACHE_DIR: Path | None = None


def apply_config(conf: dict, service: str) -> None:
    """Load one chosen credential set into the module-level globals every other
    function reads. Also derives the tenant label and sql/<tenant>/ output
    folder, and clears any cached token from a previous credential set."""
    global CRED_SERVICE, _CFG, BEARER_TOKEN, CLIENT_ID, CLIENT_SECRET, API_KEY
    global ORG_ID, OAUTH_URL, SCOPES, SANDBOX, SANDBOX_NAMES
    global MY_USER_IDS, _LABELS_BY_ID, TENANT, SQL_DIR, _CACHED_TOKEN, _CLIENT, CACHE_DIR
    CRED_SERVICE  = service
    _CFG          = conf
    BEARER_TOKEN  = conf.get("bearer_token", "")
    CLIENT_ID     = conf["client_id"]
    CLIENT_SECRET = conf.get("client_secret", "")
    API_KEY       = conf.get("api_key") or CLIENT_ID
    ORG_ID        = conf["org_id"]
    OAUTH_URL     = conf.get("oauth_url") or DEFAULT_OAUTH_URL
    SCOPES        = conf.get("scopes") or DEFAULT_SCOPES
    SANDBOX       = conf.get("sandbox") or "all"
    SANDBOX_NAMES = list(conf.get("sandbox_names") or [])
    MY_USER_IDS   = _normalize_user_ids(conf.get("my_user_ids") or [])
    _LABELS_BY_ID = {e["id"]: e["label"] for e in MY_USER_IDS}
    TENANT        = tenant_for_org(ORG_ID)
    SQL_DIR       = Path(os.environ.get("AEP_OUTPUT_DIR") or SCRIPT_DIR / "output") / "sql" / TENANT
    # 2026-11-13: a client listed in config.json keeps its SQL in its own top
    # folder, so clients never share a combined file (toolkit_internals/output_paths.py).
    # A client listed in config.json gets one folder per sandbox (export_by_sandbox).
    from toolkit_internals import output_paths
    _CLIENT = output_paths.client_for(ORG_ID)
    CACHE_DIR = (SCRIPT_DIR / "output" / "_Tool caches - safe to ignore, not reports"
                 / "query_service_snapshots" / TENANT)
    _CACHED_TOKEN = None

# ============================================================================

# Script identity (shown in the startup banner).
SCRIPT_NAME    = "query_service_templates_export"
SCRIPT_VERSION = "1.2.0"
SCRIPT_DATE    = "2026-11-13"
SCRIPT_AUTHOR  = "Barry Mann (barrymann.com)"

TEMPLATES_URL = "https://platform.adobe.io/data/foundation/query/query-templates"
SCHEDULES_URL = "https://platform.adobe.io/data/foundation/query/schedules"
SANDBOX_URL   = "https://platform.adobe.io/data/foundation/sandbox-management/sandboxes"
PAGE_LIMIT    = 50

# Adobe doesn't expose org names via API, so we map org_id -> a friendly label
# to namespace sql/<tenant>/<sandbox>/... so two orgs with the same sandbox
# name (e.g. both have 'prod') don't collide. Real org_id<->label pairs live
# in the gitignored config.json under "org_labels" (keeps real org IDs and
# client descriptors out of version control). The dict below is example-only.
ORG_LABELS: dict[str, str] = {
    # "<your-org-id>@AdobeOrg": "acme-insurance",  # real pairs go in config.json
}


def tenant_for_org(org_id: str) -> str:
    """Friendly label for an Adobe org_id. Consults config.json "org_labels"
    first (local, gitignored), then the example map, then falls back to a
    short prefix so different unknown orgs still get distinct folders."""
    local_labels = _CFG.get("org_labels") or {}
    if org_id in local_labels:
        return local_labels[org_id]
    if org_id in ORG_LABELS:
        return ORG_LABELS[org_id]
    return f"org-{org_id.split('@')[0][:8]}"


# ----------------------------------------------------------------------------
# ANSI / logging - matches platform_access_and_audit/credential_keyring_manager_and_access_probe.py style
# ----------------------------------------------------------------------------
if sys.platform == "win32":
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        h = kernel32.GetStdHandle(-11)
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(h, ctypes.byref(mode)):
            kernel32.SetConsoleMode(h, mode.value | 0x0004)
    except Exception:
        pass

ANSI = {
    "reset": "\033[0m", "bold": "\033[1m", "dim": "\033[2m",
    "red": "\033[31m", "green": "\033[32m", "yellow": "\033[33m",
    "blue": "\033[34m", "magenta": "\033[35m", "cyan": "\033[36m",
}
LEVEL_COLOR = {
    "DEBUG": ANSI["dim"], "INFO": ANSI["green"],
    "WARNING": ANSI["yellow"],
    "ERROR": ANSI["red"] + ANSI["bold"],
    "CRITICAL": ANSI["red"] + ANSI["bold"],
}


class ColoredFormatter(logging.Formatter):
    def format(self, record):
        color = LEVEL_COLOR.get(record.levelname, "")
        ts = self.formatTime(record, "%H:%M:%S")
        return (
            f"{ANSI['dim']}{ts}{ANSI['reset']} "
            f"{color}[{record.levelname:<7}]{ANSI['reset']} "
            f"{record.getMessage()}"
        )


_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(ColoredFormatter())
logging.basicConfig(level=logging.INFO, handlers=[_handler])
logger = logging.getLogger(SCRIPT_NAME)


def print_banner() -> None:
    """Print a short header so each run is self-identifying in the log."""
    bar    = "=" * 72
    head   = f"{ANSI['bold']}{ANSI['cyan']}{bar}{ANSI['reset']}"
    title  = f"{ANSI['bold']}{SCRIPT_NAME} v{SCRIPT_VERSION}{ANSI['reset']}"
    print(head)
    print(f"  {title}   ({SCRIPT_DATE})")
    print(f"  by {SCRIPT_AUTHOR}")
    print( "  READ-ONLY: lists and saves AEP Query Service templates.")
    print( "  Never writes back to AEP. Output goes to sql/<tenant>/<sandbox>/.")
    print(f"  Tenant for this run: {TENANT}    (org_id: {ORG_ID})")
    print(head)


_CACHED_TOKEN: str | None = None


def _mask_secret(s: str, keep: int = 4) -> str:
    """Return a short masked version of a secret -- e.g.
    'p8e-Yc3mHk' -> '********mHk'. Always renders as 8 stars + last `keep`
    chars + length, regardless of original length, so a 1500-char bearer
    token doesn't produce a screen full of asterisks."""
    if not s:
        return "(empty)"
    if len(s) <= keep:
        return "*" * len(s)
    return f"********{s[-keep:]} ({len(s)} chars)"


def _display_owner(uid: str) -> str:
    """Pretty display for a userId. Returns the friendly label when the ID is
    listed in my_user_ids, otherwise the raw userId. Display only."""
    if not uid:
        return "(no userId)"
    return _LABELS_BY_ID.get(uid, "") or uid


def print_user_id_map() -> None:
    """One-time printout near startup: which labels in config.json map to
    which userIds, so owner columns in the output stay readable."""
    if not MY_USER_IDS:
        return
    logger.info("userId labels (from config.json my_user_ids):")
    for entry in MY_USER_IDS:
        label = entry.get("label") or "(no label)"
        logger.info(f"  {label}  =  {entry['id']}")


def fetch_oauth_token() -> str:
    """POST to Adobe IMS to mint a fresh access token via client_credentials."""
    body = urlencode({
        "client_id":     CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type":    "client_credentials",
        "scope":         SCOPES,
    }).encode("utf-8")
    req = urllib.request.Request(
        OAUTH_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    logger.info(f"POST {OAUTH_URL} (client_credentials, "
                f"client_id={CLIENT_ID}, client_secret={_mask_secret(CLIENT_SECRET)})...")
    try:
        with urllib.request.urlopen(req) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", errors="replace")[:300]
        logger.error(f"IMS auth failed: HTTP {e.code} {text}")
        sys.exit(1)
    except urllib.error.URLError as e:
        logger.error(f"IMS auth network error: {e.reason}")
        sys.exit(1)
    token = payload.get("access_token")
    if not token:
        logger.error(f"IMS response had no access_token: {payload}")
        sys.exit(1)
    expires_in = payload.get("expires_in", "?")
    logger.info(f"OK - got access token (expires in {expires_in}s).")
    return token


def get_token() -> str:
    """Return a valid bearer token, fetching from IMS if needed (cached per run).

    Prefers minting via OAuth client_credentials so every session picks up
    current permissions/credentials. Only falls back to the pasted
    BEARER_TOKEN when no client_secret is configured."""
    global _CACHED_TOKEN
    if _CACHED_TOKEN is None:
        if CLIENT_SECRET:
            _CACHED_TOKEN = fetch_oauth_token()
        elif BEARER_TOKEN:
            logger.info(f"No client_secret configured; using fallback "
                        f"bearer_token={_mask_secret(BEARER_TOKEN)} "
                        f"(may be expired).")
            _CACHED_TOKEN = BEARER_TOKEN
        else:
            logger.error("Neither client_secret nor bearer_token is set in "
                         "config.json - cannot authenticate.")
            sys.exit(1)
    return _CACHED_TOKEN


def auth_headers(sandbox: str | None = None) -> dict:
    """Build the standard request headers. `sandbox` overrides SANDBOX for
    requests that need to target a specific sandbox (e.g. fetching templates
    from sandbox 'dev')."""
    headers = {
        "Authorization":   f"Bearer {get_token()}",
        "x-api-key":       API_KEY or CLIENT_ID,
        "x-gw-ims-org-id": ORG_ID,
        "Accept":          "application/json",
        "Content-Type":    "application/json",
    }
    sb = sandbox if sandbox is not None else SANDBOX
    if sb and sb != "all":
        headers["x-sandbox-name"] = sb
    return headers


def list_sandboxes() -> list[str]:
    """Return the names of every sandbox the token can see."""
    logger.info(f"GET {SANDBOX_URL} (listing all sandboxes)...")
    # Sandbox-management endpoint does NOT take x-sandbox-name itself.
    headers = auth_headers(sandbox="")
    headers.pop("x-sandbox-name", None)
    status, text = http_request("GET", SANDBOX_URL, headers)
    if status == 403:
        logger.warning("Sandbox-management API denied (403) -- token lacks the "
                       "management read scope. Falling back to sandbox_names "
                       "from config.json. This is expected on minimally-scoped "
                       "Query Service tokens.")
        return []
    if status < 200 or status >= 300:
        logger.error(f"Sandbox list failed: HTTP {status} {text[:200]}")
        return []
    body = json.loads(text)
    names = [s.get("name") for s in body.get("sandboxes", []) if s.get("name")]
    logger.info(f"  -> sandboxes available: {names}")
    return names


def http_request(method, url, headers, params=None, body=None):
    """Stdlib-only HTTP. Returns (status_code, response_text).

    Never raises on HTTP error codes -- 4xx/5xx are returned as a normal
    (status, text) pair so callers can branch on them.
    """
    if params:
        url = f"{url}?{urlencode(params)}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as e:
        # Network/DNS/proxy failures land here. Surface them as a 0 status.
        return 0, f"URLError: {e.reason}"


def sanitize_filename(name: str) -> str:
    """Make a string safe to use as a filename on Windows + POSIX."""
    s = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "_", name)  # forbidden chars
    s = re.sub(r"\s+", "_", s).strip("._ ")
    return s or "untitled"


def save_template_sql(template: dict, dest_dir: Path, flat: bool = False) -> Path:
    """Write the template's SQL to dest_dir/<sandbox>/<name>.sql with a header
    (flat=True: straight into dest_dir, which is already the sandbox's folder)."""
    sandbox = template.get("_sandbox", "unknown")
    sandbox_dir = dest_dir if flat else dest_dir / sanitize_filename(sandbox)
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    name    = template.get("name", "") or "untitled"
    tid     = template.get("id", "")
    sql     = template.get("sql", "") or ""
    userid  = template.get("userId", "")
    created = template.get("created", "")
    updated = template.get("updated", "")

    filename = f"{sanitize_filename(name)}.sql"
    path = sandbox_dir / filename
    header = (
        f"-- Template ID : {tid}\n"
        f"-- Sandbox     : {sandbox}\n"
        f"-- Name        : {name}\n"
        f"-- userId      : {userid}\n"
        f"-- created     : {created}\n"
        f"-- updated     : {updated}\n"
        f"-- (saved by query_service_templates_export -- read-only)\n\n"
    )
    path.write_text(header + sql, encoding="utf-8")
    return path


_SQL_FIRST_WORDS = {
    "select", "with", "insert", "update", "delete", "create", "drop", "alter",
    "truncate", "merge", "show", "describe", "desc", "explain", "use", "set",
    "reset", "analyze", "optimize", "vacuum", "begin", "commit", "rollback",
    "start", "grant", "revoke", "copy",
}


def looks_like_valid_sql(sql: str) -> bool:
    """Cheap heuristic: non-empty and starts with a recognised SQL keyword.
    Used to filter the mega-file so an LLM downstream sees only real queries."""
    if not sql or not sql.strip():
        return False
    first = sql.strip().split()[0].lower().rstrip(";,()")
    return first in _SQL_FIRST_WORDS


# --dd-audiences matchers. Audience-authoring SQL either declares an audience
# explicitly (CREATE AUDIENCE <name>) or writes rows into an existing one via
# INSERT INTO <audience_name>. The INSERT arm deliberately excludes writes that
# target a dataset (the negative lookahead) so ordinary dataset loads don't get
# mistaken for audiences. Both patterns are case-insensitive. The trailing
# capture group grabs the identifier so we can annotate the export with it.
# A SQL identifier: a double-quoted / backticked / bracketed name (which may
# contain spaces), or a bare dotted token.
_IDENT = r'(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[A-Za-z0-9_.-]+)'
_RE_CREATE_AUDIENCE = re.compile(
    r"\bCREATE\s+AUDIENCE\b\s*(" + _IDENT + r")?", re.IGNORECASE)
_RE_INSERT_AUDIENCE = re.compile(
    r"\bINSERT\s+INTO\s+(?!.*dataset)(" + _IDENT + r")", re.IGNORECASE)


def _clean_ident(tok: str) -> str:
    """Tidy a captured SQL identifier for display -- drop surrounding quoting
    (`"`, backticks, brackets) and any trailing punctuation."""
    return (tok or "").strip().strip('`"[]').rstrip(";,()").strip()


def audience_name(sql: str) -> str | None:
    """Return the audience name if this SQL creates or populates an audience,
    otherwise None.

    Recognises `CREATE AUDIENCE <name>` and `INSERT INTO <audience_name>`
    (the latter only when it is not writing to a dataset). Matching is
    case-insensitive. Used by --dd-audiences both to filter the export and to
    emit the "Audience: <name>" metadata line in the mega Markdown file."""
    if not sql:
        return None
    m = _RE_CREATE_AUDIENCE.search(sql)
    if m:
        return _clean_ident(m.group(1)) or "(unnamed)"
    m = _RE_INSERT_AUDIENCE.search(sql)
    if m:
        return _clean_ident(m.group(1)) or "(unnamed)"
    return None


def _now_iso() -> str:
    """UTC, to the minute, and says so (house rule 24) -- e.g.
    '2026-11-13 10:40 UTC'. Goes into snapshot + combined-file headers."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def write_tenant_snapshot(templates: list[dict], dest_dir: Path,
                          annotate_audiences: bool = False) -> Path:
    """Persist this run's full template list (every sandbox, every owner) to a
    JSON snapshot at dest_dir/_snapshot.json. The cross-tenant mega writer
    reads these from each tenant's folder so a single file can span every
    Adobe org you've ever run against.

    When annotate_audiences is set (--dd-audiences), each entry also carries an
    "audience" key with the resolved audience name, so the mega Markdown writer
    can emit an "Audience: <name>" line without re-parsing. The key is omitted
    otherwise, keeping the default snapshot -- and downstream output -- byte-for
    -byte unchanged."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    snapshot_path = dest_dir / "_snapshot.json"

    def _entry(t: dict) -> dict:
        entry = {
            "id":       t.get("id", ""),
            "name":     t.get("name", "") or "(unnamed)",
            "sandbox":  t.get("_sandbox", "?"),
            "userId":   t.get("userId", ""),
            "created":  t.get("created", ""),
            "updated":  t.get("updated", ""),
            "sql":      t.get("sql", "") or "",
        }
        if annotate_audiences:
            entry["audience"] = audience_name(t.get("sql", "") or "") or ""
        return entry

    snapshot = {
        "tenant":        TENANT,
        "org_id":        ORG_ID,
        "generated_at":  _now_iso(),
        "script":        f"{SCRIPT_NAME} v{SCRIPT_VERSION}",
        "sandboxes":     sorted({t.get("_sandbox", "?") for t in templates}),
        "templates":     [_entry(t) for t in templates],
    }
    snapshot_path.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
    return snapshot_path


def _read_snapshots(sql_root: Path) -> list[dict]:
    out: list[dict] = []
    for snap_path in sorted(sql_root.glob("*/_snapshot.json")):
        try:
            out.append(json.loads(snap_path.read_text(encoding="utf-8")))
        except Exception as e:
            logger.error(f"Skipping malformed snapshot {snap_path}: {e}")
    return out


def write_cross_tenant_mega_markdown(sql_root: Path, snapshots: list | None = None,
        out_path: Path | None = None) -> Path:
    """Read every tenant's _snapshot.json under sql_root and assemble ONE
    cross-tenant Markdown file at sql_root/all_queries_mega_file.md. Each run
    refreshes its own tenant snapshot; other tenants' snapshots are preserved,
    so the mega file accumulates a complete cross-org archive."""
    snapshots = list(snapshots) if snapshots is not None else _read_snapshots(sql_root)

    md_path = out_path or sql_root / "all_queries_mega_file.md"

    lines: list[str] = []
    lines.append("# AEP Query Templates - All Tenants")
    lines.append("")
    lines.append("## Manifest")
    lines.append("")
    lines.append(f"- Generated: {_now_iso()}")
    lines.append(f"- Source script: {SCRIPT_NAME} v{SCRIPT_VERSION}")
    lines.append(f"- Tenants: {len(snapshots)}")
    for s in snapshots:
        valid = sum(1 for t in s.get("templates", [])
                    if looks_like_valid_sql(t.get("sql", "")))
        lines.append(f"  - `{s['tenant']}` (org `{s['org_id']}`): "
                     f"{valid} valid templates from "
                     f"{', '.join(f'`{sb}`' for sb in s.get('sandboxes', []))} "
                     f"- snapshot {s.get('generated_at', '?')}")
    lines.append("")

    for s in snapshots:
        lines.append(f"# Tenant: {s['tenant']}")
        lines.append("")
        lines.append(f"- Org ID: `{s['org_id']}`")
        lines.append(f"- Snapshot taken: {s.get('generated_at', '?')}")
        lines.append("")

        by_sandbox: dict[str, list[dict]] = {}
        skipped: list[dict] = []
        for t in s.get("templates", []):
            if not looks_like_valid_sql(t.get("sql", "") or ""):
                skipped.append(t)
                continue
            by_sandbox.setdefault(t.get("sandbox", "?"), []).append(t)

        for sb in sorted(by_sandbox):
            lines.append(f"## {s['tenant']} / `{sb}`")
            lines.append("")
            for t in by_sandbox[sb]:
                name = t.get("name", "") or "(unnamed)"
                tid = t.get("id", "")
                created = t.get("created", "")
                updated = t.get("updated", "")
                sql = (t.get("sql", "") or "").strip()
                lines.append(f"### {name}")
                lines.append("")
                lines.append(f"- ID: `{tid}`")
                lines.append(f"- Created: {created}")
                lines.append(f"- Updated: {updated}")
                # Present only on --dd-audiences snapshots; absent otherwise so
                # the default output format stays exactly as it was.
                audience = t.get("audience")
                if audience:
                    lines.append(f"- Audience: {audience}")
                lines.append("")
                lines.append("```sql")
                lines.append(sql)
                lines.append("```")
                lines.append("")

        if skipped:
            lines.append(f"## {s['tenant']} - Skipped (does not look like SQL)")
            lines.append("")
            for t in skipped:
                name = t.get("name", "") or "(unnamed)"
                tid = t.get("id", "")
                sb = t.get("sandbox", "?")
                preview = ((t.get("sql", "") or "").strip().replace("\n", " "))[:100]
                lines.append(f"- `{sb}` - {name} (`{tid}`): {preview!r}")
            lines.append("")

    md_path.write_text("\n".join(lines), encoding="utf-8")
    return md_path


def _rtf_escape(text: str) -> str:
    """Escape a string for inclusion in RTF body text.

    RTF reserves \\, { and }; everything outside 7-bit ASCII must be emitted
    as a \\uN? unicode escape (N is a signed 16-bit code unit). Newlines and
    tabs become RTF line/tab control words so SQL keeps its shape."""
    out: list[str] = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == "{":
            out.append("\\{")
        elif ch == "}":
            out.append("\\}")
        elif ch == "\n":
            out.append("\\line\n")
        elif ch == "\r":
            continue
        elif ch == "\t":
            out.append("\\tab ")
        elif ord(ch) < 128:
            out.append(ch)
        else:
            code = ord(ch)
            if code > 0xFFFF:  # outside the BMP -> surrogate pair
                code -= 0x10000
                hi = 0xD800 + (code >> 10)
                lo = 0xDC00 + (code & 0x3FF)
                out.append(f"\\u{hi}?\\u{lo - 65536}?")
            else:
                signed = code if code < 32768 else code - 65536
                out.append(f"\\u{signed}?")
    return "".join(out)


def write_cross_tenant_rtf(sql_root: Path, snapshots: list | None = None,
        out_path: Path | None = None) -> Path:
    """Assemble the same content as the mega Markdown file into a neat,
    formatted RTF document at sql_root/all_queries.rtf -- a title header,
    per-tenant / per-sandbox sections, bold query names, greyed metadata,
    and SQL in a monospace font. Reads the same _snapshot.json files, so it
    is purely a local render -- no network, no writes to AEP."""
    snapshots = list(snapshots) if snapshots is not None else _read_snapshots(sql_root)

    rtf_path = out_path or sql_root / "all_queries.rtf"
    total_valid = sum(
        sum(1 for t in s.get("templates", []) if looks_like_valid_sql(t.get("sql", "")))
        for s in snapshots
    )

    # Half-point font sizes (\fsN). f0 = Calibri (sans), f1 = Consolas (mono).
    # Colours: 1=black, 2=accent blue (headings), 3=grey (metadata).
    p: list[str] = []
    p.append(r"{\rtf1\ansi\ansicpg1252\deff0")
    p.append(r"{\fonttbl{\f0\fswiss Calibri;}{\f1\fmodern Consolas;}}")
    p.append(r"{\colortbl;\red20\green20\blue20;"
             r"\red0\green51\blue102;\red110\green110\blue110;}")
    p.append(r"\margl1440\margr1440\margt1440\margb1440")
    p.append(r"\sa120\f0\fs20\cf1")

    # ---- Title header ------------------------------------------------------
    p.append(r"{\qc\cf2\b\fs48 AEP Query Templates\b0\par}")
    p.append(r"{\qc\cf3\fs20 Read-only export \endash  human-authored "
             r"queries only\par}")
    p.append(r"\sa80\fs18\cf3")
    p.append(f"Generated: {_rtf_escape(_now_iso())}\\line")
    p.append(f"Source: {_rtf_escape(SCRIPT_NAME)} v{_rtf_escape(SCRIPT_VERSION)}\\line")
    p.append(f"Tenants: {len(snapshots)}  \\endash   "
             f"{total_valid} queries total\\par")
    for s in snapshots:
        valid = sum(1 for t in s.get("templates", [])
                    if looks_like_valid_sql(t.get("sql", "")))
        sbs = ", ".join(s.get("sandboxes", []))
        p.append(_rtf_escape(
            f"• {s['tenant']} (org {s['org_id']}): {valid} queries "
            f"from {sbs} — snapshot {s.get('generated_at', '?')}") + r"\par")
    p.append(r"\sa120\cf1\fs20")
    p.append(r"{\pard\brdrb\brdrs\brdrw10\brsp20\par}")

    # ---- Body --------------------------------------------------------------
    for s in snapshots:
        p.append(r"\sb240\cf2\b\fs36 "
                 + _rtf_escape(f"Tenant: {s['tenant']}") + r"\b0\cf1\par")
        p.append(r"\sb0\cf3\fs18 "
                 + _rtf_escape(f"Org {s['org_id']}  —  snapshot "
                               f"{s.get('generated_at', '?')}") + r"\cf1\fs20\par")

        by_sandbox: dict[str, list[dict]] = {}
        for t in s.get("templates", []):
            if not looks_like_valid_sql(t.get("sql", "") or ""):
                continue
            by_sandbox.setdefault(t.get("sandbox", "?"), []).append(t)

        for sb in sorted(by_sandbox):
            p.append(r"\sb200\cf2\b\fs28 "
                     + _rtf_escape(f"{sb}  ({len(by_sandbox[sb])})")
                     + r"\b0\cf1\par")
            for t in by_sandbox[sb]:
                name = t.get("name", "") or "(unnamed)"
                tid = t.get("id", "")
                created = t.get("created", "")
                updated = t.get("updated", "")
                sql = (t.get("sql", "") or "").strip()
                p.append(r"\sb160\b\fs24 " + _rtf_escape(name) + r"\b0\par")
                p.append(r"\sb0\cf3\fs16 "
                         + _rtf_escape(f"ID {tid}   •   created {created}"
                                       f"   •   updated {updated}")
                         + r"\cf1\par")
                p.append(r"\sb40\f1\fs18 " + _rtf_escape(sql) + r"\f0\fs20\par")

    p.append("}")
    rtf_path.write_text("".join(c if c.endswith("\n") else c + "\n" for c in p),
                        encoding="utf-8")
    return rtf_path


# Adobe provisions service/integration accounts (the AEP Insights Enablement
# data-warehouse loaders, Bizible, sample_data, etc.) under the "@AdobeID"
# IMS namespace. Real human users authenticate with hex userIds suffixed by
# their org domain (e.g. "@<client domain>"). "@AdobeID" is therefore a clean,
# org-independent marker for "this is a system query, not human-authored".
_SYSTEM_OWNER_SUFFIX = "@AdobeID"


def _is_system_query(t: dict) -> bool:
    """True if a template is owned by an Adobe system/service account rather
    than a human. Used to keep auto-provisioned queries out of the export."""
    return (t.get("userId") or "").endswith(_SYSTEM_OWNER_SUFFIX)


_NO_ACCESS_SANDBOXES: list[str] = []  # populated by fetch_templates_in_sandbox


def fetch_templates_in_sandbox(sandbox: str) -> list[dict]:
    """Fetch all templates from a single sandbox, tagging each with `_sandbox`.

    A 403 from this endpoint means the token authenticated fine but the user
    lacks Query Service permission in *this specific sandbox*. That's not an
    error condition for the run -- it's expected on tokens scoped to one or
    two sandboxes per org. Log it as a warning and move on; we'll show a
    summary at the end."""
    logger.info(f"Sandbox '{sandbox}': listing templates...")
    headers = auth_headers(sandbox=sandbox)
    out: list[dict] = []
    start = None
    page = 0
    while True:
        page += 1
        params = {"limit": PAGE_LIMIT, "orderby": "-created"}
        if start:
            params["start"] = start
        status, text = http_request("GET", TEMPLATES_URL, headers, params=params)
        if status == 401:
            logger.error("401 Unauthorized - token expired/invalid.")
            sys.exit(1)
        if status == 403:
            logger.warning(f"  no Query Service access in sandbox '{sandbox}' "
                           f"(token lacks the right scope/role here).")
            _NO_ACCESS_SANDBOXES.append(sandbox)
            return []
        if status < 200 or status >= 300:
            logger.error(f"  page {page}: HTTP {status} {text[:200]}")
            break
        body = json.loads(text)
        batch = body.get("templates", [])
        for t in batch:
            t["_sandbox"] = sandbox
        out.extend(batch)
        logger.info(f"  page {page}: got {len(batch)} (sandbox total {len(out)}).")
        next_cursor = (body.get("_page") or {}).get("next")
        if not batch or len(batch) < PAGE_LIMIT or not next_cursor:
            break
        start = next_cursor
    logger.info(f"  sandbox '{sandbox}' done - {len(out)} templates.")
    return out


def _schedule_template_id(sched: dict) -> str:
    """Pull the referenced query-template ID out of one schedule object.

    Tolerates the shapes the QS /schedules API has used: a top-level
    templateId/queryTemplateId, or one nested under the schedule's `query`."""
    for key in ("templateId", "queryTemplateId"):
        if sched.get(key):
            return sched[key]
    query = sched.get("query") or {}
    for key in ("templateId", "queryTemplateId", "id"):
        if query.get(key):
            return query[key]
    return ""


def fetch_schedule_template_ids_in_sandbox(sandbox: str) -> set[str]:
    """Return the set of template IDs that have at least one schedule in a
    single sandbox (QS /schedules API).

    Mirrors fetch_templates_in_sandbox's paging and error handling: a 403 means
    the token has no schedule access in this sandbox -- expected, not fatal, so
    we warn and return what we have."""
    logger.info(f"Sandbox '{sandbox}': listing query schedules...")
    headers = auth_headers(sandbox=sandbox)
    ids: set[str] = set()
    start = None
    page = 0
    while True:
        page += 1
        params = {"limit": PAGE_LIMIT, "orderby": "-created"}
        if start:
            params["start"] = start
        status, text = http_request("GET", SCHEDULES_URL, headers, params=params)
        if status == 401:
            logger.error("401 Unauthorized - token expired/invalid.")
            sys.exit(1)
        if status == 403:
            logger.warning(f"  no Query Service schedule access in sandbox "
                           f"'{sandbox}' (token lacks the right scope/role here).")
            return ids
        if status < 200 or status >= 300:
            logger.error(f"  schedules page {page}: HTTP {status} {text[:200]}")
            break
        body = json.loads(text)
        batch = body.get("schedules", [])
        for sched in batch:
            tid = _schedule_template_id(sched)
            if tid:
                ids.add(tid)
        logger.info(f"  page {page}: {len(batch)} schedule(s) "
                    f"(scheduled templateIds so far {len(ids)}).")
        next_cursor = (body.get("_page") or {}).get("next")
        if not batch or len(batch) < PAGE_LIMIT or not next_cursor:
            break
        start = next_cursor
    logger.info(f"  sandbox '{sandbox}' schedules done - "
                f"{len(ids)} scheduled template(s).")
    return ids


def fetch_scheduled_template_ids(sandboxes: list[str]) -> set[str]:
    """Collect, across the given sandboxes, the IDs of every template that has
    an associated Query Service schedule. Used by --scheduled-only."""
    ids: set[str] = set()
    for sb in sandboxes:
        ids |= fetch_schedule_template_ids_in_sandbox(sb)
    return ids


def discover_sandboxes() -> list[str]:
    """Resolve which sandboxes to scan.

    SANDBOX="all" tries the sandbox-management API. If that fails (typically
    HTTP 403 on tokens without management scope), fall back to SANDBOX_NAMES
    so the script still works on minimally-scoped tokens. Hard-fails only when
    both the API call AND the configured fallback list are empty."""
    if SANDBOX != "all":
        return [SANDBOX]
    sandboxes = list_sandboxes()
    if sandboxes:
        logger.info(f"Using {len(sandboxes)} sandbox(es) from sandbox-management API.")
        return sandboxes
    if SANDBOX_NAMES:
        logger.info(f"Sandbox-management API returned nothing; using "
                    f"configured SANDBOX_NAMES fallback: {SANDBOX_NAMES}")
        return list(SANDBOX_NAMES)
    logger.error("Sandbox listing returned empty AND SANDBOX_NAMES is empty. "
                 "Either get a token with sandbox-management read scope, or "
                 "fill in sandbox_names in config.json.")
    sys.exit(1)


def prepare_folder_structure(sandboxes: list[str]) -> None:
    """Create sql/<sandbox>/ for every sandbox upfront so the layout is visible
    before we fetch anything."""
    SQL_DIR.mkdir(parents=True, exist_ok=True)
    for sb in sandboxes:
        (SQL_DIR / sanitize_filename(sb)).mkdir(parents=True, exist_ok=True)
    logger.info(f"Folder structure ready under {SQL_DIR}: {sandboxes}")


def fetch_all_templates(sandboxes: list[str]) -> list[dict]:
    """Fetch templates from each of the given sandboxes."""
    _NO_ACCESS_SANDBOXES.clear()
    all_templates: list[dict] = []
    for sb in sandboxes:
        all_templates.extend(fetch_templates_in_sandbox(sb))
    accessed = len(sandboxes) - len(_NO_ACCESS_SANDBOXES)
    summary = (f"Done - {len(all_templates)} templates from {accessed} of "
               f"{len(sandboxes)} sandbox(es)")
    if _NO_ACCESS_SANDBOXES:
        summary += (f"; no Query Service access in: "
                    f"{', '.join(_NO_ACCESS_SANDBOXES)}")
    logger.info(summary + ".")
    return all_templates


def _interactive() -> bool:
    """True when we can prompt the user (stdin is a real terminal). When piped
    or scheduled, menus are skipped and sensible defaults are used instead."""
    try:
        return sys.stdin.isatty()
    except Exception:
        return False


def select_sandboxes(flags: dict) -> list[str]:
    """Resolve which sandbox(es) to fetch from -- the 'mode' for this run.

    Precedence: an explicit --sandbox on the CLI wins; otherwise we discover
    the sandboxes this credential can see and, when interactive, let the user
    narrow to a subset. Non-interactive runs fetch every discovered sandbox."""
    available = discover_sandboxes()
    if flags.get("sandboxes"):
        wanted = flags["sandboxes"]
        known  = {s.lower(): s for s in available}
        chosen = [known.get(w.lower(), w) for w in wanted]
        logger.info(f"Sandbox(es) from --sandbox: {chosen}")
        return chosen
    if not _interactive() or len(available) <= 1:
        return available

    bar = f"{ANSI['bold']}{ANSI['cyan']}{'=' * 70}{ANSI['reset']}"
    print()
    print(bar)
    print(f"  Sandboxes visible to '{TENANT}'")
    print("-" * 70)
    for i, sb in enumerate(available, 1):
        print(f"  {i:>2}  {sb}")
    print(bar)
    raw = input("\nFetch which sandbox(es)? number(s) e.g. 1,3, or 'all' "
                "[all]: ").strip()
    if not raw or raw.lower() == "all":
        return available
    chosen: list[str] = []
    for tok in raw.replace(",", " ").split():
        if tok.isdigit() and 1 <= int(tok) <= len(available):
            chosen.append(available[int(tok) - 1])
        else:
            logger.warning(f"Ignoring invalid choice: {tok}")
    return chosen or available


def export_by_sandbox(templates: list[dict], sandboxes: list[str], flags: dict) -> None:
    """v1.2.0 -- a client listed in config.json: everything for a sandbox goes in
    that sandbox's own folder, beside its Data Dictionary, and every name says
    whose queries, which sandbox and when (house rules 20, 24):

      AEP Data Dictionaries/<Sandbox>/SQL - every saved query in <Sandbox>/
        Saved queries - <Client> - <Sandbox> - <date>.rtf / .md   (newest only)
        Each saved query as its own file - <Sandbox>/<name>.sql
      older combined files -> that sandbox's archive folder.
    The run's snapshot is run-to-run state, so it stays in the repo's output/
    (house rule 21)."""
    import shutil
    from datetime import datetime, timezone
    from toolkit_internals import output_paths
    label = output_paths.client_label(_CLIENT)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    entries = json.loads(write_tenant_snapshot(
        templates, CACHE_DIR, annotate_audiences=flags.get("dd_audiences", False)
    ).read_text(encoding="utf-8"))
    titles = {r["name"]: r["title"] for r in _sandbox_records()}
    for sb in sandboxes:
        mine = [t for t in templates if t.get("_sandbox") == sb]
        if not mine:
            continue
        title = output_paths.sandbox_title(ORG_ID, sb, titles.get(sb, ""))
        d = output_paths.sandbox_folders(ORG_ID, title)
        home = d["dictionary"] / f"SQL - every saved query in {title}"
        each = home / f"Each saved query as its own file - {title}"
        # Older combined files, and .sql files for queries that no longer
        # exist, go to the sandbox's archive: the folder only holds this run.
        keep = {f"{sanitize_filename(t.get('name', '') or 'untitled')}.sql" for t in mine}
        stale = [p for p in home.glob("Saved queries - *") if today not in p.name]
        stale += [p for p in each.glob("*.sql") if p.name not in keep] if each.exists() else []
        for p in stale:
            dest = d["archive"] / f"SQL - {title}" / p.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(dest))
        for t in mine:
            save_template_sql(t, each, flat=True)
        snap = {**{k: v for k, v in entries.items() if k != "templates"},
                "tenant": title, "sandboxes": [sb],
                "templates": [e for e in entries["templates"] if e.get("sandbox") == sb]}
        stem = f"Saved queries - {title} - {today}"
        write_cross_tenant_mega_markdown(home, [snap], home / f"{stem}.md")
        write_cross_tenant_rtf(home, [snap], home / f"{stem}.rtf")
        logger.info(f"{title}: {len(mine)} saved quer(ies) -> {home}")


def _sandbox_records() -> list[dict]:
    """[{name, title}] for the org's sandboxes; [] if the listing fails."""
    try:
        headers = auth_headers(sandbox="")
        headers.pop("x-sandbox-name", None)
        status, text = http_request("GET", SANDBOX_URL, headers)
        data = json.loads(text) if 200 <= status < 300 else {}
        return [{"name": x.get("name"), "title": x.get("title", "")} for x in data.get("sandboxes") or []]
    except Exception as e:
        logger.debug(f"sandbox titles unavailable ({e}); using names")
        return []


def run_for_cred(service: str, flags: dict) -> None:
    """Run the full read-only fetch+export pipeline for one credential set."""
    try:
        conf = credential_loader.load_creds(service)
    except credential_loader.CredsError as e:
        logger.error(f"Failed to load credentials for {service!r}: {e}")
        return
    apply_config(conf, service)

    print_banner()
    logger.info(f"{SCRIPT_NAME} starting for '{TENANT}' "
                f"(read-only -- no writes back to AEP).")
    print_user_id_map()

    # 1. Choose which sandbox(es) to scan (CLI flag, prompt, or all), then lay
    #    out sql/<sandbox>/ folders BEFORE fetching so the structure is visible
    #    (and any listing failure stops us early).
    sandboxes = select_sandboxes(flags)
    if not _CLIENT:
        prepare_folder_structure(sandboxes)

    # 2. Fetch every template from every accessible sandbox (no owner filter --
    #    a fetcher pulls everything it can see).
    templates = fetch_all_templates(sandboxes)

    # 2b. Drop system-owned templates (Adobe service accounts: AEP Insights
    #     Enablement loaders, Bizible, sample_data, ...). We want only
    #     human-authored queries in the export.
    from collections import Counter
    system = [t for t in templates if _is_system_query(t)]
    templates = [t for t in templates if not _is_system_query(t)]
    if system:
        owners = ", ".join(f"{uid} ({n})" for uid, n
                           in Counter(t.get("userId", "") for t in system).most_common())
        logger.info(f"Excluded {len(system)} system-owned template(s): {owners}")
        logger.info(f"{len(templates)} human-authored template(s) remain.")

    # 2c. Optional, combinable filters. Each narrows `templates` in place; with
    #     no flags both are skipped and behaviour is unchanged.
    if flags.get("scheduled_only"):
        scheduled_ids = fetch_scheduled_template_ids(sandboxes)
        before = len(templates)
        templates = [t for t in templates if t.get("id") in scheduled_ids]
        logger.info(f"--scheduled-only: {len(templates)} of {before} "
                    f"template(s) have a schedule.")

    if flags.get("dd_audiences"):
        before = len(templates)
        templates = [t for t in templates
                     if audience_name(t.get("sql", "") or "")]
        logger.info(f"--dd-audiences: {len(templates)} of {before} "
                    f"template(s) create or populate an audience.")

    # 3. Print the summary table.
    rows = []
    for t in templates:
        tid     = t.get("id", "")
        name    = t.get("name", "") or "(unnamed)"
        sandbox = t.get("_sandbox", "?")
        client  = t.get("clientId", "") or ""
        created = (t.get("created", "") or "")[:19]
        userid  = t.get("userId", "") or ""
        sql     = (t.get("sql", "") or "").strip().replace("\n", " ")[:80]
        rows.append((created, sandbox, client, userid, tid, name, sql))

    print()
    print(f"{'CREATED':<20} {'SANDBOX':<10} {'CLIENT':<25} {'USERID':<55} {'ID':<38} {'NAME':<40} SQL")
    print("-" * 230)
    for created, sandbox, client, userid, tid, name, sql in rows:
        owner = _display_owner(userid) if userid else ""
        print(f"{created:<20} {sandbox:<10} {client:<25} {owner:<55} {tid:<38} {name:<40} {sql}")
    print(f"\nTotal: {len(rows)} templates")

    if not templates:
        return

    # 4. Save each template's SQL to disk. Pure local writes -- nothing is
    #    sent back to AEP.
    if not _CLIENT:
        for t in templates:
            path = save_template_sql(t, SQL_DIR)
            logger.info(f"  -> {path.relative_to(SQL_DIR.parent)}")

    # 5. Snapshot this run's full template list to sql/<tenant>/_snapshot.json,
    #    then rebuild the cross-tenant mega file at sql/all_queries_mega_file.md
    #    by reading every tenant's snapshot. This way one file accumulates every
    #    org you've run against (one label per tenant) instead of a per-tenant
    #    file each time.
    if not _CLIENT:
        snap_path = write_tenant_snapshot(
            templates, SQL_DIR, annotate_audiences=flags.get("dd_audiences", False))
        logger.info(f"Snapshot: {snap_path.relative_to(SQL_DIR.parent.parent)} "
                    f"({len(templates)} templates from {len(sandboxes)} sandbox(es))")

    if _CLIENT:
        export_by_sandbox(templates, sandboxes, flags)
        return
    sql_root = SQL_DIR.parent
    md_path = write_cross_tenant_mega_markdown(sql_root)
    logger.info(f"Mega file (cross-tenant): "
                f"{md_path.relative_to(SQL_DIR.parent.parent)}")
    rtf_path = write_cross_tenant_rtf(sql_root)
    logger.info(f"RTF (cross-tenant):       "
                f"{rtf_path.relative_to(SQL_DIR.parent.parent)}")


def parse_args(argv: list[str]) -> tuple[dict, list[str]]:
    """Split argv into (flags, names). Positional names are credential-set
    service names (spaces or hyphens both accepted). Flags:
        --all / -a        select every stored credential set
        --sandbox NAME    fetch only NAME (repeatable) -- skips the sandbox menu
        --scheduled-only  keep only templates that have a QS schedule
        --dd-audiences    keep only audience-authoring templates (and annotate
                          them with "Audience: <name>" in the mega Markdown)
    --scheduled-only and --dd-audiences are combinable (applied as AND).
    """
    flags: dict = {"all": False, "sandboxes": [],
                   "scheduled_only": False, "dd_audiences": False}
    names: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--all", "-a"):
            flags["all"] = True
        elif a in ("--sandbox", "--sandboxes", "-s"):
            if i + 1 < len(argv):
                flags["sandboxes"].append(argv[i + 1])
                i += 1
        elif a.startswith("--sandbox="):
            flags["sandboxes"].append(a.split("=", 1)[1])
        elif a == "--scheduled-only":
            flags["scheduled_only"] = True
        elif a == "--dd-audiences":
            flags["dd_audiences"] = True
        elif a.startswith("-"):
            logger.warning(f"Ignoring unknown flag: {a}")
        else:
            names.append(a)
        i += 1
    return flags, names


def _match_cred(name: str, services: list[str]) -> str | None:
    """Resolve a credential name from the CLI to a stored service name. Matches
    tolerating hyphen/space/underscore differences and case (so 'acme-alpha'
    finds a service stored as 'acme alpha')."""
    def norm(s: str) -> str:
        return s.lower().replace(" ", "").replace("-", "").replace("_", "")
    target = norm(name)
    for svc in services:
        if norm(svc) == target:
            return svc
    return None


def main() -> None:
    flags, names = parse_args(sys.argv[1:])
    print(credential_loader.source_banner(), file=sys.stderr)
    services = credential_loader.list_services()

    if not services:
        logger.error("No credentials found in the keyring vault or the creds/ "
                     "folder. Add one with platform_access_and_audit/credential_keyring_manager_and_access_probe.py store "
                     "(or migrate), or drop a <service>.json in creds/.")
        sys.exit(1)

    if flags["all"]:
        chosen = list(services)
    elif names:
        chosen = []
        for n in names:
            svc = _match_cred(n, services)
            if svc:
                chosen.append(svc)
            else:
                logger.warning(f"No credential set named {n!r}. "
                               f"Known: {', '.join(services)}")
        if not chosen:
            sys.exit(1)
    elif _interactive():
        chosen = cred_menu(services)
    else:
        logger.error("No credential set specified and not running "
                     "interactively. Pass a name or --all.")
        sys.exit(1)

    if not chosen:
        logger.warning("Nothing chosen. Exiting.")
        return

    for service in chosen:
        run_for_cred(service, flags)


if __name__ == "__main__":
    main()
