"""共同盘面：按对局和分支维护唯一的已核实盘面索引。

索引记下：已核实的盘面指纹与时点、已确认事件的顺序（event_seq）、各事件对应的执行账位置
（席位调度库 seq、指令 ID）和存档、各方的已同步位置（分方视角可有不同的记忆读点）。
索引由宿主持有，存在 <对局>/roles/board/<branch>.json，不并入 session.json、play.json 或模型答复。

规则：
  - 首次进入时核对双方起点：每个代管席位的起始盘面都须是会话绑定的起点存档；没有起点不建索引、不推进。
  - 同一时点出现两份对不上的盘面（双方各执一份、又证明不了谁是谁的后续）不推进。
  - 中途入局（正式行为）：各席现状都不在登记的起点上、也没有从起点来的回执链时，只要各席盘面与时点一致（单席即该席现状）
    就以当前盘面为基线（baseline），不要求此前的回执或历史；会话起点本身就在中途（entry.enter 的 start）时起点即基线。
    之后的事件从基线往后编号。各席不一致则阻塞，逐席列出盘面、时点、先手和待决，不采用其中一方。
  - 能证明一方只是漏同步（它的盘面是索引里较早的已核实点，或另一方的执行账里有从它的盘面
    一路确认到新盘面的回执链）时，返回 status='sync' 并列出补同步项，优先补同步而不是报冲突。

本模块建立索引和判断，并按共同盘面计算行动权（，见“行动权”一节；单席配置下没有席位的一方算外部方）；补同步的执行、串行提交不在这里。
append_event / mark_synced 是给它们用的底层写入口。
的只读历史接口在文件末段：point_at（按 event_seq 取历史读点）、confirmed_events（按范围列已确认事件）、
boundaries（每个已完成清理的边界读点，供  取证）；冻结与当前可恢复点在 roles/commit.py。Python 3.6+。
"""
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for extra in (str(ROOT), str(ROOT / 'session')):
    if extra not in sys.path:
        sys.path.append(extra)

from roles.state import RoleError        # noqa: E402

SCHEMA = 'ocs.board/1'


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S')


def modules():
    import workspace as ws
    import control
    return ws, control


# 索引文件 ---------------------------------------------------------------
def board_file(project, branch='main'):
    return Path(project).resolve() / 'roles' / 'board' / (branch + '.json')


def read_index(project, branch='main'):
    f = board_file(project, branch)
    return json.loads(f.read_text('utf8')) if f.is_file() else None


class _Lock:
    """索引写入的进程间互斥：独占创建锁文件，拿不到就等一会儿，超时拒绝。"""

    def __init__(self, path, wait=5.0):
        self.path, self.wait, self.fd = Path(str(path) + '.lock'), wait, None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        end = time.time() + self.wait
        while True:
            try:
                self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except FileExistsError:
                if time.time() > end:
                    raise RoleError('共同盘面索引正被另一进程写入：' + str(self.path), 'board_busy')
                time.sleep(0.02)

    def __exit__(self, *a):
        os.close(self.fd)
        try:
            os.unlink(str(self.path))
        except OSError:
            pass


def write_index(project, branch, idx, expected_revision):
    """带版本核对的整份写入。expected_revision 为 None 表示新建（文件须不存在）。返回新 revision。"""
    f = board_file(project, branch)
    with _Lock(f):
        cur = json.loads(f.read_text('utf8')) if f.is_file() else None
        got = None if cur is None else cur.get('revision')
        if got != expected_revision:
            raise RoleError('共同盘面索引已被更新（现为 {}，预期 {}），请重新读取'.format(got, expected_revision),
                            'stale_board')
        idx = dict(idx, revision=0 if expected_revision is None else expected_revision + 1, updated=now())
        tmp = f.with_name(f.name + '.tmp')
        tmp.write_text(json.dumps(idx, ensure_ascii=False, indent=1), 'utf8')
        os.replace(str(tmp), str(f))
    return idx


# 时点 -------------------------------------------------------------------
def same_clock(a, b):
    a, b = a or {}, b or {}
    return (a.get('turn'), a.get('sop'), a.get('first')) == (b.get('turn'), b.get('sop'), b.get('first'))


def same_moment(a, b):
    """同刻：同一游戏回合的同一节点（先手是否已定不论）。"""
    a, b = a or {}, b or {}
    return (a.get('turn'), a.get('sop')) == (b.get('turn'), b.get('sop'))


def not_after(a, b):
    """时点 a 不晚于 b。a 已定先手而 b 未定、或两者先手不同时视为不可比（返回 False）。"""
    a, b = a or {}, b or {}
    if (a.get('turn'), a.get('sop')) > (b.get('turn'), b.get('sop')):
        return False
    return a.get('first') in (None, b.get('first'))


# 读席位 -----------------------------------------------------------------
def managed_sides(sess):
    return [s for s in sess.get('sides') or [] if ((sess.get('seats') or {}).get(s) or {}).get('control') == 'harness']


def start_point(project, sess):
    """会话绑定的起点存档。没有就返回 None。"""
    ws, _ = modules()
    b = (sess.get('bindings') or {}).get('start_vsav') or {}
    if not b.get('sha256'):
        return None
    st = sess.get('start') or {}
    return dict(snapshot=b['sha256'], path=str(ws.resolve(project, b['path'])) if b.get('path') else None,
                clock=dict(turn=st.get('turn', 1), sop=st.get('sop', 0), first=st.get('first')))


def _receipt_nature(ins, r):
    """一份席位回执的性质（补登时定可见性用）：public 表示公共事务（推进、天气等公共入口的事），其余是该席自己的行动；
    from_clock / clock 是执行前后的时点。日志里找不到原指令时只按指令号认推进，时点记 None。"""
    ins = ins or {}
    kind = ins.get('kind') or str(r.get('id') or '').split('-')[-1]
    at = dict(ins['clock']) if isinstance(ins.get('clock'), dict) else None
    if kind == 'ADVANCE':
        to = dict(ins['to']) if isinstance(ins.get('to'), dict) else None
    else:
        to = at and dict(at, **({'first': r['first']} if r.get('first') else {}))
    return dict(kind=kind, public=bool(kind == 'ADVANCE' or ins.get('weather') or ins.get('public')),
                from_clock=at, clock=to)


