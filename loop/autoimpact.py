"""观测或回执之后自动判断受影响的目标，并把最小复评范围报回调度器。

链路：感知快照 → perception/diff.match（触发表）+ host_adapter/board_facts（格子标记、关键单位）
      → 与调度器上次记下的事实值比较 → host_adapter/feedback（给了验收目标时）或 planning/index.impact
      → 合并触发表与影响范围的 invalidate → Scheduler.note（可信更新，不经报回白名单）。

不需要外部手填 invalidate：只要宿主在每个读点交回当前盘面（view），失效的计划键、要重开的事项都由这里算。
上次的事实值取自调度器 s['facts']，重启后照样能比较；同一盘面再看一次不会重复失效。
看不到或读不出的事实不写进调度器，也不当成“没变”：关注它的事项改为 blocked（premise_unknown），
等事实重新取准后才放回。

view（宿主每次给出）：
  snapshot  perception 快照（reader.read_save 的输出，带 viewer）
  pack      perception.base.Pack
  read      该快照对应的调度器盘面指纹，缺省取 snapshot.source.sha256；须与调度器当前 snapshot 一致
  triggers  ocs-perception/triggers/1 触发表（可省）；其中的触发条件也可以引用 board 里的事实名
  board     host_adapter/board_facts 的事实声明 {名称: {kind: hex_marker|holder|present|unit_status, ...}}（可省）
  world     规则计算类事实用的 perception.world.World（可省）
另需 plan（planning 的回合计划 ocs-plan/1）、links（方向与 L4 的关联，可省）、
items（计划任务号 → 调度器事项号，缺省同名）、acceptance（可省，见 draft）。
"""
import copy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RANK = ['L4', 'ORG', 'L3', 'L2', 'L1', 'L0']
OPEN_ITEM = ('ready', 'active', 'blocked')
TRIGGERS = 'ocs-perception/triggers/1'


def _path():
    if str(ROOT) not in sys.path:
        sys.path.append(str(ROOT))


def need(ok, msg):
    if not ok:
        raise ValueError(msg)


def _level(key):
    head = str(key).split(':')[0]
    return head if head in RANK else 'L1'


def _board_triggers(spec, names, board):
    """触发表里引用 board 事实的条件：按 perception/diff 的同一套 op 校验。"""
    from perception import diff
    extra = [t for t in spec.get('triggers', []) if t.get('fact') not in names]
    if extra:
        need(all(t.get('fact') in board for t in extra), '触发条件引用了未声明的事实')
        diff.check_spec(dict(schema=TRIGGERS, facts=[dict(name=n) for n in board], triggers=extra))
    return extra


def match(view, known):
    """当前快照对上次事实值的变化，输出与 perception/diff.match 相同的结果信封（feedback 的 observation）。"""
    _path()
    from perception import base, diff
    from host_adapter import board_facts
    snap, pack = view['snapshot'], view.get('pack')
    need(isinstance(snap, dict) and snap.get('schema') == 'ocs-perception/snapshot/1', '须给感知快照')
    spec = copy.deepcopy(view.get('triggers') or dict(schema=TRIGGERS, facts=[], triggers=[]))
    board = dict(view.get('board') or {})
    names = [f.get('name') for f in spec.get('facts', [])]
    need(not set(names) & set(board), '触发表与盘面事实重名：' + '、'.join(sorted(set(names) & set(board))))
    extra = _board_triggers(spec, names, board)
    spec['triggers'] = [t for t in spec.get('triggers', []) if t.get('fact') in names]
    try:
        obs = diff.match(spec, snap, pack, known={k: known[k] for k in names if k in known},
                         world_after=view.get('world'))
        values, lost = board_facts.project(snap, pack, board) if board else ({}, {})
    except base.PerceptionError as e:
        raise ValueError('感知失败（%s）：%s' % (e.code, e.message))
    res = obs['result']
    sha = snap['source']['sha256']
    for n in sorted(board):
        v = values.get(n)
        res['facts'][n] = res['report']['facts'][n] = v
        if n in lost:
            res['unknown'][n] = lost[n]
        elif n in known and known[n] != v:
            res['changed'][n] = dict(before=known[n], after=v)
    for t in extra:
        n = t['fact']
        if n in lost and t['when']['op'] != 'unknown':
            continue
        if diff._fires(t, known.get(n), values.get(n), n not in known):
            res['fired'].append(dict(id=t['id'], fact=n, op=t['when']['op'], value=t['when'].get('value'),
                                     before=known.get(n), after=values.get(n), wake=t.get('wake', []),
                                     invalidate=t.get('invalidate', []), level=t.get('level'),
                                     text=t.get('text', ''), basis='observed'))
            rep = res['report']
            rep['invalidate'] += [x for x in t.get('invalidate', []) if x not in rep['invalidate']]
            res['wake'] += [x for x in t.get('wake', []) if x not in res['wake']]
            rep['events'].append('trigger:%s@%s' % (t['id'], sha[:12]))
    return obs


