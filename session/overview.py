"""状态查询、换会话交接、对手交接包和双方隔离检查。Python 3.6+。除交接记录和交接包外全部只读。"""
import hashlib
from pathlib import Path

import control
import workspace as ws
from workspace import need

STATUS = 'ocs-session-status/1'
HANDOFF = 'ocs-session-handoff/1'
RELAY = 'ocs-session-relay/1'
# 交接包是唯一发给对方的东西，只允许这些字段
RELAY_KEYS = {'schema', 'n', 'game_id', 'at', 'from', 'to', 'clock', 'segment', 'choice', 'pending',
              'base_snapshot', 'files', 'note'}
PENDING_KEYS = ('actor', 'choice', 'combat')
SELF = ('player', 'model', 'executor', 'tool', 'session')


def waiting_on(sch, c, closed=False):
    """现在等谁做什么。只读调度状态，不取新指令。"""
    s, ins = sch.s, sch.s['open']
    if closed:
        return dict(who='nobody', action='closed')
    if c['state'] == 'paused' and not (ins and ins['kind'] in control.RECEIPT_KINDS):
        return dict(who='player', action='resume', reason=c['reason'])
    if not ins:
        if s['stopped']:
            return dict(who='player', action='continue', reason=s['stopped'])
        if s['frozen']:
            return dict(who='executor', action='RECOVER', reason=s['frozen'].get('why'))
        return dict(who='session', action='step')
    kind = ins['kind']
    who = 'model' if kind == 'MODEL' else ins['to'] if kind == 'WAIT' else \
        ins.get('by', 'executor') if kind in control.RECEIPT_KINDS else 'player' if kind == 'STOP' else 'tool'
    return dict(who=who, action=kind, id=ins['id'], reason=ins.get('reason'))


def run_state(sch, c, closed=False):
    s = sch.s
    return 'closed' if closed else 'paused' if c['state'] == 'paused' else 'frozen' if s['frozen'] else \
        'stopped' if s['stopped'] else 'waiting' if s['open'] and s['open']['kind'] == 'WAIT' else 'running'


def memory_head(path):
    store, context = control.loop()[1].mem()[:2]
    m = store.get(path)
    return dict(scope=m['scope'], viewer=m['viewer'], seq=m['seq'], snapshot=m['snapshot'],
                simulation_only=m['simulation_only'], pending=m['checkpoint'].get('pending'),
                issues=context.issues(m))


def last_handoff(p):
    files = sorted(p['handoff'].glob('handoff-*.json')) if p['handoff'].is_dir() else []
    return files[-1] if files else None


def seat_status(root, sess, side, branch='main', review=False):
    p = ws.layout(root, sess, side, branch)
    out = dict(control='harness', identity=ws.identity(sess, side, branch),
               mode=ws.mode_of(sess, side, branch, review), assembled=p['run'].is_file(),
               authority=ws.authority(sess, side, branch), components=control.components(root, sess, side, branch),
               problems=[])
    if not out['assembled']:
        out.update(run_state='unassembled', next=dict(who='session', action='assemble'))
        return out
    closed = bool(sess.get('closed'))
    with control.Seat(root, side, branch, review) as seat:
        sch = seat.open()
        c = control.control_state(seat)
        out.update(scheduler=sch.status(), instruction=control.brief(sch.s['open']),
                   authority_live=control.current_authority(sch),
                   control_state=dict(state=c['state'], holder=c['holder'], scope=c['scope'], since=c['since'],
                                      reason=c['reason'], queued=len(c['queued'])),
                   run_state=run_state(sch, c, closed), next=waiting_on(sch, c, closed))
        snapshot = sch.s['snapshot']
        if sch.s['side'] != side or sch.s['branch'] != branch:
            out['problems'].append('调度库属于 {}/{}，与席位不符'.format(sch.s['side'], sch.s['branch']))
    if p['memory'].is_file():
        try:
            out['memory'] = memory_head(p['memory'])
            if out['memory']['snapshot'] != snapshot:
                out['problems'].append('记忆库盘面与调度器不一致')
            if out['mode'] in ('formal', 'plan_only'):
                out['problems'] += ['记忆库：' + x for x in out['memory']['issues']]
        except Exception as e:  # 记忆库的依赖缺失时状态查询照常返回
            out['problems'].append('记忆库无法读取：' + str(e))
    h = last_handoff(p)
    out['handoff'] = str(h) if h else None
    return out


