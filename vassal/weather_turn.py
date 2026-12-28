"""One native weather event per game turn. The gate owns calendar and pack selection."""
import hashlib
import json
from native import require
import native


def stamp(table):
    raw = json.dumps(table, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode('ascii')
    return hashlib.sha256(raw).hexdigest()


def load_table(binding):
    w=binding.get('weather')
    require(isinstance(w,dict) and w.get('schema')=='ocs-perception/weather/1' and w.get('version') and
            stamp(w)==binding.get('weather_sha'), 'missing or modified project weather data')
    return w


def review(w, scenario=None):
    """生成天气指令前的认证关。返回缺口列表，空表示可用；任一项非空都不得生成 roll。

    沿用 scenario.weather 的缺口代号：weather_table_pending（剧本/天气区/具名表 status 非 modeled），
    weather_table_unverified（表或其 source 声明 verified 为 false、或 status 非 modeled）。
    剧本或天气区改用了别的表/覆盖时，本入口只认默认表，记 weather_scope_unsupported，不退回默认表掷骰。
    """
    from turn_tools import weather_effects, weather_scope
    gaps = []
    def gap(code, zone, why):
        g = dict(code=code, zone=zone, why=why)
        if g not in gaps:
            gaps.append(g)
    why = weather_effects.unverified(w)
    if why:
        gap('weather_table_unverified', None, why)
    for zone in sorted(w.get('regions') or {}):
        why = weather_scope.pending(w, zone, scenario)
        if why:
            gap('weather_table_pending', zone, why)
            continue
        v = weather_scope.view(w, zone, scenario)
        if v is not w:
            gap('weather_scope_unsupported', zone, 'scenario or zone uses its own weather table')
        elif weather_effects.unverified(v):
            gap('weather_table_unverified', None, weather_effects.unverified(v))
    if not w.get('regions'):
        gap('missing_weather_table', None, 'no weather regions')
    if not isinstance(w.get('start'), dict):     # 无起始日期就排不出当回合的日期行，不能掷骰
        gap('weather_start_unknown', None, 'weather table has no scenario start date (start)')
    return gaps


def pending(binding, turn):
    """表未认证或待核时返回不含 action 的待核结果（不能当批次执行）；可用时返回 None。

    binding 没有天气表（weather 为 None）时同样返回待核结果，缺口取 binding['gaps']（装配方写明缺什么），
    未写时记 missing_weather_table。"""
    if binding.get('weather') is None:
        gaps = list(binding.get('gaps') or [dict(code='missing_weather_table', zone=None, why='no weather table')])
        return dict(event='Weather.T{}'.format(turn), purpose='weather', weather_sha=None, pending=gaps)
    w = load_table(binding)
    gaps = review(w, binding.get('scenario_id'))
    if not gaps:
        return None
    return dict(event='Weather.T{}'.format(turn), purpose='weather', weather_sha=stamp(w), pending=gaps)


def order(binding,turn,choice=None):
    from turn_tools import weather_table as table
    w=load_table(binding)
    gaps=review(w,binding.get('scenario_id'))
    require(not gaps,'weather table not certified: '+'; '.join('{}:{}'.format(g['code'],g['why']) for g in gaps))
    row=table.row_for(w,table.day_for(w,turn))
    n=sum(table.plan(w,row,turn,choice)['draws'].values())
    action=dict(event='Weather.T{}'.format(turn),action='roll' if n else 'note',count=n,source='vassal',
                purpose='weather',weather_sha=stamp(w))
    if not n:
        action['text']='Weather by scenario'
    if choice is not None:
        action['weather_choice']=choice
    return action


def current_day(b,w,turn):
    from turn_tools import weather_table as table
    expected=table.day_for(w,turn)
    tr=table.calendar_track(w)
    for kind,part in [('month','months'),('turn','days')]:
        points=[u['position'][1:] for u in b.units.values() if u['name']==tr[kind+'_marker']
                and u['position'][0]==tr['map']]
        require(len(points)==1,'missing or ambiguous date marker')
        distances=sorted((sum((a-c)**2 for a,c in zip(pos,points[0])),int(n)) for n,pos in tr[part].items())
        require(distances[0][0]<=w['track']['calendar_radius']**2 and distances[0][0]<distances[1][0]
                and distances[0][1]==expected['month' if kind=='month' else 'day'],'calendar and board disagree')
    return expected


def markers(board, track, zones):
    moves, changes = [], []
    for kind in ('ground', 'flight'):
        names = track[kind+'_markers']
        require(set(names.values()) == set(zones), 'weather regions do not match board')
        for name, zone in names.items():
            ids = [k for k,u in board.units.items() if u['name'] == name and u['position'][0] == track['map']]
            require(len(ids) == 1, 'missing or duplicate '+name)
            key = ids[0]
            unit = board.unit(key)
            if kind == 'flight':
                layer = track['flight_write']['layer']
                value = track['flight_write']['values'][zones[zone]['flight']]
                if unit['state'][layer] != value:
                    changes.append((key,layer,value))
            else:
                boxes = [r for r in track['ground_boxes'] if r['state'] == zones[zone]['ground']]
                target = track.get('ground_targets',{}).get(zones[zone]['ground'])
                require(len(boxes) == 1 and target and track.get('placement_source'), 'unverified ground target')
                x1,y1,x2,y2 = boxes[0]['box']
                require(x1 <= target[0] < x2 and y1 <= target[1] < y2, 'ground target outside box')
                _,x,y = unit['position']
                if not (x1 <= x < x2 and y1 <= y < y2):
                    moves.append((key,[track['map']] + target))
    return moves, changes


def compile_roll(plan, action, req, engine, mod, src, journal):
    w = req['weather_table']
    require(plan.b.phase == 1 and len(req['actions']) == 1 and not plan.pending
            and action['weather_sha'] == stamp(w), 'wrong weather stage, table or batch')
    turn = req['weather_turn']
    from turn_tools import weather_table as table
    day=current_day(plan.b,w,turn)
    choice=action.get('weather_choice')
    row=table.row_for(w,day)
    spec=table.plan(w,row,turn,choice)
    n=sum(spec['draws'].values())
    require(action==order(dict(weather=w,weather_sha=stamp(w),scenario_id=req.get('weather_scenario')),turn,choice),
            'wrong weather event')
    for result in table.possibilities(w,row,spec):
        markers(plan.b,w['track'],result)
    plan.journal.order(action['event'],action)
    dice=[]
    if n:
        path=journal/'weather.d6'
        if not path.exists():
            native.call(engine,mod,src,[('weatherDie',n)],weather_journal=path)
        raw=path.read_bytes()
        require(len(raw)==n and all(x in b'123456' for x in raw),'weather draw incomplete; inspect original journal')
        dice=[int(x) for x in raw.decode('ascii')]
        plan.journal.roll(action['event'],action['event'],n,dice)
    zones=table.resolve(w,day,turn,dice,choice)
    moves,changes=markers(plan.b,w['track'],zones)
    for key,pt in moves:
        plan.walk([key],[pt])
    for key,layer,value in changes:
        plan.change(key,layer,value)
    past={t['key'] for e in plan.history.values() for t in e.get('weather',{}).get('tasks',[])}
    past.update(w.get('already_triggered',[]))
    tasks=table.triggers(w,day,zones,past)
    split=spec['draws']['ground']
    return dict(dice=dice,total=sum(dice),source='vassal',weather=dict(
        turn=turn,date=day,zones=zones,event_id=action['event'],dice=dice,choice=choice,tasks=tasks,
        ground_dice=dice[:split],flight_dice=dice[split:],fixed=spec['fixed'],
        scenario_ref=table.override(w,turn).get('ref',w.get('scenario_ref')),
        rules_ref=w['resolution']['rules_ref'],aid_ref=w['resolution']['aid_ref'],
        table_version=w['version'],table_sha=action['weather_sha']))
