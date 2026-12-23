"""
Check the table of contents and
pick out the tables you want to capture
"""
from client import ask
from config import CATEGORIES, DATABASES
from storage import load_catalog, save_catalog


def open_folder(folder_id, code):
    """
    Open a folder and return what is inside
    """
    return ask("GET", "new/queryIndexTreeAsync", params={"pid": folder_id, "code": code})


def find_tables(item, path):
    """
    If item is a table, return it.
    If item is a folder, open it and keep looking inside.
    """
    path = path + " / " + item["name"].strip()
    if item["isLeaf"]:
        return [{"id": item["_id"], "path": path, "explain": item.get("explain")}]
    tables = []
    for child in open_folder(item["_id"], item["code"]):
        child["code"] = item["code"]
        tables += find_tables(child, path)
    return tables


def crawl_catalog(code):
    """
    Read the catalog of one database.
    Only open the folders in CATEGORIES.
    """
    root = open_folder("", code)[0]
    tables = []
    for item in open_folder(root["_id"], code):
        if item["name"].strip() in CATEGORIES:
            print("  Checking:", item["name"].strip())
            item["code"] = code
            tables += find_tables(item, root["name"].strip())
    for table in tables:
        table["code"] = code
        table["root_id"] = root["_id"]
    return tables


def get_tables():
    """
    Return all tables to crawl.
    The catalog is saved, so next time it is read from the file.
    """
    all_tables = []
    for code, (name, _, _) in DATABASES.items():
        tables = load_catalog(code)
        if tables is None:
            print("Reading catalog:", name)
            tables = crawl_catalog(code)
            save_catalog(code, tables)
        print(f"{name}: {len(tables)} tables")
        all_tables += tables
    return all_tables


if __name__ == "__main__":
    print("Total:", len(get_tables()), "tables")
