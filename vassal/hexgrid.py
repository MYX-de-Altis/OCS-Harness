"""通用格号换算：坐标 <-> 格号、相邻格、距离。

只按模组自带的格网定义算（图板、分区、六角格网、编号规则），不认任何具体模组。
公式对照 VASSAL 3.8.4 的 HexGrid、HexGridNumbering、RegularGridNumbering、Zone 和 Map.getLocation。

格网表（数据包的 grid.json，schema ocs-perception/grid/1）由 table(模组文件) 生成：

  maps: {地图名: {edge: [w, h], boards: {图板名: {size: [w, h], zones: [分区...]}}}}
  分区: name、path（图板坐标的多边形）、hex {dx, dy, x0, y0, sideways}、
        numbering {first, sep, hOff, vOff, hDescend, vDescend, hType, vType, hLeading, vLeading, stagger}、
        prefix / suffix（模组给这张图幅的格号前后缀）、
        label（可省：本工程和剧本书对这张图幅的叫法，替换 prefix；由启动阶段按剧本书登记）、
        verified（可省：是否已对照印刷格号）

图板在地图上的位置随存档的图板布局走（存档里 “<地图名>BoardPicker” 那一行），用 layout(rows) 读出。
本模块只用标准库，不依赖 native，感知层和执行器共用。
"""
import math
import struct
import zipfile
import xml.etree.ElementTree as ET

SCHEMA = 'ocs-perception/grid/1'
ADAPTER = 'vassal_grid'
BS = chr(92)


class GridError(ValueError):
    pass


def need(ok, why):
    if not ok:
        raise GridError(why)


def _brief(name):
    """报错里写格号：过长的截断，注明总长。"""
    s = str(name)
    return s if len(s) <= 40 else '{}…（共 {} 字）'.format(s[:40], len(s))


def _floor(v):
    return int(math.floor(v))


def _short(tag):
    return tag.rsplit('.', 1)[-1]


# 生成格网表 ----------------------------------------------------------------

def image_size(data):
    """PNG、GIF、JPEG 的宽高。认不出返回 None。"""
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return list(struct.unpack('>II', data[16:24]))
    if data[:6] in (b'GIF87a', b'GIF89a'):
        return list(struct.unpack('<HH', data[6:10]))
    if data[:2] == b'\xff\xd8':
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            kind = data[i + 1]
            if kind in (0xFF, 0x00, 0x01) or 0xD0 <= kind <= 0xD9:
                i += 2
                continue
            size = struct.unpack('>H', data[i + 2:i + 4])[0]
            if 0xC0 <= kind <= 0xCF and kind not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack('>HH', data[i + 5:i + 9])
                return [w, h]
            i += 2 + size
    return None


def _numbering(node):
    n = next((e for e in node if _short(e.tag) == 'HexGridNumbering'), None)
    if n is None:
        return None, None
    a = n.attrib
    out = dict(first=a.get('first', 'H'), sep=a.get('sep', ''), hOff=int(a.get('hOff', 0)), vOff=int(a.get('vOff', 0)),
               hDescend=a.get('hDescend') == 'true', vDescend=a.get('vDescend') == 'true',
               hType=a.get('hType', 'N'), vType=a.get('vType', 'N'), hLeading=int(a.get('hLeading', 0)),
               vLeading=int(a.get('vLeading', 0)), stagger=a.get('stagger') == 'true')
    return out, a.get('locationFormat') or '$gridLocation$'


def _hex(node):
    a = node.attrib
    return dict(dx=float(a['dx']), dy=float(a['dy']), x0=int(a.get('x0', 0)), y0=int(a.get('y0', 0)),
                sideways=a.get('sideways') == 'true')


def _zone(name, path, grid, outer='$gridLocation$'):
    """一个分区的格网条目。编号规则本工程不支持时返回 (None, 原因)。"""
    numbering, fmt = _numbering(grid)
    if numbering is None:
        return None, '格网没有编号规则'
    if numbering['hType'] != 'N' or numbering['vType'] != 'N':
        return None, '字母编号暂不支持'
    full = outer.replace('$gridLocation$', fmt).replace('$name$', name or '')
    if full.count('$gridLocation$') != 1 or full.replace('$gridLocation$', '').count('$'):
        return None, '位置格式不是“前缀 + 格号 + 后缀”：' + full
    prefix, suffix = full.split('$gridLocation$')
    return dict(name=name, path=path, hex=_hex(grid), numbering=numbering, prefix=prefix, suffix=suffix), None


