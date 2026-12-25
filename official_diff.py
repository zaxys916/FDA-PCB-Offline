"""官方全表快照与变更比对（月度核对 / 新增停用码追踪）。

数据来自 official_cache/ 五张表（由 official_sync.py 通过官方 API GET 落盘）：
  industry / class / subclass / pic / product

用法：
  python official_diff.py --snapshot            # 把当前 official_cache 存为今天的快照
  python official_diff.py --snapshot --refresh  # 先重跑 official_sync 拉最新，再存快照
  python official_diff.py                       # 比较最近两个快照，输出变更报告
  python official_diff.py --base 2026-11-25 --new 2026-12-25
  python official_diff.py --list                # 列出已有快照

快照存于 official_snapshots/<YYYY-MM-DD>/，报告写入 official_diffs/diff_<base>_to_<new>.{md,json}。
两个目录均已加入 .gitignore（派生业务数据，不入库）。
"""
import argparse
import json
import shutil
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = HERE / "official_cache"
SNAP = HERE / "official_snapshots"
DIFF = HERE / "official_diffs"

# 表名 -> (中文名, 主键函数, 描述函数)
TABLES = {
    "industry": ("行业 Industry", lambda r: str(r["INDID"]), lambda r: r["INDDESC"]),
    "class": ("Class", lambda r: f"{r['INDID']}-{r['CLASSID']}", lambda r: r["CLASSDESC"]),
    "subclass": ("Subclass", lambda r: str(r["SUBCLASSID"]),
                 lambda r: f"{r['SUBCLASSCODE']} | {r['SUBCLASSDESC']}"),
    "pic": ("PIC", lambda r: str(r["PICID"]), lambda r: f"{r['PICCODE']} | {r['PICDESC']}"),
    # Product 用「三段组合 | 品名」作键：官方表存在同描述不同 PRODID 的重复行，按计数比对
    "product": ("Product", lambda r: f"{r['INDID']}{r['CLASSCODE']}-{r['GROUPCODE']} | {r['PRODDESC']}",
                lambda r: r["PRODDESC"]),
}


def load_table(path):
    d = json.loads(path.read_text(encoding="utf-8"))
    recs = d.get("records")
    if not recs and d.get("DATA") and d.get("COLUMNS"):
        recs = [dict(zip(d["COLUMNS"], row)) for row in d["DATA"]]
    return d, recs or []


def list_snapshots():
    if not SNAP.exists():
        return []
    return sorted([p.name for p in SNAP.iterdir() if p.is_dir()])


def do_snapshot(day=None, refresh=False):
    if refresh:
        print("== 先刷新 official_cache（official_sync.py）==", flush=True)
        subprocess.run([sys.executable, str(HERE / "official_sync.py")], cwd=str(HERE), check=True)
    day = day or datetime.now().strftime("%Y-%m-%d")
    dst = SNAP / day
    dst.mkdir(parents=True, exist_ok=True)
    meta = {"date": day, "created_at": datetime.now().isoformat(timespec="seconds"), "tables": {}}
    for name in TABLES:
        src = CACHE / f"{name}.json"
        if not src.exists():
            raise SystemExit(f"缺少 {src}，请先运行 python official_sync.py")
        d, recs = load_table(src)
        shutil.copyfile(src, dst / f"{name}.json")
        meta["tables"][name] = {"rows": len(recs), "fetched_at": d.get("_fetched_at")}
        print(f"  [{name}] {len(recs)} 行 <- fetched_at {d.get('_fetched_at')}")
    (dst / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"快照已保存：{dst}")
    return day


def diff_tables(base_dir, new_dir):
    out = {}
    for name, (label, keyfn, descfn) in TABLES.items():
        bd, brecs = load_table(base_dir / f"{name}.json")
        nd, nrecs = load_table(new_dir / f"{name}.json")
        bmap = {keyfn(r): descfn(r) for r in brecs}
        nmap = {keyfn(r): descfn(r) for r in nrecs}
        bcnt, ncnt = Counter(keyfn(r) for r in brecs), Counter(keyfn(r) for r in nrecs)
        added, removed, changed = [], [], []
        for k in sorted(set(ncnt) | set(bcnt)):
            delta = ncnt[k] - bcnt[k]
            if delta > 0:
                added.append({"key": k, "desc": nmap[k], "count": delta})
            elif delta < 0:
                removed.append({"key": k, "desc": bmap[k], "count": -delta})
        for k in sorted(set(bmap) & set(nmap)):
            if bmap[k] != nmap[k]:
                changed.append({"key": k, "old": bmap[k], "new": nmap[k]})
        out[name] = {
            "label": label,
            "base_rows": len(brecs), "new_rows": len(nrecs),
            "base_fetched_at": bd.get("_fetched_at"), "new_fetched_at": nd.get("_fetched_at"),
            "added": added, "removed": removed, "changed": changed,
        }
    return out


