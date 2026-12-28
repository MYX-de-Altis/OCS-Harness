"""推演阶段的入口：启动阶段完成后，由用户选定自己在本局的角色，再按角色装配席位。

本模块不调用模型、不推进对局。它做四件事：
  1. enter()   核对启动交接包，登记角色，由交接包生成会话并装配席位；
  2. brief()   给主对话一份该角色的职责、可做与不可做、停点规则和入口；
  3. permit()  判断某种动作在当前角色下是否允许（由各入口调用）；
  4. player_loop() / consultation() / execute_one()  按登记的角色打开 host_adapter 的对应入口，
     角色由本模块填入，调用方不能自报。
宿主资料与模型资料分开：brief、seat_packet、model_input 只给模型投影（for_model：无宿主路径、
无别方资料，拒绝消息同样去路径）；领分方资料凭宿主签发的 caller 经 access.guard 核对；
宿主要路径用 host_seat(project, caller)。
执行权限：对弈者、观察者进场默认就有执行权（execute），用户可显式要 plan_only 自己动手；主导者默认 plan_only，正式入口须
用户授权：单次授权（Authority.issue），或长期执行权（grant_standing，直到 revoke_standing）。用户明确选过 plan_only 的，
换角色换边后一直保持，直到用户明确取消（clear_plan_only）。见 roles.authorization。

唯一角色入口：本模块统一暴露  的既有函数（read_state、update_state、replace_state、verify、
memory_gate、guard、allowed、issue、register_main、register_child、loop_guard），并按职责分三种互斥入口：
  seat_loop / run_seat      棋手：对弈者已登记的主会话、观察者已登记的分方会话（交  roles.player）；
  director_request          主导者的主会话或其子任务（交  roles.director）；
  local_request             同样的局部请求，对弈者的主会话、观察者的分方会话和它们的子任务也能用；子任务的执行须先受托
                            （delegate 主会话开放、designate_child 玩家指定、revoke_delegation 撤销，见 roles.delegation）；
  coordinator               观察者的协调者会话（roles.observer.Observer）。
每个入口先经 access.guard 核宿主登记（不信报文），再查  的终止记录（halt 时不派发游戏动作）；
宿主能力（host、回调）缺了就明确阻塞（host_missing / host_callback_missing），不降级硬跑。
另有 resume_role（play.json 已在时的角色恢复：verify + 终止记录 + 记忆库），switch（拼请求交 ），
publish_role（ 冻结后发布角色变更的唯一写法），以及 sync、submit、recover、coordinator_end、
omniscient_view 的门面（经 guard 后交 / / ）。Python 3.6+。
"""
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import uuid
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for extra in (str(ROOT), str(ROOT / 'session')):
    if extra not in sys.path:
        sys.path.append(extra)

from startup.package import Package          # noqa: E402
from startup.scan import StartupError        # noqa: E402
from roles import state                      # noqa: E402
from roles import access                     # noqa: E402  access 只依赖 state，不回头导入 entry
from roles.state import RoleError            # noqa: E402  角色层的拒绝，带可选 code

SCHEMA = state.PLAY_SCHEMA          # ocs.play/2：带 revision、epoch；旧 ocs.play/1 读到时迁移
ROLES = json.loads((HERE / 'roles.json').read_text('utf8'))


read_state = state.read_state            # (project) -> play
update_state = state.update_state        # (project, expected_revision, epoch, change_id, patch) -> play
replace_state = state.replace_state      # (project, play) -> play（整份写，旧调用）
verify = state.verify                    # (project, role=None, side=None, given=None, pack=None) -> facts
memory_gate = state.memory_gate          # (sch_state, what) -> 记忆库路径或 None；缺库抛 memory_unavailable
guard = access.guard                     # (project, caller, action, point=None) -> 投影；拒绝抛 RoleError
allowed = access.allowed                 # (project, caller, action, point=None) -> {allowed, code, reason, result}
issue = access.issue                     # (project, session_id, branch='main') -> caller
register_main = access.register_main     # (project, session_id, replace_reason=None) -> caller
register_child = access.register_child   # (project, parent, task_id, session_id, allow=None) -> caller
loop_guard = access.loop_guard           # (project) -> fn(caller, action, point, stage)


def need(ok, why):
    if not ok:
        raise RoleError(why)


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S')


def play_file(project):
    return Path(project).resolve() / 'play.json'


def read_play(project):
    """版本化读取（state.read_state）：旧 ocs.play/1 在此迁移一次；返回的 play 带 revision、epoch。"""
    return state.read_state(project)


def write_play(project, play):
    """整份写回（state.replace_state）。play 须是本调用方读到的那一份：其 revision、epoch 已过期
    （期间别人写过、换过角色）时整次拒绝，RoleError.code='stale_revision'，须重新读取。
    成功后 play 上的 revision、epoch 随之更新。增量提交请用 state.update_state。"""
    return state.replace_state(project, play)


def session_modules():
    import workspace as ws
    import control
    import overview
    return ws, control, overview


SETUP_HINT = '。如果是自己走子后存盘覆盖了初设存档，用 roles/cli.py manual-check 查看并接回'


def package(project):
    try:
        return Package.open(project)
    except StartupError as e:
        raise RoleError('启动阶段未完成，不能进入推演：' + str(e) + SETUP_HINT)


def seats_for(role, sides, side, permission, stop):
    """各角色的席位安排。用户一方（对弈者）或对方（主导者）登记为外部对手，不建私有目录。"""
    seat = dict(control='harness', permission=permission)
    if stop:
        seat['stop'] = stop
    if role == 'observer':
        return {s: dict(seat) for s in sides}
    other = next(s for s in sides if s != side)
    return {side: seat, other: dict(control='opponent')}


def entry_point(pack, start):
    """核对中途入场的当前时点 start=dict(turn, sop, first)，返回补全后的一份。turn、sop 必给（取自启动包的入场时点
    Package.entry_start()，启动包没有登记时由调用方给出）；
    first 在节点已归先手方或后手方时必给，剧本规定了该回合先手时可省。缺项抛 missing_start，不合法抛 bad_start，不代猜。"""
    def bad(ok, why, code='bad_start', items=()):
        if not ok:
            raise RoleError(why, code, list(items) or [why])
    bad(isinstance(start, dict) and not set(start) - {'turn', 'sop', 'first'}, 'start 只收 turn、sop、first')
    miss = [k for k in ('turn', 'sop') if start.get(k) is None]
    bad(not miss, '中途入场缺当前时点：' + '、'.join(miss), 'missing_start', miss)
    turn, sop, first = start['turn'], start['sop'], start.get('first')
    opened, last = state.opening(pack), pack.start().get('last_turn')
    rows = session_modules()[0].sop_rows({})
    bad(type(turn) is int and turn >= opened['turn'] and not (type(last) is int and turn > last),
        '当前回合 {} 不在剧本范围（{} 至 {}）'.format(turn, opened['turn'], last if last is not None else '未写明'))
    bad(type(sop) is int and 0 <= sop < len(rows), '当前节点 {} 不在时序表里'.format(sop))
    if first is None and opened['first_rule'] is not None:
        from loop import initiative
        try:
            first = initiative.fixed(initiative.schedule(opened['first_rule'], opened['turn'], pack.sides()), turn)
        except ValueError:
            first = None
    bad(first is None or first in pack.sides(), '先手 {} 不是本局阵营'.format(first))
    need_first = {rows[sop].get('turn_owner'), rows[sop].get('segment_actor')} & {'first', 'second'}
    bad(first is not None or not need_first, '节点 {} 归先手方或后手方，中途入场须给出本回合先手 first'.format(sop),
        'missing_start', ['first'])
    return dict(turn=turn, sop=sop, first=first)


# 调度器自己的 WAIT 种类：待决不能取这些名字，否则答复会走错处理分支
RESERVED_CHOICES = ('segment', 'confirm', 'control', 'ruling', 'plan', 'unresolved')


def package_start(pack):
    """启动包登记的入场时点（Package.entry_start）；开局进场、旧启动包都为 None。"""
    fn = getattr(pack, 'entry_start', None)
    return fn() if callable(fn) else None


def entry_extras(pack, at):
    """中途入场时点 at 之外的附带信息（天气、待决、已结算回合）怎样进席位。返回 (要写进各席调度器的 {pending} 或 {}, unapplied)。

    待决转成调度器收的 {actor, choice, text}：choice 没写时用待决原文作名称；调度器同时只容一项，取第一项写明了
    决定方的。登记不进去或没有来源的逐项列为 unapplied：{item, code, value, reason}，code 取
      no_scheduler_entry 调度器没有登记入口；missing_source 没有人给出；
      no_actor 待决没写该谁决定；bad_choice 名称与调度器自用的等待种类相同；one_at_a_time 已登记另一项；
      not_assembled 该席没有装配成（由 enter 补列）。"""
    opened, e = state.opening(pack), package_start(pack)
    if at is not None and e and (e['turn'], e['sop']) != (at['turn'], at['sop']):
        e = None                          # 续接的会话不在启动包登记的时点：那些信息不是说这一点的
    if at is None or not e and (at['turn'], at['sop']) == (opened['turn'], opened['sop']):
        return {}, []
    e, cfg, out = e or {}, {}, []

    def miss(item, code, reason, value=None):
        out.append(dict(item=item, code=code, value=value, reason=reason))
    rows = session_modules()[0].sop_rows({})
    due = next(n for n, r in enumerate(rows) if r['segment'] == 'weather')
    if e.get('weather') is not None:
        miss('weather', 'no_scheduler_entry', '第 {} 回合天气已定，但调度器只收本局天气节点的掷骰回执，没有登记入口：'
             '查询类工具仍会把本回合天气报为缺口；{}'.format(at['turn'], '入场正在天气节点，席位停下交玩家，不再掷一次'
                                             if at['sop'] == due else '天气节点已过，不会再掷'), e['weather'])
    elif at['sop'] > due:
        miss('weather', 'missing_source', '入场时已过天气节点（{}），没有本回合天气的来源；不补掷、不猜'.format(due))
    if e.get('settled') is not None:
        miss('settled', 'no_scheduler_entry', '已结算到第 {} 回合，调度器没有登记入口；它只结算当前回合，不会重算以前的，'
             '停点仍从入场的第 {} 回合起算'.format(e['settled'], at['turn']), e['settled'])
    if e.get('pending') is None:
        miss('pending', 'missing_source', '不知道入场时有没有待决或反应：席位按没有待决继续，有的话须在推进前补报')
    for p in e.get('pending') or []:
        name = (p.get('choice') or '').strip() or p['text'].strip()
        if not p.get('actor'):
            miss('pending', 'no_actor', '待决没有写明该谁决定，没有登记；推进前须先了结或补明', p)
        elif name in RESERVED_CHOICES:
            miss('pending', 'bad_choice', '待决名称 {} 是调度器自用的，没有登记；请换个名称'.format(name), p)
        elif cfg:
            miss('pending', 'one_at_a_time', '调度器同时只容一项待决，已先登记“{}”；这一项须在它了结后补报'.format(
                cfg['pending']['text']), p)
        else:
            cfg['pending'] = dict(actor=p['actor'], choice=name, text=p['text'])
    return cfg, out