def table(module):
    """读模组文件，生成格网表。没有六角格网的地图不列。"""
    with zipfile.ZipFile(str(module)) as z:
        names = z.namelist()
        root = ET.fromstring(z.read('buildFile.xml' if 'buildFile.xml' in names else 'buildFile'))
        low = {n.lower(): n for n in names}
        maps, skipped = {}, []
        for m in root.iter():
            if _short(m.tag) not in ('Map', 'PrivateMap') or not m.get('mapName'):
                continue
            boards = {}
            for b in m.iter():
                if _short(b.tag) != 'Board' or not b.get('name'):
                    continue
                zoned = [e for e in b.iter() if _short(e.tag) == 'Zone']
                plain = [e for e in b if _short(e.tag) == 'HexGrid']
                if not any(_short(g.tag) == 'HexGrid' for e in zoned for g in e) and not plain:
                    continue
                size = None
                if b.get('image'):
                    hit = low.get(('images/' + b.get('image')).lower()) or low.get(b.get('image').lower())
                    size = image_size(z.read(hit)) if hit else None
                elif b.get('width') and b.get('height'):
                    size = [int(b.get('width')), int(b.get('height'))]
                if not size:
                    skipped.append(dict(map=m.get('mapName'), board=b.get('name'), why='读不出图板尺寸'))
                    continue
                zones = []
                for e in zoned:
                    g = next((x for x in e if _short(x.tag) == 'HexGrid'), None)
                    if g is None or e.get('useParentGrid') == 'true':
                        continue
                    path = [[int(v) for v in p.split(',')] for p in (e.get('path') or '').split(';') if p]
                    row, why = _zone(e.get('name'), path, g, e.get('locationFormat') or '$gridLocation$')
                    if row is None or len(path) < 3:
                        skipped.append(dict(map=m.get('mapName'), board=b.get('name'), zone=e.get('name'),
                                            why=why or '分区没有多边形'))
                        continue
                    zones.append(row)
                for g in plain:      # 图板直接带格网：整张图板算一个分区
                    row, why = _zone(None, [[0, 0], [size[0], 0], [size[0], size[1]], [0, size[1]]], g)
                    if row is None:
                        skipped.append(dict(map=m.get('mapName'), board=b.get('name'), why=why))
                        continue
                    zones.append(row)
                if zones:
                    boards[b.get('name')] = dict(size=size, zones=zones)
            if boards:
                maps[m.get('mapName')] = dict(edge=[int(m.get('edgeWidth') or 0), int(m.get('edgeHeight') or 0)],
                                              boards=boards)
    return dict(schema=SCHEMA, version='1.0.0', maps=maps, skipped=skipped)


def layout(rows):
    """存档里各地图的图板布局：{地图名: [[图板名, 列, 行], ...]}。"""
    out = {}
    for r in rows:
        head = r.split('\t', 1)[0]
        if not head.endswith('BoardPicker'):
            continue
        parts = r.rstrip(BS).split('\t')[1:]
        if len(parts) % 3:
            continue
        try:
            out[head[:-len('BoardPicker')]] = [[parts[i].replace(BS + '/', '/'), int(parts[i + 1]), int(parts[i + 2])]
                                              for i in range(0, len(parts), 3) if parts[i]]
        except ValueError:
            continue
    return out


# 换算 ----------------------------------------------------------------------

def _inside(pts, x, y):
    hit, j = False, len(pts) - 1
    for i in range(len(pts)):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / float(yj - yi) + xi:
            hit = not hit
        j = i
    return hit


