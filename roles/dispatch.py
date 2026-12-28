"""观察者模式的派发与休眠：协调者按共同盘面的行动权唤醒有权席位，经唯一提交入口落实、补同步后再看下一位。

协调者只路由，不决策：
  - 收件人一律由  commit.current_right 给出（held 恢复原方落在提交账里，重启后仍在）；先手未定、待补同步、冻结时
    不默认任何一方。公共事务（推进、天气、先手等按规则双方参与的节点）不归任何一方：唤醒在该节点的各席，各席把
    自己调度器发出的同一公共指令经 commit.submit_once 提交，公共入口键相同只执行一次，后到的拿原回执。
  - 一方的正式动作（ADVANCE、EXECUTE）只取该席调度器自己打开的那条指令（SeatPort.open），用该席由宿主签发的 caller
    提交；协调者不能拿自己拼的指令或别的内容去提交（access.guard 也拒绝协调者 submit）。
  - 敌方临时待决：待决者（pending_actor）自己的会话作选择（SeatPort.decide），答复交回持有该待决的席位原 WAIT；
    持有方的续接指令按待决者的行动权提交；确认后  标出 resumed，原方从原链续接。
  - 提交被暂时拒收（在途、待补同步、读点过期、回执不明、冻结）时不把 retry 交给席位调度器（调度器重试超过 2 次会
    冻结该席），先补同步或等在途了结后再提交同一条指令；非暂时的拒收也不交回席位，交用户处理。
  - 每笔确认后调 sync.sync；补不齐时：等交回的席位（await_seat）由它自己的调度器补走（catch_up：不发交接、
    不取行动权，只放行与已确认公共结果相同的推进），在办的席位（busy）等它办完。

三种“停”分开：席位休眠（seats[阵营] == 'sleep'：无新事件不唤醒、不发交接）、整局暂停（game == 'paused'：
用户叫停、会话未就绪、盘面不可用、迁移冻结、待恢复，可原位继续）、终止（game == 'halted'： 终止记录生效、
席位到停点或规则终局）。

故障与收尾（见文件末段“停点、报告与恢复”）：
  - 停点：入场（start）时 limits.compile_limit 编停点记录，存入 play['dispatch']['run']（进程重启照用，不后移目标）；
    每步派发前 termination.before_dispatch、每个经双席同步的已确认事件后 termination.after_event；halt 时
    termination.finalize（终止记录 +  终止报告），给双方会话只发 finalize 给出的说明（协调者早停只发 seat_notice），
    逐方 ack_notice；席位自己停下（STOP、终局）也走同一条路，不再只回 halted。
    多回合期限接在各席 Runtime 的结算后检查点：经 entry.seat_loop 打开的席位自动登记；另行构造的 Runtime 或配了玩家
    口令的席位调 d.bind_settled()，不接则每回合末都停；不要并进 SETTLE 处理器的报回。
  - 报告：每步按共同盘面已离开的清理边界 reporting.restore 建槽位，reporting.due 逐个出图（capture，无渲染器时待补）、
    publish、deliver（交付通道 send / lookup 由宿主注入；没有时只保存，重启后 redeliver）。
  - 故障：一席失联 → kind=recover code=seat_lost，宿主调 replace_seat 只换该席（子任务随之回收），之后只重投未完成的
    请求（交接按新会话重发，暂扣指令按原请求号重提，submit_once 去重，不重复执行）；提交回执不明 → 不把不明回执
    交回席位，经 commit.recover（注入 recover_fn）核清后交回原指令；在途中断须宿主确认原进程已退出再 recover(exited=True)；
    连续若干步没有新的已确认事件（双方互等、暂扣重提不动）→ kind=user code=stalled，不空转；
    玩家停止请求 → request_stop（ player_pause，按原期限续）；协调者早停 → early_end（只存 accepted，存宿主侧
    observer/run.json）；续推 → continue_run（termination.resume_run）；暂扣指令清单持久化在 play['dispatch']['held']。

席位端口（SeatPort）：协调者这一侧对一个分方会话的全部操作。LoopSeat 接  的 roles.player.run_seat，待决缺省经 Workers
发给该方会话回答（ask_session）；
Python 3.6+。
"""
import copy
import datetime
import json
from pathlib import Path

from roles import access, commit, common_board, state, sync
from roles.state import RoleError

COORD = 'coordinator'
FORMAL = ('ADVANCE', 'EXECUTE')
HALT_REASONS = ('stop', 'final')
SETTLED = 'settled'                 # loop.runtime.SETTLED：结算后检查点没有获准续行
TERMINAL = ('user', 'halted', 'paused', 'recover')
DISPATCH_KEY = 'dispatch'           # play['dispatch']：启动授权与整局暂停（经 update_state 增量提交）
KEEP_LOG = 200
STALL_LIMIT = 8                     # 连续多少步没有新的已确认事件即判为互等 / 空转，停下交用户
RUN_FILE = 'run.json'               # 宿主侧（observer/）的运行记录：协调者早停判断，不进双方可读的 play.json
NOTICE = 'ocs.play.termination_notice/1'


def _seat_receipt(r):
    """提交账里的回执交回席位时只留调度器收的字段：真实写入入口的回执另带 by（谁核的），席位会整份拒收。"""
    from loop.scheduler import RECEIPT
    return {k: v for k, v in r.items() if k in RECEIPT}


def _refuse(code, why, problems=None):
    raise RoleError(why, code, problems or [why])


def _sid(reg):
    return reg.get('id') if isinstance(reg, dict) else reg


def hosted(play):
    """协调者与各方会话是否都由宿主（roles.workers）创建并核验过：只认本代次、state=ready、会话号与登记一致的宿主记录。
    手工登记（Observer.register 的旧调用形态）不算，只能走旧的建议性路由，不能派发。"""
    slots = ((play.get('workers') or {}).get('slots')) or {}
    s = play.get('sessions') or {}
    regs = dict({COORD: _sid(s.get('coordinator'))}, **{k: _sid(v) for k, v in (s.get('seats') or {}).items()})
    for who, sid in regs.items():
        rec = slots.get(who)
        if not sid or not isinstance(rec, dict) or rec.get('epoch') != play.get('epoch') \
                or rec.get('state') != 'ready' or rec.get('session_id') != sid:
            return False
    return bool(regs)


def _holder(right, seats):
    """敌方临时待决：待决者 right['pending_actor'] 不是记着这项待决的那一席时，返回记着它的席位（持有方）。"""
    who = right.get('pending_actor')
    if who is None:
        return None
    holders = [s for s, v in (seats or {}).items() if (v or {}).get('pending_actor') == who and s != who]
    return holders[0] if holders else None


def route(project, branch='main', rows=None):
    """只读判断（另有  的 held 落盘）：下一步该谁。不唤醒任何席位、不投递。

    优先顺序：会话 → 迁移冻结 / 在途或回执不明（恢复）→  终止记录 → 共同盘面（不可用 / 待补同步）→ 行动权。
    返回 dict(to, reason, code, game, seats, actor, turn_owner, pending_actor, holder, public, handler, held, resumed,
    clock, event_seq, sleep, dispatch)：to 取阵营名、public、user、sync、recover；handler 恒为 None（公共事务不归任何一方）；
    dispatch 为 True 表示可以派发。"""
    root = Path(project).resolve()
    play = state.read_state(root)
    sides = list(play['sides'])
    base = dict(to='user', reason='', code=None, game='paused', seats={s: 'sleep' for s in sides}, actor=None,
                turn_owner=None, pending_actor=None, holder=None, public=None, handler=None, held=None,
                resumed=False, clock=None, event_seq=None, sleep=list(sides), dispatch=False)
    s = play['sessions']
    if not (_sid(s.get('coordinator')) and all(_sid(v) for v in s['seats'].values())):
        return dict(base, reason='会话尚未全部就绪', code='sessions_not_ready')
    st = commit.status(root, branch)
    if st.get('frozen'):
        return dict(base, reason='迁移 {} 冻结中：只允许恢复与核验'.format(st['frozen'].get('transition_id')),
                    code='transition_frozen')
    if st.get('open') is not None:
        op = st['open']
        return dict(base, to='recover', code=st['code'], side=op.get('seat'), commit_id=op['commit_id'],
                    reason='提交 {} 尚未了结（{}）：先由 {} 恢复核清，不派发新动作'.format(
                        op['commit_id'], op['status'], op.get('seat')))
    halt = _halt(root)
    if halt:
        return dict(base, game='halted', reason=halt['reason'], code='halted', termination=halt)
    cp = common_board.current_point(root, branch)
    if cp['status'] == 'blocked':
        return dict(base, reason='共同盘面不可用：' + '；'.join(p['text'] for p in cp['problems']), code='board_blocked',
                    problems=[p['text'] for p in cp['problems']])
    if cp['status'] == 'sync':
        return dict(base, to='sync', game='running', code='board_sync',
                    reason='有已确认但未同步的结果，先补同步：' + '；'.join(x['reason'] for x in cp['sync']))
    right = commit.current_right(root, branch, rows)
    out = dict(base, actor=right.get('actor'), turn_owner=right.get('turn_owner'),
               pending_actor=right.get('pending_actor'), held=right.get('held'), resumed=bool(right.get('resumed')),
               clock=right.get('clock'), event_seq=right.get('event_seq'), segment=right.get('segment'),
               seats=dict(right.get('waiting') or base['seats']), reason=right.get('reason'), code=right.get('code'))
    out['sleep'] = [x for x in sides if out['seats'].get(x) == 'sleep']
    to = right.get('to')
    if right.get('frozen') or to not in sides + ['public']:
        return dict(out, to='user' if to != 'sync' else 'sync', game='paused' if to != 'sync' else 'running')
    out.update(to=to, game='running', dispatch=True)
    if to == 'public':
        out.update(public=right.get('public'), seats={x: 'act' for x in sides}, sleep=[])
    else:
        out['holder'] = _holder(right, cp.get('seats'))
    return out


