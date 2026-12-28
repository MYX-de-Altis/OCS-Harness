"""盘面在写入入口之外被改动后的发现与接回。发现只读；登记把这段改动记成执行账 manual 表里的一段，对局线终点随之前移。

用户（或对手、任何不经 gate.py 的一方）在 VASSAL 里走子并存盘后，盘面与执行账终点不同：
  detect()    找出现在的盘面是哪份存档、它是不是接着执行账终点走的、少了哪些批次、有没有未了结的批次
  register()  登记。来源如实写 by 和存档路径，verified 恒为“未复核”：没有事件、骰和回放证明，也不进 batch 表
  discard()   用户放弃这份改动，回到执行账终点。只记下不再理会的指纹，不动用户的文件
找存档的范围：终点存档本身、线上较早的存档、登记过的手工存档，以及 meta.watch 里登记的目录（建局时写入，不含子目录）
、harness 按用户指定覆盖过的存档和终点所在的批次目录。放在别处的新存档认不出来，由调用方用 save 指明。
先后按盘面判断：上一段改过的算子、回合钟在新盘面里取改后的值，是接着走的（after）；取改前的值，是从更早的盘面走的（before）；
两样都不是，判定不了（unknown）。before、unknown 只在调用方明说“以当前盘面为准”时登记。
"""
import json
import os
import re
import shutil
import sys
import time
import zipfile
from pathlib import Path

import execlog
from execlog import need, sha

ROOT = Path(__file__).resolve().parents[1]
UNVERIFIED = '未复核'
_seen = {}                                        # (路径, 大小, 改动时刻) → 指纹，只为少读几遍


class Refused(ValueError):
    """登记不了。code 供上层区分，problems 逐项列出。"""

    def __init__(self, code, why, problems=()):
        ValueError.__init__(self, why)
        self.code, self.problems = code, list(problems)


def ask(ok, code, why, problems=()):
    if not ok:
        raise Refused(code, why, problems)


def rewind():
    for p in (str(ROOT), str(ROOT / 'session')):
        if p not in sys.path:
            sys.path.append(p)
    import rewind as module
    return module


def fingerprint(path):
    """文件指纹；读不了时为 None。"""
    try:
        st = os.stat(str(path))
        key = (str(path), st.st_size, st.st_mtime_ns)
        if time.time() - st.st_mtime < 5:         # 刚写过的文件可能在同一刻度内再变，不记
            return sha(path)
        if key not in _seen:
            _seen[key] = sha(path)
        return _seen[key]
    except OSError:
        return None


def readable(path):
    try:
        return bool(rewind().read_rows(path))
    except (ValueError, OSError, EOFError, IndexError):
        return False


# 登记查找范围 --------------------------------------------------------------
def watch(reg, folders):
    """登记要看的目录。登记时已在里面的存档不是之后走出来的，记下指纹，以后不提。可重复调用。"""
    have, seen = reg.meta('watch') or [], set(reg.meta('watch_seen') or [])
    for f in sorted({str(Path(x).resolve()) for x in folders}):
        if f not in have and Path(f).is_dir():
            have.append(f)
            seen.update(filter(None, (fingerprint(p) for p in Path(f).glob('*.vsav'))))
    reg.meta('watch', have)
    reg.meta('watch_seen', sorted(seen))


def _newer(path, at):
    try:
        return os.stat(str(path)).st_mtime >= time.mktime(time.strptime(at[:19], '%Y-%m-%dT%H:%M:%S')) - 1
    except (OSError, ValueError):
        return False


