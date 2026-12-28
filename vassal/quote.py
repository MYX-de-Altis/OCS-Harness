"""正式报价：一个 L0 批次要动用多少补给，以及落子之后与盘面对账。只读，不掷骰，不写文件。Python 3.6+。

  python -B quote.py --context ctx.json quote     < {"instruction": {..., "batch": ..., "snapshot": ..., "clock": ...}}
  python -B quote.py --context ctx.json reconcile < {"instruction": 同一条指令}
  ctx.json 同 check.py（execlog 或 source、profile、side、sides、rules、overrides），另可给 pack（数据包目录）和
  counters（{算子名小写: {kind, values: {move_type}}}，启动交接包登记的印刷数值）

单位一律是 T（1 SP = 4T）。规则数值取自 rules/ocs43.json 与 overrides，算子数值取自区域资料、数据包 counters.json、counters，
库存取自起点存档。选哪种付款方式由批次写明，这里只按规则算它该付多少。
  spend  消耗：燃油 12.5、战斗补给 12.4、炮击 10.1b、整备 15.1、吃补给 12.8a、内部储备恢复 12.10e、作废的图上补给 12.10h，
         以及原生 spend 写明的数额
  move   调拨：装卸 13.2f、铁路 13.3、海运 19.0、空运空降 14.9，以及原生 transfer
  算不出的项列进 unpriced，整份 status=partial，不给总额（known 只是已算出的部分）。没有依据的项从不记 0：
  记 0 的项都在 items 里，写明不收费的条款。缺表时 needs 写明缺哪张表、该有什么结构。
  bound=true 的项是上限：排在战斗、射击之后或带 when 的任务，执行到它之前可能已经停下。
  取决于选择或骰的项另带 branches：每种可能各付多少、依据哪一条，decided_by 是谁或什么决定。T 取其中最大的，只作占用额度的上限，
  不代表替谁选了哪一种。range 是整份的最小到最大。
  others 是对方付的（如守方的战斗补给），不进本方总额。没有给出 side 时以本环节行动方为本方。
  补给不足、来源不可达、付款写法或内部储备不成立时，那一笔一点也不付：列进 unpriced（status=partial），写明缺多少和规则后果，
  不进数额。参数单与原生动作、付款与运输都是这样，说明与 check.py、结算器同一句。任何数额都不超过盘面上取得到的补给。
  动用内部储备成立时数额只有真实付出的图上补给，items 的“内部储备”一项另带 internals（单位由什么变为什么）和 note。
  进攻补给付不出而规则允许时自动改用内部储备：那一项标 auto=true，整份另带 auto_internals（只列本方的），写明哪些单位、怎样变化、
  全部合法分法 options。needs_ruling=true 表示谁付图上补给条文没有写明，用的是默认分法，待核。
  problems 是以上各条，加上与数额无关的其他缺陷；能不能执行由 check.py 判定。
核算规则沿用 check.Checker 的燃油、进攻补给、整备实现，两处数额一致。

答复待决（参数单的 answer，或 mode=resume 的指令）：从上一检查点的队列接着算。停下之前付过的不再计，已知的答复按答复算，
后面的任务按上限算。批次还没有给出而盘面停在待决时，各种答复都列成分支，标 undecided，宿主拿不到总额。

对账（reconcile）按执行账找到这一批，比三个数：报价、已发布动作里实际收付的 T、起点与终点存档上本方补给总量的差。
缴获与被缴（9.14）由战果决定，不是报价项，单列在 captured，不算不符。
"""
import argparse
import contextlib
import itertools
import json
import math
import re
import sys
from pathlib import Path

import check
import l0
from check import read
from logistics import BUILD_WORD, FUEL_WORD

SCHEMA, RECONCILED = 'ocs.cost_quote/1', 'ocs.cost_reconcile/1'
BY = 'tool:vassal/quote.py'
UNIT = 'T'
RISKY = ('overrun', 'regular', 'barrage', 'hip_shoot', 'bombing', 'naval', 'breakout', 'supply_check', 'sweep', 'air_transport',
         'air_drop', 'base_transfer', 'trainbusting', 'airbase', 'port')      # 有骰或要问人，之后的任务未必执行
AIR_FREE = ('hip_shoot', 'bombing', 'sweep', 'base_transfer', 'trainbusting', 'airbase', 'port')
NOTES = ('note', 'roll', 'lookup', 'checkpoint', 'resume')
FIGHT_OVER = ('attacker', 'defender', 'advance')        # 结算器里进攻补给和防守补给都付过之后的步骤
ORDERS = 5                                      # 恢复次序逐一列举的最多单位数（120 种）
COLUMNS = '1、2、3-4、5-10、11-20、21-40、41-80、81+'
FREE = dict(initiative='2.3', release='5.7b', transport_split='13.2c',
            **dict.fromkeys(AIR_FREE, '12.4、15.1 B：航空任务不付 SP，费用在整备时付'))
REF = {'编队燃油': 'formation_fuel_T', '单枚燃油': 'unit_fuel_T', 'HQ 燃油': 'hq_fuel_T', '进攻补给': 'attack_T_per_step'}
# 13.8d 建造的费用，单位 SP。规则数据 ocs43.json 没有这一项，数值照规则抄录 memory/local/rules.json.gz 的 15.3、16.0b、19.0d
BUILD = dict(base=(1, '15.3', '建造或改良空军基地'), fort=(2, '16.0b', '建造或改良工事'), port=(1, '19.0d', '修复港口损伤'))
STATE_FREE = dict(mode='5.4：换模式不付 SP', active='15.1：转为不活跃不付 SP', fueled='12.5：清除加油标记不付 SP')
BROKEN = (ValueError, KeyError, IndexError, TypeError, OSError, AttributeError)


class QuoteError(ValueError):
    """报不出价。code 供命令行和宿主识别，status=held：补上资料后可以再来。"""
    status = 'held'

    def __init__(self, code, why):
        ValueError.__init__(self, why)
        self.code = code


@contextlib.contextmanager
def reading(pack):
    """按数据包设定盘面读法，用完还原：格网和读法是进程内共用的。"""
    import board
    old = dict(board._ACTIVE)
    try:
        if pack:
            root = str(Path(__file__).resolve().parents[1])
            if root not in sys.path:
                sys.path.append(root)
            from perception.base import Pack
            board.use_pack(Pack(pack))
        yield
    finally:
        board._ACTIVE.update(old)


