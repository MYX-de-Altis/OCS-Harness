# 启动阶段

每个项目在进入推演循环之前，必须先完成一次启动阶段。它查清“哪套棋、哪个剧本”以及推演要用的全部资料，封存成一份交接包。没有封存的交接包，调度器不建局，角色入口也进不去。

本目录不调用模型，也不自己上网找资料。它像调度器一样一次只给一条指令：问玩家的、让模型去找或去读的，做完后报回，由这里核对和登记。

## 步骤

| 顺序 | 步骤 | 谁来做 | 做法 |
|---|---|---|---|
| 1 | `game` 哪套棋 | 玩家 | 必答 |
| 2 | `scenario` 哪个剧本 | 玩家 | 必答。给编号、名称或两者。从中途进入时同时在 `current` 给当前盘面存档 |
| 3 | `rules.game` 专规 | 模型 | 先在项目目录和查找目录的候选文件里确认。都不是就下载到 `cache/rules/` 再报回，并给出来源 |
| 4 | `rules.scenario_book` 剧本书 | 模型 | 同上。剧本就在专规里时回 `same_as` |
| 5 | `module` 模组 | 玩家，其次工具，最后模型 | 玩家给路径。玩家回 `skip` 则在项目目录和查找目录里按模组自述的名称找：唯一就用，多个让玩家选，没有就让模型从 VASSAL 官网模组库下载到 `cache/modules/` |
| 6 | `setup` 初设 | 工具，其次模型 | 模组的预置初设里有唯一对得上剧本的就取出来。对不上时让模型对照剧本书挑；确实没有，就由模型按剧本书写出“哪枚算子放在哪里”，工具用 VASSAL 引擎生成存档。玩家给现成存档也可以。登记了当前盘面存档时直接用它，不取预置初设 |
| 7 | `data.victory` 胜利条件 | 模型 | 读剧本书。同时给出双方阵营名、回合范围、起始回合对应的历日（`start_date`，天气表按日期分行要用）、先手、选用规则、开局未决事项。先手由掷骰决定时写 null，启动阶段不代定；起始日期剧本没写也写 null，不推算 |
| 8 | `data.reinforcements` 增援 | 模型 | 读剧本书。单位名必须是模组里的算子名 |
| 9 | `data.counters` 算子数值 | 模型，读不出转玩家 | 只读初设和增援里出现的算子。工具把算子图片取到缓存，分批交给模型读。读不出的转给玩家，不允许猜 |
| 10 | `data.map` 地图地形 | 模型 | 模型先按剧本书划定作战区域，同一次请求里报各图幅的格号前缀（`labels`，与模组前缀相同可省）；工具把底图切成小块，分批交给模型读格号和地形，每块切片至少两个格要带格心位置 `at`。坐标换格号不由模型算：工具按模组自带的格网定义（图板、分区、六角格网、编号）生成格网表，`at` 只用来核对模组格网与印刷格号是否一致，结果按图幅记在格网表里（`verified`、`check`），不一致不拒收、只标记 |
| 11 | `data.board` 盘面读法 | 工具，其次模型 | 模组里哪个图层是什么状态、各种标志和补给标记叫什么、清理用哪些全局命令。有 `structured/board.json` 就用它；已有现成数据包、或模组读不出算子定义时跳过；否则工具把模组里扫出的图层、属性、右键命令、全局命令、原型名和全部算子名写成证据文件交给模型填。模型填的每个名字工具都对着证据核对，模组里找不到的拒收；确定不了的项不填，写进 `unknown` |
| 12 | `pack` 数据包目录 | 工具，多个时问玩家 | 在查找目录和 `perception/packs/` 里找为本模组这一版本准备的数据包（`pack.json` 的 module 名称和版本相同）。唯一就用，多个让玩家选，没有就在项目目录里新建 `pack/`。同时找为本局初设标定的区域文件 `sector.json`（`setup_sha` 与初设相同）；新建数据包且有区域文件时，用 `perception/gen_pack.py` 生成算子表和格表 |
| 13 | `entry` 入场时点 | 工具判断；中途入局时问玩家，可转模型 | 从开局进场时自动跳过。中途入局时收集当前回合、节点、先手、天气、已结算回合、当前待决，并与存档核对，见下面“中途入局” |
| 14 | `options` 可选规则 | 玩家 | 默认都不启用。胜利条件一步读到的清单只是候选，列给玩家：回 `options` 列出要启用的（都不启用写空列表），或回 `later: true` 先不定，只留作候选。资料里没有列出时自动跳过 |
| 15 | `memory` 封存 | 工具 | 写出交接包 `package.json`，置为就绪 |

