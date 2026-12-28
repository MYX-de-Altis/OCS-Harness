"""迁移记录：每次切换一份，宿主持有，存在 <对局>/roles/transition/<切换 ID>.json。

不并入 play.json、session.json 或模型答复；记录里有各席的待决、计划版本等分方资料，只供宿主按方转交，
不得整份交给任何一个模型会话。

阶段按 CONTRACT 第 3 节：requested → frozen → reconciled → staged → active，只能前进不能后退；
另有 status：open（进行中）、blocked（证据不足或待恢复，blocked 字段写明卡在哪一步、缺什么、怎么续）、
aborted（在 staged 之前放弃，已解冻、回到原配置）、done（已到 active）、failed（临时控制命令没做成）。
同一局同一时刻只允许一份 open / blocked 的记录（恢复前由同一记录阻止新旧双方同时获得控制）。

所有写入持同一把锁、独立临时文件写全后原子替换：任何时刻中断，磁盘上都是完整的旧版或新版。Python 3.6+。
"""
import copy
import hashlib
import json
import os
import re
import time
from pathlib import Path

from roles.state import RoleError

SCHEMA = 'ocs.transition/1'
STAGES = ('requested', 'frozen', 'reconciled', 'staged', 'active')
OPEN = ('open', 'blocked')
FINAL = ('aborted', 'done', 'failed')


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S')


def folder(project):
    return Path(project).resolve() / 'roles' / 'transition'


def file_name(transition_id):
    """切换 ID 转文件名：只保留字母数字和 . _ -，改动过的另加摘要，避免两个 ID 落到同一文件。"""
    safe = re.sub(r'[^\w.-]+', '_', transition_id).strip('._') or 'transition'
    if safe != transition_id:
        safe = '{}-{}'.format(safe[:60], hashlib.sha256(transition_id.encode('utf8')).hexdigest()[:12])
    return safe + '.json'


def record_file(project, transition_id):
    return folder(project) / file_name(transition_id)


def _lock(project):
    from roles import common_board
    return common_board._Lock(folder(project) / 'records', wait=10.0)


def _load(f):
    for i in range(50):
        try:
            return json.loads(f.read_text('utf8'))
        except FileNotFoundError:
            return None
        except PermissionError:          # Windows：替换的瞬间
            if i == 49:
                raise
            time.sleep(0.02)
        except ValueError as e:
            raise RoleError('迁移记录不是完整的 JSON：{}：{}'.format(f.name, e), 'bad_transition_record')


def _store(f, rec):
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + '.tmp')
    with open(str(tmp), 'wb') as fh:
        fh.write(json.dumps(rec, ensure_ascii=False, indent=1).encode('utf8'))
        fh.flush()
        os.fsync(fh.fileno())
    for i in range(50):
        try:
            os.replace(str(tmp), str(f))
            return
        except PermissionError:
            if i == 49:
                raise
            time.sleep(0.02)


def read(project, transition_id):
    """一份迁移记录；没有时返回 None。直接读盘，进程重启后照样有效。"""
    if not (isinstance(transition_id, str) and transition_id.strip()):
        raise RoleError('transition_id 须为非空字符串', 'bad_transition')
    return _load(record_file(project, transition_id))


def records(project):
    d = folder(project)
    out = []
    for f in sorted(d.glob('*.json')) if d.is_dir() else []:
        r = _load(f)
        if isinstance(r, dict) and r.get('schema') == SCHEMA:
            out.append(r)
    return out


def open_record(project):
    """尚未了结（open / blocked）的那份记录；没有返回 None。"""
    return next((r for r in records(project) if r.get('status') in OPEN), None)


def stage_at_least(rec, stage):
    return STAGES.index(rec['stage']) >= STAGES.index(stage)


def _history(rec, what, **more):
    rec.setdefault('history', []).append(dict(at=now(), what=what, stage=rec.get('stage'), status=rec.get('status'),
                                              **more))


def create(project, rec):
    """登记一份新记录（stage=requested、status=open）。同一 ID 已有记录时原样返回 (记录, False)；
    别的切换尚未了结时拒绝（transition_busy）。返回 (记录, 是否新建)。"""
    tid = rec['transition_id']
    f = record_file(project, tid)
    with _lock(project):
        cur = _load(f)
        if cur is not None:
            return cur, False
        other = open_record(project)
        if other is not None:
            raise RoleError('切换 {} 尚未了结（{} / {}）：先 resume 续完或放弃，再开始新的切换'.format(
                other['transition_id'], other['stage'], other['status']), 'transition_busy', [other['transition_id']])
        new = copy.deepcopy(rec)
        new.update(schema=SCHEMA, revision=0, stage='requested', status='open', blocked=None,
                   created=now(), updated=now(), history=[])
        _history(new, 'requested')
        _store(f, new)
        return new, True


