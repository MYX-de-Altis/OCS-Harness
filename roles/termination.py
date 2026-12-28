"""停止条件与终局判断。

evaluate(limit, point, evidence) 只读、无副作用，返回结构化决策交给  停派、 汇报：
  outcome         continue / pause / limit（evaluate 不出 rule_end；before_dispatch/after_event 把 SETTLE final、
                  席位“终局”和快速胜利记为 rule_end，协调者早停记为 coordinator_end）
  reason          原因码；text 为中文说明
  event_id        同一停点记录、同一时点、同一结论得到同一个 id（恢复后重复核对不产生新事件）
  evidence_refs   依据（结算回合、时点、报告份数、现实时间）
  resume_ref      非 continue 时给出续接位置：停点记录 id、时点、事件序号、盘面
  official_winner 本模块永远为 None：只有规则判胜才填正式胜方
  boundary        记录里的生效边界；overran=True 表示时点已越过边界（应在 ADVANCE 前停，见 ）

point 用 CONTRACT 的形状：{clock: {turn, sop, first}, event_seq, snapshot, ...}。
evidence：settled 为已 SETTLE 成功的游戏回合列表（取自席位调度器 s['settled']，双席时取双方交集）；
reports 为累计报告份数（只供旧 until.reports）；now 为带时区的现实时间（只供 real_time 期限）。

停点顺序（在 evaluate 之上，不改它的口径）：
  before_dispatch(limit, point, ins, evidence)  每次派发一条调度器指令前核对：能否发出这条 ins
  after_event(limit, point, event, evidence)    每个已确认事件（双席同步后）核对：能否去取下一条
  settle_flags(limit, turn)                     跨回合授权：只在中间回合给 continue
  bind_settled(rt, limit, project)              把上一条接到席位 Runtime 的结算后检查点（宿主直接用）；给 project 时
                                                只按本局落盘的玩家授权续行，另核撤销、暂停、终止记录、报告数与现实时间
  authorize_run / revoke_run / run_grant        对弈者、主导者的跨回合授权：登记、撤销、读现行（观察者用 Dispatcher）
  seat_stop(limit, last_sop)                    席位调度器的 stop 取值：永不设在末节点（否则 decide 先停、漏掉 SETTLE）
停点顺序：规则终局 > 运行到期 > 玩家暂停 > 暂时预算 > 席位自身停点 > 继续。按回合的期限默认停在目标回合
SETTLE 成功后、ADVANCE 跨回合之前：末节点的 SETTLE 照发，跨出目标回合的 ADVANCE 拦下，下一回合不发首条行动。
停下时若还有在途效果（evidence.inflight），只放行核清它们的 RECOVER 或同一指令的回执，不发新动作；
现实时间到期而在途未清时 reason=real_time_draining，核清后才是 real_time_reached。
evidence 另可带：inflight [{id, kind, side}]（/ 给出已发出未确认的指令、冻结批次）、
stopped {阵营: 席位调度器 stopped 原文}、pause {by:'player', reason}、budget {exhausted: bool, what}、
final {turn, basis, winner}（规则结算判终局，winner 只由规则结算给出）。

快速胜利（回合中途判胜；回合结算时的判胜仍由 SETTLE 计分器 host_adapter.settlement 负责）：
  victory_spec_from_package(pkg, certified)     从 Package.victory() 和本局已启用的可选规则（roles.options）编出快速胜利资料
  victory_spec(victory, sides, scenario, ...)   同上，固定输入版本（不经交接包）
  check_victory(spec, point, facts, stage, ins, event, now)  按核验时点只读判一次，status 取
                                                decided / continue / pending（待核）/ none（此刻无须核验）
evidence.victory = {spec, facts}（或 {spec, result: 先前 decided 的结果}）时，before_dispatch/after_event 在规则终局一档内
核验：decided → outcome=rule_end, reason=sudden_victory, official_winner=胜方，决策带 victory（胜方、依据条文与出处、
盘面 snapshot、游戏时点与现实时间）；pending → pause, reason=victory_pending（证据不足，不判胜也不跳过），
且优先于同时到期的运行期限（期限另记在 evidence_refs 的 also:）。
条文 check 的可选键：at 核验时点（'any' 每个已确认事件后与派发前；'settle' 只在回合结算；{'sop': n 或 [n..]}
该节点 CLOSE 确认后及离开该节点的 ADVANCE 前），缺省为 'settle'（沿用 SETTLE 计分，不在回合中途判）；
option 所需的可选规则名：默认不考虑，启动成果登记过或用户声明（roles.options.declare_option）后才生效；
未启用的条文列在 spec.inactive（含规则名），不核验、不待核。

协调者提前终止（不是规则终局，不记胜方）：
  assess_early_end(project, caller, limit, point, assessment, guard=None, prior=None)
                                                独立判断入口，只读。先核身份（只收 caller.kind=coordinator、side 为空，
                                                再经 权限 guard，即 roles.access.guard），
                                                再核“实质性新证据”和结构化依据。status 取
                                                accepted（可停）/ continue（普通劣势、仍有翻盘路径）/ pending（缺证据、
                                                证据来自模型自述、不确定性高、翻盘路径未核清）/ not_triggered（自上次评估
                                                没有新证据，不重评）/ refused（不是协调者或门禁拒绝）。除 accepted 外推演照常继续。
evidence.coordinator_end = assess_early_end 的 accepted 结果时，before_dispatch/after_event 在规则终局（含快速胜利
判定与待核）之后、运行到期之前停：outcome=coordinator_end，category=coordinator_end，official_winner 恒为 None，
resume_ref 另带 coordinator_end（判断 id）；有在途效果时 reason=coordinator_end_draining，只核清不发新动作。
决策带 coordinator_end（完整判断，只供观察者/ 全知报告）和 seat_notice（给双方会话的说明，不含任何分析）。
不设胜率阈值：assessment 里的 win_rate、probability 之类只记为 ignored，不参与判断。

收尾与恢复（有副作用的只有这一节；上面各函数仍只读）：
  finalize(project, limit, decision, store=None, archive=None, token=None, branch='main')
                                                 拿到 halt=True 的决策后调用一次：把停止原因与证据绑定成终止记录
                                                （play.json 的 events 里 kind=termination，经  state.update_state 写），
                                                交  存终止报告（回合中途、没有清理槽位也报），给出双方会话的说明（ 发），
                                                只有 rule_end 走正式终局归档（session.archive.close + export），其余保留对局与续推点。
                                                同一 event_id 重放返回 exists：不重复存报告、不重复归档、不重复给说明。
  resume_point(project)                         只读：当前生效的终止记录、续推方式和尚未确认送达的说明（ 启动或续接前查）
  resume_run(project, start, request=None, by=None)
                                                解除终止记录并给出续接用的停点记录：暂停类按原期限（kind=resume），
                                                到期与协调者早停须玩家明确续推（kind=continue），规则终局拒绝（closed）
  ack_notice(project, event_id, side, receipt=None)   把说明送达一方后登记，恢复时不再重发
Python 3.6+。
"""
import copy
import hashlib
from pathlib import Path

from vassal.victory import Unknown, cond

from .limits import LimitError, check, compile_limit, digest, need, parse_time

OUTCOMES = ('continue', 'pause', 'limit', 'rule_end', 'coordinator_end')

CATEGORIES = ('none', 'budget', 'player_pause', 'run_limit', 'rule_end', 'coordinator_end', 'seat_stop', 'blocked')
DRAIN_KINDS = ('RECOVER',)          # 停下后仍可发出的指令：只为核清在途效果
SEAT_FINAL = '终局'                 # Scheduler.on_settle 在 final 时写的 stopped 原文


def decision(limit, point, outcome, reason, text, refs=(), overran=False):
    clock = (point or {}).get('clock')
    seq = (point or {}).get('event_seq')
    out = dict(outcome=outcome, reason=reason, text=text, evidence_refs=list(refs), official_winner=None,
               limit_id=limit['id'], boundary=limit.get('boundary'), overran=overran,
               event_id=digest(dict(limit=limit['id'], outcome=outcome, reason=reason, clock=clock, seq=seq)),
               resume_ref=None)
    if outcome != 'continue':
        out['resume_ref'] = dict(limit_id=limit['id'], clock=clock, event_seq=seq,
                                 snapshot=(point or {}).get('snapshot'))
    return out


def evaluate(limit, point, evidence=None):
    check(limit)
    ev = evidence or {}
    if limit.get('status') == 'blocked':
        return decision(limit, point, 'pause', 'limit_blocked', '期限缺资料，暂停等待补交：' + '；'.join(limit['missing']),
                        ['missing:' + m for m in limit['missing']])
    clock = (point or {}).get('clock') or {}
    if type(clock.get('turn')) is not int or type(clock.get('sop')) is not int:
        return decision(limit, point, 'pause', 'no_point', '没有已核实的时点，不能判断是否到期')
    turn, sop = clock['turn'], clock['sop']
    settled = set(t for t in (ev.get('settled') or []) if type(t) is int)
    at = 'clock:T{}/{}'.format(turn, sop)

    b = limit.get('boundary')
    if b and b.get('after') == 'settle':
        t = b['turn']
        if turn > t:
            return decision(limit, point, 'limit', 'turn_end',
                            '第 {} 游戏回合已结束（时点已到第 {} 回合），停止派发'.format(t, turn), [at], overran=True)
        if turn == t and t in settled:
            return decision(limit, point, 'limit', 'turn_end',
                            '第 {} 游戏回合结算完成，停在进入下一回合之前'.format(t), ['settle:T{}'.format(t), at])
    elif b and b.get('after') == 'node':
        if turn > b['turn'] or (turn == b['turn'] and sop > b['sop']):
            return decision(limit, point, 'limit', 'phase_end',
                            '第 {} 回合节点 {} 已完成'.format(b['turn'], b['sop']), [at],
                            overran=turn > b['turn'] or sop > b['sop'] + 1)

    r = limit.get('reports')
    if r:
        n = ev.get('reports')
        need(type(n) is int, '旧 until.reports 期限需要 evidence.reports（累计报告份数）', 'need_evidence')
        if n >= r['count']:
            return decision(limit, point, 'limit', 'reports_reached',
                            '已到约定的玩家回合数（累计 {} 份报告）'.format(n), ['reports:{}'.format(n), at])

    real = limit.get('real')
    if real:
        need(ev.get('now') is not None, 'real_time 期限需要 evidence.now（带时区的现实时间）', 'need_evidence')
        now = parse_time(ev['now'])
        if now >= parse_time(real['deadline']):
            return decision(limit, point, 'limit', 'real_time_reached',
                            '现实时间已到 {}（{}）'.format(real['deadline'], real['tz']), ['now:' + ev['now'], at])

    return decision(limit, point, 'continue', 'within_limit', '未到停点', [at])



