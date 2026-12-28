"""组件装配、试算分支、指令转交和玩家控制命令。Python 3.6+。

只通过 loop（Scheduler、wire）和 memory 的现有接口工作，不改它们的文件，不写存档，不替任何一方作决定。
"""
import hashlib
import shutil
import sys
from pathlib import Path

import workspace as ws
from workspace import SessionError, need

RECEIPT_KINDS = ('EXECUTE', 'RECOVER', 'ADVANCE')
SAFE_KINDS = ('VALIDATE', 'SURVEY', 'CLOSE', 'STOP')
AUTH_KEYS = ('permission', 'delegated', 'defaults', 'authors', 'stop')
NATIVE = True


def loop():
    """调度器和接线模块按其自身约定用裸名导入。"""
    if str(ws.LOOP) not in sys.path:
        sys.path.insert(0, str(ws.LOOP))
    import scheduler
    import wire
    return scheduler, wire


class Seat:
    """一方一分支的会话句柄。"""

    def __init__(self, root, side, branch='main', review=False):
        self.root = Path(root).resolve()
        self.sess = ws.load(self.root)
        self.side, self.branch = side, branch
        self.mode = ws.mode_of(self.sess, side, branch, review)
        self.p = ws.layout(self.root, self.sess, side, branch)
        self.sch = None

    def open(self):
        if self.sch is None:
            need(self.p['run'].is_file(), 'not_assembled', '该席位尚未装配，先运行 assemble')
            self.sch = loop()[1].open_(self.p['run'])
            need(self.sch.s, 'not_assembled', '调度库里没有对局')
        return self.sch

    def close(self):
        if self.sch is not None:
            self.sch.db.close()
            self.sch = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


# 装配 -----------------------------------------------------------------
def scheduler_config(root, sess, side, branch='main'):
    """由 session.json 生成调度器配置（loop/README.md 的 game.json 字段）。"""
    seat, b = sess['seats'][side], sess['bindings']
    a = ws.authority(sess, side, branch)
    cfg = dict(sess.get('scheduler', {}))
    cfg.update(game=sess['game'], side=side, sides=list(sess['sides']), branch=branch,
               module=(b.get('module') or {}).get('name') or (b.get('module') or {}).get('sha256'),
               scenario=(b.get('scenario') or {}).get('id'), permission=a['permission'],
               delegated=list(seat.get('delegated', ['*'])), defaults=a['defaults'],
               authors=dict(seat.get('authors', {})), budget=a['budget'], trust=a['trust'],
               tools=dict(seat.get('tools', {})), auth=dict(seat.get('auth', {})), stop=a['stop'])
    sop = (sess.get('rules') or {}).get('sop')
    if sop:
        cfg['sop'] = str(ws.resolve(root, sop))
    if loop()[0].startup_required():
        cfg.setdefault('startup', str(Path(root).resolve()))   # 启动档案就在项目目录里
    if sess.get('start'):
        cfg['clock'] = dict(sess['start'])
    if b.get('start_vsav'):
        cfg.setdefault('snapshot', b['start_vsav']['sha256'])
    p = ws.layout(root, sess, side, branch)
    links = dict(cfg.get('links', {}))
    links.update(executor=(sess.get('components', {}).get('executor') or {}).get('kind', 'manual'),
                 session=sess['game_id'], batches=str(p['batches']), work=str(p['work']))
    links.update(formal_links(root, sess, side, branch))
    cfg['links'] = links
    return cfg


def formal_links(root, sess, side, branch='main'):
    """试算与否随模式；正式线的执行账（写入入口 vassal/gate.py 的 execlog）由 components.executor.execlog 给出。"""
    out = dict(trial=ws.MATRIX[ws.branch_entry(sess, side, branch)['mode']]['trial'])
    path = (sess.get('components', {}).get('executor') or {}).get('execlog')
    if path:
        out['execlog'] = str(ws.resolve(root, path))
    return out


