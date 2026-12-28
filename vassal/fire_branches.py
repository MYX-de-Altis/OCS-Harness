"""射击分支：炮兵对设施射击（10.0c、10.0d、10.1b）、Hip Shoot 打设施（14.7d D）、
舰炮射击（10.3、18.3a、18.3b）与对舰射击（18.2d、18.3c、18.3d、18.3g C）。

由 resolve.Resolver 调用，盘面写入仍走 Resolver 的 emit/pay/mark。规则依据 OCS 4.3：
- 10.0c 设施射击只有 Air Base 与 Port 两种目标可由炮兵或舰船打；Trainbusting 是专门的航空任务。
- 10.0d 混合目标格须先宣告一种总目标，射击点数只作用于该目标。
- 10.1b 炮兵按所用表的初始列付补给。设施表的费用行未在 rules/ocs43.json 登记，须由区域资料
  facility_cost 或规则文件 facility_table.cost 给出，缺则待核，不按零费放行。
- 10.3/18.1a 舰炮无补给费用；10.0e F 舰船不与炮兵、飞机合射；18.3a B 舰船每回合只能对地面目标射击一次；
  18.3b 舰对岸射击按射击表注降低效果，对设施不降低。
舰船的射击值、射程、受损面由区域资料的单位类型给出（kind='ship'，fire 为数值或 [完好, 受损]，range 为格数），
缺则待核。本回合已对地射击过的舰船由区域资料 naval_fired 给出（可为空表，但必须给出），结算后写回状态 naval_fired。
"""
import json
from native import require, HERE
from field_ops import distance, other

FACILITY_TARGETS = ('airbase', 'port')                         # 10.0c A、B；C 只属航空任务
AIR_FACILITY_OPS = ('trainbusting', 'airbase', 'port')
NAVAL_WINDOWS = ('air_naval', 'reaction_fire', 'exploitation_fire')   # 10.0e C、E；D 战斗阶段只许炮兵
FACILITY_COLUMNS = (2, 3, 5, 11, 21, 41, 81)                   # 与 analysis_tools.probability.facility 同列界


def rules():
    with open(str(HERE / 'rules' / 'ocs43.json'), encoding='utf-8') as f:
        return json.load(f)


def facility_kind(t):
    """返回本任务的设施目标（airbase/port/trainbusting），打作战单位时返回 None。"""
    op, fac = t['op'], t.get('facility')
    if op in AIR_FACILITY_OPS:
        require(fac in (None, op), 'conflicting facility target')
        return op
    if fac is None:
        return None
    require(op in ('barrage', 'naval', 'hip_shoot'), 'facility target only for barrage, naval, hip_shoot or facility missions')
    require(fac in FACILITY_TARGETS, 'unsupported facility target ' + str(fac) +
            ' (10.0c: trainbusting is an air mission only, 14.7d D: never as a Hip Shoot)')
    return fac


def facility_status(profile, t):
    """核对设施目标的现状资料齐全（与航空设施任务同一口径）。只读区域资料，供结算和执行前核算共用。"""
    kind = facility_kind(t)
    space = profile.get('airspace', {}).get(t['target'])
    require(space is not None, 'facility status unknown at ' + str(t['target']))
    if kind == 'port':
        require('port_hits' in space, 'port status unknown')
    else:
        require('base_marker' in space and 'level' in space, 'base marker unknown')
    return kind


def facility_target(r, t):
    return facility_status(r.p, t)


def facility_cost(fire, profile, table=None):
    """10.1b：设施表初始列的补给费用。费用行须有 8 列（与 facility_table.columns 对齐）。"""
    cost = profile.get('facility_cost')
    if cost is None:
        cost = (table if table is not None else rules()).get('facility_table', {}).get('cost')
    require(isinstance(cost, list) and len(cost) == 8,
            'facility barrage cost unknown (10.1b, Barrage vs Facility Table cost row not registered)')
    require(fire >= 1, 'insufficient fire strength')
    v = cost[sum(fire >= s for s in FACILITY_COLUMNS)]
    require(type(v) == int and v >= 0, 'facility barrage cost unknown for this column')
    return v


def ship_fire(r, k, h):
    return ship_strength(r.profiles, r.unit, r.actor, k, h)