CATEGORY = dict(within_limit='none', turn_end='run_limit', phase_end='run_limit', reports_reached='run_limit',
                real_time_reached='run_limit', real_time_draining='run_limit', rule_end='rule_end',
                player_pause='player_pause', budget_exhausted='budget', seat_stopped='seat_stop',
                limit_blocked='blocked', no_point='blocked', event_unconfirmed='blocked',
                sudden_victory='rule_end', victory_pending='blocked',
                coordinator_end='coordinator_end', coordinator_end_draining='coordinator_end')


def settle_flags(limit, turn):
    """SETTLE 报回该带的 continue（复用调度器现有的会话授权，不另设开关）。

    只在期限明确覆盖下一回合时给 continue=True（指定多回合的中间回合、只按报告数或现实时间的期限）；
    目标回合、已越过目标、期限缺资料时给 False，席位调度器 on_settle 随即自停在 ADVANCE 之前。
    席位自己设了更严的 stop 时调度器不会因 continue 放宽它（on_settle 原样保留 stop）。
    report 只含 Scheduler 允许的 SETTLE 字段，供直接驱动 Scheduler 的调用方并入报回。经 Runtime 时不要并进 SETTLE
    处理器的报回：Runtime 会剥掉处理器给的 continue；用 bind_settled 接到结算后检查点。
    """
    check(limit)
    need(type(turn) is int, 'turn 须为整数')
    b = limit.get('boundary')
    if limit.get('status') == 'blocked':
        go, why = False, '期限缺资料，不授权跨回合'
    elif b and b.get('after') in ('settle', 'node'):
        go = turn < b['turn']
        why = '第 {} 回合是期限内的中间回合，结算后继续'.format(turn) if go else \
            '第 {} 回合是期限的最后回合，结算后停在跨回合之前'.format(turn)
    else:
        go, why = True, '期限不按回合计（报告数、现实时间或只等规则终局），回合结算后继续'
    return dict(report={'continue': go}, authorized_by=('limit:' + limit['id']) if go else None, turn=turn,
                limit_id=limit['id'], text=why)


def bind_settled(rt, limit=None, project=None, token=None):
    """把停点记录接到一席 Runtime 的结算后检查点（Runtime.bind_settled），多回合期限靠它跨过中间回合。

    limit：停点记录，或返回现行停点记录的函数（续推会换记录时用函数，例如 Dispatcher.limit）。期限明确覆盖下一回合时
    续行（by='limit:<id>'），否则停在跨回合之前。每次新开 Runtime 都要重新接（登记在内存里）。返回登记的函数。

    project：给出时以本局落盘的玩家授权（run_grant）为准，见 settled_answer；limit 可省，给了则须与落盘的是同一份，
    否则停。只由磁盘记录得出，重复询问、换进程后答复相同。对弈者、主导者入场时约定过 play.until 而本代次还没有授权
    记录的，在这里按本席当前时点编一次并存下（之后重开不后移目标）。
    token：玩家口令，只留在内存里。席位配置了玩家口令（auth.player）而没给或不符时，停于 STOP 的检查点不续行
    （留给玩家带口令答复），不拿缺口令的答复去撞调度器。"""
    need(limit is not None or project is not None, '须给停点记录或 project')
    get = limit if callable(limit) else (lambda: limit)
    if project is None:
        def fn(payload):
            f = settle_flags(get(), payload['checkpoint']['turn'])
            return {'continue': True, 'by': f['authorized_by']} if f['report']['continue'] else None
        return rt.bind_settled(fn)

    adopt_until(project, rt)

    def recorded(payload):
        kind = (payload.get('instruction') or {}).get('kind')
        out = settled_answer(project, payload['checkpoint'], kind, get())
        want = (rt.sch.s.get('auth') or {}).get('player')
        if out is None or kind != 'STOP' or not want:
            return out
        if token is None or hashlib.sha256(str(token).encode('utf8')).hexdigest() != want:
            return None
        return dict(out, token=token)
    return rt.bind_settled(recorded)


def settled_answer(project, checkpoint, kind='STOP', limit=None):
    """结算后检查点的答复（只读）：None 停，或 {continue: True, by='limit:<id>@<授权记录>'[, stop]}。

    没有玩家授权、授权已撤销、整局暂停、玩家停止请求、终止记录生效时停；其余按停点顺序核跨回合的 ADVANCE
    （before_dispatch），目标回合、报告数、现实时间到了都停。阶段期限答 STOP 时带 stop（seat_stop，不设在末节点）。"""
    from roles import dispatch, reporting
    play = state_mod().read_state(project)
    g = run_grant(project, play)
    if g is None or active_record(play) is not None:
        return None
    lim, turn, clock = g['limit'], checkpoint['turn'], checkpoint['clock']
    if limit is not None and check(limit)['id'] != lim['id']:
        return None
    if not settle_flags(lim, turn)['report']['continue']:
        return None
    ev = dict(settled=[turn], now=dispatch_now())
    if play['role'] == 'observer':
        ev['reports'] = reporting.counts(project)['turn_reports']
        ce = dispatch.host_run(project, play, dict(limit=lim)).get('coordinator_end')
        if ce:
            ev['coordinator_end'] = ce
    elif lim.get('reports'):
        return None                                     # 只有观察者模式出玩家回合报告：按份数的期限无从核对，不跨回合
    point = dict(clock=dict(clock), snapshot=checkpoint.get('snapshot'), event_seq=None)
    if not before_dispatch(lim, point, dict(kind='ADVANCE', to=dict(turn=turn + 1, sop=0)), ev)['dispatch']:
        return None
    out = {'continue': True, 'by': 'limit:{}@{}'.format(lim['id'], g['ref'])}
    stop = seat_stop(lim, clock['sop']) if kind == 'STOP' else None
    if stop:
        out['stop'] = stop
    return out


GRANT_KIND = 'run_authorized'             # play.json events：对弈者、主导者的跨回合授权
REVOKE_KIND = 'run_revoked'


def run_grant(project, play=None):
    """只读：本代次现行的玩家授权 {limit, ref}，没有时 None。换角色（换代）后旧授权不算。
    观察者取派发记录：玩家启动过（by=user）、没有整局暂停或停止请求；其余角色取最后一条授权记录，之后有撤销即无。
    默认停点（玩家没有提过期限）不是授权；玩家明确续推得到的停点是。"""
    play = play or state_mod().read_state(project)
    if play['role'] == 'observer':
        d = play.get('dispatch') or {}
        run = d.get('run') or {}
        if d.get('epoch') != play['epoch'] or not d.get('started') or d.get('by') != 'user' or d.get('paused') \
                or run.get('stop_request'):
            return None
        lim, ref = run.get('limit'), 'dispatch.run'
    else:
        rows = [e for e in play.get('events') or [] if isinstance(e, dict) and e.get('kind') in (GRANT_KIND, REVOKE_KIND)
                and e.get('epoch') == play['epoch']]
        if not rows or rows[-1]['kind'] == REVOKE_KIND:
            return None
        lim, ref = rows[-1]['limit'], rows[-1]['id']
    if not lim:
        return None
    check(lim)
    return dict(limit=copy.deepcopy(lim), ref=ref) if lim['request'] or lim['continues'] else None


def grant_event(play, lim, by):
    return dict(id='run-grant-{}-r{}'.format(lim['id'], play['revision']), kind=GRANT_KIND, limit_id=lim['id'],
                limit=copy.deepcopy(lim), by=by, epoch=play['epoch'], at=state_mod()._now())


def not_observer(play):
    need(play['role'] != 'observer', '观察者模式的期限由 Dispatcher 管：start(until=)、request_stop、continue_run',
         'use_dispatcher')


def authorize_run(project, request, start, by=None):
    """登记玩家的跨回合授权（对弈者、主导者），返回停点记录。request、start 同 compile_limit；相对回合数从 start 所在
    回合算起（含该回合）。只在玩家给出授权时调一次；重启后不要再调，bind_settled(project=) 会读落盘的那份。"""
    need(by == 'player', '跨回合授权须由玩家给出（by=player）', 'need_player')
    need(request and request.get('kind') not in ('resume', 'continue'), '须给明确期限；续推用 resume_run')
    lim = compile_limit(request, start)

    def make(cur):
        not_observer(cur)
        now = run_grant(project, cur)
        return None if now and now['limit']['id'] == lim['id'] else dict(events=[grant_event(cur, lim, by)])
    cur = state_mod().read_state(project)
    commit(project, 'run:authorize:{}:{}'.format(lim['id'], cur['revision']), make)
    return lim


