"""12.8e 突围的共用只读判断，供 resolve.py（结算）和 check.py（执行前核算）调用。

1. 资料范围：区域资料只覆盖一部分地图。15 格内或通路搜索边上碰到资料外的格时，“没有处于补给线的友军”
   和“没有通路”都不能判定，返回该格，由调用方按未知拒绝。区域资料以 breakout_area_complete[side]=true
   认证资料外不存在相关友军和通路时，才按资料内的结果下否定结论。
2. 运输点突围（12.8e 首回合断补段落：运输点也可以突围，每 1 点单独掷骰）：只在首回合断补时可行。
   区域资料的 types 用 kind='transport' 标出运输算子，点数取盘面的 transport_points 层。
   多点算子逐点结算（resolve_transport）：成败不一或只有部分点尝试时要拆开算子，靠动作层的 split_transport；
   现有原生动作集没有拆分动作，原生执行时多点算子仍在掷骰前拒绝。条文没写明的两处（所载 SP 去向、
   多点成功时返回骰怎么掷）由区域资料 breakout_rulings 填裁定和出处，缺则按未知拒绝。
4. 返回兑现：fulfil 把到期记录变成 move 到所选入场格；已兑现、不在暂存处、点数不符时拒绝。
3. 返回到期记录：结算器在检查点 returns 里记下成功单位与骰出的回合数；arrival_records 把它们转成
   turn_tools/scenario.py arrivals 的 returns 结构（id、kind、side、due、entity_ids、amount、unit、entry_options）。

不掷骰、不写文件。规则依据 OCS 4.3 12.8e。
"""
import json
from pathlib import Path
from native import require
from field_ops import ring, WINDOW

# 通规没写明、由玩家裁定的缺省处置（rules/ocs43.json 的 rulings.breakout）。区域资料的 breakout_rulings 优先
DEFAULTS = (json.loads((Path(__file__).resolve().parent / 'rules' / 'ocs43.json').read_text('utf-8-sig'))
            .get('rulings') or {}).get('breakout') or {}

RETURN_KIND = 'breakout_return'


def area_certified(profile, side):
    return bool((profile.get('breakout_area_complete') or {}).get(side))


def unmapped_within(fld, start, reach):
    """start 周围 reach 格内第一个资料外（但在图上）的格；全在资料内时返回 None。

    逐圈外扩只经过资料内的格：资料外的格一旦出现在某一圈就返回，所以任何距离不超过 reach 的资料外格都会被找到。
    """
    seen, ring_now = {start}, [start]
    for _ in range(reach):
        nxt = []
        for h in ring_now:
            for v in ring(h):
                if v in seen:
                    continue
                if v not in fld.tiles:
                    return v
                seen.add(v)
                nxt.append(v)
        ring_now = nxt
    return None


def open_border(fld, seen):
    """通路搜索到达的格中第一个与资料外格相邻的；通路可能从这里经资料外延伸。没有则 None。"""
    for h in sorted(seen):
        if any(v not in fld.tiles for v in ring(h)):
            return h
    return None


def is_transport(profiles, k):
    return profiles.get(k, {}).get('kind') == 'transport'


RETURN_LOAD_OPTIONS = ('loaded', 'empty')       # 突围返回的运输点：带着原有的补给返回 / 必须空载返回
LOAD_OPTIONS = ('keep', 'lost', 'unload')        # 裁定可选的机械处置：随该部分算子不动 / 作废（spend）/ 卸在原格（transfer）
RETURN_ROLL_OPTIONS = ('per_point', 'per_counter')  # 返回回合骰：每个成功的点各掷一骰 / 同一算子成功的点合掷一骰


