"""
The index tracks versions and indicator files. Run python index.py to preserve old version evidence before rebuilding.
索引记录版本和指标文件。请用 python index.py 先保留旧版本线索再重建，不要手动删除索引。
"""
import contextlib
import fcntl
import json
import sqlite3
import sys
import uuid

import storage
from completeness import INCOMPLETE, RULES, check_version
from config import DATABASES
from fetcher import read_indicators, split_indicators
from progress import log

TABLES = {
    # 每个版本一行。path 是相对 data 的位置，problem 为空表示能用，status 是完整性，reasons 是依据
    # one row for each version, problem is empty if it can be used, status says if it is complete and reasons why not
    "versions": """
        source TEXT, table_id TEXT, version TEXT, name TEXT, path TEXT, started_at TEXT, fetched_at TEXT,
        files INTEGER, indicators INTEGER, problem TEXT, status TEXT, reasons TEXT, signature TEXT,
        PRIMARY KEY (source, table_id, version)""",
    # 每个响应文件一行。kind 是 indicators（指标清单）或 values（数值） / one row for each response file
    "batches": """
        source TEXT, table_id TEXT, version TEXT, number INTEGER, kind TEXT, path TEXT,
        fetched_at TEXT, url TEXT, sha256 TEXT,
        PRIMARY KEY (source, table_id, version, number)""",
    # 每个指标在哪个响应文件里 / which file has this indicator
    "batch_indicators": """
        source TEXT, table_id TEXT, version TEXT, number INTEGER, indicator_id TEXT, name TEXT,
        PRIMARY KEY (source, table_id, version, indicator_id)""",
}


def index_file():
    """
    Where the index is saved
    索引文件的位置。
    """
    return storage.DATA / "index.db"


def is_old(path):
    """
    Is the index damaged, or made by an older program, with other columns or other rules for complete tables?
    Keep any version evidence before rebuilding.
    索引是不是损坏了，或者是旧程序建的：列不一样，或者完整性的规则不一样？重建前先保留旧版本线索。
    """
    if not path.exists() or not path.stat().st_size:        # 没有索引或是空文件：从保存的文件重建，不会少列版本 / none or an empty file: made from the saved files
        return True
    with contextlib.closing(sqlite3.connect(path, timeout=30)) as conn:
        try:
            found = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'"))
            rules = conn.execute("PRAGMA user_version").fetchone()[0]
            if conn.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                return True
            if "versions" in found:     # quick_check 不检查文字，坏字节要真的读一遍才知道 / quick_check does not look at texts, only reading them shows broken bytes
                conn.execute("SELECT * FROM versions").fetchall()
        except (sqlite3.DatabaseError, UnicodeDecodeError) as e:        # 坏字节进了 SQLite 的报错文字时，会变成解码错误 / broken bytes in the text of the error give a decode error
            if storage.not_damaged(e):
                raise
            return True
    return rules != RULES or any(found.get(name) != f"CREATE TABLE {name} ({columns})" for name, columns in TABLES.items())


def open_index(path=None):
    """
    Open the index, make the tables if they are not there
    打开索引，没有表就建好。
    """
    if path is None and is_old(index_file()):
        if any((storage.DATA / "archive").glob("*/*/*/*.json.gz")):
            log("The index is missing, damaged or was made by an older program, making it again from the saved files")
        rebuild(only_if_old=True)
    path = path or index_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    try:
        found = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not set(TABLES) <= found:
            # 一次建好。只建了一半时被别人看到，会误以为是旧索引 / all in one step, otherwise somebody sees half of it and thinks it is old
            conn.execute("BEGIN IMMEDIATE")
            for name, columns in TABLES.items():
                conn.execute(f"CREATE TABLE IF NOT EXISTS {name} ({columns})")
            conn.execute(f"PRAGMA user_version = {RULES}")
            conn.commit()
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def signature(folder):
    """
    The name, size and time of every file. If it is the same as before, the files were not changed.
    每个文件的名称、大小和修改时间。和以前一样，说明文件没有动过，不用重新读。
    """
    return json.dumps([[p.name, p.stat().st_size, p.stat().st_mtime_ns] for p in sorted(folder.iterdir())])


