"""核算工具的参数与当前盘面复核。核算工具只管算，参数是不是盘面上的由这里核；逐项相符才给 coverage=complete。只读。

  body = review(name, args, result, board)     board 是 board_projection.BoardProjection（要用它的 s、world()）
  rows = check_stocks(board, {格: T}[, reserved])   计划声称的各格散装补给与存档逐格对照，由 roles/integration/plan_checks.py 用来核 L2 的账户

能核的只有地面战斗（analysis.calculate、turn.calc 的 crt 表，analysis.evaluate、turn.probability 的 regular、overrun），
且双方须写成 att_units、def_units，id 用盘面算子编号：总数看不出由谁组成。射击、轰炸、空战等的参数没有单位编号，一律未核。
守方按来向可选用格内地形或格边地形时，单独一次核算只是其中一种情况：把每种选择都列进 input 数组，才没有未定的参数。
单位数值取数据包印刷值加存档里的翻面、减损和标志，地形取数据包，工事等级取存档，口径与 vassal/field_ops.py Field.local 相同。

body：{result, coverage, evidence, gaps, checks[, scope]}
  checks 每项 {path, given, board, verdict}，verdict 为 pass、fail（与盘面不符）、unknown（无从核对）
  complete  全部 pass。只说明参数取自当前盘面，不说明这次战斗此刻合法、付得起补给或已获授权（scope 写明）
  partial   有 fail 或 unknown，逐项写进 gaps。数值照给，供参考，上级按未决处理

check_stocks 核的是“这一格现在有多少”，不核够不够付、取不取得到。报价（vassal/quote.py）不用它：批次里没有声称库存的字段，
只写从哪里付多少，报价要用的现有量由它自己从起点存档读。付不付得起由 vassal/check.py 判定，铁路、海运的起运量
也与起运格的库存核对，超出时报价不给总额，准入和结算都拒绝。
"""
import itertools
import json
import math
import re
from types import SimpleNamespace

from perception import reader
from perception.base import PerceptionError

from . import board_facts

BATTLE = ('regular', 'overrun')
SCOPE = '参数与当前盘面、数据包相符。能否在本阶段发起、战斗补给是否付得起、支援与选项另行核定；数值按双方都付战斗补给计'


class _Checks(object):
    def __init__(self):
        self.rows = []

    def add(self, path, given, board, ok, why=''):
        verdict = 'unknown' if ok is None else 'pass' if ok else 'fail'
        row = dict(path=path, given=given, board=board, verdict=verdict)
        self.rows.append(dict(row, why=why) if why else row)

    def gaps(self):
        out = []
        for r in self.rows:
            if r['verdict'] == 'fail':
                out.append('param_mismatch: {} 给的是 {}，盘面是 {}{}'.format(r['path'], r['given'], r['board'],
                                                                 '，' + r['why'] if r.get('why') else ''))
            elif r['verdict'] == 'unknown':
                out.append('param_unverified: {} {}'.format(r['path'], r['why']))
        return out


def review(name, args, result, board):
    given = args.get('input') if isinstance(args, dict) else None
    many = isinstance(given, list)
    c, used, picked = _Checks(), None, {}
    for i, d in enumerate(given if many else [given]):
        path = 'input/{}'.format(i) if many else 'input'
        event = d.get('event') or (d.get('mode', 'regular') if d.get('table', 'crt') == 'crt' else d['table']) \
            if isinstance(d, dict) else None
        if event not in BATTLE:
            c.add(path, event, None, None, '这类核算的参数没有盘面单位编号，无从核对')
            continue
        if d.get('pending'):
            c.add(path + '/pending', True, None, None, '还有未决事项，没有算')
            continue
        try:
            used = board.world()
            got = _battle(c, d, path, event, used, board)
            if got and got[1]:
                picked.setdefault(got[0], []).append((path, got[1]))
        except PerceptionError as e:
            c.add(path, None, None, None, e.message)
        except (ValueError, KeyError, TypeError) as e:
            c.add(path, None, None, None, '盘面资料不足以复核：' + str(e))
    for rows in picked.values():
        origins = sorted(rows[0][1])
        want = set(itertools.product(('hex', 'edge'), repeat=len(origins)))
        have = {tuple(x[1][o] for o in origins) for x in rows}
        c.add(rows[0][0] + '/att_units', sorted(map(list, have)), {o: ['hex', 'edge'] for o in origins},
              True if have == want else None, '守方对来自 {} 的进攻可选用格内地形或格边地形，须把每种选择各算一次，放进 input 数组'.format(
                  '、'.join(origins)))
    if not c.rows:
        c.add('input', None, None, None, '没有可核的参数')
    gaps = c.gaps()
    evidence = []
    if used is not None:
        stamp = used.pack.stamp('counters', 'hexes', 'terrain', 'weather')
        evidence = ['snapshot:' + board.s['snapshot']] + [
            '{}@{}:{}'.format(stamp['id'], stamp['version'], k) for k in sorted(stamp['files'])]
    body = dict(result=result, coverage='partial' if gaps else 'complete', evidence=evidence, gaps=gaps, checks=c.rows)
    return body if gaps else dict(body, scope=SCOPE)