def _watchers(plan, names, links, clock):
    """关注这些事实、且仍未结束的计划任务。"""
    from planning.index import build, OPEN
    from planning.deps import evaluate
    index, states = build(plan, links), evaluate(plan, clock)['tasks']
    out = {}
    for n in names:
        for k in index['up'].get('fact:' + n, []):
            kind, i = k.split(':', 1)
            for tid in ([i] if kind == 'task' else [t['id'] for t in plan['tasks'] if t['objective'] == i]):
                if states[tid]['state'] in OPEN:
                    out.setdefault(tid, []).append(n)
    return out


def draft(s, view, plan, links=None, items=None, acceptance=None, instruction=None):
    """纯计算，不写任何东西。s 为调度器状态（Scheduler.s）。返回结果，其中 note 是要交 Scheduler.note 的可信更新。

    acceptance（可省）：{specs, states, bindings, facts, published}，给出时整条走 host_adapter.feedback：
    验收状态变化（goal_status）与盘面变化一起进 impact，report 的 facts/events/invalidate 原样并入；
    facts 是本读点的验收事实（acceptance/facts.schema.json，snapshot 须为同一盘面），published 为真时按
    调度器 plans 绑定 L3 版本。
    """
    _path()
    from planning.index import impact
    need(plan.get('side') == s['side'] and plan.get('turn') == s['clock']['turn'], '计划的阵营或回合与调度器不符')
    snap = view['snapshot']
    read = view.get('read', snap.get('source', {}).get('sha256'))
    need(read == s['snapshot'], '观测读点 %s 与调度器盘面 %s 不符' % (read, s['snapshot']))
    need(snap.get('viewer') == s['side'], '观测视角与本方不符')
    clock = dict(turn=s['clock']['turn'], sop=s['clock']['sop'])
    obs = match(view, s['facts'])
    res = obs['result']
    unknown = dict(res['unknown'])
    seen = set(s.get('seen_events', []))
    frame = None
    if acceptance:
        from host_adapter.feedback import feedback
        a = acceptance

        ask = dict(id=(instruction or {}).get('id', 'impact'), kind='SURVEY')
        frame = feedback(plan, a['specs'], a.get('states') or {}, a['facts'], ask,
                         a['bindings'], observation=obs, links=links, seen=sorted(seen),
                         published=s['plans'] if a.get('published') else None)
        rep, hit = frame['report'], frame['impact']
        events, invalidate = list(rep['events']), list(rep['invalidate'])
        facts = {k: v for k, v in rep.get('facts', {}).items() if k not in unknown}
    else:
        rep = res['report']
        events = [e for e in rep['events'] if e not in seen]
        invalidate = list(rep['invalidate']) if events else []          # 同一触发已入账：重放不再失效
        changes = dict(facts={n: dict(old=c['before'], new=c['after'])
                              for n, c in res['changed'].items() if n not in unknown})
        hit = impact(plan, changes, links=links, clock=clock) if changes['facts'] else None
        if hit:
            invalidate += [k for k in hit['invalidate'] if k not in invalidate]
        facts = {k: v for k, v in rep['facts'].items() if k not in unknown}
    mapping = dict(items or {})
    rows, unmapped = {}, []
    sha = snap['source']['sha256']
    if (hit and hit['items'] or invalidate) and not events:
        events = ['impact:%s' % sha[:12]]

    def row(tid, **body):
        iid = mapping.get(tid, tid)
        cur = s['items'].get(iid)
        if cur is None:
            unmapped.append(tid)
            return
        if cur['status'] not in OPEN_ITEM:
            return
        rows.setdefault(iid, dict(id=iid)).update(body)

    why = {a['key'][5:]: a for a in (hit or {}).get('affected', []) if a['key'].startswith('task:')}
    for tid in (hit or {}).get('items', []):
        a = why.get(tid, {})
        row(tid, status='ready', cleared=False, batch=None,
            reopened=dict(by='impact', action=a.get('action'), why=a.get('why'), events=events, snapshot=sha))
    held = _watchers(plan, sorted(unknown), links, clock) if unknown else {}
    for tid, names in sorted(held.items()):
        row(tid, status='blocked', cleared=False, batch=None, premise_unknown=sorted(names),
            held='前提事实读不出：' + '；'.join('%s（%s）' % (n, unknown[n]) for n in sorted(names)))
    release = []
    for iid, cur in sorted(s['items'].items()):
        if cur.get('premise_unknown') and cur['status'] == 'blocked' and iid not in rows \
                and not set(cur['premise_unknown']) & set(unknown):
            rows[iid] = dict(id=iid, status='ready', premise_unknown=[], held=None)
            release.append(iid)
    levels = [_level(k) for k in invalidate] + [a['level'] for a in (hit or {}).get('affected', [])]
    level = min(levels, key=RANK.index) if levels else None
    # 与 planning/index.impact 同一口径，但计入触发表点名的失效：方向失效则其下的 L2 也要复评
    dirs = sorted({o['direction'] for o in plan['objectives'] if o.get('direction')})
    l2 = 'L2:%d' % plan['turn']
    keep = ['L4', 'ORG'] + ['L3:' + d for d in dirs if 'L3:' + d not in invalidate] + (
        [] if l2 in invalidate or any(k.startswith('L3:') for k in invalidate) else [l2])
    note = {}
    new_facts = {k: v for k, v in facts.items() if s['facts'].get(k, object()) != v}
    if new_facts:
        note['facts'] = new_facts
    if invalidate:
        note['invalidate'] = invalidate
    if rows:
        note['items'] = [rows[k] for k in sorted(rows)]
    if note and events:
        note['events'] = events
    if not note:
        state = 'quiet'
    elif not res['changed'] and not invalidate and not rows:
        state = 'baseline'
    else:
        state = 'changed'
    return dict(state=state, snapshot=sha, read=read, facts=facts, changed=res['changed'], unknown=unknown,
                fired=res['fired'], events=events, invalidate=invalidate, level=level, keep=keep,
                reopen=sorted(k for k, r in rows.items() if r.get('reopened')),
                hold=sorted(k for k, r in rows.items() if r.get('premise_unknown')), release=release,
                unmapped=sorted(set(unmapped)), impact=hit, frame=frame, observation=obs, note=note)


