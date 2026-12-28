"""调用身份核验：共享门禁 guard(project, caller, action, point)。

caller（CONTRACT.md 共享字段）只当作“我自称是谁”的线索，逐项与宿主登记核对，不信报文：
  - 身份：play.json 的会话登记——主会话（对弈者 / 主导者的主对话，登记在 sessions.seats[本方]）、
    协调者（sessions.coordinator）、分方会话（sessions.seats[阵营]）、子任务（sessions.children[task_id]）；
    kind 须与本局角色相符，session_id 须是该位置当前登记的会话（被替换的旧会话即失效），epoch 须是当前代次。
  - 启动封存与局号：play.json 登记的封存仍是当前这一份，caller 与 point 的局号、封存一致。
  - 运行库：caller 所在一方、分支的实际 runtime.db（按 session.json 的目录布局定位），其中登记的阵营、分支、
    对局与封存都要相符；caller 或 point 带了 runtime 路径时须就是这一份（换库即拒）。
  - 实时控制：session.json 里该方确由本机代管（与角色应有的配置一致）；玩家整席接管或暂停时，推动席位的动作停止。
  - 单次授权的执行窗口（roles.authorization.window）：席位的 execute 若来自窗口，只有开窗的那一项请求能用；
    正式入口遇到进程中断留下的窗口即拒绝（plan_only）并当场收回。这是本门禁唯一的写入。
  - 子任务的执行：默认没有。主会话或玩家经 roles.delegation 开放后，publish、execute_one 才放行，且父会话自己此刻也要有；
    submit、submit_execute、recover 不给子任务，正式提交以席位的身份进行。
  - 行动范围与权限：动作须在该角色（分方会话用 seat_session 表，子任务再取父会话与登记范围的交集）允许之列；
    正式入口（roles.json 的 formal）还须席位实权为 execute（会话配置与调度器现值都是 execute）。
协调者只有派发、汇报、提前终止和全知视角，没有任何一方的决策权。

拒绝时抛 RoleError（code 见下方 CODES）；通过时返回只含核对结论的投影（不含文件路径）。
动作词表取 roles.json：actions 是角色动作；entries 是宿主内部入口（publish、submit、submit_execute、recover、
coordinator_end、omniscient_view、declare_option、sync），各自写明借用哪项角色动作（needs）、限哪些 kind。formal 列出须实权 execute 的
正式入口；drive 列出玩家整席接管或暂停时停止的动作。submit 只登记回执（含玩家动手后报回的），不算正式执行；
由本机执行器真正执行行动或推进时用 submit_execute。

另外提供：issue（按登记的会话标识签发 caller）、register_main / register_child（宿主登记主会话与子任务）、
allowed（只查询、不抛错的 permit）、loop_guard（给 host_adapter.play.PlayerLoop 的四参数回调）。
roles.entry.permit 保留原样，供旧入口按角色做只读查询。Python 3.6+。
"""
import json
from copy import deepcopy
from pathlib import Path

from roles import state
from roles.state import RoleError

HERE = Path(__file__).resolve().parent
ROLES = json.loads((HERE / 'roles.json').read_text('utf8'))

KINDS = ('main', 'coordinator', 'seat', 'child')
FIELDS = ('game_id', 'branch', 'session_id', 'epoch', 'kind', 'side')
SELF_CLAIMS = ('seat_session', 'role', 'permission', 'allow', 'title')   # 报文不能自报的东西
KIND_ROLES = dict(main=('opponent', 'director'), coordinator=('observer',), seat=('observer',))
CHILD_CAP = ('query', 'local_loop')                                   # 子任务登记时最多到这些，再与父会话取交集
CHILD_FORMAL = ('publish', 'execute_one')                              # 子任务默认没有，由 roles.delegation 逐个开放
CODES = ('bad_caller', 'self_claimed', 'game_mismatch', 'seal_mismatch', 'stale_epoch', 'wrong_role', 'wrong_side',
         'unregistered', 'stale_session', 'bad_branch', 'runtime_mismatch', 'not_assembled', 'seat_mismatch',
         'unknown_action', 'action_denied', 'plan_only', 'mode_forbids', 'taken_over', 'paused')


