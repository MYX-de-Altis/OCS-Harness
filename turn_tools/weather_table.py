"""Pure project-table evaluation shared by the reader, forecast and live executor."""
from datetime import date
from .core import require


def calendar_track(w):
    t=w['track']
    out={k:t[k] for k in ('map','turn_marker','month_marker','skip')}
    out['days']={str(x['day']):x['at'] for x in t['turn_points']}
    out['months']={str(x['month']):x['at'] for x in t['month_points']}
    require(sorted(map(int,out['days']))==sorted(w['turn_days']) and len(out['months'])==12,
            'incomplete calendar track')
    return out


def day_for(w,turn):
    start=w['start']
    n=start['turn']
    require(type(turn)==int and turn>=n,'invalid turn for project')
    y,m,d=start['year'],start['month'],start['day']
    def days(month):
        return sorted(v for v in w['turn_days'] if v not in w['track']['skip'].get(str(month),[]))
    require(d in days(m),'scenario date outside calendar')
    for _ in range(turn-n):
        later=[v for v in days(m) if v>d]
        if later:
            d=later[0]
        else:
            m=m%12+1
            y+=int(m==1)
            d=days(m)[0]
    date(y,m,d)
    return dict(year=y,month=m,day=d)


def counts(w):
    rule = w['resolution']
    draws = rule.get('draws', {})
    require(rule.get('rules_ref') and rule.get('aid_ref') and rule.get('method') == 'sum_d6'
            and set(draws)=={'ground','flight'} and all(type(n) is int and n>0 for n in draws.values())
            and sum(draws.values())<=20, 'missing independent weather draw definitions or rule references')
    require(w['regions'] and set(rule['zones'])==set(w['regions']), 'missing weather zone rule')
    return draws


def row_for(w, day):
    d = day['day']
    rows = [r for r in w['table']['rows'] if r['month']==day['month'] and r['days'][0]<=d<=r['days'][1]
            and ('year' not in r or r['year']==day.get('year'))]
    require(len(rows)==1 and d in w['turn_days'], 'missing or ambiguous weather date')
    return rows[0]


def override(w, turn):
    return w.get('overrides',{}).get(str(turn),{})


def plan(w, row, turn, choice=None):
    """An explicit row or scenario outcome consumes no dice for that channel."""
    rule = override(w,turn)
    fixed = dict(row.get('fixed',{}), **rule.get('fixed',{}))
    if 'choice' in rule:
        ch = rule['choice']
        require(choice in ch['options'], 'weather requires an authorized choice')
        fixed[ch['channel']] = choice
    else:
        require(choice is None, 'unexpected weather choice')
    return dict(fixed=fixed, draws={k:0 if k in fixed else n for k,n in counts(w).items()})


def values(w, row, ground_total, zone, flight_total, fixed=None):
    fixed = fixed or {}
    config = w['resolution']['zones'][zone]
    line = row.get('zones',{}).get(zone,row)
    if 'ground' in fixed:
        ground = fixed['ground']
        if isinstance(ground,dict):
            ground = ground[zone]
    else:
        require(len(w['table']['columns'])==len(line['dice']), 'weather column count mismatch')
        states=[s for s,span in zip(w['table']['columns'],line['dice'])
                if span and span[0]<=ground_total<=span[1]]
        require(len(states)==1, 'weather roll not covered exactly once')
        code=states[0]
        ground=w[config['mapping']][code] if config.get('mapping') else code
    if 'flight' in fixed:
        flight=fixed['flight']
        if isinstance(flight,dict):
            flight=flight[zone]
    else:
        flights=[f for field,f in config['flight_ranges'].items()
                 if line[field] and line[field][0]<=flight_total<=line[field][1]]
        require(len(flights)<=1, 'overlapping flight outcomes')
        flight=flights[0] if flights else config['flight_default']
    require(flight in w['flight'] and ground in w['states'], 'unknown weather result')
    return dict(w['states'][ground],ground=ground,flight=flight)


def resolve(w,day,turn,dice,choice=None):
    row=row_for(w,day)
    spec=plan(w,row,turn,choice)
    n=spec['draws']['ground']
    require(len(dice)==sum(spec['draws'].values()) and all(type(x)==int and 1<=x<=6 for x in dice),
            'wrong weather dice')
    return {z:values(w,row,sum(dice[:n]),z,sum(dice[n:]),spec['fixed']) for z in w['regions']}


def possibilities(w,row,spec):
    def totals(k):
        n=spec['draws'][k]
        return range(n,n*6+1)
    for g in totals('ground'):
        for f in totals('flight'):
            yield {z:values(w,row,g,z,f,spec['fixed']) for z in w['regions']}


def triggers(w,day,zones,previous):
    out=[]
    for rule in w.get('triggers',[]):
        for z in rule.get('zones',list(zones)):
            if zones[z][rule['channel']] not in rule['states']:
                continue
            if 'year' in rule:
                require(day.get('year'), 'conditional weather requires calendar year')
                if rule['year']!=day['year']:
                    continue
            key=rule['id']+('.'+z if rule.get('per_zone') else '')
            if (rule.get('once') and key in previous) or any(x['key']==key for x in out):
                continue
            out.append(dict(key=key,zone=z,ref=rule['ref'],text=rule['text']))
    return out


def distribution(n):
    weights = {0:1}
    for _ in range(n):
        out = {}
        for prior,weight in weights.items():
            for face in range(1,7):
                out[prior+face] = out.get(prior+face,0)+weight
        weights = out
    return weights
