"""L-E 局部请求的正式效果边界。Python 3.6+。

L-E.01（本文件已实现）
  check_command   逐条外部指令的白名单。所有局部请求的工具只限 read、compute
  advice_only     把只读请求或子帧里出现的可执行批次降为 Answer 建议
  review_batch    宿主侧。用真实调度状态和 R2 授权账复核当前 EXECUTE，生成已核提案凭据，不占用额度
  prepare_effect  纯函数。核对凭据、请求与读点，返回 Effect
  commit_once     提交前重核身份与现场，然后转交分支
L-E.02 计划发布（本文件已实现）
  review_plan     宿主侧。复核当前正式 MODEL 指令的计划答复，生成凭据。方向台答复先在临时目录试核
  publish_plan    宿主侧，供 host.commit 使用。在运行锁内重核、占用授权，再交原发布入口
                  （方向台 L3 走 wire.report_l3，其余走 Scheduler.report），随后立即交还，不取下一条指令
  published_receipt  宿主侧，供 host.published 使用。只读查这次效果的原回执
L-E.03 单批执行（本文件已实现）
  draft_batch     还没有正式指令时的提案内容
  review_batch    除已有的 EXECUTE 外，也复核这种草案，得到不带正式指令号的凭据
  execute_batch   宿主侧，供 host.commit 使用。在 R4 互斥内重核、经 D-S.admit_one 准入，再交 execute_one 执行一批
  executed_receipt  宿主侧，供 host.published 使用。只读查这次效果的原回执
  execution_answer  已执行效果的交还内容，含待决选择
  close_execution   宿主侧收尾入口。核实记忆库已收下这一批，补做影响判定，把来源同步进调度器，都完成后清除未完成的提示
L-E.04 回执与恢复（本文件已实现）
  recover_effect  凭 commit_ref 和 L-S 的原登记核实原提交，返回回执。不经 host.commit，不登记新调用
  recover_batch、recover_plan  宿主侧，供 host.recover 使用。各走原 execute_one、RECOVER、publish_plan 路径
  effect_ref      由 Effect 得出 commit_ref，提交前退出、没有记下引用时使用
  effect_event、suspend_effect、finish_effect  把回执或拒绝转成 L-R 可存的 Event、Transition 和 Result
人工定论
  conclude_effect 原提交一直核不清时，凭宿主核证的人工结论（seal_verdict）了结。结论先经正式入口入账，再由本请求收件
  conclude_batch、conclude_plan  宿主侧，供 host.adjudicate 使用。只走原 submit、RECOVER、确认、接管和交回，不直接改正式状态

拒绝一律抛 EffectError（code、path、status），不冒充正式回执。其子类 Unverified 表示原提交结果仍不明，待办必须保留，
不能当作失败收下；其余表示确定没有生效。L-R 用 effect_event 封装，它会拦下 Unverified。

凭据放在 view.evidence[proposal_ref]，只能由宿主写入，模型文本不得进入 evidence。摘要只能查出改动，
不能证明来源，所以 commit_once 还要经 host.review 取现场凭据，不采信调用方带来的那一份。
"""
import contextlib
import copy
import hashlib
import json
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from jsonschema import Draft7Validator

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))

from ledger import canon, digest  # noqa: E402

READ_ONLY = ('query', 'consult')
FORMAL = ('publish', 'execute_one')
READ_COMMANDS = ('model', 'tool', 'check', 'user')
SAFE_TOOLS = ('read', 'compute')                       # tools 登记表的 side_effect
LEVELS = dict(publish=('L4', 'ORG', 'L3', 'L2'), execute_one=('L1', 'L0'))
PERMISSION = dict(publish=('plan_only', 'execute'), execute_one=('execute',))
LANDING = ('EXECUTE', 'ADVANCE', 'RECOVER')
EXPLAINED = ('check_rejected', 'already_issued')        # 只看错误码不知道怎么改，Result.reason 后随原因

PROPOSAL = 'ocs.scoped.proposal/1'
REF = re.compile(r'proposal:[0-9a-f]{64}\Z')
BLOCKERS = ('pending', 'frozen', 'stopped', 'control', 'confirm', 'paused')
PLAN_REPORT = {'candidate', 'proposal', 'watch', 'cache_review'}   # 答复上报、改批次、升级和等待都不属于计划发布
PLAN_COST = {'publish': 1}                                          # 一次效果占一次发布额度
RECEIPT_STATUS = ('confirmed', 'rejected', 'unclear', 'retry')
RECORD = {'schema', 'proposal_ref', 'request_id', 'kind', 'target', 'changes', 'content', 'content_sha',
          'read', 'grant', 'cost', 'live'}
GRANT = {'id', 'side', 'operation', 'items', 'start', 'end', 'revoked', 'left'}
LIVE = {'side', 'permission', 'actor', 'open_id', 'open_kind'} | set(BLOCKERS)


class EffectError(ValueError):
    """status 对应 Result.status：rejected、stale 或 held。"""

    def __init__(self, code, path, detail, status='rejected'):
        ValueError.__init__(self, '{} [{}] {}'.format(code, path, detail))
        self.code, self.path, self.detail, self.status = code, path, detail, status

    def failed(self):
        """Event.reply 的 failed 数据。"""
        return dict(code=self.code, detail='{}：{}'.format(self.path, self.detail))


class EffectBlocked(EffectError):
    """缺少实现或宿主回调。没有发生正式调用。"""

    def __init__(self, code, path, detail):
        EffectError.__init__(self, code, path, detail, 'held')


class Unverified(EffectError):
    """原提交是否生效还没有核清。不能报 failed，原待办、授权占用都保留。"""


def need(ok, code, path, detail, status='rejected'):
    if not ok:
        raise EffectError(code, path, detail, status)


# 格式 -------------------------------------------------------------------
_VALIDATORS = {}


def _shape(kind, body):
    """按公共 Schema 核对，报出首个字段位置。"""
    if kind not in _VALIDATORS:
        source = ROOT / 'loop' / 'scoped.schema.json'
        schema = json.loads(source.read_text(encoding='utf-8-sig'))
        schema.pop('oneOf')
        schema['$ref'] = '#/definitions/' + kind
        _VALIDATORS[kind] = Draft7Validator(schema)
    errors = sorted(_VALIDATORS[kind].iter_errors(body), key=lambda e: [str(x) for x in e.absolute_path])
    if errors:
        path = '.'.join([kind] + [str(x) for x in errors[0].absolute_path])
        raise EffectError('invalid_' + kind, path, errors[0].message[:300])


def _keys(body, keys, path):
    need(isinstance(body, dict) and set(body) == keys, 'unverified_proposal', path, '凭据字段不全或有多余字段')


# 白名单 -----------------------------------------------------------------
def _formal_root(state):
    """正式效果只属于 publish、execute_one 的根帧。返回 spec。"""
    spec = state.get('spec') if isinstance(state, dict) else None
    need(isinstance(spec, dict), 'invalid_state', 'state.spec', '缺少请求')
    need(spec.get('kind') not in READ_ONLY, 'read_only_request', 'state.spec.kind',
         '{} 只允许读与计算，提案只能作为建议返回'.format(spec.get('kind')))
    need(spec.get('kind') not in FORMAL or spec.get('grant_id'), 'grant_missing', 'state.spec.grant_id',
         '正式效果须有授权编号')
    _shape('state', state)
    kind, root = spec['kind'], spec['root']
    need(state['result'] is None, 'request_finished', 'state.result', '请求已有结果，不再产生效果')
    stack = state['stack']
    need(len(stack) == 1 and stack[0]['edge'] == 'root' and stack[0]['parent_id'] is None,
         'child_effect', 'state.stack', '只有根帧可以申请正式效果，子帧只返回建议')
    need(stack[0]['task'] == root, 'root_mismatch', 'state.stack.0.task', '根帧与请求目标不符')
    need(stack[0]['status'] not in ('waiting_child', 'held'), 'root_not_ready', 'state.stack.0.status',
         '根帧仍在等待')
    need(root['level'] in LEVELS[kind], 'wrong_effect', 'state.spec.root.level',
         '{} 不适用于 {}'.format(kind, root['level']))
    need(root['level'] in spec['allow']['levels'] and root['target'] in spec['allow']['targets'],
         'scope_expansion', 'state.spec.allow', '根目标不在白名单内')
    context = state['context']
    caller, point = context['caller'], context['point']
    need(caller['kind'] in ('main', 'seat') and caller['side'], 'wrong_identity', 'state.context.caller',
         '子任务、协调者和无阵营身份不能申请正式效果')
    need(all(caller[k] == point[k] for k in ('game_id', 'branch')), 'wrong_identity', 'state.context.caller',
         '身份与盘面不属于同一局或分支')
    need(point['pending_actor'] is None, 'pending', 'state.context.point.pending_actor', '盘面尚有待决选择')
    return spec


def check_command(state, command, registry=None):
    """L-R 派发前调用。通过时返回 True，否则抛 EffectError。"""
    _shape('state', state)
    spec = state['spec']
    kind = command.get('kind') if isinstance(command, dict) else None
    if kind == 'effect':
        _formal_root(state)
        data = command.get('data')
        _shape('effect', data)
        need(data['kind'] == spec['kind'] and data['grant_id'] == spec['grant_id'], 'wrong_effect',
             'command.data', '只允许根请求指定的效果和授权')
        return True
    need(kind in READ_COMMANDS, 'command_forbidden', 'command.kind', '不在局部白名单：{}'.format(kind))
    if kind == 'tool':
        _shape('tool', command.get('data'))
        name = command['data']['name']
        need(name in spec['allow']['tools'], 'tool_out_of_scope', 'command.data.name', name)
        need(spec['kind'] != 'query' or command['data'] == spec['tool'], 'tool_out_of_scope', 'command.data',
             'query 只允许请求指定的那一次查询')
        if registry is None:
            from tools import Registry
            registry = Registry()
        tool = registry.tools.get(name)
        need(tool and not registry.problems and tool['side_effect'] in SAFE_TOOLS, 'tool_not_read_only',
             'command.data.name', '{} 未登记或带副作用。正式写入只能走 effect'.format(name))
    return True


def advice_only(state, instruction):
    """只读请求或子帧得到可执行指令时，返回符合 Answer 的建议。不带正式指令号，不登记 open。"""
    _shape('state', state)
    need(state['spec']['kind'] in READ_ONLY or len(state['stack']) > 1, 'not_advice', 'state.spec.kind',
         '正式根请求须走 prepare_effect')
    need(isinstance(instruction, dict) and instruction.get('kind') == 'EXECUTE' and instruction.get('batch'),
         'not_a_batch', 'instruction', '没有可执行批次')
    batch = copy.deepcopy(instruction['batch'])
    return dict(summary='得到一条可执行批次建议，未执行。',
                values=dict(suggestion=dict(item=instruction.get('item'), batch=batch, batch_sha=digest(batch))),
                evidence=[], costs=[], unresolved=['正式执行须另发 execute_one 请求并取得授权'])


# 凭据 -------------------------------------------------------------------
def _sha(x):
    return hashlib.sha256(canon(x).encode('utf8')).hexdigest()


def seal_proposal(body):
    """宿主给已复核的提案编号。编号即内容摘要，任何字段变化都会得到新编号。"""
    record = copy.deepcopy(body)
    record['schema'] = PROPOSAL
    record['content_sha'] = _sha(record['content'])
    record.pop('proposal_ref', None)
    record['proposal_ref'] = 'proposal:' + _sha(record)
    return record


def _check_live(kind, side, live, path):
    """现场状态、席位权限和行动方。"""
    need(live['side'] == side, 'wrong_side', path + '.side', '席位不符')
    for k in BLOCKERS:
        need(live[k] is False, k, path + '.' + k, '现场状态不允许正式效果')
    need(live['permission'] in PERMISSION[kind], 'permission_denied', path + '.permission',
         '席位权限不足：{}'.format(live['permission']))
    need(kind != 'execute_one' or live['actor'] == side, 'wrong_side', path + '.actor', '当前不是本方行动')


