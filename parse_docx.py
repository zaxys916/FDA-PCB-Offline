import json, re, zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

DOCX = Path(r"C:\Users\admin\Desktop\net\FDA\FDA.docx")
OUT = Path(__file__).parent / "parsed.json"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

def para_text(p):
    return "".join(t.text or "" for t in p.iter(W + "t")).strip()

def table_rows(tbl):
    out = []
    for tr in tbl.findall(W + "tr"):
        cells = []
        for tc in tr.findall(W + "tc"):
            cells.append("".join(t.text or "" for t in tc.iter(W + "t")).strip())
        out.append(cells)
    return out

def main():
    with zipfile.ZipFile(DOCX) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    body = root.find(W + "body")
    products = []
    refs = []
    current_heading = ""
    sections = []
    buf = []
    buf_len = 0
    ind_re = re.compile(r"^(\d{2})\s*行业\s*Product\s*速查表[（(]([^）)]+)[）)]")

    def flush():
        nonlocal buf, buf_len
        text = "\n".join(buf).strip()
        if text:
            sections.append({"heading": current_heading, "text": text})
        buf, buf_len = [], 0

    for child in body:
        tag = child.tag
        if tag == W + "p":
            t = para_text(child)
            if not t:
                continue
            if re.match(r"^\d{2}\s*行业", t) or re.match(r"^[一二三四五六七八九十]+[、.]", t) or ("速查表" in t) or ("对照表" in t) or ("判定" in t and len(t) < 80):
                flush()
                current_heading = t[:140]
                continue
            if buf_len + len(t) > 420:
                flush()
            buf.append(t)
            buf_len += len(t)
        elif tag == W + "tbl":
            flush()
            rows = table_rows(child)
            if not rows:
                continue
            head = " | ".join(rows[0])
            if "Class-Product" in head:
                m = ind_re.match(current_heading)
                ind = m.group(1) if m else "??"
                ind_name = m.group(2).strip() if m else ""
                for r in rows[1:]:
                    if len(r) < 3:
                        continue
                    code_part, en, zh = r[0], r[1], r[2]
                    if not re.match(r"^[A-Z0-9]-\d{2}$", code_part.strip()):
                        continue
                    products.append({
                        "industry": ind,
                        "industry_name": ind_name,
                        "class_product": code_part.strip(),
                        "product_en": en,
                        "product_zh": zh,
                        "section": current_heading[:120],
                    })
            else:
                # reference tables: Subclass / PIC / 已核实清单 / 说明表
                title = current_heading or "文档表格"
                lines = [f"{title}"] + [" | ".join(r) for r in rows]
                text = "\n".join(lines)
                # split long reference tables into ~600 char chunks
                for k in range(0, len(text), 600):
                    refs.append({"heading": title[:120], "text": text[k:k+600]})
    flush()

    data = {"products": products, "refs": refs, "sections": sections}
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print("products", len(products), "refs", len(refs), "sections", len(sections))
    from collections import Counter
    print("industries", len(set(p["industry"] for p in products)))
    print("bad industry codes", [k for k in set(p["industry"] for p in products) if k == "??"])
    print("sample", products[0])

if __name__ == "__main__":
    main()
