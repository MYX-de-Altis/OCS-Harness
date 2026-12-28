"""D-F 局部求解的父子帧。Python 3.6+。

只补原调度器没有的一件事：向下 solve 时谁在等谁、等什么、结果按哪个键交回。
上报与裁决仍由 Scheduler.escalate / answer_escalation 管理，模型的工具续问仍由 model.dialog 管理。
不改传入的 state 和 view，不调用模型。字段以 scoped.schema.json 为准。
work 只读，例外只有两处：ruling 核对通过后用原 answer_escalation 和 wake 写入隔离实例，抛错时还原；withdraw 见该处。

reduce_event 有三种出口：
  返回 FrameDelta            事件已受理。reason 在 REFUSALS 里时表示求解被挡，栈保持原样
  抛 FrameError              输入与待办不符或数据损坏。调用方不得落库，原待办继续有效
  抛 FrameNotImplemented     该类答复由别的子任务负责，尚未接通

子帧结束后的返回（reason → D-S 的后续）：
  child_returned   子答案已写入原父帧 inputs[return_key]，父帧转 ready，由 D-G 投影后交原门禁
  root_done        只读请求的根已完成，stack=[]，answer 非空
  root_proposed    publish、execute_one 的根给出提案。根帧保留并转 ready，answer 为空，由 D-S 接 L-E
  child_failed     子帧的模型调用已确定失败。弹出子帧，父帧转 ready，inputs 不变，return_key 仍可用
  child_unusable   子帧的模型答复不能采用（code=bad_reply）。栈不变，由 D-S 停在子帧，等宿主决定重问还是放弃。
                   放弃时由 drop_child 弹出子帧，之后与 child_failed 相同
  root_failed      根帧的模型调用已确定失败。栈不变，由 D-S 形成停点
  dialog_failed    工具或核算失败。栈不变，由原帧处理缺口

向上请示（escalate）不改父子栈，routing 给出 impact（受影响的最广层级）和 decider（有权改动的层级）：
  ruling_requested      decider 在请求范围内。由 D-S 登记原生上报，等该层裁决
  need_authority        变更已核实，但有权方是玩家、对手或范围外的层级。交用户
  change_unverified     宿主没有核实要改哪类承诺。交用户，decider=player
  change_conflict       核实结果与上报不符，或本层本来就能改。交用户，decider=player
  request_unavailable   找不到完整的上报原文，不能登记原生上报。交用户补证（record），不能收裁决
  duplicate_escalation  原生记录里已有同一申请。routing.escalation_id 改为原上报的原生编号，不再请示
这里只算去向，不登记、不批准。上报状态只在 Scheduler.s['escalations']。

裁决（ruling）只答栈顶帧自己的上报，不压帧，不写 inputs，答复由原 model.rulings 送回：
  ruling_returned       已送回原请求帧，该帧转 ready。approve、reject、amend 都走这里，决定原样保留
  ruling_deferred       原问题按 wake 挂起，该帧转 held。条件满足后由原 wake、unblock 恢复
  ruling_unanswered     提问已确定失败。上报仍未答复，栈不变，不算批准也不算拒绝，routing 指向原上报
裁决人是正在等待的祖先时同样处理：祖先帧保持 waiting_child，裁决只到栈顶帧。

宿主补交（只写引用，正文由宿主经 scoped_records 交出，见 SUPPLIES）：
  record  补证。只答 request_unavailable，引用须是原上报的 request_ref。按原上报重新算去向，返回值与 escalate 事件相同，
          原件仍不完整时抛 record_incomplete，继续等
  plan    交回玩家计划。只答 plan_by_player。核对通过后栈顶帧以这份计划作答，返回值与 answer 事件相同。
          不发布，不改隔离实例里的计划状态和版本
routing.escalation_id 是原生编号。票据即 escalate 事件的 escalation_id，登记时存为 escalations[eid]['ticket']。
失败不写成 answer，code 和 detail 由 D-S 记入审计。结果不明的调用不得报 failed，应先由 L-R 查原调用。
"""
import copy
import json
import math
import sys
from pathlib import Path

from jsonschema import Draft7Validator

from ledger import digest
from scheduler import ESCALATION, RANK, level_of
from scoped_basis import release_asked, set_state

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))
from planning.authority import decide, matrix, widest  # noqa: E402
from planning.plan import VERSION as OCS_PLAN, PlanError, validate  # noqa: E402

SCHEMA = ROOT / 'loop' / 'scoped.schema.json'

# 求解被挡的原因 → 建议 D-S 交还的 Result.status
REFUSALS = dict(scope_expansion='rejected', unknown_target='rejected', cycle='held',
                dependency_unknown='rejected', dependency_not_allowed='rejected',
                not_downward='rejected', return_key_in_use='rejected', depth_limit='limit')

# 请示不能在请求范围内继续的原因 → 建议 D-S 交还的 Result.status
ROUTES = dict(need_authority='waiting', change_unverified='waiting', change_conflict='waiting',
              request_unavailable='waiting', duplicate_escalation='held')

