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
       POST /batch/parse            批量解析 Excel/CSV/TSV/文本型 PDF/粘贴文本
       POST /batch/run              批量查码（复用 /query，不改判定排序）
       GET /          内置查码页（单票 + 批量导入页签）

默认只绑定 127.0.0.1，供本机其他软件（Excel Power Query、报关工具、浏览器、
RPA、Postman 等）调用；不对局域网开放。
"""
import base64, csv, io, json, sys, re, time, uuid
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote
from concurrent.futures import ThreadPoolExecutor

import query as Q
import batch_import as BI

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


# 升级参考：研究对照_查码页升级参考.html（P0 证据/置信度 + 可解释依据；
# P1 配料表冲突提示 + 三段状态；P2 案例回流 + 常见混淆对）
# 仅扩展展示与只读元信息，不改变 query.py 的判定与排序逻辑。
CONFUSION_PAIRS = [
    ({"35D-01", "35E-99"}, "filling|馅|pie", "35D-01 是干混预拌粉 (Mix)，35E-99 是湿水果派馅；含果肉/酱的成品湿馅不用 Mix"),
    ({"03Y-11", "04B-01"}, "spring roll|春卷|蛋卷|wrapper", "03Y-11 Lumpia wrappers 与 04B-01 Egg or Spring Roll Skins 均可能对应春卷皮，中文标春卷皮/蛋卷皮优先 04B-01"),
    ({"24T-08", "24T-20"}, "sauerkraut|mustard|酸菜|芥菜|pickled", "24T-08 为卷心菜，24T-20 为芥菜 (Mustard greens)；配料写明芥菜时不用 08"),
    ({"21W-02", "21Q-05"}, "banana|香蕉", "21W-02 为真香蕉制淋酱，21Q-05 为亚热带水果香精仿风味糖浆；仅含 banana flavor 用 21Q-05"),
    ({"16X-06", "16A-58"}, "tilapia|罗非鱼", "16X-06 为养殖收获罗非鱼，16A-58 为未体现养殖；16XGD58 组合不存在，禁选"),
    ({"03M-05", "23B-05"}, "coconut|椰子|shortbread", "03M-05 为含坚果曲奇/饼干面团，23B-05 为去壳椰子原料，非面团"),
    ({"38A-99", "38B-99"}, "soup|汤", "38A-99 为即食汤，38B-99 为浓缩汤/汤底；按是否浓缩稀释区分"),
]

EVIDENCE = {
    "case": ("strong", "已核实案例"),
    "en_alias": ("strong", "英文别名命中"),
    "zh_alias": ("strong", "中文别名命中"),
    "official_alias": ("medium", "官方全表别名"),
}


def evidence_of(r):
    src = r.get("source")
    if src in EVIDENCE:
        level, label = EVIDENCE[src]
        return level, label
    return "weak", "语义检索"


def basis_of(r):
    """生成结果行的可解释依据（不改动判定逻辑）。"""
    if r.get("source") == "case":
        note = (r.get("case_note") or "").strip()
        return "已核实案例 " + (r.get("case_code") or "") + ("：" + note[:220] if note else "")
    if r.get("note"):
        return "别名依据：" + r["note"].strip()[:260]
    if r.get("source") == "official_alias":
        return "官方全表别名命中：" + (r.get("product_en") or "")
    if r.get("warning"):
        return r["warning"]
    return "向量 + FTS 融合召回，无精确别名或案例命中；须按实物核对"


def enrich_query(d, qtext):
    """给 /query 响应追加只读的解释层，兼容原有字段。"""
    rs = d.get("results") or []
    scores = [r.get("score", 0) for r in rs]
    gap = round(scores[0] - scores[1], 4) if len(scores) > 1 else (scores[0] if scores else 0)
    top_level, _ = evidence_of(rs[0]) if rs else ("weak", "")
    uncertain = bool(rs) and (gap < 1.5 or top_level == "weak")
    cps = {str(r.get("industry", "")) + str(r.get("class_product", "")) for r in rs}
    ql = (qtext or "").lower()
    confusions = []
    for keys, trig, tip in CONFUSION_PAIRS:
        hit = keys & cps
        if len(hit) >= 2 or (hit and re.search(trig, ql, re.I)):
            confusions.append(tip)
    if uncertain:
        banner = "近似候选，须人工确认 / Option 4 Verify"
    elif top_level == "medium":
        banner = "别名/词面命中，须核对是否字面误配 + Option 4 Verify"
    else:
        banner = "案例或精确别名支撑，首票仍须 Option 4 Verify"
    for r in rs:
        level, label = evidence_of(r)
        r["evidence_level"] = level
        r["evidence_label"] = label
        r["basis"] = basis_of(r)
        cp = r.get("class_product", "")
        r["segment_state"] = {
            "core": "官方专条" if r.get("source") in ("case", "en_alias", "zh_alias", "official_alias") else "推定/NEC",
            "subclass_pic": (r.get("subclass_pic_state") or ""),
            "full_code": "已核实" if r.get("subclass_pic_state") == "verified_case" else "未验",
            "note": ("53 行业 PIC 无选项用 '-'" if r.get("industry") == "53" else
                     "52 行业通用 14/17 组合实测 invalid，须在 Option 2/4 选定" if r.get("industry") == "52" else
                     "该行业 4/5 位未核实，不得套通用 14/17 表" if r.get("subclass_pic_state") == "unverified" else
                     "4/5 位按实物包装与工艺在已核实表中选"),
        }
    d["explain"] = {
        "evidence_level": top_level,
        "gap": gap,
        "uncertain": uncertain,
        "banner": banner,
        "confusions": confusions,
        "verified_industries": sorted(Q.VERIFIED),
    }
    return d


def batch_run(rows, topk=8):
    """逐行复用了 /query 的检索与解释层，不改判定与排序；返回可导出 CSV。"""
    out = []
    for row in rows:
        if row.get("skip") or not str(row.get("name", "")).strip():
            out.append({"line": row.get("line"), "name": row.get("name", ""), "skip": True,
                        "warnings": (row.get("warnings") or []) + ["已跳过"]})
            continue
        name = str(row["name"]).strip()
        ing = str(row.get("ingredients") or "").strip()
        pack = str(row.get("packing") or "").strip()
        ranked, dt, scores, doc_hits, case_hits = Q.search(name, None, topk=max(1, min(20, int(topk))), explain=True)
        d = enrich_query(Q.json_result(name, ranked, dt, scores, doc_hits, case_hits), name)
        r0 = (d.get("results") or [{}])[0]
        ex = d.get("explain") or {}
        conflicts = BI.conflict_checks(name, ing)
        warns = list(row.get("warnings") or [])
        if pack and re.search(r"plastic bag|poly bag|塑料袋|软塑", pack, re.I) and "G" not in str(r0.get("derived", "")):
            warns.append("包装写明软塑袋，若取 4/5 位可核 Subclass G")
        out.append({
            "line": row.get("line"), "name": name, "ingredients": ing, "packing": pack,
            "skip": False, "derived": r0.get("derived", ""), "class_product": r0.get("class_product", ""),
            "product_en": r0.get("product_en", ""), "evidence_label": r0.get("evidence_label", ""),
            "evidence_level": r0.get("evidence_level", ""), "score": r0.get("score"),
            "gap": ex.get("gap"), "banner": ex.get("banner", ""), "basis": r0.get("basis", ""),
            "segment_state": r0.get("segment_state") or {},
            "confusions": ex.get("confusions") or [],
            "conflicts": conflicts, "warnings": warns, "ms": d.get("ms"),
        })
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["行号", "品名", "首选码", "Class-Product", "官方英文品名", "证据等级", "分差",
                "冲突提示", "数据告警", "依据", "包装", "配料"])
    for o in out:
        w.writerow([o.get("line", ""), o.get("name", ""), o.get("derived", ""), o.get("class_product", ""),
                    o.get("product_en", ""), o.get("evidence_label", ""), o.get("gap", ""),
                    " | ".join(o.get("conflicts") or o.get("confusions") or []),
                    " | ".join(o.get("warnings") or []), o.get("basis", ""),
                    o.get("packing", ""), o.get("ingredients", "")])
    return {"rows": out, "csv": "\ufeff" + buf.getvalue()}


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
body{font:14px/1.6 -apple-system,"Segoe UI",sans-serif;max-width:1120px;margin:28px auto;padding:0 16px;color:#222}
h1{font-size:20px;font-weight:600} .muted{color:#777;font-size:12px}
input,button,select,textarea{font:14px;padding:8px 10px;border:1px solid #ccc;border-radius:6px}
input{width:62%} button{cursor:pointer;background:#f5f5f5}
button:hover{background:#eaeaea} .row{display:flex;gap:8px;margin:10px 0;flex-wrap:wrap}
.row2{display:flex;gap:8px;margin:8px 0;align-items:flex-start}
textarea{width:62%;min-height:44px;resize:vertical}
table{border-collapse:collapse;width:100%;margin-top:12px;font-size:13px}
th,td{border-bottom:1px solid #e5e5e5;padding:7px 8px;text-align:left;vertical-align:top}
th{color:#666;font-weight:500;background:#fafafa} code{background:#f4f4f4;padding:1px 4px;border-radius:3px}
.box{background:#fafafa;border:1px solid #eee;border-radius:8px;padding:10px 12px;margin-top:10px;white-space:pre-wrap;font-size:13px}
.bad{color:#b00020} .good{color:#0a7a3a} .warn{color:#b54708}
.banner{padding:8px 12px;border-radius:6px;margin-top:10px;font-size:13px}
.banner.u{background:#fffaeb;border:1px solid #fedf89;color:#93370d}
.banner.s{background:#ecfdf3;border:1px solid #abefc6;color:#067647}
.ev{display:inline-block;font-size:11px;padding:1px 6px;border-radius:99px;white-space:nowrap}
.ev.strong{background:#ecfdf3;color:#067647} .ev.medium{background:#eff8ff;color:#175cd3} .ev.weak{background:#fffaeb;color:#b54708}
.seg{font-size:11px;color:#555;display:block;margin-top:2px}
.basis{font-size:11px;color:#666;margin-top:4px;line-height:1.5}
.mini{font-size:11px;padding:2px 6px;margin-top:4px;background:#fff;border:1px solid #ddd}
.tabs{display:flex;gap:6px;margin:12px 0 4px} .tab{border:1px solid #ddd;background:#f5f5f5;border-radius:6px 6px 0 0;padding:6px 14px;cursor:pointer}
.tab.on{background:#fff;border-bottom-color:#fff;font-weight:600}
input[type=file]{width:auto;font-size:12px}
#batchTable td,#batchTable th{font-size:12px;padding:5px 6px}
</style></head><body>
<h1>FDA 查码（本地向量库 · 证据版）</h1>
<div class="muted">13,814 条官方 Product 选项 + 26,357 行官方全表别名检索 + 已核实案例；热查询约 30ms。结果按证据等级与置信度展示，首票完整码仍须官方 Option 4 Verify。</div>
<div class="tabs"><button class="tab on" id="tabOneBtn" onclick="showTab('one')">单票查码</button><button class="tab" id="tabBatchBtn" onclick="showTab('batch')">批量导入</button></div>
<div id="tabOne">
<div class="row"><input id="q" placeholder="输入品名，如 马蹄爆爆珠 / GUAVA JUICE / pickled mustard"><button onclick="doQuery()">查品名</button><button onclick="doOfficial()">官方别名(英文)</button><button onclick="doVerify()">预检代码</button><button onclick="doApiVerify()">官方 API Verify</button><button onclick="doWeb()">官方网页 Verify</button></div>
<div class="row2"><textarea id="ing" placeholder="可选：粘贴配料表 / 包装描述，用于品名与配料冲突检测（例：Wheat flour, bananas, sugar…；In plastic bag, 980g）"></textarea><span class="muted" style="max-width:300px">配料表用于冲突提醒与按配料复核；不改变原品名排序</span></div>
<div id="out"></div>
</div>
<div id="tabBatch" style="display:none">
<div class="muted">支持 .xlsx / .xlsm / .csv / .tsv / .txt / 文本型 .pdf，或从 Excel 直接复制粘贴；图片与扫描件请发对话由助手识读。列序任意、可缺列，格式不一致会显式告警，不会静默猜码。</div>
<div class="row"><input type="file" id="bfile" accept=".xlsx,.xlsm,.csv,.tsv,.txt,.pdf"><button onclick="parseFile()">解析文件</button><button onclick="parsePaste()">解析粘贴文本</button><button onclick="runBatch()" style="background:#ecfdf3">批量查码</button><button onclick="exportCsv()">导出 CSV</button></div>
<div class="row2"><textarea id="btext" style="width:100%;min-height:90px" placeholder="从 Excel 复制多行粘贴，或粘贴 CSV/TSV/自由文本（例：品名 + 配料 + In plastic bag, 500g per bag）"></textarea></div>
<div id="bout"></div>
</div>
<script>
const out=document.getElementById('out');
let batchRows=[], batchResult=null;
function showTab(t){document.getElementById('tabOne').style.display=t==='one'?'':'none';document.getElementById('tabBatch').style.display=t==='batch'?'':'none';document.getElementById('tabOneBtn').classList.toggle('on',t==='one');document.getElementById('tabBatchBtn').classList.toggle('on',t==='batch');}
async function post(u,body){const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});return await r.json();}
function showParsed(d){
  batchRows=d.rows||[]; batchResult=null;
  let h='<div class="muted">识别来源：'+esc(d.source||'')+' · 列映射 '+esc(JSON.stringify(d.map||{}))+' · 共 '+batchRows.length+' 行</div>';
  for(const w of (d.warnings||[])) h+='<div class="banner u">'+esc(w)+'</div>';
  h+='<table id="batchTable"><tr><th>行</th><th>品名</th><th>配料</th><th>包装</th><th>参与</th><th>告警</th></tr>';
  batchRows.forEach((r,i)=>{
    h+='<tr><td>'+esc(r.line)+'</td><td>'+esc(r.name)+'</td><td>'+esc((r.ingredients||'').slice(0,90))+'</td><td>'+esc((r.packing||'').slice(0,60))+'</td>'+
       '<td><input type="checkbox" id="br'+i+'" '+(r.skip?'':'checked')+'></td>'+
       '<td class="warn">'+(r.warnings||[]).map(esc).join('<br>')+'</td></tr>';
  });
  document.getElementById('bout').innerHTML=h+'</table>';
}
async function parsePaste(){
  const t=document.getElementById('btext').value.trim(); if(!t){alert('请先粘贴数据');return;}
  document.getElementById('bout').innerHTML='<div class="muted">解析中…</div>';
  showParsed(await post('/batch/parse',{text:t}));
}
async function parseFile(){
  const f=document.getElementById('bfile').files[0]; if(!f){alert('请先选择文件');return;}
  document.getElementById('bout').innerHTML='<div class="muted">解析 '+esc(f.name)+'…</div>';
  const b64=await new Promise((res,rej)=>{const fr=new FileReader();fr.onload=()=>res(fr.result.split(',')[1]);fr.onerror=rej;fr.readAsDataURL(f);});
  const d=await post('/batch/parse',{name:f.name,data_b64:b64});
  if(d.error){document.getElementById('bout').innerHTML='<div class="box bad">'+esc(d.error)+'</div>';return;}
  showParsed(d);
}
async function runBatch(){
  if(!batchRows.length){alert('请先解析文件或粘贴文本');return;}
  const rows=batchRows.filter((r,i)=>document.getElementById('br'+i)&&document.getElementById('br'+i).checked);
  document.getElementById('bout').innerHTML='<div class="muted">批量查码中…（'+rows.length+' 行）</div>';
  const d=await post('/batch/run',{rows:rows}); batchResult=d;
  let h='<div class="muted">完成 '+d.rows.length+' 行 · 首票完整码仍须官方 Option 4 Verify</div>';
  h+='<table id="batchTable"><tr><th>行</th><th>品名</th><th>首选码</th><th>证据</th><th>冲突 / 易混 / 告警</th><th>依据</th></tr>';
  for(const r of d.rows){
    const notes=[...(r.conflicts||[]),...(r.confusions||[]),...(r.warnings||[])];
    h+='<tr><td>'+esc(r.line)+'</td><td>'+esc(r.name)+'</td><td>'+(r.skip?'<span class="muted">跳过</span>':'<code>'+esc(r.derived)+'</code>')+'</td>'+
       '<td>'+esc(r.evidence_label||'')+(r.gap!=null?'<span class="seg">分差 '+esc(r.gap)+'</span>':'')+'</td>'+
       '<td class="warn">'+notes.map(esc).join('<br>')+'</td><td>'+esc((r.basis||'').slice(0,150))+'</td></tr>';
  }
  document.getElementById('bout').innerHTML=h+'</table>';
}
function exportCsv(){
  if(!batchResult){alert('请先批量查码');return;}
  const blob=new Blob([batchResult.csv],{type:'text/csv;charset=utf-8'});
  const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download='FDA_batch_result.csv';a.click();
}
async function call(u){const r=await fetch(u);return await r.json();}
function esc(s){return (s==null?'':String(s)).replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));}
function conflictChecks(q,ing){
  const s=(q+' '+ing).toLowerCase(), n=q.toLowerCase(), tips=[];
  if(/dough|pastry/.test(n) && ing && !/flour|starch|面粉|淀粉|wheat/.test(ing.toLowerCase()))
    tips.push('品名含 DOUGH/PASTRY，但配料无面粉或淀粉：可能不是面团（如糖浆/淋酱），请按配料复核');
  if(/sauerkraut/.test(n) && /mustard greens|芥菜|雪里蕻/.test(s))
    tips.push('品名 SAUERKRAUT 与配料冲突：Mustard greens 为芥菜，非卷心菜，应按 24T-20 复核');
  if(/tilapia/.test(n) && /farmed|aquaculture|养殖/.test(s))
    tips.push('单据体现养殖：罗非鱼首选 16X-06（16XGD06），16XGD58 组合不存在');
  if(/banana/.test(n) && /banana flavor|香蕉香精/.test(s) && !/banana puree|bananas|香蕉果肉/.test(s))
    tips.push('仅含香蕉香精、无香蕉果肉：属仿风味糖浆 21Q-05，而非真香蕉 21W-02');
  if(/filling/.test(n) && /\bmix\b|预拌粉/.test(s))
    tips.push('配料含 Mix/预拌粉：干混粉 35D-01，湿夹心馅 35E-99，须按实物区分');
  return tips;
}
async function doFeedback(q,code,src){
  const r=await fetch('/feedback',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({query:q,code:code,source:src,ing:document.getElementById('ing').value.trim()})});
  const j=await r.json();
  alert(j.ok?('已记录待人工审核：'+j.file):('回流失败：'+(j.error||'')));
}
async function doQuery(){
  const q=document.getElementById('q').value.trim(); if(!q)return;
  const ing=document.getElementById('ing').value.trim();
  out.innerHTML='<div class="muted">查询中…</div>';
  const d=await call('/query?q='+encodeURIComponent(q));
  const ex=d.explain||{};
  let h='<div class="muted">'+d.ms+' ms · '+d.count+' 条 · 证据等级按命中来源划分 · 官方 Verify 仍必需</div>';
  h+='<div class="banner '+(ex.uncertain?'u':'s')+'">'+esc(ex.banner||'官方 Verify 仍必需')+(ex.gap!=null?' · top1−top2 分差 '+ex.gap:'')+'</div>';
  for(const t of conflictChecks(q,ing)) h+='<div class="banner u"><b>品名 / 配料冲突：</b>'+esc(t)+'</div>';
  if(ing) h+='<div style="margin-top:8px"><button class="mini" onclick="doByIngredients()">按配料关键词查官方全表</button></div>';
  for(const t of (ex.confusions||[])) h+='<div class="banner u"><b>易混对提示：</b>'+esc(t)+'</div>';
  if(d.cases&&d.cases.length) h+='<div class="box"><b>已核实案例</b> '+esc(d.cases[0].code)+' — '+esc(d.cases[0].desc)+'<br>'+esc((d.cases[0].note||'').slice(0,300))+'</div>';
  h+='<table><tr><th>推导</th><th>Class-Product</th><th>英文品名</th><th>中文</th><th>行业</th><th>证据 / 置信度</th><th>三段状态</th></tr>';
  for(const r of d.results){
    let st;
    const sg=r.segment_state||{};
    if(r.subclass_pic_state==='deprecated_17') st='<b class="bad">deprecated_17（勿用）</b>';
    else if(r.subclass_pic_state==='verified_case') st='<b class="good">verified 案例</b>';
    else st=esc(r.subclass_pic_state||'');
    st+='<span class="seg">三段码：'+esc(sg.core||'')+' · 4/5位：'+esc(sg.subclass_pic||'')+' · 7位码：'+esc(sg.full_code||'')+'</span>';
    st+='<span class="seg">'+esc(sg.note||'')+'</span>';
    const ev='<span class="ev '+esc(r.evidence_level||'weak')+'">'+esc(r.evidence_label||'语义检索')+'</span>'+
      '<span class="seg">score '+esc(r.score)+'</span>'+
      (r===d.results[0]&&ex.uncertain?'<span class="seg warn">近似候选</span>':'');
    const code7=(r.subclass_pic_state==='verified_case'&&/^\\d{2}[A-Z0-9-]{3}\\d{2}$/.test(r.derived))?r.derived:null;
    h+='<tr><td><code>'+esc(r.derived)+'</code></td><td>'+esc(r.class_product)+'</td><td>'+esc(r.product_en)+'</td><td>'+esc(r.product_zh)+'</td><td>'+esc(r.industry)+' '+esc((r.industry_name||'').slice(0,18))+'</td><td>'+ev+'</td><td>'+st+'</td></tr>';
    h+='<tr><td colspan="7" style="padding-top:0;border-bottom:1px solid #eee"><div class="basis">依据：'+esc(r.basis||'')+'</div>'+
      '<button class="mini" onclick="setQ(\\''+esc(r.class_product)+'\\');doOfficial()">查官方全表</button> '+
      (code7?'<button class="mini" onclick="setQ(\\''+code7+'\\');doApiVerify()">官方 API Verify</button> ':'')+
      '<button class="mini" onclick="doFeedback(\\''+esc(q).replace(/'/g,"\\\\'")+'\\',\\''+esc(r.derived)+'\\',\\'user\\')">采纳并回流</button></td></tr>';
  }
  out.innerHTML=h+'</table>';
}
function setQ(s){document.getElementById('q').value=s;}
async function doByIngredients(){
  const ing=document.getElementById('ing').value.trim(); if(!ing)return;
  const words=(ing.match(/[A-Za-z]{3,}/g)||[]).filter(w=>!/^(per|bag|carton|plastic|bottle|with|and|the|for|inch|kg|g)$/i.test(w)).slice(0,4);
  if(!words.length){alert('配料中未提取到英文关键词');return;}
  setQ(words.join(' ')); await doOfficial();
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

    def do_POST(self):
        u = urlparse(self.path)
        if u.path not in ("/feedback", "/batch/parse", "/batch/run"):
            return self.send({"error": "未知端点"}, 404)
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            if u.path == "/batch/parse":
                if body.get("text"):
                    res = BI.parse_delimited(str(body["text"])[:2000000])
                elif body.get("data_b64"):
                    res = BI.parse_upload(body.get("name", "upload"), base64.b64decode(body["data_b64"]))
                else:
                    return self.send({"error": "需提供 text 或 data_b64"}, 400)
                return self.send(res)
            if u.path == "/batch/run":
                rows = body.get("rows")
                if not isinstance(rows, list):
                    return self.send({"error": "rows 必须为数组"}, 400)
                return self.send(batch_run(rows[:500], body.get("topk", 8)))
            rec = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "query": str(body.get("query", ""))[:300],
                "code": str(body.get("code", ""))[:20],
                "source": str(body.get("source", "user"))[:30],
                "ing": str(body.get("ing", ""))[:1000],
            }
            if not rec["query"] or not rec["code"]:
                return self.send({"error": "query 与 code 必填"}, 400)
            fp = HERE / "feedback.jsonl"
            with fp.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            return self.send({"ok": True, "file": fp.name, "record": rec})
        except Exception as e:
            return self.send({"error": str(e)}, 500)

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
                return self.send(enrich_query(Q.json_result(q, ranked, dt, scores, doc_hits, case_hits), q))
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
