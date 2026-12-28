"""反应与进击窗口接入 turn_tools：actions.legal 的逐单位门槛与释放候选，phase.survey 的枚举器。

- legal.move_options 在 reaction_move、exploit_move 环节调用 gate()：只放行本阶段已释放的预备或进击模式
  单位，额度按 modes.factor；未知模式记缺口，不当合法。
- release_options()：在 task_windows.release 列出的环节，为可释放的预备生成 op=release 的候选。
- ENUMERATORS：给 loop/runtime.py Runtime.bind_survey(host, enumerators=windows.ENUMERATORS) 用，
  reaction、exploitation 两个主题按单位列出合格单位、授权方、可用额度和放弃选项（choices）。
环节名取 rules/ocs43.json task_windows，回合归属取 memory-design/sop.csv 的 turn_owner。
"""
import copy
import hashlib
import sys
from pathlib import Path

from .core import ROOT, RULES, Query, read
from vassal import l0

MOVE_SEGMENTS = tuple(RULES['task_windows']['move']['segments'])
RELEASE_SEGMENTS = tuple(RULES['task_windows']['release']['segments'])
GROUP_REFS = {'reaction': ['ocs:7.0a', 'ocs:5.7b'], 'exploitation': ['ocs:11.0a', 'ocs:11.0b', 'ocs:5.7b']}


def _vassal():
    folder = str(ROOT / 'vassal')
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import modes
    import action_windows
    return modes, action_windows


def roles(q, row):
    """(玩家回合归属, 本环节行动方)。切换行动方不改变回合归属。"""
    actor = q.actor(row)
    first = q.clock['first']
    owner = None
    if row['turn_owner'] in ('first', 'second') and first is not None:
        owner = first if row['turn_owner'] == 'first' else next(s for s in q.ctx['sides'] if s != first)
    return owner, actor


def attach(q, field, previous):
    """挂模式账。反应、进击环节缺账时记缺口并返回 False；移动阶段缺账保持旧行为。"""
    modes, _ = _vassal()
    led = modes.attach(field, (previous or {}).get('modes'), q.clock['sop'])
    if led is None and q.row()['segment'] in RELEASE_SEGMENTS:
        q.gap('missing_mode_ledger', 'movement', 'mode_markers')
        return False
    return True


def gate(q, field, uid, data):
    """反应、进击移动环节的逐单位资格。True 表示可按 field.route 列路线（额度已由 modes.apply 折算）。"""
    if q.row()['segment'] not in RELEASE_SEGMENTS:
        return True
    modes, _ = _vassal()
    st = modes.status(field, uid)
    if not st['known']:
        q.gap('unknown_mode', 'movement', uid)
        return False
    f = modes.factor(field, st)
    if f is None:
        q.gap('missing_mode_factor', 'movement', uid)
        return False
    g = modes.group(modes.sop_of(field))
    if not f:
        data['excluded'].append(dict(id='move-' + uid, reason='not_released_or_exploit', evidence=GROUP_REFS[g]))
        return False
    return True


def release_options(q, a, cfg, field, data, actor):
    modes, _ = _vassal()
    seg = q.row()['segment']
    refs = GROUP_REFS.get(modes.group(q.clock['sop']), ['ocs:5.7b'])
    if seg not in RELEASE_SEGMENTS:
        data['excluded'].append(dict(id='release', reason='wrong_window', evidence=['ocs:5.7b']))
        return
    for uid in sorted(set(a['entity_ids'] or cfg['units'])):
        if (uid not in cfg['units'] or uid not in field.profiles or uid in field.missing
                or field.loc(uid) not in field.tiles):
            q.gap('unmapped_unit', 'release', uid)
            continue
        if field.profiles[uid]['side'] != actor:
            continue
        if q.conditions(cfg['units'][uid]) is not True:
            data['excluded'].append(dict(id='release-' + uid, reason='precondition', evidence=refs))
            continue
        st = modes.status(field, uid)
        if not st['known']:
            q.gap('unknown_mode', 'release', uid)
            continue
        if st['mode'] != 'reserve' and not st['released']:
            continue                                    # 没有预备可释放，不是候选也不是缺口
        why = modes.release_reasons(field, uid, actor)
        key = 'release-' + l0.digest([a['item_id'], uid, q.clock])
        if why:
            data['excluded'].append(dict(id=key, reason='not_releasable: ' + '；'.join(why), evidence=refs))
            continue
        task = dict(op='release', units=[uid])
        yield dict(id=key, item_id=a['item_id'], op='release', entity_ids=[uid], target=field.loc(uid),
                   costs=[], requires=sorted(cfg['units'][uid]), rule_refs=list(refs),
                   batch=dict(tasks=[task], authority=[actor]))


