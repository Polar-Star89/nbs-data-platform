"""
Test the stop after the website has refused us, or after too many tables failed in a row. Whatever happens to the program,
the files or the data folder, nothing may be sent until the user says go on. No request is sent.
测试全部停下：网站限制访问或连续太多张表失败以后，不管程序、文件或数据文件夹出什么事，用户说继续之前都不能再发请求。不联网。
Run: python -m unittest test_lock
"""
import contextlib
import io
import json
import os
import runpy
import shutil
import signal
import socketserver
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import requests
import urllib3

import client
import config
import lock
import main
import progress
import service
import storage
import replacing
import tasks
import updates
from client import Blocked, RequestFailed
from tasks import FAILED, FINISHED, INTERRUPTED, PAUSED, WAITING
from test_fetcher import NATIONAL, FakeWebsite, forget, indicators, ok, period, reply, save_catalog, value
from test_service import FakeService
from test_tasks import FakeRun

HERE = Path(__file__).resolve().parent
GOOD = (indicators("a"), ok([period(value())]))
# 每一个会访问网站的入口 / every entrance that asks the website
ENTRANCES = (["main.py", "--table", "3:t1"], ["main.py", "--continue", "1"], ["catalog.py", "--update", "3"], ["client.py"],
             ["fetcher.py"], ["-m", "fetcher"])

# 在另一个进程里运行一个任务，网站回答 429，在指定的地方像断电一样结束（不会执行任何收尾）
# run a task in another process, the website answers 429, and end like in a power cut at the chosen place, without any clean-up
CHILD = """
import os, sys
from pathlib import Path
from unittest.mock import Mock
import client, config, lock, progress, storage, tasks
place, home = sys.argv[1], Path(sys.argv[2])
config.HOME = storage.DATA = home
progress.time.sleep = lambda seconds: None
def die(*a, **k): os._exit(9)
answer = Mock(status_code=429 if place != "good answer" else 200)
def request(*a, **k):
    if place == "waiting": die()
    if place == "half written": Path.replace = die      # 停止原因写好了临时文件，还没有改名 / the reason is not renamed yet
    return answer
client.requests.request = request
if place == "good answer": answer.json = die
if place == "answer": type(answer).status_code = property(die)
if place == "before writing": lock.stop = die
if place == "written":
    keep = lock.stop
    lock.stop = lambda *a, **k: (keep(*a, **k), die())
if place.startswith("resume"):
    replace = Path.replace
    def broken(self, target):
        if Path(target).name == place.split()[1]: die()
        return replace(self, target)
    Path.replace = broken
    tasks.main(["resume"])
tasks.run_task(int(sys.argv[3]))
"""


class Entrances(FakeWebsite):
    """
    Tries everything that could send a request
    把所有可能发请求的入口都试一遍。
    """
    def run_script(self, args):
        """
        Run one entrance in this process with the fake website. Return the exit code, or the error
        用假网站在本进程里运行一个入口，返回退出码或错误。
        """
        with patch.object(sys, "argv", args):
            try:
                if args[0] == "main.py":
                    return main.main()
                if args[0] == "-m":
                    runpy.run_module(args[1], run_name="__main__")
                else:
                    runpy.run_path(str(HERE / args[0]), run_name="__main__")
                return 0
            except SystemExit as e:
                return e.code
            except (client.StopCrawling, RequestFailed) as e:
                return e

    def nothing_is_sent(self, error=Blocked):
        """
        Every entrance refuses to work, also with another data folder
        每个入口都拒绝运行，换了数据文件夹也一样。
        """
        before = self.request.call_count
        tasks.recover()
        for task in tasks.list_tasks():
            with contextlib.suppress(client.StopCrawling, tasks.TaskError):
                tasks.run_task(task["id"])
        for folder in (storage.DATA, storage.DATA / "elsewhere"):
            with patch.object(storage, "DATA", folder):
                folder.mkdir(exist_ok=True)
                save_catalog([NATIONAL])
                tasks.create_task([NATIONAL])
                for args in ENTRANCES:
                    with self.subTest(args, folder=folder.name):
                        code = self.run_script(args)
                        self.assertTrue(code == 1 or isinstance(code, error), code)
        self.assertEqual(self.request.call_count, before)


