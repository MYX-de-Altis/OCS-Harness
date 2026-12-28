# 推演阶段的用户角色

## 角色与职责

| 角色 | 谁作决定 | 主对话做什么 | 席位 |
|---|---|---|---|
| `opponent` 对弈者 | 主对话决定受托方，用户决定自己一方 | 一方的独立棋手，持续运行完整循环 | 受托方一个，用户一方登记为外部对手 |
| `director` 主导者 | 用户 | 参谋：查询、指定层级的局部推理、已获授权的单项操作 | 用户一方一个，另一方登记为外部对手 |
| `observer` 观察者 | 两个分方会话各管己方 | 协调者：投递交接、核对回执、每个玩家回合汇报 | 双方各一个 |

观察者一局有三个会话：一个协调者（`kind=coordinator`，不属于任何一方）和两个分方会话（`kind=seat`）。

`side` 的含义：对弈者填受托方，主导者填用户所在方，观察者为 `None`。阵营名取自启动交接包，代码里不写死。

动作表、职责、拒绝边界和停点写在 [roles.json](roles.json)，由 `access.py` 执行：

| 身份 | 允许 | 固定拒绝 |
|---|---|---|
| 对弈者主会话 | `query` `local_loop` `full_loop` `decide_own_side` `execute_one` | 替用户一方决定、派发、汇报 |
| 主导者主会话 | `query` `local_loop` `execute_one` | 完整循环、自行作战决定、派发、汇报 |
| 协调者 | `query` `dispatch` `report` | 任何作战决定和落子、领取分方资料、把一方资料转给另一方 |
| 观察者分方会话 | `query` `local_loop` `full_loop` `decide_own_side` `execute_one` | 替另一方决定、派发、汇报 |
| 子任务 | `query` `local_loop`，不超过父会话。`execute_one` 和发布默认没有，[委托](#子任务的执行委托)之后才有 | 其余全部 |

所有会话都不得读取或索要宿主目录、数据库路径、原始启动包和另一方的资料。模型只收到 `brief`、`seat_packet`、`model_input` 给出的投影。

### 执行权

对弈者和观察者的席位进场即为 `execute`，`enter(permission='plan_only')` 可改为由用户动手，见下文“仅规划的选择”。对局模式不许执行时，一律为 `plan_only`。主导者进场为 `plan_only`，由用户授权：

| 方式 | 做法 | 失效 |
|---|---|---|
| 单次 | 宿主按用户批准的那一项签发 `Authority.issue(..., request_id=, batch=)`。`director_request` 只在办这一项期间把席位开到 `execute`，办完收回 | 用过一次、离开当前节点、用户撤销、换角色 |
| 限额 | `Authority.issue(..., persistent=True, until=, caps)`，在额度和期限内多次使用 | 到期、额度用完、用户撤销、换角色 |
| 长期 | `entry.grant_standing(project, dict(grant_id='S1', by='user', reason=用户原话))`。之后正式请求可以不带 `grant_id`，授权账按每个请求自动签发一张单次授权 | 只有用户取消才失效 |

席位是 `plan_only` 时，`director_request` 为获准的那一项临时开一个执行窗口：

- 窗口绑定授权编号、请求编号、请求种类和角色代次，只有开窗的那次调用能用。落子还须是这张授权已占用的那一批指令。
- 进程中途退出会把窗口留在盘上，但它不再放行任何动作。`resume_role`、下一条正式请求或正式入口的门禁会把它收回。`resume_role` 收回的列在返回的 `recovered`，每项为 `{side, branch, request_id, inflight}`，`inflight` 是还没了结的提交号。
- 在途的那一笔用原 `request_id` 和原 `grant_id` 重发即可核清。授权仍可用时，已落子的只补账，未落子的执行一次。授权已不能用时，只核清已落子的，未落子的释放。

`entry.revoke_standing(project, by='user', reason=...)` 取消长期执行权，席位随即降回 `plan_only`。取消过的编号不能再用。`entry.standing_execute(project)` 返回现行记录，没有时为 `None`。

授予和取消只能由宿主在确认消息来自用户后调用。带任何会话 `caller` 的调用都报 `not_user`，席位配置了用户口令时还须带 `token`。`grant` 里可写 `side`，限定只用于这一方。命令行是 `grant-standing` 和 `revoke-standing`，见[命令行](#命令行)。

`enter('director', permission='execute')` 只让当前席位有执行权，不算长期执行权：不带 `grant_id` 的正式请求仍会被拒绝，换边后变回 `plan_only`。

**仅规划的选择。** 用户明确选过 `plan_only` 的，换角色、换边、续接、重启后都保持，直到用户明确取消。记录在 `play.json` 的 `plan_only_choice`，写明来源、原话、时间、范围和是否已取消，`entry.plan_only_choice(project)` 返回现行的一条，`brief` 和 `resume_role` 的 `execution.plan_only` 也会显示。

| 造成 `plan_only` 的原因 | 算不算用户的选择 |
|---|---|
| 进场时显式传 `permission='plan_only'` | 算 |
| 换角色时 `revoke_execute=True` | 算 |
| 用户用 `sessionctl grant --permission plan_only` 改席位 | 算。随下一次切换或取消写进 `play.json` |
| 主导者的默认、对局模式的上限、用户接管席位 | 不算 |
| `revoke_standing` | 不算，只是回到逐次授权 |

- 选择针对整个 harness，换边后同样有效。只有观察者局里用户用 `sessionctl` 单改一席时，才限定那一方。限定按阵营名认，不随用户换边。
- 取消用 `entry.clear_plan_only(project, by='user', reason=用户原话)`，核对方式与 `grant_standing` 相同，命令行是 `clear-plan-only`。取消后对弈者和观察者的席位恢复 `execute`，主导者仍须授权。
- 授予长期执行权，或用户用 `sessionctl grant --permission execute` 改回，也算取消。
- 它与长期执行权不同时有效，以用户后说的为准。单次授权照常可用，不影响这条选择。

### 中途进入

启动交接包绑定的存档就是当前盘面时，不需要开局以来的回执或历史。启动阶段的“入场时点”一步会登记当前回合、节点、先手、天气、已结算回合和待决，格式和来源见 [startup/OUTPUT.md](../startup/OUTPUT.md) 的“入场时点”一节。

```python
entry.enter(project, 'observer')                                             # 取启动包登记的入场时点
entry.enter(project, 'observer', start=dict(turn=2, sop=9, first=先手阵营))  # 启动包没有登记时自己给
```

- 省略 `start` 时取 `Package.entry_start()`。启动包也没有登记的，从剧本开局点进场。
- 给了 `start` 而启动包也有登记时，回合、节点、先手须全部相同，否则报 `start_conflict`。
- 自己给 `start` 时 `turn`、`sop` 必给。节点已归先手方或后手方时 `first` 也必给，剧本已规定该回合先手的除外。
- 缺项报 `missing_start`，取值不对报 `bad_start`。这几种拒绝都发生在建立任何文件之前，不代为猜测。
- 已有 `session.json` 的续接以会话实况为准，不套用启动包的入场时点。
- 当前盘面成为共同盘面的基线，之后的事件从它往后编号，更早的回合不补报告。`common_board.baseline(project)` 返回这条基线，从开局进场的局返回 `None`。
- 席位已停在中途而没有回执链时，各席盘面和时点一致即以此为基线。不一致则报 `board_blocked`，逐席列出差异，不采用其中一方。

停点从入场的时点起算，换过角色的从换角色时起算。观察者还没有 `start()` 时，`Observer.finished` 也按这个起点（`dispatch.entered_point`）核对，不随调用时间后移。手工登记的旧对局里，`due` 不列入局前已结束的玩家回合。

**执行账。** 新建正式对局时，`enter` 在对局目录建一份执行账 `exec.sqlite`，以启动包绑定的存档为对局线起点，登记到 `session.json` 的 `components.executor.execlog`，各席共用。中途进入时起点就是当前盘面，不要求此前的回执。局部执行凭它打开正式写入入口 `vassal/gate.py`。

- 需要本机有写入入口支持的模组（见 `vassal/module.json`）、不低于模组保存版本的 VASSAL 引擎和 `javac`。这里只查文件，不启动 VASSAL。
- 条件不足、试算模式、或明确给了 `--executor manual` 时不登记，也不建文件。原因在 `brief()` 的 `executor.reason`，执行请求停在 `executor_missing`。
- 登记执行账不改变执行方式 `kind`。`kind` 仍是 `manual` 时，用户自己走子照旧直接报回执。用户走过子以后，写入入口拒绝落子，先[接回手工走子](#手工走子的接回)。
- 已有 `session.json` 的续接和以前建的对局不会自动补登记。

**没接进席位的信息。** 启动包登记的待决会写进各席调度器，同时只容一项。其余接不进去或没有来源的逐项列在 `enter` 的返回和 `brief()` 的 `unapplied`，每项为 `{item, code, value, reason}`，`item` 取 `weather`、`settled`、`pending`：

| `code` | 含义 |
|---|---|
| `no_scheduler_entry` | 有值，但调度器没有登记入口（本回合天气、已结算回合） |
| `missing_source` | 没有人给出：已过天气节点而天气不明，或不知道有没有待决 |
| `no_actor` | 待决没写该谁决定 |
| `bad_choice` | 待决名称与调度器自用的等待种类重名 |
| `one_at_a_time` | 已先登记另一项待决 |
| `not_assembled` | 该席没有装配成，待决没有登记 |

`unapplied` 里的待决须在推进前了结或补报。入场正在天气节点而天气已定时，席位停下交用户，不再掷一次。

命令行写法是 `enter 项目 角色 --turn 2 --sop 9 --first 阵营`。三项都不带时同样取启动包登记的时点。`--turn` 与 `--sop` 只给一个，或只给 `--first`，报 `bad_argument`。节点归先手方或后手方而没给 `--first`，报 `missing_start`。

### 可选规则

启动阶段把资料里列出的可选规则交用户确认。交接包里 `options_by` 为 `user` 时，`options` 就是用户启用的清单，进场即生效，可以为空。没有这个标注时 `options` 只是候选。`options_candidates` 保留全部候选及来源，格式见 [startup/OUTPUT.md](../startup/OUTPUT.md)。

没启用的候选由 `roles.options.candidates(project)` 列出，默认不考虑：依赖它的胜利条件不计分、不参与停点，也不因资料不全而待核，略过的项列在 `skipped`。

用户在推演中声明加入时：

```python
out = entry.declare_option(project, caller, '规则名', dict(kind='user'), reason=用户原话,
                           affects=['victory'])          # 规则目录里没有的规则才需要
```

`caller` 是转达的主会话或协调者，分方会话和子任务会被拒绝。`source` 须由宿主按真实的用户消息填写，不能让模型自填，否则报 `need_player`。

**影响领域。** 规则名在规则目录（`vassal/rules/options43.json`）里的，影响哪些领域以目录为准，所给的 `affects` 不采用。不在目录里的由用户用 `affects` 说明，领域名称写错报 `bad_affects`。两者都没有时算未知：普通战斗和突袭会被拒绝，并提示补声明影响领域，其他行动不受限。用户带 `affects` 再声明一次即可补上或更正，返回 `status='amended'`。

`options.domains(project)` 列出已启用的规则及其影响领域，`options.in_domain(project, 领域)` 按领域取，影响领域未知的另列在 `unknown`。

**是否真正生效。** 看 `out['effect']['state']`：`implemented` 已由程序处理，`partial` 部分生效，`registered` 只登记，执行层尚未实现其效果，`unknown` 影响领域未知。没有实现的部分，相关行动仍按没有这条规则结算，或被拒绝。`blocks_ground_combat` 为 `all` 时普通战斗和突袭都被拒绝，为 `fort` 时只拒绝对工事格的。`text` 是可以直接转告用户的说明。

声明整局有效，换角色不作废，从下一次核验起生效。中途声明不回溯：已结算的回合不重新计分，已过的核验节点不补判。它只登记并列清单，不改记忆库。宿主还须做：

- 核对 `out['memory']` 里各方的 `patch` 后，经记忆库的 `store.change` 提交。
- 人工复核 `unindexed` 和 `plans` 所列的记录。记忆库没有按规则条目查询的接口。
- 核对结算器。用 `Settlement.from_package` 或 `entry.formal_runtime` 装配的会在下一次结算前自动按新条件重建，想立即生效可调 `host_adapter.runconfig.refresh_options(rt)`。自备计分表的须用 `options.score_table(pkg)` 重建，否则仍按旧条件计分。
- 处理 `out['manual']` 列出的其余事项。

## 停点与续推

默认停在进场所在游戏回合结算之后、跨入下一回合之前。期限写法：

| 请求 | 含义 |
|---|---|
| `{'kind': 'turns', 'count': 2}` | 从进入的回合算起共 2 个，含进入的那一回合 |
| `{'kind': 'turn', 'turn': 5}` | 第 5 回合结算后停 |
| `{'kind': 'phase', 'turn': 5, 'sop': 17}` | 第 5 回合节点 17 完成后停 |
| `{'kind': 'date', 'date': {...}, 'calendar': {...}}` | 停在包含该日期的回合结束。没有日期对应表时阻塞，不推算 |
| `{'kind': 'real_time', 'minutes': 90}` 或 `'at'` | 现实时间，`at` 须带时区 |
| `{'kind': 'end'}` | 只停在终局 |
| `{'turn': N}` / `{'reports': M}` | 旧写法，语义不变。`reports` 只对观察者有效 |

跨回合须有用户授权：

- 对弈者、主导者：`termination.authorize_run(project, request, start, by='player')`，撤销用 `revoke_run(project, by='player')`。也可以在 `enter(until=...)` 里约定。授权落盘，重启后不要再登记。
- 观察者：`Dispatcher.start(until=...)`。用户要停用 `request_stop(reason)`，整局暂停用 `pause` / `resume`。

单席要在停点收尾，把停点记录传给 `hb.run(loop, limit=lim)`。到停点时同一次运行里就写好终止记录，结果在 `out['finalized']`，不必再调一次。

停点的先后：规则终局、期限到达、用户暂停、预算用完、席位自身停点。

续推：

| 停下的类别 | 怎样续 |
|---|---|
| 预算、用户暂停、待核、席位停 | 按原期限恢复，目标不后移 |
| 期限到达、协调者提前结束 | 须 `by='player'`，可给新期限 |
| 规则终局 | 不能续，返回 `closed` |

- 观察者：`d.continue_run(request, by='player')`，它会一并答复停在 `STOP` 的席位。
- 单席：`termination.resume_run(project, start, request, by='player')`，再对停着的席位 `rt.submit({'continue': True}, run=False)`。`start` 取当前读点，须与停下时一致。

协调者可以凭新证据提前结束推演：`d.early_end(assessment)`。只有返回 `accepted` 才停，不判胜方，也不按胜率判断。

## 中断恢复

重启后第一步总是 `entry.resume_role(project)`。它核对现状并返回 `blocked` 列表。上次进程中断时若留下单次授权的执行窗口，它会先收回并列在 `recovered`，在途的那一笔按[执行权](#执行权)一节核清：

| `code` | 处理 |
|---|---|
| `transition_open` | `transition.resume(project, tid, host=..., deliver=..., recover_fn=...)` 续做。`staged` 之前可以 `transition.abort` 退回 |
| `halted` | 见[停点与续推](#停点与续推) |
| `not_assembled` | 观察者用 `Observer.repair(side)` 补装。单席先排除装配错误 |
| `memory_unavailable` | 恢复席位登记的记忆库文件。依赖它的动作已停 |

其他情形：

| 情形 | 处理 |
|---|---|
| 执行后回执丢失 | 单席 `hb.recover_commit()`，观察者 `d.recover_commit()`。按执行账补原回执，不重做。旧进程确已退出时才传 `exited=True` |
| 有生效的终止记录 | `seat_loop` 拒绝打开。先只开 `Runtime`，完成续推，再打开循环 |
| 观察者分方会话失联 | `workers.start()` 会替换失联会话，再用新 `caller` 重建端口。派发途中直接用 `d.replace_seat(side, port, reason)`，它自己建新会话，`port` 传 `函数(新 caller)` |
| 单席主会话换新 | `access.register_main(project, 新标识, replace_reason=理由)` |
| 模型超时 | 给 `recover` 回调取回原结果，不重发 |
| 局部请求中断 | 用原 `request_id` 重发，正式请求还须带原 `grant_id`。已准入未执行的批次由它续办一次 |
| 报告交付不明 | `reporting.redeliver(project, send, lookup)` |

重启后重新打开 `Runtime` 并重建 `SeatHost`、`Dispatcher`，不要重新 `enter`，也不要重新登记跨回合授权。`d.start()` 可重复调用，沿用原停点。

## 手工走子的接回

用户自己在 VASSAL 里走子并存盘后，盘面就不再是执行账的终点。用 [manual_moves.py](manual_moves.py) 把这段走子接回来，之后从新盘面继续。只适用于登记了执行账的正式对局；没有执行账时照旧报玩家回执。

```
python -B roles/cli.py manual-check    项目 --session S [--save 存档]
python -B roles/cli.py manual-register 项目 --session S [--save 存档] [--turn T] [--sop N] [--first 阵营] [--pending keep|done]
                                       [--take-board] [--drop-batches] [--restore-start] [--reason 用户原话]
python -B roles/cli.py manual-discard  项目 --session S --reason 用户原话 [--save 存档] [--restore-start]
```

进程内是 `entry.manual_check`、`manual_register`、`manual_discard`，`caller` 由 `access.issue` 签发。`manual_register` 另收 `checks=[函数(改动前存档, 改动后存档) → [{code, text}]]`，用来外加规则检查。

**在哪里发现。** `brief()` 的 `board_moved`、完整循环的起点检查、局部请求的开始和续办（`board_moved point/snapshot`，状态 `stale`）、写入入口落子之前。提示写明从哪份存档到哪份存档、移动和增减各几枚。`manual-check` 逐枚列出，按会话这一方的视角给，协调者只得到计数。

**到哪里找存档。** 执行账终点那份文件、线上较早的存档、登记过的手工存档、终点所在的批次目录，以及建局时登记的两个目录：初设存档所在目录和对局目录。不含子目录。存在别处的用 `--save` 指明。

**登记做什么。** 在执行账里加一段，来源 `player`，标“未复核”，不带事件、骰和回放证明。随后依次移动记忆库、调度器、共同盘面，释放已作废批次的占用。登记不需要授权。看得出的规则疑点列在 `findings`，不影响登记，也不改盘面；移动力、补给、叠放、控制区和战斗结果都不核。返回的 `status`：

| `status` | 含义 |
|---|---|
| `registered` | 已接回 |
| `unchanged` | 盘面没有变化，什么都没写 |
| `relocated` | 内容没变，只是存档换了位置，已改记 |
| `waiting` | 手工段已登记，但有一批已落子的回执没有收下。先恢复它，再登记一次 |

中途断了再运行一次即可，只补没做完的。

玩家也可以照旧先报回执，不需要批次目录。`kind` 为 `turn.py` 时，回执里的盘面指纹须是上面这些地方找得到的存档，并且接着执行账终点走，否则冻结；报完仍要登记，执行账才会前移。

**要用户决定的情形。** 缺决定时停下，不写任何账：

| `code` | 情形 | 办法 |
|---|---|---|
| `several` `missing` | 有几份改动过的存档，或一份也找不到 | `--save` 指明 |
| `order_unclear` | 盘面是从更早处走的，或先后判定不了 | `--take-board` 以它为准，或 `manual-discard` |
| `batch_open` | 还有未落的批次或决定 | `--drop-batches` 作废，或 `manual-discard` 后照旧恢复 |
| `batch_landed` | 未了结的批次已落下一部分 | 先恢复它，不能作废 |
| `turn_needed` `first_needed` | 说不清是第几回合或谁先手 | `--turn`、`--first` |
| `clock_back` | 时点比原来早 | `--take-board` |
| `pending_needed` | 原有待决不知办了没有 | `--pending done` 或 `keep` |
| `setup_changed` | 封存的初设存档被覆盖，各入口都打不开 | `--restore-start`：当前盘面另存为 `<原名>.manual-<指纹前 8 位>.vsav`，原处放回封存的那一份。之后从另存的那份接着走 |
| `foreign` `unreadable` | 不是这一局的存档，或正在存盘 | 不能接；存好后再查 |

`--take-board`、`--drop-batches`、`--restore-start` 会丢东西，只在用户明说之后给，并用 `--reason` 写下原话。`--restore-start` 改写用户的文件，席位配置了玩家口令时另须 `--token`。

## 落子结果存在哪里

| 操作 | 写到哪里 | 用户的存档 |
|---|---|---|
| 建局 | 不写存档，只登记初设存档的指纹 | 不动 |
| 落子（`vassal/gate.py`、`turn.py`） | 席位批次目录下的新目录，每段一份 `turn.vsav` | 不动 |
| 执行账留底 | `<执行账>.saves/<指纹>/` | 不动 |
| `manual-register` | 走后的存档在 `<执行账>.saves/` 留底 | 不动，它就是最新盘面 |
| `manual-discard` | 只改账 | 不动 |
| `--restore-start` | 初设存档原处放回封存的那一份 | 改写。当前内容先在旁边另存，并记进执行账 |
| 用户指定的覆盖 | 指定的那份存档 | 改写。原件先留底，并记进执行账的 `overwrites` |

用户要覆盖自己的存档时，用下面三种之一。进程内的参数和函数同名，为 `overwrite_save`：

| 命令 | 范围 |
|---|---|
| `request-grant … --overwrite-save 存档` | 只写这个请求的结果 |
| `grant-standing … --overwrite-save 存档` | 此后每次落子都写，取消长期执行权时停止 |
| `overwrite-save 项目 存档 --reason 用户原话 [--token] [--now]` | 此后每次落子都写，`--now` 只把此刻的盘面写一次。`--off` 代替存档则停止。各角色可用 |

- 来源核法同授权。请求、批次和草稿里没有这一项，写了即拒绝。
- 目标须是已有的 `.vsav`。harness 自己的存档目录不能指定。初设存档也不能指定，报 `setup_sealed`：它的指纹封在启动包里，覆盖后各入口都打不开。先复制一份再指定。
- 从覆盖过的存档接着走，`manual-check` 找得到，不论它在哪个目录。

## 命令行

```
python -B roles/cli.py <子命令> <项目> ...
```

输出 UTF-8 JSON。失败时退出码为 2，`stderr` 给 `{error, code, problems}`。

| 子命令 | 参数 | 作用 |
|---|---|---|
| `roles [项目]` | | 三种角色的说明。给项目时另列阵营和已选角色 |
| `enter 项目 角色` | `--side --permission --mode --executor --until-turn --until-reports --turn --sop --first` | 进场。后三项用于[中途进入](#中途进入)，都不带时取启动包登记的时点 |
| `brief 项目` | | 主对话的角色说明 |
| `stops 项目` | | 停点规则、期限、终止记录、未了结的切换 |
| `seat 项目 阵营` | `--session` | 分方会话领取资料 |
| `permit 项目 动作` | `--session` 或 `--seat-session` | 动作是否允许。只有 `--session` 按登记核对，`--seat-session` 只查表 |
| `run 项目` | `--session --host` | 驱动本方席位到下一个停点 |
| `request 项目 请求.json` | `--session [--host]` | 局部请求，各角色的席位会话和子任务共用。续办用下面的 `request-*` |
| `confirm-weather 项目 天气.json` | `--session --reason 用户原话` | 登记用户对本回合天气的确认，见 [integration/README.md](integration/README.md#天气) |
| `view 项目` | `--session [--omniscient --host \| --public]` | 查看视角；请求全知；切回公开 |
| `grant-standing 项目` | `--reason 用户原话 [--grant-id --side --token]` | 授予主导者长期执行权。不给 `--grant-id` 时自动编号 |
| `revoke-standing 项目` | `--reason 用户原话 [--token]` | 取消长期执行权 |
| `clear-plan-only 项目` | `--reason 用户原话 [--token]` | 取消仅规划的选择，席位按角色规则恢复执行权 |
| `register-main 项目 会话标识` | `[--replace-reason 原因]` | 登记对弈者或主导者的主会话。换会话须写原因，旧会话随即失效 |
| `overwrite-save 项目 [存档]` | `--reason 用户原话 [--token --now --off]` | 用户指定把落子结果另覆盖到自己的存档，见[落子结果存在哪里](#落子结果存在哪里) |
| `switch 项目 角色` | `--side --preview --revoke-execute --clean-session --reason --transition-id --expected-revision --session --host` | 切换。先用 `--preview`，它不写文件。`--revoke-execute` 同时取消执行权 |
| `resume 项目` | `--session --transition-id --host` | 核对现状或续做切换 |
| `manual-check` `manual-register` `manual-discard` | `--session` 等 | 见[手工走子的接回](#手工走子的接回) |
| `status 项目` | `[--session]` | 观察者现状。不带会话时不列会话标识，宿主建过会话的对局另不给 `next`、`due` |
| `next 项目` / `due 项目` | `--session`，旧的手工对局可省 | 下一位是谁；到期未报的回合 |
| `report 项目 槽位key` | `--session` | 出一份短报，事实取自共同盘面 |
| `register 项目 位置 会话标识` | `--seal --session` | 手工登记会话，只用于旧的手工对局。首次登记协调者可不带 `--session` |

`grant-standing`、`revoke-standing`、`clear-plan-only` 和 `overwrite-save` 是用户本人的操作，只在用户明说之后由宿主或用户运行。`register-main` 由宿主或用户运行。这五条带 `--session` 都报 `not_user`。

观察者子命令（`status` `next` `due` `report` `register`）的 `--session` 须是协调者会话，分方会话一律拒绝。会话由宿主建过的对局里，`next`、`due`、`report` 不带就报 `caller_required`，`register` 不收手工登记。手工登记的旧对局里，`report` 改收 `.json` 事实文件。

### 局部请求的命令

都要 `--session`。`--host` 可省，缺省为[正式适配器](integration/README.md)。编号是请求里的 `request_id`。JSON 文件写 `-` 表示标准输入。

| 子命令 | 参数 | 作用 |
|---|---|---|
| `request-batch 项目 编号 批次.json` | | 保存要执行的一批 `{item, batch[, report]}`。只保存，不算核过 |
| `request-draft 项目 编号 草稿.json` | | 保存要发布的计划答复 `{proposal[, candidate, watch, cache_review]}`。接了方向台的 L3 用 `{reply}`，见[下文](#命令行里发布联合-l3) |
| `request-item 项目 [事项.json]` | `[--waive 计划键]… [--start-ok] [--reason 用户原话 --token]` | 把事项正式放进席位，推进到有事项可办即停，见[下文](#命令行里执行一批) |
| `request-grant 项目 编号` | `--reason 用户原话 [--grant-id --token --overwrite-save]` | 用户批准已保存的那一份，签一张只用一次的授权，返回 `grant_id` 和额度 |
| `request-status 项目 编号` | | 进度，只读：停因、能收哪种答复、取消要用的 `rev` |
| `request-answer 项目 编号 裁决.json` | | 用户对上报的裁决 `{decision, text[, wake, amendment]}` |
| `request-record 项目 编号` | | 按现行计划重新核证原上报 |
| `request-plan 项目 编号 计划.json` | | 用户交回自己制定的计划 |
| `request-verdict 项目 编号 定论.json` | `[--token]` | 用户对核不清的正式效果下结论 `{conclusion, basis[, receipt]}` |
| `request-decline 项目 编号` | `--text 用户原话` | 用户不答这次待办，请求继续等 |
| `request-repair 项目 编号` | `[--drop-child]` | 模型答复不能采用时重问，或放弃下级，随即接着办 |
| `request-sync 项目 [编号]` | | 把记忆库、方向台同步进调度器。给了编号就接着办这个请求 |
| `request-close 项目 编号` | | 执行已有结论而后续步骤没做完时收尾 |
| `request-cancel 项目 编号` | `--expected-rev --reason` | 取消 |
| `request-delegate 项目 委托编号 委托.json` | | 主会话把执行交给自己的子任务，格式见[委托](#子任务的执行委托) |
| `request-designate 项目 委托编号 委托.json` | `--reason 用户原话 [--token]` | 用户直接指定子任务。文件里不写 `reason`。观察者局 `--session` 给协调者会话 |
| `request-undelegate 项目 委托编号` | `--reason [--token]` | 撤销委托 |
| `request-delegations 项目` | | 列出本会话看得到的委托，只读 |

退出码：`request` 和其他子命令一样，办成为 0，失败为 2，停在哪里看输出的 `status`。`request-*` 如下，出错时标准输出给 `{"error": {code, path, status, why}}`：

| 退出码 | 含义 |
|---|---|
| 0 | `completed`，或保存、授权、查询、收尾、同步办成 |
| 10 / 11 / 12 / 13 | `waiting` / `held` / `limit` / `stale` |
| 14 / 15 / 16 | `rejected` / `unclear` / `cancelled` |
| 2 | 参数、JSON 或宿主工厂的写法不合格 |
| 21 | 宿主中途出错，先用 `request-status` 查看 |

- `kind=query` 的 `request` 当场办完，不留进度，`request-*` 查不到它。
- `answer`、`plan`、`decline`、`grant`、`verdict` 都是用户的话，只能在用户明说之后运行。`answer`、`plan`、`decline` 只核会话是不是本席的主会话，不核是不是真人。`grant`、`designate` 与 `grant-standing` 同一口径：要用户原话，席位配置了玩家口令时另须 `--token` 相符，没有配置的只凭原话。`verdict` 另须宿主的 `vouch` 核实，没有就报 `user_unconfirmed`。
- 批次、草稿、裁决等 JSON 里不收身份、“已核验”“已授权”和额度，多写即拒绝。

### 命令行里执行一批

1. `enter` 建局，看返回的 `executor.ledger` 是否为 `true`。主导者和对弈者再用 `register-main 项目 会话标识` 登记主会话。席位里还没有事项的，用 `request-item` 放入。
2. `request-batch` 保存批次。
3. 授权二选一：`request-grant` 签一张单次授权，请求里带上它返回的 `grant_id`；或者用户用 `grant-standing` 给过长期执行权，请求不带 `grant_id`。
4. `request` 发出 `kind=execute_one` 的请求，`request_id` 与第 2 步的编号相同。批次核算、报价和授权都在这一步核。
5. 停在 `waiting` 时用 `request-status` 看停因，再用 `request-answer` 等续接。执行说明里列有未完成的步骤时用 `request-close`。

`request-item` 的文件为 `{items[, facts][, directions]}`，进程内是 `entry.seat_items`。事项的正式来源是调度器的清点，它在没有登记枚举器时本来就等外部报回，这条命令报回的就是清点结果，由调度器校验、入日志。本节点清点过之后再给的，经调度器的可信更新补入。它不问模型，不发布，不落子，不推进时点。返回的 `state`：

- `ready`：`ready` 里列的事项可以办了。
- `waiting`：停在 `next` 所列的一步。`WAIT` 是计划没有定，用户决定暂不制定时用 `--waive 计划键`；`MODEL` 是要一份计划，用 `request-draft`、`request-grant` 和 `kind=publish` 的请求发布，再运行一次 `request-item`；`VALIDATE` 是没有记忆库可核对起点，用户确认后加 `--start-ok`。
- `full_loop`：前面还有要落子或推进的步骤，由完整循环办。

对弈者主会话和观察者分方会话默认就有执行权，跳过第 3 步，请求不带 `grant_id`。子任务须先受托，再用自己的 `--session` 走第 2、4 步。

### 命令行里发布联合 L3

接了方向台时，一份答复一次改写全部方向的 L3，草稿只收 `{"reply": 方向台答复全文}`，不能和 `proposal` 等混写。

1. `request-item` 推进到 `next.kind` 为 `MODEL`、`next.focus` 为某个 `L3:` 方向。请求文件在席位运行库旁的 `run.work/<next.id>/request.json`，按 [directions/L3.md](../directions/L3.md) 写答复，`token` 取自这份请求。
2. `request-draft` 保存。这一步只核文件的写法。答复的种类、范围和方向台校验在发布时核，不符报 `invalid_report`、`scope_expansion`、`board_rejected`。
3. 主导者的授权用 `grant-standing`。`request-grant` 现在只批准 `next.focus` 那一个方向，用它发布联合 L3 会报 `scope_expansion`。
4. `request` 发出 `kind=publish` 的请求，编号与草稿相同，`target` 是 `next.focus`，`scope.targets` 列全答复里的每个方向。

L4、ORG 缺省由玩家制定。用户要交给模型时运行 `session/sessionctl.py grant 项目 阵营 --authors L4=model,ORG=model --reason 用户原话`，看返回的 `effect`：`immediate`、`forced` 已生效；`queued` 是正有一条计划指令没答复，还没有生效，此时发布会报 `wrong_identity runtime.session`。加 `--force` 再运行一次即撤下那条指令并生效，然后重新 `request-item`，按新的请求文件写答复。

### 宿主工厂

`--host 模块:函数` 指向工程目录内的工厂，`函数(项目目录)` 返回一个对象，按子命令取属性：

| 子命令 | 必需 | 可选 |
|---|---|---|
| `switch`、`resume --transition-id` | `session_host` | `deliver`、`recover_fn` |
| `run` | `seat_callbacks(caller)`，返回含 `host`、`context`、`respond` 的字典 | |
| `request`、`request-*` | `director_host`。用 `scoped_host.factory` 做的工厂可以直接用 | |
| `view --omniscient` | `grant(project, caller)`，返回用户本人的授权 | |

局部请求另有 `python -B loop/cli.py scoped-start 项目 请求.json`。`switch` 和 `resume --transition-id` 不给 `--host` 时用正式会话宿主 `roles.integration.session_host:open_host`，它没有配置隔离时 `switch` 报 `host_missing`，它也没有 `deliver`，有待决要交给用户时停在 `no_deliver`。

`request`、`request-*` 和 `scoped-*` 不给 `--host` 时用正式适配器 `roles.integration.scoped_adapter:open_host`，模型通道、报价、计划核验、对账、真人确认和盘面投影都已接上，配置见 [integration/README.md](integration/README.md)。

`roles.scoped_host:open_host` 只用本局登记的数据包、执行账和计划，没有模型通道和报价工具，人工定论一律拒绝，咨询停在 `model_transport_missing`，执行停在 `check_missing`。另写工厂时照 [integration/scoped_adapter_example.py](integration/scoped_adapter_example.py)。

## 拒绝原因

Python 里拒绝抛 `RoleError`，带 `code` 和 `problems`。`director_request` 和 `local_request` 不抛错，返回 `status` 和 `reason`。命令行的写法见上文。

全部原因码、何时出现和怎么办，按入口列在 [REASONS.md](REASONS.md)。最常遇到的：

| `code` | 先做什么 |
|---|---|
| `caller_required` `unregistered` | 登记会话，再用 `issue` 取 `caller` |
| `stale_epoch` `stale_session` `stale_revision` `stale_point` | 重新读取或重新签发，再提一次 |
| `plan_only` `grant_required` | 主导者由用户授权。用户选过仅规划的，由用户取消 |
| `delegation_missing` | 子任务没有受托，由主会话或玩家开放 |
| `board_sync` | 先补同步 |
| `board_blocked` | 按 `problems` 人工核对 |
| `inflight` `unclear_receipt` `commit_open` | 先 `recover` 核清，不换编号重发 |
| `host_missing` `host_callback_missing` `check_missing` | 部署方补上所列能力 |
| `transition_open` `transition_frozen` `frozen` | 续完或放弃进行中的切换 |
| `halted` | 有终止记录，先续推 |
