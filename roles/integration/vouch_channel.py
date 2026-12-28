"""真人确认通道：宿主的 vouch。人工定论须由主会话里的真人当场确认，模型输出和命令行参数都不能顶替。Python 3.6+。

  human = VouchChannel(project, caller)
  host 是带 vouch=human、token=human.token 打开的 ScopedHost
  human.attach(host)                     必须接。没接的宿主不知道确认的是哪一件事，一律不放行

一次确认要两样东西：为这件事现出的一次性确认码，和只有用户知道的口令。
  确认码  绑定请求编号、待办、结论、依据、回执。只能用一次，有时限，输错三次作废。换一件事、换一个请求、
          换一条依据都是另一个确认码
  口令    席位登记过玩家口令（session.json seats[席位].auth.player，存 SHA-256）时用它；没有登记时用 setup 设的确认口令。
          两者都没有即拒绝，并说明怎样配置

命令行：用户在自己的终端里运行原来的命令（如 roles/cli.py request-verdict），屏幕上列出要确认的内容，照着输入确认码和口令。标准输入
不是真正的控制台时（模型的命令工具、管道、重定向）一律拒绝。--token 不算确认。
  python -B roles/integration/vouch_channel.py setup   项目 --session 会话        设置或更换确认口令，同样只能在控制台里用
  python -B roles/integration/vouch_channel.py history 项目 --session 会话        确认记录
进程内（图形界面）：第一次提交被拒后，pending() 列出待确认的，show(编号) 给出内容和确认码，显示给用户，把用户输入交给
  confirm(编号, 确认码, 口令)，再原样提交一次。确认只在这个进程里有效，改登记文件没有用。

单次授权、指定和撤销子任务不经这里：它们与长期执行权一样，凭用户原话和玩家口令（roles.authorization.check_user）。

挡不住的：能以用户身份在本机任意运行代码的程序可以改本工程，也能截取键盘。口令不要写进文件，不要告诉模型。
"""
import argparse
import getpass
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from roles.integration.model_channel import seat_file        # noqa: E402
from roles.state import RoleError                            # noqa: E402

TTL_S, TRIES, ROUNDS = 300, 3, 200000
LOCK_S, LOCK_TRIES = 600, 10                                 # 一段时间内口令、确认码累计输错多少次就先锁住
CODE = 'user_unconfirmed'
SETUP = '还没有可用来确认的口令。由用户在自己的终端运行 python -B roles/integration/vouch_channel.py setup 项目目录 --session 会话标识，' \
        '或建局时在 session.json 登记玩家口令 seats[席位].auth.player'


def _dump(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True)


def _sha(text):
    return hashlib.sha256(text.encode('utf8')).hexdigest()


def _stretch(word, salt):
    return hashlib.pbkdf2_hmac('sha256', word.encode('utf8'), bytes.fromhex(salt), ROUNDS).hex()


# 控制台 -------------------------------------------------------------------
def console():
    """标准输入是真正的控制台时返回 True。NUL、管道、文件都不算（Windows 的 isatty 对 NUL 也答真）。"""
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
        if os.name != 'nt':
            os.close(os.open('/dev/tty', os.O_RDWR))
            return True
        import ctypes
        import msvcrt
        from ctypes import wintypes
        mode = wintypes.DWORD()
        return bool(ctypes.windll.kernel32.GetConsoleMode(wintypes.HANDLE(msvcrt.get_osfhandle(sys.stdin.fileno())), ctypes.byref(mode)))
    except (OSError, ValueError, AttributeError):
        return False


def _screen(text):
    """直接写到控制台，不经标准输出。"""
    with open('CONOUT$' if os.name == 'nt' else '/dev/tty', 'w', encoding=None if os.name == 'nt' else 'utf8', errors='replace') as f:
        f.write(text)


def terminal(shown):
    """在控制台里显示要确认的内容，返回 (确认码, 口令)。"""
    _screen('\n要确认的内容\n{}\n确认码 {}（{} 秒内有效，只能用一次）\n'.format(shown['text'], shown['code'], TTL_S))
    _screen('照着输入确认码，直接回车为放弃：')
    code = sys.stdin.readline().strip()
    return (code, getpass.getpass('口令（不显示）：')) if code else (None, None)


