---
name: fda-product-code
description: 判定与核验美国 FDA Product Code Builder (PCB) 7 位产品码：报关品名五段拆解、本地 LanceDB 向量库检索、已核实案例匹配、官方 Option 4 Verify / REST API 反译、NEC 兜底建议，以及 cases.json 案例入库与本地库维护。当用户询问「这个品名的 FDA 码是什么」「FDA 码对不对」「Option 4 核验」「查一下产品码」「第 4/5 位怎么填」或提供报关行品名/配料/包装要求判定 FDA 代码时使用。This skill should be used when determining or verifying FDA product codes.
agent_created: true
---

# FDA Product Code 判定与核验

## Overview

本技能把「FDA PCB 全行业产品码表」的本地向量检索、中文通名映射、官方 REST API 与网页 Option 4 核验整合成一套可复用的判定流程。核心脚本 `scripts/fda.py` 自动确保本地服务在线并统一输出结构化结果；详细规则见 `references/rules.md`，工具链与运维见 `references/operations.md`。

> 脱敏说明：本仓库不含客户报关案例（`cases.json` / `cases.lance`）、官方缓存、原始 docx 与 API 凭据；案例库请在本地使用 `fda.py add-case` 自行建立。

## 核心红线（不可违反）

1. **第 4 位 Subclass、第 5 位 PIC 没有官方逐产品资料时绝不猜测。** 只解释「为什么空」（本地全量表只有 Industry + Class + Product 三段，4/5 位按每票实物包装形态与加工/杀菌工艺在官方生成器里选）和「怎么填」（Option 2 下拉选择或 Option 4 逐码验证）。推导式保留 `?`，如 `16Y?-?13`。
2. **不得把「行业已核实」误当成「该码 4/5 位已确定」。** 页面/输出中的 `verified` 细分位标签仅表示该行业使用通用 14 项 Subclass / 17 项 PIC 下拉表。
3. **本地 `pass` 只是预检，不能替代官方现行有效性核验。** 首票完整码必须经官方 Option 4 Verify 或官方 REST API `/productcode/<码>` 确认；API 只返回有效/无效，不含产品描述。
4. **判定模糊时推荐本行业 N.E.C. 兜底码**（并说明仍需官方确认），不要硬套相近具体条目。
5. **可能不涉及 FDA 监管时主动说明**（例如纯工业品、非食品/非化妆品用途），不要默认所有报关品名都归 FDA。
6. **凭据不外传、不回显。** 凭据位于本地 `fda_vec/pcb_credentials.json.txt`（已 `.gitignore` 排除），绝不写入技能、日志或回复。

## 判定工作流

### 第 1 步：查本地库与已核实案例
```bash
python "skill/scripts/fda.py" lookup "品名或报关行原文"
```
**案例置顶**：检索命中已核实案例（`source=case`，含完整参考码时 `subclass_pic_state=verified_case`，仅三段参考码时为 `case_ref`）会直接排在 `results[0]`；中文短语整段命中（如 泡椒、甜辣酱、方便面、速溶咖啡）也纳入案例词面召回。若案例与本票配料/包装/工艺一致，直接给出该案例码并说明依据；食品品名默认对 `55` 药品辅料/器械容器、`70` 动物饲料、`02` 谷物研磨淀粉三类非食品成品行业降权，显式传 `industry` 时不降权。中英文均可查，中文品名常比长串英文品名排序更准。官方英文别名有精确/短语/词集覆盖层，命中直接置顶给出三段码，标 `source=official_alias`；中文通名（如「火鸡面」→ `04C?-?07`、`螺蛳粉` → `04C?-?07`）由 `zh_aliases.json` 映射到三段码，标 `source=zh_alias`，第 4/5 位仍按实物选。英文通名（如 `tom yum` → `38B?-?99` 冬阴功汤底）由 `en_aliases.json` 整词短语映射，标 `source=en_alias`。

若品名含生僻外文/别名（如 `Takana`、`Budu`、`Pearl Sago Snack`），或本地向量排序存疑，补查**官方 GET 全表别名库**（`official_cache/product.json`，26,357 行 / 84 行业，完全离线，仅英文）：
```bash
python ".../scripts/fda.py" official-search "pickled mustard" --industry 24 --limit 8
```
官方全表同样只到 Industry-Class-Product 三段，4/5 位仍须按实物选并官方 Verify。

