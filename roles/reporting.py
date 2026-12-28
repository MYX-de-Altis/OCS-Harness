"""观察者报告的槽位与短报。按历史边界取证；用户短报（见文件末段）。

一个槽位对应一个已完成的玩家回合，只由“实际 SoP 清理完成且核验通过”的事件建立：
  - 槽位记局、分支、游戏回合、玩家回合序号（本回合第几个清理节点）、实际方、边界快照和事件范围；
  - 边界快照取清理完成那一刻的读点（point.event_seq 必须正好是该清理事件的序号），不拿当前盘面代替；
  - 反应阶段、临时待决等非清理事件不建槽位，只返回 ignored；
  - 次回合先手与上一玩家回合同一方时，槽位键带游戏回合号，照样分成两份；
  - 中途加入或读取历史积压时，只按历史里各自的边界读点还原；缺读点的列为 missing，不补造。

槽位存放在对局目录的 observer/slots.json（观察者专用，不在双方可读的 sides/、sim/、shared/ 下）。
报告文件存放：observer/public/reports 与 observer/omniscient/reports 分开，写入前经 visibility.vet
按视角核查；不再用旧版的 shared/observer（双方可读，且会被 session.overview.audit 当作交接包检查）。
用户短报：compose 按固定模板生成正文（已执行 / 计划与分析分栏、带图摘要、提前停止），
render 写成 Markdown，publish 生成并存放、在 play.reports 登记“已保存”。截图由 capture出。
补发与去重（，见文件末段）：
  - 四种状态分开记：生成（compose，只在内存）、保存（报告文件 + 台账）、交付（send 回执核过）、补图（台账里的版本）；
  - 台账 observer/ledger.json 按 report_id 记每一份报告（同一槽位公开版、全知版各一份），交付尝试与回执单独记，
    不写进 play.reports；play.reports 每个已完成的玩家回合只一条（只记槽位报告，停止报告不记），
    因此报告份数、回执份数都不用来推导真实 SoP；
  - 报告文件保存后不再改写：补图、停止补记作为同一 report_id 的新版本记在台账，未交付时随正文一起发，
    已交付时只发增补；
  - 掉线后 redeliver 只补未交付或待增补的；上一次尝试状态不明时先用 lookup 查原记录，查不清不重发；
  - 停止（ halt）由 final_report 处理：恰在清理边界时并入该玩家回合的报告；玩家回合中途停下时
    出一份带停止栏的中途报告（停止槽位，不算已完成的玩家回合）；同一时点、重复回调、跨分支的同一段历史都不重复报告。
Python 3.6+。
"""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for extra in (str(ROOT), str(ROOT / 'session')):
    if extra not in sys.path:
        sys.path.append(extra)

from roles import common_board, entry, state, visibility   # noqa: E402
from roles.state import RoleError            # noqa: E402

SLOTS = 'ocs.observer.slots/1'
POINT_KEYS = ('game_id', 'branch', 'seal', 'snapshot', 'clock', 'event_seq', 'pending_actor')


def fail(code, why):
    raise RoleError(why, code)


def check(ok, code, why):
    if not ok:
        fail(code, why)


def is_int(v):
    return type(v) is int


# 存放 -----------------------------------------------------------------------
def store_file(project):
    return Path(project).resolve() / 'observer' / 'slots.json'


def read_slots(project):
    f = store_file(project)
    if not f.is_file():
        return dict(schema=SLOTS, slots={})
    data = json.loads(f.read_text('utf8'))
    check(data.get('schema') == SLOTS, 'bad_store', '槽位文件格式不符：' + str(f))
    return data


def write_slots(project, data):
    f = store_file(project)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), 'utf8')
    os.replace(str(tmp), str(f))


# 时序表 ---------------------------------------------------------------------
def context(project, rows=None):
    """(play, sess, rows)。rows 不给时取本局 session.json 登记的时序表。"""
    project = Path(project).resolve()
    play = entry.read_play(project)
    check(play.get('role') == 'observer', 'not_observer', '本局不是观察者模式，没有观察者报告槽位')
    ws = entry.session_modules()[0]
    sess = ws.load(project)
    if rows is None:
        rows = ws.sop_rows(sess, project)
    return play, sess, rows


def boundaries(rows):
    """report：每个玩家回合的末节点（清理环节），按时序先后即玩家回合序号；events_only：只记事件的反应节点。"""
    return dict(report=[int(r['sop']) for r in rows if r['segment'] == 'cleanup'],
                events_only=[int(r['sop']) for r in rows if r['segment'].startswith('reaction')])


def owner_of(rows, sop, first, sides):
    """清理节点所属玩家回合的实际方。先手未定时为 None。"""
    r = next((x for x in rows if int(x['sop']) == int(sop)), None)
    if r is None or first not in sides:
        return None
    other = next(s for s in sides if s != first)
    return {'first': first, 'second': other}.get(r['turn_owner'])


def slot_key(game_id, branch, turn, half):
    return '{}/{}/T{}/P{}'.format(game_id, branch, turn, half)


# 取证 -----------------------------------------------------------------------
def check_point(play, point):
    check(isinstance(point, dict), 'bad_point', '边界读点须为对象')
    miss = [k for k in POINT_KEYS if k not in point]
    check(not miss, 'bad_point', '边界读点缺字段：' + '、'.join(miss))
    check(point['game_id'] == play['game_id'], 'game_mismatch',
          '读点属于 {}，本局是 {}'.format(point['game_id'], play['game_id']))
    check(point['seal'] == (play.get('startup') or {}).get('seal'), 'seal_mismatch', '读点绑定的启动封存不是本局这一份')
    check(isinstance(point['branch'], str) and point['branch'], 'bad_point', '读点须给出分支')
    check(isinstance(point['snapshot'], str) and point['snapshot'], 'bad_point', '读点须给出边界盘面快照')
    c = point['clock']
    check(isinstance(c, dict) and is_int(c.get('turn')) and is_int(c.get('sop')), 'bad_point', '读点时点须含整数 turn、sop')
    check(is_int(point['event_seq']) and point['event_seq'] >= 0, 'bad_point', 'event_seq 须为非负整数')


def classify(event, rows):
    """None 表示是清理边界；否则返回不建槽位的原因。"""
    ends = boundaries(rows)
    if event.get('pending') or event.get('kind') == 'pending':
        return '临时待决只记事件，不建报告槽位'
    if event.get('action') != 'cleanup':
        return '不是清理事件'
    if not is_int(event.get('sop')) or event['sop'] not in ends['report']:
        return '事件节点不是本局时序表里的清理节点'
    return None


