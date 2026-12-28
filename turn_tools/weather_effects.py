"""天气结算的两道关：只用认证表；条件效果按数据包 weather.json 的 triggers 声明结算。

认证：表视图 view['table']（或其 source）声明 verified 为 false、或 status 不是 modeled 时视为未认证，不出天气。
条件效果：每条 trigger 可声明
    status  'modeled' 表示效果已核实；缺省或其他值为待核
    effect  {..}      已核实时的结构化效果，原样放进 effects[*].params.effect（数值从这里读，逻辑不认具体内容）
已核实且有 effect 的命中项生成效果；其余命中项、历史或年份不明的项一律给待核缺口，不当成不适用。
状态说明文字（states[*].effects）若没有任何 trigger 覆盖该状态，仍按旧口径给 conditional_weather_effects_require_review。
"""
from . import weather_scope

MODELED = 'modeled'


def unverified(view):
    """None 表示认证表；否则返回原因。"""
    t = view.get('table') or {}
    src = t.get('source')
    if t.get('status', MODELED) != MODELED:
        return 'table status ' + str(t.get('status'))
    if t.get('verified') is False or isinstance(src, dict) and src.get('verified') is False:
        return 'table not verified'
    return None


def _rule(w, key):
    for r in w.get('triggers', []):
        if key == r['id'] or key.startswith(r['id'] + '.'):
            return r
    return None


def _covered(w, channel, state):
    return any(r.get('channel') == channel and state in r.get('states', []) for r in w.get('triggers', []))


def settle(w, day, zone, zones, previous=None, tasks=None):
    """返回 dict(effects=[...], gaps=[(code, path...)])。

    zones 为 weather_table.resolve() 的全部天气区结果；previous 为已触发过的 key 集合，None 表示历史不明。
    tasks 给出时（原生天气事件已按完整历史算出的 triggers）直接采用，不再重算。
    """
    if tasks is not None:
        hits, unknown = list(tasks), []
    else:
        c = weather_scope.conditional(w, day, zones, previous)
        hits, unknown = c['applies'], c['unknown']
    effects, gaps = [], []
    for h, unsure in [(x, False) for x in hits] + [(x, True) for x in unknown]:
        rule = _rule(w, h['key'])
        if rule is not None and rule.get('per_zone') and h['zone'] != zone:
            continue
        if unsure:
            gaps.append(('conditional_weather_unknown', 'triggers', h['key'], h.get('why', 'unknown')))
        elif rule is None or rule.get('status') != MODELED or not isinstance(rule.get('effect'), dict):
            gaps.append(('conditional_weather_effect_pending', 'triggers', h['key']))
        else:
            effects.append(dict(kind='weather_rule', target=zone if rule.get('per_zone') else None,
                                params=dict(rule=rule['id'], key=h['key'], ref=rule.get('ref'),
                                            text=rule.get('text'), effect=dict(rule['effect']))))
    ground = zones[zone]['ground']
    if w['states'][ground].get('effects') and not _covered(w, 'ground', ground):
        gaps.append(('conditional_weather_effects_require_review', 'states', ground, 'effects'))
    return dict(effects=effects, gaps=gaps)


def apply(q, data, w, day, zone, zones, tasks=None):
    """scenario.weather 用：把结算结果并入 data['effects'] 和 q 的缺口。历史取 source.weather_triggered。"""
    hist = q.src.get('weather_triggered')
    r = settle(w, day, zone, zones, None if hist is None else set(hist), tasks)
    data['effects'] += r['effects']
    for g in r['gaps']:
        q.gap(*g)