def note_entry(project, side, pending):
    """把启动包登记的入场待决写进一席调度器，走它的可信更新（Scheduler.note，记入日志），不直接写库。只在这席还没有
    办过任何事时写：续接一次中断的进场会补上，已推进过的不再写。

    不放进建局配置：接记忆库时 wire.link 以记忆库检查点的待决为准，会把它盖掉。同一笔里记下现在的 memory.seq，否则第一次
    记忆库同步会当作库有了新进度，再按检查点清掉。返回这席是否还停在建局后的状态。"""
    ws, control, overview = session_modules()
    with control.Seat(Path(project).resolve(), side, 'main') as seat:
        sch = seat.open()
        if {r['kind'] for r in sch.journal(10 ** 6)} - {'init'}:
            return False
        body, lib = dict(pending=dict(pending)), (sch.s.get('links') or {}).get('memory')
        if lib:
            body['facts'] = {'memory.seq': control.loop()[1].mem()[0].get(lib)['seq']}
        sch.note(body, 'entry:startup-package')
        return True


LEDGER = 'exec.sqlite'              # 本局执行账，放在对局目录，各席共用


def writer_gap(pack):
    """本机现在能不能用正式写入入口（vassal/gate.py）落子：能返回 None，不能返回原因。只看文件，不启动 VASSAL。"""
    module, setup = Path(pack.module()['path']), Path(pack.setup()['path'])
    if not module.is_file() or not setup.is_file():
        return '启动包登记的模组或存档文件不在'
    want = json.loads((ROOT / 'vassal' / 'module.json').read_text('utf-8'))
    try:                                 # 先只读模组自报的名称和版本，不支持的不必载入 vassal/native.py
        with zipfile.ZipFile(str(module)) as z:
            meta = z.read('moduledata').decode('utf8', 'replace')
    except (OSError, KeyError, zipfile.BadZipFile):
        return '模组文件读不出名称和版本'
    found = [(re.search(r'<{0}>([^<]*)</{0}>'.format(k), meta) or ['', ''])[1] for k in ('name', 'version')]
    if want['name_contains'] not in found[0] or found[1] != want['version']:
        return '正式写入入口只支持 {} {}，本局模组是 {} {}'.format(want['name_contains'], want['version'], *found)
    try:
        import native
        native.check_engine(native.ENGINE, module)
        native.catalog(module)
        java = Path(native.ENGINE) / 'jre' / 'bin' / 'java.exe'
    except (ImportError, OSError, ValueError, KeyError) as e:
        return '本机没有可用的 VASSAL 引擎，或模组读不了（{}）'.format(type(e).__name__)
    if not java.is_file() or not shutil.which('javac'):
        return '本机缺 VASSAL 自带的 java 或 javac'
    return None


def open_ledger(project, pack):
    """建本局执行账，以启动包绑定的存档为对局线起点（与 vassal/gate.py start 相同，中途入场时它就是当前盘面，不要求此前的
    回执）。返回 (登记用的相对路径或 None, 原因, 是否新建了文件)。已有的账只在起点就是这份存档时沿用，不改动别的账。"""
    gap = writer_gap(pack)
    if gap:
        return None, gap, False
    from loop import formal_write
    execlog, _ = formal_write.registry()
    path, save = Path(project) / LEDGER, Path(pack.setup()['path'])
    new = not path.exists()
    why = None
    try:
        reg = execlog.Registry(path)
        try:
            if reg.head() in (None, execlog.sha(save)):
                reg.start_line(save)
                import manual                    # 用户之后自己走子存盘，多半就在这两处
                manual.watch(reg, [save.parent, Path(project)])
            else:
                why = '对局目录里已有另一条对局线的执行账，没有采用'
        finally:
            reg.close()
    except (sqlite3.Error, OSError, ValueError) as e:
        why = '执行账建不起来（{}）'.format(type(e).__name__)
    if why and new:
        drop_ledger(project)
    return (None if why else LEDGER), why, new and not why


def drop_ledger(project):
    """建局没有成功时收回刚建的执行账。"""
    try:
        (Path(project) / LEDGER).unlink()
    except OSError:
        pass
    shutil.rmtree(str(Path(project) / (LEDGER + '.saves')), True)


def _executor(project, play):
    """角色说明里的执行登记。kind 是完整循环里由谁落子、怎么核回执；ledger 是有没有登记执行账（正式写入入口凭它打开）。"""
    ex = (session_modules()[0].load(Path(project).resolve()).get('components') or {}).get('executor') or {}
    out = dict(kind=ex.get('kind', 'manual'), ledger=bool(ex.get('execlog')))
    if not out['ledger']:
        out['reason'] = play.get('ledger_gap') or '本局没有登记执行账'
    return out


def registered_gate(project, side, branch='main'):
    """完整循环缺省的正式写入入口：按本局登记的执行账（components.executor.execlog）为一席打开 vassal/gate.py 的 Gate。

    返回 (Gate, None) 或 (None, 原因)。局部执行（roles.scoped_host）打开的是同一本账。只打开已有的账，不新建；调用方负责 close()。
    天气表和跨回合用的起始日期取自启动包。"""
    project = Path(project).resolve()
    ws, control, _ = session_modules()
    sess = ws.load(project)
    links = control.formal_links(project, sess, side, branch)
    if links['trial']:
        return None, '试算分支不接正式写入入口'
    if not links.get('execlog'):
        return None, '本局没有登记执行账：' + (read_play(project).get('ledger_gap') or '没有记下原因')
    if not Path(links['execlog']).is_file():
        return None, '登记的执行账文件不存在'
    folder = str(ROOT / 'vassal')
    if folder not in sys.path:
        sys.path.append(folder)
    got = None
    try:
        import gate
        from host_adapter import weather_pack
        pack = Package.open(project, read_play(project)['startup']['seal'])
        ctx = dict(execlog=links['execlog'], root=str(ws.layout(project, sess, side, branch)['batches']), side=side,
                   sides=pack.sides(), module=pack.module()['path'], startup=pack.ref(),
                   weather_pack=weather_pack.assemble(pack.for_seat(side)))
        if pack.pack()['sector_path']:
            ctx['profile'] = pack.pack()['sector_path']
        start = pack.start()
        if start.get('date') and start.get('turn') is not None:
            ctx['calendar'] = dict(start=dict(start['date'], turn=start['turn']))
        got = gate.Gate(ctx)
        if got.reg.head():
            return got, None
        why = '登记的执行账还没有对局线起点（vassal/gate.py start）'
    except (ImportError, ValueError, OSError, sqlite3.Error) as e:
        why = '登记的执行账或启动交接包打不开（{}）'.format(type(e).__name__)
    if got is not None:
        got.close()
    return None, why


def draft(pack, project, role, side, permission, mode, stop, executor, memory, at=None, execlog=None):
    """由启动交接包生成会话草稿（session/session.schema.json）。at：中途入场的当前时点（entry_point 核过），省略为开局点。
    execlog：本局执行账，相对对局目录。"""
    b, start = pack.body, at or state.opening(pack)
    sides = pack.sides()
    sc = b['scenario']
    return dict(
        game_id=Path(project).name, title='{} · {}'.format(b['game']['name'], sc.get('title') or sc.get('id')),
        game=re.sub(r'[^\w.-]+', '-', b['game']['name']).strip('-') or 'game', mode=mode, sides=sides, seats=seats_for(role, sides, side, permission, stop),
        bindings=dict(module=dict(path=b['module']['path']), start_vsav=dict(path=b['setup']['path']),
                      scenario={k: v for k, v in dict(id=sc.get('id') or sc.get('title'), title=sc.get('title')).items() if v}),
        rules=dict(series=b['rules']['series'], version=pack.binding()['rules_rev']),
        # 先手没有写明时保持未定，由推演阶段按规则决定
        start=dict(turn=start['turn'], sop=start['sop'], first=start['first']),
        components=dict(memory=dict(enabled=bool(memory)), executor=dict(
            dict(kind=executor, native_track=False), **dict(execlog=execlog) if execlog else {})))


def default_permission(role):
    """该角色进场的默认实权（roles.json 各角色的 permission.default）：对弈者、观察者是 execute，主导者是 plan_only。"""
    need(role in ROLES['roles'], '角色取 ' + '、'.join(ROLES['roles']))
    return ROLES['roles'][role]['permission']['default']


def standing_execute(play_or_project, side=None):
    """用户授予的长期执行权是否有效：有效返回记录（play.standing_execute 的副本），没有或已取消返回 None。

    收 play（read_state 的返回）或对局目录。side 给了就另核范围；不给时按 play 登记的一方核。换角色、换边不使它失效，
    只有用户取消才失效。这里只看登记：席位此刻的实权（可能另被降权或接管）仍由 access.guard 核。"""
    from roles import authorization
    return authorization.standing(play_or_project, side)


def grant_standing(project, grant, caller=None, token=None, overwrite_save=None):
    """用户授予长期执行权（见 roles.authorization.grant_standing）。"""
    from roles import authorization
    return authorization.grant_standing(project, grant, caller, token, overwrite_save)


def overwrite_save(project, save=None, by=None, reason=None, caller=None, token=None, now=False, off=False):
    """用户指定把落子结果同时覆盖到自己的一份存档，或停止覆盖（见 roles.authorization.overwrite_save）。返回模型投影。"""
    from roles import authorization
    with model_facing(project):
        return for_model(authorization.overwrite_save(project, save, by, reason, caller, token, now, off) or {}, project)


def latest_save(project):
    """最新盘面在哪份文件（roles.manual_moves.latest），没有执行账时为 None。只读。"""
    from roles import manual_moves
    return manual_moves.latest(project)


