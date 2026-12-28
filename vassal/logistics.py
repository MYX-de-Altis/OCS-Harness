"""燃油、运输与补给调动的规则核算。OCS v4.3：12.5 燃油、4.7 运输当量、13.2 运输点、13.3 铁路、19.0 港口与海运。

纯计算，不读存档、不写盘面。规则数值取自 rules/ocs43.json；运力额度（Rail Cap、Sea Cap、港口容量）、
算子的印刷值和格内事实由调用方从数据包、启动交接包或盘面取来传入。缺的一律记为缺口，结论为 None（未知），
不当 0、空或合法。

两类入口：
  - resolve.py / check.py 共用的支付与 HQ 加油辅助：payment_parts、hq_fuel_cover、independent。
  - 运输核算 check(op, params)，op 取 load、unload、split、rail、sea，返回 INTERFACES 4.3 check 阶段的
    {eligible, costs, rule_refs, unchecked}，另带 reasons（拒绝依据）、gaps（缺资料）和 data（中间量）。
"""
import json
import math
import re
from pathlib import Path

RULES = json.loads((Path(__file__).resolve().parent / 'rules' / 'ocs43.json').read_text('utf-8-sig'))
T_PER_SP = RULES['T_per_SP']
TRANSPORT = RULES['transport']


def limit(name):
    return RULES['limits'][name]['value']


def _rule(name):
    return TRANSPORT[name]['value']


def require(ok, why):
    if not ok:
        raise ValueError(why)


def round_half_up(x):
    """4.1：小数部分不足 .5 舍去，.5 及以上进位。"""
    return int(math.floor(x + 0.5))


def _natural(n):
    return type(n) is int and n > 0


# ---------------------------------------------------------------- 支付 ----

def payment_parts(method, n, default_hq=None):
    """把付款方式拆成 [(source, hq, amount_T)]。

    单来源 {source, hq?}：整笔 n 从一处付。
    多来源 {sources: [{source, hq?, amount_T}, ...]}：每处各付指定数额，合计必须恰为 n，来源不得重复。
    只做形状和合计核对；各来源可达与余额由调用方在任何扣款之前全部核完，任一不足整笔拒绝。
    """
    require(_natural(n), 'payment must be a positive whole number of T')
    if 'sources' in method:
        require('source' not in method, 'give either source or sources, not both')
        parts = []
        for x in method['sources']:
            require(isinstance(x, dict) and x.get('source') and _natural(x.get('amount_T')),
                    'each split source needs source and a positive amount_T')
            parts.append((x['source'], x.get('hq', default_hq), x['amount_T']))
        require(len(parts) >= 1 and len({p[0] for p in parts}) == len(parts), 'repeated source in split payment')
        total = sum(p[2] for p in parts)
        require(total == n, 'split payment {}T does not equal the cost {}T'.format(total, n))
        return parts
    require(method.get('source'), 'payment needs a source')
    return [(method['source'], method.get('hq', default_hq), n)]


def fuel_method(method):
    """燃油付款方式的互斥核对（工具目录的小型 Schema 校验器不支持 not，放在这里）。返回方法名。"""
    require(isinstance(method, dict), 'fuel method must be an object')
    require(not ('source' in method and 'sources' in method), 'give either source or sources, not both')
    require(not (method.get('fuel_hq') and method.get('formation')), 'fuel_hq and formation are different methods (12.5c)')
    require(method.get('fuel_hq') or 'source' in method or 'sources' in method, 'fuel needs source, sources or fuel_hq')
    return 'hq' if method.get('fuel_hq') else 'formation' if method.get('formation') else 'unit'


