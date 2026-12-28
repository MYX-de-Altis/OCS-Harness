"""把启动交接包的胜利条文（Package.victory()）转成计分器 victory.score 用的剧本资料。只读，不猜条文。

  table = convert(pkg.victory(), sides=pkg.sides(), scenario=pkg.binding()['scenario_id'],
                  book=pkg.rules()['scenario_book'], data_source=pkg.summary()['data']['victory']['source'],
                  certified=None)
  → {"status":"ready|pending","scenario":{..}|None,"pending":[..],"provenance":[..]}

条文本身是自由文本，程序不解析文字。每条条文要么自带结构化的 check（启动第 7 步报回格式里的可选项），
要么在人工核定的计分表 certified 里有对应项；两者都没有、写法不合规或与条文阵营冲突时列入 pending，
整张表不可用（status 为 pending），调用者应停下交人核对，不得跳过该条继续计分。

check 取一项或一个列表，每项为下列之一（side、winner、level 缺省时取条文的 side、level）：
  {"kind":"sudden","if":<victory.cond 条件>,"winner":..,"level":..}   提前终局
  {"kind":"vp","type":"control","hex":"..","points":3,"side":..}     控制得分
  {"kind":"vp","type":"count","fact":"..","points":0.5,"side":..}    计数得分
  {"kind":"level","measure":"diff|total","min":4,"side":..,"winner":..,"level":..}   终局等级（按条文顺序先中先得）
  {"kind":"default","level":"draw"}                                  都不满足时的结论
  {"kind":"note","why":".."}                                         核定为不计分的条文（须写理由）
人工核定表：{"victory_sha":<conditions 的 digest>,"certified_by":"<人>","source":"..",
            "entries":[{"condition":<从 1 起的条文序号>,"text":"<条文原文>","check":..}]}
核定表项优先于条文自带的 check。核定表与当前条文指纹不符、核定人缺失或为模型时整表不用并列入 pending。
"""
import hashlib
import json

from vassal.victory import cond, validate

KINDS = ('sudden', 'vp', 'level', 'default', 'note')


def digest(x):
    return hashlib.sha256(json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                          .encode('utf8')).hexdigest()


def conditions_sha(victory):
    return digest(victory.get('conditions') or [])


def _last_turn(victory, start):
    for v in ((victory.get('turns') or {}).get('last'), (start or {}).get('last_turn')):
        if isinstance(v, int) and not isinstance(v, bool):
            return v
        if isinstance(v, str) and v.strip().isdigit():
            return int(v.strip())
    return None


def _certified(table, victory, pending):
    """核定表 → {条文序号: (check, 出处)}。整表不合格时记 pending 并返回空。"""
    if not table:
        return {}, None
    bad = None
    if table.get('victory_sha') != conditions_sha(victory):
        bad = '人工核定计分表与当前胜利条文指纹不符，须重新核定'
    elif not str(table.get('certified_by') or '').strip() or str(table['certified_by']).lower().startswith('model'):
        bad = '人工核定计分表缺核定人或由模型核定'
    elif not table.get('source'):
        bad = '人工核定计分表缺出处 source'
    if bad:
        pending.append(dict(condition=None, text=None, why=bad))
        return {}, None
    out = {}
    conds = victory.get('conditions') or []
    for e in table.get('entries') or []:
        n = e.get('condition')
        if not isinstance(n, int) or not 1 <= n <= len(conds) or e.get('text') != conds[n - 1].get('text') or n in out:
            pending.append(dict(condition=n, text=e.get('text'), why='核定表项的序号或条文原文与交接包不符，或重复'))
            continue
        out[n] = e.get('check')
    return out, dict(by=table['certified_by'], source=table['source'])


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _clauses(check):
    if isinstance(check, dict):
        return [check]
    if isinstance(check, list) and check and all(isinstance(x, dict) for x in check):
        return list(check)
    return None


