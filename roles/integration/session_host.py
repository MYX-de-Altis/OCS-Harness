"""真实会话宿主：roles.workers.SessionHost 的正式实现，模型请求一律经 model_channel.py。Python 3.6+。

  workers = Workers(project)                               不给 host 时就用它
  python -B roles/cli.py switch 项目 角色                   不给 --host 时也用它

一个会话 = 一个目录 <对局>/roles/sessions/<句柄>/，里面是它自己的消息登记（session.sqlite）和模型通道登记（channel.sqlite）。
模型不留状态：每次请求都带上该会话自己的全部上下文（领取的资料、此前收到的消息和自己的答复），别的会话的内容不在里面。
建会话时真的问一次模型，让它读资料后报回封存和摘要，作为领取确认。只有要求答复的消息才问模型（观察者的待决问题、子任务的
开工资料和追加消息），交接、续接资料、终止说明只登记，随下一次提问一起带上。

隔离由配置决定，达不到就阻塞（capabilities 的 isolation 为 None），不退化为共用一个上下文：
  外部命令 preset=claude   每问另起一个进程，不留会话记录，不带工具，工作目录是空目录：process
  其他外部命令、上层代答    本工程看不到对方怎样作答，须由部署方声明 isolation。声明的含义是：每个会话由互不相通的上下文作答
配置：环境变量 OCS_SESSION_HOST 指的 JSON 文件，其次 <对局>/session-host.json
  {"isolation": "context"}                                上层代答，每个会话交给一个单独的子代理
  {"channel": {"mode": "command", "preset": "claude"}}     channel 同 model_channel.py 的配置，省略时用那边的配置

上层代答（mailbox）
  python -B roles/integration/session_host.py start   项目                      建齐会话。有会话等开场答复时，代答之后再运行一次
  python -B roles/integration/session_host.py pending 项目                      等答复的请求，只列会话和 KEY，不含内容
  python -B roles/integration/session_host.py show    项目 会话 KEY              请求原文，逐字交给这个会话的子代理
  python -B roles/integration/session_host.py reply   项目 会话 KEY [答复文件] --by 作答者   作答者是子代理的标识，省略文件则读标准输入
  python -B roles/integration/session_host.py status  项目                      各会话现状，不含内容
  同一个作答者不能答两个会话（not_isolated），换下来的旧会话也算。作答者是自报的，只防误用。

先登记再送出：消息、请求、答复都先落盘。进程被杀后以同一编号重做，不会再问一次模型，已有的答复重新交出。
Workers.recover 只换一个会话，其余会话的目录不动。取消过的会话不再收发，迟到的答复拒收。
"""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from roles.integration import model_channel                  # noqa: E402
from roles.workers import ISOLATION, SessionHost             # noqa: E402

ENV, FILE = 'OCS_SESSION_HOST', 'session-host.json'
OPEN = 'open'
OPEN_HEAD = ('你是一局兵棋推演里的一个独立会话。最后一行的 JSON 里，session 是你的身份，packet 是发给你的资料。读完后只输出一个 JSON '
             '对象：{"ack": {"seal": 原样抄写 seal, "digest": 原样抄写 digest}}。')
ASK_HEAD = ('你是一局兵棋推演里的一个独立会话。最后一行的 JSON 里，session 是你的身份，packet 是你领取的资料，history 是你此前收到的消息和'
            '自己的答复，ask 是现在要你答复的消息。只依据这些内容作答，只输出一个 JSON 对象。')
DECISION_HEAD = '按 ask.body.reply_format 作答：decision 从 options 里选一个编号，其余各项原样抄写。'
CHILD_HEAD = '你是子任务会话：JSON 对象就是交回的成果，不得包含写入、指令、决定或回执。'


class HostError(ValueError):
    status = 'rejected'

    def __init__(self, code, why):
        ValueError.__init__(self, why)
        self.code = code


def _fail(code, why):
    raise HostError(code, why)


def _dump(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True)


def _hash(*parts):
    return hashlib.sha256(_dump(parts).encode('utf8')).hexdigest()


