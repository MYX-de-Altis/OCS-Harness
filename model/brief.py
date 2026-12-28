"""Deterministic host-only prompt assembly. No reads from request-supplied paths."""
import json
import re

from jsonschema import Draft7Validator

from . import core, protocol

PROMPTS = core.read(core.HERE / 'prompts.json')
VERSION = PROMPTS['version']
BRIEF = Draft7Validator(protocol.schema('brief'))
REQUEST = Draft7Validator(protocol.schema('request'))
FIELDS = {
    'T1': 'target clock actor permission constraints grounds changed remaining',
    'T2': 'candidates excluded gaps costs deadlines',
    'T3': 'evidence escalations rulings affected previous',
    'T4': 'committed_events spent pending stops alternatives',
    'T5': 'goal_id goal_rev status unmet evidence deadline',
    'T6': 'lessons',
}
EXTRAS = {'T1': 'rules facts', 'T2': 'scope ranking', 'T3': 'rejected',
          'T4': 'dice unpaid', 'T5': 'clock', 'T6': ''}
NEEDS = {'FIX1': 'T2', 'FIX2': 'T3', 'FIX3': 'T4', 'FIX4': 'T5'}
PART_KEYS = {'section', 'source_ref', 'viewer', 'snapshot', 'required', 'body'}
PRIVATE = re.compile(r'^(?:password|passwd|authorization|cookie|credentials?|api[_-]?key|'
                     r'(?:access[_-]?|refresh[_-]?)?token|secret|private[_-]?key|hidden|'
                     r'opponent_hidden|private|future_facts?|files?|folder|vsav|file_path|template)$', re.I)
UNSAFE = re.compile(r'(?:[A-Za-z]:[\\/]|\\\\|file://|(?:^|[\s"=])(?:\.{1,2}[/\\]|/[^\s/]+/)|'
                    r'\bBearer\s+\S+|(?:api[_-]?key|password|access_token)\s*[:=]|sk-[\w-]{12,})', re.I)


def public(value, viewer, clock):
    """Defense in depth. The host must authorize data before projection."""
    if isinstance(value, str):
        return not UNSAFE.search(value)
    if isinstance(value, list):
        return all(public(x, viewer, clock) for x in value)
    if isinstance(value, dict):
        if value.get('viewer', viewer) != viewer or value.get('hidden') is True:
            return False
        if value.get('visibility') in ('secret', 'private', 'hidden', 'opponent'):
            return False
        for key in ('observed_at', 'as_of'):
            at = value.get(key)
            if at is not None and (not isinstance(at, dict) or not earlier(at, clock)):
                return False
        return all(isinstance(k, str) and not PRIVATE.match(k) and not UNSAFE.search(k)
                   and public(v, viewer, clock) for k, v in value.items())
    return value is None or type(value) in (bool, int, float)


def earlier(at, clock):
    return all(type(at.get(k)) is int for k in ('turn', 'sop')) and (
        at['turn'], at['sop']) <= (clock['turn'], clock['sop'])


def encode(value):
    # All untrusted content is one JSON line. It cannot introduce a delimiter.
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    for char in '<>&\u0085\u2028\u2029':
        text = text.replace(char, '\\u%04x' % ord(char))
    return text


def task_part(request, actor, constraints, source_ref):
    """Host supplies actual actor and hard limits, never inferred from the viewer."""
    ins = request['instruction']
    return dict(section='T1', source_ref=source_ref, viewer=request['scope']['side'],
                snapshot=request['read_point']['snapshot'], required=True,
                body=dict(target=ins['focus'], clock=ins['clock'], actor=actor,
                          permission=request['scope']['permission'], constraints=constraints,
                          grounds=ins['grounds'], changed=ins['changed'], remaining=ins['remaining']))


