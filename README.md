# FDA Product Code 本地查码库（脱敏版）

基于 FDA 官方 PCB 产品码全表构建的本地向量检索 + 规则速查库：输入中英文报关品名，秒级返回可推导的三段码（Industry + Class + Product），并给出 Subclass / PIC 的选取指引；附带 HTTP 服务、统一 CLI 与可复用的 Skill 规则包。

当前数据规模：**13,814 条 Product 选项**（含 126 条官方别名）、**7,265 个 Class-Product 组合**、**42 个食品相关行业**，其中 16 个行业条目已逐段核实，`docs.lance` 收录 95 条判定规则条款。

---

## 仓库内容

```
.
├── query.py              检索核心：向量 + FTS + 中文别名 + 官方别名 + 规则融合
├── serve.py              HTTP 服务（默认 127.0.0.1:8000，仅本机）
├── build.py              从 parsed.json 重建向量库（products / docs）
├── patch.py              增量重建 zh_tokens FTS 与案例表（`--cases-only` 仅重建案例）
├── parse_docx.py         FDA.docx → parsed.json
├── official_sync.py      拉取官方 GET 全表到 official_cache/（需凭据）
├── official_diff.py      官方全表快照与月度变更比对（新增 / 停用码报告）
├── patch_official.py     合并官方别名 / 新增组合后重建
├── pcbapi.py             官方 REST API 客户端（Verify / 全表）
├── webverify.py          官方网页表单客户端（Verify / Search / crawl）
├── fetch_model.py        下载 384 维 ONNX 模型到 models/minilm
├── zh_aliases.json       中文通名 → 三段码映射（如 火鸡面 → 04C-07、冬阴功 → 38B-99）
├── en_aliases.json       英文品名短语 → 三段码映射（如 tom yum → 38B-99，整词短语匹配）
├── industry_rules.json   行业规则（核实状态、Subclass/PIC 取值对照）
├── industry_probe_notes.json
├── requirements.txt
├── skill/                可直接安装的 Skill（SKILL.md / references / scripts/fda.py）
└── fda_lancedb/          向量库：products.lance（13,814 条）、docs.lance（95 条）
```

### 脱敏说明（已排除，不在仓库中）

| 排除项 | 说明 |
|---|---|
| `pcb_credentials.json(.txt)` | 你自己的 FDA API 凭据，自行申请后放本地 |
| `cases.json`、`fda_lancedb/cases.lance/`、`reference_codes_verified.csv` | 实际报关案例、客户票面品名与备注 |
| `parsed.json`、`official_cache/`、`webcache/`、`FDA.docx`、`build_report.json` | 原始文档与中间业务数据 |
| `models/` | 224MB ONNX 模型不入库，首次运行 `python fetch_model.py` 下载 |

> 案例表缺失不影响查码：`query.py` 会自动跳过案例召回。需要沉淀自己的案例时，用 `fda.py add-case` 写入 `cases.json` 并重跑 `patch.py` 即可（受 `.gitignore` 保护，不会被提交）。

---

## 快速开始（Windows / macOS / Linux，Python 3.10+）

```bash
git clone https://github.com/zaxys916/FDA-PCB-Offline.git
cd FDA-PCB-Offline
pip install -r requirements.txt
python fetch_model.py             # 下载 ONNX 模型到 models/minilm（约 224MB，仅首次）
python serve.py                   # 启动 http://127.0.0.1:8000/（仅绑定本机，无鉴权）
```

另开终端即可查询：

```bash
python query.py 螺蛳粉              # 命令行查品名（中文通名 / 英文品名均可）
python query.py --json "soy sauce"  # 输出 JSON
python query.py --verify 33MHI06    # 本地预检完整 7 位码（不替代官方 Verify）
python query.py --bench             # 批量测速
```

也可直接访问 `http://127.0.0.1:8000/` 使用网页版查码界面。

### 统一 CLI（推荐，自动拉起 8000 服务）

```bash
python skill/scripts/fda.py lookup "Oyster sauce"
python skill/scripts/fda.py verify 33MHI06
python skill/scripts/fda.py apiverify 33MHI06 --fresh   # 官方 API Verify（需本地凭据）
python skill/scripts/fda.py official-search "pickled chili" --industry 24   # 需本地 official_cache
python skill/scripts/fda.py add-case 33MHI06 --desc "品名" --note "依据"
```

作为 WorkBuddy / Agent Skill 使用时，把 `skill/` 目录复制到 `~/.workbuddy/skills/fda-product-code/`；脚本会自动识别仓库布局或离线包布局，也可用环境变量 `FDA_VEC_DIR` 指定数据目录。

---

## 检索与判定机制

