"""预留核实：执行账和记忆库都没有时，把“有没有预留”作为一项工作交给低档子任务，收回结论。Python 3.6+。

  book = open_book(project, caller)                    作 BoardProjection 的 reservations，正式适配器已接上
  row = book.ask(request(board))                       登记并派出，已有结论的直接给出。BoardProjection 发现未核实时自己调
  book.give(编号, 答复, by)                             交回答复，核对后记下结论

  python -B host_adapter/reservation_check.py pending 项目 --session 会话                 等答复的请求编号
  python -B host_adapter/reservation_check.py show    项目 编号 --session 会话            请求原文，交给低档子任务
  python -B host_adapter/reservation_check.py reply   项目 编号 [答复文件] --session 会话  交回答复，省略文件则读标准输入

请求 ocs.reservation_check/1
  {id, kind, tier, side, snapshot, clock, sources, question, reply_format, reply_to}
  sources 逐个列出依据：execlog 执行账、memory 记忆库、sector 区域资料的 reserved_T。每项 {id, state, entries: [{key, T}], why}，
  state 为 absent（本局没有登记）、read（已读出，entries 就是全部）、unreadable（登记了却读不出，或与当前盘面不是同一读点）。
  id 由阵营、分支、盘面和各来源的内容算出，时点不算：盘面和账都没变就是同一项，不重复派。
答复 {request_id, verdict, basis, reservations, why}
  none          没有任何预留。basis 须列全 sources，且各来源都读得出、都没有条目
  found         有预留。reservations 须与 sources 列出的条目逐条相同，多一条、少一条、数不同都不收
  unverifiable  核不了，why 写原因
子任务只下判断，数字一律取自宿主读出的来源。不合格的答复按核不了处理，写明哪里不合格。

谁来办
  观察者局的分方会话：经 roles.workers.Workers.delegate 派本方子任务，动作只有 query，collect、merge 收回。用哪个通道由 model_tiers.py
  按低档挑，要求能开隔离的会话。只给核实另指一个通道时，写环境变量 OCS_LOW_WORKER 指的 JSON 文件，其次 <对局>/low-worker.json，
  格式同 session_host.py 的配置，须写 channel.model，有它就不看档位。没有可用的通道就不派。
  等候为 0（low-worker.json 可另写 wait_s）：答复没到时下次再查，不拖住当前的工具。
  对弈者、主导者的局：Workers 只收观察者局，请求留在登记里，由上层宿主用 pending、show 取出，派低档子代理作答，用 reply 交回。
会话中途失效的换一个新会话再派，同一请求最多 TRIES 次。
"""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(ROOT / 'memory')):
    if _p not in sys.path:
        sys.path.append(_p)

SCHEMA, TIER = 'ocs.reservation_check/1', 'low'
ENV, FILE = 'OCS_LOW_WORKER', 'low-worker.json'
VERDICTS = ('none', 'found', 'unverifiable')
ASKED, DONE = 'asked', 'done'
TRIES = 3
QUESTION = ('只依据 sources 判断本方此刻有没有已登记而未付的补给预留。各来源都没有登记或没有条目，答 none；有条目，答 found 并逐条照抄；'
            '有来源 unreadable，或看不出，答 unverifiable 并写原因。不要推测，不要补数。')
REPLY = dict(request_id='照抄 id', verdict='none、found 或 unverifiable', basis=['看过的来源 id，须列全'],
             reservations=[dict(source='来源 id', key='照抄', T='照抄')], why='一句话')
# 派出的会话或成果已作废，须换新会话；其余拒绝（没有隔离、不是观察者局、盘面不可用、还在等开场）留待下次再试
LOST = ('already_registered', 'child_cancelled', 'parent_cancelled', 'stale_result', 'over_budget', 'host_failed', 'unknown_task',
        'ack_mismatch', 'not_isolated', 'bad_host_reply', 'already_merged')
MOVED = ('parent_cancelled', 'stale_result')              # 局面变化造成的，不计入次数上限
BAD = ('over_scope', 'foreign_data')                       # 收到了答复，但成果本身不合格


class Lost(ValueError):
    """派出的子任务已作废。moved 为真时是局面变化造成的。"""

    def __init__(self, why, moved=False):
        ValueError.__init__(self, why)
        self.moved = moved


def _dump(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True)


