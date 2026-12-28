"""用户自己在 VASSAL 里走子之后，把这段盘面接回本局：执行账、记忆库、调度器、共同盘面、授权占用一起移到新盘面。

  check(project)      只读。盘面是不是已在写入入口之外走动，变了什么，登记还缺哪些决定
  register(project)   登记为执行账的手工段，再依次推到各账。重复调用只补没做完的；没有变化时什么都不写
  discard(project)    用户放弃这份改动，回到执行账终点
身份取自宿主登记的 caller。盘面是用户自己走的，登记不需要授权；会丢东西的选择（以分叉的盘面为准、作废未落的批次、移开被覆盖的
初设存档、放弃手工改动）都要明说，并写下用户原话 reason，缺了就停下列出来，不代选。
来源一律记 by=player、“未复核”：没有事件、骰和回放证明。规则上的疑点照列，不影响登记，也不改盘面。
各账的先后：执行账 → 记忆库 → 调度器 → 共同盘面 → 授权占用。所有决定随手工段存在执行账里，中途断了再调用一次即可接着做完。
"""
import contextlib
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

from roles import access, commit, common_board, state
from roles.state import RoleError

BY = 'player'
NOT_CHECKED = ['移动力、补给、叠放、控制区和战斗结果没有由引擎逐步复核，只比较了前后两份盘面']


def need(ok, code, why, problems=()):
    if not ok:
        raise RoleError(why, code, list(problems))


class Line(object):
    """本局的执行账和各代管席位。用完 close。"""

    def __init__(self, project, branch='main'):
        self.project, self.branch = Path(project).resolve(), branch
        self.ws, self.control = state.session_modules()
        self.control.loop()                               # 把 loop/ 放上搜索路径
        self.sess = self.ws.load(self.project)
        self.sides = common_board.managed_sides(self.sess)
        need(self.sides, 'no_seat', '本局没有本机代管的席位')
        links = self.control.formal_links(self.project, self.sess, self.sides[0], branch)
        need(not links['trial'], 'trial', '试算分支不接正式执行账，不登记手工走子')
        path = links.get('execlog')
        need(path and Path(path).is_file(), 'no_ledger', '本局没有登记执行账，手工走子照旧直接报回执')
        from loop import formal_write
        self.execlog, _ = formal_write.registry()
        import manual
        self.manual = manual
        from startup.package import Package
        self.package = Package(self.project, json.loads((self.project / 'package.json').read_text('utf-8-sig')), None)
        self.reg = self.execlog.Registry(path)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.reg.close()

    @contextlib.contextmanager
    def seat(self, side):
        with self.control.Seat(self.project, side, self.branch) as s:
            yield s.open()

    def seats(self):
        out = {}
        for side in self.sides:
            with self.seat(side) as sch:
                out[side] = dict(s=json.loads(json.dumps(sch.s)), drafts=sch.drafts(), db=str(sch.path))
        return out

    def setup_changed(self):
        """启动包封存的初设存档是否被覆盖。封存认这份文件的指纹，变了以后各入口都会拒绝。"""
        b = self.package.setup()
        got = self.manual.fingerprint(b['path'])
        return Path(b['path']) if got and got != b['sha256'] else None

    def phase(self, path):
        import wire
        manifest = json.loads((Path(self.package.body['pack']['dir']) / 'pack.json').read_text('utf-8-sig'))
        return wire.mem()[3].phase_of(path, manifest)


def _snapshots(line, before, after, viewer):
    """感知层的两份盘面差异。数据包读不了这类存档时为 None。"""
    from perception import base, diff, reader
    try:
        pack = base.Pack(line.package.body['pack']['dir'])
        return diff.compare(reader.read_save(before, pack, viewer), reader.read_save(after, pack, viewer), pack)['result']
    except (ValueError, OSError):                         # PerceptionError 是 ValueError
        return None


def _view(got, limit=60):
    """差异里交给人看的部分：移动、翻面和状态、增删、补给合计。"""
    if got is None:
        return None
    place = lambda p: p['hex'] or [p['map'], p['x'], p['y']]
    name = lambda r: dict(id=r['id'], name=r['name'], side=r['side'])
    out = dict(
        counts=got['counts'], phase=[got['before']['phase'], got['after']['phase']],
        moved=[dict(name(r), **{'from': place(r['from']), 'to': place(r['to'])}) for r in got['moved'][:limit]],
        state=[dict(name(r), changes=r['changes']) for r in got['state'][:limit]],
        added=[dict(name(r), at=place(r['at'])) for r in got['added'][:limit]],
        removed=[dict(name(r), at=place(r['at'])) for r in got['removed'][:limit]], supply=got['supply'])
    out['truncated'] = any(len(got[k]) > limit for k in ('moved', 'state', 'added', 'removed'))
    return out