# 付不出时的规则后果。条文见 memory/local/rules.json.gz 的 ocs；报价、准入、落子用同一句。
# 进攻补给付不出时先试自动改用内部储备（ground_combat.auto_attack），改不成的由 internals.outlook 按盘面写明原因和改法。
_NO_FUEL = '不付燃油不能动用任何 MP，这次移动或突袭不成立（12.5a、12.5b）；内部储备不能充作燃油（12.5g）'
CONSEQUENCE = {
    '单枚燃油': _NO_FUEL, '编队燃油': _NO_FUEL, 'HQ 燃油': _NO_FUEL,
    '进攻补给': '没有足额战斗补给的单位不能进攻（12.4）',
    '防守补给': '不能这样付防守补给；守方可以放弃战斗补给、半数防守（9.5 B），取不到图上补给时可用内部储备（12.10a）',
    '炮击补给': '不执行这次炮击，选中的炮兵不算已射击（10.1b）；炮击不能用内部储备（10.1b C）',
    '吃补给': '不能就地吃补给；断补又没有吃补给的单位标 Out of Supply 并查损耗（12.6d、12.8a）',
    '整备': '付不出整备费用，这次整备不成立（15.1 B）',
    '建造': '付不出费用，这次建造或修复不成立（13.8d）',
    '调拨': '来源没有这么多补给，这次调拨不成立（12.2）',
    '战斗补给': '没有足额战斗补给不能进攻（12.4）；能否改用内部储备（12.10）原生动作核不出，待核，改交参数单可以核算',
    '支出': '这笔支出不成立；用途认不出，所付事项的规则后果待核',
}
FUEL_WORD = re.compile('燃油|燃料|fuel|12\\.5', re.I)
BUILD_WORD = re.compile('建造|改良|修复|修理|construct|build|repair|13\\.8d|15\\.3|16\\.0b|19\\.0d', re.I)
_WORDS = ((FUEL_WORD, '单枚燃油'), (BUILD_WORD, '建造'), (re.compile('炮击|炮兵|barrage|artillery|10\\.1', re.I), '炮击补给'),
          (re.compile('战斗补给|进攻|突袭|attack|combat supply|overrun|12\\.4', re.I), '战斗补给'))


def shortage(what, facts, after=None):
    """补给不足的统一说明。付不出的整笔不付，不存在付出盘面上没有的补给。"""
    return '补给不足：{}；后果：{}'.format(facts, after or CONSEQUENCE.get(what, CONSEQUENCE['支出']))


def native_kind(action):
    """原生收付动作付的是哪一类，取 CONSEQUENCE 的键。spend 按 purpose 的用词认，认不出是“支出”。"""
    if action['action'] != 'spend':
        return dict(refit='整备', transfer='调拨').get(action['action'], '支出')
    return next((kind for word, kind in _WORDS if word.search(action.get('purpose') or '')), '支出')


# -------------------------------------------------------------- HQ 加油 ----

def independent(profile, key, formations):
    """3.2f：不属多单位编队、也不是多步单位。formations 未登记（None）时返回 None，不当作独立。"""
    if formations is None:
        return None
    t = profile[key]
    return t.get('steps') == 1 and not any(key in members for members in formations.values())


def hq_fuel_cover(fld, hq, keys, formations):
    """12.5c B、12.5e：HQ 本身，以及该 HQ 投送范围内（相邻即可）的独立单位，可由 HQ 法加油。

    fld 是 field_ops.Field。返回 (covered, refused)，refused 为 [(单位, 原因)]。投送距离在各单位开始移动时量。
    """
    t = fld.stats(hq)
    require(fld.profiles[hq]['kind'] == 'hq', 'not an HQ ' + hq)
    covered, refused = [], []
    throw = t.get('throw') or 0
    for k in keys:
        if k == hq:
            covered.append(k)
            continue
        ind = independent(fld.profiles, k, formations)
        if ind is None:
            refused.append((k, 'formation membership not certified, cannot treat as independent (3.2f)'))
            continue
        if not ind:
            refused.append((k, 'not an independent unit (3.2f); use the formation or single-unit method'))
            continue
        if throw <= 0:
            refused.append((k, 'HQ has no throw range in its current mode'))
            continue
        way = fld.link(t['hex'], fld.loc(k), t['side'], fld.profiles[hq]['throw_type'], throw)
        if way is None:
            refused.append((k, 'outside the HQ throw range (12.5e)'))
        else:
            covered.append(k)
    return covered, refused


