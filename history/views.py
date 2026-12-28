"""由索引派生的专题历史：模型调用、工具调用、计划变更、沿革、资源流水、批次文件、异常恢复、裁决、用量。

全部只读。每条都带统一事件号，可交给 query.trace 继续追。Python 3.6+。
"""
from .index import FIELDS, RECEIPTS, level_of

PLAN_LEVELS = ('L4', 'ORG', 'L3', 'L2', 'L1', 'L0')
TOOL_KINDS = ('VALIDATE', 'SURVEY', 'TOOL', 'CLOSE', 'SETTLE') + RECEIPTS


def _journal(ix):
    """按入账顺序给出（指令节点, 报回节点或 None）。"""
    for ins in sorted(ix.ins.values(), key=lambda n: n['seq']):
        yield ins, ix.rep.get(ins['data']['id'])


def _attempts(ix, step=None):
    out = [n for n in ix.nodes.values() if n['type'] == 'attempt' and (step is None or n['data']['step'] == step)]
    return sorted(out, key=lambda n: n['data']['n'])


def _where(n):
    return dict(turn=n['turn'], sop=n['sop'])


def _side(ix, name, step):
    rows = getattr(ix.store, name)(ix.scope) if ix.store is not None else []
    return [r for r in rows if r.get('step') == step]



def model_calls(ix):
    out = []
    for ins, rep in _journal(ix):
        b = ins['data']
        if b['kind'] != 'MODEL':
            continue
        r = rep['data'] if rep else {}
        atts = _attempts(ix, b['id'])
        confirm = [k[1] for k in ix.out.get(rep['id'], {}) if k[2] == 'confirm'] if rep else []
        a = atts[-1]['data'] if atts else None
        q = b.get('question') or {}
        out.append(dict(
            id=ins['id'], step=b['id'], level=b.get('level'), focus=b.get('focus'), direction=ins['direction'],
            reason=b.get('reason'),
            basis=dict(grounds=b.get('grounds'), changed=b.get('changed'), new_evidence=b.get('new_evidence'),
                       remaining=b.get('remaining'), budget=q.get('budget'), facts=q.get('facts'),
                       evidence=q.get('evidence'), affects=q.get('affects'), ident=q.get('ident')),
            request=dict(escalations=b.get('escalations') or [], rulings=b.get('rulings') or [],
                         cache_review=b.get('cache_review'), profile=b.get('profile')),
            answered=bool(rep),
            output={k: r[k] for k in ('candidate', 'proposal', 'batch', 'done', 'escalate', 'wait', 'rulings',
                                      'input', 'cache_review', 'watch') if k in r},
            attempt=a and dict(id=atts[-1]['id'], n=a['n'], outcome=a['outcome'], grounds=a['grounds'],
                               reasons=a['reasons'], note=a['note'], at=a['at']),
            checked_by=a['note'][len('checked_by:'):] if a and str(a['note']).startswith('checked_by:') else None,
            confirm=confirm[0] if confirm else None,
            io=_side(ix, 'io', b['id']), usage=_side(ix, 'usage', b['id']), **_where(ins)))
    return out



def tool_calls(ix):
    out = []
    for ins, rep in _journal(ix):
        b = ins['data']
        if b['kind'] in TOOL_KINDS:
            r = rep['data'] if rep else None
            out.append(dict(id=ins['id'], step=b['id'], kind=b['kind'], by=b.get('by') or 'tool',
                            target=ins['target'], request=b, response=r, answered=bool(rep),
                            status=r.get('status') if r else None,
                            verified_by=r.get('verified_by') if r else None,
                            io=_side(ix, 'io', b['id']), usage=_side(ix, 'usage', b['id']), **_where(ins)))
    checks = []
    if ix.store is not None:
        usage = {m['extra']['io']:m for m in ix.store.usage(ix.scope) if m['extra'].get('io')}
        for r in ix.store.io(ix.scope):
            if r['kind'] == 'tool':
                near = ix.ins.get(r['step']) or {}
                m = usage.get(r['n'], {})
                checks.append(dict(n=r['n'], name=r['name'], step=r['step'], ok=bool(r['ok']), sha=r['sha'],
                                   ms=m.get('ms'), **m.get('extra', {}),
                                   request=r['request'], response=r['response'], at=r['at'],
                                   turn=near.get('turn'), sop=near.get('sop')))
    return dict(instructions=out, checks=checks)



