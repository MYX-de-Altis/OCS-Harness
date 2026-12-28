"""OCS 自动运行层。Python 3.6+。

循环只有三步：向调度器取指令 → 按 kind 路由到处理器 → 把处理器的输出转成回报报回。
能自动做的自动做，遇到下列情况停下并交回控制权：

  MODEL                      备好输入后交给模型。本层不调用大模型
  WAIT、STOP                 交给玩家或对手
  EXECUTE、ADVANCE 且 by 为 player   plan_only，由玩家动手
  没有可用的处理器            如实交回，不编造结果
  处理器失败、结论互相矛盾     交回，指令保持未办
  限额用完、检测到停滞、已暂停  交回，可续跑

本层不掷骰、不写存档、不替任何一方作决定。核算结论仍由调度器取得，处理器的输出只保留
调度器白名单里的字段，自称已核验的字段一律剥掉。

结算后检查点：最后一个节点 SETTLE 入账之后、跨回合 ADVANCE 之前。默认由调度器停下，以 STOP 交还玩家，
玩家 submit continue 后才进入下一回合；玩家事先给了多回合终点 stop 的照原授权继续。Runtime.settled_point()
只读给出这个停点，Runtime.bind_settled(fn) 让宿主在停点内决定停或续。不登记时一切照旧。

执行前闸门：落子处理器的登记可带 gate（Provider.gate），由宿主决定完整循环此刻能不能办这条指令，例如局部准入后
留下、尚未占用授权的 EXECUTE，或另一项正式执行正持有同盘互斥。不登记时一切照旧，见 Runtime.gated。

多个进程可以先后打开同一盘对局：每次取得运行锁后重读调度库和运行记录（Runtime.reread），别的进程没有了结的执行按中断处理。
影响判定失败或被跳过时用 Runtime.judge_impact 单独补做。

处理器是可替换的函数或外部命令，收到一个 JSON 对象（instruction、mode、game、side、
status、work 等），返回一个 JSON 对象。外部命令从标准输入读、向标准输出写。
"""
import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import scheduler  # noqa: E402
import wire  # noqa: E402
from ledger import canon, digest, need  # noqa: E402

KINDS = tuple(sorted(scheduler.ALLOW))
RECEIPTS = ('EXECUTE', 'ADVANCE', 'RECOVER')
STATUSES = ('confirmed', 'unclear', 'rejected', 'retry')
EFFECTS = ('read', 'write', 'sim')  # read 两种模式都可用；write 只在正式运行；sim 只在模拟运行
SETTLED = 'settled'  # 登记了 bind_settled 时，停在结算后检查点的交回原因
LANDS = ('EXECUTE', 'ADVANCE')  # 会落子的指令：处理器须显式声明 effect，正式运行只调 write，模拟运行只调 sim
LIMITS = dict(steps=200, seconds=900, tools=200, timeout=300, repeat=3, idle=12,
              total_steps=None, total_tools=None, total_seconds=None)
BUILTIN = ('close-state', 'advance-clock')
WAIT_HINT = dict(plan='publish 为 true，或 proceed 表示暂不制定', segment='returned 和新盘面 snapshot',
                 confirm='approve 为 true 或 false，否决时给 defects', ruling='decision 和 text',
                 unresolved='新事实、grant 追加预算、batch，或 proceed 表示放弃')
HINT = dict(
    MODEL='candidate、proposal；行动另带 batch 或 done。也可报 escalate 或 wait。带 cache_review 的指令须附复核',
    EXECUTE='回执：status、start、snapshot、batch_sha、events。不得带 verified',
    ADVANCE='回执：status、start、snapshot、clock',
    RECOVER='核原批次和原骰后给回执。不得换目录重做或重掷',
    VALIDATE='status 为 ok 才继续，否则写 reason',
    SURVEY='status 为 ok，另报 items、pending、facts、invalidate',
    TOOL='status 为 ok，否则给 defects',
    CLOSE='resolve 给未完成事项的结局，status 为 ok 才推进',
    SETTLE='final 表示终局；continue 只能由玩家授权',
    STOP='continue 为 true 可继续，可同时给新的 stop')


class Yield(Exception):
    """处理器交回控制权。指令保持未办。"""

    def __init__(self, reason, to, **extra):
        Exception.__init__(self, reason)
        self.reason, self.to, self.extra = reason, to, extra


class Limit(Exception):
    """限额用完。"""


class ProviderError(ValueError):
    """处理器失败或输出不可用。"""


class Provider(object):
    def __init__(self, fn, effect, name, lands=False, gate=None):
        """lands 为真表示登记在会落子的指令下。这类处理器可以不声明 effect（None），但未声明的一律不调用。
        gate 是完整循环调用它之前要问的宿主闸门，只用于落子的指令，见 Runtime.gated。"""
        need(effect in EFFECTS or lands and effect is None, '处理器的 effect 取 read、write、sim')
        need(callable(fn) or isinstance(fn, (list, tuple)) and fn and all(isinstance(x, str) for x in fn),
             '处理器须为函数或命令行列表')
        need(gate is None or lands and callable(gate), 'gate 须为函数，且只用于 ' + '、'.join(LANDS))
        self.fn, self.effect, self.name, self.lands, self.gate = fn, effect, name, bool(lands), gate


def provider(kind, spec, n=0):
    """把登记内容规范成 Provider。spec 可以是函数、命令行列表，或 {"cmd"|"fn":…, "effect":…, "name":…, "gate":…}。
    EXECUTE、ADVANCE 的处理器没有默认 effect：不写就是未声明，运行时不调用。其余指令默认 read。"""
    if isinstance(spec, Provider):
        return spec
    lands = kind in LANDS
    default = None if lands else 'read'
    if isinstance(spec, dict):
        fn = spec.get('fn') or spec.get('cmd')
        return Provider(fn, spec.get('effect', default), spec.get('name') or label(kind, fn, n), lands,
                        spec.get('gate'))
    return Provider(spec, default, label(kind, spec, n), lands)


def label(kind, fn, n):
    if callable(fn):
        return '{}:{}'.format(kind, getattr(fn, '__name__', 'fn'))
    return '{}:cmd{}:{}'.format(kind, n, Path(str(fn[-1])).name if fn else '')


def providers(kind, spec):
    if spec is None:
        return []
    many = isinstance(spec, (list, tuple)) and spec and not isinstance(spec[0], str)
    return [provider(kind, x, n) for n, x in enumerate(spec if many else [spec])]


# 工具回报转换器 -----------------------------------------------------------
def convert(kind, raw):
    """把处理器或工具的输出转成调度器接受的回报。返回 (回报, 被剥掉的字段)。

    只保留该类指令白名单里的字段。verified、check、plans 等自我核验或越权字段不会进入回报，
    事项里的 cleared、batch、question、rejected 同样剥掉。ok 换成 status，problems 换成 reason
    或 defects。回执没有合法 status 时按结果未确认处理，不猜测成功。
    """
    if not isinstance(raw, dict):
        raise ProviderError('处理器输出须为 JSON 对象')
    need(kind in scheduler.ALLOW, '未知的指令类型 ' + str(kind))
    r = dict(raw)
    r.pop('id', None)
    dropped = []
    if kind in ('VALIDATE', 'SURVEY', 'TOOL', 'CLOSE'):
        if 'status' not in r and isinstance(r.get('ok'), bool):
            r['status'] = 'ok' if r['ok'] else 'failed'
        problems = [str(x) for x in (r.get('problems') or r.get('errors') or [])]
        if kind == 'VALIDATE':
            if problems:
                r['status'] = 'failed'
                r.setdefault('reason', '；'.join(problems))
            if r.get('status') != 'ok':
                r.setdefault('reason', '检查器没有给出通过结论')
        if kind == 'TOOL' and r.get('status') != 'ok':
            r['status'] = 'failed'
            if not r.get('defects'):
                r['defects'] = problems or [str(r.get('reason') or r.get('error') or '工具没有给出结论')]
    if kind in RECEIPTS and r.get('status') not in STATUSES:
        keep = {k: r[k] for k in ('source',) if k in r}
        dropped += sorted(k for k in r if k not in keep and k != 'status')
        r = dict(keep, status='unclear', why='执行器输出没有合法的 status：' + str(raw.get('status')))
    if isinstance(r.get('items'), list):
        items = []
        for i in r['items']:
            if not isinstance(i, dict):
                raise ProviderError('事项须为对象')
            dropped += ['items.' + k for k in scheduler.ITEM_GUARDED if k in i]
            items.append({k: v for k, v in i.items() if k not in scheduler.ITEM_GUARDED})
        r['items'] = items
    allow = scheduler.ALLOW[kind] - ({'continue'} if kind == 'SETTLE' else set())
    out = {k: v for k, v in r.items() if k in allow}
    dropped += sorted(k for k in r if k not in allow)
    return out, sorted(set(dropped))


