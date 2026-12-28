"""观察者模式的协调者：登记双方会话、判断下一位收件人、核对双方盘面、在每个玩家回合结束时汇报。

协调者不运行任何一方的循环，不替任何一方作选择，也不读任何一方的私有目录——只读两个席位调度器的
公开状态（时点、盘面指纹、等谁）。截图由宿主生成后交来登记；交不出时留待补图位，不虚构。Python 3.6+。

不缓存整份 play：self.play 每次取用都从磁盘重读；写入一律经 _commit——持锁前重读、按现状
重新计算增量，再用 state.update_state 提交。实例打开时记下代次（epoch、state_id）：换过角色、换过边或 play
重建之后，旧实例的任何写入都整次拒绝（stale_revision），也就不会把旧角色写回。依赖会话登记的写入（register、
recover、confirm_read）另核“本实例上次看到的会话登记”：别处改过登记（换会话、登记子任务）时拒绝一次并刷新视图，
由调用方按新登记重新决定；与登记无关的写入（note、report）不因别处写过而反复过期。

旧门面：finished 一律按  停点记录（roles.dispatch.stop_text → termination.before_dispatch）；会话都由宿主
创建并核验过时 due 走 reporting.due、report 走 （dispatch.publish_slot，不写 shared/observer）。派发与收尾见
roles.dispatch.Dispatcher。

旧调用形态（legacy）只在本代次的会话没有一处由会话宿主建过时可用（host_made 为假，即全部手工登记），返回里一律带
legacy=True。宿主建过会话的对局（哪怕某一席正失联、待补建或被手工换过）：due / report 只走 ；next 不给旧的建议性
路由，会话不齐或混入手工会话时交用户（code=unverified）；手工 register 拒绝（hosted_sessions），补建走 roles.workers。
"""
import copy
import hashlib
import json
import uuid
from pathlib import Path

from . import common_board
from . import entry
from . import state
from . import visibility
from .entry import need, now
from .state import RoleError

REPORT = 'ocs.play.report/1'
HANDOFF = 'ocs.play.handoff/2'
COMMIT_TRIES = 5
KEEP_TICKETS = 20          # 每方保留最近多少张交接票据


def _sid(reg):
    return reg.get('id') if isinstance(reg, dict) else reg


def host_made(play):
    """本代次是否有协调者或分方会话经会话宿主（roles.workers）建过（含后来失联、撤销、被手工换掉的）。
    比 roles.dispatch.hosted 宽：hosted 要求各处此刻都就绪并核验过，才可派发；这里只判断旧的 legacy 路径还能不能用。"""
    w = play.get('workers') or {}
    epoch = play.get('epoch')
    slots = w.get('slots') or {}
    if any(isinstance(slots.get(who), dict) and slots[who].get('epoch') == epoch and slots[who].get('session_id')
           and slots[who].get('state') != 'rejected' for who in ['coordinator'] + list(play.get('sides') or [])):
        return True
    return any(r.get('epoch') == epoch and not str(r.get('who')).startswith('child:') for r in w.get('revoked') or [])