def observe(sch, view, plan, links=None, items=None, acceptance=None, instruction=None, why='impact'):
    """draft 之后把 note 交 Scheduler.note。有正在办理的执行或模型调用时由 note 拒绝（ValueError）。"""
    out = draft(sch.s, view, plan, links=links, items=items, acceptance=acceptance, instruction=instruction)
    if out['note']:
        sch.note(out['note'], why)
        out['seq'] = sch.seq
    return out


def hook(source):
    """把宿主的 source(payload) 包成 Runtime 用的钩子。source 返回 None 表示本读点没有观测（照实记 skipped），
    否则返回 dict(view=..., plan=..., links=..., items=..., acceptance=...)，或把 view 的键直接平铺在顶层。"""
    def run(rt, ins, report):
        got = source(rt.payload(ins, report=report))
        if got is None:
            return dict(state='skipped')
        got = dict(got)
        view = got.pop('view', None) or {k: got.pop(k) for k in
                                         ('snapshot', 'pack', 'read', 'triggers', 'board', 'world') if k in got}
        return observe(rt.sch, view, got.pop('plan'), instruction=dict(id=ins['id'], kind=ins['kind']), **got)
    run.is_hook = True
    return run


def summary(out):
    """写进运行轨迹的简要结果。"""
    return {k: out[k] for k in ('state', 'snapshot', 'invalidate', 'reopen', 'hold', 'release', 'unmapped', 'level')
            if k in out and (out[k] or k == 'state')}
