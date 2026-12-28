"""
Test the failure cases with fake responses, no request is sent
Run: python -m unittest
"""
import contextlib
import gzip
import io
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import client
import lock
import main
import storage
import tasks
from client import RequestFailed, StopCrawling
from config import DATABASES, PROVINCES
from fetcher import fetch_table, find_gaps, find_incomplete, read_number, to_number

NATIONAL = {"id": "t1", "path": "national", "code": "3", "root_id": "r1"}
PROVINCE = {"id": "t1", "path": "province", "code": "4", "root_id": "r1"}


def reply(data, status=200):
    """假的网站响应"""
    return Mock(status_code=status, json=Mock(return_value=data), content=json.dumps(data).encode())


def ok(data):
    return reply({"success": True, "data": data})


def indicators(*ids):
    return ok({"list": [{"_id": i, "du": "u1", "du_name": "y"} for i in ids], "total": len(ids)})


def value(text="1", **changes):
    """一个正常的全国数值，changes 用来改坏它，改成 None 表示去掉这个字段"""
    v = {"_id": "a", "i_showname": "x", "du": "u1", "du_name": "y",
         "catalogid": "t1", "da": "000000000000", "value": text, **changes}
    return {k: x for k, x in v.items() if x is not None}


def period(*values, code="2025YY"):
    return {"code": code, "values": list(values)}


def save_old(table, indicator_list, results):
    """按以前的格式保存一个文件，现在的程序只读它"""
    storage.write_file(storage.table_file(table), {
        "database": DATABASES[table["code"]][0], "table": table,
        "fetched_at": datetime.now().isoformat(timespec="microseconds"),
        "indicators": indicator_list, "results": results})


def forget(table):
    """
    删掉测试文件夹里这张表的全部文件，以及索引和任务里的线索，像从来没有保存过一样
    Remove everything of this table, also what the index and the tasks know about it, as if it was never saved.
    """
    storage.table_file(table).unlink(missing_ok=True)
    shutil.rmtree(storage.table_folder(table), ignore_errors=True)
    storage.history_file(table).unlink(missing_ok=True)
    (storage.DATA / "index.db").unlink(missing_ok=True)
    if (storage.DATA / "tasks.db").exists():
        with contextlib.closing(sqlite3.connect(storage.DATA / "tasks.db")) as conn, conn, contextlib.suppress(sqlite3.OperationalError):
            # 刚建好的空文件里还没有表 / a new file has no tables yet
            conn.execute("UPDATE task_tables SET version = NULL WHERE source = ? AND table_id = ?", (table["code"], table["id"]))


def forget_all():
    """删掉测试文件夹里全部的表和记录 / remove all tables and records from the folder of the test"""
    for name in ("archive", "history"):
        shutil.rmtree(storage.DATA / name, ignore_errors=True)
    for name in ("tasks.db", "index.db"):
        (storage.DATA / name).unlink(missing_ok=True)


def save_catalog(tables):
    """把这些表写成临时文件夹里的目录，其他库是空的 / save these tables as the catalog, other databases are empty"""
    for code in DATABASES:
        path = storage.DATA / f"catalog_{code}.json"
        path.write_text(json.dumps([t for t in tables if t["code"] == code]), encoding="utf-8")


class FakeWebsite(unittest.TestCase):
    def setUp(self):
        # 不真的等待，也不真的联网，文件写到临时文件夹
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(patch.stopall)
        patch("progress.time.sleep").start()
        patch("config.HOME", Path(folder.name)).start()     # 设置和方案也写到临时文件夹 / settings and plans go there too
        self.request = patch("client.requests.request").start()
        patch.object(storage, "DATA", Path(folder.name)).start()
        patch.object(client, "MAX_REQUESTS", client.MAX_REQUESTS).start()
        client.request_count = 0
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def website(self, *replies):
        # 最后一个响应会一直重复，这样重试时也有响应
        replies = list(replies)
        self.request.side_effect = lambda *a, **k: replies.pop(0) if len(replies) > 1 else replies[0]


