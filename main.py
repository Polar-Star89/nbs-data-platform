"""
Main file: run the crawler
"""
import sys

from catalog import get_tables
from client import RequestFailed, StopCrawling
from config import MAX_FAILS
from fetcher import fetch_table
from storage import is_done, save


def crawl(limit):
    """
    Crawl the tables that are not done yet.
    limit: how many tables to crawl, 0 means no limit
    """
    tables = get_tables()
    todo = [t for t in tables if not is_done(t)]
    print(f"Found {len(tables)} tables, {len(todo)} left to crawl")
    if limit:
        todo = todo[:limit]

    fails = 0
    for n, table in enumerate(todo, 1):
        print(f"[{n}/{len(todo)}] {table['path']}")
        try:
            indicators, results = fetch_table(table)
        except RequestFailed as e:
            print("    Failed, will try again next time:", e)
            fails += 1
            if fails >= MAX_FAILS:
                raise StopCrawling(f"{fails} tables failed in a row. Please check the network.")
            continue
        save(table, indicators, results)
        print(f"    Saved, {len(indicators)} indicators")
        fails = 0
    print("Finished")


def main():
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    try:
        crawl(limit)
    except (StopCrawling, RequestFailed) as e:
        print("Stopped:", e)
    except KeyboardInterrupt:
        print("\nStopped. The next run will continue from here.")


if __name__ == "__main__":
    main()
