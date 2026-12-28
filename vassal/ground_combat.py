"""OCS 4.3 地面战斗（Overrun 与普通战斗）的选规开关、战斗补给与内部储备调用点。

选规：默认不考虑，用户声明后才启用。本局启用了哪些由宿主放进 intent['options']，统一取自 roles.options.enabled
（启动交接包里经用户确认的，加上推演中用户声明的，见 from_package）。格式可以是
  {"enabled": ["21.8", ...], "source": "..."}、Package.rules() 原样、或字符串列表。
每项是选规编号/名称字符串（按 rules/options43.json 识别，见 option_catalog.py），或用户、数据包声明了影响领域的
{"id":..., "affects":[...]}（目录里有的仍以目录为准）。没有给出 = 没有启用任何选规，与空列表相同。
只有会改变地面战斗而未实现的选规才拒绝地面战斗；与战斗无关的（只影响胜负、移动等）不拦。
目录里没有、又没声明影响领域的，是否影响地面战斗未知：拒绝普通战斗与突袭，原因写明要用户声明影响领域，其他行动不拦。

内部储备（12.10）：Low/Exhausted 状态机和支付由 提供。本模块只负责
  1) 判断是否允许改用内部储备（12.10a：能从图上补给堆取到所需 SP 时不允许；12.10h：多步单位图上不足的部分照付作废）；
  2) 通过 register_internal_provider 注册的唯一接口请求支付，按返回结果放行、拒绝或停下；
  3) 发出接口给出的原生动作并记账；
  4) 写明的图上补给付不出、规则允许时，自动改用内部储备（auto_attack、auto_defense，check.py、quote.py 同用）。
默认接 vassal/internals.py 的 provider；接口不存在或被显式断开时，任何使用内部储备的战斗都拒绝。请求与结果格式见 REQUEST / RESULT 和 check_result。
"""
from copy import deepcopy
from itertools import product
import json
from pathlib import Path
from native import require
import logistics
from option_catalog import blocks, lookup, unknown_text

HERE = Path(__file__).resolve().parent
REQUEST = 'ocs.internal_stocks.request/1'
RESULT = 'ocs.internal_stocks.result/1'

try:
    import internals as _internals
    _provider = [_internals.provider]
except (ImportError, AttributeError):
    _provider = [None]
DEFAULT_PROVIDER = _provider[0]


def parse_options(src):
    """返回 {known, enabled:{id:条目}, unrecognized:[...], source}。src 为 None（没有给出）等同没有启用任何选规；
    known 恒为 True，只为兼容已有调用方而保留。"""
    if src is None:
        return dict(known=True, enabled={}, unrecognized=[], source=None)
    if isinstance(src, dict):
        require('enabled' in src or 'options' in src, 'options 需含 enabled 或 options')
        items = src['enabled'] if 'enabled' in src else src['options']
        source = src.get('source') or ('startup package rules.options' if 'options' in src else None)
    else:
        items, source = src, None
    require(isinstance(items, list), '选规列表必须是数组')
    enabled, unknown = {}, []
    for item in items:
        if isinstance(item, dict):
            require(isinstance(item.get('id'), str) and item['id'].strip(), '选规声明缺 id')
            rows = lookup(item['id'])
            if not rows:
                require(isinstance(item.get('affects'), list), '目录外选规须由数据包声明 affects：' + item['id'])
                rows = [dict(id=item['id'], title=item.get('title', item['id']), affects=list(item['affects']),
                             implemented=list(item.get('implemented', [])), declared=True)]
        else:
            require(isinstance(item, str) and item.strip(), '选规项必须是非空字符串或 {id, affects}')
            rows = lookup(item)
            if not rows:
                unknown.append(item)
                continue
        for r in rows:
            enabled[r['id']] = r
    return dict(known=True, enabled=enabled, unrecognized=unknown, source=source)


def _root():
    import sys
    root = str(HERE.parent)
    if root not in sys.path:
        sys.path.append(root)


