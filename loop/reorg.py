"""方向重组生效后，把沿革接进决策账。Python 3.6+。

入口是调度器的可信更新：Scheduler.note(dict(reorg=body), 'directions')，与盘面同步同在一笔事务里。
body 取方向台 directions/org.cjs reorg（plan.js reorganize）打印的结果：

    dict(scope=dict(game, side, branch), step='唯一步骤号', result=<reorganize 的返回值>,
         lineages={方向或任务编号: 决策账 lineage})     # lineages 可省

- 方向的沿革默认是调度器自己的 L3 问题沿革 'L3:<方向>'（l3_round 时全部 L3 同属 'L3'，不需改号）。
- 任务的沿革只从 lineages 或调度器已有事项（item.lineage，缺省 item.id）取，不拿方向编号代替。
  合并去重的任务（rule=merge）若被并掉的一方在账上有历史、而并入方查不到沿革，整笔拒收：
  无法确认拒绝记录和额度时先不让旧申请换号重试。
- 已登记过的同一步骤或同一重组内容再报回不改账、不加额度；同一步骤配了不同内容则拒收。
- 方向沿革经 Ledger.inherit 登记 split / merge / inherit；拆后再并回同一账目的不反向改指。
- result.l3 列出的方向计划失效并带 'reorg:<step>:<方向>' 证据，须凭新依据重新判断，不复用旧结论。
"""
import json

from ledger import digest, need

OPS = dict(split='split', merge='merge', retire='inherit')


def _blank(seat, lineage):
    return dict(game=seat[0], side=seat[1], branch=seat[2], lineage=str(lineage), item='', point='')


def _root(book, seat, lineage):
    return book.resolve(_blank(seat, lineage))[1]['lineage']


def has_history(book, seat, lineage):
    """账上有没有落在该沿革（含其别名指向）的问题。"""
    root = _root(book, seat, lineage)
    for row in book.db.execute('select ident from question').fetchall():
        i = json.loads(row[0])
        if (i['game'], i['side'], i['branch']) == seat and i['lineage'] == root:
            return True
    return False


def _direction(s, lineages, d):
    if d in lineages:
        return str(lineages[d])
    return 'L3' if s.get('l3_round') else 'L3:' + str(d)


def _task(s, book, seat, lineages, t):
    if t in lineages:
        return str(lineages[t])
    if t in s['items']:
        return str(s['items'][t].get('lineage', t))
    return str(t) if has_history(book, seat, t) else None


def pairs(sch, result, lineages):
    """(old, new, kind) 列表。只含能确认的沿革。"""
    s, book = sch.s, sch.ledger
    seat = (s['game'], s['side'], s.get('branch', 'main'))
    kind = OPS[result['op']]
    out = []
    for r in result.get('inherit') or []:
        need(r.get('old') and r.get('new'), '重组的 inherit 须写明 old 和 new')
        out.append((_direction(s, lineages, r['old']), _direction(s, lineages, r['new']), kind))
    for t in result.get('tasks') or []:
        if t.get('rule') != 'merge':
            continue
        old, new = _task(s, book, seat, lineages, t['id']), _task(s, book, seat, lineages, t.get('into'))
        if old is None and new is None:
            continue
        need(old is not None and new is not None,
             '合并任务 {} → {} 缺少决策账沿革，无法确认历史拒绝、尝试次数和额度；请在 lineages 里给出'.format(
                 t['id'], t.get('into')))
        out.append((old, new, 'merge'))
    return [p for p in out if p[0] != p[1]]


def apply(sch, body):
    """在调度器事务内调用。返回本次登记（或已登记）的情况。"""
    s = sch.s
    need(isinstance(body, dict) and isinstance(body.get('result'), dict), '方向重组须给出 result（方向台的重组结果）')
    seat = (s['game'], s['side'], s.get('branch', 'main'))
    scope = body.get('scope') or {}
    need(tuple(scope.get(k) for k in ('game', 'side', 'branch')) == seat, '方向重组作用域不符或缺 game、side、branch')
    result, step = body['result'], body.get('step')
    need(step and result.get('op') in OPS and isinstance(result.get('reorg'), int), '缺少重组步骤、编号或类型错误')
    step = str(step)
    reason = 'reorg:{}:{}'.format(result['reorg'], digest(result))
    done = s.setdefault('reorgs', {})
    if step in done:
        need(done[step]['reason'] == reason, '重组步骤 {} 已登记为另一次重组'.format(step))
        return dict(done[step], duplicate=True)
    same = next((v for v in done.values() if v['reason'] == reason), None)
    if same:
        return dict(same, duplicate=True)
    lineages = {str(k): v for k, v in (body.get('lineages') or {}).items()}
    book = sch.ledger
    linked, skipped = [], []
    for old, new, kind in pairs(sch, result, lineages):
        if _root(book, seat, old) == _root(book, seat, new):
            skipped.append([old, new])  # 拆后再并回：已是同一账目，消耗只计一次
            continue
        book.inherit(*seat, old, new, kind=kind, reason=reason, step=step)
        linked.append([old, new, kind])
    event = 'reorg:' + step
    for x in result.get('l3') or []:
        # 每个方向各一条证据：拆分的子方向与原方向共用账目，同一条证据只能用一次
        if x['id'] in s['directions'] or x['id'] in (result.get('to') or []):
            sch.invalidate('L3:' + str(x['id']), ['{}:{}'.format(event, x['id'])])
    froms = result.get('from') or []
    if froms and all(d in s['directions'] for d in froms):
        dead = set(result.get('retired') or [])
        kept = [d for d in s['directions'] if d not in dead]
        s['directions'] = kept + [d for d in (result.get('to') or []) if d not in kept]
    rec = dict(reorg=result['reorg'], op=result['op'], reason=reason, event=event, linked=linked, skipped=skipped)
    done[step] = rec
    return dict(rec, duplicate=False)