class TestFetch(FakeWebsite):
    def fetch(self, *replies, table=NATIONAL):
        self.website(*replies)
        return fetch_table(table)

    GOOD = (indicators("a"), ok([period(value())]))

    def test_good_table(self):
        for text in ("0", "-1.5", 3):
            with self.subTest(text):
                _, results = self.fetch(indicators("a"), ok([period(value(text))]))
                self.assertEqual(len(results), 1)

    def test_province_table(self):
        # 分省数据用 areaCode。历史空值可以没有地区
        good = value(da=None, areaCode="110000000000")
        batch = [period(good, code="202601MM"), period(value("", da=None), code="202512MM")]
        _, results = self.fetch(indicators("a"), ok(batch), table=PROVINCE)
        self.assertEqual(len(results), 1)

    def test_to_number(self):
        for text, number in (("0", 0), ("-1.5", -1.5), (" 12 ", 12), (3, 3), (2.5, 2.5)):
            with self.subTest(text):
                self.assertEqual(to_number(text), number)
        for bad in (True, False, "true", "1_2", "1,234", "1e5", "nan", "inf", float("nan"), "", "１２",
                    None, [1], {}, 10 ** 400, "9" * 400):
            with self.subTest(str(bad)[:20]):
                self.assertIsNone(to_number(bad))

    def test_number_is_never_changed_silently(self):
        for text in ("9007199254740992", "0.1", "1.50", "-0.0", "140012", 9007199254740992, "123456789.12"):
            with self.subTest(text):
                self.assertIsNotNone(to_number(text))
        # 浮点数存不准的，说明原因，不改成相近的数
        for text in ("9007199254740993", 9007199254740993, "0." + "0" * 400 + "1", "9" * 400, 10 ** 400,
                     "0.12345678901234567890"):
            with self.subTest(str(text)[:20]):
                self.assertEqual(read_number(text), (None, "cannot be stored exactly"))

    def test_native_json_numbers_keep_their_text(self):
        # 网站直接返回 JSON 数字时，小数和科学计数保留原文
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"success": true, "data": [12.5, 1e5, 1e-400, 9007199254740993, 7]}'
        self.website(response)
        data = client.ask("GET", "x")
        self.assertEqual(data, ["12.5", "1e5", "1e-400", 9007199254740993, 7])
        self.assertEqual([to_number(x) for x in data], [12.5, None, None, None, 7])

    def test_incomplete_periods(self):
        a, b = value(), value(_id="b")
        batch = [period(a, b), period(a, code="2024YY"), period(a, b, code="2023YY")]
        self.assertEqual(find_incomplete(NATIONAL, [batch]), [("2024YY", "b", 0)])
        batch[1]["values"].append(value("", _id="b"))       # 明确给了空值，不算缺
        self.assertEqual(find_incomplete(NATIONAL, [batch]), [])
        beijing = value(da=None, areaCode="110000000000")   # 分省只返回 1 个省
        self.assertEqual(find_incomplete(PROVINCE, [[period(beijing, code="202501MM")]]), [("202501MM", "a", 1)])

    def test_empty_period_before_the_table_starts(self):
        batch = [period(value(), code="2025YY"), period(code="2024YY")]
        self.assertEqual(len(self.fetch(indicators("a"), ok(batch))[1]), 1)

    def test_text_value_is_kept(self):
        # 不是数字的值原样保存，清洗时再隔离
        batch = [period(value()), period(value("abc"), code="2024YY")]
        _, results = self.fetch(indicators("a"), ok(batch))
        self.assertEqual(results[0][1]["values"][0]["value"], "abc")

    def test_bad_indicators_fail(self):
        cases = {
            "empty list": ok({"list": []}),
            "no list": ok({}),
            "list is text": ok({"list": "abc"}),
            "empty indicator": ok({"list": [{}]}),
            "indicator is None": ok({"list": [None]}),
            "duplicate id": indicators("a", "a"),
            "id is a list": ok({"list": [{"_id": ["a"], "du": "u1", "du_name": "y"}]}),
            "no unit code": ok({"list": [{"_id": "a", "du_name": "y"}]}),
            "no unit name": ok({"list": [{"_id": "a", "du": "u1"}]}),
            "data is None": ok(None),
            "not a dict": reply([]),
            "success is false": reply({"success": False, "message": "error"}),
            "server error": reply({}, 500),
        }
        for name, bad in cases.items():
            with self.subTest(name), self.assertRaises(RequestFailed):
                self.fetch(bad)

    def test_bad_values_fail(self):
        good = period(value())
        cases = {
            "empty response": [],
            "not a list": {"a": 1},
            "period is None": [None],
            "no values": [{"code": "2025YY"}],
            "all periods empty": [period()],
            "all values empty": [period(value(""))],
            "all values are text": [period(value("abc"))],
            "all values are nan": [period(value("nan"))],
            "all values are true": [period(value(True))],
            "all values are 1_2": [period(value("1_2"))],
            "all values are too big": [period(value(10 ** 400))],
            "all values are special": [period(value("--"))],
            "no period code": [{"values": [value()]}],
            "year 0000": [period(value(), code="0000YY")],
            "year 9999": [period(value(), code="9999YY")],
            "period code is a list": [period(value(), code=["2025YY"])],
            "period of another frequency": [period(value(), code="202501MM")],
            "empty value structure": [period({})],
            "no value field": [period(value(None))],
            "wrong indicator": [period(value(), value(_id="b"))],
            "indicator id is a list": [period(value(), value(_id=["a"]))],
            "wrong table": [period(value(catalogid="t2"))],
            "no table id": [period(value(catalogid=None))],
            "wrong unit": [period(value(du="u2"))],
            "same unit code, other name": [period(value(du_name="t"))],
            "no unit code": [period(value(du=None))],
            "no unit name": [period(value(du_name=None))],
            "no area": [period(value(da=None))],
            "unknown area": [period(value(da="990000000000"))],
            "area is a list": [period(value(da=["000000000000"]))],
            "two different areas": [period(value(areaCode="110000000000"))],
            "duplicate value": [period(value("1"), value("2"))],
        }
        for name, batch in cases.items():
            with self.subTest(name), self.assertRaises(RequestFailed):
                self.fetch(indicators("a"), ok(batch))

    def test_blank_unit_fails(self):
        # 单位名称只有空格：没有一个值能用，不能算成功
        bad = ok({"list": [{"_id": "a", "du": "u1", "du_name": " "}]})
        with self.assertRaises(RequestFailed):
            self.fetch(bad, ok([period(value(du_name=" "))]))

    def test_same_area_in_both_fields(self):
        _, results = self.fetch(indicators("a"), ok([period(value(areaCode="000000000000"))]))
        self.assertEqual(len(results), 1)

    def test_gaps_are_reported(self):
        def gaps(*batch, year=2025):
            return find_gaps(NATIONAL, [list(batch)], year)
        y25, y24, y23, y22 = (period(value(), code=f"{y}YY") for y in (2025, 2024, 2023, 2022))
        self.assertEqual(gaps(y25, y24, y23), [])
        self.assertEqual(gaps(y25, y22), ["2023YY", "2024YY"])                      # 整期没有返回
        self.assertEqual(gaps(y25, period(code="2024YY"), y23), ["2024YY"])         # 返回了但是空的
        self.assertEqual(gaps(y24, y23), ["2025YY"])                                # 最新一期没有返回
        self.assertEqual(gaps(y25, y24, period(code="2023YY"), y22, period(code="2021YY")), ["2023YY"])
        # 合法的历史空期：表开始之前，或者网站明确给了空值
        self.assertEqual(gaps(y25, y24, period(code="2023YY"), period(code="2022YY")), [])
        self.assertEqual(gaps(y25, period(value(""), code="2024YY"), y23), [])
        # 第二个响应少了较早的一期
        self.assertEqual(find_gaps(NATIONAL, [[y25, y24], [y25]], 2025), ["2024YY"])

    def test_missing_indicator_fails(self):
        with self.assertRaises(RequestFailed):
            self.fetch(indicators("a", "b"), ok([period(value())]))

    def test_bad_month_and_quarter_fail(self):
        good = value(da=None, areaCode="110000000000")
        for code, period_code in (("4", "202613MM"), ("4", "202600MM"), ("5", "202605SS")):
            with self.subTest(period_code), self.assertRaises(RequestFailed):
                self.fetch(indicators("a"), ok([period(good, code=period_code)]),
                           table={**PROVINCE, "code": code})

    def test_timeout_fails(self):
        self.request.side_effect = requests.Timeout
        with self.assertRaises(RequestFailed):
            fetch_table(NATIONAL)
        self.assertEqual(self.request.call_count, 4)    # 1 次加 3 次重试

    def test_same_cell_with_and_without_area(self):
        # 同一格有数值，又有一条没写地区的空值：算重复，先后都一样 / a value and an empty value without an area for the same cell
        empty = value("", da=None)
        for values in ([value("7"), empty], [empty, value("7")], [empty, empty]):
            with self.assertRaisesRegex(RequestFailed, "Duplicate value: 2 values of a in 2025YY, but there are 1 areas"):
                self.fetch(indicators("a"), ok([period(*values)]))
        # 分省表里，没写地区的空值正好补足 31 条是正常的，再多一条就是重复 / with provinces, 31 values are normal, one more is not
        table = {**NATIONAL, "code": "6"}
        some = [value("7", da=None, areaCode=x["value"]) for x in PROVINCES[:20]]
        good = some + [empty] * 11
        self.fetch(indicators("a"), ok([period(*good)]), table=table)
        with self.assertRaisesRegex(RequestFailed, "Duplicate value: 32 values"):
            self.fetch(indicators("a"), ok([period(*good, empty)]), table=table)

    def test_restricted_stops_at_once(self):
        for status in (401, 403, 429):
            self.request.reset_mock()
            with self.subTest(status), self.assertRaises(StopCrawling):
                self.fetch(reply({}, status))
            self.assertEqual(self.request.call_count, 1)
            # 没有经过 online() 也不能再发 / nothing more is sent, also without online()
            self.assertRaises(client.Blocked, self.fetch, *self.GOOD)
            self.assertEqual(self.request.call_count, 1)
            lock.clear_block(lock.read_block())


