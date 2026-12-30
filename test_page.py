"""
Test the web page together with the real backend. app.js runs in the JavaScript engine of macOS with the small
browser of test_page.js. The website is fake, no request is sent to it. How the page looks is not tested here.
把网页和真实后端一起测试。app.js 在 macOS 自带的 JavaScript 引擎里运行，配上 test_page.js 的假浏览器。
统计局网站是假的，不联网。这里不测试页面好不好看。
Run: python -m unittest test_page
"""
import ast
import contextlib
import datetime as dt
import gzip
import http.client
import io
import json
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

import catalog
import pages
import server
import lock
import service
import storage
import tasks
import updates
from tasks import FINISHED, PAUSED, RUNNING
from test_catalog import folder, leaf
from test_fetcher import ok, reply
from test_pages import FakePages
from test_service import full_disk
from test_storage import INDICATORS, values

HERE = Path(__file__).resolve().parent
ENGINE = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc")
VOID = {"input", "link", "meta", "br", "path", "rect", "circle", "ellipse", "line", "polyline"}


class ReadPage(HTMLParser):
    """
    index.html as [tag, attributes, children]
    把 index.html 读成 [标签, 属性, 内容]。
    """
    def __init__(self):
        super().__init__()
        self.top = ["document", {}, []]
        self.open = [self.top]

    def handle_starttag(self, tag, attrs):
        node = [tag, {k: v or "" for k, v in attrs}, []]
        self.open[-1][2].append(node)
        if tag not in VOID:
            self.open.append(node)

    def handle_endtag(self, tag):
        if tag not in VOID:
            assert self.open.pop()[0] == tag, tag

    def handle_data(self, data):
        if data.strip():
            self.open[-1][2].append(data)