class TestDying(Entrances):
    def setUp(self):
        super().setUp()
        save_catalog([NATIONAL])
        self.website(*GOOD)

    def die(self, place, task_id=0):
        """
        Run the other process until it dies at this place
        让另一个进程运行，直到在这里被结束。
        """
        done = subprocess.run([sys.executable, "-B", "-c", CHILD, place, str(config.HOME), str(task_id)], cwd=HERE, capture_output=True, text=True)
        self.assertEqual(done.returncode, 9, done.stderr)

    def test_every_place(self):
        for place in ("waiting", "answer", "good answer", "before writing", "half written", "written"):
            with self.subTest(place):
                forget(NATIONAL)
                task_id = tasks.create_task([NATIONAL])
                self.die(place, task_id)
                self.assertEqual(lock.read_block()["kind"], "RESTRICTED" if place == "written" else "UNFINISHED")
                self.nothing_is_sent()
                # 用户明确说继续以后才恢复 / only the user can end it
                tasks.main(["resume"])
                self.assertIsNone(lock.read_block())
                self.website(*GOOD)
                self.assertEqual(tasks.run_task(task_id), 0)

    def test_dying_while_the_user_resumes(self):
        # 说继续时中途退出：还停着，再说一次就行 / dying while resuming: still stopped, say it again
        for place in ("resume failures.json", "resume blocked.json"):
            with self.subTest(place):
                self.die("before writing", tasks.create_task([NATIONAL]))
                self.die(place)
                self.nothing_is_sent()
                tasks.main(["resume"])
                self.assertIsNone(lock.read_block())

    def test_a_running_request_is_no_stop(self):
        # 程序活着、正在等回答时，网页不能显示成停下 / while the program lives and waits, the page must not say that everything has stopped
        with lock.asking():
            self.assertTrue(lock.block_file().exists())
            self.assertIsNone(lock.read_block())
        self.assertFalse(lock.block_file().exists())
        self.assertIsNone(lock.read_block())

    def test_interrupted(self):
        # 请求还没发出去就中断，不用停；发出去以后就说不清了 / before the request is sent it is no stop, after that nobody knows
        for error in (KeyboardInterrupt, SystemExit, RuntimeError, MemoryError):
            for sent in (False, True):
                with self.subTest(error.__name__, sent=sent):
                    with contextlib.suppress(error), lock.asking() as answer:
                        answer["sent"] = sent
                        raise error
                    self.assertEqual(lock.read_block() is not None, sent)
                    lock.block_file().unlink(missing_ok=True)

    def test_interrupted_right_after_the_note(self):
        # 停止记录刚写好，还没进到里面就按了 Ctrl+C / Ctrl+C when the note has just been written
        replace = Path.replace

        def interrupted(path, target):
            replace(path, target)
            raise KeyboardInterrupt
        with patch.object(Path, "replace", interrupted), self.assertRaises(KeyboardInterrupt), lock.asking():
            self.fail("nothing may be sent")
        self.assertIsNone(lock.read_block())

    def test_what_is_kept(self):
        self.die("before writing", tasks.create_task([NATIONAL], queued=True))
        block = lock.read_block()
        self.assertEqual((block["task_id"], block["folder"]), (1, str(storage.DATA)))
        # 网页的任务回到队伍里 / a task of the web page goes back into the line
        tasks.recover()
        tasks.main(["resume"])
        self.assertEqual(tasks.get_task(1)["status"], WAITING)
        self.assertIsNotNone(json.loads(lock.block_file().read_text(encoding="utf-8"))["resumed_at"])

    def test_record_of_an_older_program(self):
        # 以前写下的停止记录照样有效 / a stop written by an older program still counts
        lock.block_file().write_text(json.dumps({"time": "2026-12-28T01:00:00.000000", "kind": "RESTRICTED", "status": 403, "reason": "old",
                                                 "task_id": 1, "folder": str(storage.DATA), "resumed_at": None}), encoding="utf-8")
        self.nothing_is_sent()
        self.assertEqual(lock.read_block()["time"], "2026-12-28T01:00:00.000000")

    def test_record_without_some_fields(self):
        # 缺哪一项都算停下，网页和命令行都能继续 / whatever is missing, it is a stop, and both the page and the command line can end it
        whole = {"time": "2026-12-28T01:00:00", "kind": "RESTRICTED", "status": 403, "reason": "x", "task_id": None, "folder": None, "resumed_at": None}
        for left_out in ([x] for x in whole):
            for end in (lambda: service.resume(service.show_block()["time"]), lambda: tasks.main(["resume"])):
                with self.subTest(left_out):
                    lock.block_file().write_text(json.dumps({k: x for k, x in whole.items() if k not in left_out}), encoding="utf-8")
                    self.assertEqual(set(lock.read_block()), set(whole))
                    self.assertRaises(Blocked, tasks.run_task, tasks.create_task([NATIONAL]))
                    end()
                    self.assertIsNone(lock.read_block())
        lock.block_file().write_text('{"resumed_at": null}', encoding="utf-8")
        self.nothing_is_sent()
        self.assertTrue(service.resume(service.show_block()["time"])["resumed"])

    def test_files_that_cannot_be_read(self):
        for path in (lock.block_file(), lock.failures_file()):
            for text in ("", "{", "[]", "3", '{"count": "3", "time": null}', '{"count": true, "time": null}', '{"count": -1, "time": null}', None):
                with self.subTest(path.name, text=text):
                    path.unlink(missing_ok=True)
                    path.mkdir() if text is None else path.write_text(text, encoding="utf-8")
                    self.assertEqual(lock.read_block()["kind"], "DAMAGED")
                    if text in ("", None):
                        self.nothing_is_sent()
                    if text is None:
                        path.rmdir()
                    lock.clear_block(lock.read_block() or {"time": None})
                    self.assertIsNone(lock.read_block())


# 在另一个进程里运行 main.py，走到指定的地方就发信号或出错。网站是本机的假网站，它从地址里知道进程号
# run main.py in another process, a signal or an error comes at the chosen place. The fake website learns the process number from the address
INTERRUPTED_CHILD = """
import os, signal, sys
from pathlib import Path
import urllib3
import client, config, lock, main, progress, storage
place, how, home, address = sys.argv[1:]
signal.signal(signal.SIGINT, signal.default_int_handler)    # 测试在后台运行时，系统会让程序忽略 Ctrl+C / in the background Ctrl+C would be ignored
config.HOME = storage.DATA = Path(home)
client.BASE = f"{address}{os.getpid()}/"
progress.time.sleep = lambda seconds: None
def hit():
    if how == "error": raise RuntimeError("unexpected")
    os.kill(os.getpid(), getattr(signal, how))
def change(owner, name, before=None, after=None):
    keep = getattr(owner, name)
    def changed(*a, **k):
        if before: before()
        result = keep(*a, **k)
        if after: after()
        return result
    setattr(owner, name, changed)
if place == "before the note": change(client.progress, "wait", hit)
if place == "note written": change(client, "send_once", hit)
if place == "connecting": change(urllib3.util.connection, "create_connection", hit)
if place == "status came": change(client, "check_status", hit)
if place == "judged": change(lock, "stop", hit); change(client, "send_once", after=hit)
if place == "half written": change(lock, "stop", lambda: change(Path, "replace", hit))
if place == "written": change(lock, "stop", after=hit)
if place == "all done": change(client, "ask_once", after=hit)
sys.argv = ["main.py", "--table", "3:t1", "3:t2"]
sys.exit(main.main())
"""