### 第 2 步：按品名、配料、包装、pH 做归类判断
- 区分「产品本体」与「容器/包装」：如瓶装与袋装 barbecue sauce 可能分属不同 Class-Product（`37JHT02` vs `37JGT99`）。
- 区分「商业无菌 / 酸化 / 冷藏 / 干燥」等工艺，以及是否含动物源、海鲜、蔬菜、谷物等成分，避免落入错误行业。
- 核对 industry_rules.json 中 6 个已录规则行业（04/07/09/23/27/29）及 45/50/54 特殊行业；**45 无 PIC 下拉、54 为药品/膳食补充剂专用清单，严禁套通用表**；53 化妆品用 12 形态 Subclass 且 PIC 为 `-`。
- **17 行业历史条目陷阱**：本地 `parsed.json` 中 17 行业 `H/I/J/K/L/N` 类（如 `17K-50 Beef, Bologna`）来自旧版 docx，现行 PCB 仅 `A-G/M/Y`；官方 `/product/` 全表无这些 Class，`/productcode/` 实测返回 `Invalid product code`。检索结果标 `deprecated_17`，预检直接 fail，勿用。

### 第 3 步：给出五段拆解
按 `行业 2 位 + Class 1 位 + Subclass 1 位 + PIC 1 位 + Product 2 位` 拆解，逐段说明含义与依据。任何没有官方逐产品依据的位必须显式留 `?` 并按红线 1 解释。

### 第 4 步：需要官方核验时调用实时通道
```bash
python ".../scripts/fda.py" apiverify 33MHI06 --fresh   # 官方 REST API，1-2s，返回 valid/invalid
python ".../scripts/fda.py" webverify 33MHI06           # 官方 Option 4 网页，含 FINAL RESULTS 反译详情
python ".../scripts/fda.py" verify 33MHI06              # 本地预检（拼码结构检查）
```
- 若返回 `FDA Apology` / `abuse-detection-apology.html`，说明出口 IP 被 FDA 限流，**不是代码或产品码错误**；告知用户换网络后重试，不要反复刷请求。
- 官方 API 返回码：`403 = Valid product code`、`404 = Invalid product code`、`411 = 缺认证`、`400 = success`（全表 GET）。
- 通道状态会随出口 IP 的 Akamai 风控变化：2026-12-24 14:16 复测时 `POST /product/name/` 已恢复 200/400，而网页 Option 2/4 仍 `302 → Apology`。若 POST 再被拦，改用 `official-search` 查已落盘的 GET `/product/` 全表。规则字典全表见 `official_cache/{industry,class,subclass,pic}.json`（注意 subclass/pic 为全库字典，含 52A 等专属项，不能代替行业级下拉清单）。
- 不带 `--fresh` 的 `apiverify` 会命中 30 天缓存；`webcache/verify_<码>.json` 中 `official_web` 记录含完整反译详情，不要用精简的 API 结果覆盖。

### 第 5 步：输出合规提示
固定包含：五段拆解、判定依据（命中案例/官方条目/NEC 兜底）、4/5 位为何空与怎么填、本地预检 vs 官方 Verify 的边界、如涉及则需官方 Option 4 核验的提醒。

### 第 6 步：确认后的案例入库（仅当用户确认该码为最终判定）
1. 追加一条记录到本地 `fda_vec/cases.json`（含 code、desc、note，note 写清五段依据与易错点）。
2. 重跑 `python patch.py`（重建 cases 表与 FTS，约数秒）。
3. 在项目工作日志追加判定记录。也可用 `python "skill/scripts/fda.py" add-case <code> --desc "品名" --note "依据"` 一键写入并重建 FTS（自动本地预检，`--force` 跳过预检）。

## 快速命令表

脚本 `scripts/fda.py` 会自动检测并拉起 `http://127.0.0.1:8000/` 的本地服务：

| 命令 | 用途 |
|---|---|
| `fda.py lookup "PEACH OOLONG TEA"` | 本地向量检索 + 案例命中 |
| `fda.py verify 33MHI06` | 本地 7 位码结构预检与五段拆解 |
| `fda.py apiverify 33MHI06 [--fresh]` | 官方 REST API 有效性核验（异步 job） |
| `fda.py apisearch "blood/plasma"` | 官方 REST API Option 3 搜品名（POST 常被 WAF 拦，建议用下条） |
| `fda.py official-search "pickled mustard" [--industry 24] [--limit 8]` | 官方 GET 全表离线别名检索（26,357 行 / 84 行业）；网页/Excel 可调用 `/officialsearch?q=...` |
| `fda.py add-case 33MHI06 --desc "品名" --note "依据"` | 确认码一键入库 cases.json 并重建 FTS |
| `fda.py webverify 33MHI06` | 官方网页 Option 4 反译详情 |
| `fda.py bench` | 本地检索性能基准 |

## Resources

- `references/rules.md` — 7 位码结构、已核实行业清单、特殊行业规则、已核实案例速查、兜底与输出模板。
- `references/operations.md` — 目录结构、服务端点、官方 API 请求细节、常见故障与维护禁忌（含 LanceDB 清理禁忌）。