class Zone(object):
    def __init__(self, map_name, board, origin, row):
        self.map, self.board, self.name = map_name, board, row.get('name')
        self.ox, self.oy = origin
        self.pts = [tuple(p) for p in row['path']]
        xs, ys = [p[0] for p in self.pts], [p[1] for p in self.pts]
        self.box = (min(xs), min(ys), max(xs), max(ys))
        h = row['hex']
        self.dx, self.dy, self.x0, self.y0, self.side = h['dx'], h['dy'], h['x0'], h['y0'], h['sideways']
        self.n = row['numbering']
        w, t = self.box[2] - self.box[0], self.box[3] - self.box[1]
        # VASSAL 就是这样取的：行数按格宽、列数按格高
        self.maxrows, self.maxcols = _floor(t / self.dx + .5), _floor(w / self.dy + .5)
        label = row.get('label')
        self.prefix = row['prefix'] if label is None else label
        self.suffix = row['suffix'] if label is None else ''
        self.verified = row.get('verified')

    def contains(self, x, y):
        """x、y 为地图坐标。"""
        x, y = x - self.ox, y - self.oy
        return self.box[0] <= x <= self.box[2] and self.box[1] <= y <= self.box[3] and _inside(self.pts, x, y)

    def raw(self, x, y):
        """地图坐标 -> 格网内部的列、行。"""
        x, y = int(x) - self.ox, int(y) - self.oy
        if self.side:
            x, y = y, x
        col = _floor((x - self.x0) / self.dx + .5)
        if col % 2 == 0:
            row = _floor((y - self.y0) / self.dy + .5)
        else:
            row = _floor((y - self.y0 - self.dy / 2) / self.dy + .5)
        return col, row

    def center(self, col, row):
        """内部列、行 -> 格心的地图坐标。"""
        x = int(self.dx * col + self.x0)
        y = int(self.dy * row + self.y0) if col % 2 == 0 else int(self.dy * row + int(self.dy / 2) + self.y0)
        if self.side:
            x, y = y, x
        return x + self.ox, y + self.oy

    def _down(self):
        return self.n['hDescend'] if self.side else self.n['vDescend']

    def number(self, col, row):
        """内部列、行 -> 印刷的列号、行号。"""
        n = self.n
        c, r = col, row
        if self.side:
            if n['vDescend']:
                c = self.maxrows - c
            if n['hDescend']:
                r = self.maxcols - r
        else:
            if n['hDescend']:
                c = self.maxcols - c
            if n['vDescend']:
                r = self.maxrows - r
        if n['stagger'] and col % 2 != 0:
            r += -1 if self._down() else 1
        return c + n['hOff'], r + n['vOff']

    def unnumber(self, c, r):
        n = self.n
        c, r = c - n['hOff'], r - n['vOff']
        col = c
        if self.side and n['vDescend']:
            col = self.maxrows - c
        if not self.side and n['hDescend']:
            col = self.maxcols - c
        if n['stagger'] and col % 2 != 0:
            r -= -1 if self._down() else 1
        row = r
        if self.side and n['hDescend']:
            row = self.maxcols - r
        if not self.side and n['vDescend']:
            row = self.maxrows - r
        return col, row

    @staticmethod
    def _digits(v, leading):
        sign, v = ('-' if v < 0 else ''), abs(v)
        text = str(v)
        while leading > 0 and v < 10 ** leading:
            text = '0' + text
            leading -= 1
        return sign + text

    def text(self, c, r):
        n = self.n
        a, b = self._digits(c, n['hLeading']), self._digits(r, n['vLeading'])
        loc = a + n['sep'] + b if n['first'] == 'H' else b + n['sep'] + a
        return self.prefix + loc + self.suffix

    def parse(self, name):
        """格号文字 -> 印刷的列号、行号。不是这个分区的写法返回 None。"""
        if not name.startswith(self.prefix) or not name.endswith(self.suffix):
            return None
        body = name[len(self.prefix):len(name) - len(self.suffix)] if self.suffix else name[len(self.prefix):]
        sep = self.n['sep']
        if not sep or body.count(sep) != 1:
            return None
        a, b = body.split(sep)
        try:
            a, b = int(a), int(b)
        except ValueError:
            return None
        return (a, b) if self.n['first'] == 'H' else (b, a)

    def doubled(self, x, y):
        """地图坐标 -> 本分区格网上的加倍坐标（列，2×行+列的奇偶），用来算距离。"""
        col, row = self.raw(x, y)
        return col, 2 * row + (col % 2)


