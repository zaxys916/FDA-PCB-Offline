# 工具链与运维参考

## 目录与数据

根目录：`fda_vec`（可用环境变量 `FDA_VEC_DIR` 覆盖）

| 文件 | 作用 |
|---|---|
| `parsed.json` | `FDA.docx` 解析结果 + 官方 GET 全表新增 13 组合与 126 条官方别名：13,814 条 Product 选项、64 表、42 行业 |
| `fda_lancedb/` | LanceDB 向量库（products 13,814、docs 95、cases 28、7,265 Class-Product 组合） |
| `patch_official.py` | 比对 `official_cache/product.json` 与 `parsed.json`，把官方新增组合并表（需随后 `build.py` + `patch.py`） |
| `models/minilm/` | fastembed ONNX `paraphrase-multilingual-MiniLM-L12-v2`（384 维） |
| `query.py` | 检索、RRF 融合、`/verify` 预检、`--bench`、`SUBCLASS(14)`/`PIC(17)`/`VERIFIED`/`SPECIAL_RULES` |
| `cases.json` | 28 条已核实报关案例 |
| `zh_aliases.json` | 中文通名 → 三段码映射（如「火鸡面」→ `04C-07`），仅三段码、第 4/5 位仍按实物选；可继续追加 |
| `en_aliases.json` | 英文品名短语 → 三段码映射（整词短语匹配，如 `tom yum` → `38B-99`，标 `source=en_alias`），仅三段码、第 4/5 位仍按实物选；可继续追加 |
| `industry_rules.json` | 6 行业（04/07/09/23/27/29）官方 Option 2 合法 Subclass/PIC |
| `industry_probe_notes.json` | 45/50/54 例外与 Option 4 GET 规律 |
| `pcbapi.py` | 官方 REST 客户端（严格按官方 pcb-python.txt 示例构造请求，含 Apology 识别与缓存） |
| `webverify.py` | 官方网页表单客户端（`--verify/--search/--probe/--crawl/--batch`，缓存 30 天） |
| `serve.py` | 标准库 HTTP 服务，默认 `http://127.0.0.1:8000/`（仅本机） |
| `pcb_credentials.json.txt` | 用户凭据 JSON `{"user":...,"key":...}`，**绝不回显、绝不打包进技能** |
| `official_sync.py` | 官方 GET 全表同步脚本（5 个 GET，约 6s，不依赖 POST） |
| `official_cache/product.json` | 官方 `/product/` 全表 26,357 行 / 84 行业：`INDID/PRODID/PRODDESC/CLASSCODE/GROUPCODE` |
| `official_cache/industry.json` | 官方 `/industry/` 89 行：`INDID/INDDESC` |
| `official_cache/class.json` | 官方 `/class/` 1,159 行：`INDID/CLASSID/CLASSDESC` |
| `official_cache/subclass.json` | 官方 `/subclass/` 117 行：`SUBCLASSID/SUBCLASSCODE/SUBCLASSDESC`（全库字典，含 52A 等专属项） |
| `official_cache/pic.json` | 官方 `/pic/` 80 行：`PICID/PICCODE/PICDESC`（全库字典，非行业级下拉清单） |

## 检索实现与性能

- 精确 flat 向量 + `product_en` FTS + `zh_tokens` 中文二元组 FTS + LIKE + RRF 融合。
- 冷启动约 1.05s；热查询 38–55ms，均值约 48ms；`query.py --bench` 10 条约 153ms（含冷启动）、首条可能 1.1s。
- 官方网页 15–40s/票；官方 API GET `/productcode/` 约 1.2–2s。

## 本地服务接口

| 端点 | 说明 |
|---|---|
| `/` | 内置查码页面（查品名 / 预检代码 / 官方 API Verify / 官方网页 Verify） |
| `/query?q=...` | 本地检索，返回耗时、案例、8 条结果；融合向量/FTS/LIKE + 官方别名精确/短语/词集覆盖置顶 + 案例词面 IDF 召回，每个三段码只出一条 |
| `/verify?code=...` | 本地 7 位码结构预检与五段拆解（要求完整 7 位码，带 `?` 会报格式错误） |
| `/officialsearch?q=...&industry=24&limit=20` | 官方 GET 全表离线别名检索（26,357 行 / 84 行业，仅英文，网页按钮「官方别名(英文)」） |
| `/apiverify?code=...&fresh=1` | 官方 REST API 有效性核验（异步 job；去掉 `fresh=1` 走 30 天缓存） |
| `/apisearch?name=...` | 官方 REST API Option 3 搜品名（异步 job） |
| `/webverify?code=...` | 官方网页 Option 4 反译（异步 job） |
| `/websearch?name=...` | 官方网页 Option 3 搜品名（异步 job） |
| `/job?id=...` | 轮询异步作业，返回 `status=running/done/error` |
| `/health` | 服务状态与数据量 |