def record_boundary(project, point, event, rows=None):
    """用一个已确认、已核验的清理完成事件建立报告槽位。

    point：清理完成那一刻的读点（CONTRACT 的 point 字段），event_seq 须等于 event['seq']；
    event：{id, action:'cleanup', turn, sop, side, seq, verified:True, receipt?}，由宿主在回执核验后给出。
    返回 {status: recorded | exists | ignored, slot?, reason?}。同一槽位同一事件重复回调返回 exists；
    同一槽位换了事件或快照则拒绝（boundary_conflict），不覆盖已取的证据。
    """
    play, sess, rows = context(project, rows)
    check(isinstance(event, dict), 'bad_event', '事件须为对象')
    why = classify(event, rows)
    if why:
        return dict(status='ignored', reason=why, event=event.get('id'))
    check_point(play, point)
    check(event.get('verified') is True, 'unverified', '清理事件尚未核验通过（回执未核实），不建槽位')
    check(isinstance(event.get('id'), str) and event['id'], 'bad_event', '清理事件须有事件号')
    check(is_int(event.get('turn')) and is_int(event.get('seq')), 'bad_event', '清理事件须含整数 turn、seq')
    clock = point['clock']
    check(clock['turn'] == event['turn'] and clock['sop'] >= event['sop'], 'not_boundary_point',
          '读点 T{}/{} 不是 T{}/{} 清理完成时的盘面'.format(clock['turn'], clock['sop'], event['turn'], event['sop']))
    check(point['event_seq'] == event['seq'], 'not_boundary_point',
          '读点的已确认事件序号是 {}，清理事件是 {}：边界快照须取清理完成那一刻，不用之后的盘面'.format(
              point['event_seq'], event['seq']))
    sides = play['sides']
    actual = owner_of(rows, event['sop'], clock.get('first'), sides)
    check(actual is not None, 'first_unknown', '先手未定，无法确定这个玩家回合的实际方')
    check(event.get('side') == actual, 'owner_mismatch',
          '清理事件记的是 {}，按时序和先手这个玩家回合属于 {}'.format(event.get('side'), actual))
    half = boundaries(rows)['report'].index(event['sop']) + 1
    key = slot_key(play['game_id'], point['branch'], event['turn'], half)
    data = read_slots(project)
    old = data['slots'].get(key)
    if old:
        same = (old['event_id'] == event['id'] and old['snapshot'] == point['snapshot']
                and old['event_seq'] == event['seq'])
        check(same, 'boundary_conflict', '{} 已按事件 {} 取证，不以另一份证据覆盖'.format(key, old['event_id']))
        return dict(status='exists', slot=old)
    slot = dict(key=key, game_id=play['game_id'], branch=point['branch'], game_turn=event['turn'],
                player_turn=half, node=event['sop'], side=actual, first=clock.get('first'),
                clock=dict(turn=clock['turn'], sop=clock['sop'], first=clock.get('first')),
                snapshot=point['snapshot'], seal=point['seal'], event_id=event['id'], event_seq=event['seq'],
                events=event_range(data, sess, rows, point['branch'], event, half,
                                   common_board.baseline(project, point['branch'])),
                receipt=event.get('receipt'), recorded_at=entry.now())
    data['slots'][key] = slot
    write_slots(project, data)
    return dict(status='recorded', slot=slot)


def event_range(data, sess, rows, branch, event, half, base=None):
    """本玩家回合的事件范围 (after, through]。上一玩家回合有槽位时接其 through；
    是开局后的第一个玩家回合时从 0 起；否则 after 为 None，complete 为假（中途加入，起点未取证）。
    base：中途入局的基线（common_board.baseline）。基线落在本玩家回合内时从基线之后算起，不含基线本身；只有基线正是回合开头
    （节点 0）才算完整，否则本玩家回合入局之前的部分没有记录，complete 为假。"""
    ends = boundaries(rows)['report']
    prev = ((event['turn'], half - 1) if half > 1 else (event['turn'] - 1, len(ends)))
    before = [s for s in data['slots'].values()
              if s['branch'] == branch and (s['game_turn'], s['player_turn']) == prev]
    if before:
        return dict(after=before[0]['event_seq'], through=event['seq'], complete=True)
    if base is not None:
        c, floor = base['clock'], ends[half - 2] if half > 1 else -1
        if c['turn'] == event['turn'] and floor < c['sop'] <= event['sop']:
            return dict(after=base['event_seq'], through=event['seq'], complete=c['sop'] == 0)
        return dict(after=None, through=event['seq'], complete=False)
    start = sess.get('start') or {}
    opening = (event['turn'] == start.get('turn', 1) and
               not [n for n in ends if (start.get('sop') or 0) <= n < event['sop']])
    if opening:
        return dict(after=0, through=event['seq'], complete=True)
    return dict(after=None, through=event['seq'], complete=False)


def restore(project, history, rows=None):
    """读取历史积压：history 是宿主从历史库取出的 [{event, point}]，point 是该事件当时的边界读点。
    逐条按边界还原；缺读点的列入 missing，不拿当前盘面补；非清理事件列入 ignored；
    读点或事件核不过的列入 rejected（带 code），其余条目照常还原。"""
    out = dict(recorded=[], exists=[], ignored=[], missing=[], rejected=[])
    play, sess, rows = context(project, rows)
    for h in history:
        ev, pt = h.get('event') or {}, h.get('point')
        why = classify(ev, rows)
        if why:
            out['ignored'].append(dict(event=ev.get('id'), reason=why))
            continue
        if pt is None:
            out['missing'].append(dict(event=ev.get('id'), reason='历史里没有该清理完成时的边界读点，不补造'))
            continue
        try:
            r = record_boundary(project, pt, ev, rows)
        except RoleError as e:
            out['rejected'].append(dict(event=ev.get('id'), code=e.code, reason=str(e)))
            continue
        out[r['status']].append(r['slot']['key'])
    return out


# 待报 -----------------------------------------------------------------------
def slots(project, branch=None):
    """全部已取证的槽位，按分支、回合、玩家回合排序。"""
    data = read_slots(project)
    got = [s for s in data['slots'].values() if branch is None or s['branch'] == branch]
    return sorted(got, key=lambda s: (s['branch'], s['game_turn'], s['player_turn']))


def find_slot(project, key):
    """已取证的槽位或停止槽位（的中途停止报告用）；没有时为 None。"""
    data = read_slots(project)
    return data['slots'].get(key) or (data.get('stops') or {}).get(key)


def due(project, branch='main'):
    """已取证但还没登记报告的槽位。只看槽位，不按当前时点推算更早的玩家回合。
    已并入停止报告的（同一分支、同一事件序号）和别的分支已报过的同一段历史也不再列。
    返回项兼容 Observer.due 的字段（key、game_turn、player_turn、node、snapshot），snapshot 是边界快照。"""
    play = entry.read_play(project)
    check(play.get('role') == 'observer', 'not_observer', '本局不是观察者模式，没有观察者报告槽位')
    have = {r['key'] for r in play.get('reports') or []}
    return [dict(s) for s in slots(project, branch) if s['key'] not in have and not covered(project, s)]



def report_file(project, audience, key):
    """报告文件位置（不含扩展名）：observer/<audience>/reports/<分支>-T<回合>-P<玩家回合>。"""
    from roles import visibility
    parts = key.split('/')
    check(len(parts) == 4, 'bad_key', '报告键须为 局/分支/T回合/P玩家回合：' + str(key))
    return visibility.folder(project, audience, 'reports') / '-'.join(parts[1:])


def store_report(project, audience, key, body, text=None):
    """按视角核查后把报告写到观察者目录，返回 {json, md?}。audience 取 public / omniscient：
    public 不得含仅一方可见的资料或全知图；omniscient 须玩家已启用全知，且只引用本代次的全知图。
    只负责存放，不登记交付。"""
    from roles import visibility
    check(isinstance(body, dict) and body.get('key') == key, 'bad_report', '报告正文须带同一个 key')
    visibility.vet(project, audience, body)
    f = report_file(project, audience, key)
    data = dict(body, audience=audience)
    if audience == 'omniscient':
        data['generation'] = visibility.read_view(project)['generation']
    js, md = f.parent / (f.name + '.json'), f.parent / (f.name + '.md')
    visibility.write_json(js, data)
    out = dict(json=str(js))
    if text is not None:
        md.write_text(text, 'utf8')
        out['md'] = str(md)
    return out



