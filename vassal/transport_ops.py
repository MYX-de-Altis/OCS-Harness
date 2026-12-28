"""运输接线：把 logistics.check 的装卸（13.2f/g）、拆合（13.2c）、铁路（13.3、4.7）、海运（19.0a/f）
接成参数单任务（resolve.py）、参数单执行前核算和原生 transfer 的执行前核算（check.py）。

任务 op（参数单，见 l0.schema.json tasks）：
  load / unload     units=[运输点], amount_T                 运输点在所在格装或卸 SP，付印刷 MA 的 10%
  transport_split   units=[运输点…], into=[{points, load_T}]  拆合。规则可核，但原生动作做不到拆合算子：结算器拒绝执行
  rail              units?, amount_T?, origin?, target       铁路运输；只运 SP 时给 origin
  shipping          units?, amount_T?, origin?, target       海运；origin、target 为港口格

事实从哪里来（缺了一律记缺口，结论为未知，不当 0、空或合法）：
  盘面            运输点的 transport_points、T（载荷）与 T 图层可显示的档位；补给堆；Trainbusting 标志；ZOC
  区域资料 types  运输点类型的 printed_ma（或 move 面第 3 项）、organic
  区域资料或宿主  profile['transport'] 与 intent/ctx 的 transport（启动交接包、感知汇总给出），宿主值优先：
    rail_cap / sea_cap {方: 点数}、ports {格: {capacity_T}}、ports_complete、detrainable [格] 或 {格: 布尔}、
    networks {rail|sea: transport.network 路网}，或 hex_networks + hexes_table + network_state（perception.networks.build）、
    multi_track_types [复线格边类型]、counter_mix {方: {点数: 备用算子数}}
  本阶段用量      检查点 field 的 rail_used、sea_used {方: 点}、port_used {格: T}（每个阶段一份 field，13.3b 不跨回合）
"""
import math
import sys
from pathlib import Path

import logistics
from native import require
from field_ops import WINDOW, distance, other

ROOT = Path(__file__).resolve().parents[1]

OPS = {'load': 'load', 'unload': 'unload', 'transport_split': 'split', 'rail': 'rail', 'shipping': 'sea'}
STAGE = {op: 'transport' for op in OPS}
ANY_MOVE = ('load', 'unload')                       # 运输点能花 MP 的移动环节都可装卸
MOVEMENT_ONLY = ('transport_split', 'rail', 'shipping')


# ------------------------------------------------------------------ 事实 ----

def scenario(fld):
    s = dict(fld.p.get('transport') or {})
    s.update(getattr(fld, 'transport_host', None) or {})
    return s


def segment(fld):
    return WINDOW.get(fld.phase)


def _side(scn, key, side):
    v = scn.get(key)
    return v.get(side) if isinstance(v, dict) else None


def is_transport(fld, k):
    return k in fld.profiles and fld.profiles[k]['kind'] == 'transport'


def printed_ma(t):
    if 'printed_ma' in t:
        return t['printed_ma']
    mv = t.get('move')
    return mv[2] if isinstance(mv, list) and len(mv) > 2 else None


def point(fld, k, used=0):
    """运输点算子的事实，给 logistics.check_load / check_split。"""
    t, u = fld.profiles[k], fld.unit(k)
    ma = printed_ma(t)
    left = None
    if ma is not None:
        left = 0 if k in fld.s.get('spent', []) else ma - fld.s['mp'].get(k, 0) - used
    lay = (getattr(fld.b, 'layers', {}) or {}).get(u['id'], {}).get('T')
    return dict(id=k, points=u['state'].get('transport_points'), printed_ma=ma, mp_left=left,
                load_T=u['state'].get('T'), organic=t.get('organic'), type=t.get('type'), hex=fld.loc(k),
                load_levels=sorted(set(lay[2])) if lay else None)


def dumps_at(fld, h, side):
    """格内本方补给。有区域资料登记的补给堆时只用登记的（扣预留），否则用格内散装。返回 (登记键列表, 可用 T, 总 T)。"""
    regs = sorted(k for k, v in fld.profiles.items() if v['kind'] == 'dump' and v['side'] == side and fld.loc(k) == h)
    if regs:
        st = [fld.stats(k) for k in regs]
        return regs, sum(x['free_T'] for x in st), sum(x['T'] for x in st)
    n = sum(u['state'].get('T', 0) for u in fld.b.units.values() if u['hex'] == h and u['name'] == side + ' Supply')
    return [], n, n