def seat_view(project, sess, side, branch='main'):
    """一个席位的公开状态和执行账：现盘面、时点、待决、调度库 seq、起始盘面、已确认回执链。只读。"""
    ws, control = modules()
    p = ws.layout(project, sess, side, branch)
    if not p['run'].is_file():
        return dict(side=side, assembled=False)
    with control.Seat(project, side, branch) as seat:
        sch = seat.open()
        s, seq, rows = json.loads(json.dumps(sch.s)), sch.seq, sch.journal(10 ** 6)
    init = next((r['body'] for r in rows if r['kind'] == 'init'), None) or {}
    receipts, asked = [], {}
    for r in rows:
        b = r['body']
        if r['kind'] == 'instruction' and isinstance(b, dict):
            asked[b.get('id')] = b
        if r['kind'] == 'report' and isinstance(b, dict) and b.get('status') == 'confirmed' \
                and isinstance(b.get('snapshot'), str):
            receipts.append(dict(seq=r['seq'], instruction=b.get('id'), start=b.get('start'),
                                 snapshot=b['snapshot'], events=list(b.get('events') or []),
                                 **_receipt_nature(asked.get(b.get('id')), b)))
    pend = s.get('pending')
    op = s.get('open') if isinstance(s.get('open'), dict) else None
    return dict(side=side, assembled=True, snapshot=s.get('snapshot'), clock=dict(s.get('clock') or {}), seq=seq,
                pending=pend, pending_actor=pend.get('actor') if isinstance(pend, dict) else None,
                start_snapshot=init.get('snapshot'), receipts=receipts,
                memory=(s.get('links') or {}).get('memory'),
                waiting=dict(kind=op.get('kind'), choice=op.get('choice'), id=op.get('id')) if op else None)


def parked_in_segment(seat, clock):
    """该席停在对方环节（WAIT segment）等交回，且共同盘面仍在同一节点：环节内的盘面变化到环节结束时一并交回。"""
    w = seat.get('waiting') or {}
    return w.get('kind') == 'WAIT' and w.get('choice') == 'segment' and same_moment(seat.get('clock'), clock)


def chain(seat, snapshot, clock):
    """seat 的执行账里能否证明它从 (snapshot, clock) 一路经已确认回执走到现盘面。

    要求：最后一份已确认回执的结果就是现盘面；往前每份回执的起点接上一份的结果；链首回执起于 snapshot；
    且 clock 不晚于该席现时点。返回链上的回执（时间顺序），证明不了返回 None。
    同一盘面重复出现时（例如只动时点的推进）按回执的起始时点往前取到 clock 为止；回执没有时点可核的，
    取离现在最近的一次。"""
    rs = seat.get('receipts') or []
    if not rs or rs[-1]['snapshot'] != seat.get('snapshot') or not not_after(clock, seat.get('clock')):
        return None
    j, best = len(rs) - 1, None
    moment = lambda c: ((c or {}).get('turn') or 0, (c or {}).get('sop') or 0)
    while True:
        if rs[j]['start'] == snapshot:
            at = rs[j].get('from_clock')
            if best is not None and (at is None or moment(at) < moment(clock)):
                return rs[best:]
            best = j
            if at is None or moment(at) <= moment(clock):
                return rs[j:]
        if j == 0 or rs[j]['start'] != rs[j - 1]['snapshot']:
            return None if best is None else rs[best:]
        j -= 1


def learned_first(event, seat):
    """该席与 event 同盘面、同刻，只是多知道了先手（清点得知，没有对应的执行回执）。"""
    return event['snapshot'] == seat.get('snapshot') and same_moment(event['clock'], seat.get('clock')) \
        and (event['clock'] or {}).get('first') is None and (seat.get('clock') or {}).get('first') is not None


def match(events, seat):
    """seat 处在索引里的哪个已核实点（取最新的一个）；不在任何点上返回 None。"""
    for e in reversed(events):
        if e['snapshot'] == seat.get('snapshot') and same_clock(e['clock'], seat.get('clock')):
            return e['event_seq']
    return None


def seal_of(project):
    f = Path(project).resolve() / 'play.json'
    try:
        return (json.loads(f.read_text('utf8')).get('startup') or {}).get('seal') if f.is_file() else None
    except ValueError:
        return None


# 中途入局的基线 ----------------------------------------------------------------
NO_HISTORY = '中途入局基线：第 {} 回合节点 {}，没有此前历史'


def baseline(project=None, branch='main', idx=None):
    """中途入局的基线事件（索引原条目：event_seq、snapshot、clock、save、source、history='none'、text）。
    从开局点进场的局没有基线，返回 None；索引尚未建立也返回 None。"""
    idx = idx or read_index(project, branch)
    return next((e for e in reversed((idx or {}).get('events') or [])
                 if e.get('history') == 'none' or e.get('kind') == 'adopt'), None)


def opening_turn(project):
    """剧本的开局回合（play.json 登记的 opening）；没有登记时为 None。"""
    f = Path(project).resolve() / 'play.json'
    try:
        return (json.loads(f.read_text('utf8')).get('opening') or {}).get('turn') if f.is_file() else None
    except ValueError:
        return None


def find_save(project, sess, sides, snapshot, branch='main'):
    """盘面指纹对应、现在还在盘上且内容相符的存档路径：会话起点存档，或各席见过的存档（session/rewind.known）。
    找不到返回 None。"""
    ws, control = modules()
    start = start_point(project, sess)
    paths = [start['path']] if start and start['snapshot'] == snapshot else []
    import rewind
    for s in sides:
        with control.Seat(project, s, branch) as seat:
            seat.open()
            paths += [x['path'] for x in rewind.known(project, seat) if x['sha256'] == snapshot]
    return next((str(p) for p in paths if p and Path(str(p)).is_file() and ws.sha(p) == snapshot), None)


