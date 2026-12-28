"""Private VASSAL instance. The installed module and input snapshots are read only."""
import base64
import hashlib
import html
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile
import xml.etree.ElementTree as ET

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SCRIPTS = ROOT / 'ocs-vassal-turn' / 'scripts'
if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parents[1]))
import harness_imports  # noqa: E402,F401  裸名按固定归属表查找
segment = harness_imports.turn_script('segment')   # 不把 SCRIPTS 放进 sys.path：那里也有 ledger.py
require, ESC, BS = segment.require, segment.ESC, segment.BS

MODULE = json.loads((HERE / 'module.json').read_text('utf-8'))
MOD = ROOT.parents[1] / 'CaseBlue GBII v6.22.0.vmod'


class EngineError(ValueError):
    """编译已通过，原生执行、发布或回放阶段失败。批次内容没有被否定，可原样重做。"""


def number(text):
    """'3.8.4' -> (3, 8, 4)。读不出时为空元组。"""
    out = []
    for part in str(text or '').strip().split('.'):
        digits = ''.join(c for c in part if c.isdigit()) if part[:1].isdigit() else ''
        if not digits:
            break
        out.append(int(digits))
    return tuple(out)


def engine_version(engine):
    """引擎自报的版本，取自 lib/Vengine.jar 里的 git.properties。不看目录名。"""
    try:
        with zipfile.ZipFile(str(Path(engine) / 'lib' / 'Vengine.jar')) as z:
            for line in z.read('git.properties').decode('utf8', 'replace').splitlines():
                if line.startswith('git.version='):
                    return line.split('=', 1)[1].strip()
    except (OSError, KeyError, zipfile.BadZipFile):
        pass
    return None


def module_engine(mod):
    """模组或存档最后一次保存所用的 VASSAL 版本（moduledata 的 VassalVersion）。"""
    try:
        with zipfile.ZipFile(str(mod)) as z:
            return ET.fromstring(z.read('moduledata')).findtext('VassalVersion')
    except (OSError, KeyError, zipfile.BadZipFile, ET.ParseError):
        return None


def engines(roots=None):
    """本机可用的引擎，新版本在前。OCS_VASSAL 指定一个安装目录；OCS_VASSAL_PATH 给出
    若干查找目录（用系统路径分隔符隔开）；都没有时查项目上三级目录。"""
    if os.environ.get('OCS_VASSAL'):
        dirs = [Path(os.environ['OCS_VASSAL'])]
    else:
        if roots is None:
            roots = [Path(x) for x in os.environ.get('OCS_VASSAL_PATH', '').split(os.pathsep) if x] \
                or [ROOT.parents[2]]
        dirs = [d for r in roots if Path(r).is_dir() for d in sorted(Path(r).iterdir()) if d.is_dir()]
    found = []
    for d in dirs:
        v = engine_version(d)
        java = d / 'jre' / 'bin' / ('java.exe' if os.name == 'nt' else 'java')
        if v and number(v) and java.is_file():
            found.append(dict(path=d, version=v))
    return sorted(found, key=lambda e: number(e['version']), reverse=True)


def pick_engine(mod=None, roots=None):
    """选出不低于模组保存版本的最新引擎。引擎比模组旧时 VASSAL 会弹版本不符的对话框，所以不选。"""
    need = module_engine(mod) if mod else None
    have = engines(roots)
    ok = [e for e in have if number(e['version']) >= number(need)]
    require(ok, 'no VASSAL engine ' + ('>= ' + need + ' ' if need else '') + 'found; installed: ' +
            (', '.join(e['version'] for e in have) or 'none') + '. Set OCS_VASSAL to an install directory')
    return ok[0]


def check_engine(engine, mod):
    """启动前核对。返回引擎版本；引擎认不出或比模组旧时拒绝启动，不让 VASSAL 自己弹窗。"""
    v, need = engine_version(engine), module_engine(mod)
    require(v, 'not a VASSAL install (no lib/Vengine.jar with git.properties): ' + str(engine))
    require(number(v) >= number(need), 'VASSAL ' + v + ' is older than the module (saved with ' +
            str(need) + '); it would raise a version mismatch dialog. Use a newer engine')
    return v


try:
    ENGINE = pick_engine(MOD if MOD.is_file() else None)['path']
except ValueError:
    ENGINE = ROOT.parents[2] / 'VASSAL'   # 没找到。真正启动时由 check_engine 报清楚


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Slots(dict):
    """算子面板：{算子名: gpid}。text 另存每个算子的定义文本（与存档里一行的写法相同）。"""
    def __init__(self):
        super().__init__()
        self.text = {}


def catalog(mod):
    with zipfile.ZipFile(str(mod)) as z:
        meta = ET.fromstring(z.read('moduledata'))
        require(MODULE['name_contains'] in meta.findtext('name') and meta.findtext('version') == MODULE['version'],
                'expected module '+MODULE['name_contains']+' '+MODULE['version']+', see module.json')
        tree = ET.fromstring(z.read('buildFile.xml'))
    sop, slots = [], Slots()
    for e in tree.iter():
        if e.tag.endswith('.ListTurnLevel') and e.get('property') == MODULE['sop_property']:
            sop = e.get('list').split(',')
        if e.tag.endswith('.PieceSlot') and e.get('gpid'):
            slots[e.get('entryName')] = e.get('gpid')
            slots.text[e.get('entryName')] = e.text or ''
    require(len(sop) == MODULE['sop_nodes'], 'unexpected SoP')
    return sop, slots


