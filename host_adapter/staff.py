"""One explicitly scoped consultation, or one already approved execution."""
from copy import deepcopy

from history.index import read_loop
from loop.ledger import Ledger
from loop.runtime import ROUTES, Yield
from model import brief, core
from model.core import digest, need
from .catalog import Catalog
from .seat import check_session, startup_for


class Consultation:
    """Read-only towards the game. Use an independent attempt log for repeated questions."""
    def __init__(self, db, role, level, focus, objective, watch, calls, tools=(), tool_calls=0,
                 levels=(), rules='OCS 4.3'):
        need(role == 'director', '局部参谋入口仅限主导者')
        self.roles, self.policy = core.roles(), core.policy()
        self.levels = {level} | set(levels)
        need(self.levels <= set(self.roles['rank']), '未知参谋层级')
        need(focus and objective and type(calls) is int and calls >= 0
             and type(tool_calls) is int and tool_calls >= 0, '需给出目标、范围和调用上限')
        self.db, self.level, self.focus, self.objective = db, level, focus, objective
        self.watch = tuple(sorted(set(watch)))
        self.catalog = Catalog(names=tools, rules=rules)
        self.calls, self.tool_calls, self.closed = calls, tool_calls, False
        self.state = read_loop(db)['state']
        need(self.state and all(w in self.state['facts'] for w in self.watch), '缺少所需事实')
        self.startup = startup_for(self.state)
        self.results = []
        self.asked = set()

    def _view(self, level):
        need(not self.closed and level in self.levels, '本次授权已结束或层级越界')
        now = read_loop(self.db)['state']
        need(now == self.state, '正式局面已变化，结束本次分析')
        # Catalog needs a level. This local projection is never handed back to Runtime.
        return dict(now, permission='plan_only', open=dict(kind='MODEL', level=level))

    def _tools(self, view):
        return self.catalog.project(view, self.roles, self.policy)

    def query(self, name, args, level=None):
        view = self._view(level or self.level)
        key = digest([name, args])
        need(self.tool_calls > 0 and key not in self.asked, '工具额度不足或重复查询')
        self.tool_calls -= 1
        self.asked.add(key)
        value = self.catalog.query(view, self.roles, self.policy, dict(tools=self._tools(view)), name, args)
        self._view(level or self.level)
        self.results.append(dict(tool=name, args=deepcopy(args), result=deepcopy(value)))
        return value

    def consult(self, respond):
        """respond sees only the scoped question and may return advice, a query, or a level request."""
        level = self.level
        try:
            while True:
                s = self._view(level)
                if self.calls <= 0:
                    return dict(state='limit', reason='calls')
                facts = {k: s['facts'][k] for k in self.watch}
                packet = dict(level=level, focus=self.focus, objective=self.objective, facts=facts,
                              role=self.roles['levels'][level]['decides'], side=s['side'], clock=s['clock'],
                              tools=[t['name'] for t in self._tools(s)] if self.tool_calls else [],
                              results=self.results, remaining=self.calls, tool_calls=self.tool_calls)
                need(brief.public(packet, s['side'], s['clock']), '参谋输入越过可见范围')
                ident = dict(game=s['game'], side=s['side'], branch=s['branch'], lineage=self.focus,
                             item=digest([level, self.objective]), point='T{turn}/{sop}'.format(**s['clock']))
                # Log before dispatch. A crash or new conversation does not grant another identical call.
                basis = dict(facts, **{'_queries': digest(self.results)})
                book = Ledger(str(self.db) + '.staff.sqlite')
                try:
                    with book.tx():
                        gate = book.ask(ident, basis, affects=[self.focus])
                        if not gate['allow']:
                            return dict(state='held', reason=gate['reason'])
                        book.record(ident, 'waiting', facts=basis, affects=[self.focus], level=level,
                                    budget=core.limits(self.policy, level)['requests'])
                finally:
                    book.db.close()
                self.calls -= 1
                reply = respond(deepcopy(packet))
                self._view(level)
                need(isinstance(reply, dict) and brief.public(reply, s['side'], s['clock']), '建议格式或视角不符')
                if set(reply) == {'query'}:
                    q = reply['query']
                    self.query(q['name'], q['args'], level)
                elif set(reply) == {'level', 'reason'}:
                    if reply['level'] not in self.levels:
                        return dict(state='recommendation', request=reply)
                    level = reply['level']
                else:
                    need(set(reply) == {'advice'} and isinstance(reply['advice'], str)
                         and reply['advice'].strip(), '分析只接收建议，不能发布计划或提交动作')
                    return dict(state='advice', level=level, advice=reply['advice'])
        finally:
            self.closed = True


def execute_one(rt, role, approved, authority, grant_id, session_root=None):
    """Consume exactly one already open EXECUTE/batch. Caller supplies the user-approved full instruction."""
    need(role == 'director' and authority.rt is rt and approved.get('kind') == 'EXECUTE' and approved.get('mode') == 'batch'
         and approved.get('by') == 'executor' and approved.get('batch'), '仅允许单个已授权执行批次')
    approved = deepcopy(approved)
    routes = rt.routes

    def check():
        s = rt.sch.s
        need(s['open'] == approved and s['snapshot'] == approved['snapshot'] and s['clock'] == approved['clock']
             and s['permission'] == 'execute' and not s['pending'] and not s['stopped'] and not s['frozen']
             and not s.get('control') and not s['confirm'] and not rt.book.paused(), '授权、指令或盘面已变化')
        item = s['items'][approved['item']]
        need(item.get('cleared') and item.get('batch') == approved['batch']
             and rt.sch.actor() == s['side'], '批次未核准或当前行动权不符')
        check_session(rt, session_root)

    def exact(runtime, ins, live):
        if ins != approved:
            raise Yield('authorization_changed', 'player')
        check()
        rt.pick(rt.handlers.get('EXECUTE'), 'EXECUTE', '未配置执行器')
        rt.budget()
        authority.reserve(grant_id, ins)
        check()
        return ROUTES['EXECUTE'](runtime, ins, live)

    rt.book.lock()
    try:
        rt.sch.load()
        check()
        startup_for(rt.sch.s)
        need(rt.limits['steps'] is None or rt.limits['steps'] > 0, '没有可用步骤')
        rt.routes = dict(EXECUTE=exact)
        out = rt.loop(dict(steps=1))
        if out['steps'] and out['state'] == 'limit' and out['reason'] == 'steps':
            s = rt.sch.s
            return dict(state='returned', instruction=approved['id'], receipt=out['steps'][0]['status'],
                        snapshot=s['snapshot'], frozen=bool(s['frozen']), pending=bool(s['pending']),
                        confirmation=bool(s['confirm']))
        return out
    finally:
        rt.routes = routes
        rt.book.unlock()
