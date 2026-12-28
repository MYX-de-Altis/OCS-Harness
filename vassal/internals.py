"""OCS 4.3 12.10 内部储备（Internal Stocks）：状态机、战斗补给支付与补给阶段恢复。

纯计算模块：不改盘面、不掷骰、不写 VLOG。正式扣 T 与 Low/Exhausted 标志由 E 的执行链落子。
规则数值取 rules/ocs43.json 的 limits.attack_T_per_step、limits.defense_T 与 internals 节，
缺项时返回 status='unknown' 并在 gaps 里写明，不回落为默认值。

单位状态取 'full'、'low'、'exhausted'；None 表示未知（未观测、无基线），不当作 full。

对 H的统一入口：
    combat_supply(role, units, sources, rules=None, allocation=None, choice=None, actor=None) -> dict
对补给阶段：
    recovery(units, sources, rules=None, order=None, actor=None) -> dict
持久状态：
    state_of(ledger, baseline, unit) / apply(ledger, result) / clear(ledger, unit)
接到结算器（文件后半，经 Resolver 的 emit/pay/ask 落子，本身仍不掷骰）：
    provider（地面战斗）、phase_recovery（resolve.do_supply，12.10e）、follow（resolve.walk，标志随单位移动）、
    marker_actions / marker_spec（标志名与翻面方式取区域资料 internal_markers）

units   [{id, steps, re, internal, formation?}]
sources [{id, T, organic?, formation?, reachable? | reach?:{unit_id: bool|None}}]
        T 是扣除预留后的可用 T；T 或可达为 None 表示未知。organic=True 表示建制卡车上的 SP（13.2g），
        只供同 formation 的单位取用，并适用 12.10a、12.10e B 的例外。
"""
from itertools import product
import json
from pathlib import Path

RULES_PATH = Path(__file__).resolve().parent / 'rules' / 'ocs43.json'
STATES = ('full', 'low', 'exhausted')
SCHEMA = 'ocs.combat_supply/1'
RECOVERY_SCHEMA = 'ocs.internals_recovery/1'
MAX_ENUM = 10   # 自动枚举分配的最多单位数；更多时须由有权方给 allocation


def load_rules(path=RULES_PATH):
    with Path(path).open(encoding='utf-8-sig') as f:
        return json.load(f)


def _params(rules):
    """从规则表取本模块用到的数值；缺项列进 gaps。"""
    rules = load_rules() if rules is None else rules
    lim = rules.get('limits', {}) if isinstance(rules, dict) else {}
    inn = rules.get('internals', {}) if isinstance(rules, dict) else {}
    gaps = []
    p = {}
    def take(name, src, key, field='value'):
        row = src.get(key)
        if not isinstance(row, dict) or row.get(field) is None:
            gaps.append(dict(code='missing_rule', path=['rules', name, key], reason='规则表缺 ' + key))
            return None
        return row
    a = take('limits', lim, 'attack_T_per_step')
    d = take('limits', lim, 'defense_T')
    r = take('internals', inn, 'recover_low_T')
    m = take('internals', inn, 'recover_exhausted_multiplier')
    use = inn.get('use')
    if not isinstance(use, dict) or use.get('full') != 'low' or use.get('low') != 'exhausted':
        gaps.append(dict(code='missing_rule', path=['rules', 'internals', 'use'], reason='规则表缺内部储备降级顺序'))
    if a:
        p['attack_T_per_step'] = a['value']
    if d:
        if d.get('small_re') is None or d.get('small_T') is None:
            gaps.append(dict(code='missing_rule', path=['rules', 'limits', 'defense_T'], reason='缺小堆守方费用'))
        p['defense_T'] = d
    if r:
        p['recover_low_T'] = r['value']
    if m:
        p['recover_exhausted_multiplier'] = m['value']
    p['organic_exempt'] = bool(inn.get('organic_exempt', {}).get('value', False))
    p['multi_step_waste'] = bool(inn.get('multi_step_waste', {}).get('value', False))
    return p, gaps


def _check(ok, why):
    if not ok:
        raise ValueError(why)


def _validate_units(units):
    _check(isinstance(units, list) and units, 'units 须为非空数组')
    ids = [u.get('id') for u in units]
    _check(all(isinstance(i, str) and i for i in ids) and len(set(ids)) == len(ids), 'units[].id 须为不重复的非空字符串')
    for u in units:
        _check(isinstance(u.get('steps'), int) and u['steps'] > 0, 'steps 须为正整数 ' + u['id'])
        _check(isinstance(u.get('re'), (int, float)) and u['re'] >= 0, 're 须为非负数 ' + u['id'])
        _check(u.get('internal') in STATES + (None,), '未知内部储备状态 ' + str(u.get('internal')))


def _validate_sources(sources):
    _check(isinstance(sources, list), 'sources 须为数组')
    ids = [s.get('id') for s in sources]
    _check(all(isinstance(i, str) and i for i in ids) and len(set(ids)) == len(ids), 'sources[].id 须为不重复的非空字符串')
    for s in sources:
        _check(s.get('T') is None or (isinstance(s['T'], int) and s['T'] >= 0), 'T 须为非负整数或 None ' + s['id'])


def _reach(src, u):
    """该来源能否供给该单位：True / False / None（未知）。建制卡车只供同编队。"""
    if src.get('organic') and (not u.get('formation') or src.get('formation') != u.get('formation')):
        return False
    if 'reach' in src:
        return src['reach'].get(u['id'])
    return src.get('reachable')


