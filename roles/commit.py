"""串行提交：每局每分支只允许一个在途的正式效果，正式执行与推进都经这一个入口。

提交账由宿主持有，存在 <对局>/roles/commit/<branch>.json（不并入 session.json、play.json 或模型答复）。
每笔提交登记：请求号（席位/指令 ID）、效果指纹、公共入口键、调用方、起点（盘面、时点、event_seq）、
指令原文、执行状态、回执与登入共同盘面的事件序号。

规则：
  - 先查账：同一请求号、同一效果直接返回原结果，不再执行；同一请求号换了参数拒绝（id_conflict）。
    公共事务（推进、天气、先手等）按 common_board.authorize 给出的公共入口键去重：双方调度器各发一次
    同一推进，只有先到的一次执行，后到的拿到原回执；同键而效果不同拒绝（key_conflict）。
  - 账上有在途（inflight）或回执不明（unclear）的提交时，不受理任何新提交，也不重发原提交，
    只允许 recover() 恢复与 status() 核验。引擎失败（retry，写入入口认定批次未被否定）只允许原请求原样重做。
  - 受理前重验：调用方权限与代次（权限 guard；磁盘上没有 roles/access.py 时用本地替身，需核对）、
    共同盘面须可推进且就是调用方的读点、行动权（common_board.authorize）。权限按 guard_action 分两种：
    由本机执行器执行的 EXECUTE 与 ADVANCE 按 submit_execute（正式入口，席位实权须为 execute）；
    玩家动手后报回的（by=player）按 submit（只登记回执）。
  - 外部方（单席配置下没有席位、由用户代表的一方）的待决：本席落实的 resume 须对上用户经答复入口交来的票据
    （external_ticket，读本席的 player_io 票据账）；事件与提交账记 decided_by（决定者是外部方、来源是该票据、
    executor 是本席）。找不到票据拒绝（external_unvouched），本席不能替外部方决定。
  - 认领在途位置与核对共同盘面末尾在同一把锁里完成：同一起点两个并发写入最多一个生效。
  - 执行结果：confirmed 登入共同盘面（append_event，关联执行账位置和批次目录）；rejected 记终态、释放位置；
    busy（写入入口自己的单写锁占用，未执行）释放位置；执行器异常、核验不通过或缺字段一律按 unclear 阻断。
  - “恢复原方”的 held（敌方临时待决时原行动方的续接位置）存进提交账，重启后 current_right 仍能标出，
    直到原方的下一笔提交确认或时点离开该节点。

执行、核验、恢复都由调用方注入（gate_hooks 把 vassal/gate.py 的 Gate 接成这三样；seat_handler 把本入口接成
Runtime 的 EXECUTE / ADVANCE 处理器）。按视角同步在 roles/sync.py。

冻结与恢复点（，见文件末段）：
  - freeze(project, transition_id)： 迁移的 requested → frozen。冻结记在提交账里（与认领在途位置同一把锁、同一文件，
    进程重启后仍在）；冻结期间 submit_once 拒收新提交（frozen），只允许 recover 与 status / recovery_point 核验；
    同一 transition_id 重复冻结幂等，别的 transition_id 拒绝（frozen_by_other）。可顺带核清在途提交（recover_fn）。
  - thaw / unfreeze：解冻，并把当时的代次记为围栏（fence）：代次更旧的调用方（换角色、换边前的旧进程）
    即使门禁被替换成宽松的，也不能在新读点上落子（stale_epoch）。
  - inflight(project)：未了结的提交（在途、待重做、回执不明的冻结批次），给  termination 的 evidence.inflight。
  - recovery_point(project)：当前可恢复点（共同盘面末尾的已核实点、存档引用、盘面状态、在途清单、冻结记录）。
  历史读点、已确认事件、清理边界在 common_board（point_at / confirmed_events / boundaries）。Python 3.6+。
"""
import hashlib
import json
import os
from pathlib import Path

from roles import common_board
from roles.state import RoleError

SCHEMA = 'ocs.commit/1'
OPEN = ('inflight', 'retry', 'unclear')       # 占着在途位置
FINAL = ('confirmed', 'rejected')             # 终态：重试返回原结果
RECEIPT_STATUS = ('confirmed', 'rejected', 'retry', 'unclear', 'busy')
RETRY_LIMIT = 2                               # 与调度器一致：同一批次重试两次仍未完成即按不明处理
KINDS = ('EXECUTE', 'ADVANCE')
CALLER_KINDS = ('main', 'coordinator', 'seat', 'child')
# 效果指纹只取会改变盘面的字段；各席位各自的附带资料（指令号、读点、lapsed、reason、by）不计
EFFECT_KEYS = ('kind', 'mode', 'to', 'batch', 'weather', 'weather_choice', 'initiative')


def now():
    return common_board.now()


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
                          .encode('utf8')).hexdigest()


# 提交账 -----------------------------------------------------------------
def ledger_file(project, branch='main'):
    return Path(project).resolve() / 'roles' / 'commit' / (branch + '.json')


def fresh(project, branch):
    return dict(schema=SCHEMA, game_id=Path(project).resolve().name, branch=branch, revision=None,
                commits=[], right=None)


def read_ledger(project, branch='main'):
    f = ledger_file(project, branch)
    return json.loads(f.read_text('utf8')) if f.is_file() else fresh(project, branch)


def _mutate(project, branch, fn):
    """持锁读改写提交账。fn(led) 就地修改并返回结果；返回 (结果, 是否写入)。fn 抛错时不写。"""
    f = ledger_file(project, branch)
    with common_board._Lock(f):
        led = json.loads(f.read_text('utf8')) if f.is_file() else fresh(project, branch)
        before = json.dumps(led, sort_keys=True)
        out = fn(led)
        if json.dumps(led, sort_keys=True) != before:
            led['revision'] = 0 if led.get('revision') is None else led['revision'] + 1
            led['updated'] = now()
            tmp = f.with_name(f.name + '.tmp')
            tmp.write_text(json.dumps(led, ensure_ascii=False, indent=1), 'utf8')
            os.replace(str(tmp), str(f))
    return out


def _get(led, cid):
    return next((c for c in led['commits'] if c['commit_id'] == cid), None)


def open_commit(led):
    return next((c for c in reversed(led['commits']) if c['status'] in OPEN), None)


def _latest(led, field, value):
    """按请求号或公共入口键找最近一笔仍算数的提交（busy 已释放，不算）。"""
    if value is None:
        return None
    return next((c for c in reversed(led['commits']) if c.get(field) == value and c['status'] != 'busy'), None)


def _history(c, status, why=None):
    c['status'] = status
    c['updated'] = now()
    c.setdefault('history', []).append(dict(at=c['updated'], status=status, why=why))


