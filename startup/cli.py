"""启动阶段的命令行。输出 UTF-8 JSON；失败时 stderr 给 {"error": ...}，退出码 2。"""
import argparse
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))
from startup import core, scan
from startup.scan import StartupError, need

LIMIT = 600 * 1024 * 1024


def fetch(project, url, kind, name=None):
    """把一个文件下载到项目缓存。只是下载工具：下载什么、从哪里下载由模型或玩家决定。"""
    s = core.Startup(project)
    s.loaded()
    need(kind in ('rules', 'modules'), 'kind 取 rules 或 modules')
    parts = urllib.parse.urlsplit(url)
    need(parts.scheme in ('http', 'https') and parts.netloc, '只支持 http/https 地址')
    name = scan.safe(name or urllib.parse.unquote(Path(parts.path).name) or 'download')
    need(re.search(r'\.(pdf|txt|md|docx|html?|vmod|zip)$', name, re.I), '文件名要带扩展名（pdf、vmod 等），可用 --name 指定')
    target = s.cache(kind, name)
    need(not target.exists(), '缓存里已有同名文件：' + str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={'User-Agent': 'ocs-harness-startup'})
    size = 0
    tmp = target.with_name(target.name + '.part')
    try:
        with urllib.request.urlopen(req, timeout=120) as r, open(str(tmp), 'wb') as f:
            for block in iter(lambda: r.read(1 << 20), b''):
                size += len(block)
                need(size <= LIMIT, '文件超过 600 MB，已中止')
                f.write(block)
        need(size > 0, '下载到的文件是空的')
        tmp.replace(target)
    finally:
        if tmp.exists():
            tmp.unlink()
    return dict(path=str(target), url=url, size=size, sha256=scan.sha(target))


def main(argv=None):
    p = argparse.ArgumentParser(description='OCS harness 启动阶段')
    sub = p.add_subparsers(dest='cmd')
    sub.required = True

    def command(name, *extra):
        c = sub.add_parser(name)
        c.add_argument('project', type=Path, help='项目目录')
        for x in extra:
            c.add_argument(x)
        return c

    c = command('init')
    c.add_argument('--search', action='append', default=[], type=Path, help='另外到哪些目录找模组和规则文件，可重复')
    c.add_argument('--series', default='ocs')
    c.add_argument('--setup-generator', nargs='+', help='自备的初设生成命令，从标准输入收 JSON')
    command('next')
    command('report', 'result')
    command('status')
    command('verify')
    c = command('adopt', 'other')
    c.add_argument('--step', action='append')
    command('current', 'vsav')
    c = command('fetch', 'url')
    c.add_argument('--kind', required=True, choices=['rules', 'modules'])
    c.add_argument('--name')
    c = command('read', 'section')
    c.add_argument('--side')
    c.add_argument('--name', action='append', help='counters：只取这些算子')
    c.add_argument('--hex', action='append', help='map：只取这些格')
    c.add_argument('--board')
    c.add_argument('--when', help='reinforcements：只取该时间')
    a = p.parse_args(argv)
    s = core.Startup(a.project)
    if a.cmd == 'init':
        return s.init([str(x) for x in a.search], a.series, a.setup_generator)
    if a.cmd == 'next':
        return s.next()
    if a.cmd == 'report':
        text = sys.stdin.read() if a.result == '-' else Path(a.result).read_text('utf-8-sig')
        return s.report(json.loads(text))
    if a.cmd == 'status':
        return s.status()
    if a.cmd == 'verify':
        problems = s.verify()
        return dict(ready=not problems, problems=problems, startup=s.ref() if not problems else None)
    if a.cmd == 'adopt':
        return s.adopt(a.other, a.step)
    if a.cmd == 'current':
        return s.current(a.vsav)
    if a.cmd == 'read':
        from startup.package import Package
        pack = Package.open(a.project)
        if a.section == 'seat':
            return pack.for_seat(a.side)
        query = {}
        if a.section == 'counters' and a.name:
            query['names'] = a.name
        if a.section == 'map':
            query.update({k: v for k, v in dict(board=a.board, hexes=a.hex).items() if v})
        if a.section == 'reinforcements' and a.when:
            query['when'] = a.when
        return pack.read(a.section, a.side, **query)
    if a.cmd == 'fetch':
        return fetch(a.project, a.url, a.kind, a.name)


if __name__ == '__main__':
    try:
        out = main()
    except (StartupError, ValueError, OSError, KeyError) as e:
        sys.stderr.write(json.dumps(dict(error=str(e)), ensure_ascii=False) + '\n')
        sys.exit(2)
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=1) + '\n').encode('utf8'))
