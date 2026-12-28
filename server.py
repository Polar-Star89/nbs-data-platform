"""
The local web server. Only this computer can open it: python server.py, then open http://127.0.0.1:8000
本地网页服务，只有这台电脑能打开。功能都在 service.py、pages.py 和 updates.py，这里只负责把网页的请求转过去。

An answer is {"data": ...} or {"error": {"code", "field", "message"}}.
正常返回 {"data": ...}，出错返回 {"error": {"code", "field", "message"}}。
"""
import argparse
import json
import re
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pages
import service
import storage
import tasks
import updates
from preview import DEFAULT_PAGE_SIZE
from service import ServiceError

WEB = Path(__file__).resolve().parent / "web"
TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml", ".json": "application/json"}
MAX_BODY = 5_000_000        # 请求内容的上限，5 MB / the biggest request we accept
NOT_FOUND = {"UNKNOWN_TASK", "UNKNOWN_TABLE", "UNKNOWN_FOLDER", "UNKNOWN_DATABASE", "UNKNOWN_VERSION", "UNKNOWN_PREVIEW",
             "NOT_SAVED", "UNKNOWN_ADDRESS", "UNKNOWN_CATALOG", "PLAN_NOT_FOUND", "SCHEDULE_NOT_FOUND"}
CONFLICT = {"WRONG_STATUS", "NOT_FAILED", "PREVIEW_OUTDATED", "CONFIRM_REFRESH", "ALREADY_ACTIVE", "PLAN_IN_USE", "COMMAND_LINE_ONLY", "DUPLICATE_PLAN_NAME",
            "CONFIRM_ACCEPT", "CHANGED", "NOT_ACCEPTABLE", "BUSY", "NOT_WRITABLE"}
DAMAGED = {"DAMAGED", "HISTORY_NOT_SAVED", "CORRUPT_SETTINGS", "PLAN_STORE_CORRUPTED", "SCHEDULES_CORRUPTED"}     # 本机的文件坏了 / a file on this computer is damaged
CHOICES = ("periods", "areas", "indicators", "keyword")


def number(text, field):
    """
    A whole number in the address or the request
    地址或请求里的整数，不是就报错。
    """
    if not re.fullmatch("[0-9]{1,15}", str(text)):
        raise ServiceError("WRONG_TYPE", field, f"{field} must be a number")
    return int(text)


def get(body, name, kind, default=None):
    """
    One field of the request, with the right type
    取请求里的一项，并检查类型。
    """
    value = body.get(name, default)
    if value is not default and not isinstance(value, kind):
        raise ServiceError("WRONG_TYPE", name, f"{name} has the wrong type")
    return value


def preview(body, key):
    """
    Read the choice in the request, then show the values one by one
    取出请求里的筛选条件，返回逐个数值。
    """
    return pages.preview(key, get(body, "version", str), page=body.get("page", 1), page_size=body.get("page_size", DEFAULT_PAGE_SIZE),
                         **{name: body.get(name) for name in CHOICES})


def grid(body, key):
    """
    Read the choice in the request, then show the original table
    取出请求里的筛选条件，返回原表视图。
    """
    lists = {name: get(body, name, list) for name in ("periods", "indicators")}
    return pages.grid(key, get(body, "version", str), area=get(body, "area", str), keyword=get(body, "keyword", str), page=body.get("page", 1), **lists)


