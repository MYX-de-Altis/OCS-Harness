"""角色状态。两节：建局与续接时的核对；play.json 的版本化读写。

续接（已有 session.json）时逐项核对局号、阵营、模组、剧本、起点存档、规则版本、启动封存、席位和实权，
以磁盘上的实况为准：传入参数与实况不符就拒绝，不拿参数覆盖实况，也不重建会话。
中途续局读出各席位的原时点、待决和记忆库现状，不回到建局草稿的 sop=0。
没有记忆库时明示降级；登记过记忆库而文件不在时，依赖它的动作经 memory_gate 停止。

核对一节的函数只读。play.json 只经本模块的 read_state / update_state / replace_state 读写：
持锁重读、比对 revision 与 epoch、独立临时文件写全后原子替换；读点过期的提交整次拒绝（stale_revision）。Python 3.6+。
"""
import copy
import hashlib
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for extra in (str(ROOT), str(ROOT / 'session')):
    if extra not in sys.path:
        sys.path.append(extra)

from startup.package import Package          # noqa: E402
from startup.scan import StartupError        # noqa: E402

# 建局时可以给、续接时只能与实况一致的参数
GIVEN = ('permission', 'mode', 'stop', 'executor', 'memory', 'start')


class RoleError(ValueError):
    """角色层的拒绝。code 供调用方分支（旧调用不带，为 None）；problems 是逐项不符的说明。"""

    def __init__(self, why, code=None, problems=None):
        ValueError.__init__(self, why)
        self.code = code
        self.problems = list(problems or [])


def session_modules():
    import workspace as ws
    import control
    return ws, control


def raise_problems(problems, head):
    """problems 是 (code, 说明) 列表。非空时抛出，code 取第一项。"""
    if problems:
        texts = [t for _, t in problems]
        raise RoleError(head + '：' + '；'.join(texts), problems[0][0], texts)


# 开局 -----------------------------------------------------------------------
def opening(pack):
    """开局时点和开局待决，取自启动交接包 start()。先手没有写明（或要掷骰）时 first 为 None，保持未定。"""
    st, sides = pack.start(), pack.sides()
    turn = st.get('turn')
    turn = turn if type(turn) is int and turn > 0 else 1
    rule = st.get('first_player')
    first = None
    if rule in sides:
        first = rule
    elif isinstance(rule, dict):
        try:
            from loop import initiative
            first = initiative.fixed(initiative.schedule(rule, turn, sides), turn)
        except (ImportError, ValueError):
            first = None   # 先手表读不懂时不代定，交给调度器建局时的核对
    return dict(turn=turn, sop=0, first=first, first_rule=rule, last_turn=st.get('last_turn'),
                pending=list(st.get('pending') or []), constraints=list(st.get('constraints') or []))


# 席位 -----------------------------------------------------------------------
def seated(role, sides, side):
    """本角色由本机代管的席位。"""
    return list(sides) if role == 'observer' else [side]


def expected_controls(role, sides, side):
    return {s: 'harness' if (role == 'observer' or s == side) else 'opponent' for s in sides}


def check_session(project, pack, sess, role, side):
    """session.json 与启动交接包、角色逐项核对，返回 (code, 说明) 列表。不读席位运行库。"""
    project = Path(project).resolve()
    ws, control = session_modules()
    out = []
    if sess.get('game_id') != project.name:
        out.append(('game_mismatch', '局号不符：session.json 是 {}，对局目录是 {}'.format(sess.get('game_id'), project.name)))
    sides = pack.sides()
    if sorted(sess.get('sides') or []) != sorted(sides):
        out.append(('seat_mismatch', '阵营不符：session.json 是 {}，交接包是 {}'.format(
            '、'.join(sess.get('sides') or []), '、'.join(sides))))
    b = sess.get('bindings') or {}
    bind = pack.binding()
    mod, setup = pack.module(), pack.setup()
    if (b.get('module') or {}).get('sha256') != mod.get('sha256'):
        out.append(('binding_mismatch', '模组与启动交接包不符'))
    if setup.get('sha256') and (b.get('start_vsav') or {}).get('sha256') != setup['sha256']:
        out.append(('binding_mismatch', '起点存档与启动交接包不符'))
    sc = (b.get('scenario') or {}).get('id')
    if sc != bind['scenario_id']:
        out.append(('binding_mismatch', '剧本不符：session.json 是 {}，交接包是 {}'.format(sc, bind['scenario_id'])))
    if (sess.get('rules') or {}).get('version') != bind['rules_rev']:
        out.append(('binding_mismatch', '规则版本与启动交接包不符'))
    out += [('binding_mismatch', p) for p in ws.check_bindings(project, sess)['problems']]
    if role is not None:
        want = expected_controls(role, sides, side)
        for s in sides:
            got = ((sess.get('seats') or {}).get(s) or {}).get('control')
            if got != want[s]:
                out.append(('seat_mismatch', '席位错配：{} 在 session.json 里是 {}，{}需要 {}'.format(
                    s, got, '观察者' if role == 'observer' else '持 {} 的{}'.format(side, role), want[s])))
    return out


