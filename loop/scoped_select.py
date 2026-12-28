"""Internal target selection on an already isolated Scheduler, and the D-side step built on it.

The host owns the scope, verifies the dependency edge and supplies a native
Scheduler projection with its own Ledger. This is not a public run/commit API.

advance(state, view, event, work) is the only exit of the D side. See its docstring.
admit_one(host, point, proposal_ref, grant_id) is the one function here that works on the formal scheduler.
check_sources(s, root) tells before the first question whether admission would refuse the sources. It only reads.
check_ahead(s, root) does the same for what the formal flow has to settle before this item.
"""
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

from ledger import canon
from scheduler import RANK, RULINGS, Refused, Scheduler, level_of
from scoped_basis import (basis_refs, register_basis, resume_basis, resume_released, set_state, trace_question,
                          wake_frames)
from scoped_frames import (REFUSALS, ROUTES, FrameError, FrameNotImplemented, _return, check_stack, drop_child, plan_answer,
                           reduce_event, reuse_return, unregistered)
from scoped_store import _view, quote

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))
from planning.order import sequence  # noqa: E402

PLAN_LEVELS = ('L4', 'ORG', 'L3', 'L2')


class TargetError(ValueError):
    """The target cannot be dispatched. code is stable, detail is for people, missing lists targets to be granted."""

    def __init__(self, code, detail='', missing=()):
        super().__init__(code + (': ' + detail if detail else ''))
        self.code, self.detail, self.missing = code, detail, list(missing)


def granted(allow, name):
    """Whitelist entries. Anything that is not a list grants nothing."""
    got = allow.get(name) if isinstance(allow, dict) else None
    return got if isinstance(got, (list, tuple)) else ()


def check_plan(work, level, key):
    """Raise unless key is a plan of this level that the original loop could still plan now."""
    state = work.s
    if key not in state['plans']:
        raise TargetError('unknown_plan', key)
    if key in work.required():
        return
    turn, name = state['clock']['turn'], key[len(level) + 1:]
    if level == 'L3' and name:
        raise TargetError('plan_expired', '{} 的方向已不在当前方向表'.format(key))
    if level == 'L2' and name.isdigit():
        if int(name) < turn:
            raise TargetError('plan_expired', '{} 早于当前第 {} 回合'.format(key, turn))
        if int(name) > turn:
            raise TargetError('plan_not_current', '{} 晚于当前第 {} 回合'.format(key, turn))
        raise TargetError('turn_order_unknown', '先手未定，不能排 ' + key)
    raise TargetError('unknown_plan', key)


def check_item(work, level, key, allow):
    """Raise unless key is an item of this level that item_step may turn into a question or a tool call."""
    item = work.s['items'].get(key)
    if not item or item.get('id') != key:
        raise TargetError('unknown_item', key)
    actual = item.get('level', 'L0')
    if actual != level:
        raise TargetError('level_conflict', '{} 属于 {}，不是 {}'.format(key, actual, level))
    if item.get('cleared'):
        raise TargetError('requires_effect_review', key)
    if item.get('needs') == 'tool' and item.get('tool') not in granted(allow, 'tools'):
        raise TargetError('tool_out_of_scope', str(item.get('tool')))
    if not work.item_ready(item):
        window, sop = item.get('sop'), work.s['clock']['sop']
        if item['status'] == 'expired' or item['status'] in ('ready', 'active') and window[1] < sop:
            raise TargetError('item_expired', '{} 的办理时段 {} 已过'.format(key, window))
        raise TargetError('item_not_ready', '{} status={} sop={} now={} held={}'.format(
            key, item['status'], window, sop, item.get('held')))


def parent_gaps(work, level, key):
    """Direct parent plans the original loop would not count as settled. Read-only.

    Usable parents are not listed; the native instruction already cites their versions in plan_refs.
    """
    plans = work.s['plans']
    # Items hang under the current turn plan, as in Scheduler.model.
    keys = work.parents(key if level in PLAN_LEVELS else 'L1')
    found = [(k, plans.get(k) or dict(status='missing', version=0)) for k in keys]
    return [dict(key=k, status=p['status'], version=p['version']) for k, p in found
            if p['status'] not in ('valid', 'waived')]


def select_target(work, task, allow):
    """Return the original scheduler's instruction (or its normal None result).

    Do not use next() here: it consumes the global agenda and owns open.
    Never turn a previously cleared batch into an action by reading it.
    Refusals raise TargetError before anything in work changes. A missing or stale direct parent does not
    redirect the call: the instruction carries it in parent_gaps, for the caller to ask for or report.
    """
    state = work.s
    if (not state or state.get('scope_kind') != 'scoped'
            or state.get('permission') != 'plan_only' or state.get('open') is not None):
        raise TargetError('isolated_scheduler_required')
    task = task if isinstance(task, dict) else {}
    level, key = task.get('level'), task.get('target')
    if not isinstance(key, str) or not key:
        raise TargetError('target_missing', '任务没有写明 target')
    if level not in RANK:
        raise TargetError('unknown_level', str(level))
    if level not in granted(allow, 'levels') or key not in granted(allow, 'targets'):
        raise TargetError('scope_expansion', '{} {}'.format(level, key))
    known = level_of(key) if key in state['plans'] or key not in state['items'] else None
    if known in PLAN_LEVELS and known != level:
        raise TargetError('level_conflict', '{} 属于 {}，不是 {}'.format(key, known, level))
    if level in PLAN_LEVELS:
        if key in state['items'] and key not in state['plans']:
            raise TargetError('level_conflict', '{} 是事项，不是 {} 计划'.format(key, level))
        check_plan(work, level, key)
        step = work.planning(key)
    else:
        check_item(work, level, key, allow)
        step = work.item_step(state['items'][key])
    if step and step['kind'] != 'TOOL':
        gaps = parent_gaps(work, level, key)
        if gaps:
            step['parent_gaps'] = gaps
    return step