第 7 至 11 步，项目目录里有结构化文本时直接采用，不再读图、读模组：`structured/victory.json`、`reinforcements.json`、`counters.json`、`map.json`、`board.json`，格式与对应步骤的报回格式相同（`map.json` 须写 `complete: true`）。

每条来自剧本书的内容都要带出处页码。所有文件登记 SHA-256，封存后任何一个被改动，闸门都会拒绝。

## 中途入局

登记当前盘面存档有三处：回答“哪个剧本”时带 `current`，挑初设时给 `vsav` 并写 `current: true`，或随时用命令 `current`（封存之前）。没有登记、但玩家提供的初设存档读出的时点晚于剧本起点时，也按中途入局处理。玩家提供的初设读不出时点时按开局处理，没核对的原因记在这一步的 `note` 里。模组预置的和按剧本书生成的初设一律是开局。

`entry` 这一步的走法：

1. 工具先从存档读当前节点和回合（不启动 VASSAL），列在指令的 `from_save`；读不出的和原因列在 `unread`。
2. 问玩家（`ASK`）。`missing` 是还缺的项。回合、节点必须有；过了先手节点必须有先手（剧本规定了该回合先手的自动补上）；过了天气节点必须有天气；待决总要答，没有就写空列表。天气和待决确实不知道的写进 `unknown`。
3. 玩家回 `read`（`true` 或截图路径列表）时转给模型读图（`READ`），每项要带出处，读不出的写进 `unknown`。读出的值再列给玩家，回 `confirm: true` 才算数，有错的同时给正确的值，写 null 去掉一项。
4. 任何人给的值与存档读出的不符，都报出哪一项、存档读出什么、给出的是什么，指令保持未结。工具不择一：由玩家更正说法，或用 `vsav` 换成正确的存档。换存档后，初设、算子、数据包和本步按新盘面重做，已读过的算子数值保留。

中途的当前盘面不会被别的项目当作初设沿用。

## 命令

```
python -B startup/cli.py init    项目目录 --search 另外的查找目录
python -B startup/cli.py next    项目目录            # 取当前指令
python -B startup/cli.py report  项目目录 结果.json   # 报回，结果里的 id 与指令相同
python -B startup/cli.py status  项目目录
python -B startup/cli.py verify  项目目录            # 是否可以进入推演
python -B startup/cli.py fetch   项目目录 URL --kind rules|modules   # 下载到项目缓存
python -B startup/cli.py adopt   项目目录 另一个项目   # 沿用别的项目已完成的步骤
python -B startup/cli.py current 项目目录 存档.vsav    # 登记或更换当前盘面存档（中途入局，封存之前）
python -B startup/cli.py read    项目目录 读取项 [--side 阵营]        # 推演阶段读取
```

各步骤的产出格式和下游怎么取，见 [OUTPUT.md](OUTPUT.md)。

指令种类：`ASK` 问玩家，`LOCATE` 找文件，`FETCH` 下载，`CHOOSE` 挑预置初设，`GENERATE` 按剧本书生成初设，`AREA` 划作战区域，`READ` 读图或读书，`DONE` 完成。

## 跨项目沿用

每个项目都有自己的 `startup.json`，不能省。`adopt` 只在前提相同时沿用，并记下来源：

- 同一套棋：专规、剧本书、模组
- 同一个模组文件：算子数值、地图地形
- 同一套棋的同一个剧本：初设、增援、胜利条件

沿用的文件仍要存在且指纹未变。沿用之后，新剧本用到而旧项目没读过的算子会继续交给模型补读。

## 存什么、读什么

启动阶段存下的内容只有一个出口，推演阶段只从这个出口读。

