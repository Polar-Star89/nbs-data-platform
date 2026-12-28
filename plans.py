"""
Saved selection plans core module (A10, Scheme C whole-table selection).
已保存选择方案核心模块（A10，方案 C 整表选择）。

Pure Python standard library only. Plans store canonical deduplicated whole-table
references (`db_id`, `table_id`) plus optional UI display rules, completely isolated
from catalog snapshots, raw data files, and crawl history.
仅使用 Python 标准库。方案保存标准化、去重后的整表引用（`db_id`、`table_id`）及可选
UI 展示规则，与目录快照、原始数据文件及抓取历史完全隔离。
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

# Schema version for on-disk plan JSON file.
# 磁盘方案 JSON 文件的结构版本号。
SCHEMA_VERSION = 1

# Forbidden dimension-cropping fields disallowed under Scheme C whole-table selection.
# 方案 C 整表选择下禁止的维度裁剪字段。
FORBIDDEN_CROP_FIELDS: FrozenSet[str] = frozenset({
    "periods",
    "period",
    "period_range",
    "start",
    "end",
    "start_year",
    "end_year",
    "time",
    "year",
    "years",
    "areas",
    "area",
    "provinces",
    "province",
    "reg_codes",
    "reg_code",
    "indicators",
    "indicator",
    "indicator_ids",
    "single_indicator",
    "dts",
    "das",
})

# Allowed top-level keys in `selected_rules` / `rules`.
# `selected_rules` / `rules` 允许的顶层键白名单。
ALLOWED_RULE_KEYS: FrozenSet[str] = frozenset({
    "db_ids",
    "category_ids",
    "tables",
    "exclude_tables",
})

# Lowercase lookup map for case-insensitive forbidden field detection.
# 用于大小写不敏感检测禁用字段的小写映射。
_FORBIDDEN_CROP_FIELDS_LOWER: FrozenSet[str] = frozenset(k.lower() for k in FORBIDDEN_CROP_FIELDS)

# Allowed keys on a canonical table reference dict.
# 标准化表引用字典允许的键。
_CANONICAL_TABLE_KEYS: FrozenSet[str] = frozenset({"db_id", "table_id"})

# Required keys on a persisted plan record.
# 持久化方案记录必需的键。
_PLAN_KEYS: FrozenSet[str] = frozenset({
    "plan_id",
    "name",
    "description",
    "tables",
    "selected_rules",
    "created_at",
    "updated_at",
})

# Sentinel for omitted arguments in partial updates.
# 局部更新时用于表示未传参数的哨兵对象。
_UNSET: Any = object()

TableRef = Dict[str, str]
TableKey = Tuple[str, str]


class PlanValidationError(ValueError):
    """
    Validation error for invalid plan payloads, names, rules, or crop fields.
    方案参数、名称、规则或禁用裁剪字段校验失败时抛出的异常。
    """

    def __init__(self, field: str, code: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.code = code
        self.message = message

    def to_dict(self) -> Dict[str, str]:
        """
        Return a JSON-serializable representation for API/UI layers.
        返回便于 API/UI 层直接序列化的字典表示。
        """
        return {
            "error": self.__class__.__name__,
            "field": self.field,
            "code": self.code,
            "message": self.message,
        }


class PlanNotFoundError(KeyError):
    """
    Raised when a referenced `plan_id` does not exist in the store.
    当引用的 `plan_id` 在存储中不存在时抛出。
    """

    def __init__(self, plan_id: str, message: Optional[str] = None) -> None:
        self.plan_id = plan_id
        self.code = "PLAN_NOT_FOUND"
        self.message = message or f"未找到方案 / Plan not found: {plan_id}"
        super().__init__(self.message)

    def to_dict(self) -> Dict[str, str]:
        """
        Return a JSON-serializable representation for API/UI layers.
        返回便于 API/UI 层直接序列化的字典表示。
        """
        return {
            "error": self.__class__.__name__,
            "plan_id": self.plan_id,
            "code": self.code,
            "message": self.message,
        }


class PlanCorruptionError(RuntimeError):
    """
    Raised when the on-disk plans JSON file is unreadable, malformed, or violates schema.
    当磁盘方案 JSON 文件不可读、格式损坏或不符合结构约束时抛出。
    """

    def __init__(self, path: Union[str, Path], message: str) -> None:
        self.path = str(path)
        self.code = "PLAN_STORE_CORRUPTED"
        self.message = message
        super().__init__(f"{message} ({self.path})")

    def to_dict(self) -> Dict[str, str]:
        """
        Return a JSON-serializable representation for API/UI layers.
        返回便于 API/UI 层直接序列化的字典表示。
        """
        return {
            "error": self.__class__.__name__,
            "path": self.path,
            "code": self.code,
            "message": self.message,
        }


def _utc_now_iso() -> str:
    """
    Return current UTC timestamp in Python 3.9-compatible ISO-8601 format.
    返回兼容 Python 3.9 的当前 UTC ISO-8601 时间戳。
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_plan_id() -> str:
    """
    Generate a unique plan identifier.
    生成唯一的方案标识符。
    """
    return f"plan_{uuid.uuid4().hex}"


def _ensure_json_serializable(value: Any, field: str) -> None:
    """
    Verify a value can be safely serialized as JSON.
    校验值可以安全地序列化为 JSON。
    """
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise PlanValidationError(
            field=field,
            code="INVALID_JSON_VALUE",
            message=f"{field} 必须可序列化为 JSON / must be JSON-serializable: {exc}",
        ) from exc