def process(cmd, cwd, env=None, hidden=False):
    if hidden and os.name == 'nt' and os.environ.get('OCS_VASSAL_SHOW') != '1':
        code, log = offscreen(list(map(str, cmd)), cwd, env)
    else:
        p = subprocess.run(list(map(str, cmd)), cwd=str(cwd), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=240, env=env)
        code, log = p.returncode, p.stdout.decode('utf8', 'replace')
    seen = Path(cwd) / 'windows'
    if code and seen.is_file():
        log += '\nwindows opened by VASSAL: ' + seen.read_text('utf8', 'replace')[-600:]
    require(not code and 'Exception in thread' not in log, log[-2000:])


def offscreen(cmd, cwd, env=None, timeout=240):
    """在单独的、不显示的 Windows 桌面上运行。VASSAL 必须建窗口（不能 headless），
    它的窗口和对话框都留在那个桌面上，不出现在玩家屏幕上，也不抢焦点。
    对话框若等人点击，进程会卡到超时，由调用方按失败处理。OCS_VASSAL_SHOW=1 可改回普通方式以便排查。"""
    import ctypes
    from ctypes import wintypes as w

    class SI(ctypes.Structure):
        _fields_ = [('cb', w.DWORD), ('lpReserved', w.LPWSTR), ('lpDesktop', w.LPWSTR), ('lpTitle', w.LPWSTR),
                    ('dwX', w.DWORD), ('dwY', w.DWORD), ('dwXSize', w.DWORD), ('dwYSize', w.DWORD),
                    ('dwXCountChars', w.DWORD), ('dwYCountChars', w.DWORD), ('dwFillAttribute', w.DWORD),
                    ('dwFlags', w.DWORD), ('wShowWindow', w.WORD), ('cbReserved2', w.WORD),
                    ('lpReserved2', ctypes.c_void_p), ('hStdInput', w.HANDLE), ('hStdOutput', w.HANDLE),
                    ('hStdError', w.HANDLE)]

    class PI(ctypes.Structure):
        _fields_ = [('hProcess', w.HANDLE), ('hThread', w.HANDLE), ('dwProcessId', w.DWORD), ('dwThreadId', w.DWORD)]

    k, u = ctypes.WinDLL('kernel32', use_last_error=True), ctypes.WinDLL('user32', use_last_error=True)
    u.CreateDesktopW.restype = w.HANDLE
    u.CreateDesktopW.argtypes = [w.LPCWSTR, w.LPCWSTR, ctypes.c_void_p, w.DWORD, w.DWORD, ctypes.c_void_p]
    u.CloseDesktop.argtypes = [w.HANDLE]
    k.CreateProcessW.argtypes = [w.LPCWSTR, w.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, w.BOOL, w.DWORD,
                                 ctypes.c_void_p, w.LPCWSTR, ctypes.POINTER(SI), ctypes.POINTER(PI)]
    for f in (k.WaitForSingleObject, k.TerminateProcess, k.GetExitCodeProcess, k.CloseHandle):
        f.argtypes = None
    k.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    k.TerminateProcess.argtypes = [w.HANDLE, ctypes.c_uint]
    k.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
    k.CloseHandle.argtypes = [w.HANDLE]

    name = 'ocs-harness-%d-%s' % (os.getpid(), base64.b16encode(os.urandom(4)).decode())
    desk = u.CreateDesktopW(name, None, None, 0, 0x10000000, None)   # GENERIC_ALL
    require(desk, 'cannot create an off-screen desktop (error %d)' % ctypes.get_last_error())
    out = Path(cwd) / 'worker.log'
    try:
        import msvcrt
        with open(str(out), 'wb') as sink:
            h = msvcrt.get_osfhandle(sink.fileno())
            os.set_handle_inheritable(h, True)
            si = SI()
            si.cb, si.lpDesktop, si.dwFlags = ctypes.sizeof(SI), name, 0x100   # STARTF_USESTDHANDLES
            si.hStdOutput = si.hStdError = h
            pi = PI()
            block = None
            if env is not None:
                block = ctypes.create_unicode_buffer(''.join('%s=%s\0' % kv for kv in sorted(env.items())) + '\0')
            line = ctypes.create_unicode_buffer(subprocess.list2cmdline(cmd))
            ok = k.CreateProcessW(None, line, None, None, True, 0x08000400,   # NO_WINDOW | UNICODE_ENVIRONMENT
                                  block, str(cwd), ctypes.byref(si), ctypes.byref(pi))
            require(ok, 'cannot start VASSAL worker (error %d)' % ctypes.get_last_error())
            try:
                late = k.WaitForSingleObject(pi.hProcess, timeout * 1000) != 0
                if late:
                    k.TerminateProcess(pi.hProcess, 1)
                    k.WaitForSingleObject(pi.hProcess, 5000)
                code = w.DWORD()
                k.GetExitCodeProcess(pi.hProcess, ctypes.byref(code))
            finally:
                k.CloseHandle(pi.hThread)
                k.CloseHandle(pi.hProcess)
        log = out.read_bytes().decode('utf8', 'replace')
        if late:
            log += '\nVASSAL worker timed out after %ds (possibly waiting on a dialog)' % timeout
        return (1 if late else code.value), log
    finally:
        u.CloseDesktop(desk)


