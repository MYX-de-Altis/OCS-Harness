# 拒绝原因与停因

角色层拒绝一次调用、停在一处或列出一个缺项时，都带一个稳定的原因码。本文按入口列出每个码何时出现、调用方该怎么办。用法和背景见 [README.md](README.md)。

- [怎样读到原因码](#怎样读到原因码)
- [身份与门禁](#身份与门禁)、[对局状态与进场](#对局状态与进场)、[授权](#授权)、[子任务委托](#子任务委托)、[真人确认](#真人确认)
- [局部请求](#局部请求)、[命令行](#命令行)
- [共同盘面与行动权](#共同盘面与行动权)、[提交与同步](#提交与同步)、[交接读点](#交接读点)、[派发](#派发)、[会话与子任务](#会话与子任务)
- [切换](#切换)、[停点与判胜](#停点与判胜)、[可选规则](#可选规则)
- [报告](#报告)、[视角](#视角)、[配图](#配图)
- [手工走子与覆盖存档](#手工走子与覆盖存档)、[部署件](#部署件)
- [转述别处的码](#转述别处的码)

## 怎样读到原因码

| 来源 | 码在哪里 |
|---|---|
| Python 调用 | 抛 `RoleError`，读 `code`，逐项说明在 `problems`。早期的几处拒绝没有码，`code` 为 `None` |
| `director_request`、`local_request` | 不抛错。`status` 是结果种类，`reason` 以码开头，后面可带出错字段，如 `bad_scope request/scope` |
| `Dispatcher.step`、`run` | 返回记录的 `code`，`kind` 说明交给谁：`user`、`recover`、`paused`、`halted` |
| 切换 | 预览的 `missing`、`problems`，迁移记录的 `blocked.code` 和其中的 `items` |
| 停点决策、提前终止判断 | 返回值的 `reason` |
| `roles/cli.py` | `stderr` 的 `{error, code, problems}`。`request-*` 在标准输出给 `{"error": {code, path, status, why}}` |

一般做法：`stale_` 开头的重新读取再提，`bad_` 开头的改参数再提，缺宿主能力的由部署方补上。`unclear_receipt` 和在途的提交先核清，不能换编号重发。

## 身份与门禁

出处：`access.py`，以及 `entry.py` 各入口的身份核对。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `caller_required` | 该席位已登记会话，或该入口只收已登记会话，而调用没有带 `caller`（命令行是 `--session`） | 用 `access.issue` 换取 `caller` 再调用 |
| `bad_caller` | `caller` 缺字段、种类不对、代次不是非负整数，协调者带了 `side`，子任务没带 `parent_id`、`task_id`。撤换会话没写原因也报它 | 只用签发的 `caller`，补上原因 |
| `self_claimed` | `caller` 里自报了角色或权限 | 去掉自报字段，角色和权限只取登记 |
| `stale_session` | 会话已被替换，或已登记在别的位置，或协调者会话冒用席位 | 用现行会话。旧会话的答复作废 |
| `stale_epoch` | `caller` 的代次早于现在，换过角色或换过边 | 重新 `issue`。子任务须重新登记 |
| `wrong_role` | 本局角色不接受这种会话或这个入口 | 换用该角色的入口，见 README 的“入口用法” |
| `wrong_side` | 席位不属于这个会话，或协调者来领分方资料 | 只取自己一方的 |
| `game_mismatch` | `caller`、读点、会话或运行库属于另一局 | 核对项目目录，用本局的 |
| `seal_mismatch` | 启动封存与本局登记的不同 | 不能续用。换回原启动交接包，或重做启动阶段 |
| `bad_branch` | 分支没有登记，或与 `caller` 的分支不同 | 用 `caller` 所在的分支 |
| `seat_mismatch` | `session.json` 或运行库里的席位配置与角色登记不同 | 不要改参数硬过。用 `resume_role` 看差异，由宿主核对 |
| `runtime_mismatch` | 给出的运行库不是登记的那一份，或协调者带了运行库，或写入入口不属于本席 | 用登记的运行库 |
| `not_assembled` | 席位还没有装配运行库 | 先装配，见 README 的“中断恢复” |
| `unknown_action` | 动作名不在动作表和入口表里 | 查 [roles.json](roles.json) |
| `action_denied` | 本会话没有这个动作的权限，或子任务要的权限超过父会话 | 由有权的会话来做 |
| `taken_over` | 席位已由玩家整席接管 | 玩家交回后再试 |
| `paused` | 席位或整局处于暂停 | 恢复后再试 |
| `mode_forbids` | 复盘模式没有正式入口 | 换到正式模式的对局 |
| `plan_only` | 席位现在没有执行权 | 主导者由用户给单次授权或长期执行权。用户选过仅规划的，由用户取消 |
| `guard_refused` | 宿主附加的门禁拒绝，或提交时的权限核对没过。`problems` 里可能有原码 | 按原码处理 |
| `leak_guard` | 要发给模型的投影里仍有宿主路径或非本方资料，没有发出 | 宿主检查自己附加的内容 |
| `not_via_entry` | 完整循环不是经 `entry.seat_loop` 打开的 | 改用 `seat_loop` |
| `bad_callbacks` | 对已打开的循环又给了打开参数 | 参数在 `seat_loop` 时给 |
| `host_missing` | 该入口需要宿主而没有给 | 给出宿主，命令行用 `--host` |
| `host_callback_missing` | 宿主缺所需的回调，`problems` 一次列全 | 部署方补齐 |
| `dispatcher_only` | 观察者的分方席位误接了执行器 | 去掉 `SeatHost` 的 `execute`，执行由 `Dispatcher` 提交 |
| `halted` | 本局有生效的终止记录，不派发游戏动作 | 先续推，见[停点与判胜](#停点与判胜) |
| `transition_open` | 有切换没有了结 | 续完或放弃那次切换 |
| `transition_not_ready` | 切换模块缺少所需函数，部署不完整 | 部署方补齐 `roles/transition.py` |

## 对局状态与进场

出处：`state.py`、`entry.enter`、`entry.seat_items`。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `no_play` | 本局还没有选定角色 | 先 `enter` |
| `startup` | 启动交接包通不过核对，或切换前发现它变了 | 恢复原包，或重做启动阶段 |
| `invalid_session` | `session.json` 读不了 | 恢复该文件 |
| `binding_mismatch` | 模组、起点存档、剧本或规则版本与启动交接包不符 | 换回绑定的文件 |
| `given_conflicts` | 续接时给的参数与现有会话不同 | 去掉这些参数，以实况为准 |
| `bad_state` | `play.json` 不是完整的 JSON，或格式不认识 | 恢复该文件，不要手改 |
| `state_busy` | 另一进程正在写 `play.json`，等待超时 | 稍后重试 |
| `stale_revision` | 提交基于旧的 `revision` 或代次，或会话登记已在别处改过。整次没有写入 | 重新读取，按新状态重新决定 |
| `bad_patch` | `update_state` 的补丁缺 `change_id`、改了不许改的字段、列表不是追加，或代次不是加一 | 改补丁 |
| `memory_unavailable` | 登记过的记忆库文件不在，而动作依赖它 | 恢复记忆库或重新装配该席位 |
| `start_conflict` | 给的入场时点与启动包登记的不同 | 省略 `start`，或重做启动阶段 |
| `missing_start` | 中途进入缺回合、节点，或节点归先后手而没给先手 | 补上 `problems` 列的项 |
| `bad_start` | 入场时点或停点起点的格式、取值不对 | 改成 `{turn, sop[, first]}`。停点的起点须含 `clock` |
| `loop_stopped` | `request-item` 推进时，正式流程停在别的原因，或 40 步仍没停 | 看错误文字里的停因，先处理它 |
| `bad_items` | 事项文件格式不对，或枚举内容不合格 | 按 `{items[, facts][, directions]}` 改 |
| `item_exists` | 事项编号已用于另一内容 | 换编号 |
| `report_rejected` | 调度器没有收下清点结果 | 看错误文字，改内容后再给 |

下列各码只出现在 `enter` 返回和 `brief` 的 `unapplied`，表示一项启动信息没有接进席位，对局照常建立：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `no_scheduler_entry` | 天气或已结算回合有值，但调度器没有登记入口 | 停在天气节点时由用户处理 |
| `missing_source` | 没有天气来源，或不知道有没有待决 | 天气用 `confirm-weather` 登记。有待决的在推进前补报 |
| `no_actor` | 待决没有写明该谁决定 | 补明或先了结 |
| `bad_choice` | 待决名称是调度器自用的 | 换名称 |
| `one_at_a_time` | 已登记另一项待决 | 前一项了结后再报 |

`not_assembled` 也会出现在这里：该席没有装配成，待决没有登记。

## 授权

出处：`authorization.py`、`visibility.py` 的全知授权。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `not_user` | 用户本人的操作带了会话身份，或来源不是本局主会话（观察者局是协调者对话）里的用户，或 `by` 不是用户 | 由宿主在用户明说之后调用，不带 `caller` 或 `--session` |
| `bad_grant` | 没写用户原话，编号缺失、含 `/` 或已取消过，字段、阵营、资料种类不对 | 补原话，换编号，改字段 |
| `standing_active` | 已有一份内容不同的长期执行权 | 要改范围先取消，再重新授予 |
| `transition_frozen` | 切换冻结期间改执行权，或冻结期间要求行动 | 切换了结后再做 |
| `mutex_busy` | 另一项正式执行正在办理 | 稍后用原编号再试 |

席位配了玩家口令而没带或不符时报 `token`，见[转述别处的码](#转述别处的码)。

## 子任务委托

出处：`delegation.py`。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `delegation_missing` | 子任务要执行或发布，但没有人把这个动作交给它。撤销一条不存在的委托也报它 | 主会话用 `request-delegate`，或玩家用 `request-designate` 开放 |
| `delegation_revoked` | 委托或它的上一级已撤销 | 需要时重新委托，用新编号 |
| `delegation_expired` | 过了约定的回合节点，或换过角色 | 重新委托 |
| `delegation_used_up` | 约定的请求个数用完 | 重新委托 |
| `delegation_scope` | 请求的动作、事项或批次超出委托，或再委托的范围更宽，或同一请求换了内容 | 缩到范围内，或请主会话另行委托 |
| `delegation_conflict` | 委托编号用过，内容不同或已撤销 | 换编号 |
| `redelegation_denied` | 主会话没有允许再委托，或委托给自己，或想再往下传一层 | 由主会话直接委托 |
| `bad_delegation` | 委托缺 `task_id`、`reason`，或 `actions`、`items`、`batch`、`count`、`until`、`redelegate` 写法不对。撤销没写原因也报它 | 按 README“子任务的执行委托”改 |

委托编号只属于委托。请求编号被别的会话用过时报 `wrong_request`，见[局部请求](#局部请求)。

## 真人确认

出处：`scoped_host.py` 的人工定论，`integration/vouch_channel.py`。只有人工定论（`request-verdict`）经这条通道，单次授权、长期执行权、指定子任务和覆盖存档不经它。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `user_unconfirmed` | 宿主没有提供 `vouch`，或它没有核实是真人：没有确认、确认码过期、输错、试错过多、编号已用掉 | 用户在自己的终端里运行同一条命令并照提示确认。原提交仍未核清，授权继续占用 |
| `vouch_unconfigured` | 既没有玩家口令，也没有设确认口令 | 用户运行 `vouch_channel.py setup` 设置 |
| `player_token` | 定论时玩家口令没带或不符。已有玩家口令又另设确认口令也报它 | 带上口令。已有玩家口令的不必另设 |
| `bad_passphrase` | 新设的口令不足 8 个字符，或两次输入不同 | 重新设置 |

## 局部请求

出处：`director.py`、`scoped_host.py`。先看 `status`：`rejected` 须改请求，`held` 补齐后用原编号重发，`waiting` 等答复，`unclear` 先核清。请求自身的停因来自共用局部调度，见[转述别处的码](#转述别处的码)。

请求格式和身份：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `bad_request` | 请求缺字段、有不认识的字段，查询没给工具，或保存批次、草稿时内容不全 | 按错误里的字段路径改 |
| `bad_kind` | `kind` 不是 `query`、`consult`、`publish`、`execute_one` | 改 `kind` |
| `bad_exit` | 给的出口与请求种类不配 | 省略 `exit` |
| `bad_scope` | 范围里有别的字段，或名称重复、不是数组 | 只写 `levels`、`targets`、`tools` |
| `scope_expansion` | 根任务或工具不在范围内，保存的批次属于别的事项，或计划的实际改动超出范围 | 扩大范围并取得授权，或另发请求 |
| `bad_limits` | 没有给全调用上限，或不是非负整数 | 给全各项上限 |
| `wrong_effect` | 对没有计划的层级要求发布 | 只对计划层级发布 |
| `advice_only` | 查询或咨询带了 `grant_id` | 去掉它 |
| `wrong_caller` | 会话种类不能用这个入口。提前终止判断不是协调者提出时也报它 | 换有权的会话 |
| `caller_mismatch` | `caller` 与宿主登记的身份不同，或 `--session` 不是这个宿主的席位、不是办理该请求的子任务 | 用同一会话打开宿主和发请求 |
| `wrong_request` | 请求编号已由主会话、别的子任务或别的会话使用 | 换编号 |
| `unknown_request` | 没有这个局部请求。`kind=query` 不留进度，也查不到 | 核对编号 |
| `guard_denied` | 登记授权时门禁不许执行，说明里有原因 | 按说明里的原因处理 |

授权、内容和正式流程：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `grant_required` | 发布或执行没带授权编号，而席位没有可用的长期执行权。完整循环遇到没有授权的正式批次也报它 | 用户授权后带上 `grant_id`。局部请求留下的用原编号续办 |
| `grant_refused` | 授权不存在、已用完、不属于这个请求或不覆盖这一项，或办理期间长期执行权变了 | 用户重新授权 |
| `grant_revoked` `grant_expired` | 授权已撤销，或已过期 | 用户重新授权 |
| `wrong_grant` | 授权不是给计划发布的，或授权账不属于这一局 | 用对应种类的授权，部署方核对授权账 |
| `over_budget` | 费用或发布额度超过授权余额。子任务的消息或成果超过预算也报它 | 用户追加授权。子任务由父会话另派 |
| `batch_missing` | 没有先保存批次。`request-grant` 时批次和草稿都没有，或两样都有，也报它 | 用 `request-batch` 或 `request-draft` 只存一份 |
| `draft_conflict` | 同一请求编号已存了不同内容 | 换编号 |
| `proposal_missing` | 宿主没有复核过这份提案。没有发布，也没有执行 | 核对时出现的，先查提交账。其余重新走一遍请求 |
| `review_refused` | 宿主没有这次请求的计划内容或批次 | 先保存 |
| `admission_required` | 目标计划没有等待答复的正式指令，或没有可准入的草案 | 用 `request-item` 推进到该计划，或先保存批次 |
| `formal_busy` | 正式待办是别的指令 | 等它办完，另发请求 |
| `ruling_pending` | 还有须同时裁决的上报 | 有权者先裁决 |
| `evidence_gap` | 提案引用的工具结果不完整 | 补齐查询，另发请求 |
| `duplicate_escalation` | 同一上报已由另一请求提出 | 取消那个请求，再原样重发 |
| `child_unusable` | 模型答复不能采用 | `request-repair` 重问，或加 `--drop-child` 放弃下级 |
| `not_public` | 计划、说明或依据含路径或非公开内容，没有保存。公共入口在不是公共事务时提交也报它 | 去掉这些内容再交 |

部署和运行：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `check_missing` | 没有登记报价工具、回执核验器，或该层的计划校验 | 部署方补上。正式适配器只在启动交接包没有胜利条件时缺 L4 的校验，补启动数据 |
| `effect_rejected` | 发布或执行已有定论：没有生效。发布时是该层核验没有通过 | 发布看 `values.missing` 逐条的原因，改好后换编号另发 |
| `board_rejected` | 接了方向台的 L3 答复没有通过方向台校验 | 看 `values.missing` 里方向台的说明，改好后另发请求 |
| `quote_partial` | 报价工具有报不出的项。没有签授权，也没有执行 | 看 `values.missing` 逐项补数值或来源，或改用能报全的批次。逐项报价用 `scoped_adapter.py quote` |
| `model_transport_missing` | 没有模型通道 | 部署方给 `respond`，或用正式适配器 |
| `executor_missing` | 本席没有接正式写入入口，不能落子。`Dispatcher` 没有执行器、本局又没有登记执行账时也报它 | 看 `brief()` 的 `executor.reason` |
| `no_executor` | 没有唯一可用的执行器 | 宿主登记 `EXECUTE` 处理器 |
| `grant_adapter_missing` | 授权账没有发布用的占用入口 | 宿主的 `grants` 用 `Authority.plans()` |
| `mutex_missing` | 宿主没有给同盘互斥 | 用 `director.board_mutex(project)` |
| `runtime_busy` | 席位运行库正被另一进程使用 | 等它停下再试 |
| `runtime_limit` | 运行额度用完或已停滞 | 用户放宽限额 |
| `stale` | 请求停在 `stale runtime.links`：记忆库或方向台比调度器新。配图清单里表示这张图已不属于现行视角 | `request-sync` 后原样重发。配图用 `retake` |
| `sources_unreadable` | 方向台或记忆库读不到 | 恢复 `links` 指向的文件 |
| `wrong_library` | 席位库的状态不完整 | 核对席位库是否是本局的，恢复后再试 |
| `commit_open` | 提交账里有没了结的提交，或原进程没有确认退出 | 先 `commit.recover` 核清 |
| `effect_unclear` | 原提交是否生效没有核清，不会重做 | 原样重发会再核一次。仍不清的由用户 `request-verdict` |
| `r4_unreadable` | 人工定论要对照的提交账读不到 | 恢复提交账再交 |
| `r4_conflict` | 人工定论与提交账已有的事实不符，没有采用 | 按提交账的记录重新下结论 |
| `local_pending` | 事项已由局部请求办理而没有了结，完整循环没有执行 | 用原请求编号续办，或 `request-cancel` 后再运行 |
| `interrupted` | 工具计算途中原进程退出，没有结果，按失败回报 | 需要时换新请求再查 |
| `unsupported_command` | 宿主没有这种指令的实现，没有派发 | 部署方核对调度器和宿主的版本 |
| `tool_refused` | 查询的工具拒绝了参数，而且没有自己的码 | 改工具参数 |
| `unexpected_commit` | 只读请求的结果带了提交引用，整份不采用 | 部署方检查宿主实现 |
| `root_done` | 正常完成，不是拒绝 | 取 `answer` |
| `refused` | 拒绝没有更细的码 | 看说明文字 |

续办：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `not_waiting` | 请求没有在等用户答复 | 先 `request-status` |
| `not_offered` | 现在的停因不收这种答复，或裁决不在选项里 | 按 `pending.accepts`、`options` 给 |
| `not_unusable` | 请求没有停在“模型答复不能采用”，不能重问或放弃 | 先 `request-status` |
| `record_missing` | 补证时，现行计划仍不能核证这份上报 | 先补计划里的任务和账户，或改用裁决 |
| `not_executed` | 对没有执行过批次的请求收尾 | 不需要收尾 |
| `user_declined` | 用户不答这次待办。这是写给请求的回报 | 请求继续等，之后可再答 |

`requires_effect_review` 由共用局部调度给出：可沿用的只有先前的判断，而盘面、事项或计划在那之后变了。对该项再咨询一次，用新编号执行。

## 命令行

出处：`cli.py`。别的模块的码原样透出。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `bad_argument` | 参数缺失、互斥或不适用，例如 `--turn` 没有配 `--sop` | 按说明改。发布计划时不能带 `--overwrite-save` |
| `bad_json` | 文件不是 JSON，或字段多了、少了。身份、授权和额度不能写在文件里 | 按该子命令 `-h` 的格式改 |
| `bad_input` | 宿主核对答复内容时拒绝，没有更细的码 | 看说明文字 |
| `input_unreadable` | 输入文件读不了 | 核对路径 |
| `bad_host` | `--host` 写法不对、找不到模块或函数，或宿主没有给出登记身份 | 写成 `模块:函数` |
| `host_untrusted` | 宿主模块不在工程目录内 | 放进工程目录 |
| `host_failed` | 宿主中途出错。会话宿主建会话、投递、收件失败也报它 | 先查进度，再重试。重试只补失败的那一处 |
| `legacy_facts` | 会话由宿主建立的对局里给了自填事实 | 改给槽位 key |
| `legacy_facts_missing` | 手工登记的旧对局没给事实文件 | 给 `.json` 文件 |

## 共同盘面与行动权

出处：`common_board.py`。同名码在交接、派发、提交、切换里含义相同。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `board_blocked` | 共同盘面不可用，`problems` 列出下面这组的原因 | 按各项原因核对，核清前不推进 |
| `board_sync` | 有已确认的结果没有同步到各席 | 先 `sync.sync(project)` |
| `board_busy` | 另一进程正在写共同盘面索引 | 稍后重试 |
| `stale_board` | 索引在读写之间被更新 | 重新读取 |
| `stale_base` | 登记事件时，盘面已前进 | 取新的读点再登记 |
| `stale_point` | 读点不是现值，或席位的记忆读点变了 | 重新取 `current_point`，或重新交接 |
| `no_board` | 索引还没有建立，或席位没有登记盘面 | 先调用 `current_point` |
| `no_event` | 没有这个事件序号 | 核对序号 |
| `bad_event` | 事件缺盘面、时点或编号，或重复、没有文字 | 改事件内容 |
| `bad_sync` | 同步位置越过末尾，或要往回退 | 用正确的事件序号 |
| `no_seat` | 本局没有代管席位，或给的一方不是代管席位 | 核对阵营 |

`board_blocked` 的细分，出现在 `problems`：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `unassembled` | 某席没有装配 | 先装配 |
| `no_start` | 会话没有绑定起点存档，或席位没有起点盘面 | 核对建局是否完成 |
| `start_mismatch` | 席位或索引的起点不是绑定的起点存档 | 核对是否混用了别局的席位库 |
| `conflict` | 同一时点有两份对不上的盘面 | 人工核对以哪份为准 |
| `diverged` | 两席时点不同，也证明不了先后 | 人工核对 |
| `unindexed` | 某席的盘面不在共同盘面上，也证明不了是后续 | 人工核对。用户走过子的先接回 |

行动权冻结，出现在 `action_right` 的 `code`：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `first_unknown` | 先手未定，而当前或下一节点归先手方或后手方。报告建槽位时先手未定也报它 | 先经公共入口定先手，不默认任何一方 |
| `bad_first` | 时点里的先手不是本局阵营。手工走子时给的先手与已定的不同也报它 | 更正先手 |
| `no_sop_row` | 时序表没有这个节点 | 核对时点和时序表 |
| `pending_unknown` | 有待决，但没写明待决者，或待决者不是本局阵营 | 核对席位里的待决 |
| `pending_conflict` | 双方记录的待决者或待决内容不同 | 先核对哪一份对 |

提交时的行动权核对：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `right_frozen` | 行动权已冻结，`problems` 里是冻结的码 | 先处理那个码 |
| `not_your_turn` | 提交方不是当前的收件人 | 等 `action_right` 的 `to` 指到自己。观察者局由 `Dispatcher` 派发 |
| `external_decision` | 该方由用户或外部对手持有，而提交没有带答复票据 | 用户的决定经答复入口交来，再带票据提交 |
| `public_only` | 公共事务或推进时点由某一方提交 | 经公共入口提交 |
| `pending_open` | 还有待决，不能推进 | 先了结待决 |

## 提交与同步

出处：`commit.py`、`sync.py`。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `inflight` | 有一笔提交在途，或上次进程中断 | 确认原进程退出后 `recover(exited=True)` |
| `unclear_receipt` | 有一笔提交回执不明 | 先 `recover` 核清，不重发 |
| `id_conflict` | 同一请求编号换了参数。切换编号换了目标也报它 | 换编号 |
| `key_conflict` | 同一公共事务以另一组参数提交过 | 以已登记的为准 |
| `bad_instruction` | 指令缺编号、阵营或种类，没有注入执行器或恢复入口，外部回档缺必要字段 | 宿主补齐 |
| `bad_point` | 读点缺字段或格式不对 | 直接用 `current_point` 的返回 |
| `not_your_seat` | 一方会话替另一方提交 | 用该方的会话 |
| `ticket_used` | 用户的这份答复已落实过 | 不重复提交 |
| `external_unvouched` | 本席的票据账里没有用户交来的这项决定 | 先经答复入口登记 |
| `frozen` | 切换冻结中，只许恢复与核验 | 续完或放弃切换 |
| `frozen_by_other` | 提交账由另一次切换冻结 | 先了结那一次 |
| `not_frozen` | 要解冻而没有冻结 | 不需要解冻 |
| `bad_transition` | 切换编号为空 | 给出编号 |
| `nothing_open` | 没有需要恢复的提交 | 不需要恢复 |
| `no_commit` | 要同步的提交不在账里 | 核对提交号 |
| `not_confirmed` | 要同步的提交没有确认 | 确认后再同步 |
| `baseline_unbound` | 记忆库没有建在中途进入的基线上，只同步了调度库 | 该席按降级运行。要用记忆须重建记忆库 |

## 交接读点

出处：`observer.py`。用于观察者的 `handoff`、`confirm_read`、`next` 和报告。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `unknown_read_point` | 这个读点从未发给该席，或已过期清除 | 重新 `handoff`，用新票据确认 |
| `wrong_ticket` | 读点是发给另一席或另一会话的 | 用发给自己的 |
| `stale_ticket` | 读点发于旧代次，或已被新交接取代 | 用最新的交接 |
| `not_sent` | 读点没有经宿主实际投递给这个会话 | 由宿主 `Workers.handoff` 投递。手工登记的会话取不到行动权 |
| `unconfirmed` | 该席会话还没有确认读点。短报引用了未确认的事件也报它 | 先 `confirm_read`。短报只写已确认事件 |
| `unverified_event` | 交接的事件不在共同盘面的已确认事件里，或没有经回执核验 | 只交接已核实的事件，先核清回执 |
| `no_visibility` | 交接事件没有写可见范围，整次拒绝 | 补 `visible_to`，不默认公开 |
| `visibility_mismatch` | 事件的可见范围与共同盘面登记的不同 | 以登记的为准 |
| `not_registered` | 该席会话没有登记，或没有可恢复、可取消的会话 | 先建立会话 |
| `hosted_sessions` | 会话由宿主建立的对局里手工登记会话 | 用 `Workers` 补建 |

## 派发

出处：`dispatch.py`。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `not_started` | 玩家还没有授权启动 | 玩家同意后 `Dispatcher.start` |
| `not_authorized` | 启动或停止请求不是玩家提出的 | 由玩家提出。协调者想提前结束用 `early_end` |
| `sessions_not_ready` | 会话没有建齐 | 宿主补建或恢复 |
| `unverified` | 有会话不是宿主建立并核验的。清理事件没有核验、切换后主会话由别处登记也报它 | 用 `Workers` 恢复或补建。事件先核验 |
| `bad_seats` | 席位端口没有覆盖双方，或端口的 `caller` 不是该席的 | 宿主改端口 |
| `seat_lost` | 一席失联 | `replace_seat` 只换该席，再重投未完成的请求 |
| `seat_paused` | 席位自己处于暂停 | 恢复该席 |
| `seat_recovery` | 席位停在恢复中 | 先查已提交的结果，再续接 |
| `no_session_host` | 轮到该席答复待决，而它的端口既没有 `decide` 也没有会话宿主 | 经 `Dispatcher(workers=...)` 派发，或给 `LoopSeat` 传 `workers` 或 `decide` |
| `decision_waiting` | 待决问题已发给该方会话，还没有答复 | 上层代答的先交回答复。再调 `run()` 即续上，不重问 |
| `decision_rejected` | 该方会话对同一题连续 3 次没有给出合格的选择，`problems` 列出各次原因 | 用户看原因。`replace_seat` 换会话后会重新问，或给 `decide` |
| `options_withheld` | 选项里有待决者不可见的内容，没有发问 | 核对持有方登记的待决选项 |

该方会话的答复为什么不收，出现在派发记录的 `asked.rejected`，会写给会话并重问：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `bad_decision` | 答复不是一个 JSON 对象，或外部命令出错 | 自动重问 |
| `wrong_session` | 答复写的是别的会话 | 自动重问。上层代答的核对是否贴错 |
| `wrong_question` | 答复的不是这一题 | 自动重问 |
| `wrong_read_point` | 答复依据的不是提问时的读点 | 自动重问 |
| `illegal_option` | 答复不在合法选项之内 | 自动重问 |

派发停下的其他原因：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `pending_mismatch` | 待决的登记与席位打开的指令对不上 | 核对两席的待决 |
| `not_seat_instruction` | 要提交的不是该席调度器自己打开的指令 | 只提交席位现行的指令 |
| `no_recover` | 有不明的提交，而宿主没有注入恢复入口 | 部署方给 `recover_fn` |
| `unknown_seat` | 提交或位置不属于本局席位 | 核对阵营名 |
| `sync_partial` | 补同步没有做完 | 看各席状态，再同步一次 |
| `stalled` | 连续多步没有新的已确认事件，例如双方互等 | 用户看记录，核对两席在等什么 |
| `stop` | 到了停点，正常停下。具体原因在 `decision` | 见[停点与判胜](#停点与判胜) |

席位停下时的交接原因 `handoff.reason` 来自 `host_adapter/play.py`：`own_decision`、`external_user`、`other_player`、`public`、`budget`、`recovery`、`pause`、`final`、`stop`、`blocked`。

## 会话与子任务

出处：`workers.py`。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `no_isolation` | 宿主没有声明真正的会话隔离能力 | 缺省宿主按提示写 `session-host.json`。做不到隔离的换宿主，不用一个上下文扮演双方 |
| `session_waiting` | 新会话已在建，还没有答复开场 | 上层代答的先交回答复，再建一次即续上，不重发 |
| `not_isolated` | 新会话的标识、句柄或上下文已用过。上层代答时，同一个作答者答了两个会话也报它 | 宿主真正新建一个会话。代答的给每个会话换一个作答者 |
| `bad_host_reply` | 宿主答复缺会话标识、句柄或上下文 | 修正宿主实现 |
| `ack_mismatch` | 新会话确认领取的封存或资料与发出的不同 | 重新建立，核对投递内容 |
| `lost` | 会话失联或已取消 | 先 `recover` |
| `unknown_task` | 没有这个子任务的记录 | 核对编号 |
| `bad_budget` | 子任务预算的项或数值不对 | 只给 `messages`、`results` 两项非负整数 |
| `bad_parent` | 不是分方会话，或父会话不是宿主核验过的现行会话 | 由本方现行会话派出 |
| `wrong_parent` | 子任务不是这个会话派出的 | 由派出它的会话处理 |
| `child_cancelled` | 子任务已撤销或回收 | 需要时另派 |
| `stale_result` | 成果来自旧会话、被改过，或盘面已离开派出时的读点 | 不合并。按新盘面另派 |
| `already_merged` | 成果已合并过 | 不重复合并 |
| `over_scope` | 成果要求写入或落子，或标的是别的任务，或声明了无权的动作 | 子任务只交成果。执行另走委托 |
| `foreign_data` | 成果含宿主路径、对方或私密资料 | 不合并，查来源 |
| `parent_rejected` | 父会话核验没有通过 | 父会话决定重做或放弃 |

## 切换

出处：`transition.py`、`migration.py`。

提出和查询切换：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `needs_clarification` | 目标不明确 | 从 `options` 里让用户选 |
| `nothing_to_do` | 目标就是现状 | 不需要切换 |
| `bad_role` | 角色名不对 | 取三种角色之一 |
| `bad_side` | 目标方不是本局阵营，换边的目标不是另一方，或切到观察者还给了 `side`。终止说明的确认方不对也报它 | 改 `side` |
| `bad_keep` | `keep` 不是 `user` 或 `managed` | 改 `keep` |
| `bad_revoke` | `revoke_execute` 不是布尔值，或用在暂停、接管、交回上 | 只在长期切换时用 |
| `bad_until` | 要推进到的阶段名不对 | 取迁移阶段名 |
| `not_managed` | 要暂停或接管的席位不是本机代管的 | 换席位 |
| `already` | 已经接管或已经暂停 | 不重复操作 |
| `not_held` | 没有接管，无从交回 | 不需要交回 |
| `expected_revision` | 请求没带读到的 `revision` | 先预览，带上返回的值 |
| `transition_id` | 请求没带切换编号 | 给出编号 |
| `transition_busy` | 另一次切换没有了结 | 先 `resume` 或放弃它 |
| `no_transition` | 没有这个切换编号的记录 | 核对编号 |
| `transition_closed` | 切换已了结，不能再推进 | 要再切换用新编号 |
| `too_late` | 已过 `staged`，不能放弃 | 续完，之后再切回 |
| `not_staged` | 席位还没迁移就要重建会话 | 先续到 `staged` |
| `bad_stage` | 迁移阶段或了结状态的名称不对，属于内部误用 | 修正调用方 |
| `bad_transition_record` | 迁移记录文件损坏 | 恢复该文件 |

`no_host`、`no_isolation`、`no_deliver` 会在切换前一次列出，此时没有改动任何文件：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `no_host` | 没有会话宿主，取不到可核验的新会话 | 给 `session_host` |
| `no_deliver` | 待决要交给用户或对方，而没有转交通道 | 给 `deliver` |

缺项和在途事项，出现在预览的 `missing` 或 `blocked.items`：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `verify` | 实况核对没通过，没有更细的码 | 看说明 |
| `board_unreadable` | 共同盘面读不了 | 恢复后重新预览 |
| `seat_unreadable` | 某席状态读不了 | 恢复席位库 |
| `seat_package` | 取不到该方的启动交接资料 | 核对启动交接包 |
| `seat_unclear` | 席位调度库有回执不明的批次 | 经原执行入口核清 |
| `seat_recover` | 席位有在途的恢复指令 | 等它报回 |
| `recover_refused` | 提交账的核清被拒 | 按附带的原因处理 |
| `seat_receipt` | 提交账已有回执，席位还没收到 | 把回执交回该席，再 `resume` |
| `pending_unrouted` | 待决找不到应答方，或新配置里没有那个会话 | 先核对待决者 |
| `visibility_audit` | 观察者资料的隔离检查没通过 | 按列出的问题清理 |
| `unsubmitted` | 指令已发出但没进提交账。不阻塞，冻结后不会再有效果 | 不用处理 |
| `settled_unreported` | 提交已了结而席位没收到回执。不阻塞 | 迁移后补报 |
| `outstanding_model` | 有已发未回的模型调用。不阻塞，旧答复作废 | 迁移后重发 |
| `outstanding_wait` | 席位在等答复。不阻塞 | 迁移后按新配置重发 |

迁移中途停下，出现在 `blocked.code`。处理后用同一切换编号 `resume`：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `freeze_failed` | 冻结提交账失败 | 先了结占用冻结的切换 |
| `state_changed` | 角色状态在切换期间被别处改动 | 不能按原计划续做。核对后放弃，重新预览 |
| `board_moved` | 冻结后共同盘面变了 | 核对是谁写入的，再决定续做或放弃 |
| `seal_failed` | 私有库封存失败，可能还有进程开着它 | 停掉该席的运行 |
| `seal_conflict` | 席位目录和封存区同时存在 | 人工核对，不覆盖 |
| `sealed_tampered` | 封存的私有库与封存时不同 | 人工核对，不采用 |
| `stale_seat` | 席位目录里有没登记的运行库 | 核对并移走 |
| `bindings` | 绑定的文件不符，不能装配新席 | 换回绑定的文件 |
| `join_mismatch` | 新席装配后的盘面或时点与核实点不同 | 核对最新存档 |
| `stage_failed` | 迁移席位时出错，没有更细的码 | 看说明，处理后续做 |
| `rebuild_failed` | 重建会话时出错，没有更细的码 | 看说明，处理后续做 |
| `deliver_failed` | 待决转交出错，或没有送达回执 | 修好通道再续做，会以同一编号重发 |
| `pending_missing` | 迁移记录里没有待决原文 | 人工核对原席位 |
| `not_rebuilt` | 会话还没重建就要激活 | 先续完会话重建 |
| `seat_missing` | 激活时席位运行库不在 | 恢复席位库 |
| `thaw_failed` | 解冻提交账失败 | 看说明，处理后续做 |
| `fence_mismatch` | 解冻后的代次与新代次不同 | 人工核对提交账 |
| `verify_failed` | 迁移后或激活前后复核没通过 | 按 `items` 核对 |
| `activate_failed` | 激活时出错，没有更细的码 | 看说明，处理后续做 |

切换后的待决答复和后续事项：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `no_item` | 这次切换没有重发过该待决 | 核对编号 |
| `not_redelivered` | 待决还没重发到新会话 | 先续完切换 |
| `bad_source` | 这一问交给了用户或对方，而答复不是来自宿主绑定的用户来源 | 由用户答复 |
| `observer_reports_held` | 离开观察者时还有报告没交付。不影响切换 | 宿主用 `reporting.redeliver` 补交公开版 |
| `observer_reports_unknown` | 报告台账读不了。不影响切换 | 恢复台账后再补交 |

## 停点与判胜

出处：`limits.py`、`termination.py`。

停点决策的 `reason`：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `within_limit` | 没到停点，继续 | 不用处理 |
| `turn_end` | 目标回合已结算，停在跨入下一回合之前 | 要继续由玩家续推 |
| `phase_end` | 约定的节点已完成 | 同上 |
| `reports_reached` | 旧写法约定的报告份数已到 | 同上 |
| `real_time_reached` | 现实时间已到 | 同上 |
| `real_time_draining` | 现实时间已到，正在核清在途效果 | 等核清，不派新动作 |
| `rule_end` | 规则结算判定终局 | 不能续推 |
| `sudden_victory` | 达到快速胜利条件 | 不能续推 |
| `victory_pending` | 快速胜利缺事实，不判胜也不跳过 | 补齐 `missing` 列的事实 |
| `coordinator_end` | 协调者的提前结束已受理，不记胜方 | 玩家可续推 |
| `coordinator_end_draining` | 同上，正在核清在途效果 | 等核清 |
| `player_pause` | 玩家要求暂停 | 玩家恢复后按原期限继续 |
| `budget_exhausted` | 暂时预算用完 | 补额度后原位继续 |
| `seat_stopped` | 席位调度器自己停了 | 看各席停因 |
| `limit_blocked` | 期限缺资料，例如没有日期对应表 | 补交 `missing` 列的资料 |
| `no_point` | 没有已核实的时点 | 先核实盘面时点 |
| `event_unconfirmed` | 事件还没有经双席确认 | 先同步 |

设定期限、授权跨回合和续推时的拒绝：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `bad_limit` | 期限写法不对 | 按 README“停点与续推”改 |
| `need_timezone` | 现实时间没带时区 | 写成 `2026-12-27T18:00:00+08:00` |
| `bad_time` | 现实时间不是字符串 | 同上 |
| `bad_date` | 游戏日期格式不对 | 写成 `YYYY-MM-DD` |
| `target_passed` | 目标回合早于进入的回合 | 改目标 |
| `bad_record` | 不是停点记录 | 用 `compile_limit` 的返回 |
| `tampered` | 停点记录、停止决策、判胜资料或已存报告被改动过 | 不采用。用原件 |
| `need_player` | 续推、跨回合授权、撤销或声明可选规则不是玩家提出的 | 由玩家提出 |
| `use_dispatcher` | 观察者模式调用了单席的期限入口 | 用 `Dispatcher` 的 `start(until=)`、`request_stop`、`continue_run` |
| `no_halt` | 没有生效的终止记录，或已被别处解除 | 不需要续推 |
| `resume_mismatch` | 续推给的读点与停下时不同 | 取当前读点，先核对盘面为什么变了 |
| `closed` | 规则已判终局，不能续推，也不能再启用可选规则 | 另开对局 |
| `bad_decision` | 停止决策不完整，或不属于这份停点记录 | 用 `termination_stop` 的返回 |
| `not_stopped` | 决策是继续，没有终止事件可登记 | 不需要登记 |
| `no_termination` | 确认的终止事件不存在 | 核对 `event_id` |
| `bad_victory` | 快速胜利资料的格式不对 | 用 `victory_spec_from_package` 的返回 |
| `bad_coordinator_end` | 提前终止判断不是 `assess_early_end` 的结果、没有受理，或属于另一份期限 | 重新评估 |

协调者提前终止的评估，出现在 `d.early_end` 返回的 `reason`。只有 `accepted` 会停：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `need_trigger` | 没有给触发评估的新证据 | 补 `trigger` |
| `trigger_unconfirmed` | 触发事件晚于已确认的时点 | 确认后再评估 |
| `no_new_evidence` | 上次评估之后没有新证据 | 不重新评估 |
| `model_claim` | 依据只有模型自述 | 补独立来源 |
| `need_conclusion` | 结论不在可选值里 | 改 `conclusion` |
| `need_evidence` | 评估依据不全。期限核对缺现实时间或报告份数也报它 | 补 `missing` 列的项 |
| `ordinary_disadvantage` | 只是劣势或局势不明，继续推演 | 不用处理 |
| `comeback_open` | 仍有翻盘路径，继续推演 | 不用处理 |
| `comeback_unknown` | 翻盘路径没核清 | 核清后再评估 |
| `uncertainty_high` | 不确定性高 | 不提前终止 |

## 可选规则

出处：`options.py`。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `bad_affects` | 影响领域的名称不在可用列表里 | 从说明列出的名称里选 |
| `wrong_game` | 用户声明绑定的不是本局 | 在本局重新声明 |

## 报告

出处：`reporting.py`。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `not_observer` | 本局不是观察者模式 | 没有观察者报告。已存的公开版用 `redeliver` |
| `no_slot` | 没有这个已取证的槽位 | 用 `due` 列出的 key |
| `not_boundary_point` | 读点不是清理完成那一刻的盘面 | 取清理事件当时的读点 |
| `boundary_conflict` | 同一槽位已按另一份证据取证 | 以已登记的为准 |
| `owner_mismatch` | 清理事件记的一方与时序、先手算出的不同 | 核对先手和事件 |
| `already_reported` | 该槽位和受众已有报告 | 补发用 `deliver`，补图用 `retake`，不新建 |
| `no_report` | 台账里没有这份报告 | 核对 `report_id` |
| `bad_key` | 报告键不是 `局/分支/T回合/P玩家回合` | 改键 |
| `bad_report` | 报告正文没有带同一个 key | 改正文 |
| `bad_audience` | 受众不是 `public` 或 `omniscient` | 改受众 |
| `out_of_range` | 事件不在这个玩家回合的范围内 | 只写本玩家回合的事件 |
| `bad_change` | 变化没有文字，或种类不对 | 改成 `{text, kind, evidence}` |
| `no_evidence` | 变化、计划或提前停止没有依据，或引用了范围外的 | 列出已确认事件或快照 |
| `bad_analysis` | 分析不是 `{text, basis}` | 改写 |
| `too_long` | 分析超过两句 | 缩短 |
| `speculative_result` | 把推测写成了胜负，或不是规则终局却写了胜方 | 删去胜负断言 |
| `bad_next` | 下一行动方的取值不对 | 取阵营、`public` 或 `none` |
| `next_mismatch` | 给的下一行动方与时序不同 | 以时序为准 |
| `bad_stop` | 停止决策缺原因、结果或 `event_id`，或胜方不是本局阵营 | 用 `termination` 的决策 |
| `not_halted` | 停止决策还在核清在途效果 | 等 `halt` 为真再报 |
| `bad_send` | 没有给可调用的发送函数 | 宿主给 `send` |
| `leak` | 公开报告含单方资料、全知目录或没登记的图，或离开观察者后要补交全知版 | 不发送。公开版只用公开资料 |
| `bad_store` | 槽位、台账、视角或截图记录的文件格式不符 | 恢复该文件 |

## 视角

出处：`visibility.py`。申请全知没有用户授权时报 `not_user`、`bad_grant`，见[授权](#授权)。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `not_omniscient` | 当前是公开视角 | 玩家启用全知后再读 |
| `out_of_grant` | 资料种类或阵营不在玩家授权的范围内 | 只读范围内的，或由玩家重新授权 |
| `bad_part` | 没有这个观察者目录 | 取 `reports`、`images`，全知另有 `materials` |
| `bad_item` | 资料项缺编号，或可见方不对 | 宿主改资料项 |
| `bad_image` | 登记图片没有绑定时点和事件 | 补上两项 |

## 配图

出处：`capture.py`。除最后四项，都写进待补清单，不阻止报告先发文字。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `no_renderer` | 宿主没有接渲染器 | 接上后 `retake` |
| `no_source` | 没有边界快照对应的存档 | 给出那一份存档 |
| `render_failed` | 渲染器自身出错 | 看说明，修好后 `retake` |
| `bad_result` | 渲染器没有返回对象 | 修正渲染器 |
| `missing_image` | 指定位置没有图片文件 | 重新出图，不虚构 |
| `not_image` | 产物不是 PNG 或 JPEG | 修正渲染器 |
| `path_substituted` | 渲染结果指向别处的文件 | 只写到请求给的位置 |
| `wrong_board` | 图或存档不是槽位的边界快照 | 用边界那一刻的存档 |
| `wrong_viewer` | 图的视角与请求不同 | 按请求的视角出图 |
| `wrong_time` | 图的时点与槽位不同 | 按槽位时点出图 |
| `wrong_event` | 图绑定的事件与槽位不同 | 按槽位事件出图 |
| `wrong_view` | 图的范围与请求不同 | 按请求的范围出图 |
| `unrelated_window` | 图里有地图以外的窗口 | 只截地图 |
| `stale_image` | 这张图已按别的时点登记过 | 重新出图 |
| `side_view` | 要用单方视角的图 | 只用公开或玩家授权的全知视角 |
| `bad_focus` | 重点方向缺编号，或重复 | 改 `focus` |
| `bad_renderer` | 给的渲染器不能调用 | 给可调用对象 |
| `no_capture` | 该槽位还没有出图记录，不能补图 | 先 `capture` |

## 手工走子与覆盖存档

出处：`manual_moves.py`。缺决定时停下，不写任何账。

要用户决定或核对：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `order_unclear` | 盘面从更早处分叉，或判定不了先后 | 用户明说后 `--take-board`，或 `manual-discard` |
| `clock_back` | 时点比原来早 | 用户明说后 `--take-board` |
| `clock_conflict` | 给的节点与存档回合钟不同，或没有这个节点 | 改 `--sop`，或省略它 |
| `turn_needed` | 说不清是第几回合 | `--turn` |
| `first_needed` | 已过先手环节而不知谁先手 | `--first` |
| `pending_needed` | 原有待决不知办了没有 | `--pending done` 或 `keep` |
| `pending_stale` | 进入新回合后还要保留上一回合的待决 | 改用 `--pending done` |
| `batch_open` | 有没落的批次、决定或没了结的提交 | 用户明说后 `--drop-batches` |
| `batch_landed` | 没了结的批次已落下一部分 | 先恢复它，不能作废 |
| `setup_changed` | 封存的初设存档被覆盖，各入口都打不开 | 用户明说后 `--restore-start` |
| `reason_required` | 会丢东西的选择没有写用户原话 | 补 `--reason` |

暂时不能登记：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `trial` | 试算分支不登记手工走子 | 在主线登记 |
| `no_ledger` | 本局没有执行账 | 手工走子照旧直接报回执。覆盖存档不可用 |
| `ledger_busy` | 执行账正被占用 | 稍后重试 |
| `confirm_open` | 某席有待用户确认的结果 | 先答复 |
| `control_open` | 某席已由用户接管 | 用交回带上新盘面 |
| `seat_not_ready` | 某席现在不能移到新盘面 | 看说明，先处理该席 |
| `memory_behind` | 记忆库的盘面接不上手工段的起点 | 先补同步记忆库 |
| `already_received` | 要放弃的盘面已有席位按它收了回执 | 改为登记它 |
| `no_copy` | 初设存档没有留底，放不回去 | 用户找回封存时的那一份 |
| `copy_failed` | 另存当前盘面没成功，原文件没动 | 查磁盘空间和权限后重试 |

覆盖用户存档：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `setup_sealed` | 指定的是启动包封存的初设存档 | 先复制一份，指定那份副本 |
| `bad_target` | 指定的不是已有的 `.vsav`，或在 harness 自己的存档目录里 | 换一份 |
| `not_overwritten` | 没有写成，例如用户又改过那份存档。已入账的落子不受影响 | 看说明，重新指定 |

规则疑点，只列在 `findings`，不影响登记：

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `turned` | 跨了回合，天气、先手、增援和结算没有经 harness 办理 | 已定的另外报给它 |
| `unread` | 数据包读不出算子，没有做规则检查 | 用户自行核对 |
| `not_acting` | 移动了非当前行动方的算子 | 用户核对 |
| `supply` | 补给合计变了而没有对应事件 | 用户核对 |
| `removed` `added` | 有算子被移除或新增 | 用户核对 |
| `mixed_hex` | 双方地面算子同在一格 | 用户核对 |
| `check_failed` | 宿主附加的规则检查自己出错 | 修正检查函数 |

找存档时的 `several`、`missing`、`foreign`、`unreadable` 来自 `vassal/manual.py`，见 README 的“手工走子的接回”。

## 部署件

出处：`integration/`。配置见 [integration/README.md](integration/README.md)。

| 码 | 何时出现 | 怎么办 |
|---|---|---|
| `channel_config` | 模型通道的配置读不了、字段或取值不对，或像是写了密钥 | 按说明改，密钥只放环境变量 |
| `channel_path` | 席位目录不存在 | 先装配席位 |
| `channel_conflict` | 同一编号的同一次发送换了内容，没有送出 | 宿主核对请求来源 |
| `unknown_call` | 没有这条模型请求 | 用 `pending` 列出的 key |
| `not_mailbox` | 请求由外部命令作答，不收人工交回 | 等命令的结果 |
| `bad_reply` | 交回的不是模型原文，或子任务的答复不是 JSON 对象 | 交回文本。子任务可用 `tell` 再问 |
| `session_config` | 会话宿主的配置读不了，或字段、取值不对 | 按说明改 `session-host.json` |
| `unknown_session` | 没有这个会话，或它还没有建成 | 用 `pending` 列出的会话 |
| `session_closed` | 会话已取消或已被替换，不再收发 | 用现行会话。迟到的答复作废 |
| `message_conflict` | 同一消息编号换了内容，没有送出 | 宿主换编号 |
| `not_delivered` | 外部命令没有启动，或声明没有送达 | 检查命令。再做一次即补送 |
| `bad_ack` | 新会话的开场答复读不出领取确认 | 再建一次，会另问一次模型 |
| `reply_conflict` | 该请求已有另一份答复，没有替换 | 以已有的为准 |
| `bad_weather` | 天气声明的分区、取值不对，或没写用户原话 | 按数据包的天气表改 |
| `weather_not_due` | 本回合还没到天气节点 | 到了再登记 |
| `weather_known` | 执行账已有本回合的天气骰 | 以它为准，不用登记 |
| `no_weather_table` | 数据包没有天气表 | 不能登记，工具照旧报缺 |
| `unknown_instruction` | 对账的指令不在提交账里 | 核对指令编号 |

## 转述别处的码

下列码不在 `roles/` 里定义，会原样透出：

| 码 | 来源 | 说明 |
|---|---|---|
| `token` | `session/control.py` | 席位配置了玩家口令，没带或不符。带 `--token` 再试 |
| `board_moved point/snapshot` | `loop/scoped_runtime.py` | 盘面已在写入入口之外走动，请求为 `stale`。先接回手工走子，再重新发起请求 |
| 席位装配、暂停、接管、授权的码 | `session/` | 切换和暂停时透出，见 [session/README.md](../session/README.md) |
| `board_` 加盘面状态 | `transition.py` 拼成 | 即 `board_blocked` 或 `board_sync` |