def _check_record(state, record, path):
    """核对一份凭据与请求、读点、授权、资源和现场是否一致。"""
    spec, context = state['spec'], state['context']
    kind, target, side = spec['kind'], spec['root']['target'], context['caller']['side']
    _keys(record, RECORD, path)
    need(record['schema'] == PROPOSAL and seal_proposal(record) == record, 'unverified_proposal', path,
         '凭据摘要不符')
    need(record['request_id'] == spec['request_id'], 'wrong_request', path + '.request_id', '提案属于另一请求')
    need(record['kind'] == kind, 'wrong_effect', path + '.kind', '提案效果与根请求不同')
    need(record['target'] == target, 'scope_expansion', path + '.target', '提案目标不是根目标')

    # 读点
    read = record['read']
    _shape('context', read)
    need(read['caller'] == context['caller'], 'identity_changed', path + '.read.caller', '身份、代次或阵营已变化')
    for k in sorted(context):
        need(read[k] == context[k], 'stale', path + '.read.' + k, '提案与请求的读点不一致', 'stale')

    # 实际改动范围，由内容得出，不采信自报
    content, changes = record['content'], record['changes']
    if kind == 'execute_one':
        need(isinstance(content, dict) and content.get('kind') == 'EXECUTE' and content.get('mode') == 'batch'
             and content.get('by') == 'executor' and content.get('batch'), 'wrong_effect', path + '.content',
             '只允许单个执行批次')
        from scoped_select import DRAFT
        need('id' in content or set(content) <= DRAFT, 'unverified_proposal', path + '.content',
             '没有正式指令号的提案不能自带其他指令字段')
        actual = [content.get('item')]
        need(content.get('snapshot') == read['point']['snapshot'] and content.get('clock') == read['point']['clock'],
             'stale', path + '.content', '批次起点或时钟不是当前读点', 'stale')
    else:
        need(isinstance(content, dict) and set(content) in ({'plans'}, {'plans', 'instruction', 'report'})
             and isinstance(content['plans'], dict) and content['plans'], 'wrong_effect', path + '.content',
             '只允许计划发布')
        actual = sorted(content['plans'])
        if 'report' in content:
            _check_plan(content, target, read, path + '.content')
    need(changes == actual and target in actual, 'scope_expansion', path + '.changes', '自报范围与实际改动不符')
    outside = [k for k in actual if k not in spec['allow']['targets']]
    need(not outside, 'scope_expansion', path + '.changes', '超出请求范围：{}'.format(outside))

    # 授权与资源
    grant = record['grant']
    _keys(grant, GRANT, path + '.grant')
    need(grant['id'] == spec['grant_id'], 'wrong_grant', path + '.grant.id', '不是本请求的授权')
    need(grant['revoked'] is None, 'grant_revoked', path + '.grant.revoked', '授权已撤销')
    need(grant['side'] == side, 'wrong_side', path + '.grant.side', '授权属于另一席位')
    clock = read['point']['clock']
    need(all(isinstance(grant[k], list) and len(grant[k]) == 2 and all(type(v) is int for v in grant[k])
             for k in ('start', 'end')), 'unverified_proposal', path + '.grant', '授权时限格式有误')
    need(grant['start'] <= [clock['turn'], clock['sop']] <= grant['end'], 'grant_expired', path + '.grant.end',
         '当前时点不在授权期内')
    need(isinstance(grant['items'], list), 'unverified_proposal', path + '.grant.items', '授权范围格式有误')
    outside = [k for k in actual if k not in grant['items']]
    need(not outside, 'scope_expansion', path + '.grant.items', '需扩大授权：{}'.format(outside))
    cost, left = record['cost'], grant['left']
    need(all(isinstance(x, dict) and all(type(v) is int and v >= 0 for v in x.values()) for x in (cost, left)),
         'unverified_proposal', path + '.cost', '资源须为非负整数')
    need(all(v <= left.get(k, -1) for k, v in cost.items()), 'over_budget', path + '.cost', '资源用量超出授权余额')

    # 现场
    live = record['live']
    _keys(live, LIVE, path + '.live')
    _check_live(kind, side, live, path + '.live')
    need(live['open_id'] == read['open_id'], 'stale', path + '.live.open_id', '正式待办已变化', 'stale')
    if kind == 'execute_one':
        # 两者均为空表示须先经 D-S.admit_one 取得正式指令，见 execute_batch
        need(live['open_id'] == content.get('id'), 'formal_busy', path + '.live.open_id', '正式待办不是这条批次')
    else:
        need(live['open_kind'] not in LANDING, 'formal_busy', path + '.live.open_kind', '有在途的正式批次')


def _plan_bodies(ins, report):
    """这份答复实际会写的计划 {计划键: 内容}。方向台答复是联合 L3，一次重写全部方向，不能只发布其中一个。"""
    if set(report) == {'reply'}:
        rows = report['reply'].get('directions') if isinstance(report['reply'], dict) else None
        need(isinstance(rows, dict) and rows, 'invalid_report', 'report.reply.directions', '方向台答复没有方向')
        return {'L3:' + k: v for k, v in rows.items()}
    need('proposal' in report and set(report) <= PLAN_REPORT and report['proposal'] is not None, 'invalid_report',
         'report', '计划答复只收 ' + '、'.join(sorted(PLAN_REPORT)) + '，且须有 proposal')
    return {ins['focus']: report['proposal']}


def _check_plan(content, target, read, path):
    """计划表须与答复逐项一致，答复须属于根目标的那条正式 MODEL 指令。"""
    ins, report = content['instruction'], content['report']
    need(isinstance(ins, dict) and ins.get('kind') == 'MODEL' and isinstance(report, dict), 'wrong_effect',
         path + '.instruction', '只接受正式 MODEL 指令的计划答复')
    need(ins.get('focus') == target, 'scope_expansion', path + '.instruction.focus', '正式指令问的不是根目标')
    need(ins.get('id') == read['open_id'] and ins.get('snapshot') == read['point']['snapshot']
         and ins.get('clock') == read['point']['clock'], 'stale', path + '.instruction', '指令不属于当前读点', 'stale')
    bodies = _plan_bodies(ins, report)
    need({k: v.get('body') if isinstance(v, dict) else None for k, v in content['plans'].items()} == bodies,
         'scope_expansion', path + '.plans', '计划表与答复的实际改动不符')


def prepare_effect(state, view, proposal_ref):
    """返回 Effect={kind,proposal_ref,grant_id}。不调用宿主，不改输入。"""
    spec = _formal_root(state)
    _shape('view', view)
    need(isinstance(proposal_ref, str) and REF.match(proposal_ref), 'unverified_proposal', 'proposal_ref',
         '不是宿主签发的提案编号')
    need(proposal_ref in view['evidence'], 'unverified_proposal', 'proposal_ref', '宿主没有保存这份提案')
    path = 'view.evidence.' + proposal_ref
    record = view['evidence'][proposal_ref]
    _check_record(state, record, path)
    need(record['proposal_ref'] == proposal_ref, 'unverified_proposal', path, '提案编号与凭据不符')

    context = state['context']
    need(view['rules'].get('rules_rev') == context['rules_rev'], 'stale', 'view.rules.rules_rev', '规则版本已变化',
         'stale')
    # View 只含白名单目标。context.plans 另有上级计划，其版本已由凭据的 read 与请求读点逐项核对
    for key in sorted(set(context['plans']) & set(view['plans'])):
        plan = view['plans'][key]
        need(isinstance(plan, dict) and plan.get('version') == context['plans'][key], 'stale', 'view.plans.' + key,
             '计划版本已变化', 'stale')
    table = 'items' if spec['kind'] == 'execute_one' else 'plans'
    for key in record['changes']:
        need(key in view[table], 'unknown_target', 'view.{}.{}'.format(table, key), '目标不在可见范围内')

    effect = dict(kind=spec['kind'], proposal_ref=proposal_ref, grant_id=spec['grant_id'])
    pending = state['pending']
    need(pending is None or pending['command'] == dict(kind='effect', data=effect), 'pending', 'state.pending',
         '局部请求尚有其他待办')
    return effect



def _trial_reserve(authority, grant_id, ins, state=None):
    """在授权账副本上跑原 Authority.reserve，得到真实判定而不占用额度。返回 (授权, 余额, 费用)。

    state 只供草案使用：以这份状态副本代替正式状态，正式库不变。
    """
    quoted = {}

    def quote(i):
        quoted.update(authority.quote(i))
        return quoted

    with tempfile.TemporaryDirectory() as tmp:
        trial = copy.copy(authority)
        trial.path, trial.quote = str(Path(tmp) / 'grants.sqlite'), quote
        if state is not None:
            trial.rt = SimpleNamespace(sch=SimpleNamespace(s=state, load=lambda: None))
        with closing(sqlite3.connect(Path(authority.path).resolve().as_uri() + '?mode=ro', uri=True)) as src, \
                closing(sqlite3.connect(trial.path)) as dst:
            dst.executescript('\n'.join(src.iterdump()))
        try:
            trial.reserve(grant_id, copy.deepcopy(ins))
        except (ValueError, KeyError, TypeError) as e:
            raise EffectError('grant_refused', 'state.spec.grant_id', str(e))
        with closing(sqlite3.connect(trial.path)) as db:
            body, revoked = db.execute('select body,revoked from director_grant where id=?', (grant_id,)).fetchone()
            used = db.execute('select cost from director_use where grant_id=? and instruction<>?',
                              (grant_id, ins['id'])).fetchall()
    grant = json.loads(body)
    left = dict(grant['caps'])
    for row in used:
        for k, v in json.loads(row[0]).items():
            left[k] -= v
    return dict(grant, revoked=revoked), left, dict(quoted['cost'])


def _match_formal(s, context):
    """宿主捕获的读点须与正式调度状态一致。"""
    opened, point = s['open'], context['point']
    need(context['caller']['side'] == s['side'], 'wrong_side', 'context.caller.side', '席位不符')
    actual = dict(game_id=s['links'].get('session') or s['game'], branch=s['branch'], snapshot=s['snapshot'],
                  clock={k: s['clock'][k] for k in ('turn', 'sop', 'first')})
    if s.get('startup'):
        actual['seal'] = s['startup']['seal']
    for k in sorted(actual):
        need(point[k] == actual[k], 'stale', 'context.point.' + k, '与正式局面不符', 'stale')
    need(context['open_id'] == opened['id'], 'stale', 'context.open_id', '与正式局面不符', 'stale')
    for key, version in sorted(context['plans'].items()):
        need(s['plans'].get(key, {}).get('version') == version, 'stale', 'context.plans.' + key, '计划版本已变化',
             'stale')


def _live(rt, s, kind, session_root):
    """现场状态、席位登记与封存。不通过即抛错。"""
    opened = s['open']
    live = dict(side=s['side'], permission=s['permission'], actor=rt.sch.actor(), open_id=opened['id'],
                open_kind=opened['kind'], paused=bool(rt.book.paused()))
    live.update({k: bool(s.get(k)) for k in BLOCKERS if k != 'paused'})
    _check_live(kind, s['side'], live, 'runtime')
    from host_adapter.seat import check_session, startup_for
    try:
        startup_for(s)
        check_session(rt, session_root)
    except ValueError as e:
        raise EffectError('wrong_identity', 'runtime.session', str(e))
    return live


def draft_batch(context, item, batch, report=None):
    """还没有正式指令时的提案内容。report 只收 D-S 的 BATCH_REPORT，事项尚未核准时随准入交原核算。"""
    out = dict(kind='EXECUTE', mode='batch', by='executor', item=item, batch=copy.deepcopy(batch),
               snapshot=context['point']['snapshot'], clock=dict(context['point']['clock']))
    return out if report is None else dict(out, report=copy.deepcopy(report))


def root_gaps(history):
    """根提案引用了不完整的工具结果时，advance 只把缺口记在审计里。history 取自 scoped_store.history(key)。"""
    for row in reversed(history):
        if any(a['kind'] == 'reply' and a['reason'] == 'root_proposed' for a in row['audit']):
            return [ref for a in row['audit'] if a['kind'] == 'evidence_gap' for ref in a['refs']]
    return []


def review_batch(rt, state, approved, authority, context, session_root=None, history=None):
    """复核一个执行批次，返回凭据。只读正式状态，不提交，不占额度。

    approved 是宿主保存的完整正式指令，或 draft_batch 的草案。context 是宿主此刻重新捕获的读点。计划发布用 review_plan。
    草案须另给 history（见 root_gaps），依据有缺口时不予通过。批次是否合规由准入时的原核算判断，这里不提前跑核算工具。
    """
    spec = _formal_root(state)
    need(spec['kind'] == 'execute_one', 'wrong_effect', 'state.spec.kind', '本函数只复核单批执行')
    need(authority.rt is rt, 'wrong_grant', 'authority', '授权账不属于这盘对局')
    _shape('context', context)
    rt.sch.load()
    seq, s = rt.sch.seq, copy.deepcopy(rt.sch.s)
    need(s, 'stale', 'runtime.state', '没有正式对局', 'stale')
    if isinstance(approved, dict) and 'id' not in approved:
        return _review_draft(rt, state, s, seq, approved, authority, context, session_root, history)
    opened = s['open']
    need(opened, 'admission_required', 'runtime.open', '没有正式指令，须先经 D-S.admit_one 准入', 'held')
    need(opened == approved, 'formal_busy', 'runtime.open', '正式待办不是这条批次')

    _match_formal(s, context)
    item = s['items'].get(opened.get('item')) or {}
    need(item.get('cleared') and item.get('batch') == opened.get('batch'), 'unverified_proposal', 'runtime.items',
         '批次未经正式核算')
    live = _live(rt, s, spec['kind'], session_root)     # 先报现场原因，不进授权账
    return _batch_record(rt, state, seq, opened, context, live,
                         _trial_reserve(authority, spec['grant_id'], opened))