def _findings(got, actor, sides, turned):
    """只看两份盘面就能指出的疑点。返回 [{code, text}]。"""
    out = []
    add = lambda code, text: out.append(dict(code=code, text=text))
    if turned:
        add('turned', '跨了回合：天气、先手、增援和回合末结算没有经 harness 办理，本回合若已定须另外报给它')
    if got is None:
        add('unread', '数据包读不出这份存档的算子，没有做规则检查')
        return out
    for side in sides:
        n = sum(1 for r in got['moved'] if r['side'] == side)
        if n and actor and side != actor:
            add('not_acting', '现在是 {} 的环节，盘面上移动了 {} 的 {} 枚算子'.format(actor, side, n))
        d = (got['supply'].get(side) or {}).get('delta_T')
        if d:
            add('supply', '{} 主图上的补给合计变化 {:+d}T，没有对应的支出或到达事件'.format(side, d))
    for key, text in (('removed', '移除'), ('added', '新增')):
        if got[key]:
            add(key, '{} 枚算子被{}，没有对应的战斗结果、增援或骰'.format(len(got[key]), text))
    mixed = sorted(h for h, r in got['hexes'].items() if r['after']['holder'] == 'mixed')
    if mixed:
        add('mixed_hex', '双方地面算子同在一格：' + '、'.join(mixed[:20]))
    return out


def _late(line, seats):
    """已经落子入账、而本席或提交账还没有收下回执的批次：[(阵营, 执行账的行)]。这些先后是清楚的：先收回执，再接手工段。"""
    out = []
    for side, x in seats.items():
        s = x['s']
        ins = (s['frozen'] or {}).get('instruction') or s['open'] or {}
        if ins.get('kind') == 'RECOVER':
            ins = ins['frozen']['instruction']
        row = line.reg.db.execute("select n from batch where instruction=? and status='published' order by n desc",
                                  (ins.get('id'),)).fetchone() if ins.get('kind') in ('EXECUTE', 'ADVANCE') else None
        row = line.reg.row(row[0]) if row else None
        if row and row['end_sha'] != s['snapshot'] and row['start'] == s['snapshot']:
            out.append((side, row, ins))
    return out


def _decide(line, found, seats, ask):
    """登记前的核对。返回 (decision, needs)。needs 是还缺的决定 [{flag, code, text}]，不缺才可登记。"""
    import initiative
    needs = []
    want = lambda code, flag, text: needs.append(dict(code=code, flag=flag, text=text))
    x = next(iter(seats.values()))['s']
    old, late = dict(x['clock']), _late(line, seats)
    if late and late[0][2]['kind'] == 'ADVANCE':
        old = dict(late[0][2]['to'])
    state_, missing = found['lineage']['state'], found['lineage']['missing']
    if state_ != 'after' and not ask['take_board']:
        want('order_unclear', '--take-board', '；'.join(line.manual.describe(found)[2:3]) or '判定不了先后')
    phase = line.phase(found['candidate']['path'])
    marker = _marker_moved(found.get('diff'))
    sop, turn = ask['sop'], ask['turn']
    need(sop is None or phase is None or sop == phase, 'clock_conflict', '存档的回合钟在节点 {}，与给出的 {} 不符'.format(phase, sop))
    sop = phase if phase is not None else old['sop'] if sop is None else sop
    need(0 <= sop < len(x['sop']), 'clock_conflict', '没有节点 {}'.format(sop))
    if turn is None:
        if sop < old['sop'] or marker:
            want('turn_needed', '--turn', '回合钟从节点 {} 到 {}{}，说不清是第几回合（原为第 {} 回合）'.format(
                old['sop'], sop, '，回合标志也移动了' if marker else '', old['turn']))
        turn = old['turn']
    if (turn, sop) < (old['turn'], old['sop']) and not ask['take_board']:
        want('clock_back', '--take-board', '时点从第 {} 回合节点 {} 退回第 {} 回合节点 {}'.format(old['turn'], old['sop'], turn, sop))
    same = turn == old['turn']
    fixed = initiative.fixed(x.get('initiative'), turn)
    first = (old.get('first') if same else None) or fixed
    need(ask['first'] in (None,) + tuple(x['sides']), 'bad_first', '先手须为双方之一')
    need(ask['first'] is None or first in (None, ask['first']), 'bad_first', '第 {} 回合先手已定为 {}'.format(turn, first))
    first = first or ask['first']
    owner = (common_board.sop_row(x['sop'], dict(sop=sop)) or {}).get('turn_owner')
    if first is None and owner in ('first', 'second'):
        want('first_needed', '--first', '第 {} 回合已过先手环节，须给出先手是哪一方'.format(turn))
    waiting, pending = any(v['s']['pending'] for v in seats.values()), ask['pending']
    if waiting and not same:
        need(pending != 'keep', 'pending_stale', '已进入新回合，上一回合的待决不能带过来')
        pending = 'done'
    if waiting and pending is None:
        want('pending_needed', '--pending', '原来还有待决选择没有答复。手工走子时已经办了给 done，还没有办给 keep')
    drafts = {k: v['drafts'] for k, v in seats.items()}
    late_ids = {ins['id'] for _, _, ins in late}
    left = [d for v in drafts.values() for d in v if d.get('id') not in late_ids or d['kind'] == 'batch']
    if (left or [u for u in found['unfinished'] if not u['landed']]) and not ask['drop_batches']:
        want('batch_open', '--drop-batches', '还有未落的批次或决定（{}），它们是按旧盘面定的。以当前盘面为准就作废它们，按新盘面重新决定'.format(
            '、'.join(str(d['item'] or d['id'] or '待落实的答复') for d in left) or '执行账批次'))
    clock = dict(turn=turn, sop=sop, first=first)
    return dict(clock=clock, was=old, pending=pending or 'done', new_turn=not same, take_board=bool(ask['take_board']),
                void=bool(ask['drop_batches']), undone=[m for m in missing if m['kind'] == 'batch']), needs


