"""
Unit tests for the A10 saved selection plans core module (`plans.py`).
A10 已保存选择方案核心模块（`plans.py`）的单元测试。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from plans import (
    ALLOWED_RULE_KEYS,
    FORBIDDEN_CROP_FIELDS,
    SCHEMA_VERSION,
    PlanCorruptionError,
    PlanNotFoundError,
    PlanStore,
    PlanValidationError,
    clear_selection,
    dedupe_tables,
    invert_selection,
    resolve_selection,
    search_catalog_tables,
    select_all_tables,
    validate_no_crop_fields,
)


def _sample_nested_catalog() -> list[dict]:
    """
    Build a nested mock catalog tree for selection/search tests.
    构建用于选择与搜索测试的嵌套模拟目录树。
    """
    return [
        {
            "db_id": "3",
            "node_id": "db_3",
            "name": "年度数据",
            "node_type": "db",
            "children": [
                {
                    "node_id": "cat_macro",
                    "name": "宏观经济",
                    "node_type": "category",
                    "children": [
                        {
                            "node_id": "cat_pop",
                            "name": "人口",
                            "node_type": "category",
                            "children": [
                                {"table_id": "tbl_pop_total", "name": "总人口", "node_type": "table"},
                                {"table_id": "tbl_pop_birth", "name": "出生率", "node_type": "table"},
                            ],
                        },
                        {
                            "node_id": "shared_cat",
                            "name": "价格指数",
                            "node_type": "category",
                            "children": [
                                {"table_id": "tbl_cpi", "name": "居民消费价格指数", "node_type": "table"},
                            ],
                        },
                    ],
                },
                {
                    "node_id": "cat_trade",
                    "name": "国内贸易",
                    "node_type": "category",
                    "children": [
                        {"table_id": "tbl_retail", "name": "社会消费品零售总额", "node_type": "table"},
                    ],
                },
            ],
        },
        {
            "db_id": "6",
            "node_id": "db_6",
            "name": "分省年度数据",
            "node_type": "db",
            "children": [
                {
                    "node_id": "shared_cat",
                    "name": "价格指数",
                    "node_type": "category",
                    "children": [
                        {"table_id": "tbl_prov_cpi", "name": "分省居民消费价格指数", "node_type": "table"},
                    ],
                },
            ],
        },
    ]


def _sample_flat_catalog() -> list[dict]:
    """
    Build a flat mock catalog list using `parent_id` references.
    构建使用 `parent_id` 引用的扁平模拟目录列表。
    """
    return [
        {"db_id": "3", "node_id": "db_3", "name": "年度数据", "node_type": "db", "parent_id": None},
        {"db_id": "3", "node_id": "cat_macro", "name": "宏观经济", "node_type": "category", "parent_id": "db_3"},
        {"db_id": "3", "node_id": "cat_pop", "name": "人口", "node_type": "category", "parent_id": "cat_macro"},
        {
            "db_id": "3",
            "node_id": "tbl_pop_total",
            "table_id": "tbl_pop_total",
            "name": "总人口",
            "node_type": "table",
            "parent_id": "cat_pop",
        },
        {
            "db_id": "3",
            "node_id": "tbl_pop_birth",
            "table_id": "tbl_pop_birth",
            "name": "出生率",
            "node_type": "table",
            "parent_id": "cat_pop",
        },
        {"db_id": "6", "node_id": "db_6", "name": "分省年度数据", "node_type": "db", "parent_id": None},
        {"db_id": "6", "node_id": "cat_price", "name": "价格指数", "node_type": "category", "parent_id": "db_6"},
        {
            "db_id": "6",
            "node_id": "tbl_prov_cpi",
            "table_id": "tbl_prov_cpi",
            "name": "分省CPI",
            "node_type": "table",
            "parent_id": "cat_price",
        },
    ]


class TestPlanStoreCRUDAndPersistence(unittest.TestCase):
    """CRUD, reload persistence, and isolation tests / 增删改查、重载持久化与隔离测试。"""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.plans_path = self.root / "plans" / "saved_plans.json"
        self.store = PlanStore(self.plans_path)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_empty_store_does_not_create_file(self) -> None:
        """
        Listing plans before first write returns [] without creating a file.
        首次写入前列出方案返回空列表且不创建文件。
        """
        self.assertEqual(self.store.list_plans(), [])
        self.assertFalse(self.plans_path.exists())
        with self.assertRaises(PlanNotFoundError) as ctx:
            self.store.get_plan("missing")
        err_dict = ctx.exception.to_dict()
        self.assertEqual(err_dict["code"], "PLAN_NOT_FOUND")
        self.assertEqual(err_dict["plan_id"], "missing")

    def test_crud_and_reload_persistence(self) -> None:
        """
        Create, read, update, reload in a new PlanStore, export, and delete.
        覆盖创建、读取、更新、新实例重载持久化、导出与删除完整流程。
        """
        rules = {"db_ids": ["3"], "category_ids": ["cat_pop"]}
        created = self.store.create_plan(
            name="  核心宏观  ",
            tables=[
                {"db_id": "6", "table_id": "tbl_prov_cpi"},
                {"db_id": "3", "table_id": "tbl_pop_total"},
                {"db_id": "3", "table_id": "tbl_pop_total"},
            ],
            description="  月度检查用  ",
            selected_rules=rules,
        )
        # Mutating caller inputs must not affect stored plan. / 修改入参不得影响已保存方案。
        rules["db_ids"].append("99")

        self.assertEqual(created["name"], "核心宏观")
        self.assertEqual(created["description"], "月度检查用")
        self.assertEqual(
            created["tables"],
            [
                {"db_id": "3", "table_id": "tbl_pop_total"},
                {"db_id": "6", "table_id": "tbl_prov_cpi"},
            ],
        )
        self.assertEqual(created["selected_rules"], {"db_ids": ["3"], "category_ids": ["cat_pop"]})
        self.assertTrue(created["created_at"])
        self.assertEqual(created["created_at"], created["updated_at"])

        # Reopen with a brand new PlanStore instance. / 使用全新的 PlanStore 实例重新加载。
        reopened = PlanStore(self.plans_path)
        fetched = reopened.get_plan(created["plan_id"])
        self.assertEqual(fetched, created)
        self.assertEqual(len(reopened.list_plans()), 1)

        # Partial update preserves created_at and updates only specified fields.
        # 局部更新保留 created_at 并仅更新指定字段。
        updated = reopened.update_plan(
            created["plan_id"],
            name="  核心宏观-新版 ",
            tables=[{"db_id": "3", "table_id": "tbl_cpi"}],
        )
        self.assertEqual(updated["name"], "核心宏观-新版")
        self.assertEqual(updated["description"], "月度检查用")
        self.assertEqual(updated["tables"], [{"db_id": "3", "table_id": "tbl_cpi"}])
        self.assertEqual(updated["created_at"], created["created_at"])
        self.assertEqual(
            reopened.export_tables(created["plan_id"]),
            [{"db_id": "3", "table_id": "tbl_cpi"}],
        )

        # Verify on-disk JSON has schema_version and no leftover temp files.
        # 校验磁盘 JSON 包含 schema_version 且无残留临时文件。
        disk_data = json.loads(self.plans_path.read_text(encoding="utf-8"))
        self.assertEqual(disk_data["schema_version"], SCHEMA_VERSION)
        self.assertIn("核心宏观-新版", self.plans_path.read_text(encoding="utf-8"))
        tmp_files = list(self.plans_path.parent.glob("*.tmp"))
        self.assertEqual(tmp_files, [])

        # Delete plan and confirm reload shows empty list.
        # 删除方案并确认重载后为空列表。
        deleted = reopened.delete_plan(created["plan_id"])
        self.assertEqual(deleted["plan_id"], created["plan_id"])
        self.assertEqual(PlanStore(self.plans_path).list_plans(), [])
        with self.assertRaises(PlanNotFoundError):
            reopened.delete_plan(created["plan_id"])

    def test_delete_plan_leaves_external_files_untouched(self) -> None:
        """
        Deleting a plan must never touch mock raw tables, catalog snapshots, or history.
        删除方案绝不得影响模拟原始表、目录快照或抓取历史文件。
        """
        raw_file = self.root / "raw" / "3" / "tbl_pop_total.json"
        catalog_file = self.root / "catalog" / "snapshot.json"
        history_file = self.root / "history" / "run_001.json"
        for path, content in [
            (raw_file, '{"table_id": "tbl_pop_total", "rows": [1, 2, 3]}'),
            (catalog_file, '{"nodes": []}'),
            (history_file, '{"run_id": "run_001", "status": "done"}'),
        ]:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

        plan = self.store.create_plan(
            name="待删除方案",
            tables=[{"db_id": "3", "table_id": "tbl_pop_total"}],
        )
        self.store.delete_plan(plan["plan_id"])

        self.assertEqual(self.store.list_plans(), [])
        self.assertTrue(raw_file.exists())
        self.assertEqual(raw_file.read_text(encoding="utf-8"), '{"table_id": "tbl_pop_total", "rows": [1, 2, 3]}')
        self.assertTrue(catalog_file.exists())
        self.assertTrue(history_file.exists())

    def test_duplicate_and_blank_name_validation(self) -> None:
        """
        Reject blank/non-string names and case-insensitive duplicates; allow self-rename.
        拒绝空/非字符串名称及大小写不敏感重复名称；允许自身重命名。
        """
        for bad_name in ["", "   ", "\t\n", None, 123]:
            with self.assertRaises(PlanValidationError) as ctx:
                self.store.create_plan(name=bad_name, tables=[])  # type: ignore[arg-type]
            self.assertEqual(ctx.exception.field, "name")
            self.assertEqual(ctx.exception.code, "INVALID_PLAN_NAME")

        p1 = self.store.create_plan(name="Retail Plan", tables=[])
        self.store.create_plan(name="Population", tables=[])

        # Duplicate name (case-insensitive trimmed) rejected on create.
        # 创建时拒绝大小写不敏感（去首尾空白）的重复名称。
        with self.assertRaises(PlanValidationError) as ctx:
            self.store.create_plan(name="  retail plan  ", tables=[])
        self.assertEqual(ctx.exception.field, "name")
        self.assertEqual(ctx.exception.code, "DUPLICATE_PLAN_NAME")

        # Duplicate name rejected on update to another plan's name.
        # 更新为其他方案已有名称时拒绝。
        with self.assertRaises(PlanValidationError) as ctx:
            self.store.update_plan(p1["plan_id"], name="  POPULATION ")
        self.assertEqual(ctx.exception.code, "DUPLICATE_PLAN_NAME")

        # Keeping own name with different case/whitespace succeeds.
        # 保留自身名称（仅调整大小写或空白）允许通过。
        renamed = self.store.update_plan(p1["plan_id"], name="  RETAIL PLAN ")
        self.assertEqual(renamed["name"], "RETAIL PLAN")

    def test_empty_plan_runnable_check(self) -> None:
        """
        Saving an empty plan is allowed, but validate_runnable rejects 0 tables.
        允许保存空方案，但 validate_runnable 必须拒绝 0 张表的方案。
        """
        plan = self.store.create_plan(name="空草稿方案", tables=[])
        self.assertEqual(self.store.export_tables(plan["plan_id"]), [])
        with self.assertRaises(PlanValidationError) as ctx:
            self.store.validate_runnable(plan["plan_id"])
        self.assertEqual(ctx.exception.field, "tables")
        self.assertEqual(ctx.exception.code, "EMPTY_PLAN_SELECTION")

        # Updating with at least one table makes it runnable.
        # 更新为至少包含一张表后变为可执行状态。
        self.store.update_plan(plan["plan_id"], tables=[{"db_id": "3", "table_id": "tbl_pop_total"}])
        runnable = self.store.validate_runnable(plan["plan_id"])
        self.assertEqual(runnable["tables"], [{"db_id": "3", "table_id": "tbl_pop_total"}])

        # Clearing back to empty fails runnable check again.
        # 清空回 0 张表后再次无法通过可执行校验。
        self.store.update_plan(plan["plan_id"], tables=[])
        with self.assertRaises(PlanValidationError) as ctx2:
            self.store.validate_runnable(plan["plan_id"])
        self.assertEqual(ctx2.exception.code, "EMPTY_PLAN_SELECTION")

    def test_concurrent_creates_thread_safety(self) -> None:
        """
        Concurrent threads creating distinct plans must not lose any write.
        多线程并发创建不同方案时不得丢失任何写入。
        """
        errors: list[Exception] = []
        created_ids: list[str] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            try:
                p = self.store.create_plan(
                    name=f"Concurrent-{idx}",
                    tables=[{"db_id": "3", "table_id": f"tbl_{idx}"}],
                )
                with lock:
                    created_ids.append(p["plan_id"])
            except Exception as exc:  # pragma: no cover - captured for assertion
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(created_ids), 12)
        self.assertEqual(len(self.store.list_plans()), 12)


class TestDimensionCropRejection(unittest.TestCase):
    """Scheme C dimension-cropping rejection tests / 方案 C 禁用维度裁剪字段测试。"""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.plans_path = Path(self._tmpdir.name) / "plans.json"
        self.store = PlanStore(self.plans_path)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_all_forbidden_crop_fields_rejected_on_create_and_update(self) -> None:
        """
        Every forbidden crop key must raise PlanValidationError with field/code/message/to_dict.
        所有禁用裁剪字段均须抛出携带 field/code/message/to_dict 的 PlanValidationError。
        """
        expected_fields = {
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
        }
        self.assertEqual(set(FORBIDDEN_CROP_FIELDS), expected_fields)
        self.assertEqual(set(ALLOWED_RULE_KEYS), {"db_ids", "category_ids", "tables", "exclude_tables"})

        existing = self.store.create_plan("Valid", tables=[{"db_id": "3", "table_id": "t1"}])
        before_bytes = self.plans_path.read_bytes()
        catalog = _sample_nested_catalog()

        for field in sorted(expected_fields):
            # validate_no_crop_fields direct check
            # validate_no_crop_fields 直接校验
            with self.assertRaises(PlanValidationError) as ctx_direct:
                validate_no_crop_fields({field: "x"})
            self.assertEqual(ctx_direct.exception.field, field)
            self.assertEqual(ctx_direct.exception.code, "FORBIDDEN_CROP_FIELD")

            # resolve_selection rules check
            # resolve_selection 规则校验
            with self.assertRaises(PlanValidationError) as ctx_res:
                resolve_selection(catalog, {field: "x"})
            self.assertEqual(ctx_res.exception.field, field)
            self.assertEqual(ctx_res.exception.code, "FORBIDDEN_CROP_FIELD")

            # Top-level kwarg on create_plan
            # create_plan 顶层关键字参数
            with self.assertRaises(PlanValidationError) as ctx:
                self.store.create_plan("Bad", tables=[], **{field: [1]})
            err = ctx.exception
            self.assertIsInstance(err, ValueError)
            self.assertEqual(err.field, field)
            self.assertEqual(err.code, "FORBIDDEN_CROP_FIELD")
            self.assertTrue(err.message)
            self.assertEqual(
                err.to_dict(),
                {
                    "error": "PlanValidationError",
                    "field": field,
                    "code": "FORBIDDEN_CROP_FIELD",
                    "message": err.message,
                },
            )

            # Nested inside selected_rules (including inside a list)
            # 嵌套在 selected_rules 内（含列表中的字典）
            with self.assertRaises(PlanValidationError) as ctx_rules:
                self.store.create_plan("BadRules", tables=[], selected_rules={"filters": [{field: "x"}]})
            self.assertEqual(ctx_rules.exception.field, field)
            self.assertEqual(ctx_rules.exception.code, "FORBIDDEN_CROP_FIELD")

            # Nested inside an allowed rule key on selected_rules
            # 嵌套在 selected_rules 合法键内部
            with self.assertRaises(PlanValidationError) as ctx_allowed_nested:
                self.store.create_plan(
                    "BadAllowedNested",
                    tables=[],
                    selected_rules={"tables": [{"db_id": "3", "table_id": "t1", field: "x"}]},
                )
            self.assertEqual(ctx_allowed_nested.exception.field, field)
            self.assertEqual(ctx_allowed_nested.exception.code, "FORBIDDEN_CROP_FIELD")

            # Inside table entry dict
            # 位于表条目字典内
            with self.assertRaises(PlanValidationError) as ctx_tbl:
                self.store.update_plan(existing["plan_id"], tables=[{"db_id": "3", "table_id": "t1", field: "x"}])
            self.assertEqual(ctx_tbl.exception.field, field)
            self.assertEqual(ctx_tbl.exception.code, "FORBIDDEN_CROP_FIELD")

            # Top-level kwarg on update_plan
            # update_plan 顶层关键字参数
            with self.assertRaises(PlanValidationError) as ctx_upd:
                self.store.update_plan(existing["plan_id"], **{field: None})
            self.assertEqual(ctx_upd.exception.field, field)
            self.assertEqual(ctx_upd.exception.code, "FORBIDDEN_CROP_FIELD")

            # Inside selected_rules on update_plan
            # update_plan 的 selected_rules 内
            with self.assertRaises(PlanValidationError) as ctx_upd_rules:
                self.store.update_plan(existing["plan_id"], selected_rules={field: "x"})
            self.assertEqual(ctx_upd_rules.exception.field, field)
            self.assertEqual(ctx_upd_rules.exception.code, "FORBIDDEN_CROP_FIELD")

        # Case-insensitive check / 大小写不敏感检测
        with self.assertRaises(PlanValidationError) as ctx_ci:
            validate_no_crop_fields({"Start_Year": 2020})
        self.assertEqual(ctx_ci.exception.code, "FORBIDDEN_CROP_FIELD")

        # Existing file must be untouched after all rejected writes.
        # 所有被拒绝的写操作完成后，现有文件必须保持不变。
        self.assertEqual(self.plans_path.read_bytes(), before_bytes)

    def test_unknown_rule_keys_rejected_by_whitelist(self) -> None:
        """
        Unknown top-level keys in rules/selected_rules must be rejected by the whitelist.
        rules/selected_rules 中的未知顶层键必须被白名单校验拒绝。
        """
        catalog = _sample_nested_catalog()
        existing = self.store.create_plan("WhitelistBase", tables=[{"db_id": "3", "table_id": "t1"}])
        before_bytes = self.plans_path.read_bytes()

        for bad_key in ("filters", "custom_opt", "range_filter"):
            bad_rules = {"db_ids": ["3"], bad_key: "unexpected"}

            # Rejected in resolve_selection / resolve_selection 中拒绝
            with self.assertRaises(PlanValidationError) as ctx_res:
                resolve_selection(catalog, bad_rules)
            self.assertEqual(ctx_res.exception.field, bad_key)
            self.assertEqual(ctx_res.exception.code, "UNKNOWN_RULE_KEY")

            # Rejected in create_plan / create_plan 中拒绝
            with self.assertRaises(PlanValidationError) as ctx_create:
                self.store.create_plan("BadKeyPlan", tables=[], selected_rules=bad_rules)
            self.assertEqual(ctx_create.exception.field, bad_key)
            self.assertEqual(ctx_create.exception.code, "UNKNOWN_RULE_KEY")

            # Rejected in update_plan / update_plan 中拒绝
            with self.assertRaises(PlanValidationError) as ctx_update:
                self.store.update_plan(existing["plan_id"], selected_rules=bad_rules)
            self.assertEqual(ctx_update.exception.field, bad_key)
            self.assertEqual(ctx_update.exception.code, "UNKNOWN_RULE_KEY")

        # Existing file remains untouched after rejected writes. / 被拒绝写入后磁盘文件保持不变。
        self.assertEqual(self.plans_path.read_bytes(), before_bytes)


class TestSelectionResolutionAndHelpers(unittest.TestCase):
    """Deduplication, resolve_selection, and UI helper tests / 去重、规则解析及 UI 辅助函数测试。"""

    def test_dedupe_tables_canonical_sort_and_validation(self) -> None:
        """
        Deduplicate by trimmed (db_id, table_id) and reject malformed inputs.
        按去除空白后的 (db_id, table_id) 去重排序，并拒绝非法输入。
        """
        result = dedupe_tables([
            {"db_id": "6", "table_id": "b"},
            {"db_id": " 3 ", "table_id": " z "},
            {"db_id": "3", "table_id": "a"},
            {"db_id": "3", "table_id": "z"},
        ])
        self.assertEqual(
            result,
            [
                {"db_id": "3", "table_id": "a"},
                {"db_id": "3", "table_id": "z"},
                {"db_id": "6", "table_id": "b"},
            ],
        )

        with self.assertRaises(PlanValidationError):
            dedupe_tables("not-a-list")  # type: ignore[arg-type]
        with self.assertRaises(PlanValidationError):
            dedupe_tables([{"db_id": "3", "table_id": "  "}])
        with self.assertRaises(PlanValidationError):
            dedupe_tables([{"db_id": "3", "table_id": "t1", "unexpected": True}])

    def test_resolve_selection_nested_overlapping_and_scoped(self) -> None:
        """
        Overlapping db + parent category + child category + explicit table deduplicate cleanly.
        重叠的整库、父分类、子分类与显式单表选择应正确去重。
        """
        catalog = _sample_nested_catalog()
        rules = {
            "db_ids": ["3"],
            "category_ids": ["cat_macro", "cat_pop", {"db_id": "6", "category_id": "shared_cat"}],
            "tables": [{"db_id": "3", "table_id": "tbl_pop_total"}],
        }
        resolved = resolve_selection(catalog, rules)
        self.assertEqual(
            resolved,
            [
                {"db_id": "3", "table_id": "tbl_cpi"},
                {"db_id": "3", "table_id": "tbl_pop_birth"},
                {"db_id": "3", "table_id": "tbl_pop_total"},
                {"db_id": "3", "table_id": "tbl_retail"},
                {"db_id": "6", "table_id": "tbl_prov_cpi"},
            ],
        )

        # Scoped category only matches its own database.
        # 限定库范围的分类仅匹配其所属数据库。
        scoped = resolve_selection(catalog, {"category_ids": [{"db_id": "6", "category_id": "shared_cat"}]})
        self.assertEqual(scoped, [{"db_id": "6", "table_id": "tbl_prov_cpi"}])

        # Exclusions subtract selected tables.
        # 排除表列表从已选结果中移除对应表。
        excluded = resolve_selection(
            catalog,
            {"db_ids": ["3"], "exclude_tables": [{"db_id": "3", "table_id": "tbl_retail"}]},
        )
        self.assertNotIn({"db_id": "3", "table_id": "tbl_retail"}, excluded)
        self.assertEqual(len(excluded), 3)

        # Non-strict preserves explicit tables absent from snapshot; strict rejects them.
        # 非严格模式保留快照中不存在的显式表；严格模式抛出校验错误。
        extra_rule = {"tables": [{"db_id": "9", "table_id": "tbl_future"}]}
        self.assertEqual(resolve_selection(catalog, extra_rule), [{"db_id": "9", "table_id": "tbl_future"}])
        with self.assertRaises(PlanValidationError) as ctx:
            resolve_selection(catalog, extra_rule, strict=True)
        self.assertEqual(ctx.exception.code, "UNKNOWN_SELECTION_REF")

    def test_resolve_selection_flat_catalog_and_cycle_guard(self) -> None:
        """
        Flat parent_id catalog trees resolve descendants and survive parent cycles.
        扁平 parent_id 目录树可解析后代表并在父链成环时安全终止。
        """
        flat = _sample_flat_catalog()
        resolved = resolve_selection(flat, {"category_ids": ["cat_macro"]})
        self.assertEqual(
            resolved,
            [
                {"db_id": "3", "table_id": "tbl_pop_birth"},
                {"db_id": "3", "table_id": "tbl_pop_total"},
            ],
        )

        cyclic = [
            {"db_id": "3", "node_id": "c1", "node_type": "category", "parent_id": "c2"},
            {"db_id": "3", "node_id": "c2", "node_type": "category", "parent_id": "c1"},
            {"db_id": "3", "node_id": "t1", "table_id": "t1", "node_type": "table", "parent_id": "c1"},
        ]
        self.assertEqual(
            resolve_selection(cyclic, {"category_ids": ["c2"]}),
            [{"db_id": "3", "table_id": "t1"}],
        )

    def test_search_select_all_invert_and_clear_helpers(self) -> None:
        """
        UI helpers support search, select-all, scoped invert, and full/scoped clear.
        UI 辅助函数支持搜索、全选、范围反选以及全量/范围清空。
        """
        catalog = _sample_nested_catalog()

        # Search by Chinese keyword across category/name.
        # 按中文关键词跨分类与名称搜索。
        pop_hits = search_catalog_tables(catalog, "人口")
        self.assertEqual(
            [(h["db_id"], h["table_id"]) for h in pop_hits],
            [("3", "tbl_pop_birth"), ("3", "tbl_pop_total")],
        )

        # Case-insensitive search filtered by db_id.
        # 按 db_id 过滤并执行大小写不敏感搜索。
        cpi_hits = search_catalog_tables(catalog, "CPI", db_id="6")
        self.assertEqual([(h["db_id"], h["table_id"]) for h in cpi_hits], [("6", "tbl_prov_cpi")])

        # Select all directly accepts enriched search hits.
        # 全选辅助函数可直接接收带展示字段的搜索结果。
        selected = select_all_tables([{"db_id": "3", "table_id": "tbl_retail"}], pop_hits)
        self.assertEqual(
            selected,
            [
                {"db_id": "3", "table_id": "tbl_pop_birth"},
                {"db_id": "3", "table_id": "tbl_pop_total"},
                {"db_id": "3", "table_id": "tbl_retail"},
            ],
        )

        # Invert only within db=3 population candidates + one unselected table.
        # 仅在候选表范围内反选，并保留范围外已选表。
        candidates = [
            {"db_id": "3", "table_id": "tbl_pop_birth"},
            {"db_id": "3", "table_id": "tbl_cpi"},
        ]
        inverted = invert_selection(selected, candidates)
        self.assertEqual(
            inverted,
            [
                {"db_id": "3", "table_id": "tbl_cpi"},
                {"db_id": "3", "table_id": "tbl_pop_total"},
                {"db_id": "3", "table_id": "tbl_retail"},
            ],
        )

        # Scoped clear removes only candidate subset; full clear returns [].
        # 范围清空仅移除候选子集；全量清空返回空列表。
        partial_cleared = clear_selection(inverted, [{"db_id": "3", "table_id": "tbl_cpi"}])
        self.assertEqual(
            partial_cleared,
            [
                {"db_id": "3", "table_id": "tbl_pop_total"},
                {"db_id": "3", "table_id": "tbl_retail"},
            ],
        )
        self.assertEqual(clear_selection(partial_cleared), [])


class TestCorruptionProtection(unittest.TestCase):
    """Corrupt JSON protection tests / 损坏 JSON 文件保护测试。"""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.plans_path = Path(self._tmpdir.name) / "plans.json"
        self.store = PlanStore(self.plans_path)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_corrupt_files_raise_and_are_never_overwritten(self) -> None:
        """
        Corrupt or schema-invalid JSON raises PlanCorruptionError without modifying disk.
        损坏或结构非法的 JSON 必须抛出 PlanCorruptionError 且不得覆盖磁盘文件。
        """
        corrupt_samples = [
            b"",
            b"{invalid json",
            b"[]",
            json.dumps({"schema_version": 99, "plans": {}}).encode("utf-8"),
            json.dumps({"schema_version": True, "plans": {}}).encode("utf-8"),
            json.dumps({"schema_version": 1.0, "plans": {}}).encode("utf-8"),
            json.dumps({"schema_version": "1", "plans": {}}).encode("utf-8"),
            json.dumps({"schema_version": 1, "plans": []}).encode("utf-8"),
            json.dumps(
                {
                    "schema_version": 1,
                    "plans": {
                        "p1": {
                            "plan_id": "p1",
                            "name": "BadRuleKey",
                            "description": "",
                            "tables": [],
                            "selected_rules": {"unknown_rule": ["x"]},
                            "created_at": "2026-01-01T00:00:00+00:00",
                            "updated_at": "2026-01-01T00:00:00+00:00",
                        }
                    },
                }
            ).encode("utf-8"),
            json.dumps(
                {
                    "schema_version": 1,
                    "plans": {
                        "p1": {
                            "plan_id": "p1",
                            "name": "BadCrop",
                            "description": "",
                            "tables": [],
                            "selected_rules": {"start_year": 2020},
                            "created_at": "2026-01-01T00:00:00+00:00",
                            "updated_at": "2026-01-01T00:00:00+00:00",
                        }
                    },
                }
            ).encode("utf-8"),
            json.dumps(
                {
                    "schema_version": 1,
                    "plans": {
                        "p1": {
                            "plan_id": "p_mismatch",
                            "name": "Mismatch",
                            "description": "",
                            "tables": [],
                            "selected_rules": {},
                            "created_at": "2026-01-01T00:00:00+00:00",
                            "updated_at": "2026-01-01T00:00:00+00:00",
                        }
                    },
                }
            ).encode("utf-8"),
        ]

        for raw in corrupt_samples:
            self.plans_path.write_bytes(raw)
            with self.assertRaises(PlanCorruptionError) as ctx_list:
                self.store.list_plans()
            self.assertEqual(ctx_list.exception.code, "PLAN_STORE_CORRUPTED")
            self.assertEqual(ctx_list.exception.to_dict()["path"], str(self.plans_path))

            with self.assertRaises(PlanCorruptionError):
                self.store.create_plan("ShouldFail", tables=[])
            with self.assertRaises(PlanCorruptionError):
                self.store.update_plan("p1", name="ShouldFail")
            with self.assertRaises(PlanCorruptionError):
                self.store.delete_plan("p1")
            with self.assertRaises(PlanCorruptionError):
                self.store.get_plan("p1")
            with self.assertRaises(PlanCorruptionError):
                self.store.export_tables("p1")
            with self.assertRaises(PlanCorruptionError):
                self.store.validate_runnable("p1")

            # Disk contents must remain byte-for-byte identical. / 磁盘内容须逐字节保持不变。
            self.assertEqual(self.plans_path.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