def _review_draft(rt, state, s, seq, draft, authority, context, session_root, history):
    """草案的凭据固定写 open_id=None。由它准入的指令打开后再复核，得到的仍是同一编号，不换成新指令号。"""
    from scoped_select import _same_batch
    need(s['open'] is None or draft and _same_batch(s['open'], draft), 'formal_busy', 'runtime.open',
         '正式待办是 {}，不是这条批次'.format(s['open'] and s['open']['id']))
    if history is None:
        raise EffectBlocked('history_missing', 'history', '没有给出请求的审计记录，无法核对提案依据，未执行')
    gaps = root_gaps(history)
    need(not gaps, 'evidence_gap', 'history', '提案所引工具结果不完整：' + '；'.join(gaps), 'held')
    now = dict(s, open=dict(id=None, kind=None))
    _match_formal(now, context)
    need(draft.get('snapshot') == context['point']['snapshot'] and draft.get('clock') == context['point']['clock'],
         'stale', 'draft', '批次起点或时钟不是当前读点', 'stale')
    live = _live(rt, now, 'execute_one', session_root)
    ins = dict({k: v for k, v in draft.items() if k != 'report'}, id='draft')      # 只用于在账本副本上报价和试占
    trial = _trial_reserve(authority, state['spec']['grant_id'], ins, dict(s, open=ins))
    return _batch_record(rt, state, seq, draft, context, live, trial)


def _batch_record(rt, state, seq, content, context, live, trial):
    spec, (grant, left, cost) = state['spec'], trial
    rt.sch.load()
    need(rt.sch.seq == seq, 'stale', 'runtime.seq', '复核期间局面已变化', 'stale')
    record = seal_proposal(dict(
        request_id=spec['request_id'], kind=spec['kind'], target=spec['root']['target'], changes=[content.get('item')],
        content=content, read=context, cost=cost, live=live,
        grant=dict(id=spec['grant_id'], side=grant['scope'][2], operation=grant['operation'], items=grant['items'],
                   start=grant['start'], end=grant['end'], revoked=grant['revoked'], left=left)))
    _check_record(state, record, 'review')
    return record


# 宿主侧：计划发布 ------------------------------------------------------------

#   read(grant_id)            → GRANT 各字段。operation 须为 publish，items 为计划键，left 为含 publish 次数的余额
#   reserve(effect, record)   原子占用 record.cost，同一提案不重复占用。不允许时抛 ValueError，且不得留下占用
def _grant_call(grants, name, *args):
    fn = getattr(grants, name, None)
    if not callable(fn):
        raise EffectBlocked('grant_adapter_missing', 'grants.' + name, '宿主没有提供发布授权的复核入口，未发布')
    try:
        return fn(*args)
    except EffectError:
        raise
    except (ValueError, KeyError, TypeError, sqlite3.Error) as e:
        raise EffectError('grant_refused', 'state.spec.grant_id', str(e))


def _check_board(rt, report):
    """用方向台原校验在临时目录试核，正式方案、记忆库和决策账都不动。"""
    import wire
    links = rt.sch.s['links']
    with tempfile.TemporaryDirectory() as tmp:
        reply = Path(tmp) / 'reply.json'
        try:
            wire.write(reply, report['reply'])
            code, _, err = wire.l3('submit', links['plan'], reply, Path(tmp) / 'plan.json')
        except (ValueError, OSError) as e:
            raise EffectError('sources_unreadable', 'runtime.links.plan', str(e), 'held')
    need(code == 0, 'board_rejected', 'report.reply', '方向台没有通过：' + err)


def review_plan(rt, state, draft, grants, context, session_root=None):
    """复核一份计划答复，返回凭据。只读正式状态，不发布，不占额度。

    draft={instruction, report} 由宿主保存：instruction 是完整的正式 MODEL 指令；report 在接了方向台的 L3 为
    {reply: 方向台答复全文}，其余为模型答复中的 proposal、candidate、watch。context 是宿主此刻重新捕获的读点。
    """
    import wire
    spec = _formal_root(state)
    need(spec['kind'] == 'publish', 'wrong_effect', 'state.spec.kind', '本函数只复核计划发布')
    need(isinstance(draft, dict) and set(draft) == {'instruction', 'report'} and isinstance(draft['report'], dict),
         'invalid_report', 'draft', '须给出 instruction 和 report')
    _shape('context', context)
    rt.sch.load()
    seq, s = rt.sch.seq, copy.deepcopy(rt.sch.s)
    need(s, 'stale', 'runtime.state', '没有正式对局', 'stale')
    opened, target, report = s['open'], spec['root']['target'], draft['report']
    need(opened, 'admission_required', 'runtime.open', '没有等待计划答复的正式指令', 'held')
    need(opened == draft['instruction'], 'formal_busy', 'runtime.open', '正式待办不是这份计划的指令')
    need(opened['kind'] == 'MODEL' and target in s['plans'], 'admission_required', 'runtime.open',
         '当前指令不接收模型计划，玩家确定的计划仍由玩家答复', 'held')
    _match_formal(s, context)
    live = _live(rt, s, spec['kind'], session_root)
    need(not rt.sch.owed(target), 'ruling_pending', 'runtime.escalations', '尚有须同时裁决的上报，不能只发布计划',
         'held')

    level = opened['level']
    board = level == 'L3' and bool(s['links'].get('plan'))
    need((set(report) == {'reply'}) == board, 'invalid_report', 'report', '接了方向台的 L3 须用方向台答复，其余不得使用')
    bodies = _plan_bodies(opened, report)
    # 先核范围，超出时不必再送方向台
    outside = sorted(k for k in bodies if k not in spec['allow']['targets'])
    need(not outside, 'scope_expansion', 'report', '超出请求范围：{}'.format(outside))
    need(rt.sch.tool('check:' + level) or rt.sch.tool('check:*') or not board and level in s['trust'],
         'check_missing', 'runtime.tools', '没有登记该层的计划校验', 'held')
    try:
        current = wire.facts(rt.sch)
    except (ValueError, KeyError, OSError, sqlite3.Error) as e:
        raise EffectError('sources_unreadable', 'runtime.links', str(e), 'held')
    need(not current.get('problems') and not wire.effective(rt.sch, current), 'stale', 'runtime.links',
         '方向台或记忆库与调度器尚未同步', 'stale')

    grant = _grant_call(grants, 'read', spec['grant_id'])
    _keys(grant, GRANT, 'grant')
    need(grant['operation'] == 'publish', 'wrong_grant', 'grant.operation', '授权不是计划发布')
    record = seal_proposal(dict(
        request_id=spec['request_id'], kind=spec['kind'], target=target, changes=sorted(bodies),
        content=dict(instruction=opened, report=report, plans={
            k: dict(base=s['plans'].get(k, {}).get('version', 0), body=v) for k, v in bodies.items()}),
        read=context, cost=dict(PLAN_COST), live=live, grant=grant))
    _check_record(state, record, 'review')
    if board:
        _check_board(rt, report)
    rt.sch.load()
    need(rt.sch.seq == seq, 'stale', 'runtime.seq', '复核期间局面已变化', 'stale')
    return record


def publish_ref(proposal_ref):
    return 'publish:' + proposal_ref.split(':')[1]


def _reply_name(proposal_ref):
    return 'scoped-{}.json'.format(proposal_ref.split(':')[1])


def published_receipt(rt, state, effect):
    """只读查这次效果的原回执，没有报回过返回 None。以日志里的提案编号认领，以决策账的核算结论定状态。"""
    rt.sch.load()
    ref, step = effect['proposal_ref'], state['context']['open_id']
    bodies = [json.loads(row[0]) for row in rt.sch.db.execute("select body from journal where kind='report'")]
    given = next((b.get('input') or {} for b in bodies if isinstance(b, dict) and b.get('id') == step), None)
    if not isinstance(given, dict) or not (given.get('scoped') == ref
                                           or Path(str(given.get('reply') or '')).name == _reply_name(ref)):
        return None
    row = rt.sch.db.execute('select outcome from attempt where step=?', (step,)).fetchone()
    # 没有核算结论：原流程已转玩家确认，之后仍可能发布
    status = 'unclear' if row is None else 'confirmed' if row[0] == 'accepted' else 'rejected'
    return dict(status=status, receipt_ref=publish_ref(ref))


def _memory_seq(rt):
    import wire
    path = rt.sch.s['links'].get('memory')
    return wire.mem()[0].get(path)['seq'] if path else None


def publish_plan(rt, state, effect, draft, grants, session_root=None):
    """host.commit 的计划发布实现。返回 Receipt。已报回过的同一效果只返回原回执。

    重核、占用和报回在同一把运行锁内。报回由原调度器在一笔事务里核对状态序号、校验并升版本，局面若已变化整笔回滚。
    """
    import wire
    spec = _formal_root(state)
    _shape('effect', effect)
    need(effect['kind'] == spec['kind'] == 'publish' and effect['grant_id'] == spec['grant_id'], 'wrong_effect',
         'effect', '不是本请求的计划发布')
    ref = effect['proposal_ref']
    need(REF.match(ref), 'unverified_proposal', 'effect.proposal_ref', '不是宿主签发的提案编号')
    try:
        rt.book.lock()
    except ValueError as e:
        raise EffectError('runtime_busy', 'runtime.lock', str(e), 'held')
    try:
        done = published_receipt(rt, state, effect)
        if done:
            return done
        record = review_plan(rt, state, draft, grants, state['context'], session_root)
        need(record['proposal_ref'] == ref, 'stale', 'effect.proposal_ref', '提案、计划版本、授权或现场已变化', 'stale')
        seq, ins, report = rt.sch.seq, record['content']['instruction'], record['content']['report']
        reply = None
        if 'reply' in report:                          # 落盘的是凭据里的全文，不用调用方留下的文件
            reply = Path(rt.sch.s['links']['work']) / ins['id'] / _reply_name(ref)
            try:
                reply.parent.mkdir(parents=True, exist_ok=True)
                if not reply.exists():
                    wire.write(reply, report['reply'])
                same = wire.read(reply) == report['reply']
            except (ValueError, OSError) as e:
                raise EffectError('reply_not_saved', 'runtime.work', str(e), 'held')
            need(same, 'unverified_proposal', 'runtime.work', '已有同名答复但内容不同')
        memory = _memory_seq(rt)
        _grant_call(grants, 'reserve', copy.deepcopy(effect), copy.deepcopy(record))
        need(rt.sch.seq == seq, 'stale', 'runtime.seq', '占用授权期间局面已变化', 'stale')
        try:
            if reply:
                wire.report_l3(rt.sch, reply)
            else:
                rt.sch.report(dict(copy.deepcopy(report), id=ins['id'], input=dict(scoped=ref)))
        except Exception:                              # 是否已生效只看正式账，不看异常
            pass
        done = published_receipt(rt, state, effect)
        if done:
            return done
        # 调度器已整笔回滚。方向台可能已先写记忆库，那时不能说没有任何改动
        return dict(status='rejected' if _memory_seq(rt) == memory else 'unclear', receipt_ref=publish_ref(ref))
    finally:
        rt.book.unlock()


# 宿主侧：单批执行 ------------------------------------------------------------
# 提案编号与正式指令号的对应记在 <run.sqlite>.effects.sqlite，在运行锁内、占用授权之前写入。

def execute_ref(proposal_ref):
    return 'execute:' + proposal_ref.split(':')[1]


def _effects_path(authority):
    return Path(str(authority.rt.db) + '.effects.sqlite')


def _rows(path, sql, *args):
    """只读查询。库还不存在时视为没有记录，不新建。"""
    path = Path(path).resolve()
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        return db.execute(sql, args).fetchall()


# scoped_follow 记执行时有没有登记影响判定。收尾的进程可能没有登记，不能因此当成不需要。
UNFINISHED = '尚未确认记忆同步和影响判定已完成'       # 执行前先写下，正常返回后才清除，进程退出时会留下
MEMORY_FAILED, SYNC_LEFT = 'memory_sync_failed', 'formal_sync'      # note 的开头：Runtime.loop 的原因；调度器还没有同步


def _note(authority, ref, note):
    with closing(sqlite3.connect(str(_effects_path(authority)))) as db, db:
        db.execute('update scoped_execution set note=? where proposal_ref=?', (note and note[:500], ref))


def _owes_impact(authority, ref):
    """这次执行要不要影响判定。旧记录没有写，返回 None，按需要处理。"""
    path = _effects_path(authority)
    if not _rows(path, "select 1 from sqlite_master where name='scoped_follow'"):
        return None
    row = _rows(path, 'select impact from scoped_follow where proposal_ref=?', ref)
    return bool(row[0][0]) if row else None