def revoke_run(project, by=None, reason=None):
    """玩家撤销现行跨回合授权：之后每个结算后检查点都停。返回被撤销的停点记录，没有授权时返回 None。"""
    need(by == 'player', '撤销须由玩家提出（by=player）', 'need_player')
    cur = state_mod().read_state(project)
    not_observer(cur)
    g = run_grant(project, cur)
    if g is None:
        return None

    def make(p):
        return dict(events=[dict(id='run-revoke-r{}'.format(p['revision']), kind=REVOKE_KIND, limit_id=g['limit']['id'],
                                 by=by, reason=reason, epoch=p['epoch'], at=state_mod()._now())])
    commit(project, 'run:revoke:{}'.format(cur['revision']), make)
    return g['limit']


def adopt_until(project, rt):
    """入场约定的 play.until 编成授权记录（一代次一次；已有授权或撤销记录时不动，观察者归 Dispatcher）。"""
    def make(cur):
        if cur['role'] == 'observer' or not cur.get('until') or any(
                e.get('epoch') == cur['epoch'] for k in (GRANT_KIND, REVOKE_KIND) for e in events_of(cur, k)):
            return None
        s = rt.sch.s
        try:
            lim = compile_limit(copy.deepcopy(cur['until']), dict(clock=dict(s['clock']), settled=s['settled'],
                                                                  at=dispatch_now()))
        except LimitError:
            return None                                 # 期限不合法或已过：没有授权，按默认停
        return dict(events=[grant_event(cur, lim, 'play.until')])
    commit(project, 'run:until:{}'.format(state_mod().read_state(project)['revision']), make)


def dispatch_now():
    from roles import dispatch
    return dispatch.utc_now()


def seat_stop(limit, last_sop):
    """席位调度器 stop 的取值。Scheduler.decide 在到达 stop 节点时先停、后判 SETTLE，
    所以末节点（last_sop）绝不能当 stop：按回合的期限一律返回 None，靠 settle_flags 的 continue=False 停；
    阶段期限只在节点早于末节点时给 {turn, sop}（该节点 CLOSE 后、ADVANCE 前停）。"""
    check(limit)
    need(type(last_sop) is int and last_sop >= 0, 'last_sop 须为时序表末节点序号')
    b = limit.get('boundary')
    if b and b.get('after') == 'node' and b['sop'] < last_sop:
        return dict(turn=b['turn'], sop=b['sop'])
    return None


def ids_of(items):
    return set(str(i.get('id')) for i in items if isinstance(i, dict) and i.get('id') is not None)



VICTORY_SCHEMA = 'ocs.role.victory/1'
CHECK_POINTS = ('any', 'settle', 'sop')
FACT_STAGES = ('CLOSE', 'report')        # 节点定时的条文：该节点这些已确认事件之后核验


def timing_of(at):
    """条文 check.at → (种类, 节点列表, 出处)。缺省 settle：不在回合中途另判，交 SETTLE 计分器。"""
    if at is None:
        return 'settle', None, 'default'
    if at in ('any', 'settle'):
        return at, None, 'rule'
    if isinstance(at, dict) and set(at) == {'sop'}:
        s = [at['sop']] if type(at['sop']) is int else at['sop']
        if isinstance(s, list) and s and all(type(x) is int and x >= 0 for x in s):
            return 'sop', sorted(set(s)), 'rule'
    raise ValueError("check.at 取 'any'、'settle' 或 {'sop': 节点序号或列表}")


def clauses_of(check_):
    if isinstance(check_, dict):
        return [check_]
    if isinstance(check_, list) and all(isinstance(x, dict) for x in check_):
        return list(check_)
    return []


def victory_spec(victory, sides, scenario, options=None, certified=None, book=None, data_source=None, start=None,
                 rules_rev=None):
    """把胜利条文编成快速胜利资料（只读，不猜条文）。条件结构沿用 victory_table.convert（与 SETTLE 计分同一张表），
    本函数只补每条提前终局的核验时点（check.at）和所需可选规则（check.option）。
    options 为本局已启用的可选规则名，None 同空列表：默认不考虑。用到未启用规则的条文（提前终局、得分、等级都算）
    不参与判断，也不因此待核，逐条列在 inactive（id、规则名、种类、条文、原因）。
    条文转不成计分条件、时点写法无效时 status='pending'，pending 列出缺项；
    pending_at 为这些缺项可能落到的核验时点（无从得知时为 any：每个时点都待核）。"""
    victory = victory or {}
    from roles import options as optional
    table, chosen = optional.convert(victory, sides, scenario, options, certified, book=book, data_source=data_source,
                                     start=start)
    conds, certified = list(chosen['victory'].get('conditions') or []), chosen['certified']
    pending = [dict(p) for p in table['pending']]
    pending_at = set()
    cert = {}                                           # 核定表被采用时（provenance 记为 certified），条文以核定项为准
    if any(p['by']['kind'] == 'certified' for p in table['provenance']):
        cert = {e.get('condition'): e.get('check') for e in certified.get('entries') or []}
    prov = {p['id']: p for p in table['provenance']}

    def clause(eid):
        p = prov[eid]
        n = p['condition']
        src = cert.get(n) if p['by']['kind'] == 'certified' else conds[n - 1].get('check')
        cl = clauses_of(src)
        k = int(eid.split('.')[1]) if '.' in eid else 1
        return n, cl[k - 1]

    for p in pending:                                   # 待核条文的时点：能读出就按它，读不出就是任何时点
        n = p.get('condition')
        ats = []
        if isinstance(n, int) and 1 <= n <= len(conds):
            for cl in clauses_of(cert.get(n) or conds[n - 1].get('check')):
                if cl.get('skipped'):                   # 未启用可选规则的项不占核验时点
                    continue
                try:
                    ats.append(timing_of(cl.get('at'))[0])
                except ValueError:
                    ats.append('any')
        pending_at.update(ats or ['any'])

    rows = []
    rows_src = table['scenario']['sudden'] if table['scenario'] else \
        [dict(id=i) for i, p in sorted(prov.items()) if p['kind'] == 'sudden']
    for r in rows_src:
        n, cl = clause(r['id'])
        try:
            kind, sops, origin_ = timing_of(cl.get('at'))
        except ValueError as e:
            pending.append(dict(condition=n, text=conds[n - 1].get('text'), why='核验时点无效：' + str(e)))
            pending_at.add('any')
            continue
        if 'if' not in r:                               # 表待核时：已通过 convert 逐条检查的提前终局照样可判
            c = conds[n - 1]
            r = dict(r, text=c.get('text'), source=dict(c.get('source') or {}, book=(book or {}).get('path')),
                     result=dict(winner=cl.get('winner', c.get('side')), level=cl.get('level', c.get('level') or 'sudden')),
                     **{'if': cl['if']})
        rows.append(dict(id=r['id'], condition=n, text=r.get('text'), source=r.get('source'),
                         winner=r['result']['winner'], level=r['result'].get('level'), cond=r['if'],
                         at=kind, sops=sops, at_origin=origin_, option=cl.get('option')))
    sc = table['scenario'] or {}
    spec = dict(schema=VICTORY_SCHEMA, scenario=scenario, sides=list(sides or []), rules_rev=rules_rev,
                options=list(options or []), status='pending' if pending else 'ready',
                sudden=rows, inactive=chosen['skipped'], pending=pending,
                pending_at=sorted(pending_at), last_turn=sc.get('last_turn'), source=sc.get('source'))
    spec['id'] = digest(spec)
    return spec


def victory_spec_from_package(pkg, certified=None, options=None):
    """从启动交接包取条文、阵营、剧本、结束回合与规则版本。options 省略时取本局已启用的可选规则：启动成果登记的加上
    用户在本局声明过的（roles.options.enabled）。"""
    from roles import options as optional
    rules = pkg.rules()
    options = optional.names(optional.enabled(pkg.root, pkg)) if options is None else options
    return victory_spec(pkg.victory(), pkg.sides(), pkg.binding()['scenario_id'], options=options,
                        certified=certified, book=rules.get('scenario_book'),
                        data_source=pkg.summary()['data']['victory']['source'], start=pkg.start(),
                        rules_rev=pkg.binding()['rules_rev'])


def check_spec(spec):
    need(isinstance(spec, dict) and spec.get('schema') == VICTORY_SCHEMA, '不是快速胜利资料', 'bad_victory')
    need(spec.get('id') == digest({k: v for k, v in spec.items() if k != 'id'}), '快速胜利资料被改动过', 'tampered')
    return spec


def due_at(at, sops, stage, clock, ins=None, event=None):
    if at == 'any':
        return True
    if at == 'sop' and (sops is None or clock.get('sop') in sops):    # None：待核条文，节点未知即每个节点
        if stage == 'after_event':
            return (event or {}).get('kind') in FACT_STAGES
        return (ins or {}).get('kind') == 'ADVANCE'
    return False                                        # settle：交 SETTLE 计分器