# 裁决后不能立即继续的原因 → 建议 D-S 交还的 Result.status
RULED = dict(ruling_deferred='held', ruling_unanswered='waiting')

# 宿主核证的裁决记录的全部字段，见 _credential
CREDENTIAL = {'kind', 'escalation_id', 'by', 'verified_by', 'answer'}

# 登记原生上报时须附存的关联字段
LINK = ('ticket', 'impact', 'decider', 'request_ref')

# 宿主核证记录的全部字段，见 decision_input
CHANGE = {'kind', 'request_ref', 'source', 'changes', 'threatens', 'preauthorized', 'verified_by', 'request'}

# 宿主核证的玩家计划的全部字段，见 _player_plan
PLAN = {'kind', 'plan_ref', 'plan', 'version', 'game_id', 'branch', 'side', 'changes', 'by', 'verified_by', 'proposal'}


REPLIES = dict(model=('solve', 'escalate', 'query', 'answer', 'failed'), tool=('observation', 'failed'),
               check=('observation', 'failed'), user=('ruling', 'failed'), effect=('receipt', 'failed'))
SUPPLIES = dict(request_unavailable='record', plan_by_player='plan')
VERDICT = 'verdict'                                 # 人工定论。只答结果为 unclear 的正式效果，由 scoped_runtime 直接办理，不经收件


LATER = dict(receipt='L-E')
FAILED_LATER = dict(effect='L-E')

_validators = {}


class FrameError(ValueError):
    """code 是稳定的错误码，path 是出错字段。"""

    def __init__(self, code, path=''):
        super().__init__(code + (' at ' + path if path else ''))
        self.code, self.path = code, path


class FrameNotImplemented(NotImplementedError):
    def __init__(self, kind, owner):
        super().__init__('reply {} is not wired yet, owner {}'.format(kind, owner))
        self.code, self.kind, self.owner = 'not_implemented', kind, owner


def _need(ok, code, path=''):
    if not ok:
        raise FrameError(code, path)


def _check(kind, body):
    if kind not in _validators:
        schema = json.loads(SCHEMA.read_text(encoding='utf-8-sig'))
        schema.pop('oneOf')
        schema['$ref'] = '#/definitions/' + kind
        _validators[kind] = Draft7Validator(schema)
    error = next(iter(_validators[kind].iter_errors(body)), None)
    if error:
        raise FrameError('invalid_' + kind, '.'.join(str(p) for p in error.absolute_path) or '$')


def accepted(command):
    """这条指令可以收到的答复种类。"""
    extra = SUPPLIES.get(command['data']['reason']) if command['kind'] == 'user' else None
    return REPLIES[command['kind']] + ((extra,) if extra else ())


# 事件入口 -----------------------------------------------------------------
def reduce_event(state, view, event, work):
    """按一条已核来源的事件更新父子栈，返回 FrameDelta={stack,answer,routing,reason}。

    work 是 L-S 提供的隔离 Scheduler，用来定位目标和问题身份。只有 ruling 会写它，见 _ruling。
    """
    _check('state', state)
    _check('view', view)
    _check('event', event)
    _isolated(state, work)
    _need(state['stack'] or state['pending'], 'no_pending', 'pending')  # 请求已结束，迟到或重复的事件
    check_stack(state)
    _match(state, event)
    kind, data = event['reply']['kind'], event['reply']['data']
    if kind == 'solve':
        return _solve(state, view, data, work)
    if kind in ('query', 'observation'):
        # 同一帧内的工具续问不改父子关系。工具白名单由发出 TOOL 指令的 D-S 检查。
        return _delta(state['stack'], 'dialog_' + kind)
    if kind == 'answer':
        return _return(state, data)
    if kind == 'escalate':
        return _escalate(state, view, data, work)
    if kind == 'ruling':
        return _ruling(state, view, data, work)
    if kind == 'record':
        return _record(state, view, data, work)
    if kind == 'plan':
        return _return(state, _player_plan(state, view, data, work))
    if kind == 'failed':
        return _failed(state, data, work)
    raise FrameNotImplemented(kind, LATER[kind])


def _delta(stack, reason, answer=None, routing=None):
    return dict(stack=copy.deepcopy(stack), answer=copy.deepcopy(answer), routing=copy.deepcopy(routing),
                reason=reason)


def _match(state, event):
    """事件必须命中当前待办，且待办属于栈顶。"""
    pending = state['pending']
    _need(pending, 'no_pending', 'pending')
    _need(pending['request_id'] == state['spec']['request_id'], 'corrupt_pending', 'pending.request_id')
    _need(pending['rev'] == state['rev'], 'corrupt_pending', 'pending.rev')
    top = state['stack'][-1]
    _need(pending['frame_id'] == top['frame_id'], 'corrupt_pending', 'pending.frame_id')
    _need(top['status'] in ('ready', 'waiting_input'), 'frame_not_active', 'stack.status')
    for field in ('request_id', 'rev', 'frame_id', 'call_id'):
        _need(event[field] == pending[field], 'wrong_' + field, field)
    _need(event['reply']['kind'] in accepted(pending['command']), 'wrong_reply_kind', 'reply.kind')


