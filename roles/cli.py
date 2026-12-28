"""角色入口的命令行。输出 UTF-8 JSON；失败时 stderr 给 {"error", "code", "problems"}，退出码 2。

本命令行只解析参数、调用受信任入口（roles.entry 及其转交的 / ），自己不判定身份和授权：
  - 会话身份一律由宿主登记换取：--session 会话标识 → roles.access.issue（没登记就拒绝），不收报文自报的角色或权限；
  - 宿主能力一律来自 --host 模块:函数 指定的可信宿主适配器工厂（模块文件须在本工程目录内）。request 和 request-* 不给时
    用正式适配器 roles.integration.scoped_adapter:open_host，switch 和 resume --transition-id 不给时用正式会话宿主
    roles.integration.session_host:open_host（没有配置会话隔离时不能用，照样报 host_missing），其他子命令没有缺省宿主；
    缺了什么在调用任何入口之前一次列全（host_missing / host_callback_missing），不写任何文件；
  - grant-standing / revoke-standing / clear-plan-only / overwrite-save 是用户本人的操作，只能在用户明说之后由宿主或用户运行；带 --session（模型会话）即拒绝；
  - 命令行布尔值（--seat-session、--clean-session、--omniscient）只是查询或请求，不能当作授权或隔离证明；
  - 本命令行不启动任何外部程序（VASSAL、java、模型），也不联网。

子命令（旧的照旧可用）：
  选择说明 roles [项目]            角色枚举与各角色的职责、可做与不可做、停点和入口；给项目时另核封存并列出阵营
  进入     enter 项目 角色 ...      未封存（启动未完成）拒绝
           enter ... --turn T --sop N [--first 阵营]   中途入场：给出当前时点（启动包绑定的存档就是当前盘面），不要求
           此前历史；--turn 与 --sop 须同时给，节点归先后手时还须给 --first；都不给则取启动包登记的入场时点，
           启动包没有登记才从剧本开局点进场；给了而与启动包不符即拒绝。没能接进席位的天气、待决等列在 unapplied
  只读     brief / permit / stops / seat
  运行续推 run 项目 --session S --host m:f        经 entry.run_seat 驱动本方席位到下一个停点（宿主给回调）
  局部请求 request 项目 请求.json --session S --host m:f   主导者、对弈者的主会话，观察者的分方会话，或它们的子任务（entry.local_request）
  请求准备 request-batch 项目 编号 批次.json    保存用户要执行的那一批 {item, batch[, report]}，只保存，不算核过
  （同下） request-draft 项目 编号 草稿.json    保存用户要发布的计划答复 {proposal[, candidate][, watch][, cache_review]}，
           接了方向台的 L3 是 {reply: 方向台答复全文}，一份覆盖全部方向
           request-grant 项目 编号 --reason 用户原话 [--grant-id 编号] [--token 口令] [--overwrite-save 存档]   用户批准上面存的那一份，只用一次
  请求续办 request-status 项目 编号        查进度，只读：停因、能收哪种答复（pending.options / accepts）、取消要用的 rev
  （都要    request-answer 项目 编号 裁决.json    用户对上报的裁决 {decision, text[, wake][, amendment]}
  --session request-record 项目 编号        补证：按现行计划重新核证原上报
  与 --host） request-plan 项目 编号 计划.json    用户交回自己制定的计划
           request-verdict 项目 编号 定论.json [--token 口令]   用户对核不清的正式效果下结论 {conclusion, basis[, receipt]}
           request-decline 项目 编号 --text 用户原话   用户不答这次待办，请求继续等
           request-repair 项目 编号 [--drop-child]   模型答复不能采用时重问（或放弃下级），随即接着办
           request-sync 项目 [编号]         把记忆库、方向台同步进调度器；给了编号就接着办这个请求
           request-close 项目 编号          执行已有结论而后续步骤没做完时收尾
           request-cancel 项目 编号 --expected-rev N --reason 原因
  委托     request-delegate 项目 委托编号 委托.json      主会话把执行交给自己的子任务 {task_id, reason[, actions][, items][, batch]
  （同上）   [, count][, until][, redelegate]}，各项含义见 roles/delegation.py
           request-designate 项目 委托编号 委托.json --reason 用户原话 [--token 口令]   玩家直接指定子任务。文件同上，不写 reason
           request-undelegate 项目 委托编号 --reason 原因 [--token 口令]   撤销，收回已签的授权，释放还没有动用执行器的占用
           request-delegations 项目          列出本会话看得到的委托，只读
  放入事项 request-item 项目 [事项.json]     不跑完整循环，把事项正式放进席位并推进到有事项可办即停。文件 {items[, facts][, directions]}，
  （同上）   作为本节点的清点交调度器受理，items 只写 id、level、kind、lineage、sop、watch、priority 等，不收批次和状态。
             不给文件只往前推进。不问模型、不发布、不落子、不推进时点。停在 state：ready 可办，waiting 见 next，full_loop 须由完整循环办
             --waive 计划键（可重复）   用户决定这份计划暂不制定；--start-ok 用户确认起点存档就是当前盘面。都须 --reason 用户原话 [--token]
  天气     confirm-weather 项目 天气.json --session S --reason 用户原话   入场后登记用户对本回合天气的确认 {区: {ground, flight}}，
           盘面投影据此补齐，来源标为用户声明。只收主会话，观察者局收协调者。见 roles/integration/weather_book.py
  主会话   register-main 项目 会话标识 [--replace-reason 原因]   登记对弈者、主导者的主会话，只能由宿主或用户运行。换会话须写原因，旧的随即失效
  视角     view 项目 --session S [--omniscient --host m:f | --public] 观察者视角；全知须宿主给出玩家本人的授权，
           --public 切回公开（只收窄，不需授权）
  执行权   grant-standing 项目 --reason 用户原话 [--grant-id 编号] [--side 阵营] [--token 玩家口令] [--overwrite-save 存档]   授予主导者长期执行权
           revoke-standing 项目 --reason 用户原话 [--token 玩家口令]   取消长期执行权
           clear-plan-only 项目 --reason 用户原话 [--token 玩家口令]   取消“仅规划”的明确选择（进场 --permission plan_only、
           切换 --revoke-execute 等），席位按角色规则恢复执行权；不取消则换角色换边都保持
  存档     落子结果默认另存副本，不改用户的存档。最新盘面在哪份文件见 brief、request-status 的 latest_save 和执行结果的 values.save
           overwrite-save 项目 存档 --reason 用户原话 [--token 玩家口令] [--now]   用户指定：此后每次落子另写到这份存档，--now 只写此刻一次。
             覆盖前原件留底；指定之后用户又改过的不覆盖；启动包封存的初设存档不能指定。--off 代替存档则停止
           只对一个请求：request-grant ... --overwrite-save 存档；随长期执行权：grant-standing ... --overwrite-save 存档
  手工走子 manual-check 项目 --session S [--save 存档]   只读：盘面是否已在写入入口之外走动（用户自己走子并存盘等），变了什么，还缺哪些决定
           manual-register 项目 --session S [--save 存档] [--turn T] [--sop N] [--first 阵营] [--pending keep|done]
             把这段走子接回本局：登记为执行账的手工段（来源 player，未复核），记忆库、调度器、共同盘面随之移到新盘面。不需授权。
             重复运行只补没做完的，没有变化时不写。下面三项会丢东西，只在用户明说后给，并用 --reason 写下原话：
             --take-board     盘面是从更早处分叉的，或判定不了先后，仍以它为准
             --drop-batches   作废还没有落子的批次和决定，按新盘面重新决定
             --restore-start  启动时封存的初设存档被覆盖了：把当前盘面另存在旁边，原处放回封存时的那一份
           manual-discard 项目 --session S --reason 用户原话 [--save 存档] [--restore-start]   放弃手工改动，回到执行账终点
  切换     switch 项目 角色 [--side] [--preview] [--revoke-execute] [--transition-id] [--expected-revision] [--host m:f]
  恢复     resume 项目 [--session S] [--transition-id T --host m:f]
  观察者   register 项目 位置 会话标识 [--seal] [--session S]    手工登记（legacy）
           next / due 项目 [--session S]；report 项目 槽位key --session S；status 项目 [--session S]

观察者子命令的身份：--session 须是本局登记的协调者会话（access.issue → access.guard，动作 register / next 为
dispatch，due / report 为 report，status 为 query）；分方会话一律拒绝。会话经会话宿主（roles.workers）建过的对局：
  register 不收手工登记（hosted_sessions）；next / due / report 没有合格的 --session 即拒绝（caller_required），
  report 只收槽位 key，事实取自共同盘面（Observer.report → dispatch.publish_slot），自填事实文件拒绝（legacy_facts）。
全部手工登记的对局（legacy）：输出带 legacy=true，只供查看，不能据此派发；next / due 可不带 --session；协调者的
  首次登记没有可核的身份，可不带，此后的 register 与 report 必须带；report 收自填事实的 JSON 文件（.json）。
status 不带 --session 时照旧可读，但不列会话标识；宿主建过会话的对局另不给 next / due。

宿主适配器：工厂调用方式为 函数(项目目录)，返回对象；各子命令按下表取其属性（缺必需项即拒绝）：
  switch / resume --transition-id   必需 session_host（roles.workers.SessionHost 实现）；可选 deliver(消息)、recover_fn
  run                               必需 seat_callbacks(caller) → roles.player.SEAT_KEYS 的字典（host、context、respond……）
  request、request-*                必需 director_host（ director_request 的宿主）。roles.scoped_host:open_host 和用
                                    roles.scoped_host.factory 做的工厂可以直接用
  view --omniscient                 必需 grant(project, caller) → 玩家本人 by=user 的授权（由  核验）

request-* 的约定（与 loop/cli.py scoped-* 相同）
  编号是 request 请求里的 request_id。kind=query 的 request 当场办完、不留进度，request-* 查不到它。
  JSON 文件写 - 为标准输入。标准输出只有一份 JSON，日志在标准错误。退出码见 request-* 各自的 --help。
  裁决、计划、放弃、定论、批准都是用户的话，只能在主会话的用户明说之后运行。会话须是 --session 登记的主会话，且与宿主的席位相同；
  request、request-status 等可以给观察者的分方会话或子任务的会话：宿主工厂带 takes_session 标记时（roles.scoped_host 的都带），
  按 --session 打开那个会话自己的宿主，换成别的会话的宿主仍报 caller_mismatch。
  JSON 里没有身份、授权、“我是真人”之类的字段，多写即拒绝。
  批准（request-grant）、request-designate、协调者对话里的 request-undelegate 与 grant-standing 同一口径：用户原话，席位配置了玩家
  口令的另须 --token 相符（错误码 token），没有配置的只凭原话。定论（request-verdict）另须宿主的 vouch 核实是真人，宿主没有给出时
  一律拒绝（user_unconfirmed）。--token 只用来核对，不保存。
  主导者席位是 plan_only（逐次授权）时，续接自动经 roles.director.director_resume 开单次执行窗口，不需要另给参数。
  执行一批：request-batch 保存 → 授权 → request（kind=execute_one，编号相同）。授权二选一：request-grant 签一张单次授权，请求里
  的 grant_id 填它返回的编号；或 grant-standing 给过长期执行权，请求不带 grant_id。批次内容、报价、额度在 request 时才核，
  文件里不收“已核验”“已授权”和额度。同一编号不能换内容（draft_conflict），改了就用新编号。
  对弈者主会话、观察者分方会话默认就有执行权：request-batch 保存后直接 request，不带 grant_id，也不用 request-grant。用 run 走完整
  循环时，局部请求手里的那一批不会再执行一次。协调者没有执行权。
子任务（主会话派出、已由宿主登记的会话）
  默认不能执行，request-batch、request-draft 和执行类的 request 都报 delegation_missing。request-delegate（主会话）或
  request-designate（玩家）之后，用子任务自己的 --session 办，编号不能与主会话的相同。报文里写委托编号没有用，只看登记。
  request-designate 是玩家的话，核法与批准相同。观察者局里玩家在协调者的对话里说：--session 给协调者会话，
  它只能用 request-designate、request-undelegate、request-delegations。
  主导者的子任务另须用户的授权：长期执行权，或对这个编号的 request-grant（请求里带它返回的 grant_id）。
部署方要提供什么
  缺省的 roles.integration.scoped_adapter:open_host 都接好了，配置见 roles/integration/README.md。以下是另写工厂时要知道的。
  roles.scoped_host:open_host 只用本局登记的数据包、执行账和计划（见 roles/scoped_host.py 开头）。没有登记处的有：
  respond（模型通道）缺了停在 model_transport_missing，recall 缺了超时的答复取不回，checks 的 cost（报价）缺了停在 check_missing，
  vouch 缺了不收定论。照 roles/integration/scoped_adapter_example.py 写一个工厂给出它们。
"""
import argparse
import contextlib
import importlib
import importlib.util
import json
import sys
import traceback
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))
from roles import entry                     # noqa: E402
from roles.entry import RoleError           # noqa: E402
from roles.observer import Observer, host_made   # noqa: E402