def from_package(pkg):
    """启动交接包所属的对局 → intent['options']：本局已启用的选规，经 roles.options.enabled 现读
    （包里经用户确认的，加上 play.json 里用户声明的）。都没有时 enabled 为空列表。
    目录外而用户声明了影响领域的写成 {id, affects, ref}，其余只写规则名。"""
    opts = (pkg.rules() or {}).get('options')
    require(opts is None or isinstance(opts, list), '启动交接包 rules.options 须为数组')
    _root()
    from roles import options
    root = getattr(pkg, 'root', None)
    rows = options.domains(root, pkg, None if root else {})
    source = ' + '.join(['startup ' + str(pkg.ref()['id']) + ' rules.options'] +
                        [r['ref'] for r in rows if r['by'] == 'user'])
    return dict(enabled=[dict(id=r['option'], affects=r['affects'], ref=r['affects_ref']) if r['basis'] == 'user'
                         else r['option'] for r in rows], source=source)


def _open_package(ref):
    _root()
    from startup.package import Package
    require(isinstance(ref, dict) and ref.get('project') and ref.get('seal'),
            '宿主上下文 startup 须给出启动交接包的 project 与 seal')
    return Package.open(ref['project'], ref['seal'])      # StartupError 是 ValueError，封存不符即拒绝


def context_options(ctx, opener=None):
    """宿主上下文（写入入口 / 核算器的 ctx）→ intent['options']；None 表示宿主没有给，按没有启用处理。

    ctx['startup'] = {project, seal}（runtime_for 从对局登记的启动引用接上）时按该对局现读（见 from_package）；
    没有对局的离线工具、测试可在 ctx['options'] 直接给出。二者同给时须与本局现行的一致。
    """
    given = ctx.get('options')
    ref = ctx.get('startup')
    pkg = None
    if ref:
        pkg = from_package((opener or _open_package)(ref))
    if given is None:
        return pkg
    named = lambda src: (lambda o: sorted(set(list(o['enabled']) + o['unrecognized'])))(parse_options(src))
    mine = named(given)                                    # 形状不对即拒绝
    if ref:
        require(mine == named(pkg), '宿主给出的选规与本局已启用的选规不一致')      # 只比规则，领域以本局声明为准
        return pkg
    return given


def blocking(opts, fort=False):
    """已启用选规中会阻止地面战斗的原因列表。"""
    why = [unknown_text(x) for x in opts['unrecognized']]
    for oid, r in sorted(opts['enabled'].items()):
        kind = blocks(r)
        if kind == 'all':
            why.append('已启用选规 {} {} 会改变地面战斗，尚未实现'.format(oid, r['title']))
        elif kind == 'fort' and fort:
            why.append('已启用选规 {} {} 改变工事格的占领处理，尚未实现'.format(oid, r['title']))
    return why


def register_internal_provider(fn):
    """的内部储备支付接口在此注册：fn(request, field) -> result。传 None 取消。返回原先的接口。"""
    old = _provider[0]
    _provider[0] = fn
    return old


def check_result(req, res):
    require(isinstance(res, dict) and res.get('schema') == RESULT, '内部储备接口返回格式不符 ' + RESULT)
    units = res.get('units')
    want = [u['unit'] for u in req['units']]
    require(isinstance(units, dict) and sorted(units) == sorted(want), '内部储备结果与请求单位不一致')
    for k, v in units.items():
        st = v.get('status')
        require(st in ('paid', 'refused', 'unknown'), '内部储备结果状态无效 ' + k)
        if st == 'paid':
            require(v.get('after') in ('Low', 'Exhausted'), '已付内部储备须给出新状态 Low/Exhausted ' + k)
        else:
            require(isinstance(v.get('reason'), str) and v['reason'], '内部储备拒绝或未知须给原因 ' + k)
    acts = res.get('actions', [])
    require(isinstance(acts, list) and all(isinstance(a, dict) and isinstance(a.get('action'), str) for a in acts),
            '内部储备接口的原生动作格式无效')
    return res


