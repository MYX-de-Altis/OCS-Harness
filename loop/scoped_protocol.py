"""L-R 局部调用的信封、授权投影和答复适配。Python 3.6+。字段以 loop/scoped.schema.json 为准。

身份、读点、票据和待办是否对得上由 scoped_store 核；目标是否在范围内、依赖边、深度和裁决去向由 advance 核，这里不重复。
一律抛 ScopedError(code, path)，path 指到具体字段：
  bad_format   请求不合格，尚未鉴权，也没有生成任务
  bad_resume   续接的信封不合格（含缺 wake 的 defer），尚未鉴权，没有读写任何内容
  bad_event    宿主交来的事件或原文信封不合格
  bad_reply    事件里的答复不合格，或不是该类指令可以收到的种类
  UNUSABLE     连同 bad_reply，都是模型答复本身不能采用。不落成答复，由驱动改报 failed

授权投影 project_model(state, view, calls, last=False)，schema 为 ocs.scoped.model/1，只含栈顶帧可以看的内容
  id、read_point   答复须原样抄回。read_point 是投影其余内容的摘要，同一待办每次算出的都相同
  kind root side clock task basis_refs   root 表示这就是请求的根任务，正式请求的提案只能由它给出
  subject          目标现有计划或事项的公开字段
  facts evidence   本帧关注的事实（未知为 null）和可以引用的依据，答复只能引用 evidence 的键
  inputs           下级交回本帧的答案
  results tools_used   本帧查得的工具正文；查过什么、结果如何，未完成的 settled 为 false
  solve            可以请下级求解的 [{target, level, watch}]。依赖未核实时为 null，与没有依赖的 [] 不同
  tools replies remaining   可用工具名、可用答复种类、剩余额度
  withheld         因含路径、对手或未来资料而没有给出的项数
  note             只在 last 时有。last 表示本问题的额度已用完，这次只为送回裁决而问（scoped_basis.ScopedLedger），再上报或求下级
                   会以 limit:question_budget 结束。此时 replies 只留 answer、failed 和可用时的 query（这三种不占提问额度），solve 为 []，remaining 另有 question=0
  不含 Context、其他帧、问题标识、授权编号和白名单中与本帧无关的目标

宿主交回原文时用信封 {schema: ocs.scoped.raw/1, protocol, body[, change]}，由宿主写明 protocol，这里不猜。事件编号由 call_id 决定
  scoped   {schema: ocs.scoped.reply/1, id, read_point, kind, data}
           solve     {task: {objective[, level][, target][, watch]}, reason[, return_key]}
           query     {name, args}
           answer    公共 Schema 的 answer
           escalate  原上报字段另加 changes（要改动的承诺种类）
           failed    {code, detail}
  model    原 model/reply.schema.json 的答复，先由原 validate 核对，再逐项映射
           query（只收一条）→ query；escalate → escalate；wait → failed；proposal、batch → answer 里的建议。其余字段拒收
  staff    原参谋入口的 {advice}、{query}、{level, reason}。advice 只作建议，不带约定值，也不能充当正式提案
  tool     tools.call 的回报，只用于 tool、check 指令。result_ref 为 <request_id>:<call_id>，宿主据此在 scoped_records 交出
           result 原件。没有自报 coverage 的结果（如纯计算器）按 unknown 收下，不必也不能交原件；
           宿主自己能核定覆盖程度时，改交 observation 事件和注明 coverage 的原件
上报的 escalation_id、source、request_ref 不由模型填。宿主已定位原文时在 change 给出 {request_ref, changes}；没有时
request_ref 为 <request_id>:<call_id>:request，宿主在 scoped_records 里按它交出核证记录，交不出就转用户。
"""
import json
from copy import deepcopy

from jsonschema import Draft7Validator

from ledger import canon, digest
from scheduler import RANK, level_of
from scoped_frames import accepted
from scoped_view import ROOT, SCHEMA, ScopedError, check  # 导入时已把工程根放进 sys.path
from model import core
from model import protocol as dialog
from model.brief import public

COUNTS = ('steps', 'decisions', 'requests', 'tools', 'elapsed_ms')
IDS = ('request_id', 'rev', 'frame_id', 'call_id')
MODEL, RAW, REPLY = 'ocs.scoped.model/1', 'ocs.scoped.raw/1', 'ocs.scoped.reply/1'
UNUSABLE = ('bad_reply', 'unknown_evidence', 'unverified_answer', 'unknown_fact', 'target_unresolved', 'stale_reply',
            'self_claim', 'not_public', 'unmapped_field', 'advice_not_proposal')
