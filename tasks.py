"""
Tasks: one task is a list of whole tables to fetch. Everything about it is kept in data/tasks.db,
so it can be paused, continued and looked at after a restart.
python tasks.py                 the newest tasks
python tasks.py 12              one task: every table and the log
python tasks.py pause 12        no new request is sent, go on later with: python main.py --continue 12
python tasks.py stop 12         the tables that are left will not be fetched
python tasks.py resume          the website refused us and everything stopped: requests are allowed again

任务：一个任务是一批要抓的整表。所有情况都存在 data/tasks.db，重启后仍能查看、暂停和继续。
网站限制访问后，所有任务都停下，python tasks.py resume 表示可以继续。这个文件自己的命令都不联网。
"""
import contextlib
import os
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime

import client
import storage
from client import Blocked, RequestFailed, StopCrawling
from completeness import check_saved, check_version, in_use
from config import MAX_FAILS, SAVED
from fetcher import fetch_table
from index import index_version
from lock import Busy, NotWritable, clear_block, clear_failures, count_failure, online, only_one, read_block, read_failures, too_many
from progress import current, log
from replacing import NotReplaced, can_restore, load_in_use, restore, take_into_use
from resume import choose_folder, read_good
from storage import LATE, load_checked, remember_versions, save_batch, save_rejected

# 任务的状态 / status of a task
WAITING = "waiting"             # 还没开始 / not started
RUNNING = "running"
PAUSED = "paused"
STOPPED = "stopped"             # 主动停止，不再派发 / stopped by the user, nothing more is fetched
INTERRUPTED = "interrupted"     # 意外中断：断电、网站限制访问、磁盘出错 / not on purpose: crash, blocked, disk error
FINISHED = "finished"           # 每张表都处理过，可能有失败的 / every table was handled, some may have failed

# 任务里每张表的状态，另外也用 waiting 和 running / status of a table in a task, also waiting and running
DONE = "done"                   # 抓到新版本 / a new version was fetched
REUSED = "reused"               # 已有好文件，没有请求 / a good file was there, no request
FAILED = "failed"

TABLES = {
    "tasks": """
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, started_at TEXT, finished_at TEXT, status TEXT,
        wanted TEXT, refresh INTEGER, also_import INTEGER, source TEXT, queued INTEGER DEFAULT 0, request_id TEXT UNIQUE, requests INTEGER DEFAULT 0, reason TEXT,
        name TEXT""",
    # next_step：入库等后续步骤的结果，不影响抓取的状态 / result of importing, it does not change the status of fetching
    "task_tables": """
        task_id INTEGER, position INTEGER, source TEXT, table_id TEXT, root_id TEXT, path TEXT, status TEXT,
        tries INTEGER DEFAULT 0, requests INTEGER DEFAULT 0, seconds REAL DEFAULT 0, started_at TEXT, finished_at TEXT,
        version TEXT, complete TEXT, reason TEXT, next_step TEXT,
        PRIMARY KEY (task_id, source, table_id)""",
    "task_logs": """
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER, time TEXT, source TEXT, table_id TEXT, text TEXT,
        level TEXT DEFAULT 'INFO'""",
}
# 后来加的列。以前建好的文件里没有，打开时补上 / columns that were added later, older files get them when they are opened
NEW_COLUMNS = {"tasks": ("name", "TEXT"), "task_logs": ("level", "TEXT DEFAULT 'INFO'")}

# 日志文件：写不写，最低写到哪一级。任务自己的日志总是完整的
# the log file: is it written, and from which level on. The log inside the task always has everything
LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR"]
log_settings = {"to_file": SAVED.log_to_file, "level": SAVED.log_level}


class TaskError(ValueError):
    """
    Something cannot be done with this task. The code never changes, the text is only for people.
    不能对任务做这件事。code 固定不变，给程序判断用；文字是给人看的。
    """
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class TaskPaused(StopCrawling):
    """
    The user paused or stopped the task
    用户暂停或停止了任务。
    """


def now():
    """
    The local time, without parts of a second
    现在的本机时间，精确到秒。
    """
    return datetime.now().isoformat(timespec="seconds")


