"""HTTP 服务：token 鉴权、API 与工作台页面。"""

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
from .ask import ask
from .config import ACCEPT_SCORE, DATA, DB_LOCK
from .kb import facts_upsert, feed, fts_upsert, links_rebuild, parse_feed, relations_upsert
from .normalize import normalize
from .rank import _parse_valid_date
from .sandbox import open_db_ro, run_sandbox
from .session import SessionStore


def load_token(db_path=None):
    p = pathlib.Path(db_path).parent if db_path else DATA
    p.mkdir(parents=True, exist_ok=True)
    tp = p / "token.txt"
    if tp.exists():
        return tp.read_text(encoding="utf-8").strip()
    tok = secrets.token_hex(16)
    tp.write_text(tok, encoding="utf-8")
    return tok


PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MiniBrain · 最小可行知识问答原型</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#0f1219;color:#e6edf7;font:14px/1.6 system-ui,"Microsoft YaHei",sans-serif}
main{max-width:980px;margin:24px auto;padding:0 20px}h1{font-size:20px;font-weight:500;margin:0 0 4px}
.sub{color:#8b98ad;font-size:12px;margin-bottom:14px}
.tabs{display:flex;gap:6px;margin-bottom:14px;flex-wrap:wrap}
.tabs button{background:#1a2130;color:#a9b6c9;border:1px solid #283143;border-radius:8px;padding:7px 16px;cursor:pointer;font-size:13px}
.tabs button.on{background:#2563eb;color:#fff;border-color:#2563eb}
section{display:none}section.on{display:block}
.card{background:#161b26;border:1px solid #283143;border-radius:10px;padding:16px;margin-bottom:16px}
h2{font-size:15px;font-weight:500;margin:0 0 10px}textarea,input{width:100%;background:#0f1219;color:#e6edf7;border:1px solid #334056;border-radius:6px;padding:9px;font:13px/1.5 inherit}
textarea{min-height:92px;resize:vertical}button{background:#2563eb;color:#fff;border:0;border-radius:6px;padding:8px 16px;cursor:pointer;font-size:13px}
button.alt{background:#334056}button:hover{opacity:.9}.row{display:flex;gap:8px;margin-top:10px;align-items:center}
.tag{display:inline-block;padding:1px 7px;border-radius:4px;background:#1e3a5f;color:#93c5fd;font-size:11px;margin-right:6px}
.out{background:#0f1219;border:1px solid #283143;border-radius:6px;padding:12px;margin-top:12px;white-space:pre-wrap;font-size:13px}
.muted{color:#8b98ad;font-size:12px}.err{color:#fca5a5}.ok{color:#86efac}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-bottom:14px}
.kpi{background:#161b26;border:1px solid #283143;border-radius:10px;padding:12px}
.kpi b{display:block;font-size:22px;font-weight:600}.kpi span{color:#8b98ad;font-size:12px}
.kpi.warn b{color:#fca5a5}
table{width:100%;border-collapse:collapse;font-size:12.5px;margin-top:8px}
th,td{text-align:left;padding:5px 8px;border-bottom:1px solid #20293a}th{color:#8b98ad;font-weight:500}
.bar{height:10px;border-radius:5px;background:#2563eb;display:inline-block;vertical-align:middle}
.fb-item{padding:6px 0;border-bottom:1px solid #20293a;font-size:12.5px}
#gsWrap{overflow:auto;background:#0f1219;border:1px solid #283143;border-radius:6px;margin-top:12px}
#gsWrap svg{display:block;min-width:680px}
.gnode{cursor:pointer}.gnode:hover circle{stroke-width:2.5}
.gedge{stroke:#334056;stroke-width:1.2;fill:none}.gedge.cause{stroke:#b45309}
.gedgeLbl{fill:#8b98ad;font-size:10px}
.gtitle{fill:#e6edf7;font-size:12px;pointer-events:none}
.gsub{fill:#8b98ad;font-size:10px;pointer-events:none}
.feedrow{display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid #20293a;font-size:12.5px;gap:10px}
.st-added{color:#86efac}.st-updated{color:#fbbf24}.st-skipped{color:#8b98ad}
</style></head><body><main>
<h1>MiniBrain · 最小可行知识问答原型</h1>
<div class="sub">预切中文 bigram + FTS5 倒排召回 / 同音·同义·别名·单字兜底 · 置信度拒答 · 语义泛化（拼音纠错·语料同义·共现近邻） · 向量语义重排/纠错 · 多轮会话上下文 · 内置 26 学科图谱 + 内置精确计算 · AST 白名单沙盒 · 本地 token 鉴权 · 零第三方依赖</div>
<div class="tabs" id="tabs">
<button data-t="ask" class="on">问答</button><button data-t="feed">知识导入 / 批量投喂</button>
<button data-t="graph">知识图谱</button><button data-t="eval">评测看板</button>
</div>
<section id="t-ask" class="on">
<div class="card"><h2>问答与证据</h2>
<input id="q" placeholder="试试：100以内有多少个质数 / 理想气体状态方程是什么 / 五谷丰登是什么意思 / 量子石榴石谐振腔是什么">
<div class="row"><input id="sid" value="default" placeholder="会话 ID（清空 = 单轮问答）" style="width:200px"><button id="newBtn" class="alt">开启新会话</button><span class="muted">多轮：可接着问「它有什么特征」「为什么」「和地球比哪个大」</span></div>
<div class="row"><button id="askBtn">提问</button><span class="muted" id="qstat"></span></div>
<div id="qout"></div></div>
<div class="card"><h2>Python AST 白名单沙盒</h2>
<textarea id="code" style="min-height:66px">total = 0
for i in range(1, 11):
    total += i
print("sum =", total)
</textarea>
<div class="row"><input id="expr" placeholder="call_expr（可选，例如 total）" style="width:240px"><button id="runBtn" class="alt">运行</button></div>
<div id="sout"></div></div>
<div class="card"><h2>拒答反馈闭环</h2>
<input id="fbq" placeholder="未命中的问题"><div class="row"></div>
<textarea id="fbd" placeholder="补充的准确定义" style="min-height:56px"></textarea>
<div class="row"><button id="fbBtn" class="alt">记录并入库</button><span class="muted" id="fbstat"></span></div>
<div id="fbout"></div></div>
</section>
<section id="t-feed">
<div class="card"><h2>单条导入（训练 = 写入词条，不训练权重）</h2>
<textarea id="feed" placeholder="每行一条：概念：定义&#10;例如：星弦引擎：一种虚拟的柔性计算架构，特征是把任务切成星屑片后并行折叠，代号 XC-7，别名：星弦核，由苍梧实验室提出。"></textarea>
<div class="row"><button id="feedBtn">导入</button><span class="muted" id="fstat"></span></div>
<div id="fout"></div></div>
<div class="card"><h2>批量投喂管理</h2>
<div class="row" style="margin-top:0"><span class="muted">粘贴多段文本或 JSON 数组（title/definition/aliases/domain/features），逐条解析入库并回显状态；来源标记：</span>
<input id="bfsrc" value="批量导入" style="width:140px"></div>
<textarea id="bftext" style="min-height:140px" placeholder="雾铃草：一种虚构植物，只在月相亏时释放银色孢子。&#10;逆熵钟摆：一种虚构物理装置，特征是封闭系统内熵值周期性回落。&#10;或 [&quot;title&quot;:&quot;…&quot;, &quot;definition&quot;:&quot;…&quot;] JSON 数组"></textarea>
<div class="row"><button id="bfBtn">批量投喂</button><button id="bfChk" class="alt">仅解析预览（不写入）</button><span class="muted" id="bfstat"></span></div>
<div id="bfout"></div></div>
</section>
<section id="t-graph">
<div class="card"><h2>知识图谱（term_links 因果/提及关联）</h2>
<div class="row" style="margin-top:0"><input id="gterm" placeholder="词条标题或子串，例如：青霉素 / 星弦引擎" style="flex:1"><span class="muted">深度</span><input id="gdepth" type="number" min="1" max="3" value="2" style="width:56px"><button id="gBtn">查看关联</button></div>
<div class="muted" id="gstat" style="margin-top:8px"></div>
<div id="gsWrap"></div>
<div class="muted" style="margin-top:8px">点击节点可跳转查询该词条；橙色边为因果（cause）方向，悬停节点显示关联证据。</div>
</div></section>
<section id="t-eval">
<div id="ekpis" class="kpis"></div>
<div class="card"><h2>词条来源分布（Top 8）</h2><div id="esrc"></div></div>
<div class="card"><h2>词条领域分布（Top 8）</h2><div id="edom"></div></div>
<div class="card"><h2>最近拒答反馈（闭环队列，最多 10 条）</h2><div id="efb"></div></div>
<div class="row"><button id="evalBtn" class="alt">刷新看板</button><span class="muted" id="estat"></span></div>
</section>
</main><script>
const TOKEN = __TOKEN__;
async function api(path, body){
  const r = await fetch(path, {method: body?'POST':'GET', headers:{'X-Token':TOKEN,'Content-Type':'application/json'}, body: body?JSON.stringify(body):null});
  return await r.json();
}
function show(el, obj, cls){
  el.className = 'out ' + (cls||'');
  el.textContent = JSON.stringify(obj, null, 2);
}
document.getElementById('tabs').onclick = e => {
  const b = e.target.closest('button'); if(!b) return;
  for(const x of document.querySelectorAll('#tabs button')) x.classList.toggle('on', x===b);
  for(const s of document.querySelectorAll('main section')) s.classList.toggle('on', s.id === 't-'+b.dataset.t);
};
document.getElementById('askBtn').onclick = async () => {
  const t0 = performance.now();
  const sid = document.getElementById('sid').value.trim();
  const body = {text: document.getElementById('q').value};
  if (sid) body.session = sid;
  const d = await api('/api/ask', body);
  const ctx = d.context ? ' · 上下文→「'+d.context.resolved+'」' : '';
  document.getElementById('qstat').textContent = (d.refused ? '已拒答 · '+d.score : '命中 · 置信度 '+d.score) + ctx + ' · turn '+(d.turn||1)+' · '+(Math.round(performance.now()-t0))+'ms';
  show(document.getElementById('qout'), d, d.refused?'err':'ok');
};
document.getElementById('newBtn').onclick = async () => {
  const sid = document.getElementById('sid').value.trim();
  if (sid) await api('/api/session/reset', {session: sid});
  document.getElementById('qstat').textContent = '新会话已开始（'+(sid||'单轮')+'）';
  document.getElementById('qout').innerHTML = '';
};
document.getElementById('feedBtn').onclick = async () => {
  const d = await api('/api/feed', {text: document.getElementById('feed').value});
  document.getElementById('fstat').textContent = '新增 '+d.added+' 条，当前 '+d.total+' 条';
  show(document.getElementById('fout'), d, 'ok');
};
// —— 批量投喂 ——
function renderBatch(d, preview){
  const el = document.getElementById('bfout');
  if(!d.items || !d.items.length){ el.className='out muted'; el.textContent = preview ? '无可解析条目' : '未解析出任何条目（检查「标题：定义」或 JSON 数组格式）'; return; }
  el.className = 'out';
  let h = '';
  for(const it of d.items){
    const stTxt = preview ? '预览' : it.status;
    h += '<div class="feedrow"><span><b>'+esc(it.title)+'</b>'+(it.domain?' <span class="tag">'+esc(it.domain)+'</span>':'')+
      (it.warnings&&it.warnings.length?' <span class="err">'+esc(it.warnings[0])+'</span>':'')+'</span>'+
      '<span class="st-'+esc(it.status)+'">'+esc(stTxt)+'</span></div>';
  }
  if(d.skipped_lines && d.skipped_lines.length) h += '<div class="err" style="margin-top:8px">跳过行：'+esc(d.skipped_lines.join('；'))+'</div>';
  if(d.summary) h += '<div class="muted" style="margin-top:8px">合计：新增 '+d.summary.added+' · 更新 '+d.summary.updated+' · 跳过 '+d.summary.skipped+'</div>';
  el.innerHTML = h;
}
document.getElementById('bfChk').onclick = async () => {
  const r = await api('/api/feed_batch', {text: document.getElementById('bftext').value, source: document.getElementById('bfsrc').value, preview: true});
  renderBatch(r, true);
  document.getElementById('bfstat').textContent = '预览 '+r.items.length+' 条（未写入）';
};
document.getElementById('bfBtn').onclick = async () => {
  const r = await api('/api/feed_batch', {text: document.getElementById('bftext').value, source: document.getElementById('bfsrc').value});
  renderBatch(r, false);
  document.getElementById('bfstat').textContent = '新增 '+r.summary.added+' · 更新 '+r.summary.updated+' · 跳过 '+r.summary.skipped;
};
document.getElementById('runBtn').onclick = async () => {
  const d = await api('/api/sandbox', {code: document.getElementById('code').value, call_expr: document.getElementById('expr').value});
  show(document.getElementById('sout'), d, d.ok?'ok':'err');
};
document.getElementById('fbBtn').onclick = async () => {
  const d = await api('/api/feedback', {query: document.getElementById('fbq').value, definition: document.getElementById('fbd').value, auto_add: true});
  document.getElementById('fbstat').textContent = d.ok ? '已记录并入库' : '提交失败';
  show(document.getElementById('fbout'), d, d.ok?'ok':'err');
};
// —— 知识图谱 ——
const GS = 680, GH = 480, CX = GS/2, CY = GH/2;
const RADII = {1: 108, 2: 172, 3: 228};   // 各层半径（深度 3 时收窄防出界）
function esc(s){ return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;'); }
function renderGraph(d){
  const wrap = document.getElementById('gsWrap');
  document.getElementById('gstat').textContent = '根词条「'+d.term+'」· '+d.nodes.length+' 节点 / '+d.edges.length+' 边 · 深度 '+d.depth;
  if(!d.nodes.length){ wrap.innerHTML=''; return; }
  const pos = {};
  const ring = {0:[],1:[],2:[],3:[]};
  for(const n of d.nodes) ring[n.depth].push(n);
  const root = ring[0][0]; pos[root.id] = [CX, CY];
  // base 用 undefined 表示「均匀环」；具体角度（含 0）一律围绕父角展开
  const arc = (idx, cnt, base) => (base === undefined)
    ? idx * 2*Math.PI/Math.max(cnt,1)
    : base + (idx - (cnt-1)/2) * 0.9;
  const depthOf = id => { const n = d.nodes.find(nn=>nn.id===id); return n ? n.depth : -1; };
  for(const dep of [1,2,3]){
    ring[dep].forEach((n, i) => {
      // 找父节点（指向本节点、且父在上一层的边）的角度，围绕父角展开；找不到则整环均匀分布
      const e = d.edges.find(x => x.dst===n.id && depthOf(x.src)===dep-1 && pos[x.src]);
      const pa = e ? d.nodes.find(nn=>nn.id===e.src)._a : undefined;
      const a = arc(i, Math.max(ring[dep].length,1), pa);
      pos[n.id] = [CX + RADII[dep]*Math.cos(a), CY + RADII[dep]*Math.sin(a)];
      n._a = a;
    });
  }
  let svg = '<svg width="'+GS+'" height="'+GH+'" viewBox="0 0 '+GS+' '+GH+'">';
  for(const e of d.edges){
    const a = pos[e.src], b = pos[e.dst]; if(!a||!b) continue;
    const cls = 'gedge'+(e.rel && e.rel.indexOf('cause')>=0 ? ' cause':'');
    svg += '<path class="'+cls+'" d="M'+a[0]+' '+a[1]+' Q'+(a[0]+b[0])/2+' '+(a[1]+b[1])/2-14+' '+b[0]+' '+b[1]+'"/>';
    svg += '<text class="gedgeLbl" x="'+((a[0]+b[0])/2+6)+'" y="'+((a[1]+b[1])/2-6)+'">'+esc(e.rel)+' '+e.confidence+'</text>';
  }
  for(const n of d.nodes){
    const p = pos[n.id]; if(!p) continue;
    const r = n.depth===0 ? 16 : Math.max(7, 11-n.depth);
    const col = n.depth===0 ? '#2563eb' : (n.depth===1 ? '#0e7490' : '#334056');
    svg += '<g class="gnode" data-title="'+esc(n.title)+'" transform="translate('+p[0]+','+p[1]+')">';
    svg += '<title>'+esc(n.title+' · '+n.domain)+'</title>';
    svg += '<circle r="'+r+'" fill="'+col+'" stroke="#7dd3fc" stroke-width="1"/>';
    const dy = n.depth===0 ? 30 : r+13;
    svg += '<text class="gtitle" y="'+dy+'" text-anchor="middle">'+esc(n.title)+'</text>';
    if(n.depth<2) svg += '<text class="gsub" y="'+(dy+13)+'" text-anchor="middle">'+esc(n.domain||'')+'</text>';
    svg += '</g>';
  }
  svg += '</svg>';
  wrap.innerHTML = svg;
  wrap.querySelectorAll('.gnode').forEach(g => g.onclick = () => {
    document.getElementById('gterm').value = g.dataset.title;
    loadGraph();
  });
}
async function loadGraph(){
  const term = document.getElementById('gterm').value.trim();
  if(!term){ document.getElementById('gstat').textContent = '请输入词条标题'; return; }
  const d = await api('/api/graph?term='+encodeURIComponent(term)+'&depth='+document.getElementById('gdepth').value);
  if(!d.ok){ document.getElementById('gstat').textContent = d.error + (d.suggest? ' · '+d.suggest:''); document.getElementById('gsWrap').innerHTML=''; return; }
  renderGraph(d);
}
document.getElementById('gBtn').onclick = loadGraph;
document.getElementById('gterm').onkeydown = e => { if(e.key==='Enter') loadGraph(); };
// —— 评测看板 ——
function kpi(label, val, warn){
  return '<div class="kpi'+(warn?' warn':'')+'"><b>'+val+'</b><span>'+label+'</span></div>';
}
function bars(el, rows, key){
  if(!rows.length){ el.innerHTML = '<span class="muted">暂无数据</span>'; return; }
  const mx = rows[0].n || 1;
  el.innerHTML = '<table>' + rows.map(r =>
    '<tr><th style="width:34%">'+esc(r[key])+'</th><td><span class="bar" style="width:'+Math.max(4, Math.round(r.n/mx*260))+'px"></span> '+r.n+'</td></tr>').join('') + '</table>';
}
async function loadEval(){
  const d = await api('/api/eval');
  if(!d.ok){ document.getElementById('estat').textContent = '加载失败'; return; }
  const rt = d.runtime, st = d.status;
  document.getElementById('ekpis').innerHTML =
    kpi('累计查询', rt.queries) + kpi('拒答次数', rt.refused) +
    kpi('拒答率', rt.queries ? Math.round(rt.refused/rt.queries*100)+'%' : '—') +
    kpi('平均响应 ms', rt.avg_ms) + kpi('服务时长', Math.round(rt.uptime_s/60)+' 分') +
    kpi('词条总数', st.terms) + kpi('内置语料', st.builtin_terms) +
    kpi('活跃会话', st.sessions) + kpi('过期词条', st.expired_terms, st.expired_terms>0) +
    kpi('投喂次数', rt.feeds) + kpi('向量/神经层', (st.vector?'P':'—')+(st.neural?'+N':''), st.stale.vector||st.stale.neural) +
    kpi('意图分类', st.intent ? '启用' : '未启用');
  bars(document.getElementById('esrc'), d.sources, 'source');
  bars(document.getElementById('edom'), d.domains, 'domain');
  const fb = document.getElementById('efb');
  fb.innerHTML = d.recent_feedback.length ? d.recent_feedback.map(f =>
    '<div class="fb-item"><b>'+esc(f.query)+'</b>'+(f.auto_added?' <span class="tag">已自动入库</span>':'')+
    '<div class="muted">'+esc(f.definition||'')+'</div></div>').join('')
    : '<span class="muted">暂无拒答反馈</span>';
  const staleMsg = [];
  if(st.stale.vector) staleMsg.push('向量库待重建');
  if(st.stale.neural) staleMsg.push('神经向量库待重建');
  document.getElementById('estat').textContent = staleMsg.length ? '保鲜提示：'+staleMsg.join('，') : '参考库均为最新';
  // stale 单独标红
  if(staleMsg.length) document.querySelector('#ekpis .kpi:nth-child(11)').classList.add('warn');
}
document.getElementById('evalBtn').onclick = loadEval;
</script></body></html>"""


def _expired_term_count(con, builtin=None):
    """统计已过有效期（valid_until 非空且 < 当前时间）的词条数；旧库无该列时按 0 处理。"""
    n = 0
    now = time.time()
    for c in (con, builtin):
        if c is None:
            continue
        try:
            for vu, in c.execute(
                    "SELECT valid_until FROM terms WHERE valid_until IS NOT NULL "
                    "AND valid_until != ''"):
                ts = _parse_valid_date(vu)
                if ts is not None and now > ts:
                    n += 1
        except sqlite3.Error:
            continue
    return n


def make_handler(con, token, builtin=None, semantic=None, vector=None, db_path=None,
                 session_store=None, main_db_path=None):
    sessions = session_store if session_store is not None else SessionStore()
    # 运行统计（评测看板用）：do_POST 在 DB_LOCK 内执行，无需额外加锁
    stats = {"queries": 0, "refused": 0, "ms_sum": 0.0, "max_ms": 0.0,
             "feeds": 0, "started": time.time()}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code, obj, ctype="application/json; charset=utf-8"):
            data = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _auth(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got = self.headers.get("X-Token") or (q.get("token") or [""])[0]
            return hmac.compare_digest(str(got), token)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            if n > 2 * 1024 * 1024:  # 2MB 上限：防止超大 body 长时间占用 DB_LOCK 阻塞全部请求
                raise ValueError("body too large (max 2MB)")
            try:
                obj = json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                raise ValueError("invalid json")
            if not isinstance(obj, dict):
                raise ValueError("json body must be an object")
            return obj

        def _do_GET(self):
            p = urllib.parse.urlparse(self.path).path
            if p == "/":
                page = PAGE.replace("__TOKEN__", json.dumps(token))
                return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            if not self._auth():
                return self._send(401, {"ok": False, "error": "UNAUTHORIZED"})
            if p in ("/api/status", "/api/eval"):

                def _ref_built(path):
                    # 参考库构建完成时间（built_at 字符串 → unix ts）；打不开时返回 0 表示未知
                    try:
                        c2 = open_db_ro(path)
                        b = dict(c2.execute("SELECT k, v FROM meta").fetchall()).get("built_at") or ""
                        c2.close()
                        return time.mktime(time.strptime(b, "%Y-%m-%d %H:%M:%S"))
                    except Exception:
                        return 0.0

                # 参考库保鲜提示：主库最新词条时间晚于参考库构建时间（投喂后未重建）时标记 stale。
                # 用词条时间而非文件 mtime——服务启动 touch 主库文件会造成误报。
                n_terms = con.execute("SELECT count(*) FROM terms").fetchone()[0]
                n_fb = con.execute("SELECT count(*) FROM feedback").fetchone()[0]
                b_terms = builtin.execute("SELECT count(*) FROM terms").fetchone()[0] if builtin is not None else 0
                nk = getattr(vector, "neural", None) if vector is not None else None
                ik = getattr(vector, "intent", None) if vector is not None else None
                main_created = 0.0
                try:
                    main_created = float(con.execute(
                        "SELECT COALESCE(max(created_at), 0) FROM terms").fetchone()[0] or 0)
                except Exception:
                    pass
                stale = {}
                if main_created > 0 and vector is not None:
                    stale["vector"] = main_created > _ref_built(vector.path)
                if main_created > 0 and nk is not None:
                    stale["neural"] = main_created > _ref_built(nk.path)
                status = {"ok": True, "terms": n_terms, "feedback": n_fb,
                          "builtin": builtin is not None, "builtin_terms": b_terms,
                          "semantic": semantic is not None,
                          "vector": vector is not None,
                          "vector_model": (vector.model if vector is not None else ""),
                          "neural": nk is not None,
                          "neural_model": (nk.model if nk is not None else ""),
                          "intent": ik is not None,
                          "intent_model": (ik.model if ik is not None else ""),
                          "intent_intents": (sorted(ik._exemplars()) if ik is not None else []),
                          "stale": stale,
                          "sessions": sessions.count(),
                          "sessions_backend": type(sessions).__name__,
                          "expired_terms": _expired_term_count(con, builtin),
                          "threshold": ACCEPT_SCORE, "bind": "127.0.0.1"}
                if p == "/api/status":
                    return self._send(200, status)
                # /api/eval：评测看板 = 运行统计 + 库规模/分布 + 保鲜 + 最近反馈
                runtime = dict(stats)
                runtime["avg_ms"] = round(stats["ms_sum"] / stats["queries"], 1) if stats["queries"] else 0.0
                runtime["uptime_s"] = round(time.time() - stats["started"], 0)
                del runtime["started"], runtime["ms_sum"], runtime["max_ms"]
                try:
                    sources = [{"source": r[0] or "(未标注)", "n": r[1]} for r in con.execute(
                        "SELECT source, count(*) FROM terms GROUP BY source ORDER BY 2 DESC LIMIT 8")]
                    domains = [{"domain": r[0] or "(未标注)", "n": r[1]} for r in con.execute(
                        "SELECT domain, count(*) FROM terms GROUP BY domain ORDER BY 2 DESC LIMIT 8")]
                    recent_fb = [{"query": r[0], "definition": (r[1] or "")[:80],
                                  "auto_added": bool(r[2]), "at": r[3]}
                                 for r in con.execute(
                        "SELECT query, definition, auto_added, created_at FROM feedback "
                        "ORDER BY id DESC LIMIT 10")]
                except sqlite3.Error:
                    sources, domains, recent_fb = [], [], []
                return self._send(200, {"ok": True, "runtime": runtime, "status": status,
                                        "sources": sources, "domains": domains,
                                        "recent_feedback": recent_fb})
            if p == "/api/tool/schema":
                import llm_bridge
                return self._send(200, {"ok": True, "tools": [llm_bridge.TOOL_SCHEMA]})
            if p == "/api/session":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                sid = str((qs.get("session") or [""])[0]).strip()[:64]
                if not sid:
                    return self._send(400, {"ok": False, "error": "session 必填"})
                return self._send(200, {"ok": True, "session": sid, "turns": sessions.history(sid)})
            if p == "/api/list":
                return self._send(200, {"ok": True, "items": [
                    dict(r) for r in con.execute("SELECT title,domain,source,created_at FROM terms ORDER BY id")]})
            if p == "/api/graph":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                term = str((qs.get("term") or [""])[0]).strip()[:60]
                try:
                    depth = max(1, min(3, int((qs.get("depth") or ["2"])[0])))
                except ValueError:
                    depth = 2
                if not term:
                    return self._send(400, {"ok": False, "error": "term 必填"})
                # 根节点：精确标题 → 标题包含（取词典序最小，确定性）
                row = con.execute("SELECT id,title,domain FROM terms WHERE title=? ORDER BY id",
                                  (term,)).fetchone()
                if row is None:
                    row = con.execute(
                        "SELECT id,title,domain FROM terms WHERE title LIKE ? "
                        "ORDER BY title, id LIMIT 1", ("%" + term + "%",)).fetchone()
                if row is None:
                    return self._send(404, {"ok": False, "error": "未收录该词条: %s" % term,
                                            "suggest": "请确认词条已在知识导入页写入，或换用标题子串"})
                nodes, edges = {row["id"]: {"id": row["id"], "title": row["title"],
                                            "domain": row["domain"], "depth": 0}}, []
                frontier = [row["id"]]
                MAX_NODES = 48
                for d in range(1, depth + 1):
                    if not frontier or len(nodes) >= MAX_NODES:
                        break
                    ph = ",".join("?" * len(frontier))
                    rows = con.execute(
                        "SELECT src_id,dst_id,rel,evidence,confidence FROM term_links "
                        "WHERE src_id IN (%s) OR dst_id IN (%s) "
                        "ORDER BY confidence DESC, id LIMIT 200" % (ph, ph),
                        frontier + frontier).fetchall()
                    nxt = []
                    for r in rows:
                        other = r["dst_id"] if r["src_id"] in nodes else r["src_id"]
                        if other in nodes:
                            continue
                        if len(nodes) >= MAX_NODES:
                            break
                        t = con.execute("SELECT title,domain FROM terms WHERE id=?",
                                        (other,)).fetchone()
                        if t is None:
                            continue
                        nodes[other] = {"id": other, "title": t["title"],
                                        "domain": t["domain"], "depth": d}
                        nxt.append(other)
                    # 边只在已入图节点之间生成，标注方向（因果边有向）
                    ids = list(nodes)
                    for r in rows:
                        if r["src_id"] in nodes and r["dst_id"] in nodes:
                            edges.append({"src": r["src_id"], "dst": r["dst_id"],
                                          "rel": r["rel"] or "mention",
                                          "evidence": (r["evidence"] or "")[:60],
                                          "confidence": round(float(r["confidence"] or 0), 2)})
                    frontier = nxt
                return self._send(200, {"ok": True, "term": row["title"], "depth": depth,
                                        "nodes": list(nodes.values()), "edges": edges[:120]})
            return self._send(404, {"ok": False, "error": "NOT_FOUND"})

        def _do_POST(self):
            p = urllib.parse.urlparse(self.path).path
            if not self._auth():
                return self._send(401, {"ok": False, "error": "UNAUTHORIZED"})
            try:
                body = self._body()
            except ValueError as e:
                return self._send(400, {"ok": False, "error": str(e)})
            if p == "/api/ask":
                sid = str(body.get("session") or "").strip()[:64]
                sess = sessions.get(sid) if sid else None
                _t0 = time.perf_counter()
                resp = ask(con, body.get("text", ""), builtin=builtin, semantic=semantic, vector=vector,
                           session=sess)
                _ms = (time.perf_counter() - _t0) * 1000.0
                stats["queries"] += 1
                stats["refused"] += 1 if resp.get("refused") else 0
                stats["ms_sum"] += _ms
                stats["max_ms"] = max(stats["max_ms"], _ms)
                if sess is not None:
                    resp["session"] = sid
                return self._send(200, resp)
            if p == "/api/ask_llm":
                import llm_bridge
                sid = str(body.get("session") or "").strip()[:64]
                sess = sessions.get(sid) if sid else None
                qtext = body.get("text", "")
                r = ask(con, qtext, builtin=builtin, semantic=semantic, vector=vector, session=sess)
                out = llm_bridge.answer_with_llm(qtext, r)
                if sid:
                    out["session"] = sid
                return self._send(200, out)
            if p == "/api/session/reset":
                sid = str(body.get("session") or "").strip()[:64]
                if not sid:
                    return self._send(400, {"ok": False, "error": "session 必填"})
                sessions.reset(sid)
                return self._send(200, {"ok": True, "session": sid, "reset": True})
            if p == "/api/feed":
                ft = body.get("text")
                if not isinstance(ft, str):
                    return self._send(400, {"ok": False, "error": "text 必须为字符串"})
                stats["feeds"] += 1
                return self._send(200, feed(con, ft))
            if p == "/api/feed_batch":
                # 批量投喂：逐条解析、逐条写入，回显 per-item 状态供管理页展示；
                # preview=true 时仅解析回显（status=preview），不写库、不计投喂统计
                text = body.get("text")
                if not isinstance(text, str):
                    return self._send(400, {"ok": False,
                                            "error": "text 必须为字符串（JSON 数组请整体作为字符串传入）"})
                source = str(body.get("source") or "批量导入")[:40]
                preview = bool(body.get("preview"))
                warns = []
                items = parse_feed(text, warns)
                if not items:
                    return self._send(200, {"ok": True, "items": [], "preview": preview,
                                            "skipped_lines": warns[:10],
                                            "summary": {"added": 0, "updated": 0, "skipped": 0}})
                if preview:
                    return self._send(200, {"ok": True, "preview": True, "items": [
                        {"title": it["title"], "domain": it.get("domain") or "",
                         "status": "preview", "warnings": []} for it in items],
                        "skipped_lines": warns[:10],
                        "summary": {"added": 0, "updated": 0, "skipped": len(warns)}})
                out, n_added, n_updated = [], 0, 0
                for it in items:
                    single = json.dumps([it], ensure_ascii=False)
                    # rebuild_links=False：批量期间不逐条全量重建关系图，循环结束统一重建一次
                    r = feed(con, single, source=source, rebuild_links=False)
                    st = "added" if r.get("added") else ("updated" if r.get("updated") else "skipped")
                    n_added += 1 if st == "added" else 0
                    n_updated += 1 if st == "updated" else 0
                    out.append({"title": it["title"], "domain": it.get("domain") or "",
                                "status": st, "warnings": r.get("warnings", [])})
                links_rebuild(con)
                stats["feeds"] += 1
                return self._send(200, {"ok": True, "items": out,
                                        "skipped_lines": warns[:10],
                                        "summary": {"added": n_added, "updated": n_updated,
                                                    "skipped": len(items) - n_added - n_updated}})
            if p == "/api/feedback":
                q = str(body.get("query", "")).strip()
                d = str(body.get("definition", "")).strip()
                if not q or not d:
                    return self._send(400, {"ok": False, "error": "query 与 definition 必填"})
                auto = 0
                if body.get("auto_add"):
                    title = normalize(q) or q[:30]
                    item = {"title": title, "domain": "反馈补充", "keywords": "", "aliases": q,
                            "definition": d, "features": d, "source": "拒答反馈",
                            "version": "", "valid_from": "", "confidence": 1.0}
                    old = con.execute("SELECT id FROM terms WHERE title=?", (title,)).fetchone()
                    if old:
                        # 覆盖写入：保留原 id，同一事务重建 FTS/事实/因果边，避免悬挂行
                        con.execute(
                            "UPDATE terms SET domain=?,keywords=?,aliases=?,definition=?,features=?,"
                            "source=?,version='',valid_from='',confidence=1.0,created_at=? WHERE id=?",
                            ("反馈补充", "", q, d, d, "拒答反馈", time.time(), old["id"]),
                        )
                        tid = old["id"]
                    else:
                        cur = con.execute(
                            "INSERT INTO terms(title,domain,keywords,aliases,definition,features,"
                            "source,version,valid_from,confidence,created_at)"
                            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (title, "反馈补充", "", q, d, d, "拒答反馈", "", "", 1.0, time.time()),
                        )
                        tid = cur.lastrowid
                    fts_upsert(con, tid, item)
                    facts_upsert(con, tid, item)
                    relations_upsert(con, tid, item)
                    links_rebuild(con)
                    auto = 1
                con.execute("INSERT INTO feedback(query,definition,auto_added,created_at) VALUES (?,?,?,?)",
                            (q, d, auto, time.time()))
                con.commit()
                return self._send(200, {"ok": True, "auto_added": bool(auto)})
            if p == "/api/sandbox":
                return self._send(200, run_sandbox(body.get("code", ""), body.get("call_expr", "")))
            return self._send(404, {"ok": False, "error": "NOT_FOUND"})

        def do_GET(self):
            with DB_LOCK:
                return self._do_GET()

        def do_POST(self):
            with DB_LOCK:
                return self._do_POST()

    return Handler


SELFTEST_FEED = """\
星弦引擎：一种虚拟的柔性计算架构，特征是把任务切成星屑片后并行折叠，代号 XC-7，由苍梧实验室提出。
雾铃草：一种虚构植物，只在月相亏时释放银色孢子，特征是无风自动摇曳。
逆熵钟摆定律：一种虚构物理定律，特征是封闭系统内熵值会在周期性摆动后短暂回落。
蓝釉菌丝：一种虚构真菌网络，特征是能在陶瓷表面形成蓝色导电纹路。
折光海盐：一种虚构晶体，遇到光会分成七色光带，特征是折射率随湿度变化。
勾股定理：直角三角形两直角边平方和等于斜边平方，特征是 a²+b²=c²。
水：氢和氧的化合物，化学式是 H₂O，特征是无色无味液态。
熵增定律：孤立系统的熵总是不会自发减少，特征是过程不可逆。
番茄：一种常见蔬果，富含番茄红素，特征是可生食也可烹饪。
云纹苔：一种虚构苔藓，特征是遇水显银纹，别名：银纹苔、雾纹苔。
"""

SELFTEST_CASES = [
    ("星弦引擎是什么", True),
    ("雾铃草是啥意思", True),
    ("逆熵钟摆定率的定义是什么", True),
    ("哪种虚构植物只在月相亏时释放银色孢子", True),
    ("遇到光会分成七色光带的虚构晶体是什么", True),
    ("蓝釉菌丝是什么", True),
    ("勾股定里说的是什么", True),
    ("水的化学式是什么", True),
    ("熵增定律是啥意思", True),
    ("星弦", True),                 # 2 字词：trigram 无法命中
    ("引擎星弦", True),              # 语序倒装：trigram 短语匹配失效
    ("逆熵钟摆定律，其特征是什么？", True),  # 跨标点长句
    ("西红柿是什么", True),              # 内置同义表：西红柿 -> 番茄
    ("圣女果是啥意思", True),             # 内置同义表：圣女果 -> 番茄
    ("银纹苔是什么", True),              # 词条自定义 aliases
    ("代号 xc-7 的架构是什么", True),       # 英文大小写归一
    ("代号 ｘｃ－７ 是什么", True),          # 全角 NFKC 归一
    ("丝", True),                       # 单字兜底：标题含字（蓝釉菌丝）
    ("铃", True),                       # 单字兜底：多标题含字
    ("鑫", False),                      # 单字兜底：全库无此字，须拒答
    ("量子石榴石谐振腔是什么", False),
    ("黑巧克力是谁发明的", False),
    ("星弦引擎-9981 太空微波炉是什么", False),   # 代号后缀 + 数字冲突
    ("雾铃草二号火星基地 2027 是什么", False),   # 真实专名 + 伪造编号
    ("蓝釉菌丝纳米量子陀螺 404 是什么", False),  # 标题包含 + 数字冲突
    ("勾股定里 9527 是什么", False),           # 错字 + 数字冲突
    ("水二号是什么", False),                  # 标题 + 中文序号后缀（无此代际）
    ("水的化学式2030是什么", False),           # 标题包含 + 伪造年份后缀
    ("星弦引擎2030是什么", False),             # 标题前缀 + 伪造年份
]