def _result(schema, role, actor, need, rule_refs):
    return dict(schema=schema, role=role, actor=actor, status=None, eligible=None, need_T=need, costs=[], payments=[],
                spent_T=0, wasted_T=0, internals=[], supplied={}, choices=[], gaps=[], rule_refs=list(rule_refs),
                reason=None)


def _costs(payments):
    by = {}
    for p in payments:
        by[p['account']] = by.get(p['account'], 0) + p['amount']
    return [dict(account=k, resource='supply', amount=v, unit='T') for k, v in by.items() if v]


def _draw(pool, sources, u, n, purpose, payments, organic=True):
    """按 sources 顺序从该单位可达的来源扣 n T。返回 (是否付清, 是否有未知来源)。不足时不改 pool。"""
    plan, left, unknown = [], n, False
    for s in sources:
        if not organic and s.get('organic'):
            continue
        r = _reach(s, u)
        if r is None or pool[s['id']] is None:
            if r is not False:
                unknown = True
            continue
        if not r or not pool[s['id']] or not left:
            continue
        take = min(left, pool[s['id']])
        plan.append((s['id'], take))
        left -= take
    if left:
        return False, unknown
    for sid, take in plan:
        pool[sid] -= take
        payments.append(dict(account=sid, amount=take, recipient=u['id'], purpose=purpose))
    return True, unknown


def _left(pool, sources, u, organic=False):
    """该单位此刻还能取到的 T；有未知来源时返回 None。organic=False 时不计建制卡车（12.10a 例外）。"""
    total = 0
    for s in sources:
        if s.get('organic') and not organic:
            continue
        r = _reach(s, u)
        if r is False:
            continue
        if r is None or pool[s['id']] is None:
            return None
        total += pool[s['id']]
    return total


def _known(pool, sources, u, organic):
    """(已知可取得的 T, 是否另有未知来源)。"""
    total, unknown = 0, False
    for s in sources:
        if s.get('organic') and not organic:
            continue
        r = _reach(s, u)
        if r is False:
            continue
        if r is None or pool[s['id']] is None:
            unknown = True
            continue
        total += pool[s['id']]
    return total, unknown


def _finish(r):
    r['costs'] = _costs(r['payments'])
    r['spent_T'] = sum(p['amount'] for p in r['payments'])
    r['wasted_T'] = sum(p['amount'] for p in r['payments'] if p['purpose'] == 'waste')
    return r


def _attack_once(p, units, sources, alloc):
    """按一种 {unit: 'sp'|'internal'} 分配计算攻方补给。返回 ('ok'|'invalid'|'unknown', 结果片段, 原因)。"""
    pool = {s['id']: s['T'] for s in sources}
    pay, ints, gaps = [], [], []
    need = {u['id']: u['steps'] * p['attack_T_per_step'] for u in units}
    for u in units:
        if alloc[u['id']] != 'sp':
            continue
        ok, unknown = _draw(pool, sources, u, need[u['id']], 'combat', pay)
        if not ok:
            if unknown:
                gaps.append(dict(code='unknown_supply', path=['sources'], reason=u['id'] + ' 的可用在图补给不明'))
                return 'unknown', None, gaps
            return 'invalid', None, u['id'] + ' 取不到所需 {}T 在图补给'.format(need[u['id']])
    multi = []
    for u in units:
        if alloc[u['id']] != 'internal':
            continue
        st = u.get('internal')
        if st is None:
            gaps.append(dict(code='unknown_internal', path=['units', u['id'], 'internal'], reason=u['id'] + ' 内部储备状态未知'))
            return 'unknown', None, gaps
        if st == 'exhausted':
            return 'invalid', None, u['id'] + ' 内部储备已 Exhausted，无常规补给时不能进攻（12.10c）'
        left = _left(pool, sources, u)
        if left is None:
            gaps.append(dict(code='unknown_supply', path=['sources'],
                             reason=u['id'] + ' 是否还能取得在图补给不明，无法判定可否动用内部储备（12.10a）'))
            return 'unknown', None, gaps
        if left >= need[u['id']]:
            return 'invalid', None, u['id'] + ' 仍能取得 {}T 在图补给，不得动用内部储备（12.10a）'.format(left)
        ints.append(dict(unit=u['id'], **{'from': st, 'to': 'low' if st == 'full' else 'exhausted'}))
        if u['steps'] > 1:
            multi.append(u)
    if multi and p['multi_step_waste']:
        # 12.10h：多步单位因在图补给不足而用内部储备时，可得的在图补给仍须花掉（浪费）。
        for u in multi:
            left = _left(pool, sources, u)
            if left:
                _draw(pool, sources, u, left, 'waste', pay, organic=False)
    return 'ok', dict(payments=pay, internals=ints), None


