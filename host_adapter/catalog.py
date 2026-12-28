"""Bridge Registry → model.toolset. Expose only explicitly reviewed parameter-only calls."""
import json

from model import brief, protocol, toolset
from model.core import need
from tools import Registry, call

CALCULATORS = ('analysis.calculate', 'analysis.evaluate', 'turn.calc', 'turn.probability')


class QueryRefused(ValueError):
    """A request denied before the registry was called."""


class Catalog:
    def __init__(self, registry=None, names=CALCULATORS, rules='OCS 4.3'):
        self.registry = registry if registry is not None else Registry()
        self.names = frozenset(names)
        need(self.names <= set(CALCULATORS), '只允许已经审查的纯参数计算器')
        need(bool(rules), '必须指定本局规则')
        self.rules = rules

    def context(self, state):
        ins = state['open']
        need(ins and ins['kind'] == 'MODEL', '当前指令不是 MODEL')
        sop = state['clock']['sop']
        row = state['sop'][sop]
        need(int(row['sop']) == sop, '时序表索引不符')
        return dict(role='model', level=ins['level'], permission=state['permission'],
                    segment=row['segment'], sop=sop, module=state.get('module'), rules=self.rules)

    def inventory(self, runtime, roles, policy):
        """Distinguish discovery, MODEL eligibility, runtime tools, handlers and hooks."""
        runtime.sch.load()
        state = runtime.sch.s
        ctx = self.context(state)
        offered = {t['name'] for t in self.project(state, roles, policy)}
        excluded = {}
        for name, spec in self.registry.tools.items():
            if name not in offered:
                reasons = self.registry.why_not(spec, callable_only=True, side_effect='compute', **ctx)
                excluded[name] = reasons or ['host_policy']
        checks = set(runtime.sch.tools) | set(state.get('tools', {}))
        return dict(registered=sorted(self.registry.tools), offered=sorted(offered), excluded=excluded,
                    tool_bindings=sorted(k for k, v in runtime.tools.items() if runtime.usable(v)),
                    handlers={k: [p.name for p in runtime.providers(k)] for k in runtime.handlers},
                    checks=sorted(checks), mode=runtime.mode, decision=state['open']['id'])

    def project(self, state, roles, policy):
        reg, ctx = self.registry, self.context(state)
        need(not reg.problems, '工具目录有错误，暂停模型查询')
        kept = reg.select(fmt='full', callable_only=True, side_effect='compute', **ctx)['tools']
        rows = []
        for spec in kept:
            if spec['name'] not in self.names:
                continue
            p = spec['permissions']
            schema = spec['input']['schema']
            if (p['approval'] != 'none' or set(schema.get('properties', {})) != {'input'}
                    or schema.get('additionalProperties') is not False):
                continue
            if not ctx['module'] and not any(m['module'] == '*' for m in spec['compat']['modules']):
                continue
            rows.append(dict(name=spec['name'], effect=spec['side_effect'], callers=p['roles'],
                             levels=None if p['levels'] == '*' else p['levels'],
                             sop=[ctx['sop']], permission=('plan_only' if p['min_permission'] == 'none'
                                                          else p['min_permission']),
                             status=spec['status'], summary=spec['summary'], args=schema))
        catalog = toolset.load(rows, policy)
        role = roles['levels'][ctx['level']]
        offered, _ = toolset.select(catalog, role, ctx['level'], ctx['sop'], ctx['permission'],
                                    policy, ctx['module'], protocol.ours(state))
        names = {x['name'] for x in offered}
        return [t for t in catalog if t['name'] in names]

    def query(self, state, roles, policy, request, name, args):
        # Both the immutable original offer and today's permissions are necessary.
        offered = {t['name'] for t in request['tools']}
        allowed = {t['name'] for t in self.project(state, roles, policy)}
        if name not in offered & allowed:
            raise QueryRefused('工具不在本次有效目录中')
        if not brief.public(args, state['side'], state['clock']):
            raise QueryRefused('查询参数含非公开数据')
        result = call(name, args, self.context(state), registry=self.registry)
        if not result['ok']:
            raise ValueError('工具拒绝查询：' + str(result['error']['code']))
        # Match the CLI representation of numeric histogram keys before validation.
        value = json.loads(json.dumps(result['result'], allow_nan=False))
        need(brief.public(value, state['side'], state['clock']), '工具返回非公开数据')
        return value