def plans(ix):
    hist = {}

    def put(key, node, change, **more):
        hist.setdefault(key, []).append(dict(dict(change=change, at=node['id'], turn=node['turn'], sop=node['sop'],
                                                  seq=node['seq']), **more))
    for ins, rep in _journal(ix):
        b = ins['data']
        key = b.get('focus') if b['kind'] == 'MODEL' else b.get('key')
        plan = key is not None and level_of(key) in PLAN_LEVELS and (
            b['kind'] == 'WAIT' and b.get('choice') in ('plan', 'unresolved') and key not in ix.items or
            b['kind'] == 'MODEL' and str((b.get('question') or {}).get('ident', {}).get('item', '')).startswith('plan:'))
        if plan:
            put(key, ins, 'requested', by='model' if b['kind'] == 'MODEL' else 'player',
                grounds=b.get('grounds'), changed=b.get('changed'), new_evidence=b.get('new_evidence'),
                reason=b.get('reason'))
        if not rep:
            continue
        r = rep['data']
        if plan and b['kind'] == 'WAIT' and r.get('proceed'):
            put(key, rep, 'waived', by=b.get('to'))
        for k in r.get('invalidate') or []:
            put(k, rep, 'invalidated', evidence=r.get('events') or [], by=b['kind'])
    for n in ix.nodes.values():
        if n['type'] == 'event' and str(n['title']).startswith('plan:') and '@' in n['title']:
            key, ver = n['title'][5:].rsplit('@', 1)
            src = ix.nodes.get(ix.emit.get(n['title']))
            if src:
                by = 'sync' if src['type'] == 'note' else 'player' if src.get('kind') == 'WAIT' and \
                    src['data'].get('publish') else 'model'
                put(key, src, 'published', version=int(ver), by=by, event=n['id'])
        if n['type'] == 'note':
            for k in n['data'].get('invalidate') or []:
                put(k, n, 'invalidated', evidence=n['data'].get('events') or [], by='sync')
            for k, body in (n['data'].get('plans') or {}).items():
                put(k, n, 'set', body=body, by='sync')
        if n['type'] == 'attempt':
            a, q = n['data'], ix.nodes[ix.id('q', n['key'])]['data']
            if not str(q['ident']['item']).startswith('plan:'):
                if a['outcome'] == 'escalated' and a['target'] and level_of(a['target']) in PLAN_LEVELS:
                    put(a['target'], n, 'invalidated', by='escalation',
                        evidence=['esc:' + str((a['result'] or {}).get('escalation'))])
                continue
            key = n['target']
            if a['outcome'] in ('rejected', 'repeat'):
                put(key, n, 'rejected', reasons=a['reasons'], checked=a['note'])
            elif a['outcome'] == 'waiting':
                put(key, n, 'held', reason=a['note'], wake=q['wake'])
            elif a['outcome'] == 'escalated':
                put(key, n, 'escalated', to=a['target'])
    state = (ix.loop or {}).get('state') or {}
    sched = {}
    for key in sorted(set(hist) | set(state.get('plans', {}))):
        rows = sorted(hist.get(key, []), key=lambda x: x['seq'])
        cur = state.get('plans', {}).get(key)
        published = [x['version'] for x in rows if x['change'] == 'published']
        sched[key] = dict(current=cur and dict(status=cur['status'], version=cur['version']), history=rows,
                          consistent=cur is None or cur['version'] == (max(published) if published else 0),
                          versions=_versions(ix, key, rows, cur))
    return dict(scheduler=sched, memory=_records(ix, ('grand', 'direction', 'strategy', 'turn', 'task',
                                                      'directive', 'execution')))