def combat_supply(role, units, sources, rules=None, allocation=None, choice=None, actor=None):
    """一次战斗中攻方或守方的战斗补给（12.4、9.5、12.10）。只计算，不扣款。

    role        'attack' 或 'defend'
    allocation  仅攻方：{unit_id: 'sp'|'internal'}；None 时自动求唯一合法分配，多于一种则返回 pending
    choice      仅守方：'supply' | 'internals' | 'withhold'；None 时若有多于一种合法做法返回 pending
    actor       有权作选择的一方（阵营字符串），只回填到 choices[].actor，本函数不替其选择

    返回统一支付结果（schema ocs.combat_supply/1）：
      status    paid（全部有补给）| partial（守方部分单位无补给）| unsupplied（守方无补给）|
                refused（攻方不能进攻）| pending（等有权方选择）| unknown（缺资料，不得放行）
      eligible  攻方能否进攻；守方恒为 True（守方总能以无补给状态防守）；unknown 时为 None
      costs     [{account, resource:'supply', amount, unit:'T'}]，按来源合计，含浪费
      payments  [{account, amount, recipient, purpose:'combat'|'waste'}]
      internals [{unit, from, to}]   需由 E 落 Low/Exhausted 标志并由调用方 apply 到账本
      supplied  {unit_id: True|False}   各单位是否有战斗补给（False 时由 H 按 9.5/12.8d 折算战力）
      choices   [{actor, choice, ref, options}]   status=pending 时非空
      gaps      [{code, path, reason}]  status=unknown 时非空
    """
    _check(role in ('attack', 'defend'), "role 取 'attack' 或 'defend'")
    _validate_units(units)
    _validate_sources(sources)
    p, gaps = _params(rules)
    if role == 'attack':
        refs = ['ocs:12.4', 'ocs:9.5', 'ocs:12.10a', 'ocs:12.10b', 'ocs:12.10c', 'ocs:12.10d', 'ocs:12.10g', 'ocs:12.10h']
        r = _result(SCHEMA, role, actor, None, refs)
        if gaps:
            r.update(status='unknown', gaps=gaps, reason='规则表缺项')
            return r
        r['need_T'] = sum(u['steps'] for u in units) * p['attack_T_per_step']
        return _attack(p, units, sources, allocation, r)
    refs = ['ocs:12.4', 'ocs:9.5', 'ocs:9.5b', 'ocs:12.10a', 'ocs:12.10b', 'ocs:12.10c', 'ocs:12.10d']
    r = _result(SCHEMA, role, actor, None, refs)
    if gaps:
        r.update(status='unknown', gaps=gaps, reason='规则表缺项')
        return r
    d = p['defense_T']
    r['need_T'] = d['small_T'] if sum(u['re'] for u in units) <= d['small_re'] else d['value']
    return _defend(p, units, sources, choice, r)


def _attack(p, units, sources, allocation, r):
    ids = [u['id'] for u in units]
    if allocation is not None:
        _check(isinstance(allocation, dict) and set(allocation) == set(ids)
               and all(v in ('sp', 'internal') for v in allocation.values()),
               "allocation 须为每个攻击单位给出 'sp' 或 'internal'")
        tries = [dict(allocation)]
    else:
        _check(len(units) <= MAX_ENUM, '攻击单位超过 {} 个，须由有权方给 allocation'.format(MAX_ENUM))
        tries = [dict(zip(ids, combo)) for combo in product(('sp', 'internal'), repeat=len(ids))]
    ok, unknown, reasons = [], [], []
    for alloc in tries:
        state, part, why = _attack_once(p, units, sources, alloc)
        if state == 'ok':
            ok.append((alloc, part))
        elif state == 'unknown':
            unknown.extend(why)
        elif why not in reasons:
            reasons.append(why)
    seen, unsure = set(), []
    for g in unknown:
        if g['reason'] not in seen:
            seen.add(g['reason'])
            unsure.append(g)
    # 只给出能证明合法的分配；资料不全的备选只记在 unchecked，不能据此动用内部储备。
    r['unchecked'] = [g['reason'] for g in unsure]
    if len(ok) == 1:
        alloc, part = ok[0]
        r.update(status='paid', eligible=True, payments=part['payments'], internals=part['internals'],
                 supplied={i: True for i in ids}, allocation=alloc)
        return _finish(r)
    if not ok and unsure:
        r.update(status='unknown', gaps=unsure, reason='补给或内部储备资料不全，不能判定攻方补给')
        return r
    if not ok:
        r.update(status='refused', eligible=False, supplied={i: False for i in ids},
                 reason='；'.join(reasons) or '攻方无法取得完整战斗补给（12.4）')
        return r
    r.update(status='pending', choices=[dict(actor=r['actor'], choice='internals_allocation', ref='ocs:12.10a ocs:12.10g',
                                             options=[a for a, _ in ok])],
             reason='有多种合法的在图补给/内部储备分配，须由有权方选择')
    return r