def _isolated(state, work):
    s = work.s
    _need(s and s.get('scope_kind') == 'scoped' and s.get('permission') == 'plan_only' and s.get('open') is None,
          'isolated_scheduler_required')
    point, side = state['context']['point'], state['context']['caller']['side']

    _need(s.get('scope_game_id', s['game']) == point['game_id'] and s['branch'] == point['branch'] and side in (None, s['side']),
          'scheduler_identity_mismatch', 'context')


def check_stack(state):
    """断点自检：从根到栈顶是一条完整的等待链。损坏的断点不能继续。"""
    stack, spec = state['stack'], state['spec']
    _need(stack, 'corrupt_stack', 'stack')
    _need(len(stack) <= spec['limits']['depth'], 'corrupt_stack', 'stack.depth')
    for i, frame in enumerate(stack):
        path = 'stack.{}.'.format(i)
        if i == 0:
            _need(frame['parent_id'] is None and frame['edge'] == 'root' and frame['return_key'] is None,
                  'corrupt_stack', path + 'parent_id')
            _need(frame['task'] == spec['root'], 'corrupt_stack', path + 'task')
        else:
            _need(frame['edge'] == 'solve', 'corrupt_stack', path + 'edge')
            _need(frame['parent_id'] == stack[i - 1]['frame_id'], 'corrupt_stack', path + 'parent_id')
            _need(frame['return_key'] and frame['return_key'] not in stack[i - 1]['inputs'],
                  'corrupt_stack', path + 'return_key')
        _need((frame['status'] == 'waiting_child') == (i < len(stack) - 1), 'corrupt_stack', path + 'status')
        _need(_in_scope(frame['task'], spec['allow']), 'corrupt_stack', path + 'task')
    for name, values in (('frame_id', [f['frame_id'] for f in stack]),
                         ('target', [f['task']['target'] for f in stack]),
                         ('question_key', [f['question_key'] for f in stack])):
        _need(len(set(values)) == len(values), 'corrupt_stack', 'stack.' + name)


# 向下求解 -----------------------------------------------------------------
def _in_scope(task, allow):
    return task['level'] in allow['levels'] and task['target'] in allow['targets']


def question_of(work, task):
    """任务对应的原决策账问题，返回 (question_key, 归并后的沿革)。目标不存在或层级不符时返回 None。"""
    found = _question(work, task)
    return found and (found[0], found[1]['lineage'])


def _question(work, task):
    """同上，返回 (question_key, 归并后的完整 ident)。

    定位项与 Scheduler.planning、item_step 传给 gate 的相同，改号后的方向会归到同一个键。只读，不登记尝试。
    """
    s, level, target = work.s, task['level'], task['target']
    turn = work.point().split('/')[0]
    if level in ('L1', 'L0'):
        item = s['items'].get(target)
        if not item or item.get('id') != target or item.get('level', 'L0') != level:
            return None
        lineage, name, point = item.get('lineage', target), 'act:' + item.get('kind', 'task'), item.get('point', turn)
    else:
        if target not in s['plans'] or level_of(target) != level:
            return None
        lineage = 'L3' if level == 'L3' and s.get('l3_round') else target
        name, point = 'plan:' + level, turn if level == 'L2' else 'campaign'
    return work.ledger.resolve(dict(game=s['game'], side=s['side'], branch=s['branch'],
                                    lineage=lineage, item=name, point=point))


def _frame(rev, parent_id, edge, task, question, return_key):
    # 每个 rev 只收一次事件，所以按 rev 编号在整个请求内不重复，弹栈后也不会重用。
    return dict(frame_id='f{}'.format(rev + 1), parent_id=parent_id, edge=edge, task=copy.deepcopy(task),
                lineage=question[1], question_key=question[0], status='ready', return_key=return_key, inputs={})


def root_frame(spec, work):
    """rev=0 的根帧。根与子帧用同一套问题身份，改号后的根目标才能被识别为祖先。"""
    _need(_in_scope(spec['root'], spec['allow']), 'scope_expansion', 'root')
    question = question_of(work, spec['root'])
    _need(question, 'unknown_target', 'root.target')
    return _frame(0, None, 'root', spec['root'], question, None)


def _solve(state, view, data, work):
    stack, spec, task = state['stack'], state['spec'], data['task']
    parent = stack[-1]
    reason, question = _refusal(stack, spec, view, parent, data, work)
    if reason:
        return _delta(stack, reason)
    out = _delta(stack, 'solve_pushed')
    out['stack'][-1]['status'] = 'waiting_child'
    out['stack'].append(_frame(state['rev'], parent['frame_id'], 'solve', task, question, data['return_key']))
    return out


