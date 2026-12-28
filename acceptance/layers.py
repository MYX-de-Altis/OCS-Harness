"""目标之下的三层验收：技术执行、规则合法性、动作效果。

四层分开记：技术通过不等于合规，合规不等于有效果，有效果不等于目标达成。Python 3.6+。
"""
from evaluate import MET, UNMET, UNKNOWN, digest, evaluate, lookup, ref_of

RECEIPT_STATUS = dict(confirmed='pass', rejected='fail', unclear='unknown', retry='unknown')



def technical(receipt, expect=None):
    """把执行回执整理成技术层结果。核对本身由调度器和回执核验器完成，这里只归一并复核三项硬条件。

    receipt 须是核验器或调度器认可后的回执；expect 可给 start、batch_sha（已授权批次的指纹）。
    """
    expect = expect or {}
    checks = []
    def add(name, ok, got=None, want=None):
        checks.append(dict(check=name, ok=ok, got=got, want=want))
    add('no_self_verified', 'verified' not in receipt)
    add('status', receipt.get('status') in RECEIPT_STATUS, receipt.get('status'))
    status = RECEIPT_STATUS.get(receipt.get('status'), 'unknown')
    if receipt.get('status') == 'confirmed':
        add('has_end_snapshot', bool(receipt.get('snapshot')), receipt.get('snapshot'))
        for k in ('start', 'batch_sha'):
            if k in expect:
                add(k, receipt.get(k) == expect[k], receipt.get(k), expect[k])
        ids = receipt.get('events', [])
        add('events_unique', len(ids) == len(set(ids)))
    if not all(c['ok'] for c in checks):
        status = 'fail'
    return dict(layer='technical', status=status, checks=checks, by=receipt.get('by'),
                snapshot=receipt.get('snapshot'), events=receipt.get('events', []))



def rules(ruleset, actions, before, after=None):
    """按规则集逐条核对一批动作。

    规则集是数据：每条规则写适用的动作（applies）、在动作前还是动作后的盘面上核（on）、
    必须成立的条件（require）和出处（cite）。条件里用 ["action", 字段] 引用动作本身。
    只有规则集声明已覆盖全（covers）的动作类型才可能得到 legal；
    其余没查出问题的记 undetermined，不当作合法。
    """
    violations, unknown, uncovered, checked = [], [], [], []
    covers = ruleset.get('covers', [])
    for n, act in enumerate(actions):
        hit = 0
        for rule in ruleset['rules']:
            if any(act.get(k) != v for k, v in rule.get('applies', {}).items()):
                continue
            hit += 1
            base = after if rule.get('on') == 'after' else before
            row = dict(action=n, rule=rule['id'], cite=rule.get('cite', ''), text=rule.get('text', ''))
            if base is None:
                unknown.append(dict(row, why='缺少动作后的事实快照'))
                continue
            r = evaluate(rule['require'], dict(base, action=act))
            checked.append(dict(row, status=r['status']))
            if r['status'] == UNMET:
                violations.append(dict(row, result=r))
            elif r['status'] == UNKNOWN:
                unknown.append(dict(row, result=r))
        if act.get('type') not in covers:
            uncovered.append(dict(action=n, type=act.get('type'), rules_applied=hit))
    status = 'illegal' if violations else 'undetermined' if unknown or uncovered else 'legal'
    return dict(layer='rules', status=status, ruleset=dict(id=ruleset['id'], version=ruleset.get('version'),
                                                           sha=digest(ruleset)),
                violations=violations, unknown=unknown, uncovered=uncovered, checked=checked,
                before=before.get('snapshot'), after=(after or {}).get('snapshot'))



def flatten(obj, path=()):
    out = {}
    if isinstance(obj, dict) and obj:
        for k in sorted(obj):
            out.update(flatten(obj[k], path + (k,)))
    else:
        out[path] = obj
    return out


def diff(before, after, sections=('hexes', 'units', 'resources', 'values')):
    """两份快照之间变了的叶子：[{path, from, to}]。from、to 缺省表示该侧没有这项。"""
    a = flatten({s: before.get(s, {}) for s in sections})
    b = flatten({s: after.get(s, {}) for s in sections})
    out = []
    for p in sorted(set(a) | set(b)):
        if a.get(p, KeyError) != b.get(p, KeyError):
            row = dict(path=list(p))
            if p in a:
                row['from'] = a[p]
            if p in b:
                row['to'] = b[p]
            out.append(row)
    return out


def under(path, prefixes):
    return any(list(path[:len(p)]) == list(p) for p in prefixes)


def effects(expect, before, after):
    """比对预期效果和实际变化。

    expect = {"effects": [{id, text, path, to, from?} 或 {id, text, condition}],
              "protect": [路径前缀，不许变], "ignore": [路径前缀，不计入意外变化]}
    结果 status：achieved 全部兑现且保护项未动；partial 兑现一部分；not_achieved 一项未兑现；
    violated 保护项被改动；unknown 有看不到的事实且其余没有否定结论。
    """
    rows, claimed = [], []
    for e in expect.get('effects', []):
        row = dict(id=e['id'], text=e.get('text', ''))
        if 'condition' in e:
            r = evaluate(e['condition'], after)
            row.update(status=r['status'], result=r)
        else:
            claimed.append(e['path'])
            k0, v0, why0, real = lookup(before, e['path'])
            k1, v1, why1, _ = lookup(after, e['path'])
            row.update(ref=ref_of(real), expected=e['to'])
            if k0:
                row['was'] = v0
            if k1:
                row['now'] = v1
            if not k1:
                row.update(status=UNKNOWN, why=why1)
            elif v1 != e['to']:
                row['status'] = UNMET
            elif 'from' in e and not k0:
                row.update(status=UNKNOWN, why=why0)
            elif 'from' in e and v0 != e['from']:
                row.update(status=UNMET, why='起点与预期不符')
            elif k0 and v0 == v1:
                row.update(status=UNMET, why='动作前已是该值，不是本次动作的效果')
            else:
                row['status'] = MET
        rows.append(row)
    changes = diff(before, after)
    extra = [c for c in changes if not under(c['path'], claimed) and not under(c['path'], expect.get('ignore', []))]
    broken = [c for c in changes if under(c['path'], expect.get('protect', []))]
    sts = [r['status'] for r in rows]
    if broken:
        status = 'violated'
    elif sts and all(s == MET for s in sts):
        status = 'achieved'
    elif UNKNOWN in sts and UNMET not in sts:
        status = 'unknown'
    elif MET in sts:
        status = 'partial'
    else:
        status = 'not_achieved' if sts else 'unknown'
    return dict(layer='effect', status=status, effects=rows, unexpected=extra, protected_changed=broken,
                before=before.get('snapshot'), after=after.get('snapshot'), expect=digest(expect))