def memory_fact(sess, links, assembled):
    """一个席位的记忆库现状：ready、off（本局未启用，明示）、missing（登记了但读不到，降级）、unassembled。"""
    enabled = bool(((sess.get('components') or {}).get('memory') or {}).get('enabled'))
    path = (links or {}).get('memory')
    if not assembled:
        return dict(state='unassembled', path=None, reason='席位尚未装配')
    if path:
        if Path(path).is_file():
            return dict(state='ready', path=path, reason=None)
        return dict(state='missing', path=path, reason='记忆库文件不存在，依赖它的动作已停止：' + path)
    if enabled:
        return dict(state='missing', path=None, reason='本局启用了记忆库，但席位没有接上，依赖它的动作已停止')
    return dict(state='off', path=None, reason='本局未启用记忆库（降级运行：没有跨回合记忆）')


def seat_fact(project, sess, pack, side):
    """一个代管席位的实况：时点、待决、实权、接管状态、记忆库。返回 (fact, problems)。只读。"""
    ws, control = session_modules()
    project = Path(project).resolve()
    p = ws.layout(project, sess, side, 'main')
    a = ws.authority(sess, side)
    if not p['run'].is_file():
        return dict(assembled=False, clock=None, seq=None, snapshot=None, pending=False, frozen=False,
                    stopped=None, permission=a['permission'], live_permission=None, holder=None, queued=0,
                    memory=memory_fact(sess, {}, False)), []
    with control.Seat(project, side, 'main') as seat:
        sch = seat.open()
        s, seq = json.loads(json.dumps(sch.s)), sch.seq
        c = control.control_state(seat)
    problems = []
    if s.get('side') != side or sorted(s.get('sides') or []) != sorted(pack.sides()):
        problems.append(('seat_mismatch', '席位错配：{} 的运行库登记的是 {}（双方 {}）'.format(
            side, s.get('side'), '、'.join(s.get('sides') or []))))
    links = s.get('links') or {}
    if links.get('session') not in (None, sess.get('game_id')):
        problems.append(('game_mismatch', '局号不符：{} 的运行库属于 {}'.format(side, links.get('session'))))
    ref = s.get('startup') or {}
    if ref:
        if ref.get('seal') != pack.seal:
            problems.append(('seal_mismatch', '封存不符：{} 的运行库绑定的启动封存不是当前这一份'.format(side)))
        elif ref.get('binding') and ref['binding'] != pack.binding():
            problems.append(('seal_mismatch', '{} 的运行库绑定的规则资料已变化'.format(side)))
    elif control.loop()[0].startup_required():
        problems.append(('seal_mismatch', '封存不符：{} 的运行库没有登记启动封存'.format(side)))
    scen = s.get('scenario')
    if scen and scen not in (pack.binding()['scenario_id'], (pack.body['scenario'] or {}).get('title')):
        problems.append(('binding_mismatch', '剧本不符：{} 的运行库是 {}'.format(side, scen)))
    live = s.get('permission')
    # 实权取两处都允许的那一档：会话配置（含模式上限）和调度器现值，任何一处是 plan_only 就是 plan_only
    perm = 'execute' if live == 'execute' and a['permission'] == 'execute' else 'plan_only'
    return dict(assembled=True, clock=dict(s['clock']), seq=seq, snapshot=s.get('snapshot'),
                pending=bool(s.get('pending')), frozen=bool(s.get('frozen')), stopped=s.get('stopped'),
                permission=perm, live_permission=live, holder=c.get('holder'), queued=len(c.get('queued') or []),
                memory=memory_fact(sess, links, True)), problems