# --------------------------------------------------------------- 运输核算 ----

class _Check:
    def __init__(self, *refs):
        self.reasons, self.gaps, self.unchecked, self.costs = [], [], [], []
        self.refs = list(refs)
        self.data = {}

    def no(self, why, ref=None):
        self.reasons.append(why)
        if ref and ref not in self.refs:
            self.refs.append(ref)

    def gap(self, code, path, why):
        self.gaps.append(dict(code=code, path=path, reason=why))

    def known(self, value, code, path, why):
        """布尔事实：None 记缺口返回 None，其他原样返回。"""
        if value is None:
            self.gap(code, path, why)
        return value

    def done(self):
        eligible = False if self.reasons else (None if self.gaps else True)
        return dict(eligible=eligible, costs=self.costs if eligible is not False else [], rule_refs=self.refs,
                    unchecked=self.unchecked, reasons=self.reasons, gaps=self.gaps, data=self.data)


def _segment(c, params, allowed_key):
    seg = params.get('segment')
    allowed = _rule(allowed_key)
    if seg is None:
        c.gap('unknown_segment', 'segment', 'current SoP segment not given')
    elif seg not in allowed:
        c.no('{} only in {} ({})'.format(params.get('op', 'operation'), '/'.join(allowed), TRANSPORT[allowed_key]['ref']),
             TRANSPORT[allowed_key]['ref'])


def equivalent(c, cargo, path):
    """4.7：返回一件货物占用的运力点数（1 点 = 1 SP 或 1 RE）。未知返回 None。"""
    kind = cargo.get('kind')
    if kind == 'sp':
        n = cargo.get('amount_T')
        if not _natural(n):
            c.gap('unknown_amount', path + ['amount_T'], 'SP cargo needs a positive amount_T')
            return None
        return n / T_PER_SP
    if kind == 'transport':
        n = cargo.get('points')
        if not _natural(n):
            c.gap('unknown_points', path + ['points'], 'Transport Point size not given')
            return None
        return float(n)       # 4.7c、13.2e：无论是否满载，按运输点本身大小计
    if kind == 'unit':
        re, ma, mob = cargo.get('re'), cargo.get('move_ma'), cargo.get('move_mobility')
        if not isinstance(re, (int, float)) or isinstance(re, bool) or re <= 0:
            c.gap('unknown_re', path + ['re'], 'unit RE size not given')
            return None
        if ma is None or mob is None:
            c.gap('unknown_move_face', path + ['move_ma'], 'printed Move Mode MA and mobility needed for 4.7b')
            return None
        lo, hi = _rule('leg_halved_ma')
        return re / 2.0 if mob == 'leg' and lo <= ma <= hi else float(re)
    c.gap('unknown_cargo', path + ['kind'], 'cargo kind must be sp, transport or unit')
    return None


def _cargo_total(c, cargo):
    total = 0.0
    for i, x in enumerate(cargo):
        n = equivalent(c, x, ['cargo', i])
        if n is None:
            total = None
        elif total is not None:
            total += n
    return total


def _mode_rules(c, cargo, before, ref):
    """被运的战斗单位须为移动模式；before 为装运前已用 MP 的上限比例（None 表示不得移动）。"""
    for i, x in enumerate(cargo):
        if x.get('kind') != 'unit':
            continue
        mode = c.known(x.get('mode'), 'unknown_mode', ['cargo', i, 'mode'], 'unit mode not given')
        if mode is not None and mode != 'move':
            c.no('{} must be in Move Mode ({})'.format(x.get('id', i), ref), ref)
        used = x.get('mp_used')
        if used is None:
            c.gap('unknown_mp_used', ['cargo', i, 'mp_used'], 'MP already spent this phase not given')
        elif before is None and used > 0:
            c.no('{} moved before shipping ({})'.format(x.get('id', i), ref), ref)
        elif before is not None and x.get('ma') is not None and used > x['ma'] * before:
            c.no('{} spent more than half its MA before entraining ({})'.format(x.get('id', i), ref), ref)
        elif before is not None and x.get('ma') is None:
            c.gap('unknown_ma', ['cargo', i, 'ma'], 'current MA needed to check half-MA before entraining')


