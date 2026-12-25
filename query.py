import json, math, os, re, sys, time
from bisect import bisect_left, bisect_right
from pathlib import Path
import lancedb
import numpy as np
from fastembed import TextEmbedding

os.environ["HF_HUB_OFFLINE"] = "1"
HERE = Path(__file__).parent
DB_PATH = HERE / "fda_lancedb"
MODEL_DIR = HERE / "models" / "minilm"
MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
VERIFIED = {"37", "16", "21", "24", "25", "26", "28", "02", "31", "33",
            "04", "07", "09", "23", "27", "29"}
# 官方 Option 2 实测与通用 14 容器 / 17 PIC 表「不同」的行业：不得套用通用表
SPECIAL_RULES = {
    "45": "45 行业 Option 2 无 PIC 下拉（PIC 不适用），Subclass 标签与通用表不同（Flex Plastic - G 等）",
    "54": "54 行业 Subclass/PIC 为药品/膳食补充剂专用清单（如 Animal Food... - L/M/N/R、Active Pharm Ingred - S 等），与通用表完全不同",
}
# 食品品名默认降权：非食品成品行业（55 药品辅料/器械容器、70 动物饲料、02 谷物研磨淀粉）
# 未显式指定 industry 时生效，避免食品查询被辅料/饲料/研磨原料条目挤占前列；案例与中文别名不受影响。
FOOD_DEMOTE = {"55": 0.20, "70": 0.20, "02": 0.35}
PCB_URL = "https://www.accessdata.fda.gov/scripts/ora/pcb/index.cfm?action=main.pcb"

SUBCLASS = {
    "A": "Fabric 织物/布袋", "B": "Ceramic/Earthenware 陶瓷/陶器", "C": "Glass 玻璃",
    "D": "Laminated 层压复合材料", "E": "Metal 金属", "F": "Paper 纸",
    "G": "Plastic, Synth 塑料（软质/合成）", "H": "Nonflex Plastic 硬质塑料（瓶/罐/盒）",
    "J": "Wood 木", "M": "Multiple Cntr 多容器/组合包装",
    "V": "Vacuum or MAP 真空/气调及其他降氧包装", "W": "Wax 蜡",
    "X": "Oxygen Permeable Packaging 透氧包装", "Y": "Not Elsewhere Classified 其他",
}
PIC = {
    "B": "Raw, Fresh, Ambient 生鲜常温", "C": "Raw, Fresh, Refrigerated 生鲜冷藏",
    "D": "Raw - Fresh, Frozen 生鲜冷冻", "E": "Commercially Sterile 商业无菌",
    "F": "Aseptic Pack 无菌灌装", "H": "Ntrl/Artfcl Dried 干燥",
    "I": "Acidified 酸化", "N": "Heat Treated 热处理", "O": "Pasteurized 巴氏杀菌",
    "P": "Cultured/Cured 发酵/腌制熟成", "R": "Irradiated 辐照",
    "S": "Ultrapasteurized 超高温灭菌", "T": "Packaged Food (Not Commercially Sterile) 包装食品",
    "U": "Aseptic Lab Analysis Only 无菌-仅实验室分析（非食用）",
    "W": "LACF Lab Analysis Only 低酸罐头-仅实验室分析（非食用）",
    "X": "Acidified Lab Analysis Only 酸化-仅实验室分析（非食用）",
    "Y": "NEC 其他（未另列）",
}
SUBCLASS_53 = {
    "A": "Aerosol 气雾剂", "B": "Capsule 胶囊", "C": "Cream 霜",
    "D": "Liquid, Lotion 液体/乳液", "F": "Pads 贴片/棉片", "G": "Paste 膏/糊",
    "H": "Powder 粉", "I": "Roll On 滚珠",
    "J": "Simulated 仿真（人造指甲等）", "K": "Sticks 棒状/条状",
    "L": "Tablets 片剂", "Y": "Not Elsewhere Classified 其他",
}

_model = None
_db = None
_meta = None
_rules = None
_rules_mtime = None
_cases_lex = None
_cases_lex_mtime = None
_alias_idx = None
_alias_entries = None
_alias_postings = None
_alias_sorted = None
_alias_offsets = None
_alias_blob = ""
_alias_index = None
_alias_mtime = None
_WORD4 = re.compile(r"[a-z]{4,}")
_vec_store = None


def _vec_store_for(tbl):
    """products 向量矩阵常驻内存（numpy float32），替代每次查询对 13,814×384 的磁盘扫描。

    行字段与 LanceDB to_list() 的 products 行一致（去掉未使用的 vector/embed_text 等）。
    排序规则：平方 L2 距离，距离相同按表内行序（与 LanceDB 平局顺序实测一致）。
    """
    global _vec_store
    n = tbl.count_rows()
    if _vec_store is not None and _vec_store["n"] == n:
        return _vec_store
    arr = tbl.to_arrow()
    mat = np.stack(arr.column("vector").to_numpy(zero_copy_only=False)).astype(np.float32)
    norms = np.einsum("ij,ij->i", mat, mat)
    names = ("id", "industry", "industry_name", "class_product", "product_en", "product_zh")
    cols = [arr.column(k).to_pylist() for k in names]
    rows = [dict(zip(names, t)) for t in zip(*cols)]
    _vec_store = {"n": n, "mat": mat, "norms": norms, "rows": rows, "inds": np.asarray(cols[1], dtype=object)}
    return _vec_store