class TestInterrupted(FakeWebsite):
    """
    Real processes, a real connection to this computer and real signals: once a request was sent, only a good answer
    or the user can end the stop. Before that, an interruption is no stop.
    真的进程、真的本机连接、真的信号：请求发出去以后，只有正常的回答或用户才能解除停下；发出去之前中断，不用停。
    """
    def setUp(self):
        super().setUp()
        save_catalog([NATIONAL, {**NATIONAL, "id": "t2"}])
        self.seen = []
        test = self

        class Answer(socketserver.StreamRequestHandler):
            def handle(self):
                # 地址是 /状态码/位置/怎么中断/进程号/…… / the address is /status/place/how/process/...
                status, place, how, process = self.rfile.readline().decode().split()[1].split("/")[1:5]
                while self.rfile.readline().strip():
                    pass
                test.seen.append((int(status), place.replace("_", " "), how))
                if place == "waiting":
                    os.kill(int(process), getattr(signal, how))
                    self.connection.settimeout(20)
                    with contextlib.suppress(OSError):
                        self.rfile.read()       # 等到对方断开 / until the other side is gone
                    return
                text = json.dumps({"success": True, "data": {"list": [], "total": 0}}).encode()
                self.wfile.write(b"HTTP/1.1 %d X\r\nLocation: /x\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s" % (int(status), len(text), text))
        website = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Answer)
        website.daemon_threads = True
        threading.Thread(target=website.serve_forever, daemon=True).start()
        self.addCleanup(website.server_close)
        self.addCleanup(website.shutdown)
        self.address = f"http://127.0.0.1:{website.server_address[1]}/"

    def start(self, home, status, place, how):
        """
        Run the process. Return its exit code, what it printed and how many requests it sent
        运行这个进程，返回退出码、输出和发了几次请求。
        """
        case = (status, place, how)
        before = self.seen.count(case)
        done = subprocess.run([sys.executable, "-B", "-c", INTERRUPTED_CHILD, place, how, str(home), f"{self.address}{status}/{place.replace(' ', '_')}/{how}/"],
                              cwd=HERE, capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout + done.stderr, self.seen.count(case) - before

    def try_case(self, status, place, how):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder) / "data"
            shutil.copytree(storage.DATA, home)
            code, text, sent = self.start(home, status, place, how)
            file = home / "blocked.json"
            block = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {"resumed_at": "no stop"}
            # 重新启动，网站这时一切正常 / start again, now the website is fine
            again, _, more = self.start(home, 200, "nothing", how)
            return code, text, sent, None if block["resumed_at"] else (block["kind"], block["status"]), again, more

    def run_all(self, cases):
        with ThreadPoolExecutor(6) as pool:
            return zip(cases, pool.map(lambda case: self.try_case(*case), cases))

    def test_after_the_request_was_sent(self):
        cases = [(status, place, how) for status in (401, 403, 429, 302, 200) for how in ("SIGINT", "SIGTERM", "SIGKILL", "error")
                 for place in ("waiting", "status came", "judged", "half written", "written")
                 if not (place == "waiting" and how == "error") and not (status == 200 and "written" in place)]
        for (status, place, how), (code, text, sent, block, again, more) in self.run_all(cases):
            with self.subTest(status=status, place=place, how=how):
                self.assertEqual(sent, 1, text)
                self.assertNotEqual(code, 0)
                known = ("NOT_DATA" if status == 302 else "RESTRICTED", status)
                self.assertEqual(block, known if place == "written" else ("UNFINISHED", None), text)
                self.assertEqual((again, more), (1, 0))     # 用户没说继续，重启后一次都不发 / nothing is sent before the user says go on
                if how == "SIGINT":
                    self.assertIn("python tasks.py resume", text)
                    self.assertNotIn("Traceback", text)

    def test_before_the_request_was_sent(self):
        # 还没发出去：不用停，重启后照常 / nothing was sent: no stop, the next start works as usual
        cases = [(403, "before the note", how) for how in ("SIGINT", "SIGTERM", "SIGKILL")] \
            + [(403, place, how) for place in ("note written", "connecting") for how in ("SIGINT",)] + [(403, "note written", "error")]
        for (status, place, how), (code, text, sent, block, again, more) in self.run_all(cases):
            with self.subTest(place=place, how=how):
                self.assertEqual((sent, block), (0, None), text)
                self.assertGreater(more, 0)
                self.assertNotIn("resume", text)
        # 程序被强行结束时来不及收尾，也没法证明没有发出去，所以宁可停下 / killed on the spot: nobody can prove that nothing was sent, so it is a stop
        cases = [(403, place, how) for place in ("note written", "connecting") for how in ("SIGTERM", "SIGKILL")]
        for (status, place, how), (code, text, sent, block, again, more) in self.run_all(cases):
            with self.subTest(place=place, how=how):
                self.assertEqual((sent, block, more), (0, ("UNFINISHED", None), 0), text)

    def test_after_everything_was_judged(self):
        # 正常的回答已经判断完，停止记录已经删掉 / the good answer was judged and the note is gone
        cases = [(200, "all done", how) for how in ("SIGINT", "SIGTERM", "SIGKILL")]
        for (status, place, how), (code, text, sent, block, again, more) in self.run_all(cases):
            with self.subTest(how=how):
                self.assertEqual((sent, block), (1, None), text)
                self.assertGreater(more, 0)