def status(project, branch='main'):
    """只读核验：在途或不明的提交、是否阻断新提交、保存的 held。回执不明期间这是允许做的事之一。"""
    led = read_ledger(project, branch)
    op = open_commit(led)
    fz = led.get('freeze')
    code = None if op is None else ('unclear_receipt' if op['status'] == 'unclear' else 'inflight')
    return dict(blocked=op is not None or fz is not None, code=code or ('frozen' if fz else None),
                open=op, commits=len(led['commits']), right=led.get('right'), revision=led.get('revision'),
                frozen=fz, fence=led.get('fence'))


# 指令 -------------------------------------------------------------------
def effect_of(ins):
    e = {k: ins[k] for k in EFFECT_KEYS if k in ins}
    if isinstance(ins.get('answer'), dict):
        e['answer'] = {k: ins['answer'].get(k) for k in ('pending', 'decision')}
    return e


def request_id(caller, ins):
    """请求号：调用方给的 request_id，否则“席位/指令 ID”（两个席位的调度器各自编号，可能重号）。"""
    if ins.get('request_id'):
        return str(ins['request_id'])
    seat = ins.get('seat') or (caller or {}).get('side')
    if not seat or not ins.get('id'):
        raise RoleError('指令须带 id，并能确定来自哪个席位（instruction.seat 或 caller.side）', 'bad_instruction')
    return '{}/{}'.format(seat, ins['id'])


def last_number(project, side, branch='main'):
    """side 席位在提交账里用过的最大指令序号（指令号形如 57-ADVANCE，取前面的数）；没有返回 0。
    该席退出代管后重建调度库时，新库的指令号须从它之后编起，否则请求号“席位/指令 ID”与旧提交相撞（id_conflict）。"""
    top = 0
    for c in read_ledger(project, branch)['commits']:
        head = str((c.get('instruction') or {}).get('id') or '').split('-')[0]
        if c.get('seat') == side and head.isdigit():
            top = max(top, int(head))
    return top



def r0_guard():
    """磁盘上已有 roles/access.py 的 guard 就用它；没有返回 None。"""
    try:
        from roles import access
    except ImportError:
        return None
    return getattr(access, 'guard', None)


def stub_guard(project, caller, action, point):
    """本地替身（ roles/access.py 的 guard）。只核对报文形状、对局与分支、席位、代次。"""
    project = Path(project).resolve()
    if not isinstance(caller, dict):
        raise RoleError('caller 须为字典（game_id、branch、session_id、epoch、kind、side）', 'guard_refused')
    if caller.get('kind') not in CALLER_KINDS or not caller.get('session_id'):
        raise RoleError('caller 的 kind 或 session_id 无效', 'guard_refused')
    if caller.get('game_id') not in (None, project.name):
        raise RoleError('caller 不属于本局', 'guard_refused')
    if point and caller.get('branch') not in (None, point.get('branch')):
        raise RoleError('caller 不属于本分支', 'guard_refused')
    if caller.get('epoch') is not None:
        try:
            from roles.state import read_state
            cur = read_state(project).get('epoch')
        except RoleError:
            cur = None
        if cur is not None and caller['epoch'] != cur:
            raise RoleError('caller 的代次 {} 已不是当前代次 {}'.format(caller['epoch'], cur), 'stale_epoch')
    return True


class Action(str):
    """带着指令原文的入口动作名，其余与普通字符串相同。单次授权的执行窗口要核对落子的是不是获批的那一批（access.guard）。"""
    instruction = None


def guard_action(ins):
    """submit_once 按哪个入口核权限（roles.json 的 entries / formal）：
    行动（EXECUTE）和推进（ADVANCE）由本机执行器执行（by 不是 player）→ 'submit_execute'（正式入口，要求席位实权 execute）；
    玩家自己动手后报回、只登记回执的（by=player）→ 'submit'。返回值另带 instruction（见 Action）。"""
    ins = ins or {}
    out = Action('submit_execute' if ins.get('kind') in KINDS and ins.get('by') != 'player' else 'submit')
    out.instruction = ins
    return out


def check_guard(project, caller, action, point, guard=None):
    fn = guard or r0_guard() or stub_guard
    try:
        got = fn(project, caller, action, point)
    except RoleError as e:
        if e.code in ('stale_epoch', 'guard_refused'):
            raise
        raise RoleError('权限核对未通过：' + str(e), 'guard_refused', [e.code])
    if got is False or isinstance(got, dict) and (got.get('ok') is False or got.get('allowed') is False):
        raise RoleError('权限核对未通过：' + str((got or {}).get('reason') if isinstance(got, dict) else got),
                        'guard_refused')
    return got


# 行动权与 held ------------------------------------------------------------
def _fold_right(led, right):
    """把这次算出的行动权并进提交账：新的 held 存下；时点离开 held 所在节点时作废。"""
    prev = led.get('right')
    if right.get('held'):
        if not prev or prev.get('held') != right['held']:
            led['right'] = dict(to=right['to'], held=right['held'], at=now())
        return
    if prev:
        at = ((prev.get('held') or {}).get('resume') or {}).get('clock')
        if not common_board.same_moment(at, right.get('clock')):
            led['right'] = None


def current_right(project, branch='main', rows=None):
    """common_board.action_right，previous 取提交账里保存的 held（重启后仍能标出恢复原方），并保存新的 held。"""
    project = Path(project).resolve()
    led = read_ledger(project, branch)
    right = common_board.action_right(project, branch, previous=led.get('right'), rows=rows)
    if right.get('clock') is not None:
        _mutate(project, branch, lambda l: _fold_right(l, right))
    fz = led.get('freeze')
    if fz:
        right = dict(right, to='user', frozen=True, code='transition_frozen', public=None, transition=fz,
                     waiting={s: 'sleep' for s in right.get('waiting') or {}},
                     reason='迁移 {} 冻结中：只允许恢复与核验'.format(fz['transition_id']))
    return right


# 受理 ------------------------------------------------------------------
def _refuse(code, text, problems=None):
    raise RoleError(text, code, problems)


def _same_point(given, pt):
    if not isinstance(given, dict) or not given.get('snapshot') or not isinstance(given.get('clock'), dict) \
            or not isinstance(given.get('event_seq'), int):
        _refuse('bad_point', 'point 须带 snapshot、clock 和 event_seq（取自 common_board.current_point）')
    bad = []
    if given['snapshot'] != pt['snapshot']:
        bad.append('盘面指纹')
    if not common_board.same_clock(given['clock'], pt['clock']):
        bad.append('时点')
    if given['event_seq'] != pt['event_seq']:
        bad.append('事件序号')
    if given.get('seal') and pt.get('seal') and given['seal'] != pt['seal']:
        bad.append('启动封存')
    for k in ('game_id', 'branch'):
        if given.get(k) not in (None, pt.get(k)):
            bad.append(k)
    return bad


