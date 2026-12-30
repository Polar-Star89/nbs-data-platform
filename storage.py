"""
Read and save files

A table is saved as versions, one folder for every time it was fetched:
data/archive/database/table id/version/
    000.json.gz        the indicators: request, time and original text of the response
    001.json.gz ...    the values, one file for every request
    version.json.gz    written last: table, times and a digest of every file above
    decision.json.gz   started, used or refused, see replacing.py
A folder without version.json.gz is not finished and is never used as a table.
Old versions are never changed. The old files in data/raw are only read.
每抓一次表就存成一个新版本，一个文件夹。每个响应一个文件，保存请求、时间和响应原文。
version.json.gz 最后才写，没有它就是没抓完，不会当成表使用。
decision.json.gz 记着这个版本是刚开始抓、换上了，还是被拒绝了，见 replacing.py。旧版本不改，data/raw 里的旧文件只读。
"""
import contextlib
import errno
import fcntl
import functools
import gzip
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timedelta

from client import StopCrawling, read_response
from config import BASE, DATA, DATABASES, DB_FILE
from fetcher import FIRST_YEAR, OLD_FIRST_YEAR, check_table, indicator_request, read_indicators, split_indicators, value_request
from progress import log

LAST_FILE = "version.json.gz"
DECISION_FILE = "decision.json.gz"
STARTED, REFUSED, ACCEPTED, USED, UNREADABLE = "started", "refused", "accepted", "used", "unreadable"
VERSION_NAME, TABLE_ID = re.compile(r"\d{8}_\d{6}_\d{6}", re.ASCII), re.compile(r"[\w-]+", re.ASCII)


class HistoryNotSaved(StopCrawling):
    """
    The list of versions could not be written, so nothing is fetched and the index is not made again
    版本的记录写不进去，所以不开始采集，也不重建索引。
    """
    code, field = "HISTORY_NOT_SAVED", None


def table_file(table):
    """
    The old way to save a table: one file, the responses were read and written again
    以前的保存方式：一张表一个文件，响应是解析后重新写出的。
    """
    return DATA / "raw" / DATABASES[table["code"]][0] / f"{table['id']}.json.gz"


def table_folder(table):
    return DATA / "archive" / DATABASES[table["code"]][0] / table["id"]


def list_versions(table):
    """
    The folders of all finished versions, the newest first, also the damaged ones
    所有抓完的版本文件夹，新的在前，损坏的也算。
    """
    return [folder for folder in all_versions(table) if was_finished(folder)]


def history_file(table):
    """
    Which versions of this table were ever finished. It is not in the folders of the versions, so a folder that is gone is noticed.
    这张表抓完过哪些版本。不放在版本文件夹里，所以整个文件夹不见了也能发现。
    """
    return DATA / "history" / DATABASES[table["code"]][0] / f"{table['id']}.json.gz"


def saved_names(table):
    """
    The names of everything that is saved now, the newest first. The old file is "old", it is always the oldest.
    现在保存着的全部版本名，新的在前。旧文件写作 old，总是最旧的。
    """
    return [folder.name for folder in list_versions(table)] + ["old"] * table_file(table).exists()


def read_history(table):
    """
    {version: a copy of its version.json.gz, or None}. The copy proves that the responses are still the same when version.json.gz is damaged.
    {版本: version.json.gz 的副本，没有就是 None}。version.json.gz 坏了时，靠副本里的校验码证明响应没有变。
    """
    try:
        found = read_file(history_file(table))["versions"]
        if not isinstance(found, dict):
            raise ValueError("wrong list")
        return found
    except FileNotFoundError:
        return {}
    except Exception as e:      # 分不清有没有丢版本，就当作有问题 / nobody knows whether a version is gone, so this is a problem
        raise ValueError(f"{history_file(table).relative_to(DATA)} is damaged: {type(e).__name__}: {e}") from e


def not_damaged(error):
    """
    Is this error only about a SQLite file that is locked or cannot be opened? Everything else means that the file is damaged.
    这个错误是不是只因为 SQLite 文件被占用或打不开？其他错误都说明文件坏了。
    """
    return isinstance(error, sqlite3.OperationalError) and any(x in str(error) for x in ("locked", "unable to open", "readonly"))


# 磁盘写满时写进任务的原因，网页会翻译 / the reason of a task when the disk is full, the page translates it
DISK_FULL = "The disk is full, so nothing more can be saved. Make free space first, then go on"