def _halt(root):
    """终止记录（termination.resume_point）。模块读不了时不猜：按无终止记录处理并不影响 /  的核对。"""
    try:
        from roles import termination
    except ImportError:
        return None
    v = termination.resume_point(root)
    if not v.get('halt'):
        return None
    rec = v.get('record') or {}
    return dict(reason='已有生效的终止记录（{}）：不派发游戏动作'.format(rec.get('reason') or rec.get('outcome')),
                outcome=rec.get('outcome'), resume_by=v.get('resume_by'), event_id=v.get('event_id'))


# 席位端口 -------------------------------------------------------------------
class SeatPort(object):
    """协调者这一侧对一个分方会话的操作（协议）。side、caller（宿主按登记签发的 kind=seat 身份）必填。

    confirm(handoff)  该方会话读到交接后确认读点（Observer.confirm_read，会话号取登记）
    run(mode)         让该席跑到下一个停点，返回  run_seat 形状的结果（state、handoff{reason,to,detail}、instruction）。
                      mode：act（凭已确认读点行动）、catch_up（只补走已确认的公共结果或回到对方环节等待）、
                      resume（已收到待决答复，续接原链）
    open()            该席调度器当前打开的指令（只读），没有为 None
    deliver(receipt)  把公共入口的回执交还该席原指令（不再自动跑下一步）
    decide(question)  该方会话对一项待决作出的选择（只在本方是待决者时调用）；返回选项 ID。抛 Undecided 表示没有得到可用的选择
    answer(question, decision, source)  把待决者的选择交给本席原 WAIT（source 是待决者的 caller）"""
    side = None
    caller = None

    def confirm(self, handoff):
        raise NotImplementedError

    def run(self, mode):
        raise NotImplementedError

    def open(self):
        raise NotImplementedError

    def deliver(self, receipt):
        raise NotImplementedError

    def decide(self, question):
        raise NotImplementedError

    def answer(self, question, decision, source):
        raise NotImplementedError


class LoopSeat(SeatPort):
    """接 ：用 roles.player.open_seat 打开的 PlayerLoop（观察者席位）驱动一方。

    decide：给出时由它回答待决。省略时经 workers 把问题发给该方会话、收回选项（ask_session），workers 省略时由 Dispatcher 填上。
    asked 是最近一次经会话提问的经过。"""

    def __init__(self, project, caller, loop, decide=None, budget=None, max_requests=16, workers=None):
        self.root = Path(project).resolve()
        self.caller, self.side, self.loop = dict(caller), caller['side'], loop
        self._decide, self.budget, self.max_requests = decide, budget, max_requests
        self.workers, self.asked = workers, None

    def confirm(self, handoff):
        from roles.observer import Observer
        return Observer(self.root).confirm_read(self.side, handoff['read_point'], self.caller['session_id'])

    def run(self, mode):
        from roles import player
        cb = dict(loop=self.loop, max_requests=self.max_requests)
        if self.budget is not None:
            cb['budget'] = self.budget
        return player.run_seat(self.root, self.caller, None, cb)

    def open(self):
        self.loop.rt.sch.load()
        return copy.deepcopy(self.loop.rt.sch.s.get('open'))

    def deliver(self, receipt):
        return self.loop.rt.submit(copy.deepcopy(receipt), run=False)

    def decide(self, question):
        self.asked = None
        if self._decide is not None:
            return self._decide(copy.deepcopy(question))
        if self.workers is None:
            _undecided('no_session_host', '{} 的端口没有会话宿主，待决问题发不到该方会话'.format(self.side))
        self.asked = dict(attempts=0, message_id=None, rejected=[])
        return ask_session(self.root, self.workers, self.side, self.caller, copy.deepcopy(question), self.asked)

    def answer(self, question, decision, source):
        from roles import player
        ins = self.open() or {}
        if ins.get('id') != question.get('id'):
            _refuse('pending_mismatch', '{} 打开的已不是这项待决'.format(self.side))
        ticket = self.loop._ticket(ins)
        return player.reply(self.root, self.caller, self.loop, ticket, dict(decision=decision), dict(source))


# 把待决问题发给该方会话 -----------------------------------------------------------
DECISION = 'ocs.play.decision_request/1'
ASK_LIMIT = 3                       # 同一待决、同一读点、同一会话最多问几次


class Undecided(RoleError):
    """该方会话没有给出可用的选择。code 见 roles/REASONS.md。"""


def _undecided(code, why, problems=None):
    raise Undecided(why, code, problems or [why])


def _option_ids(options):
    return [x.get('id') if isinstance(x, dict) else x for x in options or []]


def _reply_error(body, sid, q, seq):
    """该方会话的答复错在哪里：(码, 说明)，合格返回 None。"""
    if not isinstance(body, dict):
        return 'bad_decision', '答复不是一个 JSON 对象'
    if body.get('session_id') != sid:
        return 'wrong_session', '答复写的不是本会话，旧会话和另一方会话的答复不收'
    if body.get('question_id') != q['id']:
        return 'wrong_question', '答复的不是这一题'
    if type(body.get('read_point')) is not int or body['read_point'] != seq:
        return 'wrong_read_point', '答复所依据的读点不是提问时的读点'
    d = body.get('decision')
    if type(d) not in (str, int) or not any(type(d) == type(x) and d == x for x in _option_ids(q['options'])):
        return 'illegal_option', '答复不在合法选项之内'
    return None


def ask_session(project, workers, side, caller, question, log=None):
    """经 Workers.send 把一项待决发给 side 的现行会话，经 Workers.receive 收回选项编号。

    问题先过模型投影，会话只看到本方可见的内容；选项因此有缺的不问（options_withheld）。答复逐项核对会话、题号、读点和选项，
    不合格的写明原因重问，共 ASK_LIMIT 次。消息编号由会话、题号、读点和第几次决定，中断后重做拿回原答复，不另问。
    会话还没有答复抛 decision_waiting，之后再调即续上。log 记下问了几次、各次为何不收。"""
    from roles import entry
    from roles.workers import digest
    log = {} if log is None else log
    sid = caller['session_id']

    def point():
        cp = common_board.current_point(project, caller.get('branch') or 'main')
        p = cp.get('point') or {}
        return (p.get('event_seq'), p.get('snapshot')) if cp['status'] == 'ok' else None
    at = point()
    if at is None:
        _undecided('stale_point', '共同盘面此刻没有可用的读点，先补同步')
    try:
        q = entry.for_model(question, project, side)
    except RoleError as e:
        _undecided(e.code, str(e))
    ids = _option_ids(question.get('options'))
    if not ids or _option_ids(q.get('options')) != ids:
        _undecided('options_withheld', '选项里有 {} 不可见的内容，不能完整交给该方会话'.format(side), q.get('withheld'))
    q.pop('withheld', None)
    log.update(attempts=0, rejected=[])
    for n in range(1, ASK_LIMIT + 1):
        mid = 'decide-{}'.format(digest([sid, q, at, n])[:24])
        body = dict(q, schema=DECISION, kind='decision_request', reply_required=True, session_id=sid, question_id=q['id'],
                    read_point=at[0], attempt=n, rejected=log['rejected'][-1:],
                    reply_format=dict(session_id=sid, question_id=q['id'], read_point=at[0], decision='选项编号'))
        log.update(attempts=n, message_id=mid)
        try:
            sent = workers.send(side, body, message_id=mid)
            mine, got = [], sent['session_id'] == sid
            while got and not mine:                       # 别的消息的迟到答复不收，也不算这一题答错，接着等
                got = workers.receive(side)
                mine = [m for m in got if isinstance(m['body'], dict) and m['body'].get('reply_to') == mid]
        except RoleError as e:
            _undecided(e.code, str(e))
        if sent['session_id'] != sid:
            _undecided('stale_session', '{} 的会话已经换过，端口还是旧会话的：用 replace_seat 换端口'.format(side))
        if not mine:
            _undecided('decision_waiting', '{} 的会话还没有答复待决 {}，答复之后再派发即续上，不会重问'.format(side, q['id']))
        m = mine[-1]['body']
        if point() != at:
            _undecided('stale_point', '等候答复期间共同盘面已变，这份答复作废，按新读点另问')
        bad = ('wrong_session', '答复来自别的会话') if m.get('session_id') != sid else _reply_error(m.get('body'), sid, q, at[0])
        if bad is None:
            return m['body']['decision']
        log['rejected'].append(dict(attempt=n, code=bad[0], reason=bad[1]))
    _undecided('decision_rejected', '{} 的会话对待决 {} 连续 {} 次没有给出合格的选择'.format(side, q['id'], ASK_LIMIT),
               ['{code}：{reason}'.format(**x) for x in log['rejected']])


