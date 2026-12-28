"""单方棋手入口（角色层）。用户角色与棋手能力分开：

  - 对弈者（opponent）的主对话，caller.kind = main，side = 本局登记的受托方；
  - 观察者（observer）已登记的分方席位，caller.kind = seat，session_id = 该方当前登记的会话。

两者经 open_seat() 打开同一个 host_adapter.play.PlayerLoop，走同一套规则校验。director、协调者、
子任务、已被替换或代次过期的会话都不能打开完整循环；打开后每个动作前与模型回报时，guard 再按磁盘上的
play.json 重验一次（中途换角色、换会话即停）。

门禁：始终用  的 roles.access.loop_guard(project)（access.guard 的四参数回调：宿主登记、代次、封存、运行库、
实时控制与动作权限）；open_seat(..., guard=...) 注入的（签名 guard(caller, action, point, stage)）在  之后追加。
主会话须先由宿主 access.register_main 登记，未登记的不放行。
续接：open_seat 给循环挂上来源核实（vouch，走  登记）、 共同盘面读点（common_board.current_point）
与  提交账在途清单（commit.inflight）；要发给模型的 context 先过 entry.for_model。run_seat 续接时最先查
 termination.resume_point（halt=True 不派发），单席 termination_stop 停下时调 termination.finalize（说明只发本方）。
SeatHost 是与实际宿主的边界（可注入 context、respond、recover、project_choice、verify 与受控提交
execute → commit.seat_handler），见文件末段。
本模块不调用模型、不推进对局。Python 3.6+。
"""
from copy import deepcopy

from roles import access, entry, state
from roles.entry import need

KIND = dict(opponent='main', observer='seat')


def _session_id(reg):
    return reg.get('id') if isinstance(reg, dict) else reg


def registered(play, caller):
    """caller 是否为本局当前登记的棋手。不是就抛 RoleError；是则返回该方阵营。"""
    role = play['role']
    need(role in KIND, '{}模式不能启动完整单方循环'.format(entry.ROLES['roles'][role]['title']))
    need(isinstance(caller, dict), '需给出 R0 签发的棋手上下文')
    need(caller.get('kind') == KIND[role],
         '{}模式只接受 kind={} 的棋手上下文：协调者、子任务不能冒用棋手'.format(role, KIND[role]))
    need(caller.get('game_id') == play['game_id'], '棋手上下文的对局与本局不符')
    side, sid = caller.get('side'), caller.get('session_id')
    seats = play['sessions']['seats']
    need(side in seats, '本局没有为 {} 登记棋手席位'.format(side))
    if role == 'opponent':
        need(side == play['side'], '对弈者只驱动本局受托的一方')
    need(isinstance(sid, str) and sid and sid != play['sessions'].get('coordinator'),
         '协调者不能冒用棋手席位')
    reg = _session_id(seats[side])
    if role == 'observer':
        need(reg == sid, '{} 的会话未登记或已被替换，失效会话不能继续'.format(side))
    else:
        need(reg == sid, '主对话会话未登记或与登记不符：先由宿主 access.register_main 登记')
    need(caller.get('epoch') == play.get('epoch', 0), '棋手上下文代次已过期')
    return side


def seat_guard(project, caller, role, extra=None):
    """每次重验：重读 play.json，角色未变、caller 仍是登记的棋手；再交给注入的 extra（权限 guard）。"""
    frozen = deepcopy(caller)

    def guard(c, action, point, stage):
        play = entry.read_play(project)
        need(play['role'] == role, '本局角色已改变，原循环停止')
        registered(play, frozen)
        from roles import commit
        fz = commit.frozen(project, frozen.get('branch') or 'main')
        if fz:
            raise state.RoleError('迁移 {} 冻结中，原循环停止：只允许恢复与核验'.format(fz.get('transition_id')),
                                  'frozen', [str(fz.get('transition_id'))])
        if extra is not None:
            ok = extra(c, action, point, stage)
            need(ok is not False and not (isinstance(ok, dict) and ok.get('allowed') is False),
                 '角色权限检查拒绝：' + str(action))
        return True
    return guard


def model_context(project, side, context, withheld):
    """context 的结果先过 entry.for_model（去宿主路径、私密键、非本方块）再交 ModelHost.prepare；
    被扣下的键名追加到 withheld。"""
    if context is None:
        return None

    def fn(ins):
        out = entry.for_model(context(ins), project, side)
        got = out.pop('withheld', []) if isinstance(out, dict) else []
        withheld.extend(w for w in got if w not in withheld)
        return out
    return fn


