"""盘面读取器 / 可见与未知状态。

把一份 VSAV 读成统一快照：全部算子的 ID、名称、所在图、坐标、格号、阵营、类别、原生状态和可见性。
读法只依赖 VASSAL 存档的通用编码；阵营、类别、格号换算、状态图层含义全部来自数据包。
没有数据包时仍能读出原始字段，其余标为未知。
"""
from pathlib import Path
import re
import zipfile

from . import base
from .base import PerceptionError, need

SCHEMA = 'ocs-perception/snapshot/1'
BS = chr(92)


def _segment():
    from native import segment   # ocs-vassal-turn/scripts/segment.py，经 vassal/native.py 引入
    return segment


def traits(row):
    """把一枚算子的类型串和状态串按 trait 对齐。返回 (trait 列表, 状态列表)，对不齐返回 None。"""
    body = row.split('/', 2)[2].replace(BS + '/', '%')
    if 'piece;' not in body:
        return None
    definition, face = body.rsplit('piece;', 1)
    if '/' not in face:
        return None
    parts = definition.split('\t')
    vals = face.split('/', 1)[1].split('\t')
    if len(parts) != len(vals):
        return None
    return [p.split(';') for p in parts[:-1]], [v.rstrip(BS) for v in vals[:-1]]


def inventory(g, segment):
    """全部算子及其所在堆。与 segment.inventory 的字段相同，但接受空堆和任意图层号的堆。"""
    parents = {}
    for uid, row in g.items():
        if segment.stack(row):
            parts = segment.state(row).split(';')
            if not parts[-1].startswith('@@'):
                raise ValueError('unsupported stack ' + uid)
            for n, p in enumerate(parts[3:-1]):
                parents[p] = (uid, n)
    for uid, row in g.items():
        if segment.stack(row) or 'piece;' not in row:
            continue
        face = row.rsplit('piece;', 1)[1].replace(BS + '/', '\x00').split('/', 1)[0].replace('\x00', '/').split(';')
        parent, level = parents.get(uid, (None, None))
        yield dict(id=uid, location=segment.position(row), stack=parent, bottom_index=level,
                   name=face[-1], base_art=face[-2] if len(face) > 1 else None)


def piece_view(row):
    """通用 trait 解读：遮蔽、隐藏、归属方、图层值和属性。不依赖任何模组。"""
    out = dict(masked_by=None, hidden_by=None, owners=[], layers={}, props={}, parsed=True)
    pair = traits(row)
    if pair is None:
        out['parsed'] = False
        return out
    for t, raw in zip(*pair):
        kind = t[0].lstrip(BS)
        if kind == 'obs':
            access = next((x for x in t if x.startswith('sides:')), '')
            out['owners'] = [x for x in access.split(':')[1:] if x]
            who = raw.split(';')[0]
            if who not in ('null', ''):
                out['masked_by'] = who
        elif kind == 'hide':
            access = next((x for x in t if x.startswith('sides:')), '')
            out['owners'] = out['owners'] or [x for x in access.split(':')[1:] if x]
            who = raw.split(';')[0]
            if who not in ('null', ''):
                out['hidden_by'] = who
        elif kind == 'emb2' and len(t) > 16:
            m = re.match(r'-?\d+', raw)
            if m:
                out['layers'][t[4]] = dict(value=int(m.group()), images=[x.replace('%', '/') for x in t[16].split(',')])
        elif kind == 'PROP' and len(t) > 1 and t[1]:
            out['props'][t[1].replace('%', '/')] = raw
    return out


def hexgrid_of(pack, rows=None):
    """数据包的格网（hexgrid.Grid）：格网表出自模组自带的格网定义，图板位置随存档的布局（rows）走，
    存档没带布局时用数据包的缺省布局。数据包没有格网表、或声明了不认识的换算方式时返回 None。"""
    g = (pack.meta.get('grid') if pack else None) or {}
    import hexgrid     # vassal/hexgrid.py，只用标准库
    if g.get('adapter') != hexgrid.ADAPTER or 'grid' not in (pack.meta.get('files') or {}):
        return None
    boards = dict(g.get('layout') or {})
    boards.update(hexgrid.layout(rows) if rows else {})
    key = repr(sorted(boards.items()))
    cache = pack.__dict__.setdefault('_grids', {})
    if key not in cache:
        cache[key] = hexgrid.Grid(pack.get('grid'), boards)
    return cache[key]


