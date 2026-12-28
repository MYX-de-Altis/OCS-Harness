# OCS 对局与会话管理层

一局对局一个目录，一份 `session.json` 说明这局是什么、绑定了哪些文件、谁管哪一方、授权到哪里。本层据此装配[调度器](../loop/README.md)、[记忆库](../memory/README.md)、方向台方案和执行目录，并提供玩家控制、回档核对、换会话交接、状态查询、归档和双方隔离检查。

本层只读模组和存档，只写对局目录；不调用模型，不替任何一方作决定，不改 loop 和 memory 的文件。不含任何具体游戏的内容：模组、剧本、时序表、阵营名都是 `session.json` 里的数据。Python 3.6 以上，标准库加 jsonschema。

```powershell
$s = 'ocs-decision-harness/session/sessionctl.py'
python -B $s new games --from ocs-decision-harness/session/examples/draft.generic.json --module my.vmod --vsav start.vsav
python -B $s assemble games/TUN-2026a Axis
python -B $s step games/TUN-2026a Axis
python -B $s status games/TUN-2026a
```

输出是 UTF-8 JSON。失败时 stderr 给 `{"error":"说明","code":"错误码"}`，退出码 2。

| 文件 | 内容 |
|---|---|
| [workspace.py](workspace.py) | 目录约定、session.json 读写与校验、标识、绑定、模式矩阵、授权解析 |
| [control.py](control.py) | 装配、试算分支、指令转交、暂停/接管/改授权/交回 |
| [overview.py](overview.py) | 状态查询、换会话交接、对手交接包、隔离检查 |
| [rewind.py](rewind.py) | 回档差异核对 |
| [archive.py](archive.py) | 结束对局、归档导出与核验 |
| [session.schema.json](session.schema.json)、[status.schema.json](status.schema.json) | session.json 和状态答复的 JSON Schema |
| [examples/](examples) | 三份草稿和一份建好的 session.json |

## 对局目录

```
<对局目录，名称等于 game_id>/
  session.json                 对局配置，唯一的事实来源
  inbox/                       对方交来的存档和日志，原样存放
  shared/                      发给对方的交接包。双方都能看的东西只放这里
  archive/                     归档导出
  sides/<阵营>/main/            正式线，一方一个目录
    run.sqlite                 调度器和决策账
    run.work/                  每次模型调用的备料
    memory.sqlite              记忆库（启用时）
    plan/plan-N.json           方向台方案的各版副本
    batches/                   执行器的批次目录
    control.json、control.jsonl 控制状态和控制日志
    handoff/                   换会话交接记录、交接包的私有底单
    rewind/                    回档核对记录
  sim/<阵营>/<分支>/            试算分支，结构同上，与正式线物理分开
```

对手一方（`control` 为 `opponent`）没有任何私有目录。`sessionctl.py layout 对局目录` 列出全部路径。session.json 里的相对路径以对局目录为基准；命令行上给的路径按当前目录解释后存成绝对路径。

## session.json

结构见 [session.schema.json](session.schema.json)，样例见 [examples/session.sample.json](examples/session.sample.json)。

| 字段 | 含义 |
|---|---|
| game_id | 本局唯一编号，等于目录名 |
| game | 游戏代号，写进调度器的 game 和记忆库的 scope |
| mode | formal、plan_only、simulation、review，见“运行模式” |
| revision | 文件每改一次加一。写回时核对读取时的 revision，不符即拒绝 |
| sides、seats | 双方名称；每方一个席位。`control` 为 harness 表示本机代管，opponent 表示外部对手 |
| seats.*.permission、delegated、defaults、authors、budget、trust、tools、auth、stop | 与 [game.json](../loop/README.md) 同名字段同义，见“授权与终点” |
| seats.*.plan | 方向台导出的方案。装配时复制进席位目录 |
| bindings | 模组、起点存档、日志和剧本的路径与 SHA-256，见“存档和剧本绑定” |
| rules | 规则系列、本局规则组合的版本标记、时序表和规则索引。时序表缺省为 OCS 4.3 标准 34 节点 |
| start | 起始回合、节点和先手 |
| components | 是否接记忆库；执行器的名称（turn.py、manual 或其他）以及模组是否有可靠的原生回合轨 |
| scheduler | 原样并入调度器配置的其余字段，如 facts、pending、semantic_cache |
| visibility.hidden_information | 本局有隐藏信息时为真，回档核对只比指纹 |
| branches | 试算分支登记表，由 `branch` 命令维护 |
| closed | 结束记录，由 `close` 命令写入 |