def _refusal(stack, spec, view, parent, data, work):
    """返回 (被挡原因, 问题身份)。先查范围，再查祖先，最后查依赖边和深度，让原因落在最根本的一项。"""
    task = data['task']
    if not _in_scope(task, spec['allow']):
        return 'scope_expansion', None
    question = question_of(work, task)
    if not question:
        return 'unknown_target', None
    # 换目标、措辞或关注键都不能绕过：按目标和问题身份各比一次。
    if any(f['task']['target'] == task['target'] or f['question_key'] == question[0] for f in stack):
        return 'cycle', None
    edges = view['dependencies'].get(parent['task']['target'])
    if edges is None:  # 未知，不等于没有依赖
        return 'dependency_unknown', None
    if task['target'] not in edges:
        return 'dependency_not_allowed', None
    if RANK.index(task['level']) < RANK.index(parent['task']['level']):
        return 'not_downward', None  # 要上级改承诺须走 escalate
    if data['return_key'] in parent['inputs']:
        return 'return_key_in_use', None
    if len(stack) >= spec['limits']['depth']:
        return 'depth_limit', None
    return None, question


# 向上请示 -----------------------------------------------------------------
def _texts(x):
    return isinstance(x, list) and bool(x) and all(isinstance(i, str) and i.strip() for i in x)


def decision_input(change, source, claim):
    """把宿主核证的变更转成 planning.authority.decide 的 request。

    change  宿主写入的核证记录，字段恰为 CHANGE。模型自报的内容不能放进来：
              kind='authority_change'；request_ref 上报原文的引用；source 提出上报的目标键
              changes        实际要改动的承诺种类，取自 planning/authority.json
              threatens      实际波及的承诺，如 ["L3:D1"]
              preauthorized  跨方向预授权已核实且在额度内
              verified_by    作出核证的工具或流程
              request        上报原文，含 Scheduler 的七项。调拨须带 ask，且 ask 和 source（原申请任务）由宿主核对，
                             原调度器靠这两项识别换措辞、换层级的重复申请
    source  {level, target}，取自当前任务
    claim   上报方自报的内容，只用来发现冲突，不进入返回值。changes、request_ref 可缺
    记录缺失或不合格抛 FrameError('change_unverified')，与自报或当前任务不符抛 FrameError('change_conflict')。
    """
    _need(isinstance(change, dict) and set(change) == CHANGE and change['kind'] == 'authority_change' and
          _texts([change['verified_by']]) and _texts(change['changes']) and _texts(change['threatens']) and
          type(change['preauthorized']) is bool, 'change_unverified', 'change')
    _need(change['source'] == source['target'], 'change_conflict', 'change.source')
    _need(claim.get('request_ref', change['request_ref']) == change['request_ref'],
          'change_conflict', 'change.request_ref')
    said = claim.get('changes', change['changes'])
    _need(_texts(said) and set(said) == set(change['changes']), 'change_conflict', 'change.changes')
    return dict(source=source['level'], changes=sorted(set(change['changes'])),
                threatens=list(change['threatens']), preauthorized=change['preauthorized'])


def route_change(work, source, change, claim, allow=None):
    """一份上报该由谁裁决。只读，供 _escalate 和 Scheduler.escalate 共用，返回 {reason,impact,decider,to}。

    source、change、claim 见 decision_input。allow 是局部请求的白名单，None 表示完整模式，不限范围。
    decider 是有权改动的层级，to 是收件人的原生键，可直接作为 escalations[eid]['to']：计划键表示交该计划
    裁决（reason=ruling_requested），player 或对方阵营名表示要停下等待。任何权限不明或冲突都得到 to='player'。
    """
    try:
        ruled = decide(decision_input(change, source, claim))
        _need(ruled['impact'], 'change_unverified', 'change.threatens')
        _need(ruled['escalate'], 'change_conflict', 'change.changes')  # 本层就能改，不该请示
    except (FrameError, PlanError) as e:  # PlanError：承诺种类不在权限矩阵里
        return dict(reason=getattr(e, 'code', 'change_unverified'), decider='player', to='player',
                    impact=widest([level_of(k) for k in claim.get('threatens', [])], matrix()))
    level = ruled['decider']
    to = _ruler(work, level, change['threatens'])
    inside = to in work.s['plans'] and (allow is None or _in_scope(dict(level=level, target=to), allow))
    if not inside and level != 'opponent':
        to = 'player'
    return dict(reason='ruling_requested' if inside else 'need_authority', impact=ruled['impact'], decider=level, to=to)


def _ruler(work, level, threatens):
    """裁决层在原调度器里的键。该层由玩家编制，或无法确定是哪一份计划时返回 None。"""
    s = work.s
    if level == 'opponent':  # 本方任何层级和玩家都不能代答
        return next((x for x in s['sides'] if x != s['side']), 'opponent')
    if s['authors'].get(level) == 'player':
        return None
    if level == 'L3':
        keys = {k for k in threatens if level_of(k) == 'L3'}
        return keys.pop() if len(keys) == 1 else None
    return {'L4': 'L4', 'ORG': 'ORG', 'L2': 'L2:{}'.format(s['clock']['turn'])}.get(level)