def validate_no_crop_fields(data: Any, path_prefix: str = "") -> None:
    """
    Recursively reject forbidden dimension-cropping keys anywhere in `data`.
    递归检测并拒绝 `data` 中任意层级的禁用维度裁剪字段。
    """
    if isinstance(data, Mapping):
        for raw_key, value in data.items():
            key = str(raw_key)
            key_path = f"{path_prefix}.{key}" if path_prefix else key
            if key.strip().lower() in _FORBIDDEN_CROP_FIELDS_LOWER:
                raise PlanValidationError(
                    field=key,
                    code="FORBIDDEN_CROP_FIELD",
                    message=(
                        f"禁止维度裁剪字段 '{key_path}'（仅支持整表选择） / "
                        f"Dimension-cropping field '{key_path}' is forbidden (whole-table selection only)"
                    ),
                )
            validate_no_crop_fields(value, key_path)
    elif isinstance(data, (list, tuple)):
        for idx, item in enumerate(data):
            item_path = f"{path_prefix}[{idx}]" if path_prefix else f"[{idx}]"
            validate_no_crop_fields(item, item_path)


def _normalize_non_empty_str(value: Any, field: str, code: str) -> str:
    """
    Validate and trim a required non-empty string field.
    校验并去除首尾空白，确保必填字符串字段非空。
    """
    if not isinstance(value, str):
        raise PlanValidationError(
            field=field,
            code=code,
            message=f"{field} 必须是字符串 / must be a string",
        )
    trimmed = value.strip()
    if not trimmed:
        raise PlanValidationError(
            field=field,
            code=code,
            message=f"{field} 不能为空 / must not be empty",
        )
    return trimmed


def _normalize_plan_name(name: Any) -> str:
    """
    Validate and trim a plan name.
    校验并去除方案名称首尾空白。
    """
    return _normalize_non_empty_str(name, field="name", code="INVALID_PLAN_NAME")


def _normalize_description(description: Any) -> str:
    """
    Validate and trim an optional plan description.
    校验并去除可选方案描述首尾空白。
    """
    if description is None:
        return ""
    if not isinstance(description, str):
        raise PlanValidationError(
            field="description",
            code="INVALID_DESCRIPTION",
            message="description 必须是字符串 / must be a string",
        )
    return description.strip()


def _normalize_selected_rules(selected_rules: Any) -> Dict[str, Any]:
    """
    Validate, enforce allowed keys and no crop fields, and deep-copy `selected_rules`.
    校验 `selected_rules`（检查允许的顶层键白名单、拒绝禁用裁剪字段并检查 JSON 可序列化），返回深拷贝。
    """
    if selected_rules is None:
        return {}
    if not isinstance(selected_rules, Mapping):
        raise PlanValidationError(
            field="selected_rules",
            code="INVALID_RULES",
            message="selected_rules 必须是字典对象 / must be a mapping/dict",
        )
    # Check forbidden crop fields first so they always report FORBIDDEN_CROP_FIELD.
    # 先检测禁用裁剪字段，确保始终返回 FORBIDDEN_CROP_FIELD 错误码。
    validate_no_crop_fields(selected_rules, path_prefix="selected_rules")
    # Enforce strict top-level key whitelist to reject unknown rule keys.
    # 强制校验顶层键白名单，拒绝未知规则字段。
    unknown_keys = sorted(str(k) for k in selected_rules.keys() if k not in ALLOWED_RULE_KEYS)
    if unknown_keys:
        first_key = unknown_keys[0]
        raise PlanValidationError(
            field=first_key,
            code="UNKNOWN_RULE_KEY",
            message=(
                f"rules 包含不支持的字段 '{first_key}'（仅允许 {sorted(ALLOWED_RULE_KEYS)}） / "
                f"rules contains unsupported key '{first_key}' (allowed: {sorted(ALLOWED_RULE_KEYS)})"
            ),
        )
    rules_copy = copy.deepcopy(dict(selected_rules))
    _ensure_json_serializable(rules_copy, field="selected_rules")
    return rules_copy


def _normalize_table_entry(entry: Any, *, allow_extra: bool = False) -> TableRef:
    """
    Validate and normalize a single whole-table reference dict.
    校验并标准化单条整表引用字典。
    """
    if not isinstance(entry, Mapping):
        raise PlanValidationError(
            field="tables",
            code="INVALID_TABLE_ENTRY",
            message="表条目必须是包含 db_id 和 table_id 的字典 / Table entry must be a dict with db_id and table_id",
        )
    validate_no_crop_fields(entry, path_prefix="tables")
    if not allow_extra:
        extra_keys = sorted(str(k) for k in entry.keys() if k not in _CANONICAL_TABLE_KEYS)
        if extra_keys:
            raise PlanValidationError(
                field=extra_keys[0],
                code="INVALID_TABLE_ENTRY",
                message=(
                    f"表条目包含不允许的字段 {extra_keys} / "
                    f"Table entry contains unsupported keys {extra_keys}"
                ),
            )
    db_id = _normalize_non_empty_str(entry.get("db_id"), field="db_id", code="INVALID_TABLE_ENTRY")
    table_id = _normalize_non_empty_str(entry.get("table_id"), field="table_id", code="INVALID_TABLE_ENTRY")
    return {"db_id": db_id, "table_id": table_id}


def _dedupe_table_entries(tables: Optional[Iterable[Mapping[str, Any]]], *, allow_extra: bool) -> List[TableRef]:
    """
    Internal helper to deduplicate and canonically sort table references.
    内部去重与标准化排序辅助函数。
    """
    if tables is None:
        return []
    if isinstance(tables, (str, bytes, Mapping)):
        raise PlanValidationError(
            field="tables",
            code="INVALID_TABLES",
            message="tables 必须是表条目序列 / must be a sequence of table dicts",
        )
    try:
        iterator = iter(tables)
    except TypeError as exc:
        raise PlanValidationError(
            field="tables",
            code="INVALID_TABLES",
            message="tables 必须是可迭代对象 / must be iterable",
        ) from exc

    seen: Set[TableKey] = set()
    result: List[TableRef] = []
    for entry in iterator:
        normalized = _normalize_table_entry(entry, allow_extra=allow_extra)
        key: TableKey = (normalized["db_id"], normalized["table_id"])
        if key not in seen:
            seen.add(key)
            result.append(normalized)
    result.sort(key=lambda item: (item["db_id"], item["table_id"]))
    return result


