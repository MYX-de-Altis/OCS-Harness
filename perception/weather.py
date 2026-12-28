"""天气状态表：从记录板读当前天气和日期，按天气表给出某个日期的分布。"""
from . import base
from .base import need


def _inside(box, x, y):
    return box[0] <= x < box[2] and box[1] <= y < box[3]


def _nearest(points, x, y, limit):
    best = min(points, key=lambda p: (p['at'][0] - x) ** 2 + (p['at'][1] - y) ** 2)
    d = ((best['at'][0] - x) ** 2 + (best['at'][1] - y) ** 2) ** .5
    return (best, d) if d <= limit else (None, d)


def read(snap, pack):
    """当前地面状态、飞行状态和日期。读不出的项为 None 并列入 unknown，不给默认值。"""
    w = pack.get('weather') if pack else None
    need(w, 'not_covered', '数据包没有天气资料')
    t = w['track']
    out = dict(ground={}, flight={}, date=dict(month=None, day=None), unknown=[], unverified=[])
    for p in snap['pieces']:
        if p['map'] != t['map'] or p['name'] is None:
            continue
        if p['name'] in t['ground_markers']:
            region = t['ground_markers'][p['name']]
            hit = [b for b in t['ground_boxes'] if _inside(b['box'], p['x'], p['y'])]
            if len(hit) == 1:
                state = hit[0]['state']
                out['ground'][region] = dict(state=state, label=w['states'][state]['label'],
                                             column=w['states'][state]['column'], verified=hit[0]['verified'])
                if not hit[0]['verified']:
                    out['unverified'].append('ground:' + region)
        elif p['name'] in t['flight_markers']:
            region = t['flight_markers'][p['name']]
            value = t['flight_layer']['values'].get(str(p['layers'].get(t['flight_layer']['label'])))
            if value:
                out['flight'][region] = dict(state=value, text=w['flight'][value])
        elif p['name'] == t['month_marker']:
            best, _ = _nearest(t['month_points'], p['x'], p['y'], t['max_point_distance'])
            if best:
                out['date']['month'] = best['month']
                if not best['verified']:
                    out['unverified'].append('month')
        elif p['name'] == t['turn_marker']:
            best, _ = _nearest(t['turn_points'], p['x'], p['y'], t['max_point_distance'])
            if best:
                out['date']['day'] = best['day']
                if not best['verified']:
                    out['unverified'].append('day')
    for region in w['regions']:
        if region not in out['ground']:
            out['unknown'].append('ground:' + region)
        if region not in out['flight']:
            out['unknown'].append('flight:' + region)
    out['unknown'] += [k for k in ('month', 'day') if out['date'][k] is None]
    return out


def forecast(pack, month, day):
    """以项目规则指定的骰数、区域和辅助表计算分布。"""
    from turn_tools import weather_table
    w = pack.get('weather') if pack else None
    need(w, 'not_covered', '数据包没有天气资料')
    need(isinstance(month, int) and isinstance(day, int) and 1 <= month <= 12, 'bad_request', '日期须为月份和日期的整数')
    rows = [r for r in w['table']['rows'] if r['month'] == month and r['days'][0] <= day <= r['days'][1]]
    need(len(rows) == 1, 'not_covered', '天气表没有覆盖该日期', month=month, day=day)
    row = rows[0]
    try:
        counts = weather_table.counts(w)
        weights = weather_table.distribution(counts['ground'])
        air = weather_table.distribution(counts['flight'])
        grounds, flights = {}, {}
        for zone in w['regions']:
            ground = grounds[zone] = {}
            flight = flights[zone] = dict.fromkeys(w['flight'],0)
            for total,n in weights.items():
                result = weather_table.values(w,row,total,zone,min(air),row.get('fixed'))
                state = result['ground']
                ground[state] = ground.get(state,0)+n
            for total,n in air.items():
                result = weather_table.values(w,row,min(weights),zone,total,row.get('fixed'))
                flight[result['flight']] += n
    except (KeyError,ValueError) as e:
        need(False,'not_covered','天气资料不完整 '+str(e))
    return dict(month=month, days=row['days'], denominator=sum(weights.values()),flight_denominator=sum(air.values()),
                flight=next(iter(flights.values())) if all(v==next(iter(flights.values())) for v in flights.values())
                else flights, **grounds)