def _escalate(state, view, data, work):
    """请示不是求解：不压栈，不查祖先。原帧留在栈顶等裁决。"""
    task = state['stack'][-1]['task']
    _need(data['source'] == task['level'], 'wrong_source', 'reply.data.source')
    change = view['evidence'].get(data['request_ref'])
    route = route_change(work, task, change, data, state['spec']['allow'])
    _need(route['impact'], 'unknown_threat', 'reply.data.threatens')
    routing = dict(escalation_id=data['escalation_id'], impact=route['impact'], decider=route['decider'],
                   request_ref=data['request_ref'])
    known, reason = _registered(work, task, change), route['reason']
    if known is None:
        reason = 'request_unavailable'
    elif known:
        reason, routing['escalation_id'] = 'duplicate_escalation', known
    return _delta(state['stack'], reason, routing=routing)


def _registered(work, task, change):
    """同一申请已有的原生编号。没有报过返回空串，原文缺失或不完整返回 None。判重只用 Scheduler.escalation_basis。"""
    request = change.get('request') if isinstance(change, dict) and change.get('kind') == 'authority_change' else None
    question = _question(work, task)
    if not question or not complete(request):
        return None
    try:
        eid, _, prior = work.escalation_basis(dict(target=task['target'], ident=question[1]), request)
    except ValueError:  # ask 的账户或数量不合格
        return None
    return prior or (eid if eid in work.s['escalations'] else '')


def complete(request):
    """上报原文是否齐全。不齐的原件不保存，否则同一引用之后不能再补，见 scoped_view.check_records。"""
    if not isinstance(request, dict) or any(request.get(k) in (None, '', []) for k in ESCALATION):
        return False
    ask = request.get('ask', dict(account='-', amount=1))
    return isinstance(ask, dict) and isinstance(ask.get('account'), str) and bool(ask['account'].strip()) and \
        type(ask.get('amount')) in (int, float) and math.isfinite(ask['amount']) and ask['amount'] > 0


# 宿主补交 -----------------------------------------------------------------
def unregistered(work, frame_id):
    """该帧等待补证的原上报，返回 (原调用编号, 答复内容)。取自调用登记，重启后仍在。"""
    row = work.db.execute("select call_id,event from scoped_call where request_id=? and frame_id=? and kind='model' and "
                          'event is not null order by n desc limit 1', (work.request_id, frame_id)).fetchone()
    reply = json.loads(row['event'])['reply'] if row else {}
    _need(reply.get('kind') == 'escalate', 'claim_missing', 'stack.frame_id')
    return row['call_id'], reply['data']


def _record(state, view, data, work):
    claim = unregistered(work, state['stack'][-1]['frame_id'])[1]
    _need(data['request_ref'] == claim['request_ref'], 'wrong_record', 'reply.data.request_ref')
    out = _escalate(state, view, claim, work)
    _need(out['reason'] != 'request_unavailable', 'record_incomplete', 'reply.data.request_ref')
    return out


def seal_plan(record):
    """宿主给核证过的玩家计划编号。编号含内容摘要：换了内容就是另一份，父帧的门禁据此认出新依据。"""
    body = {k: copy.deepcopy(v) for k, v in record.items() if k != 'plan_ref'}
    return dict(body, plan_ref='player-plan:' + digest(body))


def _player_plan(state, view, data, work):
    """核对玩家计划，返回栈顶帧的答案。与原 on_wait 相同，玩家给出的计划即为该计划的结论，不经门禁，不记决策账。

    记录由宿主写入，字段恰为 PLAN，编号由 seal_plan 得出：
      kind='player_plan'；plan 计划键；version 所依据的正式版本，没有正式版本时为 0
      game_id、branch、side 席位；by='player'；verified_by 核实来源的工具或流程
      changes   这份计划改写的计划键，只能是 plan 本身。连带改写别的计划须另行请求
      proposal  计划正文。写明 ocs-plan/1 的按原 planning.plan.validate 核对
    """
    target, path = state['stack'][-1]['task']['target'], 'reply.data.plan_ref'
    body, point = view['evidence'].get(data['plan_ref']), state['context']['point']
    _need(isinstance(body, dict) and body.get('kind') == 'player_plan' and set(body) == PLAN and seal_plan(body) == body and
          _texts([body['verified_by']]), 'plan_unverified', path)
    _need(data['target'] == target == body['plan'], 'wrong_plan', 'reply.data.target')
    _need(work.s['authors'].get(level_of(target)) == 'player' and body['by'] == 'player', 'not_by_player', path)
    _need([body[k] for k in ('game_id', 'branch', 'side')] == [point['game_id'], point['branch'], state['context']['caller']['side']],
          'wrong_seat', path)
    _need(type(body['version']) is int and body['version'] == work.s['plans'][target]['version'], 'plan_version_mismatch', path)
    _need(body['changes'] == [target], 'scope_expansion', path)
    _need(isinstance(body['proposal'], dict) and body['proposal'], 'invalid_plan', path)
    if body['proposal'].get('version') == OCS_PLAN:
        try:
            plan = validate(copy.deepcopy(body['proposal']))
        except (PlanError, KeyError, TypeError, AttributeError):
            raise FrameError('invalid_plan', path)
        _need((plan['game'], plan['side'], plan['turn']) == (work.s['game'], work.s['side'], point['clock']['turn']),
              'wrong_seat', path)
    return plan_answer(body)