# Request scope ------------------------------------------------------------
def target_level(work, key):
    """Level the native state gives this target, or None when it is neither a plan nor an item."""
    if key in work.s['plans']:
        return level_of(key)
    item = work.s['items'].get(key)
    return item.get('level', 'L0') if item else None


def scope_edges(work, allow, dependencies, key):
    """Targets key may be solved through: host-verified edges, minus everything not granted or not downward.

    None means the host did not verify the dependencies of key, which is not the same as having none.
    """
    edges = dependencies.get(key) if isinstance(dependencies, dict) else None
    if not isinstance(edges, (list, tuple)):
        return None
    levels, targets, above = granted(allow, 'levels'), granted(allow, 'targets'), target_level(work, key)
    found = {k: target_level(work, k) for k in edges if k in targets and k != key}
    return sorted((k for k, v in found.items() if v in RANK and v in levels and above in RANK
                   and RANK.index(v) >= RANK.index(above)), key=lambda k: (RANK.index(found[k]), k))


def request_scope(work, root, allow, dependencies):
    """The whitelist cut down to what root really depends on. Same input, same order. Read-only.

    A granted target that root does not reach is not part of this request, whatever its priority.
    """
    level, key = root['level'], root['target']
    if level not in granted(allow, 'levels') or key not in granted(allow, 'targets'):
        raise TargetError('scope_expansion', '{} {}'.format(level, key))
    levels, queue = {key: level}, [key]
    while queue:
        for child in scope_edges(work, allow, dependencies, queue.pop()) or ():
            if child not in levels:
                levels[child] = target_level(work, child)
                queue.append(child)
    rank = lambda k: (RANK.index(levels[k]) if levels[k] in RANK else len(RANK), k)
    return dict(levels=[v for v in RANK if v in levels.values()], targets=sorted(levels, key=rank),
                tools=sorted(set(granted(allow, 'tools'))))


def joint_gaps(work, spec):
    """L3 plans that publishing this root would rewrite as well, but that the request may not touch. Read-only.

    With l3_round all directions are one question and one publication, so a single one cannot be published.
    Consulting on one direction is fine: nothing it returns is published.
    """
    if spec.get('kind') != 'publish' or spec['root']['level'] != 'L3' or not work.s.get('l3_round'):
        return []
    return [k for k in work.required() if level_of(k) == 'L3' and k not in granted(spec['allow'], 'targets')]


def compare_candidates(work, actions, available=None):
    """planning.order.sequence at the clock of this scheduler, with every branch compared. No ranking of our own."""
    return sequence(actions, work.s['clock'], available, compare=True)


def select_current(state, view, work):
    """Dispatch the top frame of a scoped State, and nothing else. This replaces Scheduler.next for a request.

    Returns None without touching work once the request has a result or its root frame is gone. A None from
    select_target on a live frame keeps its native meaning; the caller tells them apart by state.
    Every frame below the root must hang on an edge of view['dependencies'] inside the granted scope.
    """
    stack, spec = state['stack'], state['spec']
    if state.get('result') is not None or not stack:
        return None
    if state.get('pending') is not None:
        raise TargetError('pending_exists', state['pending'].get('call_id', ''))
    if stack[0]['task'] != spec['root']:
        raise TargetError('root_mismatch', str(stack[0]['task'].get('target')))
    allow = spec['allow']
    scope = request_scope(work, spec['root'], allow, view['dependencies'])
    gaps = joint_gaps(work, spec)
    if gaps:
        raise TargetError('scope_expansion', '联合 L3 须一并发布，还缺授权：' + '、'.join(gaps), gaps)
    for upper, lower in zip(stack, stack[1:]):
        parent, child = upper['task']['target'], lower['task']['target']
        if child not in granted(allow, 'targets') or lower['task']['level'] not in granted(allow, 'levels'):
            raise TargetError('scope_expansion', '{} {}'.format(lower['task']['level'], child))
        edges = scope_edges(work, allow, view['dependencies'], parent)
        if edges is None:
            raise TargetError('dependency_unknown', parent)
        if child not in edges:
            raise TargetError('dependency_not_allowed', '{} -> {}'.format(parent, child))
    return select_target(work, stack[-1]['task'], scope)


# One step of a request ------------------------------------------------------
READ_ONLY = ('query', 'consult')
# Refusals of select_current that are mistakes of the caller. The others end or suspend the request.
MISUSE = ('isolated_scheduler_required', 'pending_exists', 'root_mismatch')
HELD = ('item_not_ready', 'requires_effect_review')
# Held results that a retry treats by their reason: the call itself failed, or the same look would find the same thing.
CALL_FAILED = ('root_failed', 'dialog_failed', 'child_unusable')
# reuse_unverified is only found in requests saved before the question was asked again instead, see _Turn.again.
# Event id by which the host gives up a child whose reply was unusable, optionally with a :suffix.
DROP = 'host:child-failed'
SETTLED = ('requires_effect_review', 'reuse_unverified', 'no_convergence')


def advance(state, view, event, work, events=()):
    """Take one event into a scoped State and return Transition={state, audit}, for scoped_store to save.

    event=None starts a request, retries a held one, or, when a command is still out, reports that no reply came:
    the State then keeps its rev and pending command and only gains a waiting Result.
    Otherwise rev grows by one and the State has exactly one of
      pending   one external command, not sent yet
      result    a stop: completed, held, limit or rejected. Only completed has an empty stack
      neither   the root of publish or execute_one has a proposal (audit reason root_proposed). L-E goes on from here.
                It may rest on the answer of an earlier consult, see _Turn.settle
    events are ids of outside events the host has verified, never text of a model. They only go with the retry of a
    held request, where the native wake compares them with what each frame waits for. Changed facts must be in
    work.s['facts'] and view before the call, inside the same transaction. A retry whose condition is not met stays
    held with the same reason and asks nobody.
    A frame held as duplicate_escalation also goes on, without any event, once the original escalation was withdrawn.
    child_unusable holds a child whose model reply could not be used. A retry asks that child the same question again.
    With the event DROP the child is popped instead, and its parent goes on as after child_failed.
    An exception means the event was not accepted. work may be half changed then, so the transaction must be undone.
    The only gate is the native one behind select_target. Replies are booked by the native on_model, once per call.
    """
    status = (state['result'] or {}).get('status')
    if status not in (None, 'waiting', 'held'):
        raise TargetError('request_finished', status)
    if events and (event is not None or status != 'held'):
        raise TargetError('events_not_expected', status or '')
    if event is None and state['pending']:
        return _suspend(state)
    turn = _Turn(state, view, work)
    if event is not None:
        turn.receive(event)
    else:
        if not state['stack']:
            raise TargetError('request_finished')
        check_stack(state)
        if status:
            turn.retry(state['result']['reason'], events)
        else:
            turn.select()
    return dict(state=turn.state, audit=turn.audit)


