"""F 到期项目表与只处理一次的处理器。

table() 按 SoP 列出本游戏回合每个节点到期的事项：双方清理、天气判定（天气标志随回合换新）、
回合推进（含跨月）以及其他规则登记的延迟效果。输出行就是 phase.obligations 的格式，
open 是到本节点为止仍未办的项，交给 I（phase.survey / phase.close）。

handle() 把一项编成交给 E 的请求。每项的事件 ID 是确定的（清理 Cleanup.T<回合>.<阵营>、
天气 Weather.T<回合>、推进 ADV.T<回合>.0，与 vassal/gate.py、weather_turn.py 一致；
延迟效果 Effect.<id>.<序号>），重启后在已提交事件账里找到同一 ID 就不再发出；
结果未明（frozen）的 ID 只等 RECOVER，不重发。本模块只读，不落子、不掷骰。

阵营、清理标签、日期都从参数或模组资料取：清理标签默认读 vassal/module.json 的 cleanup，
日期由宿主按日期轨（vassal/gate.py track_date，见 dates_from_track）算好传入，缺了就报缺口，
不当作“不跨月”。
"""
import re
import sys
from .core import ROOT, RULES, SOP, natural, read, require

MODULE_FILE = ROOT / 'vassal/module.json'
EVENT_ID = re.compile(r'[\w.-]+\Z')
FIELDS = ('id', 'item_id', 'kind', 'actor', 'window', 'source_ref')


def dates_from_track(start, turn, track=None):
    """第 turn 回合与下一回合的日期轨读数。start 是剧本给的 {turn, month, day[, year]}。"""
    vassal = str(ROOT / 'vassal')
    if vassal not in sys.path:
        sys.path.insert(0, vassal)
    from gate import track_date
    if track is None:
        track = read(MODULE_FILE)['calendar']
    return dict(turn=track_date(track, start, turn), next=track_date(track, start, turn + 1))


class _Due(object):
    def __init__(self, ctx, rows):
        self.ctx = ctx
        self.clock = ctx['clock']
        self.rows = rows if rows is not None else SOP
        require(all(int(r['sop']) == i for i, r in enumerate(self.rows)), 'SoP rows out of order')
        require(natural(self.clock['turn']) and self.clock['turn'] > 0
                and natural(self.clock['sop']) and self.clock['sop'] < len(self.rows), 'invalid clock')
        self.gaps, self.refs = [], ['sop:{}:{}'.format(self.clock['turn'], self.clock['sop'])]

    def gap(self, code, *path):
        entry = dict(code=code, path=list(path), reason=code.replace('_', ' '))
        if entry not in self.gaps:
            self.gaps.append(entry)

    def actor(self, row, actors):
        who = row['segment_actor']
        first = self.clock['first']
        if who in ('first', 'second'):
            if first is None:
                self.gap('first_player_unknown', 'clock', 'first')
                return None
            return first if who == 'first' else next(s for s in self.ctx['sides'] if s != first)
        side = (actors or {}).get(row['segment'])
        if side is None:
            self.gap('segment_actor_unknown', 'actors', row['segment'])
            return None
        require(side in self.ctx['sides'], 'unknown side for ' + row['segment'])
        return side


def _item(event_ids, kind, actor, window, source_ref, turn, params, key=None):
    key = key or 'due.' + event_ids[0]
    return dict(id=key, item_id=key, kind='mandatory', actor=actor, window=list(window),
                source_ref=source_ref, due=dict(kind=kind, turn=turn, events=list(event_ids), params=params))


def _committed(records):
    out = {}
    for e in records:
        require(isinstance(e, dict) and e.get('id') and EVENT_ID.match(e['id']), 'invalid committed event')
        require(e['id'] not in out or out[e['id']] == e, 'conflicting committed event ' + e['id'])
        out[e['id']] = e
    return out


def _cleanup_hits(item, done):
    """清理也可能由别的批次用其他事件 ID 做过：按动作内容认，避免重启后再清一次。"""
    side, turn = item['actor'], item['due']['turn']
    return sorted(k for k, e in done.items() if k in item['due']['events'] or (
        e.get('action') == 'cleanup' and e.get('side') == side and e.get('turn') == turn))


