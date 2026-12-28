"""L-R 局部调用的入口和驱动。Python 3.6+。

  start_scoped(host, spec) -> Result            创建或重用请求，驱动到根完成或交还点
  resume_scoped(host, resume) -> Result         凭原票据交回一次回报，只续原请求的原帧
  cancel_scoped(host, request_id, expected_rev, reason) -> Result   只取消这个请求
  status_scoped(host, request_id) -> dict       只读摘要

这是与 Runtime 分开的入口。不构造正式 Runtime 或 Scheduler，不取全局下一条指令，不同步记忆库，不提交正式答复，
所以正式 open 不会被消费。问什么、答复如何落账全由 advance 调原生 Scheduler 决定，这里只管一次外部调用的先后：
登记 → 领取发送权 → 在事务外派发 → 收件。

宿主回调
  必需    scoped_source、guard、dispatch；工具观察须有 scoped_records；重启后核原调用须有 lookup；正式请求须有 scoped_grant
  正式效果另须 review、commit、reconcile、recover、scoped_records，execute_one 还须 published 和 mutex。缺任何一项都在登记前阻塞
          review(state, None)          根帧给出提案后首次复核：宿主凭自己保存的答复生成凭据（review_batch、review_plan）并留存，
                                       随后 scoped_records(state, None) 须交出同一份。没有可以提交的提案时抛 ValueError
          review(state, ref)、commit、published、guard   见 scoped_effects.commit_once
          reconcile(ref)、recover(origin, mode)          见 scoped_effects.recover_effect
          mutex                        R4 的同盘互斥。这里只确认有，由 execute_batch、recover_batch 取用
  人工定论须有 adjudicate(origin, record)  凭宿主核证的结论办理正式账，见 scoped_effects.conclude_effect。没有时该结论报 held，待办照旧
  可选    scoped_model(instruction, projection)   派发 MODEL 指令。projection 是栈顶帧的授权投影，字段见 scoped_protocol。
          有它时 MODEL 只走这里，不给 Context。没有时仍走 dispatch，那时宿主拿不到投影，只适合固定答复；两条路的答复核对相同
          now_ms() 毫秒时钟，缺省用本机单调时钟。
          scoped_budget() 返回 {limits, totals}，格式同 Runtime.status()['runtime']，totals 不含本请求。没有就不按原 Runtime 限额核对
          effect_answer(effect)     已执行效果的交还内容，可用 execution_answer。没有时照实注明缺少执行说明
          scoped_events(request_id) 返回宿主已核实的外部事件号，只在再次 start_scoped 一个 held 请求时取用，见下
  lookup(call_id, request_id)   call_id 只在请求内唯一，所以两项都给。没有回报时返回 {status, call_id}，status 为 unsent
          或 unconfirmed。宿主确知从未发出、原发送者也已退出时返回 {status:'unsent', call_id, sender:'exited'}，只有这时才补发
          正式效果从不凭它补发。sender 为 exited（status 不限）时才续办原提交，或收下“没有生效”；否则只核对，未核清仍报 unclear。
          对正式效果，正在恢复同一请求的其他进程也算发送者，须都已退出才能答 exited
          交回的事件、原文信封或状态可在最外层另带 elapsed_ms：宿主实测的那次派发占用的毫秒数，见下面的“用时”
  scoped_model、dispatch、lookup 可以交回事件，也可以交回原文信封 ocs.scoped.raw/1（模型原文或 tools.call 的回报），
  由 scoped_protocol 转成事件。模型、工具的发送、重试和原始用量仍由宿主原有通道记录，这里每条指令只计一次

返回与报错
  格式不合格的 spec 和取消参数抛 ScopedError(bad_format, path)，续接抛 bad_resume，此时还没有鉴权，也没有读写
  其余拒绝都是 Result，reason 以错误码开头，后随字段路径。由错误得来的 Result 不落库，原进度和待办不变
  正式请求得到提案后接着复核、登记、领取并提交一次。confirmed 为 completed，rejected 为 rejected，retry 为 held，不再重发；
  确定没有生效的拒绝按原错误的 status 结束。登记之前的拒绝不落库，提案仍在，再次 start_scoped 会重新复核
  以 rejected 拒绝而没有生效的（如授权不够），它问过而没有用上的提问随即放开，不必先取消，补齐授权后另发请求就能重问。
  登记之前被拒的请求没有结束，自己补齐后也可以原样再发。执行器或核算给出的 rejected 结论（effect_rejected）不放开；
  计划发布报 rejected 而正式账没有结论的（核算工具返回不合格，整笔回滚），以及准入时因逐字同批次被挡下的（already_issued）放开
  宿主 dispatch 自己抛出的异常原样上抛。登记停在 unconfirmed，再次 start_scoped 只查原调用，不重发

用时
  elapsed_ms 由本进程按宿主时钟计量，收件时存下。派发途中被杀，或没有即时答复而挂起的，那段时间没有存下，
  由宿主经 lookup 的 elapsed_ms 补报，收件时与本进程的用时一并计入，挂起时仍不改用量。经 resume 交回的只读回报也先查一次 lookup 取用时。
  只认 lookup 最外层的这一项，模型答复、事件正文和续接信封里自报的不算。须为非负整数，否则报 bad_event，不收件。
  上限是领取发送权到本次入口开始计时的时钟差，超出的截去，所以与本进程已计的时间不重叠。没有给、没有领取时刻可查、时钟倒退的都按 0 计。
  用户待办一律不补计。同一回报只收一次，重送不再计

停下之后
  waiting   票据在 resume_ref。回报由宿主主动用 resume_scoped 送来。再次 start_scoped 时，用户待办原样返回，
            其他在途调用只查一次 lookup，没有回报就原样返回，不写库
  stale     正式请求在收到第一份回报之前，先查记忆库、方向台与调度器是否已同步（与准入同一判断）。没有同步就在这里停下，
            不派发，不记决策账，原因带 runtime.links。同步后原样再发即可，读点因同步而变时另发请求
            其余 stale 也不落库，只有下述提交时的例外。读点不符时 claim、receive 每次都会拒绝，原待办和证据留作查询，读点复原（如回档撤销）才可续。
            正式事实、时点或事件有变化，都要用新的请求 ID 重新捕获，旧请求可以取消。本请求的事实不会就地更新
            提交时才发现过期（如派发之后来源又变了）的，请求以 stale 结束，它问过而没有用上的提问同时放开，新请求可以重问。
            给出提案后、登记之前就过期的不会自己结束，取消时放开。范围见 scoped_basis.release_unused
            用户待办按停因收答复：reason 为 request_unavailable 时可以补证（record），为 plan_by_player 时可以交回玩家计划（plan），
            都只写引用，正文由 scoped_records 交出，字段见 scoped_frames 的 CHANGE、PLAN。两者照原票据核对，拒绝时不写库，继续等。
            补证后沿用原来那次提问的记录，不再问模型，不另记决策账；接着要等裁决的，那条新待办照常计一步。
            玩家计划只作本请求的依据，不发布，也不改正式版本
  held      单批执行在收到第一份回报之前，还查正式流程有没有须先办的事项（与准入同一判断，如 plan、survey）。有就在这里停下，不派发，
            不落库，原因带 runtime.ahead，办完后同上再发。提问之后才出现、到准入时才发现的，请求结束，没有用上的提问同时放开
            其余 held 已落库。除 duplicate_escalation 外，只有宿主经 scoped_events 给出本请求没见过的事件，且原 wake 因此放行栈顶帧，才会继续。否则原样返回，不写库。
            已记入正式局的事件会使读点过期，按 stale 处理
            duplicate_escalation 另有一条出路：原上报随它的请求取消而撤回后，再次 start_scoped 不需要事件就会重问，可以重新提出同一上报。
            次数照算，能否再问仍由原门禁判断。没有撤回时原样返回，不写库；没有人再次发起就一直停着
            例外是格式修复：模型答复不能采用（答复记为 bad_reply，根帧停因 root_failed，子帧 child_unusable）时，宿主可在 scoped_events 里给出
            host:format-repair 要求重问同一问题，再要一次须换后缀，如 host:format-repair:2。每个编号在本请求内只用一次，
            每次 start_scoped 最多重问一次，没有编号就不重发。只加 steps、requests，不算新决策，不记决策账，照原请求限额累计，
            用完即以 limit 结束。断线、超时等其他失败和 model_wait 不适用，子帧遇到这些失败时直接弹回父帧（child_failed）。
            被拒的答复不进入任何帧，也不给下一次提问看；重问所得照样逐项核对，越权内容再报一次还是拒收。
            宿主不再修复 child_unusable 的子帧时，给出 host:child-failed（同样可带后缀，每个编号只用一次）：子帧弹出，
            父帧按 child_failed 的原规则由原门禁决定能否继续。两种编号同时新到时按放弃处理，不重问
  unclear   只用于可能已经提交的正式效果，原因后可随错误码。每次 start_scoped、resume_scoped 或 cancel_scoped 只核一次原提交，
            有结论就收件，否则原待办、票据和 commit_ref 不变。续接信封只当作唤醒，其中的回执内容不采信。
            例外是人工定论（verdict）：信封只写引用，正文由 scoped_records 交出。先经正式入口入账，再按正式账的回执收件。
            已生效为 completed，没有生效为 rejected（授权占用随之释放），交正式流程的仍为 unclear。
            没有被采用时按错误码拒绝，不写隔离库，原票据继续有效。原发送者还没有确认退出时也不办，仍报 unclear
            取消用 verify，不会首次执行；核明没有生效才取消，已有回执则返回该结果
  cancelled 未发送的指令作废。已发出的只读调用不再等，迟到的回报拒收。正式局和别的请求都不动。
            已提出而没有答复的上报标为 withdrawn（留档），票据随之失效，同样事实的新请求可以重新提出，得到新票据。
            别的请求因与它重复而停下的那次提问一并放开，见上
            没有待答上报的，栈上问过而没有用上的提问同样放开，包括等下级、等补证（request_unavailable）和没有提交的提案
            已答复的上报（含延期）和已有的结论仍算问过。隔离决策账的记录一行不删，已用次数不退，见 scoped_frames.withdraw
"""
import sqlite3
import time
from copy import deepcopy

