"""Tests for data_distiller_audience_expiry_countdown --orphans: classification,
snapshot table choice and the Query Service SQL. Offline: made-up audiences only."""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from data_dictionary_explorer_and_audience_tools import data_distiller_audience_expiry_countdown as t  # noqa: E402

TODAY = date(2026, 12, 4)


def ms(y, m, d):
    return int(datetime(y, m, d, tzinfo=timezone.utc).timestamp() * 1000)


def aud(aid, name, created, count=0):
    return {"id": aid, "name": name, "creationTime": created, "updateTime": created,
            "datasetId": f"ds-{aid}", "createdBy": "someone@techacct", "originName": "DATA_DISTILLER",
            "namespace": "DDA", "metrics": {"data": {"totalProfiles": count}}}


class Classify(unittest.TestCase):
    def setUp(self):
        self.auds = [
            aud("a1", "old_empty", ms(2026, 9, 1)),                  # orphan
            aud("a2", "old_full", ms(2026, 9, 1), count=500),         # alive by its own count
            aud("a3", "old_snapshot_only", ms(2026, 9, 1)),           # alive by the snapshot
            aud("a4", "young_empty", ms(2026, 11, 20)),               # alive: not 30 days old
            aud("a5", "old_empty_scheduled", ms(2026, 9, 1)),         # review: a schedule writes to it
            aud("a6", "old_empty_scheduled_v2", ms(2026, 9, 1)),      # orphan: only a longer name is scheduled
        ]
        self.live = {"a2": (500, datetime(2026, 11, 30)), "a3": (12, datetime(2026, 11, 6))}
        self.sched = [("s1", "INSERT INTO AUDIENCE old_empty_scheduled SELECT * FROM x"),
                      ("s2", "insert into audience OLD_EMPTY_SCHEDULED_V3 select 1")]

    def by_name(self, live=..., sched=...):
        rows = t.classify_orphans(self.auds, self.live if live is ... else live,
                                  self.sched if sched is ... else sched, TODAY)
        return {r["name"]: r for r in rows}

    def test_statuses(self):
        r = self.by_name()
        self.assertEqual({k: v["status"] for k, v in r.items()}, {
            "old_empty": "ORPHAN", "old_full": "ALIVE", "old_snapshot_only": "ALIVE",
            "young_empty": "ALIVE", "old_empty_scheduled": "REVIEW", "old_empty_scheduled_v2": "ORPHAN"})

    def test_days_left_from_last_qualified(self):
        r = self.by_name()
        self.assertEqual(r["old_snapshot_only"]["daysLeft"], 2)      # 30 - 28 days since 6 Nov
        self.assertEqual(r["old_full"]["daysLeft"], 26)
        self.assertEqual(r["young_empty"]["daysLeft"], 16)            # anchored on creation
        self.assertIsNone(r["old_empty"]["daysLeft"])

    def test_orphan_row_fields(self):
        o = self.by_name()["old_empty"]
        self.assertEqual((o["created"], o["datasetId"], o["daysSinceCreation"]), ("2026-09-01", "ds-a1", 94))

    def test_without_snapshot_own_count_decides(self):
        r = self.by_name(live=None)
        self.assertEqual(r["old_snapshot_only"]["status"], "ORPHAN")
        self.assertEqual(r["old_full"]["status"], "ALIVE")

    def test_without_schedules_nothing_is_review(self):
        self.assertEqual(self.by_name(sched=None)["old_empty_scheduled"]["status"], "ORPHAN")

    def test_schedule_naming_the_id_counts(self):
        r = self.by_name(sched=[("s9", "-- refresh audience a1\nSELECT 1")])
        self.assertEqual(r["old_empty"]["status"], "REVIEW")


class SnapshotTable(unittest.TestCase):
    def ds(self, name, table, tags, schema="https://ns.adobe.com/xdm/context/profile__union"):
        return {"name": name, "schemaRef": {"id": schema},
                "tags": {"adobe/pqs/table": [table], "unifiedProfile": tags}}

    def test_picks_the_merge_policy_snapshot(self):
        sets = {
            "1": self.ds("flexible", "flex", ["enabled:false", "ups_snapshot_type:falcon"]),
            "2": self.ds("Dry run", "dry", ["mergePolicyId:all", "ups_snapshot_type:cardinal:full-attr"]),
            "3": self.ds("Profile-Snapshot-Export-x", "profile_snapshot_export_x",
                         ["mergePolicyId:mp1", "ups_snapshot_type:cardinal:full-attr"]),
            "4": self.ds("Other", "not_union", ["mergePolicyId:mp1", "ups_snapshot_type:x"], schema="other"),
        }
        self.assertEqual(t.pick_snapshot_table(sets, "mp-default"), "profile_snapshot_export_x")

    def test_prefers_the_default_policy(self):
        sets = {"a": self.ds("Profile-Snapshot-Export-a", "snap_a", ["mergePolicyId:mp1", "ups_snapshot_type:c"]),
                "b": self.ds("Profile-Snapshot-Export-b", "snap_b", ["mergePolicyId:mp2", "ups_snapshot_type:c"])}
        self.assertEqual(t.pick_snapshot_table(sets, "mp2"), "snap_b")

    def test_none(self):
        self.assertEqual(t.pick_snapshot_table({}, ""), "")


class Sql(unittest.TestCase):
    def test_house_rules(self):
        sql = t.members_sql("profile_snapshot_export_x")
        self.assertNotIn("LIMIT", sql.upper())
        self.assertNotIn("LATERAL", sql.upper())
        self.assertIn("(SELECT explode(segmentMembership['DDA']) FROM profile_snapshot_export_x)", sql)
        self.assertIn("value.status <> 'exited'", sql)

    def test_rejects_a_bad_table_name(self):
        with self.assertRaises(ValueError):
            t.members_sql("x; DROP TABLE y")

    def test_parse_dt_accepts_naive_datetime(self):
        self.assertEqual(t._parse_dt(datetime(2026, 1, 2)).tzinfo, timezone.utc)


if __name__ == "__main__":
    unittest.main()