class Browser:
    """
    One open page. run() runs JavaScript in it, storage is what the browser remembers.
    一个打开的网页。run() 在里面运行 JavaScript，storage 是浏览器记住的内容。
    """
    def __init__(self, port, storage=None):
        self.port, self.sent, self.problems, self.offline, self.hang_paths, self.fail_paths = port, [], [], False, set(), {}
        page = ReadPage()
        page.feed((HERE / "web" / "index.html").read_text(encoding="utf-8"))
        self.process = subprocess.Popen([ENGINE, HERE / "test_page.js"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        self.send({"page": page.top, "storage": storage or {}, "scripts": [str(HERE / "web" / x) for x in ("i18n.js", "api.js", "app.js")]})
        self.wait()

    def close(self):
        self.process.kill()
        self.process.communicate()

    def send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")     # 引擎只认 ASCII 输入 / the engine only reads ASCII
        self.process.stdin.flush()

    def wait(self):
        while True:
            line = self.process.stdout.readline()
            if not line:
                raise AssertionError("the page has crashed")
            message = json.loads(line)
            if "fetch" in message:
                self.sent.append(f"{message['method']} {message['fetch']}")
                if message["fetch"] in self.hang_paths:
                    self.send({"hang": True})
                elif message["fetch"] in self.fail_paths:
                    self.send(self.fail_paths[message["fetch"]])
                else:
                    self.send({"offline": True} if self.offline else self.ask(message))
            elif "problem" in message:
                self.problems.append(message["problem"])
            elif "error" in message:
                raise AssertionError(message["error"])
            else:
                return message["result"]

    def ask(self, message):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        body = message.get("body")
        connection.request(message["method"], message["fetch"], body and body.encode(), {"Content-Type": "application/json"} if body else {})
        answer = json.loads(connection.getresponse().read())
        connection.close()
        return answer

    def run(self, code):
        self.send({"run": code})
        return self.wait()

    def text(self, name):
        return self.run(f"$({json.dumps(name)}).textContent")

    def click(self, name):
        self.run(f"$({json.dumps(name)}).click(); null")

    def put(self, name, value):
        self.run(f"$({json.dumps(name)}).put({json.dumps(value)}); tick(300); null")

    def press(self, place, label, n=0):
        self.run(f"buttonIn({json.dumps(place)}, {json.dumps(label)}, {n}).click(); null")

    def go(self, route):
        self.run(f"document.querySelectorAll('#sidebar-nav .nav-item').find((x) => x.dataset.route === '{route}').click(); null")

    def toasts(self):
        return self.text("toast-region")


@unittest.skipUnless(ENGINE.exists(), "needs the JavaScript engine of macOS")
class TestPage(FakePages):
    def setUp(self):
        super().setUp()
        self.server = server.make_server(0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.page = self.open()

    def open(self, storage=None):
        page = Browser(self.server.server_address[1], storage)
        self.addCleanup(page.close)
        self.addCleanup(lambda: self.assertEqual(page.problems, []))        # 控制台里不能有错误 / no errors in the console
        return page

    def expand(self):
        # 逐层展开 / open every level
        self.page.run("for (let i = 0; i < 5; i += 1) $('catalog-tree-container').all().filter((x) => x.classList.contains('tree-toggle-btn') && x.textContent === '▸').forEach((x) => x.click()); null")

    def check(self, name, n=0):
        self.page.run(f"$('catalog-tree-container').all().filter((x) => x.tagName === 'LABEL' && x.textContent === '{name}')[{n}].children.find((x) => x.tagName === 'INPUT').click(); null")

    def counts(self):
        return [self.page.text(f"catalog-{x}-count") for x in ("db", "raw", "dedup")]

    def start_task(self, *names):
        self.page.go("catalog")
        self.expand()
        for name in names:
            self.check(name)
        self.page.click("btn-open-preflight")
        self.page.click("btn-preflight-confirm")
        return tasks.list_tasks()[0]["id"]


class TestChoosing(TestPage):
    def test_empty_overview_is_not_zero(self):
        self.assertEqual([self.page.text(f"kpi-{x}") for x in ("total", "collected", "coverage")], ["5", "0", "0.0%"])
        self.assertTrue(self.page.run("$('overview-empty-state').hidden"))
        for path in [*storage.DATA.glob("catalog*.json"), *(storage.DATA / "catalog").iterdir()]:
            path.unlink()       # 只是测试的临时文件夹 / this is only the temporary folder of the test
        self.page.go("overview")
        self.assertEqual(self.page.run("[$('overview-empty-state').hidden, $('overview-kpi-grid').hidden]"), [False, True])

    def test_tree(self):
        self.page.go("catalog")
        self.expand()
        self.assertEqual(self.counts(), ["0", "0", "0"])
        self.check("表二")        # 表二在两个文件夹里 / t2 is in two folders
        self.assertEqual(self.counts(), ["1", "2", "1"])
        self.check("分类")
        self.assertEqual(self.counts(), ["1", "3", "2"])
        self.check("表二", 1)     # 在另一个位置取消 / uncheck it at the other place
        self.assertEqual(self.counts(), ["1", "1", "1"])
        self.page.click("btn-catalog-invert")
        self.assertEqual(self.counts(), ["2", "5", "4"])
        self.page.click("btn-catalog-select-all")
        self.assertEqual(self.counts(), ["2", "6", "5"])
        # 搜索后只改变看得见的表 / with a search only the visible tables change
        self.page.put("catalog-search-input", "表四")
        self.page.click("btn-catalog-invert")
        self.page.put("catalog-search-input", "没有这个")
        self.assertFalse(self.page.run("$('catalog-no-match').hidden"))
        self.page.put("catalog-search-input", "")
        self.assertEqual(self.counts(), ["2", "5", "4"])
        self.page.put("catalog-plan-name", "旧名称")
        self.page.click("btn-catalog-clear")
        # 清空后不留下旧方案名，免得用到新任务上 / the old plan name is gone too
        self.assertEqual(self.page.run("$('catalog-plan-name').value"), "")
        self.page.click("btn-open-preflight")
        self.assertIn("请至少选择一张表", self.page.toasts())
        self.assertEqual((self.page.run("$('preflight-modal').hidden"), tasks.list_tasks()), (True, []))

    def test_cancel_and_confirm_only_once(self):
        self.page.go("catalog")
        self.expand()
        self.check("表一")
        self.page.put("catalog-plan-name", "我的方案<b>")
        self.page.click("btn-open-preflight")
        self.assertEqual([self.page.text(f"pf-{x}") for x in ("plan-name", "mode-label", "table-count", "reusable-count", "network-count", "unknown-count")],
                         ["我的方案<b>", "补缺", "1", "0", "1", "0"])
        self.assertIn("年度数据 / 人口 / 表一", self.page.text("pf-table-list"))
        self.page.click("btn-preflight-cancel")
        self.assertEqual((tasks.list_tasks(), self.asked, self.counts()), ([], self.asked, ["1", "1", "1"]))
        # 强刷要先勾选；连点三次只有一个任务 / refresh must be confirmed first; three clicks make one task
        self.page.run("document.querySelectorAll('input[name=\"catalog-mode\"]')[1].click(); null")
        self.page.run("$('pf-body').scrollTop = 300; null")
        self.assertTrue(self.page.run("$('pf-confirm-hint').hidden"))
        self.page.click("btn-open-preflight")
        self.assertEqual(self.page.run("$('pf-body').scrollTop"), 0)        # 每次打开都从最上面看起 / always opens at the top
        self.page.click("btn-preflight-confirm")
        self.assertEqual(tasks.list_tasks(), [])
        # 按钮不能点时，旁边写明要先勾选 / while the button cannot be used, the text next to it says why
        self.assertEqual((self.page.run("$('pf-confirm-hint').hidden"), self.page.text("pf-confirm-hint")), (False, "请先勾选上面的确认"))
        self.page.click("pf-refresh-confirm")
        self.assertTrue(self.page.run("$('pf-confirm-hint').hidden"))
        self.page.run("for (let i = 0; i < 3; i += 1) $('btn-preflight-confirm').click(); null")
        self.assertEqual([(t["name"], t["refresh"], t["total"]) for t in tasks.list_tasks()], [("我的方案<b>", 1, 1)])
        self.assertEqual((self.page.text("topbar-page-title"), self.page.text("task-id-display")), ("采集任务", "1"))

    def test_plans(self):
        self.page.go("catalog")
        self.expand()
        self.check("表一")
        self.page.put("catalog-plan-name", "价格")
        self.page.click("btn-save-plan")
        self.assertEqual([(p["name"], p["tables"]) for p in updates.list_plans()], [("价格", ["3:t1"])])
        self.check("表四")
        self.page.click("btn-update-plan")
        self.assertEqual(updates.list_plans()[0]["tables"], ["3:t1", "3:t4"])
        self.page.click("btn-save-plan")
        self.assertIn("已经有同名的方案", self.page.toasts())
        # 重新打开网页，载入后选择一样 / open the page again and load the plan
        self.page = self.open()
        self.page.go("catalog")
        self.page.press("saved-plans-list", "载入")
        self.assertEqual((self.counts()[2], self.page.run("$('catalog-plan-name').value")), ("2", "价格"))
        self.page.press("saved-plans-list", "删除")
        self.assertEqual(len(updates.list_plans()), 1)
        self.page.press("saved-plans-list", "再点一次确认删除")
        self.assertEqual(updates.list_plans(), [])

    def test_n07_catalog_summary_latest_period_and_changes(self):
        # 采集 t1（无数据库也应从本地归档提取最新期 2025）/ Archive t1 without DB so latest_period comes from local archive
        self.fetch("t1")
        # 更新目录：自动发现工业及全新分类、重命名表三、移除表四 / Auto-discover new/renamed/removed items
        self.site = {
            "": [folder("root", "年度数据")],
            "root": [folder("f1", "人口"), folder("f9", "工业"), folder("f_new", "数字经济")],
            "f1": [leaf("t1", "表一"), leaf("t2", "表二"), folder("f2", "分类")],
            "f2": [leaf("t3", "表三（新名）"), leaf("t2", "表二")],
            "f9": [leaf("t_cig", "卷烟产量")],
            "f_new": [leaf("t_new", "算力")],
        }
        self.request.side_effect = self.answer
        storage.save_tree(catalog.crawl_tree("3"))
        # 保存一个草稿失败目录，验证前端显式列出 / Save a draft with a failed folder on DB 1
        storage.save_catalog_draft("1", {
            "code": "1", "mode": "all", "categories": None, "top_id": "r1",
            "updated_at": "2026-12-30T12:00:00.000000", "folders": [], "queue": [["f_wait", "月度 / 能源"]],
            "failed_folders": [{"id": "f_bad", "path": "月度 / 金融", "error": "Status Code: 503"}], "seen_ids": [],
        })
        plan = updates.save_plan("Plan One", {"tables": ["3:t1"]})
        self.page.go("catalog")
        self.expand()
        summary_text = self.page.text("catalog-health-summary")
        self.assertIn("目录表数（去重）", summary_text)
        self.assertIn("已归档：1", summary_text)
        self.assertIn("失败目录：1", summary_text)
        self.assertIn("待续采：1", summary_text)
        self.assertIn("多处挂载：1", summary_text)
        self.assertIn("卷烟产量", self.page.text("catalog-tree-container"))
        self.assertIn("至 2025", self.page.text("catalog-tree-container"))
        self.assertIn("表三（新名）", self.page.text("catalog-tree-container"))
        self.assertIn("表四", summary_text)
        # 刷新目录绝不自动扩展已保存方案 / Refresh never auto-expands saved plans
        self.assertEqual(updates.list_plans()[0]["tables"], plan["tables"])
        # 切换英文后非原文区域无中文 / No stray Chinese outside data-raw-source in English mode
        self.page.click("btn-lang-toggle")
        self.assertIn("thru 2025", self.page.text("catalog-tree-container"))
        self.assertIn("Failed folders: 1", self.page.text("catalog-health-summary"))
        chinese = """document.all().filter((x) => x.tagName === '#TEXT' && /[\\u4e00-\\u9fff]/.test(x.text)).filter((x) => {
            for (let n = x; n; n = n.parentElement) { if ('data-raw-source' in n.attributes || n.tagName === 'SCRIPT' || n.attributes.id === 'btn-lang-toggle' || n.attributes.id === 'setting-language' || n.attributes.id === 'toast-region') return false; }
            return true; }).map((x) => x.text)"""
        self.assertEqual(self.page.run(chinese), [])

    def test_api_timeout_abort_and_clear_timer(self):
        # 模拟 fetch 挂起：触发 AbortController 超时返回 TIMEOUT 且定时器被清理
        # Hanging fetch triggers AbortController timeout and clears timer in finally
        self.page.hang_paths.add("/api/catalog/tree")
        self.page.run("globalThis._toErr = null; globalThis._timersBefore = timers.length; NBS_API.catalogTree(50).catch((e) => { globalThis._toErr = e; }); null")
        self.assertEqual(self.page.run("timers.length - globalThis._timersBefore"), 1)
        self.page.run("tick(50); null")
        self.assertEqual(self.page.run("globalThis._toErr && globalThis._toErr.code"), "TIMEOUT")
        self.assertEqual(self.page.run("timers.length - globalThis._timersBefore"), 0)

    def test_catalog_stale_banner_and_recovery(self):
        # 先正常加载目录，再注入 /api/catalog/tree 500 失败 -> 显示旧缓存横幅且顶栏不再显示已连接
        # Load catalog normally, then fail /api/catalog/tree -> stale banner + offline topbar, clears on recovery
        self.page.go("catalog")
        self.expand()
        self.assertTrue(self.page.run("$('catalog-stale-banner').hidden"))
        self.assertEqual(self.page.text("topbar-api-status"), "后端已连接")
        # 注入 500 错误 / Inject HTTP 500 JSON error
        self.page.fail_paths["/api/catalog/tree"] = {"error": {"code": "INTERNAL", "field": "server", "message": "boom"}}
        self.page.go("catalog")
        self.assertFalse(self.page.run("$('catalog-stale-banner').hidden"))
        self.assertIn("旧缓存", self.page.text("catalog-stale-banner"))
        self.assertIn("boom", self.page.text("catalog-stale-banner"))
        self.assertEqual(self.page.text("topbar-api-status"), "后端未连接")
        self.assertIn("表一", self.page.text("catalog-tree-container"))  # 旧树保留 / old tree retained
        # 轮询 /api/block 成功后也不能误恢复为绿色已连接 / poll must not falsely reset topbar to online
        self.page.run("tick(2000); null")
        self.assertEqual(self.page.text("topbar-api-status"), "后端未连接")
        # 切英文时横幅同步翻译 / Switching language translates the banner
        self.page.click("btn-lang-toggle")
        self.assertIn("showing cached tree", self.page.text("catalog-stale-banner"))
        self.assertIn("Backend not connected", self.page.text("topbar-api-status"))
        # 恢复正常后再刷新 -> 横幅隐藏且顶栏恢复 / Recovery clears banner and restores topbar
        self.page.fail_paths.clear()
        self.page.go("catalog")
        self.assertTrue(self.page.run("$('catalog-stale-banner').hidden"))
        self.assertEqual(self.page.text("topbar-api-status"), "Backend connected")


class TestWatching(TestPage):
    def test_controls_and_retry(self):
        self.hold, self.bad = threading.Event(), {"t1"}
        service.worker.start()
        task_id = self.start_task("表一", "表三", "表四")
        for _ in range(500):
            if self.asked[-1:] == ["t1"]:
                break
            time.sleep(0.01)
        self.page.run("tick(2000); null")
        self.assertEqual((self.page.text("task-status-badge"), self.page.text("stat-running"), self.page.text("stat-waiting")), ("运行中", "1", "2"))
        self.assertEqual(self.page.text("nav-task-badge"), "1")
        # 进度下面写明正在处理哪一张表 / the name of the table is under the progress
        self.assertEqual((self.page.run("$('task-current').hidden"), self.page.text("task-current")), (False, "正在处理第 1 张，共 3 张：年度数据 / 人口 / 表一"))
        self.page.click("btn-task-pause")
        self.hold.set()
        self.wait_for(task_id, PAUSED)
        self.page.run("tick(2000); null")
        self.assertEqual((self.page.text("task-status-badge"), self.page.run("$('task-current').hidden")), ("已暂停", True))
        self.page.click("btn-task-resume")
        self.wait_for(task_id, FINISHED)
        self.page.run("tick(2000); null")
        numbers = [int(self.page.text(f"stat-{x}")) for x in ("waiting", "running", "done", "reused", "failed", "stopped")]
        self.assertEqual((numbers, list(service.get_task(task_id)["counts"].values())), ([0, 0, 2, 0, 1, 0], numbers))
        self.assertEqual((self.page.text("task-status-badge"), self.page.text("task-sum")), ("完成，有失败的表", "合计 3 = 表的总数 3"))
        self.assertIn("网站返回了空内容", self.page.text("task-tables"))
        self.assertIn("[表一]", self.page.text("task-log-panel"))
        self.assertTrue(self.page.run("$('task-current').hidden"))
        self.assertEqual(self.page.text("task-log-count"), f"{len(tasks.get_logs(task_id))} 行")
        # 刷新网页：还是这个任务，不会再提交 / reload the page: the same task, nothing is submitted
        self.page = self.open({"nbs_page": "tasks", "nbs_active_task_id": str(task_id), "nbs_lang": "en"})
        self.assertEqual((self.page.text("task-id-display"), self.page.text("task-status-badge")), (str(task_id), "Finished with failures"))
        self.assertEqual([x for x in self.page.sent if x.startswith("POST")], [])
        # 重试也要先确认，而且还是同一个任务 / a retry must be confirmed too, and it stays the same task
        self.bad, before = set(), len(self.asked)
        self.page.click("btn-task-retry")
        self.assertEqual((self.page.text("pf-table-count"), len(self.asked)), ("1", before))
        self.page.click("btn-preflight-confirm")
        for _ in range(500):
            if tasks.get_task(task_id)["good"] == 3:
                break
            time.sleep(0.01)
        self.assertEqual((set(self.asked[before:]), len(tasks.list_tasks())), ({"t1"}, 1))

    def test_stop(self):
        task_id = self.start_task("表一", "表三")
        self.page.click("btn-task-stop")
        self.assertEqual((tasks.get_task(task_id)["status"], self.page.text("stat-stopped"), self.page.text("stat-waiting")), ("stopped", "2", "0"))
        self.assertEqual(self.page.run("['pause', 'resume', 'stop', 'retry'].map((x) => $(`btn-task-${x}`).disabled)"), [True] * 4)

    def test_blocked_website(self):
        self.request.reset_mock(side_effect=True)
        self.request.return_value = reply({}, 429)
        self.start_task("表一")
        self.page.click("btn-catalog-clear")
        second = self.start_task("表三")
        self.page.click("btn-task-pause")
        self.assertTrue(self.page.run("$('block-banner').hidden"))
        service.worker.start()
        for _ in range(500):
            if service.show_block():
                break
            threading.Event().wait(0.01)       # time.sleep 在测试里是假的 / time.sleep is fake in the tests
        self.page.run("tick(2000); null")
        # 每一页都看得到，中英文都有原因 / shown on every page, with the reason in both languages
        # 停止期间点任务自己的“继续”：排进去，但要说明现在还不会开始 / the task's own "continue": it waits, and the page says that it does not start yet
        self.page.click("btn-task-resume")
        self.assertIn("继续采集", self.page.toasts())
        self.assertEqual(tasks.get_task(second)["status"], tasks.WAITING)
        self.page.go("overview")
        self.assertFalse(self.page.run("$('block-banner').hidden"))
        self.assertIn("网站限制了访问（状态码 429）", self.page.text("block-reason"))
        self.assertEqual(self.page.text("block-waiting"), "1 个任务在排队，都保留着。")
        self.page.click("btn-lang-toggle")
        self.assertIn("the website restricted access (status code 429)", self.page.text("block-banner"))
        self.assertNotRegex(self.page.text("block-banner"), "[\u4e00-\u9fff]")
        # 刷新网页以后还在 / still there after a reload
        self.page = self.open()
        self.assertFalse(self.page.run("$('block-banner').hidden"))
        self.assertEqual(self.request.call_count, 1)
        self.request.side_effect = self.table_answer
        self.page.run("for (let i = 0; i < 3; i += 1) $('btn-block-resume').click(); null")
        self.assertEqual(sum(x == "POST /api/block/resume" for x in self.page.sent), 1)
        self.assertTrue(self.page.run("$('block-banner').hidden"))
        for task in tasks.list_tasks():
            self.assertEqual(self.wait_for(task["id"], FINISHED)["good"], 1)

    def test_restriction_messages(self):
        # 所有访问限制都要显示实际状态码 / Show the actual status code for every refusal.
        for code in (401, 403, 429):
            with self.subTest(code=code):
                lock.save(lock.block_file(), {"time": "2026-01-01T00:00:00", "kind": "RESTRICTED", "status": code,
                                              "reason": "x", "task_id": None, "folder": None, "resumed_at": None}).close()
                self.page = self.open()
                self.assertIn(f"网站限制了访问（状态码 {code}）", self.page.text("block-reason"))
                self.assertNotIn("网络", self.page.text("block-reason"))
                self.page.click("btn-lang-toggle")
                self.assertIn(f"website restricted access (status code {code})", self.page.text("block-reason"))
                self.assertNotIn("network", self.page.text("block-reason"))
                self.page.click("btn-lang-toggle")

    def test_every_reason_of_a_stop(self):
        # 每一种停下的原因都有中英文，读不到的状态码不显示成 null / every reason in both languages, and no "null" for a status code that was not read
        for kind, chinese, english in (("UNREADABLE", "网站回答无法识别，可能是限制访问", "cannot be understood, maybe access is restricted"),
                                       ("NOT_DATA", "返回的不是数据（状态码 302），可能是限制访问的页面", "not data \\(status code 302\\), maybe a page that restricts access"),
                                       ("FAILURES", "连续", "in a row"), ("UNFINISHED", "上次请求中断", "was interrupted")):
            with self.subTest(kind):
                lock.save(lock.block_file(), {"time": "2026-01-01T00:00:00", "kind": kind, "status": 302 if kind == "NOT_DATA" else None, "reason": "x",
                                              "task_id": None, "folder": None, "resumed_at": None}).close()
                self.page = self.open()
                self.assertIn(chinese, self.page.text("block-reason"))
                self.assertNotRegex(self.page.text("block-reason"), "null|网络" if kind == "UNREADABLE" else "null")
                self.page.click("btn-lang-toggle")
                self.assertRegex(self.page.text("block-reason"), english)
                self.page.click("btn-lang-toggle")

    def test_backend_is_gone(self):
        self.page.offline = True
        self.page.go("catalog")
        self.assertIn("连不上后端", self.page.toasts())
        self.assertEqual(self.page.text("topbar-api-status"), "后端未连接")
        self.page.offline = False
        self.page.go("catalog")
        self.assertEqual(self.page.text("topbar-api-status"), "后端已连接")

    def test_killed_during_request_not_both_stopped_and_running(self):
        # 请求过程中强制结束另一个程序：页面上绝不能同时出现“采集已全部停下”和“运行中”
        # another process force-killed during a request: never show both "all stopped" and "running" on the page
        task_id = self.start_task("表一", "表三")
        code = f"""
import os, sys
sys.path.insert(0, {str(HERE)!r})
from pathlib import Path
from unittest.mock import patch
import config, storage, tasks
storage.DATA, config.HOME = Path({str(storage.DATA)!r}), Path({str(lock.config.HOME)!r})
def die(*args, **kwargs):
    os._exit(9)
with patch("client.requests.request", side_effect=die), patch("progress.time.sleep"):
    tasks.run_task({task_id})
"""
        done = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, cwd=HERE)
        self.assertEqual(done.returncode, 9, done.stderr)
        self.page.run("tick(2000); null")
        self.assertFalse(self.page.run("$('block-banner').hidden"))
        self.assertIn("上次请求中断", self.page.text("block-reason"))
        self.assertEqual(self.page.text("task-status-badge"), "意外中断")
        self.assertEqual(self.page.text("stat-running"), "0")
        self.assertTrue(self.page.run("$('nav-task-badge').hidden"))
        self.page.go("overview")
        self.assertEqual(self.page.text("kpi-active"), "0")


class TestFullDiskPage(TestPage):
    def test_what_the_page_says(self):
        # 抓取时磁盘写满：不能还说“运行中”，每一页都说清原因和做法，中英文都有；腾出空间后点一次“继续”就接着做
        # the disk gets full: the page must not say "running", every page says why and what to do, in both languages. Then one click goes on
        disk = contextlib.ExitStack()
        self.addCleanup(disk.close)

        def answer(*args, **more):
            if len(self.asked) == 1:
                disk.enter_context(full_disk())
            return self.table_answer(*args, **more)
        self.request.side_effect = answer
        task_id = self.start_task("表一", "表三")
        self.assertTrue(self.page.run("$('disk-banner').hidden"))
        service.worker.start()
        for _ in range(500):
            if service.show_disk():
                break
            threading.Event().wait(0.01)
        self.page.run("tick(2000); null")
        self.assertEqual((self.page.text("task-status-badge"), self.page.text("stat-running")), ("意外中断", "0"))
        self.assertIn("磁盘空间不足", self.page.text("task-reason-text"))
        self.assertEqual(self.page.run("['pause', 'resume', 'stop'].map((x) => $(`btn-task-${x}`).disabled)"), [True, False, False])
        for route in ("overview", "tasks"):
            self.page.go(route)
            self.assertFalse(self.page.run("$('disk-banner').hidden"))
            for words in ("磁盘空间不足", "已停下", "先腾出空间", "继续"):
                self.assertIn(words, self.page.text("disk-banner"))
        # 还满着就点：说清是磁盘，不出现英文的程序报错 / still full: the message is about the disk, not an error of the program
        self.page.click("btn-task-resume")
        self.page.click("btn-task-stop")
        self.assertIn("磁盘空间不足", self.page.toasts())
        self.assertNotRegex(self.page.toasts(), "OperationalError|程序内部出错|unable")
        self.page.click("btn-lang-toggle")
        self.assertRegex(self.page.text("disk-banner"), "disk is full.*free space")
        self.assertNotRegex(self.page.text("disk-banner") + self.page.text("task-reason-text"), "[\u4e00-\u9fff]")
        self.page.click("btn-lang-toggle")
        # 刷新网页以后还在 / still there after a reload
        self.page = self.open({"nbs_page": "tasks"})
        self.assertFalse(self.page.run("$('disk-banner').hidden"))
        self.assertEqual(self.page.text("task-status-badge"), "意外中断")
        disk.close()
        self.request.side_effect = self.table_answer
        self.page.click("btn-task-resume")
        self.assertTrue(self.page.run("$('disk-banner').hidden"))
        self.assertEqual(self.wait_for(task_id, FINISHED)["good"], 2)

    def test_button_when_no_task_is_left(self):
        # 写满后停止了唯一的任务：还停着，提示条写明计划也在等，点上面的“继续采集”解除 / the only task was stopped: everything still waits, the button of the message ends it
        disk = contextlib.ExitStack()
        self.addCleanup(disk.close)

        def answer(*args, **more):
            disk.enter_context(full_disk())
            return self.table_answer(*args, **more)
        self.request.side_effect = answer
        self.start_task("表一")
        service.worker.start()
        for _ in range(500):
            if service.show_disk():
                break
            threading.Event().wait(0.01)
        self.page.run("tick(2000); null")
        self.page.click("btn-disk-resume")      # 还满着 / still full
        self.assertIn("磁盘空间不足", self.page.toasts())
        self.assertFalse(self.page.run("$('disk-banner').hidden"))
        disk.close()
        self.page.click("btn-task-stop")
        self.assertEqual((self.page.text("task-status-badge"), self.page.run("$('disk-banner').hidden")), ("已停止", False))
        self.assertRegex(self.page.text("disk-banner"), "定时更新.*继续采集")
        self.page.click("btn-lang-toggle")
        self.assertRegex(self.page.text("disk-banner"), "schedules.*Continue collecting")
        self.page.click("btn-disk-resume")
        self.assertTrue(self.page.run("$('disk-banner').hidden"))
        self.assertEqual(sum(x == "POST /api/disk/resume" for x in self.page.sent), 2)

    def test_waiting_task_can_go_on(self):
        # 排队的任务还没开始就写满：也能点“继续” / the disk is full before the task starts: "continue" works too
        disk = contextlib.ExitStack()
        self.addCleanup(disk.close)
        task_id = self.start_task("表一")
        self.assertTrue(self.page.run("$('btn-task-resume').disabled"))
        disk.enter_context(full_disk())
        service.worker.start()
        for _ in range(500):
            if service.show_disk():
                break
            threading.Event().wait(0.01)
        disk.close()
        self.page.run("tick(2000); null")
        self.page.click("btn-task-resume")
        self.assertEqual(self.wait_for(task_id, FINISHED)["good"], 1)

    def test_disk_and_website_stop_together(self):
        # 磁盘写满与网站限制同时存在：点击前按钮区分明确，只点磁盘按钮不可提示已恢复采集，网站按钮可写时一并解除
        # disk full and website restriction together: buttons are distinct beforehand, disk button must not claim collecting resumed, website button clears both when writable
        disk = contextlib.ExitStack()
        self.addCleanup(disk.close)
        task_id = self.start_task("表一")
        disk.enter_context(full_disk())
        service.worker.start()
        for _ in range(500):
            if service.show_disk():
                break
            threading.Event().wait(0.01)
        # 先短暂恢复可写以写入网站停止记录，再恢复磁盘写满状态 / briefly allow writes to save the block record, then re-enable full disk
        disk.close()
        lock.save(lock.block_file(), {"time": "2026-01-01T00:00:00", "kind": "RESTRICTED", "status": 403,
                                      "reason": "x", "task_id": None, "folder": None, "resumed_at": None}).close()
        disk.enter_context(full_disk())
        self.page.run("tick(2000); null")
        self.assertFalse(self.page.run("$('block-banner').hidden || $('disk-banner').hidden"))
        # 中英文点击前明确区分两处按钮与说明 / both buttons and help texts are distinct in zh and en before clicking
        self.assertEqual(self.page.text("btn-disk-resume"), "仅解除磁盘暂停")
        self.assertEqual(self.page.text("btn-block-resume"), "解除网站限制并继续")
        self.assertIn("网站限制仍在", self.page.text("disk-help"))
        self.assertIn("一并解除", self.page.text("block-help"))
        self.page.click("btn-lang-toggle")
        self.assertEqual(self.page.text("btn-disk-resume"), "Clear disk pause only")
        self.assertEqual(self.page.text("btn-block-resume"), "Clear website stop & continue")
        self.assertIn("website restriction remains", self.page.text("disk-help"))
        self.assertIn("both stops are cleared", self.page.text("block-help"))
        self.assertNotRegex(self.page.text("block-banner") + self.page.text("disk-banner"), "[\u4e00-\u9fff]")
        self.page.click("btn-lang-toggle")
        # 磁盘仍写满时两个按钮都不能解除 / when still full, neither button clears the stops
        self.page.click("btn-disk-resume")
        self.assertIn("磁盘空间不足", self.page.toasts())
        self.assertFalse(self.page.run("$('block-banner').hidden || $('disk-banner').hidden"))
        self.page.click("btn-block-resume")
        self.assertIn("磁盘空间不足", self.page.toasts())
        self.assertFalse(self.page.run("$('block-banner').hidden || $('disk-banner').hidden"))
        # 腾出空间后只点磁盘按钮：只解除磁盘暂停，网站保护仍在且不提示已恢复采集 / free disk and click disk button: only disk clears, website stop remains, no false resumed toast
        asked_before = len(self.asked)
        disk.close()
        self.page.click("btn-disk-resume")
        self.assertTrue(self.page.run("$('disk-banner').hidden"))
        self.assertFalse(self.page.run("$('block-banner').hidden"))
        self.assertEqual(self.page.text("btn-block-resume"), "继续采集")
        self.assertIn("磁盘暂停已解除，但网站限制仍在", self.page.toasts())
        self.assertNotIn("已恢复，排队的任务会接着运行", self.page.toasts())
        self.assertEqual(len(self.asked), asked_before)
        # 再次同时存在并腾出空间后点网站按钮：一并解除两处（英文也验证） / both stops again, writable, click website button: clears both (check English too)
        service.worker.disk = {"time": "2026-01-01T00:00:01", "task_id": task_id}
        self.page.run("tick(2000); null")
        self.assertFalse(self.page.run("$('block-banner').hidden || $('disk-banner').hidden"))
        self.page.click("btn-lang-toggle")
        self.page.click("btn-block-resume")
        self.assertTrue(self.page.run("$('block-banner').hidden && $('disk-banner').hidden"))
        self.assertIn("Website restriction and disk pause cleared", self.page.toasts())
        self.assertEqual(self.wait_for(task_id, FINISHED)["good"], 1)

    def test_terminal_full_again_does_not_show_running(self):
        # 终端继续任务时再次磁盘写满退出、磁盘仍满：页面必须显示磁盘停下提示与“意外中断”，不能显示“运行中”
        # terminal continues and exits due to full disk again while still full: page shows disk banner and interrupted, never running
        disk = contextlib.ExitStack()
        self.addCleanup(disk.close)

        def fill_first(*args, **more):
            if len(self.asked) == 1:
                disk.enter_context(full_disk())
            return self.table_answer(*args, **more)

        self.request.side_effect = fill_first
        task_id = self.start_task("表一", "表三")
        service.worker.start()
        for _ in range(500):
            if service.show_disk():
                break
            threading.Event().wait(0.01)
        disk.close()

        # 在终端接着跑，第二张表请求后再次写满退出 / continue in terminal-like process, hit full disk again on second table
        def fill_third(*args, **more):
            if len(self.asked) == 3:
                disk.enter_context(full_disk())
            return self.table_answer(*args, **more)

        self.request.side_effect = fill_third
        with patch.object(tasks, "unsaved", {}):
            tasks.recover()
            self.assertRaises((OSError, sqlite3.Error, lock.NotWritable), tasks.run_task, task_id)
        # 磁盘仍写满时网页轮询：不能显示“运行中”，应显示磁盘停下和真实原因 / poll while disk is still full: never running, show disk banner & reason
        self.page.run("tick(2000); null")
        self.assertFalse(self.page.run("$('disk-banner').hidden"))
        self.assertEqual(self.page.text("task-status-badge"), "意外中断")
        self.assertEqual(self.page.text("stat-running"), "0")
        self.assertIn("磁盘空间不足", self.page.text("task-reason-text"))
        self.assertTrue(self.page.run("$('nav-task-badge').hidden"))
        self.page.go("overview")
        self.assertEqual(self.page.text("kpi-active"), "0")
        # 腾出空间并点继续采集后顺利完成 / free space and resume from disk banner finishes the task
        disk.close()
        self.request.side_effect = self.table_answer
        self.page.click("btn-disk-resume")
        self.assertTrue(self.page.run("$('disk-banner').hidden"))
        self.assertEqual(self.wait_for(task_id, FINISHED)["good"], 2)


class TestLanguage(TestPage):
    def test_nothing_is_lost(self):
        self.page.go("catalog")
        self.expand()
        self.check("表一")
        self.page.put("catalog-search-input", "表")
        self.page.put("sched-name", "草稿")
        self.page.put("setting-retries", "7")
        self.page.click("btn-open-preflight")
        # 没起名的方案跟着语言变 / a plan without a name follows the language
        self.assertEqual(self.page.text("pf-plan-name"), "自选表采集")
        sent = len(self.page.sent)
        self.page.click("btn-lang-toggle")
        self.assertEqual(self.page.sent[sent:], ["PUT /api/settings"])      # 只保存语言，不重新取数据 / only the language is saved
        self.assertEqual((self.page.text("pf-plan-name"), self.page.text("btn-preflight-confirm"), self.page.text("topbar-page-title")), ("My selection", "Start", "Catalog"))
        self.assertEqual(self.page.run("[$('preflight-modal').hidden, $('catalog-search-input').value, $('sched-name').value, $('setting-retries').value]"), [False, "表", "草稿", "7"])
        self.assertEqual(self.counts(), ["1", "1", "1"])
        self.assertIn("年度数据 / 人口 / 表一", self.page.text("pf-table-list"))       # 网站的原文不翻译 / original names stay
        # 英文界面里除了原文，看不到中文 / in English there is no Chinese except the original texts
        chinese = """document.all().filter((x) => x.tagName === '#TEXT' && /[\\u4e00-\\u9fff]/.test(x.text)).filter((x) => {
            for (let n = x; n; n = n.parentElement) { if ('data-raw-source' in n.attributes || n.tagName === 'SCRIPT' || n.attributes.id === 'btn-lang-toggle' || n.attributes.id === 'setting-language' || n.attributes.id === 'toast-region') return false; }
            return true; }).map((x) => x.text)"""
        self.assertEqual(self.page.run(chinese), [])
        for route in ("overview", "tasks", "raw", "schedules", "settings"):
            self.page.go(route)
            self.assertEqual((route, self.page.run(chinese)), (route, []))
        # 重新打开还是英文，换一个浏览器也是 / still English after a reload, and in another browser
        self.assertEqual(self.open({"nbs_page": "raw", "nbs_lang": "en"}).text("topbar-page-title"), "Raw Data")
        self.assertEqual(self.open().text("topbar-page-title"), "Overview")


    def test_every_reason_has_chinese_words(self):
        # 从程序里找出全部会写给网页看的英文原因，每一条都要有中文 / every reason in the program must have Chinese words
        texts = ["Blocked: The answer of the website cannot be understood, maybe access is restricted (ConnectionError: unknown)",
                 "the program ended unexpectedly", "Ctrl+C", "the next step failed, see the log", "ReadTimeout", "ConnectionError", "Status Code: 503",
                 "Website message: busy (success: False)", "Unexpected response structure", "Response has no data",
                 "12 cells are not known", "12 cells are missing, the cause is not known",
                 "100 cells are outside the declared range, the website wrote that the indicator begins later or has ended",
                 "not in the response", "not in the response, the website only wrote the year in which the indicator ends", "296 cells before 198601SS are not offered by the website, the first period with a value is 201301SS",
                 "1948 was not asked for, the table must be fetched again", "root_id is not the same as in the catalog", "the version is not finished", "version.json.gz is damaged: ValueError: wrong version",
                 "version.json.gz: the times do not match the responses", "version.json.gz lists 2 files, but 3 are needed", "files that are not needed: 009.json.gz",
                 "without the list of indicators, the other responses cannot be checked", "the old file is damaged: ValueError: wrong table",
                 "old file: the requests and the original responses were not saved", "Conflict: another file with the same time is in the database",
                 "response 001 is missing: the file is not there", "response 002 is damaged: the file was changed after it was saved",
                 "response 002 is empty: the response has no content", "3 tables of the plan are not in the catalog any more",
                 "ServiceError: No table of this plan is in the saved catalog", "2 of these tables are already in task 5, which is not finished",
                 "settings.json is damaged. Repair it, or restore the defaults on the settings page"]
        for file, errors in (("fetcher.py", {"RequestFailed"}), ("storage.py", {"ValueError"}), ("client.py", {"Blocked", "StopCrawling"}), ("tasks.py", {"Blocked", "RequestFailed", "NotReplaced"})):
            for node in ast.walk(ast.parse((HERE / file).read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and getattr(node.func, "id", None) in errors and node.args:
                    text = node.args[0]
                    if isinstance(text, ast.Constant):
                        texts.append(f"{node.func.id}: {text.value}")
                    elif isinstance(text, ast.JoinedStr):
                        said = "".join(x.value if isinstance(x, ast.Constant) else "1" for x in text.values)
                        texts.append(f"{node.func.id}: " + said.replace("cannot be used: 1", "cannot be used: wrong table").replace("is damaged: 1: 1", "is damaged: ValueError: wrong list").replace("is kept: 1", "is kept: 2 cells are missing, the cause is not known"))
        unread = "NotReplaced: The version 20261228_025244_064727 in use cannot be read, so a new version cannot be compared with it. Please check the files: ValueError: "
        texts += [unread + x for x in ("version.json.gz is missing", "001.json.gz was changed after it was saved", "version 20261228_025244_064727 is gone, its files are not there any more",
                                       "version.json.gz is damaged: BadGzipFile: Not a gzipped file (b'no')")][:3]
        texts += [unread.replace("version 20261228_025244_064727 in use", "list of versions") + "history/年度数据/t1.json.gz is damaged: ValueError: wrong list"]
        texts += ["NotReplaced: The new version 2 is not used, the old one is kept: it was refused before, the table must be fetched again"]
        cells = "指标a 全国 2000YY, 指标b - 1999YY"
        texts += [f"NotReplaced: The new version 2026-12-28T10-00-00-000000 is not used, the old one is kept: {x}" for x in (
            f"12 old cells are missing: {cells} and 10 more", "1 whole periods are gone (2000YY to 2000YY)", f"3 values are empty or text now: {cells}",
            f"2 old cells are missing, 1 whole periods are gone (2000YY to 2000YY), 3 values are empty or text now: {cells} and 3 more")]
        self.assertGreater(len(texts), 60)
        for text in texts:
            with self.subTest(text):
                said = self.page.run(f"NBS_I18N_UTIL.reason({json.dumps(text)})")
                self.assertRegex(said, "[\u4e00-\u9fff]")
                self.assertNotIn("程序的原文", said)
                self.assertNotRegex(said, "cells|periods|values")
        # 不认识的照原文显示；双语的取一半；英文界面不变 / unknown ones stay as they are, "中文 / English" gives one half
        self.assertEqual(self.page.run("NBS_I18N_UTIL.reason('KeyError: x')"), "程序的原文：KeyError: x")
        self.assertEqual(self.page.run("NBS_I18N_UTIL.reason('PlanNotFoundError: 没有方案 / No plan')"), "没有方案")
        self.page.click("btn-lang-toggle")
        self.assertEqual(self.page.run("NBS_I18N_UTIL.reason('PlanNotFoundError: 没有方案 / No plan')"), "No plan")
        self.assertEqual(self.page.run("NBS_I18N_UTIL.reason('Empty response')"), "Empty response")

    def test_reasons_on_the_pages(self):
        # 任务、完整性和计划三处的原因，中文界面是中文，英文界面是英文 / the reasons at all three places follow the language
        self.bad = {"t1"}
        self.fetch("t1", "t3")
        plan = updates.save_plan("方案", {"tables": ["3:t1"]})
        schedule = updates.save_schedule({"name": "每周", "plan_id": plan["plan_id"], "frequency": "weekly", "day_of_week": 1, "hour": 3})
        updates.schedule_store().record_run_result(schedule["schedule_id"], status="skipped", error="1 of these tables are already in task 7, which is not finished")
        tasks.change("tasks", {"reason": "RequestFailed: Empty response"}, "id = 1")
        places = {"tasks": ["task-reason-text", "task-tables"], "raw": ["raw-reasons"], "schedules": ["schedules-list"]}
        chinese = {"task-reason-text": "网站返回了空内容", "task-tables": "网站返回了空内容", "raw-reasons": "个格子应有但缺失，原因无法确认", "schedules-list": "有 1 张表已经在没做完的任务 7 里"}
        english = {"task-reason-text": "Empty response", "task-tables": "Empty response", "raw-reasons": "cells are missing, the cause is not known", "schedules-list": "already in task 7"}
        for words, other in ((chinese, english), (english, chinese)):
            for route, names in places.items():
                self.page.go(route)
                for name in names:
                    with self.subTest(name, words=words[name]):
                        self.assertIn(words[name], self.page.text(name))
                        self.assertNotIn(other[name], self.page.text(name))
            self.page.click("btn-lang-toggle")


class TestTyping(TestPage):
    def test_answer_does_not_change_what_is_typed(self):
        # 查询还没回来就接着打字：新打的字要留着，最后按新的查 / typing on while an old answer comes: the text stays, and it is used
        self.fetch("t1")
        self.page.go("raw")
        self.page.run("globalThis.box = $('raw-filter-input'); box.put('1'); tick(300); box.value = '1.50'; box.dispatch('input'); null")
        self.assertEqual(self.page.run("[$('raw-filter-input').value, null]")[0], "1.50")
        self.assertIn("命中 2 个数值", self.page.text("raw-pagination-info"))      # 还是按“1”查的结果 / still the answer for "1"
        self.page.run("tick(300); null")
        self.assertEqual(self.page.run("$('raw-filter-input').value"), "1.50")
        self.page.run("box.value = '没有'; box.dispatch('input'); $('btn-raw-clear').click(); null")     # 刚打完就清空 / clear at once
        self.assertEqual(self.page.run("$('raw-filter-input').value"), "")
        self.page.run("tick(300); null")
        self.assertEqual(self.page.run("$('raw-filter-input').value"), "")


class TestTables(TestPage):
    def test_look_filter_and_compare(self):
        self.fetch("t1")
        self.texts = {"2025YY": "1.7", "2024YY": "", "2023YY": "--"}
        self.fetch("t1", refresh=True)
        asked = len(self.asked)
        self.page.go("raw")
        table = "$('raw-data-table').querySelectorAll('tr').map((r) => r.children.map((c) => c.textContent))"
        self.assertEqual(self.page.run(table), [["指标", "单位", "2025年", "2023年"], ["指标a ", "万人", "1.7", "--"], ["指标b ", "万人", "1.7", "--"]])
        self.assertIn("命中 4 个数值，在 2 行里；这个地区共 6 个", self.page.text("raw-pagination-info"))
        # 按数值找：提示的行数就是看到的行数 / search a value: the number of rows is what can be seen
        self.page.put("raw-filter-input", "1.7")
        self.assertIn("命中 2 个数值，在 2 行里", self.page.text("raw-pagination-info"))
        self.assertEqual(self.page.run(table), [["指标", "单位", "2025年"], ["指标a ", "万人", "1.7"], ["指标b ", "万人", "1.7"]])
        self.page.put("raw-filter-input", "")
        self.assertEqual(self.page.text("raw-meta-not-offered"), "0")
        self.assertIn("个格子应有但缺失，原因无法确认", self.page.text("raw-reasons"))
        self.assertIn("说明a", self.page.text("raw-notes"))
        self.page.put("raw-from-select", "2023YY")
        self.page.put("raw-to-select", "2024YY")
        self.assertEqual(self.page.run(table)[0], ["指标", "单位", "2023年"])
        self.page.put("raw-view-select", "rows")
        self.page.put("raw-indicator-select", "b")
        self.assertEqual(self.page.run(table)[1:], [["指标b ", "全国", "2024年", "空值", "万人"], ["指标b ", "全国", "2023年", "--", "万人"]])
        self.page.click("btn-raw-clear")
        self.assertEqual(len(self.page.run(table)), 7)
        self.page.click("btn-compare")
        self.assertIn("新增 0 格，消失 0 格，数值改动 2 格，没变 4 格", self.page.text("compare-result"))
        self.assertIn("1.501.7", self.page.text("compare-result"))        # 原来 1.50，现在 1.7 / before and after
        self.page.run("$('raw-version-select').put($('raw-version-select').options[1].own); null")
        self.assertIn("1.50", self.page.text("raw-data-table"))
        self.assertEqual(len(self.asked), asked)

    def test_several_areas(self):
        # 验收场景：同时看北京、上海、广东的几个月 / look at three provinces and some months together
        texts = {"202603MM": "3.1", "202602MM": "2.1", "202601MM": "1.1", "202512MM": ""}
        self.request.side_effect = lambda method, url, params=None, json=None, **_: \
            ok({"list": INDICATORS, "total": 2}) if params else ok(values({"code": "4", "id": "t1"}, json["indicatorIds"], texts))
        with contextlib.redirect_stdout(io.StringIO()):
            tasks.run_task(tasks.create_task(service.resolve({"tables": ["4:t1"]})))
        self.page.go("raw")
        self.page.put("raw-view-select", "rows")
        for code in ("110000000000", "310000000000", "440000000000", "310000000000"):
            self.page.put("raw-area-select", code)
        self.page.put("raw-from-select", "202601MM")
        self.page.put("raw-to-select", "202603MM")
        self.assertEqual(self.page.text("raw-area-chosen"), "北京市 ×上海市 ×广东省 ×")
        self.assertIn(f"筛选命中 {2 * 3 * 3} 个数值，整表共 {2 * 31 * 4} 个", self.page.text("raw-pagination-info"))
        self.page.press("raw-area-chosen", "上海市 ×")
        self.assertIn(f"筛选命中 {2 * 2 * 3} 个数值", self.page.text("raw-pagination-info"))
        # 原表一次只看一个地区 / the table shows one area
        self.page.put("raw-view-select", "grid")
        self.assertEqual((self.page.run("$('raw-area-select').value"), self.page.text("raw-area-chosen")), ("110000000000", ""))
        self.page.click("btn-raw-clear")
        self.page.put("raw-view-select", "rows")
        self.assertIn(f"筛选命中 {2 * 31 * 4} 个数值", self.page.text("raw-pagination-info"))


class TestDamagedVersion(TestPage):
    """
    The version that the page opens first is damaged. 网页一打开就要看的那个版本坏了。
    """
    def test_first_opening(self):
        # 第一次打开就要写明不完整和原因，不能停在“—”，也不能还说“读取中” / at once "incomplete" and the reason, not "—" and not "loading"
        self.fetch("t1")
        table = service.find_table("3:t1")
        path = table["path"]
        for content, chinese in ((b"broken", "version.json.gz 已损坏：不是正常的 gzip 文件，内容读不出"),
                                 (gzip.compress(b"{"), "version.json.gz 已损坏：内容不是正常的 JSON"),
                                 (gzip.compress(b"x" * 99)[:20], "version.json.gz 已损坏：文件不完整，后面的内容不见了")):
            (storage.list_versions(table)[0] / storage.LAST_FILE).write_bytes(content)
            for remembered, status, text in (({}, "不完整", chinese), ({"nbs_lang": "en"}, "Incomplete", "version.json.gz is damaged: ")):
                with self.subTest(text, status=status):
                    page = self.open(remembered)
                    page.go("raw")
                    self.assertEqual(page.text("raw-meta-complete"), status)
                    self.assertIn(text, page.text("raw-reasons"))
                    self.assertNotRegex(page.text("raw-data-table"), "读取中|Loading")
                    # 表格处也要写明打不开和原因，提示消失后还看得到 / the place of the table says it too, it stays after the message is gone
                    self.assertNotRegex(page.text("raw-data-table"), "没有符合条件|Nothing matches")
                    self.assertIn("这个版本打不开" if status == "不完整" else "This version cannot be opened", page.text("raw-data-table"))
                    self.assertIn(text, page.text("raw-data-table"))
                    self.assertIn(path, page.toasts())
                    self.assertNotIn("3:t1", page.toasts())
                    if status == "不完整":
                        self.assertIn(f"{path}：保存的文件损坏，不能显示：{chinese}", page.toasts())
                        self.assertNotRegex(page.toasts(), "is damaged|Error|程序的原文")
                    else:
                        self.assertNotRegex(page.toasts().replace(path, ""), "[\u4e00-\u9fff]")

    def test_messages_that_name_a_file(self):
        # 提示里带的原因也是中文 / the reason inside a message is Chinese too
        for message in ("Table 3:t1: Conflict: another file with the same time is in the database", "Not in any saved catalog: 3:t1",
                        "history/x/t1.json.gz is damaged: error: Error -3 while decompressing data: invalid block type",
                        "ValueError: 001.json.gz is damaged: UnicodeDecodeError: 'utf-8' codec cannot decode", "FileNotFoundError: [Errno 2] No such file", "PermissionError: [Errno 13] x",
                        "The version 2026 in use cannot be read, so a new version cannot be compared with it. Please check the files: ValueError: version 2026 is gone: "
                        "the database has a version that was fetched at this time, but its files are not there any more",
                        "Nobody knows whether the version 2026 was ever finished: version.json.gz is missing and there is no record of it. It may be the one in use, "
                        "so a new version cannot be compared with it. See the README for what to do with: archive/x/t1/2026",
                        "Cannot rebuild the index while the version history is damaged: history/x/t1.json.gz is damaged: BadGzipFile: x",
                        "The list of saved versions cannot be written in /data/history, so nothing is fetched: PermissionError: x",
                        "12 cells are missing, the cause is not known: the start date of indicator 指标a (a) cannot be read: \"2020/01/01\" and 2 more",
                        "the end date of indicator 指标a (a) cannot be read: 12345"):
            with self.subTest(message):
                said = self.page.run(f"NBS_I18N_UTIL.reason({json.dumps(message)})")
                self.assertNotRegex(said, "程序的原文|Error|cannot|damaged|missing| is | the ")
                self.assertRegex(said, "[\u4e00-\u9fff]")
        self.assertIn('指标“指标a (a)”的结束日期读不懂，原文是 12345', said)


class TestAccepting(TestPage):
    """
    A new version without 2023, and with "--" for 2025, is not used until the user accepts it on the page
    新版本少了 2023 年，2025 年变成 --：用户在网页上确认以后才换上。
    """
    def setUp(self):
        super().setUp()
        self.texts = {"2025YY": "1.50", "2024YY": "2.5", "2023YY": "3.5"}
        self.fetch("t1")
        self.table = service.find_table("3:t1")
        self.old = self.in_use()
        self.old_files = self.files(self.old)
        self.texts = {"2025YY": "--", "2024YY": "2.5"}
        self.fetch("t1", refresh=True)
        self.asked_before = len(self.asked)

    def in_use(self):
        return storage.load_good(self.table)[0]["version"]

    def files(self, version):
        return {p.name: p.read_bytes() for p in (storage.table_folder(self.table) / version).iterdir()}

    def rows(self):
        return self.page.run("$('refused-table').querySelectorAll('tr').map((r) => r.children.map((c) => c.textContent))")

    def hidden(self, name):
        return self.page.run(f"$('{name}').hidden")

    def test_look_cancel_confirm(self):
        self.page.go("tasks")
        self.assertIn("少了旧版本已有的 2 个格子，整期不见的有 1 期（2023YY 到 2023YY），2 个数值变成了空值或文字", self.page.text("task-tables"))
        self.page.press("task-tables", "查看少了什么")
        self.assertEqual((self.hidden("page-raw"), self.hidden("refused-card"), self.hidden("refused-loading")), (False, False, True))
        self.assertIn("共少了 4 格：格子不见了 2 个，数值变成空值或文字 2 个", self.page.text("refused-counts"))
        self.assertEqual((self.page.text("refused-periods-title"), self.page.text("refused-periods")), ("涉及 2 个期间，其中整期不见的有 1 个", "2023年 (2)、2025年 (2)"))
        self.assertEqual((self.page.text("refused-indicators"), self.page.text("refused-areas")), ("指标a (2)、指标b (2)", "全国 (4)"))
        self.assertEqual([x[2:] for x in self.rows()], [["期间", "原来", "现在"], ["2023年", "3.5", "没有这一格"], ["2023年", "3.5", "没有这一格"]])
        self.page.put("refused-kind", "emptied")
        self.assertEqual([x[2:] for x in self.rows()[1:]], [["2025年", "1.50", "--"]] * 2)
        self.assertIn("没有换上", self.page.text("raw-version-select"))
        # 没点确认，或者点了取消：什么都不变 / without the confirmation, or after "cancel", nothing changes
        self.assertTrue(self.hidden("refused-confirm"))
        self.page.click("btn-refused-confirm")
        self.page.click("btn-refused-accept")
        self.assertIn("接受只表示同意换上，不代表数据完整", self.page.text("refused-confirm-text"))
        self.page.click("btn-refused-cancel")
        self.assertEqual((self.hidden("refused-confirm"), self.hidden("btn-refused-accept"), self.in_use()), (True, False, self.old))
        self.assertEqual([x for x in self.page.sent if x.endswith("/accept")], [])
        # 切换语言时，清单和没回答的确认都留着 / the list and the open question stay when the language changes
        self.page.click("btn-refused-accept")
        self.page.click("btn-lang-toggle")
        self.assertIn("4 cells are lost: 2 cells are gone, 2 values became empty or text.", self.page.text("refused-counts"))
        self.assertEqual(([x[2:] for x in self.rows()[:1]], self.hidden("refused-confirm")), ([["Period", "Before", "After"]], False))
        self.assertIn("The old version fetched at", self.page.text("refused-confirm-text"))
        self.assertNotRegex(self.page.text("refused-confirm"), "[\u4e00-\u9fff]")
        # 确认以后马上不能取消、不能再点 / right after the confirmation nothing can be cancelled or clicked again
        during = self.page.run("""for (let i = 0; i < 3; i += 1) $('btn-refused-confirm').click();
            const seen = [$('btn-refused-cancel').disabled, $('btn-refused-confirm').disabled, $('refused-confirm').hidden, $('refused-loading').hidden, $('refused-loading').textContent];
            $('btn-refused-cancel').click(); seen""")
        self.assertEqual(during[:4], [True, True, False, False])
        self.assertIn("Switching, please wait", during[4])
        self.assertTrue(self.hidden("refused-loading"))
        self.assertEqual(sum(x.endswith("/accept") for x in self.page.sent), 1)
        self.assertNotEqual(self.in_use(), self.old)
        self.assertEqual((self.hidden("refused-card"), self.files(self.old)), (True, self.old_files))
        self.assertIn("The new version is in use", self.page.toasts())
        self.assertIn("Losses accepted by the user", self.page.text("raw-reasons"))
        self.page.click("btn-lang-toggle")
        self.assertIn("少了 2 个格子，2 个数值变成空值或文字。接受不代表完整", self.page.text("raw-reasons"))
        self.assertEqual(len(self.asked), self.asked_before)         # 全程没有联网 / no request at all

    def test_version_has_changed(self):
        # 看清单以后又来了一个新版本：确认无效，页面换成新的清单，要重新确认 / another version came after looking: nothing is accepted, look again
        self.page.go("raw")
        self.page.click("btn-refused-accept")
        self.texts = {"2025YY": "1.50"}
        self.fetch("t1", refresh=True)
        self.page.click("btn-refused-confirm")
        self.assertIn("两个版本里有一个已经变了", self.page.toasts())
        self.assertRegex(self.page.toasts(), "没有换上，现在用的仍是 .* 抓到的旧版本")
        self.assertEqual((self.in_use(), self.hidden("refused-confirm"), self.hidden("refused-card")), (self.old, True, False))
        self.assertIn("格子不见了 4 个", self.page.text("refused-counts"))
        self.page.click("btn-refused-accept")
        self.page.click("btn-refused-confirm")
        self.assertEqual((self.in_use() == self.old, self.hidden("refused-card")), (False, True))

    def lose_the_answer(self, before=None, after=None):
        """
        The connection breaks while the page waits for the answer to "accept". before: run instead of the request, after: after it.
        网页等“接受”的回答时断线。before 是代替这次请求做的事，after 是请求做完以后的事。
        """
        real = self.page.ask

        def ask(message):
            if message["fetch"].endswith("/accept"):
                if before:
                    before()
                else:
                    real(message)
                    if after:
                        after()
                return {"offline": True}
            return real(message)
        self.page.ask = ask
        self.page.go("raw")
        self.page.click("btn-refused-accept")
        self.page.click("btn-refused-confirm")

    def test_connection_lost_after_the_switch(self):
        self.lose_the_answer()
        self.assertNotEqual(self.in_use(), self.old)
        self.assertRegex(self.page.toasts(), "已换上新版本，现在用的是 .* 抓到的版本")
        self.assertEqual((self.hidden("refused-card"), self.hidden("refused-loading")), (True, True))

    def test_history_damaged_after_looking(self):
        # 看过清单以后版本记录坏了：后端有回应，不能说“问不到后端”，也没有换上
        # the list of versions is damaged after looking: the backend answers, so the page must not say that it does not
        self.page.go("raw")
        self.page.click("btn-refused-accept")
        history = storage.history_file(self.table)
        good = history.read_bytes()
        history.write_bytes(b"broken")
        self.page.click("btn-refused-confirm")
        said = self.page.toasts()
        self.assertIn("后端有回应，但说不清现在用的是哪个版本", said)
        self.assertNotRegex(said, "问不到后端|已换上|undefined")
        # 写明表名，原因也是中文 / with the name of the table, the reason is Chinese too
        self.assertIn(f"{self.table['path']}：后端有回应", said)
        self.assertIn("已损坏：不是正常的 gzip 文件", said)
        self.assertNotRegex(said, "3:t1|BadGzip|is damaged")
        self.assertEqual((self.hidden("refused-loading"), self.page.run("$('btn-refused-cancel').disabled")), (True, False))
        history.write_bytes(good)
        self.assertEqual((self.in_use(), self.files(self.old)), (self.old, self.old_files))

    def test_two_pages_confirm(self):
        # 另一个页面正在换，这个页面又确认一次：被挡回来以后要等那次换完，不能说没有换上
        # another page is switching and this one confirms too: it is turned away, waits for the other one, and never says that nothing was switched
        self.page.go("raw")
        shown = service.show_refused(self.table)
        self.page.click("btn-refused-accept")
        with lock.only_one():
            service.count_switch(self.table, 1)
            self.page.click("btn-refused-confirm")
            self.assertTrue(service.show_in_use(self.table)["switching"])
            self.assertEqual((self.hidden("refused-loading"), "没有换上" in self.page.toasts()), (False, False))
        service.accept_refused(self.table, self.old, shown["new"]["version"], shown["stamp"], True)
        service.count_switch(self.table, -1)
        self.page.run("tick(5000); null")
        self.assertRegex(self.page.toasts(), "已换上新版本，现在用的是 .* 抓到的版本")
        self.assertNotIn("没有换上", self.page.toasts())
        self.assertFalse(service.show_in_use(self.table)["switching"])

    def test_another_page_was_faster(self):
        # 另一个页面已经换上了同一个版本：只说现在用的是哪个，不说没有换上 / another page has switched to the same version already: no error is shown
        self.page.go("raw")
        shown = service.show_refused(self.table)
        self.page.click("btn-refused-accept")
        service.accept_refused(self.table, self.old, shown["new"]["version"], shown["stamp"], True)
        self.page.click("btn-refused-confirm")
        self.assertRegex(self.page.toasts(), "已换上新版本，现在用的是 .* 抓到的版本")
        self.assertNotRegex(self.page.toasts(), "没有换上|已经变了")

    def test_connection_lost_before_the_switch(self):
        self.lose_the_answer(before=lambda: None)
        self.assertEqual(self.in_use(), self.old)
        self.assertRegex(self.page.toasts(), "没有换上，现在用的仍是 .* 抓到的旧版本")
        # 可以重新确认 / it can be confirmed again
        self.assertEqual((self.hidden("refused-card"), self.hidden("refused-confirm"), self.page.run("$('btn-refused-accept').disabled")), (False, True, False))

    def test_connection_lost_while_switching(self):
        # 断线时后端还没换完：等它换完再说结果 / the backend is still switching: wait for the end
        self.lose_the_answer(before=lambda: service.count_switch(self.table, 1))
        self.assertEqual((self.hidden("refused-loading"), self.page.run("$('btn-refused-cancel').disabled"), "没有换上" in self.page.toasts()), (False, True, False))
        shown = service.show_refused(self.table)
        service.accept_refused(self.table, self.old, shown["new"]["version"], shown["stamp"], True)
        service.count_switch(self.table, -1)
        self.page.run("tick(5000); null")
        self.assertRegex(self.page.toasts(), "已换上新版本，现在用的是 .* 抓到的版本")
        self.assertTrue(self.hidden("refused-loading"))

    def test_backend_is_gone(self):
        # 一直问不到：说不知道，不猜 / the backend never answers: say that nobody knows
        def stop():
            self.page.offline = True
        self.lose_the_answer(before=stop)
        self.page.run("for (let i = 0; i < 20; i += 1) setTimeout(() => {}, 1e9); null")
        for _ in range(20):
            self.page.run("tick(5000); null")
        self.assertIn("不知道有没有换上", self.page.toasts())
        self.assertNotRegex(self.page.toasts(), "已换上新版本|仍是")
        self.assertTrue(self.hidden("refused-loading"))

    def test_other_table_shows_no_list(self):
        self.fetch("t3")
        self.page.go("raw")
        self.page.put("raw-table-select", "3:t1")
        self.assertFalse(self.hidden("refused-card"))
        self.page.click("btn-refused-accept")
        self.page.put("raw-table-select", "3:t3")
        self.assertTrue(self.hidden("refused-card"))
        # 换回来：没回答的确认不会留着 / back again: the open question is gone
        self.page.put("raw-table-select", "3:t1")
        self.assertEqual((self.hidden("refused-card"), self.hidden("refused-confirm")), (False, True))

    def test_refused_by_the_backend(self):
        # 看过清单以后正在用的版本坏了：后端不接受，提示写明表名，原因是中文 / the version in use is damaged after looking: the message names the table, in Chinese
        self.page.go("raw")
        self.page.click("btn-refused-accept")
        storage.history_file(self.table).unlink()
        (storage.table_folder(self.table) / self.old / storage.LAST_FILE).write_bytes(b"broken")
        self.page.click("btn-refused-confirm")
        said = self.page.toasts()
        self.assertIn(f"{self.table['path']}：这个版本不能接受：正在用的版本 {self.old} 读不出", said)
        self.assertIn("version.json.gz 已损坏：不是正常的 gzip 文件", said)
        self.assertNotRegex(said, "3:t1|cannot be read|Error|BadGzip|程序的原文")

    def test_cannot_be_accepted(self):
        folder = storage.all_versions(self.table)[0]
        (folder / "009.json.gz").write_bytes(b"x")
        self.page.go("raw")
        self.assertIn("这个版本不能接受：", self.page.text("refused-problem"))
        self.assertEqual((self.hidden("refused-problem"), self.hidden("btn-refused-accept")), (False, True))


class TestSchedulesAndSettings(TestPage):
    def test_schedule(self):
        plan = updates.save_plan("方案甲", {"tables": ["3:t1", "3:t2"]})
        self.page.go("schedules")
        self.page.click("btn-save-schedule")
        self.assertEqual(updates.list_schedules(), [])         # 没有名字 / no name
        # 保存前就说明会访问网站多少张表；换成补缺会提醒拿不到新一期 / it says how many tables are fetched before saving, and warns about "fill"
        note = lambda: self.page.text("sched-mode-note")
        self.assertIn("重新抓取方案里的 2 张表，不再弹窗。保存计划就表示同意", note())
        self.page.click("btn-lang-toggle")
        self.assertIn("the website is visited and the 2 tables of the plan are fetched again, without asking", note())
        self.page.click("btn-lang-toggle")
        self.page.put("sched-mode", "fill")
        self.assertIn("拿不到新一期的数据", note())
        self.page.put("sched-mode", "refresh")
        self.page.put("sched-name", "每月更新")
        self.page.put("sched-frequency", "monthly")
        self.page.put("sched-monthday", "31")
        self.page.put("sched-time", "04:05")
        self.page.click("btn-save-schedule")
        s = updates.list_schedules()[0]
        self.assertEqual([s[k] for k in ("name", "plan_id", "frequency", "day_of_month", "day_of_week", "hour", "minute", "mode", "enabled")],
                         ["每月更新", plan["plan_id"], "monthly", 31, None, 4, 5, "refresh", True])
        self.assertIn("每月 31 日 04:05", self.page.text("schedules-list"))
        self.page.press("schedules-list", "修改")
        self.page.run("$('sched-enabled').click(); null")
        self.page.click("btn-save-schedule")
        self.assertFalse(updates.list_schedules()[0]["enabled"])
        self.page.press("schedules-list", "立即更新")
        self.assertEqual((self.page.text("pf-plan-name"), tasks.list_tasks()), ("方案甲", []))
        self.page.click("btn-preflight-cancel")
        self.assertIn("只有一份目录", self.page.text("schedules-diff-list"))
        self.page.press("schedules-catalogs", "查看")
        self.assertIn("年度数据 / 人口 / 分类 / 表三", self.page.text("schedules-catalogs"))
        self.page.press("schedules-list", "删除")
        self.page.press("schedules-list", "再点一次确认删除")
        self.assertEqual(updates.list_schedules(), [])

    def test_disk_is_full_when_the_time_comes(self):
        # 只有数据盘写满：计划卡片说的按钮，卡片上真的有 / only the disk with the data is full: the card names a button that it really has
        plan = updates.save_plan("方案甲", {"tables": ["3:t1"]})
        updates.save_schedule({"name": "每周", "plan_id": plan["plan_id"], "frequency": "weekly", "day_of_week": 1, "hour": 3})
        store, later = updates.ScheduleStore, dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=8)
        full = sqlite3.OperationalError("database or disk is full")
        full.sqlite_errorcode = sqlite3.SQLITE_FULL
        with patch.object(updates, "ScheduleStore", lambda path: store(path, clock=lambda: later)), \
                patch.object(tasks, "create_task", side_effect=full), contextlib.redirect_stdout(io.StringIO()):
            updates.run_due()
        self.assertEqual(updates.list_schedules()[0]["last_status"], "failed")
        self.page.go("schedules")
        for words, label, other in (("磁盘空间不足，这次更新没有开始。请先腾出空间，再点“立即更新”", "立即更新", "继续"),
                                    ("The disk is full, so this update did not start. Make free space first, then click “Update now”", "Update now", "Continue")):
            self.assertIn(words, self.page.text("schedules-list"))
            self.assertNotIn(other, self.page.text("schedules-list"))
            self.assertTrue(self.page.run(f"Boolean(buttonIn('schedules-list', '{label}'))"))
            self.page.click("btn-lang-toggle")

    def test_old_schedule_that_only_fills(self):
        # 以前存的补缺计划不会自动改，列表里提醒可以换 / an old schedule is not changed, the list says that it can be
        plan = updates.save_plan("方案甲", {"tables": ["3:t1"]})
        updates.save_schedule({"name": "旧计划", "plan_id": plan["plan_id"], "frequency": "weekly", "day_of_week": 1, "hour": 3, "mode": "fill"})
        self.page.go("schedules")
        self.assertIn("这个计划只补缺，拿不到新一期的数据", self.page.text("schedules-list"))
        self.page.press("schedules-list", "修改")
        self.assertEqual(self.page.run("$('sched-mode').value"), "fill")
        self.page.click("btn-save-schedule")
        self.assertEqual(updates.list_schedules()[0]["mode"], "fill")
        self.page.press("schedules-list", "修改")
        self.page.put("sched-mode", "refresh")
        self.page.click("btn-save-schedule")
        self.assertEqual(updates.list_schedules()[0]["mode"], "refresh")
        self.assertNotIn("这个计划只补缺", self.page.text("schedules-list"))

    def test_settings(self):
        self.page.go("settings")
        self.page.put("setting-interval-min", "1")
        self.page.click("btn-save-settings")
        self.assertIn("最短至少 2 秒", self.page.toasts())
        self.assertTrue(self.page.run("$('setting-interval-min').classList.contains('input-wrong')"))
        self.assertEqual(pages.show_settings()["request_interval_min"], 2)
        self.page.put("setting-interval-min", "2.5")
        self.page.put("setting-default-mode", "refresh")
        self.page.run("$('setting-log-to-file').click(); null")
        self.page.click("btn-save-settings")
        saved = pages.show_settings()
        self.assertEqual([saved[k] for k in ("request_interval_min", "default_mode", "log_to_file")], [2.5, "refresh", False])
        # 重新打开，默认就是强刷，但仍要确认 / the default is refresh now, but it must still be confirmed
        self.page = self.open()
        self.page.go("catalog")
        self.expand()
        self.check("表一")
        self.page.click("btn-open-preflight")
        self.assertEqual((self.page.text("pf-mode-label"), self.page.run("$('btn-preflight-confirm').disabled")), ("强刷", True))
        self.page.click("btn-preflight-cancel")
        self.page.go("settings")
        self.page.click("btn-reset-settings")
        self.assertEqual((pages.show_settings()["default_mode"], self.page.run("$('setting-log-to-file').checked")), ("fill", True))


if __name__ == "__main__":
    unittest.main()
