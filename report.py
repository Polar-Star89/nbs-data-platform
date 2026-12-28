"""批次验收报告生成器 / Batch Acceptance Report Generator (A17).

本模块提供纯 Python 标准库实现的批次验收报告构建、校验、渲染（Markdown 与 JSON）
以及原子落盘能力。仅针对调用方显式选中的目标表计算分母与验收指标，严禁将
``unknown`` 或缺失结果计为完成，并支持 ``8 -> 30 -> target`` 逐级放大门禁校验。

This module provides pure Python standard-library utilities to validate inputs,
build batch acceptance reports, render Markdown and deterministic JSON outputs,
and write report files atomically. Only explicitly selected target tables enter
the denominator; ``unknown`` or missing results are never counted as complete,
and optional ``8 -> 30 -> target`` escalation gate checks are supported.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

# 报告结构版本号 / Report schema version
SCHEMA_VERSION = "1.0"
# 保存的表里没有的格子：早期网站没提供、已停更或超出声明范围、应有但缺失
# cells that are not in the saved table: before the website begins, outside the declared range, or missing
NOT_THERE = ("not_offered_cells", "outside_cells", "missing_cells")

# 合法的完整性状态枚举 / Allowed completeness states
VALID_COMPLETENESS: Tuple[str, ...] = (
    "complete",
    "incomplete",
    "unknown",
    "failed",
)

# 合法的 Markdown 输出语言 / Allowed Markdown rendering languages
VALID_LANGS: Tuple[str, ...] = ("zh", "en")

# 逐级放大验收的标准批次顺序 / Standard batch escalation gate order
ESCALATION_ORDER: Tuple[str, ...] = ("8", "30", "target")

# 递进门禁各标准阶段的目标表数量下限 / Minimum target table counts for standard escalation stages
MIN_BATCH_TARGETS: Dict[str, int] = {
    "8": 8,
    "30": 30,
}

# 目标表缺失结果时的默认失败原因码 / Default failure reason code for missing target result
MISSING_RESULT_REASON = "MISSING_RESULT"

# 文件名前缀非法字符过滤正则 / Regex matching disallowed filename prefix characters
_UNSAFE_PREFIX_RE = re.compile(r"[^A-Za-z0-9._-]+")

# 必要报告顶层字段 / Required top-level keys for rendering an existing report dict
_REQUIRED_REPORT_KEYS: Tuple[str, ...] = (
    "batch_name",
    "summary",
    "table_results",
    "excluded_unselected_results",
    "gate",
)


class ReportValidationError(ValueError):
    """报告输入或结构校验异常 / Report input or structure validation error.

    继承自 ``ValueError``，同时携带 ``field``、``code`` 与 ``message`` 字段，
    便于调用方按字段与错误码精确处理异常。

    Inherits from ``ValueError`` and exposes ``field``, ``code``, and ``message``
    attributes so callers can handle validation failures deterministically.
    """

    def __init__(self, field: str, code: str, message: str) -> None:
        """初始化校验异常对象 / Initialize the validation error object."""
        self.field = field
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {field}: {message}")


def _require_non_empty_str(value: Any, field: str, *, strip: bool = True) -> str:
    """校验非空字符串并返回 / Validate and return a non-empty string."""
    if not isinstance(value, str):
        raise ReportValidationError(
            field=field,
            code="INVALID_TYPE",
            message="must be a string / 必须是字符串",
        )
    if value.strip() == "":
        raise ReportValidationError(
            field=field,
            code="EMPTY_VALUE",
            message="must not be empty or whitespace / 不能为空或纯空白",
        )
    return value.strip() if strip else value


def _optional_str(value: Any, field: str, *, preserve_raw: bool = False) -> str:
    """校验可选字符串并返回 / Validate and return an optional string."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ReportValidationError(
            field=field,
            code="INVALID_TYPE",
            message="must be a string or None / 必须是字符串或 None",
        )
    # 表名等展示字段原样保留 / Preserve display fields such as raw table names verbatim
    return value if preserve_raw else value.strip()


def _optional_nullable_str(value: Any, field: str) -> Optional[str]:
    """校验可为空的可选字符串 / Validate an optional nullable string value."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ReportValidationError(
            field=field,
            code="INVALID_TYPE",
            message="must be a string or None / 必须是字符串或 None",
        )
    return value


def _require_bool(value: Any, field: str) -> bool:
    """校验严格布尔类型 / Validate a strict boolean value."""
    if not isinstance(value, bool):
        raise ReportValidationError(
            field=field,
            code="INVALID_TYPE",
            message="must be a bool / 必须是布尔值 bool",
        )
    return value


def _require_non_negative_int(value: Any, field: str) -> int:
    """校验非负整数（排除布尔值） / Validate a non-negative integer excluding bool."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReportValidationError(
            field=field,
            code="INVALID_TYPE",
            message="must be an integer (not bool) / 必须是整数（不能是布尔值）",
        )
    if value < 0:
        raise ReportValidationError(
            field=field,
            code="NEGATIVE_VALUE",
            message="must be >= 0 / 必须大于或等于 0",
        )
    return value


def _require_sequence(value: Any, field: str) -> Sequence[Any]:
    """校验列表或元组等序列输入（排除字符串与字典） / Validate a sequence excluding strings and mappings."""
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Sequence):
        raise ReportValidationError(
            field=field,
            code="INVALID_TYPE",
            message="must be a list or sequence of entries / 必须是列表或序列",
        )
    return value


def _normalize_unexplained_diff(value: Any, field: str) -> List[str]:
    """规范化未解释差异字段为字符串列表 / Normalize unexplained_diff into a list of strings."""
    if value is None:
        return []
    if isinstance(value, str):
        # 仅当包含非空白内容时保留原始差异文本 / Keep raw diff text only when non-blank
        return [value] if value.strip() != "" else []
    if isinstance(value, (list, tuple)):
        diffs: List[str] = []
        for idx, item in enumerate(value):
            if not isinstance(item, str):
                raise ReportValidationError(
                    field=f"{field}[{idx}]",
                    code="INVALID_TYPE",
                    message="diff item must be a string / 差异项必须是字符串",
                )
            if item.strip() != "":
                diffs.append(item)
        return diffs
    raise ReportValidationError(
        field=field,
        code="INVALID_TYPE",
        message="must be a string, list of strings, or None / 必须是字符串、字符串列表或 None",
    )