def pick_baseline(sides, seats):
    """各席都离开了登记的起点、又没有从起点来的回执链时，能作基线的一席：其余各席与它同盘面同时点，或只是比它
    多知道先手，或有回执链证明是从它那里走过来的。找不到返回 None（各席不一致，不采用任何一方）。"""
    def follows(x, s):
        v = seats[s]
        return (seats[x]['snapshot'] == v['snapshot'] and same_clock(seats[x]['clock'], v['clock'])
                or learned_first(v, seats[x]) or bool(chain(seats[x], v['snapshot'], v['clock'])))
    return next((s for s in sides if all(x == s or follows(x, s) for x in sides)), None)


def differences(sides, seats):
    """各席现状逐项列出，并指明差在盘面、时点还是先手（阻塞说明用；只含指纹、时点、待决方，不含私有内容）。"""
    rows, clock = [], lambda s: seats[s].get('clock') or {}
    for s in sides:
        c = clock(s)
        rows.append('{}：盘面 {}，第 {} 回合节点 {}，先手 {}，待决 {}'.format(
            s, str(seats[s].get('snapshot'))[:12], c.get('turn'), c.get('sop'), c.get('first') or '未定',
            seats[s].get('pending_actor') or '无'))
    apart = [name for name, vals in (('盘面', {seats[s].get('snapshot') for s in sides}),
                                     ('时点', {(clock(s).get('turn'), clock(s).get('sop')) for s in sides}),
                                     ('先手', {clock(s).get('first') for s in sides})) if len(vals) > 1]
    return '；'.join(rows) + ('。各席不同：' + '、'.join(apart) if apart else '')


# 判断 -------------------------------------------------------------------
def survey(project, branch='main'):
    """只读：核对各代管席位与共同盘面索引，返回判断。

    status 取 ok（可推进）、sync（能证明是漏同步，须先补）、blocked（不得推进）。
    sync 里每项：target 为阵营名（该席盘面落后）、board（索引落后于已确认的席位）或 view:阵营（该方记忆读点落后）。
    first 为 True 表示索引尚未建立（首次进入），genesis 是首次进入时将写入的起点。
    deferred：停在对方环节等交回、共同盘面仍在该节点的席位；不算待补同步，环节结束后再交回，
    但该方的已同步位置（view:阵营）照常要补。"""
    ws, _ = modules()
    project = Path(project).resolve()
    sess = ws.load(project)
    idx = read_index(project, branch)
    sides = managed_sides(sess)
    seats = {s: seat_view(project, sess, s, branch) for s in sides}
    problems, sync = [], []
    out = dict(game_id=project.name, branch=branch, first=idx is None, seats=seats, problems=problems, sync=sync,
               index_revision=None if idx is None else idx['revision'], seal=seal_of(project))

    def blocked(code, text):
        problems.append(dict(code=code, text=text))

    if not sides:
        blocked('no_seat', '本局没有本机代管的席位')
    for s in sides:
        if not seats[s]['assembled']:
            blocked('unassembled', '{} 的席位尚未装配'.format(s))
    start = start_point(project, sess)
    if start is None:
        blocked('no_start', '会话没有绑定起点存档，无法核对起点')
    if problems:
        return dict(out, status='blocked', point=None)

    if idx is None:
        # 首次进入：核对每个席位的起点
        for s in sides:
            v = seats[s]
            if not v['start_snapshot'] or not v['snapshot']:
                blocked('no_start', '{} 的调度库没有起点盘面'.format(s))
            elif v['start_snapshot'] != start['snapshot']:
                blocked('start_mismatch', '{} 的起点盘面不是会话绑定的起点存档'.format(s))
        events = [genesis(start, opening_turn(project))]
        views = {s: dict(event_seq=0, memory=None, at=None) for s in sides}
    else:
        if idx.get('start', {}).get('snapshot') != start['snapshot']:
            blocked('start_mismatch', '共同盘面索引登记的起点与会话绑定的起点存档不同')
        if out['seal'] and idx.get('seal') and idx['seal'] != out['seal']:
            blocked('seal_mismatch', '共同盘面索引登记的启动封存不是当前这一份')
        events, views = idx['events'], idx['views']
    if problems:
        return dict(out, status='blocked', point=None)

    # 中途入局：没有一席在登记的起点上、也没有从起点来的回执链 → 以当前盘面为基线，之后照常核对
    adopt = None
    if idx is None:
        g = events[0]
        if not any(match(events, seats[s]) is not None or learned_first(g, seats[s])
                   or chain(seats[s], g['snapshot'], g['clock']) is not None for s in sides):
            s0 = pick_baseline(sides, seats)
            if s0 is not None:
                adopt = dict(evidence='single_seat' if len(sides) == 1 else 'seats_agree', seats=list(sides))
                v0 = seats[s0]
                save = find_save(project, sess, sides, v0['snapshot'], branch)
                events = events + [dict(
                    event_seq=1, kind='adopt', history='none', snapshot=v0['snapshot'], clock=dict(v0['clock']),
                    text=NO_HISTORY.format(v0['clock'].get('turn'), v0['clock'].get('sop'))
                    + ('' if save else '；没有找到这份盘面的存档文件'),
                    source=dict(evidence=adopt['evidence'], seats={s: seats[s]['seq'] for s in sides}),
                    pending_actor=v0['pending_actor'], save=save, visible_to='public', at=now())]
                views = {s: dict(event_seq=1, memory=None, at=None) for s in sides}   # 采信的是各席现状，读点即在此处
    out['adopt'] = adopt

    head = events[-1]
    at = {s: match(events, seats[s]) for s in sides}
    # 不在索引上的席位：须能从索引最新点证明一路确认过来
    beyond = {}
    for s in sides:
        if at[s] is None:
            # 只是先得知了先手：不需要回执链（开局第一笔推进之前本来就没有），登入时只补先手
            c = [] if learned_first(head, seats[s]) else chain(seats[s], head['snapshot'], head['clock'])
            if c is not None:
                beyond[s] = c
    loose = [s for s in sides if at[s] is None and s not in beyond]
    front = None   # 最前的已确认状态：(snapshot, clock)
    if beyond:
        lead = sorted(beyond, key=lambda s: len(beyond[s]), reverse=True)
        a = lead[0]
        for b in lead[1:]:
            vb = seats[b]
            if vb['snapshot'] == seats[a]['snapshot'] and same_clock(vb['clock'], seats[a]['clock']):
                continue
            if chain(seats[a], vb['snapshot'], vb['clock']) is None:
                code = 'conflict' if same_moment(vb['clock'], seats[a]['clock']) else 'diverged'
                blocked(code, '{} 与 {} 都越过了共同盘面，但各执一份、证明不了先后'.format(a, b))
        front = a
    proven_by = {}
    for s in loose:
        others = [x for x in sides if x != s]
        for x in others:
            if (at[x] is not None or x in beyond) and chain(seats[x], seats[s]['snapshot'], seats[s]['clock']):
                proven_by[s] = x
        if s in proven_by:
            continue   # 下面按“落后”处理
        clash = [x for x in others if same_moment(seats[x]['clock'], seats[s]['clock'])
                 and seats[x]['snapshot'] != seats[s]['snapshot']]
        if clash:
            blocked('conflict', '同一时点有两份对不上的盘面：{} 与 {}（第 {} 回合节点 {}）'.format(
                s, clash[0], seats[s]['clock'].get('turn'), seats[s]['clock'].get('sop')))
        else:
            blocked('unindexed', '{} 的盘面不在共同盘面上，也证明不了是已确认的后续'.format(s))
    if problems:
        if len(sides) > 1:
            problems[-1]['text'] += '。' + differences(sides, seats)
        return dict(out, status='blocked', point=None)

    if front is not None:
        sync.append(dict(target='board', source=front, from_seq=head['event_seq'],
                         receipts=beyond[front], reason='{} 已确认的结果尚未登入共同盘面'.format(front)))
        tip = dict(snapshot=seats[front]['snapshot'], clock=dict(seats[front]['clock']), event_seq=None)
    else:
        tip = dict(snapshot=head['snapshot'], clock=dict(head['clock']), event_seq=head['event_seq'])
    deferred = []
    out['deferred'] = deferred
    for s in sides:
        if s == front or s in beyond and seats[s]['snapshot'] == tip['snapshot'] \
                and same_clock(seats[s]['clock'], tip['clock']):
            continue
        if at[s] is not None and at[s] < head['event_seq']:
            if front is None and parked_in_segment(seats[s], head['clock']):
                deferred.append(dict(target=s, source='board', from_seq=at[s],
                                     events=[e for e in events if e['event_seq'] > at[s]],
                                     reason='{} 停在对方环节等交回，环节内的变化到环节结束时一并交回'.format(s)))
                continue
            sync.append(dict(target=s, source='board', from_seq=at[s],
                             events=[e for e in events if e['event_seq'] > at[s]],
                             reason='{} 停在共同盘面较早的已核实点'.format(s)))
            if front is not None:
                sync[-1]['then'] = front
        elif front is not None and at[s] is not None or s in proven_by or s in beyond:
            src = proven_by.get(s) or front
            sync.append(dict(target=s, source=src, from_seq=at[s],
                             receipts=chain(seats[src], seats[s]['snapshot'], seats[s]['clock']),
                             reason='{} 的执行账证明 {} 只是漏同步'.format(src, s)))
    for s in sides:
        v = views.get(s) or dict(event_seq=0)
        if v['event_seq'] < head['event_seq']:
            sync.append(dict(target='view:' + s, source='board', from_seq=v['event_seq'],
                             events=[e for e in events if e['event_seq'] > v['event_seq']],
                             reason='{} 的已同步位置落后于共同盘面'.format(s)))
    out['views'] = views
    out['events'] = len(events)
    actors = sorted({seats[s]['pending_actor'] for s in sides if seats[s]['pending_actor']})
    out['pending'] = {s: seats[s]['pending_actor'] for s in sides}
    point = dict(game_id=project.name, branch=branch, seal=out['seal'] or (idx or {}).get('seal'),
                 snapshot=tip['snapshot'], clock=tip['clock'], event_seq=tip['event_seq'],
                 pending_actor=actors[0] if len(actors) == 1 else None)
    out['genesis'] = events if idx is None else None
    return dict(out, status='sync' if sync else 'ok', point=point)


