"""空中任务分支：战斗机扫荡、空运、空降、基地转场、自愿中止、任务格空战，及空域资料的盘面推导。

由 resolve.Resolver 混入使用（class Resolver(AirMissions, Field)），每个 do_air_* 是一个结算阶段。
阶段内先问（ask）后掷骰、后改盘面，待决恢复时从该阶段开头重进，已掷的骰不会重掷。

规则依据 OCS 4.3（条文取自本机规则索引 memory/local/rules.json.gz）：
  14.2a 每任务最多 4 架；14.2e 任务种类与环节；14.2f 任务次序；14.3/14.3c/14.3d/14.3e 空战、
  攻守互换、自愿中止；14.4a 哪些任务受防空；14.4c 巡逻区 10 格；14.4g 货物损失；14.5 拦截；
  14.6 扫荡；14.9/14.9a-f 空运；14.10/14.10a-d 空降；14.11 转场；4.7a/4.7b/4.7d 运输当量；
  15.0b 基地等级效果。
数值表（空降成功表、防空点、运输量、空降计划、当前回合）不在工程里，从区域资料读取，缺则报“待核”并拒绝。
"""
import json
import math
from pathlib import Path

from native import require
from field_ops import other, distance

_RULES = json.loads((Path(__file__).resolve().parent / 'rules' / 'ocs43.json').read_text('utf-8-sig'))
T_PER_SP = _RULES['T_per_SP']                                   # 4.7a 1 RE 与 1 SP 等价，1 SP = 4T
MISSION_MAX = _RULES['limits']['mission_aircraft']['value']     # 14.2a
PATROL_ZONE = 10                                                # 14.4c 巡逻区向各方向延伸 10 格
UNLOAD_T_PER_LEVEL = 2                                          # 14.9f、15.0b C
ACTIVE_PER_BASE = 4                                             # 14.2a、15.0b D：活跃上限 4 + 等级
RANGE = {'double': 2, 'normal': 1, 'half': .5}
CARGO_OPS = ('air_transport', 'air_drop')
PZ_ONLY_FLAK = ('air_transport', 'air_drop', 'base_transfer')   # 14.4a 只在敌巡逻区内受防空和拦截
MOVE_OPS = ('sweep', 'air_transport', 'air_drop', 'base_transfer')
STAGE = {'sweep': 'air_sweep', 'air_transport': 'air_cargo', 'air_drop': 'air_cargo', 'base_transfer': 'air_rebase'}


def pending_data(where):
    """缺资料统一报法：不当成零、空或合法。"""
    return ValueError('待核：' + where)


