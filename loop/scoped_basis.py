"""D-G 局部调用的依据投影。Python 3.6+。

唯一判断链是 Scheduler.gate → Ledger.ask。本模块不生成问题标识、不判重、不计额度、不给放行结论，
只做九件事：核对帧的实质范围、把已核子结果投影成原 gate 可读的依据、把原账中本席位的历史只读带进隔离账、
旁听原 gate 得到问题标识、把已生效的方向拆并交给原 reorg.apply、按调用登记汇总根请求用量、
断点恢复时查原账有没有记过这次调用，转述原 wake 唤醒了哪些挂起的帧，取消时放开没有得到答复的提问，
让因此不再重复的请求接着办。

    project_basis(frame, view, work)   帧的关注事实、反例和候选
    basis_refs(frame, view)      依据的可查引用，供指令和审计，不进 gate
    register_basis(work, frame, view)  把投影写进隔离实例，之后由原 planning、item_step 提问
    seed_history(work, source, reported=None)   原决策账 → 隔离账，只含本局、本阵营、本分支。可重复调用，只并入增量
    reported_of(db)              正式日志里各条答复来自哪份局部提案，只读。同一次模型答复据此在两本账里只算一次
    trace_question(work, call)   执行一次原生选取，带回 gate 用的问题和诊断
    inherit_reorg(work, body)    方向拆并、停用后沿革继承
    meter_request(calls, state, charge, runtime)   根请求的用量、栈深和会超出的上限，纯函数
    resume_basis(work, event, frame)   这次调用是否已经落账，以及问题现有余额，只读
    wake_frames(work, stack, events)   执行原 Scheduler.wake，说明每个 held 帧是否因此被唤醒
    release_asked(work, state, raised, echoes) 取消时找出因未答复的上报而悬着的尝试，恢复问题原来的状态
    release_unused(work, state, reason) 请求取消、过期或被拒而没有生效时，放开它问过而没有用上的提问
    give_back(work, state, code)、take_back(work, state)   提案在登记前被拒时放开那次提问，同一请求补齐后又办成时收回
    resume_released(work, state)       栈顶帧停在重复上报、原上报已撤回时，让它的对象恢复可办
    ScopedLedger(db)                   隔离账。判重时不看上面放开的尝试，次数照算。裁决送达后的复评不因额度用完被挡

work 是 L-S 给出的隔离原生 Scheduler。原账只被 SELECT。
"""
import contextlib
import json
import math
import os
import re
from copy import deepcopy

import reorg
from ledger import IDENT, STATUS, LinkedLedger, _Combined, canon, digest, need
from scheduler import Scheduler, level_of

PLANS = ('L4', 'ORG', 'L3', 'L2')
GATE = ('allow', 'reason', 'grounds', 'changed', 'evidence', 'remaining', 'reuse')
QUESTION = 'key,ident,level,status,budget,used,watch,wake,result,basis'
ATTEMPT = 'n,key,step,grounds,facts,fp,evidence,candidate,params,affects,outcome,reasons,result,target,note,at'
GRANT = 'n,key,amount,by,reason,at'
LINEAGE = 'n,scope,old,new,kind,reason,step,at'
ALIAS = 'scope,lineage,root'
LOGS = (('attempt', ATTEMPT), ('grant_log', GRANT), ('lineage_log', LINEAGE))       # 只增不改，首列是自增编号
# 隔离账里另存上次并入时正式账的样子，用来分辨之后哪些是正式账的变化、哪些是咨询的变化
SEEDED = 'create table if not exists seed_base(id integer primary key check(id=1), body text not null)'
UNUSED = 'create table if not exists released_attempt(step text primary key, reason text not null)'      # 见 release_unused
# 隔离账里不再单独抵扣的提问：formal 是与它同一次答复的正式步骤号，空串表示它本来就没有计次（见 ScopedLedger.unpaid）
COUNTED_ONCE = 'create table if not exists counted_attempt(step text primary key, formal text not null)'
REPLY_FILE = re.compile(r'scoped-([0-9a-f]{64})\.json\Z')      # 方向台答复的文件名，见 scoped_effects._reply_name
REFUSED = 'refused:'                                # released_attempt.reason 的前缀，见 give_back
COUNTED = ('steps', 'decisions', 'requests', 'tools')
# 只是包装的字段：换了它们，值和候选仍是同一个
PACKING = frozenset(('request_id', 'frame_id', 'parent_id', 'call_id', 'event_id', 'result_ref', 'rev',
                     'summary', 'text', 'note', 'at', 'time', 'timestamp'))


# D-G.01 实质范围 -----------------------------------------------------------
def _parts(text):
    return set(re.split(r'[/:@#|]+', str(text or '')))


def _linked(work, own, lineage):
    """两个沿革是否共用一个问题账。口径同原 LinkedLedger：沿 alias 归并，再看 lineage_log 相连的沿革。只读。"""
    s, book = work.s, work.ledger
    seat = [s[k] for k in ('game', 'side', 'branch')]
    root = lambda name: book.resolve(dict(zip(IDENT, seat + [name, '', ''])))[1]['lineage']
    names = {root(own)}
    for r in book.lineage(*seat, name=root(own)):
        names.update((r['old'], r['new']))
    return root(lineage) in names


def project_scope(frame, view, work=None):
    """帧问的是哪个对象、关注什么。返回值不含帧号、请求号和问题标识，标识只由原 gate 生成。

    D-F 的帧写的是归并后的沿革，视图里是事项原来的沿革。给出 work 时按原账的归并关系判等；
    没有 work 就无从查账，只接受逐字相同。
    """
    return _scope(frame, view, lambda own: work is not None and _linked(work, own, frame['lineage']))


