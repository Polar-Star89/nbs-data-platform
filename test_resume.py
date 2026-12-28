"""
Test going on after a stop, and fetching a table again. No request is sent.
测试中断后接着抓，以及强制刷新，不联网。
Run: python -m unittest
"""
import contextlib
import io
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import lock
import main
import resume
import storage
import tasks
from client import Blocked, StopCrawling
from completeness import COMPLETE, check_version
from fetcher import all_periods
from test_fetcher import NATIONAL, PROVINCE, save_catalog
from test_storage import FakeTables


class TestResume(FakeTables):
    def setUp(self):
        super().setUp()
        self.texts = {p: "" for p in all_periods("3", datetime.now().year)} | {"2025YY": "1.50"}
        self.stop_at = None

    def answer(self, *args, **kwargs):
        """发到第 stop_at 个请求时停下 / stop at this request"""
        if self.stop_at is not None and len(self.sent) == self.stop_at:
            raise StopCrawling("test")
        return super().answer(*args, **kwargs)

    def stop(self, count, table=PROVINCE, refresh=False):
        """收到 count 个响应后中断，返回没抓完的文件夹 / stop after some responses, return the unfinished folder"""
        self.sent.clear()
        self.stop_at = count
        with self.assertRaises(StopCrawling):
            tasks.get_doc(table, refresh)
        self.stop_at = None
        # 请求发出去以后中断，要等用户说继续 / interrupted after a request was sent: the user has to say go on
        with self.assertRaises(Blocked):
            tasks.get_doc(table, refresh)
        lock.clear_block(lock.read_block())
        return storage.all_versions(table)[0]

    def content(self, folder):
        """响应的请求和原文，不比较时间 / requests and texts of all responses, without the times"""
        return [{k: x for k, x in storage.read_file(p).items() if k != "fetched_at"} for p in sorted(folder.glob("0*.json.gz"))]

    def test_go_on_after_a_stop(self):
        whole = self.collect(PROVINCE)
        wanted = self.content(whole)
        for count in (1, 2):
            with self.subTest(count):
                folder = self.stop(count, refresh=True)
                before = {p: p.read_bytes() for p in folder.glob("0*.json.gz")}
                self.assertEqual(len(before), count)
                # 原来的版本照常能用 / the old version can still be used
                self.assertEqual(storage.load(PROVINCE)["version"], whole.name)
                self.sent.clear()
                doc = tasks.get_doc(PROVINCE, True)
                self.assertEqual((len(self.sent), doc["version"]), (3 - count, folder.name))
                self.assertEqual({p: p.read_bytes() for p in before}, before)
                self.assertEqual(self.content(folder), wanted)
                whole = folder

    def test_first_fetch_goes_on_too(self):
        folder = self.stop(2)
        self.assertEqual(storage.load_checked(PROVINCE), (None, "not saved"))
        self.sent.clear()
        self.assertEqual(tasks.get_doc(PROVINCE)["version"], folder.name)
        self.assertEqual(len(self.sent), 1)

    def test_bad_response_is_asked_again(self):
        folder = self.stop(2)
        (folder / "001.json.gz").write_bytes(b"broken")
        self.sent.clear()
        tasks.get_doc(PROVINCE)
        self.assertEqual([x[2]["json"]["indicatorIds"] for x in self.sent], [["a"], ["b"]])
        # 坏文件改了名，还留着 / the bad file has a new name and is kept
        self.assertEqual([p.read_bytes() for p in folder.glob("001.json.gz.*.bad")], [b"broken"])
        self.assertEqual(self.content(folder)[1]["number"], 1)
        self.assertIsNone(storage.file_problem(PROVINCE))

    def test_damaged_version_is_not_replaced(self):
        # 正在用的版本坏了一个响应：不知道原来有什么，不请求也不换 / a response of the version in use is damaged: nobody knows what it had
        old = self.collect(PROVINCE)
        (old / "002.json.gz").write_bytes(b"broken")
        before = {p: p.read_bytes() for p in old.iterdir()}
        self.sent.clear()
        for refresh in (False, True):
            with self.assertRaisesRegex(tasks.NotReplaced, f"{old.name} in use cannot be read, .* 002.json.gz was changed"):
                tasks.get_doc(PROVINCE, refresh)
        self.assertEqual((self.sent, storage.all_versions(PROVINCE)), ([], [old]))
        self.assertEqual({p: p.read_bytes() for p in old.iterdir()}, before)
        self.assertEqual(check_version(PROVINCE, old)["status"], "incomplete")

    def test_old_responses_are_not_mixed_with_new_ones(self):
        folder = self.stop(2)
        for days in (2, -2):
            with patch.object(resume, "datetime", wraps=datetime) as fake:
                fake.now.return_value = datetime.now() + timedelta(days=days)
                self.assertEqual(resume.good_files(PROVINCE, folder), [])
        self.assertEqual(resume.good_files(PROVINCE, folder), [0, 1])
        with patch.object(resume, "MAX_AGE", timedelta(0)):
            self.sent.clear()
            self.assertNotEqual(tasks.get_doc(PROVINCE)["version"], folder.name)
        self.assertEqual(len(self.sent), 3)

    def test_refresh_switches_only_when_it_is_good(self):
        old = self.collect()
        self.assertEqual(check_version(NATIONAL, old)["status"], COMPLETE)
        before = {p: p.read_bytes() for p in old.iterdir()}
        # 不刷新：不请求 / without refresh nothing is asked
        self.sent.clear()
        tasks.get_doc(NATIONAL)
        self.assertEqual(self.sent, [])
        # 新响应不合格：旧版本照常能用 / the new response is bad: the old version is still used
        good = self.texts
        self.texts = {"2025YY": "1", "2025XX": "1"}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main.run_tables([NATIONAL], refresh=True), 1)
        self.assertIn("Wrong period code", out.getvalue())
        self.assertEqual(storage.load_checked(NATIONAL)[0]["version"], old.name)
        # 合格后才换成新版本 / the new version is used only when it is good
        self.texts = {**good, "2025YY": "2.5"}
        doc = tasks.get_doc(NATIONAL, True)
        self.assertEqual({v["value"] for p in doc["results"][0] for v in p["values"]}, {"", "2.5"})
        self.assertEqual({p: p.read_bytes() for p in old.iterdir()}, before)

    def test_reading_falls_back_to_an_older_version(self):
        old = self.collect()
        tasks.get_doc(NATIONAL, True)
        new = storage.list_versions(NATIONAL)[0]
        self.assertEqual(storage.load_good(NATIONAL)[0]["version"], new.name)
        (new / "001.json.gz").write_bytes(b"broken")
        self.assertIsNotNone(storage.file_problem(NATIONAL))        # 仍会被选中重抓 / it is still chosen to be fetched
        self.assertEqual(storage.load_good(NATIONAL)[0]["version"], old.name)
        (old / "001.json.gz").write_bytes(b"broken")
        self.assertIsNotNone(storage.load_good(NATIONAL)[1])

    def test_command_line(self):
        def run(*args):
            save_catalog([NATIONAL, PROVINCE])
            with patch("sys.argv", ["main.py", *args]), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                try:
                    return main.main()
                except SystemExit as e:
                    return e.code
        self.assertEqual([run("--refresh"), run("3", "--refresh")], [2, 2])
        self.assertEqual(self.sent, [])
        name = f"{NATIONAL['code']}:{NATIONAL['id']}"
        self.assertEqual([run("--table", name), run("--table", name, "--refresh")], [0, 0])
        self.assertEqual(len(storage.list_versions(NATIONAL)), 2)
        self.assertEqual(storage.list_versions(PROVINCE), [])       # 没选的表不动 / other tables are not touched


if __name__ == "__main__":
    unittest.main()