def _marker_moved(diff):
    """回合标志有没有移动。标志名取自 vassal/module.json 的日期轨资料，其他模组没有这一项。"""
    f = Path(__file__).resolve().parents[1] / 'vassal' / 'module.json'
    name = (json.loads(f.read_text('utf-8-sig')).get('calendar') or {}).get('turn_marker')
    return bool(name) and any(m['name'] == name for m in (diff or {}).get('moved', []))


def _mem():
    import wire
    return wire.mem()


def _names(files):
    return [dict(name=Path(f['path']).name, sha=f['sha'], how=f['how']) for f in files]


def check(project, caller=None, save=None, branch='main', **ask):
    """只读。返回 {status, text, saves, diff, clock, needs, findings, unchecked, setup_changed}。
    diff 按 caller 这一方的视角给；不是任何一方的会话只给计数。"""
    ask = dict(dict(turn=None, sop=None, first=None, pending=None, take_board=False, drop_batches=False), **ask)
    with Line(project, branch) as line:
        setup, found = line.setup_changed(), line.manual.detect(line.reg, save)
        out = dict(status=found['status'], text=line.manual.describe(found), saves=_names(found['files']),
                   unfinished_segment=bool(_unfinished(line, found)), setup_changed=bool(setup), needs=[])
        if setup is not None:
            out['needs'].append(_setup_need())
        if found['status'] != 'changed':
            return out
        seats = line.seats()
        decision, needs = _decide(line, found, seats, ask)
        out['needs'] += needs
        top, path = line.reg.board(found['head']), found['candidate']['path']
        viewer = (caller or {}).get('side')
        got = _snapshots(line, top, path, viewer) if top else None
        out.update(clock=decision['clock'], was=decision['was'], unchecked=NOT_CHECKED, counts=(found['diff'] or {}).get('counts'),
                   diff=_view(got) if viewer else None,
                   findings=_findings(got, _actor(seats, decision['was']), line.sess['sides'], decision['new_turn']) if viewer else [])
        return out


def _setup_need():
    return dict(code='setup_changed', flag='--restore-start',
                text='启动时封存的初设存档被覆盖了，本局各入口因此都打不开。给出这个选项后，你现在的盘面会原样另存在旁边'
                     '（文件名加 .manual-），原处放回封存时的那一份。之后请从另存的那份接着走')


def _actor(seats, clock):
    x = next(iter(seats.values()))['s']
    row = common_board.sop_row(x['sop'], clock) or {}
    return common_board.resolve_role(row.get('segment_actor'), clock.get('first'), x['sides'])


def _unfinished(line, found):
    """终点是手工段而各账还没有推完时返回这一段。"""
    seg = next((m for m in reversed(line.reg.manuals()) if m['end_sha'] == found['head']), None)
    return seg if seg and not seg['body'].get('settled') else None


