# 盘面读取与计算

把一份 VASSAL 存档读成结构化事实，再用“盘面 + 数据包”算出控制、移动、补给、战力等结论。全部只读，不写任何存档。

逻辑里没有模组专属内容。地形费用、算子数值、天气表、运力格位、阵营标记都在数据包 `packs/<id>/` 里；没有数据包的模组只能读原始盘面，其余能力在覆盖清单里列为缺项。

## 调用

```
set PYTHONUTF8=1
python -B perception/cli.py <命令> ...        # 结果是 JSON；失败写 stderr，退出码 2
```

| 命令 | 用途 |
|---|---|
| `read <存档> [--hex --side --category --name --id --viewer --summary]` | 全部算子的位置、堆叠、图层、遮蔽状态。`--viewer` 给出某方视角，对方遮蔽的算子不透露身份。格网算得出格号的都给；算子带 `hex_uncollated: true` 表示格号来自没有和印刷地图对照过的图幅：图幅在 `grid.json` 里标了 `verified: false`，或不在清单 `grid.calibrated` 的范围里（按缺省布局算，图板挪了位置也跟着图板走）。没有格号的只剩不在任何图板格上的算子 |
| `--pack <id> counters [--name]` | 已登记的印刷数值 |
| `--pack <id> hexes [--hex]` | 已数字化的格、格边及其费用 |
| `weather <存档> [--month --day]` | 当前地面与飞行条件、该状态的效果、指定日期的天气概率 |
| `control <存档> [--hex]` | 占有方、ZOC、堆叠 RE、工事 |
| `moves <存档> <算子> [--target] [--state mud]` | 本段可达格、MP、路径、能否合法停留 |
| `reach <存档> <算子> [--legs 1,1｜two_turns] [--mode]` | 多段可达，标明最早在第几段到达 |
| `supply <存档> <阵营>` | 补给堆、HQ 投送、各单位的在图补给和追补给线 |
| `transport <存档>` | 铁路/海运运力点数、运输车辆、补给堆、铁路终点 |
| `air <存档> <阵营> [--hex]` | 各机的航程覆盖、战斗机巡逻区 |
| `strength <存档> <格> <进攻方>` | 攻守战力区间、AR、地形、CRT 概率（调用 `analysis_tools`） |
| `directions <存档> <方案.json>` | 按方向汇总兵力、补给、运输。接受方向台方案或 `examples/directions.json` 的简表 |
| `traffic <存档> <阵营> [--mob --source --legs]` | 连通、瓶颈格与瓶颈格边、接触线、侧翼威胁 |
| `calendar <存档> [--year] [--support --side --since]` | 到达表汇总；`--support` 输出记忆库 `support.csv` 的 arrival 行 |
| `diff <前存档> <后存档>` | 移动、状态、增减、消灭、格易手、补给增减、天气变化 |
| `triggers <存档> <触发表> [--before 存档｜--known 事实.json]` | 事实值、触发项、调度器报回 |
| `query <存档> <请求.json>` | 按层级取态势 |
| `coverage [存档] [--vmods 目录]` | 数据覆盖、各能力状态、缺项、本机模组有无数据包 |

算子可用数据包里的别名（如 `ID162`）或 VASSAL 算子 ID。

## 结果格式与证据分类

每个结果是 `ocs-perception/result/1`：`tool`、`snapshot`（存档 sha256 与阶段）、`pack`（用到的数据文件、版本、sha256）、`result`、`evidence`。

`evidence.basis` 给 `result` 的每个顶层字段标一类：

- `observed` 存档直接读数
- `module_data` 数据包里的印刷资料
- `derived` 由前两类按列明的规则条号算出
- `inferred` 含假设（如假设的天气、按番号估的规模、多段可达的时序）
- `unknown` 取不到，值为空

`evidence.rules` 是规则条号，`assumptions` 是算法前提，`gaps` 是本次结果的缺口。`base.check_result` 检查这些是否齐全。未知一律显式列出，不用默认值代替。

错误：`{"ok": false, "error": {"code", "message", ...}}`。代码有 `bad_request`、`unreadable`、`no_pack`、`not_covered`（超出数据范围）、`adapter`（如存档有遮蔽算子）、`unknown_level`、`not_in_level`、`missing_focus`。

## 给调度器的事实和唤醒

触发表见 `examples/triggers.json`（`ocs-perception/triggers/1`）。`facts` 声明要盯的事实，`triggers` 把变化对到要唤醒的事项和要失效的计划。

事实种类：`holder count unit_hex unit_state present supply_T dead phase weather flight`（只需存档），`stack_re odds reachable supplied`（需规则计算，超出数据范围时列入 `unknown`，不触发）。