# 请求 ---------------------------------------------------------------------
def _entries(held):
    return [dict(key=str(k), T=n) for k, n in sorted(held.items()) if n]


def _execlog(path):
    from host_adapter.board_projection import _rows
    held = {}
    for source, n in _rows(path, 'select source,amount_T from reserve'):
        held[source] = held.get(source, 0) + n
    return held, None


def _memory(path, snapshot):
    import store
    from host_adapter.board_projection import unpaid
    m = store.get(path)
    if not m:
        return {}, '记忆库里没有可用的版本'
    return unpaid(m), None if m['snapshot'] == snapshot else '记忆库的读点不是当前盘面'


def _sector(path):
    d = json.loads(Path(str(path)).read_text('utf-8-sig'))
    ids, held = d.get('counters') or {}, {}
    for k, n in (d.get('reserved_T') or {}).items():      # 键是算子在区域资料里的简称，换成算子编号才归得到格
        k = (ids.get(k) or {}).get('id', k)
        held[k] = held.get(k, 0) + n
    return held, None


def sources(board):
    """三个来源各自的现状。只读。"""
    links, snapshot, out = getattr(board, 'links', None) or {}, board.s.get('snapshot'), []
    for key, path, read, none in (
            ('execlog', links.get('execlog'), _execlog, '本局没有登记执行账'),
            ('memory', links.get('memory'), lambda p: _memory(p, snapshot), '本局没有登记记忆库'),
            ('sector', (board.pack_info or {}).get('sector_path'), _sector, '启动交接包没有区域资料')):
        row = dict(id=key, state='absent', entries=[], why=none)
        if path and not Path(str(path)).is_file():
            row.update(state='unreadable', why='登记了，但文件不在')
        elif path:
            try:
                held, why = read(path)
                if not all(type(n) in (int, float) and 0 <= n < float('inf') for n in held.values()):
                    raise ValueError('预留数不是非负数')
                row.update(state='unreadable' if why else 'read', entries=_entries(held), why=why)
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError) as e:
                row.update(state='unreadable', why='读不出（{}）'.format(type(e).__name__))
        out.append(row)
    return out


def request(board):
    """这份盘面和账的核实请求。内容相同时编号相同。"""
    rows = sources(board)
    branch = getattr(board, 'branch', 'main')
    key = hashlib.sha256(_dump([board.side, branch, board.s.get('snapshot'), rows]).encode('utf8')).hexdigest()[:16]
    clock = board.s.get('clock') or {}
    return dict(schema=SCHEMA, id='reserve-' + key, kind='verify_reservations', tier=TIER, side=board.side, snapshot=board.s.get('snapshot'),
                clock={k: clock.get(k) for k in ('turn', 'sop', 'first')}, sources=rows, question=QUESTION, reply_format=REPLY,
                reply_to='host_adapter.reservation_check:ReservationBook.give')


def judge(req, reply):
    """答复 → {verdict, held, why}。held 是 {来源键: T}，几本账同一个键取大的一个，与 BoardProjection.reserved() 相同。"""
    no = lambda why: dict(verdict='unverifiable', held={}, why=why)
    if not isinstance(reply, dict) or reply.get('request_id') != req['id'] or reply.get('verdict') not in VERDICTS:
        return no('答复不合格：没有照抄请求编号，或 verdict 不在 {} 之内'.format('、'.join(VERDICTS)))
    if reply['verdict'] == 'unverifiable':
        return no(str(reply.get('why') or '子任务没有写原因'))
    blind = [r for r in req['sources'] if r['state'] == 'unreadable']
    if blind:
        return no('；'.join('{} {}'.format(r['id'], r['why']) for r in blind))
    if not isinstance(reply.get('basis'), list) or any(r['id'] not in reply['basis'] for r in req['sources']):
        return no('答复不合格：basis 没有列全各来源')
    listed = {(r['id'], e['key']): e['T'] for r in req['sources'] for e in r['entries']}
    try:
        rows = [((g['source'], g['key']), g['T']) for g in reply.get('reservations') or []]
        given = dict(rows)
    except (KeyError, TypeError):
        return no('答复不合格：reservations 每项须为 {source, key, T}')
    if given != listed or len(rows) != len(given) or (reply['verdict'] == 'found') != bool(listed):
        return no('答复与来源不符：来源列有 {} 条预留，答复是 {}、{} 条'.format(len(listed), reply['verdict'], len(rows)))
    held = {}
    for (_, k), n in listed.items():
        held[k] = max(held.get(k, 0), n)
    return dict(verdict=reply['verdict'], held=held, why=str(reply.get('why') or ''))


