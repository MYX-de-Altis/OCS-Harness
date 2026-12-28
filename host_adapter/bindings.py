"""Explicit Runtime bindings. The caller owns Gate and its credentials."""
import contextlib
import json
import os
import time
from pathlib import Path

from loop.runtime import Runtime, wire
from model.core import need
from .observations import Supervision
from . import receipt_fill


class Writers:
    """经 Executor 写同一本执行账的登记，用来确认残留写入锁的主人已经退出。文件是 <执行账>.writer，不删除。

    落子和恢复期间持有这个文件上的操作系统锁，进程退出（含被杀、断电）由系统放开，不看进程号，也就没有进程号被重用的问题。
    取得锁之后、写入之前先记下自己，正常结束或抛错返回时划掉。所以持锁时文件里还留着的，都是写到一半就退出的。
    """
    LOCK_AT = 1 << 30                                   # 锁在内容之外的一个字节上，Windows 上不妨碍读写内容

    def __init__(self, path):
        self.path = str(path) + '.writer'

    def _lock(self, fd, on):
        if os.name == 'nt':
            import msvcrt
            os.lseek(fd, self.LOCK_AT, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK if on else msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB if on else fcntl.LOCK_UN)

    @staticmethod
    def _read(fd):
        os.lseek(fd, 0, os.SEEK_SET)
        raw, rows = b'', []
        while True:
            part = os.read(fd, 1 << 16)
            if not part:
                break
            raw += part
        for line in raw.split(b'\n'):
            try:
                row = json.loads(line.decode('utf8'))
            except ValueError:                          # 写到一半的行。缺了它只会认不出，不会错认
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    @staticmethod
    def _write(fd, rows):
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, b''.join(json.dumps(r).encode('utf8') + b'\n' for r in rows))
        os.fsync(fd)

    @contextlib.contextmanager
    def turn(self, instruction, holder):
        """登记一次写入。instruction 是原指令号，holder 是 Gate 写入锁里记的那个号。
        交出 left：写到一半就退出的登记。正有别的写入者或登记不了时交出 None，照常调用 Gate，由它的锁挡住。"""
        fd = rows = None
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_BINARY', 0))
            self._lock(fd, True)
            rows = self._read(fd)
            mine = dict(instruction=instruction, holder=holder, pid=os.getpid(), at=time.strftime('%Y-%m-%dT%H:%M:%S'))
            self._write(fd, rows + [mine])
        except OSError:
            if fd is not None:
                os.close(fd)                            # 关闭即放锁
            yield None
            return
        left = list(rows)
        try:
            yield left                                  # 调用方核清之后可以清空
        finally:
            try:
                self._write(fd, left)
                self._lock(fd, False)
            except OSError:                             # 多留一条登记无妨：残留锁的进程号和指令号都要对上才算
                pass
            os.close(fd)


