"""宿主层工具范围：按调用方职责、层级、当前阶段、行动方和对局授权，从真实目录筛出可用工具。

Catalog.project 只给 MODEL 投影审查过的计算器；这里给执行器、调度器、玩家等宿主角色用。
所有条件都从调度器状态取：permission、clock.sop 与 sop 表、clock.first/side/sides、module。
缺任何一项时按“未知”处理，不当成放行：受该条件约束的工具被排除，并写明 *_unknown 原因。
直调走 scoped_call：先按同一范围拒绝，再交 tools.call 做完整 authorize，两处任一拒绝都不执行（attempts=0）。
"""
from model import core, protocol
from tools import Registry, call as tool_call
from tools.invoke import ToolError, error_info
from tools.registry import PERM

WRITES = ('plan_write', 'execute')
# 宿主层原因 → tools.call 的错误码
CODES = dict(not_our_segment='E_PERMISSION', side_unknown='E_PERMISSION', permission_unknown='E_PERMISSION',
             phase_unknown='E_PHASE', module_unknown='E_MODULE')


def segment_of(state):
    """当前环节名；时序表缺行或索引对不上时返回 None（未知）。"""
    sop = (state.get('clock') or {}).get('sop')
    rows = state.get('sop') or []
    try:
        i = int(sop)
        row = rows[i]
        if int(row['sop']) != i or not row.get('segment'):
            return None
        return row['segment']
    except (TypeError, ValueError, IndexError, KeyError):
        return None


def window(state):
    """本方是否在行动窗口：True / False / None（无法判断）。先手未定时沿用 protocol.ours 的约定。"""
    if segment_of(state) is None or not state.get('side') or not state.get('sides'):
        return None
    try:
        return protocol.ours(state)
    except (KeyError, StopIteration, TypeError, IndexError):
        return None


def module_of(state):
    """本局模组标识。没有记忆库的席位只记了模组名称，版本取自启动封存登记的“名称 版本”；两边名称不同时不补。"""
    module, sealed = state.get('module'), (state.get('startup') or {}).get('module')
    if module and isinstance(sealed, str) and sealed.rpartition(' ')[0] == module:
        return sealed
    return module


def context(state, role, level, rules='OCS 4.3', approval=None):
    """生成 tools.call 用的 context。未知的 permission/segment 原样给 None，由 offer/authorize 拒绝。"""
    perm = state.get('permission')
    ctx = dict(role=role, level=level, permission=perm if perm in PERM else None,
               segment=segment_of(state), sop=(state.get('clock') or {}).get('sop'),
               module=module_of(state), rules=rules)
    if ctx['segment'] is None:
        ctx.pop('sop')  # 不让 authorize 拿默认时序表猜环节
    if approval:
        ctx['approval'] = approval
    return ctx


def reasons(registry, spec, state, role, level, policy, rules='OCS 4.3'):
    """该工具在此局面下被排除的原因；空表示可用。"""
    ctx = context(state, role, level, rules)
    crit = {k: ctx[k] for k in ('role', 'level', 'permission', 'segment', 'module', 'rules') if ctx.get(k)}
    why = registry.why_not(spec, callable_only=True, **crit)
    effect = spec['side_effect']
    if ctx['permission'] is None and spec['permissions']['min_permission'] != 'none':
        why.append('permission_unknown')
    if ctx['segment'] is None and (spec['phases']['segments'] != '*' or effect in WRITES):
        why.append('phase_unknown')
    bound = not any(m['module'] == '*' for m in spec['compat']['modules'])
    if not ctx.get('module') and bound:
        why.append('module_unknown')
    allowed = policy['catalog']['opponent_segment']
    if effect not in allowed:
        ours = window(state)
        if ours is None:
            why.append('side_unknown')
        elif not ours:
            why.append('not_our_segment')
    return why


def offer(state, role, level, policy=None, registry=None, rules='OCS 4.3'):
    """返回 {context, ours, tools: [名称], excluded: {名称: [原因]}}。"""
    registry = registry if registry is not None else Registry()
    policy = policy or core.policy()
    core.need(not registry.problems, '工具目录有错误，暂停提供工具')
    kept, dropped = [], {}
    for name in sorted(registry.tools):
        why = reasons(registry, registry.tools[name], state, role, level, policy, rules)
        if why:
            dropped[name] = why
        else:
            kept.append(name)
    return dict(context=context(state, role, level, rules), ours=window(state), tools=kept, excluded=dropped)


def scoped_call(name, args, state, role, level, policy=None, registry=None, rules='OCS 4.3',
                approval=None, dry_run=False):
    """按当前局面直调工具。宿主层原因先拒绝；其余交 tools.call 的 authorize 再核一遍。"""
    registry = registry if registry is not None else Registry()
    policy = policy or core.policy()
    spec = registry.tools.get(name)
    if spec is not None:
        host = [w for w in reasons(registry, spec, state, role, level, policy, rules) if w in CODES]
        if host:
            e = ToolError(CODES[host[0]], '当前局面不提供该工具：' + '、'.join(host), dict(reason=host[0], all=host))
            return dict(ok=False, tool=name, error=error_info(registry, e), meta=dict(attempts=0, elapsed_ms=0))
    return tool_call(name, args, context(state, role, level, rules, approval), registry=registry, dry_run=dry_run)