def check_victory(spec, point, facts, stage='after_event', ins=None, event=None, now=None):
    """在一个已确认时点核验到期的提前终局条文。只读，不掷骰，不推断。
    facts 与 SETTLE 计分证据同形：{snapshot, provider, source, certified: [control|counts], control, counts}，
    须读自 point 的盘面（snapshot 一致）且来源不是模型。与计分器不同：到期条文中有任何事实未知、
    或多条同时成立而胜方不一，一律待核（pending），不按先后取一条下结论。"""
    check_spec(spec)
    clock = (point or {}).get('clock') or {}
    snap = (point or {}).get('snapshot')
    base = dict(spec_id=spec['id'], clock=dict(clock) if clock else None, snapshot=snap, now=now,
                winner=None, level=None, by=None, basis=[], unknown=[], missing=[], due=[])
    done = lambda status, **kw: dict(base, status=status, **kw)
    due = [r for r in spec['sudden'] if due_at(r['at'], r['sops'], stage, clock, ins, event)]
    # 待核条文落在 settle 时点时，回合结算确认后也报待核（这张表本不该让 SETTLE 计分通过）
    settle_now = stage == 'after_event' and (event or {}).get('kind') == 'SETTLE'
    pend = spec['status'] == 'pending' and any(due_at(a, None, stage, clock, ins, event) or (a == 'settle' and settle_now)
                                               for a in spec['pending_at'])
    base['due'] = [r['id'] for r in due]
    if pend:
        return done('pending', missing=[p['why'] + ('' if p.get('condition') is None else '（条文 {}）'.format(
            p['condition'])) for p in spec['pending']])
    if not due:
        return done('none')
    if type(clock.get('turn')) is not int:
        return done('pending', missing=['没有已核实的游戏时点'])
    f = facts if isinstance(facts, dict) else {}
    miss = []
    if not snap or f.get('snapshot') != snap:
        miss.append('判胜事实不是读自当前盘面（snapshot 不符或缺失）')
    prov = str(f.get('provider') or '')
    if not prov or prov.lower().startswith('model') or not f.get('source'):
        miss.append('缺少独立的判胜事实来源（provider、source，且不得为模型）')
    if miss:
        return done('pending', missing=miss)
    certified = [s for s in ('control', 'counts') if s in (f.get('certified') or [])]
    got = dict(turn=clock['turn'], certified=certified)
    for s in certified:
        got[s] = {k: v for k, v in (f.get(s) or {}).items() if v is not None}
    hit, unknown = [], []
    for r in due:
        try:
            if cond(r['cond'], got):
                hit.append(r)
        except Unknown as e:
            unknown.append('{}:{}'.format(r['id'], e))
    base['facts_ref'] = 'facts-' + digest(dict(got, snapshot=snap, provider=prov, source=f.get('source')))
    base.update(provider=prov, source=f.get('source'))
    if unknown:
        return done('pending', unknown=sorted(unknown), missing=['判胜所需事实未核实：' + '、'.join(sorted(unknown))])
    if len(set(r['winner'] for r in hit)) > 1:
        return done('pending', missing=['多条提前终局条文同时成立而胜方不一：' + '、'.join(r['id'] for r in hit)],
                    basis=[basis_of(r) for r in hit])
    if not hit:
        return done('continue')
    r = hit[0]
    out = done('decided', winner=r['winner'], level=r['level'], by=r['id'], basis=[basis_of(x) for x in hit])
    out['id'] = 'sudden-' + digest(out)
    return out


def basis_of(r):
    return dict(id=r['id'], condition=r['condition'], text=r['text'], source=r['source'], winner=r['winner'],
                level=r['level'], at=r['at'])


def victory_gate(limit, point, ev, stage, ins, event):
    """evidence.victory → (决策或 None, 核验结果或 None)。决策只在 decided / pending 时给出。"""
    v = ev.get('victory')
    if not v:
        return None, None
    need(isinstance(v, dict) and v.get('spec'), 'evidence.victory 须为 {spec, facts} 或 {spec, result}', 'bad_victory')
    spec = check_spec(v['spec'])
    prior = v.get('result')
    if prior:                                           # 先前已判定（例如停下后恢复）：核对后原样沿用，不重判
        need(prior.get('status') == 'decided' and prior.get('spec_id') == spec['id'] and
             prior.get('id') == 'sudden-' + digest({k: x for k, x in prior.items() if k != 'id'}),
             '先前的快速胜利结果与资料不符或被改动', 'tampered')
        r = prior
    else:
        r = check_victory(spec, point, v.get('facts'), stage, ins, event, now=ev.get('now'))
    clock = (point or {}).get('clock') or {}
    at = 'clock:T{}/{}'.format(clock.get('turn'), clock.get('sop'))
    if r['status'] == 'decided':
        c = r['clock'] or {}
        src = (r['basis'][0].get('source') or {}) if r['basis'] else {}
        d = decision(limit, point, 'rule_end', 'sudden_victory',
                     '快速胜利：{} 于第 {} 回合节点 {} 达成“{}”（{}），停止双方'.format(
                         r['winner'], c.get('turn'), c.get('sop'), r['basis'][0].get('text'),
                         '；'.join('{} {}'.format(k, src[k]) for k in sorted(src)) or '无出处'),
                     [x for x in ['sudden:' + r['by'], r['id'], r.get('facts_ref'), 'snapshot:' + str(r['snapshot']), at,
                                  'now:' + str(r['now']) if r.get('now') else None] if x])
        d['official_winner'] = r['winner']             # 规则条文判出的胜方，才是正式胜方
        return d, r
    if r['status'] == 'pending':
        d = decision(limit, point, 'pause', 'victory_pending',
                     '快速胜利待核，不判胜也不跳过：' + '；'.join(r['missing']),
                     ['victory_pending:' + spec['id']] + ['missing:' + m for m in r['missing']] + [at])
        try:                                            # 同一时点另有截止：先记待核，期限另记
            also = evaluate(limit, point, ev)
            if also['outcome'] != 'continue':
                d['evidence_refs'].append('also:' + also['reason'])
        except LimitError:
            pass
        return d, r
    return None, r



EARLY_SCHEMA = 'ocs.role.coordinator_end/1'
EARLY_ACTION = 'coordinator_end'                 # 交给 guard 的动作名（roles.json 里还没有，替身按 dispatch 核）
FACTORS = ('remaining_turns', 'gap', 'forces', 'supply', 'reinforcements', 'comeback', 'uncertainty')
CONCLUSIONS = ('near_hopeless', 'disadvantage', 'unclear')
UNCERTAINTY = ('low', 'medium', 'high')
PATH_STATUS = ('closed', 'open', 'unknown')
IGNORED = ('win_rate', 'probability', 'odds', 'threshold')     # 不强设胜率阈值：这类字段只记不用
SEAT_NOTICE = '协调者结束了本次推演（不是规则终局，不判胜负），已保存续推点；玩家可从该处续推。'


def from_model(x):
    return str(x or '').strip().lower().startswith('model')


def textual(x):
    return isinstance(x, str) and bool(x.strip())


def role_guard():
    """缺省门禁： 的 roles.access.guard。返回 (函数, 出处)。"""
    from roles import access
    return access.guard, 'access'


def refs_ok(refs):
    return isinstance(refs, list) and bool(refs) and all(textual(r) for r in refs)


def model_refs(refs):
    return [r for r in (refs or []) if isinstance(r, str) and from_model(r)]


