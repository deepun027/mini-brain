#!/usr/bin/env python3
"""revalidate.py — 知识保鲜巡检（差距6）：过期/低置信词条复核 + 联网来源重抓 diff。

用法：
    python revalidate.py                     # 默认 --report：打印待复核清单（JSON）
    python revalidate.py --db data/mini_brain.sqlite3 --refresh
                                             # 对 source 为 URL 的词条重抓原页，正文变化则降 confidence
    python revalidate.py --out report.json   # 报告落盘（供 pipeline / 评测读取）

规则：
  - 过期：valid_until 已过（按本地时间，纯日期视为截止当天 23:59:59）→ 进 expired 清单；
    打分层 score_term 对过期词条整体 ×0.6 并标注「该条目标注已过期」，不删除、人工复核后决定续期或下线。
  - 低置信：confidence < 0.5 → 进 low_conf 清单。
  - 重抓：source 以 http(s):// 开头的词条，重新拉取页面并抽取纯文本；
    旧定义/特征归一后在新正文中的覆盖率 < 0.5 判为「正文已变化」→ confidence 降为 max(0.3, 旧值×0.8) 并记录。
  - pipeline 每次投喂前会先跑本脚本 --report，把过期/低置信计数带进流水线汇总。
"""
import argparse
import json
import pathlib
import re
import sqlite3
import sys
import time
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import mini_brain as mb  # noqa: E402 (复用 _parse_valid_date / normalize / plain_norm)

DEFAULT_DB = mb.DB_PATH
_TAG_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)
_HTML_RE = re.compile(r"<[^>]+>")
_URL_RE = re.compile(r"^https?://\S+$")


def scan(db_path=DEFAULT_DB):
    """扫描主库：返回 {expired: [...], low_conf: [...], counts, refreshable}。"""
    p = pathlib.Path(db_path)
    if not p.exists():
        raise SystemExit("主库不存在：%s（先投喂或用 --db 指定正确路径）" % db_path)
    con = sqlite3.connect("file:%s?mode=ro" % p.as_posix(), uri=True)
    con.row_factory = sqlite3.Row
    now = time.time()
    expired, low_conf, refreshable = [], [], []
    try:
        rows = con.execute(
            "SELECT title, source, confidence, valid_until, valid_from, created_at FROM terms"
        ).fetchall()
    except sqlite3.Error as e:
        con.close()
        if "no such column" in str(e):
            raise SystemExit("读取 %s 失败：%s\n（词条库缺 valid_until 列，请先投喂一次触发自动迁移）" % (db_path, e))
        raise SystemExit("读取 %s 失败：%s" % (db_path, e))
    for r in rows:
        item = {"title": r["title"], "source": r["source"] or "",
                "confidence": round(float(r["confidence"] or 1.0), 3),
                "valid_until": r["valid_until"] or ""}
        ts = mb._parse_valid_date(r["valid_until"])
        if ts is not None and now > ts:
            expired.append(dict(item, valid_until=r["valid_until"]))
        if float(r["confidence"] or 1.0) < 0.5:
            low_conf.append(dict(item))
        if _URL_RE.match((r["source"] or "").strip()):
            refreshable.append(dict(item))
    con.close()
    expired.sort(key=lambda x: x["title"])
    low_conf.sort(key=lambda x: x["title"])
    return {"db": str(db_path), "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "expired": expired, "low_conf": low_conf,
            "counts": {"total": len(rows), "expired": len(expired),
                       "low_conf": len(low_conf), "refreshable": len(refreshable)},
            "refreshable": refreshable}


def _fetch_text(url, timeout=10.0):
    req = urllib.request.Request(url, headers={"User-Agent": "MiniBrain-revalidate/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            html = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        html = raw.decode("utf-8", "ignore")
    html = _TAG_RE.sub(" ", html)
    text = _HTML_RE.sub(" ", html)
    return mb.plain_norm(re.sub(r"\s+", " ", text))


def refresh(db_path=DEFAULT_DB, timeout=10.0):
    """对 source 为 URL 的词条重抓原页；正文变化则降 confidence 并标记。返回变更记录。"""
    rep = scan(db_path)
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    cols = {r[1] for r in con.execute("PRAGMA table_info(terms)")}
    if "valid_until" not in cols:
        con.execute("ALTER TABLE terms ADD COLUMN valid_until TEXT NOT NULL DEFAULT ''")
        con.commit()
    changed, failed, ok = [], [], 0
    for it in rep["refreshable"]:
        url = it["source"].strip()
        row = con.execute(
            "SELECT id, definition, features, confidence FROM terms WHERE title=?",
            (it["title"],)).fetchone()
        if row is None:
            continue
        try:
            text = _fetch_text(url, timeout=timeout)
        except Exception as e:
            failed.append({"title": it["title"], "url": url, "error": str(e)[:120]})
            continue
        old = mb.plain_norm((row["definition"] or "") + " " + (row["features"] or ""))
        old = re.sub(r"\s+", " ", old).strip()
        grams = [old[i:i + 6] for i in range(0, max(0, len(old) - 5), 6)]
        grams = grams or ([old] if old else [])
        cov = (sum(1 for g in grams if g in text) / len(grams)) if grams else 1.0
        if cov >= 0.5:
            ok += 1
            continue
        new_conf = max(0.3, round(float(row["confidence"] or 1.0) * 0.8, 3))
        con.execute("UPDATE terms SET confidence=? WHERE id=?", (new_conf, row["id"]))
        con.commit()
        changed.append({"title": it["title"], "url": url, "coverage": round(cov, 3),
                        "old_confidence": it["confidence"], "new_confidence": new_conf,
                        "note": "重抓正文与词条覆盖率过低，已降置信（待人工复核）"})
    con.close()
    return {"db": str(db_path), "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "refreshed": {"ok": ok, "changed": changed, "failed": failed,
                          "counts": {"refreshable": len(rep["refreshable"]), "ok": ok,
                                     "changed": len(changed), "failed": len(failed)}}}


def main():
    ap = argparse.ArgumentParser(description="知识保鲜巡检：过期/低置信清单 + URL 重抓降置信")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--refresh", action="store_true", help="重抓 URL 来源词条并 diff 降置信")
    ap.add_argument("--timeout", type=float, default=10.0)
    ap.add_argument("--out", default=None, help="报告输出 JSON 路径")
    args = ap.parse_args()
    rep = refresh(args.db, timeout=args.timeout) if args.refresh else scan(args.db)
    out = json.dumps(rep, ensure_ascii=False, indent=1)
    print(out)
    if args.out:
        p = pathlib.Path(args.out)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(out, encoding="utf-8")
        except OSError as e:
            raise SystemExit("报告写入失败 %s：%s" % (p, e))
        print("报告已写入 %s" % p, file=sys.stderr)


if __name__ == "__main__":
    main()
