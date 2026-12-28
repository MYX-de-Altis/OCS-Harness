"""主导者正式入口的用户授权。Python 3.6+。

对弈者、观察者席位进场即有执行权；主导者默认 plan_only，正式入口（publish、execute_one、submit_execute）须用户授权。
两层保持不变：席位实权 permission（session.json 与调度器现值都须 execute，access.guard 核）；授权账 Authority（逐项扣额度）。

单次授权   用户批准的那一项由宿主签发 Authority.issue(..., request_id=, batch=)。席位仍是 plan_only 时，window() 只在办这一项
           请求期间把实权开到 execute，办完（无论成败）即收回；开、关都记进席位的 control.jsonl（by=session，写明授权编号）。
           窗口记着它服务的那一项（授权编号、请求编号、种类、代次），access.guard 只放行这一项：落子还须是这张授权占用的那一批。
           进程中途被杀时窗口留在盘上，但别的进程用不了；正式入口遇到它、下一条正式请求或 resume_role 时收回（window-recover）。
           当时已占用授权或已在  提交账里的那一笔，由原请求编号续办：授权仍可用时照  规则核清或首次执行；授权已撤销的只核清
           已落子的、释放没落子的，不再落子。
长期执行权 grant_standing()：经 session 的 control.grant（记 by=player）把席位实权改为 execute，并在 play.json 的 standing_execute
           记下谁、何时、原话和范围。此后主导者的正式请求可以不带 grant_id：授权账为每一项自动签发一张来自它的一次性授权
           （编号 standing/<长期授权>/<请求>），逐项可查。直到 revoke_standing()，换角色换边不使它失效。
           授予与取消另各写一条 play.events（kind=standing_execute）。
仅规划的选择 用户明确选过 plan_only 的，记在 play.json 的 plan_only_choice（谁、何时、原话或来源、范围、是否已取消；登记与取消
           另各写一条 play.events，kind=plan_only_choice），换角色、换边、续接、重启后都保持，直到用户明确取消。
           算明确选择的：进场时显式传 permission='plan_only'；换角色时 revoke_execute=True；用户经 session 的 grant 把席位改成
           plan_only（记在该席 control.jsonl，随下一次登记写进 play.json）。
           不算的：主导者的默认、对局模式的上限、玩家接管、单次窗口收回、取消长期执行权（只是回到逐次授权）。
           范围默认是整个 harness（scope.side=None），换边也管。只有观察者局里用户经 session 单改一席时才限定那一方；限定的
           按阵营名认，不随用户换边。
           取消：clear_plan_only()；授予长期执行权；用户经 session 的 grant 改回 execute。它与长期执行权不同时有效，后说的算。

来源       check_user() 是用户授权的唯一核对口径：by=user、写明用户原话、席位配置了玩家口令时
           口令相符（control.check_token），没有配置口令的只凭原话；带模型会话身份（main、coordinator、seat、child）的调用一律
           拒绝。长期执行权、仅规划的取消、单次授权（ScopedHost.grant_once）、指定和撤销子任务（designate、undelegate）、覆盖用户
           存档（overwrite_save）都用它，不另要真人确认通道 vouch。人工定论不在此列，仍须 vouch。
           只能由宿主在确认来自用户后调用，不在模型可用的动作里。
"""
import contextlib
import copy
import sqlite3
import threading
import uuid
from pathlib import Path

from roles import access, state
from roles.state import RoleError

SCHEMA = 'ocs.standing/1'
KEY = 'standing_execute'
PLAN_SCHEMA = 'ocs.plan_only/1'
PLAN = 'plan_only_choice'
# _set_permission 也经 control.grant 写日志（by=player）；这些前缀是角色入口自己写的，已另行登记，不再当作用户经 session 的选择
OURS = ('用户授予长期执行权 ', '用户取消长期执行权：', '用户取消仅规划的选择：')
ALLOWS = dict(publish=('publish',), execute_one=('execute_one', 'submit_execute'))     # 窗口服务的请求种类 → 可用的正式入口
_LOCAL = threading.local()


def _need(ok, code, why):
    if not ok:
        raise RoleError(why, code, [why])


