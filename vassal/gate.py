"""正式盘面的唯一写入入口。一次只让一个批次落子，先核后写，结果按固定规则处置，回执交调度器。

  python -B gate.py --context ctx.json submit  INSTRUCTION.json      EXECUTE（batch 或 resume）与 ADVANCE
  python -B gate.py --context ctx.json recover INSTRUCTION.json [--exited]   RECOVER，续接没有了结的批次
  python -B gate.py --context ctx.json compile BATCH.json            试编译原生动作列表或参数单（需 profile），不启动 VASSAL、不掷骰
  python -B gate.py --context ctx.json receipt < {"instruction":..,"receipt":{"source":目录}}   回执核验器
  python -B gate.py --context ctx.json start   SOURCE.vsav           登记对局线起点
  python -B gate.py --context ctx.json moved                         盘面是否已在写入入口之外被改动，只读

ctx.json：execlog（执行账）、root（输出根目录）、side、sides、authority，可选 profile、module、engine、
calendar、allow、overrides、native、max_steps、max_tasks。相对路径按该文件所在目录解析。
不写入起点存档和任何官方存档，输出只进 root 下的新目录。用户明确指定要覆盖自己的存档时，落子入账之后另写一份过去，见 execlog.write_back。
"""
import argparse
import copy
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import check
import l0
import execlog
import manual
from execlog import Busy, need, read
from split import split

# 批次结果处置规则。左边是执行器看到的情形，右边是交给调度器的回执状态和账上的批次状态。
DISPOSITION = {
    'precheck': ('rejected', None, '结构、去重、规则、资源或权限核算不通过。没有写入任何东西，账上不留批次'),
    'refused': ('rejected', 'refused', '编译或结算在掷骰和落子之前拒绝。没有改动盘面，选规没有变化时同一批次再交仍是拒绝'),
    'published': ('confirmed', 'published', '全部分段发布并通过独立回放'),
    'pending': ('confirmed', 'published', '执行到待决或未知分支即停。回执带 pending 或 more，未执行的分段作废'),
    'moved': ('rejected', None, '盘面已在写入入口之外被改动（用户自己走子等）。没有写入，先登记或放弃那份改动，见 manual.py'),
    'partial': ('confirmed', 'published', '前面的分段已发布，后面某段在掷骰和落子之前被拒绝。回执带 more 和 why'),
    'engine': ('retry', 'started', '原生执行、发布或回放失败。批次内容没有被否定，原样重做，骰从恢复日志取回'),
    'dice_unpublished': ('unclear', 'started', '已经掷过骰但没有发布。不得改批次、不得换目录，只能恢复原批'),
    'stale_lock': ('unclear', 'started', '恢复日志里留有执行中标记，上次进程可能没有正常退出'),
    'lost': ('unclear', None, '账上找不到这一批，无法确认是否执行过，交人工核对'),
}
RECEIPT = ('status', 'start', 'snapshot', 'events', 'pending', 'first', 'more', 'defects', 'why', 'clock',
           'batch_sha', 'source', 'native_sop')


def load_native():
    import native
    return native


def engine_runner(ctx):
    """默认执行器：vassal/turn.py。输入存档和模组只读。"""
    import turn
    native = load_native()
    mod = Path(ctx['module']) if ctx.get('module') else native.MOD
    eng = Path(ctx['engine']) if ctx.get('engine') else native.ENGINE
    return lambda src, request, out: turn.run(Path(src), request, Path(out), mod, eng)


def dry_compile(src, batch, module=None, first=None):
    """把原生动作列表在内存里的盘面副本上编译一遍。不启动 VASSAL，不产生正式骰，不写入任何存档。

    本机掷骰用占位骰代入，只为走通后续 lookup 的参数检查，占位结果不返回。
    first 是 Gate.known_first 给的先手，与真正执行时交给执行器的相同。
    """
    native = load_native()
    from board import Board
    from actions import Plan, ledger
    src = Path(src)
    board = Board(native.segment.read(src)[1])
    cp = src.with_name('checkpoint.json')
    prev = read(cp) if src.name == 'turn.vsav' and cp.is_file() else {}
    trial = copy.deepcopy(batch)
    deferred = []
    for a in trial:
        if a['action']=='note' and a.get('source')=='vassal':
            del a['source']
        if a['action'] == 'roll' and a.get('source') in ('local', 'vassal'):
            del a['source']
            a['dice'] = [1] * a['count']
            deferred.append(a['event'])
    with tempfile.TemporaryDirectory() as tmp:
        plan = Plan(board, native.catalog(Path(module) if module else native.MOD), ledger.Journal(Path(tmp), 'Dry'), prev, first)
        plan.compile(trial)
    by_event, cur = {}, None
    for ins in plan.instructions:
        if ins[0] == 'step':
            cur = trial[ins[1]]['event']
            by_event[cur] = []
        else:
            by_event[cur].append(ins[0])
    return dict(steps=len(trial), instructions=sum(map(len, by_event.values())), native=by_event,
                actions=[dict(event=a['event'], action=a['action'], task=a.get('task')) for a in trial],
                sop=plan.phases, pending=plan.pending, deferred_rolls=deferred)