def _actor(caller, ins, right):
    """(按谁的行动权核对, 操作种类)。推进与公共事务一律按 public 核对。"""
    if ins['kind'] == 'ADVANCE':
        return 'public', common_board.ADVANCE
    if ins.get('weather') or ins.get('public'):
        return 'public', ins.get('affair') or right.get('segment')
    side = ins.get('side') or ins.get('seat') or caller.get('side')
    if caller.get('side') and side != caller['side']:
        _refuse('not_your_seat', '{} 的会话不能替 {} 提交'.format(caller['side'], side))
    if not side:
        _refuse('bad_instruction', '一方的行动须写明 side')
    if ins.get('mode') == 'resume':
        who = right.get('pending_actor')
        src = (ins.get('answer') or {}).get('source')
        if who and src in (who, 'opponent'):         # 有权方的答复，由本席落实
            return who, ins.get('affair') or 'choice'
    return side, ins.get('affair') or 'action'


def answer_tickets(project, side, branch='main'):
    """本机席位 side 的答复票据账（ host_adapter/player_io.Receipts：<运行库>.player_io.json，只读）。没有返回 {}。"""
    ws, _ = common_board.modules()
    run = ws.layout(project, ws.load(project), side, branch)['run']
    f = Path(str(run) + '.player_io.json')
    if not f.is_file():
        return {}
    try:
        return json.loads(f.read_text('utf8')).get('tickets') or {}
    except ValueError:
        return {}


def external_ticket(project, branch, caller, ins, right, led, rid):
    """外部方（right['external']）的决定由本席落实时，找出用户经答复入口交来这项决定的票据。

    只认本席票据账里已办结（done）的答复：来源 kind=user、side=该外部方，问题的 actor 是该方，选项与指令里的
    decision 相同（问题的 choice、时点给了就须对上），且没有被另一笔提交用过。找到返回 decided_by
    （side、kind=user、via、ticket、question、decision、executor、source）；找不到抛 external_unvouched
    （本席不能替外部方决定），票据已被别的提交用过抛 ticket_used。"""
    ans = ins.get('answer') if isinstance(ins.get('answer'), dict) else {}
    who = right.get('pending_actor') or right.get('to')
    seat = ins.get('seat') or caller.get('side')
    pend = ans.get('pending') if isinstance(ans.get('pending'), dict) else {}
    used = {(c.get('decided_by') or {}).get('ticket'): c['request_id'] for c in led['commits']
            if c.get('decided_by') and c['status'] not in ('busy', 'rejected')}
    found = None
    for key, row in (answer_tickets(project, seat, branch) or {}).items():
        t, src = row.get('ticket') or {}, row.get('src') or {}
        if row.get('kind') != 'answer' or row.get('status') != 'done' or src.get('kind') != 'user' \
                or src.get('side') != who or t.get('actor') != who or 'decision' not in ans \
                or row.get('decision') != ans['decision'] or src.get('game_id') not in (None, Path(project).name):
            continue
        if pend.get('choice') is not None and t.get('choice') not in (None, pend['choice']):
            continue
        if isinstance(t.get('clock'), dict) and not common_board.same_moment(t['clock'], right.get('clock')):
            continue
        if used.get(key) not in (None, rid):
            if found is None:
                found = 'used'
            continue
        found = (key, row)
    if found == 'used':
        _refuse('ticket_used', '用户对 {} 这项决定的答复已由另一笔提交落实过，不再落实第二次'.format(who), [who])
    if found is None:
        _refuse('external_unvouched', '{} 由用户 / 外部对手持有：本席的答复票据账里没有用户交来的这项决定'
                '（{}），本席不能替 {} 决定'.format(who, ans.get('decision'), who), [who])
    key, row = found
    src = row['src']
    return dict(side=who, kind='user', via='player_io.reply', ticket=key, question=row.get('instruction'),
                decision=row.get('decision'), executor=seat,
                source={k: src.get(k) for k in ('kind', 'side', 'session_id', 'epoch')})


def _early_key(project, branch, ins, point, rows=None):
    """公共事务在核对现盘面之前就能定下的入口键（与 authorize 给出的相同）：按指令读点的回合节点和事务名。"""
    clock = ins.get('clock') or (point or {}).get('clock')
    if not isinstance(clock, dict):
        return None
    if ins['kind'] == 'ADVANCE':
        affair = common_board.ADVANCE
    elif ins.get('weather') or ins.get('public'):
        affair = ins.get('affair')
        if not affair:
            if rows is None:
                ws, _ = common_board.modules()
                rows = ws.sop_rows(ws.load(project), project)
            row = common_board.sop_row(rows, clock)
            affair = row.get('segment') if row else None
        if not affair:
            return None
    else:
        return None
    return common_board.public_key(dict(game_id=Path(project).name, branch=branch, clock=clock), affair)


def _result(c, executed, duplicate=None):
    out = dict(commit_id=c['commit_id'], status=c['status'], executed=executed, duplicate=duplicate,
               request_id=c['request_id'], key=c.get('key'), receipt=c.get('receipt'),
               event_seq=c.get('event_seq'), why=c.get('why'), point=c.get('after'))
    return out


def _known(c, effect, by):
    """账上已有这笔请求或这个公共入口：同效果返回原结果；在途/不明不重发；效果不同拒绝。"""
    if c['effect'] != effect:
        if by == 'request':
            _refuse('id_conflict', '请求 {} 已用另一组参数提交过（{}），同 ID 不同参数不受理'.format(
                c['request_id'], c['commit_id']))
        _refuse('key_conflict', '公共事务 {} 已以另一组参数提交过（{}）'.format(c['key'], c['commit_id']))
    if c['status'] in FINAL:
        return _result(c, False, by)
    if c['status'] == 'unclear':
        _refuse('unclear_receipt', '提交 {} 的回执不明，不重发；先 recover 核清'.format(c['commit_id']),
                [c['commit_id']])
    if c['status'] == 'inflight':
        _refuse('inflight', '提交 {} 正在执行（或上次进程中断）；确认已退出后用 recover(exited=True)'.format(
            c['commit_id']), [c['commit_id']])
    return None   # retry：原请求原样重做