def board_point(project, branch='main'):
    """共同盘面读点：可推进（status=ok）时返回 point，否则 None（循环沿用本席已确认事件数）。"""
    from roles import common_board

    def fn():
        try:
            r = common_board.current_point(project, branch)
        except (ValueError, OSError):
            return None
        return deepcopy(r['point']) if r.get('status') == 'ok' else None
    return fn


def board_inflight(project, branch='main'):
    """提交账里未了结的正式执行（在途、待重做、回执不明）。一局一分支只许一笔在途，任何一笔都挡住本席派发。"""
    from roles import commit

    def fn():
        return commit.inflight(project, branch)
    return fn


def seat_token(host, token):
    """席位配置了玩家口令、宿主也给了口令来源 token() 时当场取一次，否则 None。核对与停续归 termination.bind_settled。"""
    need(token is None or callable(token), 'token 须为返回玩家口令的可调用对象')
    return token() if token is not None and (host.rt.sch.s.get('auth') or {}).get('player') else None


def open_seat(project, host, caller, context, respond, guard=None, lessons=True, lesson_opts=None, token=None, **kw):
    """打开一个棋手的完整单方循环。角色取本局登记，不由调用方自报；kw 照传 PlayerLoop
    （project_choice、l3、accept、session_root、recover）。 access.loop_guard(project) 始终先核；
    注入的 guard 只在其后追加核对，不能替换掉  门禁。token() 返回玩家口令，只在席位配了口令时取，用于回合末按授权续行；
    不给或口令不符时停在回合末。"""
    play = entry.current(project)
    side = registered(play, caller)
    entry.permit(project, 'full_loop', seat_session=play['role'] == 'observer')
    host.rt.sch.load()
    need(host.rt.sch.s['side'] == side, '宿主运行库不是该棋手的席位')
    state.memory_gate(host.rt.sch.s, '完整循环')
    status = entry.bind_lessons(project, host, lessons, **(lesson_opts or {}))
    from host_adapter.play import PlayerLoop
    withheld = []
    r0 = access.loop_guard(project)
    extra = r0 if guard is None else (lambda *a: r0(*a) and guard(*a))
    loop = PlayerLoop(host, play['role'], model_context(project, side, context, withheld), respond, caller=caller,
                      guard=seat_guard(project, caller, play['role'], extra), **kw)
    loop.lessons = status
    loop.withheld = withheld
    branch = caller.get('branch') or 'main'
    loop.vouch = vouch(project)
    loop.board_point = board_point(project, branch)
    loop.inflight = board_inflight(project, branch)
    from roles import termination

    termination.bind_settled(host.rt, project=project, token=seat_token(host, token))
    return loop



SEAT_OPEN = ('context', 'respond', 'guard', 'lessons', 'lesson_opts', 'project_choice', 'l3', 'accept',
             'session_root', 'recover', 'token')
SEAT_RUN = ('max_requests', 'budget', 'yield_to', 'limit', 'evidence', 'stop')
SEAT_KEYS = ('host', 'loop') + SEAT_OPEN + SEAT_RUN


def termination_stop(limit, evidence=None):
    """把  的期限接成 PlayerLoop.run_seat 的 stop：派发前按停点顺序核一次（termination.before_dispatch），
    待发指令取本席已打开的指令（没有则按普通取事核）；evidence 缺 settled 时取本席调度器的已结算回合。
    不许派发（dispatch=False）时返回  决策，否则返回 None。"""
    from roles import termination

    def stop(point, s):
        ev = dict(evidence or {})
        ev.setdefault('settled', list(s.get('settled') or []))
        ins = s.get('open') or dict(kind='NEXT')
        d = termination.before_dispatch(limit, point, ins, ev)
        return None if d['dispatch'] else d
    return stop