# 只有宿主能给出的内容。模型写在约定值或工具参数里也不收
CLAIMS = {'verified', 'verified_by', 'approved', 'approved_by', 'checked_by', 'receipt', 'receipt_ref', 'commit_ref',
          'resume_ref', 'grant', 'grant_id', 'caller', 'session_id', 'epoch', 'open_id'}
HOST_ARGS = {'ctx', 'context', 'role', 'permission', 'approval'}
SUBJECT = ('version', 'status', 'proposal', 'kind', 'sop', 'point', 'priority', 'needs', 'tool')
LAST = '本问题的提问额度已用完，这次只为送回裁决：请直接作答，没查清的写进 unresolved。再上报或求下级会以额度用完结束。'
_definitions = {}


class ScopedNotImplemented(NotImplementedError):
    """该入口尚未实现。owner 是负责的子任务。没有读写任何内容。"""

    def __init__(self, name, owner):
        NotImplementedError.__init__(self, '{} 尚未实现，由 {} 接通'.format(name, owner))
        self.code, self.name, self.owner = 'not_implemented', name, owner


def _deepest(error):
    """oneOf 只报“都不符合”。按 kind 选中对应的分支，报出那一支里真正出错的字段。"""
    while error.context:
        branches = {}
        for e in error.context:
            branches.setdefault(e.schema_path[0], []).append(e)
        chosen = [b for b in branches.values() if not any(list(e.path) == ['kind'] for e in b)]
        if not chosen:                              # 种类本身缺失或不认识
            return error, [str(p) for p in error.absolute_path] + ['kind']
        error = min(chosen[0], key=lambda e: [str(p) for p in e.absolute_path])
    return error, [str(p) for p in error.absolute_path]


def shape(kind, body, code='bad_format'):
    """按公共 Schema 的一项定义校验，返回与输入无共享的普通 JSON 副本。"""
    if not _definitions:
        _definitions.update(json.loads(SCHEMA.read_text('utf-8-sig'))['definitions'])
    try:
        body = json.loads(canon(body), parse_constant=_no_constant)
    except (TypeError, ValueError) as e:
        raise ScopedError(code, '不是 JSON 数据：' + str(e), kind)
    rule = {'$ref': '#/definitions/' + kind, 'definitions': _definitions}
    bad = sorted(Draft7Validator(rule).iter_errors(body), key=lambda e: [str(p) for p in e.absolute_path])
    if bad:
        error, path = _deepest(bad[0])
        raise ScopedError(code, error.message, '/'.join([kind] + path))
    return body


def _no_constant(name):
    raise ValueError(name)


# 收入 -----------------------------------------------------------------
def read_spec(raw):
    return shape('spec', raw)


def read_resume(raw):
    return shape('resume', raw, 'bad_resume')


def read_event(instruction, raw):
    """宿主对这条指令的回报。答复部分的错误记为 bad_reply，其余是宿主信封的错误。"""
    try:
        event = shape('event', raw, 'bad_event')
    except ScopedError as e:
        if e.path.startswith('event/reply/'):
            e = ScopedError('bad_reply', str(e), e.path)
        raise e
    kind = instruction['command']['kind']           # 人工定论 verdict 不走这里：它不是这条指令的回执，见 scoped_runtime._adjudicate
    check(event['reply']['kind'] in accepted(instruction['command']), 'bad_reply', '{} 指令不接受 {}'.format(kind, event['reply']['kind']),
          'event/reply/kind')
    if event['reply']['kind'] == 'observation':
        data = event['reply']['data']
        check(data['coverage'] != 'complete' or not data['gaps'], 'bad_event', '覆盖完整却列有缺口', 'event/reply/data/gaps')
    return event


def read_reply(instruction, raw, projection=None):
    """宿主对这条指令的回报，事件或原文信封都收，返回事件。模型的答复须给出派发时的 projection，据此核对引用。"""
    if isinstance(raw, dict) and raw.get('schema') == RAW:
        raw = _adapt(instruction, raw, projection)
    event = read_event(instruction, raw)
    if instruction['command']['kind'] == 'model':
        event['reply'] = check_reply(event['reply'], projection)
    return event