def _result(state, status, reason, answer=None, resume_ref=None):
    return dict(schema='ocs.scoped.result/1', request_id=state['spec']['request_id'], rev=state['rev'], status=status,
                reason=reason, usage=dict(state['usage']), answer=deepcopy(answer), resume_ref=resume_ref,
                commit_ref=None)


def _entry(kind, frame_id, reason, refs=()):
    refs = [str(r) for r in refs if r not in (None, '')]
    return dict(kind=kind, frame_id=frame_id, reason=reason, refs=sorted(set(refs), key=refs.index))


def _coded(e):
    """scoped_basis reports 'code detail' as a plain ValueError."""
    code, _, detail = str(e).partition(' ')
    return TargetError(code, detail)


def _suspend(state):
    """The command is out and unanswered. Same rev, same command, same answer when repeated."""
    pending = state['pending']
    command = pending['command']
    if command['kind'] == 'effect':
        raise FrameNotImplemented('suspended effect', 'L-E')
    reason = command['data']['reason'] if command['kind'] == 'user' else 'awaiting_' + command['kind']
    ticket = 'ticket-{}'.format(state['rev'])
    out = dict(deepcopy(state), result=_result(state, 'waiting', reason, resume_ref=ticket))
    return dict(state=out, audit=[_entry('stop', pending['frame_id'], 'waiting', [pending['call_id'], ticket])])