class Stock:
    """装卸、铁路、海运的起运量，以及各种付款与来源库存的核对，报价（quote.py）、准入（check.py）、落子（resolve.py）共用。
    可用量扣掉：区域资料预留 reserved_T、执行账预留 held {补给堆键或格号: T}、本次核算内此前任务已用的量。
    后者分两本：used_T {补给堆键: T} 与燃油、战斗补给、空运共用（check.py 的 used_T），used_cap 记没有登记补给堆的格和车上载量。
    结算器里盘面随执行更新，三本都是空的。"""

    def __init__(self, used_T=None, used_cap=None, held=None):
        self.used_T = {} if used_T is None else used_T
        self.used_cap = {} if used_cap is None else used_cap
        self.held = held or {}

    def parts(self, fld, h, side):
        """[(登记键或 None, 可用 T)]，次序和逐堆不倒扣都同 transport_T。"""
        regs, free, _ = dumps_at(fld, h, side)
        if not regs:
            return [(None, max(0, free - self.used_cap.get(('dump', h), 0)))]
        return [(k, max(0, fld.stats(k)['free_T'] - self.used_T.get(k, 0) - self.held.get(k, 0))) for k in regs]

    def left(self, fld, h, side):
        return max(0, sum(n for _, n in self.parts(fld, h, side)) - self.held.get(h, 0))

    def room(self, fld, src):
        """来源 src 此刻还能付多少 T：扣掉同批已付、已运走的和其他事项的预留。不看取不取得到。"""
        h, side = fld.loc(src), fld.profiles[src]['side']
        return min(dict(self.parts(fld, h, side)).get(src, 0), self.left(fld, h, side))

    def payable(self, fld, units, parts, what, after=None):
        """燃油、战斗补给、炮击、吃补给的付款。parts 同 logistics.payment_parts，各来源都可达且够付才成立，否则整笔不付。
        返回 ([(来源, T, 各单位的取补给路径)], None) 或 (None, 说明)。after 给出后果的函数，缺省按 what 查 CONSEQUENCE。"""
        out, bad = [], []
        lost = [src for src, _, _ in parts if src not in fld.profiles]
        if lost:                                        # 资料缺，不是库存不足
            return None, '付款来源不成立：区域资料里没有补给来源 {}（{}）'.format('、'.join(lost), what)
        for src, hq, n in parts:
            ways = [fld.supply(k, src, hq) for k in units]
            far = [k for k, w in zip(units, ways) if not w['reachable']]
            if far:
                bad.append('{} 取不到 {} 的补给（{}）'.format('、'.join(far), src, what))
                continue
            have = self.room(fld, src)
            if have < n:
                bad.append('{} 需 {}T，{} 可用 {}T，缺 {}T'.format(what, n, src, have, n - have))
            out.append((src, n, ways))
        return (None, logistics.shortage(what, '；'.join(bad), after and after())) if bad else (out, None)

    def pay(self, parts):
        """把一笔已成立的付款记进累计。parts 是 payable 的第一个返回值。"""
        for src, n, _ in parts:
            self.used_T[src] = self.used_T.get(src, 0) + n

    def aboard(self, fld, k):
        n = fld.unit(k)['state'].get('T')
        return None if n is None else n + self.used_cap.get(('load', k), 0)

    def short(self, fld, t, side):
        """(来源现有的可用 T，不够时的说明)。现有量读不出时是 (None, None)。"""
        op, n = t['op'], t.get('amount_T') or 0
        if op == 'unload':
            src = t['units'][0]
            have = self.aboard(fld, src)
        else:
            src = fld.loc(t['units'][0]) if op == 'load' else origin_of(fld, t)
            have = self.left(fld, src, side) if src else None
        if have is None or n <= have:
            return have, None
        return have, '{} 的{}补给不足：{} 需 {}T，可用 {}T，缺 {}T'.format(
            src, '车载' if op == 'unload' else '散装', op, n, have, n - have)

    def take(self, fld, t, side):
        """把一次已放行的运输记进累计：来源扣掉，到达处加上。"""
        op, n = t['op'], t.get('amount_T') or 0
        if op in ('load', 'unload'):
            k = t['units'][0]
            h = fld.loc(k)
            self.used_cap[('load', k)] = self.used_cap.get(('load', k), 0) + (n if op == 'load' else -n)
            self._shift(fld, h, side, n if op == 'load' else -n)
        elif n:
            self._shift(fld, origin_of(fld, t), side, n)
            self._shift(fld, t['target'], side, -n)

    def _shift(self, fld, h, side, n):
        parts = self.parts(fld, h, side)
        if parts[0][0] is None:
            self.used_cap[('dump', h)] = self.used_cap.get(('dump', h), 0) + n
            return
        for k, free in parts if n > 0 else ():
            some = min(n, free)
            self.used_T[k] = self.used_T.get(k, 0) + some
            n -= some
        if n:                                       # 到达的记进第一堆（同 transport_T）
            self.used_T[parts[0][0]] = self.used_T.get(parts[0][0], 0) + n