**事实来源和更新方式**　字段由玩家在草稿里给出，指纹由 `new` 和 `bind` 从文件计算。之后只通过 `bind`、`grant`、`resume --stop`、`branch`、`close` 修改，每次 revision 加一。手工改动后用 `validate` 检查。正式和仅规划模式必须绑定模组和起点存档。

草稿可以不写 schema、revision 和指纹，bindings 里只写 path 或留空，由 `new` 补齐：

```powershell
python -B $s new games --from draft.json --module my.vmod --vsav start.vsav --vlog t1.vlog --scenario-id 5.1
python -B $s validate games/TUN-2026a      # {"ok":true,"problems":[]}
```

## 对局与分支标识

`sessionctl.py ids 对局目录` 给出标识表。一方一分支是最小单位：

| 标识 | 形式 | 用处 |
|---|---|---|
| key | `game_id/阵营/分支` | 会话层的唯一键，也对应目录 |
| ledger | `{game, side, branch}` | 决策账定位同一问题的前三项 |
| memory_scope | `game/分支` | 记忆库的 scope |
| mode、parent、origin | 分支性质、父分支、分出时的调度序号、记忆库版本和盘面指纹 | 追溯试算从哪里分出 |

版本一并给出：session 的 revision、模组指纹和版本号、剧本编号和指纹、起点存档指纹、规则组合标记。主线固定叫 main。`branch 对局目录 阵营 名称` 从主线分出试算分支：记忆库用 fork，调度器另开一个库，继承主线当时的时点、盘面指纹、待决和事实，计划从方向台重新同步。

## 存档和剧本绑定

```powershell
python -B $s bind games/TUN-2026a --vlog t1-02.vlog
python -B $s verify games/TUN-2026a
```

- `bind` 读文件算 SHA-256 写进 bindings。模组另读包内 moduledata 的名称和版本，这是 VASSAL 模组的通用元数据，读不出只留指纹。剧本可按文件（`--scenario-path`）或模组包内条目（`--scenario-entry`）绑定。
- `verify` 逐个文件核对，state 取 ok、missing、changed，只读。
- 装配之后模组、起点存档和剧本不能改绑（错误码 `bound`），日志只追加，重复的不再记。换模组版本要另开对局。
- 绑定不符时 `assemble` 拒绝（`bindings`），状态查询的 `bindings.ok` 为假。

成功：`{"ok":true,"files":[{"role":"module","path":"...","sha256":"...","state":"ok"},...],"problems":[]}`。失败样例：`{"error":"找不到文件：...","code":"missing_file"}`。

## 组件装配

`assemble 对局目录 阵营` 一次完成：核对绑定 → 建席位目录 → 启用记忆库时按记忆库自己的步骤建库并绑定起点存档 → 复制方向台方案 → 由 session.json 生成调度器配置并建立调度库（接了记忆库或方向台时经 `wire.link`，否则直接 `Scheduler.init`）→ 登记执行器名称和批次目录。答复列出四个组件的 ready 状态。已装配时只回报现状，不重建；中途失败会撤掉本次新建的文件，可以重新运行。

之后的指令经本层转交：`step`、`report 结果.json`、`l3 答复.json`、`board 方案.json`、`executed 批次目录`。它们与 [loop/cli.py](../loop/cli.py) 的同名命令做同一件事，另外检查运行模式和暂停状态，并让排队的授权改动在结果报回后生效。

记忆库目前只认 Axis 和 Allied 两个阵营名，其他游戏把 `components.memory.enabled` 设为 false（否则报 `memory_unsupported`），调度器和决策账照常工作。

## 运行模式

| | formal 正式推演 | plan_only 仅规划 | simulation 模拟 | review 复盘 |
|---|---|---|---|---|
| 席位目录 | sides/ | sides/ | sim/ | 原目录，只读 |
| 调度器权限上限 | execute | plan_only | plan_only | 不发指令 |
| 记忆库 | 绑定起点的正式库 | 同左 | 试算库，拒收正式批次 | 只读 |
| 必须绑定模组和起点 | 是 | 是 | 否 | — |
| 执行器回执 executed | 可 | 可（玩家动手后报回） | 否 | 否 |
| 改绑、对手交接包、回档核对 | 可 | 可 | 回档核对可，其余否 | 否 |
| 装配、取指令、报结果、控制命令、交接记录、分支 | 可 | 可 | 可 | 否 |
| 状态、标识、绑定核对、隔离检查、归档 | 可 | 可 | 可 | 可 |