# 授权投影 ---------------------------------------------------------------
def _keys(watch):
    return list(watch or [])                        # 原生 watch 可以是数组，也可以是以事实名为键的对象


def project_model(state, view, calls, last=False):
    """栈顶帧交给模型的内容，字段见文件开头。calls 取自 scoped_store.calls。只读，不改传入内容。"""
    stack, spec, pending = state['stack'], state['spec'], state['pending']
    top, side, clock = stack[-1], state['context']['caller']['side'], state['context']['point']['clock']
    task, target = top['task'], top['task']['target']
    hidden = []

    def ok(value):
        if public(value, side, clock):
            return True
        hidden.append(value)
        return False
    check(ok(task), 'not_public', '任务含路径或非公开内容，不能交给模型', 'projection/task')
    subject = view['plans'].get(target) or view['items'].get(target) or {}
    shown = {k: v for k, v in view['tool_results'].items() if ok({k: v})}
    facts, evidence = {}, {}

    def learn(key):
        if key not in facts and ok({key: view['facts'].get(key)}):
            facts[key] = view['facts'].get(key)

    def cite(ref):
        e = view['evidence'].get(ref) or {}
        found = [k for k, r in sorted(shown.items()) if ref == k or ref in (r.get('evidence') or [])]
        if 'key' in e and ok({ref: e, e['key']: e.get('value')}):
            learn(e['key'])
            evidence[ref] = dict(kind='fact', key=e['key'], value=e.get('value'))
        elif e.get('kind') == 'ruling_answer' and ok({ref: e['answer']}):
            evidence[ref] = dict(kind='ruling', by=e['by'], answer=e['answer'])
        elif e.get('kind') == 'player_plan' and ok(e['proposal']):
            evidence[ref] = dict(kind='player_plan', plan=e['plan'], version=e['version'])
        elif target in e.get('targets', []) and ok(ref):
            evidence[ref] = dict(kind='registered')
        elif found:
            evidence[ref] = dict(kind='tool', results=[dict(result_ref=k, coverage=shown[k].get('coverage')) for k in found])
    for key in task['watch'] + _keys(subject.get('watch')):
        learn(key)
    for ref, e in sorted(view['evidence'].items()):
        if e.get('key') in facts or target in e.get('targets', []):
            cite(ref)
    inputs = {k: a for k, a in top['inputs'].items() if ok({k: a})}
    results, used = {}, []
    for call in calls:
        if call['frame_id'] != top['frame_id'] or call['kind'] not in ('tool', 'check') or not call['event']:
            continue
        command, reply = call['instruction']['command'], call['event']['reply']
        data, row = reply['data'], dict(name=command['data'].get('name', 'check'))
        args = command['data'].get('args', command['data'])
        if ok(args):
            row['args'] = args
        if reply['kind'] == 'failed':
            row.update(status='failed', gaps=[data['code']] if ok(data['code']) else [])
        else:
            row.update(status=data['coverage'], result_ref=data['result_ref'], gaps=[g for g in data['gaps'] if ok(g)])
            if data['result_ref'] in shown:
                results[data['result_ref']] = shown[data['result_ref']]
                for ref in [data['result_ref']] + data['evidence']:
                    cite(ref)
        used.append((canon(command['data']), row))
    for n, (same, row) in enumerate(used):          # 同一查询后来查全了，之前的缺口就不再算
        row['settled'] = any(later['status'] == 'complete' for what, later in used[n:] if what == same)
    basis = pending['command']['data']['basis_refs']
    for ref in basis + [r for a in inputs.values() for r in a['evidence']]:
        cite(ref)
    limits, spent = spec['limits'], state['usage']
    left = dict({k: max(0, limits[k] - spent[k]) for k in COUNTS}, depth=limits['depth'] - len(stack))
    below = [] if last else _below(state, view)
    tools = sorted(spec['allow']['tools'])
    replies = ['answer', 'escalate', 'failed'] + ['solve'] * bool(below and left['depth'] > 0) + \
        ['query'] * bool(tools and left['tools'] > 0)
    out = dict(schema=MODEL, kind=spec['kind'], root=len(stack) == 1, side=side, clock=clock, task=task,
               basis_refs=[r for r in basis if r in evidence],
               subject={k: subject[k] for k in SUBJECT if k in subject and ok({k: subject[k]})},
               facts=facts, evidence=evidence, inputs=inputs, results=results, tools_used=[row for _, row in used],
               solve=below, tools=tools, replies=replies, remaining=left, withheld=len({canon(x) for x in hidden}),
               id='{}:{}'.format(pending['request_id'], pending['call_id']))
    if last:
        out.update(replies=[r for r in replies if r in ('answer', 'failed', 'query')],   # 这三种不占提问额度，照常可用
                   remaining=dict(left, question=0), note=LAST)
    return deepcopy(dict(out, read_point=core.digest(out)))


