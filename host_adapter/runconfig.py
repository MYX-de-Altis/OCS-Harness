"""把运行处理器装配成一个 Runtime。Python 3.6+。

    rt = runconfig.assemble(db, gate=gate, board=..., observe=..., score=..., plan=..., goals=..., facts=..., save=...)
    loop = runconfig.player_loop(project, host, context, respond, config)   # 对弈者完整循环（经 roles/entry.py）

装配内容（都是已有实现，这里只接线，不重写）：
  VALIDATE   validator：起点盘面指纹 = 执行账对局线终点、启动交接包仍是登记的那一份、剧本与阵营一致
  SURVEY     Runtime.bind_survey(Projection.survey_host, ENUMERATORS, pack_dir)：turn_tools phase.survey +
             duties 内置枚举器 + windows 反应/进击枚举器 + initiative 枚举器（剧本规定先手的回合不再提待决）
  CLOSE      phase_close.attach(collect=True)：与 SURVEY 同一投影、同一口径（duties.collect，due.committed 按事件账过滤）
  EXECUTE/ADVANCE/RECOVER  runtime_for(gate=…, advance=True)：bindings.Executor（effect=write，回执补 spent/random）
  SETTLE     Settlement.from_package（胜负表、规则版本取启动交接包；只计已启用可选规则的条文）
             用户中途声明（roles.options.declare_option）后宿主调 refresh_options(rt)，不必重新装配；漏调时下一次
             SETTLE 也会自行按现行声明重建。已结算的回合不重算
  supervise  Supervision(observe)；impact：accept_loop.impact_source(save, plan, items)
  验收       Feedback（accept_loop.Acceptance）：CLOSE 只剩未决事项时由验收给结局；PlayerLoop(accept=…)
  回执后     突围返回（breakout_rules.arrival_records，带突围时的回合号）、剧本特殊动作回写（special_apply.apply，
             推进后 expire）——结果落在 <work>/formal/，投影读回
  启动交接包 一律经 startup.package.Package：阵营、数据包、先手表、增援日程（arrival_rules.from_package）、胜负表。

配置项都要显式给出（可调用对象，或已存在的 JSON 文件路径），本模块不猜路径：
  board    盘面投影 board(payload, point) → 本读点的阶段资料（感知层产物：host-only 主题的覆盖、阶段事件、事实、
           日期、到期表参数 due、入场选项 entries 等）。不得自报 ctx、pending 等可信字段
  observe  执行后监督观测（host_adapter.observations.BoardObservation 等）
  score    计分证据 score(point)（Settlement 的 observe）
  plan     本回合计划 plan(payload) → ocs-plan/1（方向台/模型发布的 L2 计划）
  goals    验收目标 goals(payload) → {specs, bindings}（L1 绑定）
  facts    验收事实 facts(payload) → acceptance/facts.schema.json
  save     本读点的存档路径 save(payload)（None 表示这次没有观测）
可选：items（任务号→事项号补充映射）、breakout_entry(record) → 返回入场选项、specials(dict(instruction, receipt))
→ [{event_id, effects}]、mp_origin（对局线起点本环节已用 MP 的声明 {snapshot, mp}）。
缺必需项时 assemble 抛 ConfigMissing，missing 列出每项的用途与原因；check() 只核对不装配。
"""
import copy
import json
import os
import sys
from pathlib import Path

from model.core import H, need

for _p in (str(H), str(H / 'loop')):
    if _p not in sys.path:
        sys.path.append(_p)

from loop.runtime import Yield, RECEIPTS            # noqa: E402

REQUIRED = dict(
    board='SURVEY/CLOSE 的盘面投影（感知层产物）：本读点的阶段资料',
    observe='执行后监督观测（Supervision）',
    score='SETTLE 的独立计分证据（Settlement.from_package 的 observe）',
    plan='本回合计划（ocs-plan/1，方向台或已发布的 L2 计划）',
    goals='验收目标集与 L1 绑定 {specs, bindings}',
    facts='验收事实（acceptance/facts.schema.json）',
    save='执行后观测用的存档路径（impact 的 reader.read_save）')