class TestNotWritable(Entrances):
    """
    The record of a stop cannot be written
    停止记录写不进去。
    """
    def setUp(self):
        super().setUp()
        self.website(reply({}, 403))
        save_catalog([NATIONAL])
        self.home = config.HOME
        self.addCleanup(self.free)

    def free(self):
        self.home.chmod(0o755)
        for path in self.home.iterdir():
            os.chflags(path, 0, follow_symlinks=False)

    def fix_file(self, name):
        """
        Make a file that nobody can change or replace, like chflags uchg
        让这个文件不能修改也不能替换，和 chflags uchg 一样。
        """
        path = self.home / name
        if not path.exists():
            path.write_text(json.dumps({"time": None, "resumed_at": "2026-12-01T01:00:00", "count": 0}), encoding="utf-8")
        os.chflags(path, stat.UF_IMMUTABLE)

    def test_seen_before_the_first_request(self):
        for name in ("blocked.json", "failures.json"):
            with self.subTest(name):
                self.fix_file(name)
                self.nothing_is_sent(lock.NotWritable)
                with self.assertRaisesRegex(lock.NotWritable, "stop record cannot be written"):
                    tasks.run_task(tasks.create_task([NATIONAL]))
                self.free()
                self.request.assert_not_called()

    def test_folder_that_is_read_only(self):
        # 数据在别处，项目的 data/ 只读 / the data is somewhere else and data/ of the project is read only
        with patch.object(storage, "DATA", storage.DATA / "elsewhere"):
            storage.DATA.mkdir()
            save_catalog([NATIONAL])
            for with_lock in (False, True):
                if with_lock:
                    (self.home / "tasks.lock").touch()
                self.home.chmod(0o555)
                task_id = tasks.create_task([NATIONAL])
                self.assertRaises(lock.NotWritable, tasks.run_task, task_id)
                self.assertEqual(self.run_script(["main.py", "--table", "3:t1"]), 1)
                self.home.chmod(0o755)
        self.request.assert_not_called()

    def test_disk_is_full(self):
        with patch.object(lock.os, "fsync", side_effect=OSError(28, "No space left on device")):
            self.nothing_is_sent(lock.NotWritable)
        self.request.assert_not_called()

    def test_after_the_request_was_sent(self):
        # 请求已发出，回答是 403，这时记录写不进去：只发过这一次，之后全部停下，别的进程也一样
        # the request is on its way, the answer is 403 and the record cannot be written: only this one request, everybody stops
        def answer(*args, **more):
            self.fix_file("blocked.json")
            return reply({}, 403)
        self.request.side_effect = answer
        ids = [tasks.create_task([{**NATIONAL, "id": f"t{n}"}], queued=True) for n in range(4)]
        self.assertRaises(Blocked, tasks.run_task, ids[0])
        self.assertIn("Status Code: 403", tasks.get_task(ids[0])["reason"])
        self.assertEqual((lock.read_block()["kind"], lock.read_block()["status"]), ("RESTRICTED", 403))     # 本进程知道真正的原因 / this program knows why
        self.nothing_is_sent()
        self.assertEqual(self.request.call_count, 1)
        # 另开的进程不知道原因，但知道上次请求没有结果 / another process does not know the reason, but it knows that a request has no result
        code = "import config, lock, sys; from pathlib import Path; config.HOME = Path(sys.argv[1]); print(lock.read_block()['kind'])"
        done = subprocess.run([sys.executable, "-B", "-c", code, str(self.home)], cwd=HERE, capture_output=True, text=True)
        self.assertEqual(done.stdout.strip(), "UNFINISHED", done.stderr)
        # 现在还写不进去，说继续也没用 / it cannot be ended while nothing can be written
        self.assertRaises(lock.NotWritable, tasks.main, ["resume"])
        self.free()
        tasks.main(["resume"])
        self.assertIsNone(lock.read_block())

    def test_task_file_is_busy(self):
        # 收到 403 时 tasks.db 被别的程序占用，任务的状态写不进去，停止记录照样写好
        # tasks.db is used by another program when the 403 comes: the task cannot be changed, but the stop is written down
        connect, other = sqlite3.connect, []

        def answer(*args, **more):
            other.append(connect(storage.DATA / "tasks.db", isolation_level=None))
            other[0].execute("BEGIN EXCLUSIVE")
            return reply({}, 403)
        self.request.side_effect = answer
        ids = [tasks.create_task([{**NATIONAL, "id": f"t{n}"}]) for n in range(2)]
        with patch.object(tasks.sqlite3, "connect", lambda path, timeout, **more: connect(path, timeout=0.05, **more)):
            self.assertRaisesRegex(sqlite3.OperationalError, "locked", tasks.run_task, ids[0])
        self.assertIsNone(progress.current.get())
        other[0].close()
        self.assertEqual((lock.read_block()["kind"], lock.read_block()["task_id"]), ("RESTRICTED", ids[0]))
        self.nothing_is_sent()
        self.assertEqual(self.request.call_count, 1)


