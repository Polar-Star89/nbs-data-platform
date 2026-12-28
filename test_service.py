"""
Test the shared backend and the local web server. No request is sent to the website.
测试共用后端和本地网页服务，不访问统计局网站。
Run: python -m unittest
"""
import contextlib
import http.client
import io
import json
import shutil
import threading
import time
import unittest
from unittest.mock import patch

import catalog
import index
import lock
import main
import server
import service
import storage
import tasks
from client import Blocked
from service import FILL, REFRESH, ServiceError
from tasks import DONE, FAILED, FINISHED, PAUSED, STOPPED, WAITING
from test_catalog import FakeCatalog, folder, leaf
from test_fetcher import forget, ok, reply, save_catalog
from test_storage import INDICATORS, values


class FakeService(FakeCatalog):
    """
    一个有目录、有表的小网站。目录：根下有 f1（t1、t2、子文件夹 f2（t2、t3）），f9 没有打开，还有 t4
    A small website with a catalog and tables. t2 is in two folders. f9 is not opened.
    """
    def setUp(self):
        super().setUp()
        self.site = {"": [folder("root", "年度数据")],
                     "root": [folder("f1", "人口"), folder("f9", "工业"), leaf("t4", "表四")],
                     "f1": [leaf("t1", "表一"), leaf("t2", "表二"), folder("f2", "分类")],
                     "f2": [leaf("t3", "表三"), leaf("t2", "表二")]}
        save_catalog([{"id": "t1", "code": "4", "path": "分省 / 表一", "root_id": "r4", "explain": None}])
        storage.save_tree(catalog.crawl_tree("3"))
        self.asked, self.bad, self.hold = [], set(), None
        self.request.side_effect = self.table_answer
        service.previews.clear()
        service.worker = service.Worker()
        self.addCleanup(service.worker.close)

    def table_answer(self, method, url, params=None, json=None, **_):
        table_id = params["cid"] if params else json["cid"]
        self.asked.append(table_id)
        if self.hold:
            self.hold.wait(10)
        if params:
            return ok({"list": INDICATORS[:1], "total": 1})
        return ok([]) if table_id in self.bad else ok(values({"code": "3", "id": table_id}, "a", {"2025YY": "1"}))

    def wait_for(self, task_id, *status):
        for _ in range(1000):
            task = tasks.get_task(task_id)
            if task["status"] in status:
                return task
            threading.Event().wait(0.01)
        self.fail(f"task is {task['status']}")

    def wrong(self, code, function, *args, **more):
        with self.assertRaises(ServiceError) as e:
            function(*args, **more)
        self.assertEqual(e.exception.code, code)
        return e.exception.field


