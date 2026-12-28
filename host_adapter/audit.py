"""Project one decision into the existing History store without changing either schema."""
from history.index import scope_of
from model import brief, usage


class ObservedUsage(usage.Usage):
    def end(self, n, status, tokens_in=None, tokens_out=None, seconds=None,
            chars=0, result=None, detail=None):
        # Usage.end may fill estimates. Keep actual observations separately for audit.
        detail = dict(detail or {}, measured=dict(tokens_in=tokens_in, tokens_out=tokens_out))
        return super().end(n, status, tokens_in, tokens_out, seconds, chars, result, detail)


def sync(store, log, decision):
    """Idempotent also after a restart. Store's append methods use this same connection."""
    d = log.decision(decision)
    req = d['request']
    side = req['scope']['side']
    scope = scope_of(req['scope']['game'], side, req['scope']['branch'])
    rows = log.calls(decision)
    counts = dict(io=0, meter=0)
    store.db.execute('begin immediate')
    try:
        # A single dedicated usage database and history store per runtime.
        seen_io = {r['request'].get('host_call') for r in store.io(scope, decision)
                   if isinstance(r['request'], dict)}
        seen_meter = {r['extra'].get('host_call') for r in store.usage(scope) if r['step'] == decision}
        for c in rows:
            if c['status'] in ('open', 'refused'):
                continue
            detail = c['detail']
            kind = 'model' if c['kind'] == 'request' else 'tool'
            name = c['name'] or d['level']
            key = '{}:{}'.format(decision, c['n'])
            if kind == 'model' and key not in seen_io:
                # Store only what was sent, never the scheduler, files or raw replies.
                attachment = detail.get('brief')
                if attachment is not None:
                    sent = dict(host_call=key, text=attachment['text'], read_point=attachment['read_point'],
                                prompt_version=detail.get('prompt_version'))
                    answer = dict(status=c['status'])
                    for k in ('report', 'basis', 'query'):
                        if k in detail:
                            answer[k] = detail[k]
                    if not brief.public(answer, side, req['read_point']['clock']):
                        answer = dict(status=c['status'], redacted=True)
                    store.record_io(scope, kind, name, sent, answer, step=decision,
                                    ok=c['status'] in ('final', 'query'))
                    counts['io'] += 1
            if key in seen_meter:
                continue
            measured = detail.get('measured', {})
            ms = None if c['seconds'] is None else round(c['seconds'] * 1000)
            if ms is not None or any(v is not None for v in measured.values()):
                store.meter(scope, kind, name, step=decision, ms=ms,
                            tokens_in=measured.get('tokens_in'), tokens_out=measured.get('tokens_out'),
                            extra=_extra(key, c))
                counts['meter'] += 1
        store.db.commit()
    except BaseException:
        store.db.rollback()
        raise
    return counts



def _extra(key, c):
    out = dict(host_call=key, status=c['status'], estimated_budget=bool(c['estimated']))
    if (c['detail'] or {}).get('timeout'):
        out['timeout'] = True
    return out


def _scope(log, decision):
    req = log.decision(decision)['request']
    return scope_of(req['scope']['game'], req['scope']['side'], req['scope']['branch'])


def reconcile(store, log, decision):
    """Compare the History meter rows of one decision with the Usage budget record of the same decision.

    match is True only when every count and every measured number agrees; False on any definite mismatch;
    None when nothing disagrees but some calls have no measured tokens (estimates are never accepted as
    measurements, so the token total cannot be declared reconciled)."""
    if log.decision(decision) is None:
        raise ValueError('没有对应决策 ' + str(decision))
    scope = _scope(log, decision)
    budget = log.state(decision)
    calls = log.calls(decision)
    eligible = {'{}:{}'.format(decision, c['n']): c for c in calls if c['status'] not in ('open', 'refused')}
    rows, dup = {}, []
    for r in store.usage(scope):
        if r['step'] != decision or r['kind'] not in ('model', 'tool'):
            continue
        key = (r['extra'] or {}).get('host_call')
        if key in rows:
            dup.append(key)
            continue
        rows[key] = r
    missing = sorted(k for k in eligible if k not in rows)
    orphans = sorted(str(k) for k in rows if k not in eligible)
    open_ = dict(request=sum(c['kind'] == 'request' and c['status'] == 'open' for c in calls),
                 tool=sum(c['kind'] == 'tool' and c['status'] == 'open' for c in calls))
    reqs = [k for k, c in eligible.items() if c['kind'] == 'request']
    tools = [k for k, c in eligible.items() if c['kind'] == 'tool']
    out = dict(decision=decision, scope=scope, budget=budget, missing=missing, orphans=orphans, duplicates=dup,
               requests=dict(budget=budget['requests'] - open_['request'], metered=sum(
                   rows[k]['kind'] == 'model' for k in rows if k in eligible), open=open_['request']),
               tool_calls=dict(budget=budget['tool_calls'] - open_['tool'], metered=sum(
                   rows[k]['kind'] == 'tool' for k in rows if k in eligible), open=open_['tool'],
                   timeouts=sum(bool((c['detail'] or {}).get('timeout')) for c in eligible.values())))
    bad = bool(missing or orphans or dup) or any(out[k]['budget'] != out[k]['metered']
                                                 for k in ('requests', 'tool_calls'))
    unknown = False
    for f in ('tokens_in', 'tokens_out'):
        known = {k: ((eligible[k]['detail'] or {}).get('measured') or {}).get(f) for k in reqs}
        got = {k: rows[k][f] for k in reqs if k in rows}
        vals = [v for v in known.values() if v is not None]
        mvals = [v for v in got.values() if v is not None]
        unmeasured = sum(v is None for v in known.values())
        # None = nothing measured at all (unknown), never 0
        out[f] = dict(measured=sum(vals) if vals else None, metered=sum(mvals) if mvals else None,
                      unmeasured=unmeasured, calls=len(known))
        bad = bad or any(known[k] != v for k, v in got.items())
        unknown = unknown or unmeasured > 0
    tokens = dict(budget=budget['tokens'], estimated=budget['estimated'], match=None)
    if reqs and not unknown and not budget['estimated']:
        tokens['match'] = (out['tokens_in']['metered'] or 0) + (out['tokens_out']['metered'] or 0) == budget['tokens']
        bad = bad or not tokens['match']
    out['tokens'] = tokens
    want = sum(round(c['seconds'] * 1000) for c in eligible.values() if c['seconds'] is not None)
    have = sum(r['ms'] for k, r in rows.items() if k in eligible and r['ms'] is not None)
    refused = sum(c['seconds'] or 0 for c in calls if c['status'] == 'refused')
    budget_ms = (budget['seconds'] - refused) * 1000
    out['ms'] = dict(metered=have, log=want, budget=round(budget_ms),
                     match=want == have and abs(budget_ms - have) <= len(eligible) + 1)
    bad = bad or not out['ms']['match']
    out['match'] = False if bad else (None if unknown else True)
    return out


def meter_run(store, state, ms, started=None, ended=None, extra=None, name='player-loop'):
    """The host's own wall-clock for one whole run. kind='run', no step: never added to model/tool calls."""
    if store is None:
        return None
    scope = scope_of(state['game'], state['side'], state['branch'])
    return store.meter(scope, 'run', name, ms=max(0, int(round(ms))), started=started, ended=ended,
                       extra=dict(extra or {}, source='host_adapter.play', overlaps='model,tool'))
