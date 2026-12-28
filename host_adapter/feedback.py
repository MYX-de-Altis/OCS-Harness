"""Prepare feedback before committing anything."""
import copy

from history.index import read_loop, read_memory
from model.core import need
from planning.authority import decide
from planning.index import impact
from .observations import _call


def replay_acceptance(specs, states, receipt, observations):
    """Only pass authoritative, event-by-event views to continuous acceptance."""
    need(receipt['status'] == 'confirmed' and receipt.get('events'), '未确认的批次')
    last = observations.get(receipt['events'][-1])
    need(not last or last['snapshot'] == receipt['snapshot'], '验收终盘与回执不符')
    return _call('evaluate', dict(specs=specs, states=states, events=receipt['events'],
                                  observations=observations))


def _references(value):
    if isinstance(value, dict):
        if isinstance(value.get('goal'), str):
            yield value['goal']
        for v in value.values():
            yield from _references(v)
    elif isinstance(value, list):
        for v in value:
            yield from _references(v)


def _bindings(plan, specs, bindings):
    tasks = {t['id']: t for t in plan['tasks']}
    objectives = {o['id']: o for o in plan['objectives']}
    directions, items = {}, set()
    need(set(bindings) == {g for g in specs if specs[g]['level'] == 'L1'}
         and len(set(bindings.values())) == len(bindings), 'L1 与任务须明确对应')
    for gid, spec in specs.items():
        bind = spec.get('bind', {})
        need(spec['id'] == gid and all(g in specs for g in _references(spec)), '验收目标集合不完整')
        if 'parent' in spec:
            need(spec['parent'] in specs, '缺少父目标')
        if spec['level'] == 'L1':
            need(bind.get('item') and bind['item'] not in items
                 and tasks[bindings[gid]]['objective'] == spec['parent'], '事项或任务归属不符')
            items.add(bind['item'])
        if spec['level'] == 'L2':
            o = objectives[gid]
            deadline = dict(spec['window']['deadline'])
            deadline.setdefault('point', 'end')
            need(bind['plan'] == 'L2:' + str(plan['turn']) and deadline['turn'] == plan['turn']
                 and deadline == o['deadline'] and spec['parent'] == o['strategy']
                 and specs[spec['parent']]['bind']['plan'] == 'L3:' + o['direction'], '回合计划不匹配')
        if spec['level'] == 'L3':
            key = bind['plan']
            need(key.startswith('L3:') and key not in directions, '方向缺失或绑定多个 L3')
            directions[key] = gid


def live_directions(specs, published, versions=None, links=None):
    """Bind each L3 goal to the scheduler's currently valid L3:<direction> plan version.

    published is the scheduler's plans table ({key: {status, version}}). The direction is read only
    from bind.plan, never guessed from titles. Returns (versions with the L3 keys added, {key: goal});
    deliver() then refuses the frame if any of those versions moved before delivery.
    """
    from planning.index import links_of
    board = links_of(links)
    out, bound = dict(versions or {}), {}
    for gid in sorted(g for g in specs if specs[g]['level'] == 'L3'):
        key = specs[gid].get('bind', {}).get('plan', '')
        need(key.startswith('L3:') and len(key) > 3 and key not in bound, 'L3 目标 %s 未绑定唯一方向计划' % gid)
        need(not board or key[3:] in board, '方向 %s 不在方向台上' % key[3:])
        row = (published or {}).get(key) or {}
        need(row.get('status') == 'valid' and row.get('version'), '方向计划 %s 未发布或已失效' % key)
        need(out.get(key, row['version']) == row['version'], '方向计划 %s 的版本与调度器不符' % key)
        out[key], bound[key] = row['version'], gid
    return out, bound


def _merge(base, extra):
    report = copy.deepcopy(base)
    for k, value in extra.items():
        if k == 'status' and value == 'ok':
            report.setdefault(k, value)
        elif k in ('events', 'invalidate'):
            report[k] = list(dict.fromkeys(report.get(k, []) + value))
        elif k in ('facts', 'resolve'):
            dst = report.setdefault(k, {})
            need(all(n not in dst or dst[n] == v for n, v in value.items()), '报回冲突 ' + k)
            dst.update(value)
        elif k == 'defects':
            report.setdefault(k, []).extend(value)
        else:
            report[k] = value
    return report