import scoped_protocol as protocol
import scoped_store as store
from scoped_basis import give_back, meter_request, release_unused, take_back
from scoped_effects import (EffectBlocked, EffectError, Unverified, check_command, commit_once, conclude_effect, effect_event,
                            effect_ref, finish_effect, prepare_effect, recover_effect, root_gaps, suspend_effect)
from scoped_frames import SUPPLIES, VERDICT, FrameError, accepted, withdraw
from scoped_select import DROP, TargetError, advance, check_ahead, check_sources
from scoped_view import ScopedError, authorize, callback, check, check_grant, fingerprint, read_formal

REFUSED = (ScopedError, TargetError, FrameError, EffectError)
HOST_FAULTS = (ValueError, KeyError, PermissionError, OSError, sqlite3.Error)
# 另一进程同时在推进同一请求。重读进度即可，不是错误
RACED = ('rev_conflict', 'claim_conflict', 'call_unconfirmed', 'call_not_current', 'request_finished')
# 模型答复本身不能采用。其他错误出在宿主或隔离库，不能算在模型头上
BAD_REPLY = protocol.UNUSABLE + (
    'unverified_child_result', 'unverified_child_evidence', 'child_fact_conflict', 'child_values_conflict',
    'child_candidates_conflict', 'child_value_type', 'wrong_source', 'unknown_threat')