def causes(error):
    """
    This error and the errors that led to it, the newest first
    这个错误，以及引起它的各个错误，最近的在前。
    """
    seen = []
    while error and error not in seen:      # 起因有时会绕成一圈 / the causes can go round in a circle
        seen.append(error)
        yield error
        error = error.__cause__ or error.__context__


def try_to_write():
    """
    Write a small file that disappears at once. An error if there is no space.
    试写一个小文件，写完自动消失。没有空间时报错。
    """
    with tempfile.TemporaryFile(dir=DATA) as f:
        f.write(bytes(65536))
        f.flush()
        os.fsync(f.fileno())


def writable():
    """
    Can a small file be written in DATA right now? False only when the disk is full.
    现在能不能往 DATA 写小文件？只有磁盘写满时才返回 False。
    """
    try:
        try_to_write()
        return True
    except OSError as e:
        return e.errno not in (errno.ENOSPC, errno.EDQUOT)


def disk_is_full(error):
    """
    Did this happen because the disk is full? The answer is kept in the error, so everybody who asks gets the same one.
    这个错误是不是因为磁盘写满了？结论记在错误上，同一个错误不管谁来问，答案都一样。
    """
    if not hasattr(error, "disk_full"):
        error.disk_full = find_full_disk(error)
    return error.disk_full


def find_full_disk(error):
    """
    SQLite often only says "unable to open database file", then try to write a small file
    SQLite 常常只说“打不开文件”，这时试写一个小文件来确认。
    """
    unclear = False
    for e in causes(error):
        if hasattr(e, "disk_full"):     # 起因已经判断过，不再判断 / this cause was judged before, not again
            if e.disk_full:
                return True
            continue
        code = getattr(e, "sqlite_errorcode", None) or 0
        if isinstance(e, OSError) and e.errno in (errno.ENOSPC, errno.EDQUOT) or code == sqlite3.SQLITE_FULL:
            return True
        unclear = unclear or code & 0xFF in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR)     # 低 8 位是错误的大类 / the low 8 bits are the kind of the error
    if not unclear:
        return False
    try:
        try_to_write()
    except OSError as e:
        return e.errno in (errno.ENOSPC, errno.EDQUOT)
    return False


def read_rows(path, name):
    """
    All rows of one table in a SQLite file, as dicts. A damaged file gives the rows that can still be read, a warning is shown.
    读出 SQLite 文件里一张表的全部行，每行是一个字典。文件坏了就只用还读得出的行，并给出提示。
    """
    found = []
    if not path.exists():
        return found
    try:
        with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=30)) as conn:
            conn.row_factory = sqlite3.Row
            conn.text_factory = lambda text: text.decode("utf-8", "replace")        # 一个坏字节不影响其他行 / one broken byte does not hide the other rows
            for row in conn.execute(f"SELECT * FROM {name}"):
                found.append(dict(row))
    except (sqlite3.DatabaseError, UnicodeDecodeError) as e:        # 坏字节进了报错文字时，会变成解码错误 / broken bytes in the text of the error give a decode error
        if "no such table" in str(e):
            return found
        if not_damaged(e):
            raise
        log(f"{path.name} is damaged, the versions in it are not known any more: {e}", level="WARNING")
    return found


@functools.lru_cache(maxsize=1)
def read_traces(files):
    """
    Which versions do the index, the tasks and the database know? Return {(source, table id): names},
    {(source, table id): time of the last import} and {(source, table id): names that only the index knows}.
    The database does not know the names of versions, only their times.
    files: path, size and time of each file. While they are the same, the last answer is used.
    索引、任务和数据库里记着哪些版本？返回 {(来源库, 表编号): 版本名}、{(来源库, 表编号): 最近一次入库的抓取时间}
    和 {(来源库, 表编号): 只有索引知道的版本名}。
    数据库里没有版本名，只有时间。files 是每个文件的路径、大小和修改时间，没变就直接用上次的结果。
    """
    index, tasks, database = (path for path, *_ in files)
    # 没有 version.json.gz 的文件夹也会列进索引，不能证明抓完过 / a folder without version.json.gz is listed too, that does not prove that it was finished
    rows = [row for row in read_rows(index, "versions") if not str(row.get("problem")).startswith("FileNotFoundError")]
    in_index, in_tasks, times = {}, {}, {}
    for found, where in ((rows, in_index), (read_rows(tasks, "task_tables"), in_tasks)):
        for row in found:
            # 坏文件里读出的编号可能是乱的，不能拿来当文件名 / an id from a damaged file can be nonsense, it must not become the name of a file
            if row["source"] in DATABASES and TABLE_ID.fullmatch(str(row["table_id"])) and VERSION_NAME.match(str(row.get("version"))):
                where.setdefault((row["source"], row["table_id"]), set()).add(row["version"])
    names = {key: in_index.get(key, set()) | in_tasks.get(key, set()) for key in {*in_index, *in_tasks}}
    for row in read_rows(database, "source_tables"):
        if row["source"] in DATABASES and row.get("fetched_at"):
            times[row["source"], row["table_id"]] = row["fetched_at"]
    return names, times, {key: found - in_tasks.get(key, set()) for key, found in in_index.items()}