def plan_answer(body):
    """栈顶帧以玩家计划作答时的答案。没有正式发布，所以照实留在未决项里。"""
    return dict(summary='{} 由玩家制定，这是玩家交回的计划。'.format(body['plan']), evidence=[body['plan_ref']], costs=[],
                values=dict(plan=body['plan'], version=body['version'], proposal=copy.deepcopy(body['proposal'])),
                unresolved=['{} 的玩家计划没有正式发布，正式版本仍是 {}'.format(body['plan'], body['version'])])


# 恢复裁决 -----------------------------------------------------------------
def _ticketed(work, target, ticket=None):
    """target 在本请求里提出的上报。别的请求借来判重的副本（scoped_request）不能在这里答复。"""
    return [e for e in work.s['escalations'].values() if e['source'] == target and e.get('ticket') and
            not e.get('scoped_request') and ticket in (None, e['ticket'])]


def _link(e):
    _need(_texts([e.get(k) for k in LINK]), 'unbound_escalation', 'escalations.' + e['id'])
    return dict(escalation_id=e['id'], impact=e['impact'], decider=e['decider'], request_ref=e['request_ref'])


def _credential(view, data):
    """答复人的身份。事件里没有这一项，只取宿主写入 view.evidence 的核证记录，返回 by。

    记录的字段恰为 CREDENTIAL，模型自报的内容不能放进来：
      kind='ruling_answer'；escalation_id 所答的票据；verified_by 核实身份的工具或流程
      by       裁决人的原生键，写法同 escalations[eid]['to']：player、对方阵营名或计划键（如 L2:1）
      answer   有权方的原答复 {decision,text[,wake][,amendment]}，须与事件逐项相同，转换时不得改动
    data.evidence 的每个引用都须可查，其中恰有一个指向裁决记录。
    """
    _need(all(ref in view['evidence'] for ref in data['evidence']), 'unknown_evidence', 'reply.data.evidence')
    found = [x for x in (view['evidence'][ref] for ref in data['evidence'])
             if isinstance(x, dict) and x.get('kind') == 'ruling_answer']
    _need(len(found) == 1 and set(found[0]) == CREDENTIAL and _texts([found[0]['by'], found[0]['verified_by']]),
          'ruler_unverified', 'reply.data.evidence')
    _need(found[0]['escalation_id'] == data['escalation_id'], 'wrong_escalation', 'reply.data.escalation_id')
    _need(found[0]['answer'] == {k: v for k, v in data.items() if k not in ('escalation_id', 'evidence')},
          'ruling_altered', 'reply.data')
    return found[0]['by']


def _whole(x):
    return type(x) is int and x >= 0


def _check_wake(work, e, wake):
    """延期条件须能由原 Ledger.wake 触发，且触发后原门禁认得出新依据。"""
    path = 'reply.data.wake'
    _need(set(wake) <= {'facts', 'events', 'after'} and all(wake.values()), 'invalid_wake', path)
    _need(all(_texts(wake[k]) for k in ('facts', 'events') if k in wake) and '*' not in wake.get('events', []),
          'invalid_wake', path)
    if 'after' in wake:
        after, clock = wake['after'], work.s['clock']
        _need(isinstance(after, dict) and set(after) <= {'turn', 'sop'} and _whole(after.get('turn')) and
              _whole(after.get('sop', 0)), 'invalid_wake', path + '.after')
        _need((after['turn'], after.get('sop', 0)) > (clock['turn'], clock['sop']), 'wake_already_due', path + '.after')
    # 原账没有登记的事实一查就算变化，但门禁不认，裁决会丢在挂起里
    watch = work.ledger.combined_history(e['question'])['watch']      # 改号前登记的也算
    _need(set(wake.get('facts', [])) <= set(watch), 'wake_not_watched', path + '.facts')


def _check_amendment(request, amendment):
    """改案只能收窄或附加约束。改申请本身的字段，或给出比原申请更多的额度，都须另行上报。"""
    path, ask = 'reply.data.amendment', request.get('ask') or {}
    fixed = set(request) | set(ask) - {'amount', 'from'} | {'escalation_id', 'decision', 'by', 'changes', 'preauthorized'}
    _need(not fixed & set(amendment), 'invalid_amendment', path)
    if ask and 'amount' in amendment:
        n = amendment['amount']
        _need(type(n) in (int, float) and math.isfinite(n) and 0 < n <= ask['amount'], 'invalid_amendment', path + '.amount')


