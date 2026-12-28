"""OCS 对局与会话管理的命令行入口。Python 3.6+。输出 UTF-8 JSON；失败写 stderr 的 {"error","code"} 并返回 2。"""
import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import archive
import control
import overview
import rewind
import workspace as ws


def node(text):
    if text in (None, 'none'):
        return None
    try:
        turn, sop = text.split(':')
        return dict(turn=int(turn), sop=int(sop))
    except ValueError:
        raise ws.SessionError('bad_stop', '终点写成 回合:节点，如 2:17；取消写 none')


def args():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd')

    def command(name, *extra, **kw):
        c = sub.add_parser(name)
        c.add_argument('root', type=Path, help='对局目录' if name != 'new' else '放对局目录的上级目录')
        if kw.get('side', True):
            c.add_argument('side')
            c.add_argument('--branch', default='main')
        for x in extra:
            c.add_argument(x, type=Path)
        return c

    def binding(c):
        c.add_argument('--module', help='模组包 VMOD')
        c.add_argument('--vsav', help='起点存档')
        c.add_argument('--vlog', action='append', default=[], help='已有日志，可重复')
        c.add_argument('--scenario-id')
        c.add_argument('--scenario-title')
        c.add_argument('--scenario-path', help='剧本文件')
        c.add_argument('--scenario-entry', help='剧本在模组包内的条目名')

    def player(c, reason=True):
        c.add_argument('--token', help='席位配置了 auth.player 时须给口令')
        c.add_argument('--reason', default='', required=reason)

    c = command('new', side=False)
    c.add_argument('--from', dest='draft', type=Path, required=True, help='session.json 草稿')
    binding(c)
    command('validate', side=False)
    command('layout', side=False)
    command('ids', side=False)
    binding(command('bind', side=False))
    command('verify', side=False)
    sub.add_parser('modes')
    command('authority')
    command('assemble')
    c = command('branch')
    c.add_argument('name')
    c.add_argument('--note', default='')
    command('step')
    command('report', 'result')
    command('l3', 'reply')
    command('board', 'plan')
    command('executed', 'batch')
    command('control').add_argument('--last', type=int, default=10)
    c = command('pause')
    c.add_argument('--reason', required=True)
    c = command('resume')
    player(c, False)
    c.add_argument('--continue', dest='go', action='store_true', help='同时授权调度器越过 STOP 继续')
    c.add_argument('--stop', help='新的授权终点 回合:节点')
    c = command('takeover')
    player(c)
    c.add_argument('--scope', default='all', help='all、choice:名称、level:层级，逗号分隔')
    c.add_argument('--force', action='store_true', help='撤下未答复的模型调用')
    c = command('grant')
    player(c)
    c.add_argument('--permission', choices=('execute', 'plan_only'))
    c.add_argument('--delegated', help='逗号分隔的选择名，或 *')
    c.add_argument('--defaults', type=Path, help='缺省答复的 JSON 文件')
    c.add_argument('--authors', help='如 L2=player,L1=model')
    c.add_argument('--stop', help='授权终点 回合:节点，取消写 none')
    c.add_argument('--invalidate', action='append', default=[], help='要求重算的计划键，可重复')
    c.add_argument('--force', action='store_true')
    c = command('handback')
    player(c, False)
    c.add_argument('--snapshot', help='玩家动过盘面后的新盘面指纹')
    c = command('rewind', 'returned')
    c.add_argument('--base', type=Path, help='本方交出去的那份存档')
    c.add_argument('--limit', type=int, default=200)
    c.add_argument('--no-save', action='store_true')
    c.add_argument('--packet', type=Path, help='对方随存档交来的交接包；缺省在 shared 里按指纹找')
    command('handoff').add_argument('--note', default='')
    command('resume-check')
    c = command('relay')
    c.add_argument('--file', action='append', default=[], type=Path)
    c.add_argument('--copy', action='store_true')
    c.add_argument('--note', default='')
    command('inbox')
    c = command('status', side=False)
    c.add_argument('--side', help='只看这一方的席位，另一方只给公开部分')
    c.add_argument('--review', action='store_true', help='按只读复盘方式查询')
    command('audit', side=False)
    c = command('close', side=False)
    player(c)
    c.add_argument('--result', default='')
    c.add_argument('--force', action='store_true')
    c = command('archive', side=False)
    c.add_argument('scope', help='代管方的名称，或 public')
    c.add_argument('--dest', type=Path)
    c.add_argument('--with-saves', action='store_true')
    c.add_argument('--no-zip', action='store_true')
    c = sub.add_parser('archive-verify')
    c.add_argument('path', type=Path)
    a = p.parse_args()
    if not a.cmd:
        p.error('请选择命令')
    return a


def here(path):
    """命令行上给的路径按当前目录解释，写进 session.json 时用绝对路径。"""
    return str(Path(path).resolve()) if path else None


def scenario(a):
    if not (a.scenario_id or a.scenario_path or a.scenario_entry):
        return None
    return dict(id=a.scenario_id, title=a.scenario_title, path=here(a.scenario_path), entry=a.scenario_entry)