def run_seat(project, caller, point, callbacks):
    """驱动一个棋手席位到下一个停点并分流。

    caller： 签发的棋手上下文；point：调用方读到的时点（None 表示不核）；callbacks 取 SEAT_KEYS：
      host        该席位的 ModelHost（与 loop 二选一）；loop 已由 open_seat 打开的 PlayerLoop（复用，不重开）
      context / respond / guard / lessons / lesson_opts / project_choice / l3 / accept / session_root / token  照传 open_seat
      max_requests 本次模型请求上限；budget 总预算（见 PlayerLoop.run_seat）；yield_to  的交权入口
      limit        停点记录（compile_limit 的结果），派发前核；evidence 附加证据；stop 自定义停点核对（优先于 limit）
    返回 PlayerLoop.run_seat 的结果：保留 run() 原字段，另有 handoff（交接原因、交给谁）、instruction（指令 ID）、
    resume_ref（恢复引用）、budget（连续计量）。对方的选择：对弈者交还用户（handoff.to=user），
    观察者交还 （state=yield，并调用 yield_to）。

    recover 照传 open_seat（按原调用号取回超时的模型结果）。project 给出时 stop 外面再包一层 halted_stop：
    派发前先查  resume_point，已有生效终止记录即停（termination.resumed_halt=True）。用 limit 自带的
    termination_stop 停下（halt=True）时调 termination.finalize 落成终止事件，结果在 finalized（说明只留本方）。
    派发途中席位先停在自己的 STOP 或结算后检查点的，停下后按同一期限再核一次，到了停点就在这一次里 finalize，
    不必再调一遍。"""
    cb = dict(callbacks or {})
    need(set(cb) <= set(SEAT_KEYS), 'callbacks 只收 ' + '、'.join(SEAT_KEYS))
    loop = cb.get('loop')
    if loop is not None and cb.get('recover') is not None:

        need(callable(cb['recover']), 'recover 须为可调用对象')
        if loop.recover is None:
            loop.recover = cb['recover']
        need(loop.recover is cb['recover'], '已打开的循环挂着另一个 recover，不能中途替换')
    if loop is None:
        need(cb.get('host') is not None, 'callbacks 须给 host 或已打开的 loop')
        opts = {k: cb[k] for k in SEAT_OPEN if k in cb}
        loop = open_seat(project, cb['host'], caller, opts.pop('context', None), opts.pop('respond', None), **opts)
    else:
        need(loop.caller is not None and caller is not None and
             all(loop.caller.get(k) == caller.get(k) for k in ('game_id', 'branch', 'session_id', 'epoch', 'kind',
                                                                 'side')),
             '已打开的循环不属于这个棋手上下文')
        if project is not None:
            registered(entry.read_play(project), caller)
    stop = cb.get('stop')
    own = stop is None and cb.get('limit') is not None
    if own:
        stop = termination_stop(cb['limit'], cb.get('evidence'))
    if project is not None:
        stop = halted_stop(project, stop)
    res = loop.run_seat(point, max_requests=cb.get('max_requests', 16), budget=cb.get('budget'),
                        stop=stop, yield_to=cb.get('yield_to'))
    d = res.get('termination') or {}
    h = res.get('handoff') or {}
    if own and project is not None and not d and ('stop' in (h.get('reason'), h.get('detail')) or
                                                 h.get('detail') == 'settled'):
        d = _stopped_now(project, loop, stop) or {}
        if d:
            res['termination'] = deepcopy(d)
    if own and project is not None and d.get('stage') and d.get('halt'):
        res['finalized'] = finalize_seat(project, cb['limit'], d, loop.caller['side'])
    return res


def _stopped_now(project, loop, stop):
    """席位已停在自己的 STOP / 结算后检查点：补同步后按期限核一次停点，返回 halt 的  决策；没到停点返回 None。"""
    from roles import sync
    branch = loop.caller.get('branch') or 'main'
    if sync.sync(project, branch=branch)['status'] != 'ok':
        return None                                    # 共同盘面还没齐：不下结论，下一次 run 再核
    loop.rt.sch.load()
    d = stop(deepcopy(loop.point()), deepcopy(loop.rt.sch.s)) or {}
    return d if d.get('stage') and d.get('halt') else None


def halted_stop(project, inner=None):
    """续接时最先查 termination.resume_point；已有生效的终止记录（halt=True）时不派发任何动作，
    按记录的 outcome 停下（resumed_halt=True）；否则再交 inner（termination_stop 或自定义 stop）。"""
    from roles import termination

    def stop(point, s):
        v = termination.resume_point(project)
        if v.get('halt'):
            rec = v.get('record') or {}
            return dict(outcome=rec.get('outcome') or 'pause', reason=rec.get('reason'), category=rec.get('category'),
                        halt=True, resumed_halt=True, status=v.get('status'), event_id=v.get('event_id'),
                        resume_by=v.get('resume_by'), dispatch=deepcopy(v.get('dispatch')))
        return inner(point, s) if inner is not None else None
    return stop


