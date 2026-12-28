"""
Test the tasks: pause, go on, stop, crash, retry, log. No request is sent.
测试任务：暂停、继续、停止、意外中断、重试和日志，不联网。
Run: python -m unittest
"""
import contextlib
import io
import sqlite3
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import catalog
import client
import lock
import main
import storage
import tasks
from client import StopCrawling
from tasks import DONE, FAILED, FINISHED, INTERRUPTED, PAUSED, REUSED, RUNNING, STOPPED, WAITING
from test_fetcher import FakeWebsite, indicators, ok, period, save_catalog, value

HERE = Path(__file__).parent


def table(table_id, code="3"):
    return {"id": table_id, "code": code, "path": f"path {code}:{table_id}", "root_id": "r1"}


class FakeRun(FakeWebsite):
    """
    网站按表编号回答：bad 里的表总是失败，每次收到请求时可以做点别的
    The website answers by table id. Tables in bad always fail. at: do something at the n-th request.
    """
    def setUp(self):
        super().setUp()
        self.asked, self.bad, self.at = [], set(), {}
        self.request.side_effect = self.answer
        patch("sys.stdout", io.StringIO()).start()

    def answer(self, method, url, params=None, json=None, **_):
        table_id = params["cid"] if params else json["cid"]
        self.asked.append(table_id + (" list" if params else " values"))
        if len(self.asked) in self.at:
            self.at[len(self.asked)]()
        if params:
            return indicators("a")
        return ok([]) if table_id in self.bad else ok([period(value(catalogid=table_id))])

    def make(self, *ids, **more):
        return tasks.create_task([table(i) for i in ids], **more)

    def state(self, task_id):
        task = tasks.get_task(task_id)
        return task["status"], [t["status"] for t in task["tables"]]