OPTIONAL = dict(
    items='计划任务号 → 调度器事项号的补充映射',
    breakout_entry='突围返回的入场选项（区域资料或剧本）',
    specials='已确认回执对应的剧本特殊动作效果',
    mp_origin='对局线起点本环节已用 MP 的声明（07.04）')
TRUSTED = ('ctx', 'pending', 'calendar', 'turn_weather', 'initiative', 'vsav', 'special_state')
FOLDER = 'formal'


class ConfigMissing(ValueError):
    def __init__(self, missing):
        self.missing = missing
        ValueError.__init__(self, '正式运行配置缺项：' + '；'.join(
            '{}（{}）：{}'.format(m['item'], m['use'], m['why']) for m in missing))


def source_of(spec):
    """配置项 → (可调用对象 或 None, 原因)。文件路径须已存在；不接受空值、不猜路径。"""
    if spec is None:
        return None, '未给出'
    if callable(spec):
        return spec, None
    if isinstance(spec, (str, Path)):
        path = Path(spec)
        if not path.is_file():
            return None, '文件不存在：' + str(path)

        def load(*_):
            return json.loads(path.read_text('utf-8-sig'))
        load.path = str(path)
        return load, None
    return None, '须为可调用对象或 JSON 文件路径'


def check(items, gate=None, permission='execute', package=None):
    """只核对配置项，返回缺项 [{item, use, why}]。"""
    out = []
    for k, use in sorted(REQUIRED.items()):
        fn, why = source_of(items.get(k))
        if fn is None:
            out.append(dict(item=k, use=use, why=why))
    if permission == 'execute' and gate is None:
        out.append(dict(item='gate', use='正式写入入口（vassal Gate）', why='席位有执行权但没有给写入入口'))
    if package is None:
        out.append(dict(item='startup', use='启动交接包（Package）', why='对局没有登记启动交接包，调用方也没有给'))
    return out


def package_of(s, package=None):
    """本局启动交接包。对局登记了启动引用时按引用重开并核对封存；调用方另给的须是同一份。"""
    ref = s.get('startup')
    if ref:
        from startup.package import Package
        pkg = Package.open(ref['project'], ref['seal'])
        need(package is None or package.ref() == pkg.ref(), '调用方给的启动交接包不是对局登记的那一份')
        return pkg
    return package



def initiative(req, source, pack_dir=None):
    """initiative 主题枚举器。剧本规定了先手的回合不提待决；未规定且尚未结算时报缺口，不当作已定。"""
    from turn_tools.core import Query
    from turn_tools import duties
    q = Query(req['ctx'], source, pack_dir=pack_dir)
    info = source.get('initiative')
    data = dict(obligations=[], choices=[])
    turn, first = q.clock['turn'], q.clock['first']
    if not isinstance(info, dict) or info.get('turn') != turn:
        q.gap('initiative_rule_unknown', 'initiative')
    elif info.get('fixed') is not None:
        if first not in (None, info['fixed']):
            q.gap('initiative_conflicts_scenario', 'clock', 'first')
        q.refs += ['OCS 4.3 2.3', 'initiative:fixed:{}:T{}'.format(info.get('source'), turn)]
    elif first is not None:
        q.refs += ['OCS 4.3 2.3', 'initiative:resolved:T{}:{}'.format(turn, first)]
    else:
        q.gap('initiative_roll_unresolved', 'initiative', turn)   # 2.3 掷骰由执行器 initiative 动作办，胜方再选
    return duties.result(q, data)


def enumerators():
    from turn_tools import windows
    out = {k: list(v) for k, v in windows.ENUMERATORS.items()}
    out['initiative'] = [('runconfig.initiative', initiative)]
    return out