class GroundCombat:
    """Resolver 的地面战斗补充。依赖 Field/Resolver 的 pay、supply、stats、note、emit。"""

    def combat_gate(self, t, defenders):
        """选规开关。返回 True 表示按 21.8 进攻空格。"""
        o = self.options
        h = t['target']
        why = blocking(o, bool(self.fort(h)))
        require(not why, '; '.join(why))
        if defenders:
            return False
        require('21.8' in o['enabled'], 'target hex has no enemy units (21.8 Attacking Empties not enabled)')
        require(t['op'] == 'regular', '21.8a: attacking empties only in a Combat Segment, not by overrun')
        require(not t.get('air_dropped'), '21.8c air-dropped attacks on empties not implemented')
        return True

    # ---- 战斗补给 ----
    def _dumps(self, side):
        return sorted(k for k, v in self.profiles.items() if v['kind'] == 'dump' and v['side'] == side
                      and self.loc(k) in self.tiles and self.unit(k)['name'] == side + ' Supply')

    def _onmap(self, k, planned):
        """单位 k 可直取或经 HQ 转投的图上补给堆 → (hq, 扣除本战已计划支出后的可用 T)。"""
        side = self.profiles[k]['side']
        hqs = [None] + sorted(q for q, v in self.profiles.items() if v['side'] == side and v['kind'] == 'hq'
                              and q != k and self.loc(q) in self.tiles and not self.stats(q)['dg']
                              and self.stats(q)['throw'])
        out = {}
        for d in self._dumps(side):
            free = self.stats(d)['free_T'] - planned.get(d, 0)
            for q in hqs:
                try:
                    ok = self.supply(k, d, q)['reachable']
                except ValueError:
                    ok = False
                if ok:
                    out[d] = (q, free)
                    break
        return out

    def internal_eligibility(self, keys, cost, planned):
        """12.10a 与 12.10h。返回须照付作废的图上补给 [(unit, dump, hq, T)]，并更新 planned。"""
        waste = []
        for k in keys:
            ways = self._onmap(k, planned)
            total = sum(max(0, free) for _, free in ways.values())
            require(total < cost[k], 'internal stocks only when on-map SP is unavailable (12.10a): {} can obtain {}T '
                                     'of {}T on map'.format(k, total, cost[k]))
            if total and self.stats(k)['steps'] > 1:
                for d, (q, free) in sorted(ways.items()):
                    if free > 0:
                        waste.append((k, d, q, free))
                        planned[d] = planned.get(d, 0) + free
        return waste

    def internal_call(self, side, keys, purpose):
        fn = _provider[0]
        require(fn, 'internal stocks payment interface (07.21) is not connected')
        req = dict(schema=REQUEST, side=side, purpose=purpose, combat=self.prefix, phase=self.phase,
                   units=[dict(unit=k, id=self.unit(k)['id'], steps=self.stats(k)['steps']) for k in keys],
                   rule_refs=['12.10', '12.10b', '12.10c', '12.10d', '12.10g'])
        return req, check_result(req, fn(deepcopy(req), self))

    def internal_apply(self, side, purpose, res, auto=None):
        for a in res.get('actions', []):
            self.emit(a['action'], **{x: y for x, y in a.items() if x not in ('action', 'event', 'task')})
        units = {k: {x: v.get(x) for x in ('status', 'before', 'after', 'reason') if v.get(x) is not None}
                 for k, v in sorted(res['units'].items())}
        self.s.setdefault('internal_stocks', []).append(dict(side=side, purpose=purpose, units=units,
                                                             provider=res.get('provider'), **({'auto': notice(auto)} if auto else {})))
        self.note('internal stocks', side=side, purpose=purpose, units=units, **({'auto': auto['units']} if auto else {}))
        if auto and auto['needs_ruling']:
            rows = self.s.setdefault('unchecked', [])
            if auto['text'] not in rows:
                rows.append(auto['text'])

    def attack_supply(self, units, method, reason):
        """进攻方战斗补给：每个单位用图上 SP 或自身内部储备，二者可在单位之间混用（12.10g），不能替别人付（12.10d）。"""
        require(isinstance(method, dict), 'units cannot attack without combat supply (9.5A); only defenders may withhold')
        auto = auto_attack(self, units, method)
        method = auto['method'] if auto else method
        internal = list(method.get('internal', []))
        require(len(set(internal)) == len(internal) and set(internal) <= set(units),
                'internal stocks only for the participating units (12.10d)')
        onmap = [k for k in units if k not in internal]
        require(onmap or not ('source' in method or 'sources' in method),
                'every attacker uses internal stocks; an on-map source would not be charged (give internal only)')
        n = sum(self.stats(k)['steps'] for k in onmap)
        planned = {}
        if onmap:
            for src, _, amt in logistics.payment_parts(method, n):
                planned[src] = planned.get(src, 0) + amt
        res, waste = None, []
        if internal:
            waste = self.internal_eligibility(internal, {k: self.stats(k)['steps'] for k in internal}, planned)
            _, res = self.internal_call(self.actor, internal, 'attack')
            bad = {k: v['reason'] for k, v in res['units'].items() if v['status'] != 'paid'}
            require(not bad, 'cannot attack without combat supply (12.10c): ' + json.dumps(bad, ensure_ascii=False))
        if onmap:
            self.pay(onmap, method, n, reason)
        for k, d, q, amt in waste:
            self.pay([k], dict(source=d, hq=q), amt, 'wasted on-map supply (12.10h)')
        if res:
            self.internal_apply(self.actor, 'attack', res, auto)

    def defense_supply(self, d, method):
        """防守方战斗补给。返回没有战斗补给、按半数防守的单位集合（9.5B、12.10c）。"""
        if method == 'withhold':
            self.note('defense supply withheld', units=d)
            return set(d)
        require(isinstance(method, dict), 'defense_supply must be "withhold" or a supply method')
        n = 1 if sum(self.stats(k)['re'] for k in d) <= 1 else 2
        auto = auto_defense(self, d, method, n)
        method = auto['method'] if auto else method
        internal = list(method.get('internal', []))
        if not internal:
            self.pay(d, method, n, 'defense')
            return set()
        require(sorted(internal) == sorted(d) and len(set(internal)) == len(internal),
                'defense from internal stocks must cover every defending unit; mixing with on-map SP is not supported')
        side = self.profiles[d[0]]['side']
        part = {k: sum(max(0, free) for _, free in self._onmap(k, {}).values()) for k in d}
        part = {k: v for k, v in part.items() if 0 < v < n}
        require(not part, 'needs ruling: defenders can obtain only part of the {}T defense supply on map ({}); '
                          'whether internal stocks may then be used on defense and the partial SP wasted is not '
                          'settled by 12.10g/h'.format(n, json.dumps(part, ensure_ascii=False)))
        waste = self.internal_eligibility(d, {k: n for k in d}, {})
        _, res = self.internal_call(side, d, 'defense')
        unknown = {k: v['reason'] for k, v in res['units'].items() if v['status'] == 'unknown'}
        require(not unknown, 'internal stocks state unknown: ' + json.dumps(unknown, ensure_ascii=False))
        for k, dump, q, amt in waste:
            self.pay([k], dict(source=dump, hq=q), amt, 'wasted on-map supply (12.10h)')
        self.internal_apply(side, 'defense', res, auto)
        return {k for k, v in res['units'].items() if v['status'] == 'refused'}


