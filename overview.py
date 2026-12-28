"""总览覆盖率统计模块：聚合目录表、多版本采集记录与任务摘要。

Overview coverage statistics module: aggregates catalog tables, multi-version
collection records, and task summaries into JSON-serializable metrics without
hard-coded fallback counts or network access.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

# 已知完整性状态集合 / Set of recognized completeness values
KNOWN_COMPLETENESS_VALUES: FrozenSet[str] = frozenset(
    {"complete", "incomplete", "unknown", "failed"}
)

# 计入运行中任务的状态集合 / Task statuses counted as running_tasks
RUNNING_TASK_STATUSES: FrozenSet[str] = frozenset({"running", "pausing", "stopping"})

# 计入已暂停任务的状态集合 / Task statuses counted as paused_tasks
PAUSED_TASK_STATUSES: FrozenSet[str] = frozenset({"paused"})

# 计入异常任务的状态集合 / Task statuses counted as error_tasks
ERROR_TASK_STATUSES: FrozenSet[str] = frozenset({"failed", "partial_failed"})

# 计入已完成任务的状态集合 / Task statuses counted as completed_tasks
COMPLETED_TASK_STATUSES: FrozenSet[str] = frozenset({"completed"})

# 用于排序无时间戳记录的最小 UTC 时间 / Minimum UTC timestamp for sorting missing timestamps
_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)

# 目录表唯一键类型：(db_id, table_id) / Catalog table key type: (db_id, table_id)
TableKey = Tuple[str, str]


@dataclass(frozen=True)
class _NormalizedVersion:
    """规范化后的单条版本记录，便于确定性排序与状态判定。

    Normalized single version record used for deterministic sorting and
    effective-status selection.
    """

    # 数据库标识 / Database identifier
    db_id: str
    # 数据表标识 / Table identifier
    table_id: str
    # 版本标识（可选）/ Optional version identifier
    version_id: Optional[str]
    # 规范化完整性状态 / Normalized completeness value
    completeness: str
    # 原始 ISO-8601 时间戳字符串 / Original ISO-8601 timestamp string
    saved_at: Optional[str]
    # 解析后的 UTC 感知时间 / Parsed timezone-aware datetime converted to UTC
    saved_dt: Optional[datetime]
    # 是否标记为当前激活版本 / Optional flag marking the active version
    is_active: Optional[bool]
    # 输入序列索引，用于稳定打破平局 / Input index used for stable tie-breaking
    input_index: int


def _get_field(item: Any, key: str, default: Any = None) -> Any:
    """从映射对象或普通对象中安全读取字段。

    Safely read a field from a Mapping or attribute-bearing object.
    """
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


def _normalize_required_id(value: Any, field_name: str) -> str:
    """校验并规范化必填标识字段（如 db_id、table_id）。

    Validate and normalize a required identifier field such as db_id or table_id.
    """
    if value is None:
        raise ValueError(f"缺少必填字段 / Missing required field: {field_name}")
    text = str(value).strip()
    if not text:
        raise ValueError(f"必填字段不能为空 / Required field cannot be blank: {field_name}")
    return text


def _normalize_optional_str(value: Any) -> Optional[str]:
    """将可选值规范化为去除首尾空白的字符串或 None。

    Normalize an optional value to a stripped string or None.
    """
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _normalize_completeness(value: Any) -> str:
    """规范化完整性枚举；缺失或未知值统一归入 unknown。

    Normalize completeness status; missing or unrecognized values map to unknown.
    """
    text = _normalize_optional_str(value)
    if text is None:
        return "unknown"
    lowered = text.lower()
    if lowered in KNOWN_COMPLETENESS_VALUES:
        return lowered
    # 未识别的取值安全归类为 unknown，以保持统计恒等式成立 / Map unrecognized values to unknown to preserve invariants
    return "unknown"


def _completeness_to_bucket(completeness: str) -> str:
    """将版本完整性映射至覆盖率统计桶（complete/incomplete/unknown）。

    Map version completeness to coverage bucket (complete/incomplete/unknown).
    """
    if completeness == "complete":
        return "complete"
    if completeness in ("incomplete", "failed"):
        return "incomplete"
    return "unknown"


def _normalize_optional_bool(value: Any) -> Optional[bool]:
    """规范化可选布尔标记 is_active。

    Normalize optional boolean flag is_active.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    raise ValueError(f"is_active 必须为布尔值或 None / is_active must be bool or None: {value!r}")


