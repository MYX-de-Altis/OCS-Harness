"""应办项枚举：按 4.3 节规则处理器形状（stage=enumerate）从实盘投影生成 phase.obligations。

每个枚举器收到 {ctx, op, params, stage, known_events}、可信 source 和数据包目录，返回
{coverage, gaps, evidence, data:{obligations, choices}}。F/G/H 各自登记本领域的枚举器，
collect 只负责合并：某主题有枚举器时，以枚举器结论为准；枚举器有缺口时撤掉该主题的覆盖，
phase.survey 随之报 uncovered_topic，不会把未知当成没有应办项。
"""
from .core import Query, require, SOP

KINDS = ('mandatory', 'optional', 'waiver_required', 'pending')
FIELDS = ('id', 'item_id', 'kind', 'actor', 'window', 'source_ref')
# 13.6 原文（工程规则索引 memory/local/rules.json.gz，ocs 第 30 页）：
# "The player cannot delay the entry of reinforcements"。其余到达类别不在此推定。
REINFORCE_REF = 'OCS 4.3 13.6'
REINFORCE_KINDS = ('reinforce', 'reinforcement')


def result(q, data, extra_gaps=()):
    for g in extra_gaps:
        q.gap(g['code'], *g['path'])
    return q.result(data, bool(data['obligations'] or data['choices']))


def sequence(req, source, pack_dir=None):
    """sequence 主题：本节点归属只按时序表与先手判定。到期延期由调度器 ledger.wake 处理。"""
    q = Query(req['ctx'], source, pack_dir=pack_dir)
    row = q.row()
    if row['segment_actor'] in ('first', 'second') and q.actor(row) is None:
        q.gap('first_player_unknown', 'clock', 'first')
    return result(q, dict(obligations=[], choices=[]))


def weather(req, source, pack_dir=None):
    """weather 主题（F ）：天气须已按本局天气表结算。未结算时报缺口，掷骰由 E 办，不在此生成。"""
    from . import run
    ctx = req['ctx']
    q = Query(ctx, source, pack_dir=pack_dir)
    data = dict(obligations=[], choices=[])
    if 'date' not in source:
        q.gap('missing_date', 'date')
        return result(q, data)
    table = source.get('weather_table') or q.table('weather')
    if not table:
        return result(q, data)
    for zone in sorted(table.get('regions', {})):
        r = run('scenario.weather', ctx, dict(date=source['date'], zone=zone, rolls={}), source, pack_dir=q.pack_dir)
        q.refs.extend(r['evidence'])
        for g in r['gaps']:
            q.gap(g['code'], 'weather', zone, *g['path'])
        if r['coverage'] == 'complete' and r['data']['ground'] is None:
            q.gap('weather_unresolved', 'weather', zone)
    if not table.get('regions'):
        q.gap('missing_weather_regions', 'weather')
    return result(q, data)


def reinforcement(req, source, pack_dir=None):
    """reinforcement 主题（F ）：本方到期到达项按 13.6 不得推迟，生成强制应办项和入场选择。"""
    from . import run
    ctx = req['ctx']
    q = Query(ctx, source, pack_dir=pack_dir)
    row = q.row()
    n = q.clock['sop']
    data = dict(obligations=[], choices=[])
    actor = q.actor(row)
    if actor is None:
        q.gap('first_player_unknown', 'clock', 'first')
        return result(q, data)
    if actor != ctx['viewer']:
        # 对方的到达表不在本视角内：本方无应办项。对方事项随对方交档核对，不由本方代列。
        q.refs.append('scope:viewer:' + ctx['viewer'])
        return result(q, data)
    if 'date' not in source:
        q.gap('missing_date', 'date')
        return result(q, data)
    args = dict(date=source['date'], side=ctx['viewer'], fulfilled=list(source.get('fulfilled', [])),
                returns=list(source.get('returns', [])))
    r = run('scenario.arrivals', ctx, args, source, pack_dir=q.pack_dir)
    q.refs.extend(r['evidence'])
    for g in r['gaps']:
        q.gap(g['code'], 'arrivals', *g['path'])
    classes = source.get('duty_kinds', {})
    for item in r['data']['due']:
        kind, ref = None, None
        if item['kind'] in REINFORCE_KINDS:
            kind, ref = 'mandatory', REINFORCE_REF
        elif item['kind'] in classes:
            c = classes[item['kind']]
            require(c.get('kind') in KINDS[:3] and c.get('source_ref'), 'invalid duty_kinds entry')
            kind, ref = c['kind'], c['source_ref']
        if kind is None:
            q.gap('unclassified_arrival_kind', 'duty_kinds', item['kind'])
            continue
        key = 'arrival:' + item['id']
        data['obligations'].append(dict(id=key, item_id=key, kind=kind, actor=actor, window=[n, n],
                                        source_ref='{}|{}'.format(ref, item['id'])))
        if item['entry_options']:
            data['choices'].append(dict(actor=actor, choice='entry', ref=key, options=item['entry_options']))
        q.refs.append(ref)
    return result(q, data)


BUILTIN = dict(sequence=[('duties.sequence', sequence)], weather=[('duties.weather', weather)],
               reinforcement=[('duties.reinforcement', reinforcement)])


