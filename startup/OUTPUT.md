# 启动阶段的产出

这份文档给要和启动阶段对接的模块看：启动阶段跑完之后项目目录里有什么、每样东西的格式、谁在用、怎么取。步骤本身怎么走见 [README.md](README.md)。

启动阶段不针对某一个模组。下面凡是带具体名字的例子（阵营名、算子名、图层标签）都只是例子，实际内容随玩家选的那套棋和模组而定。

## 一、产出一览

项目目录下：

| 路径 | 是什么 | 什么时候有 | 下游怎么取 |
|---|---|---|---|
| `startup.json` | 启动档案：每一步的状态、结果、由谁完成、是否沿用 | 总有 | 不直接读。要查进度用 `Startup(项目).status()` |
| `package.json` | 交接包，封存后的唯一出口 | 封存后 | `startup.package.Package.open(项目)` |
| `data/victory.json` | 胜利条件、双方阵营名、回合范围、先手 | 总有 | `p.victory()`、`p.sides()`、`p.start()` |
| `data/reinforcements.json` | 增援与撤回日程 | 总有 | `p.reinforcements(side, when)` |
| `data/counters.json` | 算子印刷数值 | 总有 | `p.counters(names)`、`p.counter(name)` |
| `data/map.json` | 作战区域、各格地形、图幅叫法、格网核对结果 | 总有 | `p.map(board, hexes)` |
| `data/board.json` | 盘面读法 | 这一步有产出时 | 不直接读，经数据包（见第四节） |
| `pack/` | 项目数据包 | 没有现成数据包时新建 | `p.pack()['pack_dir']` |
| `cache/` | 下载的文件、从模组取出的初设、算子图、底图切片、模组定义摘要 | 用到时 | 不是接口，不要依赖 |
| `structured/` | 玩家或别的项目预先放的结构化文本 | 玩家放了才有 | 这是启动阶段的输入，不是产出 |

封存之后，`startup.json` 里各步结果、各文件的 SHA-256、`package.json` 和数据文件的指纹都被登记。任何一个被改动，闸门（`startup.core.gate`）和 `Package.open` 都会拒绝。

## 二、交接包 `package.json`

格式定义在 [package.schema.json](package.schema.json)，`schema` 为 `ocs.startup.package/1`。字段：

| 字段 | 内容 |
|---|---|
| `startup` | 启动档案编号（`SU-…`） |
| `series` | 规则系列资料名（`startup/series/` 下的文件名） |
| `game` | `{name}` |
| `scenario` | `{id, title}`，玩家给了哪个就有哪个 |
| `sides` | 双方阵营名，两个，取自胜利条件这一步 |
| `rules` | `series` 通规版本；`game` 专规和 `scenario_book` 剧本书（各有 `path`、`sha256`，可能有 `pages`、`url`、`same_as`）；`options` 可选规则，没读出时为 null；`options_by`、`options_candidates` 见下面约定 |
| `module` | `name`、`version`、`vassal`（模组要求的 VASSAL 版本）、`path`、`sha256` |
| `setup` | 初设存档：`source`（来自模组预置、模型生成或玩家提供）、`path`、`sha256`、`pieces`、`name` |
| `start` | `turn` 起始回合、`date` 起始回合对应的历日（`{year, month, day}`，剧本没写或旧交接包为 null 或缺省）、`last_turn` 结束回合、`first_player` 先手、`pending` 开局未决事项、`constraints` 玩家约束 |
| `entry` | 入场时点：中途入局时当前盘面的时点，从开局进场时为 null，见下面“入场时点”。这一项加入之前封存的旧包没有，按从开局进场处理 |
| `pack` | `dir`、`id`、`version`、`sha256`（清单的指纹）、`origin`（`found` 或 `created`）、`tables`（清单里登记的表名）、`sector`、`sector_sha256`、`weather`（清单 `files.weather` 指向的天气表，没有时为 null）、`weather_sha256`（天气表文件指纹，封存时登记；`p.pack()` 以 `weather_path`、`weather_sha256` 给出并核对，被改动就拒绝；这两项加入之前封存的旧包没有，按没有登记处理） |
| `data` | 四份数据文件各自的 `file`、`sha256`、`visibility`（`public` 或 `by_side`）、`source` |
| `inherited` | 从别的项目沿用的步骤 |

