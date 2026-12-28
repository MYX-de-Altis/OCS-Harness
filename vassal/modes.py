"""OCS 4.3 第 5 节的自愿模式账：预备（5.7）与战略（5.8）的进入、释放与移动额度。

盘面只有堆叠级的标志。5.4a 允许一枚预备标志表示一堆里处于预备的那一部分，所以从盘面看不出
堆里哪几枚在预备。逐枚的模式记在本账里，并与盘面标志互相核对：
  - 账上某枚处于预备或战略，同格却没有该方的对应标志：该枚模式未知
  - 盘面有该方标志，账上同格没有登记任何一枚：同格该方单位模式未知
未知不当作战斗或移动面，也不当作预备。依赖它的移动、释放、进攻一律拒绝。

账随检查点 checkpoint.json 的 modes 键跨批次、跨阶段传递（turn.run 调 carry）。释放记录只在
释放所在的反应或进击阶段内有效（5.7b），出了该阶段即失效。单位释放后已无预备标志，不能再次释放，
直到下一个本方移动阶段重新进入预备。

资料来源（不在逻辑里写死阵营名、标志名或剧本数值）：
  - 移动额度比例取 rules/ocs43.json 的 limits（reserve_move、reserve_reaction、reserve_exploitation、
    exploit_ma、strat_ma），区域资料 mode_rules 可按专规覆盖
  - 标志名取区域资料 mode_markers：{"reserve": {阵营: 名或名列表}, "strat": {阵营: 名或名列表}}，
    列表第一项用于放置
  - 预备标志上限取区域资料 reserve_markers：{阵营: 枚数}（5.4a 由各游戏专规规定）。缺则不能放预备标志
区域资料没有 mode_markers 时不挂账（attach 返回 None），结算器保持旧行为：只认战斗、移动两面。
"""
from copy import deepcopy
import json
from pathlib import Path

from native import require
from field_ops import WINDOW

HERE = Path(__file__).resolve().parent
SCHEMA = 'ocs-modes/1'
FACES = ('combat', 'move')
MARKED = ('reserve', 'strat')
VOLUNTARY = FACES + MARKED                      # 5.3
LIMITS = ('reserve_move', 'reserve_reaction', 'reserve_exploitation', 'exploit_ma', 'strat_ma')
_RULES = {}


def rule_values(p):
    if not _RULES:
        _RULES.update(json.loads((HERE / 'rules' / 'ocs43.json').read_text('utf-8-sig'))['limits'])
    out = {k: _RULES[k]['value'] for k in LIMITS if k in _RULES}
    out.update({k: v for k, v in (p.get('mode_rules') or {}).items() if k in LIMITS})
    return out


def group(sop):
    """SoP 节点所属的阶段：反应和进击各含多个环节，其余按环节名。"""
    w = WINDOW.get(sop)
    for g in ('reaction', 'exploitation'):
        if w and w.startswith(g + '_'):
            return g
    return w


def instance(sop):
    """阶段在本玩家回合内的起始节点，用来区分不同的反应或进击阶段。"""
    g, s = group(sop), sop
    while s - 1 in WINDOW and group(s - 1) == g:
        s -= 1
    return s


