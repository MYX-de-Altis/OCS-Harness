"""F 增援、补充、重建与撤回：日程换算、兑现核对、重建资格和重复防护。

只读计算，不落子、不扣 Repl、不掷骰；正式放置和移除走 E 的执行链。

calendar() / from_package()  把启动交接包 Package.reinforcements(side) 的分方日程换成
    scenario.arrivals 的 source.calendar（{complete, source_ref, entries, gaps}）。剧本的延期、取消
    以带出处的 amendments 给出。阵营、回合、格号、算子 ID、资源换算都从参数取，缺了记缺口，不猜。
check() / settle()  核对一笔兑现提交（增援、补充、突围返回、强制撤回），重复提交只兑现一次；
    只有已到期项能改变库存，预告项一律拒绝。
check_rebuild()  13.5a 重建资格，费用读本游戏的 Rebuild Table（数据包或参数），缺表返回待核。

规则依据（OCS 4.3，条文见 memory/local/rules.json.gz）：
13.5a 重建：Repl 在同一格、移动模式，距友军 HQ 2 格内，HQ 战斗模式或 DG 且朝向战斗模式，该格不在敌 ZOC；
      在图上补步还须与 Repl 同格。
13.6  增援在本方增援阶段放到入场格，玩家不能推迟（漏放须对方同意）。
13.6a 港口入场：港口不能在敌 ZOC，受当前容量限制。
13.6b 增援可放入敌 ZOC；图边入场格被敌军占据时可放最近的未阻塞图边格。
12.8e 突围成功者作为增援返回（返回记录由 G 按 scenario.arrivals 的 returns 约定给出）。
强制撤回不是通规条文，由剧本或专规规定；所列单位不在场时的替代办法属专规，须给出处，否则待核。
"""
import hashlib
import json

from .core import SOP, natural, number, require

KINDS = {'arrival': 'reinforce', 'reinforcement': 'reinforce', 'reinforce': 'reinforce',
         'withdrawal': 'withdraw', 'withdraw': 'withdraw', 'replacement': 'replacement', 'return': 'return'}
ENTERING = ('reinforce', 'replacement', 'return')
REFS = {'reinforce': ['OCS4.3:13.6'], 'replacement': ['OCS4.3:13.5', 'OCS4.3:13.6'],
        'return': ['OCS4.3:12.8e', 'OCS4.3:13.6'], 'withdraw': []}


def _digest(x):
    raw = json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf8')).hexdigest()


def _gap(gaps, code, *path):
    entry = dict(code=code, path=list(path), reason=code.replace('_', ' '))
    if entry not in gaps:
        gaps.append(entry)


def _clock(now):
    if isinstance(now, dict):
        return now['turn'], now['sop']
    return tuple(now)


def reinforcement_nodes(sop=None):
    """本局 SoP 里双方增援阶段的节点：{'first': n, 'second': m}。取 rule_topics 含 reinforcement 的行。"""
    rows = sop if sop is not None else SOP
    out = {}
    for r in rows:
        if 'reinforcement' in str(r.get('rule_topics', '')).split('|') and r.get('segment_actor') in ('first', 'second'):
            require(r['segment_actor'] not in out, 'duplicate reinforcement node')
            out[r['segment_actor']] = int(r['sop'])
    return out


def _turn(when, timeline):
    text = str(when).strip()
    if text.isdigit() and int(text) > 0:
        return int(text)
    hit = (timeline or {}).get(text)
    return hit if natural(hit) and hit > 0 else None