class TestSelection(FakeService):
    def keys(self, **selection):
        return [f"{t['code']}:{t['id']}" for t in service.resolve(selection)]

    def test_databases_folders_and_tables(self):
        everything = ["3:t1", "3:t2", "3:t3", "3:t4"]
        self.assertEqual(self.keys(databases=["3"]), everything)
        self.assertEqual(self.keys(folders=["3:root"]), everything)
        self.assertEqual(self.keys(folders=["3:f1"]), everything[:3])
        # t2 在两个文件夹里，重叠选择只算一次 / t2 is in two folders and is counted once
        self.assertEqual(set(self.keys(folders=["3:f2"], tables=["3:t2", "3:t2"])), {"3:t2", "3:t3"})
        self.assertEqual(self.keys(tables=["4:t1", "3:t1"], databases=["4"]), ["3:t1", "4:t1"])

    def test_same_tables_from_every_entrance(self):
        for args, selection in ((["--database", "3"], {"databases": ["3"]}), (["--folder", "3:f2"], {"folders": ["3:f2"]}),
                                (["--table", "t3", "3:t1"], {"tables": ["3:t1", "3:t3"]}),
                                (["--table", "4:t1", "--folder", "3:f1"], {"tables": ["4:t1"], "folders": ["3:f1"]})):
            with self.subTest(args), patch("main.run_task", return_value=0), patch("sys.argv", ["main.py", *args]):
                self.assertEqual(main.main(), 0)
                task = tasks.list_tasks(1)[0]
                rows = tasks.get_task(task["id"])["tables"]
                wanted = service.make_preview(selection)
                self.assertEqual([f"{t['source']}:{t['table_id']}" for t in rows], [t["key"] for t in wanted["tables"]])

    def test_wrong_selections(self):
        for code, field, selection in (
                ("WRONG_TYPE", "selection", None), ("WRONG_TYPE", "selection", ["3"]), ("WRONG_TYPE", "tables", {"tables": "3:t1"}),
                ("WRONG_TYPE", "tables", {"tables": [1]}), ("EMPTY_SELECTION", "selection", {}), ("EMPTY_SELECTION", "selection", {"tables": []}),
                ("UNKNOWN_DATABASE", "databases", {"databases": ["9"]}), ("UNKNOWN_FOLDER", "folders", {"folders": ["3:x"]}),
                ("UNKNOWN_FOLDER", "folders", {"folders": ["3:t1"]}), ("UNKNOWN_TABLE", "tables", {"tables": ["3:t1", "3:x"]}),
                ("UNKNOWN_TABLE", "tables", {"tables": ["t1"]}), ("FOLDER_NOT_OPENED", "folders", {"folders": ["3:f9"]}),
                ("EMPTY_SELECTION", "selection", {"databases": ["1"]}),
                ("UNKNOWN_FIELD", "periods", {"tables": ["3:t1"], "periods": ["2025"]}),
                ("UNKNOWN_FIELD", "areas", {"tables": ["3:t1"], "areas": ["110000000000"]}),
                ("UNKNOWN_FIELD", "indicators", {"tables": ["3:t1"], "indicators": ["a"]})):
            with self.subTest(selection=selection):
                self.assertEqual(self.wrong(code, service.resolve, selection), field)
        self.wrong("UNKNOWN_MODE", service.preflight, {"databases": ["3"]}, "x")