class Ledger(object):
    def __init__(self, data=None):
        d = deepcopy(data) if data else {}
        require(d.get('schema', SCHEMA) == SCHEMA, 'unknown modes ledger schema')
        self.sop = d.get('sop')
        self.units = d.get('units', {})          # 原生 ID → {mode, orient, side, since}
        self.released = d.get('released', {})    # 原生 ID → {side, sop, instance, group, orient}
        self.log = d.get('log', [])
        # 本步内尚未与盘面标志同步的变动：pending（units 项内）表示标志待放或随堆移动中，
        # leaving 记刚离开预备或战略的单位原所在格，标志待移除。sync_markers 后清空。
        self.leaving = {}

    def dump(self):
        units = {k: {x: y for x, y in v.items() if x != 'pending'} for k, v in self.units.items()}
        return dict(schema=SCHEMA, sop=self.sop, units=units, released=deepcopy(self.released),
                    log=deepcopy(self.log))

    def observe(self, sop):
        """推进到 sop。出了释放所在阶段（或回合轮转）的释放记录失效。"""
        require(sop in WINDOW, 'unknown SoP node')
        wrapped = self.sop is not None and sop < self.sop
        for uid, r in list(self.released.items()):
            if wrapped or instance(sop) != r['instance'] or sop < r['sop']:
                del self.released[uid]
        self.sop = sop

    def enter(self, uid, mode, orient, side, sop):
        require(mode in MARKED and orient in FACES, 'invalid ledger mode')
        self.units[uid] = dict(mode=mode, orient=orient, side=side, since=sop, pending=True)
        self.log.append(dict(op='enter', unit=uid, mode=mode, orient=orient, sop=sop))

    def leave(self, uid, sop, why, hex=None):
        if self.units.pop(uid, None):
            self.log.append(dict(op='leave', unit=uid, sop=sop, why=why))
            if hex:
                self.leaving[uid] = hex

    def lift(self, uids):
        """随堆移动：标志在移动结束后再与盘面同步（5.4a）。"""
        for uid in uids:
            if uid in self.units:
                self.units[uid]['pending'] = True

    def release(self, uid, side, sop, hex=None):
        e = self.units.pop(uid)
        require(e['mode'] == 'reserve', 'only Reserve Mode units are released')
        if hex:
            self.leaving[uid] = hex
        self.released[uid] = dict(side=side, sop=sop, instance=instance(sop), group=group(sop), orient=e['orient'])
        self.log.append(dict(op='release', unit=uid, sop=sop))

    def is_released(self, uid, sop):
        r = self.released.get(uid)
        return bool(r and r['instance'] == instance(sop) and sop >= r['sop'])


def carry(previous, field, sop):
    """turn.run 用：本批结算器写出的账优先，否则沿用上一检查点的账，再推进到本批结束的节点。"""
    data = (field or {}).pop('modes', None) or (previous or {}).get('modes')
    if not data:
        return None
    led = Ledger(data)
    led.observe(sop)
    return led.dump()


def sop_of(fld):
    """账按哪个 SoP 节点读。核算器可用调度器时点（mode_sop），结算器用盘面节点。"""
    s = getattr(fld, 'mode_sop', None)
    return fld.phase if s is None else s


def attach(fld, data=None, sop=None):
    """给 Field 挂上模式账。区域资料没有 mode_markers 时不挂（旧行为）。"""
    fld.mode_sop = sop
    if not fld.p.get('mode_markers'):
        fld.modes = None
        return None
    fld.modes = Ledger(data)
    fld.modes.observe(sop_of(fld))
    return fld.modes


def names(p, mode, side):
    v = (p.get('mode_markers') or {}).get(mode, {}).get(side)
    return [v] if isinstance(v, str) else list(v or [])


def marks(fld, h, mode, side):
    ns = names(fld.p, mode, side)
    return [i for i in fld.index.get(h, []) if fld.b.unit(i)['name'] in ns] if h else []


def _ledger_here(fld, h, mode, side):
    return [uid for uid, v in fld.modes.units.items()
            if v['mode'] == mode and v['side'] == side and uid in fld.b.units and fld.b.units[uid]['hex'] == h]


def status(fld, k):
    """单位当前所处模式。known=False 时 why 给出原因。"""
    t = fld.profiles[k]
    u = fld.unit(k)
    h, side, face = u['hex'], t['side'], u['state'].get('mode', 'combat')
    out = dict(unit=k, side=side, hex=h, face=face, mode=face, known=True, released=False, exploit=False, why=None)
    led = getattr(fld, 'modes', None)
    if led is None:
        return out
    uid = u['id']
    out['released'] = led.is_released(uid, sop_of(fld))
    e = led.units.get(uid)
    if not h or h not in fld.tiles:
        return dict(out, mode=e['mode'] if e else face, known=False, why='{} 不在区域资料覆盖的格内，标志无法核对'.format(k))
    missing = [m for m in MARKED if not names(fld.p, m, side)]
    if missing:
        return dict(out, known=False, why='区域资料 mode_markers 没给 {} 的 {} 标志名'.format(side, '、'.join(missing)))
    if fld.markers(h, 'DG ' + side):
        return dict(out, mode='dg')                       # 5.10 非自愿模式取代原模式
    if e:
        if e.get('pending') or marks(fld, h, e['mode'], side):
            return dict(out, mode=e['mode'], face=e['orient'])
        return dict(out, known=False, why='账上 {} 处于 {}，盘面 {} 没有对应标志'.format(k, e['mode'], h))
    for m in MARKED:
        if marks(fld, h, m, side) and not _ledger_here(fld, h, m, side) and h not in led.leaving.values():
            return dict(out, known=False, why='盘面 {} 有 {} 的 {} 标志，账上同格没有登记单位，看不出是哪几枚（5.4a）'
                        .format(h, side, m))
    out['exploit'] = bool(fld.markers(h, 'Exploit') or fld.markers(h, 'Small Exploit'))
    return out