1. **通名/别名精确层**：中文 `zh_aliases.json`（如「火鸡面 → 04C-07」「螺蛳粉 → 04C-07」「米线 → 04Y-02」「冬阴功 → 38B-99」，标 `source=zh_alias`）；英文 `en_aliases.json`（整词短语匹配，如 `tom yum` → `38B-99`，标 `source=en_alias`）。命中后连同依据说明置顶，仅给三段码，第 4/5 位仍按实物选。
2. **官方英文别名层**：官方全表中的同义品名（如 `Tai Tan Tsoi`、`Ba Mee Noodle`）命中标 `source=official_alias`。
3. **案例层（置顶）**：基于 `cases.json` 的词面（英文词 + 中文二元组 IDF + 中文整段短语命中如 泡椒/甜辣酱/方便面/速溶咖啡）召回，向量相似度仅作兜底且需词面重合（避免「火鸡面」误召「拌面酱」）；命中后直接注入 `results[0]`，标 `source=case`，完整 7 位参考码时 `subclass_pic_state=verified_case`、仅三段参考码时为 `case_ref`。案例表需自行维护。
4. **向量 + 全文融合**：384 维多语言向量（paraphrase-multilingual-MiniLM-L12-v2）+ `product_en` FTS + `zh_tokens` 中文二元组 FTS + LIKE，RRF 融合排序。
5. **食品品名默认降权**：未显式指定 `industry` 时，对 `55` 药品辅料/器械容器、`70` 动物饲料、`02` 谷物研磨淀粉按系数降分（0.20 / 0.20 / 0.35），避免食品查询被辅料、饲料、研磨原料挤占；显式传 `industry`（如 `industry=02`）或查询中文别名/案例时不受影响。
6. **历史废码拦截**：17 个行业中的 `H/I/J/K/L/N` 类组合经官方验证为停用码，结果标 `deprecated_17`（网页红标、本地预检 fail），不删除原始数据。

热查询约 40–90ms；含模型冷启动的首次查询约 1–3 秒。

---

## HTTP 端点

| 端点 | 用途 |
|---|---|
| `GET /` | 网页查码界面（单票 + 批量导入页签；证据等级、置信度分差、可解释依据行、三段状态、配料冲突提醒、易混对提示、回流入口） |
| `POST /batch/parse` | 批量解析：`{text}` 粘贴文本或 `{name, data_b64}` 上传文件，支持 `.xlsx/.xlsm/.csv/.tsv/.txt`/文本型 `.pdf`；返回列映射、逐行拆分与格式告警 |
| `POST /batch/run` | 批量查码：`{rows, topk}`，逐行复用 `/query` 检索与解释层（不改判定与排序），返回首选码/证据/冲突与 CSV 导出文本 |
| `GET /query?q=...&industry=&topk=` | 本地检索，返回三段码推导与依据；新增只读 `explain`（证据等级 / 分差 / 易混对）与每条结果的 `evidence_level`、`basis`、`segment_state` |
| `GET /verify?code=...` | 本地预检 7 位码（仅结构合规，不替代官方 Verify） |
| `GET /apiverify?code=...`、`GET /apisearch?name=...` | 官方 REST API 异步作业（需本地凭据） |
| `GET /webverify?code=...`、`GET /websearch?name=...` | 官方网页 Option 4 / Option 3 异步作业 |
| `GET /officialsearch?q=...` | 离线检索官方全表 `official_cache/product.json`（表需自行落盘） |
| `POST /feedback` | 记录页面「采纳并回流」的候选码与品名/配料到 `feedback.jsonl`（本地待审核，不自动写入案例库、不上传 git） |
| `GET /job?id=...`、`GET /health` | 作业轮询 / 服务状态与行数 |

### 批量导入格式（宽容解析 + 显式告警）

推荐列（列序任意、可缺列，表头支持中英文别名）：`品名 / Product Name`、`配料 / Ingredients`、`包装 / Packing`、`序号 / No.`、`备注 / Note`。无表头时按内容特征推断列；单列自由文本（如「品名 + 配料 + In plastic bag, 500g per bag」）会尝试拆分。

列数不符、品名为空、合计/页眉行、疑似列错位、同名不同货、缺包装/配料均显式告警，不静默猜码；解析预览勾选后再批量查码并可导出 CSV。图片与扫描版 PDF 不做本地 OCR，请发对话由助手识读。

服务仅监听 `127.0.0.1`，无鉴权、无限流，请勿直接暴露到公网。

---

## 官方 API 与凭据（可选）

向 FDA 申请 OII Unified Logon 的 `Authorization-User` / `Authorization-Key` 后，在仓库根目录放置 `pcb_credentials.json`（或 `pcb_credentials.json.txt`），格式参见 `pcbapi.py`。凭据已被 `.gitignore` 排除，请勿提交或外发。