def _vec_search(tbl, qvec, industry, limit):
    store = _vec_store_for(tbl)
    qv = np.asarray(qvec, dtype=np.float32)
    d = store["norms"] + float(qv @ qv) - 2.0 * (store["mat"] @ qv)
    if industry:
        pos = np.nonzero(store["inds"] == industry)[0]
        order = pos[np.argsort(d[pos], kind="stable")[:limit]]
    else:
        order = np.argsort(d, kind="stable")[:limit]
    rows = store["rows"]
    return [{**rows[int(k)], "_distance": float(d[int(k)])} for k in order]


def _word_bounded_in(needle, hay):
    """等价于 re.search(r'(?<![a-z])' + re.escape(needle), hay)，纯字符串查找、避免逐条编译正则。"""
    if not needle:
        return False
    start = 0
    while True:
        i = hay.find(needle, start)
        if i < 0:
            return False
        if i == 0 or not ("a" <= hay[i - 1] <= "z"):
            return True
        start = i + 1

def load_industry_rules():
    """官方 Option 2 抓到的各行业合法 Subclass/PIC 选项（industry_rules.json），没有则返回 {}。"""
    global _rules, _rules_mtime
    p = HERE / "industry_rules.json"
    if not p.exists():
        return {}
    mt = p.stat().st_mtime
    if _rules is None or mt != _rules_mtime:
        try:
            _rules = json.loads(p.read_text(encoding="utf-8"))
            _rules_mtime = mt
        except Exception:
            return _rules or {}
    return _rules

def init_db():
    global _db
    if _db is None:
        _db = lancedb.connect(str(DB_PATH))

def init():
    global _model
    init_db()
    if _model is None:
        _model = TextEmbedding(model_name=MODEL_NAME, specific_model_path=str(MODEL_DIR))

def meta():
    global _meta
    if _meta is None:
        init_db()
        cols = _db.open_table("products").to_arrow().select(
            ["industry", "industry_name", "class_product", "product_en", "product_zh"]
        ).to_pylist()
        classes = {}
        cp = {}
        names = {}
        for r in cols:
            ind = r["industry"]
            classes.setdefault(ind, set()).add(r["class_product"][0])
            cp[(ind, r["class_product"])] = (r["product_en"], r["product_zh"])
            names[ind] = r["industry_name"]
        _meta = {"industries": sorted(classes), "classes": classes, "cp": cp, "names": names}
    return _meta

def rrf(rank_lists, k=60):
    scores = {}
    for lst in rank_lists:
        for rank, row in enumerate(lst, 1):
            scores[row["id"]] = scores.get(row["id"], 0.0) + 1.0 / (k + rank)
    return scores

def zh_bigrams(s):
    ch = re.findall(r"[\u4e00-\u9fff]", s or "")
    return " ".join("".join(ch[j:j+2]) for j in range(len(ch)-1))

def norm_text(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())

def load_cases_lex():
    """cases.json 的词面索引：英文词 + 中文二元组 + IDF，用于精确召回已核实案例。"""
    global _cases_lex, _cases_lex_mtime
    p = HERE / "cases.json"
    if not p.exists():
        return []
    mt = p.stat().st_mtime
    if _cases_lex is not None and mt == _cases_lex_mtime:
        return _cases_lex
    items = json.loads(p.read_text(encoding="utf-8"))
    docs, df = [], {}
    for c in items:
        # 只用品名与关键词参与词面匹配；note 常含对照/作废码，纳入会造成误召回
        text = " ".join(str(c.get(k) or "") for k in ("desc", "keywords"))
        en = set(re.findall(r"[a-z]{3,}", text.lower()))
        zh = set(zh_bigrams(text).split())
        docs.append({
            "code": c["code"].upper(), "desc": c["desc"], "note": c["note"],
            "en": en, "zh": zh,
            "zh_segs": set(re.findall(r"[\u4e00-\u9fff]{2,}", text)),
            "compact": re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", text.lower()),
        })
        for t in en:
            df[t] = df.get(t, 0) + 1
    n = max(len(docs), 1)
    for d in docs:
        d["idf"] = {t: max(0.35, math.log(n / (1 + v))) for t, v in df.items()}
    _cases_lex, _cases_lex_mtime = docs, mt
    return docs

