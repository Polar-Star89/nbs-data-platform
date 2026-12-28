"""
Test cleaning and the database with the 8 real sample tables.
Only reads data/. The database is in memory, no request is sent.
Run: python -m unittest
"""
import contextlib
import copy
import io
import itertools
import sqlite3
import unittest
from collections import Counter
from unittest.mock import patch

import database
from catalog import load_tables
from clean import clean_table, find_unit, parse_period, units_to_check
from completeness import describe_missing, find_missing
from config import NATION, PROVINCES
from database import create_tables, save_tables
from query import get_rows
from review import check_growth, check_ratios, find_differences
from sample import SAMPLES
from storage import file_problem, load, table_file

# 每张表应有的 (有效, 空值)，顺序和 SAMPLES 一样。空值不算 1948 年：重新抓过的年度表才有这一年，全是空的
# (valid, blank) of every table in the order of SAMPLES, without 1948: only yearly tables that were fetched again have this empty year
EXPECTED = [(305, 241), (231, 3), (385, 5), (636, 1332), (143, 13), (2108, 5146), (5115, 10137), (3069, 144243)]

# 网站数据里的英文地区名
ENGLISH = {
    "北京市": "Beijing", "天津市": "Tianjin", "河北省": "Hebei", "山西省": "Shanxi",
    "内蒙古自治区": "Inner Mongolia", "辽宁省": "Liaoning", "吉林省": "Jilin", "黑龙江省": "Heilongjiang",
    "上海市": "Shanghai", "江苏省": "Jiangsu", "浙江省": "Zhejiang", "安徽省": "Anhui", "福建省": "Fujian",
    "江西省": "Jiangxi", "山东省": "Shandong", "河南省": "Henan", "湖北省": "Hubei", "湖南省": "Hunan",
    "广东省": "Guangdong", "广西壮族自治区": "Guangxi", "海南省": "Hainan", "重庆市": "Chongqing",
    "四川省": "Sichuan", "贵州省": "Guizhou", "云南省": "Yunnan", "西藏自治区": "Xizang", "陕西省": "Shaanxi",
    "甘肃省": "Gansu", "青海省": "Qinghai", "宁夏回族自治区": "Ningxia", "新疆维吾尔自治区": "Xinjiang",
}

# 已知对不上的数字：(名称, 期间)。只提示，不改原值
DIFFERENCES = {("居民人均可支配收入中位数累计增长 (%)", "201701SS")} | {
    (name, f"{year}YY") for name, years in {
        "总抚养比 (%)": (2012, 2019, 2020),
        "少儿抚养比 (%)": (2011, 2012, 2016, 2020),
        "老年抚养比 (%)": (2011, 2014, 2015, 2016, 2018),
    }.items() for year in years}

TABLES = [t for code, table_id in SAMPLES for t in load_tables(code) or [] if t["id"] == table_id]
READY = len(TABLES) == len(SAMPLES) and all(table_file(t).exists() for t in TABLES)


def count_blank(data):
    return sum(period != "1948YY" for _, _, period in data["blank"])


def new_database(test):
    conn = sqlite3.connect(":memory:")
    test.addCleanup(conn.close)
    create_tables(conn)
    return conn


def from_name(name):
    """2026年 -> 2026，2026年第三季度 -> 2026Q3，2026年9月 -> 2026-09"""
    year, rest = name.split("年")
    if not rest:
        return year
    if rest.endswith("季度"):
        return f"{year}Q{'一二三四'.index(rest[1]) + 1}"
    return f"{year}-{int(rest[:-1]):02}"


def all_values(conn):
    return set(conn.execute("SELECT * FROM data_values"))


def history(conn):
    return conn.execute("SELECT COUNT(*) FROM value_history").fetchone()[0]


