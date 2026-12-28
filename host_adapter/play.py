"""Single-seat host. No transport, model selection or file execution here."""
from copy import deepcopy
from pathlib import Path
import time
import json

from history.store import now
from model.core import digest, need
from . import audit
from .observations import _call, accept_return
from .seat import check_session, startup_for


# 对弈者的主对话（kind=main）和观察者已登记的分方席位（kind=seat）。director、协调者（coordinator）、

# 是否仍有效（已登记、代次未过期）由注入的 guard 判断。
SEAT_KIND = dict(opponent='main', observer='seat')
CALLER = ('game_id', 'branch', 'session_id', 'epoch', 'kind', 'side')
# 交给 guard 的动作名（roles.json actions 的词表）与本循环内的环节（stage）
GUARD_ACTION = dict(open='full_loop', start='full_loop', step='full_loop', tool='query',
                    send='decide_own_side', reply='decide_own_side', report='decide_own_side',
                    answer='full_loop', import_batch='full_loop', handback='full_loop')


def seat_caller(role, caller, s):
    """核对棋手上下文与本席位调度器一致。对弈者不带 caller 时保持旧行为（返回 None）。"""
    need(role in SEAT_KIND, '完整单方循环仅限对弈者主对话或观察者已登记的席位')
    if caller is None:
        need(role == 'opponent', '观察者席位须带 R0 签发的席位上下文')
        return None
    need(isinstance(caller, dict) and all(k in caller for k in CALLER), '棋手上下文缺字段：' + '、'.join(CALLER))
    need(caller['kind'] == SEAT_KIND[role],
         '{} 模式只接受 kind={} 的棋手上下文，协调者、子任务和别的角色不能冒用'.format(role, SEAT_KIND[role]))
    need(all(isinstance(caller[k], str) and caller[k] for k in ('game_id', 'branch', 'session_id', 'side'))
         and type(caller['epoch']) is int and caller['epoch'] >= 0, '棋手上下文字段无效')
    game = (s.get('links') or {}).get('session') or s.get('game')
    need((caller['game_id'], caller['branch'], caller['side']) == (game, s['branch'], s['side']),
         '棋手上下文的对局、分支或阵营与本席位不符')
    return deepcopy(caller)



# 只开放下面这几个固定选项，各自只映射到调度器 WAIT 答复的一个字段，不收任意 WAIT 字段。
OWN_OPTIONS = dict(
    confirm=[dict(id='approve', label='批准', reply='approve=true'),
             dict(id='reject', label='否决', reply='approve=false，须给 defects')],
    plan=[dict(id='proceed', label='暂不制定', reply='proceed=true')])


def own_options(ins):
    """本方决策 WAIT 的固定选项（见 OWN_OPTIONS）；不是这类问题时返回 None。"""
    ins = ins or {}
    if ins.get('kind') != 'WAIT' or ins.get('to') != 'player' or ins.get('pending'):
        return None
    opts = OWN_OPTIONS.get(ins.get('choice'))
    return deepcopy(opts) if opts else None


def receipt_confirm(ins, s):
    """调度器请本方玩家确认一份执行回执或核算结果（WAIT choice=confirm，about 指向调度器 s['confirm'] 里的那条指令）。
    落实对方（外部方）决定的 EXECUTE 待确认时，调度器的 pending 要到确认后才清；这类确认仍是本方用户的确认，
    只写 approve / defects（on_wait 只动 s['confirm']），不触及 pending，也不能借它答对方的选择。"""
    ins, c = ins or {}, (s or {}).get('confirm') or {}
    return bool(ins.get('kind') == 'WAIT' and ins.get('to') == 'player' and ins.get('choice') == 'confirm'
                and not ins.get('pending') and ins.get('about')
                and ins['about'] == (c.get('instruction') or {}).get('id'))


def seat_point(s):
    """交给 guard 的时点（CONTRACT.md point）。event_seq 暂取已确认事件数， 的 current_point 接入后以其为准。"""
    return dict(game_id=(s.get('links') or {}).get('session') or s.get('game'), branch=s['branch'],
                seal=(s.get('startup') or {}).get('seal'), snapshot=s.get('snapshot'), clock=deepcopy(s['clock']),
                event_seq=len(s.get('seen_events') or ()), pending_actor=(s.get('pending') or {}).get('actor'))



