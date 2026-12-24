"""FDA 产品码本地服务统一 CLI（自动确保服务在线）。

用法：
  python fda.py lookup "Oyster sauce"
  python fda.py verify 33MHI06
  python fda.py apiverify 33MHI06 --fresh
  python fda.py apisearch "blood/plasma"
  python fda.py official-search "pickled chili" --industry 24
  python fda.py add-case 33MHI06 --desc "品名..." --note "依据..."
  python fda.py webverify 33MHI06
  python fda.py bench
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

# 兼容两种布局：仓库根 fda_vec/skill/scripts/fda.py 与离线包 FDA-PCB-Offline/skill/scripts/fda.py
_HERE = Path(__file__).resolve()
_CANDIDATES = [_HERE.parents[2], _HERE.parents[2] / "fda_vec", _HERE.parents[3] / "fda_vec"]
FDA_DIR = Path(os.environ.get("FDA_VEC_DIR") or
               next((p for p in _CANDIDATES if (p / "serve.py").exists()), _CANDIDATES[0]))
BASE = "http://127.0.0.1:8000"


def _get(path, timeout=30):
    with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def ensure_server(wait=60):
    try:
        return _get("/health", timeout=2)
    except Exception:
        pass
    if not (FDA_DIR / "serve.py").exists():
        raise SystemExit(f"未找到本地服务目录：{FDA_DIR}（可用环境变量 FDA_VEC_DIR 覆盖）")
    env = os.environ.copy()
    env["HF_HUB_OFFLINE"] = "1"
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    subprocess.Popen([sys.executable, "serve.py"], cwd=str(FDA_DIR), env=env,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, **kwargs)
    t0 = time.time()
    while time.time() - t0 < wait:
        time.sleep(0.8)
        try:
            return _get("/health", timeout=2)
        except Exception:
            pass
    raise SystemExit("本地服务启动超时，请手动运行 python serve.py 排查")


def run_job(path, timeout=180):
    r = _get(path)
    if "job" not in r:
        return r
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(0.6)
        j = _get("/job?id=" + urllib.parse.quote(r["job"]), timeout=15)
        if j.get("status") != "running":
            return j
    return {"status": "timeout", "job": r["job"]}


def _case_text_hits(qtext):
    """向量案例阈值未命中时，按词面补充 cases.json 候选，供人工核对。"""
    import re
    p = FDA_DIR / "cases.json"
    if not p.exists():
        return []
    tokens = [t.lower() for t in re.findall(r"[A-Za-z0-9]{3,}|[\u4e00-\u9fff]{2,}", qtext)]
    if not tokens:
        return []
    out = []
    for c in json.loads(p.read_text(encoding="utf-8")):
        hay = (c.get("desc", "") + " " + c.get("note", "")).lower()
        hit = [t for t in tokens if t in hay]
        if len(hit) >= 2 or (len(tokens) == 1 and hit):
            out.append((len(hit), c))
    return [c for _, c in sorted(out, key=lambda x: -x[0])[:2]]


def official_search(qtext, industry=None, limit=20):
    """基于官方 GET /product/ 落盘全表做 Option 3 别名级检索（完全离线）。"""
    cache = FDA_DIR / "official_cache"
    p = cache / "product.json"
    if not p.exists():
        raise SystemExit("未找到官方产品全表 official_cache/product.json，请先运行 fda_vec/official_sync.py")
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
        "total_rows": len(json.loads(p.read_text(encoding="utf-8"))["records"]),
        "industry_filter": industry, "matched": len(scored),
        "shown": min(limit, len(scored)),
        "items": [
            {
                "derived": f"{r['INDID']}{r['CLASSCODE']}?-?{r['GROUPCODE']}",
                "key": f"{r['INDID']}-{r['CLASSCODE']}-{r['GROUPCODE']}",
                "product_en": r["PRODDESC"],
                "industry": r["INDID"],
                "industry_name": ind_map.get(r["INDID"], ""),
                "class_desc": cls_map.get((r["INDID"], r["CLASSCODE"]), ""),
                "score": sc,
            }
            for sc, r in scored[:limit]
        ],
    }


def add_case(code, desc, note="", keywords="", force=False):
    """确认最终判定后写入 cases.json 并重建 cases 表与 FTS。"""
    p = FDA_DIR / "cases.json"
    if not p.exists():
        raise SystemExit(f"未找到 cases.json：{p}")
    cases = json.loads(p.read_text(encoding="utf-8"))
    if any(c.get("code") == code and c.get("desc") == desc for c in cases):
        raise SystemExit("该案例已存在，未重复写入。")
    chk = _get("/verify?code=" + urllib.parse.quote(code), timeout=20)
    if chk.get("local_check") != "pass" and not force:
        issues = "; ".join(chk.get("issues", []))
        raise SystemExit(f"本地预检未通过（{chk.get('local_check')}）：{issues}\n"
                         "请确认码无误后重试，或加 --force 强制写入。")
    s = chk.get("segments", {})
    auto = (f"{code} | 行业 {s.get('industry', '?')} {s.get('industry_name', '')} | "
            f"Class-Product {s.get('class_product', '?')} -> {s.get('product_en', '')} / {s.get('product_zh', '')}")
    rec = {
        "desc": desc,
        "code": code,
        "note": note.strip() or (auto + "（依据见报关实物；第4/5位按包装与工艺确认）"),
        "keywords": keywords.strip() or f"{desc} {code} {s.get('product_en', '')}",
    }
    cases.append(rec)
    p.write_text(json.dumps(cases, ensure_ascii=False, indent=1), encoding="utf-8")
    r = subprocess.run([sys.executable, "patch.py"], cwd=str(FDA_DIR),
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit("案例已写入 cases.json，但 patch.py 重建失败：\n" + r.stderr[-1500:])
    print(f"已入库：{code} {desc}（现共 {len(cases)} 条）")
    print(r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "FTS 重建完成")
    return rec


def show_official_search(obj, raw=False):
    if raw:
        print(json.dumps(obj, ensure_ascii=False, indent=1))
        return
    f = obj.get("industry_filter") or "全部行业"
    print(f"官方全表检索 \"{obj['query']}\" | {f} | 命中 {obj['matched']} 条（显示 {obj['shown']}）"
          f" | 底表 {obj['total_rows']} 行")
    for it in obj["items"]:
        print(f"  {it['key']:<8} {it['product_en']}  [{it['industry']} {it['industry_name'][:32]}"
              f" | Class {it['class_desc'][:28]}]")
    print("  提示：官方全表仅到 Industry-Class-Product 三段，第4/5位须按实物选并官方 Verify。")


def show(obj, raw=False):
    if raw:
        print(json.dumps(obj, ensure_ascii=False, indent=1))
        return
    if isinstance(obj, dict) and "results" in obj and "query" in obj:
        print(f"查询 {obj['query']} | {obj['ms']}ms | {obj['count']} 条")
        cases = obj.get("cases", [])
        for c in cases[:2]:
            print(f"  [已核实案例] {c['code']} {c['desc']}")
            print(f"    {c['note'][:260]}")
        if not cases:
            for c in _case_text_hits(obj["query"]):
                print(f"  [案例文本候选·需人工核对] {c['code']} {c['desc'][:120]}")
        for r in obj["results"][:8]:
            print(f"  {r['derived']:<12} {r['class_product']:<5} {r['product_en']} / {r['product_zh']}"
                  f"  [{r['industry']} {r['industry_name'].split()[0]}] 4/5位={r['subclass_pic_state']}")
    elif isinstance(obj, dict) and "local_check" in obj:
        s = obj.get("segments", {})
        print(f"{obj['code']} | 本地预检 {obj['local_check']}")
        print(f"  行业 {s.get('industry')} {s.get('industry_name')}")
        print(f"  Class-Product {s.get('class_product')} -> {s.get('product_en')} / {s.get('product_zh')}")
        print(f"  Subclass {s.get('subclass')} -> {s.get('subclass_en')} | PIC {s.get('pic')} -> {s.get('pic_en')}")
        for i in obj.get("issues", []):
            print(f"  [问题] {i}")
        for w in obj.get("warnings", []):
            print(f"  [注意] {w}")
        if obj.get("case"):
            print(f"  [已核实案例] {obj['case']['code']} {obj['case']['desc'][:100]}")
        print(f"  {obj.get('limit', '')}")
    elif isinstance(obj, dict) and "status" in obj and "result" in obj:
        v = obj.get("result")
        if isinstance(v, list) and len(v) == 2:
            print(f"{obj.get('arg', '')} | {obj.get('kind')} | HTTP {v[0]}")
            print("  " + json.dumps(v[1], ensure_ascii=False)[:1200])
        elif isinstance(v, dict):
            print(f"{v.get('code', obj.get('arg', ''))} | {obj.get('kind')} | {v.get('status')}"
                  f" | {v.get('ms', 0)}ms" + (", 缓存" if v.get("cached") else ""))
            print(f"  {v.get('translated') or v.get('excerpt') or v.get('error') or ''}")
        else:
            print(f"{obj.get('arg', '')} | {obj.get('kind')} | {obj.get('status')}")
            print("  " + json.dumps(v, ensure_ascii=False)[:1200])
    else:
        print(json.dumps(obj, ensure_ascii=False, indent=1)[:3000])


def main():
    args = sys.argv[1:]
    raw = "--json" in args or "--raw" in args
    args = [a for a in args if a not in ("--json", "--raw")]
    if not args:
        print(__doc__)
        return
    cmd, rest = args[0], args[1:]
    opts = {"--industry": None, "--limit": None, "--desc": None, "--note": None, "--keywords": None}
    skip = set()
    for i, a in enumerate(rest):
        for k in opts:
            if a.startswith(k + "="):
                opts[k] = a.split("=", 1)[1]
                skip.add(i)
            elif a == k and i + 1 < len(rest):
                opts[k] = rest[i + 1]
                skip.add(i)
                skip.add(i + 1)
    text = " ".join(a for i, a in enumerate(rest) if i not in skip and not a.startswith("--"))
    q = urllib.parse.quote(text)
    if cmd == "official-search":
        lim = int(opts["--limit"] or 20)
        show_official_search(official_search(text, opts["--industry"], lim), raw)
        return
    if cmd == "add-case":
        if not opts["--desc"]:
            raise SystemExit("用法：fda.py add-case <code> --desc \"品名\" [--note \"依据\"] [--keywords \"...\"] [--force]")
        add_case(text, opts["--desc"], opts["--note"] or "", opts["--keywords"] or "", "--force" in rest)
        return
    ensure_server()
    if cmd == "lookup":
        show(_get("/query?q=" + q), raw)
    elif cmd == "verify":
        show(_get("/verify?code=" + q), raw)
    elif cmd == "apiverify":
        show(run_job("/apiverify?code=" + q + ("&fresh=1" if "--fresh" in rest else "")), raw)
    elif cmd == "apisearch":
        show(run_job("/apisearch?name=" + q), raw)
    elif cmd == "webverify":
        show(run_job("/webverify?code=" + q), raw)
    elif cmd == "websearch":
        show(run_job("/websearch?name=" + q), raw)
    elif cmd == "bench":
        p = subprocess.run([sys.executable, "query.py", "--bench"], cwd=str(FDA_DIR),
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        print(p.stdout[-3000:] or p.stderr[-1000:])
    else:
        raise SystemExit("未知命令：" + cmd)


if __name__ == "__main__":
    main()