- 可用：带凭据的 **GET** 端点 `/productcode/<7位码>`（Verify）、`/industry/`、`/class/`、`/subclass/`、`/pic/`、`/product/`（全表）。
- 不稳定 / 常被拦截：`POST /product/name/`（Option 3 搜索）与网页表单（Option 2 / Option 4）。返回 `302 → abuse-detection-apology.html` 表示出口 IP 被 Akamai 限流，**不是代码错误，不要高频重试**，建议静默数小时或更换出口 IP。
- 官方网页通道恢复后，可用 `python webverify.py --crawl --delay 5` 补抓 42 个行业的合法 Subclass / PIC 下拉清单（约 6 分钟）。

### 官方全表快照与变更比对

```bash
python official_diff.py --snapshot --refresh   # 重跑 official_sync 拉最新全表，并存为今日快照
python official_diff.py --snapshot             # 仅把当前 official_cache 存为快照（不联网）
python official_diff.py                        # 比较最近两个快照，输出变更报告
python official_diff.py --base 2026-11-25 --new 2026-12-25
python official_diff.py --list                 # 查看已有快照
```

- 快照存于 `official_snapshots/<YYYY-MM-DD>/`，报告写入 `official_diffs/diff_<base>_to_<new>.md`（及同名 `.json`），两目录已加入 `.gitignore`。
- 比对五张表的新增、删除/停用与描述变更：Industry 按 `INDID`、Class 按 `INDID-CLASSID`、Subclass 按 `SUBCLASSID`、PIC 按 `PICID`、Product 按「`INDID+CLASS+GROUP` | 品名」计数比对。
- 建议每月执行一次 `--snapshot --refresh` 后直接跑比对，关注 Product 新增/停用码；若官方新增或停用了组合，再按需运行 `patch_official.py` → `build.py` → `patch.py` 更新本地库。

### 全表倒排索引（`official_index.py`，独立工具）

把快照的 `product.json` 建成 SQLite FTS5 倒排索引 `official_index.sqlite`（约 2.2MB），用于「全表排查」——确认某品名在官方 26,357 行里有无条目、哪些是误配、哪些组共用同码。**不参与也不改动 `query.py` 的排序与判定逻辑**，仅替代反复加载 23MB JSON 逐词遍历的做法。

```bash
python official_index.py build                  # 从最新快照重建索引（约 0.1s）
python official_index.py search flax linseed    # 多词 AND，默认前缀匹配
python official_index.py search flax --any      # 任一词命中（OR）
python official_index.py search ala --exact     # 整词匹配（不展开前缀）
python official_index.py search "flaxseed oil" --phrase   # 连续短语（可命中连字符写法）
python official_index.py search flax --indid 26 --count   # 限行业、只输出条数
python official_index.py dups 54                # 同 INDID-CLASS-GROUP 多条（7 位码反译歧义风险）
python official_index.py stats                  # 索引概况
```

- 词法：FTS5 `unicode61`，按整词/前缀匹配（`ala` 不再误吃 `Gala`、`Kala Jeera`）；`alpha-linolenic` 这类连字符写法拆词后可被 `search "alpha linolenic"` 命中。
- `dups` 直接列出「一组两位码对应多条 PRODDESC」的组（如 `54F-99` 同时含 Herbals N.E.C. 与 Swedish Bilberry），是判断反译歧义的依据。
- 索引文件由快照派生，已在 `.gitignore` 排除；快照更新后重跑 `build` 即可。库内批量调用：`import official_index; official_index.search("flax")`。

---

## 从零重建（仅当需要更新数据）

1. 将 `FDA.docx` 放回根目录，运行 `python parse_docx.py` 生成 `parsed.json`；
2. 运行 `python build.py` 重建向量库（约数分钟，需已下载模型）；
3. 有案例时可运行 `python patch.py` 重建 FTS 与案例表；只改了 `cases.json`（如 `add-case` 后）用 `python patch.py --cases-only`，不会重写 products 数据文件；
4. 有凭据时可运行 `python official_sync.py` 落盘官方全表，再用 `patch_official.py --aliases` 合并官方别名，并依次重跑 `build.py`、`patch.py`；同时可用 `python official_diff.py --snapshot` 存快照做月度变更比对。

---

## 核心红线

1. 第 4 位 Subclass、第 5 位 PIC 没有官方逐产品依据时**绝不猜测**，显式留 `?` 并说明如何按包装与工艺在官方 Option 2 中选取。
2. 本地 `pass` 仅表示拼码结构合规；**首票完整 7 位码必须经官方 Option 4 Verify 或 REST API `/productcode/<码>` 核验**（`403 Valid / 404 Invalid`），网页 FINAL RESULTS 反译文本才是最终依据。
3. 判定模糊时推荐本行业 N.E.C. 兜底码；可能不涉及 FDA 监管时主动说明。
4. 官方接口返回 Apology / 非正常响应时视为当前不可用，不反复探测；不绕过 WAF。

---

## 免责声明

本地查码结果仅供报关预判参考，不构成官方结论；本仓库与 FDA 无关联，不包含任何官方未公开数据或客户信息。实际申报以 FDA 官方 PCB 系统核验结果为准。
