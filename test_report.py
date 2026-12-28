"""批次验收报告生成器单元测试 / Unit tests for batch acceptance report generator (A17).

覆盖目标表分母严格性、缺失结果归类为 unknown、unknown 与未解释差异阻塞通过、
复用与网络请求计数、重试不重复计入目标表、逐级放大门禁、中英文 Markdown 渲染、
确定性 JSON 渲染、原子落盘以及输入校验异常。

Covers strict target-table denominator handling, missing results recorded as
unknown, unknown and unexplained diffs blocking pass status, reused vs network
request counting, retry tracking without double-counting targets, escalation
gate checks, zh/en Markdown rendering, deterministic JSON rendering, atomic
file writing, and validation error handling.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import report


class TestBatchReportBuilder(unittest.TestCase):
    """报告构建器测试集合 / Tests for build_batch_report and validation rules."""

    def _make_tables_and_results(
        self,
        count: int,
        *,
        db_id: str = "hgnd",
        prefix: str = "T",
        completeness: str = "complete",
    ) -> tuple:
        """构造指定数量的目标表与执行结果 / Build a target table list and matching result list of the given size."""
        targets = [
            {"db_id": db_id, "table_id": f"{prefix}{idx:02d}", "name": f"表{idx:02d}"}
            for idx in range(1, count + 1)
        ]
        results = [
            {
                "db_id": db_id,
                "table_id": f"{prefix}{idx:02d}",
                "version_id": f"v{idx}",
                "reused": False,
                "network_requests": 1,
                "completeness": completeness,
                "failure_reason": "" if completeness == "complete" else "ERR",
                "retried": False,
                "retry_succeeded": False,
            }
            for idx in range(1, count + 1)
        ]
        return targets, results

    def test_all_complete_batch_passes(self) -> None:
        """全部目标表完整且无差异时批次通过 / Batch passes when every target is complete with no diffs."""
        targets = [
            {"db_id": "hgnd", "table_id": "A0101", "name": "人口总数"},
            {"db_id": "hgnd", "table_id": "A0201", "name": "地区生产总值 (GDP)"},
            {"db_id": "hgnd", "table_id": "A0301", "name": "居民消费水平"},
            {"db_id": "hgnd", "table_id": "A0401", "name": "城镇登记失业率"},
            {"db_id": "hgnd", "table_id": "A0501", "name": "工业增加值"},
            {"db_id": "hgnd", "table_id": "A0601", "name": "固定资产投资"},
            {"db_id": "hgnd", "table_id": "A0701", "name": "社会消费品零售总额"},
            {"db_id": "hgnd", "table_id": "A0801", "name": "进出口总额"},
        ]
        results = [
            {
                "db_id": "hgnd",
                "table_id": "A0101",
                "version_id": "v1",
                "reused": True,
                "network_requests": 0,
                "completeness": "complete",
                "failure_reason": "",
                "retried": False,
                "retry_succeeded": False,
                "elapsed_ms": 12,
            },
            {
                "db_id": "hgnd",
                "table_id": "A0201",
                "version_id": "v2",
                "reused": False,
                "network_requests": 4,
                "completeness": "complete",
                "failure_reason": "",
                "retried": False,
                "retry_succeeded": False,
                "elapsed_ms": 340,
            },
        ]
        for tid in ("A0301", "A0401", "A0501", "A0601", "A0701", "A0801"):
            results.append(
                {
                    "db_id": "hgnd",
                    "table_id": tid,
                    "version_id": "v1",
                    "reused": True,
                    "network_requests": 0,
                    "completeness": "complete",
                    "failure_reason": "",
                    "retried": False,
                    "retry_succeeded": False,
                    "elapsed_ms": 5,
                }
            )
        rep = report.build_batch_report(
            "8",
            targets,
            results,
            generated_at="2026-12-27T00:00:00+00:00",
        )
        summary = rep["summary"]
        self.assertEqual(summary["target_total"], 8)
        self.assertEqual(summary["complete_count"], 8)
        self.assertEqual(summary["incomplete_count"], 0)
        self.assertEqual(summary["unknown_count"], 0)
        self.assertEqual(summary["failed_count"], 0)
        self.assertEqual(summary["reused_count"], 7)
        self.assertEqual(summary["network_table_count"], 1)
        self.assertEqual(summary["total_network_requests"], 4)
        self.assertEqual(summary["retried_count"], 0)
        self.assertEqual(summary["unexplained_diff_count"], 0)
        self.assertEqual(summary["coverage_rate"], 1.0)
        self.assertTrue(summary["passed"])
        self.assertTrue(rep["gate"]["batch_size_satisfied"])
        self.assertTrue(rep["gate"]["passed"])
        self.assertFalse(rep["gate"]["enforced"])

    def test_unselected_tables_excluded_and_targets_deduplicated(self) -> None:
        """未选中表不得进入分母且重复目标表按主键去重 / Unselected tables are excluded and duplicate targets are deduplicated."""
        targets = [
            {"db_id": "hgnd", "table_id": "T1", "name": "表一"},
            # 重复目标表不应增加分母 / Duplicate target must not inflate denominator
            {"db_id": "hgnd", "table_id": "T1", "name": "表一重复"},
            {"db_id": "hgnd", "table_id": "T2", "name": "表二"},
        ]
        results = [
            {
                "db_id": "hgnd",
                "table_id": "T1",
                "version_id": "v1",
                "reused": False,
                "network_requests": 2,
                "completeness": "complete",
                "failure_reason": "",
                "retried": False,
                "retry_succeeded": False,
            },
            {
                "db_id": "hgnd",
                "table_id": "T2",
                "version_id": "v1",
                "reused": True,
                "network_requests": 0,
                "completeness": "complete",
                "failure_reason": "",
                "retried": False,
                "retry_succeeded": False,
            },
            # 未选中表结果不应影响分母或请求汇总 / Unselected table must not affect denominator or request totals
            {
                "db_id": "hgnd",
                "table_id": "UNSELECTED_99",
                "name": "未选中表",
                "version_id": "v9",
                "reused": False,
                "network_requests": 99,
                "completeness": "failed",
                "failure_reason": "TIMEOUT",
                "retried": True,
                "retry_succeeded": False,
            },
        ]
        # 使用自定义批次名验证通用单批去重与排除逻辑 / Use custom batch name to test generic deduplication and exclusion
        rep = report.build_batch_report("custom", targets, results)
        summary = rep["summary"]
        self.assertEqual(summary["target_total"], 2)
        self.assertEqual(summary["complete_count"], 2)
        self.assertEqual(summary["failed_count"], 0)
        self.assertEqual(summary["total_network_requests"], 2)
        self.assertEqual(summary["retried_count"], 0)
        self.assertEqual(summary["duplicate_target_count"], 1)
        self.assertEqual(summary["excluded_unselected_count"], 1)
        self.assertTrue(summary["passed"])
        self.assertTrue(rep["gate"]["passed"])
        self.assertEqual(len(rep["excluded_unselected_results"]), 1)
        self.assertEqual(rep["excluded_unselected_results"][0]["table_id"], "UNSELECTED_99")
        # 保留首个目标表原始名称 / Preserve first occurrence raw name
        self.assertEqual(rep["table_results"][0]["name"], "表一")

    def test_missing_target_result_recorded_as_unknown(self) -> None:
        """缺失结果的目标表记录为 unknown 且阻塞通过 / Missing target result is recorded as unknown and blocks passing."""
        targets = [
            {"db_id": "hgnd", "table_id": "T1", "name": "已返回"},
            {"db_id": "hgnd", "table_id": "T2", "name": "缺失表"},
        ]
        results = [
            {
                "db_id": "hgnd",
                "table_id": "T1",
                "version_id": "v1",
                "reused": False,
                "network_requests": 1,
                "completeness": "complete",
                "failure_reason": "",
                "retried": False,
                "retry_succeeded": False,
            },
        ]
        rep = report.build_batch_report("8", targets, results)
        summary = rep["summary"]
        self.assertEqual(summary["target_total"], 2)
        self.assertEqual(summary["complete_count"], 1)
        self.assertEqual(summary["unknown_count"], 1)
        self.assertEqual(summary["missing_result_count"], 1)
        self.assertAlmostEqual(summary["coverage_rate"], 0.5)
        self.assertFalse(summary["passed"])

        missing_row = rep["table_results"][1]
        self.assertEqual(missing_row["completeness"], "unknown")
        self.assertEqual(missing_row["failure_reason"], report.MISSING_RESULT_REASON)
        self.assertFalse(missing_row["result_present"])

    def test_unknown_and_unexplained_diff_block_passed(self) -> None:
        """unknown 状态或未解释差异都会阻塞通过 / Both unknown status and unexplained_diff block passed=True."""
        targets = [{"db_id": "hgnd", "table_id": "T1", "name": "测试表"}]

        rep_unknown = report.build_batch_report(
            "8",
            targets,
            [
                {
                    "db_id": "hgnd",
                    "table_id": "T1",
                    "completeness": "unknown",
                    "failure_reason": "PROBE_TIMEOUT",
                }
            ],
        )
        self.assertFalse(rep_unknown["summary"]["passed"])
        self.assertEqual(rep_unknown["summary"]["unknown_count"], 1)
        self.assertEqual(rep_unknown["summary"]["complete_count"], 0)
        self.assertIn("HAS_UNKNOWN_TABLES", rep_unknown["gate"]["blocking_reasons"])

        rep_diff = report.build_batch_report(
            "8",
            targets,
            [
                {
                    "db_id": "hgnd",
                    "table_id": "T1",
                    "completeness": "complete",
                    "unexplained_diff": ["row_count mismatch: 10 vs 11"],
                }
            ],
        )
        self.assertFalse(rep_diff["summary"]["passed"])
        self.assertEqual(rep_diff["summary"]["complete_count"], 1)
        self.assertEqual(rep_diff["summary"]["unexplained_diff_count"], 1)
        self.assertIn("HAS_UNEXPLAINED_DIFF", rep_diff["gate"]["blocking_reasons"])

        # 字符串形式差异同样阻塞通过 / String form unexplained_diff also blocks passing
        rep_str_diff = report.build_batch_report(
            "8",
            targets,
            [
                {
                    "db_id": "hgnd",
                    "table_id": "T1",
                    "completeness": "complete",
                    "unexplained_diff": "unexpected column drop",
                }
            ],
        )
        self.assertFalse(rep_str_diff["summary"]["passed"])
        self.assertEqual(rep_str_diff["summary"]["unexplained_diff_count"], 1)

    def test_reused_network_and_retry_counting_without_double_count(self) -> None:
        """正确统计复用、网络请求与重试且不重复计入目标数 / Track reused, network requests, and retries without double-counting targets."""
        targets = [
            {"db_id": "hgnd", "table_id": "T1", "name": "纯复用"},
            {"db_id": "hgnd", "table_id": "T2", "name": "重试成功"},
            {"db_id": "hgnd", "table_id": "T3", "name": "复用且校验请求"},
        ]
        results = [
            {
                "db_id": "hgnd",
                "table_id": "T1",
                "reused": True,
                "network_requests": 0,
                "completeness": "complete",
                "retried": False,
                "retry_succeeded": False,
            },
            {
                "db_id": "hgnd",
                "table_id": "T2",
                "reused": False,
                "network_requests": 5,
                "completeness": "complete",
                "retried": True,
                "retry_succeeded": True,
            },
            {
                "db_id": "hgnd",
                "table_id": "T3",
                "reused": True,
                "network_requests": 1,
                "completeness": "complete",
                "retried": False,
                "retry_succeeded": False,
            },
        ]
        # 使用自定义批次名验证复用、网络与重试计数不重复计入目标数 / Use custom batch name for generic reuse, network, and retry counting
        rep = report.build_batch_report("custom", targets, results)
        summary = rep["summary"]
        self.assertEqual(summary["target_total"], 3)
        self.assertEqual(summary["complete_count"], 3)
        self.assertEqual(summary["reused_count"], 2)
        self.assertEqual(summary["network_table_count"], 2)
        self.assertEqual(summary["total_network_requests"], 6)
        self.assertEqual(summary["retried_count"], 1)
        self.assertEqual(summary["retry_succeeded_count"], 1)
        self.assertTrue(summary["passed"])
        self.assertTrue(rep["gate"]["passed"])

    def test_empty_target_list_fails_with_none_coverage(self) -> None:
        """目标表为空时覆盖率为 None 且不能通过 / Empty target set yields coverage_rate=None and passed=False."""
        rep = report.build_batch_report("8", [], [])
        self.assertEqual(rep["summary"]["target_total"], 0)
        self.assertIsNone(rep["summary"]["coverage_rate"])
        self.assertFalse(rep["summary"]["passed"])
        self.assertIn("EMPTY_TARGET_SET", rep["gate"]["blocking_reasons"])

    def test_escalation_gate_checks_previous_batches(self) -> None:
        """逐级放大门禁校验前置批次完整性与通过状态 / Escalation gate enforces 8 -> 30 -> target prerequisites."""
        targets_30, ok_results_30 = self._make_tables_and_results(30, prefix="M")
        targets = [{"db_id": "hgnd", "table_id": "T1", "name": "表一"}]
        ok_results = [{"db_id": "hgnd", "table_id": "T1", "completeness": "complete"}]

        # target 缺少 30 批次时门禁失败 / target missing batch 30 fails escalation gate
        rep_missing = report.build_batch_report(
            "target",
            targets,
            ok_results,
            previous_batches=[{"batch_name": "8", "passed": True}],
        )
        self.assertTrue(rep_missing["summary"]["passed"])
        self.assertTrue(rep_missing["gate"]["enforced"])
        self.assertFalse(rep_missing["gate"]["escalation_passed"])
        self.assertFalse(rep_missing["gate"]["passed"])
        self.assertEqual(rep_missing["gate"]["missing_previous_batches"], ["30"])

        # 前置批次未通过时门禁失败 / Failed predecessor blocks escalation gate
        rep_failed_prev = report.build_batch_report(
            "30",
            targets_30,
            ok_results_30,
            previous_batches=[{"batch_name": "8", "summary": {"passed": False}}],
        )
        self.assertTrue(rep_failed_prev["summary"]["passed"])
        self.assertFalse(rep_failed_prev["gate"]["escalation_passed"])
        self.assertFalse(rep_failed_prev["gate"]["passed"])
        self.assertEqual(rep_failed_prev["gate"]["failed_previous_batches"], ["8"])

        # 全部前置批次通过时门禁通过 / All passed predecessors allow escalation gate to pass
        rep_ok = report.build_batch_report(
            "target",
            targets,
            ok_results,
            previous_batches=[
                {"batch_name": "8", "passed": True},
                {"batch_name": "30", "summary": {"passed": True}},
            ],
        )
        self.assertTrue(rep_ok["gate"]["escalation_passed"])
        self.assertTrue(rep_ok["gate"]["passed"])

    def test_previous_batch_gate_failure_propagates_to_target(self) -> None:
        """前置报告 summary.passed=True 但 gate.passed=False 时必须阻塞后续阶段 / Predecessor with summary.passed=True and gate.passed=False must block target."""
        targets_8, fail_results_8 = self._make_tables_and_results(8, prefix="E", completeness="failed")
        targets_30, ok_results_30 = self._make_tables_and_results(30, prefix="M", completeness="complete")
        targets_target, ok_results_target = self._make_tables_and_results(1, prefix="T", completeness="complete")

        rep_8_fail = report.build_batch_report("8", targets_8, fail_results_8)
        self.assertFalse(rep_8_fail["summary"]["passed"])
        self.assertFalse(rep_8_fail["gate"]["passed"])

        rep_30_gate_fail = report.build_batch_report(
            "30",
            targets_30,
            ok_results_30,
            previous_batches=[rep_8_fail],
        )
        # 30 自身汇总通过但因前置 8 失败导致门禁失败 / Batch 30 summary passes while gate fails due to batch 8
        self.assertTrue(rep_30_gate_fail["summary"]["passed"])
        self.assertFalse(rep_30_gate_fail["gate"]["passed"])

        rep_target = report.build_batch_report(
            "target",
            targets_target,
            ok_results_target,
            previous_batches=[rep_8_fail, rep_30_gate_fail],
        )
        self.assertTrue(rep_target["summary"]["passed"])
        self.assertFalse(rep_target["gate"]["passed"])
        self.assertIn("30", rep_target["gate"]["failed_previous_batches"])
        self.assertIn("8", rep_target["gate"]["failed_previous_batches"])

    def test_min_batch_size_enforced_for_standard_stages(self) -> None:
        """批次 8 和 30 未达到目标表下限时门禁必须失败 / Stages 8 and 30 must fail gate when below minimum target counts."""
        targets_1, ok_results_1 = self._make_tables_and_results(1, prefix="S")

        rep_8 = report.build_batch_report("8", targets_1, ok_results_1)
        self.assertTrue(rep_8["summary"]["passed"])
        self.assertFalse(rep_8["gate"]["batch_size_satisfied"])
        self.assertEqual(rep_8["gate"]["min_target_total"], 8)
        self.assertFalse(rep_8["gate"]["passed"])
        self.assertIn("BELOW_MIN_BATCH_SIZE:8:1<8", rep_8["gate"]["blocking_reasons"])

        rep_30 = report.build_batch_report(
            "30",
            targets_1,
            ok_results_1,
            previous_batches=[{"batch_name": "8", "passed": True}],
        )
        self.assertTrue(rep_30["summary"]["passed"])
        self.assertFalse(rep_30["gate"]["batch_size_satisfied"])
        self.assertEqual(rep_30["gate"]["min_target_total"], 30)
        self.assertFalse(rep_30["gate"]["passed"])
        self.assertIn("BELOW_MIN_BATCH_SIZE:30:1<30", rep_30["gate"]["blocking_reasons"])

    def test_validation_errors(self) -> None:
        """非法输入应抛出携带字段与错误码的 ReportValidationError / Invalid inputs raise ReportValidationError with field and code."""
        with self.assertRaises(report.ReportValidationError) as ctx:
            report.build_batch_report("   ", [], [])
        self.assertEqual(ctx.exception.field, "batch_name")
        self.assertEqual(ctx.exception.code, "EMPTY_VALUE")

        with self.assertRaises(report.ReportValidationError) as ctx:
            report.build_batch_report(
                "8",
                [{"db_id": "hgnd", "table_id": "T1"}],
                [{"db_id": "hgnd", "table_id": "T1", "completeness": "done"}],
            )
        self.assertEqual(ctx.exception.code, "INVALID_COMPLETENESS")

        with self.assertRaises(report.ReportValidationError) as ctx:
            report.build_batch_report(
                "8",
                [{"db_id": "hgnd", "table_id": "T1"}],
                [{"db_id": "hgnd", "table_id": "T1", "completeness": "complete", "network_requests": -1}],
            )
        self.assertEqual(ctx.exception.code, "NEGATIVE_VALUE")

        with self.assertRaises(report.ReportValidationError) as ctx:
            report.build_batch_report(
                "8",
                [{"db_id": "hgnd", "table_id": "T1"}],
                [{"db_id": "hgnd", "table_id": "T1", "completeness": "complete", "reused": "yes"}],
            )
        self.assertEqual(ctx.exception.code, "INVALID_TYPE")

        with self.assertRaises(report.ReportValidationError) as ctx:
            report.build_batch_report(
                "8",
                [{"db_id": "hgnd", "table_id": "T1"}],
                [
                    {
                        "db_id": "hgnd",
                        "table_id": "T1",
                        "completeness": "complete",
                        "retried": False,
                        "retry_succeeded": True,
                    }
                ],
            )
        self.assertEqual(ctx.exception.code, "INCONSISTENT_RETRY_STATE")

        with self.assertRaises(report.ReportValidationError) as ctx:
            report.build_batch_report(
                "8",
                [{"db_id": "hgnd", "table_id": "T1"}],
                [
                    {"db_id": "hgnd", "table_id": "T1", "completeness": "complete"},
                    {"db_id": "hgnd", "table_id": "T1", "completeness": "failed"},
                ],
            )
        self.assertEqual(ctx.exception.code, "DUPLICATE_RESULT")

        # 布尔值不能作为非负整数请求数 / Boolean values must not be accepted as integer request counts
        with self.assertRaises(report.ReportValidationError) as ctx:
            report.build_batch_report(
                "8",
                [{"db_id": "hgnd", "table_id": "T1"}],
                [{"db_id": "hgnd", "table_id": "T1", "completeness": "complete", "network_requests": True}],
            )
        self.assertEqual(ctx.exception.code, "INVALID_TYPE")


class TestReportRenderersAndIO(unittest.TestCase):
    """渲染器与原子写入测试集合 / Tests for Markdown/JSON renderers and atomic file writing."""

    def _sample_report(self) -> dict:
        """构造用于渲染测试的代表性报告 / Build a representative report for renderer tests."""
        raw_name = "居民消费价格指数（上年=100） / CPI [prelim]  "
        targets = [
            {"db_id": "hgyd", "table_id": "A010101", "name": raw_name},
            {"db_id": "hgyd", "table_id": "A010102", "name": "工业生产者出厂价格指数"},
        ]
        results = [
            {
                "db_id": "hgyd",
                "table_id": "A010101",
                "version_id": "2026-12-r1",
                "reused": False,
                "network_requests": 3,
                "completeness": "complete",
                "failure_reason": "",
                "retried": True,
                "retry_succeeded": True,
                "unexplained_diff": [],
                "elapsed_ms": 210,
            },
            {
                "db_id": "hgyd",
                "table_id": "A010103",
                "name": "未选中扩展表",
                "version_id": "2026-12-r0",
                "reused": True,
                "network_requests": 0,
                "completeness": "complete",
                "failure_reason": "",
                "retried": False,
                "retry_succeeded": False,
            },
        ]
        return report.build_batch_report(
            "30",
            targets,
            results,
            previous_batches=[{"batch_name": "8", "passed": True}],
            generated_at="2026-12-27T01:02:03+00:00",
        )

    def test_markdown_zh_and_en_preserve_raw_table_names(self) -> None:
        """中英文 Markdown 渲染均原样保留原始表名并包含分母说明 / Both zh and en Markdown preserve raw table names and denominator notes."""
        rep = self._sample_report()
        raw_name = "居民消费价格指数（上年=100） / CPI [prelim]  "

        md_zh = report.render_markdown(rep, lang="zh")
        self.assertIn("# 批次验收报告：30", md_zh)
        self.assertIn(raw_name, md_zh)
        self.assertIn("未通过 (FAIL)", md_zh)
        self.assertIn("MISSING_RESULT", md_zh)
        self.assertIn("分母口径说明", md_zh)
        self.assertIn("未选中扩展表", md_zh)
        self.assertIn("50.00%", md_zh)

        md_en = report.render_markdown(rep, lang="en")
        self.assertIn("# Batch Acceptance Report: 30", md_en)
        self.assertIn(raw_name, md_en)
        self.assertIn("FAIL", md_en)
        self.assertIn("MISSING_RESULT", md_en)
        self.assertIn("Denominator Note", md_en)
        self.assertIn("Excluded Unselected Results", md_en)
        self.assertIn("50.00%", md_en)

        with self.assertRaises(report.ReportValidationError) as ctx:
            report.render_markdown(rep, lang="fr")
        self.assertEqual(ctx.exception.code, "INVALID_LANG")

    def test_json_rendering_is_deterministic_and_utf8(self) -> None:
        """JSON 渲染具备确定性且不转义中文字符 / JSON rendering is deterministic and keeps UTF-8 characters unescaped."""
        rep = self._sample_report()
        json_a = report.render_json(rep)
        json_b = report.render_json(rep)
        self.assertEqual(json_a, json_b)
        self.assertIn("居民消费价格指数（上年=100） / CPI [prelim]  ", json_a)
        parsed = json.loads(json_a)
        self.assertEqual(parsed["summary"]["target_total"], 2)
        self.assertEqual(parsed["summary"]["unknown_count"], 1)
        self.assertFalse(parsed["summary"]["passed"])

    def test_json_bytes_invariant_to_input_order(self) -> None:
        """重排目标表、结果（含未选中表）及前置批次顺序后 JSON 字节完全一致 / Reordering targets, results, and previous batches yields identical JSON bytes."""
        fixed_ts = "2026-12-27T01:02:03+00:00"
        targets_a = [
            {"db_id": "hgyd", "table_id": "A02", "name": "表二"},
            {"db_id": "hgnd", "table_id": "B01", "name": "表一"},
            {"db_id": "hgnd", "table_id": "A01", "name": "表零"},
        ]
        results_a = [
            {"db_id": "hgyd", "table_id": "U02", "name": "未选二", "completeness": "failed"},
            {"db_id": "hgyd", "table_id": "A02", "completeness": "complete"},
            {"db_id": "hgnd", "table_id": "U01", "name": "未选一", "completeness": "complete"},
            {"db_id": "hgnd", "table_id": "A01", "completeness": "unknown"},
        ]
        prev_a = [
            {"batch_name": "zeta", "passed": False},
            {"batch_name": "30", "passed": False},
            {"batch_name": "8", "passed": False},
        ]

        targets_b = list(reversed(targets_a))
        results_b = [results_a[3], results_a[1], results_a[0], results_a[2]]
        prev_b = [prev_a[2], prev_a[0], prev_a[1]]

        rep_a = report.build_batch_report("target", targets_a, results_a, previous_batches=prev_a, generated_at=fixed_ts)
        rep_b = report.build_batch_report("target", targets_b, results_b, previous_batches=prev_b, generated_at=fixed_ts)

        json_a = report.render_json(rep_a).encode("utf-8")
        json_b = report.render_json(rep_b).encode("utf-8")
        self.assertEqual(json_a, json_b)
        self.assertEqual(
            [(r["db_id"], r["table_id"]) for r in rep_a["table_results"]],
            [("hgnd", "A01"), ("hgnd", "B01"), ("hgyd", "A02")],
        )
        self.assertEqual(
            [(r["db_id"], r["table_id"]) for r in rep_a["excluded_unselected_results"]],
            [("hgnd", "U01"), ("hgyd", "U02")],
        )
        self.assertEqual(rep_a["gate"]["failed_previous_batches"], ["8", "30", "zeta"])

    def test_write_report_files_atomic_and_clean(self) -> None:
        """原子写入生成 JSON 与 Markdown 文件且不遗留临时文件 / Atomic writer creates both files and leaves no temp files."""
        rep = self._sample_report()
        with tempfile.TemporaryDirectory() as tmp_dir:
            written = report.write_report_files(rep, tmp_dir, prefix="acceptance_30", lang="en")
            json_path = Path(written["json_path"])
            md_path = Path(written["markdown_path"])
            self.assertTrue(json_path.is_file())
            self.assertTrue(md_path.is_file())
            self.assertEqual(json_path.read_text(encoding="utf-8"), report.render_json(rep))
            self.assertEqual(md_path.read_text(encoding="utf-8"), report.render_markdown(rep, lang="en"))
            self.assertEqual(sorted(p.name for p in Path(tmp_dir).iterdir()), ["acceptance_30.json", "acceptance_30.md"])

    def test_write_report_files_cleans_temp_on_replace_failure(self) -> None:
        """os.replace 失败或 KeyboardInterrupt 时应清理临时文件且保留原有文件 / Failed os.replace or KeyboardInterrupt cleans temp file and preserves existing target."""
        rep = self._sample_report()
        with tempfile.TemporaryDirectory() as tmp_dir:
            existing = Path(tmp_dir) / "keep.json"
            existing.write_text("original", encoding="utf-8")
            with mock.patch.object(os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    report.write_report_files(rep, tmp_dir, prefix="keep", lang="zh")
            self.assertEqual(existing.read_text(encoding="utf-8"), "original")
            self.assertEqual([p.name for p in Path(tmp_dir).iterdir()], ["keep.json"])

            with mock.patch.object(os, "replace", side_effect=KeyboardInterrupt()):
                with self.assertRaises(KeyboardInterrupt):
                    report.write_report_files(rep, tmp_dir, prefix="keep", lang="zh")
            self.assertEqual(existing.read_text(encoding="utf-8"), "original")
            self.assertEqual([p.name for p in Path(tmp_dir).iterdir()], ["keep.json"])

    def test_write_report_files_rejects_unsafe_prefix(self) -> None:
        """拒绝包含路径分隔符或 .. 的前缀 / Reject prefixes containing path separators or '..'."""
        rep = self._sample_report()
        with tempfile.TemporaryDirectory() as tmp_dir:
            for bad_prefix in ("../escape", "sub/name", "a\\b", "."):
                with self.assertRaises(report.ReportValidationError) as ctx:
                    report.write_report_files(rep, tmp_dir, prefix=bad_prefix)
                self.assertEqual(ctx.exception.code, "INVALID_PREFIX")


if __name__ == "__main__":
    unittest.main()