def table_status(conn, table):
    """
    The version of a table that is used now, as a row of the index, or None if nothing is finished.
    Files that were changed after they were indexed are checked again.
    一张表现在使用的版本，返回索引里的一行；没有抓完的版本时返回 None。文件动过就重新检查。
    """
    try:
        newest = next(iter(storage.known_names(table)), None)
        gone = newest is not None and newest not in storage.saved_names(table) and storage.gone_reason(table, newest)
    except ValueError as e:
        newest, gone = "unknown", str(e)
    if gone:        # 正在用的版本不见了，不能拿更早的当作它 / the version in use is gone, an older one is not the same
        return {"version": newest, "status": INCOMPLETE, "problem": gone, "reasons": gone, "fetched_at": None}
    folders = storage.list_versions(table)
    if not folders:
        return None
    key = (table["code"], table["id"], folders[0].name)
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row

    def read():
        return cursor.execute("SELECT * FROM versions WHERE source = ? AND table_id = ? AND version = ?", key).fetchone()
    row = read()
    if row is None or row["signature"] != signature(folders[0]):
        if row:     # 这一行可能是这个版本抓完过的唯一证据，先记下再改 / this row may be the only proof that it was finished, so write that down first
            storage.remember_versions(table)
        add_version(conn, folders[0])
        row = read()
    return dict(row)


def add_version(conn, folder):
    """
    Put one finished version into the index. Everything is read from the files.
    把一个完成的版本加进索引，内容全部从文件里读。
    """
    # 库和表以文件夹的位置为准，version.json.gz 坏了也能记下来
    # the folder says which table it is, so a broken version.json.gz can be listed too
    code = {name: code for code, (name, *_) in DATABASES.items()}[folder.parent.parent.name]
    table = {"code": code, "id": folder.parent.name, "path": None}
    key = (code, table["id"], folder.name)
    last, report, files_now = {}, None, signature(folder)
    try:
        last = storage.read_file(folder / storage.LAST_FILE)
        storage.check_last_file(folder, last)
        table = last["table"]
        report = check_version(table, folder)
        doc = storage.load_version(folder)
        storage.check_doc(table, doc)
        problem, indicators = None, doc["indicators"]
    except Exception as e:      # 坏版本也记下来，写明原因 / a bad version is listed too, with the reason
        problem, indicators = f"{type(e).__name__}: {e}", []
        last = last if isinstance(last, dict) else {}
    # 连 version.json.gz 都不能用时，不完整的原因就是它 / if version.json.gz cannot be used, that is the reason
    report = report or {"status": INCOMPLETE, "reasons": [problem]}
    path = folder.relative_to(storage.DATA)
    with conn:
        for name in TABLES:
            conn.execute(f"DELETE FROM {name} WHERE source = ? AND table_id = ? AND version = ?", key)
        conn.execute("INSERT INTO versions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (*key, table["path"], str(path), last.get("started_at"), last.get("fetched_at"),
                      len(last.get("files", [])), len(indicators), problem, report["status"], "\n".join(report["reasons"]), files_now))
        if problem:
            return
        groups = [indicators, *split_indicators(table, indicators)]
        for number, group in enumerate(groups):
            record = storage.read_file(storage.batch_file(folder, number))
            conn.execute("INSERT INTO batches VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (*key, number, record["kind"], str(path / last["files"][number]["name"]),
                          record["fetched_at"], record["url"], last["files"][number]["sha256"]))
            if number:
                conn.executemany("INSERT INTO batch_indicators VALUES (?, ?, ?, ?, ?, ?)",
                                 [(*key, number, x["_id"], x.get("i_showname")) for x in group])


