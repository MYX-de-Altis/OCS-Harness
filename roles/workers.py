"""观察者模式的会话宿主层：创建干净会话、投递、收件、查询、取消与单席补建。

本模块不调用任何模型、不联网、不启动外部程序。真实的会话由宿主注入的适配器（SessionHost 的实现）创建；
本模块只负责：
  - 接口：create_clean、send、receive、status、cancel（适配器）；Workers.start / create / recover / send /
    receive / status / cancel（本局）。
  - 身份登记：经 Observer.register / recover（其内经 roles.state.update_state 增量提交）写入
    sessions.coordinator、sessions.seats[阵营]；宿主句柄、上下文、领取确认与登记同一次提交，记在 play['workers']；
    caller 一律由 roles.access.issue 按登记签发，不取消息里的自报。
  - 隔离校验：宿主须声明隔离能力（capabilities()['isolation'] 取 ISOLATION 之一），否则整体阻塞，不用同一个
    模型上下文扮演双方；每个新会话的会话标识、宿主句柄、上下文在本局从未用过（跨代次的总账），与协调者和另一方
    都不同；领取确认（ack）须与本方资料的封存和摘要一致。宿主或调用方报回的 clean_session / fresh 之类标志
    一律不作为证明。
  - 资料：协调者领 entry.brief（公共摘要），各方领 entry.seat_packet(本方)；两方取自同一启动封存。
  - 补建：重复 start 不重复建席；某一方创建失败只补那一方（宿主按 request_id 幂等）；一方失联时 recover 只撤销
    该会话及其派出的子任务，另一席不动。

适配器约定（SessionHost）：
  capabilities() -> {isolation: 'process'|'context'|'account'|None, ...}
  create_clean(request) -> {session_id, handle, context, ack: {seal, digest}}
      request = {request_id, game_id, epoch, who, kind, side, seal, packet, digest}；同一 request_id 重复调用须返回
      同一会话（崩溃重试不重复建）；context 是承载该会话的模型上下文标识，ack 是新会话自己读到的资料的封存与摘要。
  send(handle, envelope) -> {delivery_id}；receive(handle) -> [消息]；status(handle) -> {alive: bool, ...}；
  cancel(handle, reason) -> {...}
  隔离达不到时 capabilities 可另给 reason 写明缺什么。create_clean 抛出 code 为 session_waiting 的异常表示会话已在建、
  还没有答复开场：之后以同一 request_id 再建即续上，不算失败。
  要求答复的消息：正文带 reply_required=True（观察者的待决问题，见 roles/dispatch.py），或子任务信封的 kind 为 packet、message。
  前者的答复在 receive 里为 {reply_to: 消息编号, session_id, body: 答复对象}，后者就是成果本身。同一消息编号再 send 一次不得重问，
  已有的答复由 receive 重新交出。
正式实现是 roles/integration/session_host.py 的 ChannelHost，Workers 不给 host 时就用它。MemoryHost 是只供测试与离线演练的替身。

子任务：分方会话可派出本方限定任务（Workers.delegate），由宿主新建干净会话（request.kind='child'，
who='child:<task_id>'），经 access.register_child 登记（动作取父会话权限、CHILD_CAP 与 allow 的交集，观察者席位
的子任务实际只有 query、local_loop，执行和发布须另经 entry.delegate 委托，见 roles/delegation.py）；本方资料只经 entry.model_input(子任务 caller, task) 投影后
投递。宿主记录 play['workers']['slots']['child:<task_id>'] 写明父会话、席位、可见资料摘要、权限、预算、读点与取消
条件。子任务只交回成果（collect），由父会话核验后合并（merge）：旧成果、越权写入、父会话取消或替换、超预算一律
拒绝合并。回收：reclaim(task_id, reason) / reclaim_all(reason, side=None)（撤销宿主句柄并删去 sessions.children
登记；换角色之后照样可调，供  迁移后清理）。Python 3.6+。
"""
import copy
import hashlib
import json
import uuid
from pathlib import Path

from roles import access, common_board, entry, state
from roles.observer import Observer
from roles.state import RoleError

COORD = 'coordinator'
ISOLATION = ('process', 'context', 'account')     # 宿主可声明的隔离层级；其余（含 None）视为没有隔离能力
CODES = ('no_isolation', 'not_isolated', 'ack_mismatch', 'host_failed', 'bad_host_reply', 'not_registered',
         'unverified', 'already_registered', 'not_assembled', 'unknown_seat', 'lost', 'wrong_role',

         'bad_parent', 'bad_budget', 'bad_task', 'board_blocked', 'unknown_task', 'child_cancelled', 'wrong_parent',
         'stale_result', 'already_merged', 'over_budget', 'over_scope', 'foreign_data', 'parent_rejected',
         'parent_cancelled')
KEEP_SENT = 100
TRIES = 5


CHILD = 'child:'
BUDGET_KEYS = ('messages', 'results')                 # 父会话追加投递的条数、子任务交回的成果条数
DEFAULT_BUDGET = dict(messages=3, results=3)
ALWAYS_CANCEL = ('epoch_changed', 'parent_replaced', 'parent_cancelled', 'over_budget', 'unregistered', 'lost')
OPTIONAL_CANCEL = ('point_moved',)                    # 默认也开；关掉时盘面前进不撤子任务，但旧读点的成果照样不合并
ENDED = ('cancelled', 'reclaimed', 'rejected', 'replaced', 'revoked')
# 子任务只交回成果：带这些键的成果是在要求写入或落子，一律不合并
WRITE_KEYS = ('instruction', 'instructions', 'receipt', 'submit', 'commit', 'execute', 'writes', 'write', 'patch',
              'memory_write', 'decide')


def _refuse(code, why, problems=None):
    raise RoleError(why, code, problems or [why])


def _need(ok, code, why):
    if not ok:
        _refuse(code, why)


def _text(x):
    return isinstance(x, str) and bool(x.strip())


def _sid(reg):
    return reg.get('id') if isinstance(reg, dict) else reg


def digest(obj):
    """资料摘要：规范 JSON 的 sha256。"""
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode('utf8')).hexdigest()


def empty_ledger():
    """play['workers'] 的形状：slots 各位置当前的宿主记录；contexts、sessions、handles 是本局用过的总账（跨代次）。"""
    return dict(slots={}, contexts=[], sessions=[], handles=[], revoked=[])


def ledger(play):
    w = copy.deepcopy(play.get('workers') or {})
    base = empty_ledger()
    base.update({k: v for k, v in w.items() if k in base})
    return base


# 适配器接口 -----------------------------------------------------------------
class SessionHost(object):
    """宿主适配器的接口。真实宿主（能开干净模型会话的那一层）实现这些方法后注入 Workers。"""

    def capabilities(self):
        return dict(isolation=None)

    def create_clean(self, request):
        raise NotImplementedError

    def send(self, handle, envelope):
        raise NotImplementedError

    def receive(self, handle):
        raise NotImplementedError

    def status(self, handle):
        raise NotImplementedError

    def cancel(self, handle, reason):
        raise NotImplementedError