def _normalize_target_tables(
    target_tables: Sequence[Mapping[str, Any]],
) -> Tuple[List[Dict[str, str]], int]:
    """校验并按 ``(db_id, table_id)`` 去重目标表 / Validate and deduplicate target tables by key."""
    seq = _require_sequence(target_tables, "target_tables")
    deduped: Dict[Tuple[str, str], Dict[str, str]] = {}
    duplicate_count = 0

    for idx, entry in enumerate(seq):
        prefix = f"target_tables[{idx}]"
        if not isinstance(entry, Mapping):
            raise ReportValidationError(
                field=prefix,
                code="INVALID_TYPE",
                message="target entry must be a mapping / 目标表条目必须是字典映射",
            )
        db_id = _require_non_empty_str(entry.get("db_id"), f"{prefix}.db_id")
        table_id = _require_non_empty_str(entry.get("table_id"), f"{prefix}.table_id")
        raw_name = _optional_str(entry.get("name"), f"{prefix}.name", preserve_raw=True)
        key = (db_id, table_id)

        if key in deduped:
            duplicate_count += 1
            # 若首次条目缺少表名则补充后续非空表名 / Backfill name only if first entry lacked one
            if deduped[key]["name"] == "" and raw_name != "":
                deduped[key]["name"] = raw_name
            continue

        deduped[key] = {
            "db_id": db_id,
            "table_id": table_id,
            "name": raw_name,
        }

    return list(deduped.values()), duplicate_count


def _normalize_result_entry(entry: Any, idx: int) -> Dict[str, Any]:
    """校验并规范化单条表执行结果 / Validate and normalize a single table execution result."""
    prefix = f"results[{idx}]"
    if not isinstance(entry, Mapping):
        raise ReportValidationError(
            field=prefix,
            code="INVALID_TYPE",
            message="result entry must be a mapping / 结果条目必须是字典映射",
        )

    db_id = _require_non_empty_str(entry.get("db_id"), f"{prefix}.db_id")
    table_id = _require_non_empty_str(entry.get("table_id"), f"{prefix}.table_id")
    raw_name = _optional_str(entry.get("name"), f"{prefix}.name", preserve_raw=True)
    version_id = _optional_nullable_str(entry.get("version_id"), f"{prefix}.version_id")

    reused = _require_bool(entry.get("reused", False), f"{prefix}.reused")
    network_requests = _require_non_negative_int(
        entry.get("network_requests", 0),
        f"{prefix}.network_requests",
    )

    completeness = entry.get("completeness")
    if not isinstance(completeness, str) or completeness not in VALID_COMPLETENESS:
        raise ReportValidationError(
            field=f"{prefix}.completeness",
            code="INVALID_COMPLETENESS",
            message=(
                f"must be one of {VALID_COMPLETENESS} / "
                f"必须是 {VALID_COMPLETENESS} 之一"
            ),
        )

    failure_reason = _optional_str(
        entry.get("failure_reason"),
        f"{prefix}.failure_reason",
        preserve_raw=True,
    )
    retried = _require_bool(entry.get("retried", False), f"{prefix}.retried")
    retry_succeeded = _require_bool(
        entry.get("retry_succeeded", False),
        f"{prefix}.retry_succeeded",
    )
    if retry_succeeded and not retried:
        raise ReportValidationError(
            field=f"{prefix}.retry_succeeded",
            code="INCONSISTENT_RETRY_STATE",
            message=(
                "retry_succeeded cannot be True when retried is False / "
                "当 retried 为 False 时 retry_succeeded 不能为 True"
            ),
        )

    unexplained_diff = _normalize_unexplained_diff(
        entry.get("unexplained_diff"),
        f"{prefix}.unexplained_diff",
    )

    value_revisions = _normalize_unexplained_diff(
        entry.get("value_revisions"),
        f"{prefix}.value_revisions",
    )

    accepted_losses = _normalize_unexplained_diff(
        entry.get("accepted_losses"),
        f"{prefix}.accepted_losses",
    )

    accepted_blank_losses = _normalize_unexplained_diff(
        entry.get("accepted_blank_losses"),
        f"{prefix}.accepted_blank_losses",
    )
    accepted_records = _normalize_unexplained_diff(
        entry.get("accepted_records"),
        f"{prefix}.accepted_records",
    )

    elapsed_ms_raw = entry.get("elapsed_ms")
    elapsed_ms = (
        None
        if elapsed_ms_raw is None
        else _require_non_negative_int(elapsed_ms_raw, f"{prefix}.elapsed_ms")
    )

    # 保存的表里没有的格子分三种，旧报告没有后两种 / three kinds of cells that are not there, old reports only have the first
    not_there = {key: _require_non_negative_int(entry.get(key, 0), f"{prefix}.{key}") for key in NOT_THERE}

    return {
        "db_id": db_id,
        "table_id": table_id,
        "name": raw_name,
        "version_id": version_id,
        "reused": reused,
        "network_requests": network_requests,
        "completeness": completeness,
        "failure_reason": failure_reason,
        "retried": retried,
        "retry_succeeded": retry_succeeded,
        "unexplained_diff": unexplained_diff,
        "value_revisions": value_revisions,
        "accepted_losses": accepted_losses,
        "accepted_blank_losses": accepted_blank_losses,
        "accepted_records": accepted_records,
        **not_there,
        "elapsed_ms": elapsed_ms,
        "result_present": True,
    }


def _build_missing_result_row(target: Mapping[str, str]) -> Dict[str, Any]:
    """为缺失执行结果的目标表生成 unknown 记录 / Build an unknown row for a target missing from results."""
    return {
        "db_id": target["db_id"],
        "table_id": target["table_id"],
        "name": target["name"],
        "version_id": None,
        "reused": False,
        "network_requests": 0,
        "completeness": "unknown",
        "failure_reason": MISSING_RESULT_REASON,
        "retried": False,
        "retry_succeeded": False,
        "unexplained_diff": [],
        "value_revisions": [],
        "accepted_losses": [],
        "accepted_blank_losses": [],
        "accepted_records": [],
        **dict.fromkeys(NOT_THERE, 0),
        "elapsed_ms": None,
        "result_present": False,
    }


def _stage_sort_key(batch_name: str) -> Tuple[int, int, str]:
    """生成批次名称的确定性排序键（标准阶段优先） / Build a deterministic sort key favoring ESCALATION_ORDER stages."""
    if batch_name in ESCALATION_ORDER:
        return (0, ESCALATION_ORDER.index(batch_name), batch_name)
    return (1, 0, batch_name)