def _scan(reg, head):
    """不是终点盘面的存档：[{path, sha, how}]，以及终点文件的现状 same / changed / missing。"""
    rows = {r[0]: (r[1], r[2]) for r in reg.db.execute('select sha,path,at from snapshot')}
    wrote = reg.meta('overwrites') or []          # 用户指定覆盖过的存档：之后多半接着从它走
    skip = set(rows) | set(reg.meta('watch_seen') or []) | set(reg.meta('manual_ignored') or []) | {r['before'] for r in wrote}
    own = Path(rows[head][0]) if head in rows else None
    now = fingerprint(own) if own else None
    state = 'same' if now == head else 'changed' if now else 'missing'
    out, taken = [], set()

    def add(path, digest, how):
        if digest and digest not in taken and digest != head:
            taken.add(digest)
            out.append(dict(path=str(path), sha=digest, how=how))
    if state == 'changed':
        add(own, now, 'overwritten')              # 旧内容也算：这份文件不再是终点盘面
    for digest, (path, at) in rows.items():
        if digest != head and Path(path) != own and _newer(path, at):
            got = fingerprint(path)
            if got != digest and got not in skip:
                add(path, got, 'overwritten_earlier')
    for m in reg.manuals():
        got = fingerprint(m['source'])
        if got not in skip:
            add(m['source'], got, 'same_manual' if m['end_sha'] == head else 'manual_again')
    for path in sorted({r['path'] for r in wrote}):
        got = fingerprint(path)
        if got not in skip:
            add(path, got, 'overwrite_target')
    folders = [Path(x) for x in reg.meta('watch') or []]
    if own is not None and own.with_name('checkpoint.json').is_file() and reg.saves not in own.parents:
        folders.append(own.parent)
    for f in folders:
        for p in sorted(f.glob('*.vsav')) if f.is_dir() else []:
            got = fingerprint(p)
            if got not in skip:
                add(p, got, 'new_file')
    return state, out


# 先后 --------------------------------------------------------------------
def segment_of(reg, end):
    """终点为 end 的最近一段：{kind, n, start, instruction}；没有时为 None。"""
    hits = []
    for m in reg.manuals():
        if m['end_sha'] == end:
            hits.append((m['at'], dict(kind='manual', n=m['n'], start=m['start'], instruction=None)))
    for (n,) in reg.db.execute("select n from batch where status in ('published','started')").fetchall():
        row = reg.row(n)
        start = row['start']
        for s in row['plan'] or []:
            if s.get('end') == end and s.get('end') != start:
                hits.append((row['done_at'] or row['at'], dict(kind='batch', n=n, start=start, instruction=row['instruction'])))
            start = s.get('end') or start
    for r in reg.meta('returns') or []:
        if r['head'] == end:
            hits.append((r['at'], dict(kind='return', n=None, start=r['base'], instruction=r.get('instruction'))))
    return max(hits, key=lambda x: x[0])[1] if hits else None


def _index(path):
    units, stacks, other = rewind().pieces(rewind().read_rows(path))
    return units, sorted(r for r in other if r.startswith('TURN')), set(stacks)


def _votes(old, new, now):
    """新盘面里，这一段改过的东西取改后的值几处、改前的值几处；另给这一段一共改了几处。"""
    after = before = changed = 0
    for k in set(old[0]) | set(new[0]):
        a, b, c = old[0].get(k), new[0].get(k), now[0].get(k)
        if (a or {}).get('row') == (b or {}).get('row'):
            continue
        changed += 1
        field = 'at' if a and b and a['at'] != b['at'] else 'row' if a and b else None
        value = lambda x: x is not None if field is None else x and x[field]
        if value(c) == value(b):
            after += 1
        elif value(c) == value(a):
            before += 1
    if (new[2] - old[2]) & now[2]:                # 这一段新起的堆还在：堆编号不会凭空重现
        after += 1
    if old[1] != new[1]:
        changed += 1
        after, before = after + (now[1] == new[1]), before + (now[1] == old[1])
    return after, before, changed


def lineage(reg, head, path):
    """path 这份盘面是不是接着 head 走的。返回 {state, missing}，missing 是它里面没有的各段，由近到远。"""
    now, end, missing, state, seen = _index(path), head, [], 'after', set()
    top = reg.board(head)
    ask(top is not None, 'no_copy', '执行账终点没有可读的存档，也没有留底，比不出先后')
    base = _index(top)
    common = len(set(base[0]) & set(now[0]))
    if common * 2 < max(len(base[0]), 1) or _module(top) != _module(path):
        return dict(state='foreign', missing=[])
    while end not in seen:
        seen.add(end)
        seg = segment_of(reg, end)
        if seg is None:
            break
        old, new = reg.board(seg['start']), reg.board(end)
        if old is None or new is None:
            return dict(state='unknown', missing=missing + [seg])
        after, before, changed = _votes(_index(old), _index(new), now)
        if after:
            break
        if changed:
            missing.append(seg)
            state = 'unknown' if state == 'unknown' or not before else 'before'
        end = seg['start']
    return dict(state=state, missing=missing)


