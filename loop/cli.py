"""OCS 主循环调度器与决策账的命令行入口。Python 3.6+。输出 UTF-8 JSON，失败写 stderr 并返回 2。
局部调用用 scoped-* 四个子命令，输出和退出码另有约定，见各自的 --help。"""
import argparse
import contextlib
import importlib
import importlib.util
import json
import sqlite3
import subprocess
import sys
import traceback
from pathlib import Path

import scheduler
import wire
from ledger import digest, need


def read(path):
    return json.loads(Path(path).read_text('utf-8-sig'))


def receipt(folder):
    """把 vassal/turn.py 已发布批次转成调度器回执。其他执行器按同一格式自行给出。"""
    folder = Path(folder)
    cp = read(folder / 'checkpoint.json')
    req = read(folder / 'request.json')['request']
    v = cp.get('verification', {})
    ok = v.get('status') == 'MATCH' and v.get('states', 0) > 0 and \
        v.get('steps') == len(req['actions']) and set(cp.get('events', {})) >= {a['event'] for a in req['actions']}
    out = dict(status='confirmed' if ok else 'unclear', start=req['sha256'], snapshot=cp['vsav'],
               pending=cp.get('pending'), events=[a['event'] for a in req['actions']],
               batch_sha=digest(req['actions']), native_sop=cp.get('phase'), source=str(folder.resolve()))
    if not ok:
        out['why'] = '批次未通过回放比对，或步数、事件与请求不符'
    if cp.get('first'):
        out['first'] = cp['first']
    if ok:
        root=str(Path(__file__).resolve().parents[1])
        if root not in sys.path:
            sys.path.append(root)
        from tools.contracts import receipt_check
        receipt_check(folder,out)
    return out


# 局部调用 ---------------------------------------------------------------
# 只解析参数并转交 scoped_runtime 的四个入口。身份、读点、授权和额度都由宿主对象核，命令行没有任何授权参数：
# 请求 JSON 里只能写 grant_id，是否有效由宿主的授权账决定，多写的自报字段按格式错误拒绝。
SCOPED = ('scoped-start', 'scoped-resume', 'scoped-status', 'scoped-cancel')
# Result.status → 退出码，四个子命令相同。scoped-status 读到进度即为 0，请求本身的状态在输出里
EXITS = dict(completed=0, waiting=10, held=11, limit=12, stale=13, rejected=14, unclear=15, cancelled=16)
BAD_INPUT, NOT_IMPLEMENTED, HOST_FAILED = 2, 20, 21
SCOPED_HELP = """
标准输出只有一份 JSON：
  start、resume、cancel   Result，退出原因在 status 和 reason
  status                  {request_id, rev, usage, pending, result}，只读，不推进请求
  没有得到以上内容        {"error": {"code", "path", "status"}}，说明文字和宿主输出在 stderr

退出码
  0 completed，或 status 查询成功   10 waiting   11 held   12 limit   13 stale   14 rejected   15 unclear   16 cancelled
  2 参数、JSON 或宿主工厂的写法不合格，没有生成任务   20 该入口尚未实现
  21 宿主中途出错。已登记的外部调用可能已经发出，先用 scoped-status 查看，再次 scoped-start 只查原调用，不会重发

--host 模块:函数 指定可信宿主工厂，调用方式为 函数(项目目录)，返回 scoped_runtime 所需的宿主对象。
模块文件须在本工程目录内。工厂拿不到请求内容，身份和授权只能来自宿主自己的登记。
省略时用正式适配器 roles.integration.scoped_adapter:open_host，它只打开已由角色入口选定角色的对局，其余仍须写明。
"""


class InputError(ValueError):
    def __init__(self, code, why, path=''):
        ValueError.__init__(self, why)
        self.code, self.path = code, path


def scoped_input(path):
    try:
        raw = sys.stdin.buffer.read() if path == '-' else Path(path).read_bytes()
        return json.loads(raw.decode('utf-8-sig'))
    except OSError as e:
        raise InputError('input_unreadable', str(e), 'input')
    except ValueError as e:                         # JSON 和编码错误
        raise InputError('bad_json', str(e), 'input')


def host_factory(name):
    """取得宿主工厂。逐级核对模块位置，核过才导入，工程目录以外的代码不会被执行。"""
    if not name:
        raise InputError('host_missing', '须用 --host 模块:函数 指定可信宿主：缺省的 {} 加载不到，或打不开这个目录'.format(DEFAULT_HOST), '--host')
    module, _, attr = name.partition(':')
    parts = module.split('.')
    if not all(x.isidentifier() for x in parts + [attr]):
        raise InputError('bad_host', '写法为 模块:函数', '--host')
    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.append(str(root))
    for n in range(1, len(parts) + 1):
        try:
            spec = importlib.util.find_spec('.'.join(parts[:n]))
        except (ImportError, ValueError):
            spec = None
        if spec is None:
            raise InputError('bad_host', '找不到模块 ' + '.'.join(parts[:n]), '--host')
        places = [spec.origin] if spec.has_location else list(spec.submodule_search_locations or [])
        if not places or any(root not in Path(x).resolve().parents for x in places):
            raise InputError('host_untrusted', '宿主模块不在工程目录内', '--host')
        loaded = importlib.import_module(spec.name)
    fn = getattr(loaded, attr, None)
    if not callable(fn):
        raise InputError('bad_host', '模块里没有这个函数 ' + attr, '--host')
    return fn


