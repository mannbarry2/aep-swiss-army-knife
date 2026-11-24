"""DD v3.4.31: the Schema Registry, asked for 300 schemas a page, can return 301
and a next link with limit=301, which it then refuses (XDM-1030). The next link
is capped at 300. Run: python tests/test_registry_paging.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import data_dictionary_v3 as dd  # noqa: E402

results = []


def check(name, ok, got=""):
    results.append(bool(ok))
    print(("PASS" if ok else "FAIL"), name, "" if ok else got)


base = "/data/foundation/schemaregistry/tenant/schemas/"
u = dd._next_url({"_links": {"next": {"href": f"{base}?limit=301&start=17&orderby=-updated"}}})
check("limit=301 in the next link is capped at 300", "limit=300&start=17" in u and u.startswith("https://"), u)
u = dd._next_url({"_links": {"next": f"{base}?start=17&limit=50"}})
check("a smaller limit is left alone (bare-string link)", u.endswith("start=17&limit=50"), u)
check("no next link: None", dd._next_url({"_links": {}}) is None and dd._next_url([]) is None)

pages = iter([{"results": [{"$id": f"s{i}"} for i in range(301)],
               "_links": {"next": {"href": f"{base}?limit=301&start=300"}}},
              {"results": [{"$id": "s300"}, {"$id": "s301"}], "_links": {}}])
asked = []
dd.http = lambda url, headers=None, **k: (asked.append(url) or __import__("json").dumps(next(pages)), {})
got = dd.get_all_schemas("t", {"client_id": "x", "org_id": "o"}, "sb")
check("paging: second page asked with limit=300, the repeated schema listed once",
      "limit=300" in asked[1] and len(got) == 302 and len({g["$id"] for g in got}) == 302, (asked, len(got)))

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