def _module(path):
    try:
        with zipfile.ZipFile(str(path)) as z:
            text = z.read('moduledata').decode('utf8', 'replace')
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    return [re.findall(r'<{0}>([^<]*)</{0}>'.format(k), text)[:1] for k in ('name', 'version')]


def landed(row):
    """未了结批次里已经落下的分段数：账上记了发布的，加上目录已经发布、只差入账的。"""
    n, start = 0, row['start']
    for s in row['plan'] or []:
        if s['status'] != 'published':
            try:
                cp, req = execlog.published(s['dir'])
            except (ValueError, KeyError, OSError):
                break
            if req['sha256'] != start:
                break
            s = dict(s, end=cp['vsav'])
        n, start = n + 1, s['end']
    return n


def rolled(row):
    """未了结批次在恢复日志里留下的骰文件。有就说明掷过骰而没有发布。"""
    out = []
    for s in row['plan'] or []:
        j = Path(s['dir'] + '.journal')
        out += [str(p) for p in sorted(j.glob('*_Dice.jsonl')) + [j / 'weather.d6'] if p.is_file() and p.stat().st_size]
    return out


# 发现 --------------------------------------------------------------------
def detect(reg, save=None):
    """只读。status：
      no_line     执行账没有起点
      same        盘面就是执行账终点
      changed     找到一份不同的盘面，candidate 是它；lineage 说明与执行账的先后
      several     不止一份，说不清哪份是现在的盘面，由用户指明
      missing     终点存档不在了，也没有找到别的
      unreadable  找到的存档读不了（可能正在存盘）
      foreign     不是这一局的存档"""
    head = reg.head()
    if not head:
        return dict(status='no_line', head=None, files=[], unfinished=[])
    row = reg.db.execute('select path from snapshot where sha=?', (head,)).fetchone()
    out = dict(status='same', head=head, head_file=row and row[0], files=[], unfinished=[
        dict(n=r['n'], instruction=r['instruction'], landed=landed(r), rolled=rolled(r)) for r in reg.unfinished()])
    if save is not None:
        digest = fingerprint(save)
        if digest is None:
            return dict(out, status='missing', files=[dict(path=str(save), sha=None, how='given')])
        state, files = 'same' if digest == head else 'changed', [dict(path=str(Path(save).resolve()), sha=digest, how='given')]
        near = _scan(reg, head)[1]
        files = [f for f in near if f['sha'] == digest] or files
        out['others'] = [f for f in near if f['sha'] != digest]
        if digest == head:
            return dict(out, relocate=files[0]['path'])
    else:
        state, files = _scan(reg, head)
    out['files'] = files
    if state == 'same' and not files:
        return out
    if not files:
        return dict(out, status='missing')
    if len(files) > 1:
        return dict(out, status='several')
    if not readable(files[0]['path']):
        return dict(out, status='unreadable')
    out['candidate'] = files[0]
    top = reg.board(head)
    if top is None:
        return dict(out, status='changed', lineage=dict(state='unknown', missing=[]), diff=None)
    tool = rewind()
    out['lineage'] = line = lineage(reg, head, files[0]['path'])
    if line['state'] == 'unknown' and files[0]['how'] in ('overwritten', 'same_manual'):
        out['lineage'] = dict(state='after', missing=[], basis='same_file')     # 直接存回终点那份文件：打开的就是它
    if out['lineage']['state'] == 'foreign':
        return dict(out, status='foreign')
    return dict(out, status='changed', diff=tool.diff(tool.read_rows(top), tool.read_rows(files[0]['path'])))