def _capacity(c, account, total, cap, used, ref):
    if cap is None:
        c.gap('unknown_' + account, account, account + ' for this turn not given by the scenario')
        return
    used = used or 0
    c.data.update({account: cap, account + '_used': used, account + '_left': cap - used})
    if total is not None:
        if total > cap - used:
            c.no('{} needs {} points, {} left of {} ({})'.format(account, total, cap - used, cap, ref), ref)
        else:
            c.costs.append(dict(account=account, resource=account, amount=total, unit='point'))


def _route(c, route, key):
    """接 transport.network的 data：reachable True/False/None。"""
    if route is None:
        c.gap('unknown_route', key, 'network route not given')
        return
    r = route.get('reachable')
    if r is None:
        c.gap('unknown_route', key, 'network route unknown or partial')
    elif r is False:
        c.no('no open {} path with enough capacity'.format(key), '04.09 transport.network')
    c.data[key + '_edges'] = [e.get('id') for e in route.get('edges', [])]


def check_load(params, unload=False):
    """13.2f、13.2g：运输点装卸。

    params: point {id, points, printed_ma, mp_left, load_T, organic, load_levels?}, amount_T,
            hex {dump_T（同格未装载的本方 SP）, friendly_combat, port, airbase, unloaded_dump}, segment（可省）。
    """
    ref = '13.2f'
    c = _Check(ref)
    p, n, h = params.get('point') or {}, params.get('amount_T'), params.get('hex') or {}
    if not _natural(n):
        c.no('amount_T must be a positive whole number of T')
    size, ma, left, have = p.get('points'), p.get('printed_ma'), p.get('mp_left'), p.get('load_T')
    if not _natural(size):
        c.gap('unknown_points', ['point', 'points'], 'Transport Point size not given')
    if have is None:
        c.gap('unknown_load', ['point', 'load_T'], 'current load not given')
    if ma is None:
        c.gap('unknown_printed_ma', ['point', 'printed_ma'], 'printed MA not given')
        mp = None
    else:
        mp = round_half_up(ma * _rule('load_mp_fraction'))
        c.data['mp'] = mp
        if left is None:
            c.gap('unknown_mp_left', ['point', 'mp_left'], 'remaining MP not given')
        elif mp > left:
            c.no('{} needs {} MP to {}, has {} ({})'.format(p.get('id'), mp, 'unload' if unload else 'load', left, ref))
        else:
            c.costs.append(dict(account=p.get('id'), resource='mp', amount=mp, unit='MP'))
    if c.reasons and not _natural(n):
        return c.done()
    if unload:
        if p.get('organic') is True:
            c.no('Organic Trucks never unload on the map (13.2g A)', '13.2g')
        elif p.get('organic') is None:
            c.gap('unknown_organic', ['point', 'organic'], 'whether the truck is organic not given')
        if have is not None and _natural(n) and n > have:
            c.no('cannot unload {}T, carrying {}T'.format(n, have))
        facts = [h.get(k) for k in ('friendly_combat', 'port', 'airbase', 'unloaded_dump')]
        if not any(f is True for f in facts):
            if any(f is None for f in facts):
                c.gap('unknown_unload_hex', 'hex', 'unload hex contents not fully known')
            else:
                c.no('unload only where there is a friendly combat unit, port, air base or unloaded dump (13.2f)')
        after = (have - n) if have is not None and _natural(n) else None
    else:
        dump = h.get('dump_T')
        if dump is None:
            c.gap('unknown_dump', ['hex', 'dump_T'], 'unloaded friendly SP in the same hex not given')
        elif _natural(n) and n > dump:
            c.no('load only from a dump in the same hex: {}T there, {}T asked (13.2f)'.format(dump, n))
        cap = size * _rule('point_carries_T') if _natural(size) else None
        after = (have + n) if have is not None and _natural(n) else None
        if cap is not None and after is not None and after > cap:
            c.no('{} carries at most {}T, would hold {}T (13.2c, 4.7c)'.format(p.get('id'), cap, after), '13.2c')
    c.data['load_T'] = after
    levels = p.get('load_levels')
    if after is not None and not c.reasons:
        if levels is None:
            c.unchecked.append('whether the counter can show a {}T load was not checked (no load_levels)'.format(after))
        elif after not in levels:
            c.no('the counter cannot show a {}T load; split the Transport Point first (13.2c)'.format(after), '13.2c')
    return c.done()