# 通道 ---------------------------------------------------------------------
class VouchChannel(object):
    """ask 是取用户输入的函数，形式同 terminal。省略时：在控制台里用 terminal，否则等 confirm()。"""

    def __init__(self, project, caller, ask=None, clock=time.time):
        self.project, self.caller, self.ask, self.clock = project, caller, ask, clock
        self.path = seat_file(project, caller, 'vouch.sqlite')
        self._scope = self._host = None
        self._open, self._sure = {}, {}                      # 编号 → 确认码、已确认的内容指纹。只在内存里
        self._word = None                                    # (口令, 到期)

    def _db(self):
        db = sqlite3.connect(str(self.path), timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('create table if not exists asked(id text primary key, scope text, digest text, code text, state text, tries integer '
                   'default 0, made real, settled real)')
        db.execute('create table if not exists secret(id integer primary key check(id=1), salt text, hash text, made real)')
        return db

    def _do(self, sql, *args):
        with closing(self._db()) as db, db:
            return db.execute(sql, args).rowcount

    def _row(self, sql, *args):
        with closing(self._db()) as db:
            return db.execute(sql, args).fetchone()

    # 接到宿主上 ------------------------------------------------------------
    def attach(self, host):
        """让宿主的人工定论在取确认时带上“确认的是哪一件事”。只包这一个入口。返回原宿主。"""
        self._host = host
        verdict = host.supply_verdict

        def supply_verdict(request_id, conclusion, source, basis=(), receipt=None, by='player'):
            def scope():
                now = host._waiting(request_id, 'verdict')[1]          # 没有在等定论的请求，不去打扰用户
                return dict(action='人工定论', request_id=request_id, call_id=now['pending']['call_id'], conclusion=conclusion,
                            basis=json.loads(_dump(list(basis) if isinstance(basis, (list, tuple)) else basis)),
                            receipt=None if receipt is None else _sha(_dump(receipt)), by=by,
                            effect=_sha(_dump(now['pending']['command']['data']))[:16])
            return self._about(scope, verdict, request_id, conclusion, source, basis, receipt, by)

        host.supply_verdict = supply_verdict
        return host

    def _about(self, scope, fn, *args):
        self._scope = scope
        try:
            return fn(*args)
        finally:
            self._scope = None

    # 口令 ------------------------------------------------------------------
    def _registered(self):
        from roles import state
        ws, _ = state.session_modules()
        seat = (ws.load(Path(str(self.project))).get('seats') or {}).get(self.caller['side']) or {}
        return (seat.get('auth') or {}).get('player')

    def configured(self):
        """player 席位玩家口令；passphrase 本通道的确认口令；None 没有配置。"""
        return 'player' if self._registered() else 'passphrase' if self._row('select 1 from secret') else None

    def _right(self, word):
        if not isinstance(word, str) or not word:
            return False
        want = self._registered()
        if want:
            return hmac.compare_digest(_sha(word), want)
        row = self._row('select * from secret')
        return bool(row) and hmac.compare_digest(_stretch(word, row['salt']), row['hash'])

    def token(self):
        """交给宿主的 token：用户刚在本进程里输入过的口令。没有时在控制台当场问，问不到返回 None。"""
        if self._word and self.clock() < self._word[1]:
            return self._word[0]
        self._word = None
        return getpass.getpass('玩家口令（不显示）：') if self.ask is None and console() else None

    def _locked(self):
        n = self._row('select coalesce(sum(tries),0) n from asked where made>?', self.clock() - LOCK_S)['n']
        return n >= LOCK_TRIES

    # 确认 ------------------------------------------------------------------
    def __call__(self, source):
        """宿主的 vouch。放行时把那次确认用掉；其余情况抛 RoleError 说明怎么办。"""
        if self._scope is None:
            raise RoleError('真人确认通道没有接到宿主上（attach），不知道要确认的是哪一件事，不放行', CODE)
        scope = dict(self._scope(), source=source)
        if self.configured() is None:
            raise RoleError(SETUP, 'vouch_unconfigured')
        digest = _sha(_dump(scope))
        if self._take(digest):
            return True
        ask = self.ask or (terminal if console() else None)
        cid = self._issue(scope, digest)
        if ask is not None:
            code, word = ask(self.show(cid))
            if code is None:
                self._do("update asked set state='declined', settled=? where id=? and state='open'", self.clock(), cid)
                raise RoleError('用户没有确认', CODE)
            self.confirm(cid, code, word)
            if self._take(digest):
                return True
        raise RoleError('还没有真人确认（编号 {}）。由用户在自己的终端里运行同一条命令，或在界面里确认后再提交一次。命令行参数、管道和'
                        '模型转述都不算'.format(cid), CODE)

    def _issue(self, scope, digest):
        now = self.clock()
        for cid in [k for k, v in self._open.items() if v['digest'] == digest]:       # 同一件事只留最新的确认码
            del self._open[cid]
            self._do("update asked set state='replaced', settled=? where id=? and state='open'", now, cid)
        cid, code = 'C-' + secrets.token_hex(6), '{:06d}'.format(secrets.randbelow(10 ** 6))
        self._do('insert into asked(id,scope,digest,code,state,made) values(?,?,?,?,?,?)', cid, _dump(scope), digest,
                 _sha(cid + code), 'open', now)
        self._open[cid] = dict(digest=digest, code=code, scope=scope)
        return cid

    def pending(self):
        return [dict(id=k, action=v['scope']['action'], request_id=v['scope']['request_id']) for k, v in self._open.items()]

    def show(self, cid):
        """给用户看的内容和确认码。只显示给用户，不要写进日志或交给模型。"""
        got = self._open.get(cid)
        if got is None:
            raise RoleError('没有这个待确认的编号：它属于别的进程，或已经用掉、作废', CODE)
        names = dict(action='事项', request_id='请求', conclusion='结论', basis='依据', by='由谁', receipt='回执指纹', effect='原提交指纹')
        said = dict(landed='landed（已生效）', not_landed='not_landed（没有生效）', formal='formal（无法判断）')
        text = '\n'.join('  {}：{}'.format(names[k], said.get(v, v) if isinstance(v, str) else _dump(v)) for k, v in
                         ((k, got['scope'].get(k)) for k in names) if v is not None)
        return dict(id=cid, code=got['code'], text=text, scope=json.loads(_dump(got['scope'])))

    def confirm(self, cid, code, word):
        """用户输入的确认码和口令。对了记下，待原样提交时用掉；错了计一次。"""
        got, now = self._open.get(cid), self.clock()
        row = self._row('select * from asked where id=?', cid)
        if got is None or row is None or row['state'] != 'open':
            raise RoleError('没有这个待确认的编号：它属于别的进程，或已经用掉、作废', CODE)
        if now > row['made'] + TTL_S:
            self._drop(cid, 'expired')
            raise RoleError('确认码过期，再提交一次会给出新的', CODE)
        if self._locked():
            raise RoleError('输错次数过多，{} 秒后再试'.format(LOCK_S), CODE)
        if not (isinstance(code, str) and hmac.compare_digest(_sha(cid + code), row['code']) and self._right(word)):
            self._do('update asked set tries=tries+1 where id=?', cid)
            if row['tries'] + 1 >= TRIES:
                self._drop(cid, 'refused')
            raise RoleError('确认码或口令不对', CODE)
        self._do("update asked set state='confirmed', settled=? where id=? and state='open'", now, cid)
        self._sure[cid] = got['digest']
        self._word = word, now + TTL_S
        del self._open[cid]
        return dict(id=cid, state='confirmed')

    def _drop(self, cid, state):
        self._open.pop(cid, None)
        self._do('update asked set state=?, settled=? where id=?', state, self.clock(), cid)

    def _take(self, digest):
        """用掉一次本进程里得到的确认。登记和内存都认、仍在时限内才算。"""
        for cid in [k for k, v in self._sure.items() if v == digest]:
            del self._sure[cid]
            if self._do("update asked set state='used', settled=? where id=? and digest=? and state='confirmed' and made>?", self.clock(),
                        cid, digest, self.clock() - TTL_S) == 1:
                return True
        return False

    def setup(self, word, old=None):
        """设置确认口令。由界面在用户当面输入后调用。已有口令时须先给对旧的。"""
        if self._registered():
            raise RoleError('本席已登记玩家口令，确认时就用它，不另设', 'player_token')
        if self.configured() and not self._right(old):
            raise RoleError('原口令不对，没有更换', CODE)
        if not isinstance(word, str) or len(word) < 8:
            raise RoleError('口令至少 8 个字符', 'bad_passphrase')
        salt = secrets.token_hex(16)
        self._do('insert or replace into secret(id,salt,hash,made) values(1,?,?,?)', salt, _stretch(word, salt), self.clock())
        return dict(configured='passphrase')

    def history(self):
        """确认记录：何时、确认了哪个请求的哪个结论、结果。不含确认码和口令。"""
        with closing(self._db()) as db:
            return [dict({k: r[k] for k in ('id', 'state', 'tries', 'made', 'settled')}, scope=json.loads(r['scope']))
                    for r in db.execute('select * from asked order by made')]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd')
    sub.required = True
    for name in ('setup', 'history'):
        c = sub.add_parser(name)
        c.add_argument('project')
        c.add_argument('--session', required=True)
    a = p.parse_args(argv)
    from roles import access
    ch = VouchChannel(a.project, access.issue(a.project, a.session))
    if a.cmd == 'history':
        return ch.history()
    if not console():
        raise RoleError('只能由用户在自己的终端里设置口令', CODE)
    old = getpass.getpass('原口令（不显示）：') if ch.configured() == 'passphrase' else None
    word = getpass.getpass('新口令，至少 8 个字符（不显示）：')
    if word != getpass.getpass('再输一次：'):
        raise RoleError('两次输入不同，没有设置', 'bad_passphrase')
    return ch.setup(word, old)


if __name__ == '__main__':
    try:
        out = main()
    except (ValueError, OSError) as e:
        sys.stderr.buffer.write((json.dumps(dict(error=str(e), code=getattr(e, 'code', type(e).__name__)), ensure_ascii=False) + '\n').encode('utf8'))
        sys.exit(2)
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=1) + '\n').encode('utf8'))