def finalize_seat(project, limit, decision, side):
    """单席 termination_stop 停下时落成  终止事件（termination.finalize：记录、报告、续推点）；说明只给本方。"""
    from roles import termination
    fin = termination.finalize(project, limit, decision)
    return dict(status=fin['status'], event_id=fin.get('event_id'), dispatch=deepcopy(fin.get('dispatch')),
                notices=[deepcopy(n) for n in fin.get('notices') or [] if n.get('side') == side])



def vouch(project):
    """来源核实：按  的会话登记核对（access.read_caller 核形状、access.identify 核登记位置）。seat 来源须是
    观察者模式下本局当前代次、当前登记的那一方分方会话；user 来源须属于本局。不通过返回 False。"""
    def fn(source):
        play = state.read_state(project)
        if source.get('game_id') not in (None, play['game_id']):
            return False
        if source.get('kind') == 'seat':
            if play['role'] != 'observer':
                return False
            try:
                c = access.read_caller(source)
                if c['game_id'] != play['game_id'] or c['epoch'] != play['epoch']:
                    return False
                return access.identify(play, c)[0] == 'seats/' + c['side']
            except ValueError:
                return False
        return source.get('kind') == 'user' and play['role'] in KIND
    return fn


def _same_loop(project, caller, loop):
    need(loop.caller is not None and caller is not None and
         all(loop.caller.get(k) == caller.get(k) for k in ('game_id', 'branch', 'session_id', 'epoch', 'kind', 'side')),
         '已打开的循环不属于这个棋手上下文')
    registered(entry.read_play(project), caller)


def reply(project, caller, loop, ticket, answer, source, point=None, seat=None):
    """把用户或另一棋手的答复交给本席的原 WAIT（player_io.reply）；来源按 play.json 核实。"""
    from host_adapter import player_io
    _same_loop(project, caller, loop)
    return player_io.reply(loop, ticket, answer, source, point=point, seat=seat, vouch=vouch(project))


def import_in(project, caller, loop, ticket, item, source, verify=None, point=None, seat=None):
    """外部交来的批次、回档或文件（player_io.import_in）；来源按 play.json 核实，裸文件只供检查。

    受理后（state='accepted'）把这次回档经  提交账登入共同盘面（commit.register_external），结果在 board：
    dict(status=confirmed, commit_id, event_seq, duplicate)；登记没成时 status='failed'（code、why），席位那边已经
    受理，用同一票据、同一内容重交即补登记，不会重复受理或重复登记。会登记不上的（共同盘面不可用、有未了结提交、
    本席不在共同盘面末尾）在受理之前就拒绝，席位不动。"""
    from host_adapter import player_io
    _same_loop(project, caller, loop)
    branch = caller.get('branch') or 'main'
    if verify is not None and isinstance(item, dict) and item.get('kind') in ('batch', 'return'):
        why = _import_blocked(project, branch, loop, ticket)
        if why:
            return dict(state='refused', reason=why[0], text=why[1])
    out = player_io.import_in(loop, ticket, item, source, verify=verify, point=point, seat=seat,
                              vouch=vouch(project))
    if out.get('state') == 'accepted':
        out['board'] = _register_import(project, branch, caller, loop, ticket, item, source)
    return out


def _import_blocked(project, branch, loop, ticket):
    """受理外部回档前核共同盘面能否登记。原问题已关闭（重放）时不核：那是在补登记。返回 (code, 原因) 或 None。"""
    from roles import commit, common_board, sync
    loop.rt.sch.load()
    s = loop.rt.sch.s
    if not isinstance(ticket, dict) or (s.get('open') or {}).get('id') != ticket.get('id'):
        return None
    st = commit.status(project, branch)
    if st['blocked']:
        return st['code'], '提交账未了结或冻结中，外部回档暂不受理'
    r = common_board.current_point(project, branch)
    if r['status'] == 'sync':
        sync.sync(project, branch=branch)
        r = common_board.current_point(project, branch)
    if r['status'] == 'blocked':
        return 'board_blocked', '共同盘面不可用，外部回档无法登记：' + '；'.join(p['text'] for p in r['problems'])
    head = common_board.read_index(project, branch)['events'][-1]
    if entry.read_play(project)['role'] == 'opponent' and \
            (head['snapshot'] != s['snapshot'] or not common_board.same_clock(head['clock'], s['clock'])):
        return 'stale_point', '本席不在共同盘面末尾，先补同步再交回档'
    return None