def _check_request(req, roles):
    problem = next(REQUEST.iter_errors(req), None)
    core.need(not problem and 'read_point' in req, '需要带读点的 ocs.model.request/1')
    ins, rp, reply = req['instruction'], req['read_point'], req['reply']
    role = roles['levels'].get(ins['level'])
    core.need(role and req['role']['level'] == ins['level'] and role['profile'] == ins['profile']
              and all(req['role'].get(k) == role.get(k) for k in ('profile', 'decides', 'must_not', 'outputs')),
              '请求职责与受信任职责表不一致')
    core.need(isinstance(rp['clock'], dict) and earlier(rp['clock'], rp['clock'])
              and req['id'] == ins['id'] == reply['id'] and rp['digest'] == reply['read_point']
              and rp == protocol.read_point(ins, rp.get('memory'), rp.get('plans')), '指令或读点不匹配')
    ident = ins['question']['ident']
    core.need(all(req['scope'][k] == ident[k] for k in ('game', 'branch', 'side'))
              and req['scope']['side'] in req['scope']['sides']
              and req['target']['focus'] == ins['focus'], '任务作用域不匹配')
    core.need(set(reply['fields']) <= set(role['outputs'])
              and reply['owed_rulings'] == [e['id'] for e in ins['escalations']]
              and not (req['turn']['final_only'] and 'query' in reply['modes']), '答复约定不一致')
    expected = (sorted(ins['changed']) if ins['grounds'] == 'fact' else
                list(ins['new_evidence']) if ins['grounds'] == 'counterexample' else [])
    core.need(reply['must_cite'] == [str(x) for x in expected], '必引依据与当前指令不符')
    return dict(level=ins['level'], **{k: role.get(k) for k in ('decides', 'reads', 'must_not', 'escalate_to')})


def _project(part, req):
    sec, body = part['section'], part['body']
    rp, scope = req['read_point'], req['scope']
    if (part['viewer'] != scope['side'] or part['snapshot'] != rp['snapshot']
            or not isinstance(part['source_ref'], str) or not part['source_ref'].strip()
            or not isinstance(body, dict) or not public(body, scope['side'], rp['clock'])):
        return None
    fields = FIELDS[sec].split()
    if not all(k in body for k in fields) or any(
            body[k] is None and k not in ('pending', 'deadline', 'previous') for k in fields):
        return None
    selected = {k: body[k] for k in fields + EXTRAS[sec].split() + ['notes', 'as_of'] if k in body}
    if sec == 'T1':
        actor = body['actor']
        expected = task_part(req, actor, body['constraints'], part['source_ref'])['body']
        if (actor not in scope['sides'] or not isinstance(body['constraints'], (list, dict))
                or any(encode(body[k]) != encode(v) for k, v in expected.items())):
            return None
    elif sec == 'T2':
        if not all(isinstance(body[k], list) for k in ('candidates', 'excluded', 'gaps')):
            return None
        if any(not isinstance(c, dict) or not isinstance(c.get('id'), str) or not c['id']
               for c in body['candidates']):
            return None
    elif sec == 'T3':
        if any(body[k] != req['instruction'][k] for k in ('escalations', 'rulings')):
            return None
    elif sec == 'T4':
        pending = body['pending']
        if (req['target'].get('pending') and pending != req['target']['pending']) or (
                pending is not None and (not isinstance(pending, dict) or pending.get('actor') not in scope['sides'])):
            return None
        if not isinstance(body['committed_events'], list) or not isinstance(body['spent'], dict):
            return None
    elif sec == 'T5':
        if not body['goal_id'] or not body['status'] or not isinstance(body['evidence'], list):
            return None
    elif sec == 'T6':
        if not isinstance(body['lessons'], list):
            return None
        lessons = []
        for lesson in body['lessons']:
            if not isinstance(lesson, dict) or not all(k in lesson for k in ('id', 'rev', 'statement', 'scope')):
                return None
            if isinstance(lesson['scope'], dict) and any(
                    lesson['scope'][k] not in (None, '*', scope[k]) for k in ('game', 'side', 'branch')
                    if k in lesson['scope']):
                return None
            info = {k: lesson[k] for k in ('id', 'rev', 'statement', 'scope', 'as_of', 'boundaries',
                                           'unchecked_assumptions', 'counterexamples') if k in lesson}
            info.update(advisory=True, source_ref=lesson.get('source_ref', part['source_ref']))
            lessons.append(info)
        selected['lessons'] = lessons
    out = dict(section=sec, source_ref=part['source_ref'], body=selected)
    return out if public(out, scope['side'], rp['clock']) else None


