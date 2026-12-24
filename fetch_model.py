"""首次克隆后下载本地向量检索所需的 ONNX 模型到 models/minilm。

模型：Qdrant/paraphrase-multilingual-MiniLM-L12-v2-onnx-Q（384 维，约 224MB）
对应 query.py: MODEL_NAME = sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
用法：python fetch_model.py
"""
from pathlib import Path

from huggingface_hub import snapshot_download

HERE = Path(__file__).resolve().parent
REPO = "Qdrant/paraphrase-multilingual-MiniLM-L12-v2-onnx-Q"
TARGET = HERE / "models" / "minilm"


def main():
    TARGET.mkdir(parents=True, exist_ok=True)
    snapshot_download(
        repo_id=REPO,
        local_dir=str(TARGET),
        allow_patterns=["*.json", "*.onnx", "*.txt", "*.model"],
    )
    print(f"模型已就绪：{TARGET}")


if __name__ == "__main__":
    main()