def components(root, sess, side, branch='main'):
    """四个组件的现状，只读。"""
    p = ws.layout(root, sess, side, branch)
    comp = sess.get('components', {})
    ex = comp.get('executor') or {}
    kind = ex.get('kind', 'manual')
    plans = sorted(p['plan'].glob('plan-*.json')) if p['plan'].is_dir() else []
    out = dict(scheduler=dict(path=str(p['run']), ready=p['run'].is_file()),
               memory=dict(enabled=bool((comp.get('memory') or {}).get('enabled')), path=str(p['memory']),
                           ready=p['memory'].is_file()),
               board=dict(enabled=bool(sess['seats'][side].get('plan')) or bool(plans),
                          plan=str(plans[-1]) if plans else None),
               executor=dict(kind=kind, native_track=bool(ex.get('native_track')), batches=str(p['batches']),
                             ready=kind != 'turn.py' or (ws.HARNESS / 'vassal' / 'turn.py').is_file()))
    return out


def new_memory(root, sess, side, target, simulation):
    """按记忆库自己的建库步骤建立本方的库。绑定了起点存档时一并绑定。"""
    store, _, rules, batch = loop()[1].mem()
    s = store.fresh(sess['game'], side, sess['sides'])
    pack = None
    if (Path(root) / 'startup.json').is_file():   # 数据包目录由启动阶段确定
        if str(ws.LOOP.parent) not in sys.path:
            sys.path.append(str(ws.LOOP.parent))
        from startup.package import Package
        pack = Package.open(root).pack()['pack_dir']
    b = sess['bindings']
    if b.get('start_vsav') and b.get('module'):
        batch.start(s, ws.resolve(root, b['start_vsav']['path']), ws.resolve(root, b['module']['path']),
                    sess.get('start', {}).get('first'), pack)
    index = (sess.get('rules') or {}).get('index')
    docs = rules.load(ws.resolve(root, index)) if index else rules.load()
    s['library'] = {k: d['sha256'] for k, d in docs.items()}
    s['simulation_only'] = bool(simulation)
    store.create(target, s)


def assemble(root, side, branch='main'):
    """统一初始化记忆库、方向台方案、调度器和执行目录。已装配时只回报现状，不重建。"""
    root = Path(root).resolve()
    sess = ws.load(root)
    mode = ws.mode_of(sess, side, branch)
    ws.guard(mode, 'assemble')
    need(branch == 'main', 'use_branch', '试算分支用 branch 命令从主线分出')
    p = ws.layout(root, sess, side, branch)
    bound = ws.check_bindings(root, sess)
    if p['run'].is_file():
        return dict(created=False, identity=ws.identity(sess, side, branch), mode=mode, bindings=bound,
                    components=components(root, sess, side, branch))
    need(bound['ok'], 'bindings', '绑定的文件不符，不能装配：' + '；'.join(bound['problems']))
    scheduler, wire = loop()
    for k in ('seat', 'plan', 'batches', 'handoff'):
        p[k].mkdir(parents=True, exist_ok=True)
    made = []
    try:
        memory = plan = None
        if (sess.get('components', {}).get('memory') or {}).get('enabled'):
            if not p['memory'].is_file():
                new_memory(root, sess, side, p['memory'], ws.MATRIX[mode]['trial'])
                made.append(p['memory'])
            memory = p['memory']
        src = sess['seats'][side].get('plan')
        if src:
            plan = p['plan'] / 'plan-1.json'
            if not plan.is_file():
                full = ws.resolve(root, src)
                need(full.is_file(), 'missing_file', '找不到方向台方案：' + str(full))
                shutil.copyfile(str(full), str(plan))
                made.append(plan)
        cfg = scheduler_config(root, sess, side, branch)
        made.append(p['run'])
        if memory or plan:
            ex = sess.get('components', {}).get('executor') or {}
            wire.link(p['run'], cfg, memory, plan, sess.get('start', {}).get('turn'), p['work'],
                      ws.MATRIX[mode]['trial'], bool(ex.get('native_track')))
        else:
            sch = scheduler.Scheduler(p['run'])
            try:
                sch.init(cfg)
            finally:
                sch.db.close()
    except Exception:
        for f in made:  # 本次新建的文件撤掉，留下的目录可重入
            if f.is_file():
                try:
                    f.unlink()
                except OSError:
                    pass
        raise
    ws.write_json(p['control'], fresh_control())
    with Seat(root, side, branch) as seat:
        status = seat.open().status()
    return dict(created=True, identity=ws.identity(sess, side, branch), mode=mode, bindings=bound,
                components=components(root, sess, side, branch), scheduler=status)