REPORT = 'ocs.observer.report/1'
OUTCOMES = ('continue', 'pause', 'limit', 'rule_end', 'coordinator_end')
CHANGE_KINDS = ('hex', 'resource', 'other')       # 关键格、资源、其他
# 分析里不许出现的胜负断言：推测不能写成规则胜负（正式胜方只来自规则结算，写在“提前停止”栏）
CLAIMS = ('获胜', '胜出', '已胜', '判胜', '胜负已分', '赢得', '必胜', '必败', '告负', '落败')
RESUME = dict(pause='可续推：补足条件后从原位置恢复，沿用原期限',
              limit='可续推：须玩家显式续推，期限重新计算',
              rule_end='不能续推：规则已判终局',
              coordinator_end='可由玩家显式续推')
NEXT_TEXT = dict(public='公共事务（下一游戏回合的先手待定）', none='无（对局已停止）')


def report_id(key, audience):
    """同一槽位、同一视角的报告 ID 固定：补图、补发都用它找回同一份报告。"""
    return 'RPT-' + hashlib.sha256('{}|{}'.format(key, audience).encode('utf8')).hexdigest()[:16]


def sentences(text):
    return [x for x in re.split('[。！？!?]', text or '') if x.strip()]


def visible(vis, audience, scope):
    """资料项在该视角下能否写进报告。全知只到授权范围内的阵营。"""
    if vis in (None, 'public'):
        return True
    return audience == 'omniscient' and vis in scope['sides']


def report_view(project, audience):
    """(audience, 授权范围)。不给 audience 时取当前视角；全知须正处全知视角。"""
    v = visibility.view(project)
    audience = audience or v['mode']
    check(audience in visibility.AUDIENCES, 'bad_audience', 'audience 取 public 或 omniscient')
    if audience == 'omniscient':
        v = visibility.need_omniscient(project)
        return audience, v['grant']['scope'], v['generation']
    return audience, dict(sides=[], kinds=[]), v['generation']


def accept_events(events, slot, sides, audience, scope):
    """只收本玩家回合范围内、已确认的事件；返回 (写进报告的, 全部事件 id, 已执行的计划 id)。"""
    rng = slot['events']
    kept, ids, done = [], set(), set()
    for e in events or ():
        check(isinstance(e, dict) and isinstance(e.get('id'), str) and e['id'], 'bad_event', '事件须为带 id 的对象')
        check(e.get('confirmed') is True or e.get('verified') is True, 'unconfirmed',
              '事件 {} 未确认：短报只写已确认事件'.format(e['id']))
        seq = e.get('seq')
        check(is_int(seq) and seq <= rng['through'] and (rng['after'] is None or seq > rng['after']), 'out_of_range',
              '事件 {} 的序号 {} 不在本玩家回合的取证范围 ({}, {}] 内'.format(e['id'], seq, rng['after'], rng['through']))
        check(e.get('side') in list(sides) + ['public'], 'bad_event', '事件 {} 的行动方须为本局阵营或 public'.format(e['id']))
        check(isinstance(e.get('text'), str) and e['text'].strip(), 'bad_event', '事件 {} 没有文字'.format(e['id']))
        check(e['id'] not in ids, 'bad_event', '事件重复：' + e['id'])
        ids.add(e['id'])
        if e.get('plan'):
            done.add(e['plan'])
        vis = e.get('visible_to', 'public')
        if visible(vis, audience, scope):
            kept.append(dict(id=e['id'], seq=seq, side=e['side'], text=e['text'].strip(), visible_to=vis))
    return sorted(kept, key=lambda x: x['seq']), ids, done


def accept_changes(changes, ids, kept, audience, scope):
    """关键格与资源变化：每条须以已确认事件或边界快照为据；依据在该视角下不可见的整条不写。"""
    out = []
    for c in changes or ():
        check(isinstance(c, dict) and isinstance(c.get('text'), str) and c['text'].strip(), 'bad_change',
              '变化须为 {text, kind, evidence}')
        kind = c.get('kind', 'other')
        check(kind in CHANGE_KINDS, 'bad_change', '变化种类取 ' + '、'.join(CHANGE_KINDS))
        ev = c.get('evidence')
        check(isinstance(ev, list) and ev, 'no_evidence',
              '变化“{}”没有依据：须列出支撑它的已确认事件 id 或 snapshot'.format(c['text']))
        unknown = [x for x in ev if x != 'snapshot' and x not in ids]
        check(not unknown, 'no_evidence', '变化“{}”引用的事件不在本玩家回合的已确认事件里：{}'.format(
            c['text'], '、'.join(map(str, unknown))))
        vis = c.get('visible_to', 'public')
        if visible(vis, audience, scope) and all(x == 'snapshot' or x in kept for x in ev):
            out.append(dict(text=c['text'].strip(), kind=kind, evidence=list(ev), visible_to=vis))
    return out


def recorded_plans(project, generation):
    """本代次全知资料里已记录的计划（visibility.gather 读到的），按 id。"""
    d = visibility.folder(project, 'omniscient', 'materials')
    got = {}
    for f in sorted(d.glob('g{}-*.json'.format(generation))) if d.is_dir() else []:
        data = json.loads(f.read_text('utf8'))
        if data.get('generation') != generation:
            continue
        for it in data.get('items') or []:
            if it.get('kind') == 'plans':
                got[it['id']] = it
    return got


def plan_text(it):
    body = it.get('body')
    if isinstance(body, dict):
        for k in ('text', 'summary', 'goal'):
            if isinstance(body.get(k), str) and body[k].strip():
                return body[k].strip()
    if isinstance(it.get('text'), str) and it['text'].strip():
        return it['text'].strip()
    return '（计划 {} 无文字摘要）'.format(it['id'])


def accept_plans(project, plans, audience, scope, generation, done):
    """计划栏。公开视角一律不列；全知只列授权范围内、本代次已读取的、尚未执行的计划。返回 (items, note)。"""
    if audience != 'omniscient':
        return [], '公开视角不列任何一方的计划'
    if 'plans' not in scope['kinds']:
        return [], '全知授权范围不含计划'
    have = recorded_plans(project, generation)
    if plans is None:
        want = sorted(have)
    else:
        want = [p.get('id') if isinstance(p, dict) else p for p in plans]
        unknown = [p for p in want if p not in have]
        check(not unknown, 'no_evidence', '这些计划不在本代次已读取的全知资料里，不补造：' + '、'.join(map(str, unknown)))
    out = []
    for pid in want:
        it = have[pid]
        if pid in done or not visible(it.get('visible_to'), audience, scope):
            continue
        out.append(dict(id=pid, side=it.get('side'), visible_to=it.get('visible_to'), text=plan_text(it),
                        source=it.get('source')))
    if not out:
        return [], '授权范围内没有已记录、未执行的计划' if have else '本代次还没有读取全知资料（先 visibility.gather）'
    return out, None


def accept_analysis(analysis, refs):
    """至多两句、须有依据（basis 列出报告里写到的事件、计划 id 或 snapshot）；无依据时省略。返回 (text, basis, note)。"""
    if analysis in (None, ''):
        return None, [], None
    if isinstance(analysis, str):
        analysis = dict(text=analysis)
    check(isinstance(analysis, dict) and isinstance(analysis.get('text'), str), 'bad_analysis',
          '分析须为 {text, basis}')
    text = analysis['text'].strip()
    check(len(sentences(text)) <= 2, 'too_long', '分析至多两句')
    claim = [w for w in CLAIMS if w in text]
    check(not claim, 'speculative_result',
          '分析里写了胜负断言（{}）：推测不能写成规则胜负，正式胜方只来自规则结算'.format('、'.join(claim)))
    basis = analysis.get('basis') or []
    if not text or not basis or not isinstance(basis, list) or any(b not in refs for b in basis):
        return None, [], '分析无可核依据（或依据不在本视角的报告里），已省略'
    return text, list(basis), None