class TestPeriod(unittest.TestCase):
    def test_good_codes(self):
        cases = {"2025YY": ("2025", "year"), "1949YY": ("1949", "year"), "1948YY": ("1948", "year"),
                 "202503SS": ("2025Q3", "quarter"), "202504SS": ("2025Q4", "quarter"),
                 "202511MM": ("2025-11", "month"), "202501MM": ("2025-01", "month")}
        for code, expected in cases.items():
            with self.subTest(code):
                self.assertEqual(parse_period(code), expected)

    def test_wrong_codes(self):
        for code in ("202505SS", "202500SS", "202513MM", "202500MM", "0000YY", "1947YY", "1948SS", "194801SS", "194801MM", "9999YY", "2025",
                     "202501YY", "2025SS", "2025MM", "20251MM", "2025yy", " 2025YY", "2025YY\n", "２０２５YY",
                     "2025Q3", "", None, 2025, ["2025YY"]):
            with self.subTest(code):
                self.assertEqual(parse_period(code), (None, None))

    def test_wrong_code_is_a_problem(self):
        # 错误时间码和别的频率：整期进问题清单，保留原码，其他期间照常
        def row(value):
            return {"_id": "a", "i_showname": "x", "du_name": "y", "da": "000000000000", "value": value}
        for code in ("202513MM", "0000YY", "202511MM", "202503SS", ["2025YY"], None):
            with self.subTest(code):
                doc = {"table": {"code": "3", "id": "t"}, "results": [[
                    {"code": "2025YY", "values": [row("1")]},
                    {"code": code, "values": [row("2"), row(""), row("--")]}]]}
                data = clean_table(doc)
                self.assertEqual([(r["period"], r["value"]) for r in data["rows"]], [("2025YY", 1)])
                self.assertEqual([p["reason"] for p in data["problems"]], ["wrong period"] * 3)
                self.assertEqual([p["value"] for p in data["problems"]], ["2", "", "--"])
                self.assertEqual({p["period"] for p in data["problems"]},
                                 {code if isinstance(code, str) else repr(code)})

    def test_period_without_code(self):
        doc = {"table": {"code": "3", "id": "t"}, "results": [[{"values": [
            {"_id": "a", "i_showname": "x", "du_name": "y", "da": "000000000000", "value": "1"}]}]]}
        data = clean_table(doc)
        self.assertEqual((data["rows"], [p["reason"] for p in data["problems"]]), ([], ["wrong period"]))


