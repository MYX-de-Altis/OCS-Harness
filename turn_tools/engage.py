"""交战类候选：从实盘（区域资料 + 起点存档）枚举 overrun、regular、barrage、bombing。

只生成“值得交核算”的参数单候选，合法与否一律由 vassal/check.py逐项复核；
这里不重写规则判断，只做枚举所需的最少筛选（行动方、环节、相邻/射程/航程、补给来源可达）。
- 环节取 rules/ocs43.json task_windows；不在本环节的操作记入 excluded（wrong_window）。
- 进攻补给按区域资料的本方补给堆逐个试（直接取，或经本方 HQ 投送，field.supply 判可达），每种付法一个候选。
- 资料覆盖不到的本方单位、可达范围内资料外的敌军格、格内未分类算子都记缺口：不当成“没有候选”。
- 图上补给不够而核算自动改用内部储备的候选，带 notices 写明哪些单位将动用、状态怎样变化（on_internals）。
- 未枚举的分支（hip_shoot 需观察员、naval、sweep 等空中运输类、设施射击、写明 internal 的付法）不在 OPS 里，
  调用方按 operation_not_covered 记缺口。
阵营、格号、单位全部来自 ctx、区域资料与盘面；数值取 rules/ocs43.json limits / barrage_cost。
"""
import copy
import hashlib
from pathlib import Path

from .core import RULES, read
from . import windows
from vassal import l0

OPS = ('overrun', 'regular', 'barrage', 'bombing')
REFS = {'overrun': ['ocs:8.0', 'ocs:8.1', 'ocs:12.4'], 'regular': ['ocs:9.1', 'ocs:12.4'],
        'barrage': ['ocs:10.1', 'ocs:10.1b'], 'bombing': ['ocs:14.2', 'ocs:14.7']}


def _limit(name):
    return RULES['limits'][name]['value']


def field_for(q, facts):
    """与 move_options 相同的检查点一致性要求；不一致时记缺口返回 None。"""
    from field_ops import Field
    state = facts.previous.get('field', {})
    if not q.src.get('profile') or not state:
        q.gap('missing_movement_profile', 'engage')
        return None, None
    path = Path(q.src['profile'])
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if (state.get('profile') != digest or state.get('phase') != q.clock['sop']
            or state.get('test') != (q.ctx['mode'] == 'trial') or state.get('first') != q.clock['first']):
        q.gap('stale_checkpoint', 'engage')
        return None, None
    q.refs.append('profile:' + digest)
    st = copy.deepcopy(state)
    for k in ('queue', 'summary', 'next', 'modes'):
        st.pop(k, None)
    field = Field(facts.board, read(path), st, strict=False)
    field.refresh()
    if not windows.attach(q, field, facts.previous):
        return None, None
    return field, digest


def _mapped(field, k):
    return k not in field.missing and k in field.profiles and field.loc(k) in field.tiles


def _scope(q, a, field, actor, op):
    """本方参与单位。指名的单位须在资料覆盖内；未指名时取资料里全部本方单位，覆盖外的记缺口。"""
    mine = []
    for k in sorted(set(a['entity_ids'] or [k for k, p in field.profiles.items() if p['side'] == actor])):
        if not _mapped(field, k):
            q.gap('unmapped_unit', op, k)
            continue
        if field.profiles[k]['side'] == actor:
            mine.append(k)
    if not a['entity_ids']:
        for key in field.missing:                   # 资料登记但盘面对不上的本方算子
            entry = field.p['counters'][key]
            if field.p['types'][entry['type']].get('side') == actor:
                q.gap('unmapped_unit', op, key)
    return mine


def _enemy_hexes(q, field, enemy, near, reach, op):
    """敌军所在格。资料外但在 reach 范围内的敌军格记缺口；格内有未分类算子记缺口。"""
    from field_ops import distance
    found = set()
    for k, p in sorted(field.profiles.items()):
        if p['side'] != enemy or p['kind'] not in ('ground', 'hq', 'gun') or k in field.missing:
            continue
        h = field.loc(k)
        if not h:
            continue
        if h in field.tiles:
            found.add(h)
            continue
        try:
            close = any(distance(h, x) <= reach for x in near)
        except ValueError:
            close = True
        if close:
            q.gap('unmapped_target', op, h)
    for h in sorted(found):
        if field.unknown.get(h):
            q.gap('occupation_check_required', op, h)
    return sorted(found)