def _versions(ix, key, rows, cur):
    """逐版本对应：每个调度版本的发布、失效各连到哪条记忆记录的哪一修订，并还原该修订当时的内容。
    只认 plan_binding 的显式绑定；没有绑定或绑定找不到记录的版本标 unlinked，不按时间接近去配。"""
    binds = [b for b in (ix.loop or {}).get('bindings', []) if b['plan_key'] == key]
    seen = {b['plan_version'] for b in binds}
    seen.update(x['version'] for x in rows if x['change'] == 'published')
    seen.update(x['body']['version'] for x in rows if x['change'] == 'set' and isinstance(x.get('body'), dict)
                and isinstance(x['body'].get('version'), int) and x['body'].get('status') == 'valid')
    if cur and cur.get('version'):
        seen.add(cur['version'])
    states = {seq: s for seq, s, _ in ix.memory['versions']} if ix.memory else None
    out = []
    for v in sorted(x for x in seen if x):
        entry = dict(version=v, published=[], invalidated=[])
        for b in binds:
            if b['plan_version'] != v:
                continue
            link = dict(instruction=b['instruction'], journal_seq=b['journal_seq'], memory_id=b['memory_id'],
                        memory_seq=b['memory_seq'], memory_rev=b['memory_rev'], source=b['source'], record=None)
            if b['memory_id'] is None:
                link.update(status='unlinked', reason='no_memory_record')
            elif states is None:
                link.update(status='linked', reason='memory_not_loaded')
            else:
                rec = (states.get(b['memory_seq']) or {}).get('records', {}).get(b['memory_id'])
                if rec is None or rec['rev'] != b['memory_rev']:
                    link.update(status='unlinked', reason='memory_revision_missing')
                else:
                    link.update(status='linked', record=rec)
            entry['published' if b['change'] == 'published' else 'invalidated'].append(link)
        entry['status'] = 'linked' if any(x['status'] == 'linked' for x in entry['published']) else 'unlinked'
        if not entry['published']:
            entry['reason'] = 'no_binding'
        out.append(entry)
    return out


def _records(ix, kinds):
    """记忆库记录的建立、修改和失效。理由和来源取自该版本的变更日志。"""
    out = {}
    if not ix.memory:
        return out
    logs = {seq: log for seq, _, log in ix.memory['versions']}
    nodes = sorted((n for n in ix.nodes.values() if n['type'] == 'record' and n['kind'] in kinds),
                   key=lambda n: (n['target'], n['rev']))
    for n in nodes:
        r, rows = n['data'], out.setdefault(n['target'], [])
        log = logs.get(n['mseq'], {})
        change = 'retired' if r['until'] is not None else 'modified' if rows else 'created'
        if not rows and log.get('type') == 'init':
            change = 'imported'
        rows.append(dict(change=change, at=n['id'], rev=r['rev'], memory_seq=n['mseq'], kind=r['kind'],
                         title=r['title'], since=r['since'], until=r['until'], source=r['source'],
                         reason=log.get('reason'), decision=log.get('decision'), status=r['data'].get('status'),
                         direction=n['direction']))
    return out



def lineage(ix, name=None):
    L = ix.loop or {}
    rows = [dict(r, at_id=ix.id('lin', r['n'])) for r in L.get('lineage', []) if r['scope'] == ix.scope]
    if name is not None:
        linked = connected(ix, name)
        rows = [r for r in rows if r['old'] in linked or r['new'] in linked]
    alias = [dict(lineage=r['lineage'], root=r['root']) for r in L.get('alias', []) if r['scope'] == ix.scope]
    dirs, last = [], None
    for row in L.get('journal', []):
        d = row['body'].get('directions') if isinstance(row['body'], dict) else None
        if d is not None and list(d) != last:
            dirs.append(dict(seq=row['seq'], kind=row['kind'], directions=list(d),
                             added=[x for x in d if x not in (last or [])],
                             removed=[x for x in (last or []) if x not in d]))
            last = list(d)
    mem = _records(ix, ('direction', 'strategy', 'task'))
    if name is not None:
        linked = connected(ix, name)
        mem = {k: v for k, v in mem.items() if k in linked or any(x['direction'] in linked for x in v)}
    return dict(ledger=rows, alias=alias, directions=dirs, memory=mem)


def connected(ix, name):
    """与某个沿革名相连的全部前身和后继（含自身）。"""
    linked, grew = {str(name)}, True
    rows = [r for r in (ix.loop or {}).get('lineage', []) if r['scope'] == ix.scope] + \
           [dict(old=r['root'], new=r['lineage']) for r in (ix.loop or {}).get('alias', []) if r['scope'] == ix.scope]
    while grew:
        grew = False
        for r in rows:
            if (r['old'] in linked) != (r['new'] in linked):
                linked.update((r['old'], r['new']))
                grew = True
    return linked