def _resolve_previous_batch_passed(item: Mapping[str, Any], prefix: str) -> bool:
    """汇总前置批次中所有存在的 passed 标志并取逻辑与 / AND all present passed flags from a previous batch entry."""
    flags: List[bool] = []

    # 校验并收集 summary.passed、gate.passed 与顶层 passed，防止忽略门禁失败 / Collect summary.passed, gate.passed, and top-level passed so gate failures are never ignored
    if "summary" in item and isinstance(item["summary"], Mapping) and "passed" in item["summary"]:
        flags.append(_require_bool(item["summary"]["passed"], f"{prefix}.summary.passed"))
    if "gate" in item and isinstance(item["gate"], Mapping) and "passed" in item["gate"]:
        flags.append(_require_bool(item["gate"]["passed"], f"{prefix}.gate.passed"))
    if "passed" in item:
        flags.append(_require_bool(item["passed"], f"{prefix}.passed"))

    if not flags:
        raise ReportValidationError(
            field=prefix,
            code="MISSING_PASSED_FLAG",
            message=(
                "previous batch must contain 'passed', 'summary.passed', or 'gate.passed' / "
                "前置批次必须包含 'passed'、'summary.passed' 或 'gate.passed'"
            ),
        )

    return all(flags)


def _evaluate_escalation_gate(
    batch_name: str,
    batch_passed: bool,
    target_total: int,
    previous_batches: Optional[Sequence[Mapping[str, Any]]],
    batch_blocking_reasons: List[str],
) -> Dict[str, Any]:
    """评估批次验收、批次数下限及可选的逐级放大门禁 / Evaluate batch gate, minimum batch size, and optional escalation checks."""
    blocking_reasons = list(batch_blocking_reasons)

    # 校验标准递进阶段的最小目标表数量下限 / Enforce minimum target count for standard escalation stages
    min_target_total = MIN_BATCH_TARGETS.get(batch_name)
    batch_size_satisfied = (
        True if min_target_total is None else target_total >= min_target_total
    )
    if not batch_size_satisfied:
        blocking_reasons.append(
            f"BELOW_MIN_BATCH_SIZE:{batch_name}:{target_total}<{min_target_total}"
        )

    if previous_batches is None:
        return {
            "enforced": False,
            "escalation_order": list(ESCALATION_ORDER),
            "min_target_total": min_target_total,
            "batch_size_satisfied": batch_size_satisfied,
            "required_previous_batches": [],
            "previous_batches": [],
            "missing_previous_batches": [],
            "failed_previous_batches": [],
            "escalation_passed": True,
            "passed": batch_passed and batch_size_satisfied,
            "blocking_reasons": sorted(set(blocking_reasons)),
        }

    seq = _require_sequence(previous_batches, "previous_batches")
    normalized_prev: List[Dict[str, Any]] = []
    seen_prev: Dict[str, bool] = {}

    for idx, item in enumerate(seq):
        prefix = f"previous_batches[{idx}]"
        if not isinstance(item, Mapping):
            raise ReportValidationError(
                field=prefix,
                code="INVALID_TYPE",
                message="previous batch item must be a mapping / 前置批次条目必须是字典映射",
            )
        prev_name = _require_non_empty_str(item.get("batch_name"), f"{prefix}.batch_name")
        if prev_name in seen_prev:
            raise ReportValidationError(
                field=f"{prefix}.batch_name",
                code="DUPLICATE_PREVIOUS_BATCH",
                message=(
                    f"duplicate previous batch entry '{prev_name}' / "
                    f"前置批次 '{prev_name}' 重复"
                ),
            )

        prev_passed = _resolve_previous_batch_passed(item, prefix)
        seen_prev[prev_name] = prev_passed
        normalized_prev.append({"batch_name": prev_name, "passed": prev_passed})

    # 若当前批次属于 8 -> 30 -> target 链条，要求前置阶段全部存在且通过 / Enforce required predecessors in standard escalation order
    if batch_name in ESCALATION_ORDER:
        stage_index = ESCALATION_ORDER.index(batch_name)
        required_prev = list(ESCALATION_ORDER[:stage_index])
    else:
        required_prev = []

    # 对前置批次列表与阻塞原因做确定性排序 / Sort predecessor lists and blocking reasons deterministically
    normalized_prev.sort(key=lambda entry: _stage_sort_key(entry["batch_name"]))
    missing_prev = sorted(
        (name for name in required_prev if name not in seen_prev),
        key=_stage_sort_key,
    )
    failed_prev = sorted(
        (entry["batch_name"] for entry in normalized_prev if not entry["passed"]),
        key=_stage_sort_key,
    )

    for name in missing_prev:
        blocking_reasons.append(f"MISSING_PREVIOUS_BATCH:{name}")
    for name in failed_prev:
        blocking_reasons.append(f"PREVIOUS_BATCH_FAILED:{name}")

    escalation_passed = len(missing_prev) == 0 and len(failed_prev) == 0
    return {
        "enforced": True,
        "escalation_order": list(ESCALATION_ORDER),
        "min_target_total": min_target_total,
        "batch_size_satisfied": batch_size_satisfied,
        "required_previous_batches": required_prev,
        "previous_batches": normalized_prev,
        "missing_previous_batches": missing_prev,
        "failed_previous_batches": failed_prev,
        "escalation_passed": escalation_passed,
        "passed": batch_passed and batch_size_satisfied and escalation_passed,
        "blocking_reasons": sorted(set(blocking_reasons)),
    }


def _collect_batch_blocking_reasons(summary: Mapping[str, Any]) -> List[str]:
    """根据汇总指标生成本批次阻塞原因码列表 / Collect blocking reason codes from batch summary metrics."""
    reasons: List[str] = []
    if summary["target_total"] == 0:
        reasons.append("EMPTY_TARGET_SET")
    if summary["incomplete_count"] > 0:
        reasons.append("HAS_INCOMPLETE_TABLES")
    if summary["unknown_count"] > 0:
        reasons.append("HAS_UNKNOWN_TABLES")
    if summary["failed_count"] > 0:
        reasons.append("HAS_FAILED_TABLES")
    if summary["unexplained_diff_count"] > 0:
        reasons.append("HAS_UNEXPLAINED_DIFF")
    return reasons