def _near(a, b):
    return type(a) in (int, float) and math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)


def _unit(c, w, path, uid):
    """编号 → 登记名。盘面上没有、没有印刷数值的记下原因并返回 None。"""
    try:
        return w.key(uid)
    except PerceptionError as e:
        c.add(path + '/id', uid, None, False if e.code == 'bad_request' else None, e.message)
        return None


def _side(c, w, d, path, name):
    rows = d.get(name)
    if not isinstance(rows, list) or not rows:
        c.add(path + '/' + name, None, None, None, '只给了总数，看不出由哪些单位组成；须逐个写出单位的盘面编号')
        return None
    keys = [_unit(c, w, '{}/{}/{}'.format(path, name, i), u.get('id')) for i, u in enumerate(rows)]
    return None if None in keys else list(zip(keys, rows))


def _battle(c, d, path, event, w, board):
    """逐项核对。返回 (去掉攻方系数后的这场战斗, {来向格: 所用的守方选择 hex 或 edge})；提前结束时返回 None。"""
    f = w.field
    att, dfn = _side(c, w, d, path, 'att_units'), _side(c, w, d, path, 'def_units')
    if att is None or dfn is None:
        return
    side = f.profiles[att[0][0]]['side']
    hexes = sorted({str(f.loc(k)) for k, _ in dfn})
    foes = {f.profiles[k]['side'] for k, _ in dfn}
    c.add(path + '/def_units', hexes, hexes[0], len(hexes) == 1 and side not in foes, '守方须同在一格，且都是对方')
    if len(hexes) != 1 or side in foes:
        return
    h = hexes[0]
    if h not in w.tiles:
        c.add(path + '/terrain', d.get('terrain'), None, None, '数据包没有 {} 的地形和格边（hexes 表），由数据包维护者补'.format(h))
        return
    ours, turn = _weather(board, w)
    c.add(path + '/weather', None, w.state, None if ours is None else ours == w.state, turn)
    loc = f.local(h, side)
    # 守方：格内全部战斗单位都要在，不能漏
    c.add(path + '/def_units', sorted(k for k, _ in dfn), loc['defenders'], sorted(k for k, _ in dfn) == loc['defenders'],
          h + ' 的守军')
    strange = [w.pieces[i]['name'] for i in f.unknown.get(h, []) if i in w.pieces]
    if strange:
        c.add(path + '/def_units', None, strange, None, h + ' 另有没有登记数值的算子')
    factors = w.field.p['terrain'][w.tiles[h]]['defend']
    for i, (k, u) in enumerate(dfn):
        x = f.stats(k)
        _values(c, '{}/def_units/{}'.format(path, i), u, [x['defense'] * factors[f.profiles[k].get('class', 0)]], x['ar'])
    leads = sorted({f.stats(k)['ar'] for k, _ in dfn})
    if len(leads) > 1:
        c.add(path + '/def_units', None, leads, None, '守军行动值不同，由守方选领队，尚未选定')
    rows, choice = {r['unit']: r for r in loc['attackers']}, {}
    for i, (k, u) in enumerate(att):
        at, r = '{}/att_units/{}'.format(path, i), rows.get(k)
        if r is None:
            c.add(at + '/id', u['id'], f.loc(k), False, '不是 {} 相邻格上能进攻该格的本方单位'.format(h))
            continue
        loose = [w.pieces[x]['name'] for x in f.unknown.get(r['hex'], []) if w.pieces.get(x, {}).get('category') not in
                 ('ground', 'air', 'transport')]
        if loose:
            c.add(at, None, loose, None, r['hex'] + ' 有不认识的标志，可能改变战力')
        want = [r['attack'] * x for x in r['factor']]
        n = _values(c, at, u, want, r['ar'])
        if len(set(want)) > 1 and n is not None:
            now = ('hex', 'edge')[n]
            if choice.setdefault(r['hex'], now) != now:
                c.add(at + '/factor', u.get('factor', 1), None, False, '守方对同一来向只能选一种地形')
    if event == 'overrun':
        origin = sorted({r['hex'] for k, r in rows.items() if k in [k for k, _ in att]})
        c.add(path + '/mode', event, origin, len(origin) == 1, '突袭须从同一格发起')
    fort = int(loc['fort'])
    c.add(path + '/terrain', d.get('terrain'), loc['line'], d.get('terrain') == loc['line'])
    if 'surprise_def_bonus' in d or 'combat_def_bonus' in d:
        got = [d.get('surprise_def_bonus', 0), d.get('combat_def_bonus', 0)]
        c.add(path + '/combat_def_bonus', got, [int(fort > 0), fort], got == [int(fort > 0), fort], '工事修正')
    else:
        c.add(path + '/hedgehog', d.get('hedgehog', 0), fort, d.get('hedgehog', 0) == fort)
    for k in ('ar_a_adjustment', 'ar_d_adjustment'):
        if d.get(k):
            c.add(path + '/' + k, d[k], None, None, '额外修正没有盘面依据')
    row = board.s['sop'][board.s['clock']['sop']]
    inside = row['segment'].startswith('exploitation')
    c.add(path + '/in_exploitation', bool(d.get('in_exploitation', False)), inside, bool(d.get('in_exploitation', False)) == inside)
    same = dict(d, att_units=sorted(k for k, _ in att))
    return json.dumps(same, sort_keys=True), choice