def stop_section(stop, sides):
    """提前停止（ 的决策原样带入）：原因、证据、能否续推；只有规则终局才写正式胜方。"""
    if not stop:
        return None
    check(isinstance(stop, dict) and stop.get('outcome') in OUTCOMES, 'bad_stop',
          '停止决策的 outcome 取 ' + '、'.join(OUTCOMES))
    if stop['outcome'] == 'continue':
        return None
    why = stop.get('text') or stop.get('reason')
    check(isinstance(why, str) and why.strip(), 'bad_stop', '提前停止须写明原因')
    refs = stop.get('evidence_refs')
    check(isinstance(refs, list) and refs, 'no_evidence', '提前停止须带证据（evidence_refs）')
    winner = stop.get('official_winner')
    outcome = stop['outcome']
    check(winner is None or outcome == 'rule_end', 'speculative_result',
          '{} 不是规则终局，不能写正式胜方：推测不写成规则胜负'.format(outcome))
    check(winner is None or winner in sides, 'bad_stop', '正式胜方须为本局阵营')
    resume = stop.get('resume_ref')
    can = outcome != 'rule_end' and resume is not None
    note = RESUME[outcome] if (can or outcome == 'rule_end') else '缺续接位置（resume_ref），不能直接续推'
    if outcome == 'rule_end':
        result = '规则判定终局：{} 胜'.format(winner) if winner else '规则判定终局，胜方未由规则结算给出'
    else:
        result = '未分胜负（不是规则终局，不作胜负推断）'
    return dict(outcome=outcome, reason=stop.get('reason'), text=why.strip(), evidence=list(refs),
                event_id=stop.get('event_id'), resume_ref=resume, can_resume=can, resume_note=note,
                official_winner=winner, result=result)


def next_of(rows, slot, sides):
    """本玩家回合之后的行动方：同一游戏回合内取下一清理节点的主人；末一个玩家回合之后是公共事务（定先手）。"""
    ends = boundaries(rows)['report']
    if slot['player_turn'] < len(ends):
        return owner_of(rows, ends[slot['player_turn']], slot['first'], sides)
    return 'public'


def shots_for(project, key, audience):
    """报告用图：该视角的出图记录（全知没有记录时用公开图）。返回 (images, 待补说明)。全局图排在前。"""
    from roles import capture
    rec = capture.read_store(project)['captures'].get(key) or {}
    viewer = audience if audience in rec else ('public' if 'public' in rec else None)
    if viewer is None:
        return [], ['全部图：尚未出图，报告先用边界快照与已确认事件的文字']
    views = {s['image']['file']: vid for vid, s in rec[viewer].items() if s.get('image')}
    st = capture.status_of(project, key, viewer)
    return [dict(i, view=views.get(i['file'])) for i in st['images']], capture.notes(project, key, viewer)


def compose(project, key, events, changes=(), next_actor=None, plans=None, analysis=None, stop=None, audience=None):
    """按固定模板生成一个已取证槽位的用户短报正文（不写文件）。

    events：本玩家回合的已确认事件 [{id, seq, side(阵营|public), text, confirmed:True, visible_to?, plan?}]，
            seq 须在槽位事件范围内；visible_to 为单方的只进授权范围内的全知版；
    changes：关键格与资源变化 [{text, kind: hex|resource|other, evidence:[事件 id|'snapshot'], visible_to?}]；
    next_actor：不给时按时序推出；给了且与时序不符时拒绝；
    plans：全知版的未执行计划，取本代次 gather 读到的 id（None 表示授权范围内全部）；公开版一律不列；
    analysis：{text, basis:[报告里的事件 / 计划 id 或 snapshot]}，至多两句，无依据时省略；
    stop： 的停止决策（outcome、reason/text、evidence_refs、resume_ref、official_winner、event_id）。
    返回正文；已经过 visibility.vet 核查。"""
    play = entry.read_play(project)
    check(play.get('role') == 'observer', 'not_observer', '本局不是观察者模式，没有观察者短报')
    slot = find_slot(project, key)
    check(slot is not None, 'no_slot', '没有这个已取证的报告槽位：{}。短报只按历史边界写'.format(key))
    audience, scope, generation = report_view(project, audience)
    sides = play['sides']
    _, _, rows = context(project)
    kept, ids, done = accept_events(events, slot, sides, audience, scope)
    kept_ids = {e['id'] for e in kept}
    chg = accept_changes(changes, ids, kept_ids, audience, scope)
    plan_items, plan_note = accept_plans(project, plans, audience, scope, generation, done)
    halt = stop_section(stop, sides)
    check(not slot.get('partial') or halt, 'bad_stop', '停止槽位的报告须带停止决策')
    if halt and halt['outcome'] == 'rule_end':
        derived = 'none'
    elif slot.get('partial'):
        derived = slot['side']          # 中途停下：续推时仍由本玩家回合的实际方（公共阶段为 public）接着走
    else:
        derived = next_of(rows, slot, sides)
    if next_actor is None:
        next_actor = derived
    check(next_actor in list(sides) + ['public', 'none'], 'bad_next', '下一行动方须为本局阵营、public 或 none')
    check(derived in ('public', None) or next_actor == derived, 'next_mismatch',
          '按时序下一行动方是 {}，给的是 {}'.format(derived, next_actor))
    refs = kept_ids | {p['id'] for p in plan_items} | {'snapshot'}
    text, basis, a_note = accept_analysis(analysis, refs)
    images, pending = shots_for(project, key, audience)
    actions = {s: [e for e in kept if e['side'] == s] for s in sides}
    head = next((i for i in images if i.get('view') == 'global'), images[0] if images else None)
    line = '第 {} 游戏回合第 {} 个玩家回合（{}）：已确认行动 {} 项，关键变化 {} 项，下一行动方 {}'.format(
        slot['game_turn'], slot['player_turn'], slot['side'], len(kept), len(chg), NEXT_TEXT.get(next_actor, next_actor))
    if slot.get('partial'):
        line = '第 {} 游戏回合{}中途停止于节点 {}：已确认行动 {} 项，关键变化 {} 项'.format(
            slot['game_turn'], '公共阶段' if slot['side'] == 'public' else '第 {} 个玩家回合（{}）'.format(
                slot['player_turn'], slot['side']), slot['node'], len(kept), len(chg))
    if halt:
        line += '；已停止：' + halt['text']
    from roles import capture
    body = dict(schema=REPORT, report_id=report_id(key, audience), key=key, audience=audience,
                kind='stop' if slot.get('partial') else 'turn',
                game_id=slot['game_id'], branch=slot['branch'], game_turn=slot['game_turn'],
                player_turn=slot['player_turn'], player=slot['side'], node=slot['node'], clock=slot['clock'],
                snapshot=slot['snapshot'], basis=capture.basis(slot),
                summary=dict(text=line, image=head, image_pending=len(pending)),
                executed=dict(actions=actions, public=[e for e in kept if e['side'] == 'public'], changes=chg,
                              next_actor=next_actor, range=slot['events']),
                planned=dict(plans=plan_items, note=plan_note, analysis=text, analysis_basis=basis,
                             analysis_note=a_note),
                images=images, image_pending=pending, stop=halt, at=entry.now(),
                continue_without_confirmation=halt is None,
                note='观察者短报，只给用户，不得交给任何一方会话')
    return visibility.vet(project, audience, body)