def merge(dst, r, name):
    """合并多个处理器的回报。同一字段给出不同结论时不取舍，直接报错交回。"""
    for k, v in r.items():
        if k in ('status', 'reason'):
            continue
        if k in ('facts', 'resolve'):
            cur = dst.setdefault(k, {})
            for a, b in v.items():
                if a in cur and cur[a] != b:
                    raise ProviderError('{} 与其他处理器对 {}.{} 的结论不同'.format(name, k, a))
                cur[a] = b
        elif k in ('events', 'invalidate', 'defects'):
            cur = dst.setdefault(k, [])
            cur += [x for x in v if x not in cur]
        elif k == 'items':
            cur = dst.setdefault(k, [])
            by = {i.get('id'): i for i in cur}
            for i in v:
                if i.get('id') in by:
                    if by[i['id']] != i:
                        raise ProviderError('{} 与其他处理器对事项 {} 的描述不同'.format(name, i.get('id')))
                else:
                    cur.append(i)
        elif k in dst and dst[k] != v:
            raise ProviderError('{} 与其他处理器对 {} 的结论不同'.format(name, k))
        else:
            dst[k] = v


def check_items(items, table):
    """事项的形状检查。只查格式，不判断事项是否合规。"""
    for i in items:
        if not (isinstance(i.get('id'), str) and i['id']):
            raise ProviderError('事项须有字符串 id')
        if 'level' in i and i['level'] not in scheduler.RANK:
            raise ProviderError('事项 {} 的 level 须为 {}'.format(i['id'], '、'.join(scheduler.RANK)))
        w = i.get('sop')
        if w is not None and not (isinstance(w, list) and len(w) == 2 and all(isinstance(x, int) for x in w)
                                  and 0 <= w[0] <= w[1] < table):
            raise ProviderError('事项 {} 的 sop 须为时序表内的 [起, 止]'.format(i['id']))
        if i.get('needs') not in (None, 'tool', 'model'):
            raise ProviderError('事项 {} 的 needs 取 tool 或 model'.format(i['id']))
        if i.get('needs') == 'tool' and not isinstance(i.get('tool'), str):
            raise ProviderError('事项 {} 注明 needs 为 tool 时须写 tool 名'.format(i['id']))


# 运行状态文件 -------------------------------------------------------------
def alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if os.name == 'nt':
        import ctypes
        k = ctypes.WinDLL('kernel32', use_last_error=True)
        h = k.OpenProcess(0x1000, False, pid)
        if not h:
            return ctypes.get_last_error() == 5  # 拒绝访问说明进程还在
        code = ctypes.c_ulong()
        k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return code.value == 259
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Book(object):
    """自动运行层自己的状态，放在对局文件旁边的 .runtime.json 里。调度状态和决策账不在这里。"""

    def __init__(self, db):
        base = str(Path(db).resolve())
        self.path = Path(base + '.runtime.json')
        self.pause_path = Path(base + '.runtime.pause')
        self.lock_path = Path(base + '.runtime.lock')
        self.mine = False  # 运行锁是不是由这个对象持有
        self.text = None  # 本对象最近一次读到或写下的全文，用来看出别人改过没有
        self.d = self.blank()
        if self.path.is_file():
            self.text = self.path.read_text('utf8')
            self.d.update(json.loads(self.text))

    @staticmethod
    def blank():
        return dict(version=1, mode=None, config={}, totals=dict(runs=0, steps=0, tools=0, seconds=0),
                    seen={}, idle=0, progress=None, intents={}, results={}, interrupted={}, last=None, log=[])

    def save(self):
        tmp = Path(str(self.path) + '.tmp')
        text = json.dumps(self.d, ensure_ascii=False, indent=1)
        tmp.write_text(text, 'utf8')
        os.replace(str(tmp), str(self.path))
        self.text = text

    def refresh(self):
        """持有运行锁时调用。文件自本对象上次读写之后被别人改过，就整份改用文件里的，返回 True。
        没有被改过时什么都不动，内存里尚未落盘的计数照旧。"""
        try:
            text = self.path.read_text('utf8')
        except FileNotFoundError:
            return False
        if text == self.text:
            return False
        new = dict(self.blank(), **json.loads(text))
        self.d.clear()
        self.d.update(new)
        self.text = text
        return True

    def paused(self):
        try:
            return json.loads(self.pause_path.read_text('utf8'))
        except (OSError, ValueError):
            return None

    def pause(self, reason):
        cur = self.paused()
        if not cur:
            cur = dict(reason=reason or '玩家暂停', at=time.strftime('%Y-%m-%dT%H:%M:%S'))
            self.pause_path.write_text(json.dumps(cur, ensure_ascii=False), 'utf8')
        return cur

    def unpause(self):
        if self.pause_path.exists():
            self.pause_path.unlink()

    def holder(self):
        try:
            return json.loads(self.lock_path.read_text('utf8'))
        except (OSError, ValueError):
            return None

    def lock(self):
        for _ in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                cur = self.holder() or {}
                if cur.get('pid') != os.getpid() and not alive(cur.get('pid')):
                    self.lock_path.unlink()  # 持有者已退出，属于异常退出留下的锁
                    continue
                raise ValueError('另一个进程（pid {}）正在运行这盘对局'.format(cur.get('pid')))
            os.write(fd, json.dumps(dict(pid=os.getpid(), at=time.strftime('%Y-%m-%dT%H:%M:%S'))).encode('utf8'))
            os.close(fd)
            self.mine = True
            return
        raise ValueError('无法取得运行锁')

    def unlock(self):
        if (self.holder() or {}).get('pid') == os.getpid():
            self.lock_path.unlink()
        self.mine = False


# 各指令的处理器 -----------------------------------------------------------
def on_validate(rt, ins, live):
    """起点检查器。接了记忆库或方向台时用它们的缺项；另可登记检查器核模组、剧本、存档和阶段。"""
    ps = rt.providers('VALIDATE')
    if not ps and not rt.linked:
        raise Yield('no_handler', 'operator',
                    note='没有接记忆库或方向台，也没有登记起点检查器。无法自动确认模组、剧本、存档、阶段和视角')
    problems, out = [], {}
    if rt.linked:
        problems += (live or wire.facts(rt.sch)).get('problems', [])
    for p in ps:
        r, _ = rt.ask(p, 'VALIDATE', rt.payload(ins))
        if r.get('status') != 'ok':
            problems.append('{}：{}'.format(p.name, r.get('reason')))
        merge(out, r, p.name)
    s = rt.sch.s
    if rt.mode == 'live' and s['permission'] == 'execute' and s['snapshot'] is None and not out.get('snapshot'):
        problems.append('正式执行须有起点盘面指纹，否则回执无法与盘面对应')
    out.update(status='failed' if problems else 'ok', reason='；'.join(problems))
    return out