def _scope(frame, view, linked):
    task = frame['task']
    level, target = task['level'], task['target']
    if level in PLANS:
        need(target in view['plans'] and level_of(target) == level, 'unknown_plan')
    else:
        item = view['items'].get(target)
        need(level in ('L1', 'L0') and item and item.get('level', 'L0') == level, 'unknown_item')
        # 事项沿革是 gate 的输入，帧不得另写一个
        own = item.get('lineage', target)
        need(frame['lineage'] == own or linked(own), 'lineage_mismatch')
    calls = {str(frame[k]) for k in ('frame_id', 'parent_id') if frame.get(k)}
    need(level not in PLANS or not calls & (_parts(frame['lineage']) - _parts(target)), 'frame_id_in_lineage')
    return dict(level=level, target=target, watch=list(task['watch']))


# D-G.02 子结果 → 依据 --------------------------------------------------------
def _core(x):
    """去掉包装字段，整数值的浮点数写成整数。"""
    if isinstance(x, dict):
        return {k: _core(v) for k, v in x.items() if k not in PACKING}
    if isinstance(x, list):
        return [_core(v) for v in x]
    return int(x) if isinstance(x, float) and x.is_integer() else x


def _same(a, b):
    return canon(_core(a)) == canon(_core(b))


def _amount(key, value):
    need(type(value) in (int, float) and math.isfinite(value), 'child_value_type ' + key)
    return value


def _operands(key):
    """缺口 gap_X = 需求 required_X - 可达 deliverable_X，不足 0 按 0。其他键没有算式。"""
    return ['required_' + key[4:], 'deliverable_' + key[4:]] if key.startswith('gap_') else []


def _children(frame, view, watch):
    """核对并合并 inputs 里的子答复，返回 (values, derived, evidence, candidate)。

    引用须能在 view.evidence 或 view.tool_results 查到，否则整份拒收；只有不完整的工具结果支持时，值按未知处理。
    子结果不能改写视图里的已核事实。缺口是算出来的，允许随新的可达量更新。
    """
    values, derived, evidence, candidates = {}, [], [], []
    for name in sorted(frame['inputs']):
        answer = frame['inputs'][name]
        got = {k: _core(v) for k, v in answer['values'].items() if v is not None and k not in answer['unresolved']}
        need(answer['evidence'] or not got, 'unverified_child_result ' + name)
        solid = True
        for ref in answer['evidence']:
            fact = view['evidence'].get(ref)
            results = [r for k, r in view['tool_results'].items() if ref == k or ref in (r.get('evidence') or [])]
            need(fact is not None or results, 'unverified_child_evidence ' + ref)
            results = [r for r in results if r.get('coverage') == 'complete']
            solid = solid and (fact is not None or bool(results))
            if fact and fact.get('key') in got:
                need(_same(got[fact['key']], fact.get('value')), 'child_fact_conflict ' + fact['key'])
            # 反例只取原生编号的核算缺陷。换一个来源引用不是反例。玩家交回的计划等同完整模式的 plan:<键>@<版本> 事件，也是新依据
            found = [ref] if fact is not None and (ref.startswith('defect:') or fact.get('kind') == 'player_plan') else []
            for r in results:
                found += Scheduler.defects(None, dict(defects=[_core(d) for d in r.get('defects') or []]))
            evidence += [e for e in found if e not in evidence]
        if not solid:
            continue
        candidate = got.pop('candidate', None)
        if candidate not in (None, '', [], {}) and not any(_same(candidate, c) for c in candidates):
            candidates.append(candidate)
        for k, v in got.items():
            need(k not in values or _same(values[k], v), 'child_values_conflict ' + k)
            if _operands(k):
                _amount(k, v)
            else:
                need(view['facts'].get(k) is None or _same(view['facts'][k], v), 'child_fact_conflict ' + k)
            values[k] = v
    need(len(candidates) < 2, 'child_candidates_conflict')
    for k in watch:
        pair = [values.get(o, view['facts'].get(o)) for o in _operands(k)] if values else []
        if pair and None not in pair:
            gap = _core(round(max(0, _amount(k, pair[0]) - _amount(k, pair[1])), 6))
            need(k not in values or _same(values[k], gap), 'child_values_conflict ' + k)
            if k not in values:
                derived.append(k)
            values[k] = gap
    return values, derived, evidence, candidates[0] if candidates else None


def _project(frame, view, out):
    """out 是已核对的实质范围。"""
    values, derived, evidence, candidate = _children(frame, view, out['watch'])
    out.update(facts={k: deepcopy(values.get(k, view['facts'].get(k))) for k in out['watch']},
               evidence=evidence, candidate=deepcopy(candidate))
    return out, values, derived


def project_basis(frame, view, work=None):
    """帧的依据投影：level、target、watch、facts、evidence、candidate。只列依据，不判断是否放行。

    facts 覆盖全部关注键，未知写 null。子结果中没有被关注的值不投影。candidate 取子答复约定值 values.candidate。
    改过号的事项须给 work，见 project_scope。
    """
    return _project(frame, view, project_scope(frame, view, work))[0]


def basis_refs(frame, view):
    """本次依据的可查引用。首问列已知的关注值，全都未知时列缺口算式的已知项；复评列子答复的引用。来源变了不等于依据变了。

    这里没有账可查，不核对事项沿革。沿革由提问前的 register_basis 核对，引用本身不参与放行。
    """
    out, _, derived = _project(frame, view, _scope(frame, view, lambda own: True))
    if frame['inputs']:
        keys = [o for k in derived for o in _operands(k)]
    else:
        keys = [k for k in out['watch'] if out['facts'][k] is not None] or \
            [o for k in out['watch'] for o in _operands(k)]
    refs = [ref for k in keys for ref, e in view['evidence'].items()
            if e.get('key') == k and view['facts'].get(k) is not None and _same(e.get('value'), view['facts'][k])]
    refs += [ref for name in sorted(frame['inputs']) for ref in frame['inputs'][name]['evidence']]
    return sorted(set(refs), key=refs.index)