# 各子命令向宿主适配器取的能力：(必需, 可选)
ADAPTER = dict(
    switch=(('session_host',), ('deliver', 'recover_fn')),
    resume=(('session_host',), ('deliver', 'recover_fn')),
    run=(('seat_callbacks',), ()),
    request=(('director_host',), ()),
    view=(('grant',), ()))
LOCAL = ('request-batch', 'request-draft', 'request-grant', 'request-status', 'request-answer', 'request-record', 'request-plan', 'request-verdict', 'request-decline',
         'request-repair', 'request-sync', 'request-close', 'request-cancel', 'request-delegate', 'request-designate',
         'request-undelegate', 'request-delegations', 'request-item')
SPOKEN = ('request-designate', 'request-undelegate', 'request-delegations')     # 观察者的协调者会话也能用
ADAPTER.update((k, ADAPTER['request']) for k in LOCAL)
# 参数、文件、宿主写法的错误：还没有碰到请求
BAD_INPUTS = ('bad_argument', 'bad_input', 'bad_json', 'input_unreadable', 'caller_required', 'host_missing', 'host_callback_missing',
              'host_untrusted', 'bad_host', 'bad_format', 'bad_resume', 'bad_delegation', 'bad_grant', 'bad_items', 'bad_target')
LOCAL_HELP = """
标准输出只有一份 JSON：
  answer、record、plan、verdict、decline、repair、cancel   请求的结果，停因在 status 和 reason。sync 给了编号时同此
  status   {request_id, rev, usage, pending, result[, latest_save]}
  item     {state: ready|waiting|full_loop, ready: [可办的事项], items: {事项: 状态}, clock[, next]}
  batch、draft   {request_id, saved: true}   grant   {request_id, grant_id, items, operation, caps}
  close    {request_id, answer}，还没做完的列在 answer.unresolved
  delegate、designate   {delegation: 登记的委托}   delegations   {delegations: [...]}
  undelegate   {revoked: [委托编号], requests: [{request_id, grant_id, state}]}，state 为 running 的正在执行或结果未核清，不会释放
  sync     没给编号时 {synced: true}
  没有得到以上内容   {"error": {"code", "path", "status", "why"}}

退出码（同 loop/cli.py scoped-*）
  0 completed，或 batch、draft、grant、status、close、sync 办成   10 waiting   11 held   12 limit   13 stale   14 rejected   15 unclear   16 cancelled
  2 参数、JSON 或宿主工厂的写法不合格   21 宿主中途出错，先用 request-status 查看
"""
LOCAL_HOST = 'roles.integration.scoped_adapter:open_host'          # request、request-* 不给 --host 时用
SESSION_HOST = 'roles.integration.session_host:open_host'          # switch、resume --transition-id 不给 --host 时用
HOST_HINT = '--host 模块:函数（工程目录内的可信宿主适配器工厂，函数(项目目录) 返回带 {} 的对象）'


