"""
What the command line, the web page and the timer can ask for. Every entrance uses the same functions,
so the same choice always gives the same tables. Nothing here waits for the website.
命令行、网页和定时任务共用的功能。各个入口用同样的函数，同样的选择得到同样的表。这里的函数都不等待网站。
"""
import contextlib
import functools
import threading
import uuid
from collections import Counter

import catalog
import completeness
import index
import original
import replacing
import storage
import tasks
from completeness import COMPLETE
from config import DATABASES
from lock import Busy, NotWritable, read_block

FILL, REFRESH = "fill", "refresh"       # 补缺、强制刷新 / fetch what is missing, fetch everything again
REUSABLE, NETWORK, NOT_SURE = "reusable", "network", "unknown"


class ServiceError(ValueError):
    """
    A wrong request. field: which part is wrong. code: never changes, a program can use it. The text is for people.
    请求有错。field 是哪一项错了，code 固定不变、给程序判断用，文字是给人看的。
    """
    def __init__(self, code, field, message):
        super().__init__(message)
        self.code, self.field = code, field

    def to_dict(self):
        """
        For the answer of the web server
        给网页服务返回的格式。
        """
        return {"code": self.code, "field": self.field, "message": str(self)}


# ---- 目录和选择 / the catalog and choosing ----

def catalog_tree():
    """
    The saved catalog as a tree: databases, folders and tables. A key is "database:id".
    已保存的目录树：库、分类和表。key 是“库编号:编号”。
    """
    return [database_tree(code) for code in DATABASES]


def database_tree(code):
    """
    The tree of one database. Without a saved tree, the tables of the old catalog.
    一个库的目录树。没有保存过树时，用旧目录里的表。
    """
    tree = next(catalog.good_trees(code), None)
    top = {"type": "database", "key": code, "name": DATABASES[code][0], "fetched_at": None, "children": []}
    if tree is None:
        # 还没有目录树，只有旧目录：表直接放在库下面 / only the old catalog: the tables are right under the database
        top["children"] = [{"type": "table", "key": f"{code}:{t['id']}", "name": t["path"].split(" / ")[-1], "path": t["path"]}
                           for t in catalog.load_tables(code) or []]
        return top
    nodes = catalog.read_nodes(tree)
    inside = {}
    for node_id, node in nodes.items():
        for parent, path, order in zip(node["parents"], node["paths"], node["orders"]):
            inside.setdefault(parent, []).append((order, node_id, path))

    def children(folder_id):
        found = []
        for _, node_id, path in sorted(inside.get(folder_id, [])):
            node = nodes[node_id]
            item = {"type": node["type"], "key": f"{code}:{node_id}", "name": node["name"].strip(), "path": path}
            if node["type"] == "folder":
                item.update(opened=node["opened"], children=children(node_id))
            found.append(item)
        return found
    # 最上层只有一个文件夹，就是库本身 / the only top folder is the database itself
    root = children("")[0]
    return {**top, "fetched_at": tree["fetched_at"], "root": root["key"], "children": root["children"]}


def all_items(items):
    """
    Every folder and table in the tree, one after another
    依次给出树里的每个分类和表。
    """
    for item in items:
        yield item
        yield from all_items(item.get("children", []))


def resolve(selection):
    """
    Turn a choice into a list of whole tables, in the order of the catalog, every table once.
    selection: {"databases": ["3"], "folders": ["3:id"], "tables": ["3:id"]}, every part can be left out.
    There is no way to choose periods, areas or single indicators.
    把选择变成整表清单，按目录顺序，每张表只出现一次。可以选库、分类或表，不能选期间、地区或单个指标。
    """
    if not isinstance(selection, dict):
        raise ServiceError("WRONG_TYPE", "selection", "The selection must be an object")
    for field, keys in selection.items():
        if field not in ("databases", "folders", "tables"):
            raise ServiceError("UNKNOWN_FIELD", field, f"Only whole databases, folders and tables can be chosen, not {field}")
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise ServiceError("WRONG_TYPE", field, f"{field} must be a list of texts")
    databases, folders, wanted = (set(selection.get(k, [])) for k in ("databases", "folders", "tables"))
    if not databases | folders | wanted:
        raise ServiceError("EMPTY_SELECTION", "selection", "Nothing is chosen")
    for code in databases - set(DATABASES):
        raise ServiceError("UNKNOWN_DATABASE", "databases", f"There is no database {code}")
    keys = set()
    for code in DATABASES:
        # 没有选到的库不用读 / databases that are not chosen are not read
        if code not in databases and not any(k.split(":")[0] == code for k in folders | wanted):
            continue
        for item in all_items([database_tree(code)]):
            if item["type"] == "table":
                if item["key"] in wanted or code in databases:
                    keys.add(item["key"])
                wanted.discard(item["key"])
            elif item["key"] in folders or (item.get("root") in folders and item.get("root")):
                folders -= {item["key"], item.get("root")}
                if item["type"] == "folder" and not item["opened"]:
                    raise ServiceError("FOLDER_NOT_OPENED", "folders", f"The tables in {item['path']} are not in the saved catalog")
                keys |= {x["key"] for x in all_items(item["children"]) if x["type"] == "table"}
    if folders:
        raise ServiceError("UNKNOWN_FOLDER", "folders", f"Not in the saved catalog: {', '.join(sorted(folders))}")
    if wanted:
        raise ServiceError("UNKNOWN_TABLE", "tables", f"Not in the saved catalog: {', '.join(sorted(wanted))}")
    if not keys:
        raise ServiceError("EMPTY_SELECTION", "selection", "There is no table in this selection")
    return [t for code in DATABASES for t in (catalog.load_tables(code) or []) if f"{code}:{t['id']}" in keys]