def find_traces():
    """
    read_traces() for the files as they are now
    按文件现在的样子查 read_traces()。
    """
    files = []
    for path in (DATA / "index.db", DATA / "tasks.db", DATA / DB_FILE.name):
        stat = path.stat() if path.exists() else None
        files.append((path, stat and stat.st_size, stat and stat.st_mtime_ns))
    return read_traces(tuple(files))


@functools.lru_cache(maxsize=1000)
def old_file_time(path, size, changed):
    """
    When the old file was fetched, or None. It is read again only if it was changed.
    旧文件的抓取时间，读不出就是 None。文件没变就不重新读。
    """
    try:
        return read_file(path)["fetched_at"]
    except Exception:       # 坏文件什么错都可能出 / a bad file can give any error
        return None


def imported_name(table, history):
    """
    The database has this table as it was fetched at some time, but no saved version has this time: that version is gone.
    Return its time, written like the name of a version, or None.
    数据库里有这张表某个时间抓取的内容，保存的版本里却没有这个时间：那个版本不见了。返回写成版本名样子的时间，没有这种情况就返回 None。
    """
    time = find_traces()[1].get((table["code"], table["id"]))
    if not time:
        return None
    away = {folder.name: folder for folder in given_up(table)}
    folders = away | {folder.name: folder for folder in list_versions(table)}
    names, unclear = {*history, *folders, *find_traces()[0].get((table["code"], table["id"]), ())} - {"old"}, set()
    for name in names:
        try:
            last = history.get(name) or read_file(folders[name] / LAST_FILE)
            if last["fetched_at"] == time:
                return None
        except Exception:       # 坏了或不见了，说不清时间 / damaged or gone, its time is not known
            unclear.add(name)
    # 最新的版本就说不清：它本来就会拦住，名字也更准，不用再报另一个 / the newest version has no time: it stops everything anyway, and its name is better
    newest = max(names - (away.keys() - {*saved_names(table)}), default=None)
    if newest in unclear:
        return None
    path = table_file(table)
    if path.exists() and old_file_time(path, path.stat().st_size, path.stat().st_mtime_ns) == time:
        return None
    return f"{datetime.fromisoformat(time):%Y%m%d_%H%M%S_%f}"


def given_up(table):
    """
    The folders that the user has moved to data/abandoned, because these versions shall not be used any more
    用户移到 data/abandoned 的版本文件夹：已经决定不再用这些版本。
    """
    return [path for path in (DATA / "abandoned" / DATABASES[table["code"]][0] / table["id"]).glob("*") if path.is_dir()]


def known_names(table):
    """
    The names of everything that was ever saved, the newest first, also what is gone now. The first one is the version in use.
    Not only our own list, also the index, the tasks and the database can prove that there was a version.
    A version that the user has given up does not count, unless its folder is here again.
    保存过的全部版本名，新的在前，现在不见了的也算。第一个就是正在用的版本。
    除了自己的记录，索引、任务和数据库也能证明有过某个版本。用户放弃的版本不算，除非它的文件夹又回来了。
    """
    history, saved = read_history(table), saved_names(table)
    names = {*history, *find_traces()[0].get((table["code"], table["id"]), ())}
    names.add(imported_name(table, history) or "")
    names = names - {"", *(folder.name for folder in given_up(table))} | {*saved}
    return sorted(names - {"old"}, reverse=True) + ["old"] * ("old" in names)