# 查询 -----------------------------------------------------------------------
def standing(play_or_project, side=None):
    """有效的长期执行权记录（副本），没有或已取消返回 None。说明见 roles.entry.standing_execute。
    给对局目录时另看席位日志：用户此后经 session 改成仅规划的，不再有效。"""
    play, project = play_or_project, None
    if not isinstance(play, dict):
        project = play
        try:
            play = state.read_state(play)
        except RoleError as e:
            if e.code == 'no_play':
                return None
            raise
    r = play.get(KEY)
    if not isinstance(r, dict) or r.get('status') != 'active' or r['scope']['game_id'] != play.get('game_id'):
        return None
    side = side if side is not None else play.get('side')
    if side is not None and r['scope']['side'] not in (None, side):
        return None
    if project is not None and _overlap(r, _effective(project, play)[0]):
        return None
    return copy.deepcopy(r)


# 用户明确选择的仅规划 -----------------------------------------------------------
def plan_only_choice(play_or_project, side=None):
    """用户明确选择而未取消的“仅规划”记录（副本），没有返回 None。说明见 roles.entry.plan_only_choice。"""
    if isinstance(play_or_project, dict):
        rec = _registered(play_or_project)
    else:
        try:
            play = state.read_state(play_or_project)
        except RoleError as e:
            if e.code == 'no_play':
                return None
            raise
        rec = _effective(play_or_project, play)[0]
    return copy.deepcopy(rec) if rec and side in (None, rec['scope']['side'] or side) else None


def _registered(play):
    r = play.get(PLAN)
    return r if isinstance(r, dict) and r.get('status') == 'active' and r['scope']['game_id'] == play.get('game_id') else None


def _overlap(a, b):
    """两条记录的范围是否相交（有一条为空即不相交）。"""
    return bool(a and b) and (None in (a['scope']['side'], b['scope']['side']) or a['scope']['side'] == b['scope']['side'])


def _logs(project, sides):
    """各代管席位主线的控制日志 {阵营: 行}。会话读不了、席位不在本机时没有这一项。只读。"""
    ws, _ = state.session_modules()
    project, out = Path(project).resolve(), {}
    try:
        sess = ws.load(project)
        for s in sides:
            if ((sess.get('seats') or {}).get(s) or {}).get('control') == 'harness':
                out[s] = ws.read_jsonl(ws.layout(project, sess, s, 'main')['log'])
    except (ws.SessionError, ValueError, OSError):
        pass                                           # 会话的问题由 state.verify 报告
    return out


def _effective(project, play):
    """play.json 的登记并上用户此后经 session 的 grant 改过的席位。返回 (有效记录或 None, 与登记不同, 依据的日志行)。只读。

    登记里的 log 是登记当时各席日志的行数，只看其后的行；一席改过几次以最后一次为准。"""
    rec, sides = _registered(play), state.seated(play.get('role'), play.get('sides') or [], play.get('side'))
    marks, said = (play.get(PLAN) or {}).get('log') or {}, {}
    for s, rows in _logs(project, sides).items():
        for r in rows[marks.get(s, 0):]:
            if r.get('cmd') == 'grant' and r.get('by') == 'player' and 'permission' in (r.get('change') or {}) \
                    and not str(r.get('reason')).startswith(OURS):
                said[s] = r
    if not said:
        return rec, False, None
    only = rec['scope']['side'] if rec else None
    held = [s for s in sides if (said[s]['change']['permission'] == 'plan_only' if s in said else rec and only in (None, s))]
    row = max(said.values(), key=lambda r: r['at'])
    if held:
        side = None if len(held) == len(sides) else held[0]
        if rec and side == only:
            return rec, False, None
        s, row = max(((s, said[s]) for s in held if s in said), key=lambda x: x[1]['at'], default=(None, row))
        if s is None:                                  # 只是把其中一席改回了执行：原选择缩到其余的一席
            return dict(rec, scope=dict(rec['scope'], side=side)), True, row
        return choice(play, 'session', row['reason'], side, 'session/{}/{}/{}'.format(play['epoch'], s, row['n']),
                      at=row['at']), True, row
    if rec and only not in [None] + sides:             # 限定的那一方现在不由本机代管，照留
        return rec, False, None
    return None, bool(rec), row


def choice(play, source, reason, side, cid, at=None, log=None, **extra):
    """一条新的仅规划选择。source：enter 进场、switch 换角色时取消执行权、session 用户经 session 改席位授权。"""
    return dict(schema=PLAN_SCHEMA, id=cid, status='active', by='user', source=source, reason=reason,
                chosen_at=at or state._now(), scope=dict(game_id=play['game_id'], side=side),
                chosen_in=dict(role=play['role'], side=play['side'], epoch=play.get('epoch') or 0), cancelled=None,
                log=log or {}, **extra)