def submit_once(project, caller, point, instruction, execute, verify=None, guard=None, rows=None):
    """唯一的正式提交入口（CONTRACT：submit_once(caller, point, instruction)，另加本局目录与注入的执行器）。

    caller：CONTRACT 的调用方（game_id、branch、session_id、epoch、kind、side）。
    point：调用方的读点（common_board.current_point 的 point），须与共同盘面现值一致。
    instruction：调度器发出的 EXECUTE 或 ADVANCE 原文（id、kind、mode、batch / to …），另可带
      seat（来自哪个席位）、side（一方行动的行动方）、request_id、affair（行动种类）、public（公共事务）、visible_to、
      views（{阵营: {facts, events, invalidate, items}} 各方各自可见的变化，由 roles/sync.py 按视角分发）。
    execute(instruction) -> 回执（vassal/gate.py 的回执格式，status 取 confirmed、rejected、retry、unclear、busy）。
    verify(instruction, receipt, start_snapshot) -> 核验后的回执（可省；省略时只做本地形状核对）。
    guard：权限核对（可省：用  的 guard，没有就用本地替身）。rows：时序表（可省：取会话绑定的）。

    返回 dict(commit_id, status, executed, duplicate, request_id, key, receipt, event_seq, why, point, right)；
    executed 为 True 表示本次调用实际调用了执行器（结果见 status）；duplicate 为 'request' / 'public' 表示返回的是原结果。
    不受理时抛 RoleError（code 见模块说明与 _refuse 调用处）。"""
    project = Path(project).resolve()
    caller = dict(caller or {})
    ins = dict(instruction or {})
    if ins.get('kind') not in KINDS:
        _refuse('bad_instruction', '只受理 EXECUTE 和 ADVANCE（恢复用 recover）')
    if not callable(execute):
        _refuse('bad_instruction', '须注入执行器 execute(instruction)')
    branch = (point or {}).get('branch') or caller.get('branch') or 'main'
    rid = request_id(caller, ins)
    effect = digest(effect_of(ins))

    # 1. 权限与代次；查账：重试拿原结果，同 ID 异参数拒绝，回执不明时不重发
    check_guard(project, caller, guard_action(ins), point, guard)
    led = read_ledger(project, branch)
    _fenced(led, caller)
    old = _latest(led, 'request_id', rid)
    if old is not None:
        got = _known(old, effect, 'request')
        if got is not None:
            return dict(got, right=None)
    early = _early_key(project, branch, ins, point, rows)
    if early is not None:                  # 公共事务已由另一席提交过：不看现盘面，直接给原结果
        same = _latest(led, 'key', early)
        if same is not None:
            got = _known(same, effect, 'public')
            if got is not None:
                return dict(got, right=None)
    _not_frozen(led)                       # 冻结期间：原结果照给（上面），新提交与原样重做都不受理
    op = open_commit(led)
    if op is not None and op is not old:
        _refuse('unclear_receipt' if op['status'] == 'unclear' else 'inflight',
                '提交 {} 尚未了结（{}），不受理新的提交；只允许 recover 与 status'.format(op['commit_id'], op['status']),
                [op['commit_id']])

    # 2. 读点与行动权
    right = common_board.action_right(project, branch, previous=led.get('right'), rows=rows)
    if right['status'] == 'blocked':
        _refuse('board_blocked', right['reason'], [p['text'] for p in right['problems']])
    if right['status'] == 'sync':
        _refuse('board_sync', right['reason'], [x['reason'] for x in right['sync']])
    pt = right['point']
    bad = _same_point(point, pt)
    if ins.get('snapshot') not in (None, pt['snapshot']):
        bad.append('指令读点的盘面指纹')
    if isinstance(ins.get('clock'), dict) and not common_board.same_clock(ins['clock'], pt['clock']):
        bad.append('指令读点的时点')
    if bad:
        _refuse('stale_point', '读点已不是共同盘面现值（{}不符），重新取 current_point'.format('、'.join(bad)), bad)
    actor, affair = _actor(caller, ins, right)
    decided = None
    if actor in (right.get('external') or []):       # 外部方的决定：须有用户答复的票据，本席只落子
        decided = external_ticket(project, branch, caller, ins, right, led, rid)
    key = common_board.authorize(right, actor, affair, decided_by=decided)['key']
    if key is not None and old is None:
        same = _latest(led, 'key', key)
        if same is not None:
            got = _known(same, effect, 'public')
            if got is not None:
                return dict(got, right=_brief(right))

    # 3. 认领在途位置（与核对共同盘面末尾同一把锁）
    def claim(l):
        _fold_right(l, right)
        mine = _latest(l, 'request_id', rid) or _latest(l, 'key', key)
        if mine is not None:
            by = 'request' if mine['request_id'] == rid else 'public'
            got = _known(mine, effect, by)
            if got is not None:
                return 'dup', got
        _not_frozen(l)                                # 与 freeze 同一把锁：冻结落盘后不会再认领
        _fenced(l, caller)
        if mine is not None:
            if by == 'request':                       # retry：同一请求原样重做
                mine['attempts'] = mine.get('attempts', 1) + 1
                _history(mine, 'inflight', '原样重做（第 {} 次）'.format(mine['attempts']))
                return 'run', mine['commit_id']
        op = open_commit(l)
        if op is not None:
            _refuse('unclear_receipt' if op['status'] == 'unclear' else 'inflight',
                    '提交 {} 尚未了结（{}），本次不受理'.format(op['commit_id'], op['status']), [op['commit_id']])
        idx = common_board.read_index(project, branch)
        head = idx['events'][-1]['event_seq'] if idx else None
        if head != pt['event_seq']:
            _refuse('stale_point', '共同盘面已前进到 {}，本次基于 {}'.format(head, pt['event_seq']), ['事件序号'])
        c = dict(commit_id='C{}'.format(len(l['commits']) + 1), request_id=rid, key=key, effect=effect,
                 kind=ins['kind'], affair=affair, actor=actor, seat=ins.get('seat') or caller.get('side'),
                 caller={k: caller.get(k) for k in ('session_id', 'kind', 'side', 'epoch', 'parent_id', 'task_id')},
                 base=dict(snapshot=pt['snapshot'], clock=dict(pt['clock']), event_seq=pt['event_seq'],
                           seal=pt.get('seal')),
                 instruction=ins, attempts=1, receipt=None, event_seq=None, after=None, why=None,
                 created=now(), history=[])
        if decided is not None:
            c['decided_by'] = decided
        _history(c, 'inflight')
        l['commits'].append(c)
        return 'run', c['commit_id']

    what, got = _mutate(project, branch, claim)
    if what == 'dup':
        return dict(got, right=_brief(right))
    cid = got

    # 4. 执行（不持锁）。任何异常都不知道效果是否已发生：按不明处理
    try:
        receipt = execute(ins)
    except Exception as e:      # noqa: BLE001  执行器是外部代码
        receipt = dict(status='unclear', why='执行器失败，结果未知：{}: {}'.format(type(e).__name__, e))
    out = settle(project, branch, cid, receipt, verify)
    return dict(out, executed=True, right=_brief(right))


def _brief(right):
    return {k: right.get(k) for k in ('to', 'actor', 'turn_owner', 'pending_actor', 'segment', 'held',
                                      'resumed', 'resume', 'public')}