def _memory_behind(rt, done):
    """记忆库没有收下这一批时返回原因，已收下、没有登记记忆库或这一批什么也没有做时为空。只读。

    终盘指纹可能与起点相同，单凭它不能说明没有批次要收，所以有事件就要核。"""
    import wire
    path, report = rt.sch.s['links'].get('memory'), done['report'] or {}
    end, events = report.get('snapshot'), set(report.get('events') or [])
    if not path or done['status'] != 'confirmed' or end is None or end == done['instruction']['snapshot'] and not events:
        return ''
    try:
        m = wire.mem()[0].get(path)
        ok = end in [b.get('vsav') for b in m['batches']] and events <= set(m['actions'])
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as e:
        return '记忆库读不出，不能确认已同步：{}'.format(e)
    return '' if ok and (rt.sch.s['snapshot'] != end or m['snapshot'] == end) else '记忆库还没有收下这一批'


def _last_behind(authority):
    """上一次局部执行的批次还没有进记忆库、而且仍可补时返回原因。只读。

    盘面指纹变了的，捕获读点时就会发现两边不同。指纹没变的那里看不出来，再执行一批之后就补不上了，所以准入前另核。"""
    row = _rows(_effects_path(authority), 'select proposal_ref,instruction from scoped_execution order by rowid desc limit 1')
    use = row and _used(authority, row[0][1])
    done = use and _execution(authority, dict(proposal_ref=row[0][0], grant_id=use[0][0]))
    if not done or (done['report'] or {}).get('snapshot') != authority.rt.sch.s['snapshot']:
        return ''
    return _memory_behind(authority.rt, done)


def _sync_handed(rt, done):
    """经交回入账的批次没有走 Runtime 的回执入口，在此补上同一步记忆同步。sync_confirmed 只认原指令的回执，接不上。
    source 已由原核验器核过。返回没有同步的原因。须持有运行锁。"""
    import wire
    source = (done['report'] or {}).get('source')
    if not done['handed'] or not source or not _memory_behind(rt, done):
        return ''
    try:
        wire.after_receipt(rt.sch, done['instruction']['snapshot'], source)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as e:
        return MEMORY_FAILED + '：{}'.format(e)
    return ''


def _unfinished(authority, effect, done):
    """此刻仍未完成的后续步骤，都完成时为空。以 note 为准，记忆库另看现场。"""
    note, behind = done['note'] or '', _memory_behind(authority.rt, done)
    if note.startswith(MEMORY_FAILED) and not behind:
        rest = '调度器同步' if _owes_impact(authority, effect['proposal_ref']) is False else '影响判定和调度器同步'
        return '记忆库已补齐，{}尚未完成'.format(rest)
    return note or behind


def _sync_formal(rt):
    """方向台、记忆库 → 调度器，只同步，不取下一条指令。须持有运行锁。返回未完成的原因。

    完整循环在取每条指令之前做这一步。局部执行不取下一条，不在这里做的话，下一份局部请求的准入会一直是 stale。
    """
    import wire
    s = rt.sch.s
    if not rt.linked or s['open'] or s['frozen'] or s['confirm']:
        return ''
    if rt.book.paused():
        return SYNC_LEFT + '_skipped：对局已暂停，方向台和记忆库尚未同步进调度器'
    try:
        bad = (wire.sync(rt.sch) or {}).get('problems')
    except Exception as e:                             # 落子已经生效，这里出错只能留待收尾
        return SYNC_LEFT + '_failed：{}: {}'.format(type(e).__name__, e)
    return SYNC_LEFT + '_failed：' + '；'.join(bad) if bad else ''


def _after(authority, effect, why):
    """执行或恢复的一步返回后写 note。why 是没有做完的原因；有原因时不同步，下一份请求会被拦到收尾之后。
    没有报错不等于记忆库已收下这一批，清除提示前到记忆库里核一次。"""
    rt, ref = authority.rt, effect['proposal_ref']
    owes = _owes_impact(authority, ref)
    if why.startswith(MEMORY_FAILED) and owes is not False:
        why = why[:400] + '；影响判定因此没有做'        # Runtime.loop 在同步失败处直接返回
    elif not why and owes and rt.impact is None:
        why = '影响判定没有做：本进程没有登记影响判定'
    if not why:
        try:
            rt.book.lock()
        except ValueError as e:
            why = SYNC_LEFT + '_failed：{}'.format(e)
        else:
            try:
                done = _execution(authority, effect)   # 顺带重读正式状态
                behind = done and _memory_behind(rt, done)
                why = MEMORY_FAILED + '：' + behind if behind else _sync_formal(rt)
            finally:
                rt.book.unlock()
    _note(authority, ref, why or None)


def _used(authority, instruction):
    return _rows(authority.path, 'select grant_id,cost from director_use where instruction=?', instruction)


class _Claim(object):
    """交给 execute_one 的授权账。execute_one 在运行锁内、调用执行器之前调用 reserve，对应关系在这里先落盘。"""

    def __init__(self, authority, effect, record):
        self.rt, self.authority, self.effect, self.record, self.refused = authority.rt, authority, effect, record, None

    def reserve(self, grant_id, ins):
        ref, book = self.effect['proposal_ref'], copy.copy(self.authority)
        read, native = self.record['read'], self.authority.quote

        def quote(i):
            quoted = native(i)
            need(quoted['cost'] == self.record['cost'], 'stale', 'grant.cost', '报价与提案不同', 'stale')
            return quoted
        book.quote = quote
        try:
            _match_formal(dict(self.rt.sch.s, open=dict(id=read['open_id'])), read)
            need(not _used(book, ins['id']), 'already_issued', 'grant', '本条执行已占用授权，须先核对原回执', 'held')
            with closing(sqlite3.connect(str(_effects_path(book)))) as db, db:
                db.execute('create table if not exists scoped_execution(proposal_ref text primary key, '
                           'instruction text unique, body text, note text)')
                db.execute('insert or replace into scoped_execution values(?,?,?,?)',
                           (ref, ins['id'], canon(ins), UNFINISHED))
                db.execute('create table if not exists scoped_follow(proposal_ref text primary key, impact integer)')
                db.execute('insert or replace into scoped_follow values(?,?)', (ref, int(self.rt.impact is not None)))
            self.rt.book.save()                        # 恢复时据此判断执行器是否调用过，不能缺
            book.reserve(grant_id, ins)
        except EffectError as e:
            self.refused = e
            raise
        except (ValueError, KeyError, TypeError) as e:
            self.refused = EffectError('grant_refused', 'state.spec.grant_id', str(e))
            raise


def _execution(authority, effect):
    """只读取出这次效果的执行情况，没有动用过执行器时返回 None。"""
    rt = authority.rt
    row = _rows(_effects_path(authority), 'select body,note from scoped_execution where proposal_ref=?',
                effect['proposal_ref'])
    if not row:
        return None
    ins, note = json.loads(row[0][0]), row[0][1]
    use = _used(authority, ins['id'])
    if not use or use[0][0] != effect['grant_id']:
        return None
    rt.sch.load()
    s, report, wait, given = rt.sch.s, None, ins['id'], {}
    for kind, body in rt.sch.db.execute("select kind,body from journal where kind in ('report','instruction') order by n"):
        body = json.loads(body)
        if kind == 'report':
            given[body.get('id')] = body
        elif body.get('kind') == 'RECOVER' and body['frozen']['instruction']['id'] == ins['id']:
            wait = body['id']                          # 进入过恢复流程的，以最后一次恢复的结论为准
    report = given.get(wait)
    held = [k for k in ('frozen', 'confirm') if s[k] and (s[k].get('instruction') or {}).get('id') == ins['id']]
    clear = report and not held and report.get('status') in RECEIPT_STATUS
    if clear and wait != ins['id'] and report['status'] == 'confirmed':
        clear = set(report.get('events') or []) <= set(s['seen_events'])
    handed = False                                     # 结论是经玩家交回入账的，原指令自己没有入账的回执
    if not held and (not clear or report['status'] == 'unclear'):
        told = _handed_back(authority, effect['proposal_ref'], s['seen_events'])
        clear, report, handed = bool(told), told or report, bool(told)
    return dict(status=report['status'] if clear else 'unclear', instruction=ins, cost=json.loads(use[0][1]),
                report=report, held=held, note=note, handed=handed)


def _told(authority, ref):
    """这次效果留存的人工结论 (核证记录, 回执)，没有时为 None。只说明有人这样说过，是否算数看正式账。"""
    path = _effects_path(authority)
    if not _rows(path, "select 1 from sqlite_master where name='scoped_verdict'"):
        return None
    row = _rows(path, 'select body,receipt from scoped_verdict where proposal_ref=?', ref)
    return (json.loads(row[0][0]), json.loads(row[0][1])) if row else None


def _handed_back(authority, ref, seen):
    """经接管交回入账的结论，返回其回执。只有正式账已记下这份结论的编号，或已记下它的全部事件，才算数。"""
    told = _told(authority, ref)
    if not told:
        return None
    record, receipt = told
    events = set(receipt.get('events') or [])
    booked = record['conclusion'] == 'landed' and events and events <= set(seen)
    return receipt if booked or _mark(record) in seen else None


def executed_receipt(authority, effect):
    """只读查这次效果的原回执，没有动用过执行器时返回 None。结论取自正式日志与授权账，不看进程内变量。"""
    done = _execution(authority, effect)
    return done and dict(status=done['status'], receipt_ref=execute_ref(effect['proposal_ref']))


def execution_answer(authority, effect):
    """已执行效果的交还内容，符合 Answer，供 Result.answer 使用。待决选择只列出行动方和名称，不代为答复。"""
    done = _execution(authority, effect)
    need(done, 'not_executed', 'effect.proposal_ref', '这次效果没有执行过')
    s, ins, report = authority.rt.sch.s, done['instruction'], done['report'] or {}
    todo = []
    if s['pending']:
        todo.append('当前待决：{} 选择 {}'.format(s['pending'].get('actor'), s['pending'].get('choice')))
    if done['status'] == 'unclear':
        todo.append('回执待玩家确认' if done['held'] == ['confirm'] else '结果未核清，只能核对原批次')
    left = _unfinished(authority, effect, done)
    if left:
        todo.append('执行后仍有未完成的步骤：' + left)
    text = dict(confirmed='已执行这一个批次并交还。', rejected='执行器拒绝了这一批次。', retry='执行器要求重试，本请求不再重发。',
                unclear='批次结果未核清，授权保持占用。')
    values = dict(status=done['status'], instruction=ins['id'], item=ins['item'], authorized=done['cost'],
                  snapshot=s['snapshot'], events=report.get('events') or [])
    told = _told(authority, effect['proposal_ref'])
    if told and WANT.get(told[0]['conclusion']) == done['status']:
        text = dict(confirmed='人工核证这一个批次已生效，已入正式账。', rejected='人工核证这一个批次没有生效，已入正式账。')
        values['verdict'] = told[0]['verdict_ref']
    return dict(summary=text[done['status']], values=values, evidence=[execute_ref(effect['proposal_ref'])], costs=[],
                unresolved=todo)


def _judge(rt, done):
    """用原钩子对原回执补做影响判定。同一盘面重复判定不会重复失效。返回未完成的原因。"""
    s, ins, report = rt.sch.s, done['instruction'], done['report']
    if rt.impact is None:
        return '影响判定没有做：本进程没有登记影响判定'
    if s['open'] or s['frozen'] or s['confirm'] or s['snapshot'] != (report.get('snapshot') or ins['snapshot']):
        return '影响判定没有做：正式流程已在办理别的事项，或盘面已不是这一批的终盘'
    booked = ins['id']
    if done['handed']:                                                           # 观测点是那次交回
        events = set(report.get('events') or [])
        booked = next(b['id'] for b, in rt.sch.db.execute("select body from journal where kind='report' order by n desc")
                      for b in [json.loads(b)] if b.get('handback') and events <= set(b.get('events') or []))
    got = rt.judge_impact(booked)                                                # Runtime 的公开补做入口，幂等
    if got['state'] in ('done', 'not_needed'):
        return ''
    reason = got.get('reason') or got['state']
    return 'impact_failed：{}'.format(reason) if got['state'] == 'failed' else '影响判定没有做：{}'.format(reason)


