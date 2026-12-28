"""L-S 局部调用的隔离工作区。Python 3.6+。

已实现
  L-S.01 只读捕获      capture；open_work 另交出与正式库隔离的原生 Scheduler 及其 Ledger
  L-S.02 隔离持久化    start 创建或重用请求；locate 按请求 ID 定位；load、transact 读写；load_view、history 查询
  L-S.03 提交前登记    transact 存入新待办时登记调用意图并预占预算；claim 领取发送权；receive 原子收件；
                       call_status、calls 查询登记；quote 供 fn 在事务内预先算出预算
  L-S.04 过期与再入    recheck 续办前核对；reconcile 只读取出正式效果的原凭据；keep 补存已核提案凭据

存储：每个席位（局、分支、阵营）一个 SQLite 文件，与正式库分开，位置见 scoped_view 的 store。
  question、attempt、alias、grant_log、lineage_log   决策账。本席位全部请求共用，换请求 ID 不能绕过拒绝记录和余额
  scoped_escalation   局部请求提出的上报及裁决，按提出者保存，供其他请求判重。随取消撤回的改存为 <编号>@<请求号>，不再判重。
                      旧版本取消时没有撤回的，在下一笔保存里补做，见 _retire
  scoped_request      每个请求一行：规范请求、起点视图、当前 State（栈、读点、预算、待办、回报）、原生调度状态
  scoped_history      每次保存的 State 和审计，只增不改
  scoped_call         每条外部指令一行：原指令、预占的用量、领取次数、状态，以及收到的回报。调用和事件编号在请求内唯一
  scoped_evidence     宿主交来的工具结果、裁决和变更核证记录、已核提案，按引用保存，只增不改。load_view 并入视图
  scoped_meta         文件属于哪个项目和席位。不符即拒绝，不会把别的库当隔离库写
  journal             原生日志，body 另记 request_id。原生 state 表留空，因此本文件不会被认作正式库

一次外部调用分三笔短事务，发送本身不在任何事务里
  1. transact 或 receive 存入待办    登记为 unsent，用量在此时计入，之后不退
  2. claim                           改为 unconfirmed，提交后才把指令交给调用方发送。只有一方能领到
  3. receive                         改为 received，回报与下一状态、下一条指令的登记同进同退
重启后看 call_status：unsent 从未领取，可以 claim 后发送；unconfirmed 可能已发出，只能向宿主查原调用；
received 已经收件，回报在 event 里，不再发送。withdrawn 是没有发出就作废的指令。

再入时核对什么。key 由 start、locate 绑定宿主，核对在事务外进行，不能省略
  全部写入          宿主绑定的身份须是登记处现行身份，且仍是该席位。旧会话、旧代次和换席一律拒绝
  claim、receive    另须是原调用者，读点各字段、授权和正式待办都没有变化。变化时报 stale，原待办和已存证据不动
  正式效果的回执    可能已经改变盘面，也可能使正式库处于 frozen，所以只核身份与席位，不核读点
  同席位的新会话    可以 reconcile、收回执、挂起、取消或记为 stale，不能登记新待办，也不能代收其他回报

核对期间另一进程可能推进同一请求，见 _judged
  start、recheck          结论和返回的 State、View 出自同一份进度。核完进度已变就按新进度重核
  claim、receive、keep    放行之后在写锁内再核一次进度。拒绝时进度若已变，拒绝不作数，按新进度重核
  reconcile               不核读点，各项取自同一份进度
"""
import contextlib
import json
import sqlite3
from collections import namedtuple
from contextlib import closing
from copy import deepcopy
from pathlib import Path

from scheduler import Scheduler
from ledger import canon
from scoped_basis import ScopedLedger, seed_history
from scoped_frames import accepted, root_frame, withdraw
from scoped_view import (LEDGER, ScopedError, authorize, callback, check, check_grant, check_records, check_spec, conform,
                         project, read_formal, read_memory, read_reported, same_context, sqlite_file, verify)

STORE = 'ocs.scoped.store/3'
TABLES = """
create table scoped_meta(id integer primary key check(id=1), body text not null);
create table scoped_request(request_id text primary key, spec text not null, view text not null,
  rev integer not null, state text not null, seq integer not null, work text not null);
create table scoped_history(n integer primary key autoincrement, request_id text not null, rev integer not null,
  state text not null, audit text not null);
create table scoped_escalation(id text primary key, request_id text not null, body text not null);
create table scoped_call(n integer primary key autoincrement, request_id text not null, call_id text not null,
  rev integer not null, frame_id text not null, kind text not null, instruction text not null, charge text not null,
  status text not null, sends integer not null, event_id text, event text, saved_rev integer,
  unique(request_id,call_id), unique(request_id,rev), unique(request_id,event_id));
create table scoped_evidence(n integer primary key autoincrement, request_id text not null, box text not null,
  ref text not null, body text not null, rev integer not null, call_id text, unique(request_id,box,ref))
"""
UNSENT, UNCONFIRMED, RECEIVED, WITHDRAWN = 'unsent', 'unconfirmed', 'received', 'withdrawn'   # 前两个与 host.lookup 同名同义
COUNTED = ('steps', 'decisions', 'requests', 'tools')
SUSPENDED = ('waiting', 'unclear')                  # 可与 pending 并存的回报
CLOSED = ('completed', 'rejected', 'cancelled', 'stale')     # 请求到此为止，不再接受保存
ROUNDS = 3                                          # 核对期间进度变了，最多按新进度核几遍
FIXED = ('game', 'side', 'branch', 'startup', 'clock', 'snapshot', 'scope_kind', 'scope_game_id', 'permission', 'open',
         'links')


class Captured(object):
    """一次捕获。work 由持有者关闭；memory 说明 memory_seq 为空的原因（disabled 或 missing）。"""

    def __init__(self, context, view, work, formal_seq, memory, source):
        self.context, self.view, self.work = context, view, work
        self.formal_seq, self.memory, self.source = formal_seq, memory, source

    def close(self):
        self.work.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def isolate(raw):
    """用只读取得的数据建立原生 Scheduler，决策账与它同库同事务。正式实例不参与，也不被改写。

    只在内存里。start 核对完成后才把它的状态和账写进本席位的隔离库。
    """
    work = Scheduler(':memory:')
    try:
        with work.tx():
            for table in LEDGER:
                known = [r[1] for r in work.db.execute('pragma table_info({})'.format(table))]
                for row in raw['ledger'][table]:
                    cols = [c for c in known if c in row]
                    work.db.execute('insert into {}({}) values({})'.format(
                        table, ','.join(cols), ','.join('?' * len(cols))), [row[c] for c in cols])

            # 有会话登记时，读点的 game_id 是会话号，与原生 game 不同。links 已清空，故另留 scope_game_id 供 D 侧核对
            session = (raw['state'].get('links') or {}).get('session')
            work.s = dict(deepcopy(raw['state']), scope_kind='scoped', permission='plan_only', open=None,
                          tools={}, links={}, scope_game_id=session or raw['state']['game'])
            work.save('scoped.capture', dict(formal_seq=raw['seq'], formal_version=raw['version']))
    except BaseException:
        work.db.close()
        raise
    return work


