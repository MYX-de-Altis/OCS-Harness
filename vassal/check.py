"""执行前核算：规则、资源和权限。调度器可直接调用的 check 工具，也供写入入口在落子前再核一遍。

  python -B check.py --context ctx.json  < {"instruction":..,"report":{"batch":..},"snapshot":..}
  → {"ok":true,"defects":[],"unchecked":[..],"checked":[..]}  或  {"ok":false,"defects":[..],..}

独立于执行脚本：不引用 actions.py、resolve.py、turn.py，不掷骰、不写任何文件。
规则数值取自 rules/ocs43.json，盘面事实取自起点存档（board.py 只读解析）和区域资料（field_ops 只读查询）。
证据不足时否决，不默认放行；核不到的规则面列在 unchecked 里，不算已核。
"""
import argparse
import csv
import json
import math
import sys
from pathlib import Path

import l0

HERE = Path(__file__).resolve().parent
RULES = HERE / 'rules' / 'ocs43.json'
SOP = HERE.parent / 'memory-design' / 'sop.csv'
AIR = ('hip_shoot', 'bombing', 'trainbusting', 'airbase', 'port')


def read(path):
    return json.loads(Path(path).read_text('utf-8-sig'))


def load_context(path=None, **extra):
    """核算配置。相对路径按配置文件所在目录解析。"""
    ctx = {}
    base = Path('.')
    if path:
        ctx = read(path)
        base = Path(path).resolve().parent
    ctx.update({k: v for k, v in extra.items() if v is not None})
    for k in ('execlog', 'source', 'profile', 'sop', 'rules'):
        if ctx.get(k) and not Path(ctx[k]).is_absolute():
            ctx[k] = str(base / ctx[k])
    return ctx


def segments(path=None):
    with Path(path or SOP).open(encoding='utf-8-sig', newline='') as f:
        return {int(r['sop']): r for r in csv.DictReader(f)}


class Facts:
    """起点盘面。找不到与指纹相符的存档时 board 为 None，由各项检查决定是否否决。"""

    def __init__(self, snapshot, ctx):
        self.snapshot, self.ctx = snapshot, ctx
        self.board = self.path = self.execlog = None
        self.previous = {}
        self.why = '没有给出起点存档'
        if ctx.get('execlog') and Path(ctx['execlog']).is_file():
            import execlog
            self.execlog = execlog.Registry(ctx['execlog'])
            if snapshot:
                self.path = self.execlog.locate(snapshot)
        if self.path is None and ctx.get('source') and Path(ctx['source']).is_file():
            import execlog
            if snapshot is None or execlog.sha(ctx['source']) == snapshot:
                self.path = Path(ctx['source'])
            else:
                self.why = '给出的存档指纹与调度器盘面不符'
        if self.path is not None:
            from native import segment
            from board import Board
            self.board = Board(segment.read(self.path)[1])
            cp = self.path.with_name('checkpoint.json')
            if self.path.name == 'turn.vsav' and cp.is_file():
                self.previous = read(cp)

    def close(self):
        if self.execlog:
            self.execlog.close()