约定：

- `start.first_player`、`start.turn` 在剧本没有写明时为 null。启动阶段不替双方决定，由推演阶段按规则决定。
- `sides` 的次序就是胜利条件里给的次序，下游不要假设哪一方在前。
- 可选规则默认不启用。`rules.options_by` 为 `user` 时，`rules.options` 是用户确认启用的清单（可以为空）；没有 `options_by` 时，`options` 只是资料里列出的候选，不算启用，`p.memory_patch` 也不写进记忆库的 `enabled_options`。`rules.options_candidates` 是资料里列出的全部候选 `[{option, source}]`，`source` 为 `model_read` 或 `structured`，用户确认之后仍保留。是否启用由 `roles/options.py` 按 `options_by` 判断。
- 分方可见的只有增援（`by_side`）。交给某个席位的内容用 `p.for_seat(side)`，不要自己拼。

### 入场时点（`entry`）

`start` 始终是剧本起点，`entry` 是中途入局时当前盘面走到了哪里，两者不互相替代。中途入局时 `setup` 登记的就是当前盘面存档，不是剧本的预置初设。

| 字段 | 内容 |
|---|---|
| `board` | 当前盘面存档的 `path`、`sha256`、`pieces`，与 `setup` 是同一份。封存后存档被改动或覆盖，闸门会拒绝，所以登记后不要再往这个文件里存盘 |
| `turn`、`sop`、`node` | 当前回合；当前节点（时序表 `memory-design/sop.csv` 的 `sop`）及其名称 |
| `first` | 本回合先手。还没决定时为 null，来源写 `undecided`；过了先手节点就必须有值 |
| `weather` | 本回合天气（文字或对象）。null 时看来源：`not_due` 还没到天气节点，`unknown` 待核 |
| `settled` | 已结算到哪个回合；没有已结算的回合时为 null。不声明时按当前回合的前一回合，来源写 `derived` |
| `pending` | 当前待决或反应：`[{text, actor, choice}]`，后两项可省。空列表是确认没有，null 是未知。属公共资料，只写双方都看得到的事实 |
| `unknown` | 明确标为未知的项，只可能是 `weather`、`pending` |
| `unchecked` | 回合、节点里存档读不出、因而没能核对的项及原因 |
| `sources` | 每一项的来源：`{by, detail, source, confirmed_by}` |

`sources` 的 `by`：`save` 工具从存档读出，`host_read` 宿主读盘后注入，`player` 用户声明，`model_read` 模型读图（必带 `source` 和 `confirmed_by: player`，没有用户确认的不会进包），`scenario` 剧本规定的先手，`derived` 推算，另有 `undecided`、`not_due`、`unknown`。

谁在用：

- 角色入口 `roles/entry.py` 的 `enter(start=...)` 用 `p.entry_start()` 的 `turn`、`sop`、`first`。没有中途信息时返回 None，照剧本开局点入场。
- `weather`、`settled`、`pending` 随 `p.entry()` 和 `p.for_seat(side)['entry']` 给出。`pending` 由角色入口（`roles/entry.py` 的 `note_entry`）经调度器的可信更新登记；`weather`、`settled` 调度器还没有登记入口，入场时只在返回的 `unapplied` 里列明。

**从存档读得出什么**　都不启动 VASSAL。节点取自存档的回合轨，要求数据包有 `clock`。回合取自日期轨上回合、月份标志的位置，要求有日期轨资料（数据包日历表的 `track`，或执行器资料里与本模组相符的那份）、标志名、剧本起始历日和结束回合；在回合结束节点上不判断回合。先手、天气、待决没有通用读法。

