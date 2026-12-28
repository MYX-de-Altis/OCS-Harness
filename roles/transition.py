"""换角色、换边与接管· 第一节：解析用户意图并预览。

用户的一句“换一下”可能是五种意图之一，这里先分清再预览，不执行：
  pause      暂停一个代管席位（session.control.pause 的语义，角色与代次不变）
  takeover   玩家临时接管一个代管席位（control.takeover，角色与代次不变）
  handback   把临时接管的席位交回（control.handback）
  switch     长期换角色（对弈者 / 主导者 / 观察者之间，可同时换方）
  swap_side  同角色换边（OA ↔ OB、DA ↔ DB）
另有两种不算迁移的结果：current（相同角色、相同方的重复请求，只返回当前状态）和
clarify（目标不明：列出可选项请用户选，不改盘）。

席位配置（CONTRACT 第 2 节）只由 role、side 和 Package.sides() 推出，阵营名不写死：
  对弈者 side=X：主对话是 X 的棋手、受管 X，用户持另一方；
  主导者 side=X：用户指挥 X、主对话是 X 的参谋、受管 X；
  观察者 side=None：用户旁观，双方各一独立会话、都受管。

preview(project, request) 只读：读 play.json（ read_state）、核对实况（ verify）、读共同盘面
（ survey，不建索引）、读玩家曾阅范围（ exposure）、读各席在途指令；不写 play.json、session.json，
不建会话、不冻结。目标确定且没有前置缺项、带了 transition_id 和 expected_revision 时 ready=True，
之后才轮到 begin。

第二节（，文件后半）：begin(project, request) / resume(project, transition_id) / abort(...)。
begin 登记迁移记录（roles/migration.py，transition_id 幂等、落盘），冻结提交（ commit.freeze）并暂停各代管席位的
自动运行（Runtime 暂停文件，阻止新派发），核清在途（已确认的先入账，未知结果停在 blocked 恢复态），
保存待决、受托链、计划版本、读点、预算与未发报告，到 reconciled 为止。staged / active（起）经
NEXT_STEPS 挂接；resume 从记录的阶段续做，abort 在 staged 之前解冻、解除暂停、回到原配置。
临时的 pause / takeover / handback 沿用 session.control 的原语义，不冻结、不换代。

第三节：reconciled → staged，迁移席位和权限（stage_seats，登记在 NEXT_STEPS['reconciled']）。
按目标配置改 session.json（受管方 harness、其余 opponent；切换后的实权见 seat_permissions：对弈者与观察者取角色默认的
执行权，主导者只在用户给过长期执行权且没取消时保留，否则 plan_only；用户明确选过仅规划的一直是 plan_only；
委托范围与授权终点照留，不因切换放宽），
退出代管一方的私有库整目录封存隔离（roles/transition/sealed/，带指纹清单），再进入时先校验封存；
新增受管方从当前核实盘面（时点、盘面指纹）与该方可见历史装配，不回到开局；最后经  entry.publish_role
发布角色（换代、旧会话作废），再核对 play、session 与真实席位一致。staged 之后不能放弃，所以在 active
接上之前 begin / resume 只在显式 until='staged' 时越过 reconciled。

第四节：staged 之内、active 之前的子步骤“重建干净会话”（rebuild_sessions）。经宿主（ SessionHost，
begin / resume / rebuild 的 host 参数注入）撤销旧会话及其子任务的宿主句柄，取得新上下文和可核验的新会话标识
（观察者目标经  Workers.start；单方目标由这里按同一套核验建主会话再经  access.register_main 登记），
历史里记下玩家曾阅全知的事实，再把续接资料按方转交（每个新会话只收本方的计划版本、读点、预算），把待决按
deliver_to 重发（投影到应答方视角）。调用方自报的 clean_session 不算证明：没有宿主或宿主没有隔离能力时
明确阻塞并列出缺项。answer_ticket 只受理重发到的那个新会话（或用户）的答复，旧会话一律拒绝。

第五节（，文件末尾）：staged → active（activate，登记在 NEXT_STEPS['staged']）。复核一致后解冻提交账
（fence 为新代次）、解除本迁移加的暂停、再复核，advance 到 active；每步记进 activation，中途退出 resume 续做不重复。
begin 的闸门（lacking）在写任何东西之前拒绝缺 host / deliver 的完整迁移。Python 3.6+。
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for extra in (str(ROOT), str(ROOT / 'session')):
    if extra not in sys.path:
        sys.path.append(extra)

from startup.package import Package          # noqa: E402
from startup.scan import StartupError        # noqa: E402
from roles import state                      # noqa: E402
from roles.state import RoleError            # noqa: E402

ROLES = json.loads((HERE / 'roles.json').read_text('utf8'))
ROLE_NAMES = ('opponent', 'director', 'observer')
KINDS = ('switch', 'swap_side', 'pause', 'takeover', 'handback')
TEMPORARY = ('pause', 'takeover', 'handback')
KEEP = ('user', 'managed')            # 对弈者 ↔ 主导者且没给目标方时：保持用户阵营 / 保持受管阵营

# 会话重建要求（与 transitions.csv 的“重建会话要求”一列同文）
REBUILD = dict(
    revalidate='重验本方视角，作废旧身份',
    clean_seat='干净的新会话，仅接目标方资料',
    coordinator_and_seats='协调者与双方独立新会话')


# 席位配置（纯计算）-------------------------------------------------------------
def other_side(sides, side):
    return next(s for s in sides if s != side)


def config(role, side, sides):
    """一种席位配置：用户方、主对话、受管席位、视角。sides 取自 Package.sides()。"""
    sides = list(sides)
    if role == 'observer':
        return dict(role=role, side=None, user_side=None, user='观察', main='协调者', managed=list(sides),
                    view=dict(user='observer', main='coordinator', seats=list(sides)))
    if role == 'opponent':
        user = other_side(sides, side)
        return dict(role=role, side=side, user_side=user, user='持 ' + user, main='棋手 ' + side, managed=[side],
                    view=dict(user=user, main=side, seats=[side]))
    return dict(role=role, side=side, user_side=side, user='指挥 ' + side, main='参谋 ' + side, managed=[side],
                view=dict(user=side, main=side, seats=[side]))


def label(role, side, sides):
    """测试缩写 OA/OB/DA/DB/V（A、B 按 Package.sides() 的顺序）。只用于显示和测试，不存为正式角色。"""
    if role == 'observer':
        return 'V'
    return {'opponent': 'O', 'director': 'D'}[role] + 'AB'[list(sides).index(side)]


def actions(role):
    r = ROLES['roles'][role]
    return set(r['allow'])


def plan(sides, before, target):
    """一条有向迁移的差异（不读写文件）。before、target 是 (role, side)。

    返回 kind（switch / swap_side / current）、route（如 OA>DB）、before / after 配置、
    seats（kept 保留同方历史、added 新增受管、exited 退出代管）、user（用户方变化）、
    sessions（重建会话要求：rule、text、invalidate 作废的旧会话、create 要新建的会话）、
    actions（主对话可做动作的增减）、epoch_change（是否换代）。"""
    sides = list(sides)
    b, a = config(before[0], before[1], sides), config(target[0], target[1], sides)
    route = '{}>{}'.format(label(before[0], before[1], sides), label(target[0], target[1], sides))
    if (b['role'], b['side']) == (a['role'], a['side']):
        return dict(kind='current', route=route, before=b, after=a, epoch_change=False,
                    seats=dict(kept=list(b['managed']), added=[], exited=[]))
    kept = [s for s in sides if s in b['managed'] and s in a['managed']]
    added = [s for s in sides if s in a['managed'] and s not in b['managed']]
    exited = [s for s in sides if s in b['managed'] and s not in a['managed']]
    if a['role'] == 'observer':
        rule = 'coordinator_and_seats'
    elif b['role'] == 'observer' or not kept:
        rule = 'clean_seat'          # 协调者看过双方，或换了受管方：只凭目标方资料新开
    else:
        rule = 'revalidate'          # 同一方的对弈者 ↔ 主导者：同方历史可复用，旧身份作废
    create = (['coordinator'] + ['seat:' + s for s in a['managed']]) if a['role'] == 'observer' \
        else ['main:' + a['side']]
    invalidate = (['coordinator'] + ['seat:' + s for s in b['managed']]) if b['role'] == 'observer' \
        else ['main:' + b['side']]
    ga, gb = actions(a['role']), actions(b['role'])
    return dict(kind='swap_side' if a['role'] == b['role'] else 'switch', route=route, before=b, after=a,
                epoch_change=True,
                seats=dict(kept=kept, added=added, exited=exited),
                user=dict(before=b['user_side'], after=a['user_side'], changed=b['user_side'] != a['user_side']),
                sessions=dict(rule=rule, text=REBUILD[rule], create=create, invalidate=invalidate,
                              note='保留只表示可复用同方已核实的历史，不继续使用原会话身份；'
                                   '调用方自报 clean_session 不算隔离证明'),
                actions=dict(gained=sorted(ga - gb), lost=sorted(gb - ga)),
                exited_note=['{} 的私有历史封存隔离，不交给新会话'.format(s) for s in exited],
                added_note=['{} 须取得最新可信存档及该方合法历史，从当前核实盘面装配'.format(s) for s in added])


def matrix(sides):
    """五种配置之间的 20 条有向迁移，按 (from, to) 缩写给出 plan。"""
    sides = list(sides)
    states = [('opponent', s) for s in sides] + [('director', s) for s in sides] + [('observer', None)]
    out = {}
    for b in states:
        for a in states:
            if b != a:
                p = plan(sides, b, a)
                out[p['route']] = p
    return out


# 切换后的实权---------------------------------------------------
# 长期执行权的登记在 play.standing_execute（roles.authorization），不绑代次；换角色只在用户指定取消时改它。
# 执行权默认一直有，只有主导者（用户指挥）须用户授权；换角色时长期执行权保留，除非用户在请求里指定取消

# 用户明确选过仅规划的（play.plan_only_choice）一直保持，直到用户明确取消；默认、模式上限、玩家接管造成的 plan_only 不算。
WHY = dict(default='{role}默认有执行权', standing_kept='用户给过长期执行权且未取消：保留',
           user_revoked='用户在本次切换中指定取消执行权',
           user_plan_only='用户此前明确选择仅规划，保持；要恢复执行权请明确取消', needs_grant='{role}须用户授权才有执行权：没有长期执行权，须重新授权',
           mode_cap='对局模式的上限是 plan_only', exited='退出代管', not_managed='不由本机代管')


def seat_permissions(play, sides, p, was, revoke=False, cap='execute'):
    """切换后各席的实权（不读写文件）。p 是 plan() 的结果或同形的 dict（before、after 配置）；was：{阵营: 切换前实权}；
    cap：对局模式允许的上限。返回 {阵营: {before, after, reason, text, regrant}}：
    reason 取 WHY 的键；regrant 表示要有执行权须用户再授权。非受管方 after 为 None。"""
    from roles import entry
    role = p['after']['role']
    default = entry.default_permission(role)
    choice = entry.plan_only_choice(play)
    out = {}
    for s in sides:
        before = was.get(s) if s in p['before']['managed'] else None
        if s not in p['after']['managed']:
            now, why = None, 'exited' if s in p['before']['managed'] else 'not_managed'
        elif revoke:
            now, why = 'plan_only', 'user_revoked'
        elif cap != 'execute':
            now, why = 'plan_only', 'mode_cap'
        elif choice and choice['scope']['side'] in (None, s):      # 限定了阵营的只管那一方
            now, why = 'plan_only', 'user_plan_only'
        elif default == 'execute':
            now, why = 'execute', 'default'
        elif entry.standing_execute(play, s):      # 用户限定了阵营的长期授权不延伸到另一方
            now, why = 'execute', 'standing_kept'
        else:
            now, why = 'plan_only', 'needs_grant'
        out[s] = dict(before=before, after=now, reason=why, text=WHY[why].format(role=ROLES['roles'][role]['title']),
                      regrant=why in ('user_revoked', 'user_plan_only', 'needs_grant'))
    return out


def entry_mod():
    from roles import entry
    return entry


def mode_cap(sess):
    ws = session_modules()[0]
    return ws.MATRIX[ws.line_mode(sess)]['cap'] or 'plan_only'


# 意图解析（纯计算）-------------------------------------------------------------
def options_for(sides, cur, role):
    """目标角色已定、目标方未定时的候选 [(target, 说明)]。"""
    cfg = config(cur[0], cur[1], sides)
    if role == 'observer':
        return [((role, None), '观察者不持有任何一方')]
    if cur[0] == 'observer':
        return [((role, s), '转为{}，目标方 {}'.format(ROLES['roles'][role]['title'], s)) for s in sides]
    if role == cur[0]:
        o = other_side(sides, cur[1])
        return [((role, cur[1]), '保持现状（{}）'.format(cur[1])), ((role, o), '换边到 {}'.format(o))]
    # 对弈者 ↔ 主导者：保持用户阵营与保持受管阵营是两种选择
    keep_managed = (role, cur[1])
    keep_user = next((role, s) for s in sides if config(role, s, sides)['user_side'] == cfg['user_side'])
    return [(keep_user, '保持用户阵营 {}（受管方变为 {}）'.format(cfg['user_side'], keep_user[1])),
            (keep_managed, '保持受管阵营 {}（用户方变为 {}）'.format(cur[1], config(role, cur[1], sides)['user_side']))]


def interpret(sides, cur, request):
    """把请求解析成目标。返回 dict(status, kind, target, question, options, problems)。

    status：resolved（目标已定）、clarify（不明，options 给出候选及各自的请求补丁）、rejected（请求本身不成立）。
    cur 是当前 (role, side)。不读写文件。"""
    sides = list(sides)
    req = dict(request or {})
    kind = req.get('kind') or 'switch'
    role, side = req.get('target_role'), req.get('target_side')
    out = dict(status='resolved', kind=kind, target=None, question=None, options=[], problems=[])

    def reject(code, text):
        out.update(status='rejected', problems=[dict(code=code, text=text)])
        return out

    if kind not in KINDS:
        return reject('bad_kind', '意图取 ' + '、'.join(KINDS))
    if side is not None and side not in sides:
        return reject('bad_side', '目标方须取自本局阵营：' + '、'.join(sides))
    if req.get('revoke_execute') not in (None, True, False):
        return reject('bad_revoke', 'revoke_execute 取 True 或 False')
    if req.get('revoke_execute') and kind in TEMPORARY:
        return reject('bad_revoke', '取消执行权只随长期切换生效；暂停、临时接管与交回不改长期执行权')
    cfg = config(cur[0], cur[1], sides)
    if kind in TEMPORARY:
        if role not in (None, cur[0]):
            return reject('bad_kind', '暂停、临时接管与交回不换角色；换角色请用 switch')
        if side is None:
            if len(cfg['managed']) == 1:
                side = cfg['managed'][0]
            else:
                out.update(status='clarify', question='要{}哪一方的席位？'.format(
                    dict(pause='暂停', takeover='临时接管', handback='交回')[kind]),
                    options=[dict(request=dict(target_side=s), text=s) for s in cfg['managed']])
                return out
        if side not in cfg['managed']:
            return reject('not_managed', '{} 不是本机代管的席位（受管：{}）'.format(side, '、'.join(cfg['managed'])))
        out['target'] = (cur[0], side)
        return out
    if kind == 'swap_side':
        if cur[0] == 'observer':
            return reject('bad_kind', '观察者不持有任何一方，没有可换的边；转为棋手请用 switch 并指明目标方')
        if role not in (None, cur[0]):
            return reject('bad_kind', '换边不换角色；同时换角色请用 switch')
        o = other_side(sides, cur[1])
        if side not in (None, o):
            return reject('bad_side', '换边的目标方只能是 ' + o)
        out['target'] = (cur[0], o)
        return out
    # 长期切换
    if role is None:
        out.update(status='clarify', question='要换成哪种角色、哪一方？',
                   options=[dict(request=dict(target_role=t[0], target_side=t[1]), text=label(t[0], t[1], sides))
                            for t in [('opponent', s) for s in sides] + [('director', s) for s in sides]
                            + [('observer', None)] if t != tuple(cur)])
        return out
    if role not in ROLE_NAMES:
        return reject('bad_role', '角色取 ' + '、'.join(ROLE_NAMES))
    if role == 'observer':
        if side is not None:
            return reject('bad_side', '切到观察者后 side 必须为 null')
        out['target'] = (role, None)
        if cur[0] == 'observer':
            out['kind'] = 'current'
        return out
    if side is None:
        keep = req.get('keep')
        if keep is not None and keep not in KEEP:
            return reject('bad_keep', 'keep 取 user（保持用户阵营）或 managed（保持受管阵营）')
        if keep is not None and cur[0] not in ('observer', role):
            if keep == 'managed':
                side = cur[1]
            else:
                side = next(s for s in sides if config(role, s, sides)['user_side'] == cfg['user_side'])
        else:
            opts = options_for(sides, cur, role)
            out.update(status='clarify', question='没有指明目标方：{}'.format(
                '观察者转单方须明确目标方' if cur[0] == 'observer' else '请选择'),
                options=[dict(request=dict(target_role=t[0], target_side=t[1]), text=text,
                              route=plan(sides, cur, t)['route']) for t, text in opts])
            return out
    out['target'] = (role, side)
    if role == cur[0] and side == cur[1]:
        out['kind'] = 'current'
    elif role == cur[0]:
        out['kind'] = 'swap_side'
    return out


# 实况（只读）------------------------------------------------------------------
def session_modules():
    import workspace as ws
    import control
    import overview
    return ws, control, overview


def missing_item(code, text, **more):
    return dict(code=code, text=text, **more)


def facts(project, play, sides):
    """当前对局的只读实况：verify、共同盘面、各席在途与待决。返回 (facts, missing)。"""
    from roles import common_board
    project = Path(project).resolve()
    ws, control, overview = session_modules()
    missing, out = [], dict(seats={}, board=None, work=[])
    try:
        v = state.verify(project)
        out['seats'] = v['seats']
        out['permission'] = v['permission']
    except RoleError as e:
        missing.append(missing_item(e.code or 'verify', '实况核对未通过：' + str(e), problems=e.problems))
        v = None
    try:
        sv = common_board.survey(project)       # 只读：首次进入时也不建索引（索引由 current_point 建）
        out['board'] = dict(status=sv['status'], point=sv.get('point'), problems=sv['problems'],
                            sync=[x.get('reason') for x in sv['sync']], first=sv['first'])
        if sv['status'] == 'blocked':
            missing.append(missing_item('board_blocked', '共同盘面不可用：' + '；'.join(
                p['text'] for p in sv['problems'])))
        elif sv['status'] == 'sync':
            missing.append(missing_item('board_sync', '有已确认但未同步的结果，须先补同步：' + '；'.join(
                out['board']['sync'])))
        out['board']['pending'] = sv.get('pending')
    except (RoleError, Exception) as e:  # 盘面读不了：列为缺项，不猜
        missing.append(missing_item('board_unreadable', '共同盘面无法读取：' + str(e)))
    try:
        sess = ws.load(project)
    except Exception as e:
        missing.append(missing_item('invalid_session', '会话无法读取：' + str(e)))
        return out, missing
    out['session_revision'] = sess.get('revision')
    for s in sides:
        if ((sess.get('seats') or {}).get(s) or {}).get('control') != 'harness':
            continue
        try:
            st = overview.seat_status(project, sess, s)
        except Exception as e:
            missing.append(missing_item('seat_unreadable', '{} 的席位状态读不了：{}'.format(s, e)))
            continue
        if not st.get('assembled'):
            continue
        ins = st.get('instruction') or {}
        if ins.get('kind') in ('EXECUTE', 'ADVANCE', 'RECOVER'):
            out['work'].append(dict(side=s, kind='inflight', instruction=ins,
                                    text='{} 有在途的 {}（{}）：冻结时须核清回执，已确认的先入账，未知结果停在恢复态'.format(
                                        s, ins['kind'], ins.get('id'))))
        f = (v or {}).get('seats', {}).get(s) or {}
        if f.get('pending'):
            actor = ((out.get('board') or {}).get('pending') or {}).get(s)
            out['work'].append(dict(side=s, kind='pending', actor=actor,
                                    text='{} 有待决事项{}：迁移时保留原问题语义，重发到正确会话'.format(
                                        s, '（待决方 {}）'.format(actor) if actor else '')))
        cs = st.get('control_state') or {}
        if cs.get('holder') == 'player':
            out['work'].append(dict(side=s, kind='taken_over', scope=cs.get('scope'),
                                    text='{} 正由玩家临时接管（范围 {}）'.format(s, cs.get('scope'))))
        if cs.get('queued'):
            out['work'].append(dict(side=s, kind='queued', count=cs['queued'],
                                    text='{} 有 {} 条排队的玩家指令'.format(s, cs['queued'])))
        if cs.get('state') == 'paused':
            out['work'].append(dict(side=s, kind='paused', text='{} 已暂停'.format(s)))
        out.setdefault('control', {})[s] = dict(state=cs.get('state'), holder=cs.get('holder'),
                                                scope=cs.get('scope'))
    return out, missing


def latest_save(project, point):
    """共同盘面当前点对应的存档路径与是否在盘；索引尚未建立时取会话绑定的起点存档。"""
    from roles import common_board
    project = Path(project).resolve()
    idx = common_board.read_index(project)
    save = None
    if idx is None:
        sess = session_modules()[0].load(project)
        sp = common_board.start_point(project, sess)
        save = sp and sp.get('path')
        events = []
    else:
        events = idx['events']
        hit = next((e for e in events if e['event_seq'] == (point or {}).get('event_seq')), None)
        save = hit and hit.get('save')
    if save:
        f = Path(save)
        if not f.is_absolute():
            f = project / f
        return str(f), f.is_file(), events
    return None, False, events


def exposure_of(project, play, sides, after):
    """玩家曾阅范围：以全知读过哪一方的哪些资料（ visibility.exposure），以及曾经持有过的阵营。
    after_user_side 以外、玩家了解其非公开资料的阵营列入 known_other。"""
    from roles import visibility
    try:
        reads = visibility.exposure(project)
    except Exception as e:
        reads, err = [], '曾阅记录读不了：{}'.format(e)
    else:
        err = None
    held = []
    for h in list(play.get('history') or []) + [dict(role=play.get('role'), side=play.get('side'))]:
        r, s = h.get('role'), h.get('side')
        if r in ('opponent', 'director') and s in sides:
            u = config(r, s, sides)['user_side']
            if u not in held:
                held.append(u)
    mine = (after or {}).get('user_side')
    known = {}
    for x in reads:
        for s in x.get('sides') or []:
            if s != mine:
                known.setdefault(s, []).append(dict(source='omniscient', generation=x.get('generation'),
                                                    grant_id=x.get('grant_id'), kinds=x.get('kinds')))
    for s in held:
        if s != mine:
            known.setdefault(s, []).append(dict(source='held', text='玩家曾持有 {}'.format(s)))
    return dict(reads=reads, held=held, known_other=known, error=err,
                note='换边不默认另开对局；玩家曾阅信息随迁移记录在案' if known else None)


# 预览 ----------------------------------------------------------------------
def preview(project, request):
    """解析意图并预览一次切换。只读，不写 play.json / session.json，不冻结、不建会话。

    request：transition_id、expected_revision、target_role、target_side、reason（CONTRACT 第 3 节），
    可另带 kind（switch / swap_side / pause / takeover / handback，默认 switch）、
    keep（user / managed：对弈者 ↔ 主导者未给目标方时选“保持用户阵营”或“保持受管阵营”）、
    scope（临时接管的范围）、revoke_execute（True：用户指定取消执行权，长期执行权不保留，切换后各席 plan_only）。

    返回 status：preview（目标已定）、current（与当前相同，只返回现状）、clarify（意图不明，question 与
    options 给出候选，每项的 request 是要补进请求的字段）、rejected（请求不成立，见 problems）。
    preview 时另有 before / after、seats、user、sessions、permissions、actions、work（未完成事项）、
    missing（前置缺项）、exposure（玩家曾阅）、epoch / epoch_after；ready 表示可以 begin。
    permissions 逐席给出切换前后的实权 before / after 与原因 reason / text（seat_permissions）。"""
    project = Path(project).resolve()
    request = dict(request or {})
    play = state.read_state(project)
    try:
        pack = Package.open(project, (play.get('startup') or {}).get('seal'))
    except StartupError as e:
        raise RoleError('启动交接包已变化，不能预览切换：' + str(e), 'startup')
    sides = list(pack.sides())
    cur = (play.get('role'), play.get('side'))
    base = dict(game_id=project.name, sides=sides, revision=play.get('revision'), epoch=play.get('epoch'),
                transition_id=request.get('transition_id'), reason=request.get('reason'),
                current=config(cur[0], cur[1], sides), current_label=label(cur[0], cur[1], sides), ready=False)
    if sorted(play.get('sides') or []) != sorted(sides):
        return dict(base, status='rejected', problems=[dict(code='seat_mismatch', text='play.json 的阵营与启动交接包不符')])
    it = interpret(sides, cur, request)
    if it['status'] == 'rejected':
        return dict(base, status='rejected', kind=it['kind'], problems=it['problems'])
    if it['status'] == 'clarify':
        return dict(base, status='clarify', kind=it['kind'], question=it['question'], options=it['options'])
    kind, target = it['kind'], it['target']
    if kind == 'current':
        return dict(base, status='current', kind='current', text='目标与当前角色、阵营相同，不迁移' + (
            '；取消执行权不能靠同态切换，请直接改授权' if request.get('revoke_execute') else ''),
                    epoch_after=play.get('epoch'))
    f, missing = facts(project, play, sides)
    rev = request.get('expected_revision')
    if rev is None:
        missing.append(missing_item('expected_revision', '请求须带读到的 play revision（现为 {}）'.format(play.get('revision'))))
    elif rev != play.get('revision'):
        missing.append(missing_item('stale_revision', '请求基于 revision {}，现为 {}：须重新预览'.format(
            rev, play.get('revision'))))
    if not (isinstance(request.get('transition_id'), str) and request['transition_id'].strip()):
        missing.append(missing_item('transition_id', '请求须带切换 ID（非空字符串）'))
    out = dict(base, status='preview', kind=kind, target=dict(role=target[0], side=target[1]), work=f['work'],
               board=f['board'], missing=missing)
    if kind in TEMPORARY:
        side = target[1]
        ctl = (f.get('control') or {}).get(side) or {}
        holder = ctl.get('holder')
        if kind == 'takeover' and holder == 'player':
            missing.append(missing_item('already', '{} 已由玩家接管（范围 {}）：先交回再重新接管'.format(side, ctl.get('scope'))))
        if kind == 'handback' and holder != 'player':
            missing.append(missing_item('not_held', '{} 当前没有被玩家接管，无从交回'.format(side)))
        if kind == 'pause' and ctl.get('state') == 'paused':
            missing.append(missing_item('already', '{} 已经暂停'.format(side)))
        after = dict(takeover=dict(holder='player', scope=request.get('scope') or 'all'),
                     handback=dict(holder='model', scope=None), pause=dict(state='paused', holder=holder))[kind]
        out.update(route=label(cur[0], cur[1], sides), seat=side, control=dict(before=ctl, after=after),
                   epoch_after=play.get('epoch'), before=base['current'], after=base['current'],
                   text='沿用 session.control 的 {} 语义：角色、阵营与代次不变，只改 {} 的实时控制'.format(kind, side))
        out['ready'] = not missing
        return out
    p = plan(sides, cur, target)
    seats = f['seats']
    try:
        cap = mode_cap(session_modules()[0].load(project))
    except Exception:              # noqa: BLE001  会话读不了已由 facts 列为缺项
        cap = 'plan_only'
    now = dict(play, plan_only_choice=entry_mod().plan_only_choice(project))      # 并上用户经 session 的改动（登记在换席位前补写）
    perms = seat_permissions(now, sides, p, {s: (seats.get(s) or {}).get('permission') for s in sides},
                             bool(request.get('revoke_execute')), cap)
    point = (f['board'] or {}).get('point')
    added = []
    for s in p['seats']['added']:
        item = dict(side=s)
        try:
            pack.for_seat(s)
            item['package'] = True
        except Exception as e:
            item['package'] = False
            missing.append(missing_item('seat_package', '{} 的启动交接资料取不到：{}'.format(s, e), side=s))
        if point:
            try:
                save, there, events = latest_save(project, point)
            except Exception as e:
                save, there, events = None, False, []
                missing.append(missing_item('latest_save', '{} 的最新可信存档查不到：{}'.format(s, e), side=s))
            else:
                if not there:
                    missing.append(missing_item('latest_save', '新增受管方 {} 须取得当前核实点（事件 {}）的可信存档：{}'.format(
                        s, point.get('event_seq'), '登记的存档不在盘：' + save if save else '该点没有登记存档'), side=s))
            item.update(point=point, save=save,
                        history=len([e for e in events if e.get('visible_to') in ('public', s)]))
        added.append(item)
    view_before = dict(p['before']['view'])
    if cur[0] == 'observer':
        try:
            from roles import visibility
            view_before['report'] = visibility.read_view(project)['mode']
        except Exception:
            view_before['report'] = None
    out.update(route=p['route'], before=p['before'], after=p['after'], seats=p['seats'], user=p['user'],
               sessions=p['sessions'], actions=p['actions'], permissions=perms, added=added,
               exited=p['exited_note'], view=dict(before=view_before, after=p['after']['view']),
               exposure=exposure_of(project, play, sides, p['after']),
               epoch_after=(play.get('epoch') or 0) + 1)
    out['ready'] = not missing
    return out


def resolve(project, request):
    """begin 前的闸门（供 调用）：预览可以开始时返回预览，否则拒绝并说明。不写任何文件。"""
    pv = preview(project, request)
    if pv['status'] == 'clarify':
        raise RoleError('意图不明，先澄清：' + pv['question'], 'needs_clarification',
                        [o['text'] for o in pv['options']])
    if pv['status'] == 'rejected':
        raise RoleError('请求不成立：' + '；'.join(x['text'] for x in pv['problems']), pv['problems'][0]['code'],
                        [x['text'] for x in pv['problems']])
    if pv['status'] == 'current':
        raise RoleError(pv['text'], 'nothing_to_do')
    if not pv['ready']:
        raise RoleError('切换的前置条件不全：' + '；'.join(x['text'] for x in pv['missing']), pv['missing'][0]['code'],
                        [x['text'] for x in pv['missing']])
    return pv



# begin 只做到 reconciled：冻结提交、暂停代管席位的自动运行、核清在途、保存续接资料。此前不写 play.json、
# session.json，也不建会话，所以放弃（abort）只需解冻、解除自己加的暂停。staged / active 由后续子任务
# 在 NEXT_STEPS 里登记：NEXT_STEPS[当前阶段] = fn(project, rec, inject)，fn 用 migration.advance / block 落盘。
from roles import migration                  # noqa: E402

INTENT = ('kind', 'target_role', 'target_side', 'keep', 'scope')
REQUEST_KEYS = ('transition_id', 'expected_revision', 'target_role', 'target_side', 'reason', 'kind', 'keep',
                'scope', 'snapshot', 'clean_session_requested', 'revoke_execute')
INJECT = ('caller', 'recover_fn', 'verify', 'exited', 'guard', 'token', 'until', 'host', 'deliver')
UNTIL = ('reconciled', 'staged', 'active')    # reconciled：只做到可放弃的边界（两段式确认用）
PAUSE_TAG = 'transition:'
NEXT_STEPS = {}
RESUME_HOW = ('核清后调用 resume(project, transition_id)；提交账里的不明回执须带有 recover 权限的分方会话 caller 与'
              '原执行入口的 recover_fn（在途的另带 exited=True）')


def complete():
    """begin 能否一路走到 active（reconciled → staged、staged → active 两步都已在 NEXT_STEPS 登记）。
    只到 reconciled，此时为 False； 的 switch 可据此决定是否转交 begin。"""
    return all(s in NEXT_STEPS for s in ('reconciled', 'staged'))


def commit_mod():
    from roles import commit
    return commit


def runtime_mod():
    session_modules()[1].loop()
    import runtime
    return runtime


def pause_tag(transition_id):
    return PAUSE_TAG + transition_id


def harness_seats(project, sides):
    """本机代管且已装配的席位 [(side, layout)]，以及 session.json 现值。"""
    ws = session_modules()[0]
    sess = ws.load(project)
    out = []
    for s in sides:
        if ((sess.get('seats') or {}).get(s) or {}).get('control') != 'harness':
            continue
        p = ws.layout(project, sess, s, 'main')
        if p['run'].is_file():
            out.append((s, p))
    return sess, out


def item(code, text, blocking, **more):
    return dict(code=code, text=text, blocking=blocking, **more)


def view(rec, duplicate=False):
    """对外返回的摘要。不含各席的计划、待决原文等分方资料（全文在迁移记录里，只由宿主按方转交）。"""
    final = rec['status'] in migration.FINAL
    status = dict(blocked='blocked', aborted='aborted', done='active', failed='failed').get(rec['status'], rec['stage'])
    if final:
        nxt = None
    elif rec.get('blocked'):
        nxt = rec['blocked']['step']
    else:
        i = migration.STAGES.index(rec['stage'])
        nxt = migration.STAGES[i + 1] if i + 1 < len(migration.STAGES) else None
    saved = rec.get('saved') or {}
    rc = rec.get('reconcile') or {}
    waiting = None
    rb = rec.get('rebuild') or {}
    if rec['stage'] == 'staged' and not rebuilt(rec) and not rec.get('blocked') and not final:
        waiting = ('会话重建须宿主：resume(project, transition_id, host=SessionHost 实现[, deliver=…])；'
                   '调用方自报 clean_session 不算隔离证明')
    elif nxt in ('staged', 'active') and not rec.get('blocked') and not final:
        if rec['stage'] not in NEXT_STEPS:
            waiting = '{} 阶段尚未接入'.format(nxt)
        elif rec['stage'] == 'reconciled' and not complete():
            waiting = ('staged 已接入，active 尚未接入：staged 之后不能放弃，'
                       '须显式 resume(project, transition_id, until="staged") 才越过')
        elif rec['stage'] == 'reconciled':
            waiting = ('reconciled 是最后可放弃的边界（abort 可完全复原）：确认后 resume(project, transition_id, '
                       'host=SessionHost 实现[, deliver=…]) 一路走到 active')
        elif rec['stage'] == 'staged':
            waiting = '会话已重建，待激活：resume(project, transition_id, host=…) 解冻、解除暂停、复核后生效'
    st = rec.get('staging') or {}
    act = rec.get('activation') or {}
    return dict(status=status, transition_id=rec['transition_id'], stage=rec['stage'], kind=rec['kind'],
                route=rec.get('route'), target=rec.get('target'), duplicate=duplicate, blocked=rec.get('blocked'),
                next=nxt, waiting_on=waiting,
                staging={k: st.get(k) for k in ('controls', 'kept', 'added', 'exited', 'sealed_sides', 'published',
                                                'permissions', 'epoch', 'verified', 'redeliver', 'voided')} if st else None,
                rebuild=dict(done=rb.get('done'), sessions={k: v.get('session_id') for k, v in
                                                            (rb.get('sessions') or {}).items()},
                             revoked=len((rb.get('revoked') or {}).get('cancelled') or []),
                             unknown=list((rb.get('revoked') or {}).get('unknown') or []),
                             redeliver=[{k: x.get(k) for k in ('id', 'side', 'actor', 'deliver_to', 'status')}
                                        for x in rb.get('redeliver') or []],
                             briefs=sorted(rb.get('briefs') or {}),
                             reports=rb.get('reports')) if rb else None,
                work=[{k: v for k, v in x.items() if k in ('code', 'side', 'id', 'commit_id', 'blocking', 'text')}
                      for x in rc.get('items') or []],
                entered=rc.get('entered') or [], returned=rc.get('returned') or [],
                pending=[{k: x.get(k) for k in ('side', 'actor', 'deliver_to')} for x in saved.get('pending') or []],
                paused=[{k: x.get(k) for k in ('side', 'ours')} for x in rec.get('paused') or []],
                frozen=bool(rec.get('freeze')) and rec['status'] in migration.OPEN,
                point=(rec.get('freeze') or {}).get('point') if not saved else (saved.get('read_points') or {}).get('board'),
                epoch=rec['before']['epoch'], epoch_after=rec.get('epoch_after'), revision=rec.get('revision'),
                control=rec.get('control_result'),
                activation={k: act.get(k) for k in ('thawed', 'released', 'kept_paused', 'versions', 'checked', 'done',
                                                     'followups')} if act else None)


def same_intent(rec, request):
    """同一 transition_id 的重复请求是否还是同一个目标（按当时的配置重新解析后比对）。"""
    b = rec['before']
    it = interpret(rec['sides'], (b['role'], b['side']), request)
    if it['status'] != 'resolved':
        return False
    if 'revoke_execute' in request and \
            bool(request['revoke_execute']) != bool((rec.get('request') or {}).get('revoke_execute')):
        return False            # 重试时不带这一项 = 照原记录；带了而不同就不是同一个请求
    kind = it['kind'] if it['kind'] != 'current' else 'switch'
    want = rec.get('target') or {}
    return (kind == rec['kind'] or {kind, rec['kind']} == {'switch', 'swap_side'}) and \
        it['target'] == (want.get('role'), want.get('side'))


def drifted(project, rec):
    """角色、阵营、代次与开始时不符的字段（staged 之前，本迁移自己不改这三项）。"""
    play = state.read_state(project)
    if published(play, rec['transition_id']):     # staged 中途：本迁移自己已发布了角色，按目标核对
        want = dict(role=(rec.get('target') or {}).get('role'), side=(rec.get('target') or {}).get('side'),
                    epoch=(rec['before'].get('epoch') or 0) + 1)
        return [k for k in ('role', 'side', 'epoch') if play.get(k) != want[k]]
    return [k for k in ('role', 'side', 'epoch') if play.get(k) != rec['before'].get(k)]


def published(play, transition_id):
    """play.json 里是否已有本迁移经 entry.publish_role 发布的角色变更。"""
    return any(isinstance(e, dict) and e.get('id') == 'role-change-' + transition_id for e in play.get('events') or [])


def begin(project, request, caller=None, recover_fn=None, verify=None, exited=False, guard=None, token=None,
          until=None, host=None, deliver=None):
    """开始一次切换（CONTRACT：begin(project, request)；其余参数为宿主注入，可省）。

    request：同 preview（transition_id、expected_revision、target_role、target_side、reason，另可带 kind、keep、
    scope、revoke_execute；临时交回可带 snapshot）。先经 resolve 闸门（意图不明、版本过期、前置缺项都拒绝，不写盘）。
    同一 transition_id 已有记录时不再走闸门：目标相同就按记录续做（等同 resume，duplicate=True），目标不同拒绝
    （id_conflict）；别的切换尚未了结时拒绝（transition_busy）。

    caller / recover_fn / verify / exited / guard：转给  commit.freeze 用来核清提交账里未了结的提交
    （caller 须是有 recover 权限的分方会话，协调者没有）。不给时只列出、停在 blocked，之后 resume 时再给。
    token：临时接管 / 交回要的玩家口令（不入记录）。
    until：做到哪个阶段为止。不给（或 'active'）= 完整迁移，一路走到 active；'reconciled' = 只做到最后可放弃的
    边界（两段式确认：之后 resume 续做或 abort 复原）；'staged' = 做到席位迁移与（给了 host 时）会话重建，不激活。
    host：宿主会话适配器（roles.workers.SessionHost 实现），staged 之后重建干净会话用；deliver：
    把待决交给用户或对方的宿主通道 deliver(消息) → {status: 'delivered', id}。都不入记录。
    闸门：要越过 reconciled（until 不是 reconciled，也不是“until='staged' 且不给 host”）时，缺 host、宿主没有
    隔离能力、或有待决须交给用户 / 对方而缺 deliver，都在登记记录、冻结之前就拒绝（no_host / no_isolation /
    no_deliver，problems 列出缺项），原状态一个字节不变。

    长期切换（switch / swap_side）：requested → frozen → reconciled，之后按 NEXT_STEPS 续接；
    临时命令（pause / takeover / handback）：沿用 session.control 原语义直接执行，记录直接到 active。
    返回 view(记录)：status（requested / frozen / reconciled / blocked / active / aborted / failed）、stage、next、
    blocked（step、code、text、items、how）、work（在途与未完成事项）、entered（本次核清入账的提交）、
    pending（待决及应重发到的会话）、paused、point 等。"""
    project = Path(project).resolve()
    req = dict(request or {})
    inject = dict(caller=caller, recover_fn=recover_fn, verify=verify, exited=exited, guard=guard, token=token,
                  until=until, host=host, deliver=deliver)
    tid = req.get('transition_id')
    if not (isinstance(tid, str) and tid.strip()):
        raise RoleError('请求须带切换 ID（非空字符串）', 'transition_id')
    if until is not None and until not in UNTIL:
        raise RoleError('until 取 ' + '、'.join(UNTIL), 'bad_until')
    old = migration.read(project, tid)
    if old is not None:
        if not same_intent(old, req):
            raise RoleError('切换 {} 已登记为 {}，同一 ID 不能改目标'.format(tid, old.get('route')), 'id_conflict',
                            [old.get('route')])
        if old['status'] == 'failed' and old.get('temporary'):
            migration.reopen(project, tid, '同一 ID 重试')
            return temporary(project, migration.read(project, tid), token, duplicate=True)
        return dict(run(project, tid, inject), duplicate=True)
    other = migration.open_record(project)
    if other is not None:
        raise RoleError('切换 {} 尚未了结（{} / {}）：先 resume 续完或 abort 放弃'.format(
            other['transition_id'], other['stage'], other['status']), 'transition_busy', [other['transition_id']])
    fz = commit_mod().frozen(project)
    if fz and fz.get('transition_id') != tid:
        raise RoleError('提交账已由迁移 {} 冻结'.format(fz['transition_id']), 'frozen_by_other', [fz['transition_id']])
    pv = resolve(project, req)
    if pv['kind'] not in TEMPORARY:

        lack = lacking(project, dict(kind=pv['kind'], sides=pv['sides'], after=pv['after']), inject)
        if lack:
            raise RoleError('切换 {} 须先补齐注入（未冻结、未改任何文件）：{}'.format(
                pv.get('route'), '；'.join(x['text'] for x in lack)), lack[0]['code'],
                [i for x in lack for i in x['items']])
    play = state.read_state(project)
    rec = dict(transition_id=tid, game_id=project.name, kind=pv['kind'], route=pv.get('route'), reason=req.get('reason'),
               request={k: req[k] for k in REQUEST_KEYS if k in req}, target=pv['target'], sides=pv['sides'],
               temporary=pv['kind'] in TEMPORARY,
               before=dict(role=play.get('role'), side=play.get('side'), epoch=play.get('epoch'),
                           revision=play.get('revision'), permission=play.get('permission'),
                           sessions=play.get('sessions'), config=pv['before'], session_revision=None),
               after=pv['after'], epoch_after=pv.get('epoch_after'),
               plan={k: pv.get(k) for k in ('seats', 'user', 'sessions', 'permissions', 'actions', 'added', 'exited',
                                            'view')},
               exposure=pv.get('exposure'), work=pv.get('work'), seat=pv.get('seat'), control=pv.get('control'),
               freeze=None, paused=[], reconcile=None, saved=None)
    try:
        rec['before']['session_revision'] = session_modules()[0].load(project).get('revision')
    except Exception:       # noqa: BLE001  预览已核过会话可读；这里只是补记版本
        pass
    rec, fresh_one = migration.create(project, rec)
    if not fresh_one and not same_intent(rec, req):        # 并发的同 ID 请求抢先登记了另一个目标
        raise RoleError('切换 {} 已登记为 {}'.format(tid, rec.get('route')), 'id_conflict', [rec.get('route')])
    if rec.get('temporary'):
        return temporary(project, rec, token, duplicate=not fresh_one)
    return dict(run(project, tid, inject), duplicate=not fresh_one)


def resume(project, transition_id, caller=None, recover_fn=None, verify=None, exited=False, guard=None, token=None,
           until=None, host=None, deliver=None):
    """从迁移记录的阶段续做（中途失败、进程重启或 blocked 核清之后）。注入参数同 begin（含 until、host、deliver）。
    staged 做到一半（已开始改席位）时，不给 until 也续完 staged：席位改到一半不能停着。
    已了结的记录原样返回。返回 view(记录)。"""
    project = Path(project).resolve()
    rec = migration.read(project, transition_id)
    if rec is None:
        raise RoleError('没有切换 {} 的迁移记录：先 begin'.format(transition_id), 'no_transition')
    if rec.get('temporary'):
        if rec['status'] == 'open':
            return temporary(project, rec, token, duplicate=True)
        return view(rec, duplicate=True)
    return run(project, transition_id, dict(caller=caller, recover_fn=recover_fn, verify=verify, exited=exited,
                                            guard=guard, token=token, until=until, host=host, deliver=deliver))


def status(project, transition_id=None):
    """只读：给定切换的摘要；不给时返回尚未了结的那一份（没有则 None）。/  可据此知道迁移中。"""
    rec = migration.read(project, transition_id) if transition_id else migration.open_record(project)
    return None if rec is None else view(rec)


def run(project, tid, inject):
    """按记录的阶段逐步推进，直到 blocked、了结、到达 until 或没有下一步的实现。
    reconciled 之后不能放弃：越过它之前先核注入（lacking），缺 host / deliver 时停在 reconciled、不写盘，
    返回里 needs 列出缺项（显式 until='staged' 且不给 host 时照旧只做到 staged）。"""
    until = inject.get('until')
    lack = []
    for _ in range(len(migration.STAGES) + 3):
        rec = migration.read(project, tid)
        if rec['status'] in migration.FINAL:
            break
        stage = rec['stage']
        if stage == until and not (stage == 'staged' and not rebuilt(rec) and inject.get('host') is not None):
            break           # 到达调用方要求的阶段（until='staged' 且给了宿主时先做完 staged 内的会话重建）
        if stage == 'reconciled' and not rec.get('staging'):
            lack = lacking(project, rec, inject)
            if lack:
                break
        if not migration.stage_at_least(rec, 'staged'):
            bad = drifted(project, rec)
            if bad:
                migration.block(project, tid, (rec.get('blocked') or {}).get('step') or stage, 'state_changed',
                                '开始切换后角色状态被别处改动（{}）：不能按原计划续做，须核对后放弃重来'.format('、'.join(bad)),
                                how='abort 后重新预览')
                break
        if stage == 'requested':
            if not enter_freeze(project, rec, inject):
                break
        elif stage == 'frozen':
            if not reconcile(project, rec, inject):
                break
        else:
            if stage == 'staged' and not rebuilt(rec):

                # 否则它是 active 的前置，没给宿主就明确阻塞（no_host）
                if inject.get('host') is None and (until == 'staged' or 'staged' not in NEXT_STEPS):
                    break
                if not rebuild_sessions(project, rec, inject):
                    break
                continue
            fn = NEXT_STEPS.get(stage)
            if fn is None:
                break
            if stage == 'reconciled' and not rec.get('staging') and not complete() and until not in UNTIL:
                break           # staged 起不能放弃：active 未接入时只在调用方明确要求时越过
            before = (rec['stage'], rec['status'], rec.get('revision'))
            fn(project, rec, inject)
            after = migration.read(project, tid)
            if (after['stage'], after['status'], after.get('revision')) == before or after['status'] == 'blocked':
                break
    out = view(migration.read(project, tid))
    need_seat = (migration.read(project, tid).get('reconcile') or {}).get('needs')
    if need_seat and out['status'] == 'blocked':
        out['needs'] = need_seat
    if lack:
        out.update(needs=lack, waiting_on='越过 reconciled 之后不能放弃，先补齐注入：' + '；'.join(x['text'] for x in lack))
    return out


def pending_routes(project, sides, after):
    """各代管席位上待决的应答方及应重发到的会话（只读，同 state.verify 的读法）。[(side, actor, deliver_to)]"""
    ws, control, overview = session_modules()
    out = []
    for s, p in harness_seats(project, sides)[1]:
        with control.Seat(project, s, 'main') as seat:
            pend = (seat.open().s or {}).get('pending')
        if pend:
            actor = pend.get('actor') if isinstance(pend, dict) else None
            out.append((s, actor, deliver_to(after, actor, sides)))
    return out


def lacking(project, rec, inject, routes=None):
    """越过 reconciled 走完整迁移所必需、调用方却没给的注入（闸门）。[] 表示齐全。
    rec 可以是迁移记录，也可以是 begin 闸门里的预览（取 after、sides、kind）；
    until='reconciled' 不越过，until='staged' 且不给 host 是显式只做到 staged，这两种不要求注入。
    要求：host（宿主会话适配器，且声明了隔离能力）；有待决须交给用户 / 对方时另要 deliver。"""
    until = inject.get('until')
    host = inject.get('host')
    if (rec.get('kind') in TEMPORARY) or until == 'reconciled' or (until == 'staged' and host is None):
        return []
    out = []
    if host is None:
        out.append(dict(code='no_host', text='没有宿主会话适配器 host：迁移须经宿主撤销旧会话、取得可核验的新会话，'
                                             '调用方自报的 clean_session 不算隔离证明', items=list(NO_HOST_ITEMS)))
    else:
        from roles import workers
        if workers.Workers(project, host).isolation() is None:
            out.append(dict(code='no_isolation', text='宿主没有声明会话隔离能力（capabilities().isolation 取 {}）'.format(
                '、'.join(workers.ISOLATION)), items=['宿主隔离能力']))
    if routes is None:
        saved = rec.get('saved')
        if saved is not None:
            routes = [(x.get('side'), x.get('actor'), x.get('deliver_to')) for x in saved.get('pending') or []]
        else:
            routes = pending_routes(project, rec['sides'], rec['after'])
    outside = [(s, to) for s, a, to in routes if to == 'user' or (to or '').startswith('external:')]
    if outside and not callable(inject.get('deliver')):
        out.append(dict(code='no_deliver', text='待决须交给 {}：没有宿主转交通道 deliver'.format(
            '、'.join('{}（{} 席位上的）'.format(to, s) for s, to in outside)),
            items=['把待决交给用户 / 对方的宿主通道 deliver(消息) → {status: delivered, id}']))
    return out


# requested → frozen ---------------------------------------------------------
def freeze_brief(fz):
    return {k: fz.get(k) for k in ('at', 'epoch', 'duplicate', 'point', 'save', 'board', 'sync', 'reconciled')}


def pause_seats(project, rec):
    """暂停各代管席位的自动运行（Runtime 暂停文件：正在办的这条指令办完即停，不再发新指令）。
    已有别人加的暂停照留（ours=False，放弃时也不解）。幂等：本迁移加的暂停按标记认出。"""
    rt = runtime_mod()
    tag = pause_tag(rec['transition_id'])
    out = []
    for s, p in harness_seats(project, rec['sides'])[1]:
        book = rt.Book(p['run'])
        cur = book.paused()
        if cur and not str(cur.get('reason') or '').startswith(tag):
            ours = False
        else:
            if not cur:
                book.pause('{} 迁移 {} 冻结中：不发新指令'.format(tag, rec.get('route')))
            ours = True
        out.append(dict(side=s, ours=ours, reason=(book.paused() or {}).get('reason')))
    return out


def enter_freeze(project, rec, inject):
    """冻结提交账（不在这一步核清，避免同一次调用里对同一笔提交重复 RECOVER），暂停代管席位。"""
    tid = rec['transition_id']
    try:
        fz = commit_mod().freeze(project, tid, reason='切换 {}：{}'.format(rec.get('route'), rec.get('reason') or ''))
    except RoleError as e:
        migration.block(project, tid, 'frozen', e.code or 'freeze_failed', '冻结提交失败：' + str(e),
                        items=e.problems, how='另一迁移冻结时先了结它；然后 resume')
        return False
    paused = pause_seats(project, rec)
    migration.advance(project, tid, 'frozen', '提交已冻结，代管席位已暂停', freeze=freeze_brief(fz), paused=paused)
    return True


# frozen → reconciled ----------------------------------------------------------
def deliver_to(after, actor, sides):
    """待决应重发到的会话：用户持有（或主导）该方时交给用户；否则由本机代管该方时交给该方的新会话；
    两者都不是的一方（主导者模式下的对手）经对方转交 external:方。待决方不明时返回 None（不猜）。"""
    if actor is None or actor not in sides:
        return None
    if actor == after.get('user_side'):
        return 'user'
    if actor in (after.get('managed') or []):
        return ('seat:' if after['role'] == 'observer' else 'main:') + actor
    return 'external:' + actor


QUESTION_KEYS = ('id', 'kind', 'to', 'by', 'choice', 'question', 'options', 'subject', 'item', 'key', 'reason',
                 'level', 'focus', 'clock')


def seat_saved(project, sess, side, p, led, rec):
    """一席的续接资料与在途情况。返回 (资料, 事项)。只读。"""
    ws, control, overview = session_modules()
    rt = runtime_mod()
    with control.Seat(project, side, 'main') as seat:
        sch = seat.open()
        s = json.loads(json.dumps(sch.s, default=str))
        seq = getattr(sch, 'seq', None)
        c = control.control_state(seat)
    book = rt.Book(p['run'])
    items = []
    ins = s.get('open') or None
    if s.get('frozen'):
        items.append(item('seat_unclear', '{} 的调度库有回执不明的批次（{}）：须先经原执行入口 RECOVER 核清，不能迁移'.format(
            side, (s['frozen'] or {}).get('why')), True, side=side))
    if ins:
        k = ins.get('kind')
        if k == 'RECOVER':
            items.append(item('seat_recover', '{} 有在途的 RECOVER（{}）：等它报回再迁移'.format(side, ins.get('id')), True,
                              side=side, id=ins.get('id')))
        elif k in ('EXECUTE', 'ADVANCE'):
            hit = next((x for x in reversed(led['commits']) if (x.get('instruction') or {}).get('id') == ins.get('id')
                        and x.get('seat') == side), None)
            if hit is None:
                items.append(item('unsubmitted', '{} 已发出 {}（{}）但未进提交账：冻结后提交入口拒收，不会再产生效果；'
                                  '迁移后作废，由新席位按当前核实盘面重新派发'.format(side, k, ins.get('id')), False,
                                  side=side, id=ins.get('id')))
            elif hit['status'] in ('confirmed', 'rejected'):
                items.append(item('settled_unreported', '{} 的 {} 已在提交账了结（{}），席位尚未收到回执：迁移后按提交账结果补报，'
                                  '不重做'.format(side, ins.get('id'), hit['status']), False, side=side, id=ins.get('id'),
                                  commit_id=hit['commit_id']))
        elif k == 'MODEL':
            items.append(item('outstanding_model', '{} 有已发未回的模型调用（{}）：迁移后旧会话的迟到答复作废，按新配置重发'.format(
                side, ins.get('id')), False, side=side, id=ins.get('id')))
        elif k == 'WAIT' and not s.get('pending'):
            items.append(item('outstanding_wait', '{} 在等 {} 答复（{}，{}）：迁移后按新配置重发'.format(
                side, ins.get('to'), ins.get('id'), ins.get('choice')), False, side=side, id=ins.get('id')))
    pend = None
    if s.get('pending'):
        actor = s['pending'].get('actor')
        to = deliver_to(rec['after'], actor, rec['sides'])
        question = dict(pending=s['pending'])
        if ins and ins.get('kind') == 'WAIT':
            question['instruction'] = {k: ins[k] for k in QUESTION_KEYS if k in ins}
        old = ((rec['before'].get('sessions') or {}).get('seats') or {}).get(side)
        pend = dict(side=side, actor=actor, deliver_to=to, question=question, asked_in=old,
                    note='保留原问题语义（原文照存），迁移后重发到 {}，旧会话的答复不再受理'.format(to))
        if to is None:
            items.append(item('pending_unrouted', '{} 的待决事项找不到应答方（待决方 {}）：不猜，须先核对'.format(side, actor), True,
                              side=side))
    mem = None
    if p['memory'].is_file():
        try:
            mem = {k: v for k, v in overview.memory_head(p['memory']).items() if k in ('seq', 'snapshot', 'pending')}
        except Exception as e:      # noqa: BLE001  记忆库依赖缺失：照记原因，不猜
            mem = dict(error=str(e))
    try:
        config = ws.authority(sess, side, 'main')
    except Exception as e:          # noqa: BLE001
        config = dict(error=str(e))
    saved = dict(side=side, clock=s.get('clock'), snapshot=s.get('snapshot'), seq=seq,
                 events=len(s.get('seen_events') or []), memory=mem,
                 open={k: ins[k] for k in QUESTION_KEYS if k in ins} if ins else None,
                 plans={k: {f: v.get(f) for f in ('status', 'version')} for k, v in (s.get('plans') or {}).items()},
                 budget=s.get('budget'), totals=(book.d or {}).get('totals'),
                 authority=dict(live={k: s.get(k) for k in ('permission', 'delegated', 'defaults', 'authors', 'stop')},
                                config=config),
                 control=dict(state=c.get('state'), holder=c.get('holder'), scope=c.get('scope'),
                              queued=len(c.get('queued') or [])))
    return saved, pend, items


def reports_due(project, play):
    if play.get('role') != 'observer':
        return dict(due=[], recorded=len(play.get('reports') or []), error=None)
    try:
        from roles import reporting
        due = [{k: d.get(k) for k in ('key', 'game_turn', 'player_turn', 'node')} for d in reporting.due(project)]
        err = None
    except Exception as e:          # noqa: BLE001  报告槽位读不了：照记，不猜
        due, err = [], str(e)
    return dict(due=due, recorded=len(play.get('reports') or []), error=err)


def halt_of(project):
    try:
        from roles import termination
        r = termination.resume_point(project)
        return dict(status=r.get('status'), halt=r.get('halt'), resume_by=r.get('resume_by'))
    except Exception as e:          # noqa: BLE001
        return dict(error=str(e))


def board_state(project):
    """冻结后共同盘面：有已确认未同步的先补同步（冻结中允许），返回 (recovery_point, 事项, 补同步结果)。"""
    cm = commit_mod()
    rp = cm.recovery_point(project)
    items, synced = [], None
    if rp['status'] == 'sync':
        from roles import sync
        try:
            out = sync.sync(project)
            synced = dict(status=out.get('status'), remaining=out.get('remaining'))
        except RoleError as e:
            synced = dict(status='failed', code=e.code, why=str(e))
        rp = cm.recovery_point(project)
    if rp['status'] == 'no_board':
        from roles import common_board
        sv = common_board.survey(project)      # 尚未建立共同盘面：只读取证，不建索引
        if sv['status'] == 'ok':
            rp = dict(rp, point=sv.get('point'), status='ok', save=None, first_entry=True)
        else:
            rp = dict(rp, status=sv['status'], problems=[x['text'] for x in sv['problems']],
                      sync=[x.get('reason') for x in sv['sync']])
    if rp['status'] == 'sync':
        items.append(item('board_sync', '有已确认的结果没有同步到各方：' + '；'.join(str(x) for x in rp['sync']), True))
    elif rp['status'] == 'blocked':
        items.append(item('board_blocked', '共同盘面不可用：' + '；'.join(rp['problems']), True))
    return rp, items, synced


def return_receipts(project, rec):
    """提交账已确认、席位还开着同一条指令（没收到回执，例如 freeze 刚核清的不明回执）：把原回执经该席 Runtime 交回，
    不重做。席位已离开那条指令就不交，记 seat_moved。回执由提交账核验过，按提交账答复调度器的回执核验。
    每次续做都会走到这里，已交过的席位不再开着那条指令，不会交两次。
    返回 [{commit_id, side, instruction, state: delivered | seat_moved | refused, why}]，后两种带原因；
    seat_moved 只列本次切换核清的提交。"""
    from loop.scheduler import RECEIPT
    rt = runtime_mod()
    led = commit_mod().read_ledger(project)
    fz = led.get('freeze') or {}
    out = []
    for side, p in harness_seats(project, rec['sides'])[1]:
        with session_modules()[1].Seat(project, side, 'main') as seat:
            ins = plain(seat.open().s.get('open')) or {}
        for c in led['commits']:
            want = (c.get('instruction') or {}).get('id')
            if c.get('seat') != side or c['status'] != 'confirmed':
                continue
            row = dict(commit_id=c['commit_id'], side=side, instruction=want)
            if want != ins.get('id'):
                if c['commit_id'] in (fz.get('open') or []):
                    out.append(dict(row, state='seat_moved', why='{} 席已不在指令 {}（现为 {}），回执不交'.format(
                        side, want, ins.get('id'))))
                continue
            receipt = dict({k: v for k, v in (c.get('receipt') or {}).items() if k in RECEIPT}, id=want)
            why = None
            try:
                ledger_check = lambda p, r=receipt, n=c['commit_id']: dict(
                    {k: v for k, v in r.items() if k != 'id'}, by='roles.commit:' + n)
                run = rt.Runtime(p['run'], checks=dict(receipt=ledger_check))
                try:
                    bad = run.sch.strict(ins, dict(receipt, verified_by='roles.commit'))
                    if bad:                           # 交了会冻结该席：不交，留给宿主
                        why = '；'.join(bad)
                    else:
                        got = run.submit(receipt, run=False)
                        if got.get('state') != 'accepted':
                            why = str(got.get('error') or got.get('state'))
                finally:
                    run.close()
            except (ValueError, OSError) as e:        # 例如该席 Runtime 仍被别的进程占着
                why = '{}: {}'.format(type(e).__name__, e)
            out.append(dict(row, state='delivered') if why is None else
                       dict(row, state='refused', why='{} 席没有收下 {} 的回执：{}'.format(side, want, why)))
    return out


def reconcile(project, rec, inject):
    """核清在途并保存续接资料。全部核清 → reconciled；否则 blocked（阶段仍为 frozen，step=reconciled）。"""
    cm = commit_mod()
    tid = rec['transition_id']
    try:
        fz = cm.freeze(project, tid, reason='切换 {}'.format(rec.get('route')), caller=inject.get('caller'),
                       recover_fn=inject.get('recover_fn'), verify=inject.get('verify'),
                       exited=bool(inject.get('exited')), guard=inject.get('guard'))
    except RoleError as e:
        migration.block(project, tid, 'reconciled', e.code or 'freeze_failed', '冻结记录异常：' + str(e),
                        items=e.problems, how=RESUME_HOW)
        return False
    paused = pause_seats(project, rec)        # 重启后补上（幂等）
    returned = return_receipts(project, rec)  # 已核清的回执先交回仍开着原指令的席位，再补同步
    needs = [dict(code='seat_receipt', side=x['side'], commit_id=x['commit_id'], text=x['why'],
                  items=['把提交账里 {} 的回执经该席 Runtime 交回指令 {}，再 resume'.format(x['commit_id'], x['instruction'])])
             for x in returned if x['state'] == 'refused']
    items = []
    for x in fz['inflight']:
        if x['status'] == 'unclear':
            text = '{} 的提交 {}（{}）回执不明：停在恢复态，经 recover 核清，不重发'.format(x['side'], x['commit_id'], x['id'])
        elif x['status'] == 'inflight':
            text = '{} 的提交 {}（{}）仍在途：确认原进程已退出后带 exited=True 核清'.format(x['side'], x['commit_id'], x['id'])
        else:
            text = '{} 的提交 {}（{}）待原样重做：冻结中不重做，须核清为终态'.format(x['side'], x['commit_id'], x['id'])
        items.append(item('unclear_receipt' if x['status'] == 'unclear' else x['status'], text, True, side=x['side'],
                          id=x['id'], commit_id=x['commit_id']))
    for x in fz.get('settled') or []:
        if x.get('code') and x['status'] in cm.OPEN:
            items.append(item('recover_refused', '{} 的核清被拒（{}）：{}'.format(x['commit_id'], x['code'], x.get('why')),
                              True, commit_id=x['commit_id']))
    entered = [dict(commit_id=x['commit_id'], status=x['status'], event_seq=x.get('event_seq'))
               for x in fz.get('settled') or [] if x['status'] in ('confirmed', 'rejected')]
    entered = list({x['commit_id']: x for x in ((rec.get('reconcile') or {}).get('entered') or []) + entered}.values())
    rp, board_items, synced = board_state(project)
    items += board_items
    play = state.read_state(project)
    sess, seats = harness_seats(project, rec['sides'])
    led = cm.read_ledger(project)
    per, pending = {}, []
    for s, p in seats:
        try:
            saved, pend, its = seat_saved(project, sess, s, p, led, rec)
        except Exception as e:      # noqa: BLE001  席位读不了：列为缺项，不猜
            items.append(item('seat_unreadable', '{} 的席位读不了：{}'.format(s, e), True, side=s))
            continue
        per[s] = saved
        items += its
        if pend:
            pending.append(pend)
    audit = None
    if play.get('role') == 'observer' and rec['after']['role'] != 'observer':
        try:
            from roles import visibility
            audit = visibility.audit(project)
        except Exception as e:      # noqa: BLE001
            audit = dict(ok=False, problems=['资料隔离检查做不了：{}'.format(e)])
        if not audit.get('ok'):
            items.append(item('visibility_audit', '观察者资料隔离检查未通过：' + '；'.join(str(x) for x in audit.get('problems')
                                                                               or []), True))
    saved = dict(
        at=migration.now(),
        pending=pending,
        chain=dict(role=play.get('role'), side=play.get('side'), permission=play.get('permission'),
                   sessions=play.get('sessions'), grants=play.get('grants'),
                   seats={s: dict(authority=v['authority'], control=v['control']) for s, v in per.items()}),
        plans={s: v['plans'] for s, v in per.items()},
        read_points=dict(board=rp.get('point'), save=rp.get('save'), event=rp.get('event'),
                         first=(cm.frozen(project) or {}).get('first_point'), play=play.get('point'),
                         seats={s: {k: v[k] for k in ('clock', 'snapshot', 'seq', 'events', 'memory', 'open')}
                                for s, v in per.items()}),
        budget=dict(until=play.get('until'), halt=halt_of(project),
                    seats={s: dict(budget=v['budget'], totals=v['totals']) for s, v in per.items()}),
        reports=reports_due(project, play),
        exposure=rec.get('exposure'), audit=audit)
    blocking = [x for x in items if x['blocking']]
    returned = ((rec.get('reconcile') or {}).get('returned') or []) + [x for x in returned if x['state'] != 'refused']
    returned = list({x['commit_id']: x for x in returned}.values())
    rc = dict(at=migration.now(), items=items, entered=entered, synced=synced, board=rp['status'], returned=returned,
              needs=needs)
    if blocking:
        migration.block(project, tid, 'reconciled', blocking[0]['code'],
                        '在途未核清，停在恢复态：' + '；'.join(x['text'] for x in blocking),
                        items=[x['text'] for x in blocking], how=RESUME_HOW,
                        reconcile=rc, saved=saved, paused=paused, freeze=freeze_brief(fz))
        return False
    migration.advance(project, tid, 'reconciled', '在途已核清，续接资料已保存', reconcile=rc, saved=saved,
                      paused=paused, freeze=freeze_brief(fz))
    return True


# 放弃 -----------------------------------------------------------------------
def abort(project, transition_id, reason=''):
    """在 staged 之前放弃：解冻提交账、解除本迁移加的席位暂停，记录了结为 aborted；角色、阵营、代次保持原样。
    已核清入账的提交照留（已发生的动作不回滚）。重复调用返回原结果。staged 起（已开始改席位、换代）拒绝
    （too_late）：只能 resume 按最新凭据续完到 active，不回滚已发生的动作。"""
    project = Path(project).resolve()
    rec = migration.read(project, transition_id)
    if rec is None:
        raise RoleError('没有切换 {} 的迁移记录'.format(transition_id), 'no_transition')
    if rec['status'] == 'aborted':
        return view(rec, duplicate=True)
    if rec['status'] == 'done' or migration.stage_at_least(rec, 'staged') or rec.get('temporary') \
            or rec.get('staging'):          # 已开始改席位（staged 进行中）：只能续完，不按放弃回退
        raise RoleError('切换 {} 已到 {}（{}）：不能按放弃回退'.format(transition_id, rec['stage'], rec['status']),
                        'too_late')
    bad = drifted(project, rec)
    if bad:
        raise RoleError('角色状态已被别处改动（{}）：原配置不在了，不能按放弃处理'.format('、'.join(bad)), 'state_changed', bad)
    cm = commit_mod()
    try:
        t = cm.thaw(project, transition_id)
        thawed = dict(at=t.get('thawed'), fence=t.get('fence'), duplicate=t.get('duplicate'))
    except RoleError as e:
        if e.code != 'not_frozen':
            raise
        thawed = None
    rt = runtime_mod()
    tag = pause_tag(transition_id)
    released = []
    for s, p in harness_seats(project, rec['sides'])[1]:
        book = rt.Book(p['run'])
        cur = book.paused()
        if cur and str(cur.get('reason') or '').startswith(tag):
            book.unpause()
            released.append(s)
    out = migration.close(project, transition_id, 'aborted', why=reason or '放弃切换',
                          abort=dict(at=migration.now(), reason=reason, thawed=thawed, released=released))
    return view(out)


# 临时控制（沿用 session.control）-------------------------------------------------
def temporary(project, rec, token=None, duplicate=False):
    """pause / takeover / handback：照 session.control 原语义对一席执行；角色、阵营、代次不变，不冻结。"""
    ws, control, overview = session_modules()
    tid, side, kind = rec['transition_id'], rec['seat'], rec['kind']
    req = rec.get('request') or {}
    reason = rec.get('reason') or dict(pause='玩家暂停', takeover='玩家临时接管', handback='交回代管')[kind]
    try:
        with control.Seat(project, side, 'main') as seat:
            if kind == 'pause':
                row = control.pause(seat, reason, by='player')
            elif kind == 'takeover':
                row = control.takeover(seat, token, req.get('scope') or 'all', reason)
            else:
                row = control.handback(seat, token, req.get('snapshot'), reason)
    except ws.SessionError as e:
        migration.close(project, tid, 'failed', why=str(e), error=dict(code=e.code, text=str(e)))
        raise RoleError('{} 没有做成：{}'.format(kind, e), e.code)
    result = {k: row.get(k) for k in ('n', 'cmd', 'effect', 'state', 'holder', 'scope', 'at') if k in row}
    out = migration.advance(project, tid, 'active', '沿用 session.control.' + kind, control_result=result)
    return view(out, duplicate=duplicate)



# reconciled → staged。每做完一步记进迁移记录的 staging（先记“开始”，再改盘），进程中途退出后 resume 按记录
# 跳过已做的步骤；一旦开始改席位就只能续完（abort 拒绝）。顺序：
#   1 当前核实点（共同盘面须可推进，且与 reconciled 时保存的读点同刻同盘）；新增方取该点的可信存档
#   2 再进入前校验：新增方以前封存的私有库指纹须完好；席位目录里不得有未登记的旧库
#   3 退出代管一方：整个席位目录（含试算分支）原子改名进 roles/transition/sealed/，写指纹清单
#   4 session.json：受管方 harness、其余 opponent；实权按 seat_permissions。留任席的委托范围、默认选择、授权终点照留；
#     新席接过原席位的授权终点与委托范围（限制跟着执行权走，不因切换放宽），不接原席位的默认选择
#   5 留任席：调度器现值改为新实权（玩家整局接管中的席位仍是 plan_only，新实权留到交回）、要求重验，
#     撤下未进提交账的在办指令（作废，换代后按新配置重发）
#   6 新增方：按当前核实点（时点、盘面指纹）装配，再以可信更新补上该方可见的已确认事件；登记共同盘面读点；暂停到迁移完成

#   8 state.verify 核对 play、session 与真实席位一致，写回 play.assembled / point / memory

import hashlib                               # noqa: E402
import os                                    # noqa: E402
import shutil                                # noqa: E402

STAGED_HOW = '排除后 resume(project, transition_id, until="staged") 续做；已开始改席位，不能放弃'
SEAL_SCHEMA = 'ocs.transition.sealed/1'


class StageBlocked(Exception):
    """staged 的某一步缺证据或不能做：停在 blocked，写明缺项，之后 resume 续做。"""

    def __init__(self, code, text, items=None):
        Exception.__init__(self, text)
        self.code, self.text, self.items = code, text, list(items or [text])


def plain(x):
    return json.loads(json.dumps(x, default=str))


def staging_note(project, tid, **fields):
    """把 staged 的进度并入记录的 staging（dict 值按键合并）。返回合并后的 staging。"""
    def go(rec):
        st = rec.setdefault('staging', {})
        for k, v in plain(fields).items():
            st[k] = dict(st[k], **v) if isinstance(v, dict) and isinstance(st.get(k), dict) else v
        return plain(st)
    return migration.mutate(project, tid, go)


def add_paused(project, tid, entry):
    def go(rec):
        cur = [x for x in rec.get('paused') or [] if x.get('side') != entry['side']]
        rec['paused'] = cur + [plain(entry)]
    migration.mutate(project, tid, go)


# 封存 -----------------------------------------------------------------------
def sealed_root(project):
    return migration.folder(project) / 'sealed'


def seal_place(project, tid, side, branch):
    return sealed_root(project) / migration.file_name(tid)[:-len('.json')] / side / branch


def file_digests(d):
    out = {}
    for f in sorted(Path(d).rglob('*')):
        if f.is_file():
            h = hashlib.sha256()
            with open(str(f), 'rb') as fh:
                for block in iter(lambda: fh.read(1 << 20), b''):
                    h.update(block)
            out[f.relative_to(d).as_posix()] = h.hexdigest()
    return out


def manifest_file(place):
    return place.with_name(place.name + '.manifest.json')


def seal_seat(project, tid, side, branch, src, point):
    """把一席一分支的私有目录原子改名进封存区，并写指纹清单。已封存时只补清单。没有目录时返回 None。"""
    project = Path(project).resolve()
    dst = seal_place(project, tid, side, branch)
    if src.exists() and dst.exists():
        raise StageBlocked('seal_conflict', '{}/{} 的席位目录与封存区同时存在：不覆盖，须人工核对'.format(side, branch))
    if not dst.exists():
        if not src.exists():
            return None
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(str(src), str(dst))
        except OSError as e:
            raise StageBlocked('seal_failed', '{} 的私有库封存失败（可能仍有进程开着它，先停掉该席的运行）：{}'.format(side, e))
    man = manifest_file(dst)
    if not man.is_file():
        try:
            origin = src.relative_to(project).as_posix()
        except ValueError:
            origin = None
        m = dict(schema=SEAL_SCHEMA, transition_id=tid, side=side, branch=branch, at=migration.now(), point=point,
                 origin=origin, files=file_digests(dst),
                 note='退出代管时封存：不交给任何新会话；该方再进入时先校验，新席从当前核实盘面装配，不复用本库')
        tmp = man.with_name(man.name + '.tmp')
        tmp.write_text(json.dumps(m, ensure_ascii=False, indent=1), 'utf8')
        os.replace(str(tmp), str(man))
    return json.loads(man.read_text('utf8'))


def check_sealed(project, side):
    """该方以前封存的私有库：逐份重算指纹。返回 (清单摘要, 不符的说明)。"""
    root = sealed_root(project)
    out, bad = [], []
    for man in sorted(root.glob('*/*/*.manifest.json')) if root.is_dir() else []:
        try:
            m = json.loads(man.read_text('utf8'))
        except ValueError:
            bad.append('封存清单不是完整的 JSON：' + man.name)
            continue
        if m.get('side') != side:
            continue
        d = man.with_name(man.name[:-len('.manifest.json')])
        ok = d.is_dir() and file_digests(d) == m.get('files')
        out.append(dict(transition_id=m.get('transition_id'), branch=m.get('branch'), at=m.get('at'), ok=ok,
                        event_seq=(m.get('point') or {}).get('event_seq')))
        if not ok:
            bad.append('{} 在迁移 {} 封存的私有库已被改动或缺失（分支 {}）'.format(side, m.get('transition_id'), m.get('branch')))
    return out, bad


# 新增方装配 ---------------------------------------------------------------------
def seat_place(project, sess, side):
    """一方主线席位目录（不要求它此刻由本机代管）。"""
    ws = session_modules()[0]
    trial = plain(sess)
    trial['seats'][side] = dict(control='harness')
    return ws.layout(project, trial, side, 'main')['seat']


def turn_end(project, rec):
    """切换前受管席位的回合结算现状（封存之前读）：{settled, stopped}。已结算的回合取交集；stopped 只取与对局有关的停
    （授权终点、回合末等玩家授权、终局），席位自己的故障停不带给新席。"""
    from roles import dispatch
    waiting = session_modules()[1].loop()[0].WAITING_STOPS
    facts = dispatch.seat_facts(project, rec['before']['config']['managed'])
    stops = [f['stopped'] for f in facts.values() if str(f.get('stopped') or '').startswith(waiting)]
    return dict(settled=dispatch.common_settled(facts),
                stopped=next((x for x in stops if x.startswith('终局')), stops[0] if stops else None))


def join_seat(project, tid, side, point, save, partial=False, turn_end=None):
    """按当前核实点装配新增受管方（沿用 control.assemble 的建库步骤，只把起始时点与盘面换成当前核实点），
    再以可信更新补上该方可见的已确认事件，登记共同盘面读点，暂停自动运行到迁移完成。"""
    from roles import commit, common_board
    from roles import sync as r4sync
    ws, control, overview = session_modules()
    project = Path(project).resolve()
    sess = ws.load(project)
    mode = ws.mode_of(sess, side, 'main')
    ws.guard(mode, 'assemble')
    p = ws.layout(project, sess, side, 'main')
    if partial and p['seat'].exists():
        shutil.rmtree(str(p['seat']))        # 上次本迁移装配到一半（记录为 assembling，且装配前已核目录为空）
    if p['run'].is_file():
        raise StageBlocked('stale_seat', '{} 的席位目录里已有运行库：不经校验不复用'.format(side))
    bound = ws.check_bindings(project, sess)
    if not bound['ok']:
        raise StageBlocked('bindings', '绑定的文件不符，不能装配：' + '；'.join(bound['problems']), bound['problems'])
    scheduler, wire = control.loop()
    for k in ('seat', 'plan', 'batches', 'handoff'):
        p[k].mkdir(parents=True, exist_ok=True)
    made, memory = [], None
    mem_on = bool(((sess.get('components') or {}).get('memory') or {}).get('enabled'))
    try:
        if mem_on:
            if not save or not Path(save).is_file():
                raise StageBlocked('latest_save', '{} 要接记忆库，须当前核实点（事件 {}）的可信存档：{}'.format(
                    side, point.get('event_seq'), save or '该点没有登记存档'))
            trial = plain(sess)              # 记忆库按自己的建库步骤从当前核实点的存档建立，不从开局建
            trial['bindings']['start_vsav'] = dict(trial['bindings'].get('start_vsav') or {}, path=str(save))
            trial['start'] = dict(trial.get('start') or {}, first=(point.get('clock') or {}).get('first'))
            made.append(p['memory'])
            control.new_memory(project, trial, side, p['memory'], ws.MATRIX[mode]['trial'])
            memory = p['memory']
        cfg = control.scheduler_config(project, sess, side, 'main')
        cfg.update(clock=dict(point['clock']), snapshot=point['snapshot'])
        made.append(p['run'])
        if memory:
            ex = (sess.get('components') or {}).get('executor') or {}
            wire.link(p['run'], cfg, memory, None, point['clock'].get('turn'), p['work'], ws.MATRIX[mode]['trial'],
                      bool(ex.get('native_track')))
        else:
            sch = scheduler.Scheduler(p['run'])
            try:
                sch.init(cfg)
            finally:
                sch.db.close()
    except BaseException:
        for f in made:
            if f.is_file():
                try:
                    f.unlink()
                except OSError:
                    pass
        raise
    ws.write_json(p['control'], control.fresh_control())
    idx = common_board.read_index(project)
    head = idx['events'][-1]['event_seq']
    if head != point.get('event_seq'):
        raise StageBlocked('board_moved', '共同盘面在迁移中前进了（{} → {}）：冻结失效，须核对'.format(point.get('event_seq'), head))
    r = r4sync.reply_for(idx['events'], side, 0, head)       # 只留该方可见的部分（公开项和本方项）
    body = {}
    if r['events']:
        body['events'] = r['events']
    if r['facts']:
        body['facts'] = r['facts']
    with control.Seat(project, side, 'main') as seat:
        sch = seat.open()
        if body:
            sch.note(body, 'transition:{}:join'.format(tid))
        used = commit.last_number(project, side)  # 该席以前受管时提交过：新库的指令号接在旧提交之后，不与它们撞号
        if used > sch.seq:
            with sch.tx():
                sch.seq = used
                sch.save('transition', dict(id=tid, why='指令序号接到提交账里该席旧提交之后', after=used))
        end = turn_end or {}
        if end.get('settled') or end.get('stopped'):    # 已结算的回合不再结算；回合末 / 终点的停仍等玩家授权
            with sch.tx():
                sch.s['settled'] = list(end.get('settled') or [])
                sch.s['stopped'] = end.get('stopped')
                sch.save('transition', dict(id=tid, why='承接切换前席位已结算的回合与停', settled=sch.s['settled'],
                                            stopped=sch.s['stopped']))
        s = plain(sch.s)
    if s.get('snapshot') != point['snapshot'] or not common_board.same_clock(s.get('clock'), point['clock']):
        raise StageBlocked('join_mismatch', '{} 装配后的盘面或时点与当前核实点不符'.format(side))
    read = dict(status='synced' if memory else 'none', seq=None, snapshot=point['snapshot'], event_seq=head,
                degraded=not memory, why='迁移 {} 从当前核实点装配'.format(tid))
    idx = common_board.read_index(project)
    views = dict(idx['views'])
    if side not in views:
        views[side] = dict(event_seq=head, memory=read, at=common_board.now())
        common_board.write_index(project, 'main', dict(idx, views=views), idx['revision'])
    elif views[side]['event_seq'] < head:
        common_board.mark_synced(project, 'main', side, head, memory=read)
    book = runtime_mod().Book(p['run'])
    reason = '{} 迁移新装配的席位：迁移完成前不发指令'.format(pause_tag(tid))
    book.pause(reason)
    return dict(clock=s['clock'], snapshot=s['snapshot'], event_seq=head, events=len(r['events']),
                hidden=list(r['hidden']), memory='ready' if memory else 'off', pause=reason)


# reconciled → staged ------------------------------------------------------------
def stage_seats(project, rec, inject):
    """NEXT_STEPS['reconciled']：迁移席位和权限。做成 → staged；缺证据 → blocked（step=staged）。"""
    tid = rec['transition_id']
    ws = session_modules()[0]
    try:
        _stage(Path(project).resolve(), rec)
    except StageBlocked as e:
        migration.block(project, tid, 'staged', e.code, e.text, items=e.items, how=STAGED_HOW)
    except RoleError as e:
        migration.block(project, tid, 'staged', e.code or 'stage_failed', str(e), items=e.problems or [str(e)],
                        how=STAGED_HOW)
    except ws.SessionError as e:
        migration.block(project, tid, 'staged', e.code or 'stage_failed', str(e), items=[str(e)], how=STAGED_HOW)


def seat_limits(sess, rec, clock):
    """新席要接过的限制：切换前受管席位的授权终点（取最早的一个）与委托范围（取交集；都不限时不写）。
    终点以会话配置为准；配置里的终点已经越过时取调度器现值（续过终点后为空）。"""
    at = lambda x: (x['turn'], x['sop'])
    here = (clock.get('turn', 1), clock.get('sop', 0))
    stops, scopes = [], []
    for s in rec['before']['config']['managed']:
        seat = (sess.get('seats') or {}).get(s) or {}
        chain = (((rec.get('saved') or {}).get('chain') or {}).get('seats') or {}).get(s) or {}
        live = ((chain.get('authority') or {}).get('live') or {}).get('stop')
        stop = seat.get('stop')
        stop = stop if stop and at(stop) > here else live
        if stop:
            stops.append(stop)
        if '*' not in seat.get('delegated', ['*']):
            scopes.append(list(seat['delegated']))
    out = {}
    if stops:
        out['stop'] = dict(min(stops, key=at))
    if scopes:
        out['delegated'] = [x for x in scopes[0] if all(x in y for y in scopes[1:])]
    return out


def _stage(project, rec):
    from roles import common_board
    ws, control, overview = session_modules()
    tid, sides, after = rec['transition_id'], rec['sides'], rec['after']
    target = rec.get('target') or {}
    seats = (rec.get('plan') or {}).get('seats') or {}
    kept, added, exited = list(seats.get('kept') or []), list(seats.get('added') or []), list(seats.get('exited') or [])
    st = rec.get('staging') or {}
    if not st:
        st = staging_note(project, tid, started=migration.now(), kept=kept, added=added, exited=exited)

    # 1 当前核实点
    if not st.get('point'):
        cp = common_board.current_point(project)
        if cp['status'] != 'ok':
            texts = [x['text'] for x in cp['problems']] + [x.get('reason') for x in cp['sync']]
            raise StageBlocked('board_' + cp['status'], '共同盘面不可推进，不能迁移席位：' + '；'.join(map(str, texts)), texts)
        pt = cp['point']
        want = ((rec.get('saved') or {}).get('read_points') or {}).get('board')
        if want and (want.get('snapshot') != pt['snapshot']
                     or not common_board.same_moment(want.get('clock'), pt['clock'])):
            raise StageBlocked('board_moved', '共同盘面与核清时保存的读点不符（冻结后盘面变了）：须核对')
        save = None
        if added:
            save, there, _ = latest_save(project, pt)
            if not there:
                raise StageBlocked('latest_save', '新增受管方 {} 须取得当前核实点（事件 {}）的可信存档：{}'.format(
                    '、'.join(added), pt.get('event_seq'), '登记的存档不在盘：' + save if save else '该点没有登记存档'))
        st = staging_note(project, tid, point=pt, save=save, turn_end=turn_end(project, rec) if added else None)
    pt = st['point']

    # 2 再进入前校验
    if added and st.get('reentry') is None:
        sess = ws.load(project)
        checks = {}
        for s in added:
            seals, bad = check_sealed(project, s)
            if bad:
                raise StageBlocked('sealed_tampered', '；'.join(bad), bad)
            d = seat_place(project, sess, s)
            if d.exists() and any(d.iterdir()):
                raise StageBlocked('stale_seat', '{} 的席位目录里已有没有封存登记的私有库：不经校验不复用，先核对并移走'.format(s))
            checks[s] = dict(sealed=seals)
        st = staging_note(project, tid, reentry=checks)

    # 用户经 session 作出或取消的仅规划选择先写进 play.json：封存后就读不到退出一方的日志了
    if st.get('permissions') is None:
        from roles import authorization
        authorization.settle_choice(project)

    # 3 封存退出代管一方
    for s in exited:
        if s in (st.get('sealed') or {}):
            continue
        sess = ws.load(project)
        items = {}
        if ((sess.get('seats') or {}).get(s) or {}).get('control') == 'harness':
            for b in ['main'] + [x['id'] for x in sess.get('branches') or [] if x['side'] == s]:
                m = seal_seat(project, tid, s, b, ws.layout(project, sess, s, b)['seat'], pt)
                items[b] = None if m is None else dict(files=len(m['files']), at=m['at'])
        st = staging_note(project, tid, sealed={s: items}, sealed_sides=sorted(set((st.get('sealed_sides') or []) + [s])))

    # 4 session.json
    if st.get('permissions') is None:          # 先定下并记录，中途退出后续做不再重算
        sess = ws.load(project)
        was = ((rec.get('plan') or {}).get('permissions') or {})
        st = staging_note(project, tid, limits=seat_limits(sess, rec, pt['clock']), permissions=seat_permissions(
            state.read_state(project), sides, dict(before=rec['before']['config'], after=after),
            {s: (was.get(s) or {}).get('before') for s in sides},
            bool((rec.get('request') or {}).get('revoke_execute')), mode_cap(sess)))
    perms = {s: x['after'] for s, x in st['permissions'].items()}
    if not st.get('session'):
        sess = ws.load(project)
        new = plain(sess)
        for s in sides:
            cur = dict(new['seats'].get(s) or {})
            if s in after['managed']:
                if s in added or cur.get('control') != 'harness':
                    seat = dict(st.get('limits') or {}, control='harness', permission=perms[s])
                else:
                    seat = dict(cur, permission=perms[s])
            else:
                seat = dict(control='opponent')
            new['seats'][s] = seat
        new['branches'] = [b for b in new.get('branches') or [] if b['side'] in after['managed']]
        if (new['seats'], new['branches']) != (sess['seats'], sess.get('branches') or []):
            new = ws.save(project, new, sess['revision'])
        st = staging_note(project, tid, session=dict(before=rec['before'].get('session_revision'),
                                                     revision=new['revision']),
                          controls={s: new['seats'][s]['control'] for s in sides})

    # 5 留任席改为新实权，撤下未进账的在办指令
    items = (rec.get('reconcile') or {}).get('items') or []
    for s in kept:
        if s in (st.get('kept_done') or {}):
            continue
        hold = any(x.get('side') == s and x.get('code') == 'settled_unreported' for x in items)
        with control.Seat(project, s, 'main') as seat:
            sch = seat.open()
            before = control.current_authority(sch)
            ins = sch.s.get('open')
            dropped = bool(ins) and ins.get('kind') != 'STOP' and not hold
            c = control.control_state(seat)
            c.pop('window', None)           # 单次授权的执行窗口随换代作废：实权下面重定，不再由窗口收回
            queued = [{k: v for k, v in x.items() if k != 'permission'} for x in c.get('queued') or []]
            change = {}
            if not hold:                    # 在办指令要撤下：排队的授权改动（委托范围、终点等）此时一并生效
                for x in queued:
                    change.update(x)
                queued = []
            if c.get('saved'):
                c['saved'] = dict(c['saved'], permission=perms[s])
            taken = c.get('holder') == 'player' and c.get('scope') == 'all' and not c.get('native')
            change.update(permission='plan_only' if taken else perms[s], revalidate=True)
            control.write_authority(sch, change, not hold)
            c['queued'] = [x for x in queued if x]
            control.record(seat, c, 'transition', '迁移 {}：实权 {}（{}）'.format(
                tid, perms[s], st['permissions'][s]['text']),
                           'immediate', before=before, after=control.current_authority(sch), by='session',
                           transition_id=tid)
        st = staging_note(project, tid, kept_done={s: dict(at=migration.now(), voided=control.brief(ins) if dropped
                                                           else None, held=hold)})

    # 6 新增方从当前核实盘面装配
    for s in added:
        j = (st.get('joined') or {}).get(s) or {}
        if j.get('state') == 'done':
            continue
        st = staging_note(project, tid, joined={s: dict(state='assembling', at=migration.now())})
        out = join_seat(project, tid, s, pt, st.get('save'), partial=j.get('state') == 'assembling',
                        turn_end=st.get('turn_end'))
        add_paused(project, tid, dict(side=s, ours=True, joined=True, reason=out['pause']))
        st = staging_note(project, tid, joined={s: dict(out, state='done')})



    if rec['before'].get('role') == 'observer' and after['role'] != 'observer' and st.get('view_reset') is None:
        play = state.read_state(project)
        if not published(play, tid) and play.get('role') == 'observer':
            from roles import visibility
            mode = visibility.read_view(project)['mode']
            reset = None
            if mode != 'public':
                v = visibility.set_public(project, '迁移 {}（{}）：离开观察者，全知授权不沿用'.format(tid, rec.get('route')))
                reset = dict(at=migration.now(), before=mode, generation=v.get('generation'))
            st = staging_note(project, tid, view_reset=reset or dict(at=migration.now(), before=mode, generation=None))


    if not st.get('published'):
        from roles import entry
        play = state.read_state(project)
        if not published(play, tid):
            moved = [k for k in ('role', 'side', 'epoch') if play.get(k) != rec['before'].get(k)]
            if moved:
                raise StageBlocked('state_changed', '开始切换后角色状态被别处改动（{}）：不发布，须核对'.format('、'.join(moved)))
            note = dict(transition_id=tid, route=rec.get('route'), mode='staged',
                        rule=((rec.get('plan') or {}).get('sessions') or {}).get('rule'), kept=kept, added=added,
                        exited=exited, sealed=sorted(st.get('sealed') or {}),
                        known_other=sorted(((rec.get('exposure') or {}).get('known_other') or {}).keys()),
                        note='旧会话与子任务已作废；新会话由 R5.04 经宿主建立')
            entry.publish_role(project, play['revision'], play['epoch'], tid, target.get('role'), target.get('side'),
                               rec.get('reason') or '', transition=note,
                               permission='execute' if all(perms[s] == 'execute' for s in after['managed'])
                               else 'plan_only',
                               revoke_execute=bool((rec.get('request') or {}).get('revoke_execute')))
            play = state.read_state(project)
        st = staging_note(project, tid, published=dict(at=migration.now(), epoch=play['epoch'],
                                                       revision=play['revision']), epoch=play['epoch'])

    # 8 核对 play、session 与真实席位，写回 play.assembled / point / memory
    if not st.get('verified'):
        try:
            facts = state.verify(project)
        except RoleError as e:
            raise StageBlocked('verify_failed', '迁移后核对未通过：' + str(e), e.problems)
        bad = [s for s in after['managed'] if not (facts['seats'].get(s) or {}).get('assembled')]
        if bad or sorted(facts['seats']) != sorted(after['managed']):
            raise StageBlocked('verify_failed', '迁移后受管席位与目标不符：' + '、'.join(bad or sorted(facts['seats'])))
        play = state.read_state(project)
        assembled = {s: dict(ok=True, created=s in added, how='joined' if s in added else 'kept', transition_id=tid)
                     for s in after['managed']}
        point = {s: dict(clock=f['clock'], seq=f['seq'], pending=f['pending'], holder=f['holder'],
                         memory=f['memory']['state']) for s, f in facts['seats'].items()}
        state.update_state(project, play['revision'], play['epoch'], 'staged/' + tid,
                           dict(assembled=assembled, point=point, memory=facts['memory'],
                                permission=facts['permission']))
        st = staging_note(project, tid, verified=dict(at=migration.now(), permission=facts['permission'],
                                                      seats=sorted(facts['seats'])))


    saved = rec.get('saved') or {}
    redeliver = [dict(side=x.get('side'), actor=x.get('actor'), deliver_to=x.get('deliver_to'), status='queued')
                 for x in saved.get('pending') or []]
    voided = [dict(side=x.get('side'), id=x.get('id'), code=x.get('code')) for x in items
              if x.get('code') in ('unsubmitted', 'outstanding_model', 'outstanding_wait')]
    staging_note(project, tid, redeliver=redeliver, voided=voided, done=migration.now())
    cur = migration.read(project, tid)
    paused = [dict(x, sealed=True) if x.get('side') in exited else x for x in cur.get('paused') or []]
    migration.advance(project, tid, 'staged', '席位与权限已按目标配置迁移，角色已发布（换代）', paused=paused)


NEXT_STEPS['reconciled'] = stage_seats



# staged 之内、active 之前的子步骤，进度记在迁移记录的 rebuild 里（先记“开始 / 发送中”，再动宿主），中途退出后
# resume 按记录跳过已做的：已撤销的不再撤，已建成的会话不再建（宿主按 request_id 幂等），已发出的消息不再发。
#   1 撤销旧会话：play['workers'] 里上一代次的宿主句柄（协调者、分方、主会话、子任务）经宿主 cancel，标为 revoked；
#     登记里有、宿主账里没有句柄的旧会话列入 unknown（登记已随换代作废，宿主侧须自行撤销）



#   4 续接资料按方转交：每个新会话只收本方的计划版本、读点、预算（协调者只收公共时点、期限与待发报告槽位）
#   5 待决重发：staging.redeliver 按 deliver_to 发出，问题投影到应答方视角（对方私有块扣下）；用户 / 对方经 deliver


import copy                                  # noqa: E402
import uuid                                  # noqa: E402

MAIN = 'main:'
REBUILD_HOW = ('给出宿主后 resume(project, transition_id, host=SessionHost 实现[, deliver=…]) 续做；'
               '已撤销的不再撤，已建成的会话不重建，已发出的消息不重发')
NO_HOST_ITEMS = ['宿主会话适配器 host（roles.workers.SessionHost：capabilities、create_clean、send、receive、status、cancel）']


def rebuilt(rec):
    """会话重建是否已做完。的 active 步骤以此为前置。"""
    return bool((rec.get('rebuild') or {}).get('done'))


def rebuild_note(project, tid, **fields):
    """把会话重建的进度并入记录的 rebuild（dict 值按键合并）。返回合并后的 rebuild。"""
    def go(rec):
        rb = rec.setdefault('rebuild', {})
        for k, v in plain(fields).items():
            rb[k] = dict(rb[k], **v) if isinstance(v, dict) and isinstance(rb.get(k), dict) else v
        return plain(rb)
    return migration.mutate(project, tid, go)


def ledger_update(project, what, fn):
    """改 play['workers']（ 的宿主账，形状见 roles.workers.ledger）：fn(play, w) 就地改 w。只经 update_state。"""
    from roles import workers
    change = 'transition-workers/{}/{}'.format(what, uuid.uuid4().hex)
    for i in range(5):
        play = state.read_state(project)
        w = workers.ledger(play)
        fn(play, w)
        try:
            return state.update_state(project, play['revision'], play['epoch'], change, dict(workers=w))
        except RoleError as e:
            if e.code == 'stale_revision' and i < 4:
                continue
            raise


def _sid(reg):
    return reg.get('id') if isinstance(reg, dict) else reg


def rebuild_sessions(project, rec, inject):
    """staged 内的会话重建子步骤（run 在 staged 且 rebuilt 为假时调用）。做成返回 True；否则 blocked（step=sessions）。"""
    tid = rec['transition_id']
    ws = session_modules()[0]
    host = inject.get('host')
    if host is None:
        migration.block(project, tid, 'sessions', 'no_host',
                        '没有宿主会话适配器：取不到新上下文与可核验的新会话标识，不建会话；调用方自报的 clean_session '
                        '只是请求，不算隔离证明', items=NO_HOST_ITEMS, how=REBUILD_HOW)
        return False
    try:
        _rebuild(Path(project).resolve(), rec, host, inject.get('deliver'))
    except StageBlocked as e:
        migration.block(project, tid, 'sessions', e.code, e.text, items=e.items, how=REBUILD_HOW)
        return False
    except RoleError as e:
        migration.block(project, tid, 'sessions', e.code or 'rebuild_failed', str(e), items=e.problems or [str(e)],
                        how=REBUILD_HOW)
        return False
    except ws.SessionError as e:
        migration.block(project, tid, 'sessions', e.code or 'rebuild_failed', str(e), items=[str(e)], how=REBUILD_HOW)
        return False
    return True


def rebuild(project, transition_id, host=None, deliver=None):
    """显式做会话重建（等同 resume(..., host=, deliver=)）。没给 host 时明确阻塞（no_host）并列出缺项。返回 view。"""
    project = Path(project).resolve()
    rec = migration.read(project, transition_id)
    if rec is None:
        raise RoleError('没有切换 {} 的迁移记录：先 begin'.format(transition_id), 'no_transition')
    if rec['status'] not in migration.FINAL and rec['stage'] == 'staged' and not rebuilt(rec) and host is None:
        rebuild_sessions(project, rec, dict(host=None))
        return view(migration.read(project, transition_id))
    if rec['status'] not in migration.FINAL and not migration.stage_at_least(rec, 'staged'):
        raise RoleError('切换 {} 还在 {}：席位迁移（staged）之后才重建会话'.format(transition_id, rec['stage']),
                        'not_staged')
    return run(project, transition_id, dict(host=host, deliver=deliver))


def new_places(after):
    """目标配置要新建的会话位置：观察者为协调者与各方，单方为 main:本方。"""
    if after['role'] == 'observer':
        return ['coordinator'] + list(after['managed'])
    return [MAIN + after['side']]


def _rebuild(project, rec, host, deliver):
    from roles import workers
    tid, after = rec['transition_id'], rec['after']
    rb = rec.get('rebuild') or {}
    if not rb:
        rb = rebuild_note(project, tid, started=migration.now(),
                          rule=((rec.get('plan') or {}).get('sessions') or {}).get('rule'),
                          clean_session_requested=bool((rec.get('request') or {}).get('clean_session_requested')),
                          note='调用方自报 clean_session 只作请求；隔离以宿主核验（隔离能力、新上下文、领取确认）为准')
    W = workers.Workers(project, host)
    level = W.isolation()
    if level is None:
        raise StageBlocked('no_isolation', '宿主没有真正的会话隔离能力：不能用同一个模型上下文接续新旧角色或兼任双方',
                           ['宿主隔离能力（capabilities().isolation 取 {}）'.format('、'.join(workers.ISOLATION))])
    play = state.read_state(project)
    target = rec.get('target') or {}
    if not published(play, tid) or (play.get('role'), play.get('side'), play.get('epoch')) != \
            (target.get('role'), target.get('side'), (rec['before'].get('epoch') or 0) + 1):
        raise StageBlocked('state_changed', '角色状态与本迁移发布的不符：不建会话，须核对')

    # 1 撤销旧会话及其子任务
    if rb.get('revoked') is None:
        rb = rebuild_note(project, tid, revoked=revoke_old(project, rec, host))

    # 2 曾阅全知记入历史
    if rb.get('exposure') is None:
        rb = rebuild_note(project, tid, exposure=keep_exposure(project, rec))

    # 3 新会话
    places = new_places(after)
    if after['role'] == 'observer':
        out = W.start(recover_lost=False)
        if out.get('blocked'):
            raise StageBlocked(out['blocked']['code'], out['blocked']['reason'], out['blocked'].get('missing'))
        if out['failed']:
            raise StageBlocked('host_failed', '宿主没能建齐会话（重试时只补失败的一方）：' + '；'.join(
                '{}：{}'.format(k, v['reason']) for k, v in sorted(out['failed'].items())),
                ['{}：{}'.format(k, v['reason']) for k, v in sorted(out['failed'].items())])
        if out['unverified'] or out['lost'] or not out['ready']:
            raise StageBlocked('unverified', '会话没有全部就绪（未经宿主核验：{}；失联：{}）'.format(
                '、'.join(out['unverified']) or '无', '、'.join(out['lost']) or '无'))
        play = state.read_state(project)
        got = {}
        for who in places:
            slot = W.slot(play, who)
            got[who] = {k: slot.get(k) for k in ('session_id', 'handle', 'context', 'isolation', 'kind', 'side')}
    else:
        slot = make_main(project, rec, host, after['side'], level)
        got = {places[0]: {k: slot.get(k) for k in ('session_id', 'handle', 'context', 'isolation', 'kind', 'side')}}
    rb = rebuild_note(project, tid, sessions=got)

    # 4 续接资料按方转交
    for who in places:
        if ((rb.get('briefs') or {}).get(who) or {}).get('status') == 'delivered':
            continue
        mid = 'resume-{}-{}'.format(tid, who)
        rb = rebuild_note(project, tid, briefs={who: dict(id=mid, status='sending', at=migration.now())})
        d = send_to(project, host, who, got[who], mid, resume_brief(project, rec, who))
        rb = rebuild_note(project, tid, briefs={who: d})

    # 5 待决重发
    items = rb.get('redeliver')
    if items is None:
        items = [dict(id='pending-{}-{}'.format(tid, x.get('side')), side=x.get('side'), actor=x.get('actor'),
                      deliver_to=x.get('deliver_to'), status='queued')
                 for x in (rec.get('staging') or {}).get('redeliver') or []]
        rb = rebuild_note(project, tid, redeliver=items)
    for n, it in enumerate(items):
        if it['status'] == 'delivered':
            continue
        body = pending_message(project, rec, it)
        items[n] = dict(it, status='sending', attempts=int(it.get('attempts') or 0) + 1, at=migration.now())
        rebuild_note(project, tid, redeliver=items)
        dest = it['deliver_to']
        if dest == 'user' or dest.startswith('external:'):
            if not callable(deliver):
                raise StageBlocked('no_deliver', '待决 {} 要交给 {}：没有宿主转交通道'.format(it['id'], dest),
                                   ['把待决交给用户 / 对方的宿主通道 deliver(消息) → {status: delivered, id}'])
            msg = dict(id=it['id'], to=dest, transition_id=tid, body=body)
            try:
                r = deliver(copy.deepcopy(msg))
            except Exception as e:      # noqa: BLE001  通道出错：未确认送达，续做时以同一 ID 重发
                raise StageBlocked('deliver_failed', '待决 {} 交给 {} 时出错：{}'.format(it['id'], dest, e))
            if not (isinstance(r, dict) and r.get('status') == 'delivered' and r.get('id') in (None, it['id'])):
                raise StageBlocked('deliver_failed', '待决 {} 交给 {} 没有得到送达回执'.format(it['id'], dest))
            items[n] = dict(items[n], status='delivered', delivered=migration.now(), session_id=None,
                            receipt={k: r.get(k) for k in ('status', 'id', 'receipt_id') if k in r})
        else:
            who = dest if dest.startswith(MAIN) else dest.split(':', 1)[1]
            if who not in got:
                raise StageBlocked('pending_unrouted', '待决 {} 应发往 {}，但新配置没有这个会话'.format(it['id'], dest))
            d = send_to(project, host, who, got[who], it['id'], body)
            items[n] = dict(items[n], status='delivered', delivered=d['at'], session_id=d['session_id'],
                            delivery_id=d.get('delivery_id'), epoch=state.read_state(project)['epoch'])
        rb = rebuild_note(project, tid, redeliver=items)
        staging_note(project, tid, redeliver=[dict(side=x['side'], actor=x['actor'], deliver_to=x['deliver_to'],
                                                   status=x['status']) for x in items])

    # 6 未发报告
    if rb.get('reports') is None:
        rb = rebuild_note(project, tid, reports=reports_left(project, rec))

    def done(r):
        r.setdefault('rebuild', {})['done'] = migration.now()
        r['blocked'] = None
        r['status'] = 'open'
        migration._history(r, 'sessions_rebuilt', why='干净会话已建立，续接资料与待决已按方转交')
    migration.mutate(project, tid, done)


# 1 撤销旧会话 ------------------------------------------------------------------
def revoke_old(project, rec, host):
    """撤销上一代次的宿主会话（含子任务）：宿主 cancel，宿主账标为 revoked。返回 {cancelled, unknown, at}。"""
    play = state.read_state(project)
    epoch = play['epoch']
    from roles import workers
    w = workers.ledger(play)
    reason = '切换 {}（{}）：换代，旧会话及其子任务作废'.format(rec['transition_id'], rec.get('route'))
    cancelled, known = [], set()
    for key, slot in sorted(w['slots'].items()):
        if not isinstance(slot, dict):
            continue
        if slot.get('session_id'):
            known.add(slot['session_id'])
        if slot.get('epoch') == epoch or slot.get('state') not in ('ready', 'verified', 'creating'):
            continue
        row = dict(who=key, session_id=slot.get('session_id'), epoch=slot.get('epoch'), state=slot.get('state'))
        if slot.get('handle') is None:
            row.update(ok=False, why='宿主账里没有句柄（创建中断）：宿主须按 request_id 自行撤销')
        else:
            try:
                host.cancel(slot['handle'], reason)
                row['ok'] = True
            except Exception as e:      # noqa: BLE001  宿主已失联时取消可能失败；登记作废照样生效
                row.update(ok=False, why=str(e))
        cancelled.append(row)

    def fn(play, w):
        for row in cancelled:
            cur = w['slots'].get(row['who'])
            if isinstance(cur, dict) and cur.get('epoch') == row['epoch']:
                w['slots'][row['who']] = dict(cur, state='revoked', ended=state._now(), reason=reason)
        w['revoked'] = (w['revoked'] + [dict(who=r['who'], session_id=r['session_id'], children=[], reason=reason,
                                             at=state._now(), epoch=r['epoch'], transition_id=rec['transition_id'])
                                        for r in cancelled])[-workers.KEEP_SENT:]
    if cancelled:
        ledger_update(project, 'revoke/' + rec['transition_id'], fn)
    old = rec['before'].get('sessions') or {}
    regs = [('coordinator', old.get('coordinator'))] + sorted((old.get('seats') or {}).items()) + \
        [('child:' + k, v) for k, v in sorted((old.get('children') or {}).items())]
    unknown = [dict(who=k, session_id=_sid(v), text='旧登记已随换代作废，宿主账里没有它的句柄：宿主侧须自行撤销')
               for k, v in regs if _sid(v) and _sid(v) not in known]
    return dict(at=migration.now(), cancelled=cancelled, unknown=unknown)


# 2 曾阅全知 --------------------------------------------------------------------
def keep_exposure(project, rec):
    """把玩家曾阅的对方阵营记进 play 历史（事件 exposure_kept，按迁移 ID 去重）。只记事实，不发给任何会话。"""
    exp = rec.get('exposure') or {}
    known = exp.get('known_other') or {}
    tid = rec['transition_id']
    view_mode = None
    try:
        from roles import visibility
        view_mode = visibility.read_view(project)['mode']
    except Exception:              # noqa: BLE001  视角文件读不了：照记为未知
        pass
    out = dict(recorded=False, sides=sorted(known), view=view_mode,
               view_note=('观察者视角仍记为全知（R6 set_public 只在观察者模式可用）：再回观察者时须先切回公开或重新授权'
                          if view_mode == 'omniscient' and rec['after']['role'] != 'observer' else None))
    if not known:
        return out
    ev = dict(id='exposure-' + tid, kind='exposure_kept', transition_id=tid, at=state._now(), route=rec.get('route'),
              sides=sorted(known),
              detail={s: [{k: x.get(k) for k in ('source', 'generation', 'grant_id', 'kinds') if k in x} for x in v]
                      for s, v in sorted(known.items())},
              note='玩家曾阅这些阵营的非公开资料（全知或曾持有）：只记在宿主历史里，不交给任何新会话')
    for i in range(5):
        play = state.read_state(project)
        try:
            state.update_state(project, play['revision'], play['epoch'], 'transition-exposure/' + tid,
                               dict(events=[ev]))
            break
        except RoleError as e:
            if e.code == 'stale_revision' and i < 4:
                continue
            raise
    return dict(out, recorded=True, event=ev['id'])


# 3 主会话 ----------------------------------------------------------------------
def make_main(project, rec, host, side, level):
    """为单方目标建主会话：宿主 create_clean → 逐项核验 → 先记宿主账（verified）→ access.register_main → ready。
    崩溃重试：同一 request_id 由宿主幂等返回同一会话；已核验未登记的直接登记。返回宿主账里的记录。"""
    from roles import access, entry, workers
    who = MAIN + side
    tid = rec['transition_id']

    def slot_of(play):
        s = workers.ledger(play)['slots'].get(who)
        return s if isinstance(s, dict) and s.get('epoch') == play['epoch'] else None

    def put(rec_):
        def fn(play, w):
            w['slots'][who] = dict(rec_, epoch=play['epoch'])
        ledger_update(project, 'main/' + side, fn)

    play = state.read_state(project)
    reg = _sid((play.get('sessions') or {}).get('seats', {}).get(side))
    slot = slot_of(play)
    if slot and slot.get('state') == 'ready' and slot.get('session_id') == reg:
        return slot
    if slot and slot.get('state') == 'verified':
        if reg is None:
            access.register_main(project, slot['session_id'])
        elif reg != slot['session_id']:
            raise StageBlocked('unverified', '{} 的主会话已由别处登记（不是宿主为本迁移建的那一个）：须核对'.format(side))
        put(dict(slot, state='ready', registered=state._now()))
        return slot_of(state.read_state(project))
    if reg is not None:
        raise StageBlocked('unverified', '{} 的主会话已由别处登记，没有宿主核验记录：不能证明是干净的新上下文'.format(side))
    rid = slot.get('request_id') if slot and slot.get('state') in ('creating', 'failed') else None
    rid = rid or 'req-{}-{}-{}'.format(play['epoch'], who, uuid.uuid4().hex[:12])
    put(dict(state='creating', request_id=rid, at=state._now(), transition_id=tid))
    pkt = entry.seat_packet(project, side)           # 尚未登记：宿主为新会话准备本方交接（模型投影）
    req = dict(request_id=rid, game_id=play['game_id'], epoch=play['epoch'], who=who, kind='main', side=side,
               seal=play['startup']['seal'], packet=pkt, digest=workers.digest(pkt))
    try:
        got = host.create_clean(copy.deepcopy(req))
    except Exception as e:          # noqa: BLE001
        put(dict(state='failed', request_id=rid, error=str(e), at=state._now(), transition_id=tid))
        raise StageBlocked('host_failed', '宿主未能为 {} 建立主会话：{}'.format(side, e))
    try:
        if not (isinstance(got, dict) and isinstance(got.get('session_id'), str) and got['session_id'].strip()
                and isinstance(got.get('context'), str) and got['context'].strip() and got.get('handle') is not None):
            raise RoleError('宿主答复缺 session_id、handle 或 context', 'bad_host_reply')
        workers.Workers._unique(state.read_state(project), who, got)
        ack = got.get('ack') or {}
        if ack.get('seal') != req['seal'] or ack.get('digest') != req['digest']:
            raise RoleError('{} 确认领取的启动封存或资料与发给它的不一致'.format(who), 'ack_mismatch')
    except RoleError as e:
        if isinstance(got, dict) and got.get('handle') is not None:
            try:
                host.cancel(got['handle'], '未通过核验：' + str(e))
            except Exception:       # noqa: BLE001
                pass
        put(dict(state='rejected', request_id=None, error=str(e), at=state._now(), transition_id=tid,
                 session_id=isinstance(got, dict) and got.get('session_id') or None))
        raise StageBlocked(e.code or 'not_isolated', str(e))
    done = dict(state='verified', who=who, kind='main', side=side, request_id=rid, session_id=got['session_id'],
                handle=got['handle'], context=got['context'], isolation=level, seal=req['seal'], digest=req['digest'],
                ack=dict(seal=ack['seal'], digest=ack['digest']), created=state._now(), transition_id=tid, sent=[],
                sent_total=0)

    def fn(play, w):
        workers.Workers._unique(play, who, got)        # 提交前按最新 play 再核一次（防并发）
        w['slots'][who] = dict(done, epoch=play['epoch'])
        w['contexts'].append(got['context'])
        w['sessions'].append(got['session_id'])
        w['handles'].append(got['handle'])
    ledger_update(project, 'main-verified/' + side, fn)
    access.register_main(project, got['session_id'])
    put(dict(done, state='ready', registered=state._now()))
    return slot_of(state.read_state(project))


# 4 投递 ------------------------------------------------------------------------
def send_to(project, host, who, slot, mid, body):
    """把一条消息投递给新会话。观察者的协调者 / 分方经  Workers.send；单方主会话直接经宿主 send（信封形状同 Workers）。
    消息 ID 固定（resume-… / pending-…），中断后以同一 ID 重发，收件方可据此去重。"""
    from roles import workers
    if not who.startswith(MAIN):
        d = workers.Workers(project, host).send(who, body, message_id=mid)
        return dict(id=mid, to=who, session_id=d['session_id'], delivery_id=d.get('delivery_id'), at=d['at'],
                    status='delivered')
    play = state.read_state(project)
    side = who[len(MAIN):]
    if _sid((play.get('sessions') or {}).get('seats', {}).get(side)) != slot.get('session_id'):
        raise StageBlocked('stale_session', '{} 的主会话登记已变：不按旧登记投递'.format(side))
    env = dict(id=mid, to=who, session_id=slot['session_id'], epoch=play['epoch'], game_id=play['game_id'],
               at=state._now(), body=copy.deepcopy(body))
    try:
        r = host.send(slot['handle'], env) or {}
    except Exception as e:          # noqa: BLE001
        raise StageBlocked('host_failed', '向 {} 投递失败：{}'.format(who, e))
    return dict(id=mid, to=who, session_id=slot['session_id'], delivery_id=r.get('delivery_id'), at=env['at'],
                status='delivered')


def resume_brief(project, rec, who):
    """一个新会话的续接资料（模型投影）：只含本方的计划版本、读点、预算；协调者只有公共时点、期限与报告槽位。"""
    from roles import entry
    saved, st = rec.get('saved') or {}, rec.get('staging') or {}
    pt = st.get('point') or {}
    seats = (rec.get('plan') or {}).get('seats') or {}
    budget = saved.get('budget') or {}
    body = dict(kind='resume_brief', transition_id=rec['transition_id'], route=rec.get('route'),
                role=rec['after']['role'], epoch=state.read_state(project)['epoch'],
                point={k: pt.get(k) for k in ('snapshot', 'clock', 'event_seq')}, until=budget.get('until'),
                note='迁移后的新会话：只接续本方资料；旧会话的答复、确认与授权不再受理')
    if who == 'coordinator':
        body.update(reports_due=(saved.get('reports') or {}).get('due') or [],
                    halt={k: (budget.get('halt') or {}).get(k) for k in ('status', 'halt', 'resume_by')})
        return entry.for_model(body, project, None)
    side = who[len(MAIN):] if who.startswith(MAIN) else who
    kept = side in (seats.get('kept') or [])
    joined = ((st.get('joined') or {}).get(side) or {})
    body.update(side=side, kept=kept,
                plans=(saved.get('plans') or {}).get(side) or {} if kept else {},
                read_point=((saved.get('read_points') or {}).get('seats') or {}).get(side) if kept else None,
                budget=(budget.get('seats') or {}).get(side) if kept else None,
                joined={k: joined.get(k) for k in ('clock', 'event_seq', 'events', 'memory')} if joined else None)
    return entry.for_model(body, project, side)


def pending_message(project, rec, it):
    """一条待决的重发正文：原问题照存（pending 与 WAIT 字段），投影到应答方视角（对方私有块、宿主路径扣下）。"""
    from roles import entry
    src = next((x for x in (rec.get('saved') or {}).get('pending') or [] if x.get('side') == it['side']), None)
    if src is None:
        raise StageBlocked('pending_missing', '迁移记录里没有 {} 的待决原文'.format(it['side']))
    dest = it['deliver_to'] or ''
    viewer = rec['after'].get('user_side') if dest == 'user' else dest.split(':', 1)[-1]
    body = dict(kind='pending', transition_id=rec['transition_id'], item=it['id'], side=it['side'], actor=it['actor'],
                question=src.get('question'),
                note='迁移前未答的问题，按原语义重发；请在新会话里作答，旧会话的答复不再受理')
    return entry.for_model(body, project, viewer)


# 6 未发报告 ----------------------------------------------------------------------
def reports_left(project, rec):
    """观察者转单方时尚未交付的观察者报告（ reporting.undelivered）。这里只列出、不代发（held）：公开版由宿主以
    reporting.redeliver(..., after_observer=True) 补交给用户，全知版不再交付；目标仍是观察者时不涉及。"""
    saved = rec.get('saved') or {}
    out = dict(due=(saved.get('reports') or {}).get('due') or [], undelivered=[], error=None)
    if rec['before'].get('role') != 'observer' or rec['after']['role'] == 'observer':
        return out
    try:
        from roles import reporting
        out['undelivered'] = [dict({k: x.get(k) for k in ('report_id', 'key', 'audience', 'kind', 'state')},
                                   status='held') for x in reporting.undelivered(project)]
    except Exception as e:          # noqa: BLE001  报告台账读不了：照记，不猜
        out['error'] = str(e)
    if out['undelivered']:
        out['note'] = '观察者报告尚未交付：公开版可由宿主以 reporting.redeliver(..., after_observer=True) 补交，全知版不再交付'
    return out


# 答复受理 ------------------------------------------------------------------------
def answer_ticket(project, transition_id, item_id, caller=None, source=None):
    """重发的待决收到答复时的闸门：只认重发到的那个新会话（caller 经  access.guard，旧会话因代次或登记不符被拒），
    发给用户 / 对方的只认 source={kind:'user'}。通过后给出可交给  player_io.reply 的票据：
      state='ticket'    该方席位已按新配置重新发出这一问（open WAIT 的 pending 与原问题相同），ticket 与
                        PlayerLoop._ticket 同形（id、actor、choice、clock、binding）
      state='model'    该方席位有执行权且这项选择已委托：调度器把原问题作为 MODEL 指令直接发给本席会话，
                        答复走完整循环（instruction 为该指令 ID），不经这里的票据
      state='not_reissued'  原问题仍在席位上，调度器还没重新发问（激活后由调度自己产生，不替席位作答）
      state='changed'   席位上的待决已不是原问题（已办结或换了）：这份答复作废
      state='relay'     原问题所在一方已退出代管：答复转交持有该方的用户 / 对方
    拒绝时抛 RoleError（no_item、not_redelivered、caller_required、stale_session、bad_source 及 guard 的原因码）。"""
    from roles import access
    from model.core import digest
    project = Path(project).resolve()
    rec = migration.read(project, transition_id)
    if rec is None:
        raise RoleError('没有切换 {} 的迁移记录'.format(transition_id), 'no_transition')
    it = next((x for x in (rec.get('rebuild') or {}).get('redeliver') or [] if x.get('id') == item_id), None)
    if it is None:
        raise RoleError('迁移 {} 没有重发过 {}'.format(transition_id, item_id), 'no_item')
    if it.get('status') != 'delivered':
        raise RoleError('{} 还没有重发到新会话（{}）：不受理答复'.format(item_id, it.get('status')), 'not_redelivered')
    dest = it['deliver_to']
    if dest.startswith(MAIN) or dest.startswith('seat:'):
        if caller is None:
            raise RoleError('答复须带宿主签发的 caller', 'caller_required')
        got = access.guard(project, caller, 'query')              # 旧会话：stale_epoch / stale_session
        if got['session_id'] != it.get('session_id'):
            raise RoleError('不是这一问重发到的会话：旧会话或别的会话的答复不受理', 'stale_session')
    elif not (isinstance(source, dict) and source.get('kind') == 'user'):
        raise RoleError('这一问交给了 {}：只收宿主绑定的用户来源'.format(dest), 'bad_source')
    side, after = it['side'], rec['after']
    if side not in after['managed']:
        return dict(state='relay', item=item_id, side=side, actor=it['actor'],
                    to='user' if side == after.get('user_side') else 'external:' + side,
                    text='{} 已退出代管：答复转交持有 {} 的一方'.format(side, side))
    src = next((x for x in (rec.get('saved') or {}).get('pending') or [] if x.get('side') == side), {})
    want = (src.get('question') or {}).get('pending')
    ws, control, overview = session_modules()
    with control.Seat(project, side, 'main') as seat:
        s = plain(seat.open().s)
    if plain(s.get('pending')) != want:
        return dict(state='changed', item=item_id, side=side, text='席位上的待决已不是原问题：这份答复作废')
    ins = s.get('open') or {}
    if ins.get('kind') == 'MODEL' and ins.get('focus') == 'pending':
        return dict(state='model', item=item_id, side=side, instruction=ins['id'],
                    text='{} 有执行权：调度器已把原问题发给本席会话作答，答复走完整循环，不另收'.format(side))
    if ins.get('kind') != 'WAIT' or plain(ins.get('pending')) != want:
        return dict(state='not_reissued', item=item_id, side=side,
                    text='原问题仍在 {} 席位上，调度器还没按新配置重新发问：激活后由调度自己发出'.format(side))
    scope = (s['game'], s['branch'], s['side'], (s.get('links') or {}).get('session'), (s.get('startup') or {}).get('seal'))
    ticket = dict(id=ins['id'], actor=(ins.get('pending') or {}).get('actor') or ins.get('to'), choice=ins.get('choice'),
                  clock=copy.deepcopy(ins['clock']), binding=digest([scope, ins]))
    return dict(state='ticket', item=item_id, side=side, ticket=ticket)



# staged（会话已重建）→ active，登记在 NEXT_STEPS['staged']，run 只在 rebuilt(rec) 为真后调用。进度记在迁移记录的
# activation 里，每步先做后记、且每步本身幂等（重复解冻返回原记录，只解除带本迁移标记的暂停），中途退出后
# resume 从记录续做，不重复：
#   1 角色与代次：play 是本迁移发布的目标角色、代次为原代次 + 1
#   2 激活前复核：play、session.json、真实席位、会话登记与宿主账逐项一致（consistency），state.verify 通过

#   4 解除本迁移加的暂停：rec['paused'] 里 ours=True 的（含新装配席位那条 joined=True）；sealed=True 的随库封存，
#     跳过；别人（玩家）加的暂停照留；受管席位上残留的本迁移标记一并解除
#   5 激活后复核：同 2，另核提交账已解冻、fence 是新代次、受管席位上没有本迁移的暂停
#   6 advance 到 active（status=done，只此一次），记下前后版本与遗留事项
# 失败处理：staged 之前失败可 abort 完全复原；staged 起已换代（已发生的动作不回滚），任何一步缺证据都停在
# blocked（step=active），排除后 resume 续做；同一 transition_id 重试只返回同一份完成记录。
ACTIVE_HOW = '排除后 resume(project, transition_id, host=…) 续做；已换代，不能放弃，已发生的动作不回滚'


def activation_note(project, tid, **fields):
    """把激活进度并入记录的 activation。返回合并后的 activation。"""
    def go(rec):
        a = rec.setdefault('activation', {})
        a.update(plain(fields))
        return plain(a)
    return migration.mutate(project, tid, go)


def consistency(project, rec, after_thaw=False):
    """迁移后的逐项核对。返回 (problems, facts)：problems 为不符说明（空表示一致），facts 为核对到的现值摘要。
    项目：play 角色 / 阵营 / 代次；state.verify（play、session、真实席位与实权）；session.json 各席 control；
    受管席位都已装配；退出方没有残留私有库、封存完好；会话登记与宿主账（本代次 ready、标识一致）；
    after_thaw 时另核提交账已解冻、fence 为新代次、受管席位上没有本迁移的暂停。只读。"""
    from roles import commit, workers
    ws = session_modules()[0]
    tid, after = rec['transition_id'], rec['after']
    target = rec.get('target') or {}
    want_epoch = (rec['before'].get('epoch') or 0) + 1
    bad = []
    play = state.read_state(project)
    got = (play.get('role'), play.get('side'), play.get('epoch'))
    if got != (target.get('role'), target.get('side'), want_epoch):
        bad.append('play 的角色 / 阵营 / 代次为 {}，应为 {}'.format(got, (target.get('role'), target.get('side'), want_epoch)))
    try:
        v = state.verify(project)
    except RoleError as e:
        v = None
        bad.append('state.verify 未通过：{}'.format(e))
    seats = sorted((v or {}).get('seats') or {})
    if v is not None:
        if seats != sorted(after['managed']):
            bad.append('真实受管席位为 {}，应为 {}'.format(seats, sorted(after['managed'])))
        for s in after['managed']:
            if not ((v['seats'].get(s) or {}).get('assembled')):
                bad.append('{} 的席位没有装配'.format(s))
    sess = ws.load(project)
    controls = {s: ((sess.get('seats') or {}).get(s) or {}).get('control') for s in rec['sides']}
    for s in rec['sides']:
        want = 'harness' if s in after['managed'] else 'opponent'
        if controls[s] != want:
            bad.append('session.json 里 {} 的 control 为 {}，应为 {}'.format(s, controls[s], want))
    for s in (rec.get('plan') or {}).get('seats', {}).get('exited') or []:
        if s in after['managed']:
            continue
        if ws.layout(project, dict(sess, seats=dict(sess['seats'], **{s: dict(control='harness')})), s,
                     'main')['run'].is_file():
            bad.append('退出代管的 {} 仍有本机私有库'.format(s))
        if check_sealed(project, s)[1]:
            bad.append('{} 的封存库不完好'.format(s))
    regs = play.get('sessions') or {}
    rb = (rec.get('rebuild') or {}).get('sessions') or {}
    w = workers.ledger(play)
    for who in new_places(after):
        sid = (rb.get(who) or {}).get('session_id')
        if who == 'coordinator':
            reg = _sid(regs.get('coordinator'))
        else:
            reg = _sid((regs.get('seats') or {}).get(who[len(MAIN):] if who.startswith(MAIN) else who))
        slot = w['slots'].get(who) or {}
        if not sid or reg != sid:
            bad.append('{} 的会话登记 {} 与重建的新会话 {} 不符'.format(who, reg, sid))
        if slot.get('epoch') != play.get('epoch') or slot.get('state') != 'ready' or slot.get('session_id') != sid:
            bad.append('{} 在宿主账里不是本代次已就绪的新会话'.format(who))
    stray = sorted(set((regs.get('seats') or {})) - set(after['managed']))
    if stray:
        bad.append('会话登记里还有非受管方 {}'.format('、'.join(stray)))
    led = commit.read_ledger(project)
    fz = led.get('freeze')
    paused = {}
    if after_thaw:
        if fz:
            bad.append('提交账仍冻结（{}）'.format(fz.get('transition_id')))
        if led.get('fence') != play.get('epoch'):
            bad.append('提交账围栏 fence 为 {}，应为新代次 {}'.format(led.get('fence'), play.get('epoch')))
        rt = runtime_mod()
        for s, p in harness_seats(project, rec['sides'])[1]:
            cur = rt.Book(p['run']).paused()
            paused[s] = (cur or {}).get('reason')
            if cur and str(cur.get('reason') or '').startswith(pause_tag(tid)):
                bad.append('{} 仍有本迁移加的暂停'.format(s))
    elif not fz or fz.get('transition_id') != tid:
        bad.append('提交账不在本迁移的冻结中（{}）'.format((fz or {}).get('transition_id')))
    facts = dict(play=dict(role=got[0], side=got[1], epoch=got[2], revision=play.get('revision'),
                           permission=play.get('permission')),
                 session=dict(revision=sess.get('revision'), controls=controls), seats=seats,
                 sessions={who: (rb.get(who) or {}).get('session_id') for who in new_places(after)},
                 commit=dict(frozen=bool(fz), fence=led.get('fence')), paused=paused)
    return bad, facts


def activate(project, rec, inject):
    """NEXT_STEPS['staged']：解冻、解除暂停、复核、生效。做成 → active（status=done）；缺证据 → blocked（step=active）。"""
    tid = rec['transition_id']
    ws = session_modules()[0]
    try:
        _activate(Path(project).resolve(), rec)
    except StageBlocked as e:
        migration.block(project, tid, 'active', e.code, e.text, items=e.items, how=ACTIVE_HOW)
    except RoleError as e:
        migration.block(project, tid, 'active', e.code or 'activate_failed', str(e), items=e.problems or [str(e)],
                        how=ACTIVE_HOW)
    except ws.SessionError as e:
        migration.block(project, tid, 'active', e.code or 'activate_failed', str(e), items=[str(e)], how=ACTIVE_HOW)


def _activate(project, rec):
    tid, after = rec['transition_id'], rec['after']
    if not rebuilt(rec):
        raise StageBlocked('not_rebuilt', '会话尚未重建：不能激活')
    act = rec.get('activation') or {}
    if not act:
        act = activation_note(project, tid, started=migration.now())

    # 1 + 2 激活前复核（解冻之前：不一致就不放开提交）
    if not act.get('thawed') and not act.get('checked'):
        bad, facts = consistency(project, rec, after_thaw=False)
        if bad:
            raise StageBlocked('verify_failed', '激活前复核未通过：' + '；'.join(bad), bad)
        act = activation_note(project, tid, checked=migration.now(), before_thaw=facts)

    # 3 解冻
    if not act.get('thawed'):
        try:
            t = commit_mod().thaw(project, tid)
        except RoleError as e:
            raise StageBlocked(e.code or 'thaw_failed', '解冻提交账失败：' + str(e))
        epoch = state.read_state(project)['epoch']
        if t.get('fence') != epoch:
            raise StageBlocked('fence_mismatch', '解冻后的围栏 fence 为 {}，不是新代次 {}'.format(t.get('fence'), epoch))
        act = activation_note(project, tid, thawed=dict(at=t.get('thawed'), fence=t.get('fence'),
                                                        duplicate=bool(t.get('duplicate'))))

    # 4 解除本迁移加的暂停
    if act.get('released') is None:
        ws = session_modules()[0]
        rt = runtime_mod()
        tag = pause_tag(tid)
        sess = ws.load(project)
        entries = {x['side']: x for x in rec.get('paused') or []}
        released, kept, skipped = [], [], []
        for s in rec['sides']:
            x = entries.get(s)
            if x is not None and x.get('sealed'):
                skipped.append(dict(side=s, why='退出代管：暂停文件已随私有库封存'))
                continue
            if s not in after['managed']:
                continue
            p = ws.layout(project, sess, s, 'main')
            if not p['run'].is_file():
                raise StageBlocked('seat_missing', '{} 的席位运行库不在：不能解除暂停'.format(s))
            book = rt.Book(p['run'])
            cur = book.paused()
            if cur and str(cur.get('reason') or '').startswith(tag):
                book.unpause()
                released.append(s)
            elif cur:
                kept.append(dict(side=s, reason=cur.get('reason')))       # 别人（玩家）加的暂停：照留
            elif x is not None and x.get('ours'):
                released.append(s)                                         # 上次已解除、还没来得及记
        act = activation_note(project, tid, released=released, kept_paused=kept, skipped=skipped)

    # 5 激活后复核
    bad, facts = consistency(project, rec, after_thaw=True)
    if bad:
        raise StageBlocked('verify_failed', '激活后复核未通过：' + '；'.join(bad), bad)

    # 6 生效（只此一次：advance 到 active 后记录了结，重试只返回原记录）
    followups = []
    reports = (rec.get('rebuild') or {}).get('reports') or {}
    if reports.get('undelivered'):
        followups.append(dict(code='observer_reports_held', items=reports['undelivered'],
                              text='观察者报告尚未交付：公开版由宿主以 reporting.redeliver(project, send, lookup, '
                                   'after_observer=True) 直接补交给用户；全知版在非观察者模式下不交付'))
    if reports.get('error'):
        followups.append(dict(code='observer_reports_unknown', text='报告台账读不了：' + str(reports['error'])))
    vr = (rec.get('staging') or {}).get('view_reset')
    final = dict(act, versions=dict(before=dict(revision=rec['before'].get('revision'), epoch=rec['before'].get('epoch'),
                                                session_revision=rec['before'].get('session_revision')),
                                    after=dict(revision=facts['play']['revision'], epoch=facts['play']['epoch'],
                                               session_revision=facts['session']['revision'])),
                 after_thaw=facts, view_reset=vr, followups=followups, done=migration.now())
    migration.advance(project, tid, 'active', '已解冻、解除暂停并复核一致：按新角色恢复', activation=final)


NEXT_STEPS['staged'] = activate
