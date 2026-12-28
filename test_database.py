"""
Test refreshing the database with made-up tables. The database is in memory.
Run: python -m unittest
"""
import contextlib
import gzip
import io
import itertools
import json
import runpy
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import completeness
import storage
from config import DATABASES, PROVINCES
from database import TABLES, Conflict, WrongDatabase, create_tables, import_table, is_imported, save_table, save_tables
from query import get_rows
from test_fetcher import save_old


def make_doc(values, day=1, code="3", table_id="t1", ids=("a",), unit="y"):
    """
    values: {年份: 原文}，写进每个指标。没写的年份就是整期没有返回
    """
    area = {"da": "000000000000"} if code in "321" else {"areaCode": "110000000000"}
    return {
        "database": DATABASES[code][0],
        "table": {"id": table_id, "code": code, "path": f"path {table_id}", "root_id": "r"},
        "fetched_at": f"2025-01-{day:02}T00:00:00",
        # 网站写明从最早的那一年开始，更早的不算缺 / the website says that the table begins in the first of these years
        "indicators": [{"_id": i, "du": "u", "du_name": unit, "daterange_sdate": f"{min(values)}-01-01 00:00:00"} for i in ids],
        "results": [[{"code": f"{year}YY", "values": [
            {"_id": i, "i_showname": f"name {i}", "du": "u", "du_name": unit, "catalogid": table_id,
             "value": text, **area} for i in ids]} for year, text in values.items()]],
    }


