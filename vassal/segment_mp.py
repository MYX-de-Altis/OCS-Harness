"""本环节此前各批次已用的 MP（6.1）。check.py 核原生 move 时用它补上跨批用量，结算器和枚举也可复用。

  used(reg, snapshot, ctx, clock) → dict(known, why, mp, unknown, batches, origin)

  mp       {区域资料单位键: 已用 MP}，只含能独立复算或从结算器检查点读出的用量
  unknown  {算子 ID 或区域资料单位键: 原因}，这些单位此前用量核不出，不得按 0 计
  known    False 时整条链核不出，所有移动单位都按未知处理

做法：从 snapshot 沿执行账往回走（每一步找终点是当前指纹、已发布的最新批次），直到遇到含 phase 动作的批次
（ADVANCE 或同步），该批次之前不属于本环节。原生批次在其分段起点盘面上用 check.Checker 的移动核算逐条复算；
参数单批次取结算器检查点 field.mp 的增量。走到不是任何批次终点的存档（对局线起点、交回的盘面）时，
此前用量只认 ctx.mp_origin = {snapshot, mp}（调用方声明），否则整条链未知。只读执行账和存档，不写任何文件。
"""
from pathlib import Path

import execlog as _execlog


def _producer(reg, sha):
    r = reg.db.execute("select n from batch where status='published' and end_sha=? order by n desc", (sha,)).fetchone()
    return reg.row(r[0]) if r else None


def _field_mp(reg, sha):
    """某存档旁检查点里结算器记下的 field.mp。没有检查点或检查点不带 field 时返回 None。"""
    path = reg.locate(sha)
    if path is None:
        raise ValueError('执行账找不到存档 ' + str(sha))
    cp = path.with_name('checkpoint.json')
    if path.name != 'turn.vsav' or not cp.is_file():
        return None
    field = _execlog.read(cp).get('field')
    return None if field is None else dict(field.get('mp', {}))


def _segments(row):
    """批次各已发布分段：(起点指纹, 目录)。"""
    out, start = [], row['start']
    for seg in row['plan'] or []:
        if seg.get('status') != 'published':
            break
        out.append((start, seg['dir']))
        start = seg.get('end') or _execlog.read(Path(seg['dir']) / 'checkpoint.json')['vsav']
    return out


def _replay(row, events, phase, ctx, clock, mp, unknown):
    """在原生批次每个分段的起点盘面上复算本环节的移动用量。"""
    import check
    after = max([e['step'] + 1000 * e['seg'] for e in events if e['action'] == 'phase'] or [-1])
    sop = {(e['seg'], e['step']): e['sop'] for e in events}
    for k, (start, folder) in enumerate(_segments(row)):
        _, req = _execlog.published(folder)
        facts = check.Facts(start, ctx)
        try:
            if facts.board is None:
                raise ValueError(facts.why)
            chk = check.Checker(dict(instruction=dict(clock=clock), snapshot=start), dict(ctx), facts)
            chk.replay = True
            dirty = set()           # 本分段里先被改了状态或标志的算子，复算用的起点盘面不再反映它们
            for step, a in enumerate(req['actions']):
                if step + 1000 * k <= after or sop.get((k, step)) != phase:
                    continue
                op = a['action']
                if op == 'set_state' and a.get('state') == 'mode' and a.get('id') in facts.board.units:
                    facts.board.units[a['id']]['state']['mode'] = a['value']
                elif op in ('set_state', 'marker', 'menu'):
                    dirty.add('*' if op in ('marker', 'menu') else a.get('id'))
                if op != 'move':
                    continue
                ids = list(a['ids'])
                if '*' in dirty or dirty & set(ids):
                    for i in ids:
                        unknown[i] = '批次 {} 的移动 {} 之前同一分段改过状态或标志，起点盘面复算不了'.format(row['n'], a['event'])
                    continue
                spent, n_bad = {}, len(chk.bad)
                covered = chk.native_move(a, a['event'], spent)
                if not covered or len(chk.bad) > n_bad:
                    why = '区域资料覆盖不到' if not covered else '复算与已发布结果不一致：' + '；'.join(chk.bad[n_bad:])
                    for i in ids:
                        unknown[i] = '批次 {} 的移动 {} {}'.format(row['n'], a['event'], why)
                    continue
                for key, n in spent.items():
                    mp[key] = mp.get(key, 0) + n
        finally:
            facts.close()


def used(reg, snapshot, ctx, clock):
    out = dict(known=False, why='', mp={}, unknown={}, batches=[], origin=None)
    if reg is None or not hasattr(reg, 'db'):
        out['why'] = '没有执行账，本环节此前批次的用量无从核对'
        return out
    phase = (clock or {}).get('sop')
    if phase is None:
        out['why'] = '指令没有给出时点'
        return out
    chain, cur, seen = [], snapshot, set()
    try:
        while True:
            if cur in seen:
                raise ValueError('执行账的对局线成环')
            seen.add(cur)
            row = _producer(reg, cur)
            if row is None:
                origin = ctx.get('mp_origin') or {}
                if origin.get('snapshot') != cur:
                    out['why'] = '存档 {} 不是执行账里任何批次的终点（对局线起点或交回的盘面），' \
                                 '此前本环节已用 MP 未知；调用方可用 mp_origin 声明'.format(cur)
                    return out
                out['origin'] = cur
                for key, n in (origin.get('mp') or {}).items():
                    out['mp'][key] = out['mp'].get(key, 0) + n
                break
            events = reg.mapping(batch=row['n'])
            chain.append((row, events))
            if any(e['action'] == 'phase' for e in events):
                out['origin'] = 'batch:{}'.format(row['n'])
                break
            cur = row['start']
        ctx = dict(ctx, authority=list(ctx.get('authority') or []) + list(ctx.get('sides') or []))
        for row, events in reversed(chain):
            out['batches'].append(row['n'])
            if row['kind'] == 'native':
                _replay(row, events, phase, ctx, clock, out['mp'], out['unknown'])
                continue
            if any(e['action'] == 'phase' for e in events):
                raise ValueError('参数单批次 {} 含阶段推进，无法分出本环节用量'.format(row['n']))
            if not any(e['sop'] == phase for e in events):
                continue
            end = _field_mp(reg, row['end_sha'])
            if end is None:
                raise ValueError('参数单批次 {} 的检查点没有结算器的 field 记录'.format(row['n']))
            start = _field_mp(reg, row['start']) or {}
            for key, n in end.items():
                d = n - start.get(key, 0)
                if d < 0:
                    out['unknown'][key] = '批次 {} 的 field.mp 比起点少，结算器用量无法解释'.format(row['n'])
                elif d:
                    out['mp'][key] = out['mp'].get(key, 0) + d
    except (ValueError, KeyError, IndexError, TypeError, OSError) as e:
        out.update(mp={}, unknown={}, why='本环节此前批次的用量核不出：{}: {}'.format(type(e).__name__, e))
        return out
    out['known'] = True
    return out