def _defend(p, units, sources, choice, r):
    _check(choice in (None, 'supply', 'internals', 'withhold'), "choice 取 'supply'、'internals' 或 'withhold'")
    ids = [u['id'] for u in units]
    need = r['need_T']
    # 守方费用按每次战斗计（12.4），整堆共用一笔，所以来源须对所有守方单位都可达。
    stack = dict(id='|'.join(ids), formation=units[0].get('formation')
                 if all(u.get('formation') == units[0].get('formation') for u in units) else None)
    def reach_all(s):
        vals = [_reach(s, u) for u in units]
        if s.get('organic') and _reach(s, stack) is False:
            return False
        if False in vals:
            return False
        return None if None in vals else True
    view = [dict(s, reach={stack['id']: reach_all(s)}) for s in sources]
    pool = {s['id']: s['T'] for s in sources}
    all_T, all_unknown = _known(pool, view, stack, True)
    plain_T, plain_unknown = _known(pool, view, stack, False)
    r['eligible'] = True                    # 守方总能以无补给状态防守（9.5 B）
    if choice == 'withhold':                # 放弃补给任何时候都合法
        r.update(status='unsupplied', choice=choice, supplied={i: False for i in ids})
        return _finish(r)
    options = ['withhold']
    can_supply = all_T >= need
    if can_supply:
        options.insert(0, 'supply')
    gaps = []
    if plain_T >= need:
        pass                                # 12.10a：能取得常规补给时不得动用内部储备
    elif plain_unknown:
        gaps.append(dict(code='unknown_supply', path=['sources'], reason='守方可用在图补给不明，不能判定能否动用内部储备（12.10a）'))
    elif plain_T > 0:
        gaps.append(dict(code='needs_ruling', path=['sources'],
                         reason='守方只有 {}T（需 {}T）常规在图补给，部分在图补给与内部储备如何混用 12.10g/h 未明，须裁定'
                         .format(plain_T, need)))
    else:
        states = [u.get('internal') for u in units]
        if None in states:
            gaps.extend(dict(code='unknown_internal', path=['units', u['id'], 'internal'], reason=u['id'] + ' 内部储备状态未知')
                        for u in units if u.get('internal') is None)
        elif any(s in ('full', 'low') for s in states):
            options.insert(1 if can_supply else 0, 'internals')   # 建制卡车的 SP 不阻止动用内部储备（12.10a 例外）
    if not can_supply and all_unknown:
        gaps.append(dict(code='unknown_supply', path=['sources'], reason='守方可用在图补给不明'))
    r['unchecked'] = [g['reason'] for g in gaps]
    if gaps and (choice is None or choice not in options):
        # 守方的可选集合不完整，不能替守方定，也不能把未证实的选项交出去
        r.update(status='unknown', gaps=gaps, reason='守方补给资料不全或规则须裁定')
        return r
    if choice is None:
        if options == ['withhold']:
            choice = 'withhold'
        else:
            r.update(status='pending', choices=[dict(actor=r['actor'], choice='defense_supply', ref='ocs:9.5b ocs:12.10a',
                                                     options=options)],
                     reason='守方可选择付补给、动用内部储备或放弃补给（9.5 B）')
            return r
    _check(choice in options, '守方此刻不能选择 ' + choice + '，可选 ' + '、'.join(options))
    r['eligible'] = True
    r['choice'] = choice
    if choice == 'withhold':
        r.update(status='unsupplied', supplied={i: False for i in ids})
        return _finish(r)
    if choice == 'supply':
        ok, _ = _draw(pool, view, stack, need, 'combat', r['payments'])
        _check(ok, 'internal: defense draw failed')
        r.update(status='paid', supplied={i: True for i in ids})
        return _finish(r)
    for u in units:
        st = u['internal']
        if st == 'exhausted':
            r['supplied'][u['id']] = False     # 12.10c：无补给防守
        else:
            r['supplied'][u['id']] = True
            r['internals'].append({'unit': u['id'], 'from': st, 'to': 'low' if st == 'full' else 'exhausted'})
    r['status'] = 'paid' if all(r['supplied'].values()) else 'partial'
    return _finish(r)