def resource_journal(plan, flows=()):
    """从规划原始流水派生预留增减。支付凭事件核对盘面，不能作为第二笔消费。"""
    rows, seen, delta, issues = [], {}, {}, []
    holds = {r['id']: r for r in plan['reservations']}
    paid = {f['event']: f for f in flows if f['kind']=='spend'}
    for row in plan['log']:
        op = row['op']
        if op not in ('reserve','release','pay','transfer'):
            continue
        key = (op,row.get('event') or row.get('ruling') or row['seq'])
        if key in seen:
            if seen[key] != row:
                raise ValueError('流水号冲突 '+str(key))
            continue
        seen[key] = row
        amount = row['amount']
        legs = [(row['source'],-amount),(row['to'],amount)] if op=='transfer' else [
            (row['id'], amount if op=='reserve' else -amount)]
        if len({holds[r]['account'] for r,_ in legs})!=1 or amount<=0:
            raise ValueError('调拨账户或金额不符')
        for rid,change in legs:
            h = holds[rid]
            delta[rid] = delta.get(rid,0)+change
            rows.append(dict(kind=op,seq=row['seq'],reservation=rid,account=h['account'],holder=h['holder'],
                             delta=change,event=row.get('event'),ruling=row.get('ruling')))
            if op=='pay':
                f = paid.get(row['event'])
                if not f or f['account']!=h['account'] or f['amount']!=-amount or (
                        f.get('before') is not None and f['before']-f['after']!=amount):
                    issues.append(dict(event=row['event'],reason='missing' if not f else 'mismatch'))
    return dict(entries=rows,delta=delta,issues=issues)


def resources(ix, plan=None):
    flows, key = [], FIELDS['amount_key']
    spec = FIELDS['resource_actions']
    for n in sorted((n for n in ix.nodes.values() if n['type'] == 'event' and n.get('action')),
                    key=lambda n: n['order']):
        a = n['action']
        rule = spec.get(a.get('action'))
        if not rule:
            continue
        debit = (n.get('result') or {}).get('debit')
        batch = [k[0] for k in ix.inn.get(n['id'], {}) if k[2] == 'contains']
        flows.append(dict(kind=a['action'], at=n['id'], event=n['title'], side=a.get('side'),
                          account=a.get(rule['account']), to=a.get(rule['to']) if rule.get('to') else None,
                          amount=rule['sign'] * a.get(key, rule.get('amount', 0)), unit=key,
                          before=debit[0] if debit else None, after=debit[1] if debit else None,
                          purpose=a.get('purpose'), batch=batch[0] if batch else None, turn=n['turn'], sop=n['sop']))
    holdings, assigned = [], []
    if ix.memory:
        old, olda = {}, {}
        for seq, s, log in ix.memory['versions']:
            at = ix.id('rev', seq)
            new = {h['id']: h for h in s.get('holdings') or []}
            for k, h in new.items():
                o = old.get(k)
                base = dict(at=at, memory_seq=seq, holding=k, account=h.get('account'), owner=h.get('owner'),
                            purpose=h.get('purpose'), unit='T')
                g, p, rl = (int(h.get(x) or 0) for x in ('granted_T', 'paid_T', 'released_T'))
                og, op, orl = (int((o or {}).get(x) or 0) for x in ('granted_T', 'paid_T', 'released_T'))
                if g != og:
                    holdings.append(dict(base, kind='reserve', amount=g - og))
                if p != op:
                    holdings.append(dict(base, kind='pay', amount=p - op, events=[
                        e for e in str(h.get('paid_event') or '').split('|') if e]))
                if rl != orl:
                    holdings.append(dict(base, kind='release', amount=rl - orl))
                if o and (o.get('owner'), o.get('account')) != (h.get('owner'), h.get('account')):
                    holdings.append(dict(base, kind='reassign', amount=0, was=dict(owner=o.get('owner'),
                                                                                  account=o.get('account'))))
            for k, o in old.items():
                if k not in new:
                    holdings.append(dict(at=at, memory_seq=seq, holding=k, account=o.get('account'),
                                         owner=o.get('owner'), purpose=o.get('purpose'), unit='T', kind='closed',
                                         amount=0))
            old = new
            rows = {r['id']: r for r in s.get('support') or [] if r.get('type') == 'assignment'}
            for k, r in rows.items():
                if olda.get(k) != r:
                    assigned.append(dict(at=at, memory_seq=seq, id=k, kind='assign' if k not in olda else 'change',
                                         refs=[x for x in str(r.get('refs') or '').split('|') if x],
                                         asset=r.get('asset_id'), text=r.get('text'), source=r.get('source')))
            for k in olda:
                if k not in rows:
                    assigned.append(dict(at=at, memory_seq=seq, id=k, kind='unassign'))
            olda = rows
    totals = {}
    for f in flows:
        t = totals.setdefault(str(f['account']), dict(spent=0, received=0, reserved=0, paid=0, released=0))
        t['spent' if f['amount'] < 0 else 'received'] += abs(f['amount'])
        if f['to']:
            totals.setdefault(str(f['to']), dict(spent=0, received=0, reserved=0, paid=0, released=0))[
                'received'] += abs(f['amount'])
    for h in holdings:
        t = totals.setdefault(str(h['account']), dict(spent=0, received=0, reserved=0, paid=0, released=0))
        name = dict(reserve='reserved', pay='paid', release='released').get(h['kind'])
        if name:
            t[name] += h['amount']
    result = dict(flows=flows, holdings=holdings, assignments=assigned, totals=totals)
    if plan is not None:
        result['journal'] = resource_journal(plan,flows)
    return result



