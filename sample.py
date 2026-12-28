"""
Sample tables, only for tests: at least one real table from each database
python sample.py  check the saved files, no request is sent
To fetch a table, use main.py
"""
import sys

from catalog import load_tables
from clean import clean_table, summary
from fetcher import describe_missing
from storage import load_checked

# 样本表：(库编号, 表编号)
SAMPLES = [
    ("3", "c7743eefda9d44b5ad2ab0b4f29ba969"),  # 年度：人口年龄结构和抚养比
    ("3", "ffed4267bba24830beea5991d4c9bcfc"),  # 年度：人口出生率、死亡率和自然增长率
    ("3", "6331ad868e8b4f55b8e9b6e765609ce1"),  # 年度：总人口
    ("2", "ec2d57ed282f456e8d025aff035b4fad"),  # 季度：全国居民人均收入情况
    ("1", "5c7452825c7c4dcba391db5ca7f335c5"),  # 月度：全国居民消费价格分类指数 (2026-)
    ("6", "755d5f6efbcf41a6a411ad819aa93c17"),  # 分省年度：总人口
    ("5", "1065e991d0c84623bf0e0d012f36c0e3"),  # 分省季度：居民人均可支配收入
    ("4", "b5e122302ad745358ba7415bd4a22c2f"),  # 分省月度：居民消费价格分类指数 (2026-)
]


def find_table(code, table_id):
    """
    Find a table in the saved catalog. Never go online to read the catalog.
    """
    for table in load_tables(code) or []:
        if table["id"] == table_id:
            return table
    raise SystemExit(f"Table {table_id} is not in the saved catalog of database {code}")


def check_samples(tables):
    """
    Check all sample files. Return how many are bad.
    """
    bad = 0
    for table in tables:
        doc, problem = load_checked(table)
        if problem:
            bad += 1
            print(f"BAD  {table['path']}: {problem}")
            continue
        missing = describe_missing(table, doc["results"], int(doc["fetched_at"][:4]))
        print(f"OK   {table['path']}: {doc['fetched_at']}, {len(doc['indicators'])} indicators, "
              f"{summary(clean_table(doc))}, {len(missing)} missing parts")
    print(f"{len(tables) - bad} of {len(tables)} files are good")
    return bad


if __name__ == "__main__":
    sys.exit(1 if check_samples([find_table(code, table_id) for code, table_id in SAMPLES]) else 0)