def check_split(params):
    """13.2c：运输点拆合。同格、同类、本方移动阶段、点数与载荷守恒，自有卡车不与普通卡车互拆合。

    params: before [{id, points, load_T, type, organic, hex}], after [{points, load_T}], segment, counter_mix?
    """
    ref = '13.2c'
    c = _Check(ref)
    _segment(c, dict(params, op='split/combine'), 'split_segments')
    before, after = params.get('before') or [], params.get('after') or []
    if not before or not after:
        c.no('split/combine needs the pieces before and after')
        return c.done()
    hexes = {x.get('hex') for x in before}
    if None in hexes:
        c.gap('unknown_hex', 'before', 'location of a Transport Point not given')
    elif len(hexes) != 1:
        c.no('all Transport Points must be in one hex (13.2c)')
    kinds = {x.get('type') for x in before}
    organic = {x.get('organic') for x in before}
    if None in kinds or None in organic:
        c.gap('unknown_type', 'before', 'Transport Point type or organic flag not given')
    elif len(kinds) != 1 or len(organic) != 1:
        c.no('different types of Transport Points (including Organic and regular) never combine (13.2c)')
    total = lambda xs, k: sum(x.get(k) or 0 for x in xs) if all(x.get(k) is not None for x in xs) else None
    pb, pa, lb, la = total(before, 'points'), total(after, 'points'), total(before, 'load_T'), total(after, 'load_T')
    if None in (pb, pa, lb, la):
        c.gap('unknown_points_or_load', 'after', 'points and load of every piece needed')
    else:
        if pb != pa:
            c.no('points before {} and after {} differ'.format(pb, pa))
        if lb != la:
            c.no('load before {}T and after {}T differ'.format(lb, la))
        for i, x in enumerate(after):
            if not _natural(x['points']):
                c.no('piece {} has no points'.format(i))
            elif x['load_T'] > x['points'] * _rule('point_carries_T'):
                c.no('piece {} carries {}T over its {}-point capacity'.format(i, x['load_T'], x['points']))
    mix = params.get('counter_mix')
    if mix is None:
        c.unchecked.append('counter-mix limits not checked (no counter_mix)')
    elif not c.reasons:
        need = {}
        for x in after:
            need[x['points']] = need.get(x['points'], 0) + 1
        for v in before:
            need[v['points']] = need.get(v['points'], 0) - 1        # 拆合前用掉的算子腾出来
        for size, n in sorted(need.items()):
            if n > mix.get(str(size), mix.get(size, 0)):
                c.no('counter mix has no spare {}-point counter'.format(size))
    c.unchecked.append('after split/combine the pieces still obey 6.1f on further movement')
    return c.done()