@contextlib.contextmanager
def open_tasks():
    """
    Open the tasks file. Everything inside one "with" is saved together, or not at all.
    打开任务数据库。一个 with 里的改动要么全部保存，要么全部不保存。
    """
    path = storage.DATA / "tasks.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path, timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        for name, columns in TABLES.items():
            conn.execute(f"CREATE TABLE IF NOT EXISTS {name} ({columns})")
        for name, (column, kind) in NEW_COLUMNS.items():
            if column not in {row["name"] for row in conn.execute(f"PRAGMA table_info({name})")}:
                with contextlib.suppress(sqlite3.OperationalError):     # 别的程序刚好先加了 / another program was faster
                    conn.execute(f"ALTER TABLE {name} ADD COLUMN {column} {kind}")
        with conn:
            yield conn


def change(table, values, where, *args):
    """
    Change some columns, for example change("tasks", {"status": PAUSED}, "id = ?", 12)
    修改几列的值。
    """
    names = ", ".join(f"{name} = ?" for name in values)
    with open_tasks() as conn:
        conn.execute(f"UPDATE {table} SET {names} WHERE {where}", (*values.values(), *args))


# 没能写进 tasks.db 的任务结果，(数据文件夹, 任务编号) -> (结果, 最后一行日志的编号)。文件里还写着正在运行，其实已经停了
# results of tasks that could not be written into tasks.db, with the number of the last log line. The file still says "running", but the task has ended
unsaved = {}


def last_log(conn, task_id):
    """
    The number of the last log line of a task. If it has grown, another program has gone on with the task, so what we remember is not true any more.
    任务最后一行日志的编号。变大了，说明别的程序接着运行过这个任务，本程序记住的结果就作废。
    """
    return conn.execute("SELECT MAX(id) FROM task_logs WHERE task_id = ?", (task_id,)).fetchone()[0]


def newest_run():
    """
    The number of the newest log line of all tasks, and the status of its task
    所有任务里最新一行日志的编号，和那个任务的状态。
    """
    with open_tasks() as conn:
        row = conn.execute("SELECT l.id, t.status FROM task_logs l JOIN tasks t ON t.id = l.task_id ORDER BY l.id DESC LIMIT 1").fetchone()
    return tuple(row) if row else (0, None)


def reason_of(error):
    """
    Why a task has ended. A refusal of the website comes first, then a full disk, whatever error came after it.
    任务为什么停下。先看是不是网站限制访问，再看是不是磁盘写满，不被后面连带出现的错误盖住。
    """
    for e in storage.causes(error):
        if isinstance(e, Blocked):
            return f"{type(e).__name__}: {e}"
    return storage.DISK_FULL if storage.disk_is_full(error) else f"{type(error).__name__}: {error}"


def recover():
    """
    Tasks that say "running" although no program runs them were interrupted, for example by a power cut.
    写着正在运行、其实没有程序在跑的任务，是意外中断的，改成 interrupted。
    """
    with contextlib.suppress(Busy, NotWritable), only_one():
        mark_interrupted()


def running_ids():
    """
    The ids of tasks that still say "running" in tasks.db (or have a "running" table).
    tasks.db 里还写着“运行中”的任务编号，包含只有表还写着“运行中”的任务。
    """
    if not (storage.DATA / "tasks.db").exists():
        return []
    with open_tasks() as conn:
        rows = conn.execute(
            "SELECT id FROM tasks WHERE status = ? UNION SELECT task_id FROM task_tables WHERE status = ?",
            (RUNNING, RUNNING),
        ).fetchall()
    return [row[0] for row in rows]


def mark_interrupted():
    """
    Only call this inside only_one()
    只能在 only_one() 里面用。
    """
    with open_tasks() as conn:
        # 先补记上次没写进去的结果，例如磁盘写满时 / first the results that could not be written before, for example because the disk was full
        for (folder, task_id), (end, number) in unsaved.items():
            if folder == str(storage.DATA) and last_log(conn, task_id) == number:
                conn.execute("UPDATE tasks SET status = ?, reason = ?, finished_at = ?, wanted = NULL WHERE id = ? AND status = ?",
                             (end["status"], end["reason"], end.get("finished_at"), task_id, RUNNING))
        conn.execute("UPDATE task_tables SET status = ? WHERE status = ?", (WAITING, RUNNING))
        conn.execute("UPDATE tasks SET status = ?, reason = ? WHERE status = ?",
                     (INTERRUPTED, "the program ended unexpectedly", RUNNING))
    unsaved.clear()