def batches(ix):
    out = []
    for b in sorted((n for n in ix.nodes.values() if n['type'] == 'batch'), key=lambda n: n['order']):
        files, events, receipts, revisions = {}, [], [], []
        for (src, dst, rel) in ix.out.get(b['id'], {}):
            n = ix.nodes[dst]
            if n['type'] == 'file':
                files[rel] = dict(id=n['id'], sha256=n['sha256'], path=n.get('path'))
            elif n['type'] == 'event':
                events.append(dict(id=n['id'], event=n['title'], action=(n.get('action') or {}).get('action'),
                                   dice=n.get('dice'), debit=(n.get('result') or {}).get('debit')))
            elif n['type'] == 'revision':
                revisions.append(n['id'])
        for (src, dst, rel) in ix.inn.get(b['id'], {}):
            if rel == 'receipt':
                receipts.append(src)
        executed = [k[0] for r in receipts for k in ix.inn.get(r, {}) if k[2] == 'answered']
        out.append(dict(id=b['id'], sha=b['sha'], root=b.get('root'), on_disk=bool(b.get('on_disk')),
                        start=b.get('start'), end=b.get('end'), request=b.get('request'), files=files,
                        events=events, dice=[dict(event=e['event'], dice=e['dice']) for e in events if e['dice']],
                        receipts=receipts, instructions=executed, memory=revisions,
                        problems=b.get('problems') or [], journal=b.get('journal'),
                        verification=b.get('verification'), turn=b['turn'], sop=b['sop']))
    return out