def unload_hex(fld, h, side, scn):
    combat = bool(fld.group(h, side)) if h in fld.tiles else None
    ports = scn.get('ports')
    port = (h in ports) if isinstance(ports, dict) and (h in ports or scn.get('ports_complete')) else None
    marked = bool(fld.markers(h, 'Airbase')) if h in fld.tiles else False
    if marked or h in (fld.p.get('bases') or {}):
        air = True
    else:
        air = False if 'bases' in fld.p and h in fld.tiles else None     # 区域资料登记了本区的基地
    _, _, total = dumps_at(fld, h, side)
    return dict(friendly_combat=combat, port=port, airbase=air, unloaded_dump=total > 0)


def cargo(fld, keys, n, used=None):
    used = used or {}
    out = []
    for k in keys:
        t = fld.profiles[k]
        if t['kind'] == 'transport':
            out.append(dict(kind='transport', id=k, points=fld.unit(k)['state'].get('transport_points')))
        elif t['kind'] in ('ground', 'hq', 'gun'):
            x = fld.stats(k)
            mv = t.get('move') or [None] * 4
            spent = x['ma'] if k in fld.s.get('spent', []) else fld.s['mp'].get(k, 0) + used.get(k, 0)
            out.append(dict(kind='unit', id=k, re=x['re'], move_ma=mv[2], move_mobility=mv[3], mode=x['mode'],
                            mp_used=spent, ma=x['ma']))
        else:
            out.append(dict(kind=t['kind'], id=k))
    if n:
        out.append(dict(kind='sp', amount_T=n))
    return out


def origin_of(fld, t):
    keys = t.get('units') or []
    where = {fld.loc(k) for k in keys}
    require(len(where) <= 1, 'rail or sea cargo must start in one hex')
    if where:
        o = where.pop()
        require('origin' not in t or t['origin'] == o, 'origin differs from the cargo hex')
        return o
    require(t.get('origin'), 'SP-only rail or sea movement needs origin')
    return t['origin']


class _Q:
    """turn_tools.transport.network 需要的最小查询对象：路网来自区域资料或宿主，不读数据包目录。"""

    def __init__(self, scn):
        self.src = dict(networks=dict(scn.get('networks') or {}), network_state=scn.get('network_state') or {})
        self.scn = scn
        self.refs, self.gaps = [], []

    def gap(self, code, *path):
        self.gaps.append(dict(code=code, path=list(path), reason=code.replace('_', ' ')))

    def table(self, key):
        if key == 'transport':
            return dict(hex_networks=self.scn.get('hex_networks') or {})
        if key == 'hexes':
            return self.scn.get('hexes_table') or {}
        return {}

    def result(self, data, useful=False):
        return dict(gaps=self.gaps, evidence=self.refs, data=data)