def on_survey(rt, ins, live):
    """合法事项枚举器。把登记的枚举器的结果合并成一次清点。真实枚举依赖战场感知和规则工具。"""
    ps = rt.providers('SURVEY')
    if not ps:
        raise Yield('no_handler', 'operator', note='没有登记合法事项枚举器。本节点的强制事项、未决权和到期事项须由外部清点后报回')
    s, out = rt.sch.s, {}
    row = {k: v for k, v in s['sop'][ins['clock']['sop']].items()}
    known = {k: i for k, i in s['items'].items() if i['status'] in scheduler.OPEN_ITEM}
    for p in ps:
        r, _ = rt.ask(p, 'SURVEY', rt.payload(ins, row=row, items=known))
        if r.get('status') != 'ok':
            raise Yield('survey_incomplete', 'operator', by=p.name, note='枚举器没有完成清点，未报回')
        merge(out, r, p.name)
    check_items(out.get('items', []), len(s['sop']))
    out['status'] = 'ok'
    return out


def on_tool(rt, ins, live):
    """按事项注明的工具名分派。"""
    name = ins.get('tool')
    p = rt.pick(rt.tools.get(name) and [rt.tools[name]], 'TOOL', '没有登记工具 {}'.format(name))
    return rt.ask(p, 'TOOL', rt.payload(ins, item=rt.sch.s['items'].get(ins['item'])))[0]


def on_model(rt, ins, live):
    raise Yield('model', 'model', order=rt.prepare(ins))


def on_wait(rt, ins, live):
    extra = {}
    links = rt.sch.s['links']
    if ins['choice'] == 'plan' and links.get('plan'):
        extra['board'] = dict(plan=links['plan'], blocking=rt.sch.s['facts'].get('board.blocking', []),
                              note='在方向台补齐后导出新方案，用 board 命令接入')
    raise Yield('wait_player' if ins['to'] == 'player' else 'wait_opponent', ins['to'], **extra)


def on_stop(rt, ins, live):
    point = rt.settled and rt.settled_point()
    if point:
        return rt.cross(ins, point)
    raise Yield('stop', 'player')


def on_execute(rt, ins, live):
    if ins.get('by') == 'player':
        raise Yield('execute_player', 'player', note='只出方案。由玩家动手后报回执')
    return rt.effect(ins)


def on_advance(rt, ins, live):
    # 事先给了多回合终点时，SETTLE 之后不经 STOP。推进器已经调用过的不再问，先把原结果核清
    if rt.settled and ins['to']['turn'] > ins['clock']['turn'] and not any(
            ins['id'] in rt.book.d[k] for k in ('intents', 'results')):
        point = rt.settled_point()
        if point and point['authorized'] != 'player':
            rt.cross(ins, point)
    if ins.get('by') == 'player':
        raise Yield('advance_player', 'player', note='由玩家推进阶段后报回执')
    s = rt.sch.s
    undeclared = any(p.effect is None for p in rt.handlers.get('ADVANCE', []))  # 登记了却没声明：不拿内置时钟顶替
    if not rt.providers('ADVANCE', quiet=True) and not undeclared and 'advance-clock' in rt.builtin:
        # 模组没有原生回合轨：盘面不动，只记调度器时钟。回执是否算数仍由调度器的核验规则决定
        if s['links'].get('native') is True or s['snapshot'] is None:
            raise Yield('no_handler', 'operator', note='advance-clock 只用于没有原生回合轨且已有盘面指纹的对局')
        return dict(status='confirmed', start=s['snapshot'], snapshot=s['snapshot'], events=[],
                    clock=dict(turn=ins['to']['turn'], sop=ins['to']['sop']))
    return rt.effect(ins)


def on_recover(rt, ins, live):
    """原批次恢复。只核对原批次，不重做、不重掷、不换目录。"""
    frozen = ins['frozen']
    src = (frozen.get('receipt') or {}).get('source')
    ps = rt.providers('RECOVER', quiet=True)
    if ps:
        intent = rt.book.d['interrupted'].get(frozen['instruction']['id'])
        r, _ = rt.ask(ps[0], 'RECOVER', rt.payload(ins, frozen=frozen, intent=intent))
        if src and r.get('source') not in (None, src):
            raise ProviderError('恢复处理器换了批次目录。只能核对原批次 ' + str(src))
        return r
    if src and Path(src).is_dir() and rt.sch.tool('receipt'):
        return dict(status='confirmed', source=src)  # 交回执核验器重读原批次目录
    raise Yield('no_handler', 'operator', why=frozen.get('why'),
                note='没有登记恢复处理器，也没有可重读的原批次目录。须人工核对原批次和原骰')


def on_close(rt, ins, live):
    """阶段末遗漏检查。窗口到本节点为止或卡在结算链上的未完成事项必须有结局，否则交回。"""
    ps = rt.providers('CLOSE', quiet=True)
    if not ps and 'close-state' not in rt.builtin:
        raise Yield('no_handler', 'operator', unresolved=ins.get('unresolved', []),
                    note='没有登记阶段末检查器。强制项、放弃决定和阶段末效果须由外部核对后报回')
    s, out, missing = rt.sch.s, {}, []
    items = {k: s['items'][k] for k in ins.get('unresolved', []) if k in s['items']}
    for p in ps:
        raw = rt.call(p, rt.payload(ins, items=items))
        r, dropped = convert('CLOSE', raw)
        rt.note(p, dropped)
        found = raw.get('missing') or []
        missing += [m if isinstance(m, dict) else dict(id=str(m)) for m in found]
        if r.get('status') != 'ok' and not found and not r.get('items'):
            missing.append(dict(by=p.name, why='检查器未通过，但没有指出遗漏'))
        merge(out, r, p.name)
    resolve = out.get('resolve', {})
    for k, v in resolve.items():
        if k not in s['items'] or v not in ('done', 'dropped', 'deferred', 'failed'):
            raise ProviderError('resolve 须指向已有事项，结局取 done、dropped、deferred、failed：' + str(k))
    for k, i in sorted(items.items()):
        if k in resolve or any(m.get('id') == k for m in missing):
            continue
        if i.get('chain'):
            missing.append(dict(id=k, why='卡在正在结算的行动上，尚无结局'))
        elif i.get('sop') and i['sop'][1] == ins['clock']['sop']:
            missing.append(dict(id=k, why='办理窗口到本节点为止，尚无结局'))
    if out.get('items'):
        check_items(out['items'], len(s['sop']))
        out['status'] = 'open'  # 检查器发现了遗漏的事项：报回后调度器回到本节点办理
        return out
    if missing:
        raise Yield('close_omissions', 'operator', omissions=missing, found=out,
                    note='给出 resolve（done、dropped、deferred、failed）并报 status 为 ok 后才推进')
    out['status'] = 'ok'
    return out


def on_settle(rt, ins, live):
    """胜负及归档。胜负由登记的检查器给出；归档写到工作目录。是否继续下一回合只能由玩家授权。"""
    ps = rt.providers('SETTLE')
    if not ps:
        raise Yield('no_handler', 'operator', note='没有登记胜负检查器。终局与否须由外部核对后报回')
    out = {}
    for p in ps:
        r, _ = rt.ask(p, 'SETTLE', rt.payload(ins))
        if not isinstance(r.get('final'), bool):
            raise ProviderError(p.name + ' 须给出 final 为 true 或 false')
        merge(out, r, p.name)
    path = rt.archive(ins, out)
    for p in rt.providers('ARCHIVE', quiet=True):
        rt.call(p, rt.payload(ins, archive=str(path), settle=out))
    return out


