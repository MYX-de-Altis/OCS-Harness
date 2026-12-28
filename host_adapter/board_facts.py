"""把真实盘面读成计划前提要用的事实：格子状态（如断桥标记、占有方）和关键单位在不在。

输入是 perception 读出的快照（perception/reader.read_save，带本方视角）和数据包（perception.base.Pack）。
标记名、阵亡堆、场外框、主图、格号换算全部取自数据包或调用参数，这里不写任何模组的名称或格号。
取不准的一律列入 unknown，不当成“没有标记”“单位不在”或“格子空着”。

事实声明（BoardObservation 的 bindings 里写成字典，或直接交给 project）：

  {"kind": "hex_marker", "hex": <格号>, "marker": <数据包 markers 表的键>}
      数据包 pack.json 的 markers[<键>] = {"names": [正则...], "present": 有标记时的值, "absent": 没有时的值}。
      也可直接在声明里给 names / present / absent（调用参数）。缺省取值 True / False。
  {"kind": "holder", "hex": <格号>}
      格内带阵营地面算子的一方，两方都有为 mixed，都没有为 None（perception.diff.holder 的口径）。
      这两种按存档自己的图板布局认格：剧本可能只用一部分图板或换了摆放位置，不在这份存档图上的格是未知。
  {"kind": "present", "unit": <算子 ID 或数据包别名>}     在主图上为 True，在阵亡堆或已声明的场外图幅为 False。
  {"kind": "unit_status", "unit": ...}                     on_map / dead / 数据包 calendar.holding 里的图幅用途名。
"""
import re
import zipfile
from types import SimpleNamespace

from perception import base, diff, reader

KINDS = ('hex_marker', 'holder', 'present', 'unit_status')


def _roles(pack):
    """图幅名 -> 用途。主图为 on_map，阵亡堆为 dead，其余按 calendar.holding 的键。"""
    out = {}
    main = (pack.meta.get('maps') or {}).get('main')
    if main:
        out[main] = 'on_map'
    holding = ((pack.get('calendar') or {}).get('holding')) or {}
    for role, by_side in sorted(holding.items()):
        for maps in (by_side or {}).values():
            for m in maps or []:
                out.setdefault(m, role)
    return main, out


def laid_out(pack, table):
    """图板布局换成 table（某份存档的格网表）那份的数据包视图；布局与数据包缺省的相同、或没有 table 时就是 pack 本身。
    只供 reader.grid、hexgrid_of、covers 和 calc_review.repeated 用。"""
    if table is None or table is reader.hexgrid_of(pack):
        return pack
    return SimpleNamespace(meta=dict(pack.meta, grid=dict(pack.meta['grid'], layout=table.boards)), get=pack.get,
                           _grids=pack.__dict__.setdefault('_grids', {}),      # 与 pack 共用算好的格网表
                           _default=getattr(pack, '_default', pack))           # 对照范围按缺省布局登记，reader.hex_collated 要用


def _snap_pack(snap, pack):
    """快照所出那份存档的数据包视图 → (视图, None) 或 (None, 原因)。布局从快照登记的存档读，每份只读一次。

    存档不在了、已换成别的内容或读不出时，算子的格号与缺省布局对得上就按缺省布局，对不上就不能下结论。"""
    source, known = snap.get('source') or {}, pack.__dict__.setdefault('_layouts', {})
    key = source.get('sha256')
    if key not in known:
        try:
            if base.sha(source['path']) == key:
                known[key] = [r for r in reader._segment().read(str(source['path']))[1] if r.split('\t', 1)[0].endswith('BoardPicker')]
        except (LookupError, TypeError, ValueError, OSError, zipfile.BadZipFile):      # 与 read_save 认作读不出的相同；不记，下次再读
            pass
    if key in known:
        return laid_out(pack, reader.hexgrid_of(pack, known[key])), None
    locate = reader.grid(pack)
    if locate and any(p.get('x') is not None and locate(p['map'], p['x'], p['y']) != p['hex'] for p in snap['pieces']):
        return None, '读不到这份存档的图板布局，它与数据包缺省的不同，认不出格'
    return pack, None


def unused_boards(pack):
    """当前布局没有用到的图板，每块单独成一张格网表。没有登记布局的地图不算。"""
    table = reader.hexgrid_of(pack)
    out = []
    for name, placed in sorted((table.boards or {}).items() if table else ()):
        own = table.table['maps'].get(name) or dict(boards={})
        for b in sorted(set(own['boards']) - {row[0] for row in placed}):
            out.append(type(table)(dict(table.table, maps={name: own}), {name: [[b, 0, 0]]}))
    return out


def covers(pack, hexname):
    """这一格能不能从存档里认出来。认不出时格内没读到标记也不代表没有。返回 (能否, 原因)。
    格号 <-> 坐标都走数据包的格网表（perception/reader.hexgrid_of），不认具体模组。
    图板布局取 pack 里的：要按某份存档判断，先用 laid_out 换成那份存档的。"""
    locate = reader.grid(pack)
    table = reader.hexgrid_of(pack)
    if locate is None or table is None:
        return False, '数据包没有可用的格号换算，读不出格内算子'
    try:
        pos = table.point(str(hexname))
    except ValueError:
        if not table._find(str(hexname)) and any(t._find(str(hexname)) for t in unused_boards(pack)):
            return False, '格 %s 不在图上：这份存档没有用到它所在的图板' % hexname
        return False, '格号 %s 不在数据包的格号体系里' % hexname
    at = locate(*pos)
    if at is None:
        return False, '格 %s 不在数据包登记的主图上，读不出格号' % hexname
    if at != hexname:                                        # 图幅交界处一格有两个印刷格号，存档读取时只用其中一个
        return False, '格 %s 在图幅交界处，存档里的算子按 %s 登记' % (hexname, at)
    return True, None


