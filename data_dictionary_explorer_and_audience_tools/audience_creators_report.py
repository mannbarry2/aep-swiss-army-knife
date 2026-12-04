#!/usr/bin/env python3
"""
data_dictionary_explorer_and_audience_tools/audience_creators_report.py
=======================================================================
Who is creating audiences, how, and what they are making -- over the last N
days (default 30) -- as one self-contained HTML page with charts and tables.

READ-ONLY: GETs only (the audiences API and the User Management directory).
Nothing in AEP is changed.

For every audience created in the window it shows:
    when, its name and description, who made it (name, email, account id),
    how (the method: rules in Segment Builder, Data Distiller SQL, an upload,
    Audience Composition, ...), how it is evaluated (batch / streaming / edge),
    whether it is still published, and how many profiles it has.
Per person: how many they made, by which methods, and the naming prefixes they
use (a quick read of "what they're doing").

Consultants: the directory cannot tell an outside consultant from staff, so
they are marked from config.json (gitignored), in the client's block:
    "audience_creators": {
        "consultants": ["someone@example.com", ...],          # exact emails, and/or
        "consultant_account_pattern": "^(INE|UKE)1249"        # a regex on the account id
    }
or on the command line with --consultants=a@x,b@y / --consultant-pattern=REGEX.
Without either, nobody is marked.

The audiences API only lists audiences that still exist: one made and deleted
inside the window is not counted (the page says so).

Usage:
    python data_dictionary_explorer_and_audience_tools/audience_creators_report.py "<credential>" --sandbox prod
    python data_dictionary_explorer_and_audience_tools/audience_creators_report.py "<credential>" --sandbox prod --days 14

Output (people's names are in it, so it stays in the repo's gitignored output/,
or AEP_OUTPUT_DIR -- never the shared client folder):
    Audience creators - <title> - <date>.html
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from toolkit_internals import credential_loader, output_paths  # noqa: E402
from data_dictionary_explorer_and_audience_tools import data_distiller_audience_expiry_countdown as dd  # noqa: E402

SCRIPT_NAME = "audience_creators_report"
SCRIPT_VERSION = "1.0.0"
SCRIPT_DATE = "2026-12-04"
SCRIPT_AUTHOR = "Barry Mann"

logger = logging.getLogger(SCRIPT_NAME)
OUTPUT_DIR = Path(os.environ.get("AEP_OUTPUT_DIR") or Path(__file__).resolve().parents[1] / "output")
USERS_URL = "https://usermanagement.adobe.io/v2/usermanagement/users"
CONFIG_KEY = "audience_creators"

# Fixed order = fixed colour slot: a method keeps its colour whatever else is on the page.
METHODS = [
    ("REAL_TIME_CUSTOMER_PROFILE", "Rules (Segment Builder)"),
    ("DATA_DISTILLER", "Data Distiller (SQL)"),
    ("CUSTOM_UPLOAD", "Upload / external"),
    ("AUDIENCE_ORCHESTRATION", "Audience Composition"),
    ("CUSTOMER_JOURNEY_ANALYTICS", "Customer Journey Analytics"),
    ("LOOK_ALIKE", "Look-alike"),
]
METHOD_LABEL = dict(METHODS)
OTHER_METHOD = "Other"


# ---------------------------------------------------------------- shaping (pure)
def method_of(aud: dict) -> str:
    return METHOD_LABEL.get(str(aud.get("originName") or ""), OTHER_METHOD)


def evaluation_of(aud: dict) -> str:
    ev = aud.get("evaluationInfo") or {}
    if (ev.get("synchronous") or {}).get("enabled"):
        return "Edge"
    if (ev.get("continuous") or {}).get("enabled"):
        return "Streaming"
    if (ev.get("batch") or {}).get("enabled"):
        return "Batch"
    return ""


def prefix_of(name: str) -> str:
    """The naming prefix people use to group their work ('ts', 'AUD', 'JA')."""
    tok = re.split(r"[_\s\-:|]+", (name or "").strip(), maxsplit=1)[0]
    return tok.upper() if 1 <= len(tok) <= 12 else ""


def person_of(actor: str, directory: dict) -> dict:
    """Who an IMS id is: a person from the directory, an API integration, or Adobe."""
    u = directory.get(actor or "") or {}
    if u:
        name = " ".join(x for x in (u.get("firstname"), u.get("lastname")) if x).strip()
        return {"key": actor, "name": name or u.get("email") or actor, "email": u.get("email") or "",
                "account": u.get("username") or "", "kind": "person"}
    if str(actor).endswith("@techacct.adobe.com"):
        return {"key": actor, "name": f"API integration {actor[:8]}", "email": "", "account": "", "kind": "api"}
    if str(actor).endswith("@AdobeID"):
        return {"key": actor, "name": f"Adobe service ({actor.split('@')[0]})", "email": "", "account": "",
                "kind": "adobe"}
    return {"key": actor or "?", "name": actor or "(unknown)", "email": "", "account": "", "kind": "unknown"}


def is_consultant(p: dict, emails: set[str], pattern: str) -> bool:
    if p["kind"] != "person":
        return False
    if p["email"].lower() in emails:
        return True
    return bool(pattern) and re.search(pattern, p["account"] or "") is not None


def shape(audiences: list[dict], directory: dict, days: int, now: datetime,
          emails: set[str] | None = None, pattern: str = "") -> dict:
    """The page's data: one row per audience created in the window, one per person."""
    emails = {e.lower() for e in (emails or set())}
    start = now - timedelta(days=days)
    rows, people = [], {}
    for a in audiences:
        created = dd._parse_dt(a.get("creationTime") or a.get("createEpoch"))
        if not created or created < start or created > now:
            continue
        p = person_of(a.get("createdBy") or "", directory)
        p["consultant"] = is_consultant(p, emails, pattern)
        people.setdefault(p["key"], p)
        rows.append({
            "created": created.strftime("%Y-%m-%d"), "time": created.strftime("%H:%M"),
            "name": a.get("name") or "(unnamed)", "description": (a.get("description") or "").strip(),
            "who": p["key"], "method": method_of(a), "evaluation": evaluation_of(a),
            "state": a.get("lifecycleState") or "", "profiles": dd._profile_count(a),
            "prefix": prefix_of(a.get("name") or ""), "id": a.get("id") or "",
        })
    rows.sort(key=lambda r: (r["created"], r["time"]), reverse=True)
    summary = []
    by = defaultdict(list)
    for r in rows:
        by[r["who"]].append(r)
    for key, rs in by.items():
        p = people[key]
        summary.append({
            **p, "total": len(rs),
            "methods": dict(Counter(r["method"] for r in rs)),
            "evaluation": dict(Counter(r["evaluation"] or "not rule-based" for r in rs)),
            "prefixes": [f"{k} ({n})" for k, n in Counter(r["prefix"] for r in rs if r["prefix"]).most_common(4)],
            "published": sum(1 for r in rs if r["state"] == "published"),
            "first": min(r["created"] for r in rs), "last": max(r["created"] for r in rs),
        })
    summary.sort(key=lambda s: (-s["total"], s["name"].lower()))
    used = [m for _, m in METHODS if any(r["method"] == m for r in rows)]
    if any(r["method"] == OTHER_METHOD for r in rows):
        used.append(OTHER_METHOD)
    return {"rows": rows, "people": summary, "methods": used, "days": days,
            "start": start.strftime("%Y-%m-%d"), "end": now.strftime("%Y-%m-%d"),
            "consultants_marked": bool(emails or pattern)}