class TestWaitingLine(FakeService):
    def test_schedule_made_the_same_tables_meanwhile(self):
        # 停下期间，定时计划给同样的表建了任务：继续后只抓一次，原任务写明为什么没有回到队伍
        # a schedule made a task for the same tables during the stop: they are fetched once, and the first task says why it is not in the line
        self.request.side_effect = None
        self.request.return_value = reply({}, 403)
        table = service.find_table("3:t1")
        first = tasks.create_task([table], queued=True)
        self.assertRaises(Blocked, tasks.run_task, first)
        second = tasks.create_task([table], queued=True, source="schedule")
        self.request.side_effect = self.table_answer
        self.asked.clear()
        self.assertTrue(service.resume(service.show_block()["time"])["resumed"])
        service.worker.start()
        self.wait_for(second, FINISHED)
        task = tasks.get_task(first)
        self.assertEqual((task["status"], self.asked), (INTERRUPTED, ["t1", "t1"]))
        self.assertEqual(task["reason"], f"This task is not in the line again: 1 of these tables are already in task {second}, which is not finished")
        # 之后点它自己的继续，直接用已保存的表 / later it can go on by itself and uses the saved table
        service.control(first, "continue")
        self.assertEqual((self.wait_for(first, FINISHED)["good"], len(self.asked)), (1, 2))

    def test_tasks_keep_their_place(self):
        # 网页排了 4 个任务，停止记录写不进去：都不发请求，都还在队伍里，并写明原因；能写以后自己开始
        # four tasks of the web page and the stop cannot be written: nothing is sent, they wait and say why, and start after the repair
        self.request.reset_mock()
        ids = [service.submit(service.make_preview({"tables": [f"3:t{n}"]})["preview_id"]) for n in range(1, 5)]
        path = lock.block_file()
        path.write_text(json.dumps({"time": None, "resumed_at": "2026-12-01T01:00:00"}), encoding="utf-8")
        os.chflags(path, stat.UF_IMMUTABLE)
        self.addCleanup(lambda: path.exists() and os.chflags(path, 0))
        service.worker.start()
        for _ in range(500):
            if tasks.get_task(ids[0])["reason"]:
                break
            service.threading.Event().wait(0.01)
        self.assertIn("the stop record cannot be written", tasks.get_task(ids[0])["reason"])
        self.assertEqual([tasks.get_task(i)["status"] for i in ids], [WAITING] * 4)
        self.request.assert_not_called()
        os.chflags(path, 0)
        service.worker.wake()
        self.assertIsNone(self.wait_for(ids[-1], FINISHED)["reason"])


class TestFailures(FakeRun, Entrances):
    """
    Five tables that failed in a row stop everything, in all tasks and programs together
    连续 5 张表失败就全部停下，所有任务和入口一起算。
    """
    def setUp(self):
        super().setUp()
        self.bad = {f"b{n}" for n in range(30)} | {"t1"}
        save_catalog([NATIONAL])

    def failures(self):
        return lock.read_failures()["count"]

    def test_several_tasks(self):
        # 每个任务 4 张表：第二个任务的第一张就是第 5 张 / four tables in each task: the first one of the second task is the fifth
        ids = [self.make(*(f"b{n + i}" for i in range(4))) for n in range(0, 20, 4)]
        self.assertEqual(tasks.run_task(ids[0]), 4)
        self.assertRaises(Blocked, tasks.run_task, ids[1])
        self.assertEqual((self.state(ids[1])[1], self.failures()), ([FAILED] + [WAITING] * 3, 5))
        self.assertEqual((lock.read_block()["kind"], lock.read_block()["task_id"]), ("FAILURES", ids[1]))
        self.nothing_is_sent()

    def test_reused_tables_between(self):
        # 已保存的表不联网，不能让计数清零 / tables that are already saved are not fetched, so they do not reset the count
        tasks.run_task(self.make(*(f"g{n}" for n in range(12))))
        task_id = self.make(*(x for n in range(12) for x in (f"g{n}", f"b{n}")))
        self.assertRaises(Blocked, tasks.run_task, task_id)
        self.assertEqual(self.state(task_id)[1].count(FAILED), 5)
        self.nothing_is_sent()

    def test_pause_and_continue(self):
        task_id = self.make(*(f"b{n}" for n in range(9)))
        self.at = {8: lambda: tasks.ask_to(task_id, PAUSED)}
        self.assertRaises(tasks.TaskPaused, tasks.run_task, task_id)
        self.assertEqual((self.state(task_id)[1].count(FAILED), self.failures()), (4, 4))
        self.assertRaises(Blocked, tasks.run_task, task_id)
        self.assertEqual((self.state(task_id)[0], self.state(task_id)[1].count(FAILED)), (INTERRUPTED, 5))

    def test_program_is_killed(self):
        # 失败 4 张后另一个进程被强行结束，重启后第 1 张失败就停 / another process dies after four failures, one more is enough
        task_id = self.make(*(f"b{n}" for n in range(9)))
        code = CHILD.replace("client.requests.request = request", """
import json
ok = lambda data: Mock(status_code=200, json=lambda parse_float: {"success": True, "data": data}, content=json.dumps({"success": True, "data": data}).encode())
client.requests.request = lambda method, url, **k: ok({"list": [{"_id": "a", "du": "u1", "du_name": "y"}], "total": 1}) if "params" in k else ok([])
count = lock.count_failure
tasks.count_failure = lambda: die() if count() == 4 else None""")
        done = subprocess.run([sys.executable, "-B", "-c", code, "killed", str(config.HOME), str(task_id)], cwd=HERE, capture_output=True, text=True)
        self.assertEqual((done.returncode, self.failures()), (9, 4), done.stderr)
        self.assertIsNone(lock.read_block())
        self.assertRaises(Blocked, tasks.run_task, task_id)
        self.assertEqual(self.failures(), 5)
        self.assertEqual(self.asked, ["b3 values"])     # b3 的指标清单已保存 / the list of b3 is already saved
        self.nothing_is_sent()

    def test_counted_again_after_the_user_resumes(self):
        for n in (0, 10):
            task_id = self.make(*(f"b{n + i}" for i in range(9)))
            self.assertRaises(Blocked, tasks.run_task, task_id)
            self.assertEqual(self.state(task_id)[1].count(FAILED), 5)
            tasks.main(["resume"])
            self.assertEqual((self.failures(), lock.read_block()), (0, None))

    def test_a_good_table_starts_again(self):
        self.assertEqual(tasks.run_task(self.make("b0", "b1", "b2", "b3", "g1", "b4", "b5", "b6", "b7")), 8)
        self.assertEqual(self.failures(), 4)

    def test_refused_versions_do_not_count(self):
        tasks.run_task(self.make("g1", "g2"))
        tasks.run_task(self.make("b0", "b1", "b2"))
        with patch.object(replacing, "why_not", return_value="1 old cells are missing"):
            self.assertEqual(tasks.run_task(self.make("g1", "g2", refresh=True)), 2)
        self.assertEqual(self.failures(), 3)        # 不加也不清零 / it stays as it is

    def test_with_the_other_entrances(self):
        # fetcher.py 自己抓的表也算 / the table of fetcher.py counts too
        tasks.run_task(self.make("b0", "b1", "b2", "b3"))
        self.request.side_effect = lambda method, url, params=None, **_: indicators("a") if params else ok([])
        self.assertIsInstance(self.run_script(["-m", "fetcher"]), RequestFailed)
        self.assertEqual(lock.read_block()["kind"], "FAILURES")
        self.nothing_is_sent()

    def test_dying_before_the_stop_is_written(self):
        # 第 5 张记下以后马上退出，还没写停止记录：计数本身就算停下 / the count alone is enough, also without blocked.json
        for _ in range(5):
            lock.count_failure()
        self.assertFalse(lock.block_file().exists())
        self.nothing_is_sent()
        tasks.main(["resume"])
        self.assertIsNone(lock.read_block())

    def test_count_cannot_be_written(self):
        # 抓取失败时计数写不进去：马上停，之后也不发 / the count cannot be written: stop at once, and nothing is sent later
        self.at = {8: lambda: os.chflags(lock.failures_file(), stat.UF_IMMUTABLE)}
        self.addCleanup(lambda: os.chflags(lock.failures_file(), 0))
        self.assertRaises(lock.NotWritable, tasks.run_task, self.make(*(f"b{n}" for n in range(9))))
        self.assertEqual(len(self.asked), 8)
        self.nothing_is_sent(lock.NotWritable)