TRIES = 3
REPAIR = 'host:format-repair'                       # 宿主要求重问的事件号，可带 :后缀
EXITED = 'exited'                                   # lookup 的 sender：原发送者已经退出，不会随后再发


class _Asleep(Exception):
    """这些事件没有唤醒栈顶帧，整笔撤回。"""


def start_scoped(host, spec):
    """先鉴权，再捕获视图、创建或重用请求，然后驱动。已有回报的请求直接返回原回报。"""
    spec = protocol.read_spec(spec)
    clock = _Clock(host)
    try:
        known = _known(host, spec)
        if known is None or not (known['result'] and _closed(known)) and not _landing(known):
            _same_board(host)
        key = _patient(store.start, host, spec).key
    except REFUSED as e:
        known = _known(host, spec)
        if known:
            _give_back(host, store.locate(host, spec['request_id']), known, e)
        return _refusal(e, spec, known)
    return _drive(host, key, clock, again=True)


def resume_scoped(host, resume):
    """交回当前待办的一次回报，然后继续驱动。resume 为公共 Schema 的 Resume，resume_ref 取自 waiting 的 Result。

    先查已收事件：原样重送只返回当前进度，不再计量；同一编号换了内容报 event_conflict。
    其余须命中原请求、原票据、原待办和原读点。任何拒绝都不改动进度，原票据继续有效。
    MODEL 的回报与即时答复同样核对，不能采用的内容记为一次失败答复。裁决人和依据仍由 scoped_records 核证。
    """
    resume = protocol.read_resume(resume)
    clock, spec, state = _Clock(host), dict(request_id=resume['request_id']), None
    try:
        key, state = _find(host, resume['request_id'])
        spec, event = state['spec'], resume['event']
        stand, now, shown = _awaited(host, key, resume)
        if stand == 'reconcile':
            if event['reply']['kind'] == VERDICT:
                return _adjudicate(host, key, clock, now, event)
            return _recover(host, key, clock, now, wake=event)
        if stand == 'current':
            _same_board(host)
            _receive(host, key, clock, now['pending'], event, shown, _reported_time(host, key, clock, now))
    except REFUSED as e:
        return _refusal(e, spec, state and store.load(key))
    return _drive(host, key, clock)


def cancel_scoped(host, request_id, expected_rev, reason):
    """取消这个请求。expected_rev 是调用方所见的 rev，不符则拒绝。reason 记入审计。

    已经结束的请求返回原结果。读点过期不妨碍取消，同席位的新会话也可以取消。
    正式效果可能已提交时先核一次原提交：仍不明返回 unclear，已有回执返回该结果，核明没有生效才取消。
    """
    for name, ok in (('request_id', isinstance(request_id, str) and request_id), ('expected_rev', type(expected_rev) is int and
                     expected_rev >= 0), ('reason', isinstance(reason, str) and reason.strip())):
        check(ok, 'bad_format', '取消须写明请求、所见的 rev 和原因', name)
    clock, spec, state = _Clock(host), dict(request_id=request_id), None

    def fn(state, work):
        frame = state['stack'][-1]['frame_id']
        refs = [state['pending']['call_id']] if state['pending'] else []
        audit = [dict(kind='stop', frame_id=frame, reason='cancelled: ' + reason, refs=refs)]
        raised = withdraw(state, work, reason, lambda eids: store.echoes(work, eids))
        if raised:
            audit.append(dict(kind='withdraw', frame_id=frame, reason='escalation_withdrawn', refs=raised))
        else:                                       # 有待答上报时，withdraw 已把栈上的提问一并放开
            audit += _released(state, work, 'cancelled')
        state.update(rev=state['rev'] + 1, pending=None)
        state['result'] = protocol.make_result(state['spec'], state, 'cancelled', 'cancelled')
        return dict(state=state, audit=audit)
    try:
        key, state = _find(host, request_id)
        spec = state['spec']
        if _closed(state):
            return state['result']
        check(not any(c['kind'] == 'effect' and c['event'] and c['event']['reply']['data'].get('status') == 'confirmed'
                      for c in store.calls(key)), 'effect_confirmed', '正式效果已经确认，不能取消')
        try:
            _patient(store.transact, key, expected_rev, fn)
        except ScopedError as e:
            if e.code != 'call_unresolved':
                raise
            out = _recover(host, key, clock, state, 'verify')
            if out['status'] != 'held':
                return out
            _patient(store.transact, key, out['rev'], fn)         # 已核明没有生效
        return store.load(key)['result']
    except REFUSED as e:
        state = state and store.load(key)
        if e.code == 'request_finished':            # 另一方刚好先结束了它
            return state['result']
        return _refusal(e, spec, state)


def status_scoped(host, request_id):
    """返回 {request_id, rev, usage, pending, result}，不推进、不建文件，不含栈、任务正文和路径。

    给出提案但还没有登记效果、或效果领取后进程退出时，result 为 None，再次 start_scoped 会接着办。
    pending 为 {call_id, kind, status}，status 是登记状态，等用户时另有 reason、options。
    等补证或等玩家计划时再加 accepts，列出此时可以收的答复种类。这时没有可以裁决的上报，options 为空。
    正式效果停在 unclear 时 accepts 为 [verdict]，可以送人工定论。
    核身份只到席位，不核读点。没有该请求报 unknown_request。
    """
    key, state = _find(host, request_id)
    pending = state['pending']
    if pending:
        kind, data = pending['command']['kind'], pending['command']['data']
        pending = dict(call_id=pending['call_id'], kind=kind, status=store.call_status(key, pending['call_id'])['status'])
        if kind == 'user':
            pending.update(reason=data['reason'], options=data['options'])
            if data['reason'] in SUPPLIES:
                pending.update(accepts=[k for k in accepted(state['pending']['command']) if k != 'ruling'])
        elif kind == 'effect' and (state['result'] or {}).get('status') == 'unclear':
            pending.update(accepts=[VERDICT])
    return dict(request_id=request_id, rev=state['rev'], usage=state['usage'], pending=pending,
                result=state['result'])


