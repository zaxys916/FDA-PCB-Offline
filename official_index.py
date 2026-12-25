#!/usr/bin/env python
"""官方 Product 全表倒排索引（SQLite FTS5）。

只做「全表排查」加速：把 official_snapshots/<日期>/product.json 建成一个本地
FTS5 倒排索引（official_index.sqlite），支持词/前缀/短语检索与同码多条检测。
本文件为独立工具，不参与、也不改变 query.py 的检索排序与判定逻辑。

用法：
    python official_index.py build                # 从最新快照重建索引
    python official_index.py build --date 2026-12-25
    python official_index.py search flax linseed  # 多词 AND，默认前缀匹配
    python official_index.py search flax --any    # 任一词命中（OR）
    python official_index.py search "flax oil" --phrase   # 连续短语
    python official_index.py search ala --exact   # 整词匹配（不展开前缀）
    python official_index.py search flax --count  # 只输出命中条数
    python official_index.py dups                 # 同 INDID-CLASS-GROUP 多条
    python official_index.py dups 54              # 只看某行业
    python official_index.py stats                # 索引概况
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SNAP_ROOT = HERE / "official_snapshots"
DB_PATH = HERE / "official_index.sqlite"


# ---------------- build ----------------
def latest_snapshot() -> Path | None:
    if not SNAP_ROOT.exists():
        return None
    dates = sorted(p.name for p in SNAP_ROOT.iterdir() if (p / "product.json").exists())
    return (SNAP_ROOT / dates[-1]) if dates else None


def build(date: str | None = None, db_path: Path = DB_PATH) -> dict:
    snap = (SNAP_ROOT / date) if date else latest_snapshot()
    if snap is None or not (snap / "product.json").exists():
        raise SystemExit("找不到快照：official_snapshots/<日期>/product.json，请先 python official_diff.py --snapshot")
    recs = json.loads((snap / "product.json").read_text(encoding="utf-8"))["records"]

    tmp = Path(str(db_path) + ".tmp")
    if tmp.exists():
        tmp.unlink()
    con = sqlite3.connect(tmp)
    con.executescript(
        """
        PRAGMA journal_mode=OFF;
        PRAGMA synchronous=OFF;
        CREATE TABLE products(
            rowid    INTEGER PRIMARY KEY,
            indid    TEXT NOT NULL,
            classcode TEXT NOT NULL,
            groupcode TEXT NOT NULL,
            prodid   TEXT,
            proddesc TEXT
        );
        CREATE VIRTUAL TABLE fts USING fts5(
            proddesc,
            content='products', content_rowid='rowid',
            tokenize="unicode61 remove_diacritics 2"
        );
        CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
        """
    )
    t0 = time.perf_counter()
    con.executemany(
        "INSERT INTO products(rowid, indid, classcode, groupcode, prodid, proddesc) VALUES (?,?,?,?,?,?)",
        [
            (
                i + 1,
                str(r.get("INDID", "")).strip(),
                str(r.get("CLASSCODE", "")).strip(),
                str(r.get("GROUPCODE", "")).strip(),
                str(r.get("PRODID", "")).strip(),
                (r.get("PRODDESC") or "").strip(),
            )
            for i, r in enumerate(recs)
        ],
    )
    con.execute("INSERT INTO fts(fts) VALUES('rebuild')")
    meta = {
        "snapshot": snap.name,
        "rows": str(len(recs)),
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "engine": "sqlite-FTS5-unicode61",
    }
    con.executemany("INSERT INTO meta(k, v) VALUES (?, ?)", list(meta.items()))
    con.commit()
    con.close()
    if db_path.exists():
        db_path.unlink()
    os.replace(tmp, db_path)
    meta["seconds"] = round(time.perf_counter() - t0, 2)
    meta["db_mb"] = round(db_path.stat().st_size / 1024 / 1024, 1)
    return meta


# ---------------- search ----------------
def _fts_expr(q: str, any_: bool = False, exact: bool = False, phrase: bool = False) -> str:
    """把用户输入转成 FTS5 查询串。词内引号去掉，默认对每个词做前缀匹配。"""
    q = (q or "").replace('"', " ").strip()
    if not q:
        return ""
    if phrase:
        toks = q.split()
        return '"' + " ".join(toks) + '"'
    toks = [t for t in re.split(r"\s+", q) if t]
    parts = []
    for t in toks:
        parts.append(f'"{t}"' if exact else f'"{t}"*')
    return (" OR " if any_ else " AND ").join(parts)


def connect(db_path: Path = DB_PATH, readonly: bool = True) -> sqlite3.Connection:
    if not db_path.exists():
        raise SystemExit("索引不存在，请先运行：python official_index.py build")
    if readonly:
        return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    return sqlite3.connect(db_path)


def search(q: str, *, any_: bool = False, exact: bool = False, phrase: bool = False,
           limit: int | None = 100, indid: str | None = None,
           db_path: Path = DB_PATH) -> list[dict]:
    expr = _fts_expr(q, any_=any_, exact=exact, phrase=phrase)
    if not expr:
        return []
    sql = (
        "SELECT p.indid, p.classcode, p.groupcode, p.prodid, p.proddesc "
        "FROM fts JOIN products p ON p.rowid = fts.rowid WHERE fts MATCH ?"
    )
    args: list = [expr]
    if indid:
        sql += " AND p.indid = ?"
        args.append(str(indid))
    sql += " ORDER BY p.indid, p.classcode, p.groupcode, p.prodid, p.proddesc"
    if limit:
        sql += " LIMIT ?"
        args.append(int(limit))
    con = connect(db_path)
    try:
        rows = con.execute(sql, args).fetchall()
    finally:
        con.close()
    return [
        {"industry": r[0], "code": f"{r[0]}{r[1]}-{r[2]}", "prodid": r[3], "desc": r[4],
         "full7": f"{r[0]}{r[1]}?-?{r[2]}"}
        for r in rows
    ]


def count(q: str, **kw) -> int:
    kw["limit"] = None
    return len(search(q, **kw))


def dups(indid: str | None = None, db_path: Path = DB_PATH) -> list[dict]:
    """同一 INDID-CLASS-GROUP 下有多条 PRODID/PRODDESC 的组（7 位码无法区分，反译易歧义）。"""
    sql = (
        "SELECT indid, classcode, groupcode, COUNT(*) c, "
        "GROUP_CONCAT(prodid || ' | ' || proddesc, ' ⏎ ') "
        "FROM products {where} GROUP BY indid, classcode, groupcode "
        "HAVING c > 1 ORDER BY indid, classcode, groupcode"
    )
    args: list = []
    where = ""
    if indid:
        where = "WHERE indid = ?"
        args.append(str(indid))
    con = connect(db_path)
    try:
        rows = con.execute(sql.format(where=where), args).fetchall()
    finally:
        con.close()
    return [
        {"code": f"{r[0]}{r[1]}-{r[2]}", "industry": r[0], "n": r[3], "rows": r[4].split(" ⏎ ")}
        for r in rows
    ]


def stats(db_path: Path = DB_PATH) -> dict:
    con = connect(db_path)
    try:
        meta = dict(con.execute("SELECT k, v FROM meta").fetchall())
        rows = con.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        groups = con.execute(
            "SELECT COUNT(*) FROM (SELECT 1 FROM products GROUP BY indid, classcode, groupcode)"
        ).fetchone()[0]
        dup_groups = con.execute(
            "SELECT COUNT(*) FROM (SELECT 1 FROM products GROUP BY indid, classcode, groupcode HAVING COUNT(*) > 1)"
        ).fetchone()[0]
    finally:
        con.close()
    meta.update(
        rows=rows,
        groups=groups,
        dup_groups=dup_groups,
        db_mb=round(db_path.stat().st_size / 1024 / 1024, 1) if db_path.exists() else None,
    )
    return meta


# ---------------- CLI ----------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="官方 Product 全表倒排索引（FTS5，独立工具，不改判定逻辑）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="从官方快照重建索引")
    b.add_argument("--date", help="快照日期目录名，默认取最新")

    s = sub.add_parser("search", help="全表检索")
    s.add_argument("words", nargs="+", help="检索词（多个词默认 AND）")
    s.add_argument("--any", action="store_true", help="任一词命中即返回（OR）")
    s.add_argument("--exact", action="store_true", help="整词匹配，不展开前缀")
    s.add_argument("--phrase", action="store_true", help="按连续短语匹配")
    s.add_argument("--indid", help="限定行业，如 26 / 54")
    s.add_argument("--limit", type=int, default=100, help="最多输出条数，0 表示不限")
    s.add_argument("--count", action="store_true", help="只输出命中条数")
    s.add_argument("--json", action="store_true", help="输出 JSON")

    d = sub.add_parser("dups", help="同码多条（反译歧义）检测")
    d.add_argument("indid", nargs="?", help="限定行业，如 54")
    d.add_argument("--limit", type=int, default=0)

    sub.add_parser("stats", help="索引概况")

    a = ap.parse_args(argv)

    if a.cmd == "build":
        m = build(a.date)
        print(f"索引建立完成：{DB_PATH.name}  快照={m['snapshot']}  行数={m['rows']}  "
              f"耗时={m['seconds']}s  大小={m['db_mb']}MB")
        return 0

    if a.cmd == "search":
        q = " ".join(a.words)
        t0 = time.perf_counter()
        res = search(q, any_=a.any, exact=a.exact, phrase=a.phrase,
                     limit=(None if a.limit == 0 else a.limit), indid=a.indid)
        ms = (time.perf_counter() - t0) * 1000
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if a.count:
            print(f"{len(res)} 条命中（{ms:.1f} ms）")
            return 0
        print(f"命中 {len(res)} 条（{ms:.1f} ms）")
        for r in res:
            print(f"  {r['industry']} {r['code']} | {r['desc'][:110]}")
        return 0

    if a.cmd == "dups":
        rows = dups(a.indid)
        print(f"同码多条的组：{len(rows)}")
        for g in rows:
            print(f"  {g['code']}  ({g['n']} 条)")
            for line in g["rows"]:
                print(f"      {line[:150]}")
            if a.limit and rows.index(g) + 1 >= a.limit:
                break
        return 0

    if a.cmd == "stats":
        st = stats()
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    raise SystemExit(main())
