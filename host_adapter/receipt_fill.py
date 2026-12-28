"""可信核验器补回执：spent 按执行账事件算，random 按执行账骰点和查表结论标。Python 3.6+。

只在回执已由 vassal/gate.py 核验为 confirmed 后调用。自报的 spent、random 不采信：调度器只保留核验器返回的字段。

spent：委托 limits 里没有 source 的每一项都要给值。有 tally 规则、事件都在账上且与自报不冲突时给数值
（supervise/spend.py settle）；其余给一个说明原因的字符串，调度器按“不是数值”记为未知，不当作零。

random：委托 stall.random 声明哪些查表结果算成功，写法同 analysis_tools/task_estimate.py 的 success：
  {"table": "crt", "event": "C1.*", "success": {"results": ["DL1o1", ...]}}   或  {"success": {"match": "^D"}}
只标这次回执里的 lookup 事件：所引用的掷骰在执行账骰点登记（Registry.dice()）里，查表结论（result）在执行账事件结果里，
且委托有对应规则。结论命中 success 记 success，否则记 fail。没有规则、骰点没登记或读不到结论的不标；一项都没有时不返回 random。
"""
import importlib.util
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _spend():
    name = 'ocs_supervise_spend'
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, str(HERE.parent / 'supervise' / 'spend.py'))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules[name] = mod
    return sys.modules[name]


def limit_ids(delegation):
    """要靠回执 spent 累计的额度（与调度器 account 一致：没有 source 的）。"""
    return [l['id'] for l in (delegation or {}).get('limits') or []
            if isinstance(l, dict) and l.get('id') and not l.get('source')]


def spent(reg, receipt, delegation, seen=()):
    """返回 (spent, settle 结果)。委托没有要累计的额度时返回 (None, None)。"""
    ids = limit_ids(delegation)
    if not ids:
        return None, None
    sp = _spend()
    rules = sp.rules_of(delegation)
    got = sp.settle(receipt, sp.from_log(reg, receipt.get('events') or []), rules, seen)
    out = {}
    for i in ids:
        if i in got['spent']:
            out[i] = got['spent'][i]
        elif i not in rules:
            out[i] = '未知：委托没有 tally 规则，按执行账事件算不出'
        else:
            out[i] = '未知：' + '、'.join(str(x) for x in got['unknown'].get(i) or ['按执行账事件算不出'])
    return out, got


def _hit(result, rule):
    s = rule.get('success')
    if not isinstance(s, dict) or not isinstance(result, str):
        return None
    if isinstance(s.get('results'), list) and s['results'] and 'match' not in s:
        return result in s['results']
    if isinstance(s.get('match'), str) and 'results' not in s:
        try:
            return bool(re.search(s['match'], result))
        except re.error:
            return None
    return None


def _rule(rules, action):
    for r in rules:
        if not isinstance(r, dict) or r.get('table') not in (None, action.get('table')):
            continue
        pat = r.get('event')
        if isinstance(pat, str) and not (action['event'].startswith(pat[:-1]) if pat.endswith('*')
                                         else action['event'] == pat):
            continue
        return r
    return None


def random_marks(reg, receipt, delegation):
    """[{event, outcome, table, roll, result}]，没有可标的返回 None。"""
    rules = ((delegation or {}).get('stall') or {}).get('random')
    if not isinstance(rules, list) or not rules:
        return None
    events = set(receipt.get('events') or [])
    if not events:
        return None
    published = sys.modules[type(reg).__module__].published
    dice = {d['event']: d for d in reg.dice()}
    marks, done = [], set()
    rows = [m for e in sorted(events) for m in reg.mapping(event=e)]
    for b in sorted({m['batch'] for m in rows}):
        for seg in reg.row(b)['plan']:
            if seg.get('status') != 'published':
                continue
            cp, req = published(seg['dir'])
            for a in req['actions']:
                e = a.get('event')
                if a.get('action') != 'lookup' or e not in events or e in done:
                    continue
                r = _rule(rules, a)
                roll = dice.get(a.get('roll'))
                if r is None or roll is None or not isinstance(roll.get('d6'), list) or not roll['d6']:
                    continue
                logged = [m['outcome'] for m in rows if m['event'] == e]
                result = (logged[0] if logged else {}).get('result')
                if result is None or result != (cp['events'].get(e) or {}).get('result'):
                    continue
                ok = _hit(result, r)
                if ok is None:
                    continue
                done.add(e)
                marks.append(dict(event=e, outcome='success' if ok else 'fail', table=a.get('table'),
                                  roll=a['roll'], result=result))
    return marks or None


def fill(reg, verified, receipt, item):
    """把 spent、random 补进已核验的回执。item 为调度器事项（读 delegation），没有委托时原样返回。"""
    d = (item or {}).get('delegation')
    if verified.get('status') != 'confirmed' or not isinstance(d, dict):
        return verified
    v = dict(verified)
    claimed = dict(v, **({'spent': receipt['spent']} if isinstance(receipt, dict) and 'spent' in receipt else {}))
    # spent 是这份回执自身的支出；已计过的事件由调度器 account（receipt_spent + spent_seen）去重
    got, _ = spent(reg, claimed, d)
    if got is not None:
        v['spent'] = got
    marks = random_marks(reg, v, d)
    if marks:
        v['random'] = marks
    return v