def stop_lines(s, head):
    return ['', head, '', '**原因**：' + s['text'], '', '**证据**：' + '；'.join(s['evidence']), '',
            '**能否续推**：' + s['resume_note'], '', '**胜负**：' + s['result']]


def render(r):
    """短报正文写成 Markdown（沿用 Observer.text 的模板：标题、按方列行动、变化、下一行动方、分析、图）。"""
    ex, pl = r['executed'], r['planned']
    title = '# 第 {} 游戏回合 · {} 的玩家回合'.format(r['game_turn'], r['player'])
    if r.get('kind') == 'stop':
        title = '# 第 {} 游戏回合 · {}（中途停止）'.format(
            r['game_turn'], '公共阶段' if r['player'] == 'public' else r['player'] + ' 的玩家回合')
    lines = [title, '', '> 摘要：' + r['summary']['text']]
    head = r['summary']['image']
    if head:
        lines += ['', '![{}]({})'.format(head.get('view') or head['event'], head['file'])]
    lines += ['', '## 已执行', '']
    for side, acts in ex['actions'].items():
        lines.append('**{}**：{}'.format(side, '；'.join(a['text'] for a in acts) if acts else '无行动'))
    if ex['public']:
        lines.append('**公共**：' + '；'.join(a['text'] for a in ex['public']))
    lines += ['', '**关键格与资源变化**：' + ('；'.join(c['text'] for c in ex['changes']) or '无'), '',
              '**下一行动方**：' + NEXT_TEXT.get(ex['next_actor'], ex['next_actor'])]
    if not ex['range']['complete']:
        lines += ['', '（本玩家回合的起点未取证：只列取证到的事件）']
    lines += ['', '## 计划与分析（未执行）', '']
    if pl['plans']:
        lines += ['- **{}**：{}'.format(p['side'], p['text']) for p in pl['plans']]
    else:
        lines.append('（{}）'.format(pl['note']))
    if pl['analysis']:
        lines += ['', '**分析（推断）**：' + pl['analysis']]
    s = r.get('stop')
    if s:
        lines += stop_lines(s, '## 提前停止')
    for img in r['images']:
        if img is not head:
            lines += ['', '![{}]({})'.format(img.get('view') or img['event'], img['file'])]
    for p in r['image_pending']:
        lines += ['', '（待补图：{}）'.format(p)]
    b, rng = r['basis'], r['executed']['range']
    lines += ['', '依据：边界快照 {} · 清理事件 {} · 已确认事件 #{}–#{}'.format(
        b['snapshot'][:12], b['event'], '?' if rng['after'] is None else rng['after'], rng['through'])]
    return '\n'.join(lines) + '\n'




def publish(project, key, events, changes=(), next_actor=None, plans=None, analysis=None, stop=None, audience=None):
    """生成并存放一份用户短报：写报告文件、记入台账，槽位报告另在 play.reports 登记“已保存”
    （不是“已交付”：交付走 deliver）。参数同 compose。
    去重按 report_id（槽位 + 视角）：同一槽位可以各出一份公开版和全知版；同一份已保存时拒绝（already_reported），
    补图走 capture.retake + deliver，补发走 deliver / redeliver。已并入停止报告的槽位、别的分支已报过的同一段历史也拒绝。
    上次保存到一半（文件已写、台账或 play.reports 未登记）时不重新生成，按已存文件补登记，status='recovered'。
    返回正文加 files {json, md} 与 status（saved | recovered）；正常报告 continue_without_confirmation=True。"""
    play = entry.permit(project, 'report')
    check(play.get('role') == 'observer', 'not_observer', '本局不是观察者模式，没有观察者短报')
    audience = audience or visibility.view(project)['mode']
    check(audience in visibility.AUDIENCES, 'bad_audience', 'audience 取 public 或 omniscient')
    rid = report_id(key, audience)
    old = read_ledger(project)['reports'].get(rid)
    if old is not None:
        if old['kind'] == 'turn' and key not in {r.get('key') for r in play.get('reports') or []}:
            return finish(project, json.loads(Path(old['file']).read_text('utf8')), dict(json=old['file'], md=old['md']),
                          'recovered')
        fail('already_reported', '{}（{}）已保存过报告 {}：补图用 capture.retake 后 deliver，补发用 deliver，不新建'.format(
            key, audience, rid))
    legacy = [r for r in play.get('reports') or [] if r.get('key') == key and
              (r.get('report_id') or report_id(key, r.get('audience') or 'public')) == rid]
    check(not legacy, 'already_reported', '{} 已在 play.reports 登记过这份报告，不新建'.format(key))
    slot = find_slot(project, key)
    if slot is not None:
        why = covered(project, slot, audience)
        check(not why, 'already_reported', why)
    f = report_file(project, audience, key)
    js, md = f.parent / (f.name + '.json'), f.parent / (f.name + '.md')
    if js.is_file():
        body = json.loads(js.read_text('utf8'))
        if body.get('schema') == REPORT and body.get('report_id') == rid:
            if not md.is_file():
                md.write_text(render(body), 'utf8')
            return finish(project, body, dict(json=str(js), md=str(md)), 'recovered')
    body = compose(project, key, events, changes, next_actor, plans, analysis, stop, audience)
    files = store_report(project, body['audience'], key, body, render(body))
    return finish(project, body, files, 'saved')



LEDGER = 'ocs.observer.ledger/1'
STATES = ('saved', 'unknown', 'supplement_due', 'delivered')   # 已保存未交付 / 交付状态不明 / 已交付待增补 / 已交付


def ledger_file(project):
    return visibility.base(project) / 'ledger.json'


def read_ledger(project):
    f = ledger_file(project)
    if not f.is_file():
        return dict(schema=LEDGER, reports={})
    data = json.loads(f.read_text('utf8'))
    check(data.get('schema') == LEDGER, 'bad_store', '报告台账格式不符：' + str(f))
    return data


def write_ledger(project, data):
    visibility.write_json(ledger_file(project), data)


def finish(project, body, files, status):
    """保存后的登记：先记台账（按 report_id，已有不覆盖），再给槽位报告在 play.reports 补一条（每槽位一条）。"""
    rid = body['report_id']
    led = read_ledger(project)
    if rid not in led['reports']:
        stop = body.get('stop')
        gen = body.get('generation')
        if gen is None and body['audience'] == 'omniscient':
            gen = visibility.read_view(project)['generation']
        led['reports'][rid] = dict(
            report_id=rid, key=body['key'], audience=body['audience'], kind=body.get('kind') or 'turn',
            branch=body['branch'], game_turn=body['game_turn'], player_turn=body['player_turn'], generation=gen,
            history=dict(event_id=body['basis']['event'], event_seq=body['executed']['range']['through'],
                         snapshot=body['basis']['snapshot']),
            file=files['json'], md=files['md'], sha=dict(json=visibility.sha(files['json']), md=visibility.sha(files['md'])),
            images=[i['file'] for i in body.get('images') or []], saved_at=body['at'], status='saved',
            stops=[stop['event_id']] if stop and stop.get('event_id') else [], rev=0, revisions=[],
            delivered_rev=None, delivered_at=None, attempts=[])
        write_ledger(project, led)
    if (body.get('kind') or 'turn') == 'turn':
        play = entry.read_play(project)
        if body['key'] not in {r.get('key') for r in play.get('reports') or []}:
            rec = dict(key=body['key'], report_id=rid, audience=body['audience'], at=body['at'], file=files['json'],
                       md=files['md'], image_pending=len(body.get('image_pending') or []), status='saved',
                       stop=body.get('stop') and body['stop']['outcome'])
            state.update_state(project, play['revision'], play['epoch'], 'report:' + rid, dict(reports=[rec]))
    return dict(body, files=files, status=status)


