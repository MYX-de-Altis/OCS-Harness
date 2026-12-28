"""history 自己的旁库：批注和裁定、用量与耗时、模型和工具的输入输出留档、调度状态快照、归档登记。

这是本模块唯一会写的库。调度器库、记忆库和批次目录只读。每行都带范围（对局/阵营/分支），
读取时按范围过滤，分支之间互不可见。只追加：批注不改不删，更正用 supersedes 指向旧批注。Python 3.6+。
"""
import datetime
import json
import sqlite3
import time
import uuid
import subprocess
from pathlib import Path

from .index import HistoryError, canon, digest, read_loop, as_scope

TABLES = """
create table if not exists annotation(n integer primary key autoincrement, scope text, target text, kind text,
  by text, text text, decision text, refs text, supersedes integer, at text);
create table if not exists usage(n integer primary key autoincrement, scope text, step text, kind text, name text,
  tokens_in integer, tokens_out integer, ms integer, started text, ended text, extra text, at text);
create table if not exists io(n integer primary key autoincrement, scope text, step text, kind text, name text,
  request text, response text, sha text, ok integer, at text);
create table if not exists snapshot(scope text, seq integer, body text, at text, primary key(scope, seq));
create table if not exists archive(n integer primary key autoincrement, scope text, path text, manifest text,
  upto integer, at text);
"""
ANNOTATION = ('note', 'ruling', 'correction')
RULINGS = ('approve', 'reject', 'amend', 'defer')
USAGE = ('model', 'tool', 'run')


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


def need(ok, code, why):
    if not ok:
        raise HistoryError(code, why)


def default_path(loop):
    p = Path(str(loop))
    return p.with_name(p.name + '.history.sqlite')


def recorded(loop, scope, name, fn, payload, version=None):
    if getattr(fn, '_history', False) or str(loop) == ':memory:':
        return fn(payload)
    st = Store(default_path(loop))
    try:
        return st.invoke(scope, name, fn, payload, version)
    finally:
        st.close()