class AirMissions:
    # ---------- 空域：从盘面与区域资料推导 ----------
    def air_base(self, h):
        """h 格的航空基地 {side, level, marker}；没有基地返回 None；有基地但归属或等级不明则报待核。"""
        marks = self.markers(h, 'Airbase') if h in self.tiles else []
        require(len(marks) <= 1, 'two air bases in ' + h + ' (15.0a)')
        listed = self.p.get('bases', {}).get(h)
        if not marks and not listed:
            return None
        level = self.b.unit(marks[0])['state'].get('level') if marks else listed.get('level')
        if marks and listed and listed.get('level') is not None and listed['level'] != level:
            raise ValueError('stale base level in ' + h)
        if level is None:
            raise pending_data(h + ' 航空基地等级未知')
        # 9.14f 缴获后的归属记在 field 状态 base_owner（results.py），有记录时以它为准，盖过区域资料与盘面推断
        side = self.s.get('base_owner', {}).get(h) or (listed.get('side') if listed else None)
        if side is None:
            # 只看地面单位：任务中的飞机会飞进飞出，不能据此判断归属。
            present = {self.profiles[k]['side'] for k in self.group(h)} if h in self.tiles else set()
            if len(present) != 1:
                raise pending_data(h + ' 航空基地归属未知（区域资料 bases 未登记，格内无唯一一方地面单位）')
            side = present.pop()
        return dict(side=side, level=level, marker=marks[0] if marks else None)

    def airspace(self, h):
        """任务格的防空与巡逻资料。盘面能推出的从盘面推，区域资料 airspace 只作补充且须与盘面一致。"""
        foe = other(self.actor)
        space = dict(self.p.get('airspace', {}).get(h, {}))
        base = self.air_base(h)
        level = base['level'] if base and base['side'] == foe else 0
        if 'level' in space and space['level'] != level:
            raise ValueError('stale airspace level in ' + h)
        space['level'] = level
        if base and base['marker'] and space.get('base_marker') is None and base['side'] == foe:
            space['base_marker'] = base['marker']
        if 'port_hits' not in space and h in self.p.get('ports', []):
            ids = self.markers(h, 'Port Damage')
            require(len(ids) <= 1, 'ambiguous port damage')
            space['port_hits'] = self.b.unit(ids[0])['state']['hits'] if ids else 0
        port_side = self.s.get('port_owner', {}).get(h)          # 9.14h 港口被缴获后的归属，有记录时以它为准
        if port_side is not None:
            space['port_side'] = port_side
        if 'aa' not in space:
            if not self.p.get('aa_complete'):
                raise pending_data(h + ' 防空点 aa 未知（区域资料 airspace 未给，且未声明 aa_complete）')
            space['aa'] = self.p.get('aa_hexes', {}).get(h, 0) + sum(
                self.profiles[k].get('aa', 0) for k in self.group(h, foe))
        space['patrol'] = sorted(set(space.get('patrol', [])) | set(self.patrol_fighters(h, foe)))
        return space

    def patrol_fighters(self, h, side):
        """14.4c：side 方在航空基地上的活跃战斗机，10 格内即形成巡逻区。基地不明的战斗机报待核。"""
        out = []
        for k, t in sorted(self.profiles.items()):
            if t['kind'] != 'air' or t['side'] != side or not t.get('fighter'):
                continue
            x = self.stats(k)
            if not x['hex'] or not x['active'] or distance(x['hex'], h) > PATROL_ZONE:
                continue
            base = self.air_base(x['hex'])
            if base is None:
                raise pending_data(k + ' 在 ' + x['hex'] + ' 活跃但所在格没有已知航空基地')
            if base['side'] == side:
                out.append(k)
        return out

    def enemy_air_in(self, h):
        return [k for k in sorted(self.profiles) if self.profiles[k]['kind'] == 'air'
                and self.profiles[k]['side'] != self.actor and self.loc(k) == h and self.stats(k)['active']]

    # ---------- 共用 ----------
    def air_launch(self, t, planes, target, ranges=None):
        """宣告与出动：14.1f 可飞、14.2a 架数、14.2e 每阶段一次、本方基地、射程（按任务倍率）。"""
        require(self.p['flight'], 'no flight in this weather (14.1f)')
        require(planes and len(planes) <= MISSION_MAX and len(set(planes)) == len(planes), 'illegal mission size (14.2a)')
        require(target in self.tiles, 'unmapped mission hex ' + str(target))
        ranges = ranges or {}
        require(set(ranges) <= set(planes) and all(v in RANGE for v in ranges.values()), 'bad range mode')
        homes = {}
        for k in planes:
            x = self.stats(k)
            base = self.air_base(x['hex']) if x['hex'] else None
            require(x['kind'] == 'air' and x['side'] == self.actor and x['active'] and base and base['side'] == self.actor
                    and k not in self.s['fired'], 'aircraft ineligible ' + k)
            require(distance(target, x['hex']) <= x['radius'] * RANGE[ranges.get(k, 'normal')],
                    'mission hex out of range ' + k)
            homes[k] = x['hex']
        self.s['fired'].extend(planes)
        t.update(_planes=list(planes), _homes=homes, _ranges=dict((k, ranges.get(k, 'normal')) for k in planes))

    def air_arrive(self, t):
        """14.2f C：任务格有双方活跃飞机就先空战，再进入拦截。"""
        foes = self.enemy_air_in(t['target'])
        if foes:
            t['_fight'] = dict(kind='mission', mission=t['_planes'][:], foe=foes, round=0)
            t['_after_fight'] = 'intercept'
            return 'air_dogfight'
        return 'intercept'

    def ask_subset(self, t, side, key, pool, keep_one=True):
        """14.3d：中止名单为 pool 的子集；keep_one 时至少留一架。非法答复作废并重新等待。"""
        value = self.ask(t, side, key)
        ok = isinstance(value, list) and len(set(value)) == len(value) and set(value) <= set(pool) \
            and (not keep_one or len(value) < len(pool))
        if not ok:
            del t['_answers'][key]
            self.wait(side, key, None)
        return value

    def air_abort(self, t, k):
        """自愿或空战中止：任务方返回出发基地并转为不活跃；守方飞机在本方基地上空，留在该基地转为不活跃（14.1c）。"""
        if k in t.get('_planes', []):
            t['_planes'].remove(k)
        if k in t.get('_homes', {}) and self.profiles[k]['side'] == self.actor:
            self.home(t, k)
        else:
            self.change(k, 'active', False)

    def passive(self, k):
        return bool(self.profiles[k].get('passive'))      # 14.3a 括号空战等级

    # ---------- 前后中止（拦截空战与任务格空战共用） ----------
    def do_air_precombat(self, t):
        """14.3d A：空战开始前，任务方可中止部分任务机（须留一架）。仅在任务声明 voluntary_abort 时询问。"""
        planes = t['_planes']
        if t.get('voluntary_abort') and len(planes) > 1:
            gone = self.ask_subset(t, self.actor, 'abort_before_combat', planes)
            for k in gone:
                self.air_abort(t, k)
            if gone:
                self.note('voluntary abort', units=gone, when='before air combat', rule='14.3d A')
        return 'airfight'

    def do_air_postcombat(self, t):
        """14.3d C：空战完全结束后，任务方可自愿中止任意任务机（可全部，任务即告中止）。"""
        planes = t['_planes']
        nxt = t.pop('_after_fight', 'flak')
        if t.get('voluntary_abort') and planes and t['op'] != 'sweep':
            gone = self.ask_subset(t, self.actor, 'abort_after_combat', planes, keep_one=False)
            for k in gone:
                self.air_abort(t, k)
            if gone:
                self.note('voluntary abort', units=gone, when='after air combat', rule='14.3d C')
        if t['op'] == 'sweep':
            return 'air_sweep_end'
        if not t['_planes']:
            self.note('mission aborted')
            return None
        return nxt

    # ---------- 通用多回合空战（扫荡、任务格有敌活跃飞机） ----------
    def do_air_dogfight(self, t):
        fight = t['_fight']
        foe = other(self.actor)
        if not fight.get('aborts'):
            # 14.3e A：双方先作自愿中止，均须至少留一架。先问后改，恢复时不重复。
            mine = foe_gone = []
            if t.get('voluntary_abort') and len(fight['mission']) > 1:
                mine = self.ask_subset(t, self.actor, 'abort_before_combat', fight['mission'])
            if len(fight['foe']) > 1:
                foe_gone = self.ask_subset(t, foe, 'defender_abort_before_combat', fight['foe'])
            for k in mine:
                fight['mission'].remove(k)
                self.air_abort(t, k)
            for k in foe_gone:
                fight['foe'].remove(k)
                self.air_abort(t, k)
            if mine or foe_gone:
                self.note('voluntary abort', mission=mine, defender=foe_gone, when='before air combat', rule='14.3d A')
            fight['aborts'] = True
        a_side, a, d_side, d = self.actor, fight['mission'], foe, fight['foe']
        if not [k for k in a if not self.passive(k)]:
            a_side, a, d_side, d = foe, fight['foe'], self.actor, fight['mission']     # 14.3c 攻守互换
        active = [k for k in a if not self.passive(k)]
        if not fight['mission'] or not fight['foe'] or not active:
            self.note('air combat over', rounds=fight['round'], mission=fight['mission'], defender=fight['foe'])
            return 'air_postcombat'
        n = fight['round'] + 1
        x = self.ask(t, a_side, 'air_attacker_' + str(n), active) if len(active) > 1 else active[0]
        y = self.ask(t, d_side, 'air_defender_' + str(n), d[:]) if len(d) > 1 else d[0]
        row = sum(self.roll('air combat', 2)) + self.stats(x)['air_ar'] - self.stats(y)['air_ar']
        loss = self.roll('air loss', 1)[0] >= 5
        fight['round'] = n
        self.note('air combat', attacker=x, defender=y, modified=row, loss=loss, rule='14.3e')
        for k in ([x] if row < 7 else [y] if row > 7 else [x, y]):
            for group in (fight['mission'], fight['foe']):
                if k in group:
                    group.remove(k)
            if loss and self.air_hit(k):
                if k in t['_planes']:
                    t['_planes'].remove(k)
                continue
            self.air_abort(t, k)
        return 'air_dogfight'

    # ---------- 14.6 战斗机扫荡 ----------
    def do_air_sweep(self, t):
        h, planes = t['target'], t['units']
        for k in planes:
            require(self.profiles[k].get('fighter') and not self.passive(k), 'sweep needs fighters (14.6) ' + k)
        foes = self.enemy_air_in(h)
        require(foes, 'sweep target has no active enemy aircraft (14.6)')
        self.air_launch(t, planes, h)
        self.walk(planes, [h])
        t['_fight'] = dict(kind='sweep', mission=planes[:], foe=foes, round=0)
        return 'air_dogfight'

    def do_air_sweep_end(self, t):
        # 14.6：无论胜负，扫荡战斗机空战结束后都返回航程内基地并转为不活跃。不受防空、不可被拦截（14.4a、14.5）。
        for k in list(t['_planes']):
            self.home(t, k)
        self.note('sweep complete', returned=t['_planes'][:], rule='14.6')


    def capacity(self, k, mode):
        v = self.profiles[k].get('transport')
        if v is None:
            raise pending_data(k + ' 没有运输量 transport（14.9a）')
        reduced = self.unit(k)['state']['reduced']
        if isinstance(v, list):
            v = v[int(reduced)]
        elif reduced:
            raise pending_data(k + ' 减员面的运输量未登记')
        return v * (2 if mode == 'half' else 1)

    def te(self, k):
        """4.7a/4.7b：运输当量（T）。移动模式印刷 MA 为 1-6 徒步的单位减半。"""
        t = self.profiles[k]
        ma, mob = t['move'][2], t['move'][3]
        return self.stats(k)['re'] * T_PER_SP * (.5 if mob == 'leg' and 1 <= ma <= 6 else 1)

    def cargo_load(self, cargo):
        return sum(self.te(k) for k in cargo.get('units', [])) + cargo.get('T', 0)

    def do_air_cargo(self, t):
        op, h, planes = t['op'], t['target'], t['units']
        cargo = t.get('cargo') or {}
        units = list(cargo.get('units', []))
        supply = cargo.get('supply')
        require(units or supply, 'empty cargo')
        if cargo.get('glider') or t.get('glider'):
            raise pending_data('滑翔机（14.10e/f）未实现')
        require(set(cargo) <= {'units', 'supply'} and len(set(units)) == len(units), 'bad cargo')
        origins = {self.loc(k) for k in planes}
        require(len(origins) == 1, 'cargo planes must share one air base (14.9a)')
        origin = origins.pop()
        drop = op == 'air_drop'
        for k in units:
            x = self.stats(k)
            p = self.profiles[k]
            require(x['side'] == self.actor and x['kind'] in ('ground', 'hq', 'gun') and x['hex'] == origin,
                    'cargo unit not at the departure base ' + k)
            require(x['mode'] == 'move' and p['move'][3] == 'leg' and p['move'][2] <= 10,
                    'air cargo must be in Move Mode with leg MA 10 or less (14.9c) ' + k)
            used = self.s['mp'].get(k, 0)
            require(k not in self.s['spent'] and k not in self.s.setdefault('air_carried', []), 'cargo already moved ' + k)
            if drop:
                require(p.get('para'), 'only Para units can air drop (14.10a) ' + k)
                require(not used, 'air dropped units cannot spend MP that phase (4.7d) ' + k)
                require(self.phase in (7, 22), 'combat unit drops only in the Movement Phase (14.10b)')
                turn = self.p.get('turn')
                if turn is None:
                    raise pending_data('当前回合 turn 未知，无法核对空降计划（14.10b）')
                require(any(d.get('unit') == k and d.get('hex') == h and d.get('turn') == turn
                            for d in self.p.get('drop_plans', [])), 'no Drop Plan for ' + k + ' (14.10b)')
            else:
                require(used <= x['ma'] / 2, 'more than half MA before air transport (14.9d) ' + k)
        n = 0
        if supply:
            src, n = supply['source'], supply['T']
            require(type(n) == int and n > 0 and self.profiles[src]['kind'] == 'dump'
                    and self.profiles[src]['side'] == self.actor and self.loc(src) == origin
                    and self.stats(src)['free_T'] >= n, 'unavailable air cargo supply')
        base = self.air_base(h)
        ranges = t.get('ranges', {})
        stay = bool(t.get('stay'))
        if drop:
            onto_enemy = bool(self.group(h, other(self.actor)))     # 14.10d 落敌战斗单位全毁，不查表
            if units and not onto_enemy:
                self.drop_table(h)          # 缺成功表时在出动前就拒绝
            if supply and not onto_enemy:
                self.supply_drop_need(h)
            require((not stay and 'double' not in ranges.values()) or bool(base and base['side'] == self.actor),
                    'double range needs a friendly air base at the destination (14.9e A)')
        else:
            require(base and base['side'] == self.actor, 'air transport needs a friendly air base (14.9e)')
            load = self.cargo_load(dict(units=units, T=n))
            done = self.s.setdefault('unloaded', {}).get(h, 0)
            if done + load > UNLOAD_T_PER_LEVEL * base['level'] and not stay:
                raise ValueError('unload limit {}T at {} (14.9f)'.format(UNLOAD_T_PER_LEVEL * base['level'], h))
        load = self.cargo_load(dict(units=units, T=n))
        cap = sum(self.capacity(k, ranges.get(k, 'normal')) for k in planes)
        require(load <= cap, 'cargo {}T over capacity {}T (14.9a)'.format(load, cap))
        self.air_launch(t, planes, h, ranges)
        t.update(_cargo=dict(units=units, T=n, source=supply['source'] if supply else None), _origin=origin,
                 _resolve='air_deliver')
        self.note('air cargo', op=op, planes=planes, cargo=dict(units=units, T=n), load_T=load, capacity_T=cap,
                  origin=origin, target=h)
        self.walk(planes, [h])
        return self.air_arrive(t)

    def drop_table(self, h):
        """14.10d 空中运输成功表：从区域资料 air_drop 读，按地形名或线型取最低成功点。缺则待核。"""
        table = self.p.get('air_drop')
        terrain = self.tiles[h]
        line = self.p['terrain'][terrain]['line']
        row = (table or {}).get('para', {})
        need = row.get(terrain, row.get(line))
        if need is None:
            raise pending_data('空降成功表（14.10d）未给 {} 地形的伞降值'.format(terrain))
        return need, int((table or {}).get('drm', 0))

    def supply_drop_need(self, h):
        table = self.p.get('air_drop') or {}
        row = table.get('supply', {})
        terrain = self.tiles[h]
        need = row.get(terrain, row.get(self.p['terrain'][terrain]['line']))
        if need is None:
            raise pending_data('空降成功表（14.10d）未给 {} 地形的补给空投值'.format(terrain))
        return need

    def move_T(self, src, n, dest, purpose, destroy=False):
        """从补给堆搬走或销毁 n T，先动零头，与 Resolver.pay 同样维护 change_T。"""
        side = self.profiles[src]['side']
        pos = self.unit(src)['position']
        tokens = self.stats(src)['token_ids']
        new = []
        left = n
        for uid in reversed(tokens):
            if not left:
                break
            take = min(left, self.b.unit(uid)['state']['T'])
            serial = self.plan.serial
            if destroy:
                self.emit('spend', source=uid, amount_T=take, side=side, purpose=purpose)
            else:
                self.emit('transfer', source=uid, destination=dest, amount_T=take, side=side, purpose=purpose)
            left -= take
            new.extend('@new' + str(i) for i in range(serial + 1, self.plan.serial + 1))
        require(left == 0, 'incomplete supply move')
        self.s.setdefault('change_T', {})[src] = [i for i in tokens[1:] + new if i in self.b.units
                                                  and self.b.unit(i)['position'] == pos]
        if self.profiles[src]['id'] not in self.b.units:
            self.s.setdefault('depleted', []).append(src)
            del self.profiles[src]

    def do_air_deliver(self, t):
        h = t['target']
        cargo = t['_cargo']
        planes = t['_planes']
        ranges = t['_ranges']
        drop = t['op'] == 'air_drop'
        # 14.4g：载量变了就重算，按有利于货物的方向取整；超出部分由任务方选择。
        cap = math.ceil(sum(self.capacity(k, ranges[k]) for k in planes))
        load = self.cargo_load(cargo)
        lost = dict(units=[], T=0)
        if not planes:
            lost = dict(units=list(cargo['units']), T=cargo['T'])      # 最后一架被防空击毁，货物全失
        elif load > cap:
            pick = self.ask(t, self.actor, 'cargo_loss')
            ok = isinstance(pick, dict) and set(pick) <= {'units', 'T'} and set(pick.get('units', [])) <= set(cargo['units']) \
                and type(pick.get('T', 0)) == int and 0 <= pick.get('T', 0) <= cargo['T'] \
                and load - self.cargo_load(dict(units=pick.get('units', []), T=pick.get('T', 0))) <= cap
            if not ok:
                del t['_answers']['cargo_loss']
                self.wait(self.actor, 'cargo_loss', None)
            lost = dict(units=list(pick.get('units', [])), T=pick.get('T', 0))
        flak_hit = '_choices' in t
        for k in lost['units']:
            cargo['units'].remove(k)
            if flak_hit:
                self.kill(k)
        if lost['T']:
            cargo['T'] -= lost['T']
            if flak_hit:
                self.move_T(cargo['source'], lost['T'], h, 'air cargo lost to flak', destroy=True)
        if lost['units'] or lost['T']:
            self.note('cargo over capacity', capacity_T=cap, removed=lost,
                      fate='destroyed' if flak_hit else 'left at origin', rule='14.4g')
        foe = other(self.actor)
        landed, failed, t_ok, t_bad = [], [], 0, 0
        if drop and self.group(h, foe):
            failed, t_bad = list(cargo['units']), cargo['T']      # 14.10d 落在敌战斗单位上全毁
            self.note('drop onto enemy combat units, cargo destroyed', rule='14.10d')
        elif drop and self.markers(h, foe + ' Supply') or drop and self.air_base(h) and self.air_base(h)['side'] == foe:
            raise pending_data('空降落在只有敌非战斗单位的格，须按 9.14 处理（未实现）')
        elif drop:
            need, drm = self.drop_table(h) if cargo['units'] else (None, int((self.p.get('air_drop') or {}).get('drm', 0)))
            sp_need = self.supply_drop_need(h) if cargo['T'] else None
            for k in cargo['units']:
                (landed if sum(self.roll('air drop ' + k, 2)) + drm >= need else failed).append(k)
            for i in range(cargo['T']):
                if sum(self.roll('air drop 1T', 2)) + drm >= sp_need:
                    t_ok += 1
                else:
                    t_bad += 1
        else:
            landed, t_ok = list(cargo['units']), cargo['T']
        if landed:
            self.walk(landed, [h])
            require(self.describe(h)['stack_re'] <= 10, 'overstack after air landing (4.8)')
        for k in landed:
            self.s.setdefault('air_carried', []).append(k)
            if drop or self.phase not in (7, 22):
                self.s['spent'].append(k)                 # 4.7d 空降当阶段不得再用 MP；反应/进击阶段按 MA 0 处理
            else:
                self.s['mp'][k] = self.stats(k)['ma'] / 2 + self.s['mp'].get(k, 0)   # 14.9d 前后合计不超过 1/2 MA
        for k in failed:
            self.kill(k)
        if t_ok:
            self.move_T(cargo['source'], t_ok, h, t['op'])
        if t_bad:
            self.move_T(cargo['source'], t_bad, h, t['op'] + ' destroyed', destroy=True)
        if not drop:
            self.s.setdefault('unloaded', {})[h] = self.s.get('unloaded', {}).get(h, 0) + \
                self.cargo_load(dict(units=landed, T=t_ok))
        stay = [k for k in planes if t.get('stay') or ranges[k] == 'double']
        for k in planes:
            if k in stay:
                self.change(k, 'active', False)            # 14.9e A、14.9f：在目的基地转为不活跃
            else:
                self.home(t, k)                            # 14.9e B/C：返回出发基地（在相应航程内）
        self.note('air cargo delivered', landed=landed, destroyed=failed, T_landed=t_ok, T_destroyed=t_bad,
                  stayed=stay, returned=[k for k in planes if k not in stay])


    def do_air_rebase(self, t):
        h, planes = t['target'], t['units']
        base = self.air_base(h)
        require(base and base['side'] == self.actor, 'base transfer needs a friendly air base (14.11)')
        self.air_launch(t, planes, h, dict((k, 'double') for k in planes))
        keep = [k for k in planes if self.profiles[k].get('fighter') and distance(t['_homes'][k], h) <= self.stats(k)['radius']]
        there = [k for k in self.profiles if self.profiles[k]['kind'] == 'air' and self.profiles[k]['side'] == self.actor
                 and self.loc(k) == h and self.stats(k)['active']]
        require(len(there) + len(keep) <= ACTIVE_PER_BASE + base['level'], 'active aircraft limit at ' + h + ' (15.0b D)')
        t.update(_keep=keep, _resolve='air_rebase_land')
        self.walk(planes, [h])
        return self.air_arrive(t)

    def do_air_rebase_land(self, t):
        for k in t['_planes']:
            if k not in t['_keep']:
                self.change(k, 'active', False)
        self.note('base transfer', units=t['_planes'][:], active=[k for k in t['_planes'] if k in t['_keep']],
                  rule='14.11')