def genesis(start, opened=None):
    """起点事件。会话起点不在剧本开局点（节点大于 0，或回合晚于开局回合 opened）时它就是中途入局的基线。"""
    c = start['clock']
    e = dict(event_seq=0, kind='start', snapshot=start['snapshot'], clock=dict(c),
             source=dict(evidence='start_vsav'), save=start['path'], visible_to='public', at=now())
    if (c.get('sop') or 0) > 0 or opened is not None and (c.get('turn') or 0) > opened:
        e.update(history='none', text=NO_HISTORY.format(c.get('turn'), c.get('sop')))
    return e


def current_point(project, branch='main'):
    """唯一盘面读点。首次进入且起点核对通过时建立索引（写入起点，必要时采信席位一致的中途点）。

    返回 survey 的结果，另加 advance：仅 status 为 ok 时为 True。status 为 sync 时 point 是须补齐到的已确认点，
    调用方应先按 sync 补同步；blocked 时 point 为 None，problems 写明原因。"""
    project = Path(project).resolve()
    r = survey(project, branch)
    if r['first'] and r['status'] != 'blocked':
        sess = modules()[0].load(project)
        start = start_point(project, sess)
        idx = dict(schema=SCHEMA, game_id=project.name, branch=branch, seal=r['seal'],
                   start=dict(snapshot=start['snapshot'], path=start['path'], clock=start['clock']),
                   events=r['genesis'], views=r['views'])
        try:
            write_index(project, branch, idx, None)
        except RoleError as e:
            if e.code != 'stale_board':
                raise
        made = r
        r = survey(project, branch)   # 以落盘后的索引为准（并发进入时用先落盘的那一份）
        r.update(first=True, adopt=made.get('adopt'))
    r.pop('genesis', None)
    r['advance'] = r['status'] == 'ok'
    return r


