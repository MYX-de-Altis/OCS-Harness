"""由存档、席位库、记忆库、执行账和启动交接包生成回合工具要的盘面来源（turn_tools 的 source）。只读，Python 3.6+。

  board = BoardProjection(project, side)          作 roles.scoped_host.ScopedHost 的 board
  source = board(name, ctx, args)                 不含 ctx；存档指纹、时点与 ctx 不符时抛 ValueError
  rows = board.report(name, ctx, args)            该工具的每项需要：{need, status: ready|missing|not_due|note, source|code, reason}
                                                  note 只是说明（如格号来自未对照图幅），不是缺口
  body = board.review(name, args, result, ctx)    核算工具的参数与盘面复核，见 calc_review.py

取不到的一律列为缺口，写明缺哪张表、由谁补，不填占位值。缺口经 source.projection_missing 交给工具：工具自己已经报缺时
才附在后面作说明，不会让查全了的结果变成不全。会让结果不可信的（日历与盘面矛盾等）写进该项来源自己的 gaps，由工具照常计入。

| 工具 | 能给的 | 给不出的 |
| transport.network | 数据包已登记的路网 | 路网表、各段运力、断轨状态 |
| scenario.weather | 执行账里的天气骰；没有时取记录板标志，与入场声明核对 | 标志是否属于本回合、声明没写的分区和飞行栏，由用户补 |
| scenario.arrivals | 日期、由交接包换算的日程；登记了到达表扩展（startup/extensions.py）时的逐项到达日和算子 | 入场格；撤回、换装等要人读的条目 |
| scenario.special(s) | 数据包规则表、调度器事实、各堆补给余额 | 逐格资格事实、未登记的剧本条目 |
| actions.legal | 存档、待决、预留与事件账、区域文件 | 宿主核定的候选实例（options）、移动范围（movement） |
| phase.survey/close | 待决、已入账事件、事实 | 各主题的应办项枚举（正式循环由 Runtime.bind_survey 做） |
| rules.verify | 无 | 逐事件的规则实例与双快照（由回执核验提供） |

执行账和记忆库都没有时，给了 reservations（reservation_check.open_book）就自动派低档子任务核实有没有预留，结论见 books_state()；
没给时只在来源里带上核实请求 reservation_check，由宿主派。登记和派出都在 reservation_check.py，本文件自己不写任何东西。

本回合天气的补入位置：启动阶段的入场信息 entry.weather（或 structured/point.json 的 weather），写成 {区: {ground, flight}}；
封存以后由部署方经 weather(turn, snapshot) → {value, source_ref} 或 None 交来用户当场确认的值，正式登记处是
roles/integration/weather_book.py（roles/cli.py confirm-weather），正式适配器已接上。两处都没有时只报缺。
"""
import hashlib
import json
import lzma
import re
import sqlite3
import struct
import sys
import zipfile
import zlib
from contextlib import closing
from copy import copy, deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(ROOT / 'vassal'), str(ROOT / 'loop'), str(ROOT / 'memory')):
    if _p not in sys.path:
        sys.path.append(_p)

from perception import base, reader                       # noqa: E402
from perception import weather as track                   # noqa: E402

FILL_WEATHER = '由用户确认本回合天气：启动入场信息 entry.weather 写成 {区: {ground, flight}}，封存后用 roles/cli.py confirm-weather 登记（正式适配器会读它）'


def _sha(path):
    h = hashlib.sha256()
    with open(str(path), 'rb') as f:
        for part in iter(lambda: f.read(1 << 20), b''):
            h.update(part)
    return h.hexdigest()


def _rows(path, sql, *args):
    with closing(sqlite3.connect(Path(str(path)).resolve().as_uri() + '?mode=ro', uri=True, timeout=30)) as db:
        return db.execute(sql, args).fetchall()


# reader.read_save 自己没有转成 PerceptionError、而原因在输入上的异常。别的（AttributeError、NameError、断言等）是程序错误，照常冒出
BAD_ZIP = (zlib.error, lzma.LZMAError, EOFError,             # 压缩数据损坏、短了一截
           struct.error,                                     # 压缩包的扩展字段损坏
           RuntimeError)                                     # 压缩包加了密；压缩方式不支持（NotImplementedError）
BAD_DATA = (LookupError, ValueError, TypeError,              # 存档正文是空的、模组信息的编码不认识；数据包的表缺键、类型不对
            ArithmeticError,                                 # 数据包格网的格距是 0 或小得没法算
            re.error)                                        # 数据包的名称规则不是合格的正则


def _told(e):
    """异常写成“类型：原因”。"""
    kind = type(e)
    return '{}：{}'.format(kind.__name__ if kind.__name__ != 'error' else kind.__module__ + '.error', str(e) or '没有说明')


def _busy(e):
    """文件被占用、暂时打不开时系统给的错误，没有则为 None。zipfile 和 reader 会把它包成别的异常，所以沿 __context__ 往里找。"""
    while e is not None and not (isinstance(e, OSError) and e.errno is not None):      # bz2 数据损坏也是 OSError，没有 errno
        e = e.__context__
    return e


def _fold(x):
    return ''.join(c for c in str(x).casefold() if c.isalnum())


class _Needs(object):
    """一个工具的来源和逐项说明。"""

    def __init__(self):
        self.source, self.rows = {}, []

    def ready(self, need, origin, **fields):
        self.source.update(fields)
        self.rows.append(dict(need=need, status='ready', source=origin))

    def missing(self, need, code, reason, *path):
        self.rows.append(dict(need=need, status='missing', code=code, reason=reason, path=[str(p) for p in path or (need,)]))

    def later(self, need, reason):
        self.rows.append(dict(need=need, status='not_due', reason=reason))

    def note(self, need, reason):
        self.rows.append(dict(need=need, status='note', reason=reason))