def assess_early_end(project, caller, limit, point, assessment, guard=None, prior=None):
    """协调者提前终止的独立判断入口（只读，不改状态，不派发）。

    caller 沿用 CONTRACT 的 {game_id, branch, session_id, epoch, kind, side}，须 kind=coordinator、side 为空；
    guard 可注入（测试或 权限核对），缺省用 role_guard()。point 为当前已确认时点 {clock, event_seq, snapshot}。
    prior 为上一次评估结果（或其触发事件序号），用来判断这次是否有实质性新证据。
    assessment（由调用方给出结构化依据，不收一句“无望”）：
      trigger     {event_seq, what, refs, provider}  触发这次评估的新证据：已确认事件序号不晚于 point，
                  晚于上次评估；refs 不得来自模型自述
      basis       {snapshot, provider, source}       依据读自当前盘面（snapshot 与 point 一致），来源不得为模型
      conclusion  near_hopeless / disadvantage / unclear；只有 near_hopeless 才可能停
      trailing    近乎无望的一方（只记入观察者报告）
      factors     {remaining_turns, gap, forces, supply, reinforcements, comeback, uncertainty}，每项 {refs, provider?, ...}；
                  comeback 另须 paths=[{path, status: closed/open/unknown, refs}]，uncertainty 另须 level: low/medium/high
      explanation 向玩家说明的中文文字
    返回带 id 的结果；只有 status=accepted 的结果可作 evidence.coordinator_end 交给 before_dispatch/after_event。"""
    check(limit)
    p = point or {}
    clock = p.get('clock') or {}
    snap, seq = p.get('snapshot'), p.get('event_seq')
    a = assessment if isinstance(assessment, dict) else {}
    base = dict(schema=EARLY_SCHEMA, limit_id=limit['id'], clock=dict(clock) if clock else None, event_seq=seq,
                snapshot=snap, caller=None, guard=None, guard_pending=None, trigger=None, conclusion=None,
                trailing=None, factors=None, explanation=None, missing=[], ignored=sorted(k for k in IGNORED if k in a),
                official_winner=None)

    def out(status, reason, text, **kw):
        r = dict(base, status=status, reason=reason, text=text, **kw)
        r['id'] = 'coord-' + digest(r)
        return r

    # 1 身份：只有协调者能提出
    c = caller if isinstance(caller, dict) else {}
    if c.get('kind') != 'coordinator' or c.get('side') not in (None, ''):
        return out('refused', 'wrong_caller', '只有协调者能提出提前终止（caller.kind=coordinator，side 为空）')
    if not all(textual(c.get(k)) for k in ('game_id', 'branch', 'session_id')) or \
            type(c.get('epoch')) is not int or c['epoch'] < 0:
        return out('refused', 'bad_caller', 'caller 须含非空 game_id、branch、session_id 和非负整数 epoch')
    fn, by = (guard, 'injected') if guard is not None else role_guard()
    base.update(guard=by, guard_pending=by == 'stub')
    try:
        g = fn(project, copy.deepcopy(c), EARLY_ACTION, copy.deepcopy(p))
    except Exception as e:
        return out('refused', getattr(e, 'code', None) or 'guard_refused', '协调者身份核验未通过：' + str(e))
    if g is False or (isinstance(g, dict) and (g.get('ok') is False or g.get('allowed') is False)):
        return out('refused', 'guard_refused', '协调者身份核验未通过：' + str((g or {}).get('reason') if g else g))
    base['caller'] = {k: c.get(k) for k in ('game_id', 'branch', 'session_id', 'epoch', 'kind')}

    # 2 实质性新证据：没有新的已确认事件就不重评
    t = a.get('trigger')
    if not isinstance(t, dict) or type(t.get('event_seq')) is not int or not textual(t.get('what')) or \
            not refs_ok(t.get('refs')):
        return out('pending', 'need_trigger', '提前终止须给出触发评估的新证据 trigger {event_seq, what, refs}',
                   missing=['trigger'])
    base['trigger'] = copy.deepcopy(t)
    if from_model(t.get('provider')) or model_refs(t.get('refs')):
        return out('pending', 'model_claim', '触发证据来自模型自述，不据此提前终止', missing=['trigger 的独立来源'])
    if type(seq) is int and t['event_seq'] > seq:
        return out('pending', 'trigger_unconfirmed', '触发事件晚于当前已确认时点，尚未确认', missing=['trigger.event_seq'])
    last = prior if type(prior) is int else ((prior or {}).get('trigger') or {}).get('event_seq') \
        if isinstance(prior, dict) else None
    if type(last) is int and t['event_seq'] <= last:
        return out('not_triggered', 'no_new_evidence',
                   '自上次评估（事件 {}）以来没有实质性新证据，不重新评估'.format(last))

    # 3 结论：普通劣势、不明朗都不终止
    concl = a.get('conclusion')
    base['conclusion'] = concl
    if concl not in CONCLUSIONS:
        return out('pending', 'need_conclusion', 'conclusion 须取 ' + '、'.join(CONCLUSIONS), missing=['conclusion'])
    if concl != 'near_hopeless':
        return out('continue', 'ordinary_disadvantage', '协调者评估为{}，不提前终止'.format(
            '普通劣势' if concl == 'disadvantage' else '局势不明朗'))

    # 4 依据：读自当前盘面，逐项有出处，不收模型自述
    miss = []
    b = a.get('basis') if isinstance(a.get('basis'), dict) else {}
    if not snap or b.get('snapshot') != snap:
        miss.append('basis.snapshot：依据不是读自当前盘面')
    if not textual(b.get('provider')) or from_model(b.get('provider')) or not textual(b.get('source')):
        miss.append('basis.provider/source：缺少独立来源（不得为模型）')
    if not textual(a.get('trailing')):
        miss.append('trailing：近乎无望的一方')
    if not textual(a.get('explanation')):
        miss.append('explanation：给玩家的说明')
    fs = a.get('factors') if isinstance(a.get('factors'), dict) else {}
    model = []
    for k in FACTORS:
        f = fs.get(k)
        if not isinstance(f, dict) or not refs_ok(f.get('refs')):
            miss.append('factors.{}：缺少带出处的依据'.format(k))
            continue
        if from_model(f.get('provider')) or model_refs(f.get('refs')):
            model.append(k)
    paths = (fs.get('comeback') or {}).get('paths') if isinstance(fs.get('comeback'), dict) else None
    if isinstance(fs.get('comeback'), dict):
        if not isinstance(paths, list) or not paths or not all(
                isinstance(x, dict) and textual(x.get('path')) and x.get('status') in PATH_STATUS and refs_ok(x.get('refs'))
                for x in paths):
            miss.append('factors.comeback.paths：须逐条列出翻盘路径 {path, status, refs}')
            paths = None
        else:
            model += ['comeback:' + x['path'] for x in paths if model_refs(x.get('refs'))]
    level = (fs.get('uncertainty') or {}).get('level') if isinstance(fs.get('uncertainty'), dict) else None
    if isinstance(fs.get('uncertainty'), dict) and level not in UNCERTAINTY:
        miss.append('factors.uncertainty.level：须取 ' + '、'.join(UNCERTAINTY))
    base.update(trailing=a.get('trailing'), explanation=a.get('explanation'), factors=copy.deepcopy(fs) or None)
    if model:
        return out('pending', 'model_claim', '依据来自模型自述，不据此提前终止：' + '、'.join(model),
                   missing=['独立来源：' + m for m in model])
    if miss:
        return out('pending', 'need_evidence', '提前终止依据不全：' + '；'.join(miss), missing=miss)
    opened = [x['path'] for x in paths if x['status'] == 'open']
    if opened:
        return out('continue', 'comeback_open', '仍有翻盘路径，不提前终止：' + '、'.join(opened))
    unknown = [x['path'] for x in paths if x['status'] == 'unknown']
    if unknown:
        return out('pending', 'comeback_unknown', '翻盘路径未核清，暂不提前终止：' + '、'.join(unknown),
                   missing=['comeback：' + x for x in unknown])
    if level == 'high':
        return out('pending', 'uncertainty_high', '不确定性高，暂不提前终止', missing=['uncertainty'])
    return out('accepted', 'coordinator_end', '协调者判断{}近乎无望，提前结束本次推演（不判胜负）：{}'.format(
        a['trailing'], a['explanation']))


def check_early(limit, r):
    need(isinstance(r, dict) and r.get('schema') == EARLY_SCHEMA, 'evidence.coordinator_end 须为 assess_early_end 的结果',
         'bad_coordinator_end')
    need(r.get('id') == 'coord-' + digest({k: v for k, v in r.items() if k != 'id'}), '提前终止判断被改动过', 'tampered')
    need(r.get('status') == 'accepted', '只有已受理（accepted）的提前终止判断才能据以停止：' + str(r.get('status')),
         'bad_coordinator_end')
    need(r.get('limit_id') == limit['id'], '提前终止判断不属于本次运行的停点记录', 'bad_coordinator_end')
    return r


def coordinator_gate(limit, point, ev, at):
    """evidence.coordinator_end → 决策或 None。判断一经受理即粘住：之后各时点都停，直到玩家明确续推（新停点记录）。"""
    r = ev.get('coordinator_end')
    if not r:
        return None
    check_early(limit, r)
    t = r.get('trigger') or {}
    d = decision(limit, point, 'coordinator_end', 'coordinator_end',
                 '协调者提前结束本次推演（非规则终局，不记胜方），续推点已保存：' + str(r.get('explanation')),
                 ['coordinator_end:' + r['id'], 'trigger:{}'.format(t.get('event_seq'))] + list(t.get('refs') or []) +
                 ['snapshot:' + str(r.get('snapshot')), at])
    try:                                                # 同一时点另有到期：先记早停，期限另记
        also = evaluate(limit, point, ev)
        if also['outcome'] != 'continue':
            d['evidence_refs'].append('also:' + also['reason'])
    except LimitError:
        pass
    early_extras(d, r)
    return d


def early_extras(d, r):
    d['official_winner'] = None                         # 协调者判断从不产生正式胜方
    d['resume_ref']['coordinator_end'] = r['id']
    d['coordinator_end'] = r
    d['seat_notice'] = dict(outcome='coordinator_end', text=SEAT_NOTICE, resume_ref=copy.deepcopy(d['resume_ref']))


def order(limit, point, evidence, stage, ins=None, event=None):
    """按停点顺序给出一个决策（不含放行判断）。"""
    ev = dict(evidence or {})
    clock = (point or {}).get('clock') or {}
    at = 'clock:T{}/{}'.format(clock.get('turn'), clock.get('sop'))

    if stage == 'after_event':
        need(isinstance(event, dict) and event.get('kind'), 'event 须为已确认事件 {kind, seq, confirmed}')
        if event.get('confirmed') is not True:
            return decision(limit, point, 'pause', 'event_unconfirmed',
                            '事件尚未经双席确认，不据此判断停点：' + str(event.get('kind')),
                            ['event:' + str(event.get('kind'))])
        if event['kind'] == 'SETTLE' and type(clock.get('turn')) is int:
            ev['settled'] = list(ev.get('settled') or []) + [clock['turn']]   # 本次结算已确认
            if event.get('final'):
                ev['final'] = dict(turn=clock['turn'], basis=event.get('basis'), winner=event.get('winner'))

    # 1 规则终局：调度器 SETTLE final 或席位已写“终局”
    final = ev.get('final')
    seats_final = sorted(s for s, v in (ev.get('stopped') or {}).items() if v == SEAT_FINAL)
    if final or seats_final:
        refs = ['seat:{}:{}'.format(s, SEAT_FINAL) for s in seats_final]
        if final:
            refs.insert(0, 'final:T{}'.format(final.get('turn')))
            if final.get('basis'):
                refs.append('basis:' + str(final['basis']))
        d = decision(limit, point, 'rule_end', 'rule_end', '规则结算判定终局，停止双方', refs + [at])
        d['official_winner'] = (final or {}).get('winner')            # 只取规则结算给出的胜方，不推断
        d['victory'] = None
        return d


    vd, vr = victory_gate(limit, point, ev, stage, ins, event)

    d = vd or coordinator_gate(limit, point, ev, at) or after_rule_end(limit, point, ev, stage, ins, clock, at)
    d['victory'] = vr
    return d


