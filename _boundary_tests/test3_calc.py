# -*- coding: utf-8 -*-
"""Test 3: try_calc 边界探测"""
import sys, time, json
sys.path.insert(0, r'C:/Users/admin/WorkBuddy/2026-12-30-20-25-56/mini_brain')
import mini_brain as mb

CASES = [
    # 超大数
    "104729是不是质数",
    "999999999999999989是不是质数",   # 10^18 附近的大数
    "1000000000000000003是不是质数",  # 10^18+3 质数
    "2147483647是不是质数",           # 2^31-1 Mersenne prime
    "第100个质数",
    "第20000个质数",
    "第20001个质数",
    "第0个质数",
    "第-3个质数",
    "0的阶乘",
    "-5的阶乘",
    "500的阶乘",
    "501的阶乘",
    "0.5的阶乘",
    "-4的平方根",
    "根号-4",
    "根号2",
    "根号0",
    "2的-1次方",
    "0的0次方",
    "2的100次方",
    "2的101次方",
    "(2**64)//3",
    "0.1+0.2",
    "1/3",
    "10/0",
    "10//0",
    "10%0",
    "2^0.5",
    "999999999999999999999999999999+1",
    "1e308*10",
    "18446744073709551616的质因数分解",
    "1到1000000之间的质数",
    "9000000到9100000之间的质数",
    "-5到-1之间的质数",
    "10000000000到10000000050之间的质数",  # hi > _CALC_MAX_SIEVE
]
for q in CASES:
    t0 = time.perf_counter()
    try:
        r = mb.try_calc(q)
        dt = (time.perf_counter() - t0) * 1000
        if r is None:
            print(f"q={q!r} -> None ({dt:.1f}ms)")
        else:
            reply = r.get("reply", "").splitlines()
            head = reply[0] if reply else ""
            ans = str(r.get("payload", {}).get("answer", ""))[:60]
            print(f"q={q!r} -> kind={r.get('kind')} answer={ans} ({dt:.0f}ms) | {head[:60]}")
    except Exception as e:
        import traceback
        print(f"q={q!r} CRASH {type(e).__name__}: {e}")
        traceback.print_exc(limit=2)
