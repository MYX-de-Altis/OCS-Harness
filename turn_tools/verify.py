"""Post-execution verification from two independent projections. No preflight calls."""
from jsonschema import Draft7Validator
from .core import ROOT, RULES, known, natural, number, read, require

FACTS = Draft7Validator(read(ROOT / 'acceptance/facts.schema.json'))


def verify(q, a):
    before, after = a['before'], a['after']
    d, r = a['declaration'], a['receipt']
    data = dict(verdict='unknown', checks=[])
    checks = data['checks']

    def check(ref, verdict, evidence):
        if verdict is None:
            q.gap('missing_proof', 'checks', ref)
        checks.append(dict(rule_ref=ref, verdict='unknown' if verdict is None else
                           ('pass' if verdict else 'fail'), evidence=evidence))

    if (not FACTS.is_valid(before) or not FACTS.is_valid(after) or not q.ctx['snapshot']
            or any(s.get('viewer') != q.ctx['viewer'] for s in (before, after))):
        q.gap('invalid_snapshot_or_viewer', 'before', 'after')
        return q.result(data)
    pair = [before['snapshot'], after['snapshot']]
    q.refs.extend(pair)
    if (r.get('status') != 'confirmed' or not r.get('source') or not r.get('events')
            or not r.get('start') or not r.get('snapshot') or not d.get('event_id')
            or not a['rule_refs']):
        q.gap('missing_receipt_or_declaration', 'receipt')
        return q.result(data)
    if q.ctx['snapshot'] != pair[0] or [r['start'], r['snapshot']] != pair:
        q.gap('unbound_snapshot_pair', 'receipt')
        return q.result(data)
    op = d.get('op')
    profile = q.src.get('verify', {}).get(op)
    if not profile or op not in ('move', 'refit', 'transfer', 'spend'):
        q.gap('unsupported_rule_set', 'verify', op or '?')
        return q.result(data)
    needed = {'move': ['target', 'entity_ids'], 'refit': ['target', 'entity_ids', 'source'],
              'transfer': ['source', 'destination'], 'spend': ['source']}[op]
    if any(not d.get(k) for k in needed + ['side']) or not profile.get('match'):
        q.gap('missing_action_scope', 'declaration')
        return q.result(data)
    refs = profile['rule_refs']
    if not refs or set(refs) != set(a['rule_refs']):
        q.gap('rule_set_mismatch', 'rule_refs')
        return q.result(data)
    q.refs.extend(refs)
    q.refs.append(r['source'])
    event = d['event_id']
    if (event not in r['events'] or len(r['events']) != 1 or
            any(e['id'] == event for e in before.get('events', []))):
        q.gap('need_isolated_event', 'events', event)
        return q.result(data)
    if any(p[0] == 'events' for doc in (before, after) for p in doc.get('unknown', [])):
        q.gap('incomplete_event_evidence', 'events', event)
        return q.result(data)
    recorded = [e for e in known(after, ['events']) or [] if e['id'] == event]
    if len(recorded) != 1 or 'declaration' not in recorded[0]:
        q.gap('missing_replayed_declaration', 'events', event)
        return q.result(data)
    check('receipt.event', recorded[0]['declaration'] == d, [event, r['source']])
    check(refs[0] + '/eligibility', all(d.get(k) == v for k, v in profile['match'].items()), [event])
    row = q.row()
    actor = q.actor(row)
    times = [(s['clock']['turn'], s['clock']['sop']) for s in (before, after)]
    check('ocs:2.3', (times[0] == times[1] == (q.clock['turn'], q.clock['sop'])
                      and row['segment'] in profile['segments']
                      and actor == q.ctx['actor'] == d['side']) if actor else None, pair)
    if profile.get('complete') is not True or not set(needed).issubset(profile['match']):
        q.gap('partial_rule_set', 'verify', op)
    for cond in profile['conditions']:
        value = known(before, cond['path'])
        check(cond['ref'], None if value is None else type(value) == type(cond['equals'])
              and value == cond['equals'], [pair[0], '/'.join(map(str, cond['path']))])
    if op in ('transfer', 'spend', 'refit'):
        if op == 'refit':
            price = RULES['limits']['refit_cost_T']['value']
        else:
            price = profile.get('amount_T')
        require(price is None or (natural(price) and price > 0), 'invalid expected T')
        paid = r.get('spent', {}).get('SP') if op != 'transfer' else 0
        check(refs[0] + '/cost', None if price is None or paid is None or 'amount_T' not in d
              else natural(paid) and natural(d['amount_T']) and d['amount_T'] == price and
              paid == (0 if op == 'transfer' else price), [event])
        for field, sign in [('source', -1)] + ([('destination', 1)] if op == 'transfer' else []):
            path = ['resources', d[field], 'T']
            x, y = known(before, path), known(after, path)
            check(refs[0] + '/' + field, None if price is None or x is None or y is None else
                  natural(x) and natural(y) and y - x == sign * price, pair + [d[field]])
        if op == 'transfer' and r.get('spent', {}).get('SP', 0) != 0:
            check('transfer/not_consumption', False, [event])
    if op in ('move', 'refit'):
        window = RULES['task_windows' if op == 'move' else 'native_windows'][op]
        check(window['ref'], row['segment'] in window['segments'], [row['segment']])
        ids = d.get('entity_ids', [])
        if not isinstance(ids, list) or not ids or len(set(ids)) != len(ids):
            q.gap('invalid_entities', 'declaration', 'entity_ids')
            ids = []
        if op == 'refit':
            level = known(before, ['hexes', d['target'], 'level'])
            zoc = known(before, ['hexes', d['target'], 'enemy_zoc'])
            check('ocs:15.1B', None if level is None else natural(level) and
                  len(ids) <= level * RULES['limits']['refit_per_level']['value'], pair)
            check('ocs:15.1C', None if zoc is None else zoc is False, pair)
        for uid in ids:
            path = ['units', uid]
            owner = known(before, path + ['side'])
            check('actor', None if owner is None else owner == actor, [pair[0], uid])
            if op == 'move':
                left, remain = (known(s, path + ['mp_left']) for s in (before, after))
                mp = profile.get('mp', {}).get(uid)
                origin = known(before, path + ['hex'])
                check('move.origin', None if origin is None else origin != d['target'], [pair[0], uid])
                check('ocs:7.0', None if None in (left, remain, mp) else
                      all(number(x) for x in (left, remain, mp)) and left - remain == mp, pair + [uid])
                loc = known(after, path + ['hex'])
                check('move.destination', None if loc is None else loc == d['target'], pair + [uid])
            else:
                vals = [known(before, path + ['hex']), known(before, path + ['active']),
                        known(after, path + ['active'])]
                check('ocs:15.1', None if None in vals else vals[0] == d['target']
                      and vals[1] is False and vals[2] is True, pair + [uid])
    if any(c['verdict'] == 'fail' for c in checks):
        data['verdict'] = 'fail'
    elif not q.gaps:
        data['verdict'] = 'pass'
    return q.result(data, bool(checks))