def ruling(profile, name, options=None):
    """profile['breakout_rulings'][name] 里由裁定填入的处置。返回 (值, None) 或 (None, 缺什么)。

    12.8e 没写明的几处。先看区域资料，没有再取玩家裁定的缺省（DEFAULTS，出自 rules/ocs43.json 的 rulings.breakout）；
    两处都没有时按未知拒绝。区域资料里写了但写得不对（没出处、取值不合法）时照样拒绝，不退回缺省：
      transport_load         {'breakout': 选项, 'dead': 选项, 'source': 出处}  带载运输点突围时所载 SP 的去向
      transport_return_roll  {'value': 选项, 'source': 出处}                   多个点成功时返回回合怎么掷
      transport_return_load  {'value': 选项, 'source': 出处}                   返回的运输点能否带着原有的补给
    """
    r = (profile.get('breakout_rulings') or {}).get(name)
    if r is None:
        r = DEFAULTS.get(name)
    if not isinstance(r, dict):
        return None, '没有裁定 breakout_rulings.' + name
    if not (isinstance(r.get('source'), str) and r['source'].strip()):
        return None, '裁定 breakout_rulings.{} 没有出处 source'.format(name)
    if name == 'transport_load':
        bad = [p for p in ('breakout', 'dead') if r.get(p) not in LOAD_OPTIONS]
        if bad:
            return None, '裁定 breakout_rulings.transport_load 的 {} 须取 {}'.format('、'.join(bad), '/'.join(LOAD_OPTIONS))
        return dict(breakout=r['breakout'], dead=r['dead'], source=r['source']), None
    if r.get('value') not in (options or ()):
        return None, '裁定 breakout_rulings.{} 的 value 须取 {}'.format(name, '/'.join(options or ()))
    return r['value'], None


def attempt_of(t, k, points):
    """task.points 给出这一枚尝试突围的点数（突围自愿，可只让一部分点尝试）；没给时为全部点数。"""
    n = (t.get('points') or {}).get(k, points)
    return n


def transport_problem(fld, k, side, first, profile, attempt=None, can_split=False):
    """运输点突围的前提。返回 None 表示可以掷骰，否则返回 (code, 说明)。code 为 'rule'、'unknown' 或 'unsupported'。

    attempt 为尝试的点数（缺省为全部点数）。can_split 表示动作层能把一枚运输算子拆成几枚（Plan.split_transport）；
    现有原生动作集没有拆分动作，所以多点算子在原生执行与执行前核算里仍按 unsupported 在掷骰前拒绝。"""
    t = fld.profiles[k]
    if t['side'] != side:
        return 'rule', '{} 不属于 {}'.format(k, side)
    if fld.loc(k) not in fld.tiles:
        return 'unknown', '{} 不在区域资料覆盖的格内'.format(k)
    if not first:
        return 'rule', '{} 是运输点，只有首回合断补时才能突围（12.8e）'.format(k)
    if k not in profile.get('first_oos', []):
        return 'unknown', '{} 的首回合断补没有在区域资料 first_oos 里认证'.format(k)
    state = fld.unit(k)['state']
    points = state.get('transport_points')
    if points is None:
        return 'unknown', '{} 的运输点数在盘面上读不出'.format(k)
    n = points if attempt is None else attempt
    if not (isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= points):
        return 'rule', '{} 尝试突围的点数 {} 不在 1..{} 内'.format(k, n, points)
    if points != 1 and not can_split:
        # 每点单独掷骰；结果不一或只有部分点尝试时须把算子拆开，现有原生动作做不到，掷骰前拒绝。
        return 'unsupported', ('{} 有 {} 个运输点，逐点突围需要原生拆分算子（动作层 split_transport），'
                               '尚未支持'.format(k, points))
    if state.get('T'):
        _, miss = ruling(profile, 'transport_load')
        if miss:
            return 'unknown', '{} 装着 {}T，12.8e 没有写明所载补给随运输点突围如何处理，待核：{}'.format(k, state['T'], miss)
    if n > 1:
        _, miss = ruling(profile, 'transport_return_roll', RETURN_ROLL_OPTIONS)
        if miss:
            return 'unknown', ('{} 有 {} 个点尝试突围，12.8e 写“每点单独掷骰”突围，返回回合是每点一骰还是合掷没有写明，'
                               '待核：{}'.format(k, n, miss))
    return None


# ------------------------------------------------------------- 逐点结算 ----

def point_results(dice, first):
    """12.8e：每点一骰，5-6 成功，首回合断补 +1。返回逐点成败。"""
    return [d + int(bool(first)) >= 5 for d in dice]


def return_rolls_needed(successes, rule):
    if successes <= 0:
        return 0
    if successes == 1:
        return 1
    require(rule in RETURN_ROLL_OPTIONS, 'breakout return roll ruling unknown')
    return successes if rule == 'per_point' else 1