def _ruling(state, view, data, work):
    """核对全部通过才写隔离实例。状态、唤醒和送达都由原 answer_escalation、wake、unblock、model.rulings 处理。"""
    target, decision = state['stack'][-1]['task']['target'], data['decision']
    by = _credential(view, data)
    known = _ticketed(work, target, data['escalation_id'])
    _need(known, 'wrong_escalation', 'reply.data.escalation_id')
    known = [e for e in known if e['status'] == 'open']
    _need(known, 'already_ruled', 'reply.data.escalation_id')
    _need(len(known) == 1, 'ambiguous_ticket', 'reply.data.escalation_id')
    e = known[0]
    routing = _link(e)
    _need(_asker(work, e), 'unknown_target', 'stack.task.target')
    _need(e['id'] in work.owed(by), 'wrong_ruler', 'reply.data.evidence')
    options = state['pending']['command']['data']['options']
    _need(not options or decision in options, 'decision_not_offered', 'reply.data.decision')
    _need(_texts([data['text']]), 'empty_text', 'reply.data.text')
    # 带着条件的批准或拒绝含义不明，不猜
    _need('wake' not in data or decision == 'defer', 'unexpected_wake', 'reply.data.wake')
    _need('amendment' not in data or decision == 'amend', 'unexpected_amendment', 'reply.data.amendment')
    if decision == 'defer':
        _check_wake(work, e, data['wake'])
    if decision == 'amend':
        _check_amendment(e['request'], data['amendment'])
    answer = copy.deepcopy({k: v for k, v in data.items() if k != 'escalation_id'})
    before = copy.deepcopy(work.s)
    try:
        with work.ledger.tx():
            back = _answer(work, e, dict(answer, by=by))
            # _answer 对延期以外的决定必定放行请求方。这里只防原 unblock 以后改变，不让裁决悄悄丢失
            _need(back or decision == 'defer', 'ruling_not_delivered', 'escalations.' + e['id'])
    except BaseException:
        work.s = before
        raise
    out = _delta(state['stack'], 'ruling_returned' if back else 'ruling_deferred', routing=routing)
    out['stack'][-1]['status'] = 'ready' if back else 'held'
    return out


def _asker(work, e):
    """提出上报的原生对象。"""
    return work.s['plans'].get(e['source']) or work.s['items'].get(e['source'])


def _held(asker):
    return asker['status'] in ('hold', 'waiting', 'blocked')


def _answer(work, e, answer):
    """与 Scheduler.on_wait 答复裁决的步骤相同，返回请求方是否已可再次调度。

    延期后是否唤醒只看原 Ledger.wake。其余决定就是请求方在等的那件事，一定送达。两种情况原 wake 够不到，用对象现用的名字再调一次 unblock：
      改号之后   原账按旧沿革名报出唤醒，原 unblock 找不到改了号的对象
      共用账     等待期间别的请求对同一问题记了新的尝试，原条件已被盖掉。账上的状态属于那次尝试，不改；延期也不去改写它，
                 条件由 scoped_basis.wake_frames 从这份裁决里取回
    """
    s, book, events = work.s, work.ledger, []
    key = book.resolve(e['question'])[0]
    before = book.question(key)
    work.answer_escalation(e['id'], answer, events)
    if answer['decision'] == 'defer':
        past = book.combined_history(e['question'])
        if past['attempts'][-1]['key'] != key:
            # 等待期间改了号，现行键上没有这次上报的记录，set_wake 落空或对着旧事实。用原 wait 补上，不扣次数
            book.wait(e['question'], answer['wake'], '裁决延期', facts=past['attempts'][-1]['facts'],
                      level=past['level'], budget=past['budget'], watch=past['watch'])
        elif before and 'ruling:' + e['id'] not in (before['wake'] or {}).get('events', []):
            set_state(book, key, before['status'], before['wake'])
    if s['pending'] and s['pending'].get('choice') == 'ruling' and s['pending'].get('escalation') == e['id']:
        s['pending'] = None
    woke, asker = work.wake(events), _asker(work, e)
    if _held(asker) and (events or key in [book.resolve(book.question(k)['ident'])[0] for k in woke]):
        name = e['source'] if e['source'] in s['plans'] else asker.get('lineage', e['source'])
        work.unblock(dict(key=key, ident=dict(e['question'], lineage=name), why=dict(events=events)))
    return not _held(asker)


def withdraw(state, work, reason, echoes=lambda eids: ()):
    """取消请求时撤回它尚无答复的上报，返回原生编号。须在取消的同一笔事务里调用。

    上报改为 withdrawn，写明原因和一并放开的尝试（见 release_asked），原文、票据都留着。原调度器只认 open 和 answered，
    所以撤回后既不待答也不再送达。已经答复的（含延期）不动，仍算问过。别的请求借来的副本和正式局带来的上报也不动。
    echoes(编号) 给出别的请求因为与这些上报重复而停下的步骤号，一并放开，见 scoped_store.echoes。
    """
    _isolated(state, work)
    raised = [e for e in work.s['escalations'].values() if e['status'] == 'open' and e.get('ticket') and not e.get('scoped_request')]
    if not raised:
        return []
    steps = release_asked(work, state, raised, echoes([e['id'] for e in raised]))
    for e in raised:
        e.update(status='withdrawn', withdrawn=dict(request_id=state['spec']['request_id'], reason=reason, steps=steps))
    if (work.s['pending'] or {}).get('escalation') in [e['id'] for e in raised]:
        work.s['pending'] = None
    return [e['id'] for e in raised]