def order_id(batch_sha, k=0):
    """写入入口给参数单第 k 段的批次号，也是该段编译出的事件号前缀。"""
    return 'B{}s{}'.format(batch_sha[:10], k)


class _DryDice:
    """试编译用的骰账：录入的骰照用；本机骰一律代入占位 1 并记下事件号。不写任何文件。"""

    def __init__(self):
        self.deferred = []

    def order(self, k, detail):
        return {}

    def roll(self, k, parent, count, values=None, local=False):
        if local:
            self.deferred.append(k)
            values = [1] * count
        values = list(values)
        return dict(d6=values, total=sum(values), source='system' if local else 'recorded')


def dry_compile_intent(src, intent, module=None, board=None):
    """把参数单信封（turn.py resolve 的 intent）在内存里的盘面副本上编译一遍。不启动 VASSAL，不写入任何文件。

    返回编译出的原生动作序列（事件号、动作、所属任务，不含骰值和结果）、待决、待决后留在队列里的任务和占位骰。
    遇待决即停，与真实执行一样只编出待决之前的合法前缀。第一个占位骰之后的分支取决于实际骰。
    board 只给替身执行器用：存档无法解析时直接给出起点盘面（编译在其副本上进行）。
    """
    native = load_native()
    from board import Board
    from actions import Plan
    from resolve import Resolver
    src = Path(src)
    need(intent.get('origin') == execlog.sha(src), '参数单信封的起点指纹与存档不符')
    board = Board(native.segment.read(src)[1]) if board is None else copy.deepcopy(board)
    prev = Gate.previous(src)
    dice = _DryDice()
    plan = Plan(board, native.catalog(Path(module) if module else native.MOD), dice, prev)
    actions, field = Resolver(plan, copy.deepcopy(intent), prev).execute()
    by_event, cur = {}, None
    for ins in plan.instructions:
        if ins[0] == 'step':
            cur = actions[ins[1]]['event']
            by_event[cur] = []
        else:
            by_event[cur].append(ins[0])
    return dict(steps=len(actions), instructions=sum(map(len, by_event.values())), native=by_event,
                actions=[dict(event=a['event'], action=a['action'], task=a.get('task')) for a in actions],
                sop=plan.phases, pending=plan.pending, deferred_rolls=dice.deferred,
                queue=[t.get('_origin') for t in field.get('queue', [])])


def rule_options(ctx):
    """本局此刻已启用的选规：启动时经用户确认的加上用户中途声明的，见 ground_combat.context_options。
    None = 宿主没有给，与没有启用相同。"""
    import ground_combat
    return ground_combat.context_options(ctx)


def dry_compile_order(src, batch, profile, profile_sha=None, module=None, oid=None, board=None, options=None):
    """参数单试编译。事件号前缀默认与写入入口第 0 段相同，便于与实际发布的动作逐条比对。
    options 为本局选规（rule_options(ctx)），None 时结算器按没有启用任何选规处理。"""
    need(l0.kind(batch) == 'order', '只试编译参数单')
    bad = l0.validate(batch)
    need(not bad, '；'.join(bad))
    need(profile, '参数单试编译需要区域资料 profile')
    if not isinstance(profile, dict):
        profile_sha = profile_sha or execlog.sha(profile)
        profile = read(profile)
    need(profile_sha, '参数单试编译需要区域资料指纹')
    start = execlog.sha(src)
    req = l0.request(batch, start, oid or order_id(l0.digest(batch)), profile, profile_sha, options)
    return dict(dry_compile_intent(src, req['intent'], module, board), start=start, batch_sha=l0.digest(batch))


def compare_compiled(compiled, actions):
    """试编译结果与实际发布的动作列表（request.json 的 request.actions）逐条比对事件号、动作和所属任务。

    第一个占位骰之后的步骤取决于实际骰，不比对，计入 unchecked；没有比对到的部分不算一致。
    实际动作多于试编译（例如待决之后还有步骤）或少于试编译，都记为缺陷。
    """
    want = [(a['event'], a['action'], a.get('task')) for a in compiled['actions']]
    got = [(a['event'], a['action'], a.get('task')) for a in actions]
    cut = len(want)
    for i, (event, action, _) in enumerate(want if 'queue' in compiled else []):    # 原生动作列表不随骰分支
        if action == 'roll' and event in compiled.get('deferred_rolls', []):
            cut = i + 1
            break
    defects = ['第 {} 步：试编译 {}，实际 {}'.format(i, w, g) for i, (w, g) in enumerate(zip(want[:cut], got[:cut])) if w != g]
    if len(got) < cut:
        defects.append('实际动作只有 {} 步，试编译有 {} 步'.format(len(got), cut))
    unchecked = max(len(got), len(want)) - cut
    if cut == len(want) and len(got) > len(want):
        defects.append('实际动作多出 {} 步：{}'.format(len(got) - len(want), [g[0] for g in got[len(want):]]))
        unchecked = 0
    status = 'mismatch' if defects else 'unverified' if unchecked else 'match'
    return dict(ok=status == 'match', status=status, checked=min(cut, len(got)), unchecked=unchecked, defects=defects)