def check_not_active(conn, keys, but=None):
    """
    The same table must not be fetched by two tasks at the same time. Paused tasks do not count.
    but: do not look at this task.
    同一张表不能同时在两个任务里抓。暂停的任务不算。but：不看这个任务。
    """
    rows = conn.execute("""
        SELECT r.task_id, r.source, r.table_id FROM task_tables r JOIN tasks t ON t.id = r.task_id
        WHERE (t.status = ? OR t.status = ? AND t.queued = 1) AND r.status IN (?, ?) AND t.id IS NOT ?""",
                        (RUNNING, WAITING, WAITING, RUNNING, but)).fetchall()
    found = [row["task_id"] for row in rows if (row["source"], row["table_id"]) in keys]
    if found:
        raise TaskError("ALREADY_ACTIVE", f"{len(found)} of these tables are already in task {found[0]}, which is not finished")


def create_task(tables, refresh=False, also_import=False, source="command line", queued=False, request_id=None, name=None):
    """
    Write down a new task. Nothing is fetched yet. The same table is only listed once. Return the id of the task.
    queued: the web page or the timer will start it later. request_id: the same request only makes one task.
    name: the name of the plan.
    登记一个新任务，还不抓取。同一张表只列一次。返回任务编号。
    queued：由网页后台或定时器排队运行。request_id：同一个请求提交几次，也只有一个任务。name：方案名称。
    """
    if queued:
        recover()       # 意外中断的任务不能一直占着它的表 / a task that crashed must not keep its tables
    with open_tasks() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT id FROM tasks WHERE request_id = ?", (request_id,)).fetchone()
        if old:
            return old["id"]
        unique = {(t["code"], t["id"]): t for t in tables}
        if queued:
            check_not_active(conn, unique)
        task_id = conn.execute(
            "INSERT INTO tasks (created_at, status, refresh, also_import, source, queued, request_id, name) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (now(), WAITING, refresh, also_import, source, queued, request_id, name)).lastrowid
        conn.executemany("INSERT INTO task_tables (task_id, position, source, table_id, root_id, path, status) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         [(task_id, n, t["code"], t["id"], t["root_id"], t["path"], WAITING)
                          for n, t in enumerate(unique.values(), 1)])
    return task_id


def find_request(request_id):
    """
    The task that was made for this request, or None
    这个请求已经建立的任务，没有就是 None。
    """
    with open_tasks() as conn:
        row = conn.execute("SELECT id FROM tasks WHERE request_id = ?", (request_id,)).fetchone()
    return row and row["id"]


def get_task(task_id):
    """
    Everything about one task, None if there is no such task
    一个任务的全部情况，没有这个任务时返回 None。
    """
    with open_tasks() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is None:
            return None
        rows = conn.execute("SELECT * FROM task_tables WHERE task_id = ? ORDER BY position", (task_id,)).fetchall()
        end, number = unsaved.get((str(storage.DATA), task_id), (None, None))
        true = end and task["status"] == RUNNING and last_log(conn, task_id) == number
    task = {**task, "tables": [dict(row) for row in rows]}
    if true:        # 已经停了，只是没能写进文件 / it has ended, only the file does not say so
        task.update(end, tables=[{**t, "status": WAITING if t["status"] == RUNNING else t["status"]} for t in task["tables"]])
    return {**task, **count_tables(task)}


def result_of(task, row):
    """
    The status of one table with its next step. If the task also imports, a table is done only after it was imported.
    把后续步骤也算进来的状态。要求入库的任务，入库完成才算成功。
    """
    if row["status"] not in (DONE, REUSED) or row["next_step"] == DONE:
        return row["status"]
    if row["next_step"] == FAILED:
        return FAILED
    return WAITING if task["also_import"] else row["status"]


def count_tables(task):
    """
    Every table is counted once, no matter how often it was tried.
    success_rate = good tables / tables that were handled. Waiting tables are not part of it.
    每张表只算一次，试几次都一样。成功率 = 成功的表 / 处理过的表，还没处理的不算在内。
    """
    rows = task["tables"]
    counts = Counter(result_of(task, row) for row in rows)
    good, failed = counts[DONE] + counts[REUSED], counts[FAILED]
    return {"total": len(rows), "good": good, "failed": failed, "left": len(rows) - good - failed,
            "success_rate": good / (good + failed) if good + failed else None}