class Observer:
    def __init__(self, project):
        self.root = Path(project).resolve()
        play = entry.permit(self.root, 'dispatch')
        need(play['role'] == 'observer', '本局不是观察者模式')
        self.epoch, self.state_id = play['epoch'], play.get('state_id')
        self._view = self._sessions_key(play)
        self.ws, self.control, self.overview = entry.session_modules()
        self.sess = self.ws.load(self.root)

    # 角色状态：只读取最新、只增量提交 ------------------------------------------------
    @property
    def play(self):
        """本局最新的 play（每次取用都重读）。只供读取：改动它不会落盘，写入经 _commit。"""
        return state.read_state(self.root)

    @staticmethod
    def _sessions_key(play):
        return hashlib.sha256(json.dumps(play.get('sessions'), sort_keys=True, ensure_ascii=False)
                              .encode('utf8')).hexdigest()

    def _current(self, play, sessions):
        """本实例还能不能按这份 play 写：代次未变；sessions=True 时会话登记也须是本实例上次看到的那份。"""
        if play['epoch'] != self.epoch or play.get('state_id') != self.state_id or play.get('role') != 'observer':
            raise RoleError('本观察者实例打开于代次 {}，现为 {}（{} / {}）：换过角色或重建过，整次拒绝；'
                            '须重新打开'.format(self.epoch, play['epoch'], play.get('role'), play.get('side')),
                            'stale_revision', ['epoch'])
        key = self._sessions_key(play)
        if sessions and key != self._view:
            self._view = key           # 拒绝一次并刷新视图：调用方按新登记重新决定，不拿旧判断重放
            raise RoleError('会话登记已在别处改过（换会话或登记了子任务），本次整次拒绝：请按最新登记重新决定',
                            'stale_revision', ['sessions'])

    def _commit(self, what, build, sessions=False):
        """重读 → 核代次 → build(最新 play 的副本) 给出增量 → update_state。并发写入挤掉时按新状态重算，
        最多 COMMIT_TRIES 次；同一次调用的重试共用一个 change_id，不会重复生效。返回提交后的 play。"""
        change = '{}/{}'.format(what, uuid.uuid4().hex)
        for i in range(COMMIT_TRIES):
            play = state.read_state(self.root)
            self._current(play, sessions)
            patch = build(copy.deepcopy(play))
            try:
                new = state.update_state(self.root, play['revision'], play['epoch'], change, patch)
            except RoleError as e:
                if e.code == 'stale_revision' and i < COMMIT_TRIES - 1:
                    continue
                raise
            self._view = self._sessions_key(new)
            return new

    def save(self):
        """旧接口：本类不再整份写回 play。保留为空操作，供外部旧调用不报错。"""
        return None

    @staticmethod
    def _taken(s, skip=None):
        ids = [_sid(s.get('coordinator'))] + [_sid(v) for k, v in s['seats'].items() if k != skip]
        ids += [r.get('id') for r in (s.get('children') or {}).values() if isinstance(r, dict)]
        return [x for x in ids if x]

    # 会话生命周期 ----------------------------------------------------------
    def register(self, who, session_id, seal=None, also=None):
        """登记一个会话。who 是 coordinator 或阵营名。每个位置只登记一次；一方会话须确认拿到的是同一份启动成果。

        also：宿主层（roles.workers）用的回调 also(最新 play) → 追加的增量（如宿主句柄与确认），与登记同一次提交。
        不带 also 是手工登记：会话经宿主建过的对局拒绝（hosted_sessions）。"""
        need(isinstance(session_id, str) and session_id.strip(), '需给出会话标识')

        def build(play):
            if also is None and host_made(play):
                raise RoleError('本局会话由会话宿主创建：不收手工登记，缺的席位经 roles.workers.Workers 补建',
                                'hosted_sessions', [str(who)])
            s = play['sessions']
            need(session_id not in self._taken(s), '这个会话已登记在别的位置：协调者不能代持席位，一个会话也不能兼两方')
            if who == 'coordinator':
                need(s['coordinator'] is None, '协调者已登记')
                s['coordinator'] = session_id
            else:
                need(who in s['seats'], '没有这个席位：' + str(who))
                need(s['seats'][who] is None, '{} 的会话已登记，不重复创建；失联时用 recover'.format(who))
                need(play['assembled'].get(who, {}).get('ok'), '{} 的席位没有装配成功，先 repair'.format(who))
                need(seal == play['startup']['seal'], '{} 确认的启动版本与本局不符'.format(who))
                s['seats'][who] = dict(id=session_id, ready=now(), read=None)
            patch = dict(sessions=s)
            if also:
                patch.update(also(play))
            return patch
        self._commit('observer-register/' + str(who), build, sessions=True)
        return self.sessions()

    def recover(self, side, session_id, reason, also=None):
        """一方会话（或协调者，side='coordinator'）失联后换一个新会话接手。旧会话作废，席位里的恢复点不变；
        旧会话派出的子任务随父会话一并失效（roles.access 按父会话现行登记核对）。also 同 register。"""
        need(isinstance(session_id, str) and session_id.strip(), '需给出会话标识')

        def build(play):
            s = play['sessions']
            need(reason, '需说明原因')
            if side == 'coordinator':
                need(s.get('coordinator'), '协调者还没有登记过会话')
                old = _sid(s['coordinator'])
                need(session_id not in self._taken(s), '需换一个新的会话')
                s['coordinator'] = session_id
            else:
                need(side in s['seats'] and s['seats'][side], '该方还没有登记过会话')
                old = _sid(s['seats'][side])
                need(session_id not in self._taken(s, skip=side) and session_id != old, '需换一个新的会话')
                s['seats'][side] = dict(id=session_id, ready=now(), read=None)
            ev = dict(id='session-replaced/{}/{}'.format(side, session_id), at=now(), kind='session_replaced',
                      side=side, old=old, reason=reason)
            patch = dict(sessions=s, events=[ev])
            if also:
                patch.update(also(play))
            return patch
        self._commit('observer-recover/' + str(side), build, sessions=True)
        return self.sessions()

    def repair(self, side):
        """重新装配上次失败的一方；已建成的一方不动。"""
        a = self.play['assembled']
        need(side in a and not a[side]['ok'], '该方席位已装配')
        self._current(state.read_state(self.root), False)
        try:
            got = dict(ok=True, created=self.control.assemble(self.root, side)['created'])
        except Exception as e:
            got = dict(ok=False, error=str(e))

        def build(play):
            need(not play['assembled'].get(side, {}).get('ok'), '该方席位已由别处装配')
            return dict(assembled=dict(play['assembled'], **{side: got}))
        self._commit('observer-repair/' + side, build)
        return got

    def sessions(self):
        play = self.play
        self._view = self._sessions_key(play)
        s = play['sessions']
        return dict(coordinator=s['coordinator'], seats=s['seats'],
                    ready=bool(s['coordinator']) and all(s['seats'].values()))

    # 公开状态 --------------------------------------------------------------
    def seat(self, side):
        st = self.overview.seat_status(self.root, self.sess, side)
        sch = st.get('scheduler') or {}
        return dict(side=side, assembled=st['assembled'], run_state=st['run_state'], next=st.get('next'),
                    clock=sch.get('clock'), snapshot=sch.get('snapshot'), pending=bool(sch.get('pending')),
                    stopped=sch.get('stopped'), frozen=sch.get('frozen'), problems=st['problems'])

    def board(self):
        """双方是否在同一盘面、同一时点。不一致时不派发任何行动。"""
        seats = {s: self.seat(s) for s in self.play['sides']}
        a, b = (seats[s] for s in self.play['sides'])
        problems = [s + '：' + p for s in seats for p in seats[s]['problems']]
        if not (a['assembled'] and b['assembled']):
            problems.append('有席位尚未装配')
        elif a['snapshot'] != b['snapshot']:
            problems.append('双方登记的盘面不是同一份')
        elif a['clock'] != b['clock']:
            problems.append('双方时点不同：{} 与 {}'.format(a['clock'], b['clock']))
        return dict(ok=not problems, problems=problems, clock=a['clock'], snapshot=a['snapshot'], seats=seats)

    def sop(self):
        return self.ws.sop_rows(self.sess, self.root)

    def row(self, clock):
        rows = self.sop()
        return next((r for r in rows if int(r['sop']) == int(clock['sop'])), None)

    def owner(self, clock):
        """(玩家回合归属, 当前行动方)。两者分开：反应阶段的行动方不是回合的主人。"""
        r = self.row(clock)
        first = clock.get('first')
        if r is None or first is None:
            return None, None
        other = next(s for s in self.play['sides'] if s != first)
        pick = lambda v: first if v == 'first' else other if v == 'second' else None
        return pick(r['turn_owner']), pick(r['segment_actor'])

    def next(self):
        """下一位收件人。返回 to：阵营名、public（公共事务，由唯一入口处理）、user、sync、recover。

        会话都由宿主（roles.workers）创建并核验过时，按  commit.current_right 路由（roles.dispatch.route）：
        先手未定、待补同步、冻结时不默认任何一方，公共事务 handler 恒为 None，结果带 dispatch=True 才可派发。
        全部手工登记（旧调用形态）时走下面的旧建议性路由，结果标 legacy=True、dispatch=False：只供查看，不能据此派发
        或取得行动权（read_ok 对手工登记恒回 not_sent）。宿主建过会话而此刻不齐、或混入手工会话的对局不给路由
        建议：to=user、code=unverified（同样标 legacy=True、dispatch=False）。"""
        from roles import dispatch
        play = self.play
        if dispatch.hosted(play):
            return dispatch.route(self.root)
        if host_made(play):
            return dict(to='user', code='unverified', legacy=True, dispatch=False,
                        reason='本局会话由会话宿主创建，现有席位未就绪或被手工换过：先经 roles.workers 补建，不给派发建议')
        return dict(self._legacy_next(), legacy=True, dispatch=False)

    def _legacy_next(self):
        """旧的建议性路由（兼容旧调用形态）：按两席调度器的公开状态与时序表判断，不经 。"""
        b = self.board()
        s = self.sessions()
        if not s['ready']:
            return dict(to='user', reason='会话尚未全部就绪', sessions=s)
        if not b['ok']:
            return dict(to='user', reason='双方盘面或时点不一致，需要裁定', problems=b['problems'])
        done = self.finished(b)
        if done:
            return dict(to='user', reason=done, clock=b['clock'])
        owner, actor = self.owner(b['clock'])
        waiting = {side: st['next'] for side, st in b['seats'].items()}
        # 有待决事项的一方优先：答复后回到原来没做完的事
        for side, st in b['seats'].items():
            if st['pending'] and (st['next'] or {}).get('who') in ('model', 'harness', side):
                return dict(to=side, reason='待决事项', turn_owner=owner, actor=actor, clock=b['clock'], waiting=waiting)
        if actor is None:
            r = self.row(b['clock'])
            return dict(to='public', reason='公共事务或先手未定：{}'.format(r['segment'] if r else '?'),
                        handler=self._legacy_handler(), turn_owner=owner, clock=b['clock'], waiting=waiting)
        return dict(to=actor, reason='当前行动方', turn_owner=owner, actor=actor, clock=b['clock'], waiting=waiting,
                    sleep=[x for x in self.play['sides'] if x != actor])

    def public_handler(self):
        """公共事务（天气、先手、推进）不归任何一方：经  的公共入口键只执行一次（commit.submit_once 按键去重），
        双方席位各自提交自己调度器发出的同一公共指令，后到的拿原回执。返回 None。
        （起不再固定交给阵营列表第一方；旧调用形态的兼容值见 _legacy_handler。）"""
        return None

    def _legacy_handler(self):
        """仅供手工登记的旧建议性路由（_legacy_next）保留旧字段值：阵营列表第一方。不用于派发，待 删除。"""
        return self.play['sides'][0]

    def finished(self, board):
        """是否已到停点（兼容入口，）：不再只看 until 和报告份数，按停点记录（宿主派发时存下的那份；
        手工登记或尚未启动时按 play.until 与入场时点现编）走 termination.before_dispatch——默认停在入场回合结算之后，
        时点越过目标回合即停，席位停下、报告份数（reporting.counts）都按  的顺序核。到停点返回说明，未到返回 None。"""
        from roles import dispatch
        return dispatch.stop_text(self.root, board)


    # 每次 handoff 都在 play['handoffs'][阵营] 里发一张票据：绑定 session_id、epoch、state_id、side、共同盘面读点

    # 可见事件的编号与摘要；read_point 是这些内容的摘要，只是其中一个校验字段。票据里只存编号与摘要，不存事件正文
    # （play.json 不是分方私有的）。confirm_read 逐项对照已发票据：从未发出的读点、发给别方或旧会话的读点、
    # 已被新票据取代的读点、共同盘面已前进（哪怕只差一个事件）的读点一律拒绝。经宿主（roles.workers）投递的
    # 票据另记投递 ID；行动权（right_for）只认已投递、已确认、仍与共同盘面一致的读点。
    def _seat_reg(self, play, side):
        s = play['sessions']['seats'].get(side) if side in play['sessions']['seats'] else None
        if not s:
            raise RoleError('{} 的会话未登记'.format(side), 'not_registered', [str(side)])
        return s

    def _board_point(self, full=False):
        """共同盘面的现行读点。待补同步或不可用时不交接、不确认。返回 (point, views)；
        full=True 时另返回停在对方环节等交回的席位（ deferred）集合。"""
        r = common_board.current_point(self.root)
        if r['status'] == 'blocked':
            raise RoleError('共同盘面不可用，不能交接：' + '；'.join(p['text'] for p in r['problems']),
                            'board_blocked', [p['text'] for p in r['problems']])
        if r['status'] != 'ok':
            raise RoleError('有已确认但未同步的结果，先补同步再交接：' + '；'.join(x['reason'] for x in r['sync']),
                            'board_sync', [x['reason'] for x in r['sync']])
        if full:
            return r['point'], r.get('views') or {}, {d['target'] for d in r.get('deferred') or []}
        return r['point'], r.get('views') or {}

    @staticmethod
    def _seats_fit(board, point, deferred):
        """各席与共同盘面读点相符：同刻；盘面指纹相同，或该席停在对方环节等交回（ deferred，环节结束时一并交回）。"""
        for side, st in board['seats'].items():
            if not st['assembled'] or st['problems'] or not common_board.same_moment(st['clock'], point['clock']):
                return False
            if st['snapshot'] != point['snapshot'] and side not in deferred:
                return False
        return True

    @staticmethod
    def _same_point(a, b):
        keys = ('snapshot', 'event_seq', 'pending_actor')
        return all((a or {}).get(k) == (b or {}).get(k) for k in keys) and \
            common_board.same_clock((a or {}).get('clock'), (b or {}).get('clock'))

    @staticmethod
    def _tickets(play, side):
        return list(((play.get('handoffs') or {}).get(side)) or [])

    def _last_read_seq(self, play, side, session_id):
        """本会话上次确认的读点的 event_seq；没有确认过返回 None（交接从起点给）。"""
        got = [t['point']['event_seq'] for t in self._tickets(play, side)
               if t.get('session_id') == session_id and t.get('state') == 'confirmed' and t.get('epoch') == play['epoch']]
        return max(got) if got else None

    def _handoff_events(self, play, side, events, point, session_id):
        """只给已核实、对该方可见的事件。events 省略时取共同盘面上本会话上次确认之后的已确认事件。
        宿主交来的事件须指向共同盘面上已核实的事件（seq），并带明确的 visible_to；缺可见范围不默认公开，整次拒绝。"""
        through = point['event_seq']
        board = {e['seq']: e for e in common_board.confirmed_events(self.root, through=through)}
        if events is None:
            after = self._last_read_seq(play, side, session_id)
            rows = [e for s, e in sorted(board.items()) if after is None or s > after]
        else:
            rows = []
            for e in events:
                if not isinstance(e, dict) or not e.get('visible_to'):
                    raise RoleError('交接事件缺可见范围（visible_to）：不默认公开，整次拒绝', 'no_visibility',
                                    [str(e)[:80]])
                seq = e.get('seq', e.get('event_seq'))
                ref = board.get(seq) if isinstance(seq, int) else None
                if ref is None:
                    raise RoleError('交接事件 {} 不在共同盘面的已确认事件里（至 {}）'.format(seq, through),
                                    'unverified_event', [str(seq)])
                if e['visible_to'] != ref['visible_to']:
                    raise RoleError('交接事件 {} 的可见范围 {} 与共同盘面登记的 {} 不符'.format(
                        seq, e['visible_to'], ref['visible_to']), 'visibility_mismatch', [str(seq)])
                rows.append(dict(e, seq=seq, visible_to=ref['visible_to'], verified=ref['verified']))
        unverified = [e['seq'] for e in rows if not e.get('verified')]
        if events is not None and unverified:
            raise RoleError('交接事件未经回执核验：{}'.format(unverified), 'unverified_event', [str(x) for x in unverified])
        rows = [e for e in rows if e.get('verified')]
        return visibility.for_viewer(rows, side), unverified

    def handoff(self, side, events=None):
        """给一方的交接：共同盘面读点、该方记忆读点和该方可见的已核实事件，并发一张绑定当前会话与代次的票据。
        接收方确认读点（confirm_read）后才行动。同一会话、同一读点、同样内容的重复交接返回同一张票据。

        events：省略时取共同盘面上的已确认事件（本会话上次确认之后）；宿主给出时每条须带 seq（共同盘面事件号）
        和 visible_to，且与共同盘面登记一致。返回交接正文（含 ticket、read_point）。"""
        b = self.board()
        if not b['ok']:

            try:
                point, _, deferred = self._board_point(full=True)
            except RoleError:
                deferred, point = None, None
            need(deferred and self._seats_fit(b, point, deferred), '盘面不一致，不能交接：' + '；'.join(b['problems']))
        play = state.read_state(self.root)
        self._current(play, False)
        reg = self._seat_reg(play, side)
        point, views, deferred = self._board_point(full=True)
        if not self._seats_fit(b, point, deferred):
            raise RoleError('席位盘面与共同盘面读点不一致，不能交接', 'board_sync', ['seats', 'board'])
        view = views.get(side) or {}
        visible, withheld = self._handoff_events(play, side, events, point, reg['id'])
        body = dict(schema=HANDOFF, game_id=play['game_id'], branch=point['branch'], seal=point.get('seal'),
                    to=side, session_id=reg['id'], epoch=play['epoch'], clock=point['clock'],
                    snapshot=point['snapshot'], event_seq=point['event_seq'], pending_actor=point['pending_actor'],
                    memory=dict(event_seq=view.get('event_seq'), read=view.get('memory')), events=visible)
        rp = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode('utf8')).hexdigest()[:16]
        ticket = dict(id='hf-{}-{}'.format(rp, uuid.uuid4().hex[:8]), read_point=rp, side=side, session_id=reg['id'],
                      epoch=play['epoch'], state_id=play.get('state_id'), game_id=play['game_id'],
                      point=dict(point), memory=body['memory'], events=[e.get('id', e.get('seq')) for e in visible],
                      withheld=withheld, digest=hashlib.sha256(json.dumps(visible, sort_keys=True, ensure_ascii=False)
                                                               .encode('utf8')).hexdigest(),
                      state='issued', issued=now(), delivery=None)
        out = {}

        def build(play):
            reg2 = self._seat_reg(play, side)
            need(reg2['id'] == reg['id'], '交接期间 {} 换了会话：请按新登记重新交接'.format(side))
            tickets = self._tickets(play, side)
            same = next((t for t in tickets if t['read_point'] == rp and t['session_id'] == reg['id']
                         and t['epoch'] == play['epoch'] and t['state'] in ('issued', 'sent', 'confirmed')), None)
            if same:
                out.update(same)
                return {}
            for t in tickets:
                if t['state'] in ('issued', 'sent'):
                    t['state'], t['superseded_by'] = 'superseded', ticket['id']
            tickets = (tickets + [ticket])[-KEEP_TICKETS:]
            out.update(ticket)
            return dict(handoffs=dict(play.get('handoffs') or {}, **{side: tickets}))
        self._commit('observer-handoff/' + str(side), build)
        return dict(body, ticket=out['id'], read_point=out['read_point'])

    def delivered(self, side, ticket_id, delivery):
        """宿主（roles.workers）把交接正文投递出去后登记投递：投递记录须是该票据会话在本代次的宿主投递
        （play['workers'] 里有 id 为票据号、delivery_id 一致的发送记录）。返回更新后的票据。"""
        out = {}

        def build(play):
            t = next((x for x in self._tickets(play, side) if x['id'] == ticket_id), None)
            if t is None:
                raise RoleError('没有发给 {} 的票据 {}'.format(side, ticket_id), 'unknown_read_point', [str(ticket_id)])
            rec = self._host_slot(play, side)
            sent = [r for r in (rec or {}).get('sent') or [] if r.get('id') == ticket_id]
            ok = rec and rec.get('session_id') == t['session_id'] and (delivery or {}).get('session_id') == t['session_id'] \
                and any(r.get('delivery_id') == (delivery or {}).get('delivery_id') for r in sent)
            if not ok:
                raise RoleError('投递记录与票据不符：不是该票据会话的宿主投递', 'not_sent', [str(ticket_id)])
            if t['state'] == 'issued':
                t['state'] = 'sent'
            t['delivery'] = dict(id=ticket_id, delivery_id=delivery.get('delivery_id'), at=delivery.get('at'))
            out.update(t)
            return dict(handoffs=play['handoffs'])
        self._commit('observer-delivered/' + str(side), build)
        return out

    @staticmethod
    def _host_slot(play, side):
        rec = ((play.get('workers') or {}).get('slots') or {}).get(side)
        return rec if isinstance(rec, dict) and rec.get('epoch') == play['epoch'] else None

    def _check_ticket(self, play, side, t, session_id, point):
        """一张票据此刻还算不算该方当前会话的有效读点。返回 (code, 原因)；有效时 code 为 None。"""
        reg = play['sessions']['seats'].get(side)
        if not reg or reg.get('id') != session_id:
            return 'stale_session', '不是 {} 当前登记的会话：旧会话的答复不再生效'.format(side)
        if t is None:
            return 'unknown_read_point', '这个读点从未发给 {}（或已过期清除）'.format(side)
        if t['side'] != side or t['session_id'] != session_id:
            return 'wrong_ticket', '这个读点是发给 {} 的会话 {} 的'.format(t['side'], t['session_id'])
        if t['epoch'] != play['epoch'] or t.get('state_id') != play.get('state_id') or t['game_id'] != play['game_id']:
            return 'stale_ticket', '这个读点发于代次 {}，现为 {}'.format(t['epoch'], play['epoch'])
        if t['state'] == 'superseded':
            return 'stale_ticket', '这个读点已被新交接 {} 取代'.format(t.get('superseded_by'))
        rec = self._host_slot(play, side)
        if rec and rec.get('session_id') == session_id and rec.get('state') == 'ready' and not t.get('delivery'):
            return 'not_sent', '这个读点没有经宿主实际投递给 {}'.format(side)
        if not self._same_point(t['point'], point):
            return 'stale_point', '共同盘面已从事件 {} 前进到 {}：读点过期，须重新交接'.format(
                t['point']['event_seq'], point['event_seq'])
        return None, None

    def confirm_read(self, side, read_point, session_id):
        """接收方确认读到了交接。逐项对照已发票据（席位、读点、会话、代次、共同盘面读点与事件序号、投递记录），
        任何一项不符都整次拒绝，什么也不登记。返回该方的会话登记（read 为已确认的读点）。"""
        out = {}
        self._current(state.read_state(self.root), False)      # 旧实例（换过角色）先整次拒绝
        point, views = self._board_point()

        def build(play):
            mine = list(reversed(self._tickets(play, side)))        # 同一读点重发过时取最新一张
            t = next((x for x in mine if x['read_point'] == read_point and x['session_id'] == session_id), None) \
                or next((x for x in mine if x['read_point'] == read_point), None)
            if t is None:
                # 发给别方的读点：拿来冒认也只报“未发给本方”
                t = next((x for s in (play.get('handoffs') or {}) if s != side
                          for x in self._tickets(play, s) if x['read_point'] == read_point), None)
            code, why = self._check_ticket(play, side, t, session_id, point)
            if code:
                raise RoleError(why, code, [str(side), str(read_point)])
            mem = (views.get(side) or {}).get('memory')
            if t['memory'].get('read') != mem:
                raise RoleError('{} 的记忆读点已变：须重新交接'.format(side), 'stale_point', [str(side)])
            t['state'], t['confirmed'] = 'confirmed', now()
            s = play['sessions']['seats'][side]
            s['read'] = dict(point=read_point, ticket=t['id'], event_seq=t['point']['event_seq'],
                             snapshot=t['point']['snapshot'], epoch=t['epoch'],
                             delivery=(t.get('delivery') or {}).get('delivery_id'), at=t['confirmed'])
            out.update(s)
            return dict(sessions=play['sessions'], handoffs=play['handoffs'])
        self._commit('observer-read/' + str(side), build)
        return out

    def read_ok(self, side):
        """该方当前会话已确认的读点是否仍然有效：已投递、已确认、会话与代次未变、与共同盘面现行读点一致。
        不抛错，返回 dict(ok, code, reason, ticket)。"""
        play = self.play
        try:
            point, _ = self._board_point()
        except RoleError as e:
            return dict(ok=False, code=e.code, reason=str(e), ticket=None)
        reg = play['sessions']['seats'].get(side)
        read = (reg or {}).get('read') or {}
        if reg and not read.get('ticket'):
            return dict(ok=False, code='unconfirmed', reason='{} 的当前会话还没有确认过读点'.format(side), ticket=None)
        t = next((x for x in self._tickets(play, side) if x['id'] == read.get('ticket')), None)
        code, why = self._check_ticket(play, side, t, (reg or {}).get('id'), point)
        if code is None and t['state'] != 'confirmed':
            code, why = 'unconfirmed', '{} 还没有确认这个读点'.format(side)
        if code is None and not t.get('delivery'):
            code, why = 'not_sent', '{} 的读点没有宿主投递记录：手工登记的会话不能取得行动权'.format(side)
        return dict(ok=code is None, code=code, reason=why, ticket=t and t['id'])

    def right_for(self, side, kind='act', previous=None):
        """该方此刻能否凭已确认的读点取得行动权：先核读点（read_ok），再按  的 action_right / authorize 核行动权。
        不通过抛 RoleError；通过返回 authorize 的结果另加 ticket。"""
        r = self.read_ok(side)
        if not r['ok']:
            raise RoleError('{} 不能取得行动权：{}'.format(side, r['reason']), r['code'], [str(side)])
        right = common_board.action_right(self.root, previous=previous)
        got = common_board.authorize(right, side, kind)
        return dict(got, ticket=r['ticket'])

    # 汇报 ------------------------------------------------------------------
    def boundaries(self):
        """每个玩家回合的末节点（清理环节）和只记事件、不汇报的反应节点。取自本局的时序表。"""
        rows = self.sop()
        return dict(report=[int(r['sop']) for r in rows if r['segment'] == 'cleanup'],
                    events_only=[int(r['sop']) for r in rows if r['segment'].startswith('reaction')])

    def due(self):
        """已完成但还没汇报的玩家回合。
        会话经宿主建过时走  reporting.due（槽位只按共同盘面历史边界取证，不按当前时点推算）；
        全部手工登记（旧调用形态）照旧按双方盘面与当前时点推算，各项带 legacy=True；中途入局的局不列入局前已结束的
        玩家回合（以共同盘面基线的时点为准，基线还没建立时取登记的入场时点 opening.entered）。"""
        from roles import reporting
        if host_made(self.play):
            return reporting.due(self.root)
        b = self.board()
        if not b['ok'] or not b['clock']:
            return []
        ends = self.boundaries()['report']
        turn, sop = b['clock']['turn'], b['clock']['sop']
        start = (self.sess.get('start') or {}).get('turn', 1)
        done = [(t, n + 1, node) for t in range(start, turn + 1) for n, node in enumerate(ends)
                if t < turn or sop > node]
        came = (common_board.baseline(self.root) or {}).get('clock') or (self.play.get('opening') or {}).get('entered')
        if came:                                  # 入局时已越过该回合的清理节点：那个玩家回合不在本局记录里
            done = [x for x in done if (x[0], x[2]) >= (came['turn'], came['sop'])]
        have = {r['key'] for r in self.play['reports']}
        out = []
        for t, half, node in done:
            key = '{}/main/T{}/P{}'.format(self.play['game_id'], t, half)
            if key not in have:
                out.append(dict(key=key, game_turn=t, player_turn=half, node=node, snapshot=b['snapshot'],
                                legacy=True))
        return out

    def note(self, event):
        """反应阶段和临时待决只记事件，不单独汇报。"""
        need(event.get('text'), '事件需有内容')
        item = dict(event, at=now())
        item.setdefault('id', 'note/' + uuid.uuid4().hex)     # 按 ID 去重追加：同文同秒的两条记事不被并掉
        self._commit('observer-note', lambda play: dict(events=[item]))

    def report(self, key, player=None, actions=None, changes=None, next_actor=None, analysis='', images=(),
               image_pending=()):
        """登记一份玩家回合短报并写成文件。同一个玩家回合只报一次。

        actions：{阵营: [已发生的行动]}，双方都要有（可以为空表）；changes：关键地域与资产变化；
        analysis：一两句有依据的分析，与事实分开；images：[{file, viewer, clock, event}]，viewer 须为 public。

        会话经宿主建过时不再写 shared/observer（双方可读，visibility.audit 报泄露），改走 ：
        事实一律取共同盘面上该槽位范围内经回执核验的已确认事件（dispatch.publish_slot → reporting.publish，
        出图待补不阻塞，保存在 observer/<视角>/reports）；调用方自填的 actions / changes / images 不能当作已确认事实，
        给了非空内容就整次拒绝（legacy_facts）。返回  的各视角结果另加 continue_without_confirmation。
        全部手工登记（旧调用形态）照旧，正文与返回带 legacy=True。
        """
        from roles import dispatch
        if host_made(self.play):
            filled = [k for k, v in (('actions', [x for v in (actions or {}).values() for x in (v or [])]),
                                     ('changes', changes), ('images', images), ('image_pending', image_pending),
                                     ('analysis', analysis)) if v]
            if filled:
                raise RoleError('宿主派发的对局里短报事实只取共同盘面的已确认事件，不收自填的 {}：改用 reporting.publish '
                                '（分析须带依据）'.format('、'.join(filled)), 'legacy_facts', filled)
            out = dispatch.publish_slot(self.root, key)
            return dict(key=key, results=out, continue_without_confirmation=True)
        entry.permit(self.root, 'report')
        slot = next((d for d in self.due() if d['key'] == key), None)
        need(slot, '这个玩家回合不在待报之列（未完成、盘面未核实或已经报过）')
        need(player in self.play['sides'] and next_actor in self.play['sides'] + ['public', 'none'], '行动方须为本局阵营')
        need(isinstance(actions, dict) and set(actions) == set(self.play['sides'])
             and all(isinstance(v, list) for v in actions.values()), 'actions 须按双方分列')
        need(isinstance(changes, list), 'changes 须为列表')
        need(len([x for x in analysis.replace('！', '。').replace('？', '。').split('。') if x.strip()]) <= 2, '分析至多两句')
        shots = []
        for img in images:
            f = Path(img.get('file', ''))
            need(f.is_file(), '截图文件不存在：' + str(f) + '。交不出图时列入 image_pending，不要虚构')
            need(img.get('viewer') == 'public', '汇报用图只能是公开视角：检查暗子、私有标记、聊天和侧栏')
            need(img.get('clock') and img.get('event'), '每张图须绑定时点和事件')
            shots.append(dict(file=str(f.resolve()), viewer='public', clock=img['clock'], event=img['event'],
                              sha256=hashlib.sha256(f.read_bytes()).hexdigest()))
        body = dict(schema=REPORT, key=key, game_turn=slot['game_turn'], player_turn=slot['player_turn'],
                    player=player, snapshot=slot['snapshot'], facts=dict(actions=actions, changes=changes),
                    next_actor=next_actor, analysis=analysis, images=shots, image_pending=list(image_pending),
                    at=now(), audience='user', note='观察者汇报，不得交给任何一方会话', legacy=True)
        folder = self.root / 'shared' / 'observer'
        folder.mkdir(parents=True, exist_ok=True)
        name = key.split('/', 2)[2].replace('/', '-')
        (folder / (name + '.json')).write_text(json.dumps(body, ensure_ascii=False, indent=1), 'utf8')
        (folder / (name + '.md')).write_text(self.text(body), 'utf8')
        row = dict(key=key, at=body['at'], file=str(folder / (name + '.json')), image_pending=len(body['image_pending']),
                   legacy=True)

        def build(play):
            need(not host_made(play), '本局会话已改由会话宿主创建：旧汇报不再登记')
            need(key not in {r['key'] for r in play['reports']}, '这个玩家回合已经报过')
            return dict(reports=[row])
        self._commit('observer-report/' + key, build)
        return dict(body, file=str(folder / (name + '.md')), continue_without_confirmation=True)

    @staticmethod
    def text(r):
        lines = ['# 第 {} 游戏回合 · {} 的玩家回合'.format(r['game_turn'], r['player']), '']
        for side, acts in r['facts']['actions'].items():
            lines.append('**{}**：{}'.format(side, '；'.join(acts) if acts else '无行动'))
        lines += ['', '**变化**：' + ('；'.join(r['facts']['changes']) or '无'), '',
                  '**下一行动方**：' + r['next_actor']]
        if r['analysis']:
            lines += ['', '**分析（推断）**：' + r['analysis']]
        for img in r['images']:
            lines += ['', '![{}]({})'.format(img['event'], img['file'])]
        for p in r['image_pending']:
            lines += ['', '（待补图：{}）'.format(p)]
        return '\n'.join(lines) + '\n'

    def status(self):
        return dict(sessions=self.sessions(), board=self.board(), next=self.next(), due=self.due(),
                    legacy=not host_made(self.play), reports=len(self.play['reports']), events=len(self.play['events']))