def run(a):
    cmd = a.cmd
    if cmd == 'modes':
        return {m: dict(row, ops=list(row['ops'])) for m, row in ws.MATRIX.items()}
    if cmd == 'archive-verify':
        return archive.verify(a.path)
    if cmd == 'new':
        root, sess = ws.create(a.root, ws.read_json(a.draft), here(a.module), here(a.vsav),
                                [here(x) for x in a.vlog], scenario(a))
        return dict(root=str(root), game_id=sess['game_id'], revision=1, identities=ws.identities(sess),
                    bindings=ws.check_bindings(root, sess))
    root = a.root.resolve()
    if cmd == 'validate':
        sess = ws.load(root, check=False)
        bad = ws.validate(sess, root)
        return dict(ok=not bad, problems=bad)
    if cmd == 'status':
        return overview.status(root, a.side, a.review)
    if cmd == 'audit':
        return overview.audit(root)
    if cmd == 'close':
        return archive.close(root, a.reason, a.result, 'player', a.force, a.token)
    if cmd == 'archive':
        return archive.export(root, a.scope, a.dest, a.with_saves, not a.no_zip)
    sess = ws.load(root)
    if cmd == 'layout':
        out = {k: str(v) for k, v in ws.common(root).items()}
        out['seats'] = {i['key']: {k: str(v) for k, v in ws.layout(root, sess, i['side'], i['branch']).items()}
                        for i in ws.identities(sess)}
        return out
    if cmd == 'ids':
        return dict(game_id=sess['game_id'], versions=ws.versions(sess), identities=ws.identities(sess))
    if cmd == 'verify':
        return ws.check_bindings(root, sess)
    if cmd == 'bind':
        ws.guard(sess['mode'], 'bind')
        started = any(ws.layout(root, sess, i['side'], i['branch'])['run'].is_file() for i in ws.identities(sess))
        ws.bind(root, sess, here(a.module), here(a.vsav), [here(x) for x in a.vlog], scenario(a), started)
        sess = ws.save(root, sess, sess['revision'])
        return dict(revision=sess['revision'], bindings=sess['bindings'])
    if cmd == 'authority':
        return dict(identity=ws.identity(sess, a.side, a.branch), authority=ws.authority(sess, a.side, a.branch),
                    problems=ws.authority_problems(sess, a.side, ws.sop_rows(sess, root)))
    if cmd == 'assemble':
        need_main(a)
        return control.assemble(root, a.side)
    if cmd == 'branch':
        need_main(a)
        return control.branch(root, a.side, a.name, a.note)
    if cmd == 'rewind':
        return rewind.check(root, a.side, a.returned, a.base, a.branch, a.limit, not a.no_save, a.packet)
    if cmd == 'handoff':
        return overview.handoff(root, a.side, a.branch, a.note)
    if cmd == 'resume-check':
        return overview.resume_check(root, a.side, a.branch)
    if cmd == 'relay':
        need_main(a)
        return overview.relay(root, a.side, a.file, a.copy, a.note)
    if cmd == 'inbox':
        return overview.inbox(root, a.side)
    with control.Seat(root, a.side, a.branch) as seat:
        if cmd == 'step':
            return control.step(seat)
        if cmd == 'report':
            return control.report(seat, ws.read_json(a.result))
        if cmd == 'l3':
            return control.submit_l3(seat, a.reply)
        if cmd == 'board':
            return control.use_board(seat, a.plan)
        if cmd == 'executed':
            return control.executed(seat, a.batch)
        if cmd == 'control':
            seat.open()
            return dict(control=control.control_state(seat), authority=control.current_authority(seat.sch),
                        log=ws.read_jsonl(seat.p['log'])[-a.last:])
        if cmd == 'pause':
            return control.pause(seat, a.reason)
        if cmd == 'resume':
            return control.resume(seat, a.token, a.go, node(a.stop), a.reason)
        if cmd == 'takeover':
            return control.takeover(seat, a.token, a.scope, a.reason, a.force)
        if cmd == 'handback':
            return control.handback(seat, a.token, a.snapshot, a.reason)
        if cmd == 'grant':
            change = {}
            if a.permission:
                change['permission'] = a.permission
            if a.delegated is not None:
                change['delegated'] = [x for x in a.delegated.split(',') if x]
            if a.defaults:
                change['defaults'] = ws.read_json(a.defaults)
            if a.authors:
                change['authors'] = dict(x.split('=', 1) for x in a.authors.split(','))
            if a.stop is not None:
                change['stop'] = node(a.stop)
            return control.grant(seat, a.token, change, a.invalidate, a.reason, a.force)


def need_main(a):
    ws.need(a.branch == 'main', 'use_branch', '这条命令只对主线使用')


if __name__ == '__main__':
    try:
        out = run(args())
        sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=2) + '\n').encode('utf8'))
    except ws.SessionError as e:
        sys.stderr.buffer.write((json.dumps({'error': str(e), 'code': e.code}, ensure_ascii=False) + '\n').encode('utf8'))
        sys.exit(2)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError) as e:
        sys.stderr.buffer.write((json.dumps({'error': str(e), 'code': 'error'}, ensure_ascii=False) + '\n').encode('utf8'))
        sys.exit(2)