class TestUnitsAndSpecialValues(unittest.TestCase):
    def test_find_unit(self):
        cases = [
            # 名称、单位、说明里的基期 -> 标准单位
            ("年末总人口 (万人)", "万人", None, "万人"),
            ("粮食产量（万吨）", "万吨", None, "万吨"),
            ("没有写单位的名称", "公斤", None, "公斤"),
            ("收入累计增长 (%)", "%", None, "%"),
            ("价格指数 (上年同月=100)", "%", "上年同月=100", "指数（上年同月=100）"),
            ("价格指数（上月＝100）", "%", None, "指数（上月=100）"),
            ("价格指数 (上年 = 100) (2026-)", "%", None, "指数（上年=100）"),
            ("价格指数", "%", "1978年=100", "指数（1978年=100）"),
            ("价格指数", "上年=100", None, "指数（上年=100）"),
            ("价格指数同比增长 (%)", "%", None, "%"),
            ("价格指数 (上年=100，%)", "%", "上年=100", "指数（上年=100）"),
            ("价格指数 (%)（上年=100）", "％", None, "指数（上年=100）"),
            ("产量 (2021-2025)（万吨）", "万吨", None, "万吨"),
        ]
        for name, unit, base, expected in cases:
            with self.subTest(name, unit=unit):
                self.assertEqual(find_unit(name, unit, {"kj1_name": base}), (expected, None))

    def test_unit_to_check(self):
        cases = [
            ("价格指数", "%", None, "index without a base"),
            ("价格指数 (上年=100)", "%", "上月=100", "different bases: 上年=100, 上月=100"),
            ("价格指数（上年=100）（上月=100）", "%", None, "different bases: 上年=100, 上月=100"),
            ("价格指数（上年=100，上月=100）", "%", None, "different bases: 上年=100, 上月=100"),
            ("数（元）（吨）", "吨", None, "the name says 元, but the unit is 吨"),
            ("价格指数（元）", "%", "上年=100", "the name says 元, but the unit is %"),
            ("价格指数（元）（上年=100）", "%", None, "the name says 元, but the unit is %"),
            ("价格指数同比增长（%）", "%", "上年=100", "both a growth rate and a base: 上年=100"),
            ("价格", "指数", None, "index without a base"),
            ("价格指数", "%", "1978年=1", "the base is not 100: 1978年=1"),
            ("价格指数 (上年=100)", "元", None, "base is 上年=100, but the unit is 元"),
            ("产量 (万箱)", "亿支", None, "the name says 万箱, but the unit is 亿支"),
            ("指标 (某项=1000)", "%", None, "the base is not 100: 某项=1000"),
        ]
        for name, unit, base, reason in cases:
            with self.subTest(name, unit=unit):
                self.assertEqual(find_unit(name, unit, {"kj1_name": base}), (None, reason))

    def test_conflict_is_found_everywhere(self):
        # 矛盾的两条信息放在任何两个位置，都要查出来
        places = ["name", "i_showname", "kj1_name", "kj2_name", "kj3_name"]
        for first, second in itertools.permutations(places, 2):
            texts = {"name": "价格指数", "i_showname": "价格指数"}
            texts[first] = "价格指数（上年=100）" if first in places[:2] else "上年=100"
            texts[second] = "价格指数（上月=100）" if second in places[:2] else "上月=100"
            with self.subTest(first=first, second=second):
                self.assertEqual(find_unit(texts.pop("name"), "%", texts),
                                 (None, "different bases: 上年=100, 上月=100"))
        # 两处名称交换位置，结果必须一样
        pairs = [("价格", "价格指数", "%", "index without a base"),
                 ("数（元）", "数（吨）", "元", "the name says 吨, but the unit is 元"),
                 ("价格指数增长（%）", "价格指数", "%", "index without a base"),
                 ("价格指数增长（%）", "价格指数（上年=100）", "%", "both a growth rate and a base: 上年=100")]
        for one, two, unit, reason in pairs:
            with self.subTest(one=one, two=two):
                self.assertEqual(find_unit(one, unit, {"i_showname": two}), (None, reason))
                self.assertEqual(find_unit(two, unit, {"i_showname": one}), (None, reason))

    def test_anything_unclear_is_to_check(self):
        # 从一个正常的指数出发，把每种干扰放到每个位置：没有一种可以自动通过
        good = {"name": "价格指数（上年=100）", "unit": "%", "i_showname": "价格指数（上年=100）",
                "kj1_name": "上年=100", "kj2_name": "食品类", "kj3_name": None, "dp_name": "本期",
                "ek_name": "价格指数_上年=100", "ek_dp_name": "价格指数_上年=100_本期"}
        ways = {
            "in new brackets": lambda old, x: f"{old}（{x}）", "in front": lambda old, x: f"（{x}）{old}",
            "in the same brackets": lambda old, x: old.replace("）", f"，{x}）"),
            "same brackets, in front": lambda old, x: old.replace("（", f"（{x}、"),
            "nested": lambda old, x: old.replace("）", f"（{x}））"),
            "open bracket": lambda old, x: f"{old}（{x}",
        }

        def check(texts):
            texts = dict(texts)
            return find_unit(texts.pop("name"), texts.pop("unit"), texts)

        self.assertEqual(check(good), ("指数（上年=100）", None))
        for x in ("元", "上月=100", "同比增长率", "同比", "上年=100元", "以上月为100", "1978年=1"):
            for place in ("name", "i_showname"):
                for way, change in ways.items():
                    with self.subTest(x, place=place, way=way):
                        unit_std, reason = check({**good, place: change(good[place], x)})
                        self.assertIsNone(unit_std)
                        self.assertTrue(reason)
            for unit in (x, f"%（{x}）", f"{x}（上年=100）", f"{x}，%"):
                with self.subTest(x, unit=unit):
                    self.assertIsNone(check({**good, "unit": unit})[0])
            if x == "元":
                continue        # 其他说明里本来就有各种文字，看不出“元”是不是单位
            for place in ("kj1_name", "kj2_name", "kj3_name", "dp_name", "ek_name", "ek_dp_name"):
                for text in (x, f"{good[place]}_{x}"):
                    with self.subTest(x, place=place, text=text):
                        unit_std, reason = check({**good, place: text})
                        self.assertIsNone(unit_std)
                        self.assertTrue(reason)

    def test_every_value_has_one_place(self):
        # 零和负数保留，空值、特殊缺失、异常各归各的，后面的行继续处理
        groups = {"rows": ["0", "-1.5", "0.00", "7"], "blank": ["", None, "  "],
                  "special": ["--", "——", "—", "-", "…", "……", "..."], "problems": ["abc", True, "1,234", "1e5"]}
        texts = groups["problems"] + groups["special"] + groups["blank"] + groups["rows"]
        doc = {"table": {"code": "3", "id": "t"}, "results": [[
            {"code": f"{2000 + n}YY", "values": [{"_id": "a", "i_showname": "x", "du_name": "y",
                                                  "da": "000000000000", "value": text}]}
            for n, text in enumerate(texts)]]}
        data = clean_table(doc)
        self.assertEqual({k: len(v) for k, v in data.items()}, {k: len(v) for k, v in groups.items()})
        self.assertEqual([r["value"] for r in data["rows"]], [0, -1.5, 0, 7])
        # 原文一个字都不改
        self.assertEqual([p["value"] for p in data["special"]], groups["special"])
        self.assertEqual([p["value"] for p in data["problems"]], groups["problems"])