def ship_strength(profiles, unit, actor, k, h):
    """一艘舰船对 h 的射击值。资料缺项一律待核。profiles/unit 取 Resolver 或 field_ops.Field 的同名成员。"""
    g = profiles.get(k)
    require(not (g and g.get('kind') == 'gun' and g.get('coastal')),
            'coastal artillery anti-ship fire pending ' + str(k) +
            ' (18.3g A: segment and mode limits for land-based ship fire not confirmed)')
    require(g is not None and g.get('kind') == 'ship' and g.get('side') == actor,
            'ship ineligible ' + str(k) + ' (10.0e F: naval barrage uses ships only)')
    u = unit(k)
    fire = g.get('fire')
    if isinstance(fire, list):
        require(len(fire) == 2 and 'reduced' in u['state'], 'ship damage state unknown ' + k)
        fire = fire[int(bool(u['state']['reduced']))]
    require(type(fire) in (int, float) and fire > 0, 'ship barrage strength unknown ' + k)   # 18.4 登陆艇无射击值
    rng = g.get('range')
    require(type(rng) == int and rng >= 1, 'ship range unknown ' + k)
    require(u['hex'] and 1 <= distance(u['hex'], h) <= rng, 'ship out of range ' + k)
    return fire


def naval(r, t):
    """舰炮射击声明与资格。之后进入 Resolver.do_shoot。"""
    h, keys = t['target'], t['units']
    require(isinstance(keys, list) and keys and len(set(keys)) == len(keys), 'invalid naval task')
    if t.get('ship'):
        return naval_target(r, t)
    kind = facility_target(r, t) if t.get('facility') else None
    if not kind:
        require(r.group(h, other(r.actor)), 'empty naval target')
    done = r.p.get('naval_fired')
    require(isinstance(done, list), 'naval ground-fire usage this turn unknown (18.3a B)')
    used = set(done) | set(r.s.get('naval_fired', []))
    r.reserve(h)
    fire = 0
    for k in keys:
        fire += ship_fire(r, k, h)
        require(k not in r.s['fired'], 'ship already fired this phase ' + k)
        require(k not in used, 'ship already fired at a ground target this turn ' + k + ' (18.3a B)')
    require(fire >= 1, 'no firepower')                              # 10.0 零点射击不允许
    r.s['fired'].extend(keys)
    r.s['naval_fired'] = sorted(used | set(keys))
    t['_fire'] = fire
    t['_naval'] = True
    r.note('naval barrage', target=h, facility=kind, ships=keys, strength=fire, supply_cost=0)
    return 'shoot'


def ship_to_shore(r, t, value):
    """18.3b：舰炮打作战单位时按射击表注降低效果。设施目标不经过这里。"""
    if not t.get('_naval'):
        return value
    from actions import crt
    out = crt.reduce_ship_to_shore_barrage_result(value)
    r.note('ship to shore', table=value, result=out)
    return out


# 18.3c、18.3d、18.2d、18.3g C：舰炮对舰（naval 任务给 ship=目标舰船或海岸炮）。---------------------------
# 对舰射击不计入一格一次（10.0e A 例外），但每艘舰船每阶段只能被射击一次（18.3c）；不受 18.3a B 每回合对地一次限制。
# 目标资料须在区域资料单位类型里显式给出：protection（印刷防护值；null 表示未印，按 1）、carrier、landing_craft。
# 舰船 DG 只作用于该舰（18.3d C），盘面没有逐舰 DG 标志，DG 名单由区域资料 ship_dg 给出、结算后写回状态 ship_dg。
SHIP_TARGET_KEYS = ('protection', 'carrier', 'landing_craft')


def ship_target(profiles, unit, actor, s, h):
    """对舰目标资格。返回 ('ship', 防护值) 或 ('coastal', None)。"""
    g = profiles.get(s)
    require(g is not None and g.get('side') is not None and g.get('side') != actor, 'naval target unknown ' + str(s))
    require(unit(s)['hex'] == h, 'naval target not in target hex ' + s)
    if g.get('kind') == 'gun' and g.get('coastal'):
        return 'coastal', None                                   # 18.3g C
    require(g.get('kind') == 'ship', 'not a naval target ' + s + ' (18.3c ships, 18.3g C coastal artillery)')
    for key in SHIP_TARGET_KEYS:
        require(key in g, 'ship target data unknown ' + s + ': ' + key)
    require(g['landing_craft'] is False, 'landing craft target pending ' + s + ' (18.3c D, 18.4)')
    p = 1 if g['protection'] is None else g['protection']       # 18.3c C 未印防护值按 1
    require(type(p) in (int, float) and p >= 1, 'ship protection unknown ' + s)
    require('reduced' in unit(s)['state'], 'ship damage state unknown ' + s)
    return 'ship', p