def grid(pack, rows=None):
    """按数据包的格网返回 (map, x, y) -> 格号 的函数。没有可用的格网返回 None。
    数据包用 grid.map 限定主图时，别的图不给格号。图幅有没有和印刷地图对照过不影响给不给，只影响标记，见 uncollated()。"""
    g = (pack.meta.get('grid') if pack else None) or {}
    table = hexgrid_of(pack, rows)
    if table is None:
        return None

    def locate(name, x, y):
        if g.get('map') and name != g.get('map'):
            return None
        return table.locate(name, x, y)
    return locate


def _collated(pack, table, zone, x, y):
    """图幅 zone 上的一点（当前布局 table 的坐标）是否和印刷地图对照过：True / False，没有登记说不准的为 None。
    “对照过”只在这里定义，uncollated()、hex_collated() 和 host_adapter.calc_review 都用它。pack 是数据包本身，不是换了布局的视图。

    图幅标明 verified 为假的一律 False。登记了 grid.calibrated 的，换到数据包缺省布局后落在范围里才是 True，缺省布局没有这块图板为 False。
    没有登记范围的，图幅标明 verified 为真是 True，没标的为 None。"""
    if zone.verified is False:
        return False
    box = pack.meta['grid'].get('calibrated')
    if not box:
        return True if zone.verified is True else None
    home = hexgrid_of(pack)
    spots = [(x, y)] if table is home else [(x - zone.ox + z.ox, y - zone.oy + z.oy) for z in home.zones
                                            if (z.map, z.board) == (zone.map, zone.board)]
    return any(box['x'][0] <= a < box['x'][1] and box['y'][0] <= b < box['y'][1] for a, b in spots)


def uncollated(pack, rows=None):
    """返回 (map, x, y, 格号) -> 这个格号是否来自没有和印刷地图对照过的图幅。格号须是 grid() 对这一点给出的。
    按这一格的格心算，同一格里的算子标记相同。对照与否没有登记、说不准的（见 _collated）为 False，不标。"""
    table = hexgrid_of(pack, rows)
    if table is None:
        return lambda name, x, y, hexname: False

    def check(name, x, y, hexname):
        mine = [z for z in table.zones if z.map == name and table._near(z, x, y) and z.text(*z.number(*z.raw(x, y))) == hexname]
        got = {_collated(pack, table, z, *z.center(*z.raw(x, y))) for z in mine}
        return True not in got and got != {None}
    return check


def hex_collated(pack, hexname):
    """这个格号是否和印刷地图对照过：True / False；说不准为 None（数据包没有格网，或既没有登记 grid.calibrated、
    图幅也没标 verified；格号不在主图的当前布局上；对应不止一处而各处不同）。规则见 _collated。

    pack 是数据包，或 host_adapter.board_facts.laid_out() 换成某份存档布局后的视图：格号按该布局认，对照范围总按数据包的缺省布局算。
    格号须是规范写法。只说对照与否，不说存档里读不读得出这一格（见 board_facts.covers）。"""
    table, home = hexgrid_of(pack), getattr(pack, '_default', pack) if pack else None
    if table is None:
        return None
    hits = [h for h in table._find(str(hexname)) if home.meta['grid'].get('map') in (None, h[0].map)]
    if not hits:
        return None
    got = {_collated(home, table, *h) for h in hits}
    z, x, y = hits[0]
    same = all(q.map == z.map and abs(a - x) < z.dx / 2 and abs(b - y) < z.dy / 2 for q, a, b in hits)      # 与 Grid.point 同一判断
    if same and len(got) > 1:                                # 同一格在几张图幅上都有：有一张对照过就算
        return True in got
    return got.pop() if len(got) == 1 else None


def native_state(pack, row, name):
    """原生状态字段。图层标签的含义表在数据包清单的 board 一节；数据包没有这一节就不读。"""
    if not pack or not pack.meta.get('board'):
        return None
    from board import fields, face_values, profile_of
    if getattr(pack, '_board', None) is None:
        pack._board = profile_of(pack.meta)
    try:
        return face_values(fields(row, name, pack._board))
    except (ValueError, IndexError, KeyError):
        return None