class _Turn:
    """The next State under construction.

    work.s['scoped_asked'] keeps the native instruction behind the command that is out, because the reply must be
    booked against exactly that question. It is saved with work, so a restart does not lose it.
    work.s['scoped_again'] keeps, for each frame whose question is asked again (see again), the inputs it had then.
    """

    def __init__(self, state, view, work):
        self.old, self.view, self.work, self.audit = state, view, work, []
        self.state = deepcopy(state)
        self.state.update(rev=state['rev'] + 1, pending=None, result=None)
        self.kind, self.failed = state['spec']['kind'], None

    @property
    def top(self):
        return self.state['stack'][-1]

    def note(self, kind, reason, refs=(), frame_id=None):
        self.audit.append(_entry(kind, frame_id or self.top['frame_id'], reason, refs))

    def object(self, target):
        return self.work.s['plans'].get(target) or self.work.s['items'][target]

    # Exits
    def stop(self, status, reason, refs=()):
        if status == 'held':
            self.top['status'] = 'held'
        self.state['result'] = _result(self.state, status, reason)
        self.note('stop', reason, refs)

    def issue(self, kind, data, refs=()):
        """Hand out one command, or stop when it would exceed the budget. L-S charges it when it is saved."""
        command, rev = dict(kind=kind, data=deepcopy(data)), self.state['rev']
        got = quote(self.work, self.state, command)
        if got['over']:
            return self.stop('limit', 'limit:' + ','.join(got['over']), refs)
        self.top['status'] = 'waiting_input'
        self.state.update(usage=got['usage'], pending=dict(
            schema='ocs.scoped.instruction/1', request_id=self.state['spec']['request_id'], rev=rev,
            frame_id=self.top['frame_id'], call_id='c{}'.format(rev), command=command))
        self.note('instruction', kind, refs)

    def ask_model(self, refs):
        self.issue('model', dict(task=self.top['task'], basis_refs=refs), refs)

    def gaps(self, answer):
        """What the references of an answer leave open: those that only incomplete tool results support.

        A child answer needs no such list, project_basis treats its values as unknown. Nobody does that for a root.
        """
        out = []
        for ref in answer['evidence']:
            if ref in self.view['evidence']:
                continue
            found = [r for k, r in sorted(self.view['tool_results'].items()) if ref == k or ref in (r.get('evidence') or [])]
            if found and all(r.get('coverage') != 'complete' for r in found):
                for r in found:
                    out += ['{}: {}'.format(ref, r.get('coverage') or 'unknown')] + [str(g) for g in r.get('gaps') or []]
        return sorted(set(out), key=out.index)

    def leave(self, delta, answer, gaps=()):
        """The top frame ended with answer. Returns True when a parent has to go on."""
        frame_id = self.top['frame_id']
        if gaps and delta['reason'] != 'child_returned':     # a proposal is not in the State, so the audit says it too
            self.note('evidence_gap', 'incomplete_tool_result', gaps)
        self.state['stack'] = deepcopy(delta['stack'])
        if delta['reason'] == 'root_done':
            self.state['result'] = _result(self.state, 'completed', 'root_done', dict(
                delta['answer'], unresolved=delta['answer']['unresolved'] + [g for g in gaps if g not in
                                                                            delta['answer']['unresolved']]))
            self.note('stop', 'root_done', answer['evidence'], frame_id)
        return delta['reason'] == 'child_returned'

    def retry(self, reason, events):
        """A held request goes on only if the native wake released its top frame, or if nothing suspended it."""
        try:
            rows = wake_frames(self.work, self.old['stack'], events)
        except ValueError as e:
            raise _coded(e)
        for row in rows:
            self.note('wake', row['state'], [row['key']] + list((row['why'] or {}).get('events', [])), row['frame_id'])
        dropped = [e for e in events if e == DROP or e.startswith(DROP + ':')] if reason == 'child_unusable' else []
        if dropped:
            self.note('failed', 'child_failed: dropped by the host', dropped)
            self.state['stack'], self.failed = drop_child(self.old)['stack'], 'child_failed'
            return self.select()
        woke = [row['state'] for row in rows if row['frame_id'] == self.top['frame_id']]
        step = resume_released(self.work, self.old) if reason == 'duplicate_escalation' and woke != ['woken'] else None
        if step:
            self.note('wake', 'released', [step])
            return self.select()
        if reason in CALL_FAILED or woke == ['woken'] or woke == ['free'] and reason not in SETTLED:
            return self.select()
        self.stop('held', reason)

    # Receiving
    def receive(self, event):
        delta = reduce_event(self.old, self.view, event, self.work)
        kind, data, reason = event['reply']['kind'], event['reply']['data'], delta['reason']
        routing = delta['routing'] or {}
        self.top['status'] = 'ready'
        self.note('reply', reason, [event['event_id'], routing.get('escalation_id'), routing.get('request_ref')])
        if kind == 'failed':
            self.note('failed', '{}: {}'.format(data['code'], data['detail']), [event['call_id']])
        if kind in ('answer', 'solve', 'escalate', 'query'):
            self.asked = self.take()
        getattr(self, 'on_' + kind)(delta, data)

    def take(self):
        asked = self.work.s.get('scoped_asked') or {}
        if asked.get('frame_id') != self.top['frame_id'] or asked['instruction']['kind'] != 'MODEL':
            raise TargetError('instruction_missing', self.top['frame_id'])
        return asked['instruction']

    def book(self, reply, **kw):
        """Native bookkeeping of the model reply. The candidate the question was asked with counts as judged."""
        pending, target = self.old['pending'], self.asked['question']['target']
        step = '{}:{}'.format(pending['request_id'], pending['call_id'])
        candidate = self.object(target).get('candidate')
        if candidate is not None:
            reply = dict(reply, candidate=deepcopy(candidate))
        try:
            booked = resume_basis(self.work, pending, self.old['stack'][-1])['booked']
        except ValueError as e:
            raise _coded(e)
        if not booked:                                       # on_model writes more than the ledger, so never twice
            self.work.ledger.unpaid = step if self.asked['remaining'] <= 0 else None       # see ScopedLedger
            self.work.on_model(dict(self.asked, id=step), reply, **kw)
        self.work.s['scoped_asked'] = None
        self.note('ledger', 'already_booked' if booked else next(iter(reply)), [step])

    def book_wait(self, why, events=(), keep=False):
        """The question stays open. keep leaves the target usable: waiting inside a request does not void a plan."""
        q = self.asked['question']
        obj = self.object(q['target'])
        was = obj.get('status')
        self.book(dict(wait=dict(reason=why, wake=dict(facts=q['watch'], events=['answer:' + q['target']] + list(events)))))
        if keep:
            obj['status'] = was

    def exhausted(self):
        """The question was only asked to deliver a ruling, its budget being used up. Nothing but an answer can follow:
        the outcome of a further escalation or child could not be brought back to this frame."""
        if self.asked['remaining'] > 0:
            return False
        self.book_wait('question_budget')
        self.stop('limit', 'limit:question_budget')
        return True

    def on_solve(self, delta, data):
        if self.exhausted():
            return
        reason = delta['reason']
        self.book_wait(reason, keep=reason not in REFUSALS)
        if reason in REFUSALS:
            return self.stop(REFUSALS[reason], reason, [data['task']['target']])
        self.state['stack'] = delta['stack']
        self.select()

    def on_query(self, delta, data):
        if data['name'] not in granted(self.state['spec']['allow'], 'tools'):
            self.book_wait('tool_out_of_scope')
            return self.stop('rejected', 'tool_out_of_scope', [data['name']])
        self.issue('tool', data, [data['name']])

    def on_answer(self, delta, data):
        self.cited(data)
        if delta['reason'] == 'root_proposed':
            self.book_wait('root_proposed', keep=True)
        else:
            self.book(dict(answer=data))
        if self.leave(delta, data, self.gaps(data)):
            self.select()

    def cited(self, answer):
        """Every reference of an answer must be one the host has verified."""
        missing = sorted(set(answer['evidence']) - self.known())
        if missing:
            raise TargetError('unknown_evidence', '、'.join(missing), missing)

    def known(self):
        out = set(self.view['evidence']) | set(self.view['tool_results'])
        for r in self.view['tool_results'].values():
            out.update(r.get('evidence') or [])
        for f in self.state['stack']:
            for a in f['inputs'].values():
                out.update(a['evidence'])
        return out

    def on_observation(self, delta, data):
        refs = data['evidence'] or [r for r in [data['result_ref']] if r in self.view['tool_results']]
        native = (self.work.s.get('scoped_asked') or {}).get('instruction')
        if self.kind != 'query' and native and native['kind'] == 'MODEL':
            return self.ask_model(refs)                      # the same question goes on, no new decision
        if self.kind != 'query' and data['coverage'] != 'complete':
            return self.tool_failed(native, data['gaps'] or [data['coverage']])
        if self.kind != 'query':
            self.work.on_tool(native, dict(status='ok'))
        name = self.old['pending']['command']['data'].get('name', 'check')
        gaps = data['gaps'] or ([] if data['coverage'] == 'complete' else [data['result_ref'] + ': ' + data['coverage']])
        answer = dict(summary='{} 的结果见 {}，覆盖程度 {}。'.format(name, data['result_ref'], data['coverage']),
                      values=dict(coverage=data['coverage'], result_ref=data['result_ref']), evidence=refs, costs=[],
                      unresolved=gaps)
        if self.leave(_return(self.old, answer), answer):
            self.select()

    def tool_failed(self, native, defects):
        """A tool item without a full result becomes a question for the model, by the native rule."""
        self.work.on_tool(native, dict(status='failed', defects=defects))
        self.select()

    def on_failed(self, delta, data):
        reason = delta['reason']
        self.state['stack'] = deepcopy(delta['stack'])
        if reason == 'child_failed':
            self.failed = reason
            return self.select()                             # the native gate decides whether the parent may ask again
        if reason == 'ruling_unanswered':                    # same ticket, nothing registered again
            command = self.old['pending']['command']
            return self.issue(command['kind'], command['data'], [(delta['routing'] or {}).get('escalation_id')])
        if reason in ('root_failed', 'child_unusable') or self.kind == 'query':
            return self.stop('held', reason, [data['code']])
        native = (self.work.s.get('scoped_asked') or {}).get('instruction')
        if native and native['kind'] == 'TOOL':
            return self.tool_failed(native, [data['code']])
        self.ask_model(basis_refs(self.top, self.view))

    def on_record(self, delta, data):
        """The original of an escalation has arrived. The model has already said it and it is booked, so it goes on from there."""
        call_id, claim = unregistered(self.work, self.top['frame_id'])
        self.on_escalate(delta, claim, '{}:{}'.format(self.old['pending']['request_id'], call_id))

    def register_late(self, step, act):
        """act(ident) with the attempt of step standing for it, so the ledger gains no attempt and spends nothing.

        The ledger is shared. If someone has asked this question since, its status belongs to that attempt and stays.
        """
        book = self.work.ledger
        row = book.db.execute('select key from attempt where step=?', (step,)).fetchone()
        if not row:
            raise TargetError('claim_missing', step)
        ident = book.question(row['key'])['ident']
        key = book.resolve(ident)[0]
        was, last = book.question(key), book.combined_history(ident)['attempts'][-1]
        act(ident)
        if was and last['step'] != step:
            set_state(book, key, was['status'], was['wake'])
        self.note('ledger', 'already_booked', [step])

    def on_escalate(self, delta, data, late=None):
        """late is the step an escalation was booked under when its original could not be found, see on_record."""
        if not late and self.exhausted():
            return
        reason, routing = delta['reason'], delta['routing']
        options, eid = list(RULINGS), routing['escalation_id']
        if reason == 'duplicate_escalation':
            if late:
                self.register_late(late, lambda ident: self.work.ledger.set_wake(ident, dict(events=['ruling:' + eid])))
            else:
                self.book_wait(reason, ['ruling:' + eid])
            return self.stop(ROUTES[reason], reason, [eid])
        if reason == 'request_unavailable':
            self.book_wait(reason)
            options = []                                     # nothing is registered, so nothing can be ruled on
        else:
            change = self.view['evidence'][data['request_ref']]
            given = dict(change=change, allow=self.state['spec']['allow'], claim=data)
            reply = dict(escalate=change['request'])
            try:
                if late:
                    task = self.top['task']
                    reply['candidate'] = deepcopy(self.object(task['target']).get('candidate'))
                    self.register_late(late, lambda ident: self.work.escalate(
                        dict(question=dict(ident=ident, target=task['target'], level=task['level'])), reply, dict(step=late), **given))
                else:
                    self.book(reply, **given)
            except ValueError as e:
                if not str(e).startswith('pending_exists'):
                    raise
                if not late:
                    self.book_wait('pending_exists')
                p = self.work.s['pending']
                return self.stop('held', 'pending_exists', [p.get('escalation') or p.get('choice'), p.get('actor')])
            mine = [e['id'] for e in self.work.s['escalations'].values() if e['status'] == 'open' and
                    e.get('ticket') == data['escalation_id'] and e['source'] == self.top['task']['target'] and
                    not e.get('scoped_request')]
            if len(mine) != 1:
                raise TargetError('escalation_not_registered', data['escalation_id'])
            eid = mine[0]
            self.note('decider', routing['decider'], [self.work.s['escalations'][eid]['to'], eid])
            if routing['decider'] == 'opponent':
                options = []                                 # not ours to approve
        self.issue('user', dict(reason=reason, options=options), [eid, data['request_ref']])

    def on_plan(self, delta, data):
        """The player's own plan ends the frame that asked for it. Nothing is published and no version moves."""
        if self.leave(delta, plan_answer(self.view['evidence'][data['plan_ref']])):
            self.select()

    def on_ruling(self, delta, data):
        self.state['stack'] = delta['stack']
        if delta['reason'] == 'ruling_deferred':
            return self.stop('held', 'ruling_deferred', [delta['routing']['escalation_id']])
        self.select()

    # Selecting
    def select(self):
        """Ask the native scheduler about the top frame. Each further round has one frame less."""
        if self.kind == 'query':
            tool = self.state['spec']['tool']
            return self.issue('tool', tool, [tool['name']])
        for _ in range(len(self.state['stack'])):
            self.top['status'] = 'ready'
            if not self.once():
                return
        self.stop('held', 'no_convergence')

    def once(self):
        frame, target = self.top, self.top['task']['target']
        try:
            register_basis(self.work, frame, self.view)
        except ValueError as e:                              # the reply cannot be used, so it must not be saved
            raise _coded(e)
        obj = self.object(target)
        was, holds = deepcopy(obj), []
        self.work.hold = lambda *args: holds.append(args)     # booked in settle, unless the frame goes on after all
        try:
            seen = trace_question(self.work, lambda: select_current(self.state, self.view, self.work))
        except TargetError as e:
            if e.code in MISUSE:
                raise
            return self.stop('held' if e.code in HELD else 'rejected', self.failed or e.code, e.missing or [target])
        finally:
            del self.work.hold
        ins, gate = seen['instruction'], seen['gate']
        if seen['key']:
            frame['question_key'] = seen['key']
            self.note('gate', gate['grounds'] if gate['allow'] else gate['reason'] or 'no_new_basis', [seen['key']])
        if ins is None:
            return self.settle(obj, was, seen, holds)
        for gap in ins.get('parent_gaps', []):
            self.note('parent_gap', gap['status'], [gap['key']])
        if ins['kind'] == 'WAIT':
            have = [e for e in self.view['evidence'].values() if e.get('kind') == 'player_plan' and e['plan'] == target]
            if have:                                         # given earlier in this request, at the same read point
                answer = plan_answer(have[-1])
                self.note('reuse', 'player_plan', answer['evidence'])
                return self.leave(_return(self.state, answer), answer)
            return self.issue('user', dict(reason='plan_by_player', options=[]), [target])
        if ins['kind'] == 'TOOL':
            self.work.s['scoped_asked'] = dict(frame_id=frame['frame_id'], instruction=deepcopy(ins))
            args = obj.get('args') or dict(item=target)
            return self.issue('tool', dict(name=ins['tool'], args=args), [ins['tool']])
        self.put(ins)

    def put(self, ins):
        """Send a native MODEL instruction on the top frame."""
        frame = self.top
        self.work.s['scoped_asked'] = dict(frame_id=frame['frame_id'], instruction=deepcopy(ins))
        refs = basis_refs(frame, self.view)
        for ruling in ins['rulings']:
            refs += [r for r in ruling['answer'].get('evidence') or [] if r in self.view['evidence'] and r not in refs]
        self.ask_model(refs)

    def settle(self, obj, was, seen, holds=()):
        """The native step gave no instruction: it reused a decision, or it found nothing new and suspended.

        was is the object before that step, holds the arguments of the native hold, which has not been carried out yet.

        A formal effect needs its own check, not a memory, so a reused decision stops it. The one exception: a root that a consult has answered at this very
        read point goes on with that answer as if the model had given it now. It is only the basis of the proposal. Batch
        or plan, grant and evidence gaps are checked afterwards by L-E as for any other proposal.

        An answer whose references cannot be checked in this request is never passed on. The question is asked again
        instead, see again.
        """
        gate, frame = seen['gate'], self.top
        formal = self.kind not in READ_ONLY and len(self.state['stack']) == 1
        then = self.consulted(seen) if formal and not obj.get('cleared') and gate['reason'] == 'no_new_basis' else None
        if obj['status'] in ('hold', 'blocked') and then is None:
            inputs = (self.work.s.get('scoped_again') or {}).get(frame['frame_id'])
            if gate['reason'] == 'no_new_basis' and (
                    sorted(frame['inputs']) != inputs if inputs is not None else not formal and self.outdated(seen)):
                return self.again(obj, was, seen)
            for args in holds:
                self.work.hold(*args)
            if gate['reason'] == 'budget':
                return self.stop('limit', 'limit:question_budget')
            return self.stop('held', self.failed or gate['reason'])
        if obj.get('cleared') or formal and then is None:
            return self.stop('held', 'requires_effect_review')
        view = self.view
        if formal:                                           # the originals the answer cites are kept with the consult
            cited = set(gate['reuse']['answer']['evidence'])
            self.view = dict(view, **{box: dict({k: v for k, v in then[box].items() if k in cited or cited & set(
                v.get('evidence') or [])}, **view[box]) for box in ('evidence', 'tool_results')})
            obj.clear()                                      # values of its children may be all the gate has missed
            obj.update(was)
        obj['status'] = was['status']
        answer = gate['reuse'].get('answer')
        if answer is None:                                   # decided by the full loop before this request
            target = frame['task']['target']
            answer = dict(summary='{} 的依据没有变化，沿用第 {} 版结论。'.format(target, obj['version']),
                          values=dict(plan=target, version=obj['version'], proposal=gate['reuse'].get('proposal')),
                          evidence=basis_refs(frame, self.view), costs=[], unresolved=[])
        try:
            delta = reuse_return(self.state, self.view, answer, self.work)
        except FrameError as e:
            if e.code not in ('unknown_evidence', 'unverified_answer'):
                raise
            self.view = view
            return self.again(obj, was, seen, answer['evidence'])
        self.note('reuse', 'same_basis', answer['evidence'])
        if formal:                                           # the question now waits for the effect, as in on_answer
            q, step = seen['question'], self.state['spec']['request_id'] + ':reuse'
            self.work.ledger.wait(q['ident'], dict(facts=q['watch'], events=['answer:' + q['target']]), 'root_proposed',
                                  facts=q['facts'], level=q['level'], budget=q['budget'], watch=q['watch'], step=step)
            self.note('ledger', 'wait', [step])
            self.note('reply', delta['reason'], [step])
        return self.leave(delta, answer, self.gaps(answer))

    def again(self, obj, was, seen, refs=()):
        """Ask the model the question of the top frame although the gate knows an answer, because that answer cannot be
        checked here. It is a new decision: it counts against the question budget and the limits of the request, and the
        tools have to be asked anew. The old answer is not shown.

        A child may bring back values the ledger has seen before, which the gate does not count as new. The frame then
        goes on once for each child that has returned.
        """
        gate, frame = seen['gate'], self.top
        obj.clear()
        obj.update(was)
        if gate['remaining'] <= 0:
            return self.stop('limit', 'limit:question_budget', refs)
        level, target = frame['task']['level'], frame['task']['target']
        ins = self.work.model(level, target, gate, seen['question'], '原答复的依据在当前读点核实不了，重新判断')
        missing = parent_gaps(self.work, level, target)
        if missing:
            ins['parent_gaps'] = missing
        for gap in missing:
            self.note('parent_gap', gap['status'], [gap['key']])
        self.work.s['scoped_again'] = dict(self.work.s.get('scoped_again') or {}, **{frame['frame_id']: sorted(frame['inputs'])})
        self.note('reuse', 'unverified_asked_again', refs)
        self.put(ins)

    def outdated(self, seen):
        """True when the last answer to this question was given to a local request on another board, clock or rules.

        The gate missed only values that this request has not worked out yet, as those of children.
        """
        rows = self.work.ledger.attempts(seen['key'])
        if self.top['inputs'] or not (seen['gate']['reuse'] or {}).get('answer') or not rows or rows[-1]['outcome'] != 'accepted':
            return False
        row = self.work.db.execute('select state from scoped_request where request_id=?',
                                   ((rows[-1]['step'] or '').rpartition(':')[0],)).fetchone()
        return bool(row) and not self.same_point(json.loads(row['state'])['context'])

    def same_point(self, old):
        return all(old[k] == self.state['context'][k] for k in ('point', 'rules_rev', 'memory_seq'))

    def consulted(self, seen):
        """What the consult read that gave the known answer on this target, or None unless nothing has changed since.

        The gate only compares watched facts. A formal effect also needs the same board, clock, rules, memory, plan
        versions, item or plan and facts as the consult had. A later consult on this target that was given the same answer
        again, by the same gate, counts as well. The gate may also have missed the values of the children of the consult:
        they are not facts of the board, so they do not matter here.
        For publish the consult must have been on this very plan, and have seen every plan that is published with it.
        """
        rows, answer, s = self.work.ledger.attempts(seen['key']), (seen['gate']['reuse'] or {}).get('answer'), self.work.s
        if answer is None or not rows or rows[-1]['outcome'] != 'accepted' or rows[-1]['result'].get('answer') != answer:
            return None
        author, target = (rows[-1]['step'] or '').rpartition(':')[0], self.top['task']['target']
        plans = []
        if self.kind == 'publish':
            joint = s.get('l3_round') and level_of(target) == 'L3'
            plans = [target] + [k for k in self.work.required() if joint and level_of(k) == 'L3' and k != target]
        for row in self.work.db.execute('select request_id,spec,state from scoped_request order by rowid desc').fetchall():
            spec, state = json.loads(row['spec']), json.loads(row['state'])
            given = (state['result'] or {}).get('answer') or {}
            if spec['kind'] != 'consult' or plans and spec['root']['target'] != target or row['request_id'] != author and (
                    spec['root']['target'] != target or any(given.get(k) != answer[k] for k in ('summary', 'values', 'evidence'))):
                continue
            old, then = state['context'], _view(self.work.db, row['request_id'])
            if self.same_point(old) and \
                    all(s['plans'].get(k, {}).get('version') == v for k, v in old['plans'].items()) and \
                    all(s['facts'].get(k) == v for k, v in then['facts'].items()) and \
                    then['items'].get(target) == self.view['items'].get(target) and \
                    all(k in then['plans'] and _content(then['plans'][k]) == _content(self.view['plans'].get(k)) for k in plans):
                return then
        return None