def dedupe_tables(tables: Optional[Iterable[Mapping[str, Any]]]) -> List[TableRef]:
    """
    Deduplicate whole-table references by `(db_id, table_id)` and sort canonically.
    按 `(db_id, table_id)` 去重整表引用并返回标准化排序列表。

    Rejects malformed entries and any forbidden dimension-cropping keys.
    拒绝格式错误条目以及任何禁止的维度裁剪字段。
    """
    return _dedupe_table_entries(tables, allow_extra=False)


# ---------------------------------------------------------------------------
# Catalog tree parsing & selection helpers / 目录树解析与选择辅助函数
# ---------------------------------------------------------------------------

def _infer_node_type(node: Mapping[str, Any], has_children_key: bool) -> str:
    """
    Infer node type (`db`, `category`, or `table`) across flexible catalog schemas.
    在兼容的目录结构下推断节点类型（`db`、`category` 或 `table`）。
    """
    raw_type = node.get("node_type") or node.get("type")
    if isinstance(raw_type, str):
        lowered = raw_type.strip().lower()
        if lowered in {"db", "database"}:
            return "db"
        if lowered in {"category", "folder", "group"}:
            return "category"
        if lowered in {"table", "leaf", "zb"}:
            return "table"

    for bool_key in ("is_leaf", "is_table"):
        if bool_key in node and isinstance(node[bool_key], bool):
            return "table" if node[bool_key] else "category"

    if has_children_key:
        return "db" if (node.get("db_id") and not node.get("parent_id") and not node.get("category_id")) else "category"
    if node.get("table_id") is not None:
        return "table"
    return "category"


def _node_identifier(node: Mapping[str, Any]) -> Optional[str]:
    """
    Extract the primary identifier of a catalog node.
    提取目录节点的主标识符。
    """
    for key in ("node_id", "id", "category_id", "table_id"):
        val = node.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _node_display_name(node: Mapping[str, Any], fallback: str = "") -> str:
    """
    Extract the display name of a catalog node.
    提取目录节点的展示名称。
    """
    for key in ("name", "title", "label"):
        val = node.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return fallback