def _below(state, view):
    """栈顶帧可以请求的下级：宿主已核的依赖边，去掉未授权的、不向下的和已在等待链上的。"""
    allow, stack = state['spec']['allow'], state['stack']
    own, edges = stack[-1]['task'], view['dependencies'].get(stack[-1]['task']['target'])
    if edges is None:
        return None
    out = []
    for key in sorted(edges):
        obj = view['plans'].get(key) or view['items'].get(key)
        if obj is None or key not in allow['targets'] or key in [f['task']['target'] for f in stack]:
            continue
        level = level_of(key) if key in view['plans'] else obj.get('level', 'L0')
        if level in allow['levels'] and RANK.index(level) >= RANK.index(own['level']):
            out.append(dict(target=key, level=level, watch=[k for k in _keys(obj.get('watch')) if k in view['facts']]))
    return out


# 模型答复的核对 ------------------------------------------------------------
def _claimed(x, path):
    if isinstance(x, dict):
        for k, v in sorted(x.items()):
            if k.lower() in CLAIMS:
                yield path + '/' + k
            for hit in _claimed(v, path + '/' + k):
                yield hit
    elif isinstance(x, list):
        for n, v in enumerate(x):
            for hit in _claimed(v, '{}/{}'.format(path, n)):
                yield hit


def check_reply(reply, projection):
    """核对模型的一个答复，返回可以收件的答复。引用、关注键和依据只能取自投影。

    本帧还有没查全的工具时，缺口写进 unresolved；答案又没有引用任何查全的工具结果，则约定值也列为未决，
    上级不会把它当作已核结论。下级交回的未决项没有被别的下级补上时，也带进本答案的 unresolved。
    """
    kind, data, at = reply['kind'], deepcopy(reply['data']), 'event/reply/data'
    check(public(data, projection['side'], projection['clock']), 'not_public', '答复含路径或非公开内容', at)
    free = dict(answer='values', query='args').get(kind)
    hit = next(_claimed(data[free], at + '/' + free), None) if free else None
    check(hit is None, 'self_claim', '核验结论、回执、授权和身份只能由宿主给出', hit)
    if kind == 'query':
        mine = sorted(HOST_ARGS & set(data['args']))
        check(not mine, 'self_claim', '该参数由宿主填写', at + '/args/' + ''.join(mine[:1]))
    elif kind == 'solve':
        check(data['reason'].strip() and data['task']['objective'].strip(), 'bad_reply', '须写明求解目的和原因', at + '/reason')
        _watchable(data['task'], projection, at + '/task/watch')
    elif kind == 'answer':
        data['evidence'] = _cite(data['evidence'], projection, at + '/evidence')
        open_ = [k for k, v in sorted(data['values'].items()) if v is not None and k not in data['unresolved']]
        check(data['evidence'] or not open_, 'unverified_answer', '给出了约定值却没有依据', at + '/evidence')
        gaps = ['{}: {}'.format(r['name'], '、'.join([r['status']] + r['gaps'])) for r in projection['tools_used']
                if not r['settled']]
        full = any(x['coverage'] == 'complete' for ref in data['evidence']
                   for x in projection['evidence'][ref].get('results', []))
        more = ([] if full or not gaps else open_) + gaps
        below = [a for _, a in sorted(projection['inputs'].items())]
        solved = {k for a in below for k, v in a['values'].items() if v is not None and k not in a['unresolved']}
        more += [g for a in below for g in a['unresolved'] if g not in solved]
        data['unresolved'] += [g for n, g in enumerate(more) if g not in data['unresolved'] and g not in more[:n]]
    return dict(kind=kind, data=data)


def _watchable(task, projection, path):
    child = next((t for t in projection['solve'] or [] if t['target'] == task['target']), None)
    if child is None:
        return                                      # 不能求解的目标由 advance 给出具体原因
    known = set(projection['facts']) | set(child['watch'])
    known |= {p + k[4:] for k in known if k.startswith('gap_') for p in ('required_', 'deliverable_')}
    for n, key in enumerate(task['watch']):
        check(key in known, 'unknown_fact', '本帧看不到这个事实', '{}/{}'.format(path, n))


