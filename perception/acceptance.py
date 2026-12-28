"""感知快照 → 验收事实（acceptance/facts.schema.json）。

把 reader.read_save 的快照投影成验收层按路径取值的事实；动作前后各投影一份，交 acceptance/layers.effects。
compare 只用来核对两份快照属于同一模组、同一视角，并核对投影没有漏掉变化，不替代两份事实。
阵营、主图、阵亡区全部来自数据包；回合和节点由调用方（调度器）给出，快照本身只有模组的阶段号。
看不到或读不出的内容写进 unknown，不当作空或零。
"""
from . import diff
from .base import need

UNITS = diff.UNITS


def _bad_clock(c):
    return not (isinstance(c, dict) and all(isinstance(c.get(k), int) and not isinstance(c.get(k), bool)
                                            and c[k] >= 0 for k in ('turn', 'sop')))


def project(snap, pack, clock, events=None, events_complete=False, provider=None):
    """一份快照的验收事实。

    units：每枚单位一项，含 side、category、name、map、hex（只在主图且有格号时）、place
    （on_map / off_map / eliminated，阵亡区来自数据包 calendar.holding.dead）和原生状态字段（如 mode、active、reduced、T）。
    resources：补给与运输算子各自的 T，以及主图各格本方（viewer）的 T 合计。
    hexes：主图上有算子的格的 holder、units、markers；holder 只看地面算子，不是规则意义的控制权。
    """
    need(snap.get('schema') == 'ocs-perception/snapshot/1', 'bad_request', '须给感知快照')
    need(pack is not None, 'bad_request', '投影验收事实需要数据包（阵营、主图）')
    need(not _bad_clock(clock), 'bad_request', 'clock 须有非负整数 turn、sop')
    main, dead = diff._roles(pack)
    viewer = snap.get('viewer')
    units, resources, hexes, unknown = {}, {}, {}, []
    totals, here = {}, {}
    masked_hexes, unread_hexes = set(), set()
    for p in snap['pieces']:
        on_main = p['map'] == main
        if p['category'] == 'masked':
            row = dict(map=p['map'], place='on_map' if on_main else 'off_map')
            if on_main and p['hex']:
                row['hex'] = p['hex']
                masked_hexes.add(p['hex'])
            units[p['id']] = row
            unknown.append(['units', p['id']])       # 身份和状态都看不到，整项未知
            continue
        if on_main and p['hex']:
            here.setdefault(p['hex'], []).append(p)
        if p['category'] not in UNITS:
            continue
        row = dict(p['state'])
        row.update(side=p['side'], category=p['category'], name=p['name'], map=p['map'],
                   place='eliminated' if p['map'] in dead else 'on_map' if on_main else 'off_map')
        if on_main and p['hex']:
            row['hex'] = p['hex']
        elif on_main:
            unknown.append(['units', p['id'], 'hex'])
        if p['side'] is None:
            unknown.append(['units', p['id'], 'side'])
        units[p['id']] = row
        if p['category'] in ('supply', 'transport'):
            t = p['state'].get('T')
            if 'state' in p['unknown'] or t is None:
                unknown.append(['resources', p['id']])
                if on_main and p['hex']:
                    unread_hexes.add(p['hex'])
                continue
            resources[p['id']] = dict(T=t)
            if on_main and p['side']:
                totals[p['side']] = totals.get(p['side'], 0) + t
                if p['hex'] and (viewer is None or p['side'] == viewer):
                    resources.setdefault(p['hex'], dict(T=0))['T'] += t
    for s in pack.sides:
        resources['side:' + s] = dict(T=totals.get(s, 0))
        if viewer and s != viewer:
            unknown.append(['resources', 'side:' + s])     # 对方遮蔽或隐藏的补给看不全
    for h in sorted(unread_hexes):
        unknown.append(['resources', h])
    for h, ps in sorted(here.items()):
        hexes[h] = dict(holder=diff.holder(ps, pack.sides),
                        units=sorted(p['id'] for p in ps if p['category'] in UNITS),
                        markers=sorted(p['name'] for p in ps if p['category'] not in UNITS and p['name']))
    for h in sorted(masked_hexes):
        unknown.append(['hexes', h, 'holder'])         # 格内有看不清身份的算子，占据方未知
    complete = []
    if not (snap.get('unknown') or {}).get('hidden_from_viewer'):
        complete.append('units')
    if events is not None and events_complete:
        complete.append('events')
    out = dict(snapshot=snap['source']['sha256'],
               provider=provider or 'perception@{}:{}'.format(pack.id, pack.meta['version']),
               clock=dict(clock), units=units, resources=resources, hexes=hexes,
               values=dict(phase=snap['clock']['phase']) if snap['clock'].get('phase') is not None else {},
               complete=complete, unknown=unknown)
    if snap['clock'].get('phase') is None:
        unknown.append(['values', 'phase'])
    if viewer:
        out['viewer'] = viewer
    if events is not None:
        out['events'] = [dict(e) for e in events]
    return out


def project_pair(a, b, pack, clocks, events=None, events_complete=False):
    """动作前后两份验收事实。clocks = (动作前时点, 动作后时点)。

    events 为动作后已入账的事件（来自已核验回执和账本，只放进动作后那份），这里不从盘面推断事件。
    compare 报告的每一项单位变化都须在投影里看得到或标为未知，否则报错。
    """
    rep = diff.compare(a, b, pack)
    before = project(a, pack, clocks[0])
    after = project(b, pack, clocks[1], events=events, events_complete=events_complete)
    data = rep['result']
    missed = []
    for kind in ('moved', 'state'):
        for row in data[kind]:
            uid = row['id']
            if row['category'] not in UNITS or any(u[:2] == ['units', uid]
                                                    for u in before['unknown'] + after['unknown']):
                continue
            if kind == 'moved' and (row['from']['map'], row['from']['hex']) == (row['to']['map'], row['to']['hex']):
                continue                                   # 同格内挪像素，不是位置变化
            if kind == 'state' and all(k == 'visibility' or k.startswith('layer:') for k in row['changes']):
                continue                                   # 只是显示图层或可见性，不进验收事实
            if before['units'].get(uid) == after['units'].get(uid):
                missed.append(uid)
    need(not missed, 'bad_request', '投影漏掉了 compare 报告的单位变化', units=sorted(set(missed)))
    return dict(before=before, after=after, diff=dict(counts=data['counts'], same=data['same'],
                                                      gaps=rep['evidence']['gaps']))
