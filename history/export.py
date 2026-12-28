"""历史状态重建、复盘导出、归档和清理。只读来源库；导出写到调用方给的新目录，清理只动 history 自己的旁库。Python 3.6+。"""
import csv
import json
from pathlib import Path

from .index import HERE, RECEIPTS, HistoryError, as_scope, canon, scope_parts, sha_file
from .query import brief
from .store import now
from .views import VIEWS

POLICY = json.loads((HERE / 'policy.json').read_text(encoding='utf-8'))
STATUS = dict(accepted='decided', rejected='open', repeat='open', revoked='open', escalated='escalated',
              waiting='waiting', done='closed', dropped='closed')
APPROXIMATE = ['items 只有报入时的内容，状态变化未重放', 'plans 的 hold、waived 状态', 'frozen、confirm、answer、retries',
               '未确认回执带来的事实']


def _fold(journal, seq):
    """按日志顺推出第 seq 步时的调度状态。只用日志里写明的内容，推不出的字段不编。"""
    s, open_ = None, None
    for row in journal:
        if row['seq'] > seq:
            break
        b, kind = row['body'], row['kind']
        if kind == 'init':
            clock = dict(turn=1, sop=0, first=None)
            clock.update(b.get('clock') or {})
            s = dict(game=b['game'], side=b['side'], sides=list(b.get('sides', [])), branch=b.get('branch', 'main'),
                     permission=b.get('permission', 'plan_only'), clock=clock, snapshot=b.get('snapshot'),
                     pending=b.get('pending'), facts=dict(b.get('facts') or {}), stop=b.get('stop'),
                     directions=list(b.get('directions') or []), plans={}, items={}, seen_events=[], open=None)
            continue
        if kind == 'instruction':
            open_ = b
            s['clock'], s['snapshot'], s['open'] = dict(b['clock']), b['snapshot'], dict(id=b['id'], kind=b['kind'])
            continue
        ins = open_ if kind == 'report' else None
        if kind == 'report':
            s['open'] = open_ = None
        receipt = ins and ins['kind'] in RECEIPTS
        if receipt and b.get('status') != 'confirmed':
            continue
        if 'snapshot' in b and b['snapshot']:
            s['snapshot'] = b['snapshot']
        if 'pending' in b:
            s['pending'] = b['pending']
        if b.get('first'):
            s['clock']['first'] = b['first']
        if ins and ins['kind'] == 'ADVANCE':
            s['clock'] = dict(ins['to'])
        if ins and ins['kind'] == 'WAIT' and isinstance(b.get('clock'), dict):
            s['clock'].update(b['clock'])
        s['facts'].update(b.get('facts') or {})
        if 'directions' in b:
            s['directions'] = list(b['directions'])
        for i in b.get('items') or []:
            if isinstance(i, dict) and i.get('id'):
                s['items'].setdefault(i['id'], dict(status='ready')).update(i)
        for k in b.get('invalidate') or []:
            p = s['plans'].setdefault(k, dict(status='missing', version=0))
            if p['status'] == 'valid':
                p['status'] = 'stale'
        for k, body in (b.get('plans') or {}).items() if kind == 'note' else []:
            s['plans'].setdefault(k, dict(status='missing', version=0)).update(
                {x: body[x] for x in ('status', 'version') if x in body})
        for e in b.get('events') or []:
            if e not in s['seen_events']:
                s['seen_events'].append(e)
            if str(e).startswith('plan:') and '@' in str(e):
                k, v = str(e)[5:].rsplit('@', 1)
                s['plans'][k] = dict(status='valid', version=int(v))
    return s


def _ledger_at(ix, seq):
    out, last = {}, 0
    L = ix.loop
    rep = {r['body'].get('id'): r['seq'] for r in L['journal'] if r['kind'] == 'report'}
    ins = {r['body'].get('id'): r['seq'] for r in L['journal'] if r['kind'] == 'instruction'}
    for a in L['attempts']:
        q = L['questions'].get(a['key'])
        if not q or q['scope'] != ix.scope:
            continue
        last = rep.get(a['step'], ins.get(a['step'], last))
        if last > seq:
            continue
        o = out.setdefault(a['key'], dict(key=a['key'], ident=q['ident'], level=q['level'], attempts=[],
                                          status='open', result=None))
        o['attempts'].append(dict(n=a['n'], outcome=a['outcome'], grounds=a['grounds'], step=a['step'], at=a['at']))
        o['status'] = STATUS[a['outcome']]
        if a['outcome'] == 'accepted':
            o['result'] = a['result']
        elif a['outcome'] == 'revoked':
            o['result'] = None
    return sorted(out.values(), key=lambda o: o['attempts'][0]['n'])


