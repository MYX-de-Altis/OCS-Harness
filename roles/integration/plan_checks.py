"""计划发布前的核验：L2 回合计划、L3 阶段战略、ORG 方向协调、L4 总战略。只读，Python 3.6+。

  fn = checker(project, caller, board, 'L2')     board 是 host_adapter/board_projection.py 的 BoardProjection
  fn({instruction, report, snapshot})            调度器核算工具的约定（loop/scheduler.py on_model）
    → {ok, defects, checked, unchecked, recheck, by}      defects 写明哪一项、计划写了什么、正式数据是什么；
                                                 recheck 是要重新核对的格号 [{action: 'recheck_hex', hex, item, reason}]，
                                                 它所在的项可能没有核，也可能照常核了（格号来自未对照的图幅）
  fn.last                                        {step, verdict}，最近一次的结论，roles.director 据此带出未核项

规则：
- 只拿正式数据来核：席位库、启动交接包、与读点指纹相同的存档、记忆库、执行账、规划包自己的 check
- 取不到正式数据的项进 unchecked 并写明原因，不算通过，也不因此拒绝
- 一层没有任何依据可核时不登记核验件，见 LACKS，发布照旧停在 check_missing
- L3 接了方向台时由 loop/wire.py 的方向台校验负责（它还要写新方案），这里不登记
各层核什么、不核什么见 README.md 的“计划核验”。
"""
import json
import re
import sqlite3
import sys
from contextlib import closing
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from host_adapter import board_facts, calc_review            # noqa: E402
from perception import base                                  # noqa: E402

LEVELS = ('L2', 'L3', 'ORG', 'L4')
OPEN_TASK, OPEN_GOAL = ('pending', 'active'), 'open'
LACKS = dict(L3='席位接了方向台，由 directions/l3.cjs 核', L4='启动交接包没有胜利条件')
NO_SAVE = '找不到或读不出与读点指纹相同的存档'


def _text(x):
    return isinstance(x, str) and bool(x.strip())


def _num(x):
    """非负的有限数。无穷、NaN 和大到换算不成浮点的整数不能拿来加减，与 planning/plan.py 的 num 同一口径。"""
    return calc_review.finite(x) and x >= 0


def _odd(rows):
    """[(字段, 值)] 里不合格的写成报错的后半句。"""
    return '、'.join('{} 给的是 {}'.format(k, repr(v)[:40]) for k, v in rows if not _num(v)) + '，须为非负的有限数'


def _turn(x):
    """T6、T6/7、6、{turn: 6} 的回合数。读不出时返回 None。"""
    x = x.get('turn') if isinstance(x, dict) else x
    if isinstance(x, int) and not isinstance(x, bool):
        return x
    hit = re.match(r'\s*T(\d+)(?![\d.])', x) if isinstance(x, str) else None
    return int(hit.group(1)) if hit else None


def _t(n):
    """T 数的写法。计划里写的可能是任何类型，不是有限数的照原样写出。"""
    return '{:g}T'.format(n) if calc_review.finite(n) else repr(n)[:40]


def reserved_fields():
    """答复里只有工具或调度器能写的字段，取自 model/roles.json。"""
    r = json.loads((ROOT / 'model' / 'roles.json').read_text('utf-8-sig'))
    return set(r['self_check_fields']) | set(r['state_fields']) | {'batch'}


def published(run, s):
    """席位库里现行有效的计划正文 {计划键: 正文}。正文不在同一条答复里的（玩家口头确认等）不给。"""
    marks = {'plan:{}@{}'.format(k, p.get('version')): k for k, p in s['plans'].items() if p.get('status') == 'valid'}
    out, asked = {}, {}
    with closing(sqlite3.connect(Path(str(run)).resolve().as_uri() + '?mode=ro', uri=True, timeout=30)) as db:
        for kind, text in db.execute("select kind,body from journal where kind in ('instruction','report') order by n"):
            row = json.loads(text)
            if kind == 'instruction':
                asked = row
                continue
            for e in row.get('events') or []:
                if e in marks and asked.get('id') == row.get('id') and asked.get('focus') == marks[e] and isinstance(row.get('proposal'), dict):
                    out[marks[e]] = row['proposal']
    return out


