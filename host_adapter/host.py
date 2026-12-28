"""Single-writer host for an existing Runtime MODEL stop. No model or execution backend."""
import copy
import json
import math
import subprocess
import time

from history.store import Store
from model import brief, core, dialog, protocol
from model.core import need

from . import audit
from .catalog import Catalog, QueryRefused


class ModelHost:
    """One per Runtime. Only the host may supply parts, order, memory, or L3 files."""

    def __init__(self, runtime, catalog=None, policy=None, memory_reader=None, lessons=None):
        self.rt = runtime
        self.catalog = catalog if catalog is not None else Catalog()
        self.memory_reader = memory_reader
        self.lessons = lessons
        self.log = audit.ObservedUsage(str(runtime.db) + '.model.sqlite')
        self.store = Store(str(runtime.db) + '.history.sqlite')
        self.session = dialog.Session(self.log, core.roles(), policy or core.policy())
        self._send = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.log.close_db()
        self.store.close()

    def sync(self, did):
        return audit.sync(self.store, self.log, did)

    def _state(self, did=None):
        sch = self.rt.sch
        sch.load()
        state = sch.s
        ins = state.get('open') or {}
        need(ins.get('kind') == 'MODEL', '必须先停在 MODEL 指令')
        need(did is None or ins['id'] == did, '指令已变更')
        need(not state.get('frozen') and not state.get('stopped'), '对局已经冻结或停止')
        return state

    def _memory(self):
        return self.memory_reader() if self.memory_reader else None

    def _check(self, request):
        state = self._state(request['id'])
        need(not protocol.stale(request, state, self._memory()), '请求已过期或记忆读点无法核实')
        scope = request['scope']
        need(all(scope[k] == state.get(k) for k in
                 ('game', 'side', 'sides', 'branch', 'permission', 'module', 'scenario')),
             '请求作用域或权限变化')
        need(scope['trial'] == bool(state.get('links', {}).get('trial')), '模拟分支变化')
        need(request['instruction'] == state['open'], '原始 MODEL 指令有变化')
        return state

    def prepare(self, constraints, parts=(), fixed_ids=(), order=None, actor=None, max_chars=None):
        """Produce send, retry, tools, report, or suspend. Never send internal request paths."""
        self._send = None
        state = self._state()
        ins = state['open']
        did = ins['id']
        stage = self.session.stage(did)
        if stage == 'awaiting_reply':
            pending = self.log.calls(did, 'request')[-1]
            return dict(action='awaiting_reply', decision=did, call=pending['n'])
        if stage != 'new':
            self._check(self.log.decision(did)['request'])
        if stage == 'ready_to_report':
            return dict(action='report', decision=did)
        if stage == 'tools_pending':
            return dict(action='tools', decision=did)
        self.session.catalog = self.catalog.project(state, self.session.roles, self.session.pol)
        expected = (state.get('pending') or {}).get('actor') or self.rt.sch.actor()
        need(actor is None or expected is None or actor == expected, '行动方与当前时点不符')
        actor = expected if actor is None else actor
        need(actor in state['sides'], '行动方未确定，须由宿主按本局规则提供')
        parts = list(parts)
        need(all(p['section'] != 'T1' for p in parts), 'T1 由当前指令生成')
        if self.lessons:
            need(all(p['section'] != 'T6' for p in parts), '启用经验检索时不能再手填 T6')
            parts.extend(self.lessons.parts(state))
        t1 = brief.task_part(dict(instruction=ins, scope=state,
                                  read_point=dict(snapshot=state['snapshot'])),
                             actor, constraints, 'instruction:' + did)
        cfg = dict(parts=[t1] + parts, fixed_ids=list(fixed_ids))
        if max_chars is not None:
            cfg['max_chars'] = max_chars
        if order is None:
            order = self.rt.prepare(ins)
        result = self.session.prepare(ins, state, cfg, order=order, memory=self._memory())
        if result['action'] == 'send':
            req = result['request']
            self._check(req)
            # Session caches the first catalog; never re-offer revoked permissions on retry.
            current = {t['name'] for t in self.session.catalog}
            need(all(t['name'] in current for t in req['tools']), '工具授权已变化，须重建请求')
            self._send = copy.deepcopy(result)
            return dict(action='send', decision=did, text=result['brief']['text'],
                        read_point=req['read_point']['digest'], tools=[t['name'] for t in req['tools']])
        return result

    def sent(self, decision):
        """At actual dispatch, record the exact payload staged by prepare."""
        prepared = self._send
        need(prepared and prepared['decision'] == decision, '本轮没有可发送的请求')
        state = self._check(prepared['request'])
        current = {t['name'] for t in self.catalog.project(state, self.session.roles, self.session.pol)}
        need(all(t['name'] in current for t in prepared['request']['tools']), '工具授权已变化')
        self._send = None
        return self.session.sent(prepared['request'], prepared['brief'])

    def _call(self, n):
        c = self.log.call(n)
        need(c['kind'] == 'request' and c['status'] == 'open', '本次请求已结束或不是模型请求')
        return c

    def receive(self, n, raw, tokens_in=None, tokens_out=None, seconds=None):
        c = self._call(n)
        need(all(x is None or type(x) is int and x >= 0 for x in (tokens_in, tokens_out)),
             'Token 必须为非负整数或未测')
        need(seconds is None or type(seconds) in (int, float) and math.isfinite(seconds)
             and seconds >= 0, '耗时必须为非负有限秒数')
        state = self._check(c['detail']['request'])
        # Even a rejected query can end up in Session's persistent detail field.
        # Route non-public replies through the existing repair path without storing them.
        parsed, _ = protocol.parse(raw)
        if parsed is not None and not brief.public(parsed, state['side'], state['clock']):
            raw = ''
        out = self.session.received(n, raw, state, tokens_in, tokens_out, seconds, self._memory())
        self.sync(c['decision'])
        return out

    def failed(self, n, reason='interrupted'):
        c = self._call(n)
        out = self.session.failed(n, reason)
        self.sync(c['decision'])
        return out

    def queries(self, did):
        """Run only persisted, authorized queries. No names or arguments accepted from callers."""
        self._state(did)
        reqs = self.log.calls(did, 'request')
        need(reqs and reqs[-1]['status'] == 'query', '没有待处理的查询轮次')
        request = reqs[-1]['detail']['request']
        completed = []
        for c in self.log.calls(did, 'tool'):
            if c['status'] != 'open':
                continue
            state = self._check(request)
            started = time.monotonic()
            try:
                value = self.catalog.query(state, self.session.roles, self.session.pol, request,
                                           c['name'], c['detail']['args'])
            except QueryRefused as exc:
                self.log.end(c['n'], 'refused', detail=dict(refused=str(exc)))
                continue
            except (TimeoutError, subprocess.TimeoutExpired) as exc:
                self._tool_timeout(c['n'], exc, time.monotonic() - started)
            except ValueError as exc:
                if 'E_TIMEOUT' in str(exc):
                    self._tool_timeout(c['n'], exc, time.monotonic() - started)
                else:
                    self.session.tool_result(c['n'], error=str(exc), seconds=time.monotonic() - started)
            else:
                self.session.tool_result(c['n'], result=value, seconds=time.monotonic() - started)
            completed.append(c['n'])
        self.sync(did)
        return completed

    def _tool_timeout(self, n, exc, seconds):
        """a timed-out query is a finished, failed call. The error goes back to the model; the
        elapsed time is real and is metered once, flagged timeout so it is not read as a normal error."""
        self.log.end(n, 'error', seconds=seconds, result=dict(error='timeout: ' + (str(exc) or type(exc).__name__)),
                     detail=dict(timeout=True))

    def submit(self, did, l3=None):
        """Submit the persisted final only. On restart confirm a matching journal row first."""
        d = self.log.decision(did)
        need(d is not None, '没有对应决策')
        if d['closed'] is not None:
            need(d['outcome'] == 'reported', '这条指令已经撤回')
            self.sync(did)
            return dict(action='closed', decision=did, duplicate=True)
        call = self.session.ready(did)
        need(call, '没有经验证的最终答复')
        req = call['detail']['request']
        report = call['detail']['report']
        self.rt.sch.load()
        current = self.rt.sch.s.get('open') or {}
        if current.get('id') != did:
            # A crash can occur between the scheduler commit and Session.reported.
            # Do not infer acceptance just because the scheduler has moved on.
            found = False
            for (raw,) in self.rt.sch.db.execute("select body from journal where kind='report' order by n desc"):
                saved = json.loads(raw)
                if saved.get('id') == did:
                    found = all(k in saved and saved[k] == v for k, v in report.items())
                    break
            need(found, '找不到一致的收件记录，不能补记为成功')
        else:
            state = self._check(req)
            board = (req['role']['level'] == 'L3' and state.get('links', {}).get('plan')
                     and 'proposal' in report)
            need(bool(board) == (l3 is not None), '已绑定方向台的 L3 方案必须使用专用答复文件')
            if board:
                need(core.read(l3) == report['proposal'], '方向台文件与已核验的 L3 方案不一致')
                need(set(report) <= {'id', 'proposal', 'candidate'}, '方向台专用入口不接受附加裁决')
            result = self.rt.submit(copy.deepcopy(report), run=False, l3=l3)
            if result['state'] != 'accepted':
                return self.session.reported(did, accepted=False, note=result['state'])
        closed = self.session.reported(did)
        self.sync(did)
        return closed
