"""
主程序：采集数据只用这一个命令。每张表整张抓取并保存，已经存好的跳过。
采集不需要数据库；清洗入库是另一步：加 --import，或者以后运行 database.py，它只读已保存的文件。

Main file: the only command to collect data
Every table is fetched as a whole and saved. A table that is already saved is skipped.
This does not need the database. Cleaning and importing is another step:
add --import, or run database.py later, it only reads the saved files.
"""
import argparse
import contextlib
import json
import re
import sqlite3
import sys

from catalog import get_tables, saved_tables
from client import RequestFailed, StopCrawling
from config import DB_FILE
from lock import check_block
from service import resolve
from storage import load_checked, remember_all
from tasks import FINISHED, STOPPED, TaskPaused, create_task, failed_before, get_task, recover, retry_failed, run_task


def positive(text):
    """
    只接受 1、2、3……没有代表“全部”的数字
    Only accept 1, 2, 3 ... There is no number that means "all"
    """
    if not re.fullmatch("[1-9][0-9]*", text):
        raise argparse.ArgumentTypeError(f"{text} is not a positive number")
    return int(text)


def make_parser():
    """
    What can be written after python main.py
    python main.py 后面可以写哪些参数。
    """
    parser = argparse.ArgumentParser(
        prog="main.py", allow_abbrev=False,
        description="Fetch whole tables and save them. Without arguments, only show this message.")
    # 几种方式一次只能用一种，在 main() 里检查 / only one way at a time, main() checks it
    parser.add_argument("limit", metavar="N", nargs="?", type=positive,
                       help="handle at most N tables that are not finished yet, for example: python main.py 3")
    parser.add_argument("--table", metavar="TABLE", nargs="+", action="extend",
                       help="handle these tables. TABLE is database:id, for example 3:abc, "
                            "or only the id if no other database has it")
    parser.add_argument("--folder", metavar="FOLDER", nargs="+", action="extend",
                        help="handle all tables in these folders of the catalog, written as database:id")
    parser.add_argument("--database", metavar="DATABASE", nargs="+", action="extend",
                        help="handle all tables of these databases, 1 to 6")
    parser.add_argument("--continue", dest="go_on", metavar="TASK", type=positive,
                        help="go on with a task that was paused or interrupted")
    parser.add_argument("--retry", metavar="TASK", type=positive,
                        help="try the failed tables of a task again, with --table only these")
    parser.add_argument("--refresh", action="store_true",
                        help="fetch the chosen tables again as a new version, even if they are already saved")
    parser.add_argument("--import", dest="also_import", action="store_true",
                        help="after saving, also clean the table, import it into the database and check it")
    return parser


def find_tables(names, folders=(), databases=()):
    """
    在已保存的目录里找表，不联网。有一个名字不清楚就报错，什么都不做。和网页用同一个 resolve()，得到的表也一样。
    Find the tables in the saved catalog. Never go online. The web page uses the same resolve(), so it finds the same tables.
    Raise ValueError if any name is not clear, then nothing is done.
    """
    tables = saved_tables() if names else []
    keys = []
    for name in names:
        matches = [t for t in tables if name in (t["id"], f"{t['code']}:{t['id']}")]
        if not matches:
            raise ValueError(f"Table {name} is not in the saved catalog")
        if len(matches) > 1:
            choices = ", ".join(f"{t['code']}:{t['id']}" for t in matches)
            raise ValueError(f"Table {name} is in more than one database, please use one of: {choices}")
        keys.append(f"{matches[0]['code']}:{matches[0]['id']}")
    return resolve({"databases": list(databases), "folders": list(folders), "tables": keys})


def find_unfinished(tables, limit, is_finished):
    """
    按目录顺序找前几张没有完成的表：没有好文件，或者因为别的原因没完成。上次失败的排到最后。
    The first tables that have no good file, or are not finished for another reason.
    Tables that failed last time come last, so they do not block the others.
    """
    found, failed = [], failed_before()
    for table in sorted(tables, key=lambda t: (t["code"], t["id"]) in failed):
        if len(found) == limit:
            break
        doc, problem = load_checked(table)
        # 没请求过 1948 年的也要重抓 / also fetched again if nobody asked for 1948
        if problem or doc.get("late") or not is_finished(doc):
            found.append(table)
    return found


def run_tables(tables, next_step=None, refresh=False):
    """
    登记一个新任务并马上运行，没有表时什么都不做。返回失败了几张。
    Write down a new task and run it now. Return how many tables failed.
    """
    if not tables:
        print("0 tables to do")
        return 0
    return run_task(create_task(tables, refresh, next_step is not None), next_step)


