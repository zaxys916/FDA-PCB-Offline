"""把官方 GET /product/ 全表中本地 parsed.json 缺失的组合/别名并入本地库。

用法：
  python patch_official.py [--dry-run]         # 并入缺失组合（首轮 13 条）
  python patch_official.py --aliases [--dry-run]  # 并入同组合下的官方英文别名（127 条，排除 54 行业）
随后需重跑 build.py（重建向量库）与 patch.py（重建 FTS/cases）。
"""
import json
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PARSED = HERE / "parsed.json"
OFFICIAL = HERE / "official_cache" / "product.json"

ZH = {
    ("20", "D", "99"): "浆果汁及其浓缩汁（未另分类）",
    ("21", "S", "32"): "木苹果（新鲜亚热带/热带水果）",
    ("21", "V", "32"): "木苹果汁、奶、奶油、饮料及蜜露",
    ("21", "W", "32"): "木苹果浇头或糖浆",
    ("21", "X", "32"): "木苹果果肉",
    ("25", "E", "15"): "热带混合蔬菜",
    ("25", "F", "15"): "热带混合蔬菜（干制或泥状）",
    ("25", "G", "15"): "热带混合蔬菜汁或饮料",
    ("25", "H", "15"): "热带混合蔬菜（带酱）",
    ("25", "I", "15"): "热带混合蔬菜（微菜）",
    ("25", "T", "23"): "芋头/槟榔芋（微菜）",
    ("28", "G", "18"): "南瓜派混合香辛料液（无盐）",
    ("31", "E", "01"): "菊苣根粉（咖啡代用品）",
}


def norm(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def main():
    dry = "--dry-run" in sys.argv
    aliases = "--aliases" in sys.argv
    parsed = json.loads(PARSED.read_text(encoding="utf-8"))
    prods = parsed["products"]
    official = json.loads(OFFICIAL.read_text(encoding="utf-8"))["records"]
    li = {p["industry"] for p in prods}
    lk = {(p["industry"], p["class_product"][0], p["class_product"][-2:]) for p in prods}
    existing = {(p["industry"], p["class_product"][0], p["class_product"][-2:], norm(p["product_en"])) for p in prods}
    by_ind = {}
    for p in prods:
        by_ind.setdefault(p["industry"], p)
    add = []
    seen = set()
    for r in official:
        ind, cls, grp = r["INDID"], r["CLASSCODE"], r["GROUPCODE"]
        if ind not in li:
            continue
        key4 = (ind, cls, grp, norm(r["PRODDESC"]))
        if key4 in existing:
            continue
        if aliases:
            # 54 行业为药品/膳食补充剂专用清单，措辞差异大，不并入以免污染食品检索
            if ind == "54" or (ind, cls, grp) not in lk:
                continue
            if key4 in seen:
                continue
            seen.add(key4)
        else:
            if (ind, cls, grp) in lk or (ind, cls, grp) in seen:
                continue
            seen.add((ind, cls, grp))
        base = by_ind[ind]
        add.append({
            "industry": ind,
            "industry_name": base["industry_name"],
            "class_product": f"{cls}-{grp}",
            "product_en": r["PRODDESC"],
            "product_zh": ZH.get((ind, cls, grp), ""),
            "section": base["section"],
        })
    label = "官方官方别名" if aliases else "官方新增组合"
    print(f"{label}待并入 {len(add)} 条：")
    for a in add[:25]:
        print(f"  {a['industry']}-{a['class_product']} {a['product_en'][:95]} / {a['product_zh']}")
    if len(add) > 25:
        print(f"  ... 其余 {len(add)-25} 条")
    if dry or not add:
        return
    shutil.copy2(PARSED, HERE / "parsed.json.bak")
    prods.extend(add)
    PARSED.write_text(json.dumps(parsed, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"已写入 parsed.json：{len(prods)} 条（备份 parsed.json.bak），请运行 build.py 与 patch.py")


if __name__ == "__main__":
    main()
