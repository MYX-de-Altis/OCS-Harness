"""Filter host-enumerated instantiations and run the existing preflight against a VSAV."""
import copy
import hashlib
from pathlib import Path
import sys
from .core import ROOT, RULES, natural, require
from . import windows, engage
from vassal import l0


class LedgerView:
    """Read-only event and reservation projection. Never opens or initializes SQLite."""
    def __init__(self, ledger):
        self.ledger = ledger

    def reserved(self, exclude=None):
        return self.ledger['reserved']

    def duplicates(self, start, batch):
        duplicate = l0.digest(batch) in self.ledger['batch_shas']
        used = sorted(set(self.ledger['event_ids']).intersection(l0.events(batch)))
        return ({'status': 'published'} if duplicate else None,
                ['duplicate event ' + x for x in used])


def move_options(q, a, facts, data):
    """Enumerate normal, single-unit foot moves in the certified local profile."""
    from field_ops import Field
    cfg = q.src.get('movement')
    state = facts.previous.get('field', {})
    if not cfg or not q.src.get('profile') or not state:
        q.gap('missing_movement_profile', 'movement')
        return
    from .core import read
    path = Path(q.src['profile'])
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if (state.get('profile') != digest or state.get('phase') != q.clock['sop']
            or state.get('test') != (q.ctx['mode'] == 'trial')
            or state.get('first') != q.clock['first']):
        q.gap('stale_checkpoint', 'movement')
        return
    q.refs.append('profile:' + digest)
    actor = q.ctx['actor']
    seg = q.row()['segment']
    want_move = 'move' in a['operations']
    if a['item_id'] not in cfg['items'] or not (seg in windows.MOVE_SEGMENTS or (
            'release' in a['operations'] and seg in windows.RELEASE_SEGMENTS)):
        data['excluded'].append(dict(id='move', reason='wrong_item_or_window', evidence=['ocs:2.2']))
        return
    field = Field(facts.board, read(path), copy.deepcopy(state), strict=False)
    field.refresh()
    if not windows.attach(q, field, facts.previous):
        return
    if 'release' in a['operations']:
        for cand in windows.release_options(q, a, cfg, field, data, actor):
            yield cand
    if not want_move:
        return
    if seg not in windows.MOVE_SEGMENTS:
        data['excluded'].append(dict(id='move', reason='wrong_item_or_window', evidence=['ocs:2.2']))
        return
    enemy = next(s for s in q.ctx['sides'] if s != actor)
    for uid in sorted(set(a['entity_ids'] or cfg['units'])):
        if (uid not in cfg['units'] or uid not in field.profiles or uid in field.missing
                or field.loc(uid) not in field.tiles):
            q.gap('unmapped_unit', 'movement', uid)
            continue
        stats = field.stats(uid)
        if stats['side'] != actor or stats['kind'] != 'ground' or stats.get('mobility') != 'leg':
            q.gap('unsupported_unit', 'movement', uid)
            continue
        if q.conditions(cfg['units'][uid]) is not True:
            data['excluded'].append(dict(id=uid, reason='precondition', evidence=['ocs:7.0']))
            continue
        if not windows.gate(q, field, uid, data):        # 7.0a、11.0a 反应与进击的逐单位资格
            continue
        if (stats['dg'] or field.markers(stats['hex'], 'Strategic Movement')
                or uid in field.p.get('stationary', [])):
            q.gap('unsupported_move_mode', 'movement', uid)
            continue
        routes = field.route(uid)
        if any(not isinstance(h, str) for h in a['targets']):
            q.gap('unmapped_target', 'targets')
            continue
        if not a['targets']:
            q.gap('sector_only', 'targets')
        for dest in sorted(set(a['targets'] or routes)):
            key = 'move-' + l0.digest([a['item_id'], uid, dest])
            refs = ['ocs:7.0', 'ocs:4.8', 'profile:' + digest]
            if dest not in field.tiles:
                q.gap('unmapped_target', 'targets', dest)
                continue
            if dest not in routes or not routes[dest]['path'] or stats['mp_left'] <= 0:
                data['excluded'].append(dict(id=key, reason='no_local_route', evidence=refs))
                continue
            steps = routes[dest]['path']
            if any(field.markers(h, enemy + ' Supply') or field.markers(h, 'Airbase')
                   or field.unknown.get(h) or field.group(h, enemy) for h in steps):
                q.gap('occupation_check_required', 'targets', dest)
                continue
            task = dict(op='move', units=[uid], target=dest, path=steps)
            yield dict(id=key, item_id=a['item_id'], op='move', entity_ids=[uid], target=dest,
                       costs=[dict(account=uid, resource='MP', amount=routes[dest]['mp'], unit='MP')],
                       requires=sorted(cfg['units'][uid]), rule_refs=refs,
                       batch=dict(tasks=[task], authority=[actor]))