def _register_import(project, branch, caller, loop, ticket, item, source):
    """按本席调度器日志里这张票据的收件记录登记（重放、进程重启后照样取得到）。"""
    from host_adapter import player_io
    from roles import commit
    loop.rt.sch.load()
    rows = [r for r in loop.rt.sch.journal(10 ** 6) if isinstance(r['body'], dict) and r['body'].get('id') == ticket['id']]
    asked = next((r['body'] for r in rows if r['kind'] == 'instruction'), None) or {}
    took = next((r['body'] for r in rows if r['kind'] == 'report'), None) or {}
    save = item.get('folder') or ((item.get('review') or {}).get('returned') or {}).get('path')
    try:
        out = commit.register_external(
            project, caller, dict(id=ticket['id'], actor=asked.get('to'), key=player_io.ticket_key(ticket)),
            dict(start=asked.get('snapshot'), snapshot=took.get('snapshot'),
                 clock=dict(asked.get('clock') or {}, **(took.get('clock') or {})), events=took.get('events'),
                 lineage=took.get('lineage'), recheck=took.get('recheck')), source, save=save, branch=branch)
    except state.RoleError as e:
        return dict(status='failed', code=e.code, why=str(e), event_seq=None)
    return {k: out.get(k) for k in ('status', 'commit_id', 'event_seq', 'duplicate', 'why')}



# 宿主（真实对话外壳、传输、执行器）只经 SeatHost 接进对弈者的单方循环。可注入的回调：

#   respond(text, did, n)   → 外部模型传输：返回 {raw, ...}（ModelHost.receive 的参数）或 None / 抛 TimeoutError

#   project_choice(ins)     → 给用户看的问题投影：只收 CHOICE_KEYS，再过 for_model（只留本方可见）；缺省按
#                             待决 options 或本方决策的固定选项（play.own_options）给出

#   execute(instruction)    → 正式执行器（如 commit.gate_hooks(gate)['execute']）；只经 commit.seat_handler 调用


# 正式宿主只接获准资料：模型侧只拿到 context 投影后的结果和 ModelHost 组装的请求；用户侧只拿到问题投影；
# 执行器只拿到调度器发出、经 submit_once 认领过的指令原文。
CONTEXT_KEYS = ('constraints', 'parts', 'fixed_ids', 'actor', 'max_chars')
CHOICE_KEYS = ('options', 'impact', 'prompt')


def _strip(opts):
    """给用户看的选项：去掉 own_options 的内部映射说明（reply）。"""
    out = []
    for o in opts or []:
        out.append({k: v for k, v in o.items() if k != 'reply'} if isinstance(o, dict) else o)
    return out


