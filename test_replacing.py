"""
Test accepting a new version that has less than the one in use. No request is sent.
测试用户手动接受内容变少的新版本，不联网。
Run: python -m unittest test_replacing
"""
import contextlib
import http.client
import io
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import acceptance
import completeness
import database
import index
import lock
import main
import original
import pages
import replacing
import server
import service
import storage
import tasks
import updates
from client import Blocked, StopCrawling
from config import DATABASES, DB_FILE
from fetcher import all_periods, has_number
from tasks import DONE, FAILED, FINISHED
from test_fetcher import forget, ok
from test_service import FakeService
from test_storage import INDICATORS, values

KEY = "3:t1"


def files_in(folder):
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}


class FakeRefused(FakeService):
    """
    t1 is saved completely, then the website sends less: 2000 is gone, and 1999 became "--"
    t1 先完整保存，然后网站给的内容变少：2000 年不见了，1999 年变成 --。
    """
    blank = {}      # 一开始就没有数值的格子 / cells that have no value from the beginning

    def setUp(self):
        super().setUp()
        self.full = {p: "1" for p in all_periods("3", completeness.datetime.now().year)} | self.blank
        self.texts, self.list = dict(self.full), {"list": INDICATORS, "total": 2}
        self.request.side_effect = lambda method, url, params=None, json=None, **_: \
            ok(self.list) if params else ok(values({"code": "3", "id": json["cid"]}, "ab", self.texts))
        self.table = service.find_table(KEY)
        self.old = self.fetch()
        self.less = {p: x for p, x in self.full.items() if p != "2000YY"} | {"1999YY": "--"}
        self.refuse()

    def fetch(self, refresh=True):
        """
        Fetch t1 in a task. Return the name of the version in use now.
        用任务抓一次 t1，返回现在正在用的版本。
        """
        task_id = tasks.create_task([self.table], refresh)
        tasks.run_task(task_id)
        self.last_task = tasks.get_task(task_id)
        return storage.load_good(self.table)[0]["version"]

    def refuse(self, texts=None):
        self.texts = dict(texts or self.less)
        self.assertEqual(self.fetch(), self.old)
        self.assertEqual(self.last_task["tables"][0]["status"], FAILED)
        self.shown = service.show_refused(self.table)
        return self.shown

    def accept(self, shown=None, **changes):
        shown = shown or self.shown
        return service.accept_refused(self.table, **{"old": shown["old"]["version"], "new": shown["new"]["version"], "stamp": shown["stamp"],
                                                     "confirm": True, **changes})

    def in_use(self):
        return storage.load_good(self.table)[0]["version"]