def mutate(project, transition_id, fn):
    """持锁读改写一份记录：fn(rec) 就地修改并返回结果。记录有变化时 revision 加一。fn 抛错时不写。"""
    f = record_file(project, transition_id)
    with _lock(project):
        rec = _load(f)
        if rec is None:
            raise RoleError('没有切换 {} 的迁移记录'.format(transition_id), 'no_transition')
        before = json.dumps(rec, sort_keys=True)
        out = fn(rec)
        if json.dumps(rec, sort_keys=True) != before:
            rec['revision'] = rec.get('revision', 0) + 1
            rec['updated'] = now()
            _store(f, rec)
    return out


def advance(project, transition_id, stage, why=None, **fields):
    """推进到 stage（只能前进；已在或已过该阶段时只更新字段）。清掉 blocked，status 回到 open；
    stage=active 时 status=done。fields 并入记录。返回新记录。"""
    if stage not in STAGES:
        raise RoleError('阶段取 ' + '、'.join(STAGES), 'bad_stage')

    def go(rec):
        if rec['status'] in FINAL:
            raise RoleError('切换 {} 已了结（{}），不能再推进'.format(transition_id, rec['status']), 'transition_closed')
        rec.update(copy.deepcopy(fields))
        moved = STAGES.index(stage) > STAGES.index(rec['stage'])
        was_blocked = rec['status'] == 'blocked'
        if moved:
            rec['stage'] = stage
        rec['blocked'] = None
        rec['status'] = 'done' if rec['stage'] == 'active' else 'open'
        if moved or was_blocked:
            _history(rec, stage if moved else 'unblocked', why=why)
        return copy.deepcopy(rec)
    return mutate(project, transition_id, go)


def block(project, transition_id, step, code, text, items=None, how=None, **fields):
    """进入 blocked：记下卡在哪一步（step 是下一步要做的阶段）、原因码、缺项与续接办法。阶段不变。"""
    def go(rec):
        if rec['status'] in FINAL:
            raise RoleError('切换 {} 已了结（{}）'.format(transition_id, rec['status']), 'transition_closed')
        rec.update(copy.deepcopy(fields))
        b = dict(step=step, code=code, text=text, items=list(items or []), how=how)
        old = dict(rec.get('blocked') or {})
        old.pop('at', None)
        if rec['status'] != 'blocked' or old != json.loads(json.dumps(b)):
            b['at'] = now()
            rec['blocked'] = b
            rec['status'] = 'blocked'
            _history(rec, 'blocked', code=code, step=step)
        return copy.deepcopy(rec)
    return mutate(project, transition_id, go)


def close(project, transition_id, status, why=None, **fields):
    """了结为 aborted / failed（done 由 advance 到 active 产生）。已是同一终态时原样返回。"""
    if status not in ('aborted', 'failed'):
        raise RoleError('close 只用于 aborted 或 failed', 'bad_stage')

    def go(rec):
        if rec['status'] == status:
            return copy.deepcopy(rec)
        if rec['status'] in FINAL and rec['status'] != 'failed':
            raise RoleError('切换 {} 已了结（{}）'.format(transition_id, rec['status']), 'transition_closed')
        rec.update(copy.deepcopy(fields))
        rec['status'] = status
        rec['blocked'] = None
        _history(rec, status, why=why)
        return copy.deepcopy(rec)
    return mutate(project, transition_id, go)


def reopen(project, transition_id, why=None):
    """failed 的临时控制命令以同一 ID 重试时重新打开。"""
    def go(rec):
        if rec['status'] != 'failed':
            return copy.deepcopy(rec)
        other = open_record(project)
        if other is not None and other['transition_id'] != transition_id:
            raise RoleError('切换 {} 尚未了结'.format(other['transition_id']), 'transition_busy',
                            [other['transition_id']])
        rec['status'] = 'open'
        _history(rec, 'reopened', why=why)
        return copy.deepcopy(rec)
    return mutate(project, transition_id, go)