def describe(found, paths=False):
    """给人看的说明，逐行。paths 为假时不写目录，只写文件名。"""
    if found['status'] in ('same', 'no_line'):
        return []
    show = lambda f: '{}（{}）'.format(f['path'] if paths else Path(f['path']).name, (f['sha'] or '读不了')[:12])
    head = '执行账终点 {}'.format(found['head'][:12])
    how = '。登记用 roles/cli.py manual-register，放弃这份改动用 manual-discard'
    if found['status'] == 'missing':
        return ['{} 的存档不在了，也没有找到别的当前存档。请指明现在的盘面是哪份存档（--save）'.format(head) + how]
    if found['status'] == 'several':
        return ['{} 之外有 {} 份改动过的存档，说不清哪份是现在的盘面：{}。请用 --save 指明'.format(
            head, len(found['files']), '、'.join(show(f) for f in found['files'])) + how]
    if found['status'] == 'unreadable':
        return ['{} 之后的存档 {} 读不了，可能正在存盘。存好后再查'.format(head, show(found['files'][0]))]
    if found['status'] == 'foreign':
        return ['{} 不是这一局的存档，与 {} 对不上，不能接'.format(show(found['files'][0]), head)]
    f, d, line = found['candidate'], found.get('diff'), found['lineage']
    out = ['盘面已不是执行账终点：从 {} 到 {}，由写入入口之外改动'.format(head, show(f)) + how]
    if d:
        c = d['counts']
        out.append('变化：移动 {moved}、状态改变 {changed}、新增 {added}、移除 {removed}'.format(**c) +
                   ('、回合钟变动' if d['turn_track_changed'] else ''))
    if line['state'] != 'after':
        names = '、'.join('{} {}'.format(dict(batch='批次', manual='手工段').get(s['kind'], '回档'), s['n'] or '') for s in line['missing'])
        out.append(('这份盘面是从更早处走的，不含 {}' if line['state'] == 'before' else '判定不了它与 {} 的先后').format(names or '终点') +
                   '。以它为准须明说（--take-board），否则放弃它（manual-discard）')
    if found['unfinished']:
        out.append('批次 {} 还没有了结{}。{}'.format(
            '、'.join(str(u['n']) for u in found['unfinished']),
            '，其中有已掷未发布的骰' if any(u['rolled'] for u in found['unfinished']) else '',
            '已落下一部分，先恢复（RECOVER）入账' if any(u['landed'] for u in found['unfinished']) else
            '以当前盘面为准须明说作废它（--drop-batches），否则放弃手工改动后恢复它'))
    return out


# 登记 --------------------------------------------------------------------
def void_open(reg, why):
    """作废未了结而一段都没落下的批次。已掷的骰不删，路径记在回执里。返回作废的清单。"""
    out = []
    for row in reg.unfinished():
        ask(not landed(row), 'batch_landed', '批次 {} 已落下一部分，先恢复（RECOVER）入账，再登记'.format(row['n']))
        dice = rolled(row)
        plan = [dict(s, status='dropped') for s in row['plan']]
        reg.save_plan(row['n'], plan)
        reg.finish(row['n'], 'void', None, dict(status='rejected', start=row['start'], defects=[why], why=why[:400]))
        out.append(dict(n=row['n'], instruction=row['instruction'], item=row['item'], rolled=dice))
    return out