def find_table(key):
    """
    The table with this key in the catalog now
    按 key 找现在目录里的一张表。
    """
    try:
        return resolve({"tables": [key]})[0]
    except ServiceError as e:
        raise ServiceError(e.code, "table", str(e))


# ---- 预检和提交 / looking before starting ----

@functools.lru_cache(maxsize=1000)
def old_file_status(code, table_id, root_id, size, changed):
    """
    The old files are never changed, so the answer is kept while size and time are the same
    旧文件不会变，大小和时间一样时直接用上次的结论。
    """
    return completeness.check_old_file({"code": code, "id": table_id, "root_id": root_id})


def saved_status(conn, table):
    """
    What is saved for this table? Return (status, reasons, version, time), or None if nothing can be used.
    这张表保存了什么？返回（完整性，依据，版本，时间），没有能用的就返回 None。
    """
    # 和数据库冲突过的文件，任务会重新抓，预检也要这样算。没有冲突文件时不用读 / the task fetches a file with a conflict again, so say it here too
    if storage.has_conflict(table) and storage.load_checked(table)[1]:
        return None
    row = index.table_status(conn, table)
    if row:
        return None if row["problem"] else (row["status"], row["reasons"].split("\n") if row["reasons"] else [],
                                            row["version"], row["fetched_at"])
    path = storage.table_file(table)
    if not path.exists():
        return None
    stat = path.stat()
    report = old_file_status(table["code"], table["id"], table["root_id"], stat.st_size, stat.st_mtime_ns)
    return None if report["status"] == completeness.INCOMPLETE else (report["status"], report["reasons"], None, report["fetched_at"])


def preflight(selection, mode=FILL):
    """
    Look at the saved files and say what a task would do. No task is made and nothing is sent.
    reusable: complete, no request. network: missing or bad, or everything with refresh.
    unknown: a good file is there and will be used without a request, but nobody can prove that it is complete.
    Also unknown: the version in use cannot be read. Nothing is sent for it, and the table will fail until the user has checked it (damaged).
    The three numbers together are always the total.
    只看已保存的文件，预告任务会做什么，不建任务、不联网。
    reusable 可以完全复用；network 需要联网，包括缺少、损坏和强制刷新；
    unknown 有能用的文件，不会联网，但证明不了是否完整。正在用的版本读不出时也算这一类（damaged）：不会联网，
    这张表会失败，要用户先检查文件。三类加起来等于总数。
    """
    if mode not in (FILL, REFRESH):
        raise ServiceError("UNKNOWN_MODE", "mode", f"The mode must be {FILL} or {REFRESH}")
    found = []
    tables = resolve(selection)
    with contextlib.closing(index.open_index()) as conn:
        for table in tables:
            saved = saved_status(conn, table)
            doc, damaged = (None, None) if saved else replacing.load_in_use(table)
            # 只坏了 version.json.gz：补缺时用本地的响应恢复，不联网 / only version.json.gz is damaged: fill makes it again without a request
            local = mode == FILL and not saved and replacing.can_restore(table, doc) and not doc["late"]
            again = saved is None and not local or saved is not None and storage.LATE in saved[1]       # 没请求过 1948 年的要重抓 / without 1948 it is fetched again
            kind = NOT_SURE if damaged else NETWORK if again or mode == REFRESH else REUSABLE if saved and saved[0] == COMPLETE else NOT_SURE
            found.append({"key": f"{table['code']}:{table['id']}", "path": table["path"], "kind": kind,
                          "damaged": damaged or None, "saved": saved[0] if saved else None, "version": saved[2] if saved else None})
    return {"mode": mode, "databases": len({t["code"] for t in tables}), "total": len(found), "tables": found,
            **{kind: sum(t["kind"] == kind for t in found) for kind in (REUSABLE, NETWORK, NOT_SURE)}}