class Check(object):
    """一次核验。读点取自调度器的载荷，盘面、席位库与它不同即为过期。"""

    def __init__(self, caller, board, s, payload):
        self.caller, self.side, self.board = caller, caller['side'], board
        self.defects, self.checked, self.unchecked, self.recheck = [], [], [], []
        ins = payload.get('instruction') or {}
        clock = ins.get('clock') or s['clock']
        board._seat(dict(side=self.side, branch=caller['branch'], viewer=self.side, snapshot=payload.get('snapshot') or s['snapshot'],
                         clock={k: clock.get(k) for k in ('turn', 'sop', 'first')}))
        self.s, self.now, self.focus = board.s, board.s['clock']['turn'], ins.get('focus')
        self.body = (payload.get('report') or {}).get('proposal')

    def bad(self, what, given, want):
        self.defects.append('{}：计划写 {}，应为 {}'.format(what, given, want))

    def verdict(self, level):
        return dict(ok=not self.defects, defects=self.defects, checked=self.checked, unchecked=self.unchecked,
                    recheck=self.recheck, by='tool:roles/integration/plan_checks.py ' + level)

    def identity(self, body, must=()):
        """阵营、回合、分支、对局与席位此刻相符。must 是不能省略的字段。"""
        want = dict(side=[self.side], turn=[self.now], branch=[self.caller['branch']],
                    game=[x for x in (self.s['game'], (self.s.get('links') or {}).get('session')) if x])
        for k, may in want.items():
            if (k in must or body.get(k) is not None) and body.get(k) not in may:
                self.bad(k, body.get(k), '、'.join(map(str, may)) + '（本席此刻）')

    # 盘面 -------------------------------------------------------------------
    def _spot(self, name):
        """计划里写的格号 → (查盘面用的规范写法, 说明里的叫法)。认不出时都是原样，由 _unfit 说明原因。"""
        at = calc_review.spell(self.board, name)[0] or name
        return at, name if at == name else '{}（即 {}）'.format(name, at)

    def _unfit(self, name, item):
        """计划里写的格号为什么不能拿去查盘面：(是否为缺陷, 说明)，能查时为 None。账户和底线都只经这里，规则见 calc_review.hex_standing：
        格号登记完了还对不上的是缺陷；没有登记完的归为未核，并记一条 recheck，请求重新核对这个格号。格存在、只是图幅未对照的照常查，
        也记 recheck，结论里由 _mark 注明。item 是写着它的那一项。"""
        state, why = calc_review.hex_standing(self.board, name)
        if state in ('open', 'uncollated'):
            self.recheck.append(dict(action='recheck_hex', hex=name, item=item, reason=why))
        return None if state in ('ok', 'uncollated') else (state == 'absent', why)

    def _mark(self, name):
        """格号来自未对照的图幅时，写在叫法后面的注；其余为空串。"""
        state, why = calc_review.hex_standing(self.board, name)
        return '（{}）'.format(why) if state == 'uncollated' else ''

    def no_save(self):
        """整份盘面读不出的原因。"""
        ask = getattr(self.board, 'snap_problem', None)
        return ask and ask() or NO_SAVE

    def stocks(self, claims, what, reserved=None):
        """{格: T} 与盘面散装库存逐格核。三种结论都写成“<what> <格号>：计划写 X，……”，查的格与原写法不同时两者都写。"""
        for r in calc_review.check_stocks(self.board, claims, reserved=reserved):
            head = '{} {}{}：计划写 {}，'.format(what, self._spot(r['path'])[1], self._mark(r['path']), _t(r['given']))
            if r['verdict'] == 'unknown':                    # 有读数的写明读出多少：它没有计入 why 里说的那些算子
                self.unchecked.append(head + ('' if r['board'] is None else '这一格读出 {}；'.format(_t(r['board']))) + r['why'])
            elif r['verdict'] == 'fail':
                self.defects.append('{}盘面是 {}{}'.format(
                    head, '读不出' if r['board'] is None else _t(r['board']), '；' + r['why'] if r.get('why') else ''))
            else:
                self.checked.append(head + '与盘面相符')

    def total(self):
        """本方主图上的补给总量，散装加车载。读不全时返回 None。"""
        snap = self.board.snap()
        if snap is None:
            return None
        main = (self.board.pack.meta.get('maps') or {}).get('main')
        rows = [p['state'].get('T') for p in snap['pieces'] if p['side'] == self.side and p['map'] == main
                and p['category'] in ('supply', 'transport')]
        return None if main is None or None in rows else sum(rows)

    def at_least(self):
        """total() 读不全时的下限 → (读得出的合计, 数量读不出的枚数)。范围与 total() 相同，空的延补队算 0。没有存档或主图时为 (None, 0)。"""
        main = (self.board.pack.meta.get('maps') or {}).get('main') if self.board.pack else None
        if main is None or self.board.snap() is None:
            return None, 0
        rows = [self.board.load_of(p) for p in self.board.snap()['pieces'] if p['side'] == self.side and p['map'] == main
                and p['category'] in ('supply', 'transport')]
        return sum(x for x in rows if x is not None), rows.count(None)

    def uncounted(self):
        """位置读不出、因而没有计入 total() 的本方补给和运输算子有几枚。已知是空的不算。"""
        return sum(p['side'] == self.side and p['category'] in ('supply', 'transport') and 'position' in p['unknown']
                   and p['state'].get('T') != 0 for p in (self.board.snap() or {}).get('pieces', []))

    def unowned(self):
        """主图上归属读不出、因而没有计入 total() 的补给和运输算子。已知是空的不算。"""
        main = (self.board.pack.meta.get('maps') or {}).get('main')
        return [p for p in (self.board.snap() or {}).get('pieces', []) if p['side'] is None and p['map'] == main
                and p['category'] in ('supply', 'transport') and p['state'].get('T') != 0]

    def asset(self, key, users):
        """一项资产：按算子编号、数据包别名、名称找，须是本方的，并且在主图上。"""
        what = '资产 {}（{}）'.format(key, '、'.join(users))
        snap = self.board.snap()
        if snap is None:
            return self.unchecked.append(what + '：' + self.no_save())
        same = lambda x: x is not None and str(x).casefold() == key.casefold()
        hits = [p for p in snap['pieces'] if str(p['id']) == key or p.get('alias') == key] or \
            [p for p in snap['pieces'] if same(p.get('name'))]
        if not hits:
            return self.defects.append(what + '：计划要用它，盘面上没有这个编号、别名或名称的算子')
        own = [p for p in hits if p['side'] == self.side]
        if not own:
            if any(p['side'] is None for p in hits):
                return self.unchecked.append(what + '：读不出它属于哪一方')
            return self.defects.append('{}：计划当作本方的，盘面上属于 {}'.format(what, hits[0]['side']))
        roles = board_facts._roles(self.board.pack)[1]
        on = [p for p in own if roles.get(p['map']) == 'on_map']
        if len(on) == 1:
            return self.checked.append('{}：在 {}'.format(what, on[0]['hex'] or '主图，格号读不出'))
        if on:
            return self.unchecked.append('{}：主图上同名的有 {} 枚，分不清是哪一枚，改写算子编号才能核'.format(what, len(on)))
        if all(roles.get(p['map']) == 'dead' for p in own):
            return self.defects.append(what + '：计划要用它，盘面上已在阵亡堆')
        self.unchecked.append('{}：在 {}，不在主图，此刻能否动用没有核'.format(what, own[0]['map'] or '读不出的位置'))

    # L2 ---------------------------------------------------------------------
    def L2(self):
        """规划包自己的 check（结构、冲突、依赖），加上与席位、盘面的核对。"""
        from planning import cli, plan
        body = deepcopy(self.body)
        body = dict(plan=body) if isinstance(body, dict) and body.get('version') == plan.VERSION else body
        got = cli.check(report=dict(proposal=body))
        self.defects += got['defects']
        given = body.get('plan') if isinstance(body, dict) else None
        if not isinstance(given, dict):
            if got['ok']:
                self.checked.append('规划模板的结构')
                self.unchecked.append('模板答复里的账户、资产和窗口：没有固定写法，没有与盘面核对')
            return
        self.identity(given, ('side', 'turn', 'game'))
        if not got['ok'] and self._malformed(given):
            self.unchecked.append('结构不合格，库存、资产和引用都还没有核')
            return
        if got['ok']:
            self.checked.append('结构与引用、资源冲突、任务依赖（planning/cli.py check）')
        self.unchecked.append('各任务的 needs 数额够不够、能否走到打赢、成功条件是否合理：没有核')
        if given.get('baseline') is None:
            self.unchecked.append('baseline：计划没写依据哪个盘面，下面按当前盘面核')
        elif given['baseline'] != self.s['snapshot']:
            self.defects.append('过期：计划依据的盘面 baseline 是 {}，当前盘面是 {}'.format(str(given['baseline'])[:16], self.s['snapshot'][:16]))
        else:
            self.checked.append('baseline 是当前盘面')
        self.accounts(given)
        self.links(given)
        at = (self.now, self.s['clock']['sop'])
        for o in given['objectives']:
            end = (o['deadline'].get('turn', given['turn']), o['deadline']['sop'])
            if o.get('status', 'open') == OPEN_GOAL and end < at:
                self.bad('回合目标 {} 的截止'.format(o['id']), 'T{}/{}'.format(*end), '不早于现在 T{}/{}'.format(*at))
        users = {}
        live = {t['id'] for t in given['tasks'] if t.get('status', 'pending') in OPEN_TASK} | \
            {o['id'] for o in given['objectives'] if o.get('status', 'open') == OPEN_GOAL}
        for t in given['tasks']:
            for a in t.get('assets', []) if t['id'] in live else []:
                users.setdefault(a, []).append(t['id'])
        for c in given.get('claims', []):
            if c['holder'] in live and c['holder'] not in users.setdefault(c['asset'], []):
                users[c['asset']].append(c['holder'])
        for a in sorted(users):
            self.asset(a, users[a])

    @staticmethod
    def _malformed(given):
        from planning import plan
        try:
            plan.validate(deepcopy(given))
        except plan.PlanError:
            return True

    def shaky(self):
        """执行账和记忆库都没有（也没有核实过），或执行账缺已确认的事件：正式预留数不可靠。与盘面投影同一判断。"""
        return self.board.books_state()[0] != 'ready'

    def accounts(self, given):
        claims, (held, loose) = {}, self.board.reserved_by_hex()
        for a in given.get('accounts', []):
            name = '账户 {}'.format(a['id'])
            if a.get('unit') != 'T':
                self.unchecked.append('{}：单位是 {}，盘面投影只能读出以 T 计的补给'.format(name, a.get('unit')))
                continue
            at, called = self._spot(a['id'])
            name = '账户 {}'.format(called)
            why = self._unfit(a['id'], name)
            if why is None:                                  # 交原写法：几个账户指同一格由 check_stocks 认出并互相注明
                claims[a['id']] = a['stock']
            elif why[0]:
                self.defects.append('{}：计划当作补给点，但它{}'.format(name, why[1]))
            else:
                self.unchecked.append('{}：{}（库存对不到盘面上的格）'.format(name, why[1]))
            if a.get('in_transit') or a.get('expected'):
                self.unchecked.append(name + '：在途和预计到达没有正式登记处')
            if held.get(at):
                self.unchecked.append('{}：正式账上另有预留 {}，没有与计划的预留逐笔对应'.format(name, _t(held[at])))
        if loose:
            self.unchecked.append('账户：另有 {} 正式预留对不到任何格（键：{}），没有计入'.format(
                _t(sum(r['T'] for r in loose)), '、'.join('{}（{}，{}）'.format(r['key'], _t(r['T']), r['why']) for r in loose)))
        shaky, n = self.shaky(), len(self.defects)
        self.stocks(claims, '账户', None if shaky else held)  # stock 是现有库存，按总量核（planning/resources.py）
        if shaky and (held or loose or len(self.defects) > n):
            self.unchecked.append('账户：没有完整的执行账或记忆库，预留数不可靠，没有判断库存是不是写成了扣预留后的可用量')

    def links(self, given):
        """目标所属方向、L3 须是已登记的。"""
        known = set(self.s.get('directions') or [])
        strategies = self.records('strategy')
        for o in given['objectives']:
            d, st = o.get('direction'), o.get('strategy')
            if d is not None and known and d not in known:
                self.bad('回合目标 {} 的方向'.format(o['id']), d, '已登记的 ' + '、'.join(sorted(known)))
            elif d is not None and not known:
                self.unchecked.append('回合目标 {} 的方向 {}：席位没有登记方向'.format(o['id'], d))
            if st is None:
                continue
            if not strategies:
                self.unchecked.append('回合目标 {} 引用的 L3 {}：记忆库没有 L3 记录可对'.format(o['id'], st))
            elif st not in strategies:
                self.bad('回合目标 {} 引用的 L3'.format(o['id']), st, '记忆库里的 ' + '、'.join(sorted(strategies)))
        if any(o.get('milestone') for o in given['objectives']):
            self.unchecked.append('回合目标引用的里程碑：L3 正文没有统一的里程碑编号')

    # 上三层共用 -----------------------------------------------------------------
    def records(self, kind):
        """记忆库里现行的某类记录 {编号: 记录}。没有记忆库，或它的读点与席位不同时为空。"""
        return {k: r for k, r in ((self.board.m or {}).get('records') or {}).items() if r['kind'] == kind and r['until'] is None}

    def frame(self, level):
        """目标、成功条件、期限。返回期限的回合，缺了或不合格时返回 None。"""
        b = self.body
        if not isinstance(b, dict):
            self.defects.append('proposal 须是对象，写 objective、success、deadline')
            return None
        if 'template' in b:
            self.defects.append('proposal 是规划模板 {}，它是供选择的分析，不是定下来的 {}'.format(b['template'], level))
            return None
        extra = sorted(set(b) & reserved_fields() - ({'directions'} if level == 'ORG' else set()))
        if extra:
            self.defects.append('proposal 含 {}，这些由工具、调度器或别的层级写'.format('、'.join(extra)))
        self.identity(b)
        for k in ('objective', 'success'):
            v = b.get(k)
            if not (_text(v) or isinstance(v, list) and v and all(_text(x) for x in v)):
                self.defects.append('{}：没有写，或不是文字'.format(k))
        due = _turn(b.get('deadline'))
        if due is None:
            self.bad('deadline', b.get('deadline'), 'T<回合>，如 T{}'.format(self.now + 1))
            return None
        last = (self.board.pkg.victory().get('turns') or {}).get('last')
        if due < self.now:
            self.bad('deadline', 'T{}'.format(due), '不早于当前回合 T{}'.format(self.now))
        if last is None:
            self.unchecked.append('deadline 是否在剧本之内：启动交接包没有登记最后一回合')
        elif due > last:
            self.bad('deadline', 'T{}'.format(due), '不晚于剧本最后一回合 T{}'.format(last))
        else:
            self.checked.append('deadline T{} 在当前回合与剧本最后一回合 T{} 之间'.format(due, last))
        self.unchecked.append('objective、success 的文字内容：能否达成、是否合理没有核')
        return due

    def under(self, due, parents):
        """期限不晚于上层现行计划的期限。"""
        bodies = published(self.board.run, self.s)
        for p in parents:
            up = _turn((bodies.get(p) or {}).get('deadline'))
            if up is None:
                self.unchecked.append('与 {} 是否一致：{}'.format(p, '它的期限读不出' if p in bodies else '席位库里没有它的现行正文'))
            elif due is not None and due > up:
                self.bad('deadline', 'T{}'.format(due), '不晚于 {} 的期限 T{}'.format(p, up))
            else:
                self.checked.append('deadline 不晚于 {} 的期限 T{}；目标文字是否相符没有核'.format(p, up))
        return bodies

    # L3 ---------------------------------------------------------------------
    def L3(self):
        due = self.frame('L3')
        b = self.body
        if not isinstance(b, dict) or 'template' in b:
            return
        mine = (self.focus or '').partition(':')[2]
        if b.get('direction') is not None and mine and b['direction'] != mine:
            self.bad('direction', b['direction'], mine)
        if mine and mine not in (self.s.get('directions') or []):
            self.bad('方向', mine, '已登记的 ' + '、'.join(self.s.get('directions') or ['（没有）']))
        bodies = self.under(due, ('ORG', 'L4'))
        rows = b.get('milestones')
        if not isinstance(rows, list) or not rows or not all(_text(m) or isinstance(m, dict) and _text(m.get('text')) for m in rows):
            self.defects.append('milestones：没有写，或不是文字（可写成 {text, by}）')
            rows = []
        for m in rows:
            by, name = (_turn(m.get('by')), m['text']) if isinstance(m, dict) else (_turn(m), m)
            if by is None:
                self.unchecked.append('里程碑“{}”：没有写明回合'.format(name))
            elif due is not None and by > due:
                self.bad('里程碑“{}”的回合'.format(name), 'T{}'.format(by), '不晚于 deadline T{}'.format(due))
            else:
                self.checked.append('里程碑“{}”在期限之内'.format(name))
        self.floor(b.get('floor'), {k: v.get('floor') for k, v in bodies.items() if k.startswith('L3:') and k != self.focus})

    def floor(self, floor, others):
        """资源底线：全军的不超过盘面总量（连同其他方向已定的底线），写格号的不超过该格库存。"""
        if floor is None:
            return self.unchecked.append('floor：没有写资源底线')
        if not isinstance(floor, dict) or not all(_num(v) for v in floor.values()):
            return self.defects.append('floor：须是 {supply_t 或格号: T 数}' + ('；' + _odd(floor.items()) if isinstance(floor, dict) else ''))
        spots = {k: self._spot(k) for k in floor if k.casefold() != 'supply_t'}
        for k, n in sorted(floor.items()):
            if k.casefold() != 'supply_t':
                same = sorted(x for x in spots if x != k and spots[x][0] == spots[k][0])
                why = self._unfit(k, '底线 {}'.format(spots[k][1]))
                at, k = spots[k][0], spots[k][1] + self._mark(k)      # 往下 at 用来查盘面，k 只用来写说明
                if why and why[0]:
                    self.defects.append('底线 {}：计划写 {}，但它{}'.format(k, _t(n), why[1]))
                    continue
                snap = self.board.snap()
                if same and not why and snap is not None:    # 与 check_stocks 对重复声称的处理相同
                    self.unchecked.append('底线 {}：计划写 {}，与 {} 指同一格 {}，重复声称，分不清该合计还是同一笔，没有比较'.format(
                        k, _t(n), '、'.join(same), at))
                    continue
                have = None if why or snap is None else self.board.stocks().get(at, 0)
                held = 0 if have is None else self.board.reserved_by_hex()[0].get(at, 0)
                if held and self.shaky():
                    self.unchecked.append('底线 {}：没有完整的执行账或记忆库，预留数不可靠，没有算扣掉预留后的可用量'.format(k))
                    held = 0
                split = held and '（总量 {}、正式预留 {}、可用 {}）'.format(_t(have), _t(held), _t(max(0, have - held))) or ''
                if have is None:
                    self.unchecked.append('底线 {}：计划写 {}，{}'.format(k, _t(n), why[1] if why else self.no_save() if snap is None else '读不出这一格的补给数量'))
                elif n > have and self.board.unplaced_supply():      # 读出的只是下限：不超过它的照样成立
                    self.unchecked.append('底线 {}：计划写 {}，读出 {}；{}'.format(
                        k, _t(n), _t(have), calc_review.unplaced_why(self.board.unplaced_supply())))
                elif n > have and self.board.unowned_supply().get(at):
                    self.unchecked.append('底线 {}：计划写 {}，读出 {}；这一格另有 {}'.format(
                        k, _t(n), _t(have), calc_review.unowned_why(self.board.unowned_supply()[at])))
                elif n > have and any(p['hex'] in (None, at) for p in self.board.stray_supply()):
                    self.unchecked.append('底线 {}：计划写 {}，读出 {}；{}'.format(k, _t(n), _t(have), calc_review.stray_why(
                        [p for p in self.board.stray_supply() if p['hex'] in (None, at)])))
                elif n > have:
                    self.defects.append('底线 {}：计划写 {}，盘面只有 {}{}'.format(k, _t(n), _t(have), split))
                else:
                    self.checked.append('底线 {} {} 不超过盘面的 {}{}'.format(k, _t(n), _t(have), split))
                    if split and n > max(0, have - held):    # floor 对的是现有量（directions/L3.md），所以只提醒
                        self.unchecked.append('底线 {}：计划写 {}，没有超过总量，但超过扣掉正式预留后的可用量{}。底线按总量核，'
                                              '预留付出后能否守住没有核'.format(k, _t(n), split))
                continue
            have, rest = self.total(), {d: next((v for x, v in (f or {}).items() if x.casefold() == 'supply_t' and _num(v)), 0)
                                        for d, f in others.items() if isinstance(f, (dict, type(None)))}
            unread = sorted(d for d, f in others.items() if isinstance(f, dict)
                            and any(x.casefold() == 'supply_t' and not _num(v) for x, v in f.items()))
            blind = 0
            if have is None:                                 # 有数量读不出的：其余的合计仍是下限，不超过它的照样成立
                have, blind = self.at_least()
            gaps = [] if have is None else [x.format(k) for x, k in (
                ('有 {} 枚补给或运输算子的数量读不出', blind), ('有 {} 枚补给或运输算子的位置读不出', self.uncounted()),
                ('主图上另有 {}', self.unowned() and calc_review.unowned_why(self.unowned(), '补给或运输算子'))) if k]
            if have is None:
                self.unchecked.append('底线 supply_t：' + (self.no_save() if self.board.snap() is None else '数据包没有登记主图，算不出总量'))
            elif n + sum(rest.values()) > have and gaps:
                self.unchecked.append('底线 supply_t：计划写 {}，其他方向已定 {}，读出 {}；{}，没有计入，总量可能更多'.format(
                    _t(n), _t(sum(rest.values())), _t(have), '；'.join(gaps)))
            elif n + sum(rest.values()) > have and self.board.stray_supply(whole=True):
                self.unchecked.append('底线 supply_t：计划写 {}，其他方向已定 {}，读出 {}；{}'.format(
                    _t(n), _t(sum(rest.values())), _t(have), calc_review.stray_why(self.board.stray_supply(whole=True))))
            elif n + sum(rest.values()) > have:
                self.defects.append('底线 supply_t：计划写 {}，其他方向已定 {}，盘面上本方总共 {}'.format(_t(n), _t(sum(rest.values())), _t(have)))
            elif unread:                                         # 上面按 0 计的：只够判超过，不够判通过
                self.unchecked.append('底线 supply_t：计划写 {}，盘面{} {}；{} 已发布的底线不是非负的有限数，算不出合计'.format(
                    _t(n), '读出' if gaps else '总量', _t(have), '、'.join(unread)))
            else:
                self.checked.append('底线 supply_t {}，连同其他方向的 {}，不超过盘面{} {}'.format(
                    _t(n), _t(sum(rest.values())), '上已读出的（实际不会更少）' if gaps else '总量', _t(have)))

    # ORG --------------------------------------------------------------------
    def ORG(self):
        due = self.frame('ORG')
        b = self.body
        if not isinstance(b, dict) or 'template' in b:
            return
        bodies = self.under(due, ('L4',))
        rows = b.get('directions')
        if not isinstance(rows, list) or not rows or not all(isinstance(d, dict) and _text(d.get('id')) for d in rows):
            return self.defects.append('directions：须列出重组后的每个方向 {id, goals, axes}')
        ids, was = [d['id'] for d in rows], list(self.s.get('directions') or [])
        for d in sorted({x for x in ids if ids.count(x) > 1}):
            self.defects.append('方向 {}：写了 {} 次，编号须唯一'.format(d, ids.count(d)))
        grand = self.records('grand')
        for d in rows:
            goals = d.get('goals')
            if not isinstance(goals, list) or not goals or not all(_text(g) for g in goals):
                self.defects.append('方向 {} 的 goals：没有关联任何 L4 目标'.format(d['id']))
                continue
            for g in goals:
                if not grand:
                    self.unchecked.append('方向 {} 关联的 L4 目标 {}：记忆库没有 L4 目标记录可对'.format(d['id'], g))
                elif g not in grand or grand[g]['data'].get('status') != 'active':
                    self.bad('方向 {} 关联的 L4 目标'.format(d['id']), g, '记忆库里激活的 ' + '、'.join(
                        sorted(k for k, r in grand.items() if r['data'].get('status') == 'active')))
                else:
                    self.checked.append('方向 {} 关联的 L4 目标 {} 已激活'.format(d['id'], g))
        self.handover(b.get('handover') or [], ids, was, bodies)
        if was:
            fresh = sorted(set(ids) - set(was))
            if fresh:
                self.unchecked.append('新方向 {}：须先在方向台登记，这里不能替它登记'.format('、'.join(fresh)))
        else:
            self.unchecked.append('原有方向的去向：席位没有登记方向')
        self.unchecked.append('兵力、机动轴线和责任区：正文没有可对盘面的固定写法')

    def handover(self, rows, ids, was, bodies):
        """交接表。撤掉的方向和它名下没办完的事项都要有去向。"""
        if not isinstance(rows, list) or not all(isinstance(h, dict) and all(_text(h.get(k)) for k in ('task', 'from', 'to')) for h in rows):
            return self.defects.append('handover：每行须写 {task, from, to, reserved_t}')
        items = self.s.get('items') or {}
        key = 'L2:{}'.format(self.now)
        plan = bodies.get(key) or {}
        tasks = {t['id'] for t in plan.get('tasks') or [] if isinstance(t, dict) and _text(t.get('id'))}
        blind = (self.s['plans'].get(key) or {}).get('status') == 'valid' and key not in bodies
        home = lambda t: str((items.get(t) or {}).get('lineage') or '').partition('/')[0]
        for h in rows:
            what = '交接 {}'.format(h['task'])
            if h['task'] not in items and h['task'] not in tasks:
                if blind:
                    self.unchecked.append(what + '：不在事项表里，本回合计划的正文读不出')
                else:
                    self.defects.append(what + '：正式事项和本回合计划里都没有它')
            elif home(h['task']) in was and home(h['task']) != h['from']:
                self.bad(what + ' 的 from', h['from'], home(h['task']))
            elif was and h['from'] not in was:
                self.bad(what + ' 的 from', h['from'], '已登记的 ' + '、'.join(was))
            else:
                self.checked.append(what + '：事项存在，原方向相符' if h['task'] in items else what + '：在本回合计划里')
            if h['to'] not in ids:
                self.bad(what + ' 的 to', h['to'], 'directions 里的 ' + '、'.join(ids))
        moved = {h['task'] for h in rows}
        for t in sorted(items):
            if home(t) in was and home(t) not in ids and items[t].get('status') != 'done' and t not in moved:
                self.defects.append('事项 {}：原属的 {} 不在重组后的方向里，交接表没有写它归谁'.format(t, home(t)))
        for d in was:
            if d not in ids and not any(h['from'] == d for h in rows) and not any(home(t) == d for t in items):
                self.defects.append('方向 {}：不在重组后的方向里，交接表也没有写它的去向'.format(d))
        given = [h['reserved_t'] for h in rows if h.get('reserved_t') is not None]
        if not all(_num(n) for n in given):
            return self.defects.append('handover 的 reserved_t：' + _odd(
                [(h['task'], h['reserved_t']) for h in rows if h.get('reserved_t') is not None]))
        if not sum(given):
            return
        if self.shaky():
            return self.unchecked.append('交接的预留 {}：没有完整的执行账或记忆库可对'.format(_t(sum(given))))
        have = sum(self.board.reserved().values())
        if sum(given) > have:
            return self.defects.append('交接的预留：计划合计 {}，正式账上未付的预留共 {}'.format(_t(sum(given)), _t(have)))
        self.checked.append('交接的预留合计 {} 不超过正式账上的 {}'.format(_t(sum(given)), _t(have)))
        self.unchecked.append('交接的预留逐笔属于哪一项：只核了合计')

    # L4 ---------------------------------------------------------------------
    def L4(self):
        self.frame('L4')
        b = self.body
        if not isinstance(b, dict) or 'template' in b:
            return
        self.unchecked.append('照这个目标组合能否取胜、得分够不够：没有核')
        conds = self.board.pkg.victory()['conditions']
        listed = '；'.join('{}. {}'.format(n, c['text'][:40]) for n, c in enumerate(conds, 1))
        refs = b.get('victory')
        if refs is None:                                     # 没有单列时，正文里原样抄了条文也算引用
            said = json.dumps([b.get('objective'), b.get('success')], ensure_ascii=False)
            refs = [n for n, c in enumerate(conds, 1) if json.dumps(c['text'], ensure_ascii=False)[1:-1] in said]
        if not isinstance(refs, list) or not refs:
            return self.defects.append('victory：没有写这份总战略对应哪条胜利条件，写成条号或原文的列表。启动交接包登记的有 ' + listed)
        for ref in refs:
            n = ref if isinstance(ref, int) and not isinstance(ref, bool) else \
                next((i for i, c in enumerate(conds, 1) if c['text'] == ref), None)
            if n is None or not 1 <= n <= len(conds):
                self.bad('victory', ref, '启动交接包登记的 ' + listed)
                continue
            c = conds[n - 1]
            if c.get('side') in (None, 'public', self.side):
                self.checked.append('胜利条件 {}“{}”已登记，适用于本方'.format(n, c['text'][:40]))
            else:
                self.unchecked.append('胜利条件 {} 属于 {}：是否意在阻止对方达成，须看正文'.format(n, c['side']))


