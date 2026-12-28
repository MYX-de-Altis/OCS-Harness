"""按视角同步：把共同盘面上已提交的事件按各方视角补给每一方的调度库与记忆库，确认读点后才放行。

一次 sync 依次做：
  1. 共同盘面落后于某席已确认的回执链（target=board）：按回执链补登事件，按性质定可见性：公共事务（阶段 / 回合推进、
     天气等）逐份记 public；该席自己的行动视为它私有，另一方只得盘面与时点。只是先得知先手时补登一条公开的先手。
  2. 每一方（按 Package/会话里的代管阵营，不写死）：
     a. 取它尚未收到的已提交事件，经 visibility.for_viewer 只留本方可见的部分（公开项和本方项）；
        对方私有的事件只给盘面指纹与时点，不给事件号、事实、文字。
        事件的 invalidate / items（路线改变要失效的计划、要重开的事项）只从 event['views'][本方] 取：
        一方的路线变化只重开它自己关联的任务，不波及另一方同名计划。
     b. 送进该席调度库，只用现有写入口：停在对方环节（WAIT segment）且环节已结束时按“对方交回”报回
        （returned、snapshot、clock、events）；空闲或只在办内部清点（与 loop/wire.sync 同一口径）时用
        Scheduler.note 做可信更新。环节尚未结束时不交回（common_board 标为 deferred）。正在办理执行、
        模型调用、待决答复、玩家确认时不打断（busy），未完成的行动链和待决原样保留。时点落后（漏了推进）
        时不替它推进：由该席自己的调度器经公共入口再发一次推进，拿到原回执（await_seat）。
        写入器可注入：runtime_deliver 经席位自己的 Runtime 投递（宿主应当用它，Runtime 的空转计数随之清零，
        不会因连续收到交回而判停滞）；默认 deliver_seat 直接写调度库后清零落盘的空转计数。
     c. 送完后重读该席，盘面与时点须与目标事件一致，才算读点确认。
     d. 可选的影响识别：impact(side, seat, reply) 给出 autoimpact 的 view/plan 时，经 loop/autoimpact.observe 交 note。
     e. 记忆库（中途入局的库先按基线盘面建库，建不成明示降级，见 write_memory）：有批次目录的事件经 memory/batch.sync（按记忆库自身视角投影盘面，同一批次重复导入不出新版本）；
        该方没有接记忆库时明示降级（memory.status='none'），不假装同步成功；记忆库跟不上目标盘面时不登记读点。
     f. common_board.mark_synced 登记该方已同步位置（只进不退）与记忆读点。
  3. 每一方各步的进度记在 <对局>/roles/sync/<branch>.json：重复调用不再写调度库、不再调记忆写入器和影响识别，
     不产生费用或模型调用（本模块从不调用模型）；中途掉线后再调只补未完成的一方、未完成的一步。

本模块不改别包文件；记忆、影响识别只调用。恢复点与边界不在这里。Python 3.6+。
"""
import json
import os
import sys
from pathlib import Path

from roles import common_board
from roles.state import RoleError

SCHEMA = 'ocs.sync/1'
MEMORY_DIR = Path(__file__).resolve().parent.parent / 'memory'
INTERRUPTIBLE = ('VALIDATE', 'SURVEY', 'CLOSE')      # 与 loop/wire.sync 一致：这些在办的指令可被可信更新打断
INTERRUPTIBLE_WAIT = ('plan', 'unresolved')
CHANGE_KEYS = ('facts', 'invalidate', 'items')       # 一方的可见变化
# roles.json entries 的 sync 入口（借用 decide_own_side、execute_one、dispatch）：协调者与分方会话都能按各自权限补同步
GUARD_ACTION = 'sync'


def now():
    return common_board.now()


# 进度账 -----------------------------------------------------------------
def ledger_file(project, branch='main'):
    return Path(project).resolve() / 'roles' / 'sync' / (branch + '.json')