def case_lexical_hits(query, topn=2):
    """按词面/IDF 与码号召回已核实案例，弥补向量对别名稀释的问题。"""
    q_en = set(re.findall(r"[a-z]{3,}", (query or "").lower()))
    q_zh = set(zh_bigrams(query).split())
    q_compact = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (query or "").lower())
    q_zh_phrase = (query or "").strip() if re.fullmatch(r"[\u4e00-\u9fff]{2,}", (query or "").strip()) else ""
    scored = []
    for d in load_cases_lex():
        en_hit = [t for t in q_en if t in d["en"]]
        zh_hit = [t for t in q_zh if t in d["zh"]]
        s = sum(d["idf"].get(t, 1.0) for t in en_hit) * 1.2 + len(zh_hit) * 0.6
        code = d["code"]
        short = (code[:3] + code[-2:]).lower()
        code_hit = code.replace("-", "") in q_compact or short in q_compact
        if code_hit:
            s += 20
        if len(q_compact) >= 8 and q_compact in d["compact"]:
            s += 6
        # 中文短语整段命中（如 泡椒 / 甜辣酱 / 方便面 / 速溶咖啡）：按整词段匹配，避免「芝麻」误配「芝麻油」
        zh_seg_hit = bool(q_zh_phrase) and q_zh_phrase in d["zh_segs"]
        if zh_seg_hit:
            s += 6.0 + 0.2 * min(len(q_zh_phrase), 8)
        en_cov = len(en_hit) / max(len(q_en), 1)
        zh_cov = len(zh_hit) / max(len(q_zh), 1)
        strong = (code_hit or zh_seg_hit or
                  (en_cov >= 0.6 and len(en_hit) >= 2) or
                  (zh_cov >= 0.5 and len(zh_hit) >= 2) or
                  (en_cov >= 0.5 and zh_cov >= 0.4))
        if strong and s >= 3.0:
            scored.append((s, d))
    # 得分相同优先较短的匹配文本（例：「速溶咖啡」优先 31AHS03 而非「脱咖啡因速溶咖啡」）
    scored.sort(key=lambda x: (-x[0], len(x[1]["desc"])))
    return [{"code": d["code"], "desc": d["desc"], "note": d["note"]} for _, d in scored[:topn]]

def load_official_alias_index():
    """官方 GET /product/ 全表别名索引（13,516 行 42 食品行业），按 mtime 缓存。

    载入时一次性建辅助结构（查询时不再遍历 2.4 万条）：
    - entries: (key, vals, 长词集)
    - postings: 长词 → 条目下标（词集覆盖用倒排相交）
    - sorted/offsets/blob: 排序键 + 共享大串（`q in key` 子串检索用 find + bisect）
    - index: key → 条目下标（还原原插入顺序，保证同分 tie-break 与旧逻辑一致）
    """
    global _alias_idx, _alias_entries, _alias_postings, _alias_sorted, _alias_offsets
    global _alias_blob, _alias_index, _alias_mtime
    p = HERE / "official_cache" / "product.json"
    if not p.exists():
        return {}
    mt = p.stat().st_mtime
    if _alias_idx is not None and mt == _alias_mtime:
        return _alias_idx
    idx = {}
    for r in json.loads(p.read_text(encoding="utf-8")).get("records", []):
        key = norm_text(r.get("PRODDESC"))
        if len(key) >= 4:
            idx.setdefault(key, []).append((r["INDID"], r["CLASSCODE"] + "-" + r["GROUPCODE"], r["PRODDESC"]))
    entries, postings = [], {}
    for i, (k, v) in enumerate(idx.items()):
        kw = frozenset(_WORD4.findall(k))
        entries.append((k, v, kw))
        for t in kw:
            postings.setdefault(t, []).append(i)
    order = sorted(range(len(entries)), key=lambda i: entries[i][0])
    sorted_keys = [entries[i][0] for i in order]
    offsets, pos = [], 0
    for k in sorted_keys:
        offsets.append(pos)
        pos += len(k) + 1
    _alias_entries, _alias_postings = entries, postings
    _alias_sorted, _alias_offsets = sorted_keys, offsets
    _alias_blob = "\x00".join(sorted_keys)
    _alias_index = {e[0]: i for i, e in enumerate(entries)}
    _alias_idx, _alias_mtime = idx, mt
    return idx