ROUTES = dict(VALIDATE=on_validate, SURVEY=on_survey, WAIT=on_wait, MODEL=on_model, TOOL=on_tool,
              EXECUTE=on_execute, RECOVER=on_recover, CLOSE=on_close, ADVANCE=on_advance, SETTLE=on_settle,
              STOP=on_stop)


# 主循环 ----------------------------------------------------------------
class Runtime(object):
    def __init__(self, db, handlers=None, tools=None, checks=None, limits=None, builtin=None, mode=None,
                 clock=time.time):
        """handlers 按指令 kind 登记处理器，tools 按工具名登记 TOOL 用的工具。
        checks 是调度器自己调用的核算工具和回执核验器（check:层级、receipt），原样登记给调度器。"""
        self.db = Path(db).resolve()
        need(self.db.is_file(), '找不到对局文件')
        self.sch = wire.open_(self.db)
        need(self.sch.s, '尚未建立对局')
        self.sch.tools.update(checks or {})
        self.book = Book(self.db)
        self.clock = clock
        cfg = self.book.d['config']
        links = self.sch.s['links']
        want = 'trial' if links.get('trial') else cfg.get('mode') or self.book.d['mode'] or mode or 'live'
        need(want in ('trial', 'live'), 'mode 取 trial 或 live')
        need(mode in (None, want), '这盘对局是{}，不能按{}运行'.format(*(
            ('模拟运行', '正式运行') if want == 'trial' else ('正式运行', '模拟运行'))))
        self.mode = self.book.d['mode'] = want
        self.linked = bool(links.get('memory') or links.get('plan'))
        self.work = Path(links.get('work') or self.db.with_suffix('.work'))
        self.routes = dict(ROUTES)
        self.handlers = {}
        self.tools = {}
        for kind, spec in list(cfg.get('handlers', {}).items()) + list((handlers or {}).items()):
            for p in providers(kind, spec):
                self.register(kind, p)
        for name, spec in list(cfg.get('tools', {}).items()) + list((tools or {}).items()):
            self.tool(name, spec)
        self.builtin = set(cfg.get('builtin', [])) | set(builtin or [])
        need(self.builtin <= set(BUILTIN), '内置处理器只有 ' + '、'.join(BUILTIN))
        self.limits = dict(LIMITS)
        self.limits.update(cfg.get('limits', {}))
        self.limits.update(limits or {})
        need(set(self.limits) <= set(LIMITS), '限额只有 ' + '、'.join(sorted(LIMITS)))
        self.lim = dict(self.limits)
        self.used = dict(steps=0, tools=0)
        self.trace, self.called, self.dropped = [], [], []
        self.settled = None  # 结算后检查点的宿主决定，见 bind_settled
        self.impact = None

    def close(self):
        self.sch.db.close()

    # 登记 -------------------------------------------------------------
    def register(self, kind, fn, effect=None, name=None):
        need(kind in KINDS + ('ARCHIVE',), '未知的指令类型 ' + str(kind))
        p = fn if isinstance(fn, Provider) else provider(
            kind, dict(fn=fn, name=name, **({'effect': effect} if effect else {})), len(self.handlers.get(kind, [])))
        p.lands = p.lands or kind in LANDS
        self.handlers.setdefault(kind, []).append(p)
        return p

    def bind_survey(self, host, enumerators=None, pack_dir=None):
        """把 turn_tools 的 phase.survey 登记为 SURVEY 枚举器（只读）。
        host(payload) 每次返回当前读点的可信 {ctx, source}；enumerators 为 F/G/H 按主题登记的枚举器。"""
        if str(HERE.parent) not in sys.path:
            sys.path.append(str(HERE.parent))
        from turn_tools import survey_bind
        return self.register('SURVEY', survey_bind.make(host, enumerators, pack_dir), effect='read',
                             name='SURVEY:phase.survey')

    def bind_legal(self, host, pack_dir=None):
        """L1 的 MODEL 备料时调用 actions.legal，候选写到备料目录 legal.json（只读）。
        host(payload) 每次返回当前读点的可信 {ctx, source, args}，见 turn_tools/legal_bind.py。"""
        if str(HERE.parent) not in sys.path:
            sys.path.append(str(HERE.parent))
        from turn_tools import legal_bind
        self.legal = legal_bind.make(host, pack_dir)
        return self.legal

    def bind_impact(self, source):
        """每次观测（VALIDATE、SURVEY，或盘面指纹变了的报回）和执行回执入账后，调用 source(payload)
        取当前读点的感知快照与计划，经 perception/diff → feedback/impact 把失效计划和要重开的事项报回调度器。
        source 的返回格式见 autoimpact.hook；已由 autoimpact.hook 包好的钩子原样登记。"""
        import autoimpact
        self.impact = source if getattr(source, 'is_hook', False) else autoimpact.hook(source)
        return self.impact

    # 结算后检查点 -------------------------------------------------------
    def bind_settled(self, fn):
        """登记结算后检查点的宿主决定，供 R7 使用。本层只问停或续，不判断该不该停。

        SETTLE 已入账、下一回合的 ADVANCE 还没有办时调用 fn(payload)，payload 另带 checkpoint（见 settled_point）。
        终局不问，直接停。同一停点可能再问（停下后重跑、换进程），fn 须能重复回答。返回
          None 或 {continue: False}      停下，以 handoff / settled 交还玩家，结果带 checkpoint。当前指令保持未办
          {continue: True, by[, stop][, token]}   按玩家的跨回合授权续行。by 写明授权依据，记入步骤；stop、token 同 STOP
                                         的答复，只在停于 STOP 时可用。对局配置了玩家口令时没有 token 会被调度器拒收
        fn 抛错或格式不符按 handler_failed 交回，不跨回合。
        """
        need(callable(fn), '结算后检查点须为函数')
        self.settled = fn
        return fn

    def settled_point(self):
        """只读。正停在结算后检查点时返回 {turn, clock, snapshot, final, authorized, until}，否则返回 None。

        authorized  player 表示结算时玩家已授权继续；stop 表示事先给的终点还没到；None 表示须等玩家授权
        只由正式状态和日志得出，换进程后相同。已经续行过（STOP 已答复）或推进已办过的不再算停在这里。
        """
        s, later = self.sch.s, 0
        if s['clock']['turn'] not in s['settled'] or s['clock']['sop'] != len(s['sop']) - 1:
            return None
        for raw, in self.sch.db.execute("select body from journal where kind='report' order by n desc"):
            r = json.loads(raw)
            kind = str(r.get('id')).rsplit('-', 1)[-1]
            if kind in ('STOP', 'ADVANCE'):
                return None
            if kind == 'SETTLE':
                break
            later += 1
        else:
            return None
        if s['stopped'] and later:
            return None                               # 结算之后又因别的原因停下
        return dict(turn=s['clock']['turn'], clock=dict(s['clock']), snapshot=s['snapshot'], final=bool(r.get('final')),
                    authorized=None if s['stopped'] else 'player' if r.get('continue') else 'stop', until=s['stop'])

    def cross(self, ins, point):
        """在检查点问一次宿主。允许续行时返回 STOP 的答复，否则交回。"""
        got = None if point['final'] else self.settled(self.payload(ins, checkpoint=point))
        need(got is None or isinstance(got, dict) and isinstance(got.get('continue'), bool), '检查点须返回 None 或 {continue, …}')
        if not got or not got['continue']:
            raise Yield(SETTLED, 'player', checkpoint=point)
        need(isinstance(got.get('by'), str) and got['by'].strip(), '续行须写明玩家授权的依据 by')
        allow = {'continue', 'by'} | ({'stop', 'token'} if ins['kind'] == 'STOP' else set())
        need(set(got) <= allow, '检查点的答复只收 ' + '、'.join(sorted(allow)))
        self.called.append('settled:' + got['by'])
        return {k: v for k, v in got.items() if k != 'by'}

    def after_report(self, ins, report, before):
        """报回入账后跑影响判定。没有登记、盘面未确认或不是观测点时返回 None。"""
        s = self.sch.s
        if not self.impact or s['frozen'] or s['confirm'] or s['open']:
            return None
        if ins['kind'] not in RECEIPTS + ('VALIDATE', 'SURVEY') and s['snapshot'] == before:
            return None
        import autoimpact
        return autoimpact.summary(self.impact(self, ins, report))

    def judge_impact(self, instruction):
        """公开入口：只补做一条已入账指令的影响判定。instruction 是指令号；进入过恢复的给原指令号，以最后一次恢复的回执为准。

        用登记的原钩子（bind_impact），与循环里那一次相同。不领取指令、不调用执行器、不改运行记录，也不同步记忆库和方向台。
        可重复调用：钩子把事实、失效和重开写进调度器后，同一盘面再判没有新内容，不再写。
        已持有本对象的运行锁时直接办，否则自己取放。返回 {instruction, state[, impact][, reason]}，state 为
          done          判过了，impact 是结果摘要
          not_needed    这条指令不是观测点（没有回执、清点，盘面也没变）
          unregistered  本进程没有登记影响判定
          superseded    正式流程已在办别的事项，或盘面已不是这条指令的终盘，不能再补
          failed        判定失败，reason 以 impact_failed 开头。可以再补
        没有这条指令或它还没有入账时抛 ValueError。"""
        own = not self.book.mine
        if own:
            self.book.lock()
        try:
            self.sch.load()
            ins, report = self.booked(instruction)
            s, out = self.sch.s, dict(instruction=instruction)
            if self.impact is None:
                return dict(out, state='unregistered', reason='本进程没有登记影响判定')
            if s['open'] or s['frozen'] or s['confirm'] or s['snapshot'] != (report.get('snapshot') or ins.get('snapshot')):
                return dict(out, state='superseded', reason='正式流程已在办理别的事项，或盘面已不是这一批的终盘')
            try:
                hit = self.after_report(ins, report, ins.get('snapshot'))
            except Exception as e:  # 钩子是宿主代码
                return dict(out, state='failed', reason='impact_failed：{}'.format(e))
            return dict(out, state='done', impact=hit) if hit else dict(out, state='not_needed')
        finally:
            if own:
                self.book.unlock()

    def booked(self, instruction):
        """只读。正式日志里的 (原指令, 现行回报)。"""
        ins, last, given = None, instruction, {}
        for kind, body in self.sch.db.execute(
                "select kind,body from journal where kind in ('instruction','report') order by n"):
            body = json.loads(body)
            if kind == 'report':
                given[body.get('id')] = body
            elif body['id'] == instruction:
                ins = body
            elif body['kind'] == 'RECOVER' and body['frozen']['instruction']['id'] == instruction:
                last = body['id']
        need(ins, '正式日志里没有指令 {}'.format(instruction))
        need(last in given, '指令 {} 还没有入账'.format(last))
        return ins, given[last]

    def tool(self, name, fn, effect=None):
        spec = fn if isinstance(fn, dict) else dict(fn=fn)
        spec = dict(spec, name='tool:' + str(name), effect=effect or spec.get('effect', 'read'))
        self.tools[name] = provider('TOOL', spec)
        return self.tools[name]

    def usable(self, p):
        mine = 'sim' if self.mode == 'trial' else 'write'
        if p.lands:  # 落子的处理器只认本模式的写级别；read 或未声明都不调用
            return p.effect == mine
        return p.effect == 'read' or p.effect == mine

    def providers(self, kind, quiet=False):
        return [p for p in self.handlers.get(kind, []) if self.usable(p)]

    def pick(self, ps, kind, note):
        """只能有一个承办者的指令（执行、工具）：取当前模式下可用的那一个。"""
        ps = list(ps or [])
        ok = [p for p in ps if self.usable(p)]
        if not ok:
            if any(p.effect is None for p in ps):
                raise Yield('effect_undeclared', 'operator', handlers=[p.name for p in ps if p.effect is None],
                            note='{} 处理器没有声明 effect，不调用。正式运行须声明 write，模拟运行须声明 sim'.format(kind))
            if ps:
                raise Yield('mode_isolated', 'operator', handlers=[p.name for p in ps],
                            note='已登记的处理器不允许在{}下调用'.format('模拟运行' if self.mode == 'trial' else '正式运行'))
            raise Yield('no_handler', 'operator', note=note)
        if len(ok) > 1:
            raise ProviderError('{} 只能登记一个可用的处理器'.format(kind))
        return ok[0]

    # 调用处理器 ---------------------------------------------------------
    def payload(self, ins, **extra):
        s = self.sch.s
        out = dict(instruction=ins, mode=self.mode, game=s['game'], side=s['side'], sides=s['sides'],
                   branch=s['branch'], module=s.get('module'), scenario=s.get('scenario'),
                   permission=s['permission'], status=self.sch.status(), work=str(self.work))
        out.update(extra)
        return out

    def budget(self):
        t = self.book.d['totals']
        if self.used['tools'] >= self.lim['tools']:
            raise Limit('tools')
        if self.lim.get('total_tools') is not None and t['tools'] >= self.lim['total_tools']:
            raise Limit('total_tools')

    def call(self, p, payload):
        if str(HERE.parent) not in sys.path:
            sys.path.append(str(HERE.parent))
        from history.store import recorded
        return recorded(self.db,self.sch.s,p.name,lambda req:self._dispatch(p,req),payload,
                        getattr(p.fn,'version',None) if callable(p.fn) else 'command:'+digest(list(p.fn)))

    def _dispatch(self, p, payload):
        self.budget()
        self.used['tools'] += 1
        self.book.d['totals']['tools'] += 1
        self.called.append(p.name)
        try:
            if callable(p.fn):
                out = p.fn(payload)
            else:
                env = dict(os.environ, OCS_RUNTIME_MODE=self.mode, PYTHONUTF8='1')
                q = subprocess.run(list(p.fn), input=canon(payload).encode('utf8'), stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, timeout=self.lim['timeout'], env=env)
                if q.returncode != 0:
                    raise ProviderError('退出码 {}：{}'.format(
                        q.returncode, q.stderr.decode('utf8', 'replace').strip()[-300:]))
                out = json.loads(q.stdout.decode('utf8'))
        except (Yield, Limit):
            raise
        except subprocess.TimeoutExpired:
            raise ProviderError('{} 超过 {} 秒未返回'.format(p.name, self.lim['timeout']))
        except Exception as e:  # 处理器是外部代码，任何失败都交回而不是让循环崩掉
            raise ProviderError('{} 失败：{}'.format(p.name, e))
        if not isinstance(out, dict):
            raise ProviderError(p.name + ' 的输出须为 JSON 对象')
        return out

    def ask(self, p, kind, payload):
        r, dropped = convert(kind, self.call(p, payload))
        self.note(p, dropped)
        return r, dropped

    def note(self, p, dropped):
        if dropped:
            self.dropped += ['{}:{}'.format(p.name, k) for k in dropped]

    def effect(self, ins):
        """调用会改动盘面的处理器。调用前记下意图，取得结果后先落盘再报回，保证中断后不会重做。"""
        kind, iid, d = ins['kind'], ins['id'], self.book.d
        if iid in d['results']:
            self.called.append('runtime:stored-result')
            return d['results'][iid]
        if iid in d['intents']:
            d['interrupted'][iid] = d['intents'][iid]
            self.called.append('runtime:interrupted')
            return dict(status='unclear', why='执行器调用在取得结果前中断（{}）。须核对原批次，不得重做'.format(
                d['intents'][iid].get('at')))
        p = self.pick(self.handlers.get(kind), kind, '没有登记 {} 的执行器'.format(kind))
        lock = self.gated(p, ins)
        if lock is None:
            return self.perform(p, ins)
        try:
            lock.__enter__()
        except Exception as e:  # 没有取得互斥，处理器还没有调用
            raise Yield('gate_busy', 'operator', handlers=[p.name], note='没有取得执行前的互斥，未执行：{}'.format(e))
        try:
            return self.perform(p, ins)
        finally:
            lock.__exit__(None, None, None)

    def gated(self, p, ins):
        """完整循环第一次调用落子处理器之前问一次宿主闸门 gate(payload)。本层只问结果，不判断该不该放行。返回

          None                         放行
          {reason, to[, note]}         不执行，按 handoff 交回，指令保持未办，也不记意图
          上下文管理器                  放行，调用处理器期间一直持有（例如同盘互斥）。进入时抛错按 gate_busy 交回

        已调用过处理器的不再问，先把原结果核清。临时换掉该类路由的调用（如 host_adapter.staff.execute_one）自带授权
        核对，不经过这里。gate 抛错或返回别的内容按 handler_failed 交回，同样没有执行。"""
        if p.gate is None or self.routes.get(ins['kind']) is not ROUTES[ins['kind']]:
            return None
        try:
            got = p.gate(self.payload(ins))
        except Exception as e:
            raise ProviderError('{} 的执行前闸门失败，未执行：{}'.format(p.name, e))
        if got is None or hasattr(got, '__enter__') and hasattr(got, '__exit__'):
            return got
        need(isinstance(got, dict) and set(got) <= {'reason', 'to', 'note'}
             and all(isinstance(got.get(k), str) and got[k] for k in ('reason', 'to')),
             '执行前闸门须返回 None、{reason, to, note} 或上下文管理器')
        raise Yield(got['reason'], got['to'], handlers=[p.name], note=got.get('note'))

    def perform(self, p, ins):
        """effect 的调用部分：记意图、调用、落盘结果。"""
        kind, iid, d = ins['kind'], ins['id'], self.book.d
        self.budget()
        d['intents'][iid] = dict(kind=kind, by=p.name, at=time.strftime('%Y-%m-%dT%H:%M:%S'),
                                 batch_sha=digest(ins['batch']) if ins.get('mode') == 'batch' else None)
        self.book.save()
        try:
            raw = self.call(p, self.payload(ins))
        except ProviderError as e:
            raw = dict(status='unclear', why='执行器失败，结果未知：' + str(e))
            d['interrupted'][iid] = d['intents'][iid]
        r, dropped = convert(kind, raw)
        self.note(p, dropped)
        d['results'][iid] = r
        self.book.save()
        return r

    # MODEL 的输入准备 -----------------------------------------------------
    def prepare(self, ins):
        """给一次模型调用备料。已备过的不重做。本层不调用模型。"""
        s = self.sch.s
        folder = self.work / ins['id']
        folder.mkdir(parents=True, exist_ok=True)
        out = wire.order(self.sch, ins) if self.linked and s['links'].get('work') else dict(
            folder=str(folder), files={})
        target = folder / 'packet.json'
        if not target.exists():
            focus = ins.get('focus')
            if focus == 'pending':
                subject = s['pending']
            elif focus in s['items']:
                subject = {k: v for k, v in s['items'][focus].items() if k not in scheduler.ITEM_GUARDED}
            else:
                subject = s['plans'].get(focus)
            q = ins['question']
            wire.write(target, dict(
                id=ins['id'], level=ins['level'], profile=ins['profile'], focus=focus, reason=ins['reason'],
                grounds=ins['grounds'], changed=ins['changed'], new_evidence=ins['new_evidence'],
                remaining=ins['remaining'], facts=q['facts'], evidence=q['evidence'], subject=subject,
                escalations=ins['escalations'], rulings=ins['rulings'], cache_review=ins.get('cache_review'),
                clock=ins['clock'], snapshot=ins['snapshot'], mode=self.mode,
                reply=dict(accepts=sorted(scheduler.ALLOW['MODEL']), hint=HINT['MODEL'],
                           refused=['check', 'facts', 'events', 'plans', 'verified'])))
        out['files']['packet'] = str(target)
        if getattr(self, 'legal', None) and ins['level'] == 'L1':
            out['files']['legal'] = str(self.legal(self.payload(ins), folder))
        return out

    def archive(self, ins, settle):
        """游戏回合末归档：调度状态、决策账摘要和日志。只写工作目录。"""
        s = self.sch.s
        folder = self.work / 'archive'
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / 'T{}.json'.format(ins['clock']['turn'])
        tmp = Path(str(path) + '.tmp')
        tmp.write_text(json.dumps(dict(
            game=s['game'], side=s['side'], branch=s['branch'], mode=self.mode, turn=ins['clock']['turn'],
            snapshot=s['snapshot'], settle=settle, status=self.sch.status(),
            open_items={k: i['status'] for k, i in s['items'].items() if i['status'] in scheduler.OPEN_ITEM},
            ledger=self.sch.ledger.summary(), journal=self.sch.journal(500)), ensure_ascii=False, indent=1), 'utf8')
        os.replace(str(tmp), str(path))
        return path

    # 循环 -------------------------------------------------------------
    def view(self):
        st = self.sch.status()
        return {k: v for k, v in st.items() if k not in ('seq', 'open')}

    def over(self, t0):
        lim, t = self.lim, self.book.d['totals']
        spent = self.clock() - t0
        for name, used in (('steps', self.used['steps']), ('seconds', spent), ('tools', self.used['tools']),
                           ('total_steps', t['steps']), ('total_seconds', t['seconds'] + spent),
                           ('total_tools', t['tools'])):
            if lim.get(name) is not None and used >= lim[name]:
                return name
        return None

    def back(self, state, reason, t0, **extra):
        d = self.book.d
        spent = max(0, self.clock() - t0)
        d['totals']['seconds'] = round(d['totals']['seconds'] + spent, 3)
        ins = extra.get('instruction')
        out = dict(state=state, reason=reason, mode=self.mode)
        out.update({k: v for k, v in extra.items() if v is not None})
        if ins and state == 'handoff':
            out['expects'] = dict(accepts=sorted(scheduler.ALLOW[ins['kind']]),
                                  hint=WAIT_HINT.get(ins.get('choice'), '报 decision') if ins['kind'] == 'WAIT'
                                  else HINT.get(ins['kind']))
        out.update(steps=self.trace, usage=dict(steps=self.used['steps'], tools=self.used['tools'],
                                                seconds=round(spent, 3)), status=self.sch.status())
        d['last'] = dict(state=state, reason=reason, to=extra.get('to'), instruction=ins and ins['id'],
                         kind=ins and ins['kind'], at=time.strftime('%Y-%m-%dT%H:%M:%S'))
        d['log'] = (d['log'] + self.trace)[-50:]
        self.book.save()
        return out

    def run(self, **limits):
        """连续自动运行，直到真正的决策点、限额、停滞或暂停。返回交回原因和当前指令。"""
        self.book.lock()
        try:
            self.sch.load()  # 别的进程可能已经推进了对局
            return self.loop(limits)
        finally:
            self.book.unlock()

    def reread(self):
        """取得运行锁之后、办理之前调用。别的进程改过运行记录时改用它的：其中没有了结的执行意图和未报回的结果，由 effect
        按中断或已有结果处理，不会再调用执行器；其余计数也接着它的算，不拿旧的覆盖。没有别人改过时不起作用。"""
        if self.book.refresh():
            d = self.book.d
            need(d['mode'] in (None, self.mode), '运行记录已由另一进程改为 {}，与本次的 {} 不符'.format(d['mode'], self.mode))
            d['mode'] = self.mode

    def loop(self, limits=None):
        """须持有运行锁。run、submit 和自带授权的单步执行（host_adapter.staff.execute_one）都从这里走。"""
        self.reread()
        self.lim = dict(self.limits)
        self.lim.update({k: v for k, v in (limits or {}).items() if v is not None})
        need(set(self.lim) <= set(LIMITS), '限额只有 ' + '、'.join(sorted(LIMITS)))
        d = self.book.d
        self.used, self.trace = dict(steps=0, tools=0), []
        d['totals']['runs'] += 1
        t0 = self.clock()
        while True:
            p = self.book.paused()
            if p:
                return self.back('paused', p.get('reason'), t0, paused=p)
            hit = self.over(t0)
            if hit:
                return self.back('limit', hit, t0, instruction=self.sch.s['open'])
            if d['idle'] >= self.lim['idle']:
                return self.stall(t0, self.sch.s['open'], '连续 {} 步没有任何进展'.format(d['idle']))
            try:
                live = wire.sync(self.sch) if self.linked else None
                ins = self.sch.next()
            except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError) as e:
                return self.back('error', 'fetch_failed', t0, error=str(e))
            warn = live.get('warnings') if live else None
            sig = digest([self.view(), {k: v for k, v in ins.items() if k != 'id'}])
            if d['seen'].get(sig, 0) >= self.lim['repeat']:
                return self.stall(t0, ins, '同一状态下的同一条指令已办过 {} 次'.format(d['seen'][sig]))
            d['seen'][sig] = d['seen'].get(sig, 0) + 1
            self.called, self.dropped = [], []
            route = self.routes.get(ins['kind'])
            try:
                if not route:
                    raise Yield('no_handler', 'operator', note='路由表里没有 {} 的处理器'.format(ins['kind']))
                raw = route(self, ins, live)
                report, dropped = convert(ins['kind'], raw)
                self.dropped += dropped
            except Yield as y:
                d['seen'][sig] -= 1
                return self.back('handoff', y.reason, t0, to=y.to, instruction=ins, warnings=warn, **y.extra)
            except Limit as e:
                d['seen'][sig] -= 1
                return self.back('limit', str(e), t0, instruction=ins)
            except (ProviderError, ValueError, KeyError, TypeError, OSError) as e:
                d['seen'][sig] -= 1
                return self.back('error', 'handler_failed', t0, to='operator', instruction=ins, error=str(e),
                                 handled_by=self.called)
            before, snap = self.view(), self.sch.s['snapshot']
            try:
                self.sch.report(dict(report, id=ins['id']))
            except (ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as e:
                return self.back('error', 'report_rejected', t0, to='operator', instruction=ins, error=str(e),
                                 report=report, handled_by=self.called)
            d['intents'].pop(ins['id'], None)
            d['results'].pop(ins['id'], None)
            if ins['kind'] == 'RECOVER':
                d['interrupted'].pop(ins['frozen']['instruction']['id'], None)
            self.used['steps'] += 1
            d['totals']['steps'] += 1
            d['idle'] = d['idle'] + 1 if self.view() == before else 0
            step = dict(id=ins['id'], kind=ins['kind'], by=self.called, status=report.get('status'))
            if self.dropped:
                step['dropped'] = sorted(set(self.dropped))
            self.trace.append(step)
            self.book.save()
            if ins['kind'] in RECEIPTS and report.get('source'):
                try:
                    seq = wire.after_receipt(self.sch, snap, report['source'])
                except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as e:
                    return self.back('error', 'memory_sync_failed', t0, to='operator', error=str(e))
                if seq is not None:
                    step['memory_seq'] = seq
            try:
                hit = self.after_report(ins, report, snap)
            except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as e:
                return self.back('error', 'impact_failed', t0, to='operator', error=str(e))
            if hit:
                step['impact'] = hit

    def stall(self, t0, ins, why):
        """停滞：停下并置为暂停，须由 resume 明确恢复。"""
        recent = [dict(id=x['id'], kind=x['kind'], status=x.get('status')) for x in
                  (self.book.d['log'] + self.trace)[-8:]]
        p = self.book.pause('停滞：' + why)
        return self.back('stalled', why, t0, to='operator', instruction=ins, recent=recent, paused=p)

    # 提交答复 -----------------------------------------------------------
    def submit(self, reply, run=True, l3=None, **limits):
        """提交交回指令的答复：模型的提案、玩家或对手的决定、玩家手动执行的回执，或没有处理器的指令的结果。
        字段不在该类指令白名单内时整条拒收，指令保持未办。l3 给出方向台 L3 答复文件时走方向台校验。"""
        self.book.lock()
        try:
            self.sch.load()
            self.reread()
            ins = self.sch.s['open']
            need(ins, '没有等待中的指令，先 run')
            kind = ins['kind']
            snap = self.sch.s['snapshot']
            out = dict(state='accepted', instruction=dict(id=ins['id'], kind=kind))
            try:
                if l3 is not None:
                    need(kind == 'MODEL' and ins['level'] == 'L3', '当前指令不是划定 L3')
                    res = wire.report_l3(self.sch, l3)
                    out['l3'] = res
                    if not res.get('accepted'):
                        out['state'] = 'refused'
                else:
                    need(isinstance(reply, dict), '答复须为 JSON 对象')
                    need(reply.get('id', ins['id']) == ins['id'], '答复与当前指令不符，当前是 ' + ins['id'])
                    extra = sorted(set(reply) - scheduler.ALLOW[kind] - {'id'})
                    if extra:
                        return dict(state='rejected', instruction=ins, fields=extra,
                                    accepts=sorted(scheduler.ALLOW[kind]),
                                    error=kind + ' 的结果不接受这些字段：' + '、'.join(extra))
                    out['woke'] = self.sch.report(dict(reply, id=ins['id']))['woke']
            except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError) as e:
                return dict(state='rejected', instruction=ins, error=str(e))
            d = self.book.d
            d['seen'], d['idle'] = {}, 0  # 外部给了新输入，停滞计数重新开始
            d['intents'].pop(ins['id'], None)
            d['results'].pop(ins['id'], None)
            if kind == 'RECOVER':
                d['interrupted'].pop(ins['frozen']['instruction']['id'], None)
            d['log'] = (d['log'] + [dict(id=ins['id'], kind=kind, by=['submit'],
                                         fields=sorted(k for k in (reply or {}) if k not in ('token', 'id')))])[-50:]
            self.book.save()
            if kind in RECEIPTS and isinstance(reply, dict) and reply.get('source'):
                out['memory_seq'] = wire.after_receipt(self.sch, snap, reply['source'])
            try:
                hit = self.after_report(ins, reply if isinstance(reply, dict) else {}, snap)
            except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as e:
                out['impact'] = dict(state='failed', error=str(e))
                return out
            if hit:
                out['impact'] = hit
            if run:
                out['next'] = self.loop(limits)
            return out
        finally:
            self.book.unlock()

    # 状态、暂停与恢复 ------------------------------------------------------
    def auto(self, ins):
        """这条指令本层能不能自动办。只看登记情况，不调用处理器。"""
        kind = ins['kind']
        if kind in ('MODEL', 'WAIT', 'STOP') or ins.get('by') == 'player' or kind not in self.routes:
            return False
        if self.routes[kind] is not ROUTES.get(kind):
            return True
        if kind == 'VALIDATE':
            return bool(self.linked or self.providers(kind))
        if kind == 'TOOL':
            return bool(self.tools.get(ins.get('tool')) and self.usable(self.tools[ins['tool']]))
        if kind == 'CLOSE':
            return bool(self.providers(kind) or 'close-state' in self.builtin)
        if kind == 'ADVANCE':
            return bool(self.providers(kind) or 'advance-clock' in self.builtin)
        if kind == 'RECOVER':
            src = (ins['frozen'].get('receipt') or {}).get('source')
            return bool(self.providers(kind) or src and self.sch.tool('receipt'))
        return bool(self.providers(kind))

    def status(self):
        d = self.book.d
        ins = self.sch.s['open']
        return dict(scheduler=self.sch.status(), runtime=dict(
            mode=self.mode, paused=self.book.paused(), running=self.book.holder(), last=d['last'],
            totals=d['totals'], limits=self.limits, idle=d['idle'],
            routes=sorted(self.routes), builtin=sorted(self.builtin),
            handlers={k: ['{} [{}]'.format(p.name, p.effect or 'undeclared') for p in v]
                      for k, v in sorted(self.handlers.items())},
            tools={k: p.effect for k, p in sorted(self.tools.items())},
            unfinished_calls=sorted(set(d['intents']) - set(d['results'])),
            unreported_results=sorted(d['results']),
            open=ins and dict(id=ins['id'], kind=ins['kind'], auto=self.auto(ins)), log=d['log'][-10:]))

    def resume(self, reset_budget=False):
        """解除暂停，清空停滞计数。写回前先取锁重读，否则旧的内存记录会抹掉别的进程留下的执行意图。
        另一个进程正在运行时只解除暂停：运行记录由它写，这里写了也会被它覆盖。"""
        self.book.unpause()
        own = not self.book.mine
        try:
            if own:
                self.book.lock()
        except ValueError:
            return
        try:
            self.reread()
            d = self.book.d
            d['seen'], d['idle'] = {}, 0
            if reset_budget:
                d['totals'] = dict(runs=0, steps=0, tools=0, seconds=0)
            self.book.save()
        finally:
            if own:
                self.book.unlock()