# 地址 -> 函数。函数的参数是地址里的部分，加上请求内容 / address -> function(parts of the address, request)
ROUTES = {
    ("GET", "/api/catalog/tree"): lambda body: service.catalog_tree(),
    ("POST", "/api/preflight"): lambda body: service.make_preview(
        body.get("selection"), body.get("mode", service.FILL), get(body, "name", str), get(body, "retry", int)),
    ("GET", "/api/overview"): lambda body: pages.overview(),
    # 网页任务列表走 service.list_tasks，避免把已退出程序留下的 running 当成仍在运行
    # use service.list_tasks so stale running rows from exited processes are never shown as running
    ("GET", "/api/tasks"): lambda body: service.list_tasks(number(body.get("limit", 20), "limit")),
    ("POST", "/api/tasks"): lambda body: {"task_id": service.submit(get(body, "preview_id", str), body.get("confirm_refresh", False))},
    ("GET", "/api/tasks/([0-9]{1,15})"): lambda body, n: service.get_task(int(n)),
    ("GET", "/api/tasks/([0-9]{1,15})/logs"):
        lambda body, n: tasks.get_logs(service.get_task(int(n))["id"], number(body.get("after", 0), "after")),
    ("POST", "/api/tasks/([0-9]{1,15})/([a-z]+)"): lambda body, n, action: service.control(int(n), action, get(body, "tables", list)),
    # 网站限制访问后停下的原因；只有用户点继续才解除 / why everything stopped, only the user can end it
    ("GET", "/api/block"): lambda body: service.show_block(),
    ("POST", "/api/block/resume"): lambda body: service.resume(body.get("time")),
    # 磁盘写满后停下的时间 / when everything stopped because the disk was full
    ("GET", "/api/disk"): lambda body: service.show_disk(),
    ("POST", "/api/disk/resume"): lambda body: service.resume_disk(body.get("time")),
    ("GET", "/api/tables"): lambda body: pages.saved_tables(),
    ("GET", "/api/tables/([^/]+)/versions"): lambda body, key: service.list_versions(key, pages.find_table(key)),
    # 内容变少、没有换上的新版本，和用户明确接受它 / a new version that was not used because it has less, and accepting it
    ("GET", "/api/tables/([^/]+)/refused"): lambda body, key: service.show_refused(
        pages.find_table(key), body.get("kind"), number(body.get("page", 1), "page")),
    ("GET", "/api/tables/([^/]+)/in-use"): lambda body, key: service.show_in_use(service.find_table(key)),
    ("POST", "/api/tables/([^/]+)/accept"): lambda body, key: service.accept_refused(
        pages.find_table(key), *(get(body, x, str) for x in ("old", "new", "stamp")), body.get("confirm")),
    ("GET", "/api/tables/([^/]+)/changes"): lambda body, key: pages.version_changes(key, body.get("old"), body.get("new")),
    # 筛选条件可能很长，所以用 POST，它也只读文件 / POST because the filters can be long, it only reads files too
    ("POST", "/api/tables/([^/]+)/preview"): preview,
    ("POST", "/api/tables/([^/]+)/grid"): grid,
    ("GET", "/api/plans"): lambda body: updates.list_plans(),
    ("POST", "/api/plans"): lambda body: updates.save_plan(body.get("name"), body.get("selection")),
    ("PUT", "/api/plans/([^/]+)"): lambda body, plan_id: updates.save_plan(body.get("name"), body.get("selection"), plan_id),
    ("DELETE", "/api/plans/([^/]+)"): lambda body, plan_id: updates.delete_plan(plan_id),
    ("GET", "/api/schedules"): lambda body: updates.list_schedules(),
    ("POST", "/api/schedules"): lambda body: updates.save_schedule(body),
    ("PUT", "/api/schedules/([^/]+)"): lambda body, schedule_id: updates.save_schedule(body, schedule_id),
    ("DELETE", "/api/schedules/([^/]+)"): lambda body, schedule_id: updates.delete_schedule(schedule_id),
    ("GET", "/api/catalog/changes"): lambda body: updates.catalog_changes(),
    ("GET", "/api/catalog/saved"): lambda body: updates.list_catalogs(),
    ("GET", "/api/catalog/saved/([^/]+)"): lambda body, file: updates.read_catalog(file),
    ("GET", "/api/settings"): lambda body: pages.show_settings(),
    ("PUT", "/api/settings"): lambda body: pages.save_settings(body),
    ("POST", "/api/settings/reset"): lambda body: pages.reset_settings(),
}