def registry(extra=None):
    """内置枚举器加上调用方登记的。extra: {topic: fn 或 [(name, fn), ...]}。同名主题追加，不覆盖。"""
    reg = {k: list(v) for k, v in BUILTIN.items()}
    for topic, spec in (extra or {}).items():
        items = spec if isinstance(spec, (list, tuple)) else [(getattr(spec, '__name__', topic), spec)]
        reg.setdefault(topic, []).extend(items)
    return reg


DUE_KEYS = ('dates', 'effects', 'committed', 'frozen', 'cleanup', 'actors', 'not_applicable', 'last_turn')
DUE_TOPICS = ('cleanup', 'calendar')


def due_source(ctx, source):
    """F 到期项目表（turn_tools.due）作为跨节点的应办项来源。

    宿主在 source.due 里给出执行账的 committed/frozen、非先后手节点的 actors、日期等（键见 DUE_KEYS）。
    缺 source.due 记缺口，不当作没有到期事项。返回 (结果或 None, 缺口)。
    """
    from . import due
    if not isinstance(source.get('due'), dict):
        return None, [dict(code='missing_due_source', path=['due'], reason='missing due source')]
    args = source['due']
    require(set(args) <= set(DUE_KEYS), 'unknown source.due field')
    r = due.table(ctx, rows=source.get('sop'), **args)
    return r, [dict(g, path=['due'] + list(g['path'])) for g in r['gaps']]


def check_output(name, r):
    require(isinstance(r, dict) and r.get('coverage') in ('complete', 'partial', 'unknown')
            and isinstance(r.get('gaps'), list) and isinstance(r.get('evidence'), list)
            and isinstance(r.get('data'), dict), name + ' returned an invalid enumerate result')
    require(r['coverage'] != 'complete' or not r['gaps'], name + ' claims complete with gaps')
    require(r['coverage'] == 'complete' or r['gaps'], name + ' is incomplete without gaps')
    for ob in r['data'].get('obligations', []):
        require(set(ob) == set(FIELDS) and ob['kind'] in KINDS, name + ' returned an invalid obligation')


def collect(ctx, source, enumerators=None, pack_dir=None):
    """返回 (投影, 附注)。投影是 source 的副本，phase.coverage/obligations 已并入枚举结果。

    附注含 gaps（带 enumerate 前缀路径）、choices、ran（实际调用的枚举器名）。
    """
    require(isinstance(source, dict) and source.get('ctx') == ctx, 'source.ctx differs from the current read point')
    rows = source.get('sop', SOP)
    row = rows[ctx['clock']['sop']]
    topics = row['rule_topics'].split('|')
    phase = dict(source.get('phase', {}))
    coverage = dict(phase.get('coverage', {}))
    obligations = list(phase.get('obligations', [])) if 'obligations' in phase else None
    reg = registry(enumerators)
    known = [e['id'] for e in source.get('events', [])]
    gaps, choices, ran = [], [], []
    for topic in topics:
        handlers = reg.get(topic)
        if not handlers:
            continue
        refs, ok, found = [], True, []
        for name, fn in handlers:
            req = dict(ctx=ctx, op=topic, params={}, stage='enumerate', known_events=list(known))
            r = fn(req, source, pack_dir)
            check_output(name, r)
            ran.append(name)
            refs += [e for e in r['evidence'] if e not in refs]
            if r['coverage'] != 'complete':
                ok = False
                gaps += [dict(g, path=['enumerate', topic, name] + list(g['path'])) for g in r['gaps']]
            found += r['data'].get('obligations', [])
            choices += r['data'].get('choices', [])
        coverage.pop(topic, None)
        merged = list(obligations or [])
        for ob in found:
            same = [o for o in merged if o['id'] == ob['id']]
            if not same:
                merged.append(dict(ob))
            elif same[0] != ob:
                ok = False
                gaps.append(dict(code='conflicting_obligation', path=['enumerate', topic, ob['id']],
                                 reason='conflicting obligation'))
        if ok:
            coverage[topic] = '|'.join(refs) or 'enumerate:' + topic
            obligations = merged
    out = dict(source)
    r, due_gaps = due_source(ctx, source)
    gaps += due_gaps
    if r is not None:
        ran.append('due.table')
        merged = list(obligations or [])
        for ob in r['data']['obligations']:
            same = [o for o in merged if o['id'] == ob['id']]
            if not same:
                merged.append(dict(ob))
            elif same[0] != ob:
                gaps.append(dict(code='conflicting_obligation', path=['due', ob['id']],
                                 reason='conflicting obligation'))
        obligations = merged
        ids = {e['id'] for e in source.get('events', [])}
        if r['data']['events']:
            out['events'] = list(source.get('events', [])) + [e for e in r['data']['events'] if e['id'] not in ids]
        choices += r['data'].get('choices', [])
        for topic in DUE_TOPICS:
            if topic in topics and r['coverage'] == 'complete' and not (reg.get(topic)):
                coverage[topic] = '|'.join(r['evidence'])
            elif topic in topics and r['coverage'] != 'complete':
                coverage.pop(topic, None)
    phase['coverage'] = coverage
    if obligations is not None:
        phase['obligations'] = obligations
    out['phase'] = phase
    return out, dict(gaps=gaps, choices=choices, ran=ran)