def _refuse(code, why, problems=None):
    raise RoleError(why, code, problems or [why])


def _need(ok, code, why):
    if not ok:
        _refuse(code, why)


def _text(x):
    return isinstance(x, str) and bool(x.strip())


def _sid(reg):
    """会话登记的标识：登记项是 {id, ...} 或旧式字符串。"""
    return reg.get('id') if isinstance(reg, dict) else reg


# 报文形状 ---------------------------------------------------------------
def read_caller(caller):
    """只核形状：六个共享字段齐全、类型正确；子任务另带 parent_id、task_id；不得自报角色、权限、seat_session。"""
    _need(isinstance(caller, dict), 'bad_caller', 'caller 须为字典（{}）'.format('、'.join(FIELDS)))
    claims = sorted(k for k in SELF_CLAIMS if k in caller)
    _need(not claims, 'self_claimed', 'caller 不能自报 {}：角色和权限只取宿主登记'.format('、'.join(claims)))
    missing = [k for k in FIELDS if k not in caller]
    _need(not missing, 'bad_caller', 'caller 缺字段：' + '、'.join(missing))
    c = {k: caller[k] for k in FIELDS}
    _need(c['kind'] in KINDS, 'bad_caller', 'caller.kind 取 ' + '、'.join(KINDS))
    _need(all(_text(c[k]) for k in ('game_id', 'branch', 'session_id')), 'bad_caller',
          'game_id、branch、session_id 须为非空字符串')
    _need(type(c['epoch']) is int and c['epoch'] >= 0, 'bad_caller', 'epoch 须为非负整数')
    if c['kind'] == 'coordinator':
        _need(c['side'] is None, 'bad_caller', '协调者不持有任何一方：side 须为空')
    elif c['kind'] in ('main', 'seat'):
        _need(_text(c['side']), 'bad_caller', '{} 须带 side'.format(c['kind']))
    if c['kind'] == 'child':
        _need(_text(caller.get('parent_id')) and _text(caller.get('task_id')), 'bad_caller',
              '子任务须带 parent_id、task_id')
        c.update(parent_id=caller['parent_id'], task_id=caller['task_id'])
    if caller.get('runtime') is not None:
        c['runtime'] = caller['runtime']
    return c


# 宿主登记 ---------------------------------------------------------------
def _seat_reg(play, side):
    return (play.get('sessions') or {}).get('seats', {}).get(side)


def identify(play, c):
    """caller 与 play.json 的会话登记核对。返回 (登记位置, 父会话身份或 None)。不读席位库。"""
    role, sessions = play.get('role'), play.get('sessions') or {}
    seats = sessions.get('seats') or {}
    kind, sid = c['kind'], c['session_id']
    if kind == 'child':
        kids = sessions.get('children') or {}
        reg = kids.get(c['task_id'])
        _need(isinstance(reg, dict), 'unregistered', '子任务 {} 没有登记'.format(c['task_id']))
        _need(reg.get('id') == sid, 'stale_session', '不是子任务 {} 登记的会话'.format(c['task_id']))
        _need(reg.get('parent') == c['parent_id'], 'unregistered', '子任务的父会话与登记不符')
        _need(reg.get('side') == c['side'], 'wrong_side', '子任务的阵营与登记不符')
        _need(reg.get('epoch') == play['epoch'], 'stale_epoch', '子任务是上一代次登记的，已失效')
        parent = dict(game_id=c['game_id'], branch=reg.get('branch', 'main'), session_id=reg['parent'],
                      epoch=c['epoch'], kind=reg.get('parent_kind'), side=reg.get('side'))
        _need(parent['kind'] in ('main', 'coordinator', 'seat'), 'unregistered', '子任务的父会话种类无效')
        identify(play, parent)                 # 父会话被替换或换代后，它派出的子任务一并失效
        return 'children/' + c['task_id'], parent
    _need(role in KIND_ROLES[kind], 'wrong_role', '本局角色是 {}，不接受 kind={} 的调用'.format(role, kind))
    taken = {_sid(seats[s]): s for s in seats if _sid(seats[s])}
    if kind == 'coordinator':
        reg = sessions.get('coordinator')
        _need(reg is not None, 'unregistered', '协调者会话尚未登记')
        _need(_sid(reg) == sid, 'stale_session', '不是本局当前登记的协调者会话')
        return 'coordinator', None
    side = c['side']
    _need(side in seats, 'wrong_side', '本局没有为 {} 登记席位'.format(side))
    if kind == 'main':
        _need(side == play.get('side'), 'wrong_side', '主会话只代表本局登记的一方 {}'.format(play.get('side')))
    _need(sid != _sid(sessions.get('coordinator')), 'stale_session', '协调者会话不能冒用席位')
    reg = seats[side]
    _need(_sid(reg) is not None, 'unregistered', '{} 的{}尚未登记'.format(side, '主会话' if kind == 'main' else '分方会话'))
    if _sid(reg) != sid:
        _refuse('stale_session' if sid not in taken else 'wrong_side',
                '不是 {} 当前登记的会话：旧会话或别的位置的会话不能继续'.format(side))
    return 'seats/' + side, None