def parse(raw):
    """模型原文 → JSON 对象。允许外面套着代码块或说明文字；取不出对象时返回 None。"""
    raw = raw or ''
    a, b = raw.find('{'), raw.rfind('}')
    try:
        got = json.loads(raw[a:b + 1]) if 0 <= a < b else None
    except ValueError:
        return None
    return got if isinstance(got, dict) else None


# 配置 ---------------------------------------------------------------------
def load_config(project):
    path = os.environ.get(ENV) or Path(str(project)) / FILE
    given = {}
    if os.environ.get(ENV) or Path(str(path)).is_file():
        try:
            given = json.loads(Path(str(path)).read_text('utf-8-sig'))
        except (OSError, ValueError) as e:
            _fail('session_config', '会话宿主配置读不了：{}'.format(type(e).__name__))
    return check_config(given, project)


def check_config(given, project=None):
    """{isolation, channel, reason}。isolation 为 None 时 reason 写明缺什么。"""
    if not isinstance(given, dict) or set(given) - {'isolation', 'channel'}:
        _fail('session_config', '会话宿主配置只收 isolation、channel')
    level = given.get('isolation')
    if level is not None and level not in ISOLATION:
        _fail('session_config', 'isolation 取 ' + '、'.join(ISOLATION))
    channel = model_channel.load_config(project) if given.get('channel') is None else model_channel.check_config(given['channel'])
    reason = None
    if level is None and channel['mode'] == 'command' and channel['preset'] == 'claude':
        level = 'process'
    if level is None:
        reason = ('{}，本工程无法保证各会话互不相通。确能让每个会话由单独的上下文作答时，在 {} 里写 {{"isolation": "context"}}；'
                  '或改用 {{"channel": {{"mode": "command", "preset": "claude"}}}}'.format(
                      '模型由上层宿主代答' if channel['mode'] == 'mailbox' else '外部命令是自定义的', FILE))
    return dict(isolation=level, channel=channel, reason=reason)