def revoke_standing(project, by=None, reason=None, caller=None, token=None):
    """用户取消长期执行权（见 roles.authorization.revoke_standing）。"""
    from roles import authorization
    return authorization.revoke_standing(project, by, reason, caller, token)


def plan_only_choice(play_or_project, side=None):
    """用户是否明确选择了仅规划（plan_only）而没有取消：是则返回记录（副本），否则 None。side 给了就另核范围。

    记录为 play.plan_only_choice：id、by、source（enter / switch / session）、reason、chosen_at、scope（side 为 None 即整个
    harness）、chosen_in、cancelled。默认得到的、模式上限或玩家接管造成的 plan_only 没有记录。给对局目录时另看席位日志里
    用户经 session 的改动；只给 play 时只看登记。"""
    from roles import authorization
    return authorization.plan_only_choice(play_or_project, side)


def clear_plan_only(project, by=None, reason=None, caller=None, token=None):
    """用户明确取消仅规划的选择，席位按角色规则恢复执行权（见 roles.authorization.clear_plan_only）。"""
    from roles import authorization
    return authorization.clear_plan_only(project, by, reason, caller, token)


def _execution(project, play):
    """角色说明里的执行权依据：角色默认、长期执行权、用户明确选择的仅规划（没有的为 None）。"""
    rec = plan_only_choice(project)
    note = None
    if rec:
        rec = {k: v for k, v in rec.items() if k not in ('log', 'schema')}
        note = '用户明确选择的仅规划（{}）：换角色、换边后仍保持；只有用户明确取消（clear_plan_only）才恢复执行权'.format(
            '只限 ' + rec['scope']['side'] if rec['scope']['side'] else '不限阵营')
    return dict(default=default_permission(play['role']), standing=standing_execute(project), plan_only=rec, note=note)


def enter(project, role, side=None, permission=None, mode=None, stop=None, executor=None,
          memory=None, until=None, start=None):
    """选定角色并装配。side：对弈者模式下是主对话受托的一方，主导者模式下是用户所在的一方，观察者不填。

    新建对局时 permission 不给取该角色的默认实权（default_permission；所选 mode 不许执行时为 plan_only），
    显式给 plan_only 即用户明确选择仅规划：记进 play.plan_only_choice，换角色换边后仍保持，直到用户取消；
    mode、executor 不给分别取 formal、manual，memory 不给则自动尝试。
    正式线新建对局时，本机能用正式写入入口的（writer_gap）建好执行账并登记到 components.executor.execlog，局部执行凭它落子；
    不具备条件、试算、或明确给了 executor='manual' 的不登记，原因写进 play.ledger_gap 和 brief 的 executor。
    只登记执行账不改 kind：kind 仍是 manual 时，用户自己走子照旧直接报回执。
    start=dict(turn, sop, first)：中途入场的当前时点（启动包绑定的存档就是当前盘面），不要求此前的历史。省略时取启动包登记的
    入场时点，启动包也没有登记（开局进场、旧启动包）才是剧本开局点；给了而与启动包登记的不符，在建会话之前拒绝（start_conflict）。
    启动包一并登记的待决接进各席调度器；天气、已结算回合等接不进去或没有来源的，逐项列在返回的 unapplied（见 entry_extras）。
    已有 session.json 时是续接：先经 state.verify 逐项核对实况，参数不给就取实况，给了而不符则拒绝，
    不重建会话、不把时点拨回开局；play.json 记下核对后的实权、各席位时点和记忆库现状。"""
    project = Path(project).resolve()
    need(role in ROLES['roles'], '角色取 ' + '、'.join(ROLES['roles']))
    need(not play_file(project).exists(), '本局已选定角色：续接用 resume_role，换角色用 switch')
    pack = package(project)
    sides = pack.sides()
    if role == 'observer':
        need(side is None, '观察者不持有任何一方')
    else:
        need(side in sides, '需指明阵营：' + '、'.join(sides))
    need(permission in (None, 'plan_only', 'execute'), 'permission 取 plan_only 或 execute')
    chosen = permission == 'plan_only'       # 此后 permission 会填上默认值，先记下是不是用户明确给的
    ws, control, overview = session_modules()
    resuming = (project / 'session.json').is_file()
    auto = memory is None and not resuming   # 续接时不自动改动记忆库设定
    given = None if resuming else package_start(pack)      # 续接以会话实况为准，不套用启动包的入场时点
    given = given and entry_point(pack, {k: given[k] for k in ('turn', 'sop', 'first')})
    at = entry_point(pack, start) if start is not None else given
    if given and at != given:
        raise RoleError('入场时点与启动包登记的不符：启动包 {}，传入 {}'.format(given, start), 'start_conflict')
    extra, unapplied = entry_extras(pack, at)
    why = gap = None
    if resuming:
        state.verify(project, role, side, dict(permission=permission, mode=mode, stop=stop, executor=executor,
                                               memory=memory, start=at), pack)
    else:
        if auto:
            memory = True
        if permission is None:            # 模拟等模式的上限压过角色默认
            cap = (ws.MATRIX.get(mode or 'formal') or {}).get('cap')
            permission = default_permission(role) if cap == 'execute' else 'plan_only'
        ledger, made = None, False
        if (ws.MATRIX.get(mode or 'formal') or {}).get('trial') is not False:
            gap = '试算不接正式写入入口'
        elif executor not in (None, 'turn.py'):
            gap = '进场时指定了执行方式 ' + executor
        else:
            ledger, gap, made = open_ledger(project, pack)
        done = False
        try:
            ws.create(project.parent, draft(pack, project, role, side, permission, mode or 'formal', stop,
                                            executor or 'manual', memory, at, ledger))
            done = True
        except ws.SessionError as e:
            raise RoleError('建立会话失败：' + str(e))
        finally:
            if made and not done:
                drop_ledger(project)
    seated = [side] if role != 'observer' else sides
    assembled = {}
    for s in seated:   # 单方失败时保留已建成的一方，不重建
        try:
            assembled[s] = dict(ok=True, created=control.assemble(project, s)['created'])
        except Exception as e:
            assembled[s] = dict(ok=False, error=str(e))
        first_error = assembled[s].get('error', '')
        if not assembled[s]['ok'] and auto and memory and not any(a['ok'] for a in assembled.values()):
            # 记忆库建不起来（它读盘面的部分还不支持这个模组）：不接记忆库再装配一次，原因记在案
            sess = ws.load(project)
            sess['components']['memory']['enabled'] = False
            ws.save(project, sess, sess['revision'])
            try:
                assembled[s] = dict(ok=True, created=control.assemble(project, s)['created'])
                memory, why = False, '记忆库无法读取本模组的盘面：' + first_error
            except Exception as e2:
                assembled[s] = dict(ok=False, error=str(e2))
    if resuming:
        came = ws.load(project).get('start') or {}
        extra, unapplied = entry_extras(pack, dict(turn=came['turn'], sop=came.get('sop') or 0) if came.get('turn') else None)
    for s in seated if extra else ():
        if assembled[s]['ok']:
            note_entry(project, s, extra['pending'])
        else:
            unapplied.append(dict(item='pending', code='not_assembled', value=extra['pending'],
                                  reason='{} 的席位没有装配成，待决没有登记'.format(s)))
    facts = state.verify(project, role, side, None, pack)   # 装配后的实况：实权、时点、待决、记忆库
    mem = facts['memory']
    if why and not mem['enabled']:
        mem = dict(mem, reason=why)
    play = dict(memory=mem,
                schema=SCHEMA, game_id=project.name, startup=pack.ref(), role=role, side=side, sides=sides,
                permission=facts['permission'], since=now(), until=until, assembled=assembled, history=[],
                sessions=dict(coordinator=None, seats={s: None for s in seated}), reports=[], events=[],
                opening=facts['opening'], resumed=facts['resumed'], unapplied=unapplied,
                point={s: dict(clock=f['clock'], seq=f['seq'], pending=f['pending'], holder=f['holder'],
                               memory=f['memory']['state']) for s, f in facts['seats'].items()})
    if gap:
        play['ledger_gap'] = gap
    if chosen:
        from roles import authorization
        rec = authorization.choice(play, 'enter', "进场时明确选择仅规划（permission='plan_only'）", None, 'enter',
                                   log=authorization.log_marks(project, seated))
        play.update(plan_only_choice=rec, events=[authorization.choice_event(rec)])
    write_play(project, play)
    return brief(project)


def current(project):
    """本局当前的角色，并再次核对启动交接包仍是登记的那一份。"""
    play = read_play(project)
    try:
        Package.open(project, play['startup']['seal'])
    except StartupError as e:
        raise RoleError('启动交接包已变化：' + str(e) + SETUP_HINT)
    return play


def permit(project, action, seat_session=False):
    """当前角色下是否允许某种动作。seat_session：观察者模式里一方会话自己的权限。不允许时抛错。"""
    play = current(project)
    role = ROLES['roles'][play['role']]
    table = role.get('seat_session', role) if seat_session else role
    need(action in ROLES['actions'], '未知动作 ' + str(action))
    need(action in table['allow'], '{}模式下{}不允许：{}'.format(
        role['title'], '一方会话' if seat_session else '主对话', ROLES['actions'][action]))
    return play


def brief(project):
    """给主对话的角色说明：职责、拒绝边界、停点、入口，以及它可以读的启动成果（模型投影，不含宿主路径）。"""
    with model_facing(project):
        play = current(project)
        card = role_card(play['role'])
        pack = Package.open(project, play['startup']['seal'])
        out = dict(role=play['role'], title=card['title'], side=play['side'], sides=play['sides'],
                   permission=play['permission'], until=play['until'],
                   duty=card['duty'], decides=card['decides'], duties=card['duties'], refuse=card['refuse'],
                   allow=card['allow'], deny=card['deny'], stops=card['stops'], entry=card['entry'],
                   execution=_execution(project, play), executor=_executor(project, play),
                   assembled=play['assembled'], memory=play['memory'],
                   startup=pack.summary(), opening=play.get('opening'), resumed=play.get('resumed'),
                   unapplied=play.get('unapplied') or [])
        if play['role'] == 'observer':
            # 会话标识是换取身份的凭据（access.issue），不进模型投影；宿主另从 read_state 的 sessions 取。
            # 协调者只拿公共摘要；分方资料由各方会话凭宿主签发的 caller 经 seat_packet 领取
            out['seat_sessions'] = {s: dict(packet='roles.entry.seat_packet(project, {!r}, caller)'.format(s),
                                            registered=access._sid(play['sessions']['seats'][s]) is not None) for s in play['sides']}
        else:
            out['package'] = pack.for_seat(play['side'])
        moved = board_moved(project)
        if moved:
            out['board_moved'] = moved
        out['latest_save'] = latest_save(project)
        return for_model(out, project, play['side'])