class TestTasks(FakeRun):
    def test_whole_task(self):
        first = self.make("t1", "t2", "t1")         # 重复的表只算一张 / the same table counts once
        self.assertEqual(self.state(first), (WAITING, [WAITING, WAITING]))
        self.assertEqual(tasks.run_task(first), 0)
        task = tasks.get_task(first)
        self.assertEqual(self.state(first), (FINISHED, [DONE, DONE]))
        self.assertEqual((task["requests"], [t["requests"] for t in task["tables"]]), (4, [2, 2]))
        self.assertEqual((task["total"], task["good"], task["left"], task["success_rate"]), (2, 2, 0, 1))
        self.assertTrue(task["started_at"] and task["finished_at"])
        self.assertEqual(task["tables"][0]["version"], storage.list_versions(table("t1"))[0].name)
        self.assertEqual(task["tables"][0]["complete"], "unknown")
        # 第二个任务直接用已有的文件，编号不同 / the second task uses the saved file and has another id
        second = self.make("t1")
        tasks.run_task(second)
        self.assertGreater(second, first)
        self.assertEqual((self.state(second), tasks.get_task(second)["requests"]), ((FINISHED, [REUSED]), 0))
        for task_id in (first, 99):
            self.assertRaises(ValueError, tasks.run_task, task_id)

    def test_pause_and_go_on(self):
        for when in (1, 2, 3):
            with self.subTest(when):
                ids = [f"p{when}", f"q{when}"]
                task_id = self.make(*ids)
                self.asked.clear()
                self.at = {when: lambda: tasks.ask_to(task_id, PAUSED)}
                self.assertRaises(tasks.TaskPaused, tasks.run_task, task_id)
                self.at = {}
                # 正在路上的请求收完并保存，之后不再发 / the request on its way is saved, then nothing more is sent
                self.assertEqual(len(self.asked), when)
                self.assertEqual(self.state(task_id)[0], PAUSED)
                self.assertEqual(tasks.run_task(task_id), 0)
                # 合起来正好每个响应只请求一次 / together every response was asked exactly once
                self.assertEqual(self.asked, [f"{i} {x}" for i in ids for x in ("list", "values")])
                self.assertEqual(self.state(task_id), (FINISHED, [DONE, DONE]))
                self.assertEqual(tasks.get_task(task_id)["requests"], 4)

    def test_pause_while_waiting_for_a_retry(self):
        # 等待重试时暂停，不用等完 10 秒，也不再请求 / pause while waiting before a retry: no more request
        task_id = self.make("t1")
        self.request.side_effect = lambda *a, **k: (tasks.ask_to(task_id, PAUSED), ok(None))[1]
        self.assertRaises(tasks.TaskPaused, tasks.run_task, task_id)
        self.assertEqual((self.request.call_count, self.state(task_id)), (1, (PAUSED, [WAITING])))

    def test_stop(self):
        task_id = self.make("t1", "t2", "t3")
        self.at = {3: lambda: (tasks.ask_to(task_id, STOPPED), tasks.ask_to(task_id, PAUSED))}
        self.assertRaises(tasks.TaskPaused, tasks.run_task, task_id)
        self.assertEqual(self.state(task_id), (STOPPED, [DONE, WAITING, WAITING]))
        # 停止后不能继续，也不能再暂停 / a stopped task cannot go on
        self.assertRaises(ValueError, tasks.run_task, task_id)
        self.assertRaises(ValueError, tasks.ask_to, task_id, PAUSED)
        self.assertEqual(len(self.asked), 3)
        # 还没运行的任务也可以停 / a task that never ran can be stopped too
        other = self.make("t4")
        self.assertEqual(tasks.ask_to(other, STOPPED), STOPPED)
        self.assertRaises(ValueError, tasks.ask_to, 99, STOPPED)

    def test_crash(self):
        # 另一个程序运行到一半被强行结束，重启后能查到日志，并接着抓
        # another program is killed in the middle; after a restart the log is there and the task goes on
        task_id = self.make("t1", "t2")
        code = f"""
import os, sys
sys.path.insert(0, {str(HERE)!r})
from pathlib import Path
from unittest.mock import patch
import config, storage, index, client, tasks, test_tasks
storage.DATA = config.HOME = Path({str(storage.DATA)!r})
class T(test_tasks.FakeRun):
    def runTest(self): pass
t = T(); t.asked, t.bad = [], set(); t.at = {{4: lambda: os._exit(9)}}
with patch("client.requests.request", side_effect=t.answer), patch("progress.time.sleep"):
    tasks.run_task({task_id})
"""
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=HERE)
        self.assertEqual(done.returncode, 9, done.stderr)
        self.assertEqual(self.state(task_id), (RUNNING, [DONE, RUNNING]))
        tasks.recover()
        self.assertEqual(self.state(task_id), (INTERRUPTED, [DONE, WAITING]))
        self.assertIn("path 3:t1", " ".join(x["text"] for x in tasks.get_logs(task_id)))
        # 是在等网站回答时被结束的，不知道有没有被限制，要用户说继续 / it was killed while waiting for the website, so the user has to say go on
        self.assertRaises(client.Blocked, tasks.run_task, task_id)
        tasks.main(["resume"])
        self.assertEqual(tasks.run_task(task_id), 0)
        self.assertEqual(self.asked, ["t2 values"])

    def test_only_one_runs(self):
        first, second = self.make("t1"), self.make("t2")
        errors = []

        def start_second():
            for action in (lambda: tasks.run_task(second), tasks.recover):
                try:
                    action()
                except tasks.Busy as e:
                    errors.append(e)

        def in_between():
            thread = threading.Thread(target=start_second)
            thread.start()
            thread.join()
        self.at = {1: in_between}
        self.assertEqual(tasks.run_task(first), 0)
        self.assertEqual((len(errors), self.asked), (1, ["t1 list", "t1 values"]))
        # 正在运行的任务没有被误认为中断 / the running task was not taken for a crashed one
        self.assertEqual((self.state(first)[0], self.state(second)[0]), (FINISHED, WAITING))

    def test_no_catalog_update_while_a_task_runs(self):
        # 采集时更新目录：马上拒绝，不发请求 / updating the catalog while a task runs is refused, no request
        codes = []

        def update():
            with patch("sys.argv", ["catalog.py", "--update", "3"]):
                codes.append(catalog.main())
        self.at = {1: update}
        self.assertEqual(tasks.run_task(self.make("t1")), 0)
        self.assertEqual((codes, self.asked), ([1], ["t1 list", "t1 values"]))

    def test_blocked_website(self):
        task_id = self.make("t1", "t2")
        self.at = {3: lambda: (_ for _ in ()).throw(StopCrawling("Status Code: 403"))}
        self.assertRaises(StopCrawling, tasks.run_task, task_id)
        task = tasks.get_task(task_id)
        self.assertEqual((self.state(task_id), len(self.asked)), ((INTERRUPTED, [DONE, WAITING]), 3))
        self.assertIn("403", task["reason"])