def track_date(track, start, turn):
    """第 turn 回合的日期。start 是 {turn, month, day[, year]}，即某一回合对应的日期轨读数。"""
    days = sorted(int(d) for d in track['days'])
    skip = {int(m): v for m, v in (track.get('skip') or {}).items()}
    month, day, year, n = start['month'], start['day'], start.get('year'), start.get('turn', 1)
    need(1 <= month <= 12 and day in days and day not in skip.get(month, []) and type(turn) == int and turn >= n,
         '日历起点不在日期轨上，或目标回合早于起点')
    for _ in range(turn - n):
        rest = [d for d in days if d > day and d not in skip.get(month, [])]
        if rest:
            day = rest[0]
        else:
            month = month % 12 + 1
            year = year + 1 if year is not None and month == 1 else year
            day = next(d for d in days if d not in skip.get(month, []))
    return dict(month=month, day=day, year=year)


def rollover(cal, track, board, turn):
    """跨回合时回合标志和月份标志的去处。标志按名称在日期轨图版上唯一确定，认不准就拒绝。"""
    need(track and cal.get('start'), '跨回合推进需要 calendar.start（某回合对应的月、日）和模组的日期轨资料')
    new = track_date(track, cal['start'], turn)
    old = track_date(track, cal['start'], turn - 1)

    def marker(key):
        if cal.get(key):
            return cal[key]
        found = [k for k, u in board.units.items() if u['name'] == track[key] and u['position'][0] == track['map']]
        need(len(found) == 1, '日期轨图版 {} 上没有唯一的 {} 标志'.format(track['map'], track[key]))
        return found[0]

    def at(kind, value):
        return [track['map']] + list(track[kind][str(value)])

    tm = marker('turn_marker')
    m, x, y = board.units[tm]['position']
    _, ex, ey = at('days', old['day'])
    need(m == track['map'] and abs(x - ex) <= 40 and abs(y - ey) <= 40,
         '回合标志不在第 {} 回合的日期格（{} 日）附近，日历起点与盘面不符'.format(turn - 1, old['day']))
    out = dict(turn_marker=tm, date_position=at('days', new['day']))
    if new['month'] != old['month']:
        out.update(month_marker=marker('month_marker'), month_position=at('months', new['month']))
    return out