def seat_packet(project, side, caller=None):
    """一个席位开工时领取的全部内容：本方可见的启动成果、席位句柄和行为边界（模型投影）。
    不含启动对话、对方资料，也不含宿主目录和数据库路径：席位只给不透明句柄，宿主凭 host_seat 换成路径。

    caller：宿主签发的会话身份（roles.access.issue）。经 access.guard 核对，且须是该方自己的会话
    （主会话、分方会话或其子任务）；协调者和另一方一律拒绝，不能凭阵营名领取。
    该方尚未登记任何会话时（宿主正在为新会话准备交接）可不给 caller；一旦登记，就必须给。"""
    with model_facing(project):
        play = current(project)
        need(side in play['sessions']['seats'], '本局没有为 {} 建立席位'.format(side))
        got = claim(project, play, side, caller)
        pack = Package.open(project, play['startup']['seal'])
        ws, control, overview = session_modules()
        p = ws.layout(Path(project).resolve(), ws.load(project), side, 'main')
        card = role_card(play['role'], seat_session=True)
        if got and got['kind'] == 'child':
            card = narrow_card(card, got['allow'])
        seat = {k: handle(side, 'main', k) for k in ('run', 'work', 'batches')}
        seat.update(memory=handle(side, 'main', 'memory') if p['memory'].is_file() else None, holder='host',
                    note='席位文件由宿主持有；句柄只供宿主换成路径（roles.entry.host_seat），模型不直接读写')
        out = dict(schema='ocs.play.seat/2', game_id=play['game_id'], role=play['role'], side=side, branch='main',
                   permission=play['permission'], startup=pack.for_seat(side), seat=seat,
                   duty=card['duty'], allow=card['allow'], deny=card['deny'], rules=card['duties'],
                   duties=card['duties'], refuse=card['refuse'])
        return for_model(out, project, side)



# 宿主持有目录、数据库和原始启动包；模型只经 brief、seat_packet、model_input 收到投影。
# 投影规则沿用模型组合器（model/brief.py）的 PRIVATE、UNSAFE 与 public()：路径、凭据、私密键、
# 别方 viewer 的块一律不进投影，被扣下的只记键名（withheld），不记内容。
HOST_PATH = '〈宿主路径〉'
_WIN = re.compile(r'(?:file:/+|[A-Za-z]:[\\/]|\\\\)(?:[^\\/:*?"<>|\r\n，。；：、）)】]*[\\/])*[^\\/:*?"<>|\s，。；：、）)】]*')
_POSIX = re.compile(r'(?:^|(?<=[\s"\'=（(：:]))/(?:[^/\r\n"\'，。；：、）)】]*/)+[^/\s"\'，。；：、）)】]*')
_REL = re.compile(r'(?:^|(?<=[\s"\'=（(：:]))\.{1,2}[/\\][^\s"\'，。；：、）)】]*')
_ABS = re.compile(r'^\s*(?:file:/|[A-Za-z]:[\\/]|\\\\|/)')
_DROP = object()
LATE = dict(turn=10 ** 9, sop=10 ** 9)      # public() 的时点参数：投影不按时点过滤，只核路径、私密与 viewer


def _composer():
    from model import brief as composer
    return composer


def host_roots(project):
    """已知的宿主目录（最长的先替换）：对局目录、它的上级、工程目录。"""
    roots = set()
    for p in (Path(project).resolve(), Path(project).resolve().parent, ROOT):
        for s in (str(p), p.as_posix()):
            if len(s) > 3:
                roots.add(s)
    return sorted(roots, key=len, reverse=True)


def mask(text, project=None):
    """把文本里的宿主路径换成 HOST_PATH（已知目录先换，再按形状兜底）。用于拒绝消息和投影里的说明文字。"""
    s = str(text)
    for r in host_roots(project) if project is not None else ():
        s = re.sub(re.escape(r), HOST_PATH, s, flags=re.I)
    s = _WIN.sub(HOST_PATH, s)
    s = _POSIX.sub(HOST_PATH, s)
    return _REL.sub(HOST_PATH, s)


def _is_path(s, roots):
    """整项就是一个路径（扣下）；说明文字里夹带的路径另由 mask 换掉。"""
    low = s.strip().casefold()
    return bool(_ABS.match(s)) or any(low.startswith(r.casefold()) for r in roots)


def _view(x, viewer, roots, withheld, at):
    composer = _composer()
    if isinstance(x, Path):
        withheld.append(at)
        return _DROP
    if isinstance(x, dict):
        if x.get('viewer', viewer) != viewer or x.get('hidden') is True or \
                x.get('visibility') in ('secret', 'private', 'hidden', 'opponent'):
            withheld.append(at)
            return _DROP
        out = {}
        for k, v in x.items():
            here = '{}.{}'.format(at, k) if at else str(k)
            if not isinstance(k, str) or composer.PRIVATE.match(k) or composer.UNSAFE.search(k):
                withheld.append(here)
                continue
            got = _view(v, viewer, roots, withheld, here)
            if got is _DROP:
                withheld.append(here)
                continue
            out[k] = got
        return out
    if isinstance(x, (list, tuple)):
        out = []
        for n, v in enumerate(x):
            got = _view(v, viewer, roots, withheld, '{}[{}]'.format(at, n))
            if got is not _DROP:
                out.append(got)
        return out
    if isinstance(x, str):
        if _is_path(x, roots):
            return _DROP
        s = mask(x)
        for r in roots:
            s = re.sub(re.escape(r), HOST_PATH, s, flags=re.I)
        return _DROP if composer.UNSAFE.search(s) else s
    if x is None or type(x) in (bool, int, float):
        return x
    return _DROP


def for_model(obj, project, viewer=None):
    """宿主对象 → 模型投影。去掉宿主路径（整项是路径的扣下，说明文字里的路径换成 HOST_PATH）、
    私密键、凭据和 viewer 不是本方的块；被扣下的键名列在 withheld。最后再过一遍组合器的 public()，
    仍不通过则拒绝（leak_guard），不发出半成品。"""
    withheld = []
    out = _view(obj, viewer, host_roots(project), withheld, '')
    if out is _DROP:
        out = {}
    if isinstance(out, dict):
        out['withheld'] = sorted(set(w for w in withheld if w))
    if not _composer().public(out, viewer, LATE):
        raise RoleError('投影仍含宿主路径或非本方资料，未发出', 'leak_guard')
    return out


def _masked(e, project):
    return RoleError(mask(str(e), project), getattr(e, 'code', None),
                     [mask(p, project) for p in getattr(e, 'problems', None) or []])


class model_facing(object):
    """面向模型的入口：拒绝消息里的宿主路径一律换掉，不把原异常链带出去。StartupError 也转成 RoleError。"""

    def __init__(self, project):
        self.project = project

    def __enter__(self):
        return self

    def __exit__(self, kind, e, tb):
        if e is None or not isinstance(e, (RoleError, StartupError)):
            return False
        err = _masked(e, self.project)
        if isinstance(e, StartupError) and err.code is None:
            err.code = 'seal_mismatch'
        raise err from None


def role_card(role, seat_session=False):
    """一种角色的固定职责与拒绝边界（roles.json）。seat_session：观察者模式下一方会话的那一份。
    refuse 末尾并入 roles.json model.refuse 的总边界（不读宿主目录、不领对方资料、不凭阵营名领取）。"""
    r = ROLES['roles'][role]
    t = r.get('seat_session', r) if seat_session else r
    refuse = list(t.get('refuse') or [])
    refuse += [x for x in (ROLES.get('model') or {}).get('refuse', []) if x not in refuse]
    return dict(role=role, title=r['title'], seat_session=bool(seat_session and 'seat_session' in r),
                duty=t.get('duty') or r['main_dialog'], decides=r['decides'], duties=list(t.get('duties') or []),
                refuse=refuse, allow={a: ROLES['actions'][a] for a in t['allow']},
                deny={a: ROLES['actions'][a] for a in t['deny']}, stops=r['stops'], entry=r['entry'])


def narrow_card(card, allow):
    """子任务的那一份：allow 收窄到登记的范围，其余并入 deny。"""
    out = dict(card)
    keep = [a for a in card['allow'] if a in allow]
    out['allow'] = {a: card['allow'][a] for a in keep}
    out['deny'] = dict(card['deny'], **{a: card['allow'][a] for a in card['allow'] if a not in keep})
    return out


def handle(side, branch, item):
    """席位文件的不透明句柄（不含路径）。"""
    return 'seat:{}/{}/{}'.format(side, branch, item)


def _refuse(code, why):
    raise RoleError(why, code)


def claim(project, play, side, caller):
    """领取 side 的分方资料前核对身份。返回 guard 的投影（另带子任务的 allow），未给 caller 时返回 None。"""
    from roles import access
    reg = (play.get('sessions') or {}).get('seats', {}).get(side)
    if caller is None:
        if access._sid(reg) is not None:
            _refuse('caller_required', '{} 已登记会话：领取本方资料须带宿主签发的 caller（roles.access.issue），'
                                       '不能只凭阵营名'.format(side))
        return None
    got = access.guard(project, caller, 'query')
    if got['kind'] == 'coordinator' or got['side'] is None:
        _refuse('wrong_side', '协调者不领取任何一方的分方资料，只看公共摘要')
    if got['side'] != side:
        _refuse('wrong_side', '这个会话属于 {}，不能领取 {} 的资料'.format(got['side'], side))
    if got['kind'] == 'child':
        task = caller.get('task_id')
        got = dict(got, allow=access.child_scope(play, task, _seat_point(project, side, got['branch'])['clock']))
    return got


def host_seat(project, caller, branch=None):
    """宿主取席位目录（只给宿主，不给模型）：caller 须通过 access.guard，只给它所在一方、分支的路径。
    返回 {side, branch, paths: {名: 路径}, handles: {句柄: 路径}}。协调者没有本方目录，拒绝。"""
    from roles import access
    got = access.guard(project, caller, 'query')
    if got['side'] is None:
        _refuse('wrong_side', '协调者没有本方席位目录')
    branch = branch or got['branch']
    if branch != got['branch']:
        _refuse('bad_branch', '只能取 caller 所在分支 {} 的目录'.format(got['branch']))
    ws, control, overview = session_modules()
    p = ws.layout(Path(project).resolve(), ws.load(project), got['side'], branch)
    paths = {k: str(v) for k, v in p.items() if isinstance(v, Path)}
    return dict(side=got['side'], branch=branch, paths=paths,
                handles={handle(got['side'], branch, k): v for k, v in paths.items()})