def _index_catalog(
    catalog_nodes: Sequence[Mapping[str, Any]],
) -> Tuple[List[Dict[str, Any]], Set[str], Set[str], Set[Tuple[str, str]]]:
    """
    Parse nested or flat catalog nodes into table descriptors and lookup sets.
    将嵌套或扁平目录节点解析为表描述列表及查找集合。

    Returns / 返回值:
        (table_records, known_db_ids, known_category_ids, known_scoped_categories)
        表描述列表、已知库 ID 集合、已知分类 ID 集合、已知库内限定分类集合。
    """
    if isinstance(catalog_nodes, (str, bytes, Mapping)):
        raise PlanValidationError(
            field="catalog_nodes",
            code="INVALID_CATALOG_NODE",
            message="catalog_nodes 必须是节点列表 / must be a sequence of catalog node dicts",
        )

    nodes_list = list(catalog_nodes)
    known_db_ids: Set[str] = set()
    known_category_ids: Set[str] = set()
    known_scoped_categories: Set[Tuple[str, str]] = set()
    table_records_by_key: Dict[TableKey, Dict[str, Any]] = {}

    def _record_table(
        db_id: str,
        table_id: str,
        name: str,
        category_ids: Set[str],
        category_path: List[str],
    ) -> None:
        key: TableKey = (db_id, table_id)
        known_db_ids.add(db_id)
        existing = table_records_by_key.get(key)
        if existing is None:
            table_records_by_key[key] = {
                "db_id": db_id,
                "table_id": table_id,
                "name": name or table_id,
                "category_ids": sorted(category_ids),
                "category_path": list(category_path),
            }
        else:
            merged_cats = set(existing["category_ids"]) | category_ids
            existing["category_ids"] = sorted(merged_cats)
            if not existing["category_path"] and category_path:
                existing["category_path"] = list(category_path)
            if existing["name"] == table_id and name:
                existing["name"] = name

    # Detect whether any node contains a nested `children` list.
    # 检测是否存在包含嵌套 `children` 列表的树节点。
    uses_nested = any(isinstance(n, Mapping) and isinstance(n.get("children"), list) for n in nodes_list)

    if uses_nested:
        def _walk(
            node: Mapping[str, Any],
            inherited_db_id: Optional[str],
            ancestor_cat_ids: List[str],
            ancestor_cat_names: List[str],
        ) -> None:
            if not isinstance(node, Mapping):
                raise PlanValidationError(
                    field="catalog_nodes",
                    code="INVALID_CATALOG_NODE",
                    message="目录节点必须是字典 / Catalog node must be a dict",
                )
            children = node.get("children")
            has_children_key = isinstance(children, list)
            node_type = _infer_node_type(node, has_children_key)
            raw_db_id = node.get("db_id")
            db_id = raw_db_id.strip() if isinstance(raw_db_id, str) and raw_db_id.strip() else inherited_db_id
            nid = _node_identifier(node)
            display_name = _node_display_name(node, fallback=nid or "")

            next_cat_ids = list(ancestor_cat_ids)
            next_cat_names = list(ancestor_cat_names)

            if node_type == "db":
                if db_id:
                    known_db_ids.add(db_id)
                elif nid:
                    db_id = nid
                    known_db_ids.add(db_id)
                if has_children_key:
                    for child in children:
                        _walk(child, db_id, next_cat_ids, next_cat_names)
                return

            if node_type == "category":
                cat_id = None
                for key in ("category_id", "node_id", "id"):
                    val = node.get(key)
                    if isinstance(val, str) and val.strip():
                        cat_id = val.strip()
                        break
                if cat_id:
                    known_category_ids.add(cat_id)
                    if db_id:
                        known_scoped_categories.add((db_id, cat_id))
                    next_cat_ids.append(cat_id)
                if display_name:
                    next_cat_names.append(display_name)
                if has_children_key:
                    for child in children:
                        _walk(child, db_id, next_cat_ids, next_cat_names)
                return

            # Table node / 表节点
            if not db_id:
                raise PlanValidationError(
                    field="db_id",
                    code="INVALID_CATALOG_NODE",
                    message=f"表节点缺少 db_id / Table node missing db_id: {node}",
                )
            table_id_raw = node.get("table_id") or nid
            table_id = _normalize_non_empty_str(table_id_raw, field="table_id", code="INVALID_CATALOG_NODE")
            cat_set = set(next_cat_ids)
            explicit_cat = node.get("category_id")
            if isinstance(explicit_cat, str) and explicit_cat.strip():
                cid = explicit_cat.strip()
                cat_set.add(cid)
                known_category_ids.add(cid)
                known_scoped_categories.add((db_id, cid))
            path_override = node.get("category_path") or node.get("path")
            final_path = next_cat_names
            if not final_path and isinstance(path_override, list):
                final_path = [str(p).strip() for p in path_override if str(p).strip()]
            elif not final_path and isinstance(path_override, str) and path_override.strip():
                final_path = [p.strip() for p in path_override.split("/") if p.strip()]
            _record_table(db_id, table_id, display_name or table_id, cat_set, final_path)

        for root in nodes_list:
            _walk(root, None, [], [])
    else:
        # Flat node list: index by (db_id, node_id) and walk `parent_id` with cycle protection.
        # 扁平节点列表：按 (db_id, node_id) 建立索引，并带环检测地向上遍历 `parent_id`。
        nodes_by_scoped_id: Dict[Tuple[str, str], Mapping[str, Any]] = {}
        nodes_by_id: Dict[str, List[Mapping[str, Any]]] = {}

        for node in nodes_list:
            if not isinstance(node, Mapping):
                raise PlanValidationError(
                    field="catalog_nodes",
                    code="INVALID_CATALOG_NODE",
                    message="目录节点必须是字典 / Catalog node must be a dict",
                )
            node_type = _infer_node_type(node, False)
            raw_db_id = node.get("db_id")
            db_id = raw_db_id.strip() if isinstance(raw_db_id, str) and raw_db_id.strip() else None
            nid = _node_identifier(node)
            if db_id:
                known_db_ids.add(db_id)
            elif node_type == "db" and nid:
                db_id = nid
                known_db_ids.add(db_id)
            if node_type == "category":
                cat_id = None
                for key in ("category_id", "node_id", "id"):
                    val = node.get(key)
                    if isinstance(val, str) and val.strip():
                        cat_id = val.strip()
                        break
                if cat_id:
                    known_category_ids.add(cat_id)
                    if db_id:
                        known_scoped_categories.add((db_id, cat_id))
            if nid:
                nodes_by_id.setdefault(nid, []).append(node)
                if db_id:
                    nodes_by_scoped_id[(db_id, nid)] = node

        def _find_parent(db_id: Optional[str], parent_id: str) -> Optional[Mapping[str, Any]]:
            if db_id and (db_id, parent_id) in nodes_by_scoped_id:
                return nodes_by_scoped_id[(db_id, parent_id)]
            candidates = nodes_by_id.get(parent_id) or []
            if len(candidates) == 1:
                return candidates[0]
            return None

        for node in nodes_list:
            if _infer_node_type(node, False) != "table":
                continue
            raw_db_id = node.get("db_id")
            db_id = raw_db_id.strip() if isinstance(raw_db_id, str) and raw_db_id.strip() else None
            nid = _node_identifier(node)
            table_id_raw = node.get("table_id") or nid
            table_id = _normalize_non_empty_str(table_id_raw, field="table_id", code="INVALID_CATALOG_NODE")
            display_name = _node_display_name(node, fallback=table_id)

            cat_ids: Set[str] = set()
            cat_names_rev: List[str] = []

            explicit_cat = node.get("category_id")
            if isinstance(explicit_cat, str) and explicit_cat.strip():
                cid = explicit_cat.strip()
                cat_ids.add(cid)
                known_category_ids.add(cid)
                if db_id:
                    known_scoped_categories.add((db_id, cid))

            # Traverse parent chain upwards. / 向上遍历父节点链。
            visited: Set[str] = set()
            parent_id = node.get("parent_id")
            while isinstance(parent_id, str) and parent_id.strip():
                pid = parent_id.strip()
                if pid in visited:
                    break
                visited.add(pid)
                parent = _find_parent(db_id, pid)
                if parent is None:
                    # Still record unknown parent_id as category reference if non-db.
                    # 若父节点未找到且非库节点，仍将未知 parent_id 记录为分类引用。
                    cat_ids.add(pid)
                    break
                p_type = _infer_node_type(parent, False)
                p_db = parent.get("db_id")
                if not db_id and isinstance(p_db, str) and p_db.strip():
                    db_id = p_db.strip()
                if p_type == "db":
                    if not db_id:
                        p_nid = _node_identifier(parent)
                        if p_nid:
                            db_id = p_nid
                    break
                if p_type == "category":
                    p_cid = None
                    for key in ("category_id", "node_id", "id"):
                        val = parent.get(key)
                        if isinstance(val, str) and val.strip():
                            p_cid = val.strip()
                            break
                    if p_cid:
                        cat_ids.add(p_cid)
                        known_category_ids.add(p_cid)
                        if db_id:
                            known_scoped_categories.add((db_id, p_cid))
                    p_name = _node_display_name(parent)
                    if p_name:
                        cat_names_rev.append(p_name)
                parent_id = parent.get("parent_id")

            if not db_id:
                raise PlanValidationError(
                    field="db_id",
                    code="INVALID_CATALOG_NODE",
                    message=f"表节点缺少 db_id / Table node missing db_id: {node}",
                )

            cat_path = list(reversed(cat_names_rev))
            path_override = node.get("category_path") or node.get("path")
            if not cat_path and isinstance(path_override, list):
                cat_path = [str(p).strip() for p in path_override if str(p).strip()]
            elif not cat_path and isinstance(path_override, str) and path_override.strip():
                cat_path = [p.strip() for p in path_override.split("/") if p.strip()]
            _record_table(db_id, table_id, display_name, cat_ids, cat_path)

    records = sorted(table_records_by_key.values(), key=lambda r: (r["db_id"], r["table_id"]))
    return records, known_db_ids, known_category_ids, known_scoped_categories