def _table(play, c, parent):
    """caller 适用的动作表（allow 列表）。"""
    role = ROLES['roles'][play['role']]
    if c['kind'] == 'child':
        base = _table(play, parent, None)
        reg = play['sessions']['children'][c['task_id']]
        scope = reg.get('allow')
        return [a for a in base if a in CHILD_CAP and (scope is None or a in scope)]
    if c['kind'] == 'seat':
        return list(role.get('seat_session', role)['allow'])
    return list(role['allow'])


def child_scope(play, task_id, clock=None):
    """子任务现在能做的角色动作：登记的范围，加上委托给它的执行。只读，供角色说明等投影用。"""
    from roles import delegation
    reg = ((play.get('sessions') or {}).get('children') or {}).get(task_id) or {}
    out = [a for a in reg.get('allow') or [] if a in CHILD_CAP]
    return out + (['execute_one'] if reg and delegation.allows(play, dict(task_id=task_id, session_id=reg.get('id')), clock) else [])


def resolve_action(action, table, kind):
    """动作名 → (借用的角色动作, 入口说明)。不在表内抛 action_denied；未知抛 unknown_action。"""
    entries = ROLES.get('entries') or {}
    if action in ROLES['actions']:
        _need(action in table, 'action_denied', '本会话无权：{}'.format(ROLES['actions'][action]))
        return action, ROLES['actions'][action]
    e = entries.get(action)
    _need(isinstance(e, dict), 'unknown_action', '未知动作 ' + str(action))
    _need(not e.get('kinds') or kind in e['kinds'], 'action_denied',
          '{} 只限 {} 使用'.format(action, '、'.join(e.get('kinds') or [])))
    got = next((a for a in e['needs'] if a in table), None)
    _need(got is not None, 'action_denied', '本会话无权：{}'.format(e['text']))
    return got, e['text']


# 运行库与实时控制 -----------------------------------------------------------
def _same_path(a, b):
    try:
        return Path(a).resolve() == Path(b).resolve()
    except (OSError, TypeError, ValueError):
        return False