class TestRealAnswers(Entrances):
    """
    Real answers over a real connection to this computer: the content can be cut off, wrongly encoded, empty or never come
    用本机的真实连接回答：正文可以被截断、编码不符、是空的，或者一直不来。
    """
    def setUp(self):
        super().setUp()
        save_catalog([NATIONAL])
        self.status, self.content, self.seen, self.closed = 200, "good", [], []
        test = self

        class Answer(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline().decode()
                length = 0
                while (header := self.rfile.readline().strip().lower()):
                    if header.startswith(b"content-length:"):
                        length = int(header.split(b":")[1])
                self.rfile.read(length)
                test.seen.append(line.split()[1])
                self.wfile.write(test.answer(line.split()[1]))
                self.wfile.flush()
                if test.content in ("headers never end", "never"):
                    threading.Event().wait(0.5)
                if test.content == "slow":
                    self.connection.settimeout(20)
                    test.closed.append(self.rfile.read(1) == b"")       # 等到对方关上连接 / until the other side has closed it
        website = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Answer)
        website.daemon_threads = True
        threading.Thread(target=website.serve_forever, daemon=True).start()
        self.addCleanup(website.server_close)
        self.addCleanup(website.shutdown)
        self.request.side_effect = requests.api.request
        for change in (patch.object(client, "BASE", f"http://127.0.0.1:{website.server_address[1]}/"), patch.object(client, "TIMEOUT", (5, 0.2))):
            change.start()
            self.addCleanup(change.stop)

    # 开头就坏的回答。S 换成状态码 / answers whose beginning is broken, S becomes the status code
    HEADS = {"two lengths": b"HTTP/1.1 S X\r\nContent-Length: 5\r\nContent-Length: 6\r\n\r\nhello",
             "invalid length": b"HTTP/1.1 S X\r\nContent-Length: abc\r\n\r\nhello",
             "many headers": b"HTTP/1.1 S X\r\n" + b"".join(b"X-%d: a\r\n" % n for n in range(150)) + b"\r\n",
             "long header": b"HTTP/1.1 S X\r\nX: " + b"a" * 70000 + b"\r\n\r\n",
             "strange version": b"HTTP/9.9 S X\r\n\r\n",
             "headers never end": b"HTTP/1.1 S X\r\nConte", "no number": b"HTTP/1.1 abc\r\n\r\n", "not http": b"hello\r\n\r\n", "half a line": b"HTTP/1.1 4",
             "nothing": b"", "never": b"", "wrong address": b"HTTP/1.1 S X\r\nLocation: http://[bad\r\nContent-Length: 0\r\n\r\n",
             "broken address": b"HTTP/1.1 S X\r\nLocation: \xff\xfe\x80\r\nContent-Length: 0\r\n\r\n"}

    def answer(self, path):
        if self.content in self.HEADS:
            return self.HEADS[self.content].replace(b" S ", b" %d " % self.status)
        text = b'{"success": true, "data": []}'
        more = b""
        if self.status == 302 and path != "/refused":
            more = b"Location: /refused\r\n"
        if self.content == "wrong code":
            more += b"Content-Encoding: gzip\r\n"
        if self.content == "utf-16":        # 是 JSON，但不能照原文保存成 UTF-8 / JSON, but not in UTF-8
            text = text.decode().encode("utf-16")
        if self.content == "not data":
            text = b"<html>please log in</html>"
        length = {"cut": len(text) + 100, "slow": len(text), "empty": 0}.get(self.content, len(text))
        sent = {"cut": text, "slow": b"", "empty": b""}.get(self.content, text)
        status = 403 if path == "/refused" else self.status
        return b"HTTP/1.1 %d X\r\nConnection: close\r\n%sContent-Length: %d\r\n\r\n%s" % (status, more, length, sent)

    def ask_all(self):
        """命令行一次抓 8 张表，返回输出 / fetch eight tables from the command line, return what it prints"""
        lock.clear_failures()
        lock.block_file().unlink(missing_ok=True)
        self.seen.clear()
        many = [{**NATIONAL, "id": f"t{n}"} for n in range(1, 9)]
        save_catalog(many)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.run_script(["main.py", *[x for t in many for x in ("--table", f"3:{t['id']}")]]), 1)
        return out.getvalue()

    def test_refusal_does_not_need_the_content(self):
        for status in (401, 403, 429):
            for content in ("good", "cut", "wrong code", "empty", "slow", "not data"):
                with self.subTest(status, content=content):
                    self.status, self.content = status, content
                    out = self.ask_all()
                    self.assertEqual(len(self.seen), 1)
                    block = lock.read_block()
                    self.assertEqual((block["kind"], block["status"]), ("RESTRICTED", status))
                    self.assertEqual(lock.read_failures()["count"], 0)
                    self.assertIn(f"The website has restricted access. Status Code: {status}", out)
                    self.assertNotIn("Please check the network", out)
                    lock.unsaved.clear()        # 像重启一样，只剩下文件 / like after a restart, only the files are left
                    self.assertEqual(self.run_script(["main.py", "--table", "3:t2"]), 1)
                    self.assertEqual((len(self.seen), lock.read_block()), (1, block))
            with contextlib.redirect_stdout(io.StringIO()):     # 每种状态码再把全部入口和定时计划试一遍 / all entrances and the schedules, once for each status
                self.nothing_is_sent()
                plan = updates.save_plan(f"p{status}", {"tables": ["3:t1"]})
                with patch.object(updates, "schedule_store") as store:
                    store().get_due_schedules.return_value = [{"schedule_id": "s", "plan_id": plan["plan_id"], "mode": "refresh", "name": "s", "next_run_at": plan["name"]}]
                    updates.run_due()
                for task in tasks.list_tasks(999):
                    with contextlib.suppress(client.StopCrawling, tasks.TaskError):
                        tasks.run_task(task["id"], queued=True)
            self.assertEqual(len(self.seen), 1)
        self.assertEqual(self.closed, [True] * 3)       # 没读的正文，连接也关上了 / the connection is closed although the content was not read

    def stops_at_once(self, kind, status):
        """
        One request, the reason is saved, nothing is counted as a network failure, and nothing is sent after a restart
        只发一次请求，原因存好，不算网络失败，重启以后也不再发。
        """
        out = self.ask_all()
        self.assertEqual(len(self.seen), 1)
        block = lock.read_block()
        self.assertEqual((block["kind"], block["status"], lock.read_failures()["count"]), (kind, status, 0))
        self.assertNotIn("Please check the network", out)
        lock.unsaved.clear()
        self.assertEqual(self.run_script(["main.py", "--table", "3:t2"]), 1)
        self.assertEqual((len(self.seen), lock.read_block()), (1, block))
        return out

    def test_refusal_with_broken_headers(self):
        # 状态码已经读到，响应头坏了或一直不结束：照样是限制访问 / the status code was read, only the headers are broken: it is a refusal
        for status in (401, 403, 429):
            for self.content in ("invalid length", "two lengths", "many headers", "long header", "strange version", "headers never end"):
                with self.subTest(status, content=self.content):
                    self.status = status
                    self.assertIn(f"The website has restricted access. Status Code: {status}", self.stops_at_once("RESTRICTED", status))
            with contextlib.redirect_stdout(io.StringIO()):
                self.nothing_is_sent()
            self.assertEqual(len(self.seen), 1)

    def test_answer_that_cannot_be_understood(self):
        # 不是限制访问的状态码，或没读到状态码：也停下，但不编造状态码 / another status code or none at all: stop too, but never make one up
        for status, contents in ((200, ("invalid length", "two lengths", "many headers", "long header")), (500, ("many headers",)), (None, ("no number", "not http", "half a line"))):
            for self.content in contents:
                with self.subTest(status, content=self.content):
                    self.status = status or 403
                    out = self.stops_at_once("UNREADABLE", status)
                    self.assertIn("The answer of the website cannot be understood, maybe access is restricted", out)
                    self.assertEqual("Status Code" in out, status is not None)
        self.status, self.content = 200, "good"
        with contextlib.redirect_stdout(io.StringIO()):     # 用户说继续以后才再发 / asked again only after the user says go on
            tasks.main(["resume"])
            self.assertEqual(len(self.seen), 1)
            self.run_script(["main.py", "--table", "3:t1"])
        self.assertGreater(len(self.seen), 1)

    def test_network_failures_are_tried_again(self):
        # 没有回答就断线、超时、拒绝连接、查不到地址：照旧重试和计数 / no answer, a timeout, a refused connection, an unknown address: tried again and counted as before
        every, real = config.MAX_FAILS * (1 + len(client.RETRY_WAITS)), requests.api.request
        elsewhere = lambda address: lambda method, url, **more: (self.seen.append(url), real(method, address, **more))[1]
        unknown = requests.ConnectionError(urllib3.exceptions.NameResolutionError("data.stats.gov.cn", None, OSError("not known")))
        for name, status, answer in (("nothing", 200, real), ("never", 200, real), ("headers never end", 200, real),
                                     ("refused", 200, elsewhere("http://127.0.0.1:1/")), ("unknown", 200, lambda *a, **k: (self.seen.append(1), self.fail_with(unknown)))):
            with self.subTest(name):
                self.status, self.content, self.request.side_effect = status, name, answer
                out = self.ask_all()
                self.assertEqual((len(self.seen), lock.read_block()["kind"], lock.read_block()["status"]), (every, "FAILURES", None))
                self.assertIn("Please check the network", out)

    def fail_with(self, error):
        raise error

    def test_go_on_after_a_refusal(self):
        self.status, self.content = 403, "cut"
        self.ask_all()
        self.status, self.content = 200, "good"
        with contextlib.redirect_stdout(io.StringIO()):
            tasks.main(["resume"])
            self.assertEqual(len(self.seen), 1)
            self.run_script(["main.py", "--table", "3:t1"])
        self.assertGreater(len(self.seen), 1)
        self.assertIsNone(lock.read_stop())

    def test_redirect_is_not_followed(self):
        for content in ("good", "cut", "empty", "slow"):
            with self.subTest(content):
                self.status, self.content = 302, content
                self.ask_all()
                self.assertEqual(len(self.seen), 1)
                self.assertNotIn("/refused", self.seen)
                self.assertEqual((lock.read_block()["kind"], lock.read_block()["status"]), ("NOT_DATA", 302))
        # 地址解析不了：原因照实写，不写成“中断” / the address cannot be read: the real reason is saved, not "interrupted"
        for self.status in (301, 302, 307):
            for self.content in ("wrong address", "broken address"):
                with self.subTest(self.status, content=self.content):
                    self.stops_at_once("NOT_DATA", self.status)
        # 正文一直不来：马上停，不等读取超时 / the content never comes: stop at once, without waiting for it
        self.status, self.content = 302, "slow"
        with patch.object(client, "TIMEOUT", (5, 60)):
            begin = time.monotonic()
            self.stops_at_once("NOT_DATA", 302)
            self.assertLess(time.monotonic() - begin, 10)

    def test_other_answers_are_as_before(self):
        # 状态码正常、正文读不完整：算网络失败，会重试，计入连续失败 / a good status with bad content is a network failure: tried again and counted
        for status in (200, 500):
            for content, problem in (("cut", "ChunkedEncodingError"), ("wrong code", "ContentDecodingError"), ("slow", "ConnectionError")):
                if (status, content) == (500, "slow"):
                    continue        # 和 200 一样，只是等得久 / the same as 200, it only takes long
                with self.subTest(status, content=content):
                    self.status, self.content = status, content
                    out = self.ask_all()
                    self.assertEqual(len(self.seen), config.MAX_FAILS * (1 + len(client.RETRY_WAITS)))
                    self.assertEqual((lock.read_block()["kind"], lock.read_block()["status"]), ("FAILURES", None))
                    self.assertIn(f"Catch problem({problem})", out)
        for content in ("not data", "empty", "utf-16"):     # 正文完整但不是 JSON：马上停下 / complete, but not JSON: stop at once
            self.status, self.content = 200, content
            self.ask_all()
            self.assertEqual((len(self.seen), lock.read_block()["kind"], lock.read_block()["status"]), (1, "NOT_DATA", 200))