class TestSubmit(FakeService):
    def test_preflight(self):
        def numbers(mode=FILL):
            p = service.preflight({"databases": ["3"]}, mode)
            self.assertEqual(p["reusable"] + p["network"] + p["unknown"], p["total"])
            return p["reusable"], p["network"], p["unknown"]
        self.asked.clear()
        self.assertEqual(numbers(), (0, 4, 0))
        self.assertEqual((self.asked, tasks.list_tasks()), ([], []))
        t1, t2 = service.resolve({"tables": ["3:t1", "3:t2"]})
        with patch.object(index, "check_version", return_value={"status": "complete", "reasons": []}):
            tasks.get_doc(t1)
        tasks.get_doc(t2)
        # t2 有好文件，但证明不了完整 / t2 has a good file, but nobody can prove that it is complete
        self.assertEqual(numbers(), (1, 2, 1))
        self.assertEqual(numbers(REFRESH), (0, 4, 0))
        # 没有动过的文件不重新读，动过的重新检查 / unchanged files are not read again, changed files are
        with patch.object(storage, "read_batches", side_effect=AssertionError), patch.object(service, "resolve", return_value=[t1, t2]):
            self.assertEqual(numbers(), (1, 0, 1))
        (storage.list_versions(t1)[0] / "001.json.gz").write_bytes(b"broken")
        # 正在用的版本读不出：不会去请求 / the version in use cannot be read: nothing will be asked
        self.assertEqual(numbers(), (0, 2, 2))

    def test_submit_returns_at_once_and_only_once(self):
        self.hold = threading.Event()
        service.worker.start()
        preview = service.make_preview({"folders": ["3:f2"]})
        ids = set()
        threads = [threading.Thread(target=lambda: ids.add(service.submit(preview["preview_id"]))) for _ in range(8)]
        start = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 网站还没回答，提交、查询都已返回 / the website has not answered yet, but everything returns
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual((len(ids), len(tasks.list_tasks())), (1, 1))
        task_id = ids.pop()
        self.wait_for(task_id, tasks.RUNNING)
        self.assertEqual(service.get_task(task_id)["left"], 2)
        # 同时提交的第二个任务要排队 / a second task has to wait
        second = service.submit(service.make_preview({"tables": ["3:t1"]})["preview_id"])
        self.assertNotEqual(second, task_id)
        self.assertEqual(tasks.get_task(second)["status"], WAITING)
        self.hold.set()
        self.assertEqual(self.wait_for(task_id, FINISHED)["good"], 2)
        self.wait_for(second, FINISHED)
        self.assertEqual(self.asked[-2:], ["t1", "t1"])
        # 做完以后再确认同一个预检，还是同一个任务 / the same preview still gives the same task
        self.assertEqual(service.submit(preview["preview_id"]), task_id)

    def test_what_must_be_confirmed(self):
        self.wrong("UNKNOWN_PREVIEW", service.submit, "x")
        preview = service.make_preview({"tables": ["3:t1"]}, REFRESH)
        for answer in (False, None, "yes", 1):
            self.wrong("CONFIRM_REFRESH", service.submit, preview["preview_id"], answer)
        self.assertEqual(tasks.list_tasks(), [])
        self.assertEqual(tasks.get_task(service.submit(preview["preview_id"], True))["refresh"], 1)

    def test_changed_catalog_needs_a_new_preview(self):
        preview = service.make_preview({"folders": ["3:f2"]})
        self.site["f2"].append(leaf("t5", "表五"))
        self.request.side_effect = self.answer
        storage.save_tree(catalog.crawl_tree("3"))
        self.wrong("PREVIEW_OUTDATED", service.submit, preview["preview_id"])
        self.assertEqual(tasks.list_tasks(), [])


    def test_changed_files_need_a_new_preview(self):
        # 预检说可以复用，确认之前文件被删或损坏：旧预检失效，不建任务，不发请求 / the file is gone or broken before it is confirmed
        service.worker.start()
        for change in ("gone", "damaged", "saved"):
            with self.subTest(change):
                table = service.find_table("3:t1")
                forget(table)
                if change != "saved":
                    self.wait_for(service.submit(service.make_preview({"tables": ["3:t1"]})["preview_id"]), FINISHED)
                preview, count = service.make_preview({"tables": ["3:t1", "3:t2"]}), len(tasks.list_tasks(99))
                self.assertEqual(preview["network"], 2 if change == "saved" else 1)
                if change == "gone":        # 读不出正在用的版本，也算和预检时不同 / the version in use cannot be read: not the same as in the preview either
                    shutil.rmtree(storage.table_folder(table))
                elif change == "damaged":
                    storage.batch_file(storage.list_versions(table)[0], 1).write_bytes(b"x")
                else:       # 反过来：预检说要联网，别的任务已经抓好了 / the other way round: another task has fetched it meanwhile
                    self.wait_for(tasks.create_task([table], queued=True), FINISHED)
                    count += 1
                asked = len(self.asked)
                self.assertEqual(self.wrong("PREVIEW_OUTDATED", service.submit, preview["preview_id"]), "preview_id")
                self.assertEqual((len(tasks.list_tasks(99)), len(self.asked)), (count, asked))

    def test_refresh_after_a_file_is_gone(self):
        # 强制刷新：预检以后只有 version.json.gz 被删或损坏，也要重新预检，不建任务，不发请求
        # refresh: only version.json.gz is gone or damaged after the preview. Look again, no task and no request
        service.worker.start()
        table = service.find_table("3:t1")
        for change in ("gone", "damaged", "new version"):
            with self.subTest(change):
                forget(table)
                self.wait_for(service.submit(service.make_preview({"tables": ["3:t1"]})["preview_id"]), FINISHED)
                preview = service.make_preview({"tables": ["3:t1"]}, REFRESH)
                last = storage.list_versions(table)[0] / storage.LAST_FILE
                if change == "gone":
                    last.unlink()
                elif change == "damaged":
                    last.write_bytes(b"x")
                else:       # 别的任务已经抓了一个新版本 / another task has fetched a newer version
                    self.wait_for(tasks.create_task([table], True, queued=True), FINISHED)
                count, asked = len(tasks.list_tasks(99)), len(self.asked)
                self.wrong("PREVIEW_OUTDATED", service.submit, preview["preview_id"], True)
                self.assertEqual((len(tasks.list_tasks(99)), len(self.asked)), (count, asked))
                # 重新预检看到的就是现在的样子，可以确认 / a new preview shows what is there now, and it can be confirmed
                self.wait_for(service.submit(service.make_preview({"tables": ["3:t1"]}, REFRESH)["preview_id"], True), FINISHED)
                self.assertGreater(len(self.asked), asked)

    def test_confirmed_again_after_the_task_is_done(self):
        # 任务做完以后，表的情况当然变了；重复确认仍然是同一个任务 / after the task the files have changed, but it is still the same task
        service.worker.start()
        preview = service.make_preview({"tables": ["3:t1"]})["preview_id"]
        task_id = service.submit(preview)
        self.wait_for(task_id, FINISHED)
        self.assertEqual((service.submit(preview), len(tasks.list_tasks())), (task_id, 1))