def covered(project, slot, audience=None):
    """槽位是否已由别的报告覆盖（返回原因或 None）：同一分支同一事件序号已并入停止报告；
    别的分支上同一段历史（同一清理事件、序号与边界快照）已报过。audience 给出时只看该视角。"""
    for e in read_ledger(project)['reports'].values():
        if audience is not None and e['audience'] != audience:
            continue
        h = e['history']
        if e['kind'] == 'stop' and e['key'] != slot['key'] and e['branch'] == slot['branch'] and \
                h['event_seq'] == slot['event_seq']:
            return '{} 已并入同一时点的停止报告 {}，不另出'.format(slot['key'], e['report_id'])
        if e['kind'] == 'turn' and e['branch'] != slot['branch'] and \
                (h['event_id'], h['event_seq'], h['snapshot']) == (slot['event_id'], slot['event_seq'], slot['snapshot']):
            return '{} 与分支 {} 的报告 {} 是同一段历史（同一清理事件与边界快照），不重复报告'.format(
                slot['key'], e['branch'], e['report_id'])
    return None


def add_revision(e, rec):
    e['rev'] += 1
    rec.update(rev=e['rev'], at=entry.now())
    e['revisions'].append(rec)
    return rec


def state_of(e):
    last = e['attempts'][-1] if e['attempts'] else None
    if last and last['status'] in ('sending', 'unknown'):
        return 'unknown'
    if e['delivered_rev'] is None:
        return 'saved'
    return 'supplement_due' if e['delivered_rev'] < e['rev'] else 'delivered'


def ledger_entry(project, rid):
    e = read_ledger(project)['reports'].get(rid)
    check(e is not None, 'no_report', '台账里没有这份报告：{}（只补已保存的报告，不重新生成）'.format(rid))
    return e


def delivery(project, rid):
    """一份报告的台账记录（只读），另带 state：saved / unknown / supplement_due / delivered。"""
    e = ledger_entry(project, rid)
    return dict(e, state=state_of(e))


def observing(project):
    return entry.read_play(project).get('role') == 'observer'


def withheld(project, e):
    """全知版只在保存时的那一代全知视角下交付：切回公开、换了授权或离开观察者模式后不再发（不引用旧全知内容）。"""
    if e['audience'] != 'omniscient':
        return None
    if not observing(project):
        return '已离开观察者模式：全知版报告 {} 不交付'.format(e['report_id'])
    v = visibility.read_view(project)
    if v['mode'] != 'omniscient':
        return '已切回公开视角：全知版报告 {} 不再交付，须改出公开版'.format(e['report_id'])
    if v['generation'] != e['generation']:
        return '全知视角已换代（{} → {}）：旧代次的全知版报告不再交付'.format(e['generation'], v['generation'])
    return None


def refresh_images(project, rid):
    """补图（capture.capture / retake 之后）：把该槽位此视角下新登记、报告里还没有的图记为同一 report_id 的新版本。
    报告文件不改。返回 {status: added | same | withheld, rev, images}。"""
    led = read_ledger(project)
    e = led['reports'].get(rid)
    check(e is not None, 'no_report', '台账里没有这份报告：' + str(rid))
    why = withheld(project, e)
    if why:
        return dict(status='withheld', rev=e['rev'], images=[], reason=why)
    imgs, notes = shots_for(project, e['key'], e['audience'])
    known = set(e['images']) | {f for r in e['revisions'] if r['kind'] == 'images' for f in r['files']}
    new = [i for i in imgs if i['file'] not in known]
    if not new:
        return dict(status='same', rev=e['rev'], images=[])
    visibility.vet(project, e['audience'], dict(images=new))
    add_revision(e, dict(kind='images', images=new, files=[i['file'] for i in new], pending=notes))
    write_ledger(project, led)
    return dict(status='added', rev=e['rev'], images=new)


def attach_stop(project, rid, decision, sides):
    """停止决策晚于报告保存时：作为同一 report_id 的补记版本，不新建报告。同一决策只记一次。"""
    led = read_ledger(project)
    e = led['reports'][rid]
    if decision['event_id'] in e['stops']:
        return 'exists'
    add_revision(e, dict(kind='stop', stop=stop_section(decision, sides), event_id=decision['event_id']))
    e['stops'].append(decision['event_id'])
    write_ledger(project, led)
    return 'attached'


def payload(project, rid):
    """要交给用户的内容（只读，不重新生成）：未交付过时是已存正文加全部补记；已交付过时只是之后的补记。
    报告文件须与保存时一致（tampered 即拒绝）。"""
    e = ledger_entry(project, rid)
    for k, f in (('json', e['file']), ('md', e['md'])):
        check(Path(f).is_file() and visibility.sha(f) == e['sha'][k], 'tampered',
              '报告文件 {} 缺失或与保存时不一致：补图、补发都不改写已存报告'.format(f))
    body = json.loads(Path(e['file']).read_text('utf8'))
    full = e['delivered_rev'] is None
    revs = [r for r in e['revisions'] if full or r['rev'] > e['delivered_rev']]
    if full:
        lines, images = [Path(e['md']).read_text('utf8').rstrip('\n')], list(body.get('images') or [])
    else:
        lines = ['# 补充 · 第 {} 游戏回合第 {} 个玩家回合（报告 {}）'.format(e['game_turn'], e['player_turn'], rid)]
        images = []
    stop = body.get('stop')
    for r in revs:
        if r['kind'] == 'images':
            images += r['images']
            lines += ['', '## 补图（第 {} 版）'.format(r['rev'])]
            for i in r['images']:
                lines += ['', '![{}]({})'.format(i.get('view') or i['event'], i['file'])]
            for p in r['pending']:
                lines += ['', '（仍待补图：{}）'.format(p)]
        elif r['kind'] == 'stop':
            stop = r['stop']
            lines += stop_lines(r['stop'], '## 提前停止（补记）')
    out = dict(report_id=rid, key=e['key'], audience=e['audience'], report_kind=e['kind'],
               kind='report' if full else 'supplement', rev=e['rev'], from_rev=None if full else e['delivered_rev'],
               text='\n'.join(lines) + '\n', images=images, stop=stop,
               note='观察者报告，只给用户，不得交给任何一方会话')
    if not observing(project):
        return vet_saved(project, e['audience'], out)
    return visibility.vet(project, e['audience'], out)


def vet_saved(project, audience, body):
    """离开观察者模式后补交前的核查（visibility.vet 只在观察者模式下可用）：只许公开版，正文不得含仅一方可见的资料或
    引用全知目录，图片只能是已登记的公开图。正文在保存时已过 vet，文件指纹在 payload 里核过。"""
    check(audience == 'public', 'leak', '离开观察者模式后只能补交公开版报告')
    omni = str(visibility.base(project) / 'omniscient')
    for x in visibility.walk(body):
        check(not (isinstance(x, dict) and x.get('visible_to') not in (None, 'public')), 'leak',
              '公开报告含仅一方可见的资料')
        check(not (isinstance(x, str) and omni in x), 'leak', '公开报告引用了全知目录')
    known = {i['file']: i for i in visibility.image_index(project, 'public')['images']}
    for img in body.get('images') or []:
        got = known.get(img.get('file'))
        check(got is not None and img.get('sha256') in (None, got['sha256']), 'leak',
              '图片不是已登记的公开图：{}'.format(img.get('file')))
    return body


def receipt_ok(r, rid, aid):
    return isinstance(r, dict) and r.get('status') == 'delivered' and r.get('report_id') == rid and \
        r.get('attempt_id') == aid