def close_execution(authority, effect, mutex, session_root=None):
    """收尾入口：执行已有结论而后续步骤没有做完时由宿主调用，可重复调用。返回此刻的 execution_answer。

    依次核实记忆库已收下这一批、补做影响判定、把来源同步进调度器，都完成才清除提示，否则写明还差哪一步。
    记忆库落后时先用 host_adapter.bindings.sync_confirmed 补齐。只有经人工定论交回入账的批次由本函数按其回执补同步。不执行批次、不占授权、不领取指令，
    不改已存的 Result。mutex 同 recover_batch。抛 EffectError 时提示保持原样。
    """
    from host_adapter.seat import check_session, startup_for
    _shape('effect', effect)
    rt, ref = authority.rt, effect['proposal_ref']
    if not callable(mutex):
        raise EffectBlocked('mutex_missing', 'mutex', '宿主没有提供同盘互斥，未收尾')
    with mutex():
        try:
            rt.book.lock()
        except ValueError as e:
            raise EffectError('runtime_busy', 'runtime.lock', str(e), 'held')
        try:
            done = _execution(authority, effect)
            need(done, 'not_executed', 'effect.proposal_ref', '这次效果没有执行过')
            need(done['status'] != 'unclear', 'execution_unclear', 'effect.proposal_ref', '结果未核清，先核对原批次', 'held')
            need(not rt.book.paused(), 'paused', 'runtime.paused', '对局已暂停，未收尾', 'held')
            try:
                startup_for(rt.sch.s)
                check_session(rt, session_root)
            except ValueError as e:
                raise EffectError('wrong_identity', 'runtime.session', str(e))
            note = done['note'] or ''
            _sync_handed(rt, done)
            why = _memory_behind(rt, done)
            if why:
                why = note or MEMORY_FAILED + '：' + why    # 原因照旧，已写有被跳过的步骤
            else:
                if note and not note.startswith(SYNC_LEFT) and (
                        note.startswith('impact_failed') or _owes_impact(authority, ref) is not False):
                    why = _judge(rt, done)
                why = why or _sync_formal(rt)
            if why[:500] != note:                      # 没有变化时不写，重复调用不改动任何文件
                _note(authority, ref, why or None)
            return execution_answer(authority, effect)
        finally:
            rt.book.unlock()


def _ready_to_execute(rt):
    """准入会留下正式待办，所以先确认执行器和运行额度可用。"""
    need(len([p for p in rt.handlers.get('EXECUTE', []) if rt.usable(p)]) == 1, 'no_executor', 'runtime.handlers',
         '没有唯一可用的执行器，未准入也未执行', 'held')
    used, lim = rt.book.d['totals'], rt.limits
    out = [k for k in ('steps', 'tools', 'seconds') if lim.get(k) is not None and lim[k] <= 0
           or lim.get('total_' + k) is not None and used[k] >= lim['total_' + k]]
    need(not out and rt.book.d['idle'] < lim['idle'], 'runtime_limit', 'runtime.limits',
         '运行额度用完或已停滞：' + '、'.join(out or ['idle']), 'held')


def execute_batch(rt, state, effect, approved, authority, guard, mutex, session_root=None, history=None):
    """host.commit 的单批执行实现。返回 Receipt。同一效果动用过执行器就只返回原回执，不再执行。

    approved、history 同 review_batch。guard 即 host.guard。mutex() 返回 R4 的同盘互斥（上下文管理器），须把两席和完整循环都
    挡在外面：准入与执行之间运行锁会短暂放开，其间完整循环若取走这条指令，就会绕过本次授权。缺少时阻塞。
    调用时不得持有 rt.book.lock()，admit_one 和 execute_one 各自取放。抛 EffectError 时确定没有动用执行器。
    """
    from host_adapter.staff import execute_one
    from scoped_select import _same_batch, admit_one
    spec = _formal_root(state)
    _shape('effect', effect)
    need(effect['kind'] == spec['kind'] == 'execute_one' and effect['grant_id'] == spec['grant_id'], 'wrong_effect',
         'effect', '不是本请求的单批执行')
    ref, grant_id = effect['proposal_ref'], effect['grant_id']
    need(REF.match(ref), 'unverified_proposal', 'effect.proposal_ref', '不是宿主签发的提案编号')
    need(authority.rt is rt, 'wrong_grant', 'authority', '授权账不属于这盘对局')
    if not callable(mutex):
        raise EffectBlocked('mutex_missing', 'mutex', '宿主没有提供同盘互斥，未准入也未执行')
    with mutex():
        done = executed_receipt(authority, effect)
        if done:
            return done
        record = review_batch(rt, state, approved, authority, state['context'], session_root, history)
        need(record['proposal_ref'] == ref, 'stale', 'effect.proposal_ref', '提案、授权余额或现场已变化', 'stale')
        behind = _last_behind(authority)
        need(not behind, 'memory_unsynced', 'runtime.links.memory', '上一批还没有同步进记忆库，先收尾：' + behind, 'stale')
        if rt.book.path.is_file():
            _fresh(rt)
        _ready_to_execute(rt)

        def check_grant(_, ins):
            need(_trial_reserve(authority, grant_id, ins)[2] == record['cost'], 'stale', 'grant.cost', '报价与提案不同',
                 'stale')
        out = admit_one(SimpleNamespace(guard=guard, proposal=lambda _: record, formal_runtime=lambda: rt,
                                        check_grant=check_grant, session_root=session_root),
                        copy.deepcopy(state['context']['point']), ref, grant_id)
        need(out['status'] == 'ready', out['reason'], 'admit_one', out['detail'] or out['reason'], out['status'])
        ins = out['instruction']
        need(_same_batch(ins, record['content']), 'proposal_mismatch', 'admit_one', '准入的指令不是这份提案', 'stale')

        claim, why = _Claim(authority, effect, record), ''
        try:
            got = execute_one(rt, 'director', ins, claim, grant_id, session_root)
            if got.get('state') != 'returned':
                why = '：'.join(str(got[k]) for k in ('reason', 'error') if got.get(k))
        except Exception as e:                         # 是否已生效只看正式账，不看异常
            why = '{}: {}'.format(type(e).__name__, e)
        done = executed_receipt(authority, effect)
        if done:
            _after(authority, effect, why)             # 例如回执已入账但记忆库没有同步
            return done
        e = claim.refused or EffectError('execution_refused', 'execute_one', why, 'held')
        raise EffectError(e.code, e.path, '{}。没有执行，正式指令 {} 仍待办理'.format(e.detail, ins['id']), e.status)


# 提交 -------------------------------------------------------------------
def effect_ref(effect):
    """这次效果的 commit_ref，与各回执的 receipt_ref 相同。"""
    return (publish_ref if effect['kind'] == 'publish' else execute_ref)(effect['proposal_ref'])


@contextlib.contextmanager
def _unverified():
    """其间的拒绝不说明原提交有没有生效。"""
    try:
        yield
    except Unverified:
        raise
    except EffectError as e:
        raise Unverified(e.code, e.path, e.detail, e.status)


def _receipt(body, path):
    need(isinstance(body, dict) and set(body) == {'status', 'receipt_ref'} and body['status'] in RECEIPT_STATUS
         and isinstance(body['receipt_ref'], str) and body['receipt_ref'], 'invalid_receipt', path, '回执格式有误')
    return dict(body)


def _submit(host, state, effect):
    """只转交一次并交还回执。之后生成的事项留在正式议程，不在这里领取。"""
    try:
        return _receipt(host.commit(copy.deepcopy(effect), copy.deepcopy(state['context'])), 'host.commit')
    except EffectError as e:
        if e.code != 'invalid_receipt':                # 报回或执行之前的拒绝，确定没有生效
            raise
    except Exception:
        pass
    return dict(status='unclear', receipt_ref=effect_ref(effect))          # 已转交但结果不明，不得重发


def _callback(host, name):
    fn = getattr(host, name, None)
    if not callable(fn):
        raise EffectBlocked('host_callback_missing', 'host.' + name, '宿主没有提供该回调，未提交')
    return fn


def _guard(guard, action, point, caller):
    """R0 登记处须放行这次效果和读点，且现行身份就是请求的身份。"""
    try:
        current = guard(action, copy.deepcopy(point))
    except (ValueError, PermissionError) as e:
        raise EffectError('identity_refused', 'host.guard', str(e))
    need(isinstance(current, dict) and current.get('caller') and current.get('action') == action
         and current.get('point') == point, 'identity_refused', 'host.guard', '登记处没有放行这次效果和读点')
    need(current['caller'] == caller, 'identity_changed', 'host.guard.caller', '身份、代次或阵营已变化')


def commit_once(host, state, effect, call=None):
    """返回 Receipt={status,receipt_ref}。提交前的拒绝抛 EffectError。已有原回执而身份不符时抛 Unverified。

    call 是 L-S 的 call_status(key, state['pending']['call_id'])。本函数拿不到 key，给出时在此核对发送权；不给时由调用方保证
    刚由 store.claim 领到。每次领取只调用一次，之后无论抛错还是退出，都改用 recover_effect。

    host.guard(action, point) → {caller, action, point}：R0 登记的现行身份，与 L-S 用法相同，action 为效果种类。
        不允许时抛 ValueError 或 PermissionError。缺 caller 或与请求不符一律拒绝。
    host.review(state, proposal_ref)：宿主按当前现场重新生成的凭据，execute_one 可用 review_batch，publish 可用 review_plan。
    host.commit(effect, context) → Receipt：publish 可用 publish_plan，execute_one 可用 execute_batch。
    host.published(state, effect) → Receipt 或 None：可用 published_receipt、executed_receipt。生效后原读点已改变，重复提交时
        须先查原回执再谈 stale。publish 没有该回调时，重复提交由现场复核或 host.commit 拦下，同样不会二次发布。
        execute_one 必须提供：落子后结果不明时，现场复核只会报授权或读点不符，会被误当成没有执行。
    """
    spec = _formal_root(state)
    _shape('effect', effect)
    need(effect['kind'] == spec['kind'], 'wrong_effect', 'effect.kind', '只允许根请求指定的效果')
    need(effect['grant_id'] == spec['grant_id'], 'wrong_grant', 'effect.grant_id', '不是本请求的授权')
    need(REF.match(effect['proposal_ref']), 'unverified_proposal', 'effect.proposal_ref', '不是宿主签发的提案编号')
    pending = state['pending']
    need(pending and pending['command'] == dict(kind='effect', data=effect)
         and pending['request_id'] == spec['request_id'] and pending['rev'] == state['rev']
         and pending['frame_id'] == state['stack'][0]['frame_id'], 'intent_missing', 'state.pending',
         '须先登记这次效果的调用意图')
    if call is not None:
        need(isinstance(call, dict) and call.get('instruction') == pending and call.get('call_id') == pending['call_id']
             and call.get('current') is True, 'call_not_current', 'call', '登记不是当前待办', 'held')
        need(call.get('status') == 'unconfirmed' and call.get('sends') == 1, 'call_not_claimed', 'call.status',
             '没有领到唯一的发送权，未提交', 'held')

    guard, review = _callback(host, 'guard'), _callback(host, 'review')
    _callback(host, 'commit')
    point = state['context']['point']
    find = getattr(host, 'published', None) if effect['kind'] == 'publish' else _callback(host, 'published')
    if callable(find):
        done = find(copy.deepcopy(state), copy.deepcopy(effect))
        if done is not None:                           # 原读点必然已过期，这里只核身份
            with _unverified():
                _guard(guard, effect['kind'], None, state['context']['caller'])
                return _receipt(done, 'host.published')
    _guard(guard, effect['kind'], point, state['context']['caller'])
    record = review(copy.deepcopy(state), effect['proposal_ref'])
    _check_record(state, record, 'host.review')
    need(record['proposal_ref'] == effect['proposal_ref'], 'stale', 'host.review.proposal_ref',
         '提案、授权余额或现场与准备时不同，须重新复核', 'stale')
    return _submit(host, state, effect)


# 恢复 -------------------------------------------------------------------
# mode  resume  核原提交；确定从未提交时，在原互斥和原复核下续办
#       verify  核原提交，可走原 RECOVER，但不做首次执行或发布。取消请求时使用
#       read    只读。现行身份不是原调用者时只有这一种
MODES = ('resume', 'verify', 'read')
COMMIT = re.compile(r'(publish|execute):[0-9a-f]{64}\Z')


def recover_effect(host, commit_ref, mode='resume'):
    """核实原提交，返回 Receipt。不调用 host.commit，不登记新调用，不改局部用量。

    host.reconcile(commit_ref)  L-S 的 reconcile(host, key)：原 state、call、effect、proposal、receipt。没有记下引用时用
        effect_ref(effect) 得出 commit_ref。
    host.guard(action, point)   同 commit_once。
    host.recover(origin, mode)  → Receipt，或 None 表示确定从未提交。execute_one 用 recover_batch，publish 用 recover_plan。
        origin 为 {state, effect, proposal}，state 已去掉挂起时的回报。
    抛 Unverified 表示仍未核清，保留原待办。抛其他 EffectError 表示确定没有生效，可用 effect_event 收下；status 为 held 的
    也可以稍后再次恢复。返回 unclear 时同样保留原待办，不在此循环重试。
    现行身份不是原调用者时，同席位可以取回已核清的回执，其余一律拒绝。声明没有执行之前，调用方须确认原发送者已经退出。
    """
    with _unverified():
        need(mode in MODES, 'invalid_mode', 'mode', '只有 ' + '、'.join(MODES))
        recover = _callback(host, 'recover')
    same, receipt, origin = _original(host, commit_ref)
    if receipt is not None:                            # 早已收下，原样返回
        return receipt
    unclear = dict(status='unclear', receipt_ref=commit_ref)
    try:
        out = recover(origin, mode if same else 'read')
        if out is not None:
            out = _receipt(out, 'host.recover')
            need(out['receipt_ref'] == commit_ref, 'invalid_receipt', 'host.recover', '不是原提交的回执')
    except EffectError as e:
        if e.code != 'invalid_receipt':
            raise
        out = unclear
    except Exception:
        out = unclear
    if not same and (out == unclear or out is None and mode == 'resume'):
        raise Unverified('identity_changed', 'host.guard.caller', '身份或代次已变化，只能取回已核清的回执，不能续办原提交')
    need(out is not None, 'not_executed', 'commit_ref', '确定没有提交过，未续办', 'held')
    return out