class MemoryHost(SessionHost):
    """替身：进程内的假会话，只供测试与离线演练，不创建任何真实模型会话。

    isolation：声明的隔离能力（None 模拟没有隔离能力的宿主）。fail：{who: 次数} 让该位置的下几次创建失败。
    reuse_context：非空时新会话塞进这个已有上下文（模拟坏宿主）。bad_ack：True 时报回错的领取确认。"""

    def __init__(self, isolation='context'):
        self.isolation = isolation
        self.fail, self.reuse_context, self.bad_ack = {}, None, False
        self.calls, self.cancelled = [], []
        self.ctx, self.handles, self.by_request = {}, {}, {}
        self.n = 0

    def capabilities(self):
        return dict(isolation=self.isolation, kind='memory-stub')

    def create_clean(self, request):
        self.calls.append(copy.deepcopy(request))
        rid = request['request_id']
        if rid in self.by_request:
            return copy.deepcopy(self.by_request[rid])
        if self.fail.get(request['who']):
            self.fail[request['who']] -= 1
            raise RuntimeError('替身宿主：按设定让 {} 的创建失败'.format(request['who']))
        self.n += 1
        ctx = self.reuse_context or 'ctx-{}'.format(self.n)
        c = self.ctx.setdefault(ctx, dict(packets=[], inbox=[]))
        c['packets'].append(copy.deepcopy(request['packet']))
        handle = 'h-{}'.format(self.n)
        self.handles[handle] = dict(context=ctx, alive=True, outbox=[], who=request['who'])
        ack = dict(seal=request['seal'], digest=digest(request['packet']))   # 新会话自己读到的资料
        if self.bad_ack:
            ack['digest'] = 'x' + ack['digest'][1:]
        out = dict(session_id='H-{}-{}'.format(request['who'], self.n), handle=handle, context=ctx, ack=ack,
                   clean_session=True, fresh=True)          # 自报标志：Workers 不当证明
        self.by_request[rid] = copy.deepcopy(out)
        return out

    def send(self, handle, envelope):
        h = self.handles[handle]
        if not h['alive']:
            raise RuntimeError('替身宿主：会话已失联')
        self.ctx[h['context']]['inbox'].append(copy.deepcopy(envelope))
        return dict(delivery_id='d-{}-{}'.format(handle, len(self.ctx[h['context']]['inbox'])))

    def receive(self, handle):
        h = self.handles[handle]
        out, h['outbox'] = h['outbox'], []
        return out

    def status(self, handle):
        h = self.handles.get(handle)
        if h is None:
            return dict(alive=False, known=False)
        return dict(alive=h['alive'], known=True, context=h['context'])

    def cancel(self, handle, reason):
        self.cancelled.append((handle, reason))
        if handle in self.handles:
            self.handles[handle]['alive'] = False
        return dict(cancelled=True)


    def reply(self, handle, body):
        self.handles[handle]['outbox'].append(copy.deepcopy(body))

    def drop(self, handle):
        self.handles[handle]['alive'] = False

    def seen(self, handle):
        """这个会话所在上下文收到过的全部内容（建会话时的资料与之后的投递）。"""
        c = self.ctx[self.handles[handle]['context']]
        return dict(packets=c['packets'], inbox=c['inbox'])


