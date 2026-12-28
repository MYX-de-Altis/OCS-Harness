"""　L1“打开通路”判据：路线格无敌军，且不在敌 ZOC 内。

守军退却只说明战斗动作完成；路线格若仍处在其他敌军的 ZOC 里，通路仍未打开。
本模块只生成条件、投影 ZOC 事实、解释阻断原因，判定仍走 evaluate / goal.step。
阵营名、格号、ZOC 字段名都由调用方给出（取自数据包、启动交接包或目标参数），这里不写死。

事实约定（facts.schema hexes.*）：hexes/<格>/<zoc 字段>/<阵营> = 该阵营对此格施加 ZOC 的单位列表。
列表为空才算该阵营没有 ZOC；整项缺失或被迷雾遮住记 unknown，不当成没有 ZOC。
Python 3.6+，只用标准库。
"""
from evaluate import MET, UNMET, UNKNOWN, leaves

ZOC_FIELD = 'zoc'


def zoc_free(hex_, enemy, field=ZOC_FIELD):
    """单格不在 enemy 的 ZOC 内。"""
    return dict(id='zoc:' + hex_, text='%s 不在 %s ZOC 内' % (hex_, enemy),
                fact=['hexes', hex_, field, enemy], op='==', value=[])


def units_clear(route, enemy, side_field='side', hex_field='hex', field=ZOC_FIELD):
    """路线各格没有 enemy 的单位。路线格本身看不到时，单位清单视为不完整。"""
    return dict(id='units-clear', text='路线格无 %s 单位' % enemy, count='units',
                where={side_field: enemy, hex_field: dict(op='in', value=list(route))}, op='==', value=0,
                requires=[['hexes', h] for h in route])


def route_open(route, enemy, field=ZOC_FIELD, side_field='side', hex_field='hex', id='route-open', text=None):
    """通路打开：路线格无敌军，且每格都不在敌 ZOC 内。route 是格号列表，enemy 是对方阵营名。"""
    if not route or not enemy:
        raise ValueError('route_open 需要路线格和敌方阵营')
    return dict(id=id, text=text or '通路 %s 无 %s 单位且不在其 ZOC 内' % ('、'.join(route), enemy),
                all=[units_clear(route, enemy, side_field, hex_field, field)] +
                    [zoc_free(h, enemy, field) for h in route])


def blockers(result):
    """解释一次 route_open 求值：{status, units, zoc, unknown}。

    units 是挡在路线上的敌军单位；zoc 是格 → 施加 ZOC 的单位；unknown 是无法判定的引用。
    """
    out = dict(status=result.get('status'), units=[], zoc={}, unknown=[])
    for r in leaves(result):
        rid, ev = r.get('id', ''), r.get('evidence') or {}
        if rid == 'units-clear':
            out['units'] = list(ev.get('matched', []))
            if r['status'] == UNKNOWN:
                out['unknown'].append('fact:units/*')
                out['unknown'] += [b['ref'] for b in r.get('requires_missing', [])]
        elif rid.startswith('zoc:'):
            if r['status'] == UNMET:
                out['zoc'][rid[4:]] = ev.get('value')
            elif r['status'] == UNKNOWN:
                out['unknown'].append(ev.get('ref'))
    out['unknown'] = sorted(set(x for x in out['unknown'] if x))
    return out


def zoc_facts(rows, side, negate=None, field=ZOC_FIELD):
    """把感知层逐格结果（vassal.field_ops.Field.control 的行：zoc_by、units、unknown）投影成验收事实。

    side 是视角方。返回 (hexes, unknown)：hexes 可并入 facts['hexes']，unknown 并入 facts['unknown']。
    zoc_by 未扣除己方单位抵消敌 ZOC 的情形。本格有 side 的单位、又有敌 ZOC 时，是否抵消由调用方
    按本局规则给 negate：True 视为抵消（敌方列表置空），False 保留原值，None（缺省）记 unknown 待核，
    不擅自判定。行带 unknown（有算子缺印刷数值等）时该格 ZOC 也记 unknown。
    """
    hexes, unknown = {}, []
    for h in sorted(rows):
        row = rows[h]
        zb = row.get('zoc_by')
        if not isinstance(zb, dict) or row.get('unknown'):
            unknown.append(['hexes', h, field])
            continue
        zoc = {s: sorted(v) for s, v in zb.items()}
        mine = (row.get('units') or {}).get(side)
        if mine:
            for s in zoc:
                if s != side and zoc[s]:
                    if negate is None:
                        unknown.append(['hexes', h, field, s])
                    elif negate:
                        zoc[s] = []
        hexes[h] = {field: zoc}
    return hexes, unknown


def merge(facts, hexes, unknown):
    """把 zoc_facts 的结果并入一份事实快照（返回新对象，不改原件）。"""
    out = dict(facts)
    hx = {k: dict(v) for k, v in (facts.get('hexes') or {}).items()}
    for h, v in hexes.items():
        hx.setdefault(h, {}).update(v)
    out['hexes'] = hx
    out['unknown'] = list(facts.get('unknown', [])) + [u for u in unknown if u not in facts.get('unknown', [])]
    return out
