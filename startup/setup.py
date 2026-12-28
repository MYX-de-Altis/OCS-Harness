"""按剧本书生成初设存档。

模型读剧本书，写出“哪枚算子放在哪里”的方案；这里核对方案，再用 VASSAL 自己的引擎把算子放到底稿上，
写出一份新的存档。格号到坐标的换算用模组自己的格网，不依赖任何游戏的坐标公式。底稿和模组只读。
"""
import json
import subprocess
import sys
from pathlib import Path

from . import scan
from .scan import StartupError, need

HERE = Path(__file__).resolve().parent
VASSAL = HERE.parent / 'vassal'


def check(startup, plan, folder):
    """核对方案，返回 (底稿路径, 要移除的算子, 要放的行)。"""
    index = scan.load(folder / 'index.json')
    cat = scan.load(folder / 'counters.json')
    maps = {m['name'] for m in scan.load(folder / 'maps.json')}
    mod = startup.result('module')['path']
    base = plan.get('base')
    need(base, '方案缺底稿 base：模组里的一个预置初设文件名，或一份 .vsav')
    hit = [s for s in index['setups'] if base in (s['file'], s['name'])]
    if hit:
        base_path = scan.extract(mod, hit[0]['file'], startup.cache('setup', 'base-' + scan.safe(hit[0]['file'])))
    else:
        base_path = Path(base)
        need(base_path.is_file() and scan.inside(base_path, startup.roots()), '底稿不是模组里的预置初设，也不是查找目录里的存档')
    clear = plan.get('clear_maps') or []
    need(set(clear) <= maps, '要清空的地图不存在：' + '、'.join(sorted(set(clear) - maps)))
    by_name, by_gpid = {}, {c['gpid']: c for c in cat}
    for c in cat:
        by_name.setdefault(c['name'].casefold(), []).append(c)
    rows = []
    place = plan.get('place')
    need(isinstance(place, list) and place, '方案里没有要放的算子')
    for n, row in enumerate(place):
        where = '第 {} 行'.format(n + 1)
        need(row.get('piece') and row.get('map') in maps and str(row.get('location') or '').strip(),
             where + ' 须有 piece、存在的 map 和 location')
        startup.cited(row, '初设' + where)
        if row.get('gpid'):
            slot = by_gpid.get(str(row['gpid']))
            need(slot and slot['name'].casefold() == row['piece'].casefold(), where + ' 的 gpid 与算子名不符')
        else:
            found = by_name.get(row['piece'].casefold(), [])
            need(found, where + ' 的算子 “{}” 不在模组里'.format(row['piece']))
            need(len(found) == 1, where + ' 的算子 “{}” 在模组里有 {} 个同名的，须给 gpid'.format(row['piece'], len(found)))
            slot = found[0]
        count = int(row.get('count', 1))
        need(1 <= count <= 99, where + ' 的 count 不合理')
        rows.append(dict(piece=slot['name'], gpid=slot['gpid'], map=row['map'], location=str(row['location']).strip(),
                         count=count))
    removed = [p['id'] for p in scan.save_pieces(base_path) if p['map'] in clear] if clear else []
    return base_path, removed, rows


def generate(startup, plan, folder):
    base, removed, rows = check(startup, plan, folder)
    out = startup.cache('setup', 'generated-' + startup.m['id'] + '.vsav')
    if out.is_file():
        out.unlink()
    plan_file = startup.cache('setup', 'plan-' + startup.m['id'] + '.json')
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    plan_file.write_text(json.dumps(plan, ensure_ascii=False, indent=1), 'utf8')
    mod = Path(startup.result('module')['path'])
    command = startup.m.get('setup_generator')
    if command:
        payload = dict(module=str(mod), base=str(base), remove=removed, place=rows, out=str(out))
        p = subprocess.run(command, input=json.dumps(payload, ensure_ascii=False).encode('utf8'),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=900)
        need(p.returncode == 0 and out.is_file(), '初设生成器失败：' + p.stderr.decode('utf8', 'replace')[-600:])
        engine = 'external'
    else:
        engine = native(mod, base, removed, rows, out)
    names = {}
    for p in scan.save_pieces(out):
        names[p['name'].casefold()] = names.get(p['name'].casefold(), 0) + 1
    want = {}
    for r in rows:
        want[r['piece'].casefold()] = want.get(r['piece'].casefold(), 0) + r['count']
    short = [k for k, v in want.items() if names.get(k, 0) < v]
    need(not short, '生成的存档里缺这些算子：' + '、'.join(short[:8]))
    return dict(path=str(out), plan=str(plan_file), base=str(base), placed=sum(want.values()), removed=len(removed),
                engine=engine)


def native(mod, base, removed, rows, out):
    """用执行器的 VASSAL 工作进程生成。工作进程在不显示的桌面上运行。"""
    if str(VASSAL) not in sys.path:
        sys.path.insert(0, str(VASSAL))
    try:
        import native as engine
    except Exception as e:   # 执行器按单一模组配置时可能载入失败
        raise StartupError('没有可用的初设生成器：{}。可在 init 时用 --setup-generator 指定一个'.format(e))
    try:
        eng = engine.pick_engine(mod)['path']
        ins = [['remove', pid] for pid in removed]
        n = 0
        for r in rows:
            for _ in range(r['count']):
                n += 1
                ins.append(['placeat', 'S{}'.format(n), r['gpid'], r['map'], r['location']])
        events, end = engine.call(eng, mod, base, ins, save=True, dismiss=True)
        seg = scan.segment()
        key = seg.read(base)[0]
        seg.serialize(base, out, key, end, 'startup setup | {} pieces'.format(n))
    except ValueError as e:
        raise StartupError('生成初设失败：' + str(e)[-900:])
    placed = sum(1 for e in events if e[0] == 'ALIAS')
    need(placed == n, '引擎只放下了 {} / {} 枚'.format(placed, n))
    return engine.engine_version(eng)