class Pricer(check.Checker):
    def __init__(self, payload, ctx, facts=None):
        try:
            check.Checker.__init__(self, payload, ctx, facts)
        except BROKEN as e:                             # 存档找得到而读不成盘面：照缺盘面报，不中断
            blank = check.Facts(None, {})
            blank.why = '存档读不成盘面（{}: {}）'.format(type(e).__name__, e)
            check.Checker.__init__(self, payload, ctx, blank)
        self.batch = self.report.get('batch', self.ins.get('batch'))
        self.items, self.unpriced, self.income, self.others = [], [], [], []
        self.me = self.ctx.get('side') or self.actor()
        self.bound = False                              # 正在算的任务未必会执行到
        self.answers, self.undecided = {}, False        # 正在算的任务已有的答复；待决还没有答复

    # 记账 ------------------------------------------------------------------
    def put(self, where, what, bucket, n, source=None, ref='', at=None, side=None, **more):
        row = dict(dict(where=where, what=what, bucket=bucket, T=n, source=source, ref=ref, bound=self.bound,
                        at=list(at) if at else None), **more)
        if side and self.me and side != self.me:
            self.others.append(dict(row, side=side))
        else:
            self.items.append(row)

    def free(self, where, what, ref, side=None):
        self.put(where, what, 'spend', 0, ref=ref, side=side)

    def lack(self, where, what, why, side=None, **more):
        """算不出。对方的费用算不出不影响本方这份报价是否完整。"""
        if side and self.me and side != self.me:
            self.others.append(dict(where=where, what=what, T=None, why=why, side=side))
        else:
            self.unpriced.append(dict(dict(where=where, what=what, why=why), **more))

    def fork(self, where, what, bucket, options, by, ref, source=None, at=None, side=None):
        """数额取决于选择或骰。options 是 [(条件, T, 条款)]，按最大的一种占额度，各种都列出。"""
        rows = [dict(when=w, T=n, ref=r) for w, n, r in options]
        self.put(where, what, bucket, max(r['T'] for r in rows), source, ref, at, side,
                 **dict(bound=True, min_T=0 if self.bound else min(r['T'] for r in rows), branches=rows, decided_by=by,
                        after_risk=self.bound))

    def said(self, side, key):
        """这个选择是否已经作出：待决的答复、以前答过的，或批次 decisions 里由有权方写明的。返回 (有没有, 值)。"""
        if key in self.answers:
            return True, self.answers[key]
        own = (self.batch or {}).get('decisions', {}).get(side) or {} if isinstance(self.batch, dict) else {}
        return (True, own[key]) if key in own and side in self.batch.get('authority', ()) else (False, None)

    def noted(self, fn, *args):
        """调用 check.py 的一步，返回它新报的缺陷。"""
        n = len(self.bad)
        try:
            fn(*args)
        except BROKEN as e:
            self.defect('{}: {}'.format(type(e).__name__, e))
        return self.bad[n:]

    def pay(self, fld, units, method, n, where, used_T, why, default_hq=None):
        got = []
        new = self.noted(lambda: got.append(check.Checker.pay(self, fld, units, method, n, where, used_T, why, default_hq)))
        if not got:                                     # 盘面资料缺项，取不取得到核不出，不等于不足
            got.append(self.unproved(fld, method, n, used_T, default_hq))
            self.__dict__.setdefault('_unproved', set()).update(new)
        if not got[0]:
            return self.short(where, why, new)
        ref = self.rules['limits'][REF[why]]['ref'] if why in REF else dict(炮击补给=self.rules['barrage_cost']['ref']).get(why, '12.8a')
        for src, amount, _ in got[0]:
            self.put(where, why, 'spend', amount, src, ref, fld.unit(src)['position'], fld.profiles[src]['side'])
        return got[0]

    def unproved(self, fld, method, n, used_T, default_hq):
        """取补给路径核不出时：来源存量够付的，按规则费用计，缺项已写进 problems，准入照样否决；存量不够的返回 None，不给数。"""
        import logistics
        import transport_ops
        stock = transport_ops.Stock(used_T, self.__dict__.setdefault('_transport_used', {}), self.held_T())
        try:
            parts = logistics.payment_parts(method, n, default_hq)
            if any(src not in fld.profiles or stock.room(fld, src) < amount for src, _, amount in parts):
                return None
        except BROKEN:
            return None
        paid = [(src, amount, None) for src, _, amount in parts]
        stock.pay(paid)
        return paid

    def short(self, where, what, new):
        """这一笔付不出或不成立：不给数。new 是刚报的缺陷。不分哪一方付：付不出时整批都落不下去。"""
        head = where + '：'
        self.lack(where, what, '；'.join(x[len(head):] if x.startswith(head) else x for x in new) or '同上，付不出')

    def used_internal(self, fld, where, changes, waste, auto=None):
        """combat_pay 核过内部储备之后：写明单位变成什么，作废的图上补给计入数额。自动改用的另标 auto。"""
        import internals
        side = self.actor()
        self.put(where, '内部储备', 'spend', 0, ref='12.10、12.10b', side=side, internals=changes,
                 note=auto['text'] if auto else internals.use_text(changes), **({'auto': True} if auto else {}))
        for k, src, _, n in waste:
            self.put(where, '作废的图上补给', 'spend', n, src, '12.10h', fld.unit(src)['position'], side)

    # 入口 ------------------------------------------------------------------
    def price(self):
        try:
            self._price()
        except BROKEN as e:
            self.lack('批次', '全部', '报价中断：{}: {}'.format(type(e).__name__, e))
        finally:
            if self.owned:
                self.f.close()
        return self.result()

    def _price(self):
        if self.batch is None:
            self.batch = resumed(self.ins, self.f.previous, self.ctx)
        if self.batch is None and self.f.board is not None and self.f.previous.get('pending'):
            self.undecided = True
            return self.price_order()
        if self.batch is None:
            return self.lack('批次', '全部', '没有给出批次')
        bad = l0.validate(self.batch)
        if bad:
            return self.lack('批次', '全部', '批次结构不成立：' + '；'.join(bad[:3]))
        if self.f.board is None:
            return self.lack('批次', '全部', '没有起点盘面，指纹 {}：{}'.format(self.snapshot, self.f.why))
        if l0.kind(self.batch) == 'native':
            self.price_native()
        else:
            self.price_order()

    def result(self):
        total = {b: sum(x['T'] for x in self.items if x['bucket'] == b) for b in ('move', 'spend')}
        partial = bool(self.unpriced)
        ops = sorted({a['action'] for a in self.batch if a['action'] not in NOTES} if isinstance(self.batch, list) else
                     {t.get('op') for t in (self.batch or {}).get('tasks', [])} - {None})
        if self.undecided or isinstance(self.batch, dict) and 'answer' in self.batch:
            ops = ['answer'] + sorted({t.get('op') for t in (self.f.previous.get('field') or {}).get('queue', [])} - {None})
        out = dict(schema=SCHEMA, status='partial' if partial else 'complete', by=BY, unit=UNIT, operation='+'.join(ops) or 'note',
                   items=self.items, unpriced=self.unpriced, others=self.others, income=self.income, problems=list(self.bad), basis=self.basis(),
                   batch_sha=l0.digest(self.batch) if self.batch is not None else None)
        autos = [x for side, x in self.__dict__.get('autos', ()) if not self.me or side == self.me]
        if autos:
            out['auto_internals'] = autos
        if self.undecided:
            out['undecided'] = self.f.previous['pending']
        if partial:
            return dict(out, known=total)
        low = {b: sum(x.get('min_T', 0 if x['bound'] else x['T']) for x in self.items if x['bucket'] == b) for b in total}
        return dict(out, range={b: [low[b], total[b]] for b in total}, reserve={UNIT: total['move'] + total['spend']}, move={UNIT: total['move']}, spend={UNIT: total['spend']},
                    bound_T=sum(x['T'] for x in self.items if x['bound']), at_risk_T=sum(x.get('at_risk_T', 0) for x in self.items))

    def basis(self):
        import execlog
        rules = Path(self.ctx.get('rules') or check.RULES)
        profile, pack = self.ctx.get('profile'), self.ctx.get('pack')
        out = dict(snapshot=self.snapshot, clock=self.clock, rules=dict(name=rules.name, sha256=execlog.sha(rules)),
                   overrides=sorted(self.ctx.get('overrides') or {}), profile=None, pack=None)
        if profile and Path(profile).is_file():
            out['profile'] = dict(name=Path(profile).name, sha256=execlog.sha(profile))
        if pack:
            out['pack'] = dict(id=read(Path(pack) / 'pack.json').get('id'), sha256=execlog.sha(Path(pack) / 'pack.json'))
        return out

    # 原生动作列表 ----------------------------------------------------------
    def price_native(self):
        stock, balance, modes, fueled, refueled = {}, {}, {}, set(), []
        worded = lambda word: sum(a['amount_T'] for a in self.batch if a['action'] == 'spend' and word.search(a.get('purpose') or ''))
        fuel, build = worded(FUEL_WORD), worded(BUILD_WORD)
        fights, guns, paid = [], [], 0
        needy, works = [], []
        reserved, drawn = self.reservations(stock), []
        for a in self.batch:
            op, where, moved = a['action'], '动作 ' + a['event'], False
            if op in ('spend', 'transfer'):
                moved = self.draw(a, where, a.get('purpose') or ('支出' if op == 'spend' else '调拨'), 'spend' if op == 'spend' else 'move',
                                  a['amount_T'], '批次写明的数额', stock, balance, drawn)
                word = a.get('purpose') or ''
                paid += a['amount_T'] if op == 'spend' and not FUEL_WORD.search(word) and not BUILD_WORD.search(word) else 0
            if op == 'receive' or moved and op == 'transfer':       # 没有调拨成的不算到达
                self.noted(self.move_T, a['side'], a['destination'], a['amount_T'], stock, balance, where)
            if op == 'receive':
                self.income.append(dict(where=where, T=a['amount_T'], note='到达数额由批次写明，没有与到达表核对'))
            elif op == 'refit':
                self.price_refit(a, where, stock, balance, drawn)
            elif op == 'set_state':
                if a['state'] == 'mode':
                    modes[a['id']] = a['value']
                elif a['state'] == 'fueled' and a['value'] is True:
                    refueled.append((where, a['id']))
                elif a['state'] == 'active' and a['value'] is True:
                    self.lack(where, '整备', '直接把飞机改为活跃，没有经 refit 付费（15.1 B）')
                works += self.native_state(a, where)
            elif op == 'marker':
                works += self.native_marker(a, where)
            elif op in ('phase', 'cleanup'):
                self.free(where, op, '2.3：阶段推进和清理不付 SP')
            elif op == 'move':
                needy += self.native_fuel(a, where, modes, fueled)
            elif op == 'lookup':
                fights.append(where)
                guns.append(self.gun_T(a['strength']) if a['table'] == 'barrage' else None)
            elif op == 'menu' and 'T' in self.f.board.units.get(a['id'], {}).get('state', {}):
                self.lack(where, '库存', '对补给或运输算子执行右键命令，库存怎样变化核不出')
            elif op == 'menu':
                self.defect('{}：右键命令 {} 代表什么行动认不出，没有核它要不要付费'.format(where, a['command']))
        for key, text in self.into_reserve(balance, reserved):      # 要动预留才付得出的，同铁路、海运一样不给数
            self.defect(text)
            for row in [r for ks, r in drawn if key in ks and r in self.items]:
                self.items.remove(row)
                self.lack(row['where'], row['what'], text)
        self.settle_fuel(needy, refueled, fuel)
        self.settle_works(works, build)
        if fights and paid and None not in guns and paid != sum(guns):
            self.defect('{}：按射击表初始列，炮兵射击应付 {}T，批次写了 {}T（10.1b；航空轰击不付，DG 或设施射击另算）'.format(
                '、'.join(fights), sum(guns), paid))
        if fights and not paid:
            self.lack('、'.join(fights), '战斗或炮击补给', '批次查战果表而没有写明补给支出。航空轰击不付 SP，地面进攻和炮击要付（12.4、10.1b），'
                      '原生动作分不出是哪一种，改交参数单可以核算' +
                      ('。若是炮兵射击，按初始列应付 {}T'.format(sum(guns)) if None not in guns else ''))

    def draw(self, a, where, what, bucket, n, ref, stock, balance, drawn):
        """原生动作从来源扣 n T。付得出才记账，返回成没成。drawn 收 (动到的来源键, 记账行)，核预留用。"""
        got, before = [], dict(balance)
        new = self.noted(lambda: got.append(self.move_T(a['side'], a['source'], -n, stock, balance, where, a)))
        if got != [True]:
            self.short(where, what, new)
            return False
        self.put(where, what, bucket, n, a['source'], ref, self.place(a['source']), a['side'])
        if a['side'] == (self.me or a['side']):
            drawn.append(({k for k, v in balance.items() if before.get(k) != v}, self.items[-1]))
        return True

    def gun_T(self, fire):
        table = self.rules['barrage_cost']
        return table['T'][sum(fire > u for u in table['upper'])]

    def works_kind(self, name):
        """算子名是不是建造对象：工事 fort、空军基地 base、港口损伤 port。按数据包登记的图层认，认不出返回 None。"""
        import board
        f = board.fort()
        if f and name.startswith(f['name']):
            return 'fort'
        for r in board.profile().get('layers') or ():
            if r.get('key') in ('level', 'hits') and 'name' in r and re.search(r['name'], name):
                return dict(level='base', hits='port')[r['key']]
        return None

    def works(self, where, kind, n):
        """13.8d：建造、改良、修复要付费，降级和破坏不付。只在移动阶段进行，别的环节是登记战果。n 是增加的级数或修复的点数。"""
        sp, ref, name = BUILD[kind]
        if n <= 0:
            self.free(where, name, '13.8d：降级和破坏不付 SP')
        elif self.row and self.row['segment'] != 'movement':
            self.free(where, name, '13.8d：建造只在移动阶段，这里按登记战果处理')
        else:
            if n > 1:
                self.defect('{}：一回合只能增加或修复 1 级，这里是 {} 级（{}）'.format(where, n, ref))
            return [(where, name, n * sp * self.rules['T_per_SP'], ref)]
        return []

    def native_state(self, a, where):
        """set_state 要不要付费。返回要付的建造项。"""
        u = self.f.board.units.get(a['id'])
        old = (u or {}).get('state', {}).get(a['state'])
        kind = self.works_kind(u['name']) if u else None
        if a['state'] in ('level', 'hits') and kind and type(old) == int and type(a['value']) == int:
            return self.works(where, kind, (a['value'] - old) * (-1 if kind == 'port' else 1))
        if a['state'] in ('level', 'hits'):
            self.lack(where, '建造', '{} 的 {} 原来是几级读不出，要不要付建造费核不出（13.8d）'.format(a['id'], a['state']))
        elif not (a['state'] in ('active', 'fueled') and a['value'] is True):        # 这两种在别处核
            self.free(where, a['state'], STATE_FREE.get(a['state'], '12.0：登记战果或状态，不是用补给的事项'))
        return []

    def native_marker(self, a, where):
        u = self.f.board.units.get(a.get('id'))
        name = a['type'] if a['operation'] == 'place' else u['name'] if u else ''
        kind = self.works_kind(name)
        if kind and a['operation'] != 'move':
            on = a['operation'] == 'place'
            hits = (u or {}).get('state', {}).get('hits', 1)
            return self.works(where, kind, (-1 if on else hits) if kind == 'port' else (1 if on else -1))
        self.free(where, name or '标志', '12.0：放置、移动、移除标志不是用补给的事项')
        return []

    def settle_works(self, works, paid):
        """建造费由写明用途的 spend 支付，数额已计入。这里只核有没有付、付得对不对。"""
        due = sum(w[2] for w in works)
        if due == paid or not works:
            return
        self.lack('、'.join(w[0] for w in works), '建造', '{}，共应付 {}T，批次{}（13.8d）。支出的 purpose 写“建造”或“修复”{}'.format(
            '；'.join('{} {}T（{}）'.format(name, n, ref) for _, name, n, ref in works), due,
            '写了 {}T'.format(paid) if paid else '没有写明支出',
            '。启用选规 21.11b 时港口修复按现容量减少，数据包没有港口容量，算不出' if any(w[3] == '19.0d' for w in works) else ''))

    def place(self, ref):
        try:
            return self.f.board.target(ref)[0]
        except BROKEN:
            return None

    def price_refit(self, a, where, stock, balance, drawn):
        kinds = []
        new = self.noted(lambda: kinds.append(self.refit_base(a, where, self.f.board.target(a['base'])[0])))
        n = (kinds or [None])[0] and kinds[0].get('cost_T')
        if n is None:
            return self.lack(where, '整备', '整备费用核不出：' + ('；'.join(new) or '基地类型表没有费用'))
        if n != 1:                                      # actions.py 的 refit 固定扣 1T
            return self.lack(where, '整备', '该类基地每次整备 {}T，执行器的 refit 只扣 1T，数额对不上'.format(n))
        self.draw(a, where, '整备', 'spend', n, kinds[0]['ref'], stock, balance, drawn)

    def mobility(self, k, mode):
        """算子 k 的移动类型：leg、truck、track；none 表示不是地面战斗单位，规则上不用油；None 是资料没有登记。"""
        import board
        u = self.f.board.units[k]
        marks = [board.transport_mark(s) for s in board.sides()]
        if u['name'] in board.supply() or board.markers().match(u['name']) or any(m and m in self.f.board.g[k] for m in marks):
            return 'none'                               # 13.2b 运输点从不用油
        rows = []
        fld = self.field()
        if fld is not None and k in fld.ids:
            rows.append(fld.profiles[fld.ids[k]])
        if self.ctx.get('pack'):
            if not hasattr(self, '_printed'):
                from perception.base import Pack
                self._printed = Pack(self.ctx['pack']).get('counters') or {}
            t = self._printed
            entry = next((c for c in (t.get('counters') or {}).values() if c.get('id') == k and c.get('name') == u['name']), None)
            kind = entry['type'] if entry else (t.get('by_name') or {}).get(u['name'])
            rows += [t['types'][kind]] if kind in (t.get('types') or {}) else []
        for r in rows:
            if r['kind'] not in ('ground', 'hq', 'gun'):
                return 'none'
            if mode in r:
                return r[mode][3]
        got = (self.ctx.get('counters') or {}).get(u['name'].casefold()) or {}
        return dict(foot='leg', wheeled='truck', tracked='track').get((got.get('values') or {}).get('move_type'),
                                                                      (got.get('values') or {}).get('move_type'))

    def native_fuel(self, a, where, modes, fueled):
        """12.5a：卡车或履带移动的战斗单位用 MP 之前要付油。返回还没加油的算子。"""
        spec = self.rules['task_windows']['move']
        if self.row and self.row['segment'] not in spec['segments']:
            self.free(where, '燃油', '12.5b：不是移动环节，退却、推进和放置不用油')
            return []
        out, unknown = [], []
        for k in a['ids']:
            u = self.f.board.units.get(k)
            if k.startswith('@') or k in fueled:
                continue
            fueled.add(k)
            if u is None:
                unknown.append(k)
                continue
            kind = self.mobility(k, modes.get(k, u['state'].get('mode', 'combat')))
            if kind in ('none', 'leg') or u['state'].get('fueled'):
                continue
            (out if kind in ('truck', 'track') else unknown).append(k)
        if unknown:
            self.lack(where, '燃油', '没有这些算子的移动类型，是否用油核不出（12.5a）：' + '、'.join(
                self.f.board.units.get(k, {}).get('name', k) for k in unknown))
        elif not out:
            self.free(where, '燃油', '12.5a、13.2b：徒步单位、运输点、飞机和标志不用油，或已加油')
        return out

    def settle_fuel(self, needy, refueled, paid):
        """原生列表的油费由写明用途的 spend 支付，数额已计入。这里只核它够不够这些单位用。"""
        lone = [k for w, k in refueled if k not in needy]
        due = len(set(needy)) * self.limit('unit_fuel_T')['value']
        if not due and not (lone and not paid):
            return
        names = '、'.join(self.f.board.units[k]['name'] for k in needy or lone if k in self.f.board.units)
        if not paid:
            return self.lack('批次', '燃油', '{} 需要付油，批次没有写明燃油支出（spend 的 purpose 写“燃油”，12.5a、12.5c）'.format(names))
        fld = self.field()
        groups = (fld.p.get('formations') or {}).values() if fld is not None else ()
        keys = {fld.ids.get(k) for k in needy} if fld is not None else {None}
        if paid == due or paid == self.limit('formation_fuel_T')['value'] and any(keys <= set(g) for g in groups):
            return
        self.lack('批次', '燃油', '{} 按单枚法应付 {}T，批次写了 {}T。用编队法或 HQ 法时改交参数单核算（12.5c）'.format(names, due, paid))

    # 参数单 ----------------------------------------------------------------
    def price_order(self):
        batch = self.batch or {}
        if not self.ctx.get('profile'):
            return self.lack('批次', '全部', '没有本局的区域资料 profile，参数单的费用算不出')
        from field_ops import Field
        import modes
        profile, pending = read(self.ctx['profile']), self.f.previous.get('pending')
        state = json.loads(json.dumps(self.f.previous.get('field', {})))
        queue = state.pop('queue', None)
        for k in ('summary', 'next'):
            state.pop(k, None)
        ledger = state.pop('modes', None) or self.f.previous.get('modes')
        fld = Field(self.f.board, profile, state)
        fld.refresh()
        modes.attach(fld, ledger, self.clock.get('sop'))
        used, risky, tasks = {}, False, batch.get('tasks', [])
        if self.undecided or 'answer' in batch:
            if not pending:
                return self.lack('批次', '全部', '盘面没有待决事项，答复没有对象')
            if not queue:
                return self.lack('批次', '全部', '待决没有留下要续完的任务（原生批次的待决用 resume，费用由批次写明）')
            t, tasks, risky = queue[0], queue[1:], True
            self.answers = dict(t.get('_answers') or {})
            if not self.undecided:
                self.answers[pending['key']] = batch['answer']
            self.attempt(self.price_front, fld, profile, t, '待决任务 ' + t['op'], used)
            self.answers = {}
        elif pending:
            self.defect('盘面有待决事项，须先答复，不能下新任务')
        for i, t in enumerate(tasks):
            self.bound = risky or bool(t.get('when'))
            self.attempt(self.price_task, fld, profile, t, '{} #{} {}'.format('任务' if not self.answering() else '排队任务', i, t['op']), used)
            risky = risky or t['op'] in RISKY
        self.bound = False

    def answering(self):
        return self.undecided or 'answer' in self.batch

    def attempt(self, fn, fld, profile, t, where, used):
        """算一个任务。中途出错时撤掉它已记的项，整个任务列为未报价。"""
        marks = len(self.items), len(self.others)
        try:
            fn(fld, profile, t, where, used)
        except BROKEN as e:
            del self.items[marks[0]:], self.others[marks[1]:]
            self.lack(where, t['op'], '规则数据、区域资料或盘面不够：{}: {}'.format(type(e).__name__, e))

    def price_front(self, fld, profile, t, where, used):
        """停在待决的任务，从停下的步骤接着算。停下之前付过的不再计。"""
        op, stage = t['op'], t.get('_stage')
        if stage == 'start' or op == 'supply_check' and stage == 'supply':
            return self.price_task(fld, profile, t, where, used)
        if op in ('overrun', 'regular') and stage == 'defend':
            self.free(where, '进攻补给', '9.5b：燃油和进攻补给在停下之前已经付过')
            return self.price_defense(fld, t, where, used)
        if op in ('air_transport', 'air_drop') and t.get('_cargo'):
            return self.price_cargo(fld, t, where, used)
        if op in ('overrun', 'regular') and stage in FIGHT_OVER or op == 'barrage' and stage != 'gun' or op == 'supply_check':
            return self.free(where, op, '9.5b、10.1b、12.10e：费用在停下之前已经付过，分损、选项、推进不付 SP')
        if op in FREE or op in ('naval', 'air_transport', 'air_drop'):
            return self.price_task(fld, profile, t, where, used)
        self.lack(where, op, '结算器停在 {} 这一步，报价工具不知道它之后还付什么'.format(stage))

    def price_cargo(self, fld, t, where, used):
        """14.9、14.10：货物在到达时才从来源堆扣走。被防空打掉的按消耗记，其余调拨。"""
        cargo, me = t['_cargo'], self.actor()
        n, src = cargo['T'], cargo.get('source')
        if not n:
            return self.free(where, t['op'], '14.9：只运单位，不动用补给')
        import air_missions
        short = air_missions.cargo_short(fld, dict(source=src, T=n), used, self.held_T())
        if short:
            return self.no_stock(where, t['op'], short)
        used[src] = used.get(src, 0) + n
        at = fld.unit(src)['position']
        ok, pick = self.said(me, 'cargo_loss')
        lost = pick.get('T', 0) if ok and isinstance(pick, dict) else 0
        lost = lost if type(lost) == int and 0 <= lost <= n else 0
        if lost and '_choices' in t:                    # 没有被防空击中而减载的留在原地
            self.put(where, '防空打掉的货物', 'spend', lost, src, '14.4g', at)
        if n > lost:
            self.put(where, t['op'], 'move', n - lost, src, '14.9、14.10：拦截、防空和空降骰可能使货物受损', at, at_risk_T=n - lost)

    def price_task(self, fld, profile, t, where, used):
        op, keys, h = t['op'], t.get('units', []), t.get('target')
        if op in FREE:
            return self.free(where, op, FREE[op])
        if op == 'naval':
            return self.free(where, op, '10.0e、18.3：舰炮射击不付图上 SP')
        if op in ('move', 'overrun'):
            if 'mode' in t:
                new = []
                for k in keys:
                    new += self.noted(self.mode_change, fld, k, t, where)
                if new:
                    return self.lack(where, '燃油', '换模式不成立，移动类型不定：' + '；'.join(new))
                if op == 'move' and all(fld.loc(k) == h for k in keys) and not t.get('path'):
                    return self.free(where, '换模式', '5.4：只换模式不移动')
            self.price_fuel(fld, keys, t, where, used, profile)
            if op == 'move':
                return
        if op in ('overrun', 'regular'):
            for k in keys:
                fld.stats(k)
            marks = len(self.unpriced)
            new = self.noted(self.combat_pay, fld, keys, t['supply'], where, used)
            new = [x for x in new if x not in self.__dict__.get('_unproved', ())]
            if new and len(self.unpriced) == marks:     # 图上付款的不足已由 pay 列出，这里是内部储备不成立
                self.short(where, '内部储备' if t['supply'].get('internal') else '进攻补给', new)
            why = self.option_gaps(fld, h)
            if why:
                self.lack(where, '进攻补给', '选规可能改变数额：' + '；'.join(why))
            return self.price_defense(fld, t, where, used)
        if op == 'barrage':
            import fire_branches
            fire = sum(fld.profiles[k]['fire'] * (.5 if fld.stats(k)['dg'] else 1) for k in keys)
            n = self.facility_T(fire_branches, fire, profile, where) if t.get('facility') else self.gun_T(fire)
            if n is None:
                return
            return self.pay(fld, keys, t['supply'], n, where, used, '炮击补给')
        if op == 'supply_check':
            return self.price_supply(fld, profile, t, where, used)
        if op == 'breakout':
            self.free(where, op, '12.8e：突围不付 SP')
            for k in keys:
                if fld.unit(k)['state'].get('T'):
                    self.price_load(fld, profile, t, k, where)
            return
        if op in ('load', 'unload', 'rail', 'shipping'):
            n = t.get('amount_T')
            if not n:
                return self.free(where, op, '13.3、19.0：占用运力额度，不付 SP')
            import transport_ops
            side = self.actor() or self.me
            stock = transport_ops.Stock(used, self.__dict__.setdefault('_transport_used', {}), self.held_T())
            have, short = stock.short(fld, t, side)
            if have is None or short:
                return self.no_stock(where, op, short or '来源现有的补给读不出')
            stock.take(fld, t, side)
            src = keys[0] if op == 'unload' else None
            at = fld.unit(keys[0])['position'] if op in ('load', 'unload') else self.place(t.get('origin') or fld.loc(keys[0]))
            return self.put(where, op, 'move', n, src, dict(rail='13.3', shipping='19.0').get(op, '13.2f'), at)
        if op in ('air_transport', 'air_drop'):
            cargo = (t.get('cargo') or {}).get('supply')
            if not cargo:
                return self.free(where, op, '14.9：只运单位，不动用补给')
            import air_missions
            short = air_missions.cargo_short(fld, cargo, used, self.held_T())
            if short:
                return self.no_stock(where, op, short)
            used[cargo['source']] = used.get(cargo['source'], 0) + cargo['T']
            return self.put(where, op, 'move', cargo['T'], cargo['source'], '14.9、14.10：数额确定，拦截和空降骰可能使货物受损',
                            fld.unit(cargo['source'])['position'], at_risk_T=cargo['T'])
        self.lack(where, op, '报价工具没有这种任务的费用规则')

    def no_stock(self, where, op, why):
        """起运量超过来源可用量：写进 problems，这一项不给数，免得按虚高的数额占用额度。"""
        self.defect('{}：{}'.format(where, why))
        self.lack(where, op, why)

    def price_fuel(self, fld, keys, t, where, used, profile):
        needy = [k for k in keys if fld.stats(k)['mobility'] != 'leg' and not fld.stats(k)['state'].get('fueled')
                 and k not in fld.s['fuel']]
        if not needy:
            return self.free(where, '燃油', '12.5a：徒步或已加油')
        n, marks = len(self.items + self.others), len(self.unpriced)
        new = self.noted(self.fuel, fld, keys, t, where, used, profile)
        if len(self.unpriced) > marks:                  # 付不出，已由 pay 列出
            return
        if len(self.items + self.others) > n:           # 已计真实付出；HQ 法覆盖不到等别的缺陷留在 problems
            return
        if new:
            self.short(where, '燃油', new)
        else:
            self.free(where, '燃油', self.limit('hq_fuel_T')['ref'] + '：HQ 已加油')

    def price_supply(self, fld, profile, t, where, used):
        """12.6、12.8a、12.10e。内部储备恢复是强制的，且先于吃补给。"""
        import supply_trace
        side = self.actor()
        keys = fld.group(t['target'], side) if t['target'] in fld.tiles else []
        if not keys:
            return self.lack(where, '补给检查', '目标格没有本方单位')
        self.price_recovery(fld, profile, where, side, used)
        trace = supply_trace.trace_status(fld, keys, side)
        if trace['status'] is None:
            return self.lack(where, '吃补给', '补给线是否成立未知：' + '；'.join(trace['reasons']))
        if trace['status'] or not t.get('eat'):
            return self.free(where, '吃补给', '12.6 在补给线上' if trace['status'] else '12.8a 不吃补给，查损耗')
        self.pay(fld, keys, t['eat'], int(math.ceil(sum(fld.stats(k)['re'] for k in keys) / 2.)), where, used, '吃补给')

    def price_recovery(self, fld, profile, where, side, used):
        """12.10e：本方补给阶段第一次补给检查时恢复全部 Low、Exhausted 单位，算法同结算器的 internals.phase_recovery。
        补给不够全部恢复时付多少看恢复次序。次序没有写明时结算器停下来问，这里逐种列出。"""
        import internals
        what = '内部储备恢复'
        done = fld.s.setdefault(internals.RECOVERY_KEY, {})
        if side in done:
            return
        base = profile.get(internals.LEDGER_KEY)
        led = fld.s.get(internals.LEDGER_KEY) or self.f.previous.get(internals.LEDGER_KEY) or {}
        states = {k: internals.state_of(led, base, k) for k, v in sorted(fld.profiles.items())
                  if v['side'] == side and v['kind'] in internals.COMBAT_KINDS and fld.loc(k) in fld.tiles}
        blank = [k for k, x in states.items() if x is None]
        need = [k for k, x in states.items() if x in internals.MARKED]
        done[side] = dict(side=side, status='priced')
        if blank:
            return self.lack(where, what, '这些单位的内部储备状态未知，要不要恢复、付多少核不出（12.10e）：' + '、'.join(blank),
                             needs=dict(table='区域资料 internals', shape='{单位键: full、low 或 exhausted}，覆盖本方全部在图战斗单位',
                                        missing=blank))
        if not need:
            return self.free(where, what, '12.10e：没有 Low 或 Exhausted 的单位')
        sources = internals.onmap_sources(fld, need, used)
        units = [dict(id=k, steps=fld.stats(k)['steps'], re=fld.stats(k)['re'], internal=states[k]) for k in need]
        run = lambda order=None: internals.recovery(units, sources, rules=self.rules, order=order, actor=side)
        res = run()
        if res['status'] == 'pending':
            ok, order = self.said(side, internals.ORDER_KEY)
            if ok and isinstance(order, list) and sorted(order, key=str) == sorted(need):
                res = run(list(order))
            else:
                return self.fork_recovery(where, what, need, run, sum(s['T'] for s in sources), side)
        if res['status'] == 'unknown':
            return self.lack(where, what, '；'.join(g['reason'] for g in res['gaps']))
        if not res['payments']:
            return self.free(where, what, '12.10e：取不到图上补给，恢复不了，也没有可付的')
        pay = {}
        for p in res['payments']:
            key = p['account'], p['purpose']
            pay[key] = pay.get(key, 0) + p['amount']
        for (src, purpose), n in sorted(pay.items()):
            used[src] = used.get(src, 0) + n
            self.put(where, what if purpose == 'recover' else '恢复不足而作废', 'spend', n, src,
                     '12.10e' if purpose == 'recover' else '12.10e C', fld.unit(src)['position'], side)
        fld.s[internals.LEDGER_KEY] = internals.apply(led, res, base)

    def fork_recovery(self, where, what, need, run, most, side):
        stop = '次序没有写明，先停下来问，这一批不付'
        if len(need) > ORDERS:                          # 次序太多，不逐种列：最多付光取得到的补给
            options = [('任意次序：最多付光取得到的 {}T'.format(most), most, '12.10e C')]
        else:
            by = {}
            for order in itertools.permutations(need):
                by.setdefault(run(list(order))['spent_T'], []).append('→'.join(order))
            options = [('恢复次序 ' + '，或 '.join(v), n, '12.10e C') for n, v in sorted(by.items())]
        if not self.undecided:
            options.insert(0, (stop, 0, '12.10e C'))
        self.fork(where, what, 'spend', options, side + ' 给恢复次序 recovery_order', '12.10e', side=side)

    # 战斗双方 --------------------------------------------------------------
    def option_gaps(self, fld, h):
        import ground_combat
        try:
            return ground_combat.blocking(self.options(), bool(h in fld.tiles and fld.fort(h)))
        except BROKEN as e:
            return ['本局选规资料不成立：{}'.format(e)]

    def shared(self, pools, n):
        """同批几场战斗的守方可能取自同一批补给。返回这一场的上限：几场合计不超过取得到的总量。pools 是 {来源: T}。"""
        rows = self.__dict__.setdefault('_defended', [])

        def most():
            """各场最多合计付多少：任取几场，付的不超过这几场取得到的来源之和，其余各场不超过应付数。"""
            best = None
            for k in range(len(rows) + 1):
                for some in itertools.combinations(range(len(rows)), k):
                    reach = {}
                    for i in some:
                        reach.update(rows[i][0])
                    total = sum(reach.values()) + sum(r[1] for i, r in enumerate(rows) if i not in some)
                    best = total if best is None else min(best, total)
            return best
        before = most()
        rows.append((pools, n))
        return most() - before

    def price_defense(self, fld, t, where, used):
        """12.4、9.5b：守方每场付 2T（1 RE 以下 1T），也可放弃或用内部储备。由守方选，没有写明时逐种列出。
        写明的付法与进攻方同样核可达和余量，付不出时不给数。"""
        import ground_combat
        side = next((s for s in self.sides if s != self.actor()), None)
        what, rule = '防守补给', self.limit('defense_T')
        if side is None:
            return
        try:
            d, n = self.defenders(fld, t, side)
            if not d:
                return
            ok, method = self.said(side, 'defense_supply')
            if ok and method == 'withhold':
                return self.free(where, what, '9.5 B：放弃战斗补给，半数防守', side)
            if ok and isinstance(method, dict):
                res = []
                new = self.noted(lambda: res.append(self.defense_pay(fld, d, n, method, where, used)))
                if not res and not method.get('internal'):
                    res.append(dict(paid=self.unproved(fld, method, n, used, None) or ()))
                if not res or not res[0] or not (res[0].get('paid') or 'note' in res[0]):
                    return self.short(where, what, new)
                late = {} if self.ready(fld, t, d, side) else dict(bound=True)
                for src, amount, _ in res[0].get('paid', ()):
                    self.put(where, what, 'spend', amount, src, rule['ref'], fld.unit(src)['position'], side, **late)
                if 'note' in res[0]:
                    self.put(where, what, 'spend', 0, ref='12.10：守方用自身内部储备，不付图上 SP', side=side,
                             internals=res[0]['changes'], note=res[0]['note'], **dict(late, **({'auto': True} if res[0].get('auto') else {})))
                return
            view = ground_combat.probe(fld)
            ways = [view._onmap(k, used) for k in d]
            got = [sum(max(0, free) for _, free in w.values()) for w in ways]
            options = [('放弃战斗补给，半数防守', 0, '9.5 B')]
            if min(got) >= n:
                most = self.shared({s: max(0, free) for w in ways for s, (_, free) in w.items()}, n)
                options.append(('付图上补给' if most == n else '付图上补给，与同批前面几场合用，合计最多再付 {}T'.format(most), most, rule['ref']))
            elif max(got) == 0:
                options.append(('取不到图上补给，用内部储备', 0, '12.10a'))
            self.fork(where, what, 'spend', options, side + ' 选 defense_supply', rule['ref'], side=side)
        except BROKEN as e:
            self.lack(where, what, '守方费用算不出：{}: {}'.format(type(e).__name__, e), side)

    def ready(self, fld, t, d, side):
        """守方付款之前要问的都答过了没有。没答全时这一批停在付款之前。"""
        h = t['target']
        asks = ['defense_lead'] if len(d) > 1 else []
        asks += ['terrain_' + o for o in {fld.loc(k) for k in t['units']} if 'attack' in fld.edges.get(o, {}).get(h, {})]
        return all(self.said(side, k)[0] for k in asks)

    # 设施射击与突围 --------------------------------------------------------
    def facility_T(self, fire_branches, fire, profile, where):
        """10.1b：设施射击的费用按设施表初始列。费用行只认区域资料 facility_cost 和规则数据 facility_table.cost，缺了不估。"""
        try:
            n = fire_branches.facility_cost(fire, profile, self.rules)
        except ValueError as e:
            self.lack(where, '炮击补给', '{}。缺设施表的费用行（图表册第 4 页 Barrage vs Facility Table）'.format(e),
                      needs=dict(table='vassal/rules/ocs43.json 的 facility_table.cost，或区域资料 facility_cost',
                                 shape='8 个非负整数（T），依次对应火力列 ' + COLUMNS, ref='10.1b'))
            return None
        try:
            same = fire_branches.facility_cost(fire, profile) == n
        except ValueError:
            same = False
        if not same:
            self.defect(where + '：设施射击费用取自本局 overrides，结算器不读 overrides，会拒绝或另按规则数据扣款')
        return n

    def price_load(self, fld, profile, t, k, where):
        """12.8e：带着补给突围的运输点，每点一骰，所载补给按裁定保留、作废或卸在原格。逐种成败列出。"""
        import breakout_rules
        what, side = '{} 所载补给'.format(k), fld.profiles[k]['side']
        if not breakout_rules.is_transport(fld.profiles, k):
            return self.lack(where, what, '不是登记的运输点，所载补给怎样处置没有规则')
        state = fld.unit(k)['state']
        points = state.get('transport_points')
        n = breakout_rules.attempt_of(t, k, points)
        bad = breakout_rules.transport_problem(fld, k, self.actor(), bool(t.get('first_turn')), profile, n, True)
        if bad:
            return self.lack(where, what, bad[1])
        rule = breakout_rules.ruling(profile, 'transport_load')[0]
        each, at = state['T'] // points, fld.unit(k)['position']
        ref = '12.8e；' + rule['source']
        moved = False
        for how, bucket, name in (('lost', 'spend', '作废'), ('unload', 'move', '卸在原格')):
            if how not in (rule['breakout'], rule['dead']):
                continue
            moved = True
            cost = lambda s: each * (s * (rule['breakout'] == how) + (n - s) * (rule['dead'] == how))
            self.fork(where, what + name, bucket, [('{} 点成功、{} 点失败'.format(s, n - s), cost(s), ref) for s in range(n, -1, -1)],
                      '突围骰', ref, fld.profiles[k]['id'], at, side)
        if not moved:
            self.free(where, what, ref + '：成败都随运输点保留')