class Parser(argparse.ArgumentParser):
    """参数错误不直接退出：抛 RoleError(code='bad_argument')，消息带子命令名和出错的参数。"""

    def error(self, message):
        raise RoleError('参数错误（{}）：{}'.format(self.prog, message), 'bad_argument', [message])


def _missing(code, why, problems):
    raise RoleError(why, code, list(problems))


def host_factory(name):
    """取得宿主适配器工厂。逐级核对模块位置，核过才导入，工程目录以外的代码不会被执行。"""
    module, _, attr = (name or '').partition(':')
    parts = module.split('.')
    if not all(x.isidentifier() for x in parts + [attr]):
        _missing('bad_host', '--host 的写法为 模块:函数', ['--host ' + str(name)])
    loaded = None
    for n in range(1, len(parts) + 1):
        try:
            spec = importlib.util.find_spec('.'.join(parts[:n]))
        except (ImportError, ValueError):
            spec = None
        if spec is None:
            _missing('bad_host', '找不到宿主模块 ' + '.'.join(parts[:n]), ['--host ' + name])
        places = [spec.origin] if spec.has_location else list(spec.submodule_search_locations or [])
        if not places or any(ROOT not in Path(x).resolve().parents for x in places):
            _missing('host_untrusted', '宿主模块不在工程目录内：' + spec.name, ['--host ' + name])
        loaded = importlib.import_module(spec.name)
    fn = getattr(loaded, attr, None)
    if not callable(fn):
        _missing('bad_host', '宿主模块里没有函数 ' + attr, ['--host ' + name])
    return fn


def session_gap(project):
    """缺省的会话宿主现在不能用的原因，能用时为 None。"""
    from roles.integration import session_host
    return session_host.gap(project)


def needs(a, cmd, session=False, host=False):
    """调用入口前一次核清缺项：会话身份（--session）与宿主适配器的必需能力。返回 (caller, 能力字典)。
    缺任何一项都在调用入口、写任何文件之前拒绝；code 取第一项缺失的类别，problems 列全。"""
    lack = []
    if session and not a.session:
        lack.append(('caller_required', '--session 会话标识（须已在宿主登记，CLI 经 roles.access.issue 换取身份）'))
    required, optional = ADAPTER.get(cmd, ((), ()))
    if host and a.host is None and 'director_host' in required:
        a.host = LOCAL_HOST
    if host and a.host is None and 'session_host' in required:
        why = session_gap(a.project)
        if why:
            lack.append(('host_missing', 'session_host：缺省的 {} 现在不能用（{}），或用 {}'.format(
                SESSION_HOST, why, HOST_HINT.format('、'.join(required)))))
        else:
            a.host = SESSION_HOST
    elif host and not a.host:
        lack.append(('host_missing', HOST_HINT.format('、'.join(required))))
    if lack:
        _missing(lack[0][0], '{} 缺少：{}'.format(cmd, '；'.join(t for c, t in lack)), [t for c, t in lack])
    caller = entry.issue(a.project, a.session) if a.session else None
    got = {}
    if host:
        make, whose = host_factory(a.host), getattr(a, 'open_as', None) or a.session
        project = Path(a.project).resolve()
        adapter = make(project, whose) if 'director_host' in required and getattr(make, 'takes_session', False) else make(project)
        absent = [k for k in required if getattr(adapter, k, None) is None]
        if absent:
            _missing('host_callback_missing', '宿主适配器缺能力：' + '、'.join('adapter.' + k for k in absent),
                     ['adapter.' + k for k in absent])
        got = {k: getattr(adapter, k, None) for k in required + optional}
    return caller, got


def _guard(a, caller, action):
    """按登记核一次身份与动作（access.guard），拒绝消息去宿主路径。"""
    with entry.model_facing(a.project):
        return entry.guard(a.project, caller, action)