class Executor:
    def __init__(self, gate, items=None):
        self.gate = gate
        self.writers = Writers(gate.reg.path)
        self.items = items

    def run(self, payload):
        g = self.gate
        i = payload['instruction']
        need(payload['mode'] == 'live' and payload['permission'] == 'execute', '执行未授权')
        need(g.ctx['side'] == payload['side'] and set(g.ctx['sides']) == set(payload['sides']),
             '执行席位不符')
        need(i['snapshot'] and i['snapshot'] == payload['status']['snapshot'], '执行读点不符')
        if i['kind'] == 'RECOVER':
            need(i['frozen']['instruction']['snapshot'] == i['snapshot'], '恢复起点不符')
            return self.recover(i)
        need(i['kind'] in ('EXECUTE', 'ADVANCE') and i['by'] == 'executor', '不支持的执行指令')
        need(g.reg.head() == i['snapshot'], '执行账与当前盘面不符，应先核对原批次')
        with self.writers.turn(i['id'], i['id']):
            return g.submit(i)

    def recover(self, ins):
        """原批次的恢复。能确认原写入进程已退出时向 Gate 声明 exited，由它清掉残留的锁并在原目录接着办；不能确认时
        不声明，残留的锁仍由 Gate 挡住，结果保持 unclear。"""
        orig = ins['frozen']['instruction']['id']
        with self.writers.turn(orig, ins['id']) as left:
            if not left or not self.exited(left, orig):
                return self.gate.recover(ins)
            out = self.gate.recover(ins, exited=True)
            left.clear()                                # 残留已由 Gate 清掉
            return out

    def exited(self, left, orig):
        """残留的写入锁或执行中标记，是不是 left 里某个已退出的写入者留下的。没有残留时也答否，不需要声明。

        调用时已占住登记，经 Executor 的写入都已停下，也不会有新的。锁须与登记的指令号、进程号都对上：gate.py 命令行、
        roles.commit.gate_hooks 等不经这里的写入者没有登记，它们留下的锁一律不认。"""
        reg = self.gate.reg
        try:
            lock = reg.lock_holder()
        except (OSError, ValueError):                   # 锁文件读不出内容，不知道是谁的
            return False
        if lock:
            return any((w.get('holder'), w.get('pid')) == (lock.get('holder'), lock.get('pid')) for w in left)
        marked = any((Path(seg['dir'] + '.journal') / 'active').exists() for row in reg.unfinished() for seg in row['plan'])
        return marked and any(w.get('instruction') == orig for w in left)

    def verify(self, payload):
        r, i = payload['receipt'], payload['instruction']
        if wire.by_player(i, r):                        # 玩家自己走的，没有批次目录；盘面靠手工段登记接回执行账
            return wire.player_receipt(r, self.gate.reg)
        verified = self.gate.verify(payload)
        if verified['status'] == 'confirmed':
            need(verified['start'] == payload['snapshot'] == i['snapshot'], '回执起点不符')
            need(Path(verified['source']).resolve() == Path(r['source']).resolve(), '回执来源不符')
            need(verified['snapshot'] == self.gate.reg.head() or    # 批次之后又登记了手工段：先把这份回执入账，再接手工段
                 any(m['start'] == verified['snapshot'] for m in self.gate.reg.manuals()), '回执与执行账终点不符')
            for key in ('start', 'snapshot', 'batch_sha', 'events', 'more', 'pending'):
                need(key not in r or r[key] == verified.get(key), '回执字段冲突 ' + key)
            if self.items is not None and i.get('item'):
                verified = receipt_fill.fill(self.gate.reg, verified, r, self.items(i['item']))
        return verified


def bind_startup(gate, ref):
    """把对局登记的启动交接包引用交给写入入口，参数单的 intent.options 由此现读本局已启用的可选规则
    （启动时经用户确认的加上用户中途声明的，见 ground_combat.from_package）。对局没有启动引用（仅模块测试）时不动，
    按没有启用任何可选规则处理；写入入口已有另一份包时拒绝。"""
    if not ref:
        return
    own = gate.ctx.get('startup')
    if own:
        need(own.get('seal') == ref.get('seal') and own.get('project')
             and Path(own['project']).resolve() == Path(ref['project']).resolve(),
             '写入入口的启动交接包与对局登记的不是同一份')
        return
    gate.ctx['startup'] = dict(project=ref['project'], seal=ref['seal'])


