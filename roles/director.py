"""主导者（director）的参谋入口。区分四类请求，并接到 D/L 的局部调度；局部计划发布；
单项执行。Python 3.6+。

  director_request(project, caller, request, host, guard=None) -> dict
  director_resume(project, caller, resume, host) -> dict       用户的答复、人工定论送回原请求（各角色共用）
  local_request(project, caller, request, host, guard=None) -> dict   同样的请求，对弈者主会话、观察者分方会话也能用

对弈者、观察者席位的局部执行
  这些席位默认有执行权，publish、execute_one 可以不带 grant_id：授权账按请求签一张单次授权（编号 own/<请求>），只认这个请求、
  这一批，办理、占用、核销与主导者相同。席位是 plan_only 时拒绝，除非带着用户的单次授权。协调者没有执行权。
子任务
  默认没有 publish、execute_one。主会话或玩家用 roles.delegation 开放后，带着子任务自己的 caller 来办：先按请求登记占一次委托，
  再以席位（父会话）的身份走同一条路，不另签身份。执行前每道门禁都重新核委托；主会话没有的权限，子任务也没有。
  撤销用 withdraw 收回已签的授权，并释放还没调用执行器的占用。
同一批次不重复执行
  完整循环执行事项批次前经 seat_gate：同盘互斥被占用、或这一批还在某个局部请求手里，都不执行；放行时一直持有互斥，局部请求这时报
  mutex_busy。观察者席位的完整循环由 roles.dispatch.Dispatcher 提交，用同一个检查 loop_claim。

四类请求（request['kind']）
  query        只读查询。纯参数计算器（host_adapter.catalog.CALCULATORS）在本地直接算，不调模型、不经宿主派发；
               其他工具要宿主资料，交 start_scoped(kind=query) 由宿主的获准处理器执行，同样零次模型
  consult      限定范围的局部推理，只返回建议。走 start_scoped(kind=consult)：根任务内可层内复评、跨层往返，
               下级的结论与证据逐层交回调用层，最后由根层作答
  publish      发布一个计划版本。必须带 grant_id；只有这一类和 execute_one 可能改变正式状态
  execute_one  执行一个批次。必须带 grant_id
  未明确要求改变正式状态（query、consult）时一律只返回建议或观察，commit_ref 恒为空。
  publish、execute_one 同样交给 start_scoped。publish 的正式效果由宿主经 PlanDesk 接 L-E.02，
  execute_one接 L-E.03：见下文“计划发布”“单项执行”。

计划发布
  PlanDesk(host, rt, authority, session_root=None) 包装受信任的宿主，补上 publish 需要的 review、commit、published、
  reconcile、recover、scoped_grant、scoped_records、effect_answer，分别接 scoped_effects 的 review_plan、publish_plan、
  published_receipt、recover_plan；授权读取与占用接 Authority.plans()（host_adapter.authority.PlanGrants）。
  计划内容由宿主保存：desk.add_draft(request_id, report)，report 为 {proposal, candidate?, watch?}，接了方向台的 L3
  为 {reply: 方向台答复全文}。模型不能借答复改写要发布的内容。
  发布走原版本校验（Scheduler.report 或 wire.report_l3），一次请求只报回这一条 MODEL 指令，随即交还：
  不取下一条指令、不执行发布唤起的事项。旧版冲突（计划版本、读点或授权在复核后变了）报 stale，不覆盖。
  完成时 answer.values 列出 published（发布后的版本）与 invalidated（随之失效或唤起的计划、事项）。
  缺入口或缺资料而没有发布时，answer.values.missing 列出 [{code, path, need}]，need 写明怎样补。

单项执行
  同一个 PlanDesk 另接 execute_one：review、commit、published、reconcile、recover、effect_answer 分别接
  scoped_effects 的 review_batch、execute_batch、executed_receipt、recover_batch、execution_answer。
  用户明确提出的那一个操作由宿主保存：desk.add_batch(request_id, item, batch, report=None)。item 须就是请求的根目标，
  batch 是执行器批次原文，report 只收 D-S 的 BATCH_REPORT（事项还没核准时随准入交原核算）。模型的答复只是依据，
  不能改写、增减要执行的批次。
  正式流程已打开同一事项、同一批次的 EXECUTE 时接续那一条；否则以草案经 D-S.admit_one 准入（原核算、原调度器出指令），
  再由 host_adapter.staff.execute_one 只跑这一批。本入口不伪造 open 指令，不为取得 EXECUTE 启动完整循环，
  执行后不取下一条指令：别的已就绪事项（例如随后的进攻）原样留在正式议程。
  正式待办是别的指令时报 formal_busy，原 open 不动。授权只认根目标这一项（Authority.reserve 核事项与报价），
  费用超出授权余额、批次属于别的事项都在动用执行器之前拒绝。同一效果再来只取回原回执，不再执行、不再占额度。
  执行后出现的新选择（盘面待决）随 answer.unresolved 交还，不代为答复。
  mutex 是同盘互斥：PlanDesk(..., mutex=board_mutex(project)) 用本文件的 board_mutex（ 提交账无在途、共同盘面可推进、
  同一时间只办一项）；也可由宿主自带。正式落子经  串行提交：宿主把 Runtime 的 EXECUTE 处理器登记为
  serial_handler(project, caller, execute)（即 roles.commit.seat_handler）。给了 project 时，确认后按提交号调
  roles.sync.sync 补各方视角，结果放在 answer.values.board。
  准入后、占用授权前退出会在正式库留下一条 open EXECUTE。serial_handler 自带执行前闸门 loop_gate：主导者的 Runtime 若被
  完整循环驱动（Runtime.run、submit 后续跑），事项批次一律不执行，交还并指明由原请求续办（报 grant_required），同盘互斥
  被占用时报 mutex_busy。只有经授权占用的 staff.execute_one 能执行它。

授权（，P27）
  默认单次精确授权，只能用一次。草案批次的单次授权由宿主在用户批准时签发：
    authority.issue(gid, 原文, [item], 'move', caps, request_id=rid, batch=批次原文)
  绑定请求编号、事项与批次指纹（host_adapter.authority.batch_mark），PlanDesk 在复核与提交时核对请求编号。
  持续授权只按用户原文签发（persistent=True，须有截止点与额度），额度跨请求累计，不能用于完整循环。
  Authority(rt, quote, project=本局) 使授权绑定角色代次：换角色或换边后（epoch 变化，切回也不复原）旧授权一律拒绝，
  迁移冻结期间不签发不使用。PlanDesk 给了 project 时，授权账绑定的须是同一局。

席位实权与长期执行权
  主导者席位默认 plan_only。带着可用的 grant_id 来办时，director_request 只在这一项请求期间把实权开到 execute，办完即收回。
  窗口只供这一项请求用；进程中途被杀留下的窗口别的进程用不了，遇到即收回。那时已占用授权或已落子的，由原请求编号续办；
  授权其后被撤销的，只核清已落子的、释放没落子的，不再落子。
  用户授予长期执行权（roles.entry.grant_standing）后，publish、execute_one 可以不带 grant_id：由授权账按每个请求签发一张
  单次授权（Authority.derive），其余核对、占用和核销不变。用户取消后回到逐次授权。

资源核销
  报价接可信核算：Authority(rt, host_adapter.authority.cost_quote(rt, 'cost'), project=本局)，核算工具登记在
  Runtime(checks={'cost': 工具})，按完整批次给出 move（调拨）、spend（消耗）、reserve（预留上限，可省）。
  执行前整笔预留；PlanDesk 在 commit、recover 拿到回执后按原指令号（发布为 publish:<hash>）与正式账上的原回执核销
  （Authority.settle）：confirmed 记实用、退回预留余量；rejected 且  账上不是已执行时整笔释放；unclear、retry 保持占用，
  所以结果不明的那笔占住额度，下一笔超额即拒。同一回执再核一次累计不变，回执不同不改账。
  恢复时（recover）：从未占用或已占用而执行器尚未调用的续办是第一次执行，用完整的 board_mutex（ 在途核对不跳过）；
  后者若授权已不能用（换代、换边、撤销、过期），不续办，按“执行器从未调用”的证据释放占用，报 grant_refused（确定没有执行）；
  迁移冻结中只报 held。执行器已调用过而  提交账上这条仍在途或不明时，先用 commit_hooks（{caller, recover, verify?,
  exited?, guard?}，即 roles.commit.recover 的参数，可由 roles.commit.gate_hooks 得到）核清；仍不明就只读取回执，不驱动原 Runtime。
  人工定论（adjudicate）：正式账与  都核不清时，宿主核证过的人的结论先对照  提交账，再经正式入口入账，随后按同一结论
  了结  上的原提交并核销占用。 上的记录与结论相反时拒绝，几本账都不动。
  交还内容 answer.values.ledger 是这笔占用的核销现状（Authority.entry）；Authority.ledger() 是全部授权与未结费用摘要。

request（宿主生成 request_id；模型不能填身份、授权或路径）
  request_id   非空字符串
  kind         见上
  level target objective watch   根任务：层级、目标键（L4、ORG、L3:方向、L2:回合、L1/L0 事项 ID）、问题、关注的事实
  scope        {levels, targets, tools}，均可省略：levels 缺省 [level]，targets 缺省 [target]，tools 缺省 []
               （query 缺省为 [tool.name]）。根必须在范围内，范围只能由用户给出，模型不能扩大
  limits       {steps, decisions, requests, tools, depth, elapsed_ms}，六项都要给，即本次的调用上限
  exit         可省略；给了就必须与种类相符：query→observation，consult→advice，publish→version，execute_one→receipt
  tool         {name, args}，仅 query 且必需
  grant_id     仅 publish、execute_one；没有有效的长期执行权时必需

caller 沿用角色约定 {game_id, branch, session_id, epoch, kind, side}。kind 只收 main 或 child（child 另带 parent_id、task_id）。
身份以宿主登记为准：host.scoped_source 给出的登记身份与 caller 不符即拒绝，不信报文。

guard(project, caller, action, point) 是  的角色门禁，缺省用 roles.access.guard（可注入）。action 沿用 roles.json：
query→query，consult→local_loop，publish→publish（entries，借用 execute_one，须实权 execute），execute_one→execute_one。
主导者主会话须先由宿主 access.register_main(project, session_id) 登记，caller 用 access.issue 签发。

返回 {schema, request_id, kind, exit, route, status, reason, answer, usage, resume_ref, commit_ref}
  route    direct（本地计算器）或 scoped（局部调度）；请求在进入任何一条路之前被拒时为 None
  status   completed、waiting、held、limit、rejected、stale、unclear、cancelled，含义同局部调度的 Result
  answer   consult 完成时是根层的 {summary, values, evidence, costs, unresolved}；direct 查询是 {tool, args, result}
请求格式不合格、角色或身份不符时返回 rejected，不调用宿主的派发，也不写任何库。

只关闭“自动选取下一独立事项”和“阶段推进”：本入口不构造正式 Runtime，不调 Scheduler.next/decide，
不同步记忆库；无关的高优先级事项和原 open 指令原样保留。重复推理由原决策账拦截（held / no_new_basis），
本入口不另建判重表，也不因换请求编号、换层级写法而放行。
"""
import contextlib
import json
import sqlite3
import sys
from copy import deepcopy
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
LOOP = ROOT / 'loop'
for extra in (str(ROOT), str(LOOP)):
    if extra not in sys.path:
        sys.path.append(extra)