def close(project, rid, aid, status, receipt=None, reason=None, via='send'):
    led = read_ledger(project)
    e = led['reports'][rid]
    att = next(a for a in e['attempts'] if a['attempt_id'] == aid)
    att.update(status=status, receipt=receipt, reason=reason, via=via, closed_at=entry.now())
    if status == 'delivered':
        e['delivered_rev'] = max(att['rev'], e['delivered_rev'] if e['delivered_rev'] is not None else -1)
        e['delivered_at'] = att['closed_at']
        e['status'] = 'delivered'
    write_ledger(project, led)
    done = dict(delivered='delivered' if att['kind'] == 'report' else 'supplemented')
    return dict(status=done.get(status, status), report_id=rid, attempt_id=aid, kind=att['kind'], rev=att['rev'],
                receipt=receipt, reason=reason)


def settle_last(project, rid, lookup):
    """上一次交付尝试没有结论（发出后掉线、回执不符）时先查原记录。返回 (查明已交付?, 阻止重发的结果或 None)。"""
    e = ledger_entry(project, rid)
    last = e['attempts'][-1] if e['attempts'] else None
    if not last or last['status'] not in ('sending', 'unknown'):
        return False, None
    q = dict(report_id=rid, attempt_id=last['attempt_id'], kind=last['kind'], rev=last['rev'], at=last['at'])
    r, err = None, None
    if lookup is not None:
        try:
            r = lookup(q)
        except Exception as x:
            err = '{}: {}'.format(type(x).__name__, x)
    if receipt_ok(r, rid, last['attempt_id']):
        close(project, rid, last['attempt_id'], 'delivered', receipt=r, via='lookup')
        return True, None
    if isinstance(r, dict) and r.get('status') == 'not_delivered':
        close(project, rid, last['attempt_id'], 'failed', receipt=r, reason='查原记录：未交付', via='lookup')
        return False, None
    why = '上一次交付（{}）状态不明，{}：不重发，免得用户收到两份'.format(
        last['attempt_id'], '没有可查的原记录' if lookup is None else ('查询出错：' + err if err else '原记录查不清'))
    close(project, rid, last['attempt_id'], 'unknown', receipt=r, reason=why, via='lookup')
    return False, dict(status='unknown', report_id=rid, attempt_id=last['attempt_id'], kind=last['kind'],
                       rev=last['rev'], receipt=r, reason=why)


def deliver(project, rid, send, lookup=None, after_observer=False):
    """把一份已保存的报告交给用户（或补发它之后的补图、停止补记），用同一个 report_id，不重新生成、不重复计数。

    send(payload) 由宿主给出（ 在主对话里展示 / 通知用户），payload 见 payload() 另带 attempt_id；
      返回 {status:'delivered', report_id, attempt_id, receipt_id?} 才算已交付；{status:'failed', reason} 为确定未送达；
      抛错或回执对不上记为状态不明。发送前先把尝试记为 sending（落盘），掉线后能知道“发过、结果不明”。
    lookup(query) 查原记录（query={report_id, attempt_id, kind, rev, at}）：返回同形回执即已交付，
      {status:'not_delivered'} 即可重发，其他（含 None、抛错）仍为不明——不明时不重发。
    after_observer=True：宿主在离开观察者模式（转对弈者、主导者）后补交当时已保存、还没交出去的公开版报告。只把存好的
      正文交给用户，不出新报告、不补新图；全知版一律 withheld。缺省 False：非观察者模式照旧拒绝（not_observer）。
      send 须直接展示给用户，不得写进任何棋手会话的上下文。
    返回 {status: delivered | supplemented | confirmed | already_delivered | unknown | failed | withheld, report_id, ...}。"""
    saved_only = after_observer and entry.current(project).get('role') != 'observer'
    if not saved_only:
        play = entry.read_play(project)
        check(play.get('role') == 'observer', 'not_observer', '本局不是观察者模式，不出观察者报告；已保存的公开版可由宿主以 '
                                                              'after_observer=True 补交')
        entry.permit(project, 'report')
    check(callable(send), 'bad_send', 'send 须可调用')
    if saved_only:
        why = withheld(project, ledger_entry(project, rid))
        if why:
            return dict(status='withheld', report_id=rid, rev=ledger_entry(project, rid)['rev'], reason=why)
    confirmed, blocked = settle_last(project, rid, lookup)
    if blocked:
        return blocked
    if not saved_only:
        refresh_images(project, rid)
    e = ledger_entry(project, rid)
    if e['delivered_rev'] is not None and e['delivered_rev'] >= e['rev']:
        return dict(status='confirmed' if confirmed else 'already_delivered', report_id=rid, rev=e['rev'],
                    kind=None, attempt_id=e['attempts'][-1]['attempt_id'] if e['attempts'] else None)
    why = withheld(project, e)
    if why:
        return dict(status='withheld', report_id=rid, rev=e['rev'], reason=why)
    p = payload(project, rid)
    aid = '{}-A{}'.format(rid, len(e['attempts']) + 1)
    led = read_ledger(project)
    led['reports'][rid]['attempts'].append(dict(attempt_id=aid, at=entry.now(), kind=p['kind'], rev=p['rev'],
                                                from_rev=p['from_rev'], status='sending'))
    write_ledger(project, led)
    try:
        r = send(dict(p, attempt_id=aid))
    except Exception as x:
        return close(project, rid, aid, 'unknown', reason='发送时出错，是否送达不明：{}: {}'.format(type(x).__name__, x))
    if receipt_ok(r, rid, aid):
        return close(project, rid, aid, 'delivered', receipt=r)
    if isinstance(r, dict) and r.get('status') == 'failed':
        return close(project, rid, aid, 'failed', receipt=r, reason=r.get('reason') or '发送方报告未送达')
    return close(project, rid, aid, 'unknown', receipt=r, reason='回执缺失或与本次交付对不上：不能证明已交付')


def undelivered(project, branch=None):
    """需要补发的报告（先把新登记的图记为补图版本）：从未交付、交付状态不明、已交付但有新补记。
    按分支、回合、玩家回合排序；被视角隔离挡住的全知版另带 withheld 原因。离开观察者模式后只读台账，不再补图。"""
    out, live = [], observing(project)
    for rid in sorted(read_ledger(project)['reports']):
        if live:
            refresh_images(project, rid)
        e = ledger_entry(project, rid)
        if branch is not None and e['branch'] != branch:
            continue
        st = state_of(e)
        if st != 'delivered':
            out.append(dict(report_id=rid, key=e['key'], audience=e['audience'], kind=e['kind'], branch=e['branch'],
                            game_turn=e['game_turn'], player_turn=e['player_turn'], state=st, rev=e['rev'],
                            delivered_rev=e['delivered_rev'], withheld=withheld(project, e)))
    return sorted(out, key=lambda x: (x['branch'], x['game_turn'], x['player_turn'], x['kind'], x['audience']))


def redeliver(project, send, lookup=None, branch=None, after_observer=False):
    """掉线 / 恢复后补发：只对 undelivered 列出的报告调用 deliver，已交付的一份不碰。返回各份的结果。
    after_observer=True：离开观察者模式后补交已保存的公开版（见 deliver），全知版列为 withheld、不发。"""
    return [deliver(project, x['report_id'], send, lookup, after_observer) for x in undelivered(project, branch)]


