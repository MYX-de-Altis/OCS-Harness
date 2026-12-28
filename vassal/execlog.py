"""执行账：一条对局线上全部正式批次、事件、原骰、资源预留和写入锁。跨目录、跨会话共用一个 SQLite 文件。

只记录执行器自己能核对的事实：起点和终点指纹、批次指纹、事件、骰、收付。不保存计划和判断。
对局线由两种段接成：batch 表是写入入口落的批次，manual 表是盘面在外面被改动后登记的段（用户自己走子等，见 manual.py）。
后者没有事件、骰和回放证明，verified 恒为“未复核”，不会出现在 batch 表里。
线上每个盘面另在 <执行账>.saves/<指纹>/ 留一份底，原文件被覆盖后仍能比对和续用。留底只增不改，不覆盖用户的文件。
落子、登记、恢复都把结果写成新文件。只有用户明确指定（meta.overwrite_orders，由 roles.authorization.overwrite_save 核过用户原话和口令
后写入）时，write_back 才把结果同时写到用户指定的那份存档上，覆盖前先给原件留底，每次记进 meta.overwrites。
python -B execlog.py DB head | open | manual | map [--event E] [--task T] [--instruction I] | scan ROOT |
                         dup START BATCH.json | reserve SOURCE OWNER T | release OWNER | reserved
"""
import argparse
import contextlib
import datetime
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

import l0

DDL = """
create table if not exists meta(k text primary key, v text);
create table if not exists snapshot(sha text primary key, path text, at text);
create table if not exists batch(n integer primary key autoincrement, key text unique, instruction text, item text,
  kind text, start text, batch_sha text, status text, root text, plan text, end_sha text, receipt text,
  at text, done_at text);
create table if not exists event(event text primary key, batch integer, seg integer, step integer, action text,
  task text, sop integer, outcome text, request text);
create table if not exists dice(event text primary key, batch integer, d6 text, total integer, source text);
create table if not exists reserve(source text, owner text, amount_T integer, note text, at text,
  primary key(source, owner));
create table if not exists refit(event text primary key, batch integer, turn integer, sop integer, side text,
  base text);
create table if not exists manual(n integer primary key autoincrement, start text, end_sha text, by text, source text,
  copy text, after_batch integer, verified text, body text, at text);
"""
PARTS = ('turn.vsav', 'turn.vlog', 'request.json', 'checkpoint.json')
PAY = ('spend', 'transfer', 'receive', 'refit')


class Busy(Exception):
    """另一个写入正在进行，或上一批没有了结。不是回执，调用方不得据此改批次。"""


def need(ok, why):
    if not ok:
        raise ValueError(why)


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def read(path):
    return json.loads(Path(path).read_text('utf-8-sig'))


def published(folder):
    """读一个 turn.py 已发布批次目录并自行核对文件指纹。返回 (checkpoint, request)。"""
    folder = Path(folder)
    cp = read(folder / 'checkpoint.json')
    manifest = read(folder / 'request.json')
    req = manifest['request']
    v = cp.get('verification', {})
    need(manifest.get('module') == cp.get('module'), '请求与检查点的模组指纹不符')
    need(v.get('status') == 'MATCH' and v.get('states', 0) > 0, '批次没有通过独立回放')
    need(v.get('steps') == len(req['actions']) == len(v.get('sop', [])), '步数与请求不符')
    need(sha(folder / 'turn.vsav') == cp['vsav'] and sha(folder / 'turn.vlog') == cp['vlog'], '存档或日志被改动')
    for a in req['actions']:
        need(cp['events'].get(a['event'], {}).get('action') == a['action'], '事件缺失或不一致 ' + a['event'])
    return cp, req


