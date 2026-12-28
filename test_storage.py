"""
Test the saved versions, the index and the original table. No request is sent.
测试保存的版本、索引和原表还原，不联网。
Run: python -m unittest
"""
import contextlib
import io
import threading
import json
import re
import sqlite3
import unittest
from datetime import datetime
from unittest.mock import patch

import requests

import client
import completeness
import fetcher
import fields
import index
import main
import original
import storage
import tasks
from config import BASE, DATABASES, PROVINCES
from test_fetcher import NATIONAL, PROVINCE, FakeWebsite, forget, save_old
from test_samples import READY, TABLES

INDICATORS = [{"_id": i, "i_showname": f"指标{i} ", "_name": "指标", "du": "u1", "du_name": "万人", "ds_order": n,
               "ek": f"x|{i}", "kj1_name": "上年=100", "dp_name": "本期", "num_accuracy_value": "1",
               "i_mark": f"说明{i}\n第二行", "i_annotation": None, "extra": 1.50} for n, i in enumerate("ab", 1)]


def text_of(data, **more):
    """像网站一样的响应原文：有空格、小数和多余字段 / a response text with spaces, decimals and more fields"""
    text = json.dumps({"state": 20000, "data": data, "success": True, "message": "成功", **more},
                      ensure_ascii=False, indent=1)
    return re.sub(r"\b1\.5\b", "1.50", text) + "\n"


def values(table, ids, texts):
    """texts: {期间: 原文} / {period: value text}"""
    if table["code"] in "321":
        areas = [{"da": "000000000000", "da_name": "全国"}]
    else:
        areas = [{"areaCode": x["value"], "area": f"Name {x['value'][:2]}"} for x in PROVINCES]
    return [{"code": code, "name": f"{code[:4]}年", "values": [
        {"_id": i, "i_showname": f"指标{i} ", "du": "u1", "du_name": "万人", "catalogid": table["id"], "value": text, **area}
        for i in ids for area in areas]} for code, text in texts.items()]


class FakeTables(FakeWebsite):
    def setUp(self):
        super().setUp()
        self.texts = {"2025YY": "1.50", "2024YY": "", "2023YY": "--"}
        self.sent = []
        self.request.side_effect = self.answer

    def answer(self, method, url, params=None, json=None, **_):
        r = requests.Response()
        r.status_code = 200
        if params:
            data = {"list": INDICATORS, "total": len(INDICATORS)}
        else:
            table = PROVINCE if len(json["das"]) > 1 else NATIONAL
            texts = self.texts if table is NATIONAL else {"202601MM": "100.0", "202512MM": ""}
            data = values(table, json["indicatorIds"], texts)
        r._content = text_of(data).encode()
        self.sent.append((method, url, {"params": params} if params else {"json": json}, r.text))
        return r

    def collect(self, table=NATIONAL, refresh=False):
        """抓一张表，返回版本文件夹 / fetch one table, return the version folder"""
        self.sent.clear()
        tasks.get_doc(table, refresh)
        return storage.list_versions(table)[0]