# 协调者的派发循环 --------------------------------------------------------------
class Dispatcher(object):
    """一局观察者对局的派发循环。

    workers：roles.workers.Workers（投递交接）；seats：{阵营: SeatPort}；caller：协调者 caller（缺省按登记签发）；
    execute / verify：注入的正式执行器与回执核验（commit.gate_hooks 的 execute、verify，或测试替身）；不给 execute 时按本局
    登记的执行账每席各开一个写入入口（同一本账），用完 close()；没有登记或打不开，正式指令停下交用户（executor_missing）；
    guard：提交时的权限核对（缺省  access.guard）；rows：时序表（缺省取会话绑定的）；
    stop(route) → None 或 {reason, ...}：额外的派发前核对（ before_dispatch / after_event 已内置，这里是宿主附加的）。

    （均可省）：send / lookup 报告交付通道（reporting.deliver；不给时报告只保存，之后 redeliver）；
    recover_fn(commit, exited) 原执行入口的 RECOVER（commit.gate_hooks 的 recover；不给时回执不明交用户）；
    victory：None（宿主未接快速胜利，不核）/ 'package'（入场时 victory_spec_from_package 编一次）/ 已编好的资料；
    facts(point) → 判胜事实（形状同 Settlement.observe，独立读盘，不能来自模型）；clock() → 带时区的现实时间；
    token：玩家口令（规则终局正式归档时 session 需要）；archive：注入的正式归档（缺省 termination.formal_archive）；
    stall：互等 / 空转判定的步数。"""

    def __init__(self, project, workers, seats, execute=None, verify=None, caller=None, branch='main', guard=None,
                 rows=None, stop=None, send=None, lookup=None, recover_fn=None, victory=None, facts=None, clock=None,
                 token=None, archive=None, stall=STALL_LIMIT):
        self.root = Path(project).resolve()
        self.workers, self.seats = workers, dict(seats)
        for port in self.seats.values():
            self._lend(port)
        self.execute, self.verify, self.guard, self.rows, self.stop = execute, verify, guard, rows, stop
        self.branch = branch
        self.send, self.lookup, self.recover_fn, self.victory, self.facts = send, lookup, recover_fn, victory, facts
        self.clock, self.token, self.archive, self.stall = clock or utc_now, token, archive, stall
        play = state.read_state(self.root)
        self.sides = list(play['sides'])
        if set(self.seats) != set(self.sides):
            _refuse('bad_seats', '席位端口须覆盖本局双方：' + '、'.join(self.sides))
        for side, port in self.seats.items():
            c = port.caller or {}
            if c.get('kind') != 'seat' or c.get('side') != side:
                _refuse('bad_seats', '{} 的端口须带宿主签发的 kind=seat、side={} 的 caller'.format(side, side))
        self.caller = dict(caller) if caller else access.issue(self.root, _sid(play['sessions']['coordinator']),
                                                                branch)
        self.gates, self.no_gate = {}, None
        if execute is None:
            self._registered()
        self.log = []
        # 暂时拒收（或回执不明）、留待重提的席位指令 {阵营: {id, code, at}}（不交回席位调度器）；持久化在
        # play['dispatch']['held']，进程重启后照样按原请求号重提
        self.held = dict(self._record(play).get('held') or {})
        self._booted, self._idle, self._head = False, 0, None

    def _registered(self):
        """缺省写入入口：每席各开一个 Gate（授权范围是本席），共用本局登记的执行账；按提交的席位选用。"""
        from roles import entry
        hooks = {}
        for side in self.sides:
            gate, why = entry.registered_gate(self.root, side, self.branch)
            if gate is None:
                self.close()
                self.no_gate = why
                return
            self.gates[side] = gate
            hooks[side] = commit.gate_hooks(gate)
        self.execute = lambda ins: hooks[ins['seat']]['execute'](ins)
        self.verify = self.verify or (lambda ins, r, start: hooks[ins['seat']]['verify'](ins, r, start))
        self.recover_fn = self.recover_fn or (lambda c, exited: hooks[c['seat']]['recover'](c, exited))

    def close(self):
        """关掉派发器自己打开的写入入口。注入的不动。"""
        for gate in self.gates.values():
            gate.close()
        self.gates = {}

    def _lend(self, port):
        """没有自带会话宿主的 LoopSeat 用派发器的，待决问题才发得到该方会话。"""
        if isinstance(port, LoopSeat) and port.workers is None:
            port.workers = self.workers

    # 启动授权与整局暂停 ------------------------------------------------------
    def _write(self, what, fn):
        from roles.observer import Observer
        o = Observer(self.root)
        return o._commit('dispatch-' + what, lambda play: {DISPATCH_KEY: fn(dict(play.get(DISPATCH_KEY) or {}),
                                                                             play)})

    @staticmethod
    def _record(play):
        """本代次的派发记录（上一代次的不算）。"""
        d = play.get(DISPATCH_KEY) or {}
        return d if d.get('epoch') == play.get('epoch') else {}

    def started(self, play=None):
        d = (play or state.read_state(self.root)).get(DISPATCH_KEY) or {}
        p = play or state.read_state(self.root)
        return bool(d.get('started')) and d.get('epoch') == p['epoch']

    def start(self, by='user', grant=None, until=None):
        """记下玩家的启动授权（一局一次，同代次重复调用不重记）。之后 run() 自动派发，普通交权不再问玩家。
        by 须为 user：协调者不能自己授权开局。同时入场编停点记录（until 缺省取 play.until，再缺省为默认停点：
        当前游戏回合结束），已有本代次的记录时原样沿用（恢复同一次运行不重新起算）。"""
        access.guard(self.root, self.caller, 'dispatch')
        if by != 'user':
            _refuse('not_authorized', '启动派发须由玩家授权（by=user）')

        def fn(d, play):
            if d.get('started') and d.get('epoch') == play['epoch']:
                return d
            base = d if d.get('epoch') == play['epoch'] else {}
            return dict(base, started=state._now(), by=by, grant=grant, epoch=play['epoch'], paused=None)
        self._write('start', fn)
        self.begin(until)
        return state.read_state(self.root)[DISPATCH_KEY]

    def pause(self, reason, by='user'):
        """整局暂停（与席位休眠、终止分开）：之后不派发，直到 resume。"""
        access.guard(self.root, self.caller, 'dispatch')
        return self._write('pause', lambda d, play: dict(d, paused=dict(reason=reason, by=by, at=state._now())))[
            DISPATCH_KEY]

    def resume(self, by='user'):
        access.guard(self.root, self.caller, 'dispatch')
        return self._write('resume', lambda d, play: dict(d, paused=None, resumed=dict(by=by, at=state._now())))[
            DISPATCH_KEY]

    # 在途 --------------------------------------------------------------
    def inflight(self):
        """未了结的正式执行： 提交账里的（commit.inflight），另补席位调度库里已打开、还没进 submit_once 的
        ADVANCE / EXECUTE（source='seat'），以及本循环暂扣待重提的（held）。给  evidence.inflight。"""
        out = commit.inflight(self.root, self.branch)
        led = commit.read_ledger(self.root, self.branch)
        known = {c['request_id'] for c in led['commits'] if c['status'] != 'busy'}
        for side in self.sides:
            ins = self.seats[side].open() or {}
            if ins.get('kind') not in FORMAL:
                continue
            rid = '{}/{}'.format(side, ins.get('id'))
            if rid in known:
                continue
            out.append(dict(id=str(ins.get('id')), kind=ins['kind'], side=side, request_id=rid, status='issued',
                            frozen=False, source='seat', held=(self.held.get(side) or {}).get('code')))
        return out

    # 一步 ---------------------------------------------------------------
    def _note(self, rec):
        rec = dict(rec, at=state._now())
        self.log = (self.log + [rec])[-KEEP_LOG:]
        return rec

    def _gate(self):
        access.guard(self.root, self.caller, 'dispatch')
        play = state.read_state(self.root)
        st = self.workers.status()
        if not st['ready']:
            bad = {w: x['state'] for w, x in st['places'].items() if x['state'] != 'ready'}
            lost = sorted(w for w, x in bad.items() if x in ('lost', 'cancelled'))
            if lost and len(lost) == len(bad):
                return dict(kind='recover', game='paused', code='seat_lost', places=bad, sides=lost,
                            reason='{} 的会话失联：经 replace_seat 只换该处会话（另一席不动），之后只重投未完成的请求'
                            .format('、'.join(lost)))
            return dict(kind='user', game='paused', code='sessions_not_ready', places=bad,
                        reason='会话未全部就绪（{}）：先由宿主补建或恢复'.format(bad))
        if not hosted(play):
            return dict(kind='user', game='paused', code='unverified',
                        reason='有会话不是宿主创建并核验的：不能派发')
        if not self.started(play):
            return dict(kind='user', game='paused', code='not_started', reason='尚未获得玩家的启动授权')
        paused = (play.get(DISPATCH_KEY) or {}).get('paused')
        if paused:
            return dict(kind='paused', game='paused', code='paused', reason='整局已暂停：' + str(paused.get('reason')))
        return None

    def step(self):
        """推进一步：恢复 → 停点 → 同步 → 有权方（待决优先）→ 当前行动方或公共事务。返回本步记录：
        kind 取 act、public、answer、sync、catch_up、held、recover、user、paused、halted；game、seats 见模块说明。"""
        g = self._gate()
        if g:
            return self._note(g)
        if not self._booted:
            self.boot()
        r = route(self.root, self.branch, self.rows)
        if r['to'] == 'recover':
            return self._note(self._recover_step(r))
        if r['game'] == 'halted':
            rec = dict(kind='halted', game='halted', code=r['code'], reason=r['reason'],
                       termination=r.get('termination'))
            rec['notices'] = self._resend_notices()
            return self._note(rec)

        cp = common_board.current_point(self.root, self.branch)
        if cp['status'] == 'ok':
            stop = self._post_events(cp['point']) or self._before(cp['point'], self._next_ins(r))
            if stop:
                return self._note(stop)
            self._reports()
        if self.stop is not None:
            d = self.stop(copy.deepcopy(r))
            if d:
                return self._note(dict(kind='halted', game='halted', code='stop', reason=d.get('reason'),
                                       decision=copy.deepcopy(d)))
        rec = self._dispatch(r)
        return self._wrap_up(rec)

    def _dispatch(self, r):
        """route 之后的派发。"""
        if r['to'] == 'sync':
            return self._settle()
        if not r['dispatch']:
            return self._note(dict(kind='user', game=r['game'], code=r['code'], reason=r['reason'],
                                   clock=r['clock']))
        held = self._retry_held()
        if held:
            return held
        if r['to'] == 'public':
            return self._public(r)
        if r['holder']:
            return self._answer(r['to'], r['holder'], r)
        return self._act(r['to'], r)

    def run(self, max_steps=200, until=None):
        """连续派发，直到交用户、整局暂停、终止或 until(本步记录) 为真。返回 dict(stopped, last, steps)。"""
        steps = []
        for _ in range(max_steps):
            rec = self.step()
            steps.append(rec)
            if rec['kind'] in TERMINAL or until is not None and until(rec):
                return dict(stopped=rec['kind'], last=rec, steps=steps)
        return dict(stopped='max_steps', last=steps[-1] if steps else None, steps=steps)

    # 有权方 ---------------------------------------------------------------
    def _ticket(self, side):
        """该方当前会话没有仍有效的已确认读点时，经宿主投递一张新交接并由该方会话确认。返回票据号。"""
        from roles.observer import Observer
        o = Observer(self.root)
        if not o.read_ok(side)['ok']:
            h = self.workers.handoff(side)
            self.seats[side].confirm(h)
        return o.read_ok(side)['ticket']

    def _right(self, side, kind='act'):
        from roles.observer import Observer
        prev = commit.read_ledger(self.root, self.branch).get('right')
        return Observer(self.root).right_for(side, kind, previous=prev)

    def _act(self, side, r):
        ticket = self._ticket(side)
        try:
            self._right(side)
        except RoleError as e:
            return self._note(dict(kind='user', game='paused', code=e.code, side=side, reason=str(e)))
        res = self.seats[side].run('resume' if r.get('resumed') else 'act')
        rec = self._after(side, res)
        return self._note(dict(rec, step='act', side=side, ticket=ticket, resumed=r.get('resumed'),
                               clock=r['clock'], seats=r['seats']))

    def _public(self, r):
        """公共事务：唤醒在该节点的每一席，各自把自己调度器发出的公共指令经唯一入口提交（同键只执行一次）。
        先给在场各席都发完交接再逐席跑：前一席跑的时候可能刚清点出先手，双方时点一时不同，再发交接会被拒。"""
        head = common_board.read_index(self.root, self.branch)['events'][-1]
        woke, outs = [], []
        for side in self.sides:
            v = self._seat_view(side)
            if not common_board.same_moment(v.get('clock'), head['clock']):
                continue
            self._ticket(side)
            woke.append(side)
        for side in woke:
            outs.append((side, self.seats[side].run('act')))
        recs = [dict(self._after(side, res), side=side) for side, res in outs]
        rec = dict(kind='public', game='running', public=r['public'], woke=woke, results=recs,
                   clock=r['clock'], seats=r['seats'], handler=None)
        stop = _worst(recs)
        if stop:
            rec.update(kind=stop['kind'], game=stop['game'], code=stop.get('code'), reason=stop.get('reason'))
        return self._note(rec)

    def _answer(self, decider, holder, r):
        """敌方临时待决：持有方挂起，待决者本人的会话作选择，答复交回持有方原 WAIT，持有方按待决者的行动权落实。"""
        ins = self.seats[holder].open() or {}
        pend = ins.get('pending') or {}
        if ins.get('kind') != 'WAIT' or ins.get('to') != decider or pend.get('actor') != decider:
            return self._note(dict(kind='user', game='paused', code='pending_mismatch', side=decider, holder=holder,
                                   reason='{} 记着 {} 的待决，但本席打开的不是对应的 WAIT'.format(holder, decider)))
        ticket = self._ticket(decider)
        try:
            self._right(decider, kind='choice')
        except RoleError as e:
            return self._note(dict(kind='user', game='paused', code=e.code, side=decider, reason=str(e)))
        q = dict(id=ins['id'], actor=decider, choice=pend.get('choice'), options=copy.deepcopy(pend.get('options')),
                 clock=copy.deepcopy(ins.get('clock')), holder=holder)
        try:
            decision = self.seats[decider].decide(q)
        except Undecided as e:
            kind, game = dict(decision_waiting=('paused', 'paused'), stale_point=('again', 'running'),
                              lost=('recover', 'paused')).get(e.code, ('user', 'paused'))
            return self._note(dict(kind=kind, game=game, code='seat_lost' if e.code == 'lost' else e.code, side=decider, holder=holder,
                                   question=q['id'], reason=str(e), asked=copy.deepcopy(getattr(self.seats[decider], 'asked', None))))
        asked = copy.deepcopy(getattr(self.seats[decider], 'asked', None))
        self.seats[holder].answer(q, decision, self.seats[decider].caller)
        res = self.seats[holder].run('resume')
        rec = self._after(holder, res)
        return self._note(dict(rec, step='answer', side=decider, holder=holder, ticket=ticket, question=q['id'],
                               asked=asked, choice=q['choice'], clock=r['clock'], seats=dict(r['seats'], **{holder: 'resume'})))

    # 席位停下之后 -----------------------------------------------------------
    def _after(self, side, res):
        h = res.get('handoff') or {}
        reason = h.get('reason')
        ins = self.seats[side].open() or {}
        if ins.get('kind') in FORMAL and reason in ('public', 'own_decision', 'blocked') \
                and ins.get('id') == res.get('instruction', ins.get('id')):
            return self._submit(side, ins)
        if reason == 'other_player':
            return dict(kind='sleep', game='running', side=side, waits=ins.get('to'), choice=ins.get('choice'))
        if reason in ('budget', 'recovery') and h.get('to') == 'seat':
            return dict(kind='again', game='running', side=side, reason=h.get('text'))
        if reason in HALT_REASONS or h.get('detail') == SETTLED:

            reason = reason if reason in HALT_REASONS else 'stop'
            return dict(kind='halted', game='halted', side=side, reason=h.get('text') or reason,
                        detail=h.get('detail'), code=reason)
        if reason == 'pause':
            return dict(kind='paused', game='paused', side=side, reason=h.get('text'), code='seat_paused')
        if reason == 'recovery':
            return dict(kind='recover', game='paused', side=side, reason=h.get('text'), code='seat_recovery')
        return dict(kind='user', game='paused', side=side, code=h.get('detail') or reason or res.get('state'),
                    reason=h.get('text') or '席位停在无法自动处理的地方', instruction=res.get('instruction'))

    def _submit(self, side, ins):
        """把该席自己打开的正式指令经 commit.submit_once 提交。暂时拒收不交回席位（免得调度器累计重试冻结），
        留待补同步后重提；非暂时拒收交用户；有结果（确认、拒绝、不明）才交回原指令，确认后补同步。"""
        port = self.seats[side]
        cur = port.open() or {}
        if cur.get('id') != ins.get('id') or cur != ins:
            _refuse('not_seat_instruction', '只提交 {} 调度器自己打开的指令'.format(side))
        idx = common_board.read_index(self.root, self.branch)
        if idx is None:
            common_board.current_point(self.root, self.branch)
            idx = common_board.read_index(self.root, self.branch)
        point = dict(game_id=self.root.name, branch=self.branch, snapshot=ins.get('snapshot'),
                     clock=copy.deepcopy(ins.get('clock')), event_seq=idx['events'][-1]['event_seq'],
                     seal=idx.get('seal'))

        cp = common_board.current_point(self.root, self.branch)
        if cp['status'] == 'ok' and (self.held.get(side) or {}).get('code') != 'unclear_receipt':
            stop = self._before(cp['point'], ins)
            if stop:
                return dict(stop, side=side, instruction=ins['id'])
        if self.execute is None:
            return dict(kind='user', game='paused', side=side, instruction=ins['id'], code='executor_missing',
                        reason='没有正式写入入口：' + str(self.no_gate))
        from roles import director
        try:
            with director.loop_claim(self.root, side, self.branch, ins) as why:   # 该席的局部请求正在办或还没了结的，不抢
                if why and why[0] == 'mutex_busy':
                    raise RoleError(why[1], why[0])
                if why:
                    return dict(kind='user', game='paused', side=side, instruction=ins['id'], code=why[0], reason=why[1])
                out = commit.submit_once(self.root, port.caller, point, dict(ins, seat=side), self.execute, self.verify,
                                         self.guard, self.rows)
        except RoleError as e:
            if e.code in commit.TRANSIENT + ('mutex_busy',):
                self._hold(side, dict(id=ins['id'], code=e.code, at=state._now()))
                return dict(kind='held', game='running', side=side, instruction=ins['id'], code=e.code,
                            reason='暂时不受理（{}）：补同步或在途了结后重提，不交回席位'.format(e.code))
            return dict(kind='user', game='paused', side=side, instruction=ins['id'], code=e.code,
                        reason='提交未受理（{}）：{}'.format(e.code, e))
        if out['status'] == 'unclear':
            # 回执不明：不把不明回执交回席位（席位会冻结批次、各自重试），原指令留着；经 commit.recover 核清后
            # 再把确定的回执交回同一条指令（recover_commit）。暂扣记录持久化，重启后照样知道这条在等核清。
            self._hold(side, dict(id=ins['id'], code='unclear_receipt', commit_id=out['commit_id'], at=state._now()))
            return dict(kind='recover', game='paused', side=side, instruction=ins['id'], commit_id=out['commit_id'],
                        status='unclear', executed=out['executed'], code='unclear_receipt',
                        reason='提交 {} 回执不明：先 RECOVER 核清，不重发、不交回席位'.format(out['commit_id']))
        self._unhold(side)
        receipt = dict(out.get('receipt') or dict(status='unclear', why=out.get('why')))
        port.deliver(_seat_receipt(receipt))
        rec = dict(kind='commit', game='running', side=side, instruction=ins['id'], commit_id=out['commit_id'],
                   status=out['status'], executed=out['executed'], duplicate=out['duplicate'], key=out.get('key'))
        if out['status'] == 'confirmed':
            rec['sync'] = self._sync(out['commit_id'] if out['executed'] else None)
        return rec

    def _retry_held(self):
        """有暂扣的席位指令时先重提（同一条指令、同一请求号）。仍暂时拒收就留着，交下一步。"""
        for side in list(self.held):
            ins = self.seats[side].open() or {}
            if ins.get('id') != self.held[side]['id'] or ins.get('kind') not in FORMAL:
                self._unhold(side)
                continue
            rec = self._submit(side, ins)
            return self._note(dict(rec, step='retry_held'))
        return None

    # 同步 ---------------------------------------------------------------
    def _seat_view(self, side):
        ws, _ = common_board.modules()
        return common_board.seat_view(self.root, ws.load(self.root), side, self.branch)

    def _return_segments(self):
        """停在对方环节（WAIT segment）而共同盘面已走过该环节的席位：把  sync.segment_reply（已按视角过滤的
        “对方交回”）经该席自己的 Runtime 交回原 WAIT（不绕过 Runtime 直接写调度库，Runtime 的停滞计数随之归零）。
        返回交回过的阵营。"""
        done = []
        for side in self.sides:
            ins = self.seats[side].open() or {}
            if ins.get('kind') != 'WAIT' or ins.get('choice') != 'segment':
                continue
            body = sync.segment_reply(self.root, side, self.branch)
            if body:
                self.seats[side].deliver(body)
                done.append(side)
        return done

    def _sync(self, commit_id=None):
        self._return_segments()
        out = sync.sync(self.root, commit_id, branch=self.branch)
        return dict(status=out['status'], sides={s: (x.get('seat') or {}).get('state') for s, x in out['sides'].items()})

    def _settle(self):
        """共同盘面待补同步：先 sync；补不齐的席位按原因处理——等交回的由它自己的调度器补走（catch_up，不发交接），
        在办正式指令的按原指令重提（同键拿原回执），其余在办的等它办完。"""
        first = self._sync()
        if first['status'] == 'ok':
            return self._note(dict(kind='sync', game='running', sync=first))
        recs = []
        for side, why in sorted(first['sides'].items()):
            if why == 'await_seat':
                res = self.seats[side].run('catch_up')
                recs.append(dict(self._after(side, res), side=side, mode='catch_up'))
            elif why == 'busy':
                ins = self.seats[side].open() or {}
                if ins.get('kind') in FORMAL:
                    recs.append(dict(self._submit(side, ins), side=side, mode='busy'))
                else:
                    recs.append(dict(kind='wait', side=side, reason='{} 在办 {}，等它办完'.format(side, ins.get('kind'))))
        again = self._sync()
        kind = 'catch_up' if recs else 'sync'
        game = 'running' if again['status'] == 'ok' or recs else 'paused'
        rec = dict(kind=kind if again['status'] == 'ok' or recs else 'user', game=game, sync=again, first=first,
                   results=recs)
        if rec['kind'] == 'user':
            rec.update(code='sync_partial', reason='补同步未完成：{}'.format(again['sides']))
        stop = _worst(recs)
        if stop:
            rec.update(kind=stop['kind'], game=stop['game'], code=stop.get('code'), reason=stop.get('reason'))
        return self._note(rec)


    def _put_run(self, fn):
        """改本代次派发记录里的运行记录（play['dispatch']['run']）：fn(run 副本, play) → 新的 run。返回新的 run。"""
        def write(d, play):
            mine = d.get('epoch') == play['epoch']
            base = d if mine else dict(epoch=play['epoch'])
            return dict(base, run=fn(dict((d.get('run') or {}) if mine else {}), play))
        return self._write('run', write)[DISPATCH_KEY]['run']

    def _run(self, play=None):
        return dict(self._record(play or state.read_state(self.root)).get('run') or {})

    def _hold(self, side, rec):
        self.held[side] = dict(rec)
        self._write('held', lambda d, play: dict(d, held=dict(d.get('held') or {}, **{side: dict(rec)})))

    def _unhold(self, side):
        if side not in self.held:
            return
        self.held.pop(side, None)

        def fn(d, play):
            h = dict(d.get('held') or {})
            h.pop(side, None)
            return dict(d, held=h)
        self._write('unheld', fn)

    def _last_sop(self):
        rows = self.rows if self.rows is not None else common_board.modules()[0].sop_rows(
            common_board.modules()[0].load(self.root), self.root)
        return max(int(r['sop']) for r in rows)

    def start_point(self):
        """compile_limit / resume_run 的 start：共同盘面读点的时点与事件序号、双席已结算回合（交集）、带时区的现实时间、
        剧本末回合（只在接了快速胜利资料时有）。共同盘面不可用时拒绝，不拿席位自报的时点起算。"""
        play = state.read_state(self.root)
        cp = common_board.current_point(self.root, self.branch)
        if cp['status'] == 'sync' and cp['point'].get('event_seq') is None:
            self._sync()             # 席位的已确认结果（如只多知道先手）还没登入：补登后读点才有事件序号可起算
            cp = common_board.current_point(self.root, self.branch)
        pt = cp.get('point')
        if not isinstance(pt, dict):
            _refuse('board_blocked', '共同盘面没有可用读点：不能起算停点')
        spec = self._run(play).get('victory') or {}
        c = pt['clock']
        return dict(clock=dict(turn=c['turn'], sop=c['sop'], first=c.get('first')), event_seq=pt['event_seq'],
                    settled=common_settled(seat_facts(self.root, self.sides, self.branch)), at=self.clock(),
                    last_turn=spec.get('last_turn'))

    def _victory_spec(self, play):
        from roles import termination
        v = self.victory
        if v is None:
            return None, '宿主未接快速胜利（victory=None）：回合中途不核快速胜利，回合结算判胜仍由 SETTLE 计分器负责（需核对）'
        if v == 'package':
            from roles import entry
            return termination.victory_spec_from_package(entry.Package.open(self.root, play['startup']['seal'])), None
        return termination.check_spec(copy.deepcopy(v)), None

    def begin(self, request=None):
        """入场编停点记录（一个代次一次）：request 缺省取 play.until（旧 until 语义不变），再缺省为默认停点。
        已有记录时原样返回（同一次运行恢复，不重新起算）。快速胜利资料（victory）同时编一次并保存。返回运行记录。"""
        from roles import limits
        play = state.read_state(self.root)
        run = self._run(play)
        if run.get('limit'):
            return run
        req = request if request is not None else play.get('until')
        spec, note = self._victory_spec(play)
        start = self.start_point()
        if spec:
            start['last_turn'] = spec.get('last_turn')
        try:
            lim = limits.compile_limit(copy.deepcopy(req), start)
        except limits.LimitError as e:
            _refuse(e.code, '期限请求不合法：' + str(e))
        return self._put_run(lambda run, p: run if run.get('limit') else dict(
            limit=lim, request=copy.deepcopy(req), victory=spec, victory_note=note, victory_result=None,
            checked=start['event_seq'], stop_request=None, at=state._now()))

    def limit(self):
        """本次运行的停点记录（核过未被改动）。还没有时按 begin 现编并存下。"""
        from roles import limits
        run = self._run()
        if not run.get('limit'):
            run = self.begin()
        return limits.check(run['limit'])

    def settle_report(self, turn):
        """现行期限在 turn 结算后是否续行（termination.settle_flags）：只在期限明确覆盖下一回合时给 continue=True。
        只供查询或直接驱动 Scheduler 的调用方：并进 Runtime 的 SETTLE 处理器报回不起作用（Runtime 会剥掉 continue），
        接 Runtime 用 bind_settled。"""
        from roles import termination
        return termination.settle_flags(self.limit(), turn)['report']

    def bind_settled(self, runtimes=None):
        """把现行期限接到各席 Runtime 的结算后检查点（termination.bind_settled），指定多回合时中间回合不停。
        只按本局派发记录里的玩家授权续行，停止请求、整局暂停、终止记录生效时停。经 entry.seat_loop 打开的席位已自动
        登记，只在席位配了玩家口令（须带 self.token）或 Runtime 不经 seat_loop 打开时才须调；这两种情形重开 Runtime、
        replace_seat 之后须再接。runtimes：{阵营: Runtime}；省略时取各 LoopSeat 的 loop.rt。期限随 continue_run 更换时
        自动取新的。返回接上的阵营列表。"""
        from roles import termination
        if runtimes is None:
            runtimes = {s: p.loop.rt for s, p in self.seats.items() if getattr(p, 'loop', None) is not None}
        for side in sorted(runtimes):
            termination.bind_settled(runtimes[side], self.limit, self.root, self.token)
        return sorted(runtimes)

    def seat_stop(self):
        """席位调度器 stop 的取值（termination.seat_stop）：按回合的期限为 None（不设在末节点）。"""
        from roles import termination
        return termination.seat_stop(self.limit(), self._last_sop())

    def evidence(self, point):
        """的 evidence：settled 取双席交集，stopped 取各席调度器原文，inflight 只列已进提交账、可能已有效果的
        （席位已打开、还没提交的指令没有效果，不算在途，否则跨出停点的 ADVANCE 会被当成“核清在途”放行），reports 取
        reporting.counts 的 turn_reports，now 为带时区的现实时间；另按运行记录带 pause（玩家停止请求）、
        victory（{spec, facts} 或已判的 {spec, result}）、coordinator_end（宿主侧存的 accepted 判断）。"""
        from roles import reporting
        play = state.read_state(self.root)
        run = self._run(play)
        facts = seat_facts(self.root, self.sides, self.branch)
        ev = dict(settled=common_settled(facts),
                  stopped={s: f['stopped'] for s, f in facts.items() if f.get('stopped')},
                  inflight=[x for x in self.inflight() if x.get('source') != 'seat'], now=self.clock(),
                  reports=reporting.counts(self.root)['turn_reports'])
        if run.get('stop_request'):
            ev['pause'] = dict(by='player', reason=run['stop_request'].get('reason'))
        spec = run.get('victory')
        if spec:
            if run.get('victory_result'):
                ev['victory'] = dict(spec=spec, result=run['victory_result'])
            else:
                ev['victory'] = dict(spec=spec, facts=self.facts(copy.deepcopy(point)) if self.facts else None)
        ce = host_run(self.root, play, run).get('coordinator_end')
        if ce:
            ev['coordinator_end'] = ce
        return ev

    def _r7(self, stage, point, ins=None, event=None, ev=None):
        """(决策, None) 或 (None, 交用户的记录)：期限缺证据、资料不合时不猜，停下交用户。"""
        from roles import limits, termination
        try:
            lim = self.limit()
            ev = ev if ev is not None else self.evidence(point)
            if stage == 'before':
                d = termination.before_dispatch(lim, point, ins, ev)
            else:
                d = termination.after_event(lim, point, event, ev)
        except limits.LimitError as e:
            return None, dict(kind='user', game='paused', code=e.code, reason='停点核对未通过：' + str(e))
        v = d.get('victory') or {}
        if v.get('status') == 'decided' and not self._run().get('victory_result'):
            self._put_run(lambda run, p: dict(run, victory_result=v))      # 恢复时以 {spec, result} 交回，不重判
        return d, None

    def _next_ins(self, r):
        """before_dispatch 的 ins：将唤醒的席位当前打开的指令；没有（或公共事务）时用一条只表明“要派发”的指令。"""
        side = (r.get('holder') or r['to']) if r['to'] in self.sides else None
        ins = (self.seats[side].open() or {}) if side else {}
        if ins.get('kind'):
            return dict(ins)
        return dict(kind='DISPATCH', id=None, target=r['to'])

    def _before(self, point, ins):
        d, err = self._r7('before', point, ins=ins)
        if err:
            return err
        if d['dispatch']:
            return None
        if d['halt']:
            return self._conclude(d, point)
        return dict(kind='paused', game='paused', code=d['reason'], reason=d['text'], decision=_brief(d),
                    allow=list(d.get('allow') or []))

    def _post_events(self, point):
        """共同盘面上次核过之后的已确认事件（point 为双席同步后的现行读点）逐条过 termination.after_event；
        停下时 finalize。核过的事件序号记在运行记录（checked），重启后不重复核、不漏核。"""
        run = self._run()
        if not run.get('limit'):
            return None
        checked, head = run.get('checked'), point['event_seq']
        if checked is not None and head <= checked:
            return None
        kinds = {c['commit_id']: c['kind'] for c in commit.read_ledger(self.root, self.branch)['commits']}
        ev = self.evidence(point)
        out = None
        for e in common_board.confirmed_events(self.root, after=checked, through=head, branch=self.branch):
            event = dict(kind=kinds.get(e.get('commit')) or str(e.get('kind') or 'event').upper(), seq=e['seq'],
                         id=e['id'], confirmed=True)
            d, err = self._r7('after', point, event=event, ev=ev)
            if err:
                out = err
                break
            if not d['dispatch']:
                out = self._conclude(d, point) if d['halt'] else dict(
                    kind='paused', game='paused', code=d['reason'], reason=d['text'], decision=_brief(d))
                break
        self._put_run(lambda r_, p: dict(r_, checked=max(head, r_.get('checked') or 0)))
        return out

    def _reports(self):
        """按共同盘面已离开的清理边界建报告槽位并出待报的短报（出图、保存、交付）。报告环节出错不阻断派发，
        记在 self.report_log。"""
        try:
            got = report_due(self.root, self.branch, self.rows, self.send, self.lookup)
        except RoleError as e:
            got = dict(error=dict(code=e.code, reason=str(e)))
        if got.get('published') or got.get('error') or (got.get('restored') or {}).get('rejected'):
            self.report_log = (getattr(self, 'report_log', []) + [got])[-KEEP_LOG:]
        return got

    def _conclude(self, d, point):
        """拿到 halt=True 的决策：termination.finalize（终止记录 +  终止报告，同一时点与短报合并），把 finalize 给出的
        说明逐方发给席位会话并 ack_notice（协调者早停只发 seat_notice，不转发判断与分析），按 report_ids 交付报告，
        回收子任务。返回 kind=halted 的记录（draining / transient 时为 paused：先核清或等确认）。"""
        from roles import termination
        evs = [e for e in common_board.confirmed_events(self.root, branch=self.branch) if e.get('verified')]
        f = termination.finalize(self.root, self.limit(), d, point=dict(point), report=dict(events=evs, changes=[]),
                                 token=self.token, archive=self.archive, branch=self.branch)
        brief = _brief(d)
        if f['status'] in ('draining', 'transient'):
            return dict(kind='paused', game='paused', code=d['reason'], reason=d['text'], decision=brief,
                        termination=dict(status=f['status'], event_id=f['event_id']))
        notices = self._send_notices(f.get('notices'), f['event_id'])
        ids = sorted(set(((f.get('report') or {}).get('report_ids') or {}).values()))
        reports = [deliver_report(self.root, rid, self.send, self.lookup) for rid in ids]
        kids = self.workers.reclaim_all('推演已停（{}）：回收子任务'.format(d['reason']))
        disp = f.get('dispatch') or {}
        return dict(kind='halted', game='halted', code='stop', reason=d['text'], outcome=d['outcome'],
                    category=d['category'], decision=brief, notices=notices, reports=reports,
                    termination=dict(status=f['status'], event_id=f['event_id'], resume_by=disp.get('resume_by')),
                    reclaimed=[k['task_id'] for k in kids])

    def _send_notices(self, notices, eid):
        """终止说明逐方投递给该方现行会话（只有结论与续推点），送达后 termination.ack_notice；投不出去的留着，
        重启或换会话后再补（resume_point 只列未确认送达的）。"""
        from roles import termination
        out = []
        for n in notices or []:
            side = n['side']
            body = dict(schema=NOTICE, kind='termination_notice', event_id=eid, outcome=n.get('outcome'),
                        text=n.get('text'), resume_ref=copy.deepcopy(n.get('resume_ref')))
            try:
                got = self.workers.send(side, body, message_id='notice-{}-{}'.format(eid, side))
            except RoleError as e:
                out.append(dict(side=side, status='unsent', code=e.code, reason=str(e)))
                continue
            left = termination.ack_notice(self.root, eid, side, dict(message_id=got['id'], session_id=got['session_id'],
                                                                     delivery_id=got.get('delivery_id')))
            out.append(dict(side=side, status='sent', delivery_id=got.get('delivery_id'), left=left))
        return out

    def _resend_notices(self):
        from roles import termination
        rp = termination.resume_point(self.root)
        if not rp.get('halt') or not rp.get('notices'):
            return []
        return self._send_notices(rp['notices'], rp['event_id'])

    def boot(self):
        """进程重启（或新开实例）后的第一步：补发尚未送达的终止说明；补发未交付或交付状态不明的报告
        （reporting.redeliver：不明的先 lookup，查不清不重发）；暂扣指令已在构造时从磁盘载入，停点记录随运行记录
        原样沿用。返回补做的记录（另存 self.booted）。"""
        from roles import reporting
        self._booted = True
        out = dict(notices=self._resend_notices(), redelivered=[], held=copy.deepcopy(self.held))
        if self.send is not None:
            out['redelivered'] = reporting.redeliver(self.root, self.send, self.lookup, self.branch)
        self.booted = out
        return out

    def _wrap_up(self, rec):
        """派发一步之后（rec 已记入日志，原地补字段）：席位自己停下（STOP、终局）时也过  并 finalize；
        有新确认事件时立刻核 after_event；连续 stall 步没有新的已确认事件时判为互等 / 空转，停下交用户。"""
        if rec.get('kind') == 'halted' and not rec.get('termination'):
            cp = common_board.current_point(self.root, self.branch)
            if cp['status'] == 'ok':
                seat = dict(side=rec.get('side'), code=rec.get('code'), reason=rec.get('reason'))
                stop = self._post_events(cp['point']) or self._before(cp['point'], dict(kind='STOP', id=None,
                                                                                        reason=seat['reason']))
                if stop:
                    rec.update(stop, seat=seat)
                    return rec
        elif rec.get('kind') not in TERMINAL:
            cp = common_board.current_point(self.root, self.branch)
            if cp['status'] == 'ok':
                stop = self._post_events(cp['point'])
                if stop:
                    rec.update(stop, step_kind=rec.get('kind'))
                    return rec
        idx = common_board.read_index(self.root, self.branch)
        head = idx['events'][-1]['event_seq'] if idx else None
        if rec.get('kind') not in TERMINAL + ('halted',) and self._head is not None and head == self._head:
            self._idle += 1
        else:
            self._idle = 0
        self._head = head
        if self._idle >= self.stall:
            rec.update(kind='user', game='paused', code='stalled', idle=self._idle, step_kind=rec.get('kind'),
                       reason='连续 {} 步没有新的已确认事件（双方互等、暂扣重提不动或席位空转）：停下交用户，'
                              '不再空转'.format(self._idle))
            self._idle = 0
        return rec

    def _recover_step(self, r):
        base = dict(kind='recover', game='paused', code=r['code'], side=r.get('side'), commit_id=r.get('commit_id'),
                    reason=r['reason'])
        op = commit.status(self.root, self.branch).get('open') or {}
        if self.recover_fn is None:
            return dict(base, reason=base['reason'] + '；宿主未注入 recover_fn（原执行入口的 RECOVER）：交用户核清')
        if op.get('status') == 'inflight':
            return dict(base, reason=base['reason'] + '；提交在途中断：确认原执行进程已退出后调 recover_commit(exited=True)')
        return self.recover_commit()

    def recover_commit(self, exited=False):
        """核清未了结的提交（回执不明；或宿主确认原进程已退出的在途，exited=True）：commit.recover 经原执行入口的
        RECOVER 按原回执补账，不重做；有确定结论后把回执交回原席位的同一条指令（席位已离开那条指令时不交，
        记 seat_moved），确认后补同步。仍不明时停下交用户，不重发。"""
        access.guard(self.root, self.caller, 'dispatch')
        op = commit.status(self.root, self.branch).get('open')
        if op is None:
            return self._note(dict(kind='sync', game='running', reason='没有未了结的提交'))
        side, cid = op.get('seat'), op['commit_id']
        base = dict(side=side, commit_id=cid, instruction=(op.get('instruction') or {}).get('id'))
        if self.recover_fn is None:
            return self._note(dict(base, kind='recover', game='paused', code='no_recover',
                                   reason='宿主未注入 recover_fn：交用户核清'))
        port = self.seats.get(side)
        if port is None:
            return self._note(dict(base, kind='user', game='paused', code='unknown_seat',
                                   reason='提交 {} 不属于本局席位'.format(cid)))
        try:
            out = commit.recover(self.root, port.caller, self.recover_fn, self.verify, cid, exited, self.branch,
                                 self.guard)
        except RoleError as e:
            return self._note(dict(base, kind='recover', game='paused', code=e.code, reason=str(e)))
        rec = dict(base, kind='recovered', game='running', status=out['status'])
        if out['status'] not in commit.FINAL:
            return self._note(dict(rec, kind='recover', game='paused', code='unclear_receipt',
                                   reason='RECOVER 之后仍不明：交用户核对，不重发'))
        ins = port.open() or {}
        if ins.get('id') == base['instruction']:
            port.deliver(_seat_receipt(out.get('receipt') or {}))
            rec['delivered'] = True
        else:
            rec.update(delivered=False, seat_moved=ins.get('id'))
        self._unhold(side)
        if out['status'] == 'confirmed':
            rec['sync'] = self._sync(cid)
        return self._note(rec)

    def replace_seat(self, side, port=None, reason='会话失联'):
        """一席（或协调者，side='coordinator'）失联：宿主新建干净会话只替换这一处（Workers.recover：撤旧会话及其子任务，
        另一席不动），换上新会话的席位端口。之后只重投未完成的请求：交接票据随旧会话作废，新会话下一次行动前由
        _ticket 重新交接；暂扣的指令按原请求号重提（commit.submit_once 按 request_id 去重，已执行的拿原回执，不重复
        执行）；已停推演尚未送达的终止说明补发。port：新端口，或 fn(新 caller) → 端口。返回 {who, caller, held, notices}。"""
        caller = self.workers.recover(side, reason)
        self._idle = 0
        if side == COORD:
            self.caller = dict(caller)
            return dict(who=side, caller=caller, held=None, notices=[])
        if port is not None and not isinstance(port, SeatPort) and callable(port):
            port = port(dict(caller))
        c = getattr(port, 'caller', None) or {}
        if c.get('session_id') != caller['session_id'] or c.get('kind') != 'seat' or c.get('side') != side:
            _refuse('bad_seats', '{} 的新端口须带新会话的 caller（{}）'.format(side, caller['session_id']))
        self.seats[side] = port
        self._lend(port)
        notices = [n for n in self._resend_notices() if n['side'] == side]
        return dict(who=side, caller=caller, session_id=caller['session_id'], held=copy.deepcopy(self.held.get(side)),
                    notices=notices)

    def request_stop(self, reason, by='user'):
        """玩家的停止请求（与 pause 的整局暂停不同：走  player_pause，记终止记录、出终止报告，之后按原期限续）。
        by 须为 user：协调者的判断走 early_end。下一步派发前生效。返回运行记录。"""
        access.guard(self.root, self.caller, 'dispatch')
        if by != 'user':
            _refuse('not_authorized', '停止请求须由玩家提出（by=user）；协调者的提前终止判断走 early_end')
        self.limit()
        return self._put_run(lambda run, p: dict(run, stop_request=dict(by=by, reason=reason, at=state._now())))

    def early_end(self, assessment):
        """协调者有证据的提前终止判断（roles.entry.coordinator_end → termination.assess_early_end，caller 是本循环的
        协调者身份）。prior 取宿主侧上一次完成的评估；只有 accepted 的结果存进宿主侧 observer/run.json，之后经
        evidence.coordinator_end 生效（下一步派发前 finalize；双方会话只收到 seat_notice）。返回评估结果。"""
        from roles import entry
        cp = common_board.current_point(self.root, self.branch)
        if cp['status'] != 'ok':
            _refuse('board_sync', '共同盘面有待补同步：先同步再评估')
        lim = self.limit()
        play = state.read_state(self.root)
        host = host_run(self.root, play, self._run(play))
        r = entry.coordinator_end(self.root, self.caller, lim, cp['point'], assessment, prior=host.get('assessment'))
        if r['status'] in ('accepted', 'continue'):
            put_host_run(self.root, play, lim, assessment=r,
                         coordinator_end=r if r['status'] == 'accepted' else host.get('coordinator_end'))
        return r

    def continue_run(self, request=None, by=None):
        """解除终止记录续推（termination.resume_run）：暂停类按原期限（by 可省），到期与协调者早停须 by='player'，
        规则终局拒绝。新停点记录存进运行记录（玩家停止请求清掉）；by='player' 时停在 STOP（等玩家授权继续）的席位按新
        记录答 continue（stop 取 seat_stop，不设在末节点）。返回 resume_run 的结果另加 released。"""
        from roles import limits, termination
        access.guard(self.root, self.caller, 'dispatch')
        start = self.start_point()
        try:
            r = termination.resume_run(self.root, start, request, by)
        except limits.LimitError as e:
            _refuse(e.code, str(e))
        lim = r['limit']
        self._put_run(lambda run, p: dict(run, limit=lim, stop_request=None, checked=start['event_seq'],
                                          continued=dict(mode=r['mode'], from_event=r['from_event'], by=by,
                                                         at=state._now())))
        released = []
        if by == 'player':
            stop = termination.seat_stop(lim, self._last_sop())
            for side in self.sides:
                ins = self.seats[side].open() or {}
                if ins.get('kind') == 'STOP':
                    body = {'continue': True}
                    if stop:
                        body['stop'] = stop
                    self.seats[side].deliver(body)
                    released.append(side)
        self._idle = 0
        return dict(r, released=released)