previews = {}       # 预检编号 -> 预检结果，程序重启后要重新预检 / after a restart, look again
previews_lock = threading.Lock()


def make_preview(selection, mode=FILL, name=None, retry=None):
    """
    A preflight that can be confirmed later with its id. name: the name of the plan.
    retry: the number of a task, then its failed tables are tried again in the same way as before.
    可以凭编号确认的预检。name 是方案名称。retry 是任务编号：按原来的方式重试它失败的表，selection 可以只选其中几张。
    """
    if retry is not None:
        task = get_task(retry)
        check_no_import(task)
        try:
            tasks.check_can_retry(retry, task["status"])
        except tasks.TaskError as e:
            raise ServiceError(e.code, "retry", str(e))
        failed = [f"{t['source']}:{t['table_id']}" for t in task["tables"] if t["status"] == tasks.FAILED]
        selection = selection or {"tables": failed}
        mode, name = REFRESH if task["refresh"] else FILL, task["name"]
        if not failed or set(selection) != {"tables"} or not set(selection["tables"]) <= set(failed):
            raise ServiceError("NOT_FAILED", "tables", f"These tables did not fail in task {retry}")
    preview = {"preview_id": uuid.uuid4().hex, "selection": selection, "name": name, "retry": retry, **preflight(selection, mode)}
    with previews_lock:
        previews[preview["preview_id"]] = preview
        for old in list(previews)[:-100]:       # 只留最近 100 个 / only keep the newest 100
            del previews[old]
    return preview


def seen(table):
    """
    What the user saw about one table in the preview. If any of it is different now, the preview is not valid any more.
    With refresh every table is fetched anyway, so its kind alone does not show that a saved file is gone.
    用户在预检里看到的一张表的情况，有一项变了，预检就作废。强制刷新时每张表都要联网，只看 kind 发现不了文件被删。
    """
    return tuple(table[k] for k in ("key", "kind", "damaged", "saved", "version"))


def submit(preview_id, confirm_refresh=False, source="web"):
    """
    Start the task of a preview. It returns at once, the background worker does the work.
    Confirming the same preview again gives the same task.
    按预检结果建立任务，马上返回，由后台运行。同一个预检确认几次，都是同一个任务。
    """
    with previews_lock:
        preview = previews.get(preview_id)
    if preview is None:
        raise ServiceError("UNKNOWN_PREVIEW", "preview_id", "Please look at the preview again")
    if preview["mode"] == REFRESH and confirm_refresh is not True:
        raise ServiceError("CONFIRM_REFRESH", "confirm_refresh", "Fetching everything again must be confirmed")
    tables = resolve(preview["selection"])
    try:
        # 已经确认过的，直接返回那个任务 / it was confirmed before, this is the same task
        task_id = tasks.find_request(preview_id)
        if task_id or preview.get("used"):
            return task_id or preview["retry"]
        # 目录或保存的文件变了，和预检时看到的不一样：要重新预检 / the catalog or the saved files have changed since the preview
        now = preflight(preview["selection"], preview["mode"])
        if [seen(t) for t in now["tables"]] != [seen(t) for t in preview["tables"]]:
            task_id = tasks.find_request(preview_id)        # 也可能是同时点的另一次确认已经开始了 / or another click at the same time has started it
            if task_id or preview.get("used"):
                return task_id or preview["retry"]
            raise ServiceError("PREVIEW_OUTDATED", "preview_id", "The catalog or the saved files have changed, please look at the preview again")
        if preview["retry"] is None:
            task_id = tasks.create_task(tables, preview["mode"] == REFRESH, source=source, queued=True, request_id=preview_id, name=preview["name"])
        else:
            task_id = preview["retry"]
            with previews_lock:     # 连续确认几次，只重试一次 / confirmed several times, tried again only once
                if not preview.get("used"):
                    tasks.retry_failed(task_id, [t["key"] for t in preview["tables"]], queued=True)
                    preview["used"] = True
    except tasks.TaskError as e:
        raise ServiceError(e.code, "tables", str(e))
    worker.wake()
    return task_id


