"""
Who may send requests? Only one program at a time, and nobody after the website has refused us or too many tables failed.
Every command that asks the website does it inside online(). client.py looks again before every single request.
Everything is kept in config.HOME, which never moves: another data folder must not give a second lock or end a stop.
    tasks.lock          held by the program that may send requests now
    blocked.json        why nothing may be sent. It is also there while a request waits for its answer
    failures.json       how many tables failed in a row, for all tasks and programs together
谁可以发请求？同一时间只能有一个程序；网站限制访问或连续太多张表失败以后，谁都不能发，直到用户明确说继续。
所有要访问网站的命令都在 online() 里面运行。client.py 在每次请求之前还会再查一次。
三个文件都放在位置固定的 config.HOME 里：换数据文件夹不会多出一把锁，也不能绕过停止。
"""
import contextlib
import fcntl
import json
import os
import threading
import time
from datetime import datetime

import config
import progress
import storage
from client import Blocked, StopCrawling

UNFINISHED = "the last request was interrupted, so nobody knows whether the website restricted access"


class Busy(StopCrawling):
    """
    Something else is running
    已经有别的在运行。
    """


class NotWritable(StopCrawling):
    """
    A stop could not be written down, so no request is sent
    停止记录写不进去，所以不发请求。
    """
    def __init__(self, error):
        super().__init__(f"No request is sent, because the stop record cannot be written in {config.HOME}: {type(error).__name__}")


@contextlib.contextmanager
def only_one():
    """
    Take the lock, or raise Busy. It works for threads and for several programs, whatever data folder they use.
    The system opens the lock again if a program dies.
    拿到锁才能继续，拿不到就报 Busy。对线程和几个同时开着的程序都有效，不管它们用哪个数据文件夹。程序意外退出时，系统会自动解锁。
    """
    path = config.HOME / "tasks.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        f = open(path, "w")
    except OSError as e:
        raise NotWritable(e) from e
    with f:
        for _ in range(10):
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.05)
        else:
            raise Busy("Another task is running. Only one can run at a time.")
        yield


def is_running():
    """
    Is any program or thread holding tasks.lock right now?
    Reads without writing, so it works even when the disk is full.
    现在是不是有程序或线程正在拿着 tasks.lock？只读不写，磁盘写满时也能判断。
    """
    path = config.HOME / "tasks.lock"
    try:
        f = open(path, "r")
    except OSError:
        return False
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


# ---- 全部停下的记录 / the record of a stop ----

def block_file():
    return config.HOME / "blocked.json"


def failures_file():
    return config.HOME / "failures.json"


def running_task():
    """
    The number of the task that is running, None without a task
    正在运行的任务编号，没有任务时是 None。
    """
    run = progress.current.get()
    return run and run.task_id


def now():
    return datetime.now().isoformat(timespec="microseconds")