class TestControl(FakeService):
    def submit(self, *keys):
        return service.submit(service.make_preview({"tables": list(keys)})["preview_id"])

    def test_pause_continue_retry_stop(self):
        self.hold, self.bad = threading.Event(), {"t1"}
        service.worker.start()
        task_id = self.submit("3:t1", "3:t3")
        self.wait_for(task_id, tasks.RUNNING)
        while not self.asked:
            time.sleep(0.01)
        service.control(task_id, "pause")
        self.hold.set()
        self.wait_for(task_id, PAUSED)
        self.assertEqual(self.asked, ["t1"])
        service.control(task_id, "continue")
        task = self.wait_for(task_id, FINISHED)
        self.assertEqual([t["status"] for t in task["tables"]], [FAILED, DONE])
        self.bad = set()
        self.wrong("NOT_FAILED", service.control, task_id, "retry", ["3:t3"])
        service.control(task_id, "retry", ["3:t1"])
        for _ in range(1000):
            if tasks.get_task(task_id)["good"] == 2:
                break
            time.sleep(0.01)
        self.assertEqual(self.wait_for(task_id, FINISHED)["good"], 2)
        for action, code in (("continue", "WRONG_STATUS"), ("pause", "WRONG_STATUS"), ("stop", "WRONG_STATUS"), ("retry", "NOT_FAILED"),
                             ("jump", "UNKNOWN_ACTION")):
            self.wrong(code, service.control, task_id, action)
        self.wrong("UNKNOWN_TASK", service.control, 99, "pause")
        self.wrong("UNKNOWN_TASK", service.get_task, 99)

    def test_waiting_task_can_be_stopped(self):
        task_id = self.submit("3:t1")
        self.assertEqual(service.control(task_id, "stop")["status"], STOPPED)
        service.worker.start()
        service.worker.close()
        self.assertEqual((self.asked, tasks.get_task(task_id)["status"]), ([], STOPPED))

    def test_stopped_task_stays_stopped(self):
        # 停止以后不能用重试让它又跑起来，没抓的 t3 也不能被抓 / a retry must not start a stopped task again
        self.bad = {"t1"}
        task_id = tasks.create_task(service.resolve({"tables": ["3:t1", "3:t3"]}))
        with contextlib.redirect_stdout(io.StringIO()), patch.object(tasks.Run, "check", side_effect=[None] * 12 + [tasks.TaskPaused(STOPPED)] * 99):
            self.assertRaises(tasks.TaskPaused, tasks.run_task, task_id)
        before = [t["status"] for t in tasks.get_task(task_id)["tables"]]
        self.assertIn(WAITING, before)
        self.wrong("WRONG_STATUS", service.control, task_id, "retry")
        self.wrong("WRONG_STATUS", service.make_preview, None, retry=task_id)
        self.assertEqual((tasks.get_task(task_id)["status"], service.get_task(task_id)["counts"][STOPPED]), (STOPPED, before.count(WAITING)))

    def test_import_is_not_lost(self):
        # 带入库的任务在网页上接着运行会少做入库，必须拒绝 / going on here would skip the import, so it is refused
        self.bad = {"t1"}
        task_id = tasks.create_task(service.resolve({"tables": ["3:t1"]}), also_import=True)
        self.wrong("COMMAND_LINE_ONLY", service.control, task_id, "continue")
        with contextlib.redirect_stdout(io.StringIO()):
            tasks.run_task(task_id, lambda doc: True)
        self.wrong("COMMAND_LINE_ONLY", service.control, task_id, "retry")
        self.wrong("COMMAND_LINE_ONLY", service.make_preview, None, retry=task_id)
        self.assertEqual(tasks.get_task(task_id)["status"], FINISHED)

    def test_same_table_only_in_one_task(self):
        first = self.submit("3:t1", "3:t2")
        for mode in (FILL, REFRESH):
            preview = service.make_preview({"tables": ["3:t2", "3:t3"]}, mode)
            self.wrong("ALREADY_ACTIVE", service.submit, preview["preview_id"], True)
        self.assertEqual(len(tasks.list_tasks()), 1)
        # 暂停的任务不占用它的表；另一个任务开始后，它要等 / a paused task does not keep its tables, but then it has to wait
        service.control(first, "pause")
        second = self.submit("3:t2")
        self.wrong("ALREADY_ACTIVE", service.control, first, "continue")
        service.control(second, "stop")
        self.assertEqual(service.control(first, "continue")["status"], WAITING)

    def test_retry_needs_a_preview_too(self):
        self.bad = {"t1", "t3"}
        service.worker.start()
        task_id = self.submit("3:t1", "3:t2", "3:t3")
        self.wait_for(task_id, FINISHED)
        self.assertEqual(service.get_task(task_id)["counts"], {"waiting": 0, "running": 0, "done": 1, "reused": 0, "failed": 2, "stopped": 0})
        self.wrong("NOT_FAILED", service.make_preview, {"tables": ["3:t2"]}, retry=task_id)
        preview = service.make_preview(None, retry=task_id)
        self.assertEqual([t["key"] for t in preview["tables"]], ["3:t1", "3:t3"])
        self.bad, asked = set(), len(self.asked)
        # 连续确认几次，还是原来的任务，只重试一次 / confirmed several times: the same task, tried again once
        self.assertEqual({service.submit(preview["preview_id"]) for _ in range(3)}, {task_id})
        for _ in range(1000):
            if tasks.get_task(task_id)["good"] == 3:
                break
            time.sleep(0.01)
        self.assertEqual(self.wait_for(task_id, FINISHED)["good"], 3)
        self.assertEqual((sorted(set(self.asked[asked:])), len(tasks.list_tasks())), (["t1", "t3"], 1))

    def test_close_pauses_the_task(self):
        # 关掉网页服务：正在运行的任务暂停，下次能继续 / closing the server pauses the task
        self.hold = threading.Event()
        service.worker.start()
        task_id = self.submit("3:t1", "3:t3")
        while not self.asked:
            time.sleep(0.01)
        threading.Timer(0.1, self.hold.set).start()
        service.worker.close()
        self.assertEqual((tasks.get_task(task_id)["status"], len(self.asked)), (PAUSED, 1))

    def test_waits_for_the_command_line(self):
        # 命令行正在采集：网页的任务等着，不发请求 / the command line is fetching: the web task waits
        with lock.only_one():
            service.worker.start()
            task_id = self.submit("3:t1")
            time.sleep(0.8)
            self.assertEqual((tasks.get_task(task_id)["status"], self.asked), (WAITING, []))
        service.worker.wake()
        self.wait_for(task_id, FINISHED)