def convert(victory, sides, scenario, book=None, data_source=None, certified=None, start=None):
    sides = list(sides or [])
    pending, provenance = [], []
    sc = dict(scenario=scenario, sides=sides, sudden=[], vp=[], levels=[])
    if not (isinstance(scenario, str) and scenario):
        pending.append(dict(condition=None, text=None, why='交接包缺剧本标识'))
    if len(sides) != 2:
        pending.append(dict(condition=None, text=None, why='交接包须给出双方阵营'))
    last = _last_turn(victory, start)
    if last is None or last < 1:
        pending.append(dict(condition=None, text=None, why='交接包没有可用的结束回合 turns.last'))
    else:
        sc['last_turn'] = last
    table, cert = _certified(certified, victory, pending)
    book_name = (book or {}).get('path')
    sc['source'] = dict(book=book_name, pages=(book or {}).get('pages'), victory_sha=conditions_sha(victory),
                        data=data_source, certified=cert)
    defaults = []
    for n, c in enumerate(victory.get('conditions') or [], 1):
        text, src = c.get('text'), dict(c.get('source') or {}, book=book_name)
        by = dict(kind='certified', **cert) if n in table else dict(kind='package', source=data_source)
        clauses = _clauses(table[n] if n in table else c.get('check'))
        miss = lambda why: pending.append(dict(condition=n, text=text, source=src, why=why))
        if clauses is None:
            miss('条文没有结构化计分条件（check），也不在人工核定计分表中')
            continue
        side = c.get('side') if c.get('side') in sides else None
        for k, cl in enumerate(clauses, 1):
            eid = 'c{}'.format(n) if len(clauses) == 1 else 'c{}.{}'.format(n, k)
            kind = cl.get('kind')
            try:
                if kind not in KINDS:
                    raise ValueError('check.kind 须为 ' + '、'.join(KINDS))
                for key in ('side', 'winner'):
                    if side and cl.get(key) not in (None, side) and not (key == 'winner' and cl[key] == 'draw'):
                        raise ValueError('check.{} 与条文阵营 {} 冲突'.format(key, side))
                meta = dict(source=src, text=text)
                if kind == 'sudden':
                    winner = cl.get('winner', side)
                    if winner not in sides + ['draw']:
                        raise ValueError('提前终局条件须指明胜方')
                    cond(cl.get('if') or {}, None)
                    sc['sudden'].append(dict(meta, id=eid, **{'if': cl['if'], 'result': dict(
                        winner=winner, level=cl.get('level', c.get('level') or 'sudden'))}))
                elif kind == 'vp':
                    v = dict(meta, id=eid, type=cl.get('type'), side=cl.get('side', side), points=cl.get('points'))
                    v.update({x: cl[x] for x in ('hex', 'fact') if x in cl})
                    if v['side'] not in sides:
                        raise ValueError('得分条目须指明得分方')
                    sc['vp'].append(v)
                elif kind == 'level':
                    owner = cl.get('side', side)
                    sc['levels'].append(dict(meta, id=eid, side=owner, measure=cl.get('measure'), min=cl.get('min'),
                                             result=dict(winner=cl.get('winner', owner),
                                                         level=cl.get('level', c.get('level')))))
                elif kind == 'default':
                    if not cl.get('level'):
                        raise ValueError('default 须给出 level')
                    defaults.append(cl['level'])
                    sc['default_level'] = cl['level']
                else:
                    if not str(cl.get('why') or '').strip():
                        raise ValueError('note 须写明不计分的理由')
                # 逐条单独检查结构（与 victory.validate 同一要求），坏条目只影响自己的条文
                if kind == 'vp':
                    if v['type'] not in ('control', 'count'):
                        raise ValueError('得分条目 type 取 control 或 count')
                    if not _num(v['points']):
                        raise ValueError('得分条目须给数值 points')
                    if not v.get('hex' if v['type'] == 'control' else 'fact'):
                        raise ValueError('得分条目缺 hex 或 fact')
                elif kind == 'level':
                    lv = sc['levels'][-1]
                    if lv['side'] not in sides or lv['measure'] not in ('diff', 'total') or not _num(lv['min']) \
                            or lv['result']['winner'] not in sides + ['draw']:
                        raise ValueError('等级条目须有 side、measure(diff|total)、数值 min 和胜方')
            except (ValueError, KeyError, TypeError) as e:
                for part in ('sudden', 'vp', 'levels'):
                    sc[part] = [x for x in sc[part] if x['id'] != eid]
                miss('计分条件无效：' + str(e))
                continue
            provenance.append(dict(id=eid, kind=kind, condition=n, text=text, source=src, by=by))
    if len(set(defaults)) > 1:
        pending.append(dict(condition=None, text=None, why='多条条文给出不同的默认结论：' + '、'.join(defaults)))
    if not pending:
        try:
            validate(sc)
        except ValueError as e:
            pending.append(dict(condition=None, text=None, why='计分表整体无效：' + str(e)))
    ok = not pending
    return dict(status='ready' if ok else 'pending', scenario=sc if ok else None, pending=pending,
                provenance=provenance)


def from_package(pkg, certified=None):
    """从 startup.package.Package 取条文、阵营、剧本标识和结束回合。
    不看条文的 check.option：本局计分须用 roles.options.score_table，它先略过未启用可选规则的条文再转换。"""
    return convert(pkg.victory(), pkg.sides(), pkg.binding()['scenario_id'], book=pkg.rules().get('scenario_book'),
                   data_source=pkg.summary()['data']['victory']['source'], certified=certified, start=pkg.start())


def attribution(sc, result):
    """把计分结果逐项对回条文和出处：得分项、触发的提前终局或等级。"""
    rows = {x['id']: x for part in ('sudden', 'vp', 'levels') for x in sc.get(part, []) if 'id' in x}
    item = lambda i, **kw: dict(kw, id=i, text=rows.get(i, {}).get('text'), source=rows.get(i, {}).get('source'))
    out = [item(b['id'], side=b['side'], points=b['points']) for b in result.get('breakdown') or []]
    if result.get('by') and result['by'] in rows:
        out.append(item(result['by'], decides=result.get('winner')))
    elif result.get('by') == 'levels' and result.get('vp'):
        vp = result['vp']
        value = lambda lv: vp[lv['side']] - sum(p for s, p in vp.items() if s != lv['side']) \
            if lv['measure'] == 'diff' else vp[lv['side']]
        n, hit = next(((n, x) for n, x in enumerate(sc.get('levels', [])) if value(x) >= x['min']), (None, None))
        if hit:
            out.append(item(hit.get('id') or 'levels[{}]'.format(n), decides=result.get('winner')))
    elif result.get('by') == 'default':
        out.append(dict(id='default', decides=result.get('winner'), level=result.get('level'), text=None, source=None))
    return out
