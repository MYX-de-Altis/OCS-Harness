"""胜负计分器：按剧本资料和已核定的盘面事实判定提前终局、计分和终局等级。只读，不掷骰，不读存档。

  python -B victory.py SCENARIO.json FACTS.json     或把 FACTS 换成 - 从标准输入读
  → {"status":"decided|continue|insufficient","final":..,"winner":..,"level":..,"vp":{..},"breakdown":[..],"unknown":[..]}

胜利条件全部来自剧本资料，程序里没有任何剧本的条件。事实由调用者给出并注明来源：
  {"turn":3,"control":{"B20.25":"Axis"},"counts":{"Allied.dead_steps":7},"certified":["control","counts"]}
control 是格的控制方，counts 是任意命名的计数。条件用到的事实缺失或该类事实没有列入 certified 时，
结论为 insufficient，不猜。status 为 decided 才表示终局；continue 表示本时点没有触发终局条件。
"""
import json
import sys
from pathlib import Path

OPS = {'>=': lambda a, b: a >= b, '>': lambda a, b: a > b, '<=': lambda a, b: a <= b, '<': lambda a, b: a < b,
       '==': lambda a, b: a == b}


def need(ok, why):
    if not ok:
        raise ValueError(why)


class Unknown(Exception):
    pass


def validate(sc):
    need(isinstance(sc.get('scenario'), str) and sc.get('source'), '剧本资料须写明 scenario 和规则出处 source')
    need(isinstance(sc.get('sides'), list) and len(sc['sides']) == 2, '须给出双方名称 sides')
    need(isinstance(sc.get('last_turn'), int) and sc['last_turn'] >= 1, '须给出 last_turn')
    for c in sc.get('sudden', []):
        need(c.get('id') and 'if' in c and c.get('result', {}).get('winner') in sc['sides'] + ['draw'],
             '提前终局条件须有 id、if 和 result.winner')
        cond(c['if'], None)
    for v in sc.get('vp', []):
        need(v.get('id') and v.get('side') in sc['sides'] and v.get('type') in ('control', 'count'), 'VP 条目无效')
        need(isinstance(v.get('points'), (int, float)), 'VP 条目须给 points')
        need(v.get('hex') if v['type'] == 'control' else v.get('fact'), 'VP 条目缺 hex 或 fact')
    for lv in sc.get('levels', []):
        need(lv.get('measure') in ('diff', 'total') and isinstance(lv.get('min'), (int, float)) and
             lv.get('result', {}).get('winner') in sc['sides'] + ['draw'], '等级条目无效')
        need(lv.get('side') in sc['sides'], '等级条目须指明 side')
    need(sc.get('sudden') or sc.get('levels'), '剧本资料没有任何胜负条件')


def cond(c, facts):
    """求一个条件。facts 为 None 时只查结构。事实缺失抛 Unknown。"""
    kind = c.get('type')
    if kind in ('all', 'any'):
        need(isinstance(c.get('of'), list) and c['of'], kind + ' 须有 of')
        got = [cond(x, facts) for x in c['of']]
        return None if facts is None else (all if kind == 'all' else any)(got)
    if kind == 'control':
        need(c.get('side') and isinstance(c.get('hexes'), list) and c['hexes'], 'control 须有 side 和 hexes')
        want = c.get('need', 'all')
        need(want in ('all', 'any') or isinstance(want, int), 'control 的 need 取 all、any 或整数')
        if facts is None:
            return None
        held = 0
        for h in c['hexes']:
            if 'control' not in facts.get('certified', []) or h not in facts.get('control', {}):
                raise Unknown('control:' + h)
            held += facts['control'][h] == c['side']
        return held == len(c['hexes']) if want == 'all' else held >= 1 if want == 'any' else held >= want
    if kind == 'count':
        need(c.get('fact') and c.get('op') in OPS and isinstance(c.get('value'), (int, float)), 'count 须有 fact、op、value')
        if facts is None:
            return None
        if 'counts' not in facts.get('certified', []) or c['fact'] not in facts.get('counts', {}):
            raise Unknown('count:' + c['fact'])
        return OPS[c['op']](facts['counts'][c['fact']], c['value'])
    if kind == 'turn':
        need(c.get('op') in OPS and isinstance(c.get('value'), int), 'turn 须有 op 和 value')
        return None if facts is None else OPS[c['op']](facts['turn'], c['value'])
    raise ValueError('未知条件类型 ' + str(kind))


def score(sc, facts):
    validate(sc)
    need(isinstance(facts.get('turn'), int) and facts['turn'] >= 1, '事实须给出当前回合 turn')
    unknown, breakdown = [], []
    out = dict(scenario=sc['scenario'], turn=facts['turn'], final=False, winner=None, level=None)
    for c in sc.get('sudden', []):
        try:
            if cond(c['if'], facts):
                return dict(out, status='decided', final=True, winner=c['result']['winner'],
                            level=c['result'].get('level', 'sudden'), by=c['id'], vp=None, breakdown=[], unknown=[])
        except Unknown as e:
            unknown.append(str(e))
    vp = {s: 0 for s in sc['sides']}
    for v in sc.get('vp', []):
        try:
            if v['type'] == 'control':
                n = v['points'] if cond(dict(type='control', side=v['side'], hexes=[v['hex']]), facts) else 0
            else:
                if 'counts' not in facts.get('certified', []) or v['fact'] not in facts.get('counts', {}):
                    raise Unknown('count:' + v['fact'])
                n = v['points'] * facts['counts'][v['fact']]
            vp[v['side']] += n
            if n:
                breakdown.append(dict(id=v['id'], side=v['side'], points=n))
        except Unknown as e:
            unknown.append(str(e))
    out.update(vp=vp, breakdown=breakdown, unknown=sorted(set(unknown)))
    if unknown:
        # 缺的事实可能触发提前终局或改变分数，不下结论
        return dict(out, status='insufficient', vp=None)
    if facts['turn'] < sc['last_turn']:
        return dict(out, status='continue')
    for lv in sc.get('levels', []):
        other = next(s for s in sc['sides'] if s != lv['side'])
        value = vp[lv['side']] - vp[other] if lv['measure'] == 'diff' else vp[lv['side']]
        if value >= lv['min']:
            return dict(out, status='decided', final=True, winner=lv['result']['winner'],
                        level=lv['result'].get('level'), by='levels')
    return dict(out, status='decided', final=True, winner='draw', level=sc.get('default_level', 'draw'), by='default')


def main():
    if len(sys.argv) != 3:
        sys.stderr.write(__doc__)
        return 2
    read = lambda p: json.loads((sys.stdin.buffer.read() if p == '-' else Path(p).read_bytes()).decode('utf-8-sig'))
    try:
        out = score(read(sys.argv[1]), read(sys.argv[2]))
    except (ValueError, KeyError, TypeError) as e:
        sys.stderr.buffer.write((json.dumps({'error': str(e)}, ensure_ascii=False) + '\n').encode('utf8'))
        return 2
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=2) + '\n').encode('utf8'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