def seat_runtime(project, sess, side, branch, game_id, seal):
    """caller 所在一方、分支的实际运行库：路径、登记的阵营 / 分支 / 对局 / 封存、实权和控制状态。只读。"""
    ws, control = state.session_modules()
    try:
        p = ws.layout(project, sess, side, branch)
        mode = ws.mode_of(sess, side, branch)
        auth = ws.authority(sess, side, branch)
    except ws.SessionError as e:
        _refuse('bad_branch' if e.code == 'no_branch' else 'seat_mismatch', '{}/{}：{}'.format(side, branch, e))
    _need(p['run'].is_file(), 'not_assembled', '{} 的 {} 分支尚未装配运行库'.format(side, branch))
    with control.Seat(project, side, branch) as seat:
        s = json.loads(json.dumps(seat.open().s))
        c = control.control_state(seat)
    problems = []
    if s.get('side') != side:
        problems.append('运行库登记的阵营是 {}'.format(s.get('side')))
    if s.get('branch', 'main') != branch:
        problems.append('运行库登记的分支是 {}'.format(s.get('branch')))
    if (s.get('links') or {}).get('session') not in (None, game_id):
        problems.append('运行库属于对局 {}'.format((s.get('links') or {}).get('session')))
    if (s.get('startup') or {}).get('seal') not in (None, seal):
        problems.append('运行库绑定的启动封存不是本局这一份')
    if problems:
        _refuse('runtime_mismatch', '{}/{} 的运行库与本局登记不符：{}'.format(side, branch, '；'.join(problems)), problems)
    live = s.get('permission')
    perm = 'execute' if live == 'execute' and auth['permission'] == 'execute' else 'plan_only'
    return dict(path=p['run'], mode=mode, permission=perm, live_permission=live, window=c.get('window'), open=s.get('open'),
                clock=dict(s.get('clock') or {}),
                control=dict(state=c.get('state'), holder=c.get('holder'), scope=c.get('scope')))


# 门禁 -----------------------------------------------------------------
def guard(project, caller, action, point=None):
    """共享门禁。caller 按宿主登记逐项核对，action 取 roles.json 的 actions 或 entries，point 为调用方读点
    （CONTRACT 的 point；可为 None，或只带 branch 等部分字段，给了的字段都要与本局一致）。
    通过时返回投影 {ok, allowed, action, needs, formal, kind, side, role, game_id, branch, session_id, epoch,
    revision, permission, control}；不通过抛 RoleError（code 见 CODES）。"""
    project = Path(project).resolve()
    ins = getattr(action, 'instruction', None)       # roles.commit.guard_action 附带的指令原文
    action = str(action) if isinstance(action, str) else action
    c = read_caller(caller)
    play = state.read_state(project)
    pt = point if isinstance(point, dict) else {}
    seal = (play.get('startup') or {}).get('seal')
    try:
        from startup.package import Package
        from startup.scan import StartupError
        Package.open(project, seal)
    except StartupError as e:
        _refuse('seal_mismatch', '启动交接包与本局登记的封存不符：' + str(e))
    _need(c['game_id'] == project.name and play.get('game_id') == project.name, 'game_mismatch',
          'caller 的对局 {} 不是本局 {}'.format(c['game_id'], project.name))
    _need(pt.get('game_id') in (None, project.name), 'game_mismatch', '读点不属于本局')
    _need(pt.get('seal') in (None, seal), 'seal_mismatch', '读点绑定的启动封存不是本局这一份')
    _need(pt.get('branch') in (None, c['branch']), 'bad_branch', '读点的分支与 caller 不符')
    _need(c['epoch'] == play['epoch'], 'stale_epoch',
          'caller 的代次 {} 已不是当前代次 {}（换过角色或换过边）'.format(c['epoch'], play['epoch']))
    where, parent = identify(play, c)
    owner = parent if c['kind'] == 'child' else c
    deputed = c['kind'] == 'child' and action in CHILD_FORMAL
    # kinds 按本人核，子任务不借父会话的身份。受托的执行先看父会话有没有这项动作，再看委托（席位时点读到之后）
    needs, text = resolve_action(action, _table(play, parent if deputed else c, parent), c['kind'])
    formal = action in ROLES.get('formal', [])
    drives = action in ROLES.get('drive', [])

    ws, control = state.session_modules()
    sess = ws.load(project)
    sides = list(play.get('sides') or sess.get('sides') or [])
    want = state.expected_controls(play['role'], sides, play.get('side'))
    for s in sides if owner['side'] is None else [owner['side']]:
        got = ((sess.get('seats') or {}).get(s) or {}).get('control')
        _need(got == want.get(s), 'seat_mismatch',
              '{} 在 session.json 里是 {}，本局角色需要 {}：实际席位配置与角色登记不符'.format(s, got, want.get(s)))
    out = dict(ok=True, allowed=True, action=action, needs=needs, formal=formal, kind=c['kind'], side=c['side'],
               role=play['role'], game_id=project.name, branch=c['branch'], session_id=c['session_id'],
               epoch=play['epoch'], revision=play['revision'], registered=where, permission=None, control=None)
    runtime = c.get('runtime') or pt.get('runtime')
    if owner['side'] is None:
        _need(c['branch'] == 'main' or any(b.get('id') == c['branch'] for b in sess.get('branches', [])),
              'bad_branch', '没有登记的分支 ' + c['branch'])
        _need(runtime is None, 'runtime_mismatch', '协调者没有本方运行库')
        _need(not formal, 'action_denied', '协调者没有正式入口')
        return out
    rt = seat_runtime(project, sess, owner['side'], c['branch'], project.name, seal)
    if runtime is not None:
        _need(_same_path(runtime, rt['path']), 'runtime_mismatch',
              '给出的运行库不是 {}/{} 登记的那一份（换库）'.format(owner['side'], c['branch']))
    if deputed:
        from roles import delegation
        delegation.require(play, c, action, rt['clock'])
    ctl, why = rt['control'], None
    if rt['window'] and rt['permission'] == 'execute':
        from roles import authorization
        why = authorization.window_refusal(project, owner['side'], c['branch'], rt, play['epoch'], action, ins)
        if why:
            rt['permission'] = 'plan_only'
            if formal:
                authorization.reclaim(project, owner['side'], c['branch'], quiet=True)    # 窗口仍有人在用时不动它
    if drives:
        _need(not (ctl['holder'] == 'player' and ctl['scope'] in (None, 'all')), 'taken_over',
              '{} 已由玩家整席接管：先 handback 再由会话{}'.format(owner['side'], text))
        _need(ctl['state'] != 'paused', 'paused', '{} 处于暂停：先恢复再{}'.format(owner['side'], text))
    if formal:
        _need(rt['mode'] != 'review', 'mode_forbids', '复盘模式下没有正式入口')
        _need(rt['permission'] == 'execute', 'plan_only',
              '{} 的实权是 plan_only（{}）：不能{}{}'.format(
                  owner['side'], why or '会话配置 / 调度器现值', text, '；须用户单次授权或授予长期执行权' if play['role'] == 'director' else ''))
    out.update(permission=rt['permission'], control=dict(ctl))
    return out