def official_alias_hits(query, topn=3):
    """官方英文品名/别名的精确或短语命中，直接给出三段码，避免向量排序稀释。

    收紧（2026-12-25）：
    - 短查询（如 cumin，<8 字符）不再在长描述里做子串命中，避免命中
      「Alino Criollo (... salt cumin ...)」这类把原料词写进描述的混合调味料；
    - 短语命中必须是整词边界、长度相近（key 不超出查询 20 字符或反过来）；
    - 词集覆盖要求候选描述的英文词只比查询多 ≤2 个，且 key 长度 ≤ 3×查询长+20，
      避免「CUMIN POWDER」靠词集覆盖命中长别名条目。
    """
    idx = load_official_alias_index()
    if not idx:
        return []
    q = norm_text(query)
    if len(q) < 4:
        return []
    hits = list(idx.get(q, []))
    entries = _alias_entries or []
    lq = len(q)
    if len(hits) < topn and lq <= 90:
        # 短语命中（优先级：0 官方名=查询+括号/破折号释义；1 查询短语出现在较短描述；
        #          2 查询里嵌有较长官方专名）。整词边界，避免原料词命中长配方描述。
        # 用三路候选代替全表遍历：前缀范围(bisect) / 共享大串 find / q 的子串查字典。
        idx_map = _alias_index
        sorted_keys = _alias_sorted or []
        cands = {}
        for pref in (q + " (", q + " -"):
            i = bisect_left(sorted_keys, pref)
            while i < len(sorted_keys) and sorted_keys[i].startswith(pref):
                cands[idx_map[sorted_keys[i]]] = 0
                i += 1
        if lq >= 8:
            max_key = lq + 50
            blob = _alias_blob
            offsets = _alias_offsets
            start = 0
            while True:
                pos = blob.find(q, start)
                if pos < 0:
                    break
                start = pos + 1
                si = bisect_right(offsets, pos) - 1
                key = sorted_keys[si]
                if pos + lq > offsets[si] + len(key) or key == q:
                    continue
                ei = idx_map[key]
                if ei in cands:
                    continue
                if len(key) <= max_key and _word_bounded_in(q, key):
                    cands[ei] = 1
            seen_sub = set()
            for i in range(0, lq - 7):
                for j in range(i + 8, lq + 1):
                    sub = q[i:j]
                    if sub == q or sub in seen_sub:
                        continue
                    seen_sub.add(sub)
                    ei = idx_map.get(sub)
                    if ei is None or ei in cands:
                        continue
                    if _word_bounded_in(sub, q):
                        cands[ei] = 2
        if cands:
            found = []
            for ei, prio in cands.items():
                lk = len(entries[ei][0])
                tie = (0, lk) if prio == 0 else ((1, lk) if prio == 1 else (2, -lk))
                found.append((tie, ei))
            found.sort(key=lambda x: (x[0], x[1]))
            seen = {(h[0], h[1], h[2]) for h in hits}
            for _, ei in found[:topn]:
                for v in entries[ei][1]:
                    if v not in seen:
                        hits.append(v); seen.add(v)
    if len(hits) < topn and lq <= 90:
        # 词集覆盖：查询中的长词全部出现在官方描述中，且候选描述只多 ≤2 个英文词
        qw = set(_WORD4.findall(q))
        if len(qw) >= 2:
            lists = [_alias_postings.get(t) for t in qw]
            if all(lists):
                cand = set(lists[0])
                for lst in lists[1:]:
                    cand &= set(lst)
                max_key = 3 * lq + 20
                cov = []
                for ei in sorted(cand):
                    key, vals, kw = entries[ei]
                    if len(key) > max_key:
                        continue
                    if qw <= kw and len(kw - qw) <= 2:
                        cov.append((len(qw) * 100 - len(key), ei))
                cov.sort(key=lambda x: (-x[0], x[1]))
                seen = {(h[0], h[1], h[2]) for h in hits}
                for _, ei in cov[:topn]:
                    for v in entries[ei][1]:
                        if v not in seen:
                            hits.append(v); seen.add(v)
    return hits[:topn]