def list_tasks(limit=20):
    """
    The newest tasks, without their tables
    最新的几个任务，不含每张表的情况。
    """
    with open_tasks() as conn:
        ids = [row["id"] for row in conn.execute("SELECT id FROM tasks ORDER BY id DESC LIMIT ?", (limit,))]
    return [{k: x for k, x in get_task(i).items() if k != "tables"} for i in ids]


def get_logs(task_id, after=0, limit=1000):
    """
    The log of a task. after: only lines with a bigger id, so a page can ask for the new lines.
    任务日志。after：只要编号更大的行，网页可以只取新的部分。
    """
    with open_tasks() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM task_logs WHERE task_id = ? AND id > ? ORDER BY id LIMIT ?", (task_id, after, limit))]


def put_in_queue(task_id):
    """
    Let the background worker go on with a task that is paused, interrupted or waiting
    让后台接着运行暂停、中断或等待中的任务。
    """
    recover()
    with open_tasks() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise TaskError("UNKNOWN_TASK", f"There is no task {task_id}")
        if row["status"] not in (WAITING, PAUSED, INTERRUPTED):
            raise TaskError("WRONG_STATUS", f"Task {task_id} is {row['status']}")
        left = conn.execute("SELECT source, table_id FROM task_tables WHERE task_id = ? AND status = ?", (task_id, WAITING))
        check_not_active(conn, {tuple(x) for x in left}, but=task_id)
        conn.execute("UPDATE tasks SET status = ?, queued = 1, reason = NULL WHERE id = ?", (WAITING, task_id))


def resume_queue(since):
    """
    The user says that requests are allowed again after the website refused us. Only this can end the stop.
    The task that was refused goes back to its place in the line, the others have waited there.
    since: the time of the stop that the user saw. If there is a newer one, nothing changes. Return True if it was ended.
    网站限制访问后，用户明确说可以继续。只有这里能解除。当时被中断的任务回到原来的位置，其他任务一直在排队。
    since：用户看到的是哪一次停下。之后又停过一次时，什么都不变。解除了返回 True。
    """
    block = read_block()
    if block is None or since != block["time"]:
        return False
    # 换过数据文件夹时，同一个编号可能是另一个任务 / in another data folder the same number can be another task
    if block["task_id"] and block["folder"] == str(storage.DATA):
        put_back(block["task_id"])
    clear_block(block)
    return True


def put_back(task_id):
    """
    Everything had stopped and the user goes on: the task that was interrupted goes back into the line
    全部停下后用户说继续：当时被中断的任务回到队伍里。
    """
    task = get_task(task_id)
    # 只放回网页和定时的任务；命令行的任务用 main.py --continue / tasks of the command line go on with main.py --continue
    if task and task["queued"] and task["status"] == INTERRUPTED:
        try:
            put_in_queue(task_id)
        except TaskError as e:      # 停下期间，定时计划已经给这些表建了别的任务：写明原因，不重复抓 / a schedule made another task for these tables meanwhile
            change("tasks", {"reason": f"This task is not in the line again: {e}"}, "id = ?", task_id)


def count_queue():
    """
    How many tasks wait for the background worker
    有几个任务在等后台运行。
    """
    with open_tasks() as conn:
        return conn.execute("SELECT COUNT(*) FROM tasks WHERE queued = 1 AND status = ?", (WAITING,)).fetchone()[0]


def running_in_queue():
    """
    The tasks that the background worker is running now
    后台正在运行的任务。
    """
    with open_tasks() as conn:
        return [row["id"] for row in conn.execute("SELECT id FROM tasks WHERE queued = 1 AND status = ?", (RUNNING,))]


def next_in_queue():
    """
    The oldest task that waits for the background worker, or None
    排在最前面、等后台运行的任务，没有就是 None。
    """
    with open_tasks() as conn:
        row = conn.execute("SELECT id FROM tasks WHERE queued = 1 AND status = ? ORDER BY id LIMIT 1", (WAITING,)).fetchone()
    return row["id"] if row else None


def failed_before():
    """
    The tables whose last try failed, as {(database, table id)}. They go to the end of the line.
    上一次抓取失败的表。选表时排到最后，不挡住其他表。
    """
    with open_tasks() as conn:
        rows = conn.execute("SELECT source, table_id, status FROM task_tables WHERE finished_at IS NOT NULL "
                            "ORDER BY finished_at, task_id").fetchall()
    last = {(row["source"], row["table_id"]): row["status"] for row in rows}
    return {key for key, status in last.items() if status == FAILED}