def zone_forecast(pack, month, day, zone, scenario=None, year=None):
    """按剧本和天气区实际适用的表给出分布。表待核、剧本未定或日期不在表内都返回 not_covered，不当晴天。"""
    from turn_tools import weather_table, weather_scope
    w = pack.get('weather') if pack else None
    need(w, 'not_covered', '数据包没有天气资料')
    need(isinstance(month, int) and isinstance(day, int) and 1 <= month <= 12, 'bad_request', '日期须为月份和日期的整数')
    try:
        v = weather_scope.view(w, zone, scenario)
        need(zone in v['regions'], 'not_covered', '未知天气区', zone=zone)
        row = weather_table.row_for(v, dict(month=month, day=day, year=year))
        counts = weather_table.counts(v)
        weights = weather_table.distribution(counts['ground'])
        air = weather_table.distribution(counts['flight'])
        ground, flight = {}, dict.fromkeys(v['flight'], 0)
        for total, n in weights.items():
            state = weather_table.values(v, row, total, zone, min(air), row.get('fixed'))['ground']
            ground[state] = ground.get(state, 0) + n
        for total, n in air.items():
            flight[weather_table.values(v, row, min(weights), zone, total, row.get('fixed'))['flight']] += n
        src = weather_scope.source(w, zone, scenario)
    except (KeyError, ValueError) as e:
        need(False, 'not_covered', '天气资料待核 ' + str(e), zone=zone, scenario=scenario, month=month, day=day)
    return dict(zone=zone, scenario=scenario, date=dict(year=year, month=month, day=day), days=row['days'],
                ground=ground, flight=flight, denominator=sum(weights.values()),
                flight_denominator=sum(air.values()), table=src)


def _scope(w, now, month, day, scenario):
    """表出处与缺页、待核天气区、当前状态触发的专规条件效果（年份和历史不明时列为未知）。"""
    from turn_tools import weather_scope
    pending = {z: weather_scope.pending(w, z, scenario) for z in w.get('extra_zones', {})}
    pending = {z: why for z, why in pending.items() if why}
    try:
        src = weather_scope.source(w, None, scenario)
    except (KeyError, ValueError) as e:
        src = dict(pending=str(e))
    zones = {r: dict(ground=v['state'], flight=now['flight'].get(r, {}).get('state')) for r, v in now['ground'].items()}
    cond = weather_scope.conditional(w, dict(month=month, day=day), zones, None)
    gaps = ['天气区待核：%s（%s）' % (z, why) for z, why in sorted(pending.items())]
    gaps += ['天气表待核：' + src['pending']] if 'pending' in src else []
    gaps += ['剧本未在数据包内核对天气表：' + x for x in src.get('unchecked', [])]
    gaps += ['专规条件效果待核：%s（%s）' % (x['key'], x['why']) for x in cond['unknown']]
    gaps += ['专规效果未建模，须人工核对：' + x['key'] for x in cond['applies'] if x['pending']]
    return dict(table=src, pending_zones=pending, conditional=cond), gaps


def table(snap, pack, month=None, day=None, scenario=None):
    """的对外结果：当前状态、其效果，以及指定或当前日期的分布。"""
    w = pack.get('weather') if pack else None
    need(w, 'not_covered', '数据包没有天气资料')
    now = read(snap, pack)
    month = month or now['date']['month']
    day = day or now['date']['day']
    data = dict(now=now, effects={r: w['states'][v['state']] for r, v in now['ground'].items()}, forecast=None)
    data['scope'], extra = _scope(w, now, month, day, scenario)
    if month and day and 'pending' not in data['scope']['table']:
        from turn_tools import weather_scope
        if weather_scope.view(w, None, scenario) is w:
            data['forecast'] = forecast(pack, month, day)
        else:
            data['forecast'] = {z: zone_forecast(pack, month, day, z, scenario) for z in w['regions']}
    gaps = ['读不出：' + x for x in now['unknown']] + ['格位未经存档样本验证：' + x for x in now['unverified']]
    if not data['forecast']:
        gaps.append('没有日期，未给出天气分布')
    gaps += extra
    return base.result('weather', data, dict(now='observed', effects='module_data', forecast='derived', scope='derived'),
                       snap, pack, files=('weather', 'terrain'), rules=[w['resolution']['rules_ref'],w['resolution']['aid_ref']],
                       assumptions=['分布只是天气表上的骰点比例，不含专规的首次泥泞等特殊处理'], gaps=gaps)