class Checker:
    def __init__(self, payload, ctx, facts=None):
        self.ins = payload.get('instruction') or {}
        self.report = payload.get('report') or {}
        self.ctx = ctx
        self.rules = read(ctx.get('rules') or RULES)
        for k, v in (ctx.get('overrides') or {}).items():       # 专规与剧本例外
            self.rules[k] = dict(self.rules.get(k, {}), **v) if isinstance(v, dict) else v
        self.allow = ctx.get('allow') or {}
        self.sides = ctx.get('sides') or []
        self.authority = ctx.get('authority') or ([ctx['side']] if ctx.get('side') else [])
        self.snapshot = payload.get('snapshot', self.ins.get('snapshot'))
        self.owned = facts is None
        self.f = facts or Facts(self.snapshot, ctx)
        self.bad, self.unchecked, self.checked = [], [], []
        self.critical = []          # 关键未核项（路线、MP、堆叠）：同时列在 unchecked，有它就不放行，转玩家确认
        self.replay = False         # segment_mp 复算以往批次时为 True，不再往回取跨批用量
        self.prior = None
        self.clock = self.ins.get('clock') or {}
        self.row = None
        if 'sop' in self.clock:
            self.row = segments(ctx.get('sop')).get(self.clock['sop'])

    # 公共 ------------------------------------------------------------------
    def defect(self, text):
        if text not in self.bad:
            self.bad.append(text)

    def skip(self, text, critical=False):
        if text not in self.unchecked:
            self.unchecked.append(text)
        if critical and text not in self.critical:
            self.critical.append(text)

    def did(self, text):
        if text not in self.checked:
            self.checked.append(text)

    def limit(self, name):
        return self.rules['limits'][name]

    def side_of(self, role):
        first = self.clock.get('first')
        if role not in ('first', 'second') or not first or len(self.sides) != 2 or first not in self.sides:
            return None
        return first if role == 'first' else next(s for s in self.sides if s != first)

    def actor(self):
        return self.side_of(self.row['segment_actor']) if self.row else None

    def window(self, name, table, who='actor'):
        """动作是否落在规则允许的环节，且由该环节的行动方执行。"""
        spec = self.rules[table].get(name)
        if spec is None:
            return None
        if self.row is None:
            self.defect('指令没有给出时点，无法判断 {} 是否在允许的环节'.format(name))
            return None
        if self.row['segment'] not in spec['segments']:
            self.defect('{} 不能在 {} 环节进行（{}）'.format(name, self.row['segment'], spec['ref']))
        self.did('环节窗口 ' + spec['ref'])
        if who is None:
            return None
        side = self.side_of(self.row['segment_actor' if who == 'actor' else 'turn_owner'])
        if side is None:
            self.defect('先手未定或双方名称缺失，无法确定 {} 的行动方'.format(name))
        return side

    def run(self):
        try:
            self.body()
        except (ValueError, KeyError, IndexError, TypeError, OSError) as e:
            self.defect('核算中断，按证据不足处理：{}: {}'.format(type(e).__name__, e))
        finally:
            if self.owned:
                self.f.close()
        out = verdict(self.bad, self.unchecked, self.checked, self.critical)
        autos = [x for _, x in self.__dict__.get('autos', ())]
        return dict(out, auto_internals=autos) if autos else out

    def body(self):
        batch = self.report.get('batch')
        if batch is None:
            if self.report.get('done'):
                self.skip('报 done，没有需要核算的批次')
            else:
                self.defect('没有 batch。本核算器只核 L0 批次，其他层的提案需另配核算工具或交玩家确认')
            return
        bad = l0.validate(batch)
        self.did('L0 结构')
        if bad:
            self.bad += bad
            return
        if not self.authority:
            self.defect('核算配置没有 side 或 authority，无法判断权限')
            return
        if self.f.execlog:
            same, dup = self.f.execlog.duplicates(self.snapshot, batch)
            for d in dup:
                self.defect(d)
            if same:
                self.defect('同一起点的同一批次已经发布过，不得再次提交' if same['status'] == 'published' else
                            '同一起点的同一批次已开始执行但没有了结，须先恢复原批')
            self.did('跨目录去重')
        else:
            self.skip('没有执行账，未做跨目录去重')
        if self.f.board is None:
            self.defect('找不到指纹为 {} 的起点存档，无法核对盘面与资源：{}'.format(self.snapshot, self.f.why))
            return
        if self.ctx.get('native', True) and 'sop' in self.clock and self.f.board.phase != self.clock['sop']:
            self.defect('模组回合轨在节点 {}，调度器时点是 {}'.format(self.f.board.phase, self.clock['sop']))
        if l0.kind(batch) == 'native':
            self.native(batch)
        else:
            self.order(batch)

    # 原生动作列表 ----------------------------------------------------------
    def stock(self, side, ref, cache):
        """来源现有的 T。格号或坐标取该方同格散装补给，算子 ID 取该枚的载量。"""
        b = self.f.board
        if isinstance(ref, str) and ref in b.units:
            u = b.units[ref]
            if 'T' not in u['state']:
                raise ValueError('不是补给来源 ' + ref)
            key = ('id', ref)
            have = u['state']['T']
        else:
            pt = b.target(ref)[0]
            key = ('at', side, pt)
            have = sum(u['state']['T'] for u in b.units.values()
                       if u['name'] == side + ' Supply' and u['position'] == pt and 'T' in u['state'])
        return key, cache.setdefault(key, have)

    def native(self, batch):
        b = self.f.board
        pending = self.f.previous.get('pending')
        history = self.f.previous.get('events', {})
        clash = sorted(set(l0.events(batch)) & set(history))
        if clash:
            self.defect('事件号与本结算链已有事件重复：' + '、'.join(clash))
        first = batch[0]
        if pending:
            if first['action'] != 'resume' or first['pending'] != pending:
                self.defect('盘面有待决事项，批次第一条必须是与之一致的 resume')
            who = pending.get('side', pending.get('actor'))
            if who not in self.authority:
                self.defect('待决属于 {}，不能代为决定'.format(who))
        elif first['action'] == 'resume':
            self.defect('盘面没有待决事项，不能 resume')
        self.did('待决与续接')
        stock, balance, rolls, refitted = {}, {}, set(), set()
        reserved = self.reservations(stock)
        unit_rules = False
        used_mp = {}
        for a in batch:
            op, where = a['action'], '动作 ' + a['event']
            if 'side' in a and a['side'] not in self.authority:
                self.defect('{}：{} 一方的资源或清理不在本次授权内'.format(where, a['side']))
            for k in a.get('ids', []) + ([a['id']] if 'id' in a else []):
                if k not in b.units and not k.startswith('@'):
                    self.defect('{}：盘面上没有算子 {}'.format(where, k))
            if op == 'phase':
                if self.ins.get('kind') == 'ADVANCE':
                    to = self.ins.get('to', {})
                    nodes = len(segments(self.ctx.get('sop')))
                    if len(batch) != 1 or a['expected'] != b.phase or a['next'] != to.get('sop') or \
                            a['next'] != (b.phase + 1) % nodes:
                        self.defect(where + '：推进批次只能有一条 phase，且须从当前原生节点走到时序表的下一节点')
                    if 'sync_reason' in a:
                        self.defect(where + '：正常推进不得带 sync_reason')
                elif not (self.allow.get('sync') and a.get('sync_reason')):
                    self.defect(where + '：阶段推进由 ADVANCE 单独完成，行动批次不得改阶段')
            if op == 'roll':
                rolls.add(a['event'])
                if 'dice' in a and not self.allow.get('recorded_dice'):
                    self.defect(where + '：正式骰在掷骰点由执行器产生，提案不得指定骰值')
            if op == 'lookup' and a['roll'] not in rolls and a['roll'] not in history:
                self.defect(where + '：lookup 引用的掷骰事件不存在')
            if op == 'cleanup':
                side = self.window('cleanup', 'native_windows', 'owner')
                if side and a['side'] != side:
                    self.defect(where + '：清理方应为本玩家回合的所有方 ' + side)
            if op == 'receive':
                self.skip('receive 的到达数量来自到达表或补给表，本核算器没有剧本日程，未核')
            if op == 'refit':
                self.refit(a, where, refitted)
            if op == 'move':
                if not self.native_move(a, where, used_mp):
                    self.skip('区域资料覆盖不到的 move（{}）：路线、MP、堆叠未核。需要这些核算时改交参数单或补区域资料'
                              .format(a['event']), critical=True)
            elif op == 'set_state' and a['state'] == 'mode':
                unit_rules = not self.native_mode(a, where) or unit_rules
            elif op in ('set_state', 'marker', 'menu'):
                unit_rules = True
            if op in ('spend', 'transfer', 'refit'):
                n = getattr(self, 'refit_cost', {}).get(a['event'], self.limit('refit_cost_T')['value']) if op == 'refit' \
                    else a['amount_T']
                paid = self.move_T(a['side'], a['source'], -n, stock, balance, where, a)
            if op == 'receive' or op == 'transfer' and paid:        # 没有调拨成的不算到达
                self.move_T(a['side'], a['destination'], a['amount_T'], stock, balance, where)
            if op == 'transfer':
                import transport_ops
                transport_ops.precheck_transfer(self, a, where, used_mp)
        for _, text in self.into_reserve(balance, reserved):
            self.defect(text)
        self.did('库存收付与预留')
        if unit_rules:
            self.skip('原生 set_state（模式以外或区域资料覆盖不到的换模式）、marker、menu：'
                      '战果、标志归属和菜单命令的规则前提未核。需要这些核算时改交参数单')

    def field(self):
        """区域资料上的只读盘面。没有资料或资料与盘面对不上时返回 None。"""
        if not hasattr(self, '_field'):
            self._field = None
            if self.ctx.get('profile'):
                try:
                    from field_ops import Field
                    fld = Field(self.f.board, read(self.ctx['profile']), {}, strict=False)
                    fld.refresh()
                    import modes
                    modes.attach(fld, self.f.previous.get('modes'), self.clock.get('sop'))
                    self._field = fld
                except (ValueError, KeyError, OSError) as e:
                    self.skip('区域资料与盘面对不上，原生动作的路线和 ZOC 未核：{}'.format(e))
        return self._field

    def native_move(self, a, where, used_mp):
        """地面单位的原生移动：逐格相邻、不入敌占格、MP、停留格堆叠。返回是否核到。"""
        fld = self.field()
        if fld is None:
            return False
        keys = [fld.ids.get(i) for i in a['ids']]
        ground = [k for k in keys if k and fld.profiles[k]['kind'] in ('ground', 'hq', 'gun')]
        path = a['path']
        if len(ground) != len(keys) or not all(isinstance(p, str) and p in fld.tiles for p in path) or \
                any(fld.loc(k) not in fld.tiles for k in ground):
            for k in ground:
                if fld.profiles[k]['side'] not in self.authority:
                    self.defect('{}：{} 属于 {}，不在本次授权内'.format(where, k, fld.profiles[k]['side']))
            return False
        segment = self.row['segment'] if self.row else None
        moving = segment in (None,) + tuple(self.rules['task_windows']['move']['segments'])
        end = None
        blind = set()
        for k in ground:
            x = fld.stats(k)
            side = x['side']
            if side not in self.authority:
                self.defect('{}：{} 属于 {}，不在本次授权内'.format(where, k, side))
            if moving and x.get('mode_known') is False:
                self.defect('{}：{} 的模式未知，移动额度无法核定：{}'.format(where, k, x.get('mode_why')))
            if moving and k not in used_mp and not self.replay:
                why = self.prior_mp(fld, k)
                if why is None:
                    used_mp[k] = self.prior['mp'].get(k, 0)
                else:
                    blind.add(k)
                    self.skip('{}：{} 本环节此前已用的 MP 核不出，剩余 MP 未核（6.1）：{}'.format(where, k, why),
                              critical=True)
            foe = [s for s in self.sides if s != side]
            at, cost, ok = x['hex'], 0, True
            for step in path:
                if step not in fld.edges.get(at, {}):
                    self.defect('{}：{} 的路线 {} 到 {} 不相邻，或格边不在区域资料内'.format(where, k, at, step))
                    ok = False
                    break
                if foe and fld.group(step, foe[0]):
                    self.defect('{}：{} 不能进入敌占格 {}（4.4、6.1）'.format(where, k, step))
                c = fld.cost(at, step, x['mobility'], side=side, allmp=x['ma'] if cost == 0 and not used_mp.get(k) else None)
                if c is None or not math.isfinite(c):
                    self.defect('{}：{} 不能从 {} 进入 {}，地形禁入'.format(where, k, at, step))
                    ok = False
                    break
                cost += c
                at = step
            if not ok:
                continue
            if moving and k in blind:
                used_mp[k] = used_mp.get(k, 0) + cost
            elif moving:
                left = x['mp_left'] - used_mp.get(k, 0)
                if cost > left:
                    self.defect('{}：{} 走 {} 需 {} MP，剩 {}（6.1）'.format(where, k, '→'.join(path), cost, left))
                used_mp[k] = used_mp.get(k, 0) + cost
            end = at
        if end is None:
            return True
        pt = self.f.board.target(end)[0]
        for k in ground:                        # 让后面的动作看到移动后的位置
            u = fld.unit(k)
            u['hex'], u['position'] = end, pt
        fld.refresh()
        load = fld.describe(end)['stack_re']
        stack = self.limit('stack_re')['value']
        if load > stack:
            self.defect('{}：{} 将达 {} RE，超过 {}（4.8）'.format(where, end, load, stack))
        self.did('原生移动的路线、敌占格、MP 与堆叠 6.1、4.8' if moving else '原生移动的路线、敌占格与堆叠（非移动环节，按退却或推进处理，不核 MP）')
        if moving and not self.replay and self.prior and self.prior['known']:
            self.did('同一环节此前批次已用 MP（执行账复算，批次 {}）'.format(self.prior['batches'] or '无'))
        self.skip('原生移动的燃油、卡车遇敌 ZOC 停止和预备 1/4 移动力未核')
        return True

    def prior_mp(self, fld, k):
        """单位 k 在本环节此前批次已用的 MP 能否核出。能则返回 None（用量在 self.prior['mp']），否则返回原因。"""
        if self.prior is None:
            import segment_mp
            self.prior = segment_mp.used(self.f.execlog, self.snapshot, self.ctx, self.clock)
        if not self.prior['known']:
            return self.prior['why']
        for ref in (k, fld.profiles[k]['id']):
            if ref in self.prior['unknown']:
                return self.prior['unknown'][ref]
        return None

    def native_mode(self, a, where):
        """自愿换模式（5.4）：只在本方移动阶段。"""
        fld = self.field()
        k = fld.ids.get(a['id']) if fld else None
        if not k:
            return False
        side = fld.profiles[k]['side']
        if side not in self.authority:
            self.defect('{}：{} 属于 {}，不在本次授权内'.format(where, k, side))
        actor = self.window('mode_change', 'task_windows')
        if actor and actor != side:
            self.defect('{}：只有行动方 {} 能在本环节换模式（5.4）'.format(where, actor))
        if a['value'] not in ('combat', 'move'):
            self.defect(where + '：模式只能是 combat 或 move；预备和战略模式用标志表示，不在此核算')
        return True

    def reservations(self, stock):
        out = {}
        if not self.f.execlog:
            self.skip('没有执行账，未核其他事项的资源预留')
            return out
        for src, n in self.f.execlog.reserved(exclude=self.ins.get('item')).items():
            for side in self.authority:
                try:
                    key, _ = self.stock(side, src, stock)
                    out[key] = out.get(key, 0) + n
                except ValueError:
                    continue
        return out

    def held_T(self):
        """执行账里其他事项预留的 T（来源 → T）。"""
        return self.f.execlog.reserved(exclude=self.ins.get('item')) if self.f.execlog else {}

    @staticmethod
    def into_reserve(balance, reserved):
        """原生动作动到其他事项预留的来源：[(来源键, 说明)]。"""
        return [(key, '动用了为其他事项预留的补给：{} 余 {}T，预留 {}T'.format(key[-1], balance[key], n))
                for key, n in reserved.items() if key in balance and balance[key] < n]

    def move_T(self, side, ref, n, stock, balance, where, action=None):
        """原生动作的一笔收（n>0）付（n<0）。付不出的整笔不付、不进 balance，返回 False；action 用来写明后果。"""
        import logistics
        try:
            key, have = self.stock(side, ref, stock)
            rows = {key: balance.get(key, have)}
            u = self.f.board.units[ref] if key[0] == 'id' else None
            if u and u['name'] == side + ' Supply':     # 写算子 ID 的散装补给也占该格的总量，同批别处可能写格号
                at, have = self.stock(side, list(u['position']), stock)
                rows[at] = balance.get(at, have)
        except ValueError as e:
            self.defect('{}：{}'.format(where, e))
            return False
        left = max(0, min(rows.values()))
        if -n > left:
            self.defect('{}：{}'.format(where, logistics.shortage(
                logistics.native_kind(action or dict(action='spend')),
                '{} 需 {}T，可用 {}T，缺 {}T'.format(ref, -n, left, -n - left))))
            return False
        balance.update({k: v + n for k, v in rows.items()})
        return True

    def refit(self, a, where, refitted):
        b = self.f.board
        side = self.window('refit', 'native_windows')
        if side and a['side'] != side:
            self.defect(where + '：整备方应为 ' + side)
        base = b.target(a['base'])[0]
        if base in refitted:
            self.defect(where + '：同一基地每个整备阶段只能整备一次（15.1 A）')
        refitted.add(base)
        kind = self.refit_base(a, where, base)
        for k in a['ids']:
            u = b.units.get(k)
            if not u:
                continue
            if u['position'] != base:
                self.defect('{}：{} 不在该基地'.format(where, k))
            if u['state'].get('active') is not False:
                self.defect('{}：{} 不是失活飞机'.format(where, k))
        self.did('整备容量与资格 15.1')
        if kind and kind['zoc'] is False:
            return self.did('整备基地的敌 ZOC：{} 类基地不适用（{}）'.format(kind['type'], kind['ref']))
        fld = self.field()
        from board import printed
        h = printed(base)
        if fld is None or h not in fld.tiles:
            return self.skip('整备基地是否处于未被抵消的敌 ZOC（15.1 C）未核：没有覆盖该基地的区域资料', critical=True)
        # 4.5a H 可抵消：格内有本方战斗单位时敌 ZOC 不妨碍整备（4.5b）。整备环节没有单位在移动，按静止盘面判。
        fld.static = True
        zoc = fld.zoc(h, a['side'])
        fld.static = False
        if zoc:
            self.defect('{}：基地 {} 处于未被抵消的敌 ZOC（{}），不能整备（15.1 C、4.5a H）'.format(where, h, '、'.join(zoc)))
        self.did('整备基地的敌 ZOC 15.1 C')

    def refit_base(self, a, where, base):
        """基地类型、等级、容量、费用（类型表见 refit_rules.py），以及此前批次的同阶段整备。返回类型结果或 None。"""
        import refit_rules
        table, source = refit_rules.types(self.ctx, self.rules)
        kind, bad = refit_rules.classify(self.f.board, base, table, source)
        for d in bad:
            self.defect('{}：{}'.format(where, d))
        if kind:
            if kind['level'] != a['level']:
                self.defect('{}：基地等级为 {}，不是 {}'.format(where, kind['level'], a['level']))
            cap, lv = kind.get('capacity'), kind['level']
            per = kind['spec'].get('per_level')
            if cap is not None and not isinstance(kind['spec'].get('capacity'), int) and isinstance(per, int) and \
                    isinstance(a['level'], int) and a['level'] < lv:
                cap, lv = per * a['level'], a['level']          # 执行器按提案等级限量，取较严者
            if cap is not None and len(a['ids']) > cap:
                self.defect('{}：{} 级{}最多整备 {} 架（{}）'.format(where, lv, kind['type'], cap, kind['ref']))
            if 'cost_T' in kind:
                self.refit_cost = dict(getattr(self, 'refit_cost', {}), **{a['event']: kind['cost_T']})
            self.did('整备基地类型 {}（{}）'.format(kind['type'], source))
        if not self.f.execlog:
            self.skip('没有执行账，同一基地本阶段此前批次是否已整备（15.1 A）未核')
        else:
            bad, _ = refit_rules.prior(self.f.execlog, self.f.board, self.clock, base,
                                       l0.events(self.report.get('batch') or []))
            for d in bad:
                self.defect('{}：{}'.format(where, d))
            self.did('跨批整备限次 15.1 A（执行账）')
        return kind

    # 参数单 ----------------------------------------------------------------
    def order_prior_mp(self, state, batch):
        """参数单的已用 MP 原本只取上一检查点的 field.mp；原生批次不带 field，本环节此前的原生移动会漏掉。
        执行账能核出时取两者较大者。核不出时维持检查点读数（结算器执行时同样按它逐步复核）。"""
        if self.replay or not hasattr(self.f.execlog, 'db') or \
                not any(t.get('op') in ('move', 'overrun') for t in batch.get('tasks', [])):
            return
        import segment_mp
        prior = segment_mp.used(self.f.execlog, self.snapshot, self.ctx, self.clock)
        if not prior['known']:
            return
        mp = state.setdefault('mp', {})
        for k, n in prior['mp'].items():
            mp[k] = max(mp.get(k, 0), n)
        self.did('同一环节此前批次已用 MP（执行账复算，批次 {}）'.format(prior['batches'] or '无'))

    def order(self, batch):
        for side in batch['authority']:
            if side not in self.authority:
                self.defect('参数单的 authority 含未获授权的一方：' + side)
        pending = self.f.previous.get('pending')
        if 'answer' in batch:
            if not pending:
                return self.defect('盘面没有待决事项，不能提交 answer')
            who = pending.get('side', pending.get('actor'))
            if who not in self.authority:
                self.defect('待决属于 {}，不能代为答复'.format(who))
            if isinstance(pending.get('choices'), list) and batch['answer'] not in pending['choices']:
                self.defect('answer 不在待决给出的选项内')
            self.did('待决与续接')
            if pending.get('key') == 'defense_supply' and isinstance(batch['answer'], dict):
                self.answered_defense(pending, batch['answer'])
            return
        if pending:
            return self.defect('盘面有待决事项，须先答复，不能下新任务')
        if not self.ctx.get('profile'):
            return self.defect('参数单的核算需要与当前剧本一致的区域资料 profile，未提供')
        from field_ops import Field, distance
        profile = read(self.ctx['profile'])
        state = json.loads(json.dumps(self.f.previous.get('field', {})))
        for k in ('queue', 'summary', 'next'):
            state.pop(k, None)
        self.order_prior_mp(state, batch)
        ledger = state.pop('modes', None) or self.f.previous.get('modes')
        fld = Field(self.f.board, profile, state)
        fld.refresh()
        import modes
        modes.attach(fld, ledger, self.clock.get('sop'))
        used_mp, used_T, fired, hit, fought = {}, {}, set(state.get('fired', [])), set(state.get('barraged', [])), \
            set(state.get('attacked', []))
        actor = None
        for i, t in enumerate(batch['tasks']):
            op, where = t['op'], '任务 #{} {}'.format(i, t['op'])
            if op == 'initiative':          # 双方各掷骰，由胜方选择；不属于任何一方的行动
                self.window(op, 'task_windows', None)
                if self.clock.get('first'):
                    self.defect(where + '：本回合先手已定，不得重判')
                continue
            actor = self.window(op, 'task_windows')
            if actor is None:
                continue
            if actor not in batch['authority']:
                self.defect('{}：本环节由 {} 行动，不在 authority 内'.format(where, actor))
            if i:
                self.skip('{}：排在其他任务之后，前序骰结果可能改变盘面。这里按起点盘面核前提，执行时由结算器逐步复核'
                          .format(where))
            try:
                self.task(fld, distance, profile, t, where, actor, used_mp, used_T, fired, hit, fought)
            except (ValueError, KeyError) as e:
                self.defect('{}：区域资料或盘面不支持这次核算：{}'.format(where, e))
        self.skip('防守方资格、领攻领防、奇袭与 CRT、拦截与防空、分损和退却在结算时逐步产生，不属于执行前核算')

    def pay(self, fld, units, method, n, where, used_T, why, default_hq=None):
        """来源可达且扣除本批已占用和其他事项预留后仍够付。多来源 sources 各自核，任一不足整笔否决。
        付得出时记进 used_T 并返回各笔 [(来源, T, 路径)]；付不出时一笔都不付，返回 None。"""
        import logistics
        import transport_ops
        self.did('补给可达与余额 12.3、12.4、12.5')
        try:
            parts = logistics.payment_parts(method, n, default_hq)
        except ValueError as e:
            return self.defect('{}：{} 的付款方式不成立：{}'.format(where, why, e))
        stock = transport_ops.Stock(used_T, self.__dict__.setdefault('_transport_used', {}), self.held_T())
        paid, short = stock.payable(fld, units, parts, why, (lambda: self.outlook(fld, units, used_T, method)) if why == '进攻补给' else None)
        if short:
            return self.defect('{}：{}'.format(where, short))
        stock.pay(paid)
        return paid

    def internals_now(self, fld):
        """内部储备账：检查点里的，加上本次核算内此前任务动用的。区域资料基线另取（internals.state_of）。"""
        import internals
        if not hasattr(self, '_internals'):
            self._internals = dict(fld.s.get(internals.LEDGER_KEY) or self.f.previous.get(internals.LEDGER_KEY) or {})
        return self._internals

    def outlook(self, fld, units, used_T, method=None):
        import internals
        return internals.outlook(fld, units, used_T, self.internals_now(fld), self.rules, method)

    def auto_stock(self, used_T):
        """自动改用内部储备时看的库存。执行账给别的事项的预留不算图上取不到（12.10a），所以不扣。"""
        import transport_ops
        return transport_ops.Stock(used_T, self.__dict__.setdefault('_transport_used', {}))

    def auto_used(self, where, auto, side):
        """自动改用内部储备已成立：写进结论 auto_internals，默认分法待核的另列未核。"""
        import ground_combat
        self.did('{}：{}'.format(where, auto['text']))
        if auto['needs_ruling']:
            self.skip('{}：{}'.format(where, auto['text']))
        self.__dict__.setdefault('autos', []).append((side, dict(ground_combat.notice(auto), where=where)))


    def options(self):
        """本局已启用的选规（ground_combat.context_options：启动时经用户确认的加上用户声明的）。没有给出即没有启用。"""
        if not hasattr(self, '_options'):
            import ground_combat
            self._options = ground_combat.parse_options(ground_combat.context_options(self.ctx))
        return self._options

    def empty_target(self, op, where):
        """目标格没有敌军：只有本局启用 21.8 Attacking Empties 时普通战斗可以进攻（21.8a 不含突袭）。"""
        o = self.options()
        if '21.8' not in o['enabled']:
            return self.defect(where + '：目标格没有敌军（本局未启用 21.8 Attacking Empties）')
        if op != 'regular':
            return self.defect(where + '：21.8a 进攻空格只在战斗环节进行，不能用突袭')
        self.did('21.8 进攻空格（选规取自 {}）'.format(o.get('source') or '宿主上下文'))
        self.skip(where + '：21.8 空投进攻（21.8c）在结算时核')

    def combat_options(self, fld, h, where):
        """已启用而未实现、会改变地面战斗的选规，以及影响领域未知的选规：执行前就拒绝并写明原因，不等结算器拒绝。"""
        import ground_combat
        try:
            o = self.options()
        except (ValueError, KeyError, OSError) as e:
            self.defect('{}：本局选规资料不成立：{}'.format(where, e))
            return False
        for why in ground_combat.blocking(o, bool(fld.fort(h))):
            self.defect('{}：{}'.format(where, why))
        return True

    def combat_pay(self, fld, keys, method, where, used_T):
        """进攻补给：internal 列出的参战单位用自身内部储备（12.10），其余付图上 SP（12.4、12.10g）。
        图上付不出而规则允许时自动改用内部储备（ground_combat.auto_attack），再照写明 internal 的同一条路核。"""
        import ground_combat
        auto = ground_combat.auto_attack(fld, keys, method, self.limit('attack_T_per_step')['value'], self.auto_stock(used_T),
                                         self.internals_now(fld))
        method = auto['method'] if auto else method
        internal = list(method.get('internal') or [])
        if len(set(internal)) != len(internal) or not set(internal) <= set(keys):
            self.defect(where + '：internal 只能列参战单位且不得重复（12.10d）')
        onmap = [k for k in keys if k not in internal]
        has_src = 'source' in method or 'sources' in method
        if not onmap and has_src:
            self.defect(where + '：全部参战单位用内部储备，不应再给图上来源 source/sources')
        if onmap:
            steps = sum(fld.stats(k)['steps'] for k in onmap)
            if not self.pay(fld, onmap, method, steps * self.limit('attack_T_per_step')['value'], where, used_T, '进攻补给'):
                return                                  # 进攻不成立，不再论其余单位的内部储备
        if internal:
            self.internal_stocks(fld, [k for k in dict.fromkeys(internal) if k in keys], where, used_T, auto)

    def internal_stocks(self, fld, keys, where, used_T, auto=None):
        """按 账本（检查点 internals，缺则区域资料基线）核进攻方内部储备：Exhausted 不能进攻（12.10c），
        状态未知不放行；同一批次内多次动用逐次降级 Full→Low→Exhausted。图上取得到所需 SP 的不能动用（12.10a），
        多步单位取得到的零头照付作废（12.10h）。成立时把作废的记进 used_T，经 used_internal 写明后果。"""
        import ground_combat
        import internals
        led, base = self.internals_now(fld), fld.p.get(internals.LEDGER_KEY, {})
        bad, changes, waste, planned = len(self.bad), [], [], dict(used_T)
        for k in keys:
            st = internals.state_of(led, base, k)
            if st is None:
                self.defect('{}：{} 内部储备状态未知（检查点账本与区域资料基线都没有记录），不能动用（12.10）'.format(where, k))
            elif st == 'exhausted':
                self.defect('{}：{} 内部储备已 Exhausted，无常规补给时不能进攻（12.10c）'.format(where, k))
            else:
                changes.append({'unit': k, 'from': st, 'to': 'low' if st == 'full' else 'exhausted'})
        need = {k: fld.stats(k)['steps'] * self.limit('attack_T_per_step')['value'] for k in keys}
        try:
            waste = ground_combat.probe(fld).internal_eligibility(keys, need, planned)
        except ground_combat.Blind as e:
            self.defect('{}：能否动用内部储备（12.10a）核不出，按证据不足否决：{}'.format(where, e))
        except ValueError as e:
            self.defect('{}：图上取得到所需补给，不能动用内部储备（12.10a）：{}'.format(where, e))
        self.did('内部储备状态 12.10b、12.10c（07.21 账本）')
        self.did('动用内部储备的资格与作废 12.10a、12.10h')
        if len(self.bad) > bad:
            return
        used_T.update(planned)
        led.update({x['unit']: x['to'] for x in changes})
        if auto:
            self.auto_used(where, auto, fld.profiles[keys[0]]['side'])
        self.used_internal(fld, where, changes, waste, auto)

    def defenders(self, fld, t, side):
        """(目标格的守方单位, 这一场守方应付的 T)。12.4：每场 2T，1 RE 以下 1T。"""
        rule, h = self.limit('defense_T'), t.get('target')
        d = t.get('_d') or (fld.group(h, side) if h in fld.tiles else [])
        return d, rule['small_T'] if sum(fld.stats(k)['re'] for k in d) <= rule['small_re'] else rule['value']

    def defense_pay(self, fld, d, n, method, where, used_T):
        """守方写明的付法（不含放弃），条件同结算器的 defense_supply。成立时记账并返回 {paid} 或 {changes, note}，不成立返回 None。
        内部储备：图上够付的不能用（12.10a）；Exhausted 的无补给、半数防守（12.10c）；图上只够付一部分的规则没有写明，待核。"""
        import ground_combat
        import internals
        auto = ground_combat.auto_defense(fld, d, method, n, self.auto_stock(used_T), self.internals_now(fld))
        method = auto['method'] if auto else method
        internal = method.get('internal')
        if not internal:
            paid = Checker.pay(self, fld, d, method, n, where, used_T, '防守补给')       # 报价另行记账，不走它改过的 pay
            return dict(paid=paid) if paid else None
        if sorted(internal) != sorted(d) or 'source' in method or 'sources' in method:
            return self.defect(where + '：守方用内部储备须覆盖全部守方单位，与图上补给混用结算器不支持')
        view = ground_combat.probe(fld)
        got = {k: sum(max(0, free) for _, free in view._onmap(k, used_T).values()) for k in d}
        led, base = self.internals_now(fld), fld.p.get(internals.LEDGER_KEY)
        states = {k: internals.state_of(led, base, k) for k in d}
        if max(got.values()) >= n:
            return self.defect('{}：守方在图上取得到所需的 {}T，不能动用内部储备（12.10a）'.format(where, n))
        if max(got.values()):
            return self.defect('{}：补给不足：守方在图上只取得到 {}，够不上所需的 {}T；后果：能否再用内部储备、零头是否作废，'
                               '12.10g、12.10h 没有写明，待核'.format(where, '、'.join('{} {}T'.format(k, x) for k, x in got.items()), n))
        if None in states.values():
            return self.defect('{}：守方内部储备状态未知，不能动用（12.10）：{}'.format(where, '、'.join(k for k in d if states[k] is None)))
        changes = [{'unit': k, 'from': x, 'to': 'low' if x == 'full' else 'exhausted'} for k, x in states.items() if x != 'exhausted']
        empty = [k for k, x in states.items() if x == 'exhausted']
        led.update({x['unit']: x['to'] for x in changes})
        note = '；'.join(([internals.use_text(changes)] if changes else []) +
                        (['、'.join(empty) + ' 已 Exhausted，无战斗补给、半数防守（12.10c）'] if empty else []))
        self.did('{}：守方{}'.format(where, note))
        if auto:
            self.auto_used(where, auto, fld.profiles[d[0]]['side'])
            return dict(changes=changes, note=note + '。' + auto['text'], auto=True)
        return dict(changes=changes, note=note)

    def answered_defense(self, pending, method):
        """停在守方选补给时，答复的付法按停下来的盘面核付不付得出。资料不够时由结算器核。"""
        state = json.loads(json.dumps(self.f.previous.get('field') or {}))
        queue = state.pop('queue', None)
        if not queue or not self.ctx.get('profile'):
            return self.skip('守方答复的付款余量没有区域资料或续接任务可核，由结算器核')
        for k in ('summary', 'next', 'modes'):
            state.pop(k, None)
        from field_ops import Field
        try:
            fld = Field(self.f.board, read(self.ctx['profile']), state)
            fld.refresh()
            side = pending.get('side', pending.get('actor'))
            d, n = self.defenders(fld, queue[0], side)
            if d:
                self.defense_pay(fld, d, n, method, '待决任务 ' + queue[0]['op'], {})
        except (ValueError, KeyError) as e:
            self.defect('守方答复的付款核不出，按证据不足否决：{}'.format(e))

    def defense_decided(self, fld, t, where, side, used_T):
        """批次 decisions 里由有权方写明了守方付法时，与报价、结算器同样核付不付得出。没写明的由结算器停下来问。"""
        batch = self.report.get('batch') or {}
        method = (batch.get('decisions', {}).get(side) or {}).get('defense_supply') if side in batch.get('authority', ()) else None
        if isinstance(method, dict):
            d, n = self.defenders(fld, t, side)
            if d:
                self.defense_pay(fld, d, n, method, where, used_T)

    def used_internal(self, fld, where, changes, waste, auto=None):
        """内部储备动用成立。waste 为照付作废的图上补给 [(单位, 来源, hq, T)]，auto 为自动改用的说明。quote.py 在这里记账。"""
        import internals
        n = sum(x[3] for x in waste)
        self.did('{}：{}{}'.format(where, internals.use_text(changes), '；图上取得到的 {}T 照付作废（12.10h）'.format(n) if n else ''))

    def fuel(self, fld, keys, t, where, used_T, profile):
        needy = [k for k in keys if fld.stats(k)['mobility'] != 'leg' and not fld.stats(k)['state'].get('fueled')
                 and k not in fld.s.get('fuel', [])]
        if not needy:
            return
        if 'fuel' not in t:
            return self.defect('{}：{} 需要燃油，任务没有给 fuel 来源（12.5a）'.format(where, '、'.join(needy)))
        method = t['fuel']
        import logistics
        try:
            logistics.fuel_method(method)
        except ValueError as e:
            return self.defect('{}：燃油付款方式不成立：{}'.format(where, e))
        if method.get('fuel_hq'):
            return self.fuel_by_hq(fld, needy, method, where, used_T, profile)
        if method.get('formation'):
            members = profile.get('formations', {}).get(method['formation'], [])
            if not set(needy) <= set(members):
                self.defect(where + '：需油单位不全属于所给编队')
            paid = self.pay(fld, members or needy, method, self.limit('formation_fuel_T')['value'], where, used_T, '编队燃油')
        else:
            members = []
            paid = self.pay(fld, needy, method, self.limit('unit_fuel_T')['value'] * len(needy), where, used_T, '单枚燃油')
        if paid:
            fld.s.setdefault('fuel', []).extend(needy + members)        # 本阶段有效，同批之后的任务不再付（12.5c）

    def fuel_by_hq(self, fld, needy, method, where, used_T, profile):
        """12.5c B、12.5e：HQ 法。未加油的 HQ 付 1 SP，本批内同一 HQ 只付一次；只覆盖 HQ 本身和投送范围内的独立单位。"""
        import logistics
        hq = method['fuel_hq']
        if hq not in fld.profiles or fld.profiles[hq]['kind'] != 'hq':
            return self.defect('{}：{} 不是区域资料里的 HQ（12.5c B）'.format(where, hq))
        covered, refused = logistics.hq_fuel_cover(fld, hq, needy, profile.get('formations'))
        for k, why in refused:
            self.defect('{}：{} 不能用 HQ 法加油：{}'.format(where, k, why))
        paid = self.__dict__.setdefault('_hq_fueled', set())
        if not fld.unit(hq)['state'].get('fueled') and hq not in paid:
            if 'source' not in method and 'sources' not in method:
                return self.defect('{}：{} 尚未加油，HQ 法须给付 1 SP 的来源（12.5c B）'.format(where, hq))
            if not self.pay(fld, [hq], method, self.limit('hq_fuel_T')['value'], where, used_T, 'HQ 燃油', default_hq=hq):
                return
            paid.add(hq)
        fld.s.setdefault('fuel', []).extend(covered)
        self.did('HQ 法燃油 12.5c B、12.5e')
        self.skip(where + '：HQ 每阶段只能从一个位置投送燃油（12.5e），执行前按起点位置核，移动后的位置由结算器复核')

    def in_trace(self, fld, k, side, profile):
        """该单位此刻能否取得补给线：任一认证来源，直取或经一个可用的 HQ 转投（12.6）。"""
        hqs = [None] + [q for q, v in fld.profiles.items() if v['side'] == side and v['kind'] == 'hq'
                        and fld.loc(q) in fld.tiles and fld.stats(q)['throw'] and not fld.stats(q)['dg']]
        return any(fld.supply(k, src, hq, True)['reachable'] for src in profile.get('trace', {}).get(side, []) for hq in hqs)

    def supply_check(self, fld, profile, t, where, actor, h, used_T):
        """补给检查（12.6、12.8a）与内部储备恢复（12.10e）的执行前核算，与 resolve.do_supply 同口径。"""
        import supply_trace
        import internals
        keys = fld.group(h, actor) if h in fld.tiles else []
        if not keys:
            return self.defect(where + '：目标格没有本方单位')
        s = supply_trace.trace_status(fld, keys, actor)
        if s['status'] is None:
            self.defect('{}：{} 的补给线未知（12.6）：{}，不得宣判断补'.format(where, h, '；'.join(s['reasons'])))
        base = profile.get(internals.LEDGER_KEY)
        led = ((getattr(fld, 's', None) or {}).get(internals.LEDGER_KEY)
               or (getattr(self.f, 'previous', None) or {}).get(internals.LEDGER_KEY) or {})
        cands = [k for k, v in fld.profiles.items() if v['side'] == actor and v['kind'] in internals.COMBAT_KINDS
                 and fld.loc(k) in fld.tiles]
        unknown = [k for k in cands if internals.state_of(led, base, k) is None]
        need = [k for k in cands if internals.state_of(led, base, k) in internals.MARKED]
        if unknown and base is not None and t.get('eat') and s['status'] is False:
            self.defect('{}：内部储备状态未知（{}），不能确认恢复（12.10e A 优先）是否占用吃补给所需的 SP'.format(
                where, '、'.join(sorted(unknown))))
        if need or unknown:
            self.skip('{}：内部储备恢复（12.10e）在结算时先于吃补给执行，扣款与恢复次序（不足时由 {} 给 recovery_order）由结算器核'
                      .format(where, actor))
        if need and (not unknown or base is None):
            self.recover_first(fld, need, led, base, actor, where, used_T)
        if s['status'] is False and t.get('eat'):       # 数额同 resolve.do_supply，从恢复（12.10e A）之后的余量里付
            self.pay(fld, keys, t['eat'], int(math.ceil(sum(fld.stats(k)['re'] for k in keys) / 2.)), where, used_T, '吃补给')
        self.did('补给检查与内部储备恢复次序 12.6、12.8a、12.10e')

    def recover_first(self, fld, need, led, base, side, where, used_T):
        """12.10e A：恢复优先于吃补给，先从 used_T 这本账里扣掉。每方每阶段一次；次序还没给时付多少未定，不扣。"""
        import ground_combat
        import internals
        done = fld.s.setdefault(internals.RECOVERY_KEY, {})
        if side in done:
            return
        done[side] = dict(side=side, status='checked')
        units = [dict(id=k, steps=fld.stats(k)['steps'], re=fld.stats(k)['re'], internal=internals.state_of(led, base, k)) for k in need]
        try:
            sources = internals.onmap_sources(fld, need, used_T)
        except ground_combat.Blind as e:
            return self.skip('{}：内部储备恢复（12.10e）要付多少核不出：{}'.format(where, e), critical=True)
        batch = self.report.get('batch') or {}
        order = (batch.get('decisions', {}).get(side) or {}).get(internals.ORDER_KEY) if side in batch.get('authority', ()) else None
        res = internals.recovery(units, sources, rules=self.rules, actor=side)
        if res['status'] == 'pending' and isinstance(order, list) and sorted(order, key=str) == sorted(need):
            res = internals.recovery(units, sources, rules=self.rules, order=list(order), actor=side)
        for p in res['payments']:
            used_T[p['account']] = used_T.get(p['account'], 0) + p['amount']
        if res['payments']:
            fld.s[internals.LEDGER_KEY] = internals.apply(led, res, base)

    def breakout(self, fld, distance, profile, t, where, actor, keys):
        """12.8e：自愿；须为断补的战斗单位、印刷 MA 至少 1；非首回合断补须有通路并在 15 格内有处于补给线的友军。
        补给线按 supply_trace.trace_status 三值判定，与 resolve.traced 一致：找到路径即有补给，
        找不到且网络未认证（或有未归类算子、未知延补队）为未知，按证据不足否决。"""
        import supply_trace

        def traced(k):
            s = supply_trace.trace_status(fld, [k], actor)
            if s['status'] is None:
                self.defect('{}：{} 是否处于补给线未知（12.6）：{}，按证据不足否决'.format(where, k, '；'.join(s['reasons'])))
            return s['status']
        if not profile.get('breakout', {}).get(actor):
            self.defect(where + '：区域资料没有给出突围成功单位的暂存位置 breakout')
        combat = [k for k, v in fld.profiles.items() if v['side'] == actor and v['kind'] in ('ground', 'hq', 'gun')
                  and fld.loc(k) in fld.tiles]
        friends = None
        reach = self.limit('breakout_range')['value']
        import breakout_rules
        sure = breakout_rules.area_certified(profile, actor)
        for k in keys:
            if breakout_rules.is_transport(fld.profiles, k):         # 首回合断补时运输点也可突围，每点一骰
                from actions import Plan as _Plan
                bad = breakout_rules.transport_problem(fld, k, actor, bool(t.get('first_turn')), profile,
                                                       t.get('points', {}).get(k) if isinstance(t.get('points'), dict) else None,
                                                       callable(getattr(_Plan, 'split_transport', None)))
                if bad:
                    self.defect('{}：{}{}'.format(where, '（未知，按证据不足否决）' if bad[0] != 'rule' else '', bad[1]))
                continue
            if k not in combat or fld.profiles[k]['move'][2] < 1:
                self.defect('{}：{} 不是印刷 MA 至少为 1 的在图战斗单位'.format(where, k))
                continue
            st = traced(k)
            if st is None:
                continue
            if st:
                self.defect('{}：{} 仍有补给线，不能突围'.format(where, k))
            if t.get('first_turn'):
                if k not in profile.get('first_oos', []):
                    self.defect('{}：{} 的首回合断补没有在区域资料 first_oos 里认证'.format(where, k))
                continue
            if friends is None:
                friends = [j for j in combat if j not in keys and traced(j)]
            start = fld.loc(k)
            if not any(distance(start, fld.loc(j)) <= reach for j in friends):
                outside = None if sure else breakout_rules.unmapped_within(fld, start, reach)
                if outside:
                    self.defect('{}：{} 的 {} 格内有资料外的格 {}，是否有处于补给线的友军未知（12.8e B），按证据不足否决'
                                .format(where, k, reach, outside))
                else:
                    self.defect('{}：{} 的 {} 格内没有处于补给线的友军战斗单位（12.8e B）'.format(where, k, reach))
            mob = fld.profiles[k]['move'][3]
            foe = [s for s in self.sides if s != actor][0]
            seen, todo = {start}, [start]
            while todo:
                h = todo.pop()
                for v in fld.edges[h]:
                    if v in seen or fld.group(v, foe) or (mob == 'truck' and fld.zoc(v, actor)):
                        continue
                    if math.isfinite(fld.cost(h, v, mob, side=actor, allmp=1)):
                        seen.add(v)
                        todo.append(v)
            if not any(fld.loc(j) in seen for j in friends):
                edge = None if sure else breakout_rules.open_border(fld, seen)
                if edge:
                    self.defect('{}：{} 的通路可能经 {} 走出区域资料，有无通路未知（12.8e A），按证据不足否决'
                                .format(where, k, edge))
                else:
                    self.defect('{}：{} 到处于补给线的友军没有通路（12.8e A）'.format(where, k))
        self.did('突围资格 12.8e')
        self.skip(where + '：突围掷骰和返回回合在结算时产生；返回日期须由调度器按检查点 returns 用 breakout_rules.arrival_records 登记到期事项')


    def mode_change(self, fld, k, t, where):
        import modes
        if fld.modes is None:
            if t['mode'] in modes.MARKED:
                return self.defect('{}：区域资料没有 mode_markers，预备和战略模式无法记账与核对标志（5.4a）'.format(where))
            if 'mode' not in fld.unit(k)['state']:
                return self.defect('{}：{} 没有另一面可换（5.5c）'.format(where, k))
            fld.unit(k)['state']['mode'] = t['mode']
            return
        face, why = modes.entry_reasons(fld, k, t['mode'], t.get('orient'))
        if k in fld.s.get('mode_changed', []):
            why.append('{} 本移动阶段已换过模式（5.4 于开始移动时换一次）'.format(k))
        for w in why:
            self.defect('{}：{}'.format(where, w))
        if why:
            return
        modes.record(fld, k, t['mode'], face, modes.status(fld, k)['mode'])
        if 'mode' in fld.unit(k)['state']:
            fld.unit(k)['state']['mode'] = face
        fld.s.setdefault('mode_changed', []).append(k)
        self.did('换模式的前提 5.4、5.7、5.8')

    def mode_end(self, fld, keys, path, where, actor, profile):
        """战略模式不进敌 ZOC、终点可追补给线（5.8a、5.8b）；预备终点无刺猬阵（5.7g）、标志上限（5.4a）。"""
        import modes
        if fld.modes is None or not keys:
            return
        end = path[-1] if path else fld.loc(keys[0])
        placed = getattr(self, '_reserve_placed', {})
        self._reserve_placed = placed
        for k in keys:
            x = fld.stats(k)
            if x.get('mode_known') is False:
                self.defect('{}：{} 的模式未知：{}'.format(where, k, x.get('mode_why')))
                continue
            for w in modes.path_reasons(fld, k, path):
                self.defect('{}：{}'.format(where, w))
            m = x['vmode']
            if m == 'strat':                # 终点可追补给线；找不到且网络未认证时是未知，同样否决
                import supply_trace
                u = fld.unit(k)
                old = u['hex'], u['position']
                u['hex'], u['position'] = end, self.f.board.target(end)[0]
                fld.refresh()
                try:
                    s = supply_trace.trace_status(fld, [k], actor)
                finally:
                    u['hex'], u['position'] = old
                    fld.refresh()
                if s['status'] is None:
                    self.defect('{}：无法确认战略模式的 {} 在终点 {} 可追补给线（5.8b）：{}'.format(
                        where, k, end, '；'.join(s['reasons'])))
                elif not s['status']:
                    self.defect('{}：{} 在战略模式，终点 {} 没有补给线（5.8b）'.format(where, k, end))
            if m == 'reserve' and fld.markers(end, 'Hedgehog'):
                self.defect('{}：{} 在预备模式，不能停在有刺猬阵的 {}（5.7g）'.format(where, k, end))
        side = fld.profiles[keys[0]]['side']
        if any(fld.stats(k).get('vmode') == 'reserve' for k in keys) and not modes.marks(fld, end, 'reserve', side) \
                and end not in placed.get(side, []):
            why = modes.marker_room(fld, side, 1 + len(placed.get(side, [])))
            if why:
                self.defect('{}：{}'.format(where, why))
            placed.setdefault(side, []).append(end)
        self.did('预备与战略模式的移动前提 5.4a、5.7、5.8')

    def mode_combat(self, fld, k, where, what):
        import modes
        if fld.modes is None:
            if self.row and self.row['segment'].startswith(('reaction', 'exploit')):
                self.skip('{}：区域资料没有 mode_markers，预备是否已释放未核（5.7b、7.0a、11.0a）'.format(where))
            return
        for w in modes.combat_reasons(fld, k, what):
            self.defect('{}：{}'.format(where, w))
        self.did('模式与释放资格 5.7、5.8、7.0a、11.0a')

    def release(self, fld, keys, where, actor):
        import modes
        if len(set(keys)) != len(keys) or not keys:
            self.defect(where + '：释放名单为空或有重复')
        for k in dict.fromkeys(keys):
            why = modes.release_reasons(fld, k, actor)
            for w in why:
                self.defect('{}：{}'.format(where, w))
            if not why:
                fld.modes.release(fld.unit(k)['id'], fld.profiles[k]['side'], modes.sop_of(fld), fld.loc(k))
        self.did('预备释放 5.7b')

    def air_move_op(self, fld, t, where, actor, fired, used_T):
        """扫荡、空运、空降、转场（air_missions.precheck）。缺资料是关键未核（待核），不放行也不按零。"""
        import air_missions
        r = air_missions.precheck(fld, t, actor, self.row and self.row['segment'], fired, used_T, self.held_T())
        for d in r['defects']:
            self.defect('{}：{}'.format(where, d))
        for d in r['pending']:
            self.skip('{}：待核，{}'.format(where, d), critical=True)
        for c in r['checked']:
            self.did(c)
        fired.update(t.get('units', []))
        self.skip(where + '：拦截、空战、防空与空降掷骰在结算时产生；反应、进击环节的被运单位按 MA 0 处理（14.9d）')

    def task(self, fld, distance, profile, t, where, actor, used_mp, used_T, fired, hit, fought):
        enemy = [s for s in self.sides if s != actor]
        op, h = t['op'], t.get('target')
        keys = t.get('units', [])
        for k in keys:
            if fld.profiles[k]['side'] != actor:
                self.defect('{}：{} 不属于行动方 {}'.format(where, k, actor))
        foes = fld.group(h, enemy[0]) if enemy and h in fld.tiles and op != 'supply_check' else []
        stack = self.limit('stack_re')['value']
        if op == 'supply_check':
            return self.supply_check(fld, profile, t, where, actor, h, used_T)
        if op == 'breakout':
            return self.breakout(fld, distance, profile, t, where, actor, keys)
        if op == 'release':
            return self.release(fld, keys, where, actor)
        if op in ('sweep', 'air_transport', 'air_drop', 'base_transfer'):
            return self.air_move_op(fld, t, where, actor, fired, used_T)
        if op in ('load', 'unload', 'transport_split', 'rail', 'shipping'):
            import transport_ops
            fld.transport_host = self.ctx.get('transport')
            return transport_ops.precheck(self, fld, t, where, actor, used_mp, used_T)
        if op == 'move':
            if len({fld.loc(k) for k in keys}) != 1:
                self.defect(where + '：一次移动须是同格的一堆')
            if 'mode' in t:
                spec = self.rules['task_windows']['mode_change']
                if self.row and self.row['segment'] not in spec['segments']:
                    self.defect('{}：自愿换模式只能在移动阶段（{}）'.format(where, '5.4'))
                for k in keys:
                    if used_mp.get(k) or fld.s['mp'].get(k) or k in fld.s['spent']:
                        self.defect('{}：{} 已经开始移动，不能再换模式（5.4）'.format(where, k))
                    self.mode_change(fld, k, t, where)              # 之后的路线和 MP 按新的模式算
                self.did('换模式的时机 5.4')
                if all(fld.loc(k) == h for k in keys) and not t.get('path'):
                    return self.mode_end(fld, keys, [], where, actor, profile)      # 只换模式不移动
            ways = fld.route(keys[0])
            self.mode_end(fld, keys, t.get('path') or (ways.get(h) or {}).get('path') or [], where, actor, profile)
            for k in keys:
                x = fld.stats(k)
                way = fld.route(k).get(h)
                if t.get('path'):
                    cost, at = 0, x['hex']
                    for step in t['path']:
                        cost += fld.cost(at, step, x['mobility'], side=actor)
                        at = step
                    if at != h:
                        self.defect(where + '：path 的终点不是 target')
                else:
                    cost = way['mp'] if way else math.inf
                if cost > x['mp_left'] - used_mp.get(k, 0):
                    self.defect('{}：{} 到 {} 需 {} MP，剩 {}'.format(where, k, h, cost, x['mp_left'] - used_mp.get(k, 0)))
                used_mp[k] = used_mp.get(k, 0) + (cost if math.isfinite(cost) else 0)
            if foes:
                self.defect(where + '：目标格有敌军，移动不能进入')
            load = fld.describe(h)['stack_re'] + sum(fld.stats(k)['re'] for k in keys)
            if load > stack:
                self.defect('{}：停留格将达 {} RE，超过 {}（4.8）'.format(where, load, stack))
            self.did('路线、MP 与堆叠 6.0、4.8')
            self.fuel(fld, keys, t, where, used_T, profile)
            return
        if op in ('overrun', 'regular'):
            if not t.get('when') and self.combat_options(fld, h, where) and not foes:
                self.empty_target(op, where)
            steps = 0
            for k in keys:
                x = fld.stats(k)
                steps += x['steps']
                self.mode_combat(fld, k, where, op)
                if not (fld.profiles[k].get('capable', True) and x['attack'] > 0):
                    self.defect('{}：{} 不能进攻（4.4）'.format(where, k))
                cost = fld.cost(x['hex'], h, x['mobility'], natural=op == 'overrun', side=actor) \
                    if h in fld.edges.get(x['hex'], {}) else math.inf
                if not math.isfinite(cost):
                    self.defect('{}：{} 与目标不相邻或地形禁入（9.1f）'.format(where, k))
                if op == 'overrun':
                    lim = self.limit('overrun_entry_mp')['value']
                    mp = self.limit('overrun_mp')['value']
                    if cost > lim:
                        self.defect('{}：{} 进入目标格的自然费用 {} 超过 {}（8.1b）'.format(where, k, cost, lim))
                    if x['dg']:
                        self.defect('{}：{} 处于 DG，不能突袭'.format(where, k))
                    if x['mp_left'] - used_mp.get(k, 0) < mp:
                        self.defect('{}：{} 剩余 MP 不足 {}（8.1a）'.format(where, k, mp))
                    used_mp[k] = used_mp.get(k, 0) + mp
                elif k in fought:
                    self.defect('{}：{} 本环节已参加过普通战斗（9.1c）'.format(where, k))
                fought.add(k) if op == 'regular' else None
            self.did('进攻资格与突袭费用 8.1、9.1')
            if op == 'overrun':
                self.fuel(fld, keys, t, where, used_T, profile)
            self.combat_pay(fld, keys, t['supply'], where, used_T)
            if enemy:
                self.defense_decided(fld, t, where, enemy[0], used_T)
            return
        if op == 'naval':
            import fire_branches
            return fire_branches.precheck_naval(self, fld, profile, t, where, actor, fired, hit)
        if op != 'hip_shoot':
            if h in hit:
                self.defect(where + '：该格本阶段已被射击过（10.0e A）')
            hit.add(h)
        for k in keys:
            if k in fired:
                self.defect('{}：{} 本阶段已射击或已出动（10.0e B、14.2e）'.format(where, k))
            fired.add(k)
        if op == 'barrage':
            fire = 0
            fac = t.get('facility')
            if fac:
                import fire_branches
                if fac not in fire_branches.FACILITY_TARGETS:
                    self.defect('{}：炮兵只能对 Air Base 或 Port 做设施射击（10.0c）'.format(where))
            elif not foes:
                self.defect(where + '：目标格没有敌军')
            for k in keys:
                x, g = fld.stats(k), fld.profiles[k]
                if g['kind'] != 'gun' or x['mode'] != 'combat':
                    self.defect('{}：{} 不是处于战斗模式的炮兵（13.4a）'.format(where, k))
                    continue
                self.mode_combat(fld, k, where, 'barrage')
                if not 1 <= distance(x['hex'], h) <= g['range']:
                    self.defect('{}：{} 射程不及（10.1a）'.format(where, k))
                fire += g['fire'] * (.5 if x['dg'] else 1)
            table = self.rules['barrage_cost']
            cost = fire_branches.facility_cost(fire, profile, self.rules) if fac else \
                table['T'][sum(fire > u for u in table['upper'])]
            self.did('炮击资格与收费 10.1')
            self.pay(fld, keys, t['supply'], cost, where, used_T, '炮击补给')
            return
        if not profile.get('flight'):
            self.defect(where + '：区域资料标明当前不可飞行')
        if len(keys) > self.limit('mission_aircraft')['value']:
            self.defect('{}：一次任务最多 {} 架（14.2a）'.format(where, self.limit('mission_aircraft')['value']))
        for k in keys:
            x = fld.stats(k)
            if x['kind'] != 'air' or not x['active']:
                self.defect('{}：{} 不是活跃飞机'.format(where, k))
            elif distance(h, x['hex']) > x['radius']:
                self.defect('{}：{} 航程不及'.format(where, k))
        if op == 'hip_shoot':
            if len(keys) != 1 or fld.profiles[keys[0]].get('nation') not in profile.get('hip', []):
                self.defect(where + '：该航空兵不能执行 Hip Shoot，或不是单机（14.7d 与专规）')
        if op in ('hip_shoot', 'bombing'):
            if t.get('facility'):
                import fire_branches
                try:
                    fire_branches.facility_status(profile, t)
                    self.did('Hip Shoot 打设施 14.7d D')
                except ValueError as e:
                    self.defect('{}：{}'.format(where, e))
            elif not foes and not t.get('when'):
                self.defect(where + '：目标格没有敌军')
            s = t.get('spotter')
            if op == 'hip_shoot' or s:
                ok = s in fld.profiles and fld.profiles[s]['side'] == actor and \
                    fld.profiles[s]['kind'] in ('ground', 'gun', 'hq') and distance(fld.loc(s), h) == 1
                if not ok:
                    self.defect(where + '：观察员须是与目标相邻的本方地面单位（10.0b）')
        self.did('航空任务资格 14.2')