# 停下来时按下表给出交接原因（handoff.reason）和交给谁（handoff.to）：
#   own_decision   本方决策：WAIT 给本方玩家（计划由玩家定、待确认、无法自动的本方待决、接管）、玩家手动执行
#   external_user  外部用户：对弈者模式下另一方（用户持有）的环节或反应待决，作为一个问题返回用户


#   budget         预算：本次步长（scope=run，可原位续接）或总预算（scope=total，须补额度）用尽，绝不当成用户问题
#   recovery       恢复：模型调用发出后未知结果、挂起、上一批结果待核（RECOVER）
#   pause          暂停：玩家暂停或停滞（须明确恢复）
#   final / stop   终局 / 到达授权停点（席位调度器 STOP）
#   blocked        其余硬阻塞（缺处理器、报错），原样交回


ROUTES = ('own_decision', 'external_user', 'other_player', 'public', 'budget', 'recovery', 'pause', 'final',
          'stop', 'blocked')
ROUTE_TEXT = dict(own_decision='本方决策须由玩家给出', external_user='对方（用户）的环节或反应，作为问题交给用户',
                  other_player='对方棋手的环节或反应，暂停本席并交 R3 唤醒对方', public='公共事务，只经唯一公共入口处理',
                  budget='预算用尽', recovery='待恢复：保留原调用与原指令，续接时先查已提交结果', pause='已暂停',
                  final='规则终局', stop='已到授权停点', blocked='硬阻塞，须外部处理')
# 预算计量的四项，以及 PlayerLoop / Runtime 限额原因到它们的对应
METER = ('steps', 'tools', 'requests', 'seconds')
LIMIT_KEY = dict(steps='steps', tools='tools', requests='requests', seconds='seconds',
                 total_steps='steps', total_tools='tools', total_seconds='seconds')


def ledger(loop):
    """本席位已用的累计量，取自持久的运行账与调用账（不随 PlayerLoop 实例或进程重启归零）：
    steps、seconds 为 Runtime 的累计 totals；requests、tools 为 ModelHost 调用账里的模型请求与工具调用数。"""
    t = loop.rt.book.d['totals']
    log = getattr(loop.host, 'log', None)
    c = log.counts() if log is not None else {}
    return dict(steps=t.get('steps', 0), tools=c.get('tool_calls', 0), requests=c.get('requests', 0),
                seconds=t.get('seconds', 0))


def seat_route(role, side, sides, out, ins):
    """PlayerLoop 的停点结果 out（及当前 open 指令 ins）→ (交接原因, 交给谁)。只读，不改 out。"""
    owner = 'user' if role == 'opponent' else 'r3'
    ins = ins or {}
    st = out.get('state')
    if st == 'user':
        to = ins.get('to') if ins.get('kind') == 'WAIT' else None
        if to == 'player':
            return 'own_decision', 'user'
        if to in sides and to != side:
            return ('external_user', 'user') if role == 'opponent' else ('other_player', 'r3')
        return 'public', owner
    if st == 'blocked':
        if out.get('reason') == 'advance_player':
            return 'public', owner
        if out.get('reason') == 'execute_player':
            return 'own_decision', 'user'
        if ins.get('kind') == 'RECOVER':
            return 'recovery', owner
        return 'blocked', owner
    if st == 'limit':
        return 'budget', 'seat'
    if st in ('awaiting_reply', 'suspend'):
        return 'recovery', 'seat'
    if st in ('paused', 'stalled'):
        return 'pause', owner
    if st == 'finished':
        return 'final', owner
    if st == 'stopped':
        return 'stop', owner
    return 'blocked', owner


def entry_weather(startup, turn):
    """中途入场的那一回合天气已定、而席位还停在天气节点：返回待核结果（同 weather_turn.pending 的形状），调度器据此停下
    交玩家，不再掷一次。其他回合、没有登记天气时返回 None。"""
    e = startup.get('entry') or {}
    if e.get('weather') is None or e.get('turn') != turn:
        return None
    return dict(event='Weather.T{}'.format(turn), purpose='weather', weather_sha=None, pending=[dict(
        code='entry_weather_unregistered', zone=None,
        why='启动包写明本回合天气已定，调度器没有登记入口；不重掷')])