def register(reg, digest, save, by, phase=None, first=None, pending=None, take=False, drop=False, body=None):
    """把 save 这份盘面（指纹须为 digest）登记为一段并前移终点。返回这一段（manual 表的行）。

    phase、first 是新盘面的节点和先手；pending 为 keep 或 done，说明原有待决还在不在。body 随段保存（差异、时点、规则问题等）。
    终点已是这份盘面时返回上次登记的那一段，没有登记过时为 None，都不写库。"""
    with reg.writing('manual:' + digest[:12]):
        head = reg.head()
        if head == digest:
            return next((m for m in reversed(reg.manuals()) if m['end_sha'] == digest), None)
        found = detect(reg, save)
        ask(found['status'] == 'changed' and found['candidate']['sha'] == digest, 'board_moved_again',
            '存档在核对之后又变了，重新查一次', describe(found))
        ask(found['lineage']['state'] == 'after' or take, 'order_unclear', '；'.join(describe(found)))
        ask(not found['unfinished'] or drop, 'batch_open', '；'.join(describe(found)))
        k = len(reg.manuals()) + 1
        voided = void_open(reg, '盘面已被手工改动，用户以当前盘面为准，本批作废') if found['unfinished'] else []
        top, home = reg.board(head), reg.saves / 'manual-{}'.format(k)
        shutil.rmtree(str(home), True)            # 上次登记到一半留下的
        home.mkdir(parents=True)
        shutil.copyfile(str(save), str(home / 'turn.vsav'))
        ask(sha(home / 'turn.vsav') == digest, 'board_moved_again', '存档在留底时又变了，重新登记')
        old = top.with_name('checkpoint.json') if top is not None else None
        if old is not None and old.is_file() and top.name == 'turn.vsav':
            cp = {x: v for x, v in execlog.read(old).items() if x not in ('verification', 'vlog')}
            cp.update(vsav=digest, phase=cp.get('phase') if phase is None else phase, first=first,
                      manual=dict(n=k, start=head, by=by, verified=UNVERIFIED))
            if pending != 'keep':
                cp['pending'] = None
                if isinstance(cp.get('field'), dict) and cp['field'].get('queue'):
                    cp['field'] = dict(cp['field'], queue=[])
            (home / 'checkpoint.json').write_text(json.dumps(cp, ensure_ascii=False), 'utf8')
        passed = [f['sha'] for f in found.get('others') or []]
        body = dict(body or {}, lineage=found['lineage'], voided=voided, passed=passed, diff=found['diff'])
        at = execlog.now()
        reg.db.execute('begin immediate')
        try:
            reg.db.execute('insert into manual(start,end_sha,by,source,copy,after_batch,verified,body,at) values(?,?,?,?,?,?,?,?,?)',
                           (head, digest, by, str(Path(save).resolve()), str(home / 'turn.vsav'), reg.last_batch(), UNVERIFIED,
                            json.dumps(body, ensure_ascii=False), at))
            reg.db.execute('insert or replace into snapshot values(?,?,?)', (digest, str(home / 'turn.vsav'), at))
            if passed:
                reg.meta('manual_ignored', sorted(set(reg.meta('manual_ignored') or []) | set(passed)))
            reg.meta('head', digest)
            reg.db.execute('commit')
        except BaseException:
            reg.db.execute('rollback')
            raise
        return reg.manuals()[-1]


def note(reg, n, **fields):
    """补记某一段登记之后的处理进度。只加字段，段本身不改。"""
    m = next(m for m in reg.manuals() if m['n'] == n)
    reg.db.execute('update manual set body=? where n=?', (json.dumps(dict(m['body'], **fields), ensure_ascii=False), n))


def discard(reg, why, save=None):
    """用户放弃手工改动：记下这些指纹不再理会，终点文件被覆盖或不在时改用留底。返回 {ignored, continue_from}。"""
    with reg.writing('manual-discard'):
        found = detect(reg, save)
        head = reg.head()
        if found['status'] in ('same', 'no_line'):
            return dict(ignored=[], continue_from=found.get('head_file'))
        top = reg.board(head)
        ask(top is not None, 'no_copy', '执行账终点没有留底，回不去。只能登记当前盘面')
        dropped = [f for f in found['files'] if f['sha']]
        reg.meta('manual_ignored', sorted(set(reg.meta('manual_ignored') or []) | {f['sha'] for f in dropped}))
        reg.meta('manual_discards', (reg.meta('manual_discards') or []) + [
            dict(files=dropped, head=head, why=why, at=execlog.now())])
        if reg.locate(head) is None:
            reg.db.execute('insert or replace into snapshot values(?,?,?)', (head, str(top), execlog.now()))
        return dict(ignored=[f['sha'] for f in dropped], continue_from=str(top))


def explained(reg, end):
    """终点为 end 的批次之后，盘面的改动是否已有交代（登记成手工段，或用户放弃了）。有交代时批次目录里被覆盖的存档改认留底。"""
    return any(m['start'] == end for m in reg.manuals()) or any(d['head'] == end for d in reg.meta('manual_discards') or [])


def relocate(reg, save):
    """终点存档挪了位置而内容没变：改记新位置。"""
    need(sha(save) == reg.head(), '这份存档不是执行账终点')
    reg.know(save)