def allowed(project, caller, action, point=None):
    """只查询、不抛错：{allowed, code, reason, result}。保留给只想知道“能不能”的调用方（permit 的查询用法）。"""
    try:
        r = guard(project, caller, action, point)
        return dict(allowed=True, code=None, reason=None, result=r)
    except RoleError as e:
        return dict(allowed=False, code=e.code, reason=str(e), result=None)


def loop_guard(project):
    """给 host_adapter.play.PlayerLoop / roles.player.open_seat 的注入回调 guard(caller, action, point, stage)。"""
    def fn(caller, action, point, stage):
        return guard(project, caller, action, point)
    return fn


# 签发与登记 ---------------------------------------------------------------
def issue(project, session_id, branch='main'):
    """宿主按会话标识签发 caller：kind、side、epoch 全取登记，调用方只提供“我是哪个会话”。没登记就拒绝。"""
    project = Path(project).resolve()
    play = state.read_state(project)
    s = play.get('sessions') or {}
    base = dict(game_id=project.name, branch=branch, session_id=session_id, epoch=play['epoch'])
    if _sid(s.get('coordinator')) == session_id:
        return dict(base, kind='coordinator', side=None)
    for side, reg in sorted((s.get('seats') or {}).items()):
        if _sid(reg) == session_id:
            return dict(base, kind='seat' if play['role'] == 'observer' else 'main', side=side)
    for task, reg in sorted((s.get('children') or {}).items()):
        if isinstance(reg, dict) and reg.get('id') == session_id and reg.get('epoch') == play['epoch']:
            return dict(base, kind='child', side=reg.get('side'), branch=reg.get('branch', branch),
                        parent_id=reg['parent'], task_id=task)
    _refuse('unregistered', '会话 {} 没有登记在本局任何位置'.format(session_id))