def register_basis(work, frame, view):
    """把投影写进隔离实例的事实和目标对象，返回投影。提问前调用，之后由原 gate 判断。

    首问前调用，关注的未知值以 null 进入原账的 watch，子结果回来才有变更前后值。原账的 watch 在首问时定下，
    首问没登记的键之后变化也不放行。candidate 用过后须随答复交原 on_model 落账，否则原账不知道它已评估。
    """
    _isolated(work)
    s = work.s
    out, values, _ = _project(frame, view, project_scope(frame, view, work))
    target, facts = out['target'], {}
    obj = (s['plans'] if out['level'] in PLANS else s['items']).get(target)
    need(obj is not None, 'unknown_target')
    for k, v in out['facts'].items():
        have = s['facts'].get(k)
        if k in values or have is None:
            facts[k] = deepcopy(v)
        else:       # 视图的旧值不覆盖隔离实例；缺口可能已由别的帧更新
            need(v is None or _operands(k) or _same(have, v), 'stale_view ' + k)
    s['facts'].update(facts)
    watch = obj.get('watch') or []
    fresh = [k for k in out['watch'] if k not in watch]
    obj['watch'] = dict(watch, **{k: k for k in fresh}) if isinstance(watch, dict) else list(watch) + fresh
    have = obj.get('evidence') or []
    obj['evidence'] = list(have) + [e for e in out['evidence'] if e not in have]
    if out['candidate'] is not None:
        obj['candidate'] = deepcopy(out['candidate'])
    return out


# D-G.01 问题标识 -----------------------------------------------------------
def _isolated(work):
    s = work.s
    need(s and s.get('scope_kind') == 'scoped' and s.get('permission') == 'plan_only' and s.get('open') is None,
         'isolated_scheduler_required')
    return tuple(str(s[k]) for k in ('game', 'side', 'branch'))


def trace_question(work, call):
    """执行 call（如 lambda: select_target(work, task, allow)），旁听其中的原 gate，不改参数和结果。

    挂起或复用时原方法返回 None，仍能由此取得问题。玩家编制和工具步骤不经 gate，question 为 None。
    key 是经 Ledger.resolve 归并后的问题键，供帧的 question_key 使用；gate 仅作诊断。
    """
    _isolated(work)
    own, native, seen = 'gate' in vars(work), work.gate, []

    def listen(*args, **kwargs):
        t, q = native(*args, **kwargs)
        seen.append(deepcopy((t, q)))
        return t, q

    work.gate = listen
    try:
        ins = call()
    finally:
        if own:
            work.gate = native
        else:
            del work.gate
    need(len(seen) < 2, 'one_question_per_step')
    if not seen:
        return dict(instruction=ins, question=None, key=None, ident=None, gate=None)
    t, q = seen[0]
    key, ident = work.ledger.resolve(q['ident'])
    return dict(instruction=ins, question=q, key=key, ident=ident, gate={k: t[k] for k in GATE})


def inherit_reorg(work, body):
    """已在方向台生效的拆并、停用，用原 reorg.apply 接进隔离账。body 格式同 Scheduler.note 的 reorg。

    不走 note：L-S 的局部事务已经打开，note 会另起一笔。失败时账和内存状态都还原。
    """
    _isolated(work)
    before = deepcopy(work.s)
    try:
        with work.ledger.tx():
            return reorg.apply(work, body)
    except BaseException:
        work.s = before
        raise


# D-G.01 历史的隔离投影 ------------------------------------------------------
@contextlib.contextmanager
def _reading(db):
    """几张表取自同一读点。"""
    if db.in_transaction:
        yield
        return
    db.execute('begin')
    try:
        yield
    finally:
        db.execute('rollback')


def _file(db):
    return next((r[2] for r in db.execute('pragma database_list') if r[1] == 'main'), '')


def _rows(db, seat):
    """一个席位的全部账目，按表列出。"""
    scope = canon(list(seat))
    questions, others = [], False
    for r in db.execute('select ' + QUESTION + ' from question order by rowid'):
        i = json.loads(r[1])
        if (i['game'], i['side'], i['branch']) == seat:
            questions.append(tuple(r))
        else:
            others = True
    keys = {q[0] for q in questions}
    out = dict(question=questions)
    for table, cols in (('attempt', ATTEMPT), ('grant_log', GRANT)):
        out[table] = [tuple(r) for r in db.execute('select {} from {} order by n'.format(cols, table)) if r[1] in keys]
    for table, cols in (('alias', ALIAS), ('lineage_log', LINEAGE)):
        out[table] = [tuple(r) for r in db.execute('select {} from {} where scope=?'.format(cols, table), (scope,))]
    return out, others


def _same_game(db, work, seat):
    """来源若带调度状态，须是同一项目、同一局、同一席位。"""
    if not db.execute("select 1 from sqlite_master where type='table' and name='state'").fetchone():
        return
    row = db.execute('select body from state where id=1').fetchone()
    if row:
        s = json.loads(row[0])
        need(tuple(str(s[k]) for k in ('game', 'side', 'branch')) == seat, 'ledger_scope_mismatch')
        need((s.get('startup') or {}).get('id') == (work.s.get('startup') or {}).get('id'), 'ledger_project_mismatch')


def _base(db):
    """上次并入时的正式账。从未并入过时返回 None。"""
    if not db.execute("select 1 from sqlite_master where type='table' and name='seed_base'").fetchone():
        return None
    row = db.execute('select body from seed_base where id=1').fetchone()
    return json.loads(row[0]) if row else None


def _baseline(rows):
    """question、alias 会被改写，存原文；三本流水只增不改，存末号和摘要。"""
    return dict(question={q[0]: list(q) for q in rows['question']}, alias={a[1]: a[2] for a in rows['alias']},
                logs={t: [rows[t][-1][0] if rows[t] else 0, digest(rows[t])] for t, _ in LOGS})


def _extends(rows, base):
    """正式账须是上次并入内容的延续。旧读点、被回退或改写过的账都不是。"""
    now = {q[0]: q for q in rows['question']}
    return all(digest([r for r in rows[t] if r[0] <= last]) == sha for t, (last, sha) in base['logs'].items()) \
        and all(k in now and now[k][4] >= q[4] and now[k][5] >= q[5] for k, q in base['question'].items()) \
        and set(base['alias']) <= {a[1] for a in rows['alias']}