def branch(root, side, name, note=''):
    """从主线分出试算分支。记忆库用 fork，调度器另开一个库，都放在 sim/ 下，主线文件一字不动。"""
    root = Path(root).resolve()
    sess = ws.load(root)
    ws.guard(ws.mode_of(sess, side), 'branch')
    need(ws.NAME.match(name) and name != 'main', 'bad_name', '分支名不合法')
    need(not any(b['side'] == side and b['id'] == name for b in sess.get('branches', [])), 'exists', '分支已存在')
    main = ws.layout(root, sess, side)
    need(main['run'].is_file(), 'not_assembled', '主线尚未装配')
    scheduler, wire = loop()
    with Seat(root, side) as seat:
        s = seat.open().s
        origin = dict(scheduler_seq=seat.sch.seq, snapshot=s['snapshot'], clock=dict(s['clock']))
        base = dict(clock=dict(s['clock']), snapshot=s['snapshot'], pending=s['pending'], facts=dict(s['facts']),
                    directions=list(s['directions']))
        plan_now = s['links'].get('plan')
    entry = dict(id=name, side=side, mode='simulation', parent='main', created=ws.now(), note=note)
    trial = dict(sess, branches=sess.get('branches', []) + [entry])
    p = ws.layout(root, trial, side, name)
    need(not p['seat'].exists(), 'exists', '分支目录已存在：' + str(p['seat']))
    for k in ('seat', 'plan', 'batches', 'handoff'):
        p[k].mkdir(parents=True, exist_ok=True)
    try:
        memory = plan = None
        if main['memory'].is_file():
            store = wire.mem()[0]
            origin['memory_seq'] = store.fork(main['memory'], p['memory'], name)['origin']['seq']
            memory = p['memory']
        if plan_now and Path(plan_now).is_file():
            plan = p['plan'] / 'plan-1.json'
            shutil.copyfile(plan_now, str(plan))
        cfg = scheduler_config(root, trial, side, name)
        cfg.update(base)
        cfg['links']['origin'] = origin
        if memory or plan:
            wire.link(p['run'], cfg, memory, plan, base['clock']['turn'], p['work'], True, False)
        else:
            sch = scheduler.Scheduler(p['run'])
            try:
                sch.init(cfg)
            finally:
                sch.db.close()
    except Exception:
        shutil.rmtree(str(p['seat']), True)
        raise
    entry['from'] = origin
    ws.write_json(p['control'], fresh_control())
    ws.save(root, trial, sess['revision'])
    return dict(identity=ws.identity(trial, side, name), path=str(p['seat']), origin=origin)


# 控制状态 --------------------------------------------------------------
def fresh_control():
    return dict(state='running', holder='model', scope=None, native=False, saved=None, queued=[], since=None,
                reason=None, inflight=None)


def control_state(seat):
    c = fresh_control()
    if seat.p['control'].is_file():
        c.update(ws.read_json(seat.p['control']))
    return c


def brief(ins):
    if not ins:
        return None
    return {k: ins[k] for k in ('id', 'kind', 'to', 'by', 'level', 'focus', 'choice', 'key', 'item', 'reason')
            if k in ins}


def current_authority(sch):
    s = sch.s
    return dict(permission=s['permission'], delegated=list(s['delegated']), defaults=dict(s['defaults']),
                authors=dict(s['authors']), stop=s['stop'])


