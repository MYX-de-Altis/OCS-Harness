# OCS 4.3 回合执行器

**模型传参数执行**　使用 [field 与 resolve](P0.md) 进行区域盘面查询、规则结算、分方交接和回放。下文 apply 是直接提交原生动作的底层接口。

**地面战斗选规与内部储备**　resolve 的 intent 可带 `options`（已启用的可选规则 = 启动交接包里经用户确认的清单加用户中途声明的，经 `roles.options.enabled` 现读，见 [ground_combat.from_package](ground_combat.py)）；未给出等同没有启用任何可选规则。已启用但影响地面战斗且未实现、或影响领域未知的规则会阻断普通战斗和突袭并写明原因（目录见 [option_catalog.py](option_catalog.py)）。用内部储备付战斗补给时，参数单的 supply / defense_supply 写 `{"internal":[单位]}`，支付经 `ground_combat.register_internal_provider` 注册的接口完成，未注册即拒绝。

写明的图上补给付不出、规则允许用内部储备时，报价、核算、结算三处都自动改用，不用重新提交（`ground_combat.auto_attack`、`auto_defense`）：

- 报价单和核算结论带 `auto_internals`，检查点记在 `field.internal_stocks[].auto`。每项写明 `units`（自动改用的单位）、`internals`（由什么变为什么）、`options`（全部合法分法，`default` 标出所用的）、`text`。
- 几枚合攻而图上只够一部分时，只有一种合法分法就用它；有几种时默认 `units` 里排在前面的先付图上补给，标 `needs_ruling`，文字写“默认分法待核”。要别的分法，照旧用 `internal` 写明。
- 只从写明的来源付图上补给，不替行动方换来源。别处的图上补给够付、单位已 Exhausted 或状态未知时不改，仍不成立。执行账给其他事项的预留不算图上取不到。
- 在 `supply` 或 `defense_supply` 里写 `"auto_internal": false` 就不自动改用，不足即不成立。
- 守方只在图上一点也取不到时改用；取得到一部分的仍待核，不成立。

**空中任务**（[air_missions.py](air_missions.py)）　移动类环节可下 `sweep`、`air_transport`、`air_drop`（`cargo={"units":[..],"supply":{"source":..,"T":n}}`，`ranges` 逐架取 double/normal/half，`stay` 留在目的基地）、`base_transfer`；任务加 `voluntary_abort:true` 时在空战前后询问本方中止。巡逻区和基地等级从盘面推导，防空点、运输量、空降成功表 `air_drop`、空降计划 `drop_plans` 与 `turn` 从区域资料读，缺则报“待核”。这些任务暂未进入 l0.schema，只能经 resolve 调用。

[turn.py](turn.py) 接收 VSAV 和 JSON 决策，在隔离的 VASSAL 实例执行，输出可直接交接的 turn.vsav、从本批起点播放的 turn.vlog、请求副本和 checkpoint.json。每个事件对应一个日志步。程序分别打开末档、回放日志，按 ID 比对所有棋子和堆的父堆、位置、原生状态，并检查每一步的 SoP。比对失败不会发布结果。

使用范围是本机无隐藏信息的 Case Blue & GB II 6.22.0。引擎自动识别：在 OCS_VASSAL_PATH 给出的目录（缺省为存放模组和各个 VASSAL 安装的那一级目录）下找出各个 VASSAL 安装，读各自 lib/Vengine.jar 自报的版本，选用不低于模组保存版本的最新一个；本机模组由 3.7.16 保存，选中 3.8.4，低于模组版本的安装（如 3.7.12）在启动前被拒绝。OCS_VASSAL 可直接指定安装目录。核验结果 verification 里带 engine 字段，记下实际使用的版本。工作进程装载 VASSAL 的正式配置，APPDATA 指向临时目录，在一个不显示的独立 Windows 桌面上运行，不弹窗、不抢焦点；不要设 OCS_VASSAL_SHOW=1，也不要绕过 native.call 自行启动 java。**原生验收已在 3.8.4 下实跑，范围见下文的验收一节**。使用已安装的 Python、javac、VASSAL 自带 JRE、本地 CRT 计算器和项目内 ocs-vassal-turn 脚本。默认路径按当前项目布局解析。主客户端未保存的操作不在输入中。工具不会连接客户端、修改 VMOD、替任何一方作决定。