def route(scn, kind, origin, dest, points):
    """路网上的可达性。points 为货物的运输当量；路网单位为 T 时按 4.7 换算。返回 logistics._route 的输入。"""
    if points is None:
        return None
    if str(ROOT) not in sys.path:
        sys.path.append(str(ROOT))
    from turn_tools import transport
    q = _Q(scn)
    net = q.src['networks'].get(kind)
    if net is None and kind in (scn.get('hex_networks') or {}):
        from perception.networks import build
        net, gaps = build(q.table('hexes'), kind, scn['hex_networks'][kind], q.src['network_state'].get(kind))
        for g in gaps:
            q.gap(*g)
        if net is not None:
            q.src['networks'][kind] = net
    if not net:
        return dict(reachable=None, edges=[], gaps=[dict(code='missing_network', path=['transport', 'networks', kind])])
    amount = int(math.ceil(points * logistics.T_PER_SP)) if net.get('unit') == 'T' else points
    try:
        r = transport.network(q, dict(origin=origin, destination=dest, amount=amount, unit=net.get('unit'),
                                      kind=kind, reserved=net.get('reserved', {})))
    except ValueError as e:
        return dict(reachable=None, edges=[], gaps=[dict(code='bad_network', path=[kind], reason=str(e))])
    data = dict(r['data'])
    if q.gaps and data.get('reachable') is not True:
        data['reachable'] = None
    types = {e['id']: e.get('type') for e in net.get('edges', [])}
    data['edges'] = [dict(e, type=types.get(e['id'])) for e in data.get('edges', [])]
    data['gaps'] = q.gaps
    return data


def _trainbusting(fld, way, side):
    """13.3a：路径经过敌方 Trainbusting 标志所在格或相邻格（与 field_ops.cost 的区域一致）。整个盘面可见，路径已知即可判定。"""
    if not way or way.get('reachable') is not True:
        return None
    path = [e['from'] for e in way['edges'][:1]] + [e['to'] for e in way['edges']]
    marks = [u['hex'] for u in fld.b.units.values() if u['hex'] and u['name'].startswith('Trainbusting - ' + other(side))]
    try:
        return any(distance(h, m) <= 1 for h in path for m in marks)
    except (ValueError, TypeError, KeyError, IndexError):
        return None


def _multi_track(scn, way):
    types = scn.get('multi_track_types')
    if types is None or not way or way.get('reachable') is not True:
        return None
    return all(e.get('type') in types for e in way['edges'])


def _base_points(items):
    c = logistics._Check()
    return logistics._cargo_total(c, items)


def _zoc(fld, h, side):
    return bool(fld.zoc(h, side)) if h in fld.tiles else None


def _detrainable(scn, h):
    d = scn.get('detrainable')
    if isinstance(d, list):
        return h in d
    if isinstance(d, dict):
        return d.get(h)
    return None


def params(fld, t, side, seg=None, used_mp=None, stock=None):
    """参数单任务 → (logistics op, logistics params)。used_mp、stock 为本次核算内此前任务的用量（check.py 用）。"""
    op = t['op']
    lop = OPS[op]
    scn = scenario(fld)
    used_mp, stock = used_mp or {}, stock or Stock()
    used_cap = stock.used_cap
    seg = seg if seg is not None else segment(fld)
    keys = t.get('units') or []
    if lop in ('load', 'unload'):
        require(len(keys) == 1 and is_transport(fld, keys[0]), op + ' needs exactly one Transport Point in units')
        k = keys[0]
        h = fld.loc(k)
        p = dict(point=point(fld, k, used_mp.get(k, 0)), amount_T=t['amount_T'], segment=seg)
        if p['point']['load_T'] is not None:
            p['point']['load_T'] = stock.aboard(fld, k)                 # 含本次核算内此前的装卸
        if lop == 'load':
            p['hex'] = dict(dump_T=stock.left(fld, h, side) if h else None)
        else:
            p['hex'] = unload_hex(fld, h, side, scn)
        return lop, p
    if lop == 'split':
        require(keys and all(is_transport(fld, k) for k in keys), 'transport_split needs Transport Points in units')
        return lop, dict(before=[point(fld, k) for k in keys], after=t['into'], segment=seg,
                         counter_mix=_side(scn, 'counter_mix', side))
    o, dest = origin_of(fld, t), t['target']
    items = cargo(fld, keys, t.get('amount_T'), used_mp)
    kind = 'rail' if lop == 'rail' else 'sea'
    way = route(scn, kind, o, dest, _base_points(items))
    p = dict(cargo=items, route=way, segment=seg, used=fld.s.get(kind + '_used', {}).get(side, 0) + used_cap.get(kind, 0))
    p[kind + '_cap'] = _side(scn, kind + '_cap', side)
    if lop == 'rail':
        p.update(trainbusting=_trainbusting(fld, way, side), multi_track=_multi_track(scn, way),
                 entrain=dict(detrainable=_detrainable(scn, o), enemy_zoc=_zoc(fld, o, side)),
                 detrain=dict(detrainable=_detrainable(scn, dest), enemy_zoc=_zoc(fld, dest, side)))
    else:
        ports = scn.get('ports') if isinstance(scn.get('ports'), dict) else {}
        for end, h in (('origin', o), ('destination', dest)):
            cap = (ports.get(h) or {}).get('capacity_T') if h in ports else (0 if scn.get('ports_complete') else None)
            p[end] = dict(capacity_T=cap, enemy_zoc=_zoc(fld, h, side),
                          used_T=fld.s.get('port_used', {}).get(h, 0) + used_cap.get(('port', h), 0))
    return lop, p