def _units(base, row, pieces, resources, gaps, n):
    """把一行的单位拆成 (entity_ids, {资源单位: 数量})；对不上的记缺口并返回 None。"""
    ids, amounts, ok = [], {}, True
    by_row = (pieces or {}).get(base) or {}
    for u in row['units']:
        name, count = u['name'], u.get('count', 1)
        require(natural(count) and count > 0, 'invalid unit count')
        key = name.casefold()
        if u.get('generic'):
            r = (resources or {}).get(key)
            if not r or not r.get('unit') or not number(r.get('per')) or not r['per'] or not r.get('source_ref'):
                _gap(gaps, 'unmapped_resource', 'reinforcements', n, name)
                ok = False
                continue
            amounts[r['unit']] = amounts.get(r['unit'], 0) + count * r['per']
            continue
        got = u.get('ids') or by_row.get(key, by_row.get(name))      # 行里自带原生 ID 的（到达表扩展）直接用
        if got is None:
            got = (pieces or {}).get(key)
        if not isinstance(got, list) or len(got) != count or len(set(got)) != count:
            _gap(gaps, 'unmapped_units', 'reinforcements', n, name)
            ok = False
            continue
        ids.extend(got)
    if len(set(ids)) != len(ids):
        _gap(gaps, 'duplicate_entity', 'reinforcements', n)
        ok = False
    return (ids, amounts) if ok else None


def calendar(rows, side, sides, *, source_ref, now, first=None, timeline=None, pieces=None,
             resources=None, entries=None, amendments=None, sop=None, keep_open=False):
    """分方日程 → scenario.arrivals 的 source.calendar。

    rows        Package.reinforcements(side) 的行：when、side、kind、units[{name,count,generic}]、entry、condition、source。
    now         当前时点 {turn,sop}；first 是 {回合: 先手阵营}，未知的回合只在增援节点仍在未来时给暂定节点。
    timeline    when 文字 → 回合号（日期写法由宿主按日期轨换算）；纯数字视为回合号。
    pieces      {算子名(小写): [原生 ID]} 或 {条目 ID: {算子名(小写): [原生 ID]}}，数量须与行里一致。
    resources   泛指资源 {名称(小写): {unit, per, source_ref}}，per 是每枚折合的数量（如 SP 折 T），出自数据包。
    entries     入场文字 → 入场选项数组，如 [{"hex": "A1.01", "port": true}]，出自数据包或剧本标定。
    amendments  [{target, action: delay|cancel, due, source_ref}]，剧本规定的延期或取消。
    keep_open   入场文字没有标定成格时仍保留这一项（entry_options 为空，另记一条缺口），以便先知道何时到、来什么。
    """
    require(side in sides and len(set(sides)) == 2, 'unknown side')
    require(source_ref, 'calendar needs a source_ref')
    gaps, out, nodes = [], [], reinforcement_nodes(sop)
    if set(nodes) != {'first', 'second'}:
        _gap(gaps, 'missing_reinforcement_nodes', 'sop')
        return dict(complete=False, source_ref=source_ref, entries=[], gaps=gaps)
    first = {int(k): v for k, v in (first or {}).items()}
    if isinstance(now, dict) and now.get('first'):
        require(first.get(now['turn'], now['first']) == now['first'], 'first player differs from clock')
        first[now['turn']] = now['first']
    now = _clock(now)
    for n, row in enumerate(rows):
        if row['side'] == 'public':
            _gap(gaps, 'public_row_owner_unknown', 'reinforcements', n)
            continue
        if row['side'] != side:
            continue
        base = 'rein:' + _digest([n, row])[:16]
        kind = KINDS.get(row.get('kind') or 'arrival')
        if kind is None:
            _gap(gaps, 'unknown_kind', 'reinforcements', n, row.get('kind'))
            continue
        turn = _turn(row['when'], timeline)
        if turn is None:
            _gap(gaps, 'unmapped_when', 'reinforcements', n, str(row['when']))
            continue
        lead = first.get(turn)
        if lead is not None:
            require(lead in sides, 'bad first player')
            at = nodes['first' if lead == side else 'second']
        elif (turn, min(nodes.values())) > now:
            at = min(nodes.values())          # 暂定：本回合先手未定，但最早的增援节点还没到
        else:
            _gap(gaps, 'first_player_unknown', 'first', turn)
            continue
        split = _units(base, row, pieces, resources, gaps, n)
        if split is None:
            continue
        ids, amounts = split
        options = []
        text = row.get('entry')
        if kind != 'withdraw':
            if not text:
                _gap(gaps, 'missing_entry', 'reinforcements', n)
                continue
            if text not in (entries or {}):
                if not keep_open:
                    _gap(gaps, 'unparsed_entry', 'reinforcements', n, text)
                    continue
                _gap(gaps, 'entry_hexes_unregistered', 'entries', text)
            options = [dict(o) for o in (entries or {}).get(text, [])]
            require((options or keep_open) and all(isinstance(o, dict) and o.get('hex') for o in options), 'invalid entry options')
        when = {'condition:' + base: True} if row.get('condition') else {}
        page = (row.get('source') or {}).get('page')
        ref = '{}#row{}{}'.format(source_ref, n, ' p.{}'.format(page) if page is not None else '')
        parts = [(base, ids, None, None)] if ids else []
        for unit in sorted(amounts):
            key = base if not ids and len(amounts) == 1 else '{}/{}'.format(base, unit)
            parts.append((key, [], amounts[unit], unit))
        for key, eids, amount, unit in parts:
            item = dict(id=key, kind=kind, side=side, due=dict(turn=turn, sop=at), entity_ids=eids,
                        amount=amount, unit=unit, entry_options=[dict(o) for o in options], source_ref=ref, row=n)
            if when:
                item['when'] = dict(when)
            out.append(item)
    for k, m in enumerate(amendments or []):
        if not m.get('source_ref'):
            _gap(gaps, 'unsourced_amendment', 'amendments', k)
            continue
        hit = [e for e in out if e['id'] == m['target'] or e['id'].startswith(m['target'] + '/')]
        if not hit:
            _gap(gaps, 'unknown_amendment_target', 'amendments', k)
            continue
        if m['action'] == 'cancel':
            out = [e for e in out if e not in hit]
        elif m['action'] == 'delay':
            due = m.get('due') or {}
            t, s = due.get('turn'), due.get('sop')
            if not (natural(t) and t > 0 and natural(s)) or any((t, s) <= (e['due']['turn'], e['due']['sop']) for e in hit):
                _gap(gaps, 'invalid_delay', 'amendments', k)
                continue
            for e in hit:
                e['due'] = dict(turn=t, sop=s)
                e['amended'] = m['source_ref']
        else:
            _gap(gaps, 'unknown_amendment_action', 'amendments', k)
    out.sort(key=lambda e: (e['due']['turn'], e['due']['sop'], e['id']))
    return dict(complete=not gaps, source_ref=source_ref, entries=out, gaps=gaps)


