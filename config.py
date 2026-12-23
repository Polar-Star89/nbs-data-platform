"""
config:

"""
from datetime import datetime
from pathlib import Path

# base URL
BASE = "https://data.stats.gov.cn/dg/website/publicrelease/web/external/"

# 要抓的类别
CATEGORIES = {
    "人口",
    "就业人员和工资", "城镇调查失业率",
    "人民生活",
    "价格指数",
    "国内贸易", "社会消费品零售总额", "批发和零售业",
    "住宿和餐饮业",
    "旅游业",
}

# 要抓的库
YEAR = datetime.now().year
DATABASES = {
    "3": ("年度数据", f"1949YY-{YEAR}YY", False),
    "2": ("季度数据", f"194901SS-{YEAR}04SS", False),
    "1": ("月度数据", f"194901MM-{YEAR}12MM", False),
    "6": ("分省年度数据", f"1949YY-{YEAR}YY", True),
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

# 速度
WAIT = (2, 5)                   # 每次请求前随机等几秒
RETRY_WAITS = [10, 30, 60]      # 临时出错时，依次等几秒再试
MAX_REQUESTS = 3000             # 每次运行最多发多少个请求
MAX_FAILS = 5                   # 连续失败几张表就停

# Save data path
DATA = Path(__file__).resolve().parent / "data"
