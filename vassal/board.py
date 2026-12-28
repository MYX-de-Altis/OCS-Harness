"""Resolve visible counter identities and map coordinates.

格号换算不在这里写死：按数据包的格网表（grid.json，出自模组自带的格网定义）经 hexgrid 计算。
当前用哪套格网由 use() 指定；没指定时取执行器所配模组（native.MOD）对应的数据包。
读一份存档（Board）时按存档里的图板布局重排图板位置。
状态层、标志名、补给标记、主图、回合钟的读法同样取自数据包清单（pack.json 的 board、sides、maps、clock），这里不写任何模组的名字。
"""
import re
import sys
from pathlib import Path
from native import segment, require, BS
import hexgrid

_ACTIVE = dict(grid=None, table=None, default=False, profile=None, looked=False, pack=None)
_NOTHING = re.compile(r'(?!)')


def use(grid):
    """指定当前用的格网（hexgrid.Grid）。给 None 则回到缺省：执行器所配模组的数据包。"""
    _ACTIVE.update(grid=grid, table=grid.table if grid else None, default=False)


def profile_of(meta):
    """数据包清单（pack.json）里盘面读法的那部分：状态层、标志名、补给标记、主图、回合钟。"""
    out = dict(meta.get('board') or {})
    out['supply'] = tuple(d['supply'] for d in (meta.get('sides') or {}).values() if d.get('supply'))
    out['main'] = (meta.get('maps') or {}).get('main') or (meta.get('grid') or {}).get('map')
    out['clock'] = dict(meta.get('clock') or {})
    out['sides'] = tuple(meta.get('sides') or {})
    out['side_data'] = {s: dict(d) for s, d in (meta.get('sides') or {}).items()}
    return out


def _grid_of(pack, rows=None):
    meta = pack.meta.get('grid') or {}
    if meta.get('adapter') != hexgrid.ADAPTER or not pack.get('grid'):
        return None
    boards = dict(meta.get('layout') or {})
    boards.update(hexgrid.layout(rows) if rows else {})
    return hexgrid.Grid(pack.get('grid'), boards)


def use_pack(pack, rows=None):
    """按数据包（perception.base.Pack）设定当前的盘面读法和格网。
    数据包没有格网表时返回 False，不改当前格网；盘面读法照样换成这份数据包的。"""
    _ACTIVE.update(profile=profile_of(pack.meta))
    g = _grid_of(pack, rows)
    if g is None:
        return False
    use(g)
    return True


def _default():
    """执行器所配模组（native.MOD）对应的数据包，只找一次；找不到或读不了返回 None。"""
    if not _ACTIVE['looked']:
        _ACTIVE['looked'] = True
        root = str(Path(__file__).resolve().parents[1])
        if root not in sys.path:
            sys.path.append(root)
        try:
            from native import MOD
            from perception import base
            _ACTIVE['pack'] = base.find_pack(base.module_info(MOD)) if MOD.is_file() else None
        except Exception:      # 数据包坏了或没有：按没有处理，由调用处报缺
            _ACTIVE['pack'] = None
    return _ACTIVE['pack']


def grid():
    """当前格网。没指定过时取执行器所配模组的数据包；找不到返回 None。"""
    if _ACTIVE['grid'] is None and not _ACTIVE['default']:
        _ACTIVE['default'] = True
        pack = _default()
        try:
            g = _grid_of(pack) if pack else None
        except Exception:
            g = None
        if g is not None:
            use(g)
            _ACTIVE['default'] = True
    return _ACTIVE['grid']


def profile():
    """当前的盘面读法。没指定过时取执行器所配模组的数据包；找不到时是空的：不认任何状态层和标志。"""
    if _ACTIVE['profile'] is None:
        pack = _default()
        if pack:
            _ACTIVE['profile'] = profile_of(pack.meta)
    return _ACTIVE['profile'] or {}


def supply():
    """补给标记的算子名（各阵营一个，取自数据包 sides 的 supply）。"""
    return profile().get('supply') or ()


def tokens():
    """一枚补给标记能表示的数量档（数据包 board.supply_tokens）。"""
    return tuple(profile().get('supply_tokens') or ())


def markers():
    """可以随手放置、移除的通用标志名（数据包 board.markers 的正则）。没登记时什么都不认。"""
    text = profile().get('markers')
    return re.compile(text) if text else _NOTHING


def main():
    return profile().get('main')


