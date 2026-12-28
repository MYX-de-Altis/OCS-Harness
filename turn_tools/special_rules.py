"""F 剧本特殊动作的数据包规则表：适用表、资格、费用、持续时点和分工。

规则数值与适用范围只从数据包 files.special（schema ocs-special/1）读取，本模块不内置任何剧本、阵营、格号或数值。
表结构（每条 rules[] 项）：
  id, operation, domain, rule_ref（系列规则出处）, source_ref（本表条目出处）
  scenarios      {剧本 ID: {applies: 布尔, source_ref: 剧本依据, 可覆盖 actor/segments/when/costs/duration/effects/choices}}
  all_scenarios  可选 {source_ref, applies?}：未在 scenarios 列出的剧本按此处理（applies 缺省为 true，
                 false 表示该游戏所有剧本都不适用），须给出处；不给则未列出的剧本为“待核”
  pending        可选 [{field, need}]：该项字段（costs/duration/effects/when/actor/segments/applies…）无出处待核，
                 need 写缺哪份资料哪一页；有 pending 时不给出这些字段的值，也不判资格（eligible 为 None）
  actor          "phasing"（当前节点行动方）或阵营名数组（取自数据包，不写死）
  segments       允许的 SoP segment 列表
  params         必填的请求 params 键
  when           可见事实的逐键等值条件；键、费用账号、效果目标可用 {target}、{actor}、{p.<参数名>} 模板
  costs          [{account, resource, amount, unit}]
  duration       {kind: instant|permanent|turns|until, turns, at_sop, turn, sop}
  effects        [{kind, target, params}]，回写约定见 special_apply.py
  choices        [{actor, choice, ref, options}]
domain 决定负责包：工程、设施、铁路修复、剧本专规由 F 处理；运输/补给交 G，空中/海军/射击交 H。
"""
import copy
from .core import require, natural, number, SOP

OWNERS = {'engineering': 'F', 'facility': 'F', 'rail': 'F', 'scenario': 'F',
          'transport': 'G', 'supply': 'G', 'mode': 'G',
          'air': 'H', 'naval': 'H', 'fire': 'H'}
HANDOFF = {'G': 'G:07.18-07.21 运输、模式与补给处理器', 'H': 'H:07.22-07.23 空中、海军与射击处理器'}
DURATIONS = ('instant', 'permanent', 'turns', 'until')
OVERRIDABLE = ('actor', 'segments', 'when', 'costs', 'duration', 'effects', 'choices', 'params', 'pending')
VALUE_FIELDS = ('actor', 'segments', 'when', 'costs', 'duration', 'effects', 'choices', 'params')


def owner(domain):
    """返回负责包字母；未登记的领域返回 None（不得默认为 F）。"""
    return OWNERS.get(domain)


def table(q):
    t = q.table('special')
    if not t:
        return None
    if t.get('schema') != 'ocs-special/1' or not isinstance(t.get('rules'), list) or not t.get('source_ref'):
        q.gap('invalid_special_table', 'special')
        return None
    q.refs.append(t['source_ref'])
    return t


def bind(q, rule):
    """按 ctx.scenario_id 合并剧本条目。返回 (applies, merged_rule, basis)；applies 为 None 表示待核。"""
    scenario = q.ctx['scenario_id']
    entry = (rule.get('scenarios') or {}).get(scenario)
    merged = {k: copy.deepcopy(rule.get(k)) for k in OVERRIDABLE}
    merged['id'] = rule['id']
    if entry is None:
        every = rule.get('all_scenarios')
        if isinstance(every, dict) and every.get('source_ref'):
            applies = every.get('applies', True)
            require(type(applies) is bool, 'all_scenarios.applies must be boolean')
            return applies, merged, [every['source_ref']]
        q.gap('scenario_applicability_unknown', 'special', rule['id'], 'scenarios', scenario)
        return None, merged, []
    require(type(entry.get('applies')) is bool, 'scenario entry needs applies')
    if not entry.get('source_ref'):
        # 不适用也必须有剧本依据；无依据时只能待核
        q.gap('missing_scenario_basis', 'special', rule['id'], 'scenarios', scenario)
        return None, merged, []
    for k in OVERRIDABLE:
        if k in entry:
            merged[k] = copy.deepcopy(entry[k])
    return entry['applies'], merged, [entry['source_ref']]