# ---------------------------------------------------------------- reading (GET only)
def fetch_directory() -> dict:
    """{IMS user id: user} from User Management; {} if it cannot be read."""
    users, page = {}, 0
    headers = {k: v for k, v in dd.auth_headers().items() if k != "x-sandbox-name"}
    while page < 100:
        status, text = dd.http_request("GET", f"{USERS_URL}/{dd.ORG_ID}/{page}", headers)
        if status != 200:
            logger.warning(f"User directory page {page}: HTTP {status}; creators will show as ids.")
            break
        body = json.loads(text)
        for u in body.get("users") or []:
            if u.get("id"):
                users[u["id"]] = u
        if body.get("lastPage"):
            break
        page += 1
    return users


def consultant_settings(org_id: str, cli_emails: str, cli_pattern: str) -> tuple[set[str], str]:
    client = output_paths.client_for(org_id)
    conf = (output_paths.clients().get(client) or {}).get(CONFIG_KEY) or {}
    emails = {e.strip().lower() for e in (cli_emails.split(",") if cli_emails else conf.get("consultants") or [])
              if e.strip()}
    return emails, cli_pattern or conf.get("consultant_account_pattern") or ""


# ---------------------------------------------------------------- the page
def write_html(data: dict, title: str, path: Path) -> Path:
    payload = json.dumps(data, ensure_ascii=True).replace("</", "<\\/")
    page = PAGE.replace("__TITLE__", html.escape(title)).replace("__DATA__", payload) \
        .replace("__GENERATED__", datetime.now().strftime("%d %b %Y %H:%M")) \
        .replace("__VERSION__", SCRIPT_VERSION)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(page, encoding="utf-8")
    return path


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Audience creators</title>
<style>
:root{color-scheme:light;--bg:#f6f6f4;--surface:#ffffff;--line:#e4e4e0;--text:#191919;--muted:#666666;--chip:#efefec;
--s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600;--s5:#ee7fac;--s6:#008a17;--s7:#9a9a9a;--accent:#257de0}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])){color-scheme:dark;--bg:#111111;--surface:#191919;--line:#2e2e2e;--text:#efefef;--muted:#9c9c9c;--chip:#262626;
--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05;--s5:#e24d8b;--s6:#0aac23;--s7:#7a7a7a;--accent:#338ced}}
:root[data-theme="dark"]{color-scheme:dark;--bg:#111111;--surface:#191919;--line:#2e2e2e;--text:#efefef;--muted:#9c9c9c;--chip:#262626;
--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05;--s5:#e24d8b;--s6:#0aac23;--s7:#7a7a7a;--accent:#338ced}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:0 0 4px}.sub{color:var(--muted);margin:0 0 20px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin:0 0 16px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:0 0 16px}
.tile{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.tile b{display:block;font-size:26px;font-variant-numeric:tabular-nums}.tile span{color:var(--muted);font-size:13px}
.legend{display:flex;flex-wrap:wrap;gap:6px 16px;margin:8px 0 12px;font-size:13px;color:var(--muted)}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;vertical-align:-1px}
.note{color:var(--muted);font-size:13px;margin:6px 0 0}
svg text{fill:var(--text);font:12px system-ui,-apple-system,"Segoe UI",sans-serif}svg .muted{fill:var(--muted)}
svg .grid{stroke:var(--line)}svg .seg{cursor:pointer}svg .rowhit{fill:transparent;cursor:pointer}
svg .rowhit:hover{fill:var(--chip)}svg .sel{fill:var(--chip)}
#tip{position:fixed;pointer-events:none;background:var(--surface);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:6px 9px;font-size:12.5px;box-shadow:0 4px 14px rgba(0,0,0,.15);display:none;z-index:9;max-width:320px}
.badge{display:inline-block;font-size:11px;padding:1px 7px;border-radius:9px;background:var(--chip);color:var(--muted);margin-left:6px;white-space:nowrap}
.badge.c{background:var(--accent);color:#fff}
.filters{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:0 0 10px}
input[type=search],select{background:var(--surface);color:var(--text);border:1px solid var(--line);border-radius:7px;padding:6px 9px;font:inherit}
input[type=search]{min-width:240px;flex:1}button{background:var(--chip);color:var(--text);border:1px solid var(--line);border-radius:7px;padding:6px 10px;font:inherit;cursor:pointer}
.tbl{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:600;position:sticky;top:0;background:var(--surface)}
td.n{text-align:right;font-variant-numeric:tabular-nums}.desc{color:var(--muted);max-width:420px}
.dot{display:inline-block;width:9px;height:9px;border-radius:3px;margin-right:6px}
tr.person{cursor:pointer}tr.person:hover td{background:var(--chip)}
footer{color:var(--muted);font-size:12.5px;margin-top:24px}
</style></head><body><main>
<h1>Who is creating audiences</h1>
<p class="sub">__TITLE__ · last <span id="days"></span> days (<span id="range"></span>)</p>
<div class="tiles" id="tiles"></div>
<section class="card"><h2>Audiences created, by person and method</h2>
<p class="note">Click a person to see their audiences below.</p>
<div class="legend" id="legend1"></div><div id="people"></div></section>
<section class="card"><h2>Audiences created per day</h2><div class="legend" id="legend2"></div><div id="days-chart"></div></section>
<section class="card"><h2>People</h2><div class="tbl"><table id="ptable"></table></div></section>
<section class="card"><h2 id="atitle">Every audience created</h2>
<div class="filters"><input type="search" id="q" placeholder="Search names and descriptions">
<select id="fm"><option value="">All methods</option></select><button id="clear">Show everyone</button></div>
<div class="tbl"><table id="atable"></table></div></section>
<footer>Read from the AEP audiences API and the Adobe user directory. Audiences made and deleted inside the period are not counted (the API lists only audiences that exist).
<span id="cnote"></span> Built __GENERATED__ by audience_creators_report v__VERSION__.</footer>
</main><div id="tip"></div>
<script>
const D=__DATA__;
const SLOT={"Rules (Segment Builder)":1,"Data Distiller (SQL)":2,"Upload / external":3,"Audience Composition":4,"Customer Journey Analytics":5,"Look-alike":6,"Other":7};
const col=m=>`var(--s${SLOT[m]||7})`;
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const P=Object.fromEntries(D.people.map(p=>[p.key,p]));
const tip=document.getElementById("tip");
function showTip(e,h){tip.innerHTML=h;tip.style.display="block";const x=Math.min(e.clientX+14,innerWidth-tip.offsetWidth-8);tip.style.left=x+"px";tip.style.top=(e.clientY+14)+"px"}
function hideTip(){tip.style.display="none"}
document.getElementById("days").textContent=D.days;
document.getElementById("range").textContent=D.start+" to "+D.end;
const total=D.rows.length,cons=D.people.filter(p=>p.consultant),consN=cons.reduce((a,p)=>a+p.total,0);
const persons=D.people.filter(p=>p.kind==="person");
const busiest=D.people[0];
const tiles=[[total,"audiences created"],[persons.length,"people creating them"],
 D.consultants_marked?[consN+(total?` (${Math.round(100*consN/total)}%)`:""),`by ${cons.length} consultant${cons.length==1?"":"s"}`]:["–","consultants not marked yet"],
 busiest?[busiest.total,"by the busiest: "+busiest.name]:["–",""]];
document.getElementById("tiles").innerHTML=tiles.map(t=>`<div class="tile"><b>${esc(t[0])}</b><span>${esc(t[1])}</span></div>`).join("");
const legend=D.methods.map(m=>`<span><i style="background:${col(m)}"></i>${esc(m)}</span>`).join("");
document.getElementById("legend1").innerHTML=legend;document.getElementById("legend2").innerHTML=legend;
document.getElementById("cnote").textContent=D.consultants_marked?"Consultants are marked from the list in config.json.":"Consultants are not marked: add them to config.json (audience_creators) to see them.";
let selected=null;
// --- people: horizontal stacked bars
function drawPeople(){
 const W=760,L=230,R=46,RH=26,H=D.people.length*RH+24,max=Math.max(1,...D.people.map(p=>p.total)),sx=(W-L-R)/max;
 let s=`<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="Audiences created per person, by method">`;
 const step=max>40?10:max>16?5:max>8?2:1;
 for(let v=0;v<=max;v+=step){const x=L+v*sx;s+=`<line class="grid" x1="${x}" x2="${x}" y1="0" y2="${H-20}"/><text class="muted" x="${x}" y="${H-6}" text-anchor="middle">${v}</text>`}
 D.people.forEach((p,i)=>{const y=i*RH;
  s+=`<rect class="rowhit${selected===p.key?" sel":""}" data-k="${esc(p.key)}" x="0" y="${y}" width="${W}" height="${RH}"/>`;
  const nm=p.name.length>26?p.name.slice(0,25)+"…":p.name;
  s+=`<text x="${p.consultant?L-86:L-8}" y="${y+17}" text-anchor="end" pointer-events="none">${esc(nm)}</text>`;
  if(p.consultant)s+=`<rect x="${L-80}" y="${y+5}" width="72" height="16" rx="8" fill="var(--accent)" pointer-events="none"/><text x="${L-44}" y="${y+17}" text-anchor="middle" style="fill:#fff;font-size:11px" pointer-events="none">consultant</text>`;
  let x=L;D.methods.forEach(m=>{const n=p.methods[m]||0;if(!n)return;const w=n*sx;
   s+=`<rect class="seg" data-k="${esc(p.key)}" data-m="${esc(m)}" x="${x}" y="${y+5}" width="${Math.max(1,w-2)}" height="16" rx="3" fill="${col(m)}"/>`;x+=w});
  s+=`<text class="muted" x="${x+6}" y="${y+17}" pointer-events="none">${p.total}</text>`});
 s+="</svg>";const el=document.getElementById("people");el.innerHTML=s;
 el.querySelectorAll(".seg").forEach(r=>{r.onmousemove=e=>{const p=P[r.dataset.k];showTip(e,`<b>${esc(p.name)}</b><br>${esc(r.dataset.m)}: ${p.methods[r.dataset.m]} of ${p.total}`)};r.onmouseleave=hideTip});
 el.querySelectorAll("[data-k]").forEach(r=>r.onclick=()=>pick(r.dataset.k));
}
// --- per day: stacked columns
function drawDays(){
 const days=[];for(let d=new Date(D.start+"T00:00:00Z");d<=new Date(D.end+"T00:00:00Z");d.setUTCDate(d.getUTCDate()+1))days.push(d.toISOString().slice(0,10));
 const rows=selected?D.rows.filter(r=>r.who===selected):D.rows;
 const c={};days.forEach(d=>c[d]={});rows.forEach(r=>{if(c[r.created])c[r.created][r.method]=(c[r.created][r.method]||0)+1});
 const W=760,H=220,L=34,B=26,T=8,cw=(W-L-6)/days.length,tot=d=>Object.values(c[d]).reduce((a,b)=>a+b,0),max=Math.max(1,...days.map(tot)),sy=(H-B-T)/max;
 let s=`<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="Audiences created per day, by method">`;
 const step=max>40?10:max>16?5:max>8?2:1;
 for(let v=0;v<=max;v+=step){const y=H-B-v*sy;s+=`<line class="grid" x1="${L}" x2="${W}" y1="${y}" y2="${y}"/><text class="muted" x="${L-6}" y="${y+4}" text-anchor="end">${v}</text>`}
 days.forEach((d,i)=>{const x=L+i*cw+1;let y=H-B;
  D.methods.forEach(m=>{const n=c[d][m]||0;if(!n)return;const h=n*sy;s+=`<rect x="${x}" y="${y-h+1}" width="${Math.max(1,cw-3)}" height="${Math.max(1,h-2)}" rx="2" fill="${col(m)}"/>`;y-=h});
  s+=`<rect class="rowhit" data-d="${d}" x="${x-1}" y="${T}" width="${cw}" height="${H-B-T}"/>`;
  const dt=new Date(d+"T00:00:00Z");if(dt.getUTCDay()===1)s+=`<text class="muted" x="${x+cw/2}" y="${H-8}" text-anchor="middle">${dt.getUTCDate()} ${dt.toLocaleString("en-GB",{month:"short",timeZone:"UTC"})}</text>`});
 s+="</svg>";const el=document.getElementById("days-chart");el.innerHTML=s;
 el.querySelectorAll("[data-d]").forEach(r=>{r.onmousemove=e=>{const d=r.dataset.d,t=tot(d);
  showTip(e,`<b>${new Date(d+"T00:00:00Z").toLocaleDateString("en-GB",{weekday:"short",day:"numeric",month:"short",timeZone:"UTC"})}</b>: ${t} audience${t==1?"":"s"}`+D.methods.filter(m=>c[d][m]).map(m=>`<br><span class="dot" style="background:${col(m)}"></span>${esc(m)}: ${c[d][m]}`).join(""))};r.onmouseleave=hideTip});
}
// --- people table
function drawPeopleTable(){
 let s=`<thead><tr><th>Person</th><th>Email</th><th>Account id</th><th class="n">Created</th><th>Methods</th><th>Evaluated</th><th>Naming prefixes</th><th class="n">Still published</th><th>Last one</th></tr></thead><tbody>`;
 D.people.forEach(p=>{s+=`<tr class="person" data-k="${esc(p.key)}"><td>${esc(p.name)}${p.consultant?'<span class="badge c">consultant</span>':p.kind!=="person"?`<span class="badge">${p.kind==="api"?"API":"automatic"}</span>`:""}</td><td>${esc(p.email)}</td><td>${esc(p.account)}</td><td class="n">${p.total}</td>
 <td>${D.methods.filter(m=>p.methods[m]).map(m=>`<span class="dot" style="background:${col(m)}"></span>${esc(m)} ${p.methods[m]}`).join("<br>")}</td>
 <td>${Object.entries(p.evaluation).map(([k,v])=>esc(k)+" "+v).join(", ")}</td><td>${esc(p.prefixes.join(", "))}</td><td class="n">${p.published}</td><td>${esc(p.last)}</td></tr>`});
 const t=document.getElementById("ptable");t.innerHTML=s+"</tbody>";t.querySelectorAll("tr.person").forEach(r=>r.onclick=()=>pick(r.dataset.k));
}
// --- audiences table
const fm=document.getElementById("fm");D.methods.forEach(m=>fm.insertAdjacentHTML("beforeend",`<option>${esc(m)}</option>`));
function drawAudiences(){
 const q=document.getElementById("q").value.toLowerCase(),m=fm.value;
 const rows=D.rows.filter(r=>(!selected||r.who===selected)&&(!m||r.method===m)&&(!q||(r.name+" "+r.description).toLowerCase().includes(q)));
 document.getElementById("atitle").textContent=(selected?"Audiences created by "+P[selected].name:"Every audience created")+` (${rows.length})`;
 let s=`<thead><tr><th>Created</th><th>Audience</th><th>Who</th><th>Method</th><th>Evaluated</th><th>State</th><th class="n">Profiles</th></tr></thead><tbody>`;
 rows.forEach(r=>{const p=P[r.who];s+=`<tr><td>${esc(r.created)}</td><td><b>${esc(r.name)}</b>${r.description?`<div class="desc">${esc(r.description.length>220?r.description.slice(0,219)+"…":r.description)}</div>`:""}</td>
 <td>${esc(p.name)}${p.consultant?'<span class="badge c">consultant</span>':""}</td><td><span class="dot" style="background:${col(r.method)}"></span>${esc(r.method)}</td><td>${esc(r.evaluation)}</td><td>${esc(r.state)}</td><td class="n">${r.profiles==null?"":Number(r.profiles).toLocaleString("en-GB")}</td></tr>`});
 document.getElementById("atable").innerHTML=s+"</tbody>";
}
function pick(k){selected=selected===k?null:k;drawPeople();drawDays();drawAudiences();document.getElementById("atitle").scrollIntoView({behavior:"smooth",block:"start"})}
document.getElementById("q").oninput=drawAudiences;fm.onchange=drawAudiences;
document.getElementById("clear").onclick=()=>{selected=null;document.getElementById("q").value="";fm.value="";drawPeople();drawDays();drawAudiences()};
drawPeople();drawDays();drawPeopleTable();drawAudiences();
</script></body></html>"""


# ---------------------------------------------------------------- run
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Who is creating audiences, how, and what (read-only).")
    ap.add_argument("credential", help="credential service name (keyring)")
    ap.add_argument("--sandbox", default="prod")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--consultants", default="", help="comma-separated emails to mark as consultants")
    ap.add_argument("--consultant-pattern", default="", help="regex on the account id marking consultants")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    dd.logger.setLevel(logging.WARNING)

    dd.apply_config(credential_loader.load_creds(args.credential), args.credential)
    logger.info(f"{SCRIPT_NAME} v{SCRIPT_VERSION}: reading audiences in '{args.sandbox}' (read-only)...")
    audiences = dd.fetch_audiences_in_sandbox(args.sandbox)
    logger.info(f"  {len(audiences)} audiences; reading the user directory...")
    directory = fetch_directory()
    emails, pattern = consultant_settings(dd.ORG_ID, args.consultants, args.consultant_pattern)
    data = shape(audiences, directory, args.days, datetime.now(timezone.utc), emails, pattern)

    title = output_paths.sandbox_title(dd.ORG_ID, args.sandbox)
    path = OUTPUT_DIR / f"Audience creators - {output_paths._safe(title)} - {data['end']}.html"
    write_html(data, title, path)
    cons = [p for p in data["people"] if p["consultant"]]
    logger.info(f"  {len(data['rows'])} audiences created in the last {args.days} days by "
                f"{len(data['people'])} creators ({len(cons)} marked consultant).")
    logger.info(f"  Page: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