def bundle(technical=None, rules=None, effect=None):
    """三层结果打包，交给 goal.step 的 layers 随证据存档。"""
    out = {}
    for name, v in (('technical', technical), ('rules', rules), ('effect', effect)):
        if v is not None:
            out[name] = v
    return out



VERIFY_STATUS = {'pass': 'legal', 'fail': 'illegal', 'unknown': 'undetermined'}


def admit_rules(result, before, after):
    """把规则层结果并入验收层前核对格式和来源。None 原样返回。

    接受两种：layers.rules 的输出（须绑定同一对快照），或 rules.verify 的工具结果
    {coverage, gaps, evidence, data: {verdict, checks}}。verify 判 pass/fail 时证据里须有前后两份快照，
    pass 还须 coverage=complete 且无 gaps。形状不对或绑定不符抛 ValueError；verdict=unknown 记 undetermined。
    """
    if result is None:
        return None
    if not isinstance(result, dict):
        raise ValueError('规则层结果须是对象')
    pair = [before.get('snapshot'), after.get('snapshot')]
    if result.get('layer') == 'rules':
        if (result.get('status') not in ('legal', 'illegal', 'undetermined')
                or not isinstance(result.get('ruleset'), dict) or not result['ruleset'].get('id')):
            raise ValueError('规则层结果格式不对')
        if [result.get('before'), result.get('after')] != pair:
            raise ValueError('规则层结果与验收快照不是同一对')
        return result
    data = result.get('data')
    if (not isinstance(data, dict) or data.get('verdict') not in VERIFY_STATUS
            or not isinstance(data.get('checks'), list) or not isinstance(result.get('gaps'), list)
            or not isinstance(result.get('evidence'), list)
            or result.get('coverage') not in ('complete', 'partial', 'unknown')):
        raise ValueError('rules.verify 结果格式不对')
    verdict = data['verdict']
    if verdict != 'unknown' and not set(pair) <= set(result['evidence']):
        raise ValueError('rules.verify 的证据不含这对验收快照')
    if verdict == 'pass' and (result['coverage'] != 'complete' or result['gaps']
                              or any(c.get('verdict') != 'pass' for c in data['checks'])):
        raise ValueError('rules.verify 判 pass 但仍有缺口或未通过的检查')
    if verdict == 'fail' and not any(c.get('verdict') == 'fail' for c in data['checks']):
        raise ValueError('rules.verify 判 fail 但没有不通过的检查')
    return dict(layer='rules', status=VERIFY_STATUS[verdict], source='rules.verify',
                violations=[c for c in data['checks'] if c.get('verdict') == 'fail'],
                unknown=[c for c in data['checks'] if c.get('verdict') == 'unknown'] + list(result['gaps']),
                checked=list(data['checks']), evidence=list(result['evidence']),
                before=pair[0], after=pair[1])



DEVIATES = ('not_achieved', 'partial', 'violated')


def deviation(goal, layers):
    """技术层 pass 而效果层没有兑现时的偏差记录；无偏差返回 None。

    kind=defect：效果 not_achieved、partial 或 violated，交调度器 defects 和依赖管理器。
    kind=unverified：效果 unknown，不当作兑现，只记偏差待补观测。
    """
    tech, eff = (layers or {}).get('technical'), (layers or {}).get('effect')
    if not tech or not eff or tech['status'] != 'pass' or eff['status'] == 'achieved':
        return None
    status = eff['status']
    kind = 'defect' if status in DEVIATES else 'unverified'
    open_ = [r['id'] for r in eff['effects'] if r['status'] != MET]
    broken = [c['path'] for c in eff['protected_changed']]
    text = '回执已确认但动作效果{}：{}'.format(
        {'not_achieved': '未兑现', 'partial': '只兑现一部分', 'violated': '改动了保护项',
         'unknown': '无法从观测确认'}.get(status, status),
        '、'.join(open_ + ['/'.join(str(x) for x in p) for p in broken]) or '无预期项')
    return dict(type='effect_deviation', kind=kind, goal=goal, effect=status, technical=tech['status'],
                id='accept:effect:{}:{}:{}'.format(goal, status, eff.get('after')),
                open=open_, protected=broken, unexpected=eff['unexpected'],
                before=eff.get('before'), after=eff.get('after'), events=list(tech.get('events', [])), text=text)


def deviation_report(kind, dev):
    """把偏差写成调度器报回片段：都给事件号；TOOL 指令的 defect 另报 fail 和 defects。"""
    if dev is None:
        return {}
    out = dict(events=[dev['id']])
    if kind == 'TOOL' and dev['kind'] == 'defect':
        out.update(status='fail', defects=[dict(id=dev['id'], text=dev['text'])])
    return out