# 登记 ---------------------------------------------------------------------
class ReservationBook(object):
    """请求和结论的登记，一席一份。worker(task_id, 请求) 派出或查收：没有答复时返回 None，会话作废时抛 Lost。
    没有 worker 时只登记，idle 写明为什么没有派。via 写明用的是哪个模型和为什么。"""

    def __init__(self, path, worker=None, idle='没有接低档子任务', via=None):
        self.path, self.worker, self.idle, self.via = Path(str(path)), worker, idle, via

    def _do(self, sql, *args):
        with closing(sqlite3.connect(str(self.path), timeout=30)) as db, db:
            db.execute('create table if not exists checks(id text primary key, body text, state text, tries integer, failed integer, '
                       'note text, result text, by text)')
            return db.execute(sql, args).rowcount

    def rows(self):
        if not self.path.is_file():
            return []
        with closing(sqlite3.connect(str(self.path), timeout=30)) as db:
            db.row_factory = sqlite3.Row
            got = [dict(r) for r in db.execute('select * from checks order by rowid')]
        return [dict(r, body=json.loads(r['body']), result=r['result'] and json.loads(r['result'])) for r in got]

    def find(self, rid):
        """登记的那一项 {id, body, state, tries, failed, note, result, by}，没有时为 None。只读。"""
        return next((r for r in self.rows() if r['id'] == rid), None)

    def ask(self, req):
        """登记请求并派出，或查收已派出的。已有结论的不再派。返回登记的那一项。登记处写不进或会话层拒绝都不抛出，原因在 note。"""
        try:
            if self.find(req['id']) is None:
                self._do('insert or ignore into checks values(?,?,?,0,0,?,null,null)', req['id'], _dump(req), ASKED, self.idle)
            row = self.find(req['id'])
            if row['state'] == ASKED and self.worker is not None:
                self._step(row)
            return self.find(req['id'])
        except (OSError, sqlite3.Error) as e:
            return dict(id=req['id'], body=req, state=ASKED, tries=0, failed=0, note='登记处读写不了（{}）'.format(type(e).__name__),
                        result=None, by=None)

    def _step(self, row):
        task = row['id'] + ('-{}'.format(row['tries']) if row['tries'] else '')
        try:
            reply = self.worker(task, row['body'])
        except Lost as e:
            failed = row['failed'] + (not e.moved)
            self._do('update checks set tries=tries+1, failed=?, note=? where id=? and state=? and tries=?',
                     failed, '上一次派出的已作废：{}'.format(e), row['id'], ASKED, row['tries'])
            if failed >= TRIES:
                self._close(row['id'], dict(verdict='unverifiable', held={}, why='派了 {} 次都没有办成，最近一次：{}'.format(failed, e)), 'host')
            return
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as e:
            self._do('update checks set note=? where id=?', '还没有派出：{}'.format(e), row['id'])
            return
        if reply is None:
            self._do('update checks set note=? where id=?', '已派给低档子任务{}，还没有答复'.format(
                '（{}）'.format(self.via) if self.via else ''), row['id'])
        else:
            self.give(row['id'], reply, task)

    def _close(self, rid, result, by):
        return self._do('update checks set state=?, result=?, by=? where id=? and state=?', DONE, _dump(result), by, rid, ASKED)

    def give(self, rid, reply, by):
        """交回答复，核对后记下结论。先交的为准，已有结论的不改。返回登记的那一项。"""
        row = self.find(rid)
        if row is None:
            raise ValueError('没有这项核实请求：{}'.format(rid))
        self._close(rid, judge(row['body'], reply), str(by))
        return self.find(rid)

    def pending(self):
        return [r['id'] for r in self.rows() if r['state'] == ASKED]


def settled(row):
    """这一项是不是已经核清：没有预留，或查到了预留。"""
    return bool(row and row['result'] and row['result']['verdict'] in ('none', 'found'))


def told(row):
    """一项的现状写成一句说明。"""
    if row['result']:
        return '低档子任务核过，核不了：{}（{}）'.format(row['result']['why'], row['id'])
    return '核实请求 {} 已发起，{}'.format(row['id'], row['note'])