def _insert(db, table, cols, rows):
    db.executemany('insert into {}({}) values({})'.format(table, cols, ','.join('?' * len(cols.split(',')))), rows)


def _merge_questions(db, rows, have, base, touched):
    """按 seed_history 的规则更新 question。touched 是正式账新增了尝试的问题。返回改动过的问题键。"""
    mine, changed = {q[0]: q for q in have['question']}, []
    for q in rows['question']:
        key, old, own = q[0], base['question'].get(q[0]), mine.get(q[0])
        if own is None:
            _insert(db, 'question', QUESTION, [q])
        elif list(q) == old and key not in touched:
            continue
        else:
            # 咨询期间的增减量。咨询先建的问题没有旧底，它的初始额度不是追加，只算流水里的追加
            budget = own[4] - old[4] if old else sum(g[2] for g in have['grant_log'] if g[1] == key)
            used = own[5] - (old[5] if old else 0)
            db.execute('update question set budget=?, used=? where key=?', (q[4] + budget, q[5] + used, key))
            if key in touched or old is None or any(q[i] != old[i] for i in (2, 3, 6, 7, 8, 9)):
                db.execute('update question set level=?,status=?,watch=?,wake=?,result=?,basis=? where key=?',
                           (q[2], q[3], q[6], q[7], q[8], q[9], key))
        changed.append(key)
    return changed


def _merge_alias(db, rows, base):
    """正式账改过的指向以正式账为准。咨询自己的指向若因此绕成环，退回正式账的指向；沿革流水不删，额度仍相连。"""
    formal, fresh = {a[1]: a[2] for a in rows['alias']}, [a for a in rows['alias'] if base['alias'].get(a[1]) != a[2]]
    db.executemany('insert or replace into alias({}) values(?,?,?)'.format(ALIAS), fresh)
    if not fresh:
        return
    scope = fresh[0][0]
    roots = {r[0]: r[1] for r in db.execute('select lineage,root from alias where scope=?', (scope,))}
    for name in sorted(k for k in roots if roots[k] != formal.get(k)):
        at, seen = roots[name], set()
        while at in roots and at != name and at not in seen:
            seen.add(at)
            at = roots[at]
        if at != name:
            continue
        db.execute('delete from alias where scope=? and lineage=?', (scope, name))
        del roots[name]
        if name in formal:
            db.execute('insert into alias values(?,?,?)', (scope, name, formal[name]))
            roots[name] = formal[name]


def reported_of(db):
    """{正式步骤号: 局部提案编号}，取自正式日志里带提案编号的答复。只读，没有日志时为空。口径同 scoped_effects.published_receipt。"""
    out = {}
    if not db.execute("select 1 from sqlite_master where type='table' and name='journal'").fetchone():
        return out
    for body, in db.execute("select body from journal where kind='report' and (body like '%proposal:%' or "
                            "body like '%scoped-%.json%') order by n"):
        r = json.loads(body)
        given = r.get('input') if isinstance(r, dict) else None
        if not isinstance(given, dict):
            continue
        name = REPLY_FILE.search(str(given.get('reply') or ''))
        ref = given.get('scoped') or name and 'proposal:' + name.group(1)
        if isinstance(ref, str):
            out.setdefault(r.get('id'), ref)
    return out


def _asked_once(book, key, request):
    """request 的提案出自对问题 key 的哪一次提问，返回步骤号，认不出时为 None。

    提案那一步记为 waiting。它若是沿用咨询的结论（:reuse，没有再问模型），真正的提问是此前最近一次通过的那次咨询。
    """
    rows = book.combined_history(book.question(key)['ident'])['attempts']
    at = next((n for n in reversed(range(len(rows))) if (rows[n]['step'] or '').rpartition(':')[0] == request), None)
    if at is None or rows[at]['outcome'] != 'waiting':
        return None
    if rows[at]['step'] != request + ':reuse':
        return rows[at]['step']
    step = next((a['step'] or '' for a in reversed(rows[:at]) if a['outcome'] == 'accepted'), '')
    local = book.db.execute('select 1 from scoped_request where request_id=?', (step.rpartition(':')[0],)).fetchone()
    return step if local else None


def _count_once(book, fresh, reported):
    """局部提案报给正式流程核算时，正式账会为它再记一次提问，而模型只答过一次，这里抵掉重复的那次。

    fresh 是本次并入的正式尝试 [(步骤号, 问题键)]。凭日志里的提案编号找到本库封存的提案和它的请求，再找到那次提问，
    不比较文字和候选。每次提问至多抵一次，没有计过次的不抵，所以合计不会少于实际问模型的次数。
    """
    db = book.db
    fresh = [(step, key, reported[step]) for step, key in fresh if step in reported]
    if not fresh or not db.execute("select 1 from sqlite_master where type='table' and name='scoped_evidence'").fetchone():
        return
    db.execute(COUNTED_ONCE)
    for step, key, ref in fresh:
        row = db.execute("select request_id from scoped_evidence where box='evidence' and ref=?", (ref,)).fetchone()
        asked = row and _asked_once(book, key, row[0])
        if asked and db.execute('insert or ignore into counted_attempt values(?,?)', (asked, step)).rowcount:
            db.execute('update question set used=used-1 where key=?', (key,))