def _values(c, at, u, want, ar):
    """战力乘系数须等于 want 之一，行动值须等于 ar。返回对上的是第几个，没有时为 None。"""
    got = [u.get('strength'), u.get('factor', 1)]
    product = got[0] * got[1] if all(type(x) in (int, float) for x in got) else None
    hit = next((i for i, x in enumerate(want) if _near(product, x)), None)
    c.add(at + '/strength', product, want[0] if len(set(want)) == 1 else want, hit is not None)
    c.add(at + '/rating', u.get('rating'), ar, _near(u.get('rating'), ar))
    return hit


def _weather(board, w):
    """本回合已知的地面天气，与复核所用的记录板读数对照。没有别的来源时以记录板为准。返回 (状态或 None, 说明)。"""
    zone = w.pack.get('hexes')['region'].get('weather_region')
    done = (board.s.get('turn_weather') or {}).get(str(board.s['clock']['turn']))
    if done:
        return done['zones'][zone]['ground'], '执行账的天气骰'
    said = board._said()
    if said is None:
        return w.state, '记录板标志'
    from .board_projection import weather_row
    row = weather_row(w.pack.get('weather'), zone, dict(ground=w.state, flight=None), 'save', said, (),
                      {k: v['state'] for k, v in w.observed['ground'].items()})
    return row['ground'], '记录板标志与用户声明'


def unplaced_why(rows):
    """unplaced_supply() 的结果写成一句说明；没有这种算子时为空串。"""
    kinds = [r['why'] for r in rows]
    return '有 {} 枚补给算子的所在格读不出（{}），这一格的实际数量可能更多'.format(len(rows), '、'.join(
        '{} {} 枚'.format(k, kinds.count(k)) for k in sorted(set(kinds)))) if rows else ''


def _squeeze(text):
    return ''.join(str(text).split()).casefold()


def _heads(table, z):
    """图幅 z 的格号前后缀 {(前缀, 后缀)}：本工程的叫法和模组自带的。"""
    own = next((x for x in table.table['maps'][z.map]['boards'][z.board]['zones'] if x.get('name') == z.name), {})
    return {(z.prefix, z.suffix), (own.get('prefix') or '', own.get('suffix') or '')}