def record(seat, c, cmd, reason, effect, before=None, after=None, by='player', **extra):
    """写控制状态和控制日志。口令不进日志。"""
    sch = seat.sch
    rows = ws.read_jsonl(seat.p['log'])
    row = dict(n=len(rows) + 1, at=ws.now(), cmd=cmd, by=by, reason=reason, effect=effect, state=c['state'],
               holder=c['holder'], scheduler=dict(seq=sch.seq, clock=dict(sch.s['clock']), open=brief(sch.s['open']),
                                                  snapshot=sch.s['snapshot']))
    if before is not None:
        row['before'] = before
    if after is not None:
        row['after'] = after
    row.update(extra)
    ws.write_json(seat.p['control'], c)
    ws.append_jsonl(seat.p['log'], row)
    return row


def check_token(seat, token):
    want = seat.sess['seats'][seat.side].get('auth', {}).get('player')
    if want:
        need(token is not None and hashlib.sha256(str(token).encode('utf8')).hexdigest() == want, 'token',
             '这条命令只有玩家能下，口令不符')


def at_boundary(ins):
    """没有正在办理的模型调用、执行或待确认回执时，授权改动可以立即生效。"""
    return not ins or ins['kind'] in SAFE_KINDS or ins['kind'] == 'WAIT' and ins.get('choice') != 'confirm'


def write_authority(sch, change, drop):
    """把授权改动写进调度状态并记入其日志。

    调度器没有改授权的公开入口（接管机制归模块 08），这里是唯一直接写调度状态的地方：
    只动 permission、delegated、defaults、authors、stop 五个配置字段和 validated，
    与调度器自己的写入走同一笔事务。drop 为真时撤下尚未办理的指令，让调度器按新授权重发。
    """
    with sch.tx():
        s = sch.s
        for k in AUTH_KEYS:
            if k in change:
                s[k] = change[k]
        if change.get('revalidate'):
            s['validated'] = False
        if drop and s['open'] and s['open']['kind'] != 'STOP':
            s['open'] = None
        sch.save('control', dict(change, why='session'))


def apply(seat, c, change, force=False):
    """改动落到调度器。返回 immediate、forced 或 queued。立即生效时，先前排队的改动一并生效，同一项以这次的为准。"""
    ins = seat.sch.s['open']
    now = at_boundary(ins)
    if not now and not force:
        c['queued'].append(change)
        return 'queued'
    need(now or ins['kind'] == 'MODEL', 'busy', '只有未答复的模型调用可以强制撤下。执行和回执须先报回')
    merged = {}
    for x in c['queued'] + [change]:
        merged.update(x)
    write_authority(seat.sch, merged, True)
    c['queued'] = []
    return 'immediate' if now else 'forced'


def flush(seat):
    """刚报回结果后调用：排队的改动此时生效。新发出但尚未交给任何人的指令一并撤下重发。"""
    c = control_state(seat)
    if not c['queued']:
        return False
    merged = {}
    for change in c['queued']:
        merged.update(change)
    write_authority(seat.sch, merged, True)
    c['queued'] = []
    record(seat, c, 'apply-queued', '排队的授权改动在结果报回后生效', 'applied', after=current_authority(seat.sch),
           by='session')
    return True


# 指令转交 --------------------------------------------------------------
def paused_view(seat, c):
    return dict(paused=True, since=c['since'], reason=c['reason'], open=brief(seat.sch.s['open']),
                note='已暂停。用 resume 恢复；正在办理的执行回执仍可报回')


def gate(seat, op):
    ws.guard(seat.mode, op)
    seat.open()
    c = control_state(seat)
    if c['state'] == 'paused':
        ins = seat.sch.s['open']
        inflight = ins and ins['kind'] in RECEIPT_KINDS
        need(op in ('report', 'executed') and inflight, 'paused', '已暂停（{}）。用 resume 恢复'.format(c['reason']))
    return c


def step(seat):
    ws.guard(seat.mode, 'step')
    seat.open()
    c = control_state(seat)
    if c['state'] == 'paused':
        return paused_view(seat, c)
    return loop()[1].step(seat.sch)


