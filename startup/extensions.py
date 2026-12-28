"""数据包扩展表：封存以后补进来的表。数据包清单和启动交接包都不改，另在项目目录登记一份 extensions.json。

  python -B -m startup.extensions enable 项目目录 arrivals [--file 表文件]     缺省用数据包目录下 extensions/<表名>.json
  python -B -m startup.extensions show 项目目录
  python -B -m startup.extensions rows 表文件                                把到达表写成启动阶段 structured/reinforcements.json 的格式

登记时核对表的数据包、模组指纹与本局启动交接包一致，并记下表文件指纹；读取时再核一次，表被改过就拒绝。
没有登记的项目照旧，不会自动用上新表。表的格式见数据包目录 extensions/README.md。
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))

from startup import scan                    # noqa: E402
from startup.package import Package         # noqa: E402
from startup.scan import StartupError, need  # noqa: E402

SCHEMA = 'ocs-pack-extensions/registry/1'
TABLES = {'arrivals': 'ocs-pack-extension/arrivals/1'}


def _read(path):
    return json.loads(Path(str(path)).read_text('utf-8-sig'))


def _checked(package, name, path):
    need(name in TABLES, '没有这种扩展表：{}。可用 {}'.format(name, '、'.join(sorted(TABLES))))
    need(Path(str(path)).is_file(), '找不到扩展表 ' + str(path))
    body, pack = _read(path), package.pack()
    need(body.get('schema') == TABLES[name] and body.get('version'), '{} 须有 schema {} 和 version'.format(path, TABLES[name]))
    need(body.get('pack') == dict(id=pack['id'], version=pack['version']), '扩展表不是为本局的数据包做的')
    need(body['module']['sha256'] == package.module()['sha256'], '扩展表不是从本局的模组抽出来的')
    return body


def enable(project, name, path=None):
    project = Path(str(project)).resolve()
    package = Package.open(project)
    path = Path(str(path)).resolve() if path else Path(package.pack()['pack_dir']) / 'extensions' / (name + '.json')
    body = _checked(package, name, path)
    target = project / 'extensions.json'
    reg = _read(target) if target.is_file() else {}
    if reg.get('startup') != package.ref()['id'] or reg.get('seal') != package.seal:
        reg = dict(schema=SCHEMA, startup=package.ref()['id'], seal=package.seal, tables={})
    reg['tables'][name] = dict(path=str(path), sha256=scan.sha(path), version=body['version'])
    part = target.with_name(target.name + '.part')
    part.write_text(json.dumps(reg, ensure_ascii=False, indent=1) + '\n', 'utf8')
    part.replace(target)
    return reg


def registry(package):
    target = Path(str(package.root)) / 'extensions.json'
    if not target.is_file():
        return {}
    reg = _read(target)
    need(reg.get('schema') == SCHEMA and reg.get('startup') == package.ref()['id'] and reg.get('seal') == package.seal,
         'extensions.json 登记的不是这份启动交接包，须重新登记')
    return reg['tables']


def load(package, name):
    """登记过的扩展表 → (正文, 出处)；没有登记时返回 (None, None)。表被改动、与本局不符时抛 StartupError。"""
    row = registry(package).get(name)
    if row is None:
        return None, None
    need(Path(row['path']).is_file() and scan.sha(row['path']) == row['sha256'], '扩展表已变化：' + row['path'])
    return _checked(package, name, row['path']), 'extension:{}@{}:{}'.format(name, row['version'], row['sha256'][:12])


def arrival_rows(body, side=None):
    """到达表 → Package.reinforcements() 那种行，另带原生 ID。只取可以直接成立的 arrival；其余种类见 pending_rows。"""
    out = []
    for s in body['sheets']:
        if side not in (None, s['side']):
            continue
        for e in s['entries']:
            if e['kind'] != 'arrival' or not e['units'] or not e['date']:
                continue
            names = {}
            for u in e['units']:
                names.setdefault(u['name'], []).append(u['id'])
            out.append(dict(when='{year}-{month:02}-{day:02}'.format(**e['date']), side=s['side'], kind='arrival',
                            units=[dict(name=k, count=len(v), ids=sorted(v)) for k, v in sorted(names.items())],
                            entry=e.get('entry') or body['entry_rule'][s['side']],
                            source=dict(ref='{}:{}@{},{}'.format(body['module']['name'], s['image'], e['at'][0], e['at'][1]))))
    return out


def pending_rows(body, side):
    """要人判断的条目：[{when, kind, text, units}]。transfer 不在内：各套图都在用时不执行（各表说明 3）。"""
    return [dict(when=e['date'] and '{year}-{month:02}-{day:02}'.format(**e['date']), kind=e['kind'], text=e['text'],
                 units=[u['id'] for u in e['units']], map=s['map'])
            for s in body['sheets'] if s['side'] == side for e in s['entries']
            if e['kind'] != 'transfer' and not (e['kind'] == 'arrival' and e['units'])
            or e['kind'] == 'arrival' and e.get('unmatched')]


def main(argv=None):
    p = argparse.ArgumentParser(description='数据包扩展表')
    sub = p.add_subparsers(dest='cmd')
    sub.required = True
    c = sub.add_parser('enable')
    c.add_argument('project')
    c.add_argument('name', choices=sorted(TABLES))
    c.add_argument('--file')
    sub.add_parser('show').add_argument('project')
    sub.add_parser('rows').add_argument('file')
    a = p.parse_args(argv)
    if a.cmd == 'enable':
        return enable(a.project, a.name, a.file)
    if a.cmd == 'show':
        return registry(Package.open(a.project))
    body = _read(a.file)
    need(body.get('schema') == TABLES['arrivals'], '不是到达表')
    return dict(rows=arrival_rows(body))


if __name__ == '__main__':
    try:
        result = main()
    except (StartupError, OSError, ValueError, KeyError) as e:
        sys.stderr.write(json.dumps(dict(error=str(e)), ensure_ascii=False) + '\n')
        sys.exit(2)
    sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False, indent=1) + '\n').encode('utf8'))