# 结果处置 ----------------------------------------------------------------
def _checked(c, receipt, verify):
    """核验回执。返回 (回执, 不明原因或 None)。"""
    if not isinstance(receipt, dict) or receipt.get('status') not in RECEIPT_STATUS:
        return dict(status='unclear', raw=receipt), '回执没有合法的 status'
    r = dict(receipt)
    ins, base = c['instruction'], c['base']
    if verify is not None and r['status'] in ('confirmed', 'rejected'):
        try:
            v = verify(ins, r, base['snapshot'])
        except Exception as e:  # noqa: BLE001
            return r, '回执核验器失败：{}: {}'.format(type(e).__name__, e)
        if not isinstance(v, dict) or v.get('status') not in RECEIPT_STATUS:
            return r, '回执核验器输出无效'
        r = dict(r, **v)
        if v['status'] == 'unclear':
            return r, v.get('why') or '回执核验未通过'
    if r['status'] == 'confirmed':
        if not isinstance(r.get('snapshot'), str) or not r['snapshot']:
            return r, '回执缺终点盘面指纹'
        if r.get('start') != base['snapshot']:
            return r, '回执的起点与共同盘面读点不符'
        if ins['kind'] == 'ADVANCE':
            got = r.get('clock') or {}
            if (got.get('turn', ins['to']['turn']), got.get('sop', ins['to']['sop'])) != \
                    (ins['to']['turn'], ins['to']['sop']):
                return r, '推进后的时点与指令不符'
    if r['status'] == 'rejected' and r.get('snapshot') not in (None, base['snapshot']):
        return r, '声称未执行，却给出了不同的终点盘面'
    if r['status'] == 'unclear':
        return r, r.get('why') or '结果未确认'
    return r, None


def _event_of(c, r):
    ins, base = c['instruction'], c['base']
    if ins['kind'] == 'ADVANCE':
        clock = dict(ins['to'])
        clock.update({k: v for k, v in (r.get('clock') or {}).items() if k in ('turn', 'sop')})
    else:
        clock = dict(base['clock'])
        if r.get('first'):
            clock['first'] = r['first']
    clock.setdefault('first', base['clock'].get('first'))
    event = dict(kind=c['affair'] if c['actor'] == 'public' else ins['kind'].lower(), actor=c['actor'],
                 text=str(ins.get('reason') or c['affair'])[:200], visible_to=ins.get('visible_to') or 'public',
                 commit=c['commit_id'], events=list(r.get('events') or []))
    if isinstance(ins.get('views'), dict):
        event['views'] = {k: dict(v) for k, v in ins['views'].items() if isinstance(v, dict)}
    source =dict(side=c.get('seat'), instruction=ins.get('id'), request=c['request_id'], commit=c['commit_id'],
                  batch_sha=r.get('batch_sha'))
    if c.get('external'):                         # 外部方交来的回档：不是本机执行，写明来源与票据
        event['external'] = dict(c['external'])
        source['ticket'] = c['external'].get('ticket')
    if c.get('decided_by'):                       # 外部方的决定：决定者是外部方（经用户答复），本席只是落子方
        event['decided_by'] = dict(c['decided_by'])
        source['ticket'] = c['decided_by'].get('ticket')
    return event, dict(snapshot=r['snapshot'], clock=clock), source, r.get('source')


def _register(project, branch, c, r):
    """登入共同盘面。返回 (事件, 不明原因或 None)。"""
    event, after, source, save = _event_of(c, r)
    try:
        row = common_board.append_event(project, branch, c['base']['event_seq'], event, after, source, save)
    except RoleError as e:
        return None, '已执行但登入共同盘面失败（{}）：{}'.format(e.code, e)
    return row, None


def _on_board(project, branch, cid):
    idx = common_board.read_index(project, branch) or dict(events=[])
    return next((e for e in idx['events'] if (e.get('source') or {}).get('commit') == cid), None)


def settle(project, branch, cid, receipt, verify=None):
    """按回执处置提交 cid。submit_once 与 recover 共用。"""
    led = read_ledger(project, branch)
    c = _get(led, cid)
    r, why = _checked(c, receipt, verify)
    row = None
    if why is None and r['status'] == 'confirmed':
        row, why = _register(project, branch, c, r)

    def mark(l):
        cur = _get(l, cid)
        cur['receipt'] = r
        if why is not None:
            cur['why'] = why
            _history(cur, 'unclear', why)
        elif r['status'] == 'confirmed':
            cur.update(event_seq=row['event_seq'], why=None,
                       after=dict(game_id=l['game_id'], branch=branch, seal=cur['base'].get('seal'),
                                  snapshot=row['snapshot'], clock=dict(row['clock']), event_seq=row['event_seq']))
            _history(cur, 'confirmed')
            held = (l.get('right') or {}).get('held') or {}
            if held.get('side') == cur['actor']:      # 原方已续接，恢复标记用过即撤
                l['right'] = None
        elif r['status'] == 'retry':
            if cur.get('attempts', 1) > RETRY_LIMIT:
                cur['why'] = '同一批次已重试 {} 次仍未完成'.format(cur['attempts'])
                _history(cur, 'unclear', cur['why'])
            else:
                cur['why'] = r.get('why')
                _history(cur, 'retry', r.get('why'))
        else:                                          # rejected / busy
            cur['why'] = r.get('why')
            _history(cur, r['status'], r.get('why'))
        return _result(cur, True)

    return _mutate(project, branch, mark)


# 外部回档 ----------------------------------------------------------------
RETURN = 'RETURN'