# 算子归属表（owners）里的类别 -> 盘面类别。归属表由启动阶段按读出的算子数据写出
OWNER_KIND = {'unit': 'ground', 'hq': 'ground', 'air': 'air', 'supply': 'supply', 'transport': 'transport',
              'marker': 'marker'}


def owner_entry(pack, name):
    table = (pack.get('owners') or {}).get('names') or {}
    return table.get(name) if name else None


def classify(pack, name, state):
    known = owner_entry(pack, name)
    if known:
        return OWNER_KIND.get(known.get('kind'), 'other')
    for rule in pack.meta.get('categories', []):
        if 'name' in rule and not re.search(rule['name'], name):
            continue
        if 'state' in rule and rule['state'] not in (state or {}):
            continue
        return rule['category']
    return 'other'


def side_of(pack, owners, name):
    """归属方先看算子自身的可见权限，其次看名称规则。返回 (阵营, 依据)。"""
    for side, d in pack.meta['sides'].items():
        if set(owners) & set(d.get('owners', [])):
            return side, 'owners'
    known = owner_entry(pack, name)
    if known and known.get('side') in pack.meta['sides']:
        return known['side'], 'owners_table'
    for side, d in pack.meta['sides'].items():
        if name == d.get('supply') or (d.get('name') and re.search(d['name'], name)):
            return side, 'name'
    return None, None


def master(pack):
    """算子主数据索引：按 ID 和按名称。"""
    c = (pack.get('counters') if pack else None) or {}
    by_id = {e['id']: (alias, e) for alias, e in c.get('counters', {}).items()}
    return by_id, c.get('by_name', {}), c.get('types', {})


def read_save(path, pack='auto', viewer=None):
    """读一份 VSAV。pack 可为 Pack、目录、id、'auto' 或 None。viewer 给出本方时，对方遮蔽的算子只留位置。"""
    path = Path(path)
    need(path.exists(), 'unreadable', '存档不存在', path=str(path))
    segment = _segment()
    try:
        rows = segment.read(str(path))[1]
    except (ValueError, KeyError, zipfile.BadZipFile, OSError) as e:
        raise PerceptionError('unreadable', '不是可读的 VASSAL 存档：' + str(e), path=str(path))
    need(not any(r.startswith('LOG\t') for r in rows), 'unreadable', '这是 VLOG，请给 VSAV', path=str(path))
    info = base.module_info(path)
    if not isinstance(pack, base.Pack):
        pack = base.open_pack(pack, path)
    need(viewer is None or (pack and viewer in pack.sides), 'bad_request', 'viewer 须为数据包里的阵营')
    try:
        g = segment.index(rows)
        units = list(inventory(g, segment))
    except (ValueError, IndexError) as e:
        raise PerceptionError('unreadable', '存档的堆编码不受支持：' + str(e), path=str(path))
    locate = grid(pack, rows)
    foreign = uncollated(pack, rows) if locate else None
    by_id, by_name, _ = master(pack)
    main = pack.meta.get('maps', {}).get('main') if pack else None
    phase = None
    prefix = (pack.meta.get('clock') or {}).get('row_prefix') if pack else None
    if prefix:
        tr = [r for r in rows if r.startswith(prefix)]
        if len(tr) == 1:
            m = re.match(r'(\d+)', tr[0][len(prefix):])
            phase = int(m.group(1)) if m else None
    pieces, hidden = [], 0
    for u in units:
        row = g[u['id']]
        view = piece_view(row)
        name = u['name']
        unknown = []
        try:
            loc, x, y = u['location']
            where, x, y = loc.replace(BS + '/', '/'), int(x), int(y)
        except ValueError:
            where, x, y = None, None, None
            unknown.append('position')
        state = native_state(pack, row, name)
        if state is None:
            state = {}
            unknown.append('state')
        side, side_basis = side_of(pack, view['owners'], name) if pack else (None, None)
        category = classify(pack, name, state) if pack else 'unclassified'
        visibility = 'hidden' if view['hidden_by'] else 'masked' if view['masked_by'] else 'visible'
        if viewer and visibility == 'hidden' and side != viewer:
            hidden += 1      # 对方隐藏的算子在本方视角下不存在，只计数
            continue
        hexname = locate(where, x, y) if locate else None
        if hexname is None and (where == main or not pack):
            unknown.append('hex')
        if not pack:
            unknown += ['side', 'category']
        elif side is None and category in ('ground', 'air', 'transport', 'supply'):
            unknown.append('side')
        known = u['id'] in by_id or name in by_name
        if pack and category in ('ground', 'air') and not known:
            unknown.append('printed')
        p = dict(id=u['id'], name=name, art=u['base_art'], map=where, x=x, y=y, hex=hexname, side=side,
                 side_basis=side_basis, owners=view['owners'], category=category, stack=u['stack'],
                 stack_index=u['bottom_index'], state=state, layers={k: v['value'] for k, v in view['layers'].items()},
                 visibility=visibility, unknown=unknown)
        if hexname is not None and foreign(where, x, y, hexname):
            p['hex_uncollated'] = True       # 格号照发，但所在图幅没有和印刷地图对照过；对照过的没有这个键
        if known:
            p['alias'] = by_id[u['id']][0] if u['id'] in by_id else None
            p['type'] = by_id[u['id']][1]['type'] if u['id'] in by_id else by_name[name]
        if viewer and visibility == 'masked' and side != viewer:
            # 对方遮蔽：只知道那里有一枚算子，身份和状态未知。
            p.update(name=None, art=None, state={}, layers={}, category='masked', unknown=['identity', 'state', 'printed'])
            p.pop('alias', None)
            p.pop('type', None)
        pieces.append(p)
    stamp = pack.stamp() if pack else None
    if stamp:
        stamp['module_version'] = pack.meta['module']['version']
        stamp['save_version'] = (info or {}).get('version')   # 存档可能由旧版模组保存
    snap = dict(schema=SCHEMA, source=dict(path=str(path), sha256=base.sha(path)), module=info,
                pack=stamp, viewer=viewer,
                clock=dict(phase=phase, source='module turn tracker' if phase is not None else None),
                pieces=pieces)
    snap['unknown'] = unknown_summary(snap, hidden)
    return snap