def recovery(units, sources, rules=None, order=None, actor=None):
    """补给阶段的内部储备恢复（12.10e）。只计算，不扣款。

    units 中 internal 为 'full' 的单位忽略；为 None 的单位使结果为 unknown（恢复是强制的，不能略过）。
    order 为恢复优先次序（单位 ID 数组）；补给不足且有多于一个待恢复单位而未给 order 时返回 pending。
    成本：Low→满 2T/单位（多步单位按每 RE 2T），Exhausted 为两倍；不足时按次序能升一级就升一级，
    其余可取得的 T 全部花掉（浪费，12.10e C）。建制卡车上的 SP 不受强制恢复约束（12.10e B 例外），不计入。
    返回 schema ocs.internals_recovery/1：status（done|partial|none|pending|unknown）、costs、payments、
    internals、wasted_T、remaining（各来源恢复后余量，供吃图补给使用，12.10e A 恢复优先）、choices、gaps。
    """
    _validate_units(units)
    _validate_sources(sources)
    p, gaps = _params(rules)
    r = _result(RECOVERY_SCHEMA, 'recover', actor, None, ['ocs:12.10e', 'ocs:12.10f'])
    r.pop('supplied')
    r.pop('eligible')
    if gaps:
        r.update(status='unknown', gaps=gaps, reason='规则表缺项')
        return r
    todo = [u for u in units if u.get('internal') != 'full']
    unknown = [u['id'] for u in todo if u.get('internal') is None]
    if unknown:
        r.update(status='unknown', gaps=[dict(code='unknown_internal', path=['units', i, 'internal'], reason=i + ' 内部储备状态未知')
                                         for i in unknown], reason='有单位内部储备状态未知')
        return r
    cost = {}
    for u in todo:
        base = p['recover_low_T'] * (u['re'] if u['steps'] > 1 else 1)
        if base != int(base):
            r.update(status='unknown', gaps=[dict(code='fractional_cost', path=['units', u['id'], 're'],
                                                  reason='{} 的恢复费用 {}T 不是整数 T，规则未给取整法'.format(u['id'], base))])
            return r
        cost[u['id']] = int(base)
    steps = {u['id']: 2 if u['internal'] == 'exhausted' else 1 for u in todo}
    pool = {s['id']: s['T'] for s in sources}
    for u in todo:
        if _left(pool, sources, u) is None:
            r.update(status='unknown', gaps=[dict(code='unknown_supply', path=['sources'], reason=u['id'] + ' 的可用在图补给不明')],
                     reason='恢复是强制的，可用补给不明时不能判定')
            return r
    if not todo:
        r.update(status='none', remaining=dict(pool))
        return _finish(r)
    full_need = sum(cost[i] * steps[i] for i in cost)
    total = sum(pool[s['id']] for s in sources if not s.get('organic')
                and any(_reach(s, u) for u in todo))
    if order is None:
        enough = all(_left(pool, sources, u) >= cost[u['id']] * steps[u['id']] for u in todo) and total >= full_need
        if not enough and len(todo) > 1:
            r.update(status='pending', choices=[dict(actor=actor, choice='recovery_order', ref='ocs:12.10e C',
                                                     options=[u['id'] for u in todo])],
                     reason='补给不足以全部恢复，须由有权方给恢复次序')
            return r
        order = [u['id'] for u in todo]
    _check(sorted(order) == sorted(cost), 'order 须恰好列出全部待恢复单位')
    by = {u['id']: u for u in todo}
    for i in order:
        u = by[i]
        st = u['internal']
        for _ in range(steps[i]):
            ok, _ = _draw(pool, sources, u, cost[i], 'recover', r['payments'], organic=False)
            if not ok:
                break
            st = 'full' if st == 'low' else 'low'
        if st != u['internal']:
            r['internals'].append({'unit': i, 'from': u['internal'], 'to': st})
    full = {x['unit'] for x in r['internals'] if x['to'] == 'full'}
    done = full == set(cost)
    if not done:
        # 12.10e B/C：未恢复满的单位能取得的补给全部花掉，剩下不够一级的就浪费。
        for u in todo:
            if u['id'] in full:
                continue
            left = _left(pool, sources, u)
            if left:
                _draw(pool, sources, u, left, 'waste', r['payments'], organic=False)
    r.update(status='done' if done else 'partial', remaining=dict(pool))
    return _finish(r)


# ---- 持久状态（跨阶段账本，存在 field 检查点 s['internals']） ----

def state_of(ledger, baseline, unit):
    """账本优先，其次区域资料/启动交接包给出的基线；都没有则 None（未知）。"""
    if unit in (ledger or {}):
        return ledger[unit]
    v = (baseline or {}).get(unit)
    return v if v in STATES else None


def apply(ledger, result, baseline=None):
    """把 combat_supply / recovery 结果里的 internals 变化写入账本副本。from 与当前状态不符时拒绝。"""
    _check(result.get('status') in ('paid', 'partial', 'done'), '只有已定结果可入账，当前 ' + str(result.get('status')))
    out = dict(ledger or {})
    for x in result.get('internals', []):
        now = state_of(out, baseline, x['unit'])
        _check(now == x['from'], '{} 账本状态 {} 与结果 from {} 不符'.format(x['unit'], now, x['from']))
        out[x['unit']] = x['to']
    return out


def clear(ledger, unit):
    """单位离图返回（12.8e 突围成功返回时去掉 Low 等标志）或重建后恢复满储备。"""
    out = dict(ledger or {})
    out[unit] = 'full'
    return out




LEDGER_KEY = 'internals'
LABEL = {'full': 'Full', 'low': 'Low', 'exhausted': 'Exhausted'}
PROVIDER_RESULT = 'ocs.internal_stocks.result/1'


def use_text(changes):
    """动用内部储备的后果说明。changes 为 [{unit, from, to}]。"""
    return '动用内部储备，' + '、'.join('{} 将由 {} 变为 {}'.format(x['unit'], LABEL[x['from']], LABEL[x['to']])
                                  for x in changes) + '（12.10b）'


def onmap_sources(field, need, used):
    """need 各单位取得到的图上补给，给 combat_supply 与 recovery 的 sources。used 为本次核算内已占用的 {来源: T}。
    盘面读不出时抛 ground_combat.Blind。"""
    import ground_combat
    view = ground_combat.probe(field)
    ways = {k: view._onmap(k, used) for k in need}
    return [dict(id=d, T=max(0, field.stats(d)['free_T'] - used.get(d, 0)), reach={k: d in ways[k] for k in need})
            for d in sorted({d for w in ways.values() for d in w})]