import scoped_effects as effects              # noqa: E402
import scoped_protocol as protocol            # noqa: E402  loop/ 下的模块按顶层名导入，与 loop 自身一致
import scoped_runtime                         # noqa: E402
import scoped_store                           # noqa: E402
from scoped_view import ScopedError           # noqa: E402

SCHEMA = 'ocs.director.result/1'
# 种类 → (roles.json 的动作, 出口)
KINDS = {'query': ('query', 'observation'), 'consult': ('local_loop', 'advice'),
         'publish': ('publish', 'version'), 'execute_one': ('execute_one', 'receipt')}
FORMAL = ('publish', 'execute_one')           # 只有这两类可能改变正式状态
LIMITS = ('steps', 'decisions', 'requests', 'tools', 'depth', 'elapsed_ms')
CALLER = ('game_id', 'branch', 'session_id', 'epoch', 'kind', 'side')
IDENTITY = ('game_id', 'branch', 'session_id', 'epoch', 'side')     # 与宿主登记逐项比对
FIELDS = {'request_id', 'kind', 'level', 'target', 'objective', 'watch', 'scope', 'limits', 'exit', 'tool', 'grant_id'}
ZERO = dict.fromkeys(protocol.COUNTS, 0)    # 用量：steps、decisions、requests、tools、elapsed_ms
PLAN_LEVELS = effects.LEVELS['publish']     # 计划发布适用的层级
# 计划发布所需的宿主回调（与 scoped_runtime._register 的要求相同，另加 scoped_grant 和 published）
PUBLISH_CALLBACKS = ('scoped_grant', 'guard', 'review', 'commit', 'published', 'reconcile', 'recover', 'scoped_records')
# 两类正式请求共有的停因：原因码（只认特定位置的写作“原因码 位置”）→ 怎样补
SCOPED_GAPS = {
    'stale runtime.links': '记忆库或方向台比调度器新：先由宿主同步来源（ScopedHost.sync_sources）再原样重发；读点因同步而变时另发请求',
    'sources_unreadable': '方向台或记忆库读不到：先恢复 links 指向的文件',
    'child_unusable': '下级的答复不能采用：宿主登记重问（ScopedHost.format_repair）或放弃这个下级（drop_child）后原样重发',
    'duplicate_escalation': '同一上报已由另一请求提出：先取消那个请求（cancel_scoped）再原样重发，会重新问一次',
    'effect_unclear': '原提交是否生效还没有核清，不会重做：原样重发只再核一次；仍核不清时由主会话的用户下结论'
                      '（ScopedHost.supply_verdict，经 director_resume 送回），授权在此之前保持占用',
}
# 没有发布时可以补的缺项：原因码 → 怎样补
PUBLISH_GAPS = dict(SCOPED_GAPS, **{
    'host_callback_missing': '宿主缺少计划发布回调：用 roles.director.PlanDesk(host, rt, authority) 包装宿主',
    'grant_adapter_missing': '授权账缺少发布占用入口：grants 用 Authority.plans()（host_adapter.authority.PlanGrants）',
    'review_refused': '宿主没有这次请求的计划内容：先由宿主 PlanDesk.add_draft(request_id, 答复) 保存用户授权的修改',
    'admission_required': '目标计划当前没有等待答复的正式 MODEL 指令，或该层由玩家制定：须由正式流程先把它排为 open，'
                          '本入口不代为领取',
    'formal_busy': '正式待办不是这份计划的指令：待原待办办完、正式流程排到该计划后另发请求',
    'check_missing': '该层没有登记计划校验（check:<层级>），不能发布',
    'ruling_pending': '尚有须同时裁决的上报：先由有权者裁决，再发布',
    'evidence_gap': '提案所引工具结果不完整：补齐查询后另发请求',
    'grant_refused': '授权不存在、已撤销、已用完或不属于这盘对局：须由用户重新授予',
    'grant_revoked': '授权已撤销：须由用户重新授予',
    'grant_expired': '授权已过期：须由用户重新授予',
    'over_budget': '发布额度已用完：须由用户追加授权',
    'wrong_grant': '授权不是计划发布：须由用户授予 publish 授权',
    'scope_expansion': '实际改动超出请求范围或授权事项（联合 L3 会重写全部方向）：须扩大范围并由用户授权',
    'board_rejected': '方向台没有通过这份答复：按所列原因改好，另发请求',
})
EXECUTE_LEVELS = effects.LEVELS['execute_one']
# 单项执行所需的宿主回调（scoped_runtime._register 的要求）
EXECUTE_CALLBACKS = ('scoped_grant', 'guard', 'review', 'commit', 'published', 'reconcile', 'recover', 'scoped_records',
                     'mutex')
EXECUTE_GAPS = dict(SCOPED_GAPS, **{
    'host_callback_missing': '宿主缺少单项执行回调：用 roles.director.PlanDesk(host, rt, authority, mutex=...) 包装宿主',
    'mutex_missing': '宿主缺少同盘互斥：PlanDesk(..., mutex=roles.director.board_mutex(project))',
    'review_refused': '宿主没有这次请求的批次：先由宿主 PlanDesk.add_batch(request_id, item, batch) 保存用户明确提出的操作',
    'batch_missing': '宿主没有这次请求的批次：先由宿主 PlanDesk.add_batch(request_id, item, batch) 保存用户明确提出的操作',
    'admission_required': '没有正式指令，也没有可准入的草案：先保存批次',
    'formal_busy': '正式待办是别的指令：待原待办办完后另发请求，本入口不动它',
    'grant_refused': '授权不覆盖这一项、这一操作或这笔费用，或已用完、已撤销：须由用户重新授予',
    'over_budget': '费用超出授权余额：须由用户追加授权',
    'scope_expansion': '批次不是请求的那一项：须另发请求并取得授权',
    'evidence_gap': '提案所引工具结果不完整：补齐查询后另发请求',
    'quote_partial': '报价不全，不签授权也不执行：补齐下列各项的规则数值、算子数值或付款来源，或改用能报全的批次',
    'no_executor': '没有唯一可用的执行器：宿主先登记 EXECUTE 处理器（经 R4 串行提交用 serial_handler）',
    'runtime_limit': '运行额度用完或已停滞：先由用户放宽 Runtime 限额',
    'mutex_busy': '另一项正式执行正在进行：稍后再发',
    'commit_open': 'R4 提交账有在途或回执不明的提交：先由 roles.commit.recover 核清',
    'board_blocked': '共同盘面不可用：先按 problems 修复',
    'board_sync': '共同盘面有未补的同步：先 roles.sync.sync',
})
GAPS = dict(publish=(PUBLISH_GAPS, PUBLISH_CALLBACKS), execute_one=(EXECUTE_GAPS, EXECUTE_CALLBACKS))


class DirectorError(ValueError):
    """本入口的拒绝。code 是稳定的原因码，path 是出错字段。"""

    def __init__(self, code, why, path=''):
        ValueError.__init__(self, '{}{}：{}'.format(code, ' ' + path if path else '', why))
        self.code, self.path = code, path


def _need(ok, code, why, path=''):
    if not ok:
        raise DirectorError(code, why, path)


def _text(x):
    return isinstance(x, str) and bool(x.strip())


def _names(x):
    return isinstance(x, list) and all(_text(v) for v in x) and len(set(x)) == len(x)


# 读请求 -----------------------------------------------------------------
def read_request(request):
    """核对并补齐缺省值，返回副本。不做任何读写。"""
    _need(isinstance(request, dict), 'bad_request', '请求须为对象', 'request')
    extra = sorted(set(request) - FIELDS)
    _need(not extra, 'bad_request', '不认识的字段 ' + '、'.join(map(str, extra)), 'request')
    r = deepcopy(request)
    _need(_text(r.get('request_id')), 'bad_request', '须有宿主生成的请求编号', 'request/request_id')
    kind = r.get('kind')
    _need(kind in KINDS, 'bad_kind', '种类只能是 query、consult、publish、execute_one', 'request/kind')
    for name in ('level', 'target', 'objective'):
        _need(_text(r.get(name)), 'bad_request', '须写明根任务的' + name, 'request/' + name)
    if kind == 'publish':
        _need(r['level'] in PLAN_LEVELS, 'wrong_effect', '计划发布只用于 ' + '、'.join(PLAN_LEVELS), 'request/level')
    r.setdefault('watch', [])
    _need(_names(r['watch']), 'bad_request', '关注的事实须为不重复的名称数组', 'request/watch')
    exit_ = KINDS[kind][1]
    _need(r.setdefault('exit', exit_) == exit_, 'bad_exit',
          '{} 的出口只能是 {}'.format(kind, exit_), 'request/exit')
    # 改变正式状态必须用对应种类明确提出，并带授权；只读种类不能夹带授权或执行
    if kind in FORMAL:
        _need(_text(r.get('grant_id')), 'grant_required', '发布或执行须带用户授予的授权编号', 'request/grant_id')
    else:
        _need('grant_id' not in r, 'advice_only', '{} 只返回建议，不收授权编号'.format(kind), 'request/grant_id')
    if kind == 'query':
        tool = r.get('tool')
        _need(isinstance(tool, dict) and set(tool) == {'name', 'args'} and _text(tool['name'])
              and isinstance(tool['args'], dict), 'bad_request', '查询须给出 {name, args}', 'request/tool')
    else:
        _need('tool' not in r, 'bad_request', '只有 query 直接指定工具', 'request/tool')
    scope = r.setdefault('scope', {})
    _need(isinstance(scope, dict) and set(scope) <= {'levels', 'targets', 'tools'}, 'bad_scope',
          '范围只含 levels、targets、tools', 'request/scope')
    scope.setdefault('levels', [r['level']])
    scope.setdefault('targets', [r['target']])
    scope.setdefault('tools', [r['tool']['name']] if kind == 'query' else [])
    for name in ('levels', 'targets', 'tools'):
        _need(_names(scope[name]), 'bad_scope', '须为不重复的名称数组', 'request/scope/' + name)
    _need(r['level'] in scope['levels'] and r['target'] in scope['targets'], 'scope_expansion',
          '根任务不在本次范围内', 'request/scope')
    if kind == 'query':
        _need(r['tool']['name'] in scope['tools'], 'scope_expansion', '工具不在本次范围内', 'request/tool/name')
    limits = r.get('limits')
    _need(isinstance(limits, dict) and set(limits) == set(LIMITS), 'bad_limits',
          '须给出全部调用上限 ' + '、'.join(LIMITS), 'request/limits')
    for name in LIMITS:
        _need(type(limits[name]) is int and limits[name] >= 0, 'bad_limits', '上限须为非负整数', 'request/limits/' + name)
    return r


