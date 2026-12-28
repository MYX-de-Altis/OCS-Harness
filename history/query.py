"""多维历史查询协议和事件链追溯。请求和回报都是 JSON 对象，格式见 README 和 query.schema.json。Python 3.6+。"""
from .index import HistoryError, as_scope, canon
from .views import connected

VERSION = 1
WHERE = ('turn', 'sop', 'direction', 'target', 'unit', 'type', 'level', 'src', 'outcome', 'kind', 'text')
TOP = ('v', 'scope', 'where', 'lineage', 'order', 'limit', 'after', 'fields')
BRIEF = ('id', 'type', 'kind', 'turn', 'sop', 'level', 'direction', 'target', 'title', 'outcome', 'src')
MAX = 500


def bad(why):
    raise HistoryError('bad_request', why)


def brief(n, full=False):
    out = {k: n[k] for k in BRIEF if n.get(k) is not None}
    if n['units']:
        out['units'] = n['units'][:40]
    if n.get('at'):
        out['at'] = n['at']
    if full:
        out['data'] = n['data'] if n['data'] is not None else {k: n[k] for k in ('action', 'result', 'dice', 'sha256',
                                                                                   'roles', 'root', 'start', 'end')
                                                               if n.get(k) is not None}
    return out


def _span(v, name):
    if isinstance(v, bool) or not isinstance(v, (int, list)):
        bad(name + ' 须为整数或 [下限, 上限]')
    if isinstance(v, int):
        return v, v
    if len(v) != 2 or not all(isinstance(x, int) and not isinstance(x, bool) for x in v) or v[0] > v[1]:
        bad(name + ' 的范围须为 [下限, 上限]')
    return v[0], v[1]


def _names(v, name):
    if isinstance(v, str) and v:
        return [v]
    if isinstance(v, list) and v and all(isinstance(x, str) and x for x in v):
        return v
    bad(name + ' 须为非空字符串或字符串列表')


def query(ix, req):
    """按回合、节点、方向、目标、单位等条件查历史。条件之间取与，同一条件的多个值取或。"""
    if not isinstance(req, dict):
        bad('请求须为对象')
    extra = sorted(set(req) - set(TOP))
    if extra:
        bad('请求不接受这些字段：' + '、'.join(extra))
    if req.get('v', VERSION) != VERSION:
        raise HistoryError('bad_version', '本协议版本为 {}'.format(VERSION))
    if 'scope' in req and as_scope(req['scope']) != ix.scope:
        raise HistoryError('scope_mismatch', '请求的范围是 {}，已打开的是 {}'.format(as_scope(req['scope']), ix.scope))
    where = req.get('where', {})
    if not isinstance(where, dict):
        bad('where 须为对象')
    extra = sorted(set(where) - set(WHERE))
    if extra:
        bad('where 不接受这些条件：' + '、'.join(extra))
    limit = req.get('limit', 100)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX:
        bad('limit 取 1 到 {}'.format(MAX))
    order = req.get('order', 'asc')
    if order not in ('asc', 'desc') or req.get('fields', 'brief') not in ('brief', 'full'):
        bad('order 取 asc 或 desc，fields 取 brief 或 full')
    try:
        start = int(req.get('after') or 0)
    except (TypeError, ValueError):
        start = -1
    if start < 0:
        bad('after 须为上一页回报的 next')
    tests = []
    for name in ('turn', 'sop'):
        if name in where:
            lo, hi = _span(where[name], name)
            tests.append(lambda n, name=name, lo=lo, hi=hi: n[name] is not None and lo <= n[name] <= hi)
    for name in ('direction', 'target'):
        if name in where:
            want = set(_names(where[name], name))
            if req.get('lineage'):
                for x in list(want):
                    want |= connected(ix, x)
            tests.append(lambda n, name=name, want=want: n[name] in want)
    for name in ('type', 'level', 'src', 'outcome', 'kind'):
        if name in where:
            want = set(_names(where[name], name))
            tests.append(lambda n, name=name, want=want: n.get(name) in want)
    if 'unit' in where:
        want = set(_names(where['unit'], 'unit'))
        tests.append(lambda n: bool(want & set(n['units'])))
    if 'text' in where:
        text = where['text']
        if not isinstance(text, str) or not text:
            bad('text 须为非空字符串')
        tests.append(lambda n: text in n['title'] or text in canon(n['data']))
    hits = sorted((n for n in ix.nodes.values() if all(t(n) for t in tests)), key=lambda n: n['order'],
                  reverse=order == 'desc')
    page = hits[start:start + limit]
    more = start + limit < len(hits)
    return dict(ok=True, v=VERSION, scope=ix.scope, total=len(hits),
                events=[brief(n, req.get('fields') == 'full') for n in page],
                next=str(start + limit) if more else None)