def from_package(package, side, *, now, first=None, **kw):
    """从启动交接包取本方日程。剧本写明的首回合先手并入 first；其余回合由调用方给出。"""
    start = package.start()
    lead = {}
    rule = start.get('first_player')
    if isinstance(rule, dict):
        span = (start.get('turn'), start.get('last_turn'))
        if rule.get('rest') and all(type(x) is int for x in span):
            lead.update({t: rule['rest'] for t in range(span[0], span[1] + 1)})
        lead.update({int(k): v for k, v in rule.items() if k != 'rest' and v})
        lead = {t: v for t, v in lead.items() if str(t) not in rule or rule[str(t)]}
    elif start.get('turn') and rule:
        lead[int(start['turn'])] = rule
    lead.update({int(k): v for k, v in (first or {}).items()})
    entry = package.body['data']['reinforcements']
    ref = 'startup:{}:reinforcements@{}'.format(package.ref()['id'], entry['sha256'][:12])
    return calendar(package.reinforcements(side), side, package.sides(), source_ref=ref, now=now, first=lead, **kw)


# 兑现核对 ---------------------------------------------------------------------

def _friendly_reinforcement(side, clock, sop):
    rows = sop if sop is not None else SOP
    row = rows[clock['sop']]
    require(int(row['sop']) == clock['sop'], 'invalid SoP')
    if 'reinforcement' not in str(row.get('rule_topics', '')).split('|'):
        return False
    if row.get('segment_actor') not in ('first', 'second'):
        return None
    if clock.get('first') is None:
        return None
    return (clock['first'] == side) == (row['segment_actor'] == 'first')


