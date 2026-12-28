"""子任务的执行委托：主会话默认能执行；子任务默认不能，由主会话逐个开放，玩家也可以直接指定。Python 3.6+。

  delegate(project, caller, did, body)     主会话（对弈者、主导者的 main，观察者的分方会话 seat）把执行交给自己的一个子任务
  designate(project, did, body, by='user') 玩家指定。只能由宿主核实是真人之后调用（ScopedHost.designate），模型不经手
  revoke(project, did, reason, caller | by='user')   撤销，连同由它再委托出去的
  listing(project, caller)                 本会话看得到的委托，只读

body = {task_id, reason[, actions][, items][, batch][, count][, until][, redelegate]}
  actions     publish、execute_one 里的几项，缺省只有 execute_one
  items       限定的事项或计划键；batch 限定的批次原文（只存指纹，须同时给唯一的 items）；都不给则不限
  count       最多办几个请求；until {turn, sop} 到这个节点为止（含）；不给则到撤销或换代次为止
  redelegate  主会话或玩家明说可以再委托时为 true。再委托出去的范围不得更宽，也不能再往下委托

记录存 play.json 的 delegations[委托编号]，授予、撤销各写一条 events（kind=delegation），每个请求在 uses 里占一次
（request_id、grant_id、动作、事项），重开席位后照样有效。绑定角色代次与两边的会话：换角色、换边、主会话被替换后一律失效。

委托只决定“由谁代办”，不产生执行权：主会话此刻没有的权限，子任务也没有。主导者席位仍须用户的单次授权或长期执行权。
没有委托时，子任务自称受托、报委托编号都没有用，只看这里的记录。正式效果以席位（父会话）的身份提交，代办的子任务记在 uses。
"""
import copy
from pathlib import Path

from roles import access, state
from roles.state import RoleError

SCHEMA = 'ocs.delegation/1'
KEY = 'delegations'
ACTIONS = ('publish', 'execute_one')
FIELDS = {'task_id', 'reason', 'actions', 'items', 'batch', 'count', 'until', 'redelegate'}
CODES = ('delegation_missing', 'delegation_revoked', 'delegation_expired', 'delegation_used_up', 'delegation_scope',
         'delegation_conflict', 'redelegation_denied', 'bad_delegation')
RETRIES = 5                                            # 登记时遇到别的写入，按新状态重新核对几次


def _need(ok, code, why):
    if not ok:
        raise RoleError(why, code, [why])


def _text(x):
    return isinstance(x, str) and bool(x.strip())


def mark(batch):
    from host_adapter.authority import digest
    return digest(batch)


def _terms(did, body):
    """核对写法，返回条款。"""
    _need(_text(did) and '/' not in did, 'bad_delegation', '委托编号须为不含 / 的非空字符串')
    _need(isinstance(body, dict) and set(body) <= FIELDS and _text(body.get('task_id')) and _text(body.get('reason')),
          'bad_delegation', '委托只收 {}，task_id、reason 必给'.format('、'.join(sorted(FIELDS))))
    actions, items = body.get('actions', ['execute_one']), body.get('items')
    names = lambda x: isinstance(x, list) and x and all(_text(v) for v in x) and len(set(x)) == len(x)
    _need(names(actions) and set(actions) <= set(ACTIONS), 'bad_delegation', 'actions 只能从 {} 里选'.format('、'.join(ACTIONS)))
    _need(items is None or names(items), 'bad_delegation', 'items 须为不重复的名称数组')
    batch = body.get('batch')
    _need('batch' not in body or batch and actions == ['execute_one'] and items and len(items) == 1, 'bad_delegation',
          '限定批次时须同时给出它所属的唯一事项，且只用于 execute_one')
    count, until = body.get('count'), body.get('until')
    _need(count is None or type(count) is int and count > 0, 'bad_delegation', 'count 须为正整数')
    _need(until is None or isinstance(until, dict) and set(until) == {'turn', 'sop'}
          and all(type(v) is int and v >= 0 for v in until.values()), 'bad_delegation', 'until 须为 {turn, sop}')
    _need(type(body.get('redelegate', False)) is bool, 'bad_delegation', 'redelegate 须为布尔值')
    return dict(actions=sorted(actions), items=items and sorted(items), batch=mark(batch) if batch else None, count=count,
                until=until and dict(until), redelegate=body.get('redelegate', False))


# 读 -------------------------------------------------------------------
def records(play):
    return play.get(KEY) or {}


def _chain(play, rec):
    """自己和它所依据的上级委托。"""
    out = [rec]
    while out[-1]['via']:
        out.append(records(play)[out[-1]['via']])
    return out


