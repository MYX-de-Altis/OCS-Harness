"""Read multiple predecessor accounts without copying attempts or granting budget.

LinkedLedger now lives in loop/ledger.py and is the scheduler's default ledger. The scheduler's own
channel for committed direction reorganisations is Scheduler.note(dict(reorg=...)) (loop/reorg.py).
"""
from loop.ledger import LinkedLedger, digest, need  # noqa: F401  (re-exported)


def inherit_reorg(sch, scope, reorg, lineages, step):
    """Use a committed directions/plan.js result and explicit direction -> lineage IDs."""
    s = sch.s
    seat = (s['game'], s['side'], s.get('branch', 'main'))
    need(tuple(scope[k] for k in ('game', 'side', 'branch')) == seat, '方向重组作用域不符')
    need(step and reorg['op'] in ('merge', 'split', 'retire'), '缺少重组步骤或类型错误')
    book = LinkedLedger(db=sch.db)
    kind = 'inherit' if reorg['op'] == 'retire' else reorg['op']
    pairs = [(lineages[r['old']], lineages[r['new']]) for r in reorg['inherit']]
    reason = 'reorg:{}:{}'.format(reorg['reorg'], digest([reorg, pairs]))
    with book.tx():
        rows = book.lineage(*seat)
        prior = [r for r in rows if r['step'] == str(step)]
        if prior:
            need(all(r['kind'] == kind and r['reason'] == reason and (r['old'], r['new']) in pairs
                     for r in prior), '重组步骤与历史不符')
        else:
            for old, new in pairs:
                need(old and new and old != new, '缺少独立沿革')
                # Returning a split to its parent must not reverse an existing alias.
                ident = dict(game=seat[0], side=seat[1], branch=seat[2], item='', point='')
                if book.resolve(dict(ident, lineage=old))[0] == book.resolve(dict(ident, lineage=new))[0]:
                    continue
                book.inherit(*seat, old, new, kind=kind, reason=reason, step=step)
    sch.ledger = book
    return [r for r in book.lineage(*seat) if r['step'] == str(step)]