# 定位 -----------------------------------------------------------------
def _find(host, request_id):
    """按请求 ID 取 (key, state)。只核到席位。"""
    key = store.locate(host, request_id)
    state = store.load(key)
    check(state, 'unknown_request', '没有这个局部请求', 'request_id')
    return key, state


def _closed(state):
    return bool(state['result']) and state['result']['status'] in store.CLOSED


def _awaited(host, key, resume):
    """核对续接，返回 (stand, state, 投影)。stand 为 current、reconcile 时，state 的当前待办就是这份回报所答的那一条。

    recheck 核完票据后才重读进度，其间另一进程可能已收下同一回报，读到的就是下一条待办，不能拿这份回报去答。
    此时整套重核：进度只增不减，旧票据对不上新进度，所以下一遍要么认出是重送，要么按票据不符拒绝。
    """
    event = resume['event']
    for _ in range(TRIES):
        if _delivered(key, event):
            return 'received', None, None
        try:
            stand, state, _view = store.recheck(host, key, resume)
            if stand == 'received':
                return stand, None, None
            pending, ticket = state['pending'], (state['result'] or {}).get('resume_ref')
            if stand != 'finished' and pending and (state['rev'], ticket) == (resume['rev'], resume['resume_ref']) and \
                    all(event[k] == pending[k] for k in ('rev', 'call_id', 'frame_id')):
                return stand, state, _projection(key, state)
        except ScopedError as e:
            # event_conflict 也可能是刚被另一进程改写后收下，由 _delivered 凭原件摘要分辨
            if e.code != 'rev_conflict' and not (e.code == 'event_conflict' and _delivered(key, event)):
                raise
    raise ScopedError('rev_conflict', '核对期间进度一直在变，请重送', 'resume/rev')


def _delivered(key, event):
    """核对时改写过的回报，库里存的是改写后的内容。原件的摘要在审计里，重送时据此认出。"""
    for row in store.history(key):
        for a in row['audit']:
            if a['kind'] == 'delivery' and a['refs'][0] == event['event_id']:
                check(a['refs'][1] == fingerprint(event), 'event_conflict', '同一事件编号已收过不同内容', 'resume/event/event_id')
                return True
    return False


# 来源与过期 --------------------------------------------------------------
def _same_board(host):
    """宿主说盘面已在写入入口之外走动时停下：按旧盘面算出的结论不能用。宿主没有这个回调就不查。
    只在取读点和收答复时查。核对已提交的效果、取消、查询照常办。"""
    fn = getattr(host, 'board_moved', None)
    moved = fn() if callable(fn) else None
    check(not moved, 'board_moved', '；'.join(moved or []), 'point/snapshot', 'stale')


def _landing(state):
    """正式效果已经登记，可能已生效，须照原流程核对。"""
    return bool(state['pending']) and state['pending']['command']['kind'] == 'effect'


def _check_sources(host, state):
    """正式请求的来源还没有同步，或单批执行之前正式流程另有前置事项，就停下，抛 EffectError。

    只读正式库、记忆库和方向台方案，不取运行锁，不写任何库。
    """
    spec = state['spec']
    if 'grant_id' in spec:                          # 只读请求不经准入，不依赖这项同步
        src = authorize(host, spec)
        check_grant(host, spec, src['caller'], src['point']['clock'])      # 授权不符的先报，同步了也没有用
        s = read_formal(src['db'])['state']
        check_sources(s, spec['root'])
        if spec['kind'] == 'execute_one':
            check_ahead(s, spec['root'])


def _unused(host, state, error):
    """正式请求没有生效，是否因为被拒、提问之后来源过期，或正式流程有了前置事项。返回放开的原因，不是则为 None。

    error 也可以是回执。执行器或核算给出的 rejected 是对这一批的结论，不放开。计划发布报 rejected 而正式账没有这条答复的
    结论，说明正式流程整笔回滚（如核算工具的返回不合格）：请求就此结束，取消不了，所以在这里放开。"""
    if isinstance(error, dict):
        try:
            return 'not_concluded' if error['status'] == 'rejected' and state['spec']['kind'] == 'publish' and \
                not _concluded(host, state) else None
        except REFUSED + HOST_FAULTS:
            return None
    status = getattr(error, 'status', '')
    if status == 'rejected':                        # EffectError：确定没有动用执行器
        return error.code
    if (status, getattr(error, 'code', ''), getattr(error, 'path', '')) == ('held', 'already_issued', 'admit_one'):
        return error.code                           # 准入已回滚，请求不能再续。占用授权之后才报的同名错误（path 为 grant）不在此列
    if status == 'held' and state['spec']['kind'] == 'execute_one':
        try:
            check_ahead(read_formal(authorize(host, state['spec'])['db'])['state'], state['spec']['root'])
        except EffectError as e:
            return e.code if e.code == error.code else None
        except REFUSED + HOST_FAULTS:               # 核不清时不放开，取消仍会放开
            return None
    return 'stale' if status == 'stale' else None


def _concluded(host, state):
    """正式账对这次计划答复有没有核算结论，口径同 scoped_effects.published_receipt。"""
    rows = read_formal(authorize(host, state['spec'])['db'])['ledger']['attempt']
    return any(r['step'] == state['context']['open_id'] for r in rows)


