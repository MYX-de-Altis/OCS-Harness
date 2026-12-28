"""CLOSE 接线：把 turn_tools 的 phase.close 登记为 Runtime 的阶段末检查器。Python 3.6+。

每次 CLOSE 都重新向宿主取一份当前节点、point=end 的可信投影（ctx 与 source），交给 phase.close
按 phase.obligations 独立重算应办项，不用调度器传来的未完成列表代替。投影里宿主报的事件不直接采信：

  done           事件号须在真实事件账里：已确认并入账的执行回执（调度器日志里 EXECUTE、ADVANCE、RECOVER
                 的 confirmed 回执且已进 seen_events）、执行账 links.execlog 的事件表，或该行动方本人
                 在 WAIT 答复里报的事件（本方为玩家，对方为对方）。
  waive、defer   authorized 一律按授权账重算：事件号须出现在该行动方对 WAIT 的答复里。宿主自报的
                 authorized 不算数。放弃证据 waivers 也从这些已授权的 waive 事件生成。

SURVEY 时的 obligations 由 remember() 存在工作目录，CLOSE 用 recall() 取回对照：上次见过的应办项
不能无结局地消失。没有这份记录、投影取不到或与当前指令对不上、phase.close 拒收，都按未完成交回，
不当作没有应办项。

用法（宿主进程内）::

    import phase_close
    rt = runtime.Runtime(db, ...)
    phase_close.attach(rt, project, due=due)  # project(payload) -> {'ctx': ..., 'source': ...}
                                              # due(payload) -> turn_tools.due.table 的参数（可选）
    # SURVEY 一侧在拿到 phase.survey 的结果后调用：
    phase_close.remember(rt.work, ins['clock'], result['data']['obligations'], ins['id'])
"""
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RECEIPT_KINDS = ('EXECUTE', 'ADVANCE', 'RECOVER')
NAME = 'CLOSE:phase.close'


def _phase():
    if str(ROOT) not in sys.path:
        sys.path.append(str(ROOT))
    import turn_tools
    from turn_tools import phase
    return turn_tools, phase


# SURVEY 时见过的应办项 --------------------------------------------------------
def store_path(work, clock):
    return Path(work) / 'phase' / 'obligations-T{}-S{}.json'.format(clock['turn'], clock['sop'])


def remember(work, clock, obligations, instruction=None):
    """记下本节点 SURVEY 时 phase.survey 给出的 obligations。重新清点时覆盖。"""
    if not (isinstance(obligations, list) and all(isinstance(o, dict) and o.get('id') for o in obligations)):
        raise ValueError('obligations 须为带 id 的对象数组')
    path = store_path(work, clock)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(path) + '.tmp')
    tmp.write_text(json.dumps(dict(clock=dict(turn=clock['turn'], sop=clock['sop']), instruction=instruction,
                                   obligations=obligations), ensure_ascii=False), 'utf8')
    os.replace(str(tmp), str(path))
    return path


def recall(work, clock):
    """取回本节点 SURVEY 时的 obligations。没有记录返回 None（未知，不是空）。"""
    path = store_path(work, clock)
    if not path.is_file():
        return None
    d = json.loads(path.read_text('utf8'))
    if d.get('clock') != dict(turn=clock['turn'], sop=clock['sop']) or not isinstance(d.get('obligations'), list):
        return None
    return d['obligations']


# 事件账与授权账 ---------------------------------------------------------------
def ledgers(sch):
    """从调度器日志读出 (已入账的执行事件, {事件号: 报这条事件的 WAIT 对象集合})。只读。"""
    issued, receipts, replies = {}, set(), {}
    for kind, body in sch.db.execute('select kind, body from journal order by n'):
        body = json.loads(body)
        if kind == 'instruction' and isinstance(body, dict) and body.get('id'):
            issued[body['id']] = body
            continue
        if kind != 'report' or not isinstance(body, dict):
            continue
        ins = issued.get(body.get('id'))
        if not ins:
            continue
        events = [e for e in body.get('events') or [] if isinstance(e, str)]
        if ins['kind'] in RECEIPT_KINDS and body.get('status') == 'confirmed':
            receipts.update(events)
        elif ins['kind'] == 'WAIT':
            for e in events:
                replies.setdefault(e, set()).add(ins.get('to'))
    return receipts & set(sch.s['seen_events']), replies


def execlog_events(path, ids):
    """执行账里已有的事件号。没接执行账返回空集合；接了但打不开返回 None。"""
    if not path or not ids:
        return set()
    if not Path(path).is_file():
        return None
    import formal_write
    execlog, _ = formal_write.registry()
    reg = execlog.Registry(path)
    try:
        return set(reg.known_events(sorted(ids)))
    finally:
        reg.close()


