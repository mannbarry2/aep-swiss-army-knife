"""Adobe Analytics logins are counted per person over 30 and 90 days, and people
with access but no login still appear. Run: python tests/test_analytics_logins.py"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from platform_access_and_audit import analytics_logins_last_30_and_90_days as al

results = []


def check(name, ok, got=""):
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} {name} {'' if ok else got}")


now = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)
iso = lambda d: (now - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%S.000+00:00")
events = ([{"login": "Ann@acme.example", "dateCreated": iso(d)} for d in (1, 2, 40)]
          + [{"login": "bob@acme.example", "dateCreated": iso(60)}]
          + [{"login": "", "dateCreated": iso(1)}, {"login": "x@acme.example", "dateCreated": None}])
roster = [{"login": "ann@acme.example", "email": "ann@acme.example", "firstName": "Ann", "lastName": "Example"},
          {"login": "bob@acme.example", "email": "bob@acme.example"},
          {"login": "cat@acme.example", "email": "cat@acme.example", "disabled": True}]
rows = {r[1]: r for r in al.build_rows(events, roster, now)}
check("logins are matched whatever the case", rows["ann@acme.example"][3:5] == [2, 3], rows["ann@acme.example"])
check("last login and days since", rows["ann@acme.example"][6] == 1, rows["ann@acme.example"][5:7])
check("the name comes from the roster", rows["ann@acme.example"][0] == "Ann Example")
check("in 90 days but not 30", rows["bob@acme.example"][3:5] == [0, 1] and rows["bob@acme.example"][8] == "Not in 30 days", rows["bob@acme.example"])
check("access and no login still listed", rows["cat@acme.example"][4] == 0 and rows["cat@acme.example"][8] == "No login in 90 days", rows["cat@acme.example"])
check("disabled flag carried", rows["cat@acme.example"][7] == "Yes")
check("blank logins and missing dates ignored", "" not in rows and rows.get("x@acme.example", [None] * 5)[4] in (None,))
check("busiest first", list(rows)[0] == "ann@acme.example", list(rows))
check("no roster: only the people who logged in", len(al.build_rows(events, None, now)) == 2)

# Cull list (v0.2.0): who to remove, and why
groups = [{"groupName": "AA - Analysts", "productName": "Adobe Analytics"},
          {"groupName": "CJA users", "productName": "Customer Journey Analytics"},
          {"groupName": "AEP users", "productName": "Adobe Experience Platform"}]
check("Analytics profiles exclude CJA", al.analytics_profiles(groups) == {"AA - Analysts"})
ims = [{"email": "ann@acme.example", "status": "active", "groups": ["AA - Analysts"]},
       {"email": "bob@acme.example", "status": "active", "groups": ["AA - Analysts", "AEP users"]},
       {"email": "dan@acme.example", "status": "active", "groups": ["AEP users"]},
       {"email": "eve@acme.example", "status": "active", "groups": ["AA - Analysts"]}]
aa = roster + [{"login": "dan@acme.example", "email": "dan@acme.example"},
               {"login": "fred@acme.example", "email": "fred@acme.example"},
               {"login": "x@techacct.adobe.com", "email": "x@techacct.adobe.com"}]
cull = {r[4]: r for r in al.cull_rows(events, aa, ims, groups, now)}
check("logged in: keep", cull["ann@acme.example"][0] == "No", cull["ann@acme.example"][:2])
check("disabled in Analytics: cull", cull["cat@acme.example"][1].startswith("Disabled in Analytics"), cull["cat@acme.example"][:2])
check("rights removed: cull", cull["dan@acme.example"][1].startswith("Analytics rights removed"), cull["dan@acme.example"][:2])
check("no Admin Console account: cull", cull["fred@acme.example"][1].startswith("No Adobe account"), cull["fred@acme.example"][:2])
check("profile but never set up in Analytics: cull", "never been set up" in cull["eve@acme.example"][1], cull["eve@acme.example"][:2])
check("API account: check", cull["x@techacct.adobe.com"][0] == "Check")
check("other products listed by product", cull["bob@acme.example"][11] == "Adobe Experience Platform", cull["bob@acme.example"][10:])
check("only Analytics is removed; the Adobe account is kept",
      cull["eve@acme.example"][2].startswith("Remove from the Analytics product profile only: AA - Analysts")
      and "leave their Adobe account alone" in cull["eve@acme.example"][2], cull["eve@acme.example"][2])
check("other products named in what to do", "they also have Adobe Experience Platform" in cull["dan@acme.example"][2], cull["dan@acme.example"][2])
check("no rights left: delete the Analytics user only", cull["fred@acme.example"][2].startswith("Delete their Analytics user"), cull["fred@acme.example"][2])
check("never 'remove from the Admin Console'", not any("Admin Console" in r[2] for r in cull.values()))
check("cull Yes rows first", list(cull.values())[0][0] == "Yes")

# Shared / non-person logins are not allowed, even when used (v0.3.1)
for e, n, want in [("05_01_engineers@acme.example", "ACME ESS", True), ("acme_seo@agency.example", "Agency SEO", True),
                   ("test.kev@acme.example", "Kev Test", True), ("jo.bloggs@acme.example", "Web Analytics Team", True),
                   ("help@omniture.com", "Adobe Support", True), ("x+acme@adobetest.com", "X Acme", True),
                   ("james.brown44@acme.example", "james brown44", False), ("jo.m.bloggs@acme.example", "Jo Bloggs", False)]:
    check(f"shared login? {e}", al.is_shared_login(e, n) is want)
aa2 = [{"login": "team_login@acme.example", "email": "team_login@acme.example", "fullName": "Acme Team"}]
ev2 = [{"login": "team_login@acme.example", "dateCreated": iso(3)}]
r2 = al.cull_rows(ev2, aa2, [], groups, now)[0]
check("a shared login in use is still culled", r2[0] == "Yes" and r2[1].startswith("Shared or non-person login") and "used 1 time" in r2[1], r2[:3])
check("…with own logins first", r2[2].startswith("Shared login in use"), r2[2])
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