def memory_summary(seats):
    """play.json 的 memory 字段（沿用 enabled、reason 两键）：所有代管席位都 ready 才算启用。"""
    bad = {s: f['memory'] for s, f in seats.items() if f['memory']['state'] != 'ready'}
    if not bad:
        return dict(enabled=True, reason=None)
    return dict(enabled=False, reason='；'.join('{}：{}'.format(s, m['reason']) for s, m in sorted(bad.items())))


def given_conflicts(sess, seats, given):
    """调用方显式给出的参数与实况比对。None 表示没给，取实况。"""
    out = []
    g = {k: v for k, v in (given or {}).items() if k in GIVEN and v is not None}
    comp = sess.get('components') or {}
    if 'mode' in g and g['mode'] != sess.get('mode'):
        out.append('mode 实况是 {}，传入 {}'.format(sess.get('mode'), g['mode']))
    if 'executor' in g and g['executor'] != (comp.get('executor') or {}).get('kind'):
        out.append('executor 实况是 {}，传入 {}'.format((comp.get('executor') or {}).get('kind'), g['executor']))
    if 'memory' in g and bool(g['memory']) != bool((comp.get('memory') or {}).get('enabled')):
        out.append('memory 实况是 {}，传入 {}'.format(bool((comp.get('memory') or {}).get('enabled')), bool(g['memory'])))
    if 'start' in g:
        have = {k: (sess.get('start') or {}).get(k) for k in ('turn', 'sop', 'first')}
        if {k: g['start'].get(k) for k in have} != have:
            out.append('入场时点实况是 {}，传入 {}'.format(have, g['start']))
    for s, f in sorted(seats.items()):
        if 'permission' in g and g['permission'] != f['permission']:
            out.append('{} 的实权是 {}，传入 {}'.format(s, f['permission'], g['permission']))
        if 'stop' in g and g['stop'] != ((sess.get('seats') or {}).get(s) or {}).get('stop'):
            out.append('{} 的授权终点与传入的 stop 不符'.format(s))
    return [('given_conflicts', '传入参数与对局实况不符（不以参数覆盖实况）：' + x) for x in out]


def verify(project, role=None, side=None, given=None, pack=None):
    """建局后或续接时核对对局实况。只读，不改任何文件。

    role、side 不给时取 play.json 的登记；两者都没有时只核对与角色无关的部分。
    given 是调用方显式给的参数（键见 GIVEN，值 None 表示没给）；与实况不符即拒绝。
    封存、局号、模组、剧本、席位、实权或参数不符时抛 RoleError（code 取 seal_mismatch、game_mismatch、
    binding_mismatch、seat_mismatch、given_conflicts、invalid_session、startup 之一）。
    返回 facts：seal、opening、seats（各代管席位的 clock、pending、permission、holder、memory 等）、
    permission（各席位实权的合取）、memory（play.json 口径）、resumed（是否已有席位推进过）、drift（play 登记与实况的出入）。"""
    project = Path(project).resolve()
    ws, control = session_modules()
    f = project / 'play.json'
    play = json.loads(f.read_text('utf8')) if f.is_file() else None
    problems = []
    if play is not None:
        if role is not None and role != play.get('role') or side is not None and side != play.get('side'):
            problems.append(('given_conflicts', '本局登记的角色是 {} / {}，传入 {} / {}'.format(
                play.get('role'), play.get('side'), role, side)))
        role, side = play.get('role'), play.get('side')
    if pack is None:
        try:
            pack = Package.open(project)
        except StartupError as e:
            raise RoleError('启动交接包无法通过核对：' + str(e), 'startup')
    if play is not None:
        if (play.get('startup') or {}).get('seal') != pack.seal:
            problems.append(('seal_mismatch', '封存不符：play.json 登记的启动封存不是当前这一份'))
        if play.get('game_id') != project.name:
            problems.append(('game_mismatch', '局号不符：play.json 是 {}'.format(play.get('game_id'))))
    try:
        sess = ws.load(project)
    except ws.SessionError as e:
        raise RoleError('会话无法读取：' + str(e), 'invalid_session')
    problems += check_session(project, pack, sess, role, side)
    seats = {}
    if role is not None:
        for s in seated(role, pack.sides(), side):
            if ((sess.get('seats') or {}).get(s) or {}).get('control') != 'harness':
                continue   # 已在 check_session 记为席位错配
            seats[s], bad = seat_fact(project, sess, pack, s)
            problems += bad
    problems += given_conflicts(sess, seats, given)
    raise_problems(problems, '不能续接本局')
    perm = 'execute' if seats and all(x['permission'] == 'execute' for x in seats.values()) else 'plan_only'
    start = opening(pack)
    # 中途入局：会话起点不是剧本开局点时另记实际入场时点（开局点照旧，供核对剧本）
    came = {k: (sess.get('start') or {}).get(k) for k in ('turn', 'sop', 'first')}
    if came['turn'] is not None and (came['turn'], came['sop'] or 0) != (start['turn'], start['sop']):
        start = dict(start, entered=came)
    drift = []
    if play is not None and play.get('permission') != perm:
        drift.append('play.json 登记的权限是 {}，实权是 {}'.format(play.get('permission'), perm))
    # 中途续局：有席位的时点已离开开局点
    resumed = any(x['clock'] and (x['clock'].get('turn'), x['clock'].get('sop')) != (start['turn'], start['sop'])
                  for x in seats.values())
    return dict(game_id=project.name, role=role, side=side, sides=pack.sides(), seal=pack.seal,
                mode=sess.get('mode'), session_revision=sess.get('revision'), opening=start, seats=seats,
                permission=perm, memory=memory_summary(seats) if seats else None, resumed=resumed, drift=drift)


