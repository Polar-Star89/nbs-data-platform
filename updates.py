"""
Saved plans, weekly and monthly updates, and what has changed in the catalog
保存的方案、每周和每月的定时更新，以及目录的变化。
"""
import contextlib
import itertools
import threading

import catalog
import config
import service
import storage
import tasks
from config import DATABASES
from plans import PlanStore
from schedules import ScheduleStore
from service import REFRESH, ServiceError


# 计划到点时磁盘写满的原因。计划上没有“继续”，只有“立即更新” / the reason when the disk is full. A schedule has no "Continue", only "Update now"
DISK_FULL = "The disk is full, so this update did not start. Make free space first, then click “Update now”"


def plan_store():
    """
    The file with the saved plans
    保存方案的文件。
    """
    return PlanStore(config.HOME / "plans.json")


def schedule_store():
    """
    The file with the schedules
    保存定时计划的文件。
    """
    return ScheduleStore(config.HOME / "schedules.json")


# ---- 方案 / plans ----

def show_plan(plan, known):
    """
    known: the keys of all tables in the catalog now. missing: tables of the plan that are not there any more.
    known 是现在目录里所有表的 key，missing 是方案里已经不在目录中的表。
    """
    keys = [f"{t['db_id']}:{t['table_id']}" for t in plan["tables"]]
    return {"plan_id": plan["plan_id"], "name": plan["name"], "updated_at": plan["updated_at"],
            "tables": [k for k in keys if k in known], "missing": [k for k in keys if k not in known]}


def known_keys():
    """
    The keys of all tables in the catalog now
    现在目录里全部表的 key。
    """
    return {f"{t['code']}:{t['id']}" for t in catalog.saved_tables()}


def list_plans():
    """
    All saved plans
    全部已保存的方案。
    """
    known = known_keys()
    return [show_plan(plan, known) for plan in plan_store().list_plans()]


def save_plan(name, selection, plan_id=None):
    """
    Save the choice as a plan. With plan_id, change that plan. Only the list of tables is saved.
    把选择保存成方案；给了 plan_id 就修改那个方案。只保存表的清单。
    """
    tables = [{"db_id": t["code"], "table_id": t["id"]} for t in service.resolve(selection)]
    store = plan_store()
    plan = store.create_plan(name, tables) if plan_id is None else store.update_plan(plan_id, name=name, tables=tables)
    return show_plan(plan, known_keys())


def delete_plan(plan_id):
    """
    Only the plan is deleted, never a table. A plan that a schedule needs cannot be deleted.
    只删除方案，不删除任何表。定时计划正在用的方案不能删除。
    """
    users = [s["name"] for s in schedule_store().list_schedules() if s["plan_id"] == plan_id]
    if users:
        raise ServiceError("PLAN_IN_USE", "plan_id", f"These schedules use the plan: {', '.join(users)}")
    plan_store().delete_plan(plan_id)
    return {"plan_id": plan_id}


# ---- 定时更新 / schedules ----

def list_schedules():
    """
    Every schedule with the name of its plan and what became of its last task
    全部定时计划，带上方案名称和上一次任务的情况。
    """
    # 返回计划列表前先同步已退出任务的残留状态 / recover stale running tasks before reading last_task
    service.recover_stale()
    names = {plan["plan_id"]: plan["name"] for plan in plan_store().list_plans()}
    found = []
    for schedule in schedule_store().list_schedules():
        task = service.truthful_task(tasks.get_task(int(schedule["last_task_id"]))) if schedule["last_task_id"] else None
        found.append({**schedule, "plan_name": names.get(schedule["plan_id"]),
                      "last_task": task and {k: task[k] for k in ("id", "status", "total", "good", "failed", "left", "reason")}})
    return found


def save_schedule(values, schedule_id=None):
    """
    Save a new schedule. With schedule_id, change that one.
    新建定时计划；给了 schedule_id 就修改那个计划。
    """
    if "plan_id" in values:
        plan_store().get_plan(values["plan_id"])        # 方案不存在就报错 / an error if there is no such plan
    store = schedule_store()
    if schedule_id is not None:
        return store.update_schedule(schedule_id, **values)
    wrong = values.keys() - {"name", "plan_id", "frequency", "day_of_week", "day_of_month", "hour", "minute", "timezone", "mode", "enabled"}
    if wrong:
        raise ServiceError("UNKNOWN_FIELD", min(wrong), f"There is no setting {min(wrong)}")
    return store.create_schedule(**{"name": None, "plan_id": None, "frequency": None, **values})


def delete_schedule(schedule_id):
    """
    Only the schedule is deleted. The plan and the tables stay.
    只删除定时计划，方案和表都保留。
    """
    schedule_store().delete_schedule(schedule_id)
    return {"schedule_id": schedule_id}