def outlook(field, keys, used=None, ledger=None, rules=None, method=None):
    """写明的来源付不出 keys 的进攻补给、又没有自动改用内部储备（ground_combat.auto_attack）时，规则后果是什么（12.4、12.10a–h）。
    只说明还能怎样改。method 是写明的付款方式，写了 auto_internal=false 的照实说明。"""
    head = '这样付不出，不能进攻（12.4）'
    if (method or {}).get('auto_internal') is False:
        head += '，写明了 auto_internal=false，没有自动改用内部储备'
    try:
        ledger = ledger if ledger is not None else field.s.get(LEDGER_KEY)
        units = [dict(id=k, steps=field.stats(k)['steps'], re=field.stats(k)['re'],
                      internal=state_of(ledger, field.p.get(LEDGER_KEY), k)) for k in keys]
        sources = onmap_sources(field, keys, used or {})
        res = combat_supply('attack', units, sources, rules)
        ways = res['choices'][0]['options'] if res['status'] == 'pending' else [res['allocation']] if res['status'] == 'paid' else []
        rows = []
        for way in ways[:4]:
            got = combat_supply('attack', units, sources, rules, allocation=way)
            if not got['internals']:
                rows.append('别处的图上补给够付，须改写付款来源')
                continue
            text = '在 supply.internal 写明 {}：{}'.format('、'.join(x['unit'] for x in got['internals']), use_text(got['internals']))
            onmap = [k for k in keys if way[k] == 'sp']
            text += '，{} 仍付图上补给{}'.format('、'.join(onmap), '' if (method or {}).get('auto_internal') is False else
                                          '（写明的来源替它们付不出，须改写）') if onmap else ''
            text += '，取得到的 {}T 图上补给照付作废（12.10h）'.format(got['wasted_T']) if got['wasted_T'] else ''
            rows.append(text)
    except ValueError as e:
        return '{}；能否改用内部储备核不出，待核：{}'.format(head, e)
    if res['status'] == 'refused':
        return '{}；{}'.format(head, res['reason'])
    if res['status'] == 'unknown':
        return '{}；能否改用内部储备待核：{}'.format(head, '；'.join(g['reason'] for g in res['gaps']))
    return '{}。可以改为：{}{}'.format(head, '；或 '.join(rows), '；另有别的分法' if len(ways) > 4 else '')


def provider(request, field):
    """ground_combat.register_internal_provider(provider) 用：fn(request, field) -> result。

    request 为 ocs.internal_stocks.request/1（side、purpose=attack|defense、units=[{unit,id,steps}]）。
    12.10a 资格与 12.10h 浪费由 ground_combat 先核；本函数只按账本做 12.10b/c 的状态转移：
      full→Low、Low→Exhausted 记 paid；Exhausted 记 refused（12.10c）；账本与基线都没有的单位记 unknown。
    paid 的转移立即写进 field.s['internals']（同一次结算若随后被拒，整份 field 状态随之作废）。
    actions：区域资料给了 internal_markers 时为放置/翻面/移除 Low、Exhausted 标志的原生动作（marker_actions，
    放置前核对盘面标志与账本一致）；没给时为空，只记账，并在 field.s['unchecked'] 写明。
    """
    _check(isinstance(request, dict) and request.get('purpose') in ('attack', 'defense'), 'bad internal stocks request')
    led = field.s.setdefault(LEDGER_KEY, {})
    base = field.p.get(LEDGER_KEY, {})
    units, markers, changes = {}, [], []
    for u in request['units']:
        k = u['unit']
        st = state_of(led, base, k)
        if st is None:
            units[k] = dict(status='unknown', reason=k + ' 内部储备状态未知：检查点账本与区域资料基线都没有记录')
        elif st == 'exhausted':
            units[k] = dict(status='refused', before=LABEL[st], reason=k + ' 已 Exhausted，内部储备已空（12.10b、12.10c）')
        else:
            new = 'low' if st == 'full' else 'exhausted'
            units[k] = dict(status='paid', before=LABEL[st], after=LABEL[new])
            changes.append({'unit': k, 'from': st, 'to': new})
    acts = []
    if changes:
        acts = _marker_actions_or_note(field, changes, request.get('side'), led, base)
    for k, v in units.items():
        if v['status'] == 'paid':
            led[k] = v['after'].lower()
            markers.append(dict(unit=k, marker=v['after'], ref='ocs:12.10'))
    return dict(schema=PROVIDER_RESULT, units=units, actions=acts, markers=markers, provider='vassal/internals.py (07.21)',
                rule_refs=['ocs:12.10b', 'ocs:12.10c', 'ocs:12.10d'])


def load(field, previous):
    """Resolver 开始时调用：同阶段沿用 field 状态里的账，新阶段从上一检查点的 internals 键接续。"""
    if LEDGER_KEY not in field.s and (previous or {}).get(LEDGER_KEY):
        field.s[LEDGER_KEY] = dict(previous[LEDGER_KEY])
    return field.s.get(LEDGER_KEY)


def carry(previous, field):
    """turn.run 用：本批结算器写出的账优先，否则沿用上一检查点的账。没有账返回 None。"""
    data = (field or {}).get(LEDGER_KEY)
    if data is None:
        data = (previous or {}).get(LEDGER_KEY)
    if data is None:
        return None
    _check(isinstance(data, dict) and all(v in STATES for v in data.values()), 'invalid internals ledger')
    return dict(data)



# 标志名与翻面方式取区域资料 internal_markers，不按某个模组写死：
#   {"low": 名, "exhausted": 名, "flip": "replace"}，或按阵营 {阵营: {...}}（有该阵营的项时优先）。
#   flip=replace：Low→Exhausted 移除 Low 标志、放置 Exhausted 标志；恢复时移除或换回。两面同名的单枚双面标志
#   （须翻原生图层）尚未实现，按缺资料处理：只记账，写进 unchecked。
MARKER_KEY = 'internal_markers'
FLIPS = ('replace',)
MARKED = ('low', 'exhausted')
COMBAT_KINDS = ('ground', 'hq', 'gun')


def _spec_row(p, side):
    raw = (p or {}).get(MARKER_KEY)
    if isinstance(raw, dict) and isinstance(raw.get(side), dict):
        return raw[side]
    return raw


