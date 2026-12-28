"""停点（记录生效边界）。

compile_limit(request, start) 把观察者或玩家的期限请求编成一份不可变的“停点记录”（limit），
供 roles.termination.evaluate 逐点核对。本模块只计算、不读写任何文件；limit 由调用方（/）随角色状态保存，
恢复同一次运行时原样交回（kind='resume'），不重新起算。

边界约定（默认与按回合的期限都一样）：停在目标游戏回合 SETTLE 成功之后、下一回合 ADVANCE 之前，
即 boundary = {turn: N, after: 'settle'}。目标回合的结算和玩家回合报告都要先做完，不提前在节点 33 截停。

request 取值：
- None 或 {}                       默认：当前（入场时）游戏回合结束即停。回合中途入场只跑完剩余部分
- {'turn': N} / {'reports': M}     旧 until 参数，语义不变：turn 为绝对结束回合，reports 为累计报告份数
                                   （玩家回合数只有这一种写法，是累计值，不是从入场起的相对数）
- {'kind': 'turns', 'count': K}    相对回合数：入场所在回合算第 1 个（中途入场、反应环节入场也算），记录起点和目标。
                                   入场所在回合已经结算的不算，从下一回合起算且含它；续推同此，以续推时点为入场时点
- {'kind': 'turn', 'turn': N}      绝对结束回合
- {'kind': 'phase', 'turn': N, 'sop': S}  第 N 回合节点 S 完成后停（时点越过该节点）
- {'kind': 'date', 'date': {year, month, day}, 'calendar': {回合: 'YYYY-MM-DD'}}
                                   游戏内日期：停在包含该日期的那个游戏回合结束。回合与日期的对应须由剧本资料给出，
                                   缺对应表就阻塞（status='blocked'），不推算
- {'kind': 'real_time', 'at': ISO 带时区} 或 {'kind': 'real_time', 'minutes': M}（相对 start['at']）
                                   现实时间，必须带时区；起算点取 start['at']
- {'kind': 'end'}                  只停在终局：剧本末回合（取自启动包 last_turn，未知则只等规则终局）
- {'kind': 'resume', 'limit': 旧记录}  恢复同一次运行：原样复用，不后移目标
- {'kind': 'continue', 'previous': 旧记录, 'by': 'player', 'limit': 新请求或省略}
                                   玩家明确续推。省略新期限时按续推时点重新设默认停点

start 是入场（或续推）时点：{clock: {turn, sop, first}, event_seq, settled: [已结算回合], at: ISO 现实时间,
last_turn: 剧本末回合, calendar: {...}}。clock 必须有；其余缺了就不用于相应期限，需要时明确阻塞。

Python 3.6+（不用 fromisoformat）。
"""
import copy
import hashlib
import json
import re
from datetime import datetime, timedelta

SCHEMA = 'ocs.role.limit/1'
KINDS = ('default', 'legacy', 'turns', 'turn', 'phase', 'date', 'real_time', 'end')


class LimitError(ValueError):
    """请求本身不合法（不是缺资料）。code 供调用方分支。"""

    def __init__(self, why, code='bad_limit'):
        ValueError.__init__(self, why)
        self.code = code


def need(ok, why, code='bad_limit'):
    if not ok:
        raise LimitError(why, code)