def resumed(ins, previous, ctx):
    """mode=resume 的指令没有批次原文，照写入入口 gate.batch_of 的办法还原。不是这种指令时返回 None。"""
    pending, answer = previous.get('pending'), ins.get('answer')
    if ins.get('mode') != 'resume' or not pending or not isinstance(answer, dict):
        return None
    if (previous.get('field') or {}).get('queue'):
        who = pending.get('side', pending.get('actor'))
        auth = list(ctx.get('authority') or ([ctx['side']] if ctx.get('side') else []))
        return dict(answer=answer.get('decision'), authority=auth + [who] * (who not in auth), decisions=ctx.get('decisions', {}))
    return [dict(event='R.quote', action='resume', pending=pending, decision=answer.get('decision'))]


def quote(payload, ctx=None):
    """完整报价单（SCHEMA）。报不全也返回，status=partial。"""
    ctx = dict(ctx or {})
    with reading(ctx.get('pack')):
        return Pricer(payload, ctx).price()


def cost(payload, ctx=None):
    """接宿主的 checks.cost：{operation, reserve, move, spend, by}。报不全或待决没有答复时抛 QuoteError，不给数。
    有不定项时按上限给，实际用量以对账为准。"""
    return settled(quote(payload, ctx))


def settled(q):
    if q['status'] != 'complete':
        raise QuoteError('quote_partial', '报价不全，没有给出总额。未报价：' + '；'.join(
            '{} {}（{}）'.format(x['where'], x['what'], x['why']) for x in q['unpriced']))
    if q.get('undecided'):
        raise QuoteError('quote_partial', '待决还没有答复，未报价：各种答复的费用见报价单 items 的 branches')
    return {k: q[k] for k in ('operation', 'reserve', 'move', 'spend', 'by')}