def search(query, industry=None, topk=8, explain=False):
    t0 = time.perf_counter()
    init()
    tbl = _db.open_table("products")
    docs = _db.open_table("docs")
    qvec = [float(x) for x in next(iter(_model.embed([query])))]
    where = f"industry = '{industry}'" if industry else None

    def limit_builder(qb, n):
        if where:
            qb = qb.where(where)
        return qb.limit(n)

    # 1) exact vector (flat, no ANN index)：内存矩阵 BLAS 求距离（与 LanceDB 全量 L2 扫描结果一致）
    try:
        vec_hits = _vec_search(tbl, qvec, industry, 40)
    except Exception:
        vec_hits = limit_builder(tbl.search(qvec), 40).to_list()

    # 2) FTS: English tokens on product_en + Chinese bigrams on zh_tokens
    fts_hits = []
    en_words = re.findall(r"[A-Za-z]{2,}", query)
    if en_words:
        fts_q = " ".join(en_words[:12])
        try:
            fts_hits = limit_builder(tbl.search(fts_q, query_type="fts"), 40).to_list()
        except Exception:
            pass
    zh_q = zh_bigrams(query)
    if zh_q:
        try:
            fts_hits += limit_builder(tbl.search(zh_q, query_type="fts", fts_columns="zh_tokens"), 40).to_list()
        except Exception:
            pass

    # 3) Chinese / English substring on product names
    zh_parts = re.findall(r"[\u4e00-\u9fff]{2,}", query)
    # 中文报关品名常为「修饰语+品类」（如火鸡面=方便面），补充尾字品类词召回
    ZH_CATS = set("面米粉酱油茶糖盐肉汁饼饭菜果干粉条包奶酒醋汤粥品")
    tail_cat = zh_parts[0][-1] if zh_parts and zh_parts[0][-1] in ZH_CATS else None
    NOODLE_HINT = ("螺蛳", "螺丝", "酸辣", "河粉", "米线", "炒粉", "汤粉", "拌粉", "方便", "速食")
    SPICE_HINT = ("孜然", "枯茗", "安息茴香", "胡椒", "花椒", "辣椒", "五香", "咖喱", "姜黄", "肉桂", "桂皮", "八角", "丁香", "小茴香", "茴香", "十三香", "芥末", "香辛")
    noodle_mode = tail_cat == "粉" and any(h in (query or "") for h in NOODLE_HINT)
    spice_mode = tail_cat == "粉" and not noodle_mode and any(h in (query or "") for h in SPICE_HINT)
    # 英文 LIKE 需小写（LanceDB 的 LIKE 区分大小写，「CUMIN」匹配不到「Cumin, Ground...」）
    like_terms = list(zh_parts[:3]) + ([tail_cat] if tail_cat else []) + [w.lower() for w in en_words[:2]]
    like_hits = []
    for kw in like_terms:
        kw_esc = kw.replace("'", "''")
        cond = f"(product_zh LIKE '%{kw_esc}%' OR product_en LIKE '%{kw_esc}%')"
        # 单字「粉」在面制品/香辛料语境下分别只召回 04/28 行业，避免 02 行业谷物粉占满 40 条上限
        if noodle_mode and kw == tail_cat:
            cond = f"(industry = '04') AND {cond}"
        elif spice_mode and kw == tail_cat:
            cond = f"(industry = '28') AND {cond}"
        if where:
            cond = f"({where}) AND {cond}"
        try:
            like_hits.extend(tbl.search().where(cond).limit(40).to_list())
        except Exception:
            pass
    # deduplicate like_hits keeping first occurrence
    seen, dedup = set(), []
    for r in like_hits:
        if r["id"] not in seen:
            seen.add(r["id"]); dedup.append(r)
    like_hits = dedup

    # 4) exact normalized match boost
    norm = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", query.lower())
    exact_boost = {}
    for r in vec_hits + fts_hits + like_hits:
        for field in ("product_en", "product_zh"):
            if norm == re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (r[field] or "").lower()):
                exact_boost[r["id"]] = 10.0
    if tail_cat:
        # 中文「粉」歧义：螺蛳粉/酸辣粉/米线等为条状米面制品（04 行业），
        # 不能把 02 行业谷物研磨粉（Rice Flour / Corn Meal）加权到前面
        if noodle_mode:
            for r in like_hits:
                if r["industry"] == "04":
                    exact_boost[r["id"]] = exact_boost.get(r["id"], 0.0) + 3.0
        elif spice_mode:
            for r in like_hits:
                if r["industry"] == "28":
                    exact_boost[r["id"]] = exact_boost.get(r["id"], 0.0) + 3.0
        else:
            # 只加权「真实面/粉/茶等品类结尾」的条目，排除「面粉/面筋」等派生词
            excl = r"(?![粉筋包浆皮])" if tail_cat == "面" else ""
            cat_pat = re.compile(r"[\u4e00-\u9fff]{0,3}" + tail_cat + excl)
            for r in like_hits:
                if cat_pat.search(r["product_zh"] or ""):
                    exact_boost[r["id"]] = exact_boost.get(r["id"], 0.0) + 3.0

    scores = rrf([vec_hits, fts_hits, like_hits])
    for k, v in exact_boost.items():
        scores[k] = scores.get(k, 0.0) + v
    by_id = {r["id"]: r for r in vec_hits + fts_hits + like_hits}

    # 5) 品名别名/通名命中（中文 zh_aliases.json + 英文 en_aliases.json）：注入前列
    #    中文键按去标点紧凑串包含匹配；英文键按规范化后的整词短语匹配（避免 tom 命中 tomato）
    #    多个键同时命中时「最长键胜出」（不再首个命中即 break），避免 tilapia 之类宽泛键压过 wild/breaded/smoked 具体形态键
    m = meta()
    qz = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (query or "").lower())
    qn = " " + re.sub(r"[^a-z0-9]+", " ", (query or "").lower()).strip() + " "
    alias_best, alias_best_len = None, -1
    for fname, src_tag in (("zh_aliases.json", "zh_alias"), ("en_aliases.json", "en_alias")):
        za = HERE / fname
        if not za.exists():
            continue
        for name, item in json.loads(za.read_text(encoding="utf-8")).items():
            key = str(name).strip()
            if not key:
                continue
            if re.search(r"[\u4e00-\u9fff]", key):
                kk = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", key.lower())
                hit = bool(kk) and kk in qz
                klen = len(kk)
            else:
                kn = re.sub(r"[^a-z0-9]+", " ", key.lower()).strip()
                hit = bool(kn) and f" {kn} " in qn
                klen = len(kn)
            if not hit:
                continue
            ind_z, cp_z = item["industry"], item["class_product"]
            if industry and ind_z != industry:
                continue
            # 最长键胜出；等长保留先扫到的（zh 优先）
            if klen > alias_best_len:
                alias_best_len = klen
                alias_best = (name, item, ind_z, cp_z, src_tag)
    if alias_best:
        name, item, ind_z, cp_z, src_tag = alias_best
        rid = -100 - len(scores)
        show_en = item.get("product_en") or m["cp"].get((ind_z, cp_z), ("", ""))[0]
        show_zh = item.get("product_zh") or m["cp"].get((ind_z, cp_z), ("", ""))[1]
        by_id[rid] = {
            "id": rid, "industry": ind_z, "industry_name": m["names"].get(ind_z, ind_z),
            "class_product": cp_z, "product_en": show_en, "product_zh": show_zh,
            "_alias_src": src_tag, "_alias_name": name, "_alias_note": item.get("note", ""),
        }
        scores[rid] = 11.0
    alias_hits = official_alias_hits(query, topn=10 if industry else 3)
    if industry:
        alias_hits = [h for h in alias_hits if h[0] == industry][:3]
    for j, (ind, cp, desc) in enumerate(alias_hits):
        rid = -1 - j
        if rid in by_id:
            continue
        by_id[rid] = {
            "id": rid, "industry": ind, "industry_name": m["names"].get(ind, ind),
            "class_product": cp, "product_en": desc, "product_zh": "",
        }
        scores[rid] = 10.0 - j * 0.2

    # 食品品名默认降权非食品成品行业（55 药品辅料 / 70 动物饲料 / 02 谷物研磨淀粉）；
    # 显式指定 industry 时不降权，避免影响定向查询。案例与中文别名在下一步注入，不参与降权。
    if not industry:
        for rid, sc in list(scores.items()):
            ind_r = by_id[rid]["industry"]
            if ind_r in FOOD_DEMOTE:
                scores[rid] = sc * FOOD_DEMOTE[ind_r]

    # 6) 案例：词面/IDF 优先召回，向量相似度兜底，两者按 code 去重；命中后注入第 1 条
    case_hits = case_lexical_hits(query, topn=2)
    seen_codes = {c["code"].upper() for c in case_hits}
    try:
        vec_cases = _db.open_table("cases").search(qvec).limit(2).to_list()
        if vec_cases:
            d0, d1 = vec_cases[0]["_distance"], (vec_cases[1]["_distance"] if len(vec_cases) > 1 else 999)
            # 向量兜底须显著近且优于次名，并至少有一个词面重合，防止「火鸡面」误召「拌面酱」
            q_en_v = set(re.findall(r"[a-z]{3,}", (query or "").lower()))
            q_zh_v = set(zh_bigrams(query).split())
            if d0 < 12 and d0 < 0.8 * d1:
                for c in vec_cases[:1]:
                    ct = " ".join(str(c.get(k) or "") for k in ("desc", "keywords"))
                    overlap = bool(q_en_v & set(re.findall(r"[a-z]{3,}", ct.lower()))) or bool(q_zh_v & set(zh_bigrams(ct).split()))
                    if overlap and c["code"].upper() not in seen_codes:
                        case_hits.append({"code": c["code"], "desc": c["desc"], "note": c["note"]})
                        seen_codes.add(c["code"].upper())
    except Exception:
        pass
    case_hits = case_hits[:2]
    for j, c in enumerate(case_hits):
        code_c = str(c.get("code") or "").strip().upper()
        mc = re.match(r"^(\d{2})([A-Z])", code_c)
        mp = re.search(r"(\d{2})$", code_c)
        if not mc or not mp:
            continue
        ind_c, cls_c, prod_c = mc.group(1), mc.group(2), mp.group(1)
        if industry and ind_c != industry:
            continue
        cp_c = f"{cls_c}-{prod_c}"
        desc_c = str(c.get("desc") or "")
        # 展示用：取案例自顾名本身（英文段 / 首段中文），不取 meta 中同组合的任意别名行
        en_c = re.split(r"[\u4e00-\u9fff]", desc_c)[0].strip(" （(") or desc_c
        mz = re.search(r"[\u4e00-\u9fff][^（(；;]*", desc_c)
        zh_c = mz.group(0).strip() if mz else ""
        rid = -5000 - j
        by_id[rid] = {
            "id": rid, "industry": ind_c, "industry_name": m["names"].get(ind_c, ind_c),
            "class_product": cp_c, "product_en": en_c, "product_zh": zh_c,
            "_case": c,
        }
        scores[rid] = 50.0 - j * 0.5

    # 每个三段码只保留得分最高的一条（案例与官方别名精确命中优先），并去除标点差异造成的重名
    dedup, seen_cp, seen_name = [], set(), set()
    for i in sorted(scores, key=lambda x: -scores[x]):
        r = by_id[i]
        cp_key = (r["industry"], r["class_product"])
        name_key = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (r["product_en"] or "").lower())
        if cp_key in seen_cp or name_key in seen_name:
            continue
        seen_cp.add(cp_key)
        seen_name.add(name_key)
        dedup.append(r)
        if len(dedup) >= topk:
            break
    ranked = dedup
    dt = time.perf_counter() - t0

    doc_hits = docs.search(qvec).limit(2).to_list() if explain else []
    return ranked, dt, scores, doc_hits, case_hits