def _spelled(table, name, accept=None):
    """name 可能是哪些格号 → 格网表 table 认得的写法。大小写、空白、补零不计；前缀可写本工程的叫法或模组自带的，
    都没写时每个图幅都算一种可能。accept 判断一个格号算不算认得，缺省是 table.known（对应不止一处的不算）。"""
    if table.known(name):
        return [name]
    text, hits, bare = _squeeze(name), [], []
    for z in table.zones:
        for head, tail in _heads(table, z) | {('', '')}:
            a, b = _squeeze(head), _squeeze(tail)
            if not (z.n['sep'] and text.startswith(a) and text.endswith(b) and len(text) > len(a) + len(b)):
                continue
            m = re.match(r'(-?[0-9]+)' + re.escape(_squeeze(z.n['sep'])) + r'(-?[0-9]+)$', text[len(a):len(text) - len(b)])
            if m:
                pair = [int(x) for x in m.groups()]
                full = z.text(*(pair if z.n['first'] == 'H' else pair[::-1]))
                if (accept or table.known)(full):
                    (hits if a or b else bare).append(full)
    return sorted(set(hits or bare))


def repeated(pack, name):
    """格号在数据包的格网里对应不止一处时 → (主图上唯一那一处的 (地图名, x, y) 或 None, 分不清的说明或 '')。
    只有一处、或根本没有这个格号时返回 None：格网的 point() 对“没有”和“不止一处”抛的是同一种异常。
    写法不规范、没写图幅前缀的先按 _spelled 认，对得上几个格号的也是分不清。"""
    table = reader.hexgrid_of(pack)
    if table is None or table.known(name):
        return None
    main, field = (pack.meta.get('maps') or {}).get('main'), table
    if main in table.table['maps']:                          # 库存只算主图：主图上恰有一处就是它
        field = type(table)(dict(table.table, maps={main: table.table['maps'][main]}), table.boards)
    hits = table._find(str(name))
    if not hits:
        names = _spelled(field, str(name), field._find) or _spelled(table, str(name), table._find)
        if len(names) == 1:
            return repeated(pack, names[0])
        at = {reader.grid(pack)(*table.point(x)) if table.known(x) else x for x in names}      # 图幅交界处几个格号可能是同一格
        return (None, '这个写法对得上不止一格（{} 等），须写全图幅前缀'.format('、'.join(names[:3]))) if len(at) > 1 else None
    if field is not table and field.known(name):
        return field.point(name), ''
    n = len({(z.map, z.board) for z, _, _ in hits})
    return None, '这个格号{}，分不清是哪一处，请写全图幅前缀'.format('在 {} 块图板上都有'.format(n) if n > 1 else '在同一块图板上不止一处')


def board_pack(board):
    """认格号用的数据包：图板布局换成这份存档的（board.grid_table()），与存档里算子的格号同一套。
    布局与数据包缺省的相同、或 board 给不出时就是 board.pack 本身。只供 reader.grid、hexgrid_of、board_facts.covers 和 repeated 用。"""
    pack, ask = getattr(board, 'pack', None), getattr(board, 'grid_table', None)
    return board_facts.laid_out(pack, ask() if pack and ask else None)


def off_map_why(pack, name, read=True):
    """格网里认不出的名字为什么不在图上。写法不规范的也认。read 为假：存档读不出，pack 里是缺省布局，不能说成这份存档没有用到。"""
    if any(_spelled(t, name, t._find) for t in board_facts.unused_boards(pack)):
        return '不在图上：{}没有用到它所在的图板'.format('这份存档' if read else '存档读不出，数据包缺省的图板布局')
    return '不是数据包格号体系里的格'