# 高级调用协议 ------------------------------------------------------------
def start(db, config=None, memory=None, plan=None, turn=None, work=None, trial=False, native=True):
    """建立对局并写下自动运行层的配置（config 里的 runtime 字段）。不运行。"""
    db = Path(db)
    need(not db.exists(), '文件已存在，换一个文件名')
    cfg = dict(config or {})
    rt = dict(cfg.pop('runtime', {}) or {})
    need(set(rt) <= {'mode', 'handlers', 'tools', 'builtin', 'limits'},
         'runtime 配置只有 mode、handlers、tools、builtin、limits')
    need(rt.get('mode') in (None, 'trial', 'live'), 'mode 取 trial 或 live')
    need(not (trial and rt.get('mode') == 'live'), '--trial 与 runtime.mode 为 live 矛盾')
    need(set(rt.get('limits', {})) <= set(LIMITS), '限额只有 ' + '、'.join(sorted(LIMITS)))
    need(set(rt.get('builtin', [])) <= set(BUILTIN), '内置处理器只有 ' + '、'.join(BUILTIN))
    for kind, spec in rt.get('handlers', {}).items():
        need(kind in KINDS + ('ARCHIVE',), '未知的指令类型 ' + str(kind))
        need(all(p.effect for p in providers(kind, spec)),
             '{} 处理器须声明 effect（正式运行 write，模拟运行 sim）'.format(kind))
    for name, spec in rt.get('tools', {}).items():
        provider('TOOL', spec)
    if memory or plan:
        wire.link(db, cfg, memory, plan, turn, work, trial, native)
    else:
        need(cfg, '没有接记忆库或方向台时须给出对局配置')
        if trial:
            rt['mode'] = 'trial'
        if turn is not None:
            cfg.setdefault('clock', {})['turn'] = turn
        s = scheduler.Scheduler(db)
        try:
            s.init(cfg)
        finally:
            s.db.close()
    book = Book(db)
    book.d['config'] = rt
    book.d['mode'] = 'trial' if trial else rt.get('mode') or 'live'
    book.save()
    return status(db)