def seed_history(work, source, reported=None):
    """把原账中本席位的问题、尝试、额度和沿革并入隔离账。source 是原 Ledger 或 sqlite 连接（可只读），只被 SELECT。
    source 只有账而没有正式日志（如捕获用的内存副本）时，另给 reported，见 reported_of。

    可重复调用。隔离账记着上次并入时正式账的样子（seed_base），每次只并入之后的变化，与咨询期间的记录共存：
      尝试、追加额度、沿革流水   只追加正式账新增的行，在隔离账里重新编号，两边的 n 不对应。咨询的记录一条不删，
                                 包括拒绝，所以同一候选换请求也不会被当成新候选。正式账的新尝试排在已有尝试之后。
                                 步骤号与咨询的记录相撞时，正式行改记为 formal:<步骤号>
      used、budget               正式账现值 + 咨询期间的增量。双方各自新建的同一问题，初始额度取正式账，不相加。
                                 局部提案经正式流程核算过的，两边记的是同一次模型答复，used 只算一次，见 _count_once
      status、wake、result       正式账是事实来源。上次并入后正式账对该问题新增了尝试，或改过 level、status、watch、
      （及 level、watch、basis） wake、result、basis 中任何一项，这一组整体取正式账，咨询写的作废（尝试仍可查）。
                                 都没有变，或只追加了额度，则保留咨询写的
      alias                      正式账改过的指向取正式账，其余保留咨询的
    正式账没有变化时不写隔离账，返回 duplicate=True。整次并入同进同退。

    history_changed       source 不是上次并入内容的延续：读点比上次旧，或正式账被回退、改写。重新捕获后再试
    seed_baseline_missing 隔离账已有记录却没有并入底稿，分不清哪些来自正式账，不猜
    返回各表的正式行数、duplicate、added（各流水本次追加的行数）和 updated（本次改动的问题键）。
    """
    seat = _isolated(work)
    src, dst = getattr(source, 'db', source), work.ledger.db
    a, b = _file(src), _file(dst)
    need(src is not dst and not (a and b and os.path.samefile(a, b)), 'separate_ledger_required')
    with _reading(src):
        _same_game(src, work, seat)
        rows, _ = _rows(src, seat)
        reported = reported_of(src) if reported is None else reported
    with work.ledger.tx():
        have, others = _rows(dst, seat)
        need(not others, 'isolated_ledger_mixed')
        base, now = _base(dst), _baseline(rows)
        out = dict({k: len(v) for k, v in rows.items()}, duplicate=base == now, added={}, updated=[])
        if base == now:
            return out
        need(base or not any(have.values()), 'seed_baseline_missing')
        base = base or _baseline(dict(question=[], alias=[], attempt=[], grant_log=[], lineage_log=[]))
        need(_extends(rows, base), 'history_changed')
        new = {t: [r[1:] for r in rows[t] if r[0] > base['logs'][t][0]] for t, _ in LOGS}
        steps = {r[2] for r in have['attempt']}
        new['attempt'] = [(r[0], 'formal:' + r[1]) + r[2:] if r[1] is not None and r[1] in steps else r
                          for r in new['attempt']]
        out['updated'] = _merge_questions(dst, rows, have, base, {r[0] for r in new['attempt']})
        _merge_alias(dst, rows, base)
        for table, cols in LOGS:
            _insert(dst, table, cols.split(',', 1)[1], new[table])
            out['added'][table] = len(new[table])
        # 只有核算结论（Scheduler.finish）计次，revoked 不计
        _count_once(work.ledger, [(r[2], r[1]) for r in rows['attempt'] if r[0] > base['logs']['attempt'][0] and
                                  r[10] in ('accepted', 'rejected', 'repeat')], reported)
        dst.execute(SEEDED)
        dst.execute('insert or replace into seed_base values(1,?)', (canon(now),))
    return out


# D-G.03 根请求计量 ----------------------------------------------------------
def meter_request(calls, state, charge=None, runtime=None):
    """按唯一 call_id 汇总一次根请求的用量，并指出再做一步会超出哪些上限。纯函数，不读写任何库，也不扣费。

    calls    调用登记，格式同 scoped_store.calls(key)，用到 call_id、rev、frame_id、kind、instruction、charge。
             同一 call_id 重复出现只计一次（收件前后的两份登记也算同一次），内容不同报 call_conflict。
             作废的指令也计入，因为登记时的用量不退
    state    与 calls 同一读点的已存 State，提供 limits、栈和实测 elapsed_ms。四项计数与登记不符时报 usage_mismatch
    charge   准备登记的下一条指令的用量，取自 scoped_store.quote(...)['charge']。是否算新决策在那里已定，这里不重判
    runtime  可选 {limits, totals}，格式同 Runtime.status()：limits 是原 Runtime 限额，totals 是本请求开始前的累计。
             原 Runtime 的 tools 指全部外部处理器调用，所以拿模型发送与工具之和去比

    返回 usage 已用；after 加上 charge 之后；left 各项余量；depth 出现过的最大栈深；over 会超出的上限名，空表示可以登记。
    over 不为空时不得登记或回调，应以 limit 停下。原问题的余额只由 Ledger.ask 判断，不在此列。
    """
    limits, spent, request = state['spec']['limits'], state['usage'], state['spec']['request_id']
    seen = {}
    for c in calls:
        c = {k: c.get(k) for k in ('call_id', 'rev', 'frame_id', 'kind', 'instruction', 'charge')}
        need(isinstance(c['call_id'], str) and c['call_id'], 'bad_call')
        need(not c['instruction'] or c['instruction']['request_id'] == request, 'call_of_other_request ' + c['call_id'])
        need(seen.setdefault(c['call_id'], c) == c, 'call_conflict ' + c['call_id'])
        _charge(c['charge'], c['kind'])
    usage = {k: sum(c['charge'][k] for c in seen.values()) for k in COUNTED}
    need(all(usage[k] == spent[k] for k in COUNTED), 'usage_mismatch')
    usage['elapsed_ms'] = spent['elapsed_ms']       # 实测值只在 State 里，登记时为 0
    depth = len(state['stack'])
    left = dict({k: max(0, limits[k] - usage[k]) for k in usage}, depth=max(0, limits['depth'] - depth))
    after = dict(usage)
    if charge is not None:
        _charge(charge)
        after = {k: usage[k] + charge[k] for k in usage}
        depth = charge['depth']
    over = [k for k in COUNTED if (charge is None or charge[k]) and after[k] > limits[k]]
    over += ['elapsed_ms'] * (after['elapsed_ms'] >= limits['elapsed_ms']) + ['depth'] * (depth > limits['depth'])
    over += _runtime_over(after, charge, runtime) if runtime else []
    return dict(usage=usage, after=after, left=left, over=over,
                depth=max([depth, len(state['stack'])] + [c['charge']['depth'] for c in seen.values()]))