def _original(host, commit_ref):
    """取出并核对原登记，返回 (现行身份是否就是原调用者, 已收下的回执或 None, origin)。"""
    with _unverified():
        need(isinstance(commit_ref, str) and COMMIT.match(commit_ref), 'invalid_commit_ref', 'commit_ref', '不是原提交引用')
        find, guard = _callback(host, 'reconcile'), _callback(host, 'guard')
        try:
            got = find(commit_ref)
            old, call, effect, record, receipt = [getattr(got, k) for k in ('state', 'call', 'effect', 'proposal', 'receipt')]
        except (AttributeError, ValueError, KeyError, PermissionError) as e:       # ScopedError 属于 ValueError
            raise EffectError(getattr(e, 'code', 'delivery_unreadable'), 'host.reconcile', str(e), 'held')
        _shape('state', old)
        _shape('effect', effect)
        need(REF.match(effect['proposal_ref']) and effect_ref(effect) == commit_ref
             and effect['kind'] == old['spec']['kind'] and effect['grant_id'] == old['spec'].get('grant_id')
             and call['instruction']['command'] == dict(kind='effect', data=effect)
             and call['instruction']['request_id'] == old['spec']['request_id'], 'wrong_commit_ref', 'commit_ref',
             '引用与原登记不符')
        same = _seat(guard, effect['kind'], old['context']['caller'])
        if receipt is not None:
            return same, _receipt(receipt, 'host.reconcile'), None
        need(call['status'] != 'received', 'already_failed', 'call.status', '原调用已按没有生效收下')
    need(call['status'] == 'unconfirmed', 'not_submitted', 'call.status', '从未领取发送权，没有提交过', 'held')

    with _unverified():
        state = dict(copy.deepcopy(old), result=None)
        need(state['pending'] == call['instruction'], 'intent_missing', 'state.pending', '原待办已变化')
        _formal_root(state)
        if record is not None:
            _check_record(state, record, 'proposal')
            need(record['proposal_ref'] == effect['proposal_ref'], 'unverified_proposal', 'proposal', '不是这次效果的凭据')
    return same, None, dict(state=state, effect=copy.deepcopy(effect), proposal=copy.deepcopy(record))


def _seat(guard, action, caller):
    """现行身份须属于原席位。返回是否就是原调用者。"""
    try:
        _guard(guard, action, None, caller)
        return True
    except EffectError as e:
        if e.code != 'identity_changed':
            raise
    now = guard(action, None)['caller']
    need(isinstance(now, dict) and now.get('kind') in ('main', 'seat')
         and all(now.get(k) == caller[k] for k in ('game_id', 'branch', 'side')), 'identity_changed', 'host.guard.caller',
         '现行身份不属于原席位')
    return False


class _Held(object):
    """续办已占用授权的原指令时交给 execute_one。只核对原占用，不再扣一次。"""

    def __init__(self, authority, done, start):
        self.rt, self.authority, self.done, self.start = authority.rt, authority, done, start

    def reserve(self, grant_id, ins):
        from host_adapter.authority import digest as fingerprint
        row = _rows(self.authority.path, 'select u.grant_id,u.fingerprint,g.revoked from director_use u '
                    'join director_grant g on g.id=u.grant_id where u.instruction=?', ins['id'])
        need(row and row[0][:2] == (grant_id, fingerprint(ins)), 'grant_refused', 'grant', '原授权占用与指令不符')
        if not _begun(self.rt, ins['id']):             # 还没有调用过执行器，下面会是第一次
            need(self.start, 'not_started', 'runtime.intents', '执行器尚未调用，本次只核对不执行', 'held')
            need(row[0][2] is None, 'grant_revoked', 'grant', '授权已撤销')


def _fresh(rt):
    """换过进程时，以落盘的运行记录为准，否则会把别的进程已经调用过的执行器当成没有调用。"""
    need(rt.book.path.is_file(), 'runtime_record_missing', 'runtime.book', '运行记录缺失，不能判断执行器是否调用过', 'held')
    rt.book.d.update(json.loads(rt.book.path.read_text('utf8')))


def _begun(rt, instruction):
    return any(instruction in rt.book.d[k] for k in ('intents', 'results'))


def _on_board(rt, state, ins):
    """方向、席位、盘面和时点仍是原批次的起点。"""
    s, caller = rt.sch.s, state['context']['caller']
    need(s['side'] == caller['side'] and s['branch'] == caller['branch']
         and (s['links'].get('session') or s['game']) == caller['game_id'], 'wrong_side', 'runtime.side', '不是原席位的对局')
    need(s['snapshot'] == ins['snapshot'] and s['clock'] == ins['clock'], 'stale', 'runtime.snapshot',
         '盘面或时点已不是原批次的起点，须由正式流程核对', 'stale')


def _drive_recover(rt, ins, session_root):
    """经原 Runtime 办一次原批次的 RECOVER。不发 EXECUTE，不取别的指令。返回未完成的原因。"""
    from host_adapter.seat import check_session, startup_for
    from loop.runtime import ROUTES, Yield
    rt.book.lock()
    routes = rt.routes
    try:
        rt.sch.load()
        s = rt.sch.s
        opened, frozen = s['open'], s['frozen'] or {}
        need((frozen.get('instruction') or {}).get('id') == ins['id'] and (opened is None or opened['kind'] == 'RECOVER'),
             'formal_busy', 'runtime.open', '正式流程正在办理别的事项', 'held')
        startup_for(s)
        check_session(rt, session_root)
        source = (frozen.get('receipt') or {}).get('source')
        need(rt.providers('RECOVER', quiet=True) or source and Path(source).is_dir() and rt.sch.tool('receipt'),
             'no_recovery', 'runtime.handlers', '没有恢复处理器，也没有可重读的原批次目录', 'held')

        def exact(runtime, got, live):
            if got['frozen']['instruction'] != ins:
                raise Yield('authorization_changed', 'player')
            return ROUTES['RECOVER'](runtime, got, live)
        rt.routes = dict(RECOVER=exact)
        return _why(rt.loop(dict(steps=1)))
    finally:
        rt.routes = routes
        rt.book.unlock()


def _why(got):
    if got.get('state') == 'returned' or got.get('steps') and (got['state'], got['reason']) == ('limit', 'steps'):
        return ''
    return '：'.join(str(got[k]) for k in ('reason', 'error') if got.get(k)) or str(got.get('state'))


def _settle(authority, state, effect, done, mode, guard, session_root):
    """推进原批次：先让原 Runtime 交出中断的结果，仍冻结时再办一次 RECOVER。每步都以正式账为准。"""
    from host_adapter.staff import execute_one
    rt, ins, ref = authority.rt, done['instruction'], effect['proposal_ref']

    def step(fn, *args):
        _note(authority, ref, UNFINISHED)
        try:
            why = fn(*args)
        except Exception as e:                         # 是否已核清只看正式账，不看异常
            why = '{}: {}'.format(type(e).__name__, e)
        _after(authority, effect, why)
        return _execution(authority, effect)

    def ready():
        s = rt.sch.s
        if s['stopped'] or s.get('control') or s['confirm'] or rt.book.paused():
            return False                               # 玩家或人工须先处理，不代为答复
        _on_board(rt, state, ins)
        _fresh(rt)
        return True

    if rt.sch.s['open'] == ins and not done['report'] and ready():
        if not _begun(rt, ins['id']):
            need(mode == 'resume', 'not_started', 'runtime.intents',
                 '授权已占用但执行器尚未调用，正式指令 {} 仍待办理'.format(ins['id']), 'held')
            _guard(guard, 'execute_one', state['context']['point'], state['context']['caller'])
        done = step(lambda: _why(execute_one(rt, 'director', ins, _Held(authority, done, mode == 'resume'),
                                             effect['grant_id'], session_root)))
    if done['held'] == ['frozen'] and ready():
        done = step(_drive_recover, rt, ins, session_root)
    return done


def _elsewhere(rt, content):
    """同一批次在同一起点已由别的正式指令办理过，返回 (指令号, 状态)。"""
    same, ids, given = ('item', 'batch', 'snapshot', 'clock'), [], {}
    rt.sch.load()
    for kind, body in rt.sch.db.execute("select kind,body from journal where kind in ('report','instruction') order by n"):
        body = json.loads(body)
        if kind == 'report':
            given[body.get('id')] = body.get('status')
        elif body.get('kind') == 'EXECUTE' and all(canon(body.get(k)) == canon(content[k]) for k in same):
            ids.append(body['id'])
    return next(((i, given[i]) for i in ids if i in given), None)


def recover_batch(authority, origin, guard, mutex, mode='resume', session_root=None, history=None):
    """host.recover 的单批执行实现。返回 Receipt，或 None 表示从未动用执行器且本次不续办。

    guard、mutex、history 同 execute_batch。已动用过执行器时不再占用授权，也不重发 EXECUTE：中断的结果由原 Runtime.effect
    按落盘的意图判断，冻结的批次由原 RECOVER 处理器核原目录和原骰，回执仍经原核验器入账。
    """
    rt, state, effect, record = authority.rt, origin['state'], origin['effect'], origin['proposal']
    with _unverified():
        need(mode in MODES, 'invalid_mode', 'mode', '只有 ' + '、'.join(MODES))
        if not callable(mutex):
            raise EffectBlocked('mutex_missing', 'mutex', '宿主没有提供同盘互斥，未核对')
        with mutex():
            done = _execution(authority, effect)
            if done and done['status'] == 'unclear' and mode != 'read':
                done = _settle(authority, state, effect, done, mode, guard, session_root)
            told = done and _told(authority, effect['proposal_ref'])
            if told and WANT[told[0]['conclusion']] == done['status']:         # 定论入账后、核销前退出过
                _release(getattr(authority, 'settle', None), done['instruction']['id'], done['report'], told[0])
            if done:
                return dict(status=done['status'], receipt_ref=effect_ref(effect))
            other = record and _elsewhere(rt, record['content'])
    need(not other, 'executed_elsewhere', 'runtime.journal',
         '这一批次已由正式指令 {} 办理，状态 {}，不属于本次授权，也不再执行'.format(*(other or ('', ''))))
    if mode != 'resume':
        return None
    need(record, 'proposal_missing', 'proposal', '没有保存原提案凭据，不能续办。没有执行', 'held')
    return execute_batch(rt, state, effect, record['content'], authority, guard, mutex, session_root, history)


class _OwnGrant(object):
    """复核时把本提案自己已占用的额度加回余额，否则占用后退出的发布会被误判为超额。占用仍由原适配器去重。"""

    def __init__(self, grants, effect):
        self.grants, self.effect = grants, effect

    def read(self, grant_id):
        out = copy.deepcopy(_grant_call(self.grants, 'read', grant_id))
        if callable(getattr(self.grants, 'reserved', None)):
            for k, v in (_grant_call(self.grants, 'reserved', copy.deepcopy(self.effect)) or {}).items():
                out['left'][k] = out['left'].get(k, 0) + v
        return out

    def reserve(self, effect, record):
        return _grant_call(self.grants, 'reserve', effect, record)


def _half_published(rt, state, effect):
    """方向台发布会先写记忆库再提交调度器。答复已落盘而记忆库与调度器对不上时，不能断定没有发布。"""
    s, step = rt.sch.s, state['context']['open_id']
    links = s['links']
    if not (links.get('memory') and links.get('work') and step
            and (Path(links['work']) / step / _reply_name(effect['proposal_ref'])).is_file()):
        return False
    return (s['open'] or {}).get('id') != step or s['facts'].get('memory.seq') != _memory_seq(rt)


