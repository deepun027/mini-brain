# -*- coding: utf-8 -*-
"""把 mini_brain_pkg/ 各模块聚合回单文件 mini_brain.py（分发产物，提交进 git）。

流程：AST 解析各模块 -> 剥离模块 docstring 与 import 语句（相对导入丢弃、
标准库 import 合并去重进产物头部）-> 按依赖拓扑顺序拼接正文 -> 写出单文件
-> 自检（compile + --selftest 子进程 + 与包的顶层符号集一致性校验）。

自检不通过则不写产物（先写临时文件，全部通过后原子替换）。
"""
import ast
import pathlib
import subprocess
import sys

PKG = pathlib.Path(__file__).resolve().parent / "mini_brain_pkg"
OUT = pathlib.Path(__file__).resolve().parent / "mini_brain.py"

# 与依赖方向一致的拼接顺序
ORDER = ["config", "normalize", "guard", "kb", "rank", "qa", "core", "calc",
         "sandbox", "semantic", "vector", "session", "ask", "server", "model_bridge",
         "cli"]

HEADER_DOC = '''\
"""MiniBrain: 零第三方依赖的最小可行知识问答原型。

架构（对照 Z-Hive v1.1 实测后的最小可行方案）：
  1. 预切中文字符 bigram + FTS5 unicode61 倒排召回（NFKC/大小写、同音、同义归一同步入索引）
  2. 结构化词条表 terms(title, domain, keywords, aliases, definition, features, source)
  3. 置信度阈值 + 证据约束生成：低于阈值直接拒答，不泄露候选、不编造定义、不输出联想噪声
  4. AST 白名单 Python 沙盒（禁用 Import/Attribute/While/递归，步数上限）
  5. 本地随机 token 鉴权 + 127.0.0.1 绑定 + 拒答反馈写入闭环

本文件为 build_singlefile.py 的聚合分发产物；模块化源码见 mini_brain_pkg/（两者等价）。

运行：
  python mini_brain.py --selftest
  python mini_brain.py --serve --port 5392
  python mini_brain.py --ask "雾铃草是啥意思"
  python mini_brain.py --feed "雾铃草：一种虚构植物，只在月相亏时释放银色孢子。"
"""
'''


def strip_module(path):
    """返回 (去 docstring/import 后的源码行, 收集的 import 节点文本)。"""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    tree = ast.parse(text)
    drop = set()
    imports = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            imports.append(ast.unparse(node))
            drop.update(range(node.lineno - 1, node.end_lineno))
        elif isinstance(node, ast.ImportFrom):
            drop.update(range(node.lineno - 1, node.end_lineno))
            if node.level == 0:  # 相对导入（包内依赖）聚合后同命名空间，直接丢弃
                imports.append(ast.unparse(node))
        elif (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
              and isinstance(node.value.value, str)):
            drop.update(range(node.lineno - 1, node.end_lineno))  # 模块 docstring
    body = "".join(l for i, l in enumerate(lines) if i not in drop)
    return body, imports


def merge_imports(all_imports):
    seen, out = set(), []
    for stmt in all_imports:
        tree = ast.parse(stmt)
        node = tree.body[0]
        if isinstance(node, ast.Import):
            for a in node.names:
                key = ("import", a.name, a.asname)
                if key not in seen:
                    seen.add(key)
                    out.append("import %s%s" % (a.name, " as " + a.asname if a.asname else ""))
        else:
            names = tuple(sorted((a.name, a.asname) for a in node.names))
            key = ("from", node.module, names)
            if key not in seen:
                seen.add(key)
                body = ", ".join(n + (" as " + asname if asname else "") for n, asname in names)
                out.append("from %s import %s" % (node.module, body))
    return sorted(out, key=lambda s: (0 if s.startswith("import ") else 1, s))


def top_symbols(text):
    syms = set()
    for node in ast.parse(text).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            syms.add(node.name)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                for n in ast.walk(t):
                    if isinstance(n, ast.Name):
                        syms.add(n.id)
    return syms


def main():
    parts, all_imports, symbols = [], [], set()
    for name in ORDER:
        body, imps = strip_module(PKG / (name + ".py"))
        parts.append(body.rstrip("\n") + "\n")
        all_imports.extend(imps)
        symbols |= top_symbols(body)

    product = HEADER_DOC + "\n" + "\n".join(merge_imports(all_imports)) + "\n\n\n" + \
        "\n\n".join(parts)

    # 校验 1：语法
    compile(product, str(OUT), "exec")
    # 校验 2：与包的顶层符号集一致
    pkg_syms = set()
    for name in ORDER:
        pkg_syms |= top_symbols((PKG / (name + ".py")).read_text(encoding="utf-8"))
    missing = pkg_syms - symbols
    if missing:
        raise SystemExit("[FAIL] 聚合产物缺少符号: %s" % sorted(missing))

    tmp = OUT.with_suffix(".py.tmp")
    tmp.write_text(product, encoding="utf-8")
    # 校验 3：selftest 子进程
    r = subprocess.run([sys.executable, str(tmp), "--selftest"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=300)
    if r.returncode != 0:
        print((r.stdout or "")[-2000:], (r.stderr or "")[-2000:])
        raise SystemExit("[FAIL] 聚合产物 selftest 未通过，未替换 mini_brain.py")
    lines = product.count("\n")
    tmp.replace(OUT)
    print("[OK] 聚合完成: mini_brain.py %d 行, %d 个顶层符号, selftest 通过" % (lines, len(symbols)))


if __name__ == "__main__":
    main()