def open_work(host, spec):
    """捕获并返回 Captured。读后重新取身份、读点和各库版本，任何一项变化都不交出结果。"""
    return _read(host, spec)


def _read(host, spec):
    spec = check_spec(deepcopy(spec))
    src = authorize(host, spec)
    raw = read_formal(src['db'])
    rules_rev = verify(raw, src)
    memory = read_memory(raw['state'])
    work = isolate(raw)
    try:
        with work.tx():
            context, view = project(raw, src, spec, work, rules_rev, memory['seq'])
            work.save('scoped.view', dict(request_id=spec['request_id'], view_rev=context['view_rev']))
        again = authorize(host, spec)
        check(again['caller'] == src['caller'], 'identity_changed', '读取期间调用身份已变化', 'caller')
        same = again == src and read_formal(src['db'])['version'] == raw['version'] \
            and read_memory(raw['state'])['version'] == memory['version']
        check(same, 'read_changed', '读取期间正式局面、账目或记忆已变化', status='stale')
    except BaseException:
        work.db.close()
        raise
    return Captured(context, view, work, raw['seq'], memory['why'], src)


def capture(host, spec):
    """CONTRACT 第 2 节的公开入口，返回 (context, view)。正式库只读，隔离实例随即关闭。"""
    with open_work(host, spec) as got:
        return got.context, got.view


# 定位 -----------------------------------------------------------------
class Key(tuple):
    """(game_id, branch, side, request_id)，另带隔离库的位置和封存值。由 start 或 locate 取得。

    同一进程可能同时打开几个项目，只凭四项 ID 不知道是哪个文件，所以不接受自己拼的普通元组。
    host 是取得 key 时的宿主，写入前用它重新核身份和读点。没有 host 的 key 只能读。
    """
    store = seal = host = None

    def __new__(cls, ids=(), store=None, seal=None, host=None):
        self = tuple.__new__(cls, ids)
        self.store, self.seal, self.host = store, seal, host
        return self


Started = namedtuple('Started', 'key state view created')


def _key(src, request_id, host=None):
    caller, db = src['caller'], Path(str(src['db'])).resolve()
    store = Path(str(src['store'])) if src.get('store') else db.with_name(db.name + '.scoped.sqlite')
    check(store.is_absolute() and store.resolve() != db, 'wrong_store', '隔离库须是正式库以外的绝对路径', 'store')
    return Key((caller['game_id'], caller['branch'], caller['side'], request_id), str(store.resolve()),
               src['point']['seal'], host)


def _check_key(key):
    check(isinstance(key, Key) and key.store and len(key) == 4 and all(isinstance(k, str) and k for k in key),
          'unbound_key', 'key 须取自 start 或 locate，普通元组没有隔离库的位置', 'key')


def locate(host, request_id, action='query'):
    """只有请求 ID 时（查询、续接、取消）取得 key。先核身份，不建文件，不表示该请求存在。"""
    return _key(authorize(host, None, action), request_id, host)


# 隔离库 ---------------------------------------------------------------
@contextlib.contextmanager
def _busy():
    try:
        yield
    except sqlite3.OperationalError as e:
        check('locked' not in str(e), 'store_busy', '隔离库正被另一进程写入，本次没有保存，可以重试')
        raise


def _connect(key, mode):
    return sqlite3.connect(Path(key.store).as_uri() + '?mode=' + mode, uri=True, isolation_level=None)


def _exists(key):
    """核对文件归属。还没有建立时返回 False，不建文件。"""
    p = Path(key.store)
    if not p.is_file() or not p.stat().st_size:
        return False
    sqlite_file(p, 'wrong_store')
    # 用 rw 而不是 ro：上次写入中断时，SQLite 要先回滚残留的日志才能读
    with _busy(), closing(_connect(key, 'rw')) as db:
        try:
            tables = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
        except sqlite3.OperationalError:
            raise
        except sqlite3.DatabaseError as e:
            raise ScopedError('wrong_store', '隔离库已损坏：' + str(e), 'store')
        if not tables:
            return False
        check('scoped_meta' in tables, 'wrong_store', '该文件不是局部调用的隔离库', 'store')
        meta = json.loads(db.execute('select body from scoped_meta').fetchone()[0])
    check(meta['schema'] == STORE, 'wrong_store', '隔离库的版本不同', 'store')
    check(meta['seat'] == list(key[:3]) and meta['seal'] == key.seal, 'wrong_store', '隔离库属于别的席位或项目', 'store')
    return True


def _create_store(key, cap):
    """文件、全部表和归属在一笔事务里建成。原生表的结构取自捕获用的内存实例。"""
    s = cap.work.s
    meta = dict(schema=STORE, seat=list(key[:3]), seal=key.seal, startup=s['startup']['id'],
                native=[s['game'], s['branch'], s['side']])
    if not _exists(key):
        check(Path(key.store).parent.is_dir(), 'wrong_store', '隔离库所在目录不存在', 'store')
        native = [r[0] for r in cap.work.db.execute(
            "select sql from sqlite_master where sql is not null and name not like 'sqlite_%'")]
        with _busy(), closing(_connect(key, 'rwc')) as db:
            db.execute('begin immediate')
            if not db.execute('select 1 from sqlite_master').fetchone():     # 可能刚被另一进程建好
                for sql in native + TABLES.split(';'):
                    db.execute(sql)
                db.execute('insert into scoped_meta values(1,?)', (canon(meta),))
            db.execute('commit')
        _exists(key)
    with _busy(), closing(_connect(key, 'rw')) as db:
        have = json.loads(db.execute('select body from scoped_meta').fetchone()[0])
    check(have == meta, 'wrong_store', '隔离库属于别的项目或对局', 'store')


class Work(Scheduler):
    """一个请求的原生 Scheduler。状态存在该请求自己的行里，决策账是本席位共用的那一本。"""

    def __init__(self, key):
        self.request_id = key[3]
        Scheduler.__init__(self, key.store)
        self.ledger = ScopedLedger(self.db)         # 哪些尝试已撤回由 _borrow 读入
        self.ledger.ruled = lambda: [e['question'] for e in self.s['escalations'].values() if e['status'] == 'answered' and
                                     not e['delivered'] and e.get('ticket') and not e.get('scoped_request')]

    def saved(self):
        return self.db.execute('select * from scoped_request where request_id=?', (self.request_id,)).fetchone()

    def load(self):
        row = self.saved()
        self.seq, self.s = (row['seq'], json.loads(row['work'])) if row else (0, None)

    def tx(self):
        raise ScopedError('nested_transaction', '局部事务已经打开。原生 next、report、note 另起事务，不能在这里调用')

    def save(self, kind, body):
        self.seq += 1
        self.db.execute('update scoped_request set seq=?, work=? where request_id=?',
                        (self.seq, canon(self.s), self.request_id))
        self.db.execute('insert into journal(seq,kind,body) values(?,?,?)',
                        (self.seq, kind, canon(dict(request_id=self.request_id, body=body))))