def marker_names(p):
    """区域资料里登记的全部 Low/Exhausted 标志名（供 Field 把它们认作已归类标志）。"""
    raw = (p or {}).get(MARKER_KEY)
    if not isinstance(raw, dict):
        return set()
    rows = [raw] + [v for v in raw.values() if isinstance(v, dict)]
    return {r[x] for r in rows for x in MARKED if isinstance(r.get(x), str) and r[x]}


def marker_spec(p, side, slots=None):
    """返回 (spec, None) 或 (None, 缺资料原因)。spec = {low, exhausted, flip}。"""
    raw = _spec_row(p, side)
    if raw is None:
        return None, '区域资料没有 internal_markers，Low/Exhausted 标志只记在检查点 internals 账本，未落子（12.10）'
    if not isinstance(raw, dict):
        return None, 'internal_markers 格式无效，Low/Exhausted 标志未落子'
    low, exh, flip = raw.get('low'), raw.get('exhausted'), raw.get('flip')
    if not (isinstance(low, str) and low and isinstance(exh, str) and exh):
        return None, 'internal_markers 缺 {} 的 low 或 exhausted 标志名，Low/Exhausted 标志未落子'.format(side)
    if flip not in FLIPS:
        return None, 'internal_markers 的翻面方式 {} 未实现（只支持 replace），Low/Exhausted 标志未落子'.format(flip)
    if low == exh:
        return None, 'internal_markers 的 low 与 exhausted 同名，replace 方式分不清两面，Low/Exhausted 标志未落子'
    import board as _board
    for n in (low, exh):
        if not _board.markers().match(n):
            return None, 'internal_markers 的标志名 {} 不是可放置的通用标志，Low/Exhausted 标志未落子'.format(n)
        if slots is not None and n not in slots:
            return None, '模组里没有标志 {}，Low/Exhausted 标志未落子'.format(n)
    return dict(low=low, exhausted=exh, flip=flip), None


def _note_unchecked(field, text):
    rows = field.s.setdefault('unchecked', [])
    if text not in rows:
        rows.append(text)


def marker_actions(field, changes, side, ledger=None, baseline=None):
    """把内部储备状态变化 [{unit, from, to}] 译成原生标志动作。返回 (actions, None) 或 (None, 缺资料原因)。

    放置前核对：每个涉及的位置上，各级标志枚数须等于账本（检查点账优先，其次区域资料基线）在该位置该级的单位数；
    不符或该位置有状态未知的单位时抛 ValueError（盘面与账本对不上，不能落子）。
    """
    spec, why = marker_spec(field.p, side, getattr(getattr(field, 'plan', None), 'slots', None))
    if spec is None:
        return None, why
    ledger = ledger if ledger is not None else (field.s.get(LEDGER_KEY) or {})
    baseline = baseline if baseline is not None else (field.p.get(LEDGER_KEY) or {})
    pos_of = {x['unit']: field.unit(x['unit'])['position'] for x in changes}
    for pos in sorted(set(pos_of.values()), key=str):
        here = [k for k, v in field.profiles.items() if v.get('kind') in COMBAT_KINDS and v.get('side') == side
                and field.unit(k)['position'] == pos]
        states = {k: state_of(ledger, baseline, k) for k in here}
        for lvl in MARKED:
            have = sum(1 for u in field.b.units.values() if u['position'] == pos and u['name'] == spec[lvl])
            want = sum(1 for s in states.values() if s == lvl)
            unknown = [k for k, s in states.items() if s is None]
            _check(have == want and not (have and unknown),
                   '盘面 {} 标志 {} 枚与内部储备账本 {} 枚不符{}，不能落子'.format(
                       spec[lvl], have, want, '（状态未知：' + '、'.join(unknown) + '）' if unknown else ''))
    acts, used = [], set()
    for x in changes:
        pos = pos_of[x['unit']]
        if x['from'] in MARKED:
            mid = next(i for i, u in sorted(field.b.units.items())
                       if u['position'] == pos and u['name'] == spec[x['from']] and i not in used)
            used.add(mid)
            acts.append(dict(action='marker', operation='remove', id=mid, purpose='internal stocks (12.10)'))
        if x['to'] in MARKED:
            acts.append(dict(action='marker', operation='place', type=spec[x['to']], target=field.unit(x['unit'])['id'],
                             purpose='internal stocks (12.10)'))
    return acts, None


def _marker_actions_or_note(field, changes, side, ledger, baseline):
    acts, why = marker_actions(field, changes, side, ledger, baseline)
    if acts is None:
        _note_unchecked(field, why)
        return []
    return acts


# ---- 补给阶段恢复接到结算器（resolve.Resolver.do_supply 在追补给线、吃图补给之前调用） ----

RECOVERY_KEY = 'internals_recovery'
ORDER_KEY = 'recovery_order'