def memory_gate(sch_state, what='本动作'):
    """依赖记忆库的动作在开工前调用：调度器登记了记忆库而文件不在时拒绝（memory_unavailable）。
    没有登记记忆库（本局明示不启用）时返回 None，由调用方按降级处理。"""
    path = ((sch_state or {}).get('links') or {}).get('memory')
    if path and not Path(path).is_file():
        raise RoleError('{}依赖记忆库，但记忆库文件不存在：{}。先恢复记忆库或重新装配该席位'.format(what, path),
                        'memory_unavailable', [path])
    return path



# play.json 的每次持久化都经这里：revision 每写一次加一；role 或 side 变化即换代（epoch 加一）。
# 提交方带着自己读到的 revision、epoch（整份写入时就是它手里那份 play 上的这两个字段）来写，
# 持锁重读后任何一项与磁盘不符都整次拒绝，不做部分合并——旧实例缓存的整份 play 因此写不回去。
PLAY_SCHEMA = 'ocs.play/2'
LEGACY_SCHEMA = 'ocs.play/1'                                # 无 revision 的旧格式，读到时迁移一次
APPEND = dict(history='id', events='id', reports='key')     # 只追加、按 ID 去重的列表及其 ID 键
FIXED = ('schema', 'revision', 'game_id', 'state_id', 'applied', 'migrated')   # 由写入口维护，提交方不能改
CONTROL = ('role', 'side')                                  # 长期控制关系：变化即换代
KEEP_APPLIED = 200                                          # 记住最近多少个 change_id 用于去重
LOCK_WAIT = 10.0


def play_path(project):
    return Path(project).resolve() / 'play.json'


def _now():
    return time.strftime('%Y-%m-%dT%H:%M:%S')


if os.name == 'nt':
    import msvcrt

    def _lock_byte(fh):
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock_byte(fh):
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock_byte(fh):
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock_byte(fh):
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class PlayLock:
    """play.json 的进程间互斥：锁住 play.json.lock 的首字节。持锁进程崩溃或被杀时由系统释放，
    不会留下卡死的锁文件。拿不到时等待，超过 wait 秒拒绝（state_busy）。同一进程内不可嵌套。"""

    def __init__(self, f, wait=LOCK_WAIT):
        self.path, self.wait, self.fh = f.with_name(f.name + '.lock'), wait, None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(str(self.path), 'a+b')
        end = time.time() + self.wait
        while True:
            try:
                _lock_byte(self.fh)
                return self
            except OSError:
                if time.time() > end:
                    self.fh.close()
                    raise RoleError('play.json 正被另一进程写入，等待超时：' + str(self.path), 'state_busy')
                time.sleep(0.01)

    def __exit__(self, *a):
        try:
            _unlock_byte(self.fh)
        finally:
            self.fh.close()


def _load(f):
    """读 play.json；不存在返回 None。Windows 上替换的瞬间可能共享冲突，稍后重读。"""
    for i in range(100):
        try:
            text = f.read_text('utf8')
            break
        except FileNotFoundError:
            return None
        except PermissionError:
            if i == 99:
                raise
            time.sleep(0.02)
    try:
        play = json.loads(text)
    except ValueError as e:
        raise RoleError('play.json 不是完整的 JSON：' + str(e), 'bad_state')
    if not isinstance(play, dict) or play.get('schema', LEGACY_SCHEMA) not in (LEGACY_SCHEMA, PLAY_SCHEMA):
        raise RoleError('play.json 的格式不认识：' + str(isinstance(play, dict) and play.get('schema')), 'bad_state')
    return play