@contextlib.contextmanager
def _transaction(key):
    """一笔短事务。中途任何错误都整体撤回，状态、决策账、上报和日志同进同退。"""
    with _busy():
        work = Work(key)
    try:
        with _busy():
            work.db.execute('begin immediate')
        try:
            work.load()                             # 取得写锁后重读
            yield work
            with _busy():
                work.db.execute('commit')
        except BaseException:
            if work.db.in_transaction:
                work.db.execute('rollback')
            raise
    finally:
        work.db.close()


@contextlib.contextmanager
def _sealed(db):
    """执行 fn 期间禁止提交、撤回、另起事务和挂接别的库，否则 fn 的写入会落在事务之外。调用登记和宿主记录只由本模块改写。"""
    barred = (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH)
    writes = (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
    db.set_authorizer(lambda action, *args: sqlite3.SQLITE_DENY if action in barred or
                      action in writes and args[0] in ('scoped_call', 'scoped_evidence') else sqlite3.SQLITE_OK)
    try:
        yield
    except sqlite3.DatabaseError as e:
        check('not authorized' not in str(e), 'transaction_broken', 'fn 不得自行提交、撤回、挂接别的库或改写调用登记和宿主记录')
        raise
    finally:
        db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)      # 3.6 传 None 不能解除


def _record(work, state, audit):
    work.db.execute('update scoped_request set rev=?, state=? where request_id=?',
                    (state['rev'], canon(state), work.request_id))
    work.db.execute('insert into scoped_history(request_id,rev,state,audit) values(?,?,?,?)',
                    (work.request_id, state['rev'], canon(state), canon(audit)))


# 上报只归提出它的请求答复。别的请求只需知道已经报过：副本不列入待答，也不再送达，
# 原生 escalation_basis 仍会据此拒绝重复请示。已撤回的不借，先前借来的副本也去掉，同一份上报可以由别的请求重新提出。
def _borrow(work):
    _retire(work)
    _refresh(work)


def _refresh(work):
    mine, others, released = work.s['escalations'], {}, set()
    for r in work.db.execute('select * from scoped_escalation order by rowid'):
        body, owner = json.loads(r['body']), r['request_id']
        if body['status'] == 'withdrawn':
            released.update(body['withdrawn']['steps'])
        elif owner != work.request_id:
            others[r['id']] = dict(body, scoped_request=owner, to='scoped:' + owner, delivered=True)
    for eid in [k for k, e in mine.items() if e.get('scoped_request') and k not in others]:
        del mine[eid]
    for eid, e in others.items():
        if eid not in mine or mine[eid].get('scoped_request'):
            mine[eid] = e
    work.ledger.released = frozenset(released)


def _lend(work, known):
    """known 是执行前已有的上报号。正式局带来的上报不在表里，也不外借。"""
    for eid, e in work.s['escalations'].items():
        if eid not in known:
            work.db.execute('insert into scoped_escalation values(?,?,?)', (eid, work.request_id, canon(e)))
        elif not e.get('scoped_request'):
            # 原生编号由内容算出，撤回后让出来给重新提出的同一份上报
            name = '{}@{}'.format(eid, work.request_id) if e['status'] == 'withdrawn' else eid
            work.db.execute('update scoped_escalation set id=?, body=? where id=? and request_id=?',
                            (name, canon(e), eid, work.request_id))


def echoes(work, eids):
    """各请求因为与 eids 中的上报重复而停下的那一步的步骤号，取自已存审计。须在撤回 eids 的同一笔事务里调用：
    原生编号由内容算出，撤回后可能归另一份上报使用。"""
    out = []
    for r in work.db.execute("select audit from scoped_history where audit like '%duplicate_escalation%' order by n"):
        audit = json.loads(r['audit'])
        if any(a['kind'] == 'stop' and a['reason'] == 'duplicate_escalation' and set(a['refs']) & set(eids) for a in audit):
            out += [ref for a in audit if a['kind'] == 'ledger' for ref in a['refs']]
    return out


def _retire(work):
    """旧库迁移：以前取消请求不撤回上报，那些上报至今仍是 open，会一直挡住同样的申请。按现行取消规则补撤，随本次保存同进同退。

    表结构没有变，所以隔离库版本不变。撤回后不再是 open，重复执行没有动作。已结束请求的 State 和历史不改，日志另记一条。
    """
    owners = {r['request_id'] for r in work.db.execute('select request_id,body from scoped_escalation')
              if r['request_id'] != work.request_id and json.loads(r['body'])['status'] == 'open'}
    for owner in sorted(owners):
        row = work.db.execute('select state,work,seq from scoped_request where request_id=?', (owner,)).fetchone()
        state = json.loads(row['state'])
        if (state['result'] or {}).get('status') != 'cancelled':
            continue
        audit = json.loads(work.db.execute('select audit from scoped_history where request_id=? order by n desc limit 1',
                                           (owner,)).fetchone()['audit'])
        reason = next((a['reason'] for a in audit if a['kind'] == 'stop'), 'cancelled')
        kept = work.request_id, work.s, work.seq
        work.request_id, work.s, work.seq = owner, json.loads(row['work']), row['seq']
        try:
            _refresh(work)
            known = set(work.s['escalations'])
            raised = withdraw(state, work, reason.partition(': ')[2] or reason, lambda eids: echoes(work, eids))
            _lend(work, known)
            work.save('scoped.retire', dict(refs=raised))
        finally:
            work.request_id, work.s, work.seq = kept


# 创建与读取 ------------------------------------------------------------
def normal(spec):
    """规范请求。白名单和关注键是集合，次序不同仍是同一份请求。"""
    out = deepcopy(spec)
    for box, names in ((out['allow'], ('levels', 'targets', 'tools')), (out['root'], ('watch',))):
        for name in names:
            box[name] = sorted(box[name])
    return out


def _same(host, key, spec, row):
    check(row['spec'] == canon(normal(spec)), 'request_conflict', '同一请求 ID 已用于不同内容', 'spec/request_id')
    got = _checked(host, key)
    return Started(key, got.state, got.view, False)


def start(host, spec):
    """创建请求，或返回同 ID 同内容请求的已有进度。返回 Started(key, state, view, created)。

    先核身份。已有的请求不重建。尚未结束的按 recheck 核对，读点、授权或待办有变化就报错，旧进度仍可用 locate、load 读取。
    正式效果已提交或已确认的不核读点，照常返回，调用方接着用 reconcile 查原凭据。
    新请求存成 rev=0，由 transact(key, 0, fn) 登记第一条指令。
    """
    spec = check_spec(deepcopy(spec))
    key = _key(authorize(host, spec), spec['request_id'], host)
    row = _row(key)
    if row:
        return _same(host, key, spec, row)
    with open_work(host, spec) as cap:
        key = _key(cap.source, spec['request_id'], host)
        got = _create(key, spec, cap)
    return got or _same(host, key, spec, _row(key))