def after(seat, out):
    """报回之后：排队的改动生效，暂停时不再发新指令。"""
    changed = flush(seat)
    c = control_state(seat)
    if c['state'] == 'paused':
        if c.get('inflight'):
            c['inflight'] = None
            ws.write_json(seat.p['control'], c)
        if isinstance(out, dict) and 'next' in out:
            out['next'] = paused_view(seat, c)
    elif changed and isinstance(out, dict) and 'next' in out:
        out['next'] = loop()[1].step(seat.sch)
    return out


def report(seat, result):
    gate(seat, 'report')
    return after(seat, seat.sch.report(result))


def executed(seat, batch_dir):
    gate(seat, 'executed')
    bad = loop()[1].ungated(seat.sch, batch_dir)
    need(not bad, 'ungated', '正式线拒收该批次：' + '；'.join(bad))
    return after(seat, loop()[1].executed(seat.sch, batch_dir))


def submit_l3(seat, reply):
    gate(seat, 'l3')
    return after(seat, loop()[1].submit_l3(seat.sch, reply))


def use_board(seat, plan):
    gate(seat, 'board')
    src = Path(plan)
    need(src.is_file(), 'missing_file', '找不到方案文件')
    seat.p['plan'].mkdir(parents=True, exist_ok=True)
    n = len(list(seat.p['plan'].glob('plan-*.json'))) + 1
    target = seat.p['plan'] / 'plan-{}.json'.format(n)
    shutil.copyfile(str(src), str(target))
    return loop()[1].use_board(seat.sch, target)


# 玩家控制命令 ------------------------------------------------------------
def pause(seat, reason, by='player'):
    """暂停。正在办理的执行回执仍可报回，之后不再发新指令。任何人都可以暂停。"""
    ws.guard(seat.mode, 'control')
    seat.open()
    need(reason, 'reason', '暂停须写明原因')
    c = control_state(seat)
    need(c['state'] != 'paused', 'already', '已经是暂停状态')
    ins = seat.sch.s['open']
    inflight = bool(ins and ins['kind'] in RECEIPT_KINDS)
    c.update(state='paused', since=ws.now(), reason=reason, inflight=ins['id'] if inflight else None)
    return record(seat, c, 'pause', reason, 'after_receipt' if inflight else 'immediate', by=by)


def resume(seat, token=None, go=False, stop=None, reason=''):
    """解除暂停。go 为真时同时答复调度器的 STOP，授权继续，可带新的授权终点。"""
    ws.guard(seat.mode, 'control')
    sch = seat.open()
    check_token(seat, token)
    c = control_state(seat)
    need(c['state'] == 'paused' or go, 'already', '当前没有暂停。授权越过终点继续时加 --continue')
    before = current_authority(sch)
    out = None
    if go:
        need(sch.s['stopped'], 'not_stopped', '调度器没有停在终点')
        need(sch.s['stopped'] != '终局', 'final', '对局已到终局，不能继续')
        clock = sch.s['clock']
        if stop is None:
            standing = seat.sess['seats'][seat.side].get('stop')
            if standing and (standing['turn'], standing['sop']) > (clock['turn'], clock['sop']):
                stop = standing
        else:
            bad = ws.node_problems(stop, sch.s['sop'], clock)
            need(not bad, 'bad_stop', '；'.join(bad))
            set_seat(seat, dict(stop=stop))
        ins = sch.next()
        need(ins['kind'] == 'STOP', 'not_stopped', '当前指令不是 STOP')
        r = dict(id=ins['id'], stop=stop)
        r['continue'] = True
        if token is not None:
            r['token'] = token
        out = sch.report(r)
    c.update(state='running', since=None, reason=None, inflight=None)
    row = record(seat, c, 'resume', reason, 'immediate', before=before, after=current_authority(sch))
    if out:
        row['scheduler_status'] = out
    return row


def native(sch):
    """调度器自带接管入口（模块 08）时用它；没有时由会话层降权代替。"""
    return NATIVE and hasattr(sch, 'takeover')