def read_caller(caller, kinds=('main', 'child')):
    _need(isinstance(caller, dict) and set(CALLER) <= set(caller), 'bad_caller', '调用者须含 ' + '、'.join(CALLER), 'caller')
    for name in ('game_id', 'branch', 'session_id', 'kind', 'side'):
        _need(_text(caller[name]), 'bad_caller', '须为非空字符串', 'caller/' + name)
    _need(type(caller['epoch']) is int and caller['epoch'] >= 0, 'bad_caller', '代次须为非负整数', 'caller/epoch')
    # 主导者的请求只能来自主对话或它派出的子任务；席位会话只走 local_request，协调者都不能
    _need(caller['kind'] in kinds, 'wrong_caller', '这个入口只收 {}'.format('、'.join(kinds)), 'caller/kind')
    if caller['kind'] == 'child':
        _need(_text(caller.get('parent_id')) and _text(caller.get('task_id')), 'bad_caller',
              '子任务须带 parent_id、task_id', 'caller')
    return deepcopy(caller)


def to_spec(request):
    """把已核对的请求换成局部调度的 Spec（ocs.scoped.request/1），并按公共 Schema 校验。"""
    r = request
    spec = dict(schema='ocs.scoped.request/1', request_id=r['request_id'], kind=r['kind'],
                root=dict(level=r['level'], target=r['target'], objective=r['objective'], watch=list(r['watch'])),
                allow=dict(levels=list(r['scope']['levels']), tools=list(r['scope']['tools']),
                           targets=list(r['scope']['targets'])),
                limits=dict(r['limits']))
    if r['kind'] == 'query':
        spec['tool'] = deepcopy(r['tool'])
    if r['kind'] in FORMAL:
        spec['grant_id'] = r['grant_id']
    return protocol.read_spec(spec)


# 门禁 -----------------------------------------------------------------
def _role_guard():
    """的共享门禁 roles.access.guard(project, caller, action, point)。按宿主登记核身份、代次、角色动作和实权。"""
    from roles import access
    return access.guard


def _bound(host, spec, caller):
    """宿主登记的身份。与 caller 不符就拒绝。返回 scoped_source 的结果。"""
    source = getattr(host, 'scoped_source', None)
    _need(callable(source), 'host_callback_missing', '宿主须提供 scoped_source', 'host.scoped_source')
    got = source(deepcopy(spec))
    _need(isinstance(got, dict) and isinstance(got.get('caller'), dict), 'bad_host', '宿主未给出登记身份',
          'host.scoped_source')
    for name in IDENTITY:
        _need(got['caller'].get(name) == caller[name], 'caller_mismatch', '与宿主登记的身份不符', 'caller/' + name)
    return got


# 入口 -----------------------------------------------------------------
def _result(request, route, status, reason, answer=None, usage=None, resume_ref=None, commit_ref=None):
    request = request if isinstance(request, dict) else {}
    kind = request.get('kind') if request.get('kind') in KINDS else None
    return dict(schema=SCHEMA, request_id=request.get('request_id') if isinstance(request.get('request_id'), str) else None,
                kind=kind, exit=KINDS[kind][1] if kind else None, route=route, status=status, reason=reason,
                answer=deepcopy(answer), usage=dict(usage or ZERO), resume_ref=resume_ref, commit_ref=commit_ref)


def _reason(e):
    """只给原因码和字段，说明文字可能带本机路径。"""
    code = getattr(e, 'code', None) or 'refused'
    path = getattr(e, 'path', '')
    return code + (' ' + path if path else '')


def director_request(project, caller, request, host, guard=None):
    """主导者的一次请求，处理到根任务完成或交还点即返回，不领取下一件事。

    project 是本局项目目录（角色门禁用）；host 是受信任的宿主，由调用方注入，不来自模型。
    """
    return _request(project, caller, request, host, guard)


SEATS = ('main', 'seat', 'child')
OWN = 'own'                                 # 席位凭自己的执行权签的单次授权编号：own/<请求编号>


def local_request(project, caller, request, host, guard=None):
    """各角色席位的一次局部请求，写法和返回同 director_request。对弈者主会话、观察者分方会话凭自己的执行权，可以不带 grant_id。"""
    return _request(project, caller, request, host, guard, SEATS, True)


def _basis(project, caller, request, own):
    """没带 grant_id 的正式请求凭什么办：(补上编号的请求, 依据)。依据是长期执行权的记录、{own, reason}，或 None（照旧要求授权编号）。"""
    record = _standing(project, caller, request)
    if record is not None:                  # 用户给过长期执行权：不必逐次带授权，编号由宿主按请求定
        from host_adapter.authority import STANDING
        return dict(request, grant_id='/'.join((STANDING, record['id'], request['request_id']))), record
    if own and isinstance(request, dict) and request.get('kind') in FORMAL and 'grant_id' not in request \
            and _text(request.get('request_id')):
        from roles import state
        try:
            role = state.read_state(project)['role']
        except (ValueError, OSError, TypeError):
            return request, None
        if role in ('opponent', 'observer'):
            return dict(request, grant_id='{}/{}'.format(OWN, request['request_id'])), dict(
                own=True, reason='本席默认的执行权，用于请求 {}'.format(request['request_id']))
    return request, None


def _deputed(project, who, request, host, own):
    """子任务的正式请求：核委托并为这个请求占一次，返回 (席位身份, 请求, 以席位身份办理的宿主)。没有委托时抛错。"""
    from roles import access, delegation
    access.guard(project, who, 'query')     # 身份、代次、父会话按登记核
    given = 'grant_id' in request           # 用户给这个请求的单次授权
    request = _basis(project, who, request, own)[0]
    r = read_request(request)
    seat = access.issue(project, who['parent_id'], who['branch'])
    may = access.allowed(project, seat, KINDS[r['kind']][0])
    if not may['allowed'] and not (may['code'] == 'plan_only' and given):
        _need(False, may['code'], may['reason'], 'caller/parent_id')
    acting = on_behalf(host, who, r['request_id'])
    items, batch = [r['target']], None
    if r['kind'] == 'publish':
        items = list(r['scope']['targets'])
    else:
        batch = acting.intended(r['request_id'], r['target'])
    from roles import state
    if delegation.booked(state.read_state(project), who, r['request_id'])[0] is None:
        _need(scoped_store.load(scoped_store.locate(acting, r['request_id'])) is None, 'wrong_request',
              '这个请求编号已由主会话使用，受托办理须用新的编号', 'request/request_id')
    delegation.book(project, who, r['request_id'], r['kind'], items, batch, r['grant_id'], acting.scoped_source(None)['point']['clock'])
    return seat, request, acting


def on_behalf(host, who, request_id):
    """以席位身份代子任务办这一个请求的宿主。"""
    fn = getattr(host, 'on_behalf', None)
    _need(callable(fn), 'host_callback_missing', '宿主不支持代子任务办理正式请求（用 roles.scoped_host.ScopedHost）', 'host.on_behalf')
    return fn(who, request_id)


def _is_child(caller):
    return isinstance(caller, dict) and caller.get('kind') == 'child'


def _request(project, caller, request, host, guard=None, kinds=('main', 'child'), own=False):
    if isinstance(request, dict) and request.get('kind') in FORMAL and _is_child(caller):
        try:
            asked = request
            caller, asked, host = _deputed(project, read_caller(caller, kinds), request, host, own)
        except ValueError as e:
            return _result(request, None, getattr(e, 'status', None) or 'rejected', _reason(e))
        if 'grant_id' in request:           # 用户给这个请求的授权，照原样核
            record = None
        else:
            request, record = _basis(project, caller, request, own)
            if record is None or request['grant_id'] != asked['grant_id']:
                return _result(request, None, 'rejected', 'grant_refused')    # 其间长期执行权变了
    else:
        request, record = _basis(project, caller, request, own)
    try:
        r = read_request(request)
        who = read_caller(caller, kinds)
        spec = to_spec(r)
    except (DirectorError, ScopedError) as e:
        return _result(request, None, 'rejected', _reason(e))
    if r['kind'] not in FORMAL:
        return _handle(project, who, r, spec, host, guard, None)
    try:
        with _seat_window(project, who, r, host, record):
            return _handle(project, who, r, spec, host, guard, record)
    except ValueError as e:                 # 窗口没有开成：没有进入正式流程
        held = getattr(e, 'code', None) == 'mutex_busy'
        return _result(r, None, 'held' if held else 'rejected', _reason(e), _gaps(r['kind'], host, _reason(e)) if held else None)