def show(ranked, dt, scores, doc_hits=None, query="", case_hits=None):
    print(f"query: {query}  |  {dt*1000:.1f} ms")
    if case_hits:
        print("  --- 已核实案例（最相关） ---")
        for c in case_hits:
            print(f"   * {c['code']}  {c['desc'][:70]}  [{c['note'][:110]}]")
    for r in ranked:
        ind, cp = r["industry"], r["class_product"]
        cls, prod = cp.split("-")
        if ind == "53":
            hint = f"  => 推导 53{cls}?-{prod}（Subclass=形态，PIC 无选项用 '-'）"
        elif ind in VERIFIED:
            hint = f"  => 推导 {ind}{cls}?-?{prod}（Subclass/PIC 已核实，按实物选）"
        else:
            hint = f"  => 推导 {ind}{cls}?-?{prod}（该行业 Subclass/PIC 待逐项核实）"
        print(f"  [{scores[r['id']]:.4f}] {cp}  {r['product_en']} / {r['product_zh']}  — 行业 {ind} {r['industry_name'][:30]}{hint}")
    if doc_hits:
        print("  --- 相关规则条款 ---")
        for d in doc_hits:
            print(f"   * {d['heading'][:70]}: {d['text'][:120].replace(chr(10),' ')}")

def result_dict(rank, r, scores):
    ind, cp = r["industry"], r["class_product"]
    cls, prod = cp.split("-")
    if ind == "53":
        derived, state = f"53{cls}?-{prod}", "53-form"
    elif ind in VERIFIED:
        derived, state = f"{ind}{cls}?-?{prod}", "verified"
    else:
        derived, state = f"{ind}{cls}?-?{prod}", "unverified"
    res = {
        "rank": rank, "score": round(scores[r["id"]], 4),
        "industry": ind, "industry_name": r["industry_name"],
        "class": cls, "product": prod, "class_product": cp,
        "product_en": r["product_en"], "product_zh": r["product_zh"],
        "derived": derived, "subclass_pic_state": state,
    }
    if r.get("_case"):
        c = r["_case"]
        code_c = str(c.get("code") or "").strip().upper()
        res["source"] = "case"
        res["case_code"] = code_c
        res["case_desc"] = c.get("desc", "")
        res["case_note"] = c.get("note", "")
        if re.fullmatch(r"\d{2}[A-Z0-9-]{3}\d{2}", code_c):
            # 完整 7 位码（含 53 形态码如 53GK-05）：已验证案例，直接作为推导码置顶
            res["derived"] = code_c
            res["subclass_pic_state"] = "verified_case"
        else:
            res["subclass_pic_state"] = "case_ref"
        if ind == "17" and cls in "HIJKLN":
            res["subclass_pic_state"] = "deprecated_17"
            res["warning"] = "17 行业现行 PCB 无此 Class（官方 GET /product/ 与 /productcode/ 实测无效），本地为历史表条目，勿用"
        return res
    if r["id"] < -99:
        res["source"] = r.get("_alias_src") or "zh_alias"
        if r.get("_alias_note"):
            res["note"] = r["_alias_note"]
    elif r["id"] < 0:
        res["source"] = "official_alias"
    if ind == "17" and cls in "HIJKLN":
        res["subclass_pic_state"] = "deprecated_17"
        res["warning"] = "17 行业现行 PCB 无此 Class（官方 GET /product/ 与 /productcode/ 实测无效），本地为历史表条目，勿用"
    return res