def _stock_hexes(board, claims, have):
    """{声称的格号: (查库存用的格号, 不能比较的原因或 '')}。规范形式是存档读取时给出的那种写法（perception/reader.grid）。
    几种写法指同一格时都不比较：是分开报的几笔还是同一笔重说，看不出来。"""
    pack = None if have is None else board_pack(board)       # 用存档的图板布局，不用数据包缺省的；盘面读不出时不必认格号
    if pack is None:
        return {h: (h, '') for h in claims}
    locate, table = reader.grid(pack), reader.hexgrid_of(pack)
    main, field = (pack.meta.get('maps') or {}).get('main'), table
    if table and main in table.table['maps']:                # stocks() 只算主图：别的图板有同名格时按主图上的认
        field = type(table)(dict(table.table, maps={main: table.table['maps'][main]}), table.boards)
    seen = {p.get('hex') for p in board.snap().get('pieces', []) if not main or p.get('map') == main}
    out, same = {}, {}
    for h in claims:
        twice = repeated(pack, h)
        if twice and twice[0] is None:                       # 即使读出了数量，也是几处混在一起的
            out[h] = h, twice[1]
        elif h in have or locate is None and h in seen:      # 按原样就查得到；后一种是格里有别的算子、没有散装补给
            out[h] = h, ''
        elif locate is None:
            out[h] = h, '数据包没有可用的格号换算，按原样比较，存档里没有写作 {} 的格'.format(h)
        else:
            names = _spelled(field, str(h))
            spots = [field.point(x) for x in names]
            at = {locate(*s) for s in spots}
            if not names:
                away = field is not table and _spelled(table, str(h))
                out[h] = h, '这一格不在主图上，库存只算主图' if away else off_map_why(pack, str(h), getattr(board, 'read', True))
            elif main and any(s[0] != main for s in spots):
                out[h] = h, '这一格不在主图上，库存只算主图'
            elif len(at) > 1:
                out[h] = h, '这个写法对得上不止一格（{} 等），须写全图幅前缀'.format('、'.join(names[:3]))
            elif None in at:
                out[h] = h, '数据包在这一格所在的区域读不出格号，没读到补给不等于没有'
            else:
                out[h] = at.pop(), ''
        if not out[h][1]:
            same.setdefault(out[h][0], []).append(h)
    for at, names in same.items():
        for h in names if len(names) > 1 else []:
            out[h] = at, '与 {} 指同一格 {}，重复声称，分不清该合计还是同一笔，没有比较'.format(
                '、'.join(str(x) for x in names if x != h), at)
    return out


def spell(board, name):
    """name 指盘面上哪一格 → (规范格号, '') 或 (None, 认不出的原因)。与 check_stocks 同一套认法，存档读不出时也能认。
    没有数据包时原样返回。只看这一个名字；几个名字是否指同一格由调用方比较规范格号。"""
    view = SimpleNamespace(pack=board_pack(board), snap=lambda: board.snap() or {}, read=board.snap() is not None)
    at, why = _stock_hexes(view, [name], board.stocks())[name]
    return (None, why) if why else (at, '')


GONE, RECHECK = '格号不在已登记的格号里，需重新推理', '格号登记不完整，下一步：重新核对格号'


def _sheets(table, name):
    """name 的前后缀写明了 table 里的哪几张图幅。只看写法，不管图幅上有没有这一格；没写前后缀的一张也不算。"""
    text, out = _squeeze(name), []
    for z in table.zones:
        for a, b in {(_squeeze(a), _squeeze(b)) for a, b in _heads(table, z)} - {('', '')}:
            if z.n['sep'] and text.startswith(a) and text.endswith(b) and re.match(
                    r'-?[0-9]+' + re.escape(_squeeze(z.n['sep'])) + r'-?[0-9]+$', text[len(a):len(text) - len(b)]):
                out.append(z)
                break
    return out


def _checked(pack, table, z, *spots):
    """图幅 z 在这几点（table 的坐标）上是否都与印刷格号对照过。规则只在 reader._collated；说不准的不算对照过。"""
    home = getattr(pack, '_default', pack)
    return all(reader._collated(home, table, z, x, y) for x, y in spots)


def _span(z):
    """图幅的中心和四角（往里收一格）。"""
    (a, b, c, d), pad = z.box, min(z.dx, z.dy)
    return [(z.ox + x, z.oy + y) for x, y in (((a + c) / 2., (b + d) / 2.), (a + pad, b + pad), (c - pad, b + pad),
                                              (a + pad, d - pad), (c - pad, d - pad))]