def director_resume(project, caller, resume, host):
    """把宿主给出的续接信封（ScopedHost 的 answer、supply_*、decline）送回原请求，返回同 director_request。

    席位是 plan_only 时，正式请求靠单次授权开的窗口办理，人的答复也须经这里，直接调 resume_scoped 会被门禁拒绝。
    人工定论只了结原提交，开的是不许落子的窗口。"""
    r = {}
    try:
        who, resume = read_caller(caller, SEATS), protocol.read_resume(resume)
        r = dict(request_id=resume['request_id'])
        state = scoped_store.load(scoped_store.locate(host, r['request_id']))
        _need(state, 'unknown_request', '没有这个局部请求', 'resume/request_id')
        r = state['spec']
        if r['kind'] in FORMAL and who['kind'] == 'child':
            who, host = _resumed(project, who, r, host)
        _bound(host, r, who)
        if r['kind'] not in FORMAL:
            return _scoped(r, host, r, resume)
        with _seat_window(project, who, r, host, None, resume['event']['reply']['kind'] == 'verdict'):
            return _scoped(r, host, r, resume)
    except ValueError as e:                 # 没有送到原请求，原票据照旧
        held = getattr(e, 'code', None) == 'mutex_busy'
        return _result(r, None, 'held' if held else 'rejected', _reason(e))


def _resumed(project, who, r, host):
    """子任务续办自己受托的请求：委托仍有效时返回 (席位身份, 宿主)。"""
    from roles import access, delegation
    acting = on_behalf(host, who, r['request_id'])
    delegation.still(project, who, r['request_id'], acting.scoped_source(None)['point']['clock'])
    return access.issue(project, who['parent_id'], who['branch']), acting


def _standing(project, caller, request):
    """没带 grant_id 的正式请求可以依据的长期执行权记录；没有时返回 None，照旧要求授权编号。"""
    if not isinstance(request, dict) or request.get('kind') not in FORMAL or 'grant_id' in request \
            or not _text(request.get('request_id')) or not isinstance(caller, dict):
        return None
    from roles import authorization, state
    try:
        play = state.read_state(project)
    except (ValueError, OSError, TypeError):
        return None
    return authorization.standing(play, caller.get('side')) if play.get('role') == 'director' else None


def _desk_of(host):
    """host 背后的 PlanDesk：它本身，或生产宿主 ScopedHost 按需打开的那一个。没有时返回 None。"""
    if isinstance(host, PlanDesk):
        return host
    fn = getattr(host, '_desk', None)
    return fn() if callable(fn) else None


@contextlib.contextmanager
def _seat_window(project, who, r, host, record, settling=False):
    """单次授权的执行窗口：席位仍是 plan_only 而请求带着可用的用户授权时，只在办这一项期间开放执行权。
    主导者平时就是这样；对弈者只在用户选过仅规划时才会遇到。

    开之前核调用方的登记身份与授权（存在、未撤销、本代次、期限内、属于这个请求）；核不过就不开，由后面的门禁按 plan_only 拒绝。
    例外：授权已不能用，而这个请求此前已用它占用过（上次进程中断），开一个不许落子的窗口，让原提交核清或释放，不致永远挂着。
    settling：送人工定论，同样只开不许落子的窗口。"""
    from roles import access, authorization, state
    try:
        play = state.read_state(project)
        ready = play.get('role') in access.KIND_ROLES['main'] and access.guard(project, who, 'query')['side']
    except (ValueError, OSError, TypeError):
        ready = None
    if not ready:
        yield
        return
    with authorization.window(project, who['side'], None, who['branch']):
        pass                                # 上次进程中断留下的窗口先收回
    gid, desk, recovering = None, None, False
    if record is None and access.allowed(project, who, KINDS[r['kind']][0])['code'] == 'plan_only':
        desk = _desk_of(host)
        book = getattr(desk, 'authority', None)
        bound = getattr(book, 'project', None)
        if bound is not None and Path(bound).resolve() == Path(project).resolve() \
                and book.request_of(r['grant_id']) in (None, r['request_id']):
            recovering = settling or book.usable(r['grant_id']) is not None
            if not recovering or _in_flight(project, desk, r):
                gid = r['grant_id']
    if gid is None:
        yield
        return
    try:
        with authorization.window(project, who['side'], gid, who['branch'], dict(
                request_id=r['request_id'], kind=r['kind'], epoch=who['epoch'], recovering=recovering)):
            desk.rt.sch.load()
            yield
    finally:
        desk.rt.sch.load()


def _in_flight(project, desk, r):
    """这个请求的正式效果是否已登记、并用这张授权占用过，且还没有收下结论。迁移冻结中不算。只读。"""
    from roles import commit
    try:
        if commit.frozen(project, desk.branch):
            return False
        command = ((scoped_store.load(scoped_store.locate(desk, r['request_id'])) or {}).get('pending') or {}).get('command') or {}
        effect = command.get('data') or {}
        if command.get('kind') != 'effect' or (effect['kind'], effect['grant_id']) != (r['kind'], r['grant_id']):
            return False
        if r['kind'] == 'publish':
            return desk.authority.entry(effects.publish_ref(effect['proposal_ref'])) is not None
        return effects._execution(desk.authority, effect) is not None
    except (ValueError, KeyError, OSError, sqlite3.Error):
        return False


def _handle(project, who, r, spec, host, guard, record):
    action = KINDS[r['kind']][0]
    try:
        (guard or _role_guard())(project, who, action, None)
        source = _bound(host, spec, who)
    except ValueError as e:                 # RoleError、DirectorError、宿主的拒绝都是 ValueError
        return _result(r, None, 'rejected', _reason(e))
    if r['kind'] == 'query' and r['tool']['name'] in _calculators():
        return _direct(r, host, source)
    if r['kind'] in FORMAL:
        try:
            mine = getattr(host, 'own_request', None)
            if callable(mine):              # 别的子任务存下的批次、草稿不能当成自己的
                mine(r['request_id'])
            _reap(project, host, who)
            _free(host, r)
        except ValueError as e:
            why = _reason(e)
            return _result(r, None, getattr(e, 'status', None) or 'rejected', why,
                           _gaps(r['kind'], host, why) if getattr(e, 'code', None) == 'mutex_busy' else None)
    if record is not None:
        try:
            desk = _desk_of(host)
            _need(desk is not None, 'host_callback_missing', '宿主没有授权账，不能签发本项授权', 'host.review')
            desk.own_grant(record, r) if record.get('own') else desk.standing_grant(record, r)
        except effects.EffectError as e:
            return _result(r, None, e.status, _reason(e), _gaps(r['kind'], host, _reason(e)))
        except ValueError as e:             # 报价被拒、长期执行权刚被取消等
            return _result(r, None, 'rejected', getattr(e, 'code', None) and _reason(e) or 'grant_refused standing')
    return _scoped(r, host, spec)


def _free(host, r):
    """新的执行请求先看一眼同盘互斥：别处正在执行时不立案，稍后用同一编号重发即可。立案之后才碰上的，照原样停下。"""
    look = getattr(getattr(host, 'mutex', None), 'recovering', None)
    if r['kind'] == 'execute_one' and callable(look) and scoped_store.load(scoped_store.locate(host, r['request_id'])) is None:
        with look():
            pass


def _calculators():
    from host_adapter.catalog import CALCULATORS
    return CALCULATORS


def _direct(r, host, source):
    """纯参数计算器：本地直接算，零次模型、零次宿主派发。仍先经宿主核身份和读点。"""
    tool = r['tool']
    if r['limits']['steps'] < 1 or r['limits']['tools'] < 1:
        return _result(r, 'direct', 'limit', 'limit:tools')
    try:
        host.guard('query', deepcopy(source.get('point')))
        from host_adapter.staff import Consultation
        review = Consultation(source['db'], 'director', r['level'], r['target'], r['objective'], r['watch'],
                              calls=0, tools=[tool['name']], tool_calls=1)
        value = review.query(tool['name'], deepcopy(tool['args']), r['level'])
    except ValueError as e:
        return _result(r, 'direct', 'rejected', _reason(e) if getattr(e, 'code', None) else 'tool_refused')
    usage = dict(ZERO, steps=1, tools=1)
    return _result(r, 'direct', 'completed', 'root_done', dict(tool=tool['name'], args=deepcopy(tool['args']),
                                                              result=value), usage)


def _scoped(r, host, spec, resume=None):
    """交局部调度。它不构造正式 Runtime，不取全局下一条指令。给了 resume 时续原请求。"""
    try:
        out = scoped_runtime.resume_scoped(host, resume) if resume else scoped_runtime.start_scoped(host, spec)
    except ScopedError as e:
        return _result(r, 'scoped', 'rejected', _reason(e))
    if r['kind'] not in FORMAL and out.get('commit_ref') is not None:
        # 只读请求不可能有正式回执；出现了说明下层出错，不能当建议交出
        return _result(r, 'scoped', 'rejected', 'unexpected_commit', usage=out.get('usage'))
    answer = out.get('answer')
    if r['kind'] in FORMAL and answer is None and out['status'] in ('held', 'rejected', 'stale', 'unclear'):
        answer = _gaps(r['kind'], host, out['reason'])
    return _result(r, 'scoped', out['status'], out['reason'], answer, out.get('usage'),
                   out.get('resume_ref'), out.get('commit_ref'))


def _gaps(kind, host, reason):
    """没有发布或执行时的可执行缺项，符合 Answer。原因不属于缺项（例如读点过期）时返回 None。"""
    table, callbacks = GAPS[kind]
    code, _, path = (reason or '').partition(' ')
    need = table.get(reason) or table.get(code)
    if need is None:
        return None
    missing = [dict(code=code, path=path, need=need)]
    if code in ('host_callback_missing', 'mutex_missing'):        # 一次列全，不让调用方逐个试
        missing = [dict(code='mutex_missing' if name == 'mutex' else 'host_callback_missing', path='host.' + name,
                        need=table['mutex_missing' if name == 'mutex' else 'host_callback_missing'])
                   for name in callbacks if not callable(getattr(host, name, None))] or missing
    if code == 'quote_partial':                                  # 报价工具带着刚才没报出的项（unpriced），逐项列出
        desk = _desk_of(host)
        missing += [dict(code=code, path=x['where'], need='未报价：{} {}（{}）'.format(x['where'], x['what'], x['why']))
                    for x in getattr(desk and desk.rt.sch.tool('cost'), 'unpriced', None) or []]
    if code == 'board_rejected':                                 # 方向台校验在复核时就拒绝，原因由 PlanDesk 留着
        desk = _desk_of(host)
        missing += [dict(code=code, path=path, need=desk.refusal)] if getattr(desk, 'refusal', None) else []
    what = '发布计划' if kind == 'publish' else '执行'
    summary = '{}的结果没有核清，不能当作没有生效。'.format(what) if code == 'effect_unclear' else \
        '没有{}：缺 '.format(what) + '、'.join(m['path'] or m['code'] for m in missing) + '。'
    return dict(summary=summary,
                values=dict(missing=missing), evidence=[], costs=[],
                unresolved=sorted(set(m['need'] for m in missing)))