def require_point(project, branch='main'):
    """正式副作用前调用：可推进时返回 point，否则抛 RoleError（board_blocked 或 board_sync）。"""
    r = current_point(project, branch)
    if r['status'] == 'blocked':
        raise RoleError('共同盘面不可用，不得推进：' + '；'.join(p['text'] for p in r['problems']),
                        'board_blocked', [p['text'] for p in r['problems']])
    if r['status'] == 'sync':
        raise RoleError('有已确认但未同步的结果，先补同步：' + '；'.join(x['reason'] for x in r['sync']),
                        'board_sync', [x['reason'] for x in r['sync']])
    return r['point']



def append_event(project, branch, base_seq, event, point, source, save=None):
    """在共同盘面末尾登记一条已确认事件。只登记，不核验权限与回执（由调用方负责）。

    base_seq：调用方读到的最新 event_seq，须等于索引末尾；否则若下一条与本次内容相同则视为重复登记、
    返回原条目，不同则拒绝（stale_base）。point：dict(snapshot, clock)，事件后的盘面。
    source：执行账位置，如 dict(side=, seq=, instruction=)。event：dict(kind, text, visible_to, ...)。
    返回登记后的事件（含 event_seq）。"""
    idx = read_index(project, branch)
    if idx is None:
        raise RoleError('共同盘面索引尚未建立：先调用 current_point', 'no_board')
    need_keys = ('snapshot', 'clock')
    if not isinstance(point, dict) or any(not point.get(k) for k in need_keys):
        raise RoleError('事件须带事件后的盘面 snapshot 和时点 clock', 'bad_event')
    row = dict(event, kind=event.get('kind') or 'event', snapshot=point['snapshot'], clock=dict(point['clock']),
               source=dict(source or {}), save=save, visible_to=event.get('visible_to') or 'public')
    head = idx['events'][-1]['event_seq']
    if base_seq != head:
        nxt = next((e for e in idx['events'] if e['event_seq'] == (base_seq or 0) + 1), None)
        if nxt is not None and same_event(nxt, row):
            return nxt
        raise RoleError('共同盘面已前进到 {}，本次基于 {}'.format(head, base_seq), 'stale_base')
    row = dict(row, event_seq=head + 1, at=now())
    write_index(project, branch, dict(idx, events=idx['events'] + [row]), idx['revision'])
    return row


def same_event(a, b):
    keys = lambda e: {k: v for k, v in e.items() if k not in ('event_seq', 'at')}
    return keys(a) == keys(b)


def mark_synced(project, branch, side, event_seq, memory=None):
    """登记一方已同步到的位置（分方视角）。只进不退，不得越过共同盘面末尾。memory 是该方的记忆读点。"""
    idx = read_index(project, branch)
    if idx is None:
        raise RoleError('共同盘面索引尚未建立：先调用 current_point', 'no_board')
    if side not in idx['views']:
        raise RoleError('{} 不是本局代管的席位'.format(side), 'no_seat')
    head = idx['events'][-1]['event_seq']
    cur = idx['views'][side]['event_seq']
    if not isinstance(event_seq, int) or event_seq > head:
        raise RoleError('同步位置 {} 越过了共同盘面末尾 {}'.format(event_seq, head), 'bad_sync')
    if event_seq < cur:
        raise RoleError('{} 已同步到 {}，不能退回 {}'.format(side, cur, event_seq), 'bad_sync')
    views = dict(idx['views'])
    views[side] = dict(event_seq=event_seq, memory=memory if memory is not None else views[side].get('memory'),
                       at=now())
    write_index(project, branch, dict(idx, views=views), idx['revision'])
    return views[side]



# 三样东西分开算：
#   turn_owner 回合归属——时序表 turn_owner 列（first/second/none）按本回合先手换成阵营名；
#   actor      环节行动方——时序表 segment_actor 列（first/second/per_rule）同样换算；
#   to         收件人——真实待决者优先（可能是敌方的临时待决），否则环节行动方，按规则双方参与的节点交公共入口。
# 先手未定时 first 为空，first/second 一律换不出阵营名：不按阵营列表顺序猜，也不沿用上一回合的先手。
# 天气、先手、推进这类公共事务只有一个提交入口（public_key），不归任何一方，不会因双方各跑一遍而执行两次。
# 冻结（frozen=True）时只给出原因，任何依赖行动权的正式操作都不得进行。
# 外部方（external）：单席配置（对弈者 / 主导者）下没有本机席位的阵营，由用户或外部对手代表。它仍是本局阵营，

# kind=user、side=该方）交来，本席只负责落子并登入共同盘面。authorize 对外部方的行动要求 decided_by
# （用户答复的票据），没有就拒绝（external_decision）：本席不能替外部方决定。
PENDING_SKIP = ('evidence', 'watch', 'rejected')   # 与 model/protocol.py 一致：比较待决时不计这些附带资料
ADVANCE = 'advance'


def sop_row(rows, clock):
    sop = (clock or {}).get('sop')
    return next((r for r in rows or () if str(r.get('sop')) == str(sop)), None)


def resolve_role(value, first, sides):
    """时序表里的 first/second 换成阵营名；先手未定、none、per_rule 返回 None。"""
    if first is None or first not in sides or value not in ('first', 'second'):
        return None
    return first if value == 'first' else next(s for s in sides if s != first)


def public_key(point, kind):
    """公共事务的唯一提交入口：同一局、同一分支、同一回合节点、同一事务只有这一个键（与事件序号无关，重试仍落同一键）。"""
    c = point.get('clock') or {}
    return 'public:{}:{}:T{}/S{}:{}'.format(point.get('game_id'), point.get('branch'),
                                                c.get('turn'), c.get('sop'), kind)


def _pending_core(p):
    return {k: v for k, v in p.items() if k not in PENDING_SKIP} if isinstance(p, dict) else p