def _sweep(f):
    """清掉中断写入留下的临时文件。只在持锁时调用：此时不会有别的写入者正在写临时文件。"""
    for t in list(f.parent.glob(f.name + '.*.tmp')) + [f.with_name(f.name + '.tmp')]:
        try:
            t.unlink()
        except OSError:
            pass


def _store(f, play):
    """独立临时文件写全并落盘后原子替换：任何时刻中断，磁盘上都是完整的旧版或新版。只在持锁时调用。"""
    data = json.dumps(play, ensure_ascii=False, indent=1).encode('utf8')
    fd, tmp = tempfile.mkstemp(prefix=f.name + '.', suffix='.tmp', dir=str(f.parent))
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        for i in range(100):
            try:
                os.replace(tmp, str(f))
                return
            except PermissionError:    # Windows：有读者正开着旧文件
                if i == 99:
                    raise
                time.sleep(0.02)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def item_id(kind, item):
    """history、events、reports 条目的 ID：显式 id（reports 用 key）；没有时取内容摘要。"""
    key = APPEND[kind]
    if isinstance(item, dict) and item.get(key):
        return '{}:{}'.format(key, item[key])
    return 'sha:' + hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False).encode('utf8')).hexdigest()


def _dedupe(kind, items):
    seen, out = set(), []
    for x in items:
        i = item_id(kind, x)
        if i not in seen:
            seen.add(i)
            out.append(x)
    return out


def _migrate(play):
    """旧 ocs.play/1（没有 revision）补上版本字段、列表去重。已有 revision 的不经这里。"""
    new = copy.deepcopy(play)
    for k in APPEND:
        if k in new:
            new[k] = _dedupe(k, new[k] or [])
    new.update(schema=PLAY_SCHEMA, revision=0, epoch=0, state_id=uuid.uuid4().hex, applied=[],
               migrated=dict(from_schema=play.get('schema') or LEGACY_SCHEMA, at=_now()))
    return new


def _expect(cur, revision, epoch, state_id=None):
    """提交方的读点与持锁重读的现状比对；任一项不符整次拒绝（stale_revision）。"""
    problems = []
    if type(revision) is not int or revision != cur['revision']:
        problems.append('版本已变：现为 {}，提交方读到的是 {}'.format(cur['revision'], revision))
    if type(epoch) is not int or epoch != cur['epoch']:
        problems.append('代次已变（换过角色或换过边）：现为 {}，提交方读到的是 {}'.format(cur['epoch'], epoch))
    if state_id is not None and state_id != cur.get('state_id'):
        problems.append('play.json 已重建，提交方读到的是此前的另一份')
    if problems:
        raise RoleError('提交基于过期的角色状态，整次拒绝，请重新读取（{} 现为 {} / {}）：{}'.format(
            'play.json', cur.get('role'), cur.get('side'), '；'.join(problems)), 'stale_revision', problems)


def _finish(cur, new):
    """新版的版本字段：revision 加一；role、side 变了而提交方没有自行换代时 epoch 加一。"""
    for k in FIXED:
        if k in cur:
            new[k] = copy.deepcopy(cur[k])
    new['schema'] = PLAY_SCHEMA
    new['revision'] = cur['revision'] + 1
    if new.get('epoch') == cur['epoch'] and any(new.get(k) != cur.get(k) for k in CONTROL):
        new['epoch'] = cur['epoch'] + 1
    return new


def read_state(project):
    """读本局 play.json（版本化角色状态）。旧 ocs.play/1 在这里持锁迁移一次并写回，之后不再迁移。
    返回整份 play（含 revision、epoch、state_id）；没有 play.json 时拒绝（no_play）。"""
    f = play_path(project)
    play = _load(f)
    if play is None:
        raise RoleError('本局还没有选定角色：先运行 enter', 'no_play')
    if 'revision' not in play:
        with PlayLock(f):
            play = _load(f)        # 持锁重读：别的进程可能已经迁移过
            if play is None:
                raise RoleError('本局还没有选定角色：先运行 enter', 'no_play')
            if 'revision' not in play:
                _sweep(f)
                play = _migrate(play)
                _store(f, play)
    return play