DEFAULT_HOST = 'roles.integration.scoped_adapter:open_host'          # 只记名字，用到时才加载，本目录不依赖 roles


def default_host(project):
    """没给 --host 时用正式适配器。它加载不到，或这个目录不是角色入口建的对局，都照旧报 host_missing。"""
    try:
        factory = host_factory(DEFAULT_HOST)
    except (InputError, ImportError) as e:
        scoped_log(e)
        host_factory(None)
    try:
        return factory(project)
    except ValueError as e:
        if getattr(e, 'code', None) != 'no_play':
            raise
        scoped_log(e)
        host_factory(None)


def scoped_host(a):
    factory = host_factory(a.host) if a.host else default_host
    if not a.project.is_dir():
        raise InputError('project_missing', '找不到项目目录', 'project')
    host = factory(a.project)
    if not all(callable(getattr(host, k, None)) for k in ('scoped_source', 'guard')):
        raise InputError('bad_host', '工厂没有返回带 scoped_source 和 guard 的宿主对象', '--host')
    return host


def scoped(a):
    """执行一个 scoped-* 子命令，返回 (退出码, 要输出的 JSON)。期间写到标准输出的内容改到 stderr。"""
    from scoped_protocol import ScopedNotImplemented
    from scoped_view import ScopedError
    import scoped_runtime
    # 与 scoped_runtime 的 Result.reason 相同，只对外给错误码和字段，说明文字可能含本机路径
    error = lambda code, name, path, status, **more: (code, dict(error=dict(more, code=name, path=path, status=status)))
    try:
        with contextlib.redirect_stdout(sys.stderr):
            body = scoped_input(a.input) if a.cmd in ('scoped-start', 'scoped-resume') else None
            try:
                host = scoped_host(a)
            except (ValueError, PermissionError) as e:
                if isinstance(e, InputError):
                    raise
                scoped_log(e)
                return error(EXITS['rejected'], 'host_refused', 'project', 'rejected')
            if a.cmd == 'scoped-status':
                return 0, scoped_runtime.status_scoped(host, a.request_id)
            if a.cmd == 'scoped-start':
                out = scoped_runtime.start_scoped(host, body)
            elif a.cmd == 'scoped-resume':
                out = scoped_runtime.resume_scoped(host, body)
            else:
                out = scoped_runtime.cancel_scoped(host, a.request_id, a.expected_rev, a.reason)
            return EXITS[out['status']], out
    except InputError as e:
        scoped_log(e)
        return error(BAD_INPUT, e.code, e.path, 'rejected')
    except ScopedError as e:
        scoped_log(e)
        status = 'held' if e.code == 'store_busy' else e.status
        return error(BAD_INPUT if e.code in ('bad_format', 'bad_resume') else EXITS[status], e.code, e.path, status)
    except ScopedNotImplemented as e:
        scoped_log(e)
        return error(NOT_IMPLEMENTED, e.code, '', 'held', entry=e.name, owner=e.owner)
    except Exception as e:                          # 宿主或外部世界的错误，类型不可预知。全文留在 stderr
        scoped_log(traceback.format_exc())
        return error(HOST_FAILED, 'host_failed', '', 'held', type=type(e).__name__)


def scoped_log(what):
    sys.stderr.buffer.write((str(what).rstrip() + '\n').encode('utf8', 'replace'))


def scoped_args(sub):
    def command(name, text, *extra):
        c = sub.add_parser(name, help=text, description=text, epilog=SCOPED_HELP,
                           formatter_class=argparse.RawDescriptionHelpFormatter)
        c.add_argument('project', type=Path, help='交给宿主工厂的项目目录')
        for x, note in extra:
            c.add_argument(x, help=note)
        c.add_argument('--host', help='可信宿主工厂，写作 模块:函数，缺省 ' + DEFAULT_HOST)
        return c
    command('scoped-start', '发起或重用一个局部请求，驱动到完成或交还点', ('input', 'Spec JSON 文件，- 为标准输入'))
    command('scoped-resume', '用户答复（裁决、补证、玩家计划、正式效果的人工定论）或外部回报到达后续接原请求', ('input', 'Resume JSON 文件，- 为标准输入'))
    command('scoped-status', '只读查询一个局部请求', ('request_id', '请求编号'))
    c = command('scoped-cancel', '取消一个局部请求', ('request_id', '请求编号'))
    c.add_argument('--expected-rev', type=int, required=True, help='取消者所见的 rev，不符即拒绝')
    c.add_argument('--reason', required=True)