条件：`changed becomes leaves eq ne lt le gt ge drop_by rise_by unknown`。数值比较类只在由不成立变成立时触发，`repeat: true` 可改为每次成立都触发。没有上一份盘面时，变化类条件不触发。

输出的 `report` 就是 loop 的报回字段：`facts`（事实名→值，对应事项的 `watch`）、`invalidate`（计划键）、`events`（`trigger:<id>@<存档 sha 前 12 位>`）。`wake` 是触发表里写的待唤醒事项。

## 分层查询

请求见 `examples/query-L1.json`、`query-L4.json`（`ocs-perception/query/1`）：`level`、`side`，可选 `focus`、`want`、`plan`、`year`、`first`、`legs`、`budget`。

各层可取的分节：

- L4：clock coverage weather forces directions arrivals transport
- ORG：clock coverage forces directions transport arrivals
- L3：clock coverage weather directions supply traffic air arrivals
- L2：clock coverage weather control supply traffic air directions
- L1：clock coverage weather control strength moves supply air reach
- L0：clock coverage units control moves

越层要分节报 `not_in_level`。单个分节失败进 `unavailable`，其余照常返回。`budget` 是紧凑 JSON 的字符数上限，超出时从低优先级分节开始略去并列在 `omitted`，`clock` 和 `coverage` 始终保留。

## 数据包

```
packs/<id>/pack.json        模组名、适配器、阵营标记、分类规则、格网校准、回合表、盘面读法（board 一节，vassal/board.py 用：图层标签对应的状态和取值、通用标志名、补给标记的数量档）
          rules.json        带条号的规则参数（堆叠上限、补给距离、段比例预设等）
          counters.json     算子印刷数值
          terrain.json      移动与战斗地形效果表
          hexes.json        格与格边
          weather.json      天气状态、天气表、记录板格位
          transport.json    运力格位与标志
          calendar.json     到达表图名规则
          grid.json         格网表：模组自带的图板、分区、六角格网和编号规则，加各图幅的叫法（vassal/hexgrid.py 生成和使用）
          gaps.json         已知缺项
```

每个文件带 `schema`、`version`、`source{origin, method, verified}`，缺了会被拒绝。存档按模组名匹配数据包，版本只作优先；快照里同时记数据包的模组版本和存档自报的版本。

更新方式：改数据文件并提高该文件的 `version`，不用改代码。结果里的 `pack` 戳带每个文件的 sha256，可据此判断旧结果是否过期。给新模组加支持就是新建一个数据包目录。

### gbii-cb-6.22.0 的来源

| 文件 | 来源 | 状态 |
|---|---|---|
| terrain | 模组内 `CB Movement TEC.jpg`、`CB Combat TEC.jpg` 人工转录 | 全表；与 `vassal/sector.json` 已验收的费用逐条对过 |
| weather | `CB Weather Table.jpg`、`CB Turn Track.jpg` | 天气表 26 行全；记录板格位只有 Dry、Air Ops、10 月 1 日经存档验证，其余标 `verified: false` |
| transport | `buildFile.xml` 的 Rail/Sea Cap 区域 | 14 个格位、4 种标志 |
| calendar | 存档里的到达表图名 | 只有按月汇总；撤回、补给到达为空 |
| counters、hexes | `vassal/sector.json`（玩家核对过的 B20.25 桥头） | 26 枚算子、15 格、19 条格边 |
| rules | OCS v4.3 系列规则，条号经 `memory/cli.py search` 核对 | — |

VMOD 和存档里没有算子印刷数值，也没有地形数据，所以 counters 和 hexes 只有上面这一小块。`sector.json` 更新后须重新生成这两个文件并提高版本。

## 当前覆盖边界

以 `coverage` 的输出为准。T1 样例存档上：

- 读取：4358 枚全部读出。格号只校准了 GB West 三张图；主图上 1068 枚地面和空中算子里有 407 枚只有像素坐标。
- 印刷数值：主图 829 枚地面算子登记了 16 枚，95 枚空中算子登记了 19 枚。
- 地形：318 个有算子的格里 9 个有地形数据。
- 规则计算只在这 15 格内、对登记了数值的算子有效。区外的格报 `not_covered`，区内未登记的算子列在 `gaps` 里且不计入 ZOC、战力和堆叠。
- 存档里有遮蔽算子时可以读盘面，规则计算会拒绝（`vassal/board.py` 不支持）。
- 其他模组没有数据包：`read`、`diff` 可用但阵营、格号、分类全为未知，其余命令报 `no_pack`。

未建模：燃油与补给可付性、模式切换、反应与拦截、6.1c 最少移动一格、专规天气效果、铁路公路网络、撤回与补给到达、空运和空降、炮击支援。各工具在 `assumptions` 和 `gaps` 里分别写明。
