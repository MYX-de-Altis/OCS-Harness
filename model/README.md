# 大模型会话管理层

[固定提示词与文本组合器](BRIEF.md) · [五段提示词](prompts.json) · [组合输入示例](examples/brief-L1.json)

夹在调度器和模型之间。调度器发出一条 MODEL 指令后，本层把它组装成请求、限定可用工具、管理一次决策内的多轮查询和额度、校验答复、比对读点、处理失败和断点续接，并记用量。本层不调用模型、不执行工具、不改调度器和决策账；这些由运行层（宿主会话或 loop/runtime）按本层返回的 action 去做。Python 3.6 以上，依赖 jsonschema。

| 文件 | 内容 |
|---|---|
| [roles.json](roles.json) | 各层职责、可填字段、可用工具类别、越权反例。层级和边界都是数据 |
| [policy.json](policy.json) | 一次决策内的上限、耗尽处理、失败重试、工具目录的字段别名 |
| [request.schema.json](request.schema.json)、[reply.schema.json](reply.schema.json) | 请求与答复的结构 |
| protocol.py | 组装请求、校验答复、读点比对、转成调度器报回 |
| toolset.py | 读工具目录，按层级、阶段、权限筛选 |
| dialog.py | 一次决策内的对话：多轮查询、终止、额度、重试、续接 |
| usage.py | 用量日志（独立 SQLite）、三类次数、统计与索引 |
| resume.py | 会话恢复资料包 |
| summary.py | 摘要的必留字段、核对和输入包压缩 |
| [examples/](examples/) | 由真实调度器跑出的请求、答复、回报、资料包和用量样例 |

给模型看的职责表、分层模板和摘要模板在 `../../.agents/skills/ocs-play/` 的 roles.md、levels/、compress.md。

## 请求与答复

请求 `ocs.model.request/1`：`instruction` 是调度器 MODEL 指令原文，本层补上 scope、role、target、why、materials、tools、limits、reply、read_point、turn。

| 请求字段 | 来源 |
|---|---|
| why.grounds、changed、new_evidence、reason、remaining | 指令的同名字段。last_attempt 在 remaining 不大于 1 时为真 |
| instruction.escalations、rulings | 调度器附上的上报原文和上级答复原文 |
| materials | `wire.order` 的备料：context 是记忆库组装的输入（记忆、规则证据、缺口），L3 另有方向台的 request。本层只挂路径，并读出 context 的读点、result、missing 和字符数 |
| reply.owed_rulings | escalations 的编号，发布计划时必须逐条答复 |
| reply.must_cite | grounds 为 fact 时是 changed 的事实名，为 counterexample 时是 new_evidence。basis 必须点到其中一项 |
| reply.fields、modes | 本层这次能填的业务字段和答法 |

答复 `ocs.model.reply/1`：业务字段 candidate、proposal、batch、done、delegation、escalate、wait、rulings、watch、input、cache_review 与调度器 MODEL 接受的报回字段完全相同。信封字段 id、read_point、basis、query 只在本层使用，`to_report` 报回前剥掉；candidate 不给时取 batch，再取 proposal。答复里没有任何核验字段，check、verified、approve、status、defects 等一律拒收（self_check），facts、events、plans、pending 等状态字段按越权拒收。

校验错误码：format、schema、stale、self_check、overreach、incomplete、evidence。样例见 [examples/replies.json](examples/replies.json)，每条注明所对应的请求和应得的错误码。

## 工具列表

`toolset.load(目录)` 读一个 JSON（列表或 `{"tools": [...]}`），`toolset.select` 给出可用工具和逐个写明原因的排除清单。目录由模块 05 在 tools/ 维护，本层只读；字段名和副作用等级的别名在 policy.json 的 catalog 里配置。[examples/catalog.json](examples/catalog.json) 只是测试用样例。

每项读取：name、effect（read、compute、simulate、plan_write、execute）、levels、sop（如 `[7, "9-11"]`）、permission、callers、status、modules。没写的条件视为不限。排除原因：unknown_effect、unavailable、caller（不是给模型调的）、role（该层不许用这类副作用）、level、phase、permission、module、not_our_segment（对方环节只留只读和计算）。等级认不出的不给。roles.json 里没有任何层级允许 execute 和 plan_write，正式执行只经批次交执行器。

```powershell
$m = 'ocs-decision-harness/model/cli.py'
python -B $m tools ocs-decision-harness/model/examples/catalog.json --level L1 --sop 7 --permission plan_only
```

## 一次决策的流程

```powershell
python -B $m --out req.json next run.sqlite usage.sqlite --catalog catalog.json   # 取请求并登记一次模型请求，返回 call
python -B $m --out report.json reply run.sqlite usage.sqlite CALL reply.json --tokens-in 800 --tokens-out 90
python -B ocs-decision-harness/loop/cli.py report run.sqlite report.json           # 报回仍由调度器入口完成
python -B $m reported run.sqlite usage.sqlite 14-MODEL
```

`next` 和 `reply` 返回的 action：

| action | 调用方该做的事 |
|---|---|
| send | 把 request 发给模型。收到原文交 `reply`，超时或中断交 `fail` |
| tools | 执行 calls 里的查询，逐个 `tool-result`，再 `next` 取续问。refused 是没执行的查询及原因 |
| retry | 按 how 再 `next`：resend 原样重发，repair 带错误清单修复，rebuild 按当前状态重新组装，final 只许作答 |
| report | 把 report 交调度器。成功后 `reported`；调度器拒收用 `reported --rejected 原文`，按格式错误修复 |
| suspend | 停止发请求，指令保持未结。玩家 `grant` 追加额度后继续，或把 suggested_report（一条 wait）报回调度器转玩家处理 |