def _parse_iso_datetime(value: Any, field_name: str = "saved_at") -> Tuple[Optional[str], Optional[datetime]]:
    """解析带时区的 ISO-8601 时间戳并兼容 Python 3.9 的 Z 后缀。

    Parse a timezone-aware ISO-8601 timestamp with Python 3.9 support for Z suffix.
    """
    raw_text = _normalize_optional_str(value)
    if raw_text is None:
        return None, None
    # Python 3.9 的 fromisoformat 不支持末尾 Z，需替换为 +00:00 / Replace trailing Z with +00:00 for Python 3.9 compatibility
    parse_text = raw_text[:-1] + "+00:00" if raw_text.endswith(("Z", "z")) else raw_text
    try:
        dt = datetime.fromisoformat(parse_text)
    except ValueError as exc:
        raise ValueError(
            f"{field_name} 不是有效的 ISO-8601 时间戳 / Invalid ISO-8601 timestamp for {field_name}: {raw_text!r}"
        ) from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(
            f"{field_name} 必须包含时区信息 / {field_name} must be timezone-aware: {raw_text!r}"
        )
    return raw_text, dt.astimezone(timezone.utc)


def _version_sort_key(version: _NormalizedVersion) -> Tuple[int, datetime, str, int]:
    """生成版本排序键：优先按 saved_at 升序，其次按 version_id 与输入顺序。

    Build ascending sort key: saved_at first, then version_id and input index.
    """
    has_timestamp = 1 if version.saved_dt is not None else 0
    dt_value = version.saved_dt if version.saved_dt is not None else _MIN_UTC
    return (has_timestamp, dt_value, version.version_id or "", version.input_index)


def _select_effective_version(
    versions: Sequence[_NormalizedVersion],
) -> Tuple[_NormalizedVersion, str, bool]:
    """在单表多版本中选定生效版本。

    Select the effective version among multiple versions of a single table.

    规则说明 / Selection rule:
    1. 若存在标记为 ``is_active=True`` 的版本，则取其中 ``saved_at`` 最新的版本；
       这样旧的激活 complete 版本不会被较新的非激活 failed/unknown 版本覆盖，
       但会被较新的激活版本覆盖。
       If any version is marked ``is_active=True``, choose the latest active
       version by ``saved_at`` so an active complete version is kept unless a
       newer active version overrides it.
    2. 若没有任何版本标记 ``is_active=True``，则直接取 ``saved_at`` 最新的版本。
       If no version is marked ``is_active=True``, choose the latest version by
       ``saved_at``.
    3. 无论生效版本为何，只要历史版本中存在 ``complete``，均返回
       ``has_complete_version=True``，便于上层提示“存在旧完整版本但最新失败/未知”。
       Always return ``has_complete_version=True`` whenever any recorded version
       is ``complete`` so callers can flag older complete versions.
    """
    ordered = sorted(versions, key=_version_sort_key)
    has_complete_version = any(v.completeness == "complete" for v in ordered)
    active_versions = [v for v in ordered if v.is_active is True]
    if active_versions:
        return active_versions[-1], "latest_active", has_complete_version
    return ordered[-1], "latest_by_saved_at", has_complete_version


def _dedupe_catalog(catalog_tables: Iterable[Any]) -> Dict[str, List[str]]:
    """按 (db_id, table_id) 去重目录表，并按数据库分组排序返回。

    Deduplicate catalog tables by (db_id, table_id) and return sorted table IDs per db_id.
    """
    seen: set = set()
    grouped: Dict[str, List[str]] = {}
    for entry in catalog_tables:
        db_id = _normalize_required_id(_get_field(entry, "db_id"), "db_id")
        table_id = _normalize_required_id(_get_field(entry, "table_id"), "table_id")
        key = (db_id, table_id)
        if key in seen:
            continue
        seen.add(key)
        grouped.setdefault(db_id, []).append(table_id)
    return {db_id: sorted(grouped[db_id]) for db_id in sorted(grouped)}