def canon(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def digest(x):
    return hashlib.sha256(canon(x).encode('utf8')).hexdigest()[:16]


def posint(v):
    return type(v) is int and v > 0


# 现实时间 -------------------------------------------------------------------
ISO = re.compile(r'^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})$')


def parse_time(text):
    """解析带时区的 ISO 时间（3.6 的 strptime %z 不认冒号，先去掉）。不带时区的拒绝：现实时间必须记录时区。"""
    need(isinstance(text, str), '现实时间须为 ISO 字符串', 'bad_time')
    m = ISO.match(text.strip())
    need(m, '现实时间须带时区，例如 2026-12-27T18:00:00+08:00：' + text, 'need_timezone')
    day, hm, tz = m.groups()
    if len(hm) == 5:
        hm += ':00'
    tz = '+0000' if tz == 'Z' else tz.replace(':', '')
    return datetime.strptime(day + 'T' + hm + tz, '%Y-%m-%dT%H:%M:%S%z')


def tz_name(dt):
    off = dt.utcoffset()
    mins = int(off.total_seconds() // 60)
    sign = '+' if mins >= 0 else '-'
    return 'UTC{}{:02d}:{:02d}'.format(sign, abs(mins) // 60, abs(mins) % 60)


# 游戏内日期 -----------------------------------------------------------------
def as_date(d):
    if isinstance(d, dict):
        need(all(posint(d.get(k)) for k in ('year', 'month', 'day')), '游戏日期须含 year、month、day', 'bad_date')
        return '{:04d}-{:02d}-{:02d}'.format(d['year'], d['month'], d['day'])
    need(isinstance(d, str) and re.match(r'^\d{4}-\d{2}-\d{2}$', d), '游戏日期须为 YYYY-MM-DD 或 {year,month,day}', 'bad_date')
    return d


def turn_of_date(calendar, date):
    """包含该日期的游戏回合：开始日期不晚于它的最后一个回合。calendar 为 {回合: 开始日期}。"""
    rows = sorted((int(t), as_date(v)) for t, v in calendar.items())
    hit = [t for t, d in rows if d <= date]
    return hit[-1] if hit else None


# 起点 -----------------------------------------------------------------------
def origin(start):
    need(isinstance(start, dict) and isinstance(start.get('clock'), dict), 'start 须含 clock', 'bad_start')
    c = start['clock']
    need(posint(c.get('turn')) and type(c.get('sop')) is int and c['sop'] >= 0, 'start.clock 须含正整数 turn 和非负 sop',
         'bad_start')
    settled = [t for t in (start.get('settled') or []) if type(t) is int]
    out = dict(clock=dict(turn=c['turn'], sop=c['sop'], first=c.get('first')), event_seq=start.get('event_seq'),
               settled=sorted(set(settled)), at=None, tz=None)
    if start.get('at') is not None:
        t = parse_time(start['at'])
        out.update(at=start['at'], tz=tz_name(t))
    return out


def first_open_turn(org):
    """入场时尚未结算的第一个游戏回合，即相对回合数的第 1 个：通常就是入场所在回合（含这一回合）；当前回合已经 SETTLE
    （停在跨回合前）时没有剩余可跑，下一回合才是“当前要跑完的回合”。中途入局没有历史（settled 为空）时按未结算算。"""
    t = org['clock']['turn']
    return t + 1 if t in org['settled'] else t


# 编译 -----------------------------------------------------------------------
def compile_limit(request, start):
    """把期限请求编成停点记录。合法但缺资料时返回 status='blocked' 且列出 missing；请求本身不合法抛 LimitError。"""
    request = request or {}
    need(isinstance(request, dict), 'request 须为 dict 或 None')
    kind = request.get('kind')

    if kind == 'resume':
        prior = request.get('limit')
        check(prior)
        return copy.deepcopy(prior)                    # 恢复同一次运行：目标不随恢复时点后移

    if kind == 'continue':
        prior = request.get('previous')
        check(prior)
        need(request.get('by') == 'player' or request.get('explicit') is True,
             '续推须由玩家明确提出（by=player），否则按恢复处理', 'need_player')
        out = compile_limit(request.get('limit'), start)
        out['continues'] = prior['id']
        out['id'] = digest(body_of(out))
        return out

    org = origin(start)
    last_turn = start.get('last_turn') if posint(start.get('last_turn')) else None
    lim = dict(schema=SCHEMA, kind=None, domain='game', origin=org, request=copy.deepcopy(request),
               boundary=None, real=None, reports=None, scenario_last_turn=last_turn,
               status='ok', missing=[], continues=None)

    if kind is None:
        legacy = {k: request[k] for k in ('turn', 'reports') if request.get(k) is not None}
        extra = set(request) - {'turn', 'reports'}
        need(not extra, '未知的期限参数：' + '、'.join(sorted(extra)))
        if not legacy:                                 # 默认：当前游戏回合结束即停
            lim['kind'] = 'default'
            lim['boundary'] = dict(turn=first_open_turn(org), after='settle')
        else:                                          # 旧 until：绝对结束回合、累计报告份数，语义不变
            lim['kind'] = 'legacy'
            if 'turn' in legacy:
                need(posint(legacy['turn']), 'until.turn 须为正整数')
                lim['boundary'] = dict(turn=legacy['turn'], after='settle')
            if 'reports' in legacy:
                need(posint(legacy['reports']), 'until.reports 须为正整数')
                lim['reports'] = dict(count=legacy['reports'], cumulative=True)
    elif kind == 'turns':
        k = request.get('count')
        need(posint(k), 'turns 期限须给正整数 count')
        first = first_open_turn(org)
        lim.update(kind='turns', boundary=dict(turn=first + k - 1, after='settle', counted_from=first, count=k))
    elif kind == 'turn':
        need(posint(request.get('turn')), 'turn 期限须给正整数 turn')
        lim.update(kind='turn', boundary=dict(turn=request['turn'], after='settle'))
    elif kind == 'phase':
        need(posint(request.get('turn')) and type(request.get('sop')) is int and request['sop'] >= 0,
             'phase 期限须给 turn 和 sop')
        lim.update(kind='phase', boundary=dict(turn=request['turn'], sop=request['sop'], after='node'))
    elif kind == 'date':
        date = as_date(request.get('date'))
        cal = request.get('calendar') or start.get('calendar')
        lim.update(kind='date', request=dict(lim['request'], date=date))
        if not isinstance(cal, dict) or not cal:
            lim.update(status='blocked', missing=['calendar：剧本给出的游戏回合与日期对应表'])
        else:
            t = turn_of_date(cal, date)
            if t is None:
                lim.update(status='blocked', missing=['calendar 中没有不晚于 {} 的回合'.format(date)])
            else:
                lim['boundary'] = dict(turn=t, after='settle', date=date)
    elif kind == 'real_time':
        lim.update(kind='real_time', domain='real')
        if request.get('at') is not None:
            t = parse_time(request['at'])
            lim['real'] = dict(deadline=t.isoformat(), tz=tz_name(t), since=org['at'], relative=None)
        else:
            m = request.get('minutes')
            need(type(m) in (int, float) and m > 0, 'real_time 期限须给 at（带时区）或正数 minutes')
            if org['at'] is None:
                lim.update(status='blocked', missing=['start.at：相对现实时间的起算点（带时区）'])
            else:
                t = parse_time(org['at']) + timedelta(minutes=m)
                lim['real'] = dict(deadline=t.isoformat(), tz=tz_name(t), since=org['at'], relative=m)
    elif kind == 'end':
        lim['kind'] = 'end'
        if last_turn:
            lim['boundary'] = dict(turn=last_turn, after='settle', scenario_end=True)

    else:
        raise LimitError('未知的期限种类：' + str(kind))

    b = lim['boundary']
    if b and b.get('turn') is not None:
        need(b['turn'] >= org['clock']['turn'] or kind == 'legacy',
             '目标回合 {} 早于入场回合 {}'.format(b['turn'], org['clock']['turn']), 'target_passed')
        if last_turn and b['turn'] > last_turn:        # 不越过剧本末回合；保留原请求以便核对
            b['turn'] = last_turn
            b['clamped_to_scenario_end'] = True
    lim['id'] = digest(body_of(lim))
    return lim


def body_of(lim):
    return {k: v for k, v in lim.items() if k != 'id'}


def check(lim):
    """核对一份停点记录没有被改动：id 是正文的摘要。"""
    need(isinstance(lim, dict) and lim.get('schema') == SCHEMA, '不是停点记录', 'bad_record')
    need(lim.get('id') == digest(body_of(lim)), '停点记录被改动过，不能用于恢复', 'tampered')
    return lim