class TestAccepting(FakeRefused):
    def test_the_list(self):
        s = self.shown
        self.assertEqual((s["old"]["version"], s["new"]["version"] > self.old), (self.old, True))
        self.assertEqual((s["counts"], s["gone_periods"], s["problem"]), ({"gone": 2, "emptied": 2, "unknown": 0}, ["2000年"], None))
        self.assertEqual(s["groups"], {"periods": [("2000年", 2), ("1999年", 2)], "indicators": [("指标a", 2), ("指标b", 2)], "areas": [("全国", 4)]})
        self.assertEqual((s["kind"], s["rows"][0]), ("gone", {"indicator": "指标a", "area": "全国", "period": "2000年", "before": "1", "now": None}))
        # 不见的格子和变空的格子分开列 / cells that are gone and values that became empty are two lists
        self.assertEqual(service.show_refused(self.table, "emptied")["rows"][1], {"indicator": "指标b", "area": "全国", "period": "1999年", "before": "1", "now": "--"})
        self.assertIsNone(service.show_refused(service.find_table("3:t2")))

    def test_many_cells_have_pages(self):
        s = self.refuse({"2025YY": "1"})
        cells = (len(self.full) - 1) * 2
        self.assertEqual((s["counts"]["gone"], s["total_pages"], len(s["rows"])), (cells, -(-cells // 50), 50))
        seen = [tuple(r.items()) for n in range(1, s["total_pages"] + 1) for r in service.show_refused(self.table, "gone", n)["rows"]]
        self.assertEqual((len(seen), len(set(seen))), (cells, cells))
        self.assertEqual(sum(n for _, n in s["groups"]["periods"]), cells)
        for kind, page in (("x", 1), ("gone", 0), ("gone", "1")):
            self.wrong("WRONG_TYPE", service.show_refused, self.table, kind, page)

    def test_accept(self):
        old_files, asked = files_in(storage.table_folder(self.table) / self.old), self.request.call_count
        done = self.accept()
        self.assertEqual((done["gone"], done["emptied"], done["periods"], done["old_version"]), (2, 2, 1, self.old))
        self.assertEqual(self.in_use(), self.shown["new"]["version"])
        self.assertEqual(self.request.call_count, asked)
        # 旧版本一个字节都没动；记录了时间、两个版本和全部清单 / the old version is untouched, and everything is written down
        self.assertEqual(files_in(storage.table_folder(self.table) / self.old), old_files)
        record = replacing.read_accepted(self.table, self.in_use())
        self.assertEqual((record["old_version"], record["new_version"], record["accepted_at"][:4]), (self.old, self.in_use(), self.old[:4]))
        self.assertEqual(record["gone"], [["a", "000000000000", "2000YY", "1", None], ["b", "000000000000", "2000YY", "1", None]])
        self.assertEqual([x[2:] for x in record["emptied"]], [["1999YY", "1", "--"]] * 2)
        # 接受不等于完整 / accepted does not mean complete
        newest = service.list_versions(KEY)[0]
        self.assertEqual((newest["status"], newest["accepted"]["gone"], service.list_versions(KEY)[1]["accepted"]), ("unknown", 2, None))
        self.assertIn("2 cells are missing, the cause is not known", newest["reasons"])
        self.assertIsNone(service.show_refused(self.table))
        self.wrong("CHANGED", self.accept)      # 同一份清单不能再用一次 / the same list cannot be used twice

    def test_update_after_accepting(self):
        self.accept()
        accepted = self.in_use()
        # 和接受的版本一样多：能正常更新 / later versions are compared with the accepted one
        self.texts = {**self.less, "2025YY": "7"}
        after = self.fetch()
        self.assertGreater(after, accepted)
        self.assertEqual(self.last_task["tables"][0]["status"], DONE)
        # 又少了别的：照样拦住，不沿用上次的接受 / less again: refused again, the old answer does not count for it
        self.old = after
        s = self.refuse({p: x for p, x in self.texts.items() if p != "1990YY"})
        self.assertEqual((s["old"]["version"], s["gone_periods"]), (after, ["1990年"]))
        # 网站恢复：直接换上 / the website is fine again
        self.texts = dict(self.full)
        self.assertGreater(self.fetch(), after)

    def test_not_confirmed(self):
        # 没有明确确认，什么都不变 / nothing changes without a clear yes
        for confirm in (False, None, "true", 1):
            self.assertEqual(self.wrong("CONFIRM_ACCEPT", self.accept, confirm=confirm), "confirm")
        for changes in ({"stamp": "x"}, {"old": "x"}, {"new": "x"}, {"stamp": None}):
            self.wrong("CHANGED", self.accept, **changes)
        self.assertEqual(self.in_use(), self.old)
        self.assertFalse((storage.DATA / "accepted").exists())

    def test_a_version_has_changed(self):
        # 看过清单以后，两个版本有一个变了：要重新看 / one of the two versions changed after the list was seen
        shown = self.shown
        folder = storage.table_folder(self.table)
        self.refuse({**self.less, "1990YY": "--"})      # 又抓了一次，被拒的是另一个版本 / fetched again, another version is refused now
        self.wrong("CHANGED", self.accept, shown)
        shown = self.shown
        self.texts = dict(self.full)
        self.old = self.fetch()     # 正在用的变了 / another version is in use
        self.wrong("CHANGED", self.accept, shown)
        self.refuse()
        shown = self.shown
        # 被拒的版本文件变了：内容一样、字节不同也不行 / the same content with other bytes is not the same version
        path = folder / shown["new"]["version"] / "001.json.gz"
        storage.write_file(path, {**storage.read_file(path), "extra": 1})
        self.wrong("CHANGED", self.accept, shown)
        # 正在用的版本坏了：列不出少了什么，不能接受 / the version in use is broken: without a list nothing can be accepted
        self.refuse()
        shown = self.shown
        (folder / self.old / "001.json.gz").write_bytes(b"broken")
        self.wrong("NOT_ACCEPTABLE", self.accept, shown)
        self.assertFalse((storage.DATA / "accepted").exists())

    def test_versions_that_cannot_be_accepted(self):
        folder = storage.table_folder(self.table)
        # 清单可能没抓全 / the list of indicators may be cut off
        self.list = {"list": INDICATORS}
        self.assertEqual(self.refuse()["problem"], "the website did not say how many indicators there are")
        self.wrong("NOT_ACCEPTABLE", self.accept)
        self.list = {"list": INDICATORS, "total": 2}
        # 多余的文件 / an extra file
        new = folder / self.refuse()["new"]["version"]
        storage.write_file(new / "009.json.gz", {})
        shown = service.show_refused(self.table)
        self.assertEqual(shown["problem"], "files that are not needed: 009.json.gz")
        self.wrong("NOT_ACCEPTABLE", self.accept, shown)
        # 损坏、缺文件、重复格子的，根本不会出现在这里 / damaged, not finished, or with a cell twice: it is not even offered
        for change in ("damaged", "missing", "twice", "cut off"):
            with self.subTest(change):
                new = folder / self.refuse()["new"]["version"]
                path = new / ("000.json.gz" if change == "cut off" else "001.json.gz")
                if change == "damaged":
                    path.write_bytes(b"x")
                elif change == "missing":
                    path.unlink()
                else:
                    record = storage.read_file(path)
                    data = json.loads(record["response"])
                    if change == "twice":
                        data["data"][0]["values"].append(data["data"][0]["values"][0])
                    else:
                        data["data"]["total"] = 3
                    storage.write_file(path, {**record, "response": json.dumps(data)})
                found = service.show_refused(self.table)
                self.assertNotEqual(found and found["new"]["version"], new.name)
                self.wrong("CHANGED", self.accept)
        self.assertEqual(self.in_use(), self.old)

    def test_no_number_is_left(self):
        # 一个数值都没有的表格式不合格，不能接受 / a table without any number has a wrong format
        s = self.refuse({p: "" for p in self.full})
        self.assertIn("No usable numbers", s["problem"])
        self.wrong("NOT_ACCEPTABLE", self.accept)
        self.assertEqual(self.in_use(), self.old)

    def test_nothing_else_accepts(self):
        # 补缺、强刷、定时计划、重试和命令行都不会代替用户接受 / no other way of fetching accepts for the user
        self.fetch(refresh=False)
        self.assertRaises(SystemExit, self.run_main, "--accept", KEY)
        self.run_main("--table", KEY, "--refresh")
        plan = updates.save_plan("p", {"tables": [KEY]})
        with patch.object(updates, "schedule_store") as store:
            for mode in ("fill", "refresh"):
                store().get_due_schedules.return_value = [{"schedule_id": mode, "plan_id": plan["plan_id"], "mode": mode, "name": mode, "next_run_at": plan["name"]}]
                updates.run_due()
                task_id = tasks.next_in_queue()
                tasks.run_task(task_id, queued=True)
        if tasks.get_task(task_id)["failed"]:
            tasks.retry_failed(task_id)
            tasks.run_task(task_id)
        self.assertEqual(self.in_use(), self.old)
        self.assertFalse((storage.DATA / "accepted").exists())

    def run_main(self, *args):
        with patch("sys.argv", ["main.py", *args]), patch("sys.stderr"):
            return main.main()

    def test_not_while_collecting(self):
        with lock.only_one():
            self.wrong("BUSY", self.accept)
        self.accept()

    def test_program_dies_while_accepting(self):
        # 写了记录、还没换上时退出：没有生效，再接受一次就行 / the record is there, but the version is not used yet: accept it again
        with patch.object(storage, "finish_version", side_effect=OSError("disk full")):
            self.assertRaises(OSError, self.accept)
        self.assertEqual((self.in_use(), list((storage.DATA / "accepted").rglob("*.gz"))), (self.old, []))
        with patch.object(storage, "finish_version", side_effect=KeyboardInterrupt), patch("pathlib.Path.unlink"), contextlib.suppress(KeyboardInterrupt):
            self.accept()
        self.assertEqual((self.in_use(), len(list((storage.DATA / "accepted").rglob("*.gz")))), (self.old, 1))
        self.assertIsNone(service.list_versions(KEY)[0]["accepted"])
        self.accept()
        self.assertEqual(self.in_use(), self.shown["new"]["version"])

    def test_no_request_while_stopped(self):
        # 全部停下时也能接受，它不联网 / accepting sends nothing, so it also works while everything is stopped
        lock.stop(lock.Blocked("x", "RESTRICTED", 403))
        self.accept()
        self.assertEqual(lock.read_block()["kind"], "RESTRICTED")


class TestInUse(FakeRefused):
    """
    Which version is in use, and may a new one replace it? Every kind of damage, together with every way of fetching.
    哪个版本正在用，能不能换？每一种损坏都和每一种抓取方式组合起来试。
    """
    def setUp(self):
        super().setUp()
        self.folder = storage.table_folder(self.table) / self.old
        self.refused = storage.table_folder(self.table) / self.shown["new"]["version"]
        self.count = self.request.call_count

    def damages(self):
        """每一种损坏，以及原因里要写明的文件 / every kind of damage, and the file that the reason must name"""
        def write(name, content=b"broken"):
            return lambda: (self.folder / name).write_bytes(content)

        def broken_twice():
            write("version.json.gz")()
            write("001.json.gz")()

        def twice():        # 响应和 version.json.gz 都坏了 / both are damaged
            write("001.json.gz")()
            (self.folder / storage.LAST_FILE).unlink()

        def nothing_known():
            (self.folder / storage.LAST_FILE).unlink()
            (self.folder / storage.DECISION_FILE).unlink()
            storage.history_file(self.table).unlink()
        return {
            "values are broken": (write("001.json.gz"), "001.json.gz was changed"),
            "values are gone": (lambda: (self.folder / "001.json.gz").unlink(), "001.json.gz is missing"),
            "indicators are broken": (write("000.json.gz"), "000.json.gz was changed"),
            "two files": (twice, "version.json.gz is missing|001.json.gz was changed"),
            "two broken files": (broken_twice, "version.json.gz is damaged|001.json.gz was changed"),
            "the folder is gone": (lambda: shutil.rmtree(self.folder), "is gone, its files are not there any more"),
            "the list of versions is broken": (lambda: storage.history_file(self.table).write_bytes(b"x"), "history/.* is damaged"),
            "an older program, version.json.gz is gone": (nothing_known, "version.json.gz is missing"),
        }

    def every_way(self):
        """
        Fill, refresh, a plan of both kinds, a retry and the command line. Return the results of the table.
        补缺、强刷、两种定时计划、重试、命令行，返回每次的结果。
        """
        rows = []
        for refresh in (False, True):
            self.fetch_anyway(refresh)
            rows += self.last_task["tables"]
        tasks.retry_failed(self.last_task["id"])
        self.quiet(tasks.run_task, self.last_task["id"])
        rows += tasks.get_task(self.last_task["id"])["tables"]
        plan = updates.save_plan(f"p{tasks.list_tasks()[0]['id']}", {"tables": [KEY]})
        for mode in ("fill", "refresh"):
            with patch.object(updates, "schedule_store") as store:
                store().get_due_schedules.return_value = [{"schedule_id": mode, "plan_id": plan["plan_id"], "mode": mode, "name": mode, "next_run_at": plan["name"]}]
                updates.run_due()
            task_id = tasks.next_in_queue()
            self.quiet(tasks.run_task, task_id, queued=True)
            rows += tasks.get_task(task_id)["tables"]
        for more in ((), ("--refresh",)):
            with patch("sys.argv", ["main.py", "--table", KEY, *more]):
                self.assertEqual(self.quiet(main.main), 1)
        return rows

    def quiet(self, run, *args, **more):
        with contextlib.redirect_stdout(io.StringIO()):
            return run(*args, **more)

    def fetch_anyway(self, refresh):
        task_id = tasks.create_task([self.table], refresh)
        self.quiet(tasks.run_task, task_id)
        self.last_task = tasks.get_task(task_id)

    def test_every_damage_and_every_way(self):
        files, history = files_in(self.folder), storage.history_file(self.table)
        lists = history.read_bytes()
        others = {f: files_in(f) for f in storage.all_versions(self.table) if f != self.folder}
        for name, (damage, reason) in self.damages().items():
            for texts in (self.less, self.full):        # 网站仍然缺数据，或已经恢复 / the website still has less, or it is fine again
                with self.subTest(name, full=texts is self.full):
                    damage()
                    left = files_in(self.folder) if self.folder.exists() else None
                    self.texts, sent = dict(texts), self.request.call_count
                    lock.count_failure()
                    for row in self.every_way():
                        self.assertEqual((row["status"], row["version"]), (FAILED, None))
                        self.assertRegex(row["reason"], f"^NotReplaced: .*({reason})")
                        self.assertTrue(self.old in row["reason"] or "list of versions" in row["reason"])
                    self.assertEqual(self.request.call_count, sent)     # 没法比较，就不去请求 / nothing can be compared, so nothing is asked
                    self.assertEqual(lock.read_failures()["count"], 1)      # 不加也不清零 / not counted, not reset
                    lock.clear_failures()
                    self.assertFalse(storage.was_finished(self.refused))
                    self.assertEqual({f: files_in(f) for f in others}, others)
                    self.assertEqual(files_in(self.folder) if self.folder.exists() else None, left)
                    self.wrong("NOT_ACCEPTABLE", self.accept)       # 列不出清单，也不能手动接受 / without a list the user cannot accept it either
                    self.assertIsNone(service.show_refused(self.table))
                    preflight = service.preflight({"tables": [KEY]})
                    self.assertEqual((preflight["unknown"], preflight["network"]), (1, 0))
                    self.assertRegex(preflight["tables"][0]["damaged"], reason)
                    self.assertEqual(completeness.in_use(completeness.check_saved(self.table))["status"], completeness.INCOMPLETE)
                    # 恢复文件 / restore the files
                    self.folder.mkdir(exist_ok=True)
                    for path in self.folder.iterdir():
                        path.unlink()
                    for file, (content, time) in files.items():
                        (self.folder / file).write_bytes(content)
                        os.utime(self.folder / file, ns=(time, time))
                    history.write_bytes(lists)
                    self.assertEqual(self.in_use(), self.old)
        # 恢复以后、网站也正常：重新请求再换上 / after that everything is asked again and used
        sent = self.request.call_count
        self.assertGreater(self.fetch(), self.refused.name)
        self.assertEqual(self.request.call_count, sent + 2)

    def test_only_the_list_of_files_is_damaged(self):
        # 响应都在、和完成时的记录一致：补缺用本地响应恢复，不请求；强刷仍然比较 / the responses are proved to be the same: fill makes the version again, refresh still compares
        last, cells = self.folder / storage.LAST_FILE, storage.load(self.table)["results"]
        for damage in (lambda: last.write_bytes(b"broken"), lambda: last.unlink()):
            damage()
            before, sent = files_in(self.folder), self.request.call_count
            self.assertEqual(service.preflight({"tables": [KEY]})["network"], 0)
            self.fetch_anyway(True)
            self.assertRegex(self.last_task["tables"][0]["reason"], "^NotReplaced: The new version .* 2 old cells are missing")
            self.assertEqual(self.request.call_count, sent + 2)
            self.fetch_anyway(False)
            row = self.last_task["tables"][0]
            self.assertEqual((row["status"], self.request.call_count), (tasks.REUSED, sent + 2))
            new = self.in_use()
            self.assertGreater(new, self.old)
            self.assertEqual(storage.load(self.table)["results"], cells)
            self.assertEqual(files_in(self.folder), before)
            self.old, self.folder = new, storage.table_folder(self.table) / new
            last = self.folder / storage.LAST_FILE

    def test_files_that_do_not_matter(self):
        # 无关文件和文件夹：照常复用，照常比较 / files and folders that do not belong here change nothing
        for name in (".DS_Store", "009.json.gz", "notes.txt", "001.json.gz.20261228_000000_000000.bad"):
            (self.folder / name).write_bytes(b"x")
        shutil.copytree(self.folder, self.folder.with_name("zz my backup"))
        (self.folder.with_name("99991231_000000_000000")).mkdir()
        self.fetch(refresh=False)
        self.assertEqual((self.last_task["tables"][0]["status"], self.last_task["tables"][0]["complete"]), (tasks.REUSED, "complete"))
        self.refuse()

    def test_the_older_version_is_not_enough(self):
        # v2 比 v1 多一期，v2 坏了：不能拿 v3 和 v1 比 / v2 has one period more than v1 and is broken: v3 must not be compared with v1
        folder = storage.table_folder(self.table)
        less = {p: x for p, x in self.full.items() if p != "2000YY"}
        forget(self.table)
        self.texts = dict(less)
        first = self.fetch()
        self.texts = dict(self.full)
        second = self.fetch()
        for damage in (lambda p: p.write_bytes(b"x"), lambda p: p.unlink(), lambda p: shutil.rmtree(p.parent)):
            damage(folder / second / "001.json.gz")
            self.texts = dict(less)
            for refresh in (False, True):
                self.fetch_anyway(refresh)
                self.assertRegex(self.last_task["tables"][0]["reason"], f"The version {second} in use cannot be read")
            self.assertEqual(storage.list_versions(self.table)[-1].name, first)
            self.assertEqual(len(storage.all_versions(self.table)), 1 + (folder / second).exists())

    def test_refused_once_is_refused_forever(self):
        # 旧版本连同全部记录都没有了：被拒绝过的仍然不能自动用 / also when nothing else is left, a refused version is not used by itself
        refused = Path(self.enterContext(tempfile.TemporaryDirectory())) / "refused"
        shutil.copytree(self.refused, refused)
        forget(self.table)
        shutil.copytree(refused, self.refused)
        with self.assertRaisesRegex(replacing.NotReplaced, "refused before"):
            replacing.take_into_use(self.table, self.refused, 2)
        self.assertFalse(storage.was_finished(self.refused))
        self.texts = dict(self.full)
        sent = self.request.call_count
        self.assertGreater(self.fetch(refresh=False), self.refused.name)
        self.assertEqual(self.request.call_count, sent + 2)

    def test_cells_that_an_older_program_saved_twice(self):
        # 旧程序存过重复的空值：那是能读的，少了才拦，没少就照常换 / empty values that were saved twice can be read: only a real loss stops the new version
        for area in (True, False):
            with self.subTest(area):
                self.texts = dict(self.full)
                folder = storage.table_folder(self.table) / self.fetch()
                record = storage.read_file(folder / "001.json.gz")
                body = json.loads(record["response"])
                cells = body["data"][0]["values"]
                cells.append({k: v for k, v in {**cells[0], "value": ""}.items() if area or k not in ("da", "da_name")})
                storage.write_file(folder / "001.json.gz", {**record, "response": json.dumps(body)})
                last = storage.read_file(folder / storage.LAST_FILE)
                last["files"][1]["sha256"] = storage.file_digest(folder / "001.json.gz")
                storage.write_file(folder / storage.LAST_FILE, last)
                self.old = folder.name
                self.assertIsNotNone(storage.load_checked(self.table)[1])
                self.assertIsNone(replacing.load_in_use(self.table)[1])
                self.texts = dict(self.less)
                self.fetch_anyway(False)
                self.assertRegex(self.last_task["tables"][0]["reason"], "2 old cells are missing, .* 2 values are empty or text now")
                self.texts = dict(self.full)
                self.assertGreater(self.fetch(refresh=False), folder.name)

    def test_first_fetch_and_going_on(self):
        # 第一次抓、抓到一半接着抓：不受影响 / the first fetch, and going on after a stop, are as before
        table = service.find_table("3:t2")
        real = self.request.side_effect
        self.texts = dict(self.full)
        self.request.side_effect = lambda *a, **k: real(*a, **k) if k.get("params") else (_ for _ in ()).throw(StopCrawling("test"))
        self.assertRaises(StopCrawling, self.quiet, tasks.get_doc, table)
        half = storage.all_versions(table)[0]
        self.assertEqual((storage.was_finished(half), replacing.load_in_use(table)), (False, (None, None)))
        self.request.side_effect = real
        sent = self.request.call_count
        # 请求发出去以后中断，要等用户说继续 / interrupted after a request was sent: the user has to say go on
        self.assertRaises(Blocked, self.quiet, tasks.get_doc, table)
        lock.clear_block(lock.read_block())
        self.assertEqual(self.quiet(tasks.get_doc, table)["version"], half.name)
        self.assertEqual(self.request.call_count, sent + 1)
        self.assertEqual([x["decision"] for x in storage.read_decisions(half)], [storage.STARTED, storage.USED])

    def test_folder_that_an_older_program_left(self):
        # 旧程序没有写 decision.json.gz：没换上的和没抓完的文件夹都按读不出处理，用户移走以后恢复正常
        # an older program wrote no decision.json.gz: a refused or unfinished folder cannot be read, until the user moves it away
        for cut in (False, True):
            with self.subTest(cut=cut):
                left = storage.all_versions(self.table)[0]
                self.assertGreater(left.name, self.old)
                (left / storage.DECISION_FILE).unlink()
                if cut:
                    (left / "001.json.gz").unlink()
                before, sent = files_in(left), self.request.call_count
                # 先看过网页，这个文件夹就列进了索引，但那不能证明它抓完过 / looking at the page puts it into the index, but that proves nothing
                self.quiet(lambda: (pages.version_records([self.table]), service.preflight({"tables": [KEY]}), index.rebuild(), pages.version_records([self.table])))
                for refresh in (False, True):
                    self.fetch(refresh)
                    self.assertRegex(self.last_task["tables"][0]["reason"], f"Nobody knows whether the version {left.name} was ever finished: version.json.gz is missing")
                    self.assertNotIn(left.name, storage.list_history(self.table))
                    self.assertNotIn("in use cannot be read", self.last_task["tables"][0]["reason"])
                self.assertEqual((self.request.call_count, files_in(left)), (sent, before))
                away = Path(self.enterContext(tempfile.TemporaryDirectory())) / left.name
                shutil.move(left, away)
                self.assertEqual((self.fetch(refresh=False), self.request.call_count, files_in(away)), (self.old, sent, before))
                self.refuse()       # 以后的抓取和比较照常 / later versions are fetched and compared as usual


    def test_several_folders_that_an_older_program_left(self):
        # 有好几个时一次全部列出 / all of them are named at once
        left = [storage.all_versions(self.table)[0]]
        for day in ("20990101", "20990102"):
            left.append(left[0].with_name(f"{day}_000000_000000"))
            shutil.copytree(left[0], left[-1])
        for folder in left:
            (folder / storage.DECISION_FILE).unlink()
        self.fetch(False)
        reason = self.last_task["tables"][0]["reason"]
        for folder in left:
            self.assertIn(f"archive/年度数据/t1/{folder.name}", reason)
        self.assertNotIn(self.old, reason)
        for folder in left:
            shutil.rmtree(folder)
        self.assertEqual(self.fetch(False), self.old)


class TestOldFile(FakeRefused):
    def test_old_file_in_use(self):
        # 正在用的是 data/raw 里的旧文件 / the old file in data/raw is in use
        doc = storage.load_good(service.find_table("3:t1"))[0]
        table = service.find_table("3:t2")
        self.texts = dict(self.less)
        storage.write_file(storage.table_file(table), {"database": DATABASES["3"][0], "table": table, "fetched_at": doc["fetched_at"], "indicators": INDICATORS,
                                                      "results": [values(table, "ab", self.full)]})
        before = storage.table_file(table).read_bytes()
        tasks.run_task(tasks.create_task([table], True))
        s = service.show_refused(table)
        self.assertEqual((s["old"]["version"], s["counts"]["gone"]), ("old", 2))
        service.accept_refused(table, "old", s["new"]["version"], s["stamp"], True)
        self.assertEqual(storage.load_good(table)[0]["version"], s["new"]["version"])
        self.assertEqual(storage.table_file(table).read_bytes(), before)


class FakeTraces(FakeService):
    """
    The folder of the version in use is gone before this program has ever written down which versions there are. The index,
    the tasks or the database still know it. v1 has the value 5 and no newest year, v2 has the value 7 and one year more.
    这个程序还没有记下有哪些版本，正在用的版本文件夹就不见了，但索引、任务或数据库里还有它的线索。
    v1 的值是 5，没有最新一年；v2 的值是 7，多一年。
    """
    def setUp(self):
        super().setUp()
        years = all_periods("3", completeness.datetime.now().year)
        self.newest = max(years)
        self.v1, self.v2 = {p: "5" for p in years if p != self.newest}, {p: "7" for p in years}
        self.request.side_effect = lambda method, url, params=None, json=None, **_: \
            ok({"list": INDICATORS, "total": 2}) if params else ok(values({"code": "3", "id": json["cid"]}, "ab", self.texts))
        self.table = service.find_table(KEY)

    def quiet(self, run, *args, **more):
        with contextlib.redirect_stdout(io.StringIO()) as self.shown:
            return run(*args, **more)

    def fetch(self, texts, refresh=False):
        self.texts = texts
        task_id = tasks.create_task([self.table], refresh)
        self.quiet(tasks.run_task, task_id)
        return tasks.get_task(task_id)["tables"][0]

    def prepare(self, old_file, keep):
        """
        Save v1 (as the old file or as a version) and v2 like an older program, then lose the folder of v2. keep: which traces are left.
        像旧程序那样存好 v1（旧文件或版本）和 v2，再丢掉 v2 的文件夹。keep 是还留着哪些线索。返回 v2 的名字。
        """
        forget(self.table)
        db_file = storage.DATA / DB_FILE.name
        db_file.unlink(missing_ok=True)
        self.fetch(self.v1)
        if old_file:
            doc = storage.load_checked(self.table)[0]
            forget(self.table)
            storage.write_file(storage.table_file(self.table), {k: doc[k] for k in ("database", "table", "fetched_at", "indicators", "results")})
        self.fetch(self.v2, refresh=True)
        name = storage.list_versions(self.table)[0].name
        with contextlib.closing(sqlite3.connect(db_file)) as conn:
            database.create_tables(conn)
            self.assertTrue(self.quiet(database.import_table, conn, storage.load_checked(self.table)[0]))
        for folder in storage.all_versions(self.table):
            (folder / storage.DECISION_FILE).unlink()
        shutil.rmtree(storage.DATA / "history")
        shutil.rmtree(storage.table_folder(self.table) / name)
        if "database" not in keep:
            db_file.unlink()
        if "index" not in keep:
            index.index_file().unlink()
        if "tasks" not in keep:
            tasks.change("task_tables", {"version": None}, "table_id = ?", self.table["id"])
        return name


class TestTraces(FakeTraces):
    def looks(self):
        """
        What the user can do before the first task: open the page, look at a preview, make the index again, read on the command line
        第一次任务之前用户可能做的事：打开网页、看预检、重建索引、在命令行查看。
        """
        return {
            "nothing": lambda: None,
            "page": lambda: (pages.version_records([self.table]), service.list_versions(KEY), service.read_table(KEY)),
            "preview": lambda: service.preflight({"tables": [KEY]}),
            "index": index.rebuild,
            "original": lambda: original.main([KEY]),
        }

    def stays(self, name):
        """
        Fill, refresh and import must stop, without a request, and name the version. Nobody reads the content of v1 as the one in use.
        补缺、强刷和入库都要停下，不请求，写明版本。谁都不能把 v1 的内容当成正在用的。
        """
        sent = self.request.call_count
        for refresh in (False, True):
            row = self.fetch(self.v1, refresh)
            self.assertEqual((row["status"], row["version"]), (FAILED, None))
            self.assertRegex(row["reason"], f"version {name} in use cannot be read.* is gone")
        self.assertEqual(self.request.call_count, sent)
        doc, problem = storage.load_checked(self.table)
        self.assertIsNone(doc)
        self.assertIn("is gone", problem)
        preview = service.preflight({"tables": [KEY]})
        self.assertEqual((preview["network"], preview["reusable"]), (0, 0))
        self.assertIn(name, preview["tables"][0]["damaged"])
        self.assertEqual(pages.version_records([self.table])[0]["completeness"], "failed")

    def test_every_trace_and_every_order(self):
        for old_file in (True, False):
            for keep in (("tasks",), ("index",), ("tasks", "index")):
                for look, run in self.looks().items():
                    with self.subTest(old_file=old_file, keep=keep, look=look):
                        name = self.prepare(old_file, keep)
                        self.quiet(run)
                        self.stays(name)
                        self.assertIn(name, storage.read_history(self.table))

    def test_damaged_history_preserves_index(self):
        # 版本只在索引里，记录损坏时不得抹掉线索 / Only the index knows this version. Preserve it until history is repaired.
        name = self.prepare(True, ("index",))
        history = storage.history_file(self.table)
        history.parent.mkdir(parents=True, exist_ok=True)
        history.write_bytes(b"broken")
        before = index.index_file().read_bytes()
        with self.assertRaisesRegex(storage.HistoryNotSaved, "history is damaged"):
            index.rebuild()
        self.assertEqual(index.index_file().read_bytes(), before)
        history.unlink()
        self.quiet(index.rebuild)
        self.stays(name)

    def test_damaged_history_does_not_stop_the_other_tables(self):
        # 一张表的记录坏了，但版本文件夹都在：索引照常重建，别的表不受影响 / one list is damaged, all folders are here: the index is made again
        self.fetch({"2025YY": "1"})
        history = storage.history_file(self.table)
        history.write_bytes(b"broken")
        with contextlib.closing(sqlite3.connect(index.index_file())) as conn:
            conn.execute("PRAGMA user_version = 2")
            conn.commit()
        self.assertTrue(index.is_old(index.index_file()))
        self.assertEqual(self.quiet(index.rebuild), 1)
        self.assertTrue(self.quiet(pages.version_records, [self.table, {**self.table, "id": "t2"}]))
        self.assertEqual(history.read_bytes(), b"broken")
        # 这张表自己仍然拦着 / this table itself is still stopped
        self.assertIn("history", replacing.load_in_use(self.table)[1])
        # 版本少了 version.json.gz，索引里的线索就是证据，不能丢 / without version.json.gz the index is the proof, it must stay
        (storage.list_versions(self.table)[0] / storage.LAST_FILE).unlink()
        tasks.change("task_tables", {"version": None}, "table_id = ?", self.table["id"])
        self.assertRaises(storage.HistoryNotSaved, index.rebuild)

    def test_only_the_tasks_know_and_the_history_is_damaged(self):
        # 索引没了，版本不见了，版本记录也坏了，只有任务记得它：别的表照常能看、能预检，这张表自己仍然拦着
        # no index, the version is gone, the list of versions is damaged, only the tasks know it: the other tables work, this one is still stopped
        for keep in (("tasks",), ("tasks", "index")):
            with self.subTest(keep=keep):
                name = self.prepare(True, keep)
                other = service.find_table("3:t3")
                self.quiet(tasks.run_task, tasks.create_task([other]))
                if "index" not in keep:
                    index.index_file().unlink()
                history = storage.history_file(self.table)
                history.parent.mkdir(parents=True, exist_ok=True)
                history.write_bytes(b"broken")
                if "index" in keep:     # 旧规则的索引，一打开就要重建 / an index with older rules is made again as soon as it is opened
                    with contextlib.closing(sqlite3.connect(index.index_file())) as conn:
                        conn.execute("PRAGMA user_version = 2")
                sent = self.request.call_count
                preview = self.quiet(service.preflight, {"tables": [KEY, "3:t3"]})
                self.assertEqual([(t["key"], t["kind"], bool(t["damaged"])) for t in preview["tables"]], [(KEY, service.NOT_SURE, True), ("3:t3", "reusable" if preview["reusable"] else service.NOT_SURE, False)])
                self.assertTrue(service.read_table("3:t3")["cells"])
                self.assertTrue(service.list_versions("3:t3"))
                row = self.fetch(self.v1, True)
                self.assertEqual((row["status"], self.request.call_count), (FAILED, sent))
                self.assertEqual(history.read_bytes(), b"broken")
                # 记录修好以后，任务里的线索还在，仍然说得出是哪个版本 / after the list is repaired the tasks still name the version
                history.unlink()
                self.stays(name)
                forget(other)

    def test_index_of_older_rules(self):
        # 旧规则的索引一打开就要重建：先把线索记下来 / an index with older rules is made again as soon as it is opened: the traces are written down first
        for rules in (2, 3, 4):
            for look, run in self.looks().items():
                with self.subTest(rules=rules, look=look):
                    name = self.prepare(True, ("index",))
                    with contextlib.closing(sqlite3.connect(index.index_file())) as conn:
                        conn.execute(f"PRAGMA user_version = {rules}")
                    self.assertTrue(index.is_old(index.index_file()))       # 规则改了，编号也要跟着改 / new rules need a new number
                    self.quiet(run)
                    self.stays(name)

    def test_only_the_database_knows(self):
        # 数据库里没有版本名，只有抓取时间 / the database has no name of the version, only the time
        for old_file in (True, False):
            with self.subTest(old_file=old_file):
                self.prepare(old_file, ("database",))
                time = storage.find_traces()[1]["3", "t1"]
                name = storage.known_names(self.table)[0]
                self.assertEqual(name, "".join(x for x in time.replace("T", "_").replace(".", "_") if x not in "-:"))
                self.stays(name)
                self.assertRegex(storage.load_checked(self.table)[1], "the database has a version that was fetched at this time")
        # 内容还在时不能误报 / no false alarm while the content is here
        forget(self.table)
        (storage.DATA / DB_FILE.name).unlink()
        self.fetch(self.v1)
        with contextlib.closing(sqlite3.connect(storage.DATA / DB_FILE.name)) as conn:
            database.create_tables(conn)
            self.quiet(database.import_table, conn, storage.load_checked(self.table)[0])
        first = storage.list_versions(self.table)[0]
        self.assertEqual(storage.known_names(self.table), [first.name])
        self.fetch(self.v2, refresh=True)
        self.assertEqual(len(storage.known_names(self.table)), 2)

    def test_no_trace_at_all(self):
        # 已知限制：哪里都没有记录，就不可能知道 / a known limit: without any record nobody can know it
        self.prepare(True, ())
        self.assertEqual(self.fetch(self.v1)["status"], tasks.REUSED)
        doc = storage.load_checked(self.table)[0]
        cells = {(p["code"], v["value"]) for batch in doc["results"] for p in batch for v in p["values"]}
        self.assertEqual(({x for _, x in cells}, self.newest in {p for p, _ in cells}), ({"5"}, False))

    def test_damaged_index(self):
        # 索引坏了：用任务里的记录 / the index is damaged: the tasks still know it
        name = self.prepare(True, ("index", "tasks"))
        index.index_file().write_bytes(b"not a database" * 500)
        self.quiet(index.rebuild)
        self.assertIn("index.db is damaged", self.shown.getvalue())
        self.stays(name)

    def test_broken_bytes_in_the_index(self):
        # 索引里只有几个字节坏了：其他线索照样能用，乱掉的编号不能变成文件名 / only some bytes are broken: the other traces still count, and a broken id never becomes a file
        name = self.prepare(True, ("index",))
        with contextlib.closing(sqlite3.connect(index.index_file())) as conn, conn:
            conn.execute("UPDATE versions SET reasons = CAST(x'f6f6' AS TEXT)")
            for number, bad in enumerate((b"t\xf6", b"../../t9", b"")):
                conn.execute(f"INSERT INTO versions (source, table_id, version) VALUES ('3', CAST(? AS TEXT), '20200101_000000_00000{number}')", (bad,))
        self.quiet(index.rebuild)
        self.stays(name)
        self.assertEqual([p.name for p in storage.DATA.rglob("*.json.gz") if "history" in p.parts], ["t1.json.gz"])

    def test_restored_folder(self):
        # 用备份恢复以后照常使用 / everything is fine again after the folder was restored
        self.fetch(self.v2)
        folder = storage.list_versions(self.table)[0]
        copy = Path(self.enterContext(tempfile.TemporaryDirectory())) / folder.name
        with contextlib.closing(sqlite3.connect(storage.DATA / DB_FILE.name)) as conn:
            database.create_tables(conn)
            self.quiet(database.import_table, conn, storage.load_checked(self.table)[0])
        shutil.move(folder, copy)
        shutil.rmtree(storage.DATA / "history")
        self.stays(folder.name)
        shutil.copytree(copy, folder)
        self.assertEqual((self.fetch(self.v2)["status"], storage.known_names(self.table)), (tasks.REUSED, [folder.name]))

    def test_newest_is_known_by_its_name(self):
        # 名字和时间两种线索都有时，报真正的版本名 / if both the name and the time are known, the real name is shown
        name = self.prepare(True, ("tasks", "database"))
        self.stays(name)
        self.assertEqual(storage.known_names(self.table), [name, "old"])

    def test_given_up(self):
        # 用户决定不要这个版本：放到 data/abandoned，文件夹早就不见了就建一个空的 / the user gives it up: moved to data/abandoned, or an empty folder there
        for keep in (("tasks", "index"), ("database",)):
            with self.subTest(keep):
                self.prepare(True, keep)
                name = storage.known_names(self.table)[0]
                self.stays(name)
                (storage.DATA / "abandoned" / "年度数据" / "t1" / name).mkdir(parents=True)
                sent = self.request.call_count
                self.assertEqual((self.fetch(self.v1)["status"], self.request.call_count), (tasks.REUSED, sent))
                self.quiet(index.rebuild)
                self.assertEqual(storage.known_names(self.table), ["old"])
                self.assertEqual(self.fetch(self.v2, refresh=True)["status"], DONE)

    def make_many(self):
        """
        t1, t2 and t3 are saved by an older program, t4 only has an old file
        t1、t2、t3 由旧程序存好，t4 只有旧文件。
        """
        found = [service.find_table(f"3:t{n}") for n in (1, 2, 3)]
        for self.table in found:
            self.fetch(self.v2)
        self.table = only_old = service.find_table("3:t4")
        self.fetch(self.v2)
        doc = storage.load_checked(only_old)[0]
        forget(only_old)
        storage.write_file(storage.table_file(only_old), {k: doc[k] for k in ("database", "table", "fetched_at", "indicators", "results")})
        for folder in (storage.DATA / "archive").glob("*/*/*"):
            (folder / storage.DECISION_FILE).unlink()
        shutil.rmtree(storage.DATA / "history")
        return found, only_old

    def saved_files(self):
        return {p: files_in(p) for p in (storage.DATA / "archive").glob("*/*/*")}

    def test_all_tables_are_written_down(self):
        found, only_old = self.make_many()
        before, write, count = self.saved_files(), storage.write_file, []

        def dies(path, doc):
            count.append(path)
            if len(count) == 3:
                raise KeyboardInterrupt
            write(path, doc)
        with patch.object(storage, "write_file", dies):     # 写了两张时退出 / the program ends after two tables
            self.assertRaises(KeyboardInterrupt, storage.remember_all)
        lists = lambda: {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (storage.DATA / "history").glob("*/*.json.gz")}
        half = lists()
        self.assertEqual(len(half), 2)
        storage.remember_all()
        whole = lists()
        self.assertEqual((len(whole), {k: whole[k] for k in half}), (4, half))      # 接着补，写好的不动 / it goes on, what was written stays
        storage.remember_all()
        self.assertEqual((lists(), self.saved_files()), (whole, before))        # 再来一次什么都不变 / nothing changes the second time
        for table in found:
            name = storage.list_versions(table)[0].name
            self.assertEqual(storage.read_history(table)[name], storage.read_file(storage.table_folder(table) / name / storage.LAST_FILE))
        # 只有旧文件的表照常 / a table with only an old file is as before
        self.assertEqual(storage.known_names(only_old), ["old"])
        self.table, sent = only_old, self.request.call_count
        self.assertEqual((self.fetch(self.v2)["status"], self.request.call_count), (tasks.REUSED, sent))
        self.assertEqual(self.fetch(self.v2, refresh=True)["status"], DONE)

    def test_starting_writes_them_down(self):
        # 命令行和网页服务一启动就补记全部的表，不只是任务里的那张 / the command line and the server do it at the start, for all tables
        found, _ = self.make_many()
        with patch("sys.argv", ["main.py", "--table", KEY]):
            self.assertEqual(self.quiet(main.main), 0)
        self.assertTrue(all(storage.history_file(t).exists() for t in found))
        shutil.rmtree(storage.DATA / "history")
        with patch("sys.argv", ["server.py", "--port", "0"]), patch.object(server.ThreadingHTTPServer, "serve_forever", side_effect=KeyboardInterrupt), \
                patch.object(updates.timer, "start"), patch.object(service.worker, "start"):
            self.assertEqual(self.quiet(server.main), 0)
        self.assertTrue(all(storage.history_file(t).exists() for t in found))

    def test_nothing_starts_if_it_cannot_be_written(self):
        name = self.prepare(True, ("index",))
        with contextlib.closing(sqlite3.connect(index.index_file())) as conn:
            conn.execute("PRAGMA user_version = 2")
        content, sent, task_id = index.index_file().read_bytes(), self.request.call_count, tasks.create_task([self.table], queued=True)
        history = storage.DATA / "history"
        history.write_bytes(b"in the way")      # 这里应该是文件夹，所以写不进去 / a folder should be here, so nothing can be written
        self.assertRaisesRegex(storage.HistoryNotSaved, "nothing is fetched", self.quiet, tasks.run_task, task_id)
        self.assertEqual(tasks.get_task(task_id)["status"], tasks.WAITING)
        for look in (lambda: service.preflight({"tables": [KEY]}), lambda: pages.version_records([self.table]), index.rebuild):
            self.assertRaises(storage.HistoryNotSaved, self.quiet, look)
        tasks.ask_to(task_id, tasks.STOPPED)
        many = len(tasks.list_tasks())
        for args in (["--table", KEY], ["5"]):
            with patch("sys.argv", ["main.py", *args]):
                self.assertEqual(self.quiet(main.main), 1)
            self.assertIn("nothing is fetched", self.shown.getvalue())
        self.assertEqual((len(tasks.list_tasks()), self.request.call_count, index.index_file().read_bytes()), (many, sent, content))
        self.assertEqual(list(storage.DATA.glob("index.db.*")), [])
        # 网页的任务留在队伍里，并写明原因 / a task of the web page keeps its place and says why
        waiting = tasks.create_task([self.table], queued=True)
        with contextlib.redirect_stdout(io.StringIO()):
            service.worker.start()
            for _ in range(500):
                if tasks.get_task(waiting)["reason"]:
                    break
                threading.Event().wait(0.01)
            service.worker.close()
        self.assertIn("nothing is fetched", tasks.get_task(waiting)["reason"])
        self.assertEqual(self.request.call_count, sent)
        tasks.ask_to(waiting, tasks.STOPPED)
        history.unlink()
        self.stays(name)        # 修好以后线索还在 / the trace is still there after that

    def test_finished_version_that_lost_its_list(self):
        # 旧程序抓完的版本丢了 version.json.gz：索引里的旧记录证明它抓完过，浏览以后也不能丢 / the index proves that it was finished, also after somebody has looked
        self.fetch(self.v2)
        folder = storage.list_versions(self.table)[0]
        shutil.rmtree(storage.DATA / "history")
        tasks.change("task_tables", {"version": None}, "table_id = ?", "t1")
        (folder / storage.DECISION_FILE).unlink()
        (folder / storage.LAST_FILE).unlink()
        self.assertEqual(pages.version_records([self.table])[0]["completeness"], "failed")
        self.quiet(index.rebuild)
        shutil.rmtree(folder)
        self.stays(folder.name)


class TestOriginal(FakeTraces):
    """
    python original.py: the version in use, another version, a damaged one
    python original.py：正在用的版本、指定的版本、坏掉的版本。
    """
    def test_versions(self):
        self.fetch(self.v1)
        first = storage.list_versions(self.table)[0].name
        doc = storage.load_checked(self.table)[0]
        storage.write_file(storage.table_file(self.table), {k: doc[k] for k in ("database", "table", "fetched_at", "indicators", "results")})
        self.fetch(self.v2, refresh=True)
        second = storage.list_versions(self.table)[0].name
        for args, version, value in (((), second, "7"), ((second,), second, "7"), ((first,), first, "5"), (("old",), "not known", "5")):
            with self.subTest(args):
                self.assertEqual(self.quiet(original.main, [KEY, *args]), 0)
                text = self.shown.getvalue()
                self.assertTrue(text.startswith(self.table["path"]))
                self.assertIn(f"- version {version}", text)
                self.assertRegex(text, rf"\| {value} \|")
        (storage.table_folder(self.table) / second / "001.json.gz").write_bytes(b"x")
        self.quiet(original.main, [KEY])
        self.assertRegex(self.shown.getvalue(), f"^NOT the version in use, {second} cannot be read: .*001.json.gz was changed")
        self.assertIn(f"- version {first}", self.shown.getvalue())
        for args, message in (([KEY, second], "001.json.gz was changed"), ([KEY, "20000101_000000_000000"], "is gone"), (["3:t3"], "not saved"),
                              (["9:t1"], "There is no database 9"), (["t1"], "Usage"), ([KEY, first, "x"], "Usage")):
            with self.subTest(args), self.assertRaisesRegex(SystemExit, message):
                self.quiet(original.main, args)


class TestReport(FakeRefused):
    def lines(self):
        task_id = tasks.create_task([self.table])
        tasks.run_task(task_id)
        report, files = acceptance.make_report(task_id, "8")
        self.text = "".join(Path(p).read_text(encoding="utf-8") for p in files.values())
        self.summary, self.gate = report["summary"], report["gate"]
        return report["table_results"][0]

    def test_accepted_losses_are_listed_apart(self):
        self.accept()
        row = self.lines()
        self.assertEqual((len(row["accepted_losses"]), row["unexplained_diff"], self.summary["accepted_loss_count"]), (4, [], 4))
        self.assertEqual(row["completeness"], "unknown")        # 完整性结论照旧，所以这一批仍不能通过 / the status is as before, so the batch still cannot pass
        self.assertNotIn("HAS_UNEXPLAINED_DIFF", self.gate["blocking_reasons"])
        self.assertFalse(self.gate["passed"])
        self.assertIn("用户接受的缺失", self.text)
        # 以后的版本也认这次接受 / later versions still know about it
        self.texts = {**self.less, "2025YY": "7"}
        self.fetch()
        self.assertEqual((len(self.lines()["accepted_losses"]), self.lines()["unexplained_diff"]), (4, []))
        # 数值回来过又不见了，是新的差异，以前的接受不算 / the value came back and is gone again: this is new
        self.texts = dict(self.full)
        self.fetch()
        self.texts = dict(self.less)
        with patch.object(replacing, "why_not", return_value=None):
            self.fetch()
        self.assertEqual((self.lines()["accepted_losses"], len(self.lines()["unexplained_diff"])), ([], 4))

    def test_stopped_while_accepting(self):
        # 写了接受记录，还没换上，程序就没了 / the record is written, and the program is killed before the version is used
        class Killed(BaseException):
            pass
        for name in ("finish_version", "write_decision"):
            with patch.object(storage, name, side_effect=Killed), patch.object(Path, "unlink"):
                self.assertRaises(Killed, self.accept)
            new = self.shown["new"]["version"]
            self.assertTrue(replacing.record_file(self.table, new).exists())
            self.assertFalse(storage.read_file(replacing.record_file(self.table, new))["finished"])
            self.assertEqual((self.in_use(), replacing.read_accepted(self.table, new)), (self.old, None))
            self.assertEqual((self.lines()["accepted_losses"], self.lines()["accepted_records"]), ([], []))
            self.shown = service.show_refused(self.table)       # 重新问用户 / the user is asked again
            self.assertEqual(self.shown["new"]["version"], new)
        self.accept()
        self.assertEqual((self.in_use(), len(self.lines()["accepted_losses"])), (new, 4))
        self.assertTrue(storage.read_file(replacing.record_file(self.table, new))["finished"])

    def test_damaged_record_accepts_nothing(self):
        self.accept()
        replacing.record_file(self.table, self.in_use()).write_bytes(b"x")
        row = self.lines()
        self.assertEqual((row["accepted_losses"], len(row["unexplained_diff"])), ([], 5))
        self.assertIn("no record that the user accepted it", " ".join(row["unexplained_diff"]))


class TestBlankLosses(TestReport):
    blank = {"1998YY": ""}

    def test_cells_without_a_value_are_counted_apart(self):
        # 原本是空的格子也不见了：单独列、单独数，两份合起来等于用户看过的清单 / empty cells that are gone have their own list, together they are what the user saw
        self.refuse({p: x for p, x in self.full.items() if p not in ("1998YY", "2000YY")})
        self.accept()
        row, seen = self.lines(), self.shown["counts"]
        self.assertEqual((len(row["accepted_losses"]), len(row["accepted_blank_losses"])), (2, 2))
        self.assertEqual(seen["gone"] + seen["emptied"], 4)
        self.assertEqual((self.summary["accepted_loss_count"], self.summary["accepted_blank_loss_count"], row["unexplained_diff"]), (2, 2, []))
        self.assertRegex(row["accepted_records"][0], f"{self.old} -> {self.in_use()}, the list had 4 cells, 4 are still missing: 2 values, 2 cells without a value")
        self.assertIn("原本就没有数值的格子", self.text)


class TestSignsAreNoValues(TestReport):
    blank = {"1996YY": "--", "1997YY": "…", "1998YY": "暂无"}

    def test_signs_are_not_lost_values(self):
        # 原来只写着 --、… 或“暂无”的格子不见了，不算丢数值 / cells that only had a sign or a word for "nothing" had no value to lose
        self.refuse({p: x for p, x in self.full.items() if p not in (*self.blank, "2000YY")})
        self.accept()
        row = self.lines()
        self.assertEqual((len(row["accepted_losses"]), len(row["accepted_blank_losses"]), row["unexplained_diff"]), (2, 6, []))
        self.assertTrue(all("2000YY" in x for x in row["accepted_losses"]))
        self.assertIn("8 are still missing: 2 values, 6 cells without a value", row["accepted_records"][0])

    def test_has_number(self):
        for value in ("1", 1, 0, "0", "-1.5", "1,234", "１２", "12-15", "约5"):
            self.assertTrue(has_number(value), value)
        for value in ("--", "…", "暂无", "", " ", None, "-"):
            self.assertFalse(has_number(value), value)


class TestRoutes(FakeRefused):
    def test_from_the_page(self):
        s = server.make_server(0)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)

        def ask(method, path, body=None):
            c = http.client.HTTPConnection("127.0.0.1", s.server_address[1], timeout=20)
            c.request(method, path, body and json.dumps(body), {"Content-Type": "application/json"} if body else {})
            r = c.getresponse()
            answer = json.loads(r.read())
            c.close()
            return r.status, answer.get("data"), (answer.get("error") or {}).get("code")
        _, shown, _ = ask("GET", "/api/tables/3%3At1/refused?kind=emptied&page=1")
        self.assertEqual((shown["kind"], len(shown["rows"])), ("emptied", 2))
        self.assertEqual(ask("GET", "/api/tables/3%3At1/refused?page=x")[0], 400)
        choice = {"old": shown["old"]["version"], "new": shown["new"]["version"], "stamp": shown["stamp"]}
        self.assertEqual(ask("POST", "/api/tables/3%3At1/accept", choice)[::2], (409, "CONFIRM_ACCEPT"))
        self.assertEqual(ask("POST", "/api/tables/3%3At1/accept", {**choice, "confirm": True, "stamp": "x"})[::2], (409, "CHANGED"))
        self.assertEqual(ask("POST", "/api/tables/3%3At1/accept", {**choice, "confirm": True})[0], 200)
        self.assertEqual(ask("GET", "/api/tables/3%3At1/refused"), (200, None, None))


if __name__ == "__main__":
    unittest.main()