@contextlib.contextmanager
def writing_history():
    """
    Only one at a time changes the lists of versions. It works for threads and for several programs.
    同一时间只能有一个在改版本记录，对线程和几个同时开着的程序都有效。
    """
    path = DATA / "history" / "history.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def list_history(table):
    """
    The list of versions as it should be: what is written down already, every finished version that is saved now, and what the
    index and the tasks know. Folders that nobody can prove to be finished are not added.
    版本记录应有的内容：已经记下的、现在保存着的全部抓完的版本，以及索引和任务里记着的。证明不了抓完过的文件夹不加进去。
    """
    found = dict(read_history(table))
    for name in find_traces()[0].get((table["code"], table["id"]), ()):
        found.setdefault(name, None)
    for name in saved_names(table):
        folder = table_folder(table) / name
        if name != "old" and not (folder / LAST_FILE).exists() and read_decisions(folder)[-1]["decision"] != USED:
            continue
        found.setdefault(name, None)
        if name != "old" and found[name] is None:
            try:
                last = read_file(folder / LAST_FILE)
                check_last_file(folder, last)
                found[name] = last
            except Exception:       # 已经坏了，没有可以记的 / it is damaged already, there is nothing to copy
                pass
    return found


def is_unclear(table, name):
    """
    Is there no proof at all that this folder was ever finished? An older program left it, or its files are gone.
    是不是哪里都证明不了这个文件夹抓完过？它是旧程序留下的，或者文件丢了。
    """
    return name != "old" and name in saved_names(table) and name not in list_history(table)


def unclear_folders(table):
    """
    All folders of this table that nobody can prove to be finished, the newest first, as they are written inside data
    这张表全部说不清抓完过没有的文件夹，新的在前，写成 data 里的位置。
    """
    return [str(folder.relative_to(DATA)) for folder in list_versions(table) if is_unclear(table, folder.name)]


def remember_versions(table):
    """
    Write down which versions there are. Nothing is ever taken out of this list.
    记下现在有哪些版本，记过的从不删掉。
    """
    if list_history(table) == read_history(table):      # 没有新的就不写 / nothing new, nothing is written
        return
    with writing_history():
        write_file(history_file(table), {"format": 1, "versions": list_history(table)})


def remember_all(*, rebuilding=False):
    """
    Write down the versions of all tables, before any task starts and before the index is made again. Older programs wrote no list.
    It only adds, so it can be done again at any time, also after it was interrupted.
    把全部表的版本都记下来。开始任务之前、重建索引之前都要做，因为旧程序没有写这份记录。只增加，不改不删，所以随时可以重做，中途退出后也能接着补。
    """
    codes = {name: code for code, (name, *_) in DATABASES.items()}
    try:
        keys = {*find_traces()[0]}
        keys |= {(codes[path.parent.name], path.name) for path in (DATA / "archive").glob("*/*") if path.parent.name in codes}
        keys |= {(codes[path.parent.name], path.name.removesuffix(".json.gz")) for path in (DATA / "raw").glob("*/*.json.gz") if path.parent.name in codes}
        for code, table_id in sorted(keys):
            try:
                remember_versions({"code": code, "id": table_id})
            except ValueError as e:     # 这张表的记录坏了：原样留着，轮到它时会写明。读不到文件是另一回事 / the list of this table is damaged: it stays, the table itself says so
                if isinstance(e.__cause__, OSError) and not isinstance(e.__cause__, gzip.BadGzipFile):
                    raise e.__cause__
                # 有的版本文件夹不在了，只剩索引里的线索，这时才保留原索引。文件夹都在，或者任务记录里也有它，重建不会丢线索，不该连累其他表
                # keep the old index only if it is the last proof of a version whose files are gone. If the folder is there or the tasks know it too, nothing is lost, and the other tables go on
                table = {"code": code, "id": table_id}
                here = {folder.name for folder in [*list_versions(table), *given_up(table)] if (folder / LAST_FILE).exists()}
                if rebuilding and find_traces()[2].get((code, table_id), set()) - here:
                    raise HistoryNotSaved(f"Cannot rebuild the index while the version history is damaged: {e}") from e
    except (OSError, sqlite3.Error) as e:
        raise HistoryNotSaved(f"The list of saved versions cannot be written in {DATA / 'history'}, so nothing is fetched: {type(e).__name__}: {e}") from e


def was_finished(folder):
    """
    Was this version ever finished? If it was and its version.json.gz is gone, it is damaged. That is not the same as a
    version that was never fetched to the end, and nobody may go on with it.
    这个版本抓完过吗？抓完过、version.json.gz 却丢了，是损坏，不能当成没抓完接着用。
    """
    return (folder / LAST_FILE).exists() or read_decisions(folder)[-1]["decision"] in (USED, UNREADABLE)