def choice_event(rec, action='choose'):
    how = rec['cancelled'] if action == 'cancel' else dict(reason=rec['reason'], at=rec['chosen_at'])
    return dict(id='plan-only-{}-{}'.format(action, rec['id']), kind=PLAN, action=action, choice_id=rec['id'], by='user',
                source=rec['source'], reason=how['reason'], scope=rec['scope'], at=how['at'])


def log_marks(project, sides):
    return {s: len(rows) for s, rows in _logs(project, sides).items()}


def _cancelled(rec, reason, log, **extra):
    return dict(rec, status='cancelled', cancelled=dict(by='user', reason=reason, at=state._now(), **extra), log=log)


def _revoked(rec, reason, **extra):
    """长期执行权改为已取消的 (记录, 事件)。"""
    at = state._now()
    return (dict(rec, status='revoked', revoked=dict(by='user', reason=reason, at=at, **extra)),
            dict(id='standing-revoke-' + rec['id'], kind=KEY, action='revoke', grant_id=rec['id'], by='user', reason=reason,
                 at=at, **extra))


def settle_choice(project):
    """把用户经 session 作出或取消的仅规划选择写进 play.json，随之失效的长期执行权一并登记取消。没有出入时不写。
    换角色封存席位目录之前必须先做：退出一方的日志随后就读不到了。返回现行登记的 play。"""
    play = state.read_state(project)
    rec, changed, row = _effective(project, play)
    if not changed:
        return play
    log = log_marks(project, state.seated(play['role'], play['sides'], play.get('side')))
    old, events = _registered(play), []
    if rec is None:
        rec = _cancelled(old, row['reason'], log, source='session')
        events.append(choice_event(rec, 'cancel'))
    else:
        rec = dict(rec, log=log)
        events.append(dict(choice_event(rec), id='plan-only-choose-{}/{}'.format(rec['id'], play['revision'])))
    patch = {PLAN: rec, 'events': events}
    long_term = play.get(KEY) or {}
    if rec['status'] == 'active' and long_term.get('status') == 'active' and _overlap(long_term, rec):
        patch[KEY], ev = _revoked(long_term, rec['reason'], plan_only=rec['id'])
        events.append(ev)
    return state.update_state(project, play['revision'], play['epoch'], 'plan-only-settle/{}'.format(play['revision']), patch)


def clear_plan_only(project, by=None, reason=None, caller=None, token=None):
    """用户明确取消仅规划的选择。席位随即按角色规则得到执行权：对弈者、观察者为 execute，主导者仍是 plan_only（须授权）；
    对局模式不许执行时只改登记。中断在半途的，再调一次补完。

    返回 {status: cleared|none, record, permission}；permission 是现在的实权（被玩家接管时要到交回后才生效）。"""
    from roles import entry
    project = Path(project).resolve()
    play = state.read_state(project)
    _open_to_change(project)
    seated = state.seated(play['role'], play['sides'], play.get('side'))
    token = check_user(project, seated, by, reason, caller, token, '取消仅规划的选择')
    if _effective(project, play)[0] is None:
        play = settle_choice(project)
        return dict(status='none', record=copy.deepcopy(play.get(PLAN)), permission=state.verify(project)['permission'])
    play = settle_choice(project)
    rec = _registered(play)
    ws, _ = state.session_modules()
    if entry.default_permission(play['role']) == 'execute' and ws.MATRIX[ws.line_mode(ws.load(project))]['cap'] == 'execute':
        for s in seated:
            if rec['scope']['side'] in (None, s):
                _set_permission(project, s, 'execute', token, '用户取消仅规划的选择：' + reason)
    real = state.verify(project)['permission']
    rec = _cancelled(rec, reason, log_marks(project, seated))
    play = state.update_state(project, play['revision'], play['epoch'], 'plan-only-clear/{}'.format(play['revision']),
                              {PLAN: rec, 'permission': real, 'events': [choice_event(rec, 'cancel')]})
    return dict(status='cleared', record=copy.deepcopy(play[PLAN]), permission=real)