def _left(play, rec):
    """还能办几个请求，不限次数时为 None。由它再委托出去的也算。"""
    if rec['count'] is None:
        return None
    return rec['count'] - sum(len(r['uses']) for r in records(play).values() if rec in _chain(play, r))


def dead(play, rec, clock):
    """这条委托现在不能用的 (原因码, 说明)，能用时返回 None。不看次数。"""
    for r in _chain(play, rec):
        if r['status'] != 'active':
            return 'delegation_revoked', '委托 {} 已撤销：{}'.format(r['id'], r['revoked']['reason'])
        if r['epoch'] != play['epoch']:
            return 'delegation_expired', '委托 {} 属于此前的角色代次'.format(r['id'])
        if r['until'] and clock and [clock['turn'], clock['sop']] > [r['until']['turn'], r['until']['sop']]:
            return 'delegation_expired', '委托 {} 只到第 {turn} 回合节点 {sop}'.format(r['id'], **r['until'])
    return None


def _mine(play, c):
    """登记给这个子任务会话的委托，新的在前。"""
    got = [r for r in records(play).values() if (r['task_id'], r['session_id'], r['epoch']) ==
           (c['task_id'], c['session_id'], play['epoch'])]
    return sorted(got, key=lambda r: r['n'], reverse=True)


def allows(play, c, clock=None):
    """子任务现在受托的动作（不看事项和次数）。只读。"""
    return sorted({a for r in _mine(play, c) if not dead(play, r, clock) for a in r['actions']})


def require(play, c, action, clock):
    """access.guard 用：子任务此刻有没有这个动作的委托。没有时抛错。"""
    if action in allows(play, c, clock):
        return
    for r in _mine(play, c):
        why = dead(play, r, clock) if action in r['actions'] else None
        if why:
            raise RoleError(why[1], why[0], [why[1]])
    _need(False, 'delegation_missing', '子任务默认没有执行权，主会话或玩家没有把 {} 交给 {}'.format(action, c['task_id']))


def _outside(rec, action, items, batch):
    """请求超出这条委托的地方，没有超出时为空。"""
    out = [] if action in rec['actions'] else ['动作 ' + action]
    if rec['items'] is not None:
        out += ['事项 ' + i for i in items if i not in rec['items']]
    if rec['batch'] is not None and (batch is None or mark(batch) != rec['batch']):
        out.append('批次与委托时限定的不同')
    return out


def booked(play, c, request_id):
    """这个子任务已为该请求登记的 (委托, 用途)，没有时 (None, None)。"""
    for r in _mine(play, c):
        for u in r['uses']:
            if u['request_id'] == request_id:
                return r, u
    return None, None


def still(project, c, request_id, clock):
    """已登记的请求还能不能继续办。不能时抛错。"""
    play = state.read_state(project)
    rec, use = booked(play, c, request_id)
    _need(rec, 'delegation_missing', '请求 {} 没有登记为子任务 {} 受托办理'.format(request_id, c['task_id']))
    why = dead(play, rec, clock)
    if why:
        raise RoleError(why[1], why[0], [why[1]])
    return rec, use


def covering(play, c, action, items, batch, clock):
    """能办这个请求的委托。没有时抛出最贴近的原因。"""
    worst = None
    for r in _mine(play, c):
        why = dead(play, r, clock)
        outside = _outside(r, action, items, batch)
        if not why and outside:
            why = 'delegation_scope', '超出委托 {} 的范围：{}'.format(r['id'], '、'.join(outside))
        if not why and any(_left(play, x) == 0 for x in _chain(play, r)):
            why = 'delegation_used_up', '委托 {} 的次数已用完'.format(r['id'])
        if not why:
            return r
        gone = ('delegation_revoked', 'delegation_expired')
        if worst is None or worst[0] in gone and why[0] not in gone:
            worst = why
    raise RoleError(*((worst[1], worst[0], [worst[1]]) if worst else (
        '子任务默认没有执行权，主会话或玩家没有委托 {}'.format(c['task_id']), 'delegation_missing', [c['task_id']])))


# 写 -------------------------------------------------------------------
def _store(project, name, fn):
    """fn(play) → (改动的委托 {编号: 记录}, events)。没有改动时不写。返回写入后的 play。"""
    for n in range(RETRIES):
        play = state.read_state(project)
        changed, events = fn(play)
        if not changed:
            return play
        try:
            return state.update_state(project, play['revision'], play['epoch'], '{}/{}'.format(name, play['revision']), {
                KEY: dict(records(play), **changed), 'events': events})
        except RoleError as e:
            if e.code != 'stale_revision' or n == RETRIES - 1:
                raise


