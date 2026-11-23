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
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