class Blind(ValueError):
    """盘面有读不出的格或算子，来源是否可达不能下结论。"""


def probe(fld):
    """把只读盘面当结算器读：只用上面的来源与资格推导，不改盘面。check.py、quote.py、internals.outlook 用。"""

    class Probe(GroundCombat):
        def __getattr__(self, name):
            return getattr(fld, name)

        def _onmap(self, k, planned):
            """上游把每个 ValueError 都当作取不到。盘面读不出的不能算取不到，改为抛 Blind。"""
            blind = []

            def supply(*a):
                try:
                    return fld.supply(*a)
                except ValueError as e:
                    if str(e).startswith(('unclassified counter', 'unmapped hex')):
                        blind.append(str(e))
                    raise
            self.supply = supply
            ways = GroundCombat._onmap(self, k, planned)
            if blind:
                raise Blind('{} 取得到哪些图上补给核不出：{}'.format(k, '；'.join(sorted(set(blind)))))
            return ways
    return Probe()


# ---- 图上补给付不出时自动改用内部储备。报价、准入、结算器三处都调这里，再照写明 internal 的原有路径付 ----
AUTO = 'auto_internal'      # 付款方式里的可选项，写 false 即不自动改用


def _short(field, units, parts, what, stock):
    """写明的来源付不付得出。同批前面用光而撤下的补给堆算 0T；来源根本没登记是资料问题，不算不足。"""
    lost = [src for src, _, _ in parts if src not in field.profiles]
    if lost:
        return set(lost) <= set(field.s.get('depleted', []))
    return stock.payable(field, units, parts, what)[1] is not None