def read_ledger(project, branch='main'):
    f = ledger_file(project, branch)
    if f.is_file():
        return json.loads(f.read_text('utf8'))
    return dict(schema=SCHEMA, game_id=Path(project).resolve().name, branch=branch, sides={}, revision=None)


def _save_side(project, branch, side, **fields):
    f = ledger_file(project, branch)
    with common_board._Lock(f):
        led = json.loads(f.read_text('utf8')) if f.is_file() else read_ledger(project, branch)
        cur = led['sides'].setdefault(side, {})
        cur.update(fields, at=now())
        led['revision'] = 0 if led.get('revision') is None else led['revision'] + 1
        tmp = f.with_name(f.name + '.tmp')
        tmp.write_text(json.dumps(led, ensure_ascii=False, indent=1), 'utf8')
        os.replace(str(tmp), str(f))
    return cur


# 视角过滤 ---------------------------------------------------------------
def visible_part(event, viewer):
    """一条共同盘面事件在 viewer 眼里的样子。盘面指纹与时点总是给（各方共用同一盘面）；
    事件号、事实、文字只在可见时给；invalidate / items 只取 views[viewer]。"""
    from roles import visibility
    vis = event.get('visible_to') or 'public'
    items = [dict(visible_to=vis, events=list(event.get('events') or []), facts=dict(event.get('facts') or {}),
                  text=event.get('text'), kind=event.get('kind'), actor=event.get('actor'))]
    for side, v in sorted((event.get('views') or {}).items()):
        items.append(dict(v, visible_to=side))
    keep = visibility.for_viewer(items, viewer)
    out = dict(event_seq=event['event_seq'], snapshot=event['snapshot'], clock=dict(event['clock']),
               save=event.get('save'), hidden=not any(i is items[0] for i in keep),
               events=[], facts={}, invalidate=[], items=[])
    for i in keep:
        out['events'] += [e for e in i.get('events') or [] if e not in out['events']]
        out['facts'].update(i.get('facts') or {})
        if i['visible_to'] == viewer:                 # 本方自己的路线变化
            out['invalidate'] += [k for k in i.get('invalidate') or [] if k not in out['invalidate']]
            out['items'] += list(i.get('items') or [])
        if i is items[0]:
            out.update(kind=i.get('kind'), actor=i.get('actor'), text=i.get('text'))
    if out['hidden']:
        out['save'] = None                            # 对方私有事件的批次目录也不给
    return out


def reply_for(events, viewer, from_seq, to_seq):
    """viewer 从 from_seq（不含）补到 to_seq（含）要收到的内容。"""
    parts = [visible_part(e, viewer) for e in events if from_seq < e['event_seq'] <= to_seq]
    last = next(e for e in events if e['event_seq'] == to_seq)
    out = dict(event_seq=to_seq, snapshot=last['snapshot'], clock=dict(last['clock']), events=[], facts={},
               invalidate=[], items=[], hidden=[p['event_seq'] for p in parts if p['hidden']], parts=parts)
    for p in parts:
        out['events'] += [e for e in p['events'] if e not in out['events']]
        out['facts'].update(p['facts'])
        out['invalidate'] += [k for k in p['invalidate'] if k not in out['invalidate']]
        out['items'] += p['items']
    return out


def segment_reply(project, side, branch='main'):
    """供夹具与宿主：该席现在若停在对方环节，按共同盘面应收到的“对方交回”内容（只读，已按视角过滤）。
    共同盘面没有走过该席的节点、或该席不在共同盘面上时返回 None。"""
    idx = common_board.read_index(project, branch)
    if idx is None:
        return None
    ws, _ = common_board.modules()
    seat = common_board.seat_view(project, ws.load(project), side, branch)
    at = common_board.match(idx['events'], seat) if seat.get('assembled') else None
    head = idx['events'][-1]
    if at is None or at >= head['event_seq'] or common_board.same_moment(seat['clock'], head['clock']):
        return None
    r = reply_for(idx['events'], side, at, head['event_seq'])
    body = dict(returned=True, snapshot=r['snapshot'], clock=dict(turn=r['clock']['turn'], sop=r['clock']['sop']))
    if r['events']:
        body['events'] = r['events']
    for k in ('facts', 'invalidate'):
        if r[k]:
            body[k] = r[k]
    return body