def _group_versions(
    version_records: Iterable[Any],
) -> Tuple[Dict[TableKey, List[_NormalizedVersion]], Optional[str]]:
    """规范化并按 (db_id, table_id) 分组版本记录，同时计算最新完整保存时间。

    Normalize and group version records by (db_id, table_id), and compute the
    latest saved_at among complete version records.
    """
    grouped: Dict[TableKey, List[_NormalizedVersion]] = {}
    latest_success_dt: Optional[datetime] = None
    latest_success_raw: Optional[str] = None
    latest_success_tie: Tuple[str, int] = ("", -1)

    for index, record in enumerate(version_records):
        db_id = _normalize_required_id(_get_field(record, "db_id"), "db_id")
        table_id = _normalize_required_id(_get_field(record, "table_id"), "table_id")
        version_id = _normalize_optional_str(_get_field(record, "version_id"))
        completeness = _normalize_completeness(_get_field(record, "completeness"))
        saved_at, saved_dt = _parse_iso_datetime(_get_field(record, "saved_at"), "saved_at")
        is_active = _normalize_optional_bool(_get_field(record, "is_active"))

        normalized = _NormalizedVersion(
            db_id=db_id,
            table_id=table_id,
            version_id=version_id,
            completeness=completeness,
            saved_at=saved_at,
            saved_dt=saved_dt,
            is_active=is_active,
            input_index=index,
        )
        grouped.setdefault((db_id, table_id), []).append(normalized)

        # 仅统计 complete 且带时间戳的版本以更新 latest_success_saved_at / Track latest timestamp among complete versions only
        if completeness == "complete" and saved_dt is not None:
            tie_key = (version_id or "", index)
            if (
                latest_success_dt is None
                or saved_dt > latest_success_dt
                or (saved_dt == latest_success_dt and tie_key > latest_success_tie)
            ):
                latest_success_dt = saved_dt
                latest_success_raw = saved_at
                latest_success_tie = tie_key

    return grouped, latest_success_raw


def _build_db_summary(
    db_id: str,
    catalog_total: int,
    complete_tables: int,
    incomplete_tables: int,
    unknown_tables: int,
    stale_complete_tables: int,
) -> Dict[str, Any]:
    """构建单个数据库的覆盖率统计字典。

    Build coverage breakdown dictionary for a single database.
    """
    collected_tables = complete_tables + incomplete_tables + unknown_tables
    not_collected_tables = catalog_total - collected_tables
    coverage_rate: Optional[float] = (
        complete_tables / catalog_total if catalog_total > 0 else None
    )
    return {
        "db_id": db_id,
        "is_empty_catalog": catalog_total == 0,
        "catalog_total": catalog_total,
        "coverage_denominator": catalog_total,
        "collected_tables": collected_tables,
        "complete_tables": complete_tables,
        "incomplete_tables": incomplete_tables,
        "unknown_tables": unknown_tables,
        "not_collected_tables": not_collected_tables,
        "coverage_rate": coverage_rate,
        "stale_complete_tables": stale_complete_tables,
    }


def _normalize_task_progress(task: Any, total_tables: int) -> Optional[float]:
    """解析或推导任务进度比例，不伪造缺失值。

    Parse or derive task progress_ratio without fabricating missing values.
    """
    raw_ratio = _get_field(task, "progress_ratio")
    if raw_ratio is not None:
        return float(raw_ratio)
    # 若未直接提供 progress_ratio，则仅在明确存在已完成表数且总数大于 0 时计算 / Derive only when completed count exists and total > 0
    for field in ("completed_tables", "done_tables", "processed_tables"):
        done_value = _get_field(task, field)
        if done_value is not None and total_tables > 0:
            return float(done_value) / float(total_tables)
    return None