def read_decisions(folder):
    """
    What was decided about this version, the oldest first: STARTED, REFUSED, ACCEPTED by the user, USED. Without the file, or if it is damaged,
    nobody knows, then it is UNREADABLE. Versions of older programs have no such file, but they have a version.json.gz.
    对这个版本做过的决定，旧的在前：STARTED 开始抓，REFUSED 被拒绝，ACCEPTED 用户接受，USED 换上了。没有这个文件或文件坏了，就说不清，是 UNREADABLE。
    旧程序存的版本没有这个文件，但都有 version.json.gz。
    """
    try:
        found = read_file(folder / DECISION_FILE)["decisions"]
        if found and all(x["decision"] in (STARTED, REFUSED, ACCEPTED, USED) for x in found):
            return found
    except Exception:       # 坏文件什么错都可能出 / a bad file can give any error
        pass
    return [{"decision": UNREADABLE}]


def write_decision(folder, decision, **more):
    """
    Add one decision, the earlier ones stay. more: the reason
    加上一条决定，以前的都留着。more 是原因。
    """
    before = [x for x in read_decisions(folder) if x["decision"] != UNREADABLE]
    write_file(folder / DECISION_FILE, {"format": 1, "decisions": [
        *before, {"decision": decision, "time": datetime.now().isoformat(timespec="microseconds"), **more}]})


def all_versions(table):
    """
    The folders of all versions, also the ones that are not finished, the newest first
    所有版本的文件夹，包括没抓完的，新的在前。
    """
    # 名字不是抓取时间的文件夹，和一个文件都没存下的空文件夹，都不是版本
    # a folder whose name is not a time, or a folder in which nothing was saved yet, is not a version
    return sorted((path for path in table_folder(table).glob("*") if VERSION_NAME.match(path.name) and any(path.glob("*.json.gz"))), reverse=True)


def new_version(table):
    """
    The folder for a new version. It is made when the first file is saved.
    新版本的文件夹，保存第一个文件时才真正建立。
    """
    folder = table_folder(table) / f"{datetime.now():%Y%m%d_%H%M%S_%f}"
    while folder.exists():
        folder = folder.with_name(folder.name + "_again")
    return folder


def batch_file(folder, number):
    return folder / f"{number:03}.json.gz"


def save_batch(folder, number, record):
    """
    Save one response: 0 is the indicators, 1, 2, 3 ... are the values
    保存一个响应：0 是指标清单，1、2、3…… 是数值。
    """
    path = batch_file(folder, number)
    if path.exists():
        raise FileExistsError(f"{path} is already saved")
    if not (folder / DECISION_FILE).exists():       # 先记下“开始抓了”，再存第一个响应 / first say that it was started, then save the first response
        write_decision(folder, STARTED)
    write_file(path, {"number": number, "kind": "values" if number else "indicators", **record})


def file_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_file(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f, parse_float=str)      # 小数保留原文 / keep decimals as text


def read_batches(folder, count):
    """
    Read the first count files of a version. Return the records and the data in them.
    读取一个版本的前 count 个文件，返回记录和里面的数据。
    """
    records = [read_file(batch_file(folder, number)) for number in range(count)]
    for record in records:
        check_time(record["fetched_at"])
    return records, [read_response(record["response"]) for record in records]


def asked_years(fetched_at):
    """
    The year in which a request was made. A request sent just before New Year can be answered after it, also when it
    had to be tried again, so in the first hour of a year the year before is right too. Nothing is lost by that:
    the first period of the new year is not over yet.
    请求是哪一年发出的。年底最后一刻发出的请求，可能过了年才收到，重试时更晚，所以新年第一个小时里，上一年也算对。
    这样不会漏数据：新年的第一期还没有结束。
    """
    time = datetime.fromisoformat(fetched_at)
    return {time.year, (time - timedelta(hours=1)).year}


# 不是坏文件，数值照样能用；但不算完整，下次采集要重抓 / not a bad file, its values can be used, but it is not complete and is fetched again next time
LATE = "1948 was not asked for, the table must be fetched again"


def asked_late(table, record):
    """
    Did an older program ask for this yearly table only from 1949 on? The response is good, but 1948 was never asked for.
    是不是旧程序从 1949 年开始请求的年度表？响应本身是好的，只是从来没有问过 1948 年。
    """
    return FIRST_YEAR[table["code"]] < OLD_FIRST_YEAR and record["kind"] == "values" \
        and record["request"]["json"]["dts"][0].startswith(str(OLD_FIRST_YEAR))