def _content(plan):
    """A plan without the bookkeeping of the agenda: marking it for publication does not change what it says."""
    return {k: v for k, v in (plan or {}).items() if k not in ('status', 'held')}


# Admission of one formal batch -----------------------------------------------
# What a proposal without an instruction may say. Everything else in an EXECUTE is made by the native scheduler.
DRAFT = {'kind', 'mode', 'by', 'item', 'batch', 'snapshot', 'clock', 'report'}
BATCH_REPORT = {'batch', 'candidate', 'proposal', 'delegation', 'input'}


def admit_one(host, point, proposal_ref, grant_id):
    """Reuse or obtain the formal EXECUTE of one proposal. Never commits a batch, reserves a grant or calls next.

    Returns dict(status, reason, detail, instruction). instruction is the open formal EXECUTE when status is 'ready'
    (reason 'reused' or 'admitted') and None otherwise. The other statuses are those of a Result: rejected, held, stale.
    A refusal leaves the formal game as it was: no open, no ledger entry. Another open is always formal_busy.

    host.guard(action, point)            as for scoped_effects.commit_once
    host.proposal(proposal_ref)          the sealed record (scoped_effects.seal_proposal) the host has saved. Its content
        is a full EXECUTE from review_batch, or, while there is none, DRAFT without id. content.report holds what a native
        MODEL reply may add to the batch (BATCH_REPORT) and is used only if the item is not approved yet
    host.formal_runtime()                the Runtime of the formal game. Its run lock must be free, it is taken here
    host.check_grant(grant_id, ins)      raises ValueError if the grant does not cover ins. It must not reserve. For a new
        instruction it runs inside the open transaction, so it has to read through this same Runtime
    host.session_root                    optional, as for execute_one
    """
    import scoped_effects as fx         # it needs jsonschema, which the other functions here do not
    try:
        reason, ins = _admit(fx, host, point, proposal_ref, grant_id)
    except (fx.EffectError, Refused) as e:
        return dict(status=e.status, reason=e.code, detail=e.detail, instruction=None)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError) as e:
        return dict(status='held', reason='admission_failed', detail='{}: {}'.format(type(e).__name__, e), instruction=None)
    return dict(status='ready', reason=reason, detail='', instruction=deepcopy(ins))


