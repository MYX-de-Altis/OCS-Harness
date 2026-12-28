"""从数据包的格边表生成 transport.network 用的路网。只转换，不补数值。

数据包 transport.json 的 hex_networks.<kind> 给出生成参数（规则数值由数据包提供，本模块不内置）：
  unit        运力单位，须与项目 transport 表一致
  capacity    每条格边的运力：一个数，或 {格边类型: 数}（类型取格边属性里 <kind> 的值，如 secondary_road）
  pool        可选，所有该类格边共用的运力池名（如一方的铁路运力）
  source_ref  可选，证据引用
宿主观测（不由模型填写）放在 source.network_state.<kind>：
  open        {边 ID: 布尔}，断轨、被切断等
  default_open  未在 open 列出的边是否视为畅通；不给则未列出的边为未知
  pools       {池名: 本回合可用量}
格边表 hexes.json 的 edges 为 [格, 邻格, {<kind>: 类型, ...}]，region.complete 为 true 时未列出的格边才算不存在。
缺任何一项都返回缺口，不当成零、空或畅通。
"""

KINDS = ('road', 'rail')


def edge_id(kind, a, b):
    x, y = sorted([str(a), str(b)])
    return '{}:{}~{}'.format(kind, x, y)


def build(hexes, kind, spec, state=None):
    """返回 (network 或 None, gaps)。gaps 为 (code, *path) 元组，交给 Query.gap。"""
    gaps = []
    if kind not in KINDS:
        return None, [('unknown_network_kind', 'kind')]
    if not isinstance(spec, dict) or not spec.get('unit') or 'capacity' not in spec:
        return None, [('missing_network_params', 'hex_networks', kind)]
    if not isinstance(hexes, dict) or not hexes:
        return None, [('missing_hexside_table', 'hexes')]
    if isinstance(hexes.get('hexes'), list) or not isinstance(hexes.get('edges'), list):
        # Package.map() 只有每格的地物，没有格边连通，不能推断路线
        return None, [('missing_hexside_connectivity', 'hexes', 'edges')]
    state = state if isinstance(state, dict) else {}
    status = state.get('open', {})
    default = state.get('default_open')
    cap_spec = spec['capacity']
    pool = spec.get('pool')
    edges, seen = [], {}
    for row in hexes['edges']:
        a, b, attrs = row[0], row[1], (row[2] if len(row) > 2 else {})
        kind_type = attrs.get(kind) if isinstance(attrs, dict) else None
        if not kind_type:
            continue
        k = edge_id(kind, a, b)
        if k in seen:
            if seen[k] != kind_type:
                gaps.append(('conflicting_hexside', 'hexes', 'edges', k))
            continue
        seen[k] = kind_type
        if isinstance(cap_spec, dict):
            cap = cap_spec.get(kind_type)
        else:
            cap = cap_spec
        if cap is None:
            gaps.append(('missing_edge_capacity', 'hex_networks', kind, 'capacity', kind_type))
        is_open = status.get(k, default)
        if type(is_open) is not bool:
            gaps.append(('unknown_edge_status', 'network_state', kind, 'open', k))
        e = dict(id=k, **{'from': str(a), 'to': str(b)})
        e.update(capacity=cap, open=is_open, bidirectional=True, type=kind_type)
        if pool:
            e['pool'] = pool
        edges.append(e)
    pools = {}
    if pool:
        pools[pool] = state.get('pools', {}).get(pool)
        if pools[pool] is None:
            gaps.append(('missing_pool_amount', 'network_state', kind, 'pools', pool))
    region = hexes.get('region') or {}
    nodes = sorted(str(h) for h in (hexes.get('hexes') or {}))
    complete = region.get('complete') is True and not any(g[0] == 'conflicting_hexside' for g in gaps)
    ref = spec.get('source_ref') or 'hexes:{}@{}'.format(kind, hexes.get('version', '?'))
    net = dict(source_ref=ref, unit=spec['unit'], complete=complete, nodes=nodes, pools=pools, edges=edges)
    return net, gaps