def _publish_gaps(host, reason):
    """的原名，保留给已有调用。"""
    return _gaps('publish', host, reason)



def _marks(s):
    """计划的 (状态, 版本) 与事项状态，用来比出这次发布实际改了什么。"""
    return (dict((k, [p.get('status'), p.get('version')]) for k, p in s['plans'].items()),
            dict((k, i.get('status')) for k, i in s['items'].items()))


def _moved(before, after):
    return dict((k, [before.get(k), after.get(k)]) for k in sorted(set(before) | set(after))
                if before.get(k) != after.get(k))


class PlanDesk(object):
    """宿主侧的计划发布（publish）与单项执行（execute_one）回调。其余回调（scoped_source、guard、dispatch、scoped_model、
    lookup……）原样转交被包装的宿主。

    rt 是正式 Runtime，authority 是同一局的 Authority。mutex 是同盘互斥（不给就用被包装宿主的 mutex），
    project 给了时，执行确认后按  提交号调 roles.sync.sync（branch 为分支）。
    reviews、affected、landed 记在本进程内：同一进程里 review 总在 commit 之前；换进程后 recover 取隔离库存下的原凭据，
    reconcile 转交原宿主，effect_answer 照实注明缺发布前的快照。
    """

    def __init__(self, host, rt, authority, session_root=None, mutex=None, project=None, branch='main',
                 commit_hooks=None):
        _need(authority.rt is rt, 'wrong_grant', '授权账不属于这盘对局', 'authority')
        bound = getattr(authority, 'project', None)
        _need(project is None or bound is None or Path(bound).resolve() == Path(project).resolve(), 'wrong_grant',
              '授权账绑定的不是这一局的角色状态', 'authority')
        self._host, self.rt, self.authority, self.session_root = host, rt, authority, session_root
        self.grants = authority.plans()
        self.drafts, self.reviews, self.affected = {}, {}, {}
        self.refusal = None                    # 最近一次复核被方向台拒绝的说明，由 _gaps 带进结果
        self.batches, self.landed = {}, {}
        self.project, self.branch = project, branch

        self.unsettled = {}
        _need(commit_hooks is None or isinstance(commit_hooks, dict) and isinstance(commit_hooks.get('caller'), dict)
              and callable(commit_hooks.get('recover')), 'bad_host',
              'commit_hooks 须为 {caller, recover, verify?, exited?, guard?}（roles.commit.recover 的参数）', 'commit_hooks')
        self.commit_hooks = commit_hooks
        self.r4 = commit_hooks
        if mutex is not None:                  # 不给时 getattr 转交原宿主；原宿主也没有时局部调度报 mutex_missing
            _need(callable(mutex), 'bad_host', '同盘互斥须为返回上下文管理器的可调用对象', 'mutex')
            self.mutex = mutex

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        return getattr(self._host, name)

    def _pass(self, name, *args):
        fn = getattr(self._host, name, None)
        if not callable(fn):
            raise effects.EffectBlocked('host_callback_missing', 'host.' + name, '宿主没有提供该回调')
        return fn(*args)

    def add_draft(self, request_id, report):
        """宿主保存用户授权的计划内容。同一请求只能有一份。"""
        _need(_text(request_id) and isinstance(report, dict) and report, 'bad_request', '须给出请求编号和计划答复', 'draft')
        _need(self.drafts.setdefault(request_id, deepcopy(report)) == report, 'draft_conflict',
              '这个请求已保存了不同的计划内容', 'draft')

    def add_batch(self, request_id, item, batch, report=None):
        """宿主保存用户明确提出的那一个操作：事项 item 的执行批次 batch。同一请求只能有一份。

        report 只收 D-S 的 BATCH_REPORT 字段（事项尚未核准时随准入交原核算）。批次之外的选择不在这里补。
        """
        from scoped_select import BATCH_REPORT
        _need(_text(request_id) and _text(item) and batch, 'bad_request', '须给出请求编号、事项和批次', 'batch')
        _need(report is None or isinstance(report, dict) and set(report) <= BATCH_REPORT, 'bad_request',
              '批次附带的答复只收 ' + '、'.join(sorted(BATCH_REPORT)), 'batch/report')
        body = dict(item=item, batch=deepcopy(batch), report=deepcopy(report))
        _need(self.batches.setdefault(request_id, body) == body, 'draft_conflict', '这个请求已保存了不同的批次', 'batch')

    # 授权与原件 --------------------------------------------------------------
    def scoped_grant(self, grant_id):
        return self.grants.read(grant_id)

    def scoped_records(self, state, event):
        reply = (event or {}).get('reply') or {}
        if state['spec']['kind'] in FORMAL and (event is None or reply.get('kind') == 'answer'):
            own = state['spec']['request_id']
            return dict(evidence=dict((k, deepcopy(v)) for k, v in self.reviews.items() if v['request_id'] == own))
        return self._pass('scoped_records', state, event)

    # 复核与提交 --------------------------------------------------------------
    def _own_grant(self, spec):
        """单次授权若绑定了请求编号，只认那一个请求。换请求编号不能再用。"""
        request_of = getattr(self.authority, 'request_of', None)
        bound = request_of(spec['grant_id']) if callable(request_of) else None
        if bound is not None and bound != spec['request_id']:
            raise effects.EffectError('grant_refused', 'state.spec.grant_id',
                                      '单次授权属于请求 {}，不是本请求'.format(bound))

    def standing_grant(self, record, r):
        """长期执行权下为这个请求签发单次授权（Authority.derive），返回编号；同一请求只签一次。

        只认宿主已保存的那一份：执行须先 add_batch（或正式流程已打开同一事项的批次），发布须正式议程已排到该计划。"""
        rid = r['request_id']
        gid, done = self.authority.derived(record, rid)
        if done:
            return gid
        batch = self._to_sign(r)
        if r['kind'] == 'publish':
            return self.authority.derive(record, rid, list(r['scope']['targets']), publish=True)
        return self.authority.derive(record, rid, [r['target']], batch=batch)

    def own_grant(self, record, r):
        """席位凭自己的执行权为这个请求签单次授权，返回编号；同一请求只签一次。要签的内容与 standing_grant 同样核。"""
        rid, gid = r['request_id'], r['grant_id']
        if gid in self.authority.ledger(gid)['grants']:
            return gid
        batch = self._to_sign(r)
        if r['kind'] == 'publish':
            return self.authority.issue(gid, record['reason'], list(r['scope']['targets']), 'publish', {'publish': 1}, request_id=rid)
        s = self.rt.sch.s
        quoted = self.authority.quote(dict(kind='EXECUTE', mode='batch', by='executor', item=r['target'], batch=deepcopy(batch),
                                           snapshot=s['snapshot'], clock=dict(s['clock']), id='draft'))
        return self.authority.issue(gid, record['reason'], [r['target']], quoted['operation'], quoted['cost'], request_id=rid, batch=batch)

    def _to_sign(self, r):
        """宿主已保存的那一批，或正式流程已打开的同一事项的批次；发布时只核正式议程已排到该计划，返回 None。"""
        rid, target = r['request_id'], r['target']
        self.rt.sch.load()
        opened = self.rt.sch.s['open'] or {}
        if r['kind'] == 'publish':
            if opened.get('kind') != 'MODEL' or opened.get('focus') != target:
                raise effects.EffectBlocked('admission_required', 'runtime.open', '正式待办不是问 {} 的计划指令'.format(target))
            return None
        saved = self.batches.get(rid)
        if saved is not None and saved['item'] != target:
            raise effects.EffectError('scope_expansion', 'host.batches',
                                      '保存的批次属于 {}，不是请求的 {}'.format(saved['item'], target))
        if saved is None and (opened.get('kind') != 'EXECUTE' or opened.get('item') != target):
            raise effects.EffectBlocked('batch_missing', 'host.batches', '宿主没有保存这次请求的批次，未准入也未执行')
        return (saved or opened)['batch']

    def review(self, state, proposal_ref):
        if state['spec']['kind'] in FORMAL:
            self._own_grant(state['spec'])
        if state['spec']['kind'] == 'execute_one':
            return self._review_batch(state)
        if state['spec']['kind'] != 'publish':
            return self._pass('review', state, proposal_ref)
        request_id = state['spec']['request_id']
        if request_id not in self.drafts:
            raise ValueError('没有保存这次请求的计划内容')
        self.rt.sch.load()
        opened = self.rt.sch.s['open'] or {}
        if opened.get('kind') != 'MODEL' or opened.get('focus') != state['spec']['root']['target']:
            # 只答正式流程已排到的那条计划指令，不代为领取或改排
            raise effects.EffectBlocked('admission_required', 'runtime.open',
                                        '正式待办不是问 {} 的计划指令'.format(state['spec']['root']['target']))
        context = scoped_store.capture(self, state['spec'])[0]          # 此刻重新捕获的读点
        self.rt.sch.load()
        draft = dict(instruction=deepcopy(self.rt.sch.s['open']), report=deepcopy(self.drafts[request_id]))
        try:
            record = effects.review_plan(self.rt, state, draft, self.grants, context, self.session_root)
        except effects.EffectError as e:
            self.refusal = str(e) if e.code == 'board_rejected' else None
            raise
        self.reviews[record['proposal_ref']] = record
        return deepcopy(record)

    def commit(self, effect, context=None):
        record = self.reviews.get(effect.get('proposal_ref'))
        if effect['kind'] in FORMAL and record is not None:
            self._own_grant(dict(grant_id=effect['grant_id'], request_id=record['request_id']))
        if effect['kind'] == 'execute_one':
            return self._execute(effect)
        if effect['kind'] != 'publish':
            return self._pass('commit', effect, context)
        ref = effect['proposal_ref']
        record = self.reviews.get(ref)
        if record is None:                     # 确定没有提交：commit_once 会把它当成未生效的拒绝
            raise effects.EffectBlocked('proposal_missing', 'host.reviews', '本宿主没有复核过这份提案，未发布')
        state = scoped_store.load(scoped_store.locate(self, record['request_id']))
        self.rt.sch.load()
        before = _marks(self.rt.sch.s)
        draft = dict((k, record['content'][k]) for k in ('instruction', 'report'))
        try:
            got = effects.publish_plan(self.rt, state, effect, draft, self.grants, self.session_root)
            self._settle_publish(effect, got)
            return got
        finally:
            self.rt.sch.load()
            after = _marks(self.rt.sch.s)
            if before != after and ref not in self.affected:
                self.affected[ref] = dict(plans=_moved(before[0], after[0]), items=_moved(before[1], after[1]))

    def published(self, state, effect):
        if effect['kind'] == 'execute_one':
            return effects.executed_receipt(self.authority, effect)
        if effect['kind'] != 'publish':
            return self._pass('published', state, effect)
        return effects.published_receipt(self.rt, state, effect)

    def reconcile(self, commit_ref):
        record = self.reviews.get('proposal:' + str(commit_ref).split(':')[-1])
        if not str(commit_ref).startswith(('publish:', 'execute:')) or record is None:
            return self._pass('reconcile', commit_ref)
        return scoped_store.reconcile(self, scoped_store.locate(self, record['request_id']))

    def recover(self, origin, mode='resume'):
        if origin['effect']['kind'] == 'execute_one':
            # 已动用过执行器的只核原批次（原 Runtime.effect 或原 RECOVER），不再占用授权、不重发 EXECUTE
            effect = origin['effect']
            mutex = getattr(self, 'mutex', None)
            first, done = self._first_run(effect)
            if first == 'not_started':
                self._unstarted(effect, done, mode)    # 授权已不能用时按证据释放并抛 grant_refused（确定没有执行）
            if not (mode == 'resume' and first):

                mode = self._r4_clear(done, mode)
                mutex = getattr(mutex, 'recovering', mutex)

            got = effects.recover_batch(self.authority, origin, self.guard, mutex, mode, self.session_root,
                                        self._history(origin['state']['spec']['request_id']))
            if got:
                self._r4_told(effect, got['status'])
                self._settle_execute(effect)
            if got and got['status'] == 'confirmed':
                self._land(effect)
            return got
        if origin['effect']['kind'] != 'publish':
            return self._pass('recover', origin, mode)
        got = effects.recover_plan(self.rt, origin, self.grants, self.guard, mode, self.session_root)
        self._settle_publish(origin['effect'], got)
        return got

    def adjudicate(self, origin, record, token=None):
        """人工定论：凭宿主核证过的结论（scoped_effects.VERDICT）了结核不清的原提交，返回 Receipt。不落子，不另占授权。

        执行：先对照  提交账，再经正式入口入账，随后按同一结论了结  上的原提交、核销占用、补同步。token 是玩家口令，
        只转交正式入口。中途退出后再送同一结论，或再次发起原请求，都从停下的地方接着办。"""
        effect = origin['effect']
        if effect['kind'] == 'publish':
            self.rt.sch.load()
            before = _marks(self.rt.sch.s)
            got = effects.conclude_plan(self.rt, origin, record, self.authority.settle, self.session_root, token)
            self.rt.sch.load()
            after = _marks(self.rt.sch.s)
            if before != after:
                self.affected[effect['proposal_ref']] = dict(plans=_moved(before[0], after[0]), items=_moved(before[1], after[1]))
            return got
        if effect['kind'] != 'execute_one':
            return self._pass('adjudicate', origin, record)

        def settle(key, report, evidence):
            self._r4_conclude(effects._execution(self.authority, effect)['instruction'], record, True)
            self.authority.settle(key, report, evidence)
            self.unsettled.pop(key, None)
        mutex = getattr(self, 'mutex', None)
        got = effects.conclude_batch(self.authority, origin, record, getattr(mutex, 'recovering', mutex), self.session_root,
                                     token, settle, lambda done, told: self._r4_conclude(done['instruction'], told))
        if got['status'] == 'confirmed':
            self._land(effect)
        return got

    def effect_answer(self, effect):
        """发布后的交还内容：目标计划的现版本，以及随之失效或唤起的计划和事项。不领取、不执行它们。"""
        if effect['kind'] == 'execute_one':
            return self._executed_answer(effect)
        if effect['kind'] != 'publish':
            return self._pass('effect_answer', effect)
        ref = effect['proposal_ref']
        record, moved = self.reviews.get(ref), self.affected.get(ref)
        self.rt.sch.load()
        s = self.rt.sch.s
        plans = (record or {}).get('content', {}).get('plans', {})
        published = dict((k, s['plans'][k]['version']) for k, p in sorted(plans.items())
                         if k in s['plans'] and s['plans'][k]['version'] > p['base'])
        todo = ['发布唤起的事项留在正式议程，本请求没有领取或执行；下一层须由完整循环或另一请求办理']
        if moved is None:
            todo.append('本进程没有发布前的快照，关联失效须另查正式局面')
            invalidated = None
        else:
            invalidated = dict(plans=dict((k, v) for k, v in moved['plans'].items() if k not in plans),
                               items=moved['items'])
        summary = ('已发布 ' + '、'.join('{} v{}'.format(k, v) for k, v in sorted(published.items())) + '。') if published \
            else '计划没有发布（校验未通过或待玩家确认）。'
        out = dict(summary=summary, values=dict(published=published, invalidated=invalidated,
                                                open=(s['open'] or {}).get('id')),
                   evidence=[effects.publish_ref(ref)], costs=[], unresolved=todo)
        self._check_told(out, record, published)
        self._ledger_note(out, effects.publish_ref(ref))
        return out

    def _check_told(self, out, record, published):
        """核验说了什么：没有发布时逐条列出拒绝原因（取自决策账，换进程也在），另列核验工具没核的项（工具带着，只在本进程）。"""
        ins = (record or {}).get('content', {}).get('instruction') or {}
        level = 'check:{}'.format(ins.get('level'))
        row = None if published or not ins else self.rt.sch.db.execute(
            "select reasons from attempt where step=? and outcome in ('rejected','repeat')", (str(ins['id']),)).fetchone()
        why = [x if isinstance(x, str) else json.dumps(x, ensure_ascii=False, sort_keys=True) for x in json.loads(row[0])] if row else []
        if why:
            out['summary'] = '计划没有发布：{} 层核验没有通过，{} 项不符。'.format(ins['level'], len(why))
            out['values']['missing'] = [dict(code='effect_rejected', path=level, need=x) for x in why]
        last = getattr(self.rt.sch.tool(level), 'last', None) or {}
        left = last['verdict']['unchecked'] if ins and last.get('step') == ins['id'] else []
        if left:
            out['values']['unchecked'] = list(left)
        if ins and last.get('step') == ins['id'] and last['verdict'].get('recheck'):      # 要重新核对的格号；写着它的那一项可能已经核了
            out['values']['recheck'] = deepcopy(last['verdict']['recheck'])
        out['unresolved'] = list(dict.fromkeys(why + out['unresolved'] + ['核验没有核：' + x for x in left]))


    def _history(self, request_id):
        return scoped_store.history(scoped_store.locate(self, request_id))

    def _review_batch(self, state):
        """复核这次请求的那一个批次。正式流程已打开同一事项、同一批次时接续它，否则用宿主保存的批次作草案。"""
        spec = state['spec']
        request_id, target = spec['request_id'], spec['root']['target']
        saved = self.batches.get(request_id)
        if saved is not None and saved['item'] != target:
            raise effects.EffectError('scope_expansion', 'host.batches',
                                      '保存的批次属于 {}，不是请求的 {}'.format(saved['item'], target))
        self.rt.sch.load()
        opened = self.rt.sch.s['open'] or {}
        if opened.get('kind') == 'EXECUTE' and opened.get('item') == target \
                and (saved is None or opened.get('batch') == saved['batch']):
            approved = deepcopy(opened)                    # 接续正式流程已打开的同一批次，不另建
        elif saved is None:
            raise effects.EffectBlocked('batch_missing', 'host.batches', '宿主没有保存这次请求的批次，未准入也未执行')
        else:
            point = scoped_store.capture(self, spec)[0]
            approved = effects.draft_batch(point, saved['item'], saved['batch'], saved['report'])
        context = scoped_store.capture(self, spec)[0]     # 此刻重新捕获的读点
        record = effects.review_batch(self.rt, state, approved, self.authority, context, self.session_root,
                                      self._history(request_id))
        self.reviews[record['proposal_ref']] = record
        return deepcopy(record)

    def _execute(self, effect):
        ref = effect['proposal_ref']
        record = self.reviews.get(ref)
        if record is None:                     # 确定没有执行：commit_once 会把它当成未生效的拒绝
            raise effects.EffectBlocked('proposal_missing', 'host.reviews', '本宿主没有复核过这份提案，未执行')
        request_id = record['request_id']
        state = scoped_store.load(scoped_store.locate(self, request_id))
        got = effects.execute_batch(self.rt, state, effect, record['content'], self.authority, self.guard,
                                    getattr(self, 'mutex', None), self.session_root, self._history(request_id))
        self._settle_execute(effect)
        if got['status'] == 'confirmed':
            self._land(effect)
        return got

    def _land(self, effect):
        """执行确认后：按  提交账找到这条指令的提交号，经 roles.sync.sync 补各方视角。没给 project 时不做。"""
        ref = effect['proposal_ref']
        if self.project is None or ref in self.landed:
            return
        try:
            ins = effects.execution_answer(self.authority, effect)['values']['instruction']
            from roles import commit, sync
            rows = [c for c in commit.read_ledger(self.project, self.branch)['commits']
                    if (c.get('instruction') or {}).get('id') == ins]
            if not rows:
                board = dict(commit_id=None, status='not_serial',
                             why='这次执行没有经 R4 串行提交（EXECUTE 处理器不是 serial_handler），共同盘面没有登记')
            elif rows[-1]['status'] != 'confirmed':
                board = dict(commit_id=rows[-1]['commit_id'], status=rows[-1]['status'], why=rows[-1].get('why'))
            else:
                out = sync.sync(self.project, rows[-1]['commit_id'], self.branch)
                board = dict(commit_id=rows[-1]['commit_id'], status=out['status'], event_seq=rows[-1]['event_seq'],
                             remaining=out.get('remaining'),
                             why=None if out['status'] == 'ok' else '按视角同步未完成：' + str(out.get('remaining')))
        except (ValueError, KeyError, OSError) as e:      # RoleError 属于 ValueError
            board = dict(commit_id=None, status='sync_failed',
                         why='{}: {}'.format(getattr(e, 'code', None) or type(e).__name__, e)[:300])
        self.landed[ref] = board

    def _executed_answer(self, effect):
        """execution_answer 原样交还（含待决选择），另附共同盘面的登记与同步结果。不领取、不执行别的事项。"""
        out = effects.execution_answer(self.authority, effect)
        out['unresolved'].append('本请求只执行了这一个批次；其余就绪事项留在正式议程，须另发请求或由完整循环办理')
        self._ledger_note(out, out['values']['instruction'])
        if self.project is not None and out['values']['status'] == 'confirmed':
            if effect['proposal_ref'] not in self.landed:
                self._land(effect)
            board = self.landed.get(effect['proposal_ref']) or dict(
                commit_id=None, status='unknown', why='本进程没有执行后的同步记录，须另查共同盘面')
            out['values']['board'] = deepcopy(board)
            if board['status'] != 'ok':
                out['unresolved'].append('共同盘面：' + str(board.get('why') or board['status']))
        return out


    def settle(self, effect, state=None):
        """宿主按原指令与回执核销这次效果的占用，返回 Authority.entry（没有占用时 None）。可重复调用，累计不变。

        commit、recover 已自动调用；换进程后宿主也可直接调用。publish 须给原请求的 state（published_receipt 要用）。"""
        if effect['kind'] == 'execute_one':
            return self._settle_execute(effect)
        _need(effect['kind'] == 'publish' and isinstance(state, dict), 'bad_request', '计划发布的核销须给出原请求的 state',
              'state')
        return self._settle_publish(effect, effects.published_receipt(self.rt, state, effect))

    def _book(self, key, receipt, evidence):
        try:
            out = self.authority.settle(key, receipt, evidence)
            self.unsettled.pop(key, None)
            return out
        except ValueError as e:                # 与已核销的结论冲突等：不改账，照实交还
            self.unsettled[key] = str(e)[:300]
            return self.authority.entry(key)

    def _settle_publish(self, effect, receipt):
        key = effects.publish_ref(effect['proposal_ref'])
        if not callable(getattr(self.authority, 'settle', None)) or self.authority.entry(key) is None:
            return None
        if not receipt or receipt.get('status') == 'unclear':
            return self.authority.entry(key)       # 结果不明：保持占用
        return self._book(key, dict(receipt), dict(source='scheduler.journal'))

    def _r4_of(self, ins):
        """提交账上这条指令的最近一笔提交；没给 project 时 None。读不到时抛 ValueError。"""
        if self.project is None:
            return None
        from roles import commit
        side = (self.rt.sch.s or {}).get('side')
        rows = [c for c in commit.read_ledger(self.project, self.branch)['commits']
                if (c.get('instruction') or {}).get('id') == ins['id'] and c.get('seat') in (None, side)]
        return rows[-1] if rows else None

    def _settle_execute(self, effect):
        """按正式账上的原回执核销：confirmed 记实用并退回预留余量；rejected 且  账上不是已执行，整笔释放；
        unclear、retry 保持占用（retry 不说明此前没有生效；宿主另有证据时可直接 authority.settle(..., evidence)）。"""
        if not callable(getattr(self.authority, 'settle', None)):
            return None
        done = effects._execution(self.authority, effect)
        if done is None:
            return None
        ins = done['instruction']
        if done['status'] in ('unclear', 'retry'):
            return self.authority.entry(ins['id'])
        evidence = dict(source='runtime.journal', instruction=ins['id'])
        if done['status'] == 'rejected' and self.project is not None:
            try:
                c = self._r4_of(ins)
            except (ValueError, KeyError, OSError) as e:
                self.unsettled[ins['id']] = 'R4 提交账读不到，拒收回执暂不释放：' + str(e)[:200]
                return self.authority.entry(ins['id'])
            if c is not None and c['status'] not in ('rejected', 'busy'):
                self.unsettled[ins['id']] = 'R4 提交 {} 为 {}，与拒收回执不符，暂不释放'.format(c['commit_id'], c['status'])
                return self.authority.entry(ins['id'])
            evidence['r4'] = c and dict(commit_id=c['commit_id'], status=c['status'])
        return self._book(ins['id'], done['report'], evidence)

    def _first_run(self, effect):
        """续办这次效果会不会是第一次调用执行器：('never'|'not_started'|None, _execution 的结果)。只读。"""
        done = effects._execution(self.authority, effect)
        if done is None:
            return 'never', None
        ins = done['instruction']
        self.rt.sch.load()
        if done['status'] != 'unclear' or done['report'] or self.rt.sch.s['open'] != ins \
                or not self.rt.book.path.is_file():
            return None, done
        effects._fresh(self.rt)
        return (None if effects._begun(self.rt, ins['id']) else 'not_started'), done

    def _unstarted(self, effect, done, mode):
        """已占用、执行器尚未调用的原指令：授权此刻已不能用（换代、换边、撤销、过期）时，不续办，按证据释放占用，
        抛 grant_refused（确定没有执行，可按失败收下）。迁移冻结属于暂时状态，只报 held，不释放。授权仍可用时什么也不做。"""
        from host_adapter.authority import Authority
        if not isinstance(self.authority, Authority):
            return
        ins = done['instruction']
        if self.authority.project is not None:
            from roles import commit
            if commit.frozen(self.authority.project, self.authority.branch):
                if mode != 'resume':
                    return                         # 只核对：交原流程报 unclear
                raise effects.Unverified('frozen', 'roles.commit', '角色迁移冻结中，原指令 {} 暂不续办'.format(ins['id']),
                                         'held')
        why = self.authority.usable(effect['grant_id'])
        if why is None:
            return
        try:
            self.rt.book.lock()                    # 与执行同一把运行锁：其间不会有人调用执行器
        except ValueError as e:
            raise effects.Unverified('runtime_busy', 'runtime.lock', str(e), 'held')
        try:
            effects._fresh(self.rt)
            self.rt.sch.load()
            if effects._begun(self.rt, ins['id']) or self.rt.sch.s['open'] != ins:
                return                             # 情况已变，交原恢复流程核对
            self._book(ins['id'], None, dict(not_executed=True, instruction=ins['id'], source='runtime.intents',
                                             why='执行器尚未调用，授权已不能用：' + why))
        finally:
            self.rt.book.unlock()
        raise effects.EffectError('grant_refused', 'grant', '{}。执行器尚未调用，没有执行；原占用已按证据释放，'
                                  '正式指令 {} 仍待正式流程办理'.format(why, ins['id']), 'rejected')

    def _r4_clear(self, done, mode):
        """执行器已调用过、 提交账上这条指令仍在途或不明：先用 commit_hooks 经 roles.commit.recover 核清；
        仍未核清时只读取回执（mode='read'），不驱动原 Runtime（串行提交会以 retry 拒收，可能被误当成未执行）。"""
        if done is None or self.project is None or mode == 'read':
            return mode
        try:
            c = self._r4_of(done['instruction'])
        except (ValueError, KeyError, OSError):
            return 'read'
        if c is None or c['status'] not in ('inflight', 'unclear'):
            return mode
        hooks = self.commit_hooks
        if hooks:
            from roles import commit
            try:
                commit.recover(self.project, hooks['caller'], hooks['recover'], hooks.get('verify'), c['commit_id'],
                               bool(hooks.get('exited')), self.branch, hooks.get('guard'))
                c = self._r4_of(done['instruction'])
            except (ValueError, KeyError, OSError) as e:
                self.unsettled[done['instruction']['id']] = 'R4 恢复未完成：' + str(e)[:200]
        return 'read' if c is None or c['status'] in ('inflight', 'unclear') else mode

    def _r4_conclude(self, ins, record, write=False):
        """人工结论对照  提交账，不符抛 EffectError。write 时另把仍未了结的原提交按这份结论了结（走 roles.commit.recover）。"""
        if self.project is None:
            return
        from roles import commit
        landed, hooks, path = record['conclusion'] == 'landed', self.r4 or {}, 'roles.commit'
        try:
            c = self._r4_of(ins)
            row = c and commit._on_board(self.project, self.branch, c['commit_id'])
        except (ValueError, KeyError, OSError) as e:
            raise effects.EffectError('r4_unreadable', path, 'R4 提交账读不到：' + str(e)[:200], 'held')
        if c is None:
            effects.need(not (landed and hooks), 'r4_conflict', path, 'R4 提交账没有这条指令，不能认定已生效')
            return
        name, old = '提交 ' + c['commit_id'], c.get('receipt') or {}
        same = landed and all(old.get(k) == record['receipt'].get(k) for k in ('start', 'snapshot', 'batch_sha', 'events'))
        if c['status'] in commit.FINAL + ('busy',):
            effects.need(same if c['status'] == 'confirmed' else not landed, 'r4_conflict', path,
                         '{} 已了结为 {}，与这份结论不符'.format(name, c['status']))
            return

        booked = row is not None or old.get('status') == 'confirmed' and str(c.get('why') or '').startswith('已执行但登入共同盘面失败')
        effects.need(not booked or (row['snapshot'] == record['receipt'].get('snapshot') if landed and row else same), 'r4_conflict',
                     path, name + ' 已核实执行过，与这份结论不符')
        effects.need(hooks, 'host_callback_missing', path, '宿主没有给出 R4 的调用身份，不能了结' + name, 'held')
        effects.need(c['status'] != 'inflight' or hooks.get('exited'), 'commit_open', path, name + ' 仍在途，原进程未确认退出', 'held')
        why = '人工核证没有生效：' + '、'.join(record['basis'])
        receipt = deepcopy(record['receipt']) if landed else dict(
            status='rejected', start=c['base']['snapshot'], batch_sha=self.rt.sch.batch_sha(ins), events=[], defects=[why], why=why)
        bad = None if booked else commit._checked(c, receipt, hooks.get('verify'))[1]
        effects.need(not bad, 'r4_conflict', path, '{} 不能按这份结论了结：{}'.format(name, bad))
        if write:
            out = commit.recover(self.project, hooks['caller'], lambda c, exited: receipt, hooks.get('verify'), c['commit_id'],
                                 bool(hooks.get('exited')), self.branch, hooks.get('guard'))
            effects.need(out['status'] == effects.WANT[record['conclusion']], 'commit_open', path,
                         '{} 仍为 {}：{}'.format(name, out['status'], out.get('why')), 'held')

    def _r4_told(self, effect, status):
        """人工定论已入正式账、 还没有了结时退出过：补上。补不成就仍算没有核清，不收件。"""
        told = effects._told(self.authority, effect['proposal_ref'])
        if self.project is None or not told or effects.WANT.get(told[0]['conclusion']) != status:
            return
        from roles import commit
        try:
            ins = effects._execution(self.authority, effect)['instruction']
            if (self._r4_of(ins) or {}).get('status') in commit.OPEN:
                self._r4_conclude(ins, told[0], True)
        except (ValueError, KeyError, OSError) as e:
            raise effects.Unverified(getattr(e, 'code', None) or 'commit_open', 'roles.commit', str(e)[:300], 'held')

    def _ledger_note(self, out, key):
        """交还内容附上这笔占用的核销现状；未核销的原因写进 unresolved。"""
        entry = self.authority.entry(key) if callable(getattr(self.authority, 'entry', None)) else None
        if entry is None:
            return
        out['values']['ledger'] = entry
        if entry['status'] == 'held':
            out['unresolved'].append('授权占用 {} 尚未核销，保持预留'.format(entry['reserved']))
        if key in self.unsettled:
            out['unresolved'].append('核销未写成：' + self.unsettled[key])