def _restore_setup(line, path, reason, token):
    """原处会被改写，是用户明说的覆盖：来源核法同授权（席位配置了玩家口令时须带口令）。现在的内容先另存在旁边，并记进执行账。"""
    from roles import authorization
    authorization.check_user(line.project, line.sides, 'user', reason, None, token, '放回初设存档')
    b = line.package.setup()
    kept = line.reg.copy(b['sha256'])
    need(kept is not None, 'no_copy', '初设存档没有留底，放不回去，须由你找回封存时的那一份')
    mine = path.with_name('{}.manual-{}{}'.format(path.stem, line.manual.sha(path)[:8], path.suffix))
    if not mine.exists():
        shutil.copyfile(str(path), str(mine))
    need(line.manual.sha(mine) == line.manual.sha(path), 'copy_failed', '另存当前盘面没有成功，原文件没有动')
    line.reg.meta('setup_restored', (line.reg.meta('setup_restored') or []) + [
        dict(path=str(path), before=line.manual.sha(mine), backup=str(mine), after=b['sha256'], reason=reason, at=line.execlog.now())])
    temp = path.with_name(path.name + '.tmp')
    shutil.copyfile(str(kept), str(temp))
    os.replace(str(temp), str(path))
    return mine


# 最新盘面与用户指定的覆盖 ----------------------------------------------------------
@contextlib.contextmanager
def ledger(project, branch='main'):
    """本局登记的执行账，没有登记（或试算、文件不在）时给 None。"""
    project = Path(project).resolve()
    ws, control = state.session_modules()
    sess, reg = ws.load(project), None
    side = next(iter(common_board.managed_sides(sess)), None)
    links = control.formal_links(project, sess, side, branch) if side else {}
    if links.get('execlog') and not links['trial'] and Path(links['execlog']).is_file():
        control.loop()
        from loop import formal_write
        reg = formal_write.registry()[0].Registry(links['execlog'])
    try:
        yield reg
    finally:
        if reg is not None:
            reg.close()


def _shown(project, path):
    """给人看的位置：对局目录里的写相对路径，别处的只写文件名。"""
    path = Path(path)
    return path.relative_to(project).as_posix() if project in path.parents else path.name


def latest(project, branch='main'):
    """最新盘面在哪份文件，只读。没有执行账时为 None。返回
    {save, snapshot, original, text[, overwrite]}：save 相对对局目录，在对局目录之外的只有文件名；original 为真表示就是用户自己的存档；
    overwrite 列出现行的覆盖指定及最近一次结果。"""
    project = Path(project).resolve()
    with ledger(project, branch) as reg:
        head = reg.head() if reg is not None else None
        if not head:
            return None
        import manual
        mine = [m['source'] for m in reversed(reg.manuals()) if m['end_sha'] == head and manual.fingerprint(m['source']) == head]
        path = Path(mine[0]) if mine else reg.board(head)
        if path is None:
            return dict(save=None, snapshot=head, original=False, text='最新盘面的存档不在了，也没有留底')
        own = bool(mine) or (manual.segment_of(reg, head) or {}).get('kind') in (None, 'return') and path == reg.locate(head)
        out = dict(save=_shown(project, path), snapshot=head, original=own)
        out['text'] = '最新盘面就是你自己的存档 {}，harness 没有改动它' if own else \
            '最新盘面在 {}（相对对局目录）。这是 harness 另存的副本，你原来的存档没有被改动'
        out['text'] = out['text'].format(out['save'])
        rows = [_order(project, o) for o in reg.meta('overwrite_orders') or [] if o['status'] == 'active' or o['status'] == 'done'
                and o['last']['snapshot'] == head]
        if rows:
            out['overwrite'] = rows
            done = [r['save'] for r in rows if r['status'] == 'written' and r['current'] == head]
            if done and not own:
                out['text'] = '最新盘面在 {}（相对对局目录），并已按你的指定覆盖到 {}'.format(out['save'], '、'.join(done))
        return out


def _order(project, o):
    last = o['last'] or {}
    out = dict(save=_shown(project, o['path']), request_id=o['request'], status=last.get('status', 'waiting'), current=last.get('snapshot'))
    if last.get('backup'):
        out['backup'] = _shown(project, last['backup'])
    if last.get('why'):
        out['why'] = last['why']
    return out


def check_target(project, save, branch='main'):
    """用户指定要覆盖的存档能不能覆盖，不能时抛错。返回绝对路径。"""
    project, path = Path(project).resolve(), Path(save).resolve()
    need(path.is_file() and path.suffix.lower() == '.vsav', 'bad_target', '要覆盖的须是一份已有的 .vsav 存档：' + path.name)
    setup = Path(json.loads((project / 'package.json').read_text('utf-8-sig'))['setup']['path']).resolve()
    need(path != setup, 'setup_sealed', '{} 是启动包封存的初设存档，覆盖后本局各入口都打不开。请指定另一份存档，例如先把它复制一份'.format(path.name))
    with ledger(project, branch) as reg:
        need(reg is not None and reg.head(), 'no_ledger', '本局没有登记执行账，harness 不落子，也没有可以写回的盘面')
        seats = project / 'sides'
        need(reg.saves not in path.parents and seats not in path.parents, 'bad_target', path.name + ' 是 harness 自己的存档目录里的文件，不能指定')
    return path