# 授予与取消 -------------------------------------------------------------------
def _user_only(by, caller, what):
    _need(caller is None, 'not_user', '{}只能由用户本人提出：不收任何会话身份，模型会话不能给自己授权'.format(what))
    _need(by == 'user', 'not_user', '{}须由用户本人提出（by=user）'.format(what))


def _check_token(project, sides, token):
    """逐席核玩家口令（席位没有配置的不要求）；任何一席不符即拒绝，此时还什么都没改。token 也可以是当场向玩家取口令的函数，
    只在有席位配置了口令时才调用一次。返回用过的口令。"""
    ws, control = state.session_modules()
    for s in sides:
        with control.Seat(project, s, 'main') as seat:
            if callable(token):
                if not (seat.sess['seats'][s].get('auth') or {}).get('player'):
                    continue
                token = token()
            try:
                control.check_token(seat, token)
            except ws.SessionError as e:
                raise RoleError(str(e), e.code)
    return None if callable(token) else token


def check_user(project, sides, by, reason, caller=None, token=None, what='授权'):
    """用户授权的唯一核对口径，见文件开头“来源”。sides 是要核口令的席位。返回用过的口令。"""
    _user_only(by, caller, what)
    _need(isinstance(reason, str) and reason.strip(), 'bad_grant', what + '须写明用户原话')
    return _check_token(Path(project).resolve(), sides, token)


def _open_to_change(project):
    from roles import commit, entry
    _need(not commit.frozen(project), 'transition_frozen', '角色迁移冻结中：迁移了结后再改执行权')
    entry._no_transition(project, '修改执行权')


def _set_permission(project, side, permission, token, reason):
    """经 control.grant 改席位的常设实权，立即生效；返回改后的实权。"""
    ws, control = state.session_modules()
    try:
        with control.Seat(project, side, 'main') as seat:
            row = control.grant(seat, token, dict(permission=permission), (), reason)
            c = control.control_state(seat)
            # 角色流程里没有人替它 flush 排队的授权：只改实权，正在办理的指令原样保留
            queued = [{k: v for k, v in q.items() if k != 'permission'} for q in c['queued']]
            opened = c.pop('window', None)             # 用户已直接改了实权：单次窗口的记号作废，不再由它收回
            if row['effect'] == 'queued' or queued != c['queued'] or opened:
                c['queued'] = [q for q in queued if q]
                if row['effect'] == 'queued':
                    control.write_authority(seat.sch, dict(permission=permission), False)
                control.record(seat, c, 'grant-now', reason, 'immediate', after=control.current_authority(seat.sch),
                               by='session')
    except ws.SessionError as e:
        raise RoleError('席位执行权没有改成：' + str(e), e.code)
    return _real(project, side)


def _real(project, side):
    play = state.read_state(project)
    ws, control = state.session_modules()
    return access.seat_runtime(project, ws.load(project), side, 'main', project.name,
                               (play.get('startup') or {}).get('seal'))['permission']