CRITICAL_NOTE = '关键项未核，不得自动落子，须玩家确认或补资料：'


def verdict(bad, unchecked, checked, critical):
    """核算结论。status：pass 通过；reject 有缺陷；verify 只差关键未核项，需玩家确认。
    verify 时 ok 也是 False，defects 列出关键项，没有确认的消费方一律按拒绝处理。"""
    defects = list(bad) + ([] if bad else [CRITICAL_NOTE + c for c in critical])
    return dict(ok=not defects, defects=defects, unchecked=list(unchecked), checked=list(checked),
                critical=list(critical), status='reject' if bad else 'verify' if critical else 'pass',
                by='tool:vassal/check.py')


def confirmed(result, batch, confirmation):
    """玩家对关键未核项的确认是否覆盖这次核算：须是玩家给的、针对同一批次、逐条覆盖全部关键项。
    模型或任何自报字段不能代替。"""
    c = confirmation if isinstance(confirmation, dict) else {}
    return (result.get('status') == 'verify' and not set(result.get('defects', [])) -
            {CRITICAL_NOTE + x for x in result.get('critical', [])} and c.get('by') == 'player' and
            c.get('batch_sha') == l0.digest(batch) and set(result.get('critical', [])) <= set(c.get('critical') or []))


def check(payload, ctx=None, facts=None):
    return Checker(payload, ctx or {}, facts).run()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--context', type=Path, help='核算配置 JSON：side、sides、authority、execlog、source、profile、allow、overrides')
    for k in ('execlog', 'source', 'profile'):
        p.add_argument('--' + k)
    p.add_argument('input', nargs='?', default='-')
    a = p.parse_args()
    raw = sys.stdin.buffer.read() if a.input == '-' else Path(a.input).read_bytes()
    payload = json.loads(raw.decode('utf-8-sig'))
    ctx = load_context(a.context, execlog=a.execlog, source=a.source, profile=a.profile)
    out = check(payload, ctx)
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False) + '\n').encode('utf8'))


if __name__ == '__main__':
    main()