def order_overwrite(project, save, reason, request=None, grant_id=None, now=False, branch='main'):
    """登记覆盖指定，来源由调用方（roles.authorization、ScopedHost.grant_once）核过。now 为真时只把此刻的最新盘面写过去一次。"""
    path = check_target(project, save, branch)
    with ledger(project, branch) as reg:
        try:
            with reg.writing('overwrite-save'):
                tag = 'now/{}'.format(len(reg.meta('overwrite_orders') or []) + 1) if now else request
                reg.order_overwrite(dict(path=str(path), reason=reason, request=tag, grant_id=grant_id))
                if now:
                    got = reg.write_back(reg.head(), tag)[0]['last']
                    if got['status'] != 'written':
                        reg.stop_overwrite(request=tag)       # 只写这一次，没写成就作罢
                        raise RoleError(got['why'], 'not_overwritten')
        except formal_busy(reg) as e:
            raise RoleError(str(e), 'ledger_busy')
    return latest(project, branch)


def formal_busy(reg):
    return sys.modules[type(reg).__module__].Busy


def stop_overwrite(project, grant_id=None, branch='main'):
    with ledger(project, branch) as reg:
        return reg.stop_overwrite(grant_id) if reg is not None else 0


def deliver(project, request_id, instruction, branch='main'):
    """一个请求落子之后：有只给它的覆盖指定就写，此前没写成的“每次都写”也再试一次。可重复调用。返回 latest()。"""
    with ledger(project, branch) as reg:
        if reg is None:
            return None
        row = reg.db.execute("select end_sha from batch where instruction=? and status='published' order by n desc", (instruction,)).fetchone()
        due = [o for o in reg.meta('overwrite_orders') or [] if o['status'] == 'active' and
               (o['request'] == request_id if o['request'] is not None else (o['last'] or {}).get('snapshot') != reg.head())]
        if row and due:
            try:
                with reg.writing('overwrite-save'):
                    reg.write_back(row[0], request_id)
                    if any(o['request'] is None for o in due):
                        reg.write_back(reg.head())
            except formal_busy(reg):
                pass                                      # 别的写入正在进行：指定仍在，下次查询时可见还没有写
    return latest(project, branch)


@contextlib.contextmanager
def _held(line, seats):
    """登记期间不许别的写入：同盘互斥和各席的运行锁。"""
    from roles.director import board_mutex
    from loop.runtime import Book, alive
    books = {}
    with board_mutex(line.project, line.branch).recovering():
        try:
            for side in line.sides:
                book = Book(seats[side]['db'])
                try:
                    book.lock()
                except ValueError as e:
                    raise RoleError('{} 正在运行，等它停下再登记：{}'.format(side, e), 'runtime_busy')
                books[side] = book
            lock = line.reg.lock_holder()
            if lock and lock.get('pid') and not alive(lock['pid']):
                line.reg.break_lock(True)                 # 写入者已退出，锁是它留下的
            yield books
        finally:
            for book in books.values():
                book.unlock()


def _caller(project, caller):
    need(isinstance(caller, dict), 'caller_required', '缺少宿主登记的会话身份')
    need(caller.get('kind') in ('main', 'coordinator'), 'action_denied', '手工走子只由主会话或协调者登记')


