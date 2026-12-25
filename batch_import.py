"""批量导入解析层（Excel / CSV / 文本型 PDF / 粘贴文本）。

只做宽容解析、字段推断与异常告警，不改动 query.py 判定与排序逻辑。
支持：
  - .xlsx/.xlsm (openpyxl)、.csv/.tsv/.txt、文本型 .pdf (pdfplumber)
  - 表头别名与任意列序；无表头按内容特征推断；一格自由文本拆分
  - 列数不符、缺品名、合计/页眉、列错位、同名不同货、缺包装/配料 等显式告警
"""
import csv, io, re
from collections import defaultdict

HEADERS = {
    "name": ["品名", "英文品名", "中文品名", "产品名称", "商品名称", "货物名称", "品名描述",
             "product name", "product", "item", "description", "desc", "goods", "commodity", "name"],
    "ingredients": ["配料", "配料表", "成分", "成分表", "原料", "原料组成", "ingredients", "ingredient", "composition"],
    "packing": ["包装", "包装描述", "包装规格", "规格", "净重", "packing", "package", "pack", "specification", "spec"],
    "line": ["行号", "序号", "编号", "no", "item no", "line", "id"],
    "note": ["备注", "note", "remark"],
}

PACK_RE = re.compile(
    r"\b(in\s+(plastic|glass|carton|bag|bottle|can|tin|jar|box|drum|pouch|poly|pe|pp|pet)|"
    r"per\s+(bag|carton|bottle|box|case|pack)|\d+(?:\.\d+)?\s*(g|kg|ml|l|lb|oz)\b|"
    r"pack(?:ed|ing)?\s+in|net\s+wt|gross\s+wt)\b|袋装|瓶装|箱装|罐装|每袋|每箱|每瓶|净重|毛重", re.I)
ING_RE = re.compile(
    r"\b(sugar|water|salt|flour|starch|oil|syrup|acid|gum|citrate|pectin|flavor|flavour|"
    r"sodium|vitamin|malt|bean|fruit|juice|powder|extract|milk|cream|yeast|spice|"
    r"and|with|ingredients?)\b", re.I)
NUM_RE = re.compile(r"^[\d,.\s\$€£¥%+\-*/:]+$")
SKIP_RE = re.compile(r"^(total|subtotal|sum|page\s*\d+|合计|小计|总计|第\s*\d+\s*页|第\s*\d+\s*行)$", re.I)
CODE7_RE = re.compile(r"^\d{2}[A-Z0-9-]{3}\d{2}$")
NAME_BAD_RE = re.compile(r"^(n/m|n\.a\.?|na|no\.?|#|[\d.,\s]+)$", re.I)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _clean(v):
    if v is None:
        return ""
    s = str(v).replace("\r", " ").replace("\n", " ")
    s = s.replace("\u3000", " ").replace("\ufeff", "")
    return re.sub(r"\s+", " ", s).strip()


def _norm_key(s):
    return re.sub(r"[\s_\-()（）:/\.]+", "", s.lower())


def _match_header(cell):
    k = _norm_key(cell)
    if not k:
        return None
    for field, aliases in HEADERS.items():
        for a in aliases:
            if k == _norm_key(a) or (len(k) >= 3 and _norm_key(a) in k and len(_norm_key(a)) >= 2):
                return field
    return None


def _split_free(text):
    """一格自由文本拆成 name / ingredients / packing（返回 (dict, warnings)）。"""
    warns = ["单列自由文本已按特征拆分（品名/配料/包装），请核对预览"]
    parts = [p.strip() for p in re.split(r"[|；;]", text) if p.strip()]
    pack = ""
    # 优先把包装段剥离（如 "In plastic bag, 1000g per bag"）
    for i, p in enumerate(parts):
        if PACK_RE.search(p):
            m = re.search(r"\b(?:In|in|Packed\s+in|pack(?:ed|ing)?\s+in)\s+", p)
            if m and len(p[:m.start()].strip(" ,，")) > 3:
                pack = p[m.start():].strip()
                parts[i] = p[:m.start()].strip(" ,，")
            else:
                pack = p
                parts.pop(i)
            break
    head = parts[0] if parts else ""
    name, ing = head, ""
    # "品名 - 配料" / "品名：配料"
    m = re.split(r"\s+[-—–]\s+|[:：]", head, maxsplit=1)
    if len(m) == 2 and len(ING_RE.findall(m[1])) >= 2:
        name, ing = m[0].strip(), m[1].strip()
    elif len(ING_RE.findall(head)) >= 2:
        # 逗号分隔：从第一个使后半段含 >=2 配料词的逗号切开
        for cm in re.finditer(r"[,，]", head):
            rest = head[cm.end():]
            if len(ING_RE.findall(rest)) >= 2:
                name, ing = head[:cm.start()].strip(), rest.strip()
                break
    if not pack and len(parts) > 1:
        pack = " | ".join(parts[1:])
    return {"name": name, "ingredients": ing, "packing": pack}, warns