def index_version(folder):
    """
    Add a new version to the index. A problem here never changes the saved version.
    把新版本加进索引。这里出错不影响已保存的版本。
    """
    try:
        with contextlib.closing(open_index()) as conn:
            add_version(conn, folder)
    except Exception as e:
        log(f"    The index is not up to date, please run python index.py: {type(e).__name__}: {e}")


def check_not_locked(path):
    """
    Is another program writing into the index right now? Wait for it, and raise sqlite3.OperationalError if it takes too long.
    The file is not replaced under its hands, also not an empty one.
    别的程序是不是正在写这个索引？先等它，太久就报 sqlite3.OperationalError。不能趁别人正在写时把文件换掉，空文件也一样。
    """
    if not path.exists():
        return
    with contextlib.closing(sqlite3.connect(path, timeout=30)) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()
        except (sqlite3.DatabaseError, UnicodeDecodeError) as e:        # 已经损坏的可以换掉 / a damaged one may be replaced
            if storage.not_damaged(e):
                raise


@contextlib.contextmanager
def one_rebuild():
    """
    Only one rebuild at a time, the others wait. It works for threads and for several programs.
    同一时间只能有一个在重建，其他的等它做完。对线程和几个同时开着的程序都有效。
    """
    path = index_file().with_name("index.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def rebuild(only_if_old=False):
    """
    Make the whole index again from the files. The old index is replaced only at the end.
    Return how many versions are in it. The old index can be the only one that knows a version whose folder is gone, so all
    versions are written down first. If that fails, the old index stays.
    only_if_old: somebody else may have done it while we waited, then there is nothing to do.
    用文件重建整个索引，全部做完才替换旧索引。返回版本数量。
    文件夹不见了的版本，可能只有旧索引还记着，所以先把全部版本记下来；记不下来就不重建，旧索引留着。
    only_if_old：等待期间别人可能已经重建好了，那就不用再做。
    """
    with one_rebuild():
        if only_if_old and not is_old(index_file()):
            return 0
        check_not_locked(index_file())
        storage.remember_all(rebuilding=True)
        return make_again()


def make_again():
    """
    Does the work of rebuild()
    rebuild() 的实际工作。
    """
    temp = index_file().with_name(f"index.db.{uuid.uuid4().hex}.tmp")
    temp.unlink(missing_ok=True)
    count = 0
    try:
        with contextlib.closing(open_index(temp)) as conn:
            for path in sorted((storage.DATA / "archive").glob(f"*/*/*/{storage.LAST_FILE}")):
                try:
                    add_version(conn, path.parent)
                    count += 1
                except (OSError, EOFError, ValueError, KeyError, TypeError) as e:
                    print(f"Cannot read {path.relative_to(storage.DATA)}: {type(e).__name__}: {e}")
        temp.replace(index_file())
    finally:
        temp.unlink(missing_ok=True)
    return count


def find_batch(conn, source, table_id, indicator_id, version=None):
    """
    Which file has the values of this indicator? Return its place inside data, or None.
    Without a version, use the newest one.
    这个指标的数值在哪个文件里？没有指定版本时用最新的。
    """
    row = conn.execute("""
        SELECT b.path FROM batch_indicators i
        JOIN batches b USING (source, table_id, version, number)
        WHERE i.source = ? AND i.table_id = ? AND i.indicator_id = ? AND (? IS NULL OR i.version = ?)
        ORDER BY i.version DESC LIMIT 1""", (source, table_id, indicator_id, version, version)).fetchone()
    return row[0] if row else None


if __name__ == "__main__":
    print(f"{rebuild()} versions are in the index")
    with contextlib.closing(open_index()) as conn:
        bad = conn.execute("SELECT source, name, version, problem FROM versions WHERE problem IS NOT NULL").fetchall()
    for source, *rest in bad:
        print("BAD ", DATABASES[source][0], *rest)
    sys.exit(1 if bad else 0)