def resolve_selection(
    catalog_nodes: Sequence[Mapping[str, Any]],
    rules: Optional[Mapping[str, Any]],
    *,
    strict: bool = False,
) -> List[TableRef]:
    """
    Resolve overlapping db/category/table selection rules into deduplicated whole tables.
    将可能重叠的库/分类/表选择规则解析为去重且排序后的整表引用列表。

    Supported keys in `rules` / `rules` 支持的顶层键（白名单）:
        - `db_ids`: list of database ID strings selecting all tables in those databases.
          数据库 ID 字符串列表，选择对应库下的全部表。
        - `category_ids`: list of category ID strings or `{"db_id", "category_id"}` dicts
          selecting all descendant tables under those categories.
          分类 ID 字符串或 `{"db_id", "category_id"}` 字典列表，选择对应分类下的全部后代表。
        - `tables`: list of explicit `{"db_id", "table_id"}` whole-table dicts.
          显式整表引用 `{"db_id", "table_id"}` 字典列表。
        - `exclude_tables`: optional list of `{"db_id", "table_id"}` dicts to subtract.
          可选排除表 `{"db_id", "table_id"}` 字典列表。

    Unknown top-level keys raise `PlanValidationError(code="UNKNOWN_RULE_KEY")`, and any
    forbidden dimension-cropping keys raise `PlanValidationError(code="FORBIDDEN_CROP_FIELD")`.
    未知顶层键抛出 `PlanValidationError(code="UNKNOWN_RULE_KEY")`，禁用维度裁剪字段抛出
    `PlanValidationError(code="FORBIDDEN_CROP_FIELD")`。

    When `strict=False` (default), explicit `tables` entries are preserved even if absent
    from the current catalog snapshot (keeping plans isolated from snapshot churn).
    When `strict=True`, unknown `db_ids`, `category_ids`, or `tables` raise `PlanValidationError`.
    `strict=False`（默认）时保留不在当前目录快照中的显式 `tables` 引用（保持方案与快照解耦）；
    `strict=True` 时遇到未知的 `db_ids`、`category_ids` 或 `tables` 会抛出 `PlanValidationError`。
    """
    normalized_rules = _normalize_selected_rules(rules)
    records, known_db_ids, known_cat_ids, known_scoped_cats = _index_catalog(catalog_nodes)
    known_table_keys: Set[TableKey] = {(r["db_id"], r["table_id"]) for r in records}

    selected: Set[TableKey] = set()

    # 1. Whole-database selections / 整库选择
    db_ids_raw = normalized_rules.get("db_ids")
    if db_ids_raw is not None:
        if isinstance(db_ids_raw, (str, bytes, Mapping)):
            raise PlanValidationError("db_ids", "INVALID_RULES", "db_ids 必须是列表 / must be a list")
        db_ids = [_normalize_non_empty_str(d, "db_ids", "INVALID_RULES") for d in db_ids_raw]
        db_id_set = set(db_ids)
        if strict:
            unknown = sorted(db_id_set - known_db_ids)
            if unknown:
                raise PlanValidationError(
                    field="db_ids",
                    code="UNKNOWN_SELECTION_REF",
                    message=f"未知数据库 ID / Unknown db_ids: {unknown}",
                )
        for rec in records:
            if rec["db_id"] in db_id_set:
                selected.add((rec["db_id"], rec["table_id"]))

    # 2. Category selections (supports global string id or db-scoped dict)
    # 分类选择（支持全局字符串 ID 或限定库范围的字典）
    cat_ids_raw = normalized_rules.get("category_ids")
    if cat_ids_raw is not None:
        if isinstance(cat_ids_raw, (str, bytes, Mapping)):
            raise PlanValidationError("category_ids", "INVALID_RULES", "category_ids 必须是列表 / must be a list")
        global_cats: Set[str] = set()
        scoped_cats: Set[Tuple[str, str]] = set()
        for item in cat_ids_raw:
            if isinstance(item, str):
                global_cats.add(_normalize_non_empty_str(item, "category_ids", "INVALID_RULES"))
            elif isinstance(item, Mapping):
                validate_no_crop_fields(item, path_prefix="selected_rules.category_ids")
                c_db = _normalize_non_empty_str(item.get("db_id"), "db_id", "INVALID_RULES")
                c_id = _normalize_non_empty_str(item.get("category_id"), "category_id", "INVALID_RULES")
                scoped_cats.add((c_db, c_id))
            else:
                raise PlanValidationError(
                    field="category_ids",
                    code="INVALID_RULES",
                    message="category_ids 元素必须是字符串或包含 db_id/category_id 的字典 / invalid category ref",
                )
        if strict:
            unknown_global = sorted(global_cats - known_cat_ids)
            unknown_scoped = sorted(scoped_cats - known_scoped_cats)
            if unknown_global or unknown_scoped:
                raise PlanValidationError(
                    field="category_ids",
                    code="UNKNOWN_SELECTION_REF",
                    message=(
                        f"未知分类 ID / Unknown category_ids: global={unknown_global}, scoped={unknown_scoped}"
                    ),
                )
        for rec in records:
            rec_cats = set(rec["category_ids"])
            if rec_cats & global_cats or any(
                rec["db_id"] == c_db and c_id in rec_cats for c_db, c_id in scoped_cats
            ):
                selected.add((rec["db_id"], rec["table_id"]))

    # 3. Explicit individual whole-table selections / 显式单表整表选择
    explicit_tables = dedupe_tables(normalized_rules.get("tables"))
    for ref in explicit_tables:
        key = (ref["db_id"], ref["table_id"])
        if strict and key not in known_table_keys:
            raise PlanValidationError(
                field="tables",
                code="UNKNOWN_SELECTION_REF",
                message=f"未知表引用 / Unknown table ref: {ref}",
            )
        selected.add(key)

    # 4. Optional exclusions / 可选排除项
    exclude_tables = dedupe_tables(normalized_rules.get("exclude_tables"))
    for ref in exclude_tables:
        selected.discard((ref["db_id"], ref["table_id"]))

    return [{"db_id": db_id, "table_id": table_id} for db_id, table_id in sorted(selected)]


