"""补给阶段追补给线（12.6）与延补队（Extender，12.7）的三值判定，供 resolve 的 supply_check、breakout 使用。

沿用 C（，perception.world.supply → Field.supply_net）的口径：
  * 找到通往已登记来源（区域资料 trace）或有效延补队的路径 → True。找到路径本身就是证据，不需要网络认证。
  * 没找到路径时，只有该方网络已认证（trace_complete）且区域内没有未归类算子才判 False（确实断补）。
  * 其余情况 → None（未知）。未知不能当成断补，也不能当成有补给。

延补队资料（区域资料 extenders.<side>，数值来自数据包/启动交接包的算子表，不在此内置）：
  [{"id": 名称, "hex": 格号, "range": 印刷射程 MP 或 null, "mobility": "truck"|"leg"|"track"|null}]
  延补队须经 range MP 内（相邻即可，12.7g）连到已登记来源或另一个有效延补队（12.7a A、12.7c 菊花链），
  敌方战斗单位在格或敌 ZOC 在格时不能作来源（12.3d、12.6b）。range、mobility 或格号缺失时该延补队为未知。
未实现：12.7a B/C 的铁路连接（使前方铁路格成为可下车格）——须由 C 的铁路网结果给出，现在只能写进 trace 来源。
"""
from native import require
from field_ops import other

MOBS = ('leg', 'track', 'truck')
RULE_REFS = ['ocs:12.6', 'ocs:12.6a', 'ocs:12.6b', 'ocs:12.3a', 'ocs:12.3b', 'ocs:12.3c', 'ocs:12.3d',
             'ocs:12.7', 'ocs:12.7a', 'ocs:12.7b', 'ocs:12.7c', 'ocs:12.7g']


def _hqs(f, side):
    return [k for k, v in f.profiles.items() if v['side'] == side and v['kind'] == 'hq' and f.loc(k) in f.tiles
            and f.stats(k)['throw'] and not f.stats(k)['dg']]


def _blocked(f, h, side):
    return bool(f.group(h, other(side))) or bool(f.zoc(h, side))


def extenders(f, side):
    """返回 (有效延补队 [{id,hex,via}], 未知 [{id,reason}])。"""
    rows = f.p.get('extenders', {}).get(side, [])
    require(isinstance(rows, list), 'extenders must be a list per side')
    base = [h for h in f.p.get('trace', {}).get(side, []) if h in f.tiles]
    active, unknown, todo = [], [], []
    for e in rows:
        eid = e.get('id') or e.get('hex')
        if eid in f.s.get('collapsed', []):
            continue
        if e.get('hex') not in f.tiles:
            unknown.append(dict(id=eid, reason='延补队格号不在已标定区域内'))
        elif not isinstance(e.get('range'), (int, float)) or e.get('mobility') not in MOBS:
            unknown.append(dict(id=eid, reason='延补队缺印刷射程或移动类型'))
        else:
            todo.append(dict(e, id=eid))
    linked = list(base)
    changed = True
    while changed:                       # 菊花链：新激活的延补队可再连后面的（12.7c）
        changed = False
        for e in list(todo):
            if _blocked(f, e['hex'], side):
                continue
            hit = next((h for h in linked if f.link(e['hex'], h, side, e['mobility'], e['range'])), None)
            if hit is not None:
                active.append(dict(id=e['id'], hex=e['hex'], via=hit))
                linked.append(e['hex'])
                todo.remove(e)
                changed = True
    return active, unknown


def _reach_hex(f, k, end, side, hq):
    """与 Field.supply(trace=True) 同口径，只是终点是延补队格而非登记来源。"""
    if _blocked(f, end, side):
        return False
    target = f.loc(k)
    if hq:
        t = f.stats(hq)
        m = f.profiles[hq]['throw_type']
        return bool(f.link(t['hex'], end, side, m, 5) and f.link(t['hex'], target, side, m, t['throw']))
    return bool(f.link(target, end, side, 'truck', 5))


def _reach_source(f, k, src, side, hq):
    try:
        return f.supply(k, src, hq, True)['reachable']
    except ValueError:
        return False


def trace_status(f, keys, side):
    """一堆单位能否共同追到一个补给来源（一个来源，直取或经同一个 HQ 转投，12.6）。

    返回 {status: True|False|None, source, hq, extender, certified, reasons, extenders, rule_refs}。
    """
    require(keys and side, 'need units and side')
    sources = list(f.p.get('trace', {}).get(side, []))
    hqs = [None] + _hqs(f, side)
    out = dict(status=None, source=None, hq=None, extender=None, rule_refs=list(RULE_REFS), reasons=[],
               certified=bool(f.p.get('trace_complete', {}).get(side)))
    for src in sources:
        for hq in hqs:
            if all(_reach_source(f, k, src, side, hq) for k in keys):
                out.update(status=True, source=src, hq=hq)
                return out
    active, unknown = extenders(f, side)
    out['extenders'] = dict(active=active, unknown=unknown)
    for e in active:
        for hq in hqs:
            if all(_reach_hex(f, k, e['hex'], side, hq) for k in keys):
                out.update(status=True, source=e['via'], hq=hq, extender=e['id'])
                return out
    if not sources and not active:
        out['reasons'].append('该方没有登记追补给线来源')
    if not out['certified']:
        out['reasons'].append('该方补给线网络未认证（trace_complete），区域内找不到路径不等于断补')
    if f.unknown:
        out['reasons'].append('区域内有未归类算子：' + '、'.join(sorted(f.unknown)))
    for e in unknown:
        out['reasons'].append('延补队 {}：{}'.format(e['id'], e['reason']))
    if out['certified'] and not f.unknown and not unknown:
        out['status'] = False
    return out