def _charge(charge, kind=None):
    """一条指令的用量：一步，至多一次模型发送或一次工具，决策只能随模型发送产生。"""
    need(isinstance(charge, dict) and set(charge) == set(COUNTED + ('elapsed_ms', 'depth'))
         and all(type(v) is int and v >= 0 for v in charge.values()), 'bad_charge')
    need(charge['steps'] == 1 and charge['depth'] >= 1 and charge['decisions'] <= charge['requests']
         and charge['requests'] + charge['tools'] <= 1, 'bad_charge')
    need(kind is None or (charge['requests'], charge['tools']) == (int(kind == 'model'), int(kind in ('tool', 'check'))),
         'bad_charge')


def _runtime_over(after, charge, runtime):
    limits, totals = runtime['limits'], runtime.get('totals') or {}
    used = dict(steps=after['steps'], tools=after['requests'] + after['tools'], seconds=after['elapsed_ms'] / 1000.0)
    adds = dict(steps=1, tools=1 if charge is None else charge['requests'] + charge['tools'], seconds=1)
    out = []
    for name in ('steps', 'seconds', 'tools'):
        for key, before in ((name, 0), ('total_' + name, totals.get(name, 0))):
            cap, n = limits.get(key), before + used[name]
            if cap is not None and adds[name] and (n > cap or name == 'seconds' and n >= cap):
                out.append('runtime.' + key)
    return out


# D-G.04 幂等与唤醒 -----------------------------------------------------------
def resume_basis(work, event, frame=None):
    """断点恢复或重复收件时，查这次调用是否已由原处理器落账。只读，不补记、不改余额。

    event  收到的 Event 或仍在等待的 Instruction，只用 request_id 和 call_id。落账的步骤号是 <request_id>:<call_id>
    frame  可选，发出该调用的帧。给出时核对这一步记在同一个问题上，不是则报 step_conflict。
           原 record 见到重复步骤号只返回旧记录，不核对时新的尝试会无声丢失

    返回 {step, booked, outcome, attempt, key, used, budget, remaining}。booked 为真时不得再调 on_model：
    record 虽不会重复扣次，on_model 的其余写入（计划版本、挂起、上报）仍会再做一遍。
    工具续问等本来就不落账的回报，booked 为假。余额按相连沿革合计，口径同原 gate；问题还没有记录时三项为 None。
    """
    _isolated(work)
    need(all(isinstance(event.get(k), str) and event[k] for k in ('request_id', 'call_id')), 'bad_event')
    book, step = work.ledger, '{request_id}:{call_id}'.format(**event)
    row = book.db.execute('select n,key,outcome from attempt where step=?', (step,)).fetchone()
    key = _current(book, row[1]) if row else None
    if frame is not None:
        own = _current(book, frame['question_key'])
        need(not row or key == own, 'step_conflict ' + step)
        key = own
    out = dict(step=step, booked=bool(row), outcome=row[2] if row else None, attempt=row[0] if row else None,
               key=key, used=None, budget=None, remaining=None)
    asked = row[1] if row else key
    if asked and book.question(asked):
        q = book.combined_history(book.question(asked)['ident'])
        out.update(used=q['used'], budget=q['budget'], remaining=q['budget'] - q['used'])
    return out


def _current(book, key):
    """登记过的问题按现行沿革归并后的键。拆并之后，旧键上的记录仍属于同一个问题。"""
    q = book.question(key)
    return book.resolve(q['ident'])[0] if q else key


def _native(work, frame):
    """帧对应的原生对象、对象现用的沿革名，以及它是否被原调度器挂起。"""
    s, level, target = work.s, frame['task']['level'], frame['task']['target']
    if level in PLANS:
        obj, name, held = s['plans'].get(target), 'L3' if level == 'L3' and s.get('l3_round') else target, ('hold',)
    else:
        obj = s['items'].get(target)
        name, held = (obj or {}).get('lineage', target), ('blocked', 'waiting')
    need(obj is not None, 'unknown_target')
    return obj, name, obj['status'] in held