def search_catalog_tables(
    catalog_nodes: Sequence[Mapping[str, Any]],
    query: str = "",
    *,
    db_id: Optional[str] = None,
    category_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Search catalog tables by case-insensitive substring across name, ID, and category path.
    按名称、ID 及分类路径进行大小写不敏感子串搜索，返回匹配的表描述列表。
    """
    if not isinstance(query, str):
        raise PlanValidationError("query", "INVALID_QUERY", "query 必须是字符串 / must be a string")
    records, _, _, _ = _index_catalog(catalog_nodes)
    q = query.strip().casefold()
    db_filter = db_id.strip() if isinstance(db_id, str) and db_id.strip() else None
    cat_filter = category_id.strip() if isinstance(category_id, str) and category_id.strip() else None

    matches: List[Dict[str, Any]] = []
    for rec in records:
        if db_filter and rec["db_id"] != db_filter:
            continue
        if cat_filter and cat_filter not in rec["category_ids"]:
            continue
        if q:
            haystack = " ".join([
                rec["db_id"],
                rec["table_id"],
                rec["name"],
                *rec["category_ids"],
                *rec["category_path"],
            ]).casefold()
            if q not in haystack:
                continue
        matches.append(copy.deepcopy(rec))
    return matches


def select_all_tables(
    current_tables: Optional[Iterable[Mapping[str, Any]]],
    candidate_tables: Iterable[Mapping[str, Any]],
) -> List[TableRef]:
    """
    Add all `candidate_tables` to `current_tables`, returning a deduplicated sorted list.
    将 `candidate_tables` 全部加入当前选择，返回去重且排序后的整表引用列表。
    """
    current = _dedupe_table_entries(current_tables, allow_extra=True)
    candidates = _dedupe_table_entries(candidate_tables, allow_extra=True)
    merged: Set[TableKey] = {(t["db_id"], t["table_id"]) for t in current}
    merged.update((t["db_id"], t["table_id"]) for t in candidates)
    return [{"db_id": d, "table_id": t} for d, t in sorted(merged)]


def invert_selection(
    current_tables: Optional[Iterable[Mapping[str, Any]]],
    candidate_tables: Iterable[Mapping[str, Any]],
) -> List[TableRef]:
    """
    Toggle selection within `candidate_tables` while keeping selections outside candidates intact.
    仅在 `candidate_tables` 范围内反选，同时保留候选范围外的已选表。
    """
    current_keys: Set[TableKey] = {
        (t["db_id"], t["table_id"]) for t in _dedupe_table_entries(current_tables, allow_extra=True)
    }
    candidate_keys: Set[TableKey] = {
        (t["db_id"], t["table_id"]) for t in _dedupe_table_entries(candidate_tables, allow_extra=True)
    }
    updated = (current_keys - candidate_keys) | (candidate_keys - current_keys)
    return [{"db_id": d, "table_id": t} for d, t in sorted(updated)]


def clear_selection(
    current_tables: Optional[Iterable[Mapping[str, Any]]] = None,
    candidate_tables: Optional[Iterable[Mapping[str, Any]]] = None,
) -> List[TableRef]:
    """
    Clear all selected tables, or only remove `candidate_tables` when provided.
    清空全部已选表；若提供 `candidate_tables`，则仅移除候选范围内的已选表。
    """
    if candidate_tables is None:
        return []
    current_keys: Set[TableKey] = {
        (t["db_id"], t["table_id"]) for t in _dedupe_table_entries(current_tables, allow_extra=True)
    }
    candidate_keys: Set[TableKey] = {
        (t["db_id"], t["table_id"]) for t in _dedupe_table_entries(candidate_tables, allow_extra=True)
    }
    remaining = current_keys - candidate_keys
    return [{"db_id": d, "table_id": t} for d, t in sorted(remaining)]


# ---------------------------------------------------------------------------
# PlanStore persistence / 方案持久化存储
# ---------------------------------------------------------------------------

# 每次请求都会新建一个 PlanStore，所以锁要共用，否则同时保存会互相覆盖
# Every request makes a new PlanStore, so they share one lock. Otherwise two saves at once overwrite each other
_LOCK = threading.RLock()


class PlanStore:
    """
    Thread-safe, atomically persisted store for saved selection plans.
    线程安全、支持原子写入的已保存选择方案存储。

    Only reads and writes `plans_path` (plus a temporary file in the same directory
    for atomic replacement). Deleting a plan never touches external raw data or history.
    仅读写 `plans_path`（及同目录临时文件用于原子替换）；删除方案绝不影响外部原始数据或历史。
    """

    def __init__(self, plans_path: Union[str, Path]) -> None:
        self.plans_path = Path(plans_path)
        self._lock = _LOCK

    def _reject_extra_fields(self, extra_fields: Mapping[str, Any]) -> None:
        """
        Reject forbidden crop fields and unknown keyword arguments on write operations.
        在写操作中拒绝禁用裁剪字段及未知关键字参数。
        """
        if not extra_fields:
            return
        validate_no_crop_fields(extra_fields)
        first_key = sorted(str(k) for k in extra_fields.keys())[0]
        raise PlanValidationError(
            field=first_key,
            code="UNEXPECTED_FIELD",
            message=f"不支持的字段 '{first_key}' / Unsupported field '{first_key}'",
        )

    def _validate_loaded_plan(self, key: Any, record: Any) -> Dict[str, Any]:
        """
        Validate a single persisted plan entry read from disk.
        校验从磁盘读取的单条持久化方案记录。
        """
        if not isinstance(key, str) or not key.strip():
            raise PlanCorruptionError(self.plans_path, "方案索引键非法 / Invalid plan_id key in store")
        if not isinstance(record, Mapping):
            raise PlanCorruptionError(self.plans_path, f"方案记录不是字典 / Plan record '{key}' is not a dict")
        missing = sorted(_PLAN_KEYS - set(record.keys()))
        if missing:
            raise PlanCorruptionError(
                self.plans_path,
                f"方案 '{key}' 缺少必需字段 {missing} / Plan '{key}' missing required keys {missing}",
            )
        try:
            validate_no_crop_fields(record)
            plan_id = _normalize_non_empty_str(record["plan_id"], "plan_id", "INVALID_PLAN_ID")
            if plan_id != key:
                raise PlanCorruptionError(
                    self.plans_path,
                    f"方案键与 plan_id 不一致 / Key '{key}' does not match plan_id '{plan_id}'",
                )
            name = _normalize_plan_name(record["name"])
            description = _normalize_description(record["description"])
            tables = dedupe_tables(record["tables"])
            selected_rules = _normalize_selected_rules(record["selected_rules"])
            created_at = _normalize_non_empty_str(record["created_at"], "created_at", "INVALID_TIMESTAMP")
            updated_at = _normalize_non_empty_str(record["updated_at"], "updated_at", "INVALID_TIMESTAMP")
        except PlanValidationError as exc:
            raise PlanCorruptionError(
                self.plans_path,
                f"方案 '{key}' 数据校验失败: {exc.message} / Corrupted plan '{key}': {exc.message}",
            ) from exc

        return {
            "plan_id": plan_id,
            "name": name,
            "description": description,
            "tables": tables,
            "selected_rules": selected_rules,
            "created_at": created_at,
            "updated_at": updated_at,
        }

    def _load_unlocked(self) -> Dict[str, Dict[str, Any]]:
        """
        Load and validate all plans from disk (caller must hold `self._lock`).
        从磁盘加载并校验全部方案（调用方须持有 `self._lock`）。
        """
        if not self.plans_path.exists():
            return {}
        try:
            raw_text = self.plans_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise PlanCorruptionError(
                self.plans_path,
                f"无法读取方案文件 / Unable to read plans file: {exc}",
            ) from exc

        if not raw_text.strip():
            raise PlanCorruptionError(
                self.plans_path,
                "方案文件为空 / Plans file is empty",
            )

        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise PlanCorruptionError(
                self.plans_path,
                f"方案 JSON 解析失败 / Invalid JSON in plans file: {exc}",
            ) from exc

        if not isinstance(payload, Mapping):
            raise PlanCorruptionError(
                self.plans_path,
                "方案文件根节点必须是 JSON 对象 / Plans file root must be a JSON object",
            )

        version = payload.get("schema_version")
        if version is not None and (type(version) is not int or version != SCHEMA_VERSION):
            raise PlanCorruptionError(
                self.plans_path,
                f"不支持的 schema_version: {version!r} / Unsupported schema_version: {version!r}",
            )

        raw_plans = payload.get("plans")
        if not isinstance(raw_plans, Mapping):
            raise PlanCorruptionError(
                self.plans_path,
                "缺少有效的 'plans' 对象 / Missing valid 'plans' object in plans file",
            )

        plans: Dict[str, Dict[str, Any]] = {}
        seen_names: Set[str] = set()
        for key, record in raw_plans.items():
            plan = self._validate_loaded_plan(key, record)
            name_key = plan["name"].casefold()
            if name_key in seen_names:
                raise PlanCorruptionError(
                    self.plans_path,
                    f"磁盘中存在重复方案名 '{plan['name']}' / Duplicate plan name '{plan['name']}' on disk",
                )
            seen_names.add(name_key)
            plans[plan["plan_id"]] = plan
        return plans

    def _save_unlocked(self, plans: Dict[str, Dict[str, Any]]) -> None:
        """
        Atomically write all plans to disk via temp file + fsync + os.replace.
        通过同目录临时文件 + fsync + os.replace 原子写入全部方案。
        """
        payload = {
            "schema_version": SCHEMA_VERSION,
            "plans": plans,
        }
        serialized = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        parent = self.plans_path.parent
        parent.mkdir(parents=True, exist_ok=True)

        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(parent),
                prefix=f".{self.plans_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(serialized)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(str(tmp_path), str(self.plans_path))
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def _check_unique_name(
        self,
        plans: Mapping[str, Mapping[str, Any]],
        name: str,
        *,
        exclude_plan_id: Optional[str] = None,
    ) -> None:
        """
        Enforce case-insensitive trimmed uniqueness for plan names.
        强制执行方案名称的大小写不敏感（去首尾空白）唯一性校验。
        """
        target = name.casefold()
        for pid, plan in plans.items():
            if exclude_plan_id is not None and pid == exclude_plan_id:
                continue
            if plan["name"].strip().casefold() == target:
                raise PlanValidationError(
                    field="name",
                    code="DUPLICATE_PLAN_NAME",
                    message=f"方案名称已存在 '{name}' / Plan name already exists: '{name}'",
                )

    def create_plan(
        self,
        name: str,
        tables: Optional[Iterable[Mapping[str, Any]]] = None,
        description: str = "",
        selected_rules: Optional[Mapping[str, Any]] = None,
        plan_id: Optional[str] = None,
        **extra_fields: Any,
    ) -> Dict[str, Any]:
        """
        Create and persist a new saved selection plan.
        创建并持久化新的已保存选择方案。
        """
        self._reject_extra_fields(extra_fields)
        clean_name = _normalize_plan_name(name)
        clean_desc = _normalize_description(description)
        clean_tables = dedupe_tables(tables)
        clean_rules = _normalize_selected_rules(selected_rules)

        if plan_id is not None:
            clean_id = _normalize_non_empty_str(plan_id, field="plan_id", code="INVALID_PLAN_ID")
        else:
            clean_id = _new_plan_id()

        with self._lock:
            # Always load first so corrupt files are never silently overwritten.
            # 总是先读取磁盘，防止损坏文件被静默覆盖。
            plans = self._load_unlocked()
            self._check_unique_name(plans, clean_name)
            if clean_id in plans:
                raise PlanValidationError(
                    field="plan_id",
                    code="DUPLICATE_PLAN_ID",
                    message=f"方案 ID 已存在 '{clean_id}' / Plan ID already exists: '{clean_id}'",
                )
            now = _utc_now_iso()
            record: Dict[str, Any] = {
                "plan_id": clean_id,
                "name": clean_name,
                "description": clean_desc,
                "tables": clean_tables,
                "selected_rules": clean_rules,
                "created_at": now,
                "updated_at": now,
            }
            plans[clean_id] = record
            self._save_unlocked(plans)
            return copy.deepcopy(record)

    def get_plan(self, plan_id: str) -> Dict[str, Any]:
        """
        Retrieve a single saved plan by `plan_id`.
        根据 `plan_id` 获取单条已保存方案。
        """
        with self._lock:
            plans = self._load_unlocked()
            if plan_id not in plans:
                raise PlanNotFoundError(plan_id)
            return copy.deepcopy(plans[plan_id])

    def list_plans(self) -> List[Dict[str, Any]]:
        """
        Return all saved plans sorted deterministically by `(created_at, name, plan_id)`.
        返回按 `(created_at, name, plan_id)` 稳定排序的全部已保存方案。
        """
        with self._lock:
            plans = self._load_unlocked()
            items = list(plans.values())
            items.sort(key=lambda p: (p["created_at"], p["name"].casefold(), p["plan_id"]))
            return copy.deepcopy(items)

    def update_plan(
        self,
        plan_id: str,
        name: Any = _UNSET,
        tables: Any = _UNSET,
        description: Any = _UNSET,
        selected_rules: Any = _UNSET,
        **extra_fields: Any,
    ) -> Dict[str, Any]:
        """
        Partially or fully update an existing plan while preserving `created_at`.
        局部或完整更新已有方案，保留原 `created_at`。
        """
        self._reject_extra_fields(extra_fields)
        with self._lock:
            # Always load first so corrupt files are never silently overwritten.
            # 总是先读取磁盘，防止损坏文件被静默覆盖。
            plans = self._load_unlocked()
            if plan_id not in plans:
                raise PlanNotFoundError(plan_id)
            existing = copy.deepcopy(plans[plan_id])

            if name is not _UNSET:
                new_name = _normalize_plan_name(name)
                self._check_unique_name(plans, new_name, exclude_plan_id=plan_id)
                existing["name"] = new_name
            if description is not _UNSET:
                existing["description"] = _normalize_description(description)
            if tables is not _UNSET:
                existing["tables"] = dedupe_tables(tables)
            if selected_rules is not _UNSET:
                existing["selected_rules"] = _normalize_selected_rules(selected_rules)

            existing["updated_at"] = _utc_now_iso()
            plans[plan_id] = existing
            self._save_unlocked(plans)
            return copy.deepcopy(existing)

    def delete_plan(self, plan_id: str) -> Dict[str, Any]:
        """
        Delete only the plan entry from `plans_path` without touching external files.
        仅从 `plans_path` 删除方案记录，绝不影响任何外部文件、原始表或历史目录。
        """
        with self._lock:
            plans = self._load_unlocked()
            if plan_id not in plans:
                raise PlanNotFoundError(plan_id)
            removed = plans.pop(plan_id)
            self._save_unlocked(plans)
            return copy.deepcopy(removed)

    def export_tables(self, plan_id: str) -> List[TableRef]:
        """
        Export a fresh canonical sorted, deduplicated table list for `plan_id`.
        导出 `plan_id` 对应的标准化排序、去重整表列表副本。
        """
        with self._lock:
            plans = self._load_unlocked()
            if plan_id not in plans:
                raise PlanNotFoundError(plan_id)
            return copy.deepcopy(plans[plan_id]["tables"])

    def validate_runnable(self, plan_id: str) -> Dict[str, Any]:
        """
        Ensure a plan exists and resolves to at least one whole table before execution.
        校验方案存在且至少包含一张整表，空选择禁止执行。
        """
        with self._lock:
            plans = self._load_unlocked()
            if plan_id not in plans:
                raise PlanNotFoundError(plan_id)
            plan = plans[plan_id]
            if not plan["tables"]:
                raise PlanValidationError(
                    field="tables",
                    code="EMPTY_PLAN_SELECTION",
                    message=(
                        f"方案 '{plan['name']}' 未选择任何表，无法执行 / "
                        f"Plan '{plan['name']}' has 0 selected tables and cannot run"
                    ),
                )
            return copy.deepcopy(plan)


__all__ = [
    "ALLOWED_RULE_KEYS",
    "FORBIDDEN_CROP_FIELDS",
    "SCHEMA_VERSION",
    "PlanValidationError",
    "PlanNotFoundError",
    "PlanCorruptionError",
    "PlanStore",
    "validate_no_crop_fields",
    "dedupe_tables",
    "resolve_selection",
    "search_catalog_tables",
    "select_all_tables",
    "invert_selection",
    "clear_selection",
]