def register_external(project, caller, ticket, receipt, source, save=None, branch='main', guard=None):
    """把本席已经受理的外部回档 / 批次（对方环节结束后由外部方、用户交来）经提交账登入共同盘面。

    只登记，不执行；来源与票据的核验在答复入口（ player_io.import_in）完成，这里不重做。
    ticket：原问题 dict(id=WAIT 指令号, actor=对方, key=票据键)。receipt：dict(start=受理前的盘面, snapshot=受理后的盘面,
    clock, events, lineage, recheck)。source：来源身份（kind、side、session_id、epoch）。save：批次目录或回档文件。
    登记的事件 kind='return'、actor=对方、visible_to='public'（对方自己做的，本席也已收到），external 写明来源与票据号；
    带提交号， 按已核验事件收。请求号是“席位/WAIT 指令号”：同一票据重放返回原结果（duplicate='request'），内容不同
    抛 id_conflict；共同盘面已在这个盘面（另一席已提交过）时不再登记，返回 duplicate='board'。
    返回 submit_once 同形的结果（executed 恒为 False）。不受理时抛 RoleError。"""
    project = Path(project).resolve()
    caller, r = dict(caller or {}), dict(receipt or {})
    seat, actor = caller.get('side'), (ticket or {}).get('actor')
    clock = r.get('clock')
    if not seat or not (ticket or {}).get('id') or not actor or actor == seat \
            or not r.get('start') or not r.get('snapshot') or not isinstance(clock, dict):
        _refuse('bad_instruction', '外部回档须带原问题的 id 与对方、受理前后的盘面和时点')
    events = list(r.get('events') or [])
    check_guard(project, caller, 'submit', dict(branch=branch), guard)
    ins = dict(id=ticket['id'], kind=RETURN, seat=seat, side=actor, by='external', snapshot=r['start'],
               clock=dict(clock), reason='{} 环节的回档（外部交来）'.format(actor))
    rid = request_id(caller, ins)
    effect = digest(dict(kind=RETURN, actor=actor, start=r['start'], snapshot=r['snapshot'], events=events))
    done = dict(status='confirmed', start=r['start'], snapshot=r['snapshot'], events=events, by='external', source=save)
    done.update({k: r[k] for k in ('lineage', 'recheck') if r.get(k)})
    if common_board.read_index(project, branch) is None:
        common_board.current_point(project, branch)

    def claim(l):
        _fenced(l, caller)
        mine = _latest(l, 'request_id', rid)
        if mine is not None:
            if mine['effect'] == effect and mine['status'] in OPEN:
                return 'run', mine['commit_id']             # 上次登记到一半：接着登记（事件已在盘面上的只补账）
            return 'dup', _known(mine, effect, 'request')
        idx = common_board.read_index(project, branch)
        if idx is None:
            _refuse('no_board', '共同盘面尚未建立，外部回档无处登记')
        head = idx['events'][-1]
        if head['snapshot'] == r['snapshot'] and common_board.same_clock(head['clock'], clock):
            return 'dup', dict(commit_id=None, status='confirmed', executed=False, duplicate='board', request_id=rid,
                               key=None, receipt=None, event_seq=head['event_seq'], why=None, point=None)
        _not_frozen(l)
        op = open_commit(l)
        if op is not None:
            _refuse('unclear_receipt' if op['status'] == 'unclear' else 'inflight',
                    '提交 {} 尚未了结（{}），外部回档暂不登记'.format(op['commit_id'], op['status']), [op['commit_id']])
        if head['snapshot'] != r['start'] or not common_board.same_clock(head['clock'], clock):
            _refuse('stale_point', '外部回档的起点或时点不是共同盘面现值（事件 {}），不能登记'.format(head['event_seq']))
        c = dict(commit_id='C{}'.format(len(l['commits']) + 1), request_id=rid, key=None, effect=effect, kind=RETURN,
                 affair='return', actor=actor, seat=seat,
                 caller={k: caller.get(k) for k in ('session_id', 'kind', 'side', 'epoch', 'parent_id', 'task_id')},
                 base=dict(snapshot=head['snapshot'], clock=dict(head['clock']), event_seq=head['event_seq'],
                           seal=idx.get('seal')),
                 instruction=ins, attempts=1, receipt=done, event_seq=None, after=None, why=None, created=now(),
                 history=[], external=dict({k: (source or {}).get(k) for k in ('kind', 'side', 'session_id', 'epoch')},
                                           ticket=ticket.get('key') or ticket['id'], question=ticket['id']))
        _history(c, 'inflight')
        l['commits'].append(c)
        return 'run', c['commit_id']

    what, got = _mutate(project, branch, claim)
    if what == 'dup':
        return got
    if _on_board(project, branch, got) is not None:
        return dict(recover(project, caller, commit_id=got, exited=True, branch=branch, guard=guard), executed=False)
    return dict(settle(project, branch, got, done), executed=False)


# 恢复 ------------------------------------------------------------------
def recover(project, caller, recover_fn=None, verify=None, commit_id=None, exited=False, branch='main',
            guard=None):
    """回执不明或在途中断时唯一允许的写操作：核清原提交，不重发。

    recover_fn(commit, exited) -> 回执：对接原执行入口的 RECOVER（gate_hooks 的 recover）。
    已登入共同盘面（执行确认后进程中断）或回执已确认只差登记的，不调用 recover_fn，直接补登记。
    inflight 状态可能仍有进程在执行：须由调用方确认原进程已退出（exited=True）才动它。
    返回 _result 形状；仍不明时 status 为 unclear，继续阻断。"""
    project = Path(project).resolve()
    led = read_ledger(project, branch)
    c = _get(led, commit_id) if commit_id else open_commit(led)
    if c is None:
        _refuse('nothing_open', '没有需要恢复的提交')
    if c['status'] in FINAL:
        return _result(c, False, 'request')
    check_guard(project, caller, 'recover', dict(branch=branch), guard)
    if c['status'] == 'inflight' and not exited:
        _refuse('inflight', '提交 {} 仍在途，可能有进程正在执行；确认原进程已退出后带 exited=True'.format(
            c['commit_id']), [c['commit_id']])
    row = _on_board(project, branch, c['commit_id'])
    if row is not None:                               # 已登入，只差记账
        def mark(l):
            cur = _get(l, c['commit_id'])
            cur.update(event_seq=row['event_seq'], why=None,
                       after=dict(game_id=l['game_id'], branch=branch, seal=cur['base'].get('seal'),
                                  snapshot=row['snapshot'], clock=dict(row['clock']), event_seq=row['event_seq']))
            _history(cur, 'confirmed', '恢复：共同盘面已有此提交的事件')
            return _result(cur, False, 'board')
        return _mutate(project, branch, mark)
    r = c.get('receipt') or {}
    if r.get('status') == 'confirmed' and (c.get('kind') == RETURN
                                           or str(c.get('why') or '').startswith('已执行但登入共同盘面失败')):
        return settle(project, branch, c['commit_id'], r, None)     # 回执已核实，只补登记
    if recover_fn is None:
        _refuse('bad_instruction', '须注入 recover_fn(commit, exited)（原执行入口的 RECOVER）')
    try:
        got = recover_fn(c, exited)
    except Exception as e:      # noqa: BLE001
        got = dict(status='unclear', why='恢复失败：{}: {}'.format(type(e).__name__, e))
    if isinstance(got, dict) and got.get('status') in ('busy', 'retry'):
        got = dict(got, status='unclear', why='恢复未完成：' + str(got.get('why')))
    return settle(project, branch, c['commit_id'], got, verify)