def recover_plan(rt, origin, grants, guard, mode='resume', session_root=None):
    """host.recover 的计划发布实现。返回 Receipt，或 None 表示从未发布且本次不续办。

    只有原调度器事务确定没有提交时才续办，仍走 publish_plan 的全部复核。grants 可另给 reserved(effect) → 本提案已占用的
    费用或 None；没有时，占用后退出的发布会因余额不足被拒绝，不会重复占用。
    """
    state, effect, record = origin['state'], origin['effect'], origin['proposal']
    with _unverified():
        need(mode in MODES, 'invalid_mode', 'mode', '只有 ' + '、'.join(MODES))
        try:
            rt.book.lock()                             # 原发布可能仍在进行
        except ValueError as e:
            raise EffectError('runtime_busy', 'runtime.lock', str(e), 'held')
        try:
            done = published_receipt(rt, state, effect)
            if done:
                return done
            if _half_published(rt, state, effect):
                return dict(status='unclear', receipt_ref=effect_ref(effect))
        finally:
            rt.book.unlock()
    if mode != 'resume':
        return None
    need(record, 'proposal_missing', 'proposal', '没有保存原提案凭据，不能续办。没有发布', 'held')
    _guard(guard, 'publish', state['context']['point'], state['context']['caller'])
    draft = {k: record['content'][k] for k in ('instruction', 'report') if k in record['content']}
    return publish_plan(rt, state, effect, draft, _OwnGrant(grants, effect), session_root)


# 人工定论 -----------------------------------------------------------------
# 原 RECOVER 也核不清时，正式流程停下等人。人的结论由宿主核证后写成下面这份记录，编号即内容摘要：
#   kind='effect_verdict'；request_id、commit_ref 只对这一次提交有效；game_id、branch、side 席位
#   conclusion  landed 已生效，not_landed 没有生效，formal 无法判断、仍交正式流程
#   by          player 或 operator。要由玩家答复的正式入口（确认、停局后继续、接管、交回）只认 player
#   verified_by 核实此人身份和结论来源的工具或流程；basis 可核证据的引用，formal 可以为空
#   receipt     只有 execute_one 的 landed 须给：正式回执的字段（scheduler.RECEIPT），status 为 confirmed。其余为 None
VERDICT = {'kind', 'verdict_ref', 'request_id', 'commit_ref', 'conclusion', 'game_id', 'branch', 'side', 'by', 'verified_by',
           'basis', 'receipt'}
WANT = dict(landed='confirmed', not_landed='rejected')                # 结论 → 正式账上应有的回执状态
UNRECOVERED = ('批次无法恢复', '恢复后仍不一致')                          # Scheduler.on_recover 停局时的原因开头


def seal_verdict(record):
    """宿主给核证过的人工结论编号。换了内容就是另一份。"""
    body = {k: copy.deepcopy(v) for k, v in record.items() if k != 'verdict_ref'}
    return dict(body, verdict_ref='effect-verdict:' + digest(body))


def _mark(record):
    """正式账 seen_events 里的登记号，也是接管的原因。"""
    return 'scoped-' + record['verdict_ref']


def check_verdict(state, commit_ref, record):
    """核对人工结论的格式、来源说明和归属。真伪由宿主担保，与正式账、盘面是否相符由 conclude_* 核。"""
    path, caller = 'verdict', state['context']['caller']
    text = lambda x: isinstance(x, str) and bool(x.strip())
    need(isinstance(record, dict) and set(record) == VERDICT and record['kind'] == 'effect_verdict'
         and seal_verdict(record) == record, 'bad_verdict', path, '字段或编号不符')
    need(record['conclusion'] in tuple(WANT) + ('formal',), 'bad_verdict', path + '.conclusion', '结论只有 landed、not_landed、formal')
    need(record['by'] in ('player', 'operator') and text(record['verified_by']), 'verdict_unauthorized', path + '.by',
         '结论须出自宿主核证的玩家或操作者')
    need(record['request_id'] == state['spec']['request_id'] and record['commit_ref'] == commit_ref, 'wrong_verdict',
         path + '.commit_ref', '结论不是这次提交的')
    need(all(record[k] == caller[k] for k in ('game_id', 'branch', 'side')), 'wrong_seat', path + '.side', '结论不属于原席位')
    need(isinstance(record['basis'], list) and all(text(x) for x in record['basis'])
         and (record['basis'] or record['conclusion'] == 'formal'), 'verdict_unproven', path + '.basis', '须写明可核证据的引用')
    given = record['conclusion'] == 'landed' and state['spec']['kind'] == 'execute_one'
    need(isinstance(record['receipt'], dict) if given else record['receipt'] is None, 'verdict_unproven', path + '.receipt',
         '批次已生效须附正式回执，其余结论不带回执')


def conclude_effect(host, commit_ref, record):
    """凭人工结论了结一直核不清的原提交，返回 Receipt。不调用 host.commit、host.recover，不登记新调用，不改局部用量。

    record 是宿主交出的核证记录（见 VERDICT），调用方须取自 host.scoped_records，不得取自答复正文。
    host.adjudicate(origin, record) → Receipt：execute_one 用 conclude_batch，publish 用 conclude_plan。origin 同 recover_effect。
        正式账已有结论时只读取；没有时先经正式入口办理。
    返回 unclear 表示仍未了结：结论是 formal，或正式流程没有办完。抛 EffectError（含 Unverified）表示这份结论没有被采用，
    原待办照旧，不能当作没有生效收下。调用方须先确认原发送者已经退出。
    同席位的新会话也可以送结论：依据是人的核证，不是会话的说法，而且不会再次执行原批次。
    """
    _, receipt, origin = _original(host, commit_ref)
    if receipt is not None:
        return receipt
    check_verdict(origin['state'], commit_ref, record)
    if record['conclusion'] == 'formal':
        return dict(status='unclear', receipt_ref=commit_ref)
    out = _receipt(_callback(host, 'adjudicate')(origin, copy.deepcopy(record)), 'host.adjudicate')
    need(out['receipt_ref'] == commit_ref, 'invalid_receipt', 'host.adjudicate', '不是原提交的回执')
    need(out['status'] in ('unclear', WANT[record['conclusion']]), 'verdict_conflict', 'verdict.conclusion', '与正式账的结论相反')
    return out


def _release(settle, key, report, record):
    """按原规则核销占用：confirmed 记实用，rejected 释放。同一回执再核一次不变。"""
    if not callable(settle):
        return
    try:
        settle(key, copy.deepcopy(report), dict(source='human_verdict', verdict=record['verdict_ref'], basis=list(record['basis'])))
    except ValueError as e:                            # 正式账已有结论，之后仍可由宿主按原回执核销
        raise Unverified('settle_failed', 'authority.settle', str(e), 'held')


def _proved(rt, ins, record):
    """把人工结论写成正式回执，并在提交之前用原核验器和原收件规则核一遍。只读，不通过即抛错，正式账不变。

    返回 (报给正式入口的回执, 核验器核过的回执, 是否已由正式流程记下全部事件)。核验器会去掉它不认的字段，
    而正式入口还要再核一次，所以报上去的须是原样。
    """
    from scheduler import RECEIPT
    s, sha = rt.sch.s, rt.sch.batch_sha(ins)
    if record['conclusion'] == 'landed':
        r = copy.deepcopy(record['receipt'])
        need(set(r) <= RECEIPT and r.get('status') == 'confirmed', 'bad_verdict', 'verdict.receipt', '不是已确认的正式回执')
        need(r.get('batch_sha') == sha and r.get('start') == ins['snapshot'], 'verdict_conflict', 'verdict.receipt',
             '回执不是这一批次，或起点不符')
    else:
        r = dict(status='rejected', start=ins['snapshot'], snapshot=ins['snapshot'], batch_sha=sha, events=[],
                 defects=['人工核证没有生效：' + '、'.join(record['basis'])])
    tool, want, sent = rt.sch.tool('receipt'), r['status'], copy.deepcopy(r)
    if tool:
        try:                                           # 不经 Scheduler.call：被拒的结论不该在调用史里留痕
            v = rt.sch.command(tool, copy.deepcopy(dict(instruction=ins, receipt=r, snapshot=s['snapshot'])))
            got = v['status']
        except Exception as e:
            raise EffectError('verdict_unproven', 'verdict.receipt', '原回执核验器没有通过：{}'.format(e))
        need(got == want, 'verdict_conflict', 'verdict.conclusion', '原回执核验器的结论是 {}：{}'.format(got, v.get('why')))
        r = dict({k: x for k, x in r.items() if k in v}, **{k: x for k, x in v.items() if k in RECEIPT})
    else:
        need(want == 'rejected' or record['by'] == 'player', 'player_required', 'verdict.by',
             '没有登记回执核验器，已生效须由玩家确认', 'held')
    events = r.get('events')
    if want == 'confirmed' and isinstance(events, list) and events and set(events) <= set(s['seen_events']):
        return sent, r, True
    need(s['snapshot'] == ins['snapshot'] and s['clock'] == ins['clock'], 'verdict_conflict', 'runtime.snapshot',
         '正式盘面已离开原批次的起点，与这份结论不符')
    rows = [json.loads(b) for b, in rt.sch.db.execute("select body from journal where kind='instruction' order by n desc")]
    alone = s['stopped'] and not s['frozen']             # 停局时不再写明是哪一批，只有最后一批才可能是它的原因
    last = next(b['id'] for b in rows if b.get('kind') == 'EXECUTE' and (alone or b.get('item') == ins['item']))
    need(last == ins['id'], 'executed_elsewhere', 'runtime.journal', '正式流程其后又发出了 {}，先核清它'.format(last), 'held')
    bad = rt.sch.strict(ins, dict(r, verified_by=record['by'] if not tool else 'tool:receipt'))
    need(not bad, 'verdict_conflict', 'verdict.receipt', '；'.join(bad))
    c = s['confirm']
    if want == 'confirmed' and c and (c.get('instruction') or {}).get('id') == ins['id']:
        need(all(c['report'].get(k) == r.get(k) for k in ('start', 'snapshot', 'events', 'batch_sha')), 'verdict_conflict',
             'verdict.receipt', '与等待玩家确认的原回执不同')
    return sent, r, False


def _keep_verdict(authority, ref, record, receipt):
    with closing(sqlite3.connect(str(_effects_path(authority)))) as db, db:
        db.execute('create table if not exists scoped_verdict(proposal_ref text primary key, body text, receipt text)')
        db.execute('insert or replace into scoped_verdict values(?,?,?)', (ref, canon(record), canon(receipt)))


@contextlib.contextmanager
def _formal_lock(rt, session_root):
    """运行锁、最新状态和席位登记。submit 自己取锁，所以只在读状态、取指令和接管时持有。"""
    from host_adapter.seat import check_session, startup_for
    try:
        rt.book.lock()
    except ValueError as e:
        raise EffectError('runtime_busy', 'runtime.lock', str(e), 'held')
    try:
        rt.sch.load()
        try:
            startup_for(rt.sch.s)
            check_session(rt, session_root)
        except ValueError as e:
            raise EffectError('wrong_identity', 'runtime.session', str(e))
        yield rt.sch.s
    finally:
        rt.book.unlock()


def _formal_entry(rt, ins, record, proved, token):
    """正式流程此刻等的是什么，返回 (这份结论对应的答复, 是否为交回)。答复为 None 表示这一步已办，须再看一次。须持有运行锁。

    原指令或它的 RECOVER 还开着：按原回执入口报回。等玩家确认原回执：答确认或否决。
    恢复失败而停局、原批次不再挂着：没有可以收回执的指令，改走玩家接管、解除停局、交回，盘面和事项由交回一并入账。
    接管先于解除停局，否则完整循环会把原批次重新发出。每一步都落在正式日志上，中途退出后再送同一结论会接着办。
    """
    s, opened, mark = rt.sch.s, rt.sch.s['open'], _mark(record)
    receipt, verified, booked = proved
    mine = lambda box: (box or {}).get('instruction', {}).get('id') == ins['id']

    def player(ask=None, **reply):                      # 先核身份再取指令：取指令会写正式日志
        need(record['by'] == 'player', 'player_required', 'verdict.by', '这一步在正式流程里只能由玩家答复', 'held')
        if ask:
            reply['id'] = take(*ask)
        return dict(reply, token=token) if token is not None else reply

    def take(kind, choice=None):
        got = s['open'] or rt.sch.next()
        need(got['kind'] == kind and got.get('choice') == choice, 'formal_busy', 'runtime.open',
             '正式流程正在办理 {}'.format(got['id']), 'held')
        return got['id']
    if opened == ins:
        return dict(receipt, id=ins['id']), False
    need(opened is None or opened['kind'] in ('RECOVER', 'STOP', 'WAIT'), 'formal_busy', 'runtime.open', '正式流程正在办理别的事项',
         'held')
    ours = (s.get('control') or {}).get('reason') == mark
    need(ours or not s.get('control') or opened and opened['kind'] == 'RECOVER' and mine(s['frozen']), 'control',
         'runtime.control', '玩家持有控制权，先交回', 'held')
    if mine(s['confirm']):
        if record['conclusion'] == 'landed':
            return player(('WAIT', 'confirm'), approve=True), False
        return player(('WAIT', 'confirm'), approve=False, defects=list(receipt['defects'])), False
    need(not s['confirm'] and (not s['frozen'] or mine(s['frozen'])), 'formal_busy', 'runtime.state', '正式流程正在核对别的批次', 'held')
    need(not s['stopped'] or s['stopped'].startswith(UNRECOVERED), 'stopped', 'runtime.stopped', '正式流程因别的原因停下', 'held')
    if s['frozen'] and not s['stopped']:
        return dict(receipt, id=take('RECOVER')), False
    if s['stopped'] and (s['frozen'] or ours):
        go_on = {'continue': True, 'stop': s['stop']}    # 原定的授权终点保持不变
        return player(('STOP',), **go_on), False
    if booked:
        return None, True
    if not ours:
        need(opened is None or opened['kind'] == 'STOP', 'formal_busy', 'runtime.open', '正式流程正在等别的答复', 'held')
        rt.sch.takeover(player(reason=mark))
        return None, False
    item = s['items'].get(ins['item']) or {}
    out = player(('WAIT', 'control'), handback=True, events=[mark])
    from scheduler import OPEN_ITEM
    if record['conclusion'] == 'landed':
        out.update({k: verified[k] for k in ('snapshot', 'pending', 'first', 'facts', 'invalidate') if k in verified})
        out['events'] = list(verified.get('events') or []) + [mark]
        out['items'] = [dict(id=ins['item'], status='active' if verified.get('more') else 'done')]
    elif item.get('status') in OPEN_ITEM:                # 与原拒收相同：留下反例，事项可带着新依据重新提出
        found = ['defect:' + digest([mark, d]) for d in receipt['defects']]
        out['items'] = [dict(id=ins['item'], status='ready', evidence=item.get('evidence', []) + found)]
    return out, True