class TestOneAtATime(Entrances):
    def setUp(self):
        super().setUp()
        save_catalog([NATIONAL])

    def test_every_entrance_waits_for_the_running_task(self):
        # 一个任务正在等回答时，别的入口都不能发请求，换了数据文件夹也一样
        # while a task waits for its answer no other entrance may send anything, also with another data folder
        seen = []

        def answer(*args, **more):
            if not seen:
                seen.append(self.request.call_count)
                token = progress.current.set(None)      # 像另一个程序一样，不属于这个任务 / like another program, not part of this task
                self.nothing_is_sent(lock.Busy)
                progress.current.reset(token)
            return GOOD[0] if "params" in more else GOOD[1]
        self.request.side_effect = answer
        self.assertEqual(tasks.run_task(tasks.create_task([NATIONAL])), 0)
        self.assertEqual((seen, self.request.call_count), ([1], 2))

    def test_refusal_seen_by_fetcher(self):
        # python fetcher.py 自己收到 403，也要记下全部停止 / fetcher.py gets the 403 itself, then everything stops too
        for args in (["fetcher.py"], ["-m", "fetcher"]):
            with self.subTest(args):
                self.request.reset_mock()
                self.website(reply({}, 403))
                self.assertIsInstance(self.run_script(args), Blocked)
                self.assertEqual((self.request.call_count, lock.read_block()["kind"]), (1, "RESTRICTED"))
                self.nothing_is_sent()
                tasks.main(["resume"])


if __name__ == "__main__":
    unittest.main()