def _targets(q, a, hexes, op):
    if not a['targets']:
        return hexes
    out = []
    for h in a['targets']:
        if not isinstance(h, str):
            q.gap('unmapped_target', 'targets')
        elif h in hexes:
            out.append(h)
    return sorted(set(out))


def payments(field, keys, actor):
    """[(method, account)]：本方补给堆直接取或经本方 HQ 投送，对全部 keys 都可达的付法。"""
    dumps = sorted(k for k, p in field.profiles.items()
                   if p['kind'] == 'dump' and p['side'] == actor and _mapped(field, k))
    hqs = sorted(k for k, p in field.profiles.items() if p['kind'] == 'hq' and p['side'] == actor and _mapped(field, k))
    out = []
    for d in dumps:
        for hq in [None] + hqs:
            try:
                ok = all(field.supply(k, d, hq)['reachable'] for k in keys)
            except (ValueError, KeyError):
                ok = False
            if ok:
                out.append((dict(source=d, **({'hq': hq} if hq else {})), d))
    return dumps, out


def _candidate(q, a, op, keys, target, costs, task, actor):
    key = op + '-' + l0.digest([a['item_id'], op, keys, target, task])
    return dict(id=key, item_id=a['item_id'], op=op, entity_ids=list(keys), target=target, costs=costs,
                requires=[], rule_refs=list(REFS[op]), batch=dict(tasks=[task], authority=[actor]))


def on_internals(cand, autos):
    """核算结论说图上补给不够、将自动动用内部储备（check.py 的 auto_internals）：进攻补给改列真实付出的图上 T，提示写进 notices。"""
    spent = {}
    for x in autos:
        for row in x['options'][0]['payments'] + x['options'][0]['waste']:
            spent[row['source']] = spent.get(row['source'], 0) + row['T']
    return dict(cand, notices=[x['text'] for x in autos],       # costs 第一项是进攻补给，见 _supplied
                costs=[dict(account=k, resource='SP', amount=n, unit='T') for k, n in sorted(spent.items())] + cand['costs'][1:])


def _supplied(q, a, data, field, op, keys, target, actor, base_task, attack_T):
    dumps, ways = payments(field, keys, actor)
    if not dumps:
        data['excluded'].append(dict(id='{}-{}'.format(op, target), reason='no_supply_source', evidence=['ocs:12.4']))
        return
    if not ways:
        data['excluded'].append(dict(id='{}-{}'.format(op, target), reason='supply_unreachable', evidence=['ocs:12.3', 'ocs:12.4']))
        return
    for method, account in ways:
        task = dict(base_task, supply=method)
        costs = [dict(account=account, resource='SP', amount=attack_T, unit='T')]
        if op == 'overrun':
            needy = [k for k in keys if field.stats(k)['mobility'] != 'leg'
                     and not field.stats(k)['state'].get('fueled') and k not in field.s.get('fuel', [])]
            if needy:
                task['fuel'] = dict(method)
                costs.append(dict(account=account, resource='SP', amount=_limit('unit_fuel_T') * len(needy), unit='T'))
            costs += [dict(account=k, resource='MP', amount=_limit('overrun_mp'), unit='MP') for k in keys]
        yield _candidate(q, a, op, keys, target, costs, task, actor)