def grant_standing(project, grant, caller=None, token=None, overwrite_save=None):
    """用户授予主导者长期执行权。grant = {grant_id, by='user', reason=用户原话[, side]}；side 省略为本局不限阵营。

    同一 grant_id 重复调用不重复授予（上次中断在半途的会补完）；取消过的编号不能再用。此前明确选过仅规划的，随之取消。
    落子结果默认另存副本；用户指定 overwrite_save（一份存档）时，此后每次落子另写到那份存档上，随这份执行权取消而停止。
    返回 {status: granted|exists, record, permission}；permission 是席位现在的实权（被玩家接管时要到交回后才生效）。"""
    from roles import manual_moves
    project = Path(project).resolve()
    _need(isinstance(grant, dict) and set(grant) <= {'grant_id', 'by', 'reason', 'side'}, 'bad_grant',
          '长期执行权的授予须为 {grant_id, by, reason[, side]}')
    _user_only(grant.get('by'), caller, '长期执行权')
    gid, reason, only = grant.get('grant_id'), grant.get('reason'), grant.get('side')
    _need(isinstance(gid, str) and gid.strip() and '/' not in gid, 'bad_grant', '授权须有 grant_id（不含 /）')
    play = state.read_state(project)
    side = play.get('side')
    _need(play['role'] == 'director', 'wrong_role', '只有主导者需要用户授予执行权；对弈者和观察者席位默认就有')
    _need(only in (None, side), 'wrong_side', '只能授予用户所在的一方 {}'.format(side))
    _open_to_change(project)
    old = play.get(KEY) or {}
    active = old.get('status') == 'active'
    _need(not active or (old['id'], old['reason'], old['scope']['side']) == (gid, reason, only), 'standing_active',
          '已有长期执行权 {}：要改范围先取消'.format(old.get('id')))
    eid = 'standing-grant-' + gid
    _need(active or not any(e.get('id') == eid for e in play.get('events') or []), 'bad_grant',
          '授权编号 {} 用过并已取消，不能再用'.format(gid))
    token = check_user(project, [side], grant.get('by'), reason, caller, token, '长期执行权')
    if overwrite_save is not None:
        manual_moves.check_target(project, overwrite_save)         # 不能覆盖的，什么都不授予
    real = _set_permission(project, side, 'execute', token, '用户授予长期执行权 {}：{}'.format(gid, reason))
    held = plan_only_choice(project)
    if held and only is not None and held['scope']['side'] not in (None, only):
        held = None                                    # 用户只限定了另一方，不受这次授予影响
    if active and play.get('permission') == real and not held:
        if overwrite_save is not None:
            manual_moves.order_overwrite(project, overwrite_save, reason, grant_id=gid)
        return dict(status='exists', record=standing(play), permission=real)
    play = state.read_state(project)
    patch = dict(permission=real)
    if not active:
        at = state._now()
        rec = dict(schema=SCHEMA, id=gid, status='active', by='user', reason=reason, granted_at=at,
                   scope=dict(game_id=project.name, side=only, actions=list(access.ROLES['formal'])),
                   granted_in=dict(role=play['role'], side=side, epoch=play['epoch']), revoked=None)
        patch.update({KEY: rec, 'events': [dict(id=eid, kind=KEY, action='grant', grant_id=gid, by='user', reason=reason,
                                                scope=rec['scope'], at=at)]})
    if held:                                           # 授予长期执行权就是明确取消仅规划
        done = _cancelled(held, reason, log_marks(project, [side]), grant_id=gid)
        patch[PLAN] = done
        patch.setdefault('events', []).append(choice_event(done, 'cancel'))
    play = state.update_state(project, play['revision'], play['epoch'],
                              'standing-grant/{}/{}'.format(gid, play['revision']), patch)
    if overwrite_save is not None:                     # 授权记妥之后才登记；中断了用同一编号重做即补上
        manual_moves.order_overwrite(project, overwrite_save, reason, grant_id=gid)
    return dict(status='exists' if active else 'granted', record=standing(play), permission=real)


def revoke_standing(project, by=None, reason=None, caller=None, token=None):
    """用户取消长期执行权：登记先改为 revoked（由它签发而未用的一次性授权随即失效），主导者席位随后降回 plan_only。

    当前角色默认就有执行权（换成了对弈者 / 观察者）时只取消登记，不动席位实权。重复取消不重复登记，但仍确保席位已降回。
    返回 {status: revoked|none, record, permission}。"""
    from roles import entry
    project = Path(project).resolve()
    play = state.read_state(project)
    _open_to_change(project)
    token = check_user(project, state.seated(play['role'], play['sides'], play.get('side')), by, reason, caller, token, '取消长期执行权')
    rec = copy.deepcopy(play.get(KEY) or None)
    active = bool(rec) and rec.get('status') == 'active'
    if active:
        rec, ev = _revoked(rec, reason)
        from roles import manual_moves
        manual_moves.stop_overwrite(project, rec['id'])
        play = state.update_state(project, play['revision'], play['epoch'], 'standing-revoke/' + rec['id'],
                                  {KEY: rec, 'events': [ev]})
    real = play.get('permission')
    if entry.default_permission(play['role']) == 'plan_only':
        real = _set_permission(project, play['side'], 'plan_only', token, '用户取消长期执行权：' + reason)
        if play.get('permission') != real:
            play = state.update_state(project, play['revision'], play['epoch'],
                                      'standing-lower/{}'.format(play['revision']), dict(permission=real))
    return dict(status='revoked' if active else 'none', record=rec, permission=real)