def _result(kind):
    return dict(eligible=None, costs=[], rule_refs=list(REFS.get(kind, [])), unchecked=[], reasons=[],
                choices=[], effects=[])


def check(item, sub, *, side, sides, clock, fulfilled=(), committed=(), known_events=(), hexes=None,
          present=None, substitutes=None, sop=None):
    """核对一笔兑现提交。item 是 scenario.arrivals 的条目（或 returns 记录），sub 是提交：
    {item_id, event_id, entity_ids, amount, unit, hex, load, instead_of, consent}。

    fulfilled  已兑现的条目 ID；committed 已提交的兑现事件 ID：两者任一命中即为重复提交。
    hexes      {格: {enemy_zoc, enemy_units, port: {capacity, used, unit}, nearest_unblocked_edge: [格]}}，宿主投影。
    present    {原生 ID: True/False}，撤回时所列单位是否在场（未知为 None）。
    substitutes {条目 ID: {ids: [...], source_ref}}，专规允许的撤回替代单位。
    known_events 已核实的事件 ID；迟到项的对方同意须在其中。
    返回 {eligible, costs, rule_refs, unchecked, reasons, choices, effects}；eligible 为 None 表示待核或待对方选择。
    """
    kind = KINDS.get(item['kind'])
    require(kind is not None, 'unknown arrival kind')
    require(sub['item_id'] == item['id'] and sub.get('event_id'), 'submission does not name this item')
    out = _result(kind)

    def deny(reason):
        out['eligible'] = False
        out['reasons'].append(reason)

    if item['id'] in set(fulfilled) or sub['event_id'] in set(committed):
        deny('already_fulfilled')
        return out
    if item['side'] != side or side not in sides:
        deny('wrong_side')
        return out
    due = item['due']['turn'], item['due']['sop']
    now = clock['turn'], clock['sop']
    if due > now:
        deny('not_due')                       # 预告不计入库存
        return out
    phase = _friendly_reinforcement(side, clock, sop)
    if phase is False:
        deny('not_friendly_reinforcement_phase')
    elif phase is None:
        out['unchecked'].append('first_player_unknown')
    want_ids, got_ids = set(item['entity_ids']), set(sub.get('entity_ids') or [])
    swaps = set(sub.get('substitute_ids') or [])
    expect = set(want_ids)
    hexes = hexes or {}
    target = None
    if kind == 'withdraw':
        swap = (substitutes or {}).get(item['id']) or {}
        absent = [e for e in sorted(want_ids) if (present or {}).get(e) is False]
        for eid in sorted(want_ids):
            if (present or {}).get(eid) is None:
                out['unchecked'].append('presence_unknown:' + eid)
        expect -= set(absent)
        if absent:
            if (swap.get('source_ref') and len(swaps) == len(absent) and swaps <= set(swap.get('ids') or [])
                    and not swaps & want_ids):
                out['rule_refs'].append(swap['source_ref'])
            else:
                out['unchecked'].extend('withdrawal_substitute_rule_required:' + e for e in absent)
        elif swaps:
            deny('quantity_mismatch')
    elif swaps:
        deny('quantity_mismatch')
    if expect != got_ids or item['amount'] != sub.get('amount') or item['unit'] != sub.get('unit'):
        deny('quantity_mismatch')
    if kind != 'withdraw':
        target = sub.get('hex')
        options = item['entry_options']
        opt = next((o for o in options if o.get('hex') == target), None)
        if not options:
            out['unchecked'].append('entry_options_missing')
        elif opt is None:
            base = next((o for o in options if o.get('edge') and o['hex'] == sub.get('instead_of')), None)
            if base is None:
                deny('entry_hex_not_listed')
            else:
                blocked = (hexes.get(base['hex']) or {}).get('enemy_units')
                near = (hexes.get(base['hex']) or {}).get('nearest_unblocked_edge')
                out['rule_refs'].append('OCS4.3:13.6b')
                if blocked is None or near is None:
                    out['unchecked'].append('edge_block_unknown:' + base['hex'])
                elif blocked is not True or target not in near:
                    deny('not_nearest_unblocked_edge')
                opt = dict(base, hex=target, port=False)
        elif opt.get('edge'):
            blocked = (hexes.get(target) or {}).get('enemy_units')
            if blocked is None:
                out['unchecked'].append('edge_block_unknown:' + target)
            elif blocked:
                deny('edge_hex_blocked')
        if opt is not None and opt.get('port'):
            info = hexes.get(target) or {}
            out['rule_refs'].append('OCS4.3:13.6a')
            if info.get('enemy_zoc') is None:
                out['unchecked'].append('enemy_zoc_unknown:' + target)
            elif info['enemy_zoc']:
                deny('port_in_enemy_zoc')
            port = info.get('port') or {}
            load = sub.get('load')
            if load is None and not item['entity_ids'] and item['amount'] is not None:
                load = dict(amount=item['amount'], unit=item['unit'])
            if (not load or not number(load.get('amount')) or not port.get('unit') or load.get('unit') != port['unit']
                    or not number(port.get('capacity')) or not number(port.get('used'))):
                out['unchecked'].append('port_capacity_unknown:' + target)
            elif port['used'] + load['amount'] > port['capacity']:
                deny('port_capacity_exceeded')
        elif opt is not None:
            out['rule_refs'].append('OCS4.3:13.6b')    # 非港口入场格可在敌 ZOC
    if out['eligible'] is not False and due[0] < now[0]:
        foe = next(s for s in sides if s != side)
        consent = sub.get('consent') or {}
        if consent.get('actor') == foe and consent.get('event_id') in set(known_events):
            out['rule_refs'].append(consent['event_id'])
        else:
            out['choices'].append(dict(actor=foe, choice='allow_late_arrival', ref='OCS4.3:13.6',
                                       options=['allow', 'refuse']))
    if out['eligible'] is not False:
        out['eligible'] = None if out['unchecked'] or out['choices'] else True
    if out['eligible']:
        out['effects'].append(dict(kind='withdraw' if kind == 'withdraw' else 'place', target=target, params=dict(
            item_id=item['id'], event_id=sub['event_id'], entity_ids=sorted(got_ids | swaps),
            amount=item['amount'], unit=item['unit'])))
    return out