def _guess_columns(cells):
    """无表头多列时按内容特征猜列。"""
    n = len(cells)
    col = {"name": None, "ingredients": None, "packing": None, "line": None, "note": None}
    for i, c in enumerate(cells):
        if PACK_RE.search(c) and col["packing"] is None:
            col["packing"] = i
        elif len(ING_RE.findall(c)) >= 2 and col["ingredients"] is None:
            col["ingredients"] = i
        elif NUM_RE.match(c) and col["line"] is None:
            col["line"] = i
    for i, c in enumerate(cells):
        if (col["name"] is None and c and not NUM_RE.match(c) and not NAME_BAD_RE.match(c)
                and i not in (col["ingredients"], col["packing"])):
            col["name"] = i
    return col, ["无表头，已按内容特征推断列，请核对预览"]


def _row_warnings(name, ing, pack, ncol, hcol):
    w = []
    if ncol != hcol:
        w.append(f"列数不一致：表头 {hcol} 列 / 本行 {ncol} 列，按原序保留")
    if not name:
        w.append("品名为空，已跳过")
    elif CODE7_RE.match(name):
        w.append("品名列疑似 7 位产品码，确认是否列错位")
    elif PACK_RE.search(name) and len(name) > 30:
        w.append("品名列疑似包装描述，确认是否列错位")
    if name and not pack:
        w.append("未提供包装/规格：第 4/5 位只能标 ?")
    if name and not ing:
        w.append("未提供配料：无法做品名与配料冲突检测")
    return w


def _row_obj(line, name, ing, pack, warns, source):
    return {
        "line": line, "name": name, "ingredients": ing, "packing": pack,
        "warnings": warns, "skip": bool(not name or SKIP_RE.match(name)), "source": source,
    }


def normalize_rows(raw_rows, source="text"):
    """raw_rows: list[list[str]] -> {header, map, rows, warnings}"""
    rows = [[_clean(c) for c in r] for r in raw_rows]
    rows = [r for r in rows if any(r)]
    if not rows:
        return {"header": [], "map": {}, "rows": [], "warnings": ["未解析到任何数据行"]}
    first = rows[0]
    matches = [_match_header(c) for c in first]
    found = [(i, f) for i, f in enumerate(matches) if f]
    header, data, cmap, warns = [], rows[1:], {}, []
    if found and len({f for _, f in found}) >= 1:
        header = first
        # 重复语义列只取首个
        for i, f in found:
            cmap.setdefault(f, i)
        warns.append("表头识别：" + ", ".join(f"{f}→第{i+1}列" for i, f in found))
    else:
        data = rows
        if len([c for c in first if c]) == 1:
            cmap = {"name": 0, "ingredients": None, "packing": None, "line": None, "note": None}
            warns.append("单列数据，按自由文本拆分")
        else:
            cmap, gw = _guess_columns(first)
            warns.extend(gw)

    def pick(r, field):
        i = cmap.get(field)
        return r[i] if i is not None and i < len(r) else ""

    out = []
    for idx, r in enumerate(data, start=2 if header else 1):
        if all(not c for c in r):
            continue
        if not header and len([c for c in r if c]) == 1:
            d, sw = _split_free(r[0])
            out.append(_row_obj(idx, d["name"], d["ingredients"], d["packing"], sw, source))
            continue
        name = pick(r, "name")
        if cmap.get("name") is None and not header:
            name = ""
        ing, pack = pick(r, "ingredients"), pick(r, "packing")
        expected = max([i for i in cmap.values() if i is not None], default=-1) + 1 if cmap else len(r)
        w = _row_warnings(name, ing, pack, len(r), expected)
        if SKIP_RE.match(name) or (not name and NUM_RE.match(" ".join(r))):
            out.append(_row_obj(idx, "", "", "", ["疑似合计/页眉/纯数值行，已跳过"], source))
            continue
        out.append(_row_obj(idx, name, ing, pack, w, source))

    # 同名不同货检测
    byname = defaultdict(set)
    for o in out:
        if o["name"] and not o["skip"]:
            byname[o["name"].lower()].add((o["ingredients"].lower(), o["packing"].lower()))
    for o in out:
        if o["name"] and len(byname[o["name"].lower()]) > 1:
            o["warnings"].append("同名多行但配料/包装不同：须分票定码")
    return {"header": header, "map": cmap, "rows": out, "warnings": warns}