def _brief(d):
    return {k: copy.deepcopy(d.get(k)) for k in ('outcome', 'reason', 'text', 'category', 'stage', 'event_id',
                                                  'official_winner', 'resume_ref', 'drain', 'halt')}



def utc_now():
    """带时区的现实时间（ real_time 期限与 evidence.now 都要求带时区）。"""
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def seat_facts(project, sides, branch='main'):
    """各席调度器的已结算回合与停下原文（只读）：{阵营: {assembled, settled, stopped}}。"""
    ws, control = common_board.modules()
    root = Path(project).resolve()
    sess = ws.load(root)
    out = {}
    for side in sides:
        if not ws.layout(root, sess, side, branch)['run'].is_file():
            out[side] = dict(assembled=False, settled=[], stopped=None)
            continue
        with control.Seat(root, side, branch) as seat:
            s = seat.open().s
            out[side] = dict(assembled=True, settled=sorted(t for t in (s.get('settled') or []) if type(t) is int),
                             stopped=s.get('stopped'))
    return out


def common_settled(facts):
    """双席都已 SETTLE 成功的回合（交集）。"""
    sets = [set(f['settled']) for f in facts.values()]
    return sorted(set.intersection(*sets)) if sets else []


def settled_by(project, side, seq, branch='main'):
    """该席调度库记到 seq 为止已结算的回合（只读）：现有的已结算回合，减去 seq 之后才报回 SETTLE 的。"""
    ws, control = common_board.modules()
    root = Path(project).resolve()
    if type(seq) is not int or not ws.layout(root, ws.load(root), side, branch)['run'].is_file():
        return []
    with control.Seat(root, side, branch) as seat:
        sch = seat.open()
        have, rows = list(sch.s.get('settled') or []), sch.journal(10 ** 6)
    asked = {r['body'].get('id'): r['body'] for r in rows if r['kind'] == 'instruction'}
    later = set()
    for r in rows:
        ins = asked.get(r['body'].get('id')) if r['kind'] == 'report' and r['seq'] > seq else None
        if ins and ins.get('kind') == 'SETTLE':
            later.add((ins.get('clock') or {}).get('turn'))
    return sorted(t for t in have if type(t) is int and t not in later)