## 正式写入入口

接[主循环](../loop/README.md)时不直接调 apply 或 resolve，统一走 [gate.py](gate.py)。它是正式盘面唯一的写入口：一次只让一个批次落子，先核后写，结果记入执行账，回执交调度器。各模组能做到哪一步见能力矩阵。

```powershell
$v = 'ocs-decision-harness/vassal'
python -B $v/gate.py --context ctx.json start   起点.vsav        # 登记对局线起点，只做一次
python -B $v/gate.py --context ctx.json submit  instruction.json  # EXECUTE、ADVANCE 指令，输出回执
python -B $v/gate.py --context ctx.json recover instruction.json  # RECOVER 指令，续接没有了结的批次
python -B $v/gate.py --context ctx.json compile batch.json        # 试编译原生动作列表或参数单（ctx 需 profile），不启动 VASSAL；与发布动作对照用 gate.compare_compiled
python -B $v/execlog.py exec.sqlite map --instruction 12-EXECUTE  # 任务、动作、事件对照
python -B $v/capability.py matrix --module "Case Blue"
```

ctx.json 是本局的执行配置，模组和剧本相关的内容都在这里或它指向的资料里：

```json
{"execlog":"exec.sqlite", "root":"batches", "side":"Axis", "sides":["Axis","Allied"], "authority":["Axis"],
 "profile":"sector.json", "calendar":{"start":{"turn":1,"month":10,"day":1}},
 "allow":{"recorded_dice":false,"sync":false}, "overrides":{}, "native":true}
```

calendar 是跨回合推进（节点 33 到 0）所需的剧本资料：start 给出某一回合对应的月和日，回合标志和月份标志的落点取自 [module.json](module.json) 的日期轨资料，标志按名称在日期轨图版上唯一确定。也可以用 `{"turn_marker":"算子ID","positions":{"2":[图版,x,y]}}` 逐回合直接给位置。

调度器的配置里登记两条外部命令，核算和回执核对就由调度器自己调用：

```json
{"tools":{"check:L0":["python","-B","vassal/check.py","--context","ctx.json"],
          "receipt":["python","-B","vassal/gate.py","--context","ctx.json","receipt"]}}
```

| 部件 | 作用 |
|---|---|
| [l0.schema.json](l0.schema.json)、[l0.py](l0.py) | L0 行动参数。批次是原生动作列表，或只给参加者、目标、来源和选择的参数单。未知字段、自带骰值、自带 id 和 sha256 一律拒收。批次指纹与调度器同算法 |
| [check.py](check.py) | 执行前核算，标准输入收 `{"instruction":..,"report":{"batch":..},"snapshot":..}`，标准输出回 `{"ok":..,"defects":[..],"unchecked":[..]}`。不引用执行脚本。核环节窗口、行动方、授权、待决归属、库存余额和其他事项的预留、整备容量和基地敌 ZOC、突袭费用、补给可达、航空资格、突围资格、换模式时机；给了区域资料时，原生 move 也核逐格相邻、敌占格、MP（含 [segment_mp.py](segment_mp.py) 从执行账复算的本环节此前批次用量；对局线起点不是阶段边界时用 ctx `mp_origin={snapshot,mp}` 声明起点用量，否则按未知）和停留格堆叠。数值取自 [rules/ocs43.json](rules/ocs43.json)，专规写进 ctx 的 overrides。找不到起点存档或区域资料时否决。核不到的规则面列在 unchecked，不算已核；其中路线、MP、堆叠等关键项另列 `critical`，`status` 为 `pass`/`reject`/`verify`，verify 时 ok 为 false，gate 只在指令带玩家对同一批次逐条的 `confirmed`（见 `check.confirmed`）时放行 |
| [split.py](split.py) | 把批次切成连续分段：menu、cleanup 之后和 phase 前后必切，每段不超过 40 条或 4 个任务。不重排、不丢动作 |
| [execlog.py](execlog.py) | 执行账，一条对局线一个 SQLite。记批次、事件、原骰、收付、资源预留和写入锁。`scan` 把旧目录里已发布的批次收进账，用来识别换目录的重复提交 |
| [gate.py](gate.py) | 写入入口、处置规则、续接和回执核验 |
| [manual.py](manual.py) | 盘面在写入入口之外被改动后的发现、登记和放弃 |