def hex_standing(board, name):
    """推理里写的格号 name 在准备阶段的登记里是什么情形 → (情形, 说明)。只有这一处判断，账户、底线等都用它。

    ok      登记完整，有这一格，可以拿去查盘面
    absent  登记完整，没有这一格（或这份存档没有用到它所在的图板）：是缺陷，要重新推理
    uncollated  有这一格，存档里也读得出，只是所在图幅没有与印刷格号对照过：照常拿去查盘面，另请求重新核对格号
    open    登记不完整，不能下结论：下一步是重新核对格号
    away    有这一格，但不在主图上，库存只算主图：核不了，重新核对格号也没有用
    other   带冒号、又不是任何图幅的写法：池子之类的账户名，不是格号

    登记完整指：数据包有格网，存档读得出（图板布局随存档），并且 name 所指的图幅已与印刷格号对照过（见 _checked）、读得出格号、
    只对得上一格。看不出指哪张图幅的，主图上用到的图幅须全部对照过，否则它可能在没有对照的那几张上。"""
    pack = board_pack(board)
    table = reader.hexgrid_of(pack) if pack else None
    named = _sheets(table, name) if table else []
    found = _spelled(table, name, table._find) if table else []
    if ':' in name and not named and not found:
        return 'other', off_map_why(pack, name)
    unsure = lambda why: ('open', '{}；{}'.format(why, RECHECK))
    if table is None:
        return unsure('数据包没有可用的格号换算')
    unread = _unread_why(board)
    if unread:                                               # 图板布局也就不知道，认格号用的只是数据包缺省的
        return unsure(unread)
    at, why = spell(board, name)
    main = (pack.meta.get('maps') or {}).get('main')
    if at is not None:
        spot = (repeated(pack, at) or (None,))[0] or table.point(at)
        if reader.grid(pack)(*spot) != at:
            return unsure('格 {} 在数据包未校准的区域，读不出格号'.format(at))
        hits = [h for h in table._find(at) if h[0].map == spot[0]]
        if not any(_checked(pack, table, z, (x, y)) for z, x, y in hits):
            return 'uncollated', '格号来自未对照的图幅 {}，须重新核对'.format('、'.join(sorted({z.name or z.board for z, _, _ in hits})))
        return 'ok', ''
    if found:
        if main and not any(z.map == main for x in found for z, _, _ in table._find(x)):
            return 'away', why
        twice = repeated(pack, name)
        return unsure(why if twice and twice[0] is None else '格 {} 在数据包未校准的区域，读不出格号'.format(name))
    rows = [(table, z) for z in named] or [(t, z) for t in board_facts.unused_boards(pack) for z in _sheets(t, name)] or \
        [(table, z) for z in table.zones if z.map == main or main not in table.table['maps']]
    left = {z.name or z.board for t, z in rows if not _checked(pack, t, z, *_span(z))}
    left |= {b for m, b in table.missing if m == main or main not in table.table['maps']}      # 存档用到、格网表里却没有的图板
    if left or not rows:
        return unsure('没有找到这一格，但{}'.format('图幅 {} 还没有与印刷格号对照过'.format('、'.join(sorted(left))) if left else '主图没有登记格网'))
    return 'absent', '{}；{}'.format(off_map_why(pack, name), GONE)


def unowned_why(pieces, kind='补给算子'):
    """归属读不出的算子写成“N 枚归属读不出的补给算子（合计 X T 或数量未知）”。"""
    amounts = [p['state'].get('T') for p in pieces]
    return '{} 枚归属读不出的{}（{}）'.format(len(pieces), kind, '数量未知' if None in amounts else '合计 {:g}T'.format(sum(amounts)))


def stray_why(rows):
    """stray_supply() 的结果写成一句说明；没有这种算子时为空串。"""
    kinds = [r['why'] for r in rows]
    return '另有 {} 枚算子可能是本方补给，没有计入（{}），实际数量可能更多'.format(len(rows), '；'.join(
        '{} {} 枚'.format(k, kinds.count(k)) for k in sorted(set(kinds)))) if rows else ''


def _unread_why(board):
    """整份盘面读不出的原因，读得出时为 None。没有按读点装好的盘面也算读不出，由 snap() 判断；它抛出的都是程序错误，不拦。"""
    if board.snap() is not None:
        return None
    ask = getattr(board, 'snap_problem', None)
    return ask and ask() or '盘面读不出'