# 对账 ---------------------------------------------------------------------
def total_T(board, side):
    """盘面上 side 一方的补给总量：散装堆加运输算子所载。"""
    from board import supply_of, transport_mark
    mark = transport_mark(side)
    return sum(u['state']['T'] for k, u in board.units.items() if 'T' in u['state'] and
               (u['name'] == supply_of(side) or mark and mark in board.g[k]))


def reconcile(payload, ctx=None):
    """报价与盘面对账。status：match 相符；explained 不符但属于报价单写明的不定项；mismatch 对不上；
    unverified 报价本来就不全；unlanded 执行账上没有这一批已发布的记录。"""
    import execlog
    from board import Board
    from native import segment
    ctx, ins = dict(ctx or {}), payload['instruction']
    batch, side = (payload.get('report') or {}).get('batch', ins.get('batch')), ctx['side']
    reg = execlog.Registry(ctx['execlog'])
    try:
        row = None
        if batch is not None:
            row = reg.find(ins['snapshot'], l0.digest(batch), l0.kind(batch))
        elif ins.get('mode') == 'resume':               # 答复待决的指令不带批次，落子时用的在执行账里
            n = reg.db.execute('select n from batch where instruction=? order by n desc', (ins.get('id'),)).fetchone()
            row = reg.row(n[0]) if n else None
            batch = row['plan'][0]['part'] if row else None
        out = dict(schema=RECONCILED, by=BY, instruction=ins.get('id'), side=side, batch_sha=l0.digest(batch) if batch is not None else None)
        if not row or row['status'] != 'published' or not row['end_sha']:
            return dict(out, status='unlanded', why='执行账上没有这一批已发布的记录')
        start, end = reg.board(row['start']), reg.board(row['end_sha'])
        if start is None or end is None:
            return dict(out, status='unverified', why='起点或终点存档已丢失，盘面差额核不出')
        with reading(ctx.get('pack')):
            q = Pricer(dict(instruction=ins, report=dict(batch=batch), snapshot=row['start']), dict(ctx, source=str(start))).price()
            a, b = (Board(segment.read(p)[1]) for p in (start, end))
            before, after = total_T(a, side), total_T(b, side)
            events = reg.mapping(batch=row['n'])
            mine = [r for r in events if r['action'] in execlog.PAY and r['outcome'].get('side', side) == side]
            rows = [r for r in mine if not str(r['outcome'].get('purpose') or '').startswith('9.14')]
            amount = lambda op, among: sum(r['outcome'].get('amount_T', 1) for r in among if r['action'] in op)
            paid = dict(spend=amount(('spend', 'refit'), rows), move=amount(('transfer',), rows), receive=amount(('receive',), rows))
            taken = [r for r in mine if r not in rows]
            caught = dict(gained_T=amount(('receive',), taken), lost_T=amount(('spend',), taken))
            if any(r['action'] == 'reown' for r in events):
                for owner, n in _trucks(row):
                    caught['gained_T' if owner == side else 'lost_T'] += n
            places = _places(q, rows, a)
    finally:
        reg.close()
    whole = q['status'] == 'complete'
    own = {k: q[k][UNIT] for k in ('spend', 'move')} if whole else q['known']
    net = paid['spend'] - paid['receive'] + caught['lost_T'] - caught['gained_T']
    hard, soft = [], []                                 # soft：差额在报价单写明的不定项之内
    if before - after != net:
        hard.append('盘面上本方补给由 {}T 变为 {}T，已发布的收付应使它净减 {}T'.format(before, after, net))
    for k, name in (('spend', '消耗'), ('move', '调拨')):
        if own[k] != paid[k]:
            (soft if not whole or _foreseen(q, k, own[k], paid[k]) else hard).append(
                '{}：报价 {}T，实际 {}T'.format(name, own[k], paid[k]))
    if whole and not soft:
        hard += places
    status = 'mismatch' if hard else 'unverified' if not whole else 'explained' if soft else 'match'
    out.update(status=status, quoted=own, paid=paid, board=dict(before_T=before, after_T=after, delta_T=after - before),
               differences=hard + soft, unpriced=q['unpriced'], start=row['start'], end=row['end_sha'])
    if any(caught.values()):
        out['captured'] = caught
    if status == 'explained':
        out['uncertain'] = [{k: x.get(k) for k in ('where', 'what', 'bucket', 'T', 'min_T', 'decided_by', 'branches') if k in x}
                            for x in q['items'] if x['bound'] or x.get('at_risk_T')]
    return out