def evaluate(fld, t, side, seg=None, used_mp=None, stock=None):
    stock = stock or Stock()
    lop, p = params(fld, t, side, seg, used_mp, stock)
    r = logistics.check(lop, p)
    why = stock.short(fld, t, side)[1] if lop != 'split' and t.get('amount_T') else None
    if why:
        r['reasons'].append(why)
        r['eligible'] = False
    way = p.get('route')
    if way and way.get('gaps'):
        r['data']['route_gaps'] = way['gaps']
    return lop, p, r


def why(r):
    return '; '.join(r['reasons']) if r['eligible'] is False else \
        'unknown, data missing: ' + '; '.join('{} ({})'.format(g['reason'], g['code']) for g in r['gaps'])


def record(fld, t, side, r, used_mp, stock):
    """把一次已放行任务的用量记进本次核算的累计（check.py 用；结算器写在 field 状态里）。"""
    for c in r['costs']:
        if c['resource'] == 'mp':
            used_mp[t['units'][0]] = used_mp.get(t['units'][0], 0) + c['amount']
        elif c['resource'] in ('rail_cap', 'sea_cap'):
            k = c['resource'][:-4]
            stock.used_cap[k] = stock.used_cap.get(k, 0) + c['amount']
    if t['op'] != 'transport_split':
        stock.take(fld, t, side)


# ----------------------------------------------------------- 结算器（resolve.py） ----