Desk = PlanDesk                                # 同一宿主侧回调处理 publish 与 execute_one



def board_mutex(project, branch='main'):
    """单项执行的同盘互斥，交给 PlanDesk(mutex=...)。返回 mutex()，即 scoped_effects.execute_batch 要的上下文管理器。

    进入时：取本局、本分支的独占锁（<对局>/roles/commit/<branch>.director.lock，sqlite 独占事务，进程退出即释放），
    拿不到报 mutex_busy； 提交账不得有在途或回执不明的提交（commit_open）；共同盘面须可推进（board_blocked、board_sync）。
    都是 held，且都在动用执行器之前。mutex.recovering 只取锁、不做后两项核对，供恢复原批次时使用。
    """
    project = Path(project).resolve()
    path = project / 'roles' / 'commit' / (branch + '.director.lock')

    @contextlib.contextmanager
    def lock(check):
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(path), timeout=0, isolation_level=None)
        try:
            try:
                db.execute('begin exclusive')
            except sqlite3.OperationalError as e:
                raise effects.EffectError('mutex_busy', 'mutex', '另一项正式执行正在进行：' + str(e), 'held')
            if check:
                from roles import commit, common_board
                from roles.state import RoleError
                st = commit.status(project, branch)
                if st['blocked']:
                    raise effects.EffectError('commit_open', 'roles.commit', '提交 {} 尚未了结（{}）'.format(
                        st['open']['commit_id'], st['open']['status']), 'held')
                try:
                    common_board.require_point(project, branch)
                except RoleError as e:
                    raise effects.EffectError(e.code or 'board_blocked', 'roles.common_board', str(e)[:300], 'held')
            yield
        finally:
            db.close()                                 # 未提交的独占事务随之回滚，锁即释放

    def mutex():
        return lock(True)

    mutex.recovering = lambda: lock(False)
    mutex.path = path
    return mutex