def check_request(table, group, number, record):
    """
    Is this the right file, and did its request ask for the whole table: this table, these indicators,
    all periods and all areas? group is None for the list of indicators. Nothing may be added to the request.
    文件的位置对不对，请求问的是不是整张表：表、指标、全部期间、全部地区都要对，也不能多出别的条件。
    指标清单的 group 是 None。旧程序从 1949 年开始请求的年度表也认得出来，见 asked_late。
    """
    if record["number"] != number or record["kind"] != ("indicators" if group is None else "values"):
        raise ValueError(f"file {number} is not in the right place")
    path, method = ("new/queryIndicatorsByCid", "GET") if group is None else ("stream/esData", "POST")
    if (record["method"], record["url"], record["status"]) != (method, BASE + path, 200):
        raise ValueError(f"file {number} has a wrong address or status")
    # 结束年份每年都会变，用这个文件自己的抓取年份 / the last year changes, so use the year of this file
    wanted = [{"params": indicator_request(table)}] if group is None else \
        [{"json": value_request(table, [x["_id"] for x in group], year, first)}
         for year in asked_years(record["fetched_at"]) for first in (FIRST_YEAR[table["code"]], OLD_FIRST_YEAR)]
    if record["request"] not in wanted:
        raise ValueError(f"file {number} was not asked for this whole table")


def check_requests(table, indicators, records):
    """
    Did every request ask for this table, and for the right group of indicators?
    每个请求问的是不是这张表，指标分组对不对？
    """
    check_request(table, None, 0, records[0])
    groups = split_indicators(table, indicators)
    if len(records) != len(groups) + 1:
        raise ValueError(f"{len(records)} files, but {len(groups) + 1} are needed")
    for number, (group, record) in enumerate(zip(groups, records[1:]), 1):
        check_request(table, group, number, record)


def finish_version(table, folder, count):
    """
    All responses are saved. Build the table again from the files, only then the version is finished.
    响应都存好后，先用文件把表还原一遍，没问题才算这个版本完成。
    """
    records, data = read_batches(folder, count)
    check_requests(table, read_indicators(data[0]), records)
    check_table(table, read_indicators(data[0]), data[1:], int(records[-1]["fetched_at"][:4]))
    write_file(folder / LAST_FILE, {
        "format": 1,
        "database": DATABASES[table["code"]][0],
        "table": table,                 # 当时目录里的编号、名称、路径和说明 / as it was in the catalog at that time
        "version": folder.name,
        "started_at": records[0]["fetched_at"],
        "fetched_at": records[-1]["fetched_at"],
        "files": [{"name": path.name, "sha256": file_digest(path)}
                  for path in (batch_file(folder, number) for number in range(count))],
    })


def check_last_file(folder, last):
    """
    Check version.json.gz: does it belong to this folder, and does it list every file once with its digest?
    检查 version.json.gz：是不是属于这个文件夹，每个文件是不是都列了一次、都有校验码。
    """
    table = last["table"]
    if last["format"] != 1 or last["format"] is True:
        raise ValueError("unknown format")
    if last["version"] != folder.name:
        raise ValueError("wrong version")
    if (last["database"], table["id"]) != (folder.parent.parent.name, folder.parent.name) \
            or DATABASES[table["code"]][0] != last["database"]:
        raise ValueError("wrong table or database")
    if [x["name"] for x in last["files"]] != [batch_file(folder, n).name for n in range(len(last["files"]))]:
        raise ValueError("the list of files is wrong")
    if not all(set(x) == {"name", "sha256"} and isinstance(x["sha256"], str) and re.fullmatch("[0-9a-f]{64}", x["sha256"]) for x in last["files"]):
        raise ValueError("a digest is missing")


def check_times(last, times):
    """
    The times of the version must be the times of its first and last response
    版本的起止时间要和第一个、最后一个响应的时间一样。
    """
    if (last["started_at"], last["fetched_at"]) != (times[0], times[-1]) or last["started_at"] > last["fetched_at"]:
        raise ValueError("the times do not match the responses")