# ---- 回执后的登记：突围返回与剧本特殊动作 ----------------------------------------------------------
class Afterwards(object):
    """回执入账后的登记。结果写在 <work>/formal/，投影读回；同一事件、同一返回号只登记一次。"""

    def __init__(self, rt, gate=None, breakout_entry=None, specials=None):
        self.rt, self.gate = rt, gate
        self.entry, self.specials = breakout_entry, specials
        self.dir = Path(rt.work) / FOLDER

    def _read(self, name, default):
        p = self.dir / name
        return json.loads(p.read_text('utf8')) if p.is_file() else copy.deepcopy(default)

    def _write(self, name, data):
        self.dir.mkdir(parents=True, exist_ok=True)
        p = self.dir / name
        tmp = Path(str(p) + '.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), 'utf8')
        os.replace(str(tmp), str(p))

    def returns(self):
        return self._read('breakout.json', dict(records={}, unresolved={}))

    def special(self):
        return self._read('special.json', dict(state={}, gaps=[]))

    def checkpoint(self, snapshot):
        if self.gate is None or not snapshot:
            return {}
        path = self.gate.reg.locate(snapshot)
        cp = Path(path).with_name('checkpoint.json') if path else None
        return json.loads(cp.read_text('utf-8')) if cp and Path(path).name == 'turn.vsav' and cp.is_file() else {}

    def __call__(self, ins, report):
        s = self.rt.sch.s
        if report.get('status') != 'confirmed' or s['frozen'] or s['confirm'] or ins['kind'] not in RECEIPTS:
            return None
        orig = ins['frozen']['instruction'] if ins['kind'] == 'RECOVER' else ins
        out = {}
        cp = self.checkpoint(s['snapshot'])
        rows = cp.get('returns') or (cp.get('field') or {}).get('returns') or []
        if rows:
            out['breakout'] = self.breakout(rows, orig['clock']['turn'])
        if self.specials is not None:
            out['special'] = self.apply_special(orig, report)
        if orig['kind'] == 'ADVANCE':
            out['expired'] = self.expire(s['clock'])
        return out

    def breakout(self, rows, turn):
        from vassal import breakout_rules
        book = self.returns()
        side = self.rt.sch.s['side']
        new = [r for r in rows if r.get('side') == side and r.get('id') not in book['records']
               and r.get('id') not in book['unresolved']]
        for r in new:
            opts = self.entry(dict(record=copy.deepcopy(r), turn=turn)) if self.entry else None
            if not isinstance(opts, list):
                book['unresolved'][r['id']] = dict(record=r, turn=turn, why='突围返回的入场选项未知（区域资料或剧本）')
                continue
            for rec in breakout_rules.arrival_records([r], side, turn, opts):
                book['records'][rec['id']] = rec
        self._write('breakout.json', book)
        return dict(records=sorted(book['records']), unresolved=sorted(book['unresolved']))

    def apply_special(self, ins, report):
        from turn_tools import special_apply
        book = self.special()
        rows = self.specials(dict(instruction=copy.deepcopy(ins), receipt=copy.deepcopy(report))) or []
        done = []
        for row in rows:
            r = special_apply.apply(book['state'], row['event_id'], row.get('effects') or [], report)
            if r['gaps']:
                book['gaps'].append(dict(event_id=row['event_id'], gaps=r['gaps']))
            else:
                book['state'] = r['state']
                done += r['changed']
        self._write('special.json', book)
        return dict(changed=done, gaps=book['gaps'])

    def expire(self, clock):
        from turn_tools import special_apply
        book = self.special()
        if not book['state'].get('active'):
            return []
        r = special_apply.expire(book['state'], clock)
        book['state'] = r['state']
        self._write('special.json', book)
        return r['expired']


# ---- 盘面投影：SURVEY 与 CLOSE 共用 ----------------------------------------------------------------
class Projection(object):
    """当前读点的可信 ctx 与 source。可信部分取调度器、启动交接包、执行账；board 只给感知层的阶段资料。
    due.committed 与阶段事件在两侧都按同一事件账过滤：SURVEY 读点在这里用 phase_close.backed / filter_committed /
    reconcile，CLOSE 读点由 phase_close.handler(collect=True) 用同一组函数过滤并把原因写进 missing。"""

    def __init__(self, rt, pkg, board, gate=None, afterwards=None):
        self.rt, self.pkg, self.board, self.gate, self.after = rt, pkg, board, gate, afterwards
        self.notes = []

    def actor(self, row, clock, due):
        role = row['segment_actor']
        if role in ('first', 'second'):
            first = clock.get('first')
            if first is None:
                return None
            return first if role == 'first' else next(x for x in self.rt.sch.s['sides'] if x != first)
        return ((due or {}).get('actors') or {}).get(row['segment'])

    def ctx(self, payload, point, due):
        from .settlement import current_rev
        ins, s = payload['instruction'], self.rt.sch.s
        clock = dict(turn=ins['clock']['turn'], sop=ins['clock']['sop'], first=s['clock']['first'])
        b = self.pkg.binding()
        rev = current_rev(self.pkg)            # 含用户声明的可选规则：声明后读点的规则版本随之改变
        return dict(schema='ocs.handoff/1', game_id=s['links'].get('session') or s['game'], game=s['game'],
                    side=s['side'], sides=list(s['sides']), actor=self.actor(s['sop'][clock['sop']], clock, due),
                    viewer=s['side'], branch=s['branch'], mode=self.rt.mode, permission=s['permission'],
                    clock=clock, point=point, instruction_id=ins['id'], snapshot=ins['snapshot'],
                    module_id=b['module_id'], scenario_id=b['scenario_id'], pack_id=b['pack_id'],
                    pack_version=b['pack_version'], rules_rev=rev, memory_seq=None, plans={})

    def calendar(self, raw, clock):
        import initiative as ini
        from turn_tools import arrival_rules
        sched = self.rt.sch.s.get('initiative') or {}
        first = {int(k): v for k, v in (sched.get('turns') or {}).items() if v}
        kw = {k: raw[k] for k in ('timeline', 'pieces', 'resources', 'entries', 'amendments') if k in raw}
        now = dict(turn=clock['turn'], sop=clock['sop'], first=clock['first'] or ini.fixed(sched, clock['turn']))
        return arrival_rules.from_package(self.pkg, self.rt.sch.s['side'], now=now, first=first, **kw)

    def view(self, payload, point):
        import phase_close
        import initiative as ini
        s = self.rt.sch.s
        raw = self.board(copy.deepcopy(payload), point)
        need(isinstance(raw, dict), '盘面投影须返回对象')
        bad = sorted(set(raw) & set(TRUSTED))
        need(not bad, '盘面投影不得自报可信字段：' + '、'.join(bad))
        if self.after is not None:
            br = self.after.returns()
            if br['unresolved']:
                raise Yield('breakout_return_unregistered', 'operator', unresolved=br['unresolved'],
                            note='突围成功的返回尚未登记为到期事项：缺入场选项，须由区域资料或剧本给出后再续跑')
            sp = self.after.special()
            if sp['gaps']:
                raise Yield('special_effect_unapplied', 'operator', gaps=sp['gaps'],
                            note='已确认的剧本特殊动作没能回写图边，资料补齐前不清点')
        ctx = self.ctx(payload, point, raw.get('due'))
        src = copy.deepcopy(raw)
        ids = {e.get('id') for e in src.get('events') or [] if isinstance(e, dict) and e.get('kind') == 'done'}
        due = src.get('due')
        if isinstance(due, dict):
            ids |= {e.get('id') for e in due.get('committed') or [] if isinstance(e, dict)}
        execlog = self.gate.ctx.get('execlog') if self.gate is not None else None
        start = point == 'start'      # CLOSE 侧由 phase_close 用同一组函数自行过滤并写明原因
        known, notes = phase_close.backed(self.rt.sch, ids, execlog) if start else (set(), [])
        if isinstance(due, dict):
            src['due'] = dict(due)
            if start:
                src['due']['committed'], more = phase_close.filter_committed(due.get('committed'), known)
                notes += more
            if self.gate is not None and self.rt.providers('ADVANCE', quiet=True):
                # 回合推进由调度器的 ADVANCE 经写入入口办（gate.advance 发同一事件号 ADV.T<n>.0，回执由执行账核验），
                # 在 CLOSE 之后；不再把它当作本节点要由模型另办的 L1 事项
                adv = 'ADV.T{}.0'.format(ins_clock(payload)['turn'] + 1)
                na = list(src['due'].get('not_applicable') or [])
                if adv not in [x.get('event_id') for x in na]:
                    na.append(dict(event_id=adv, source_ref='scheduler:ADVANCE->vassal.gate.advance'))
                src['due']['not_applicable'] = na
        if start:
            _, replies = phase_close.ledgers(self.rt.sch)
            src, _, more = phase_close.reconcile(src, s['side'], known, replies)
            notes += more
        self.notes = notes
        clock = ctx['clock']
        sched = s.get('initiative')
        src.update(ctx=ctx, pending=copy.deepcopy(s['pending']),
                   turn_weather=copy.deepcopy((s.get('turn_weather') or {}).get(str(clock['turn']))),
                   initiative=dict(turn=clock['turn'], fixed=ini.fixed(sched, clock['turn']),
                                   source=(sched or {}).get('source')),
                   calendar=self.calendar(raw, clock))
        if src['turn_weather'] is None:
            src.pop('turn_weather')
        if self.after is not None:
            recs = self.after.returns()['records']
            if recs:
                have = {r.get('id') for r in src.get('returns') or []}
                src['returns'] = list(src.get('returns') or []) + [r for k, r in sorted(recs.items()) if k not in have]
            state = self.after.special()['state']
            if state:
                src['special_state'] = state
                for k in ('network_state', 'networks'):
                    if k in state:
                        src[k] = copy.deepcopy(state[k])
        if self.gate is not None and ins_snapshot(payload):
            path = self.gate.reg.locate(ins_snapshot(payload))
            if path:
                src['vsav'] = str(path)
        return dict(ctx=ctx, source=src)

    def survey_host(self, payload):
        return self.view(payload, 'start')

    def close_host(self, payload):
        return self.view(payload, 'end')

    def legal_host(self, payload):
        """L1 备料的候选来源：与 SURVEY 同一投影（start 读点），actions.legal 的参数取盘面投影 legal[事项]
        （感知层/方向台给出该事项的操作范围、单位、目标、预留）。缺了由 legal_bind 记为未知，不当作没有候选。"""
        try:
            got = self.view(payload, 'start')
        except Yield as y:
            raise ValueError('投影暂不可用：{}'.format(y.reason))
        focus = payload['instruction'].get('focus')
        args = (got['source'].get('legal') or {}).get(focus)
        if not isinstance(args, dict):
            raise KeyError('盘面投影没有给出事项 {} 的候选参数（legal）'.format(focus))
        ref = self.rt.sch.s.get('startup')
        if ref:                                # 核算候选时按本局已启用的可选规则（vassal/ground_combat.context_options）
            got['source']['startup'] = dict(project=ref['project'], seal=ref['seal'])
        return dict(got, args=copy.deepcopy(args))


def ins_snapshot(payload):
    return payload['instruction'].get('snapshot')


def ins_clock(payload):
    return payload['instruction']['clock']


def explain(provider):
    """清点未完成时把缺口一并交回（survey_bind 存在 <work>/phase/ 的记录），不只说“未完成”。"""
    fn = provider.fn

    def phase_survey(payload):
        out = fn(payload)
        if out.get('status') != 'ok':
            clock = payload['instruction']['clock']
            f = Path(payload['work']) / 'phase' / 'T{}-{}-survey.json'.format(clock['turn'], clock['sop'])
            rec = json.loads(f.read_text('utf8')) if f.is_file() else {}
            if rec.get('instruction') == payload['instruction']['id']:
                raise Yield('survey_incomplete', 'operator', by=provider.name, gaps=rec.get('gaps') or [],
                            note='清点有缺口（缺资料或缺枚举器），未报回；补齐后再续跑')
        return out
    phase_survey.version = getattr(fn, 'version', None)
    provider.fn = phase_survey
    return provider


# ---- 起点检查 ------------------------------------------------------------------------------
def validator(rt, pkg, gate=None):
    """VALIDATE：起点盘面指纹与执行账一致、启动交接包未变、剧本与阵营一致。缺一项即不通过并写明原因。"""
    def validate(p):
        from .seat import startup_for
        problems = []
        if gate is None:
            if p['permission'] == 'execute':
                problems.append('没有写入入口，无法核对起点盘面指纹')
        elif gate.reg.head() != p['status']['snapshot']:
            problems.append('起点盘面指纹与执行账对局线终点不符')
        s = rt.sch.s
        if not s.get('startup'):
            problems.append('对局没有登记启动交接包')
        else:
            try:
                seat = startup_for(s)
                need(pkg is None or seat['ref'] == pkg.ref(), '装配用的启动交接包不是对局登记的那一份')
            except (ValueError, OSError) as e:
                problems.append('启动交接包核对失败：' + str(e))
        if pkg is not None and set(pkg.sides()) != set(p['sides']):
            problems.append('阵营与启动交接包不符')
        return dict(status='failed' if problems else 'ok', problems=problems)
    validate.version = 'runconfig.validate/1'
    return validate



def feedback_class():
    from .accept_loop import Acceptance

    class Feedback(Acceptance):
        """正式配置的验收：CLOSE 由 phase.close 办；它只剩未决事项（why=unresolved）时，由验收给结局。
        结局底稿（base.resolve）取 phase.close 的结论；其他漏项仍交回，不由验收盖过。"""
        reasons = ('no_handler', 'close_omissions')

        def __init__(self, close, plan, goals, facts, memory=True):
            self.close, self.plan, self.goals, self.facts = close, plan, goals, facts
            Acceptance.__init__(self, self.material, kinds=('CLOSE',), memory=memory)

        def material(self, p):
            rep = self.close(p)
            missing = rep.get('missing') or []
            if not missing or any(m.get('why') != 'unresolved' or not m.get('id') for m in missing):
                return None
            plan, goals, facts = self.plan(p), self.goals(p), self.facts(p)
            need(plan is not None, '缺本回合计划')
            need(isinstance(goals, dict) and 'specs' in goals and 'bindings' in goals, '验收目标须给 specs 与 bindings')
            need(facts is not None, '缺验收事实')
            return dict(plan=plan, specs=goals['specs'], bindings=goals['bindings'], facts=facts,
                        base=dict(status='ok', resolve=dict(rep.get('resolve') or {})))
    return Feedback


# ---- 装配 --------------------------------------------------------------------------------
def assemble(db, gate=None, package=None, strict=True, handlers=None, limits=None, **items):
    """装配正式运行配置并返回 Runtime（rt.formal 里有投影、验收和未接项）。strict 时缺必需项抛 ConfigMissing。"""
    from .bindings import runtime_for
    from .settlement import Settlement
    import phase_close
    import scheduler
    unknown = sorted(set(items) - set(REQUIRED) - set(OPTIONAL))
    need(not unknown, '未知的配置项：' + '、'.join(unknown))
    sch = scheduler.Scheduler(Path(db))
    try:
        s = copy.deepcopy(sch.s)
    finally:
        sch.db.close()
    need(s, '尚未建立对局')
    pkg = package_of(s, package)
    missing = check(items, gate, s['permission'], pkg)
    if strict and missing:
        raise ConfigMissing(missing)
    fn = {k: source_of(items.get(k))[0] for k in list(REQUIRED) + list(OPTIONAL) if k != 'mp_origin'}
    unwired = []
    if gate is not None and items.get('mp_origin') is not None:
        mp = items['mp_origin']
        need(isinstance(mp, dict) and mp.get('snapshot') and isinstance(mp.get('mp'), dict),
             'mp_origin 须为 {snapshot, mp}')
        gate.ctx['mp_origin'] = copy.deepcopy(mp)
    else:
        unwired.append(dict(item='mp_origin', why='未声明对局线起点本环节已用 MP：跨批 MP 起点核不出时按未知'))
    settlement = Settlement.from_package(pkg, fn['score']) if pkg is not None and fn['score'] else None
    impact = dict(save=fn['save'], plan=fn['plan'], items=items.get('items')) if fn['save'] and fn['plan'] else None
    rt = runtime_for(db, gate=gate, settlement=settlement, observe=fn['observe'], handlers=handlers,
                     advance=gate is not None, impact=impact, limits=limits)
    try:
        if not rt.handlers.get('VALIDATE'):
            rt.register('VALIDATE', validator(rt, pkg, gate), effect='read', name='VALIDATE:runconfig')
        after = Afterwards(rt, gate, fn['breakout_entry'], fn['specials'])
        enum = enumerators()
        pack_dir = pkg.pack()['pack_dir'] if pkg is not None else None
        execlog = gate.ctx.get('execlog') if gate is not None else None
        proj = None
        if fn['board'] and pkg is not None:
            proj = Projection(rt, pkg, fn['board'], gate, after)
            explain(rt.bind_survey(proj.survey_host, enumerators=enum, pack_dir=pack_dir))
            rt.bind_legal(proj.legal_host, pack_dir=pack_dir)
            close = phase_close.handler(rt, proj.close_host, execlog, None, True, enum, pack_dir)
            rt.register('CLOSE', close, effect='read', name=phase_close.NAME)
        else:
            close = None
        orig = rt.after_report

        def after_report(ins, report, before):
            hit = orig(ins, report, before)
            done = after(ins, report)
            return dict(hit or {}, formal=done) if done else hit
        rt.after_report = after_report
        accept = None
        if close is not None and fn['plan'] and fn['goals'] and fn['facts']:
            accept = feedback_class()(close, fn['plan'], fn['goals'], fn['facts'])
        rt.formal = dict(projection=proj, afterwards=after, accept=accept, package=pkg, missing=missing,
                         unwired=unwired, enumerators=sorted(enum), settlement=settlement)
        return rt
    except Exception:
        rt.close()
        raise


def refresh_options(rt):
    """宿主在 roles.options.declare_option 之后调用：按现行可选规则就地重建 SETTLE 计分表。
    返回 {changed, options, rules_rev, skipped, pending}；没有接 SETTLE 时返回 None。不重算已结算的回合。
    盘面投影的规则版本、参数单的选规每次使用时现取，不需要刷新。"""
    s = (getattr(rt, 'formal', None) or {}).get('settlement')
    if s is None:
        return None
    changed = s.refresh()
    return dict(changed=changed, options=list(s.options), rules_rev=s.effective_rev,
                skipped=copy.deepcopy(s.skipped), pending=copy.deepcopy(s.pending))


def receive_return(rt, gate, review, verify):
    """→ 接收对方回档。review 是 session/rewind.check（经 observations.review_return）的核对结果。
    先经 observations.accept_return 报回调度器（来源未证实时记 lineage=unverified 和 recheck，见 scheduler.record_return），
    再把执行账对局线改到回档存档（Gate.adopt_return，只认调度器记下的那条交档）。中途中断后重调只补没做完的一步。"""
    from .observations import accept_return
    out = accept_return(rt, review, verify)
    if out.get('state') not in ('accepted', 'unchanged'):
        return out
    rt.sch.load()
    s = rt.sch.s
    rec = rt.sch.unverified_return()
    if rec is None:
        need(gate.reg.head() == s['snapshot'], '调度器盘面与执行账对局线不符，且没有可接入的交档记录')
        return dict(out, line=dict(head=gate.reg.head(), adopted=False))
    return dict(out, line=gate.adopt_return(review['returned']['path'], rec))


def player_loop(project, host, context, respond, accept=None, **kw):
    """对弈者完整循环：经 roles/entry.player_loop（角色核对、经验检索），验收取 rt.formal['accept']。"""
    from roles import entry
    acc = accept if accept is not None else (getattr(host.rt, 'formal', None) or {}).get('accept')
    need(acc is not None, '正式运行配置没有验收：缺 plan、goals 或 facts，或没有盘面投影')
    return entry.player_loop(project, host, context, respond, accept=acc, **kw)