# 写调度库 ---------------------------------------------------------------
def plan_delivery(s, side, reply):
    """按席位调度器现状 s 与要补的内容 reply 定下怎么送（纯计算，不写）。
    返回 dict(state=deliver, mode=segment_return / note / none, report / note / items, why) 或不送的
    dict(state=deferred_segment / busy / await_seat, why)。"""
    op = s.get('open')
    seen = set(s.get('seen_events') or [])
    events = [e for e in reply['events'] if e not in seen]
    here, there = s['clock'], reply['clock']
    same_node = (here.get('turn'), here.get('sop')) == (there.get('turn'), there.get('sop'))
    first = there.get('first')
    why = 'roles.sync:E{}'.format(reply['event_seq'])
    body = {}
    if first is not None and first != here.get('first'):
        body['first'] = first
    if reply['facts']:
        body['facts'] = dict(reply['facts'])
    if events:
        body['events'] = events
    if reply['invalidate']:
        body['invalidate'] = list(reply['invalidate'])
    if op and op.get('kind') == 'WAIT' and op.get('choice') == 'segment':
        if same_node:
            return dict(state='deferred_segment', why='对方环节尚未结束，结束时一并交回')
        rep = dict(body, id=op['id'], returned=True, snapshot=reply['snapshot'],
                   clock=dict(turn=there['turn'], sop=there['sop']))
        return dict(state='deliver', mode='segment_return', report=rep, items=list(reply['items'] or []), why=why)
    if op and not (op.get('kind') in INTERRUPTIBLE
                   or op.get('kind') == 'WAIT' and op.get('choice') in INTERRUPTIBLE_WAIT):
        return dict(state='busy', why='{} 席正在办理 {}（{}），不打断；办完后再同步'.format(
            side, op.get('kind'), op.get('choice') or op.get('id')))
    if not same_node:
        return dict(state='await_seat', why='{} 席时点 T{}/S{} 落后于 T{}/S{}：由它自己的调度器经公共入口推进'
                    '（重复推进只取原回执），本模块不替它推进'.format(side, here.get('turn'), here.get('sop'),
                                                     there.get('turn'), there.get('sop')))
    if reply['snapshot'] != s['snapshot']:
        body['snapshot'] = reply['snapshot']
    if reply['items']:
        body['items'] = list(reply['items'])
    if not body:
        return dict(state='deliver', mode='none', why=why)
    return dict(state='deliver', mode='note', note=body, why=why)


def _runtime_module():
    root = Path(__file__).resolve().parent.parent
    for extra in (str(root), str(root / 'loop')):     # loop/runtime.py 内部裸导入 scheduler、wire
        if extra not in sys.path:
            sys.path.append(extra)
    from loop import runtime
    return runtime


def reset_idle(project, branch, side):
    """席位 Runtime 落盘的空转计数清零（与 Runtime.submit 收到外部新输入时相同：seen、idle 归零）。
    只改磁盘上的 <运行库>.runtime.json：之后新打开的 Runtime 读到的是清零后的计数；已在内存里打开的 Runtime
    对象不会重读它（它的计数要清零，须经 runtime_deliver 投递）。返回 reset / no_runtime / running。"""
    ws, _ = common_board.modules()
    run = ws.layout(project, ws.load(project), side, branch)['run']
    rtmod = _runtime_module()
    book = rtmod.Book(run)
    if not book.path.is_file():
        return 'no_runtime'
    try:
        book.lock()
    except ValueError:
        return 'running'
    try:
        book = rtmod.Book(run)                         # 持锁后重读
        book.d['seen'], book.d['idle'] = {}, 0
        book.save()
    finally:
        book.unlock()
    return 'reset'