# ---- phase.survey 枚举器（duties.collect 形状） ----

def _result(q, data):
    return q.result(data, bool(data['obligations'] or data['choices']))


def _enumerate(req, source, pack_dir, group):
    modes, action_windows = _vassal()
    ctx = req['ctx']
    q = Query(ctx, source, pack_dir=pack_dir)
    row = q.row()
    data = dict(obligations=[], choices=[])
    sop = q.clock['sop']
    if modes.group(sop) != group:
        return _result(q, data)
    owner, actor = roles(q, row)
    if actor is None or owner is None:
        q.gap('first_player_unknown', 'clock', 'first')
        return _result(q, data)
    if actor != ctx['viewer']:
        # 对方的窗口由对方决定；本方不代列、不代放弃。
        q.refs.append('scope:viewer:' + ctx['viewer'])
        return _result(q, data)
    if not ctx.get('snapshot') or not source.get('vsav') or not source.get('profile'):
        q.gap('missing_native_context', 'vsav')
        return _result(q, data)
    import check
    from field_ops import Field
    facts = check.Facts(ctx['snapshot'], dict(source=source['vsav']))
    if facts.board is None or facts.board.phase != sop:
        q.gap('snapshot_mismatch', 'vsav')
        return _result(q, data)
    path = Path(source['profile'])
    profile = read(path)
    q.refs.append('profile:' + hashlib.sha256(path.read_bytes()).hexdigest())
    state = copy.deepcopy(facts.previous.get('field', {}))
    for k in ('queue', 'summary', 'next', 'modes'):
        state.pop(k, None)
    field = Field(facts.board, profile, state, strict=False)
    field.refresh()
    modes.attach(field, facts.previous.get('modes'), sop)
    for key in field.missing:                            # 资料登记但盘面对不上的本方单位：资格未知
        entry = profile['counters'][key]
        if profile['types'][entry['type']].get('side') == actor:
            q.gap('unmapped_unit', 'units', key)
    rep = action_windows.survey(field, actor, owner)
    q.refs.extend(rep['refs'])
    for g in rep['gaps']:
        q.gap(g['code'], 'window')
    for u in rep['unknown']:
        q.gap('unknown_mode', 'units', u['unit'])
    found = action_windows.usable(rep)
    if found:
        key = '{}:T{}:{}'.format(group, q.clock['turn'], rep['window'][0])
        data['obligations'].append(dict(id=key, item_id=key, kind='optional', actor=actor, window=rep['window'],
                                        source_ref='OCS 4.3 ' + ('7.0a|5.7b' if group == 'reaction' else '11.0a|11.0b|5.7b')))
        options = [dict(unit=u['unit'], id=u['id'], hex=u['hex'], status=u['status'], actions=u['actions'],
                        allowance=u['allowance'], enemy_zoc=u['enemy_zoc']) for u in found]
        options.append(dict(waive=True, actor=actor, ref=rep['waiver']['ref']))
        data['choices'].append(dict(actor=actor, choice=group, ref=key, owner=owner, segment=row['segment'],
                                    options=options))
    return _result(q, data)


def reaction(req, source, pack_dir=None):
    """reaction 主题（7.0a）：非回合方可释放、已释放的预备，及放弃选项。"""
    return _enumerate(req, source, pack_dir, 'reaction')


def exploitation(req, source, pack_dir=None):
    """exploitation 主题（11.0a/b）：回合方的进击模式、已释放与可释放的预备，及放弃选项。"""
    return _enumerate(req, source, pack_dir, 'exploitation')


ENUMERATORS = {'reaction': [('windows.reaction', reaction)], 'exploitation': [('windows.exploitation', exploitation)]}