def factor(fld, st):
    """当前环节可用的 MA 比例，None 表示未知。"""
    if not st['known']:
        return None
    r = rule_values(fld.p)
    g, m = group(sop_of(fld)), st['mode']
    if g == 'movement':
        return r.get('reserve_move') if m == 'reserve' else r.get('strat_ma') if m == 'strat' else 1
    if g == 'reaction':                                   # 7.0a 只有已释放的预备能动
        return r.get('reserve_reaction') if st['released'] else 0
    if g == 'exploitation':                               # 11.0a、11.0b
        return r.get('reserve_exploitation') if st['released'] else r.get('exploit_ma') if st['exploit'] else 0
    return 1


def apply(fld, k, row):
    """Field.stats 在挂账时调用：按模式修正 MA、剩余 MP、战力、AR 和 ZOC。"""
    st = status(fld, k)
    f = factor(fld, st)
    row.update(vmode=st['mode'], mode_known=st['known'], released=st['released'], mode_why=st['why'])
    if f is None:
        row.update(ma=0, mp_left=0, mode_known=False, mode_why=st['why'] or '区域资料或 rules/ocs43.json 缺移动额度比例')
    else:
        row['ma'] = row['ma'] * f
        row['mp_left'] = 0 if k in fld.s['spent'] else row['ma'] - fld.s['mp'].get(k, 0)
    if st['mode'] in MARKED:
        row['zoc'] = False                                # 4.5 只有战斗模式有 ZOC
    if st['mode'] == 'reserve':
        row['defense'] /= 2                               # 5.7 预备受攻时以半数战力防御
    if st['mode'] == 'strat':
        row.update(attack=0, defense=0, ar=0)             # 5.8
        if row.get('throw') is not None:
            row['throw'] = 0                              # 5.8b 战略模式的 HQ 不能转投
    return row


# ---- 规则前提。返回原因列表，空表示通过。结算器 require，核算器记为缺陷 ----

def entry_reasons(fld, k, mode, orient=None):
    """5.4 自愿换模式（时机由调用方核）。返回 (换后朝向, 原因)。"""
    t = fld.profiles[k]
    u = fld.unit(k)
    side, h = t['side'], u['hex']
    cur = u['state'].get('mode', 'combat')
    why = []
    if mode not in VOLUNTARY:
        return cur, ['{} 不是可自愿选择的模式（5.3）'.format(mode)]
    if t['kind'] not in ('ground', 'hq', 'gun'):
        why.append('{} 不受模式影响（5.1）'.format(k))
    led = getattr(fld, 'modes', None)
    st = status(fld, k)
    if mode in MARKED and led is None:
        return cur, ['区域资料没有 mode_markers，预备和战略模式无法记账与核对标志']
    if not st['known']:
        why.append(st['why'])
    elif st['mode'] == 'dg' and mode in MARKED:
        why.append('{} 处于 DG，不能自愿换模式，只能换朝向（5.4）'.format(k))
    if mode in FACES:
        if orient not in (None, mode):
            why.append('战斗或移动模式的朝向就是模式本身')
        face = mode
    elif mode == 'reserve':
        face = orient or cur
        if face not in FACES:
            why.append('预备模式的朝向只能是战斗面或移动面（5.7a）')
        if t.get('transport') and not t.get('organic'):
            why.append('{} 是运输点，不能进入预备（5.7f）'.format(k))
        if h in fld.tiles and fld.zoc(h, side, False):
            why.append('{} 在敌 ZOC 内（{}），不能进入预备（5.7c、4.5a I）'.format(k, '、'.join(fld.zoc(h, side, False))))
    else:
        face = 'move'
        if orient not in (None, 'move'):
            why.append('战略模式须朝向移动面（5.8）')
        if t.get('transport'):
            why.append('{} 是运输点，不能进入战略模式（5.8c）'.format(k))
        if h in fld.tiles and fld.zoc(h, side, False):
            why.append('{} 在敌 ZOC 内（{}），不能进入战略模式（5.8a、4.5a J）'.format(k, '、'.join(fld.zoc(h, side, False))))
    if face != cur and 'mode' not in u['state']:
        why.append('{} 没有另一面可换（5.5c、5.6b）'.format(k))
    return face, why