def _against_reserved(rows, reserved):
    """总量已读出的行另列预留和可用量。可用量与 board_projection._special 的 available 同一口径。"""
    for r in rows:
        held = sum(reserved.get(k) or 0 for k in {r['path'], r.get('hex', r['path'])})
        if r['verdict'] == 'unknown' or not held:
            continue
        r.update(reserved=held, available=max(0, r['board'] - held))
        if r['verdict'] == 'fail' and _near(r['given'], r['available']):
            why = '计划写的像是扣了预留后的可用量：总量 {:g}T、正式预留 {:g}T、可用 {:g}T'.format(r['board'], held, r['available'])
            r['why'] = '；'.join(x for x in (r.get('why'), why) if x)


def _note_loaded(rows, loaded, unread=None, adrift=()):
    """判不符的格说明差额可能来自车载补给，判定不变。loaded、unread、adrift 是 loaded_supply()、unread_loads()、
    unplaced_transport() 的结果。装载量读不出的可能是空车，所以不说成“有车载补给”；已知是空车的不提。"""
    for r in rows:
        if r['verdict'] != 'fail':
            continue
        at, whys = r.get('hex', r['path']), []
        n = loaded.get(at, 0)
        blind, sure = (unread or {}).get(at, (None, 0)) if n is None else (0, n)
        if sure:
            whys.append('这一格另有车载补给 {:g} T'.format(sure))
        if n is None:
            whys.append('这一格有{}本方运输算子的装载量读不出（可能有车载补给）'.format(' {} 辆'.format(blind) if blind else ''))
        if whys:
            whys[-1] += '，逐格对照只算散装'
            r.update(dict(loaded_T=n), **dict(loaded_unread=blind) if blind else {})
        if sure and _near(r['given'], r['board'] + sure):
            whys.append('计划写的像是把车载也算进去了')
        cars = [p for p in adrift if p['T'] != 0]
        for text, k in (('另有 {} 辆本方运输算子的所在格读不出', sum(p['side'] is not None for p in cars)),
                        ('另有 {} 辆归属读不出的运输算子在这一格', sum(p['side'] is None and p['hex'] == at for p in cars)),
                        ('另有 {} 辆归属和所在格都读不出的运输算子', sum(p['side'] is None and p['hex'] is None for p in cars))):
            if k:
                whys.append(text.format(k) + '（可能载有补给）')
        if whys:
            r['why'] = '；'.join(([r['why']] if r.get('why') else []) + whys)


def finite(x):
    """能拿来比较的有限数：int 或 float，不含布尔，也不含大得换算不成浮点的整数。"""
    try:
        return type(x) in (int, float) and math.isfinite(x)
    except OverflowError:
        return False


def _bad_claims(claims):
    """声称本身就写错的项 {键: 原因}：格号不是文字，或数量不是非负的有限数。"""
    show = lambda x: '{}：{}'.format(type(x).__name__, repr(x)[:40])
    out = {h: '声称的数量不是非负数（须为有限的数，给的是 {}）'.format(show(n)) for h, n in claims.items() if not (finite(n) and n >= 0)}
    out.update({h: '格号不是文字（给的是 {}）'.format(show(h)) for h in claims if not isinstance(h, str)})
    return out