class TestVersions(FakeTables):
    def test_every_response_is_saved_as_it_is(self):
        # 请求、网址、时间和响应原文，和实际发出、收到的一样 / everything is the same as sent and received
        for table, count in ((NATIONAL, 2), (PROVINCE, 3)):
            with self.subTest(table["path"]):
                forget(NATIONAL)
                folder = self.collect(table)
                records = [storage.read_file(storage.batch_file(folder, n)) for n in range(count)]
                self.assertEqual([(r["method"], r["url"], r["request"], r["response"]) for r in records], self.sent)
                self.assertEqual([r["url"] for r in records],
                                 [BASE + "new/queryIndicatorsByCid"] + [BASE + "stream/esData"] * (count - 1))
                self.assertEqual([r["kind"] for r in records], ["indicators"] + ["values"] * (count - 1))
                self.assertEqual({r["status"] for r in records}, {200})
                self.assertIn('"extra": 1.50', records[0]["response"])
                last = storage.read_file(folder / storage.LAST_FILE)
                self.assertEqual((last["table"], last["database"]), (table, DATABASES[table["code"]][0]))
                self.assertEqual((last["started_at"], last["fetched_at"]),
                                 (records[0]["fetched_at"], records[-1]["fetched_at"]))
                self.assertEqual(len(last["files"]), count)
                self.assertEqual(storage.load(table)["times"], [r["fetched_at"] for r in records[1:]])

    def test_old_versions_and_old_files_stay(self):
        save_old(NATIONAL, INDICATORS, [values(NATIONAL, "ab", {"2025YY": "9"})])
        old = storage.table_file(NATIONAL).read_bytes()
        self.assertEqual(storage.load(NATIONAL)["results"][0][0]["values"][0]["value"], "9")
        # 正在用的旧文件坏了：没法比较，不请求也不换 / the old file in use is bad: nothing can be compared, nothing is asked
        storage.table_file(NATIONAL).write_bytes(b"x")
        self.sent.clear()
        with self.assertRaisesRegex(tasks.NotReplaced, "The version old in use cannot be read"):
            tasks.get_doc(NATIONAL)
        self.assertEqual((self.sent, storage.all_versions(NATIONAL)), ([], []))
        storage.table_file(NATIONAL).write_bytes(old)
        first = self.collect(refresh=True)
        before = {p: p.read_bytes() for p in first.iterdir()}
        self.texts["2025YY"] = "2.5"
        second = self.collect(refresh=True)
        (first / "001.json.gz").write_bytes(b"broken")
        self.assertGreater(second.name, first.name)
        self.assertEqual(storage.load(NATIONAL)["results"][0][0]["values"][0]["value"], "2.5")
        self.assertEqual((first / "001.json.gz").read_bytes(), b"broken")
        # 好的旧版本仍然可以单独读 / a good old version can still be read
        (first / "001.json.gz").write_bytes(before[first / "001.json.gz"])
        self.assertEqual(storage.load_version(first)["results"][0][0]["values"][0]["value"], "1.50")
        self.assertEqual(storage.table_file(NATIONAL).read_bytes(), old)

    def test_any_change_is_found(self):
        folder = self.collect(PROVINCE)
        files = {p.name: p.read_bytes() for p in folder.iterdir()}
        last = storage.read_file(folder / storage.LAST_FILE)
        record = storage.read_file(folder / "001.json.gz")

        def write(name, doc):
            (folder / name).unlink()
            storage.write_file(folder / name, doc)

        cases = {
            "file lost": lambda: (folder / "002.json.gz").unlink(),
            "file changed": lambda: write("001.json.gz", {**record, "response": record["response"].replace("100.0", "200.0")}),
            "time changed": lambda: write("001.json.gz", {**record, "fetched_at": "2020-01-01T00:00:00"}),
            "files swapped": lambda: [(folder / a).write_bytes(files[b]) for a, b in
                                      (("001.json.gz", "002.json.gz"), ("002.json.gz", "001.json.gz"))],
            "shorter list": lambda: write(storage.LAST_FILE, {**last, "files": last["files"][:-1]}),
            "other version": lambda: write(storage.LAST_FILE, {**last, "version": "x"}),
            "other table": lambda: write(storage.LAST_FILE, {**last, "table": {**last["table"], "id": "t2"}}),
            "other request": lambda: write("001.json.gz", {**record, "url": "x"}),
            "broken list": lambda: (folder / storage.LAST_FILE).write_bytes(b"x"),
        }
        self.assertIsNone(storage.file_problem(PROVINCE))
        for name, change in cases.items():
            with self.subTest(name):
                change()
                self.assertNotIn(storage.file_problem(PROVINCE), (None, "not saved"))
                for path in folder.iterdir():
                    path.unlink()
                for file, content in files.items():
                    (folder / file).write_bytes(content)
                self.assertIsNone(storage.file_problem(PROVINCE))

    def test_unfinished_version_is_not_a_table(self):
        folder = self.collect()
        (folder / storage.LAST_FILE).unlink()
        # 完成过的缺了文件，是损坏，不是没抓完 / it was finished once, so this is damage and not an unfinished version
        self.assertEqual(storage.file_problem(NATIONAL), "ValueError: version.json.gz is missing")
        # 只写过“开始抓”的才是没抓完 / only "started" means it was never finished
        (folder / storage.DECISION_FILE).unlink()
        storage.history_file(NATIONAL).unlink()
        index.index_file().unlink()
        storage.write_decision(folder, storage.STARTED)
        self.assertEqual(storage.file_problem(NATIONAL), "not saved")
        self.assertEqual(index.rebuild(), 0)

    def test_a_saved_response_is_never_replaced(self):
        folder = self.collect()
        old = (folder / "000.json.gz").read_bytes()
        with self.assertRaises(FileExistsError):
            storage.save_batch(folder, 0, {})
        self.assertEqual((folder / "000.json.gz").read_bytes(), old)