def return_groups(successes, rule, rolls):
    """成功的点按返回回合分组。rolls 为 [(骰值, 骰的事件号)]，个数须等于 return_rolls_needed。
    返回 [{points, turns, event}]，同一回合返回的点合成一组（一枚算子、一笔到期），事件号取该组第一骰。"""
    require(len(rolls) == return_rolls_needed(successes, rule), 'breakout return rolls do not match successes')
    if not rolls:
        return []
    if len(rolls) == 1:
        return [dict(points=successes, turns=rolls[0][0], event=rolls[0][1])]
    out = {}
    for die, event in rolls:
        g = out.setdefault(die, dict(points=0, turns=die, event=event))
        g['points'] += 1
    return [out[k] for k in sorted(out)]


def pieces(points, attempt, groups, dead):
    """结算后这枚算子拆成的几部分：留在原格（未尝试的点）、各返回组（去突围暂存处）、失败的点（去阵亡堆）。
    点数守恒；只有一部分时不需要拆分。"""
    out = []
    if points - attempt:
        out.append(dict(role='stay', points=points - attempt))
    out += [dict(g, role='breakout') for g in groups]
    if dead:
        out.append(dict(role='dead', points=dead))
    require(sum(p['points'] for p in out) == points and attempt == dead + sum(g['points'] for g in groups),
            'transport breakout points not conserved')
    return out


def resolve_transport(fld, k, t, first, box, side):
    """在结算器 fld（resolve.Resolver）上逐点结算一枚运输算子的突围。前提已由 transport_problem 核过。

    步骤：每个尝试的点掷一骰 → 成功的点按裁定掷返回回合 → 需要时用 fld.plan.split_transport 拆开算子
    → 按裁定处置所载 SP（keep 不动；lost 用 spend 作废；unload 用 transfer 卸在原格）→ 返回组移到暂存处、
    失败的点移到阵亡堆 → 每个返回组记一笔 returns（id 取该组第一枚返回骰的事件号）。"""
    uid = fld.profiles[k]['id']
    state = fld.unit(k)['state']
    points = state['transport_points']
    n = attempt_of(t, k, points)
    origin = fld.loc(k)
    dice = []
    for i in range(n):
        dice += fld.roll('breakout ' + k if n == 1 else 'breakout {} point {}'.format(k, i + 1), 1)
    ok = point_results(dice, first)
    s = sum(ok)
    rule = ruling(fld.p, 'transport_return_roll', RETURN_ROLL_OPTIONS)[0] if s > 1 else None
    rolls = []
    for i in range(return_rolls_needed(s, rule)):
        die = fld.roll('breakout return ' + k if return_rolls_needed(s, rule) == 1
                       else 'breakout return {} point {}'.format(k, i + 1), 1)[0]
        rolls.append((die, len(fld.actions)))
    parts = pieces(points, n, return_groups(s, rule, rolls), n - s)
    ids = [uid]
    if len(parts) > 1:
        split = getattr(fld.plan, 'split_transport', None)
        require(callable(split), 'unsupported transport breakout: no split_transport action to divide ' + k)
        ids = list(fld.emit('split', id=uid, sizes=[p['points'] for p in parts])['ids'])   # recorded as an action, replayable
        require(len(ids) == len(parts) and ids[0] == uid and len(set(ids)) == len(ids), 'split_transport returned bad ids')
        for i, x in enumerate(ids[1:], 2):           # 拆出来的算子沿用原算子的类型资料，只换 id
            key = '{}#{}'.format(k, i)
            fld.profiles[key] = dict(fld.profiles[k], id=x)
            fld.ids[x] = key
        fld.refresh()
        fld.note('transport split', unit=k, pieces=[dict(id=x, role=p['role'], points=p['points']) for x, p in zip(ids, parts)])
    load = ruling(fld.p, 'transport_load')[0] if state.get('T') else None
    require(load or not state.get('T'), 'unknown transport breakout: load disposition not ruled (待核)')
    disposed = []
    for x, p in zip(ids, parts):
        p['id'] = x
        p['key'] = fld.ids.get(x, k)
        T = fld.b.unit(x)['state'].get('T') or 0
        how = load[p['role']] if load and p['role'] != 'stay' else 'keep'
        if T and how == 'lost':
            fld.emit('spend', source=x, amount_T=T, side=side)
        elif T and how == 'unload':
            fld.emit('transfer', source=x, destination=origin, amount_T=T, side=side)
        if T and how != 'keep':
            disposed.append(dict(id=x, role=p['role'], T=T, disposition=how, source=load['source']))
        if p['role'] == 'breakout':
            fld.walk([p['key']], [box])
            fld.s.setdefault('returns', []).append(
                dict(unit=p['key'], origin=k, turns=p['turns'], id='breakout:{}.{}'.format(fld.prefix, p['event']),
                     side=side, entity_ids=[x], points=p['points']))
        elif p['role'] == 'dead':
            fld.walk([p['key']], [fld.p['dead'][side]])
    fld.note('transport breakout', unit=k, points=points, attempted=n, dice=dice, drm=int(bool(first)),
             succeeded=s, failed=n - s, stayed=points - n, load=disposed,
             returns=[dict(points=p['points'], turns=p['turns']) for p in parts if p['role'] == 'breakout'])
    return parts


