"""Where a tool's output goes: one folder per client, so clients never mix.

The clients live in the gitignored config.json, never in code:

    "output_by_client": {
        "clients": {
            "<client>": {"org_ids": ["<org id>@AdobeOrg"],
                         "label": "<short name used inside folder names>",
                         "folder": "<name of the client's top folder>",
                         "root": "<full path of the client's top folder>",
                         "sandbox_titles": {"<sandbox name>": "<title people know it by>"}}
        }
    }

"root" wins over "folder"; with neither the top folder is <output>/<client>.
<output> is AEP_OUTPUT_DIR, else the repo's gitignored output/ folder.

The layout (v2, 2026-11-13) is the same for every client, and every folder
says what is in it, so someone opening it for the first time can find their way:

    <client top folder>/
      AEP Data Dictionaries/
        <Client> <Sandbox>/                            e.g. Acme UK Prod
          Data Dictionary - <sandbox> - <date>.xlsx    the newest only
          Data Dictionary Explorer - <Sandbox>/        the newest Explorer page
          PQL - how each <Sandbox> audience is built/  the newest full-PQL sidecar
          Run logs - <Sandbox> Data Dictionary/        every run's log
      Archive - older <label> Data Dictionaries and reports/
        <Sandbox> - older Data Dictionaries, Explorers and PQL/

An org no client lists keeps the old flat layout (<output>/data_dictionary_explorer_and_audience_tools/...),
so nothing changes for anyone without the block.

    from toolkit_internals import output_paths
    d = output_paths.sandbox_folders(conf["org_id"], "UK Prod")
    d["dictionary"], d["explorer"], d["pql"], d["logs"], d["archive"]
"""
from __future__ import annotations

import json
import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_FILE = REPO_ROOT / "config.json"
CONFIG_KEY = "output_by_client"
DICTIONARIES = "AEP Data Dictionaries"
ARCHIVE_PREFIX = "Archive - older "
KINDS = ("data_dictionary", "data_dictionary_explorer", "pql", "archive")


def output_root() -> Path:
    return Path(os.environ.get("AEP_OUTPUT_DIR") or REPO_ROOT / "output")


def clients(config_file: Path = CONFIG_FILE) -> dict[str, dict]:
    if not config_file.exists():
        return {}
    block = json.loads(config_file.read_text(encoding="utf-8")).get(CONFIG_KEY) or {}
    return {name: c for name, c in (block.get("clients") or {}).items() if isinstance(c, dict)}


def client_for(org_id: str, config_file: Path = CONFIG_FILE) -> str:
    """The client an org belongs to, or '' when none lists it."""
    for name, c in clients(config_file).items():
        if org_id and org_id in (c.get("org_ids") or []):
            return name
    return ""


def client_root(name: str, config_file: Path = CONFIG_FILE) -> Path:
    c = clients(config_file).get(name) or {}
    if c.get("root"):
        return Path(c["root"])
    return output_root() / (c.get("folder") or name)


def client_label(name: str, config_file: Path = CONFIG_FILE) -> str:
    return (clients(config_file).get(name) or {}).get("label") or name


def client_credit(name: str, config_file: Path = CONFIG_FILE) -> str:
    """The line crediting the product a client's dictionaries belong to (its
    'credit' in config.json); '' when it has none."""
    return str((clients(config_file).get(name) or {}).get("credit") or "").strip()


def client_setting(name: str, key: str, config_file: Path = CONFIG_FILE) -> str:
    """One of a client's own settings in config.json (e.g. 'usage_url'); '' when absent."""
    return str((clients(config_file).get(name) or {}).get(key) or "").strip()


def client_for_path(path: Path, config_file: Path = CONFIG_FILE) -> str:
    """The client whose output folder holds `path`, or ''."""
    try:
        p = Path(path).resolve()
    except OSError:
        return ""
    for name in clients(config_file):
        root = client_root(name, config_file).resolve()
        if root == p or root in p.parents:
            return name
    return ""


def sandbox_title(org_id: str, sandbox: str, api_title: str = "",
                  config_file: Path = CONFIG_FILE) -> str:
    """The name people know a sandbox by, with the client in front so nobody
    has to guess whose it is ('Acme UK Prod', not 'UK Prod'): config's
    sandbox_titles, else Adobe's title, else its name."""
    name = client_for(org_id, config_file)
    c = clients(config_file).get(name) or {}
    t = (c.get("sandbox_titles") or {}).get(sandbox) or api_title or sandbox
    label = client_label(name, config_file) if name else ""
    return t if not label or t.lower().startswith(label.lower()) else f"{label} {t}"


def _safe(s: str) -> str:
    return "".join(ch for ch in s if ch not in '<>:"/\\|?*').strip() or "sandbox"


def sandbox_folders(org_id: str, title: str, config_file: Path = CONFIG_FILE) -> dict[str, Path]:
    """Every folder one sandbox's dictionary run writes to (not created)."""
    name = client_for(org_id, config_file)
    t = _safe(title)
    if not name:       # the old flat layout
        base = output_root() / "data_dictionary"
        return {"dictionary": base, "explorer": base, "pql": base / "pql",
                "logs": base / "logs", "archive": base / "archive"}
    root = client_root(name, config_file)
    here = root / DICTIONARIES / t
    return {"dictionary": here,
            "explorer": here / f"Data Dictionary Explorer - {t}",
            "pql": here / f"PQL - how each {t} audience is built",
            "logs": here / f"Run logs - {t} Data Dictionary",
            "archive": root / f"{ARCHIVE_PREFIX}{_safe(client_label(name, config_file))} Data Dictionaries and reports"
                            / f"{t} - older Data Dictionaries, Explorers and PQL"}


