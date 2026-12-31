"""路径/常量/词表/正则等全局配置。"""

import argparse
import ast
import builtins
import array
import difflib
import hmac
import html as html_lib
import io
import json
import math
import pathlib
import re
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


# 单文件形态 __file__ = .../mini_brain.py（BASE = mini_brain/）；
# 模块包形态 __file__ = .../mini_brain_pkg/config.py（须回退到上级目录，保证 data/ 定位一致）
_HERE = pathlib.Path(__file__).resolve().parent
BASE = _HERE.parent if _HERE.name == "mini_brain_pkg" else _HERE
DATA = BASE / "data"
DB_PATH = DATA / "mini_brain.sqlite3"
BUILTIN_PATH = DATA / "builtin_kb.sqlite3"
SEMANTIC_PATH = DATA / "semantic_kb.sqlite3"
VECTOR_PATH = DATA / "vector_kb.sqlite3"
NEURAL_PATH = DATA / "neural_kb.sqlite3"
INTENT_PATH = DATA / "intent_kb.sqlite3"
TOKEN_PATH = DATA / "token.txt"
CAUSAL_SEED_PATH = BASE / "causal_seeds.json"
ACCEPT_SCORE = 0.42
MAX_STEPS = 200000
DB_LOCK = threading.RLock()

HOMO_GROUPS = [
    "律率虑", "理里鲤", "订定钉", "原源园", "摩魔磨", "像象相", "须需", "再在",
    "的地得", "度渡", "世事市", "机基积", "化画划", "洲州", "做作", "铃龄零",
    "釉油", "弦玄悬", "折哲", "盐岩沿", "晶精京", "菌均军", "坡波玻", "峰锋蜂",
]
HOMO_MAP = {ch: group[0] for group in HOMO_GROUPS for ch in group}

# 同义/俗称归一：无歧义的常见别称，按长度降序替换，避免与单字同音归一冲突
SYNONYM_GROUPS = [
    ("番茄", "西红柿", "圣女果"),
    ("马铃薯", "土豆", "洋芋"),
    ("自行车", "脚踏车"),
    ("玉米", "苞谷"),
    ("计算机", "电脑"),
    ("乙醇", "酒精"),
    ("月球", "月亮"),
]
ALIAS_MAP = {w: group[0] for group in SYNONYM_GROUPS for w in group}

STOP_PHRASES = [
    "请问一下", "请问", "帮我查一下", "帮我查", "告诉我", "我想知道", "介绍一下",
    "介绍下", "介绍", "说一下", "是什么意思", "是啥意思", "什么意思", "啥意思",
    "什么是", "什么叫", "是什么", "是啥", "咋回事", "怎么回事", "的定义是什么", "的定义是", "的定义",
    "定义是什么", "定义", "是什么概念", "哪一种", "哪种", "哪一个", "哪个", "哪些",
    "什么", "啥", "一下", "这个", "那个", "呢", "吗", "啊", "吧", "呀", "哦",
    "有没有", "是不是", "如何", "怎么", "怎样", "为什么", "为啥", "究竟", "到底",
]
PUNCT = re.compile(r"[\s，。！？、；：\"'“”‘’（）()《》【】\[\]·,.!?;:\-_/\\|+]")
FEATURE_HINT = re.compile(r"(特征|特点是|特点是|只在|能够|可以|代号|提出|释放|呈现|用于|由.{1,12}(提出|发现|发明))")

# 来源可信度分级：机构官网 > 权威媒体 > 百科/科普 > 用户导入
SOURCE_RULES = [
    (r"\.gov\.cn|cnsa\.gov\.cn|beidou\.gov\.cn|\.ac\.cn|cas\.cn|nao\.cas\.cn"
     r"|nssdc\.ac\.cn|spacechina\.com|comac\.cc|cnnc\.com\.cn", 0),
    (r"xinhuanet\.com|people\.com\.cn|news\.cn|cctv\.com", 1),
    (r"baike\.|kepuchina\.cn|wikipedia", 2),
]
NUMERIC_RE = re.compile(r"(?<!\d)\d+(?!\d)")
YEAR_RE = re.compile(r"(?:19|20)\d{2}")
ORD_RE = re.compile(r"([一二三四五六七八九十零两])号")
ORD_SUFFIX_RE = re.compile(r"[一二三四五六七八九十零两]号$")
RESIDUE_RE = re.compile(r"^(?:\d+|[一二三四五六七八九十零两]+)(?:号|年|版|代|型)?$")
# 「标题+年份」后允许的实质问法（如 甲城2024年人口多少 / 甲城2024年的数据）
_YEAR_FOLLOW_RE = re.compile(
    r"^(?:的?(?:人口|数据|信息|情况|资料|数量|数值|规模|产量|销量|价格|结果|进展|研究进展|变化|现状"
    r"|性能|功能|发布|配置|参数|评价|口碑|历史|事件|新闻|消息|状态|表现|体验|特性|特征|版本|售价|规格"
    r"|(?:人口|数据|信息|情况|资料|数量|数值|规模|产量|销量|价格|性能|功能|发布|配置|参数|销量))"
    r"|有?(?:多少|几|多大|多高|多长|多重|多快))")
FACT_CUE = re.compile(
    r"(多少|几|什么材料|什么合金|什么型号|分子式|化学式|什么时候|哪一年|哪天|采用什么"
    r"|用的是什么|深度|高度|速度|精度|航程|重量|功率|寿命|为什么|如何|怎么"
    r"|哪个|哪些|分别|原料|成分|吨|米|克|公里|纳秒|比特)"
)
ATOMIC_SUFFIX = "·事实"
OPTIMIZE_EVERY = 32
# 单字问句兜底：高频虚词/单字母/单数字不构成概念查询，直接拒答
_SINGLE_STOP = set("的了是在有和与就不也都而及或很把被让给对从到向于之其这那哪个吗呢吧啊呀哦嗯我你他她它更最将会以为所")
_CJK_RE = re.compile(r"^[\u4e00-\u9fff]$")