def wake_frames(work, stack, events=()):
    """执行一次原 Scheduler.wake，返回每个 held 帧的情况。须在 L-S 的事务内调用，不改 stack。

    events 是宿主已核实的事件号。变化的事实须先写进 work.s['facts']（见 register_basis）。
    是否唤醒只由原 Ledger.wake 判断，恢复对象只由原 Scheduler.unblock 执行，这里只把结果对应到帧。
    返回 [{frame_id, key, state, why, wake}]，why 是原 wake 给出的命中项，wake 是仍在等的条件。state 取值：
      woken     本次命中。帧可转 ready，再由原 gate 判断有没有新依据。唤醒不等于放行，也不增加余额
      waiting   没有命中，帧保持 held
      no_wait   对象仍挂起，但原账里已没有等待条件：别的请求对同一问题记了新的尝试（裁决延期除外，见下），
                或对象是被监督、玩家收回的。原 wake 管不到，帧保持 held
      free      原对象没有挂起（调用失败、结论待复核、重组已使计划失效等），与唤醒无关，由 D-S 按停下的原因处理

    原方法在局部调用里有两处够不到，这里只补调用，不另作判断：
      改号之后   原账按旧沿革名报出唤醒，unblock 找不到改了号的对象。用对象现用的名字再调一次 unblock
      共用账     别的请求先唤醒了同一问题，账上已是 open，本请求的对象仍挂起。用 set_wake 恢复账上保留的原条件，
                 再由原 wake 按本请求的事实和事件判断
      裁决延期   别的请求对同一问题记了新的尝试，延期条件已被盖掉。从本请求的裁决里取回条件，临时放上账由原 wake 判断，
                 判断完把账上的状态和条件还给别的请求
    """
    _isolated(work)
    need(isinstance(events, (list, tuple)) and all(isinstance(e, str) and e for e in events), 'bad_events')
    held = [f for f in stack if f['status'] == 'held']
    keys = {f['frame_id']: _current(work.ledger, f['question_key']) for f in held}
    before, hits, native, own, lent = deepcopy(work.s), {}, work.unblock, 'unblock' in vars(work), {}
    waited = {f['frame_id'] for f in held if _native(work, f)[2]}

    def listen(w):
        native(w)
        key = work.ledger.resolve(w['ident'])[0]
        for f in held:
            if f['frame_id'] not in waited or f['frame_id'] in hits:
                continue
            _, name, still = _native(work, f)
            if still and key == keys[f['frame_id']]:
                native(dict(w, ident=dict(w['ident'], lineage=name)))
            if not _native(work, f)[2]:
                hits[f['frame_id']] = deepcopy(w['why'])

    try:
        with work.ledger.tx():
            for f in held:
                obj = _native(work, f)[0]
                if f['frame_id'] in waited and not obj.get('recalled') and not obj.get('sup_wake'):
                    _rearm(work.ledger, keys[f['frame_id']])
                    wake = _deferral(work, f['task']['target'])
                    q = wake and work.ledger.question(keys[f['frame_id']])
                    if q and not any(r['status'] == 'waiting' and r['wake'] == wake for r in _asked(work.ledger, q['key'])):
                        lent[f['frame_id']] = q, wake
                        work.ledger.set_wake(q['ident'], wake)
            work.unblock = listen
            try:
                work.wake(list(events))
            finally:
                if own:
                    work.unblock = native
                else:
                    del work.unblock
            for q, _ in lent.values():
                set_state(work.ledger, q['key'], q['status'], q['wake'])
            out = []
            for f in held:
                n = f['frame_id']
                wake = lent[n][1] if n in lent else next(
                    (q['wake'] for q in _asked(work.ledger, keys[n]) if q['status'] == 'waiting'), None)
                state = 'woken' if n in hits else 'free' if n not in waited else 'waiting' if wake else 'no_wait'
                out.append(dict(frame_id=n, key=keys[n], state=state, why=hits.get(n),
                                wake=wake if state == 'waiting' else None))
            return out
    except BaseException:
        work.s = before
        raise


# 取消后放开没有答复的提问 ------------------------------------------------------
class ScopedLedger(LinkedLedger):
    """本席位共用的隔离账。released 里的尝试（步骤号）是随取消撤回的，没有得到过答复，判重时当作没有问过。

    尝试一行不删不改，history、combined_history 仍给出全部记录。模型确实答过，所以 used 不退，也不恢复初始额度。
    released_attempt 表里的尝试同样处理，见 release_unused。

    裁决已有而还没有送回模型时（ruled 给出这些上报的问题），额度用完也放行一次复评，否则答复会丢在最后一步。
    它是原来那次提问的延续：remaining 仍如实给出（不大于 0），那一步记账时不加次数（unpaid，由 scoped_select 按 remaining 给出）。
    额度还有剩时照常计次。送达后裁决不再算未送达，所以每份已答复的上报至多一次，反复取消重问得不到它。
    """
    released = frozenset()
    unpaid = None                                   # 不加次数的步骤号
    ruled = staticmethod(tuple)                     # 见 scoped_store.Work

    def __init__(self, db):
        LinkedLedger.__init__(self, db=db)
        self.whole = LinkedLedger(db=db)

    def attempts(self, key):
        gone = self.released | self.unused()
        return [a for a in self.whole.attempts(key) if a['step'] not in gone]

    def unused(self):
        if not self.db.execute("select 1 from sqlite_master where type='table' and name='released_attempt'").fetchone():
            return frozenset()
        return frozenset(r[0] for r in self.db.execute('select step from released_attempt'))

    def history(self, ident=None, key=None):
        return self.whole.history(ident, key)

    def combined_history(self, ident):
        return self.whole.combined_history(ident)

    def ask(self, ident, *args, **kwargs):
        out = LinkedLedger.ask(self, ident, *args, **kwargs)
        past = _Combined(self.whole, ident).q if out['grounds'] == 'first' else None
        if past:                                    # 原 ask 把没有尝试的问题当成新问题，按初始额度算
            left = past['budget'] - past['used']
            out.update(remaining=left, allow=left > 0, reason=None if left > 0 else 'budget')
        elif out['reason'] == 'budget' and out['key'] in [self.resolve(i)[0] for i in self.ruled()]:
            out.update(allow=True, reason=None)
        return out

    def record(self, ident, outcome, *args, **kwargs):
        if self.unpaid is not None and kwargs.get('step') == self.unpaid:
            kwargs['spend'] = False
            self.db.execute(COUNTED_ONCE)
            self.db.execute('insert or ignore into counted_attempt values(?,?)', (self.unpaid, ''))
        return LinkedLedger.record(self, ident, outcome, *args, **kwargs)