class TestBlocked(FakeService):
    """
    The website refuses us: nothing more may be sent by any task until the user says go on
    网站限制访问以后，任何任务都不能再发请求，直到用户明确说继续。
    """
    KEYS = ("3:t1", "3:t2", "3:t3", "3:t4")

    def setUp(self):
        super().setUp()
        self.refuse = None      # 不是 None 时，网站总是这样回答 / if it is set, the website always answers this
        self.request.side_effect = lambda *a, **k: self.table_answer(*a, **k) if self.refuse is None else self.refused(k)

    def refused(self, request):
        self.asked.append((request.get("params") or request.get("json"))["cid"])
        return self.refuse

    def submit(self, key):
        return service.submit(service.make_preview({"tables": [key]})["preview_id"])

    def wait_until_stopped(self):
        for _ in range(1000):
            if service.show_block():
                break
            threading.Event().wait(0.01)       # time.sleep 在测试里是假的 / time.sleep is fake in the tests
        self.rest()

    def rest(self):
        # 多叫醒后台几次，给它机会犯错 / wake the worker a few times, so it has the chance to do something wrong
        for _ in range(5):
            service.worker.wake()
            threading.Event().wait(0.05)

    def states(self):
        return [t["status"] for t in reversed(tasks.list_tasks())]

    def check_one_request(self, answer, kind):
        self.refuse = answer
        ids = [self.submit(key) for key in self.KEYS]
        service.worker.start()
        self.wait_until_stopped()
        # 只发了 1 次；其余任务还在排队，没有记成失败 / one request, the others still wait and did not fail
        self.assertEqual((self.asked, self.states()), (["t1"], [tasks.INTERRUPTED, WAITING, WAITING, WAITING]))
        self.assertEqual([tasks.get_task(i)["failed"] for i in ids], [0] * 4)
        block = service.show_block()
        self.assertEqual((block["kind"], block["status"], block["waiting"], block["task_id"]), (kind, answer.status_code, 3, ids[0]))
        # 明确继续以后全部做完 / after the user says go on, all of them are finished
        self.refuse = None
        self.assertEqual(service.resume(block["time"]), {"resumed": True})
        for i in ids:
            self.assertEqual(self.wait_for(i, FINISHED)["good"], 1)
        self.assertIsNone(service.show_block())

    def test_429(self):
        self.check_one_request(reply({}, 429), "RESTRICTED")

    def test_403(self):
        self.check_one_request(reply({}, 403), "RESTRICTED")

    def test_401(self):
        self.check_one_request(reply({}, 401), "RESTRICTED")

    def test_not_json(self):
        page = reply({}, 200)
        page.json.side_effect = ValueError
        self.check_one_request(page, "NOT_DATA")

    def test_nothing_else_ends_the_stop(self):
        self.refuse = reply({}, 429)
        first = self.submit("3:t1")
        service.worker.start()
        self.wait_until_stopped()
        self.refuse = None
        # 新任务、对任务点继续、重启都只是排队 / a new task, "continue" on a task and a restart only wait
        second = self.submit("3:t2")
        service.control(first, "continue")
        self.rest()
        service.worker.close()
        tasks.recover()
        service.worker = service.Worker()
        self.addCleanup(service.worker.close)
        service.worker.start()
        self.rest()
        self.assertEqual((self.asked, self.states()), (["t1"], [WAITING, WAITING]))
        # 运行任务的函数自己也会拒绝，任务保持原样 / the function that runs a task refuses too, the task stays as it is
        self.assertRaises(Blocked, tasks.run_task, second)
        self.assertEqual((self.asked, tasks.get_task(second)["status"]), (["t1"], WAITING))
        # 不联网的功能照常 / everything that is offline still works
        self.assertEqual(service.preflight({"tables": ["3:t3"]})["network"], 1)
        self.assertTrue(service.catalog_tree())
        # 点的是以前的那次，或没说是哪次，都不算；点现在这次才算 / an older stop or no time at all does not count
        for time in ("2000-01-01T00:00:00", None):
            self.assertEqual(service.resume(time), {"resumed": False})
        self.assertIsNotNone(service.show_block())
        service.resume(service.show_block()["time"])
        for i in (first, second):
            self.wait_for(i, FINISHED)

    def test_stopped_and_paused_tasks_do_not_come_back(self):
        # 停下期间用户停止了那个任务，继续时不能又跑起来 / the user stopped the task meanwhile, it must not start again
        self.refuse = reply({}, 403)
        first, second = self.submit("3:t1"), self.submit("3:t2")
        service.worker.start()
        self.wait_until_stopped()
        service.control(first, "stop")
        service.control(second, "pause")
        self.refuse = None
        service.resume(service.show_block()["time"])
        self.rest()
        self.assertEqual((self.asked, self.states()), (["t1"], [STOPPED, PAUSED]))

    def test_command_line_stops_the_queue_too(self):
        # 命令行或读取目录时被限制，网页的任务也不能发 / refused in the command line: the web tasks may not send either
        self.refuse = reply({}, 429)
        self.assertRaises(Blocked, tasks.run_task, tasks.create_task(service.resolve({"tables": ["3:t4"]})))
        self.refuse = None
        waiting = self.submit("3:t1")
        service.worker.start()
        self.rest()
        self.assertEqual((self.asked, tasks.get_task(waiting)["status"]), (["t4"], WAITING))
        tasks.main(["resume"])
        service.worker.wake()
        self.wait_for(waiting, FINISHED)
        self.assertEqual(tasks.get_task(1)["status"], tasks.INTERRUPTED)      # 命令行的任务用 --continue / it goes on with --continue

    def test_damaged_record_means_stop(self):
        lock.block_file().write_text("{", encoding="utf-8")
        task_id = self.submit("3:t1")
        service.worker.start()
        self.rest()
        self.assertEqual((self.asked, service.show_block()["kind"]), ([], "DAMAGED"))
        service.resume(service.show_block()["time"])
        self.wait_for(task_id, FINISHED)


