"""FDA PCB 网页表单客户端（无需 API key、无需浏览器内核）。

原理：Product Code Builder 页面是普通 HTML 表单（ColdFusion），
POST 五段即 Option 4 Verify，POST 品名即 Option 3 Search Product Name，
POST 行业即 Option 2 的部分代码页（返回该行业全部合法 Subclass/PIC 选项）。

用法：
  python webverify.py --verify 33MHI06 [--json]      官方 Option 4 反译（带缓存）
  python webverify.py --search "poppers" [--json]   官方 Option 3 按品名搜
  python webverify.py --probe                        打印首页表单结构（调试）
  python webverify.py --crawl [--delay 3] [--force]  抓 42 行业 Subclass/PIC 选项 -> industry_rules.json
  python webverify.py --batch codes.txt [--workers 2]  批量 verify（线程池）
  python webverify.py --verify 33MHI06 --fresh       忽略缓存

注意：FDA 对高频请求会返回 "FDA Apology"（abuse detection）并临时封 IP。
本模块默认串行 + 1.5s 间隔 + 结果落盘缓存，只适合低频（首票/抽查），不要批量刷。
"""
import json, re, sys, time, threading
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from html import unescape
from pathlib import Path
from urllib.parse import urljoin

import requests

HERE = Path(__file__).parent
BASE = "https://www.accessdata.fda.gov/scripts/ora/pcb/index.cfm?action=main.pcb"
CACHE_DIR = HERE / "webcache"
RULES_FILE = HERE / "industry_rules.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
CACHE_TTL = 30 * 86400  # 30 天


class BlockedError(RuntimeError):
    pass


class FormError(RuntimeError):
    pass