class BoardProjection(object):
    def __init__(self, project, side, branch='main', weather=None, reservations=None):
        self.project, self.side, self.branch, self._confirmed = Path(str(project)).resolve(), side, branch, weather
        self._book = reservations                            # reservation_check.ReservationBook，两本账都没有时核实预留用
        self._cache, self._snap_why = {}, None
        self._seat_at = None                                 # _seat() 正装到哪一项；中途失败时停在那里，装好后为 None
        self._unsaid = None                                  # snap() 暂时读不到、原因还没有问走的那个读点

    # 正式来源 ----------------------------------------------------------------
    def _seat(self, ctx):
        """席位库、交接包、记忆库此刻的内容。读点须与 ctx 相同。"""
        from roles import state
        from scoped_view import read_formal
        from startup.package import Package
        import store
        if (ctx['side'], ctx['branch'], ctx['viewer']) != (self.side, self.branch, self.side):
            raise ValueError('盘面投影属于另一席位或分支')
        ws, control = state.session_modules()
        sess = ws.load(self.project)
        self.run = ws.layout(self.project, sess, self.side, self.branch)['run']
        s = read_formal(self.run)['state']
        now = {k: s['clock'].get(k) for k in ('turn', 'sop', 'first')}
        if s['snapshot'] != ctx['snapshot'] or now != ctx['clock']:
            raise ValueError('席位库的盘面或时点与读点不同')
        self.s, self.links = s, dict(s.get('links') or {}, **control.formal_links(self.project, sess, self.side, self.branch))
        self._seat_at, self._unsaid = '启动交接包', None
        self.pkg = Package.open(self.project, s['startup']['seal'])
        self._seat_at = '数据包'
        self.pack_info, self.pack = self.pkg.pack(), None
        try:
            self.pack = base.Pack(self.pack_info['pack_dir'])
        except base.PerceptionError:
            pass                                             # 启动阶段自建的包可能只有部分表，工具自己会报缺
        self._seat_at = '记忆库和执行账'
        path = self.links.get('memory')
        m = store.get(path) if path and Path(path).is_file() else None
        self.m = m if m and m['snapshot'] == s['snapshot'] else None
        self.log = self.links.get('execlog') if not self.links.get('trial') and \
            Path(self.links.get('execlog') or '-').is_file() else None
        self._seat_at = '入场信息'
        self.entry = self.pkg.entry()
        self._save_path = self._seat_at = None

    def save(self):
        """与读点指纹相同的存档文件。登记处依次是记忆库、交接包、执行账（含留底）；都对不上时返回 None。

        有登记的文件打不开、执行账读不出时先看其余各处，仍没有对得上的才抛那个错误（OSError、sqlite3.DatabaseError）：
        读不到的那一份可能就是，不能说成没有。"""
        want = self.s['snapshot']
        if self._save_path or not want:
            return self._save_path
        m, out, fault = self.m or {}, [], None
        out += [Path(m['batches'][-1]['root']) / 'turn.vsav'] if m.get('batches') else []
        out += [(m.get('origin') or {}).get('vsav'), self.pkg.setup().get('path')]
        if self.log:
            try:
                out += [r[0] for r in _rows(self.log, 'select path from snapshot where sha=?', want)]
            except sqlite3.DatabaseError as e:
                fault = e
            out += [Path(self.log + '.saves') / want / n for n in ('turn.vsav', 'board.vsav')]
        for p in out:
            try:
                if p and Path(str(p)).is_file() and _sha(p) == want:
                    self._save_path = Path(str(p))
                    return self._save_path
            except OSError as e:
                fault = fault or e
        if fault:
            raise fault
        return None

    def snap(self):
        """本方视角的盘面。没有按读点装好、没有数据包、存档找不到或读不出时返回 None，原因见 snap_problem()。

        同一读点只读一次，失败也记住；文件被占用这类暂时的失败不记，下次调用重读。"""
        if self._seat_at or not hasattr(self, 's'):
            self._snap_why = '盘面还没有按读点装好，' + (
                '装到{}时中断，它和其后各项都不能用'.format(self._seat_at) if self._seat_at else '没有可对照的存档')
            return None
        key, why = ('snap', self.s['snapshot']), ('why', self.s['snapshot'])
        if key not in self._cache:
            got, self._snap_why, again = self._read_snap()
            self._cache = {} if again else {key: got, why: self._snap_why}      # 只留当前盘面
            self._unsaid = key if again else None
            if again:
                self._save_path = None                       # 重读时连存档在哪里也重新找
            return got
        self._snap_why = self._cache.get(why)
        return self._cache[key]

    def _read_snap(self):
        """读一次盘面 → (盘面或 None, 读不出的原因或 None, 是否暂时读不到)。"""
        if not self.pack:
            return None, '没有数据包，读不出盘面', False
        try:
            path = self.save()
        except (OSError, sqlite3.DatabaseError) as e:
            return None, '找不到与读点指纹相同的存档，登记的{}：{}'.format('文件打不开' if isinstance(e, OSError) else '执行账读不出', _told(e)), True
        if not path:
            return None, '找不到与读点指纹相同的存档', False
        try:
            return reader.read_save(str(path), self.pack, viewer=self.side), None, False
        except RecursionError:                               # 它也是 RuntimeError，但属于程序错误
            raise
        except (base.PerceptionError, OSError) + BAD_ZIP + BAD_DATA as e:
            busy = _busy(e)
            why = _told(busy) if busy else e.message if isinstance(e, base.PerceptionError) else _told(e)
            return None, '存档读不出：' + why + ('（存档内容或数据包的表不合格式）' if isinstance(e, BAD_DATA) else ''), busy is not None

    def snap_problem(self):
        """整份盘面读不出的原因（没有按读点装好、没有数据包、找不到存档、存档读不出）。读得出时返回 None。

        snap() 刚因暂时的失败返回 None 时，说的是那一次的原因，不重读；再问才重读。"""
        told, self._unsaid = self._unsaid, None
        if told and not self._seat_at and told == ('snap', self.s['snapshot']):
            return self._snap_why
        got, self._unsaid = self.snap(), None
        return None if got is not None else self._snap_why or '找不到或读不出与读点指纹相同的存档'

    def grid_table(self):
        """这份存档的格网表（hexgrid.Grid），图板布局与 read_save 换算算子格号时所用的相同。数据包没有可用的格网时为 None。

        剧本可能只用一部分图板或换了摆放位置，那时与数据包缺省布局的表不同：有的格不在图上，有的格落在别处。
        还没有读点、存档找不到或读不出、存档没带布局时，退回数据包的缺省布局（前几种的原因见 snap_problem()）。"""
        pack, seat = getattr(self, 'pack', None), getattr(self, 's', None)
        if not pack or not seat or self._seat_at:            # 没有装好的不去读存档
            return reader.hexgrid_of(pack)
        key = ('layout', seat['snapshot'])
        if key not in self._cache:
            rows = []
            try:
                path = self.save()
                rows = reader._segment().read(str(path))[1] if path else []
            except RecursionError:
                raise
            except (OSError, sqlite3.DatabaseError, zipfile.BadZipFile, LookupError, ValueError) + BAD_ZIP as e:      # snap() 认作读不出的
                if _busy(e) or isinstance(e, sqlite3.DatabaseError):                     # 暂时读不到的不记，下次重读
                    return reader.hexgrid_of(pack)
            self._cache[key] = [r for r in rows if r.split('\t', 1)[0].endswith('BoardPicker')]      # 只留布局那几行
        return reader.hexgrid_of(pack, self._cache[key])

    def _spots(self):
        """(按这份存档的图板布局的数据包视图, 它的格网表)，认格号用。没有数据包时都是 None。"""
        from .board_facts import laid_out
        pack = getattr(self, 'pack', None)
        table = self.grid_table() if pack else None
        return laid_out(pack, table) if pack else None, table

    def hex_collated(self, name):
        """这个格号（写法不限）是否和印刷地图对照过：True / False；说不准为 None：盘面读不出、格号认不出，或数据包没有登记对照范围。
        规则见 perception/reader.hex_collated，按这份存档的图板布局认格。"""
        from .calc_review import spell
        at = spell(self, name)[0] if self.snap() is not None else None
        return None if at is None else reader.hex_collated(self._spots()[0], at)

    def uncollated_hexes(self):
        """格号来自未和印刷地图对照过的图幅的格 {格: 主图上有几枚算子}，不分阵营。stocks() 等按格的结果凡是键在这里的，格号都没有对照过。"""
        pack, out = getattr(self, 'pack', None), {}
        main = (pack.meta.get('maps') or {}).get('main') if pack else None
        for p in (self.snap() or {}).get('pieces', []):
            if p.get('hex_uncollated') and p['hex'] and (not main or p.get('map') == main):
                out[p['hex']] = out.get(p['hex'], 0) + 1
        return out

    def _note_uncollated(self, n):
        """给用到格号的工具附一条说明，并在各格余额上带标记。只说明，不算缺口。"""
        rows = self.uncollated_hexes()
        for h in rows:
            if h in n.source.get('available', {}):
                n.source['available'][h]['SP']['hex_uncollated'] = True
        if rows:
            n.note('hex_uncollated', '有 {} 枚算子的格号来自未和印刷地图对照过的图幅（{} 格），格号照给，与印刷地图可能不一致'.format(
                sum(rows.values()), len(rows)))

    def stocks(self):
        """本方盘上的散装补给，{格: T}。同格各枚相加；有一枚读不出数量的格记为 None。只算散装，车载的见 loaded_supply()。

        只算数据包登记的主图（board_facts 的 on_map 就是它）：别的图板可能换算出同名格号，那里的不计入任何格。
        数据包没有登记主图时不区分图板。
        所在格或归属读不出的也不在内，见 unplaced_supply()、unowned_supply()。不扣预留。整份盘面读不出时为空，须先看 snap_problem()。"""
        pack = getattr(self, 'pack', None)
        main = (pack.meta.get('maps') or {}).get('main') if pack else None
        out = {}
        for p in (self.snap() or {}).get('pieces', []):
            if main and p.get('map') != main:
                continue
            if p['side'] == self.side and p['category'] == 'supply' and p['hex']:
                n = p['state'].get('T')
                out[p['hex']] = None if n is None or out.get(p['hex'], 0) is None else out.get(p['hex'], 0) + n
        return out

    def loaded_supply(self):
        """本方运输类算子所载的补给，{格: T}，不在 stocks() 里。有一枚读不出装载量的格记为 None（辆数见 unread_loads()），空车记 0。
        图板范围与 stocks() 相同。所在格或归属读不出的不在内，见 unplaced_transport()。"""
        return {h: None if None in loads else sum(loads) for h, loads in self._loads().items()}

    def unread_loads(self):
        """有本方运输算子读不出装载量的格 {格: (读不出的辆数, 其余各辆合计 T)}。读不出的可能是空车，也可能载着补给。"""
        return {h: (loads.count(None), sum(n for n in loads if n is not None)) for h, loads in self._loads().items() if None in loads}

    def _loads(self):
        """{格: [各辆的装载量]}，图板范围与 stocks() 相同。"""
        pack = getattr(self, 'pack', None)
        main = (pack.meta.get('maps') or {}).get('main') if pack else None
        out = {}
        for p in (self.snap() or {}).get('pieces', []):
            if (not main or p.get('map') == main) and p['side'] == self.side and p['category'] == 'transport' and p['hex']:
                out.setdefault(p['hex'], []).append(self.load_of(p))
        return out

    def load_of(self, p):
        """一枚补给或运输算子的 T 数，读不出为 None。

        读得出的空车 T 本来就是 0。点数层超过数据包 transport.max_points 的（延补队），vassal/board.py fields() 不给 T；
        这时若它的装载图层停在每条同名读法都记 0 的一档，就是空的，也给 0。其余没有 T 的分不清是空车还是读不出。"""
        n, pack = p['state'].get('T'), getattr(self, 'pack', None)
        if n is not None or p['category'] != 'transport' or not pack:
            return n
        prof, layers = pack.meta.get('board') or {}, p.get('layers') or {}
        keys = [(prof.get('transport') or {}).get(k) for k in ('per_point', 'total')]
        seen = [r['values'][layers[r['label']] - 1] if 1 <= layers[r['label']] <= len(r['values']) else None
                for r in prof.get('layers') or () if r.get('key') in keys and r.get('label') in layers and isinstance(r['values'], list)]
        return 0 if seen and all(type(x) is int and x == 0 for x in seen) else None

    def unplaced_transport(self):
        """没有计入 loaded_supply() 任何一格、但可能是本方车载补给的运输算子 [{id, name, side, hex, T, why}]。空车也列，T 为 0。

        side 是本方的：所在格说不清，hex 为 None，规则与 unplaced_supply() 相同。
        side 为 None 的：归属读不出。hex 是它所在的格，只关系到那一格；所在格也说不清的为 None，可能在任何一格。"""
        pack, out = getattr(self, 'pack', None), []
        main = (pack.meta.get('maps') or {}).get('main') if pack else None
        for p in (self.snap() or {}).get('pieces', []):
            if p['category'] != 'transport' or p['side'] not in (self.side, None):
                continue
            lost, at = p.get('unknown') or (), p['hex']
            why = '位置读不出' if 'position' in lost else '在主图上但格号读不出' if 'hex' in lost else None
            if why is None and (p['side'] is not None or not at or main and p.get('map') != main):
                continue                                     # 格号读得出的本方算子已计入；摆在别的图板上的不算
            why = '，'.join(x for x in ('归属读不出' if p['side'] is None else None, why) if x)
            out.append(dict(id=p['id'], name=p['name'], side=p['side'], hex=at, T=self.load_of(p), why=why))
        return out

    def unplaced_supply(self):
        """所在格说不清的本方散装补给 [{id, name, T, why}]：位置读不出，或在主图上而格号读不出。它们不在 stocks() 里。

        落在没有和印刷地图对照过的图幅上的有格号（带 hex_uncollated），已按格计入，不在这里。"""
        out = []
        for p in (self.snap() or {}).get('pieces', []):
            lost = p.get('unknown') or ()
            why = '位置读不出' if 'position' in lost else '在主图上但格号读不出' if 'hex' in lost else None
            if why and p['side'] == self.side and p['category'] == 'supply':
                out.append(dict(id=p['id'], name=p['name'], T=p['state'].get('T'), why=why))
        return out

    def unowned_supply(self):
        """归属读不出的散装补给 {格: [算子…]}，算子是 snap() 里的原样。可能是本方的，stocks() 没有计入。

        图板范围与 stocks() 相同。格号或位置也读不出的列在键 None 下。已知属于对方的不在内。"""
        from .board_facts import _roles
        pack = getattr(self, 'pack', None)
        main, roles = _roles(pack) if pack else (None, {})
        out = {}
        for p in (self.snap() or {}).get('pieces', []):
            if p['side'] is None and p['category'] == 'supply' and (
                    not main or p.get('map') is None or roles.get(p['map']) == 'on_map'):
                out.setdefault(p['hex'], []).append(p)
        return out

    def stray_supply(self, whole=False):
        """可能是本方散装补给、却没有计入任何一格的算子 [{id, name, T, hex, why}]。hex 为 None 的可能在任何一格，否则只关系到那一格。

        两种：归属和所在格都读不出的补给；归属读不出的遮蔽算子。reader 先认归属再遮蔽，side 等于本方的不会成为 masked；但算子的
        权限名、归属表和名称规则都对不上阵营时，side 为 None，本方自己遮蔽的也会被当成对方的清掉身份。side 是对方的不列。
        不列：别的图板上的、已知是空的。格号读得出的无主补给见 unowned_supply()。
        whole=True 供核主图总量：连运输算子也列，不列主图上归属读不出的补给和运输算子（plan_checks 的 unowned() 管）。"""
        pack, out = getattr(self, 'pack', None), []
        main = (pack.meta.get('maps') or {}).get('main') if pack else None
        for p in (self.snap() or {}).get('pieces', []):
            masked, at, placed = p['category'] == 'masked', p['hex'], p.get('map') is not None      # 遮蔽算子的 unknown 不写位置
            if p['side'] is not None or not (masked or p['category'] in (('supply', 'transport') if whole else ('supply',))):
                continue
            if p['state'].get('T') == 0 or placed and main and p['map'] != main or not masked and (placed if whole else at):
                continue
            why = '被遮蔽且归属读不出，看不出是不是补给' if masked else '归属读不出'
            why += '' if at else '，在主图上但格号读不出' if placed else '，位置也读不出'
            out.append(dict(id=p['id'], name=p['name'], T=p['state'].get('T'), hex=at, why=why))
        return out

    def reserved(self, exclude=None):
        """{来源: T}，执行账预留与记忆库未付额度取大的一个：同一笔可能两处都记。"""
        out = {}
        if self.log:
            for source, owner, n in _rows(self.log, 'select source,owner,amount_T from reserve'):
                if owner != exclude:
                    out[source] = out.get(source, 0) + n
        for held in (unpaid(self.m), self._checked_held()):
            for k, n in held.items():
                out[k] = max(out.get(k, 0), n)
        return {k: n for k, n in out.items() if n}

    def _checked_held(self):
        """两本账都没有时，低档子任务核实查到的预留 {来源: T}；没有核过、没有预留或有账可查时为空。只读，不派任务。"""
        book = getattr(self, '_book', None)
        if book is None or self.log or self.m:
            return {}
        from . import reservation_check
        row = book.find(reservation_check.request(self)['id'])
        return dict(row['result']['held']) if reservation_check.settled(row) else {}

    def books_state(self):
        """预留数靠不靠得住 → (状态, 依据)。各处核预留都用这一个判断。

        behind      有已确认的事件不在登记的执行账里，依据是这些事件的编号
        ready       有执行账或记忆库，依据为 None；或两本账都没有而低档子任务已核清，依据是核实登记的那一项
        unverified  两本账都没有，也还没有核清。依据同上。给了 reservations 时这一问就把核实派出去，同一盘面和账只派一次"""
        left = self.unlogged()
        if left:
            return 'behind', left
        if self.log or self.m:
            return 'ready', None
        from . import reservation_check
        req, book = reservation_check.request(self), getattr(self, '_book', None)
        row = book.ask(req) if book is not None else dict(
            id=req['id'], body=req, state=reservation_check.ASKED, note='没有接登记处，由宿主派给低档子任务', result=None)
        return 'ready' if reservation_check.settled(row) else 'unverified', row

    def reserved_by_hex(self):
        """reserved() 归到格 → ({规范格号: T}, 对不到格的 [{key, T, why}])。前者可与 stocks() 逐格对照。

        键是格号时写法不限；是本方散装补给的算子编号时归到它所在的格，它的 T 就在那一格的库存里（memory/store.py resources()，
        vassal/check.py stock()）。运输算子的编号指车载补给，不在 stocks() 里，列为对不到格。
        几个键归到同一格时，两本账各自合计再取大的一个，与 reserved() 相同：同一笔可能两处写法不同。"""
        from .calc_review import spell
        snap, pack, books = self.snap(), getattr(self, 'pack', None), []
        for other in ('log', 'm'):                           # 两本账分开读
            one = copy(self)
            one._book = None
            setattr(one, other, None)
            books.append(one.reserved())
        books.append(self._checked_held())
        main = (pack.meta.get('maps') or {}).get('main') if pack else None
        units, have, spots, loose = {str(p['id']): p for p in (snap or {}).get('pieces', [])}, self.stocks(), {}, []
        for k in sorted(set().union(*books)):
            p = units.get(k)
            if p is None:
                at, why = spell(self, k) if pack else (k, '' if k in have else '没有数据包，认不出格号')
                why = why and why + ('；盘面读不出，也没法按算子编号找' if snap is None else '，盘面上也没有这个编号的算子')
            else:
                at = p['hex']
                why = '这枚算子归属读不出' if p['side'] is None else '这枚算子属于 {}'.format(p['side']) if p['side'] != self.side else \
                    '这是运输算子，预留的是车载补给，不在散装库存里' if p['category'] == 'transport' else \
                    '这枚算子不是补给算子' if p['category'] != 'supply' else \
                    '这枚算子不在主图上' if main and p.get('map') not in (main, None) else '' if at else '这枚算子的位置或格号读不出'
            if why:
                loose.append(dict(key=k, T=max(b.get(k, 0) for b in books), why=why))
            else:
                spots.setdefault(at, []).append(k)
        return {at: max(sum(b.get(k, 0) for k in ks) for b in books) for at, ks in spots.items()}, loose

    def committed(self):
        """本局已确认入账的执行事件，时点取下发它的指令。入场之前的历史不在内。"""
        asked, out, seen = {}, [], set(self.s.get('seen_events') or [])
        for kind, text in _rows(self.run, "select kind,body from journal where kind in ('instruction','report') order by n"):
            row = json.loads(text)
            if kind == 'instruction':
                asked[row.get('id')] = row
                continue
            ins = asked.get(row.get('id')) or {}
            if ins.get('kind') in ('EXECUTE', 'ADVANCE') and row.get('status') == 'confirmed':
                for e in row.get('events') or []:
                    if e in seen and e not in {x['id'] for x in out}:
                        out.append(dict(id=e, turn=ins['clock']['turn'], sop=ins['clock']['sop'], kind='executed'))
        return out

    def unlogged(self):
        """调度器已确认、登记的执行账里却没有的事件。非空时这本账不是（或不全是）本局所用的，不能据它判断重复和预留。"""
        booked = {r[0] for r in _rows(self.log, 'select event from event')} if self.log else set()
        return sorted({e['id'] for e in self.committed()} - booked)

    def date(self):
        """本回合历日：起始日期取交接包（没有时取天气表），按天气表的日期轨推算。"""
        from turn_tools import weather_table
        w, start = (self.pack.get('weather') if self.pack else None), self.pkg.start()
        if not w:
            return None
        begin = w.get('start') or (start.get('date') and start.get('turn') and dict(start['date'], turn=start['turn']))
        try:
            return weather_table.day_for(dict(w, start=begin), self.s['clock']['turn']) if begin else None
        except (ValueError, KeyError):
            return None

    # 对外 -------------------------------------------------------------------
    def __call__(self, name, ctx, args):
        n = self._collect(name, ctx, args)
        out = dict(n.source, pack_dir=self.pack_info['pack_dir'])
        gone = [dict(code=r['code'], path=r['path'], reason=r['reason']) for r in n.rows if r['status'] == 'missing']
        return dict(out, projection_missing=gone) if gone else out

    def report(self, name, ctx, args):
        return self._collect(name, ctx, args).rows

    def _collect(self, name, ctx, args):
        self._seat(ctx)
        n, fn = _Needs(), HANDLERS.get(name)
        if fn is None:
            n.missing(name, 'projection_unsupported', '盘面投影没有登记这个工具要的来源')
        else:
            fn(self, n, ctx, args)
        return n

    def review(self, name, args, result, ctx):
        """核算工具的结果 → 带 coverage、evidence、gaps、checks 的正文。参数逐项与盘面相符才是 complete。"""
        from . import calc_review
        self._seat(ctx)
        return calc_review.review(name, args, result, self)

    def world(self):
        """calc_review 用的规则盘面。读不出时抛 PerceptionError。"""
        from perception.world import World
        key = ('world', self.s['snapshot'])
        if key not in self._cache:
            snap = self.snap()
            base.need(snap, 'unreadable', self.snap_problem())
            base.need(not snap['unknown']['hidden_from_viewer'] and not snap['unknown']['masked'], 'not_covered',
                      '盘面有本方看不到的算子')
            self._cache[key] = World(str(self.save()), self.pack, first=self.s['clock']['first'], snapshot=snap)
        return self._cache[key]

    # 逐个工具 ----------------------------------------------------------------
    def _known_gap(self, *ids):
        """数据包 gaps.json 里登记的缺项说明：缺什么、怎么补。"""
        rows = (self.pack.get('gaps') if self.pack else None) or {}
        return '；'.join('{}。补法：{}'.format(g['what'], g['fill']) for g in rows.get('gaps', []) if g['id'] in ids)

    def _transport(self, n, ctx, args):
        kind = args.get('kind')
        t = (self.pack.get('transport') if self.pack else None) or {}
        spec = (t.get('hex_networks') or {}).get(kind)
        if (t.get('networks') or {}).get(kind):
            return n.ready('networks', '数据包 transport 表')
        if spec is None:
            return n.missing('networks', 'missing_network_table', '数据包 {} 的 transport 表没有 {} 路网（线路连通、各段运力）。{}'.format(
                self.pack_info['id'], kind, (self._known_gap('rail-network') if kind == 'rail' else '') or
                '由数据包维护者补 hexes 格边与 transport.hex_networks'), 'transport', 'networks', kind)
        n.ready('hex_networks', '数据包 transport、hexes 表')
        n.missing('network_state', 'missing_network_state', '没有登记各段是否断开和运力池本回合余量，由运输补给处理器给出',
                  'network_state', kind)

    def _weather(self, n, ctx, args):
        clock, w = self.s['clock'], self.pack.get('weather') if self.pack else None
        if not w:
            return n.missing('weather', 'missing_pack_table', '数据包没有天气表（files.weather），由数据包维护者补', 'files', 'weather')
        turn = str(clock['turn'])
        done = (self.s.get('turn_weather') or {}).get(turn) or ((self.m or {}).get('turn_weather') or {}).get(turn)
        if done:
            return n.ready('turn_weather', '执行账核实的天气骰 ' + done['event_id'], turn_weather=deepcopy(done))
        day = self.date()
        if day is None:
            return n.missing('date', 'missing_start_date', '推不出本回合历日：启动数据 victory.start_date 没有登记起始日期', 'date')
        n.ready('date', '启动交接包起始日期按日期轨推算', date=day, events=self.committed())
        due = next(int(r['sop']) for r in self.s['sop'] if r['segment'] == 'weather')
        said = self._said()
        if clock['sop'] < due or clock['sop'] == due and said is None:
            import weather_turn
            first = self.pkg.start()
            held = weather_turn.review(dict(w, start=w.get('start') or dict(first['date'], turn=first['turn'])), ctx['scenario_id'])
            if held:
                return n.missing('weather_ref', held[0]['code'], '天气表待核：' + held[0]['why'], 'weather')
            n.source['weather_ref'] = 'weather@{}:{}/{}'.format(w['version'], day['month'], day['day'])
            return n.later('turn_weather', '本回合天气还没有掷')
        zones = self._observed(w, day, said)
        n.source['observed_weather'] = dict(turn=clock['turn'], date=day, zones=zones)
        if self.entry is None or self.entry['turn'] == self.pkg.start().get('turn'):
            past = [t['key'] for m in ((self.m or {}).get('turn_weather') or {}).values() for t in m.get('tasks') or []]
            n.source['weather_triggered'] = sorted(set(past))        # 剧本开局以来的天气都在账上，条件效果的历史齐全
        row = zones.get(args.get('zone')) or dict(gaps=[], refs=[])
        if row['gaps'] or not row['refs']:
            n.missing('current_weather', 'current_weather_unconfirmed', '本回合天气节点已过，执行账没有这次天气骰。' + FILL_WEATHER,
                      'weather')
        else:
            n.ready('current_weather', '、'.join(row['refs']))

    def _said(self):
        """用户对本回合天气的声明 → (值, 来源) 或 None。"""
        got = self._confirmed(self.s['clock']['turn'], self.s['snapshot']) if self._confirmed else None
        if got:
            if not got.get('source_ref') or got.get('value') in (None, '', {}):
                raise ValueError('补入的天气须带 value 和 source_ref')
            return got['value'], str(got['source_ref'])
        e = self.entry or {}
        if e.get('turn') == self.s['clock']['turn'] and e.get('weather') is not None:
            return e['weather'], 'startup:{}:entry.weather'.format(self.pkg.ref()['id'])
        return None

    def _observed(self, w, day, said):
        """各天气区 → {ground, flight, refs, gaps}。gaps 每项是 [代号, 路径…]。"""
        snap = self.snap()
        seen = track.read(snap, self.pack) if snap else dict(ground={}, flight={}, date={}, unverified=[])
        moved = [k for k in ('month', 'day') if (seen['date'] or {}).get(k) not in (None, day[k])]
        return {z: weather_row(w, z, {k: (seen[k].get(z) or {}).get('state') for k in ('ground', 'flight')},
                               'save:{}:weather-track'.format(self.s['snapshot'][:12]) if snap else None, said, moved,
                               {k: v.get('state') for k, v in seen['ground'].items()})
                for z in w['regions']}

    def _arrivals(self, n, ctx, args):
        import initiative as ini
        from turn_tools import arrival_rules
        clock, day = self.s['clock'], self.date()
        if day is None:
            n.missing('date', 'missing_start_date', '推不出本回合历日：缺天气表的日期轨或启动数据的起始日期', 'date')
        else:
            n.ready('date', '启动交接包起始日期按日期轨推算', date=day)
        sched = self.s.get('initiative') or {}
        waiting, own = self._arrival_pieces(), self.pkg.reinforcements(self.side)
        ext = None if own else self._arrival_table(n)          # 封存的日程优先；它是空的才用扩展表
        names = {}
        for p in waiting:
            names.setdefault(p['name'].casefold(), []).append(p['id'])
        given = dict(first={int(k): v for k, v in (sched.get('turns') or {}).items() if v}, timeline=self._timeline(),
                     now=dict(turn=clock['turn'], sop=clock['sop'], first=clock['first'] or ini.fixed(sched, clock['turn'])))
        if ext:
            from startup import extensions
            cal = arrival_rules.calendar(extensions.arrival_rows(ext[0], self.side), self.side, self.pkg.sides(),
                                         source_ref=ext[1], keep_open=True, **given)
        else:
            cal = arrival_rules.from_package(self.pkg, self.side, pieces=names, keep_open=True, **given)
        block = lambda code, *path: cal['gaps'].append(dict(code=code, path=list(path)))
        landed = self._check_table(n, cal, ext[0], block) if ext else set()
        if ext and cal['gaps']:
            n.missing('calendar', 'arrival_table_incomplete', '逐项到达日和算子取自到达表扩展；入场格和要人读的条目还没有登记，'
                      '补法见数据包 extensions/README.md', 'calendar')
        elif cal['gaps']:
            n.missing('calendar', 'arrival_table_incomplete', '到达日程有没换算出来的行，启动数据须补到达日期、入场地点与算子对应', 'calendar')
        if waiting and not own and not ext:
            block('calendar_conflicts_with_board', 'calendar', self.side)
            n.missing('calendar', 'arrival_table_missing', '启动数据登记本方没有增援，存档的到达表上却有 {} 枚本方算子。{}'.format(
                len(waiting), self._known_gap('arrival-detail') or '由启动数据补抄到达表'), 'calendar')
        known = set(args.get('fulfilled') or [])
        booked = {e['id'] for e in self.committed()}
        for key in sorted(known - booked):
            block('fulfilled_not_in_event_ledger', 'fulfilled', key)
        e = self.entry
        cal['entries'] = [r for r in cal['entries'] if r['id'] not in landed]
        early = [r['id'] for r in cal['entries'] if e and r['id'] not in known and
                 (r['due']['turn'], r['due']['sop']) <= (e['turn'], e['sop'])]
        for key in early:
            block('arrival_history_unknown', 'calendar', key)
        if early:
            n.missing('fulfilled', 'arrival_history_unknown', '中途入局之前到期的 {} 项是否已入场没有记录，由用户确认'.format(len(early)),
                      'calendar')
        if args.get('returns'):
            block('returns_not_registered', 'returns')
            n.missing('returns', 'returns_not_registered', '撤回、返回队列没有正式登记处，参数里给的无法核对', 'returns')
        cal['complete'] = not cal['gaps']
        n.source['calendar'] = cal
        if cal['complete']:
            n.ready('calendar', cal['source_ref'])

    def _timeline(self):
        """{'1941-10-05': 2, …}，从起始日期往后推 240 个回合（一个月约 9 个回合，够两年多）。"""
        from turn_tools import weather_table
        w, start = (self.pack.get('weather') if self.pack else None), self.pkg.start()
        begin = w and (w.get('start') or (start.get('date') and start.get('turn') and dict(start['date'], turn=start['turn'])))
        out = {}
        if begin:
            for turn in range(begin['turn'], begin['turn'] + 240):
                try:
                    out['{year}-{month:02}-{day:02}'.format(**weather_table.day_for(dict(w, start=begin), turn))] = turn
                except (ValueError, KeyError):
                    break
        return out

    def _arrival_table(self, n):
        """本项目登记的到达表扩展 → (正文, 出处)；没有登记、或与本局不符时为 None。"""
        from startup import extensions
        from startup.scan import StartupError
        try:
            body, ref = extensions.load(self.pkg, 'arrivals')
        except (StartupError, OSError, ValueError, KeyError) as e:
            n.missing('calendar', 'arrival_extension_unusable', '登记的到达表扩展不能用：{}'.format(e), 'calendar')
            return None
        return (body, ref) if body else None

    def _check_table(self, n, cal, body, block):
        """到达表扩展与存档逐枚核对。返回入局前已到期、算子都已在地图上的条目 ID：它们已经入场，不再列为应到。"""
        from startup import extensions
        at = {str(p['id']): p for p in (self.snap() or {}).get('pieces', [])}
        chart = {str(u['id']): (u['name'], s['map']) for s in body['sheets'] if s['side'] == self.side
                 for e in s['entries'] for u in e['units']}
        chart.update({str(u['id']): (u['name'], s['map']) for s in body['sheets'] if s['side'] == self.side for u in s['unresolved']})
        entry = (self.entry['turn'], self.entry['sop']) if self.entry else None
        main, landed = (self.pack.meta.get('maps') or {}).get('main'), set()
        for r in cal['entries']:
            here = [at.get(i) for i in r['entity_ids']]
            if any(p is None or p['name'] != chart[i][0] for i, p in zip(r['entity_ids'], here)):
                block('arrival_units_differ_from_save', 'calendar', r['id'])
            elif all(p['map'] == chart[i][1] for i, p in zip(r['entity_ids'], here)):
                continue
            elif entry and (r['due']['turn'], r['due']['sop']) <= entry and all(p['map'] == main for p in here):
                landed.add(r['id'])
            else:
                block('arrival_units_left_chart', 'calendar', r['id'])
        for p in self._chart_pieces():
            if str(p['id']) not in chart:
                block('chart_unit_not_in_table', 'calendar', str(p['id']))
        todo = extensions.pending_rows(body, self.side)
        lost = sum(len(s['unresolved']) for s in body['sheets'] if s['side'] == self.side)
        if todo:
            block('arrival_entries_need_reading', 'calendar', self.side, len(todo))
        if lost:
            block('arrival_units_without_entry', 'calendar', self.side, lost)
        n.missing('calendar', 'startup_declares_no_arrivals', '启动数据登记本方没有增援，与存档到达表不符；本次改用登记的到达表扩展。'
                  '新开项目时把 startup/extensions.py rows 的输出抄进 structured/reinforcements.json', 'calendar')
        return landed

    def _chart_pieces(self):
        """存档里摆在本方到达表图幅上的全部算子和标志。图名规则取自数据包日历表。"""
        import re
        rules = ((self.pack.get('calendar') if self.pack else None) or {}).get('arrival_maps') or []
        out = []
        for p in (self.snap() or {}).get('pieces', []) if rules else []:
            hits = [(r, re.match(r['pattern'], p['map'] or '')) for r in rules]
            if any(h and r['side'].get(h.group(1)) == self.side for r, h in hits):
                out.append(p)
        return out

    def _arrival_pieces(self):
        """上面那些里可以认定属于本方的部队、飞机和运输算子。"""
        return [p for p in self._chart_pieces() if p['side'] == self.side and p['name']
                and p['category'] in ('ground', 'air', 'transport')]

    def _available(self, n):
        """各格补给余额：散装减预留。读不出数量的格给 amount=None；数值可能不对的地方逐条列为缺口，有缺口时这一项不算 ready。"""
        from . import calc_review
        gap = lambda code, reason, *path: n.missing('available', code, reason, 'available', *path)
        if self.snap() is None:
            return gap('board_unreadable', '{}，没有补给余额'.format(self.snap_problem()))
        state, basis = self.books_state()
        if state == 'behind':
            return gap('execlog_behind', '{} {}，预留数不可靠，没有给出余额'.format(
                '登记的执行账缺少已确认的事件' if self.log else '没有登记执行账，核不了已确认的事件', '、'.join(basis)))
        have, (at, loose), count = self.stocks(), self.reserved_by_hex(), len(n.rows)      # 与 plan_checks 同一归法
        n.source['available'] = {k: dict(SP=dict(amount=None if v is None else max(0, v - at.get(k, 0)), unit='T'))
                                 for k, v in have.items()}
        for h in sorted(k for k, v in have.items() if v is None):
            gap('supply_amount_unreadable', '{} 有本方散装补给，但数量读不出，余额未知，不是没有'.format(h), h, 'SP')
        ids = lambda rows: '、'.join(str(r['id']) for r in rows)
        lost = self.unplaced_supply()
        if lost:
            gap('supply_hex_unreadable', '{}。看不出是哪一格，各格余额都可能偏少。算子编号 {}'.format(calc_review.unplaced_why(lost), ids(lost)))
        for h, rows in sorted((h, rows) for h, rows in self.unowned_supply().items() if h):      # 格也读不出的在 stray_supply() 里
            gap('supply_owner_unreadable', '{} 另有 {}，没有计入余额，可能是本方的。算子编号 {}'.format(
                h, calc_review.unowned_why(rows), ids(rows)), h, 'SP')
        stray = self.stray_supply()
        for h in sorted({r['hex'] or '' for r in stray}):
            rows = [r for r in stray if (r['hex'] or '') == h]
            gap('supply_not_counted', '{}{}。算子编号 {}'.format(h and h + ' ', calc_review.stray_why(rows), ids(rows)), *((h, 'SP') if h else ()))
        if state == 'unverified':
            self._unverified(n, 'available', basis, '余额可能没有扣掉已有的预留')
        for h, t in sorted(at.items()):
            if t and h not in have:
                gap('reservation_not_deducted', '{} 登记了预留 {:g}T，盘面上这一格却没有本方散装补给，没有余额可扣'.format(h, t), h, 'SP')
        trucks = {str(p['id']) for p in self.snap()['pieces'] if p['side'] == self.side and p['category'] == 'transport'}
        for r in loose:                                      # 车载补给的预留本来就不从散装里扣
            if r['key'] not in trucks:
                gap('reservation_not_matched', '登记在 {} 的预留 {:g}T 对不到格，没有从任何余额里扣：{}'.format(r['key'], r['T'], r['why']))
        if len(n.rows) == count:
            n.ready('available', '存档里的散装补给，扣除已登记的预留' + ('（低档子任务核实，{}）'.format(basis['id']) if basis else ''))

    @staticmethod
    def _unverified(n, need, row, effect):
        """预留没有核实：列为缺口，并把核实请求交给宿主（source 的 reservation_check）。"""
        from . import reservation_check
        n.source['reservation_check'] = deepcopy(row['body'])
        n.missing(need, 'reservation_unverified', '没有执行账也没有记忆库，预留数不可靠，{}。{}'.format(effect, reservation_check.told(row)))

    def _special(self, n, ctx, args):
        n.ready('facts', '调度器登记的事实', facts=deepcopy(self.s['facts']))
        self._available(n)
        self._note_uncollated(n)
        if not (self.pack and self.pack.get('special')):
            n.missing('special', 'missing_pack_table', '数据包没有剧本专规表（files.special），由数据包维护者补', 'files', 'special')
        else:
            n.missing('eligibility', 'missing_eligibility_facts', '逐格、逐单位的资格事实和剧本 {} 的适用条目没有登记，由专规处理器按条文判定'.format(
                ctx['scenario_id']), 'facts')

    def _pending(self, n):
        """未知不等于没有：入场时标为未知、此后调度器也没有登记的，不给。"""
        if self.s['pending'] is None and self.entry and 'pending' in (self.entry.get('unknown') or []) \
                and self.s['snapshot'] == self.entry['board']['sha256']:
            return n.missing('pending', 'pending_unknown', '入场信息写明当前待决未知，由用户确认', 'pending')
        n.ready('pending', '调度器', pending=deepcopy(self.s['pending']))

    def _legal(self, n, ctx, args):
        self._pending(n)
        path = self.save()
        if path is None:
            n.missing('vsav', 'board_unreadable', '找不到与读点指纹相同的存档', 'vsav')
        else:
            n.ready('vsav', '与读点指纹相同的存档', vsav=str(path))
            self._note_uncollated(n)
        state, basis = self.books_state()
        if state == 'behind' and self.log:
            n.missing('ledger', 'execlog_behind', '登记的执行账缺少已确认的事件 {}，实际用的可能是另一本，由部署方核对 '
                      'components.executor.execlog'.format('、'.join(basis)), 'ledger')
        elif self.log or state != 'behind' and not (self.m or {}).get('batches'):
            shas = [r[0] for r in _rows(self.log, 'select batch_sha from batch where start=?', self.s['snapshot'])] if self.log else []
            ids = [r[0] for r in _rows(self.log, 'select event from event')] if self.log else []
            n.source['ledger'] = dict(item_id=args.get('item_id'), reserved=self.reserved(args.get('item_id')), event_ids=ids, batch_shas=shas)
            if state == 'unverified':                        # 没有正式批次，重复不会漏判；预留没有核实，候选照算而不算查全
                self._unverified(n, 'ledger', basis, '候选可能动用已预留的补给')
            else:
                n.ready('ledger', '执行账' if self.log else '本局还没有正式批次')
        else:
            n.missing('ledger', 'missing_execlog', '本局已有正式批次，但没有登记执行账，核不了事件和批次是否重复', 'ledger')
        if self.pack_info['sector_path']:
            n.ready('profile', '启动交接包登记的区域文件', profile=self.pack_info['sector_path'])
        else:
            n.missing('profile', 'missing_profile', '启动交接包没有与当前盘面对应的区域文件，移动和交战类候选无从枚举；由区域标定补', 'profile')
        n.source['startup'] = dict(project=str(self.project), seal=self.pkg.seal)      # 按本局已启用的可选规则核算
        ops = set(args.get('operations') or [])
        if ops & {'spend', 'transfer', 'refit', 'cleanup'}:
            n.missing('options', 'missing_host_options', '支出、调拨、整备、清理的候选实例须由宿主核定，没有登记处', 'options')
        if ops & {'move', 'release'}:
            n.missing('movement', 'missing_movement_scope', '可移动的事项和单位范围须由宿主核定，没有登记处', 'movement')

    def _phase(self, n, ctx, args):
        self._pending(n)
        n.ready('events', '调度器日志里已确认的回执', events=self.committed())
        n.ready('facts', '调度器登记的事实', facts=deepcopy(self.s['facts']))
        n.missing('phase', 'missing_duty_enumerators', '应办项由各主题的枚举器给出，只在正式循环的清点里运行，局部调用没有接', 'phase')

    def _verify(self, n, ctx, args):
        n.missing('verify', 'missing_verify_rules', '逐事件的规则实例和双快照由回执核验（vassal/gate.py verify）提供，局部调用没有接', 'verify')


