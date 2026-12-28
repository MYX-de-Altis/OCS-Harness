"""Read a visible position for local planning. The input VSAV is never written.

Nothing about a particular game is fixed here. Side names, the main map, which counters to skip,
how to label them, which markers anchor a direction, the required board layout and the map images
all come from the data pack (pack.json, block "directions"). See README.md.
"""
import sys, json, argparse, zipfile, subprocess, re
from pathlib import Path
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for extra in (str(ROOT), str(ROOT / 'vassal')):
    if extra not in sys.path:
        sys.path.append(extra)
from perception import base, reader

# 数据包没有 directions.kinds 时，按盘面读取器给出的类别标注
KINDS = {'supply': '补给', 'air': '航空', 'transport': '运输', 'ground': '地面'}


def rules(pack):
    return pack.meta.get('directions') or {}


def onmap(pack, p):
    extent = rules(pack).get('extent')
    if p['map'] != (pack.meta.get('maps') or {}).get('main') or p['x'] is None:
        return False
    return not extent or (0 <= p['x'] < extent[0] and 0 <= p['y'] < extent[1])


def match(rule, p):
    return ('name' not in rule or re.search(rule['name'], p['name'] or '')) and \
           ('state' not in rule or rule['state'] in p['state'])


def kind(pack, p):
    table = rules(pack).get('kinds')
    if table is None:
        return KINDS.get(p['category'], '其他')
    return next(r['kind'] for r in table if match(r, p))


def place(p):
    return dict(x=p['x'], y=p['y'], loc=p['hex'])


def counters(pack, snap, side):
    skip = rules(pack).get('skip')
    items = []
    for p in snap['pieces']:
        if not onmap(pack, p) or p['side'] != side or p['visibility'] != 'visible':
            continue
        if re.search(skip, p['name']) if skip else p['category'] == 'marker':
            continue
        items.append(dict(id=p['id'], name=p['name'], **place(p), kind=kind(pack, p), state=p['state']))
    return items


def markers(pack, snap):
    # Neutral map markers that anchor a direction. Ownership is not stored on these counters
    # and is inferred by the planner.
    out = []
    for p in snap['pieces']:
        t = next((a['type'] for a in rules(pack).get('anchors', []) if match(a, p)), None)
        if t and onmap(pack, p):
            out.append(dict(id=p['id'], name=p['name'], **place(p), type=t))
    return out


def snapshot(src, side, pack='auto'):
    src = Path(src)
    pack = pack if isinstance(pack, base.Pack) else base.open_pack(pack, src)
    if pack is None:
        raise ValueError('没有适用于这份存档的数据包：用 --pack 指定启动阶段确定的数据包目录')
    if side not in pack.sides:
        raise ValueError('阵营须为 ' + ' 或 '.join(pack.sides))
    layout = rules(pack).get('layout') or {}
    if layout.get('row'):
        rows = reader._segment().read(str(src))[1]
        if not any(r.rstrip('\\') == layout['row'] for r in rows):
            raise ValueError('Expected board layout: ' + layout.get('need', layout['row']))
    snap = reader.read_save(src, pack)
    if any(p['visibility'] != 'visible' for p in snap['pieces']):
        raise ValueError('存档里有遮蔽或隐藏的算子：方向台只读无隐藏信息的存档')
    items = counters(pack, snap, side)
    if not items:
        raise ValueError('No matching counters')
    enemy = [u for s in pack.sides if s != side for u in counters(pack, snap, s)]
    return dict(source=src.name, sha=snap['source']['sha256'], side=side, sides=list(pack.sides),
                layout=layout.get('id') or pack.id, pack=pack.stamp(), extent=rules(pack).get('extent'),
                assets=items, enemy=enemy, markers=markers(pack, snap))


def maps(pack, module, out):
    """Render lightweight previews of the map images the pack lists, from the given module file."""
    images = rules(pack).get('images') or []
    if not images:
        raise ValueError('数据包没有列出地图底图（directions.images）')
    js = """const sharp=require('sharp'),b=[];
    process.stdin.on('data',c=>b.push(c)).on('end',async()=>{
      await sharp(Buffer.concat(b)).resize({width:3200}).jpeg({quality:86}).toFile(process.argv[1])
    })"""
    out.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(str(module)) as z:
        for im in images:
            subprocess.run(['node', '-e', js, str(out / (im['key'] + '.jpg'))], input=z.read(im['file']), check=True)


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('vsav', type=Path)
    ap.add_argument('out', type=Path)
    ap.add_argument('--side', required=True, help='本方阵营，须是数据包里列出的阵营之一')
    ap.add_argument('--pack', default='auto', help='数据包目录或 id。默认按存档里的模组名和版本匹配')
    ap.add_argument('--maps', action='store_true', help='同时生成地图预览，需要 --module')
    ap.add_argument('--module', type=Path, help='模组文件，生成地图预览时读取')
    args = ap.parse_args()
    try:
        pack = base.open_pack(args.pack, args.vsav)
        data = snapshot(args.vsav, args.side, pack if pack is not None else 'none')
        if args.maps:
            if not args.module:
                raise ValueError('生成地图预览须用 --module 给出模组文件')
            maps(pack, args.module, HERE / 'maps')
    except (ValueError, base.PerceptionError) as e:
        ap.error(str(e))
    print(len(data['assets']), data['side'], data['source'], 'enemy', len(data['enemy']), 'markers', len(data['markers']))
    with args.out.open('x', encoding='utf8') as f:
        raw = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
        f.write(('window.SNAPSHOT=' + raw + ';\n') if args.out.suffix == '.js' else raw)