def marker_room(fld, side, extra=1):
    """5.4a 预备标志上限，取剧本资料。返回原因或 None。"""
    lim = (fld.p.get('reserve_markers') or {}).get(side)
    if type(lim) != int or lim < 0:
        return '剧本资料没有给出 {} 的预备标志上限 reserve_markers（5.4a 由各游戏专规规定），不能放置预备标志'.format(side)
    ns = names(fld.p, 'reserve', side)
    used = sum(1 for u in fld.b.units.values() if u['name'] in ns and u.get('hex'))
    if used + extra > lim:
        return '{} 的预备标志在图上已有 {} 枚，再放 {} 枚超过上限 {}（5.4a）'.format(side, used, extra, lim)
    return None


def release_reasons(fld, k, actor):
    side = fld.profiles[k]['side']
    g = group(sop_of(fld))
    why = []
    if g not in ('reaction', 'exploitation'):
        why.append('只有反应或进击阶段能释放预备（5.4、5.7b）')
    if side != actor:
        why.append('{} 属于 {}，本阶段只有 {} 能释放（7.0a、11.0b）'.format(k, side, actor))
    if getattr(fld, 'modes', None) is None:
        return why + ['区域资料没有 mode_markers，无法核对预备与释放']
    st = status(fld, k)
    if st['released']:
        why.append('{} 本阶段已释放，不能再次释放（5.7b）'.format(k))
    elif not st['known']:
        why.append(st['why'])
    elif st['mode'] != 'reserve':
        why.append('{} 不在预备模式，没有可释放的预备（5.7b）'.format(k))
    return why


def path_reasons(fld, k, path):
    """战略模式不能进入敌 ZOC（5.8a，不可抵消）。"""
    if getattr(fld, 'modes', None) is None or status(fld, k)['mode'] != 'strat':
        return []
    side = fld.profiles[k]['side']
    return ['战略模式的 {} 不能进入敌 ZOC {}（5.8a）'.format(k, h) for h in path if h in fld.tiles and fld.zoc(h, side, False)]


def combat_reasons(fld, k, what):
    """预备未释放不能进攻、突袭、炮击（5.7）；战略模式都不能（5.8）。进击阶段只认已释放的预备和进击模式（11.0a）。"""
    if getattr(fld, 'modes', None) is None:
        return []
    st = status(fld, k)
    if not st['known']:
        return [st['why']]
    if st['mode'] == 'reserve':
        return ['{} 处于预备模式，释放前不能{}（5.7）'.format(k, what)]
    if st['mode'] == 'strat':
        return ['{} 处于战略模式，不能{}（5.8）'.format(k, what)]
    g = group(sop_of(fld))
    if g == 'reaction' and not st['released']:
        return ['{} 不是本阶段已释放的预备，不能在反应阶段{}（7.0a）'.format(k, what)]
    if g == 'exploitation' and not (st['released'] or st['exploit']):
        return ['{} 既不是本阶段已释放的预备，也不在进击模式，不能在进击阶段{}（11.0a）'.format(k, what)]
    return []


# ---- 结算器（resolve.Resolver）用的步骤。r 是 Resolver，盘面改动都走 r.emit ----

