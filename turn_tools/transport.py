"""Single shipment, indivisible. Shared pool reservations are counted once per edge owner."""
from collections import defaultdict, deque
from .core import require, number, natural


def hex_network(q, kind, spec):
    """Derive the graph from the pack hexside table; board status comes from the host source."""
    from perception.networks import build
    net, gaps = build(q.table('hexes'), kind, spec, q.src.get('network_state', {}).get(kind))
    for g in gaps:
        q.gap(*g)
    return net


def network(q, a):
    start, end = a['origin'], a['destination']
    amount, unit, kind = a['amount'], a['unit'], a['kind']
    reserved = a['reserved']
    valid = natural if unit == 'T' else number
    require(valid(amount) and amount > 0 and all(valid(n) for n in reserved.values()),
            'invalid shipment or reservation')
    data = dict(reachable=None, edges=[], bottlenecks=[])
    net = q.src.get('networks', {}).get(kind)
    if net is None:
        table = q.table('transport')
        net = table.get('networks', {}).get(kind)
        if net is None and kind in table.get('hex_networks', {}):
            net = hex_network(q, kind, table['hex_networks'][kind])
    if not net or net.get('unit') != unit:
        q.gap('missing_network_or_unit', 'networks', kind, unit)
        return q.result(data)
    if 'reserved' in net and net['reserved'] != reserved:
        q.gap('stale_transport_reservations', 'reserved')
        return q.result(data)
    q.refs.append(net['source_ref'])
    edges = {e['id']: e for e in net['edges']}
    require(len(edges) == len(net['edges']), 'duplicate edge')
    if set(reserved) - set(edges):
        q.gap('unknown_reserved_edge', 'reserved')
        return q.result(data)
    pools = net.get('pools', {})
    used = defaultdict(int)
    for k, n in reserved.items():
        pool = edges[k].get('pool')
        if pool:
            used[pool] += n
    graph = defaultdict(list)
    nodes = set(net.get('nodes', []))
    for k, e in sorted(edges.items()):
        x, y = e['from'], e['to']
        nodes.update([x, y])
        cap = e.get('capacity')
        pool = e.get('pool')
        if not valid(cap) or type(e.get('open')) is not bool or (pool and not valid(pools.get(pool))):
            q.gap('unknown_edge', 'edges', k)
            continue
        left = cap - reserved.get(k, 0)
        if pool:
            left = min(left, pools[pool] - used[pool])
            cap = min(cap, pools[pool])
        if left < 0:
            q.gap('over_reserved', 'edges', k)
        left = max(0, left) if e['open'] else 0
        graph[x].append((y, k, cap, left))
        if e.get('bidirectional') is True:
            graph[y].append((x, k, cap, left))
    if start not in nodes or end not in nodes:
        q.gap('unknown_endpoint', 'networks', kind)
        return q.result(data)
    queue = deque([start])
    back = {start: None}
    blocked = set()
    while queue and end not in back:
        x = queue.popleft()
        for y, k, cap, left in graph[x]:
            if y in back:
                continue
            if left < amount:
                blocked.add(k)
                continue
            back[y] = {'id': k, 'from': x, 'to': y, 'capacity': cap, 'remaining': left}
            queue.append(y)
    if end in back:
        data['reachable'] = True
        while end != start:
            edge = back[end]
            data['edges'].append(edge)
            end = edge['from']
        data['edges'].reverse()
        if data['edges']:
            low = min(e['remaining'] for e in data['edges'])
            data['bottlenecks'] = [e['id'] for e in data['edges'] if e['remaining'] == low]
    else:
        if net.get('complete') is not True:
            q.gap('partial_network', 'networks', kind)
        if not q.gaps:
            data['reachable'] = False
        data['bottlenecks'] = sorted(blocked)
    return q.result(data, data['reachable'] is not None or bool(data['bottlenecks']))