# 派给低档子任务 --------------------------------------------------------------
def child_worker(workers, parent):
    """经 Workers 派本方子任务的 worker。workers 是 Workers 或返回它的函数，parent 是宿主签发的分方会话 caller。"""
    def run(task_id, req):
        from roles.state import RoleError
        w = workers() if callable(workers) else workers
        try:
            w.delegate(parent, task_id, req, allow=['query'], budget=dict(messages=0, results=1))
            got = w.collect(task_id)
            if not got:
                if (w.child_status(task_id)['used'] or {}).get('results'):
                    raise Lost('成果已取走而没有记下')             # 上次收件后进程中断
                return None
            body = w.merge(parent, task_id, got[0])['body']
        except RoleError as e:
            if e.code in LOST:
                raise Lost(str(e), e.code in MOVED)
            if e.code not in BAD:
                raise
            body = None                                          # 按不合格的答复处理
        try:
            w.reclaim(task_id, '核实已交回')
        except (ValueError, OSError):
            pass                                                 # 会话没有收掉不影响结论
        return body or {}
    return run


def load_low(project):
    """单给核实指定的会话配置（low-worker.json），没有时为 None。"""
    from roles.integration import session_host
    path = os.environ.get(ENV) or Path(str(project)) / FILE
    if not Path(str(path)).is_file():
        return None
    given = json.loads(Path(str(path)).read_text('utf-8-sig'))
    if not isinstance(given, dict) or not isinstance(given.get('channel'), dict) or not given['channel'].get('model'):
        raise ValueError('低档子任务的配置须写明 channel.model')
    return session_host.check_config(dict(given, channel=dict(dict(wait_s=0), **given['channel'])), project)


def open_book(project, caller):
    """本席的登记处。有可用的低档通道、caller 又是观察者局的分方会话时自动派，否则只登记。"""
    from host_adapter import model_tiers
    from roles.integration.model_channel import seat_file
    path = seat_file(project, caller, 'reservations.sqlite')
    if caller.get('kind') != 'seat':
        return ReservationBook(path, idle='不是观察者局的分方会话，等上层宿主派低档子任务作答')
    try:
        config, via = load_low(project), '{} 指定'.format(FILE)
        if config is None:
            got = model_tiers.pick(project, TIER, need=[model_tiers.ISOLATED])
            config, via = got['config'], got['why']
            if config is None:
                return ReservationBook(path, idle='没有可用的低档通道（{}。可在 {} 或 {} 里指定），等上层宿主派出作答'.format(
                    via, model_tiers.FILE, FILE))
            config = dict(config, channel=dict(config['channel'], wait_s=0))
    except (OSError, ValueError) as e:
        return ReservationBook(path, idle='低档子任务的配置不能用（{}），没有派'.format(e if type(e) is ValueError else type(e).__name__))

    def workers():
        from roles.integration.session_host import ChannelHost
        from roles.workers import Workers
        host = ChannelHost(project, dict(isolation=config['isolation'], channel=config['channel']))
        return Workers(project, host)
    return ReservationBook(path, child_worker(workers, caller), via=via)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd')
    sub.required = True
    for name in ('pending', 'show', 'reply'):
        c = sub.add_parser(name)
        c.add_argument('project')
        if name != 'pending':
            c.add_argument('id')
        if name == 'reply':
            c.add_argument('file', nargs='?')
        c.add_argument('--session', required=True)
    a = p.parse_args(argv)
    from roles import access
    try:
        caller = access.issue(a.project, a.session)
        access.guard(a.project, caller, 'query')
        if not caller.get('side'):
            raise ValueError('协调者不持有席位')
        book = open_book(a.project, caller)
        if a.cmd == 'pending':
            out = book.pending()
        elif a.cmd == 'show':
            out = (book.find(a.id) or {}).get('body')
            if out is None:
                raise ValueError('没有这项核实请求：' + a.id)
        else:
            raw = Path(a.file).read_bytes() if a.file else sys.stdin.buffer.read()
            row = book.give(a.id, json.loads(raw.decode('utf-8-sig')), a.session)
            out = dict(id=row['id'], result=row['result'])
    except (ValueError, OSError, sqlite3.Error) as e:
        sys.stderr.buffer.write((_dump(dict(error=str(e), code=getattr(e, 'code', None))) + '\n').encode('utf8'))
        return 2
    sys.stdout.buffer.write((_dump(out) + '\n').encode('utf8'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