def parse_delimited(text):
    """解析粘贴文本 / CSV / TSV / 竖线分隔。"""
    lines = [l for l in text.replace("\ufeff", "").splitlines() if l.strip()]
    if not lines:
        return normalize_rows([], "text")
    first = lines[0]
    # 单行自由文本（含包装特征、无制表/竖线）：整行作为一格再拆
    if len(lines) == 1 and "\t" not in first and "|" not in first and PACK_RE.search(first):
        return normalize_rows([[first]], "text")
    counts = {d: first.count(d) for d in ("\t", ",", ";", "|")}
    delim = max(counts, key=counts.get)
    if counts[delim] == 0:
        delim = None
    rows = []
    for l in lines:
        rows.append(next(csv.reader([l], delimiter=delim)) if delim else [l])
    return normalize_rows(rows, "text")


def parse_excel(data, filename="upload.xlsx"):
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    raw = []
    for ws in wb.worksheets:
        for r in ws.iter_rows(values_only=True):
            raw.append([_clean(c) for c in r])
    wb.close()
    return normalize_rows(raw, "excel")


def parse_pdf(data):
    import pdfplumber
    raw = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            tables = page.extract_tables() or []
            if tables:
                for t in tables:
                    for r in t:
                        raw.append([_clean(c) for c in r])
            else:
                txt = page.extract_text() or ""
                for l in txt.splitlines():
                    if l.strip():
                        raw.append([_clean(l)])
    if not raw:
        return {"header": [], "map": {}, "rows": [], "warnings": ["PDF 无可提取文字层：扫描件请用对话发送图片由助手识读"]}
    return normalize_rows(raw, "pdf")


def parse_upload(filename, data):
    fn = (filename or "").lower()
    if fn.endswith((".xlsx", ".xlsm")):
        return parse_excel(data, filename)
    if fn.endswith(".pdf"):
        return parse_pdf(data)
    if fn.endswith((".csv", ".tsv", ".txt", ".tab")):
        text = data.decode("utf-8-sig", errors="replace")
        return parse_delimited(text)
    return {"error": "仅支持 .xlsx/.xlsm/.csv/.tsv/.txt/文本型 .pdf；图片与扫描件请发对话由助手识读"}


def conflict_checks(name, ing):
    """与页面 JS 冲突规则等价的服务端版本（只读提示，不改排序）。"""
    s = (name + " " + ing).lower()
    n = name.lower()
    tips = []
    if re.search(r"dough|pastry", n) and ing and not re.search(r"flour|starch|面粉|淀粉|wheat", ing.lower()):
        tips.append("品名含 DOUGH/PASTRY，但配料无面粉或淀粉：可能不是面团（如糖浆/淋酱），请按配料复核")
    if "sauerkraut" in n and re.search(r"mustard greens|芥菜|雪里蕻", s):
        tips.append("品名 SAUERKRAUT 与配料冲突：Mustard greens 为芥菜，非卷心菜，应按 24T-20 复核")
    if "tilapia" in n and re.search(r"farmed|aquaculture|养殖", s):
        tips.append("单据体现养殖：罗非鱼首选 16X-06（16XGD06），16XGD58 组合不存在")
    if "banana" in n and re.search(r"banana flavor|香蕉香精", s) and not re.search(r"banana puree|bananas|香蕉果肉", s):
        tips.append("仅含香蕉香精、无香蕉果肉：属仿风味糖浆 21Q-05，而非真香蕉 21W-02")
    if "filling" in n and re.search(r"\bmix\b|预拌粉", s):
        tips.append("配料含 Mix/预拌粉：干混粉 35D-01，湿夹心馅 35E-99，须按实物区分")
    if re.search(r"red bean|adzuki|红豆|赤豆", n) and re.search(r"sugar|syrup|oil|malt|糖|油", s) and not re.search(r"\bpaste\b|泥|沙|馅", n):
        tips.append("含糖/油的红豆制品多为红豆沙馅，宜核 24B-19（Dried or Paste），而非 24A-07 鲜整豆")
    return tips