def _released(state, work, reason):
    """放开没有用上的提问，返回审计。"""
    steps = release_unused(work, state, reason)
    return [dict(kind='withdraw', frame_id=state['stack'][-1]['frame_id'], reason='unused_question', refs=steps)] if steps else []


def _give_back(host, key, state, error):
    """提案在登记效果之前被拒，没有任何效果：放开那次提问。放不开时照原样报拒绝，取消仍会放开。"""
    if getattr(error, 'status', 'rejected') != 'rejected' or getattr(error, 'code', '') in RACED + ('store_busy',):
        return
    try:
        if _proposed(key, state):
            _patient(store.amend, key, state['rev'], lambda s, work: give_back(work, s, error.code))
    except REFUSED + HOST_FAULTS:
        pass


# 停点 -----------------------------------------------------------------
def _refusal(error, spec, state):
    """把拒绝封成 Result。原因只给错误码和字段，说明文字里可能有本机路径。"""
    status = getattr(error, 'status', 'rejected')
    if status not in ('rejected', 'stale', 'limit') or error.code == 'store_busy':
        status = 'held'
    path = getattr(error, 'path', '')
    return protocol.make_result(spec, state, status, error.code + (' ' + path if path else ''))


def _known(host, spec):
    """同一请求已有的进度。无权查看或内容不同时为 None。"""
    try:
        state = store.load(store.locate(host, spec['request_id']))
    except ScopedError:
        return None
    return state if state and store.normal(state['spec']) == store.normal(spec) else None


# 驱动 -----------------------------------------------------------------
class _Clock(object):
    """活跃运行时间。mark 之前的部分已经写入 State。"""

    def __init__(self, host):
        fn = getattr(host, 'now_ms', None)
        self.now = fn if callable(fn) else lambda: int(time.monotonic() * 1000)
        self.mark = self.now()

    def skip(self, since):
        """等用户的时间不计。"""
        self.mark += self.now() - since


def _patient(fn, *args):
    for n in range(TRIES):
        try:
            return fn(*args)
        except ScopedError as e:
            if e.code != 'store_busy' or n == TRIES - 1:
                raise


def _drive(host, key, clock, again=False):
    """驱动到有回报为止。again 表示调用方再次发起，停下的请求先看一次宿主那边有没有新消息。"""
    try:
        if again:
            state = store.load(key)
            if (state['result'] or {}).get('status') == 'unclear':
                return _recover(host, key, clock, state)
            _look_again(host, key, clock)
        while True:
            state = store.load(key)
            if state['result']:
                return state['result']
            try:
                pending = state['pending']
                if pending and pending['command']['kind'] == 'effect':
                    fresh = store.call_status(key, pending['call_id'])['status'] == store.UNSENT
                    return (_submit if fresh else _recover)(host, key, clock, state)
                (_register if _proposed(key, state) else _turn)(host, key, clock, state)
            except ScopedError as e:
                if e.code not in RACED:
                    raise
    except REFUSED as e:
        state = store.load(key)
        _give_back(host, key, state, e)
        return _refusal(e, state['spec'], state)


def _look_again(host, key, clock):
    """每次调用只看一次。没有新消息就什么也不写。"""
    state = store.load(key)
    pending, status = state['pending'], (state['result'] or {}).get('status')
    try:
        if status == 'held' and not any(c['kind'] == 'effect' and c['event'] for c in store.calls(key)):   # 效果只办一次
            fn = getattr(host, 'scoped_events', None)
            events = fn(state['spec']['request_id']) if callable(fn) else None
            check(events is None or isinstance(events, (list, tuple)) and all(isinstance(e, str) and e for e in events),
                  'bad_events', '须为一组事件号', 'host.scoped_events')
            if events or state['result']['reason'] == 'duplicate_escalation':       # 后者先看原上报是否已撤回
                _step(host, key, clock, None, state['rev'], events=events or ())
        elif status == 'waiting' and pending['command']['kind'] != 'user' and callable(getattr(host, 'lookup', None)):
            _turn(host, key, clock, state)
    except _Asleep:
        pass
    except ScopedError as e:
        if e.code not in RACED:
            raise


def _turn(host, key, clock, state):
    """没有待办就取下一条指令；有待办就派发一次并收件。"""
    pending, untold = state['pending'], not any(c['event'] for c in store.calls(key))
    if not pending:
        if untold:
            _check_sources(host, state)
        return _step(host, key, clock, None, state['rev'])
    call = store.call_status(key, pending['call_id'])
    shown, absent, before = _projection(key, state), None, 0
    if call['status'] != store.UNSENT:
        raw, took = _timed(callback(host, 'lookup')(pending['call_id'], state['spec']['request_id']))
        before = _unsaved(key, clock, pending, took)
        if isinstance(raw, dict) and raw.get('status') in (store.UNSENT, store.UNCONFIRMED):
            gone = dict(status=store.UNSENT, call_id=pending['call_id'])
            if raw == dict(gone, sender=EXITED):
                absent = gone                       # 补发原指令，登记和用量不变
            raw = None                              # 否则原发送者可能随后发出，不补发
    if call['status'] == store.UNSENT or absent:
        if untold:                                  # 登记之后可能退出过，来源也可能变了
            _check_sources(host, state)
        # 先确认有回调再领取，否则会留下一条没人发送的调用
        if shown and callable(getattr(host, 'scoped_model', None)):
            send, given = host.scoped_model, deepcopy(shown)
        else:
            send, given = callback(host, 'dispatch'), state['context']
        instruction = _patient(store.claim, key, pending['call_id'], call['sends'], absent, clock.now())
        began, before = clock.now(), 0
        raw = send(instruction, given)
        if pending['command']['kind'] == 'user':
            clock.skip(began)
    if raw is None:                                 # 已经挂起过的，原回报照旧
        return None if state['result'] else _step(host, key, clock, None, state['rev'])
    _receive(host, key, clock, pending, raw, shown, before)