def _create(key, spec, cap):
    """捕获结果落库。捕获期间另一进程已建好同一请求时返回 None，核对留到事务外。"""
    _create_store(key, cap)
    reported = read_reported(cap.source['db'])      # 捕获只带走决策账，不带日志
    with _transaction(key) as work:
        if not work.saved():
            work.s = deepcopy(cap.work.s)
            _seed(work, cap.work.ledger, reported)
            _borrow(work)
            state = dict(schema='ocs.scoped.state/1', spec=spec, context=cap.context, rev=0,
                         stack=[root_frame(spec, work)], pending=None, result=None,
                         usage=dict(steps=0, decisions=0, requests=0, tools=0, elapsed_ms=0))
            conform('state', state)
            work.db.execute('insert into scoped_request values(?,?,?,?,?,?,?)', (
                spec['request_id'], canon(normal(spec)), canon(cap.view), 0, canon(state), 0, canon(work.s)))
            work.save('scoped.start', dict(formal_seq=cap.formal_seq, view_rev=cap.context['view_rev']))
            _record(work, state, [])
            return Started(key, state, cap.view, True)


def _seed(work, source, reported):
    """正式账的历史由 D-G 带入。正式账在上次带入后又有新记录时它拒绝合并，本次不建请求。"""
    try:
        seed_history(work, source, reported)
    except ValueError as e:
        code = str(e)
        check(code != 'history_changed', code, '读点已旧或正式决策账被改写，请重新捕获', status='stale')
        raise ScopedError('seed_refused', code)


def _row(key):
    _check_key(key)
    if not _exists(key):
        return None
    with _busy(), closing(_connect(key, 'rw')) as db:
        db.row_factory = sqlite3.Row
        return db.execute('select * from scoped_request where request_id=?', (key[3],)).fetchone()


def load(key):
    """最近一次保存的 State。没有这个请求时返回 None。不建文件，不改任何内容。"""
    row = _row(key)
    return json.loads(row['state']) if row else None


def asked(key):
    """栈顶帧问模型时原生调度器给的指令，见 scoped_select._Turn。当前没有这样的提问时返回 None。只读。"""
    row = _row(key)
    state, got = (json.loads(row['state']), json.loads(row['work']).get('scoped_asked') or {}) if row else ({}, {})
    if not state.get('stack') or got.get('frame_id') != state['stack'][-1]['frame_id'] or got['instruction']['kind'] != 'MODEL':
        return None
    return got['instruction']


def load_view(key):
    """起点的 View 并入之后收下的宿主记录，供重启后续办。没有这个请求时返回 None。

    记录按引用放在 tool_results 和 evidence，其余字段始终是起点读到的内容。
    """
    _check_key(key)
    if not _exists(key):
        return None
    with _busy(), closing(_connect(key, 'rw')) as db:
        return _view(db, key[3])


def _view(db, request_id):
    row = db.execute('select view from scoped_request where request_id=?', (request_id,)).fetchone()
    if not row:
        return None
    view = json.loads(row[0])
    for box, ref, body in db.execute('select box,ref,body from scoped_evidence where request_id=? order by n', (request_id,)):
        view[box][ref] = json.loads(body)
    return view


def history(key):
    """每次保存的 {rev, state, audit}，按先后排列。"""
    _check_key(key)
    if not _exists(key):
        return []
    with _busy(), closing(_connect(key, 'rw')) as db:
        return [dict(rev=r[0], state=json.loads(r[1]), audit=json.loads(r[2])) for r in db.execute(
            'select rev,state,audit from scoped_history where request_id=? order by n', (key[3],))]


# 保存 -----------------------------------------------------------------
def transact(key, expected_rev, fn):
    """在一笔事务里执行 fn(state, work) 并保存它返回的 Transition={state,audit}，失败则全部撤回。

    请求先由 start 建成 rev=0，第一次保存用 expected_rev=0。当前 rev 不等于 expected_rev 时不执行 fn，报 rev_conflict。
    fn 只做计算和写隔离账，不得在里面调用模型、工具或宿主。state 和 work 只在 fn 内有效。
    新 State 的 rev 须加一。唯一例外是挂起：待办不变，只补上 waiting 或 unclear 的回报，rev 不变。

    新待办在同一事务里登记并预占预算。steps、decisions、requests、tools 由这里按登记计数，fn 填的数不采信（只核对没有减少），
    返回值里是计数后的 State；elapsed_ms 由 fn 按宿主实测填写。超出限额时报 limit_reached，全部撤回。
    收到回报用 receive。在这里换掉原待办表示不再等它：没有领取过的作废；已领取的只读调用只能随请求取消而放弃；
    已领取的正式效果必须先核清。读点已过期时用 stale 的回报结束请求，已领取的只读调用随之放弃。
    执行前核身份与席位，不核读点（claim 会核）。work.view 是并入宿主记录的当前 View，供 fn 使用。
    """
    _check_key(key)
    check(type(expected_rev) is int and expected_rev >= 0, 'bad_rev', 'expected_rev 须为非负整数', 'expected_rev')
    state, _, _ = _peek(key)
    owner = _entitled(key.host, key, state)['caller'] == state['context']['caller']
    with _request(key) as (work, before):
        check(before['rev'] == expected_rev, 'rev_conflict',
              '当前 rev 是 {}，不是 {}'.format(before['rev'], expected_rev), 'expected_rev')
        _unfinished(before)
        return _step(work, before, fn, owner)


@contextlib.contextmanager
def _request(key):
    """打开该请求的一笔短事务，交出 (work, 当前 State)。"""
    check(_exists(key), 'unknown_request', '没有这个局部请求，先用 start 创建')
    with _transaction(key) as work:
        row = work.saved()
        check(row, 'unknown_request', '没有这个局部请求，先用 start 创建')
        yield work, json.loads(row['state'])


def _unfinished(state):
    check(not state['result'] or state['result']['status'] not in CLOSED, 'request_finished', '该请求已经结束')


def _step(work, before, fn, owner, event=None):
    """执行 fn 并保存，供 transact 和 receive 共用。事务由调用方打开。owner 表示写入者就是原调用者。"""
    _borrow(work)
    work.view = _view(work.db, work.request_id)
    native, writes = deepcopy(work.s), work.db.total_changes
    try:
        with _sealed(work.db):
            out = json.loads(canon(fn(deepcopy(before), work)))
    except TypeError as e:
        if 'JSON serializable' not in str(e):
            raise
        raise ScopedError('bad_transition', '返回值不是 JSON 数据：' + str(e), 'transition')
    conform('transition', out, 'bad_transition')
    after = out['state']
    if not owner:
        check(after['pending'] in (None, before['pending']) and after['result'] and (
            event or after['result']['status'] in SUSPENDED + ('cancelled', 'stale')), 'identity_changed',
              '不是原调用者，只能收正式回执、挂起或结束该请求', 'context/caller')
    check(work.s and all(canon(work.s.get(k)) == canon(native.get(k)) for k in FIXED), 'isolation_broken',
          '隔离实例的身份、读点或权限被改动')
    if after['rev'] == before['rev'] and event is None:
        _suspended(before, after)
        check(work.s == native and work.db.total_changes == writes, 'rev_not_advanced', '挂起不能改动隔离账或调度状态')
    else:
        _advanced(before, after)
        if before['pending'] and event is None:
            _leave(work, before['pending'], after)
        _register(work, before, after)
    _lend(work, set(native['escalations']))
    work.save('scoped.save', dict(rev=after['rev']))
    _record(work, after, out['audit'])
    return out