def _admit(fx, host, point, ref, grant_id):
    guard, proposal, runtime, grant = [fx._callback(host, name) for name in
                                       ('guard', 'proposal', 'formal_runtime', 'check_grant')]
    fx.need(isinstance(ref, str) and fx.REF.match(ref), 'unverified_proposal', 'proposal_ref', '不是宿主签发的提案编号')
    record = deepcopy(proposal(ref))
    content = _draft(fx, record, point, ref, grant_id)
    read = record['read']
    fx._guard(guard, 'execute_one', point, read['caller'])

    def covered(ins):
        try:
            fx.need(grant(grant_id, deepcopy(ins)) is not False, 'grant_refused', 'grant_id', '授权不覆盖这条指令')
        except fx.EffectError:
            raise
        except (ValueError, KeyError, TypeError) as e:
            raise fx.EffectError('grant_refused', 'grant_id', str(e))

    rt = runtime()
    try:
        rt.book.lock()
    except ValueError as e:
        raise fx.EffectError('runtime_busy', 'runtime.lock', str(e), 'held')
    try:
        rt.sch.load()
        s = rt.sch.s
        fx.need(s, 'stale', 'runtime.state', '没有正式对局', 'stale')
        opened = s['open']
        fx.need(not opened or _same_batch(opened, content), 'formal_busy', 'runtime.open',
                '正式待办是 {}，不是这条批次'.format(opened and opened['id']))
        fx.need(read['open_id'] in (None, opened and opened['id']) and (opened or 'id' not in content), 'stale',
                'runtime.open', '正式待办已变化', 'stale')
        # An open that is ours is newer than the read point, so only the rest of the read point is compared
        now = dict(s, open=dict(id=read['open_id'], kind=(opened or {}).get('kind')))
        fx._match_formal(now, read)
        fx._live(rt, now, 'execute_one', getattr(host, 'session_root', None))
        if opened:
            item = s['items'].get(opened['item']) or {}
            fx.need(rt.sch.approved(item) and canon(item['batch']) == canon(opened['batch']) and rt.sch.item_ready(item),
                    'unverified_proposal', 'runtime.items', '批次未经正式核算或已不能办理')
            covered(opened)
            return 'reused', opened
        _synced(fx, rt.sch)
        report = dict(content.get('report') or {}, batch=content['batch'])
        report['input'] = dict(report.get('input') or {}, scoped=ref)
        return 'admitted', rt.sch.admit(content['item'], content['batch'], report, covered)
    finally:
        rt.book.unlock()