**处置规则**　执行器看到的每种情形对应唯一的回执状态：

| 情形 | 回执 | 之后 |
|---|---|---|
| 结构、去重、规则、资源或权限核算不通过 | rejected | 没有写入任何东西 |
| 编译或结算在掷骰和落子之前拒绝 | rejected | 同一批次再交仍是同一份拒绝，不再执行 |
| 全部分段发布并通过独立回放 | confirmed | 对局线前进到终点 |
| 执行到待决 | confirmed，带 pending | 未执行的分段作废，回执带 more。参数单剩余任务留在检查点里，答复后自动续完 |
| 前面分段已发布，后面某段被拒绝 | confirmed，带 more 和 why | 已发布的部分有效 |
| 原生执行、发布或回放失败 | retry | 同一批原目录重做，骰从恢复日志取回 |
| 已掷骰但没有发布 | unclear | 只能恢复原批，不得改批次或换目录 |
| 恢复日志里留有执行中标记 | unclear | 确认原进程已退出后带 `--exited` 恢复 |
| 账上找不到这一批 | unclear | 交人工核对 |
| 盘面已在写入入口之外改动 | rejected；已动过的批次为 unclear | 先登记或放弃手工改动，见下 |

同一起点的同一批次只执行一次：重交、换指令号重交、换目录重交都拿回原回执。上一批没有了结时不接新批次。写入锁被占用和上一批未了结不是回执，命令以退出码 3 结束。回执只含调度器接受的字段，不带 verified。

