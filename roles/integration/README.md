# 局部请求的部署件

正式宿主工厂 `roles.integration.scoped_adapter:open_host`，给 `roles/scoped_host.py` 接上它默认没有的部件。`request`、`request-*` 和 `scoped-*` 不给 `--host` 时就用它。

```
python -B roles/cli.py request 项目 请求.json --session 会话
python -B loop/cli.py scoped-start 项目 spec.json
```

`--session` 会转交给工厂，对弈者和主导者的主会话、受托的子任务、观察者的分方会话都能用。`scoped-*` 没有 `--session`，只打开对弈者或主导者的主会话。

| 部件 | 实现 | 要配置什么 | 没配置时 |
|---|---|---|---|
| 模型通道 respond、recall | [model_channel.py](model_channel.py) | 可以不配，缺省由上层宿主代答 | 请求停在 waiting，等代答 |
| 报价 checks.cost | [vassal/quote.py](../../vassal/quote.py) | 不用配，取自启动交接包和执行账 | 算不全时停在 held，`quote_partial` |
| 批次核算 checks.check:L1 | [vassal/check.py](../../vassal/check.py) | 不用配 | 关键项核不到时停在 `confirmation_required` |
| 计划核验 checks.check:L2、L3、ORG、L4 | [plan_checks.py](plan_checks.py) | 不用配 | 见[计划核验](#计划核验) |
| 执行后对账 audit | [vassal/quote.py](../../vassal/quote.py) | 不用配 | 见[报价与对账](#报价与对账) |
| 真人确认 vouch、token | [vouch_channel.py](vouch_channel.py) | 玩家口令或确认口令，二选一 | 拒绝，`vouch_unconfigured` |
| 盘面投影 board | [host_adapter/board_projection.py](../../host_adapter/board_projection.py) | 见该文件 | 工具报缺口 |
| 本回合天气 | [weather_book.py](weather_book.py) | 用户确认后登记，见[天气](#天气) | 没有天气骰时报缺 |

要增减部件时包一层 `build`：

```python
from roles.integration import scoped_adapter
def build(project, caller):
    got = scoped_adapter.build(project, caller)
    return dict(got, checks=dict(got['checks'], **{'check:L3': 我的核验}))
open_host = scoped_adapter.adapter(build)
```

## 模型通道

工程里没有直接调用模型的代码，模型由上层宿主代答，所以通道不含 HTTP 客户端。两种方式：

**代答（mailbox，缺省）**　请求登记在席位私有目录，局部请求停在 `waiting`。会话里的 agent 照下面四步办，每问一次一轮：

```
python -B roles/integration/model_channel.py pending 项目 --session 会话
python -B roles/integration/model_channel.py show 项目 KEY --session 会话          逐字交给模型
python -B roles/integration/model_channel.py reply 项目 KEY 答复.txt --session 会话   交回模型原文
再发一次同一个 request
```

**外部命令（command）**　在项目目录放 `model-channel.json`，或用环境变量 `OCS_MODEL_CHANNEL` 指一个配置文件：

```json
{"mode": "command", "preset": "claude", "model": "claude-opus-5-6"}
```

`preset: claude` 调用本机的 Claude Code 命令行（`claude -p`），登录状态和密钥由它自己管。换别的命令时给 `argv`，标准输入输出的格式见 model_channel.py 开头。配置里像密钥的参数会被拒绝，登记里不写环境变量和命令的错误输出。

可选的连通性检查会实际调用一次模型并产生费用：

```
python -B roles/integration/model_channel.py ping
```

同一编号只送一次。先登记再送出，外部命令由独立进程看管，宿主被杀后答复仍会写进登记，由 recall 取回。

| 情形 | 结果 |
|---|---|
| 等到 `wait_s` 还没有答复 | waiting，后台继续等，再发一次同一请求即取回 |
| 命令启动不了，或它声明没有送达 | 重试 `retries` 次，仍不行则 waiting，下次再发时送出 |
| 命令出错、输出读不成、超过 `peer_timeout_s`、看管进程消失 | 可能已经计费，不重发。停在“答复不能采用”，由用户决定是否 `request-repair` |
| 模型写坏了格式 | 同上 |

完整循环用同一条通道：`SeatHost(respond=ch.respond, recover=ch.recall)`，`ch = model_channel.open_channel(project, caller)`。

## 会话宿主

[session_host.py](session_host.py) 给观察者的三个会话、子任务和换角色后的新会话用。`Workers(project)` 不给宿主时、`switch` 和 `resume --transition-id` 不给 `--host` 时就用它。模型请求都经上面的模型通道。

一个会话对应 `<对局>/roles/sessions/` 下的一个目录。模型不留状态，每次请求只带这个会话自己的资料、收到的消息和答复。

**要先配置隔离**，写在 `<对局>/session-host.json`，或用环境变量 `OCS_SESSION_HOST` 指一个文件。达不到就阻塞，报 `no_isolation`：

| 作答方式 | 配置 | 隔离 |
|---|---|---|
| 本机 Claude Code | `{"channel": {"mode": "command", "preset": "claude"}}` | 每问另起一个进程，不留记录，不必声明 |
| 其他外部命令 | `{"isolation": "context", "channel": {"mode": "command", "argv": [...]}}` | 部署方声明 |
| 上层代答 | `{"isolation": "context"}` | 部署方声明：每个会话交给一个单独的子代理 |

`channel` 省略时用模型通道自己的配置。

上层代答的步骤：

```
python -B roles/integration/session_host.py start   项目
python -B roles/integration/session_host.py pending 项目                          列出会话和 KEY
python -B roles/integration/session_host.py show    项目 会话 KEY                  逐字交给这个会话的子代理
python -B roles/integration/session_host.py reply   项目 会话 KEY 答复.txt --by 子代理标识
再运行一次 start，或再调一次 Dispatcher.run
```

同一个 `--by` 不能答两个会话。它是自报的，只防误用，挡不住谎报。

建每个会话问一次模型，核对它读到的资料。此后只有待决问题和子任务问模型，每次计费一次。待决答复不合格时重问，同一题最多 3 次，外部命令出错也算一次。

进程被杀后重做同一步，不会再问，已有的答复重新交出。一席失联只重建那一席。

## 计划核验

发布计划之前由 [plan_checks.py](plan_checks.py) 核。正式数据取自席位库、启动交接包、与读点指纹相同的存档、记忆库和执行账。

| 层级 | 核什么 | 不核的 |
|---|---|---|
| L2 回合计划 | `ocs-plan/1` 的结构与引用、资源冲突、任务依赖；阵营、回合、分支、对局；`baseline` 是当前盘面；以格号为编号的账户，库存等于该格散装补给；没了结的任务和占用所列资产是本方的、不在阵亡堆；目标的方向和 L3 已登记；没了结的目标截止不早于现在 | 不以 T 计的账户、不对应一格的账户、在途和预计到达、正式账上的预留、重名的单位、不在主图的单位、里程碑、数额够不够 |
| L3 阶段战略 | 目标、成功条件、里程碑齐全；方向已登记；期限不早于当前回合、不晚于剧本最后一回合和 ORG、L4 的期限；里程碑在期限内；`floor` 连同其他方向的底线不超过盘面上的补给 | 目标文字是否合理、能否达成，与上层的文字是否一致 |
| ORG 方向协调 | 同上的期限；方向编号唯一；关联的 L4 目标在记忆库里已激活；撤掉的方向和它没办完的事项都有去向；交接的事项存在、原方向相符；交接的预留合计不超过正式账 | 兵力、轴线、责任区；新方向的登记；预留逐笔属于谁 |
| L4 总战略 | 同上的期限；引用的胜利条件在启动交接包里有登记 | 照这个组合能否取胜 |

结果里 `defects` 是不符的，`checked` 是核过的，`unchecked` 是没核的和原因。取不到正式数据的项列在 `unchecked`，不算通过，也不因此拒绝。

账户和 `floor` 里写的格号按同一条规则判（`host_adapter/calc_review.py` 的 `hex_standing`），先看准备阶段有没有把格号登记完：

- 登记完了，计划却写了一个没有的格号，或这份存档没用到的图板上的格号，列入 `defects`，要重新推理
- 格号存在、存档里也读得出，只是所在图幅没有与印刷格号对照过：照常与盘面比库存，相符进 `checked`，不符进 `defects`，文字里注明“格号来自未对照的图幅”，另请求重新核对格号
- 其余没有登记完的，列入 `unchecked`，下一步是重新核对格号。未对照的图幅上找不到的格也在这一类，不能断定它不存在

后两类都在 `recheck` 里逐项给出 `{action: "recheck_hex", hex, item, reason}`，发布结果里在 `values.recheck`。

登记完指四条都满足：数据包有格网；存档读得出；格号所指的图幅与印刷格号对照过，存档里也读得出那里的格号；写法只对得上一格。看不出指哪张图幅时，主图上用到的图幅要全部对照过。

带冒号的池子和不在主图上的格也列在 `unchecked`，但不用重新核对格号。

写计划时要注意：

- L2 不是 `ocs-plan/1` 也没有模板的一律拒绝。`accounts` 的 `stock` 写现有库存，`assets` 写算子编号、数据包别名或唯一的名称，`baseline` 写当前盘面指纹，盘面走动以后要更新
- L3、ORG、L4 的 `deadline` 写成 `T6` 或 `{"turn": 6}`。只交规划模板的拒绝，那是供选择的分析
- L4 用 `victory` 列出对应的胜利条件，写条号（从 1 起）或原文。目标或成功条件里照抄了条文也算

两种情形没有登记核验件：

- 启动交接包没有胜利条件时不给 L4，发布停在 `check_missing`，要补启动数据
- L3 接了方向台时由方向台校验（`directions/l3.cjs`），不用这里的

发布被拒（`effect_rejected`）时，结果的 `values.missing` 逐条写明哪一项、计划写了什么、正式数据是什么，`values.unchecked` 是没核的项。改好后换一个请求编号另发。发布前想先看，用这条，只算，不登记：

```
python -B roles/integration/scoped_adapter.py plan 项目 草稿.json --session 会话 [--level L3 --target L3:D1]
```

## 天气

中途入局而执行账没有本回合天气骰时，由用户看着盘面说明，再登记：

```
python -B roles/cli.py confirm-weather 项目 天气.json --session 会话 --reason 用户原话
{"north": {"ground": "dry", "flight": "normal"}, "south": {"ground": "dry", "flight": "normal"}}
```

- 只写用户确认过的栏，没写的列在返回的 `left` 里，工具照旧报缺
- 来源写成 `user:weather:序号@T回合.节点:盘面指纹`。与记录板标志不同时工具报矛盾
- 同一回合内有效。盘面经已确认的回执往前走不必重报，撤回重来或手工走子之后要重新确认
- 只收主会话，观察者局收协调者会话。与 `request-answer` 一样只核会话，不核是不是真人

## 报价与对账

单位是 T（1 SP = 4T）。规则数值取自 `vassal/rules/ocs43.json`，算子数值取自区域资料、数据包和启动交接包，盘面取自起点存档。算不出的列进 `unpriced`，整份标 `partial`，不给总额，也不估。记 0 的项都写明不收费的条款。

```
python -B roles/integration/scoped_adapter.py quote 项目 批次.json --session 会话       逐项报价，请求停在 quote_partial 时用它看缺什么
python -B roles/integration/scoped_adapter.py reconcile 项目 指令编号 --session 会话    落子后对账
```

对账比较三个数：报价、执行账里已发布的收付、起终点存档上本方补给总量的差。

| status | 含义 |
|---|---|
| match | 三者相符 |
| explained | 不符，但差额正是报价单写明的不定项能产生的数，见 `uncertain`（战斗之后的任务没有执行到、突围骰、空运途中受损、停下来等答复） |
| mismatch | 对不上，见 differences |
| unverified | 报价本来就不全，或存档已丢失 |
| unlanded | 执行账上没有这一批 |

局部执行确认后自动对一次，`request-close` 收尾时再对一次。结果在执行说明的 `values.reconcile`，`mismatch`、`unverified`、`unlanded` 和对账出错另写进 `unresolved`。只读，不影响已落的子。完整循环里的执行不自动对账，用上面的命令。

报价不全时，没报出的项列在结果的 `values.missing` 和 `unresolved` 里。

取决于选择或骰的费用不替人选：该项列出 `branches`（每种情形的 T 和条款）、`decided_by`，`T` 取最高的一种，整份另给 `range`（最低到最高）。额度按最高的占，确认后也按它记已用，实付更少时差额不退。

- 突围所载补给（12.8e）：按成功点数分支，用区域资料或缺省的裁定
- 恢复内部储备（12.10e）：补给够时是定数；不够时按恢复次序分支，次序写在 `recovery_order` 里就取那一种
- 防守补给（12.4）：由对方选，列在 `others`，不进本方总额；本方是守方时才算进来
- 答复待决：带答复的指令按答复报，连同排在后面的任务；还没有答复时按各种可能报，标 `undecided`，不能用来占额度

缴获（9.14）使存量增减的，对账单列在 `captured`，不算不符。

报不出价的：

- 设施炮击，直到规则数据登记设施表的费用行（`vassal/rules/ocs43.json` 的 `facility_table.cost`，8 个数），或区域资料给出 `facility_cost`
- 补给检查，而本方有单位的内部储备状态没有基线（区域资料 `internals`）
- 原生列表里建造、修复没有同时写支出，`lookup` 炮击没有写支出，或经右键菜单做的行动
- 没有区域资料的参数单、查不到移动类型的算子、路上有没归类的算子

## 真人确认

人工定论要由主会话里的真人确认。单次授权、指定和撤销子任务不经这里，与长期执行权一样凭用户原话，席位配置了玩家口令时另须 `--token` 相符。确认要两样：为这一件事现出的一次性确认码，和只有用户知道的口令。确认码绑定请求、待办、结论、依据和回执，五分钟内有效，只能用一次。

口令二选一，由用户自己设：

- 席位的玩家口令 `session.json` 的 `seats[席位].auth.player`（SHA-256，见 [session/README.md](../../session/README.md)）。有它就用它
- 确认口令，用户在自己的终端运行 `python -B roles/integration/vouch_channel.py setup 项目 --session 会话`

之后用户在自己的终端运行原来的命令（如 `roles/cli.py request-verdict`），照屏幕输入确认码和口令。答复文件要用文件给，不要用 `-`，标准输入得留给用户。经模型的命令工具、管道、重定向运行一律拒绝，`--token` 也不算确认。图形界面在进程内用 `pending`、`show`、`confirm`，见 vouch_channel.py 开头。

确认记录：`python -B roles/integration/vouch_channel.py history 项目 --session 会话`。

挡不住的：能以用户身份在本机任意运行代码的程序可以改本工程、伪造控制台输入、截取键盘。防线是口令不告诉模型、不写进文件。