def settle(items, submissions, *, fulfilled=(), committed=(), **kw):
    """按顺序核对多笔提交。每个条目最多兑现一次；只有已到期且核对通过的条目改变库存。

    返回 {accepted, rejected, pending, fulfilled, committed, stock}；stock 是这批提交带来的库存变化：
    entities.add / entities.remove 为原生 ID，resources 为 {单位: 增减量}。
    """
    by_id = {}
    for i in items:
        require(i['id'] not in by_id or by_id[i['id']] == i, 'conflicting arrival item ' + i['id'])
        by_id[i['id']] = i
    done, events = set(fulfilled), set(committed)
    out = dict(accepted=[], rejected=[], pending=[], fulfilled=[], committed=[],
               stock=dict(entities=dict(add=[], remove=[]), resources={}))
    for sub in submissions:
        item = by_id.get(sub['item_id'])
        if item is None:
            out['rejected'].append(dict(item_id=sub['item_id'], event_id=sub.get('event_id'), reasons=['unknown_item']))
            continue
        r = check(item, sub, fulfilled=done, committed=events, **kw)
        row = dict(item_id=item['id'], event_id=sub['event_id'], result=r)
        if r['eligible'] is True:
            out['accepted'].append(row)
            done.add(item['id'])
            events.add(sub['event_id'])
            out['fulfilled'].append(item['id'])
            out['committed'].append(sub['event_id'])
            leave = KINDS[item['kind']] == 'withdraw'
            out['stock']['entities']['remove' if leave else 'add'].extend(r['effects'][0]['params']['entity_ids'])
            if item['amount'] is not None:
                res = out['stock']['resources']
                res[item['unit']] = res.get(item['unit'], 0) + (-item['amount'] if leave else item['amount'])
        elif r['eligible'] is False:
            out['rejected'].append(dict(item_id=item['id'], event_id=sub['event_id'], reasons=r['reasons']))
        else:
            out['pending'].append(row)
    return out