def role_choices(project=None):
    """选择说明：角色枚举（roles.json）与各角色说明。给项目时先核启动交接包已封存（未封存拒绝），另列阵营与现状。"""
    roles = {}
    for name, r in entry.ROLES['roles'].items():
        card = entry.role_card(name)
        roles[name] = dict(card, user=r.get('user'), seats=r.get('seats'),
                           enter='roles/cli.py enter 项目 {}{}'.format(name, '' if name == 'observer' else ' --side 阵营'))
    out = dict(schema='ocs.play.choices/1', roles=roles, switch=entry.ROLES.get('switch', {}).get('note'),
               note='进入后换角色用 switch（先 --preview）；续接用 resume。')
    if project is None:
        return out
    project = Path(project).resolve()
    with entry.model_facing(project):
        pack = entry.package(project)
        out.update(sides=pack.sides(), chosen=None)
        if entry.play_file(project).exists():
            play = entry.current(project)
            out['chosen'] = dict(role=play['role'], side=play['side'], epoch=play['epoch'])
        return entry.for_model(out, project, None)


def enter_start(a):
    """--turn、--sop、--first 合成 entry.enter 的 start；都不给时为 None（入口取启动包登记的入场时点，没有登记就是剧本开局点）。节点归属与先手由入口核。"""
    if a.turn is None and a.sop is None and a.first is None:
        return None
    lack = [n for n, v in (('--turn', a.turn), ('--sop', a.sop)) if v is None]
    if lack:
        _missing('bad_argument', '中途入场须同时给出 --turn 与 --sop，缺少：' + '、'.join(lack), lack)
    return dict(turn=a.turn, sop=a.sop, first=a.first)


def stops(project):
    """停点：本角色的停点规则、约定的期限（until）、 终止记录、未了结的切换。只读。"""
    with entry.model_facing(project):
        play = entry.current(project)
        card = entry.role_card(play['role'])
        out = dict(role=play['role'], side=play['side'], until=play.get('until'), stops=card['stops'],
                   halt=entry.halt_state(project), transition=entry._open_transition(project))
        return entry.for_model(out, project, play['side'])


def switch(a):
    req_args = (a.project, a.role, a.side, a.clean_session, a.reason, a.transition_id, a.expected_revision)
    revoke = a.revoke_execute
    if a.preview:

        with entry.model_facing(a.project):
            from roles import transition
            pv = transition.preview(a.project, entry.switch_request(*req_args, revoke_execute=revoke))
            return entry.for_model(pv, a.project, None)
    caller, got = needs(a, 'switch', host=True)
    return entry.switch(*req_args, host=got['session_host'], deliver=got['deliver'], caller=caller,
                        recover_fn=got['recover_fn'], revoke_execute=revoke)


def standing(a):
    """长期执行权的授予与取消、仅规划选择的取消。只收用户：给了 --session（哪怕是空的）就当作会话来提，拒绝。"""
    if a.session is not None:
        _missing('not_user', a.cmd + ' 只能由用户本人提出，不收会话身份', ['--session'])
    if a.cmd == 'revoke-standing':
        return entry.revoke_standing(a.project, by='user', reason=a.reason, token=a.token)
    if a.cmd == 'clear-plan-only':
        return entry.clear_plan_only(a.project, by='user', reason=a.reason, token=a.token)
    if a.cmd == 'overwrite-save':
        return entry.overwrite_save(a.project, a.save, by='user', reason=a.reason, token=a.token, now=a.now, off=a.off)
    grant = dict(grant_id=a.grant_id or 'cli-' + uuid.uuid4().hex, by='user', reason=a.reason)
    if a.side is not None:
        grant['side'] = a.side
    return entry.grant_standing(a.project, grant, token=a.token, overwrite_save=a.overwrite_save)


def resume(a):
    if a.transition_id is None or a.host is None and session_gap(a.project):

        caller, _ = needs(a, 'resume')
        return entry.resume_role(a.project, caller, a.transition_id)
    caller, got = needs(a, 'resume', host=True)
    with entry.model_facing(a.project):
        from roles import transition
        moved = transition.resume(a.project, a.transition_id, caller=caller, recover_fn=got['recover_fn'],
                                  host=got['session_host'], deliver=got['deliver'])
    out = entry.resume_role(a.project, caller)
    out['transition'] = entry.for_model(moved, a.project, None if caller is None else caller.get('side'))
    return out


def view(a):
    if a.public:
        if a.omniscient:
            _missing('bad_argument', '--public 与 --omniscient 只能给一个', ['--public', '--omniscient'])
        caller, _ = needs(a, 'view', session=True)
        return entry.public_view(a.project, caller, '命令行切回公开')     # 只收协调者；只收窄，不需玩家授权
    if not a.omniscient:
        caller, _ = needs(a, 'view', session=True)
        return entry.omniscient_view(a.project, caller)
    caller, got = needs(a, 'view', session=True, host=True)
    _guard(a, caller, 'omniscient_view')                  # 先核身份再请宿主取授权：无权的会话不去打扰玩家

    return entry.omniscient_view(a.project, caller, got['grant'](Path(a.project).resolve(), caller))


def manual_moves(a):
    """手工走子的查看、登记和放弃。身份由 --session 换取，来源恒为 player，都不收自报。"""
    caller, _ = needs(a, a.cmd, session=True)
    if a.cmd == 'manual-discard':
        return entry.manual_discard(a.project, caller, a.reason, save=a.save, restore_start=a.restore_start, token=a.token)
    given = dict(save=a.save, turn=a.turn, sop=a.sop, first=a.first, pending=a.pending)
    if a.cmd == 'manual-check':
        return entry.manual_check(a.project, caller, **given)
    return entry.manual_register(a.project, caller, take_board=a.take_board, drop_batches=a.drop_batches,
                                 restore_start=a.restore_start, reason=a.reason, token=a.token, **given)


# 局部请求的续办 ---------------------------------------------------------------
def _own_host(a):
    """登记的会话与宿主的席位须是同一个。返回 (caller, 宿主)。"""
    if a.session and a.cmd in SPOKEN:
        caller = entry.issue(a.project, a.session)
        if caller['kind'] == 'coordinator':
            return caller, _seat_host(a, caller)
    caller, got = needs(a, a.cmd, session=True, host=True)
    host = got['director_host']
    from roles import director
    own = host.scoped_source(None)['caller']
    wrong = [k for k in director.IDENTITY if own.get(k) != caller.get(k)]
    if wrong:
        _missing('caller_mismatch', '--session 的会话不是这个宿主的席位：' + '、'.join(wrong), wrong)
    return caller, host