def carrier_screen(profiles, unit, actor, s, shooters):
    """18.2d：射程内有任何非航母水面舰时，水面舰炮不能打航母。资料不明的舰船按待核。"""
    if not profiles[s]['carrier']:
        return
    for j, g in profiles.items():
        if j == s or g.get('kind') != 'ship' or g.get('side') in (None, actor) or not unit(j)['hex']:
            continue
        for k in shooters:
            if distance(unit(k)['hex'], unit(j)['hex']) <= profiles[k]['range']:
                require('carrier' in g, 'carrier screen unknown: ' + j + ' carrier flag missing (18.2d)')
                require(g['carrier'], 'carrier screened by ' + j + ' (18.2d)')


def bracket_rule(profile, strength):
    """[1/2] 对舰时按 DG 还是常规 1/2 处理，规则没有写明（10.0a 注按空射、工事和观察员区分，18.3c A 只许航程移列）。
    初始列可能出 [1/2] 时须由区域资料 anti_ship_bracket_half 给出 'DG' 或 '1/2'，缺则在掷骰前待核。"""
    from actions import crt
    col = crt.barrage_column_index(strength)
    if not any(row[col] == '[1/2]' for row in crt.BARRAGE_TABLE.values()):
        return None
    rule = profile.get('anti_ship_bracket_half')
    require(rule in ('DG', '1/2'), 'anti-ship [1/2] handling unknown (18.3c); profile anti_ship_bracket_half must be DG or 1/2')
    return rule


def naval_target(r, t):
    h, keys, s = t['target'], t['units'], t['ship']
    require(not t.get('facility'), 'naval target and facility both given (10.0d)')
    kind, protection = ship_target(r.profiles, r.unit, r.actor, s, h)
    targeted = r.s.setdefault('ships_targeted', [])
    require(s not in targeted, 'ship already targeted this phase ' + s + ' (18.3c)')
    fire = 0
    for k in keys:
        fire += ship_fire(r, k, h)
        require(k not in r.s['fired'], 'ship already fired this phase ' + k)
    require(fire >= 1, 'no firepower')
    bracket = '1/2'                                              # 18.3g C 打海岸炮一律按有观察员
    if kind == 'ship':
        carrier_screen(r.profiles, r.unit, r.actor, s, keys)
        require(isinstance(r.p.get('ship_dg'), list) or 'ship_dg' in r.s, 'ship DG state unknown (18.3d C)')
        r.s.setdefault('ship_dg', list(r.p.get('ship_dg') or []))
        strength = fire / float(protection)                      # 18.3c C
        bracket = bracket_rule(r.p, strength)
    else:
        strength = fire
    r.s['fired'].extend(keys)
    targeted.append(s)
    t.update(_fire=strength, _ship_target=s, _ship_kind=kind, _bracket=bracket)
    r.note('anti-ship barrage', target=s, hex=h, kind=kind, ships=keys, fire=fire, protection=protection,
           strength=strength, supply_cost=0)
    return 'antiship'


def ship_hit(r, s):
    """18.3d A：一次命中翻到受损面，再一次击沉。返回是否击沉。"""
    if r.unit(s)['state']['reduced']:
        r.kill(s)
        if s in r.s['ship_dg']:
            r.s['ship_dg'].remove(s)
        r.note('ship sunk', unit=s)
        return True
    r.change(s, 'reduced', True)
    return False