def release_asked(work, state, raised, echoes=()):
    """请求取消时，返回因 raised（本请求尚无答复的上报）而悬着的尝试的步骤号，并恢复这些问题的状态。

    范围是提出上报的问题，以及栈上正在等它的各帧的问题：不一并放开，新请求在上级帧就会被挡住，到不了原来的上报。
    每个问题从最后一次往前数，只取本请求的 escalated 和 waiting。遇到已经答复的上报或已有结论即止，更早的仍算问过。
    别的请求和正式账的尝试不动。问题的最后一次尝试不属于这一批时，状态和等待条件也不动。

    echoes 是例外：别的请求因为与 raised 重复而停下的那一步（scoped_store.echoes）。原上报撤回后，那次提问同样没有得到过答复，
    一并放开。该请求之后又对这个问题记过账的不算。
    """
    book, request, eids, steps, keys = work.ledger, state['spec']['request_id'], {e['id'] for e in raised}, [], []
    idents = [e['question'] for e in raised]
    idents += [q['ident'] for q in (book.question(f['question_key']) for f in state['stack']) if q]
    for ident in idents:
        for a in reversed(book.combined_history(ident)['attempts']):
            if (a['step'] or '').rpartition(':')[0] != request or a['step'] in steps:
                continue
            if a['outcome'] != 'waiting' and not (a['outcome'] == 'escalated' and a['result']['escalation'] in eids):
                break
            steps.append(a['step'])
            keys += [a['key']] * (a['key'] not in keys)
    for step in echoes:
        row = book.db.execute('select key from attempt where step=?', (step,)).fetchone()
        last = row and _last_of(book, book.question(row[0])['ident'], step.rpartition(':')[0])
        if last and last['step'] == step and last['outcome'] == 'waiting' and step not in steps:
            steps.append(step)
            keys += [last['key']] * (last['key'] not in keys)
    for key in keys:
        _restore(work, key, steps)
    return steps


def release_unused(work, state, reason):
    """请求取消，或正式请求没有生效而结束时，放开它问过而没有用上的提问，返回步骤号。须与结束请求同在一笔事务，state 是结束前的 State。

    包括等下级答复、等补证（request_unavailable）和根帧的提案，它们都只记为 waiting，不算结论。
    范围和止点同 release_asked：只取栈上各帧、本请求、从最后往前连续的 waiting。已采用的子答复是 accepted，已答复的上报是 escalated，都不放开，新请求沿用前者，或仍被后者挡住。
    """
    steps = release_asked(work, state, [])
    if steps:
        work.ledger.db.execute(UNUSED)
        work.ledger.db.executemany('insert or ignore into released_attempt values(?,?)', [(s, reason) for s in steps])
    return steps


def give_back(work, state, code):
    """提案在登记效果之前被拒：请求没有结束，可以补齐后原样再发，但它的提问不再挡住别的请求。返回这次新放开的步骤号。"""
    had = work.ledger.unused()
    return [s for s in release_unused(work, state, REFUSED + code) if s not in had]


def take_back(work, state):
    """被拒过的提案这次通过复核、登记效果：give_back 放开的提问重新算数。其间别的请求又问过的，问题的状态归后者，不动。"""
    book, own = work.ledger, state['spec']['request_id']
    if not book.unused():
        return
    steps = [r[0] for r in book.db.execute('select step,reason from released_attempt').fetchall()
             if r[1].startswith(REFUSED) and r[0].rpartition(':')[0] == own]
    book.db.executemany('delete from released_attempt where step=?', [(s,) for s in steps])
    key = steps and _current(book, state['stack'][0]['question_key'])
    rows = key and book.attempts(key)
    if rows and rows[-1]['step'] in steps:              # 条件同 scoped_select 给出提案时所记
        set_state(book, key, 'waiting', dict(facts=book.question(key)['watch'],
                                             events=['answer:' + state['stack'][0]['task']['target']]))


def _last_of(book, ident, request):
    """一个请求对该问题（含相连沿革）的最后一次尝试。"""
    return next((a for a in reversed(book.combined_history(ident)['attempts'])
                 if (a['step'] or '').rpartition(':')[0] == request), None)


def resume_released(work, state):
    """栈顶帧停在重复上报，而那次提问已随原上报撤回放开时，用原 unblock 让对象恢复可办，返回那一步的步骤号，否则返回 None。

    只恢复可调度状态，能不能再问、额度够不够仍由原 gate 判断。
    """
    _isolated(work)
    book, frame = work.ledger, state['stack'][-1]
    q = book.question(frame['question_key'])
    last = q and _last_of(book, q['ident'], state['spec']['request_id'])
    if not last or last['step'] not in getattr(book, 'released', ()):
        return None
    _, name, held = _native(work, frame)
    if held:
        work.unblock(dict(key=q['key'], ident=dict(q['ident'], lineage=name), why={}))
    return last['step']


def _deferral(work, target):
    """target 在本请求里提出、已被延期而还没有送回模型的裁决所附的条件。没有时返回 None。"""
    return next((e['answer']['wake'] for e in work.s['escalations'].values() if e['source'] == target and
                 e.get('ticket') and not e.get('scoped_request') and e['status'] == 'answered' and
                 e['answer']['decision'] == 'defer' and not e['delivered']), None)


def set_state(book, key, status, wake):
    """改写一个问题的状态和等待条件，不记尝试。"""
    book.db.execute('update question set status=?, wake=? where key=?', (status, canon(wake), key))


def _restore(work, key, steps):
    """问题回到没有 steps 这些尝试时的状态。原结论 result、basis 没有被 escalated、waiting 改过，仍可沿用。"""
    rows = work.ledger.attempts(key)
    if not rows or rows[-1]['step'] not in steps:
        return
    last = next((a for a in reversed(rows) if a['step'] not in steps), None)
    status, wake = STATUS[last['outcome']] if last else 'open', None
    if status in ('waiting', 'escalated'):          # 那次的等待条件早已被盖掉，只有仍待答复的上报能重写出来
        eid = last['result']['escalation'] if status == 'escalated' else None
        live = (work.s['escalations'].get(eid) or {}).get('status') == 'open'
        status, wake = ('waiting', dict(events=['ruling:' + eid])) if live else ('open', None)
    set_state(work.ledger, key, status, wake)


def _asked(book, key):
    """归并后属于同一问题的全部账目。"""
    return [book.question(r['key']) for r in book.summary() if book.resolve(r['ident'])[0] == key]


def _rearm(book, key):
    """原 wake 只把 waiting 改成 open，条件仍留在账上；新的尝试才会清掉它。"""
    rows, q = _asked(book, key), book.question(key)
    if q and q['status'] == 'open' and q['wake'] and not any(r['status'] == 'waiting' for r in rows):
        book.set_wake(q['ident'], q['wake'])