def _summarize_tasks(tasks: Iterable[Any], recent_limit: int) -> Dict[str, Any]:
    """汇总任务状态计数并生成按更新时间倒序排列的最近任务列表。

    Summarize task status counts and produce newest-first recent_tasks list.
    """
    running_tasks = 0
    paused_tasks = 0
    error_tasks = 0
    completed_tasks = 0
    sortable_tasks: List[Tuple[int, datetime, str, int, Dict[str, Any]]] = []

    for index, task in enumerate(tasks):
        task_id = _normalize_required_id(_get_field(task, "task_id"), "task_id")
        status_raw = _normalize_optional_str(_get_field(task, "status"))
        status = status_raw.lower() if status_raw is not None else "unknown"
        mode = _normalize_optional_str(_get_field(task, "mode"))
        total_tables_raw = _get_field(task, "total_tables", 0)
        total_tables = 0 if total_tables_raw is None else int(total_tables_raw)
        progress_ratio = _normalize_task_progress(task, total_tables)

        # 优先使用 updated_at，缺失时回退到 created_at / Prefer updated_at, falling back to created_at when absent
        raw_time = _get_field(task, "updated_at")
        time_field = "updated_at"
        if raw_time is None:
            raw_time = _get_field(task, "created_at")
            time_field = "created_at"
        updated_at, updated_dt = _parse_iso_datetime(raw_time, time_field)

        if status in RUNNING_TASK_STATUSES:
            running_tasks += 1
        elif status in PAUSED_TASK_STATUSES:
            paused_tasks += 1
        elif status in ERROR_TASK_STATUSES:
            error_tasks += 1
        elif status in COMPLETED_TASK_STATUSES:
            completed_tasks += 1

        summary_item = {
            "task_id": task_id,
            "status": status,
            "mode": mode,
            "total_tables": total_tables,
            "progress_ratio": progress_ratio,
            "updated_at": updated_at,
            "detail_ref": {"task_id": task_id},
        }
        has_ts = 1 if updated_dt is not None else 0
        dt_value = updated_dt if updated_dt is not None else _MIN_UTC
        sortable_tasks.append((has_ts, dt_value, task_id, index, summary_item))

    # 按时间倒序排列（无时间戳排最后），相同时间按 task_id 与索引倒序 / Sort newest first, missing timestamps last
    sortable_tasks.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)
    recent_tasks = [item[4] for item in sortable_tasks[:recent_limit]]
    total_tasks = len(sortable_tasks)

    return {
        "is_empty_tasks": total_tasks == 0,
        "total_tasks": total_tasks,
        "running_tasks": running_tasks,
        "paused_tasks": paused_tasks,
        "error_tasks": error_tasks,
        "completed_tasks": completed_tasks,
        "recent_tasks": recent_tasks,
    }