def entered_point(project, play, branch='main'):
    """本代次入场（或换角色）时的 {clock, settled}，停点从这里起算；只取当时存下的记录，不看现在的时点，目标不随调用后移。

    play['point'] 由 entry.enter 和迁移的 staged 步骤各写一次，记着当时各席的时点和调度库 seq。装配之后才发现各席现状
    已在中途时，以共同盘面采信的基线为准（它晚于 play['point']）。都没有时退回会话起点。settled 取双方交集。"""
    moment = lambda c: (c.get('turn') or 0, c.get('sop') or 0)
    point = {s: p for s, p in (play.get('point') or {}).items() if isinstance(p, dict) and p.get('clock')}
    clock = max((p['clock'] for p in point.values()), key=moment) if point else \
        common_board.modules()[0].load(project).get('start') or {}
    seqs = {s: p.get('seq') for s, p in point.items()}
    base = common_board.baseline(project, branch)
    if base and moment(base['clock']) > moment(clock):
        clock, seqs = base['clock'], (base.get('source') or {}).get('seats') or {}
    facts = {s: dict(settled=settled_by(project, s, seqs.get(s), branch)) for s in play['sides']}
    return dict(clock=dict(turn=clock.get('turn') or 1, sop=clock.get('sop') or 0, first=clock.get('first')),
                settled=common_settled(facts))