def held(rule):
    """该项待核的字段名列表（pending）。"""
    items = rule.get('pending') or []
    require(isinstance(items, list) and all(isinstance(p, dict) and p.get('field') and p.get('need')
                                            for p in items), 'pending needs field and need')
    return [p['field'] for p in items]


def mark(q, rule, fields):
    for f in fields:
        q.gap('special_value_pending', 'special', rule['id'], f)


def fill(value, env):
    if isinstance(value, str):
        out = value
        for k, v in env.items():
            out = out.replace('{' + k + '}', v)
        return out
    if isinstance(value, list):
        return [fill(v, env) for v in value]
    if isinstance(value, dict):
        return {fill(k, env): fill(v, env) for k, v in value.items()}
    return value


def env_for(a, actor):
    env = {}
    if isinstance(a['target'], str):
        env['target'] = a['target']
    if actor:
        env['actor'] = actor
    for k, v in a['params'].items():
        if isinstance(v, str):
            env['p.' + k] = v
    return env


def window(q, rule, row, actor):
    """返回 True/False/None：当前行动方与节点是否允许。"""
    spec = rule['actor']
    if not actor:
        q.gap('unknown_actor', 'actor')
        return None
    if spec == 'phasing':
        allowed = [actor]
    elif isinstance(spec, list) and spec:
        allowed = [s for s in spec if s in q.ctx['sides']]
        if len(allowed) != len(spec):
            q.gap('special_actor_not_in_sides', 'special', 'actor')
            return None
    else:
        q.gap('missing_special_actor', 'special', 'actor')
        return None
    if not isinstance(rule['segments'], list) or not rule['segments']:
        q.gap('missing_special_segments', 'special', 'segments')
        return None
    return (actor in allowed and actor == q.ctx['actor'] and actor == q.ctx['viewer']
            and row['segment'] in rule['segments'])


def timing(q, spec):
    """持续时点：starts 为当前节点，expires 为到期节点或 None（永久）。缺表返回 None。"""
    now = dict(turn=q.clock['turn'], sop=q.clock['sop'])
    nodes = len(q.src.get('sop', SOP))
    if not isinstance(spec, dict) or spec.get('kind') not in DURATIONS:
        q.gap('missing_duration', 'special', 'duration')
        return None
    kind = spec['kind']
    if kind == 'instant':
        return dict(kind=kind, starts=now, expires=now)
    if kind == 'permanent':
        return dict(kind=kind, starts=now, expires=None)
    if kind == 'turns':
        n = spec.get('turns')
        at = spec.get('at_sop', now['sop'])
        require(natural(n) and n > 0 and natural(at), 'invalid duration turns')
        end = dict(turn=now['turn'] + n, sop=at)
    else:
        end = dict(turn=spec.get('turn'), sop=spec.get('sop'))
        require(natural(end['turn']) and end['turn'] > 0 and natural(end['sop']), 'invalid duration until')
        if (end['turn'], end['sop']) < (now['turn'], now['sop']):
            q.gap('duration_already_expired', 'special', 'duration')
            return None
    require(end['sop'] < nodes, 'duration node outside SoP')
    return dict(kind=kind, starts=now, expires=end)


def balance(q, costs, data):
    """合计同账号费用，与 available 余额比较。返回 True/False/None。所用账号的余额缺口记入 q.gaps。"""
    totals = {}
    for c in costs:
        key = (c['account'], c['resource'], c['unit'])
        require((natural if c['unit'] == 'T' else number)(c['amount']), 'invalid cost')
        totals[key] = totals.get(key, 0) + c['amount']
    result = True
    for (account, resource, unit), amount in sorted(totals.items()):
        available = q.src.get('available', {}).get(account, {}).get(resource, {})
        valid = natural if unit == 'T' else number
        q.noted('available', account, resource)              # 余额有缺口时照算，但不算查全
        if available.get('unit') != unit or not valid(available.get('amount')):
            q.gap('missing_balance', 'available', account, resource)
            result = None
        elif available['amount'] < amount:
            return False
    return result


