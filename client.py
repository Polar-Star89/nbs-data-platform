"""
Client:
Send a request to the website
"""

import http.client
import json
import random
from datetime import datetime

import requests
import urllib3

import progress
from config import BASE, MAX_REQUESTS, RETRY_WAITS, WAIT


request_count = 0
# 连接最多等 10 秒：IPv6 地址连不上时，很快就会改用 IPv4。读取最多等 90 秒
# 10 seconds to connect: if the IPv6 address does not answer, IPv4 is used soon. 90 seconds to read
TIMEOUT = (10, 90)


class StopCrawling(Exception):
    """
    Serious: The entire program must be stopped
    严重问题：整个程序都要停下。
    """


class Blocked(StopCrawling):
    """
    The website refused us (401, 403, 429), sent something that is not data, or too many tables failed in a row.
    Nothing more may be sent by any task until the user says go on, see lock.py.
    kind never changes, a program can use it: RESTRICTED, NOT_DATA, UNREADABLE or FAILURES.
    网站拒绝访问（401、403、429）、返回的不是数据，或连续太多张表失败。用户明确说继续之前，任何任务都不能再发请求，见 lock.py。
    kind 固定不变，给程序判断用：RESTRICTED 是限制访问，NOT_DATA 是返回的不是数据，UNREADABLE 是回答的开头就读不懂，FAILURES 是连续失败。
    """
    def __init__(self, message, kind, status=None):
        super().__init__(message)
        self.kind, self.status = kind, status
        self.saved = False      # 有没有写进停止记录 / whether it is in the record of the stop


class RequestFailed(Exception):
    """
    Not serious: Skip this table and continue to the next one.
    不严重：跳过这张表，接着处理下一张。
    """
    evidence = None     # 没通过检查的原始响应，留作证据


def ask_once(method, path, **kwargs):
    """
    Ask website once check success or failure
    return (data, original text of the response) and problem
    只问网站一次，检查成功还是失败，返回（数据，响应原文）和问题。
    """
    import lock     # lock.py 也要用这个文件里的 Blocked，所以在这里才导入 / lock.py needs Blocked from this file, so it is imported here

    if request_count >= MAX_REQUESTS:
        raise StopCrawling(f"{MAX_REQUESTS} requests have already been sent. Run it again later.")
    # 任务暂停或停止时，在这里就停下，不发请求 / a paused or stopped task ends here, nothing is sent
    progress.wait(random.uniform(*WAIT))
    # 不管从哪里进来，停下以后都不能发 / whoever calls this, nothing is sent after a stop
    lock.check_block()
    answer = {}
    try:
        # 从发出到判断完都在 asking 里，不管中途出什么事，都不会忘记网站拒绝过 / see asking(): whatever happens in here, a refusal is not forgotten
        with lock.asking() as answer:
            return send_once(answer, method, path, **kwargs)
    finally:
        close(answer.get("response"))       # 停止原因已经存好，再关连接 / the reason of a stop is saved before this


def close(response):
    """
    End the connection, also when the content was not read. An error here must not hide why everything stops.
    关闭连接，正文没读完也关。这里出错不能盖过停止的原因。
    """
    try:
        if response is not None:
            response.close()
    except Exception as e:
        progress.log(f"Cannot close the connection: {type(e).__name__}: {e}", level="DEBUG")


def check_status(status):
    """
    Raise Blocked if this status code means that everything has to stop
    这个状态码说明要全部停下时，报 Blocked。
    """
    if status in (401, 403, 429):
        raise Blocked(f"The website has restricted access. Status Code: {status}", "RESTRICTED", status)
    if status is not None and 300 <= status < 400:      # 让我们去别的地址，可能是登录或验证页面 / we are sent somewhere else, maybe to a login page
        raise Blocked(f"Return is not data. Status Code: {status}", "NOT_DATA", status)