# 重建（13.5a）-------------------------------------------------------------------

def check_rebuild(sub, *, side, clock, table, facts, sop=None):
    """13.5a 重建资格。

    sub    {unit, event_id, how: dead|step, steps, hex, repl_ids}；unit 是要重建的原生 ID。
    table  本游戏 Rebuild Table：{source_ref, rows: {类型键: {per: unit|step, cost: {Repl 种类: 数量}}}}，
           类型键由宿主按算子资料给出（facts.unit.key）。缺表或缺行返回待核。
    facts  宿主投影：unit {key, in_dead_pile, hex}；repls {ID: {kind, hex, mode}}；
           hex {enemy_zoc}；hq {distance, mode}（mode 取 combat 或 dg_toward_combat 才合格）。
    """
    out = _result('rebuild')
    out['rule_refs'] = ['OCS4.3:13.5a']

    def deny(reason):
        out['eligible'] = False
        out['reasons'].append(reason)

    phase = _friendly_reinforcement(side, clock, sop)
    if phase is False:
        deny('not_friendly_reinforcement_phase')
    elif phase is None:
        out['unchecked'].append('first_player_unknown')
    unit = facts.get('unit') or {}
    hex_ = sub['hex']
    if sub['how'] == 'dead':
        if unit.get('in_dead_pile') is None:
            out['unchecked'].append('dead_pile_unknown')
        elif not unit['in_dead_pile']:
            deny('unit_not_in_dead_pile')
    elif sub['how'] == 'step':
        if unit.get('hex') is None:
            out['unchecked'].append('unit_location_unknown')
        elif unit['hex'] != hex_:
            deny('unit_not_stacked_with_repls')
    else:
        deny('unknown_rebuild_kind')
    repls = facts.get('repls') or {}
    have = {}
    for rid in sub['repl_ids']:
        r = repls.get(rid)
        if not r or r.get('hex') is None or r.get('mode') is None or not r.get('kind'):
            out['unchecked'].append('repl_unknown:' + rid)
            continue
        if r['hex'] != hex_:
            deny('repls_not_in_one_hex')
        if r['mode'] != 'move':
            deny('repl_not_in_move_mode')
        have[r['kind']] = have.get(r['kind'], 0) + 1
    zoc = (facts.get('hex') or {}).get('enemy_zoc')
    if zoc is None:
        out['unchecked'].append('enemy_zoc_unknown:' + hex_)
    elif zoc:
        deny('rebuild_hex_in_enemy_zoc')
    hq = facts.get('hq') or {}
    if not natural(hq.get('distance')) or hq.get('mode') is None:
        out['unchecked'].append('friendly_hq_unknown')
    elif hq['distance'] > 2:
        deny('no_friendly_hq_within_2')
    elif hq['mode'] not in ('combat', 'dg_toward_combat'):
        deny('hq_not_in_combat_mode')
    row = ((table or {}).get('rows') or {}).get(unit.get('key')) if (table or {}).get('source_ref') else None
    if not (table or {}).get('source_ref'):
        out['unchecked'].append('missing_rebuild_table')
    elif row is None:
        out['unchecked'].append('rebuild_cost_unknown')
    else:
        out['rule_refs'].append(table['source_ref'])
        times = 1
        if row.get('per') == 'step':
            times = sub.get('steps')
            require(natural(times) and times > 0, 'step rebuild needs steps')
        need = {k: v * times for k, v in row['cost'].items()}
        if have != need and not any(u.startswith('repl_unknown') for u in out['unchecked']):
            deny('repl_cost_mismatch')
        out['costs'] = [dict(account=hex_, resource='Repl:' + k, amount=v, unit='repl') for k, v in sorted(need.items())]
    if out['eligible'] is not False:
        out['eligible'] = None if out['unchecked'] else True
    if out['eligible']:
        out['effects'].append(dict(kind='rebuild', target=hex_, params=dict(
            unit=sub['unit'], how=sub['how'], steps=sub.get('steps'), repl_ids=sorted(sub['repl_ids']),
            event_id=sub['event_id'])))
    return out