class TestServer(FakeService):
    def setUp(self):
        super().setUp()
        self.server = server.make_server(0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        service.worker.start()

    def ask(self, method, path, body=None, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        with contextlib.closing(connection):
            if body is not None:
                headers = {"Content-Type": "application/json", **headers}
                body = body if isinstance(body, bytes) else json.dumps(body).encode()
            connection.request(method, path, body, headers)
            r = connection.getresponse()
            return r.status, r.read()

    def api(self, method, path, body=None, **headers):
        status, text = self.ask(method, path, body, **headers)
        answer = json.loads(text)
        return status, answer["data"] if "data" in answer else answer["error"]["code"]

    def test_from_the_catalog_to_the_table(self):
        status, tree = self.api("GET", "/api/catalog/tree")
        self.assertEqual((status, [d["key"] for d in tree]), (200, ["3", "2", "1", "6", "5", "4"]))
        status, preview = self.api("POST", "/api/preflight", {"selection": {"tables": ["3:t1"]}})
        self.assertEqual((status, preview["network"]), (200, 1))
        status, answer = self.api("POST", "/api/tasks", {"preview_id": preview["preview_id"]})
        self.assertEqual(status, 200)
        self.wait_for(answer["task_id"], FINISHED)
        self.assertEqual(self.api("GET", f"/api/tasks/{answer['task_id']}")[1]["good"], 1)
        self.assertEqual(len(self.api("GET", "/api/tasks?limit=5")[1]), 1)
        logs = self.api("GET", f"/api/tasks/{answer['task_id']}/logs")[1]
        self.assertEqual(self.api("GET", f"/api/tasks/{answer['task_id']}/logs?after={logs[0]['id']}")[1], logs[1:])
        versions = self.api("GET", "/api/tables/3:t1/versions")[1]
        version = {"version": versions[0]["version"]}
        for key in ("3%3At1", "3:t1"):
            self.assertEqual(self.api("POST", f"/api/tables/{key}/grid", version)[1]["rows"][0]["cells"], ["1"])
        status, view = self.api("POST", "/api/tables/3:t1/preview", {**version, "keyword": "指标", "page_size": 10})
        self.assertEqual((status, [r["value"] for r in view["rows"]], view["total_rows"]), (200, ["1"], 1))
        self.assertEqual([t["key"] for t in self.api("GET", "/api/tables")[1]], ["3:t1"])
        self.assertEqual(self.api("GET", "/api/overview")[1]["collected_tables"], 1)

    def test_errors_have_fixed_codes(self):
        for method, path, body, wanted in (
                ("GET", "/api/x", None, (404, "UNKNOWN_ADDRESS")), ("PUT", "/api/tasks", {}, (404, "UNKNOWN_ADDRESS")),
                ("GET", "/api/tasks/99", None, (404, "UNKNOWN_TASK")), ("GET", "/api/tasks?limit=x", None, (400, "WRONG_TYPE")),
                ("POST", "/api/tasks/99/pause", {}, (404, "UNKNOWN_TASK")), ("POST", "/api/tasks", {}, (404, "UNKNOWN_PREVIEW")),
                ("POST", "/api/tasks", {"preview_id": 5}, (400, "WRONG_TYPE")), ("POST", "/api/preflight", {}, (400, "WRONG_TYPE")),
                ("POST", "/api/preflight", b"{", (400, "WRONG_TYPE")), ("POST", "/api/preflight", b"[]", (400, "WRONG_TYPE")),
                ("POST", "/api/preflight", {"selection": {"tables": ["3:t1"], "areas": []}}, (400, "UNKNOWN_FIELD")),
                ("GET", "/api/tables/3:x/versions", None, (404, "UNKNOWN_TABLE")), ("GET", "/api/tables/9:t1/versions", None, (404, "UNKNOWN_TABLE")),
                ("POST", "/api/tables/3:t1/grid", {}, (404, "UNKNOWN_VERSION")), ("POST", "/api/tables/3:t1/preview", {"version": "../x"}, (404, "UNKNOWN_VERSION")),
                ("POST", "/api/tasks/99/retry", {"tables": [123]}, (400, "WRONG_TYPE")), ("POST", "/api/preflight", {"retry": "1"}, (400, "WRONG_TYPE")),
                ("POST", "/api/preflight", {"retry": 99}, (404, "UNKNOWN_TASK")), ("DELETE", "/api/plans/x", {}, (404, "PLAN_NOT_FOUND")),
                ("POST", "/api/plans", {"name": "a", "selection": {"tables": []}}, (400, "EMPTY_SELECTION")),
                ("POST", "/api/plans", {"selection": {"tables": ["3:t1"]}}, (400, "INVALID_PLAN_NAME")),
                ("POST", "/api/schedules", {"name": "a", "plan_id": "x"}, (404, "PLAN_NOT_FOUND")), ("POST", "/api/schedules", {}, (400, "REQUIRED")),
                ("POST", "/api/schedules", {"areas": []}, (400, "UNKNOWN_FIELD")), ("PUT", "/api/schedules/x", {}, (404, "SCHEDULE_NOT_FOUND")),
                ("PUT", "/api/settings", {"request_interval_min": 1}, (400, "INVALID_INTERVAL")),
                ("PUT", "/api/settings", {"stop_on_access_limit": False}, (400, "IMMUTABLE_SAFETY_RULE")),
                ("GET", "/api/catalog/saved/..%2Fx", None, (404, "UNKNOWN_CATALOG"))):
            with self.subTest(f"{method} {path} {body}"):
                self.assertEqual(self.api(method, path, body), wanted)
        with patch.object(service, "catalog_tree", side_effect=RuntimeError("x")), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.api("GET", "/api/catalog/tree"), (500, "INTERNAL"))
        self.assertEqual(self.asked, [])

    def test_other_websites_cannot_use_it(self):
        good = {"selection": {"tables": ["3:t1"]}}
        for headers in ({"Host": "evil.example"}, {"Origin": "http://evil.example"}, {"Origin": "null"}):
            self.assertEqual(self.api("POST", "/api/preflight", good, **headers), (403, "NOT_LOCAL"))
        self.assertEqual(self.api("POST", "/api/preflight", good, **{"Content-Type": "text/plain"}), (400, "WRONG_TYPE"))
        self.assertEqual(self.api("POST", "/api/preflight", good, **{"Content-Type": "Application/JSON ; charset=utf-8"})[0], 200)
        self.assertEqual(self.api("POST", "/api/preflight", good, Origin=f"http://127.0.0.1:{self.port}")[0], 200)

    def test_only_web_files_can_be_read(self):
        web = storage.DATA / "web"
        web.mkdir()
        (web / "index.html").write_text("页面", encoding="utf-8")
        (web / "secret.txt").write_text("x")
        (storage.DATA / "outside.html").write_text("x")
        with patch.object(server, "WEB", web.resolve()):
            self.assertEqual(self.ask("GET", "/"), (200, "页面".encode()))
            for path in ("/../outside.html", "/%2e%2e/outside.html", "/secret.txt", "/no.html", "//etc/passwd", "/%00index.html", "/index.html%00.js"):
                self.assertEqual(self.ask("GET", path)[0], 404, path)


if __name__ == "__main__":
    unittest.main()