def basis(level, s, package):
    """这一层有没有正式依据可核。没有时不登记核验件。"""
    if level == 'L3':
        return not (s.get('links') or {}).get('plan')
    return level != 'L4' or bool(package.victory()['conditions'])


def checker(seat, caller, board, level):
    """宿主的 checks['check:<level>']。seat() 返回席位库此刻的正式状态。抛出异常会让发布没有原因可说，所以读不到的都写成 defects。"""
    def checked(payload):
        try:
            c = Check(caller, board, seat(), payload)
            getattr(c, level)()
            out = c.verdict(level)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, ZeroDivisionError, OSError, sqlite3.Error,
                base.PerceptionError) as e:
            # OverflowError：几个各自合格的极大整数相加后换算不成浮点。ZeroDivisionError：数据包格网的格距是 0
            stale = isinstance(e, ValueError) and '读点' in str(e)
            out = dict(ok=False, defects=[('过期：' if stale else '核验没有完成（{}）：'.format(type(e).__name__)) + str(e)],
                       checked=[], unchecked=['没有核完，其余各项都没有结论'], recheck=[], by='tool:roles/integration/plan_checks.py ' + level)
        checked.last = dict(step=(payload.get('instruction') or {}).get('id'), verdict=out)
        return deepcopy(out)
    checked.last = None
    return checked