def using(db, fn, **kw):
    rt = Runtime(db, **kw)
    try:
        return fn(rt)
    finally:
        rt.close()


def run(db, **limits):
    return using(db, lambda rt: rt.run(**limits))


def submit(db, reply=None, run=True, l3=None, **limits):
    return using(db, lambda rt: rt.submit(reply, run=run, l3=l3, **limits))


def status(db):
    return using(db, lambda rt: rt.status())


def pause(db, reason=None):
    """请求暂停。正在运行的进程办完手上这条指令后停下。"""
    need(Path(db).is_file(), '找不到对局文件')
    return dict(paused=Book(db).pause(reason))


def resume(db, run=False, reset_budget=False, **limits):
    """解除暂停并清空停滞计数。run 为真时接着运行。"""
    def go(rt):
        rt.resume(reset_budget)
        return rt.run(**limits) if run else rt.status()
    return using(db, go)


def main(argv=None):
    p = argparse.ArgumentParser(description='OCS 自动运行层：start、run、submit、status、pause、resume')
    sub = p.add_subparsers(dest='cmd')

    def command(name):
        c = sub.add_parser(name)
        c.add_argument('db', type=Path)
        return c

    def budget(c):
        for name in ('steps', 'tools'):
            c.add_argument('--' + name, type=int)
        c.add_argument('--seconds', type=float)
    c = command('start')
    c.add_argument('--config', type=Path, help='对局配置，字段见 README；runtime 字段是自动运行层的配置')
    c.add_argument('--memory', type=Path)
    c.add_argument('--plan', type=Path)
    c.add_argument('--turn', type=int)
    c.add_argument('--work', type=Path)
    c.add_argument('--trial', action='store_true', help='模拟运行：不调用会改动盘面的处理器')
    c.add_argument('--no-native', action='store_true')
    c.add_argument('--startup', type=Path, help='已完成启动阶段的项目目录')
    budget(command('run'))
    c = command('submit')
    c.add_argument('reply', type=Path)
    c.add_argument('--l3', action='store_true', help='reply 是方向台的 L3 答复文件')
    c.add_argument('--no-run', action='store_true', help='提交后不接着运行')
    budget(c)
    command('status')
    command('pause').add_argument('--reason')
    c = command('resume')
    c.add_argument('--run', action='store_true')
    c.add_argument('--reset-budget', action='store_true', help='清零累计用量')
    budget(c)
    a = p.parse_args(argv)
    if not a.cmd:
        p.error('请选择命令')
    return dispatch(a)