def compose(request, parts, fixed_ids, max_chars, *, roles=None):
    """Return a separate brief. Incomplete data never produces sendable text."""
    core.need(type(max_chars) is int and max_chars > 0, 'max_chars 须为正整数')
    core.need(isinstance(parts, list) and isinstance(fixed_ids, list)
              and all(isinstance(i, str) and i in PROMPTS['fixed'] for i in fixed_ids), '片段参数无效')
    role = _check_request(request, roles or core.roles())
    ins, rp, reply = request['instruction'], request['read_point'], request['reply']
    item = request['target'].get('item') or {}
    supervision = item.get('supervision') or {}
    active = set(fixed_ids) | {'FIX0'}
    if ins['grounds'] != 'first' or ins['escalations'] or ins['rulings'] or ins.get('cache_review'):
        active.add('FIX2')
    if supervision.get('status') == 'takeover' and supervision.get('to') != 'player' and not supervision.get('switch'):
        active.add('FIX3')
    required = {'T1'}
    if request['target']['kind'] == 'choice' or request['target'].get('pending'):
        required.add('T4')
    groups, missing, omitted = {}, set(), set()
    for part in parts:
        core.need(isinstance(part, dict) and set(part) == PART_KEYS and isinstance(part['section'], str)
                  and part['section'] in FIELDS
                  and type(part['required']) is bool, '区块字段无效')
        sec = part['section']
        if part['required'] and sec != 'T6':
            required.add(sec)
        entry = _project(part, request)
        if not entry:
            if sec == 'T6':
                omitted.add('T6')
            else:
                missing.add(sec)
            continue
        key = (sec, entry['source_ref'])
        if key in groups and groups[key] != entry:
            missing.add(sec + '.conflict')
        groups[key] = entry
    rows = [groups[k] for k in sorted(groups)]
    present = {x['section'] for x in rows}
    candidates = {}
    for row in rows:
        if row['section'] == 'T2':
            for c in row['body']['candidates']:
                if not isinstance(c['id'], str) or candidates.setdefault(c['id'], c) != c:
                    missing.add('T2.conflict')
    if len(candidates) > 1:
        active.add('FIX1')
    if 'T3' in required:
        active.add('FIX2')
    if 'T5' in required:
        active.add('FIX4')
    required.update(NEEDS[k] for k in active if k in NEEDS)
    missing.update(required - present)
    for sec in ('T1', 'T4'):
        bodies = [x['body'] for x in rows if x['section'] == sec]
        if len(bodies) > 1:
            missing.add(sec + '.conflict')
    fixed = ['FIX0']
    for k in fixed_ids + sorted(active):
        if k not in fixed:
            fixed.append(k)
    out = dict(schema='ocs.brief/1', id=request['id'], read_point=rp['digest'], fixed_ids=fixed,
               text='', refs=[], omitted=[], missing=[], ready=False)
    # Never include materials paths, template paths, unrelated raw item state or whole instructions.
    reply = {k: reply[k] for k in ('schema', 'id', 'read_point', 'modes', 'fields', 'owed_rulings',
                                    'needs_batch', 'must_cite')}
    turn = {k: request['turn'][k] for k in ('purpose', 'round', 'final_only', 'why_final', 'tool_results',
                                             'errors') if k in request['turn']}
    context = dict(facts=rp['facts'], new_evidence=ins['new_evidence'], reason=ins['reason'],
                   plans=request['scope']['plans'], turn=turn,
                   tools=[{k: t[k] for k in ('name', 'effect', 'args') if k in t} for t in request['tools']])
    if not public([context, reply], request['scope']['side'], rp['clock']):
        missing.add('request.visibility')
    if request['target']['kind'] == 'choice':
        pending = request['target'].get('pending')
        if not pending or pending.get('actor') != request['scope']['side']:
            missing.add('T4.pending')
    actors = {r['body']['actor'] for r in rows if r['section'] == 'T1'}
    if any(row['section'] == 'T4' and row['body']['pending'] is not None and actors and
           row['body']['pending']['actor'] not in actors for row in rows):
        missing.add('T4.actor')
    if missing:
        out.update(missing=sorted(missing), omitted=sorted(omitted))
        return out

    head = ['OCS ' + VERSION + '  ' + encode(role)]
    head += [k + '  ' + PROMPTS['fixed'][k] for k in fixed]
    head += [PROMPTS['continuity'], '<data>', encode(context)]
    tail = ['</data>', PROMPTS['output'], encode(reply)]

    def render():
        lines = [x['section'] + ' ' + PROMPTS['sections'][x['section']] + ' ' + encode(x) for x in rows]
        return '\n'.join(head + lines + tail)

    text = render()
    if len(text) > max_chars:
        for row in reversed(rows[:]):
            if row['section'] == 'T6':
                omitted.add('T6:' + row['source_ref'])
                rows.remove(row)
                text = render()
                if len(text) <= max_chars:
                    break
    if len(text) > max_chars:
        for row in reversed(rows):
            if 'notes' in row['body']:
                del row['body']['notes']
                omitted.add(row['section'] + ':' + row['source_ref'] + '.notes')
                text = render()
                if len(text) <= max_chars:
                    break
    out['omitted'] = sorted(omitted)
    if len(text) > max_chars:
        out['missing'] = ['max_chars']
    else:
        out.update(text=text, refs=list(dict.fromkeys(x['source_ref'] for x in rows)), ready=True)
    return out