def feedback(plan, specs, states, facts, instruction, bindings, action=None,
             observation=None, changes=None, links=None, seen=(), versions=None, request=None, known=None,
             published=None):
    """Pure draft. Pass already verified action/observation and currently published plan versions.

    published (the scheduler's plans table) binds every L3 goal to its live direction plan version ()."""
    need(facts['viewer'] == plan['side'] and facts['clock']['turn'] == plan['turn'], '观察方或回合不符')
    need(set(states) <= set(specs), '存在未绑定的历史状态')
    _bindings(plan, specs, bindings)
    if published is not None:
        versions, l3 = live_directions(specs, published, versions, links)
    if action:
        need(action['goal'] in bindings, '动作无 L1 绑定')
    scope = {k: plan[k] for k in ('game', 'side', 'branch')}
    out = _call('evaluate', dict(specs=specs, states=states, facts=facts, instruction=instruction, action=action))
    delta = copy.deepcopy(changes or {})
    diff = delta.setdefault('facts', {})
    tasks = delta.setdefault('tasks', {})
    report = out['report']
    replay = False
    if observation:
        need(observation['snapshot']['sha256'] == facts['snapshot'], '触发器与验收快照不同')
        data = observation['result']
        trigger = data['report']
        replay = bool(trigger['events']) and set(trigger['events']) <= set(seen)
        for name, row in data['changed'].items():
            if replay or data.get('first') or name in data['unknown'] or (
                    known is not None and name in known and known[name] == row['after']):
                continue
            diff[name] = dict(old=row['before'], new=row['after'])
        if not replay:
            report = _merge(report, {k: trigger[k] for k in ('facts', 'events', 'invalidate')})
        for name in data['unknown']:
            report['facts'][name] = None
            diff.pop(name, None)
    out['notifications'] = [n for n in out['notifications'] if n['id'] not in seen]
    for n in out['notifications']:
        if n['type'] != 'goal_status':
            continue
        gid = n['goal']
        diff['accept:' + gid] = dict(old=n['from'], new=n['to'])
        if gid in bindings and n['terminal']:
            task = bindings[gid]
            status = {'achieved': 'done', 'cancelled': 'abandoned'}.get(n['to'], 'failed')
            need(tasks.get(task, status) == status, '任务状态冲突')
            tasks[task] = status
    out['impact'] = impact(plan, delta, links=links, clock=facts['clock'])
    out['authority'] = decide(request) if request else None
    events = [e for e in report.get('events', []) if e not in seen]
    events.extend(n['id'] for n in out['notifications'] if n['id'] not in events)
    report['events'] = events
    invalid = report.get('invalidate', []) if events else []
    report['invalidate'] = list(dict.fromkeys(invalid + out['impact']['invalidate']))
    out.update(report=report, changes=delta, scope=scope, clock=facts['clock'], snapshot=facts['snapshot'],
               instruction=instruction, versions=versions or {}, bindings=bindings,
               unknown=sorted(observation['result']['unknown']) if observation else [])
    if published is not None:
        out['directions'] = {k: dict(goal=g, version=versions[k], status=out['results'][g]['state']['status'],
                                     review=k in report['invalidate']) for k, g in l3.items()}
    return out


def deliver(rt, frame, base):
    """Only the trusted host supplies a complete, independently checked instruction answer."""
    ins = frame['instruction']
    need(base.get('id') == ins['id'] and 'status' in base, '缺少宿主报回')
    report = _merge(base, frame['report'])
    need('deferred' not in frame['report'].get('resolve', {}).values()
         or base.get('resolve') == report['resolve'], '延期需先核验窗口和授权')
    need(not frame['unknown'], '请先补齐未知事实或单独复核不相关事项')
    rt.sch.load()
    s = rt.sch.s
    need(all(s[k] == v for k, v in frame['scope'].items()), '对局不符')
    for row in rt.sch.journal(-1):
        b = row['body']
        if row['kind'] == 'report' and b.get('id') == ins['id']:
            need(all(b.get(k, [] if k in ('events', 'invalidate') else None) == v
                     for k, v in report.items()), '同一指令已有其他报回')
            return dict(state='duplicate', seq=row['seq'])
    need(s['open'] == ins and s['snapshot'] == frame['snapshot']
         and report.get('snapshot', s['snapshot']) == s['snapshot']
         and all(s['clock'][k] == frame['clock'][k] for k in ('turn', 'sop')), '指令或读点已变化')
    need(all(s['plans'][k]['version'] == v for k, v in frame['versions'].items()), '计划已经更新')
    return rt.submit(report, run=False)