class SeatHost(object):
    """对弈者 / 观察者席位与实际宿主之间的边界。不调用模型、不连外部；所有动作仍走 roles.entry 的入口。

    用法（宿主装配一条链路）：
        hb = SeatHost(project, caller, context, respond, execute=hooks['execute'], commit_verify=hooks['verify'],
                      commit_recover=hooks['recover'], verify=import_verify)
        rt = Runtime(db, handlers=dict(固有处理器, **hb.handlers()))
        loop = hb.open(ModelHost(rt), lessons=...)
        out = hb.run(loop)                         # 停点（handoff.reason / to / instruction）
        hb.reply(loop, out['question'], dict(text='批准'))   # 用户答复（来源由宿主绑定）
        hb.run(loop) ...; hb.sync(); hb.trace(loop)          # 按视角同步、按指令 ID 的轨迹
        # 不给 execute 时，本局登记了执行账就缺省用它的写入入口（见 _registered）；用完 hb.close()
        # 回合末停或续由 open_seat 登记，按落盘授权（对弈者 termination.authorize_run）。席位配了玩家口令时构造参数
        # 另给 token()（返回玩家口令，每次打开取一次，不保存）；不给则停在回合末
        hb.report(loop, receipt)                   # plan_only：玩家动手后报回执（经 seat_handler 登记，by=player）
    """

    def __init__(self, project, caller, context, respond, project_choice=None, verify=None, execute=None,
                 commit_verify=None, recover=None, commit_recover=None, branch=None, token=None):
        need(isinstance(caller, dict), '需给出 R0 签发的棋手上下文')
        need(callable(context) and callable(respond), '宿主须注入 context 与 respond')
        for name, fn in (('project_choice', project_choice), ('verify', verify), ('execute', execute),
                         ('commit_verify', commit_verify), ('recover', recover), ('commit_recover', commit_recover),
                         ('token', token)):
            need(fn is None or callable(fn), name + ' 须为可调用对象')
        from pathlib import Path
        self.project = Path(project).resolve()
        self.caller = deepcopy(caller)
        self.side = caller.get('side')
        self.branch = branch or caller.get('branch') or 'main'
        self._context, self.respond, self._choice = context, respond, project_choice
        self.verify, self.execute, self.commit_verify = verify, execute, commit_verify
        self.recover, self.commit_recover, self.token = recover, commit_recover, token
        self.gate, self.no_gate, self._looked = None, None, False   # 缺省写入入口；没有时为什么没有
        self.withheld = []
        self.events = []          # 宿主边界轨迹：每次停点、答复、导入、正式执行都按指令 ID 记一行

    @classmethod
    def from_gate(cls, project, caller, gate, context, respond, **kw):
        """把 vassal/gate.py 的 Gate 经 commit.gate_hooks 接成 execute / commit_verify / commit_recover。"""
        from roles import commit
        hooks = commit.gate_hooks(gate)
        return cls(project, caller, context, respond, execute=hooks['execute'], commit_verify=hooks['verify'],
                   commit_recover=hooks['recover'], **kw)

    def _note(self, what, instruction, **detail):
        self.events.append(dict(n=len(self.events) + 1, what=what, instruction=instruction, **detail))

    # 模型侧与用户侧的投影 ---------------------------------------------------------
    def context(self, ins):
        out = self._context(deepcopy(ins))
        need(isinstance(out, dict), 'context 须返回 dict（ModelHost.prepare 的参数）')
        extra = sorted(set(out) - set(CONTEXT_KEYS))
        self.withheld.extend('context.' + k for k in extra if 'context.' + k not in self.withheld)
        return {k: deepcopy(v) for k, v in out.items() if k in CONTEXT_KEYS}

    def project_choice(self, ins):
        from host_adapter.player_io import choices
        if self._choice is not None:
            got = self._choice(deepcopy(ins))
            need(isinstance(got, dict), 'project_choice 须返回 dict')
        else:
            got = dict(options=choices(ins) or [], impact=str(ins.get('reason') or ''))
        extra = sorted(set(got) - set(CHOICE_KEYS))
        self.withheld.extend('choice.' + k for k in extra if 'choice.' + k not in self.withheld)
        got = {k: v for k, v in got.items() if k in CHOICE_KEYS}
        if 'options' in got:
            got['options'] = _strip(got['options'])
        out = entry.for_model(got, self.project, self.side)
        for w in out.pop('withheld', []):
            if 'choice.' + w not in self.withheld:
                self.withheld.append('choice.' + w)
        return out

    # 受控提交 ---------------------------------------------------------------
    def _registered(self):
        """没有注入 execute 时，按本局登记的执行账打开写入入口（entry.registered_gate），与局部执行同一本账。只找一次。
        主会话由此得到 execute、commit_verify、commit_recover；分方席位只用它核回执、排天气，落子仍由 Dispatcher 提交。"""
        if not self._looked and self.execute is None:
            self._looked = True
            self.gate, self.no_gate = entry.registered_gate(self.project, self.side, self.branch)
            if self.gate is not None and self.caller.get('kind') == 'main':
                from roles import commit
                hooks = commit.gate_hooks(self.gate)
                self.execute = hooks['execute']
                self.commit_verify = self.commit_verify or hooks['verify']
                self.commit_recover = self.commit_recover or hooks['recover']
        return self.gate

    def _attach(self, rt):
        """把缺省写入入口接到本席 Runtime：回执核验、天气、启动包引用。宿主自己给了的不动；仅规划时由玩家动手，不接。"""
        import sys
        self._yield = sys.modules[type(rt).__module__].Yield      # runtime 有裸名和 loop.runtime 两份，取这一席用的
        gate, s = self._registered(), rt.sch.s
        if gate is None or s.get('permission') != 'execute' or getattr(rt, 'weather_gate', None) is gate:
            return
        from host_adapter.bindings import Executor, bind_startup
        bind_startup(gate, s.get('startup'))
        executor = Executor(gate, lambda item: (rt.sch.s.get('items') or {}).get(item))
        rt.sch.tools.setdefault('receipt', executor.verify)
        if getattr(rt, 'weather_gate', None) is None:
            rt.weather_gate = gate

    def close(self):
        """关掉本席自己打开的写入入口。宿主注入的不动。"""
        if self.gate is not None:
            self.gate.close()
            self.gate = None

    def handlers(self):
        """Runtime 的 EXECUTE / ADVANCE 处理器：都经 commit.seat_handler（submit_once 唯一入口）。
        没有注入 execute 时用本局登记的执行账（_registered）；也没有登记时返回 {}：正式执行由玩家动手（Runtime 交回
        execute_player），本席不落子，原因见 no_gate。
        观察者模式的分方席位也不登记（正式指令由 roles.dispatch.Dispatcher 取出提交，见 commit.seat_handler）：
        给它注入 execute 再取处理器属误用，直接拒绝（dispatcher_only），不留到运行中冻结。
        EXECUTE 自带执行前闸门 director.seat_gate：局部请求（director.local_request）正在办或还没了结的那一批，完整循环不执行。"""
        self._registered()
        if self.execute is None:
            return {}
        if self.caller.get('kind') == 'seat':
            raise state.RoleError('观察者模式的分方席位不登记提交处理器：不要给 SeatHost 注入 execute，正式指令由 '
                                  'Dispatcher 提交', 'dispatcher_only', ['execute'])
        from roles import commit
        inner = commit.seat_handler(self.project, self.caller, self.execute, self.commit_verify, self.branch)

        def fn(payload):
            ins = payload.get('instruction') or {}
            r = inner(payload)
            self._note('commit', ins.get('id'), kind=ins.get('kind'), status=(r or {}).get('status'))
            return r
        from roles import director
        out = dict(EXECUTE=dict(fn=fn, effect='write', gate=director.seat_gate(self.project, self.side, self.branch)),
                   ADVANCE=dict(fn=fn, effect='write'))
        if self.gate is not None:
            out['RECOVER'] = dict(fn=self._settled, effect='write')
        return out

    def _settled(self, payload):
        """缺省写入入口的 RECOVER：只交出  提交账已核清的原回执，不落子。还没核清就停下，等宿主 recover_commit。"""
        from roles import commit
        ins = payload['frozen']['instruction']
        rows = [c for c in commit.read_ledger(self.project, self.branch)['commits']
                if (c.get('instruction') or {}).get('id') == ins['id'] and c.get('seat') == self.side]
        if not rows or rows[-1]['status'] not in commit.FINAL:
            raise self._yield('no_handler', 'operator', why=payload['frozen'].get('why'),
                        note='R4 提交账还没有这条指令的确定结果：先由宿主 recover_commit 核清')
        return deepcopy(rows[-1]['receipt'])

    def report(self, loop, receipt):
        """玩家动手后报回执（plan_only：调度器发 by=player 的 EXECUTE 或公共推进 ADVANCE，Runtime 交回
        execute_player / advance_player，执行器不被调用）。推进的回执须带 clock（推进后的回合与节点）。
        先经 commit.seat_handler 登记到共同盘面（by=player， 按 submit 核，只登记回执、不调用执行器），
        登记成功后把回执（只留调度器回执字段）交本席调度器；未登记时调度器不动。同一回执重报： 返回原结果，
        调度器已收的不再重复。返回 rt.submit 的结果（另带 commit），或 state='refused'（reason、receipt）。"""
        from loop.scheduler import RECEIPT
        need(isinstance(receipt, dict) and receipt.get('status'), '回执须为带 status 的 dict')
        loop._check()
        ins = deepcopy(loop.rt.sch.s.get('open') or {})
        need(ins.get('kind') in ('EXECUTE', 'ADVANCE') and ins.get('by') == 'player',
             '当前没有交玩家动手的正式执行')
        loop._guard('report')
        from roles import commit
        r = commit.seat_handler(self.project, self.caller, lambda i: deepcopy(receipt), self.commit_verify,
                                self.branch)(dict(instruction=ins, side=self.side))
        self._note('receipt', ins.get('id'), status=(r or {}).get('status'))
        if (r or {}).get('status') != 'confirmed':
            return dict(state='refused', reason='commit_' + str((r or {}).get('status')), receipt=deepcopy(r),
                        text=(r or {}).get('why'))
        loop._active(ins['id'])
        out = loop.rt.submit(dict({k: deepcopy(v) for k, v in r.items() if k in RECEIPT}, id=ins['id']), run=False)
        out['commit'] = deepcopy(r)
        return out

    def recover_commit(self, exited=False, commit_id=None):
        """核清本方不明回执（entry.recover → commit.recover），按原回执补账、不重做。"""
        return entry.recover(self.project, self.caller, recover_fn=self.commit_recover, verify=self.commit_verify,
                             commit_id=commit_id, branch=self.branch, exited=exited)

    def sync(self, commit_id=None, **kw):
        """正式执行确认后按视角补同步（entry.sync →  sync）。"""
        return entry.sync(self.project, caller=self.caller, commit_id=commit_id, branch=self.branch, **kw)

    # 循环 -------------------------------------------------------------------
    def open(self, host, **kw):
        """经 roles.entry.seat_loop 打开（ 门禁、终止记录、迁移检查都在那里）。kw 照传（lessons、l3、accept……）。"""
        kw.setdefault('token', self.token)
        if getattr(host, 'rt', None) is not None:
            self._attach(host.rt)                      # 天气节点的写入入口须在打开循环之前接好
        loop = entry.seat_loop(self.project, host, self.caller, self.context, self.respond,
                               project_choice=self.project_choice, recover=self.recover, **kw)
        loop.host_boundary = self
        return loop

    def run(self, loop, point=None, **cb):
        """entry.run_seat 跑到下一个停点。cb 取 player.SEAT_RUN（max_requests、budget、yield_to、limit、evidence、stop）。"""
        need(set(cb) <= set(SEAT_RUN), '这里只收 ' + '、'.join(SEAT_RUN))
        out = entry.run_seat(self.project, self.caller, point, dict(cb, loop=loop))
        h = out.get('handoff') or {}
        if h.get('detail') == 'no_handler' and self.no_gate and self.caller.get('kind') == 'main' \
                and (loop.rt.sch.s.get('open') or {}).get('kind') in ('EXECUTE', 'ADVANCE'):
            out['no_gate'] = self.no_gate              # 为什么没有写入入口
        self._note('stop', out.get('instruction'), state=out.get('state'), reason=h.get('reason'), to=h.get('to'),
                   repeat=h.get('repeat'))
        return out

    # 用户答复与导入 -----------------------------------------------------------
    def source(self, ticket):
        """宿主对用户来源的身份绑定（对弈者模式）：消息来自本局登记的主会话里的用户。对方的问题按对方
        （用户持有）答，本方决策按本方答。观察者模式的答复来自对方已登记席位，须由 / 宿主给出 seat 来源。"""
        play = entry.read_play(self.project)
        need(play['role'] == 'opponent', '观察者模式下答复来自对方已登记的席位：须给出 seat 来源（R3 交来）')
        registered(play, self.caller)
        actor = (ticket or {}).get('actor')
        side = actor if actor in play['sides'] else self.side
        return dict(kind='user', side=side, game_id=play['game_id'], session_id=self.caller.get('session_id'),
                    epoch=self.caller.get('epoch'))

    def reply(self, loop, ticket, answer, source=None, point=None):
        src = source if source is not None else self.source(ticket)
        out = reply(self.project, self.caller, loop, ticket, answer, src, point=point, seat=self.side)
        self._note('reply', (ticket or {}).get('id'), state=out.get('state'), reason=out.get('reason'),
                   duplicate=out.get('duplicate'))
        return out

    def import_in(self, loop, ticket, item, source=None, point=None):
        src = source if source is not None else self.source(ticket)
        out = import_in(self.project, self.caller, loop, ticket, item, src, verify=self.verify, point=point,
                        seat=self.side)
        self._note('import', (ticket or {}).get('id'), state=out.get('state'), reason=out.get('reason'),
                   duplicate=out.get('duplicate'))
        return out

    # 轨迹 -------------------------------------------------------------------
    def trace(self, loop):
        """按指令 ID 的本席轨迹（player_io.trace：模型调用、交出的问题、答复票据、正式提交），另附本边界的事件序列。"""
        from host_adapter import player_io
        from roles import commit
        led = commit.read_ledger(self.project, self.branch)
        return dict(instructions=player_io.trace(loop, led.get('commits') or []), events=deepcopy(self.events))