启动：`cd fda_vec && HF_HUB_OFFLINE=1 python serve.py`
`scripts/fda.py` 会自动检测 `/health`，未起时后台拉起服务并等待就绪。

Excel / Power Query 示例：
```
= Json.Document(Web.Contents("http://127.0.0.1:8000/query?q=" & Uri.EscapeDataString("品名")))
```

## 官方 REST API 规范（对齐 pcb-python.txt）

- POST 搜品名：`https://www.accessdata.fda.gov/rest/pcbapi/v1/product/name/?signature=<秒级时间戳>`
  body 原样拼接：`payload=<品名>`（例 `payload=blood/plasma`）
- GET 反译：`https://www.accessdata.fda.gov/rest/pcbapi/v1/productcode/<7位码>?signature=<秒级时间戳>`
- 请求头四项：`Content-Type: application/x-www-form-urlencoded`、`Authorization-User`、`Authorization-Key`、`User-Agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36`
- signature 用 `str(int(datetime.datetime.now().timestamp()))` 避免服务器返回缓存。
- 返回码：`403 = Valid product code`、`404 = Invalid product code`、`411 = 缺认证`、`400 = success`（全表 GET）。API 反译只返回有效性，不含产品描述与反译详情。
- 缓存：`webcache/verify_<码>.json`，30 天；`official_web` 记录含 FINAL RESULTS 详情，不要用精简 API 结果覆盖。
- **WAF 状态（2026-12-24 14:16 复测）**：`POST /product/name/` 已恢复 `200 / APIRETURNCODE 400 / RESULTCOUNT 2`；网页 Option 2/4 仍 `302 → Apology`。此前 Akamai 曾按 HTTP 方法拦所有 POST，通道状态随出口 IP 风控变化，失败时先复测再判断，不要误判为代码或码错误。GET 六端点始终可用：`/product/`、`/industry/`、`/class/`、`/subclass/`、`/pic/`、`/productcode/<码>`。用 `official_sync.py` 落盘后，`fda.py official-search` 与 `/officialsearch` 可完全离线做 Option 3 别名级检索。
- **核对结论与处理**：42 食品行业三段组合官方 6,981 vs 原本地 7,252；13 个官方新增组合已由 `patch_official.py` 并入 `parsed.json` 并重建向量库（现 13,814 条 / 7,265 组合，含 `patch_official.py --aliases` 并入的 126 条官方英文别名）；283 个本地独有 17 行业 `H/I/J/K/L/N` 组合经 `/productcode/` 实测为 `Invalid product code`，确认是旧版 docx 历史条目，已在 `query.py` 标 `deprecated_17` 且预检 fail，勿用。官方全表额外覆盖 55–98 共 42 个非食品行业。`/subclass/`、`/pic/` 为全库字典而非行业下拉清单，42 行业合法 Subclass/PIC 仍需网页 Option 2 抓取补全。

## 官方网页通道要点

- Option 4 支持 GET：`index.cfm?action=main.final_results&verify=true&industry=33&indclass=M&subclass=H&pic=I&prod=06`
- Option 2 `results2_partial` 不接受 GET，只能表单 POST / 浏览器点选。
- 识别 `FDA Apology` / `abuse-detection-apology.html`：出口 IP 被 FDA 限流，换网络或等待解除；不要反复重试，也不要误判为代码或产品码错误。

## 案例入库与维护

1. 追加 `cases.json`（code、desc、note），运行 `python patch.py` 重建 cases 表与 FTS（数秒）。
2. 若 `FDA.docx` 更新：依次运行 `python parse_docx.py` → `python build.py`（约 150s）→ `python patch.py`。
3. **禁忌**：不要对 lancedb 0.42.1 + pylance 15 直接调用 `cleanup_old_versions(delete_unverified=True)`——曾删除当前 manifest 引用的数据文件导致检索错位。需要瘦身优先 `build.py` 完整重建并先备份 `fda_lancedb/`。

## 常见故障

- 服务连不上：`fda.py` 会自动拉起；仍失败则手动运行 `serve.py` 看报错（常见为端口 8000 被旧进程占用）。
- 检索结果错位：多为 LanceDB 版本文件被误删，从 `parsed.json` + `cases.json` 用 `build.py` 重建。
- `apiverify` 返回 `FDA Apology`：出口 IP 限流，与凭据/代码无关；`webverify` 命中缓存仍可用。