def check_stocks(board, claims, reserved=None):
    """声称的各格散装补给与 board.stocks() 对照 → [{path, given, board, verdict[, why, …]}]。claims 不是字典时抛 ValueError。

    pass     与盘面总量相等。不扣预留（盘面投影的 available 是扣了预留的，两者不同）；能核的格上没有散装补给按 0
    fail     与总量不等；或声称本身写错：格号不是文字，数量不是非负的有限数
    unknown  整份盘面读不出；这一格的数量读不出；格号认不出、不在主图、落在读不出格号的区域、对得上不止一格，或几种写法指同一格；
             本方有补给算子所在格读不出时，除写错的以外全部如此；这一格另有归属读不出的补给算子；
             声称不少于读数，而有 stray_supply() 列出的算子可能在这一格
    可选的键：hex 是实际查的格（给的写法不规范时）；without_unplaced 是不计所在格读不出的算子时的判定，without_stray 是不计
    stray_supply() 所列算子时的判定；
    loaded_T 是不符的格上另有的车载补给，有读不全的为 None，这时 loaded_unread 是装载量读不出的辆数；
    reserved、available 是预留和扣掉它之后的数，给了 reserved（{格: T}，如 board.reserved()）且这一格有预留、
    判定不是 unknown 时才有。后两类只作说明，不改判定。
    hex_uncollated 为 True：这一格的格号来自未和印刷地图对照过的图幅，同样不改判定；没有这个键不等于对照过（格号可能认不出）。"""
    if not isinstance(claims, dict):
        raise ValueError('claims 须是 {格号: T 数}，给的是 ' + type(claims).__name__)
    wrong = _bad_claims(claims)
    if wrong:                                                # 调用方写错的一律 fail，盘面读数照给；其余各项照常核
        rows = check_stocks(board, {h: 0 if h in wrong else n for h, n in claims.items() if isinstance(h, str)}, reserved)
        rows = [dict({k: r[k] for k in ('path', 'board', 'hex') if k in r}, given=claims[r['path']], verdict='fail', why=wrong[r['path']])
                if r['path'] in wrong else r for r in rows]
        return rows + sorted((dict(path=str(h), given=claims[h], board=None, verdict='fail', why=why)
                              for h, why in wrong.items() if not isinstance(h, str)), key=lambda r: r['path'])
    unread = _unread_why(board)                              # 整份盘面读不出，与单独一格读不出数量是两回事
    c, have = _Checks(), None if unread else board.stocks()
    hexes = _stock_hexes(board, claims, have)
    for h, n in sorted(claims.items()):
        at, why = hexes[h]
        if why:
            c.add(h, n, None, None, why)
        elif have is None or have.get(at, 0) is None:
            c.add(h, n, None, None, unread or '读不出这一格的补给数量')
        else:
            c.add(h, n, have.get(at, 0), _near(n, have.get(at, 0)))
        if at != h:
            c.rows[-1]['hex'] = at                           # 给的写法不是规范形式时，写明实际查的是哪一格
    unplaced = getattr(board, 'unplaced_supply', None)       # 它们可能就在所核的格上：相符、不符都不能算数
    lost = unplaced_why(unplaced()) if unplaced and have is not None else ''
    for r in c.rows if lost else []:
        if r['verdict'] != 'unknown':                        # without_unplaced：不计这些算子时的判定
            r.update(without_unplaced=r['verdict'], verdict='unknown', why='；'.join(x for x in (lost, r.get('why')) if x))
    unowned = getattr(board, 'unowned_supply', None)         # 归属读不出的可能是本方的：只影响它所在的格
    unowned = unowned() if unowned and have is not None else {}
    for r in c.rows:
        mixed = unowned.get(r.get('hex', r['path']))
        if mixed:
            r.update(verdict='unknown', why='；'.join(x for x in (r.get('why'), '这一格另有 ' + unowned_why(mixed)) if x))
    stray = getattr(board, 'stray_supply', None)             # 没计入的只会让实际更多：读数是下限，写少了仍是不符，相等或写多了没有结论
    stray = stray() if stray and have is not None else []
    for r in c.rows if stray else []:
        near = stray_why([p for p in stray if p['hex'] in (None, r.get('hex', r['path']))])
        if near and (r['verdict'] == 'pass' or r['verdict'] == 'fail' and r['given'] > r['board']):
            r.update(without_stray=r['verdict'], verdict='unknown', why='；'.join(x for x in (r.get('why'), near) if x))
    ask = lambda name: getattr(board, name, dict)() if have is not None else {}
    _note_loaded(c.rows, ask('loaded_supply'), ask('unread_loads'), ask('unplaced_transport'))
    _against_reserved(c.rows, reserved or {})                # reserved 是 {格: T}：只加说明，pass、fail 仍按总量定
    _mark_uncollated(c.rows, board, {h for h in claims if not hexes[h][1]} if have is not None else ())
    return c.rows


def _mark_uncollated(rows, board, known):
    """格号来自未和印刷地图对照过的图幅的行加 hex_uncollated=True，判定和说明都不变。known 是认得出的格。"""
    pack = board_pack(board) if known else None
    if pack is None:
        return
    for r in rows:
        if r['path'] in known and reader.hex_collated(pack, r.get('hex', r['path'])) is False:
            r['hex_uncollated'] = True