def render_md(base, new, result):
    lines = [f"# 官方全表变更报告：{base} → {new}", ""]
    lines.append(f"- 生成时间：{datetime.now().isoformat(timespec='seconds')}")
    lines.append(f"- 基线快照：`official_snapshots/{base}`；新快照：`official_snapshots/{new}`")
    lines.append("")
    lines.append("| 表 | 基线行数 | 新行数 | 新增 | 删除 | 描述变更 |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    for name in TABLES:
        r = result[name]
        lines.append(f"| {r['label']} (`{name}`) | {r['base_rows']} | {r['new_rows']} | "
                     f"{len(r['added'])} | {len(r['removed'])} | {len(r['changed'])} |")
    lines.append("")
    total = 0
    for name in TABLES:
        r = result[name]
        n = len(r["added"]) + len(r["removed"]) + len(r["changed"])
        total += n
        if not n:
            continue
        lines.append(f"## {r['label']} 变更（{n}）")
        def _cnt(x):
            return f" ×{x['count']}" if x.get("count", 1) > 1 else ""
        def _fmt(x):
            extra = "" if x["desc"] in x["key"] else f" — {x['desc']}"
            return f"- `{x['key']}`{_cnt(x)}{extra}"
        if r["added"]:
            lines.append(f"### 新增（{len(r['added'])} 项 / {sum(x['count'] for x in r['added'])} 行）")
            lines += [_fmt(x) for x in r["added"]]
            lines.append("")
        if r["removed"]:
            lines.append(f"### 删除 / 停用（{len(r['removed'])} 项 / {sum(x['count'] for x in r['removed'])} 行）")
            lines += [_fmt(x) for x in r["removed"]]
            lines.append("")
        if r["changed"]:
            lines.append(f"### 描述变更（{len(r['changed'])}）")
            lines += [f"- `{x['key']}`：{x['old']} → {x['new']}" for x in r["changed"]]
            lines.append("")
    if total == 0:
        lines.append("本次比对未发现任何新增、删除或描述变更。")
    return "\n".join(lines) + "\n"


def do_diff(base=None, new=None):
    snaps = list_snapshots()
    if base and new:
        pass
    elif len(snaps) >= 2:
        base, new = snaps[-2], snaps[-1]
    else:
        raise SystemExit("至少需要两个快照才能比对。先运行：python official_diff.py --snapshot")
    for d in (base, new):
        if not (SNAP / d).is_dir():
            raise SystemExit(f"找不到快照：{SNAP / d}")
    result = diff_tables(SNAP / base, SNAP / new)
    DIFF.mkdir(exist_ok=True)
    md_path = DIFF / f"diff_{base}_to_{new}.md"
    js_path = DIFF / f"diff_{base}_to_{new}.json"
    md = render_md(base, new, result)
    md_path.write_text(md, encoding="utf-8")
    js_path.write_text(json.dumps({"base": base, "new": new, "generated_at": datetime.now().isoformat(timespec="seconds"),
                                   "tables": result}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(md)
    print(f"报告已写入：{md_path}")
    return result


def main():
    ap = argparse.ArgumentParser(description="FDA 官方全表快照与变更比对")
    ap.add_argument("--snapshot", action="store_true", help="把当前 official_cache 存为快照")
    ap.add_argument("--refresh", action="store_true", help="快照前先重跑 official_sync 拉最新")
    ap.add_argument("--date", help="快照日期（默认今天 YYYY-MM-DD）")
    ap.add_argument("--base", help="基线快照日期")
    ap.add_argument("--new", help="新快照日期")
    ap.add_argument("--list", action="store_true", help="列出已有快照")
    args = ap.parse_args()
    if args.list:
        snaps = list_snapshots()
        print("\n".join(snaps) if snaps else "（暂无快照）")
        return
    if args.snapshot:
        do_snapshot(args.date, args.refresh)
        return
    do_diff(args.base, args.new)


if __name__ == "__main__":
    main()