def public_view(full):
    """给另一方看的部分：时钟、粗粒度状态、等的是不是对方。不含计划、事项、授权和任何路径。"""
    out = dict(control='harness', assembled=full['assembled'], run_state=full['run_state'])
    if full['assembled']:
        sch = full['scheduler']
        who = full['next']['who']
        out.update(clock=sch['clock'], node=sch['node'],
                   waiting_on=full['identity']['side'] if who in SELF else who)
        if out['run_state'] not in ('closed', 'paused', 'stopped', 'waiting'):
            out['run_state'] = 'running'
    return out


def status(root, viewer=None, review=False):
    """全局运行状态。viewer 给出时，只有该方的席位是完整的，另一方只给公开部分。"""
    root = Path(root).resolve()
    sess = ws.load(root)
    need(viewer is None or viewer in sess['sides'], 'bad_side', '没有这一方：' + str(viewer))
    need(viewer is None or sess['seats'][viewer]['control'] == 'harness', 'not_managed',
         str(viewer) + ' 不由本机代管，没有可查询的席位')
    bound = ws.check_bindings(root, sess)
    out = dict(protocol=STATUS, game_id=sess['game_id'], title=sess.get('title', ''), game=sess['game'],
               mode='review' if review else sess['mode'], revision=sess['revision'], closed=sess.get('closed'),
               sides=sess['sides'], viewer=viewer, versions=ws.versions(sess),
               bindings=dict(ok=bound['ok'], problems=bound['problems']), seats={})
    for side in sess['sides']:
        if sess['seats'][side]['control'] != 'harness':
            out['seats'][side] = dict(control='opponent')
            continue
        full = seat_status(root, sess, side, 'main', review)
        if viewer in (None, side):
            full['branches'] = [dict(seat_status(root, sess, side, b['id'], review), origin=b.get('from'))
                                for b in sess.get('branches', []) if b['side'] == side]
            out['seats'][side] = full
        else:
            out['seats'][side] = public_view(full)
    return out


# 换会话交接 ------------------------------------------------------------
def handoff(root, side, branch='main', note=''):
    """写一份可恢复的交接记录：新会话凭它知道停在哪、等谁、凭什么继续。"""
    root = Path(root).resolve()
    with control.Seat(root, side, branch) as seat:
        ws.guard(seat.mode, 'handoff')
        sch = seat.open()
        s, c = sch.s, control.control_state(seat)
        ins = s['open']
        nxt = waiting_on(sch, c)
        body = dict(
            schema=HANDOFF, at=ws.now(), identity=ws.identity(seat.sess, side, branch), mode=seat.mode,
            versions=ws.versions(seat.sess), note=note,
            scheduler=dict(seq=sch.seq, clock=dict(s['clock']), snapshot=s['snapshot'], instruction=ins,
                           pending=s['pending'], frozen=bool(s['frozen']), stopped=s['stopped'],
                           plans={k: dict(status=v['status'], version=v['version']) for k, v in s['plans'].items()},
                           items={k: v['status'] for k, v in s['items'].items()},
                           journal_tail=[dict(seq=j['seq'], kind=j['kind']) for j in sch.journal(8)]),
            authority=control.current_authority(sch),
            control=dict(state=c['state'], holder=c['holder'], scope=c['scope'], reason=c['reason'],
                         queued=c['queued']),
            links={k: s['links'].get(k) for k in ('memory', 'plan', 'work', 'executor', 'batches')},
            next=dict(nxt, order=str(Path(s['links']['work']) / ins['id']) if ins and ins['kind'] == 'MODEL'
                      and s['links'].get('work') else None))
        if seat.p['memory'].is_file():
            try:
                m = memory_head(seat.p['memory'])
                body['memory'] = dict(seq=m['seq'], snapshot=m['snapshot'], pending=m['pending'])
            except Exception as e:
                body['memory'] = dict(error=str(e))
        seat.p['handoff'].mkdir(parents=True, exist_ok=True)
        n = len(list(seat.p['handoff'].glob('handoff-*.json'))) + 1
        body['n'] = n
        body['digest'] = hashlib.sha256(ws.canon(body).encode('utf8')).hexdigest()[:16]
        path = seat.p['handoff'] / 'handoff-{:04d}.json'.format(n)
        ws.write_json(path, body)
    return dict(handoff=str(path), n=n, next=body['next'], digest=body['digest'])