def _ground(q, a, data, field, op, actor, enemy):
    from field_ops import distance
    mine = [k for k in _scope(q, a, field, actor, op) if field.profiles[k]['kind'] in ('ground', 'hq', 'gun')]
    near = [field.loc(k) for k in mine]
    fought = set(field.s.get('attacked', []))
    for h in _targets(q, a, _enemy_hexes(q, field, enemy, near, 1, op), op):
        if field.unknown.get(h):
            continue
        adj = [k for k in mine if distance(field.loc(k), h) == 1 and h in field.edges.get(field.loc(k), {})]
        able = []
        for k in adj:
            x = field.stats(k)
            if not (field.profiles[k].get('capable', True) and x['attack'] > 0):
                continue
            if op == 'regular' and k in fought:
                continue
            if op == 'overrun' and (x['dg'] or x['mp_left'] < _limit('overrun_mp')):
                continue
            able.append(k)
        if not able:
            continue
        groups = [able] if op == 'regular' else [sorted(g for g in able if field.loc(g) == s)
                                                for s in sorted({field.loc(k) for k in able})]
        for keys in groups:
            steps = sum(field.stats(k)['steps'] for k in keys)
            for c in _supplied(q, a, data, field, op, keys, h, actor, dict(op=op, units=keys, target=h),
                               steps * _limit('attack_T_per_step')):
                yield c


def _barrage(q, a, data, field, actor, enemy):
    from field_ops import distance
    guns = []
    for k in _scope(q, a, field, actor, 'barrage'):
        g = field.profiles[k]
        if g['kind'] != 'gun' or k in field.s.get('fired', []):
            continue
        if field.stats(k)['mode'] != 'combat' or not g.get('range'):
            continue
        guns.append(k)
    reach = max([field.profiles[k]['range'] for k in guns] or [0])
    hit = set(field.s.get('barraged', []))
    table = RULES['barrage_cost']
    for h in _targets(q, a, _enemy_hexes(q, field, enemy, [field.loc(k) for k in guns], reach, 'barrage'), 'barrage'):
        if h in hit or field.unknown.get(h):
            continue
        keys = [k for k in guns if 1 <= distance(field.loc(k), h) <= field.profiles[k]['range']]
        if not keys:
            continue
        fire = sum(field.profiles[k]['fire'] * (.5 if field.stats(k)['dg'] else 1) for k in keys)
        cost = table['T'][sum(fire > u for u in table['upper'])]
        for c in _supplied(q, a, data, field, 'barrage', keys, h, actor, dict(op='barrage', units=keys, target=h), cost):
            yield c


def _bombing(q, a, data, field, actor, enemy):
    from field_ops import distance
    planes = [k for k in _scope(q, a, field, actor, 'bombing') if field.profiles[k]['kind'] == 'air']
    planes = [k for k in planes if field.stats(k)['active'] and k not in field.s.get('fired', [])]
    reach = max([field.stats(k)['radius'] for k in planes] or [0])
    for h in _targets(q, a, _enemy_hexes(q, field, enemy, [field.loc(k) for k in planes], reach, 'bombing'), 'bombing'):
        if field.unknown.get(h):
            continue
        for k in planes:                            # 单机任务；多机编组由模型在候选之上组合，再交核算
            if distance(field.loc(k), h) <= field.stats(k)['radius']:
                task = dict(op='bombing', units=[k], target=h)
                yield _candidate(q, a, 'bombing', [k], h, [], task, actor)


def options(q, a, facts, data, ops):
    """从实盘枚举 ops（OPS 的子集）候选。返回生成器；资料缺失时只记缺口。"""
    field, _ = field_for(q, facts)
    if field is None:
        return
    seg = q.row()['segment']
    actor = q.ctx['actor']
    enemy = next(s for s in q.ctx['sides'] if s != actor)
    for op in ops:
        spec = RULES['task_windows'].get(op)
        if spec is None:
            q.gap('operation_not_covered', 'options', op)
            continue
        if seg not in spec['segments']:
            data['excluded'].append(dict(id=op, reason='wrong_window', evidence=['ocs:' + spec['ref']]))
            continue
        if op in ('overrun', 'regular'):
            gen = _ground(q, a, data, field, op, actor, enemy)
        elif op == 'barrage':
            gen = _barrage(q, a, data, field, actor, enemy)
        else:
            gen = _bombing(q, a, data, field, actor, enemy)
        for c in gen:
            yield c