def compute_right(point, pending, sides, rows, previous=None, external=None):
    """纯计算：由已确认点、各席原始待决和时序表得出行动权。不读写任何文件。

    point：current_point 的 point（含 clock、snapshot、event_seq）；pending：{阵营: 该席调度库的 pending 或 None}；
    sides：阵营列表（含外部方）；rows：时序表；previous：上一次的结果（可省），用来标出“临时待决结束、恢复原方”；
    external：没有本机席位、由用户 / 外部对手代表的阵营（可省，观察者模式为空）。
    返回 dict：to（阵营名 / public / user）、actor、turn_owner、pending_actor、frozen、code、reason、
    segment、public（公共入口键，仅 to 为 public 时有）、waiting（各方：act / resume / sleep）、
    held（敌方临时待决时：原行动方及其续接位置）、resumed（本次是从临时待决恢复到原方）、
    external（外部方列表）、to_external（收件人是外部方：决定由用户经答复入口交来，本席只落子）。"""
    sides = list(sides)
    external = [s for s in (external or []) if s in sides]
    clock = dict(point.get('clock') or {})
    first = clock.get('first')
    row = sop_row(rows, clock)
    out = dict(to='user', actor=None, turn_owner=None, pending_actor=None, frozen=True, code=None, reason='',
               segment=row.get('segment') if row else None, clock=clock, event_seq=point.get('event_seq'),
               public=None, waiting={s: 'sleep' for s in sides}, held=None, resumed=False,
               first_known=first in sides, game_id=point.get('game_id'), branch=point.get('branch'),
               external=external, to_external=False)

    def freeze(code, reason):
        out.update(to='user', frozen=True, code=code, reason=reason, public=None, held=None,
                   waiting={s: 'sleep' for s in sides})
        return out

    def done():
        out['to_external'] = out['to'] in external
        if out['to_external']:
            out['reason'] += '（{} 由用户 / 外部对手持有：其决定经答复入口交来，本席只落子）'.format(out['to'])
        return out

    if first is not None and first not in sides:
        return freeze('bad_first', '时点里的先手 {!r} 不是本局阵营'.format(first))
    if row is None:
        return freeze('no_sop_row', '时序表里没有节点 {}'.format(clock.get('sop')))
    owner = resolve_role(row.get('turn_owner'), first, sides)
    actor = resolve_role(row.get('segment_actor'), first, sides)
    out.update(turn_owner=owner, actor=actor)
    # 推进到下一节点是否需要已定先手：本回合内的下一节点归 first/second 时需要；回合末推进到下一回合开头不需要
    nxt = sop_row(rows, dict(sop=int(clock.get('sop') or 0) + 1))
    out['advance_needs_first'] = bool(nxt) and (nxt.get('turn_owner') in ('first', 'second')
                                                or nxt.get('segment_actor') in ('first', 'second'))

    # 真实待决者：各席记录的待决须一致；有待决却说不出归谁，冻结
    raw = {s: (pending or {}).get(s) for s in sides}
    live = {s: p for s, p in raw.items() if p}
    holders = set()
    for s, p in live.items():
        who = p.get('actor') if isinstance(p, dict) else None
        if who not in sides:
            return freeze('pending_unknown', '{} 记有待决事项，但待决者{}'.format(
                s, '未写明' if who is None else '（{}）不是本局阵营'.format(who)))
        holders.add(who)
    if len(holders) > 1:
        return freeze('pending_conflict', '双方记录的待决者不同：' + '、'.join(
            '{} 记为 {}'.format(s, live[s]['actor']) for s in sorted(live)))
    cores = {json.dumps(_pending_core(p), sort_keys=True, ensure_ascii=False, default=str) for p in live.values()}
    if len(cores) > 1:
        return freeze('pending_conflict', '双方记录的待决事项内容不同，须先核对')
    holder = holders.pop() if holders else None
    out['pending_actor'] = holder

    if holder is not None:
        out.update(to=holder, frozen=False, reason='待决事项')
        out['waiting'][holder] = 'act'
        if actor is not None and actor != holder:
            # 敌方临时待决：原行动方保留续接位置，答复确认后恢复
            out['held'] = dict(side=actor, resume=dict(event_seq=point.get('event_seq'), clock=clock,
                                                     snapshot=point.get('snapshot')))
            out['waiting'][actor] = 'resume'
            out['reason'] = '{} 的临时待决（{} 的环节暂停，答复后恢复）'.format(holder, actor)
        return done()

    if row.get('segment_actor') == 'per_rule':
        # 按规则双方参与（天气、先手等）：唯一公共入口；先手未定也在这里决定，不归任何一方
        out.update(to='public', frozen=False, public=public_key(point, row.get('segment') or 'per_rule'),
                   reason='公共事务：{}'.format(row.get('segment')))
        return out
    if first is None:
        return freeze('first_unknown', '先手未定，第 {} 回合节点 {}（{}）的行动方无法确定；先经公共入口定先手'.format(
            clock.get('turn'), clock.get('sop'), row.get('segment')))
    out.update(to=actor, frozen=False, reason='当前行动方')
    out['waiting'][actor] = 'act'
    prev_held = (previous or {}).get('held') or {}
    if prev_held.get('side') == actor and (previous or {}).get('to') != actor:
        out['resumed'] = True
        out['resume'] = prev_held.get('resume')
        out['reason'] = '临时待决已答复，恢复 {} 的环节'.format(actor)
    return done()


def external_sides(sess):
    """没有本机代管席位的阵营（单席配置下由用户 / 外部对手代表）。两方都代管（观察者）时为空。"""
    managed = managed_sides(sess)
    return [s for s in sess.get('sides') or [] if s not in managed] if managed else []


