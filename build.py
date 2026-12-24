import json, os, re, time
from pathlib import Path
import pyarrow as pa
import lancedb
from lancedb.index import FTS
from fastembed import TextEmbedding

os.environ["HF_HUB_OFFLINE"] = "1"
HERE = Path(__file__).parent
DB_PATH = HERE / "fda_lancedb"
MODEL_DIR = HERE / "models" / "minilm"
MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DIM = 384


def main():
    data = json.loads((HERE / "parsed.json").read_text(encoding="utf-8"))
    products, docs = data["products"], data["refs"] + data["sections"]
    model = TextEmbedding(model_name=MODEL_NAME, specific_model_path=str(MODEL_DIR))

    def embed_texts(texts, label):
        t0 = time.perf_counter()
        out = [list(v) for v in model.embed(texts, batch_size=256)]
        dt = time.perf_counter() - t0
        print(f"[embed] {label}: {len(out)} rows in {dt:.1f}s ({len(out)/max(dt,0.01):.0f} rows/s)", flush=True)
        return out

    # 128-token truncation: put English + Chinese names first, industry info last
    p_texts = [f"{p['product_en']} | {p['product_zh']} | {p['industry']} {p['industry_name']} | {p['class_product']}" for p in products]
    p_vecs = embed_texts(p_texts, "products")

    d_texts = [f"{d['heading']} :: {d['text']}"[:1000] for d in docs]
    d_vecs = embed_texts(d_texts, "docs")

    cases_path = HERE / "cases.json"
    cases = json.loads(cases_path.read_text(encoding="utf-8")) if cases_path.exists() else []
    c_texts = [f"{c['desc']} | {c['code']} | {c['note']}" for c in cases]
    c_vecs = embed_texts(c_texts, "cases") if cases else []

    db = lancedb.connect(str(DB_PATH))
    t0 = time.perf_counter()
    def zh_bigrams(s):
        ch = re.findall(r"[\u4e00-\u9fff]", s or "")
        return " ".join("".join(ch[j:j+2]) for j in range(len(ch)-1))

    p_schema = pa.schema([
        ("id", pa.int32()),
        ("industry", pa.string()),
        ("industry_name", pa.string()),
        ("class_product", pa.string()),
        ("product_en", pa.string()),
        ("product_zh", pa.string()),
        ("zh_tokens", pa.string()),
        ("section", pa.string()),
        ("embed_text", pa.string()),
        ("vector", pa.list_(pa.float32(), DIM)),
    ])
    p_rows = [{
        "id": i,
        "industry": p["industry"],
        "industry_name": p["industry_name"],
        "class_product": p["class_product"],
        "product_en": p["product_en"],
        "product_zh": p["product_zh"],
        "zh_tokens": zh_bigrams(p["product_zh"]),
        "section": p["section"],
        "embed_text": p_texts[i],
        "vector": p_vecs[i],
    } for i, p in enumerate(products)]
    tbl = db.create_table("products", data=pa.Table.from_pylist(p_rows, schema=p_schema), mode="overwrite")

    d_schema = pa.schema([
        ("id", pa.int32()),
        ("heading", pa.string()),
        ("text", pa.string()),
        ("vector", pa.list_(pa.float32(), DIM)),
    ])
    d_rows = [{
        "id": i, "heading": d["heading"], "text": d["text"], "vector": d_vecs[i]
    } for i, d in enumerate(docs)]
    db.create_table("docs", data=pa.Table.from_pylist(d_rows, schema=d_schema), mode="overwrite")

    if cases:
        c_schema = pa.schema([
            ("id", pa.int32()),
            ("desc", pa.string()),
            ("code", pa.string()),
            ("note", pa.string()),
            ("keywords", pa.string()),
            ("vector", pa.list_(pa.float32(), DIM)),
        ])
        c_rows = [{"id": i, "desc": c["desc"], "code": c["code"], "note": c["note"],
                   "keywords": c.get("keywords", ""), "vector": c_vecs[i]}
                  for i, c in enumerate(cases)]
        db.create_table("cases", data=pa.Table.from_pylist(c_rows, schema=c_schema), mode="overwrite")
    write_dt = time.perf_counter() - t0
    print(f"[write] lanceDB products+docs: {write_dt:.1f}s", flush=True)

    # Native FTS on English product names (Chinese handled by LIKE + vector)
    t0 = time.perf_counter()
    tbl.create_index("product_en", config=FTS())
    tbl.create_index("zh_tokens", config=FTS())
    print(f"[fts] product_en + zh_tokens index: {time.perf_counter()-t0:.1f}s", flush=True)

    report = {
        "model": MODEL_NAME, "dim": DIM,
        "products": len(products), "docs": len(docs),
        "embed_seconds": round(sum([0]), 2),
        "db_path": str(DB_PATH),
    }
    (HERE / "build_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print("DONE ->", DB_PATH)


if __name__ == "__main__":
    main()