def build_batch_report(
    batch_name: str,
    target_tables: Sequence[Mapping[str, Any]],
    results: Sequence[Mapping[str, Any]],
    *,
    previous_batches: Optional[Sequence[Mapping[str, Any]]] = None,
    required_databases: Optional[Sequence[str]] = None,
    generated_at: Optional[str] = None,
) -> Dict[str, Any]:
    """构建批次验收报告字典 / Build a structured batch acceptance report dictionary.

    规则说明 / Key rules:
    - 仅以按 ``(db_id, table_id)`` 去重后的 ``target_tables`` 作为分母。
      Only ``target_tables`` deduplicated by ``(db_id, table_id)`` form the denominator.
    - 未选中的表结果不会进入分母，而是单独记录在 ``excluded_unselected_results``。
      Results for unselected tables are excluded from the denominator and listed in ``excluded_unselected_results``.
    - 缺失执行结果的目标表显式记为 ``completeness="unknown"``、``failure_reason="MISSING_RESULT"``。
      Target tables missing from ``results`` are recorded as ``completeness="unknown"`` with ``failure_reason="MISSING_RESULT"``.
    - ``unknown`` 与未解释差异 ``unexplained_diff`` 绝不会被计为成功或通过。
      ``unknown`` statuses and ``unexplained_diff`` entries never count as complete or passing.
    """
    clean_batch_name = _require_non_empty_str(batch_name, "batch_name")
    deduped_targets, duplicate_target_count = _normalize_target_tables(target_tables)
    raw_results = _require_sequence(results, "results")

    if generated_at is None:
        timestamp = datetime.now(timezone.utc).isoformat()
    else:
        timestamp = _require_non_empty_str(generated_at, "generated_at")

    target_key_set = {(t["db_id"], t["table_id"]) for t in deduped_targets}
    results_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    excluded_unselected: List[Dict[str, Any]] = []

    for idx, entry in enumerate(raw_results):
        normalized = _normalize_result_entry(entry, idx)
        key = (normalized["db_id"], normalized["table_id"])
        if key in results_by_key:
            raise ReportValidationError(
                field=f"results[{idx}]",
                code="DUPLICATE_RESULT",
                message=(
                    f"duplicate result for table ({key[0]}, {key[1]}) / "
                    f"表 ({key[0]}, {key[1]}) 存在重复结果记录"
                ),
            )
        results_by_key[key] = normalized

    table_results: List[Dict[str, Any]] = []
    for target in deduped_targets:
        key = (target["db_id"], target["table_id"])
        if key in results_by_key:
            row = dict(results_by_key[key])
            # 优先保留目标表定义中的原始表名 / Prefer raw table name from target_tables verbatim
            if target["name"] != "":
                row["name"] = target["name"]
            table_results.append(row)
        else:
            table_results.append(_build_missing_result_row(target))

    # 收集未选中表的结果，不计入分母与汇总指标 / Collect unselected table results outside denominator and KPIs
    for key, row in results_by_key.items():
        if key not in target_key_set:
            excluded_unselected.append(row)

    # 按 (db_id, table_id) 确定性排序，避免输入顺序影响报告输出 / Sort canonically by (db_id, table_id) for deterministic output
    table_results.sort(key=lambda row: (row["db_id"], row["table_id"]))
    excluded_unselected.sort(key=lambda row: (row["db_id"], row["table_id"]))

    target_total = len(table_results)
    complete_count = sum(1 for r in table_results if r["completeness"] == "complete")
    incomplete_count = sum(1 for r in table_results if r["completeness"] == "incomplete")
    unknown_count = sum(1 for r in table_results if r["completeness"] == "unknown")
    failed_count = sum(1 for r in table_results if r["completeness"] == "failed")
    reused_count = sum(1 for r in table_results if r["reused"])
    network_table_count = sum(1 for r in table_results if r["network_requests"] > 0)
    total_network_requests = sum(r["network_requests"] for r in table_results)
    retried_count = sum(1 for r in table_results if r["retried"])
    retry_succeeded_count = sum(1 for r in table_results if r["retry_succeeded"])
    unexplained_diff_count = sum(1 for r in table_results if len(r["unexplained_diff"]) > 0)
    unexplained_diff_item_count = sum(len(r["unexplained_diff"]) for r in table_results)
    missing_result_count = sum(1 for r in table_results if not r["result_present"])

    coverage_rate: Optional[float] = (
        complete_count / target_total if target_total > 0 else None
    )

    # 严格验收通过条件：目标非空、全部 complete、无任何异常与未解释差异 / Strict pass rule requiring all targets complete and zero unexplained diffs
    passed = (
        target_total > 0
        and complete_count == target_total
        and incomplete_count == 0
        and unknown_count == 0
        and failed_count == 0
        and unexplained_diff_count == 0
    )

    summary: Dict[str, Any] = {
        "target_total": target_total,
        "complete_count": complete_count,
        "incomplete_count": incomplete_count,
        "unknown_count": unknown_count,
        "failed_count": failed_count,
        "missing_result_count": missing_result_count,
        "reused_count": reused_count,
        "network_table_count": network_table_count,
        "total_network_requests": total_network_requests,
        "retried_count": retried_count,
        "retry_succeeded_count": retry_succeeded_count,
        "unexplained_diff_count": unexplained_diff_count,
        "unexplained_diff_item_count": unexplained_diff_item_count,
        # 网站把数值改成了另一个数值，只列出，不影响是否通过 / numbers that the website corrected, listed only, they never block
        "value_revision_table_count": sum(1 for r in table_results if r["value_revisions"]),
        "value_revision_count": sum(len(r["value_revisions"]) for r in table_results),
        # 用户看过清单后接受的缺失，单独列出，不影响完整性结论 / losses that the user accepted, listed apart, they do not change the completeness
        "accepted_loss_table_count": sum(1 for r in table_results if r["accepted_losses"]),
        "accepted_loss_count": sum(len(r["accepted_losses"]) for r in table_results),
        # 原本就没有数值的格子消失，不算丢数值，但要写明 / cells without a value that are gone: no value is lost, but it is said
        "accepted_blank_loss_count": sum(len(r["accepted_blank_losses"]) for r in table_results),
        # 比网站最早的期间还早的格子，单独列出，不算数值也不算空值 / cells before the first period of the website, listed apart from values and blanks
        "not_offered_table_count": sum(1 for r in table_results if r["not_offered_cells"] > 0),
        "not_offered_cell_count": sum(r["not_offered_cells"] for r in table_results),
        # 已停更或超出声明范围，也有解释 / outside the range that the website declares, this is explained too
        "outside_table_count": sum(1 for r in table_results if r["outside_cells"] > 0),
        "outside_cell_count": sum(r["outside_cells"] for r in table_results),
        # 应有但缺失，这样的表不会是 complete / these should be there, such a table is never complete
        "missing_table_count": sum(1 for r in table_results if r["missing_cells"] > 0),
        "missing_cell_count": sum(r["missing_cells"] for r in table_results),
        "excluded_unselected_count": len(excluded_unselected),
        "duplicate_target_count": duplicate_target_count,
        "coverage_rate": coverage_rate,
        "passed": passed,
    }

    batch_blocking_reasons = _collect_batch_blocking_reasons(summary)
    # 必须覆盖的库缺了几个，就不能通过 / the batch cannot pass while a required database has no table in it
    missing_databases = sorted(set(required_databases or ()) - {t["db_id"] for t in deduped_targets})
    if missing_databases:
        batch_blocking_reasons.append(f"MISSING_DATABASES:{','.join(missing_databases)}")
        summary["passed"] = passed = False
    gate = _evaluate_escalation_gate(
        batch_name=clean_batch_name,
        batch_passed=passed,
        target_total=target_total,
        previous_batches=previous_batches,
        batch_blocking_reasons=batch_blocking_reasons,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "batch_name": clean_batch_name,
        "generated_at": timestamp,
        "summary": summary,
        "gate": gate,
        "denominator_note": {
            "rule": "selected_target_tables_only",
            "deduplicated_by": ["db_id", "table_id"],
            "target_total": target_total,
            "excluded_unselected_count": len(excluded_unselected),
            "unknown_counted_as_complete": False,
        },
        "table_results": table_results,
        "excluded_unselected_results": excluded_unselected,
    }