def incidents(ix):
    out = []

    def put(kind, node, why, **more):
        out.append(dict(dict(kind=kind, at=node['id'], why=why, target=node['target'], seq=node['seq'],
                             turn=node['turn'], sop=node['sop']), **more))
    order = list(_journal(ix))
    for i, (ins, rep) in enumerate(order):
        b, r = ins['data'], rep['data'] if rep else {}
        nxt = order[i + 1][0] if i + 1 < len(order) else None
        if b['kind'] == 'RECOVER':
            f = b.get('frozen') or {}
            put('freeze', ins, f.get('why'), frozen=ix.id('ins', (f.get('instruction') or {}).get('id')),
                receipt=f.get('receipt'))
            if rep:
                after = nxt['data'] if nxt else {}
                ok = r.get('status') == 'confirmed' and after.get('kind') not in ('STOP', 'RECOVER')
                put('recover', rep, r.get('why') or r.get('status'), status=r.get('status'), recovered=ok,
                    then=nxt and nxt['id'])
        elif b['kind'] in RECEIPTS and rep and r.get('status') in ('unclear', 'rejected', 'retry'):
            put(r['status'], rep, r.get('why') or r.get('defects'), defects=r.get('defects'),
                then=nxt and nxt['id'])
        elif b['kind'] == 'WAIT' and b.get('choice') == 'confirm' and rep and r.get('approve') is False:
            put('unconfirmed', rep, r.get('defects'), about=ix.id('ins', b.get('about')))
        elif b['kind'] == 'WAIT' and b.get('choice') == 'unresolved':
            put('handover', ins, b.get('reason'), key=b.get('key'), answered=bool(rep),
                answer={k: r[k] for k in ('proceed', 'publish', 'batch', 'grant') if k in r})
        elif b['kind'] == 'STOP':
            put('stop', ins, b.get('reason'), resumed=bool(rep and r.get('continue')))
        elif b['kind'] == 'VALIDATE' and rep and r.get('status') != 'ok':
            put('invalid_start', rep, r.get('reason'))
    for n in ix.nodes.values():
        if n['type'] == 'attempt' and n['outcome'] == 'revoked':
            put('revoked', n, n['data']['reasons'], step=n['data']['step'])
        if n['type'] == 'batch' and n.get('problems'):
            put('batch', n, n['problems'], root=n.get('root'))
    if ix.memory:
        for i, f in enumerate(ix.memory['head'].get('faults') or []):
            out.append(dict(kind='fault', at=ix.id('rev', ix.memory['head']['seq']), why=f, target=None, seq=i,
                            turn=None, sop=None))
    if ix.store is not None:
        for r in ix.store.io(ix.scope):
            if not r['ok']:
                near = ix.ins.get(r['step']) or {}
                out.append(dict(kind='tool_error', at=ix.id('io', r['n']), why=r['response'], target=near.get('target'),
                                seq=near.get('seq', 0), turn=near.get('turn'), sop=near.get('sop'), tool=r['name'],
                                step=r['step']))
    retries = {}
    for x in out:
        if x['kind'] == 'retry':
            retries[x['target']] = retries.get(x['target'], 0) + 1
            x['count'] = retries[x['target']]
    return sorted(out, key=lambda x: (x['seq'], x['kind']))



def rulings(ix):
    out = []
    for n in sorted((n for n in ix.nodes.values() if n['type'] == 'escalation'), key=lambda n: n['seq']):
        eid = n['id'].split('#', 1)[1]
        answer, by = None, None
        for ins, rep in _journal(ix):
            b, r = ins['data'], rep['data'] if rep else {}
            given = r['rulings'].get(eid) if isinstance(r.get('rulings'), dict) else None
            # 只认已生效的答复：发出了 ruling 事件，或是延期（延期不发事件）
            if isinstance(given, dict) and (ix.emit.get('ruling:' + eid) or given.get('decision') == 'defer'):
                answer, by = dict(given, at=rep['id']), b.get('focus')
            if b['kind'] == 'WAIT' and b.get('choice') == 'ruling' and rep and \
                    (b.get('pending') or {}).get('escalation') == eid:
                answer, by = dict(decision=r.get('decision'), text=r.get('text'), wake=r.get('wake'),
                                  at=rep['id']), b.get('to')
        delivered = [k[1] for k in ix.out.get(n['id'], {}) if k[2] == 'ruled']
        out.append(dict(kind='escalation', id=n['id'], source=n.get('source'), level=n['level'], to=n['target'],
                        request=n['data'], answer=answer, answered_by=by, delivered_to=delivered,
                        turn=n['turn'], sop=n['sop']))
    if ix.store is not None:
        for r in ix.store.annotations(ix.scope):
            if r['kind'] == 'ruling':
                out.append(dict(kind='annotation', id=ix.id('ann', r['n']), target=r['target'], by=r['by'],
                                decision=r['decision'], text=r['text'], superseded=r['superseded'], at=r['at']))
    if ix.memory:
        s = ix.memory['head']
        rules = s['records'].get(s.get('ruleset')) or {}
        for i, x in enumerate((rules.get('data') or {}).get('rulings') or []):
            out.append(dict(kind='rules', id=ix.id('rec', '{}@{}'.format(rules['id'], rules['rev'])), index=i, ruling=x))
        for seq, _, log in ix.memory['versions']:
            if log.get('decision'):
                out.append(dict(kind='memory_decision', id=ix.id('rev', seq), decision=log['decision'],
                                reason=log.get('reason'), refs=log.get('refs')))
    return out



