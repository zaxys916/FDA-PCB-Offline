"""FDA Product Code Builder 官方 REST API 客户端（需 Authorization-User / Authorization-Key）。

凭据来源（二选一，先找到先用）：
  1) 环境变量：PCB_AUTH_USER / PCB_AUTH_KEY
  2) 同目录 pcb_credentials.json：{"user": "...", "key": "..."}  （不入库、不外传）

请求构造严格对齐 FDA 官方 python 示例（pcb-python.txt）：
  - signature = str(int(datetime.datetime.now().timestamp()))，避免服务器返回缓存结果
  - 请求头：Content-Type / Authorization-User / Authorization-Key / User-Agent
  - Option 3 搜品名是 POST：  /rest/pcbapi/v1/product/name/?signature=...   body: payload=<关键词（原样拼接）>
  - Option 4 反译是 GET：     /rest/pcbapi/v1/productcode/<7位码>?signature=...
在此之上保留 Apology 识别、重试、APIRETURNCODE 检查与缓存落盘。

用法：
  python pcbapi.py --code 33MHI06
  python pcbapi.py --name poppers
  python pcbapi.py --code 33MHI06 --json
  python pcbapi.py --probe            # 用 --code/--name 测试连通与鉴权
"""
import datetime
import json
import os
import sys
import time
from pathlib import Path

import requests

BASE = "https://www.accessdata.fda.gov/rest/pcbapi/v1"
HERE = Path(__file__).resolve().parent
CRED_FILES = [HERE / "pcb_credentials.json", HERE / "pcb_credentials.json.txt"]
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


def load_credentials():
    if os.environ.get("PCB_AUTH_USER") and os.environ.get("PCB_AUTH_KEY"):
        return os.environ["PCB_AUTH_USER"], os.environ["PCB_AUTH_KEY"]
    for cf in CRED_FILES:
        if cf.exists():
            d = json.loads(cf.read_text(encoding="utf-8-sig"))
            u, k = d.get("user") or d.get("Authorization-User"), d.get("key") or d.get("Authorization-Key")
            if u and k:
                return u, k
    raise SystemExit("未找到凭据：请设置环境变量 PCB_AUTH_USER / PCB_AUTH_KEY，"
                     "或写入 pcb_credentials.json {\"user\":...,\"key\":...}")


def _sig():
    """与官方示例一致：秒级时间戳。"""
    return str(int(datetime.datetime.now().timestamp()))


def call(path, method="GET", payload=None, timeout=40, retries=2):
    """返回 (http_status, json_or_text)。path 形如 /productcode/33MHI06。"""
    user, key = load_credentials()
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Authorization-User": user,
        "Authorization-Key": key,
        "User-Agent": UA,
    }
    last = None
    for attempt in range(retries + 1):
        url = f"{BASE}{path}{'&' if '?' in path else '?'}signature={_sig()}"
        try:
            if method.upper() == "POST":
                r = requests.post(url, headers=headers, data=payload or "", timeout=timeout)
            else:
                r = requests.get(url, headers=headers, timeout=timeout)
        except Exception as e:  # 网络层异常（含被限流重置）
            last = (0, f"{type(e).__name__}: {e}")
            time.sleep(3 + attempt * 4)
            continue
        body = r.text
        try:
            return r.status_code, r.json()
        except ValueError:
            if "Apology" in body or "abuse" in r.url:
                last = (r.status_code, {"error": "FDA Apology / 出口 IP 被临时限流", "url": r.url})
                time.sleep(5 + attempt * 5)
                continue
            return r.status_code, {"raw": body[:2000]}
    return last


def product_code(code):
    """Option 4 反译：GET /productcode/<7位码>。"""
    return call(f"/productcode/{code.upper().replace('-', '')}")


def search_name(name):
    """Option 3 搜品名：POST /product/name/  body: payload=<name>（与官方示例一致，原样拼接）。"""
    return call("/product/name/", method="POST", payload="payload=" + name)


def _flatten(obj, out=None):
    out = out if out is not None else []
    if isinstance(obj, dict):
        for v in obj.values():
            _flatten(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _flatten(v, out)
    elif isinstance(obj, str) and obj.strip():
        out.append(obj.strip())
    return out


def verify_code(code, fresh=False):
    """Option 4 反译，结果按 webcache/verify_<code>.json 格式落盘，与 webverify.py 共用缓存。"""
    import time as _t
    code = code.upper().replace("-", "")
    CACHE_DIR = HERE / "webcache"
    CACHE_DIR.mkdir(exist_ok=True)
    cpath = CACHE_DIR / f"verify_{code}.json"
    if cpath.exists() and not fresh:
        try:
            cached = json.loads(cpath.read_text(encoding="utf-8"))
            if _t.time() - cached.get("_ts", 0) < 30 * 86400 and cached.get("status") in ("valid", "invalid"):
                cached["cached"] = True
                return cached
        except Exception:
            pass
    t0 = _t.perf_counter()
    st, data = product_code(code)
    if isinstance(data, dict) and data.get("error"):
        return {"code": code, "source": "official_api", "status": "error",
                "error": data["error"], "http": st}
    # 官方 API 返回码：403 = Valid product code，404 = Invalid product code，411 = 缺认证
    rc = str(data.get("APIRETURNCODE", "")) if isinstance(data, dict) else ""
    msg = str(data.get("MESSAGE", "")) if isinstance(data, dict) else ""
    strings = list(dict.fromkeys(_flatten(data)))
    joined = " / ".join(strings)
    if rc in ("403", "404") or "valid product code" in joined.lower() or "invalid product code" in joined.lower():
        status = "invalid" if (rc == "404" or "invalid product code" in joined.lower()
                               or "not a valid" in joined.lower()) else "valid"
    elif rc and rc != "000":
        return {"code": code, "source": "official_api", "status": "error",
                "error": f"官方 APIRETURNCODE {rc}: {msg}", "http": st}
    else:
        status = "invalid" if any(k in joined.lower() for k in ("not a valid", "invalid product code", "apology")) else "valid"
    out = {
        "code": code, "source": "official_api", "status": status,
        "translated": joined[:1200], "rows": data if isinstance(data, dict) else {"raw": data},
        "excerpt": joined[:500],
        "url": f"{BASE}/productcode/{code}?signature=<timestamp>",
        "ms": round((_t.perf_counter() - t0) * 1000), "cached": False, "_ts": _t.time(),
    }
    if status == "valid":
        # 不覆盖信息更全的 official_web 缓存（含 FINAL RESULTS 反译详情）
        existing = None
        if cpath.exists():
            try:
                existing = json.loads(cpath.read_text(encoding="utf-8"))
            except Exception:
                pass
        if not (existing and existing.get("source") == "official_web" and existing.get("status") == "valid"):
            cpath.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def main():
    args = sys.argv[1:]
    as_json = "--json" in args
    args = [a for a in args if a != "--json"]
    if "--code" in args:
        code = args[args.index("--code") + 1]
        st, data = product_code(code)
    elif "--name" in args:
        name = args[args.index("--name") + 1]
        st, data = search_name(name)
    else:
        print(__doc__)
        return
    if as_json:
        print(json.dumps({"http": st, "data": data}, ensure_ascii=False, indent=1))
    else:
        print("HTTP", st)
        print(json.dumps(data, ensure_ascii=False, indent=1)[:4000])


if __name__ == "__main__":
    main()