def evaluate(q, a, data):
    """scenario.special 的数据包路径：宿主未给实例时按选定剧本的规则表核资格。"""
    t = table(q)
    if t is None:
        q.gap('special_rule_not_unique_or_missing', 'special', a['operation'])
        return q.result(data)
    rules = [r for r in t['rules'] if r.get('operation') == a['operation']]
    if len(rules) != 1:
        q.gap('special_rule_not_unique_or_missing', 'special', a['operation'])
        return q.result(data)
    rule = rules[0]
    require(rule.get('id') and rule.get('source_ref') and rule.get('rule_ref'), 'special rule needs id and sources')
    q.refs.extend([rule['source_ref'], rule['rule_ref']])
    pkg = owner(rule.get('domain'))
    if pkg is None:
        q.gap('unknown_special_domain', 'special', rule['id'], 'domain')
        return q.result(data)
    if pkg != 'F':
        # 海空、运输由 G/H 结算，F 不给资格，避免回落到无检查的原生菜单
        q.gap('handled_by_' + pkg, 'special', rule['id'], HANDOFF[pkg])
        return q.result(data)
    applies, rule, basis = bind(q, rule)
    q.refs.extend(basis)
    hold = held(rule)
    if 'applies' in hold:
        mark(q, rule, ['applies'])
        applies = None
    if applies is None:
        return q.result(data)
    if applies is False:
        data['eligible'] = False
        return q.result(data, True)
    if hold:
        # 有字段无出处：报缺，不给资格也不给数值
        mark(q, rule, hold)
        data['pending'] = copy.deepcopy(rule['pending'])
        return q.result(data)
    missing =[k for k in (rule['params'] or []) if k not in a['params']]
    if missing:
        q.gap('missing_special_params', 'params', *missing)
        return q.result(data)
    row = q.row()
    actor = q.actor(row)
    ok = window(q, rule, row, actor)
    if ok is None:
        return q.result(data)
    if ok is False:
        data['eligible'] = False
        return q.result(data, True)
    env = env_for(a, actor)
    ok = q.conditions(fill(rule['when'] or {}, env))
    if ok is not True:
        data['eligible'] = ok
        return q.result(data, ok is not None)
    costs = fill(rule['costs'] or [], env)
    ok = balance(q, costs, data)
    if ok is not True:
        data['eligible'] = ok
        return q.result(data, ok is not None)
    span = timing(q, rule['duration'])
    if span is None:
        return q.result(data)
    effects = fill(rule['effects'] or [], env)
    for e in effects:
        e['params'] = dict(e.get('params') or {}, duration=span, rule_id=rule['id'])
    data.update(eligible=True, costs=costs, effects=effects, choices=fill(rule['choices'] or [], env))
    return q.result(data, True)


def listing(q, a):
    """scenario.specials：按选定剧本列出规则表，逐项给适用性、剧本依据、费用、持续时点、效果和负责包。"""
    data = dict(scenario_id=q.ctx['scenario_id'], rules=[])
    t = table(q)
    if t is None:
        return q.result(data)
    wanted = set(a['operations'])
    for op in sorted(wanted - {r.get('operation') for r in t['rules']}):    # 表里没有不等于没有这种规则
        q.gap('special_rule_not_unique_or_missing', 'special', op)
    row = q.row()
    actor = q.actor(row)
    for raw in sorted(t['rules'], key=lambda r: str(r.get('id'))):
        if wanted and raw.get('operation') not in wanted:
            continue
        require(raw.get('id') and raw.get('source_ref') and raw.get('rule_ref'), 'special rule needs id and sources')
        pkg = owner(raw.get('domain'))
        item = dict(id=raw['id'], operation=raw['operation'], domain=raw.get('domain'), owner=pkg,
                    handoff=HANDOFF.get(pkg), applies=None, window_open=None,
                    basis=[raw['source_ref'], raw['rule_ref']], actor=None, segments=[],
                    costs=[], duration=None, effects=[], choices=[], pending=[])
        if pkg is None:
            q.gap('unknown_special_domain', 'special', raw['id'], 'domain')
        applies, rule, basis = bind(q, raw)
        hold = held(rule)
        if 'applies' in hold:
            mark(q, rule, ['applies'])
            applies = None
        item['applies'] = applies
        item['basis'] += basis
        q.refs.extend(item['basis'])
        if applies is True:
            item['pending'] = copy.deepcopy(rule['pending'] or [])
            mark(q, rule, hold)
        if applies is True and pkg == 'F':
            # 待核字段不给值（保持空/None），其余照表给出
            give = lambda k: k not in hold
            item.update(actor=rule['actor'] if give('actor') and isinstance(rule['actor'], (str, list)) else None,
                        segments=(rule['segments'] or []) if give('segments') else [],
                        costs=(rule['costs'] or []) if give('costs') else [],
                        effects=(rule['effects'] or []) if give('effects') else [],
                        choices=(rule['choices'] or []) if give('choices') else [])
            item['duration'] = timing(q, rule['duration']) if give('duration') else None
            if give('actor') and give('segments'):
                item['window_open'] = window(q, rule, row, actor)
        data['rules'].append(item)
    return q.result(data, bool(data['rules']))