class TestRefresh(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        create_tables(self.conn)

    def values(self, table_id="t1", code="3"):
        return {period[:4]: (value, status) for period, value, status in self.conn.execute(
            "SELECT period, value, status FROM data_values WHERE table_id = ? AND source = ?", (table_id, code))}

    def status(self, indicator_id, period):
        return self.conn.execute("SELECT status FROM data_values WHERE indicator_id = ? AND period = ?",
                                 (indicator_id, period)).fetchone()[0]

    def missing(self):
        return self.conn.execute("SELECT period, indicator_id FROM missing_parts ORDER BY period, indicator_id").fetchall()

    def history(self):
        return self.conn.execute(
            "SELECT period, value, status, changed_at FROM value_history ORDER BY changed_at, period").fetchall()

    def test_full_refresh(self):
        # 先导入 1/2/3，再导入 4/abc，并且 2023 整期没有返回：没有依据说它失效，标成待核
        save_table(self.conn, make_doc({2025: "1", 2024: "2", 2023: "3"}))
        save_table(self.conn, make_doc({2025: "4", 2024: "abc"}, day=2))
        self.assertEqual(self.values(), {"2025": (4, "valid"), "2024": (2, "pending"), "2023": (3, "pending")})
        changed = "2025-01-02T00:00:00"
        self.assertEqual(self.history(), [("2023YY", 3, "valid", changed), ("2024YY", 2, "valid", changed),
                                          ("2025YY", 1, "valid", changed)])
        self.assertEqual(self.conn.execute("SELECT period, raw_value, reason FROM problems").fetchall(),
                         [("2024YY", '"abc"', "not a number")])
        # 旧值保留它自己的更新时间
        times = dict(self.conn.execute("SELECT period, updated_at FROM data_values"))
        self.assertEqual(times["2023YY"], "2025-01-01T00:00:00")
        self.assertEqual(times["2025YY"], changed)

    def test_same_file_twice(self):
        save_table(self.conn, make_doc({2025: "1", 2024: "2", 2023: "3"}))
        new = make_doc({2025: "4", 2024: "--"}, day=2)
        save_table(self.conn, new)
        before = list(self.conn.iterdump())
        save_table(self.conn, new)
        self.assertEqual(sorted(self.conn.iterdump()), sorted(before))

    def test_blank_and_special(self):
        save_table(self.conn, make_doc({2025: "1", 2024: "2", 2023: "3"}))
        save_table(self.conn, make_doc({2025: "1", 2024: "", 2023: "--"}, day=2))
        self.assertEqual(self.values(), {"2025": (1, "valid"), "2024": (2, "expired"), "2023": (3, "pending")})

    def test_file_with_gaps(self):
        # 中间缺了 2024：不能确定是真的没有，标成待核
        save_table(self.conn, make_doc({2025: "1", 2024: "2", 2023: "3"}))
        _, missing = save_table(self.conn, make_doc({2025: "1", 2023: "3"}, day=2))
        self.assertEqual(missing, ["2024YY a (0 of 1 areas)"])
        self.assertEqual(self.values()["2024"], (2, "pending"))
        self.assertEqual(self.missing(), [("2024YY", "a")])

    def test_partial_update_keeps_other_gaps(self):
        save_table(self.conn, make_doc({2025: "1", 2024: "2", 2023: "3"}))
        save_table(self.conn, make_doc({2025: "1", 2023: "3"}, day=2))
        # 局部只改 2025：2024 的缺期记录和待核状态都不变
        save_table(self.conn, make_doc({2025: "4"}, day=3), partial=True)
        self.assertEqual(self.missing(), [("2024YY", "a")])
        self.assertEqual(self.values(), {"2025": (4, "valid"), "2024": (2, "pending"), "2023": (3, "valid")})
        times = self.conn.execute("SELECT fetched_at, full_at FROM source_tables").fetchone()
        self.assertEqual(times, ("2025-01-03T00:00:00", "2025-01-02T00:00:00"))
        # 局部补上了 2024：缺期记录才去掉
        save_table(self.conn, make_doc({2024: "2"}, day=4), partial=True)
        self.assertEqual(self.missing(), [])
        self.assertEqual(self.values()["2024"], (2, "valid"))

    def test_gap_is_filled_in_two_steps(self):
        # 2024 整期缺 a 和 b，分两次局部补上：补一个去掉一个
        both = ("a", "b")
        save_table(self.conn, make_doc({2025: "1", 2023: "3"}, ids=both))
        self.assertEqual(self.missing(), [("2024YY", "a"), ("2024YY", "b")])
        save_table(self.conn, make_doc({2024: "2"}, day=2, ids=("a",)), partial=True)
        self.assertEqual(self.missing(), [("2024YY", "b")])
        save_table(self.conn, make_doc({2024: "2"}, day=3, ids=("b",)), partial=True)
        self.assertEqual(self.missing(), [])

    def test_retired_indicator_is_not_missing(self):
        # b 已经退出这张表：只要补上 a 就齐了
        save_table(self.conn, make_doc({2025: "1", 2023: "3"}, ids=("a", "b")))
        save_table(self.conn, make_doc({2025: "1", 2023: "3"}, day=2, ids=("a",)))
        self.assertEqual(self.missing(), [("2024YY", "a")])
        save_table(self.conn, make_doc({2024: "2"}, day=3, ids=("a",)), partial=True)
        self.assertEqual(self.missing(), [])
        self.assertEqual(self.status("b", "2025YY"), "expired")

    def make_province_doc(self, areas, day):
        """2024 年的行：每个 (地区, 原文) 一行。2025 和 2023 年 31 省齐全"""
        doc = make_doc({2025: "1", 2024: "1", 2023: "1"}, day=day, code="6")
        for period in doc["results"][0]:
            row = period["values"][0]
            wanted = areas if period["code"] == "2024YY" else [(x["value"], "1") for x in PROVINCES]
            period["values"] = [{**row, "areaCode": area, "value": text} for area, text in wanted]
        return doc

    def test_the_same_words_as_the_check(self):
        # 停更以后的格子和真正缺的格子分开记，说法和完整性检查一样 / cells after the end and lost cells have different reasons, the words of completeness.py
        doc = make_doc({2020: "1", 2019: "", 2017: "2"})
        doc["indicators"][0]["daterange_edate"] = "2021-01-01 00:00:00"
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(import_table(self.conn, doc))
        found = self.conn.execute("SELECT period, reason FROM missing_parts ORDER BY period").fetchall()
        lost, after = completeness.NOT_KNOWN, completeness.OUTSIDE
        self.assertEqual(found, [("2018YY", lost), ("2021YY", lost), ("2022YY", after), ("2023YY", after), ("2024YY", after), ("2025YY", after)])
        self.assertIn("2 missing parts (2018YY a (0 of 1 areas), 2021YY a (0 of 1 areas))", out.getvalue())
        self.assertIn(f"4 cells were not returned: {after}", out.getvalue())
        counts, _ = completeness.check_cells(doc["table"], doc["indicators"], doc["results"][0], doc["fetched_at"])
        self.assertEqual(counts[lost], 2)

    def test_repeated_rows_do_not_hide_missing_areas(self):
        codes = [x["value"] for x in PROVINCES]
        count = "SELECT COUNT(*) FROM missing_parts"
        # 北京 1 行有数值，再加 30 行北京空值：行数够 31，但只有 1 个省
        fake = [(codes[0], "1")] + [(codes[0], "")] * 30
        _, missing = save_table(self.conn, self.make_province_doc(fake, 1))
        self.assertEqual(missing, ["2024YY a (1 of 31 areas)"])
        self.assertEqual(self.conn.execute(count).fetchone()[0], 30)
        # 局部更新也一样，不会清掉已有的缺口。没有地区的空行也不算
        for day, areas in ((2, fake), (3, [(None, "")] * 31)):
            doc = self.make_province_doc(areas, day)
            doc["results"][0] = doc["results"][0][1:2]
            save_table(self.conn, doc, partial=True)
            self.assertEqual(self.conn.execute(count).fetchone()[0], 30)
        # 分两次补上其他省，明确的空值也算返回了
        for day, part, left in ((4, codes[1:11], 20), (5, codes[11:], 0)):
            doc = self.make_province_doc([(c, "") for c in part], day)
            doc["results"][0] = doc["results"][0][1:2]
            save_table(self.conn, doc, partial=True)
            self.assertEqual(self.conn.execute(count).fetchone()[0], left)

    def test_partial_update_without_area(self):
        # 先有 21 个省，局部只更新北京，另有一行说不清地区：其他 20 省和缺口都不变
        codes = [x["value"] for x in PROVINCES]
        unclear = {"no area": (None, ""), "special": (None, "--"), "unknown area": ("990000000000", "")}
        for name, row in unclear.items():
            with self.subTest(name):
                self.conn.close()
                self.setUp()
                save_table(self.conn, self.make_province_doc([(c, "1") for c in codes[:21]], 1))
                where = "FROM data_values WHERE period = '2024YY' ORDER BY area"
                before = self.conn.execute("SELECT area, value, status, updated_at " + where).fetchall()
                gaps = self.missing()
                self.assertEqual((len(before), len(gaps)), (21, 10))
                doc = self.make_province_doc([(codes[0], "8"), row], 2)
                doc["results"][0] = doc["results"][0][1:2]
                _, warnings = save_table(self.conn, doc, partial=True)
                after = self.conn.execute("SELECT area, value, status, updated_at " + where).fetchall()
                self.assertEqual(after[0], (codes[0], 8, "valid", doc["fetched_at"]))
                self.assertEqual(after[1:], before[1:])
                self.assertEqual(self.missing(), gaps)
                # 说不清的那一行有记录，重复导入也只记一次
                save_table(self.conn, doc, partial=True)
                self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0], 1)
                self.assertEqual(len(warnings), 1 if name == "no area" else 0)
                # 整表里出现同样的情况，仍然全部待核
                doc = self.make_province_doc([(codes[0], "8"), row], 3)
                save_table(self.conn, doc)
                status = [r[2] for r in self.conn.execute("SELECT area, value, status " + where)]
                self.assertEqual(status, ["valid"] + ["pending"] * 20)

    def test_every_status_combination(self):
        # 天津的旧状态 × 新文件里天津的内容 × 同一期有没有说不清地区的行 × 整表或局部
        codes = [x["value"] for x in PROVINCES]
        beijing, tianjin = codes[:2]
        unclear_rows = [None, (None, ""), (None, "--"), ("990000000000", "")]
        old_files = {"valid": [], "expired": [(tianjin, "")], "pending": [(tianjin, "abc")]}
        contents = {"number": "5", "empty": "", "special": "--", "text": "abc", "not mentioned": None}
        for old, content, unclear, partial in itertools.product(old_files, contents, unclear_rows, (False, True)):
            with self.subTest(old=old, content=content, unclear=unclear, partial=partial):
                self.conn.close()
                self.setUp()
                save_table(self.conn, self.make_province_doc([(c, "1") for c in codes], 1))
                if old_files[old]:
                    others = [(c, "1") for c in codes if c != tianjin]
                    save_table(self.conn, self.make_province_doc(others + old_files[old], 2))
                rows = [(beijing, "8")]
                rows += [] if contents[content] is None else [(tianjin, contents[content])]
                rows += [] if unclear is None else [unclear]
                doc = self.make_province_doc(rows, 3)
                if partial:
                    doc["results"][0] = doc["results"][0][1:2]
                save_table(self.conn, doc, partial=partial)

                if content == "number":
                    expected = "valid"
                elif content == "empty":
                    expected = "expired"
                elif content in ("special", "text"):
                    expected = "pending"
                elif partial:
                    expected = old
                else:       # 整表没提到：已失效的保持失效，除非有说不清地区的内容
                    expected = "expired" if old == "expired" and unclear is None else "pending"
                found = dict((area, (value, status)) for area, value, status in self.conn.execute(
                    "SELECT area, value, status FROM data_values WHERE period = '2024YY'"))
                self.assertEqual(found[tianjin], (5 if content == "number" else 1, expected))
                self.assertEqual(found[beijing], (8, "valid"))
                # 没提到的其他省
                self.assertEqual({found[c] for c in codes[2:]}, {(1, "valid" if partial else "pending")})

    def test_expired_stays_expired(self):
        save_table(self.conn, make_doc({2025: "1", 2024: "2"}))
        save_table(self.conn, make_doc({2025: "1", 2024: ""}, day=2))
        # 之后的整表和局部文件都没有提到 2024
        save_table(self.conn, make_doc({2025: "1"}, day=3))
        save_table(self.conn, make_doc({2025: "1"}, day=4), partial=True)
        self.assertEqual(self.values()["2024"], (2, "expired"))
        # 来源给了不能用的内容：变成待核
        save_table(self.conn, make_doc({2025: "1", 2024: "abc"}, day=5))
        self.assertEqual(self.values()["2024"], (2, "pending"))

    def test_partial_file_is_not_replayed_as_full(self):
        save_table(self.conn, make_doc({2025: "1", 2024: "2"}))
        part = make_doc({2025: "4"}, day=2)
        save_table(self.conn, part, partial=True)
        before = list(self.conn.iterdump())
        with self.assertRaises(Conflict):
            save_table(self.conn, part)
        self.assertEqual(list(self.conn.iterdump()), before)
        self.assertEqual(self.values()["2024"], (2, "valid"))
        save_table(self.conn, part, partial=True)       # 用原来的方式重放没有变化
        self.assertEqual(sorted(self.conn.iterdump()), sorted(before))

    def test_one_indicator_missing_in_a_period(self):
        # 2024 只有指标 a，没有 b：要提示，b 的旧值待核，不算失效
        save_table(self.conn, make_doc({2025: "1", 2024: "2"}, ids=("a", "b")))
        doc = make_doc({2025: "1", 2024: "2"}, day=2, ids=("a", "b"))
        doc["results"][0][1]["values"].pop()
        _, missing = save_table(self.conn, doc)
        self.assertEqual(missing, ["2024YY b (0 of 1 areas)"])
        self.assertEqual(self.missing(), [("2024YY", "b")])
        self.assertEqual(self.status("b", "2024YY"), "pending")
        self.assertEqual(self.status("a", "2024YY"), "valid")

    def test_special_value_with_two_areas(self):
        # "--" 的两个地区字段冲突，不知道是谁的：旧值待核，不算失效
        for text in ("--", ""):
            with self.subTest(text):
                table_id = f"t{text}"
                save_table(self.conn, make_doc({2025: "1", 2024: "2"}, table_id=table_id))
                doc = make_doc({2025: "1", 2024: text}, day=2, table_id=table_id)
                doc["results"][0][1]["values"][0]["areaCode"] = "110000000000"
                data, _ = save_table(self.conn, doc)
                self.assertEqual(len(data["problems"] + data["special"]), 1)
                self.assertEqual(self.values(table_id)["2024"], (2, "pending"))

    def test_unit_changes(self):
        # 局部只改 2025 的单位：2024 保留自己的单位，变化记进历史
        save_table(self.conn, make_doc({2025: "1", 2024: "2"}, unit="吨"))
        save_table(self.conn, make_doc({2025: "1"}, day=2, unit="公斤"), partial=True)
        units = dict(self.conn.execute("SELECT period, unit FROM data_values"))
        self.assertEqual(units, {"2025YY": "公斤", "2024YY": "吨"})
        self.assertEqual(self.conn.execute("SELECT period, unit, value FROM value_history").fetchall(),
                         [("2025YY", "吨", 1)])
        self.assertEqual([r[7:11] for r in get_rows(self.conn, "2024", "year")], [(2, "吨", "吨", "valid")])
        self.assertEqual([r[7:11] for r in get_rows(self.conn, "2025", "year")], [(1, "公斤", "公斤", "valid")])

    def test_unit_to_check(self):
        # 单位说不清：数据照常入库，标准单位为空，写明原因。数值不变
        def named(day, name):
            doc = make_doc({2025: "101.5"}, day=day, unit="%")
            doc["results"][0][0]["values"][0]["i_showname"] = name
            return doc
        save_table(self.conn, named(1, "某指数"))
        self.assertEqual(self.conn.execute("SELECT value, unit, unit_std, status FROM data_values").fetchall(),
                         [(101.5, "%", None, "valid")])
        self.assertEqual(self.conn.execute("SELECT unit_std, unit_note FROM data_values").fetchall(),
                         [(None, "index without a base")])
        self.assertEqual(get_rows(self.conn, "2025", "year")[0][8:10], ("%", "to check"))
        # 网站后来写清了基期：自动认出，原来的样子进历史
        save_table(self.conn, named(2, "某指数 (上年=100)"))
        self.assertEqual(self.conn.execute("SELECT value, unit, unit_std FROM data_values").fetchall(),
                         [(101.5, "%", "指数（上年=100）")])
        self.assertEqual(self.conn.execute("SELECT value, unit, unit_std FROM value_history").fetchall(),
                         [(101.5, "%", None)])

    def test_names_differ_between_periods(self):
        # 同一指标两期的名称不同：原因跟着每个值走，和文件里的先后顺序无关，局部更新也不会丢
        def named(day, names):
            doc = make_doc({year: "101" for year in names}, day=day, unit="%")
            for period in doc["results"][0]:
                period["values"][0]["i_showname"] = names[int(period["code"][:4])]
            return doc
        notes = "SELECT period, unit_note FROM data_values ORDER BY period"
        expected = [("2024YY", "index without a base"), ("2025YY", None)]
        for years in ((2024, 2025), (2025, 2024)):
            with self.subTest(years):
                self.conn.close()
                self.setUp()
                names = {2024: "价格指数", 2025: "a"}
                save_table(self.conn, named(1, {y: names[y] for y in years}))
                self.assertEqual(self.conn.execute(notes).fetchall(), expected)
                self.assertEqual(self.conn.execute("SELECT name FROM indicators").fetchall(), [("a",)])
                save_table(self.conn, named(2, {2025: "b"}), partial=True)
                self.assertEqual(self.conn.execute(notes).fetchall(), expected)
                self.assertEqual(self.conn.execute("SELECT name FROM indicators").fetchall(), [("b",)])
                # 局部更新较早的一期，不会把清单改回旧名称
                save_table(self.conn, named(3, {2024: "c"}), partial=True)
                self.assertEqual(self.conn.execute("SELECT name FROM indicators").fetchall(), [("b",)])

    def test_same_time_other_content(self):
        # 同一秒的另一个文件：拒绝，数据库和问题清单都不变
        save_table(self.conn, make_doc({2025: "1", 2024: "abc"}))
        before = list(self.conn.iterdump())
        for partial in (False, True):
            with self.assertRaises(Conflict):
                save_table(self.conn, make_doc({2025: "4", 2024: "2"}), partial=partial)
        self.assertEqual(list(self.conn.iterdump()), before)
        # 同一个文件再来一次：不算冲突，也没有变化
        save_table(self.conn, make_doc({2025: "1", 2024: "abc"}))
        self.assertEqual(sorted(self.conn.iterdump()), sorted(before))

    def test_value_comes_back(self):
        save_table(self.conn, make_doc({2025: "1", 2024: "2"}))
        save_table(self.conn, make_doc({2025: "1", 2024: ""}, day=2))
        self.assertEqual(self.values()["2024"], (2, "expired"))
        save_table(self.conn, make_doc({2025: "1", 2024: "2"}, day=3))
        self.assertEqual(self.values()["2024"], (2, "valid"))
        self.assertEqual([h[2] for h in self.history()], ["valid", "expired"])

    def test_partial_update(self):
        save_table(self.conn, make_doc({2025: "1", 2024: "2", 2023: "3", 2022: "5"}))
        save_table(self.conn, make_doc({2025: "4", 2024: "abc", 2023: ""}, day=2), partial=True)
        self.assertEqual(self.values(), {"2025": (4, "valid"), "2024": (2, "pending"),
                                         "2023": (3, "expired"), "2022": (5, "valid")})

    def test_removed_indicator(self):
        save_table(self.conn, make_doc({2025: "1"}, ids=("a", "b")))
        save_table(self.conn, make_doc({2025: "1"}, day=2))
        self.assertEqual(self.conn.execute(
            "SELECT indicator_id, status FROM data_values ORDER BY indicator_id").fetchall(),
            [("a", "valid"), ("b", "expired")])

    def test_tables_and_sources_are_separate(self):
        # 同一个指标编号出现在另一张表和另一个库
        save_table(self.conn, make_doc({2025: "1", 2024: "2"}))
        save_table(self.conn, make_doc({2025: "7", 2024: "8"}, table_id="t2"))
        save_table(self.conn, make_doc({2025: "9", 2024: "10"}, code="6"))
        save_table(self.conn, make_doc({2025: "4", 2024: ""}, day=2))
        self.assertEqual(self.values(), {"2025": (4, "valid"), "2024": (2, "expired")})
        self.assertEqual(self.values("t2"), {"2025": (7, "valid"), "2024": (8, "valid")})
        self.assertEqual(self.values("t1", "6"), {"2025": (9, "valid"), "2024": (10, "valid")})

    def test_older_file_is_refused(self):
        save_table(self.conn, make_doc({2025: "4"}, day=2))
        with self.assertRaises(ValueError):
            save_table(self.conn, make_doc({2025: "1"}, day=1))
        self.assertEqual(self.values(), {"2025": (4, "valid")})

    def test_failure_restores_everything(self):
        save_table(self.conn, make_doc({2025: "1", 2024: "2"}))
        before = list(self.conn.iterdump())
        # 最后一步写问题清单时出错，前面写的也要撤回
        with patch("database.json.dumps", side_effect=RuntimeError("test")), self.assertRaises(RuntimeError):
            save_table(self.conn, make_doc({2025: "4", 2024: "abc"}, day=2))
        self.conn.commit()
        self.assertEqual(list(self.conn.iterdump()), before)


    def test_frequencies_are_not_mixed(self):
        # 同一个指标编号、同一年：年、季、月各存各的，查询时也分开
        wanted = {"3": ("2025YY", "2025", "year", 1), "2": ("202501SS", "2025Q1", "quarter", 2),
                  "1": ("202501MM", "2025-01", "month", 3)}
        for code, (raw, _, _, number) in wanted.items():
            doc = make_doc({2025: str(number)}, code=code)
            doc["results"][0][0]["code"] = raw
            save_table(self.conn, doc)
        for raw, period, frequency, number in wanted.values():
            rows = get_rows(self.conn, period, frequency)
            self.assertEqual([r[4:8] for r in rows], [(period, frequency, raw, number)])
        self.assertEqual(get_rows(self.conn, "2025", "month"), [])
        self.assertEqual(get_rows(self.conn, "2025Q1", "year"), [])