def check_rail(params):
    """13.3：铁路运输。params: cargo、route（transport.network 的 data）、multi_track、trainbusting、
    entrain/detrain（{detrainable, enemy_zoc}）、rail_cap、used、segment。"""
    ref = '13.3'
    c = _Check(ref, '4.7')
    _segment(c, dict(params, op='rail'), 'rail_segments')
    cargo = params.get('cargo') or []
    if not cargo:
        c.no('no rail cargo')
        return c.done()
    for i, x in enumerate(cargo):
        if x.get('kind') not in ('sp', 'transport', 'unit'):
            c.no('only combat units, Transport Points and SP move by rail (13.3a)')
    _mode_rules(c, cargo, 0.5, '13.3e')
    for end in ('entrain', 'detrain'):
        e = params.get(end) or {}
        ok = c.known(e.get('detrainable'), 'unknown_' + end, [end, 'detrainable'], end + ' hex detrainable status unknown')
        zoc = c.known(e.get('enemy_zoc'), 'unknown_' + end, [end, 'enemy_zoc'], end + ' hex enemy ZOC unknown')
        if ok is False:
            c.no('{} hex is not detrainable (13.3c)'.format(end), '13.3c')
        if zoc is True:
            c.no('{} hex is in an enemy ZOC (13.3e, 4.5a C)'.format(end), '13.3e')
    _route(c, params.get('route'), 'rail')
    tb = c.known(params.get('trainbusting'), 'unknown_trainbusting', 'trainbusting', 'whether the path crosses Trainbusting is unknown')
    mt = c.known(params.get('multi_track'), 'unknown_multi_track', 'multi_track', 'whether the whole path is multi-track is unknown')
    total = _cargo_total(c, cargo)
    if total is not None and tb is not None and mt is not None:
        total *= _rule('rail_trainbusting_factor') if tb else 1
        total *= _rule('rail_multitrack_factor') if mt else 1
    elif total is not None:
        total = None
    c.data['cost'] = total
    _capacity(c, 'rail_cap', total, params.get('rail_cap'), params.get('used'), '13.3b')
    c.unchecked.append('Rail Cap cannot be saved between turns: used must be this turn only (13.3b)')
    c.unchecked.append('no further movement after detraining (4.7d, 13.3e)')
    return c.done()


def check_sea(params):
    """19.0：海运。params: cargo、origin/destination（{capacity_T, used_T, enemy_zoc}）、route、sea_cap、used、segment。"""
    ref = '19.0f'
    c = _Check(ref, '19.0a', '4.7')
    _segment(c, dict(params, op='shipping'), 'sea_segments')
    cargo = params.get('cargo') or []
    if not cargo:
        c.no('no cargo')
        return c.done()
    _mode_rules(c, cargo, None, '19.0f A C')
    total = _cargo_total(c, cargo)
    c.data['cost'] = total
    for end in ('origin', 'destination'):
        port = params.get(end) or {}
        zoc = c.known(port.get('enemy_zoc'), 'unknown_port', [end, 'enemy_zoc'], end + ' port enemy ZOC unknown')
        cap, used = port.get('capacity_T'), port.get('used_T')
        if zoc is True:
            c.no('{} port is shut down by enemy ZOC (19.0a, 19.0f F)'.format(end), '19.0a')
            continue
        if cap is None or used is None:
            c.gap('unknown_port', [end, 'capacity_T'], end + ' port capacity or use this phase unknown')
            continue
        if total is None:
            continue
        need_T = total * T_PER_SP
        single = len(cargo) == 1 and cargo[0].get('kind') == 'unit'
        if need_T > cap - used and not (single and cap > 0 and used == 0):
            c.no('{} port has {}T of {}T left this phase, cargo needs {}T (19.0a)'.format(end, cap - used, cap, need_T))
        elif need_T > cap - used:
            c.data[end + '_whole_phase'] = True     # 19.0a 例外：用满整个阶段的容量装卸单个单位
    _route(c, params.get('route'), 'sea')
    _capacity(c, 'sea_cap', total, params.get('sea_cap'), params.get('used'), '19.0f')
    c.unchecked.append('no movement before or after shipping (19.0f C)')
    return c.done()


OPS = dict(load=check_load, unload=lambda p: check_load(p, unload=True), split=check_split,
           rail=check_rail, sea=check_sea)


def check(op, params):
    require(op in OPS, 'unknown transport operation ' + str(op))
    return OPS[op](params)