def begin(r, keys, t):
    """do_move 中的换模式：前提、换面、记账。每枚每个移动阶段只换一次（5.4 于开始移动时）。"""
    mode = t['mode']
    if r.modes is None:
        require(mode in FACES, 'reserve and strat modes need mode_markers in the sector data')
        for k in keys:
            require(not r.markers(r.loc(k), 'Strategic Movement'), 'Strat Mode stack needs marker handling')
            r.change(k, 'mode', mode)
        return
    done = r.s.setdefault('mode_changed', [])
    faces, old = {}, {}
    for k in keys:
        require(k not in done, 'one voluntary mode change per unit as it begins to move (5.4) ' + k)
        faces[k], why = entry_reasons(r, k, mode, t.get('orient'))
        require(not why, '; '.join(why))
        old[k] = status(r, k)['mode']
    for k in keys:
        record(r, k, mode, faces[k], old[k])
        if r.unit(k)['state'].get('mode', 'combat') != faces[k]:
            r.change(k, 'mode', faces[k])
        done.append(k)
    r.note('mode change', units=keys, mode=mode, orient=faces)


def record(fld, k, mode, face, old):
    """在账上记一次换模式（结算器与核算器共用）。"""
    uid = fld.unit(k)['id']
    if mode in MARKED:
        if old in MARKED:
            fld.modes.leaving[uid] = fld.loc(k)
        fld.modes.enter(uid, mode, face, fld.profiles[k]['side'], sop_of(fld))
    elif old in MARKED:
        fld.modes.leave(uid, sop_of(fld), '5.4', fld.loc(k))


def check_path(r, keys, path):
    if r.modes is None:
        return
    r.modes.lift([r.unit(k)['id'] for k in keys])
    for k in keys:
        why = path_reasons(r, k, path)
        require(not why, '; '.join(why))


def finish(r, keys, origins):
    """移动或换模式之后：战略模式终点须可追补给线（5.8b），预备不得与刺猬阵同格（5.7g），同步盘面标志。"""
    if r.modes is None:
        return
    side = r.profiles[keys[0]]['side']
    for k in keys:
        m = status(r, k)['mode']
        if m == 'strat':
            require(r.traced([k], side), 'Strat Mode must end where trace supply is possible (5.8b) ' + k)
        if m == 'reserve':
            require(not r.markers(r.loc(k), 'Hedgehog'), 'Reserve Mode unit stacked with a hedgehog (5.7g) ' + k)
    sync_markers(r, set(origins) | {r.loc(k) for k in keys}, side)


def sync_markers(r, hexes, side):
    """让盘面标志与账一致：同格有该方登记单位则须有一枚标志，没有则移除。"""
    for h in sorted(x for x in hexes if x):
        for m in MARKED:
            want = bool(_ledger_here(r, h, m, side))
            have = marks(r, h, m, side)
            if want and not have:
                if m == 'reserve':
                    why = marker_room(r, side)
                    require(not why, why)
                r.emit('marker', operation='place', type=names(r.p, m, side)[0], target=h)
            elif have and not want:
                for i in have:
                    r.emit('marker', operation='remove', id=i)
            for uid in _ledger_here(r, h, m, side):
                r.modes.units[uid].pop('pending', None)
        for uid in [u for u, x in r.modes.leaving.items() if x == h]:
            del r.modes.leaving[uid]


def do_release(r, t):
    """5.7b 释放：移除预备标志，单位按原朝向回到战斗或移动模式，本阶段内可用。"""
    keys = t['units']
    require(keys and len(set(keys)) == len(keys), 'repeated release unit')
    require(r.modes is not None, 'reserve release needs mode_markers in the sector data (5.7b)')
    hexes = set()
    for k in keys:
        why = release_reasons(r, k, r.actor)
        require(not why, '; '.join(why))
    for k in keys:
        hexes.add(r.loc(k))
        r.modes.release(r.unit(k)['id'], r.profiles[k]['side'], r.phase, r.loc(k))
    sync_markers(r, hexes, r.actor)
    r.note('reserve released', units=keys, phase=group(r.phase), mp={k: r.stats(k)['mp_left'] for k in keys})