class TestIndex(FakeTables):
    def dump(self):
        with contextlib.closing(sqlite3.connect(index.index_file())) as conn:
            return {name: set(conn.execute(f"SELECT * FROM {name}")) for name in index.TABLES}

    def test_index_can_be_made_again(self):
        folder = self.collect()
        other = {**PROVINCE, "id": "t1", "code": "4"}
        self.collect(other)
        before = self.dump()
        self.assertEqual({k: len(x) for k, x in before.items()}, {"versions": 2, "batches": 5, "batch_indicators": 4})
        index.index_file().unlink()
        self.assertEqual(index.rebuild(), 2)
        self.assertEqual(self.dump(), before)
        # 由指标找到原始响应文件 / from an indicator to the file with its response
        with contextlib.closing(index.open_index()) as conn:
            for code, number in (("3", 1), ("4", 2)):
                path = storage.DATA / index.find_batch(conn, code, "t1", "b")
                record = storage.read_file(path)
                self.assertEqual(record["number"], number)
                self.assertIn("b", record["request"]["json"]["indicatorIds"])
            self.assertEqual(storage.DATA / index.find_batch(conn, "3", "t1", "a", folder.name), folder / "001.json.gz")
            self.assertIsNone(index.find_batch(conn, "3", "t1", "no"))
            self.assertIsNone(index.find_batch(conn, "3", "t1", "a", "no"))

    def test_bad_version_is_listed(self):
        good = self.collect()
        with contextlib.redirect_stdout(io.StringIO()):
            tasks.get_doc(NATIONAL, True)
        (good / "001.json.gz").write_bytes(b"broken")
        self.assertEqual(index.rebuild(), 2)
        with contextlib.closing(index.open_index()) as conn:
            rows = conn.execute("SELECT version = ?, problem IS NULL FROM versions", (good.name,)).fetchall()
        self.assertEqual(set(rows), {(1, 0), (0, 1)})

    def test_wrong_or_broken_version_file(self):
        # 库和表以文件夹为准，坏版本也要列出来 / the folder says which table it is, bad versions are listed too
        folder = self.collect()
        path = folder / storage.LAST_FILE
        last = storage.read_file(path)
        for change in (lambda: path.write_bytes(b"x"), lambda: storage.write_file(path, []),
                       lambda: storage.write_file(path, {**last, "table": {**last["table"], "id": "t9"}})):
            path.unlink()
            change()
            with self.subTest(path.read_bytes()[:20]):
                self.assertEqual(index.rebuild(), 1)
                with contextlib.closing(index.open_index()) as conn:
                    row = conn.execute("SELECT source, table_id, problem IS NULL, status FROM versions").fetchall()
                self.assertEqual(row, [("3", "t1", 0, "incomplete")])

    def test_index_problem_does_not_hurt_the_table(self):
        index.index_file().parent.mkdir(exist_ok=True)
        index.index_file().write_bytes(b"not a database")
        with patch.object(index, "rebuild", side_effect=OSError("test")):
            self.collect()
        self.assertIsNone(storage.file_problem(NATIONAL))
        # 重建失败时旧索引不变 / if it cannot be made again, the old one stays
        with patch.object(index, "add_version", side_effect=sqlite3.OperationalError("test")), \
                self.assertRaises(sqlite3.OperationalError):
            index.rebuild()
        self.assertEqual(index.index_file().read_bytes(), b"not a database")
        self.assertEqual(index.rebuild(), 1)
        self.assertEqual(list(storage.DATA.glob("*.tmp")), [])


    def test_index_of_an_older_program(self):
        # 旧程序建的索引少一列，要自动重建；结构相同时不重建
        # an index with a missing column is made again, an index with the right columns is not
        self.collect()
        before = self.dump()
        with contextlib.closing(sqlite3.connect(index.index_file())) as conn, conn:
            conn.execute("ALTER TABLE versions DROP COLUMN signature")
        with contextlib.closing(index.open_index()):
            self.assertEqual(self.dump(), before)
        with patch("index.rebuild") as rebuild, contextlib.closing(index.open_index()):
            rebuild.assert_not_called()


    def open_together(self, count=8):
        """
        Open the index in several threads at the same moment, return the errors
        几个线程同时打开索引并查一张表，返回出现的错误。
        """
        errors, start = [], threading.Barrier(count)

        def look():
            start.wait()
            try:
                with contextlib.closing(index.open_index()) as conn:
                    self.assertIsNone(index.table_status(conn, NATIONAL)["problem"])
            except Exception as e:
                errors.append(f"{type(e).__name__}: {e}")
        threads = [threading.Thread(target=look) for _ in range(count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return errors

    def test_old_index_opened_by_several_at_once(self):
        # 旧索引、没有索引时，几个请求同时到，都不能出错 / an old index or none at all, and several requests at the same moment
        self.collect()
        before = self.dump()
        for _ in range(10):
            with contextlib.closing(sqlite3.connect(index.index_file())) as conn, conn:
                conn.execute("PRAGMA user_version = 1")
            self.assertEqual((self.open_together(), self.dump()), ([], before))
            index.index_file().unlink()     # 只是测试的临时文件 / only the temporary file of the test
            self.assertEqual((self.open_together(), self.dump()), ([], before))
        self.assertEqual(list(storage.DATA.glob("index.db.*")), [])

    def test_empty_index_that_somebody_writes(self):
        # 空索引正被别的程序写着：不能换掉，等它写完 / another program is writing into the empty index: it is not replaced
        self.collect()
        before, path, connect = self.dump(), index.index_file(), sqlite3.connect
        for content in (b"", path.read_bytes()):
            path.write_bytes(content)
            with contextlib.closing(connect(path, isolation_level=None)) as other, patch.object(index.sqlite3, "connect", lambda p, timeout=0, **more: connect(p, timeout=0.05, **more)):
                other.execute("BEGIN EXCLUSIVE")
                inode = path.stat().st_ino
                self.assertRaisesRegex(sqlite3.OperationalError, "locked", index.rebuild)
                self.assertRaisesRegex(sqlite3.OperationalError, "locked", index.open_index)
                self.assertEqual((path.stat().st_ino, path.read_bytes()), (inode, content))
                other.execute("ROLLBACK")
            index.rebuild()
            self.assertEqual(self.dump(), before)

    def test_damaged_index_is_made_again(self):
        # 索引文件本身坏了：自动重建，原始文件一个字节都不变 / a damaged index is made again, the saved files stay as they are
        folder = self.collect()
        before, files = self.dump(), {p: p.read_bytes() for p in folder.iterdir()}
        whole = index.index_file().read_bytes()
        pages = bytearray(whole)
        for start in range(4096, len(whole), 4096):
            pages[start:start + 200] = b"\xff" * 200
        broken_text = whole.replace(b"CREATE TABLE versions", b"CREATE TABL\xf6 versions", 1)
        with contextlib.closing(sqlite3.connect(index.index_file().with_name("broken.db"))) as conn:
            index.index_file().with_name("broken.db").write_bytes(broken_text)
            self.assertRaises(UnicodeDecodeError, conn.execute, "SELECT name FROM sqlite_master")
        broken_cell = whole.replace(b"archive/", b"archiv\xf6/", 1)
        self.assertNotEqual(broken_cell, whole)
        for name, content in {"broken text": broken_text, "broken cell": broken_cell, "garbage": b"not a database" * 500, "cut off": whole[:len(whole) // 3], "only the head": whole[:100],
                              "broken pages": bytes(pages), "empty": b""}.items():
            with self.subTest(name):
                index.index_file().write_bytes(content)
                self.assertEqual((self.open_together(), self.dump()), ([], before))
        self.assertEqual({p: p.read_bytes() for p in folder.iterdir()}, files)

    def test_locked_index_is_not_damaged(self):
        self.collect()
        with patch.object(index.sqlite3, "connect", side_effect=index.sqlite3.OperationalError("database is locked")):
            self.assertRaises(index.sqlite3.OperationalError, index.is_old, index.index_file())


class TestRefused(FakeTables):
    """
    Responses that cannot become a version. The original text is kept, with the reason.
    不能存成版本的响应：不算抓完，但原文要留下，并写明原因。
    """
    def refuse(self, change, reason):
        real = self.answer

        def answer(method, url, params=None, json=None, **more):
            r = real(method, url, params, json, **more)
            data = r.json()["data"]
            change(data, bool(params))
            r._content = text_of(data).encode()
            self.last = r.content.decode()
            return r
        self.request.side_effect = answer
        with self.assertRaisesRegex(client.RequestFailed, reason) as e:
            tasks.get_doc(NATIONAL)
        self.assertEqual(storage.list_versions(NATIONAL), [])
        storage.save_rejected(NATIONAL, e.exception)
        kept = [storage.read_file(p) for p in (storage.DATA / "rejected").rglob("*.json.gz")]
        kept = [k for k in kept if k["last_record"]["response"] == self.last]
        self.assertEqual(len(kept), 1)
        self.assertRegex(kept[0]["reason"], reason)

    def test_list_of_indicators_was_cut_off(self):
        self.refuse(lambda data, is_list: is_list and data.update(total=999), "The website has 999 indicators, but 2 are in the list")

    def test_right_total(self):
        real = self.answer

        def answer(method, url, params=None, json=None, **more):
            r = real(method, url, params, json, **more)
            if params:
                r._content = text_of({"list": INDICATORS, "total": 2}).encode()
            return r
        self.request.side_effect = answer
        self.collect()
        self.assertEqual(len(original.build_table(storage.load(NATIONAL))["indicators"]), 2)

    def test_saved_version_with_another_total(self):
        # 已经存好的版本也要核对 / a version that is already saved is checked too
        folder = self.collect()
        path = storage.batch_file(folder, 0)
        record = storage.read_file(path)
        path.unlink()
        storage.write_file(path, {**record, "response": text_of({"list": INDICATORS, "total": 999})})
        last = storage.read_file(folder / storage.LAST_FILE)
        last["files"][0]["sha256"] = storage.file_digest(path)
        (folder / storage.LAST_FILE).unlink()
        storage.write_file(folder / storage.LAST_FILE, last)
        report = completeness.check_version(NATIONAL, folder)
        self.assertEqual(report["status"], completeness.INCOMPLETE)
        self.assertIn("999 indicators", " ".join(report["reasons"]))

    def test_same_cell_twice(self):
        # 包括其中一次是空值，或两次都是空值 / also if one of them or both are empty
        for first, second in (("1", ""), ("", "1"), ("", ""), ("1", "1"), ("1", "--")):
            with self.subTest((first, second)):
                def change(data, is_list):
                    if not is_list:
                        data[0]["values"][0]["value"] = first
                        data[0]["values"].append({**data[0]["values"][0], "value": second})
                self.refuse(change, "Duplicate value")
        self.refuse(lambda data, is_list: is_list or data.append(dict(data[0])), "Duplicate value")     # 同一期返回两次 / a period twice

    def test_empty_values_without_an_area_are_fine(self):
        # 网站真的会给很多没写地区的空值，它们不算重复 / the real website sends many empty values without an area
        self.texts = {"202601MM": "1"}
        real = self.answer

        def answer(method, url, params=None, json=None, **more):
            r = real(method, url, params, json, **more)
            if not params:
                data = r.json()["data"]
                for v in data[1]["values"]:
                    v["areaCode"] = None
                r._content = text_of(data).encode()
            return r
        self.request.side_effect = answer
        self.collect(PROVINCE)
        self.assertEqual(len(original.build_table(storage.load(PROVINCE))["no_area"]), 2 * 31)


class TestNewYear(FakeTables):
    def fetch(self, sent, received):
        """
        sent, received: the time of the computer when a request is sent and when the answer comes
        发出请求时和收到回答时，电脑上的时间。
        """
        def clock(moment):
            return type("Clock", (datetime,), {"now": classmethod(lambda cls, tz=None: cls(*moment))})
        folder = storage.new_version(NATIONAL)
        with patch.object(fetcher, "datetime", clock(sent)), patch.object(client, "datetime", clock(received)):
            _, results = fetcher.fetch_table(NATIONAL, lambda number, record: storage.save_batch(folder, number, record))
        storage.finish_version(NATIONAL, folder, len(results) + 1)
        return completeness.check_version(NATIONAL, folder)

    def test_answer_comes_after_new_year(self):
        self.texts = {p: "1" for p in fetcher.all_periods("3", 2026)}
        report = self.fetch((2026, 12, 31, 23, 59, 59), (2027, 1, 1, 0, 0, 5))
        self.assertEqual((report["status"], report["reasons"]), (completeness.COMPLETE, []))

    def test_old_range_later_in_the_year(self):
        # 过了新年还用去年的范围，才是真的没问整张表 / later in the year the range of last year is really wrong
        with self.assertRaisesRegex(ValueError, "not asked for this whole table"):
            self.fetch((2026, 12, 31, 23, 59, 59), (2027, 1, 1, 1, 0, 1))


class TestFields(FakeTables):
    def test_nothing_is_guessed(self):
        self.collect()
        found = fields.count_fields(NATIONAL)
        self.assertEqual(found["indicator i_mark"], (2, 2))
        self.assertEqual(found["indicator i_annotation"], (0, 2))       # 网站给的是空的 / the website gave nothing
        self.assertEqual(found["indicator daterange_sdate"], (0, 2))    # 根本没有这一项 / it is not there at all
        self.assertEqual(found["cell value"], (4, 6))
        self.assertEqual(found["response url"], (2, 2))


class TestOriginal(FakeTables):
    def test_table_is_the_same_as_the_response(self):
        for table in (NATIONAL, PROVINCE):
            with self.subTest(table["path"]):
                forget(NATIONAL)
                view = original.build_table(storage.load_version(self.collect(table)))
                # 直接从收到的原文里取，和还原出来的逐格比较 / compare with the received texts
                cells = {}
                for *_, text in self.sent[1:]:
                    for p in json.loads(text)["data"]:
                        for v in p["values"]:
                            cells[v["_id"], v.get("da") or v["areaCode"], p["code"]] = v["value"]
                self.assertEqual(view["cells"], cells)
                self.assertEqual([i["name"] for i in view["indicators"]], ["指标a ", "指标b "])
                self.assertEqual(view["indicators"][0]["notes"], ["说明a\n第二行", None])
                self.assertEqual(view["indicators"][0]["parts"], ["指标", "上年=100", None, None, "本期"])
                self.assertEqual({i["unit"] for i in view["indicators"]}, {"万人"})
                self.assertEqual(len(view["areas"]), 1 if table is NATIONAL else 31)
                self.assertEqual(view["path"], table["path"])
        self.assertEqual(view["areas"][0], {"code": "110000000000", "name": "Name 11", "chinese": "北京市"})

    def test_zero_is_shown(self):
        # 0 是有内容的 / 0 is a value, not an empty cell
        self.texts = {"2025YY": 0, "2024YY": ""}
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.suppress(Exception):
            original.show(original.build_table(storage.load_version(self.collect())))
        self.assertIn("| 0 |", out.getvalue())

    def test_values_without_area(self):
        folder = self.collect()
        doc = storage.load_version(folder)
        for v in doc["results"][0][1]["values"]:
            del v["da"]
        view = original.build_table(doc)
        self.assertEqual(view["no_area"], [("a", "2024YY", ""), ("b", "2024YY", "")])
        self.assertNotIn("2024YY", {period for _, _, period in view["cells"]})

    @unittest.skipUnless(READY, "the sample files are not in data/")
    def test_real_samples(self):
        # 8 张真实样本：每个值都在还原的表里 / every value of the real samples is in the view
        total = 0
        patch.object(storage, "DATA", main.DB_FILE.parent).start()
        for t in TABLES:
            doc = storage.load(t)
            view = original.build_table(doc)
            count = sum(len(p["values"]) for batch in doc["results"] for p in batch)
            self.assertEqual(len(view["cells"]) + len(view["no_area"]), count)
            self.assertTrue(all(text == "" for *_, text in view["no_area"]))
            # 1948 年全是空值，只有重新抓过的年度表才有 / 1948 is empty, only yearly tables that were fetched again have it
            total += sum(len(p["values"]) for batch in doc["results"] for p in batch if p["code"] != "1948YY")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                original.show(view)
            self.assertIn(view["indicators"][-1]["name"], out.getvalue())
        self.assertEqual(total, 173112)


if __name__ == "__main__":
    unittest.main()