def _commit(project, play, change_id, sessions, event):
    return state.update_state(project, play['revision'], play['epoch'], change_id,
                              dict(sessions=sessions, events=[event]))


def register_main(project, session_id, replace_reason=None):
    """登记对弈者 / 主导者的主会话（sessions.seats[本方]）。已登记同一会话时只返回现状；
    换会话须给 replace_reason，旧会话随即失效。返回签发的 caller。"""
    _need(_text(session_id), 'bad_caller', '需给出会话标识')
    project = Path(project).resolve()
    play = state.read_state(project)
    _need(play['role'] in KIND_ROLES['main'], 'wrong_role', '观察者模式没有主会话：协调者与分方会话经 Observer.register 登记')
    s = deepcopy(play['sessions'])
    side = play['side']
    old = _sid(s['seats'].get(side))
    if old == session_id:
        return issue(project, session_id)
    taken = [_sid(s.get('coordinator'))] + [r.get('id') for r in (s.get('children') or {}).values()
                                            if isinstance(r, dict)]
    _need(session_id not in taken, 'stale_session', '这个会话已登记在别的位置')
    _need(old is None or _text(replace_reason), 'unregistered', '{} 已登记主会话；换会话须说明原因'.format(side))
    s['seats'][side] = dict(id=session_id, kind='main', ready=state._now())
    ev = dict(id='main-session-{}-{}'.format(play['epoch'], session_id), kind='main_session', side=side,
              old=old, reason=replace_reason, at=state._now())
    _commit(project, play, 'register-main/{}/{}'.format(play['epoch'], session_id), s, ev)
    return issue(project, session_id)


def register_child(project, parent, task_id, session_id, allow=None):
    """父会话派出子任务时由宿主登记（sessions.children[task_id]）。父会话须通过身份核对；子任务只能再派给
    父会话权限之内、且不超过 CHILD_CAP 的动作（allow 可再收窄）；不得再派孙任务。返回签发给子任务的 caller。
    发布和执行不随登记给出，在 allow 里写了也拒绝：另由主会话 delegation.delegate 或玩家指定。"""
    _need(_text(task_id) and _text(session_id), 'bad_caller', '需给出 task_id 与会话标识')
    project = Path(project).resolve()
    p = read_caller(parent)
    _need(p['kind'] != 'child', 'action_denied', '子任务不能再派子任务')
    play = state.read_state(project)
    _need(p['game_id'] == project.name, 'game_mismatch', '父会话不属于本局')
    _need(p['epoch'] == play['epoch'], 'stale_epoch', '父会话的代次已过期')
    identify(play, p)
    cap = [a for a in _table(play, p, None) if a in CHILD_CAP]
    scope = list(cap if allow is None else allow)
    over = [a for a in scope if a not in cap]
    _need(not over, 'action_denied', '子任务不能超出父会话权限：' + '、'.join(over))
    s = deepcopy(play['sessions'])
    kids = s.setdefault('children', {})
    taken = [_sid(s.get('coordinator'))] + [_sid(r) for r in s['seats'].values()] + \
            [r.get('id') for k, r in kids.items() if k != task_id and isinstance(r, dict)]
    _need(session_id not in taken, 'stale_session', '这个会话已登记在别的位置')
    old = kids.get(task_id)
    if isinstance(old, dict) and old.get('id') == session_id and old.get('epoch') == play['epoch']:
        return issue(project, session_id, p['branch'])
    _need(old is None or old.get('epoch') != play['epoch'], 'unregistered', '子任务 {} 已登记'.format(task_id))
    kids[task_id] = dict(id=session_id, parent=p['session_id'], parent_kind=p['kind'], side=p['side'],
                         branch=p['branch'], epoch=play['epoch'], allow=scope, ready=state._now())
    ev = dict(id='child-{}-{}'.format(play['epoch'], task_id), kind='child_session', task_id=task_id,
              parent=p['session_id'], side=p['side'], at=state._now())
    _commit(project, play, 'register-child/{}/{}'.format(play['epoch'], task_id), s, ev)
    return issue(project, session_id, p['branch'])