def json_result(query, ranked, dt, scores, doc_hits, case_hits):
    return {
        "query": query, "ms": round(dt * 1000, 1), "count": len(ranked),
        "results": [result_dict(i, r, scores) for i, r in enumerate(ranked, 1)],
        "cases": [{"code": c["code"], "desc": c["desc"], "note": c["note"]} for c in (case_hits or [])],
        "docs": [{"heading": d["heading"], "text": d["text"]} for d in (doc_hits or [])],
        "source": "local: FDA.docx parsed.json + official_cache aliases + LanceDB + fastembed MiniLM",
        "official_verify_required": True,
    }

def verify_code(code):
    """本地预检完整 7 位码。只校验本地可判定的段；官方有效性仍须 Option 4 Verify。"""
    code = (code or "").strip().upper().replace(" ", "")
    out = {
        "code": code, "local_check": "pass", "issues": [], "segments": {},
        "case": None, "official_verify_required": True,
        "verify_url": PCB_URL,
        "verify_steps": [
            "打开 PCB 首页选 Option 4 Verify a Product Code",
            "按 行业/Class/Subclass/PIC/Product 五段填入完整 7 位码",
            "读取 FINAL RESULTS 反译文本，逐段比对发票品名、包装、加工状态",
            "五段全对才记入速查表；查无此码/报无效即重新 Option 3 定码，禁止沿用",
        ],
        "limit": "本地只有 Industry+Class+Product 三段全量与通用 Subclass/PIC 对照表，"
                 "不含官方完整 7 位码现行有效性清单、别名反译文本与 FDA 新增/停用码；"
                 "本地 pass 仅代表拼码无明显错误，不能替代首票 Option 4 Verify。",
    }
    if not re.fullmatch(r"[0-9A-Z-]{7}", code) or len(code) != 7:
        out["issues"].append("格式错误：必须为 7 位（数字/大写字母/连字符）")
        out["local_check"] = "fail"
        return out
    ind, cls, sub, pic, prod = code[:2], code[2], code[3], code[4], code[5:7]
    m = meta()
    cp = f"{cls}-{prod}"
    out["segments"] = {
        "industry": ind, "class": cls, "subclass": sub, "pic": pic, "product": prod,
        "industry_name": m["names"].get(ind),
        "class_product": cp,
        "product_en": m["cp"].get((ind, cp), (None, None))[0],
        "product_zh": m["cp"].get((ind, cp), (None, None))[1],
        "subclass_en": (SUBCLASS_53 if ind == "53" else SUBCLASS).get(sub),
        "pic_en": ("无 PIC（化妆品/医疗器械用 -）" if pic == "-" else PIC.get(pic)),
    }
    if ind not in m["industries"]:
        out["issues"].append(f"第1-2位行业 {ind} 不在本地速查表 42 个行业内")
    elif cls not in m["classes"][ind]:
        out["issues"].append(f"第3位 Class {cls} 不属于行业 {ind} 的官方 Class 清单")
    if ind == "17" and cls in "HIJKLN":
        out["issues"].append("17 行业现行 PCB 仅 A-G/M/Y，H/I/J/K/L/N 为本地 docx 历史条目；"
                             "官方 /product/ 全表无此 Class，/productcode/ 实测返回 Invalid product code，勿用")
    if (ind, cp) not in m["cp"]:
        out["issues"].append(f"本地全量表无 {ind} 行业 {cp} 这个 Class-Product 组合（末两位必查生成器，不得猜）")
    rules = load_industry_rules()
    ir = rules.get(ind) if rules else None
    if ir and ir.get("subclass") and ir.get("pic"):
        allowed_sub, allowed_pic = ir["subclass"], ir["pic"]
        if sub not in allowed_sub:
            out["issues"].append(f"第4位 {sub} 不在官方行业 {ind} 的 Subclass 选项内（可选：{'/'.join(sorted(allowed_sub))}）")
        if pic not in allowed_pic:
            out["issues"].append(f"第5位 {pic} 不在官方行业 {ind} 的 PIC 选项内（可选：{'/'.join(sorted(allowed_pic))}）")
        elif pic in ("U", "W", "X"):
            out["issues"].append(f"PIC {pic} 为『仅实验室分析（非食用）』，正常贸易货物不得使用")
        out["subclass_pic_verified"] = True
        out["rules_source"] = "official_option2"
    else:
        if ind == "53":
            if sub not in SUBCLASS_53:
                out["issues"].append(f"第4位 {sub} 不是 53 行业 12 个形态 Subclass 之一")
            if pic != "-":
                out["issues"].append(f"53 行业 PIC 应为 '-'，本码为 {pic}")
        elif ind in SPECIAL_RULES:
            out["warnings"] = [SPECIAL_RULES[ind] + "；本地不做字母表校验，须在官方 Option 2 逐级点选后再 Option 4 Verify"]
        else:
            if sub not in SUBCLASS:
                out["issues"].append(f"第4位 {sub} 不是通用 14 项容器 Subclass 之一")
            if pic not in PIC:
                out["issues"].append(f"第5位 {pic} 不是通用 17 项 PIC 之一")
            elif pic in ("U", "W", "X"):
                out["issues"].append(f"PIC {pic} 为『仅实验室分析（非食用）』，正常贸易货物不得使用")
        out["subclass_pic_verified"] = ind in VERIFIED
        if ind not in VERIFIED and ind != "53" and ind not in SPECIAL_RULES and ind in m["industries"]:
            out["warnings"] = [f"行业 {ind} 的 Subclass/PIC 尚未逐项实测，须 Option 2 逐级点选确认后再 Verify"]
    try:
        init_db()
        for c in _db.open_table("cases").to_arrow().select(["code", "desc", "note"]).to_pylist():
            if c["code"].upper().startswith(code[:3]) or c["code"].upper().replace("-", "") == code.replace("-", ""):
                out["case"] = {"code": c["code"], "desc": c["desc"], "note": c["note"]}
                break
    except Exception:
        pass
    if out["issues"]:
        out["local_check"] = "fail"
    return out