def _validate_report_mapping(report: Any) -> Mapping[str, Any]:
    """校验传入的报告对象包含必要顶层字段 / Validate that report mapping contains required top-level keys."""
    if not isinstance(report, Mapping):
        raise ReportValidationError(
            field="report",
            code="INVALID_TYPE",
            message="report must be a mapping / 报告对象必须是字典映射",
        )
    missing = [key for key in _REQUIRED_REPORT_KEYS if key not in report]
    if missing:
        raise ReportValidationError(
            field="report",
            code="MISSING_REPORT_KEY",
            message=f"missing required keys: {missing} / 缺少必要字段: {missing}",
        )
    return report


def _escape_md_cell(value: Any) -> str:
    """转义 Markdown 表格单元格中的换行与竖线以保持结构安全 / Escape newlines and pipes in Markdown table cells."""
    if value is None or value == "":
        return "-"
    text = str(value)
    # 绝不 trim 或改写正常表名字符，仅处理破坏表格结构的换行与竖线 / Never trim or alter normal name text; only escape structural delimiters
    return text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def _format_coverage(coverage_rate: Optional[float], lang: str) -> str:
    """格式化覆盖率展示文本 / Format coverage rate text for display."""
    if coverage_rate is None:
        return "N/A（分母为 0）" if lang == "zh" else "N/A (denominator is 0)"
    return f"{coverage_rate * 100:.2f}%"


def _format_bool_label(value: bool, lang: str) -> str:
    """格式化布尔标签文本 / Format a boolean value label in the requested language."""
    if lang == "zh":
        return "是" if value else "否"
    return "yes" if value else "no"


def _format_gate_verdict(passed: bool, lang: str) -> str:
    """格式化门禁结论文本 / Format the gate pass or fail verdict text."""
    if lang == "zh":
        return "通过 (PASS)" if passed else "未通过 (FAIL)"
    return "PASS" if passed else "FAIL"


def _format_diff_cell(diffs: Sequence[str]) -> str:
    """单元格只写有几处，明细另列在表格下面 / The cell only says how many, the details are listed below the table."""
    return str(len(diffs)) if diffs else "-"


def _format_diff_details(table_results: Sequence[Mapping[str, Any]], lang: str) -> List[str]:
    """逐表列出未解释差异、数值修订和用户接受的缺失 / List every unexplained diff, value revision and accepted loss, table by table."""
    lines: List[str] = []
    for field, zh, en in (
        ("unexplained_diff", "未解释差异明细", "Unexplained Diff Details"),
        ("value_revisions", "数值修订（网站改了数值，不影响是否通过）", "Value Revisions (corrected by the website, they do not block)"),
        ("accepted_losses", "用户接受的缺失：有数值的格子（看过清单后换上了新版本，不影响是否通过，也不代表完整）",
         "Losses Accepted by the User: Values (the list was seen before the new version was used; they do not block, and do not mean complete)"),
        ("accepted_blank_losses", "用户接受的缺失：原本就没有数值的格子（不算丢数值）", "Losses Accepted by the User: Cells Without a Value (no value is lost)"),
        ("accepted_records", "用户的接受记录", "What the User Accepted, and When"),
    ):
        lines.extend(["", f"## {zh if lang == 'zh' else en}", ""])
        rows = [row for row in table_results if row.get(field)]
        if not rows:
            lines.append("没有。" if lang == "zh" else "None.")
        for row in rows:
            lines.append(f"- {_escape_md_cell(row['name'])} ({row['db_id']}:{row['table_id']})")
            lines.extend(f"  - {_escape_md_cell(item)}" for item in row[field])
    return lines