def _foreseen(q, bucket, quoted, paid):
    """实际数额是不是报价单的不定项能凑出来的。分支只认列出的数额；上限项因减员、停下可以是 0 到上限的任何数。"""
    items = [x for x in q['items'] if x['bucket'] == bucket]
    if quoted != sum(x['T'] for x in items):
        return False
    sums = {0}
    for x in items:
        if x.get('branches') and not x.get('after_risk'):
            each = {r['T'] for r in x['branches']}
        elif x['bound'] or x.get('at_risk_T'):
            each = range(x['T'] + 1)
        else:
            each = (x['T'],)
        sums = {a + b for a in sums for b in each}
    lost = q.get('at_risk_T', 0) if bucket == 'spend' else 0         # 空运途中损失的货物按消耗入账
    return any(paid - n in sums for n in range(lost + 1))


def _trucks(row):
    """9.14c 缴获的运输点连同所载补给换了归属，没有收付动作。按结算器写在动作单里的说明取 [(归谁, T)]。"""
    import board
    import execlog
    out = []
    for seg in row['plan']:
        if seg['status'] != 'published':
            continue
        for a in execlog.published(seg['dir'])[1]['actions']:
            if a['action'] == 'note' and a.get('text') == 'transport captured':
                owner = next((s for s in board.sides() if board.transport_counter(s, a['column']) == a['counter']), None)
                out.append((owner, sum(p['T'] for p in a['pieces'] if p['role'] == 'captured')))
    return out