def overwrite_save(project, save=None, by=None, reason=None, caller=None, token=None, now=False, off=False):
    """用户指定把落子结果同时写到自己的一份存档上（默认只存副本，不动用户的文件）。来源核法同授权。

    save    此后每次落子都写到这份存档，直到 off=True。覆盖前原件留底，用户在此期间改动过的不覆盖
    now     只把此刻的最新盘面写过去一次
    返回 roles.manual_moves.latest() 的结果。"""
    from roles import manual_moves
    play = state.read_state(project)
    check_user(project, state.seated(play['role'], play['sides'], play.get('side')), by, reason, caller, token, '覆盖存档')
    _need((save is None) == bool(off) and not (now and off), 'bad_argument', '给出要覆盖的存档，或用 off 停止覆盖，二者取一')
    if off:
        manual_moves.stop_overwrite(project)
        return manual_moves.latest(project)
    return manual_moves.order_overwrite(project, save, reason, now=now)


# 单次授权的执行窗口 --------------------------------------------------------------
def _write(control, seat, c, permission, cmd, reason, **extra):
    """改实权而不撤下任何未办指令；同时写 session.json、调度器和控制日志（by=session）。"""
    before = control.current_authority(seat.sch)
    control.set_seat(seat, dict(permission=permission))
    control.write_authority(seat.sch, dict(permission=permission), False)
    control.record(seat, c, cmd, reason, 'immediate', before=before, after=control.current_authority(seat.sch),
                   by='session', **extra)


def _shut(project, side, branch, grant_id=None, crashed=False):
    """收回 window 开出的实权。不是它开的（用户已另行授予或收回）就不动，返回 None。
    crashed：开窗的进程已中断。另记 cmd=window-recover，列出这张授权名下仍未了结的提交。"""
    ws, control = state.session_modules()
    with control.Seat(project, side, branch) as seat:
        c = control.control_state(seat)
        w = c.get('window')
        if not w or grant_id not in (None, w['grant_id']):
            return None
        seat.open()
        c['window'] = None
        if c.get('saved'):                             # 期间被玩家接管：交回时也不恢复成 execute
            c['saved'] = dict(c['saved'], permission='plan_only')
        if not crashed:
            _write(control, seat, c, 'plan_only', 'window-close', '单次授权 {} 办理结束，收回执行权'.format(w['grant_id']))
            return w
        from roles import commit
        left = [x['commit_id'] for x in commit.inflight(project, branch) if x['side'] == side]
        why = '崩溃恢复收回：办理单次授权 {}（请求 {}）的进程已中断，执行权收回'.format(w['grant_id'], w.get('request_id') or '未记')
        if left:
            why += '；提交 {} 尚未了结，以原请求编号再次请求即核清，不重做'.format('、'.join(left))
        _write(control, seat, c, 'plan_only', 'window-recover', why, inflight=left,
               window={k: v for k, v in w.items() if k != 'token'})
        return dict(side=side, branch=branch, request_id=w.get('request_id'), inflight=left)


def _lock(project, side, branch):
    """开窗期间一直持有的文件锁，进程退出即由系统释放。拿不到抛 RoleError(state_busy)。"""
    return state.PlayLock(project / 'roles' / 'commit' / '{}.{}.window'.format(branch, side), 0)


def _mine():
    """本线程正开着的窗口 {(对局目录, 阵营, 分支): token}。只在内存里：重启后对不上，残留的窗口因此不能用。"""
    if not hasattr(_LOCAL, 'open'):
        _LOCAL.open = {}
    return _LOCAL.open


def window_refusal(project, side, branch, rt, epoch, action, ins=None):
    """席位的 execute 来自单次窗口时，这个动作不能用它的原因；能用时返回 None。只读。rt 是 access.seat_runtime 的结果。

    只有本线程开着的这个窗口、同一代次、同一类请求能用。submit_execute 另核指令（ins，没给时取席位的待办）正由这张授权占用；
    只为核清原提交而开的窗口（recovering）一律不许落子。"""
    from host_adapter.authority import holds
    w = rt['window']
    if not w.get('token') or _mine().get((str(project), side, branch)) != w['token']:
        return '单次授权 {} 的执行窗口不属于本次请求'.format(w.get('grant_id'))
    if w.get('epoch') not in (None, epoch):
        return '执行窗口属于此前的角色代次'
    if w.get('kind') and any(action in v for v in ALLOWS.values()) and action not in ALLOWS[w['kind']]:
        return '这次单次授权只用于 ' + w['kind']
    if action == 'submit_execute':
        if w.get('recovering'):
            return '本次只核清原提交，不再落子'
        if not holds(rt['path'], w['grant_id'], ins or rt['open']):
            return '这条指令不是单次授权 {} 批准并占用的那一批'.format(w['grant_id'])
    return None