def status(item, committed=(), frozen=()):
    """done / partial / recover / conflict / open。committed 是已核实事件记录，frozen 是结果未明的事件 ID。"""
    done = committed if isinstance(committed, dict) else _committed(committed)
    events = item['due']['events']
    if any(k in set(frozen) for k in events):
        return 'recover', []
    if item['due']['kind'] == 'cleanup':
        hits = _cleanup_hits(item, done)
        return ('conflict' if len(hits) > 1 else 'done' if hits else 'open'), hits
    hits = [k for k in events if k in done]
    if len(hits) == len(events):
        return 'done', hits
    if hits and hits != events[:len(hits)]:
        return 'conflict', hits
    return ('partial' if hits else 'open'), hits


def table(ctx, rows=None, dates=None, effects=(), committed=(), frozen=(), cleanup=None,
          actors=None, not_applicable=(), last_turn=None):
    """本回合各节点的到期项目表。

    ctx：ocs.handoff/1（用 sides、clock）。rows：SoP 行，默认 memory-design/sop.csv。
    dates：{turn:{month,day[,year]}, next:{...}}，缺则跨月未知。effects：延迟效果登记
    [{id, actor, due:{turn,sop}, window?, source_ref, actions?, effect?}]。committed：已核实事件
    [{id, turn, sop, action?, side?}]。frozen：结果未明的事件 ID。cleanup：阵营到清理标签，默认模组资料。
    actors：非先后手节点（weather、turn_end 等）的执行方。not_applicable：剧本依据的免办
    [{event_id, source_ref}]。last_turn：剧本末回合，到此不再推进。
    """
    q = _Due(ctx, rows)
    t, now = q.clock['turn'], q.clock['sop']
    done = _committed(committed)
    frozen = set(frozen)
    if cleanup is None:
        cleanup = read(MODULE_FILE).get('cleanup')
    skip = {}
    for x in not_applicable:
        require(x.get('event_id') and x.get('source_ref'), 'not_applicable needs event_id and source_ref')
        skip[x['event_id']] = x['source_ref']
    items, nodes = [], {}
    cleanup_ref = 'ocs43:' + RULES['native_windows']['cleanup']['ref']
    for n, row in enumerate(q.rows):
        seg = row['segment']
        ref = 'sop.csv:{}@{}'.format(seg, n)
        if seg == 'cleanup':
            side = q.actor(row, actors)
            if side is None:
                continue
            labels = (cleanup or {}).get(side)
            if not labels:
                q.gap('missing_cleanup_labels', 'cleanup', side)
            items.append(_item(['Cleanup.T{}.{}'.format(t, side)], 'cleanup', side, [n, n], ref, t,
                               dict(side=side, labels=list(labels or []), rule_ref=cleanup_ref)))
        elif seg == 'weather':
            side = q.actor(row, actors)
            if side is not None:
                items.append(_item(['Weather.T{}'.format(t)], 'weather', side, [n, n], ref, t,
                                   dict(purpose='weather', turn=t)))
        elif seg == 'turn_end':
            if last_turn is not None and t >= last_turn:
                q.refs.append('last_turn:{}'.format(last_turn))
                continue
            side = q.actor(row, actors)
            if side is None:
                continue
            here, nxt = (dates or {}).get('turn'), (dates or {}).get('next')
            if here and nxt:
                month_change = here['month'] != nxt['month']
            else:
                month_change = None
                q.gap('calendar_unknown', 'dates')
            items.append(_item(['ADV.T{}.0'.format(t + 1)], 'advance', side, [n, n], ref, t,
                               dict(to=dict(turn=t + 1, sop=0), date=nxt, month_change=month_change)))
    future, overdue, seen = [], [], {}
    for e in effects:
        key = e.get('id')
        require(isinstance(key, str) and EVENT_ID.match(key) and e.get('source_ref'), 'effect needs id and source_ref')
        if key in seen:
            if seen[key] != e:
                q.gap('conflicting_effect', 'effects', key)
            continue
        seen[key] = e
        when = e['due']
        require(natural(when['turn']) and when['turn'] > 0 and natural(when['sop'])
                and when['sop'] < len(q.rows), 'invalid effect due time')
        require(e['actor'] in ctx['sides'], 'unknown effect actor')
        window = e.get('window') or [when['sop'], when['sop']]
        require(window[0] == when['sop'] and window[0] <= window[1] < len(q.rows), 'invalid effect window')
        acts = e.get('actions')
        events = ['Effect.{}.{}'.format(key, i) for i in range(len(acts))] if acts else ['Effect.{}'.format(key)]
        it = _item(events, 'effect', e['actor'], window, e['source_ref'], when['turn'],
                   dict(effect=e.get('effect'), actions=list(acts or [])), key='due.Effect.' + key)
        if when['turn'] > t:
            future.append(it)
        elif when['turn'] < t:
            if status(it, done, frozen)[0] != 'done':
                overdue.append(it)
                q.gap('overdue_due_item', 'effects', key)
        else:
            items.append(it)
    data = dict(turn=t, nodes={}, obligations=[], open=[], items={}, status={}, events=[],
                future=future, overdue=overdue, not_applicable=[], choices=[], weather=None)
    for it in sorted(items, key=lambda i: (i['window'][0], i['id'])):
        if any(k in skip for k in it['due']['events']):
            data['not_applicable'].append(dict(id=it['id'], source_ref=skip[it['due']['events'][0]]))
            q.refs.append(skip[it['due']['events'][0]])
            continue
        row = {k: it[k] for k in FIELDS}
        st, hits = status(it, done, frozen)
        data['items'][it['id']] = it
        data['status'][it['id']] = st
        data['obligations'].append(row)
        nodes.setdefault(str(it['window'][0]), []).append(row)
        q.refs.append(it['source_ref'])
        if st == 'conflict':
            q.gap('conflicting_resolutions', 'committed', it['id'])
        elif st == 'recover':
            q.gap('unclear_due_event', 'frozen', it['id'])
        if st == 'done':
            last = done[hits[-1]]
            if not (natural(last.get('turn')) and natural(last.get('sop'))):
                q.gap('committed_event_clock_unknown', 'committed', hits[-1])
            else:
                data['events'].append(dict(id=hits[-1], turn=last['turn'], sop=last['sop'], kind='done',
                                           obligation_id=it['id'], actor=it['actor']))
        elif it['window'][0] <= now:
            data['open'].append(row)
        if it['due']['kind'] == 'effect' and not it['due']['params']['actions']:
            q.gap('effect_without_handler', 'effects', it['id'])
        if it['due']['kind'] == 'weather':
            data['weather'] = dict(turn=t, event_id=it['due']['events'][0], current=st == 'done')
            if st != 'done' and now > it['window'][1]:
                q.gap('weather_flags_stale', 'weather', t)
    data['nodes'] = nodes
    q.refs.append(cleanup_ref)
    useful = bool(data['obligations'] or future or overdue)
    return dict(coverage=('partial' if useful else 'unknown') if q.gaps else 'complete',
                gaps=q.gaps, evidence=sorted(set(q.refs)), data=data)