def deliver_seat(project, branch, side, reply):
    """默认的调度库写入：只用 Scheduler.report（对方交回）和 Scheduler.note（可信更新），写完把席位 Runtime
    落盘的空转计数清零（reset_idle）。返回 dict(state, mode, seq, idle_reset, why)。

    宿主手里有该席已打开的 Runtime 时应当改用 runtime_deliver（经 Runtime 投递，内存里的空转计数随之清零）；
    本函数不碰内存里的 Runtime 对象，那样的 Runtime 连续收到多次交回后仍可能判为停滞。"""
    _, control = common_board.modules()
    with control.Seat(project, side, branch) as seat:
        sch = seat.open()
        plan = plan_delivery(sch.s, side, reply)
        if plan['state'] != 'deliver':
            return plan
        if plan['mode'] == 'segment_return':
            sch.report(plan['report'])
            if plan['items']:
                sch.note(dict(items=plan['items']), plan['why'])
        elif plan['mode'] == 'note':
            sch.note(plan['note'], plan['why'])
        out = dict(state='delivered', mode=plan['mode'], seq=sch.seq)
    if out['mode'] != 'none':
        out['idle_reset'] = reset_idle(project, branch, side)
    return out


def runtime_deliver(runtimes, fallback=None):
    """标准的“经席位 Runtime 投递”写入器（宿主应当用它作 sync(deliver=...)）：
    runtimes：{阵营: 该席已打开的 loop.runtime.Runtime} 或 fn(阵营) -> Runtime / None。
    对方交回走 Runtime.submit(交回, run=False)（与 roles/dispatch.py 的做法相同：不绕过 Runtime，空转计数与
    同指令计数随之归零）；可信更新在 Runtime 的运行锁内经 Scheduler.note 写入并同样清零计数。
    Runtime 正在运行（运行锁被占）时不写，返回 busy，下次 sync 再补；没有 Runtime 的阵营交 fallback（默认 deliver_seat）。
    送达与否都由 sync_side 重读席位核对；已送达的席位下次是 current，不会再送（幂等）。"""
    def pick(side):
        return runtimes(side) if callable(runtimes) else (runtimes or {}).get(side)

    def fn(project, branch, side, reply):
        rt = pick(side)
        if rt is None:
            return (fallback or deliver_seat)(project, branch, side, reply)
        rt.sch.load()
        if rt.sch.s.get('side') != side:
            return dict(state='failed', why='注入的 Runtime 不是 {} 的席位（是 {}）'.format(side, rt.sch.s.get('side')))
        plan = plan_delivery(rt.sch.s, side, reply)
        if plan['state'] != 'deliver':
            return plan
        held = rt.book.holder() or {}
        if plan['mode'] != 'none' and held and (held.get('pid') == os.getpid()
                                                or _runtime_module().alive(held.get('pid'))):
            return dict(state='busy', why='{} 席的 Runtime 正在运行（pid {}），留待下次同步'.format(
                side, held.get('pid')))
        if plan['mode'] == 'segment_return':
            rep = {k: v for k, v in plan['report'].items() if k != 'id'}
            try:
                got = rt.submit(rep, run=False)
            except ValueError as e:                      # 运行锁被占：Runtime 正在跑
                return dict(state='busy', why='{} 席的 Runtime 正在运行，交回留待下次同步：{}'.format(side, e))
            if not isinstance(got, dict) or got.get('state') != 'accepted':
                return dict(state='failed', why='{} 席的 Runtime 拒收交回：{}'.format(
                    side, (got or {}).get('error') if isinstance(got, dict) else got))
            note = dict(items=plan['items']) if plan['items'] else None
        else:
            note = plan.get('note')
        if note is not None:
            try:
                rt.book.lock()
            except ValueError as e:
                if plan['mode'] == 'segment_return':
                    return dict(state='delivered', mode=plan['mode'], seq=rt.sch.seq, items_pending=True,
                                why='交回已送达，事项清单待下次：{}'.format(e))
                return dict(state='busy', why='{} 席的 Runtime 正在运行，留待下次同步：{}'.format(side, e))
            try:
                rt.sch.load()
                rt.sch.note(note, plan['why'])
                rt.book.d['seen'], rt.book.d['idle'] = {}, 0
                rt.book.save()
            finally:
                rt.book.unlock()
        return dict(state='delivered', mode=plan['mode'], seq=rt.sch.seq, via='runtime')

    return fn