def weather_row(w, zone, seen, ref, said, moved=(), grounds=None):
    """一个天气区的当前天气。seen 是记录板标志的读数，ref 是其来源；said 是用户声明 (值, 来源) 或 None。

    标志可能是上一回合留下的，所以每一栏都要有声明佐证才算确认；两边都有而不同时不择一。
    声明是一个词时只说明地面，且没有分区：与本区标志相同即为佐证，只与别区相同的算没说清分区。"""
    refs, gaps, out = [ref] if ref and any(seen.values()) else [], [], {}
    if moved:                                               # 日期标志不在本回合：标志板没有更新，读数不能用
        gaps.append(['weather_track_date_mismatch', 'observed_weather', zone])
        seen, refs = dict(ground=None, flight=None), []
    text, claim = None, {}
    if said is not None:
        refs.append(said[1])
        states = {_fold(k): k for k in w['states']}
        states.update({_fold(v.get('label', k)): k for k, v in w['states'].items()})
        if isinstance(said[0], dict):
            mine = said[0].get(zone, said[0] if not set(said[0]) & set(w['regions']) and len(w['regions']) == 1 else {})
            mine = mine if isinstance(mine, dict) else dict(ground=mine)
            claim = {k: v for k, v in dict(ground=states.get(_fold(mine.get('ground'))) if mine.get('ground') else None,
                                           flight=mine.get('flight') if mine.get('flight') in w['flight'] else None).items() if v}
            if [k for k in ('ground', 'flight') if mine.get(k) and k not in claim]:
                gaps.append(['declared_weather_unreadable', 'observed_weather', zone])
        else:
            text = states.get(_fold(said[0]))
            if text is None:
                gaps.append(['declared_weather_unreadable', 'observed_weather', zone])
            elif len(w['regions']) == 1 or text == seen['ground']:
                claim['ground'] = text
            elif seen['ground'] and text not in (grounds or {}).values():
                claim['ground'] = text                      # 哪一区的标志都不是它：与盘面矛盾
            else:
                gaps.append(['declared_weather_zone_unspecified', 'observed_weather', zone])
    for k in ('ground', 'flight'):
        a, b = seen[k], claim.get(k)
        if a and b and a != b:
            gaps.append(['declared_weather_conflicts_with_board', 'observed_weather', zone, k])
            out[k] = None
        else:
            out[k] = b or a
            if not b:
                gaps.append(['weather_unconfirmed' if a else 'weather_unknown', 'observed_weather', zone, k])
    return dict(out, refs=refs, gaps=gaps)


def unpaid(m):
    """记忆库检查点里各账户未付的额度 {账户: T}。没有检查点时为空。"""
    held = {}
    for h in (m or {}).get('holdings', []):
        held[h['account']] = held.get(h['account'], 0) + int(h['granted_T']) - int(h['released_T']) - int(h['paid_T'])
    return held


HANDLERS = {
    'transport.network': BoardProjection._transport, 'scenario.weather': BoardProjection._weather,
    'scenario.arrivals': BoardProjection._arrivals, 'scenario.special': BoardProjection._special,
    'scenario.specials': BoardProjection._special, 'actions.legal': BoardProjection._legal,
    'phase.survey': BoardProjection._phase, 'phase.close': BoardProjection._phase, 'rules.verify': BoardProjection._verify}