def args():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd')

    def command(name, *extra):
        c = sub.add_parser(name)
        c.add_argument('db', type=Path)
        for x in extra:
            c.add_argument(x, type=Path)
        return c
    command('init', 'config').add_argument('--startup', type=Path, help='已完成启动阶段的项目目录')
    command('next')
    command('report', 'result')
    command('status')
    command('cache')
    command('journal').add_argument('--last', type=int, default=20)
    command('ledger').add_argument('--key')
    command('ask', 'question')
    command('record', 'attempt')
    command('inherit').add_argument('names', nargs=5, metavar=('GAME', 'SIDE', 'BRANCH', 'OLD', 'NEW'))
    c = command('link')
    c.add_argument('--config', type=Path, help='其余调度器配置，字段见 README')
    c.add_argument('--memory', type=Path, help='记忆库 SQLite')
    c.add_argument('--plan', type=Path, help='方向台导出的方案 JSON')
    c.add_argument('--turn', type=int)
    c.add_argument('--work', type=Path, help='备料目录，默认与对局文件同名的 .work')
    c.add_argument('--trial', action='store_true', help='试算：不查记忆库的正式性，只出方案')
    c.add_argument('--no-native', action='store_true', help='模组回合轨不可靠或不存在时，不比对原生阶段')
    c.add_argument('--startup', type=Path, help='已完成启动阶段的项目目录')
    command('step')
    command('l3', 'reply')
    command('board', 'plan')
    command('executed', 'batch')
    c = sub.add_parser('receipt')
    c.add_argument('batch', type=Path)
    # 自动运行层，见 runtime.py。status 加 --runtime 时另附运行层状态
    sub.choices['status'].add_argument('--runtime', action='store_true', help='附带自动运行层的状态')

    def budget(c):
        for name in ('steps', 'tools'):
            c.add_argument('--' + name, type=int)
        c.add_argument('--seconds', type=float)
    c = command('start')
    c.add_argument('--config', type=Path, help='对局配置；其中的 runtime 字段是自动运行层的配置')
    c.add_argument('--memory', type=Path)
    c.add_argument('--plan', type=Path)
    c.add_argument('--turn', type=int)
    c.add_argument('--work', type=Path)
    c.add_argument('--trial', action='store_true', help='模拟运行：不调用会改动盘面的处理器')
    c.add_argument('--no-native', action='store_true')
    c.add_argument('--startup', type=Path, help='已完成启动阶段的项目目录')
    budget(command('run'))
    c = command('submit', 'reply')
    c.add_argument('--l3', action='store_true', help='reply 是方向台的 L3 答复文件')
    c.add_argument('--no-run', action='store_true', help='提交后不接着运行')
    budget(c)
    command('pause').add_argument('--reason')
    c = command('resume')
    c.add_argument('--run', action='store_true')
    c.add_argument('--reset-budget', action='store_true', help='清零累计用量')
    budget(c)
    scoped_args(sub)
    a = p.parse_args()
    if not a.cmd:
        p.error('请选择命令')
    return a


def with_startup(cfg, startup):
    cfg = dict(cfg or {})
    if startup:
        cfg['startup'] = str(startup)
    return cfg


def run(a):
    if a.cmd == 'receipt':
        return receipt(a.batch)
    if a.cmd in ('start', 'run', 'submit', 'pause', 'resume') or a.cmd == 'status' and a.runtime:
        import runtime
        return runtime.dispatch(a)
    if a.cmd in ('init', 'link'):
        need(not a.db.exists(), '文件已存在，换一个文件名')
    else:
        need(a.db.is_file(), '找不到对局文件')
    if a.cmd == 'link':
        return wire.link(a.db, with_startup(read(a.config) if a.config else None, a.startup), a.memory, a.plan, a.turn, a.work,
                         a.trial, not a.no_native)
    s = wire.open_(a.db)
    if a.cmd == 'step':
        return wire.step(s)
    if a.cmd == 'l3':
        return wire.submit_l3(s, a.reply)
    if a.cmd == 'board':
        return wire.use_board(s, a.plan)
    if a.cmd == 'executed':
        return wire.executed(s, a.batch)
    if a.cmd == 'init':
        return s.init(with_startup(read(a.config), a.startup))
    if a.cmd == 'next':
        return s.next()
    if a.cmd == 'report':
        return s.report(read(a.result))
    if a.cmd == 'status':
        return s.status()
    if a.cmd == 'cache':
        return scheduler.reuse.stats(s.db)
    if a.cmd == 'journal':
        return s.journal(a.last)
    if a.cmd == 'ledger':
        return s.ledger.history(key=a.key) if a.key else s.ledger.summary()
    if a.cmd == 'ask':
        return s.ledger.ask(**read(a.question))
    if a.cmd == 'record':
        return s.ledger.record(**read(a.attempt))
    if a.cmd == 'inherit':
        s.ledger.inherit(*a.names)
        return dict(inherited=a.names[4], root=a.names[3])


def emit(out):
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=2) + '\n').encode('utf8'))


if __name__ == '__main__':
    a = args()
    if a.cmd in SCOPED:
        code, out = scoped(a)
        emit(out)
        sys.exit(code)
    try:
        emit(run(a))
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError) as e:
        sys.stderr.buffer.write((json.dumps({'error': str(e)}, ensure_ascii=False) + '\n').encode('utf8'))
        sys.exit(2)