def _seat_point(project, side, branch):
    """本方席位的现值读点（只读）：时点、盘面指纹、已确认事件数、待决方。不带事实和日志。"""
    ws, control, overview = session_modules()
    with control.Seat(Path(project).resolve(), side, branch) as seat:
        s = seat.open().s
        pend = s.get('pending') or None
        return dict(clock=dict(s.get('clock') or {}), snapshot=s.get('snapshot'),
                    event_seq=len(s.get('seen_events') or []),
                    pending_actor=pend.get('actor') if isinstance(pend, dict) else None)


def model_input(project, caller, task=None):
    """一次模型输入：获准的角色说明 + 当前任务 + 可见投影，以及组合器编码后的一行 text。
    caller 经 access.guard 核对：分方会话 / 主会话 / 子任务拿本方 for_seat 投影和本方读点；
    协调者只拿公共摘要。task 由宿主给出，同样做投影（路径、私密键、别方 viewer 的块扣下）。"""
    with model_facing(project):
        from roles import access
        got = access.guard(project, caller, 'query')
        play = current(project)
        pack = Package.open(project, play['startup']['seal'])
        side, kind = got['side'], got['kind']
        owner = kind
        if kind == 'child':
            reg = (play['sessions'].get('children') or {}).get(caller.get('task_id')) or {}
            owner = reg.get('parent_kind')
        card = role_card(play['role'], seat_session=owner == 'seat')
        if kind == 'child':
            reg = (play['sessions'].get('children') or {}).get(caller.get('task_id')) or {}
            card = narrow_card(card, access.child_scope(play, caller.get('task_id'), _seat_point(project, side, got['branch'])['clock']))
        if side is None:
            view = dict(summary=pack.summary())
        else:
            view = dict(startup=pack.for_seat(side), point=_seat_point(project, side, got['branch']))
        out = dict(schema='ocs.play.model_input/1', game_id=play['game_id'], role=play['role'],
                   caller={k: got[k] for k in ('kind', 'side', 'branch', 'epoch')},
                   permission=got['permission'], role_card=card, task=task, view=view)
        out = for_model(out, project, side)
        body = {k: v for k, v in out.items() if k != 'withheld'}
        out['text'] = _composer().encode(body)
        return out


# 按登记的角色打开 host_adapter 的入口 ------------------------------------------
def lessons_db():
    """正式经验库（跨局，review/lessons.py）。OCS_LESSONS_DB 可另指；只读打开。"""
    return Path(os.environ.get('OCS_LESSONS_DB') or ROOT / 'review' / 'local' / 'lessons.sqlite')


def lessons_for(project, db=None, overridden_rules=(), today=None, limit=5):
    """按本局绑定经验检索：match 取本局编号，rules_version 取启动交接包的 rules_rev。

    返回 (Lessons 或 None, 状态)。经验库不存在时不检索，状态标 available=False，
    表示“经验未知”，不是“没有适用经验”。"""
    play = current(project)
    path = Path(db) if db else lessons_db()
    status = dict(enabled=True, db=str(path), match=play['game_id'])
    if not path.is_file():
        status.update(available=False, reason='经验库不存在，本局未检索经验（经验状态未知）')
        return None, status
    rules_rev = Package.open(project, play['startup']['seal']).binding()['rules_rev']
    from host_adapter.lessons import Lessons
    status.update(available=True, rules_version=rules_rev)
    return Lessons(path, play['game_id'], rules_rev, overridden_rules, limit, today=today), status


def bind_lessons(project, host, lessons=True, **opts):
    """给宿主接上本局经验检索（默认开启）。lessons：True 用正式库，路径用指定库，False 关闭。
    宿主已自带检索时保留，但对局编号须一致。"""
    host.rt.sch.load()
    s = host.rt.sch.s
    session = (s.get('links') or {}).get('session')
    play = current(project)
    need(session in (None, play['game_id']), '宿主的对局与本局登记不符，不能绑定经验库')
    if host.lessons is not None:
        need(host.lessons.match == play['game_id'], '宿主自带的经验检索不是本局')
        return dict(enabled=True, available=True, source='host', match=host.lessons.match)
    if lessons is False:
        return dict(enabled=False, available=False, reason='调用方关闭经验检索')
    found, status = lessons_for(project, db=None if lessons is True else lessons, **opts)
    host.lessons = found
    return status


def player_loop(project, host, *args, caller=None, lessons=True, lesson_opts=None, token=None, **kw):
    """对弈者的完整单方循环。只有登记为对弈者时才能打开。默认接上本局经验检索，状态在 loop.lessons。

    旧入口（宿主尚未登记主会话时的直连）。给了 caller，或本方主会话已经登记（access.register_main），
    就一律改走 seat_loop：经 guard 核登记与代次、每步重验，不能绕过登记。token() 同 player.open_seat。"""
    play = permit(project, 'full_loop')
    if caller is not None or access._sid(((play.get('sessions') or {}).get('seats') or {}).get(play['side'])):
        if caller is None:
            _refuse('caller_required', '{} 已登记主会话：打开完整循环须带宿主签发的 caller（roles.access.issue），'
                                       '改用 seat_loop'.format(play['side']))
        need(len(args) <= 2, 'seat_loop 只收 context、respond 两个位置参数，其余用关键字')
        a = list(args) + [None] * (2 - len(args))
        return seat_loop(project, host, caller, a[0], a[1], lessons=lessons, lesson_opts=lesson_opts, token=token, **kw)
    host.rt.sch.load()
    state.memory_gate(host.rt.sch.s, '完整循环')   # 席位接了记忆库而库已不在：停止，不带着缺库继续推演
    status = bind_lessons(project, host, lessons, **(lesson_opts or {}))
    from host_adapter.play import PlayerLoop
    loop = PlayerLoop(host, play['role'], *args, **kw)
    loop.lessons = status
    from roles import player, termination

    termination.bind_settled(host.rt, project=project, token=player.seat_token(host, token))
    return loop


def formal_runtime(project, db, gate, **items):
    """主工程正式运行配置（host_adapter/runconfig.py）：按登记的角色与启动交接包装配 Runtime。
    items 是 runconfig 的配置项（board、observe、score、plan、goals、facts、save 等），缺项时抛出并列明原因。
    对弈者再用 runconfig.player_loop(project, host, context, respond) 打开完整循环（验收已接上）。"""
    play = permit(project, 'full_loop')
    from host_adapter import runconfig
    rt = runconfig.assemble(db, gate=gate, package=Package.open(project, play['startup']['seal']), **items)
    try:
        rt.sch.load()
        state.memory_gate(rt.sch.s, '正式运行')   # 席位登记了记忆库而库已不在：不交出带着缺库的 Runtime
    except BaseException:
        close = getattr(rt, 'close', None)
        if callable(close):
            close()
        raise
    return rt


def consultation(project, db, *args, **kw):
    """主导者的一次局部参谋。只有登记为主导者时才能打开。
    旧入口：主会话已登记后须带 caller（关键字），经 guard 核登记与代次；新调用请用 director_request。"""
    caller = kw.pop('caller', None)
    play = permit(project, 'local_loop')
    need(play['role'] == 'director', '局部参谋入口仅限主导者')
    _registered_call(project, play, caller, 'local_loop')
    from host_adapter.staff import Consultation
    return Consultation(db, play['role'], *args, **kw)


def execute_one(project, rt, approved, *args, **kw):
    """主导者授权的单项执行，完成即交还。
    旧入口：主会话已登记后须带 caller（关键字），经 guard 核登记、代次与实权；新调用请用 director_request。
    用户给过长期执行权时可以不带 grant_id（只给 authority），由授权账为这条指令签发单次授权。"""
    caller = kw.pop('caller', None)
    play = permit(project, 'execute_one')
    need(play['permission'] == 'execute', '席位权限是 plan_only：进入角色不会自动获得执行权')
    got = _registered_call(project, play, caller, 'execute_one')
    need(not got or got['kind'] != 'child', '受托的子任务执行用 local_request，不走这个旧入口')
    _no_halt(project, '单项执行')
    from host_adapter import staff
    if len(args) == 1 and 'grant_id' not in kw:
        rec = standing_execute(play)
        need(rec is not None, '单项执行须带用户授予的授权编号（没有有效的长期执行权）')
        rt.sch.load()
        need(rt.sch.s['open'] == approved, '授权、指令或盘面已变化')
        kw['grant_id'] = args[0].derive(rec, approved['id'], [approved['item']])
    return staff.execute_one(rt, play['role'], approved, *args, **kw)


def _registered_call(project, play, caller, action):
    """旧直调入口的复验：给了 caller，或本方主会话已登记，就必须带 caller 并通过 guard（不信报文）。"""
    reg = access._sid(((play.get('sessions') or {}).get('seats') or {}).get(play.get('side')))
    if caller is None and reg is None:
        return None
    if caller is None:
        _refuse('caller_required', '{} 已登记主会话：调用须带宿主签发的 caller（roles.access.issue）'.format(play.get('side')))
    return access.guard(project, caller, action)





# 三种入口按职责互斥，身份一律经 access.guard 按宿主登记核对：
#   seat_loop / run_seat   full_loop：对弈者的主会话（main）、观察者的分方会话（seat）
#   director_request       local_loop / execute_one / publish：主导者的主会话（main）或其子任务（child）
#   local_request          同上三项动作：对弈者的主会话、观察者的分方会话，及各角色受托的子任务
#   coordinator            dispatch：观察者的协调者会话（coordinator）
# 换角色后代次加一，原入口对象（PlayerLoop、Observer、旧 caller）在下一次动作或提交前即被拒（stale_epoch /
# wrong_role / stale_revision），不靠模型遵守角色说明。
HALT_STAGES = ('open', 'start', 'step', 'send', 'import_batch')   # 这些环节前核一次终止记录：halt 时不派发游戏动作
SEAT_OPEN_KEYS = ('host', 'context', 'respond', 'guard', 'lessons', 'lesson_opts', 'project_choice', 'l3', 'accept',
                  'session_root', 'token')


def _block(code, why, problems=None):
    raise RoleError(why, code, list(problems or [why]))