# 记忆库 -----------------------------------------------------------------
def mem_modules():
    if str(MEMORY_DIR) not in sys.path:
        sys.path.append(str(MEMORY_DIR))
    import batch
    import store
    return store, batch


def bind_baseline(project, side, path, base, known=()):
    """中途入局：把还没有任何批次的记忆库建到基线盘面上（memory/batch.start，与 session/control.new_memory 同一建库步骤）。
    已在基线上或建成返回 None，做不到返回原因。已有批次的库不动。

    本席可能先落子、由自己的 Runtime 把批次写进了库，这时库已离开基线，但仍是本局的库。两条都满足才算：
    库里有一批（或一个手工段）从基线盘面出发（库内各段写入时就核过首尾相接，所以现盘面是从基线走来的）；
    现盘面在 known 里，即本局基线之后已确认的盘面。只看起点不够：另一局可以从同一份存档出发而走到别处。"""
    store, batch = mem_modules()
    cur = store.get(path)
    if cur.get('snapshot') == base['snapshot']:
        return None
    if cur.get('simulation_only'):
        return '模拟用的记忆库不能改绑盘面'
    rows = list(cur.get('batches') or []) + list(cur.get('manual') or [])
    if any(r.get('start') == base['snapshot'] for r in rows):
        if cur.get('snapshot') in known:
            return None
        if cur.get('batches'):
            return '记忆库从基线出发，但现盘面不是本局已确认的盘面'
    if cur.get('batches'):
        return '记忆库已有别处的批次'
    if not base.get('save') or not Path(base['save']).is_file():
        return '没有基线盘面的存档文件'
    ws, _ = common_board.modules()
    project = Path(project).resolve()
    module = (ws.load(project).get('bindings') or {}).get('module') or {}
    if not module.get('path'):
        return '会话没有绑定模组'
    pack = None
    if (project / 'startup.json').is_file():
        from startup.package import Package
        pack = Package.open(project).pack()['pack_dir']

    def mutate(s):
        s['snapshot'] = None
        batch.start(s, base['save'], ws.resolve(project, module['path']), base['clock'].get('first'), pack)
        return dict(type='baseline', reason=base.get('text'), snapshot=base['snapshot'])
    try:
        store.update(path, cur['seq'], mutate)
    except Exception as e:      # noqa: BLE001  读不了这个模组的盘面等：明示降级，不卡住
        return '建库失败：{}'.format(str(e)[:200])
    return None


def write_memory(project, branch, side, path, reply, base_snapshot, baseline=None, unbound=None, known=()):
    """默认的记忆写入：可见事件里有 turn.py 批次目录的，经 memory/batch.sync 导入（按记忆库视角投影）。
    返回 dict(status, seq, snapshot, fed, skipped, why)。status：synced / none（无记忆库，降级）/ lagging / missing。
    baseline：该方读点正停在中途入局的基线上时给出该事件：库不在基线盘面上就先按基线建库；建不成时明示降级
    （status='none', code='baseline_unbound'），不因基线之前没有批次报 lagging 卡住。unbound：此前已降级的原因，照旧降级。known：见 bind_baseline。"""
    if not path:
        return dict(status='none', degraded=True, seq=None,
                    why='{} 没有接记忆库：只同步了调度库，记忆读点不前进（降级，不算记忆已同步）'.format(side))
    if not Path(path).is_file():
        return dict(status='missing', seq=None, why='{} 的记忆库文件不在：{}'.format(side, path))
    store, batch = mem_modules()
    why = unbound or (bind_baseline(project, side, path, baseline, known) if baseline else None)
    cur = store.get(path)
    if why:
        return dict(status='none', degraded=True, code='baseline_unbound', seq=cur['seq'], snapshot=cur.get('snapshot'),
                    cause=why, why='{} 的记忆库没有建在中途入局的基线上（{}），基线之前又没有批次可补：只同步调度库，'
                                   '记忆读点不前进（降级，不算记忆已同步）'.format(side, why))
    fed, skipped = [], []
    for p in reply['parts']:
        if p['hidden']:
            skipped.append(p['event_seq'])
            continue
        save = p.get('save')
        if save and (Path(save) / 'checkpoint.json').is_file():
            cur = batch.sync(path, save, cur['seq'])
            fed.append(p['event_seq'])
    moved = reply['snapshot'] != base_snapshot
    ok = cur.get('snapshot') == reply['snapshot'] or not moved
    out = dict(status='synced' if ok else 'lagging', seq=cur['seq'], snapshot=cur.get('snapshot'), fed=fed,
               skipped=skipped)
    if not ok:
        out['why'] = '{} 的记忆库盘面未跟上共同盘面（事件没有可导入的批次，或对本方不可见）'.format(side)
    return out