def usage(ix):
    rows = ix.store.usage(ix.scope) if ix.store is not None else []
    total = {}
    by_level, by_turn = {}, {}

    def add(bucket, key, r):
        # 未提供的数据记为未知：和里只加实测值，全缺时为 None，缺几条记在 missing
        t = bucket.setdefault(str(key), dict(calls=0, tokens_in=None, tokens_out=None, ms=None))
        t['calls'] += 1
        for k in ('tokens_in', 'tokens_out', 'ms'):
            if r[k] is None:
                miss = t.setdefault('missing', {})
                miss[k] = miss.get(k, 0) + 1
            else:
                t[k] = (t[k] or 0) + r[k]
    counted, dup = _dedup(rows)
    by_decision = {}
    for r in counted:
        near = ix.ins.get(r['step']) or {}
        add(total, r['kind'] + ':' + r['name'], r)
        add(total, r['kind'], r)
        if r['kind'] == 'run':
            continue                        # 整段运行时间与子调用重叠，不并入按层、按回合、按决策的和
        if near:
            add(by_level, near.get('level') or near.get('kind'), r)
            add(by_turn, near.get('turn'), r)
        if r['step'] is not None:
            _decision_add(by_decision, r, add)
    atts = _attempts(ix)
    for n in atts:
        step = n['data']['step']
        if step and str(step).endswith('-MODEL') and str(step) not in by_decision:
            # 决策账里有这次决策，旁库却没有任何计量：次数、Token、时间都未知，不是零
            by_decision[str(step)] = dict(measured=False, requests=None, tool_calls=None, tokens_in=None,
                                          tokens_out=None, ms=None)
    calls = {}
    for n in atts:
        if n['data']['step'] and str(n['data']['step']).endswith('-MODEL'):
            c = calls.setdefault(str(n['level']), dict(attempts=0, first=None, last=None))
            c['attempts'] += 1
            c['first'] = c['first'] or n['data']['at']
            c['last'] = n['data']['at']
    budget = [dict(key=k, level=q['level'], used=q['used'], budget=q['budget'], status=q['status'])
              for k, q in sorted((ix.loop or {}).get('questions', {}).items()) if q['scope'] == ix.scope]
    return dict(rows=rows, total=total, by_level=by_level, by_turn=by_turn, model_attempts=calls, budget=budget,
                measured=bool(rows), by_decision=by_decision, duplicates=dup)


def _dedup(rows):
    """同一调用关联键（宿主 host_call 或核算工具 call_id）只计一次；重复投递列入 duplicates。"""
    out, seen, dup = [], set(), []
    for r in rows:
        extra = r.get('extra') or {}
        key = extra.get('host_call') or extra.get('call_id')
        if key is not None:
            key = (r['kind'], key)
            if key in seen:
                dup.append(r['n'])
                continue
            seen.add(key)
        out.append(r)
    return out, dup


def _decision_add(by_decision, r, add):
    holder = {}
    add(holder, 'x', r)
    one = holder['x']
    t = by_decision.setdefault(str(r['step']), dict(measured=True, requests=0, tool_calls=0, tokens_in=None,
                                                    tokens_out=None, ms=None, estimated=0, timeouts=0))
    extra = r.get('extra') or {}
    t['requests' if r['kind'] == 'model' else 'tool_calls'] += 1
    for k in ('tokens_in', 'tokens_out', 'ms'):
        if one[k] is not None:
            t[k] = (t[k] or 0) + one[k]
    for k, n in (one.get('missing') or {}).items():
        miss = t.setdefault('missing', {})
        miss[k] = miss.get(k, 0) + n
    t['estimated'] += bool(extra.get('estimated_budget'))
    t['timeouts'] += bool(extra.get('timeout') or extra.get('status') == 'timeout')


VIEWS = dict(model_calls=model_calls, tool_calls=tool_calls, plans=plans, lineage=lineage, resources=resources,
             batches=batches, incidents=incidents, rulings=rulings, usage=usage)