def loop_gate(project, branch='main'):
    """主导者 Runtime 和局部请求自己打开的 Runtime 的执行前闸门（loop.runtime.Runtime.gated）。主导者没有 full_loop，事项批次只凭用户授权单项执行。

     的提交入口只核身份、读点和在途提交，不看授权账，挡不住完整循环取走局部准入后留下的指令，所以在这里拦。
    单靠同盘互斥也不够：持有者退出即释放锁，指令却还在。因此拿到锁也不放行，锁只用来区分“正在办”与“留下未办”。
    不带事项的 EXECUTE（落实已答复的决定、天气）没有单项授权可言，照旧。"""
    mutex = board_mutex(project, branch)

    def gate(payload):
        ins = payload['instruction']
        if ins['kind'] != 'EXECUTE' or ins.get('mode') != 'batch' or not ins.get('item'):
            return None
        try:
            with mutex.recovering():
                pass
        except effects.EffectError as e:
            if e.code != 'mutex_busy':
                raise
            return dict(reason='mutex_busy', to='operator', note='{}。{} 没有执行，稍后再看'.format(e.detail, ins['id']))
        return dict(reason='grant_required', to='player', note=(
            '{} 是事项 {} 的正式批次，完整循环没有它的授权，未执行。局部请求留下的由原请求编号续办（director_request 同一'
            'request_id）；没有原请求时，由用户授权后另发 execute_one').format(ins['id'], ins['item']))
    return gate


