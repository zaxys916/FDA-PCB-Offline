"""本地 FDA 查码 HTTP 服务（标准库实现，无额外依赖）。

启动:  HF_HUB_OFFLINE=1 python serve.py [--port 8000]
调用:  GET /query?q=马蹄爆爆珠[&industry=33][&topk=8]
       GET /verify?code=33MHI06
       GET /webverify?code=33MHI06            -> 202 {job} 异步调官方 Option 4 Verify
       GET /webverify?job=<id>                -> 轮询结果
       GET /websearch?name=poppers            -> 202 {job} 异步调官方 Option 3 搜索
       GET /officialsearch?q=pickled%20mustard[&industry=24][&limit=20]
       GET /job?id=<id>
       GET /health
       GET /          内置极简查码页

默认只绑定 127.0.0.1，供本机其他软件（Excel Power Query、报关工具、浏览器、
RPA、Postman 等）调用；不对局域网开放。
"""
import json, sys, re, time, uuid
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote
from concurrent.futures import ThreadPoolExecutor

import query as Q

HOST = "127.0.0.1"
PORT = 8000
HERE = Path(__file__).resolve().parent

_JOBS = {}
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="webverify")
_OFF_CACHE = {}


def official_search(qtext, industry=None, limit=20):
    """基于官方 GET /product/ 落盘全表做 Option 3 别名级检索（离线、仅英文）。"""
    cache = HERE / "official_cache"
    p = cache / "product.json"
    if not p.exists():
        return {"error": "未找到 official_cache/product.json，请运行 official_sync.py"}
    sig = (p.stat().st_mtime, p.stat().st_size)
    if _OFF_CACHE.get("sig") != sig:
        prods = json.loads(p.read_text(encoding="utf-8"))["records"]
        ind_map = {}
        cls_map = {}
        for fname, fn in (("industry.json", lambda r: (r["INDID"], r["INDDESC"])),
                          ("class.json", lambda r: ((r["INDID"], r["CLASSID"]), r["CLASSDESC"]))):
            fp = cache / fname
            if fp.exists():
                for r in json.loads(fp.read_text(encoding="utf-8"))["records"]:
                    k, v = fn(r)
                    (ind_map if fname == "industry.json" else cls_map)[k] = v
        _OFF_CACHE.update(sig=sig, prods=prods, ind_map=ind_map, cls_map=cls_map, total=len(prods))
    prods = _OFF_CACHE["prods"]
    q = qtext.lower().strip()
    terms = [t for t in re.findall(r"[a-z0-9]+", q) if len(t) >= 2] or ([q] if q else [])
    if industry:
        prods = [r for r in prods if r["INDID"] == industry]
    scored = []
    for r in prods:
        desc = r["PRODDESC"].lower()
        if q and q in desc:
            score = 1000 + len(terms)
        else:
            hits = sum(1 for t in terms if t in desc)
            if not hits:
                continue
            score = 100 + hits if hits == len(terms) else hits
        scored.append((score, r))
    scored.sort(key=lambda x: (-x[0], x[1]["INDID"], x[1]["CLASSCODE"], str(x[1]["GROUPCODE"])))
    return {
        "query": qtext, "source": "official_cache/product.json",
        "total_rows": _OFF_CACHE["total"], "industry_filter": industry,
        "matched": len(scored), "shown": min(limit, len(scored)),
        "items": [{
            "key": f"{r['INDID']}-{r['CLASSCODE']}-{r['GROUPCODE']}",
            "derived": f"{r['INDID']}{r['CLASSCODE']}?-?{r['GROUPCODE']}",
            "product_en": r["PRODDESC"], "industry": r["INDID"],
            "industry_name": _OFF_CACHE["ind_map"].get(r["INDID"], ""),
            "class_desc": _OFF_CACHE["cls_map"].get((r["INDID"], r["CLASSCODE"]), ""),
            "score": sc,
        } for sc, r in scored[:limit]],
    }


def submit_job(kind, arg, fresh=False):
    """把官方调用丢到后台线程，立即返回 job id（FDA 限速/慢，不阻塞本地服务）。"""
    jid = uuid.uuid4().hex[:10]
    _JOBS[jid] = {"id": jid, "kind": kind, "arg": arg, "status": "running", "created": round(time.time(), 2)}
    def work():
        try:
            if kind.startswith("api_"):
                import pcbapi as A
                res = A.verify_code(arg, fresh=fresh) if kind == "api_verify" else A.search_name(arg)
            else:
                import webverify as W
                res = W.verify(arg, fresh=fresh) if kind == "verify" else W.search(arg)
            _JOBS[jid].update(status="done", result=res)
        except Exception as e:
            _JOBS[jid].update(status="error", error=f"{type(e).__name__}: {e}")
    _POOL.submit(work)
    return jid

PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>FDA 查码（本地）</title>
<style>
body{font:14px/1.6 -apple-system,"Segoe UI",sans-serif;max-width:960px;margin:32px auto;padding:0 16px;color:#222}
h1{font-size:20px;font-weight:600} .muted{color:#777;font-size:12px}
input,button,select{font:14px;padding:8px 10px;border:1px solid #ccc;border-radius:6px}
input{width:60%} button{cursor:pointer;background:#f5f5f5}
button:hover{background:#eaeaea} .row{display:flex;gap:8px;margin:12px 0}
table{border-collapse:collapse;width:100%;margin-top:12px;font-size:13px}
th,td{border-bottom:1px solid #e5e5e5;padding:6px 8px;text-align:left;vertical-align:top}
th{color:#666;font-weight:500} code{background:#f4f4f4;padding:1px 4px;border-radius:3px}
.box{background:#fafafa;border:1px solid #eee;border-radius:8px;padding:12px;margin-top:12px;white-space:pre-wrap}
.bad{color:#b00020} .good{color:#0a7a3a}
</style></head><body>
<h1>FDA 查码（本地向量库）</h1>
<div class="muted">13,814 条官方 Product 选项（含 126 条官方别名）+ 26,357 行官方全表别名检索 + 已核实案例；热查询约 50ms。首票完整码仍须官方 Option 4 Verify。</div>
<div class="row"><input id="q" placeholder="输入品名，如 马蹄爆爆珠 / GUAVA JUICE / pickled mustard"><button onclick="doQuery()">查品名</button><button onclick="doOfficial()">官方别名(英文)</button><button onclick="doVerify()">预检代码</button><button onclick="doApiVerify()">官方 API Verify</button><button onclick="doWeb()">官方网页 Verify</button></div>
<div id="out"></div>
<script>
const out=document.getElementById('out');
async function call(u){const r=await fetch(u);return await r.json();}
function esc(s){return (s==null?'':String(s)).replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));}
async function doQuery(){
  const q=document.getElementById('q').value.trim(); if(!q)return;
  out.innerHTML='<div class="muted">查询中…</div>';
  const d=await call('/query?q='+encodeURIComponent(q));
  let h='<div class="muted">'+d.ms+' ms · '+d.count+' 条 · 官方 Verify 仍必需</div>';
  if(d.cases.length) h+='<div class="box"><b>已核实案例</b> '+esc(d.cases[0].code)+' — '+esc(d.cases[0].desc)+'<br>'+esc(d.cases[0].note.slice(0,300))+'</div>';
  const an=(d.results.find(r=>(r.source==='zh_alias'||r.source==='en_alias')&&r.note)||{}).note;
  if(an) h+='<div class="box"><b>别名依据</b> '+esc(an)+'</div>';
  h+='<table><tr><th>推导</th><th>Class-Product</th><th>英文品名</th><th>中文</th><th>行业</th><th>细分位</th></tr>';
  for(const r of d.results){
    let st;
    if(r.subclass_pic_state==='deprecated_17') st='<b style="color:#c00">deprecated_17（勿用）</b>';
    else if(r.subclass_pic_state==='verified_case') st='<b style="color:#0a7a3a">verified 案例</b>'+(r.source?' <span class="muted">['+esc(r.source)+']</span>':'');
    else st=esc(r.subclass_pic_state)+(r.source?' <span class="muted">['+esc(r.source)+']</span>':'');
    h+='<tr><td><code>'+esc(r.derived)+'</code></td><td>'+esc(r.class_product)+'</td><td>'+esc(r.product_en)+'</td><td>'+esc(r.product_zh)+'</td><td>'+esc(r.industry)+' '+esc(r.industry_name.slice(0,18))+'</td><td>'+st+'</td></tr>';
  }
  out.innerHTML=h+'</table>';
}
async function doOfficial(){
  const q=document.getElementById('q').value.trim(); if(!q)return;
  out.innerHTML='<div class="muted">检索官方全表…</div>';
  const d=await call('/officialsearch?q='+encodeURIComponent(q)+'&limit=20');
  if(d.error){out.innerHTML='<div class="box bad">'+esc(d.error)+'</div>';return;}
  let h='<div class="muted">官方全表 '+d.total_rows+' 行 · 命中 '+d.matched+' 条（显示 '+d.shown+'）· 仅英文，4/5位按实物选</div>';
  h+='<table><tr><th>推导</th><th>三段码</th><th>官方英文品名</th><th>行业</th><th>Class</th></tr>';
  for(const r of d.items) h+='<tr><td><code>'+esc(r.derived)+'</code></td><td>'+esc(r.key)+'</td><td>'+esc(r.product_en)+'</td><td>'+esc(r.industry)+' '+esc(r.industry_name.slice(0,20))+'</td><td>'+esc(r.class_desc.slice(0,28))+'</td></tr>';
  out.innerHTML=h+'</table>';
}
async function doVerify(){
  const q=document.getElementById('q').value.trim(); if(!q)return;
  out.innerHTML='<div class="muted">预检中…</div>';
  const d=await call('/verify?code='+encodeURIComponent(q));
  const s=d.segments||{};
  let h='<div class="box"><b>'+esc(d.code)+'</b> — <span class="'+(d.local_check==='pass'?'good':'bad')+'">本地预检 '+esc(d.local_check)+'</span><br>';
  h+='行业 '+esc(s.industry)+' '+esc(s.industry_name)+'<br>Class-Product '+esc(s.class_product)+' → '+esc(s.product_en)+' / '+esc(s.product_zh)+'<br>';
  h+='Subclass '+esc(s.subclass)+' → '+esc(s.subclass_en)+'<br>PIC '+esc(s.pic)+' → '+esc(s.pic_en)+'<br>';
  for(const i of d.issues) h+='<span class="bad">问题：'+esc(i)+'</span><br>';
  for(const w of (d.warnings||[])) h+='<span class="muted">注意：'+esc(w)+'</span><br>';
  if(d.case) h+='已核实案例：'+esc(d.case.code)+' '+esc(d.case.desc.slice(0,80))+'<br>';
  h+='<br><span class="muted">'+esc(d.limit)+'</span><br><a href="'+esc(d.verify_url)+'" target="_blank">打开官方 Option 4 Verify</a></div>';
  out.innerHTML=h;
}
async function doWeb(){
  const q=document.getElementById('q').value.trim(); if(!q)return;
  out.innerHTML='<div class="muted">提交官方网页 Verify…</div>';
  const r=await fetch('/webverify?code='+encodeURIComponent(q));
  const j=await r.json();
  if(!j.job){ out.innerHTML='<div class="box bad">'+esc(j.error||'提交失败')+'</div>'; return; }
  const poll=async()=>{
    const d=await (await fetch('/job?id='+j.job)).json();
    if(d.status==='running'){ setTimeout(poll,800); return; }
    if(d.status==='error'){ out.innerHTML='<div class="box bad">'+esc(d.error)+'</div>'; return; }
    const v=d.result||{};
    let h='<div class="box"><b>'+esc(v.code||'')+'</b> — <span class="'+(v.status==='valid'?'good':'bad')+'">官方网页 '+esc(v.status||'')+'</span> ('+(v.ms||0)+'ms'+(v.cached?', 缓存':'')+')<br>';
    h+=esc(v.translated||'')+'<br><span class="muted">'+esc(String(v.excerpt||'').slice(0,260))+'</span></div>';
    out.innerHTML=h;
  };
  poll();
}
async function doApiVerify(){
  const q=document.getElementById('q').value.trim(); if(!q)return;
  out.innerHTML='<div class="muted">提交官方 API Verify…</div>';
  const r=await fetch('/apiverify?code='+encodeURIComponent(q));
  const j=await r.json();
  if(!j.job){ out.innerHTML='<div class="box bad">'+esc(j.error||'提交失败')+'</div>'; return; }
  const poll=async()=>{
    const d=await (await fetch('/job?id='+j.job)).json();
    if(d.status==='running'){ setTimeout(poll,600); return; }
    if(d.status==='error'){ out.innerHTML='<div class="box bad">'+esc(d.error)+'</div>'; return; }
    const v=d.result||{};
    let h='<div class="box"><b>'+esc(v.code||'')+'</b> — <span class="'+(v.status==='valid'?'good':'bad')+'">官方 API '+esc(v.status||'')+'</span> ('+(v.ms||0)+'ms'+(v.cached?', 缓存':'')+')<br>';
    if(v.error) h+='<span class="bad">'+esc(v.error)+'</span><br>';
    h+=esc(v.translated||'')+'</div>';
    out.innerHTML=h;
  };
  poll();
}
document.getElementById('q').addEventListener('keydown',e=>{if(e.key==='Enter')doQuery();});
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        pass

    def send(self, obj, status=200, ctype="application/json; charset=utf-8"):
        body = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        p = parse_qs(u.query)
        try:
            if u.path == "/health":
                Q.meta()  # 确保 _db 已初始化
                rules = Q.load_industry_rules()
                try:
                    import pcbapi as A
                    A.load_credentials()
                    has_creds = True
                except SystemExit:
                    has_creds = False
                return self.send({
                    "ok": True, "product_rows": Q._db.open_table("products").count_rows(),
                    "class_product_combinations": len(Q.meta()["cp"]),
                    "industries": len(Q.meta()["industries"]),
                    "verified_industries": sorted(Q.VERIFIED),
                    "industry_rules": len(rules),
                    "api_credentials": has_creds,
                    "endpoint": {"query": "/query?q=...", "verify": "/verify?code=...",
                                 "apiverify": "/apiverify?code=... (异步 job)", "apisearch": "/apisearch?name=...",
                                 "webverify": "/webverify?code=... (异步 job)", "websearch": "/websearch?name=...",
                                 "officialsearch": "/officialsearch?q=...&industry=...&limit=...",
                                 "job": "/job?id=...", "health": "/health"},
                })
            if u.path == "/":
                return self.send(PAGE.encode("utf-8"), ctype="text/html; charset=utf-8")
            if u.path == "/query":
                q = unquote(p.get("q", [""])[0]).strip()
                if not q:
                    return self.send({"error": "缺少 q 参数"}, 400)
                ind = p.get("industry", [None])[0]
                if ind and not re.fullmatch(r"\d{2}", ind):
                    return self.send({"error": "industry 必须为 2 位数字"}, 400)
                topk = max(1, min(20, int(p.get("topk", ["8"])[0])))
                ranked, dt, scores, doc_hits, case_hits = Q.search(q, ind, topk=topk, explain=True)
                return self.send(Q.json_result(q, ranked, dt, scores, doc_hits, case_hits))
            if u.path == "/verify":
                code = p.get("code", [""])[0]
                return self.send(Q.verify_code(code))
            if u.path == "/officialsearch":
                q = unquote(p.get("q", [""])[0]).strip()
                if not q:
                    return self.send({"error": "缺少 q 参数"}, 400)
                ind = p.get("industry", [None])[0]
                if ind and not re.fullmatch(r"\d{2}", ind):
                    return self.send({"error": "industry 必须为 2 位数字"}, 400)
                lim = max(1, min(50, int(p.get("limit", ["20"])[0])))
                return self.send(official_search(q, ind, lim))
            if u.path in ("/webverify", "/websearch", "/apiverify", "/apisearch"):
                job = p.get("job", [None])[0]
                if job:
                    j = _JOBS.get(job)
                    return self.send(j or {"error": "job 不存在或已过期"}, 200 if j else 404)
                kind = {"webverify": "verify", "websearch": "search",
                        "apiverify": "api_verify", "apisearch": "api_search"}[u.path.lstrip("/")]
                fresh = p.get("fresh", ["0"])[0] in ("1", "true", "yes")
                if u.path in ("/webverify", "/apiverify"):
                    code = p.get("code", [""])[0].strip().upper().replace(" ", "")
                    if not re.fullmatch(r"[0-9A-Z-]{7}", code):
                        return self.send({"error": "code 必须为 7 位完整码（如 33MHI06）"}, 400)
                    jid = submit_job(kind, code, fresh=fresh)
                else:
                    name = unquote(p.get("name", [""])[0]).strip()
                    if not name:
                        return self.send({"error": "缺少 name 参数"}, 400)
                    jid = submit_job(kind, name)
                return self.send({"job": jid, "status": "running", "poll": f"{u.path}?job={jid}",
                                  "note": "官方调用异步执行；结果缓存 30 天"}, 202)
            if u.path == "/job":
                j = _JOBS.get(p.get("id", [""])[0])
                return self.send(j or {"error": "job 不存在"}, 200 if j else 404)
            return self.send({"error": "未知端点，可用 / /query /verify /officialsearch /apiverify /webverify /job /health"}, 404)
        except Exception as e:
            return self.send({"error": str(e)}, 500)


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--port" in args:
        PORT = int(args[args.index("--port") + 1])
    print(f"FDA 本地查码服务: http://{HOST}:{PORT}/  (GET /query, /verify, /health)", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