def fulfil(record, board, box, entry, fulfilled=(), profile=None):
    """返回兑现：把一笔到期的 breakout_return 记录变成原生动作（move 到所选入场格）。不改盘面，由调用方编译执行。

    record 为 arrival_records 的一条；box 为突围暂存位置；entry 须是 record.entry_options 中的一项（含 hex）。
    已兑现（id 在 fulfilled 里）、算子不在暂存处、点数对不上时拒绝。返回的运输点仍带载时看裁定
    transport_return_load（profile 为区域资料，可不给）：loaded 放行，其余或没有裁定时按未知拒绝。"""
    require(record.get('kind') == RETURN_KIND and record.get('id'), 'not a breakout return record')
    require(record['id'] not in fulfilled, 'breakout return already fulfilled ' + record['id'])
    require(isinstance(entry, dict) and entry in record.get('entry_options', []) and entry.get('hex'),
            'entry not among the return entry options')
    for x in record['entity_ids']:
        u = board.units.get(x)
        require(u is not None, 'returning counter not on board ' + x)
        require(tuple(u['position']) == tuple(box), 'returning counter not in the breakout box ' + x)
        if record.get('unit') == 'transport_points':
            require(u['state'].get('transport_points') == record.get('amount'), 'returning transport points mismatch ' + x)
            if u['state'].get('T'):
                how, miss = ruling(profile or {}, 'transport_return_load', RETURN_LOAD_OPTIONS)
                require(how == 'loaded', 'unknown: returning transport point {} carries {}T; {} (待核)'.format(
                    x, u['state'].get('T'), miss or 'ruled to return empty'))
    return [dict(action='move', ids=list(record['entity_ids']), path=[entry['hex']])]


def reinforcement_node(windows=None):
    """返回作为增援回归：取时序表里最早的增援环节。先后手要到那一回合才定，按最早节点登记，过点未兑现仍算到期。"""
    w = windows or WINDOW
    nodes = sorted(i for i, name in w.items() if name == 'reinforcement')
    require(nodes, 'sequence of play has no reinforcement segment')
    return nodes[0]


def arrival_records(returns, side, turn, entry_options, windows=None):
    """把检查点 returns 转成 arrivals 的返回记录。turn 是突围发生的游戏回合，由调度器按当时的时点给出。

    entry_options 取区域资料或剧本给出的返回入场选项（对象数组）；没有给出时是未知，拒绝而不是当成“任意入场”。
    同一 id 只出一笔；同 id 内容不一致时拒绝。
    """
    require(isinstance(turn, int) and not isinstance(turn, bool) and turn >= 1, 'breakout turn unknown')
    require(isinstance(entry_options, list) and all(isinstance(x, dict) for x in entry_options),
            'breakout return entry options unknown')
    node = reinforcement_node(windows)
    out = {}
    for r in returns or []:
        require(r.get('side'), 'incomplete breakout return record: side unknown')
        if r['side'] != side:
            continue
        require(r.get('id') and isinstance(r.get('turns'), int) and 1 <= r['turns'] <= 6 and r.get('entity_ids'),
                'incomplete breakout return record')
        points = r.get('points')
        rec = dict(id=r['id'], kind=RETURN_KIND, side=side, due=dict(turn=turn + r['turns'], sop=node),
                   entity_ids=list(r['entity_ids']), amount=points, unit='transport_points' if points else None,
                   entry_options=[dict(x) for x in entry_options])
        if r['id'] in out:
            require(out[r['id']] == rec, 'conflicting breakout return ' + r['id'])
            continue
        out[r['id']] = rec
    return [out[k] for k in sorted(out)]