def _need_host(host, what, needs=()):
    """缺宿主能力时明确阻塞（一次列全）：host 本身、host.rt，以及 needs 里列出的宿主回调。"""
    if host is None:
        _block('host_missing', '{}需要宿主（ModelHost 或等价对象），本次没有给出'.format(what), ['host'])
    missing = ['host.rt'] if getattr(host, 'rt', None) is None and 'rt' in needs else []
    missing += ['host.' + n for n in needs if n != 'rt' and not callable(getattr(host, n, None))]
    if missing:
        _block('host_callback_missing', '{}缺宿主能力：{}'.format(what, '、'.join(missing)), missing)


def halt_state(project):
    """的终止记录（只读，termination.resume_point）：{status, halt, event_id, category, resume_by, reason}，
    不带报告与归档路径。 模块读不了时按停派处理（halt=True，status=unknown）：不知道是否已终止时不派发。"""
    try:
        from roles import termination
    except ImportError as e:
        return dict(status='unknown', halt=True, event_id=None, category=None, resume_by=None,
                    reason='终止记录读不了（roles.termination 不可用）：' + str(e))
    r = termination.resume_point(project)
    rec = r.get('record') or {}
    return dict(status=r.get('status'), halt=bool(r.get('halt')), event_id=r.get('event_id'),
                category=rec.get('category'), resume_by=r.get('resume_by'), reason=None)


def _no_halt(project, what):
    h = halt_state(project)
    if h['halt']:
        _block('halted', '本局有生效的终止记录（{} / {}）：{}不派发游戏动作；续推须先经 roles.termination.resume_run'.format(
            h.get('category') or h['status'], h.get('event_id'), what))
    return h


def _seat_guard(project, extra=None):
    """seat_loop 注入 PlayerLoop 的四参数 guard：每个环节按磁盘现状重验（access.guard），推进类环节另核终止记录，
    最后交给调用方可选的 extra。"""
    base = access.loop_guard(project)

    def fn(c, action, point, stage):
        got = base(c, action, point, stage)
        if stage in HALT_STAGES:
            _no_halt(project, '完整循环')
        if extra is not None:
            ok = extra(c, action, point, stage)
            if ok is False or (isinstance(ok, dict) and (ok.get('allowed') is False or ok.get('ok') is False)):
                _block('guard_refused', '附加门禁拒绝：' + str(action))
        return got
    return fn


def seat_loop(project, host, caller, context=None, respond=None, point=None, guard=None, **kw):
    """棋手入口（交  roles.player.open_seat）：打开一方的完整单方循环。

    caller 须是宿主签发并登记过的：对弈者的主会话（先 register_main）或观察者已登记的分方会话；
    主导者、协调者、子任务、未登记、被替换或代次过期的会话一律拒绝（access.guard，action=full_loop）。
    host 须带 rt；context、respond 是宿主回调（PlayerLoop 的同名参数），缺了明确阻塞。
    point：调用方读点（可省）。guard：附加门禁（可省），在 access.guard 之后调。kw 照传 open_seat
    （lessons、lesson_opts、project_choice、l3、accept、session_root、token）。
    有生效的终止记录（ halt）时不打开。返回 PlayerLoop，loop.entry 记下入口、身份种类、阵营与代次。"""
    with model_facing(project):
        _need_host(host, '完整循环', ('rt',))
        missing = [n for n, f in (('context', context), ('respond', respond)) if not callable(f)]
        if missing:
            _block('host_callback_missing', '完整循环缺宿主回调：' + '、'.join(missing), missing)
        if caller is None:
            _block('caller_required', '打开完整循环须带宿主签发的 caller（register_main / Observer.register 后 issue）')
        got = access.guard(project, caller, 'full_loop', point)
        _no_halt(project, '完整循环')
        _no_transition(project, '完整循环')
        from roles import player
        loop = player.open_seat(project, host, caller, context, respond, guard=_seat_guard(project, guard), **kw)
        loop.entry = dict(entry='seat_loop', kind=got['kind'], side=got['side'], role=got['role'], epoch=got['epoch'])
        return loop


def run_seat(project, caller, point, callbacks):
    """驱动一个棋手席位到下一个停点（交  roles.player.run_seat）。callbacks 同 player.SEAT_KEYS：
    给 loop 时须是 seat_loop 打开的那一个（别处直接 new 的 PlayerLoop 不收）；给 host 时先经 seat_loop 打开。
    每次运行前重验 caller 与终止记录。返回 player.run_seat 的结果。"""
    with model_facing(project):
        from roles import player
        cb = dict(callbacks or {})
        loop = cb.pop('loop', None)
        if loop is None:
            opts = {k: cb.pop(k) for k in SEAT_OPEN_KEYS if k in cb}
            loop = seat_loop(project, opts.pop('host', None), caller, opts.pop('context', None),
                             opts.pop('respond', None), point=point, **opts)
        else:
            if not isinstance(getattr(loop, 'entry', None), dict) or loop.entry.get('entry') != 'seat_loop':
                _block('not_via_entry', '只驱动经 roles.entry.seat_loop 打开的循环')
            stray = sorted(k for k in SEAT_OPEN_KEYS if k in cb)
            if stray:
                _block('bad_callbacks', '已打开的循环不再收打开参数：' + '、'.join(stray))
            access.guard(project, caller, 'full_loop', point)
            _no_halt(project, '完整循环')
            _no_transition(project, '完整循环')
        cb['loop'] = loop
        return player.run_seat(project, caller, point, cb)


def director_request(project, caller, request, host, guard=None):
    """主导者入口（交  roles.director.director_request）。caller 须是主导者已登记的主会话或其子任务；
    门禁缺省为 access.guard。发布与单项执行（publish、execute_one）在有生效的终止记录时拒绝（reason=halted）。
    返回  的结果（status、reason、answer……）；缺 host 时明确阻塞。"""
    from roles import director
    _need_host(host, '主导者请求')
    if read_state(project).get('role') != 'director':     # 对弈者也有 query / local_loop，但这个入口只属主导者
        return director._result(request, None, 'rejected', 'wrong_role')
    kind = request.get('kind') if isinstance(request, dict) else None
    if kind in director.FORMAL and halt_state(project)['halt']:
        return director._result(request, None, 'rejected', 'halted')
    return director.director_request(project, caller, request, host, guard=guard or access.guard)


def local_request(project, caller, request, host, guard=None):
    """局部请求的通用入口，写法和返回同 director_request，按本局角色决定凭什么执行：
      主导者          同 director_request：用户的单次授权或长期执行权
      对弈者、观察者   主会话 / 分方会话凭席位自己的执行权，可以不带 grant_id；席位 plan_only 时拒绝
      子任务          须有有效的委托（roles.delegation），且主会话此刻也有这项权限
    协调者没有任何执行权，这里只会被拒绝。"""
    from roles import director
    _need_host(host, '局部请求')
    if read_state(project).get('role') == 'director':
        return director_request(project, caller, request, host, guard)
    kind = request.get('kind') if isinstance(request, dict) else None
    if kind in director.FORMAL:
        if halt_state(project)['halt']:
            return director._result(request, None, 'rejected', 'halted')
        try:
            _no_transition(project, '局部执行')
        except RoleError as e:
            return director._result(request, None, 'rejected', e.code)
    return director.local_request(project, caller, request, host, guard=guard or access.guard)


ITEM_FIELDS = {'id', 'kind', 'level', 'lineage', 'sop', 'watch', 'priority', 'needs', 'tool', 'point'}
SURVEY_FIELDS = {'items', 'facts', 'directions'}
AHEAD = ('unvalidated', 'survey', 'plan', 'plan_held')          # 推进到事项可办之前会遇到、不落子的几步


def seat_items(project, caller, host, survey=None, waive=(), start_ok=False, reason=None, token=None):
    """把事项正式放进席位，并把本席的正式流程推进到有事项可办即停。不问模型，不发布，不落子，不推进时点。

    事项的正式来源是调度器的清点（SURVEY）。没有登记枚举器时它本来就交外部报回，这里经 Runtime.submit 报回 survey；本节点
    已清点过的，经调度器的可信更新 Scheduler.note 补入。两条都由调度器受理并记日志，不直接写库。
      survey    {items[, facts][, directions]}。事项只收 ITEM_FIELDS，批次、核准、状态写不进来
      waive     暂不制定的计划键（L4、ORG、L2:<回合> ……），只答调度器此刻真的在问的
      start_ok  没有记忆库可供核对起点时，用户确认起点存档就是当前盘面
    后两项是用户的决定，须有用户原话 reason，核法同授权（roles.authorization.check_user）。
    返回 {state, ready, items, clock[, next]}。state：ready 有事项可办；waiting 停在 next 所列的那一步；full_loop 前面还有要落子或
    推进的步骤，须由完整循环办。计划待发布时用 request-draft 和 publish 请求。"""
    from loop import runtime
    from roles import authorization
    _need_host(host, '放入事项')
    got = access.guard(project, caller, 'local_loop')
    if got['kind'] not in ('main', 'seat'):
        raise RoleError('只有主会话或分方会话可以放入事项', 'action_denied')
    _no_halt(project, '放入事项')
    _no_transition(project, '放入事项')
    waive = list(waive)
    if waive or start_ok:
        token = authorization.check_user(project, [caller['side']], 'user', reason, None, token, '暂不制定计划或确认起点')
    rt = host.authority.rt
    sch = rt.sch

    def bad(ok, why, code='bad_items'):
        if not ok:
            raise RoleError(why, code)
    if survey is not None:
        bad(isinstance(survey, dict) and survey.get('items') and set(survey) <= SURVEY_FIELDS and isinstance(survey['items'], list),
            '须为 {items[, facts][, directions]}，items 至少一项')
        bad(all(isinstance(i, dict) and set(i) <= ITEM_FIELDS for i in survey['items']),
            '事项只收 {}。批次用 request-batch 存，核准由调度器给'.format('、'.join(sorted(ITEM_FIELDS))))
        facts, ways = survey.get('facts', {}), survey.get('directions', [])
        bad(isinstance(facts, dict) and not any('.' in k or ':' in k for k in facts), 'facts 须为对象，名称不含 . 和 :（留给宿主同步）')
        bad(isinstance(ways, list) and all(isinstance(d, str) and d for d in ways), 'directions 须为名称数组')
        try:
            runtime.check_items(survey['items'], len(sch.s['sop']))
        except runtime.ProviderError as e:
            raise RoleError(str(e), 'bad_items')

    def send(reply):
        out = rt.submit(dict(reply), run=False)
        bad(out['state'] == 'accepted', '调度器没有收下：' + str(out.get('error')), 'report_rejected')

    with host.mutex.recovering():
        for _ in range(40):
            sch.load()
            s, opened = sch.s, sch.s['open'] or {}
            if not opened:
                why, _key = sch.ahead()
                sch.load()                                 # ahead 会在内存里补空计划，不留
                if survey is not None and why not in ('unvalidated', 'survey') and (why in AHEAD or why is None):
                    new = [i for i in survey['items'] if any(s['items'].get(i['id'], {}).get(k) != v for k, v in i.items())]
                    bad(not any(i['id'] in s['items'] for i in new), '事项编号已用于另一内容，换一个编号', 'item_exists')
                    if new:
                        sch.note(dict({k: v for k, v in survey.items() if k != 'items'}, items=new), 'request-item')
                    survey = None
                    continue
                if why is None:
                    ready = [i['id'] for i in sch.agenda() if sch.allowed(i, *sch.standing())]
                    sch.load()
                    return _items(sch, 'ready' if ready else 'waiting', ready)
                if why not in AHEAD:
                    return _items(sch, 'full_loop', [], dict(kind=why))
                out = rt.run(steps=1)
                if out['state'] not in ('handoff', 'limit'):
                    raise RoleError('正式流程停在 {}：{}'.format(out['reason'], out.get('error') or ''), 'loop_stopped')
                continue
            kind, choice, key = opened['kind'], opened.get('choice'), opened.get('key')
            if kind == 'SURVEY' and survey is not None:
                send(dict(survey, status='ok'))
                survey = None
            elif kind == 'VALIDATE' and start_ok:
                send(dict(status='ok', reason='用户确认：' + reason))
            elif kind == 'WAIT' and choice in ('plan', 'unresolved') and key in waive and key in s['plans']:
                send(dict(dict(proceed=True, text=reason), **{} if token is None else dict(token=token)))
            elif kind == 'WAIT' and choice in ('plan', 'unresolved') and survey is not None:
                sch.note({}, 'request-item')
            else:
                state_ = 'full_loop' if kind in ('EXECUTE', 'ADVANCE', 'RECOVER') else 'waiting'
                return _items(sch, state_, [], {k: opened.get(k) for k in ('id', 'kind', 'choice', 'key', 'focus', 'reason') if opened.get(k)})
    raise RoleError('推进了 40 步仍没有停下', 'loop_stopped')