@contextlib.contextmanager
def loop_claim(project, side, branch, ins):
    """完整循环执行一条正式指令期间持有同盘互斥。交出 None 表示可以执行，否则是 (原因码, 说明)，不得执行。

    只管带事项的批次：局部请求正在办（互斥被占用），或已由某个还没了结的局部请求认领（进程中断、待续办），完整循环都不抢。"""
    if ins.get('kind') != 'EXECUTE' or ins.get('mode') != 'batch' or not ins.get('item') or ins.get('by') == 'player':
        yield None
        return
    lock = board_mutex(project, branch).recovering()
    try:
        lock.__enter__()
    except effects.EffectError as e:
        if e.code != 'mutex_busy':
            raise
        yield 'mutex_busy', '{}。{} 没有执行，稍后再看'.format(e.detail, ins['id'])
        return
    try:
        rid = _claimed(project, side, branch, ins)
        yield None if rid is None else ('local_pending', (
            '{} 已由局部请求 {} 办理，还没有了结，完整循环没有执行。以原请求编号续办，或取消那个请求（request-cancel）后再继续'
        ).format(ins['id'], rid))
    finally:
        lock.__exit__(None, None, None)


def _claimed(project, side, branch, ins):
    """正认领着这一批的局部请求编号，没有时 None。已收回授权的不算。只读，不建文件。"""
    from roles import state
    ws, _ = state.session_modules()
    project = Path(project).resolve()
    run = str(Path(str(ws.layout(project, ws.load(project), side, branch)['run'])).resolve())
    rows = lambda name, sql, *args: effects._rows(Path(run + name), sql, *args)
    for rid, body in rows('.scoped.sqlite', 'select request_id,state from scoped_request'):
        command = (json.loads(body).get('pending') or {}).get('command') or {}
        effect = command.get('data') or {}
        if command.get('kind') != 'effect' or effect.get('kind') != 'execute_one':
            continue
        saved = rows('.scoped.host.sqlite', "select body from box where box='reviews' and key=?", json.dumps(effect['proposal_ref']))
        content = json.loads(saved[0][0])['content'] if saved else {}
        if (content.get('item'), content.get('batch')) != (ins['item'], ins.get('batch')):
            continue
        grant = rows('.staff.sqlite', 'select revoked from director_grant where id=?', effect['grant_id'])
        if grant and grant[0][0] is None:
            return rid
    return None


def seat_gate(project, side, branch='main'):
    """对弈者席位完整循环的执行前闸门，见 loop_claim。放行时返回上下文管理器，执行期间一直持有互斥。"""
    def gate(payload):
        claim = loop_claim(project, side, branch, payload['instruction'])
        why = claim.__enter__()
        if why is None:
            return _Entered(claim)
        claim.__exit__(None, None, None)
        return dict(reason=why[0], to='operator', note=why[1])
    return gate


class _Entered(object):
    """已经取得的互斥，交给 Runtime 在调用执行器之后放开。"""

    def __init__(self, held):
        self.held = held

    def __enter__(self):
        return self

    def __exit__(self, *error):
        self.held.__exit__(None, None, None)


# 收回委托 -----------------------------------------------------------------
def withdraw(desk, uses, why):
    """委托撤销或过期之后，收回为它签的授权，释放还没有调用执行器的占用。uses 是 roles.delegation 记录里的用途。

    返回 [{request_id, grant_id, state}]：unsigned 还没签、revoked 签了没占用、released 已释放、running 正在执行或结果未核清（保持占用，由
    原请求续办核清）、done 已有结论。可重复调用。"""
    out, book = [], desk.authority
    for use in uses:
        gid, state = use['grant_id'], 'unsigned'
        led = book.ledger(gid)
        if gid in led['grants']:
            state = 'done' if led['uses'] else 'revoked'
            if led['grants'][gid]['revoked'] is None:
                book.revoke(gid, why)
            for held in led['uses']:
                if held['status'] == 'held':
                    state = 'released' if _release(desk, held['key'], why) else 'running'
        out.append(dict(request_id=use['request_id'], grant_id=gid, state=state))
    return out


def _release(desk, key, why):
    """执行器确实没有调用过时释放这笔占用。与执行同一把运行锁。"""
    if key.startswith('publish:'):
        return False
    try:
        desk.rt.book.lock()
    except ValueError:
        return False
    try:
        if desk.rt.book.path.is_file():
            effects._fresh(desk.rt)
        desk.rt.sch.load()
        if effects._begun(desk.rt, key) or (desk.rt.sch.s['open'] or {}).get('id') != key:
            return False
        desk._book(key, None, dict(not_executed=True, instruction=key, source='runtime.intents', why='执行器尚未调用，委托已收回：' + why))
        return key not in desk.unsettled
    finally:
        desk.rt.book.unlock()


def _reap(project, host, who):
    """已失效的委托名下还占着的授权，在下一次正式请求之前收回（撤销途中退出、到期都靠它）。"""
    from roles import delegation
    for record, why in delegation.ended(project, who['side'], who['branch']):
        desk = _desk_of(host)
        book = getattr(desk, 'authority', None)
        if not callable(getattr(book, 'ledger', None)):
            return
        for use in record['uses']:
            led = book.ledger(use['grant_id'])
            if use['grant_id'] in led['grants'] and (led['grants'][use['grant_id']]['revoked'] is None and not led['uses']
                                                     or led['grants'][use['grant_id']]['open']):
                withdraw(desk, [use], why)


def serial_handler(project, caller, execute, verify=None, branch='main', guard=None):
    """把执行器接到  的串行提交入口：Runtime(handlers=dict(EXECUTE=serial_handler(...)))。

    即 roles.commit.seat_handler：每笔执行都经 submit_once 认领在途位置、核共同盘面读点与行动权，确认后登入共同盘面；
    同一指令再来只返回原回执。caller 是主导者主会话（access.issue 签发）。
    登记自带 loop_gate：完整循环不能绕过授权执行事项批次。宿主改包 fn 时须保留 gate。"""
    from roles import commit
    return dict(fn=commit.seat_handler(project, caller, execute, verify, branch, guard), effect='write',
                gate=loop_gate(project, branch))