# ---- 任务 / tasks ----

def get_task(task_id):
    """
    One task with the number of tables in each status
    一个任务，带上每种状态各有几张表。
    """
    task = tasks.get_task(task_id)
    if task is None:
        raise ServiceError("UNKNOWN_TASK", "task_id", f"There is no task {task_id}")
    # 每种状态各有几张表，加起来等于总数。任务停止后，没轮到的表算 stopped
    # how many tables have each status, together the total. In a stopped task the tables that are left are "stopped"
    task["tables"] = [{**t, "status": tasks.result_of(task, t)} for t in task["tables"]]        # 没入库的不算抓完 / not imported is not done
    counts = Counter(tasks.STOPPED if t["status"] == tasks.WAITING and task["status"] == tasks.STOPPED else t["status"] for t in task["tables"])
    return {**task, "counts": {s: counts[s] for s in (tasks.WAITING, tasks.RUNNING, tasks.DONE, tasks.REUSED, tasks.FAILED, tasks.STOPPED)}}


def check_no_import(task):
    """
    The background worker only fetches. A task that also imports would silently lose this step here.
    后台只负责抓取。带入库的任务如果在这里接着运行，会悄悄少做入库，所以只能用命令行继续。
    """
    if task["also_import"]:
        raise ServiceError("COMMAND_LINE_ONLY", "task_id", f"Task {task['id']} also imports, use python main.py --continue or --retry {task['id']}")


def control(task_id, action, names=None):
    """
    pause, continue, stop, or retry the failed tables. names: only retry these.
    暂停、继续、停止，或重试失败的表。names：只重试这几张。
    """
    if names is not None and not all(isinstance(name, str) for name in names):
        raise ServiceError("WRONG_TYPE", "tables", "tables must be a list of texts")
    if action in ("continue", "retry"):
        check_no_import(get_task(task_id))
    try:
        if action in ("pause", "stop"):
            tasks.ask_to(task_id, tasks.PAUSED if action == "pause" else tasks.STOPPED)
        elif action == "continue":
            tasks.put_in_queue(task_id)
        elif action == "retry":
            tasks.retry_failed(task_id, names, queued=True)
        else:
            raise ServiceError("UNKNOWN_ACTION", "action", f"There is no action {action}")
    except tasks.TaskError as e:
        raise ServiceError(e.code, "tables" if e.code == "NOT_FAILED" else "task_id", str(e))
    worker.wake()
    return get_task(task_id)


def show_block():
    """
    Why the queue has stopped, and how many tasks wait. None if it has not.
    队列为什么停下，有几个任务在等。没有停下时返回 None。
    """
    block = read_block()
    return block and {**block, "waiting": tasks.count_queue()}


def resume(since):
    """
    The user has seen this stop and says go on. since: its time.
    用户看到了这次停下的原因，并明确说继续。since 是那次的时间。
    """
    try:
        resumed = tasks.resume_queue(since)
    except NotWritable as e:        # 写不进去就还是停着 / it cannot be written, so everything is still stopped
        raise ServiceError("NOT_WRITABLE", "time", str(e))
    worker.wake()
    return {"resumed": resumed}