def reclaim(project, side, branch='main', quiet=False):
    """收回进程中断留下的窗口，返回 {side, branch, request_id, inflight}。没有窗口、仍有进程在用、或迁移冻结中（由迁移重定
    实权）时不动，返回 None。quiet：写不进去也不报错（门禁已经拒绝，留待下次收回）。"""
    from roles import commit
    project = Path(project).resolve()
    try:
        if commit.frozen(project, branch):
            return None
        lock = _lock(project, side, branch)
        try:
            lock.__enter__()
        except RoleError:
            return None
        try:
            return _shut(project, side, branch, crashed=True)
        finally:
            lock.__exit__()
    except (ValueError, OSError, sqlite3.Error):
        if not quiet:
            raise
        return None


def recover_windows(project):
    """重新进入本局时逐席逐分支收回残留窗口，返回收回了的（reclaim 的结果）。没有残留时不写任何文件。"""
    project = Path(project).resolve()
    ws, _ = state.session_modules()
    try:
        sess = ws.load(project)
    except ws.SessionError:
        return []                                      # 会话读不了：由随后的 state.verify 报告
    out = []
    for side in sorted(sess.get('seats') or {}):
        if sess['seats'][side].get('control') != 'harness':
            continue
        for branch in ['main'] + [b['id'] for b in sess.get('branches') or [] if b['side'] == side]:
            f = ws.layout(project, sess, side, branch)['control']
            if f.is_file() and ws.read_json(f).get('window'):
                got = reclaim(project, side, branch)
                if got:
                    out.append(got)
    return out


@contextlib.contextmanager
def window(project, side, grant_id=None, branch='main', request=None):
    """办一项已获单次授权的请求期间，把主导者席位的实权开到 execute。grant_id 为 None 时只清理上次崩溃留下的窗口。

    request = {request_id, kind, epoch[, recovering]}：窗口所服务的那一项，随记号落盘，access.guard 据此核对。
    recovering=True：授权已不能再用，只为核清已经占用的原提交而开，不许落子。
    调用前须已核过调用方身份与授权可用（director.director_request）。席位实权本来就是 execute、或被玩家接管、暂停时
    不改任何东西。同一席位同时只开一个窗口，占用时抛 RoleError(mutex_busy)。"""
    project = Path(project).resolve()
    ws, control = state.session_modules()

    def look():
        a = ws.authority(ws.load(project), side, branch)
        with control.Seat(project, side, branch) as seat:
            s = seat.open().s
            c = control.control_state(seat)
            return c, a['permission'] == 'execute' and s['permission'] == 'execute'
    c, able = look()
    if not c.get('window') and (able or grant_id is None):
        yield False
        return
    lock = _lock(project, side, branch)
    try:
        lock.__enter__()
    except RoleError:
        raise RoleError('另一项单次授权的执行正在办理，稍后再试', 'mutex_busy')
    try:
        if look()[0].get('window'):                    # 持锁者已不在：上次进程中断留下的
            _shut(project, side, branch, crashed=True)
        c, able = look()
        if grant_id is None or able or c['holder'] == 'player' or c['state'] == 'paused':
            yield False
            return
        key, token = (str(project), side, branch), uuid.uuid4().hex
        req = {k: (request or {}).get(k) for k in ('request_id', 'kind', 'epoch', 'recovering')}
        try:
            with control.Seat(project, side, branch) as seat:
                seat.open()
                c = control.control_state(seat)
                c['window'] = dict(req, grant_id=grant_id, at=ws.now(), token=token)
                ws.write_json(seat.p['control'], c)    # 先留记号：此后任何一步中断都能认出并收回
                _write(control, seat, c, 'execute', 'window-open', '用户单次授权 {}：{}'.format(
                    grant_id, '只为核清已占用的原提交开放，不落子' if req['recovering'] else '只在办这一项期间开放执行'))
        except ws.SessionError as e:                   # 例如模式不许执行
            _shut(project, side, branch, grant_id)
            raise RoleError('单次授权不能开放执行：' + str(e), e.code)
        _mine()[key] = token
        try:
            yield True
        finally:
            _mine().pop(key, None)
            _shut(project, side, branch, grant_id)
    finally:
        lock.__exit__()
