"""回执与事件到已用额度的转换。Python 3.6+。不保存状态，不读写存档，不含任何模组的规则数值。

额度怎样从事件计数由委托的 limits[].tally 给出（动作名、读哪个字段、按什么条件筛），本模块只按它汇总：

  {"actions": ["spend", "transfer"], "amount": "amount_T"}          读事件上的数值字段
  {"actions": ["refit"], "amount": {"delta": "debit"}}             读 [前, 后] 两值之差（执行账的 debit）
  {"actions": ["lose_step"], "amount": {"const": 1}}              每个事件计固定量
  "where": {"side": "X", "source": ["a", "b"]}                     只计字段取这些值的事件

事件行取执行账 Registry.mapping() 的形状 {event, action, outcome:{...}}，也接受字段直接放在行上。
未知不当零：事件读不到、字段缺失或不是数值、同一事件号内容前后不一，相关额度都记为未知。
同一事件号只计一次，重复出现列入 duplicates。
"""
import hashlib
import json


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _field(row, name):
    if name in row:
        return row[name]
    out = row.get('outcome')
    return out.get(name) if isinstance(out, dict) else None


def _canon(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True, ensure_ascii=False, default=str).encode('utf8')).hexdigest()


def rules_of(delegation):
    """委托里写了 tally、且没有改用事实来源的额度：{额度 id: 规则}。"""
    return {lim['id']: lim['tally'] for lim in (delegation or {}).get('limits') or []
            if isinstance(lim.get('tally'), dict) and not lim.get('source')}


def amount(row, rule):
    """一个事件按规则计多少。不匹配返回 0，匹配但读不到数值返回 None。"""
    if row.get('action') not in (rule.get('actions') or []):
        return 0
    for k, want in (rule.get('where') or {}).items():
        got = _field(row, k)
        if got not in (want if isinstance(want, list) else [want]):
            return 0
    a = rule.get('amount', 'amount_T')
    if isinstance(a, str):
        v = _field(row, a)
        return v if _num(v) else None
    if 'const' in a:
        return a['const'] if _num(a['const']) else None
    if 'delta' in a:
        v = _field(row, a['delta'])
        if isinstance(v, (list, tuple)) and len(v) == 2 and all(_num(x) for x in v):
            return abs(v[0] - v[1])
        return None
    return None


def tally(rows, rules, seen=()):
    """按事件汇总各额度的用量。

    rows 为 None 表示事件记录读不到：全部额度未知。seen 是此前已经计过的事件号，再出现只列入 duplicates。
    返回 {spent, unknown, events, duplicates, conflicts, missing}：spent 只含能算出的额度；
    unknown 为 {额度: [原因或事件号]}；events 为 {额度: [计入的事件号]}。
    """
    ids = sorted(rules)
    out = dict(spent={}, unknown={}, events={i: [] for i in ids}, duplicates=[], conflicts=[], missing=[])
    if rows is None:
        out['unknown'] = {i: ['事件记录读不到'] for i in ids}
        return out
    first, keep = {}, []
    for r in rows:
        if not isinstance(r, dict) or not r.get('event'):
            out['missing'].append(None)
            continue
        e = str(r['event'])
        if r.get('missing'):
            out['missing'].append(e)
            continue
        if e in seen:
            out['duplicates'].append(e)
            continue
        h = _canon({k: v for k, v in r.items() if k != 'missing'})
        if e in first:
            (out['duplicates'] if first[e] == h else out['conflicts']).append(e)
            continue
        first[e] = h
        keep.append(r)
    total = {i: 0 for i in ids}
    for r in keep:
        e = str(r['event'])
        for i in ids:
            n = amount(r, rules[i])
            if n is None:
                out['unknown'].setdefault(i, []).append(e)
            elif n:
                total[i] += n
                out['events'][i].append(e)
    # 读不到的事件和内容冲突的事件可能属于任何一项额度
    blind = [e or '无事件号的行' for e in out['missing']] + out['conflicts']
    for i in ids:
        if blind:
            out['unknown'].setdefault(i, []).extend(blind)
        if i not in out['unknown']:
            out['spent'][i] = total[i]
    return out