def build_overview(
    catalog_tables: Iterable[Any],
    version_records: Iterable[Any] = (),
    tasks: Iterable[Any] = (),
    recent_limit: int = 10,
) -> Dict[str, Any]:
    """构建总览页覆盖率与任务摘要统计结果。

    Build overview coverage metrics and task summary statistics.

    Args:
        catalog_tables: 目录表条目集合，每项需包含 ``db_id`` 与 ``table_id`` /
            Catalog table items, each carrying ``db_id`` and ``table_id``.
        version_records: 采集版本记录集合，可包含 ``version_id``、``completeness``、
            ``saved_at``、``is_active`` / Collection version records optionally
            carrying ``version_id``, ``completeness``, ``saved_at``, and ``is_active``.
        tasks: 任务记录集合，每项需包含 ``task_id``，可包含 ``status``、``mode``、
            ``total_tables``、``progress_ratio``、``updated_at`` / Task records
            carrying ``task_id`` and optional status/progress/timestamp fields.
        recent_limit: ``recent_tasks`` 返回的最大条数（必须为非负整数）/
            Maximum number of items returned in ``recent_tasks`` (non-negative int).

    Returns:
        可直接 JSON 序列化的总览统计字典 / JSON-serializable overview stats dict.
    """
    if isinstance(recent_limit, bool) or not isinstance(recent_limit, int) or recent_limit < 0:
        raise ValueError(
            f"recent_limit 必须为非负整数 / recent_limit must be a non-negative integer: {recent_limit!r}"
        )

    catalog_by_db = _dedupe_catalog(catalog_tables)
    versions_by_table, latest_success_saved_at = _group_versions(version_records)

    # 收集全部目录键用于区分孤儿版本 / Build full set of catalog keys to detect orphan versions
    catalog_keys = {
        (db_id, table_id)
        for db_id, table_ids in catalog_by_db.items()
        for table_id in table_ids
    }
    # 不在目录中的已采集表仅单独计数，严禁计入覆盖率分子 / Count orphan tables separately so numerator never exceeds denominator
    orphan_collected_tables = sum(
        1 for key in versions_by_table if key not in catalog_keys
    )

    total_complete = 0
    total_incomplete = 0
    total_unknown = 0
    total_stale_complete = 0
    by_database: Dict[str, Dict[str, Any]] = {}
    table_statuses: List[Dict[str, Any]] = []

    for db_id, table_ids in catalog_by_db.items():
        db_complete = 0
        db_incomplete = 0
        db_unknown = 0
        db_stale_complete = 0

        for table_id in table_ids:
            versions = versions_by_table.get((db_id, table_id))
            if not versions:
                continue
            effective, selection_reason, has_complete_version = _select_effective_version(versions)
            bucket = _completeness_to_bucket(effective.completeness)
            if bucket == "complete":
                db_complete += 1
            elif bucket == "incomplete":
                db_incomplete += 1
            else:
                db_unknown += 1

            # 生效版本非 complete 但历史存在 complete 时计入 stale_complete_tables / Flag tables with an older complete version overridden by non-complete
            if bucket != "complete" and has_complete_version:
                db_stale_complete += 1

            table_statuses.append(
                {
                    "db_id": db_id,
                    "table_id": table_id,
                    "version_id": effective.version_id,
                    "completeness": effective.completeness,
                    "effective_bucket": bucket,
                    "saved_at": effective.saved_at,
                    "is_active": effective.is_active,
                    "has_complete_version": has_complete_version,
                    "selection_reason": selection_reason,
                    "version_count": len(versions),
                }
            )

        by_database[db_id] = _build_db_summary(
            db_id=db_id,
            catalog_total=len(table_ids),
            complete_tables=db_complete,
            incomplete_tables=db_incomplete,
            unknown_tables=db_unknown,
            stale_complete_tables=db_stale_complete,
        )
        total_complete += db_complete
        total_incomplete += db_incomplete
        total_unknown += db_unknown
        total_stale_complete += db_stale_complete

    catalog_total = len(catalog_keys)
    collected_tables = total_complete + total_incomplete + total_unknown
    not_collected_tables = catalog_total - collected_tables
    # 空目录时 coverage_rate 为 None；有目录但 0 采集时为 0.0 / None for empty catalog; 0.0 for populated catalog with 0 collected
    coverage_rate: Optional[float] = (
        total_complete / catalog_total if catalog_total > 0 else None
    )

    task_summary = _summarize_tasks(tasks, recent_limit=recent_limit)

    return {
        "is_empty_catalog": catalog_total == 0,
        "catalog_total": catalog_total,
        "coverage_denominator": catalog_total,
        "collected_tables": collected_tables,
        "complete_tables": total_complete,
        "incomplete_tables": total_incomplete,
        "unknown_tables": total_unknown,
        "not_collected_tables": not_collected_tables,
        "coverage_rate": coverage_rate,
        "orphan_collected_tables": orphan_collected_tables,
        "stale_complete_tables": total_stale_complete,
        "by_database": by_database,
        "table_statuses": table_statuses,
        "is_empty_tasks": task_summary["is_empty_tasks"],
        "total_tasks": task_summary["total_tasks"],
        "running_tasks": task_summary["running_tasks"],
        "paused_tasks": task_summary["paused_tasks"],
        "error_tasks": task_summary["error_tasks"],
        "completed_tasks": task_summary["completed_tasks"],
        "latest_success_saved_at": latest_success_saved_at,
        "recent_tasks": task_summary["recent_tasks"],
    }