def save(path, content):
    """
    Write a temporary file first, then rename it. Return the open file, it is locked until it is closed.
    先写临时文件再改名。返回打开的文件，关闭之前一直锁着。
    """
    temp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        f = open(temp, "w", encoding="utf-8")
        try:
            fcntl.flock(f, fcntl.LOCK_EX)       # 先锁住再改名，别人看到它时一定是锁着的 / lock it first, so nobody ever sees it open
            json.dump(content, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
            temp.replace(path)
            return f
        except BaseException:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    except OSError as e:
        raise NotWritable(e) from e


unsaved = {}        # 没能写进文件的停止原因，时间 -> 原因 / reasons that could not be written into the file


def stop(error, task_id=None, at=None):
    """
    Write down why nothing may be sent any more. If this fails, the note of asking() is still there and stops everybody;
    this program also remembers the real reason.
    记下为什么全部停下。写不进去时，asking() 事先写的内容还在，所有程序照样停下；本程序另外记住真正的原因。
    """
    block = {"time": at or now(), "kind": error.kind, "status": error.status, "reason": str(error),
             "task_id": task_id or running_task(), "folder": str(storage.DATA), "resumed_at": None}
    error.saved = True
    try:
        save(block_file(), block).close()
    except NotWritable as e:
        unsaved[block["time"]] = block
        print(e)


@contextlib.contextmanager
def asking():
    """
    Everything between sending a request and judging its answer runs in here. A stop is written down before the request
    is sent, and it is removed only when the answer was fine. So it does not matter when the program dies,
    or whether anything can be written later. While the program lives it holds the lock of the file, see read_stop().
    Set answer["sent"] right before the request is sent: an interruption after that always leaves the stop.
    从发出请求到判断完回答都在这里面。发请求之前就先记成“停下”，确认回答正常才删掉。
    所以程序在哪一刻退出、之后还能不能写文件，都不影响停下。程序活着时锁住这个文件，见 read_stop()。
    请求发出前的一刻要设置 answer["sent"]：从那以后不管怎么中断，停止记录都留着。
    """
    note = {"time": now(), "kind": "UNFINISHED", "status": None, "reason": UNFINISHED,
            "task_id": running_task(), "folder": str(storage.DATA), "resumed_at": None}
    answer = {"sent": False}
    try:
        with save(block_file(), note):
            try:
                yield answer
            except Blocked as e:
                stop(e, at=note["time"])
                raise
            # 只有走到这里，回答才是判断完的 / only here the answer has been judged to the end
            try:
                block_file().unlink(missing_ok=True)
            except OSError as e:
                raise NotWritable(e) from e
    except (Blocked, NotWritable):
        raise
    except BaseException:       # Ctrl+C 或别的错误 / Ctrl+C or any other error
        # 请求还没发出去，网站不可能拒绝过，可以删；发出去以后的都留着，等用户说继续
        # nothing was sent, so the website cannot have refused us. After that the stop stays until the user says go on
        if not answer["sent"]:
            block_file().unlink(missing_ok=True)
        raise


def read_stop():
    """
    What blocked.json says, None if it does not stop anything
    blocked.json 里的停止记录，没有停下时返回 None。
    """
    while True:
        try:
            with open(block_file(), encoding="utf-8") as f:
                # 缺了哪一项都不影响停下，后面照样能点继续 / whatever is left out, it still is a stop, and the user can still end it
                found = {"time": None, "kind": "DAMAGED", "status": None, "reason": "the record of the stop is not complete",
                         "task_id": None, "folder": None, "resumed_at": None, **json.load(f)}
                if found["resumed_at"]:
                    return None
                if found["kind"] != "UNFINISHED":
                    return found
                try:
                    fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    return None         # 那个程序还在等回答 / that program is still waiting for its answer
                # 打开之后文件可能刚被删掉或换掉，那就重新看 / it may have been removed or replaced since we opened it, then look again
                if block_file().stat().st_ino == os.fstat(f.fileno()).st_ino:
                    return unsaved.get(found["time"], found)
        except FileNotFoundError:
            if not block_file().exists():
                return None


def read_failures():
    """
    How many tables failed in a row, and when the last one did. Raise an error if the file cannot be read.
    连续失败了几张表，以及最后一次的时间。文件读不出来时报错。
    """
    try:
        found = json.loads(failures_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"count": 0, "time": None}
    if type(found["count"]) is not int or found["count"] < 0:
        raise ValueError("wrong number of failures")
    return {"count": found["count"], "time": found["time"]}


def read_block():
    """
    Why nothing may be sent now, as {"time", "kind", "status", "reason", "task_id", "folder"}. None if requests are allowed.
    This is the only place that decides it. Everything is in files, so a restart does not change it.
    现在为什么不能发请求，可以发时返回 None。能不能发只由这里决定。内容都在文件里，所以重启后还在。
    """
    nothing = {"time": None, "status": None, "task_id": None, "folder": None}
    try:
        block, failures = read_stop(), read_failures()
    except (OSError, ValueError, KeyError, TypeError):      # 读不出来，不知道能不能发，就不发 / nobody can know, so nothing is sent
        return {**nothing, "kind": "DAMAGED", "reason": f"{block_file().name} or {failures_file().name} cannot be read"}
    if block is None and failures["count"] >= config.MAX_FAILS:
        return {**nothing, "time": failures["time"], "kind": "FAILURES", "reason": too_many(failures["count"])}
    return block


def clear_block(block):
    """
    The user said go on. blocked.json stays and says when, until the next request. The failures are counted from 0 again.
    用户明确说继续。blocked.json 保留到下一次请求，记下是什么时候继续的。连续失败从 0 重新计。
    """
    save(failures_file(), {"count": 0, "time": None}).close()
    save(block_file(), {**block, "resumed_at": now()}).close()
    unsaved.clear()


def check_block():
    """
    Raise Blocked if nothing may be sent
    现在不能发请求时，报 Blocked。
    """
    block = read_block()
    if block:
        error = Blocked(f"No request is sent since {block['time']}: {block['reason']}. "
                        "If the website works again, go on with: python tasks.py resume", block["kind"], block["status"])
        error.saved = True      # 这次停下已经记过了 / this stop is already written down
        raise error


# ---- 连续失败 / failures in a row ----

def too_many(count):
    return f"{count} tables failed in a row. Please check the network."


def count_failure():
    """
    One more table could not be fetched. Return how many failed in a row, in all tasks and programs together.
    又有一张表抓取失败。返回连续失败了几张，所有任务和程序一起算。
    """
    count = read_failures()["count"] + 1
    save(failures_file(), {"count": count, "time": now()}).close()
    return count


def clear_failures():
    """
    A table was really fetched from the website, so the failures are not in a row any more
    真正从网站抓到了一张表，连续失败重新从 0 计。
    """
    if read_failures()["count"]:
        save(failures_file(), {"count": 0, "time": None}).close()


# ---- 入口 / the entrance ----

@contextlib.contextmanager
def online(task_id=None):
    """
    Everything that asks the website runs in here. Before the first request it makes sure that a stop could be written down.
    task_id: the task that is running.
    访问网站的操作都在这里面运行。发第一个请求之前，先确认停止记录写得进去。task_id 是正在运行的任务。
    """
    with only_one():
        check_block()
        # 试写一次。写的是“已经继续”，所以程序在这里被结束也不会变成停下 / only try to write. It says "resumed", so dying here is not a stop
        save(block_file(), {"resumed_at": now()}).close()
        save(failures_file(), read_failures()).close()
        try:
            yield
        except Blocked as e:
            if not e.saved:     # 不是某一次请求引起的，例如连续失败 / not because of one request, for example failures in a row
                stop(e, task_id)
            print("No more requests are sent. If the website works again, go on with: python tasks.py resume")
            raise
        except KeyboardInterrupt:
            if read_block():        # 请求已经发出，不知道网站怎么回答 / a request was on its way, nobody knows the answer
                print("\nThe last request was interrupted, so no more requests are sent. Go on with: python tasks.py resume")
            raise