def folders_for_workbook(wb_path: Path) -> dict[str, Path] | None:
    """The sandbox folders a workbook sits in, read from where it is (v2 layout); None otherwise."""
    here = wb_path.parent
    if here.parent.name != DICTIONARIES:
        return None
    root, t = here.parent.parent, here.name
    arch = next((p for p in root.iterdir() if p.is_dir() and p.name.startswith(ARCHIVE_PREFIX)), None) \
        or root / f"{ARCHIVE_PREFIX}Data Dictionaries and reports"
    return {"dictionary": here,
            "explorer": here / f"Data Dictionary Explorer - {t}",
            "pql": here / f"PQL - how each {t} audience is built",
            "logs": here / f"Run logs - {t} Data Dictionary",
            "archive": arch / f"{t} - older Data Dictionaries, Explorers and PQL"}


def all_dictionary_folders(config_file: Path = CONFIG_FILE) -> list[tuple[str, Path]]:
    """(client, folder) for every sandbox folder of every client, then the old flat one as ''."""
    out = []
    for name in clients(config_file):
        base = client_root(name, config_file) / DICTIONARIES
        if base.is_dir():
            out += [(name, p) for p in sorted(base.iterdir()) if p.is_dir()]
    return out + [("", output_root() / "data_dictionary")]


def pql_name(title: str, date: str) -> str:
    """The full-PQL sidecar's file name: says whose audiences and when."""
    return f"Audience rules (PQL) - {_safe(title)} - {date}.jsonl"


def _norm(s: str) -> str:
    return " ".join(s.lower().replace("-", " ").replace("_", " ").split())


TITLES_FILE = REPO_ROOT / "output" / "_Tool caches - safe to ignore, not reports" / "sandbox_titles.json"


def remember_title(org_id: str, sandbox: str, title: str) -> None:
    """Note what a sandbox's folder is called, so a tool asked for 'uitest' can
    find 'Acme Access All Areas (UI Test)'. Run-to-run state: repo output only."""
    try:
        data = json.loads(TITLES_FILE.read_text(encoding="utf-8")) if TITLES_FILE.exists() else {}
        data.setdefault(org_id, {})[sandbox] = title
        TITLES_FILE.parent.mkdir(parents=True, exist_ok=True)
        TITLES_FILE.write_text(json.dumps(data, indent=1), encoding="utf-8")
    except (OSError, ValueError):
        pass


def _remembered(org_id: str, sandbox: str) -> str:
    try:
        return json.loads(TITLES_FILE.read_text(encoding="utf-8")).get(org_id, {}).get(sandbox, "")
    except (OSError, ValueError):
        return ""


def newest_dictionary(sandbox: str, client: str = "", config_file: Path = CONFIG_FILE) -> list[tuple[str, Path]]:
    """[(client, workbook)] -- the newest Data Dictionary per client for a
    sandbox given by its name ('prod') or its full title ('Acme UK Prod').
    Finds both the new names ('Data Dictionary - Acme UK Prod - <date>') and
    the old ones ('Data Dictionary - prod - <date>')."""
    found: dict[str, list[Path]] = {}
    for name, folder in all_dictionary_folders(config_file) + all_folders("data_dictionary", config_file):
        if client and name != client:
            continue
        org = ((clients(config_file).get(name) or {}).get("org_ids") or [""])[0]
        want = {_norm(sandbox), _norm(sandbox_title(org, sandbox, "", config_file)) if name else "",
                _norm(_remembered(org, sandbox)) if name else ""} - {""}
        for p in folder.glob("Data Dictionary - * - ????-??-??*.xlsx"):
            label = p.stem[len("Data Dictionary - "):].rsplit(" - ", 1)[0]
            if _norm(label) in want:
                found.setdefault(name, []).append(p)
    return [(n, max(ps, key=lambda p: p.stat().st_mtime)) for n, ps in found.items()]


def pql_for_workbook(wb_path: Path, sandbox: str = "") -> Path | None:
    """The full-PQL sidecar that belongs to a workbook, new name or old."""
    import re
    m = re.match(r"Data Dictionary - (.+?) - (\d{4}-\d{2}-\d{2})", wb_path.stem)
    if not m:
        return None
    label, date = m.group(1), m.group(2)
    v2 = folders_for_workbook(wb_path)
    dirs = [v2["pql"]] if v2 else []
    dirs += [wb_path.parent / "pql", wb_path.parent.parent / "pql"]
    names = [pql_name(label, date), f"audiences_pql_{sandbox or label}_{date.replace('-', '')}.jsonl"]
    return next((d / n for d in dirs for n in names if (d / n).exists()), dirs[0] / names[0] if dirs else None)


# ---- the v1 layout, kept for anything still asking by kind -------------------
def folder(org_id: str, kind: str, config_file: Path = CONFIG_FILE) -> Path:
    """Folder for one kind of output for this org's client (not created). v1 layout."""
    if kind not in KINDS:
        raise ValueError(f"unknown output kind {kind!r}; one of {', '.join(KINDS)}")
    name = client_for(org_id, config_file)
    if not name:       # the old flat layout
        base = output_root() / "data_dictionary"
        return {"data_dictionary": base, "data_dictionary_explorer": base,
                "pql": base / "pql", "archive": base / "archive"}[kind]
    return client_root(name, config_file) / kind


def all_folders(kind: str, config_file: Path = CONFIG_FILE) -> list[tuple[str, Path]]:
    """(client, folder) for every client, then the old flat one as ''. v1 layout."""
    out = [(name, client_root(name, config_file) / kind) for name in clients(config_file)]
    return out + [("", folder("", kind, config_file))]