# 影响识别 ---------------------------------------------------------------
def run_impact(project, branch, side, impact, seat, reply):
    """impact(side, seat, reply) 返回 None（本读点无观测）或 autoimpact.observe 的参数（view、plan、links…）。"""
    got = impact(side, seat, reply)
    if got is None:
        return dict(state='skipped')
    root = str(Path(__file__).resolve().parent.parent)
    if root not in sys.path:
        sys.path.append(root)
    from loop import autoimpact
    got = dict(got)
    view = got.pop('view', None) or {k: got.pop(k) for k in
                                     ('snapshot', 'pack', 'read', 'triggers', 'board', 'world') if k in got}
    _, control = common_board.modules()
    with control.Seat(project, side, branch) as st:
        out = autoimpact.observe(st.open(), view, got.pop('plan'), why='roles.sync:impact', **got)
    return autoimpact.summary(out)


# 补登共同盘面 -------------------------------------------------------------
def catch_board(project, branch, item, seats):
    """target=board：某席已确认的回执链还没登入共同盘面。按回执的性质补登：公共事务（推进、天气等）每份一条，
    visible_to='public'；该席自己的行动连续的几份并成一条，只对该席可见（事件号、文字都不进公开的那几条）。
    回执链中途的时点查不到时分不开，整条按私有补登。返回最后登记的一条。"""
    src = item['source']
    seat = seats[src]
    rs = item.get('receipts') or []
    groups = []
    for r in rs:
        if groups and not r.get('public') and not groups[-1][-1].get('public'):
            groups[-1].append(r)
        else:
            groups.append([r])
    if any(not isinstance(g[-1].get('clock'), dict) for g in groups[:-1]):
        groups = [[dict(r, public=False) for r in rs]]
    seq, row = item['from_seq'], None
    for g in groups or [[]]:
        last = g is groups[-1] if groups else True
        clock = dict(seat['clock']) if last else dict(g[-1]['clock'])
        public = not g or bool(g[-1].get('public'))
        events = []
        for r in g:
            events += [e for e in r.get('events') or [] if e not in events]
        if not g:
            text = '先手已定：{}'.format(clock.get('first'))
        elif not public:
            text = '补登 {} 已确认的回执链'.format(src)
        elif g[-1].get('kind') == 'ADVANCE':
            text = '推进到第 {} 回合节点 {}（补登）'.format(clock.get('turn'), clock.get('sop'))
        else:
            text = '公共事务（补登）'
        ev = dict(kind='receipt', actor='public' if public else src, text=text, visible_to='public' if public else src,
                  events=events, receipts=[r.get('instruction') for r in g])
        row = common_board.append_event(project, branch, seq, ev,
                                        dict(snapshot=seat['snapshot'] if last else g[-1]['snapshot'], clock=clock),
                                        dict(side=src, seq=seat['seq'], instruction=g[-1].get('instruction') if g else None,
                                             receipts=[r.get('seq') for r in g]))
        seq = row['event_seq']
    return row


