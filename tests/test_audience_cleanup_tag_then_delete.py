"""audience_cleanup_tag_then_delete: the safety verdicts and the unpublish
order, offline. Nothing here talks to Adobe.
Run: python tests/test_audience_cleanup_tag_then_delete.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from data_dictionary_explorer_and_audience_tools import audience_cleanup_tag_then_delete as t  # noqa: E402

results = []


def check(name, ok, got=""):
    results.append(bool(ok))
    print(("PASS" if ok else "FAIL"), name, "" if ok else got)


def uid(i):
    return f"00000000-0000-0000-0000-{i:012d}"


def aud(i, name, state="published", builds_on=()):
    return {"id": uid(i), "name": name, "lifecycleState": state, "tags": [],
            "expression": {"value": " and ".join(f'inSegment("{uid(b)}")' for b in builds_on)}}


A = [aud(1, "SAFE_ONE"), aud(2, "LIVE_READ"), aud(3, "COND_LIVE"), aud(4, "DRAFT_READ"),
     aud(5, "STOPPED_ONLY"), aud(6, "PARENT"), aud(7, "CHILD", builds_on=[6]),
     aud(8, "PARENT_OF_UNLISTED"), aud(9, "UNLISTED_CHILD", builds_on=[8]),
     aud(10, "DUP"), aud(11, "DUP"), aud(12, "DESTINED"), aud(13, "TRAIL "),
     # BASE <- MID (unlisted) <- TOP (unlisted, in a live journey): BASE feeds live through two layers
     aud(14, "BASE"), aud(15, "MID", builds_on=[14]), aud(16, "TOP", builds_on=[15]),
     # OLD_BASE <- OLD_KID: the kid is inactive, so it neither blocks nor feeds anything
     aud(17, "OLD_BASE"), aud(18, "OLD_KID", state="inactive", builds_on=[17]),
     # LIST_BASE <- LIST_KID (on the list, but in a live journey): the base is blocked by its kid
     aud(19, "LIST_BASE"), aud(20, "LIST_KID", builds_on=[19])]


def j(jid, status, live, auds=(), ids=(), strings=()):
    return {"id": jid, "name": f"J_{jid}", "version": "1.0", "status": status, "live": live,
            "audiences": [{"id": a, "name": "", "via": "Read Audience"} for a in auds],
            "ids": set(ids), "strings": set(strings)}


J = [j("j1", "Deployed", True, auds=[uid(2)]),
     j("j2", "Deployed", True, strings=["COND_LIVE"]),            # inAudience("COND_LIVE") in a condition
     j("j3", "Draft", False, auds=[uid(4)]),
     j("j4", "Stopped", False, auds=[uid(5)]),
     j("j5", "Deployed", True, auds=[uid(16)]),
     j("j6", "Closed", True, auds=[uid(20)])]
dests = [{"name": "f1", "destination": "Ads", "live": True, "id": "f1", "audiences": [uid(12)]}]
use = t.lineage.usage_by_audience(J, dests)
names = ["SAFE_ONE", "LIVE_READ", "COND_LIVE", "DRAFT_READ", "STOPPED_ONLY", "PARENT", "CHILD",
         "PARENT_OF_UNLISTED", "DUP", "DESTINED", "TRAIL", "GONE", "BASE", "OLD_BASE", "LIST_BASE", "LIST_KID"]
items = [{"row": n + 2, "name": nm, "listed_sandbox": "Prod", "flag": "y"} for n, nm in enumerate(names)]
deps = t.dependents_map(A)
t.assess(items, A, use, J, deps, None, False)
it_of = {it["name"]: it for it in items}
v = {nm: (it["verdict"], t.risk(it)[0]) for nm, it in it_of.items()}

check("unused published audience is clear", v["SAFE_ONE"] == ("CLEAR", "CLEAR"), v["SAFE_ONE"])
check("read by a live journey: blocked", v["LIVE_READ"] == ("BLOCKED", "RISK - used by a LIVE journey"), v["LIVE_READ"])
check("named only in a live journey's condition: blocked",
      v["COND_LIVE"] == ("BLOCKED", "RISK - used by a LIVE journey")
      and "condition" in t.risk(it_of["COND_LIVE"])[2], v["COND_LIVE"])
check("a draft journey no longer blocks", v["DRAFT_READ"][0] == "CLEAR", v["DRAFT_READ"])
check("a stopped journey does not block", v["STOPPED_ONLY"][0] == "CLEAR", v["STOPPED_ONLY"])
check("parent of a listed, clear child is clear after it",
      v["PARENT"] == ("CLEAR", "CLEAR - after the audiences built on it"), v["PARENT"])
check("the child itself is clear", v["CHILD"][0] == "CLEAR", v["CHILD"])
check("parent of an active unlisted audience is a risk",
      v["PARENT_OF_UNLISTED"] == ("BLOCKED", "RISK - other audiences are built on it"), v["PARENT_OF_UNLISTED"])
check("two audiences with one name: ambiguous, never touched", v["DUP"][0] == "AMBIGUOUS", v["DUP"])
check("live destination blocks", v["DESTINED"] == ("BLOCKED", "RISK - sent to a live destination"), v["DESTINED"])
check("trailing space in AEP's name still matches",
      v["TRAIL"][0] == "CLEAR" and "spaces" in it_of["TRAIL"]["note"], v["TRAIL"])
check("missing audience: not found", v["GONE"][0] == "NOT FOUND", v["GONE"])
check("feeds a live journey two audiences up: blocked, chain written out",
      v["BASE"] == ("BLOCKED", "RISK - feeds a LIVE journey through another audience")
      and it_of["BASE"]["chain"] == ["BASE", "MID", "TOP", "J_j5 v1.0 (Deployed)"], it_of["BASE"].get("chain"))
check("an inactive audience built on it neither blocks nor feeds", v["OLD_BASE"][0] == "CLEAR", v["OLD_BASE"])
check("a Closed journey counts as live", v["LIST_KID"] == ("BLOCKED", "RISK - used by a LIVE journey"), v["LIST_KID"])
check("a listed base whose listed kid feeds a live journey is blocked",
      v["LIST_BASE"][0] == "BLOCKED" and "LIVE" in t.risk(it_of["LIST_BASE"])[0], v["LIST_BASE"])

# Unpublish order: the audience built on another goes first.
order = []
t.unpublish_one = lambda api, it, tag, rec: order.append(it["name"]) or "UNPUBLISHED"
todo = [it_of["PARENT"], it_of["CHILD"], it_of["SAFE_ONE"]]
out = t.unpublish_in_order(None, todo, "tag", Path("unused"), 0)
check("children are unpublished before the audience they build on",
      order.index("CHILD") < order.index("PARENT") and len(order) == 3, order)
order.clear()
t.unpublish_one = lambda api, it, tag, rec: order.append(it["name"]) or ("FAILED: x" if it["name"] == "CHILD" else "UNPUBLISHED")
out = t.unpublish_in_order(None, todo, "tag", Path("unused"), 0)
check("if the child fails, its parent is left alone",
      "PARENT" not in order and out[uid(6)].startswith("SKIPPED"), (order, out))

t.assess(items, A, use, J, deps, None, True)
check("--block-published blocks an otherwise clear audience", it_of["SAFE_ONE"]["verdict"] == "BLOCKED")

# --unblock: delete listed bottoms, unpublish the audience above, never touch a
# family that reaches an audience outside the listed set.
store = {}


def mk(i, name, state, builds_on=()):
    store[uid(i)] = {"id": uid(i), "name": name, "lifecycleState": state, "tags": ["tag"],
                     "expression": {"value": " and ".join(f'inSegment("{uid(b)}")' for b in builds_on)}}


mk(101, "P", "published"); mk(102, "C1", "inactive", [101]); mk(103, "C2", "inactive", [101])
mk(104, "Q", "published"); mk(105, "K_UNLISTED", "inactive", [104])
mk(106, "R", "published"); mk(107, "M", "published", [106]); mk(108, "G", "inactive", [107])
mine = [{"aud": dict(store[uid(i)]), "name": store[uid(i)]["name"]} for i in (101, 102, 103, 104, 106, 107, 108)]
t.read_audiences = lambda api: ([dict(a) for a in store.values()], True)
acts = []


def fake_delete(api, it, tag, backup):
    acts.append(("del", it["name"]))
    store.pop(it["aud"]["id"])
    return "DELETED"


def fake_unpub(api, it, tag, rec):
    acts.append(("unpub", it["name"]))
    store[it["aud"]["id"]]["lifecycleState"] = "inactive"
    return "UNPUBLISHED"


t.delete_one, t.unpublish_one = fake_delete, fake_unpub
res = t.unblock(None, mine, "tag", Path("r"), Path("b"))
dels = [n for k, n in acts if k == "del"]
unps = [n for k, n in acts if k == "unpub"]
check("unblock deletes the listed bottoms and unpublishes the audiences above",
      set(dels) == {"C1", "C2", "G", "M"} and set(unps) == {"P", "M", "R"}, acts)
check("unblock: a child is deleted before the audience above is unpublished",
      acts.index(("del", "G")) < acts.index(("unpub", "M")) < acts.index(("del", "M")) < acts.index(("unpub", "R")), acts)
check("unblock never touches a family with an unlisted audience",
      "'Q'" not in str(acts) and "K_UNLISTED" not in str(acts) and res[uid(104)].startswith("LEFT"), (acts, res.get(uid(104))))
check("unblock leaves top parents unpublished, not deleted", "P" not in dels and "R" not in dels, dels)

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
