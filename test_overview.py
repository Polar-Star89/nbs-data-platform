"""总览覆盖率统计模块（overview.py）的单元测试。

Unit tests for the overview coverage statistics module (overview.py).
"""

from __future__ import annotations

import json
import unittest

from overview import build_overview


class TestBuildOverview(unittest.TestCase):
    """验证 build_overview 在各类边界条件与恒等式下的行为。

    Verify build_overview behavior across edge cases and coverage invariants.
    """

    def assert_coverage_invariants(self, stats: dict) -> None:
        """断言顶层与各数据库的覆盖率计数恒等式。

        Assert top-level and per-database coverage count invariants.
        """
        self.assertEqual(
            stats["complete_tables"]
            + stats["incomplete_tables"]
            + stats["unknown_tables"],
            stats["collected_tables"],
        )
        self.assertEqual(
            stats["collected_tables"] + stats["not_collected_tables"],
            stats["catalog_total"],
        )
        self.assertEqual(stats["coverage_denominator"], stats["catalog_total"])
        self.assertLessEqual(stats["complete_tables"], stats["catalog_total"])

        # 验证各数据库统计之和与顶层汇总一致 / Verify per-database sums equal top-level totals
        db_items = list(stats["by_database"].values())
        for field in (
            "catalog_total",
            "collected_tables",
            "complete_tables",
            "incomplete_tables",
            "unknown_tables",
            "not_collected_tables",
            "stale_complete_tables",
        ):
            self.assertEqual(sum(item[field] for item in db_items), stats[field])

        for db_stats in db_items:
            self.assertEqual(
                db_stats["complete_tables"]
                + db_stats["incomplete_tables"]
                + db_stats["unknown_tables"],
                db_stats["collected_tables"],
            )
            self.assertEqual(
                db_stats["collected_tables"] + db_stats["not_collected_tables"],
                db_stats["catalog_total"],
            )
            self.assertEqual(db_stats["coverage_denominator"], db_stats["catalog_total"])

    def test_empty_catalog_and_no_tasks(self) -> None:
        """空目录与空任务应返回显式空状态且绝不回退到示例数量。

        Empty catalog and empty tasks must report explicit empty flags without
        falling back to sample counts.
        """
        stats = build_overview(catalog_tables=[], version_records=[], tasks=[])
        self.assertTrue(stats["is_empty_catalog"])
        self.assertEqual(stats["catalog_total"], 0)
        self.assertEqual(stats["coverage_denominator"], 0)
        self.assertIsNone(stats["coverage_rate"])
        self.assertEqual(stats["collected_tables"], 0)
        self.assertEqual(stats["complete_tables"], 0)
        self.assertEqual(stats["incomplete_tables"], 0)
        self.assertEqual(stats["unknown_tables"], 0)
        self.assertEqual(stats["not_collected_tables"], 0)
        self.assertEqual(stats["orphan_collected_tables"], 0)
        self.assertEqual(stats["stale_complete_tables"], 0)
        self.assertEqual(stats["by_database"], {})
        self.assertEqual(stats["table_statuses"], [])

        # 空任务状态校验 / Verify empty task flags and counters
        self.assertTrue(stats["is_empty_tasks"])
        self.assertEqual(stats["total_tasks"], 0)
        self.assertEqual(stats["running_tasks"], 0)
        self.assertEqual(stats["paused_tasks"], 0)
        self.assertEqual(stats["error_tasks"], 0)
        self.assertEqual(stats["completed_tasks"], 0)
        self.assertIsNone(stats["latest_success_saved_at"])
        self.assertEqual(stats["recent_tasks"], [])
        self.assert_coverage_invariants(stats)

    def test_populated_catalog_with_zero_collected_tables(self) -> None:
        """目录非空但 0 采集时，is_empty_catalog 为 False 且覆盖率为 0.0。

        Populated catalog with zero collected versions must set is_empty_catalog
        to False and coverage_rate to 0.0 (not None).
        """
        catalog = [
            {"db_id": "hgnd", "table_id": "A0101"},
            {"db_id": "hgnd", "table_id": "A0102"},
            {"db_id": "hgyd", "table_id": "B0101"},
        ]
        stats = build_overview(catalog_tables=catalog)
        self.assertFalse(stats["is_empty_catalog"])
        self.assertEqual(stats["catalog_total"], 3)
        self.assertEqual(stats["collected_tables"], 0)
        self.assertEqual(stats["not_collected_tables"], 3)
        self.assertEqual(stats["coverage_rate"], 0.0)
        self.assertIsNotNone(stats["coverage_rate"])
        self.assertEqual(stats["by_database"]["hgnd"]["coverage_rate"], 0.0)
        self.assertEqual(stats["by_database"]["hgyd"]["coverage_rate"], 0.0)
        self.assert_coverage_invariants(stats)

    def test_catalog_deduplication_by_db_and_table(self) -> None:
        """目录表应按 (db_id, table_id) 去重，避免分母膨胀。

        Catalog entries must be deduplicated by (db_id, table_id) so the
        denominator is never inflated.
        """
        catalog = [
            {"db_id": "hgnd", "table_id": "A0101"},
            {"db_id": " hgnd ", "table_id": " A0101 "},
            {"db_id": "hgnd", "table_id": "A0102"},
            {"db_id": "hgyd", "table_id": "A0101"},
        ]
        stats = build_overview(catalog_tables=catalog)
        self.assertEqual(stats["catalog_total"], 3)
        self.assertEqual(stats["by_database"]["hgnd"]["catalog_total"], 2)
        self.assertEqual(stats["by_database"]["hgyd"]["catalog_total"], 1)
        self.assert_coverage_invariants(stats)

    def test_multiversion_deduplication_counts_table_once(self) -> None:
        """同一张表有 3 个版本时仅计为 1 张已采集表。

        A table with 3 recorded versions must be counted exactly once in
        collected_tables and coverage numerator.
        """
        catalog = [{"db_id": "hgnd", "table_id": "A0101"}]
        versions = [
            {
                "db_id": "hgnd",
                "table_id": "A0101",
                "version_id": "v1",
                "completeness": "failed",
                "saved_at": "2026-01-01T10:00:00+00:00",
            },
            {
                "db_id": "hgnd",
                "table_id": "A0101",
                "version_id": "v2",
                "completeness": "incomplete",
                "saved_at": "2026-01-02T10:00:00+00:00",
            },
            {
                "db_id": "hgnd",
                "table_id": "A0101",
                "version_id": "v3",
                "completeness": "complete",
                "saved_at": "2026-01-03T10:00:00Z",
            },
        ]
        stats = build_overview(catalog_tables=catalog, version_records=versions)
        self.assertEqual(stats["collected_tables"], 1)
        self.assertEqual(stats["complete_tables"], 1)
        self.assertEqual(stats["incomplete_tables"], 0)
        self.assertEqual(stats["unknown_tables"], 0)
        self.assertEqual(stats["coverage_rate"], 1.0)
        self.assertEqual(stats["stale_complete_tables"], 0)
        self.assertEqual(len(stats["table_statuses"]), 1)
        entry = stats["table_statuses"][0]
        self.assertEqual(entry["version_id"], "v3")
        self.assertEqual(entry["version_count"], 3)
        self.assertTrue(entry["has_complete_version"])
        self.assertEqual(entry["selection_reason"], "latest_by_saved_at")
        self.assert_coverage_invariants(stats)

    def test_older_complete_flagged_when_latest_failed_or_unknown(self) -> None:
        """无激活标记时最新失败/未知应生效，同时标记 has_complete_version。

        Without is_active flags, a newer failed or unknown version becomes
        effective while preserving has_complete_version=True.
        """
        catalog = [
            {"db_id": "hgnd", "table_id": "T1"},
            {"db_id": "hgnd", "table_id": "T2"},
        ]
        versions = [
            {
                "db_id": "hgnd",
                "table_id": "T1",
                "version_id": "v1",
                "completeness": "complete",
                "saved_at": "2026-01-01T08:00:00+00:00",
            },
            {
                "db_id": "hgnd",
                "table_id": "T1",
                "version_id": "v2",
                "completeness": "failed",
                "saved_at": "2026-01-02T08:00:00+00:00",
            },
            {
                "db_id": "hgnd",
                "table_id": "T2",
                "version_id": "v1",
                "completeness": "complete",
                "saved_at": "2026-01-01T09:00:00+00:00",
            },
            {
                "db_id": "hgnd",
                "table_id": "T2",
                "version_id": "v2",
                "completeness": "unknown",
                "saved_at": "2026-01-02T09:00:00+00:00",
            },
        ]
        stats = build_overview(catalog_tables=catalog, version_records=versions)
        self.assertEqual(stats["complete_tables"], 0)
        self.assertEqual(stats["incomplete_tables"], 1)
        self.assertEqual(stats["unknown_tables"], 1)
        self.assertEqual(stats["stale_complete_tables"], 2)
        self.assertEqual(stats["coverage_rate"], 0.0)
        self.assertEqual(stats["latest_success_saved_at"], "2026-01-01T09:00:00+00:00")
        for status_entry in stats["table_statuses"]:
            self.assertTrue(status_entry["has_complete_version"])
        self.assert_coverage_invariants(stats)

    def test_active_version_selection_rules(self) -> None:
        """激活 complete 版本不被非激活失败覆盖，但会被更新的激活版本覆盖。

        An active complete version is kept over a newer inactive failure, but
        is overridden by a newer active version.
        """
        catalog = [
            {"db_id": "hgnd", "table_id": "A"},
            {"db_id": "hgnd", "table_id": "B"},
            {"db_id": "hgnd", "table_id": "C"},
        ]
        versions = [
            # 表 A：激活 complete 优先于后续非激活 failed / Table A: active complete beats newer inactive failed
            {
                "db_id": "hgnd",
                "table_id": "A",
                "version_id": "a1",
                "completeness": "complete",
                "saved_at": "2026-01-01T00:00:00Z",
                "is_active": True,
            },
            {
                "db_id": "hgnd",
                "table_id": "A",
                "version_id": "a2",
                "completeness": "failed",
                "saved_at": "2026-01-02T00:00:00Z",
                "is_active": False,
            },
            # 表 B：较新的激活 incomplete 覆盖旧的激活 complete / Table B: newer active incomplete overrides older active complete
            {
                "db_id": "hgnd",
                "table_id": "B",
                "version_id": "b1",
                "completeness": "complete",
                "saved_at": "2026-01-01T00:00:00Z",
                "is_active": True,
            },
            {
                "db_id": "hgnd",
                "table_id": "B",
                "version_id": "b2",
                "completeness": "incomplete",
                "saved_at": "2026-01-02T00:00:00Z",
                "is_active": True,
            },
            # 表 C：非激活 complete 被较新的激活 unknown 覆盖 / Table C: inactive complete overridden by newer active unknown
            {
                "db_id": "hgnd",
                "table_id": "C",
                "version_id": "c1",
                "completeness": "complete",
                "saved_at": "2026-01-01T00:00:00Z",
                "is_active": False,
            },
            {
                "db_id": "hgnd",
                "table_id": "C",
                "version_id": "c2",
                "completeness": "unknown",
                "saved_at": "2026-01-02T00:00:00Z",
                "is_active": True,
            },
        ]
        stats = build_overview(catalog_tables=catalog, version_records=versions)
        self.assertEqual(stats["complete_tables"], 1)
        self.assertEqual(stats["incomplete_tables"], 1)
        self.assertEqual(stats["unknown_tables"], 1)
        self.assertEqual(stats["stale_complete_tables"], 2)
        self.assertAlmostEqual(stats["coverage_rate"], 1 / 3)
        by_table = {item["table_id"]: item for item in stats["table_statuses"]}
        self.assertEqual(by_table["A"]["version_id"], "a1")
        self.assertEqual(by_table["A"]["selection_reason"], "latest_active")
        self.assertEqual(by_table["B"]["version_id"], "b2")
        self.assertTrue(by_table["B"]["has_complete_version"])
        self.assertEqual(by_table["C"]["version_id"], "c2")
        self.assertTrue(by_table["C"]["has_complete_version"])
        self.assert_coverage_invariants(stats)

    def test_unknown_vs_incomplete_and_failed_split(self) -> None:
        """incomplete 与 failed 归入 incomplete_tables，unknown/缺失/非法值归入 unknown_tables。

        incomplete and failed map to incomplete_tables; unknown, missing, and
        unrecognized values map to unknown_tables.
        """
        catalog = [
            {"db_id": "hgnd", "table_id": "t_complete"},
            {"db_id": "hgnd", "table_id": "t_incomplete"},
            {"db_id": "hgnd", "table_id": "t_failed"},
            {"db_id": "hgnd", "table_id": "t_unknown"},
            {"db_id": "hgnd", "table_id": "t_missing"},
            {"db_id": "hgnd", "table_id": "t_unrecognized"},
            {"db_id": "hgnd", "table_id": "t_not_collected"},
        ]
        versions = [
            {"db_id": "hgnd", "table_id": "t_complete", "completeness": "COMPLETE"},
            {"db_id": "hgnd", "table_id": "t_incomplete", "completeness": "incomplete"},
            {"db_id": "hgnd", "table_id": "t_failed", "completeness": "failed"},
            {"db_id": "hgnd", "table_id": "t_unknown", "completeness": "unknown"},
            {"db_id": "hgnd", "table_id": "t_missing", "completeness": None},
            {"db_id": "hgnd", "table_id": "t_unrecognized", "completeness": "unexpected"},
        ]
        stats = build_overview(catalog_tables=catalog, version_records=versions)
        self.assertEqual(stats["catalog_total"], 7)
        self.assertEqual(stats["collected_tables"], 6)
        self.assertEqual(stats["complete_tables"], 1)
        self.assertEqual(stats["incomplete_tables"], 2)
        self.assertEqual(stats["unknown_tables"], 3)
        self.assertEqual(stats["not_collected_tables"], 1)
        self.assert_coverage_invariants(stats)

    def test_orphan_versions_excluded_from_coverage_numerator(self) -> None:
        """不在目录中的版本应单独计入 orphan_collected_tables，不得抬高覆盖率分子。

        Versions outside catalog_tables must be tracked as orphan_collected_tables
        and excluded from the coverage numerator.
        """
        catalog = [
            {"db_id": "hgnd", "table_id": "A01"},
            {"db_id": "hgnd", "table_id": "A02"},
        ]
        versions = [
            {"db_id": "hgnd", "table_id": "A01", "completeness": "complete"},
            {"db_id": "hgnd", "table_id": "ORPHAN1", "completeness": "complete"},
            {"db_id": "hgnd", "table_id": "ORPHAN1", "completeness": "complete"},
            {"db_id": "other", "table_id": "ORPHAN2", "completeness": "failed"},
        ]
        stats = build_overview(catalog_tables=catalog, version_records=versions)
        self.assertEqual(stats["catalog_total"], 2)
        self.assertEqual(stats["collected_tables"], 1)
        self.assertEqual(stats["complete_tables"], 1)
        self.assertEqual(stats["not_collected_tables"], 1)
        self.assertEqual(stats["coverage_rate"], 0.5)
        self.assertEqual(stats["orphan_collected_tables"], 2)
        self.assertNotIn("other", stats["by_database"])
        self.assert_coverage_invariants(stats)

    def test_per_database_breakdown_invariants(self) -> None:
        """验证多数据库拆分的覆盖率、分母及加总恒等式。

        Verify per-database coverage rates, explicit denominators, and sum invariants.
        """
        catalog = [
            {"db_id": "hgyd", "table_id": "Y1"},
            {"db_id": "hgyd", "table_id": "Y2"},
            {"db_id": "hgnd", "table_id": "N1"},
            {"db_id": "hgnd", "table_id": "N2"},
            {"db_id": "hgjd", "table_id": "J1"},
        ]
        versions = [
            {"db_id": "hgnd", "table_id": "N1", "completeness": "complete"},
            {"db_id": "hgnd", "table_id": "N2", "completeness": "complete"},
            {"db_id": "hgyd", "table_id": "Y1", "completeness": "incomplete"},
        ]
        stats = build_overview(catalog_tables=catalog, version_records=versions)
        self.assertEqual(list(stats["by_database"].keys()), ["hgjd", "hgnd", "hgyd"])
        self.assertEqual(stats["by_database"]["hgnd"]["coverage_rate"], 1.0)
        self.assertEqual(stats["by_database"]["hgyd"]["coverage_rate"], 0.0)
        self.assertEqual(stats["by_database"]["hgjd"]["coverage_rate"], 0.0)
        self.assertEqual(stats["by_database"]["hgjd"]["not_collected_tables"], 1)
        self.assertAlmostEqual(stats["coverage_rate"], 2 / 5)
        self.assert_coverage_invariants(stats)

    def test_task_status_counts_and_recent_tasks_ordering(self) -> None:
        """验证任务状态分组计数、最近任务倒序排序、截断与 detail_ref 字段。

        Verify task status grouping, newest-first ordering, recent_limit truncation,
        and required detail_ref payload.
        """
        tasks = [
            {
                "task_id": "t-running",
                "status": "running",
                "mode": "incremental",
                "total_tables": 10,
                "progress_ratio": 0.4,
                "updated_at": "2026-01-05T08:00:00+08:00",  # 换算后为 00:00 UTC / Equivalent to 00:00 UTC
            },
            {
                "task_id": "t-pausing",
                "status": "pausing",
                "mode": "full",
                "total_tables": 20,
                "completed_tables": 5,
                "updated_at": "2026-01-05T02:00:00Z",  # 对应 02:00 UTC / Corresponds to 02:00 UTC
            },
            {
                "task_id": "t-stopping",
                "status": "stopping",
                "mode": "full",
                "total_tables": 5,
                "updated_at": "2026-01-04T23:00:00Z",
            },
            {
                "task_id": "t-paused",
                "status": "paused",
                "mode": "repair",
                "total_tables": 4,
                "progress_ratio": 0.5,
                "updated_at": "2026-01-05T01:00:00Z",
            },
            {
                "task_id": "t-failed",
                "status": "failed",
                "mode": "full",
                "total_tables": 8,
                "progress_ratio": 0.25,
                "updated_at": "2026-01-03T12:00:00Z",
            },
            {
                "task_id": "t-partial",
                "status": "partial_failed",
                "mode": "incremental",
                "total_tables": 6,
                "progress_ratio": 0.8,
                "updated_at": "2026-01-05T03:00:00Z",
            },
            {
                "task_id": "t-done",
                "status": "completed",
                "mode": "full",
                "total_tables": 12,
                "progress_ratio": 1.0,
                "updated_at": "2026-01-05T04:00:00Z",
            },
            {
                "task_id": "t-queued",
                "status": "queued",
                "mode": "full",
                "total_tables": 3,
            },
        ]
        stats = build_overview(catalog_tables=[], tasks=tasks, recent_limit=3)
        self.assertFalse(stats["is_empty_tasks"])
        self.assertEqual(stats["total_tasks"], 8)
        self.assertEqual(stats["running_tasks"], 3)
        self.assertEqual(stats["paused_tasks"], 1)
        self.assertEqual(stats["error_tasks"], 2)
        self.assertEqual(stats["completed_tasks"], 1)
        self.assertEqual(
            [item["task_id"] for item in stats["recent_tasks"]],
            ["t-done", "t-partial", "t-pausing"],
        )
        for item in stats["recent_tasks"]:
            self.assertEqual(
                set(item.keys()),
                {
                    "task_id",
                    "status",
                    "mode",
                    "total_tables",
                    "progress_ratio",
                    "updated_at",
                    "detail_ref",
                },
            )
            self.assertEqual(item["detail_ref"], {"task_id": item["task_id"]})
        self.assertEqual(stats["recent_tasks"][2]["progress_ratio"], 0.25)

        # 验证 recent_limit=0 与无时间戳任务排最后 / Verify recent_limit=0 and missing timestamps sort last
        zero_stats = build_overview(catalog_tables=[], tasks=tasks, recent_limit=0)
        self.assertEqual(zero_stats["recent_tasks"], [])
        all_stats = build_overview(catalog_tables=[], tasks=tasks, recent_limit=20)
        self.assertEqual(all_stats["recent_tasks"][-1]["task_id"], "t-queued")
        self.assertIsNone(all_stats["recent_tasks"][-1]["progress_ratio"])

    def test_latest_success_saved_at_uses_aware_utc_comparison(self) -> None:
        """latest_success_saved_at 应按实际时区时刻比较且忽略非 complete 版本。

        latest_success_saved_at must compare timezone-aware instants accurately
        and ignore non-complete versions.
        """
        catalog = [{"db_id": "hgnd", "table_id": "T1"}]
        versions = [
            {
                "db_id": "hgnd",
                "table_id": "T1",
                "version_id": "v1",
                "completeness": "complete",
                # 实际为 01:00 UTC，字符串看起来却比 02:00Z 大 / Actually 01:00 UTC despite appearing later lexicographically
                "saved_at": "2026-01-05T09:00:00+08:00",
            },
            {
                "db_id": "hgnd",
                "table_id": "T1",
                "version_id": "v2",
                "completeness": "complete",
                "saved_at": "2026-01-05T02:00:00Z",
            },
            {
                "db_id": "hgnd",
                "table_id": "T1",
                "version_id": "v3",
                "completeness": "failed",
                "saved_at": "2026-01-05T05:00:00Z",
            },
        ]
        stats = build_overview(catalog_tables=catalog, version_records=versions)
        self.assertEqual(stats["latest_success_saved_at"], "2026-01-05T02:00:00Z")

        # 仅有失败版本时 latest_success_saved_at 必须为 None / Must be None when only failed versions exist
        failed_only = build_overview(
            catalog_tables=catalog,
            version_records=[versions[2]],
        )
        self.assertIsNone(failed_only["latest_success_saved_at"])

    def test_input_validation_errors(self) -> None:
        """非法参数与无时区时间戳应抛出 ValueError。

        Invalid arguments and naive timestamps must raise ValueError.
        """
        with self.assertRaises(ValueError):
            build_overview(catalog_tables=[], recent_limit=-1)
        with self.assertRaises(ValueError):
            build_overview(catalog_tables=[], recent_limit=True)
        with self.assertRaises(ValueError):
            build_overview(catalog_tables=[{"db_id": "hgnd"}])
        with self.assertRaises(ValueError):
            build_overview(
                catalog_tables=[{"db_id": "hgnd", "table_id": "A1"}],
                version_records=[
                    {
                        "db_id": "hgnd",
                        "table_id": "A1",
                        "completeness": "complete",
                        "saved_at": "2026-01-01T12:00:00",
                    }
                ],
            )
        with self.assertRaises(ValueError):
            build_overview(
                catalog_tables=[{"db_id": "hgnd", "table_id": "A1"}],
                version_records=[
                    {
                        "db_id": "hgnd",
                        "table_id": "A1",
                        "completeness": "complete",
                        "saved_at": "not-a-timestamp",
                    }
                ],
            )

    def test_output_is_json_serializable(self) -> None:
        """返回结构必须可直接被 json.dumps 序列化。

        The returned dictionary must be directly JSON-serializable.
        """
        stats = build_overview(
            catalog_tables=[{"db_id": "hgnd", "table_id": "A01"}],
            version_records=[
                {
                    "db_id": "hgnd",
                    "table_id": "A01",
                    "version_id": "v1",
                    "completeness": "complete",
                    "saved_at": "2026-01-01T00:00:00Z",
                }
            ],
            tasks=[
                {
                    "task_id": "task-1",
                    "status": "completed",
                    "mode": "full",
                    "total_tables": 1,
                    "progress_ratio": 1.0,
                    "updated_at": "2026-01-01T00:05:00Z",
                }
            ],
        )
        encoded = json.dumps(stats, ensure_ascii=False)
        decoded = json.loads(encoded)
        self.assertEqual(decoded["catalog_total"], 1)
        self.assertEqual(decoded["recent_tasks"][0]["detail_ref"], {"task_id": "task-1"})


if __name__ == "__main__":
    unittest.main()