def _suspended(before, after):
    result = after['result'] or {}
    check(before['pending'] and result.get('status') in SUSPENDED and dict(after, result=before['result']) == before,
          'rev_not_advanced', '除补上等待回报外，保存后 rev 须加一', 'transition/state/rev')
    check(before['result'] in (None, result), 'result_conflict', '该待办已有不同的等待回报', 'transition/state/result')
    _reported(after)


def _advanced(before, after):
    path = 'transition/state/'
    check(after['rev'] == before['rev'] + 1, 'bad_rev', 'rev 每次只加一', path + 'rev')
    for name in ('spec', 'context'):
        check(after[name] == before[name], 'request_changed', '保存进度时不能改请求或读点', path + name)
    for name, used in before['usage'].items():
        check(after['usage'][name] >= used, 'usage_reset', '累计用量不能减少', path + 'usage/' + name)
    pending = after['pending']
    if pending:
        top = after['stack'][-1]['frame_id'] if after['stack'] else None
        for name, want in (('request_id', after['spec']['request_id']), ('rev', after['rev']), ('frame_id', top)):
            check(pending[name] == want, 'bad_pending', '待办与请求、rev 或栈顶帧不符', path + 'pending/' + name)
        check(pending['command']['kind'] != 'effect' or 'grant_id' in after['spec'], 'effect_denied',
              '只读请求不能登记正式效果', path + 'pending/command')
    if after['result']:
        _reported(after)


def _reported(state):
    result, path = state['result'], 'transition/state/result/'
    for name, want in (('request_id', state['spec']['request_id']), ('rev', state['rev']), ('usage', state['usage'])):
        check(result[name] == want, 'bad_result', '回报与请求、rev 或用量不符', path + name)
    check(result['commit_ref'] is None or 'grant_id' in state['spec'], 'effect_denied', '只读请求没有正式回执',
          path + 'commit_ref')
    check(not state['pending'] or result['status'] in SUSPENDED, 'bad_result', '仍有待办时只能是等待或结果不明', path + 'status')
    check(result['status'] != 'completed' or not state['stack'], 'bad_result', '完成时栈须为空', 'transition/state/stack')


# 登记与预算 --------------------------------------------------------------
def _call(db, request_id, call_id):
    return db.execute('select * from scoped_call where request_id=? and call_id=?', (request_id, call_id)).fetchone()


def _continues(work, frame_id):
    """同一帧上一次模型发送还没有得出判断：它要求查询，或调用、格式失败。接着发送不算新决策。"""
    for r in work.db.execute('select frame_id,kind,event from scoped_call where request_id=? order by n desc',
                             (work.request_id,)):
        if r['frame_id'] != frame_id:
            return False
        if r['kind'] not in ('tool', 'check'):
            return bool(r['kind'] == 'model' and r['event']
                        and json.loads(r['event'])['reply']['kind'] in ('query', 'failed'))
    return False


def quote(work, state, command):
    """登记 command 后的用量，只读。返回 {charge, usage, over}，over 列出会超出的限额名。

    供 fn 在事务内使用：over 不为空时改交 limit 停点，不返回待办。state 是准备存入的 State，取其栈顶帧和 elapsed_ms。
    """
    kind = command['kind']
    charge = dict(steps=1, decisions=int(kind == 'model' and not _continues(work, state['stack'][-1]['frame_id'])),
                  requests=int(kind == 'model'), tools=int(kind in ('tool', 'check')), elapsed_ms=0,
                  depth=len(state['stack']))
    used, limits = json.loads(work.saved()['state'])['usage'], state['spec']['limits']
    usage = dict({k: used[k] + charge[k] for k in COUNTED}, elapsed_ms=state['usage']['elapsed_ms'])
    over = [k for k in COUNTED if charge[k] and usage[k] > limits[k]]
    over += ['elapsed_ms'] * (usage['elapsed_ms'] >= limits['elapsed_ms']) + ['depth'] * (charge['depth'] > limits['depth'])
    return dict(charge=charge, usage=usage, over=over)


def _permit(work, state):
    """指令须在请求的授权范围内。是否有新依据由 fn 里的原生 gate 判断。"""
    spec, command, path = state['spec'], state['pending']['command'], 'transition/state/pending/command/data'
    kind, data, allow = command['kind'], command['data'], spec['allow']
    if kind == 'model':
        top = state['stack'][-1]['task']
        check(all(data['task'][k] == top[k] for k in ('level', 'target')), 'bad_pending', '模型任务不是栈顶帧的任务', path + '/task')
        check(top['level'] in allow['levels'] and top['target'] in allow['targets'], 'scope_expansion', '任务不在白名单内',
              path + '/task')
    elif kind == 'tool':
        check(data['name'] in allow['tools'] and (spec['kind'] != 'query' or data == spec['tool']), 'scope_expansion',
              '工具不在白名单内，或不是 query 指定的那次查询', path)
    elif kind == 'check':
        check(data['target'] in allow['targets'], 'scope_expansion', '核算目标不在白名单内', path + '/target')
    elif kind == 'effect':
        check(len(state['stack']) == 1 and data['kind'] == spec['kind'] and data['grant_id'] == spec['grant_id'],
              'effect_denied', '只有根帧可以登记请求指定的效果和授权', path)
        for r in work.db.execute("select event from scoped_call where request_id=? and kind='effect' and event is not null",
                                 (work.request_id,)):
            check(json.loads(r['event'])['reply']['data'].get('status') != 'confirmed', 'effect_denied',
                  '该请求的正式效果已经确认，不能再登记一次', path)


def _register(work, before, after):
    """按登记改写四项计数。有新待办时核对范围和限额，写入唯一的调用意图。"""
    pending, usage = after['pending'], dict(after['usage'], **{k: before['usage'][k] for k in COUNTED})
    if pending:
        _permit(work, after)
        check(not _call(work.db, work.request_id, pending['call_id']), 'call_reused', '该调用编号已经登记过',
              'transition/state/pending/call_id')
        got = quote(work, after, pending['command'])
        check(not got['over'], 'limit_reached', '登记后会超出限额：' + '、'.join(got['over']),
              'spec/limits/' + ''.join(got['over'][:1]), 'limit')
        usage = got['usage']
        work.db.execute(
            'insert into scoped_call(request_id,call_id,rev,frame_id,kind,instruction,charge,status,sends) '
            'values(?,?,?,?,?,?,?,?,0)', (work.request_id, pending['call_id'], pending['rev'], pending['frame_id'],
                                          pending['command']['kind'], canon(pending), canon(got['charge']), UNSENT))
    after['usage'] = usage
    if after['result']:
        after['result']['usage'] = dict(usage)


