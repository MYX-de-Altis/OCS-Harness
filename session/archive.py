"""对局结束、归档导出和归档核验。Python 3.6+。

导出是复制和转写，不动原文件。一方一份归档，另有一份只含公开资料的归档；一份归档里不会同时有双方的私有资料。
存档和日志默认只记指纹，要随归档带走时显式指定。
"""
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import control
import workspace as ws
from workspace import need

SCHEMA = 'ocs-session-archive/1'


def close(root, reason, result='', by='player', force=False, token=None):
    """结束对局。此后只读。各代管席位须已到终局，否则要 force 并写明原因。"""
    root = Path(root).resolve()
    sess = ws.load(root)
    need(not sess.get('closed'), 'closed', '对局已经结束')
    ws.guard(sess['mode'], 'close')
    need(reason, 'reason', '结束对局须写明原因')
    final = True
    for side in sess['sides']:
        if sess['seats'][side]['control'] != 'harness':
            continue
        if not ws.layout(root, sess, side)['run'].is_file():
            final = False
            continue
        with control.Seat(root, side) as seat:
            control.check_token(seat, token)
            s = seat.open().s
            ins = s['open']
            need(not (ins and ins['kind'] in control.RECEIPT_KINDS + ('MODEL', 'TOOL', 'SETTLE')), 'busy',
                 '{} 有正在办理的指令 {}，先报回结果'.format(side, ins and ins['id']))
            need(not s['frozen'] and not s['confirm'], 'busy', side + ' 有未确认的执行结果，先处理')
            final = final and s['stopped'] == '终局'
    need(final or force, 'not_final', '调度器还没有到终局。中途结束请加 --force 并写明原因')
    sess['closed'] = dict(at=ws.now(), mode_before=sess['mode'], final=final, result=result, reason=reason, by=by)
    sess['mode'] = 'review'
    ws.save(root, sess, sess['revision'])
    return dict(closed=sess['closed'], revision=sess['revision'])


def public_session(sess, side=None):
    """归档里的 session.json：口令摘要一律去掉；不属于本归档的一方只留 control。"""
    out = json.loads(json.dumps(sess))
    for name, seat in out['seats'].items():
        seat.pop('auth', None)
        if name != side:
            out['seats'][name] = dict(control=seat['control'])
    out['branches'] = [b for b in out.get('branches', []) if b['side'] == side]
    if side is None:  # 公开归档不带本机路径和调度器的其余配置
        out.pop('scheduler', None)
        b = out['bindings']
        for entry in [b.get('module'), b.get('start_vsav'), b.get('scenario')] + list(b.get('vlogs', [])):
            if entry and entry.get('path'):
                entry['path'] = Path(entry['path']).name
    return out


def copy_tree(src, dst, skip=()):
    for f in sorted(Path(src).rglob('*')) if Path(src).is_dir() else []:
        if f.is_file() and f.suffix not in skip:
            target = Path(dst) / f.relative_to(src)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(str(f), str(target))


def dump_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path), 'x', encoding='utf8') as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + '\n')


def export_seat(root, sess, side, branch, out, with_saves, notes):
    p = ws.layout(root, sess, side, branch)
    if not p['run'].is_file():
        notes.append('{}/{} 尚未装配，没有可导出的记录'.format(side, branch))
        return
    out.mkdir(parents=True, exist_ok=True)
    with control.Seat(root, side, branch, True) as seat:
        sch = seat.open()
        ws.write_json(out / 'scheduler' / 'status.json', sch.status())
        rows = sch.journal(10 ** 9)
        for j in rows:  # 建局配置里的口令摘要不带走
            if isinstance(j['body'], dict):
                j['body'].pop('auth', None)
        dump_jsonl(out / 'scheduler' / 'journal.jsonl', rows)
        ws.write_json(out / 'scheduler' / 'ledger.json',
                      [sch.ledger.history(key=q['key']) for q in sch.ledger.summary()])
        ws.write_json(out / 'scheduler' / 'authority.json', control.current_authority(sch))
    for name in ('control.json', 'control.jsonl'):
        if (p['seat'] / name).is_file():
            shutil.copyfile(str(p['seat'] / name), str(out / name))
    for name in ('handoff', 'rewind', 'plan'):
        copy_tree(p[name], out / name)
    copy_tree(p['work'], out / 'work')
    copy_tree(p['batches'], out / 'batches', () if with_saves else ('.vsav', '.vlog'))
    if p['memory'].is_file():
        cmd = [sys.executable, '-B', str(ws.MEMORY / 'cli.py'), 'export', str(p['memory']), str(out / 'memory')]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if r.returncode:
            notes.append('{}/{} 的记忆库未能导出：{}'.format(side, branch, r.stderr.decode('utf8', 'replace').strip()))