**多轮查询的终止**　出现下列任一情况，下一份请求不再提供工具，只接受决定、上报或等待（turn.final_only）：查询轮数到 tool_rounds；工具调用数到 tool_calls；最近一轮的查询全部被拒或全部出错（no_progress）。同一查询（工具名和参数相同）在一次决策里只执行一次，重复的记为 refused。请求里 turn.tool_results 带上此前全部结果。final_only 下仍交查询按越权处理。

**额度与耗尽**　决策次数的预算归决策账（指令的 remaining），本层不重复设。本层管一次决策内的 tool_rounds、tool_calls、requests、tokens、seconds，默认值和各层覆盖在 policy.json。前两项用完转为只许作答，后三项用完 suspend。耗尽只表示搜索停止，不表示任务不可达；本层不替模型给任何决定。追加额度：

```powershell
python -B $m grant usage.sqlite 14-MODEL tokens 50000 --by player --reason "这一步值得多查"
```

**失败与重试**　同一决策内按类别累计，超过 max 即 suspend。

| 失败 | 判定 | 处理 | max |
|---|---|---|---|
| timeout | 调用方报超时 | 原样重发，间隔 5、30 秒 | 2 |
| interrupted | 请求发出后没有收回就再次取请求，或调用方报中断 | 原样重发，已有工具结果随请求带回 | 2 |
| malformed | 不是 JSON 对象 | 带错误清单修复 | 2 |
| invalid | 字段形状不对、该给的没给、依据不足、调度器拒收 | 带错误清单修复 | 2 |
| overreach | 越出本层职责或自带核验 | 带错误清单修复 | 1 |
| stale | 答的不是本次请求，或请求发出后局面已变 | 作废答复，按当前状态重新组装 | 1 |

重发和修复都计入模型请求次数，都不计入决策次数，也不消耗决策账的预算。读点没变时修复请求沿用同一个 read_point。

## 答复版本检查

请求的 read_point 记下：指令号、盘面指纹、时点、提问登记的事实值（计划层含上级计划版本）、行动事项另记当时全部计划的状态和版本、接了记忆库时记输入包的 seq、盘面和规则版本。答复必须原样抄回 read_point 的指纹。`protocol.stale(request, 调度器状态, 记忆库读点)` 逐项比对并列出差异；记忆库读点取不到时列为 unchecked，不当作通过。已通过校验但尚未报回的答复，续接时再比对一次，对不上就作废。

## 三类次数与用量日志

| 口径 | 含义 |
|---|---|
| 决策次数 | 已把结果报回调度器的 MODEL 指令数。与决策账里带 step 的尝试一一对应，`usage --loop` 对账 |
| 模型请求次数 | 实际发给模型的输入数，含续问、重发、修复 |
| 工具调用次数 | 模型请求且实际执行了的查询数。被拒的单列 |

用量库是独立的 SQLite 文件，一方一个，不写调度器的库。表 decision（一次决策一行）、call（每次模型请求和工具调用一行：用途、状态、token、耗时、指纹、结果）、grant_log。索引建在 (decision, kind)、(kind, status)、name、(level, outcome)。宿主没报 token 数时按每 2 个字符 1 个 token 估算并标 estimated，估算值只能看量级。

```powershell
python -B $m usage usage.sqlite --by level --loop run.sqlite --csv out/   # by 可取 level、decision、status、tool、purpose
```

## 会话恢复资料包

```powershell
python -B $m --out resume.json resume run.sqlite usage.sqlite
python -B $m resume run.sqlite usage.sqlite --verify resume.json
```

资料包 `ocs.model.resume/1` 是一份纯 JSON：对局范围、调度器位置和当前指令原文、计划版本、未结事项、未答复和未送达的上报、这个问题在决策账里的全部尝试（含被否决的候选和原因）、这次决策已用额度、已有工具结果、待执行查询、已通过待报回的答复、stage 和下一步。它只是读出来的现状，事实来源仍是两个库和备料目录；使用前先 verify，调度器走过了、指令换了、用量库有新记录或读点过期都会报出。新会话凭包里的两个库路径接着走，不重做已完成的查询，不重新问已有合格答复的问题。

## 摘要

`summary.skeleton(request, attempts, context)` 给出填好必留字段的底稿，模型只写 notes；`summary.check` 核对必留字段逐字未变、notes 不超过 summary_chars、没有多出的字段。`summary.fit(packet, budget)` 只按 related_memory、notes、estimates、support 的顺序舍弃软信息，放不下标 oversize。必留字段清单见 ocs-play 的 compress.md。

## 目前的边界

- 模型调用和工具执行在本层之外。token 数和耗时由调用方报入。
- tools/ 的正式工具目录尚未接入，筛选规则只用样例目录验证过。
- 运行层（loop/runtime、ocs-play 的 ocs.py）还没有改为经本层收发；现在可用命令行逐步驱动。
- 调度器不接受模型报回子事项，L2、L1 的任务分解仍由 SURVEY 报入。
- 额度按一次决策计，没有跨决策的整局 token 上限。