def book(project, c, request_id, action, items, batch, grant_id, clock):
    """为一个请求占一次委托。同一请求再来不重复占，也不能改作别的动作、事项或授权。返回委托记录的副本。"""
    use = dict(request_id=request_id, action=action, items=sorted(items), grant_id=grant_id,
               batch=mark(batch) if batch is not None else None)
    kept = {}

    def fn(play):
        rec, old = booked(play, c, request_id)
        if rec:
            why = dead(play, rec, clock)
            if why:
                raise RoleError(why[1], why[0], [why[1]])
            _need({k: old[k] for k in use} == use, 'delegation_scope', '请求 {} 已按另一内容登记受托'.format(request_id))
            kept['rec'] = rec
            return {}, []
        rec = covering(play, c, action, items, batch, clock)
        kept['rec'] = rec = dict(rec, uses=rec['uses'] + [dict(use, at=state._now())])
        return {rec['id']: rec}, [dict(id='delegation-use-{}-{}'.format(rec['id'], request_id), kind='delegation', action='use',
                                       delegation_id=rec['id'], request_id=request_id, at=state._now())]
    _store(project, 'delegation-use/{}/{}'.format(c['task_id'], request_id), fn)
    return copy.deepcopy(kept['rec'])


def _put(project, did, body, by, holder):
    """holder(play) → (父会话身份, 上级委托或 None)。"""
    terms = _terms(did, body)
    from roles import entry
    entry._no_transition(project, '修改委托')

    def fn(play):
        kid = ((play.get('sessions') or {}).get('children') or {}).get(body['task_id'])
        _need(isinstance(kid, dict) and kid.get('epoch') == play['epoch'], 'unregistered',
              '子任务 {} 没有登记，先由宿主 register_child'.format(body['task_id']))
        parent, via = holder(play, kid)
        _need((kid['parent'], kid['side']) == (parent['session_id'], parent['side']), 'action_denied',
              '{} 不是这个会话派出的子任务'.format(body['task_id']))
        may = access.allowed(project, {k: parent[k] for k in access.FIELDS}, 'execute_one')
        # 主导者的实权平时是 plan_only，用户逐次授权；委托可以先登记，办请求时照样要那张授权
        _need(may['allowed'] or may['code'] == 'plan_only' and play['role'] == 'director', may['code'] or 'action_denied',
              '主会话自己现在没有执行权，不能交给子任务：{}'.format(may['reason']))
        if via:
            _narrower(play, via, terms, kid)
        rec = dict(terms, schema=SCHEMA, id=did, status='active', by=by, reason=body['reason'], task_id=body['task_id'],
                   session_id=kid['id'], parent=parent['session_id'], parent_kind=parent['kind'], side=kid['side'],
                   branch=kid['branch'], epoch=play['epoch'], via=via['id'] if via else None)
        old = records(play).get(did)
        if old:
            _need(all(old.get(k) == v for k, v in rec.items()), 'delegation_conflict',
                  '委托编号 {} 已用过{}，换一个编号'.format(did, '并已撤销' if old['status'] != 'active' else ''))
            return {}, []
        rec.update(n=len(records(play)) + 1, at=state._now(), revoked=None, uses=[])
        return {did: rec}, [dict(id='delegation-open-' + did, kind='delegation', action='open', delegation_id=did, by=by,
                                 task_id=rec['task_id'], side=rec['side'], reason=rec['reason'], at=rec['at'])]
    return copy.deepcopy(records(_store(project, 'delegation-open/' + did, fn))[did])


def _narrower(play, via, terms, kid):
    """再委托不得比原委托宽。"""
    _need(kid['id'] != via['session_id'], 'redelegation_denied', '不能再委托给自己')
    _need(not terms['redelegate'], 'redelegation_denied', '再委托出去的不能继续往下委托')
    wide = [a for a in terms['actions'] if a not in via['actions']]
    if via['items'] is not None:
        wide += [i for i in terms['items'] or ['items'] if i not in via['items']]
    if via['batch'] is not None and terms['batch'] != via['batch']:
        wide.append('batch')
    left = _left(play, via)
    if left is not None and (terms['count'] is None or terms['count'] > left):
        wide.append('count')
    if via['until'] and (not terms['until'] or [terms['until'][k] for k in ('turn', 'sop')] > [via['until'][k] for k in ('turn', 'sop')]):
        wide.append('until')
    _need(not wide, 'delegation_scope', '再委托超出了原委托 {} 的范围：{}'.format(via['id'], '、'.join(wide)))