**宿主注入读盘结果**　上面读不出的，宿主可以自己读盘（例如经已获准的离屏引擎），把结果放在项目目录的 `structured/point.json`：

```
{"sha256": "所读存档的指纹", "by": "用什么读的", "turn": 3, "sop": 9, "first": "阵营", ...}
```

`sha256`、`by` 必给，其余写读得出的几项，写法与上表相同。指纹不是当前盘面的不采用；与存档直接读出的不符时报错。注入的值与存档读出的值同样用来核对用户和模型的说法。

读取方法和可见范围的完整表在 [README.md](README.md) 的“存什么、读什么”一节。

## 三、四份数据文件

每一份都可以由 `structured/<同名>.json` 直接提供，格式与下面相同。来自剧本书的每一项都带 `source`（`page` 或 `ref`）。

### `data/victory.json`

```
{
  "sides": ["阵营一", "阵营二"],
  "conditions": [{"side": "阵营 | public | null", "level": "胜利等级", "text": "条文",
                  "check": "可由程序判定的条件，可省", "source": {"page": 0}}],
  "turns": {"first": 起始回合, "last": 结束回合},
  "start_date": {"year": 年, "month": 月, "day": 日, "source": {"page": 0}},   起始回合对应的历日，剧本没写时没有这一项
  "first_player": "阵营名，或 null",
  "options": [...], "pending": [...], "constraints": [...], "notes": ...
}
```

`turns` 及其后各项可缺。

### `data/reinforcements.json`

```
{"rows": [{"when": "回合或日期", "side": "阵营", "kind": "arrival | withdrawal",
           "units": [{"name": "模组里的算子名", "count": 1}],
           "entry": "入场位置", "condition": "条件，可省", "source": {"page": 0}}]}
```

剧本确实没有增援时是 `{"rows": [], "none": true, "source": {...}}`。

### `data/counters.json`

```
{"items": {"<算子名小写>": {"name": "算子名", "kind": "类别", "values": {...},
                            "source": "model_read | player | structured", "note": ...}}}
```

- 只含初设和增援里出现的算子，不是模组的全部算子。
- `kind` 和各类别必填的 `values` 字段由规则系列资料（`startup/series/<系列>.json` 的 `counter`）规定。OCS 的类别是 unit、hq、air、ship、supply、transport、marker、other。
- 正反面数值不同时，`values` 里分 `front`、`back` 两个对象。

### `data/map.json`

```
{
  "areas":  [{"map": 地图名, "board": 图板名, "box": [x0, y0, x1, y1], "source": {...}}],
  "hexes":  {"<键>": {"board": 图板名, "hex": "印刷格号", "terrain": 地形,
                      "features": [...], "sides": {方向: 格边地形}}},
  "tiles":  {...},                读过的切片
  "terrain_extra": [{"name": 专规新增的地形, "source": {...}}],
  "labels": [...],                各图幅的格号前缀
  "grid": {...}, "grid_check": {...}     格网表和对照印刷格号的结果
}
```

- 地形名取自规则系列资料的地形表，加 `terrain_extra`。
- 这份地图是按“算子名、印刷格号”登记的，与数据包里 `hexes.json`（按存档里的算子编号登记并带格边）格式不同，二者没有互相转换。

## 四、数据包

推演阶段的盘面读取、规则查表都从数据包取。`p.pack()` 给出目录。分两种情况：

- **找到现成的**（`origin: found`）：`perception/packs/` 或查找目录里为这个模组、这个版本准备的数据包。启动阶段原样使用，不改它。
- **新建的**（`origin: created`）：项目目录下的 `pack/`。内容如下。

### 新建的数据包里有什么

