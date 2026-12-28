"""
原表预览的离线测试，数据全部在内存中构造。
Offline tests of the raw table preview; all data is built in memory.
"""
import unittest
from copy import deepcopy
from unittest.mock import patch

from preview import MAX_PAGE_SIZE, PreviewValidationError, list_version_options, preview_table

INDICATORS = [("i2", "GDP Index", "上年=100"), ("i1", "人口", "万人")]
AREAS = [("110000", "北京"), ("000000", "全国")]
PERIODS = [("2024YY", "2024年"), ("2023YY", "2023年"), ("2022YY", "2022年")]
VALUES = ["1.0", "1", "--", "…", "", None, "0", "-5.2", " 7 ", "1,234.50", "abc", "00"]


def make_table():
    """
    构造 2 指标 × 2 地区 × 3 期间共 12 行的原表，顺序故意不按代码排列。
    Build a raw table of 2 indicators × 2 areas × 3 periods, 12 rows, deliberately not ordered by code.
    """
    keys = [(i, a, p) for i in INDICATORS for a in AREAS for p in PERIODS]
    rows = [{
        "indicator_id": i[0], "indicator_name": i[1], "area_code": a[0], "area_name": a[1],
        "period_code": p[0], "period_name": p[1], "value": value, "unit": i[2], "extra": {"batch": [number]},
    } for number, ((i, a, p), value) in enumerate(zip(keys, VALUES))]
    return {
        "db_id": "3", "table_id": "t1", "table_name": "年度 / 原表", "version_id": "v1",
        "source": {"url": "https://example.invalid/data", "params": {"dt": "LAST3"},
                   "fetched_at": "2026-01-02T03:04:05", "batches": [{"file": "001.json.gz"}]},
        "headers": [{"name": "指标", "children": [{"name": "GDP Index"}]}],
        "annotations": [{"explain": " 说明 ", "i_annotation": None, "i_mark": "①"}],
        "rows": rows,
    }