def run_limit(project, play=None):
    """本代次已存的停点记录；没有（手工登记、尚未 start）时按 play.until 与入场时点（entered_point）现编一份（不落盘）。"""
    from roles import limits
    root = Path(project).resolve()
    play = play or state.read_state(root)
    d = play.get(DISPATCH_KEY) or {}
    run = d.get('run') if d.get('epoch') == play['epoch'] else None
    if run and run.get('limit'):
        return limits.check(run['limit'])
    return limits.compile_limit(copy.deepcopy(play.get('until')), entered_point(root, play))


def stop_text(project, board, branch='main'):
    """Observer.finished 的兼容入口（的关闭条件）：不再只看 until 和报告份数，而按停点记录走
    termination.before_dispatch（settled 取双席交集、stopped 取各席、reports 取 reporting.counts）。
    到停点返回说明文字，未到返回 None；期限缺证据时也返回说明（停下，不猜）。只读。"""
    from roles import limits, reporting, termination
    root = Path(project).resolve()
    play = state.read_state(root)
    try:
        lim = run_limit(root, play)
        ev = dict(settled=common_settled(seat_facts(root, play['sides'], branch)),
                  stopped={s: v.get('stopped') for s, v in (board.get('seats') or {}).items() if v.get('stopped')},
                  reports=reporting.counts(root)['turn_reports'], inflight=commit.inflight(root, branch),
                  now=utc_now())
        point = dict(clock=dict(board.get('clock') or {}), snapshot=board.get('snapshot'), event_seq=None)
        d = termination.before_dispatch(lim, point, dict(kind='NEXT', id=None), ev)
    except limits.LimitError as e:
        return '期限无法核对（{}）：{}'.format(e.code, e)
    return None if d['dispatch'] else d['text']


