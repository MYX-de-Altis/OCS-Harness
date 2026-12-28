"""Keep legacy top-level imports local to a short-lived interpreter."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def evaluate(p):
    import goal
    import layers
    import notify
    if 'observations' in p:
        return goal.replay(**p)
    specs, states, facts = p['specs'], p['states'], p['facts']
    goal.check_facts(facts)
    for gid, spec in specs.items():
        bad = goal.validate_spec(spec, specs.get(spec.get('parent')))
        if bad:
            raise ValueError(str(bad))
        if gid in states and states[gid]['rev'] != spec['rev']:
            raise ValueError('goal revision mismatch')
        if goal.overdue(spec, states.get(gid), facts):
            raise ValueError('缺少截止时点的验收记录，请先补验，不能按逾期观测追认')
    evidence = {}
    if p.get('action'):
        a = p['action']
        before, receipt = a['before'], a['receipt']
        goal.check_facts(before)
        check = layers.technical(receipt, {'start': before['snapshot']})
        events = [e['id'] for e in facts.get('events', [])]
        ids = receipt.get('events', [])
        if (check['status'] != 'pass' or receipt['snapshot'] != facts['snapshot']
                or before['viewer'] != facts['viewer']
                or goal.tkey(before['clock'], 'start') > goal.tkey(facts['clock'], 'start')
                or not ids or [e for e in events if e in ids] != ids
                or any(e['id'] in ids for e in before.get('events', []))):
            raise ValueError('receipt and observations disagree')
        evidence[a['goal']] = layers.bundle(check, layers.admit_rules(a.get('rules'), before, facts),
                                            layers.effects(a['expect'], before, facts))
    results = goal.step_all(specs, states, facts, layers=evidence)
    ins = p['instruction']
    frame = dict(results=results, layers=evidence, notifications=notify.to_dependency(specs, results))
    dev = layers.deviation(p['action']['goal'], evidence[p['action']['goal']]) if p.get('action') else None
    if dev:
        frame['notifications'].append(dev)
    if ins is not None:
        frame['report'] = notify.merge(notify.to_scheduler(ins['kind'], specs, results, ins),
                                       layers.deviation_report(ins['kind'], dev))
    return frame


def run(op, data):
    if op == 'evaluate':
        sys.path.insert(0, str(ROOT / 'acceptance'))
        return evaluate(data)
    if op == 'supervise':
        sys.path.insert(0, str(ROOT / 'supervise'))
        import oversee
        return oversee.oversee(data)
    if op == 'published':
        sys.path.insert(0, str(ROOT / 'vassal'))
        import execlog
        cp, req = execlog.published(data['folder'])
        return dict(start=req['sha256'], snapshot=cp['vsav'], vlog=cp['vlog'], module=cp['module'],
                    phase=cp.get('phase'), pending=cp.get('pending'),
                    events=[a['event'] for a in req['actions']])
    if op == 'seat':
        sys.path.insert(0, str(ROOT / 'session'))
        import control
        with control.Seat(data['root'], data['side'], data['branch']) as seat:
            status = control.gate(seat, 'step')
            return dict(run=str(seat.p['run'].resolve()), session=seat.sess['game_id'],
                        module=(seat.sess['bindings'].get('module') or {}).get('sha256'),
                        mode=seat.mode, status=status)
    if op == 'rewind':
        sys.path.insert(0, str(ROOT / 'session'))
        import rewind
        import control
        review = rewind.check(save=False, **data)
        with control.Seat(data['root'], data['side'], data['branch']) as seat:
            review['run'] = str(seat.p['run'].resolve())
            review['game_id'] = seat.sess['game_id']
        return review
    raise ValueError('unknown operation')


if __name__ == '__main__':
    try:
        result = run(sys.argv[1], json.loads(sys.stdin.buffer.read().decode('utf8')))
        print(json.dumps(result, ensure_ascii=True))
    except Exception as error:
        sys.stderr.buffer.write(str(error).encode('utf8'))
        sys.exit(1)