def from_log(reg, events):
    """从执行账（vassal/execlog.py 的 Registry，或有同名 mapping 方法的对象）取这些事件的行。
    账上没有的事件给一行 {event, missing: True}，汇总时按未知处理。"""
    rows = []
    for e in events or []:
        got = reg.mapping(event=e)
        rows.extend(got if got else [dict(event=e, missing=True)])
    return rows


def reconcile(claimed, derived, ids=None):
    """回执自报的 spent 与按事件算出的用量逐项对账。

    claimed 为 None 表示回执没带 spent。每项结果：match、mismatch、unknown（任一侧读不到）。
    """
    ids = sorted(ids if ids is not None else set(derived.get('spent') or {}) | set(derived.get('unknown') or {}))
    rows = {}
    for i in ids:
        got = None if not isinstance(claimed, dict) else claimed.get(i, 0)
        calc = (derived.get('spent') or {}).get(i)
        if i in (derived.get('unknown') or {}) or calc is None:
            state, why = 'unknown', (derived.get('unknown') or {}).get(i) or ['按事件算不出']
        elif not _num(got):
            state, why = 'unknown', ['回执没带 spent' if claimed is None or not isinstance(claimed, dict)
                                     else '回执 spent 不是数值']
        else:
            state, why = ('match' if abs(got - calc) < 1e-9 else 'mismatch'), []
        rows[i] = dict(claimed=got, derived=calc, state=state, why=why)
    return dict(ok=all(r['state'] == 'match' for r in rows.values()), rows=rows)


def settle(receipt, rows, rules, seen=()):
    """一次回执最终计入多少。按事件算得出时以事件为准；与自报不符的额度记为未知，交上层核对。

    返回 {spent, unknown, counted, check}。counted 是本次新计入的事件号。
    """
    claimed = receipt.get('spent') if isinstance(receipt, dict) else None
    d = tally(rows, rules, seen)
    check = reconcile(claimed if isinstance(claimed, dict) else None, d, rules)
    spent, unknown = {}, {}
    for i, r in check['rows'].items():
        if r['derived'] is not None and r['state'] in ('match', 'unknown') and i not in d['unknown']:
            spent[i] = r['derived']
        elif r['state'] == 'mismatch':
            unknown[i] = ['回执自报 {} 与事件汇总 {} 不符'.format(r['claimed'], r['derived'])]
        else:
            unknown[i] = r['why']
    counted = sorted({e for v in d['events'].values() for e in v})
    return dict(spent=spent, unknown=unknown, counted=counted, check=check, duplicates=d['duplicates'])


def receipt_spent(receipt, ids, seen=()):
    """调度器用：只有回执自报的 spent 时，这次执行计入多少。

    ids 是要靠 spent 累计的额度。回执没有 spent（或不是对象）时这些额度全部未知；某项不是数值时该项未知；
    回执带了 spent 而没列的额度按本次为 0（执行器自报的支出清单）。
    回执的事件全部已经计过时视为重复回执，不再计入；部分重复时无法拆分，自报为非零的额度记为未知。
    返回 {spent, unknown, duplicate, events}。events 是本次新计入的事件号。
    """
    raw = receipt.get('spent') if isinstance(receipt, dict) else None
    events = [str(e) for e in (receipt.get('events') or [])] if isinstance(receipt, dict) else []
    seen = set(seen)
    old = [e for e in events if e in seen]
    new = [e for e in events if e not in seen]
    out = dict(spent={}, unknown={}, duplicate=False, events=new)
    if events and not new:
        out['duplicate'] = True
        return out
    if not isinstance(raw, dict):
        out['unknown'] = {i: '回执没带 spent' for i in ids}
        return out
    for k, v in raw.items():
        if not _num(v):
            out['unknown'][k] = '回执 spent 不是数值：{!r}'.format(v)
        elif old and v:
            out['unknown'][k] = '回执与已计入的事件部分重复（{}），无法拆分'.format('、'.join(old))
        else:
            out['spent'][k] = v
    return out