def native_pack(q):
    """原生核算要求数据包声明存档能解析的格号体系（pack.json grid.adapter），不按模组名判断。"""
    from perception import base, reader
    try:
        pack = base.Pack(q.pack_dir)
    except base.PerceptionError:
        q.gap('invalid_pack', 'pack_dir')
        return False
    if not (pack.meta.get('grid') or {}).get('adapter'):
        q.gap('missing_pack_grid', 'pack', 'grid')
        return False
    if reader.grid(pack) is None:
        q.gap('unsupported_grid_adapter', 'pack', 'grid', pack.meta['grid']['adapter'])
        return False
    folder = str(ROOT / 'vassal')
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import board
    board.use_pack(pack)       # 原生核算的格号、相邻、距离都按这份数据包的格网表算
    return True


def stamp(q, row, cand, missing):
    """候选的行动方、回合归属、时窗和缺项（核算未覆盖、留待结算时产生的项）。"""
    owner, actor = windows.roles(q, row)
    spec = RULES['task_windows'].get(cand['op']) or RULES['native_windows'].get(cand['op']) or {}
    return dict(cand, actor=actor, owner=owner, missing=list(missing),
                window=dict(turn=q.clock['turn'], sop=q.clock['sop'], segment=row['segment'],
                            segments=list(spec.get('segments', [row['segment']])), ref=spec.get('ref')))


def preflight(q, a, batches, data, movement, engaging=()):
    # Import in the same way as vassal/check.py CLI (absolute sibling imports).
    folder = str(ROOT / 'vassal')
    if folder not in sys.path:
        sys.path.insert(0, folder)
    from vassal import check
    cfg = dict(side=q.ctx['actor'], sides=q.ctx['sides'], source=q.src['vsav'],
               profile=q.src.get('profile'))
    if q.src.get('startup'):
        cfg['startup'] = q.src['startup']
    facts = check.Facts(q.ctx['snapshot'], cfg)
    if facts.board is None or facts.board.phase != q.clock['sop']:
        q.gap('snapshot_mismatch', 'vsav')
        return
    if (facts.previous.get('pending') or facts.previous.get('first', q.clock['first']) != q.clock['first']
            or facts.previous.get('field', {}).get('test', False) and q.ctx['mode'] == 'live'):
        q.gap('checkpoint_mismatch', 'vsav')
        return
    facts.execlog = LedgerView(q.src['ledger'])
    if movement:
        batches.extend(move_options(q, a, facts, data))
    if engaging:
        batches.extend(engage.options(q, a, facts, data, engaging))
    for candidate in batches:
        payload = dict(instruction=dict(clock=q.clock, kind='MODEL', item=a['item_id']),
                       report=dict(batch=candidate['batch']), snapshot=q.ctx['snapshot'])
        result = check.check(payload, cfg, facts=facts)
        # The order checker always reports future combat resolution as out of scope.
        # Only this exact notice is irrelevant for one uncontested foot move.
        if candidate['op'] in ('move', 'release') and result['unchecked'] == [
                '防守方资格、领攻领防、奇袭与 CRT、拦截与防空、分损和退却在结算时逐步产生，不属于执行前核算']:
            result['unchecked'] = []
        yield candidate, result