def ask_to(task_id, wanted):
    """
    Pause or stop a task. A running task sees this before its next request.
    Return the status now. Raise ValueError if it is not possible.
    暂停或停止任务。正在运行的任务会在下一次请求之前看到。返回现在的状态，不能这样做时报错。
    """
    recover()
    with open_tasks() as conn:
        # 一次改完，中间不会被正在运行的任务插进来 / in one step, the running task cannot change it in between
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise TaskError("UNKNOWN_TASK", f"There is no task {task_id}")
        status = row["status"]
        if status == RUNNING:
            # 已经要求停止的，不能再改成暂停 / a stop cannot be turned into a pause
            conn.execute("UPDATE tasks SET wanted = ? WHERE id = ? AND wanted IS NOT ?", (wanted, task_id, STOPPED))
        elif status in (FINISHED, STOPPED):
            raise TaskError("WRONG_STATUS", f"Task {task_id} is already {status}")
        else:
            conn.execute("UPDATE tasks SET status = ?, wanted = NULL, reason = NULL WHERE id = ?", (wanted, task_id))
            status = wanted
    return status


def check_can_retry(task_id, status):
    """
    A stopped task stays stopped, otherwise the tables that are left would be fetched too
    停止的任务不能再动，否则没抓的表也会接着抓。status 为 None 表示没有这个任务。
    """
    if status is None:
        raise TaskError("UNKNOWN_TASK", f"There is no task {task_id}")
    if status in (RUNNING, STOPPED):
        raise TaskError("WRONG_STATUS", f"Task {task_id} is {status}")


def retry_failed(task_id, names=None, queued=False):
    """
    Put failed tables back in the line of the same task. names: only these, as database:id. Return how many.
    把失败的表放回同一个任务，names 是只要这几张。返回放回了几张。
    """
    recover()
    task = get_task(task_id)
    check_can_retry(task_id, task and task["status"])
    failed = {f"{t['source']}:{t['table_id']}": t for t in task["tables"] if result_of(task, t) == FAILED}
    wrong = [name for name in names or [] if name not in failed]
    if wrong:
        raise TaskError("NOT_FAILED", f"These tables did not fail in task {task_id}: {', '.join(wrong)}")
    chosen = list(failed) if names is None else names
    if not chosen:
        raise TaskError("NOT_FAILED", f"No table failed in task {task_id}")
    with open_tasks() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # 从上次查看到现在，任务可能刚被停止或开始运行 / the task may have been stopped or started since we looked at it
        check_can_retry(task_id, conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()["status"])
        check_not_active(conn, {tuple(name.split(":", 1)) for name in chosen}, but=task_id)
        conn.executemany("UPDATE task_tables SET status = ?, next_step = NULL, reason = NULL WHERE task_id = ? AND source = ? AND table_id = ?",
                         [(WAITING, task_id, failed[name]["source"], failed[name]["table_id"]) for name in set(chosen)])
        conn.execute("UPDATE tasks SET status = ?, finished_at = NULL, queued = ? WHERE id = ?", (WAITING, queued, task_id))
    return len(set(chosen))


class Run:
    """
    The task that is running now. progress.py talks to it.
    正在运行的任务，progress.py 通过它写日志、问能不能继续。
    """
    def __init__(self, task_id):
        self.task_id = task_id
        self.key = (None, None)     # 正在处理的表 / the table we are working on
        self.requests = 0           # 这张表用了几次请求 / requests for this table
        self.last_log = None        # 最后一行日志的编号 / the number of the last log line
        self.log_settings = dict(log_settings)      # 运行中途改设置，不影响这个任务 / later changes do not change this task

    def log(self, text, level="INFO"):
        """
        Write one line into the log of the task, and into the log file if the settings say so
        写一行任务日志；设置里打开了日志文件时，也写进文件。
        """
        if level != "DEBUG":
            with open_tasks() as conn:
                number = conn.execute("INSERT INTO task_logs (task_id, time, source, table_id, text, level) VALUES (?, ?, ?, ?, ?, ?)",
                                      (self.task_id, now(), *self.key, text, level)).lastrowid
            self.last_log = number      # 真正存下以后才记 / only after it was really saved
        if self.log_settings["to_file"] and LEVELS.index(level) >= LEVELS.index(self.log_settings["level"]):
            path = storage.DATA / "logs" / f"task_{self.task_id}.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(f"{now()} {level} {':'.join(x or '-' for x in self.key)} {text}\n")

    def check(self):
        """
        Raise TaskPaused if the user wants to pause or stop this task
        用户要求暂停或停止时，报 TaskPaused。
        """
        with open_tasks() as conn:
            wanted = conn.execute("SELECT wanted FROM tasks WHERE id = ?", (self.task_id,)).fetchone()["wanted"]
        if wanted:
            raise TaskPaused(wanted)

    def count_request(self):
        """
        Count one request for the task and for the table
        给任务和正在处理的表各记一次请求。
        """
        self.requests += 1
        with open_tasks() as conn:
            conn.execute("UPDATE tasks SET requests = requests + 1 WHERE id = ?", (self.task_id,))
            conn.execute("UPDATE task_tables SET requests = requests + 1 WHERE task_id = ? AND source = ? AND table_id = ?",
                         (self.task_id, *self.key))


