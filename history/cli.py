"""OCS 历史查询与追溯的命令行。输出 UTF-8 JSON；失败输出 {"ok":false,"error":{...}} 并返回退出码 2。Python 3.6+。"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import history  # noqa: E402
from history import views  # noqa: E402

WRITES = ('annotate', 'meter', 'record-io', 'capture', 'archive', 'prune', 'drop-branch')


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def args(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--loop', help='调度器库或单独的决策账库')
    p.add_argument('--memory', help='记忆库')
    p.add_argument('--batch', action='append', default=[], help='执行批次目录，可重复')
    p.add_argument('--store', help='history 旁库。写入类命令缺省为 调度器库名.history.sqlite')
    p.add_argument('--scope', help='对局/阵营/分支。库里只有一个范围时可省')
    sub = p.add_subparsers(dest='cmd')
    sub.add_parser('summary')
    sub.add_parser('query').add_argument('request')
    c = sub.add_parser('trace')
    c.add_argument('id')
    c.add_argument('--up', action='store_true')
    c.add_argument('--depth', type=int, default=64)
    c = sub.add_parser('chain')
    c.add_argument('src')
    c.add_argument('dst')
    c = sub.add_parser('view')
    c.add_argument('name', choices=sorted(views.VIEWS))
    c.add_argument('--name', dest='lineage_name')
    c = sub.add_parser('rebuild')
    c.add_argument('--seq', type=int)
    c.add_argument('--memory-seq', type=int)
    c.add_argument('--full', action='store_true')
    c = sub.add_parser('export')
    c.add_argument('out')
    c.add_argument('--seq', type=int)
    c.add_argument('--memory-seq', type=int)
    sub.add_parser('verify').add_argument('folder')
    sub.add_parser('annotate').add_argument('file')
    sub.add_parser('meter').add_argument('file')
    sub.add_parser('record-io').add_argument('file')
    sub.add_parser('capture')
    sub.add_parser('archive').add_argument('out')
    sub.add_parser('prune').add_argument('--before', type=int, required=True)
    c = sub.add_parser('drop-branch')
    c.add_argument('target')
    c.add_argument('--confirm', required=True)
    a = p.parse_args(argv)
    if not a.cmd:
        p.error('缺少命令')
    return a


def run(a):
    if a.cmd == 'verify':
        return history.verify(a.folder)
    path = a.store or (a.loop and str(history.default_path(a.loop)))
    store = None
    if path and (a.cmd in WRITES or Path(path).is_file()):
        store = history.Store(path)
    try:
        if a.cmd in WRITES and store is None:
            raise history.HistoryError('bad_request', '写入类命令须给 --store 或 --loop')
        if a.cmd == 'drop-branch':
            return history.drop_branch(store, a.target, a.confirm)
        if a.cmd == 'capture':
            return store.capture(a.loop)
        ix = history.open_history(a.loop, a.memory, a.batch, a.scope, store)
        if a.cmd == 'summary':
            return dict(ok=True, **ix.summary())
        if a.cmd == 'query':
            return history.query(ix, read(a.request))
        if a.cmd == 'trace':
            return history.trace(ix, a.id, 'up' if a.up else 'down', a.depth)
        if a.cmd == 'chain':
            return history.chain(ix, a.src, a.dst)
        if a.cmd == 'view':
            fn = views.VIEWS[a.name]
            data = fn(ix, a.lineage_name) if a.name == 'lineage' else fn(ix)
            return dict(ok=True, scope=ix.scope, view=a.name, data=data)
        if a.cmd == 'rebuild':
            return history.rebuild(ix, a.seq, a.memory_seq, a.full)
        if a.cmd == 'export':
            return history.export(ix, a.out, a.seq, a.memory_seq)
        if a.cmd == 'annotate':
            return store.annotate(ix, read(a.file))
        if a.cmd == 'meter':
            return store.meter(ix.scope, **read(a.file))
        if a.cmd == 'record-io':
            return store.record_io(ix.scope, **read(a.file))
        if a.cmd == 'archive':
            return history.archive(ix, store, a.out)
        if a.cmd == 'prune':
            return history.prune(ix, store, a.before)
    finally:
        if store is not None:
            store.close()


def main(argv=None):
    code = 0
    try:
        out = run(args(argv))
    except history.HistoryError as e:
        out, code = dict(ok=False, error=dict(code=e.code, message=e.message)), 2
    except (TypeError, ValueError, OSError) as e:
        out, code = dict(ok=False, error=dict(code='bad_request', message=str(e))), 2
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=1, sort_keys=True) + '\n').encode('utf8'))
    return code


if __name__ == '__main__':
    sys.exit(main())