def _timed(raw):
    """lookup 交回的内容拆成 (原内容, 宿主实测的派发用时)。没有给时按 0。"""
    if not isinstance(raw, dict) or 'elapsed_ms' not in raw:
        return raw, 0
    took = raw['elapsed_ms']
    check(type(took) is int and took >= 0, 'bad_event', '派发用时须为非负整数毫秒', 'host.lookup/elapsed_ms')
    return {k: v for k, v in raw.items() if k != 'elapsed_ms'}, took


def _unsaved(key, clock, pending, took):
    """原派发中没有存下的用时，规则见文件开头。mark 之后的时间由本进程自己计。"""
    at = store.claimed_at(key, pending['call_id']) if took and pending['command']['kind'] != 'user' else None
    return 0 if at is None else max(0, min(took, clock.mark - at))


def _reported_time(host, key, clock, state):
    """续接交回只读回报时，向宿主查原派发的用时。续接信封里没有这一项。查不到不妨碍收件。"""
    pending, fn = state['pending'], getattr(host, 'lookup', None)
    if pending['command']['kind'] == 'user' or not callable(fn):
        return 0
    try:
        raw = fn(pending['call_id'], state['spec']['request_id'])
    except HOST_FAULTS:
        return 0
    return _unsaved(key, clock, pending, _timed(raw)[1])


def _projection(key, state):
    """当前 MODEL 待办的授权投影，其他待办为 None。由已存内容算出，重启后与派发时相同。"""
    if state['pending']['command']['kind'] != 'model':
        return None
    view, calls, asked = store.load_view(key), store.calls(key), store.asked(key)
    check(store.load(key)['rev'] == state['rev'], 'rev_conflict', '读取期间进度已变')
    return protocol.project_model(state, view, calls, bool(asked) and asked['remaining'] <= 0)      # 同 scoped_select 的 exhausted


def _receive(host, key, clock, pending, raw, shown=None, before=0):
    """收下一次回报。shown 是 MODEL 待办的投影，答复据此核对，续接时也要给。before 是原派发没有存下的用时。"""
    kind = pending['command']['kind']

    def take(event):
        note = None
        if raw.get('schema') != protocol.RAW and event != raw:      # 留下原件的摘要，见 _delivered
            note = dict(kind='delivery', frame_id=pending['frame_id'], reason='rewritten', refs=[raw['event_id'], fingerprint(raw)])
        _step(host, key, clock, event, note=note, before=before)
    try:
        take(protocol.read_reply(pending, raw, shown))
    except REFUSED as e:
        if kind == 'model' and e.code in BAD_REPLY:
            return take(protocol.refused_event(pending, e))
        if kind == 'user' and e.code != 'store_busy' and getattr(e, 'status', '') != 'stale' and not store.load(key)['result']:
            _step(host, key, clock, None, pending['rev'])     # 裁决无效，原票据继续有效
        raise


def _step(host, key, clock, event, rev=None, note=None, events=(), before=0):
    """一笔事务里走一步。event 为空时用 transact：起步，把没有即时答复的待办挂起，或再看一次 held 请求（凭 events，或原上报已撤回）。"""
    calls, now, budget = store.calls(key), clock.now(), _budget(host)
    spent = max(0, now - clock.mark) + before

    def fn(state, work):
        again = event is None and (state['result'] or {}).get('status') == 'held'
        if event is not None or not state['pending']:         # 挂起不能改动用量
            state['usage']['elapsed_ms'] += spent
        fresh = [e for e in events if e not in work.s['seen_events']]
        unusable = _unusable(state, calls)
        dropped = _flags(fresh, DROP) if unusable == 'child_unusable' else []
        repair = _flags(fresh, REPAIR) if unusable and not dropped else []
        top = state['stack'][-1]['frame_id'] if state['stack'] else None
        if events and not fresh:
            raise _Asleep
        out = advance(state, work.view, event, work, fresh)
        if repair:
            out['audit'].insert(0, dict(kind='wake', frame_id=top, reason='format_repair', refs=repair))
        elif again and not dropped and not any((a['kind'], a['frame_id']) == ('wake', top) and a['reason'] in ('woken', 'released')
                                               for a in out['audit']):
            raise _Asleep
        out = _admit(state, _approved(out, work), work, calls, budget)
        return dict(out, audit=out['audit'] + [note]) if note else out
    if event is None:
        _patient(store.transact, key, rev, fn)
    else:
        _patient(store.receive, key, event, fn)
    clock.mark = max(clock.mark, now)


def _flags(events, name):
    return [e for e in events if e == name or e.startswith(name + ':')]


def _unusable(state, calls):
    """停因是栈顶帧的模型答复不能采用时返回停因，否则为 None。原帧和原问题都还在，advance 可以原地重问。"""
    last, reason = calls[-1] if calls else {}, (state['result'] or {}).get('reason')
    if reason in ('root_failed', 'child_unusable') and last.get('kind') == 'model' and last['event'] and \
            last['frame_id'] == state['stack'][-1]['frame_id'] and last['event']['reply']['data'].get('code') == 'bad_reply':
        return reason
    return None


def _budget(host):
    fn = getattr(host, 'scoped_budget', None)
    got = fn() if callable(fn) else None
    check(got is None or isinstance(got, dict) and isinstance(got.get('limits'), dict), 'bad_budget',
          '须为 {limits, totals}', 'host.scoped_budget')
    return got