class TestOldDatabase(unittest.TestCase):
    def test_old_structure_is_not_touched(self):
        # 上一版 v2 的 indicators 只有 4 列：安全停止，一个字节都不改
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.db"
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE indicators (source TEXT, indicator_id TEXT, name TEXT, unit TEXT, "
                         "PRIMARY KEY (source, indicator_id))")
            conn.execute("INSERT INTO indicators VALUES ('3', 'a', 'x', 'y')")
            conn.commit()
            conn.close()
            old = path.read_bytes()
            for name in ("database.py", "query.py"):
                with self.subTest(name), patch("config.DB_FILE", path), \
                        self.assertRaises(SystemExit) as stop:
                    runpy.run_path(str(Path(__file__).with_name(name)), run_name="__main__")
                self.assertIn("old structure", str(stop.exception))
                self.assertEqual(path.read_bytes(), old)

    def test_incomplete_or_older_database(self):
        # 少一张表：查询时提示先运行 database.py。少了地区外键的旧库：两边都停止
        for change, words in (("DROP TABLE areas", "is missing"), (None, "old structure")):
            with self.subTest(words), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "old.db"
                conn = sqlite3.connect(path)
                create_tables(conn)
                if change:
                    conn.execute(change)
                else:
                    columns = TABLES["data_values"].replace("FOREIGN KEY (area) REFERENCES areas (area)", "")
                    conn.execute("DROP TABLE data_values")
                    conn.execute(f"CREATE TABLE data_values ({columns.strip().rstrip(',')})")
                    with self.assertRaises(WrongDatabase):
                        create_tables(conn)
                conn.commit()
                conn.close()
                old = path.read_bytes()
                with patch("config.DB_FILE", path), self.assertRaises(SystemExit) as stop:
                    runpy.run_path(str(Path(__file__).with_name("query.py")), run_name="__main__")
                self.assertIn(words, str(stop.exception))
                self.assertEqual(path.read_bytes(), old)

    def test_reason_is_added_to_an_older_database(self):
        # 旧程序建的 missing_parts 没有原因：只加一列，其他一个字都不变，再导入一次就填上
        # missing_parts of an older program has no reason: one more column, nothing else changes, the next import fills it in
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.db"
            conn = sqlite3.connect(path)
            self.addCleanup(conn.close)
            create_tables(conn)
            doc = make_doc({2024: "1", 2022: "3"})
            save_table(conn, doc)
            conn.execute("CREATE TABLE old AS SELECT source, table_id, period, indicator_id, area FROM missing_parts")
            conn.execute("DROP TABLE missing_parts")
            conn.execute(f"CREATE TABLE missing_parts ({TABLES['missing_parts'].replace('area TEXT, reason TEXT,', 'area TEXT,')})")
            conn.execute("INSERT INTO missing_parts SELECT * FROM old")
            conn.execute("DROP TABLE old")
            conn.commit()
            everything = {name: conn.execute(f"SELECT * FROM {name}").fetchall() for name in TABLES}
            # 查询照常能用，不改文件 / asking still works and changes nothing
            before = path.read_bytes()
            with patch("config.DB_FILE", path), patch("sys.argv", ["query.py"]), contextlib.redirect_stdout(io.StringIO()):
                with contextlib.suppress(SystemExit):
                    runpy.run_path(str(Path(__file__).with_name("query.py")), run_name="__main__")
            self.assertEqual(path.read_bytes(), before)
            create_tables(conn)
            self.assertEqual({name: conn.execute(f"SELECT * FROM {name}").fetchall() for name in TABLES if name != "missing_parts"},
                             {name: rows for name, rows in everything.items() if name != "missing_parts"})
            self.assertEqual(conn.execute("SELECT * FROM missing_parts").fetchall(), [(*row, None) for row in everything["missing_parts"]])
            self.assertFalse(is_imported(conn, doc))
            save_table(conn, doc)
            self.assertEqual(conn.execute("SELECT period, reason FROM missing_parts").fetchall(), [("2023YY", completeness.NOT_KNOWN), ("2025YY", completeness.NOT_DUE)])
            self.assertTrue(is_imported(conn, doc))
            # 别的表结构不对，仍然一个字节都不改 / another table with a wrong structure still stops everything
            conn.execute("ALTER TABLE missing_parts DROP COLUMN reason")
            conn.execute("DROP TABLE problems")
            conn.execute("CREATE TABLE problems (x TEXT)")
            conn.commit()
            before = path.read_bytes()
            self.assertRaises(WrongDatabase, create_tables, conn)
            self.assertEqual(path.read_bytes(), before)

    def test_new_structure_is_accepted(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        create_tables(conn)
        create_tables(conn)
        conn.execute("DROP TABLE problems")
        conn.execute("CREATE TABLE problems (x TEXT)")
        with self.assertRaises(WrongDatabase):
            create_tables(conn)


class TestReadFailure(unittest.TestCase):
    def test_conflicting_file_is_kept(self):
        first, second = make_doc({2025: "1"}), make_doc({2025: "4"})
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        create_tables(conn)
        save_table(conn, first)
        with tempfile.TemporaryDirectory() as folder, patch.object(storage, "DATA", Path(folder)), \
                contextlib.redirect_stdout(io.StringIO()):
            storage.write_file(storage.table_file(second["table"]), second)
            raw = storage.table_file(second["table"]).read_bytes()
            self.assertIsNone(storage.file_problem(second["table"]))
            for _ in range(2):
                self.assertEqual(save_tables(conn, [second["table"]]), 1)
                # 冲突的文件不算完成，下次会重抓。原始文件没有动
                self.assertIsNotNone(storage.file_problem(second["table"]))
                self.assertEqual(storage.table_file(second["table"]).read_bytes(), raw)
            files = list((Path(folder) / "rejected").rglob("*.json.gz"))
            self.assertEqual(len(files), 1)
            with gzip.open(files[0], "rt", encoding="utf-8") as f:
                self.assertEqual(json.load(f)["results"], second["results"])
            # 重抓后内容一样、时间更新：可以正常导入
            save_old(second["table"], second["indicators"], second["results"])
            self.assertIsNone(storage.file_problem(second["table"]))
            self.assertEqual(save_tables(conn, [second["table"]]), 0)
        self.assertEqual(conn.execute("SELECT value FROM data_values").fetchall(), [(4,)])
        self.assertEqual(conn.execute("SELECT value FROM value_history").fetchall(), [(1,)])

    def test_one_unreadable_file(self):
        # 第二张表读到一半出错：其他两张照常导入，返回失败数
        docs = [make_doc({2025: str(n)}, table_id=f"t{n}") for n in (1, 2, 3)]
        tables = [doc["table"] for doc in docs]
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        create_tables(conn)
        with tempfile.TemporaryDirectory() as folder, patch.object(storage, "DATA", Path(folder)), \
                contextlib.redirect_stdout(io.StringIO()):
            for table, doc in zip(tables, docs):
                save_old(table, doc["indicators"], doc["results"])
            real_load = storage.load
            calls = []

            def broken(table):
                calls.append(table["id"])
                if table["id"] == "t2":
                    raise EOFError("test")
                return real_load(table)

            with patch.object(storage, "load", broken):
                self.assertEqual(save_tables(conn, tables), 1)
        # 每个文件只读一次，检查过的内容就是写入的内容
        self.assertEqual(calls, ["t1", "t2", "t3"])
        self.assertEqual({r[0] for r in conn.execute("SELECT table_id FROM data_values")}, {"t1", "t3"})


if __name__ == "__main__":
    unittest.main()