def _seat_host(a, caller):
    """观察者的协调者会话转达玩家的话：打开那个子任务所属席位的宿主。只列出委托时不需要宿主。"""
    if a.cmd == 'request-delegations':
        return None
    play = entry.read_state(a.project)
    if a.cmd == 'request-designate':
        a.given = read_json(a.body, '委托文件')
        task = a.given.get('task_id') if isinstance(a.given, dict) else None
        side = ((play['sessions'].get('children') or {}).get(task) or {}).get('side')
    else:
        side = ((play.get('delegations') or {}).get(a.request_id) or {}).get('side')
    if side is None:
        _missing('unregistered', '找不到这个子任务或委托所属的席位', [a.cmd])
    a.open_as = play['sessions']['seats'][side]['id']
    return needs(a, a.cmd, session=True, host=True)[1]['director_host']


def _delegation(a, caller, host):
    """request-delegate、request-designate、request-undelegate、request-delegations。"""
    from roles import delegation
    if a.cmd == 'request-delegations':
        return dict(delegations=delegation.listing(a.project, caller))
    if getattr(a, 'token', None) is not None:
        _ask_host(host, 'use_token', a.token)
    spoken = caller['kind'] == 'coordinator'
    if a.cmd == 'request-undelegate':
        return _ask_host(host, 'undelegate', a.request_id, a.reason, _said_by(caller) if spoken else None)
    body = a.given if spoken else read_json(a.body, '委托文件')
    if a.cmd == 'request-delegate':
        got = _ask_host(host, 'delegate', a.request_id, body)
    else:
        if not isinstance(body, dict) or 'reason' in body:
            _missing('bad_json', '玩家指定的文件不写 reason，用户原话用 --reason 给', ['委托文件'])
        got = _ask_host(host, 'designate', a.request_id, dict(body, reason=a.reason), _said_by(caller))
    return dict(delegation={k: v for k, v in got.items() if k not in ('session_id', 'parent')})


def _ask_host(host, name, *args):
    fn = getattr(host, name, None)
    if not callable(fn):
        _missing('host_callback_missing', '宿主没有 ' + name, ['director_host.' + name])
    try:
        return fn(*args)
    except ValueError as e:
        if type(e) is ValueError:                         # 宿主对答复内容的核对，没有错误码
            _missing('bad_input', str(e), [name])
        raise


def _again(a, caller, host):
    """按保存的原请求再发一次。"""
    import scoped_store
    saved = scoped_store.load(scoped_store.locate(host, a.request_id))
    if not saved:
        _missing('unknown_request', '没有这个局部请求', ['request_id'])
    spec = saved['spec']
    body = dict({k: spec[k] for k in ('request_id', 'kind', 'limits', 'tool', 'grant_id') if k in spec},
                scope=spec['allow'], **spec['root'])
    return entry.local_request(a.project, caller, body, host)


def _said_by(caller):
    """这条消息所在的主会话。是不是真人由宿主的 vouch 核。"""
    return dict(kind='user', **{k: caller[k] for k in ('side', 'game_id', 'session_id', 'epoch')})


def _prepare(a, caller, host):
    """request-batch、request-draft、request-grant。先核本席位有没有这种正式动作，再打开宿主的授权账。"""
    rid = a.request_id
    if a.cmd == 'request-grant':
        if a.token is not None:
            _ask_host(host, 'use_token', a.token)
        return dict(_ask_host(host, 'grant_once', rid, a.reason, _said_by(caller), a.grant_id,
                              *([] if a.overwrite_save is None else [a.overwrite_save])), request_id=rid)
    batch = a.cmd == 'request-batch'
    need, may = (({'item', 'batch'}, {'item', 'batch', 'report'}) if batch else
                 ({'proposal'}, {'proposal', 'candidate', 'watch', 'cache_review'}))
    body = read_json(a.body, '批次文件' if batch else '草稿文件')
    joint = not batch and isinstance(body, dict) and set(body) == {'reply'} and isinstance(body['reply'], dict)
    if not joint and (not isinstance(body, dict) or not need <= set(body) <= may):
        _missing('bad_json', '只收 {}，其中 {} 必给{}。核验、授权和额度由宿主核，不能写在这里'.format(
            '、'.join(sorted(may)), '、'.join(sorted(need)), '' if batch else '；接了方向台的 L3 只收 reply（方向台答复全文，须为对象）'),
            ['批次文件' if batch else '草稿文件'])
    got = entry.allowed(a.project, caller, 'execute_one' if batch else 'publish')
    if not got['allowed'] and got.get('code') != 'plan_only':       # 仅规划的席位可以先存着，等用户批准
        _missing(got['code'], got['reason'], [a.cmd])
    if batch:
        _ask_host(host, 'add_batch', rid, body['item'], body['batch'], body.get('report'))
    else:
        _ask_host(host, 'add_draft', rid, body)
    return dict(request_id=rid, saved=True)


def _reply(a, caller, host):
    """各种答复 → 宿主给出的续接信封。"""
    rid, name = a.request_id, a.cmd[len('request-'):]
    if name == 'record':
        return _ask_host(host, 'supply_record', rid)
    if name == 'decline':
        return _ask_host(host, 'decline', rid, a.text)
    body = read_json(a.body, '答复文件')
    if name == 'answer':
        return _ask_host(host, 'answer', rid, body)
    if name == 'plan':
        return _ask_host(host, 'supply_plan', rid, body)
    if not isinstance(body, dict) or not {'conclusion', 'basis'} <= set(body) <= {'conclusion', 'basis', 'receipt'}:
        _missing('bad_json', '定论只收 conclusion、basis、receipt，前两项必给。来源和身份由宿主核，不能写在这里', ['答复文件'])
    if a.token is not None:
        _ask_host(host, 'use_token', a.token)
    return _ask_host(host, 'supply_verdict', rid, body['conclusion'], _said_by(caller), body['basis'], body.get('receipt'))


def _deputy_host(a, caller, host):
    """子任务受托办的请求记在席位名下：查询、答复、收尾、取消时用以席位身份办理的那个宿主。"""
    from roles import delegation
    import scoped_store
    if a.cmd in ('request-batch', 'request-draft', 'request-grant'):
        return host
    if delegation.booked(entry.read_state(a.project), caller, a.request_id)[0] is None:
        saved = scoped_store.load(scoped_store.locate(host, a.request_id))
        if saved and saved['context']['caller']['session_id'] != caller['session_id']:       # 同一席位共用一个隔离库
            _missing('caller_mismatch', '这个请求不是 --session 的子任务发起或受托办理的', ['session_id'])
        return host
    acting = _ask_host(host, 'on_behalf', caller, a.request_id)
    if a.cmd != 'request-status':                         # 委托收回后只能看，不能再动
        delegation.still(a.project, caller, a.request_id, acting.scoped_source(None)['point']['clock'])
    return acting