def update_state(project, expected_revision, epoch, change_id, patch):
    """每局唯一的增量提交入口。expected_revision、epoch 是提交方读到的版本与代次；任一项已变则整次拒绝
    （stale_revision），须 read_state 后按新状态重新决定，而不是拿旧 patch 重放。

    change_id：本次提交的唯一标识（非空字符串）；同一 change_id 已经提交过时不再重复写，直接返回现状。
    patch：{字段: 新值}。history、events、reports 的值是要追加的条目列表，按 ID 去重（见 item_id）；
    epoch 只能给现值加一（显式换代）；role、side 变化时自动换代；schema、revision、game_id、state_id、
    applied、migrated 由本入口维护，出现在 patch 里即拒绝（bad_patch）。返回提交后的整份 play。"""
    if not (isinstance(change_id, str) and change_id.strip()):
        raise RoleError('提交需带 change_id（非空字符串）', 'bad_patch', ['change_id'])
    if not isinstance(patch, dict):
        raise RoleError('patch 须为 {字段: 新值}', 'bad_patch', ['patch'])
    fixed = sorted(k for k in patch if k in FIXED)
    if fixed:
        raise RoleError('这些字段由写入口维护，不能在 patch 里改：' + '、'.join(fixed), 'bad_patch', fixed)
    bad = sorted(k for k in patch if k in APPEND and not isinstance(patch[k], list))
    if bad:
        raise RoleError('这些字段只能追加条目列表：' + '、'.join(bad), 'bad_patch', bad)
    f = play_path(project)
    with PlayLock(f):
        _sweep(f)
        cur = _load(f)
        if cur is None:
            raise RoleError('本局还没有选定角色：先运行 enter', 'no_play')
        if 'revision' not in cur:
            cur = _migrate(cur)
        if any(a.get('id') == change_id for a in cur.get('applied') or []):
            return cur                     # 同一提交的重试：已生效，不再写
        _expect(cur, expected_revision, epoch)
        if 'epoch' in patch and patch['epoch'] != cur['epoch'] + 1:
            raise RoleError('epoch 只能在现值 {} 上加一'.format(cur['epoch']), 'bad_patch', ['epoch'])
        new = copy.deepcopy(cur)
        for k, v in patch.items():
            new[k] = _dedupe(k, list(cur.get(k) or []) + copy.deepcopy(v)) if k in APPEND else copy.deepcopy(v)
        _finish(cur, new)
        new['applied'] = (list(cur.get('applied') or []) + [dict(id=change_id, revision=new['revision'], at=_now())]
                          )[-KEEP_APPLIED:]
        _store(f, new)
    return new


def replace_state(project, play):
    """整份写入（entry.write_play 的落点，供仍持整份 play 的旧调用）。以调用方手里这份 play 上的
    revision、epoch、state_id 为读点：磁盘上还没有 play.json 时只能新建（play 不带 revision）；
    已有时三者须与磁盘一致，否则整次拒绝（stale_revision）——换角色后旧实例缓存的整份 play 因此写不回去。
    history、events、reports 只增不删：以磁盘现有条目为准再并入调用方的新条目，按 ID 去重。
    成功后把新的 schema、revision、epoch、state_id 写回调用方的 play，同一实例的下一次提交以它为读点。返回新版。"""
    if not isinstance(play, dict):
        raise RoleError('play 须为字典', 'bad_patch', ['play'])
    f = play_path(project)
    with PlayLock(f):
        _sweep(f)
        cur = _load(f)
        if cur is None:
            if 'revision' in play:
                raise RoleError('play.json 已不存在，不能按旧读点写回', 'stale_revision', ['play.json 已删除'])
            new = copy.deepcopy(play)
            for k in APPEND:
                if k in new:
                    new[k] = _dedupe(k, new[k] or [])
            new.update(schema=PLAY_SCHEMA, revision=0, epoch=0, state_id=uuid.uuid4().hex, applied=[])
            new.pop('migrated', None)
        else:
            if 'revision' not in cur:
                cur = _migrate(cur)
            _expect(cur, play.get('revision'), play.get('epoch'), play.get('state_id'))
            new = copy.deepcopy(play)
            for k in APPEND:
                if k in cur or k in new:
                    new[k] = _dedupe(k, list(cur.get(k) or []) + list(new.get(k) or []))
            _finish(cur, new)
        _store(f, new)
    for k in ('schema', 'revision', 'epoch', 'state_id'):
        play[k] = new[k]
    return new