def handle(item, committed=(), frozen=()):
    """把一项编成交给 E 的请求：{status, actions, next_roll, advance, pending, gaps}。

    actions 是带确定事件 ID 的原生动作（vassal/actions.py 的格式）。done 时为空，
    重启后再调用不会再发；recover 时等原批恢复；partial 只给尚未提交的后续动作。
    """
    st, hits = status(item, committed, frozen)
    out = dict(status=st, actions=[], next_roll=None, advance=None, pending=None, gaps=[])
    due = item['due']
    if st in ('done', 'recover'):
        return out
    if st == 'conflict':
        out['gaps'].append('conflicting_resolutions')
        return out
    kind, p = due['kind'], due['params']
    if kind == 'cleanup':
        if not p['labels']:
            out.update(status='blocked', gaps=['missing_cleanup_labels'])
        else:
            out['actions'] = [dict(event=due['events'][0], action='cleanup', side=p['side'])]
    elif kind == 'weather':
        out['next_roll'] = dict(purpose='weather', event=due['events'][0], turn=p['turn'])
    elif kind == 'advance':
        out['advance'] = dict(event=due['events'][0], to=p['to'], month_change=p['month_change'])
        if p['month_change'] is None:
            out.update(status='blocked', gaps=['calendar_unknown'])
    else:
        if not p['actions']:
            out.update(status='blocked', gaps=['effect_without_handler'])
        else:
            for k, a in zip(due['events'], p['actions']):
                require('event' not in a, 'effect actions must not carry event ids')
                if k not in hits:
                    out['actions'].append(dict(a, event=k))
    return out
