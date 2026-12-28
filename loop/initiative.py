"""剧本规定的先手。没有规定的回合返回 None，由掷骰（initiative 待决）决定，调度器不代定。

first_player 的取值（来自启动交接包 Package.start()，或无启动档案时的配置）：
  None                    每回合都按规则掷骰
  "<阵营>"                只规定起始回合（与 startup 的 victory.first_player、arrival_rules.from_package 同一口径）
  {"<回合>": "<阵营>"|null, ..., "rest": "<阵营>"|null}
                          逐回合规定；null 表示该回合掷骰；rest 是未列出回合的统一规定（缺省为掷骰）
阵营名一律从调用方给的 sides 核对，不认具体阵营。
"""


def _need(ok, why):
    if not ok:
        raise ValueError(why)


def schedule(rule, start_turn, sides):
    """规范化为 dict(turns={'回合': 阵营或 None}, rest=阵营或 None)（键为字符串，便于存库）。格式不对抛 ValueError。"""
    sides = list(sides)
    ok = lambda v: v is None or v in sides
    if rule is None:
        return dict(turns={}, rest=None)
    if isinstance(rule, str):
        _need(rule in sides, '剧本先手不是双方之一：' + rule)
        _need(type(start_turn) is int and start_turn > 0, '剧本只写了先手阵营，但起始回合不明')
        return dict(turns={str(start_turn): rule}, rest=None)
    _need(isinstance(rule, dict), '剧本先手须为阵营名、逐回合表或 null')
    turns = {}
    for k, v in rule.items():
        if k == 'rest':
            continue
        _need(str(k).isdigit() and int(k) > 0, '先手表的回合号有误：' + str(k))
        _need(ok(v), '先手表第 {} 回合不是双方之一'.format(k))
        turns[str(int(k))] = v
    _need(ok(rule.get('rest')), '先手表 rest 不是双方之一')
    return dict(turns=turns, rest=rule.get('rest'))


def from_config(startup, cfg, clock):
    """建局时取剧本先手：有启动档案时以交接包为准，配置里的 first_player 只能与之一致；起始时钟的先手按规定补上。"""
    sides = cfg['sides']
    if startup is not None:
        rule = startup.get('first_player')
        _need(cfg.get('first_player') in (None, rule), '配置的先手与启动交接包不符')
        start, source = startup.get('start_turn'), 'startup:' + str(startup.get('id'))
    else:
        rule, start, source = cfg.get('first_player'), None, 'config'
    sched = schedule(rule, start if type(start) is int and start > 0 else clock['turn'], sides)
    sched['source'] = source
    want = fixed(sched, clock['turn'])
    if want is not None:
        _need(clock['first'] in (None, want), '起始先手与剧本规定不符')
        clock['first'] = want
    return sched


def check(sched, turn, side):
    """报回的先手须与剧本规定一致（剧本未规定的回合不限制）。"""
    want = fixed(sched, turn)
    _need(want is None or side == want, '第 {} 回合先手由剧本规定为 {}'.format(turn, want))


def fixed(sched, turn):
    """该回合剧本规定的先手；None 表示须掷骰决定（或没有规定）。"""
    if not sched:
        return None
    turns = {int(k): v for k, v in sched['turns'].items()}   # 存库后键为字符串
    return turns[turn] if turn in turns else sched.get('rest')
