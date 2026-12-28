"""航空整备（OCS 4.3 15.1）的基地类型与跨批限次。check.py 的 refit 核算调用这里，不掷骰、不写文件。

基地类型表（谁能整备、容量、费用、是否核敌 ZOC）是模组和剧本资料，按以下顺序取，取到即用：
  1. 核算配置 ctx['refit_bases']
  2. 规则文件或 overrides 里的 refit_bases
  3. ctx['pack'] 数据包 rules.json 的 refit_bases
  4. 缺省：只认系列规则的分级空军基地（15.1 B），识别为数据包 airbase 类别的标志（无数据包时认带 level 状态的标志）
每个条目：
  {"type": "airstrip", "match": {"name": "<正则>", "state": "<状态键>"}, "refit": true|false|null,
   "level": 固定等级或 null, "per_level": 每级架数或 null, "capacity": 固定架数或 null,
   "cost_T": 每次费用或 null, "zoc": true|false, "ref": "出处"}
refit 为 false 是明确不能整备；为 null 或缺字段表示资料未核，一律阻断并写明待核，不按缺省放行。
"""
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def pack_of(ctx):
    """ctx['pack'] 指向的数据包，经 perception.base.Pack 装载。没给返回 None。"""
    if not ctx.get('pack'):
        return None
    if str(HERE.parent) not in sys.path:
        sys.path.insert(0, str(HERE.parent))
    from perception.base import Pack
    return Pack(ctx['pack'])


def types(ctx, rules):
    """(类型表, 来源说明)。"""
    if ctx.get('refit_bases') is not None:
        return list(ctx['refit_bases']), '核算配置 refit_bases'
    if rules.get('refit_bases') is not None:
        return list(rules['refit_bases']), '规则文件 refit_bases'
    pack = pack_of(ctx)
    match = dict(state='level')
    if pack is not None:
        table = (pack.get('rules') or {}).get('refit_bases')
        if table is not None:
            return list(table), '数据包 {} rules.json refit_bases'.format(pack.id)
        cat = [c for c in pack.meta.get('categories', []) if c.get('category') == 'airbase' and c.get('name')]
        if cat:
            match = dict(name=cat[0]['name'])
    lim = rules['limits']
    return [dict(type='airbase', match=match, refit=True, per_level=lim['refit_per_level']['value'],
                 cost_T=lim['refit_cost_T']['value'], zoc=True, ref=lim['refit_per_level']['ref'])], \
        '系列规则缺省（只含分级空军基地）'


def matches(piece, spec):
    m = spec.get('match') or {}
    if not m:
        return False
    if 'name' in m and not re.search(m['name'], piece.get('name') or ''):
        return False
    if 'state' in m and m['state'] not in (piece.get('state') or {}):
        return False
    return True


def classify(board, base, table, source):
    """基地格上的基地类型。返回 (结果, 缺陷列表)。结果含 type、spec、level、capacity、cost_T。"""
    here = [u for u in board.units.values() if u['position'] == base]
    found = {}
    for u in here:
        for spec in table:
            if matches(u, spec):
                found.setdefault(spec.get('type'), (spec, []))[1].append(u)
    names = '、'.join(str(s.get('type')) for s in table) or '无'
    if not found:
        return None, ['基地格上没有资料登记的基地类型（{}：{}），不支持的类型不得整备'.format(source, names)]
    if len(found) > 1:
        return None, ['基地格上有多种基地类型（{}），无法确定按哪类整备'.format('、'.join(sorted(map(str, found))))]
    kind, (spec, pieces) = next(iter(found.items()))
    ref = spec.get('ref') or '出处未注'
    if spec.get('refit') is False:
        return None, ['{} 类基地不能整备（{}）'.format(kind, ref)]
    if spec.get('refit') is not True:
        return None, ['{} 类基地能否整备资料未核（{}），待核，不得放行'.format(kind, source)]
    out = dict(type=kind, spec=spec, ref=ref, zoc=spec.get('zoc', True))
    bad = []
    if spec.get('level') is not None:
        out['level'] = spec['level']
    else:
        lv = [u['state'].get('level') for u in pieces]
        if len(lv) != 1 or not isinstance(lv[0], int):
            return None, ['盘面上无法唯一确认该格的基地等级（{} 类，{} 枚标志）'.format(kind, len(lv))]
        out['level'] = lv[0]
    if isinstance(spec.get('capacity'), int):
        out['capacity'] = spec['capacity']
    elif isinstance(spec.get('per_level'), int):
        out['capacity'] = spec['per_level'] * out['level']
    else:
        bad.append('{} 类基地的整备容量资料未核（{}），待核'.format(kind, source))
    if isinstance(spec.get('cost_T'), int):
        out['cost_T'] = spec['cost_T']
    elif 'cost_T' in spec:
        bad.append('{} 类基地的整备费用资料未核（{}），待核'.format(kind, source))
    return out, bad


def prior(reg, board, clock, base, own_events=()):
    """本回合本阶段此前批次是否已整备同一基地（15.1 A）。返回 (缺陷列表, 已核对的账上整备数)。

    回合或基地记录不明的旧整备事件不当作没有整备：与本基地可能相同时阻断，写明待核。"""
    sop, turn = clock.get('sop'), clock.get('turn')
    rows, bare = reg.refits(sop)
    rows = [r for r in rows if r['event'] not in own_events]
    bare = [e for e in bare if e not in own_events]
    bad, unknown = [], list(bare)
    for r in rows:
        try:
            pos = board.target(r['base'])[0]
        except (ValueError, KeyError, TypeError):
            pos = None
        if r['turn'] is None or not isinstance(turn, int):
            if pos in (None, base):
                unknown.append(r['event'])
        elif r['turn'] == turn:
            if pos == base:
                bad.append('同一基地每个整备阶段只能整备一次（15.1 A）：本回合本阶段已由事件 {} 整备过 {}'
                           .format(r['event'], r['base']))
            elif pos is None:
                unknown.append(r['event'])
    if unknown:
        bad.append('执行账里本阶段节点的整备事件 {} 缺回合或基地记录，无法确认是否已整备该基地，待核'
                   .format('、'.join(sorted(set(unknown)))))
    return bad, len(rows) + len(bare)