def resume_check(root, side, branch='main', review=False):
    """新会话续接前的核对：交接记录与现场是否连续。只读，不取新指令。"""
    root = Path(root).resolve()
    sess = ws.load(root)
    p = ws.layout(root, sess, side, branch)
    path = last_handoff(p)
    need(path, 'no_handoff', '没有交接记录。先用 handoff 写一份，或直接看 status')
    h = ws.read_json(path)
    body = {k: v for k, v in h.items() if k != 'digest'}
    diff = []
    if hashlib.sha256(ws.canon(body).encode('utf8')).hexdigest()[:16] != h.get('digest'):
        diff.append('交接记录被改动过')
    now = ws.versions(sess)
    for k in ('module', 'start_vsav', 'scenario', 'scenario_sha', 'rules'):
        if now[k] != h['versions'].get(k):
            diff.append('绑定已变：' + k)
    diff += ws.check_bindings(root, sess)['problems']
    with control.Seat(root, side, branch, review) as seat:
        sch = seat.open()
        s, was = sch.s, h['scheduler']
        c = control.control_state(seat)
        moved = sch.seq - was['seq']
        if moved < 0:
            diff.append('调度库比交接记录旧（{} < {}）。档案不连续，不能续接'.format(sch.seq, was['seq']))
        elif moved == 0:
            if ws.canon(s['open']) != ws.canon(was['instruction']):
                diff.append('序号相同但当前指令不同')
            if s['snapshot'] != was['snapshot']:
                diff.append('序号相同但盘面指纹不同')
        if seat.p['memory'].is_file() and 'seq' in h.get('memory', {}):
            try:
                m = memory_head(seat.p['memory'])
                if m['seq'] < h['memory']['seq']:
                    diff.append('记忆库比交接记录旧。档案不连续，不能续接')
            except Exception as e:
                diff.append('记忆库无法读取：' + str(e))
        return dict(ok=not diff, continuous=moved >= 0, advanced_by=moved, handoff=str(path), n=h['n'],
                    differences=diff, instruction=s['open'], next=waiting_on(sch, c, bool(sess.get('closed'))),
                    control=dict(state=c['state'], holder=c['holder']), note=h.get('note', ''),
                    how='核对无误后用 step 取当前指令。step 在结果报回前重复调用返回同一条')


# 对手交接包 ------------------------------------------------------------
def relay(root, side, files=(), copy=False, note=''):
    """本方调度器在等对方时，生成发给对方的交接包。只含公开字段，文件只记指纹（可选复制副本）。"""
    root = Path(root).resolve()
    with control.Seat(root, side) as seat:
        ws.guard(seat.mode, 'relay')
        sch = seat.open()
        s, ins = sch.s, sch.s['open']
        other = next(x for x in s['sides'] if x != side)
        need(ins and ins['kind'] == 'WAIT' and ins.get('to') == other, 'nothing_to_relay',
             '当前没有等对方的指令。先 step 到 WAIT')
        shared = ws.common(root)['shared']
        shared.mkdir(parents=True, exist_ok=True)
        n = len(list(shared.glob('relay-*.json'))) + 1
        listed, private = [], []
        for f in files:
            f = Path(f).resolve()
            need(f.is_file(), 'missing_file', '找不到文件：' + str(f))
            entry = dict(name=f.name, sha256=ws.sha(f), bytes=f.stat().st_size)
            if copy:
                target = shared / 'relay-{:04d}-{}'.format(n, f.name)
                target.write_bytes(f.read_bytes())
                entry['copy'] = target.name
            listed.append(entry)
            private.append(dict(entry, path=str(f)))
        p = ins.get('pending') or {}
        packet = {'schema': RELAY, 'n': n, 'game_id': seat.sess['game_id'], 'at': ws.now(), 'from': side,
                  'to': other, 'clock': dict(turn=s['clock']['turn'], sop=s['clock']['sop']),
                  'segment': sch.row()['segment'], 'choice': ins.get('choice'),
                  'pending': {k: p[k] for k in PENDING_KEYS if k in p}, 'base_snapshot': s['snapshot'],
                  'files': listed, 'note': note}
        path = shared / 'relay-{:04d}-{}.json'.format(n, side)
        ws.write_json(path, packet)
        ws.append_jsonl(seat.p['handoff'] / 'relay.jsonl',
                        dict(n=n, at=packet['at'], packet=str(path), instruction=ins['id'],
                             snapshot=s['snapshot'], files=private))
    return dict(packet=str(path), to=other, fields=sorted(packet))