# ---------- 执行前核算（check.py 调用） ----------
class Probe(AirMissions):
    """把 check.py 的影子盘面（field_ops.Field）当作结算器来读：只用上面的只读推导，不出动、不改盘面。"""

    def __init__(self, fld, actor):
        self._f = fld
        self.actor = actor

    def __getattr__(self, name):
        return getattr(self.__dict__['_f'], name)


_MISSING = object()


def cargo_short(fld, supply, used_T=None, held=None):
    """空运货物的来源堆扣掉预留和本批已占用后不够时的说明，够则为 None。准入和报价（quote.py）共用。"""
    src, n = supply['source'], supply['T']
    left = max(0, fld.stats(src)['free_T'] - (used_T or {}).get(src, 0) - (held or {}).get(src, 0))
    return '{} 可用 {}T，空运需 {}T，缺 {}T'.format(src, left, n, n - left) if left < n else None


def precheck(fld, t, actor, segment=None, fired=(), used_T=None, held=None):
    """sweep、air_transport、air_drop、base_transfer 的执行前核算，与 do_air_* 的出动前提一致。
    返回 dict(defects, pending, checked)：pending 是缺资料（待核），不当作零、空或合法。
    fired 为本批此前任务已出动的飞机；used_T 为本批已占用的补给（来源 → T），本任务占用会加进去；held 为执行账里其他事项的预留。"""
    m = Probe(fld, actor)
    bad, wait, did = [], [], []
    op, h, planes = t['op'], t.get('target'), list(t.get('units', []))

    def need(ok, msg):
        if not ok:
            bad.append(msg)
        return bool(ok)

    def known(fn, *a):
        try:
            return fn(*a)
        except ValueError as e:
            (wait if str(e).startswith('待核') else bad).append(str(e).replace('待核：', ''))
            return _MISSING

    need(m.p.get('flight'), '区域资料标明当前不可飞行（14.1f）')
    if not need(h in m.tiles, '任务格 {} 不在区域资料内'.format(h)):
        return dict(defects=bad, pending=wait, checked=did)
    need(1 <= len(planes) <= MISSION_MAX, '一次任务最多 {} 架（14.2a）'.format(MISSION_MAX))
    ranges = t.get('ranges', {})
    need(set(ranges) <= set(planes) and all(v in RANGE for v in ranges.values()), 'ranges 只能给任务机，取 double/normal/half')
    for k in planes:
        if not need(k in m.profiles, '区域资料里没有 ' + k):
            continue
        x = m.stats(k)
        if not need(x['kind'] == 'air' and x['side'] == actor and x['active'] and x['hex'],
                    '{} 不是本方在图的活跃飞机（14.1）'.format(k)):
            continue
        need(k not in fired and k not in m.s.get('fired', []), '{} 本阶段已出动（14.2e 每阶段一个任务）'.format(k))
        base = known(m.air_base, x['hex'])
        if base is not _MISSING:
            need(base and base['side'] == actor, '{} 不在本方航空基地上（14.2）'.format(k))
        mode = 'double' if op == 'base_transfer' else ranges.get(k, 'normal')
        if mode in RANGE:
            need(distance(h, x['hex']) <= x['radius'] * RANGE[mode],
                 '{} 航程不及：{} 格，{} 航程 {}（14.9e、14.11）'.format(k, distance(h, x['hex']), mode,
                                                              x['radius'] * RANGE[mode]))
    did.append('任务机资格、架数与航程 14.1、14.2a、14.9e、14.11')
    if bad:
        return dict(defects=bad, pending=wait, checked=did)
    if op in PZ_ONLY_FLAK:          # 14.4a：在敌巡逻区内才受拦截与防空，此时防空点须已知
        patrol = known(m.patrol_fighters, h, other(actor))
        if patrol is not _MISSING and patrol:
            known(m.airspace, h)
        did.append('巡逻区与防空资料 14.4a、14.4c')
    if op == 'sweep':
        for k in planes:
            need(m.profiles[k].get('fighter') and not m.passive(k), '扫荡只能由非括号等级的战斗机执行（14.6） ' + k)
        need(m.enemy_air_in(h), '扫荡目标格没有敌活跃飞机（14.6）')
        did.append('扫荡资格 14.6')
    elif op in CARGO_OPS:
        _cargo(m, t, actor, segment, need, known, used_T, did, held)
    elif op == 'base_transfer':
        base = known(m.air_base, h)
        if base is not _MISSING and need(base and base['side'] == actor, '转场目的地 {} 不是本方航空基地（14.11）'.format(h)):
            keep = [k for k in planes if m.profiles[k].get('fighter') and distance(m.loc(k), h) <= m.stats(k)['radius']]
            there = [k for k in m.profiles if m.profiles[k]['kind'] == 'air' and m.profiles[k]['side'] == actor
                     and m.loc(k) == h and m.stats(k)['active']]
            cap = ACTIVE_PER_BASE + base['level']
            need(len(there) + len(keep) <= cap, '{} 的活跃飞机将达 {} 架，上限 {}（15.0b D）'.format(h, len(there) + len(keep), cap))
        did.append('转场目的基地与活跃上限 14.11、15.0b D')
    return dict(defects=bad, pending=wait, checked=did)


