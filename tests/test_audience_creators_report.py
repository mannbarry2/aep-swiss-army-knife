"""Offline tests for audience_creators_report: who, how, the window, consultants, the page."""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from data_dictionary_explorer_and_audience_tools import audience_creators_report as r  # noqa: E402

NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)


def ms(y, m, d):
    return int(datetime(y, m, d, 9, tzinfo=timezone.utc).timestamp() * 1000)


DIRECTORY = {
    "u1@AdobeOrg": {"firstname": "Ada", "lastname": "Lovelace", "email": "ada@example.com", "username": "XX1"},
    "u2@AdobeOrg": {"firstname": "Bo", "lastname": "Consult", "email": "bo@example.com", "username": "EXT991"},
}


def aud(name, who, created, origin="REAL_TIME_CUSTOMER_PROFILE", ev="batch", state="published"):
    return {"id": name, "name": name, "createdBy": who, "creationTime": created, "originName": origin,
            "lifecycleState": state, "evaluationInfo": {ev: {"enabled": True}},
            "metrics": {"data": {"totalProfiles": 10}}}


AUDS = [
    aud("ts_one", "u1@AdobeOrg", ms(2026, 12, 1)),
    aud("ts_two", "u1@AdobeOrg", ms(2026, 11, 20), origin="DATA_DISTILLER", ev="none"),
    aud("JA_stream", "u2@AdobeOrg", ms(2026, 11, 30), ev="continuous"),
    aud("old_one", "u1@AdobeOrg", ms(2026, 10, 1)),                      # outside 30 days
    aud("halo", "rtcdp_audiences_halo@AdobeID", ms(2026, 12, 2), origin="CUSTOM_UPLOAD"),
    aud("api_made", "abc123@techacct.adobe.com", ms(2026, 12, 3), origin="NEW_THING"),
]


class Shape(unittest.TestCase):
    def setUp(self):
        self.d = r.shape(AUDS, DIRECTORY, 30, NOW, pattern=r"^EXT")
        self.p = {p["name"]: p for p in self.d["people"]}

    def test_window(self):
        self.assertEqual(len(self.d["rows"]), 5)
        self.assertNotIn("old_one", [x["name"] for x in self.d["rows"]])

    def test_people(self):
        ada = self.p["Ada Lovelace"]
        self.assertEqual((ada["total"], ada["email"], ada["consultant"]), (2, "ada@example.com", False))
        self.assertEqual(ada["methods"], {"Rules (Segment Builder)": 1, "Data Distiller (SQL)": 1})
        self.assertEqual(ada["prefixes"], ["TS (2)"])
        self.assertTrue(self.p["Bo Consult"]["consultant"])
        self.assertEqual(self.d["people"][0]["name"], "Ada Lovelace")      # busiest first

    def test_non_people(self):
        kinds = {p["kind"] for p in self.d["people"]}
        self.assertEqual(kinds, {"person", "adobe", "api"})
        self.assertIn(r.OTHER_METHOD, self.d["methods"])
        self.assertEqual(self.d["methods"][0], "Rules (Segment Builder)")  # fixed order

    def test_evaluation(self):
        ev = {x["name"]: x["evaluation"] for x in self.d["rows"]}
        self.assertEqual((ev["ts_one"], ev["JA_stream"], ev["ts_two"]), ("Batch", "Streaming", ""))

    def test_consultants_by_email(self):
        d = r.shape(AUDS, DIRECTORY, 30, NOW, emails={"ADA@example.com"})
        self.assertTrue(next(p for p in d["people"] if p["name"] == "Ada Lovelace")["consultant"])
        self.assertTrue(d["consultants_marked"])
        self.assertFalse(r.shape(AUDS, DIRECTORY, 30, NOW)["consultants_marked"])

    def test_page_is_written_and_safe(self):
        bad = [aud("</script><b>x", "u1@AdobeOrg", ms(2026, 12, 1))]
        with tempfile.TemporaryDirectory() as tmp:
            p = r.write_html(r.shape(bad, DIRECTORY, 30, NOW), "Acme <Prod>", Path(tmp) / "x.html")
            text = p.read_text(encoding="utf-8")
        self.assertNotIn("</script><b>", text)
        self.assertIn("Acme &lt;Prod&gt;", text)
        self.assertNotIn("__DATA__", text)


if __name__ == "__main__":
    unittest.main()