class Gate:
    def __init__(self, ctx, runner=None, checker=None, dry=None):
        need(ctx.get('execlog') and ctx.get('root'), '写入入口需要 execlog 和 root')
        self.ctx = ctx
        self.reg = execlog.Registry(ctx['execlog'])
        self.root = Path(ctx['root']).resolve()
        self.runner = runner or engine_runner(ctx)
        self.checker = checker or check.check
        self.dry = dry_compile if dry is None else dry

    def close(self):
        self.reg.close()

    # 入口 ------------------------------------------------------------------
    def start(self, source):
        return dict(head=self.reg.start_line(source))

    def adopt_return(self, source, record):
        """对方回档后把对局线改到回档存档。record 是调度器 record_return 记下的那条交档
        （instruction、snapshot、base、lineage、recheck），只有它在才接：对局线终点须是本方交出的盘面 base、
        没有未了结批次、文件指纹须是记下的 snapshot。来源未证实的标记原样记进执行账 meta.returns。重复调用不重做。"""
        digest = execlog.sha(source)
        need(isinstance(record, dict) and record.get('snapshot') == digest and record.get('base'),
             '调度器没有记下这份交档（record_return），不接入对局线')
        with self.reg.writing('adopt-return:' + str(record.get('instruction'))):
            head = self.reg.head()
            if head == digest:
                return dict(head=head, adopted=False)
            need(not self.reg.unfinished(), '有未了结的批次，先按 RECOVER 核清再接回档')
            need(head == record['base'], '对局线终点不是本方交出的盘面，不能接这份回档')
            self.reg.know(source, digest)
            rows = self.reg.meta('returns') or []
            rows.append(dict(base=head, head=digest, instruction=record.get('instruction'),
                             lineage=record.get('lineage'), recheck=list(record.get('recheck') or []), at=execlog.now()))
            self.reg.meta('returns', rows)
            self.reg.meta('head', digest)
        return dict(head=digest, adopted=True)

    def moved(self):
        """盘面是不是已在写入入口之外被改动。返回说明，没有改动时为空表。"""
        return manual.describe(manual.detect(self.reg))

    def submit(self, ins):
        need(ins.get('kind') in ('EXECUTE', 'ADVANCE') and ins.get('id'), '写入入口只接 EXECUTE 和 ADVANCE 指令')
        need(ins.get('by', 'executor') == 'executor', '该指令由玩家动手（plan_only），执行器不得落子')
        with self.reg.writing(ins['id']):
            open_ = self.reg.unfinished()
            if open_:
                if len(open_) == 1 and self.same_request(open_[0], ins):
                    return self.run(open_[0]['n'], ins)       # 同一批原样重做，仍在原目录
                raise Busy('批次 {} 没有了结（{}），先按 RECOVER 恢复'.format(open_[0]['n'], open_[0]['root']))
            head = self.reg.head()
            need(head, '对局线没有起点，先用 start 登记起点存档')
            if ins.get('snapshot') not in (None, head):
                old = self.lookup(ins)          # 回执丢失后重交：拿回原回执，不重做
                if old and old['receipt']:
                    return old['receipt']
                return self.refuse(head, ['调度器的盘面指纹与执行账的对局线不一致'])
            moved = self.moved()
            if moved:
                return self.refuse(head, moved)
            src = self.reg.locate(head)
            need(src, '对局线当前盘面的存档文件丢失或被改动')
            prev = self.previous(src)
            try:
                batch, authority = self.batch_of(ins, src, prev)
            except ValueError as e:
                return self.refuse(head, [str(e)])
            kind, options = l0.kind(batch), None
            if kind == 'order':
                try:
                    options = rule_options(self.ctx)
                except (ValueError, KeyError, OSError) as e:
                    return self.refuse(head, ['本局选规资料不成立：' + str(e)])
            same, dup = self.reg.duplicates(head, batch)
            if same and same['status'] == 'published' and any(m['after_batch'] >= same['n'] for m in self.reg.manuals()):
                return self.refuse(head, ['这一批（{}）落过子，之后盘面被手工改回。事件号已用掉，要重做须换事件号'.format(same['n'])])
            if same and not self.options_changed(same, options):
                return same['receipt']
            if dup:
                return self.refuse(head, dup)
            verdict = self.checker(dict(instruction=ins, report=dict(batch=batch), snapshot=head),
                                   dict(self.ctx, authority=authority))
            if not verdict['ok'] or verdict.get('critical'):
                if not check.confirmed(verdict, batch, ins.get('confirmed')):     # 关键未核项只认玩家对同一批次的确认
                    return self.refuse(head, verdict['defects'] or [check.CRITICAL_NOTE + c for c in verdict['critical']])
            kind = l0.kind(batch)
            first = self.known_first(ins, prev)
            if kind == 'native' and self.dry:
                try:
                    self.dry(src, batch, self.ctx.get('module'), **(dict(first=first) if first else {}))
                except (ValueError, KeyError, IndexError, TypeError) as e:
                    return self.refuse(head, ['试编译不通过：' + str(e)])
            sha = l0.digest(batch)
            name = re.sub(r'[^\w.-]', '_', ins['id']) + '-' + sha + ('-r' + l0.digest(options) if same else '')
            parts = split(batch, self.ctx.get('max_steps', 40), self.ctx.get('max_tasks', 4))
            plan = [dict(dir=str(self.root / name / 's{:02d}'.format(i)), status='todo', part=p,
                         order_id=('T{}_'.format(ins['clock']['turn']) if ins.get('initiative') else '')+
                                  'B{}s{}'.format(sha[:10], i)) for i, p in enumerate(parts)]
            if kind == 'order':             # 选规随批次定下：崩溃后恢复仍用这一份，中途的新声明从下一批起生效
                for seg in plan:
                    seg['options'] = options
            if first:                       # 同样随批次定下。以后各段从前一段的 checkpoint 取
                plan[0]['first'] = first
            if same:
                return self.run(self.reopen(same, ins, self.root / name, plan), ins)
            n = self.reg.begin(ins['id'], ins.get('item'), kind, head, sha, self.root / name, plan)
            return self.run(n, ins)

    @staticmethod
    def options_changed(row, options):
        """旧记录是落子前的拒绝，而选规此后有了变化（用户新声明或补了影响领域）：旧拒绝不再作数，重新核算。"""
        old = (row['plan'] or [{}])[0]
        return row['status'] == 'refused' and 'options' in old and old['options'] != options

    def reopen(self, row, ins, root, plan):
        """把被拒绝的批次按现行选规重新开始。拒绝发生在掷骰和落子之前，没有事件和骰；旧回执与旧选规留在 meta.reopened。"""
        rows = self.reg.meta('reopened') or []
        rows.append(dict(n=row['n'], instruction=row['instruction'], root=row['root'], receipt=row['receipt'],
                         options=row['plan'][0]['options'], at=execlog.now()))
        self.reg.meta('reopened', rows)
        self.reg.db.execute("update batch set instruction=?, item=?, status='started', root=?, plan=?, end_sha=null, "
                            'receipt=null, at=?, done_at=null where n=?',
                            (ins['id'], ins.get('item'), str(root), json.dumps(plan, ensure_ascii=False), execlog.now(),
                             row['n']))
        return row['n']

    def recover(self, ins, exited=False):
        need(ins.get('kind') == 'RECOVER' and ins.get('frozen'), '恢复入口只接 RECOVER 指令')
        orig = ins['frozen']['instruction']
        if self.reg.lock_holder():
            if not exited:
                raise Busy('写入锁残留。确认原写入进程已退出后带 exited 重试')
            self.reg.break_lock(True)
        with self.reg.writing(ins.get('id', 'recover')):
            open_ = self.reg.unfinished()
            if not open_:
                row = self.lookup(orig)
                if row and row['receipt']:
                    return row['receipt']
                return self.out(dict(status='unclear', why=DISPOSITION['lost'][2]))
            row = open_[0]
            mine = row['instruction'] == orig.get('id') or \
                (orig.get('mode') == 'batch' and row['batch_sha'] == l0.digest(orig['batch']))
            if len(open_) > 1 or not mine:
                return self.out(dict(status='unclear', why='账上未了结的批次不是这条指令的批次，交人工核对'))
            for seg in row['plan']:
                lock = Path(seg['dir'] + '.journal') / 'active'
                if lock.exists():
                    if not exited:
                        return self.out(dict(status='unclear', why=DISPOSITION['stale_lock'][2]))
                    lock.unlink()
            r = self.run(row['n'], orig)
            if r['status'] == 'retry':
                r = self.out(dict(status='unclear', why='恢复时原生执行仍失败：' + r.get('why', '')))
            return r

    def same_request(self, row, ins):
        """未了结的批次是否就是这条指令要执行的那一批。"""
        src = self.reg.locate(row['start'])
        if src is None or ins.get('snapshot') not in (None, row['start']):
            return False
        try:
            return l0.digest(self.batch_of(ins, src, self.previous(src))[0]) == row['batch_sha']
        except (ValueError, KeyError):
            return False

    def lookup(self, orig):
        if orig.get('mode') == 'batch':
            return self.reg.find(orig.get('snapshot'), l0.digest(orig['batch']), l0.kind(orig['batch']))
        r = self.reg.db.execute('select n from batch where instruction=? order by n desc', (orig.get('id'),)).fetchone()
        return self.reg.row(r[0]) if r else None

    # 批次内容 --------------------------------------------------------------
    @staticmethod
    def previous(src):
        cp = Path(src).with_name('checkpoint.json')
        return read(cp) if Path(src).name == 'turn.vsav' and cp.is_file() else {}

    def known_first(self, ins, prev):
        """要交给执行器的先手，不需要时为 None。

        执行器只从前一份 checkpoint 取先手，中途入局的起点存档没有 checkpoint。这时用指令时点里的先手：它由调度器发指令时
        按自己的正式记录写入（入场信息 start.first、记忆库、先手环节），核算用的也是它。批次和答复里自报的不看。
        ADVANCE 另由 advance() 写进 phase 动作；不归某一方的节点（0–2 先手可以未定，33 之后重定）不给。"""
        clock = ins.get('clock') or {}
        row = check.segments(self.ctx.get('sop')).get(clock.get('sop')) or {}
        if ins['kind'] != 'EXECUTE' or prev.get('first') or row.get('turn_owner') not in ('first', 'second'):
            return None
        return clock.get('first') if clock.get('first') in (self.ctx.get('sides') or ()) else None

    def weather_order(self, turn, choice=None):
        """调度器取天气指令。表未认证或待核时返回不含 action 的待核结果（pending=缺口），不生成 roll。"""
        import weather_turn
        return weather_turn.pending(self.ctx['weather_pack'], turn) or self.weather_roll(turn, choice)

    def weather_roll(self, turn, choice=None):
        """可执行的天气批次。表未认证或待核时抛 ValueError（submit 转拒收，不开批次、不掷骰）。"""
        import weather_turn
        return weather_turn.order(self.ctx['weather_pack'], turn, choice)

    def batch_of(self, ins, src, prev):
        authority = list(self.ctx.get('authority') or ([self.ctx['side']] if self.ctx.get('side') else []))
        if ins['kind'] == 'ADVANCE':
            return [self.advance(ins, src, prev)], authority
        if ins.get('mode') == 'resume':
            ans, pending = ins['answer'], prev.get('pending')
            need(pending and ans.get('pending') == pending, '指令要落实的待决与盘面上的待决不一致')
            who = pending.get('side', pending.get('actor'))
            if who and who not in authority:        # 有权方的答复已由调度器取得，这里只是落实
                need(ans.get('source') not in ('model', 'reuse', 'default'),
                     '待决属于 {}，不能用模型、复用或缺省的答复代替'.format(who))
                need(ans.get('source') in (who, 'opponent'),     # 来源缺失或是别的席位：不当作有权方的答复
                     '待决属于 {}，答复来源 {} 不是有权方'.format(who, ans.get('source')))
                authority.append(who)
            if prev.get('field', {}).get('queue'):
                return dict(answer=ans['decision'], authority=authority, decisions=self.ctx.get('decisions', {})), authority
            event = 'R.' + l0.digest([prev.get('vsav'), pending, ans['decision']])
            return [dict(event=event, action='resume', pending=pending, decision=ans['decision'])], authority
        need(ins.get('mode') == 'batch' and ins.get('batch') is not None, 'EXECUTE 指令没有 batch')
        if ins.get('weather') or any(isinstance(a, dict) and a.get('source')=='vassal' for a in ins['batch']):
            need(ins.get('weather') is True and ins.get('clock',{}).get('sop')==1 and
                 ins['batch']==[self.weather_roll(ins['clock']['turn'],ins.get('weather_choice'))], '天气只允许回合开始时由系统调用')
        return ins['batch'], authority

    def advance(self, ins, src, prev):
        """把 ADVANCE 指令编成一条 phase 动作。跨回合所需的日期轨位置是模组资料，由 ctx.calendar 给出。"""
        native = load_native()
        from board import Board
        board = Board(native.segment.read(src)[1])
        cur = board.phase
        to = ins['to']
        a = dict(event='ADV.T{}.{}'.format(to['turn'], to['sop']), action='phase', expected=cur, next=to['sop'])
        if to.get('first') and prev.get('first') != to['first']:
            a['first'] = to['first']
        if to['sop'] == 0:
            cal = (self.ctx.get('calendar') or {})
            if cal.get('positions'):                    # 逐回合直接给位置
                pos = cal['positions'].get(str(to['turn']))
                need(cal.get('turn_marker') and pos, '跨回合推进需要 calendar 给出 turn_marker 和第 {} 回合的位置'.format(to['turn']))
                a.update(turn_marker=cal['turn_marker'], date_position=pos)
                month = (cal.get('month_positions') or {}).get(str(to['turn']))
                if month:
                    a.update(month_marker=cal['month_marker'], month_position=month)
            else:                                       # 剧本给起始日期，位置取模组的日期轨资料
                track = cal.get('track') or native.MODULE.get('calendar')
                a.update(rollover(cal, track, board, to['turn']))
        return a

    def envelope(self, seg, start):
        req = self.request(seg, start)
        return dict(req, first=seg['first']) if seg.get('first') else req

    def request(self, seg, start):
        part = seg['part']
        if l0.kind(part) == 'native':
            req = l0.request(part, start)
            if part[0].get('source') == 'vassal':
                import weather_turn
                req.update(weather_table=weather_turn.load_table(self.ctx['weather_pack']),
                           weather_turn=int(part[0]['event'].split('.T')[1]),
                           weather_scenario=self.ctx['weather_pack'].get('scenario_id'))
            return req
        need(self.ctx.get('profile'), '参数单需要区域资料 profile')

        options = seg['options'] if 'options' in seg else rule_options(self.ctx)
        return l0.request(part, start, seg['order_id'], read(self.ctx['profile']), execlog.sha(self.ctx['profile']),
                          options)

    # 执行与处置 ------------------------------------------------------------
    def run(self, n, ins):
        row = self.reg.row(n)
        plan = row['plan']
        cp, why = None, None
        for k, seg in enumerate(plan):
            folder = Path(seg['dir'])
            start = row['start'] if k == 0 else plan[k - 1]['end']
            fresh = seg['status'] != 'published' and not self.done(folder, start)
            moved = self.moved() if fresh else []
            if moved and k:                     # 前面的分段已落下，照实入账，后面的不再落
                why = '；'.join(moved)
                break
            if moved:
                return self.out(dict(status='unclear', why='批次还没有落子，' + '；'.join(moved)))
            src = self.reg.board(start)
            if src is None:
                return self.out(dict(status='unclear', why='分段 {} 的起点存档丢失或被改动'.format(k)))
            if seg['status'] != 'published':
                try:
                    self.runner(src, self.envelope(seg, start), folder)
                except Exception as e:      # 逐类处置，不吞掉未知异常以外的信息
                    case, why = self.classify(e, folder, k), '{}: {}'.format(type(e).__name__, e)
                    if case in ('engine', 'dice_unpublished', 'stale_lock'):
                        return self.out(dict(status=DISPOSITION[case][0], why=DISPOSITION[case][2] + '。' + why))
                    break
                cp, _ = self.reg.record(n, k, folder, clock=ins.get('clock'))
                seg.update(status='published', end=cp['vsav'],
                           hashes={name: execlog.sha(folder / name) for name in ('checkpoint.json','request.json')})
                self.reg.save_plan(n, plan)
            else:
                cp = read(self.reg.intact(folder, seg['end']) / 'checkpoint.json')
            if cp.get('pending'):
                break
        done = [s for s in plan if s['status'] == 'published']
        if not done:
            r = self.refuse(row['start'], ['执行器在掷骰和落子之前拒绝：' + why])
            self.reg.finish(n, 'refused', None, r)
            return r
        for s in plan:
            if s['status'] != 'published':
                s['status'] = 'dropped'
        self.reg.save_plan(n, plan)
        more = len(done) < len(plan)        # 参数单暂停时剩余任务留在检查点队列里，答复后自动续完，不算 more
        r = dict(status='confirmed', start=row['start'], snapshot=cp['vsav'], batch_sha=row['batch_sha'],
                 events=[m['event'] for m in self.reg.mapping(batch=n)], pending=cp.get('pending'),
                 native_sop=cp.get('phase'), source=done[-1]['dir'], more=more)
        if cp.get('first'):
            r['first'] = cp['first']
        if why:
            r['why'] = '后续分段被拒绝，未执行：' + why
        if ins.get('kind') == 'ADVANCE':
            r['clock'] = dict(turn=ins['to']['turn'], sop=cp.get('phase'))
        self.reg.finish(n, 'published', cp['vsav'], self.out(r))
        self.reg.write_back(cp['vsav'])                 # 没有用户指定时不做任何事
        return self.out(r)

    @staticmethod
    def done(folder, start):
        """这一段是否已经发布在目录里，只差入账。"""
        try:
            return execlog.published(folder)[1]['sha256'] == start
        except (ValueError, KeyError, OSError):
            return False

    @staticmethod
    def classify(e, folder, k):
        journal = Path(str(folder) + '.journal')
        if isinstance(e, FileExistsError) and (journal / 'active').exists():
            return 'stale_lock'
        engine = type(e).__name__ == 'EngineError' or isinstance(e, (OSError, subprocess.SubprocessError))
        dice = any(p.stat().st_size for p in journal.glob('*_Dice.jsonl')) if journal.is_dir() else False
        dice = dice or (journal / 'weather.d6').exists()
        if engine:
            return 'engine'
        if dice:
            return 'dice_unpublished'
        return 'partial' if k else 'refused'

    def refuse(self, head, defects):
        return self.out(dict(status='rejected', start=head, defects=list(defects), why='；'.join(defects)[:400]))

    @staticmethod
    def out(r):
        """回执只含调度器接受的字段，不带 verified。"""
        return {k: v for k, v in r.items() if k in RECEIPT}

    # 回执核验 --------------------------------------------------------------
    def verify_refusal(self, payload):
        """落子前拒收（refuse：核算、试编译、重复、指纹不符）没有批次目录。按执行账核实“未执行”：
        账上没有这条指令开过批次、没有未了结批次、对局线终点就是指令读点。核实了才是“已拒绝、未执行”的终态；
        否则按结果未知交 RECOVER。"""
        ins, r = payload['instruction'], payload['receipt']
        head = self.reg.head()
        began = self.reg.db.execute('select n from batch where instruction=?', (ins.get('id'),)).fetchone()
        if began or self.reg.unfinished() or not head or r.get('start') != head or \
                payload.get('snapshot') != head or ins.get('snapshot') not in (None, head) or \
                r.get('snapshot') not in (None, head) or r.get('events'):
            return dict(status='unclear', by='vassal/gate.py',
                        why='自称落子前拒收，但执行账显示已开批次或盘面不在指令读点，结果未知')
        defects = [str(d) for d in r.get('defects') or []] or [str(r.get('why') or '写入入口拒收，未说明原因')]
        return dict(status='rejected', start=head, snapshot=head, events=[], defects=defects,
                    why=r.get('why') or '；'.join(defects)[:400],
                    by='vassal/gate.py 落子前拒收：执行账无此指令的批次，终点未变')

    def verify(self, payload):
        """调度器的 receipt 核验器：只看 source 指向的批次目录和执行账，不采信报回的其他字段。"""
        ins, r = payload['instruction'], payload['receipt']
        if r.get('status') == 'rejected' and not r.get('source'):
            return self.verify_refusal(payload)
        need(r.get('source') and Path(r['source']).is_dir(), '回执须以 source 给出批次目录')
        folder = str(Path(r['source']).resolve())
        row = next((self.reg.row(x[0]) for x in self.reg.db.execute('select n from batch order by n desc')
                    if any(str(Path(s['dir']).resolve()) == folder for s in self.reg.row(x[0])['plan'])), None)
        if row is None or row['status'] != 'published':
            return dict(status='unclear', why='该目录不是执行账里已发布的批次', by='vassal/gate.py')
        start = row['start']
        for s in row['plan']:
            if s['status'] != 'published':
                continue
            try:
                folder = Path(s['dir'])
                if manual.explained(self.reg, s.get('end')):          # 用户在批次目录里接着走并存了盘，原件在留底里
                    folder = self.reg.intact(folder, s['end'])
                cp, req = execlog.published(folder)
                for name, digest in s.get('hashes', {}).items():
                    need(execlog.sha(folder / name) == digest, '发布后文件变化 '+name)
            except (ValueError, KeyError, OSError) as e:
                return dict(status='unclear', why='分段文件核对不通过：' + str(e), by='vassal/gate.py')
            if req['sha256'] != start:
                return dict(status='unclear', why='分段不连续', by='vassal/gate.py')
            start = cp['vsav']
        v = dict(row['receipt'], by='vassal/gate.py 批次文件与执行账核对')
        if v['snapshot'] != start:
            return dict(status='unclear', why='终点指纹与批次文件不符', by='vassal/gate.py')
        want = ins['to']['sop'] if ins.get('kind') == 'ADVANCE' else (ins.get('clock') or {}).get('sop')
        if self.ctx.get('native', True) and want is not None and v.get('native_sop') != want:
            return dict(status='unclear', by='vassal/gate.py',
                        why='模组回合轨在 {}，调度器预期 {}'.format(v.get('native_sop'), want))
        if ins.get('weather'):
            event = 'Weather.T{}'.format(ins['clock']['turn'])
            outcome = cp['events'].get(event, {})
            observed = outcome.get('weather', {})
            dice = observed.get('dice')
            if (req['actions'] != ins['batch'] or row['batch_sha'] != l0.digest(ins['batch'])
                    or observed.get('turn') != ins['clock']['turn'] or observed.get('event_id') != event
                    or observed.get('table_sha') != ins['batch'][0]['weather_sha']
                    or outcome.get('source') != 'vassal' or outcome.get('dice') != dice
                    or not isinstance(dice,list) or len(dice)!=ins['batch'][0]['count']
                    or [d['d6'] for d in self.reg.dice() if d['event']==event and d['batch']==row['n']
                        and d['source']=='vassal'] != ([dice] if dice else [])):
                return dict(status='unclear', why='天气与执行账不符', by='vassal/gate.py')
            v['turn_weather'] = observed
        return v


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--context', type=Path, required=True)
    sub = p.add_subparsers(dest='cmd')
    for name in ('submit', 'recover', 'compile', 'start'):
        c = sub.add_parser(name)
        c.add_argument('input', type=Path)
        if name == 'recover':
            c.add_argument('--exited', action='store_true', help='声明上次写入进程确已退出，可清残留锁')
    sub.add_parser('receipt')
    sub.add_parser('moved')
    a = p.parse_args()
    ctx = check.load_context(a.context)
    for k in ('root', 'module', 'engine'):
        if ctx.get(k) and not Path(ctx[k]).is_absolute():
            ctx[k] = str(a.context.resolve().parent / ctx[k])
    if a.cmd == 'compile':
        reg = execlog.Registry(ctx['execlog'])
        src = reg.locate(reg.head()) if reg.head() else None
        reg.close()
        src = src or (Path(ctx['source']) if ctx.get('source') else None)
        need(src, '没有可用的起点存档')
        batch = read(a.input)
        bad = l0.validate(batch)
        need(not bad, '；'.join(bad))
        if l0.kind(batch) == 'order':           # 参数单：编译为原生动作序列，遇待决只编出合法前缀
            prof = ctx.get('profile')
            prof = prof if not prof or Path(prof).is_absolute() else str(a.context.resolve().parent / prof)
            return dry_compile_order(src, batch, prof, module=ctx.get('module'), options=rule_options(ctx))
        return dict(start=execlog.sha(src), batch_sha=l0.digest(batch), **dry_compile(src, batch, ctx.get('module')))
    g = Gate(ctx)
    try:
        if a.cmd == 'start':
            return g.start(a.input)
        if a.cmd == 'submit':
            return g.submit(read(a.input))
        if a.cmd == 'recover':
            return g.recover(read(a.input), a.exited)
        if a.cmd == 'moved':
            return dict(manual.detect(g.reg), text=g.moved())
        if a.cmd == 'receipt':
            return g.verify(json.loads(sys.stdin.buffer.read().decode('utf-8-sig')))
        p.error('请选择命令')
    finally:
        g.close()


if __name__ == '__main__':
    try:
        out = main()
        sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=2) + '\n').encode('utf8'))
    except Busy as e:
        sys.stderr.buffer.write((json.dumps({'busy': str(e)}, ensure_ascii=False) + '\n').encode('utf8'))
        sys.exit(3)
    except (ValueError, KeyError, TypeError, OSError) as e:
        sys.stderr.buffer.write((json.dumps({'error': str(e)}, ensure_ascii=False) + '\n').encode('utf8'))
        sys.exit(2)