def collect(tables, limit, refresh=False):
    """
    只抓取和保存，不打开标准数据库
    Only fetch and save. The database with cleaned data is not opened.
    """
    if tables is None:
        tables = find_unfinished(get_tables(), limit, lambda doc: True)
    return run_tables(tables, refresh=refresh)


@contextlib.contextmanager
def open_import():
    """
    打开标准数据库，返回数据库连接。只有选了 --import 才用到清洗和数据库，它们出问题不影响只采集。
    Open the database for cleaned data. Only --import needs it, so a problem in it cannot stop collecting.
    """
    from database import WrongDatabase, create_tables

    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(DB_FILE)) as conn:
        try:
            create_tables(conn)     # 数据库结构不对就停，这时还没有发请求 / wrong database: stop before any request
        except WrongDatabase as e:
            raise StopCrawling(e)
        yield conn


def collect_and_import(tables, limit, refresh=False):
    """
    抓取并保存，再清洗入库
    Fetch and save, then clean and import every table
    """
    from database import import_table, is_imported

    with open_import() as conn:
        if tables is None:
            tables = find_unfinished(get_tables(), limit, lambda doc: is_imported(conn, doc))
        return run_tables(tables, lambda doc: import_table(conn, doc), refresh)


def go_on(task_id):
    """
    接着运行一个任务，建任务时选了入库的，现在也入库
    Go on with a task. If it was made with --import, import the tables too.
    """
    if not get_task(task_id)["also_import"]:
        return run_task(task_id)
    from database import import_table

    with open_import() as conn:
        return run_task(task_id, lambda doc: import_table(conn, doc))


def main():
    """
    返回退出码：0 全部正常，1 有失败，2 参数写错
    Return the exit code: 0 means everything is fine, 1 means something failed.
    Wrong arguments give 2.
    """
    parser = make_parser()
    args = parser.parse_args()
    # --retry 可以和 --table 一起用，其他的只能选一种 / --retry can be used with --table, otherwise only one of them
    chosen = args.table or args.folder or args.database
    names = None if args.retry and not args.folder and not args.database else chosen
    if sum(x is not None for x in (args.limit, names, args.go_on, args.retry)) > 1:
        parser.error("use only one of N, chosen tables, --continue and --retry")
    if (args.go_on or args.retry) and (args.refresh or args.also_import):
        parser.error("--continue and --retry use the choices of the old task, without --refresh and --import")
    # 强制刷新只能用于点名的表 / only named tables can be fetched again
    if args.refresh and not chosen:
        parser.error("--refresh needs --table, --folder or --database")
    # 没有选表：只显示用法，不联网，不写文件 / no table chosen: only show the help
    if args.limit is None and not chosen and not args.go_on and not args.retry:
        if args.also_import:
            parser.error("--import needs N, --table, --folder or --database")
        parser.print_help()
        return 0
    try:
        check_block()       # 网站限制访问以后，不建任务也不改任务 / after the website has refused us, no task is made or changed
    except StopCrawling as e:
        print("Stopped:", e)
        return 1
    try:
        # 先确认每张表都找得到，再开始 / find every table before starting
        tables = find_tables(args.table or [], args.folder or [], args.database or []) if chosen else None
        task_id = args.go_on or args.retry
        if task_id:
            recover()
        if args.retry:
            retry_failed(task_id, tables and [f"{t['code']}:{t['id']}" for t in tables])
        # 旧程序留下的已完成任务里，可能还有表没入库，那也能继续 / a task finished by an older program can still have tables to import
        task = task_id and not args.retry and (get_task(task_id) or {"status": STOPPED})
        if task and (task["status"] == STOPPED or task["status"] == FINISHED and not task["left"]):
            parser.error(f"task {task_id} cannot be continued, see python tasks.py")
    except ValueError as e:
        parser.error(str(e))
    try:
        remember_all()      # 先记下已有的版本，记不下来就什么都不做 / first write down the versions that are saved, without that nothing is done
        if task_id:
            return 1 if go_on(task_id) else 0
        start = collect_and_import if args.also_import else collect
        return 1 if start(tables, args.limit, args.refresh) else 0
    except TaskPaused as e:
        print(f"The task is {e}. See python tasks.py")
    except (StopCrawling, RequestFailed, OSError, sqlite3.Error, json.JSONDecodeError) as e:
        print("Stopped:", e)
    except KeyboardInterrupt:
        print("\nStopped. Finished tables are kept. See python tasks.py for how to continue.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
