# FDA PCB 判定规则速查

## 7 位码结构

`Industry(2) + Class(1) + Subclass(1) + PIC(1) + Product(2)`

- 行业、Class、Product 三段：本地 `parsed.json` / LanceDB `products` 表收录 13,675 条官方 Product 选项，可确定。
- 第 4 位 Subclass（包装/容器形态）与第 5 位 PIC（加工/杀菌/包装工艺）：**没有逐产品映射**，只能按实物在官方 Option 2 下拉选择，或用 Option 4 逐码验证。推导一律写 `??`，如 `16Y?-?13`。

## 通用 14 项 Subclass（多数食品行业）

| 码 | 含义 | 码 | 含义 |
|---|---|---|---|
| A | Fabric 织物/布袋 | M | Multiple Cntr 多容器/组合包装 |
| B | Ceramic/Earthenware 陶瓷/陶器 | V | Vacuum or MAP 真空/气调 |
| C | Glass 玻璃 | W | Wax 蜡 |
| D | Laminated 层压复合材料 | X | Oxygen Permeable Packaging 透氧包装 |
| E | Metal 金属 | Y | Not Elsewhere Classified 其他 |
| F | Paper 纸 | G | Plastic, Synth 塑料（软质/合成） |
| H | Nonflex Plastic 硬质塑料（瓶/罐/盒） | J | Wood 木 |

## 通用 17 项 PIC（多数食品行业）

| 码 | 含义 | 码 | 含义 |
|---|---|---|---|
| B | Raw, Fresh, Ambient 生鲜常温 | N | Heat Treated 热处理 |
| C | Raw, Fresh, Refrigerated 生鲜冷藏 | O | Pasteurized 巴氏杀菌 |
| D | Raw - Fresh, Frozen 生鲜冷冻 | P | Cultured/Cured 发酵/腌制熟成 |
| E | Commercially Sterile 商业无菌 | R | Irradiated 辐照 |
| F | Aseptic Pack 无菌灌装 | S | Ultrapasteurized 超高温灭菌 |
| H | Ntrl/Artfcl Dried 干燥 | T | Packaged Food (Not Commercially Sterile) 包装食品，非商业无菌 |
| I | Acidified 酸化 | U/W/X | 仅实验室分析（非食用） |
| Y | NEC 其他 | | |

## 特殊行业规则

- **已核实使用通用 14/17 下拉的 16 个行业**：`02, 04, 07, 09, 16, 21, 23, 24, 25, 26, 27, 28, 29, 31, 33, 37`。这只是「行业下拉规则已核实」，**不代表某具体产品 4/5 位已确定**。
- **45**：Option 2 无 PIC 下拉，Subclass 标签与通用表不同（如 `Flex Plastic - G`），不得套通用表。
- **50**：Subclass 标签略有不同（`Flex Plastic - G`），前缀与末项和通用表一致但需实测确认。
- **54**：药品/膳食补充剂专用 Subclass/PIC 清单，与通用表完全不同，严禁套用。
- **53 化妆品**：第 4 位改用 12 形态 Subclass（A 气雾剂 / B 胶囊 / C 霜 / D 液体乳液 / F 贴片 / G 膏糊 / H 粉 / I 滚珠 / J 仿真 / K 棒状 / L 片剂 / Y 其他），PIC 为 `-`。
- **industry_rules.json** 已录 6 行业（04/07/09/23/27/29）的合法 Subclass/PIC 选项；`industry_probe_notes.json` 记录官方 Option 2 抽查与例外。

## 已核实案例速查

> 客户报关案例不随本仓库分发（已脱敏排除 `cases.json` 与 `cases.lance`）。请在本地经官方 Verify 确认后，用 `fda.py add-case` 自行维护案例库。

## 判定与输出模板

1. **结论行**：给出推导码（如 `16Y?-?13`）或已核实完整码，并说明命中案例 / 官方条目 / NEC 兜底。
2. **五段拆解**：逐段写「位值 + 官方含义 + 依据」；无依据的 4/5 位写 `?` 并解释为何空、如何填。
3. **易错点**：区分包装材质、工艺、是否含特定成分、别名在 Option 3 才有的情况；必要时给相近码对照。
4. **合规提示**：本地 `pass` 仅为预检；首票完整 7 位码须经官方 Option 4 Verify 或 REST API 核验；若可能不涉及 FDA 要主动说明。

## 兜底原则

当本地表无精确条目、配料复杂或归类有争议时，优先推荐本行业对应 Class 的 `99`（N.E.C.）兜底码，并注明「按实际包装/工艺选第 4/5 位，仍需官方确认」，不要硬套相近具体产品码。
