"""Fast rebuild: reuse existing product/doc vectors, add zh_tokens FTS + cases table.

用法：
  python patch.py                # 重建 products（含 FTS）+ cases（每次 generate 新 24MB 数据文件）
  python patch.py --cases-only   # 仅重建 cases 表（改 cases.json 后用这个，不动 products）
"""
import json, os, re, sys, time
from pathlib import Path
import pyarrow as pa
import lancedb
from lancedb.index import FTS
from fastembed import TextEmbedding

os.environ["HF_HUB_OFFLINE"] = "1"
HERE = Path(__file__).parent
DB = lancedb.connect(str(HERE / "fda_lancedb"))
DIM = 384
MODEL = TextEmbedding(
    model_name="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
    specific_model_path=str(HERE / "models" / "minilm"),
)

def zh_bigrams(s):
    ch = re.findall(r"[\u4e00-\u9fff]", s or "")
    return " ".join("".join(ch[i:i+2]) for i in range(len(ch)-1))

t0 = time.perf_counter()
if "--cases-only" not in sys.argv:
    old = DB.open_table("products").to_arrow().to_pylist()
    print("reusing vectors for", len(old), "products", flush=True)
    schema = pa.schema([
        ("id", pa.int32()), ("industry", pa.string()), ("industry_name", pa.string()),
        ("class_product", pa.string()), ("product_en", pa.string()), ("product_zh", pa.string()),
        ("zh_tokens", pa.string()), ("section", pa.string()), ("embed_text", pa.string()),
        ("vector", pa.list_(pa.float32(), DIM)),
    ])
    rows = [{**r, "zh_tokens": zh_bigrams(r["product_zh"])} for r in old]
    tbl = DB.create_table("products", data=pa.Table.from_pylist(rows, schema=schema), mode="overwrite")
    tbl.create_index("product_en", config=FTS())
    tbl.create_index("zh_tokens", config=FTS())
    print("products + FTS done", round(time.perf_counter()-t0, 1), "s", flush=True)

cases = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
c_vecs = [list(v) for v in MODEL.embed([f"{c['desc']} | {c['code']} | {c['note']}" for c in cases])]
c_schema = pa.schema([
    ("id", pa.int32()), ("desc", pa.string()), ("code", pa.string()), ("note", pa.string()),
    ("keywords", pa.string()), ("vector", pa.list_(pa.float32(), DIM)),
])
c_rows = [{"id": i, **c, "vector": c_vecs[i]} for i, c in enumerate(cases)]
DB.create_table("cases", data=pa.Table.from_pylist(c_rows, schema=c_schema), mode="overwrite")
print("cases", len(cases), "total", round(time.perf_counter()-t0, 1), "s")
