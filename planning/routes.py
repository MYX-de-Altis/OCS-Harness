"""跨任务的运力预占账：把已批准的运输路线记在资源预留上，再按边汇总成 transport.network 的 reserved。

一笔路线预留 = resources.reserve 的普通预留 + route 字段 {kind, unit, origin, destination, edges}。
按边占用量取 granted - released：已付（已运出）的部分本回合仍占着这段运力，只有释放的才退回。
本模块只记账，不执行运输；实际占用和付款由 G 走正式写入。
"""
import copy

from .plan import validate, need, text
from . import resources


def reserve_route(plan, rid, holder, account, query, result, window=None, source=None):
    """按一次 transport.network 的查询（args）和结果登记路线预留。

    结果须 coverage 为 complete 且 reachable 为 True：缺资料时可展示，但不放行占用。
    """
    need(isinstance(query, dict) and isinstance(result, dict), '须给出 transport.network 的 args 和结果')
    data = result.get('data') or {}
    need(result.get('coverage') == 'complete', '路线查询不完整（coverage=%s），不能据此预占运力' % result.get('coverage'))
    need(data.get('reachable') is True and data.get('edges'), '路线不可达或为空，不能预占')
    acc = next((a for a in validate(copy.deepcopy(plan))['accounts'] if a['id'] == account), None)
    need(acc is not None, '找不到账户 ' + str(account))
    need(acc['unit'] == query.get('unit'), '账户单位 %s 与运输单位 %s 不一致' % (acc['unit'], query.get('unit')))
    need(text(query.get('kind')), '缺少路网种类 kind')
    p = resources.reserve(plan, rid, account, holder, query['amount'], window=window, source=source)
    row = next(r for r in p['reservations'] if r['id'] == rid)
    row['route'] = dict(kind=query['kind'], unit=query['unit'], origin=query['origin'],
                        destination=query['destination'], edges=[e['id'] for e in data['edges']])
    return validate(p)


def edge_reserved(plan, kind, unit, exclude=(), pools=None):
    """该路网、该单位下其他任务已占的各边数量，直接作为 transport.network 的 reserved。

    exclude 给出不计入的使用方（通常是正在重新规划的任务自己）。
    pools 为 {边 ID: 池名}（取自路网的 edges[].pool）。按 transport.network 的约定，同一笔池预占
    只登记在路线上属于该池的第一条边，避免一次运输把共享池扣多次。
    """
    pools = pools or {}
    validate(plan)
    out = {}
    for r in plan['reservations']:
        route = r.get('route')
        if not route or route.get('kind') != kind or route.get('unit') != unit or r['holder'] in exclude:
            continue
        held = r['granted'] - r.get('released', 0)
        if held <= resources.EPS:
            continue
        charged = set()
        for e in route['edges']:
            pool = pools.get(e)
            if pool:
                if pool in charged:
                    continue
                charged.add(pool)
            out[e] = out.get(e, 0) + held
    return out
