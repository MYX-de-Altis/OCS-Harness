# OCS 回合查询工具 v1

## 调用与权限

首次使用时由宿主询问玩家区域文件 `sector_path` 和项目数据包目录 `pack_dir`。只查已有包时只需后者。建议传绝对路径，后续调用复用本项目的回答。路径只经宿主参数或可信 source 传递，不写入模型的 ctx 或 args。

```python
from perception.gen_pack import generate
from turn_tools import run

# 当项目需要从已标定区域生成两张表时才调用
generate(sector_path=sector_path, pack_dir=pack_dir)
result = run(name, ctx, args, source, pack_dir=pack_dir)
```

- 需要问答时可用 `generate(ask=input)` 或 `run(name, ctx, args, source, ask=input)`。也可以传宿主自己的问答函数。回合工具仅在需要查表且未提供目录时询问。
- CLI 用 `python -B perception/gen_pack.py --sector "区域文件路径" --pack-dir "数据包目录"`。在终端缺参数时会询问。生成器沿用 GBII 区域格式，只写入或覆盖 counters.json、hexes.json。完整数据包仍需 pack.json 和相应的表。
- 回合 CLI 可传 `--pack-dir`。用 `--request 请求.json` 代替 stdin 时可在交互终端询问目录。注册入口用可信来源的 `source.pack_dir`。未提供目录且无问答函数时，依赖查表的工具返回 `missing_pack_dir`，由宿主取得答案后重试。不会自动选用样例包。

在 `ocs-decision-harness` 目录执行，使用 Python 3.6+ 和 jsonschema。可直接复跑的输入见 [query.json](examples/query.json) 和 [source.json](examples/source.json)。样例网络是虚构的，预期 A→B→C，每段预留后可用 3T。

```powershell
Get-Content -Raw -Encoding UTF8 turn_tools/examples/query.json | python -B -m turn_tools transport.network --source turn_tools/examples/source.json
python -B tools/cli.py validate --sources
```

- 独立 CLI 从 stdin 读一次 `{ctx,args}`，输出一次业务结果。主工程通过 [toolspec.json](toolspec.json) 自动发现八个名称，调用时在 ToolResponse.result 取业务结果。宿主可在**单次调用的子进程**中设置 `OCS_TURN_SOURCE` 为可信 JSON 文件路径。不要在共用进程中并发修改环境变量。
- 进程内可用 `from turn_tools import run`，然后 `run(name, ctx, args, source)`。source 是宿主提供的字典，source.ctx 必须与请求完全一致，含视角、分支、时钟、盘面和版本。每次刷新后重新绑定。没有绑定时仅在已有资料能支持的范围内计算。
- 模型只能向宿主提交业务参数。注册表限定 tool、scheduler、reviewer 和 player 角色。宿主负责检查会话权限、投影视角及来源真实性。禁止模型填写 ctx、指定路径、构造规则表或回执。CLI 的输入文件和进程环境属于可信宿主边界，字段相同本身不能证明来源真实。
- 输出统一为 `{coverage,gaps,evidence,data}`。先检查 coverage，再看 data。partial 和 unknown 不得自动放行。完整的天气查询也可能只返回 next_roll。规则复核另看 verdict。参数结构、读点不一致等错误走非零退出或工具错误。八项均不更新盘面、支付、生成正式骰或 VLOG。

## 给数据提供方的约定

| 工具 | 宿主数据与适用范围 |
|---|---|
| `transport.network` | `networks.road` 或 `networks.rail`，有 source_ref、unit、complete、edges，可选 nodes 和 pools。边含 id、from、to、capacity、open，默认单向，可设置 bidirectional 和 pool。reserved 是各边已占额度，池扣除各归属边上的预占之和。同一笔池预占只在一条归属边登记。单批不拆运，在可满足运量的路径中取最少边数。remaining 为本次申请前可用量。缺拓扑、容量或端点不能推断断路。现有 GBII 容量标志不足以还原全网。没有现成 networks 时，若数据包 transport 表有 `hex_networks.<kind>`（unit、capacity、可选 pool），由 [perception/networks.py](../perception/networks.py) 从 hexes 格边表生成，断轨与池余量取 source 的 `network_state.<kind>`（open、default_open、pools），缺项一律为缺口。跨任务预占用 [planning/routes.py](../planning/routes.py)：`reserve_route` 登记路线，`edge_reserved` 汇总成 reserved。 |
| `scenario.arrivals` | date、calendar 的 source_ref、complete 和 entries。entries 与 returns 沿用第 3 节到达结构，entry_options 为对象数组。可附 when 约束，核对开放入口、ZOC、容量等由宿主投影的事实。可用 source.fulfilled 和 source.returns 复核已兑现 ID 与返回记录。过期未兑现项仍算到期，受阻项给缺口，未来项不占当前资源。原始日历只有月份时不编造具体到达日。calendar 由 `arrival_rules.from_package(Package, side, now=…)` 从启动交接包换算（换算缺口经 calendar.gaps 带入结果）；兑现、撤回、重建核对与防重用 `arrival_rules.check/settle/check_rebuild`。入场文字还没标定成格时，`keep_open=True` 保留该项（entry_options 为空，另记 entry_hexes_unregistered），否则整项丢弃；行里的单位自带 `ids` 时直接用。启动数据没有日程的项目，可用 `startup/extensions.py enable` 登记从模组到达表抽出的扩展表，见 [extensions/README.md](../perception/packs/gbii-cb-6.22.0/extensions/README.md)。 |
| `scenario.special` | special 为剧本规则实例数组。每条给 match（与四个 args 字段完全相同）、source_ref、actor、segments、when、costs、effects、choices。available 按账号和资源索引到 amount、unit，表示扣除预留后余额。相同账号的多笔费用先求和。无唯一实例则无法确认资格。宿主无实例时改查数据包 files.special（ocs-special/1，结构见 [special_rules.py](special_rules.py)），按 ctx.scenario_id 取剧本条目，不适用须有剧本依据，未列出即待核；效果 params 附 duration（starts、expires）。空海交 H、运输补给交 G，只给缺口不放行。`scenario.specials` 按剧本列全表。E 确认回执后用 [special_apply.py](special_apply.py) 的 apply/expire 把修复写回路网 open 与 field_ops 格边，同一事件只生效一次。工程没有附带真实剧本的专规表。 |
| `actions.legal` | 见下文。只有实际行动方、视角和本方一致、权限为 execute 且前置检查通过时才返回可执行候选。生成候选不代表已批准落子。 |
| `phase.survey`、`phase.close` | 读取 memory-design/sop.csv 全 34 个节点。变体用 source.sop 行数组和 sop_ref。宿主从 F/G/H 等独立计算 phase.coverage（当前行每个 rule_topics 到证据引用的映射）、phase.obligations（包含已办项）、pending、events、可见 facts 和 invalidate。缺主题、缺待决信息、缺事件账均不能关闭。 |
| `rules.verify` | 根据独立的 verify[op] 和双快照核对一条已回放事件。支持 spend、transfer、move、refit。执行器的成功回报不能单独作为验收结论。其他动作或未覆盖规则返回 unknown。 |