def parse_scope(scope, cur):
    """接管范围。all 为整局；item:事项号 收回某个事项；choice:名称 收回某项规则选择；level:层级 收回某层计划。

    返回 (事项号列表, 授权改动)。事项交调度器的接管入口，选择和层级由会话层改授权。
    """
    items, change = [], {}
    for part in scope.split(','):
        kind, _, name = part.partition(':')
        need(kind in ('item', 'choice', 'level') and name, 'bad_scope',
             '接管范围写 all、item:事项号、choice:名称 或 level:层级')
        if kind == 'item':
            items.append(name)
        elif kind == 'choice':
            need(cur['permission'] == 'execute', 'bad_scope', '当前没有委托任何规则选择')
            need('*' not in cur['delegated'], 'bad_scope',
                 '委托清单是 *，无法只收回一项。先用 grant 把 delegated 写成明确清单，或接管全部')
            left = change.get('delegated', list(cur['delegated']))
            need(name in left, 'bad_scope', '该选择本来就没有委托：' + name)
            change['delegated'] = [x for x in left if x != name]
        else:
            need(name in ws.RANK, 'bad_scope', '层级取 ' + '、'.join(ws.RANK))
            authors = change.get('authors', dict(cur['authors']))
            authors[name] = 'player'
            change['authors'] = authors
    return items, change


def takeover(seat, token=None, scope='all', reason='', force=False):
    """玩家接管。已发生的付款、掷骰和对手选择不动；正在办理的执行等回执入账后才生效。

    整局和事项的接管交给调度器的 takeover；规则选择和计划层级的接管由会话层收回对应授权。
    """
    ws.guard(seat.mode, 'control')
    sch = seat.open()
    check_token(seat, token)
    need(reason, 'reason', '接管须写明原因')
    c = control_state(seat)
    need(c['holder'] == 'model', 'already', '已经由玩家接管（范围 {}）。先 handback 再重新接管'.format(c['scope']))
    cur = current_authority(sch)
    scope = scope or 'all'
    extra = {}
    if scope == 'all' and native(sch):
        r = dict(reason=reason, scope='all')
        if token is not None:
            r['token'] = token
        out = sch.takeover(r)
        c.update(holder='player', scope='all', native=True, saved=None)
        effect = 'after_receipt' if out.get('after') else 'immediate'
        extra = dict(dropped=out.get('dropped'), after_instruction=out.get('after'),
                     suspended=out.get('suspended'))
    elif scope == 'all':
        c.update(holder='player', scope='all', native=False, saved={k: cur[k] for k in AUTH_KEYS if k != 'stop'})
        effect = apply(seat, c, dict(permission='plan_only'), force)
    else:
        items, change = parse_scope(scope, cur)
        need(not items or native(sch), 'bad_scope', '调度器没有按事项接管的入口')
        need(not (items and change), 'bad_scope', '事项的接管和选择、层级的接管分两次下')
        if items:
            r = dict(reason=reason, scope=items)
            if token is not None:
                r['token'] = token
            out = sch.takeover(r)
            # 事项收回后由调度器发 WAIT unresolved 让玩家处理，不需要整局交回
            return record(seat, c, 'takeover', reason, 'immediate', before=cur, after=cur, scope=scope,
                          dropped=out.get('dropped'), suspended=out.get('suspended'))
        c.update(holder='player', scope=scope, native=False, saved={k: cur[k] for k in AUTH_KEYS if k != 'stop'})
        effect = apply(seat, c, change, force)
    return record(seat, c, 'takeover', reason, effect, before=cur, after=current_authority(sch), scope=c['scope'],
                  **extra)