if __name__ == "__main__":
    args = sys.argv[1:]
    as_json = "--json" in args
    if as_json:
        args.remove("--json")
    if args and args[0] == "--verify":
        print(json.dumps(verify_code(args[1] if len(args) > 1 else ""), ensure_ascii=False, indent=2))
        sys.exit(0)
    if args and args[0] == "--bench":
        cases = [
            "LONG GRAIN WHITE RICE 5% PP jumbo bags",
            "INSANELY BLACK MICRO ANGLED LIQUID EYELINER",
            "Barbecue Sauce plastic bottle",
            "Sesame Oil",
            "Spicy Bamboo Shoot",
            "Dried Sweet Potato",
            "LIP DUOZ ESPRESSO LIP-TINI",
            "HAIR ACCESSORIES",
            "眼线液",
            "大米 白米 包装",
        ]
        times = []
        if not as_json:
            for c in cases:
                ranked, dt, scores, _, case_hits = search(c, topk=3)
                times.append(dt)
                show(ranked, dt, scores, query=c, case_hits=case_hits)
                print()
            print(f"BENCH: {len(cases)} queries, avg {sum(times)/len(times)*1000:.1f} ms, max {max(times)*1000:.1f} ms")
        else:
            for c in cases:
                ranked, dt, scores, _, _ = search(c, topk=3)
                times.append(dt)
            print(json.dumps({"queries": len(cases), "avg_ms": round(sum(times)/len(times)*1000, 1),
                              "max_ms": round(max(times)*1000, 1),
                              "per_query_ms": [round(t*1000, 1) for t in times]}, ensure_ascii=False))
    else:
        ind = None
        if "--industry" in args:
            i = args.index("--industry")
            ind = args[i+1]
            args = args[:i] + args[i+2:]
        q = " ".join(args)
        if not q:
            print("用法: python query.py [--json] [--industry 02] <品名或描述>   |   python query.py --verify 33MHI06   |   python query.py [--json] --bench")
        else:
            ranked, dt, scores, doc_hits, case_hits = search(q, ind, topk=8, explain=True)
            if as_json:
                print(json.dumps(json_result(q, ranked, dt, scores, doc_hits, case_hits), ensure_ascii=False))
            else:
                show(ranked, dt, scores, doc_hits, q, case_hits)
