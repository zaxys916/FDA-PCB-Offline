# FDA Product Code 本地查码库（脱敏版）

基于 FDA.docx 解析与官方 PCB 全表的本地向量检索 + 规则速查库，含 HTTP 服务与统一 CLI。

## 脱敏说明（已排除）
- API 凭据：`pcb_credentials.json` / `pcb_credentials.json.txt`（自行向 FDA 申请 OII Unified Logon 后放本地）
- 客户报关案例与票面信息：`cases.json`、`fda_lancedb/cases.lance/`、`reference_codes_verified.csv`
- 原始/解析业务数据：`FDA.docx`、`parsed.json`、`official_cache/`、`webcache/`、`build_report.json`
- 大模型：224MB ONNX 模型不入库，首次使用运行 `python fetch_model.py` 下载

随仓库提供：全部脚本、规则文件（`zh_aliases.json`、`industry_rules.json`、`industry_probe_notes.json`）、`skill/` 使用规则、以及向量库中的 `products.lance`（13,814 条官方选项）与 `docs.lance`（95 条规则条款）。

## 快速开始（Windows / Python 3.10+）
```bash
pip install -r requirements.txt
python fetch_model.py            # 下载 384 维多语言 MiniLM ONNX 模型到 models/minilm
python serve.py                  # 启动 http://127.0.0.1:8000/（仅绑定本机）
python query.py 螺蛳粉            # 命令行查品名
python query.py --verify 33MHI06  # 本地预检完整 7 位码
```
如从零重建向量库，需先有 `parsed.json`（由 `parse_docx.py` 从 FDA.docx 解析），再运行 `build.py` 与 `patch.py`。

## HTTP 端点
| 端点 | 用途 |
|---|---|
| `/query?q=...&industry=&topk=` | 本地向量 + FTS + 规则检索，返回三段码推导 |
| `/verify?code=...` | 本地预检 7 位码（不替代官方 Verify） |
| `/apiverify?code=...`、`/apisearch?name=...` | 官方 REST API（需本地凭据）异步作业 |
| `/webverify?code=...`、`/websearch?name=...` | 官方网页 Option 4 / Option 3 异步作业 |
| `/officialsearch?q=...` | 离线检索 `official_cache/product.json`（需本地落盘） |
| `/job?id=...`、`/health` | 作业轮询与服务状态 |

## 核心红线
1. 第 4 位 Subclass、第 5 位 PIC 没有官方逐产品依据时**绝不猜测**，显式留 `?` 并解释如何按实物包装与工艺在官方 Option 2 选取。
2. 本地 `pass` 仅表示拼码结构合规，**首票完整码必须经官方 Option 4 Verify 或 REST API `/productcode/<码>` 核验**。
3. 判定模糊时推荐本行业 N.E.C. 兜底码；可能不涉及 FDA 监管时主动说明。
4. 官方接口返回 `FDA Apology` / `abuse-detection-apology.html` 是出口 IP 被限流，不是代码错误；不要高频重试。