def local(a):
    """request-*：保存、批准、查询、续接、收尾、取消已有的局部请求。返回要输出的 JSON。"""
    caller, host = _own_host(a)
    from roles import director
    import scoped_runtime
    if a.cmd in ('request-delegate',) + SPOKEN:
        return _delegation(a, caller, host)
    if a.cmd == 'request-item':
        body = None if a.body is None else read_json(a.body, '事项文件')
        return entry.seat_items(a.project, caller, host, body, a.waive or (), a.start_ok, a.reason, a.token)
    mine = host                                           # 再发、续接时由入口自己换成席位身份
    if caller['kind'] == 'child' and a.request_id:
        host = _deputy_host(a, caller, host)
    if a.cmd in ('request-batch', 'request-draft', 'request-grant'):
        return _prepare(a, caller, host)
    if a.cmd == 'request-status':
        got, save = scoped_runtime.status_scoped(host, a.request_id), entry.latest_save(a.project)
        return dict(got, latest_save=save) if save else got
    if a.cmd == 'request-cancel':
        return scoped_runtime.cancel_scoped(host, a.request_id, a.expected_rev, a.reason)
    if a.cmd == 'request-close':
        return dict(request_id=a.request_id, answer=_ask_host(host, 'close_execution', a.request_id))
    if a.cmd == 'request-sync':
        _ask_host(host, 'sync_sources')
        return _again(a, caller, mine) if a.request_id else dict(synced=True)
    if a.cmd == 'request-repair':
        _ask_host(host, 'drop_child' if a.drop_child else 'format_repair', a.request_id)
        return _again(a, caller, mine)
    return director.director_resume(a.project, caller, _reply(a, caller, host), mine)      # plan_only 席位须经它开单次执行窗口


def local_exit(argv):
    """按 loop/cli.py scoped-* 的约定运行 request-*，返回 (退出码, 要输出的 JSON)。其间写到标准输出的内容改到标准错误。"""
    from roles import director                             # noqa: F401  把 loop/ 放上搜索路径
    from loop.cli import BAD_INPUT, EXITS, HOST_FAILED, scoped_log
    project = None
    try:
        a = build().parse_args(argv)
        project = a.project
        with contextlib.redirect_stdout(sys.stderr):
            out = local(a)
        return EXITS[out['status']] if 'status' in out else 0, out
    except Exception as e:                                # 宿主或外部世界的错误类型不可预知，全文只进标准错误
        scoped_log(traceback.format_exc())
        code = getattr(e, 'code', None) or ('refused' if isinstance(e, RoleError) else None)
        if not isinstance(e, ValueError) or not isinstance(code, str):
            return HOST_FAILED, dict(error=dict(code='host_failed', path='', status='held', type=type(e).__name__))
        status = 'held' if code == 'store_busy' else getattr(e, 'status', None) or 'rejected'
        return BAD_INPUT if code in BAD_INPUTS else EXITS[status], dict(error=dict(
            code=code, path=getattr(e, 'path', ''), status=status, why=entry.mask(e, project)))


# 观察者子命令 → 协调者须过的动作（roles.json 的 actions）
OBSERVER = dict(register='dispatch', next='dispatch', due='report', report='report', status='query')


def _no_ids(x):
    """没有给出协调者身份时的输出：会话标识只留“是否已登记”。标识是换取身份的凭据，不外给。"""
    if isinstance(x, dict):
        out = {k: _no_ids(v) for k, v in x.items()}
        s = x.get('sessions')
        if isinstance(s, dict) and 'seats' in s:
            out['sessions'] = dict(coordinator=bool(s.get('coordinator')), ready=s.get('ready'),
                                   seats={k: bool(v) for k, v in s['seats'].items()})
        return out
    return [_no_ids(v) for v in x] if isinstance(x, list) else x


def observer(a):
    """观察者子命令。先核身份与对局种类（宿主建会话 / 手工登记），再调 Observer；拒绝都在写任何文件之前。"""
    o = Observer(a.project)
    play = o.play
    made = host_made(play)
    if a.session:
        caller, _ = needs(a, a.cmd)
        got = _guard(a, caller, OBSERVER[a.cmd])
        if got['kind'] != 'coordinator':
            _missing('action_denied', '{} 只收协调者会话'.format(a.cmd), ['--session ' + a.session])
    elif a.cmd != 'status' and (made or a.cmd == 'report' or a.cmd == 'register' and not (
            a.who == 'coordinator' and play['sessions'].get('coordinator') is None)):
        needs(a, a.cmd, session=True)                     # 抛 caller_required
    if a.cmd == 'register':
        return dict(o.register(a.who, a.session_id, a.seal), legacy=True)
    if a.cmd == 'report':
        facts = a.slot.lower().endswith('.json')
        if made:
            if facts:
                _missing('legacy_facts', '会话由宿主创建的对局里短报事实只取共同盘面，不收自填事实文件：改给槽位 key',
                         [a.slot])
            return o.report(a.slot)
        if not facts:
            _missing('legacy_facts_missing', '手工登记（legacy）的对局没有已取证的槽位：report 须给自填事实的 .json 文件',
                     [a.slot])
        body = read_json(a.slot, '汇报文件')
        if not isinstance(body, dict) or not body.get('key') or set(body) - REPORT_KEYS:
            _missing('bad_json', '汇报文件须为对象，含 key，且只收 ' + '、'.join(sorted(REPORT_KEYS)), ['汇报文件'])
        return o.report(**body)
    if a.cmd == 'status':
        if a.session:
            return o.status()
        if made:
            return _no_ids(dict(sessions=o.sessions(), board=o.board(), reports=len(play['reports']),
                                events=len(play['events']), legacy=False,
                                note='next / due 须带协调者的 --session'))
        return _no_ids(o.status())
    if a.cmd == 'due':
        return dict(due=o.due(), legacy=not made)
    out = o.next()
    return out if a.session else _no_ids(out)


REPORT_KEYS = {'key', 'player', 'actions', 'changes', 'next_actor', 'analysis', 'images', 'image_pending'}