def register(project, caller, save=None, turn=None, sop=None, first=None, pending=None, take_board=False, drop_batches=False,
             restore_start=False, reason=None, checks=(), branch='main', token=None):
    """登记并推到各账。返回 {status, segment, …}：
      unchanged    盘面就是执行账终点，没有写任何东西
      registered   已接回，各账都在新盘面上
      waiting      手工段已登记，但有一批已落子的回执还没有收下。先恢复它，再调用一次
    checks 是另加的规则检查 函数(改动前存档, 改动后存档) → [{code, text}]，结果只列出，不影响登记。"""
    from roles import entry
    _caller(project, caller)
    need(pending in (None, 'keep', 'done'), 'bad_argument', 'pending 取 keep 或 done')
    lossy = take_board or drop_batches or restore_start
    need(not lossy or isinstance(reason, str) and reason.strip(), 'reason_required', '会丢东西的选择须写明用户原话 reason')
    ask = dict(turn=turn, sop=sop, first=first, pending=pending, take_board=take_board, drop_batches=drop_batches)
    with Line(project, branch) as line:
        setup, moved_to = line.setup_changed(), None
        if setup is not None:
            need(restore_start, 'setup_changed', _setup_need()['text'], ['--restore-start'])
            moved_to = _restore_setup(line, setup, reason, token)
            if save is not None and Path(save).resolve() == setup.resolve():
                save = moved_to
        access.guard(line.project, caller, 'sync')
        entry._no_transition(line.project, '登记手工走子')
        seats = line.seats()
        with _held(line, seats) as books:
            seats, found = line.seats(), line.manual.detect(line.reg, save)
            extra = dict(your_save=moved_to.name) if moved_to else {}
            if found['status'] == 'same':
                if found.get('relocate') and line.reg.locate(found['head']) is None:
                    line.manual.relocate(line.reg, found['relocate'])
                    return dict(extra, status='relocated', segment=None)
                seg = _unfinished(line, found)
                return dict(extra, **_spread(line, seg, books, caller)) if seg else dict(extra, status='unchanged', segment=None)
            need(found['status'] == 'changed', found['status'], '；'.join(line.manual.describe(found)) or '执行账没有起点')
            _ready(line, seats, found)
            seats = line.seats()                          # 补过同步
            decision, needs = _decide(line, found, seats, ask)
            need(not needs, needs[0]['code'] if needs else None, '还缺决定，没有登记：' + '；'.join(n['text'] for n in needs),
                 ['{}：{}'.format(n['flag'], n['text']) for n in needs])
            top, path = line.reg.board(found['head']), Path(found['candidate']['path'])
            got = _snapshots(line, top, path, None) if top else None
            look = lambda x: _findings(x, _actor(seats, decision['was']), line.sess['sides'], decision['new_turn'])
            more, seen = [], {s: look(_snapshots(line, top, path, s) if top else None) for s in line.sides}
            for fn in checks:
                try:
                    more += [dict(code=str(f['code']), text=str(f['text'])) for f in fn(str(top), str(path)) or []]
                except Exception as e:  # noqa: BLE001  检查是外加的，出错也不挡登记
                    more.append(dict(code='check_failed', text='规则检查出错：{}'.format(type(e).__name__)))
            body = dict(decision=dict(decision, reason=reason), findings=look(got) + more,
                        findings_by={s: rows + more for s, rows in seen.items()}, findings_public=more, unchecked=NOT_CHECKED, view=_view(got),
                        registered_by={k: caller.get(k) for k in ('kind', 'side', 'session_id', 'epoch')})
            try:
                seg = line.manual.register(line.reg, found['candidate']['sha'], str(path), BY, decision['clock']['sop'],
                                           decision['clock']['first'], decision['pending'], take_board, drop_batches, body)
            except line.manual.Refused as e:
                raise RoleError(str(e), e.code, e.problems)
            except line.execlog.Busy as e:
                raise RoleError(str(e), 'ledger_busy')
            return dict(extra, **_spread(line, seg, books, caller))


def _ready(line, seats, found):
    """登记之前各处须能接。接不了的在写任何账之前就停下。"""
    st = commit.status(line.project, line.branch)
    need(st['frozen'] is None, 'frozen', '角色迁移冻结中，迁移办完再登记')
    need(not any(u['landed'] for u in found['unfinished']), 'batch_landed', '；'.join(line.manual.describe(found)))
    for side, x in seats.items():
        need(not x['s']['confirm'], 'confirm_open', '{} 有待你确认的结果，先答复'.format(side))
        need(not x['s'].get('control'), 'control_open', '{} 已由你接管，用交回（handback）带上新盘面'.format(side))
    if _late(line, seats) or st['blocked'] or any(x['drafts'] for x in seats.values()):
        return                                            # 有在途的，共同盘面留到推账时核
    from roles import sync
    r = common_board.current_point(line.project, line.branch)
    if r['status'] == 'sync':
        sync.sync(line.project, branch=line.branch)
        r = common_board.current_point(line.project, line.branch)
    need(r['status'] != 'blocked', 'board_blocked', '共同盘面不可用：' + '；'.join(p['text'] for p in r['problems']))