def delegate(project, caller, did, body):
    """主会话把执行交给自己派出的子任务。同一编号、同样内容重复登记只算一次。返回记录。"""
    project, c = Path(project).resolve(), access.read_caller(caller)
    got = access.guard(project, c, 'query')            # 身份、代次、会话按登记核
    _need(got['kind'] != 'coordinator', 'action_denied', '协调者没有执行权，也不能替任何一方开放执行')

    def holder(play, kid):
        if c['kind'] != 'child':
            return c, None
        clock = _clock(project, play, c)
        live = [r for r in _mine(play, c) if not dead(play, r, clock) and r['redelegate']]
        _need(live, 'redelegation_denied', '子任务不能再委托：主会话没有明说可以')
        parent = access.identify(play, c)[1]
        error = None
        for r in live:
            try:
                _narrower(play, r, _terms(did, body), kid)
                return parent, r
            except RoleError as e:
                error = e
        raise error
    return _put(project, did, body, 'child' if c['kind'] == 'child' else 'main', holder)


def designate(project, did, body, by=None, caller=None):
    """玩家直接指定子任务。来源由宿主核实后才调用；任何会话身份都不能代替玩家。"""
    from roles import authorization
    authorization._user_only(by, caller, '指定子任务执行')
    project = Path(project).resolve()

    def holder(play, kid):
        return access.identify(play, access.issue(project, kid['id']))[1], None
    return _put(project, did, body, 'user', holder)


def revoke(project, did, reason, caller=None, by=None):
    """撤销委托和由它再委托出去的，返回这次涉及的全部记录（重复撤销返回同一组）。已签的授权和占用由宿主另行收回，
    见 roles.director.withdraw。主会话撤自己子任务的；子任务只撤自己再委托出去的；玩家都能撤。"""
    project = Path(project).resolve()
    _need(_text(reason), 'bad_delegation', '撤销须写明原因')
    c = access.read_caller(caller) if caller is not None else None
    if c is None:
        _need(by == 'user', 'not_user', '撤销须由主会话或玩家本人提出')
    else:
        access.guard(project, c, 'query')
    who, names = 'user' if c is None else 'child' if c['kind'] == 'child' else 'main', []

    def fn(play):
        rec = records(play).get(did)
        _need(rec, 'delegation_missing', '没有委托 {}'.format(did))
        up = records(play).get(rec['via']) or {}
        _need(c is None or (up.get('session_id') if who == 'child' else rec['parent']) == c['session_id'], 'action_denied',
              '委托 {} 不是这个会话开的'.format(did))
        names[:] = [r['id'] for r in records(play).values() if rec in _chain(play, r)]
        gone = dict(by=who, reason=reason, at=state._now())
        hit = {k: dict(records(play)[k], status='revoked', revoked=dict(gone, **({} if k == did else dict(cascade=did))))
               for k in names if records(play)[k]['status'] == 'active'}
        return hit, [dict(id='delegation-revoke-' + k, kind='delegation', action='revoke', delegation_id=k, by=who,
                          reason=reason, at=gone['at']) for k in sorted(hit)]
    play = _store(project, 'delegation-revoke/' + did, fn)
    return copy.deepcopy([records(play)[k] for k in names])


def _clock(project, play, c):
    from roles import entry
    return entry._seat_point(project, c['side'], c['branch'])['clock']


def ended(project, side, branch):
    """本席已失效（撤销、过期、换代）而占过授权的委托：[(记录, 原因)]。只读。"""
    try:
        play = state.read_state(project)
    except (RoleError, OSError):
        return []                                      # 没有角色登记就没有委托
    mine = [r for r in records(play).values() if (r['side'], r['branch']) == (side, branch) and r['uses']]
    if not mine:
        return []
    clock = _clock(project, play, dict(side=side, branch=branch))
    out = [(r, dead(play, r, clock)) for r in mine]
    return [(copy.deepcopy(r), why[1]) for r, why in out if why]


def listing(project, caller):
    """本席的委托；子任务只看到交给自己的和自己再委托出去的；协调者只看到有哪些、交给谁。会话标识不外给。"""
    got = access.guard(project, caller, 'query')
    play, out = state.read_state(project), []
    for r in sorted(records(play).values(), key=lambda r: r['n']):
        if got['kind'] == 'child':
            up = records(play).get(r['via']) or r
            if caller['session_id'] not in (r['session_id'], up['session_id']):
                continue
        elif got['side'] not in (None, r['side']):
            continue
        why = dead(play, r, None if got['side'] is None else _clock(project, play, r))
        body = {k: copy.deepcopy(v) for k, v in r.items() if k not in ('session_id', 'parent', 'schema')}
        if got['side'] is None:
            body = {k: body[k] for k in ('id', 'side', 'task_id', 'by', 'status', 'at')}
        out.append(dict(body, usable=why is None and _left(play, r) != 0, why=why and why[1]))
    return out