def sync_memory(rt, frame, path, expected_seq, targets):
    """targets maps goal -> (memory id, expected record revision). Never write before delivery."""
    from loop.runtime import wire
    store = wire.mem()[0]
    state = store.get(path)
    scope = frame['scope']
    need(state['scope'] == scope['game'] + '/' + scope['branch'] and state['viewer'] == scope['side']
         and state['snapshot'] == frame['snapshot'], '记忆读点不匹配')
    rt.sch.load()
    need(all(rt.sch.s[k] == v for k, v in scope.items()), '调度作用域不符')
    report = frame['report']
    need(any(r['kind'] == 'report' and r['body'].get('id') == frame['instruction']['id']
             and all(r['body'].get('facts', {}).get(k) == v for k, v in report['facts'].items())
             and set(report['events']) <= set(r['body'].get('events', []))
             for r in rt.sch.journal(-1)), '调度尚未接收该次验收')
    edits = []
    for gid, (key, rev) in targets.items():
        rec = state['records'][key]
        need(key == frame['bindings'].get(gid, gid) and rec['kind'] in ('grand', 'strategy', 'turn', 'task'),
             '记忆绑定不符')
        result = frame['results'][gid]
        old = rec['data'].get('acceptance', {})
        need(old.get('goal', gid) == gid and old.get('rev', result['state']['rev']) == result['state']['rev'],
             '记忆已绑定其他目标或修订')
        proof = dict(old, goal=gid, rev=result['state']['rev'], status=result['state']['status'],
                     evidence=[result['evidence']['id']], at=result['evidence']['at'],
                     events=[n['id'] for n in frame['notifications'] if n['goal'] == gid])
        if old == proof:
            continue
        edit = dict(id=key, expect_rev=rev, data=dict(acceptance=proof))
        if key in state['notes']:
            edit['note'] = state['notes'][key]
        edits.append(edit)
    if not edits:
        return state['seq']
    patch = dict(expected_seq=expected_seq, source='acceptance', reason=frame['instruction']['id'], changes=edits)
    return store.change(path, patch)['seq']


def version_trace(loop_path, memory_path, bindings):
    """Verify explicit links instead of guessing from adjacent timestamps."""
    loop, memory = read_loop(loop_path), read_memory(memory_path)
    need(loop['scopes'] == [memory['scope']], '计划与记忆作用域不符')
    revisions = {seq: s for seq, s, log in memory['versions']}
    reports = {r['body']['id']: r for r in loop['journal'] if r['kind'] == 'report'}
    result = {}
    for b in bindings:
        key, ver, mid = b['plan_key'], b['plan_version'], b['memory_id']
        event = 'plan:{}@{}'.format(key, ver)
        row = reports.get(b.get('instruction'))
        need(row is not None, '未关联：调度日志里没有该指令的报回')
        need(event in row['body'].get('events', []), '找不到对应发布事件')
        rec = (revisions.get(b.get('memory_seq')) or {}).get('records', {}).get(mid)
        need(rec is not None, '未关联：该记忆序号下没有这条记录')
        kind = {'L4': 'grand', 'ORG': 'direction', 'L3': 'strategy', 'L2': 'turn'}.get(key.split(':')[0])
        need(rec['rev'] == b['memory_rev'] and rec['kind'] == kind,
             '记忆修订或类别不匹配')
        if kind == 'strategy':
            need(key == 'L3:' + rec['data']['direction'], '方向不匹配')
        invalid = []
        for later in loop['journal']:
            if later['seq'] <= row['seq'] or later['kind'] not in ('report', 'note'):
                continue
            body = later['body']
            if any(e.startswith('plan:' + key + '@') for e in body.get('events', [])):
                break
            if key in body.get('invalidate', []):
                invalid.append(dict(instruction=body.get('id'), seq=later['seq'],
                                    reason=body.get('why'), events=body.get('events', [])))
        link = dict(b, event=event, seq=row['seq'], invalidated=invalid, record=rec)
        need(result.get((event, mid), link) == link, '同版重复绑定不一致')
        result[event, mid] = link
    return sorted(result.values(), key=lambda r: (r['seq'], r['memory_id']))