class TestAreas(unittest.TestCase):
    def test_unknown_area_of_missing_values(self):
        # 没有数据的行，地区编号不认识时也要报出来，并保留原码
        for text, group, reason in (("--", "special", "special missing, unknown area"),
                                    ("…", "special", "special missing, unknown area"),
                                    ("", "problems", "unknown area")):
            with self.subTest(text):
                row = {"_id": "a", "i_showname": "x", "du_name": "y", "value": text}
                doc = {"table": {"code": "6", "id": "t"}, "results": [[{"code": "2025YY", "values": [
                    {**row, "areaCode": "110000000000", "value": "1"},
                    {**row, "areaCode": "120000000000", "value": "--"},
                    {**row, "areaCode": "999999999999"}]}]]}
                data = clean_table(doc)
                self.assertEqual(len(data["rows"]), 1)
                self.assertEqual(data["special"][0]["reason"], "special missing")       # 已知地区照旧
                found = data[group][-1]
                self.assertEqual((found["area"], found["value"], found["reason"]), ("999999999999", text, reason))
                self.assertEqual(sum(len(x) for x in data.values()), 3)     # 每个值只计一次

    def test_area_table(self):
        conn = new_database(self)
        create_tables(conn)         # 重复建表，结果不变
        rows = conn.execute("SELECT area, name, level FROM areas ORDER BY area").fetchall()
        self.assertEqual(rows[0], ("000000000000", "全国", "nation"))
        self.assertEqual(len(rows), 32)
        self.assertEqual({r[2] for r in rows[1:]}, {"province"})
        # 编号和名称都不重复，和 config.py 一致
        self.assertEqual((len({r[0] for r in rows}), len({r[1] for r in rows})), (32, 32))
        self.assertEqual({r[0]: r[1] for r in rows}, {x["value"]: x["text"] for x in NATION + PROVINCES})

    def test_unknown_area(self):
        # 未知地区、全国编号出现在分省表、省编号出现在全国表：都保留原码进问题清单
        for source, area in (("6", "990000000000"), ("6", "000000000000"), ("6", None), ("3", "110000000000")):
            with self.subTest(source=source, area=area):
                doc = {"table": {"code": source, "id": "t"}, "results": [[{"code": "2025YY", "values": [
                    {"_id": "a", "i_showname": "x", "du_name": "y", "areaCode": area, "value": "1"}]}]]}
                data = clean_table(doc)
                self.assertEqual(data["rows"], [])
                self.assertEqual([(p["area"], p["reason"]) for p in data["problems"]], [(area, "unknown area")])