def _items(sch, state_, ready, at=None):
    out = dict(state=state_, ready=ready, items={k: i['status'] for k, i in sch.s['items'].items()}, clock=dict(sch.s['clock']))
    return dict(out, next=at) if at else out


# 子任务的执行委托（roles.delegation）。host 是 ScopedHost：玩家的话由它核实来源，撤销时由它收回已签的授权
def delegate(project, caller, did, body):
    """主会话把执行交给自己派出的子任务。body 见 roles.delegation。"""
    from roles import delegation
    return delegation.delegate(project, caller, did, body)


def designate_child(project, did, body, source, host):
    """玩家直接指定子任务。source 是可信界面对这条消息的身份绑定，由宿主核实是真人。"""
    _need_host(host, '玩家指定子任务', ('designate',))
    return host.designate(did, body, source)


def revoke_delegation(project, did, reason, host, source=None):
    """撤销委托。source 给出时是玩家提出，否则由宿主所代表的会话提出。"""
    _need_host(host, '撤销委托', ('undelegate',))
    return host.undelegate(did, reason, source)


def coordinator(project, caller):
    """协调者入口：caller 须是观察者模式下已登记的协调者会话（access.guard，action=dispatch）。
    返回 roles.observer.Observer（带 o.caller）；换角色后旧实例的写入由 Observer 自身拒绝（stale_revision）。"""
    with model_facing(project):
        if caller is None:
            _block('caller_required', '协调者入口须带宿主签发的 caller')
        got = access.guard(project, caller, 'dispatch')
        need(got['kind'] == 'coordinator', '协调者入口只收协调者会话')
        from roles.observer import Observer
        o = Observer(project)
        o.caller = dict(caller)
        return o


def resume_role(project, caller=None, transition_id=None):
    """角色恢复入口（play.json 已在时）：state.verify 逐项核对实况（封存、局号、席位、实权；不符即拒），
    再查  终止记录与各席记忆库。除下面一项外只读。
    上次进程中断留下的单次授权执行窗口在核对前先收回（authorization.recover_windows，记进该席 control.jsonl），
    收回了的列在 recovered：[{side, branch, request_id, inflight}]，inflight 是仍须按原请求核清的提交号。

    caller（可省）经 access.guard 核为 query：给了就只返回它这一方的席位读点（协调者只见各席公开时点）。
    transition_id（可省）：续接一次未完成的切换，交  roles.transition.resume； 未就绪时阻塞（transition_not_ready）。
    返回模型投影：role、side、sides、epoch、revision、permission、resumed、drift、memory、seats{clock, pending,
    permission, holder, memory}、execution（同 brief）、halt、blocked（依赖缺失而停止的动作）、dispatch（能否派发游戏动作）、entry（本角色该走的入口）。"""
    with model_facing(project):
        from roles import authorization
        play = current(project)
        recovered = authorization.recover_windows(project)
        facts = state.verify(project)
        got = access.guard(project, caller, 'query') if caller is not None else None
        moved = None
        if transition_id is not None:
            moved = _transition('resume')(project, transition_id)
        halt = halt_state(project)
        blocked = []
        seats = {}
        for s, f in sorted(facts['seats'].items()):
            if got is not None and got['side'] is not None and got['side'] != s:
                continue
            mem = f['memory']['state']
            if mem == 'missing':
                blocked.append(dict(code='memory_unavailable', side=s, text=mask(f['memory']['reason'], project)))
            if not f['assembled']:
                blocked.append(dict(code='not_assembled', side=s, text='{} 的席位尚未装配'.format(s)))
            seats[s] = dict(clock=f['clock'], pending=f['pending'], permission=f['permission'], holder=f['holder'],
                            frozen=f['frozen'], memory=mem)
        if halt['halt']:
            blocked.append(dict(code='halted', side=None, text='有生效的终止记录：不派发游戏动作'))
        if moved is None:
            moved = _open_transition(project)
        if moved is not None and moved.get('status') not in ('active', 'aborted', 'failed'):
            blocked.append(dict(code='transition_open', side=None,
                                text='切换 {} 尚未了结（{}）：迁移期间只允许恢复与必要核验'.format(
                                    moved.get('transition_id'), moved.get('status'))))
        out = dict(schema='ocs.play.resume/1', game_id=play['game_id'], role=play['role'], side=play['side'],
                   sides=play['sides'], epoch=play['epoch'], revision=play['revision'], permission=facts['permission'],
                   resumed=facts['resumed'], drift=facts['drift'], memory=facts['memory'], seats=seats,
                   halt={k: halt[k] for k in ('status', 'halt', 'event_id', 'category', 'resume_by')},
                   blocked=blocked, dispatch=not blocked, entry=ENTRY_OF[play['role']],
                   caller=None if got is None else {k: got[k] for k in ('kind', 'side', 'branch', 'epoch')},
                   execution=_execution(project, state.read_state(project)), transition=moved,
                   latest_save=latest_save(project))
        if recovered:
            out['recovered'] = recovered
        return for_model(out, project, None if got is None else got['side'])


def _open_transition(project):
    """尚未了结的迁移摘要（transition.status； 没有这个函数时为 None）。"""
    from roles import transition
    fn = getattr(transition, 'status', None)
    return fn(project) if callable(fn) else None


def _no_transition(project, what):
    """有尚未了结的切换时不打开推进类入口（迁移期间只允许恢复与必要核验）。"""
    t = _open_transition(project)
    if t is not None and t.get('status') not in ('active', 'aborted', 'failed'):
        _block('transition_open', '切换 {} 尚未了结（{}）：{}暂停，先经 R5 resume 续完或 abort'.format(
            t.get('transition_id'), t.get('status'), what))


ENTRY_OF = dict(opponent='roles.entry.seat_loop（主会话先 register_main）',
                director='roles.entry.director_request（主会话先 register_main）',
                observer='roles.entry.coordinator（协调者）+ roles.entry.seat_loop（各分方会话）')



def _as(action):
    """把 guard 固定到某个入口动作名（别包还在用旧动作名核对时，由入口这一层按正确的动作核）。"""
    def fn(project, caller, _action, point=None):
        return access.guard(project, caller, action, point)
    return fn


def board_moved(project, branch='main'):
    """盘面是不是已在写入入口之外走动（用户自己走子等）。返回说明，逐行；没有走动或没有登记执行账时为空表。只读。"""
    ws, control = state.session_modules()
    wire = control.loop()[1]
    sess = ws.load(Path(project).resolve())
    side = next((s for s in sess['sides'] if sess['seats'].get(s, {}).get('control') == 'harness'), None)
    return wire.board_moved(control.formal_links(Path(project).resolve(), sess, side, branch)) if side else []


def manual_check(project, caller=None, **kw):
    """手工走子接回：只读核对（roles.manual_moves.check）。返回模型投影。"""
    from roles import manual_moves
    with model_facing(project):
        if caller is not None:
            access.read_caller(caller)
        return for_model(manual_moves.check(project, caller, **kw), project, (caller or {}).get('side'))


def manual_register(project, caller, **kw):
    """手工走子接回：登记为执行账的手工段，并推到记忆库、调度器、共同盘面和授权账（roles.manual_moves.register）。"""
    from roles import manual_moves
    with model_facing(project):
        got = manual_moves.register(project, caller, **kw)
        return for_model(dict(got, latest_save=manual_moves.latest(project)), project, caller.get('side'))


def manual_discard(project, caller, reason, **kw):
    """用户放弃手工改动，盘面以执行账终点为准（roles.manual_moves.discard）。"""
    from roles import manual_moves
    with model_facing(project):
        return for_model(manual_moves.discard(project, caller, reason, **kw), project, caller.get('side'))


def sync(project, caller=None, commit_id=None, branch='main', **kw):
    """按视角补同步（ roles.sync.sync）。给了 caller 就按 roles.json 的 sync 入口核（宿主内部调用可省）。
    kw 照传（deliver、memory、impact）。"""
    from roles import sync as r4sync
    return r4sync.sync(project, commit_id=commit_id, branch=branch, caller=caller,
                       guard=_as('sync') if caller is not None else None, **kw)