def _draft(fx, record, point, ref, grant_id):
    """Check the sealed record against the call and return its content. Limits, side and range stay with L-E."""
    fx._keys(record, fx.RECORD, 'proposal')
    fx.need(record['proposal_ref'] == ref and fx.seal_proposal(record) == record, 'unverified_proposal', 'proposal',
            '凭据摘要不符')
    fx.need(record['kind'] == 'execute_one', 'wrong_effect', 'proposal.kind', '不是单批执行的提案')
    fx._shape('context', record['read'])
    fx.need(isinstance(record['grant'], dict) and record['grant'].get('id') == grant_id, 'wrong_grant',
            'proposal.grant.id', '不是这份提案的授权')
    fx.need(record['read']['point'] == point, 'stale', 'point', '提案与当前读点不一致', 'stale')
    content = record['content']
    fx.need(isinstance(content, dict) and [content.get(k) for k in ('kind', 'mode', 'by')] == ['EXECUTE', 'batch', 'executor']
            and content.get('batch') and content.get('item'), 'wrong_effect', 'proposal.content', '只允许单个执行批次')
    fx.need('id' in content or set(content) <= DRAFT, 'unverified_proposal', 'proposal.content',
            '没有正式指令号的提案不能自带其他指令字段')
    fx.need(record['changes'] == [content['item']] == [record['target']], 'scope_expansion', 'proposal.changes',
            '批次不属于根目标')
    fx.need(content.get('snapshot') == point['snapshot'] and content.get('clock') == point['clock'], 'stale',
            'proposal.content', '批次起点或时钟不是当前读点', 'stale')
    report = content.get('report')
    fx.need(report is None or isinstance(report, dict) and set(report) <= BATCH_REPORT
            and canon(report.get('batch', content['batch'])) == canon(content['batch'])
            and isinstance(report.get('input') or {}, dict), 'invalid_report', 'proposal.content.report',
            '答复只收 ' + '、'.join(sorted(BATCH_REPORT)) + '，且批次须与提案相同')
    return content