def dispatch(a):
    lim = {k: getattr(a, k, None) for k in ('steps', 'seconds', 'tools')}
    if a.cmd == 'start':
        cfg = wire.read(a.config) if a.config else None
        if getattr(a, 'startup', None):
            cfg = dict(cfg or {}, startup=str(a.startup))
        return start(a.db, cfg, a.memory, a.plan, a.turn, a.work,
                     a.trial, not a.no_native)
    need(a.db.is_file(), '找不到对局文件')
    if a.cmd == 'run':
        return run(a.db, **lim)
    if a.cmd == 'submit':
        if a.l3:
            return submit(a.db, run=not a.no_run, l3=a.reply, **lim)
        return submit(a.db, wire.read(a.reply), run=not a.no_run, **lim)
    if a.cmd == 'status':
        return status(a.db)
    if a.cmd == 'pause':
        return pause(a.db, a.reason)
    if a.cmd == 'resume':
        return resume(a.db, run=a.run, reset_budget=a.reset_budget, **lim)


if __name__ == '__main__':
    try:
        out = main()
        sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=2) + '\n').encode('utf8'))
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError) as e:
        sys.stderr.buffer.write((json.dumps({'error': str(e)}, ensure_ascii=False) + '\n').encode('utf8'))
        sys.exit(2)