def after_rule_end(limit, point, ev, stage, ins, clock, at):
    # 2 运行到期（以及期限缺资料、时点未核实）
    d = evaluate(limit, point, ev)
    if d['outcome'] != 'continue':
        return d
    b = limit.get('boundary') or {}
    settled = set(t for t in (ev.get('settled') or []) if type(t) is int)
    if b.get('after') == 'node' and b['turn'] in settled and clock.get('turn') == b['turn']:
        # 阶段边界就是末节点：该回合 SETTLE 已确认即算完成（seat_stop 不在末节点设 stop）
        return decision(limit, point, 'limit', 'phase_end',
                        '第 {} 回合节点 {} 及回合结算已完成'.format(b['turn'], b['sop']),
                        ['settle:T{}'.format(b['turn']), at])
    if stage == 'before_dispatch' and ins.get('kind') == 'ADVANCE':
        to = ins.get('to') or {}
        if b.get('after') == 'settle' and type(to.get('turn')) is int and to['turn'] > b['turn']:
            refs = (['settle:T{}'.format(b['turn'])] if b['turn'] in settled else []) + \
                ['advance:T{}'.format(to['turn']), at]
            return decision(limit, point, 'limit', 'turn_end',
                            '第 {} 游戏回合已结算，停在 ADVANCE 跨入第 {} 回合之前，不发下一回合首条行动'
                            .format(b['turn'], to['turn']), refs)
        if b.get('after') == 'node' and (clock.get('turn'), clock.get('sop')) == (b['turn'], b['sop']):
            return decision(limit, point, 'limit', 'phase_end',
                            '第 {} 回合节点 {} 已完成，停在 ADVANCE 之前'.format(b['turn'], b['sop']),
                            ['advance:from:T{}/{}'.format(b['turn'], b['sop']), at])

    # 3 玩家暂停；4 暂时预算；5 席位自身停点（更严格的席位限制原样保留）
    p = ev.get('pause')
    if p:
        return decision(limit, point, 'pause', 'player_pause', '玩家要求暂停：' + str(p.get('reason') or ''),
                        ['pause:' + str(p.get('by') or 'player'), at])
    bud = ev.get('budget') or {}
    if bud.get('exhausted'):
        return decision(limit, point, 'pause', 'budget_exhausted',
                        '暂时预算用尽，补额度后从原位置继续：' + str(bud.get('what') or ''),
                        ['budget:' + str(bud.get('what') or ''), at])
    stops = sorted((s, v) for s, v in (ev.get('stopped') or {}).items() if v)
    if stops:
        return decision(limit, point, 'pause', 'seat_stopped',
                        '席位调度器已停：' + '；'.join('{}：{}'.format(s, v) for s, v in stops),
                        ['seat:{}:{}'.format(s, v) for s, v in stops] + [at])
    return d


def gate(limit, point, evidence, stage, ins=None, event=None):
    check(limit)
    ev = evidence or {}
    inflight = [i for i in (ev.get('inflight') or []) if isinstance(i, dict)]
    d = order(limit, point, ev, stage, ins, event)
    d.setdefault('victory', None)
    drain = d['outcome'] != 'continue' and bool(inflight)
    if drain and d['reason'] == 'real_time_reached':
        d = decision(limit, point, 'limit', 'real_time_draining',
                     '现实时间已到，先核清在途效果再停：' + '、'.join(sorted(ids_of(inflight))),
                     d['evidence_refs'] + ['inflight:' + i for i in sorted(ids_of(inflight))])
    elif drain and d['reason'] == 'coordinator_end':
        r, v = d['coordinator_end'], d.get('victory')
        d = decision(limit, point, 'coordinator_end', 'coordinator_end_draining',
                     '协调者已决定提前结束，先核清在途效果再停：' + '、'.join(sorted(ids_of(inflight))),
                     d['evidence_refs'] + ['inflight:' + i for i in sorted(ids_of(inflight))])
        early_extras(d, r)
        d['victory'] = v
    d.update(stage=stage, category=CATEGORY.get(d['reason'], 'blocked'), drain=drain, inflight=inflight,
             halt=d['outcome'] != 'continue' and not drain)
    if d['outcome'] == 'continue':
        d['allow'] = None
        d['dispatch'] = True
    else:
        d['allow'] = (list(DRAIN_KINDS) + sorted(ids_of(inflight))) if drain else []
        d['dispatch'] = bool(drain and stage == 'before_dispatch' and
                             (ins.get('kind') in DRAIN_KINDS or str(ins.get('id')) in ids_of(inflight)))
    return d


def before_dispatch(limit, point, ins, evidence=None):
    """每次派发一条调度器指令前调用。ins 为 Scheduler.decide/next 给出的指令（至少有 kind；ADVANCE 带 to）。
    dispatch=False 时不得发出；drain=True 时只可发 RECOVER 或在途指令的回执，halt=True 时完全停派并交  报告。"""
    need(isinstance(ins, dict) and ins.get('kind'), 'ins 须为调度器指令 {kind, ...}')
    return gate(limit, point, evidence, 'before_dispatch', ins=ins)


def after_event(limit, point, event, evidence=None):
    """每个已确认事件后调用（双席同步之后，point 为事件后的时点）。event={kind, seq, confirmed: True, final?, winner?, basis?}；
    kind 取调度器指令种类（SETTLE、ADVANCE、EXECUTE…）或 report。dispatch=True 表示可以去取下一条指令。"""
    return gate(limit, point, evidence, 'after_event', event=event)



TERM_KIND = 'termination'                 # play.json events 里的终止记录
RESUMED_KIND = 'termination_resumed'      # 解除记录（续接后）
NOTICE_KIND = 'termination_notice'
STOP_REPORT = 'ocs.observer.stop/1'
TRANSIENT = ('event_unconfirmed',)        # 等确认即可继续的短暂停顿：不记终止、不报告
# 类别 → 续推方式：same 按原期限恢复（kind=resume）；player 须玩家明确续推（kind=continue）；None 不能续推
RESUME_BY = dict(budget='same', player_pause='same', blocked='same', seat_stop='same',
                 run_limit='player', coordinator_end='player', rule_end=None)
NOTICE_TEXT = dict(budget='暂时预算用尽，推演暂停；补足后从原位置继续。',
                   player_pause='玩家要求暂停，推演已停在当前位置；恢复后从原位置继续。',
                   blocked='推演暂停，等待补齐资料或核验；补齐后从原位置继续。',
                   seat_stop='席位调度器已停，推演暂停；处理后从原位置继续。',
                   run_limit='本次运行已到约定停点，续推点已保存；玩家明确续推后才继续。')


def term_id(event_id):
    return 'term-' + event_id


def check_decision(limit, d):
    """核对交来的是本停点记录下 before_dispatch / after_event 的停止决策，且未被改动（event_id 与原因、时点一致）。"""
    check(limit)
    need(isinstance(d, dict) and d.get('stage') in ('before_dispatch', 'after_event') and
         d.get('category') in CATEGORIES and d.get('outcome') in OUTCOMES,
         '须为 before_dispatch / after_event 给出的决策', 'bad_decision')
    need(d['outcome'] != 'continue', '未到停点：continue 没有终止事件', 'not_stopped')
    need(d.get('limit_id') == limit['id'], '决策不属于这份停点记录', 'bad_decision')
    ref = d.get('resume_ref')
    need(isinstance(ref, dict) and ref.get('limit_id') == limit['id'], '停止决策缺续接位置（resume_ref）', 'bad_decision')
    want = digest(dict(limit=limit['id'], outcome=d['outcome'], reason=d['reason'], clock=ref.get('clock'),
                       seq=ref.get('event_seq')))
    need(d.get('event_id') == want, '停止决策被改动过：event_id 与停点、原因、时点不符', 'tampered')
    need(d['outcome'] == 'rule_end' or d.get('official_winner') is None, '只有规则终局才有正式胜方', 'tampered')
    if d['reason'] == 'sudden_victory':
        v = d.get('victory') or {}
        need(v.get('status') == 'decided' and v.get('id') == 'sudden-' + digest({k: x for k, x in v.items() if k != 'id'})
             and v.get('winner') == d.get('official_winner'), '快速胜利的判定结果缺失或被改动', 'tampered')
    if d['outcome'] == 'coordinator_end':
        r = check_early(limit, d.get('coordinator_end'))
        need(ref.get('coordinator_end') == r['id'], '续接位置与协调者判断不符', 'tampered')
    return d


def state_mod():
    from roles import state
    return state


def commit(project, change_id, make):
    """经  的 update_state 提交；读点过期时重读后由 make(play) 重新决定（返回 None 表示已无须写）。"""
    state = state_mod()
    for i in range(5):
        cur = state.read_state(project)
        patch = make(cur)
        if patch is None:
            return cur
        try:
            return state.update_state(project, cur['revision'], cur['epoch'], change_id, patch)
        except state.RoleError as e:
            if e.code != 'stale_revision' or i == 4:
                raise


def events_of(play, kind):
    return [e for e in play.get('events') or [] if isinstance(e, dict) and e.get('kind') == kind]


def find(play, kind, id_):
    return next((e for e in events_of(play, kind) if e.get('id') == id_), None)


def active_record(play):
    t = play.get('termination') or {}
    return find(play, TERM_KIND, t.get('active')) if t.get('active') else None


def acked(play, event_id):
    return sorted(set(e.get('side') for e in events_of(play, NOTICE_KIND) if e.get('event_id') == event_id))


def cause_of(d):
    """同一停止原因的标识：粘住的早停、恢复后同一时点再判，都认作同一次终止。"""
    if d['outcome'] == 'coordinator_end':
        return 'coord:' + d['resume_ref']['coordinator_end']
    if d['reason'] == 'sudden_victory':
        return 'sudden:' + d['victory']['id']
    return '{}:{}'.format(d['category'], d['reason'].replace('_draining', ''))