- 模式上限压过席位配置：plan_only 和 simulation 下 permission 写 execute 会被校验拒绝，`grant` 也改不成。
- 试算分支是登记在正式对局里的 simulation 分支，放在 sim/ 下，不写正式线的任何文件。整局 mode 为 simulation 时主线也在 sim/ 下。
- 对局 `close` 之后 mode 变为 review，原性质记在 `closed.mode_before`。未结束的对局可用 `status --review` 按只读方式查看。
- `sessionctl.py modes` 输出这张表的机器可读版本。不允许的操作报 `mode_forbids`。

## 授权与终点

授权按下面的顺序解析，`authority 对局目录 阵营` 给出结果：

1. **模式上限**　见上表。
2. **permission**　execute 表示已定的批次可交执行器，plan_only 表示只出方案、玩家动手。
3. **delegated**　只在 execute 下生效。列出可交模型决定的本方规则选择，`*` 为全部，不与其他项并列。
4. **defaults**　模型没有新依据时采用的保守缺省。只能给已委托的选择。
5. **authors**　各层计划由谁确定。缺省 L4 和方向归玩家，L3 以下归模型。
6. **auth.player**　玩家口令的 SHA-256。配置后，接管、改授权、交回、越过终点继续和结束对局都要口令；暂停不需要。口令不进任何日志和归档。

运行在这些地方停下，等玩家决定：

| 终点 | 出现条件 | 继续的方式 |
|---|---|---|
| 授权终点 | `stop` 给出的回合和节点，该节点做完后 | `resume --continue`，可带 `--stop 回合:节点` |
| 游戏回合末 | 没有 stop，SETTLE 未报 continue | 同上 |
| 终局 | SETTLE 报 final | 不能继续（`final`），用 `close` |
| 起点校验未通过 | 绑定、记忆库或阶段不符 | 修正后 `resume --continue` |

stop 不得超出时序表，也不得早于当前时点（`bad_stop`）。`resume --continue` 不带新终点时，常设终点若已过去，之后不再设终点。

## 玩家控制命令

```powershell
python -B $s pause    games/X Axis --reason "先停一下"
python -B $s resume   games/X Axis [--continue] [--stop 2:17]
python -B $s takeover games/X Axis --reason "这一段我自己打" [--scope all|item:事项号|choice:名称|level:层级]
python -B $s grant    games/X Axis --reason "收回撤退选择" --delegated loss --stop 2:5 [--invalidate L2:1]
python -B $s handback games/X Axis [--snapshot 新盘面指纹]
python -B $s control  games/X Axis          # 现状和最近的控制日志
```

| 命令 | 状态变化 | 生效边界 |
|---|---|---|
| pause | 控制状态变 paused。`step` 只回报暂停，不发新指令；`report` 被拒（`paused`） | 立即。正在办理的 EXECUTE、ADVANCE、RECOVER 的回执仍可报回，已发生的事照常入账，之后不再发指令 |
| resume | 回到 running。`--continue` 同时答复调度器的 STOP | 立即 |
| takeover（all、item） | 交调度器自己的 `takeover`：整局或指定事项归玩家，未提交的已授权批次收回 | 未答复的模型调用直接作废，不记账、不扣预算；正在办理的执行等回执入账后生效 |
| takeover（choice、level） | 会话层收回对应授权：从 delegated 去掉该选择，或把该层 authors 改为 player | 没有在办指令时立即生效并重发指令；否则排队，结果报回后生效。`--force` 可撤下未答复的模型调用，先前排队的改动随之一并生效 |
| grant | 修改常设授权并写回 session.json。`--invalidate` 要求重算指定计划 | 同上。stop 立即生效 |
| handback | 交回控制权。给了新盘面指纹时调度器重新校验起点 | 有在办的执行或待确认回执时拒绝（`busy`） |

