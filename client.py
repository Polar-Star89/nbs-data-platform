"""
Client:
Send a request to the website
"""

import random
import time
import requests
from config import BASE, MAX_REQUESTS, RETRY_WAITS, WAIT


request_count = 0


class StopCrawling(Exception):
    """
    Serious: The entire program must be stopped
    """


class RequestFailed(Exception):
    """
    Not serious: Skip this table and continue to the next one.
    """


def ask_once(method, path, **kwargs):
    """
    Ask website once check success or failure
    return data and problem
    """
    global request_count
    if request_count >= MAX_REQUESTS:
        raise StopCrawling(f"{MAX_REQUESTS} requests have already been sent. Run it again later.")
    request_count += 1
    time.sleep(random.uniform(*WAIT))

    try:
        r = requests.request(method, BASE + path, timeout=90, **kwargs)
    except (requests.Timeout, requests.ConnectionError) as e:
        return None, type(e).__name__

    if r.status_code in (401, 403, 429):
        raise StopCrawling(f"The website has restricted access. Status Code: {r.status_code}")
    if r.status_code != 200:
        return None, f"Status Code: {r.status_code}"
    try:
        result = r.json()
    except ValueError:
        raise StopCrawling("Return is not data")
    if not result.get("success"):
        return None, f"Website message: {result.get('message')}"
    return result["data"], None


def ask(method, path, **kwargs):
    """
    Ask website:
    If fail, just wait for a while and ask again. It can ask at most RETRY_WAITS times
    """
    data, problem = ask_once(method, path, **kwargs)
    for seconds in RETRY_WAITS:
        if problem is None:
            return data
        print(f"------ Catch problem({problem}), Try again in {seconds} seconds")
        time.sleep(seconds)
        data, problem = ask_once(method, path, **kwargs)
    if problem is None:
        return data
    raise RequestFailed(problem)


if __name__ == "__main__":
    data = ask("GET", "new/queryIndexTreeAsync", params={"pid": "", "code": "3"})
    print(data[0]["name"], data[0]["_id"])