def render_markdown(report: Mapping[str, Any], lang: str = "zh") -> str:
    """将批次验收报告渲染为 Markdown 文本 / Render a batch acceptance report as Markdown."""
    data = _validate_report_mapping(report)
    if not isinstance(lang, str) or lang not in VALID_LANGS:
        raise ReportValidationError(
            field="lang",
            code="INVALID_LANG",
            message=f"lang must be one of {VALID_LANGS} / lang 必须是 {VALID_LANGS} 之一",
        )

    batch_name = str(data["batch_name"])
    generated_at = str(data.get("generated_at", ""))
    summary = data["summary"]
    gate = data["gate"]
    table_results = data["table_results"]
    excluded_results = data["excluded_unselected_results"]

    batch_passed = bool(summary["passed"])
    gate_passed = bool(gate["passed"])
    escalation_enforced = bool(gate.get("enforced", False))
    blocking_reasons = list(gate.get("blocking_reasons", []))

    lines: List[str] = []

    if lang == "zh":
        lines.append(f"# 批次验收报告：{batch_name}")
        lines.append("")
        if generated_at:
            lines.append(f"- 生成时间：`{generated_at}`")
        lines.append(f"- 本批次结论：**{_format_gate_verdict(batch_passed, lang)}**")
        lines.append(f"- 总体门禁结论：**{_format_gate_verdict(gate_passed, lang)}**")
        if escalation_enforced:
            esc_verdict = _format_gate_verdict(bool(gate.get("escalation_passed", False)), lang)
            lines.append(f"- 逐级放大门禁（8 -> 30 -> target）：**{esc_verdict}**")
            req_prev = gate.get("required_previous_batches", [])
            missing_prev = gate.get("missing_previous_batches", [])
            failed_prev = gate.get("failed_previous_batches", [])
            lines.append(f"  - 必需前置批次：{', '.join(req_prev) if req_prev else '无'}")
            lines.append(f"  - 缺失前置批次：{', '.join(missing_prev) if missing_prev else '无'}")
            lines.append(f"  - 未通过前置批次：{', '.join(failed_prev) if failed_prev else '无'}")
        if blocking_reasons:
            lines.append(f"- 阻塞原因：`{', '.join(blocking_reasons)}`")
        lines.append("")
        lines.append("## 分母口径说明")
        lines.append("")
        lines.append(
            f"本次统计仅以按 `(db_id, table_id)` 去重后的选中目标表（共 **{summary['target_total']}** 张）作为分母。"
            f"未选中表的执行结果不进入分母，单独列于下方（共 **{summary['excluded_unselected_count']}** 条）。"
            f"`unknown` 与缺失结果（`MISSING_RESULT`）绝不计为完成。"
        )
        lines.append("")
        lines.append("## 汇总指标")
        lines.append("")
        lines.append("| 指标 | 数值 |")
        lines.append("| --- | ---: |")
        kpi_rows = [
            ("目标表总数 (`target_total`)", summary["target_total"]),
            ("完整完成 (`complete_count`)", summary["complete_count"]),
            ("不完整 (`incomplete_count`)", summary["incomplete_count"]),
            ("未知 (`unknown_count`)", summary["unknown_count"]),
            ("失败 (`failed_count`)", summary["failed_count"]),
            ("缺失结果 (`missing_result_count`)", summary.get("missing_result_count", 0)),
            ("复用表数 (`reused_count`)", summary["reused_count"]),
            ("产生网络请求表数 (`network_table_count`)", summary["network_table_count"]),
            ("网络请求总数 (`total_network_requests`)", summary["total_network_requests"]),
            ("重试表数 (`retried_count`)", summary["retried_count"]),
            ("重试成功表数 (`retry_succeeded_count`)", summary.get("retry_succeeded_count", 0)),
            ("含未解释差异表数 (`unexplained_diff_count`)", summary["unexplained_diff_count"]),
            ("数值修订处数 (`value_revision_count`)", summary.get("value_revision_count", 0)),
            ("用户接受的缺失，有数值的格子 (`accepted_loss_count`)", summary.get("accepted_loss_count", 0)),
            ("用户接受的缺失，原本没有数值的格子 (`accepted_blank_loss_count`)", summary.get("accepted_blank_loss_count", 0)),
            ("网站没有提供更早期间的表数 (`not_offered_table_count`)", summary.get("not_offered_table_count", 0)),
            ("网站没有提供的更早格子数 (`not_offered_cell_count`)", summary.get("not_offered_cell_count", 0)),
            ("已停更或超出声明范围的格子数 (`outside_cell_count`)", summary.get("outside_cell_count", 0)),
            ("应有但缺失的格子数 (`missing_cell_count`)", summary.get("missing_cell_count", 0)),
            ("已排除未选中结果 (`excluded_unselected_count`)", summary["excluded_unselected_count"]),
            ("覆盖率 (`coverage_rate`)", _format_coverage(summary["coverage_rate"], lang)),
            ("本批次通过 (`passed`)", _format_gate_verdict(batch_passed, lang)),
        ]
        for label, value in kpi_rows:
            lines.append(f"| {label} | {value} |")

        lines.append("")
        lines.append("## 目标表明细")
        lines.append("")
        lines.append("| 数据库 | 表ID | 原始表名 | 版本 | 复用 | 网络请求数 | 完整性 | 原因与说明 | 网站没有提供的格子 | 已停更或超出声明范围的格子 | 应有但缺失的格子 | 重试 | 未解释差异 | 耗时(ms) |")
        lines.append("| --- | --- | --- | --- | --- | ---: | --- | --- | ---: | ---: | ---: | --- | --- | ---: |")
        if not table_results:
            lines.append("| - | - | - | - | - | - | - | - | - | - | - | - | - | - |")
        else:
            for row in table_results:
                retry_text = _format_bool_label(bool(row["retried"]), lang)
                if row["retried"]:
                    retry_text += "（成功）" if row["retry_succeeded"] else "（失败）"
                elapsed_text = "-" if row["elapsed_ms"] is None else str(row["elapsed_ms"])
                lines.append(
                    "| {db_id} | {table_id} | {name} | {version} | {reused} | {reqs} | {comp} | {reason} | {early} | {outside} | {missing} | {retry} | {diff} | {elapsed} |".format(
                        db_id=_escape_md_cell(row["db_id"]),
                        table_id=_escape_md_cell(row["table_id"]),
                        name=_escape_md_cell(row["name"]),
                        version=_escape_md_cell(row["version_id"]),
                        reused=_format_bool_label(bool(row["reused"]), lang),
                        reqs=row["network_requests"],
                        comp=_escape_md_cell(row["completeness"]),
                        reason=_escape_md_cell(row["failure_reason"]),
                        early=row.get("not_offered_cells", 0),
                        outside=row.get("outside_cells", 0),
                        missing=row.get("missing_cells", 0),
                        retry=retry_text,
                        diff=_format_diff_cell(row["unexplained_diff"]),
                        elapsed=elapsed_text,
                    )
                )

        lines.extend(_format_diff_details(table_results, lang))

        lines.append("")
        lines.append("## 已排除的未选中表结果")
        lines.append("")
        if not excluded_results:
            lines.append("无未选中表结果。")
        else:
            lines.append("| 数据库 | 表ID | 原始表名 | 版本 | 完整性 | 网络请求数 | 失败原因 |")
            lines.append("| --- | --- | --- | --- | --- | ---: | --- |")
            for row in excluded_results:
                lines.append(
                    "| {db_id} | {table_id} | {name} | {version} | {comp} | {reqs} | {reason} |".format(
                        db_id=_escape_md_cell(row["db_id"]),
                        table_id=_escape_md_cell(row["table_id"]),
                        name=_escape_md_cell(row["name"]),
                        version=_escape_md_cell(row["version_id"]),
                        comp=_escape_md_cell(row["completeness"]),
                        reqs=row["network_requests"],
                        reason=_escape_md_cell(row["failure_reason"]),
                    )
                )
    else:
        lines.append(f"# Batch Acceptance Report: {batch_name}")
        lines.append("")
        if generated_at:
            lines.append(f"- Generated at: `{generated_at}`")
        lines.append(f"- Batch verdict: **{_format_gate_verdict(batch_passed, lang)}**")
        lines.append(f"- Overall gate verdict: **{_format_gate_verdict(gate_passed, lang)}**")
        if escalation_enforced:
            esc_verdict = _format_gate_verdict(bool(gate.get("escalation_passed", False)), lang)
            lines.append(f"- Escalation gate (8 -> 30 -> target): **{esc_verdict}**")
            req_prev = gate.get("required_previous_batches", [])
            missing_prev = gate.get("missing_previous_batches", [])
            failed_prev = gate.get("failed_previous_batches", [])
            lines.append(f"  - Required previous batches: {', '.join(req_prev) if req_prev else 'none'}")
            lines.append(f"  - Missing previous batches: {', '.join(missing_prev) if missing_prev else 'none'}")
            lines.append(f"  - Failed previous batches: {', '.join(failed_prev) if failed_prev else 'none'}")
        if blocking_reasons:
            lines.append(f"- Blocking reasons: `{', '.join(blocking_reasons)}`")
        lines.append("")
        lines.append("## Denominator Note")
        lines.append("")
        lines.append(
            f"The denominator includes ONLY selected target tables deduplicated by `(db_id, table_id)` "
            f"(**{summary['target_total']}** tables). Results for unselected tables are excluded from the "
            f"denominator and listed separately below (**{summary['excluded_unselected_count']}** entries). "
            f"`unknown` and missing results (`MISSING_RESULT`) are never counted as complete."
        )
        lines.append("")
        lines.append("## Summary KPIs")
        lines.append("")
        lines.append("| Metric | Value |")
        lines.append("| --- | ---: |")
        kpi_rows = [
            ("Target total (`target_total`)", summary["target_total"]),
            ("Complete (`complete_count`)", summary["complete_count"]),
            ("Incomplete (`incomplete_count`)", summary["incomplete_count"]),
            ("Unknown (`unknown_count`)", summary["unknown_count"]),
            ("Failed (`failed_count`)", summary["failed_count"]),
            ("Missing results (`missing_result_count`)", summary.get("missing_result_count", 0)),
            ("Reused tables (`reused_count`)", summary["reused_count"]),
            ("Tables with network requests (`network_table_count`)", summary["network_table_count"]),
            ("Total network requests (`total_network_requests`)", summary["total_network_requests"]),
            ("Retried tables (`retried_count`)", summary["retried_count"]),
            ("Retries succeeded (`retry_succeeded_count`)", summary.get("retry_succeeded_count", 0)),
            ("Tables with unexplained diff (`unexplained_diff_count`)", summary["unexplained_diff_count"]),
            ("Value revisions (`value_revision_count`)", summary.get("value_revision_count", 0)),
            ("Losses accepted by the user, values (`accepted_loss_count`)", summary.get("accepted_loss_count", 0)),
            ("Losses accepted by the user, cells without a value (`accepted_blank_loss_count`)", summary.get("accepted_blank_loss_count", 0)),
            ("Tables without earlier periods at the website (`not_offered_table_count`)", summary.get("not_offered_table_count", 0)),
            ("Earlier cells not offered by the website (`not_offered_cell_count`)", summary.get("not_offered_cell_count", 0)),
            ("Cells outside the declared range, the indicator begins later or has ended (`outside_cell_count`)", summary.get("outside_cell_count", 0)),
            ("Cells that should be there but are missing (`missing_cell_count`)", summary.get("missing_cell_count", 0)),
            ("Excluded unselected results (`excluded_unselected_count`)", summary["excluded_unselected_count"]),
            ("Coverage rate (`coverage_rate`)", _format_coverage(summary["coverage_rate"], lang)),
            ("Batch passed (`passed`)", _format_gate_verdict(batch_passed, lang)),
        ]
        for label, value in kpi_rows:
            lines.append(f"| {label} | {value} |")

        lines.append("")
        lines.append("## Target Table Details")
        lines.append("")
        lines.append("| DB | Table ID | Raw Name | Version | Reused | Requests | Completeness | Reasons and Notes | Not Offered | Outside Declared Range | Missing | Retried | Unexplained Diff | Elapsed (ms) |")
        lines.append("| --- | --- | --- | --- | --- | ---: | --- | --- | ---: | ---: | ---: | --- | --- | ---: |")
        if not table_results:
            lines.append("| - | - | - | - | - | - | - | - | - | - | - | - | - | - |")
        else:
            for row in table_results:
                retry_text = _format_bool_label(bool(row["retried"]), lang)
                if row["retried"]:
                    retry_text += " (ok)" if row["retry_succeeded"] else " (failed)"
                elapsed_text = "-" if row["elapsed_ms"] is None else str(row["elapsed_ms"])
                lines.append(
                    "| {db_id} | {table_id} | {name} | {version} | {reused} | {reqs} | {comp} | {reason} | {early} | {outside} | {missing} | {retry} | {diff} | {elapsed} |".format(
                        db_id=_escape_md_cell(row["db_id"]),
                        table_id=_escape_md_cell(row["table_id"]),
                        name=_escape_md_cell(row["name"]),
                        version=_escape_md_cell(row["version_id"]),
                        reused=_format_bool_label(bool(row["reused"]), lang),
                        reqs=row["network_requests"],
                        comp=_escape_md_cell(row["completeness"]),
                        reason=_escape_md_cell(row["failure_reason"]),
                        early=row.get("not_offered_cells", 0),
                        outside=row.get("outside_cells", 0),
                        missing=row.get("missing_cells", 0),
                        retry=retry_text,
                        diff=_format_diff_cell(row["unexplained_diff"]),
                        elapsed=elapsed_text,
                    )
                )

        lines.extend(_format_diff_details(table_results, lang))

        lines.append("")
        lines.append("## Excluded Unselected Results")
        lines.append("")
        if not excluded_results:
            lines.append("No unselected table results.")
        else:
            lines.append("| DB | Table ID | Raw Name | Version | Completeness | Requests | Failure Reason |")
            lines.append("| --- | --- | --- | --- | --- | ---: | --- |")
            for row in excluded_results:
                lines.append(
                    "| {db_id} | {table_id} | {name} | {version} | {comp} | {reqs} | {reason} |".format(
                        db_id=_escape_md_cell(row["db_id"]),
                        table_id=_escape_md_cell(row["table_id"]),
                        name=_escape_md_cell(row["name"]),
                        version=_escape_md_cell(row["version_id"]),
                        comp=_escape_md_cell(row["completeness"]),
                        reqs=row["network_requests"],
                        reason=_escape_md_cell(row["failure_reason"]),
                    )
                )

    return "\n".join(lines) + "\n"


