"""启动阶段的只读扫描：找文件、读模组、把模组里的算子和地图缓存到项目目录。

不依赖任何具体游戏。只读模组和存档；只写调用方给出的缓存目录。Python 3.6+。
"""
import hashlib
import json
import os
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

import harness_imports

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / 'ocs-vassal-turn' / 'scripts'
SKIP = {'node_modules', '.git', '__pycache__', 'cache', 'proof', 'tmp', '.venv', 'tiles'}
DOCS = ('.pdf', '.txt', '.md', '.docx', '.html', '.htm')
IMAGES = ('.png', '.gif', '.jpg', '.jpeg', '.svg', '.bmp')


class StartupError(ValueError):
    pass


def need(ok, why):
    if not ok:
        raise StartupError(why)


def sha(path):
    h = hashlib.sha256()
    with open(str(path), 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def tokens(text):
    """比较名称用的词：小写、去标点、去掉过短和泛用的词。"""
    words = re.findall(r'[a-z0-9]+|[一-鿿]+', str(text or '').lower())
    return [w for w in words if len(w) > 1 and w not in ('the', 'of', 'and', 'ocs', 'vmod', 'for', 'rules', 'game')]


def score(name, wanted):
    """名称里出现了多少个想要的词，0 到 1。"""
    want = set(tokens(wanted))
    if not want:
        return 0.0
    flat = re.sub(r'[^a-z0-9一-鿿]+', '', str(name).lower())
    have = set(tokens(name))
    return sum(1 for w in want if w in have or w in flat) / float(len(want))


def walk(roots, exts, depth=4, limit=4000):
    """列出查找目录里指定扩展名的文件。不进缓存、版本库这类目录，不跟深层目录。"""
    out, seen = [], set()
    for root in roots:
        root = Path(root)
        if not root.is_dir():
            continue
        base = len(root.parts)
        for folder, dirs, files in os.walk(str(root)):
            here = Path(folder)
            level = len(here.parts) - base
            dirs[:] = [] if level >= depth else [d for d in sorted(dirs) if d not in SKIP and not d.startswith('.')]
            for name in sorted(files):
                if name.lower().endswith(exts):
                    p = here / name
                    key = str(p).lower()
                    if key not in seen:
                        seen.add(key)
                        out.append(p)
                        if len(out) >= limit:
                            return out
    return out


def inside(path, roots):
    """path 是否在某个目录之内。"""
    p = Path(path).resolve()
    for r in roots:
        try:
            p.relative_to(Path(r).resolve())
            return True
        except ValueError:
            pass
    return False


# 模组 ------------------------------------------------------------------

def module_meta(path):
    """模组包里的通用元数据。不是 VASSAL 模组时抛错。"""
    try:
        with zipfile.ZipFile(str(path)) as z:
            names = z.namelist()
            need('moduledata' in names and any(n in names for n in ('buildFile.xml', 'buildFile')),
                 '不是 VASSAL 模组：' + str(path))
            meta = ET.fromstring(z.read('moduledata'))
    except (OSError, zipfile.BadZipFile, ET.ParseError) as e:
        raise StartupError('读不了模组 {}：{}'.format(path, e))
    return dict(name=meta.findtext('name') or '', version=meta.findtext('version') or '',
                vassal=meta.findtext('VassalVersion') or '', description=meta.findtext('description') or '')


def tree(path):
    with zipfile.ZipFile(str(path)) as z:
        name = 'buildFile.xml' if 'buildFile.xml' in z.namelist() else 'buildFile'
        return ET.fromstring(z.read(name))


def short(tag):
    return tag.rsplit('.', 1)[-1]


def parents(root):
    return {child: parent for parent in root.iter() for child in parent}


def trail(node, up, attrs=('entryName', 'name', 'mapName')):
    out = []
    while node in up:
        node = up[node]
        for a in attrs:
            if node.get(a):
                out.append(node.get(a))
                break
    return list(reversed(out))


def setups(root):
    """模组自带的预置初设（Predefined Setup）。"""
    up, out = parents(root), []
    for e in root.iter():
        if short(e.tag) == 'PredefinedSetup' and e.get('isMenu') != 'true' and e.get('file'):
            out.append(dict(name=e.get('name') or '', file=e.get('file'), menu=trail(e, up, ('name',))))
    return out


def slots(root):
    """算子面板里的每一个算子槽：编号、名称、所在分组、用到的图片。数值不在这里，印在图片上。"""
    up, out = parents(root), []
    for e in root.iter():
        if short(e.tag) != 'PieceSlot':
            continue
        text = e.text or ''
        images = []
        for m in re.finditer(r'[^;,/\\\t]+\.(?:png|gif|jpg|jpeg|svg|bmp)', text, re.I):
            name = m.group(0).strip()
            if name and name not in images:
                images.append(name)
        protos = re.findall(r'prototype;([^\t\\;]+)', text)
        out.append(dict(gpid=e.get('gpid') or '', name=e.get('entryName') or '', group=trail(e, up),
                        images=images, prototypes=sorted(set(protos)),
                        width=e.get('width'), height=e.get('height')))
    return out


def grids(node):
    out = []
    for e in node.iter():
        kind = short(e.tag)
        if kind in ('HexGrid', 'SquareGrid', 'RegionGrid', 'ZonedGrid', 'Zone'):
            row = dict(kind=kind)
            row.update({k: v for k, v in e.attrib.items() if k in (
                'dx', 'dy', 'x0', 'y0', 'sideways', 'name', 'path', 'locationFormat', 'cornersLegal', 'edgesLegal')})
            for n in e:
                if short(n.tag).endswith('Numbering'):
                    row['numbering'] = dict(n.attrib, kind=short(n.tag))
            out.append(row)
    return out


def maps(root):
    """模组的地图窗口和图板：名称、底图文件、格网定义。地形不在这里，画在底图上。"""
    out = []
    for e in root.iter():
        if short(e.tag) not in ('Map', 'PrivateMap', 'PlayerHand') or not e.get('mapName'):
            continue
        boards = []
        for b in e.iter():
            if short(b.tag) == 'Board' and b.get('name'):
                boards.append(dict(name=b.get('name'), image=b.get('image') or None, grids=grids(b)))
        out.append(dict(name=e.get('mapName'), kind=short(e.tag), boards=boards))
    return out


def hexgrid():
    """通用格号换算模块（vassal/hexgrid.py，只用标准库）。按文件路径载入，不改动 sys.path。"""
    name = 'ocs_startup_hexgrid'
    if name not in sys.modules:
        import importlib.util
        spec = importlib.util.spec_from_file_location(name, str(HERE.parent / 'vassal' / 'hexgrid.py'))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules[name] = mod
    return sys.modules[name]


def grid_table(module):
    """模组自带的格网定义整理成的格网表：每张图板的尺寸、分区多边形、六角格网和编号规则。
    坐标与格号的换算全凭这张表，不需要模型；模型只负责确认叫法和对照印刷格号。"""
    try:
        return hexgrid().table(module)
    except (OSError, KeyError, ValueError, zipfile.BadZipFile, ET.ParseError) as e:
        raise StartupError('读不出模组的格网定义：{}'.format(e))


def sheets(table):
    """格网表里的各张图幅：所在地图、图板、分区名和模组给的格号前缀。"""
    return [dict(map=m, board=b, zone=z.get('name'), module_prefix=z['prefix'])
            for m, d in sorted(table['maps'].items()) for b, v in sorted(d['boards'].items()) for z in v['zones']]


def save_layout(vsav):
    """存档里各地图的图板布局。"""
    s = segment()
    try:
        return hexgrid().layout(s.read(vsav)[1])
    except Exception as e:
        raise StartupError('读不了存档 {}：{}'.format(vsav, e))


def turn_trackers(module):
    """模组自带的回合钟（Turn Tracker）：每个回合钟的名字和各层的定义。
    list 层给出各项的名字（按顺序），counter 层只有数字。nested 是该层下面还有几层。"""
    try:
        root = tree(module)
    except (OSError, KeyError, zipfile.BadZipFile, ET.ParseError) as e:
        raise StartupError('读不了模组 {}：{}'.format(module, e))
    out = []
    for e in root.iter():
        if short(e.tag) != 'TurnTracker':
            continue
        levels = []
        for lv in e:
            kind = {'ListTurnLevel': 'list', 'CounterTurnLevel': 'counter'}.get(short(lv.tag))
            if not kind:
                continue
            labels = [x.replace('\\,', ',') for x in re.split(r'(?<!\\),', lv.get('list') or '')] if kind == 'list' else []
            levels.append(dict(kind=kind, name=lv.get('property') or lv.get('name') or '', labels=labels,
                               nested=sum(1 for c in lv if short(c.tag).endswith('TurnLevel'))))
        out.append(dict(name=e.get('name') or '', levels=levels))
    return out


MENU = {'delete': (1,), 'clone': (1,), 'label': (1,), 'obs': (2,), 'hide': (2,), 'emb2': (1, 4, 7), 'replace': (1,),
        'placemark': (1,), 'sendto': (1,), 'return': (1,), 'macro': (2,), 'globalkey': (1,), 'report': ()}


def board_evidence(module):
    """模组里与盘面读法有关的定义，供模型填写 board.json 时对照，也供核对它填的名字确实出自模组：
    layers  图层（Layer）特性：标签、档数、图片、带这种图层的算子举例
    props   动态属性：名字、取值范围、算子举例
    menu    算子右键菜单里出现的命令名
    globals 工具栏上的全局命令名
    tags    原型名和标记（Marker）键，算子定义里用来区分归属或类别
    names   算子面板里的算子名及其分组"""
    try:
        root = tree(module)
    except (OSError, KeyError, zipfile.BadZipFile, ET.ParseError) as e:
        raise StartupError('读不了模组 {}：{}'.format(module, e))
    up = parents(root)
    layers, props, menu, tags, names = {}, {}, set(), set(), {}

    def note(table, key, owner, **extra):
        row = table.setdefault(key, dict(extra, count=0, examples=[]))
        row['count'] += 1
        if owner not in row['examples'] and len(row['examples']) < 6:
            row['examples'].append(owner)

    for e in root.iter():
        kind = short(e.tag)
        if kind not in ('PieceSlot', 'PrototypeDefinition'):
            continue
        owner = e.get('entryName') if kind == 'PieceSlot' else 'prototype ' + (e.get('name') or '')
        if kind == 'PieceSlot' and owner:
            names.setdefault(owner, ' / '.join(trail(e, up)))
        if kind == 'PrototypeDefinition' and e.get('name'):
            tags.add(e.get('name'))
        for part in re.split(r'\\*\t', e.text or ''):
            t = part.replace('\\', '').split(';')
            head = t[0].lstrip('+/').split('/')[-1] if t[0].startswith('+') else t[0]
            if head == 'emb2' and len(t) > 16:
                note(layers, (t[4], len(t[16].split(','))), owner, label=t[4], levels=len(t[16].split(',')),
                     images=t[16].split(',')[:8])
            elif head == 'PROP' and len(t) > 2:
                note(props, (t[1], t[2]), owner, name=t[1], range=t[2])
            elif head == 'prototype' and len(t) > 1:
                tags.add(t[1])
            elif head == 'mark' and len(t) > 1:
                tags.update(x for x in t[1].split(',') if x)
            for i in MENU.get(head, ()):
                if len(t) > i and t[i].strip():
                    menu.add(t[i].strip())
    commands = sorted({e.get('name') or e.get('buttonText') or e.get('text') for e in root.iter()
                       if short(e.tag) in ('GlobalKeyCommand', 'MassKeyCommand', 'StartupGlobalKeyCommand')
                       and (e.get('name') or e.get('buttonText') or e.get('text'))})
    order = lambda table: [table[k] for k in sorted(table, key=lambda k: (str(k[0]), str(k[1]).zfill(6)))]
    return dict(layers=order(layers), props=order(props), menu=sorted(menu), globals=commands, tags=sorted(tags),
                names=[dict(name=k, group=names[k]) for k in sorted(names)], trackers=turn_trackers(module))


def archive_names(path):
    with zipfile.ZipFile(str(path)) as z:
        return z.namelist()


def extract(module, member, dest):
    """从模组包里取一个文件到缓存。member 可以不带 images/ 前缀。"""
    dest = Path(dest)
    with zipfile.ZipFile(str(module)) as z:
        names = z.namelist()
        hit = member if member in names else ('images/' + member if 'images/' + member in names else None)
        if hit is None:
            low = {n.lower(): n for n in names}
            hit = low.get(member.lower()) or low.get('images/' + member.lower())
        need(hit, '模组包里没有 ' + member)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(z.read(hit))
    return dest


def safe(name):
    return re.sub(r'[^\w.\-]+', '_', name, flags=re.U).strip('_') or 'x'


def cache_module(module, folder):
    """把模组里的算子清单、地图清单和预置初设清单写进缓存目录。已有且指纹相同则不重做。"""
    folder = Path(folder)
    digest = sha(module)
    index = folder / 'index.json'
    if index.is_file():
        old = json.loads(index.read_text('utf8'))
        if old.get('module_sha256') == digest and old.get('version') == 2:
            return old
    root = tree(module)
    folder.mkdir(parents=True, exist_ok=True)
    data = dict(version=2, module_sha256=digest, meta=module_meta(module), setups=setups(root),
                counters='counters.json', maps='maps.json')
    piece = slots(root)
    (folder / 'counters.json').write_text(json.dumps(piece, ensure_ascii=False, indent=1), 'utf8')
    (folder / 'maps.json').write_text(json.dumps(maps(root), ensure_ascii=False, indent=1), 'utf8')
    data['counts'] = dict(slots=len(piece), names=len({p['name'] for p in piece}), setups=len(data['setups']),
                          maps=len(maps(root)))
    index.write_text(json.dumps(data, ensure_ascii=False, indent=1), 'utf8')
    return data


def load(path):
    return json.loads(Path(path).read_text('utf8'))


# 存档 ------------------------------------------------------------------

def segment():
    """存档读写模块。按文件路径载入，不改动 sys.path，免得它目录里的同名模块盖住别处的。"""
    return harness_imports.turn_script('segment')


def save_pieces(vsav):
    """存档里每枚算子的名称、所在地图和坐标。只用 VASSAL 存档的通用格式，不认的行跳过。"""
    s = segment()
    try:
        rows = s.read(vsav)[1]
    except Exception as e:
        raise StartupError('读不了存档 {}：{}'.format(vsav, e))
    out = []
    for row in rows:
        if not row.startswith('+/') or row.split('/', 2)[-1].startswith('stack/') or 'piece;' not in row:
            continue
        row = row[:-1] if row.endswith(s.BS) else row
        try:
            face = row.rsplit('piece;', 1)[1].replace(s.BS + '/', '\x00').split('/', 1)[0].replace('\x00', '/').split(';')
            loc = row.split('\t')[-1].split(';')[:3]
        except IndexError:
            continue

        def num(v):
            return int(v) if re.fullmatch(r'-?\d+', str(v)) else None
        out.append(dict(id=row.split('/', 2)[1], name=face[-1], map=loc[0] if len(loc) == 3 and loc[0] else None,
                        x=num(loc[1]) if len(loc) == 3 else None, y=num(loc[2]) if len(loc) == 3 else None))
    return out


def save_node(vsav, clock):
    """存档回合轨记着的当前节点号（时序表的 sop）。clock 是数据包清单的 clock，规则与 memory/batch.phase_of 相同。
    返回 (节点号, 说明)；读不出时节点号为 None，说明写原因。"""
    prefix = (clock or {}).get('row_prefix')
    if not prefix:
        return None, '数据包没有登记回合轨的读法（clock）'
    try:
        rows = [r for r in segment().read(str(vsav))[1] if r.startswith(prefix)]
    except Exception as e:
        return None, '读不了存档：{}'.format(e)
    m = re.match(r'\d+', rows[0][len(prefix):]) if len(rows) == 1 else None
    if not m or (clock.get('nodes') and int(m.group()) >= clock['nodes']):
        return None, '存档里没有唯一可用的回合轨记录'
    return int(m.group()), '存档回合轨'


def save_turn(vsav, track, names, start, last, near=40):
    """由日期轨上回合、月份标志的位置推出当前回合。返回 (回合, 说明)；认不准时回合为 None，说明写原因。

    track：日期轨资料 {map, days: {日: [x, y]}, months: {月: [x, y]}, skip}，与 vassal/gate.track_date 用的同一份；
    names：{turn, month} 两枚标志的算子名；start：{turn, month, day}，某一回合对应的历日；last：剧本结束回合。"""
    if not (track and track.get('map') and track.get('days') and track.get('months')):
        return None, '没有日期轨资料'
    if not (names.get('turn') and names.get('month')):
        return None, '没有登记日期轨上回合、月份标志的算子名'
    if not start:
        return None, '没有起始回合对应的历日'
    if type(last) is not int:
        return None, '剧本没写结束回合，日期轨不记年份，分不出是哪一年的这一天'
    pieces = save_pieces(vsav)

    def at(name, boxes):
        found = [p for p in pieces if p['name'] == name and (p['map'] or '').replace('\\/', '/') == track['map']
                 and p['x'] is not None]       # 存档把图名里的 / 写成转义形式
        if len(found) != 1:
            return None
        hit = [int(k) for k, (x, y) in boxes.items() if abs(found[0]['x'] - x) <= near and abs(found[0]['y'] - y) <= near]
        return hit[0] if len(hit) == 1 else None
    here = at(names['month'], track['months']), at(names['turn'], track['days'])
    if None in here:
        return None, '日期轨上没有唯一且落在格内的回合、月份标志'
    days = sorted(int(d) for d in track['days'])
    skip = {int(m): v for m, v in (track.get('skip') or {}).items()}
    month, day, turn, hits = start['month'], start['day'], start['turn'], []
    if day not in days or day in skip.get(month, []):
        return None, '起始日期不在日期轨上'
    while turn <= last:
        if (month, day) == here:
            hits.append(turn)
        rest = [d for d in days if d > day and d not in skip.get(month, [])]
        if rest:
            day = rest[0]
        else:
            month = month % 12 + 1
            day = [d for d in days if d not in skip.get(month, [])][0]
        turn += 1
    if len(hits) != 1:
        return None, '日期轨上是 {} 月 {} 日，与剧本回合范围内的回合对不上或不唯一'.format(*here)
    return hits[0], '日期轨标志在 {} 月 {} 日'.format(*here)


# 读图用的切片 ----------------------------------------------------------

def tiles(image, folder, area=None, size=1200, overlap=100):
    """把底图在给定范围内切成小块，供模型读图。返回每块的文件和它在底图上的位置。需要 Pillow。"""
    try:
        from PIL import Image
    except ImportError:
        raise StartupError('切图需要 Pillow：请安装，或由玩家提供结构化的地图数据')
    Image.MAX_IMAGE_PIXELS = None
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    img = Image.open(str(image))
    w, h = img.size
    x0, y0, x1, y1 = area or (0, 0, w, h)
    x0, y0, x1, y1 = max(0, int(x0)), max(0, int(y0)), min(w, int(x1)), min(h, int(y1))
    need(x1 > x0 and y1 > y0, '读图范围在底图之外')
    step, out = size - overlap, []
    y = y0
    while y < y1:
        x = x0
        while x < x1:
            box = (x, y, min(x + size, x1), min(y + size, y1))
            name = 'x{}_y{}.png'.format(box[0], box[1])
            target = folder / name
            if not target.is_file():
                img.crop(box).convert('RGB').save(str(target))
            out.append(dict(file=str(target), box=list(box)))
            x += step
        y += step
    return dict(image=str(image), size=[w, h], tiles=out)