class Worker:
    """
    One background thread that runs the waiting tasks one after another.
    After the website has refused us, all tasks wait until the user says go on.
    一个后台线程，按顺序运行排队的任务，一次一个。网站限制访问后，所有任务都等着，直到用户明确说继续。
    """
    def __init__(self, before_task=lambda: None):
        self.before_task = before_task      # 每个任务开始前要做的事 / what to do before every task
        self.event = threading.Event()
        self.thread = None
        self.closing = False

    def start(self):
        """
        Start the thread
        启动后台线程。
        """
        self.closing = False
        self.thread = threading.Thread(target=self.loop, name="worker", daemon=True)
        self.thread.start()

    def wake(self):
        """
        There may be something to do, look at the line now
        可能有事可做，马上看一下队伍。
        """
        self.event.set()

    def close(self):
        """
        Pause the running task and end the thread. The task can go on after the next start.
        暂停正在运行的任务并结束线程，下次启动后可以继续。
        """
        self.closing = True
        for task_id in tasks.running_in_queue():
            with contextlib.suppress(tasks.TaskError):      # 刚好做完了 / it has just finished
                tasks.ask_to(task_id, tasks.PAUSED)
        self.wake()
        if self.thread:
            self.thread.join()
            self.thread = None

    def prepare(self, task_id):
        """
        Use the newest settings. If they are damaged, the task keeps its place and says why it does not start.
        使用最新的设置。设置文件坏了时，任务留在队伍里，并写明为什么没有开始。
        """
        try:
            self.before_task()
        except Exception:
            tasks.change("tasks", {"reason": "settings.json is damaged. Repair it, or restore the defaults on the settings page"},
                         "id = ? AND status = ?", task_id, tasks.WAITING)
            raise

    def loop(self):
        """
        Run the tasks until the server is closed
        一直运行排队的任务，直到服务关闭。
        """
        shown = None
        while not self.closing:
            self.event.clear()
            try:
                task_id = None if read_block() else tasks.next_in_queue()
                if task_id is not None:
                    self.prepare(task_id)
                    tasks.run_task(task_id, queued=True)
                    shown = None
                    continue
            except Busy:        # 命令行正在采集，过一会儿再试 / the command line is fetching, try again later
                pass
            except tasks.TaskPaused:    # 这个任务已离开队伍，看下一个 / this task has left the line, look at the next one
                continue
            except Exception as e:      # 原因已写进任务。等一会儿再试，不空转；同样的错误只显示一次 / the reason is in the task. Wait before the next try
                if isinstance(e, (NotWritable, storage.HistoryNotSaved)):      # 任务留在队伍里，写明为什么没有开始 / the task keeps its place and says why it does not start
                    tasks.change("tasks", {"reason": str(e)}, "id = ? AND status = ?", task_id, tasks.WAITING)
                if str(e) != shown:
                    print(f"Task stopped: {type(e).__name__}: {e}")
                shown = str(e)
            self.event.wait(5)


worker = Worker()


# ---- 原始数据 / the saved tables ----

def list_versions(key, table=None):
    """
    All saved versions of a table, the newest first. The version of the old file is "old".
    一张表保存过的全部版本，新的在前。旧文件的版本写作 old。
    """
    table = table or find_table(key)
    return [{"version": r["version"] or "old", "status": r["status"], "finished": r["finished"], "reasons": r["reasons"],
             # 没有的格子分三种：网站没有提供、已停更或超出声明范围、应有但缺失 / three kinds of cells that are not there
             "not_offered": r["cells"].get(completeness.NOT_OFFERED, 0), "outside": r["cells"].get(completeness.OUTSIDE, 0),
             "missing": sum(r["cells"].get(kind, 0) for kind in completeness.EXPECTED),
             "accepted": r["finished"] and r["version"] and show_accepted(replacing.read_accepted(table, r["version"])) or None,
             "fetched_at": r["fetched_at"], "responses": len(r["batches"])} for r in completeness.check_saved(table)]


def show_accepted(record):
    """
    What the user accepted when a version was taken into use, only the numbers
    换上一个版本时用户接受了什么，只要数量。
    """
    return record and {"time": record["accepted_at"], "old_version": record["old_version"], "not_known": len(record["unknown"]),
                       **{k: len(record[k]) for k in ("gone", "emptied", "periods")}}


# ---- 内容变少的新版本 / new versions that have less ----

@functools.lru_cache(maxsize=2)
def find_refused(code, table_id, root_id, files):
    """
    Comparing takes a moment, so keep the last answers. files: if any file changes, compare again.
    比较要花一点时间，翻页时直接用上次的结果。files 里任何一个文件变了，就重新比较。
    """
    return replacing.find_refused({"code": code, "id": table_id, "root_id": root_id, "path": None})