def export(root, scope, dest=None, with_saves=False, pack=True):
    """导出一份归档。scope 是代管方的名称（该方私有归档）或 public（只含公开资料）。"""
    root = Path(root).resolve()
    sess = ws.load(root)
    managed = [x for x in sess['sides'] if sess['seats'][x]['control'] == 'harness']
    need(scope == 'public' or scope in managed, 'bad_scope', 'scope 取 public 或代管方：' + '、'.join(managed))
    side = None if scope == 'public' else scope
    base = Path(dest).resolve() if dest else ws.common(root)['archive']
    base.mkdir(parents=True, exist_ok=True)
    n = 1
    while True:
        out = base / '{}-{}-r{}-{}'.format(sess['game_id'], scope, sess['revision'], n)
        if not out.exists() and not out.with_suffix('.zip').exists():
            break
        n += 1
    out.mkdir(parents=True)
    notes = []
    ws.write_json(out / 'session.json', public_session(sess, side))
    copy_tree(ws.common(root)['shared'], out / 'shared', () if with_saves else ('.vsav', '.vlog'))
    if side:
        export_seat(root, sess, side, 'main', out / 'main', with_saves, notes)
        for b in sess.get('branches', []):
            if b['side'] == side:
                export_seat(root, sess, side, b['id'], out / 'sim' / b['id'], with_saves, notes)
    if with_saves:
        b = sess['bindings']
        for entry in [b.get('start_vsav')] + list(b.get('vlogs', [])):
            full = entry and ws.resolve(root, entry['path'])
            if full and full.is_file():
                (out / 'saves').mkdir(exist_ok=True)
                shutil.copyfile(str(full), str(out / 'saves' / (entry['sha256'][:12] + '-' + full.name)))
    files = [dict(path=f.relative_to(out).as_posix(), sha256=ws.sha(f), bytes=f.stat().st_size)
             for f in sorted(out.rglob('*')) if f.is_file()]
    manifest = dict(schema=SCHEMA, game_id=sess['game_id'], scope=scope, created=ws.now(),
                    revision=sess['revision'], mode=sess['mode'], closed=sess.get('closed'),
                    versions=ws.versions(sess), bindings=ws.check_bindings(root, sess)['files'],
                    identities=[i for i in ws.identities(sess) if i['side'] == side],
                    with_saves=bool(with_saves), notes=notes, files=files)
    ws.write_json(out / 'MANIFEST.json', manifest)
    result = dict(archive=str(out), scope=scope, files=len(files), closed=bool(sess.get('closed')), notes=notes)
    if pack:
        target = out.with_suffix('.zip')
        with zipfile.ZipFile(str(target), 'w', zipfile.ZIP_DEFLATED) as z:
            for f in sorted(out.rglob('*')):
                if f.is_file():
                    z.write(str(f), f.relative_to(out).as_posix())
        result['zip'] = str(target)
    return result


def verify(path):
    """核验归档目录或 zip：清单里的文件是否齐全、未改动，有没有多出来的文件。"""
    path = Path(path).resolve()
    need(path.exists(), 'missing_file', '找不到归档：' + str(path))
    import hashlib
    if path.is_dir():
        have = {f.relative_to(path).as_posix(): ws.sha(f) for f in path.rglob('*') if f.is_file()}
        need('MANIFEST.json' in have, 'bad_archive', '归档里没有 MANIFEST.json')
        manifest = ws.read_json(path / 'MANIFEST.json')
    else:
        try:
            with zipfile.ZipFile(str(path)) as z:
                have = {i.filename: hashlib.sha256(z.read(i)).hexdigest() for i in z.infolist() if not i.is_dir()}
                need('MANIFEST.json' in have, 'bad_archive', '归档里没有 MANIFEST.json')
                manifest = json.loads(z.read('MANIFEST.json').decode('utf-8-sig'))
        except zipfile.BadZipFile:
            raise ws.SessionError('bad_archive', '不是可读的归档包')
    need(manifest.get('schema') == SCHEMA, 'bad_archive', '清单版本不认识')
    want = {f['path']: f['sha256'] for f in manifest['files']}
    have.pop('MANIFEST.json')
    missing = sorted(set(want) - set(have))
    extra = sorted(set(have) - set(want))
    changed = sorted(k for k in set(want) & set(have) if want[k] != have[k])
    return dict(ok=not (missing or extra or changed), game_id=manifest['game_id'], scope=manifest['scope'],
                files=len(want), missing=missing, extra=extra, changed=changed)