def handback(seat, token=None, snapshot=None, reason=''):
    """交回。玩家动过盘面时给出新的盘面指纹，调度器据此重新校验起点。"""
    ws.guard(seat.mode, 'control')
    sch = seat.open()
    check_token(seat, token)
    c = control_state(seat)
    need(c['holder'] == 'player', 'already', '当前没有接管')
    cur = current_authority(sch)
    done = dict(holder='model', scope=None, saved=None, native=False, state='running', since=None, reason=None)
    if c.get('native'):
        ins = sch.s['open']
        need(not (ins and ins['kind'] in RECEIPT_KINDS) and not sch.s['confirm'], 'busy',
             '有正在办理的执行或待确认的回执，先报回结果再交回')
        ins = sch.next()
        need(ins['kind'] == 'WAIT' and ins.get('choice') == 'control', 'busy',
             '调度器当前不是等玩家交回，而是 ' + ins['id'])
        r = dict(id=ins['id'], handback=True)
        if snapshot is not None:
            r['snapshot'] = snapshot
        if token is not None:
            r['token'] = token
        moved = snapshot is not None and snapshot != sch.s['snapshot']
        sch.report(r)
        c.update(done)
        return record(seat, c, 'handback', reason, 'immediate', before=cur, after=current_authority(sch),
                      revalidate=moved, snapshot=snapshot)
    if c['queued']:  # 接管还在排队，没有落到调度器，直接撤销
        need(snapshot is None, 'busy', '接管尚未生效，不能带新盘面交回')
        c.update(done, queued=[])
        return record(seat, c, 'handback', reason, 'cancelled-queued', before=cur, after=cur)
    need(at_boundary(sch.s['open']), 'busy', '有正在办理的指令，先报回结果再交回')
    change = dict(c['saved'], revalidate=True)
    if snapshot is not None and snapshot != sch.s['snapshot']:
        sch.note(dict(snapshot=snapshot), 'handback')
    write_authority(sch, change, True)
    c.update(done)
    return record(seat, c, 'handback', reason, 'immediate', before=cur, after=current_authority(sch),
                  revalidate=True, snapshot=snapshot)


def set_seat(seat, change):
    """把常设授权写回 session.json。"""
    sess = ws.load(seat.root)
    sess['seats'][seat.side].update(change)
    seat.sess = ws.save(seat.root, sess, sess['revision'])


def grant(seat, token=None, change=None, invalidate=(), reason='', force=False):
    """修改常设授权：permission、delegated、defaults、authors、stop。

    会话层降权式的接管期间，除 stop 外留到交回时生效；调度器自己的整局接管不改授权字段，改动立即写入。
    """
    ws.guard(seat.mode, 'control')
    sch = seat.open()
    check_token(seat, token)
    change = dict(change or {})
    need(change or invalidate, 'empty', '没有要改的内容')
    need(set(change) <= set(AUTH_KEYS), 'bad_change', '只能改 ' + '、'.join(AUTH_KEYS))
    need(reason, 'reason', '修改授权须写明原因')
    cur = current_authority(sch)
    if 'authors' in change:
        authors = dict(ws.AUTHORS)
        authors.update(seat.sess['seats'][seat.side].get('authors', {}))
        authors.update(change['authors'])
        change['authors'] = authors
    trial = dict(seat.sess, seats=dict(seat.sess['seats']))
    trial['seats'][seat.side] = dict(trial['seats'][seat.side], **change)
    bad = ws.validate(trial, seat.root)
    need(not bad, 'bad_change', '；'.join(bad))
    if change.get('stop'):
        bad = ws.node_problems(change['stop'], sch.s['sop'], sch.s['clock'])
        need(not bad, 'bad_stop', '；'.join(bad))
    c = control_state(seat)
    effect = 'none'
    if change:
        set_seat(seat, change)
        live = dict(change)
        if c['holder'] == 'player' and c['saved'] is not None:
            c['saved'].update({k: v for k, v in change.items() if k != 'stop'})
            live = {k: v for k, v in change.items() if k == 'stop'}
            effect = 'at_handback'
        if live:
            effect = apply(seat, c, live, force)
    if invalidate:
        sch.note(dict(invalidate=list(invalidate), events=['control:grant@{}'.format(seat.sess['revision'])]),
                 'grant')
    return record(seat, c, 'grant', reason, effect, before=cur, after=current_authority(sch),
                  change=change, invalidate=list(invalidate), revision=seat.sess['revision'])