def by_actor(replies, eid, actor, side):
    who = replies.get(eid, set())
    return ('player' in who) if actor == side else (actor in who)


def reconcile(source, side, committed, replies):
    """按事件账和授权账改写投影里的阶段事件。返回 (新 source, waivers, 说明)。"""
    src = dict(source)
    if not isinstance(source.get('events'), list):
        return src, [], []  # 缺事件账：留给 phase.close 报 missing_event_ledger
    events, waivers, notes, seen = [], [], [], set()
    for e in source['events']:
        e = dict(e)
        kind, eid, actor = e.get('kind'), e.get('id'), e.get('actor')
        ref = e.get('obligation_id') or eid
        if kind == 'done':
            if eid not in committed and not by_actor(replies, eid, actor, side):
                notes.append(dict(id=str(ref), why='done_not_in_event_ledger', event=eid))
                continue
        elif kind in ('waive', 'defer'):
            granted = by_actor(replies, eid, actor, side)
            if e.get('authorized') is True and not granted:
                notes.append(dict(id=str(ref), why='{}_not_in_authorization_ledger'.format(kind), event=eid))
            e['authorized'] = granted
            if kind == 'waive' and granted and e.get('obligation_id') and ref not in seen:
                seen.add(ref)
                waivers.append(dict(id=ref, actor=actor, event_id=eid))
        events.append(e)
    src['events'] = events
    return src, waivers, notes


# 处理器 -----------------------------------------------------------------------
def bind(ctx, ins, s, mode):
    """投影须是本条 CLOSE 指令在当前盘面上的 end 读点。返回对不上的字段。"""
    if not isinstance(ctx, dict):
        return ['ctx']
    want = dict(point='end', instruction_id=ins['id'], snapshot=ins.get('snapshot'), side=s['side'],
                mode=mode, permission=s['permission'])
    bad = [k for k, v in sorted(want.items()) if ctx.get(k) != v]
    if sorted(ctx.get('sides') or []) != sorted(s['sides']):
        bad.append('sides')
    clock = ctx.get('clock') or {}
    for k in ('turn', 'sop'):
        if clock.get(k) != ins['clock'][k]:
            bad.append('clock.' + k)
    if clock.get('first') != s['clock'].get('first'):
        bad.append('clock.first')
    return bad


def merge_due(source, ctx, spec, backed):
    """把 F 的到期项目表并入投影。spec 是 due.table 的参数（不含 ctx、committed 以外的由宿主给）；
    spec['committed'] 只保留真实事件账里有的记录。返回 (新 source, 说明)。"""
    if str(ROOT) not in sys.path:
        sys.path.append(str(ROOT))
    from turn_tools import due
    spec = dict(spec)
    notes, committed = [], []
    for e in spec.pop('committed', None) or []:
        if isinstance(e, dict) and e.get('id') in backed:
            committed.append(e)
        else:
            notes.append(dict(id=str(e.get('id') if isinstance(e, dict) else e), why='due_event_not_in_event_ledger'))
    try:
        r = due.table(ctx, committed=committed, **spec)
    except (ValueError, KeyError, TypeError) as e:
        return source, notes + [dict(why='due_table_rejected', detail=str(e))]
    notes += [dict(why=g['code'], path=g['path']) for g in r['gaps']]
    src = dict(source)
    ph = dict(src.get('phase') or {})
    obs = list(ph.get('obligations') or [])
    have = {o.get('id'): o for o in obs}
    for o in r['data']['obligations']:
        if o['id'] in have:
            if have[o['id']] != o:
                notes.append(dict(id=o['id'], why='due_obligation_conflict'))
            continue
        obs.append(o)
    ph['obligations'] = obs
    src['phase'] = ph
    if isinstance(src.get('events'), list):
        ids = {e.get('id') for e in src['events']}
        src['events'] = list(src['events']) + [e for e in r['data']['events'] if e['id'] not in ids]
    return src, notes


def backed(sch, ids, execlog=None):
    """ids 里已在真实事件账（已入账回执或执行账）里的事件号。SURVEY 与 CLOSE 共用这一口径。
    返回 (集合, 说明)；执行账打不开时记 execlog_unreadable，不当作已入账。"""
    committed, _ = ledgers(sch)
    formal = execlog_events(execlog or sch.s['links'].get('execlog'), set(ids) - committed)
    if formal is None:
        return set(committed), [dict(why='execlog_unreadable')]
    return committed | formal, []


def filter_committed(records, known):
    """source.due.committed 只保留事件号在 known（真实事件账）里的记录。返回 (保留, 说明)。"""
    kept, notes = [], []
    for e in records or []:
        if isinstance(e, dict) and e.get('id') in known:
            kept.append(e)
        else:
            notes.append(dict(id=str(e.get('id') if isinstance(e, dict) else e), why='due_event_not_in_event_ledger'))
    return kept, notes