def trace(ix, eid, direction='down', depth=64, limit=2000, direct_only=False):
    """沿因果和授权关系追溯。down 从决策追到盘面事件和文件，up 从盘面事件追回依据和上级决策。"""
    if direction not in ('down', 'up'):
        bad('direction 取 down 或 up')
    root = ix.get(eid)
    adj = ix.out if direction == 'down' else ix.inn
    end = 1 if direction == 'down' else 0
    dist, parent, queue, edges = {root['id']: 0}, {}, [root['id']], []
    truncated = False
    while queue:
        cur = queue.pop(0)
        if dist[cur] >= depth:
            truncated = truncated or any(flow for flow in adj.get(cur, {}).values())
            continue
        for key, flow in adj.get(cur, {}).items():
            if not flow:
                continue
            inferred = key[2] in ('governs','authorizes','fact')
            if direct_only and inferred:
                continue
            nxt = key[end]
            edges.append(dict(src=key[0], dst=key[1], rel=key[2], evidence='inferred' if inferred else 'direct'))
            if nxt not in dist:
                if len(dist) >= limit:
                    truncated = True
                    continue
                dist[nxt], parent[nxt] = dist[cur] + 1, (cur, key[2])
                queue.append(nxt)
    ends = [k for k in dist if not any(flow and key[end] in dist and key[end] != k
                                       for key, flow in adj.get(k, {}).items())]

    def path(k):
        """按因果顺序排列；via 是从这一环到下一环的关系。"""
        ids, rels = [k], []
        while k in parent:
            k, rel = parent[k]
            ids.append(k)
            rels.append(rel)
        if direction == 'down':
            ids, rels = ids[::-1], rels[::-1]
        return [dict(id=x, via=rels[i]) if i < len(rels) else dict(id=x) for i, x in enumerate(ids)]
    nodes = sorted(dist, key=lambda k: (dist[k], ix.nodes[k]['order']))
    board = [k for k in nodes if ix.nodes[k]['type'] == 'event' and ix.nodes[k].get('board')]
    out = dict(ok=True, root=root['id'], direction=direction, truncated=truncated,
               nodes=[dict(brief(ix.nodes[k]), depth=dist[k]) for k in nodes], edges=edges,
               inferred_edges=[e for e in edges if e['evidence']=='inferred'],
               ends=sorted(ends, key=lambda k: ix.nodes[k]['order']))
    if direction == 'down':
        out.update(board_events=board, files=[k for k in nodes if ix.nodes[k]['type'] == 'file'],
                   paths=[path(k) for k in board[:50]])
    else:
        origins = [k for k in out['ends'] if k != root['id']] or [root['id']]
        out.update(origins=origins, paths=[path(k) for k in origins[:50]],
                   decisions=[k for k in nodes if ix.nodes[k]['type'] in ('attempt', 'report') and
                              ix.nodes[k].get('outcome', 'accepted') in ('accepted', 'escalated') and
                              (ix.nodes[k]['type'] == 'attempt' or ix.nodes[k].get('kind') == 'WAIT')])
    return out


def chain(ix, src, dst):
    """两个事件之间沿因果方向的最短链。没有因果通路时报 no_path。"""
    a, b = ix.get(src), ix.get(dst)
    t = trace(ix, a['id'], 'down', depth=10 ** 6, limit=10 ** 6)
    seen = {n['id'] for n in t['nodes']}
    if b['id'] not in seen:
        raise HistoryError('no_path', '{} 到 {} 没有因果或授权通路'.format(src, dst))
    parent, queue = {}, [a['id']]
    while queue:
        cur = queue.pop(0)
        if cur == b['id']:
            break
        for key, flow in ix.out.get(cur, {}).items():
            if flow and key[1] not in parent and key[1] != a['id']:
                parent[key[1]] = (cur, key[2])
                queue.append(key[1])
    out, k = [dict(brief(b))], b['id']
    while k in parent:
        k, rel = parent[k]
        out.append(dict(brief(ix.nodes[k]), via=rel))
    return dict(ok=True, src=a['id'], dst=b['id'], length=len(out) - 1, chain=out[::-1])