def managed_sides(play):
    sides = list(play.get('sides') or [])
    return sides if play.get('role') == 'observer' else [s for s in sides if s == play.get('side')]


def seat_notices(play, d):
    """给本机代管各方会话的说明：只有结论、续推点，不含证据细节和任何分析（协调者早停沿用 seat_notice）。"""
    if d['outcome'] == 'coordinator_end':
        text = d['seat_notice']['text']
    elif d['outcome'] == 'rule_end':
        w = d.get('official_winner')
        text = '规则判定终局{}，推演结束，对局已正式归档。'.format('：{} 胜'.format(w) if w else '')
        v = d.get('victory') or {}
        if v.get('basis'):
            text += '依据条文：' + '；'.join(str(b.get('text')) for b in v['basis'])
    else:
        text = NOTICE_TEXT.get(d['category'], '推演已停，续推点已保存。')
    ref = None if d['outcome'] == 'rule_end' else {k: d['resume_ref'].get(k) for k in ('clock', 'event_seq', 'snapshot')}
    return [dict(side=s, event_id=d['event_id'], outcome=d['outcome'], text=text, resume_ref=copy.deepcopy(ref))
            for s in managed_sides(play)]


def victory_brief(v):
    """快速胜利的报告要点：胜方、依据条文与出处、盘面、游戏时点与现实时间。"""
    if not v or v.get('status') != 'decided':
        return None
    return dict(winner=v['winner'], level=v.get('level'), by=v.get('by'), clock=v.get('clock'),
                snapshot=v.get('snapshot'), now=v.get('now'), facts_ref=v.get('facts_ref'),
                basis=[{k: b.get(k) for k in ('id', 'condition', 'text', 'source')} for b in v.get('basis') or []])


def stop_body(play, d, key, audience, pending, mid_turn):
    from roles import entry, reporting
    ref = d['resume_ref']
    body = dict(schema=STOP_REPORT, kind='stop', report_id=reporting.report_id(key, audience), key=key,
                audience=audience, game_id=play.get('game_id'), branch=key.split('/')[1], clock=ref.get('clock'),
                snapshot=ref.get('snapshot'), event_seq=ref.get('event_seq'), event_id=d['event_id'],
                category=d['category'], stage=d['stage'],
                stop=reporting.stop_section(d, play.get('sides') or []), victory=victory_brief(d.get('victory')),
                mid_turn=mid_turn, pending_slots=list(pending), images=[],
                image_pending=['终止时点的盘面图：待出图，先以 snapshot 与证据文字为准'],
                at=entry.now(), note='观察者终止报告，只给用户，不得交给任何一方会话')
    if audience == 'omniscient' and d.get('coordinator_end'):
        j = d['coordinator_end']                        # 完整判断只进全知版
        body['coordinator_end'] = {k: copy.deepcopy(j.get(k)) for k in
                                   ('id', 'trigger', 'conclusion', 'trailing', 'factors', 'explanation', 'ignored')}
    return body


def render_stop(b):
    s = b['stop']
    c = b.get('clock') or {}
    lines = ['# 推演已停 · 第 {} 游戏回合节点 {}'.format(c.get('turn'), c.get('sop')), '',
             '> ' + s['text'], '', '**类别**：{}（{}）'.format(b['category'], s['outcome']),
             '', '**胜负**：' + s['result'], '', '**能否续推**：' + s['resume_note'],
             '', '**证据**：' + '；'.join(map(str, s['evidence']))]
    v = b.get('victory')
    if v:
        lines += ['', '**快速胜利依据**：' + '；'.join('{}（{}）'.format(x['text'], x['source']) for x in v['basis']),
                  '', '**判胜时点**：第 {} 回合节点 {} · 现实时间 {}'.format(
                      (v['clock'] or {}).get('turn'), (v['clock'] or {}).get('sop'), v.get('now') or '未记录')]
    j = b.get('coordinator_end')
    if j:
        lines += ['', '## 协调者判断（全知）', '', '**近乎无望的一方**：' + str(j['trailing']), '',
                  '**说明**：' + str(j['explanation'])]
    if b['mid_turn']:
        lines += ['', '（回合中途停止：本玩家回合没有清理槽位，本报告单独记录停止原因）']
    if b['pending_slots']:
        lines += ['', '**同一时点待发的边界报告**：' + '、'.join(b['pending_slots'])]
    for p in b['image_pending']:
        lines += ['', '（待补图：{}）'.format(p)]
    lines += ['', '依据：盘面 {} · 已确认事件 #{} · 终止事件 {}'.format(
        str(b.get('snapshot'))[:12], b.get('event_seq'), b['event_id'])]
    return '\n'.join(lines) + '\n'


FULL_POINT = ('game_id', 'branch', 'seal', 'snapshot', 'clock', 'event_seq', 'pending_actor')   # CONTRACT 的 point


def stop_reports(project, play, d, branch, store=None, point=None, report=None):
    """终止报告。观察者模式且  给了完整读点（CONTRACT point）时交  的 reporting.final_report：与同一时点的
    玩家回合短报合成一份（how=boundary / after_turn / mid_turn），进  台账，由  deliver 交付；report 为其余参数
    {events, changes, event, plans, analysis, audience}。没有完整读点时退回本包的终止报告（经 store_report 存放、
    visibility 核查；公开版必出，全知视角下另出全知版；回合中途没有清理槽位照样出，同一时点未报的边界槽位列入
    pending_slots）。非观察者模式没有观察者目录，正文随记录交主对话。"""
    clock = d['resume_ref'].get('clock') or {}
    key = '{}/{}/T{}/STOP-{}'.format(play.get('game_id'), branch, clock.get('turn'), d['event_id'])
    if play.get('role') != 'observer':
        body = stop_body(play, d, key, 'public', [], True)
        return dict(via='inline', key=key, files={}, report_ids={'public': body['report_id']}, inline=body,
                    note='非观察者模式：终止说明随终止记录交主对话')
    from roles import reporting, visibility
    if isinstance(point, dict) and all(k in point for k in FULL_POINT) and hasattr(reporting, 'final_report'):
        need(point['clock'] == clock and point['event_seq'] == d['resume_ref'].get('event_seq') and
             point['snapshot'] == d['resume_ref'].get('snapshot'), '读点与停止决策的时点、事件序号、盘面不符', 'bad_point')
        kw = {k: v for k, v in (report or {}).items() if k in ('events', 'changes', 'event', 'plans', 'analysis',
                                                                'audience', 'rows')}
        out = reporting.final_report(project, d, point, **kw)
        files = (out.get('report') or {}).get('files') or {}
        return dict(via='reporting.final_report', key=out['key'], how=out['how'], status=out['status'],
                    report_ids={(out.get('report') or {}).get('audience') or 'merged': out['report_id']},
                    files=files, actions=out['actions'], dropped=out['dropped'], inline=None,
                    note='交付由 R6 reporting.deliver / redeliver 按 report_id 办理')
    due = reporting.due(project, branch)
    here = [s for s in due if s.get('game_turn') == clock.get('turn') and s.get('node') == clock.get('sop')]
    pending = [s['key'] for s in due]
    store = store or reporting.store_report
    audiences = ['public'] + (['omniscient'] if visibility.view(project)['mode'] == 'omniscient' else [])
    files, ids = {}, {}
    for a in audiences:
        body = stop_body(play, d, key, a, pending, not here)
        files[a] = store(project, a, key, body, render_stop(body))
        ids[a] = body['report_id']
    return dict(via='store_report', key=key, files=files, report_ids=ids, inline=None,
                note='没有完整读点，未登记到报告台账')


def formal_archive(project, d, token=None):
    """规则终局的正式归档：session.archive.close（席位未写“终局”时——例如回合中途的快速胜利——以 force 并写明
    终止事件），再按公开与各代管方导出。已关闭、已导出过的不重做（崩溃后重放同一终止事件也只补缺的部分）。"""
    state = state_mod()
    ws, _ = state.session_modules()
    import archive as session_archive
    root = Path(project).resolve()
    sess = ws.load(root)
    forced = None
    if not sess.get('closed'):
        reason = '规则终局（终止事件 {}）：{}'.format(d['event_id'], d['text'])
        try:
            session_archive.close(root, reason, result=d.get('official_winner') or '', by='rule', token=token)
            forced = False
        except ws.SessionError as e:
            if e.code != 'not_final':
                raise
            session_archive.close(root, reason, result=d.get('official_winner') or '', by='rule', force=True,
                                  token=token)
            forced = True
        sess = ws.load(root)
    base = ws.common(root)['archive']
    exports = []
    for scope in ['public'] + [s for s in sess['sides'] if sess['seats'][s]['control'] == 'harness']:
        old = sorted(base.glob('{}-{}-r{}-*.zip'.format(sess['game_id'], scope, sess['revision']))) \
            if base.is_dir() else []
        if old:
            exports.append(dict(scope=scope, zip=str(old[0]), reused=True))
        else:
            r = session_archive.export(root, scope)
            exports.append(dict(scope=scope, zip=r.get('zip'), archive=r['archive'], reused=False))
    return dict(closed=sess['closed'], forced=forced, exports=exports, by='session.archive')


def halt_of(rec):
    """交  的停派指令。"""
    return dict(halt=True, dispatch=False, allow=[], event_id=rec['event_id'], category=rec['category'],
                resume_ref=copy.deepcopy(rec['resume_ref']), resume_by=RESUME_BY.get(rec['category']))


def finished_view(play, rec, status, **kw):
    sent = acked(play, rec['event_id'])
    return dict(status=status, event_id=rec['event_id'], record=rec, dispatch=halt_of(rec),
                report=rec['report'], archive=rec['archive'],
                notices=[n for n in rec['notices'] if n['side'] not in sent], **kw)