**手工段**　用户自己走子后，由 [manual.py](manual.py) 登记成执行账里的一段，终点前移。`gate.py --context ctx.json moved` 只读查看，`execlog.py exec.sqlite manual` 列出各段。正式对局用 [roles/cli.py](../roles/README.md#手工走子的接回) 登记，它同时移动其他各账。`manual` 表的字段：

| 字段 | 内容 |
|---|---|
| `n` | 段号，与批次号各自编 |
| `start` `end_sha` | 前后两份存档的指纹 |
| `by` | 走子的一方，角色包登记的一律是 `player` |
| `source` `copy` | 用户那份存档的路径；账内留底 |
| `after_batch` | 登记时最近的一个批次 |
| `verified` | 恒为“未复核”。没有回放证明，也没有事件和骰 |
| `body` | `diff` 差异、`lineage` 先后、`voided` 作废的批次和它掷过的骰、`passed` 未采用的其他存档、`decision` 用户的选择和原话、`findings` 规则疑点、`settled` 各账是否推完 |
| `at` | 登记时间 |

- 留底在 `<执行账>.saves/`：线上每份存档一份，起点等单独的存档叫 `board.vsav`，批次的四个文件照原名；手工段在 `manual-<n>/`。每份约一个存档大小，对局结束前不要删。终点文件被覆盖后靠它比对、续接和核回执。
- 手工段的 `checkpoint.json` 从上一份检查点带来累计内容，去掉回放证明，另加 `manual` 一项。
- 批次状态 `void`：没有落子、被用户明说作废。骰文件不删，不能再恢复。
- `meta` 新增 `watch`、`watch_seen`（查找目录和登记时已有的存档）、`manual_ignored`、`manual_discards`（放弃过的存档）。

## 模型调用约定

先用 inspect 获取 sha256、原生阶段、算子 ID 和状态。可组合 --name、--map、--id、--hex、--limit。base_art 只表示底图，当前面以 state 中已识别的字段为准。menu 查询原生可用菜单，返回名称和快捷键。

请求形如 `{"sha256":"起点指纹","actions":[{"event":"T1.001","action":"note","text":"开始"}]}`。文件用 UTF-8。所有事件必须有唯一 event，建议使用回合、行动、环节组成的编号。所有输入和结果都会公开写入 VLOG，隐藏计划需另存。文本使用单行，避免嵌套引号和反斜杠。

| action | 参数及作用 |
|---|---|
| move | ids 为算子 ID 字符串列表，path 为有序目的地列表，不含起点。逐站移动，通过原生 placeOrMerge 入堆。有限预备、增援、阵亡、战后推进和回池均可用 |
| set_state | id、state、value，可带 from 校验旧值。支持 mode 为 move 或 combat，active、reduced、fueled、limited 为布尔值，多步损失用 losses 整数。只在 inspect 列出对应状态时可用 |
| marker | operation 为 place 时指定 type、target 和可选 alias，例如 DG Allied、Out of Supply、Hedgehog。别名用 @ 开头。move 用 id 和 target，remove 用 id。只允许创建和删除通用标志 |
| spend | side、source、amount_T，建议带 purpose。按点扣款并自动找零，耗尽时撤下散装算子 |
| receive | side、destination、amount_T。到达表给出的新增补给，可放空格或增加既有库存 |
| transfer | side、source、destination、amount_T。扣一处并增加另一处，可用于装卸 |
| refit | side、base、level、ids、source。按选定基地和等级核对同格、数量、失活状态，扣 1T 后激活。航母另行处理 |
| roll | count 配合 dice 数组录入原骰，或显式设置 source 为 local 调用本机随机数。两种来源只选一种，原骰随事件进入 VLOG |
| lookup | roll 引用已完成的掷骰事件 ID。地面战斗用 table=crt、attack、defense、terrain、drm、可选 shift。普通地面射击用 table=barrage、strength、可选 shift。返回表上原结果，分损另行操作 |
| cleanup | side。已知先手时仅在 17 或 32 对应的清理方可用。调用原生 DG、燃油、进击和对方运输破坏清理命令 |
| menu | id 和 command 执行可用的非交互式右键命令。只支持能通过原生回放比对的命令。编辑标签、复制、删除、隐藏信息等命令受限 |
| note | text 公开说明宣告、结果和跳过原因 |
| checkpoint | pending 为非空对象，记录待决方、事项、已付费用等，暂停该批 |
| resume | pending 须与上个检查点一致，decision 给出已获授权的决定。用上批输出目录中的 turn.vsav 作起点，选新的输出目录 |

- 地点可用格号（例如 B13.30，写法随数据包的格网表 grid.json）、当前算子 ID、堆 ID 或三元数组 `["Turn/Weather",432,119]`。数组表示地图名和像素。格号与坐标的换算按模组自带的格网定义算（hexgrid.py），不限于某一套模组。其他图组、边缘接缝、到达框和日期轨优先用既有 ID 或明确坐标。路径每站会移动，路线合法性与 MP 由调用者核定。
- 库存的 side 用 Axis 或 Allied。输入格号只统计该方同格散装补给。输入具体算子 ID 只修改该枚散装补给或车辆。多点车共用一层载荷，数量不能表示时先拆车或换来源。延补队不作普通载货车辆。1 SP 对应 4 T。
- 补给线（supply_trace.py）：找到通往 trace 来源或有效延补队（区域资料 extenders）的路径即有补给；找不到时只有该方 trace_complete 认证才判断补，否则拒绝。内部储备（internals.py，12.10）：combat_supply / recovery 只计算不扣款，provider 接 ground_combat.register_internal_provider，状态账本随检查点 internals 键跨阶段传递，区域资料 internals 给基线，无记录为未知。
- menu 和 cleanup 放在批末，随后重新 inspect。必要时按新快照单独提交下一条。批量计算和阶段切换可以组合。不能在取得对方选择之前预写其决定。
- 同一输入、请求和输出目录重复执行返回已验证结果，不重复支付或掷骰。输出目录相邻的 .journal 保存失败恢复所需的声明和原骰。失败后保留原路径和请求重试。不要通过换目录重新掷骰。分叉目录彼此独立。若进程崩溃遗留 active，先确认该批确已退出再处理残留锁。
- apply 只处理已选定的操作。行动资格、天气和专规查表、路线、补给范围、观察与拦截、奇袭条件、CRT 修正和战果选项由参数单的结算器、核算器或玩家判断，各项的实际程度见能力矩阵。回放一致仅证明执行记录可重现。