**存**　项目目录下：

| 文件 | 内容 |
|---|---|
| `startup.json` | 启动过程：每一步的状态、结果、由谁完成、是否沿用 |
| `package.json` | 交接包，格式见 [package.schema.json](package.schema.json)：游戏、剧本、双方阵营、规则组合、模组、初设、起始时点、四份数据文件的指纹和可见范围 |
| `data/victory.json`、`reinforcements.json`、`counters.json`、`map.json` | 四份数据 |
| `data/board.json` | 盘面读法（有产出时）。新建数据包时写进 `pack/pack.json`，推演阶段从数据包取 |
| `pack/` | 没有现成数据包时新建的项目数据包 |
| `cache/` | 下载的文件、从模组取出的初设、算子图、底图切片 |

**读**　一律经 [package.py](package.py) 的 `Package`，不直接打开上面的文件：

```python
from startup.package import Package
p = Package.open(项目目录)          # 未完成、被改动、指纹不符时抛错
```

| 读取项 | 可见范围 | 方法 | 内容 |
|---|---|---|---|
| summary | 公共 | `p.summary()` | 游戏、剧本、阵营、模组、起始时点、各数据的来源 |
| rules | 公共 | `p.rules()` | 通规版本、专规、剧本书、选用规则 |
| module | 公共 | `p.module()` | 名称、版本、所需 VASSAL 版本、路径、指纹 |
| setup | 公共 | `p.setup()` | 初设存档及其来源 |
| start | 公共 | `p.start()` | 起始回合、结束回合、先手、开局未决事项、玩家约束 |
| entry | 公共 | `p.entry()`、`p.entry_start()` | 中途入局的入场时点及各项来源；从开局进场时为 None。`entry_start()` 给角色入场用 |
| victory | 公共 | `p.victory()` | 胜利条件 |
| counters | 公共 | `p.counters(names)`、`p.counter(name)` | 算子印刷数值 |
| map | 公共 | `p.map(board, hexes)` | 格的地形、作战区域 |
| pack | 公共 | `p.pack()` | `pack_dir`、`sector_path`、清单的 id 和 version、已有的表、天气表 `weather_path` 及封存时登记的指纹 `weather_sha256` |
| reinforcements | 分方 | `p.reinforcements(side, when)` | 该方看得到的增援与撤回 |
| 席位整包 | 分方 | `p.for_seat(side)` | 一个席位可以带走的全部：公共资料加本方的分方资料 |

### 给 turn_tools 和 perception 的入参

[回合查询工具](../turn_tools/README.md)和 [gen_pack.py](../perception/gen_pack.py) 原先要宿主在首次使用时向玩家询问两个路径。现在由启动阶段确定，从交接包取：

```python
k = p.pack()
ctx.update(p.binding())      # module_id、pack_id、pack_version、rules_rev、scenario_id
turn_tools.run(name, ctx, args, source, pack_dir=k['pack_dir'])
if k['sector_path']:
    gen_pack.generate(sector_path=k['sector_path'], pack_dir=项目内的某个目录)
```