def counts(project):
    """计数各自分开（都不用来推导真实 SoP）：turn_reports 为 play.reports 条数（每个已报的玩家回合一条，
    供旧 until.reports）；slots 为已取证槽位；reports 为台账份数（含两种视角与停止报告）；delivered 为已交付份数。"""
    play = entry.read_play(project)
    led = read_ledger(project)['reports'].values()
    return dict(turn_reports=len(play.get('reports') or []), slots=len(slots(project)), reports=len(led),
                stop_reports=len([e for e in led if e['kind'] == 'stop']),
                delivered=len([e for e in led if e['delivered_rev'] is not None]))


def within(slot, events, changes):
    """只留槽位事件范围内的事件，和依据都在其中的变化；返回 (events, changes, 剔除的事件 id)。"""
    rng = slot['events']
    ok = lambda e: is_int(e.get('seq')) and e['seq'] <= rng['through'] and (rng['after'] is None or e['seq'] > rng['after'])
    ev = [e for e in events or () if isinstance(e, dict) and ok(e)]
    out = sorted({e.get('id') for e in events or () if isinstance(e, dict) and not ok(e)} - {None})
    ch = [c for c in changes or () if not (isinstance(c, dict) and set(c.get('evidence') or ()) & set(out))]
    return ev, ch, out


def stop_slot(project, play, sess, rows, point, decision):
    """玩家回合中途（或没有可并入的玩家回合时的公共阶段）停下：建一个停止槽位，存在 slots.json 的 stops 下，
    不进 due、不算已完成的玩家回合。同一分支同一事件序号只建一个。"""
    clock, branch, seq = point['clock'], point['branch'], point['event_seq']
    ends = boundaries(rows)['report']
    row = next((r for r in rows if int(r['sop']) == clock['sop']), None)
    check(row is not None, 'bad_point', '读点节点 {} 不在本局时序表里'.format(clock['sop']))
    before = len([n for n in ends if n < clock['sop']])
    if row['turn_owner'] in ('first', 'second') and before < len(ends):
        half = before + 1
        side = owner_of(rows, ends[before], clock.get('first'), play['sides'])
        check(side is not None, 'first_unknown', '先手未定，无法确定停下时这个玩家回合的实际方')
    else:
        half, side = before, 'public'
    key = slot_key(play['game_id'], branch, clock['turn'], half) + '.stop{}'.format(seq)
    data = read_slots(project)
    stops = data.setdefault('stops', {})
    old = stops.get(key)
    if old:
        check(old['snapshot'] == point['snapshot'], 'boundary_conflict',
              '{} 已按盘面 {} 取证，不以另一份证据覆盖'.format(key, old['snapshot']))
        return old
    s = dict(key=key, game_id=play['game_id'], branch=branch, game_turn=clock['turn'], player_turn=half,
             node=clock['sop'], side=side, first=clock.get('first'),
             clock=dict(turn=clock['turn'], sop=clock['sop'], first=clock.get('first')), snapshot=point['snapshot'],
             seal=point['seal'], event_id=decision['event_id'], event_seq=seq,
             events=event_range(data, sess, rows, branch, dict(turn=clock['turn'], sop=clock['sop'], seq=seq), half,
                                common_board.baseline(project, branch)),
             partial=True, recorded_at=entry.now())
    stops[key] = s
    write_slots(project, data)
    return s


def preceding(project, rows, point):
    """公共阶段停下时，紧挨着的上一个玩家回合槽位（没有取证则为 None）。"""
    clock = point['clock']
    ends = boundaries(rows)['report']
    before = len([n for n in ends if n < clock['sop']])
    want = (clock['turn'], before) if before else (clock['turn'] - 1, len(ends))
    return next((s for s in slots(project, point['branch']) if (s['game_turn'], s['player_turn']) == want
                 and s['event_seq'] <= point['event_seq']), None)


def final_report(project, decision, point, events=(), changes=(), event=None, plans=None, analysis=None,
                 audience=None, rows=None):
    """停止报告（ 的 halt 决策）：与当回合短报合成一份，不各发一份。

    decision：termination.before_dispatch / after_event 的返回，须 outcome≠continue、halt=True（drain 期间不报），带 event_id；
    point：停下时的已确认读点（同 record_boundary）；event：触发停止的已确认事件，若是核验过的清理事件，先建槽位；
    events / changes / plans / analysis / audience 同 compose（范围外的事件和依据在其中的变化被剔除，列在 dropped）。
    并入规则：
      - 读点恰是某个清理边界（同一分支、同一事件序号的槽位）→ 并入该玩家回合的报告（how=boundary）；
      - 停在回合之间的公共阶段，上一个玩家回合已取证 → 并入那份（how=after_turn）；
      - 停在玩家回合中途，或前面没有可并入的槽位 → 建停止槽位，出一份中途报告（how=mid_turn）；
    目标报告未保存时出带停止栏的报告（published）；已保存（含已交付）时把停止作为同一 report_id 的补记（attached），
    同一槽位其他视角已保存的报告也一并补记；同一决策重复回调返回 exists。
    返回 {status: published | attached | exists, how, key, report_id, actions, dropped, report?}。"""
    play = entry.permit(project, 'report')
    check(play.get('role') == 'observer', 'not_observer', '本局不是观察者模式，没有观察者报告')
    check(isinstance(decision, dict) and decision.get('outcome') in OUTCOMES and decision['outcome'] != 'continue',
          'bad_stop', '只有停止决策（outcome 为 ' + '、'.join(OUTCOMES[1:]) + '）才出停止报告')
    check(decision.get('halt', True) is True, 'not_halted', '停止决策还在核清在途效果（drain）：halt=True 后再报')
    check(isinstance(decision.get('event_id'), str) and decision['event_id'], 'bad_stop', '停止决策须带 event_id')
    _, sess, rows = context(project, rows)
    check_point(play, point)
    stop_section(decision, play['sides'])            # 先核停止栏，不合格不留任何记录
    if isinstance(event, dict) and classify(event, rows) is None:
        record_boundary(project, point, event, rows)
    audience = audience or visibility.view(project)['mode']
    same = lambda s: s['branch'] == point['branch'] and s['event_seq'] == point['event_seq']
    early = next((s for s in (read_slots(project).get('stops') or {}).values() if same(s)), None)
    here = next((s for s in slots(project, point['branch']) if same(s)), None)
    row = next((r for r in rows if int(r['sop']) == point['clock']['sop']), None)
    if early:                                        # 同一时点已出过停止报告：后到的清理槽位并入它
        slot, how = early, 'mid_turn'
    elif here:
        slot, how = here, 'boundary'
    elif row is not None and row['turn_owner'] not in ('first', 'second') and preceding(project, rows, point):
        slot, how = preceding(project, rows, point), 'after_turn'
    else:
        slot, how = stop_slot(project, play, sess, rows, point, decision), 'mid_turn'
    rid = report_id(slot['key'], audience)
    ev, ch, dropped = within(slot, events, changes)
    out = dict(how=how, key=slot['key'], report_id=rid, actions=[], dropped=dropped, event_id=decision['event_id'])
    if rid not in read_ledger(project)['reports']:
        out['report'] = publish(project, slot['key'], ev, ch, None, plans, analysis, decision, audience)
        out['actions'].append(dict(report_id=rid, action='published'))
    for e in sorted(read_ledger(project)['reports'].values(), key=lambda x: x['report_id']):
        if e['key'] == slot['key'] and not (e['report_id'] == rid and 'report' in out):
            out['actions'].append(dict(report_id=e['report_id'], action=attach_stop(project, e['report_id'], decision,
                                                                                    play['sides'])))
    acts = {a['action'] for a in out['actions']}
    out['status'] = 'published' if 'published' in acts else 'attached' if 'attached' in acts else 'exists'
    return out
