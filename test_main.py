"""
从头到尾测试主程序。网站是假的，文件都在临时文件夹里。
Test the main command from the start to the end.
The website is fake and all files are in a temporary folder.
Run: python -m unittest
"""
import ast
import contextlib
import io
import json
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import client
import database
import lock
import main
import service
import storage
import tasks
from config import DATABASES
from fetcher import get_area, is_blank
from test_fetcher import FakeWebsite, forget, forget_all, indicators, ok, period, reply, save_catalog, value
from test_samples import EXPECTED, READY, TABLES

HERE = Path(__file__).parent


def table(table_id, code="3"):
    return {"id": table_id, "code": code, "path": f"path {code}:{table_id}", "root_id": "r1"}


def good(table_id, text="1"):
    """一张正常的表：先返回指标，再返回数值 / a normal table: the indicators first, then the values"""
    return [indicators("a"), ok([period(value(text, catalogid=table_id))])]


class RunMain(FakeWebsite):
    extra = ("--import",)       # 默认测试完整流程：抓取、保存、清洗、入库 / by default test the whole flow: fetch, save, clean, import

    def setUp(self):
        super().setUp()
        self.db = storage.DATA / "test.db"
        patch.object(main, "DB_FILE", self.db).start()

    def run_main(self, *args, tables=(), replies=()):
        """返回 (退出码, 屏幕上的文字) / return (exit code, text on the screen)"""
        self.request.reset_mock()
        self.website(*(replies or [reply({}, 403)]))
        out = io.StringIO()
        save_catalog(tables)
        with patch.object(sys, "argv", ["main.py", *args, *self.extra]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                code = main.main()
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def read(self, sql):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return conn.execute(sql).fetchall()

    def values(self):
        return dict(self.read("SELECT source || ':' || table_id, value FROM data_values"))


class TestChoosing(RunMain):
    def test_nothing_happens_without_a_clear_choice(self):
        tables = [table("t1"), table("t2"), table("t2", "2")]
        cases = {(): 0, ("--help",): 0, ("0",): 2, ("-1",): 2, ("1.5",): 2, ("abc",): 2, ("１",): 2, ("1", "2"): 2,
                 ("--table",): 2, ("--table", "no"): 2, ("--table", "2:t1"): 2, ("--table", ""): 2,
                 ("--table", "t1", "no"): 2,        # 有一张找不到，其他的也不处理 / one is not found, so nothing is done
                 ("--table", "t2"): 2,              # 两个库都有 t2 / t2 is in both databases
                 ("1", "--table", "t1"): 2, ("--sample",): 2, ("--tab", "t1"): 2}
        for args, wanted in cases.items():
            for self.extra in ((), ("--import",)):
                if self.extra and not args:
                    wanted = 2      # 只写 --import，没有说是哪张表 / only --import, no table is chosen
                with self.subTest(args, extra=self.extra):
                    self.check_nothing_happens(args, tables, wanted)

    def check_nothing_happens(self, args, tables, wanted):
        code, text = self.run_main(*args, tables=tables)
        self.assertEqual(code, wanted)
        self.assertIn("usage", text.lower())
        self.request.assert_not_called()
        self.assertEqual({p.name for p in storage.DATA.iterdir()}, {f"catalog_{c}.json" for c in DATABASES})     # 一个文件都没有写 / no file is written

    def test_ambiguous_table_shows_the_choices(self):
        _, text = self.run_main("--table", "t2", tables=[table("t2"), table("t2", "2")])
        self.assertIn("3:t2, 2:t2", text)

    def test_only_chosen_tables_and_no_repeats(self):
        tables = [table("t1"), table("t2"), table("t3")]
        code, text = self.run_main("--table", "t3", "3:t1", "--table", "3:t3", tables=tables,
                                   replies=good("t1", "1") + good("t3", "3"))      # 按目录顺序 / in the order of the catalog
        self.assertEqual((code, self.values()), (0, {"3:t1": 1, "3:t3": 3}))
        self.assertEqual(self.request.call_count, 4)
        self.assertIn("2 tables, 2 OK, 0 failed", text)

    def test_limit_goes_on_with_unfinished_tables(self):
        # 每次最多 1 张：不会总是处理同一张 / one table each time, not always the same one
        tables = [table("t1"), table("t2")]
        for n in ("1", "2"):
            self.assertEqual(self.run_main("1", tables=tables, replies=good(f"t{n}", n))[0], 0)
        self.assertEqual(self.values(), {"3:t1": 1, "3:t2": 2})
        # 都完成了：没有事情可做，也不发请求 / all finished: nothing to do, no request
        code, text = self.run_main("1", tables=tables)
        self.assertEqual(code, 0)
        self.assertIn("0 tables", text)
        self.request.assert_not_called()

    def test_main_does_not_use_the_samples(self):
        # 从 main.py 开始，顺着 import 找，正式流程不能用到只供测试的文件 / follow the imports from main.py, the real flow must not use test files
        found, left = set(), ["main"]
        while left:
            name = left.pop()
            if name in found or not (HERE / f"{name}.py").exists():
                continue
            found.add(name)
            for node in ast.walk(ast.parse((HERE / f"{name}.py").read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    left += [x.name for x in node.names]
                elif isinstance(node, ast.ImportFrom):
                    left.append(node.module)
        self.assertLess({"main", "fetcher", "storage", "clean", "database"}, found)
        self.assertNotIn("sample", found)


class TestInterruptedImport(RunMain):
    """
    The program ends in the middle of an import. Going on must import this table too, without asking the website again.
    入库途中中断：继续时要把这张表也补上，不再请求网站，不重复，也不留下一半。
    """
    ids = ("t1", "t2", "t3")
    # 在另一个进程里运行带入库的任务，写到第二张表的一半时结束 / import in another process and end in the middle of the second table
    CHILD = """
import os, signal, sys
from pathlib import Path
import config, database, main, storage, tasks
home, how = Path(sys.argv[1]), sys.argv[2]
config.HOME = storage.DATA = home
main.DB_FILE = home / "test.db"
save, seen = database.save_missing, []
def broken(conn, *args):
    seen.append(1)
    if len(seen) == 2:      # 数值已经写进去，还没有提交 / the values are written, but not committed
        os.kill(os.getpid(), getattr(signal, how))
    return save(conn, *args)
database.save_missing = broken
signal.signal(signal.SIGINT, signal.default_int_handler)     # 测试在后台运行时，Ctrl+C 默认被忽略 / Ctrl+C is ignored when the tests run in the background
sys.argv = ["main.py", "--continue", "1"]
sys.exit(main.main())
"""

    def setUp(self):
        super().setUp()
        self.tables = [table(i) for i in self.ids]
        # 三张表都先保存好，另一个进程就不用联网 / all tables are saved first, so the other process needs no website
        self.extra = ()
        self.run_main("--table", *self.ids, tables=self.tables, replies=[x for n, i in enumerate(self.ids, 1) for x in good(i, str(n))])
        (storage.DATA / "tasks.db").unlink()

    def go_on(self):
        code, text = self.run_main("--continue", "1", tables=self.tables)
        self.request.assert_not_called()
        self.assertEqual((code, self.values()), (0, {"3:t1": 1, "3:t2": 2, "3:t3": 3}), text)
        self.assertIn("3 tables, 3 OK, 0 failed", text)
        self.assertEqual([self.read(f"SELECT COUNT(*) FROM {x}")[0][0] for x in ("data_values", "source_tables", "value_history", "problems")], [3, 3, 0, 0])
        task = service.get_task(1)
        self.assertEqual((task["good"], task["left"], task["counts"]["waiting"]), (3, 0, 0))

    def test_every_way_to_end_it(self):
        for how in ("SIGINT", "SIGTERM", "SIGKILL"):
            with self.subTest(how):
                self.db.unlink(missing_ok=True)
                (storage.DATA / "tasks.db").unlink(missing_ok=True)
                tasks.create_task(self.tables, also_import=True)
                subprocess.run([sys.executable, "-B", "-c", self.CHILD, str(storage.DATA), how], cwd=HERE, capture_output=True, text=True)
                self.assertEqual(self.values(), {"3:t1": 1})        # 第二张一点都没有留下 / nothing of the second table is there
                tasks.recover()
                task = service.get_task(1)      # 网页看到的 / what the web page shows
                self.assertEqual((task["status"], task["good"], task["left"]), (tasks.INTERRUPTED, 1, 2))
                self.assertEqual([t["status"] for t in task["tables"]], [tasks.REUSED, tasks.WAITING, tasks.WAITING])
                self.go_on()

    def old_task(self, status, *steps):
        """
        A task as an older program left it: every table is "done", and steps say which ones were imported
        旧程序留下的任务：每张表都写着抓完，steps 是各表的入库记录。
        """
        tasks.create_task(self.tables, also_import=True)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            database.create_tables(conn)
            for t, step in zip(self.tables, steps):
                tasks.change("task_tables", {"status": tasks.DONE, "requests": 2, "next_step": step,
                                             "version": storage.list_versions(t)[0].name}, "table_id = ?", t["id"])
                if step:
                    database.import_table(conn, storage.load(t))
        tasks.change("tasks", {"status": status}, "id = 1")

    def test_tasks_of_an_older_program(self):
        # 旧程序中断过的任务，有的后来还报告过全部成功，都能补上 / also a task that already said everything was fine
        for status in (tasks.INTERRUPTED, tasks.FINISHED):
            with self.subTest(status):
                self.db.unlink(missing_ok=True)
                (storage.DATA / "tasks.db").unlink(missing_ok=True)
                self.old_task(status, tasks.DONE, None, tasks.DONE)
                task = service.get_task(1)
                self.assertEqual((task["good"], task["left"], task["tables"][1]["status"]), (2, 1, tasks.WAITING))
                self.assertIn("2 good, 0 failed, 1 left", self.show())
                self.go_on()
                # 都做完以后不能再继续 / nothing is left, so it cannot go on again
                self.assertEqual(self.run_main("--continue", "1", tables=self.tables)[0], 2)

    def show(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tasks.main([])
        return out.getvalue()

    def test_failed_import_is_not_a_success(self):
        tasks.create_task(self.tables, also_import=True)
        with patch.object(database, "clean_table", side_effect=ValueError("test")):
            code, text = self.run_main("--continue", "1", tables=self.tables)
        self.assertEqual((code, service.get_task(1)["failed"], service.get_task(1)["counts"]["failed"]), (1, 3, 3))
        self.assertIn("3 tables, 0 OK, 3 failed", text)

    def test_database_error_is_done_again(self):
        # 数据库被占用：任务停下，这张表继续时补上 / the database is busy: the task stops, and this table is imported when it goes on
        tasks.create_task(self.tables, also_import=True)
        real = database.import_table
        calls = []

        def busy(conn, doc):
            calls.append(1)
            if len(calls) == 2:
                raise sqlite3.OperationalError("database is locked")
            return real(conn, doc)
        with patch.object(database, "import_table", busy):
            self.assertEqual(self.run_main("--continue", "1", tables=self.tables)[0], 1)
        self.assertEqual((tasks.get_task(1)["status"], tasks.get_task(1)["left"]), (tasks.INTERRUPTED, 2))
        self.go_on()

    def test_without_import_nothing_changes(self):
        tasks.create_task(self.tables)
        self.assertEqual(self.run_main("--continue", "1", tables=self.tables)[0], 0)
        task = service.get_task(1)
        self.assertEqual((task["good"], task["left"], {t["next_step"] for t in task["tables"]}), (3, 0, {None}))
        self.assertFalse(self.db.exists())
        self.assertEqual(self.run_main("--continue", "1", tables=self.tables)[0], 2)


class TestCollectOnly(RunMain):
    extra = ()

    def saved(self):
        """已保存的表 -> 里面的数字 / saved table -> the number in it"""
        ids = {p.parent.parent.name for p in (storage.DATA / "archive").rglob(storage.LAST_FILE)}
        return {i: storage.load(table(i))["results"][0][0]["values"][0]["value"] for i in ids}

    def test_database_is_not_needed(self):
        # 数据库文件是坏的也不影响，而且一个字节都不会动 / a broken database file does not matter and is not touched
        self.db.write_bytes(b"not a database")
        tables = [table("t1"), table("t2")]
        code, _ = self.run_main("--table", "t1", tables=tables, replies=good("t1", "1"))
        self.assertEqual((code, self.saved()), (0, {"t1": "1"}))
        code, _ = self.run_main("5", tables=tables, replies=good("t2", "2"))
        self.assertEqual((code, self.saved()), (0, {"t1": "1", "t2": "2"}))
        self.assertEqual(self.request.call_count, 2)        # t1 已保存，不再请求 / t1 is saved, no request
        self.assertEqual(self.db.read_bytes(), b"not a database")

    def test_cleaning_code_is_not_loaded(self):
        # 只采集时根本不会用到清洗和入库的代码 / collecting never loads the cleaning and import code
        text = ("import sys, main; main.collect([], None); "
                "print([m for m in ('clean', 'database', 'sample') if m in sys.modules])")
        done = subprocess.run([sys.executable, "-c", text], cwd=HERE, capture_output=True, text=True)
        self.assertEqual(done.stdout.splitlines()[-1], "[]", done.stderr)

    def test_error_in_the_next_step_only_fails_one_table(self):
        # 后续步骤出错：文件已经存好，下一张继续 / the next step fails: the file is saved, go on with the next table
        for error, wanted in ((ValueError("test"), 1), (sqlite3.OperationalError("disk"), None)):
            with self.subTest(error):
                forget_all()
                self.request.reset_mock()
                self.request.side_effect = good("t1", "1") + good("t2", "2")
                step = Mock(side_effect=[error, True])
                with contextlib.redirect_stdout(io.StringIO()), patch("progress.time.sleep"):
                    if wanted:
                        self.assertEqual(main.run_tables([table("t1"), table("t2")], step), wanted)
                    else:       # 数据库出错要停下 / a database error stops the run
                        self.assertRaises(sqlite3.Error, main.run_tables, [table("t1"), table("t2")], step)
                self.assertEqual(self.saved(), {"t1": "1", "t2": "2"} if wanted else {"t1": "1"})

    def test_failed_import_keeps_the_file(self):
        # 清洗或入库出错：采集成果不变，之后不联网也能重做 / cleaning or import fails: the saved files stay, and it can be done again offline
        tables = [table("t1")]
        for broken in ("clean_table", "check_saved"):
            with self.subTest(broken):
                self.db.unlink(missing_ok=True)
                forget_all()
                self.extra = ("--import",)
                with patch.object(database, broken, side_effect=ValueError("test")):
                    self.assertEqual(self.run_main("1", tables=tables, replies=good("t1", "7"))[0], 1)
                self.assertEqual((self.saved(), self.values()), ({"t1": "7"}, {}))
                content = {p: p.read_bytes() for p in storage.table_folder(table("t1")).rglob("*.gz")}
                # 只采集：已经完成，不请求 / only collect: already finished, no request
                self.extra = ()
                self.assertEqual(self.run_main("1", tables=tables)[0], 0)
                self.request.assert_not_called()
                # 离线重新入库 / import again offline
                with contextlib.closing(sqlite3.connect(self.db)) as conn:
                    self.assertEqual(database.save_tables(conn, tables), 0)
                self.assertEqual(self.values(), {"3:t1": 7})
                self.assertEqual({p: p.read_bytes() for p in storage.table_folder(table("t1")).rglob("*.gz")}, content)

    def test_whole_table_is_asked(self):
        # 每次都要全部期间和全部地区，不能只抓一部分 / always ask for all periods and all areas
        for code, areas in (("3", 1), ("4", 31)):
            t = table("t1", code)
            replies = good("t1")
            if code == "4":
                replies[1] = ok([period(value(da=None, areaCode="110000000000"), code="202601MM")])
            self.assertEqual(self.run_main("--table", "t1", tables=[t], replies=replies)[0], 0)
            asked = self.request.call_args.kwargs["json"]
            self.assertEqual(asked["dts"], [DATABASES[code][1]])
            self.assertTrue(asked["dts"][0].startswith("1948" if code == "3" else "1949"))
            self.assertEqual(len(asked["das"]), areas)
            self.assertEqual(asked["indicatorIds"], ["a"])
        for args in (("--start", "2025"), ("--end", "2025"), ("--area", "北京市"), ("--indicator", "a")):
            self.assertEqual(self.run_main("--table", "t1", *args, tables=[table("t1")])[0], 2)
            self.request.assert_not_called()

    def test_waits_and_request_limit(self):
        # 每个请求前等 2 到 5 秒，重试前另外等 10、30、60 秒，到上限就停 / wait 2-5 s before every request, 10/30/60 s before a retry, stop at the limit
        tables = [table("t1"), table("t2"), table("t3")]
        # 真正的等待是每次 1 秒，这里看总共要等多久 / it really waits second by second, here we look at the whole time
        with patch("progress.wait") as sleep:
            self.run_main("1", tables=tables, replies=[ok(None)])
        waits = [c.args[0] for c in sleep.call_args_list]
        self.assertEqual(waits[1::2], [10, 30, 60])
        self.assertTrue(all(2 <= w <= 5 for w in waits[::2]), waits)
        # t1 刚失败过，排到最后 / t1 has just failed, so it comes last
        with patch.object(client, "MAX_REQUESTS", 3):
            code, text = self.run_main("3", tables=tables, replies=good("t2") + good("t3"))
        self.assertEqual((code, self.request.call_count, self.saved()), (1, 3, {"t2": "1"}))
        self.assertIn("3 requests have already been sent", text)


class TestWholeFlow(RunMain):
    def test_saved_but_not_imported(self):
        # 上次只保存了文件，数据库是空的：不联网也能补上 / only the files were saved last time: import them without going online
        tables = [table("t1")]
        self.run_main("1", tables=tables, replies=good("t1"))
        for args in (("1",), ("--table", "t1")):
            with self.subTest(args):
                self.db.unlink()
                self.assertEqual(self.run_main(*args, tables=tables)[0], 0)
                self.request.assert_not_called()
                self.assertEqual(self.values(), {"3:t1": 1})

    def test_failed_import_is_undone_and_tried_again(self):
        tables = [table("t1"), table("t2"), table("t3")]
        replies = good("t1", "1") + good("t2", "2") + good("t3", "3")
        real = database.check_saved

        def broken(conn, key, *args):
            if key[1] == "t2":
                conn.execute("UPDATE data_values SET value = 99 WHERE table_id = 't2'")
            real(conn, key, *args)

        with patch.object(database, "check_saved", broken):
            code, text = self.run_main("3", tables=tables, replies=replies)
        self.assertEqual((code, self.values()), (1, {"3:t1": 1, "3:t3": 3}))
        self.assertIn("does not match the file", text)
        self.assertIn("3 tables, 2 OK, 1 failed", text)
        self.assertEqual(self.read("SELECT table_id FROM source_tables ORDER BY 1"), [("t1",), ("t3",)])
        # 文件已经保存，再运行只补入库，不发请求 / the files are saved, the next run only imports, no request
        self.assertEqual(self.run_main("3", tables=tables)[0], 0)
        self.request.assert_not_called()
        self.assertEqual(self.values(), {"3:t1": 1, "3:t2": 2, "3:t3": 3})

    def test_every_difference_is_found(self):
        # 写入后被改动、丢失或多出来，都要撤回整张表 / changed, lost or extra rows after writing: undo the whole table
        self.run_main("1", tables=[table("t1")], replies=good("t1"))
        before = self.read("SELECT * FROM data_values")
        doc = storage.load(table("t1"))
        changes = [f"UPDATE data_values SET {c} = 'changed'" for c in (
            "area", "period", "period_std", "frequency", "name", "unit", "unit_std", "unit_note",
            "value", "status", "updated_at")]
        changes += ["DELETE FROM data_values", "INSERT INTO data_values SELECT source, table_id, indicator_id, area, "
                    "'2024YY', '2024', frequency, name, unit, unit_std, unit_note, value, status, updated_at "
                    "FROM data_values"]
        real = database.save_missing
        for change in changes:
            def broken(conn, *args):
                real(conn, *args)
                conn.execute(change)

            with self.subTest(change), contextlib.closing(sqlite3.connect(self.db)) as conn:
                with patch.object(database, "save_missing", broken):
                    self.assertFalse(database.import_table(conn, doc))
                self.assertEqual(self.read("SELECT * FROM data_values"), before)

    def test_fetch_failure_does_not_stop_others(self):
        tables = [table("t1"), table("t2")]
        code, _ = self.run_main("2", tables=tables, replies=[indicators("a"), ok([])] + good("t2"))
        self.assertEqual((code, self.values()), (1, {"3:t2": 1}))

    def test_broken_file_does_not_stop_others(self):
        # 已入库的 t1，文件坏了：会被重新选中，抓取失败也不影响 t2
        # t1 is imported but its file is broken: it is chosen again, and its failure does not stop t2
        # 坏文件没法和新版本比较，所以不请求也不换 / nothing can be compared with a broken file, so nothing is asked and nothing replaces it
        tables = [table("t1"), table("t2")]
        self.run_main("--table", "t1", tables=tables, replies=good("t1"))
        bad = storage.list_versions(table("t1"))[0] / "001.json.gz"
        for args in (("2",), ("--table", "t1", "t2")):
            with self.subTest(args):
                bad.write_bytes(b"broken")
                forget(table("t2"))
                code, text = self.run_main(*args, tables=tables, replies=good("t2", "2"))
                self.assertEqual((code, self.values()), (1, {"3:t1": 1, "3:t2": 2}))
                self.assertIn("cannot be read, so a new version cannot be compared with it", text)

    def test_connection_errors_only_skip_one_table(self):
        # 临时错误先重试 3 次，还不行就跳过 t1，已保存的 t2 照常入库 / retry 3 times, then skip t1, the saved t2 is still imported
        tables = [table("t1"), table("t2")]
        self.run_main("--table", "t2", tables=tables, replies=good("t2", "2"))
        errors = requests.exceptions
        for error in (errors.ChunkedEncodingError, errors.ContentDecodingError, errors.ReadTimeout,
                      errors.ConnectionError, errors.SSLError, errors.TooManyRedirects):
            with self.subTest(error.__name__):
                lock.clear_failures()       # 每种错误单独测，不累计成连续失败 / every error alone, not as failures in a row
                self.db.unlink()
                self.request.side_effect = None
                with patch.object(self, "website", lambda *a: setattr(self.request, "side_effect", error("test"))):
                    code, text = self.run_main("--table", "t1", "t2", tables=tables)
                self.assertEqual((code, self.request.call_count), (1, 4))
                self.assertEqual(self.values(), {"3:t2": 2})
                self.assertIn("2 tables, 1 OK, 1 failed", text)

    def test_server_error_with_and_without_json(self):
        # 返回 JSON 的 500、503 是临时错误，重试后跳过。返回网页的一次就停，t2 不请求
        # 500 and 503 with JSON are retried, then skipped. A web page stops at once, t2 is not asked
        tables = [table("t1"), table("t2")]
        for status in (200, 404, 500, 502, 503):
            for is_json in (True, False):
                bad = requests.Response()
                bad.status_code = status
                bad._content = b'{"success": false, "message": "busy"}' if is_json else b"<html>busy</html>"
                with self.subTest(status=status, is_json=is_json):
                    (storage.DATA / "tasks.db").unlink(missing_ok=True)      # 不记得上次失败过 / forget the last failure
                    tasks.main(["resume"])
                    self.db.unlink(missing_ok=True)
                    for t in tables:
                        forget(t)
                    replies = [bad] * 4 + good("t2", "2") if is_json else [bad]
                    code, text = self.run_main("2", tables=tables, replies=replies)
                    self.assertEqual((code, self.request.call_count), (1, 6 if is_json else 1))
                    self.assertEqual(self.values(), {"3:t2": 2} if is_json else {})
                    self.assertEqual("Stopped" in text, not is_json)

    def test_connection_error_then_good(self):
        # 第一次没传完，重试后成功 / the first response is cut off, the retry works
        replies = [requests.exceptions.ChunkedEncodingError("test")] + good("t1")
        with patch.object(self, "website", lambda *a: setattr(self.request, "side_effect", replies)):
            self.assertEqual(self.run_main("--table", "t1", tables=[table("t1")])[0], 0)
        self.assertEqual(self.values(), {"3:t1": 1})

    def test_unexpected_error_only_skips_one_table(self):
        real = tasks.fetch_table

        def broken(t, *more):
            if t["id"] == "t1":
                raise KeyError("test")
            return real(t, *more)

        with patch.object(tasks, "fetch_table", broken):
            code, text = self.run_main("2", tables=[table("t1"), table("t2")], replies=good("t2", "2"))
        self.assertEqual((code, self.values()), (1, {"3:t2": 2}))
        self.assertIn("KeyError", text)

    def test_five_failures_in_a_row_stop(self):
        tables = [table(f"t{n}") for n in range(7)]
        code, text = self.run_main("7", tables=tables, replies=[ok({"list": []})])
        self.assertEqual((code, self.request.call_count), (1, 5))
        self.assertIn("5 tables failed in a row", text)

    def test_restricted_stops_at_once(self):
        # 第二张遇到限制：立即停，第三张不请求，第一张保留 / the second table is blocked: stop at once, the first one is kept
        for status in (401, 403, 429):
            with self.subTest(status):
                self.db.unlink(missing_ok=True)
                forget_all()
                code, text = self.run_main("3", tables=[table("t1"), table("t2"), table("t3")],
                                           replies=good("t1") + [reply({}, status)])
                self.assertEqual((code, self.request.call_count), (1, 3))
                self.assertEqual(self.values(), {"3:t1": 1})
                self.assertIn("Stopped", text)
                # 换一张表、继续任务、重试都不再请求，也不建新任务 / another table, --continue and --retry ask nothing and make no task
                count = len(tasks.list_tasks())
                self.extra = ()
                for args in (["1"], ["--table", "3:t3"], ["--continue", str(count)], ["--retry", str(count)]):
                    code, text = self.run_main(*args, tables=[table("t1"), table("t2"), table("t3")])
                    self.assertEqual((code, self.request.call_count, len(tasks.list_tasks())), (1, 0, count), args)
                    self.assertIn("python tasks.py resume", text)
                # 明确说继续以后，原来的任务能做完 / after "resume" the same task can be finished
                self.assertEqual(tasks.main(["resume"]), 0)
                code, _ = self.run_main("--continue", str(count), tables=[table("t1"), table("t2"), table("t3")],
                                        replies=good("t2") + good("t3"))
                self.assertEqual((code, tasks.get_task(count)["status"]), (0, tasks.FINISHED))
                self.extra = ("--import",)

    def test_interrupted_import(self):
        # 写到一半按 Ctrl+C：这张表撤回，前一张保留，再运行可以继续 / Ctrl+C while writing: undo this table, keep the one before, the next run goes on
        tables = [table("t1"), table("t2")]
        real = database.check_saved

        def stop(conn, key, *args):
            if key[1] == "t2":
                raise KeyboardInterrupt
            real(conn, key, *args)

        with patch.object(database, "check_saved", stop):
            code, _ = self.run_main("2", tables=tables, replies=good("t1", "1") + good("t2", "2"))
        self.assertEqual((code, self.values()), (1, {"3:t1": 1}))
        self.assertEqual(self.run_main("2", tables=tables)[0], 0)
        self.request.assert_not_called()
        self.assertEqual(self.values(), {"3:t1": 1, "3:t2": 2})

    def test_wrong_database_stops_before_any_request(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE indicators (x TEXT)")
        old = self.db.read_bytes()
        code, text = self.run_main("--table", "t1", tables=[table("t1")])
        self.assertEqual(code, 1)
        self.assertIn("old structure", text)
        self.request.assert_not_called()
        self.assertEqual(self.db.read_bytes(), old)


@unittest.skipUnless(READY, "the sample files are not in data/")
class TestRealSamples(RunMain):
    def test_eight_tables(self):
        # 用真实样本的内容当网站的响应，走完抓取到对账，再重复两次 / use the real samples as the website, run everything, then repeat it twice
        docs = {}
        with patch.object(storage, "DATA", HERE / "data"):
            for t in TABLES:
                docs[t["code"], t["id"]] = storage.load(t)
        by_id = {table_id: doc for (_, table_id), doc in docs.items()}
        sent = []

        def answer(method, url, params=None, json=None, **_):
            doc = by_id[(params or json)["cid"]]
            sent.append(url)
            if params:
                return ok({"list": doc["indicators"], "total": len(doc["indicators"])})
            groups = [{v["_id"] for p in batch for v in p["values"]} for batch in doc["results"]]
            return ok(doc["results"][groups.index(set(json["indicatorIds"]))])

        names = [f"{t['code']}:{t['id']}" for t in TABLES]
        with patch.object(self, "website", lambda *a: setattr(self.request, "side_effect", answer)):
            code, text = self.run_main("--table", *names, tables=TABLES)
            self.assertEqual(code, 0, text)
            self.assertIn("8 tables, 8 OK, 0 failed", text)
            first = self.read("SELECT * FROM data_values ORDER BY 1, 2, 3, 4, 5")
            for _ in range(2):
                self.assertEqual(self.run_main("--table", *names, tables=TABLES)[0], 0)
                self.assertEqual(self.read("SELECT * FROM data_values ORDER BY 1, 2, 3, 4, 5"), first)
        self.assertEqual(len(sent), 28)       # 只有第一次抓取 / only the first run goes online
        self.assertEqual(self.read("SELECT COUNT(*) FROM value_history"), [(0,)])
        self.assertEqual(len(first), 11992)
        # 直接和原始文件逐条比对，不经过 clean.py / compare with the raw files directly, without clean.py
        saved = {}
        for source, table_id, indicator_id, area, code, _, _, _, unit, _, _, number, status, _ in first:
            self.assertEqual(status, "valid")
            saved.setdefault((source, table_id), {})[indicator_id, area, code] = (number, unit)
        for t, (count, _) in zip(TABLES, EXPECTED):
            key = (t["code"], t["id"])
            source = {(v["_id"], get_area(v), p["code"]): (float(v["value"]), v["du_name"].strip())
                      for batch in docs[key]["results"] for p in batch for v in p["values"]
                      if not is_blank(v["value"])}
            with self.subTest(t["path"]):
                self.assertEqual(len(source), count)
                self.assertEqual(saved[key], source)


if __name__ == "__main__":
    unittest.main()