def action_right(project, branch='main', previous=None, rows=None):
    """读共同盘面并计算行动权。盘面 blocked 或待补同步时冻结（to 为 user 或 sync）。

    rows 省略时取会话绑定的时序表。阵营取会话的全部阵营：单席配置下没有席位的一方是外部方（external），
    它的待决不算“待决者不是本局阵营”。返回 compute_right 的结果，另加 status（共同盘面状态）、point、
    problems、sync。"""
    project = Path(project).resolve()
    r = current_point(project, branch)
    base = dict(status=r['status'], point=r['point'], problems=r['problems'], sync=r['sync'])
    if r['status'] == 'blocked':
        return dict(base, to='user', frozen=True, code='board_blocked', actor=None, turn_owner=None,
                    pending_actor=None, public=None, held=None, resumed=False, waiting={}, external=[],
                    to_external=False, reason='共同盘面不可用：' + '；'.join(p['text'] for p in r['problems']))
    ws, _ = modules()
    sess = ws.load(project)
    if rows is None:
        rows = ws.sop_rows(sess, project)
    seated = list(r['seats'])
    external = [s for s in external_sides(sess) if s not in seated]
    sides = [s for s in sess.get('sides') or [] if s in seated or s in external] or seated
    right = compute_right(r['point'], {s: r['seats'][s].get('pending') for s in seated}, sides, rows, previous,
                          external)
    out = dict(right, **base)
    if r['status'] == 'sync':
        out.update(frozen=True, to='sync', code='board_sync', public=None,
                   reason='有已确认但未同步的结果，先补同步：' + '；'.join(x['reason'] for x in r['sync']))
    return out


def external_decision(right, caller, decided_by):
    """外部方的行动：只认用户经答复入口交来的决定（decided_by 须写明 kind=user、side=该方、票据 ticket，
    落子的 executor 须是本机席位而不是外部方）。不符抛 external_decision。"""
    d = decided_by if isinstance(decided_by, dict) else {}
    if d.get('kind') != 'user' or d.get('side') != caller or not d.get('ticket') \
            or not d.get('executor') or d['executor'] in (right.get('external') or []) or d['executor'] == caller:
        raise RoleError('{} 由用户 / 外部对手持有：只能落实用户经答复入口交来的决定（须带答复票据），'
                        '本席不能替它决定'.format(caller), 'external_decision', [caller])
    return dict(d)


def authorize(right, caller, kind, decided_by=None):
    """正式操作前核对行动权。caller 为阵营名或 'public'；kind 为操作种类：
    'advance'（推进时点）、时序表里按规则双方参与的环节名（如天气、先手，取自时序表，不写死），其余算一方的行动或答复。
    decided_by（可省）：caller 是外部方时必给——用户答复的票据（见 external_decision）。
    通过时返回 dict(caller, kind, key)；key 是公共事务的唯一入口键（一方行动为 None）；外部方另带 decided_by。
    不通过抛 RoleError。"""
    if right.get('frozen'):
        raise RoleError('行动权已冻结，不得进行依赖操作：' + str(right.get('reason')), 'right_frozen',
                        [right.get('code')])
    point = dict(game_id=right.get('game_id'), branch=right.get('branch'), clock=right.get('clock'))
    if kind == ADVANCE:
        if caller != 'public':
            raise RoleError('推进时点只经公共入口提交，不由任何一方各自推进', 'public_only')
        if right.get('pending_actor') is not None:
            raise RoleError('尚有 {} 的待决事项，不能推进'.format(right['pending_actor']), 'pending_open')
        if right.get('advance_needs_first') and not right.get('first_known'):
            raise RoleError('先手未定，不能推进到归属先后手的节点；先经公共入口定先手', 'first_unknown')
        return dict(caller=caller, kind=kind, key=public_key(point, ADVANCE))
    if right.get('to') == 'public':
        if caller != 'public' or kind != right.get('segment'):
            raise RoleError('当前是公共事务 {}，只经公共入口提交'.format(right.get('segment')), 'public_only')
        return dict(caller=caller, kind=kind, key=right['public'])
    if caller == 'public':
        raise RoleError('当前不是公共事务（收件人 {}）'.format(right.get('to')), 'not_public')
    if caller != right.get('to'):
        raise RoleError('{} 现在没有行动权（收件人 {}）'.format(caller, right.get('to')), 'not_your_turn')
    if caller in (right.get('external') or []):
        return dict(caller=caller, kind=kind, key=None, decided_by=external_decision(right, caller, decided_by))
    return dict(caller=caller, kind=kind, key=None)



# 共同盘面每条事件都带事件后的盘面指纹、时点和存档（批次目录）引用，按 event_seq 保序（同一节点的多条事件各占一号），

def verification(event, ledger=None, project=None, branch='main'):
    """一条共同盘面事件的回执核验结论：(verified, receipt)。
    经 commit.submit_once 登入的：提交账里该提交已确认且登入的正是这一条才算 verified，receipt 摘自已核验回执
    （checked_by 为核验方，None 表示只做了本地形状核对）；sync 补登的席位回执链、会话绑定的起点、首次进入时
    席位一致的采信点也算已核实；其余（未经提交入口直接登记的）verified=False。"""
    src = event.get('source') or {}
    kind = event.get('kind')
    if src.get('commit'):
        if ledger is None:
            from roles import commit
            ledger = commit.read_ledger(project, branch)
        c = next((x for x in ledger['commits'] if x['commit_id'] == src['commit']), None)
        if c is None or c['status'] != 'confirmed' or c.get('event_seq') != event['event_seq']:
            return False, dict(source='commit', commit_id=src['commit'], status=c and c['status'] or 'missing')
        r = c.get('receipt') or {}
        return True, dict(source='commit', commit_id=c['commit_id'], request_id=c['request_id'],
                          instruction=(c.get('instruction') or {}).get('id'), kind=c.get('kind'), status=r.get('status'),
                          start=r.get('start'), snapshot=r.get('snapshot'), batch_sha=r.get('batch_sha'),
                          batch=r.get('source'), checked_by=r.get('by'))
    if kind == 'receipt':
        return True, dict(source='seat_journal', side=src.get('side'), seq=src.get('seq'),
                          receipts=list(src.get('receipts') or []), instructions=list(event.get('receipts') or []))
    if kind == 'start':
        return True, dict(source='start_vsav', save=event.get('save'))
    if kind == 'adopt':
        return True, dict(source=src.get('evidence'), seats=src.get('seats'))
    return False, None