class TestFilesAndExitCode(FakeWebsite):
    GOOD = (indicators("a"), ok([period(value())]))
    BAD = (indicators("a"), ok([]))

    def run_main(self, *replies):
        self.website(*replies)
        save_catalog([NATIONAL])
        with patch.object(main, "DB_FILE", storage.DATA / "test.db"), \
                patch.object(sys, "argv", ["main.py", "--table", "3:t1"]):
            return main.main()

    def test_main_exit_code(self):
        self.assertEqual(self.run_main(*self.BAD), 1)
        self.assertIsNotNone(storage.file_problem(NATIONAL))
        self.assertEqual(self.run_main(reply({}, 403)), 1)
        # 网站限制访问后，没有明确继续就不再请求 / after 403 nothing is asked until the user says go on
        self.assertEqual((self.run_main(*self.GOOD[1:]), self.request.call_count), (1, 3))
        tasks.main(["resume"])
        self.assertEqual(self.run_main(*self.GOOD[1:]), 0)      # 指标清单已存好 / the indicators are saved
        self.assertIsNone(storage.file_problem(NATIONAL))

    def old_file(self):
        """一个好的旧格式文件，返回它的路径和内容"""
        save_old(NATIONAL, [{"_id": "a", "du": "u1", "du_name": "y"}], [[period(value())]])
        return storage.table_file(NATIONAL), storage.load(NATIONAL)

    def test_bad_file_is_not_replaced(self):
        path, _ = self.old_file()
        good = path.read_bytes()
        cases = {
            "empty file": b"",
            "half file": good[:len(good) // 2],
            "not gzip": b"hello",
            "not json": gzip.compress(b"hello"),
            "other content": gzip.compress(b"{}"),
            "json list": gzip.compress(b"[]"),
        }
        for name, content in cases.items():
            with self.subTest(name):
                forget(NATIONAL)
                path.write_bytes(content)
                self.assertIsNotNone(storage.file_problem(NATIONAL))
                # 旧文件读不出，没法比较：不请求，不换，等用户检查 / it cannot be read, so nothing is asked and nothing replaces it
                self.request.reset_mock()
                self.assertEqual(self.run_main(*self.GOOD), 1)
                self.request.assert_not_called()
                self.assertEqual((storage.all_versions(NATIONAL), path.read_bytes()), ([], content))
                # 用备份恢复以后照常 / after it was restored from a backup everything goes on
                path.write_bytes(good)
                self.assertEqual(self.run_main(), 0)

    def test_file_without_required_fields(self):
        # 旧文件里少了要用的内容，或内容不对：不算完成
        path, good = self.old_file()
        table = good["table"]
        cases = [{k: x for k, x in good.items() if k != name} for name in good]
        cases += [{**good, "table": {k: x for k, x in table.items() if k != name}} for name in ("id", "code")]
        cases += [{**good, "table": None}, {**good, "fetched_at": "2026-01-01T00:00:00+08:00"}, {**good, "fetched_at": 1},
                  {**good, "fetched_at": "2026-01-01"}]
        for doc in cases:
            with self.subTest(str(doc)[:150]):
                storage.write_file(path, doc)
                self.assertIsNotNone(storage.file_problem(NATIONAL))

    def test_path_comes_from_the_catalog(self):
        # 文件里的路径写错或没有，都用目录里的
        path, doc = self.old_file()
        for bad in ({**doc["table"], "path": "wrong"}, {k: x for k, x in doc["table"].items() if k != "path"}):
            storage.write_file(path, {**doc, "table": bad})
            self.assertEqual(storage.load_checked(NATIONAL)[0]["table"], NATIONAL)

    def test_file_of_another_table(self):
        path, _ = self.old_file()
        other = {**NATIONAL, "id": "t2"}
        storage.table_file(other).write_bytes(path.read_bytes())
        self.assertIsNotNone(storage.file_problem(other))

    def test_bad_response_is_kept(self):
        # 没通过检查的响应另外保存，连同原文，不会当成正常文件
        bad = ok([period(value(da="990000000000"))])
        self.assertEqual(self.run_main(indicators("a"), bad), 1)
        files = list((storage.DATA / "rejected").rglob("*.json.gz"))
        self.assertEqual(len(files), 1)
        doc = storage.read_file(files[0])
        self.assertIn("Unknown area", doc["reason"])
        self.assertEqual(doc["results"][0][0]["values"][0]["da"], "990000000000")
        self.assertEqual(doc["last_record"]["response"], bad.content.decode())
        self.assertEqual(storage.list_versions(NATIONAL), [])
        self.assertEqual(storage.file_problem(NATIONAL), "not saved")

    def test_write_failure(self):
        # 任何一个文件写不进去：停止，没有完整版本，也不留临时文件
        for good_writes in range(7):       # 开始时写两个、每次请求前写一个小文件，见 lock.py / two small files at the start and one before every request, see lock.py
            with self.subTest(good_writes):
                forget(NATIONAL)
                real, done = Path.replace, []

                def broken(path, target):
                    if len(done) == good_writes:
                        raise PermissionError("test")
                    done.append(target)
                    return real(path, target)

                with patch.object(Path, "replace", broken):
                    self.assertEqual(self.run_main(*self.GOOD), 1)
                self.assertEqual(storage.list_versions(NATIONAL), [])
                self.assertEqual(list(storage.DATA.rglob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