class TestFailures(FakeRun):
    def test_failed_table_can_be_tried_again_alone(self):
        self.bad = {"t1", "t3"}
        task_id = self.make("t1", "t2", "t3", "t4")
        self.assertEqual(tasks.run_task(task_id), 2)
        task = tasks.get_task(task_id)
        self.assertEqual(self.state(task_id), (FINISHED, [FAILED, DONE, FAILED, DONE]))
        self.assertEqual((task["total"], task["good"], task["failed"], task["success_rate"]), (4, 2, 2, 0.5))
        self.assertIn("Empty response", task["tables"][0]["reason"])
        for names in (["3:t2"], ["3:t1", "3:t9"]):
            self.assertRaises(ValueError, tasks.retry_failed, task_id, names)
        # 只重跑 t1，指标清单已存好，只请求数值 / only t1, and only its values
        self.bad = {"t3"}
        self.asked.clear()
        self.assertEqual(tasks.retry_failed(task_id, ["3:t1"]), 1)
        self.assertEqual(tasks.run_task(task_id), 1)
        self.assertEqual(self.asked, ["t1 values"])
        task = tasks.get_task(task_id)
        # 重试不重复计表 / a retry is not another table
        self.assertEqual((task["total"], task["good"], task["failed"], task["success_rate"]), (4, 3, 1, 0.75))
        self.assertEqual([t["tries"] for t in task["tables"]], [2, 1, 1, 1])
        self.bad = set()
        self.assertEqual((tasks.retry_failed(task_id), tasks.run_task(task_id)), (1, 0))
        self.assertRaises(ValueError, tasks.retry_failed, task_id)

    def test_bad_table_does_not_block_the_others(self):
        # 每次只抓 1 张，t1 总是失败：下次轮到 t2、t3 / one table each time and t1 always fails: t2 and t3 still get their turn
        self.bad = {"t1"}
        tables = [table(i) for i in ("t1", "t2", "t3")]
        chosen = []
        for _ in range(4):
            found = main.find_unfinished(tables, 1, lambda doc: True)
            chosen += [t["id"] for t in found]
            main.run_tables(found)
        self.assertEqual(chosen, ["t1", "t2", "t3", "t1"])
        # 上次成功了就不再排后面 / after a success it is not at the end any more
        self.bad = set()
        main.run_tables([table("t1")])
        self.assertEqual(tasks.failed_before(), set())

    def test_temporary_errors_are_in_the_log(self):
        task_id = self.make("t1")
        self.request.side_effect = [ok(None)] * 4
        self.assertEqual(tasks.run_task(task_id), 1)
        lines = [x for x in tasks.get_logs(task_id) if x["table_id"] == "t1"]
        self.assertEqual(sum("Catch problem(Response has no data)" in x["text"] for x in lines), 3)
        self.assertEqual(tasks.get_task(task_id)["tables"][0]["requests"], 4)
        # 只取新的几行 / only the newer lines
        self.assertEqual(tasks.get_logs(task_id, after=lines[-2]["id"])[0], lines[-1])

    def test_next_step_does_not_change_the_result_of_fetching(self):
        task_id = self.make("t1", "t2")
        steps = iter([False, True, True])
        self.assertEqual(tasks.run_task(task_id, lambda doc: next(steps)), 1)
        task = tasks.get_task(task_id)
        self.assertEqual([(t["status"], t["next_step"]) for t in task["tables"]], [(DONE, FAILED), (DONE, DONE)])
        self.assertEqual((task["good"], task["failed"], task["success_rate"]), (1, 1, 0.5))        # 后续步骤失败也算失败 / this table is not good
        # 重做后续步骤时不联网 / doing it again sends no request
        self.asked.clear()
        tasks.retry_failed(task_id)
        self.assertEqual((tasks.run_task(task_id, lambda doc: next(steps)), self.asked), (0, []))


    def test_retry_with_an_empty_list(self):
        self.bad = {"t1"}
        task_id = self.make("t1")
        tasks.run_task(task_id)
        self.assertRaises(ValueError, tasks.retry_failed, task_id, [])
        self.assertEqual(self.state(task_id), (FINISHED, [FAILED]))

    def test_stopped_just_before_the_retry(self):
        # 查看之后、放回之前，任务刚好被停止：不能重试 / the task is stopped between looking and putting back
        self.bad = {"t1"}
        task_id = self.make("t1", "t2")
        tasks.run_task(task_id)
        old = tasks.get_task(task_id)
        tasks.change("tasks", {"status": STOPPED}, "id = ?", task_id)
        with patch.object(tasks, "get_task", return_value=old):
            self.assertRaises(tasks.TaskError, tasks.retry_failed, task_id)
        self.assertEqual(self.state(task_id), (STOPPED, [FAILED, DONE]))

    def test_only_the_next_step_again(self):
        # 强制刷新的任务，只有后续步骤失败：重试时不再抓一次 / refresh, but only the next step failed: not fetched again
        for answer in (False, StopCrawling("x")):
            with self.subTest(answer):
                task_id = self.make("t1", refresh=True)
                with contextlib.suppress(StopCrawling), patch.object(tasks, "check_saved", wraps=tasks.check_saved):
                    tasks.run_task(task_id, Mock(side_effect=[answer]))
                task = tasks.get_task(task_id)
                self.asked.clear()
                if task["status"] == FINISHED:
                    tasks.retry_failed(task_id)
                else:
                    self.assertEqual((task["status"], task["tables"][0]["next_step"]), (INTERRUPTED, None))
                step = Mock(return_value=True)
                self.assertEqual((tasks.run_task(task_id, step), self.asked, step.call_count), (0, [], 1))
                row = tasks.get_task(task_id)["tables"][0]
                self.assertEqual((row["next_step"], row["status"]), (DONE, DONE))      # 仍算抓取的，不是复用 / still fetched, not reused

    def test_pause_is_stronger_than_too_many_failures(self):
        self.bad = {f"t{i}" for i in range(9)}
        task_id = self.make(*sorted(self.bad))
        self.at = {tasks.MAX_FAILS * 2: lambda: tasks.ask_to(task_id, PAUSED)}
        self.assertRaises(tasks.TaskPaused, tasks.run_task, task_id)
        self.assertEqual(self.state(task_id)[0], PAUSED)
        # 第 5 张照样算数：全部停下，下一个任务不能照跑 / the fifth failure still counts: everything stops, also the next task
        sent = len(self.asked)
        self.assertRaises(client.Blocked, tasks.run_task, self.make("x1"))
        self.assertEqual((len(self.asked), lock.read_block()["kind"]), (sent, "FAILURES"))
        tasks.main(["resume"])
        self.assertEqual((self.state(task_id)[0], tasks.run_task(self.make("x1"))), (PAUSED, 0))

    def test_too_many_failures_stop_everything(self):
        # 连续 5 张失败和访问受限一样：全部停下，等用户说继续 / five failures in a row stop everything, like a refusal
        self.bad = {f"t{i}" for i in range(9)}
        task_id = self.make(*sorted(self.bad))
        self.assertRaises(client.Blocked, tasks.run_task, task_id)
        sent = len(self.asked)
        self.assertRaises(client.Blocked, tasks.run_task, self.make("x1"))
        self.assertEqual((len(self.asked), lock.read_block()["kind"]), (sent, "FAILURES"))
        tasks.main(["resume"])
        self.assertEqual(tasks.run_task(self.make("x1")), 0)

    def test_too_many_requests_stop_only_this_task(self):
        with patch.object(client, "MAX_REQUESTS", 1):
            self.assertRaises(StopCrawling, tasks.run_task, self.make("t1"))
        self.assertIsNone(lock.read_block())
        self.assertEqual(tasks.run_task(self.make("t2")), 0)

    def test_another_data_folder_does_not_end_the_stop(self):
        self.at = {1: lambda: (_ for _ in ()).throw(client.Blocked("Status Code: 429", "RESTRICTED", 429))}
        self.assertRaises(client.Blocked, tasks.run_task, self.make("t1", queued=True))
        with patch.object(storage, "DATA", storage.DATA / "elsewhere"):
            other = self.make("t2", queued=True)       # 编号也是 1，但是另一个任务 / also number 1, but another task
            tasks.ask_to(other, PAUSED)
            self.assertRaises(client.Blocked, tasks.run_task, other)
            self.assertEqual(len(self.asked), 1)
            tasks.main(["resume"])
            self.assertEqual(tasks.get_task(other)["status"], PAUSED)
            self.assertEqual(tasks.run_task(other), 0)