def _marker_rule(pack, spec):
    if spec.get('names'):
        rule = dict(names=spec['names'])
    else:
        rule = ((pack.meta.get('markers') or {}).get(spec.get('marker'))) if spec.get('marker') else None
        if not rule or not rule.get('names'):
            return None
        rule = dict(rule)
    for k, dflt in (('present', True), ('absent', False)):
        rule[k] = spec[k] if k in spec else rule.get(k, dflt)
    return rule


def _piece(snap, pack, key):
    key = str(key)
    hits = [p for p in snap['pieces'] if str(p['id']) == key or p.get('alias') == key]
    return hits


def _one(snap, pack, spec):
    kind = spec['kind']
    if kind in ('hex_marker', 'holder'):
        hexname = spec['hex']
        view, why = _snap_pack(snap, pack)
        ok, why = covers(view, hexname) if view else (False, why)
        if not ok:
            return None, why
        main = (pack.meta.get('maps') or {}).get('main')
        here = [p for p in snap['pieces'] if p['map'] == main and p['hex'] == hexname]
        masked = [p for p in here if p['category'] == 'masked']
        if kind == 'holder':
            if masked:
                return None, '格 %s 有 %d 枚被遮蔽的算子，占有方不明' % (hexname, len(masked))
            return diff.holder(here, pack.sides), None
        rule = _marker_rule(pack, spec)
        if rule is None:
            return None, '数据包没有标记 %s 的名称定义（pack.json markers），声明里也没给 names' % spec.get('marker')
        found = [p for p in here if p['name'] and any(re.search(r, p['name']) for r in rule['names'])]
        if found:
            return rule['present'], None
        if masked:
            return None, '格 %s 有被遮蔽的算子，不能确定没有该标记' % hexname
        return rule['absent'], None
    hits = _piece(snap, pack, spec['unit'])
    if len(hits) != 1:
        # 对方隐藏的算子在本方视角下不出现；编号写错也是这样。都不能当成“已损失”
        return None, ('存档里找不到算子 %s' % spec['unit']) if not hits else ('%s 对应多枚算子' % spec['unit'])
    p = hits[0]
    if 'position' in p['unknown'] or p['map'] is None:
        return None, '算子 %s 的位置读不出' % spec['unit']
    main, roles = _roles(pack)
    role = roles.get(p['map'])
    if role is None:
        return None, '图幅 %s 的用途数据包没有声明' % p['map']
    if kind == 'unit_status':
        return ('dead' if role == 'dead' else role), None
    return role == 'on_map', None


def check_specs(specs):
    for name, spec in specs.items():
        base.need(isinstance(spec, dict) and spec.get('kind') in KINDS, 'bad_request',
                  '事实 %s 的 kind 取 %s' % (name, '、'.join(KINDS)))
        need_key = 'hex' if spec['kind'] in ('hex_marker', 'holder') else 'unit'
        base.need(spec.get(need_key) not in (None, ''), 'bad_request', '事实 %s 缺 %s' % (name, need_key))
    return specs


def project(snap, pack, specs):
    """按声明取事实。返回 (facts, unknown)：facts 只含取准了的值，unknown 为 名称 -> 原因。"""
    base.need(isinstance(pack, base.Pack), 'no_pack', '映射格子和单位状态需要数据包')
    check_specs(specs)
    facts, unknown = {}, {}
    for name in sorted(specs):
        value, why = _one(snap, pack, specs[name])
        if why:
            unknown[name] = why
        else:
            facts[name] = value
    return facts, unknown


def from_save(path, side, pack, specs, expect=None):
    """读本方视角的存档再取事实。pack 可为 Pack 或数据包目录；expect 为应有的存档 sha256。"""
    if not isinstance(pack, base.Pack):
        pack = base.Pack(pack)
    snap = reader.read_save(path, pack, viewer=side)
    base.need(expect is None or snap['source']['sha256'] == expect, 'unreadable', '读到的盘面与指纹不符')
    return project(snap, pack, specs)


def observe(path, side, pack, specs, expect):
    """BoardObservation 用。盘面与指纹不符抛 ValueError；读不出或缺数据包时这些事实全列为未知。"""
    try:
        return from_save(path, side, pack, specs, expect)
    except base.PerceptionError as e:
        if e.code == 'bad_request' or e.message == '读到的盘面与指纹不符':
            raise ValueError(e.message)
        return {}, {k: '读不出盘面：' + e.message for k in specs}


def split(bindings):
    """把 BoardObservation 的绑定分成 (本模块的, 其余的)。本模块的是带 kind 的字典。"""
    mine = {k: v for k, v in bindings.items() if isinstance(v, dict) and 'kind' in v}
    return mine, {k: v for k, v in bindings.items() if k not in mine}


class SnapshotObservation:
    """把已登记盘面映射成 Supervision 需要的观测。snapshots(snapshot_id) 返回该指纹对应的 perception 快照。"""
    def __init__(self, snapshots, pack, specs):
        self.snapshots, self.pack, self.specs = snapshots, pack, check_specs(dict(specs))

    def __call__(self, payload):
        snap = self.snapshots(payload['snapshot'])
        base.need(snap is not None and snap['source']['sha256'] == payload['snapshot'], 'unreadable',
                  '找不到与指纹对应的盘面')
        base.need(snap.get('viewer') == payload['side'], 'bad_request', '观测视角与本方不符')
        facts, unknown = project(snap, self.pack, self.specs)
        return dict(viewer=payload['side'], snapshot=payload['snapshot'], clock=payload['clock'],
                    facts=facts, unknown=sorted(unknown), why=unknown)