@unittest.skipUnless(READY, "the 8 sample files are not in data/")
class TestSamples(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = [load(t) for t in TABLES]
        cls.cleaned = [clean_table(doc) for doc in cls.docs]
        cls.rows = [row for data in cls.cleaned for row in data["rows"]]

    def test_files_are_good(self):
        for table in TABLES:
            with self.subTest(table["path"]):
                self.assertIsNone(file_problem(table))

    def test_row_counts(self):
        for doc, data, expected in zip(self.docs, self.cleaned, EXPECTED):
            with self.subTest(doc["table"]["path"]):
                self.assertEqual((len(data["rows"]), count_blank(data)), expected)
                self.assertEqual(data["problems"] + data["special"], [])
                total = sum(len(p["values"]) for batch in doc["results"] for p in batch if p["code"] != "1948YY")
                self.assertEqual(total, sum(expected))
                # 1948 年旧程序没有问过，其他应有的格子都在 / an older program did not ask for 1948, everything else is there
                self.assertEqual([x for x in describe_missing(doc, find_missing(doc)) if not x.startswith("1948YY")], [])
        self.assertEqual(len(self.rows), 11992)

    def test_no_duplicate_and_no_missing_area(self):
        keys = {(r["source"], r["indicator_id"], r["area"], r["period"]) for r in self.rows}
        self.assertEqual(len(keys), 11992)
        self.assertTrue(all(r["area"] for r in self.rows))

    def test_negative_values_are_kept(self):
        negative = [r for r in self.rows if r["value"] < 0]
        self.assertEqual(len(negative), 11)
        self.assertTrue(all("增长" in r["name"] for r in negative))

    def test_province_values(self):
        rows = [r for r in self.rows if r["source"] in "654"]
        self.assertEqual(len(rows), 10292)
        # 每个指标的每一期都正好有 31 个省
        groups = {}
        for r in rows:
            groups.setdefault((r["source"], r["indicator_id"], r["period"]), []).append(r["area"])
        codes = sorted(x["value"] for x in PROVINCES)
        for key, areas in groups.items():
            self.assertEqual(sorted(areas), codes, key)

    def test_empty_values_without_area(self):
        values = [v for batch in self.docs[7]["results"] for p in batch for v in p["values"]]
        no_area = [v for v in values if not v.get("areaCode")]
        self.assertEqual(len(no_area), 66191)
        self.assertEqual({v["value"] for v in no_area}, {""})

    def test_rows_match_source(self):
        # 逐条和原始文件比对
        for doc, data in zip(self.docs, self.cleaned):
            source = Counter((v["_id"], v.get("da") or v.get("areaCode"), p["code"], float(v["value"]))
                             for batch in doc["results"] for p in batch for v in p["values"]
                             if v["value"] != "")
            self.assertEqual(source, Counter((r["indicator_id"], r["area"], r["period"], r["value"]) for r in data["rows"]))

    def test_periods_match_source_names(self):
        # 网站自己也给了期间名称，例如 2026年11月，用它核对换算结果
        frequency = {"3": "year", "6": "year", "2": "quarter", "5": "quarter", "1": "month", "4": "month"}
        for doc, data in zip(self.docs, self.cleaned):
            names = {p["code"]: p["name"] for batch in doc["results"] for p in batch}
            with self.subTest(doc["table"]["path"]):
                for row in data["rows"]:
                    self.assertEqual(row["period_std"], from_name(names[row["period"]]))
                    self.assertEqual(row["frequency"], frequency[row["source"]])

    def test_units_are_recognized(self):
        # 55 个指标全部自动认出，没有要人工核对的。CPI 不会被当成普通百分比
        found = Counter()
        for doc, data in zip(self.docs, self.cleaned):
            self.assertEqual(units_to_check(data), [])
            found.update({(r["source"], r["indicator_id"]): r["unit_std"] for r in data["rows"]}.values())
        self.assertEqual(found, {"万人": 12, "%": 9, "‰": 3, "元": 9, "指数（上年同月=100）": 22})
        index = [r for r in self.rows if r["unit_std"].startswith("指数")]
        self.assertEqual(len(index), 3212)
        self.assertEqual({r["source"] for r in index}, {"1", "4"})
        self.assertEqual({r["unit"] for r in index}, {"%"})     # 网站原来的单位照旧保留

    def test_area_names_match_source(self):
        # 网站自己也给了英文地区名，用它独立核对编号和中文名称
        found = {(v["areaCode"], v["area"]) for doc in self.docs[5:] for batch in doc["results"]
                 for p in batch for v in p["values"] if v.get("areaCode")}
        names = {x["value"]: x["text"] for x in PROVINCES}
        self.assertEqual({(names[code], english) for code, english in found}, set(ENGLISH.items()))

    def test_three_provinces_match_source(self):
        # 分省年、季、月各抽 3 省：数据库里的地区和数值与原始文件逐条一致，空值不变成 0
        conn = new_database(self)
        save_tables(conn, TABLES)
        for doc in self.docs[5:]:
            table = doc["table"]
            for name in ("北京市", "广东省", "新疆维吾尔自治区"):
                with self.subTest(table["path"], name=name):
                    source = {(v["_id"], p["code"]): v["value"] for batch in doc["results"] for p in batch
                              for v in p["values"] if v.get("area") == ENGLISH[name]}
                    filled = {key: float(text) for key, text in source.items() if text != ""}
                    saved = {(i, period): value for i, period, value in conn.execute(
                        "SELECT d.indicator_id, d.period, d.value FROM data_values d "
                        "JOIN areas a ON d.area = a.area WHERE d.source = ? AND d.table_id = ? AND a.name = ?",
                        (table["code"], table["id"], name))}
                    self.assertGreater(len(filled), 0)
                    self.assertGreater(len(source), len(filled))    # 确实有空值
                    self.assertEqual(saved, filled)

    def test_import_three_times(self):
        conn = new_database(self)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(save_tables(conn, TABLES), 0)
        first = all_values(conn)
        self.assertEqual(len(first), 11992)
        for _ in range(2):
            with contextlib.redirect_stdout(io.StringIO()):
                save_tables(conn, TABLES)
            self.assertEqual(all_values(conn), first)
        self.assertEqual(history(conn), 0)
        self.assertEqual({row[-2] for row in first}, {"valid"})

    def test_known_differences(self):
        found, notes = find_differences()
        self.assertEqual(notes, [])
        self.assertEqual({(d["name"], d["period"]) for d in found}, DIFFERENCES)
        self.assertEqual(len(found), 13)

    def test_bad_values_are_listed(self):
        # 改坏副本里的 8 个值，其他行照常处理
        doc = copy.deepcopy(self.docs[5])
        filled = [v for p in doc["results"][0] for v in p["values"] if v["value"] != ""]
        filled[0]["value"] = "abc"
        filled[1]["value"] = True
        filled[2]["areaCode"] = "990000000000"
        filled[3]["du_name"] = " "
        filled[5]["areaCode"] = filled[4]["areaCode"]
        filled[6]["da"] = "000000000000"        # 和 areaCode 冲突
        filled[7]["value"] = "--"
        filled[8]["value"] = 10 ** 400
        data = clean_table(doc)
        self.assertEqual([p["reason"] for p in data["problems"]],
                         ["not a number", "not a number", "unknown area", "no unit", "duplicate",
                          "unknown area", "cannot be stored exactly"])
        self.assertEqual([p["value"] for p in data["problems"][:2]], ["abc", True])
        self.assertEqual([p["value"] for p in data["special"]], ["--"])
        self.assertEqual((len(data["rows"]), count_blank(data)), (2108 - 8, 5146))

    def test_zero_denominator(self):
        # 上年的数是 0：提示不能计算，其他期间照常
        doc = copy.deepcopy(self.docs[3])
        self.set_value(doc, "居民人均可支配收入中位数累计值 (元)", "201601SS", "0")
        found, notes = check_growth(doc)
        # 改成 0 的这一期自己也对不上，这是应该的
        self.assertEqual([d["period"] for d in found], ["201601SS"])
        self.assertEqual(len(notes), 1)
        self.assertIn("201701SS, the denominator is 0", notes[0])
        doc = copy.deepcopy(self.docs[0])
        self.set_value(doc, "15-64岁人口 (万人)", "2020YY", "0")
        found, notes = check_ratios(doc)
        self.assertEqual((len(found), len(notes)), (10, 3))

    def test_unknown_decimals(self):
        # 小数位数不是一位数字：不猜，只提示
        for bad in ("", "12", None, "x", " ", "-1"):
            doc = copy.deepcopy(self.docs[3])
            for x in doc["indicators"]:
                if x["i_showname"].strip() == "居民人均可支配收入中位数累计增长 (%)":
                    x["num_accuracy_value"] = bad
            with self.subTest(bad):
                found, notes = check_growth(doc)
                self.assertEqual((found, len(notes)), ([], 1))
                self.assertIn("decimals", notes[0])

    def test_same_name_is_not_mixed(self):
        # 两个指标同名：不猜用哪个，只提示
        doc = copy.deepcopy(self.docs[0])
        for x in doc["indicators"]:
            if x["i_showname"].strip() == "0-14岁人口 (万人)":
                x["i_showname"] = "65岁及以上人口 (万人)"
        found, notes = check_ratios(doc)
        self.assertEqual(found, [])
        self.assertTrue(any("2 indicators are named" in n for n in notes))

    def set_value(self, doc, name, period, text):
        for batch in doc["results"]:
            for p in batch:
                for v in p["values"]:
                    if p["code"] == period and v["i_showname"].strip() == name:
                        v["value"] = text

    def test_query_shows_where_a_value_comes_from(self):
        conn = new_database(self)
        with contextlib.redirect_stdout(io.StringIO()):
            save_tables(conn, TABLES)
        rows = get_rows(conn, "2025", "year")
        beijing = [r for r in rows if r[3] == "北京市" and "年末常住人口" in r[2]]
        self.assertEqual(len(beijing), 1)
        self.assertEqual(beijing[0][0], "分省年度数据")
        self.assertEqual(beijing[0][4:], ("2025", "year", "2025YY", 2180.0, "万人", "万人", "valid", self.docs[5]["fetched_at"]))
        self.assertEqual({r[3] for r in rows if r[0] == "年度数据"}, {"全国"})

    def test_failed_table_does_not_stop_others(self):
        # 第二张表写到一半出错：它完全撤回，另外两张正常
        conn = new_database(self)
        real_clean = clean_table

        def broken(doc):
            data = real_clean(doc)
            if doc["table"]["id"] == TABLES[1]["id"]:
                data["rows"][100]["value"] = object()       # 数据库存不了的值
            return data

        with patch.object(database, "clean_table", broken), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(save_tables(conn, TABLES[:3]), 1)
        self.assertEqual(len(all_values(conn)), 305 + 385)