def inbox(root, side):
    """发给本方的交接包。"""
    root = Path(root).resolve()
    sess = ws.load(root)
    need(side in sess['sides'], 'bad_side', '没有这一方：' + str(side))
    shared = ws.common(root)['shared']
    out = []
    for f in sorted(shared.glob('relay-*.json')) if shared.is_dir() else []:
        packet = ws.read_json(f)
        if packet.get('to') == side:
            out.append(packet)
    return out


# 双方隔离检查 ------------------------------------------------------------
def tree(folder):
    return [f for f in sorted(Path(folder).rglob('*')) if f.is_file()] if Path(folder).is_dir() else []


def audit(root):
    """双方代管时的隔离检查。返回 problems，空表为通过。只读。"""
    root = Path(root).resolve()
    sess = ws.load(root)
    managed = [x for x in sess['sides'] if sess['seats'][x]['control'] == 'harness']
    problems, checked = [], dict(seats=[], shared=0, files=0)
    owned = {}
    for side in managed:
        for top in ('sides', 'sim'):
            for f in tree(root / top / side):
                checked['files'] += 1
                # 只比数据库、方案和模型输入。空的控制文件双方本来就一样
                if f.suffix == '.sqlite' or f.parent.name == 'plan' or 'run.work' in f.parts:
                    owned.setdefault(ws.sha(f), set()).add(side)
        seat_plan = sess['seats'][side].get('plan')
        for other in managed:
            if other != side and seat_plan:
                full = str(ws.resolve(root, seat_plan))
                if any(full.startswith(str(root / top / other)) for top in ('sides', 'sim')):
                    problems.append('{} 的方案文件放在 {} 的目录里'.format(side, other))
        for ident in [i for i in ws.identities(sess) if i['side'] == side]:
            p = ws.layout(root, sess, side, ident['branch'])
            checked['seats'].append(ident['key'])
            if p['run'].is_file():
                with control.Seat(root, side, ident['branch'], True) as seat:
                    s = seat.open().s
                    if s['side'] != side:
                        problems.append('{} 的调度库实际属于 {}'.format(ident['key'], s['side']))
                    plan = s['links'].get('plan')
                    if plan and Path(plan).is_file() and ws.read_json(plan).get('side') not in (None, side):
                        problems.append('{} 接的方向台方案属于另一方'.format(ident['key']))
            if p['memory'].is_file():
                try:
                    m = control.loop()[1].mem()[0].get(p['memory'])
                    if m['viewer'] != side:
                        problems.append('{} 的记忆库视角是 {}'.format(ident['key'], m['viewer']))
                    bad = sorted(k for k, r in m['records'].items() if r['visibility'] not in (side, 'public'))
                    if bad:
                        problems.append('{} 的记忆库里有另一方可见性的记录：{}'.format(ident['key'], '、'.join(bad[:5])))
                except Exception as e:
                    problems.append('{} 的记忆库无法读取：{}'.format(ident['key'], e))
    for digest, sides in owned.items():
        if len(sides) > 1:
            problems.append('双方目录里有内容相同的文件（{}…），可能共用了私有资料'.format(digest[:12]))
    shared = ws.common(root)['shared']
    for f in tree(shared):
        checked['shared'] += 1
        if f.suffix != '.json':
            continue
        try:
            packet = ws.read_json(f)
        except ValueError:
            problems.append('shared 里有无法解析的文件：' + f.name)
            continue
        extra = sorted(set(packet) - RELAY_KEYS) if isinstance(packet, dict) else ['非对象']
        if extra:
            problems.append('{} 含交接包不允许的字段：{}'.format(f.name, '、'.join(extra)))
        elif set(packet.get('pending') or {}) - set(PENDING_KEYS):
            problems.append('{} 的 pending 含不公开的字段'.format(f.name))
    return dict(ok=not problems, managed=managed, checked=checked, problems=problems)