def antiship(r, t):
    """掷骰与结果。不做任何移列（18.3c A 只有航程移列，舰炮没有）。"""
    s, strength = t['_ship_target'], t['_fire']
    r.roll('barrage', 2)
    raw = r.emit('lookup', roll=r.actions[-1]['event'], table='barrage', strength=strength, shift=0)['result']
    value = t['_bracket'] if raw == '[1/2]' else raw
    if value == '1/2':
        value = '1' if r.roll('half loss', 1)[0] >= 4 else 'DG'
    r.note('anti-ship result', target=s, strength=strength, table=raw, result=value)
    if t['_ship_kind'] == 'coastal':                             # 18.3g C：损一步即消灭，DG 不计
        if value.isdigit() and int(value) >= 1:
            r.kill(s)
            r.note('coastal artillery eliminated', unit=s)
        return None
    if value == '-':
        return None
    for _ in range(int(value) if value.isdigit() else 0):
        if ship_hit(r, s):
            return None
    dg = r.s['ship_dg']                                          # 命中同时加 DG（18.3d A），DG 结果加 DG（C）
    if s in dg:
        dg.remove(s)                                             # 第二个 DG：去标志再命中一次（18.3d C）
        r.note('second ship DG', unit=s)
        ship_hit(r, s)
    else:
        dg.append(s)
        r.note('ship DG', unit=s)
    return None


def has_ships(profile, side):
    """区域资料里该方是否有舰船，决定 resolve.clock 是否把 naval 列入候选。资料缺则 None（不列入）。"""
    if not isinstance(profile, dict) or not side or not isinstance(profile.get('counters'), dict):
        return None
    types = profile.get('types') or {}
    for e in profile['counters'].values():
        g = dict(types.get(e.get('type'), {}), **e)
        if g.get('kind') == 'ship' and g.get('side') == side:
            return True
    return False


def precheck_naval(c, fld, profile, t, where, actor, fired, hit):
    """check.py 的 naval 执行前核算。c 为 Checker（defect/did/skip）。证据不足一律否决。"""
    h, keys, s = t.get('target'), t.get('units', []), t.get('ship')
    if len(set(keys)) != len(keys) or not keys:
        c.defect(where + '：舰船名单为空或有重复')
    if not s:
        if h in hit:
            c.defect(where + '：该格本阶段已被射击过（10.0e A）')
        hit.add(h)
    for k in keys:
        if k in fired:
            c.defect('{}：{} 本阶段已射击（10.0e B、18.3a）'.format(where, k))
        fired.add(k)
    fire, bad = 0, False
    for k in keys:                                               # 10.0e F 只许舰船合射；射程、射击值、受损面
        try:
            fire += ship_strength(fld.profiles, fld.unit, actor, k, h)
        except ValueError as e:
            bad = True
            c.defect('{}：{}'.format(where, e))
    if keys and not bad and fire < 1:
        c.defect(where + '：射击值合计不足 1（10.0）')
    try:
        if s:
            if t.get('facility'):
                c.defect(where + '：ship 与 facility 只能宣告一种目标（10.0d）')
            kind, protection = ship_target(fld.profiles, fld.unit, actor, s, h)
            if s in fld.s.get('ships_targeted', []):
                c.defect('{}：{} 本阶段已被射击过（18.3c）'.format(where, s))
            if kind == 'ship':
                if not isinstance(profile.get('ship_dg'), list):
                    c.defect(where + '：区域资料没有给出舰船 DG 名单 ship_dg（18.3d C），按证据不足否决')
                if not bad:
                    carrier_screen(fld.profiles, fld.unit, actor, s, keys)
                    bracket_rule(profile, fire / float(protection))
            c.did('对舰射击 18.3c、18.3d、18.2d、18.3g C')
        else:
            if t.get('facility'):
                facility_status(profile, t)
            elif h not in fld.tiles or not fld.group(h, other(actor)):
                c.defect(where + '：目标格没有敌军')
            done = profile.get('naval_fired')
            if not isinstance(done, list):
                c.defect(where + '：区域资料没有给出本回合舰船对地射击记录 naval_fired（18.3a B），按证据不足否决')
            else:
                for k in keys:
                    if k in set(done) | set(fld.s.get('naval_fired', [])):
                        c.defect('{}：{} 本回合已对地射击过（18.3a B）'.format(where, k))
            c.did('舰炮对地 18.3a B、18.3b')
    except ValueError as e:
        c.defect('{}：{}'.format(where, e))
    c.did('舰炮资格与射程 10.0e F、18.3a；无补给费 10.3')
    c.skip(where + '：舰炮掷骰、18.3b 降效和舰船受损在结算时产生，不属于执行前核算')