def finalize(project, limit, decision, point=None, report=None, store=None, archive=None, token=None, branch=None):
    """把一个已停（halt=True）的决策落成终止事件：绑定原因与证据，交  存终止报告，给出双方说明，
    规则终局走正式归档，其余保留对局与续推点；返回交  的停派指令（dispatch）。

    point：停下时的完整读点（CONTRACT point：game_id、branch、seal、snapshot、clock、event_seq、pending_actor，
    取自  current_point）；给了且是观察者模式时终止报告交  reporting.final_report 与同一时点短报合并，
    report 为其余参数 {events, changes, event, plans, analysis, audience}；不给时用本包的终止报告（见 stop_reports）。
    store：本包终止报告的存放（缺省 reporting.store_report，可注入）；archive：正式归档 fn(project, decision, token)
    （缺省 formal_archive，可注入）；token：玩家口令（session 设了玩家口令时 close 需要）。
    返回 status：recorded（新记下）/ exists（同一终止已记，不重复报告、归档、说明）/
    reactivated（续接后同一原因在同一处再停：重新生效，不重复报告）/ draining（在途效果未核清，什么都不做）/
    transient（等确认的短暂停顿，不记）。notices 为尚未登记送达的说明（ 逐方发出后调 ack_notice）。"""
    d = check_decision(limit, decision)
    eid = d['event_id']
    if d.get('drain') or not d.get('halt'):
        return dict(status='draining', event_id=eid, dispatch=dict(halt=False, dispatch=d.get('dispatch'),
                                                                   allow=list(d.get('allow') or [])),
                    record=None, notices=[], report=None, archive=None)
    if d['reason'] in TRANSIENT:
        return dict(status='transient', event_id=eid, dispatch=dict(halt=False, dispatch=False, allow=[]),
                    record=None, notices=[], report=None, archive=None)
    from roles import entry
    entry.current(project)                              # 核对启动封存仍是登记的那一份
    state = state_mod()
    play = state.read_state(project)
    act = active_record(play)
    rec = find(play, TERM_KIND, term_id(eid))
    if act and (act['event_id'] == eid or (act['limit_id'] == limit['id'] and act['cause'] == cause_of(d))):
        return finished_view(play, act, 'exists', again=None if act['event_id'] == eid else eid)
    if rec is None and act is None:                     # 续接后同一原因在同一处再停（例如预算仍未补足）
        rec = next((e for e in reversed(events_of(play, TERM_KIND))
                    if e['limit_id'] == limit['id'] and e['cause'] == cause_of(d)
                    and e['resume_ref'].get('clock') == d['resume_ref'].get('clock')
                    and e['resume_ref'].get('event_seq') == d['resume_ref'].get('event_seq')), None)
    if rec is not None:
        if rec['outcome'] != 'rule_end':
            play = commit(project, 'termination:reactivate:{}:{}'.format(rec['event_id'], play['revision']),
                          lambda cur: dict(termination=dict(active=rec['id'], last=rec['event_id'])))
        return finished_view(play, rec, 'reactivated' if rec['outcome'] != 'rule_end' else 'exists')

    branch = branch or (point or {}).get('branch') or 'main'
    report = stop_reports(project, play, d, branch, store, point, report)
    arch = None
    if d['outcome'] == 'rule_end':
        arch = (archive or formal_archive)(project, d, token)
    rec = dict(id=term_id(eid), kind=TERM_KIND, event_id=eid, limit_id=limit['id'], limit=copy.deepcopy(limit),
               outcome=d['outcome'], reason=d['reason'], category=d['category'], stage=d['stage'], text=d['text'],
               evidence_refs=list(d['evidence_refs']), official_winner=d.get('official_winner'),
               resume_ref=copy.deepcopy(d['resume_ref']), cause=cause_of(d),
               victory=victory_brief(d.get('victory')),
               coordinator_end=(d.get('coordinator_end') or {}).get('id'),
               report=report, notices=seat_notices(play, d), archive=arch,
               resumable=RESUME_BY.get(d['category']) is not None, keep_open=d['outcome'] != 'rule_end',
               at=entry.now())

    def make(cur):
        if find(cur, TERM_KIND, rec['id']):
            return None
        return dict(events=[rec], termination=dict(active=rec['id'], last=eid))
    play = commit(project, 'termination:' + eid, make)
    return finished_view(play, find(play, TERM_KIND, rec['id']) or rec, 'recorded')


def resume_point(project):
    """只读：当前生效的终止记录。 启动、续接或派发前先查：halt=True 时不得派发游戏动作。"""
    play = state_mod().read_state(project)
    rec = active_record(play)
    if rec is None:
        return dict(status='none', halt=False, record=None, notices=[])
    how = RESUME_BY.get(rec['category'])
    v = finished_view(play, rec, 'closed' if how is None else 'halted')
    v.update(halt=True, resume_by=how)
    return v


def resume_run(project, start, request=None, by=None):
    """解除当前终止记录，返回续接用的停点记录（ 随后用它 before_dispatch）。

    start：续接时点（ current_point 或席位实况），{clock, event_seq, settled, at, last_turn}；须与终止时的
    续接位置一致（时点、已确认事件序号），否则说明停下后盘面动过，拒绝（resume_mismatch）。
    暂停类（预算、玩家暂停、待核、席位停）按原期限恢复（kind=resume，目标不后移）；by='player' 且给了新 request
    时按玩家续推。到期与协调者早停须 by='player'（kind=continue，未给新期限时重设默认停点，已结算的回合不重做）。
    规则终局拒绝（closed）。同一终止只解除一次：再调返回 status=none 的拒绝（no_halt）。"""
    state = state_mod()
    play = state.read_state(project)
    rec = active_record(play)
    need(rec is not None, '没有生效的终止记录，无须恢复', 'no_halt')
    how = RESUME_BY.get(rec['category'])
    need(how is not None, '规则已判终局，对局已正式归档，不能续推', 'closed')
    ref = rec['resume_ref']
    s = start or {}
    c = s.get('clock') or {}
    rc = ref.get('clock') or {}
    need((c.get('turn'), c.get('sop')) == (rc.get('turn'), rc.get('sop')) and
         (type(s.get('event_seq')) is not int or type(ref.get('event_seq')) is not int or
          s['event_seq'] == ref['event_seq']),
         '续接时点 {} / #{} 与终止时的续接位置 {} / #{} 不符：停下后盘面有变动，先核对'.format(
             c, s.get('event_seq'), rc, ref.get('event_seq')), 'resume_mismatch')
    # 停下时已结算的回合不重算：调用方漏报 settled 时以终止记录的依据补上，相对回合数从下一回合算起
    known = [int(r[len('settle:T'):]) for r in rec['evidence_refs'] if str(r).startswith('settle:T')]
    start = dict(s, settled=sorted(set(s.get('settled') or []) | set(known)))
    if how == 'same' and not (by == 'player' and request is not None):
        lim, mode = compile_limit(dict(kind='resume', limit=rec['limit']), start), 'resume'
    else:
        need(by == 'player', '{}后须由玩家明确续推（by=player）'.format(
            '运行到期' if rec['category'] == 'run_limit' else '协调者提前结束'), 'need_player')
        lim, mode = compile_limit(dict(kind='continue', previous=rec['limit'], by='player', limit=request),
                                        start), 'continue'
    mark = dict(id='term-resume-' + rec['event_id'], kind=RESUMED_KIND, event_id=rec['event_id'], by=by or 'harness',
                mode=mode, limit_id=lim['id'], at=state._now())

    def make(cur):
        a = active_record(cur)
        need(a is not None and a['event_id'] == rec['event_id'], '终止记录已被别处解除或替换', 'no_halt')
        rows = [mark]
        if mode == 'continue' and cur['role'] != 'observer':        # 玩家续推就是新的跨回合授权，落盘供检查点核对
            rows.append(grant_event(cur, lim, by))
        return dict(events=rows, termination=dict(active=None, last=rec['event_id']))
    commit(project, 'termination:resume:{}:{}'.format(rec['event_id'], play['revision']), make)
    return dict(status='resumed', mode=mode, limit=lim, from_event=rec['event_id'], resume_ref=copy.deepcopy(ref))


def ack_notice(project, event_id, side, receipt=None):
    """把终止说明送达一方会话后登记。同一方重复登记不重复写。返回尚未送达的一方列表。"""
    play = state_mod().read_state(project)
    rec = find(play, TERM_KIND, term_id(event_id))
    need(rec is not None, '没有这个终止事件：' + str(event_id), 'no_termination')
    need(side in [n['side'] for n in rec['notices']], '{} 不在这次终止的说明对象里'.format(side), 'bad_side')
    mark = dict(id='term-ack-{}-{}'.format(event_id, side), kind=NOTICE_KIND, event_id=event_id, side=side,
                receipt=receipt, at=state_mod()._now())
    play = commit(project, mark['id'],
                  lambda cur: None if find(cur, NOTICE_KIND, mark['id']) else dict(events=[mark]))
    sent = acked(play, event_id)
    return [n['side'] for n in rec['notices'] if n['side'] not in sent]


__all__ = ['evaluate', 'before_dispatch', 'after_event', 'settle_flags', 'bind_settled', 'settled_answer',
           'run_grant', 'authorize_run', 'revoke_run', 'seat_stop', 'OUTCOMES', 'CATEGORIES',
           'LimitError', 'victory_spec', 'victory_spec_from_package', 'check_victory', 'assess_early_end',
           'finalize', 'resume_point', 'resume_run', 'ack_notice', 'formal_archive']
