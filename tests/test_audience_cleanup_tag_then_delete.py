"""audience_cleanup_tag_then_delete: the safety verdicts, offline. Nothing here
talks to Adobe. Run: python tests/test_audience_cleanup_tag_then_delete.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from data_dictionary_explorer_and_audience_tools import audience_cleanup_tag_then_delete as t  # noqa: E402

results = []


def check(name, ok, got=""):
    results.append(bool(ok))
    print(("PASS" if ok else "FAIL"), name, "" if ok else got)


def aud(i, name, state="published", **kw):
    return {"id": f"00000000-0000-0000-0000-00000000000{i}", "name": name, "lifecycleState": state,
            "tags": [], "expression": {}, **kw}


A = [aud(1, "SAFE_ONE"), aud(2, "LIVE_READ"), aud(3, "COND_LIVE"), aud(4, "DRAFT_READ"),
     aud(5, "STOPPED_ONLY"), aud(6, "PARENT"), aud(7, "CHILD"), aud(8, "PARENT_OF_UNLISTED"),
     aud(9, "UNLISTED_CHILD"), aud(10, "DUP"), aud(11, "DUP"), aud(12, "DESTINED"), aud(13, "TRAIL ")]
A[6]["expression"] = {"value": f'inSegment("{A[5]["id"]}")'}
A[8]["expression"] = {"value": f'inSegment("{A[7]["id"]}")'}


def j(jid, status, live, auds=(), ids=(), strings=()):
    return {"id": jid, "name": f"J_{jid}", "version": "1.0", "status": status, "live": live,
            "audiences": [{"id": a, "name": "", "via": "Read Audience"} for a in auds],
            "ids": set(ids), "strings": set(strings)}


J = [j("j1", "Deployed", True, auds=[A[1]["id"]]),
     j("j2", "Deployed", True, strings=["COND_LIVE"]),            # inAudience("COND_LIVE") in a condition
     j("j3", "Draft", False, auds=[A[3]["id"]]),
     j("j4", "Stopped", False, auds=[A[4]["id"]])]
dests = [{"name": "f1", "destination": "Ads", "live": True, "id": "f1", "audiences": [A[11]["id"]]}]
use = t.lineage.usage_by_audience(J, dests)
names = ["SAFE_ONE", "LIVE_READ", "COND_LIVE", "DRAFT_READ", "STOPPED_ONLY", "PARENT", "CHILD",
         "PARENT_OF_UNLISTED", "DUP", "DESTINED", "TRAIL", "GONE"]
items = [{"row": n + 2, "name": nm, "listed_sandbox": "Prod", "flag": "y"} for n, nm in enumerate(names)]
t.assess(items, A, use, J, t.dependents_map(A), None, False)
v = {it["name"]: (it["verdict"], t.risk(it)[0]) for it in items}

check("unused published audience is safe", v["SAFE_ONE"] == ("OK TO DELETE", "SAFE"), v["SAFE_ONE"])
check("read by a live journey: blocked, RED", v["LIVE_READ"] == ("BLOCKED", "RISK - feeds a LIVE journey"), v["LIVE_READ"])
check("named only in a live journey's condition: blocked as LIVE",
      v["COND_LIVE"] == ("BLOCKED", "RISK - named in a LIVE journey"), v["COND_LIVE"])
check("draft journey blocks", v["DRAFT_READ"][0] == "BLOCKED" and "draft" in v["DRAFT_READ"][1], v["DRAFT_READ"])
check("stopped journey does not block", v["STOPPED_ONLY"] == ("OK TO DELETE", "SAFE - only in ended journeys"),
      v["STOPPED_ONLY"])
check("parent of a listed child waits", v["PARENT"] == ("BLOCKED", "WAIT - delete the audiences built on it first"),
      v["PARENT"])
check("the child itself is safe", v["CHILD"][0] == "OK TO DELETE", v["CHILD"])
check("parent of an unlisted audience is a risk",
      v["PARENT_OF_UNLISTED"] == ("BLOCKED", "RISK - other audiences are built on it"), v["PARENT_OF_UNLISTED"])
check("two audiences with one name: ambiguous, never touched", v["DUP"][0] == "AMBIGUOUS", v["DUP"])
check("live destination blocks", v["DESTINED"] == ("BLOCKED", "RISK - sent to a live destination"), v["DESTINED"])
check("trailing space in AEP's name still matches",
      v["TRAIL"][0] == "OK TO DELETE" and "spaces" in next(i for i in items if i["name"] == "TRAIL")["note"], v["TRAIL"])
check("missing audience: not found", v["GONE"][0] == "NOT FOUND", v["GONE"])

t.assess(items, A, use, J, t.dependents_map(A), None, True)
check("--block-published blocks an otherwise safe audience",
      next(i for i in items if i["name"] == "SAFE_ONE")["verdict"] == "BLOCKED")

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