def _leave(work, pending, after):
    """没有收到回报就换掉原待办。"""
    call = _call(work.db, work.request_id, pending['call_id'])
    if call['status'] == UNSENT:
        work.db.execute('update scoped_call set status=? where n=?', (WITHDRAWN, call['n']))
        return
    # 只读调用没有正式后果，取消或过期后登记仍是 unconfirmed，迟到的回报因请求已结束而拒收
    check(call['kind'] != 'effect' and (after['result'] or {}).get('status') in ('cancelled', 'stale'), 'call_unresolved',
          '原调用可能已经发出，须先查清并用 receive 收件', 'transition/state/pending', 'unclear')


# 过期与再入 --------------------------------------------------------------
def _entitled(host, key, state, action=None):
    """宿主绑定的身份须为现行身份，且仍是 key 所指的席位和隔离库。返回本次来源，是否原调用者由各处判断。"""
    check(host is not None, 'unbound_key', '该 key 没有绑定宿主，只能读。写入前用 start 或 locate 重新取得', 'key')
    src = authorize(host, state['spec'], action)
    now = _key(src, key[3])
    check(tuple(now) == tuple(key) and now.store == key.store, 'identity_changed', '当前身份不属于该请求的席位', 'caller')
    check(now.seal == key.seal, 'seal_mismatch', '启动封存与该请求不符', 'point/seal')
    return src


def _current(host, key, state):
    """原调用者、读点、授权和正式待办都与请求创建时相同才放行。只读正式库，不写任何内容。"""
    old, spec = state['context'], state['spec']
    src = _entitled(host, key, state)
    caller, point = src['caller'], src['point']
    for name in sorted(set(caller) | set(old['caller'])):
        check(caller.get(name) == old['caller'].get(name), 'identity_changed', '不是该请求的原调用者', 'context/caller/' + name)
    same_context(old, dict(point=point))
    if 'grant_id' in spec:
        check_grant(host, spec, caller, point['clock'])
    try:
        with _read(host, spec) as cap:
            now = cap.context
    except ScopedError as e:
        # 创建时通过的范围现在不通过，是盘面变了，不是请求有错
        check(e.code not in ('unknown_target', 'level_conflict', 'scope_expansion'), 'stale', str(e), 'context/view_rev', 'stale')
        raise
    check(now['caller'] == old['caller'], 'identity_changed', '不是该请求的原调用者', 'context/caller')
    same_context(old, now)


def _peek(key, call_id=None, event_id=None):
    """事务外先看一眼：(当前 State, 该调用的登记, 该事件是否已收)。"""
    _check_key(key)
    check(_exists(key), 'unknown_request', '没有这个局部请求，先用 start 创建')
    with _busy(), closing(_connect(key, 'rw')) as db:
        db.row_factory = sqlite3.Row
        db.execute('begin')
        row = db.execute('select state from scoped_request where request_id=?', (key[3],)).fetchone()
        call = _call(db, key[3], call_id)
        seen = db.execute('select event from scoped_call where request_id=? and event_id=?', (key[3], event_id)).fetchone()
        db.execute('rollback')
    check(row, 'unknown_request', '没有这个局部请求，先用 start 创建')
    return json.loads(row['state']), call, seen


Progress = namedtuple('Progress', 'state view calls')


def _progress(key):
    """State、View 和全部登记，取自同一读点。"""
    _check_key(key)
    check(_exists(key), 'unknown_request', '没有这个局部请求，先用 start 创建')
    with _busy(), closing(_connect(key, 'rw')) as db:
        db.row_factory = sqlite3.Row
        db.execute('begin')
        row = db.execute('select state from scoped_request where request_id=?', (key[3],)).fetchone()
        check(row, 'unknown_request', '没有这个局部请求，先用 start 创建')
        state = json.loads(row['state'])
        got = Progress(state, _view(db, key[3]), _calls(db, key[3], state))
        db.execute('rollback')
    return got


def _judged(look, judge, confirm=False):
    """按 look() 取得的进度执行 judge，返回 (该份进度, judge 的结果)。

    judge 要读正式库，不能与隔离库同在一笔事务里。其间另一进程推进了请求，拿旧进度对新盘面得出的拒绝可能不成立
    （例如对方已提交效果，盘面因此改变），所以拒绝前重读进度，变了就按新进度重判。
    放行时只有 confirm 才重读，其余由调用方在写锁内再核。
    每遍都有变化时：最后一遍放行的，返回它所依据的那份进度，结论仍与进度相符，只是未必最新；拒绝的报 rev_conflict。
    """
    now = look()
    for _ in range(ROUNDS):
        seen, out, error = now, None, None
        try:
            out = judge(seen)
        except ScopedError as e:
            error = e
        if not error and not confirm:
            break
        now = look()
        if now == seen:
            if error:
                raise error
            break
    check(not error, 'rev_conflict', '核对期间进度一直在变，请重读进度再试')
    return seen, out


def _landed(call):
    """正式效果可能已经生效或已确认。只有这时原凭据优先于读点。"""
    if call['kind'] != 'effect':
        return False
    return call['status'] == UNCONFIRMED or call['status'] == RECEIVED and \
        call['event']['reply']['data'].get('status') == 'confirmed'


def _standing(host, key, now):
    """now 是 _progress 取得的进度。这里不重读隔离库。"""
    state = now.state
    _entitled(host, key, state)
    if state['result'] and state['result']['status'] in CLOSED:
        return 'finished'
    if any(_landed(c) for c in now.calls):
        return 'reconcile'
    _current(host, key, state)
    return 'current'


Checked = namedtuple('Checked', 'stand state view')


def recheck(host, key, resume=None):
    """续办前核对，返回 Checked(stand, state, view)。只读，不改隔离库和正式库。

    stand  finished   请求已结束，state.result 就是结果
           received   resume 带来的事件早已收过，不再处理
           reconcile  正式效果可能已生效或已确认，先用 reconcile 查原凭据，不得重新提交。此时不核读点
           current    身份、读点、授权和正式待办都没有变化，可以续办
    其余情况报错：identity_changed 等为 rejected；读点变化的 status 为 stale，由原调用者另用新请求 ID 重新绑定，
    旧请求的进度和证据保留。resume 为公共 Schema 的 Resume，先查已收事件，再核票据、待办，最后核读点。
    stand 总是就返回的这份 state、view 得出的。核对期间另一进程推进了请求，就按新进度整套重核，票据也重核；
    一直在变而得不出结论时报 rev_conflict，可以重试。返回之后仍可能再变，写入照常由 transact、claim、receive 核对。
    """
    if resume is not None:
        conform('resume', resume, 'bad_resume')
    return _checked(host, key, resume)


def _checked(host, key, resume=None):
    def judge(now):
        if resume is not None and _delivered(host, key, now, resume):
            return 'received'
        return _standing(host, key, now)
    now, stand = _judged(lambda: _progress(key), judge, confirm=True)
    return Checked(stand, now.state, now.view)


