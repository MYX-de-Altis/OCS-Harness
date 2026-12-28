"""把调度器接到记忆库和方向台。Python 3.6+。

方向台是 L4、方向和 L3 的来源，记忆库是盘面、待决和各层记录的来源，调度器只管流程。
同步方向固定为 方向台 → 记忆库 → 调度器。本模块不改存档，不代任何一方作决定。
"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import scheduler
import harness_imports
from ledger import canon, digest, need

HERE = Path(__file__).resolve().parent
MEMORY = HERE.parent / 'memory'
BOARD = HERE.parent / 'directions'
NODE = Path.home() / '.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node.exe'
REUSE = '已有有效 L3'


def read(path):
    return json.loads(Path(path).read_text('utf-8-sig'))


def write(path, data):
    with open(str(path), 'x', encoding='utf8') as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def mem():
    """记忆库模块按其自身约定用裸名导入。放在搜索路径末尾，避免与本目录的 cli 重名。"""
    if str(MEMORY) not in sys.path:
        sys.path.append(str(MEMORY))
    import batch
    import context
    import rules
    import store
    return store, context, rules, batch


# 方向台 ---------------------------------------------------------------
def node():
    for c in (os.environ.get('OCS_NODE'), shutil.which('node'), str(NODE)):
        if c and Path(c).is_file():
            return c
    raise ValueError('找不到 node。请设置环境变量 OCS_NODE')


def l3(*args):
    p = subprocess.run([node(), str(BOARD / 'l3.cjs')] + [str(a) for a in args],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return p.returncode, p.stdout.decode('utf8', 'replace'), p.stderr.decode('utf8', 'replace').strip()


def board(plan):
    """方向台方案的现状：缺项、各方向 L3 是否有效、依据指纹。"""
    code, out, err = l3('status', plan)
    need(code == 0, '方向台方案无法读取：' + err)
    st = json.loads(out)
    doc = read(plan)
    st['blocking'] = [p for p in st['problems'] if not p.startswith(REUSE)]
    st['goals'] = [g for g in doc['goals'] if g.get('active')]
    st['links'] = {d['id']: sorted(d.get('goals', [])) for d in doc['directions']}
    st['sha'] = doc.get('sha')
    st['side'] = doc.get('side')
    st['file'] = hashlib.sha256(Path(plan).read_bytes()).hexdigest()[:16]
    return st, doc


def patch(doc, s):
    """把方向台的 L4、方向和 L3 转成记忆库的一份补丁。内容没变的记录不出新版本。"""
    need(doc.get('side') == s['viewer'], '方向台方案的阵营与记忆库视角不符')
    rec = s['records']
    cam = next(k for k, r in rec.items() if r['kind'] == 'campaign' and r['until'] is None)
    source = 'directions:' + str(doc.get('sha') or 'manual')[:12]
    changes = []

    def put(key, kind, title, links, data, note=None, keep=()):
        old = rec.get(key)
        extra = {} if note is None else dict(note=note)
        if not old:
            changes.append(dict(id=key, expect_rev=0, record=dict(
                id=key, rev=1, level='M3', kind=kind, scope=s['scope'], visibility=s['viewer'], since=s['seq'],
                until=None, source=source, title=title, links=links, data=data), **extra))
            return
        need(old['kind'] == kind and old['until'] is None, '记忆库里已有同名的其他记录 ' + key)
        data = {k: v for k, v in data.items() if k not in keep}
        if old['title'] != title or old['links'] != links or any(old['data'].get(k) != v for k, v in data.items()) \
                or note is not None and s['notes'].get(key) != note:
            changes.append(dict(id=key, expect_rev=old['rev'], title=title, links=links, data=data, **extra))

    for g in doc['goals']:
        due = ['期限 ' + g['due']] if g.get('due') else []
        put(g['id'], 'grand', g['name'], [cam], dict(
            status='active' if g.get('active') else 'inactive', priority=int(g.get('priority') or 0),
            success=g.get('success') or '未写达成条件', review_when=due), keep=('review_when',))
    on_board = set()
    for d in doc['directions']:
        st = d.get('strategy')
        sid = 'S-' + d['id']
        on_board.update((d['id'], sid))
        axes = ['{},{} → {},{}'.format(*(list(a[0]) + list(a[-1]))) for a in d.get('axes', []) if len(a) > 1]
        put(d['id'], 'direction', d['name'], sorted(d.get('goals', [])), dict(
            status='live' if st else 'draft', axes=axes, grand_ids=sorted(d.get('goals', [])),
            strategy_id=sid if st else None, predecessors=[]), keep=('predecessors',))
        if st:
            lines = ['## ' + d['name'], '', '来源：' + ('模型划定' if st.get('by') == 'model' else '玩家改写')]
            for name, key in (('角色', 'role'), ('兵力配比', 'effort'), ('支点', 'pivot'), ('侧翼', 'flanks'),
                              ('补给', 'supply'), ('未采用的方案', 'alternatives'), ('依据指纹', 'basis')):
                if st.get(key) not in (None, ''):
                    lines.append('- {}：{}'.format(name, st[key]))
            put(sid, 'strategy', d['l3'], [d['id']], dict(
                status='active', direction=d['id'], intent='；'.join(st.get('objectives') or []) or d['l3'],
                limits=list(st.get('limits') or []), reason=st.get('reason') or '玩家改写，未写理由',
                review_when=list(st.get('review_when') or [])), note='\n'.join(lines))
        elif sid in rec and rec[sid]['until'] is None and rec[sid]['data']['status'] == 'active':
            changes.append(dict(id=sid, expect_rev=rec[sid]['rev'], data=dict(status='superseded')))
    gone = sorted(k for k, r in rec.items() if r['until'] is None and k not in on_board and
                  (r['kind'] == 'direction' and r['data']['status'] == 'live' or
                   r['kind'] == 'strategy' and r['data']['status'] == 'active'))
    return dict(expected_seq=s['seq'], source=source, reason='方向台同步 L4、方向与 L3', changes=changes), gone


def push(links):
    """方向台 → 记忆库。返回改动的记录和方向台上已不存在、需玩家处理的旧记录。"""
    if not (links.get('memory') and links.get('plan')):
        return dict(changed=[], not_on_board=[])
    store = mem()[0]
    p, gone = patch(read(links['plan']), store.get(links['memory']))
    if p['changes']:
        store.change(links['memory'], p)
    return dict(changed=[c['id'] for c in p['changes']], not_on_board=gone)


# 盘面有没有在写入入口之外走动 --------------------------------------------------
def board_moved(links):
    """执行账终点与现在的存档不同时返回说明，逐行。没有登记执行账、是试算线或没有改动时为空表。只读。"""
    path = (links or {}).get('execlog')
    if not path or links.get('trial') or not Path(path).is_file():
        return []
    import formal_write
    execlog, _ = formal_write.registry()
    import manual
    reg = execlog.Registry(path)
    try:
        return manual.describe(manual.detect(reg))
    except (ValueError, OSError, sqlite3.Error) as e:
        return ['核对执行账终点时出错：{}'.format(e)]
    finally:
        reg.close()


# 调度器所需的事实 ---------------------------------------------------------
def facts(sch):
    """从方向台和记忆库取调度器要用的现状，格式与报回结果相同。"""
    s = sch.s
    links = s['links']
    out = dict(facts={}, plans={}, invalidate=[], warnings=[])
    moved = board_moved(links)
    if moved:
        out['problems'] = moved
    snapshot = None
    if links.get('memory'):
        store, context = mem()[:2]
        m = store.get(links['memory'])
        cp = m['checkpoint']
        snapshot = m['snapshot']
        moved = s['facts'].get('memory.seq') != m['seq']
        if snapshot and moved:
            out['snapshot'] = snapshot
        if moved and (cp.get('pending') or not (s['pending'] or {}).get('choice') == 'ruling'):
            out['pending'] = cp.get('pending')
        if cp.get('first') in s['sides'] and s['clock']['first'] is None and s['clock']['sop'] >= 2:
            out['first'] = cp['first']
        out['facts']['memory.seq'] = m['seq']
        out['problems'] = out.get('problems', []) + ([] if links.get('trial') else context.issues(m))
        if '先手或阶段待核' in out['problems'] and cp.get('first') is None:       # 写明由谁补，不代为猜测
            known = s['clock']['first']
            out['problems'].append('记忆库缺本回合先手：' + (
                '调度器已记为 {}，由下一次 ADVANCE 随 phase 动作写入'.format(known) if known else
                '中途入局由启动阶段的入场信息 first 给出；本回合尚未决定的由先手环节定出'))
        if cp.get('phase') is not None and cp['phase'] != s['clock']['sop']:
            out['problems'].append('记忆库阶段 {} 与调度器时点 {} 不符'.format(cp['phase'], s['clock']['sop']))
        if not moved and snapshot != s['snapshot']:
            out['problems'].append('记忆库盘面落后于调度器。记忆库只能同步 turn.py 的已发布批次')
    if links.get('plan'):
        st = board(links['plan'])[0]
        out['directions'] = [d['id'] for d in st['directions']]
        out['facts'].update({'board.goals': digest(st['goals']), 'board.org': digest(st['links']),
                             'board.blocking': st['blocking']})
        out['warnings'] += st['warnings']
        if snapshot and st['sha'] and st['sha'] != snapshot:
            out['warnings'].append('方向台方案取自另一份存档，敌我兵力可能已过时')

        def player(key, ok, fact):
            cur = s['plans'].get(key, dict(status='missing', version=0))
            if ok and (cur['status'] != 'valid' or s['facts'].get(fact) != out['facts'][fact]):
                out['plans'][key] = dict(status='valid', version=cur['version'] + 1)
            elif not ok and cur['status'] == 'valid':
                out['invalidate'].append(key)
        if s['authors'].get('L4') == 'player':
            player('L4', bool(st['goals']), 'board.goals')
        if s['authors'].get('ORG') == 'player':
            player('ORG', bool(st['directions']) and not st['blocking'], 'board.org')
        for d in st['directions']:
            key = 'L3:' + d['id']
            cur = s['plans'].get(key, dict(status='missing', version=0))
            out['facts']['basis:' + d['id']] = d.get('basis')
            body = dict(watch=['basis:' + d['id']])
            ok = bool(d['l3']) and not d['stale']
            if ok and cur['status'] != 'valid':
                body.update(status='valid', version=cur['version'] + 1)
            elif not ok and cur['status'] == 'valid':
                out['invalidate'].append(key)
            out['plans'][key] = body
    return out


def effective(sch, r):
    """这份现状与调度器已知的有没有差别。没有差别就不写日志。"""
    s = sch.s
    return bool(r.get('invalidate') or any('status' in p or p.get('watch') != s['plans'].get(k, {}).get('watch')
                                           for k, p in r['plans'].items())
                or any(s['facts'].get(k) != v for k, v in r['facts'].items())
                or any(k in r and r[k] != cur for k, cur in (('snapshot', s['snapshot']), ('pending', s['pending']),
                                                             ('directions', s['directions'])))
                or 'first' in r)


def clean(r):
    return {k: v for k, v in r.items() if k not in ('problems', 'warnings')}


# 调度器调用的核算工具 ------------------------------------------------------
def open_(db):
    """打开对局并登记本进程的核算工具。L3 由方向台校验，turn.py 的回执由批次文件核对。"""
    sch = scheduler.Scheduler(db)
    if sch.s:
        links = sch.s['links']
        if links.get('plan'):
            sch.tools.setdefault('check:L3', lambda payload: board_check(sch, payload))
        if links.get('executor', 'turn.py') == 'turn.py' and (links.get('memory') or links.get('executor')):
            sch.tools.setdefault('receipt', lambda payload: turn_receipt(sch, payload))
    return sch


def board_check(sch, payload):
    """方向台校验模型的 L3 答复。通过则生成新方案并写进记忆库，结论由调度器记账。"""
    ins, r = payload['instruction'], payload['report']
    links = sch.s['links']
    reply = (r.get('input') or {}).get('reply')
    need(reply and Path(reply).is_file(), 'L3 答复须以 input.reply 给出文件路径')
    folder = Path(links['work']) / ins['id']
    folder.mkdir(parents=True, exist_ok=True)
    target = next(folder / 'plan-l3-{}.json'.format(n) for n in range(1, 99)
                  if not (folder / 'plan-l3-{}.json'.format(n)).exists())
    code, out, err = l3('submit', links['plan'], reply, target)
    by = 'directions/l3.cjs'
    if code != 0:
        sch.last = dict(accepted=False, defect=err)
        return dict(ok=False, defects=[err], by=by)
    links['plan'] = str(target)
    pushed = push(links)
    live = clean(facts(sch))
    live['plans'].get(ins['focus'], {}).pop('status', None)
    live['plans'].get(ins['focus'], {}).pop('version', None)
    if ins['focus'] in live['invalidate']:
        live['invalidate'].remove(ins['focus'])
    bind_board(sch, ins, live)
    sch.last = dict(accepted=True, plan=str(target), gaps=out.strip().splitlines()[:-1], memory=pushed)
    return dict(ok=True, defects=[], by=by, apply=live)


def by_player(ins, r):
    """玩家自己动手的一步：没有写入入口的批次目录可核。天气仍须原生回执。"""
    return ins.get('by') == 'player' and not r.get('source') and not ins.get('weather')


def player_receipt(r, reg):
    """玩家的回执，来源如实记为 player。报成功时只核一件事：所报的盘面指纹是执行账认得出的一份存档，而且接着终点走
    （见 vassal/manual.py）。只有口头说法的不收。走得合不合规则不核。reg 是执行账。"""
    import manual
    if r.get('status') == 'confirmed':
        digest, head = r.get('snapshot'), reg.head()
        if not (digest and digest == head and any(m['end_sha'] == digest for m in reg.manuals())):
            hit = next((f for f in manual.detect(reg)['files'] if digest and f['sha'] == digest), None)
            need(hit, '玩家回执报的盘面 {} 不在认得出的存档里。先把盘面存在初设存档或对局目录旁边再报，'
                      '或用 manual-register --save 指明。若是执行器落的子，turn.py 的回执须以 source 给出批次目录'.format(str(digest)[:12]))
            found = manual.detect(reg, hit['path'])
            need(found['status'] == 'changed' and found['lineage']['state'] == 'after',
                 '玩家回执的盘面接不上执行账终点：' + '；'.join(manual.describe(found)))
    return dict({k: v for k, v in r.items() if k in scheduler.RECEIPT}, by='player')


def turn_receipt(sch, payload):
    """从 turn.py 的批次目录读回执。只读，不信任报回的字段。"""
    cli = harness_imports.load('loop/cli.py')          # 裸名 cli 有十余份，按路径取
    ins, r = payload['instruction'], payload['receipt']
    path = sch.s['links'].get('execlog')
    if by_player(ins, r) and path and Path(path).is_file():        # 没有执行账可对时，仍须给出批次目录
        import formal_write
        execlog, _ = formal_write.registry()
        reg = execlog.Registry(path)
        try:
            return player_receipt(r, reg)
        finally:
            reg.close()
    need(r.get('source') and Path(r['source']).is_dir(), 'turn.py 的回执须以 source 给出批次目录')
    v = cli.receipt(r['source'])
    base = ins
    want = base['to']['sop'] if base['kind'] == 'ADVANCE' else base['clock']['sop']
    if v['status'] == 'confirmed' and sch.s['links'].get('native', True) and v['native_sop'] != want:
        v.update(status='unclear', why='模组回合轨在 {}，调度器预期 {}'.format(v['native_sop'], want))
    bad = ungated(sch, r['source'], ins, payload.get('snapshot')) if v['status'] == 'confirmed' else []
    if bad:
        v.update(status='unclear', why='；'.join(bad))
    v['by'] = 'vassal/turn.py 回放比对'
    return v


def ungated(sch, batch_dir, ins=None, snapshot=None):
    """正式线的批次目录须是写入入口执行账里本条指令已发布的批次。返回缺陷列表，试算线为空。"""
    import formal_write
    ins = ins if ins is not None else sch.s['open'] or {}
    snapshot = snapshot if snapshot is not None else sch.s['snapshot']
    return formal_write.problems(sch.s['links'], ins, batch_dir, snapshot)


# 建立 ----------------------------------------------------------------
def link(db, base=None, memory=None, plan=None, turn=None, work=None, trial=False, native=True):
    need(memory or plan, '至少接一个：记忆库或方向台方案')
    cfg = dict(base or {})
    links = dict(cfg.get('links', {}))
    db = Path(db).resolve()
    links.update(work=str(Path(work).resolve() if work else db.with_suffix('.work')), trial=bool(trial),
                 native=bool(native))
    if plan:
        st = board(plan)[0]
        links['plan'] = str(Path(plan).resolve())
        cfg['l3_round'] = True
        cfg.setdefault('side', st['side'])
        cfg.setdefault('directions', [d['id'] for d in st['directions']])
    if scheduler.startup_required() or cfg.get('startup'):
        need(cfg.get('startup'), '没有启动档案：每个项目都要先完成启动阶段（startup/cli.py）')
        ref = scheduler.startup_ref(cfg['startup'])
        if memory:
            record_startup(memory, ref)
    if memory:
        store = mem()[0]
        m = store.get(memory)
        links['memory'] = str(Path(memory).resolve())
        cp = m['checkpoint']
        cam = next(r['data'] for r in m['records'].values() if r['kind'] == 'campaign' and r['until'] is None)
        game, branch = m['scope'].split('/')
        need(cfg.get('side', m['viewer']) == m['viewer'], '记忆库视角与方向台或配置的阵营不符')
        cfg.update(game=game, branch=branch, side=m['viewer'], sides=list(store.sides(m)), module=cam.get('module'))
        cfg.setdefault('permission', 'execute' if cam['side_permissions'].get(m['viewer']) == 'execute'
                       and not trial else 'plan_only')
        clock = dict(cfg.get('clock', {}))
        clock.setdefault('sop', cp.get('phase') or 0)
        clock.setdefault('first', cp.get('first') if cp.get('first') in store.sides(m) else None)
        cfg.update(clock=clock, snapshot=m['snapshot'], pending=cp.get('pending'))
    if turn is not None:
        cfg.setdefault('clock', {})['turn'] = turn
    cfg['links'] = links
    sch = scheduler.Scheduler(db)
    sch.init(cfg)
    out = sch.status()
    out['memory'] = push(links)
    sch.db.close()
    return out


def record_startup(memory, ref):
    """把启动阶段查到的规则组合、战役和增援日程写进记忆库。已写过同一份启动档案时不重写。"""
    from startup import package
    store = mem()[0]
    m = store.get(memory)
    mark = 'startup ' + ref['id']
    rules = next(r for r in m['records'].values() if r['kind'] == 'rules' and r['until'] is None)
    if rules['data'].get('coverage') == mark:
        return False
    patch = package.Package.open(ref['project'], ref['seal']).memory_patch(m)
    store.change(memory, patch)
    return True


# 逐步推进 --------------------------------------------------------------
def focus(sch, ins, m):
    """调度器的焦点换成记忆库的记录号。"""
    key, rec = ins.get('focus'), m['records']
    if ins['level'] == 'L3':
        return key.split(':', 1)[1]
    if ins['level'] == 'L2':
        turn = int(key.split(':')[1])
        return next((k for k, r in rec.items() if r['kind'] == 'turn' and r['until'] is None
                     and r['data']['turn'] == turn), None)
    item = sch.s['items'].get(key, {})
    return item.get('memory') or (key if key in rec else None)


def order(sch, ins):
    """给一次模型调用备料：方向台的 L3 请求和记忆库组装的输入。已备过的不重做。"""
    links = sch.s['links']
    folder = Path(links['work']) / ins['id']
    folder.mkdir(parents=True, exist_ok=True)
    out = dict(folder=str(folder), files={})
    if ins['level'] == 'L3' and links.get('plan'):
        req = folder / 'request.json'
        if not req.exists():
            code, _, err = l3('request', links['plan'], req)
            need(code == 0, '方向台不能导出 L3 请求：' + err)
        out['files'].update(request=str(req), reply=str(folder / 'reply.json'))
        out['note'] = '一份请求覆盖全部方向。按 directions/L3.md 填写 reply.json 后用 l3 命令提交'
    if links.get('memory'):
        store, context, rules = mem()[:3]
        target = folder / 'context.json'
        if not target.exists():
            m = store.get(links['memory'])
            item = sch.s['items'].get(ins.get('focus'), {})
            tries = [(ins['profile'], focus(sch, ins, m))]
            if ins['level'] == 'L3':
                tries.append(('grand_strategy', None))  # 尚无 L3 的草案方向，记忆库按方向取不出输入
            for profile, target_id in tries:
                try:
                    packet = context.assemble(m, rules.load(), profile, target_id, item.get('topics', ()),
                                              item.get('tags', ()), assets=item.get('assets', ()))
                    write(target, packet)
                    out.pop('context_error', None)
                    break
                except (ValueError, KeyError, TypeError, OSError) as e:
                    out['context_error'] = str(e)
        if target.exists():
            out['files']['context'] = str(target)
            out['context_profile'] = read(target)['profile']
    return out


def sync(sch):
    """方向台、记忆库 → 调度器。进行中的模型调用和执行不打断，此时返回 None。"""
    cur = sch.s['open']
    if cur and not (cur['kind'] in ('VALIDATE', 'SURVEY', 'CLOSE') or
                    cur['kind'] == 'WAIT' and cur['choice'] in ('plan', 'unresolved')):
        bind_journal(sch)
        return None
    live = facts(sch)
    if effective(sch, live):
        sch.note(clean(live), 'sync')
    bind_journal(sch)
    return live


def step(sch, limit=50):
    """取下一条需要外部动手的指令。起点校验和方向台、记忆库的状态同步由本函数直接完成。"""
    links = sch.s['links']
    for _ in range(limit):
        live = sync(sch)
        ins = sch.next()
        if ins['kind'] == 'VALIDATE':
            bad = (live or facts(sch)).get('problems', [])
            sch.report(dict(id=ins['id'], status='failed' if bad else 'ok', reason='；'.join(bad)))
            continue
        out = dict(instruction=ins)
        if live and live.get('warnings'):
            out['warnings'] = live['warnings']
        if ins['kind'] == 'MODEL':
            out['order'] = order(sch, ins)
        if ins['kind'] == 'WAIT' and ins['choice'] == 'plan' and links.get('plan'):
            out['board'] = dict(plan=links['plan'], blocking=sch.s['facts'].get('board.blocking', []),
                                note='在方向台补齐后导出新方案，用 board 命令接入')
        return out
    raise ValueError('同步未能收敛')


def submit_l3(sch, reply):
    """提交模型的 L3 答复。校验由调度器调用方向台完成，这里只转交文件并返回结果。"""
    out = report_l3(sch, reply)
    out['next'] = step(sch)
    return out


def report_l3(sch, reply):
    """把 L3 答复文件报给调度器，返回方向台的校验结果。不取下一条指令。"""
    ins = sch.s['open']
    need(ins and ins['kind'] == 'MODEL' and ins['level'] == 'L3', '当前指令不是划定 L3')
    need(sch.s['links'].get('plan') and 'check:L3' in sch.tools, '没有接方向台方案')
    doc = read(reply)
    cand = {k: [v.get('role'), v.get('effort'), v.get('l3')] for k, v in (doc.get('directions') or {}).items()}
    cand['deferred'] = sorted(str(x.get('goal')) for x in doc.get('deferred') or [])
    sch.last = None
    sch.report(dict(id=ins['id'], candidate=cand, proposal=dict(reply=str(reply)),
                    input=dict(reply=str(Path(reply).resolve()))))
    return dict(sch.last or dict(accepted=False, defect='该答复在相同依据下已被否决，未再送方向台'))


def use_board(sch, plan):
    """玩家在方向台改过方案后接入新文件。"""
    code, _, err = l3('status', plan)
    need(code == 0, '方向台方案无法读取：' + err)
    cur = sch.s['open']
    need(not cur or cur['kind'] not in ('MODEL', 'EXECUTE', 'RECOVER', 'ADVANCE', 'TOOL', 'SETTLE'),
         '当前指令正在办理，先报回结果')
    old = sch.s['links'].get('plan')
    sch.s['links']['plan'] = str(Path(plan).resolve())
    try:
        pushed = push(sch.s['links'])
    except Exception:
        sch.s['links']['plan'] = old
        raise
    sch.note(clean(facts(sch)), 'board')
    return dict(memory=pushed, next=step(sch))


def executed(sch, batch_dir):
    """执行器是 vassal/turn.py 时：调度器从批次目录核对回执，入账后再把批次同步进记忆库。"""
    ins = sch.s['open']
    need(ins and ins['kind'] in ('EXECUTE', 'RECOVER', 'ADVANCE'), '当前指令不需要执行回执')
    need('receipt' in sch.tools, '没有登记 turn.py 的回执核对')
    bad = ungated(sch, batch_dir, ins)
    need(not bad, '正式线拒收该批次：' + '；'.join(bad))
    before = sch.s['snapshot']
    sch.report(dict(id=ins['id'], status='confirmed', source=str(Path(batch_dir).resolve())))
    frozen = sch.s['frozen']
    synced = after_receipt(sch, before, batch_dir)
    return dict(receipt='unclear' if frozen else 'confirmed', why=frozen and frozen['why'], memory_seq=synced,
                next=step(sch))


def booked(sch, batch_dir):
    """这个已发布批次的事件是否都已记入正式账。没有批次文件（没有落子的回执）时为假。"""
    path = Path(batch_dir) / 'request.json'
    events = [a['event'] for a in read(path)['request']['actions']] if path.is_file() else []
    return bool(events) and set(events) <= set(sch.s['seen_events'])


def after_receipt(sch, before, batch_dir):
    """回执入账后，把 turn.py 的批次同步进记忆库。返回记忆库的新序号，没有同步时为 None。
    盘面指纹没有变也可能是一个已入账的批次（执行前后的存档逐字节相同），所以那时改看它的事件是否已入账。"""
    if sch.s['frozen'] or not sch.s['links'].get('memory') or sch.s['snapshot'] == before and not booked(sch, batch_dir):
        return None
    store, _, _, batch = mem()
    return batch.sync(sch.s['links']['memory'], batch_dir, store.get(sch.s['links']['memory'])['seq'])['seq']



# 一条绑定 = 调度器的 plan_key@plan_version（发布或失效）↔ 记忆库 memory_id 在 memory_seq 时的 memory_rev。
# 只按显式来源连：方向台核对时的记忆库头序号，或同步日志里写下的 memory.seq。找不到对应记录时留一条
# memory_id 为空的“未关联”行，不按时间接近去猜。
BIND_KINDS = {'L4': 'grand', 'ORG': 'direction', 'L3': 'strategy', 'L2': 'turn'}


def _bind_table(db):
    db.execute('create table if not exists plan_binding(n integer primary key autoincrement, plan_key text,'
               ' plan_version integer, change text, instruction text, journal_seq integer, memory_id text,'
               ' memory_seq integer, memory_rev integer, source text)')


def bind_records(key, m):
    """该计划在这一版记忆库里对应的记录 [(id, rev)]。层级没有对应类别或记录缺失时为空。"""
    if m is None:
        return []
    level, _, rest = str(key).partition(':')
    kind = BIND_KINDS.get(level)
    out = []
    for k, r in sorted(m['records'].items()):
        if r['kind'] != kind or r['until'] is not None:
            continue
        if level == 'L3' and r['data'].get('direction') != rest:
            continue
        if level == 'L2' and str(r['data'].get('turn')) != rest:
            continue
        out.append((k, r['rev']))
    return out


def _bind_rows(key, version, change, instruction, journal_seq, mseq, m, source):
    recs = bind_records(key, m) or [(None, None)]
    return [(key, version, change, instruction, journal_seq, mid, mseq if mid else None, rev, source)
            for mid, rev in recs]


def _bind_insert(db, rows):
    db.executemany('insert into plan_binding(plan_key,plan_version,change,instruction,journal_seq,memory_id,'
                   'memory_seq,memory_rev,source) values(?,?,?,?,?,?,?,?,?)', rows)


def bind_board(sch, ins, live):
    """board_check 内调用，处在调度器报回的同一事务里：本次发布与失效连同方向台刚写入的记忆版本一起落库。
    报回回滚时绑定一并回滚；记忆库已写而调度未发布时不留绑定。"""
    links = sch.s['links']
    m = mem()[0].get(links['memory']) if links.get('memory') else None
    seq, plans = sch.seq + 1, sch.s['plans']
    rows = []
    focus = ins['focus']
    keys = {focus: plans.get(focus, dict(version=0))['version'] + 1}
    for k, p in live.get('plans', {}).items():
        if k != focus and p.get('status') == 'valid' and 'version' in p:
            keys[k] = p['version']
    for k in sorted(keys):
        rows += _bind_rows(k, keys[k], 'published', ins['id'], seq, m and m['seq'], m, 'board')
    for k in sorted(set(live.get('invalidate', []))):
        cur = plans.get(k)
        if cur and cur['version'] and cur['status'] == 'valid':
            rows += _bind_rows(k, cur['version'], 'invalidated', ins['id'], seq, m and m['seq'], m, 'board')
    _bind_table(sch.db)
    _bind_insert(sch.db, rows)


def bind_journal(sch):
    """补齐日志里尚无绑定的发布与失效。记忆序号只取同一行日志写下的 memory.seq，缺则记未关联。
    可重复调用：已有同键（计划、版本、变化、日志序号）的绑定不再写。"""
    _bind_table(sch.db)
    have = {}
    for r in sch.db.execute('select plan_key,plan_version,change,journal_seq from plan_binding'):
        have.setdefault(r[3], set()).add(r[:3])
    path = sch.s['links'].get('memory')
    cache, ver, rows = {}, {}, []

    def state(seq):
        if seq is None or not path:
            return None
        if seq not in cache:
            try:
                cache[seq] = mem()[0].get(path, seq)
            except ValueError:
                cache[seq] = None           # 该序号没有保存的版本：未关联
        return cache[seq]

    for jseq, kind, text in sch.db.execute('select seq,kind,body from journal order by n').fetchall():
        body = json.loads(text)
        if not isinstance(body, dict):
            continue
        done = have.get(jseq, set())
        for k, v, c in done:
            if c == 'published':
                ver[k] = max(ver.get(k, 0), v)
        mseq = (body.get('facts') or {}).get('memory.seq')
        instruction = body.get('id') if kind == 'report' else None
        found = {}
        for e in body.get('events') or []:
            if str(e).startswith('plan:') and '@' in e:
                k, v = e[5:].rsplit('@', 1)
                if v.isdigit():
                    found[k] = int(v)
        for k, p in (body.get('plans') or {}).items():
            if isinstance(p, dict) and p.get('status') == 'valid' and isinstance(p.get('version'), int):
                found[k] = p['version']
        for k in body.get('invalidate') or []:
            v = ver.get(k)
            if v and (k, v, 'invalidated') not in done:
                rows += _bind_rows(k, v, 'invalidated', instruction, jseq, mseq, state(mseq), kind)
        for k, v in sorted(found.items()):
            if (k, v, 'published') not in done:
                rows += _bind_rows(k, v, 'published', instruction, jseq, mseq, state(mseq), kind)
            ver[k] = max(ver.get(k, 0), v)
    if rows:
        sch.db.execute('begin immediate')
        try:
            _bind_insert(sch.db, rows)
            sch.db.execute('commit')
        except BaseException:
            sch.db.execute('rollback')
            raise
    return len(rows)