class Grid(object):
    """一套格网表配上一种图板布局。boards 为 {地图名: [[图板名, 列, 行], ...]}；没给的地图按单图板处理。"""

    def __init__(self, table, boards=None, tolerance=.26):
        need(isinstance(table, dict) and table.get('schema') == SCHEMA, '不是格网表')
        self.table, self.tolerance, self.boards = table, tolerance, boards
        self.zones, self.missing = [], []
        boards = boards or {}
        for name, m in sorted(table['maps'].items()):
            placed = boards.get(name)
            if placed is None:
                placed = [[b, 0, 0] for b in sorted(m['boards'])] if len(m['boards']) == 1 else []
            sizes = {}
            for b, col, row in placed:
                if b not in m['boards']:
                    self.missing.append((name, b))     # 布局里有、格网表里没有的图板：位置算不出
                sizes[(col, row)] = m['boards'].get(b, {}).get('size')
            for b, col, row in placed:
                if b not in m['boards']:
                    continue
                left = [sizes.get((c, row)) for c in range(col)]
                above = [sizes.get((col, r)) for r in range(row)]
                if any(s is None for s in left + above):
                    self.missing.append((name, b))
                    continue
                origin = (m['edge'][0] + sum(s[0] for s in left), m['edge'][1] + sum(s[1] for s in above))
                for z in m['boards'][b]['zones']:
                    self.zones.append(Zone(name, b, origin, z))
        self._offsets = None
        self._names = {}

    def maps(self):
        return sorted({z.map for z in self.zones})

    def zone(self, map_name, x, y):
        for z in self.zones:
            if z.map == map_name and z.contains(x, y):
                return z
        return None

    def locate(self, map_name, x, y, exact=False):
        """地图坐标 -> 格号。不在任何分区里返回 None；exact 为假时，离格心太远（不像是放在格里）也返回 None。

        图幅交界处同一格在两张图幅上各有一个格号，两套格网的格心只差几个像素。为了让同一格总是同一个名字，
        凡是点落在某张图幅的格心附近、且那一格确实露在该图幅里，就按格网表里排在前面的图幅叫。"""
        inside = edge = None
        for z in self.zones:
            if z.map != map_name or not self._near(z, x, y):
                continue
            col, row = z.raw(x, y)
            cx, cy = z.center(col, row)
            limit = self.tolerance * z.dx
            if abs(cx - x) < limit and abs(cy - y) < limit:
                if z.contains(cx, cy):          # 格心在这张图幅里：就是它
                    return z.text(*z.number(col, row))
                if edge is None and (z.contains(x, y) or self._clipped(z, cx, cy)):
                    edge = z.text(*z.number(col, row))      # 格心在图幅外、只露出一部分：没有别的图幅认领时才用
            if inside is None and z.contains(x, y):
                inside = z.text(*z.number(col, row))
        return edge or (inside if exact else None)

    def _find(self, name):
        if name in self._names:
            return self._names[name]
        hits, loose = [], []
        for z in sorted(self.zones, key=lambda q: -len(q.prefix)):      # 前缀长的先认，免得被空前缀抢走
            if (hits or loose) and len(z.prefix) < len((hits or loose)[0][0].prefix):
                break
            cr = z.parse(name)
            if cr is None:
                continue
            col, row = z.unnumber(*cr)
            try:
                x, y = z.center(col, row)
                same = z.text(*z.number(*z.raw(x, y))) == name
            except OverflowError:                       # 几百位的数字换算不成坐标：这张图幅里不会有这一格
                continue
            if not same:
                continue
            if z.contains(x, y):
                hits.append((z, x, y))
            elif self._near(z, x, y) and (self.locate(z.map, x, y) is not None or self._clipped(z, x, y)):
                # 图幅重叠处的另一种叫法（这一格被模组划给了相邻图幅），或图边上只露出一部分的格
                loose.append((z, x, y))
        self._names[name] = hits or loose
        return self._names[name]

    @staticmethod
    def _near(z, x, y):
        x, y, pad = x - z.ox, y - z.oy, 2 * max(z.dx, z.dy)
        return z.box[0] - pad <= x <= z.box[2] + pad and z.box[1] - pad <= y <= z.box[3] + pad

    @staticmethod
    def _clipped(z, x, y):
        a, b = (.49 * z.dy, .6 * z.dx) if z.side else (.6 * z.dx, .49 * z.dy)      # 格的半宽约 0.67 格距，半高 0.5
        return any(z.contains(x + i, y + j) for i, j in ((a, 0), (-a, 0), (0, b), (0, -b)))

    def canonical(self, name):
        """模组对这一格的叫法。图幅重叠处一格有两个印刷格号，模组只认其中一个；格心在图外的边缘格返回 None。"""
        return self.locate(*self.point(name), exact=True)

    def point(self, name):
        """格号 -> (地图名, x, y)。格号不在这套格网里，或对应不止一处时抛 GridError。"""
        hits = self._find(str(name))
        need(hits, '格号 {} 不在本模组的格网里'.format(_brief(name)))
        z, x, y = hits[0]
        # 同一张印刷图幅切在两块图板上时，交界那一格两边都有；位置只差几个像素的算同一处
        need(all(q.map == z.map and abs(a - x) < z.dx / 2 and abs(b - y) < z.dy / 2 for q, a, b in hits),
             '格号 {} 对应不止一处'.format(name))
        return z.map, x, y

    def known(self, name):
        try:
            self.point(name)
            return True
        except GridError:
            return False

    def ring(self, name):
        """六个邻格，顺序为上、下、右上、右下、左上、左下（侧放的格网为左、右、…）。图外的不列。"""
        hits = self._find(str(name))
        need(hits, '格号 {} 不在本模组的格网里'.format(_brief(name)))
        z, x, y = hits[0]
        col, row = z.raw(x, y)
        odd = col % 2
        out = []
        for dc, dr in ((0, -1), (0, 1), (1, odd - 1), (1, odd), (-1, odd - 1), (-1, odd)):
            px, py = z.center(col + dc, row + dr)
            near = self.locate(z.map, px, py, exact=True)
            if near and near != name and self.known(near):
                out.append(near)
        return out

    def _offset(self, zone):
        """各分区的加倍坐标到同一张地图的公共坐标的平移。相邻分区在交界处对齐，逐个接出去。"""
        if self._offsets is None:
            self._offsets = {}
            for m in self.maps():
                zs = [z for z in self.zones if z.map == m]
                done = {id(zs[0]): (0, 0)}
                todo = zs[1:]
                progress = True
                while todo and progress:
                    progress = False
                    for z in list(todo):
                        for a in zs:
                            if id(a) not in done or a.side != z.side:
                                continue
                            p = self._seam(a, z)
                            if p is None:
                                continue
                            ac, ad = a.doubled(*p)
                            zc, zd = z.doubled(*p)
                            # 同一点在两套格网上的加倍坐标之差就是平移；列差为奇数时行的奇偶要一起换算
                            if (ac - zc) % 2 != (ad - zd) % 2:
                                continue
                            base = done[id(a)]
                            done[id(z)] = (base[0] + ac - zc, base[1] + ad - zd)
                            todo.remove(z)
                            progress = True
                            break
                self._offsets.update(done)
        return self._offsets.get(id(zone))

    @staticmethod
    def _seam(a, b):
        """两个分区交界处的一个格心（取 b 的格网）。不挨着返回 None。"""
        ab = (a.box[0] + a.ox, a.box[1] + a.oy, a.box[2] + a.ox, a.box[3] + a.oy)
        bb = (b.box[0] + b.ox, b.box[1] + b.oy, b.box[2] + b.ox, b.box[3] + b.oy)
        cx, cy = (bb[0] + bb[2]) / 2.0, (bb[1] + bb[3]) / 2.0
        qx, qy = min(max(cx, ab[0]), ab[2]), min(max(cy, ab[1]), ab[3])      # a 的外框上离 b 中心最近的点
        rx, ry = min(max(qx, bb[0]), bb[2]), min(max(qy, bb[1]), bb[3])      # 再拉回 b 的外框
        if max(abs(qx - rx), abs(qy - ry)) > 3 * max(b.dx, b.dy):
            return None
        return b.center(*b.raw((qx + rx) / 2.0, (qy + ry) / 2.0))

    def distance(self, a, b):
        """两格之间的格数。跨地图、或两格所在分区接不到一起时抛 GridError。"""
        pa, pb = self._find(str(a)), self._find(str(b))
        need(pa and pb, '格号 {} 不在本模组的格网里'.format(_brief(a if not pa else b)))
        (za, ax, ay), (zb, bx, by) = pa[0], pb[0]
        need(za.map == zb.map, '{} 和 {} 不在同一张地图上'.format(a, b))
        oa, ob = self._offset(za), self._offset(zb)
        need(oa is not None and ob is not None, '{} 和 {} 所在的图幅接不到一起，距离算不出'.format(a, b))
        ac, ad = za.doubled(ax, ay)
        bc, bd = zb.doubled(bx, by)
        dc, dd = abs(ac + oa[0] - bc - ob[0]), abs(ad + oa[1] - bd - ob[1])
        return dc + max(0, (dd - dc) // 2)


def relabel(table, labels):
    """登记各图幅在剧本书里的叫法。labels: [{map, board, zone, label, verified}]；返回新表。"""
    import copy
    out = copy.deepcopy(table)
    for row in labels:
        hits = [z for z in out['maps'].get(row.get('map'), {}).get('boards', {}).get(row.get('board'), {})
                .get('zones', []) if z.get('name') == row.get('zone')]
        need(len(hits) == 1, '没有这个分区：{} / {} / {}'.format(row.get('map'), row.get('board'), row.get('zone')))
        if 'label' in row:
            hits[0]['label'] = row['label']
        if 'verified' in row:
            hits[0]['verified'] = row['verified']
    return out