def show_refused(table, kind=None, page=1, page_size=50):
    """
    The new version that was not used because it has less, and what it does not have. None if there is none.
    kind: which list, gone, emptied or unknown. The numbers always count everything, not only this page.
    因为内容变少没有换上的新版本，以及它少了什么。没有就返回 None。kind 是看哪一份清单。数量总是全部的，不只是这一页的。
    """
    # 最新的版本已经抓完，就没有等着接受的 / the newest version is finished, so nothing waits to be accepted
    folders = storage.all_versions(table)
    if not folders or storage.was_finished(folders[0]):
        return None
    old = storage.table_file(table)
    files = tuple((f.name, index.signature(f)) for f in folders) + ((old.stat().st_size, old.stat().st_mtime_ns) if old.exists() else ())
    found = find_refused(table["code"], table["id"], table["root_id"], files)
    if found is None:
        return None
    lists = {k: found[k] for k in ("gone", "emptied", "unknown")}
    kind = kind or next((k for k in lists if lists[k]), "gone")
    if kind not in lists or type(page) is not int or page < 1:
        raise ServiceError("WRONG_TYPE", "kind", "There is no such list or page")
    names, rows = replacing.names_of(found), lists[kind][(page - 1) * page_size:page * page_size]
    period_names = {p["code"]: p.get("name") or p["code"] for batch in found["before"]["results"] for p in batch}
    if kind == "unknown":
        rows = [{"indicator": name, "period": period, "areas": number, "reason": reason} for name, period, number, reason in rows]
    else:
        rows = [{"indicator": names[i], "area": replacing.AREAS.get(area) or area, "period": period_names[p], "before": before, "now": now}
                for i, area, p, before, now in rows]
    cells = found["gone"] + found["emptied"]
    # 每个期间、指标、地区各少了几格 / how many cells every period, indicator and area has lost
    groups = {"periods": Counter(period_names[c[2]] for c in cells), "indicators": Counter(names[c[0]] for c in cells),
              "areas": Counter(replacing.AREAS.get(c[1]) or c[1] or "" for c in cells)}
    return {"old": {"version": replacing.version_name(found["before"]), "fetched_at": found["before"]["fetched_at"]},
            "new": {"version": found["folder"].name, "fetched_at": found["report"]["fetched_at"]},
            "stamp": found["stamp"], "problem": found["problem"], "not_known": found["not_known"],
            "counts": {"gone": len(found["gone"]), "emptied": len(found["emptied"]), "unknown": sum(x[2] for x in found["unknown"])},
            "gone_periods": [period_names[p] for p in found["periods"]], "groups": {k: list(v.items()) for k, v in groups.items()},
            "kind": kind, "page": page, "total_pages": -(-len(lists[kind]) // page_size), "rows": rows}


# 每张表有几个正在换版本的请求。要计数：第二次确认被挡回去时，第一次可能还在换 / how many requests are switching a table; the second one may end while the first still works
switching, switching_lock = Counter(), threading.Lock()


def count_switch(table, number):
    with switching_lock:
        switching[table["code"], table["id"]] += number


def show_in_use(table):
    """
    Which version is in use now, and is a switch still running? The page asks this after every switch, also when the connection was lost.
    现在用的是哪个版本，是不是还在换？网页每次换完都来问，断线以后也来问，不靠猜。
    """
    running = switching[table["code"], table["id"]] > 0     # 先看这个：反过来会把刚换完的当成没换 / first this, otherwise a switch that has just ended looks like none
    try:
        return {"switching": running, "version": next(iter(storage.known_names(table)), None)}
    except ValueError as e:
        raise ServiceError("DAMAGED", "table", str(e))


def accept_refused(table, old, new, stamp, confirm):
    """
    The user accepts one version of one table after seeing the list. Nothing else in the program calls this.
    用户看过清单后，接受一张表的一个版本。程序的其他地方都不会调用它。
    """
    if confirm is not True:
        raise ServiceError("CONFIRM_ACCEPT", "confirm", "Using a version that has less must be confirmed")
    count_switch(table, 1)
    try:
        record = replacing.accept(table, old, new, stamp)
    except replacing.CannotAccept as e:
        raise ServiceError(e.code, "version", str(e))
    except Busy as e:
        raise ServiceError("BUSY", "version", str(e))
    finally:
        count_switch(table, -1)
    return show_accepted(record)


def read_table(key, version=None, table=None):
    """
    The original table from the saved files. Without a version, use the newest good one.
    用保存的文件还原原表。没有指定版本时，用最新的好版本。
    """
    table = table or find_table(key)
    if version is None:
        doc, problem = storage.load_good(table)
        if problem:
            raise ServiceError("NOT_SAVED" if problem == "not saved" else "DAMAGED", "table", f"Table {key}: {problem}")
        return original.build_table(doc)
    folders = {folder.name: folder for folder in storage.list_versions(table)}
    if version == "old" and storage.table_file(table).exists():
        read, place = storage.read_file, storage.table_file(table)
    elif version in folders:
        read, place = storage.load_version, folders[version]
    else:
        raise ServiceError("UNKNOWN_VERSION", "version", f"Table {key} has no version {version}")
    try:
        doc = read(place)
        storage.check_doc(table, doc)
    except Exception as e:
        raise ServiceError("DAMAGED", "version", f"{type(e).__name__}: {e}")
    return original.build_table(doc)