def _admit(before, out, work, calls, budget):
    """advance 交出的新指令在登记前核白名单和累计用量。不能发就在同一步改成停点，答复仍然收下。"""
    state = out['state']
    pending = state['pending']
    if not pending or pending == before['pending']:
        return out
    try:
        check_command(state, pending['command'])
        status, reason = 'limit', None
    except EffectError as e:
        status, reason = e.status, e.code
    if not reason:
        charge = store.quote(work, state, pending['command'])['charge']
        over = meter_request(calls, before, charge, budget)['over']
        if not over:
            return out
        reason = 'limit:' + ','.join(over)
    state.update(pending=None, usage=deepcopy(before['usage']))
    state['stack'][-1]['status'] = 'held' if status == 'held' else 'ready'
    state['result'] = protocol.make_result(state['spec'], state, status, reason)
    stop = dict(kind='stop', frame_id=pending['frame_id'], reason=reason, refs=[pending['call_id']])
    return dict(state=state, audit=[a for a in out['audit'] if a['kind'] != 'instruction'] + [stop])


# 正式效果 ---------------------------------------------------------------
def _approved(out, work):
    """根事项的批次已由正式流程核准：不再问模型，直接交宿主复核原批次。只是沿用旧判断的不算，仍停在 requires_effect_review
    （同一读点上先咨询、后执行或发布的除外，由 advance 直接给出提案，见 scoped_select 的 settle）。"""
    state = out['state']
    spec, item = state['spec'], work.s['items'].get(state['spec']['root']['target']) or {}
    if spec['kind'] != 'execute_one' or (state['result'] or {}).get('reason') != 'requires_effect_review' or \
            len(state['stack']) != 1 or not work.approved(item):
        return out
    state['result'], state['stack'][0]['status'] = None, 'ready'
    note = dict(kind='reply', frame_id=state['stack'][0]['frame_id'], reason='root_approved', refs=[item['id']])
    return dict(out, audit=[a for a in out['audit'] if a['kind'] != 'stop'] + [note])


def _proposed(key, state):
    """正式请求的根帧刚给出提案，或根事项早已核准，还没有登记效果。只读请求不会走到这里。"""
    return 'grant_id' in state['spec'] and not state['pending'] and not state['result'] and any(
        a['kind'] == 'reply' and a['reason'] in ('root_proposed', 'root_approved') for a in store.history(key)[-1]['audit'])


def _register(host, key, clock, state):
    """复核提案并登记为唯一的效果待办。先确认提交和恢复都有回调，否则登记后没有出路。没有登记成时提案不变。"""
    kind, history = state['spec']['kind'], store.history(key)
    needed = ['guard', 'review', 'commit', 'reconcile', 'recover', 'scoped_records']
    for name in needed + ['published', 'mutex'] * (kind == 'execute_one'):
        if not callable(getattr(host, name, None)):
            raise EffectBlocked('mutex_missing' if name == 'mutex' else 'host_callback_missing', 'host.' + name,
                                '宿主没有提供该回调，没有登记也没有提交')
    gaps = root_gaps(history) if kind == 'publish' else []           # 单批草案的缺口由 review_batch 核
    if gaps:
        raise EffectError('evidence_gap', 'history', '提案所引工具结果不完整：' + '；'.join(gaps), 'held')
    try:
        record = host.review(deepcopy(state), None)
    except REFUSED:
        raise
    except HOST_FAULTS as e:
        raise EffectError('review_refused', 'host.review', '宿主没有给出已核提案：' + str(e), 'held')
    ref = record.get('proposal_ref') if isinstance(record, dict) else None
    if not isinstance(ref, str) or _patient(store.keep, key)['evidence'].get(ref) != record:
        raise EffectError('unverified_proposal', 'host.scoped_records', '宿主没有交出刚复核的那份凭据', 'held')
    calls, now, budget = store.calls(key), clock.now(), _budget(host)
    spent = max(0, now - clock.mark)

    def fn(s, work):
        before = deepcopy(s)
        s['usage']['elapsed_ms'] += spent
        before['usage'] = deepcopy(s['usage'])
        effect, rev, frame = prepare_effect(s, work.view, ref), s['rev'] + 1, s['stack'][-1]['frame_id']
        s.update(rev=rev, pending=dict(schema='ocs.scoped.instruction/1', request_id=s['spec']['request_id'], rev=rev,
                                       frame_id=frame, call_id='c{}'.format(rev), command=dict(kind='effect', data=effect)))
        audit = [dict(kind='instruction', frame_id=frame, reason='effect', refs=[s['pending']['call_id'], ref])]
        take_back(work, s)
        return _admit(before, dict(state=s, audit=audit), work, calls, budget)
    _patient(store.transact, key, state['rev'], fn)
    clock.mark = max(clock.mark, now)


class _Once(object):
    """交给 commit_once 的宿主，只多记一件事：host.commit 有没有被调用过。"""

    def __init__(self, host):
        self._host, self.sent = host, False

    def __getattr__(self, name):
        return getattr(self._host, name)

    def commit(self, effect, context):
        self.sent = True
        return self._host.commit(effect, context)


def _submit(host, key, clock, state):
    """领取唯一的发送权，然后只提交一次。host.commit 调用之后出的错都不能报成没有生效。"""
    pending, once = state['pending'], _Once(host)
    _patient(store.claim, key, pending['call_id'])
    try:
        out = commit_once(once, state, pending['command']['data'], store.call_status(key, pending['call_id']))
    except EffectError as e:                        # Unverified 由 _conclude 挂起，其余确定没有生效
        out = e
    except HOST_FAULTS as e:
        if once.sent:
            return _unclear(key, state, getattr(e, 'code', type(e).__name__))
        out = EffectError('review_refused', 'host', '提交前的核对没有完成，没有提交：{}'.format(e), 'held')
    return _conclude(host, key, clock, state, out)


