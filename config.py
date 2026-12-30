"""
config:

"""
from datetime import datetime
from pathlib import Path

from settings import SettingsStore

# base URL
BASE = "https://data.stats.gov.cn/dg/website/publicrelease/web/external/"

# 历史十类快照白名单（仅保留作历史兼容参考，默认全站目录自动发现已不再用它过滤）
# Legacy 10-category whitelist (kept for historical reference only; default catalog discovery no longer filters by it)
CATEGORIES = {
    "人口",
    "就业人员和工资", "城镇调查失业率",
    "人民生活",
    "价格指数",
    "国内贸易", "社会消费品零售总额", "批发和零售业",
    "住宿和餐饮业",
    "旅游业",
}

# 默认全站目录模式：None 表示自动发现各库全部类别并全递归展开 / Default catalog mode: None discovers all categories recursively
CATALOG_CATEGORIES = None
# 目录抓取单批请求硬上限（含重试）/ Hard per-run request cap for catalog crawling (including retries)
CATALOG_MAX_REQUESTS = 150

# 要抓的库
YEAR = datetime.now().year
DATABASES = {
    "3": ("年度数据", f"1948YY-{YEAR}YY", False),
    "2": ("季度数据", f"194901SS-{YEAR}04SS", False),
    "1": ("月度数据", f"194901MM-{YEAR}12MM", False),
    "6": ("分省年度数据", f"1948YY-{YEAR}YY", True),
    "5": ("分省季度数据", f"194901SS-{YEAR}04SS", True),
    "4": ("分省月度数据", f"194901MM-{YEAR}12MM", True),
}

# 地区编号
NATION = [{"text": "全国", "value": "000000000000"}]
PROVINCE_GROUP = "a10dceae75d245008bf4b9a0e6fe1d55"
PROVINCES = [{"text": name, "value": code + "0000000000"} for code, name in {
    "11": "北京市", "12": "天津市", "13": "河北省", "14": "山西省", "15": "内蒙古自治区",
    "21": "辽宁省", "22": "吉林省", "23": "黑龙江省", "31": "上海市", "32": "江苏省",
    "33": "浙江省", "34": "安徽省", "35": "福建省", "36": "江西省", "37": "山东省",
    "41": "河南省", "42": "湖北省", "43": "湖南省", "44": "广东省", "45": "广西壮族自治区",
    "46": "海南省", "50": "重庆市", "51": "四川省", "52": "贵州省", "53": "云南省",
    "54": "西藏自治区", "61": "陕西省", "62": "甘肃省", "63": "青海省",
    "64": "宁夏回族自治区", "65": "新疆维吾尔自治区",
}.items()]

# 设置、保存的方案和定时计划固定放在这里，换存储位置也不动它们
# The settings, plans and schedules always stay here, also when the data goes to another folder
PROJECT = Path(__file__).resolve().parent
HOME = PROJECT / "data"


def request_waits(saved):
    """
    (shortest, longest) seconds before a request, and the seconds before each new try
    每次请求前等待的秒数范围，以及每次重试前等几秒。
    """
    steps = saved.retry_backoff_seconds
    # 次数比列表长时，后面都用最后一个 / more tries than numbers: use the last number again
    return ((saved.request_interval_min, saved.request_interval_max),
            [steps[min(n, len(steps) - 1)] for n in range(saved.max_retries)])


def data_folder(saved):
    """
    Where new data is saved. A relative path starts at the folder of the project.
    数据保存位置，相对路径从项目文件夹算起。
    """
    return (PROJECT / Path(saved.storage_dir).expanduser()).resolve()


try:
    SAVED = SettingsStore(HOME / "settings.json").load()
except ValueError as e:     # 文件坏了就停下，不悄悄改用默认值 / a damaged file is an error, do not use the defaults quietly
    raise SystemExit(f"Cannot use the settings. Repair data/settings.json, or rename it to go back to the defaults. {e}")

# 速度，可以在网页的系统设置里改 / the speed, it can be changed on the settings page
WAIT, RETRY_WAITS = request_waits(SAVED)
MAX_REQUESTS = 3000             # 每次运行最多发多少个请求
MAX_FAILS = 5                   # 连续失败几张表就停

# Save data path
DATA = data_folder(SAVED)

# 数据库文件。主键加了来源库，和旧的 nbs.db 结构不同，所以用新文件，旧文件不动
DB_FILE = DATA / "nbs_v2.db"