class TestStart(FakeRun):
    def test_paused_a_moment_before_the_start(self):
        for wanted in (PAUSED, STOPPED):
            task_id = self.make("t1", queued=True)
            tasks.ask_to(task_id, wanted)
            self.assertRaises(tasks.TaskError, tasks.run_task, task_id, queued=True)
            self.assertEqual((self.state(task_id), self.asked), ((wanted, [WAITING]), []))

    def test_file_from_before_the_new_columns(self):
        with contextlib.closing(sqlite3.connect(storage.DATA / "tasks.db")) as conn, conn:
            conn.execute("CREATE TABLE tasks (" + tasks.TABLES["tasks"].replace("name TEXT", "x TEXT") + ")")
            conn.execute("CREATE TABLE task_logs (" + tasks.TABLES["task_logs"].replace("level TEXT DEFAULT 'INFO'", "x TEXT") + ")")
            conn.execute("INSERT INTO task_logs (task_id, text) VALUES (1, 'old')")
        task_id = self.make("t1", name="方案")
        self.assertEqual((task_id, tasks.get_task(1)["name"], tasks.get_logs(1)[0]["level"]), (1, "方案", "INFO"))

    def test_log_file(self):
        self.bad = {"t1"}
        for level, wanted in (("DEBUG", {"DEBUG", "INFO", "ERROR"}), ("ERROR", {"ERROR"}), (None, set())):
            with self.subTest(level), patch.dict(tasks.log_settings, to_file=level is not None, level=level or "INFO"):
                task_id = self.make("t1", "t2")
                tasks.run_task(task_id)
                path = storage.DATA / "logs" / f"task_{task_id}.log"
                lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
                self.assertEqual({line.split()[1] for line in lines}, wanted)
                # 任务里的日志不受影响，也没有 DEBUG / the log inside the task is always the same
                self.assertEqual({x["level"] for x in tasks.get_logs(task_id)}, {"INFO", "ERROR"})
                if level == "DEBUG":
                    self.assertTrue(any("3:t1 Request: " in line for line in lines))