def collect_duties(source, ctx, known, enumerators=None, pack_dir=None):
    """CLOSE 侧按与 SURVEY 侧（turn_tools.survey_bind）相同的口径重算应办项：先按事件账过滤
    source.due.committed，再跑 duties.collect（内置与登记的枚举器 + 到期表）。返回 (新 source, 说明)。"""
    if str(ROOT) not in sys.path:
        sys.path.append(str(ROOT))
    from turn_tools import duties
    src, notes = dict(source), []
    if isinstance(src.get('due'), dict):
        d = dict(src['due'])
        d['committed'], notes = filter_committed(d.get('committed'), known)
        src['due'] = d
    try:
        out, extra = duties.collect(ctx, src, enumerators, pack_dir)
    except (ValueError, KeyError, TypeError) as e:
        return source, notes + [dict(why='duties_collect_rejected', detail=str(e))]
    return out, notes + [dict(why=g['code'], path=g['path']) for g in extra['gaps']]


def handler(rt, project, execlog=None, due=None, collect=False, enumerators=None, pack_dir=None):
    """生成 CLOSE 处理器。project(payload) 每次调用都须返回新的 {'ctx', 'source'}。
    due(payload) 可选，返回 turn_tools.due.table 的参数（dates、effects、actors、committed 等），
    其到期项并入 phase.obligations、已办的 done 事件并入 events。
    collect 为真时（正式运行配置）与 SURVEY 同口径：投影（due 给出时以它为 source.due）经
    collect_duties 重算应办项，内置枚举器在 SURVEY 时生成的应办项（如 arrival:*）不会被当成消失。"""
    def close(payload):
        ins, s = payload['instruction'], rt.sch.s

        def blocked(why, **extra):
            return dict(status='incomplete', missing=[dict(why=why, **extra)])

        try:
            got = project(payload)
        except Exception as e:  # 宿主投影是外部代码
            return blocked('projection_unavailable', detail=str(e))
        if not isinstance(got, dict) or not isinstance(got.get('source'), dict):
            return blocked('projection_unavailable')
        ctx, source = got.get('ctx'), got['source']
        bad = bind(ctx, ins, s, rt.mode)
        if bad:
            return blocked('projection_stale', fields=bad)
        old = recall(rt.work, ins['clock'])
        if old is None:
            return blocked('survey_obligations_unrecorded')
        committed, replies = ledgers(rt.sch)
        try:
            spec = due(payload) if due else None
        except Exception as e:  # 宿主资料是外部代码
            return blocked('due_unavailable', detail=str(e))
        if due and not isinstance(spec, dict):
            return blocked('due_unavailable')
        ids = {e.get('id') for e in source.get('events') or [] if isinstance(e, dict) and e.get('kind') == 'done'}
        ids |= {e.get('id') for e in (spec or {}).get('committed') or [] if isinstance(e, dict)}
        if collect:
            if spec is not None:
                source = dict(source, due=spec)
            ids |= {e.get('id') for e in (source.get('due') or {}).get('committed') or [] if isinstance(e, dict)}
        formal = execlog_events(execlog or s['links'].get('execlog'), ids - committed)
        notes = []
        if formal is None:
            notes.append(dict(why='execlog_unreadable'))
            formal = set()
        if collect:
            source, more = collect_duties(source, ctx, committed | formal, enumerators, pack_dir)
            notes += more
        elif spec is not None:
            source, more = merge_due(source, ctx, spec, committed | formal)
            notes += more
        src, waivers, more = reconcile(source, s['side'], committed | formal, replies)
        notes += more
        args = dict(row=dict(s['sop'][ins['clock']['sop']]),
                    items={k: dict(id=k, status=i['status']) for k, i in s['items'].items()},
                    unresolved=list(ins.get('unresolved', [])), obligations=old, waivers=waivers)
        tt, phase = _phase()
        try:
            result = tt.run('phase.close', ctx, args, src)
        except ValueError as e:
            return blocked('phase_close_rejected', detail=str(e))
        rep = phase.to_report(result)
        rep['missing'] = list(rep.get('missing') or []) + notes
        if notes and rep['status'] == 'ok':
            rep['status'] = 'open'
        return rep
    close.version = 'phase_close/1'
    return close


def attach(rt, project, execlog=None, due=None, collect=False, enumerators=None, pack_dir=None):
    """登记到 Runtime 的 CLOSE。只读处理器，正式与模拟运行都可用。collect 等参数见 handler。"""
    return rt.register('CLOSE', handler(rt, project, execlog, due, collect, enumerators, pack_dir),
                       effect='read', name=NAME)