def conclude_batch(authority, origin, record, mutex, session_root=None, token=None, settle=None, before=None):
    """host.adjudicate 的单批执行实现。返回 Receipt。

    mutex       同 recover_batch。恢复原批次用的那一种即可
    token       玩家口令，配置了口令时由宿主向玩家另取。不得写进结论或任何日志
    settle      核销入口，缺省用 authority.settle(key, receipt, evidence)
    before(done, record)  结论核过、正式账还没有动时调用一次。接 R4 的宿主在此先核清提交账，不符就抛 EffectError
    正式账已有结论时只读取；与人工结论相反时报 verdict_conflict，什么也不写。
    """
    rt, state, effect = authority.rt, origin['state'], origin['effect']
    ref, want = effect['proposal_ref'], WANT[record['conclusion']]
    if not callable(mutex):
        raise EffectBlocked('mutex_missing', 'mutex', '宿主没有提供同盘互斥，未办理')
    with mutex():
        done = _execution(authority, effect)
        need(done, 'not_executed', 'effect.proposal_ref', '正式账上没有动用过执行器，再次发起原请求即可核清', 'held')
        ins, s, caller = done['instruction'], rt.sch.s, state['context']['caller']
        need(s['side'] == caller['side'] and s['branch'] == caller['branch'], 'wrong_side', 'runtime.side', '不是原席位的对局')
        if done['status'] == 'unclear':
            proved = _proved(rt, ins, record)
            if before:
                before(copy.deepcopy(done), copy.deepcopy(record))
            done = _conclude_formal(authority, effect, ins, record, proved, session_root, token)
        elif record['conclusion'] == 'landed' and done['status'] == want:
            need(all(record['receipt'].get(k) == done['report'].get(k) for k in ('start', 'snapshot', 'events')),
                 'verdict_conflict', 'verdict.receipt', '与正式账上的原回执不同')
        need(done['status'] == want, 'verdict_conflict', 'verdict.conclusion', '正式账的结论是 {}'.format(done['status']))
        _release(settle or getattr(authority, 'settle', None), ins['id'], done['report'], record)
        return dict(status=done['status'], receipt_ref=effect_ref(effect))


def _conclude_formal(authority, effect, ins, record, proved, session_root, token):
    """逐步办到正式账有结论为止，返回 _execution。每步之后都以正式账为准。"""
    rt, ref, why, sent = authority.rt, effect['proposal_ref'], '', False
    for _ in range(8):                                 # 最长一条：接管、继续、交回；或否决、RECOVER、再确认
        with _formal_lock(rt, session_root):
            try:
                reply, handing = _formal_entry(rt, ins, record, proved, token)
            except EffectError:
                raise
            except ValueError as e:                    # 接管被拒，例如口令不符。整笔回滚
                raise EffectError('formal_refused', 'runtime.takeover', str(e), 'held')
            if reply and rt.sch.s['open']['kind'] in ('EXECUTE', 'RECOVER'):
                need(not sent, 'formal_refused', 'runtime.submit', '正式流程收下回执后仍未核清', 'held')
                sent = True
            if reply or handing:                       # 登记在前，正式账收下之后才算数。中途退出时据此接着核销
                _keep_verdict(authority, ref, record, dict(proved[1], **{k: v for k, v in proved[0].items() if k == 'source'}))
        if reply:
            _note(authority, ref, UNFINISHED)
            try:
                out = rt.submit(reply, run=False)
            except Exception as e:                     # 是否已入账只看正式账
                out = dict(state='failed', error='{}: {}'.format(type(e).__name__, e))
            if (out.get('impact') or {}).get('state') == 'failed':
                why = 'impact_failed：{}'.format(out['impact'].get('error'))
            elif out['state'] == 'failed':
                why = MEMORY_FAILED + '：' + out['error']
        done = _execution(authority, effect)
        if done['status'] != 'unclear':
            if done['handed']:
                with _formal_lock(rt, session_root):
                    why = _sync_handed(rt, done) or why
            _after(authority, effect, why)
            return _execution(authority, effect)
        need(not reply or out['state'] == 'accepted' and not handing, 'formal_refused', 'runtime.submit', str(reply and out.get('error')), 'held')
    raise EffectError('formal_refused', 'runtime.submit', '正式流程没有给出结论', 'held')


def conclude_plan(rt, origin, record, settle=None, session_root=None, token=None):
    """host.adjudicate 的计划发布实现。返回 Receipt。settle、token 同 conclude_batch。

    发布不明只有一种有正式定论入口：核算转玩家确认。已生效即确认发布，没有生效即否决。
    方向台已写记忆库而调度器回滚的半次发布没有这种入口，报 no_formal_entry，待办照旧。
    """
    state, effect, want = origin['state'], origin['effect'], WANT[record['conclusion']]
    with _formal_lock(rt, session_root) as s:
        done, reply = published_receipt(rt, state, effect), None
        if done is None:
            need(not _half_published(rt, state, effect), 'no_formal_entry', 'runtime.confirm',
                 '方向台与调度器没有对齐，正式流程没有可以下结论的入口', 'held')
            raise EffectError('not_executed', 'effect.proposal_ref', '正式账上没有这次发布，再次发起原请求即可核清', 'held')
        if done['status'] == 'unclear':
            c = s['confirm'] or {}
            need(c.get('kind') == 'check' and c['instruction']['id'] == state['context']['open_id'], 'no_formal_entry',
                 'runtime.confirm', '正式流程没有在等这次发布的确认', 'held')
            need(record['by'] == 'player', 'player_required', 'verdict.by', '这一步在正式流程里只能由玩家答复', 'held')
            ins = s['open'] or rt.sch.next()
            need(ins.get('choice') == 'confirm', 'formal_busy', 'runtime.open', '正式流程正在办理 ' + ins['id'], 'held')
            reply = dict(id=ins['id'], approve=record['conclusion'] == 'landed')
            if not reply['approve']:
                reply['defects'] = ['玩家否决发布：' + '、'.join(record['basis'])]
            if token is not None:
                reply['token'] = token
    if reply:
        out = rt.submit(reply, run=False)
        done = published_receipt(rt, state, effect)
        need(done['status'] != 'unclear', 'formal_refused', 'runtime.submit', str(out.get('error')), 'held')
    need(done['status'] == want, 'verdict_conflict', 'verdict.conclusion', '正式账的结论是 {}'.format(done['status']))
    _release(settle, done['receipt_ref'], done, record)
    return done



def effect_event(instruction, outcome):
    """把 Receipt 或 EffectError 封成 effect 指令的 Event。编号由 call_id 决定，重启后得出同一事件。

    结果不明时抛 Unverified：unclear 回执改用 suspend_effect 挂起，Unverified 原样抛回，两者都不能算收到结果。
    """
    if isinstance(outcome, Unverified):
        raise outcome
    if isinstance(outcome, EffectError):
        reply = dict(kind='failed', data=outcome.failed())
    else:
        data = _receipt(outcome, 'receipt')
        if data['status'] == 'unclear':
            raise Unverified('receipt_unclear', 'receipt.status', '正式效果尚未核清，保留原待办', 'held')
        reply = dict(kind='receipt', data=data)
    event = dict({k: instruction[k] for k in ('request_id', 'rev', 'frame_id', 'call_id')},
                 schema='ocs.scoped.event/1', event_id=instruction['call_id'] + ':effect', reply=reply)
    _shape('event', event)
    return event


def _pending_effect(state):
    _shape('state', state)
    pending = state['pending']
    need(pending and pending['command']['kind'] == 'effect', 'intent_missing', 'state.pending', '当前待办不是正式效果')
    return pending


def _handed(state, frame_id, status, reason, answer=None, resume_ref=None, commit_ref=None, refs=()):
    state['result'] = dict(schema='ocs.scoped.result/1', request_id=state['spec']['request_id'], rev=state['rev'],
                           status=status, reason=reason, usage=dict(state['usage']), answer=copy.deepcopy(answer),
                           resume_ref=resume_ref, commit_ref=commit_ref)
    _shape('state', state)
    return dict(state=state, audit=[dict(kind='stop', frame_id=frame_id, reason=reason, refs=list(refs))])


def suspend_effect(state, commit_ref):
    """结果不明时的 Transition，供 store.transact(key, state.rev, fn) 使用。rev 和待办不变，重复调用结果相同。"""
    pending = _pending_effect(state)
    need(isinstance(commit_ref, str) and commit_ref == effect_ref(pending['command']['data']), 'wrong_commit_ref',
         'commit_ref', '不是当前待办的提交引用')
    return _handed(copy.deepcopy(state), pending['frame_id'], 'unclear', 'effect_unclear',
                   resume_ref='ticket-{}'.format(state['rev']), commit_ref=commit_ref,
                   refs=[pending['call_id'], commit_ref])


def _explained(data):
    """错误码后随的原因。说明文字可能带本机路径，不能公开的只注明去处。"""
    from model.brief import public
    if data['code'] not in EXPLAINED:
        return ''
    text = ' '.join(data['detail'].partition('：')[2].split())[:300]
    return ' ' + (text if text and public(text, None, None) else '原因见宿主记录')


def finish_effect(state, event, answer=None, status='rejected'):
    """收下回执或拒绝后的 Transition，供 store.receive(key, event, fn) 使用。不产生新指令，确认后请求即结束。

    confirmed → completed；rejected → rejected；retry → held，不自动重发；failed → status，取 EffectError.status，
    其中 EXPLAINED 所列的错误码后随原因。
    answer 可用 execution_answer，未完成步骤和待决选择由它带回。
    """
    pending = _pending_effect(state)
    _shape('event', event)
    need(all(event[k] == pending[k] for k in ('request_id', 'rev', 'frame_id', 'call_id')), 'event_mismatch', 'event',
         '回报与当前待办不符')
    kind, data = event['reply']['kind'], event['reply']['data']
    need(kind in ('receipt', 'failed'), 'event_mismatch', 'event.reply.kind', '正式效果只收回执或失败')
    ref = None
    if kind == 'failed':
        need(status in ('rejected', 'stale', 'held'), 'invalid_status', 'status', '只有 rejected、stale、held')
        reason = data['code'] + _explained(data)
    else:
        need(data['status'] != 'unclear', 'receipt_unclear', 'event.reply.data.status', '正式效果尚未核清，保留原待办', 'held')
        ref, reason = data['receipt_ref'], 'effect_' + data['status']
        need(ref == effect_ref(pending['command']['data']), 'wrong_commit_ref', 'event.reply.data.receipt_ref',
             '不是当前待办的回执')
        status = dict(confirmed='completed', rejected='rejected', retry='held')[data['status']]
        if status == 'completed' and answer is None:
            answer = dict(summary='正式效果已确认。', values={}, evidence=[ref], costs=[], unresolved=[])
    out = copy.deepcopy(state)
    out.update(rev=state['rev'] + 1, pending=None)
    if status == 'completed':
        out['stack'] = []
    else:
        out['stack'][-1]['status'] = 'held' if status == 'held' else 'ready'
    return _handed(out, pending['frame_id'], status, reason, answer, commit_ref=ref,
                   refs=[event['event_id']] + ([ref] if ref else []))