def _same_batch(opened, content):
    """A full instruction must be the open one in every field. A draft must agree in all it says."""
    keys = set(content) - {'report'}
    return ('id' not in content or keys == set(opened)) and all(
        k in opened and canon(opened[k]) == canon(content[k]) for k in keys)


def check_sources(s, root):
    """The check of _admit, before anything is asked. s is the formal state read from the file, root the root task.

    Raises EffectError like _admit does. An EXECUTE that is already open for root is only reused, and _admit does not
    compare the sources then, so neither does this. review_plan makes the same comparison before a publication.
    """
    opened = s['open'] or {}
    if (opened.get('kind'), opened.get('item')) != ('EXECUTE', root['target']):
        import scoped_effects as fx
        _synced(fx, SimpleNamespace(s=s))


def check_ahead(s, root):
    """What Scheduler.admit would refuse for this item whatever the proposal says, asked before the model is.

    s and root as for check_sources. The judgement is Scheduler.admissible itself, on a copy that never reaches a file.
    Raises EffectError with the code and status of the refusal. With another instruction open admission says formal_busy
    first, and one that is ours is only reused, so nothing is checked then. What depends on the proposal or on tools the
    host registers in its own process (check_required, confirmation_required, a weather table) is left to admission.
    """
    if s['open']:
        return
    import scoped_effects as fx
    sch = Scheduler(':memory:')
    try:
        sch.s = deepcopy(s)
        item = sch.admissible(root['target'])
        if not sch.approved(item) and sch.owed(item['id']):
            raise Refused('ruling_pending', '、'.join(sch.owed(item['id'])))
    except Refused as e:
        raise fx.EffectError(e.code, 'runtime.ahead', e.detail, e.status)
    finally:
        sch.db.close()


def _synced(fx, sch):
    """The full loop syncs the board and the memory before every instruction. Here a difference only refuses."""
    if not (sch.s['links'].get('memory') or sch.s['links'].get('plan')):
        return
    import wire
    try:
        found = wire.facts(sch)
    except (ValueError, KeyError, OSError, sqlite3.Error) as e:
        raise fx.EffectError('sources_unreadable', 'runtime.links', str(e), 'held')
    fx.need(not found.get('problems') and not wire.effective(sch, found), 'stale', 'runtime.links',
            '方向台或记忆库与调度器尚未同步', 'stale')