| 文件 | 内容 | 条件 |
|---|---|---|
| `pack.json` | 清单 | 总有 |
| `owners.json` | 算子名到阵营、类别的归属表，取自 `data/counters.json` | 总有 |
| `grid.json` | 格网表：模组自带的图板、分区、六角格网和编号规则，加图幅叫法和对照印刷格号的结果 | 模组有带编号的六角格网 |
| `counters.json`、`hexes.json` | 算子表和格表 | 有为本局初设标定的区域文件 |

规则参数、天气、日历、运输网这些表新建时没有，对应的查询会报 `missing_pack_table`。

### `pack.json` 里启动阶段写的字段

| 字段 | 内容 | 谁在用 |
|---|---|---|
| `id`、`version`、`title`、`module`、`ruleset`、`source` | 标识。`id` 同时是 ctx 的 `pack_id` 和 `module_id` | `turn_tools`、`p.binding()` |
| `sides` | `{阵营: {"owners": [阵营], "supply": 补给标记的算子名, "transport": 运输算子定义里的归属标记, "transport_counters": {"trucks": 算子名, "wagons": 算子名}}}`。后三项来自盘面读法，可缺。`transport_counters` 是缴获对方运输点后换用的己方算子，按夺取表的列名分列；没登记时遇到缴获运输点会在掷骰前拒绝 | `perception/reader.py`、`memory/batch.py`、`vassal/board.py` |
| `maps.main` | 主图：初设里算子最多的那张地图 | 同上 |
| `files` | 表名到文件名 | `perception/base.py` |
| `grid` | `adapter: vassal_grid`、`map`、`layout`（初设存档里的图板布局，作缺省） | `perception/reader.py`、`vassal/board.py`、`memory/batch.py` |
| `clock` | `row_prefix`（存档里回合钟那一行的开头）、`nodes`（项数） | `vassal/board.py`、`perception/reader.py`、`memory/batch.py` |
| `board` | 盘面读法，见下 | `vassal/board.py`，供 `actions.py`、`field_ops.py` 等 |

`clock` 只在模组自带一个回合钟、只有一层、各项与标准时序表（`memory-design/sop.csv`）逐项一致时才写。没有 `clock` 的数据包，存档里读不出阶段，阶段以调度自己的记录为准。

### 盘面读法（`data/board.json`，写进 `pack.json` 的 `board` 和 `sides`）

`data/board.json` 的格式：

```
{"board": {...}, "sides": {阵营: {"supply": ..., "transport": ..., "transport_counters": {"trucks": ..., "wagons": ...}}}, "unknown": ["没填的项及原因"]}
```

`board` 里的各项都可缺。缺哪一项，执行器就读不出对应的状态，或不放行对应的动作：

| 项 | 内容 | 缺了会怎样 |
|---|---|---|
| `layers` | 图层标签对应的状态名和取值：`{label, key, values}`，可加 `name`（算子名正则）、`supply`（只对补给标记）、`trait`（图层定义里含这段文字）限定适用范围。`values` 是各档的值，或 `"images"`（一档一张图，值为 1 到档数） | 算子的状态层读不出 |
| `props` | 动态属性对应的状态：`{prefix, key, values}`，`values` 为 `range` 或 `bool` | 步损等读不出 |
| `transport` | 多点运输算子：`points`、`per_point`、`total` 三个状态名，`max_points` | 多点运输算子的合计装载算不出 |
| `supply_tokens` | 一枚补给标记各档代表的数量 | 调补给不放行 |
| `markers` | 可随手放置、移除的通用标志名（正则） | 放、撤标志不放行 |
| `placed` | 新放一枚标志时它带的状态层：`{name 或 supply, key, values, index, start}` | 新放的标志没有状态层 |
| `status` | `dg`、`oos`、`trainbusting` 标志的算子名开头。一个字符串（可带 `{side}`），或 `{阵营: 开头}` | 对应的状态认不出 |
| `fort` | 工事标志：`name` 算子名开头、`label` 记等级的图层标签 | 工事等级一律读成 0 |
| `passive` | 格内不算战斗单位的标志名（正则） | 格里出现这些标志时按“未归类算子”处理 |
| `track` | 日期轨上的 `turn`、`month` 标志名 | 回合结束推进日期不放行 |
| `unsafe_menu` | 不许自动触发的右键命令 | menu 动作一律不放行 |
| `cleanup` | `{阵营: [清理阶段要触发的全局命令]}` | 清理动作不放行 |

