# 推演宿主适配器

### 使用现有运行库

```python
from host_adapter.bindings import runtime_for, sync_confirmed
from host_adapter.settlement import Settlement, assess_l4

scorer = Settlement(scenario, rules_rev, score_observer)
# 或从启动交接包装配：条文须带结构化 check 或有人工核定表（vassal/victory_table.py），否则 SETTLE 以 score_table_pending 停下
scorer = Settlement.from_package(Package.open(project), score_observer, certified=None)
rt = runtime_for(db, gate=gate, settlement=scorer, observe=observer,
                 handlers=phase_handlers, tools=task_tools, checks=checks)
try:
    result = rt.run()
finally:
    rt.close()
```

宿主负责打开并关闭本席位的 Gate，事先绑定对局线、执行账和授权。沿用 VASSAL 自身的模块搜索路径。显式传入 gate 才接 EXECUTE、RECOVER 和回执核验，另给 advance=True 才将 ADVANCE 交给同一个 Gate。处理器缺失时保留原停点。若已确认入账但记忆同步中断，重启后在继续运行前调用 `sync_confirmed(rt, gate, instruction_id)`，用 EXECUTE 或 RECOVER 的已确认指令号核账，不重新提交批次。

score_observer(point) 按原读点返回同一组字段和 provider、source、certified、control、counts。规则版本与启动包的 rules_rev 一致。完整计分证据在运行目录的 archive 下，按回合归档中的 victory.evidence 查找。将同一证据交给 `assess_l4(assessment, specs, states)`。只使用获准在当前席位读取的事实。监督观测可通过 `BoardObservation(gate, bindings)` 投影，绑定形式为事实名到 (asset_id, loc、actual_T 或状态字段名) 的映射。其他来源的路线等事实需在同一读点补齐。监督器 last_after 只保留最近一次执行后检查，长期存档交宿主。

### 对弈者

在已有 Runtime 上使用。宿主串行控制该席位，按角色显式选择入口。

```python
from host_adapter import ModelHost
from host_adapter.play import PlayerLoop

with ModelHost(rt, memory_reader=read_point) as host:
    loop = PlayerLoop(host, 'opponent', context, respond, session_root=root,
                      project_choice=public_question)
    result = loop.run(max_requests=16)
```

- context(instruction) 返回 ModelHost.prepare 所需的 constraints、parts 等参数。respond(text, decision, call) 只将 text 用于推理，返回含 raw 和可选计量的字典。未知发送结果返回 None。awaiting_reply 时按原 call 收件，确认中断后才可标记 failed。
- user 停点保存于调度库原指令。project_choice(instruction) 返回允许用户看到的 prompt、options、impact。答复传回原 question 和合法选项。answer_text 只匹配唯一的选项编号或标签。答复成功后再调用 run。无合法选项的特殊裁定沿用原席位入口。
- 交档前由可信宿主对照交出记录与独立回放。handback 使用 review_return 的结果；import_batch 接收含 request.json、checkpoint.json、turn.vsav、turn.vlog 的已发布目录。verify(batch, instruction) 必须独立确认批次来源、所属方及事件编号可见性。核验成功仅回报当前 WAIT，下一指令重新 VALIDATE。

### 主导者

- 使用 `Consultation(rt.db, 'director', 'L3', focus, objective, watch, calls=2)`。tools 和 tool_calls 默认不开放工具，levels 默认不开放跨层。只读 query 可调用已有纯计算器。consult(respond) 每次只接受 advice 文本、query 请求或带 reason 的 level 请求。超出授权层级时返回建议。正式调度库不记录参谋试算。
- 单项执行前，从已授权的宿主接收完整 EXECUTE 指令。建立 `Authority(rt, quote)`。quote(instruction) 由可信工具核算整个批次，返回 operation 和 cost。金额须按最小单位的整数表示，无法核价时应停止。模型不能签发授权或自行报价。
- 调用 `book.issue(grant_id, original, items, operation, caps)` 默认只绑定当前批次。仅在用户明确持续授权后传 `persistent=True, until=dict(turn=1, sop=8)`，含截止节点。每次显式调用 `execute_one(rt, 'director', approved, book, grant_id)`，检查原授权和当前局面。撤销用 `book.revoke(grant_id, reason)`。新选择交还用户。
- 参谋尝试记录、授权原文与费用占用保存在席位运行库旁的 .staff.sqlite，属于席位私有资料。派发前预扣报价上限，结果未明时保留占用，须核对原回执。不能通过删除文件、换编号或重发批次恢复额度。

## 接入方法

在主工程根目录运行。复用已打开的 Runtime 对象 rt。使用单个宿主串行控制同一运行库。以下代码只展示宿主收到 MODEL 停点后的准备工作。

```python
from host_adapter import Catalog, ModelHost

with ModelHost(rt, catalog=Catalog(rules='OCS 4.3')) as host:
    inventory = host.catalog.inventory(rt, host.session.roles, host.session.pol)
    packet = host.prepare(constraints=authorized_constraints, parts=visible_parts,
                          order=runtime_order, actor=current_actor)
```