def _spread(field, keys, rows, n, stock):
    """写明的来源按写出的次序替 keys 付 n T。返回 [(来源, hq, T)]，付不出时 None。"""
    out = []
    for src, hq in rows:
        if src not in field.profiles or not all(field.supply(k, src, hq)['reachable'] for k in keys):
            continue
        take = min(n, stock.room(field, src))
        if take > 0:
            out.append((src, hq, take))
            n -= take
        if not n:
            return out
    return None


def _use(st):
    return 'low' if st == 'full' else 'exhausted'


def auto_attack(field, keys, method, per_step=1, stock=None, ledger=None):
    """进攻补给按写明的来源付不出时，改成哪些单位用自身内部储备。不用改、写明不改或没有合法改法时返回 None。

    每种分法都满足 12.10a（用内部储备的单位，在其余单位付过图上补给之后，图上取不到自己所需的数额）、12.10c、12.10g，
    图上补给只从写明的来源付，不替行动方换来源；已写在 internal 里的单位照旧。多步单位取得到的零头照付作废（12.10h）。
    合法分法多于一种时，谁付图上补给条文没有写明：默认 keys 里排在前面的先付图上补给，其余分法列在 options，标 needs_ruling。
    stock 是本次核算的 transport_ops.Stock（结算器里盘面随执行更新，不用给）。返回 {method, 及 notice 的各键}。
    """
    import internals
    import transport_ops
    fixed = list(method.get('internal') or [])
    free = [k for k in keys if k not in fixed]
    if method.get(AUTO) is False or not free or len(free) > internals.MAX_ENUM or not set(fixed) <= set(keys):
        return None
    stock = stock or transport_ops.Stock()
    need = {k: field.stats(k)['steps'] * per_step for k in keys}
    try:
        parts = logistics.payment_parts(method, sum(need[k] for k in free))
        if not _short(field, free, parts, '进攻补给', stock):
            return None
        view = probe(field)
        ways = {k: {d: max(0, n) for d, (_, n) in view._onmap(k, stock.used_T).items()} for k in keys}
    except ValueError:                                  # 写法不成立或盘面读不出：由原来的付款路径报
        return None
    ledger = field.s.get(internals.LEDGER_KEY) if ledger is None else ledger
    states = {k: internals.state_of(ledger, field.p.get(internals.LEDGER_KEY), k) for k in keys}
    rows, base = [p[:2] for p in parts], {k: v for k, v in method.items() if k not in ('source', 'hq', 'sources', 'internal', AUTO)}
    options, methods, unsure = [], [], []
    for combo in product((True, False), repeat=len(free)):      # 次序固定：排在前面的先付图上补给
        onmap = [k for k, x in zip(free, combo) if x]
        own = [k for k in keys if k not in onmap]
        if len(onmap) == len(free) or any(states[k] == 'exhausted' for k in own):
            continue
        paid = _spread(field, onmap, rows, sum(need[k] for k in onmap), stock) if onmap else []
        if paid is None:
            continue
        spent = {src: n for src, _, n in paid}
        left = lambda k: {d: n - spent.get(d, 0) for d, n in ways[k].items() if n > spent.get(d, 0)}
        if any(sum(left(k).values()) >= need[k] for k in own):
            continue
        unknown = [k for k in own if states[k] is None]
        if unknown:
            unsure += [k for k in unknown if k not in unsure]
            continue
        waste = []
        for k in own:
            for d, n in sorted(left(k).items()) if field.stats(k)['steps'] > 1 else ():
                waste.append(dict(unit=k, source=d, T=n))
                spent[d] = spent.get(d, 0) + n
        options.append(dict(onmap=onmap, internal=own, default=not options,
                            internals=[{'unit': k, 'from': states[k], 'to': _use(states[k])} for k in own],
                            payments=[dict(source=src, T=n) for src, _, n in paid], waste=waste,
                            spent_T=sum(spent.values()), wasted_T=sum(x['T'] for x in waste)))
        pay = [dict(source=src, **({'hq': hq} if hq else {})) for src, hq, _ in paid]
        methods.append(dict(base, internal=own, **({} if not pay else pay[0] if len(pay) == 1 else
                                                   dict(sources=[dict(x, amount_T=p[2]) for x, p in zip(pay, paid)]))))
    if not options:
        return None
    return dict(_notice('attack', [k for k in options[0]['internal'] if k in free], options, unsure), method=methods[0])