已付费用、已掷的骰和对手的选择在任何命令下都不动；待决事项原样保留，只是改由玩家答复。每条命令在 `control.jsonl` 记一行：序号、时间、命令、原因、生效方式、前后授权、当时的调度序号、时点、在办指令和盘面指纹。授权改动同时记入调度器日志。

调度器没有 `takeover` 入口时（旧版），整局接管退化为把 permission 降为 plan_only，交回时恢复并重新校验起点。

## 回档差异核对

```powershell
python -B $s rewind games/X Axis inbox/returned.vsav [--base 交出去的那份.vsav]
```

对方交回存档后先用它核对，再决定怎么报回。它比较三件事：

1. **指纹**　交回的存档与调度器当前盘面、本方见过的盘面（起点、记忆库批次、调度器日志、交接包底单）对照。verdict 取 unchanged、advanced（新盘面）、rewound（回到了较早的盘面，`void` 列出其后作废的记录）。
2. **算子**　按 VASSAL 存档的通用格式列出新增、移除、移动和状态变化的算子，以及堆叠、回合轨是否有变。不用任何模组的格号或单位知识。`visibility.hidden_information` 为真时不列算子。
3. **待复核清单**　`recheck` 写明要人确认的事。新盘面是否从本方交出的盘面接续，只凭存档无法证明，标为 `lineage: unverified`，要由执行器回放对手日志核对。
4. **来源绑定**（仅 advanced）　`source` 比对存档自带 moduledata 的模组名与本局绑定，以及对方交接包（`--packet`，缺省在 shared 里按指纹找）的 game_id、交出方、时点和起点指纹。能证明不符时 verdict 为 `foreign`，不给 `suggest.report`；读不出的记为 unknown，不当成相符。宿主经 `host_adapter.observations.accept_return` 报回时附 `lineage: unverified` 和 `recheck`，调度器记入 `returns` 并在随后的 VALIDATE 指令里带出，不写入事件账。

`suggest.report` 是当前指令为等对方时可以报回的结果（`{"id":...,"returned":true,"snapshot":...}`）。本工具不代报，也不改任何状态；核对记录存在席位的 rewind/ 下。异常：不是 VASSAL 存档报 `bad_save`，文件不存在报 `missing_file`。

## 换会话续接

```powershell
python -B $s handoff games/X Axis --note "推进还没做"     # 旧会话结束前
python -B $s resume-check games/X Axis                  # 新会话开头
python -B $s step games/X Axis
```

交接记录 `handoff/handoff-NNNN.json`（`ocs-session-handoff/1`）包含：标识和各版本、调度序号、时点、盘面指纹、当前指令全文、待决、计划和事项状态、现行授权、控制状态、记忆库版本、各组件路径、下一步等谁做什么、备料目录、备注，以及内容摘要。事实来源是调度库和记忆库，记录只是它们在那一刻的抄本；真正的续接点始终是调度库里的当前指令，`step` 在结果报回前重复调用返回同一条。

`resume-check` 只读地核对抄本与现场：记录被改动、绑定变化、调度库或记忆库比记录旧（档案不连续）都会让 `ok` 为假并逐条列出；现场比记录新是正常情况，`advanced_by` 给出多走了几步。

## 状态查询

`status 对局目录 [--side 阵营] [--review]` 返回 `ocs-session-status/1`，结构见 [status.schema.json](status.schema.json)。查询不取指令、不写库。

```json
{"protocol":"ocs-session-status/1","game_id":"TUN-2026a","mode":"formal","revision":1,"closed":null,
 "versions":{"session_revision":1,"module":"…","start_vsav":"…","scenario":"5.1","rules":"…"},
 "bindings":{"ok":true,"problems":[]},
 "seats":{"Allied":{"control":"opponent"},
  "Axis":{"control":"harness","identity":{"key":"TUN-2026a/Axis/main"},"mode":"formal","assembled":true,
   "run_state":"running","next":{"who":"tool","action":"SURVEY","id":"4-SURVEY","reason":"…"},
   "authority":{"permission":"execute"},"authority_live":{"permission":"execute"},
   "control_state":{"state":"running","holder":"model","queued":0},
   "scheduler":{"seq":4,"clock":{"turn":1,"sop":0,"first":null}},"instruction":{"id":"4-SURVEY","kind":"SURVEY"},
   "components":{},"problems":[],"handoff":null,"branches":[]}}}
```