def _places(q, rows, board):
    """逐处来源比对：报价里各来源所在位置应付的数额，与实际扣款的位置。位置认不出时不比。"""
    want, got = {}, {}
    for x in q['items']:
        if x['T'] and (x['at'] is None or x.get('branches')):
            return []
        if x['T']:
            want[tuple(x['at'])] = want.get(tuple(x['at']), 0) + x['T']
    for r in rows:
        if r['action'] == 'receive':
            continue
        try:
            pt = tuple(board.target(r['outcome']['source'])[0])
        except BROKEN:
            return []
        got[pt] = got.get(pt, 0) + r['outcome'].get('amount_T', 1)
    return ['来源 {}：报价 {}T，实际 {}T'.format(list(p), want.get(p, 0), got.get(p, 0)) for p in sorted(set(want) | set(got))
            if want.get(p, 0) != got.get(p, 0)]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--context', type=Path, help='核算配置 JSON，同 check.py，另可给 pack、counters')
    for k in ('execlog', 'source', 'profile', 'pack', 'side'):
        p.add_argument('--' + k)
    sub = p.add_subparsers(dest='cmd')
    sub.required = True
    for name in ('quote', 'reconcile'):
        sub.add_parser(name).add_argument('input', nargs='?', default='-')
    a = p.parse_args()
    raw = sys.stdin.buffer.read() if a.input == '-' else Path(a.input).read_bytes()
    ctx = check.load_context(a.context, **{k: getattr(a, k) for k in ('execlog', 'source', 'profile', 'pack', 'side')})
    out = dict(quote=quote, reconcile=reconcile)[a.cmd](json.loads(raw.decode('utf-8-sig')), ctx)
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False) + '\n').encode('utf8'))


if __name__ == '__main__':
    main()