def auto_defense(field, d, method, n, stock=None, ledger=None):
    """守方写明付图上补给而图上一点也取不到时，改用全部守方单位各自的内部储备（12.10a，结算器只支持全体一起用）。
    图上取得到一部分的规则没有写明，仍待核，不改。没有可用的储备时也不改。"""
    import internals
    import transport_ops
    if not isinstance(method, dict) or method.get('internal') or method.get(AUTO) is False:
        return None
    stock = stock or transport_ops.Stock()
    try:
        if not _short(field, d, logistics.payment_parts(method, n), '防守补给', stock):
            return None
        view = probe(field)
        if any(free > 0 for k in d for _, free in view._onmap(k, stock.used_T).values()):
            return None
    except ValueError:
        return None
    ledger = field.s.get(internals.LEDGER_KEY) if ledger is None else ledger
    states = {k: internals.state_of(ledger, field.p.get(internals.LEDGER_KEY), k) for k in d}
    changes = [{'unit': k, 'from': x, 'to': _use(x)} for k, x in states.items() if x in ('full', 'low')]
    if None in states.values() or not changes:
        return None
    way = dict(onmap=[], internal=list(d), default=True, internals=changes, payments=[], waste=[], spent_T=0, wasted_T=0)
    return dict(_notice('defense', [x['unit'] for x in changes], [way], []), method=dict(internal=list(d)))


def _way_text(way):
    import internals
    return internals.use_text(way['internals']) + \
        ('，{} 付图上补给 {}T'.format('、'.join(way['onmap']), sum(x['T'] for x in way['payments'])) if way['onmap'] else '') + \
        ('，取得到的 {}T 图上补给照付作废（12.10h）'.format(way['wasted_T']) if way['wasted_T'] else '')


def _notice(purpose, units, options, unsure):
    """自动改用的说明，报价单、准入结论、结算记录同一份。units 是自动改用的单位，internals 只列它们的变化。"""
    way, many = options[0], len(options) > 1
    text = '写明的图上补给付不出，已自动改用内部储备（12.10a）：' + _way_text(way)
    written = [x['unit'] for x in way['internals'] if x['unit'] not in units]
    if written:
        text += '（其中 {} 是批次写明的）'.format('、'.join(written))
    if many:
        text += '。谁付图上补给、谁用内部储备有 {} 种合法分法，12.10g、12.10h 没有写明怎样选，默认批次里排在前面的先付图上补给，' \
                '默认分法待核。其余分法：'.format(len(options)) + '；或 '.join(_way_text(x) for x in options[1:5]) + \
                ('；另有 {} 种，见 options'.format(len(options) - 5) if len(options) > 5 else '')
    if unsure:
        text += '。{} 内部储备状态未知，由它们用内部储备的分法核不出，默认分法待核'.format('、'.join(unsure))
    return dict(purpose=purpose, units=units, internals=[x for x in way['internals'] if x['unit'] in units],
                spent_T=way['spent_T'], wasted_T=way['wasted_T'], options=options, needs_ruling=many or bool(unsure),
                refs=['12.10a', '12.10b', '12.10g', '12.10h'] if purpose == 'attack' else ['12.10a', '12.10b', '9.5 B'], text=text)


def notice(auto):
    return auto and {k: v for k, v in auto.items() if k != 'method'}