# 接原写入入口 vassal/gate.py --------------------------------------------------
def gate_hooks(g):
    """把一个 vassal/gate.py 的 Gate 实例接成 execute / verify / recover 三个回调。

    execute：Gate.submit；写入入口自己的单写锁占用（execlog.Busy）记 busy（未执行）；
      入口在开批次前拒收（ValueError，且执行账里没有这条指令的批次、没有未了结批次）记 rejected；其余异常上抛（按不明）。
    verify：确认回执按 Gate.verify 核对批次目录与执行账；拒收回执按执行账核实“未执行”。
    recover：以冻结的原指令发 RECOVER（Gate.recover），不换目录、不重掷。"""
    def began(ins):
        return g.reg.db.execute('select n from batch where instruction=?', (ins.get('id'),)).fetchall()

    def execute(ins):
        try:
            return g.submit(ins)
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ == 'Busy':
                return dict(status='busy', why=str(e))
            if isinstance(e, ValueError) and not began(ins) and not g.reg.unfinished():
                return dict(status='rejected', start=g.reg.head(), defects=[str(e)], why=str(e)[:400])
            raise

    def verify(ins, r, start):
        if r.get('status') == 'confirmed':
            return g.verify(dict(instruction=ins, receipt=r, snapshot=start))
        if r.get('status') == 'rejected':
            rows = [g.reg.row(x[0]) for x in began(ins)]
            if not rows:
                return g.verify_refusal(dict(instruction=ins, receipt=r, snapshot=start))
            if all(x['status'] == 'refused' for x in rows):
                return dict(r, by='vassal/gate.py 执行账：批次在掷骰和落子之前被拒绝')
            return dict(status='unclear', why='自称拒收，但执行账里这条指令的批次不是拒绝状态', by='vassal/gate.py')
        return r

    def recover(c, exited):
        try:
            return g.recover(dict(id='RECOVER-' + c['commit_id'], kind='RECOVER',
                                  frozen=dict(instruction=c['instruction'], receipt=c.get('receipt'),
                                              why=c.get('why'))), exited)
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ == 'Busy':
                return dict(status='busy', why=str(e))
            raise

    return dict(execute=execute, verify=verify, recover=recover)


# 接 Runtime 的执行处理器 ------------------------------------------------------
TRANSIENT = ('inflight', 'board_sync', 'stale_point', 'board_busy', 'unclear_receipt', 'frozen')


def _presync(project, branch):
    """提交前补同步。没有未了结提交、没有冻结时才做；返回没补齐的原因（齐了返回 None）。
    补同步本身出错不在这里放行：submit_once 随后核对共同盘面，没补齐就按 board_sync / board_blocked 拒收。"""
    from roles import sync                       # 函数内导入：sync 也引用本模块
    if status(project, branch)['blocked']:
        return None
    try:
        got = sync.sync(project, branch=branch)
    except (ValueError, OSError) as e:           # 含 RoleError（例如 board_busy）
        return '失败（{}）：{}'.format(getattr(e, 'code', None) or type(e).__name__, e)
    if got['status'] == 'ok':
        return None
    rows = ['{} {}'.format(s, (x.get('seat') or {}).get('why') or x.get('why') or (x.get('memory') or {}).get('why')
                           or (x.get('seat') or {}).get('state')) for s, x in sorted(got['sides'].items())
            if not (x.get('marked') or (x.get('memory') or {}).get('status') == 'current')]
    return '{}：{}'.format(got['status'], '；'.join(rows + [p['text'] for p in got.get('problems') or []]))


def seat_handler(project, caller, execute, verify=None, branch='main', guard=None, rows=None):
    """把本入口接成一个席位 Runtime 的 EXECUTE / ADVANCE 处理器（登记时 effect='write'）。

    读点取指令自带的盘面与时点、共同盘面当前事件序号；重复的推进与公共事务返回原回执（不再执行）。
    不受理时：暂时性的（在途、待补同步、读点过期、回执不明）回 retry，其余（无行动权、同 ID 异参数等）回 rejected，
    原因写在 why；都不执行。每次提交前先补同步（roles.sync.sync）：上一笔确认后本席的已同步位置还没登记，
    同一次运行的下一笔才不会被 board_sync 拒收。补不齐（partial / blocked）时照常走 submit_once，由它按原规则拒收，
    补同步的原因并进 why。

    只给单席配置（对弈者、主导者的主会话）登记到 Runtime。观察者模式的分方席位不要登记：一席的 Runtime 会一口气
    连推几步，而公共推进须两席都跟上才算同步，另一席只有等协调者唤醒、由它自己的调度器补走；补同步不会替它推进，
    第二笔必然被 board_sync 拒收。观察者席位的正式指令停在“无处理器”，由 roles.dispatch.Dispatcher 取出提交
    （player.SeatHost.handlers 对观察者席位直接拒绝，code=dispatcher_only）。"""
    project = Path(project).resolve()

    def fn(payload):
        ins = dict(payload['instruction'])
        ins.setdefault('seat', payload.get('side') or caller.get('side'))
        lag = _presync(project, branch)
        idx = common_board.read_index(project, branch)
        if idx is None:                                 # 首次进入：先按起点核对建立共同盘面
            common_board.current_point(project, branch)
            idx = common_board.read_index(project, branch)
        head = idx['events'][-1]['event_seq'] if idx else None
        point = dict(game_id=project.name, branch=branch, snapshot=ins.get('snapshot'), clock=ins.get('clock'),
                     event_seq=head, seal=(idx or {}).get('seal'))
        try:
            out = submit_once(project, caller, point, ins, execute, verify, guard, rows)
        except RoleError as e:
            st = 'retry' if e.code in TRANSIENT else 'rejected'
            why = '共同盘面提交未受理（{}）：{}'.format(e.code, e)
            if e.code == 'board_sync' and caller.get('kind') == 'seat':
                why = '观察者席位不应自己登记提交处理器，正式指令须由 Dispatcher 提交。' + why
            if lag:
                why += '；提交前补同步：' + lag
            return dict(status=st, start=ins.get('snapshot'), defects=['{}：{}'.format(e.code, e)], why=why[:400])
        r = dict(out.get('receipt') or dict(status='unclear', why=out.get('why')))
        if out['status'] == 'unclear':
            r.update(status='unclear', why=out.get('why'))
        return r

    return fn



def _epoch_now(project):
    try:
        from roles.state import read_state
        return read_state(project).get('epoch')
    except RoleError:
        return None


def _not_frozen(led):
    fz = led.get('freeze')
    if fz:
        _refuse('frozen', '迁移 {} 冻结中（{} 起）：不受理新提交，只允许 recover 与核验'.format(
            fz['transition_id'], fz.get('at')), [fz['transition_id']])


def _fenced(led, caller):
    """解冻时记下的代次围栏：代次更旧的调用方（迁移前的旧进程）不得再落子，不论注入的门禁是否放行。"""
    fence, ep = led.get('fence'), (caller or {}).get('epoch')
    if isinstance(fence, int) and isinstance(ep, int) and ep < fence:
        _refuse('stale_epoch', 'caller 的代次 {} 早于迁移后的代次 {}：旧进程无权在新读点落子'.format(ep, fence),
                ['epoch'])