- `binding()` 的 `module_id`、`pack_id` 都取数据包清单的 `id`，`pack_version` 取清单的 `version`。`turn_tools` 查表时会核对这三项，不一致就报 `pack_mismatch`。
- `sector_path` 为 `None` 表示本局没有标定过的区域文件，此时不要调用 `gen_pack`。
- 清单和区域文件的指纹都登记在交接包里，封存后被改动时 `p.pack()` 和闸门都会拒绝。
- 天气表（清单 `files.weather`）的路径和文件指纹也在封存时登记（交接包 `pack.weather`、`pack.weather_sha256`，没有天气表时为 null），被改动时 `p.pack()` 拒绝。宿主由 `host_adapter/weather_pack.assemble` 据此装配天气节点的入参；旧交接包没有这两项时 `p.pack()` 不带 `weather_path`，天气节点给出待核缺口。
- 新建的项目数据包只有清单、算子归属表和格网表 `grid.json`（模组有带编号的六角格网时），外加由区域文件生成的两张表。格网表供 `perception/reader`、`vassal/board.py` 做坐标与格号的换算、相邻和距离（`vassal/hexgrid.py`），任何模组都一样。玩家直接给了结构化地图时没有读图这一步，格网表仍会生成，但标为未对照印刷格号。规则参数、天气、日历、运输网这些表没有数据，对应的查询会报 `missing_pack_table`。
- 盘面读法由第 11 步得出（`structured/board.json`，或模型对照模组填写），存为 `data/board.json`，建数据包时写进 `pack.json`，执行器（`vassal/board.py`，供 `actions.py`、`field_ops.py` 等使用）从数据包取。格式：`{"board": {...}, "sides": {阵营: {"supply": 补给标记的算子名, "transport": 运输算子定义里的归属标记}}}`，各项都可缺。`board` 里可写的项：
  - `layers`、`props`、`transport`：图层标签或属性对应的状态名和取值，多点运输算子的装载算法。
  - `supply_tokens`：一枚补给标记能表示的数量档。
  - `markers`：可随手放置、移除的通用标志名（正则）。`placed`：新放一枚标志时它带的状态层。
  - `status`：DG（`dg`）、断补（`oos`）、炸轨（`trainbusting`）标志的算子名开头，`{side}` 换成阵营名；标志名里的阵营叫法与剧本的阵营名不同时写成 `{阵营: 开头}`。`fort`：工事标志的名字开头和记等级的图层标签。`passive`：格内不当作战斗单位的标志名（正则）。
  - `track`：日期轨上回合（`turn`）、月份（`month`）标志的算子名。
  - `unsafe_menu`：不许经 menu 动作触发的右键命令；没写时 menu 动作一律不放行。`cleanup`：各阵营清理阶段要触发的全局命令。
  - 现成的例子见 `perception/packs/gbii-cb-6.22.0/pack.json` 的 `board` 和 `sides`。

`p.ref()` 是登记到对局里的引用（编号、项目目录、封存指纹），凭它可以再次打开并确认是同一份。`p.memory_patch(state)` 把启动成果写成记忆库补丁，接记忆库时由 `loop/wire.py` 调用一次，只写该库视角一方可见的内容。

## 闸门

- 调度器 `Scheduler.init` 要求配置里有 `startup`（项目目录），并核对交接包。所有建局入口（`loop/cli.py` 的 init、link、start，会话装配）都经过这里。命令行可用 `--startup 项目目录`。会话装配默认以会话目录为项目目录。
- 对局状态里记着启动档案的编号和封存指纹。

## 尚未做到的

- 找下载地址由模型完成，这里只给出站点提示（[series/ocs.json](series/ocs.json) 的 sources）和下载工具，没有核对下载内容是否确为该游戏的专规。
- 生成初设只做“在底稿上清空指定地图、再放算子”。算子的面、步数损失、叠放顺序、隐藏状态等没有处理。格号要用模组自己的叫法（例如 `CB K20.25`），写错时报错信息里会列出相近的名称。
- 地图靠模型逐块读图。整张大图的块数很多，作战区域划得越准越省。读出的地形没有第二道核对。
- 记忆库对没有专用读法的模组用通用读法：能录入规则组合、战役、增援日程和本方算子清单，格号按数据包的格网表算。当前阶段只在模组自带回合钟、且各项与标准时序表（`memory-design/sop.csv`）逐项一致时读得出（新建数据包时写进 `pack.json` 的 `clock`）；模组没有回合钟，或回合钟分层、次序不同的，存档里读不出阶段。盘面读法由模型对照模组定义填写，工具只核对名字出自模组，不核对含义是否填对（例如哪一档代表多少补给）；模型没填的项，执行器读不出对应状态，放标志、调补给、清理、推进日期这些动作不放行。用了现成数据包时这一步跳过，盘面读法以该数据包的清单为准。
- 启动阶段读出的算子数值和地形（`data/counters.json`、`data/map.json`）与数据包里 `counters.json`、`hexes.json` 的格式不同，没有互相转换。前者按算子名称登记，后者按存档里的算子编号登记并带格边。
- 通规本身（OCS 4.3）没有作为一步去查找，沿用 `memory/` 里已有的规则库。
