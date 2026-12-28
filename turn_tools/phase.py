"""Read the current segment afresh on both entry and close."""
from .core import require, natural, SOP

KINDS = ('mandatory', 'optional', 'waiver_required', 'pending')


def enumerate_now(q, a, closing):
    row = q.row(a['row'])
    n = q.clock['sop']
    phase = q.src.get('phase', {})
    for topic in row['rule_topics'].split('|'):
        ref = phase.get('coverage', {}).get(topic)
        if not ref:
            q.gap('uncovered_topic', 'phase', 'coverage', topic)
        else:
            q.refs.append(ref)
    if 'obligations' not in phase:
        q.gap('missing_obligation_source', 'phase')
    actor = q.actor(row)
    if row['segment_actor'] in ('first', 'second') and not actor:
        q.gap('first_player_unknown', 'clock', 'first')
    if 'pending' not in q.src:
        q.gap('unknown_pending', 'pending')
    pending = q.src.get('pending')
    if not closing and pending != a['pending']:
        q.gap('pending_changed', 'pending')
        pending = pending or a['pending']
    if pending is None and actor != q.ctx['actor']:
        q.gap('actor_mismatch', 'actor')
    all_rows = list(phase.get('obligations', []))
    if pending:
        require(pending['actor'] in q.ctx['sides'] and pending['choice'] and pending['ref'],
                'invalid pending choice')
        if pending['actor'] != q.ctx['actor']:
            q.gap('pending_actor_changed', 'actor')
        pid = 'pending:{}:{}'.format(pending['ref'], pending['choice'])
        all_rows.append(dict(id=pid, item_id=pid, kind='pending', actor=pending['actor'],
                             window=[n, n], source_ref=pending['ref']))
    result = {}
    for entry in all_rows:
        lo, hi = entry['window']
        require(natural(lo) and natural(hi) and lo <= hi < len(q.src.get('sop', SOP)), 'invalid obligation window')
        if n < lo:
            continue
        if q.conditions(entry.get('when', {})) is not True:
            continue
        key = entry['id']
        require(key and key not in result and entry['kind'] in KINDS and entry['actor'] in q.ctx['sides']
                and entry['source_ref'] and entry['item_id'], 'invalid or duplicate obligation')
        result[key] = {k: entry[k] for k in ('id', 'item_id', 'kind', 'actor', 'window', 'source_ref')}
        q.refs.append(entry['source_ref'])
    return result, pending


def process(q, a, closing):
    current, pending = enumerate_now(q, a, closing)
    events = q.events()
    # Prior resolutions in the same game turn count for multi-node windows.
    history = [e for e in q.src.get('events', []) if e.get('turn') == q.clock['turn']
               and natural(e.get('sop')) and e['sop'] <= q.clock['sop']]
    items = a['items']
    n = q.clock['sop']
    data = dict(items=[], facts=q.src.get('facts', {}), events=sorted(events),
                invalidate=q.src.get('invalidate', []))
    missing, resolve = {}, {}
    if closing:
        # Previously observed duties cannot disappear without a recorded resolution.
        for old in a['obligations']:
            if old['id'] not in current:
                resolved = [e for e in history if e.get('obligation_id') == old['id']
                            and e.get('actor') == old['actor'] and e.get('kind') == 'done'
                            and old['window'][0] <= e['sop'] <= old['window'][1]]
                if len(resolved) == 1:
                    q.refs.append(resolved[0]['id'])
                    if old['item_id'] in items and old['item_id'] in a['unresolved']:
                        resolve[old['item_id']] = 'done'
                    continue
                q.gap('obligation_disappeared', 'obligations', old['id'])
                missing[old['item_id']] = 'obligation_disappeared'
            elif old != current[old['id']]:
                q.gap('obligation_changed', 'obligations', old['id'])
        data.update(resolve=resolve, missing=[])
    else:
        data.update(obligations=list(current.values()), pending=pending)
    waivers = {w['id']: w for w in a.get('waivers', [])}
    require(len(waivers) == len(a.get('waivers', [])), 'duplicate waiver')
    for key, w in waivers.items():
        ob = current.get(key, {})
        e = next((e for e in history if e['id'] == w['event_id'] and ob and
                  ob['window'][0] <= e['sop'] <= ob['window'][1]), {})
        if not (ob.get('kind') in ('optional', 'waiver_required') and
                e.get('kind') == 'waive' and e.get('authorized') is True and
                e.get('obligation_id') == key and w['actor'] == ob['actor'] == e.get('actor')):
            q.gap('invalid_waiver', 'waivers', key)
            missing[ob.get('item_id', key)] = 'invalid_waiver'
    states = {}
    for key, ob in current.items():
        item = ob['item_id']
        kind = ob['kind']
        matches = [e for e in history if e.get('obligation_id') == key
                   and ob['window'][0] <= e['sop'] <= ob['window'][1]
                   and e.get('actor') == ob['actor'] and e.get('kind') in ('done', 'defer', 'waive')]
        outcome = None
        if len(matches) > 1:
            q.gap('conflicting_resolutions', 'events', key)
        elif matches and kind != 'pending':
            e = matches[0]
            if e['kind'] == 'done':
                outcome = 'done'
            elif (e['kind'] == 'waive' and e.get('authorized') is True
                  and kind in ('optional', 'waiver_required')
                  and (not closing or waivers.get(key, {}).get('event_id') == e['id'])):
                outcome = 'dropped'
            elif e['kind'] == 'defer' and e.get('authorized') is True and e.get('wake'):
                wake = e['wake']
                if (natural(wake['turn']) and natural(wake['sop'])
                        and wake['sop'] < len(q.src.get('sop', SOP))
                        and (wake['turn'], wake['sop']) > (q.clock['turn'], n)):
                    outcome = 'deferred'
        if outcome is None and closing and kind == 'optional' and not matches:
            outcome = 'dropped'
        states.setdefault(item, []).append(outcome)
        if outcome:
            continue
        if kind == 'pending':
            missing[item] = 'pending'
        elif n > ob['window'][1]:
            missing[item] = 'expired'
        elif ob['actor'] != q.ctx['actor']:
            missing[item] = 'other_actor'
        else:
            missing[item] = kind
            if not pending and item not in items and not any(i['id'] == item for i in data['items']):
                data['items'].append(dict(id=item, level='L1', kind='task', needs='model',
                                          sop=ob['window'], watch=[], chain=False,
                                          lineage=key, evidence=[ob['source_ref']]))
    if closing:
        for item in a['unresolved']:
            if item in missing:
                resolve.pop(item, None)
                continue
            if item in resolve and item not in states:
                continue
            status = states.get(item, [])
            if status and all(status) and item in items:
                resolve[item] = ('deferred' if 'deferred' in status else
                                 'done' if 'done' in status else 'dropped')
            else:
                missing[item] = 'unresolved'
        data['missing'] = [dict(id=k, why=v) for k, v in sorted(missing.items())]
    return q.result(data, bool(current or events or data['facts']))


def to_report(result):
    """Explicit Runtime projection. The caller retains obligations outside the report."""
    data = dict(result['data'])
    close = 'resolve' in data
    data.pop('obligations', None)
    if result['coverage'] != 'complete':
        data.update(status='incomplete', items=[])
        if close:
            data['resolve'] = {}
            data['missing'].extend(dict(why=g['code']) for g in result['gaps'])
    else:
        data['status'] = 'open' if data.get('missing') or (close and data['items']) else 'ok'
    return data