def _spread(line, seg, books, caller):
    """把手工段推到各账。每一步都可重做。疑点只按登记者这一方的视角交回，全文在执行账里。"""
    mine = seg['body']['findings_by'].get(caller.get('side'), seg['body']['findings_public'])
    d, start, end = seg['body']['decision'], seg['start'], seg['end_sha']
    brief = dict(segment=dict(n=seg['n'], start=start, end=end, by=seg['by'], verified=seg['verified'], source=Path(seg['source']).name),
                 clock=d['clock'], voided=seg['body']['voided'], undone=[m['n'] for m in d['undone']],
                 findings=mine, unchecked=seg['body']['unchecked'])
    seats = line.seats()
    late = _late(line, seats)
    if late:
        return dict(brief, status='waiting', next='批次 {} 已经落子，回执还没有收下。先按恢复流程（RECOVER）收下它，再运行一次 manual-register'.format(
            '、'.join(str(r['n']) for _, r, _ in late)))
    why = '盘面已被手工改动，用户以当前盘面为准，本批作废'
    _close_commit(line, d, why)
    dropped = {}
    import wire
    for side in line.sides:
        with line.seat(side) as sch:
            if sch.s['links'].get('memory'):
                _memory(line, sch.s['links']['memory'], seg, d)
            try:
                got = sch.rebase(dict(segment=seg['n'], start=start, snapshot=end, clock=d['clock'], pending=d['pending'],
                                      void=d['void'], why=why))
            except ValueError as e:
                raise RoleError('{}：{}'.format(side, e), 'seat_not_ready')
            if got['voided']:
                dropped[side] = got['voided']
            _forget(books[side], got['voided'])
            links = sch.s['links']
            if (links.get('memory') or links.get('plan')) and sch.ahead()[0] == 'unvalidated':
                live = wire.sync(sch)                     # 起点检查，做法同 wire.step
                bad = (live or wire.facts(sch)).get('problems', [])
                sch.report(dict(id=sch.next()['id'], status='failed' if bad else 'ok', reason='；'.join(bad)))
                if bad:
                    brief.setdefault('start_check', {})[side] = bad
    _board(line, seg, d)
    released, stale = _grants(line, seats, seg)
    if not seg['body'].get('settled'):
        line.manual.note(line.reg, seg['n'], settled=True, dropped=dropped, released=released, stale_grants=stale)
    return dict(brief, status='registered', dropped=dropped, released=released, stale_grants=stale)


def _forget(book, voided):
    """作废的指令不再等结果，去掉运行记录里的在途登记。"""
    ids = {x['id'] for x in voided if x['id']}
    book.refresh()
    hit = [(k, i) for k in ('intents', 'results', 'interrupted') for i in ids if i in book.d[k]]
    for k, i in hit:
        del book.d[k][i]
    if hit:
        book.save()


def _close_commit(line, d, why):
    op = commit.status(line.project, line.branch)['open']
    if op is None:
        return
    ins = op.get('instruction') or {}
    n = line.reg.db.execute("select n from batch where instruction=? and status='published'", (ins.get('id'),)).fetchone()
    need(n is None, 'commit_open', '提交 {} 已经落子而没有了结，先恢复它'.format(op['commit_id']))
    need(d['void'], 'batch_open', '提交 {} 还没有了结，须明说作废（--drop-batches）'.format(op['commit_id']))
    commit.settle(line.project, line.branch, op['commit_id'],
                  dict(status='rejected', start=op['base']['snapshot'], defects=[why], why=why))


def _memory(line, path, seg, d):
    """先补齐手工段之前漏同步的批次，再移到新盘面。"""
    import wire
    store, _, _, batch = wire.mem()
    m = store.get(path)
    for _ in range(1000):
        if m['snapshot'] in (seg['start'], seg['end_sha']):
            break
        step = next((s for n, in line.reg.db.execute("select n from batch where status='published' order by n desc").fetchall()
                     for s in _segments(line.reg.row(n)) if s['start'] == m['snapshot']), None)
        need(step, 'memory_behind', '记忆库的盘面接不上手工段的起点')
        m = batch.sync(path, line.reg.intact(step['dir'], step['end']), m['seq'])
    if m['snapshot'] != seg['end_sha']:
        cp = m['checkpoint']
        batch.rebase(path, seg['copy'], m['seq'], seg['start'], d['clock']['sop'], d['clock']['first'],
                     cp.get('pending') if d['pending'] == 'keep' else None,
                     dict(n=seg['n'], by=seg['by'], verified=seg['verified'], source=seg['source'], at=seg['at'],
                          new_turn=d['new_turn'], counts=(seg['body']['diff'] or {}).get('counts')), line.reg.intact)


def _segments(row):
    out, start = [], row['start']
    for s in row['plan']:
        if s['status'] == 'published':
            out.append(dict(dir=s['dir'], start=start, end=s['end']))
            start = s['end']
    return out