def _cite(names, projection, path):
    """依据逐个对到可见引用，写事实名也可以。对不上就拒收，不留下查不到的引用。"""
    out = []
    for n, name in enumerate(names):
        refs = [name] if name in projection['evidence'] else \
            [r for r, e in sorted(projection['evidence'].items()) if e.get('key') == name]
        check(refs, 'unknown_evidence', '本帧没有这个依据', '{}/{}'.format(path, n))
        out += [r for r in refs if r not in out]
    return out


# 原文 → 事件 --------------------------------------------------------------
def _only(body, required, optional, path):
    """字段恰为所列。多出的一律拒收，不透传。"""
    check(isinstance(body, dict), 'bad_reply', '须是对象', path)
    extra, lack = sorted(set(body) - set(required) - set(optional), key=str), sorted(set(required) - set(body))
    check(not extra, 'unmapped_field', '没有定义的字段', '{}/{}'.format(path, ''.join(str(x) for x in extra[:1])))
    check(not lack, 'bad_reply', '缺少字段', '{}/{}'.format(path, ''.join(lack[:1])))
    return body


def _texts(x):
    """互不相同的非空文字，可以是空数组。"""
    return isinstance(x, list) and all(isinstance(i, str) and i for i in x) and len(set(x)) == len(x)


def _adapt(instruction, raw, projection):
    kind, change = instruction['command']['kind'], raw.get('change')
    check(set(raw) - {'change'} == {'schema', 'protocol', 'body'}, 'bad_event', '原文信封的字段不符', 'raw')
    table = dict(model=dict(scoped=_from_scoped, model=_from_model, staff=_from_staff),
                 tool=dict(tool=_from_tool), check=dict(tool=_from_tool)).get(kind, {})
    check(isinstance(raw['protocol'], str) and raw['protocol'] in table, 'bad_event', kind + ' 指令没有这种原文协议', 'raw/protocol')
    if kind == 'model':
        check(change is None or isinstance(change, dict) and set(change) == {'request_ref', 'changes'} and
              change['changes'] and _texts([change['request_ref']]) and _texts(change['changes']), 'bad_event',
              '宿主定位的上报须为 {request_ref, changes}', 'raw/change')
        body, why = dialog.parse(raw['body'])
        check(not why, 'bad_reply', why, 'raw/body')
        try:
            body = json.loads(canon(body), parse_constant=_no_constant)
        except (TypeError, ValueError) as e:        # NaN 等写法能被解析，但不是 JSON 数据
            raise ScopedError('bad_reply', '不是 JSON 数据：' + str(e), 'raw/body')
        reply = table[raw['protocol']](projection, body, change or {})
    else:
        check(change is None, 'bad_event', '工具回报不带 change', 'raw/change')
        reply = _from_tool(instruction, raw['body'])
    return dict({k: instruction[k] for k in IDS}, schema='ocs.scoped.event/1', event_id=instruction['call_id'] + ':reply',
                reply=reply)


def _from_scoped(projection, body, change):
    _only(body, ('schema', 'id', 'read_point', 'kind', 'data'), (), 'raw/body')
    check(body['schema'] == REPLY, 'bad_reply', '不是局部答复', 'raw/body/schema')
    for k in ('id', 'read_point'):
        check(body[k] == projection[k], 'stale_reply', '答的不是当前问题', 'raw/body/' + k)
    kind, data, path = body['kind'], body['data'], 'raw/body/data'
    if kind == 'solve':
        _only(data, ('task', 'reason'), ('return_key',), path)
        task = _only(data['task'], ('objective',), ('level', 'target', 'watch'), path + '/task')
        return _solve(projection, task, data['reason'], data.get('return_key'))
    if kind == 'escalate':
        check(isinstance(data, dict) and data.get('changes'), 'bad_reply', '须写明要改动的承诺种类', path + '/changes')
        request = {k: v for k, v in data.items() if k != 'changes'}
        rule = dialog.schema('reply')['properties']['escalate']
        bad = next(iter(sorted(Draft7Validator(rule).iter_errors(request), key=lambda e: [str(p) for p in e.path])), None)
        check(bad is None, 'bad_reply', bad and bad.message, '/'.join([path] + [str(p) for p in bad.path] if bad else [path]))
        return _escalate(projection, request, data['changes'], change)
    if kind == 'failed':
        _only(data, ('code', 'detail'), (), path)
        return _failed('model_failed', '{}：{}'.format(data['code'], data['detail']))
    check(kind in ('query', 'answer'), 'bad_reply', '不接受这种答复', 'raw/body/kind')
    return dict(kind=kind, data=data)