def get_doc(table, refresh=False):
    """
    返回一张表的内容，没有好文件时才联网。refresh 为 True 时，有好文件也重新抓一个新版本。
    Return the content of one table. Only go online if there is no good file.
    With refresh, always fetch a new version. The old version is used until the new one is finished.
    """
    doc, problem = load_checked(table)
    if doc is None:
        # 正在用的版本读不出，抓来也没法比较：不请求网站，留着原样，请用户检查
        # the version in use cannot be read, so a new one could not be compared: ask nothing, change nothing, the user has to look
        before, unreadable = load_in_use(table)
        if unreadable:
            raise NotReplaced(unreadable)
        if not refresh and can_restore(table, before):
            log("    Only version.json.gz is damaged, the saved responses are fine: copy them, no request is sent", level="WARNING")
            restore(table, before)
            doc, problem = load_checked(table)
    remember_versions(table)
    late = doc and doc.get("late")      # 旧程序没有问过 1948 年，不能当作抓完 / an older program did not ask for 1948, so it is not done
    if doc and not refresh and not late:
        log("    Already saved, no request is sent")
        return doc
    if problem and problem != "not saved":
        log("    Bad saved file, fetch it again:", problem, level="WARNING")
    if late and not refresh:
        log("   ", LATE)
    # 每收到一个响应就保存一个，全部收齐、检查通过才算一个完整的版本
    # save every response at once, the version is finished only after all checks
    folder = choose_folder(table)
    indicators, results = fetch_table(table, lambda number, record: save_batch(folder, number, record),
                                      lambda number, group: read_good(table, folder, number, group))
    # 能不能换上去由 replacing.py 判断，不能换就继续用旧版本 / replacing.py decides whether it may be used, if not, the old one stays
    take_into_use(table, folder, len(results) + 1)
    report = check_version(table, folder)
    # 重新读一遍，后面用的内容就是文件里的内容 / read it again, so the next step uses what is in the files
    doc, problem = load_checked(table)
    if problem:
        raise RequestFailed(f"The saved file cannot be used: {problem}")
    log(f"    Saved, {len(indicators)} indicators, version {folder.name}, {report['status']}")
    for reason in report["reasons"]:
        log("    ", reason)
    return doc