def _board(line, seg, d):
    idx = common_board.read_index(line.project, line.branch)
    if idx is None:
        common_board.current_point(line.project, line.branch)
        idx = common_board.read_index(line.project, line.branch)
        need(idx is not None, 'board_blocked', '共同盘面还没有建立')
    mine = lambda e: (e.get('source') or {}).get('manual') == seg['n']
    if not any(mine(e) for e in idx['events']):
        last = idx['events'][-1]
        event = dict(kind='manual', actor=None, visible_to='public',
                     text='盘面在写入入口之外改动（手工段 {}，{}），第 {} 回合节点 {}'.format(seg['n'], seg['verified'], d['clock']['turn'], d['clock']['sop']))
        common_board.append_event(line.project, line.branch, last['event_seq'], event,
                                  dict(snapshot=seg['end_sha'], clock=d['clock']), dict(evidence='manual', manual=seg['n']), seg['copy'])
        idx = common_board.read_index(line.project, line.branch)
    seq = next(e['event_seq'] for e in idx['events'] if mine(e))
    for side in line.sides:
        if idx['views'][side]['event_seq'] < seq:
            with line.seat(side) as sch:
                common_board.mark_synced(line.project, line.branch, side, seq, _read_point(sch))


def _read_point(sch):
    import wire
    path = sch.s['links'].get('memory')
    if not path:
        return None
    m = wire.mem()[0].get(path)
    return dict(seq=m['seq'], snapshot=m['snapshot'])


def _grants(line, seats, seg):
    """作废了的批次没有执行，占用按证据释放。绑定在旧盘面上的单次授权用不了了，列出来。"""
    from host_adapter.authority import Authority
    released, stale = [], []
    for side, x in seats.items():
        if not Path(x['db'] + '.staff.sqlite').is_file():
            continue
        auth = Authority(SimpleNamespace(db=x['db']), None, project=line.project, branch=line.branch)
        for use in auth.ledger()['uses']:
            if use['status'] != 'held' or str(use['key']).startswith('publish:'):
                continue
            rows = [r[0] for r in line.reg.db.execute('select status from batch where instruction=?', (use['key'],))]
            if all(r in ('void', 'refused') for r in rows):
                auth.settle(use['key'], None, dict(not_executed=True, instruction=use['key'], source='execlog.manual',
                                                   why='盘面已被手工改动，这一批没有落子，执行账手工段 {}'.format(seg['n'])))
                released.append(use['key'])
        for gid, g in auth.ledger()['grants'].items():
            if not g['revoked'] and not g['persistent'] and any(g['left'].values()):
                stale.append(gid)
    return released, stale


def discard(project, caller, reason, save=None, restore_start=False, branch='main', token=None):
    """用户放弃手工改动，盘面以执行账终点为准。用户的文件不删不改。返回 {status, continue_from}，continue_from 是接着用的存档，
    相对对局目录。"""
    from roles import entry
    _caller(project, caller)
    need(isinstance(reason, str) and reason.strip(), 'reason_required', '放弃手工改动须写明用户原话 reason')
    with Line(project, branch) as line:
        setup, extra = line.setup_changed(), {}
        if setup is not None:
            need(restore_start, 'setup_changed', _setup_need()['text'], ['--restore-start'])
            extra = dict(your_save=_restore_setup(line, setup, reason, token).name)
        access.guard(line.project, caller, 'sync')
        entry._no_transition(line.project, '放弃手工走子')
        seats = line.seats()
        with _held(line, seats):
            for side, x in line.seats().items():
                files = [f['sha'] for f in line.manual.detect(line.reg, save)['files']]
                need(x['s']['snapshot'] not in files, 'already_received', '{} 已按这份盘面收下回执，不能放弃，请登记它'.format(side))
            try:
                got = line.manual.discard(line.reg, reason, save)
            except line.manual.Refused as e:
                raise RoleError(str(e), e.code, e.problems)
            except line.execlog.Busy as e:
                raise RoleError(str(e), 'ledger_busy')
            for side in line.sides:
                with line.seat(side) as sch:
                    path = sch.s['links'].get('memory')
                    if path:
                        store, _, _, batch = _mem()
                        batch.relink(path, store.get(path)['seq'], line.reg.intact)
                    sch.recheck_start('manual-discard')
                    if (path or sch.s['links'].get('plan')) and not sch.s['frozen'] and not sch.s['confirm']:
                        import wire
                        wire.sync(sch)
        path = Path(got['continue_from'])
        shown = str(path.relative_to(line.project)) if line.project in path.parents else path.name
        return dict(extra, status='discarded' if got['ignored'] else 'unchanged', ignored=got['ignored'],
                    continue_from=shown.replace('\\', '/'))