def sides():
    """阵营名（数据包 sides 的键，按清单里的次序）。"""
    return tuple(profile().get('sides') or ())


def supply_of(side):
    """side 方补给标记的算子名（数据包 sides[side].supply）；没登记返回 None。"""
    return (profile().get('side_data') or {}).get(side, {}).get('supply')


def transport_mark(side):
    """side 方运输算子定义里带的归属标记（数据包 sides[side].transport）；没登记返回 None。"""
    return (profile().get('side_data') or {}).get(side, {}).get('transport')


def transport_counter(side, column):
    """side 方缴获运输点后换用的己方运输算子名（数据包 sides[side].transport_counters），
    column 是夺取表的列名（trucks、wagons）；没登记返回 None。"""
    return ((profile().get('side_data') or {}).get(side, {}).get('transport_counters') or {}).get(column)


def status(kind, side=None):
    """状态标志的算子名开头（数据包 board.status，例如 dg、oos、trainbusting）。
    值是一个字符串（可带 {side}，换成阵营名），或按阵营分列的 {阵营: 字符串}。没登记返回 None。"""
    text = (profile().get('status') or {}).get(kind)
    if isinstance(text, dict):          # 按阵营分列：标志名里的阵营叫法与数据包的阵营名不同时用
        text = text.get(side)
    return text.replace('{side}', side or '') if text else None


def fort():
    """工事标志的读法（数据包 board.fort）：name 是算子名开头，label 是记等级的图层标签。没登记返回 None。"""
    return profile().get('fort') or None


def passive():
    """格内可以不当作战斗单位的标志名（数据包 board.passive 的正则）。没登记时什么都不认。"""
    text = profile().get('passive')
    return re.compile(text) if text else _NOTHING


def placed(name):
    """新放一枚 name 标志时它带的状态层（数据包 board.placed）：{状态名: [层位置, 初始档, 取值, 起始号]}。"""
    for r in profile().get('placed') or ():
        if r.get('supply') and name not in supply():
            continue
        if 'name' in r and not re.search(r['name'], name):
            continue
        if not r.get('supply') and 'name' not in r:
            continue
        values = tuple(r['values']) if 'values' in r else tokens()
        return {r['key']: [r['index'], r['start'], values, 1]}
    return {}


def track():
    """日期轨上回合、月份标志的算子名（数据包 board.track 的 turn、month）。"""
    return profile().get('track') or {}


def unsafe_menu():
    """不许经 menu 动作触发的右键命令（数据包 board.unsafe_menu）。没登记返回 None：menu 动作一律不放行。"""
    v = profile().get('unsafe_menu')
    return None if v is None else tuple(v)


def cleanup():
    """各阵营清理阶段要触发的全局命令（数据包 board.cleanup：{阵营: [命令名]}）。"""
    return profile().get('cleanup') or {}


def hexpoint(name):
    """格号 -> (地图名, x, y)。"""
    g = grid()
    require(g, 'no grid table for this module')
    try:
        return g.point(name)
    except hexgrid.GridError as e:
        require(False, str(e))


def printed(pos):
    """(地图名, x, y) -> 格号。不在格网里、或离格心太远返回 None。"""
    g = grid()
    return g.locate(*pos) if g else None


def distance(a, b):
    g = grid()
    require(g, 'no grid table for this module')
    try:
        return g.distance(a, b)
    except hexgrid.GridError as e:
        require(False, str(e))


def ring(h):
    """Six neighbours. Off-map neighbours are dropped."""
    g = grid()
    require(g, 'no grid table for this module')
    try:
        return g.ring(h)
    except hexgrid.GridError as e:
        require(False, str(e))


def _choices(rule, t):
    v = rule['values']
    if v == 'images':          # 一档一张图：档数取自图层自带的图片表
        return tuple(range(1, 1+len(t[16].split(','))))
    return tuple(v)


def _layer_rule(rules, label, name, trait, supply_names):
    for r in rules:
        if r.get('label') != label:
            continue
        if 'name' in r and not re.search(r['name'], name):
            continue
        if r.get('supply') and name not in supply_names:
            continue
        if 'trait' in r and r['trait'] not in trait:
            continue
        return r
    return None


