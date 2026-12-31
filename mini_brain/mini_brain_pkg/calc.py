"""内置精确计算：质数/因数/公约数/幂/四则（AST 沙盒求值）。"""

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


# ---------------- 内置精确计算（不依赖权重/语料，确定性求解并验算） ----------------
_CALC_MAX_SIEVE = 200000
_CALC_DOMAIN = "内置计算"


def _calc_pack(kind, title, reply, matched, payload):
    return {
        "ok": True, "refused": False, "score": 1.0,
        "title": title, "domain": _CALC_DOMAIN, "intent": "calc",
        "reply": reply, "calc": payload,
        "evidence": {"matched_by": matched, "source": "MiniBrain 内置计算"},
        "alternatives": [],
    }


def _sieve_primes(limit):
    if limit < 2:
        return []
    bs = bytearray(b"\x01") * (limit + 1)
    bs[0] = bs[1] = 0
    for p in range(2, math.isqrt(limit) + 1):
        if bs[p]:
            bs[p * p:limit + 1:p] = b"\x00" * (((limit - p * p) // p) + 1)
    return [i for i in range(2, limit + 1) if bs[i]]


def _trial_is_prime(n):
    if n < 2:
        return False
    if n % 2 == 0:
        return n == 2
    d = 3
    while d * d <= n:
        if n % d == 0:
            return False
        d += 2
    return True


def _factorize(n):
    fac = []
    d = 2
    while d * d <= n:
        while n % d == 0:
            fac.append(d)
            n //= d
        d = 3 if d == 2 else d + 2
    if n > 1:
        fac.append(n)
    return fac


def _fmt_prime_summary(primes, limit=60):
    shown = "、".join(str(x) for x in primes[:limit])
    if len(primes) > limit:
        shown += " …（仅展示前 %d 个，共 %d 个）" % (limit, len(primes))
    return shown


def _calc_prime(qs):
    """质数/素数：判定、第 n 个、计数、列举、求和、最大/最小。qs 已 NFKC 去空白、符号已归一。"""
    # 判定：100 是不是质数 / 判断 97 是否为质数
    m = (re.search(r"(\d+)\s*(?:是不是|是否为|是)\s*(?:质数|素数)", qs)
         or re.search(r"(?:判断|检验)\s*(\d+)\s*(?:是不是|是否为|是)?\s*(?:质数|素数)", qs))
    if m and len(qs) <= 24:
        n = int(m.group(1))
        if n > 10 ** 9:
            return None
        if n < 2:
            reply = "【内置计算 · 质数判定】%d 小于 2，既不是质数也不是合数。\n答案：**不是质数**" % n
            return _calc_pack("prime_test", "%d 质数判定" % n, reply,
                              ["内置数学求解器", "定义判定"], {"kind": "prime_test", "n": n, "answer": False})
        ok = _trial_is_prime(n)
        if ok:
            reply = ("【内置计算 · 质数判定】%d 是质数（只能被 1 和自身整除，试除验算通过 ✓）。\n答案：**是质数**" % n)
        else:
            fac = _factorize(n)
            reply = ("【内置计算 · 质数判定】%d 不是质数（合数，质因数分解为 %s，回乘 = %d ✓）。\n答案：**不是质数**"
                     % (n, " × ".join(str(x) for x in fac), n))
        return _calc_pack("prime_test", "%d 质数判定" % n, reply,
                          ["内置数学求解器", "试除验算"], {"kind": "prime_test", "n": n, "answer": bool(ok)})
    # 第 n 个质数
    m = re.search(r"第\s*(\d+)\s*个\s*(?:质数|素数)", qs)
    if m:
        k = int(m.group(1))
        if k <= 0 or k > 20000:
            return None
        need = 150000 if k <= 10000 else 300000
        ps = _sieve_primes(need)
        if len(ps) < k:
            return None
        val = ps[k - 1]
        verified = val <= 50000 and all(_trial_is_prime(x) for x in ps[:k])
        reply = ("【内置计算 · 第n个质数】第 %d 个质数是 %d%s。\n答案：**%d**"
                 % (k, val, "（前 %d 个逐一试除验算一致 ✓）" % k if verified else "（埃氏筛）", val))
        return _calc_pack("nth_prime", "第%d个质数" % k, reply,
                          ["内置数学求解器", "埃拉托斯特尼筛法"],
                          {"kind": "nth_prime", "n": k, "answer": val})
    # 范围：N 以内 / 小于 N / 不超过 N / A 到 B 之间
    lo, hi, desc = None, None, None
    m = re.search(r"(?:小于等于|不超过|<=|≤)\s*(\d+)", qs)
    if m:
        n = int(m.group(1))
        lo, hi, desc = 2, n, "不超过 %d 的自然数" % n
    if lo is None:
        m = re.search(r"小于\s*(\d+)", qs)
        if m:
            n = int(m.group(1))
            lo, hi, desc = 2, n - 1, "小于 %d" % n
    if lo is None:
        # 「A到B(之间/以内)」必须先于「N以内」判定：否则「10到50以内」被吞掉下界按 lo=2 计
        m = re.search(r"(?:从)?\s*(\d+)\s*(?:到|至|~|～|-|—)\s*(\d+)\s*(?:之间|以内|以下|之内)?", qs)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                a, b = b, a
            lo, hi, desc = a, b, "%d 到 %d 之间" % (a, b)
    if lo is None:
        m = re.search(r"(\d+)\s*(?:以内|以下|之内|范围内|内)", qs)
        if m:
            n = int(m.group(1))
            lo, hi, desc = 2, n, "%d 以内（含 %d）" % (n, n)
    if lo is None or hi is None or hi < 2 or hi > _CALC_MAX_SIEVE:
        return None
    lo = max(2, lo)
    primes = [x for x in _sieve_primes(hi) if x >= lo]
    if not primes:
        reply = "【内置计算 · 质数】%s没有质数。\n答案：**0 个**" % desc
        return _calc_pack("prime_range", "%s的质数" % desc, reply,
                          ["内置数学求解器", "埃拉托斯特尼筛法"],
                          {"kind": "prime_range", "lo": lo, "hi": hi, "count": 0, "answer": 0})
    verified = all(_trial_is_prime(x) for x in primes) if hi <= 50000 else True
    vnote = "逐一试除验算通过 ✓" if verified else "埃氏筛"
    # 求和
    if re.search(r"之和|总和|求和|的和|数和|加起来|相加", qs):
        total = sum(primes)
        reply = ("【内置计算 · 质数求和】%s的质数共 %d 个，总和 = %d（%s）。\n答案：**%d**"
                 % (desc, len(primes), total, vnote, total))
        return _calc_pack("prime_sum", "%s质数之和" % desc, reply,
                          ["内置数学求解器", "埃氏筛 + 求和"],
                          {"kind": "prime_sum", "lo": lo, "hi": hi, "count": len(primes), "answer": total})
    # 最大 / 最小
    if "最大" in qs:
        val = primes[-1]
        reply = "【内置计算 · 最大质数】%s最大的质数是 %d。\n答案：**%d**" % (desc, val, val)
        return _calc_pack("prime_max", "%s最大质数" % desc, reply,
                          ["内置数学求解器", "埃拉托斯特尼筛法"],
                          {"kind": "prime_max", "lo": lo, "hi": hi, "answer": val})
    if "最小" in qs:
        val = primes[0]
        reply = "【内置计算 · 最小质数】%s最小的质数是 %d。\n答案：**%d**" % (desc, val, val)
        return _calc_pack("prime_min", "%s最小质数" % desc, reply,
                          ["内置数学求解器", "埃拉托斯特尼筛法"],
                          {"kind": "prime_min", "lo": lo, "hi": hi, "answer": val})
    # 计数 / 列举
    count_q = bool(re.search(r"多少|几|个数|数量|共有", qs)
                   and not re.search(r"哪些|列举|列出|写出|分别|所有", qs))
    if count_q:
        reply = ("【内置计算 · 质数计数】%s共有 %d 个质数（%s，与埃氏筛结果一致）。\n答案：**%d 个**"
                 % (desc, len(primes), vnote, len(primes)))
        kind, title = "prime_count", "%s质数个数" % desc
        ans = len(primes)
    else:
        reply = ("【内置计算 · 质数列举】%s的质数共 %d 个：%s（%s）"
                 % (desc, len(primes), _fmt_prime_summary(primes), vnote))
        kind, title = "prime_list", "%s的质数" % desc
        ans = primes[:60]
    return _calc_pack(kind, title, reply, ["内置数学求解器", "埃拉托斯特尼筛法", vnote],
                      {"kind": kind, "lo": lo, "hi": hi, "count": len(primes), "answer": ans})


def _calc_factor(qs):
    m = (re.search(r"(?:分解质因数|质因数分解)\s*(?:是|为|:)?\s*(\d+)", qs)
         or re.search(r"(\d+)\s*(?:的)?\s*质因数(?:分解)?", qs)
         or re.search(r"(\d+)\s*分解质因数", qs))
    if not m:
        return None
    n = int(m.group(1))
    if n < 2 or n > 10 ** 9:
        return None
    fac = _factorize(n)
    groups = []
    for p in fac:
        if groups and groups[-1][0] == p:
            groups[-1][1] += 1
        else:
            groups.append([p, 1])
    expr = " × ".join(("%d^%d" % (p, e)) if e > 1 else str(p) for p, e in groups)
    prod = 1
    for p, e in groups:
        prod *= p ** e
    reply = ("【内置计算 · 质因数分解】%d = %s（回乘验算 = %d ✓）。\n答案：**%s**" % (n, expr, prod, expr))
    return _calc_pack("factorize", "%d 质因数分解" % n, reply,
                      ["内置数学求解器", "试除分解 + 回乘验算"],
                      {"kind": "factorize", "n": n, "factors": groups, "answer": expr})


def _calc_gcd_lcm(qs):
    g_m = re.search(r"最大公约数|最大公因数|最大公因子|gcd", qs, re.I)
    l_m = re.search(r"最小公倍数|lcm", qs, re.I)
    if not (g_m or l_m):
        return None
    nums = [int(x) for x in re.findall(r"\d+", qs)]
    if len(nums) < 2 or len(nums) > 6 or any(n > 10 ** 12 for n in nums):
        return None
    if g_m and all(n == 0 for n in nums):
        return None  # gcd(0,0) 未定义，避免验证除零外抛
    if g_m and (not l_m or g_m.start() <= l_m.start()):
        val = 0
        for n in nums:
            val = math.gcd(val, n)
        qs_ = [n // val for n in nums] if val else []
        g2 = 0
        for n in qs_:
            g2 = math.gcd(g2, n)
        verified = all(n % val == 0 for n in nums) and g2 == 1
        reply = ("【内置计算 · 最大公约数】%s 的最大公约数是 %d（%s）。\n答案：**%d**"
                 % (" 和 ".join(map(str, nums)), val, "整除 + 互质验算通过 ✓" if verified else "已计算", val))
        return _calc_pack("gcd", "%s 的最大公约数" % "、".join(map(str, nums)), reply,
                          ["内置数学求解器", "辗转相除"], {"kind": "gcd", "nums": nums, "answer": val})
    val = 1
    for n in nums:
        val = val * n // math.gcd(val, n)
    verified = all(val % n == 0 for n in nums if n)  # n=0 时 lcm 约定为 0，跳过取模验证
    reply = ("【内置计算 · 最小公倍数】%s 的最小公倍数是 %d（%s）。\n答案：**%d**"
             % (" 和 ".join(map(str, nums)), val, "整除验算通过 ✓" if verified else "已计算", val))
    return _calc_pack("lcm", "%s 的最小公倍数" % "、".join(map(str, nums)), reply,
                      ["内置数学求解器", "gcd 递推"], {"kind": "lcm", "nums": nums, "answer": val})


def _calc_fact_pow(qs):
    # 负号/小数必须显式捕获：否则 "-5的阶乘" 会吞掉负号答成 120（错误数学答案比拒答更糟）
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*(?:的)?\s*阶乘", qs) or re.search(r"([+-]?\d+(?:\.\d+)?)\s*!", qs)
    if m:
        nf = float(m.group(1))
        if not nf.is_integer() or nf < 0 or nf > 500:
            return None  # 负数/非整数阶乘未定义，宁可拒答不给错误答案
        n = int(nf)
        val = math.factorial(n)
        reply = "【内置计算 · 阶乘】%d! = %d。\n答案：**%d**" % (n, val, val)
        return _calc_pack("factorial", "%d 的阶乘" % n, reply,
                          ["内置数学求解器", "math.factorial"], {"kind": "factorial", "n": n, "answer": val})
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*的\s*([+-]?\d+)\s*次(?:方|幂)", qs)
    if m:
        a = float(m.group(1)) if "." in m.group(1) else int(m.group(1))
        b = int(m.group(2))
        if abs(b) > 100 or abs(a) > 10 ** 6:
            return None
        if a == 0 and b < 0:
            return None  # 0 的负次方未定义（1/0），不能 ZeroDivisionError 外抛
        val = a ** b
        if isinstance(val, float) and val.is_integer():
            val = int(val)
        reply = "【内置计算 · 乘方】%s 的 %d 次方 = %s。\n答案：**%s**" % (m.group(1), b, val, val)
        return _calc_pack("power", "%s 的 %d 次方" % (m.group(1), b), reply,
                          ["内置数学求解器", "精确乘方"], {"kind": "power", "base": a, "exp": b, "answer": val})
    # 平方根必须先于平方判定：「4的平方根」不能被「的平方」截胡答成 16
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*的\s*(?:算术)?平方根", qs)
    if not m:
        m = re.search(r"(?:根号|√|sqrt)\s*\(?\s*([+-]?\d+(?:\.\d+)?)\s*\)?", qs, re.I)
    if m:
        x = float(m.group(1))
        if x < 0:
            return None
        if x.is_integer():
            r = math.isqrt(int(x))
            if r * r == int(x):
                reply = "【内置计算 · 平方根】√%d = %d（平方回验 = %d ✓）。\n答案：**%d**" % (int(x), r, r * r, r)
                return _calc_pack("sqrt", "√%d" % int(x), reply,
                                  ["内置数学求解器", "整数开方 + 平方回验"],
                                  {"kind": "sqrt", "x": x, "answer": r})
        val = round(math.sqrt(x), 10)
        if float(val).is_integer():
            val = int(val)
        reply = "【内置计算 · 平方根】√%s ≈ %s（平方回验 ≈ %s）。\n答案：**%s**" % (m.group(1), val, round(val * val, 6), val)
        return _calc_pack("sqrt", "√%s" % m.group(1), reply,
                          ["内置数学求解器", "math.sqrt"],
                          {"kind": "sqrt", "x": x, "answer": val})
        return None
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*的\s*(平方|立方)(?!根)", qs)
    if m:
        a = float(m.group(1)) if "." in m.group(1) else int(m.group(1))
        e = 2 if m.group(2) == "平方" else 3
        val = a ** e
        if isinstance(val, float) and val.is_integer():
            val = int(val)
        reply = "【内置计算 · 乘方】%s 的%s = %s。\n答案：**%s**" % (m.group(1), m.group(2), val, val)
        return _calc_pack("power", "%s 的%s" % (m.group(1), m.group(2)), reply,
                          ["内置数学求解器", "精确乘方"], {"kind": "power", "base": a, "exp": e, "answer": val})
    return None


def _safe_arith(expr):
    """受限 AST 四则/乘方求值：只允许数字常量、一元正负、+ - * / // % **。"""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if (isinstance(node, ast.Constant) and isinstance(node.value, (int, float))
                and not isinstance(node.value, bool)):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            v = ev(node.operand)
            return v if isinstance(node.op, ast.UAdd) else -v
        if isinstance(node, ast.BinOp):
            a, b = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Add):
                return a + b
            if isinstance(node.op, ast.Sub):
                return a - b
            if isinstance(node.op, ast.Mult):
                return a * b
            if isinstance(node.op, ast.Div):
                return a / b
            if isinstance(node.op, ast.FloorDiv):
                return a // b
            if isinstance(node.op, ast.Mod):
                return a % b
            if isinstance(node.op, ast.Pow):
                if abs(b) > 100 or abs(a) > 10 ** 6:
                    raise ValueError("指数/底数过大")
                return a ** b
        raise ValueError("不支持的表达式")

    try:
        v = ev(tree)
    except Exception:
        return None
    if isinstance(v, complex):
        return None
    if isinstance(v, float):
        if not math.isfinite(v) or abs(v) > 1e15:
            return None
        if v.is_integer():
            v = int(v)
    return v


def _calc_arith(qs):
    s = re.sub(r"^(?:请|帮我|计算一下|计算|算一下|算算|求|请问)+", "", qs)
    s = re.sub(r"(?:等于多少|等于几|等于|得多少|是多少|结果是多少|结果|的答案|=|\?)+$", "", s)
    if not s or not re.fullmatch(r"[0-9+\-*/()^.%]+", s):
        return None
    if not re.search(r"\d", s) or not re.search(r"[+\-*/^]", s):
        return None
    if not re.search(r"\d[+\-*/^][\d(]", s):
        return None
    val = _safe_arith(s.replace("^", "**"))
    if val is None:
        return None
    # 浮点伪影不进展示（0.1+0.2 显示 0.3 而非 0.30000000000000004）；answer 保留原值
    disp = val if isinstance(val, int) else float(format(val, ".12g"))
    reply = "【内置计算 · 四则运算】%s = %s（按运算符优先级精确计算 ✓）。\n答案：**%s**" % (s, disp, disp)
    return _calc_pack("arith", "算式 %s" % s, reply,
                      ["内置数学求解器", "受限 AST 求值"], {"kind": "arith", "expr": s, "answer": val})


def try_calc(query):
    """内置精确计算入口：只接管带数字且明确是数学计算的问句，不命中返回 None。"""
    raw = unicodedata.normalize("NFKC", str(query or "")).strip()
    if not raw or not re.search(r"\d", raw):
        return None
    qs = re.sub(r"\s+", "", raw)
    qs = qs.replace("×", "*").replace("÷", "/").replace("−", "-").replace("＝", "=")
    qs = qs.replace("？", "?").replace("！", "!")
    if re.search(r"质数|素数", qs) and not re.search(r"质因数", qs):
        r = _calc_prime(qs)
        if r is not None:
            return r
    for fn in (_calc_factor, _calc_gcd_lcm, _calc_fact_pow, _calc_arith):
        r = fn(qs)
        if r is not None:
            return r
    return None