def _cargo(m, t, actor, segment, need, known, used_T, did, held=None):
    op, h, planes = t['op'], t['target'], t['units']
    drop = op == 'air_drop'
    cargo = t.get('cargo') or {}
    units, supply = list(cargo.get('units', [])), cargo.get('supply')
    if not need((units or supply) and set(cargo) <= {'units', 'supply'} and len(set(units)) == len(units),
                '货物为空或格式不对（14.9a）'):
        return
    origins = {m.loc(k) for k in planes}
    if not need(len(origins) == 1, '运输机须同在一个出发基地（14.9a）'):
        return
    origin = origins.pop()
    for k in units:
        if not need(k in m.profiles, '区域资料里没有货物单位 ' + k):
            continue
        x, p = m.stats(k), m.profiles[k]
        if not need(x['side'] == actor and x['kind'] in ('ground', 'hq', 'gun') and x['hex'] == origin,
                    '{} 不是出发基地 {} 上的本方地面单位（14.9a）'.format(k, origin)):
            continue
        need(x['mode'] == 'move' and p['move'][3] == 'leg' and p['move'][2] <= 10,
             '{} 须处于移动模式且为徒步、MA 不超过 10（14.9c）'.format(k))
        used = m.s['mp'].get(k, 0)
        need(k not in m.s['spent'] and k not in m.s.get('air_carried', []), '{} 本阶段已被空运或已用尽（14.9d）'.format(k))
        if drop:
            need(p.get('para'), '{} 不是伞兵，不能空降（14.10a）'.format(k))
            need(not used, '{} 已用过 MP，空降单位当阶段不得用 MP（4.7d）'.format(k))
            need(segment in (None, 'movement'), '战斗单位空降只能在移动阶段（14.10b），当前环节 {}'.format(segment))
            turn = m.p.get('turn')
            if turn is None:
                known(_raise, '当前回合 turn 未知，无法核对空降计划（14.10b）')
            elif 'drop_plans' not in m.p:
                known(_raise, '区域资料没有空降计划 drop_plans（14.10b）')
            else:
                need(any(d.get('unit') == k and d.get('hex') == h and d.get('turn') == turn
                         for d in m.p.get('drop_plans', [])), '{} 没有第 {} 回合落在 {} 的空降计划（14.10b）'.format(k, turn, h))
        else:
            need(used <= x['ma'] / 2, '{} 空运前已用 {} MP，超过 MA 的一半（14.9d）'.format(k, used))
    n = 0
    if supply:
        src, n = supply.get('source'), supply.get('T')
        ok = src in m.profiles and m.profiles[src]['kind'] == 'dump' and m.profiles[src]['side'] == actor \
            and m.loc(src) == origin and type(n) == int and n > 0
        if need(ok, '补给来源 {} 须是出发基地 {} 上的本方补给堆，T 为正整数（14.9a）'.format(src, origin)):
            short = cargo_short(m, supply, used_T, held)
            need(not short, short)
            if used_T is not None:
                used_T[src] = used_T.get(src, 0) + n
    base = known(m.air_base, h)
    ranges, stay = t.get('ranges', {}), bool(t.get('stay'))
    if drop:
        onto_enemy = bool(m.group(h, other(actor)))
        if units and not onto_enemy:
            known(m.drop_table, h)
        if supply and not onto_enemy:
            known(m.supply_drop_need, h)
        if base is not _MISSING and (stay or 'double' in ranges.values()):
            need(base and base['side'] == actor, '双倍航程或留驻须在目的格有本方航空基地（14.9e A）')
    elif base is not _MISSING and need(base and base['side'] == actor, '空运目的地 {} 不是本方航空基地（14.9e）'.format(h)):
        load = m.cargo_load(dict(units=units, T=n))
        done = m.s.get('unloaded', {}).get(h, 0)
        if not stay:
            need(done + load <= UNLOAD_T_PER_LEVEL * base['level'],
                 '{} 本阶段卸载将达 {}T，{} 级基地上限 {}T（14.9f）'.format(h, done + load, base['level'],
                                                                 UNLOAD_T_PER_LEVEL * base['level']))
    caps = [known(m.capacity, k, ranges.get(k, 'normal')) for k in planes]
    if _MISSING not in caps:
        load = m.cargo_load(dict(units=[k for k in units if k in m.profiles], T=n))
        need(load <= sum(caps), '货物 {}T 超过运力 {}T（14.9a）'.format(load, sum(caps)))
    did.append('空运与空降的货物、运力、卸载上限 14.9、14.10')


def _raise(msg):
    raise pending_data(msg)