def rebuild(ix, seq=None, memory_seq=None, full=False):
    """重建某一步的调度状态、决策账和记忆库读点。

    调度状态：当前一步直接取库；旁库有该步快照时取快照；否则按日志顺推，标 exact=false 并列出不精确的字段。
    记忆库：按版本号取该版本的完整快照，没有就拒绝，不拿当前盘面代替。
    """
    out = dict(ok=True, scope=ix.scope)
    if ix.loop and ix.loop['state']:
        L = ix.loop
        head = L['seq']
        at = head if seq is None else seq
        if isinstance(at, bool) or not isinstance(at, int) or not 1 <= at <= head:
            raise HistoryError('out_of_range', '调度器步号取 1 到 {}'.format(head))
        derived = _fold(L['journal'], at)
        snap = ix.store.snapshot(ix.scope, at) if ix.store is not None and at != head else None
        state = L['state'] if at == head else snap['state'] if snap else None
        loop = dict(seq=at, head=head, exact=state is not None,
                    source='state' if at == head else 'snapshot' if snap else 'journal')
        if state is not None:
            core = ('clock', 'snapshot', 'directions', 'seen_events', 'pending')
            loop['check'] = dict(
                differs=[k for k in core if derived[k] != state[k]] +
                ['plans' for _ in [0] if {k: p['version'] for k, p in derived['plans'].items() if p['version']} !=
                 {k: p['version'] for k, p in state['plans'].items() if p['version']}])
            loop['state'] = state if full else {k: state[k] for k in (
                'game', 'side', 'branch', 'permission', 'clock', 'snapshot', 'pending', 'facts', 'directions',
                'stop', 'seen_events')}
            if not full:
                loop['state'].update(
                    plans={k: dict(status=p['status'], version=p['version']) for k, p in state['plans'].items()},
                    items={k: i['status'] for k, i in state['items'].items()},
                    open=state['open'] and dict(id=state['open']['id'], kind=state['open']['kind']),
                    frozen=bool(state.get('frozen')), stopped=state.get('stopped'),
                    escalations={k: e['status'] for k, e in state['escalations'].items()})
        else:
            loop.update(state=derived, approximate=APPROXIMATE)
        loop['ledger'] = _ledger_at(ix, at)
        out['loop'] = loop
    elif seq is not None:
        raise HistoryError('bad_request', '没有调度器库，不能按调度步号重建')
    if ix.memory:
        versions = {v[0]: v[1] for v in ix.memory['versions']}
        head = ix.memory['head']['seq']
        at = head if memory_seq is None else memory_seq
        if at not in versions:
            raise HistoryError('not_found', '记忆库该时点没有已保存快照，拒绝用当前盘面代替')
        s = versions[at]
        live = {k: r for k, r in s['records'].items() if r['since'] <= s['seq'] and
                (r['until'] is None or s['seq'] < r['until'])}
        mem = dict(seq=at, head=head, exact=True, scope=s['scope'], viewer=s['viewer'], snapshot=s['snapshot'],
                   simulation_only=s['simulation_only'], origin=s.get('origin'),
                   records=[dict(id=k, kind=r['kind'], level=r['level'], rev=r['rev'], title=r['title'],
                                 status=r['data'].get('status')) for k, r in sorted(live.items())],
                   holdings=s.get('holdings') or [], pending=(s.get('checkpoint') or {}).get('pending'),
                   phase=(s.get('checkpoint') or {}).get('phase'), bindings=s.get('bindings') or {},
                   batches=len(s.get('batches') or []), events=sorted(s.get('actions') or {}))
        if full:
            mem['state'] = s
        out['memory'] = mem
    elif memory_seq is not None:
        raise HistoryError('bad_request', '没有记忆库，不能按记忆库版本重建')
    return out


# 导出 ---------------------------------------------------------------------
def _write(path, text):
    with open(str(path), 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)