def legal(q, a):
    data = dict(candidates=[], excluded=[])
    row = q.row()
    if (q.src.get('sop') is not None
            or not q.ctx['snapshot'] or not q.src.get('vsav') or 'pending' not in q.src):
        q.gap('missing_native_context', 'vsav')
        return q.result(data)
    if not q.table('rules') or not native_pack(q):     # 模组、数据包一律经数据包核对，不按模组名
        return q.result(data)
    if q.src['pending'] or not q.actor(row):
        q.gap('pending_or_unknown_actor', 'pending')
        return q.result(data)
    ledger = q.src.get('ledger', {})
    if (ledger.get('item_id') != a['item_id'] or ledger.get('reserved') != a['reservations']
            or not all(natural(x) for x in a['reservations'].values())
            or not all(k in ledger for k in ('event_ids', 'batch_shas'))):
        q.gap('stale_reservations_or_ledger', 'reservations')
        return q.result(data)
    q.noted('ledger')                                  # 账给了、但预留没有核实：候选照算，不算查全
    actor = q.actor(row)
    authorized = (actor == q.ctx['actor'] == q.ctx['viewer'] == q.ctx['side']
                  and q.ctx['permission'] == 'execute' and q.ctx.get('item_id', a['item_id']) == a['item_id'])
    todo = {}
    for op in sorted(set(a['operations'])):
        if op in ('move', 'release') or op in engage.OPS:
            if not authorized:
                data['excluded'].append(dict(id=op, reason='unauthorized', evidence=['ocs:2.2']))
            continue
        if op not in ('spend', 'transfer', 'cleanup', 'refit') or op not in q.src.get('options', {}):
            q.gap('operation_not_covered', 'options', op)
            continue
        for opt in q.src['options'][op]:
            params, refs = opt['params'], opt['rule_refs']
            require(refs and not set(params).intersection(('action', 'event')), 'invalid option')
            ids = params.get('ids', [])
            target = {'spend': params.get('source'),
                      'transfer': params.get('destination'), 'refit': params.get('base'),
                      'cleanup': params.get('side')}.get(op)
            if (a['entity_ids'] and (not ids or not set(ids).issubset(a['entity_ids']))) or (
                    a['targets'] and target not in a['targets']):
                continue
            key = op + '-' + l0.digest([a['item_id'], op, params])
            action = dict(params, action=op, event=key + '-' + l0.digest(q.clock))
            q.refs.extend(refs)
            reason = None
            if not authorized or a['item_id'] not in opt['items'] or opt['actor'] != actor:
                reason = 'unauthorized'
            elif row['segment'] not in opt['segments']:
                reason = 'wrong_window'
            elif q.conditions(opt['when']) is not True:
                reason = 'precondition'
            elif op in ('spend', 'transfer', 'refit') and not isinstance(params.get('source'), str):
                q.gap('unnamed_resource_account', 'options', key)
                reason = 'unnamed_resource_account'
            elif l0.validate([action]):
                reason = 'invalid_batch'
                q.gap('invalid_batch', 'options', key)
            if reason:
                data['excluded'].append(dict(id=key, reason=reason, evidence=refs))
                continue
            costs = []
            if op in ('refit', 'spend', 'transfer'):
                n = (RULES['limits']['refit_cost_T']['value'] if op == 'refit' else params['amount_T'])
                costs.append(dict(account=params['source'], resource='SP', amount=n, unit='T'))
            candidate = dict(id=key, item_id=a['item_id'], op=op, entity_ids=ids, target=target,
                             costs=costs, requires=sorted(opt['when']), rule_refs=refs, batch=[action])
            require(key not in todo or todo[key] == candidate, 'ambiguous option')
            todo[key] = candidate
    movement = authorized and bool({'move', 'release'}.intersection(a['operations']))
    engaging = [op for op in engage.OPS if authorized and op in a['operations']]
    if todo or movement or engaging:
        for cand, result in preflight(q, a, [todo[k] for k in sorted(todo)], data, movement, engaging):
            if cand['op'] in engage.OPS:
                # 交战类：结算时才产生的项（CRT、分损、拦截等）不算执行前缺陷，列入 missing；
                # 关键未核（status verify）与缺陷一样不得进候选。
                if result.get('status') == 'verify':
                    q.gap('unchecked_precondition', 'options', cand['id'])
                if result['ok'] and result.get('status') == 'pass':
                    if result.get('auto_internals'):
                        cand = engage.on_internals(cand, result['auto_internals'])
                    data['candidates'].append(stamp(q, row, cand, result['unchecked']))
                else:
                    data['excluded'].append(dict(id=cand['id'], evidence=cand['rule_refs'],
                                                 reason=' / '.join(result['defects'] or result['critical'])))
                continue
            if result['unchecked']:
                q.gap('unchecked_precondition', 'options', cand['id'])
            if result['ok'] and not result['unchecked']:
                data['candidates'].append(stamp(q, row, cand, []))
            else:
                data['excluded'].append(dict(id=cand['id'], evidence=cand['rule_refs'],
                                             reason=' / '.join(result['defects'] + result['unchecked'])))
    return q.result(data, bool(data['candidates'] or data['excluded']))