def runtime_for(db, gate=None, settlement=None, observe=None, handlers=None, checks=None,
                tools=None, advance=False, impact=None, **options):
    """Caller must register real enumerators and policies. Missing handlers use Runtime handoffs.

    impact：执行后观测。给 dict 时按 accept_loop.impact_source(rt, **impact) 接
    reader.read_save + 本回合计划 + 任务号映射；给可调用对象时原样交 Runtime.bind_impact。"""
    handlers, checks = dict(handlers or {}), dict(checks or {})
    if gate is not None:
        executor = Executor(gate)
        for kind in ['EXECUTE', 'RECOVER'] + (['ADVANCE'] if advance else []):
            need(kind not in handlers, '执行处理器重复 ' + kind)
            handlers[kind] = dict(fn=executor.run, name='vassal.gate.' + kind.lower(), effect='write')
        need('receipt' not in checks, '回执核验器重复')
        checks['receipt'] = executor.verify
    if settlement is not None:
        need('SETTLE' not in handlers, '结算器重复')
        handlers['SETTLE'] = settlement
    if observe is not None:
        need('supervise' not in checks, '监督器重复')
        checks['supervise'] = Supervision(observe)
    rt = Runtime(db, handlers=handlers, tools=tools, checks=checks, **options)
    rt.weather_gate = gate
    if gate is not None:
        executor.items = lambda iid: (rt.sch.s.get('items') or {}).get(iid)
    try:
        s = rt.sch.s
        if settlement is not None and s.get('startup'):
            need(settlement.rules_rev == s['startup']['binding']['rules_rev'], '胜负表的规则版本不符')
        for k in ('EXECUTE', 'ADVANCE', 'RECOVER'):
            need(len(rt.providers(k, quiet=True)) <= 1, '运行配置有冲突 ' + k)
        if gate is not None:
            need(rt.mode == 'live' and gate.ctx['side'] == s['side'] and set(gate.ctx['sides']) == set(s['sides']),
                 '正式执行器与模式或席位不符')
            for k in ('game', 'branch'):
                need(gate.ctx.get(k, s[k]) == s[k], '执行器作用域不符 ' + k)
            bind_startup(gate, s.get('startup'))
        if impact is not None:
            from .accept_loop import impact_source
            rt.bind_impact(impact_source(rt, **impact) if isinstance(impact, dict) else impact)
        return rt
    except Exception:
        rt.close()
        raise


def sync_confirmed(rt, gate, instruction):
    """After a crash, finish only missing memory segments from an already confirmed receipt."""
    rt.book.lock()
    try:
        rt.sch.load()
        s = rt.sch.s
        need(rt.mode == 'live' and not s['frozen'] and not s['confirm'] and s['links'].get('memory'),
             '无已确认且已绑定记忆的终盘')
        need(gate.ctx['side'] == s['side'] and gate.reg.head() == s['snapshot'], '席位或终盘不符')
        journal = rt.sch.journal(-1)
        i = next((r['body'] for r in journal if r['kind'] == 'instruction'
                  and r['body']['id'] == instruction), None)
        need(i and i['kind'] in ('EXECUTE', 'ADVANCE', 'RECOVER'), '没有原始执行指令')
        orig = i['frozen']['instruction'] if i['kind'] == 'RECOVER' else i
        receipt = next((r['body'] for r in journal if r['kind'] == 'report'
                        and r['body']['id'] == instruction), None)
        need(receipt and receipt.get('verified_by') and receipt['status'] == 'confirmed'
             and receipt.get('snapshot') == s['snapshot'], '缺少已核验的调度回执')
        checked = Executor(gate).verify(dict(instruction=orig, receipt=receipt, snapshot=orig['snapshot']))
        need(checked['status'] == 'confirmed' and set(checked['events']) <= set(s['seen_events']),
             '回执与已提交事件不符')
        row = gate.lookup(orig)
        need(row and row['status'] == 'published' and row['instruction'] == orig['id'], '找不到原发布记录')
        store, _, _, batch = wire.mem()
        path = s['links']['memory']
        m = store.get(path)
        need(m['viewer'] == s['side'] and m['scope'] == s['game'] + '/' + s['branch'], '记忆作用域不符')
        segments = [v for v in row['plan'] if v['status'] == 'published']
        heads = [orig['snapshot']] + [v['end'] for v in segments]
        need(heads[-1] == s['snapshot'] and m['snapshot'] in heads, '记忆与批次不连续')
        for seg in segments[heads.index(m['snapshot']):]:
            m = batch.sync(path, gate.reg.intact(seg['dir'], seg['end']), m['seq'])
        need(m['snapshot'] == s['snapshot'] and set(checked['events']) <= set(m['actions']), '记忆同步未完成')
        return m['seq']
    finally:
        rt.book.unlock()