def run_due():
    """
    Make a task for every schedule whose time has come. Nobody has to confirm anything.
    The time of the run is part of request_id, so one run never makes two tasks, also after a crash.
    给到点的定时计划建立任务，不用确认。request_id 里有这次的时间，所以同一次不会建两个任务，中途崩溃也一样。
    """
    store = schedule_store()
    for schedule in store.get_due_schedules():
        result = {"status": "failed", "error": ""}
        try:
            plan = plan_store().get_plan(schedule["plan_id"])
            wanted = {(t["db_id"], t["table_id"]) for t in plan["tables"]}
            tables = [t for t in catalog.saved_tables() if (t["code"], t["id"]) in wanted]
            gone = len(wanted) - len(tables)
            if not tables:
                raise ServiceError("EMPTY_SELECTION", "plan_id", "No table of this plan is in the saved catalog")
            task_id = tasks.create_task(tables, schedule["mode"] == REFRESH, source="schedule", queued=True, name=plan["name"],
                                        request_id=f"schedule {schedule['schedule_id']} {schedule['next_run_at']}")
            result.update(status="started", task_id=str(task_id),
                          error=f"{gone} tables of the plan are not in the catalog any more" if gone else "")
        except tasks.TaskError as e:        # 这些表已经在别的任务里 / these tables are already in another task
            result.update(status="skipped", error=str(e))
        except Exception as e:      # 原因要能在网页上查到 / the page shows the reason
            result["error"] = DISK_FULL if storage.disk_is_full(e) else tasks.reason_of(e)
        print(f"Schedule {schedule['name']}: {result['status']} {result['error']}")
        store.record_run_result(schedule["schedule_id"], **result)
        service.worker.wake()


class Timer:
    """
    A background thread that looks at the schedules every few seconds
    后台线程，每隔几秒看一次有没有到点的定时计划。
    """
    def __init__(self, seconds=10):
        self.seconds, self.closing, self.thread = seconds, threading.Event(), None

    def start(self):
        """
        Start the thread
        启动线程。
        """
        self.closing.clear()
        self.thread = threading.Thread(target=self.loop, name="timer", daemon=True)
        self.thread.start()

    def close(self):
        """
        End the thread
        结束线程。
        """
        self.closing.set()
        if self.thread:
            self.thread.join()
            self.thread = None

    def loop(self):
        """
        Look at the schedules again and again until the server is closed
        反复查看定时计划，直到服务关闭。
        """
        last = None
        while True:
            try:
                run_due()
                last = None
            except Exception as e:      # 计划文件坏了等，修好后自动恢复；同样的错误只显示一次 / the same error is shown once
                if str(e) != last:
                    print(f"The schedules cannot run: {type(e).__name__}: {e}")
                last = str(e)
            if self.closing.wait(self.seconds):
                return


timer = Timer()


# ---- 目录的变化 / changes in the catalog ----

def catalog_changes():
    """
    For every database, what has changed between the last two catalogs, and which plans have these tables
    每个库最近两份目录之间的变化，以及哪些方案里有这些表。
    """
    plans = plan_store().list_plans()
    found = []
    for code, (name, *_) in DATABASES.items():
        trees = list(itertools.islice(catalog.good_trees(code), 2))
        old = storage.load_catalog(code)
        item = {"code": code, "name": name, "after": trees[0]["fetched_at"] if trees else None, "before": None, "changes": []}
        changes = []
        if len(trees) > 1:
            item["before"] = trees[1]["fetched_at"]
            changes = catalog.compare(catalog.read_nodes(trees[1]), catalog.read_nodes(trees[0]))
        elif trees and old:
            item["before"] = "old"      # 以前的目录文件没有记时间 / the old catalog file has no time
            changes = catalog.compare(catalog.old_nodes(old), catalog.read_nodes(trees[0]))
        for what, kind, key, text in changes:
            users = [p["name"] for p in plans if {"db_id": code, "table_id": key} in p["tables"]]
            item["changes"].append({"what": what, "type": kind, "key": f"{code}:{key}", "text": text, "plans": users})
        found.append(item)
    return found


def list_catalogs():
    """
    Every saved catalog, the newest first. Old ones are never deleted.
    保存过的全部目录，新的在前。旧目录不会删除。
    """
    found = []
    for code, (name, *_) in DATABASES.items():
        for path in storage.list_trees(code):
            with contextlib.suppress(Exception):        # 坏文件在 good_trees 里会提示 / good_trees tells about bad files
                tree = storage.read_file(path)
                found.append({"file": path.name, "code": code, "name": name, "fetched_at": tree["fetched_at"], "tables": len(catalog.tables_in(tree))})
    return found


def read_catalog(file):
    """
    The tables in one saved catalog
    一份旧目录里的全部表。
    """
    path = next((p for code in DATABASES for p in storage.list_trees(code) if p.name == file), None)
    if path is None:
        raise ServiceError("UNKNOWN_CATALOG", "file", f"There is no catalog {file}")
    tree = storage.read_file(path)
    return {"file": file, "fetched_at": tree["fetched_at"], "tables": [{"key": f"{tree['code']}:{t['id']}", "path": t["path"]} for t in catalog.tables_in(tree)]}