class Store:
    def __init__(self, path):
        self.path = str(path)
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        for statement in TABLES.split(';'):
            if statement.strip():
                self.db.execute(statement)

    def close(self):
        self.db.close()

    def _rows(self, table, scope, where='', args=()):
        rows = []
        for r in self.db.execute('select * from {} where scope=? {} order by n'.format(table, where),
                                 (scope,) + tuple(args)):
            d = dict(r)
            for k in ('refs', 'extra', 'request', 'response'):
                if k in d and d[k] is not None:
                    d[k] = json.loads(d[k])
            rows.append(d)
        return rows

    # 批注和裁定 -----------------------------------------------------------
    def annotate(self, index, req):
        """录入一条批注或历史裁定。target 必须是当前范围内已存在的事件号。"""
        need(isinstance(req, dict), 'bad_request', '批注须为对象')
        extra = sorted(set(req) - {'target', 'kind', 'by', 'text', 'decision', 'refs', 'supersedes'})
        need(not extra, 'bad_request', '批注不接受这些字段：' + '、'.join(extra))
        kind = req.get('kind', 'note')
        need(kind in ANNOTATION, 'bad_request', '批注类型取 ' + '、'.join(ANNOTATION))
        need(req.get('by') and str(req.get('text') or '').strip(), 'bad_request', '批注须写明 by 和 text')
        need(req.get('target'), 'bad_request', '批注须指向一个事件号 target')
        index.get(req['target'])
        if kind == 'ruling':
            need(req.get('decision') in RULINGS, 'bad_request', '裁定的 decision 取 ' + '、'.join(RULINGS))
        else:
            need('decision' not in req, 'bad_request', '只有裁定带 decision')
        refs = list(req.get('refs') or [])
        for r in refs:
            index.get(r)
        old = req.get('supersedes')
        if old is not None:
            row = self.db.execute('select scope from annotation where n=?', (old,)).fetchone()
            need(row, 'not_found', '被更正的批注不存在')
            need(row['scope'] == index.scope, 'cross_branch', '不能更正其他分支的批注')
        cur = self.db.execute(
            'insert into annotation(scope,target,kind,by,text,decision,refs,supersedes,at) values(?,?,?,?,?,?,?,?,?)',
            (index.scope, req['target'], kind, str(req['by']), str(req['text']), req.get('decision'),
             canon(refs), old, now()))
        return dict(ok=True, id=index.id('ann', cur.lastrowid), n=cur.lastrowid)

    def annotations(self, scope, target=None):
        rows = self._rows('annotation', scope, 'and target=?' if target else '', (target,) if target else ())
        replaced = {r['supersedes'] for r in rows if r['supersedes'] is not None}
        for r in rows:
            r['superseded'] = r['n'] in replaced
        return rows

    # 用量与耗时 -----------------------------------------------------------
    def meter(self, scope, kind, name, step=None, tokens_in=None, tokens_out=None, ms=None, started=None,
              ended=None, extra=None):
        """记一次模型调用、工具调用或一段运行的用量。数字由调用方如实给出，本库不估算。"""
        scope = as_scope(scope)
        need(kind in USAGE and name, 'bad_request', '用量类型取 ' + '、'.join(USAGE) + '，并写明 name')
        nums = dict(tokens_in=tokens_in, tokens_out=tokens_out, ms=ms)
        for k, v in nums.items():
            need(v is None or isinstance(v, int) and not isinstance(v, bool) and v >= 0, 'bad_request',
                 k + ' 须为非负整数')
        need(any(v is not None for v in nums.values()), 'bad_request', '至少给出 tokens_in、tokens_out、ms 之一')
        cur = self.db.execute(
            'insert into usage(scope,step,kind,name,tokens_in,tokens_out,ms,started,ended,extra,at) '
            'values(?,?,?,?,?,?,?,?,?,?,?)',
            (scope, None if step is None else str(step), kind, str(name), tokens_in, tokens_out, ms, started,
             ended, canon(extra or {}), now()))
        return dict(ok=True, n=cur.lastrowid)

    def usage(self, scope):
        return self._rows('usage', scope)

    # 输入输出留档 ----------------------------------------------------------
    def record_io(self, scope, kind, name, request, response, step=None, ok=True):
        """留下一次模型或工具调用的完整请求和返回。sha 是两者的指纹，供导出后核对。"""
        scope = as_scope(scope)
        need(kind in ('model', 'tool') and name, 'bad_request', '留档类型取 model 或 tool，并写明 name')
        cur = self.db.execute(
            'insert into io(scope,step,kind,name,request,response,sha,ok,at) values(?,?,?,?,?,?,?,?,?)',
            (scope, None if step is None else str(step), kind, str(name), canon(request), canon(response),
             digest([request, response]), 1 if ok else 0, now()))
        return dict(ok=True, n=cur.lastrowid)

    def io(self, scope, step=None):
        return self._rows('io', scope, 'and step=?' if step else '', (str(step),) if step else ())

    def wrap_tools(self, tools, scope):
        """包住本进程登记的核算工具：照常调用，同时留下请求、返回和耗时。交给 Scheduler(path, tools=...)。

        留档写在旁库，不在调度事务里；调度事务回滚后，这次调用仍有记录。工具抛错也记一行再原样抛出。
        """
        scope = as_scope(scope)

        def wrap(name, fn):
            def call(payload):
                return self.invoke(scope, name, fn, payload)
            call._history = True
            return call
        return {k: wrap(k, v) if callable(v) else v for k, v in tools.items()}

    def invoke(self, scope, name, fn, payload, version=None):
        req = json.loads(canon(payload))
        step = ((req.get('instruction') or {}).get('id') or req.get('id')) if isinstance(req, dict) else None
        began, t0 = now(), time.monotonic()
        key = uuid.uuid4().hex
        status = 'error'
        try:
            out = fn(payload)
            canon(out)
            res = out if isinstance(out, dict) else {}
            version = res.get('version') or (res.get('meta') or {}).get('version') or version
            if isinstance(res.get('error'), dict) and res['error'].get('code') == 'E_TIMEOUT':
                status = 'timeout'
            elif res.get('ok') is False or res.get('status') in ('rejected','blocked','unclear'):
                status = 'rejected'
            else:
                status = 'ok'
            return out
        except BaseException as exc:
            out = dict(error=str(exc))
            if isinstance(exc, (TimeoutError,subprocess.TimeoutExpired)) or isinstance(exc.__context__,subprocess.TimeoutExpired):
                status = 'timeout'
            raise
        finally:
            self.db.execute('savepoint tool_pair')
            try:
                n = self.record_io(scope,'tool',name,req,out,step=step,ok=status=='ok')['n']
                self.meter(scope,'tool',name,step=step,ms=int((time.monotonic()-t0)*1000),
                           started=began,ended=now(),extra=dict(io=n,call_id=key,status=status,
                           version=str(version or getattr(fn,'version',None) or 'unversioned')))
            except BaseException:
                self.db.execute('rollback to tool_pair')
                raise
            finally:
                self.db.execute('release tool_pair')

    # 状态快照 -------------------------------------------------------------
    def capture(self, loop):
        """把调度器库当前的状态抄一份到旁库。每步之后调用一次，之后可以精确重建任一步的状态。"""
        L = read_loop(loop)
        need(L['state'], 'bad_source', '该库没有调度状态')
        scope = L['scopes'][0]
        new = self.db.execute('insert or ignore into snapshot values(?,?,?,?)',
                              (scope, L['seq'], canon(L['state']), now())).rowcount == 1
        return dict(ok=True, scope=scope, seq=L['seq'], new=new)

    def snapshot(self, scope, seq):
        row = self.db.execute('select body,at from snapshot where scope=? and seq=?', (scope, seq)).fetchone()
        return dict(state=json.loads(row['body']), at=row['at']) if row else None

    def snapshots(self, scope):
        return [dict(seq=r['seq'], at=r['at']) for r in
                self.db.execute('select seq,at from snapshot where scope=? order by seq', (scope,))]

    # 归档登记 -------------------------------------------------------------
    def archived(self, scope):
        return [dict(r) for r in self.db.execute('select * from archive where scope=? order by n', (scope,))]

    def log_archive(self, scope, path, manifest_sha, upto):
        self.db.execute('insert into archive(scope,path,manifest,upto,at) values(?,?,?,?,?)',
                        (scope, str(path), manifest_sha, upto, now()))