def look_into(error):
    """
    There is no response, only an error. Return (status code, whether the website has answered something that cannot be understood).
    http.client reads the first line with the status code before the headers. If the headers are broken or never end, requests only
    gives the error, but the status code is still in the HTTPResponse that failed. None means that it was really not read.
    没有拿到响应，只有错误。返回（状态码，网站是不是回答了读不懂的内容）。
    http.client 先读带状态码的第一行，再读响应头。响应头坏了或一直不结束时，requests 只给出错误，但读到的状态码还留在出错的 HTTPResponse 里。
    None 表示真的没有读到，不猜。
    """
    status, broken = None, False
    while error is not None:        # 一个错误里包着另一个 / one error is inside another
        # 没有回答就断线也是 BadStatusLine 的一种，那是普通的网络错误 / a lost connection without an answer is a BadStatusLine too, but that is a network error
        broken = broken or isinstance(error, (http.client.BadStatusLine, http.client.LineTooLong, http.client.UnknownProtocol, urllib3.exceptions.InvalidHeader)) \
            and not isinstance(error, http.client.RemoteDisconnected) or type(error) is http.client.HTTPException
        trace = error.__traceback__
        while trace is not None:
            for answer in list(trace.tb_frame.f_locals.values()):
                if isinstance(answer, http.client.HTTPResponse) and isinstance(answer.status, int):
                    status = answer.status
            trace = trace.tb_next
        error = error.__cause__ or error.__context__
    return status, broken


def is_connecting(error):
    """
    Was it interrupted while urllib3 was still looking for the address or connecting? Then nothing was sent yet.
    If it is not clear, the answer is no, and the stop stays.
    中断的时候，urllib3 是不是还在查地址或建立连接？是的话，请求还没有发出去。说不清时算不是，停止记录就留着。
    """
    trace = error.__traceback__
    while trace is not None:
        if trace.tb_frame.f_code.co_name == "_new_conn" and trace.tb_frame.f_globals.get("__name__") == "urllib3.connection":
            return True
        trace = trace.tb_next
    return False