def phase_recovery(r, t, side):
    """12.10e：本方补给阶段第一次补给检查时，先为本方全部 Low/Exhausted 单位强制恢复（恢复优先于吃图补给，12.10e A）。

    r 为 Resolver（需要 GroundCombat._onmap、pay、ask、emit）。同一阶段只做一次，结果记在 r.s['internals_recovery'][side]。
    来源：单位可直取或经 HQ 转投的地面补给堆（与 的 12.10a 资格同口径），用扣除预留后的 free_T。
    补给不足以全部恢复且待恢复单位多于一个时，向有权方 side 要 decisions[side].recovery_order（单位键数组），不代定。
    状态未知：区域资料给了 internals 基线而仍有单位查不到状态时，整个恢复为 unknown，不扣款，
      并禁止本阶段吃图补给（不能确认恢复是否优先占用这些补给）；区域资料没有基线时只恢复账上已知的单位，其余写 unchecked。
    返回 {side, status: none|done|partial|unknown, units, unknown, internals, spent_T, wasted_T, reason?}。
    """
    done = r.s.setdefault(RECOVERY_KEY, {})
    if side in done:
        return done[side]
    base = r.p.get(LEDGER_KEY)
    led = r.s.get(LEDGER_KEY) or {}
    cands = sorted(k for k, v in r.profiles.items() if v['side'] == side and v['kind'] in COMBAT_KINDS
                   and r.loc(k) in r.tiles)
    states = {k: state_of(led, base, k) for k in cands}
    need = [k for k in cands if states[k] in MARKED]
    unknown = [k for k in cands if states[k] is None]
    rec = dict(side=side, status=None, units=need, unknown=unknown, internals=[], spent_T=0, wasted_T=0,
               rule_refs=['ocs:12.10e', 'ocs:12.10f'])
    if unknown:
        why = '{}：{}，补给阶段内部储备恢复（12.10e）未核'.format(
            '区域资料没有内部储备基线 internals，状态未知' if base is None else '内部储备状态未知', '、'.join(unknown))
        _note_unchecked(r, why)
        if base is not None:
            rec.update(status='unknown', reason=why)
            done[side] = rec
            return rec
    if not need:
        rec['status'] = 'none'
        done[side] = rec
        return rec
    ways = {k: r._onmap(k, {}) for k in need}
    dumps = sorted({d for w in ways.values() for d in w})
    sources = [dict(id=d, T=max(0, r.stats(d)['free_T']), reach={k: d in ways[k] for k in need}) for d in dumps]
    units = [dict(id=k, steps=r.stats(k)['steps'], re=r.stats(k)['re'], internal=states[k]) for k in need]
    res = recovery(units, sources, actor=side)
    if res['status'] == 'pending':
        order = r.ask(t, side, ORDER_KEY)
        if not (isinstance(order, list) and sorted(order) == sorted(need)):
            del t['_answers'][ORDER_KEY]
            r.wait(side, ORDER_KEY)
        res = recovery(units, sources, order=list(order), actor=side)
    _check(res['status'] != 'unknown', 'internal stocks recovery unknown (12.10e): ' +
           '; '.join(g['reason'] for g in res['gaps']))
    for p in res['payments']:
        k, d = p['recipient'], p['account']
        why = 'internal stocks recovery (12.10e)' if p['purpose'] == 'recover' else 'wasted on recovery (12.10e C)'
        r.pay([k], dict(source=d, hq=ways[k][d][0]), p['amount'], why)
    if res['internals']:
        acts = _marker_actions_or_note(r, res['internals'], side, led, base)
        r.s[LEDGER_KEY] = apply(led, res, base)
        for a in acts:
            r.emit(a['action'], **{x: y for x, y in a.items() if x != 'action'})
    rec.update(status=res['status'], internals=res['internals'], spent_T=res['spent_T'], wasted_T=res['wasted_T'])
    done[side] = rec
    r.note('internal stocks recovery', side=side, status=res['status'],
           units={x['unit']: '{}->{}'.format(LABEL[x['from']], LABEL[x['to']]) for x in res['internals']},
           spent_T=res['spent_T'], wasted_T=res['wasted_T'])
    return rec


def follow(r, keys, path):
    """Resolver.walk 用：Low/Exhausted 标志压在单位下面，随单位移动（区域资料给了 internal_markers 时）。

    返回须随同移动的标志 ID。终点不在区域格内（阵亡区、突围暂存区）时改为移除标志并把账记回 full
    （12.8e 返回的单位去掉 Low 等标志；阵亡单位重建后储备是满的）。盘面标志不够时抛 ValueError。
    """
    if not keys or not path:
        return []
    dest = path[-1]
    off = not (isinstance(dest, str) and dest in r.tiles)
    led = r.s.get(LEDGER_KEY) or {}
    base = r.p.get(LEDGER_KEY) or {}
    extra, used = [], set()
    for k in keys:
        v = r.profiles.get(k) or {}
        if v.get('kind') not in COMBAT_KINDS:
            continue
        st = state_of(led, base, k)
        if st not in MARKED:
            continue
        spec, _ = marker_spec(r.p, v['side'], getattr(getattr(r, 'plan', None), 'slots', None))
        if off:
            r.s[LEDGER_KEY] = led = clear(led, k)
        if spec is None:
            continue
        pos = r.unit(k)['position']
        mid = next((i for i, u in sorted(r.b.units.items())
                    if u['position'] == pos and u['name'] == spec[st] and i not in used), None)
        _check(mid is not None, '{} 账上为 {}，盘面同位置没有 {} 标志，不能移动'.format(k, LABEL[st], spec[st]))
        used.add(mid)
        if off:
            r.emit('marker', operation='remove', id=mid, purpose='internal stocks (12.10)')
        else:
            extra.append(mid)
    return extra