class Registry:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.db = sqlite3.connect(str(self.path), isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(DDL)

    def close(self):
        self.db.close()

    # 写入锁 ----------------------------------------------------------------
    @property
    def lockfile(self):
        return self.path.with_name(self.path.name + '.lock')

    @contextlib.contextmanager
    def writing(self, holder):
        """同一条对局线同一时刻只允许一个写入者。锁文件残留说明上次写入没有正常结束，须先恢复。"""
        try:
            fd = os.open(str(self.lockfile), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise Busy('写入锁被占用：' + self.lockfile.read_text('utf-8', 'replace')[:200])
        try:
            os.write(fd, json.dumps(dict(holder=holder, pid=os.getpid(), at=now()), ensure_ascii=False).encode('utf8'))
            os.close(fd)
            yield
        finally:
            if self.lockfile.exists():
                self.lockfile.unlink()

    def lock_holder(self):
        return read(self.lockfile) if self.lockfile.exists() else None

    def break_lock(self, exited):
        """只在确认原写入进程已退出时清残留锁。不探测进程，由调用方声明。"""
        need(exited is True, '须声明原写入进程确已退出')
        if self.lockfile.exists():
            self.lockfile.unlink()

    # 对局线 ----------------------------------------------------------------
    def meta(self, k, v=None):
        if v is None:
            row = self.db.execute('select v from meta where k=?', (k,)).fetchone()
            return json.loads(row[0]) if row else None
        self.db.execute('insert or replace into meta values(?,?)', (k, json.dumps(v, ensure_ascii=False)))

    def head(self):
        return self.meta('head')

    def know(self, path, digest=None):
        digest = digest or sha(path)
        self.keep(path, digest)
        self.db.execute('insert or replace into snapshot values(?,?,?)', (digest, str(Path(path).resolve()), now()))
        return digest

    def locate(self, digest):
        """按指纹找存档文件，并确认文件仍是那个指纹。"""
        row = self.db.execute('select path from snapshot where sha=?', (digest,)).fetchone()
        if row and Path(row[0]).is_file() and sha(row[0]) == digest:
            return Path(row[0])
        return None

    # 留底 ------------------------------------------------------------------
    @property
    def saves(self):
        return self.path.with_name(self.path.name + '.saves')

    def keep(self, path, digest):
        """给线上的盘面留底。批次目录四个文件一起留，其他存档（如起点）只留存档本身，
        名为 board.vsav，不与批次产物 turn.vsav 混淆。已有的不动，留不成不影响入账。"""
        path, home = Path(path), self.saves / digest
        if home.exists() or path.resolve().parent == home:
            return
        temp = self.saves / (digest + '.tmp{}'.format(os.getpid()))
        whole = path.name == 'turn.vsav' and all((path.with_name(x)).is_file() for x in PARTS)
        try:
            temp.mkdir(parents=True, exist_ok=True)
            for name in PARTS if whole else ('board.vsav',):
                shutil.copyfile(str(path.with_name(name) if whole else path), str(temp / name))
            if sha(temp / ('turn.vsav' if whole else 'board.vsav')) == digest:
                os.rename(str(temp), str(home))
        except OSError:
            pass
        finally:
            shutil.rmtree(str(temp), True)

    def copy(self, digest):
        """留底的存档，内容仍是那个指纹才给。没有时为 None。"""
        for name in ('turn.vsav', 'board.vsav'):
            p = self.saves / str(digest) / name
            if p.is_file() and sha(p) == digest:
                return p
        return None

    def board(self, digest):
        """这个盘面现在可读的文件：登记的那份，或留底。"""
        return self.locate(digest) or self.copy(digest)

    def intact(self, folder, digest):
        """批次目录的存档被覆盖时改用留底目录，其余照原目录。"""
        f = Path(folder) / 'turn.vsav'
        if f.is_file() and sha(f) == digest:
            return Path(folder)
        kept = self.saves / str(digest)
        return kept if self.copy(digest) and all((kept / x).is_file() for x in PARTS) else Path(folder)

    # 用户指定的覆盖 ---------------------------------------------------------
    def order_overwrite(self, order):
        """登记一条覆盖指定 {path, reason, request, grant_id}。request 为 None 时此后每次落子都写，否则只写那一个请求的结果。
        同一范围再来一次以新的为准。expect 是用户指定时文件的指纹：之后又变过的不覆盖。"""
        rows = self.meta('overwrite_orders') or []
        for o in rows:
            if o['status'] == 'active' and o['request'] == order.get('request'):
                o['status'] = 'replaced'
        order = dict(order, n=len(rows) + 1, status='active', expect=sha(order['path']), at=now(), last=None)
        self.meta('overwrite_orders', rows + [order])
        return order

    def stop_overwrite(self, grant_id=None, request=None):
        """停止“每次落子都写”的指定；给了 grant_id 只停随那份长期执行权定下的，给了 request 改停只写那个请求的。返回停掉几条。"""
        rows, n = self.meta('overwrite_orders') or [], 0
        for o in rows:
            if o['status'] == 'active' and o['request'] == request and grant_id in (None, o.get('grant_id')):
                o['status'], n = 'off', n + 1
        if n:
            self.meta('overwrite_orders', rows)
        return n

    def write_back(self, digest, request=None):
        """把盘面 digest 写到现行指定的存档上。没有指定时什么都不做。写不成不影响已经入账的落子，原因记在该条指定的 last 里。
        调用方须持有写入锁（writing）。"""
        rows = self.meta('overwrite_orders') or []
        hit = [o for o in rows if o['status'] == 'active' and o['request'] == request]
        for o in hit:
            o['last'] = dict(self._overwrite(o, digest), snapshot=digest, at=now())
            if o['last']['status'] == 'written':
                o['expect'] = digest
                if request is not None:
                    o['status'] = 'done'
        if hit:                                     # 重读再合并：写文件期间用户可能刚取消，不能改回去
            mine, rows = {o['n']: o for o in hit}, self.meta('overwrite_orders')
            for o in rows:
                if o['n'] in mine:
                    o.update({k: mine[o['n']][k] for k in ('last', 'expect')})
                    if o['status'] == 'active':
                        o['status'] = mine[o['n']]['status']
            self.meta('overwrite_orders', rows)
        return hit

    def _overwrite(self, order, digest):
        target, temp = Path(order['path']), Path(order['path'] + '.ocs-tmp')
        try:
            was = sha(target)
            if was == digest:
                return dict(status='written', backup=None)
            known = self.db.execute('select 1 from snapshot where sha=?', (was,)).fetchone()
            if was != order['expect'] and not known:
                return dict(status='changed', why='你指定之后这份存档又改动过，没有覆盖')
            self.keep(target, was)
            backup, src = self.copy(was), self.board(digest)
            need(backup is not None, '原件没有备份成')
            need(src is not None, '最新盘面没有可读的存档')
            shutil.copyfile(str(src), str(temp))
            need(sha(temp) == digest and sha(target) == was, '复制途中文件变了')
            self.meta('overwrites', (self.meta('overwrites') or []) + [
                dict(order=order['n'], path=str(target), before=was, backup=str(backup), after=digest, at=now())])
            os.replace(str(temp), str(target))
            return dict(status='written', backup=str(backup))
        except (OSError, ValueError) as e:
            return dict(status='failed', why='没有覆盖：' + (str(e) if type(e) is ValueError else type(e).__name__))
        finally:
            if temp.exists():
                try:
                    temp.unlink()
                except OSError:
                    pass

    # 手工段 ----------------------------------------------------------------
    def manuals(self):
        out = []
        for r in self.db.execute('select * from manual order by n'):
            d = dict(r)
            out.append(dict(d, body=json.loads(d['body'])))
        return out

    def last_batch(self):
        return self.db.execute('select coalesce(max(n),0) from batch').fetchone()[0]

    def start_line(self, source):
        """登记对局线起点。已有起点时只接受同一份存档。"""
        digest = self.know(source)
        need(self.head() in (None, digest), '对局线已有不同的盘面，不能重新指定起点')
        self.meta('head', digest)
        return digest

    # 批次 ------------------------------------------------------------------
    def row(self, n):
        r = self.db.execute('select * from batch where n=?', (n,)).fetchone()
        need(r, '没有这个批次 ' + str(n))
        d = dict(r)
        for k in ('plan', 'receipt'):
            d[k] = json.loads(d[k]) if d[k] else None
        return d

    def find(self, start, batch_sha, kind):
        r = self.db.execute('select n from batch where key=?', (self.key(start, batch_sha, kind),)).fetchone()
        return self.row(r[0]) if r else None

    @staticmethod
    def key(start, batch_sha, kind):
        return '{}:{}:{}'.format(start, kind, batch_sha)

    def unfinished(self):
        return [self.row(r[0]) for r in self.db.execute("select n from batch where status='started' order by n")]

    def begin(self, instruction, item, kind, start, batch_sha, root, plan):
        cur = self.db.execute('insert into batch(key,instruction,item,kind,start,batch_sha,status,root,plan,at) '
                              'values(?,?,?,?,?,?,?,?,?,?)',
                              (self.key(start, batch_sha, kind), instruction, item, kind, start, batch_sha, 'started',
                               str(root), json.dumps(plan, ensure_ascii=False), now()))
        return cur.lastrowid

    def save_plan(self, n, plan):
        self.db.execute('update batch set plan=? where n=?', (json.dumps(plan, ensure_ascii=False), n))

    def record(self, n, seg, folder, advance=True, clock=None):
        """把一个已发布分段的事件和骰记入账，并把对局线推进到它的终点。同一分段重复登记不改动。
        clock 是指令的时点（turn、sop），用来把整备按回合、阶段、基地记下；没给时回合记为未知。"""
        cp, req = published(folder)
        rid = l0.digest(req['actions'])
        self.db.execute('begin immediate')
        try:
            for step, a in enumerate(req['actions']):
                out = cp['events'][a['event']]
                old = self.db.execute('select batch,request from event where event=?', (a['event'],)).fetchone()
                if old:
                    need((old[0], old[1]) == (n, rid), '事件号已被另一批次占用 ' + a['event'])
                    continue
                self.db.execute('insert into event values(?,?,?,?,?,?,?,?,?)',
                                (a['event'], n, seg, step, a['action'],
                                 None if a.get('task') is None else str(a['task']), cp['verification']['sop'][step],
                                 json.dumps(dict(out, **{k: a[k] for k in ('purpose', 'source', 'destination', 'amount_T',
                                                                              'side') if k in a}),
                                            ensure_ascii=False), rid))
                if a['action'] == 'roll':
                    self.db.execute('insert into dice values(?,?,?,?,?)',
                                    (a['event'], n, json.dumps(out['dice']), out['total'], out['source']))
                if a['action'] == 'refit':
                    self.note_refit(a, n, cp['verification']['sop'][step], clock)
            self.know(Path(folder) / 'turn.vsav', cp['vsav'])
            if advance:
                self.meta('head', cp['vsav'])
            self.db.execute('commit')
        except BaseException:
            self.db.execute('rollback')
            raise
        return cp, req

    def finish(self, n, status, end, receipt):
        self.db.execute('update batch set status=?, end_sha=?, receipt=?, done_at=? where n=?',
                        (status, end, json.dumps(receipt, ensure_ascii=False), now(), n))

    # 去重 ------------------------------------------------------------------
    def known_events(self, names):
        names = list(names)
        if not names:
            return []
        q = 'select event from event where event in ({})'.format(','.join('?' * len(names)))
        return sorted(r[0] for r in self.db.execute(q, names))

    def duplicates(self, start, batch, root=None):
        """这一批是否与账上已有的正式事件冲突。返回 (同一批次的旧记录或 None, 缺陷列表)。"""
        kind = l0.kind(batch)
        same = self.find(start, l0.digest(batch), kind)
        bad = []
        if same:
            if root is not None and Path(same['root']).resolve() != Path(root).resolve():
                bad.append('同一起点的同一批次已在 {} {}，不得换目录重做'.format(
                    same['root'], '发布' if same['status'] == 'published' else '开始执行'))
            return same, bad
        used = self.known_events(l0.events(batch))
        if used:
            bad.append('事件号已入账：' + '、'.join(used))
        return None, bad

    def scan(self, root):
        """把目录树里已发布的批次收进账，用来识别换目录的重复提交。只读这些目录。"""
        added, skipped = [], []
        for cp_path in sorted(Path(root).rglob('checkpoint.json')):
            folder = cp_path.parent
            try:
                cp, req = published(folder)
                batch = l0.authorized(req)
                kind = l0.kind(batch)
                start = req['sha256']
                if self.find(start, l0.digest(batch), kind):
                    skipped.append(str(folder))
                    continue
                n = self.begin(None, None, kind, start, l0.digest(batch), folder, [dict(dir=str(folder), status='published')])
                self.record(n, 0, folder, advance=False)       # 收旧批次不移动对局线
                self.finish(n, 'published', cp['vsav'], None)
                added.append(str(folder))
            except (ValueError, KeyError, OSError) as e:
                skipped.append('{}: {}'.format(folder, e))
        return dict(added=added, skipped=skipped)

    # 映射表 ----------------------------------------------------------------
    def mapping(self, event=None, task=None, instruction=None, batch=None):
        """原始任务 → 编译动作 → 事件。每行一个事件，带它所属指令、事项、任务、日志步和结果。"""
        q = ('select e.event, e.action, e.task, e.seg, e.step, e.sop, e.outcome, b.n as batch, b.instruction, b.item, '
             'b.kind, b.batch_sha, b.start, b.root from event e join batch b on b.n=e.batch where 1=1')
        args = []
        for col, v in (('e.event', event), ('e.task', None if task is None else str(task)),
                       ('b.instruction', instruction), ('b.n', batch)):
            if v is not None:
                q += ' and {}=?'.format(col)
                args.append(v)
        rows = []
        for r in self.db.execute(q + ' order by b.n, e.seg, e.step', args):
            d = dict(r)
            d['outcome'] = json.loads(d['outcome'])
            rows.append(d)
        return rows

    def dice(self):
        return [dict(event=r[0], batch=r[1], d6=json.loads(r[2]), total=r[3], source=r[4])
                for r in self.db.execute('select * from dice order by rowid')]

    def payments(self):
        return [r for r in self.mapping() if r['action'] in PAY]

    # 整备（15.1 A：每个基地每个整备阶段一次） ------------------------------
    def note_refit(self, a, n, sop, clock=None):
        turn = (clock or {}).get('turn')
        self.db.execute('insert or ignore into refit values(?,?,?,?,?,?)',
                        (a['event'], n, turn if isinstance(turn, int) else None, sop, a.get('side'), str(a['base'])))

    def refits(self, sop):
        """账上某个原生阶段节点的整备：已登记的行（回合可能未知），以及只在事件表里、没有基地与回合记录的事件号。"""
        rows = [dict(r) for r in self.db.execute('select * from refit where sop=? order by rowid', (sop,))]
        known = {r['event'] for r in rows}
        bare = [r[0] for r in self.db.execute("select event from event where action='refit' and sop=?", (sop,))
                if r[0] not in known]
        return rows, bare

    # 资源预留 --------------------------------------------------------------
    def reserve(self, source, owner, amount_T, note=''):
        need(isinstance(amount_T, int) and amount_T > 0 and source and owner, '预留须给来源、持有者和正整数 T')
        self.db.execute('insert or replace into reserve values(?,?,?,?,?)', (str(source), str(owner), amount_T, note, now()))

    def release(self, owner, source=None):
        if source is None:
            self.db.execute('delete from reserve where owner=?', (str(owner),))
        else:
            self.db.execute('delete from reserve where owner=? and source=?', (str(owner), str(source)))

    def reserved(self, exclude=None):
        """各来源被其他持有者占用的 T。exclude 是当前事项，自己的预留不算。"""
        out = {}
        for s, o, n in self.db.execute('select source, owner, amount_T from reserve'):
            if o != exclude:
                out[s] = out.get(s, 0) + n
        return out


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('db', type=Path)
    sub = p.add_subparsers(dest='cmd')
    sub.add_parser('head')
    sub.add_parser('open')
    sub.add_parser('dice')
    sub.add_parser('reserved')
    sub.add_parser('manual')
    c = sub.add_parser('map')
    for k in ('event', 'task', 'instruction'):
        c.add_argument('--' + k)
    sub.add_parser('scan').add_argument('root', type=Path)
    c = sub.add_parser('dup')
    c.add_argument('start')
    c.add_argument('batch', type=Path)
    c = sub.add_parser('reserve')
    c.add_argument('source')
    c.add_argument('owner')
    c.add_argument('amount_T', type=int)
    sub.add_parser('release').add_argument('owner')
    a = p.parse_args()
    r = Registry(a.db)
    if a.cmd == 'head':
        out = dict(head=r.head(), lock=r.lock_holder())
    elif a.cmd == 'open':
        out = r.unfinished()
    elif a.cmd == 'dice':
        out = r.dice()
    elif a.cmd == 'map':
        out = r.mapping(a.event, a.task, a.instruction)
    elif a.cmd == 'scan':
        out = r.scan(a.root)
    elif a.cmd == 'dup':
        same, bad = r.duplicates(a.start, read(a.batch))
        out = dict(ok=not bad and not same, same=same and dict(n=same['n'], root=same['root'], status=same['status']),
                   defects=bad)
    elif a.cmd == 'reserve':
        r.reserve(a.source, a.owner, a.amount_T)
        out = r.reserved()
    elif a.cmd == 'release':
        r.release(a.owner)
        out = r.reserved()
    elif a.cmd == 'manual':
        out = r.manuals()
    elif a.cmd == 'reserved':
        out = r.reserved()
    else:
        p.error('请选择命令')
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=2) + '\n').encode('utf8'))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, sqlite3.Error) as e:
        sys.stderr.buffer.write((json.dumps({'error': str(e)}, ensure_ascii=False) + '\n').encode('utf8'))
        sys.exit(2)