def check(t):
    """ocs-special/1 表的格式校验，返回问题列表（空表示通过）。不判断规则内容是否正确，只查结构与出处是否齐全。"""
    bad = []
    if not isinstance(t, dict) or t.get('schema') != 'ocs-special/1':
        return ['schema must be ocs-special/1']
    for k in ('version', 'source_ref'):
        if not t.get(k):
            bad.append('table needs ' + k)
    if not isinstance(t.get('rules'), list):
        return bad + ['rules must be a list']
    segments = {r['segment'] for r in SOP}
    seen_id, seen_op = set(), set()
    for r in t['rules']:
        rid = r.get('id') if isinstance(r, dict) else None
        if not rid:
            bad.append('rule without id')
            continue
        where = 'rule ' + str(rid) + ': '
        if rid in seen_id:
            bad.append(where + 'duplicate id')
        if r.get('operation') in seen_op:
            bad.append(where + 'duplicate operation')
        seen_id.add(rid)
        seen_op.add(r.get('operation'))
        for k in ('operation', 'rule_ref', 'source_ref'):
            if not r.get(k):
                bad.append(where + 'needs ' + k)
        if owner(r.get('domain')) is None:
            bad.append(where + 'unknown domain')
        items = r.get('pending') or []
        if not isinstance(items, list) or not all(
                isinstance(p, dict) and p.get('need') and p.get('field') in VALUE_FIELDS + ('applies',) for p in items):
            bad.append(where + 'pending entries need a known field and need')
            items = []
        hold = {p['field'] for p in items}
        every = r.get('all_scenarios')
        flags = []
        if every is not None:
            if not isinstance(every, dict) or not every.get('source_ref') or type(every.get('applies', True)) is not bool:
                bad.append(where + 'all_scenarios needs source_ref and boolean applies')
            else:
                flags.append(every.get('applies', True))
        for sid, e in sorted((r.get('scenarios') or {}).items()):
            if not isinstance(e, dict) or type(e.get('applies')) is not bool or not e.get('source_ref'):
                bad.append(where + 'scenario ' + sid + ' needs boolean applies and source_ref')
            else:
                flags.append(e['applies'])
                for k in e.get('pending') or []:
                    if not (isinstance(k, dict) and k.get('need') and k.get('field') in VALUE_FIELDS + ('applies',)):
                        bad.append(where + 'scenario ' + sid + ' pending entry malformed')
        if owner(r.get('domain')) != 'F' or True not in flags or 'applies' in hold:
            continue
        # F 负责且可能适用的条目：非待核字段须齐全
        if 'actor' not in hold and not (r.get('actor') == 'phasing' or (isinstance(r.get('actor'), list) and r['actor'])):
            bad.append(where + 'needs actor')
        if 'segments' not in hold:
            segs = r.get('segments')
            if not isinstance(segs, list) or not segs or not set(segs) <= segments:
                bad.append(where + 'segments must be SoP segment names')
        if 'duration' not in hold:
            d = r.get('duration')
            if not isinstance(d, dict) or d.get('kind') not in DURATIONS:
                bad.append(where + 'needs duration kind')
        if 'costs' not in hold:
            for c in r.get('costs') or []:
                if not all(c.get(k) not in (None, '') for k in ('account', 'resource', 'amount', 'unit')):
                    bad.append(where + 'cost needs account/resource/amount/unit')
        if 'effects' not in hold:
            for e in r.get('effects') or []:
                if not e.get('kind'):
                    bad.append(where + 'effect needs kind')
    return bad