class PlayerLoop:
    """Drive the existing runtime and ModelHost, using one serialized, trusted caller."""

    def __init__(self, host, role, context, respond, session_root=None, project_choice=None, l3=None,
                 accept=None, caller=None, guard=None, recover=None):
        """accept：host_adapter.accept_loop.Acceptance。交回宿主的 VALIDATE、SURVEY、CLOSE 由它算验收、
        交付、写记忆并唤醒依赖任务后继续；它不办（返回 None 或未交付）的照旧交回。

        role 取 opponent（对弈者主对话）或 observer（观察者已登记席位，须带 caller）。两者共用同一驱动、
        同一套规则校验。caller 是  签发的上下文；guard(caller, action, point, stage) 在打开、每步、每次工具、
        发送、模型回报、提交和用户答复前调用，拒绝时抛 ValueError 或返回 False。guard 缺省为 None：不额外核验（旧行为）。

        recover(did, n) 可选，模型请求发出后结果未知（超时、进程退出）时按原调用号向传输取回结果，返回
        respond 同形状的 dict 或 None（仍未到）；不新建调用、不计新请求。缺省 None：停在 awaiting_reply 保留原调用。
        另有三个由角色层（roles.player.open_seat）挂上的钩子，缺省都不用：vouch（来源核实，恢复时重做答复用）、
        board_point()（ 共同盘面读点，返回 dict 或 None）、inflight()（ 提交账未了结的正式执行列表）。"""
        need(role in SEAT_KIND, '完整单方循环仅限对弈者模式或观察者的已登记席位')
        need(guard is None or callable(guard), 'guard 须为可调用对象')
        need(recover is None or callable(recover), 'recover 须为可调用对象')
        self.host, self.rt = host, host.rt
        self.role, self.guard = role, guard
        self.recover = recover
        self.vouch = self.board_point = self.inflight = None
        self.context, self.respond = context, respond
        self.project_choice, self.l3 = project_choice, l3
        self.accept, self.accepted = accept, []
        self.rt.sch.load()
        s = self.rt.sch.s
        self.caller = seat_caller(role, caller, s)
        self.scope = self._scope(s)
        self.module = None
        self.root = session_root or (s.get('startup') or {}).get('project')
        self.startup = startup_for(s)
        self._check()
        self._guard('open')
        if self.startup and self.rt.mode == 'live' and s['permission']=='execute':
            gate = getattr(self.rt,'weather_gate',None)
            from .weather_pack import assemble
            def weather_order(turn):
                held = entry_weather(self.startup, turn)
                if held:
                    return held
                need(gate is not None, '天气节点需要绑定 VASSAL Gate')
                gate.ctx['weather_pack'] = assemble(self.startup)
                return gate.weather_order(turn)
            if gate is not None:
                gate.ctx['weather_pack'] = assemble(self.startup)
            self.rt.sch.weather_order = weather_order

    def weather(self):
        """Current turn only. The weather node owns the draw, queries never reroll."""
        s = self._check()
        return deepcopy(s.get('turn_weather',{}).get(str(s['clock']['turn'])))

    @staticmethod
    def _scope(s):
        return (s['game'], s['branch'], s['side'], s['links'].get('session'),
                (s.get('startup') or {}).get('seal'))

    def _check(self):
        self.rt.sch.load()
        s = self.rt.sch.s
        need(self._scope(s) == self.scope, '席位、分支或启动版本已改变')
        seat = check_session(self.rt, self.root, self.startup)
        if seat:
            self.module = seat['module']
        return s

    def _guard(self, stage):
        """每个动作前与模型回报时重验棋手上下文（权限 guard 注入）。没有 guard 时不做事。"""
        if self.guard is None:
            return
        ok = self.guard(deepcopy(self.caller), GUARD_ACTION[stage], seat_point(self.rt.sch.s), stage)
        need(ok is not False, '棋手上下文已失效或无权{}：{}'.format(stage, GUARD_ACTION[stage]))

    def point(self):
        """本席的读点（CONTRACT point）。挂了 board_point（ current_point）且共同盘面可推进时，event_seq 取共同盘面的
        已确认事件序号；否则沿用本席已确认事件数（seat_point）。run_seat 的读点核对、恢复引用和 的读点核对都用它。"""
        pt = seat_point(self.rt.sch.s)
        bp = self.board_point() if self.board_point is not None else None
        if isinstance(bp, dict) and type(bp.get('event_seq')) is int:
            pt['event_seq'] = bp['event_seq']
        return pt

    def _ticket(self, ins):
        """A stable resume key. No raw model order, private facts or session paths."""
        return dict(id=ins['id'], actor=(ins.get('pending') or {}).get('actor') or ins.get('to'),
                    choice=ins.get('choice'), clock=deepcopy(ins['clock']),
                    binding=digest([self.scope, ins]))

    def _stop(self, out):
        ins = out.get('instruction') or {}
        if out['state'] != 'handoff':
            return dict(state=out['state'], reason=out['reason'], instruction=ins.get('id'))
        if ins.get('kind') == 'STOP':
            if self.rt.sch.s['stopped'] == '终局':
                return dict(state='finished', instruction=ins['id'])
            return dict(state='stopped', reason=ins['reason'], instruction=ins['id'])
        if ins.get('kind') != 'WAIT':
            return dict(state='blocked', reason=out['reason'], instruction=ins.get('id'))
        question = self._ticket(ins)
        if self.project_choice:
            public = self.project_choice(deepcopy(ins))
            need(set(public) <= {'options', 'impact', 'prompt'}, '只接受已投影的问题、选项和影响')
            question.update(public)
        return dict(state='user', question=question)

    def _settle(self, out):
        """阶段结束、执行后观测的交回点：验收 → deliver → sync_memory → 依赖唤醒。交付了返回真。"""
        ins = out.get('instruction') or {}

        if not self.accept or out['state'] != 'handoff' or \
                out['reason'] not in getattr(self.accept, 'reasons', ('no_handler',)):
            return False
        self._active(ins['id'])
        if getattr(self, 'guard', None) is not None:
            self._guard('step')
        res = self.accept.settle(self.rt, ins)
        if not res or res['state'] != 'delivered':
            if res:
                self.accepted.append(res)
            return False
        self.accepted.append(res)
        return True

    def _active(self, did):
        state = self._check()
        need(not self.rt.book.paused() and (state.get('open') or {}).get('id') == did,
             '已暂停或指令已更换')
        return state

    def run(self, max_requests=16):
        """time the whole run and meter it once as kind='run' (separate from model/tool rows)."""
        need(type(max_requests) is int and max_requests >= 0, '请求上限须为非负整数')
        began, t0, out = now(), time.monotonic(), None
        try:
            out = self._run(max_requests)
            return out
        finally:
            audit.meter_run(getattr(self.host, 'store', None), self.rt.sch.s,
                            (time.monotonic() - t0) * 1000, started=began, ended=now(),
                            extra=dict(state=(out or {}).get('state', 'error'), reason=(out or {}).get('reason'),
                                       instruction=(out or {}).get('instruction')))


    def run_seat(self, point=None, max_requests=16, budget=None, stop=None, yield_to=None):
        """跑到下一个停点并分流。结果保留 run() 的全部字段，另加：
          handoff    {reason, to, state, detail, text, scope?}：交接原因（见 ROUTES）与交给谁（user / r3 / seat）
          instruction  停点所在的调度器指令 ID（没有则为 None）
          resume_ref {seat, session_id, epoch, instruction, kind, choice, binding, call, point}：续接位置
          budget     {cap, used, spent, left}：按持久账的连续计量
          handed     观察者席位交权时 yield_to(结果) 的返回（ 的接收回执）
        观察者席位遇另一棋手或公共事务时 state 改为 'yield'（原状态在 handoff.state），不冒充用户问题。

        point：调用方读到的时点（CONTRACT point）。给出的 game_id/branch/seal/snapshot/clock 与本席不符时
        不推进，返回 state='refused'、reason='stale_point'。
        budget：总预算 {steps, tools, requests, seconds} 的上限，按 ledger() 的累计量算，重开实例、换 ID、
        重启都不归零；用尽时 handoff.scope='total'。本次步长（Runtime limits、max_requests）用尽为 scope='run'，
        再调一次即从原位续接，不消耗也不重置总预算。
        stop：可选 stop(point, state) →  决策或 None；outcome 不是 continue 时不派发任何动作。
        yield_to：可选，观察者席位停下时调用（ 的交权入口），对弈者从不调用。

        续接顺序：读点核对 → 先查已提交结果（player_io.recall：补记已交调度器的模型答复、已关闭 WAIT 的票据）
        → stop →  提交账有未了结的正式执行时交 （state=blocked、reason=inflight、handoff.to=r4，不派发）
        → 原 WAIT 仍开着的已收答复原样重做 → 预算 → 推进。停点的 resume_ref 与问题记入续接账；同一问题再交出时
        handoff.repeat=True。结果另带 recovered（有补记或重做时）与 resume（有问题时：首次交出时间与次数）。"""
        need(type(max_requests) is int and max_requests >= 0, '请求上限须为非负整数')
        need(budget is None or isinstance(budget, dict) and set(budget) <= set(METER) and all(
            v is None or type(v) in (int, float) and v >= 0 for v in budget.values()),
            '总预算只收 ' + '、'.join(METER) + '，取非负数或 None')
        need(stop is None or callable(stop), 'stop 须为可调用对象')
        need(yield_to is None or callable(yield_to), 'yield_to 须为可调用对象')
        cap = {k: v for k, v in (budget or {}).items() if v is not None}
        owner = 'user' if self.role == 'opponent' else 'r3'
        s = self._check()
        here = self.point()
        before = ledger(self)
        if point is not None:
            need(isinstance(point, dict), 'point 须为 dict')
            stale = [k for k in ('game_id', 'branch', 'seal', 'snapshot', 'clock')
                     if point.get(k) is not None and point[k] != here[k]]
            if stale:
                return self._handed(dict(state='refused', reason='stale_point', stale=stale), cap, before,
                                    yield_to, route=('blocked', owner))

        recovered = self._recall(False)
        if recovered:
            s = self._check()
            here = self.point()
        if stop is not None:
            d = stop(deepcopy(here), deepcopy(s))
            if d and d.get('outcome', 'continue') != 'continue':
                outcome = d['outcome']
                route = d.get('route') or dict(rule_end='final', coordinator_end='stop', limit='stop').get(outcome) or \
                    ('budget' if d.get('reason') == 'budget_exhausted' else 'pause')
                out = dict(state='finished' if outcome == 'rule_end' else 'stopped', reason=d.get('reason'),
                           termination=deepcopy(d))
                return self._handed(out, cap, before, yield_to, route=(route, owner), scope='total',
                                    recovered=recovered)

        fly = list(self.inflight() or []) if self.inflight is not None else []
        if fly:
            return self._handed(dict(state='blocked', reason='inflight', inflight=deepcopy(fly)), cap, before,
                                yield_to, route=('recovery', 'r4'), recovered=recovered)
        redone = self._recall(True)
        for k, v in redone.items():
            recovered.setdefault(k, []).extend(x for x in v if x not in recovered.get(k, []))
        left = {k: cap[k] - before[k] for k in cap}
        spent = [k for k in METER if k in left and left[k] <= 0]
        if spent:
            return self._handed(dict(state='limit', reason=spent[0]), cap, before, yield_to, scope='total',
                                recovered=recovered)
        saved = {k: self.rt.limits[k] for k in ('steps', 'tools', 'seconds') if k in left}
        try:
            for k in saved:
                self.rt.limits[k] = left[k] if saved[k] is None else min(saved[k], left[k])
            if 'requests' in left:
                max_requests = min(max_requests, int(left['requests']))
            out = self.run(max_requests)
        finally:
            self.rt.limits.update(saved)
        return self._handed(out, cap, before, yield_to, recovered=recovered)

    def _recall(self, redo):
        """player_io.recall 的结果，去掉空项；有要补记或重做的先过一次 guard。"""
        from .player_io import recall, _unreported, Receipts
        if not _unreported(self) and not any(r.get('status') == 'pending'
                                             for r in Receipts(self).read()['tickets'].values()):
            return {}
        self._guard('report' if not redo else 'answer')
        got = recall(self, redo=redo, vouch=self.vouch)
        return {k: v for k, v in got.items() if v}

    def _handed(self, out, cap, before, yield_to, route=None, scope=None, recovered=None):
        """给停点结果补交接原因、指令 ID、恢复引用与计量；观察者席位交 。
        恢复引用与交出的问题记入续接账（player_io.Journal）；同一问题再次交出时 handoff.repeat=True、
        resume.asked_at 为首次交出时间（宿主据此不重复提问）；recovered 为恢复时补记或重做的结果。"""
        from .player_io import Journal
        self.rt.sch.load()
        s = self.rt.sch.s
        ins = s.get('open') or {}
        reason, to = route or seat_route(self.role, s['side'], s['sides'], out, ins)
        res = deepcopy(out)
        q = out.get('question') or {}
        did = out.get('instruction') or q.get('id') or ins.get('id')
        if isinstance(did, dict):
            did = did.get('id')
        mine = ins if ins.get('id') == did else {}
        used = ledger(self)
        left = {k: cap[k] - used[k] for k in cap}
        if reason == 'budget' and scope is None:
            key = LIMIT_KEY.get(out.get('reason'))
            scope = 'total' if str(out.get('reason')).startswith('total_') or \
                (key in left and left[key] <= 0) else 'run'
        if self.role == 'observer' and reason in ('other_player', 'public'):
            res['state'] = 'yield'
        res['instruction'] = did
        res['handoff'] = dict(reason=reason, to=to, state=out.get('state'), detail=out.get('reason'),
                              text=ROUTE_TEXT[reason])
        if scope and reason == 'budget':
            res['handoff']['scope'] = scope
            res['handoff']['text'] = ROUTE_TEXT[reason] + ('：总预算，须补额度' if scope == 'total'
                                                           else '：本次步长，原位续接，不重置总预算')
        c = self.caller or {}
        res['resume_ref'] = dict(
            seat=s['side'], session_id=c.get('session_id'), epoch=c.get('epoch'), instruction=did,
            kind=mine.get('kind'), choice=mine.get('choice'),
            binding=q.get('binding') or (self._ticket(mine)['binding'] if mine.get('kind') == 'WAIT' else None),
            call=out.get('call'), point=self.point())
        res['budget'] = dict(cap=dict(cap), used=used, spent={k: round(used[k] - before[k], 3) for k in METER},
                             left=left)
        book = Journal(self)
        if res['resume_ref']['call'] is None and mine.get('kind') == 'MODEL':     # 发出未回的原调用
            n = (book.read()['calls'].get(did) or {}).get('last')
            if n is not None and (self.host.log.call(n) or {}).get('status') == 'open':
                res['resume_ref']['call'] = n
        if out.get('question'):
            row, again = book.asked(out['question'], now(), res['resume_ref']['point'])
            res['handoff']['repeat'] = again
            res['resume'] = dict(asked_at=row['asked_at'], asks=row['asks'])
        if recovered:
            res['recovered'] = deepcopy(recovered)
        book.stop(res['resume_ref'], dict(at=now(), **recovered) if recovered else None)
        if self.role == 'observer' and yield_to is not None:
            res['handed'] = yield_to(deepcopy(res))
        return res

    def _run(self, max_requests=16):
        """One total budget across MODEL handoffs. An uncertain send stays open for recovery."""
        need(type(max_requests) is int and max_requests >= 0, '请求上限须为非负整数')
        rt, host = self.rt, self.host
        left = {k: rt.limits[k] for k in ('steps', 'tools')}
        seconds = rt.limits['seconds']
        deadline = None if seconds is None else time.monotonic() + seconds
        requests = 0
        self._check()
        self._guard('start')
        while True:
            s = self._check()
            self._guard('step')
            if rt.book.paused():
                return dict(state='paused', reason='runtime')
            if deadline is not None and time.monotonic() >= deadline:
                return dict(state='limit', reason='seconds')
            for key, remaining in left.items():
                if remaining is not None and remaining <= 0:
                    return dict(state='limit', reason=key)
            limits = dict(left)
            if deadline is not None:
                limits['seconds'] = deadline - time.monotonic()
            # A session may be paused or taken over between any two automatic instructions.
            if s['links'].get('session'):
                limits['steps'] = 1
            out = rt.run(**limits)
            for key in left:
                if left[key] is not None:
                    left[key] -= out['usage'][key]
            if out['state'] == 'limit' and out['reason'] == 'steps' and s['links'].get('session'):
                continue
            if self._settle(out):
                if left['steps'] is not None:
                    left['steps'] -= 1
                continue
            if (out['state'], out['reason']) != ('handoff', 'model'):
                return self._stop(out)
            ins = out['instruction']
            did = ins['id']
            while True:
                self._active(did)
                if deadline is not None and time.monotonic() >= deadline:
                    return dict(state='limit', reason='seconds')
                stage = host.session.stage(did)
                cfg = (self.context(deepcopy(ins)) if stage in ('new', 'ready_to_send')
                       else dict(constraints=[]))
                weather = self.weather()
                if weather and stage in ('new','ready_to_send'):
                    cfg = dict(cfg,constraints=list(cfg.get('constraints',[]))+[
                        '本回合已核验天气，后续条件效果须查专规。'+json.dumps(weather,ensure_ascii=False,sort_keys=True)])
                packet = host.prepare(order=out['order'], **cfg)
                action = packet['action']
                if action == 'tools':
                    waiting = sum(c['status'] == 'open' for c in host.log.calls(did, 'tool'))
                    if left['tools'] is not None and waiting > left['tools']:
                        return dict(state='limit', reason='tools', instruction=did)
                    self._guard('tool')
                    completed = host.queries(did)
                    if left['tools'] is not None:
                        left['tools'] -= len(completed)
                    continue
                if action == 'report':
                    file = self.l3(did) if self.l3 and ins['level'] == 'L3' else None
                    self._active(did)
                    self._guard('report')
                    result = host.submit(did, l3=file)
                    if result['action'] == 'closed':
                        if left['steps'] is not None:
                            left['steps'] -= 1
                        break
                elif action == 'send':
                    if requests >= max_requests:
                        return dict(state='limit', reason='requests', instruction=did)
                    self._active(did)
                    self._guard('send')
                    n = host.sent(did)
                    requests += 1
                    from .player_io import Journal
                    Journal(self).sent(did, n, now())
                    # On transport failure do not mark the call failed or resend blindly.
                    try:
                        reply = self.respond(packet['text'], did, n)
                    except (TimeoutError, ConnectionError):
                        reply = None
                    if reply is None:
                        return dict(state='awaiting_reply', instruction=did, call=n)
                    self._active(did)
                    # 回报到达时再验一次：上下文已失效则不落账，调用保持已发送，留给有效会话恢复
                    self._guard('reply')
                    result = host.receive(n, **reply)
                elif action == 'awaiting_reply' and self.recover is not None:

                    n = packet['call']
                    self._guard('reply')
                    try:
                        reply = self.recover(did, n)
                    except (TimeoutError, ConnectionError):
                        reply = None
                    if reply is None:
                        return dict(state='awaiting_reply', instruction=did, call=n)
                    self._active(did)
                    self._guard('reply')
                    result = host.receive(n, **reply)
                else:
                    return dict(state=action, reason=packet.get('reason'), instruction=did, call=packet.get('call'))
                if result['action'] == 'suspend':
                    return dict(state='suspend', instruction=did, reason=result.get('reason'))
                if result['action'] == 'retry' and result.get('wait_seconds'):
                    wait = result['wait_seconds']
                    if deadline is not None and time.monotonic() + wait >= deadline:
                        return dict(state='limit', reason='seconds', instruction=did)
                    time.sleep(wait)

    def _waiting(self, ticket):
        s = self._active(ticket['id'])
        ins = s['open']
        need(ins['kind'] == 'WAIT' and all(ticket.get(k) == v for k, v in self._ticket(ins).items())
             and ins['snapshot'] == s['snapshot'] and ins['clock'] == s['clock'], '答复的行动方、时点或起点不符')
        return ins

    def answer(self, ticket, decision, token=None):
        """Only answer an existing pending choice. Never accept arbitrary WAIT fields."""
        ins = self._waiting(ticket)
        pending = ins.get('pending')
        need(pending and pending.get('actor') == ticket['actor'] and pending == self.rt.sch.s['pending'],
             '当前没有对应的待决选择')
        options = pending.get('options')
        need(isinstance(options, list) and options, '缺少可验证的合法选项，请由原裁定入口处理')
        legal = [v['id'] if isinstance(v, dict) else v for v in options]
        need(type(decision) in (str, int) and any(type(decision) == type(v) and decision == v for v in legal),
             '选项不合法')
        self._guard('answer')
        reply = dict(id=ins['id'], decision=decision)
        if token is not None:
            reply['token'] = token
        return self.rt.submit(reply, run=False)

    def confirm(self, ticket, decision, defects=None, token=None):
        """本方决策的用户答复（own_options）：confirm 取 approve / reject（reject 须给 defects），
        plan 取 proceed。只写对应的一个调度器字段；其余（发布计划、给批次）仍走原会话控制入口。"""
        ins = self._waiting(ticket)
        opts = own_options(ins)
        need(opts and (not self.rt.sch.s.get('pending') or receipt_confirm(ins, self.rt.sch.s)),
             '当前问题不是本方决策的确认')
        need(decision in [o['id'] for o in opts], '选项不合法')
        reply = dict(id=ins['id'])
        if decision == 'proceed':
            reply['proceed'] = True
        else:
            reply['approve'] = decision == 'approve'
            if decision == 'reject':
                need(isinstance(defects, list) and defects and all(isinstance(d, str) and d.strip() for d in defects),
                     '否决须给出 defects（非空文字列表）')
                reply['defects'] = list(defects)
        need(defects is None or decision == 'reject', '只有否决才带 defects')
        self._guard('answer')
        if token is not None:
            reply['token'] = token
        return self.rt.submit(reply, run=False)

    def answer_text(self, ticket, text, token=None):
        """Resolve only an unambiguous option ID or label. No free-form scheduler fields.
        先逐字、再按整词把话对到当前唯一的合法选项（player_io.match_text）；歧义、对不上或带否定时
        不落账，报错里列出候选及差别。外部来源与票据账见 player_io.reply。"""
        from .player_io import match_text
        ins = self._waiting(ticket)
        need(isinstance(text, str) and text.strip(), '缺少文字答复')
        m = match_text((ins.get('pending') or {}).get('options', []), text)
        need(m['state'] == 'match', '文字未唯一对应合法选项：' + m.get('text', '') + (
            '；差别：' + json.dumps(m['differences'], ensure_ascii=False, sort_keys=True) if m.get('differences') else ''))
        return self.answer(ticket, m['decision'], token)

    def import_batch(self, ticket, folder, verify):
        """Import one already published segment. The host verifies provenance and event visibility."""
        ins = self._waiting(ticket)
        s = self.rt.sch.s
        need(ins['choice'] == 'segment' and ins['to'] in s['sides'] and ins['to'] != s['side']
             and not s['pending'] and self.module, '当前没有可接收批次的对手环节或模组绑定')
        data = dict(folder=str(Path(folder).resolve()))
        batch = _call('published', data)
        ids = batch['events']
        need(batch['module'] == self.module and batch['start'] == s['snapshot']
             and batch['phase'] in (None, s['clock']['sop']) and batch['pending'] is None,
             '批次模组、起点、时点或待决状态冲突')
        need(ids and all(isinstance(e, str) and e for e in ids) and len(ids) == len(set(ids))
             and not set(ids).intersection(s['seen_events']), '事件缺失、重复或已提交')
        need(verify(deepcopy(batch), deepcopy(ins)) is True, '未核实批次来源、行动方或事件可见性')
        need(batch == _call('published', data), '批次文件在核验后变化')
        self._waiting(ticket)
        self._guard('import_batch')
        return self.rt.submit(dict(id=ins['id'], returned=True, snapshot=batch['snapshot'], events=ids), run=False)

    def handback(self, ticket, review, verify):
        """Verified returned file only. A pending decision is never bypassed by a save."""
        ins = self._waiting(ticket)
        need(ins['choice'] == 'segment' and ins['to'] in self.rt.sch.s['sides']
             and ins['to'] != self.scope[2] and not self.rt.sch.s['pending'], '当前并未交出对手环节')
        self._guard('handback')
        return accept_return(self.rt, review, verify)