状态名（`key`）是执行器约定的词，不是模组的词。目前用到的有：`mode`（combat、move）、`active`、`reduced`、`fueled`、`limited`、`level`、`hits`、`T`、`load_per_point`、`transport_points`、`losses`、`show_loss`。

现成的完整例子：`perception/packs/gbii-cb-6.22.0/pack.json`。

**核对到什么程度**　模型填的每个名字（图层标签、属性名、算子名或其开头、正则、全局命令、归属标记）工具都对着模组里扫出的定义核对，模组里找不到的拒收。工具不核对含义：某个图层到底代表什么状态、每一档代表多少，是模型对照专规判断的。用 `structured/board.json` 提供时只核对格式。

**用了现成数据包时**　这一步跳过，不产出 `data/board.json`。盘面读法以那份数据包的清单为准；它没有 `board` 一节时，上表“缺了会怎样”全部适用。

## 五、下游的取法

```python
from startup.package import Package
p = Package.open(项目目录)            # 未完成、被改动、指纹不符时抛错

ctx.update(p.binding())               # module_id、scenario_id、pack_id、pack_version、rules_rev
k = p.pack()                          # pack_dir、sector_path、id、version、tables

# 回合查询工具
turn_tools.run(name, ctx, args, source, pack_dir=k['pack_dir'])

# 执行器读盘面：先指定数据包，之后 Board、Field、Plan 用到的名字都从它取
from perception import base
import board
board.use_pack(base.Pack(k['pack_dir']))
```

`vassal/board.py` 对外给的取参函数：`sides()`、`supply()`、`supply_of(side)`、`transport_mark(side)`、`transport_counter(side, column)`、`tokens()`、`markers()`、`passive()`、`status(kind, side)`、`fort()`、`placed(name)`、`track()`、`unsafe_menu()`、`cleanup()`、`main()`，以及格号换算 `hexpoint()`、`printed()`、`distance()`、`ring()`。没有调用 `use_pack` 时，它按执行器配置的模组去找对应的数据包。

对局里登记启动档案用 `p.ref()`（编号、项目目录、封存指纹）。接记忆库用 `p.memory_patch(state)`（可选规则只写用户确认的），由 `loop/wire.py` 调用一次。

## 六、目前下游拿不到的

对接时要自己处理或等后续补上的：

- 交接包里没有盘面读法这一项。`data/board.json` 的指纹只登记在 `startup.json` 这一步的结果里；下游经数据包清单读它，清单的指纹在交接包的 `pack.sha256` 里。
- 新建的数据包没有规则参数、天气、日历、运输网、地形效果表。
- `data/counters.json`、`data/map.json` 与数据包的 `counters.json`、`hexes.json` 格式不同，没有转换。执行器的 `Field` 需要的区域文件（格、格边、算子与编号的对应）不由启动阶段产出，只在已有标定好的 `sector.json` 时带上它的路径。
- 模组没有回合钟、或回合钟与标准时序不一致时，没有 `clock`。
- 日期轨各格的坐标（回合结束时把回合、月份标志挪到哪里）不由启动阶段产出。
- 盘面读法的含义没有第二道核对。
- 中途入局时，本回合先手、天气、当前待决从存档里读不出，靠用户声明、模型读图或宿主注入，工具不能核对。为剧本初设标定的 `sector.json` 与当前盘面指纹不同，不会带上。
- 在这一步加入之前就已封存的启动档案没有 `data.board`，照封存时的样子继续可用。