class PreviewTest(unittest.TestCase):
    """预览内容、筛选和分页 / Preview content, filters and pagination."""

    def setUp(self):
        """每个测试使用新表并保留一份对照 / Give each test a new table and keep a copy to compare with."""
        self.table = make_table()
        self.before = deepcopy(self.table)

    def tearDown(self):
        """所有操作都不得改动输入 / No operation may change the input."""
        self.assertEqual(self.table, self.before)

    def check_error(self, field, code, **arguments):
        """确认参数报出指定字段和错误码 / Check that the arguments fail with the given field and error code."""
        with self.assertRaises(PreviewValidationError) as caught:
            preview_table(self.table, **arguments)
        self.assertEqual((caught.exception.field, caught.exception.code), (field, code))
        self.assertTrue(caught.exception.message)

    def test_values_verbatim(self):
        """原值、单位和附加字段逐字保留 / Raw values, units and extra fields are kept verbatim."""
        result = preview_table(self.table)
        self.assertEqual([row["value"] for row in result["rows"]], VALUES)
        self.assertEqual(result["rows"], self.before["rows"])

    def test_metadata_intact(self):
        """来源、表头、注释和标识原样返回 / Source, headers, annotations and identifiers are returned intact."""
        result = preview_table(self.table, keyword="nothing matches")
        for name in ("db_id", "table_id", "table_name", "version_id", "source", "headers", "annotations"):
            self.assertEqual(result[name], self.before[name])

    def test_choices_source_order(self):
        """选项去重、保持来源顺序，且不随筛选减少 / Choices are distinct, in source order and unaffected by filters."""
        result = preview_table(self.table, periods=["2022YY"], areas=["全国"])
        self.assertEqual(result["available_periods"], [{"code": c, "name": n} for c, n in PERIODS])
        self.assertEqual(result["available_areas"], [{"code": c, "name": n} for c, n in AREAS])
        self.assertEqual(result["available_indicators"], [{"id": c, "name": n} for c, n, _ in INDICATORS])

    def test_single_filters(self):
        """每种条件都可用代码或名称 / Every filter accepts a code or a name."""
        cases = (("periods", "period_code", "2023YY", "2023年", 4), ("areas", "area_code", "000000", "全国", 6),
                 ("indicators", "indicator_id", "i1", "人口", 6))
        for name, field, code, label, count in cases:
            expected = [row for row in self.before["rows"] if row[field] == code]
            for choice in (code, label):
                with self.subTest(filter=name, choice=choice):
                    result = preview_table(self.table, **{name: [choice]})
                    self.assertEqual(result["rows"], expected)
                    self.assertEqual((result["total_rows"], result["filtered_rows"]), (12, count))
                    self.assertEqual(result["applied_filters"], {name: [choice]})

    def test_exact_match(self):
        """多选条件不做部分匹配，也不忽略空白 / Choice filters match neither partially nor ignoring whitespace."""
        for choice in ("2024", " 2024YY", "2024yy"):
            with self.subTest(choice=choice):
                self.assertEqual(preview_table(self.table, periods=[choice])["filtered_rows"], 0)

    def test_choices_any_order(self):
        """多选取并集，结果仍按来源顺序 / Several choices form a union, still in source order."""
        expected = [row for row in self.before["rows"] if row["period_code"] != "2023YY"]
        for choices in (["2022YY", "2024年", "2022YY"], ("2024YY", "2022YY"), {"2022YY", "2024YY"}):
            with self.subTest(choices=choices):
                self.assertEqual(preview_table(self.table, periods=choices)["rows"], expected)

    def test_keyword(self):
        """关键字匹配代码、名称和原值，不分大小写，不搜单位 / Keyword covers codes, names, values; no case, no unit."""
        for keyword, count in (("gdp", 6), ("I1", 6), ("北京", 6), ("0000yy", 0), ("2023yy", 4), ("2022年", 4),
                               ("--", 1), ("1.0", 1), ("ABC", 1), ("  abc  ", 1), ("万人", 0), ("None", 0)):
            with self.subTest(keyword=keyword):
                self.assertEqual(preview_table(self.table, keyword=keyword)["filtered_rows"], count)

    def test_combined_filters(self):
        """不同条件须同时满足 / Different filters must all hold."""
        result = preview_table(self.table, periods=["2023YY", "2022YY"], areas=["110000"], indicators=["人口"],
                               keyword="5.2")
        self.assertEqual([row["value"] for row in result["rows"]], ["-5.2"])
        self.assertEqual(preview_table(self.table, **result["applied_filters"]), result)

    def test_clear_filters(self):
        """清空条件后与整表完全一致 / Clearing the filters restores exactly the full table."""
        full = preview_table(self.table)
        self.assertEqual(preview_table(self.table, areas=["全国"])["filtered_rows"], 6)
        for empty in (None, [], (), set(), [""], [None]):
            with self.subTest(empty=empty):
                self.assertEqual(preview_table(self.table, periods=empty, areas=empty, indicators=empty), full)
        for keyword in (None, "", "   "):
            with self.subTest(keyword=keyword):
                self.assertEqual(preview_table(self.table, keyword=keyword), full)
        self.assertEqual((full["total_rows"], full["filtered_rows"], full["applied_filters"]), (12, 12, {}))
        self.assertEqual(full["rows"], self.before["rows"])

    def test_page_boundaries(self):
        """首页、末页和越界页的行数与标志正确 / Counts and flags are right on the first, last and out-of-range pages."""
        for page, count, has_prev, has_next in ((1, 5, False, True), (2, 5, True, True), (3, 2, True, False),
                                                (4, 0, True, False), (10 ** 30, 0, True, False)):
            with self.subTest(page=page):
                result = preview_table(self.table, page=page, page_size=5)
                self.assertEqual((result["page"], result["page_size"], result["total_pages"]), (page, 5, 3))
                self.assertEqual((result["page_row_count"], len(result["rows"])), (count, count))
                self.assertEqual((result["has_prev"], result["has_next"]), (has_prev, has_next))
                self.assertEqual((result["total_rows"], result["filtered_rows"]), (12, 12))

    def test_pages_cover_all(self):
        """各页相连恰为整表，无重复无遗漏 / The pages joined together are exactly the full table."""
        for size in (1, 5, 6, 12, MAX_PAGE_SIZE):
            with self.subTest(size=size):
                pages = preview_table(self.table, page_size=size)["total_pages"]
                rows = [row for page in range(1, pages + 1)
                        for row in preview_table(self.table, page=page, page_size=size)["rows"]]
                self.assertEqual(rows, self.before["rows"])

    def test_no_rows(self):
        """空表和无匹配结果都是 0 页 / An empty table and an empty match both have 0 pages."""
        for table, arguments in (({**self.table, "rows": []}, {}), (self.table, {"keyword": "zzz"})):
            for page in (1, 2):
                with self.subTest(arguments=arguments, page=page):
                    result = preview_table(table, page=page, **arguments)
                    self.assertEqual((result["rows"], result["filtered_rows"], result["total_pages"]), ([], 0, 0))
                    self.assertEqual((result["has_prev"], result["has_next"]), (False, False))

    def test_invalid_pagination(self):
        """非法分页参数返回字段和错误码 / Invalid pagination reports the field and the error code."""
        for field in ("page", "page_size"):
            for value in (True, False, None, 1.0, "1"):
                with self.subTest(field=field, value=value):
                    self.check_error(field, "not_integer", **{field: value})
            for value in (0, -1):
                with self.subTest(field=field, value=value):
                    self.check_error(field, "out_of_range", **{field: value})
        self.check_error("page_size", "out_of_range", page_size=MAX_PAGE_SIZE + 1)

    def test_invalid_filters(self):
        """单个字符串或非文本条件报错 / A bare string or a filter that is not text is an error."""
        for field in ("periods", "areas", "indicators"):
            for value in ("2024YY", 2024, {"a": 1}, [2024]):
                with self.subTest(field=field, value=value):
                    self.check_error(field, "wrong_type", **{field: value})
        self.check_error("keyword", "wrong_type", keyword=1)

    def test_invalid_table(self):
        """表结构不完整时报错，不补空值 / An incomplete table is an error and is not filled with None."""
        no_value = {k: v for k, v in self.table["rows"][0].items() if k != "value"}
        cases = ((None, "table", "wrong_type"),
                 ({k: v for k, v in self.table.items() if k != "source"}, "source", "missing"),
                 ({**self.table, "rows": None}, "rows", "wrong_type"),
                 ({**self.table, "rows": [1]}, "rows[0]", "wrong_type"),
                 ({**self.table, "rows": [no_value]}, "rows[0].value", "missing"))
        for table, field, code in cases:
            with self.subTest(field=field, code=code):
                with self.assertRaises(PreviewValidationError) as caught:
                    preview_table(table)
                self.assertEqual((caught.exception.field, caught.exception.code), (field, code))

    def test_unknown_area(self):
        """来源未写明地区的行保留在整表中，但不成为选项 / Rows without an area stay in the table but give no choice."""
        rows = [{**self.table["rows"][0], "area_code": None, "area_name": None}, self.table["rows"][1]]
        result = preview_table({**self.table, "rows": rows})
        self.assertEqual(result["rows"], rows)
        self.assertEqual(result["available_areas"], [{"code": "110000", "name": "北京"}])

    def test_output_is_copy(self):
        """修改返回内容不影响输入，由 tearDown 核对 / Changing the output leaves the input alone; tearDown checks it."""
        choices = ["2024YY"]
        result = preview_table(self.table, periods=choices)
        result["rows"][0]["value"] = "changed"
        result["rows"][0]["extra"]["batch"].append("changed")
        result["source"]["params"]["dt"] = "changed"
        result["source"]["batches"].clear()
        result["headers"][0]["children"].clear()
        result["annotations"][0]["i_mark"] = "changed"
        result["available_areas"].clear()
        result["applied_filters"]["periods"].append("changed")
        self.assertEqual(choices, ["2024YY"])

    def test_no_files_or_network(self):
        """预览不打开文件，也不建立网络连接 / The preview opens no file and makes no network connection."""
        with patch("builtins.open", side_effect=AssertionError), patch("socket.socket", side_effect=AssertionError):
            self.assertEqual(preview_table(self.table)["total_rows"], 12)
            self.assertEqual(list_version_options([{"version_id": "v1"}])[0]["version_id"], "v1")