# 逐层返回 -----------------------------------------------------------------
def _pop(stack):
    """弹出栈顶，父帧恢复 ready。返回新栈。"""
    out = copy.deepcopy(stack[:-1])
    out[-1]['status'] = 'ready'
    return out


def _return(state, answer):
    """栈顶帧以 answer 结束。check_stack 已保证父帧就是下一层，且 return_key 未被占用。"""
    stack = state['stack']
    if len(stack) > 1:
        out = _pop(stack)
        out[-1]['inputs'][stack[-1]['return_key']] = copy.deepcopy(answer)
        return _delta(out, 'child_returned')
    if state['spec']['kind'] in ('publish', 'execute_one'):

        return _delta([dict(stack[0], status='ready')], 'root_proposed')
    return _delta([], 'root_done', answer)


def _failed(state, data, work):
    command = state['pending']['command']['kind']
    if command in FAILED_LATER:
        raise FrameNotImplemented('failed', FAILED_LATER[command])
    if command == 'user':
        # 没有得到答复。原上报保持 open，重问沿用原票据，不重新登记。
        waiting = [e for e in _ticketed(work, state['stack'][-1]['task']['target']) if e['status'] == 'open']
        return _delta(state['stack'], 'ruling_unanswered', routing=_link(waiting[0]) if len(waiting) == 1 else None)
    if command != 'model':
        return _delta(state['stack'], 'dialog_failed')
    if len(state['stack']) == 1:
        return _delta(state['stack'], 'root_failed')
    if data['code'] == 'bad_reply':
        return _delta(state['stack'], 'child_unusable')
    return _delta(_pop(state['stack']), 'child_failed')


def drop_child(state):
    """宿主不再重问答复不能采用的子帧。弹出它，返回值与子帧调用失败时相同。不经事件，所以自行核对停因。"""
    _need(state['pending'] is None, 'pending_exists', 'pending')
    _need((state['result'] or {}).get('reason') == 'child_unusable', 'child_not_unusable', 'result.reason')
    check_stack(state)
    _need(len(state['stack']) > 1, 'corrupt_stack', 'stack')
    return _delta(_pop(state['stack']), 'child_failed')


def roll_up(state, view, answer, work):
    """子结果已够直接汇总时，不发模型指令就结束栈顶帧，返回值与 answer 事件相同。

    answer 由 D-S 用确定性计算或原账复用得出，不能取自模型文本。调用时 state 须已换成上一次返回的
    stack，且 pending 为空。本函数不判断是否够用，只核对栈顶确有子结果，且引用可查（见 _citable）。
    """
    top = _settling(state, view, answer, work)
    _need(top['inputs'], 'nothing_to_roll_up', 'stack.inputs')
    return _return(state, answer)


def reuse_return(state, view, answer, work):
    """原门禁判定沿用原账结论（reuse_current）时，不发模型指令就结束栈顶帧，返回值与 answer 事件相同。

    与 roll_up 的区别只在不要求有子结果，首问即复用的帧也能返回。answer 由 D-S 从原账结论取出，不能取自模型文本。
    是否可复用由原 gate 判断，这里不重查。引用须可查，写了约定值却没有引用的答案拒收。
    """
    _settling(state, view, answer, work)
    _need(answer['evidence'] or all(v is None for v in answer['values'].values()), 'unverified_answer', 'answer.evidence')
    return _return(state, answer)


def _citable(view, frame):
    """答案可引用的来源：已核事实、已存的工具结果及其列出的来源、本帧收到的子结果的引用。"""
    known = set(view['evidence']) | set(view['tool_results'])
    for result in view['tool_results'].values():
        sources = result.get('evidence') if isinstance(result, dict) else None
        known.update(sources if _texts(sources) else ())
    return known.union(*(a['evidence'] for a in frame['inputs'].values()))


def _settling(state, view, answer, work):
    """不经事件结束栈顶帧前的共同核对，返回栈顶帧。"""
    _check('state', state)
    _check('view', view)
    _check('answer', answer)
    _isolated(state, work)
    _need(state['pending'] is None, 'pending_exists', 'pending')
    _need(state['result'] is None, 'request_finished', 'result')
    check_stack(state)
    top = state['stack'][-1]
    _need(top['status'] == 'ready', 'frame_not_active', 'stack.status')
    _need(set(answer['evidence']) <= _citable(view, top), 'unknown_evidence', 'answer.evidence')
    return top