def deliver_report(project, rid, send=None, lookup=None):
    """交付一份已保存的报告（reporting.deliver）；没有交付通道时只保存，之后接上通道 redeliver。"""
    from roles import reporting
    if send is None:
        return dict(status='saved', report_id=rid, note='宿主未注入交付通道：已保存，接上后 redeliver')
    return reporting.deliver(project, rid, send, lookup)


def publish_slot(project, slot, branch='main', send=None, lookup=None):
    """出一个已取证槽位的用户短报：先出图（capture；没有渲染器或存档时图位待补，不阻塞），再以共同盘面上该槽位
    范围内经回执核验的已确认事件 reporting.publish（公开版；全知视角开着时另出全知版），随后 deliver。
    slot 为 reporting 槽位或其 key。返回各视角的结果。"""
    from roles import capture, reporting, visibility
    root = Path(project).resolve()
    if not isinstance(slot, dict):
        found = reporting.find_slot(root, slot)
        if found is None:
            _refuse('no_slot', '没有这个已取证的报告槽位：{}（槽位只按共同盘面的清理边界建立）'.format(slot))
        slot = found
    key, br = slot['key'], slot.get('branch') or branch
    try:
        save = common_board.point_at(root, slot['event_seq'], br)['save']
    except RoleError:
        save = None
    try:
        shot = capture.capture(root, key, source=save)['status']
    except RoleError as e:
        shot = 'pending:' + e.code
    rng = slot['events']
    evs = [e for e in common_board.confirmed_events(root, after=rng.get('after'), through=rng['through'], branch=br)
           if e.get('verified')]
    out = []
    for a in ['public'] + (['omniscient'] if visibility.view(root)['mode'] == 'omniscient' else []):
        rid = reporting.report_id(key, a)
        try:
            st = reporting.publish(root, key, evs, (), None, None, None, None, a)['status']
        except RoleError as e:
            if e.code != 'already_reported':
                out.append(dict(key=key, audience=a, report_id=rid, status='refused', code=e.code, reason=str(e)))
                continue
            st = 'exists'
        out.append(dict(key=key, audience=a, report_id=rid, status=st, capture=shot,
                        delivery=deliver_report(root, rid, send, lookup)))
    return out