# 一个会话的登记 ------------------------------------------------------------------
class Session(object):
    def __init__(self, folder):
        self.dir, self.path = Path(str(folder)), Path(str(folder)) / 'session.sqlite'
        self.handle = self.dir.name

    def exists(self):
        return self.path.is_file()

    def _db(self):
        db = sqlite3.connect(str(self.path), timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('create table if not exists meta(k text primary key, v text)')
        db.execute('create table if not exists messages(seq integer primary key autoincrement, id text unique, env text, digest text, '
                   'asks integer, reply text, taken integer default 0)')
        db.execute('create table if not exists answerers(name text primary key)')
        return db

    def do(self, sql, *args):
        with closing(self._db()) as db, db:
            return db.execute(sql, args).rowcount

    def rows(self, sql, *args):
        with closing(self._db()) as db:
            return db.execute(sql, args).fetchall()

    def get(self, k):
        got = self.rows('select v from meta where k=?', k)
        return json.loads(got[0]['v']) if got else None

    def put(self, k, v):
        self.do('insert or replace into meta(k,v) values(?,?)', k, _dump(v))

    def channel(self, config):
        return model_channel.Channel(self.dir / 'channel.sqlite', config)


# 宿主 ---------------------------------------------------------------------
class ChannelHost(SessionHost):
    """config：{isolation, channel}，省略时按 load_config 取。"""

    def __init__(self, project, config=None):
        self.project = Path(str(project)).resolve()
        self.root = self.project / 'roles' / 'sessions'
        self.config = load_config(self.project) if config is None else check_config(config, self.project)
        self.wait_s = self.config['channel']['wait_s']
        self._send = dict(self.config['channel'], wait_s=0, retries=0)      # 等候和重试都在 _wait 里做
        self._left, self._unsent = 0, False

    def capabilities(self):
        return dict(isolation=self.config['isolation'], kind='model-channel', mode=self.config['channel']['mode'],
                    reason=self.config['reason'])

    def _isolated(self):
        if self.config['isolation'] is None:
            _fail('no_isolation', self.config['reason'])

    def _session(self, handle):
        """现行会话：建成、没有取消。"""
        s = Session(self.root / str(handle))
        if s.handle != handle or not s.exists() or s.get('opened') is None:
            _fail('unknown_session', '没有这个会话')
        if s.get('cancelled'):
            _fail('session_closed', '会话已取消：' + s.get('cancelled')['reason'])
        return s

    def _poll(self, s, did, n, make):
        """看一次某个请求的答复：没登记过的先登记再送出，登记过的只取回，确实没有送达的再送。没有答复返回 None。"""
        ch, key = s.channel(self._send), model_channel.key_of(did, n)
        row, got = ch.row(key), None
        if row is not None and row['state'] == model_channel.UNSENT:
            if self._left <= 0:
                _fail('not_delivered', '外部命令没有送出请求：' + (row['note'] or ''))
            self._left -= 1
        try:
            got = ch.respond(make(), did, n) if row is None else ch.recall(did, n)
        except ConnectionError:
            pass                                          # 登记还在，状态是 unsent，下一轮再送
        self._unsent = self._unsent or ch.row(key)['state'] == model_channel.UNSENT
        return got

    def _wait(self, jobs, wait_s):
        """jobs 是无参函数，返回真值表示有了答复。等到任一有答复或到时。没有送达的重试 retries 次，仍不行抛 not_delivered。"""
        until, self._left = time.time() + wait_s, self.config['channel']['retries'] + 1
        while jobs:
            self._unsent = False
            if any([job() for job in jobs]) or time.time() >= until and not self._unsent:
                return
            time.sleep(.5 if self._unsent else .1)

    # 建会话 ----------------------------------------------------------------
    def create_clean(self, request):
        """建会话并等开场答复。同一 request_id 返回同一会话；答复没到抛 session_waiting，之后以同一 request_id 再调即续上。
        开场答复不能采用时抛 bad_ack，再调一次会另问一次。"""
        self._isolated()
        rid = request['request_id']
        s = Session(self.root / ('h-' + _hash('handle', rid)[:20]))
        s.dir.mkdir(parents=True, exist_ok=True)
        if s.get('cancelled'):
            _fail('session_closed', '这个会话已取消，须换新的 request_id')
        if s.get('opened'):
            return s.get('opened')
        asked = s.get(OPEN)
        if asked is None or asked['digest'] != request['digest'] or asked['bad']:
            s.put('request', dict(request, session_id='HS-' + _hash('session', rid)[:20]))
            asked = dict(n=asked['n'] + 1 if asked else 1, digest=request['digest'], bad=False)
            s.put(OPEN, asked)
        req, got = s.get('request'), []

        def job():
            r = self._poll(s, s.handle + ':' + OPEN, asked['n'], lambda: OPEN_HEAD + '\n' + _dump(dict(
                session=self._who(req), seal=req['seal'], digest=req['digest'], packet=req['packet'])))
            got.extend([r] if r else [])
            return r
        self._wait([job], self.wait_s)
        if not got:
            _fail('session_waiting', '{} 的新会话还没有答复开场，答复之后再建一次即续上，不会重发'.format(req['who']))
        ack = (parse(got[0]['raw']) or {}).get('ack')
        if not isinstance(ack, dict):
            s.put(OPEN, dict(asked, bad=True))
            _fail('bad_ack', '{} 的新会话的开场答复不能采用，再建一次会另问一次'.format(req['who']))
        s.put('opened', dict(session_id=req['session_id'], handle=s.handle, context='ctx-' + s.handle[2:],
                             ack=dict(seal=ack.get('seal'), digest=ack.get('digest'))))
        return s.get('opened')

    @staticmethod
    def _who(req):
        return {k: req.get(k) for k in ('session_id', 'who', 'kind', 'side', 'game_id', 'epoch')}

    # 收发 ------------------------------------------------------------------
    def send(self, handle, envelope):
        """登记一条消息，要求答复的随即送给模型，不等答复。同一编号再送一次不重复登记、不重问；已有答复的重新交给 receive。"""
        self._isolated()
        s = self._session(handle)
        req, env = s.get('request'), json.loads(_dump(envelope))
        if env.get('session_id') != req['session_id'] or env.get('epoch') != req['epoch']:
            _fail('stale_session', '信封上的会话或代次与这个会话不符')
        body = env.get('body')
        asks = env.get('kind') in ('packet', 'message') or isinstance(body, dict) and body.get('reply_required') is True
        s.do('insert or ignore into messages(id,env,digest,asks) values(?,?,?,?)', env['id'], _dump(env), _hash(body), int(asks))
        row, = s.rows('select * from messages where id=?', env['id'])
        if row['digest'] != _hash(body):
            _fail('message_conflict', '消息编号 {} 已用于另一份内容，没有送出'.format(env['id']))
        if row['reply'] is not None:
            s.do('update messages set taken=0 where id=?', env['id'])
        elif row['asks']:
            self._wait([lambda: self._fetch(s, row)], 0)
        return dict(delivery_id='{}-{}'.format(handle, row['seq']))

    def _text(self, s, row):
        req, env = s.get('request'), json.loads(row['env'])
        history = []
        for r in s.rows('select * from messages where seq<? order by seq', row['seq']):
            e, reply = json.loads(r['env']), json.loads(r['reply'] or '{}').get('body')
            history.append(dict(dict(id=e['id'], at=e.get('at'), body=self._body(e)), **(dict(reply=reply) if reply else {})))
        head = ASK_HEAD + (CHILD_HEAD if req['kind'] == 'child' else DECISION_HEAD)
        return head + '\n' + _dump(dict(session=self._who(req), packet=req['packet'], history=history,
                                        ask=dict(id=env['id'], body=self._body(env))))

    @staticmethod
    def _body(env):
        """模型输入另带一份编码成一行的 text，与其余字段重复，不再发一遍。"""
        body = env.get('body')
        if isinstance(body, dict) and str(body.get('schema')).startswith('ocs.play.model_input/'):
            return {k: v for k, v in body.items() if k != 'text'}
        return body

    def _fetch(self, s, row):
        got = self._poll(s, '{}:{}'.format(s.handle, row['id']), 1, lambda: self._text(s, row))
        if got:
            s.do('update messages set reply=? where id=? and reply is null', _dump(dict(body=parse(got['raw']), raw=got['raw'])), row['id'])
        return got

    def receive(self, handle):
        """还没有取走的答复，有在途的请求时等到第一份答复或 wait_s。每份只交一次，要再取就以同一编号再 send。
        子任务的答复就是成果本身；其他会话的为 {reply_to, session_id, body, raw}，body 为 None 表示答复不是 JSON 对象。"""
        s = self._session(handle)
        new = 'select * from messages where reply is not null and taken=0 order by seq'
        if not s.rows(new):
            wait = s.rows('select * from messages where asks=1 and reply is null order by seq')
            self._wait([lambda row=row: self._fetch(s, row) for row in wait], self.wait_s)
        req, out = s.get('request'), []
        for row in s.rows(new):
            reply = json.loads(row['reply'])
            unusable = req['kind'] == 'child' and reply['body'] is None
            if unusable and out:
                break                                     # 先交出前面的成果，下次再报
            if not s.do('update messages set taken=1 where id=? and taken=0', row['id']):
                continue                                  # 别的进程已取走
            if unusable:
                _fail('bad_reply', '子任务对消息 {} 的答复不是 JSON 对象，没有成果'.format(row['id']))
            out.append(reply['body'] if req['kind'] == 'child' else
                       dict(reply_to=row['id'], session_id=req['session_id'], body=reply['body'], raw=reply['raw']))
        return out

    def status(self, handle):
        try:
            s = self._session(handle)
        except HostError as e:
            return dict(alive=False, known=e.code == 'session_closed')
        return dict(alive=True, known=True, context=s.get('opened')['context'])

    def cancel(self, handle, reason):
        s = Session(self.root / str(handle))
        if not s.exists():
            return dict(cancelled=False)
        if not s.get('cancelled'):
            s.put('cancelled', dict(reason=str(reason), at=time.time()))
        return dict(cancelled=True)

    def channel(self, handle):
        """这个会话的模型通道，给该席完整循环的 SeatHost(respond=, recover=) 用，请求与答复和会话放在同一个目录。"""
        return self._session(handle).channel(self.config['channel'])

    # 上层代答 ----------------------------------------------------------------
    def sessions(self):
        return [s for s in (Session(d) for d in (sorted(self.root.iterdir()) if self.root.is_dir() else [])) if s.exists() and s.get('request')]

    def _by_id(self, session_id):
        for s in self.sessions():
            if s.get('request')['session_id'] == session_id:
                return s
        _fail('unknown_session', '没有这个会话')

    def _pending(self, s):
        if s.get('cancelled'):
            return []
        now = s.get(OPEN)['n'] if not s.get('opened') else None
        return [r for r in s.channel(self._send).pending() if r['id'] != s.handle + ':' + OPEN or r['n'] == now]

    def pending(self):
        return [dict(session=s.get('request')['session_id'], who=s.get('request')['who'],
                     **{k: r[k] for k in ('key', 'n', 'chars', 'waited_s')}) for s in self.sessions() for r in self._pending(s)]

    def show(self, session_id, key):
        s = self._by_id(session_id)
        return s.channel(self._send).show(key)

    def reply(self, session_id, key, raw, by):
        """交回某个会话的模型原文。by 是作答的上下文，答过别的会话的拒收。"""
        self._isolated()
        s = self._by_id(session_id)
        if s.get('cancelled'):
            _fail('session_closed', '会话已取消，答复作废')
        if not isinstance(by, str) or not by.strip():
            _fail('not_isolated', '须写明由哪个上下文作答')
        ch = s.channel(self._send)
        if ch.row(key) is None:
            _fail('unknown_call', '这个会话没有这条请求：' + str(key))
        if any(o.rows('select 1 from answerers where name=?', by) for o in self.sessions() if o.handle != s.handle):
            _fail('not_isolated', '{} 答过本局的另一个会话，不能再答这个'.format(by))
        s.do('insert or ignore into answerers(name) values(?)', by)
        return ch.reply(key, raw)

    def overview(self):
        return [dict(self._who(s.get('request')), state='cancelled' if s.get('cancelled') else 'ready' if s.get('opened') else 'opening',
                     messages=s.rows('select count(*) n from messages')[0]['n'], pending=len(self._pending(s))) for s in self.sessions()]


# 命令行缺省 -------------------------------------------------------------------
def gap(project):
    """缺省宿主现在能不能用：能用返回 None，不能用返回原因。只读。"""
    try:
        return ChannelHost(project).config['reason']
    except ValueError as e:
        return str(e)


class Adapter(object):
    """roles/cli.py switch、resume 的缺省宿主。没有把待决交给用户的通道，遇到时迁移停在 no_deliver。"""
    source = 'model-channel'
    deliver = recover_fn = None

    def __init__(self, project):
        self.session_host = ChannelHost(project)


def open_host(project):
    return Adapter(project)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd')
    sub.required = True
    for name in ('start', 'pending', 'show', 'reply', 'status'):
        c = sub.add_parser(name)
        c.add_argument('project')
        if name in ('show', 'reply'):
            c.add_argument('session')
            c.add_argument('key')
        if name == 'reply':
            c.add_argument('file', nargs='?', default='-')
            c.add_argument('--by', required=True, help='作答的子代理标识')
    a = p.parse_args(argv)
    host = ChannelHost(a.project)
    if a.cmd == 'start':
        from roles.workers import Workers
        got = Workers(a.project, host).start()
        return {k: got[k] for k in ('ready', 'created', 'kept', 'recovered', 'failed', 'unverified', 'blocked')}
    if a.cmd == 'show':
        return host.show(a.session, a.key)
    if a.cmd == 'reply':
        raw = sys.stdin.buffer.read() if a.file == '-' else Path(a.file).read_bytes()
        return host.reply(a.session, a.key, raw.decode('utf-8-sig'), a.by)
    return host.pending() if a.cmd == 'pending' else host.overview()


if __name__ == '__main__':
    try:
        out = main()
    except (ValueError, OSError) as e:
        sys.stderr.buffer.write((json.dumps(dict(error=str(e), code=getattr(e, 'code', None) or type(e).__name__), ensure_ascii=False) + '\n')
                                .encode('utf8'))
        sys.exit(2)
    sys.stdout.buffer.write((out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, indent=1) + '\n').encode('utf8'))
    sys.exit(1 if isinstance(out, dict) and out.get('ready') is False else 0)