def _from_model(projection, body, change):
    """原模型答复。职责、字段、编号和读点由原 validate 核对，请求部分按投影填写。"""
    level, target = projection['task']['level'], projection['task']['target']
    roles, up = core.roles(), body.get('escalate')
    said = up.get('threatens') if isinstance(up, dict) else None
    request = dict(
        role=dict(level=level), target=dict(focus=target), tools=[dict(name=t) for t in projection['tools']],
        # 受影响的上级计划不一定在本帧视图里，只核层级高低；是否属实由宿主的核证记录决定
        scope=dict(side=projection['side'], sides=[projection['side']],
                   plans=[t for t in said if isinstance(t, str)] if isinstance(said, list) else []),
        reply=dict(id=projection['id'], read_point=projection['read_point'], modes=['decide', 'escalate', 'wait', 'query'],
                   fields=roles['levels'][level]['outputs'], owed_rulings=[], needs_batch=False, must_cite=[]))
    errs = dialog.validate(body, request, roles)
    check(not errs, 'bad_reply', dialog.errors_text(errs), 'raw/body/' + (errs[0]['field'] if errs else ''))
    mode = dialog.mode_of(body)
    if mode == 'query':
        check(len(body['query']) == 1, 'bad_reply', '局部调用每次只查一项，不替模型取舍', 'raw/body/query')
        return dict(kind='query', data=dict(name=body['query'][0]['tool'], args=body['query'][0]['args']))
    if mode == 'escalate':
        return _escalate(projection, up, None, change)
    if mode == 'wait':
        return _failed('model_wait', '模型要求等待：' + canon(body['wait']))
    extra = sorted(set(body) & set(dialog.PAYLOAD) - {'proposal', 'batch', 'candidate', 'watch'})
    check(not extra, 'unmapped_field', '局部答复没有对应的字段', 'raw/body/' + ''.join(extra[:1]))
    values, open_ = {k: body[k] for k in ('proposal', 'candidate') if k in body}, ['方案是模型的建议，未经核算']
    if 'batch' in body:                             # 与 scoped_effects.advice_only 相同的写法
        values['suggestion'] = dict(item=target, batch=body['batch'], batch_sha=digest(body['batch']))
        open_.append('批次只作建议，没有执行')
    if 'watch' in body:
        open_.append('原答复的 watch 没有转入')
    return dict(kind='answer', data=dict(summary='原协议对 {} 的建议方案。'.format(target), values=values, costs=[],
                                         evidence=_cite(body['basis'], projection, 'raw/body/basis'), unresolved=open_))


def _from_staff(projection, body, change):
    keys = set(body)
    if keys == {'query'}:
        q = _only(body['query'], ('name', 'args'), (), 'raw/body/query')
        return dict(kind='query', data=dict(q))
    if keys == {'level', 'reason'}:
        return _solve(projection, dict(level=body['level'], objective=body['reason']), body['reason'], None)
    _only(body, ('advice',), (), 'raw/body')
    check(isinstance(body['advice'], str) and body['advice'].strip(), 'bad_reply', '建议须是文字', 'raw/body/advice')
    check(projection['kind'] not in ('publish', 'execute_one') or not projection['root'], 'advice_not_proposal',
          '建议不能充当正式提案', 'raw/body/advice')
    return dict(kind='answer', data=dict(summary=body['advice'], values={}, evidence=[], costs=[],
                                         unresolved=['只是参谋建议，没有可核依据']))


def _failed(code, detail):
    return dict(kind='failed', data=dict(code=code, detail=detail))