def _delivered(host, key, now, resume):
    """核身份和票据。该事件早已收过时返回 True。"""
    state, event = now.state, resume['event']
    _entitled(host, key, state)
    check(resume['request_id'] == event['request_id'] == key[3], 'event_mismatch', '续接属于另一请求', 'resume/request_id')
    for call in now.calls:
        if call['event'] and call['event']['event_id'] == event['event_id']:
            check(canon(call['event']) == canon(event), 'event_conflict', '同一事件编号已收过不同内容', 'resume/event/event_id')
            return True
    _unfinished(state)
    pending, result = state['pending'], state['result'] or {}
    check(pending and resume['resume_ref'] == result.get('resume_ref'), 'wrong_ticket', '不是当前等待的票据',
          'resume/resume_ref')
    check(resume['rev'] == state['rev'], 'event_mismatch', '续接与当前待办不符', 'resume/rev')
    for name in ('rev', 'call_id', 'frame_id'):
        check(event[name] == pending[name], 'event_mismatch', '续接与当前待办不符', 'resume/event/' + name)
    return False


Reconciled = namedtuple('Reconciled', 'state call effect proposal commit_ref receipt')


def reconcile(host, key):
    """取出该请求最近一次正式效果的原凭据，供 L-E 查原批次。只读：不核读点、不碰正式库、不给发送权。

    正式库 frozen、盘面已变或原会话已退出时仍可用，只要求现行身份属于同一席位。key 可由 locate(host, request_id) 取得。
    call 是登记（见 calls）：unsent 表示从未提交；unconfirmed 须核原凭据；received 时 receipt 是已收下的回执。
    effect、state 可直接交 published_receipt；commit_ref 交 recover_effect，提交前退出、没有记下引用时为 None。
    proposal 是保存的提案凭据，没有存过时为 None。查到结果后用 receive 收下，仍不明就不动原待办。
    """
    _entitled(host, key, _peek(key)[0], 'query')
    state, view, rows = _progress(key)
    found = [c for c in rows if c['kind'] == 'effect']
    check(found, 'no_effect', '该请求没有登记过正式效果', 'call_id')
    call = found[-1]
    effect = call['instruction']['command']['data']
    reply = call['event']['reply'] if call['event'] else {}
    receipt = reply['data'] if reply.get('kind') == 'receipt' else None
    ref = (state['result'] or {}).get('commit_ref') or (receipt or {}).get('receipt_ref')
    return Reconciled(state, call, effect, view['evidence'].get(effect['proposal_ref']), ref, receipt)


# 宿主记录 ---------------------------------------------------------------
def _records(host, state, event=None):
    """向绑定的宿主取本次应保存的原件。调用方和模型都没有别的写入途径。"""
    reply = event['reply'] if event else {}
    kind, have = reply.get('kind'), callable(getattr(host, 'scoped_records', None))
    must = event is None or kind in ('record', 'plan') or kind == 'observation' and reply['data']['coverage'] != 'unknown'
    if not must and (not have or not (kind in ('observation', 'ruling', 'escalate') or
                                      kind == 'answer' and 'grant_id' in state['spec'])):
        return []
    try:
        got = callback(host, 'scoped_records')(deepcopy(state), deepcopy(event))
    except ScopedError:
        raise
    except (ValueError, KeyError, PermissionError) as e:
        raise ScopedError('records_refused', '宿主没有交出记录：' + str(e), 'host.scoped_records')
    rows = check_records(got, state, event)
    check(rows or not must, 'record_missing', '宿主没有给出须保存的原件', 'host.scoped_records')
    return rows


def _save_records(work, rows, rev, call_id=None):
    """同一引用只能有一份内容，也不能盖过起点视图里的证据。"""
    view = _view(work.db, work.request_id)
    for box, ref, body in rows:
        if ref in view[box]:
            check(view[box][ref] == body, 'record_conflict', '该引用已有不同内容', box + '/' + ref)
            continue
        work.db.execute('insert into scoped_evidence(request_id,box,ref,body,rev,call_id) values(?,?,?,?,?,?)',
                        (work.request_id, box, ref, canon(body), rev, call_id))


def keep(key):
    """收件之外补存宿主已核的提案凭据，返回并入后的 View。不改 rev、待办和预算，重复调用不重复保存。

    用于根帧给出提案之后：宿主先复核，再 keep，随后在 transact 里用 work.view 调 prepare_effect 并登记效果。
    宿主按哪个 rev 交的凭据就只在那个 rev 存下，其间已推进时报 rev_conflict，不保存。
    """
    def judge(seen):
        _unfinished(seen[0])
        check('grant_id' in seen[0]['spec'], 'effect_denied', '只读请求没有提案凭据')
        _current(key.host, key, seen[0])
        return _records(key.host, seen[0])
    (state, _, _), rows = _judged(lambda: _peek(key), judge)
    with _request(key) as (work, now):
        _unfinished(now)
        check(now['rev'] == state['rev'], 'rev_conflict', '取凭据期间进度已变')
        _save_records(work, rows, now['rev'])
        work.save('scoped.keep', dict(refs=[r[1] for r in rows]))
        return _view(work.db, key[3])


def amend(key, rev, fn):
    """只改决策账里提问的占用，不改 State、rev、待办和用量。fn(state, work) 返回步骤号，没有时不记日志。

    只有原调用者能改。已结束、已有待办或 rev 已变时拒绝。用于提案在登记效果之前被拒，见 scoped_basis.give_back。
    """
    state = _peek(key)[0]
    check(_entitled(key.host, key, state)['caller'] == state['context']['caller'], 'identity_changed', '不是该请求的原调用者',
          'context/caller')
    with _request(key) as (work, now):
        _unfinished(now)
        check(now['rev'] == rev and not now['pending'], 'rev_conflict', '其间进度已变')
        _borrow(work)
        with _sealed(work.db):
            steps = fn(deepcopy(now), work)
        if steps:
            work.save('scoped.release', dict(refs=steps))
        return steps


# 发送与收件 --------------------------------------------------------------
def claim(key, call_id, sends=0, absent=None, at=None):
    """领取当前待办的发送权，返回要发送的原指令。提交之后才返回，调用方随即在事务外发送一次。

    sends 是 call_status 给出的已领取次数，用来保证同一次只有一方领到。首次领取用缺省值。
    已领取过的调用不能再领，报 call_unconfirmed。只有宿主明确答复从未发出时例外：把 host.lookup 的
    {status:'unsent', call_id} 作为 absent 传入。调用方须先确认原发送者已经退出，否则它仍可能随后发出。
    正式效果没有这个例外，只能由 L-E 核对原凭据后用 receive 收下结果。
    领取前核对原调用者、读点、授权和正式待办，有变化就不交出指令。
    at 是领取时的宿主毫秒时钟，记在日志里，见 claimed_at。
    """
    def judge(seen):
        state, call, _ = seen
        if call is None:
            _entitled(key.host, key, state)
            _unfinished(state)
            raise ScopedError('call_not_current', '不是当前待办，不能发送', 'call_id')
        if call['kind'] == 'effect' and call['status'] != UNSENT or (state['result'] or {}).get('status') in CLOSED:
            _entitled(key.host, key, state)         # 下面必定拒绝，报原因时不让过期盖过“只能查原调用”
        else:
            _current(key.host, key, state)
    _judged(lambda: _peek(key, call_id), judge)
    with _request(key) as (work, state):
        _unfinished(state)
        check(state['pending'] and state['pending']['call_id'] == call_id, 'call_not_current', '不是当前待办，不能发送', 'call_id')
        call = _call(work.db, key[3], call_id)
        if call['status'] != UNSENT:
            check(call['kind'] != 'effect' and absent == dict(status=UNSENT, call_id=call_id), 'call_unconfirmed',
                  '该调用可能已经发出，只能查原调用，不得重发', 'call_id', 'unclear')
        check(type(sends) is int and sends == call['sends'], 'claim_conflict', '该调用已被另一方领取', 'sends')
        work.db.execute('update scoped_call set status=?, sends=sends+1 where n=?', (UNCONFIRMED, call['n']))
        work.save('scoped.claim', dict(dict(call_id=call_id, sends=sends + 1), **dict(at=at) if at is not None else {}))
        return json.loads(call['instruction'])