- runtime_order 使用停点给出的 order。省略时调用 Runtime.prepare。若读点包含 memory，构造 ModelHost 时传入 memory_reader 无参回调，按当前时点返回最新的 seq、snapshot 和 rules_rev。未能核验时会拒绝发送。
- 仅在明确知道实际行动方时传 actor。待决方优先，已知阶段归属必须匹配。宿主不应把 order、控制参数、源文件路径或内部日志发送给模型。
- 默认只允许 analysis.calculate、analysis.evaluate、turn.calc、turn.probability。使用 Catalog(names=...) 可缩小范围。宿主单独构造的 `Catalog` 不能扩权到落子或文件读取。turn_tools 的 8 个查询仍由获授权的业务处理器负责。
- 可向 ModelHost 传入 `lessons=Lessons(db, match, rules_version, overridden_rules)`，从 host_adapter 导入 Lessons。db 为已授权的经验库，match 需与原证据使用同一局号。调用既有 review CLI，仅在临时目录放置筛选条件，结束后清理。启用后不要手填 T6。声称存在但打不开的经验库会报告错误，宿主可显式关闭可选检索。`today`（YYYY-MM-DD 或返回它的回调）决定过期判断，省略时取每次检索当天；回调给不出日期时报错。经 `roles.entry.player_loop` 进入时自动绑定正式库（`OCS_LESSONS_DB`，缺省 `review/local/lessons.sqlite`）、本局编号和启动交接包的 rules_rev，状态见 `loop.lessons`；库不存在时 available=False，表示经验未知。

## 模型档位

[model_tiers.py](model_tiers.py) 把用户接入的模型分成高低档，按档取通道。只读配置，不调用模型，不联网。[预留核实](reservation_check.py)用它取低档通道。

**接入的模型**有三个来源，编号相同时先列的为准：

1. 本配置的 `models`
2. 会话宿主 `session-host.json` 用的通道
3. 模型通道 `model-channel.json`

由上层宿主代答而没有写 `model` 的不算，因为不知道由哪个模型作答。

**分档**，前面的优先：

1. 用户在 `tiers` 里改的档
2. `models` 里该模型自己写的 `tier`
3. 型号名规则，先看配置的 `rules`，再看随工程的 [model_tiers.json](model_tiers.json)。自带规则按 mini、flash、pro、max 这类字样和 15B 以下的参数量归类
4. 都认不出的不分档，不猜

**取用**：

- 同档有几个时取先列的。
- `mid` 是两可的，缺哪一档就补哪一档。
- 只接入一个模型时高低档都用它。
- 某一档没有能用的模型时用别档的代替，结果里 `substitute` 为真，`why` 写明原因。`low_may_use_high` 设为 `false` 后，低档任务不用别档代替，也就不派。
- 接入几个而都没有分档时取不到，要用户指定。
- `assign` 指定的模型用不了时不换别的。

**配置**写在 `<对局>/model-tiers.json`，或用环境变量 `OCS_MODEL_TIERS` 指一个各局共用的文件。设了环境变量就只看它指的那份，两份不合并。各项都可省略：

```json
{
  "models": [
    {"id": "便宜的", "isolation": "context", "channel": {"mode": "command", "argv": ["python", "peer.py"], "model": "my-local-7b"}},
    {"channel": {"mode": "command", "preset": "claude", "model": "claude-haiku-5-5"}, "can": ["long_context"]}
  ],
  "tiers": {"claude-opus-5-6": "high"},
  "assign": {"low": "便宜的"},
  "low_may_use_high": true,
  "rules": [{"pattern": "my-local", "tier": "low", "why": "本机模型"}]
}
```

`channel` 和 `isolation` 的写法同[会话宿主](../roles/integration/README.md#会话宿主)，须写 `channel.model`。`id` 省略时就是型号名。像密钥的内容会被拒绝。

命令行，值写 `auto` 即取消：

```
python -B host_adapter/model_tiers.py show 项目
python -B host_adapter/model_tiers.py set 项目 --tier 编号=low --assign low=编号 --low-may-use-high no
```

程序里：

| 函数 | 用途 |
|---|---|
| `pick(project, tier, need=())` | 按档取通道，返回 `{id, model, tier, config, substitute, why}`，取不到时 `config` 为 None。`need` 写 `isolated` 表示要能开互相隔离的会话，其余对照模型的 `can`。`config` 交给 `ChannelHost(project, config)`，再给 `Workers` |
| `describe(project)` | 界面读：各模型的档位、自动划分的结果和依据，两档各用哪个。不含外部命令的参数 |
| `change(project, tiers=, assign=, low_may_use_high=)` | 界面写：只改给出的项，值为 None 即取消，返回改后的 `describe` |
| `load(project)`、`save(project, config)` | 整份读写，只给宿主用。`models` 里可以写外部命令，不要让浏览器直接提交 |

预留核实另有 `<对局>/low-worker.json`（或 `OCS_LOW_WORKER`），格式同 `session-host.json`，须写 `channel.model`。有它时只用它，不看档位。

## 宿主按 action 驱动

| action | 宿主动作 |
|---|---|
| send | 实际发送时调用 `n = host.sent(packet['decision'])`，仅发送 packet 中的 text。将答复交 `host.receive(n, raw, tokens_in, tokens_out, seconds)`，未知用量传 None。超时调用 `host.failed(n, 'timeout')` |
| awaiting_reply | 重启后沿用 packet 中的 call 接收原答复。确认请求确已中断才调用 failed，不能直接重发 |
| tools | 调用 `host.queries(did)`，只执行用量库中尚未处理的合法请求。完成后重新 prepare |
| retry | 按返回的 wait_seconds 和 how 处理，再 prepare，保留同一决策号 |
| suspend | 回报缺项或预算，不发送，不自动追加额度 |
| report | 调用 `host.submit(did)`，仅读取已核验的存档答复。已绑定方向台的 L3 方案另传 l3 文件，内容须与 proposal 一致 |
| closed | 本次 MODEL 已完成。由调用方按原有授权决定是否恢复 Runtime 主循环 |

did 是当前 MODEL 指令 ID。提交固定使用 run=False，不自动推进阶段。若提交成功后、用量收件前退出，可用原 did 再次 submit，只有能匹配调度日志时才会补记。方向台改变报回结构时应另行核对，不能绕过检查。权限或读点改变引发 ValueError 时停止，回到宿主复核。应用不应把异常当成自动重试许可。