def report_due(project, branch='main', rows=None, send=None, lookup=None):
    """按共同盘面已离开的清理边界补建报告槽位（common_board.boundaries → reporting.restore，缺读点的不补造），
    再出全部待报槽位（publish_slot）。返回 {restored, published}。"""
    from roles import reporting
    root = Path(project).resolve()
    have = reporting.slots(root, branch)
    after = max(s['event_seq'] for s in have) if have else None
    bs = common_board.boundaries(root, branch, rows, after)
    restored = reporting.restore(root, [dict(event=b['event'], point=b['point']) for b in bs], rows) if bs else None
    published = [r for s in reporting.due(root, branch) for r in publish_slot(root, s, branch, send, lookup)]
    return dict(restored=restored, published=published)


def run_file(project):
    from roles import visibility
    return visibility.base(project) / RUN_FILE


def host_run(project, play, run):
    """宿主侧运行记录（observer/run.json，双方会话读不到）：只认本代次、本停点记录的。"""
    f = run_file(project)
    if not f.is_file():
        return {}
    data = json.loads(f.read_text('utf8'))
    lim = ((run or {}).get('limit') or {}).get('id')
    if data.get('epoch') != play['epoch'] or data.get('limit_id') != lim:
        return {}
    return data


def put_host_run(project, play, limit, **fields):
    from roles import visibility
    data = host_run(project, play, dict(limit=limit))
    data.update(fields, schema='ocs.observer.run/1', epoch=play['epoch'], limit_id=limit['id'], at=state._now())
    visibility.write_json(run_file(project), data)
    return data


def _worst(recs):
    """几席的结果里最该先处理的停下原因（终止 > 交用户 > 整局暂停 > 待恢复）；都在继续时返回 None。"""
    for kind in ('halted', 'user', 'paused', 'recover'):
        got = [x for x in recs if x.get('kind') == kind]
        if got:
            return got[0]
    return None