# 一方 -------------------------------------------------------------------
def sync_side(project, branch, side, survey, idx, target, deliver=None, memory=None, impact=None):
    events = idx['events']
    view = idx['views'][side]
    goal = next(e for e in events if e['event_seq'] == target)
    seat = survey['seats'][side]
    led = read_ledger(project, branch)['sides'].get(side, {})
    out = dict(side=side, target=target, seat=None, memory=None, impact=None, marked=False)
    seat_at = common_board.match(events, seat)
    parked = side in [d['target'] for d in survey.get('deferred') or []]

    # 调度库
    if seat_at is not None and seat_at >= target:
        out['seat'] = dict(state='current')
    elif parked:
        out['seat'] = dict(state='deferred_segment', why='停在对方环节等交回，环节结束时一并交回')
    else:
        frm = seat_at if seat_at is not None else view['event_seq']
        reply = reply_for(events, side, frm, target)
        got = (deliver or deliver_seat)(project, branch, side, reply)
        out['seat'] = dict(got, hidden=reply['hidden'], events=reply['events'])
        if got.get('state') == 'delivered':
            ws, _ = common_board.modules()
            now_seat = common_board.seat_view(project, ws.load(project), side, branch)
            if now_seat.get('snapshot') != goal['snapshot'] or not common_board.same_clock(now_seat.get('clock'),
                                                                                            goal['clock']):
                out['seat'] = dict(out['seat'], state='unclear',
                                   why='送达后 {} 席的盘面或时点与共同盘面第 {} 条不符'.format(side, target))
            else:
                _save_side(project, branch, side, seat=target)
                seat = now_seat
                if impact is not None and led.get('impact', -1) < target:
                    out['impact'] = run_impact(project, branch, side, impact, seat, reply)
                    _save_side(project, branch, side, impact=target)
    if out['seat']['state'] not in ('current', 'delivered', 'deferred_segment'):
        return out

    # 记忆库与已同步位置
    if view['event_seq'] >= target:
        out['memory'] = dict(status='current')
        return out
    done = led.get('memory') or {}
    if done.get('event_seq', -1) >= target:
        mem = done['read']
    else:
        reply = reply_for(events, side, view['event_seq'], target)
        base = next(e for e in events if e['event_seq'] == view['event_seq'])['snapshot']
        path = seat.get('memory')
        if memory is None:
            first = common_board.baseline(idx=idx)
            old = view.get('memory')
            known = {e['snapshot'] for e in events if first and e['event_seq'] >= first['event_seq']}
            known.update(r['snapshot'] for r in seat.get('receipts') or [])      # 本席已确认、并入一条事件的中途盘面
            mem = write_memory(project, branch, side, path, reply, base,
                               baseline=first if first and first['event_seq'] == view['event_seq'] else None,
                               unbound=old.get('cause') if isinstance(old, dict)
                               and old.get('code') == 'baseline_unbound' else None, known=known)
        else:
            mem = memory(side, path, reply)
        if mem.get('status') in ('synced', 'none'):
            _save_side(project, branch, side, memory=dict(event_seq=target, read=mem))
    out['memory'] = mem
    if mem.get('status') not in ('synced', 'none'):
        return out
    read = dict(status=mem['status'], seq=mem.get('seq'), snapshot=mem.get('snapshot'), event_seq=target)
    if mem.get('degraded'):
        read.update(degraded=True, why=mem.get('why'))
        read.update({k: mem[k] for k in ('code', 'cause') if mem.get(k)})
    common_board.mark_synced(project, branch, side, target, memory=read)
    out['marked'] = True
    return out


# 入口 -------------------------------------------------------------------
def commit_target(project, branch, commit_id):
    from roles import commit
    c = next((x for x in commit.read_ledger(project, branch)['commits'] if x['commit_id'] == commit_id), None)
    if c is None:
        raise RoleError('提交账里没有 {}'.format(commit_id), 'no_commit')
    if c['status'] != 'confirmed' or not isinstance(c.get('event_seq'), int):
        code = 'unclear_receipt' if c['status'] == 'unclear' else 'not_confirmed'
        raise RoleError('提交 {} 尚未确认（{}），没有可同步的事件'.format(commit_id, c['status']), code)
    return c['event_seq']


