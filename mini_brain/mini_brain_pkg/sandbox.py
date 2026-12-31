"""AST 白名单沙盒与只读连接（audit_ast/run_sandbox/open_db_ro）。"""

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
ALLOWED_CALLS = {"print", "range", "len", "sum", "min", "max", "abs",
                 "int", "float", "str", "round", "sorted", "list", "dict", "tuple", "set", "bool"}
ALLOWED_NODES = (
    ast.Module, ast.Expression, ast.Expr, ast.Assign, ast.AugAssign, ast.Name, ast.Load, ast.Store,
    ast.Constant, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.If, ast.For,
    ast.Pass, ast.Break, ast.Continue, ast.Call, ast.Tuple, ast.List, ast.Dict, ast.Set,
    ast.Subscript, ast.Slice, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
    ast.Pow, ast.USub, ast.UAdd, ast.Not, ast.And, ast.Or, ast.Eq, ast.NotEq,
    ast.Lt, ast.LtE, ast.Gt, ast.GtE,
)
from .config import MAX_STEPS


def audit_ast(tree):
    for node in ast.walk(tree):
        if not isinstance(node, ALLOWED_NODES):
            return False, "禁止语法节点: " + type(node).__name__
        if isinstance(node, ast.Constant):
            if isinstance(node.value, int) and not isinstance(node.value, bool) and abs(node.value) > 1000000:
                return False, "整数字面量过大"
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in ALLOWED_CALLS:
                return False, "禁止函数调用（仅白名单内建函数）"
            if node.func.id == "range":
                for a in node.args:
                    if isinstance(a, ast.Constant) and isinstance(a.value, int) and abs(a.value) > 10000:
                        return False, "range 上限超过 10000"
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            if not (isinstance(node.right, ast.Constant)
                    and isinstance(node.right.value, (int, float))
                    and abs(node.right.value) <= 100):
                return False, "指数必须为不超过 100 的常量"
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            seq_nodes = (ast.List, ast.Tuple, ast.Set, ast.Dict)
            def is_seq(n):
                return isinstance(n, seq_nodes) or (
                    isinstance(n, ast.Constant) and isinstance(n.value, (str, bytes)))
            for seq, other in ((node.left, node.right), (node.right, node.left)):
                if is_seq(seq):
                    if not (isinstance(other, ast.Constant)
                            and isinstance(other.value, (int, float))
                            and not isinstance(other.value, bool)
                            and abs(other.value) <= 10000):
                        return False, "序列乘法规模过大（乘数须为不超过 10000 的常量）"
    return True, "ast_safe"


def run_sandbox(code, call_expr=""):
    t0 = time.perf_counter()
    try:
        tree = ast.parse(str(code or ""))
    except SyntaxError as e:
        return {"ok": False, "ast_safe": False, "error": "语法错误: " + str(e)}
    safe, msg = audit_ast(tree)
    if not safe:
        return {"ok": False, "ast_safe": False, "error": msg}
    buf = io.StringIO()
    env = {"__builtins__": {k: getattr(builtins, k) for k in ALLOWED_CALLS},
           "print": lambda *a, **kw: print(*a, file=buf, **kw)}
    steps = [0]

    def guard(frame, event, arg):
        if event == "line":
            steps[0] += 1
            if steps[0] > MAX_STEPS:
                raise RuntimeError("STEP_LIMIT")
            # 数据规模熔断：步数上限挡不住 s = s + s 这类每步翻倍的字符串指数增长
            if steps[0] % 8 == 0:
                for v in frame.f_locals.values():
                    if isinstance(v, (str, bytes)) and len(v) > 1_000_000:
                        raise MemoryError("DATA_LIMIT: 单个字符串/字节串超过 1MB")
        return guard

    try:
        sys.settrace(guard)
        exec(compile(tree, "<sandbox>", "exec"), env)
        result = None
        if call_expr:
            etree = ast.parse(str(call_expr), mode="eval")
            esafe, emsg = audit_ast(etree)
            if not esafe:
                return {"ok": False, "ast_safe": False, "error": "call_expr " + emsg}
            result = eval(compile(etree, "<sandbox_expr>", "eval"), env)
        return {"ok": True, "ast_safe": True, "prints": buf.getvalue().splitlines(),
                "result": None if result is None else str(result),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
    except Exception as e:
        return {"ok": False, "ast_safe": True, "error": type(e).__name__ + ": " + str(e)}
    finally:
        sys.settrace(None)


def open_db_ro(path):
    """只读打开内置知识库（SQLite URI mode=ro），避免服务进程误写只读参考层。"""
    p = pathlib.Path(path)
    uri = "file:" + urllib.parse.quote(p.resolve().as_posix(), safe="/:") + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