def _canonicalize_report_for_json(report: Mapping[str, Any]) -> Dict[str, Any]:
    """生成不修改原对象的规范排序副本以确保 JSON 字节确定 / Build a non-mutating canonically sorted copy for deterministic JSON bytes."""
    canonical = dict(report)
    table_results = canonical.get("table_results")
    if isinstance(table_results, list):
        canonical["table_results"] = sorted(
            table_results,
            key=lambda row: (str(row.get("db_id", "")), str(row.get("table_id", "")))
            if isinstance(row, Mapping)
            else ("", ""),
        )
    excluded_results = canonical.get("excluded_unselected_results")
    if isinstance(excluded_results, list):
        canonical["excluded_unselected_results"] = sorted(
            excluded_results,
            key=lambda row: (str(row.get("db_id", "")), str(row.get("table_id", "")))
            if isinstance(row, Mapping)
            else ("", ""),
        )
    gate = canonical.get("gate")
    if isinstance(gate, Mapping):
        gate_copy = dict(gate)
        if isinstance(gate_copy.get("previous_batches"), list):
            gate_copy["previous_batches"] = sorted(
                gate_copy["previous_batches"],
                key=lambda item: _stage_sort_key(str(item.get("batch_name", "")))
                if isinstance(item, Mapping)
                else (1, 0, ""),
            )
        for key in ("missing_previous_batches", "failed_previous_batches"):
            if isinstance(gate_copy.get(key), list):
                gate_copy[key] = sorted((str(v) for v in gate_copy[key]), key=_stage_sort_key)
        if isinstance(gate_copy.get("blocking_reasons"), list):
            gate_copy["blocking_reasons"] = sorted(set(str(v) for v in gate_copy["blocking_reasons"]))
        canonical["gate"] = gate_copy
    return canonical