class Handler(BaseHTTPRequestHandler):
    """
    Answers one request of the page
    处理网页的一次请求。
    """
    def log_message(self, *args):
        """
        Do not print every request
        不在屏幕上显示每个请求。
        """

    def answer(self, status, content, kind="application/json"):
        """
        Send an answer to the page
        给网页发回答。
        """
        if kind == "application/json":
            content = json.dumps(content, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # 网页只能用本机的文件，不能连到别处 / the page can only use files from this server
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def error(self, status, code, field, message):
        """
        Send an error. The code never changes, the page can translate it.
        发回错误。code 固定不变，网页按它显示中英文。
        """
        self.answer(status, {"error": {"code": code, "field": field, "message": message}})

    def is_local(self):
        """
        Other websites open in the browser must not be able to use this server
        浏览器里打开的其他网站，不能借用这个服务。
        """
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in hosts and (origin is None or origin in {f"http://{h}" for h in hosts})

    def read_body(self):
        """
        The content of the request, it must be a JSON object
        读请求内容，必须是 JSON 对象。
        """
        size = number(self.headers.get("Content-Length") or 0, "Content-Length")
        if size > MAX_BODY:
            raise ServiceError("TOO_BIG", "body", "The request is too big")
        text = self.rfile.read(size)
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            raise ServiceError("WRONG_TYPE", "body", "The request must be JSON")
        try:
            body = json.loads(text or b"{}")
        except (ValueError, RecursionError):
            raise ServiceError("WRONG_TYPE", "body", "The request is not good JSON")
        if not isinstance(body, dict):
            raise ServiceError("WRONG_TYPE", "body", "The request must be an object")
        return body

    def handle_one(self):
        """
        Find the function for this address and send its result
        按地址找到对应的函数，返回结果。
        """
        address = urlsplit(self.path)
        if not self.is_local():
            return self.error(403, "NOT_LOCAL", "Host", "Only this computer can use the server")
        try:
            if not address.path.startswith("/api/"):
                return self.send_file(address.path)
            body = self.read_body() if self.command != "GET" else {k: v[-1] for k, v in parse_qs(address.query).items()}
            for (method, pattern), function in ROUTES.items():
                found = re.fullmatch(pattern, address.path)
                if found and method == self.command:
                    return self.answer(200, {"data": function(body, *[unquote(x) for x in found.groups()])})
            raise ServiceError("UNKNOWN_ADDRESS", "address", f"There is nothing at {self.command} {address.path}")
        except (BrokenPipeError, ConnectionResetError):
            pass        # 网页已经关了 / the page was closed
        except Exception as e:
            if storage.disk_is_full(e):     # 不管是哪一步写不进去，都说清楚是磁盘 / whatever could not be written, the reason is the disk
                return self.error(507, "DISK_FULL", None, storage.DISK_FULL)
            # 各个模块的错误都有 code 和 field，其他的是程序错误 / our own errors have a code and a field, others are bugs
            code = getattr(e, "code", None)
            if isinstance(code, str):
                status = 404 if code in NOT_FOUND else 409 if code in CONFLICT else 500 if code in DAMAGED else 400
                return self.error(status, code, getattr(e, "field", None), getattr(e, "message", str(e)))
            print(f"Error at {self.path}: {type(e).__name__}: {e}")
            self.error(500, "INTERNAL", "server", f"{type(e).__name__}: {e}")

    do_GET = do_POST = do_PUT = do_DELETE = handle_one

    def send_file(self, path):
        """
        Send a file of the page. Nothing outside the web folder can be read.
        返回网页文件，只能读 web 文件夹里面的。
        """
        path = unquote(path)
        if "\0" in path:
            return self.error(404, "UNKNOWN_ADDRESS", "address", "There is no such page")
        file = (WEB / path.lstrip("/")).resolve() if path != "/" else WEB / "index.html"
        if self.command != "GET" or not file.is_relative_to(WEB) or not file.is_file() or file.suffix not in TYPES:
            return self.error(404, "UNKNOWN_ADDRESS", "address", f"There is no page {path}")
        self.answer(200, file.read_bytes(), TYPES[file.suffix])


def make_server(port):
    """
    The server only listens on this computer
    建立服务，只有这台电脑能访问。
    """
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    return server


def main():
    """
    Start the server, the worker and the timer. Ctrl+C ends all three.
    启动网页服务、后台线程和定时器，按 Ctrl+C 一起结束。
    """
    parser = argparse.ArgumentParser(prog="server.py", allow_abbrev=False, description="Open the local web page.")
    parser.add_argument("--port", type=int, default=8000)
    port = parser.parse_args().port
    try:
        server = make_server(port)
    except (OSError, OverflowError) as e:
        print("Cannot start:", e)
        return 1
    try:
        tasks.recover()
    except (OSError, sqlite3.Error) as e:
        if not storage.disk_is_full(e):
            raise
        # 没做完的任务改不了状态，这时打开网页会显示错的情况，所以先不启动；什么文件都没有改 / the page would show a wrong status, so do not start. No file was changed
        server.server_close()
        print("Cannot start: The disk is full. Make free space first, then start again. The saved data is not damaged, and unfinished tasks can be continued after that. "
              "Do not delete anything in the data folder.")
        print("无法启动：磁盘空间不足。请先腾出空间，再重新启动。已保存的数据没有损坏，没做完的任务启动后可以继续。不要删除 data 文件夹里的文件。")
        return 1
    try:
        storage.remember_all()      # 旧程序没有记下有哪些版本，现在补上 / older programs did not write down which versions there are, so do it now
    except storage.HistoryNotSaved as e:        # 网页照样能看，任务会等着并写明原因 / the page can be used, the tasks wait and say why
        print(e)
    service.worker.before_task = pages.use_settings
    service.worker.start()
    updates.timer.start()
    print(f"Open http://127.0.0.1:{port} in the browser. Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping. A running task is paused and can be continued later.")
    finally:
        server.server_close()
        updates.timer.close()
        service.worker.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
