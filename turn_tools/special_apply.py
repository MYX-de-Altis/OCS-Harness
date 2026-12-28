"""F 工程、铁路修复等已确认事件的图边回写与到期还原。

只处理宿主投影，不写 VASSAL 存档：E 拿到 confirmed 回执后调用 apply，把更新后的投影交回感知与
transport.network / vassal.field_ops。同一 event_id 只生效一次，重启后重放不重复。

state 的可选部分（只改已有的部分，缺项不补零）：
  network_state.<kind>.open   {边 ID: 布尔}，transport.network 的格边路网状态（perception.networks）
  networks.<kind>.edges       turn_tools 源格式的显式路网，按边 ID 改 open
  profile.edges / edges_tec   vassal.field_ops.Field 的格边表 [[格, 邻格, 格边类型], ...]
  applied                     已生效事件 ID
  active                      有到期时点的效果及还原值
效果：
  network_edge  params {network, edge 或 hexes:[格, 邻格], open}
  field_edge    params {hexes:[格, 邻格], edge_kind}
  其他 kind 不改图边，列入 skipped。
"""
import copy
from perception.networks import edge_id, KINDS
from .core import require


def _pair(row, hexes):
    return sorted([str(row[0]), str(row[1])]) == sorted(str(h) for h in hexes)


def _clock(c):
    return (c['turn'], c['sop'])


def _plan(state, effect, gaps):
    """返回 (写入函数, 还原函数) 或 None；问题记入 gaps，不修改 state。"""
    kind, p = effect['kind'], effect.get('params') or {}
    if kind == 'network_edge':
        net = p.get('network')
        if net not in KINDS or type(p.get('open')) is not bool:
            gaps.append(dict(code='invalid_network_effect', path=['params']))
            return None
        if p.get('edge'):
            k = p['edge']
        elif isinstance(p.get('hexes'), list) and len(p['hexes']) == 2:
            k = edge_id(net, *p['hexes'])
        else:
            gaps.append(dict(code='missing_edge_ref', path=['params', 'edge']))
            return None
        explicit = state.get('networks', {}).get(net)
        hexnet = state.get('network_state', {}).get(net)
        if explicit is None and hexnet is None:
            gaps.append(dict(code='missing_network_projection', path=['network_state', net]))
            return None
        if explicit is not None:
            hits = [e for e in explicit.get('edges', []) if e.get('id') == k]
            if len(hits) != 1:
                gaps.append(dict(code='unknown_edge', path=['networks', net, 'edges', k]))
                return None
        old = dict(explicit=hits[0].get('open') if explicit is not None else None,
                   hexnet=(hexnet or {}).get('open', {}).get(k))

        def write(s, value=p['open'], prev=None):
            if s.get('networks', {}).get(net) is not None:
                for e in s['networks'][net]['edges']:
                    if e['id'] == k:
                        e['open'] = value if prev is None else prev['explicit']
            if s.get('network_state', {}).get(net) is not None:
                opened = s['network_state'][net].setdefault('open', {})
                v = value if prev is None else prev['hexnet']
                if v is None:
                    opened.pop(k, None)
                else:
                    opened[k] = v
        return dict(target=k, network=net, previous=old, write=write)
    if kind == 'field_edge':
        hexes, new = p.get('hexes'), p.get('edge_kind')
        prof = state.get('profile')
        if prof is None:
            gaps.append(dict(code='missing_field_profile', path=['profile']))
            return None
        if not (isinstance(hexes, list) and len(hexes) == 2 and isinstance(new, str) and new):
            gaps.append(dict(code='invalid_field_effect', path=['params']))
            return None
        if 'edges_tec' in prof and new not in prof['edges_tec']:
            gaps.append(dict(code='unknown_edge_kind', path=['profile', 'edges_tec', new]))
            return None
        rows = [i for i, r in enumerate(prof.get('edges', [])) if _pair(r, hexes)]
        if len(rows) != 1:
            gaps.append(dict(code='unknown_field_edge', path=['profile', 'edges', '~'.join(map(str, hexes))]))
            return None
        i = rows[0]
        old = prof['edges'][i][2]

        def write(s, value=new, prev=None):
            s['profile']['edges'][i][2] = value if prev is None else prev
        return dict(target='~'.join(sorted(map(str, hexes))), previous=old, write=write)
    return None


def apply(state, event_id, effects, receipt):
    """返回 {state, changed, skipped, gaps}。gaps 非空时一项都不写（原子）。"""
    require(isinstance(receipt, dict) and receipt.get('status') == 'confirmed'
            and event_id in (receipt.get('events') or []), 'write-back needs a confirmed receipt for this event')
    new = copy.deepcopy(state)
    applied = new.setdefault('applied', [])
    out = dict(state=new, changed=[], skipped=[], gaps=[])
    if event_id in applied:
        return out
    plans = []
    for n, e in enumerate(effects):
        if e.get('kind') not in ('network_edge', 'field_edge'):
            out['skipped'].append(dict(index=n, kind=e.get('kind'), reason='not_a_map_edge_effect'))
            continue
        plan = _plan(new, e, out['gaps'])
        if plan:
            plans.append((n, e, plan))
    if out['gaps']:
        out['state'] = copy.deepcopy(state)
        return out
    active = new.setdefault('active', [])
    for n, e, plan in plans:
        plan['write'](new)
        span = (e.get('params') or {}).get('duration')
        rec = dict(event_id=event_id, index=n, kind=e['kind'], target=plan['target'])
        out['changed'].append(rec)
        if isinstance(span, dict) and span.get('kind') in ('turns', 'until') and span.get('expires'):
            active.append(dict(rec, effect=copy.deepcopy(e), previous=plan['previous'], expires=span['expires']))
    applied.append(event_id)
    return out


def expire(state, clock):
    """到期效果还原为生效前的值，返回 {state, expired}。已还原的不再处理。"""
    new = copy.deepcopy(state)
    keep, expired = [], []
    for rec in new.get('active', []):
        if _clock(rec['expires']) <= _clock(clock):
            plan = _plan(new, rec['effect'], [])
            require(plan is not None, 'active effect target vanished: ' + rec['target'])
            plan['write'](new, prev=rec['previous'])
            expired.append(dict(event_id=rec['event_id'], index=rec['index'], target=rec['target']))
        else:
            keep.append(rec)
    new['active'] = keep
    return dict(state=new, expired=expired)