def run_one(run, row, refresh, next_step):
    """
    Handle one table of a task. Return "good", "failed", "not replaced" or "next step failed".
    处理任务里的一张表。返回 good、failed、not replaced（新版本没有换上）或 next step failed。
    """
    table = {"code": row["source"], "id": row["table_id"], "root_id": row["root_id"], "path": row["path"]}
    where = ("task_id = ? AND source = ? AND table_id = ?", row["task_id"], row["source"], row["table_id"])
    run.key, run.requests = (row["source"], row["table_id"]), 0
    begin = time.monotonic()
    change("task_tables", {"status": RUNNING, "started_at": row["started_at"] or now()}, *where)
    result = {"status": WAITING}        # 中途停下时，这张表还要继续 / if we stop in the middle, this table has to go on
    try:
        try:
            # 这个任务已经抓过、只是后续步骤没做完：不再抓一次 / already fetched in this task, only the next step is missing
            doc = get_doc(table, refresh and not row["version"])
            if run.requests:        # 只有真正联网抓到才清零，复用的不算 / only a table that really came from the website, not a reused one
                clear_failures()
        except (StopCrawling, OSError, sqlite3.Error):      # 被限制、暂停或磁盘出错：全部停止 / blocked, paused or a disk error: stop
            raise
        except Exception as e:          # 其他错误只影响这张表 / other errors only skip this table
            reason = f"{type(e).__name__}: {e}"
            log("    Failed, will try again next time:", reason, level="ERROR")
            if isinstance(e, RequestFailed):
                save_rejected(table, e)
            result = {"status": FAILED, "reason": reason, "tries": row["tries"] + 1, "finished_at": now()}
            if isinstance(e, NotReplaced):      # 内容变少不是网络故障，连续失败不加也不清零 / fewer cells are no network problem, the count stays as it is
                return "not replaced"
            count_failure()
            return "failed"
        # 这个任务以前抓到过，接着做后续步骤时仍然算抓取的 / fetched earlier in this task: still "done" when only the next step is left
        fetched = run.requests or refresh or row["version"] and row["requests"]
        result = {"status": DONE if fetched else REUSED, "reason": None, "tries": row["tries"] + 1,
                  "finished_at": now(), "version": doc.get("version"), "complete": in_use(check_saved(table))["status"]}
        if next_step is None:
            return "good"
        # 先记下抓到了哪个版本，再做后续步骤。做完才算成功，中途不管怎么退出，继续时都会补做，不再请求网站
        # write down which version was fetched, before the next step. The table is good only after it, so whatever ends
        # the program now, going on does this step again without asking the website
        good_result, result = result, {"status": WAITING, "version": result["version"], "complete": result["complete"]}
        change("task_tables", {**result, "status": RUNNING}, *where)
        try:
            good = next_step(doc)
            reason = None if good else "the next step failed, see the log"
        except (StopCrawling, OSError, sqlite3.Error):      # 暂停、停止、磁盘或数据库出错 / paused, stopped, disk or database error
            raise
        except Exception as e:          # 文件已保存好，只有后续步骤失败 / the saved file is fine, only the next step failed
            good, reason = False, f"{type(e).__name__}: {e}"
            log("    Saved, but the next step failed:", reason, level="ERROR")
        result = {**good_result, "next_step": DONE if good else FAILED, "reason": reason}
        return "good" if good else "next step failed"
    finally:
        change("task_tables", {**result, "seconds": row["seconds"] + time.monotonic() - begin}, *where)
        run.key = (None, None)