def submit(project, caller, point, instruction, execute, verify=None, formal=True, rows=None):
    """经共同盘面唯一入口提交（ roles.commit.submit_once）。formal=True：本机执行器正式落子，先按
    submit_execute（须实权 execute）核；formal=False：登记玩家动手后报回的回执，按 submit 核。有终止记录时拒绝。"""
    from roles import commit
    access.guard(project, caller, 'submit_execute' if formal else 'submit', point)
    _no_halt(project, '提交')
    return commit.submit_once(project, caller, point, instruction, execute, verify=verify, guard=access.guard, rows=rows)


def recover(project, caller, recover_fn=None, verify=None, commit_id=None, branch='main', **kw):
    """核清本方不明回执（ roles.commit.recover，按原回执补账、不重做）。终止记录不拦恢复。"""
    from roles import commit
    return commit.recover(project, caller, recover_fn=recover_fn, verify=verify, commit_id=commit_id, branch=branch,
                          guard=access.guard, **kw)


def coordinator_end(project, caller, limit, point, assessment, prior=None):
    """协调者有证据的提前结束判断（ roles.termination.assess_early_end），按 coordinator_end 入口核。只读。"""
    from roles import termination
    return termination.assess_early_end(project, caller, limit, point, assessment, guard=_as('coordinator_end'),
                                        prior=prior)


def omniscient_view(project, caller, grant=None):
    """观察者的全知视角（ roles.visibility）：caller 须是协调者（omniscient_view 入口）。给 grant（玩家本人
    by=user 的授权）时启用，否则只读当前视角。"""
    from roles import visibility
    access.guard(project, caller, 'omniscient_view')
    if grant is None:
        return visibility.view(project)
    return visibility.enable_omniscient(project, grant, caller)


def public_view(project, caller, reason=''):
    """观察者视角切回公开（ roles.visibility.set_public）：caller 须是协调者。只收窄，不需要玩家授权。"""
    from roles import visibility
    access.guard(project, caller, 'omniscient_view')
    return visibility.set_public(project, reason)


def declare_option(project, caller, option, source, point=None, certified=None, reason=None, affects=None):
    """登记用户声明启用的可选规则（roles.options.declare_option）。caller 是转达的主会话或协调者（declare_option 入口）；
    分方会话与子任务拒绝。source 由宿主按真实的用户消息绑定（{kind: 'user', ...}），模型会话不能自称用户；拿会话身份充当
    来源的由 options 拒绝（need_player）。affects：这条规则影响的领域，原样转交（目录里没有的规则才用得上）。返回值含各代管方的记忆补齐清单，交宿主处理，不直接转给模型。"""
    from roles import limits, options
    access.guard(project, caller, 'declare_option')
    try:
        return options.declare_option(project, source, option, point=point, certified=certified, reason=reason,
                                      affects=affects)
    except limits.LimitError as e:             # 入口层统一抛 RoleError，原因码不变
        raise RoleError(str(e), e.code) from e



def _transition(name):
    """roles.transition 的某个函数；磁盘上还没有时明确阻塞（不在  自己实现迁移）。"""
    from roles import transition
    fn = getattr(transition, name, None)
    if not callable(fn):
        _block('transition_not_ready', '迁移执行未就绪：roles.transition.{} 尚未实现'.format(name))
    return fn


def begin_ready():
    """的 begin 能否一路走到 active：transition.begin 存在，且 transition.complete() 为真（只做到
    reconciled 时为假）。为假时 switch 不转交 begin，免得冻结提交、暂停席位后停在半途。"""
    from roles import transition
    complete = getattr(transition, 'complete', None)
    return callable(getattr(transition, 'begin', None)) and callable(complete) and bool(complete())


def switch_request(project, role, side=None, clean_session=False, reason='', transition_id=None,
                   expected_revision=None, revoke_execute=False):
    """把 switch 的参数拼成  的请求（CONTRACT 第 3 节）。expected_revision 不给时取当前 play.revision；
    transition_id 不给时生成。对弈者 ↔ 主导者没给 side 时沿用旧语义“保持受管阵营”（keep=managed）。
    clean_session 只作为请求（clean_session_requested），不能当作已隔离的证明。
    revoke_execute=True：用户指定取消执行权，切换后各席 plan_only，长期执行权一并取消；这算明确选择仅规划，以后的切换也保持。"""
    play = read_state(project)
    req = dict(kind='switch', transition_id=transition_id or 'switch-' + uuid.uuid4().hex,
               expected_revision=play['revision'] if expected_revision is None else expected_revision,
               target_role=role, target_side=side, reason=reason or '', clean_session_requested=bool(clean_session))
    if side is None and role in ('opponent', 'director') and play.get('role') in ('opponent', 'director'):
        req['keep'] = 'managed'
    if revoke_execute:
        req['revoke_execute'] = True
    return req


def switch(project, role, side=None, clean_session=False, reason='', transition_id=None, expected_revision=None,
           host=None, deliver=None, caller=None, recover_fn=None, revoke_execute=False):
    """长期换角色或换边：拼成请求后先 transition.resolve（目标不明、前置缺项、读点过期都在这里拒绝），
    再交  的 begin。 的 begin 已就绪时返回它的结果（另带 brief 当且仅当迁移已生效）。

    宿主注入（起，原样转交 transition.begin，不入记录）：host 是宿主会话适配器（roles.workers.SessionHost
    实现，撤销旧会话、建可核验的新会话）；deliver(消息) 把待决交给用户 / 对方；caller、recover_fn 用于核清提交账
    里回执不明的提交。缺 host、宿主没有隔离能力、或有待决须交给用户 / 对方而缺 deliver 时， 在登记、冻结之前
    就拒绝（no_host / no_isolation / no_deliver，problems 列出缺项），原状态一个字节不变。须重建干净会话的路线
    仍要求调用方请求 clean_session=True，但这只是请求，隔离以宿主核验为准。

    revoke_execute：用户指定取消执行权（见 switch_request）；缺省保留。

    begin 未就绪时（complete() 为假）一律阻塞为 transition_not_ready：只改 play.json 的过渡路径已随 退役。"""
    req = switch_request(project, role, side, clean_session, reason, transition_id, expected_revision, revoke_execute)
    with model_facing(project):
        from roles import transition
        if transition_id is not None and begin_ready() and transition.status(project, transition_id) is not None:
            # 同一切换的重试（含已生效之后）：不再走预览闸门，由 begin 按记录续做或返回原结果
            out = transition.begin(project, req, caller=caller, recover_fn=recover_fn, host=host, deliver=deliver)
            if isinstance(out, dict) and out.get('status') == 'active':
                out['brief'] = brief(project)
            return out
        pv = transition.resolve(project, req)
        if begin_ready():
            rule = (pv.get('sessions') or {}).get('rule')
            if rule not in (None, 'revalidate'):
                need(clean_session, '{}：{}。须请求干净的新会话（clean_session=True）'.format(
                    pv['route'], pv['sessions']['text']))
            out = transition.begin(project, req, caller=caller, recover_fn=recover_fn, host=host, deliver=deliver)
            if isinstance(out, dict) and out.get('status') == 'active':
                out['brief'] = brief(project)
            return out
        _block('transition_not_ready', '迁移执行未就绪（roles.transition.begin 还不能走到 active）：{} 不只改 play.json '
                                       '冒充迁移'.format(pv['route']))


def publish_role(project, expected_revision, epoch, transition_id, role, side, reason='', sessions=None,
                 permission=None, transition=None, revoke_execute=False):
    """发布一次角色变更（ 冻结后只经这里写角色，CONTRACT 第 4 节）：一次 update_state 提交 role、side、
    since、会话登记（缺省全部作废：sessions.seats 只留新角色的受管方、值为 None，子任务一并清掉）、history
    与 role_change 事件；role 或 side 变化即换代（epoch 加一）。expected_revision / epoch 是发布方读到的版本，
    已变则整次拒绝（stale_revision）。同一 transition_id 重试不重复生效。permission 缺省取
    新角色的默认实权；主导者另看长期执行权，有效就仍是 execute；用户明确选过仅规划的仍是 plan_only。
    revoke_execute=True（用户在换角色时指定取消）：权限为 plan_only，同一次提交里登记为明确选择仅规划，长期执行权的登记改为
    revoked。返回提交后的 play。"""
    from roles import authorization
    need(role in ROLES['roles'], '角色取 ' + '、'.join(ROLES['roles']))
    need(isinstance(transition_id, str) and transition_id.strip(), '需给出 transition_id')
    play = read_state(project)
    if role == 'observer':
        need(side is None, '观察者不持有任何一方')
    else:
        need(side in play['sides'], '需指明阵营：' + '、'.join(play['sides']))
    managed = state.seated(role, play['sides'], side)
    if revoke_execute:
        permission = 'plan_only'
    elif permission is None:
        if any(plan_only_choice(play, s) for s in managed):
            permission = 'plan_only'
        else:
            permission = 'execute' if standing_execute(play, side) else default_permission(role)
    at = now()
    hist = dict(id='switch-' + transition_id, at=at, transition_id=transition_id, role=play['role'],
                side=play['side'], epoch=play['epoch'], reason=reason, sessions=play['sessions'],
                permission=play.get('permission'))
    ev = dict(id='role-change-' + transition_id, kind='role_change', at=at, transition_id=transition_id,
              before=dict(role=play['role'], side=play['side'], epoch=play['epoch']),
              after=dict(role=role, side=side), transition=transition)
    patch = dict(role=role, side=side, since=at, history=[hist], events=[ev],
                 sessions=sessions if sessions is not None else dict(coordinator=None, seats={s: None for s in managed}),
                 permission=permission)
    held, marks = play.get('plan_only_choice'), authorization.log_marks(project, managed)
    if held:                                 # 记录（含已取消的）原样保留；新席的日志另起，行数标记重取
        patch['plan_only_choice'] = dict(held, log=marks)
    if revoke_execute:
        why = reason or '换角色时取消'
        patch['plan_only_choice'] = authorization.choice(play, 'switch', why, None, 'switch/' + transition_id, at=at, log=marks,
                                                         transition_id=transition_id)
        patch['events'].append(authorization.choice_event(patch['plan_only_choice']))
        rec = play.get('standing_execute')
        if isinstance(rec, dict) and rec.get('status') == 'active':
            patch['standing_execute'], ended = authorization._revoked(rec, why, transition_id=transition_id)
            patch['events'].append(ended)
    return state.update_state(project, expected_revision, epoch, 'role/' + transition_id, patch)