class TransportOps:
    """Resolver 的运输任务。依赖 Field/Resolver 的 emit、note、walk、stats、profiles、s。"""

    def do_transport(self, t):
        side = self.actor
        for k in t.get('units') or []:
            require(k in self.profiles and self.profiles[k]['side'] == side, 'not a unit of the acting side ' + k)
        lop, p, r = evaluate(self, t, side)
        require(r['eligible'] is not None, '{} {}'.format(t['op'], why(r)))
        require(r['eligible'], '{} refused: {}'.format(t['op'], why(r)))
        return getattr(self, '_transport_' + lop)(t, p, r)

    def _dump_tokens(self, key):
        return self.stats(key)['token_ids']

    def _settle(self, key, before, new):
        """登记补给堆在 transfer 之后的找零算子（与 Resolver._spend 相同的记账）。"""
        u = self.b.units.get(self.profiles[key]['id'])
        if u is None:
            self.s.setdefault('depleted', []).append(key)
            del self.profiles[key]
            return
        keep = [i for i in before[1:] + new if i in self.b.units and self.b.unit(i)['position'] == u['position']
                and self.b.unit(i)['name'] == u['name'] and i != u['id']]
        self.s.setdefault('change_T', {})[key] = keep

    def transport_T(self, side, frm, to, n, purpose):
        """frm / to 为格号或运输点键。格内有登记补给堆时只从登记的堆取、记进登记的堆。"""
        def end(x):
            if is_transport(self, x):
                return [(self.profiles[x]['id'], None)]
            regs = dumps_at(self, x, side)[0]
            return [(self.profiles[k]['id'], k) for k in regs] or [(x, None)]
        srcs, dst = end(frm), end(to)[0]
        touched = {k: list(self._dump_tokens(k)) for _, k in srcs + [dst] if k}
        new = []
        for ref, key in srcs:
            refs = [ref] if key is None else list(reversed(self._dump_tokens(key)))
            budget = n if key is None else max(0, self.stats(key)['free_T'])     # 不动其他事项预留的 T
            for r in refs:
                if not n:
                    break
                have = self.b.unit(r)['state']['T'] if key is not None else n
                take = min(n, have, budget)
                budget -= max(take, 0)
                if take <= 0:
                    continue
                serial = self.plan.serial
                self.emit('transfer', side=side, source=r, destination=dst[0], amount_T=take, purpose=purpose)
                new.extend('@new' + str(i) for i in range(serial + 1, self.plan.serial + 1))
                n -= take
        require(n == 0, 'incomplete transfer')
        for key, before in touched.items():
            self._settle(key, before, new)
        self.refresh()

    def _use(self, k, n):
        self.s['mp'][k] = self.s['mp'].get(k, 0) + n

    def _transport_load(self, t, p, r):
        k = t['units'][0]
        self.transport_T(self.actor, self.loc(k), k, t['amount_T'], 'load (13.2f)')
        self._use(k, r['data']['mp'])
        self.note('transport load', unit=k, amount_T=t['amount_T'], mp=r['data']['mp'], load_T=r['data']['load_T'])

    def _transport_unload(self, t, p, r):
        k = t['units'][0]
        self.transport_T(self.actor, k, self.loc(k), t['amount_T'], 'unload (13.2f)')
        self._use(k, r['data']['mp'])
        self.note('transport unload', unit=k, amount_T=t['amount_T'], mp=r['data']['mp'], load_T=r['data']['load_T'])

    def _transport_split(self, t, p, r):
        require(False, 'unsupported: Transport Point split/combine passes 13.2c, but no native action can '
                       'split or combine the counters; do it in VASSAL by hand')

    def _ship(self, t, p, r, kind, ref):
        side, keys, n = self.actor, t.get('units') or [], t.get('amount_T')
        o, dest = origin_of(self, t), t['target']
        require(dest in self.tiles, 'unmapped destination ' + str(dest))
        if keys:
            self.walk(keys, [dest])
            self.s['spent'].extend(k for k in keys if k not in self.s['spent'])     # 4.7d、13.3e、19.0f C
        if n:
            self.transport_T(side, o, dest, n, kind + ' (' + ref + ')')
        cost = r['data']['cost']
        used = self.s.setdefault(kind + '_used', {})
        used[side] = used.get(side, 0) + cost
        return o, dest, cost

    def _transport_rail(self, t, p, r):
        o, dest, cost = self._ship(t, p, r, 'rail', '13.3')
        self.note('rail movement', units=t.get('units') or [], amount_T=t.get('amount_T', 0), origin=o, target=dest,
                  rail_points=cost, rail_cap=r['data']['rail_cap'], rail_used=self.s['rail_used'][self.actor])

    def _transport_sea(self, t, p, r):
        o, dest, cost = self._ship(t, p, r, 'sea', '19.0f')
        ports = self.s.setdefault('port_used', {})
        for end, h in (('origin', o), ('destination', dest)):
            whole = r['data'].get(end + '_whole_phase')
            ports[h] = p[end]['capacity_T'] if whole else ports.get(h, 0) + cost * logistics.T_PER_SP
        self.note('sea movement', units=t.get('units') or [], amount_T=t.get('amount_T', 0), origin=o, target=dest,
                  sea_points=cost, sea_cap=r['data']['sea_cap'], port_used={h: ports[h] for h in (o, dest)})


# ---------------------------------------------------------------- check.py ----