def load_version(folder, last=None):
    """
    Build a table again, only from the files of one version. Other files in the folder do not matter.
    last: a copy of its version.json.gz, only if that file cannot be used.
    只用一个版本里的文件还原整张表。文件夹里多出来的其他文件不影响。last 是 version.json.gz 的副本，这个文件不能用时才给。
    """
    if last is None and not (folder / LAST_FILE).exists():
        raise ValueError(f"{LAST_FILE} is missing")
    try:
        last = last or read_file(folder / LAST_FILE)
        check_last_file(folder, last)
    except Exception as e:      # 写明是哪个文件坏了 / say which file is damaged
        raise ValueError(f"{LAST_FILE} is damaged: {type(e).__name__}: {e}")
    names = [x["name"] for x in last["files"]]
    for x in last["files"]:
        if not (folder / x["name"]).exists():
            raise ValueError(f"{x['name']} is missing")
        if file_digest(folder / x["name"]) != x["sha256"]:
            raise ValueError(f"{x['name']} was changed after it was saved")
    records, data = read_batches(folder, len(names))
    indicators = read_indicators(data[0])
    check_requests(last["table"], indicators, records)
    check_times(last, [record["fetched_at"] for record in records])
    return {"database": last["database"], "table": last["table"], "fetched_at": last["fetched_at"],
            "indicators": indicators, "results": data[1:], "version": last["version"],
            "times": [record["fetched_at"] for record in records[1:]],      # 每个数值响应的抓取时间 / when each response with values was fetched
            "late": any(asked_late(last["table"], record) for record in records)}


def check_time(text):
    """
    The program always writes date and time, without a time zone.
    Anything else cannot be compared with the times in the database.
    程序写的时间都有日期和时刻，不带时区，其他写法没法比较先后。
    """
    if "T" not in text or datetime.fromisoformat(text).tzinfo:
        raise ValueError(f"wrong time format: {text}")


def check_doc(table, doc):
    """
    Is this file really the table we want, and is it complete?
    """
    if doc["database"] != DATABASES[table["code"]][0]:
        raise ValueError("wrong database")
    if (doc["table"]["code"], doc["table"]["id"]) != (table["code"], table["id"]):
        raise ValueError("wrong table")
    check_time(doc["fetched_at"])
    check_table(table, doc["indicators"], doc["results"], int(doc["fetched_at"][:4]))


def load(table):
    """
    Read the version in use: the newest version that was ever finished, or the old file if there was no version.
    If it is gone or damaged, no older one takes its place.
    读取正在用的版本：抓完过的最新版本，没有版本时用旧文件。它不见了或损坏了，也不拿更早的代替。
    """
    return load_saved(table, known_names(table)[0])


def gone_reason(table, name):
    """
    Why a version that was saved once cannot be read
    曾经保存过的版本为什么读不出。
    """
    if name == imported_name(table, read_history(table)):       # 不是版本名，是入库内容的抓取时间 / not a name, but the time of what was imported
        return f"version {name} is gone: the database has a version that was fetched at this time, but its files are not there any more"
    return f"version {name} is gone, its files are not there any more"


def load_saved(table, name, copy=False):
    """
    Read one version by its name. copy: if only its version.json.gz is damaged, use the copy of it. The digests in the copy must
    fit every response, so nothing has changed. Then the content has "restored".
    按名字读一个版本。copy 为 True 时，如果只是 version.json.gz 坏了，就用它的副本：副本里的校验码要和每个响应都对得上，
    才能证明内容没有变。这样读出来的内容带有 restored。
    """
    if name not in saved_names(table):
        raise ValueError(gone_reason(table, name))
    if name == "old":
        return read_file(table_file(table))
    folder = table_folder(table) / name
    try:
        return load_version(folder)
    except Exception:       # 坏文件什么错都可能出 / a bad file can give any error
        last = read_history(table).get(name) if copy else None
        if last:
            with contextlib.suppress(Exception):
                return {**load_version(folder, last), "restored": True}
        raise


def load_good(table):
    """
    For reading only: the newest version that is good. If the newest one is damaged, an older one is used.
    Return the content and the problem. One of them is None.
    只供查看：最新的一个好版本。最新版本损坏时，退回更早的好版本。
    """
    doc, problem = load_checked(table)
    if doc:
        return doc, None
    readers = [(load_version, folder) for folder in list_versions(table)] + [(read_file, table_file(table))]
    for read, place in readers:
        try:
            doc = read(place)
            check_doc(table, doc)
            return doc, None
        except Exception:       # 坏的跳过，找下一个 / skip a bad one and try the next
            continue
    return None, problem