class FormParser(HTMLParser):
    """收集页面里的 <form>：action / method / 字段默认值 / select 选项 / 提交控件。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms = []
        self._cur = None
        self._sel = None
        self._opt = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        tag = tag.lower()
        if tag == "form":
            self._cur = {"action": a.get("action") or "", "method": (a.get("method") or "get").lower(),
                         "fields": {}, "selects": {}, "submit": None}
        elif self._cur is None:
            return
        elif tag == "input":
            t = (a.get("type") or "text").lower()
            n = a.get("name")
            if not n:
                return
            if t in ("submit", "image"):
                if not self._cur["submit"]:
                    self._cur["submit"] = (n, a.get("value") or "")
            elif t in ("checkbox", "radio"):
                if "checked" in a:
                    self._cur["fields"][n] = a.get("value", "on")
            else:
                self._cur["fields"][n] = a.get("value") or ""
        elif tag == "select":
            n = a.get("name") or ""
            self._sel = {"name": n, "options": []}
            self._cur["selects"][n] = self._sel
            self._cur["fields"].setdefault(n, "")
        elif tag == "option" and self._sel is not None:
            self._opt = {"value": a.get("value"), "label": ""}
            self._sel["options"].append(self._opt)
            if "selected" in a and self._opt["value"] is not None:
                self._cur["fields"][self._sel["name"]] = self._opt["value"]
        elif tag == "button" and self._cur is not None:
            if (a.get("type") or "submit").lower() == "submit" and not self._cur["submit"]:
                self._cur["submit"] = (a.get("name") or "", a.get("value") or "")

    def handle_data(self, data):
        if self._opt is not None:
            self._opt["label"] += data

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "option":
            if self._opt is not None:
                self._opt["label"] = " ".join(self._opt["label"].split())
                if self._opt["value"] is None:
                    self._opt["value"] = self._opt["label"]
            self._opt = None
        elif tag == "select":
            self._sel = None
            self._opt = None
        elif tag == "form":
            if self._cur is not None:
                self.forms.append(self._cur)
            self._cur = None
            self._sel = None
            self._opt = None


def parse_forms(html):
    p = FormParser()
    p.feed(html)
    return p.forms


def html_text(html):
    html = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    txt = re.sub(r"(?s)<[^>]+>", " ", html)
    return " ".join(unescape(txt).split())


def _check_blocked(resp):
    body = resp.text or ""
    if "FDA Apology" in body or "abuse-detection" in (resp.url or "") or "apology" in (resp.url or ""):
        raise BlockedError("FDA 返回 FDA Apology（请求过频被临时限制），请等待一段时间或换网络后再试")


def _session():
    s = requests.Session()
    s.headers.update(HEADERS)
    return s


def get_main(session):
    r = session.get(BASE, timeout=30, allow_redirects=True)
    _check_blocked(r)
    if r.status_code != 200:
        raise RuntimeError(f"GET main 失败: HTTP {r.status_code}")
    return r.text


def _submit(session, html, page_url, form, values):
    data = dict(form["fields"])
    data.update(values)
    if form["submit"] and form["submit"][0]:
        data[form["submit"][0]] = form["submit"][1]
    action = form["action"] or page_url
    url = urljoin(page_url, action)
    r = session.post(url, data=data, headers={"Referer": page_url}, timeout=45, allow_redirects=True)
    _check_blocked(r)
    return r


def _verify_forms(forms):
    out = []
    for f in forms:
        ks = set(f["fields"])
        if {"industry", "indclass", "subclass", "pic", "prod"} <= ks and "prod_name" not in ks:
            out.append(f)
    return out


def _search_forms(forms):
    return [f for f in forms if "prod_name" in f["fields"]]


def _clean_code(code):
    code = (code or "").strip().upper().replace(" ", "")
    return code


def _split_code(code):
    if not re.fullmatch(r"[0-9A-Z-]{7}", code):
        raise ValueError("完整码必须为 7 位（数字/大写字母/连字符）")
    return code[:2], code[2], code[3], code[4], code[5:7]


def _parse_final_results(html):
    """解析 FINAL RESULTS 页面：返回 {rows: {...}, translated: '...', code: '...'}"""
    rows = {}
    for tr in re.findall(r"(?is)<tr[^>]*>(.*?)</tr>", html):
        cells = [html_text(c) for c in re.findall(r"(?is)<t[dh][^>]*>(.*?)</t[dh]>", tr)]
        if len(cells) >= 2:
            rows[cells[0].strip()] = cells[1].strip()
    text = html_text(html)
    # 版面：Industry / Product / Code 三行
    translated = " / ".join(v for k, v in rows.items() if k.lower() in ("industry", "product"))
    return {"rows": rows, "translated": translated, "text": text}


def verify(code, session=None, fresh=False):
    """调用官方 Option 4 Verify（带缓存）。返回 dict。"""
    code = _clean_code(code)
    parts = _split_code(code)
    CACHE_DIR.mkdir(exist_ok=True)
    cpath = CACHE_DIR / f"verify_{code}.json"
    if cpath.exists() and not fresh:
        try:
            cached = json.loads(cpath.read_text(encoding="utf-8"))
            if time.time() - cached.get("_ts", 0) < CACHE_TTL and cached.get("status") in ("valid", "invalid"):
                cached["cached"] = True
                return cached
        except Exception:
            pass

    t0 = time.perf_counter()
    s = session or _session()
    main = get_main(s)
    forms = _verify_forms(parse_forms(main))
    if not forms:
        CACHE_DIR.joinpath("debug_main.html").write_text(main, encoding="utf-8")
        raise FormError("首页未找到 Verify 表单；已把 HTML 存到 webcache/debug_main.html，请运行 --probe 查看结构")

    values = {"industry": parts[0], "indclass": parts[1], "subclass": parts[2], "pic": parts[3], "prod": parts[4]}
    last_url, last_text = "", ""
    for f in forms:
        r = _submit(s, main, BASE, f, values)
        text = html_text(r.text)
        last_url, last_text = r.url, text
        if "FINAL RESULTS" in text.upper():
            parsed = _parse_final_results(r.text)
            pat = r"\s*".join(re.escape(p) for p in parts)
            valid = bool(re.search(pat, text.upper()))
            out = {
                "code": code, "source": "official_web", "status": "valid" if valid else "invalid",
                "translated": parsed["translated"], "rows": parsed["rows"],
                "excerpt": text[:500], "url": r.url, "ms": round((time.perf_counter() - t0) * 1000),
                "cached": False, "_ts": time.time(),
            }
            if valid:
                cpath.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
            return out
        if "not a valid product code" in text.lower():
            m = re.search(r"(?is)Explanation\s+(.*?)(?:You may start over|$)", text)
            msg = " ".join((m.group(1) if m else "").split())[:300]
            return {
                "code": code, "source": "official_web", "status": "invalid",
                "reason": msg or "The Product Code you attempted to validate is not a valid product code",
                "translated": "", "rows": {}, "excerpt": text[:500], "url": r.url,
                "ms": round((time.perf_counter() - t0) * 1000), "cached": False, "_ts": time.time(),
            }

    CACHE_DIR.joinpath("debug_verify.html").write_text(last_text, encoding="utf-8")
    raise FormError(f"未能到达 FINAL RESULTS（最后 URL: {last_url}）；已存 webcache/debug_verify.html")


def search(name, session=None, fresh=False):
    """官方 Option 3 按品名搜（带缓存）。返回 dict：{query, results: [...], excerpt}"""
    name = " ".join((name or "").split())
    if not name:
        raise ValueError("品名不能为空")
    key = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_").upper()[:60] or "Q"
    CACHE_DIR.mkdir(exist_ok=True)
    cpath = CACHE_DIR / f"search_{key}.json"
    if cpath.exists() and not fresh:
        try:
            cached = json.loads(cpath.read_text(encoding="utf-8"))
            if time.time() - cached.get("_ts", 0) < CACHE_TTL:
                cached["cached"] = True
                return cached
        except Exception:
            pass
    t0 = time.perf_counter()
    s = session or _session()
    main = get_main(s)
    forms = _search_forms(parse_forms(main))
    if not forms:
        CACHE_DIR.joinpath("debug_main.html").write_text(main, encoding="utf-8")
        raise FormError("首页未找到 Option 3 搜索表单；请看 webcache/debug_main.html")
    r = _submit(s, main, BASE, forms[0], {"prod_name": name})
    text = html_text(r.text)
    # 结果页通常包含若干个 select（industry + 产品列表）；保留清理后的文本供上层/人工解析
    out = {"query": name, "source": "official_web", "url": r.url, "excerpt": text[:4000],
           "ms": round((time.perf_counter() - t0) * 1000), "cached": False, "_ts": time.time()}
    try:
        selects = []
        for f in parse_forms(r.text):
            for sn, sdef in f["selects"].items():
                if sdef["options"]:
                    selects.append({"name": sn, "options": [{"value": o["value"], "label": o["label"]} for o in sdef["options"]]})
        out["selects"] = selects
    except Exception:
        pass
    cpath.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def crawl_rules(delay=3.0, force=False, industries=None):
    """逐个行业抓 Option 2 下拉（只填 industry），得到官方该行业的合法 Subclass/PIC/Class 选项。
    结果写入 industry_rules.json：{ind: {'subclass': {code: label}, 'pic': {...}, 'classes': {...}}}"""
    parsed = json.loads((HERE / "parsed.json").read_text(encoding="utf-8"))
    all_inds = industries or sorted({x["industry"] for x in parsed["products"]})
    rules = {}
    if RULES_FILE.exists() and not force:
        rules = json.loads(RULES_FILE.read_text(encoding="utf-8"))
    todo = [i for i in all_inds if i not in rules or force]
    print(f"行业 {len(all_inds)} 个，待抓 {len(todo)} 个（已有 {len(rules)}）", flush=True)
    s = _session()
    for n, ind in enumerate(todo, 1):
        try:
            main = get_main(s)
            forms = _verify_forms(parse_forms(main))
            got = None
            for f in forms:
                r = _submit(s, main, BASE, f, {"industry": ind})
                pf = parse_forms(r.text)
                sub = pic = cls = None
                for ff in pf:
                    for sn, sdef in ff["selects"].items():
                        low = sn.lower()
                        opts = {str(o["value"]).strip().upper(): o["label"] for o in sdef["options"]
                                if o.get("value") and o["label"] and not o["label"].strip().upper().startswith("SELECT")}
                        if not opts:
                            continue
                        if low.startswith("subclass"):
                            sub = opts
                        elif low.startswith("pic"):
                            pic = opts
                        elif low.startswith("class"):
                            cls = opts
                if sub or pic:
                    got = {"subclass": sub or {}, "pic": pic or {}, "classes": cls or {}}
                    break
            if not got:
                print(f"[{n}/{len(todo)}] {ind} 未取到下拉选项（可能页面结构变化）", flush=True)
                continue
            rules[ind] = got
            RULES_FILE.write_text(json.dumps(rules, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"[{n}/{len(todo)}] {ind}: subclass={''.join(sorted(got['subclass']))} pic={''.join(sorted(got['pic']))}", flush=True)
        except BlockedError as e:
            print(f"[{n}/{len(todo)}] {ind} 被限流，停止：{e}", flush=True)
            break
        except Exception as e:
            print(f"[{n}/{len(todo)}] {ind} 出错：{type(e).__name__}: {e}", flush=True)
        time.sleep(delay)
    print(f"完成，industry_rules.json 现有 {len(rules)} 个行业", flush=True)
    return rules


def probe():
    s = _session()
    main = get_main(s)
    forms = parse_forms(main)
    print(f"页面 {len(main)} 字节，{len(forms)} 个表单")
    for i, f in enumerate(forms):
        print(f"--- form#{i} action={f['action']!r} method={f['method']} submit={f['submit']}")
        print("    fields:", {k: (v[:20] if isinstance(v, str) else v) for k, v in f["fields"].items()})
        for sn, sd in f["selects"].items():
            print(f"    select {sn}: {len(sd['options'])} options")


if __name__ == "__main__":
    args = sys.argv[1:]
    as_json = "--json" in args
    if as_json:
        args.remove("--json")
    fresh = "--fresh" in args
    if fresh:
        args.remove("--fresh")
    try:
        if args and args[0] == "--probe":
            probe()
        elif args and args[0] == "--verify":
            res = verify(args[1] if len(args) > 1 else "", fresh=fresh)
            if as_json:
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(f"{res['code']}  [{res['status']}]  {res.get('ms') or 0}ms  cached={res['cached']}")
                if res.get("reason"):
                    print("  reason:", res["reason"])
                print("  " + res.get("translated", ""))
                for k, v in res.get("rows", {}).items():
                    print(f"  {k}: {v}")
        elif args and args[0] == "--search":
            res = search(args[1] if len(args) > 1 else "", fresh=fresh)
            print(json.dumps(res, ensure_ascii=False) if as_json else res.get("excerpt", "")[:1500])
        elif args and args[0] == "--crawl":
            delay = float(args[args.index("--delay") + 1]) if "--delay" in args else 3.0
            crawl_rules(delay=delay, force="--force" in args)
        elif args and args[0] == "--batch":
            fpath = Path(args[1])
            codes = [l.strip() for l in fpath.read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]
            workers = int(args[args.index("--workers") + 1]) if "--workers" in args else 2
            def one(c):
                try:
                    return verify(c)
                except Exception as e:
                    return {"code": c, "status": "error", "error": f"{type(e).__name__}: {e}"}
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for r in ex.map(one, codes):
                    print(json.dumps(r, ensure_ascii=False) if as_json else f"{r.get('code')} [{r.get('status')}] {r.get('translated','') or r.get('error','')}")
        else:
            print(__doc__)
    except BlockedError as e:
        print(json.dumps({"error": str(e), "status": "blocked"}, ensure_ascii=False) if as_json else f"BLOCKED: {e}")
        sys.exit(2)
    except Exception as e:
        print(json.dumps({"error": f"{type(e).__name__}: {e}", "status": "error"}, ensure_ascii=False) if as_json else f"ERROR: {type(e).__name__}: {e}")
        sys.exit(1)