def sync(project, commit_id=None, branch='main', caller=None, guard=None, deliver=None, memory=None, impact=None):
    """按视角补同步（CONTRACT：sync(commit_id)，另加本局目录与可注入的写入器）。

    commit_id：只补到这笔已确认提交登入的事件（省略：补到共同盘面末尾）。
    caller：给了就经 权限 guard（磁盘上没有 roles/access.py 时用 commit.stub_guard 替身，需核对）核对 action='sync'；
      省略表示宿主内部在提交确认后直接调用。
    deliver(project, branch, side, reply) -> dict(state, ...)：调度库写入。宿主手里有各席已打开的 Runtime 时
      应当传 runtime_deliver({阵营: Runtime})（经席位 Runtime 投递，空转计数随之清零）；省略时用 deliver_seat
      （直接写调度库，再把落盘的空转计数清零；内存里已打开的 Runtime 对象不受影响）。
    memory(side, path, reply) -> dict(status, seq, snapshot, ...)：记忆写入（默认 write_memory，经 memory/batch.sync）。
    impact(side, seat, reply) -> None 或 autoimpact.observe 的参数：送达后的影响识别（默认不做）。

    返回 dict(status, target, board, sides, point, remaining, deferred, advance)：
      status 为 ok（共同盘面可推进）、partial（还有一方没补齐，见 sides[阵营] 与 remaining）、blocked（盘面不可用）。
      sides[阵营]：seat.state（current / delivered / deferred_segment / busy / await_seat / unclear / failed）、
      memory.status（current / synced / none=无记忆库降级 / lagging / missing）、marked（本次登记了已同步位置）。"""
    project = Path(project).resolve()
    run_lock = ledger_file(project, branch).with_name(branch + '.run')
    with common_board._Lock(run_lock, wait=30.0):
        target = commit_target(project, branch, commit_id) if commit_id else None
        r = common_board.current_point(project, branch)
        if r['status'] == 'blocked':
            return dict(status='blocked', target=target, board=None, sides={}, point=None, problems=r['problems'],
                        remaining=[], deferred=[], advance=False)
        if caller is not None:
            from roles import commit
            commit.check_guard(project, caller, GUARD_ACTION, r['point'], guard)
        board = None
        item = next((x for x in r['sync'] if x['target'] == 'board'), None)
        if item is not None:
            board = catch_board(project, branch, item, r['seats'])
            r = common_board.current_point(project, branch)
            if r['status'] == 'blocked':
                return dict(status='blocked', target=target, board=board, sides={}, point=None,
                            problems=r['problems'], remaining=[], deferred=[], advance=False)
        idx = common_board.read_index(project, branch)
        head = idx['events'][-1]['event_seq']
        goal = head if target is None else min(target, head)
        sides = {}
        for side in r['seats']:
            try:
                sides[side] = sync_side(project, branch, side, r, idx, goal, deliver, memory, impact)
            except Exception as e:      # noqa: BLE001  一方失败不影响另一方；下次只补它
                sides[side] = dict(side=side, target=goal, seat=dict(state='failed'), memory=None, marked=False,
                                   why='{}: {}'.format(type(e).__name__, e)[:400])
        after = common_board.current_point(project, branch)
        done = all(x['seat']['state'] in ('current', 'delivered', 'deferred_segment')
                   and (x['marked'] or (x.get('memory') or {}).get('status') == 'current') for x in sides.values())
        status = 'blocked' if after['status'] == 'blocked' else ('ok' if done else 'partial')
        return dict(status=status, target=goal, board=board, sides=sides, point=after['point'], remaining=after['sync'],
                    deferred=after.get('deferred') or [], advance=after['advance'])
