"""Scenario tables are read-only. Date keys retain the printed scenario date."""
from datetime import date
from .core import require, natural, number, SOP


from . import weather_table
from . import weather_scope
from . import weather_effects


def weather(q, a):
    data = dict(ground=None, flight=None, next_roll=None, effects=[])
    w = q.src.get('weather_table') or q.table('weather')
    zone = a['zone']
    day = a['date']
    if w and isinstance(day, dict) and weather_scope.known_zone(w, zone):
        if weather_scope.pending(w, zone, q.ctx.get('scenario_id')):
            q.gap('weather_table_pending', 'weather', zone)
            return q.result(data)
        w = weather_scope.view(w, zone, q.ctx.get('scenario_id'))
    if not w or zone not in w['regions'] or not isinstance(day, dict):
        q.gap('missing_weather_table', 'weather', zone)
        return q.result(data)
    if weather_effects.unverified(w):
        q.gap('weather_table_unverified', 'weather', zone)
        return q.result(data)
    m, d = day['month'], day['day']
    date(day.get('year') or 2000, m, d)
    try:
        row = weather_table.row_for(w, day)
        choice = (q.src.get('turn_weather') or {}).get('choice',q.src.get('weather_choice'))
        spec = weather_table.plan(w,row,q.clock['turn'],choice)
        count = sum(spec['draws'].values())
    except (ValueError, KeyError):
        q.gap('date_not_covered', 'date')
        return q.result(data)
    ref = 'weather@{}:{}/{}'.format(w['version'], m, d)
    q.refs.append(ref)
    cached = q.src.get('turn_weather')
    if cached:
        if (cached['turn'] != q.clock['turn'] or cached['date'] != day or cached['table_version'] != w['version']
                or a['rolls'] not in ({},{'weather':cached['event_id']})
                or len(cached['dice'])!=count
                or cached['zones'][zone] != weather_table.resolve(w,day,q.clock['turn'],cached['dice'],choice)[zone]):
            q.gap('stale_weather','turn_weather')
            return q.result(data)
        q.refs.append(cached['event_id'])
        result = cached['zones'][zone]
        data.update(ground=result['ground'],flight=result['flight'],effects=[dict(kind='weather',target=zone,
            params=dict(ground=result['ground'],flight=result['flight'],event_id=cached['event_id'],date=day,
                        terrain=w['states'][result['ground']]))])
        weather_effects.apply(q, data, w, day, zone, cached['zones'], cached.get('tasks'))
        return q.result(data, True)
    if q.src.get('observed_weather') is not None:
        return _observed(q, a, data, w, zone, day, row, spec)
    if q.row()['segment'] != 'weather' or q.src.get('date') != day:
        q.gap('unconfirmed_weather_date_or_phase', 'date')
        return q.result(data)
    if q.src.get('weather_ref') != ref:
        q.gap('unconfirmed_scenario_table', 'weather_ref', ref)
        return q.result(data)
    events = q.events()
    hits = [e for e in events.values() if e.get('purpose') == 'weather']
    require(set(a['rolls']) <= {'weather'}, 'unexpected roll purpose')
    key = a['rolls'].get('weather')
    if not hits and not key and not q.gaps:
        if not count:
            zones=weather_table.resolve(w,day,q.clock['turn'],[],choice)
            result=zones[zone]
            data.update(ground=result['ground'],flight=result['flight'])
            weather_effects.apply(q, data, w, day, zone, zones)
            return q.result(data,True)
        data['next_roll'] = dict(purpose='weather', table_ref=ref)
        return q.result(data)
    if len(hits) != 1 or (key and hits[0]['id'] != key):
        q.gap('roll_not_unique_or_not_found', 'rolls', 'weather')
        return q.result(data)
    e = hits[0]
    dice = e.get('dice')
    if (e.get('kind') != 'roll' or e.get('table_ref') != ref or e.get('date') != day
            or not isinstance(dice, list) or len(dice) != count
            or any(not natural(x) or not 1 <= x <= 6 for x in dice)):
        q.gap('invalid_weather_roll', 'events', e['id'])
        return q.result(data)
    q.refs.append(e['id'])
    zones = weather_table.resolve(w,day,q.clock['turn'],dice,choice)
    result = zones[zone]
    ground = result['ground']
    data.update(ground=ground, flight=result['flight'])
    data['effects'] = [dict(kind='weather', target=zone, params=dict(
        ground=ground, flight=data['flight'], event_id=e['id'], date=day,
        terrain=w['states'][ground]))]
    weather_effects.apply(q, data, w, day, zone, zones)
    return q.result(data, True)


def _observed(q, a, data, w, zone, day, row, spec):
    """执行账没有本回合天气骰时，用宿主核对过的当前天气（记录板标志加用户声明）。不查骰，也不给 next_roll。"""
    seen = q.src['observed_weather']
    if seen['turn'] != q.clock['turn'] or seen['date'] != day or q.src.get('date') != day:
        q.gap('unconfirmed_weather_date_or_phase', 'date')
        return q.result(data)
    if a['rolls']:
        q.gap('roll_not_unique_or_not_found', 'rolls', 'weather')
        return q.result(data)
    now = seen['zones'][zone]
    for g in now['gaps']:
        q.gap(*g)
    q.refs += now['refs']
    got = {k: now[k] for k in ('ground', 'flight')}
    fits = [z for z in weather_table.possibilities(w, row, spec)
            if all(v is None or z[zone][k] == v for k, v in got.items())]
    if not fits:                                            # 本日期的表掷不出这种天气
        q.gap('observed_weather_not_in_table', 'observed_weather', zone)
        return q.result(data)
    data.update(got)
    if got['ground'] and got['flight']:
        data['effects'] = [dict(kind='weather', target=zone, params=dict(got, event_id=None, date=day,
                                                                        terrain=w['states'][got['ground']]))]
        zones = {z: v for z, v in seen['zones'].items() if v['ground'] and v['flight']}
        weather_effects.apply(q, data, w, day, zone, zones)
    return q.result(data, any(got.values()))