source.projection_missing 是宿主说明取不到哪些来源的缺口数组，仅在结果不是 complete 时并入 gaps。工具用到的来源本身有缺口时（scenario.special 所用账户的余额、actions.legal 的预留账），由工具经 `q.noted` 记入，结果不会是 complete。由存档生成 source 的实现见 [board_projection.py](../host_adapter/board_projection.py)。

共用 when 表示可见 facts 上的逐键等值条件。未知、null 或 known:键 为 false 时不满足自动放行要求。事件按 id 唯一，携带 turn 和 sop。宿主只提供读点之前已提交、对本视角可见的事件。

### 行动前检查

- 宿主提供 vsav 路径、pending、ledger。ledger 含 item_id、reserved、event_ids、batch_shas，表示该事项以外的预留（来源到整数 T）、已用事件 ID 和本起点已提交批次摘要。直接向现有 vassal/check.py 提供只读账本，不新建数据库。
- 反应与进击（turn_tools/windows.py）：reaction_move、exploit_move 也生成移动候选，逐单位按检查点 modes 账只放行本阶段已释放的预备或进击模式单位，额度按 modes.factor；operations 含 release 时在 task_windows.release 的环节给出释放候选。缺模式账、模式未知记缺口。phase.survey 用 `Runtime.bind_survey(host, enumerators=windows.ENUMERATORS)` 接入 reaction、exploitation 枚举器，按单位给出授权方、可用额度和放弃选项（choices）。
- spend、transfer、refit、cleanup 从宿主已核定的 options[op] 实例列表筛选，含 items、actor、segments、when、rule_refs、params。params 取对应原生动作字段，去掉 action 与 event。整备须有区域资料。宿主负责提供完整的实例范围、额外专规及跨批限次条件。无对应范围时返回缺口。候选 ID 按当前事项和实质参数稳定生成。
- 交战类（turn_tools/engage.py）：operations 含 overrun、regular、barrage、bombing 时从实盘（profile + 存档）枚举候选，补给按本方补给堆直接取或经 HQ 投送各出一个候选，逐项交 vassal/check.py；只有 status=pass 进候选，结算时才产生的项列在 missing。图上补给不够、下单后将自动动用内部储备的候选带 notices（哪些单位、状态怎样变化），costs 只列真实付出的图上 T。每个候选带 actor、owner、window（turn、sop、segment、允许环节、规则出处）、missing。原生核算按数据包 pack.json grid.adapter 判断，不按模组名。L1 备料用 `Runtime.bind_legal(host)` 接入，候选写到备料目录 legal.json（turn_tools/legal_bind.py）。

### 阶段交接

每次 SURVEY 和 CLOSE 都应加载新投影。CLOSE 从 phase.obligations 重算，不能用上次返回的列表代替。完成事件 kind=done，放弃为 waive，延期为 defer，均含 obligation_id 与 actor。放弃与延期还需 authorized=true，放弃事件须与 waivers 引用一致，延期须有未来的 wake 时点。强制项不得放弃。pending 优先于普通事项，处理后用对应 done 事件解除。调用 `turn_tools.phase.to_report(result)` 得 Runtime 所需字段，另存 obligations。missing 由 Runtime 处理。34 节点测试验证来源覆盖与错误阻断，不代表所有剧本业务都已枚举。

### 独立验收

ctx.snapshot 指向起点。声明含 event_id、op、side 和相关字段。after.events 必须有对应 id 与原 declaration。核验前，宿主应从执行账读取已经确认的单事件回执及其 source。多事件批次要先切分证据。verify[op] 含 rule_refs、segments、complete、match 和 conditions。match 固定适用来源、目标及单位等身份。conditions 各项为 ref、path、equals，按执行前事实判断。支付和调拨预期量取规则实例 amount_T，移动消耗取规则实例 mp[单位]，整备容量与费用取 vassal/rules/ocs43.json。资源读 resources[账号].T，回执 spent.SP 单位为 T。调拨核对两头存量并禁止另计消耗。证据不齐不能返回 pass，任一明确违反项返回 fail。