class VersionTest(unittest.TestCase):
    """版本选择列表 / The version picker entries."""

    def test_newest_first(self):
        """最新在前，时间未知的在最后 / Newest first, with unknown times last."""
        versions = [
            {"version_id": "old", "saved_at": "2025-01-01T00:00:00"},
            {"version_id": "unknown", "saved_at": None},
            {"version_id": "new", "saved_at": "2026-01-01T00:00:00.000001"},
            {"version_id": "bad", "saved_at": "not a time"},
            {"version_id": "middle", "saved_at": "2026-01-01T00:00:00"},
        ]
        self.assertEqual([x["version_id"] for x in list_version_options(versions)],
                         ["new", "middle", "old", "unknown", "bad"])

    def test_time_zones(self):
        """带时区的时间按实际先后排序 / Times with zones are sorted by the actual moment."""
        versions = [{"version_id": "first", "saved_at": "2026-01-01T09:00:00+08:00"},
                    {"version_id": "second", "saved_at": "2026-01-01T02:00:00Z"}]
        self.assertEqual([x["version_id"] for x in list_version_options(versions)], ["second", "first"])

    def test_fields_and_copy(self):
        """只含四个字段，缺值不猜测，且为副本 / Only four fields, no guessed values, and copies."""
        versions = [{"version_id": "v2", "saved_at": "2026-01-02T00:00:00", "completeness": {"status": "complete"},
                     "source_summary": {"batches": 2}, "other": 1},
                    {"version_id": "v1", "source": {"url": "u"}}]
        before = deepcopy(versions)
        options = list_version_options(versions)
        self.assertEqual(options, [
            {"version_id": "v2", "saved_at": "2026-01-02T00:00:00", "completeness": {"status": "complete"},
             "source_summary": {"batches": 2}},
            {"version_id": "v1", "saved_at": None, "completeness": None, "source_summary": {"url": "u"}}])
        options[0]["completeness"]["status"] = "changed"
        options[0]["source_summary"].clear()
        options[1]["source_summary"].clear()
        self.assertEqual(versions, before)

    def test_empty_and_invalid(self):
        """空列表返回空，非法输入报错 / An empty list gives an empty list, and invalid input is an error."""
        self.assertEqual(list_version_options([]), [])
        for versions, field, code in ((None, "versions", "wrong_type"), ([1], "versions[0]", "wrong_type"),
                                      ([{}], "versions[0].version_id", "missing")):
            with self.subTest(field=field):
                with self.assertRaises(PreviewValidationError) as caught:
                    list_version_options(versions)
                self.assertEqual((caught.exception.field, caught.exception.code), (field, code))


if __name__ == "__main__":
    unittest.main()