def send_once(answer, method, path, **kwargs):
    """
    Send one request and judge the answer, for ask_once. The status code comes first and is judged before the content is read,
    so a refusal counts even when its content is cut off or cannot be decoded.
    发一次请求并判断回答，由 ask_once 调用。状态码先到，先判断它，再读正文：就算正文不完整或解码失败，网站拒绝过也算数。
    """
    global request_count
    request_count += 1
    progress.count_request()
    progress.log(f"Request: {method} {path}", level="DEBUG")

    def came(r, **_):       # 状态码一到就记下来，后面不管出什么错都还在 / keep it as soon as the status code is here, whatever fails after that
        answer["response"] = r
        check_status(r.status_code)     # 马上判断：requests 接着会解析跳转地址、读跳转的正文，那时可能出错或等很久 / judge now: requests would go on with the redirect, which can fail or take long

        # 库可能忽略无效的长度并继续读正文 / The HTTP library may ignore an invalid length and continue reading.
        length = getattr(r, "headers", {}).get("Content-Length")
        if isinstance(length, str):
            sizes = {part.strip(" \t") for part in length.split(",")}
            if len(sizes) != 1 or not all(n.isascii() and n.isdecimal() for n in sizes):
                raise Blocked(f"The answer of the website cannot be understood, maybe access is restricted. Status Code: {r.status_code} (Content-Length)",
                              "UNREADABLE", r.status_code)

    answer["sent"] = True       # 从这里起，不管怎么中断都要停下，见 lock.asking() / from here on every interruption is a stop, see lock.asking()
    try:
        # stream：先只收状态码，不读正文。跳转不自动跟，不然会多发没有等待、也没有判断过的请求
        # stream: only the status code comes now. Redirects are not followed, that would send more requests without waiting or judging
        r = requests.request(method, BASE + path, timeout=TIMEOUT, stream=True, allow_redirects=False, hooks={"response": came}, **kwargs)
        if answer.get("response") is not r:
            came(r)
    except requests.RequestException as e:
        status, broken = look_into(e)
        check_status(status)
        if broken:      # 网站回答了，但读不懂，可能是限制访问，不能再试 / the website has answered, but nobody can read it, maybe it is a refusal: do not try again
            raise Blocked("The answer of the website cannot be understood, maybe access is restricted"
                          + (f". Status Code: {status}" if status else "") + f" ({type(e).__name__}: {str(e)[:200]})", "UNREADABLE", status)
        # 超时、断线等，没有收到完整的开头，可以稍后再试 / a timeout or a lost connection, it can be tried again
        return None, type(e).__name__
    except KeyboardInterrupt as e:
        answer["sent"] = not is_connecting(e)
        raise
    try:
        r.content       # 现在才读正文，读过一次就留在 r 里 / the content is read only now, and r keeps it
    except requests.RequestException as e:      # 正文没传完、解码失败或读取超时，都可以稍后再试 / cut off, not decodable or too slow: try again
        return None, type(e).__name__
    # 先看是不是 JSON：不是的话，不管状态码是什么都停，可能是限制访问的页面
    try:
        # 小数保留网站的原文，不先转成浮点数，避免 1e-400 悄悄变成 0
        result = r.json(parse_float=str)
    except ValueError:
        raise Blocked(f"Return is not data. Status Code: {r.status_code}", "NOT_DATA", r.status_code)
    # 要保存原文，所以必须能一字不差地还原成文字 / the text is saved, so it must be exactly what the website sent
    try:
        text = r.content.decode("utf-8")
    except UnicodeDecodeError:
        raise Blocked("The text of the response is not UTF-8", "NOT_DATA", r.status_code)
    if r.status_code != 200:
        return None, f"Status Code: {r.status_code}"
    # 结构不对也算失败，不让程序崩溃
    if not isinstance(result, dict):
        return None, "Unexpected response structure"
    # 只认 true。文字 "false" 在 Python 里也算真，所以不能只写 if not
    if result.get("success") is not True:
        return None, f"Website message: {result.get('message')} (success: {result.get('success')!r})"
    if result.get("data") is None:
        return None, "Response has no data"
    return (result["data"], text), None


def read_response(text):
    """
    Read the original text of a response again. Use the same rules as ask_once.
    重新读取保存的响应原文，规则和 ask_once 一样。
    """
    result = json.loads(text.removeprefix("\ufeff"), parse_float=str)
    if not isinstance(result, dict) or result.get("success") is not True:
        raise ValueError("the saved response is not a success")
    if result.get("data") is None:
        raise ValueError("the saved response has no data")
    return result["data"]


def ask(method, path, with_record=False, **kwargs):
    """
    Ask website:
    If fail, just wait for a while and ask again. It can ask at most RETRY_WAITS times
    Return the data. If with_record is True, return (data, record),
    the record has the request, the time and the original text of the response.
    with_record 为 True 时，另外返回请求、时间和响应原文。
    """
    answer, problem = ask_once(method, path, **kwargs)
    for seconds in RETRY_WAITS:
        if problem is None:
            break
        progress.log(f"------ Catch problem({problem}), Try again in {seconds} seconds", level="WARNING")
        progress.wait(seconds)
        answer, problem = ask_once(method, path, **kwargs)
    if problem:
        raise RequestFailed(problem)
    data, text = answer
    if not with_record:
        return data
    # 只有 200 的响应才会走到这里 / only a 200 response gets here
    return data, {"method": method, "url": BASE + path, "request": kwargs, "status": 200,
                  "fetched_at": datetime.now().isoformat(timespec="microseconds"), "response": text}


if __name__ == "__main__":
    # 单独试一次请求时，也要遵守 lock.py 的规则 / also a single try has to follow the rules of lock.py
    import client
    from lock import online

    with online():
        data = client.ask("GET", "new/queryIndexTreeAsync", params={"pid": "", "code": "3"})
    print(data[0]["name"], data[0]["_id"])