def claimed_at(key, call_id):
    """最近一次领取该调用时的宿主毫秒时钟。没有领取过，或领取时没有记下（旧记录）的，返回 None。只读。"""
    _check_key(key)
    check(_exists(key), 'unknown_request', '没有这个局部请求，先用 start 创建')
    with _busy(), closing(_connect(key, 'rw')) as db:
        for text, in db.execute("select body from journal where kind='scoped.claim' order by n desc"):
            row = json.loads(text)
            if row['request_id'] == key[3] and row['body']['call_id'] == call_id:
                return row['body'].get('at')
    return None


Received = namedtuple('Received', 'transition duplicate')


def receive(key, event, fn):
    """收下当前待办的回报，并在同一事务里执行 fn(state, work) 存下一状态。返回 Received(transition, duplicate)。

    先按 event_id 查已收记录：内容相同则返回当时存下的 Transition，duplicate 为 True，不执行 fn，请求已结束也一样；
    内容不同报 event_conflict。其余回报须与当前待办的 request_id、rev、frame_id、call_id 和答复种类相符，且该调用已领取。
    任何拒绝以及 fn 抛出的错误都整体撤回，原待办继续有效，可以用同一回报再次调用。
    正式回执为 unclear 时不算收到结果，报 receipt_unclear；此时用 transact 补上 unclear 的回报，保留原待办。
    首次收件前核对原调用者、读点、授权和正式待办，过期报 stale。正式效果的答复只核现行身份与席位，见文件开头。
    工具正文、核证记录和提案凭据在此向宿主索取（host.scoped_records），与回报同一事务存下，fn 从 work.view 读取。
    """
    _check_key(key)
    event = json.loads(canon(conform('event', event, 'bad_event')))
    check(event['request_id'] == key[3], 'event_mismatch', '回报属于另一请求', 'event/request_id')

    def judge(now):
        state, call, seen = now
        owner, rows = _entitled(key.host, key, state)['caller'] == state['context']['caller'], []
        if not seen and (state['result'] or {}).get('status') not in CLOSED:
            _answers(event, state['pending'], call)
            if call['kind'] != 'effect':
                _current(key.host, key, state)
                rows = _records(key.host, state, event)
        return owner, rows
    _, (owner, rows) = _judged(lambda: _peek(key, event['call_id'], event['event_id']), judge)
    with _request(key) as (work, before):
        seen = work.db.execute('select event,saved_rev from scoped_call where request_id=? and event_id=?',
                               (key[3], event['event_id'])).fetchone()
        if seen:
            check(seen['event'] == canon(event), 'event_conflict', '同一事件编号已收过不同内容', 'event/event_id')
            row = work.db.execute('select state,audit from scoped_history where request_id=? and rev=? order by n limit 1',
                                  (key[3], seen['saved_rev'])).fetchone()
            return Received(dict(state=json.loads(row['state']), audit=json.loads(row['audit'])), True)
        _unfinished(before)
        pending, reply = before['pending'], event['reply']
        call = pending and _call(work.db, key[3], pending['call_id'])
        _answers(event, pending, call)              # 取得写锁后再核一次
        check(reply['kind'] != 'receipt' or reply['data']['status'] != 'unclear', 'receipt_unclear',
              '正式效果尚未核清，保留原待办', 'event/reply/data/status', 'unclear')
        work.db.execute('update scoped_call set status=?, event_id=?, event=?, saved_rev=? where n=?',
                        (RECEIVED, event['event_id'], canon(event), before['rev'] + 1, call['n']))
        _save_records(work, rows, before['rev'] + 1, pending['call_id'])
        return Received(_step(work, before, fn, owner, event), False)


def _answers(event, pending, call):
    """回报须命中当前待办，且该调用已领取。"""
    check(pending, 'no_pending', '当前没有等待回报的调用', 'event/call_id')
    for name in ('rev', 'call_id', 'frame_id'):
        check(event[name] == pending[name], 'event_mismatch', '回报与当前待办不符', 'event/' + name)
    check(event['reply']['kind'] in accepted(pending['command']), 'event_mismatch', '该类指令不接受这种答复',
          'event/reply/kind')
    check(call['status'] == UNCONFIRMED, 'call_not_sent', '该调用没有领取过发送权，不会有回报', 'event/call_id')


def calls(key):
    """该请求登记过的全部调用，按登记先后。只读。

    每项为 {call_id, status, current, sends, rev, frame_id, kind, instruction, charge, event, saved_rev}。
    current 表示仍是有效待办。charge 是登记时计入的用量，逐项相加即为请求累计，D-G 只需汇总，不要另扣。
    """
    _check_key(key)
    check(_exists(key), 'unknown_request', '没有这个局部请求，先用 start 创建')
    with _busy(), closing(_connect(key, 'rw')) as db:
        db.row_factory = sqlite3.Row
        db.execute('begin')                         # 状态与登记取自同一读点
        row = db.execute('select state from scoped_request where request_id=?', (key[3],)).fetchone()
        check(row, 'unknown_request', '没有这个局部请求，先用 start 创建')
        out = _calls(db, key[3], json.loads(row['state']))
        db.execute('rollback')
    return out


def _calls(db, request_id, state):
    now = (state['pending'] or {}).get('call_id')
    rows = db.execute('select * from scoped_call where request_id=? order by n', (request_id,))
    return [dict({k: r[k] for k in ('call_id', 'status', 'sends', 'rev', 'frame_id', 'kind', 'saved_rev')},
                 current=r['call_id'] == now, instruction=json.loads(r['instruction']), charge=json.loads(r['charge']),
                 event=json.loads(r['event']) if r['event'] else None) for r in rows]


def call_status(key, call_id):
    """一次调用的登记，字段见 calls。没有登记过报 unknown_call，这样的调用不得发送。"""
    found = [c for c in calls(key) if c['call_id'] == call_id]
    check(found, 'unknown_call', '没有登记过这个调用，不得发送', 'call_id')
    return found[0]