def _recover(host, key, clock, state, mode='resume', wake=None):
    """核一次原提交，不重新登记。wake 是唤醒用的事件，只记摘要以便认出重送。

    原发送者还在时只核对，不续办，也不采信“没有生效”：它可能随后提交，或把自己的失败当成最终结论收件。
    是否退出须在核对之前问。先核对再问，它可能恰在两者之间提交并退出。
    """
    got, exited = store.reconcile(host, key), _sender_exited(host, state)
    try:
        out = recover_effect(host, got.commit_ref or effect_ref(got.effect), mode if exited else 'verify')
    except Unverified as e:
        out = e
    except EffectError as e:
        if not exited:
            return _unclear(key, state, 'sender_unconfirmed')
        out = e
    except HOST_FAULTS as e:
        return _unclear(key, state, getattr(e, 'code', type(e).__name__))
    return _conclude(host, key, clock, state, out, wake)


def _adjudicate(host, key, clock, state, event):
    """人工定论。答复里只有引用，正文只取自宿主，来源由宿主担保。任何拒绝原样上抛，不收件，也不当作没有生效。"""
    ref, data = effect_ref(state['pending']['command']['data']), event['reply']['data']
    check(data['commit_ref'] == ref, 'wrong_verdict', '结论不是当前待办的提交', 'resume/event/reply/data/commit_ref')
    try:
        got = callback(host, 'scoped_records')(deepcopy(state), deepcopy(event))
    except HOST_FAULTS as e:
        if isinstance(e, ScopedError):
            raise
        raise ScopedError('records_refused', '宿主没有交出记录：' + str(e), 'host.scoped_records')
    rows = (got.get('evidence') if isinstance(got, dict) else None) or {}
    check(isinstance(rows, dict) and set(rows) <= {data['verdict_ref']}, 'record_refused', '不是本次结论引用的记录', 'host.scoped_records')
    check(rows, 'record_missing', '宿主没有给出核证过的结论', 'host.scoped_records')
    record = rows[data['verdict_ref']]
    check(isinstance(record, dict) and record.get('verdict_ref') == data['verdict_ref'], 'bad_verdict', '编号与内容不符',
          'host.scoped_records')
    if not _sender_exited(host, state):
        return _unclear(key, state, 'sender_unconfirmed')
    try:
        out = conclude_effect(host, ref, record)
    except REFUSED:
        raise
    except HOST_FAULTS as e:                        # 可能已办到一半，再送同一结论会接着办
        return _unclear(key, state, getattr(e, 'code', type(e).__name__))
    if out['status'] == 'unclear':
        return _unclear(key, state, 'left_to_formal' if record['conclusion'] == 'formal' else 'receipt_unclear')
    return _conclude(host, key, clock, state, out, event)


def _sender_exited(host, state):
    call_id, fn = state['pending']['call_id'], getattr(host, 'lookup', None)
    try:
        got = fn(call_id, state['spec']['request_id']) if callable(fn) else None
    except HOST_FAULTS:
        return False
    return isinstance(got, dict) and got.get('call_id') == call_id and got.get('sender') == EXITED


def _conclude(host, key, clock, state, out, wake=None):
    """有结论就收件并结束，仍不明则保留原待办。回执收不下时也按不明处理，下次再核。"""
    pending, now = state['pending'], clock.now()
    spent = max(0, now - clock.mark)
    note = [dict(kind='delivery', frame_id=pending['frame_id'], reason='wake', refs=[wake['event_id'], fingerprint(wake)])] \
        if wake else []
    try:
        event = effect_event(pending, out)
        answer = None if isinstance(out, EffectError) else _effect_answer(host, state, out)
        why = _unused(host, state, out)

        def fn(s, work):
            s['usage']['elapsed_ms'] += spent
            unused = _released(s, work, why) if why else []
            done = finish_effect(s, event, answer, getattr(out, 'status', 'rejected'))
            return dict(done, audit=done['audit'] + unused + note)
        _patient(store.receive, key, event, fn)
    except REFUSED as e:
        return _unclear(key, state, e.code)
    clock.mark = max(clock.mark, now)
    return store.load(key)['result']


def _effect_answer(host, state, receipt):
    """宿主的执行说明。execute_one 拿不到时照实注明，不能让人以为没有待决选择。"""
    fn, answer = getattr(host, 'effect_answer', None), None
    if callable(fn):
        try:
            answer = protocol.shape('answer', fn(deepcopy(state['pending']['command']['data'])))
        except HOST_FAULTS:
            pass
    if answer is None and state['spec']['kind'] == 'execute_one':
        answer = dict(summary='已取得正式回执：{}。'.format(receipt['status']), values={}, evidence=[receipt['receipt_ref']],
                      costs=[], unresolved=['宿主没有给出执行说明，待决选择和未完成步骤须另查正式局面'])
    return answer


def _unclear(key, state, why):
    """补上 unclear 的回报，待办和 rev 不变。已挂起过的不再写库。why 是本次没有核清的错误码，只随本次返回，不改已存的回报。"""
    ref = effect_ref(state['pending']['command']['data'])
    try:
        if not store.load(key)['result']:
            _patient(store.transact, key, state['rev'], lambda s, work: suspend_effect(s, ref))
    except REFUSED:
        pass                                        # 存不下也不能报成拒绝。另一方已结束它时，下面取到的是原结果
    now = store.load(key)
    out = now['result'] or protocol.make_result(now['spec'], now, 'unclear', 'effect_unclear', 'ticket-{}'.format(now['rev']), ref)
    if out['status'] != 'unclear' or why == 'receipt_unclear':
        return out
    return dict(out, reason=out['reason'] + ' ' + why)