def inflight(project, branch='main', led=None):
    """未了结的提交（在途 inflight、待原样重做 retry、回执不明 unclear 即冻结批次），整理成  termination
    evidence.inflight 的形状 [{id, kind, side}]：id 是原指令号（停下时只放行它的回执与 RECOVER），
    另带 commit_id、request_id、status、frozen（回执不明，须 RECOVER 核清）、base_event_seq、why。"""
    led = led or read_ledger(project, branch)
    out = []
    for c in led['commits']:
        if c['status'] not in OPEN:
            continue
        ins = c.get('instruction') or {}
        out.append(dict(id=str(ins.get('id') or c['request_id']), kind=ins.get('kind') or c.get('kind'),
                        side=c.get('seat'), commit_id=c['commit_id'], request_id=c['request_id'], status=c['status'],
                        frozen=c['status'] == 'unclear', base_event_seq=c['base']['event_seq'], why=c.get('why')))
    return out


def frozen(project, branch='main'):
    """当前冻结记录（没有冻结时为 None）。直接读盘：进程重启后照样有效。"""
    return read_ledger(project, branch).get('freeze')


def recovery_point(project, branch='main'):
    """只读：当前可恢复点。
    point 为共同盘面末尾的已核实点（CONTRACT point 形状；pending_actor 仅在各席与末尾一致时给出），
    event / save 为该点的事件与存档（批次目录）引用；status 为共同盘面状态（ok / sync / blocked / no_board）；
    sync、problems 列出原因；inflight 为未了结提交；frozen 为冻结记录；resumable 表示可直接从 point 续推。"""
    project = Path(project).resolve()
    led = read_ledger(project, branch)
    idx = common_board.read_index(project, branch)
    fly = inflight(project, branch, led)
    out = dict(point=None, event=None, save=None, status='no_board', sync=[], problems=[], inflight=fly,
               frozen=led.get('freeze'), fence=led.get('fence'), resumable=False)
    if idx is None:
        return out
    head = idx['events'][-1]
    at = common_board.point_at(project, head['event_seq'], branch, idx=idx, ledger=led)
    point = at['point']
    try:
        sv = common_board.survey(project, branch)
        status, sync = sv['status'], [x['reason'] for x in sv['sync']]
        problems = [p['text'] for p in sv['problems']]
        if status == 'ok' and (sv.get('point') or {}).get('event_seq') == head['event_seq']:
            point = dict(point, pending_actor=sv['point'].get('pending_actor'))
    except Exception as e:      # noqa: BLE001  席位读不了：列为问题，不猜
        status, sync, problems = 'blocked', [], ['共同盘面无法核对：{}: {}'.format(type(e).__name__, e)]
    out.update(point=point, event=dict(event_seq=head['event_seq'], kind=head.get('kind'), at=head.get('at'),
                                       verified=at['verified'], receipt=at['receipt']),
               save=head.get('save'), status=status, sync=sync, problems=problems,
               resumable=status == 'ok' and not fly and not led.get('freeze'))
    return out


def freeze(project, transition_id, branch='main', reason=None, caller=None, recover_fn=None, verify=None,
           exited=False, guard=None):
    """冻结提交（CONTRACT：freeze(transition_id)； 迁移 requested → frozen 时调用，宿主内部入口）。

    冻结后 submit_once 拒收新提交（frozen），已了结请求的原结果照给，recover 照常。同一 transition_id 重复调用幂等
    （duplicate=True，并重试结清在途），别的 transition_id 拒绝（frozen_by_other）。
    给了 recover_fn 与 caller 时顺带对未了结提交走 recover（caller 须是有 recover 权限的会话；exited 同 recover）；
    结清不了的照列在 inflight 里，冻结不撤。
    返回 dict(status='frozen', transition_id, duplicate, at, epoch, point（可恢复读点）, board（共同盘面状态）, sync,
    inflight, reconciled（没有未了结提交）, settled（本次核清的结果）, recovery（recovery_point 全文））。"""
    project = Path(project).resolve()
    if not (isinstance(transition_id, str) and transition_id.strip()):
        _refuse('bad_transition', 'transition_id 须为非空字符串')
    epoch = _epoch_now(project)

    def take(l):
        cur = l.get('freeze')
        if cur:
            if cur['transition_id'] != transition_id:
                _refuse('frozen_by_other', '已由迁移 {} 冻结，不接受 {}'.format(cur['transition_id'], transition_id),
                        [cur['transition_id']])
            return False
        l['freeze'] = dict(transition_id=transition_id, status='frozen', at=now(), reason=reason, epoch=epoch,
                           open=[c['commit_id'] for c in l['commits'] if c['status'] in OPEN], point=None)
        return True

    fresh_one = _mutate(project, branch, take)
    settled = []
    if recover_fn is not None and caller is not None:
        for item in inflight(project, branch):
            try:
                r = recover(project, caller, recover_fn, verify, item['commit_id'], exited, branch, guard)
                settled.append(dict(commit_id=item['commit_id'], status=r['status'], event_seq=r.get('event_seq'),
                                    why=r.get('why')))
            except RoleError as e:
                settled.append(dict(commit_id=item['commit_id'], status=item['status'], code=e.code, why=str(e)))
    rp = recovery_point(project, branch)

    def note(l):
        cur = l.get('freeze')
        if cur and cur['transition_id'] == transition_id:
            if cur.get('point') is None:
                cur['first_point'] = rp['point']
            cur.update(point=rp['point'], reconciled=not rp['inflight'])
        return cur

    rec = _mutate(project, branch, note)
    return dict(status='frozen', transition_id=transition_id, duplicate=not fresh_one, at=rec['at'],
                epoch=rec.get('epoch'), point=rp['point'], save=rp['save'], board=rp['status'], sync=rp['sync'],
                inflight=rp['inflight'], reconciled=not rp['inflight'], settled=settled, recovery=rp)


def thaw(project, transition_id, branch='main'):
    """解冻（ 迁移 active 或放弃回退时调用）。只有冻结它的 transition_id 能解；重复解冻返回原记录（duplicate=True）。
    解冻时的代次记为围栏 fence：此后代次更旧的调用方一律 stale_epoch。返回冻结记录（status='thawed'、thawed、fence）。"""
    project = Path(project).resolve()
    epoch = _epoch_now(project)

    def go(l):
        cur = l.get('freeze')
        if cur is None:
            last = next((f for f in reversed(l.get('freezes') or []) if f['transition_id'] == transition_id), None)
            if last is not None:
                return dict(last, duplicate=True)
            _refuse('not_frozen', '当前没有冻结（迁移 {} 未冻结过）'.format(transition_id))
        if cur['transition_id'] != transition_id:
            _refuse('frozen_by_other', '冻结属于迁移 {}，{} 无权解冻'.format(cur['transition_id'], transition_id),
                    [cur['transition_id']])
        fence = max([x for x in (l.get('fence'), epoch) if isinstance(x, int)] or [None])
        done = dict(cur, status='thawed', thawed=now(), fence=fence)
        l.setdefault('freezes', []).append(done)
        l['freeze'] = None
        l['fence'] = fence
        return dict(done, duplicate=False)

    return _mutate(project, branch, go)


unfreeze = thaw