# 本局的会话宿主 ---------------------------------------------------------------
class Workers(object):
    """一局观察者对局的会话宿主层。host 是 SessionHost 实现，省略时用正式的 ChannelHost。"""

    def __init__(self, project, host=None):
        self.root = Path(project).resolve()
        if host is None:
            from roles.integration.session_host import ChannelHost
            host = ChannelHost(self.root)
        self.host = host

    # 读 ------------------------------------------------------------------
    def _play(self, any_role=False):
        play = state.read_state(self.root)
        _need(any_role or play.get('role') == 'observer', 'wrong_role', '会话宿主只用于观察者模式：本局是 {}'.format(play.get('role')))
        return play

    def places(self, play=None):
        play = play or self._play()
        return [COORD] + list(play['sides'])

    @staticmethod
    def registered(play, who):
        s = play['sessions']
        return _sid(s.get('coordinator')) if who == COORD else _sid(s['seats'].get(who))

    @staticmethod
    def slot(play, who):
        """该位置在本代次的宿主记录；上一代次的记录不算。"""
        rec = ledger(play)['slots'].get(who)
        return rec if isinstance(rec, dict) and rec.get('epoch') == play['epoch'] else None

    def isolation(self):
        """宿主的隔离能力。没有时返回 None（调用方据此阻塞）。"""
        try:
            caps = self.host.capabilities() or {}
        except Exception:
            return None
        level = caps.get('isolation')
        return level if level in ISOLATION else None

    def _need_isolation(self):
        level = self.isolation()
        if level is None:
            try:
                why = (self.host.capabilities() or {}).get('reason')
            except Exception as e:
                why = str(e)
            _refuse('no_isolation',
                    '宿主没有真正的会话隔离能力：不能用同一个模型上下文扮演双方或兼任协调者。缺项：宿主隔离能力'
                    '（capabilities().isolation 取 {}）{}'.format('、'.join(ISOLATION), '。' + why if why else ''))
        return level

    def packet(self, who, play=None):
        """该位置领取的资料：协调者是公共摘要，各方是本方交接包（模型投影）。
        尚未登记时按“宿主为新会话准备交接”领取（不带 caller）；补建时该席仍登记着被替换的旧会话，
        由宿主按这份现行登记签发 caller 代领同一份本方资料（只此一方，协调者与另一方拿不到）。"""
        play = play or self._play()
        if who == COORD:
            return entry.brief(self.root)
        _need(who in play['sides'], 'unknown_seat', '本局没有这个席位：' + str(who))
        sid = self.registered(play, who)
        return entry.seat_packet(self.root, who, None if sid is None else access.issue(self.root, sid))

    # 写 play['workers']（只经 update_state） ----------------------------------------
    def _update(self, what, fn, any_role=False, extra=None):
        """增量提交 play['workers']。extra(play) 可再给同一次提交的其他字段（如 sessions）。"""
        change = 'workers-{}/{}'.format(what, uuid.uuid4().hex)
        for i in range(TRIES):
            play = self._play(any_role)
            w = fn(play, ledger(play))
            patch = dict(workers=w)
            if extra is not None:
                patch.update(extra(play) or {})
            try:
                return state.update_state(self.root, play['revision'], play['epoch'], change, patch)
            except RoleError as e:
                if e.code == 'stale_revision' and i < TRIES - 1:
                    continue
                raise

    def _put_slot(self, who, rec):
        def fn(play, w):
            w['slots'][who] = dict(rec, epoch=play['epoch'])
            return w
        return self._update('slot/' + who, fn)

    # 状态 ----------------------------------------------------------------
    def _host_status(self, handle):
        try:
            st = self.host.status(handle) or {}
        except Exception as e:
            st = dict(alive=False, error=str(e))
        return dict(st, alive=st.get('alive') is True)

    def state_of(self, who, play=None):
        """一个位置的现状：missing（未登记）、ready、lost（宿主报失联，或已撤销待补建）、cancelled、unverified（已登记但没有
        本模块创建并核验过的宿主记录，无法证明隔离）。"""
        play = play or self._play()
        sid, rec = self.registered(play, who), self.slot(play, who)
        out = dict(who=who, session_id=sid, slot=rec and rec.get('state'), handle=rec and rec.get('handle'))
        if sid is None:
            return dict(out, state='missing')
        if sid in [r.get('session_id') for r in ledger(play)['revoked'] if r.get('epoch') == play['epoch']]:
            return dict(out, state='lost')       # 已撤销、补建未完成：再次 recover 只补这一处
        if not rec or rec.get('session_id') != sid or rec.get('state') not in ('ready', 'cancelled'):
            return dict(out, state='unverified')
        if rec['state'] == 'cancelled':
            return dict(out, state='cancelled')
        st = self._host_status(rec['handle'])
        return dict(out, state='ready' if st['alive'] else 'lost', host=st)

    def status(self, who=None):
        play = self._play()
        if who is not None:
            return self.state_of(who, play)
        each = {w: self.state_of(w, play) for w in self.places(play)}
        return dict(places=each, isolation=self.isolation(),
                    ready=all(x['state'] == 'ready' for x in each.values()))

    # 创建 ----------------------------------------------------------------
    def start(self, recover_lost=True):
        """建齐协调者与两方会话。已就绪的不动（重复启动不重复建）；缺的才建；失败的一方记下原因，另一方照建；
        宿主报失联的一方按 recover 补建（recover_lost=False 时只报告）。已登记却没有宿主记录的位置不擅自替换，
        列入 unverified，须显式 recover。没有隔离能力时整体阻塞，什么都不建。"""
        out = dict(created=[], kept=[], recovered=[], failed={}, unverified=[], lost=[], callers={}, blocked=None)
        if self.isolation() is None:
            try:
                self._need_isolation()
            except RoleError as e:
                out['blocked'] = dict(code=e.code, reason=str(e), missing=['宿主隔离能力'])
            out['ready'] = False
            return out
        for who in self.places():
            st = self.state_of(who)
            try:
                if st['state'] == 'missing':
                    out['callers'][who] = self.create(who)
                    out['created'].append(who)
                elif st['state'] == 'ready':
                    out['callers'][who] = access.issue(self.root, st['session_id'])
                    out['kept'].append(who)
                elif st['state'] in ('lost', 'cancelled') and recover_lost:
                    out['callers'][who] = self.recover(who, '宿主报告会话{}'.format(
                        '失联' if st['state'] == 'lost' else '已取消'))
                    out['recovered'].append(who)
                elif st['state'] in ('lost', 'cancelled'):
                    out['lost'].append(who)
                else:
                    out['unverified'].append(who)
            except RoleError as e:
                out['failed'][who] = dict(code=e.code, reason=str(e))
        out['ready'] = self.status()['ready']
        return out

    def create(self, who):
        """为一个尚未登记的位置建干净会话并登记。返回 access.issue 签发的 caller。"""
        play = self._play()
        self._need_isolation()
        _need(who in self.places(play), 'unknown_seat', '本局没有这个位置：' + str(who))
        _need(self.registered(play, who) is None, 'already_registered',
              '{} 已登记会话，不重复创建；失联时用 recover'.format(who))
        if who != COORD:
            _need(play['assembled'].get(who, {}).get('ok'), 'not_assembled', '{} 的席位没有装配成功，先 repair'.format(who))
        got, rec = self._spawn(who, play)

        def register():
            Observer(self.root).register(who, got['session_id'], rec['seal'] if who != COORD else None,
                                         also=self._also(who, rec))
        self._settle(who, got, register)
        return access.issue(self.root, got['session_id'])

    def recover(self, who, reason):
        """一个位置的会话失联（或不可信）时换成宿主新建的干净会话。只撤销该会话及其派出的子任务，另一席不动；
        席位里的恢复点不变。返回新会话的 caller。"""
        _need(_text(reason), 'bad_caller', '需说明原因')
        play = self._play()
        self._need_isolation()
        _need(who in self.places(play), 'unknown_seat', '本局没有这个位置：' + str(who))
        old = self.registered(play, who)
        _need(old is not None, 'not_registered', '{} 还没有登记过会话：用 create'.format(who))
        # 旧会话已撤销、新会话还在建的，接着建那一个：再撤一次会丢掉 request_id，宿主又得另问一次
        if not ((self.slot(play, who) or {}).get('state') in ('creating', 'failed') and any(
                r.get('session_id') == old and r.get('epoch') == play['epoch'] for r in ledger(play)['revoked'])):
            self._revoke(play, who, old, reason)
        play = self._play()
        got, rec = self._spawn(who, play)

        def register():
            Observer(self.root).recover(who, got['session_id'], reason, also=self._also(who, rec, replaced=old))
        self._settle(who, got, register)
        return access.issue(self.root, got['session_id'])

    def _revoke(self, play, who, old, reason):
        """撤销旧会话及其子任务（宿主侧取消 + 宿主记录标为作废）。子任务的登记随父会话替换而失效（access 核对）。"""
        rec = self.slot(play, who)
        kids = sorted(t for t, r in (play['sessions'].get('children') or {}).items()
                      if isinstance(r, dict) and r.get('parent') == old)
        handles = []
        if rec and rec.get('session_id') == old and rec.get('handle') is not None:
            handles.append(rec['handle'])
        for t in kids:
            krec = ledger(play)['slots'].get('child:' + t)
            if isinstance(krec, dict) and krec.get('handle') is not None:
                handles.append(krec['handle'])
        for h in handles:
            try:
                self.host.cancel(h, reason)
            except Exception:
                pass                 # 宿主已失联时取消可能失败；登记作废照样生效

        def fn(play, w):
            if who in w['slots'] and isinstance(w['slots'][who], dict):
                w['slots'][who] = dict(w['slots'][who], state='replaced', ended=state._now(), reason=reason)
            for t in kids:
                k = 'child:' + t
                if isinstance(w['slots'].get(k), dict):
                    w['slots'][k] = dict(w['slots'][k], state='cancelled', ended=state._now(), reason=reason,
                                         reasons=['parent_replaced'])
            w['revoked'] = (w['revoked'] + [dict(who=who, session_id=old, children=kids, reason=reason,
                                                 at=state._now(), epoch=play['epoch'])])[-KEEP_SENT:]
            return w
        self._update('revoke/' + who, fn)

    def _spawn(self, who, play):
        """先登记创建意图（request_id），再请宿主建会话，再逐项核验。返回 (宿主答复, 待登记的宿主记录)。"""
        level = self._need_isolation()
        prev = self.slot(play, who)
        rid = prev.get('request_id') if prev and prev.get('state') in ('creating', 'failed') else None
        rid = rid or 'req-{}-{}-{}'.format(play['epoch'], who, uuid.uuid4().hex[:12])
        self._put_slot(who, dict(state='creating', request_id=rid, at=state._now()))
        pkt = self.packet(who, play)
        req = dict(request_id=rid, game_id=play['game_id'], epoch=play['epoch'], who=who,
                   kind='coordinator' if who == COORD else 'seat', side=None if who == COORD else who,
                   seal=play['startup']['seal'], packet=pkt, digest=digest(pkt))
        try:
            got = self.host.create_clean(copy.deepcopy(req))
        except Exception as e:
            if getattr(e, 'code', None) == 'session_waiting':     # 槽位停在 creating，下次沿用同一 request_id
                _refuse('session_waiting', str(e))
            self._put_slot(who, dict(state='failed', request_id=rid, error=str(e), at=state._now()))
            _refuse('host_failed', '宿主未能为 {} 建立会话：{}（重试时只补这一方）'.format(who, e))
        try:
            rec = self._verify(self._play(), who, req, got, level)
        except RoleError as e:
            self._discard(who, got, str(e))
            raise
        return got, rec

    def _verify(self, play, who, req, got, level):
        """宿主答复逐项核验；任何一项不符都拒绝（宿主或调用方的 clean_session / fresh 自报不算证明）。"""
        _need(isinstance(got, dict) and _text(got.get('session_id')) and _text(got.get('context'))
              and got.get('handle') is not None, 'bad_host_reply', '宿主答复缺 session_id、handle 或 context')
        self._unique(play, who, got)
        ack = got.get('ack') or {}
        _need(ack.get('seal') == req['seal'], 'ack_mismatch', '{} 确认领取的启动封存不是本局这一份'.format(who))
        _need(ack.get('digest') == req['digest'], 'ack_mismatch', '{} 确认领取的资料与发给它的不一致'.format(who))
        return dict(state='ready', who=who, kind=req['kind'], side=req['side'], request_id=req['request_id'],
                    session_id=got['session_id'], handle=got['handle'], context=got['context'], isolation=level,
                    seal=req['seal'], digest=req['digest'], ack=dict(seal=ack['seal'], digest=ack['digest']),
                    created=state._now(), sent=[], sent_total=0)

    @staticmethod
    def _unique(play, who, got, skip_task=None):
        """会话标识、句柄、上下文在本局从未用过，且不与任何现行登记（协调者、另一方、子任务）重合。
        skip_task：子任务登记之后再核时，不算它自己那一项登记。"""
        w = ledger(play)
        s = play['sessions']
        # 本位置自己的登记不算（登记提交时它已写成新会话；被替换的旧会话在总账 sessions 里，照样拦住）
        live = ([] if who == COORD else [_sid(s.get('coordinator'))]) + \
               [_sid(v) for k, v in s['seats'].items() if k != who] + \
               [r.get('id') for k, r in (s.get('children') or {}).items() if isinstance(r, dict) and k != skip_task]
        _need(got['session_id'] not in live and got['session_id'] not in w['sessions'], 'not_isolated',
              '宿主给 {} 的会话 {} 已登记或用过：一个会话不能兼两处'.format(who, got['session_id']))
        _need(got['handle'] not in w['handles'], 'not_isolated', '宿主句柄已用过：不是新建的会话')
        others = [r.get('context') for k, r in w['slots'].items() if k != who and isinstance(r, dict)]
        _need(got['context'] not in w['contexts'] and got['context'] not in others, 'not_isolated',
              '{} 的新会话落在已用过的模型上下文 {} 里：不能用同一个上下文扮演双方或兼任协调者'.format(
                  who, got['context']))

    def _also(self, who, rec, replaced=None):
        """与登记同一次提交的宿主记录；提交前按最新 play 再核一次唯一性（防并发）。"""
        def fn(play):
            self._unique(play, who, rec)
            w = ledger(play)
            w['slots'][who] = dict(rec, epoch=play['epoch'], replaced=replaced)
            w['contexts'].append(rec['context'])
            w['sessions'].append(rec['session_id'])
            w['handles'].append(rec['handle'])
            return dict(workers=w)
        return fn

    def _discard(self, who, got, why):
        """核验或登记不过：宿主侧取消，宿主记录标为 rejected，下次换新的 request_id 重建。"""
        if isinstance(got, dict) and got.get('handle') is not None:
            try:
                self.host.cancel(got['handle'], '未通过核验：' + why)
            except Exception:
                pass
        self._put_slot(who, dict(state='rejected', request_id=None, error=why, at=state._now(),
                                 session_id=isinstance(got, dict) and got.get('session_id') or None))

    def _settle(self, who, got, register):
        try:
            register()
        except RoleError as e:
            self._discard(who, got, str(e))
            raise

    # 投递与收件 --------------------------------------------------------------
    def _live(self, who):
        play = self._play()
        st = self.state_of(who, play)
        _need(st['state'] != 'missing', 'not_registered', '{} 没有登记会话'.format(who))
        _need(st['state'] != 'unverified', 'unverified', '{} 的会话没有宿主核验记录：先 recover'.format(who))
        _need(st['state'] == 'ready', 'lost', '{} 的会话{}：先 recover'.format(
            who, '已取消' if st['state'] == 'cancelled' else '已失联'))
        return play, self.slot(play, who)

    def send(self, who, message, message_id=None):
        """把一条消息投递给该位置当前登记的会话。信封里的收件身份取自登记，不取消息自报。返回投递记录。"""
        play, rec = self._live(who)
        mid = message_id or 'msg-{}'.format(uuid.uuid4().hex[:12])
        env = dict(id=mid, to=who, session_id=rec['session_id'], epoch=play['epoch'], game_id=play['game_id'],
                   at=state._now(), body=copy.deepcopy(message))
        try:
            r = self.host.send(rec['handle'], env) or {}
        except Exception as e:
            _refuse('host_failed', '向 {} 投递失败：{}'.format(who, e))
        row = dict(id=mid, delivery_id=r.get('delivery_id'), at=env['at'])

        def fn(play, w):
            cur = w['slots'].get(who)
            if isinstance(cur, dict) and cur.get('session_id') == rec['session_id'] \
                    and (mid, row['delivery_id']) not in [(r.get('id'), r.get('delivery_id')) for r in cur.get('sent') or []]:
                cur['sent'] = (list(cur.get('sent') or []) + [row])[-KEEP_SENT:]      # 同一编号重发而宿主没有另投的只记一次
                cur['sent_total'] = int(cur.get('sent_total') or 0) + 1
            return w
        self._update('sent/' + who, fn)
        return dict(row, who=who, session_id=rec['session_id'])

    def handoff(self, side, events=None):
        """给一方发交接。由 Observer.handoff 出票据（绑定该方现行会话、代次、共同盘面读点、记忆读点、
        可见事件），以票据号为消息 ID 投递给该方当前会话，再把投递记录登记到票据上。只有经这里投递过的读点
        才能被 confirm_read 确认、进而取得行动权。返回交接正文另加 delivery。"""
        self._live(side)
        body = Observer(self.root).handoff(side, events)
        d = self.send(side, body, message_id=body['ticket'])
        _need(d['session_id'] == body['session_id'], 'stale_session',
              '{} 的会话在交接期间换过：作废这次交接，按新登记重新交接'.format(side))
        Observer(self.root).delivered(side, body['ticket'], d)
        return dict(body, delivery=d)

    def receive(self, who):
        """收该位置当前会话的回信。每条附上 access.issue 签发的 caller（宿主身份绑定），消息里自报的身份不算。"""
        play, rec = self._live(who)
        try:
            got = self.host.receive(rec['handle']) or []
        except Exception as e:
            _refuse('host_failed', '从 {} 收件失败：{}'.format(who, e))
        caller = access.issue(self.root, rec['session_id'])
        return [dict(who=who, session_id=rec['session_id'], caller=dict(caller), body=m) for m in got]

    def cancel(self, who, reason):
        """取消该位置当前会话（宿主侧）。登记保留，之后 start 会按失联补建，或显式 recover。
        该会话派出的子任务一并回收（父会话取消后子任务的成果不再合并）。"""
        _need(_text(reason), 'bad_caller', '需说明原因')
        play = self._play()
        rec = self.slot(play, who)
        _need(rec and rec.get('state') == 'ready', 'not_registered', '{} 没有可取消的宿主会话'.format(who))
        try:
            self.host.cancel(rec['handle'], reason)
        except Exception:
            pass

        def fn(play, w):
            cur = w['slots'].get(who)
            if isinstance(cur, dict) and cur.get('session_id') == rec['session_id']:
                w['slots'][who] = dict(cur, state='cancelled', ended=state._now(), reason=reason)
            return w
        self._update('cancel/' + who, fn)
        for t in self._children_of(self._play(), rec['session_id']):
            self._end(t, 'cancelled', '父会话已取消：' + reason, ['parent_cancelled'])
        return self.state_of(who)


    @staticmethod
    def _children_of(play, parent_sid):
        """登记或宿主记录里父会话是 parent_sid、且还没结束的子任务。"""
        kids = play['sessions'].get('children') or {}
        out = {t for t, r in kids.items() if isinstance(r, dict) and r.get('parent') == parent_sid}
        for k, r in ledger(play)['slots'].items():
            if k.startswith(CHILD) and isinstance(r, dict) and r.get('parent') == parent_sid \
                    and r.get('state') not in ENDED:
                out.add(k[len(CHILD):])
        return sorted(out)

    def _point(self, branch='main'):
        """共同盘面的现行读点（只取比对用的三项）；盘面不可用时为 None。"""
        cp = common_board.current_point(self.root, branch)
        p = cp.get('point')
        if cp.get('status') == 'blocked' or not isinstance(p, dict):
            return None
        return dict(event_seq=p.get('event_seq'), snapshot=p.get('snapshot'), clock=dict(p.get('clock') or {}))

    @staticmethod
    def _budget(budget):
        b = dict(DEFAULT_BUDGET)
        if budget is not None:
            _need(isinstance(budget, dict) and set(budget) <= set(BUDGET_KEYS), 'bad_budget',
                  '预算只取 {}'.format('、'.join(BUDGET_KEYS)))
            b.update(budget)
        _need(all(type(b[k]) is int and b[k] >= 0 for k in BUDGET_KEYS), 'bad_budget', '预算各项须为非负整数')
        return b

    @staticmethod
    def _cancel_on(cancel_on):
        extra = list(OPTIONAL_CANCEL if cancel_on is None else cancel_on)
        bad = [x for x in extra if x not in OPTIONAL_CANCEL + ALWAYS_CANCEL]
        _need(not bad, 'bad_task', '未知的取消条件：' + '、'.join(map(str, bad)))
        return list(ALWAYS_CANCEL) + [x for x in OPTIONAL_CANCEL if x in extra]

    def _parent(self, play, parent):
        """派子任务 / 合并成果的父会话：须是由本模块创建并核验过、现行登记的分方会话（协调者和子任务都不行）。"""
        c = access.read_caller(parent)
        _need(c['kind'] == 'seat', 'bad_parent',
              '只有分方会话能派出和合并本方子任务（协调者没有任一方的决策权，子任务不能再派子任务）')
        access.guard(self.root, parent, 'query')
        st = self.state_of(c['side'], play)
        _need(st['state'] == 'ready' and st['session_id'] == c['session_id'], 'bad_parent',
              '{} 的父会话不是宿主核验过的现行会话（{}）'.format(c['side'], st['state']))
        return c

    def child(self, task_id, play=None):
        """子任务的宿主记录（任意代次）；没有时拒绝 unknown_task。"""
        play = play or self._play(True)
        rec = ledger(play)['slots'].get(CHILD + str(task_id))
        _need(isinstance(rec, dict), 'unknown_task', '没有子任务 {} 的宿主记录'.format(task_id))
        return rec

    def _conditions(self, play, rec):
        """已触发的取消条件（列表，空为没有）。"""
        out = []
        if rec.get('epoch') != play['epoch']:
            out.append('epoch_changed')
        side, par = rec.get('side'), rec.get('parent')
        if side not in play['sessions']['seats'] or self.registered(play, side) != par:
            out.append('parent_replaced')
        else:
            ps = self.slot(play, side)
            if not ps or ps.get('session_id') != par or ps.get('state') != 'ready' \
                    or not self._host_status(ps['handle'])['alive']:
                out.append('parent_cancelled')
        reg = (play['sessions'].get('children') or {}).get(rec.get('task_id'))
        if not isinstance(reg, dict) or reg.get('id') != rec.get('session_id') or reg.get('epoch') != play['epoch']:
            out.append('unregistered')
        used, budget = rec.get('used') or {}, rec.get('budget') or {}
        if any(int(used.get(k) or 0) > int(budget.get(k) or 0) for k in BUDGET_KEYS):
            out.append('over_budget')
        if rec.get('handle') is not None and not self._host_status(rec['handle'])['alive']:
            out.append('lost')
        if 'point_moved' in (rec.get('cancel_on') or []) and self._point(rec.get('branch') or 'main') != rec.get('point'):
            out.append('point_moved')
        return out

    def child_status(self, task_id):
        """子任务现状（只读）：state 取宿主记录（creating / ready / cancelled / reclaimed / rejected / failed），
        triggered 是已触发、下次收件或合并时会据此撤销的取消条件。"""
        play = self._play(True)
        rec = self.child(task_id, play)
        trig = self._conditions(play, rec) if rec.get('state') == 'ready' else []
        keep = ('task_id', 'side', 'parent', 'session_id', 'state', 'allow', 'budget', 'used', 'point', 'cancel_on',
                'packet_digest', 'task_digest', 'reason', 'reasons', 'merged')
        return dict({k: copy.deepcopy(rec.get(k)) for k in keep}, task_id=task_id, triggered=trig,
                    live=rec.get('state') == 'ready' and not trig)

    def children(self, side=None):
        """本局各子任务的现状（宿主记录），可按阵营过滤。"""
        play = self._play(True)
        keys = sorted(k[len(CHILD):] for k in ledger(play)['slots'] if k.startswith(CHILD))
        return [self.child_status(t) for t in keys
                if side is None or ledger(play)['slots'][CHILD + t].get('side') == side]

    def delegate(self, parent, task_id, task, allow=None, budget=None, cancel_on=None):
        """父会话（宿主签发的分方会话 caller）派出一项本方子任务。

        task：交给子任务的任务说明（宿主给出，经 entry.model_input 投影后投递）；allow：动作范围，再与父会话权限和
        CHILD_CAP 取交集（超出即拒绝 action_denied）；budget：{messages, results}；cancel_on：可选取消条件
        （缺省 ['point_moved']，其余条件恒开）。宿主建干净会话 → 核验隔离与领取确认 → access.register_child 登记 →
        宿主记录（父会话、席位、可见资料摘要、权限、预算、读点、取消条件）→ 投递子任务自己的模型输入。
        同一 task_id、同一父会话、同一任务重复调用时返回现有子任务，不重复建。返回
        {caller, task_id, side, session_id, point, allow, budget, cancel_on, packet_digest, withheld, reused}。"""
        _need(_text(task_id) and ':' not in task_id and '/' not in task_id, 'bad_task',
              'task_id 须为非空字符串，且不含 : 和 /')
        _need(isinstance(task, dict), 'bad_task', '任务说明须为字典')
        budget, cancel_on = self._budget(budget), self._cancel_on(cancel_on)
        play = self._play()
        level = self._need_isolation()
        p = self._parent(play, parent)
        side, who, tdig = p['side'], CHILD + task_id, digest(task)
        prev = ledger(play)['slots'].get(who)
        prev = prev if isinstance(prev, dict) and prev.get('epoch') == play['epoch'] else None
        reg = (play['sessions'].get('children') or {}).get(task_id)
        if prev and prev.get('state') == 'ready' and isinstance(reg, dict) and reg.get('id') == prev.get('session_id'):
            _need(prev.get('parent') == p['session_id'] and prev.get('task_digest') == tdig, 'already_registered',
                  '子任务 {} 已由别的父会话或别的任务占用：先 reclaim'.format(task_id))
            return self._handout(prev, reused=True)
        _need(not (isinstance(reg, dict) and reg.get('epoch') == play['epoch']), 'already_registered',
              '子任务 {} 已登记但没有完整的宿主记录：先 reclaim 再派'.format(task_id))
        # access.register_child 以 'register-child/<代次>/<task_id>' 为提交号：同一代次回收后再用同一 task_id 会被当成
        # 重试而不写登记。task_id 在一个代次内只用一次，重做请换新的 task_id。
        used = (prev and prev.get('registered')) or any(
            e.get('id') == 'child-{}-{}'.format(play['epoch'], task_id) for e in play.get('events') or [])
        _need(not used, 'already_registered', '子任务 {} 在本代次已用过（已回收）：重做请换新的 task_id'.format(task_id))
        point = self._point(p['branch'])
        _need(point is not None, 'board_blocked', '共同盘面不可用：没有可绑定的读点，不派子任务')
        rid = prev.get('request_id') if prev and prev.get('state') in ('creating', 'failed') \
            and prev.get('task_digest') == tdig and prev.get('parent') == p['session_id'] else None
        rid = rid or 'req-{}-{}-{}'.format(play['epoch'], who, uuid.uuid4().hex[:12])
        self._put_slot(who, dict(state='creating', request_id=rid, task_id=task_id, side=side,
                                 parent=p['session_id'], task_digest=tdig, at=state._now()))
        boot = dict(schema='ocs.play.child_boot/1', game_id=play['game_id'], task_id=task_id, side=side,
                    note='子任务会话：本方资料与任务随后由宿主投递；只交回成果，不写入、不落子')
        req = dict(request_id=rid, game_id=play['game_id'], epoch=play['epoch'], who=who, kind='child', side=side,
                   parent=p['session_id'], task_id=task_id, seal=play['startup']['seal'], packet=boot,
                   digest=digest(boot))
        try:
            got = self.host.create_clean(copy.deepcopy(req))
        except Exception as e:
            if getattr(e, 'code', None) == 'session_waiting':
                _refuse('session_waiting', str(e))
            self._put_slot(who, dict(state='failed', request_id=rid, task_id=task_id, side=side,
                                     parent=p['session_id'], task_digest=tdig, error=str(e), at=state._now()))
            _refuse('host_failed', '宿主未能为子任务 {} 建立会话：{}'.format(task_id, e))
        try:
            rec = self._verify(self._play(), who, req, got, level)
            kid = access.register_child(self.root, parent, task_id, got['session_id'], allow)
        except RoleError as e:
            self._discard(who, got, str(e))
            raise
        reg = state.read_state(self.root)['sessions']['children'][task_id]
        rec.update(task_id=task_id, registered=True, parent=p['session_id'], parent_kind=p['kind'],
                   branch=kid['branch'],
                   allow=list(reg.get('allow') or []), budget=budget, used=dict(messages=0, results=0), point=point,
                   cancel_on=cancel_on, task_digest=tdig, results=[], merged=[])

        def fn(play, w):
            self._unique(play, who, rec, skip_task=task_id)
            w['slots'][who] = dict(rec, epoch=play['epoch'])
            w['contexts'].append(rec['context'])
            w['sessions'].append(rec['session_id'])
            w['handles'].append(rec['handle'])
            return w
        try:
            self._update('child/' + task_id, fn)
            pkt = entry.model_input(self.root, kid, task)          # 子任务自己的投影：本方、去路径、权限已收窄
            self._to_child(task_id, pkt, 'packet')
        except RoleError as e:
            try:
                self.host.cancel(got['handle'], '子任务开工失败：' + str(e))
            except Exception:
                pass
            self._end(task_id, 'rejected', '子任务开工失败：' + str(e), ['setup_failed'])
            raise

        def mark(play, w):
            cur = w['slots'].get(who)
            if isinstance(cur, dict) and cur.get('session_id') == rec['session_id']:
                cur.update(packet_digest=digest(pkt), withheld=list(pkt.get('withheld') or []))
            return w
        self._update('child-packet/' + task_id, mark)
        return self._handout(self.child(task_id), reused=False)

    def _handout(self, rec, reused):
        kid = access.issue(self.root, rec['session_id'], rec.get('branch') or 'main')
        return dict(caller=kid, task_id=rec['task_id'], side=rec['side'], session_id=rec['session_id'],
                    point=copy.deepcopy(rec['point']), allow=list(rec['allow']), budget=dict(rec['budget']),
                    cancel_on=list(rec['cancel_on']), packet_digest=rec.get('packet_digest'),
                    withheld=list(rec.get('withheld') or []), reused=reused)

    def _to_child(self, task_id, body, kind):
        """投递给子任务会话；kind='packet' 是开工资料（不计预算），'message' 计入 budget.messages。"""
        play = self._play()
        rec = self.child(task_id, play)
        _need(rec.get('state') == 'ready', 'child_cancelled', '子任务 {} 已{}'.format(task_id, rec.get('state')))
        mid = 'msg-{}'.format(uuid.uuid4().hex[:12])
        env = dict(id=mid, to=CHILD + task_id, kind=kind, session_id=rec['session_id'], epoch=play['epoch'],
                   game_id=play['game_id'], at=state._now(), body=copy.deepcopy(body))
        try:
            r = self.host.send(rec['handle'], env) or {}
        except Exception as e:
            _refuse('host_failed', '向子任务 {} 投递失败：{}'.format(task_id, e))
        row = dict(id=mid, kind=kind, delivery_id=r.get('delivery_id'), at=env['at'], digest=digest(body))

        def fn(play, w):
            cur = w['slots'].get(CHILD + task_id)
            if isinstance(cur, dict) and cur.get('session_id') == rec['session_id']:
                cur['sent'] = (list(cur.get('sent') or []) + [row])[-KEEP_SENT:]
                cur['sent_total'] = int(cur.get('sent_total') or 0) + 1
                if kind == 'message':
                    cur['used'] = dict(cur.get('used') or {}, messages=int((cur.get('used') or {}).get('messages')
                                                                           or 0) + 1)
            return w
        self._update('child-sent/' + task_id, fn)
        return row

    def _live_child(self, task_id, play=None):
        """子任务须仍在办；已触发取消条件时就地撤销（回收）并拒绝。"""
        play = play or self._play()
        rec = self.child(task_id, play)
        if rec.get('state') != 'ready':
            _refuse(self._code(rec.get('reasons')), '子任务 {} 已{}：{}'.format(
                task_id, rec.get('state'), rec.get('reason') or ''))
        trig = self._conditions(play, rec)
        if trig:
            self._end(task_id, 'cancelled', '取消条件触发：' + '、'.join(trig), trig)
            _refuse(self._code(trig), '子任务 {} 已撤销（{}），成果不再合并'.format(task_id, '、'.join(trig)))
        return play, rec

    @staticmethod
    def _code(reasons):
        """取消原因 → 拒绝码。"""
        r = set(reasons or [])
        if 'over_budget' in r:
            return 'over_budget'
        if r & {'parent_replaced', 'parent_cancelled', 'epoch_changed'}:
            return 'parent_cancelled'
        if 'point_moved' in r:
            return 'stale_result'
        return 'child_cancelled'

    def tell(self, parent, task_id, message):
        """父会话给自己的子任务追加一条消息（计入 budget.messages，超出即拒绝）。"""
        play = self._play()
        p = self._parent(play, parent)
        play, rec = self._live_child(task_id, play)
        _need(rec['parent'] == p['session_id'], 'wrong_parent', '子任务 {} 不是这个会话派出的'.format(task_id))
        _need(int(rec['used'].get('messages') or 0) < rec['budget']['messages'], 'over_budget',
              '子任务 {} 的投递预算已用完（{} 条）'.format(task_id, rec['budget']['messages']))
        return self._to_child(task_id, entry.for_model(message, self.root, rec['side']), 'message')

    def collect(self, task_id):
        """收子任务交回的成果（宿主侧）。每条登记 ID、摘要、读点与会话号（不存正文），附 access.issue 签发的
        caller；成果自报的身份不算。超出 budget.results 的成果标 over_budget，子任务随即回收。"""
        play, rec = self._live_child(task_id)
        try:
            got = self.host.receive(rec['handle']) or []
        except Exception as e:
            _refuse('host_failed', '从子任务 {} 收件失败：{}'.format(task_id, e))
        if not got:
            return []
        caller = access.issue(self.root, rec['session_id'], rec.get('branch') or 'main')
        point = self._point(rec.get('branch') or 'main')
        base = int(rec['used'].get('results') or 0)
        out, rows = [], []
        for n, body in enumerate(got, 1):
            rid = 'res-{}-{}-{}'.format(task_id, base + n, uuid.uuid4().hex[:8])
            over = base + n > rec['budget']['results']
            rows.append(dict(id=rid, digest=digest(body), session_id=rec['session_id'], at=state._now(), point=point,
                             over_budget=over))
            out.append(dict(id=rid, task_id=task_id, side=rec['side'], session_id=rec['session_id'],
                            caller=dict(caller), body=copy.deepcopy(body), point=point, over_budget=over))

        def fn(play, w):
            cur = w['slots'].get(CHILD + task_id)
            if isinstance(cur, dict) and cur.get('session_id') == rec['session_id']:
                cur['results'] = (list(cur.get('results') or []) + rows)[-KEEP_SENT:]
                cur['used'] = dict(cur.get('used') or {}, results=base + len(rows))
            return w
        self._update('child-results/' + task_id, fn)
        if any(r['over_budget'] for r in rows):
            self._end(task_id, 'cancelled', '子任务交回的成果超出预算', ['over_budget'])
        return out

    def merge(self, parent, task_id, result, verify=None):
        """父会话核验并合并子任务的一条成果（collect 返回的那一条）。逐项核对：父会话就是派出它的现行会话；子任务
        仍在办且没有触发取消条件；成果确由该子任务会话交回（ID、摘要、会话号对得上）、未合并过、未超预算；读点仍是
        派出时那一个（旧成果拒绝）；成果只是成果（不带写入、指令或回执，声明的动作都在子任务范围内）；不含对方
        或私密资料；最后由父会话自己的 verify(body) 核验。通过后只登记合并记录，不写盘面、不落子——落子仍由父会话
        经本方提交入口（commit.submit_once）做。返回 {task_id, side, result_id, body, point, merged_by}。"""
        play = self._play()
        p = self._parent(play, parent)
        rec = self.child(task_id, play)
        _need(rec.get('epoch') == play['epoch'] and rec.get('side') == p['side'] and rec.get('parent') ==
              p['session_id'], 'wrong_parent', '子任务 {} 不是这个会话派出的，不能由它合并'.format(task_id))
        play, rec = self._live_child(task_id, play)
        _need(isinstance(result, dict) and _text(result.get('id')), 'stale_result', '成果须是 collect 返回的记录')
        row = next((r for r in rec.get('results') or [] if r.get('id') == result['id']), None)
        _need(row is not None, 'stale_result', '成果 {} 不是这个子任务交回的'.format(result['id']))
        _need(row.get('session_id') == rec['session_id'], 'stale_result', '成果来自已回收的旧子任务会话')
        _need(row.get('digest') == digest(result.get('body')), 'stale_result', '成果内容与交回时不一致')
        _need(not row.get('over_budget'), 'over_budget', '成果超出子任务预算，不合并')
        _need(result['id'] not in [m.get('id') for m in rec.get('merged') or []], 'already_merged',
              '成果 {} 已合并过'.format(result['id']))
        now = self._point(rec.get('branch') or 'main')
        _need(now == rec['point'], 'stale_result', '盘面已离开子任务派出时的读点：旧成果不合并')
        body = result.get('body')
        _need(isinstance(body, dict), 'over_scope', '成果须为字典')
        writes = sorted(k for k in body if k in WRITE_KEYS)
        _need(not writes, 'over_scope', '子任务只交回成果，不能要求写入或落子：' + '、'.join(writes))
        _need(body.get('task_id') in (None, task_id), 'over_scope', '成果标的是别的任务')
        kid = access.issue(self.root, rec['session_id'], rec.get('branch') or 'main')
        acts = body.get('actions') or []
        _need(isinstance(acts, list), 'over_scope', 'actions 须为动作名列表')
        bad = [a for a in acts if not access.allowed(self.root, kid, a)['allowed']]
        _need(not bad, 'over_scope', '成果声明了子任务无权的动作：' + '、'.join(map(str, bad)))
        try:
            view = entry.for_model(body, self.root, rec['side'])
        except RoleError as e:
            _refuse('foreign_data', '成果含宿主路径或非本方资料：' + str(e))
        _need(not view.get('withheld'), 'foreign_data',
              '成果含对方、私密或宿主资料（{}），不合并'.format('、'.join(view['withheld'])))
        view.pop('withheld', None)
        if verify is not None:
            try:
                ok = verify(copy.deepcopy(view))
            except RoleError as e:
                _refuse('parent_rejected', '父会话核验不过：' + str(e))
            _need(ok is not False and ok is not None, 'parent_rejected', '父会话核验不过')
        mrec = dict(id=result['id'], by=p['session_id'], at=state._now(), digest=row['digest'])

        def fn(play, w):
            cur = w['slots'].get(CHILD + task_id)
            _need(isinstance(cur, dict) and cur.get('session_id') == rec['session_id'] and cur.get('state') == 'ready',
                  'child_cancelled', '子任务 {} 在合并期间已撤销'.format(task_id))
            _need(result['id'] not in [m.get('id') for m in cur.get('merged') or []], 'already_merged',
                  '成果 {} 已合并过'.format(result['id']))
            cur['merged'] = list(cur.get('merged') or []) + [mrec]
            return w
        self._update('child-merge/' + task_id, fn)
        return dict(task_id=task_id, side=rec['side'], result_id=result['id'], body=view,
                    point=copy.deepcopy(rec['point']), merged_by=p['session_id'])

    # 回收 ----------------------------------------------------------------
    def _end(self, task_id, final, reason, reasons=None):
        """结束一个子任务：宿主侧取消句柄，宿主记录标为 final，删去 sessions.children 中属于它的登记（经
        state.update_state，与宿主记录同一次提交； access 没有删除登记的函数，协调层在这里做）。任意角色可调。"""
        play = self._play(True)
        key = CHILD + task_id
        rec = ledger(play)['slots'].get(key)
        rec = rec if isinstance(rec, dict) else None
        reg = (play['sessions'].get('children') or {}).get(task_id)
        cancelled = None
        if rec and rec.get('state') not in ENDED and rec.get('handle') is not None:
            try:
                self.host.cancel(rec['handle'], reason)
            except Exception:
                pass                 # 宿主已失联时取消可能失败；登记作废照样生效
            cancelled = rec['handle']
        sid = (rec or {}).get('session_id') or (reg.get('id') if isinstance(reg, dict) else None)

        def mine(r, play):
            return isinstance(r, dict) and (rec is None or r.get('id') == rec.get('session_id')
                                            or r.get('epoch') != play['epoch'])

        def fn(play, w):
            cur = w['slots'].get(key)
            if isinstance(cur, dict) and cur.get('state') not in ENDED:
                w['slots'][key] = dict(cur, state=final, ended=state._now(), reason=reason, reasons=list(reasons or []))
            elif not isinstance(cur, dict) and mine((play['sessions'].get('children') or {}).get(task_id), play):
                w['slots'][key] = dict(state=final, who=key, task_id=task_id, session_id=sid, epoch=play['epoch'],
                                       ended=state._now(), reason=reason, reasons=list(reasons or []))
            w['revoked'] = (w['revoked'] + [dict(who=key, session_id=sid, children=[], reason=reason, at=state._now(),
                                                 epoch=play['epoch'])])[-KEEP_SENT:]
            return w

        def extra(play):
            s = copy.deepcopy(play['sessions'])
            kids = s.get('children') or {}
            if not mine(kids.get(task_id), play):
                return None
            del kids[task_id]
            ev = dict(id='child-end-{}-{}-{}'.format(play['epoch'], task_id, uuid.uuid4().hex[:8]),
                      kind='child_reclaimed', task_id=task_id, session_id=sid, state=final, reason=reason,
                      at=state._now())
            return dict(sessions=s, events=[ev])
        play = self._update('child-end/' + task_id, fn, any_role=True, extra=extra)
        cur = ledger(play)['slots'].get(key) or {}
        return dict(task_id=task_id, state=cur.get('state'), session_id=sid, cancelled=cancelled,
                    registered=task_id in (play['sessions'].get('children') or {}))

    def reclaim(self, task_id, reason):
        """回收一个子任务（宿主侧撤销句柄 + 删去 sessions.children 登记 + 宿主记录标 reclaimed）。幂等；
        换角色或换代之后照样可调（不要求本局仍是观察者）。返回 {task_id, state, session_id, cancelled, registered}。"""
        _need(_text(reason), 'bad_caller', '需说明原因')
        play = self._play(True)
        known = CHILD + str(task_id) in ledger(play)['slots'] or task_id in (play['sessions'].get('children') or {})
        _need(known, 'unknown_task', '没有子任务 {}'.format(task_id))
        return self._end(task_id, 'reclaimed', reason)

    def reclaim_all(self, reason, side=None):
        """回收本局（可按阵营）全部未结束的子任务，以及没有宿主记录的残留登记。供父会话失效、换代迁移
        之后清理宿主侧句柄。返回各项 reclaim 的结果列表。"""
        _need(_text(reason), 'bad_caller', '需说明原因')
        play = self._play(True)
        slots = ledger(play)['slots']
        kids = play['sessions'].get('children') or {}
        todo = set()
        for k, r in slots.items():
            if k.startswith(CHILD) and isinstance(r, dict) and r.get('state') not in ENDED \
                    and (side is None or r.get('side') == side):
                todo.add(k[len(CHILD):])
        for t, r in kids.items():
            if side is None or (isinstance(r, dict) and r.get('side') == side):
                todo.add(t)
        return [self._end(t, 'reclaimed', reason) for t in sorted(todo)]