def _report(ck, where, r, gaps_critical):
    for x in r['reasons']:
        ck.defect('{}：{}'.format(where, x))
    for g in r['gaps']:
        text = '{}：资料缺，按未知处理：{}（{}）'.format(where, g['reason'], g['code'])
        if gaps_critical:
            ck.skip(text, critical=True)
        else:
            ck.defect(text)
    for u in r['unchecked']:
        ck.skip('{}：{}'.format(where, u))
    ck.did('运输核算 ' + '、'.join(r['rule_refs']))


def precheck(ck, fld, t, where, actor, used_mp, used_T=None):
    """参数单任务的执行前核算。资料缺按未知否决（结算器同样拒绝）。used_T 是本批已占用的补给（来源 → T），与付款共用。"""
    stock = Stock(used_T, ck.__dict__.setdefault('_transport_used', {}), ck.held_T())
    seg = ck.row['segment'] if ck.row else None
    try:
        lop, p, r = evaluate(fld, t, actor, seg, used_mp, stock)
    except (ValueError, KeyError) as e:
        return ck.defect('{}：{}'.format(where, e))
    _report(ck, where, r, False)
    if lop == 'split' and r['eligible'] is not False:
        ck.defect(where + '：拆合符合 13.2c，但原生动作不能拆合运输点算子，结算器不执行，须在 VASSAL 里手动完成')
    if r['eligible']:
        record(fld, t, actor, r, used_mp, stock)


def precheck_transfer(ck, a, where, used_mp):
    """原生 transfer：一端是区域资料登记的运输点时按 13.2f/g 核装卸（同格、MP、载量、档位、卸货地点）。"""
    fld = ck.field()
    if fld is None:
        return ck.skip('{}：没有区域资料，transfer 是否为运输点装卸及其 13.2f/g 前提未核'.format(where))
    b = fld.b
    ends = [fld.ids.get(a[x]) if isinstance(a[x], str) else None for x in ('source', 'destination')]
    tp = [k if k and is_transport(fld, k) else None for k in ends]
    if not any(tp):
        named = [a[x] for x in ('source', 'destination') if isinstance(a[x], str) and a[x] in b.units
                 and 'T' in b.units[a[x]]['state'] and not b.units[a[x]]['name'].endswith(' Supply')]
        if named:
            return ck.skip('{}：{} 是区域资料未登记的运输算子，装卸前提（13.2f/g）未核'.format(where, '、'.join(named)),
                           critical=True)
        return ck.skip('{}：补给调动不经运输点，运输方式（铁路 13.3、海运 19.0）未核；需要核算时改交参数单 rail/shipping'
                       .format(where))
    if all(tp):
        return ck.defect('{}：运输点之间直接转载不是 13.2f 的装卸'.format(where))
    k = tp[1] or tp[0]
    load = tp[1] is not None
    other_end = a['source'] if load else a['destination']
    try:
        pos = b.target(other_end)[0]
    except (ValueError, KeyError, TypeError):
        pos = None
    if pos != fld.unit(k)['position']:
        return ck.defect('{}：运输点 {} 只能在所在格{}（13.2f）'.format(where, k, '装货' if load else '卸货'))
    side = a['side']
    if fld.profiles[k]['side'] != side:
        ck.defect('{}：{} 不属于 {}'.format(where, k, side))
    prior = None
    if not ck.replay:
        why = ck.prior_mp(fld, k)
        prior = ck.prior['mp'].get(k, 0) if why is None else None
    seg = ck.row['segment'] if ck.row else None
    t = dict(op='load' if load else 'unload', units=[k], amount_T=a['amount_T'])
    # 库存够不够、预留和同批的 spend 由 check.move_T 按格号或算子核；这里只累计装卸
    stock = Stock(ck.__dict__.setdefault('_transport_T', {}), ck.__dict__.setdefault('_transport_used', {}))
    lop, p = params(fld, t, side, seg, used_mp, stock)
    if prior is None and not ck.replay:
        p['point']['mp_left'] = None            # 本环节此前已用 MP 核不出
    elif prior and p['point']['mp_left'] is not None:
        p['point']['mp_left'] -= prior
    r = logistics.check(lop, p)
    _report(ck, where, r, True)
    if r['eligible'] is not False:
        record(fld, t, side, r, used_mp, stock)