def _solve(projection, task, reason, return_key):
    """没有写目标的换层请求，只在已核依赖里恰有一个符合的下级时才定位，否则交回，不猜。"""
    path, own = 'raw/body/data/task', projection['task']['level']
    level, target, below = task.get('level'), task.get('target'), projection['solve']
    check(level is None or level in RANK, 'bad_reply', '没有这个层级', path + '/level')
    if target is None:
        check(level is None or RANK.index(level) >= RANK.index(own), 'target_unresolved', '要上级改动须用 escalate', path + '/level')
        check(below is not None, 'target_unresolved', '本帧的依赖没有核实', path + '/target')
        found = [t for t in below if level in (None, t['level'])]
        check(len(found) == 1, 'target_unresolved', '符合的下级有 {} 个，须写明目标'.format(len(found)), path + '/target')
        target = found[0]['target']
    child = next((t for t in below or [] if t['target'] == target), {})
    full = dict(target=target, level=level or child.get('level'), objective=task['objective'],
                watch=task.get('watch', child.get('watch', [])))
    check(full['level'], 'target_unresolved', '不在可求解的下级里，层级不明', path + '/level')
    return dict(kind='solve', data=dict(task=full, reason=reason,
                                        return_key=return_key or '{}@{}'.format(target, projection['id'].split(':')[-1])))


def _escalate(projection, request, claimed, change):
    """编号、来源和原文引用由这里或宿主给出。模型没有写、宿主也没有核出变更种类时照实写 unverified，由 advance 转用户。"""
    _cite(request['evidence'], projection, 'raw/body/escalate/evidence')
    return dict(kind='escalate', data=dict(
        escalation_id=projection['id'], source=projection['task']['level'],
        changes=claimed or change.get('changes') or ['unverified'], threatens=list(dict.fromkeys(request['threatens'])),
        request_ref=change.get('request_ref') or projection['id'] + ':request'))


def _from_tool(instruction, body):
    """tools.call 的统一回报。拒绝、缺实现和出错都是 failed；没有自报覆盖程度的结果按 unknown，不当作已查全。"""
    rule = core.read(ROOT / 'tools' / 'response.schema.json')
    bad = next(Draft7Validator(rule).iter_errors(body), None)
    check(bad is None, 'bad_event', bad and bad.message, 'raw/body')
    data = instruction['command']['data']
    check('name' not in data or body['tool'] == data['name'], 'bad_event', '不是所派工具的回报', 'raw/body/tool')
    if not body['ok']:
        why = body['error']['message']
        return _failed(body['error']['code'], why if why.strip() and public(why, None, None) else '原因见宿主记录')
    got = body['result'] if isinstance(body['result'], dict) else {}
    coverage, gaps, evidence = got.get('coverage'), got.get('gaps') or [], got.get('evidence') or []
    if coverage not in ('complete', 'partial', 'unknown'):
        coverage, gaps = 'unknown', ['工具没有报告覆盖程度']
    if coverage == 'complete' and gaps or not _texts(gaps) or not _texts(evidence):
        return _failed('E_OUTPUT', '覆盖完整却列有缺口，或缺口、来源不是一组文字')
    return dict(kind='observation', data=dict(
        coverage=coverage, result_ref='{}:{}'.format(instruction['request_id'], instruction['call_id']),
        evidence=evidence, gaps=gaps or ([] if coverage == 'complete' else ['工具没有写明缺口'])))


# 封装 -----------------------------------------------------------------
def make_event(instruction, event_id, reply):
    """把一个答复绑定到它所答的指令。"""
    return shape('event', dict({k: instruction[k] for k in IDS}, schema='ocs.scoped.event/1', event_id=event_id,
                               reply=reply), 'bad_event')


def refused_event(instruction, error):
    """模型的答复不能采用，改报 failed。编号由 call_id 决定，重启后再次得出的是同一事件。"""
    detail = error.path + '：' + str(error) if getattr(error, 'path', '') else str(error)
    if not public(detail, None, None):              # 校验信息会带出原文
        detail = '{}：原文含路径或非公开内容，没有保存'.format(error.code)
    return make_event(instruction, instruction['call_id'] + ':bad_reply',
                      dict(kind='failed', data=dict(code='bad_reply', detail=detail)))


def make_result(spec, state, status, reason, resume_ref=None, commit_ref=None):
    """没有答案的回报。state 为 None 表示没有可以报告的进度，用量为零。"""
    usage = state['usage'] if state else dict.fromkeys(COUNTS, 0)
    return shape('result', dict(schema='ocs.scoped.result/1', request_id=spec['request_id'], rev=state['rev'] if state else 0,
                                status=status, reason=reason, usage=deepcopy(usage), answer=None, resume_ref=resume_ref,
                                commit_ref=commit_ref))