def load_checked(table):
    """
    Read a saved table only once and check it.
    Return the content and the problem. One of them is None.
    """
    try:
        if not known_names(table):
            return None, "not saved"
        doc = load(table)
        check_doc(table, doc)
        # 和数据库冲突过的文件不算完成，下次会重抓
        if conflict_file(doc).exists():
            return None, "Conflict: another file with the same time is in the database"
    except Exception as e:      # 坏文件什么错都可能出，不能让它中断整个程序
        return None, f"{type(e).__name__}: {e}"
    doc["table"] = table        # 表的路径以目录为准，不用文件里记的
    return doc, None


def file_problem(table):
    """
    What is wrong with the saved file? Return None if it is good.
    """
    return load_checked(table)[1]


def write_file(path, doc):
    """
    Write a temporary file first, then rename it.
    If anything fails, remove the temporary file and keep the old file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # 名字里带进程编号，只会清理自己这次的临时文件
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with gzip.open(temp, "wt", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False)
        temp.replace(path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def save_rejected(table, error):
    """
    Keep the response that did not pass the check, in data/rejected
    """
    if error.evidence is None:
        return
    now = datetime.now()
    path = DATA / "rejected" / DATABASES[table["code"]][0] / f"{table['id']}_{now:%Y%m%d_%H%M%S_%f}.json.gz"
    write_file(path, {"table": table, "fetched_at": now.isoformat(timespec="seconds"),
                      "reason": str(error), **error.evidence})
    log("    The bad response is kept in", path.relative_to(DATA.parent))


def get_digest(doc):
    """
    The same content always has the same digest
    """
    text = json.dumps([doc["indicators"], doc["results"]], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


def conflict_file(doc):
    """
    Where a conflicting file is kept. Another time or another content gives another name.
    """
    table = doc["table"]
    name = hashlib.sha256((doc["fetched_at"] + get_digest(doc)).encode()).hexdigest()[:16]
    return DATA / "rejected" / DATABASES[table["code"]][0] / f"{table['id']}_conflict_{name}.json.gz"


def has_conflict(table):
    """
    Is there any conflicting file of this table? It only looks at the names, nothing is read.
    这张表有没有留下过冲突文件。只看文件名，不读内容。
    """
    return any((DATA / "rejected" / DATABASES[table["code"]][0]).glob(f"{table['id']}_conflict_*.json.gz"))


def keep_conflict(doc, reason):
    """
    Keep a file that conflicts with the database, in data/rejected.
    The file in data/raw is not changed.
    """
    path = conflict_file(doc)
    # 同一个冲突文件只留一份
    if not path.exists():
        write_file(path, {**doc, "reason": reason})
    log("    The conflicting file is kept in", path.relative_to(DATA.parent))


def save_tree(tree):
    """
    Save the catalog tree of one database. Every time a new file, old files are kept.
    """
    name = tree["fetched_at"].replace("-", "").replace(":", "").replace("T", "_").replace(".", "_")
    path = DATA / "catalog" / f"{tree['code']}_{name}.json.gz"
    # 时间完全一样时名字加长，不覆盖旧文件。加长的名字排在后面，仍算较新的
    while path.exists():
        path = path.with_name(path.name.replace(".json.gz", "_again.json.gz"))
    write_file(path, tree)


def list_trees(code):
    """
    The saved catalog trees of one database, the newest first
    """
    return sorted((DATA / "catalog").glob(f"{code}_*.json.gz"), reverse=True)


def load_catalog(code):
    """
    Read the old catalog file, it only has the tables. It is not written any more.
    """
    path = DATA / f"catalog_{code}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def catalog_draft_file(code):
    """
    Path to the resumable catalog draft for one database.
    单个库的目录断点续采草稿文件路径。
    """
    return DATA / "catalog_drafts" / f"{code}.json.gz"


def save_catalog_draft(code, draft):
    """
    Atomically persist an in-progress catalog draft so interrupted batches can resume.
    原子保存目录抓取草稿，便于分批或中断后断点续采。
    """
    write_file(catalog_draft_file(code), draft)


def load_catalog_draft(code):
    """
    Load the saved catalog draft of one database, or None if missing or unreadable.
    读取单个库的目录草稿；不存在或损坏时返回 None。
    """
    path = catalog_draft_file(code)
    if not path.exists():
        return None
    try:
        draft = read_file(path)
        return draft if isinstance(draft, dict) and draft.get("code") == code else None
    except Exception:
        return None


def remove_catalog_draft(code):
    """
    Remove a completed catalog draft once the validated tree has been saved.
    完整目录校验并正式落盘后删除对应草稿文件。
    """
    catalog_draft_file(code).unlink(missing_ok=True)