def call(engine, mod, source, instructions=None, save=False, dismiss=False, weather_journal=None):
    engine, mod = Path(engine), Path(mod)
    check_engine(engine, mod)
    with tempfile.TemporaryDirectory() as name:
        tmp = Path(name)
        process(['javac', '-encoding', 'UTF-8', '-d', tmp, SCRIPTS / 'VerifyGame.java',
                 HERE / 'NativeTurn.java'], tmp)
        # The worker cannot run with java.awt.headless=true: GameModule builds a PlayerWindow
        # (HeadlessException on 3.8.4). It may therefore raise VASSAL dialogs on the desktop.
        cmd = [engine / 'jre/bin/java.exe', '-Xmx4096m', '-Duser.home='+name,
               '-Docs.module.vassal='+(module_engine(mod) or '0')] + (['-Docs.dismiss=1'] if dismiss else []) + ['-cp',
               name + os.pathsep + str(engine / 'lib/*'), 'NativeTurn', mod.resolve(), source.resolve()]
        # 配置目录指到临时目录：不读写玩家自己的 VASSAL 设置和日志
        if weather_journal is not None:
            cmd.insert(1, '-Docs.weatherJournal=' + str(Path(weather_journal).resolve()))
        env = dict(os.environ, APPDATA=name)
        if instructions is not None:
            lines = []
            for args in instructions:
                line = '\t'.join(map(str, args))
                require(line.count('\t') == len(args)-1 and not any(c in line for c in '\r\n\x1b'),
                        'invalid argument')
                lines.append(line)
            (tmp/'actions').write_bytes('\n'.join(lines).encode())
            cmd.append('actions')
            if save:
                cmd.append('save')
        process(cmd, tmp, env, hidden=True)
        seen = tmp / 'windows'
        call.windows = seen.read_text('utf8', 'replace').splitlines() if seen.is_file() else []
        events = []
        for line in (tmp/'response').read_text('ascii').splitlines():
            key, *values = line.split('\t')
            events.append([key]+[base64.b64decode(v).decode() for v in values])
        require(events and events[-1][0] == 'TRACKER', 'worker did not finish')
        if save:
            return events, (tmp/'end.txt').read_bytes().decode().split(ESC)
        if instructions is not None:
            return events
        lines = (tmp/'states').read_bytes().splitlines()
        states = dict(x.split(b' ', 1) for x in lines)
        require(len(states) == len(lines) > 0, 'duplicate engine ID')
        return events, states


def publish_logs(tmp, source, events, end, messages):
    key, rows = segment.read(source)
    require(not any(r.startswith('LOG\t') for r in end), 'unexpected replay in checkpoint')
    groups = []
    for tag, *data in events:
        if tag == 'STEP':
            require(int(data[0]) == len(groups), 'out-of-order action')
            groups.append([])
        if tag == 'COMMAND':
            # Module.encode uses ESC between sibling commands. Reparent under
            # one VLOG step per decision and preserve all real subcommands.
            groups[-1].extend(x.rstrip(BS) for x in data[0].split(ESC) if x.strip(BS))
    require(len(groups) == len(messages) > 0, 'missing VLOG steps')
    for msg, commands in zip(messages, groups):
        if commands:
            rows.extend('LOG\t'+x+BS for x in ['null']+commands)
        require(msg and not any(c in msg for c in '\r\n\t\x1b\\'), 'unsafe log message')
        rows.append('LOG\tCHAT*** '+html.escape(msg, quote=False))
    for ext, data in [('vsav',end), ('vlog',rows)]:
        segment.serialize(source, tmp/('turn.'+ext), key, data, 'OCS 4.3 | '+str(len(groups))+' events')


def verify(engine, mod, source, folder, phases):
    start = segment.read(source)[1]
    log = segment.read(folder/'turn.vlog')[1]
    require(log[:len(start)] == start, 'wrong replay origin')
    saved, a = call(engine, mod, folder/'turn.vsav')
    played, b = call(engine, mod, folder/'turn.vlog')
    require(saved[-1] == played[-1], 'SoP differs from VSAV')
    trace = [int(e[2].split('|')[1].split(';')[0]) for e in played if e[0]=='REPLAY']
    require(trace == phases, 'SoP or step count differs: '+str(trace))
    diff = [k.decode() for k in a.keys() | b.keys() if a.get(k)!=b.get(k)]
    require(not diff, 'state differences '+str(diff[:20]))
    return dict(status='MATCH', states=len(a), steps=len(trace), sop=trace, engine=engine_version(engine))
