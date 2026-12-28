"""
The connection between the program and the task that is running.
Every message goes to the screen and to the log of the task.
Before every request, ask the task: may I go on?
程序和正在运行的任务之间的联系：每条信息既显示在屏幕上，也写进任务日志。
每次请求之前先问任务能不能继续。没有任务时只显示在屏幕上。
"""
import time
from contextvars import ContextVar

# 正在运行的任务，每个线程各有各的 / the running task, every thread has its own
current = ContextVar("current", default=None)


def log(*parts, level="INFO"):
    """
    level: DEBUG, INFO, WARNING or ERROR. DEBUG is only written to the log file, not to the screen.
    level 是重要程度。DEBUG 只写进日志文件，不显示。
    """
    text = " ".join(str(x) for x in parts)
    if level != "DEBUG":
        print(text, flush=True)
    if current.get():
        current.get().log(text, level)


def check():
    """
    Called before waiting. It raises an exception if the task was paused or stopped.
    如果任务被暂停或停止，这里会报出来，后面的请求就不会再发。
    """
    if current.get():
        current.get().check()


def wait(seconds):
    """
    Wait, but look at the task every second, so that pausing works at once
    等待，但每秒看一次任务，暂停时不用等完。
    """
    while seconds > 0:
        check()
        step = min(seconds, 1) if current.get() else seconds
        time.sleep(step)
        seconds -= step
    check()


def count_request():
    """
    Tell the running task that one request is sent
    告诉正在运行的任务：发了一次请求。
    """
    if current.get():
        current.get().count_request()