def render_json(report: Mapping[str, Any]) -> str:
    """将批次验收报告渲染为确定性 JSON 字符串 / Render a batch acceptance report as deterministic JSON."""
    data = _validate_report_mapping(report)
    canonical = _canonicalize_report_for_json(data)
    return json.dumps(canonical, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _sanitize_default_prefix(batch_name: str) -> str:
    """从批次名构造安全的默认文件名前缀 / Build a safe default filename prefix from batch_name."""
    safe = _UNSAFE_PREFIX_RE.sub("_", batch_name).strip("._-")
    if not safe:
        safe = "batch"
    return f"batch_{safe}_report"


def _validate_prefix(prefix: str) -> str:
    """校验调用方提供的文件名前缀不含路径分隔符 / Validate caller-provided filename prefix has no path separators."""
    clean = _require_non_empty_str(prefix, "prefix")
    if "/" in clean or "\\" in clean or ".." in clean or clean in (".",):
        raise ReportValidationError(
            field="prefix",
            code="INVALID_PREFIX",
            message=(
                "prefix must be a plain filename stem without path separators or '..' / "
                "prefix 必须是纯文件名前缀，不能包含路径分隔符或 '..'"
            ),
        )
    return clean


def _atomic_write_text(path: Path, content: str) -> None:
    """通过同目录临时文件与 os.replace 原子写入 UTF-8 文本 / Atomically write UTF-8 text via temp file and os.replace."""
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        # 写入、替换或中断时清理临时文件 / Clean up temporary file on any failure or interruption
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_report_files(
    report: Mapping[str, Any],
    output_dir: Union[str, os.PathLike[str]],
    prefix: Optional[str] = None,
    lang: str = "zh",
) -> Dict[str, str]:
    """原子写入 JSON 与 Markdown 报告文件到指定目录 / Atomically write JSON and Markdown reports into output_dir."""
    data = _validate_report_mapping(report)
    if not isinstance(output_dir, (str, os.PathLike)):
        raise ReportValidationError(
            field="output_dir",
            code="INVALID_TYPE",
            message="output_dir must be a string or PathLike / output_dir 必须是字符串或路径对象",
        )
    out_str = os.fspath(output_dir)
    if not isinstance(out_str, str) or out_str.strip() == "":
        raise ReportValidationError(
            field="output_dir",
            code="EMPTY_VALUE",
            message="output_dir must not be empty / output_dir 不能为空",
        )

    file_prefix = (
        _sanitize_default_prefix(str(data["batch_name"]))
        if prefix is None
        else _validate_prefix(prefix)
    )

    # 先完成序列化与校验，避免部分写入 / Render and validate before touching the filesystem
    json_text = render_json(data)
    md_text = render_markdown(data, lang=lang)

    target_dir = Path(out_str)
    target_dir.mkdir(parents=True, exist_ok=True)

    json_path = target_dir / f"{file_prefix}.json"
    md_path = target_dir / f"{file_prefix}.md"

    _atomic_write_text(json_path, json_text)
    _atomic_write_text(md_path, md_text)

    return {
        "json_path": str(json_path),
        "markdown_path": str(md_path),
    }


__all__ = [
    "ESCALATION_ORDER",
    "MIN_BATCH_TARGETS",
    "MISSING_RESULT_REASON",
    "ReportValidationError",
    "SCHEMA_VERSION",
    "VALID_COMPLETENESS",
    "VALID_LANGS",
    "build_batch_report",
    "render_json",
    "render_markdown",
    "write_report_files",
]