def point_at(project, event_seq, branch='main', idx=None, ledger=None):
    """按 event_seq 取历史读点：该事件刚确认时的盘面。
    返回 dict(point（CONTRACT point：game_id、branch、seal、snapshot、clock、event_seq、pending_actor；历史读点不记待决方，
    pending_actor 为 None）, event（索引原条目）, save（存档 / 批次目录引用）, verified, receipt, at)。
    没有索引抛 no_board，没有这一号抛 no_event；早于第一条事件的编号（中途入局，基线之前）返回 None。"""
    project = Path(project).resolve()
    idx = idx or read_index(project, branch)
    if idx is None:
        raise RoleError('共同盘面索引尚未建立：先调用 current_point', 'no_board')
    e = next((x for x in idx['events'] if x['event_seq'] == event_seq), None)
    if e is None and type(event_seq) is int and event_seq < idx['events'][0]['event_seq']:
        return None
    if e is None:
        raise RoleError('共同盘面上没有事件 {}（末尾是 {}）'.format(event_seq, idx['events'][-1]['event_seq']),
                        'no_event')
    ok, receipt = verification(e, ledger, project, branch)
    c = dict(e['clock'])
    c.setdefault('first', None)
    point = dict(game_id=project.name, branch=branch, seal=idx.get('seal'), snapshot=e['snapshot'], clock=c,
                 event_seq=e['event_seq'], pending_actor=None)
    return dict(point=point, event=e, save=e.get('save'), verified=ok, receipt=receipt, at=e.get('at'))


def event_id(event):
    """共同盘面事件的对外编号：同一分支内唯一；分叉前的同一段历史在各分支编号相同。"""
    return 'E{}'.format(event['event_seq'])


def confirmed_events(project, after=None, through=None, branch='main', viewer=None):
    """列出 (after, through] 范围内共同盘面上的已确认事件，按 event_seq 保序（after 为 None 从起点含起点，
    through 为 None 到末尾）。形状对上  reporting 的事件：{id, seq, side（行动方或 public）, text, kind,
    visible_to, confirmed: True, verified, receipt, clock, snapshot, save, events（执行账子事件）, instruction, commit}。
    viewer 给了阵营名时只留公开项和该方的项，给 'public' 只留公开项；省略时不过滤（观察者 / 全知，由  再按视角筛）。"""
    project = Path(project).resolve()
    idx = read_index(project, branch)
    if idx is None:
        raise RoleError('共同盘面索引尚未建立：先调用 current_point', 'no_board')
    from roles import commit
    led = commit.read_ledger(project, branch)
    out = []
    for e in idx['events']:
        seq = e['event_seq']
        if after is not None and seq <= after or through is not None and seq > through:
            continue
        vis = e.get('visible_to') or 'public'
        if viewer is not None and vis not in ('public', viewer):
            continue
        ok, receipt = verification(e, led, project, branch)
        src = e.get('source') or {}
        actor = e.get('actor') or (src.get('side') if e.get('kind') == 'receipt' else None)
        out.append(dict(id=event_id(e), seq=seq, side=actor if actor else 'public',
                        text=str(e.get('text') or e.get('kind') or 'event'), kind=e.get('kind'), visible_to=vis,
                        confirmed=True, verified=ok, receipt=receipt, clock=dict(e['clock']), snapshot=e['snapshot'],
                        save=e.get('save'), events=list(e.get('events') or []), instruction=src.get('instruction'),
                        commit=src.get('commit')))
    return out


def boundaries(project, branch='main', rows=None, after=None):
    """每个已完成的清理（时序表 segment 为 cleanup 的节点，取自会话绑定的时序表，变体时序照用）的边界：
    共同盘面已离开该节点时，该节点上最后一条已确认事件即“清理完成那一刻”。after 给了时只列 event_seq 大于它的。

    返回 [{event, point, save, player_turn, turn_end, left_by}]，按 event_seq 保序；可整份交给
    reporting.restore(project, history)，或逐条 reporting.record_boundary(project, b['point'], b['event'])。
    event：{id, action:'cleanup', turn, sop, side（该玩家回合的实际方，先手未定时为 None）, seq, verified, receipt}；
    point：该事件刚确认时的读点（event_seq == event.seq）。尚未离开的清理节点不列（清理可能还没做完）。"""
    project = Path(project).resolve()
    idx = read_index(project, branch)
    if idx is None:
        raise RoleError('共同盘面索引尚未建立：先调用 current_point', 'no_board')
    ws, _ = modules()
    sess = ws.load(project)
    if rows is None:
        rows = ws.sop_rows(sess, project)
    sides = list(sess.get('sides') or [])
    cleanups = [int(r['sop']) for r in rows if r.get('segment') == 'cleanup']
    from roles import commit
    led = commit.read_ledger(project, branch)
    events, out = idx['events'], []
    for k, e in enumerate(events[:-1]):
        c, nxt = e['clock'] or {}, events[k + 1]
        try:
            sop = int(c.get('sop'))
        except (TypeError, ValueError):
            continue
        if nxt.get('kind') == 'adopt':
            continue                     # 登记起点到中途基线之间没有本局的记录：不是在本局里完成的清理
        if sop not in cleanups or same_moment(c, nxt['clock']) or after is not None and e['event_seq'] <= after:
            continue
        row = sop_row(rows, c)
        at = point_at(project, e['event_seq'], branch, idx=idx, ledger=led)
        ev = dict(id=event_id(e), action='cleanup', turn=c.get('turn'), sop=sop,
                  side=resolve_role(row.get('turn_owner'), c.get('first'), sides), seq=e['event_seq'],
                  verified=at['verified'], receipt=at['receipt'], kind=e.get('kind'))
        out.append(dict(event=ev, point=at['point'], save=e.get('save'), player_turn=cleanups.index(sop) + 1,
                        turn_end=sop == cleanups[-1],
                        left_by=dict(event_seq=nxt['event_seq'], kind=nxt.get('kind'), clock=dict(nxt['clock']))))
    return out