def fields(row, name, prof=None):
    """一枚算子的状态层。哪个图层标签是什么含义、取哪些值，全按数据包的 board.layers / board.props；
    没登记的图层不读。prof 不给时用当前的盘面读法。"""
    prof = profile() if prof is None else prof
    rules, props, names = prof.get('layers') or (), prof.get('props') or (), prof.get('supply') or ()
    definition, face = row.split('/',2)[2].replace(BS+'/','%').rsplit('piece;',1)
    parts = definition.split('\t')
    vals = face.split('/',1)[1].split('\t')
    require(len(parts)==len(vals),'unsupported layers')
    layers = {}
    for i,trait in enumerate(parts[:-1]):
        raw=vals[i].rstrip(BS)
        t=trait.split(';')
        if t[0]=='obs':
            require(raw=='null;', 'masked game unsupported')
        if t[0]=='emb2':
            r=_layer_rule(rules,t[4],name,trait,names)
            if r is None:
                continue
            choices=_choices(r,t)
            if not raw.isdigit() or not 1<=int(raw)<=len(choices):
                continue
            layers[r['key']]=[i-len(vals),int(raw),choices,1]
        if t[0]=='PROP':
            for r in props:
                if not t[1].startswith(r['prefix']):
                    continue
                if r['values']=='range':        # 0..上限，上限取自属性自带的取值范围
                    layers[r['key']]=[i-len(vals),int(raw),tuple(range(int(t[2].split(',')[2])+1)),0]
                elif r['values']=='bool':
                    layers[r['key']]=[i-len(vals),int(raw=='true'),(False,True),0]
                break
    # Multipoint wagons/trucks have one shared load setting. Avoid silently
    # treating a point or an extender as a whole transport counter.
    tr=prof.get('transport') or {}
    size=layers.get(tr.get('points'))
    if size and tr.get('per_point') in layers:
        if size[1] <= tr.get('max_points', size[1]):
            per=layers.pop(tr['per_point'])
            per[2]=tuple(n*size[1] for n in per[2])
            layers[tr['total']]=per
        else:
            del layers[tr['per_point']]
    return layers


def face_values(layers):
    return {k:v[2][v[1]-v[3]] for k,v in layers.items()}


class Board:
    def __init__(self, rows):
        require(not any(t.startswith('LOG\t') for t in rows),'use a VSAV, not a VLOG')
        g=grid()
        clock=profile().get('clock') or {}
        prefix=clock.get('row_prefix')
        require(prefix,'no turn tracker reading for this module')
        tr=[x for x in rows if x.startswith(prefix)]
        require(len(tr)==1 and tr[0].count('true')==clock.get('nodes'),'unsupported phase configuration')
        m=re.match(r'\d+',tr[0][len(prefix):])
        require(m,'unsupported phase configuration')
        self.phase=int(m.group())
        # 图板位置随存档的布局走；存档没带布局的地图用数据包的缺省布局
        boards=hexgrid.layout(rows)
        if g is not None and boards and boards!=getattr(g,'boards',None):
            g=hexgrid.Grid(g.table,boards,g.tolerance)
            _ACTIVE.update(grid=g)
        self.gb=bool(g and boards and any(z.map==main() for z in g.zones))
        self.units={}
        self.layers={}
        self.g=segment.index(rows)
        for u in segment.inventory(self.g):
            k=u['id']
            u.pop('tail')
            loc,x,y=u.pop('location')
            u['position']=(loc.replace(BS+'/','/'),int(x),int(y))
            u['hex']=printed(u['position']) if self.gb else None
            self.layers[k]=fields(self.g[k],u['name'])
            u['state']=face_values(self.layers[k])
            self.units[k]=u

    def unit(self,k):
        require(k in self.units, 'unknown counter '+str(k))
        return self.units[k]

    def target(self, value):
        if isinstance(value, list):
            require(len(value)==3 and isinstance(value[0],str)
                    and all(type(x)==int for x in value[1:]),'expected [map,x,y]')
            return tuple(value),False
        if value in self.units:
            return self.units[value]['position'],False
        if value in self.g and segment.stack(self.g[value]):
            m,x,y=segment.position(self.g[value])
            return (m.replace(BS+'/','/'),int(x),int(y)),False
        require(self.gb,'no grid coordinates for this layout')
        pt=hexpoint(value)
        candidates={u['position'] for u in self.units.values() if u['hex']==printed(pt)}
        require(len(candidates)<=1,'ambiguous hex, select a counter ID')
        return (next(iter(candidates)),False) if candidates else (pt,True)