def unknown_summary(snap, hidden=0):
    """哪些信息是未知的，各有多少。数量为零的项也列出，表示已检查。
    hex_uncollated（格号来自未和印刷地图对照过的图幅的枚数）例外，有才列：那些算子有格号，不是未知。"""
    out = dict(no_pack=snap['pack'] is None, phase=snap['clock']['phase'] is None, hidden_from_viewer=hidden,
               masked=0, no_hex=0, no_side=0, no_state=0, no_printed=0)
    for p in snap['pieces']:
        out['masked'] += p['visibility'] == 'masked'
        out['no_hex'] += 'hex' in p['unknown']
        out['no_side'] += 'side' in p['unknown']
        out['no_state'] += 'state' in p['unknown']
        out['no_printed'] += 'printed' in p['unknown']
    n = sum(bool(p.get('hex_uncollated')) for p in snap['pieces'])
    return dict(out, hex_uncollated=n) if n else out


def select(snap, map=None, hex=None, side=None, category=None, name=None, ids=None, limit=None):
    out = []
    for p in snap['pieces']:
        if map and p['map'] != map:
            continue
        if hex and p['hex'] != hex:
            continue
        if side and p['side'] != side:
            continue
        if category and p['category'] != category:
            continue
        if name and (p['name'] is None or name.lower() not in p['name'].lower()):
            continue
        if ids and p['id'] not in ids:
            continue
        out.append(p)
        if limit and len(out) >= limit:
            break
    return out


def summary(snap):
    """各图、各方、各类别的数量，供快速核对。"""
    maps, cats = {}, {}
    for p in snap['pieces']:
        maps[p['map']] = maps.get(p['map'], 0) + 1
        key = (p['side'] or '-') + '/' + p['category']
        cats[key] = cats.get(key, 0) + 1
    return dict(source=snap['source'], module=snap['module'], pack=snap['pack'], clock=snap['clock'],
                pieces=len(snap['pieces']), by_map=maps, by_side_category=cats, unknown=snap['unknown'])


def master_of(pack, piece):
    """一枚算子的主数据。没有登记返回 None。"""
    by_id, by_name, types = master(pack)
    if piece['id'] in by_id:
        return dict(types[by_id[piece['id']][1]['type']], type=by_id[piece['id']][1]['type'], match='id')
    if piece.get('name') in by_name:
        return dict(types[by_name[piece['name']]], type=by_name[piece['name']], match='name')
    return None