def export(ix, out, seq=None, memory_seq=None):
    """把当前范围的历史导出成复盘用的文件夹。属于己方私有资料，含未公开的计划和依据。"""
    out = Path(str(out))
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise HistoryError('exists', '导出目录须为新目录或空目录：' + str(out))
    out.mkdir(parents=True, exist_ok=True)
    nodes = sorted(ix.nodes.values(), key=lambda n: n['order'])
    _write(out / 'events.jsonl', ''.join(canon(brief(n, True)) + '\n' for n in nodes))
    _write(out / 'edges.jsonl', ''.join(canon(e) + '\n' for e in ix.edges))
    with open(str(out / 'index.csv'), 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        w.writerow(['id', 'type', 'kind', 'turn', 'sop', 'level', 'direction', 'target', 'title', 'units'])
        for n in nodes:
            w.writerow([n['id'], n['type'], n.get('kind') or '', n['turn'], n['sop'], n['level'], n['direction'],
                        n['target'], n['title'], '|'.join(n['units'])])
    _write(out / 'views.json', json.dumps({k: fn(ix) for k, fn in sorted(VIEWS.items())}, ensure_ascii=False,
                                          sort_keys=True, indent=1))
    _write(out / 'state.json', json.dumps(rebuild(ix, seq, memory_seq, full=True), ensure_ascii=False,
                                          sort_keys=True, indent=1))
    if ix.store is not None:
        _write(out / 'annotations.jsonl', ''.join(canon(r) + '\n' for r in ix.store.annotations(ix.scope)))
    files = {p.name: dict(sha256=sha_file(p), bytes=p.stat().st_size) for p in sorted(out.iterdir())}
    manifest = dict(v=1, scope=ix.scope, parts=scope_parts(ix.scope), made_at=now(), private=True,
                    counts=ix.summary()['types'], edges=len(ix.edges), files=files,
                    sources=dict(
                        loop=ix.loop and dict(path=ix.loop['path'], seq=ix.loop['seq'], sha256=sha_file(ix.loop['path'])),
                        memory=ix.memory and dict(path=ix.memory['path'], seq=ix.memory['head']['seq'],
                                                  sha256=sha_file(ix.memory['path'])),
                        batches=[dict(root=b['root'], sha=b['sha'], request=b['files']['request']['sha256'])
                                 for b in ix.batches]),
                    unlinked_batches=ix.unlinked, policy=POLICY['version'])
    _write(out / 'manifest.json', json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=1))
    return dict(ok=True, out=str(out.resolve()), files=sorted(files) + ['manifest.json'], events=len(nodes),
                manifest=sha_file(out / 'manifest.json'))


def verify(folder):
    """核对导出目录：清单里的每个文件都在且指纹相符。"""
    folder = Path(str(folder))
    if not (folder / 'manifest.json').is_file():
        raise HistoryError('not_found', '不是导出目录：' + str(folder))
    m = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
    bad = [name for name, f in sorted(m['files'].items())
           if not (folder / name).is_file() or sha_file(folder / name) != f['sha256']]
    return dict(ok=not bad, scope=m['scope'], changed=bad, manifest=sha_file(folder / 'manifest.json'))


# 归档、清理和分支隔离 ---------------------------------------------------------
def formal(scope):
    return scope_parts(scope)['branch'] in POLICY['formal_branches']


def archive(ix, store, out):
    """导出并在旁库登记归档。登记后，该步之前的输入输出留档和状态快照才允许清理。"""
    r = export(ix, out)
    upto = ix.loop['seq'] if ix.loop else 0
    store.log_archive(ix.scope, r['out'], r['manifest'], upto)
    return dict(r, archived=True, upto=upto)


def _step_seq(step):
    head = str(step or '').split('-')[0]
    return int(head) if head.isdigit() else None


def prune(ix, store, before):
    """清掉旁库里已归档的大块内容：早于 before 步的状态快照和输入输出原文（保留指纹）。批注、裁定和用量不清。"""
    if isinstance(before, bool) or not isinstance(before, int) or before < 1:
        raise HistoryError('bad_request', 'before 须为正整数步号')
    ok = [a for a in store.archived(ix.scope) if a['upto'] >= before - 1]
    good = None
    for a in reversed(ok):
        try:
            v = verify(a['path'])
        except (HistoryError, OSError, ValueError):
            continue
        if v['ok'] and v['manifest'] == a['manifest'] and v['scope'] == ix.scope:
            good = a
            break
    if not good:
        raise HistoryError('not_archived', '没有覆盖到第 {} 步且仍完好的归档，先归档再清理'.format(before - 1))
    db = store.db
    db.execute('begin immediate')
    try:
        snaps = db.execute('delete from snapshot where scope=? and seq<?', (ix.scope, before)).rowcount
        blanked = 0
        for r in db.execute('select n,step from io where scope=? and request is not null', (ix.scope,)).fetchall():
            n = _step_seq(r['step'])
            if n is not None and n < before:
                db.execute('update io set request=null, response=null where n=?', (r['n'],))
                blanked += 1
        db.execute('commit')
    except BaseException:
        db.execute('rollback')
        raise
    return dict(ok=True, scope=ix.scope, before=before, snapshots=snaps, io_blanked=blanked, archive=good['path'])


def drop_branch(store, scope, confirm):
    """删掉一个试算分支在旁库里的全部内容。正式分支受保护；来源库和导出目录不动。"""
    scope = as_scope(scope)
    if formal(scope):
        raise HistoryError('protected', '正式分支的历史不能整体删除：' + scope)
    if confirm != scope:
        raise HistoryError('bad_request', '须用 confirm 原样重复要删除的范围')
    db, counts = store.db, {}
    db.execute('begin immediate')
    try:
        for table in ('annotation', 'usage', 'io', 'snapshot', 'archive'):
            counts[table] = db.execute('delete from {} where scope=?'.format(table), (scope,)).rowcount
        db.execute('commit')
    except BaseException:
        db.execute('rollback')
        raise
    return dict(ok=True, scope=scope, deleted=counts)

