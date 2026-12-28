# 模型简报 v1

## 直接试用

在主工程根目录执行。第一条只组装文本，不打开会话、不登记用量。第二条只在需要发送且附件就绪时登记一次模型请求。

```powershell
python -B model/cli.py compose model/examples/request-L1-first.json model/examples/brief-L1.json
python -B model/cli.py next loop.sqlite usage.sqlite --brief current-parts.json
```

使用自己的调度器和用量库路径。第二条的 current-parts.json 由宿主在当前读点重新生成，格式见 [示例](examples/brief-L1.json)。沿用原 CLI 不传 --brief 时，继续返回原始请求。对新接入的 MODEL 流程，L 应统一使用带附件的路径，包括查询续问、格式修复和重启后的下一轮。

## Python 调用

```python
from model.brief import compose, task_part

parts = [task_part(request, actor, constraints, "session:task")] + business_parts
brief = compose(request, parts, fixed_ids=["FIX0"], max_chars=6000)
```

独立调用用于展示和校验。正式会话中使用下面这一条路径，避免对同一轮重复组装。

```python
out = session.prepare(ins, state, config, order=order, memory=memory_head)
if out["action"] == "send":
    call_id = session.sent(out["request"], out["brief"])
    prompt_text = out["brief"]["text"]
```

- config 包含 parts，另可给 fixed_ids 和 max_chars。宿主从本次可信指令、行动权、规则及已授权资料建立区块。已有记忆读点时提供最新的 memory_head。会话取配置上限与层级 context_chars 的较小值。
- 只把 prompt_text 作为本轮模型输入。request 留给宿主校验答复，禁止把材料文件、原始存档或模板路径一起发给模型。正式会话沿用原有 received、tool_result、reported 接口。prepare 和 sent 在同一会话实例成对使用。已组装的附件不能跨轮、重复或修改后发送。进程重启后重新 prepare。
- 当 action 为 suspend，检查 reason。brief_incomplete 时按 brief.missing 补资料或调整预算。stale 时更新当前请求与读点。两者都不登记模型调用。tools、retry、report 分支仍由宿主按已有流程处理。仅完成格式修复不会多计一次决策。
- 宿主对资料来源、阵营可见性、试算与实战隔离、时点真实性负责。组合器没有来源数据库，不会从任意 source_ref 路径取文件。它核对请求身份、角色、读点、字段、可见性标记和常见凭据与路径，无法从任意自然语言判断情报真伪。工具返回结果与错误信息同样须先由宿主过滤。

## 区块与触发

每项为 `{section,source_ref,viewer,snapshot,required,body}`。viewer 等于请求 scope.side，snapshot 等于 read_point.snapshot。历史事实可在 body.as_of 或 observed_at 记录原时点，格式为 `{turn,sop}`。本轮可见的未来期限属于计划数据。已观察事实的时点不能晚于请求。T1 和 T4 分别由宿主整合成一份，其他区块可提供多个不同来源，每份均应满足下表字段。

| 区块 | body 必有字段 | 触发与责任 |
|---|---|---|
| T1 | target、clock、actor、permission、constraints、grounds、changed、remaining | 每次必需，A/L 使用 task_part 取指令内容，显式传实际行动方与硬约束。可附 rules、facts。FIX0 始终排第一 |
| T2 | candidates、excluded、gaps、costs、deadlines | C/I/D 交合法候选，按 id 识别。多个候选自动启用 FIX1，已知要选案但候选未到时宿主显式给 FIX1。可附 scope、ranking |
| T3 | evidence、escalations、rulings、affected、previous | D 提供。复评、上报或收到裁决自动启用 FIX2。escalations、rulings 必须与指令一致。可附 rejected |
| T4 | committed_events、spent、pending、stops、alternatives | E/H/I/J1 提供。待决必需，监督交还且无预案切换时自动启用 FIX3。可附 dice、unpaid。普通待决不默认等同监督交还 |
| T5 | goal_id、goal_rev、status、unmet、evidence、deadline | J2 需要人工判断时标 required 或指定 FIX4。可以附 clock。不能代替玩家签署裁决 |
| T6 | lessons | K 的可选经验。每条有 id、rev、statement、scope。source_ref 缺省继承区块来源，标记 advisory。不得作为重新推理的依据 |

业务触发若只在上游可见，由宿主在 fixed_ids 显式指定。FIX1 至 FIX4 分别要求 T2 至 T5 存在，不能用 required=false 绕开。输入顺序不影响区块排序，同区块按来源排序，完全相同的重复项只保留一份。不同内容共用同一来源时停止。固定段按宿主指定的顺序去重，自动补上的片段按编号追加。

正文依次放受信角色、固定段、JSON 数据区和本轮答复约定。正文的字符限额包含标题与换行。超长时依次移除经验及各区块可选的 notes，保留其余结构化明细。仍不足时 ready=false，text 为空。refs、omitted、missing 供宿主审计。登记请求时在用量库的调用 detail 中记录附件与提示词版本。
