"""通过官方 REST API 的 GET 端点落盘产品全表与四张规则表（绕开被 Akamai 拦的 POST）。

端点（均需 Authorization-User / Authorization-Key 与唯一 signature）：
  /product/    产品全表（约 26,357 条）
  /industry/   行业清单
  /class/      Class 清单
  /subclass/   Subclass 清单
  /pic/        PIC 清单

用法：
  python official_sync.py            # 拉取并落盘到 official_cache/
  python official_sync.py --summary  # 只打印已落盘文件的核对摘要
"""
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import pcbapi

HERE = Path(__file__).resolve().parent
CACHE = HERE / "official_cache"
ENDPOINTS = {
    "product": "/product/",
    "industry": "/industry/",
    "class": "/class/",
    "subclass": "/subclass/",
    "pic": "/pic/",
}


def fetch(name, path, timeout=90):
    t0 = time.perf_counter()
    st, data = pcbapi.call(path, timeout=timeout, retries=1)
    ms = round((time.perf_counter() - t0) * 1000)
    if st != 200 or not isinstance(data, dict) or str(data.get("APIRETURNCODE")) != "400":
        raise RuntimeError(f"{name} 拉取失败: HTTP {st}, {str(data)[:300]}")
    result = data.get("RESULT", {})
    cols = result.get("COLUMNS", [])
    rows = result.get("DATA", [])
    # 转成 dict 列表便于后续使用，同时保留原始响应
    recs = [dict(zip(cols, r)) for r in rows] if cols else []
    payload = {
        "_fetched_at": datetime.now().isoformat(timespec="seconds"),
        "_endpoint": path,
        "_ms": ms,
        "APIRETURNCODE": data.get("APIRETURNCODE"),
        "MESSAGE": data.get("MESSAGE"),
        "RESULTCOUNT": data.get("RESULTCOUNT"),
        "COLUMNS": cols,
        "DATA": rows,
        "records": recs,
    }
    (CACHE / f"{name}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    print(f"[{name}] HTTP {st} | {len(rows)} 行 | {len(cols)} 列 | {ms}ms", flush=True)
    return payload


def summary():
    files = sorted(CACHE.glob("*.json"))
    if not files:
        print("official_cache 为空，请先运行 python official_sync.py")
        return
    for f in files:
        d = json.loads(f.read_text(encoding="utf-8"))
        cols = d.get("COLUMNS", [])
        rows = d.get("DATA", [])
        print(f"\n=== {f.name} ===")
        print(f"  拉取时间: {d.get('_fetched_at')} | 端点: {d.get('_endpoint')} | 耗时: {d.get('_ms')}ms")
        print(f"  RESULTCOUNT: {d.get('RESULTCOUNT')} | 实际行数: {len(rows)} | 列: {cols}")
        for r in rows[:3]:
            print("  样例:", r)


def main():
    CACHE.mkdir(exist_ok=True)
    if "--summary" in sys.argv:
        summary()
        return
    for name, path in ENDPOINTS.items():
        fetch(name, path)
        time.sleep(0.8)
    summary()


if __name__ == "__main__":
    main()