def run_task(task_id, next_step=None, queued=False):
    """
    Run a task, or go on with one that was paused or interrupted. One bad table does not stop the others.
    The command line, the web page and the timer all use this function.
    next_step: what to do with a table after it is saved, it returns False if it failed.
    The saved file is never changed by it.
    queued: only run it if it still waits in the line, the user may have paused it a moment ago.
    Return how many tables failed.

    运行一个任务，或接着运行暂停、中断的任务。一张表出错不影响其他表。命令行、网页和定时任务都用这个函数。
    next_step：表保存之后还要做什么，失败返回 False；它不会改动已保存的文件。
    queued：只在任务还在排队时运行，用户可能刚刚暂停了它。返回失败了几张。
    """
    # 网站限制访问以后不能运行，任务保持原样 / not after the website has refused us, the task stays as it is
    with online(task_id):
        mark_interrupted()      # 能拿到锁，说明以前写着正在运行的都已中断 / we have the lock, so nothing else is running
        storage.remember_all()      # 记不下来就不开始，任务保持原样 / if this fails, nothing starts and the task stays as it is
        # 检查状态和改成 running 一次完成，刚刚停止的任务不会又跑起来
        # look at the status and change it in one step, so a task that was just stopped does not start again
        with open_tasks() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status, also_import FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise TaskError("UNKNOWN_TASK", f"There is no task {task_id}")
            # 旧程序在入库途中中断时，表写成了抓完，其实没有入库：补上 / an older program said "done" before the import, so do it now
            left = row["also_import"] and conn.execute(
                "UPDATE task_tables SET status = ? WHERE task_id = ? AND status IN (?, ?) AND next_step IS NULL",
                (WAITING, task_id, DONE, REUSED)).rowcount
            if row["status"] == STOPPED or row["status"] == FINISHED and not left or queued and row["status"] != WAITING:
                raise TaskError("WRONG_STATUS", f"Task {task_id} is already {row['status']}")
            conn.execute("UPDATE tasks SET status = ?, wanted = NULL, reason = NULL, started_at = COALESCE(started_at, ?) WHERE id = ?",
                         (RUNNING, now(), task_id))
            number = last_log(conn, task_id)
        task = get_task(task_id)
        run = Run(task_id)
        run.last_log = number
        token = current.set(run)
        client.request_count = 0        # 请求上限按一次运行计算 / the limit of requests is for one run
        end = {"status": INTERRUPTED, "reason": "the program ended unexpectedly"}
        try:
            log(f"Task {task_id}: {task['left']} of {task['total']} tables to do")
            for row in task["tables"]:
                if row["status"] in (DONE, REUSED, FAILED):
                    continue
                run.check()
                log(f"[{row['position']}/{task['total']}] {row['path']}")
                run_one(run, row, task["refresh"], next_step)
                failures = read_failures()["count"]     # 所有任务一起算 / all tasks together
                if failures >= MAX_FAILS:
                    run.check()     # 用户刚好要暂停时，这个任务按暂停处理，采集照样全部停下 / if the user has just paused it, it is paused; everything stops anyway
                    raise Blocked(too_many(failures), "FAILURES")
            end = {"status": FINISHED, "reason": None, "finished_at": now()}
        except TaskPaused as e:
            end = {"status": str(e), "reason": None}
            log(f"Task {task_id} is {e}")
            raise
        except KeyboardInterrupt:
            end["reason"] = "Ctrl+C"
            raise
        except Exception as e:
            end["reason"] = reason_of(e)
            log("Stopped:", e, level="ERROR")
            raise
        finally:
            try:
                change("tasks", {**end, "wanted": None}, "id = ?", task_id)
            except (OSError, sqlite3.Error):
                unsaved[str(storage.DATA), task_id] = end, run.last_log
                raise
            finally:        # 写不进去也要离开这个任务，否则后面的请求会算到它头上 / also leave the task if this fails, or later requests would belong to it
                current.reset(token)
        task = get_task(task_id)
        bad = task["total"] - task["good"]
        print(f"Finished: {task['total']} tables, {task['total'] - bad} OK, {bad} failed")
        return bad


def show(task):
    """
    Print one line for a task
    用一行显示一个任务。
    """
    rate = "-" if task["success_rate"] is None else f"{task['success_rate']:.0%}"
    print(f"Task {task['id']}  {task['status']}  {task['created_at']}  {task['total']} tables: {task['good']} good, "
          f"{task['failed']} failed, {task['left']} left, {rate} of the handled tables are good, {task['requests']} requests"
          + (f"  ({task['reason']})" if task["reason"] else ""))


def main(args):
    """
    Return 0, or 2 if the arguments are wrong
    正常返回 0，参数不对返回 2。
    """
    recover()
    block = read_block()
    if args == ["resume"]:
        print("Requests are allowed again" if block and resume_queue(block["time"]) else "Nothing has to be resumed")
        if block and block["task_id"] and block["folder"] == str(storage.DATA) and not (get_task(block["task_id"]) or {"queued": 1})["queued"]:
            print(f"Go on with the task: python main.py --continue {block['task_id']}")
        return 0
    if block:
        print(f"No request is sent since {block['time']}: {block['reason']}. Go on with: python tasks.py resume")
    if not args:
        for task in list_tasks():
            show(task)
        return 0
    *action, number = args
    wanted = {"pause": PAUSED, "stop": STOPPED}
    if not number.isdecimal() or len(action) > 1 or (action and action[0] not in wanted):
        print("Usage: python tasks.py [[pause | stop] TASK | resume]")
        return 2
    try:
        if action:
            status = ask_to(int(number), wanted[action[0]])
            print(f"Task {number}: {action[0]} before the next request" if status == RUNNING else f"Task {number} is {status}")
            return 0
        task = get_task(int(number))
        if task is None:
            raise TaskError("UNKNOWN_TASK", f"There is no task {number}")
    except ValueError as e:
        print(e)
        return 2
    show(task)
    for t in task["tables"]:
        print(f"    {result_of(task, t):8} {t['source']}:{t['table_id']}  {t['path']}  {t['tries']} tries, {t['requests']} requests, "
              f"{t['seconds']:.0f} s, {t['complete'] or '-'}" + (f"  ({t['reason']})" if t["reason"] else ""))
    for line in get_logs(task["id"]):
        print(line["time"], line["text"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