def build():
    p = Parser(prog='roles/cli.py', description='推演阶段：选定角色、查看角色说明、运行与切换（只调用受信任入口）')
    sub = p.add_subparsers(dest='cmd')
    sub.required = True

    def command(name, session=False, host=False):
        c = sub.add_parser(name)
        c.add_argument('project', type=Path)
        if session:
            c.add_argument('--session', help='宿主登记过的会话标识（身份由 roles.access.issue 换取）')
        if host:
            c.add_argument('--host', help='可信宿主适配器工厂 模块:函数（模块须在工程目录内）')
        return c
    c = sub.add_parser('roles')
    c.add_argument('project', type=Path, nargs='?')
    c = command('enter')
    c.add_argument('role', choices=sorted(entry.ROLES['roles']))
    c.add_argument('--side')

    c.add_argument('--permission', default=None, choices=['plan_only', 'execute'])
    c.add_argument('--mode', default=None)
    c.add_argument('--executor', default=None)
    c.add_argument('--until-turn', type=int)
    c.add_argument('--until-reports', type=int)
    c.add_argument('--turn', type=int, help='中途入场：当前游戏回合（与 --sop 同时给）')
    c.add_argument('--sop', type=int, help='中途入场：当前时序节点（与 --turn 同时给）')
    c.add_argument('--first', help='中途入场：本回合先手阵营')
    command('brief')
    command('stops')
    command('seat', session=True).add_argument('side')
    c = command('permit', session=True)
    c.add_argument('action', choices=sorted(entry.ROLES['actions']) + sorted(
        k for k in entry.ROLES.get('entries', {}) if k != 'note'))
    c.add_argument('--seat-session', action='store_true', help='只查观察者分方会话的角色表，不是授权')
    c = command('switch', session=True, host=True)
    c.add_argument('role', choices=sorted(entry.ROLES['roles']))
    c.add_argument('--side')
    c.add_argument('--clean-session', action='store_true', help='请求干净的新会话（只是请求，隔离以宿主核验为准）')
    c.add_argument('--reason', default='')
    c.add_argument('--transition-id')
    c.add_argument('--expected-revision', type=int)
    c.add_argument('--preview', action='store_true', help='只预览，不冻结、不写文件')
    c.add_argument('--revoke-execute', action='store_true', help='用户指定取消执行权：切换后各席 plan_only 并一直保持，长期执行权一并取消')
    c = command('register-main', session=True)            # 收 --session 只为明确拒绝
    c.add_argument('session_id', help='主会话的标识，此后各命令的 --session 就用它')
    c.add_argument('--replace-reason', help='已登记别的主会话时必给')
    overwrite = dict(type=Path, help='用户指定：落子结果另覆盖到这份存档，原件先留底。不给则只存副本')
    for name in ('grant-standing', 'revoke-standing', 'clear-plan-only', 'overwrite-save'):
        c = command(name, session=True)                   # 收 --session 只为明确拒绝
        c.add_argument('--reason', required=True, help='用户原话')
        c.add_argument('--token', help='席位配置了玩家口令时必给')
        if name == 'grant-standing':
            c.add_argument('--grant-id', help='授权编号，省略时自动生成；取消过的不能再用')
            c.add_argument('--side', help='只授予这一方，省略为本局不限阵营')
            c.add_argument('--overwrite-save', **overwrite)
        if name == 'overwrite-save':
            c.add_argument('save', type=Path, nargs='?', help='要覆盖的那份存档')
            c.add_argument('--now', action='store_true', help='只把此刻的最新盘面写过去一次')
            c.add_argument('--off', action='store_true', help='停止覆盖，以后只存副本')
    c = command('resume', session=True, host=True)
    c.add_argument('--transition-id')
    command('run', session=True, host=True)
    c = command('request', session=True, host=True)
    c.add_argument('body', type=Path, help='JSON：局部请求（kind、level、target……，见 roles.director）')
    def follow(name, text, *extra):
        c = sub.add_parser(name, help=text, description=text, epilog=LOCAL_HELP,
                           formatter_class=argparse.RawDescriptionHelpFormatter)
        c.add_argument('project', type=Path)
        if name == 'request-item':
            c.set_defaults(request_id=None)
        else:
            c.add_argument('request_id', help='请求编号', nargs='?' if name in ('request-sync', 'request-delegations') else None)
        for x, note in extra:
            c.add_argument(x, type=Path, help=note)
        c.add_argument('--session', help='宿主登记过的主会话标识')
        c.add_argument('--host', help='可信宿主工厂 模块:函数，缺省 ' + LOCAL_HOST)
        return c
    follow('request-batch', '保存用户要执行的那一批，不算核过',
           ('body', 'JSON：{item, batch[, report]}，- 为标准输入'))
    follow('request-draft', '保存用户要发布的计划答复，不算核过',
           ('body', 'JSON：{proposal[, candidate][, watch][, cache_review]}，接了方向台的 L3 为 {reply}，- 为标准输入'))
    c = follow('request-grant', '用户批准已保存的那一份，签一张只用一次的授权。核用户原话和玩家口令，与 grant-standing 相同')
    c.add_argument('--reason', required=True, help='用户原话')
    c.add_argument('--grant-id', help='授权编号，省略时按请求编号生成')
    c.add_argument('--overwrite-save', **overwrite)
    c.add_argument('--token', help='席位配置了玩家口令时必给')
    follow('request-status', '查一个局部请求的进度，只读')
    follow('request-answer', '用户对上报的裁决', ('body', 'JSON：{decision, text[, wake][, amendment]}，- 为标准输入'))
    follow('request-record', '补证：按现行计划重新核证停在 request_unavailable 的上报')
    follow('request-plan', '用户交回自己制定的计划', ('body', 'JSON：计划正文，- 为标准输入'))
    c = follow('request-verdict', '用户对核不清的正式效果下结论。宿主须有 vouch（真人确认通道），没有则拒绝',
               ('body', 'JSON：{conclusion: landed|not_landed|formal, basis: [引用][, receipt]}，- 为标准输入'))
    c.add_argument('--token', help='席位配置了玩家口令时必给')
    follow('request-decline', '用户不答这次待办，请求继续等').add_argument('--text', required=True, help='用户原话')
    follow('request-repair', '模型答复不能采用时重问同一问题，随即接着办').add_argument(
        '--drop-child', action='store_true', help='不再重问，放弃这个下级，交上级决定')
    follow('request-sync', '把记忆库、方向台同步进调度器，给了编号就接着办这个请求')
    follow('request-close', '执行已有结论而后续步骤没有做完时收尾')
    c = follow('request-cancel', '取消一个局部请求')
    c.add_argument('--expected-rev', type=int, required=True, help='取消者所见的 rev（request-status 给出），不符即拒绝')
    c.add_argument('--reason', required=True)
    terms = 'JSON：{task_id, %s[, actions][, items][, batch][, count][, until][, redelegate]}，- 为标准输入'
    follow('request-delegate', '主会话把执行交给自己的一个子任务，编号是委托编号', ('body', terms % 'reason'))
    c = follow('request-designate', '玩家直接指定一个子任务可以执行。核用户原话和玩家口令，与 grant-standing 相同',
               ('body', terms.replace(', %s', '')))
    c.add_argument('--reason', required=True, help='用户原话')
    c.add_argument('--token', help='席位配置了玩家口令时必给')
    c = follow('request-undelegate', '撤销一条委托，连同由它再委托出去的')
    c.add_argument('--reason', required=True)
    c.add_argument('--token', help='玩家在协调者对话里撤销、而席位配置了口令时必给')
    follow('request-delegations', '列出本会话看得到的委托，只读')
    c = follow('request-item', '把事项正式放进席位，推进到有事项可办即停')
    c.add_argument('body', type=Path, nargs='?', help='JSON：{items[, facts][, directions]}，- 为标准输入。不给只往前推进')
    c.add_argument('--waive', action='append', metavar='计划键', help='用户决定暂不制定的计划，如 L4、ORG，可重复')
    c.add_argument('--start-ok', action='store_true', help='用户确认起点存档就是当前盘面（没有记忆库可核对时才会问）')
    c.add_argument('--reason', help='用户原话，给了前两项时必给')
    c.add_argument('--token', help='席位配置了玩家口令时必给')
    c = command('confirm-weather', session=True)
    c.add_argument('body', type=Path, help='JSON：{区: {ground, flight}}，只写用户确认过的栏，- 为标准输入')
    c.add_argument('--reason', required=True, help='用户原话')
    for name in ('manual-check', 'manual-register', 'manual-discard'):
        c = command(name, session=True)
        c.add_argument('--save', type=Path, help='现在的盘面是哪份存档。只有一份改动过的存档时可省')
        if name != 'manual-discard':
            c.add_argument('--turn', type=int, help='新盘面在第几回合。回合钟往回走或回合标志移动过时必给')
            c.add_argument('--sop', type=int, help='新盘面的时序节点。存档带回合钟时不必给')
            c.add_argument('--first', help='该回合先手阵营。已过先手环节而本局还不知道时必给')
            c.add_argument('--pending', choices=['keep', 'done'], help='原有的待决选择：还没有办 keep，已经办了 done')
        if name == 'manual-register':
            c.add_argument('--take-board', action='store_true', help='盘面与执行账分叉或判定不了先后时，仍以它为准')
            c.add_argument('--drop-batches', action='store_true', help='作废还没有落子的批次和决定')
        if name != 'manual-check':
            c.add_argument('--restore-start', action='store_true', help='初设存档被覆盖：当前盘面另存在旁边，原处放回封存时的那一份')
            c.add_argument('--reason', required=name == 'manual-discard', help='用户原话')
            c.add_argument('--token', help='席位配置了玩家口令而要用 --restore-start 时必给')
    c = command('view', session=True, host=True)
    c.add_argument('--omniscient', action='store_true', help='请求启用全知视角（授权须由宿主给出）')
    c.add_argument('--public', action='store_true', help='切回公开视角')
    c = command('register', session=True)
    c.add_argument('who')
    c.add_argument('session_id', help='要登记的会话标识（--session 则是协调者自己的）')
    c.add_argument('--seal')
    for name in ('status', 'next', 'due'):
        command(name, session=True)
    c = command('report', session=True)
    c.add_argument('slot', help='报告槽位 key；手工登记（legacy）的对局改给 .json 文件：key、player、actions、changes、'
                                'next_actor、analysis、images、image_pending')
    return p