class TestCommand(FakeRun):
    def run_tasks(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            return tasks.main(args), out.getvalue()

    def run_main(self, *args):
        save_catalog([table("t1"), table("t2")])
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out), patch("sys.argv", ["main.py", *args]):
            try:
                return main.main(), out.getvalue()
            except SystemExit as e:
                return e.code, out.getvalue()

    def test_look_and_control(self):
        self.bad = {"t1"}
        self.assertEqual(self.run_main("--table", "t1", "t2")[0], 1)
        code, text = self.run_tasks()
        self.assertEqual(code, 0)
        self.assertIn("2 tables: 1 good, 1 failed, 0 left, 50% of the handled tables are good", text)
        code, text = self.run_tasks("1")
        self.assertIn("Empty response", text)
        self.assertIn("[2/2] path 3:t2", text)
        for args in (("x",), ("9",), ("pause", "9"), ("jump", "1"), ("pause", "1"), ("pause", "stop", "1")):
            self.assertEqual(self.run_tasks(*args)[0], 2, args)
        task_id = self.make("t1")
        self.assertIn(PAUSED, self.run_tasks("pause", str(task_id))[1])
        self.bad = set()
        self.assertEqual(self.run_main("--continue", str(task_id))[0], 0)
        self.assertEqual(self.run_main("--retry", "1")[0], 0)
        self.assertEqual(self.state(1), (FINISHED, [REUSED, DONE]))

    def test_wrong_arguments(self):
        self.make("t1")
        for args in (("--continue", "9"), ("--retry", "9"), ("--retry", "1"), ("--continue", "1", "--table", "t1"), ("1", "--retry", "1"),
                     ("--continue", "1", "--retry", "1"), ("--continue", "1", "--import"), ("--retry", "1", "--refresh"), ("--continue", "0")):
            with self.subTest(args):
                self.assertEqual(self.run_main(*args)[0], 2)
        self.assertEqual(self.asked, [])

    def test_limit_is_for_one_run(self):
        client.request_count = 999999       # 上一次运行留下的 / left from the run before
        self.assertEqual(tasks.run_task(self.make("t1")), 0)


if __name__ == "__main__":
    unittest.main()