def arrivals(q, a):
    data = dict(due=[], future=[])
    side = a['side']
    require(side == q.ctx['viewer'], 'arrival lists must match viewer')
    if q.src.get('date') != a['date']:
        q.gap('unconfirmed_date', 'date')
        return q.result(data)
    table = q.src.get('calendar')
    if table is None:
        table = q.table('calendar')
    if table.get('complete') is not True or 'entries' not in table:
        q.gap('calendar_incomplete', 'calendar')
    for g in table.get('gaps', []):
        q.gap(g['code'], *g['path'])
    if table.get('source_ref'):
        q.refs.append(table['source_ref'])
    elif table.get('entries') or table.get('complete'):
        q.gap('missing_calendar_source', 'calendar')
        return q.result(data)
    done = set(a['fulfilled'])
    if 'fulfilled' in q.src:
        require(done == set(q.src['fulfilled']), 'stale fulfilled ids')
    if 'returns' in q.src:
        require(a['returns'] == q.src['returns'], 'stale returns')
    now = (q.clock['turn'], q.clock['sop'])
    unique = {}
    for r in table.get('entries', []) + a['returns']:
        if r['side'] != side or r['id'] in done:
            continue
        key = r['id']
        if key in unique and unique[key] != r:
            q.gap('conflicting_arrival', 'calendar', key)
            unique[key] = None
        else:
            unique[key] = r
    for key, r in sorted(unique.items()):
        if r is None:
            continue
        at = r['due']['turn'], r['due']['sop']
        require(natural(at[0]) and at[0] > 0 and natural(at[1]), 'invalid due time')
        n, unit = r['amount'], r['unit']
        require((n is None and unit is None) or
                ((natural(n) if unit == 'T' else number(n)) and n > 0 and unit), 'invalid amount')
        if at[1] >= len(q.src.get('sop', SOP)):
            q.gap('invalid_arrival_node', 'calendar', key)
            continue
        if at <= now:
            if q.conditions(r.get('when', {})) is not True:
                q.gap('arrival_condition_pending', 'calendar', key)
                continue
            options = [p for p in r['entry_options'] if q.conditions(p.get('when', {})) is True]
            if r['entry_options'] and not options:
                q.gap('entry_blocked', 'calendar', key)
                continue
        else:
            options = r['entry_options']
        item = {k: r[k] for k in ('id', 'kind', 'side', 'due', 'entity_ids', 'amount', 'unit')}
        item['entry_options'] = options
        data['due' if at <= now else 'future'].append(item)
        q.refs.append(key)
    for items in data.values():
        items.sort(key=lambda i: (i['due']['turn'], i['due']['sop'], i['id']))
    return q.result(data, any(data.values()))


def special(q, a):
    data = dict(eligible=None, costs=[], effects=[], choices=[])
    # Only exact, scenario-bound instantiations of an operation are supported.
    matches = [r for r in q.src.get('special', []) if r['match'] == a]
    if not matches:
        # 宿主无实例时按选定剧本的数据包规则表（special_rules.py）核定
        from . import special_rules
        return special_rules.evaluate(q, a, data)
    if len(matches) != 1:
        q.gap('special_rule_not_unique_or_missing', 'special', a['operation'])
        return q.result(data)
    rule = matches[0]
    require(rule['source_ref'], 'missing special rule source')
    q.refs.append(rule['source_ref'])
    row = q.row()
    actor = q.actor(row)
    if not actor:
        q.gap('unknown_actor', 'actor')
    elif (actor != q.ctx['actor'] or actor != rule['actor'] or actor != q.ctx['viewer']
          or row['segment'] not in rule['segments']):
        data['eligible'] = False
    else:
        data['eligible'] = q.conditions(rule['when'])
        if data['eligible']:
            totals = {}
            for c in rule['costs']:
                key = (c['account'], c['resource'], c['unit'])
                require((natural if c['unit'] == 'T' else number)(c['amount']), 'invalid cost')
                totals[key] = totals.get(key, 0) + c['amount']
            for (account, resource, unit), amount in totals.items():
                available = q.src.get('available', {}).get(account, {}).get(resource, {})
                valid = natural if unit == 'T' else number
                q.noted('available', account, resource)      # 余额有缺口时照算，但不算查全
                if available.get('unit') != unit or not valid(available.get('amount')):
                    q.gap('missing_balance', 'available', account, resource)
                    data['eligible'] = None
                elif available['amount'] < amount:
                    data['eligible'] = False
                    break
            if data['eligible']:
                data.update(costs=rule['costs'], effects=rule['effects'], choices=rule['choices'])
    return q.result(data, data['eligible'] is not None)