def read_json(path, what):
    try:
        raw = sys.stdin.buffer.read() if str(path) == '-' else Path(path).read_bytes()
        return json.loads(raw.decode('utf-8-sig'))
    except OSError as e:
        raise RoleError('{} 读不了：{}'.format(what, e), 'input_unreadable', [what])
    except ValueError as e:
        raise RoleError('{} 不是合格的 JSON：{}'.format(what, e), 'bad_json', [what])


def main(argv=None):
    a = build().parse_args(argv)
    if a.cmd == 'roles':
        return role_choices(a.project)
    if a.cmd == 'enter':
        until = {k: v for k, v in dict(turn=a.until_turn, reports=a.until_reports).items() if v}
        return entry.enter(a.project, a.role, a.side, a.permission, a.mode, None, a.executor, None, until or None,
                           enter_start(a))
    if a.cmd == 'brief':
        return entry.brief(a.project)
    if a.cmd == 'stops':
        return stops(a.project)
    if a.cmd == 'seat':
        caller, _ = needs(a, 'seat')
        return entry.seat_packet(a.project, a.side, caller)
    if a.cmd == 'permit':
        if a.session:
            # 按宿主登记的身份核（access.allowed），不看 --seat-session
            r = entry.allowed(a.project, needs(a, 'permit')[0], a.action)
            return dict(allowed=r['allowed'], code=r.get('code'), reason=r.get('reason'), basis='registration')
        entry.permit(a.project, a.action, a.seat_session)
        return dict(allowed=True)
    if a.cmd == 'switch':
        return switch(a)
    if a.cmd == 'register-main':
        if a.session is not None:
            _missing('not_user', '主会话由宿主或用户登记，不收会话身份', ['--session'])
        got = entry.register_main(a.project, a.session_id, a.replace_reason)
        return {k: got[k] for k in ('kind', 'side', 'session_id', 'epoch')}
    if a.cmd in ('grant-standing', 'revoke-standing', 'clear-plan-only', 'overwrite-save'):
        return standing(a)
    if a.cmd == 'resume':
        return resume(a)
    if a.cmd == 'run':
        caller, got = needs(a, 'run', session=True, host=True)
        _guard(a, caller, 'full_loop')                    # 先核身份再让宿主打开席位（seat_callbacks 可能开运行库）
        return entry.run_seat(a.project, caller, None, dict(got['seat_callbacks'](caller) or {}))
    if a.cmd == 'request':
        caller, got = needs(a, 'request', session=True, host=True)
        body = read_json(a.body, '请求文件')
        return entry.local_request(a.project, caller, body, got['director_host'])
    if a.cmd.startswith('manual-'):
        return manual_moves(a)
    if a.cmd == 'confirm-weather':
        caller, _ = needs(a, a.cmd, session=True)
        from roles.integration import weather_book
        return weather_book.declare(a.project, caller, read_json(a.body, '天气文件'), a.reason)
    if a.cmd in LOCAL:
        return local(a)
    if a.cmd == 'view':
        return view(a)
    return observer(a)


def failure(e):
    """失败的输出：RoleError 带 code 与逐项 problems；其他已知异常以异常类名作 code。"""
    if isinstance(e, RoleError):
        return dict(error=str(e), code=e.code, problems=e.problems)
    return dict(error=str(e), code=type(e).__name__, problems=[])


def emit(out):
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=1, default=str) + '\n').encode('utf8'))


if __name__ == '__main__':
    if sys.argv[1:2] and sys.argv[1] in LOCAL:
        rc, out = local_exit(sys.argv[1:])
        emit(out)
        sys.exit(rc)
    try:
        out = main()
    except (ValueError, OSError, KeyError) as e:
        sys.stderr.buffer.write((json.dumps(failure(e), ensure_ascii=False) + '\n').encode('utf8'))
        sys.exit(2)
    emit(out)