- `run_state` 取 unassembled、running、waiting、paused、frozen、stopped、closed。
- `next.who` 取 player、model、executor、tool、session（该调 `step` 或 `assemble`）、nobody，或对方的阵营名。
- `authority` 是 session.json 的常设授权，`authority_live` 是调度器里现行的，接管期间两者不同。
- `problems` 汇总本席位的不一致：调度库不属于本席位、记忆库与调度器盘面不一致、记忆库自己报告的缺项。
- 带 `--side` 时只有该方是完整席位，另一个代管方只给公开部分：是否装配、时钟、粗粒度状态、等的是哪一方。

错误：`no_session`、`invalid_session`、`bad_side`、`not_managed`。

## 结束与归档

```powershell
python -B $s close games/X --reason "打完了" --result "Axis 胜" [--force]
python -B $s archive games/X Axis [--dest 目录] [--with-saves] [--no-zip]
python -B $s archive games/X public
python -B $s archive-verify games/X/archive/X-Axis-r3-1.zip
```

- `close` 要求各代管席位的调度器已到终局；中途结束加 `--force` 并写明原因。有在办的执行、模型调用或未确认回执时一律拒绝（`busy`）。结束后 mode 为 review，一切写操作报 `mode_forbids`。
- `archive` 的范围是某个代管方（该方的私有归档）或 public（只含 session.json 的公开部分和 shared/）。一份归档里不会同时有双方的私有资料。未结束的对局也可以导出，清单里 `closed` 为空。
- 私有归档包含：session.json（去掉口令摘要，另一方只留 control）、调度器的状态、全部日志和决策账、控制日志、交接和回档记录、方案各版、模型备料、批次的请求和回执、记忆库导出（经记忆库的 export 命令）、该方的试算分支。存档和日志默认只在清单里留指纹，`--with-saves` 才复制副本。
- `MANIFEST.json`（`ocs-session-archive/1`）列出每个文件的路径、SHA-256 和大小，以及版本、绑定和标识。`archive-verify` 对目录或 zip 重算，报告缺失、改动和多出的文件。
- 导出只复制和转写，不动对局目录里的原文件。

## 单方、双方代管与信息隔离

- **单方推演**　一方 harness，一方 opponent。只有本方有私有目录。
- **双方代管**　两方都是 harness，各有自己的目录、调度库和记忆库，互不读取。交接只经 `shared/`。
- **交接包**　本方调度器在等对方时，`relay 对局目录 阵营 [--file 存档] [--copy]` 在 shared/ 生成 `ocs-session-relay/1`，只含：对局、双方、时点、环节、选择名、待决的 actor/choice/combat、本方交出时的盘面指纹、所附文件的名称和指纹、玩家写的备注。带本机路径的底单留在本方 handoff/relay.jsonl。`inbox 对局目录 阵营` 列出发给某方的交接包。试算不向外发交接包。
- **状态和归档**　`status --side` 和各方归档不含另一方的计划、事项、事实、授权和路径。
- **检查**　`audit 对局目录` 核对：各席位的调度库和记忆库确实属于该方，记忆库里没有另一方可见性的记录，接入的方案属于本方，双方目录里没有内容相同的数据库、方案或模型输入，shared/ 里的交接包没有白名单以外的字段。

## 目前的边界

- 暂停是会话层的闸门。绕过本层直接调用 loop/cli.py 不受约束；自动运行器应经本层的 `step`、`report`，或在取指令前读 `control.json`。
- 会话层按选择或层级收回授权、`grant` 改授权时，直接改调度状态里的 permission、delegated、defaults、authors、stop 五个字段（`control.write_authority`，与调度器同一笔事务并记入其日志）。调度器目前没有改这些字段的入口。
- 回档核对不能证明新盘面的来历，也不把对方的改动同步进记忆库。记忆库只接受执行器的已发布批次。
- 试算分支继承主线的时点、盘面指纹、待决和事实，不继承计划状态和事项。
- `executed` 的转交做模式和暂停检查；正式线（formal、plan_only）另要求 `components.executor.execlog` 指向写入入口的执行账，批次目录须是其中已发布的批次，否则报 `ungated`。批次回执的其余核对在 loop 和 memory 里。
- 对方在另一台机器上时，交接包和存档的传递由玩家完成。
