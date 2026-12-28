"""对局工作目录、session.json、标识、存档绑定、运行模式和授权规则。Python 3.6+，标准库加 jsonschema。

本模块只读模组和存档，只写对局目录。不含任何具体游戏的内容。
"""
import csv
import datetime
import hashlib
import json
import os
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parents[1]))
import harness_imports  # noqa: E402,F401  裸名按固定归属表查找

HERE = Path(__file__).resolve().parent
HARNESS = HERE.parent
LOOP = HARNESS / 'loop'
MEMORY = HARNESS / 'memory'
STANDARD_SOP = HARNESS / 'memory-design' / 'sop.csv'
SCHEMA = 'ocs-session/1'
NAME = re.compile(r'[\w.-]+\Z')
RANK = ('L4', 'ORG', 'L3', 'L2', 'L1', 'L0')
AUTHORS = dict(L4='player', ORG='player', L3='model', L2='model', L1='model', L0='model')

# 运行模式隔离矩阵。root 是席位目录所在的顶层目录，cap 是调度器权限上限，
# memory 为 formal 时用绑定起点的正式库，fork 时只用试算库。ops 是允许的会话操作。
READ_OPS = ('status', 'ids', 'verify', 'audit', 'archive', 'resume-check', 'layout')
RUN_OPS = ('assemble', 'step', 'report', 'l3', 'board', 'control', 'handoff', 'rewind', 'branch')
MATRIX = dict(
    formal=dict(root='sides', cap='execute', memory='formal', trial=False, needs_binding=True,
                ops=READ_OPS + RUN_OPS + ('executed', 'bind', 'relay', 'close')),
    plan_only=dict(root='sides', cap='plan_only', memory='formal', trial=False, needs_binding=True,
                   ops=READ_OPS + RUN_OPS + ('executed', 'bind', 'relay', 'close')),
    simulation=dict(root='sim', cap='plan_only', memory='fork', trial=True, needs_binding=False,
                    ops=READ_OPS + RUN_OPS + ('close',)),
    review=dict(root=None, cap=None, memory='readonly', trial=False, needs_binding=False, ops=READ_OPS))
MODES = tuple(MATRIX)


class SessionError(ValueError):
    """会话层的错误。code 供调用方分支，文字给人看。"""

    def __init__(self, code, why):
        ValueError.__init__(self, why)
        self.code = code


def need(ok, code, why):
    if not ok:
        raise SessionError(code, why)


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


def sha(path):
    h = hashlib.sha256()
    with open(str(path), 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def canon(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def read_json(path):
    return json.loads(Path(path).read_text('utf-8-sig'))


def write_json(path, data):
    """先写临时文件再替换，避免半截文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + '\n', 'utf8')
    os.replace(str(tmp), str(path))


def append_jsonl(path, row):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path), 'a', encoding='utf8') as f:
        f.write(canon(row) + '\n')


def read_jsonl(path):
    path = Path(path)
    if not path.is_file():
        return []
    return [json.loads(x) for x in path.read_text('utf8').splitlines() if x.strip()]


# session.json ----------------------------------------------------------
def validator():
    import jsonschema
    return jsonschema.Draft7Validator(read_json(HERE / 'session.schema.json'))


def validate(sess, root=None):
    """结构和跨字段约束。返回问题列表，空表为合格。"""
    out = []
    for e in sorted(validator().iter_errors(sess), key=lambda e: [str(x) for x in e.absolute_path]):
        out.append('/'.join(str(x) for x in e.absolute_path) + '：' + e.message)
    if out:
        return out
    seats, sides = sess['seats'], sess['sides']
    if sorted(seats) != sorted(sides):
        out.append('seats 的键须正好是 sides 的两方')
    if not any(s['control'] == 'harness' for s in seats.values()):
        out.append('至少一方由本机代管')
    if root is not None and Path(root).name != sess['game_id']:
        out.append('对局目录名须等于 game_id')
    first = sess.get('start', {}).get('first')
    if first is not None and first not in sides:
        out.append('start.first 须为双方之一')
    line = line_mode(sess)
    for b in sess.get('branches', []):
        if seats.get(b['side'], {}).get('control') != 'harness':
            out.append('分支 {} 的阵营不由本机代管'.format(b['id']))
        if b['id'] == 'main':
            out.append('main 是主线，不能登记为试算分支')
    keys = [(b['side'], b['id']) for b in sess.get('branches', [])]
    if len(keys) != len(set(keys)):
        out.append('同一方的分支编号重复')
    rows = None
    try:
        rows = sop_rows(sess, root)
    except (OSError, ValueError, KeyError) as e:
        out.append('时序表无法读取：' + str(e))
    for side, seat in seats.items():
        if seat['control'] != 'harness':
            continue
        out += [side + '：' + x for x in authority_problems(sess, side, rows, line)]
    return out


def load(root, check=True):
    root = Path(root)
    path = root / 'session.json'
    need(path.is_file(), 'no_session', '找不到 session.json：' + str(path))
    sess = read_json(path)
    if check:
        bad = validate(sess, root.resolve())
        need(not bad, 'invalid_session', 'session.json 不合格：' + '；'.join(bad))
    return sess


def save(root, sess, expect=None):
    """写回 session.json。revision 加一。expect 是读取时的 revision，用来挡并发改动。"""
    root = Path(root)
    path = root / 'session.json'
    if path.is_file():
        cur = read_json(path).get('revision')
        need(expect is None or cur == expect, 'conflict', 'session.json 已被改动，重新读取后再提交')
        sess['revision'] = cur + 1
    sess['updated'] = now()
    bad = validate(sess, root.resolve())
    need(not bad, 'invalid_session', 'session.json 不合格：' + '；'.join(bad))
    write_json(path, sess)
    return sess


def line_mode(sess):
    """主线的性质。已结束的对局进入 review，原性质记在 closed.mode_before。"""
    if sess['mode'] == 'review':
        return (sess.get('closed') or {}).get('mode_before', 'formal')
    return sess['mode']


def branch_entry(sess, side, branch):
    if branch == 'main':
        return dict(id='main', side=side, mode=line_mode(sess), parent=None)
    for b in sess.get('branches', []):
        if b['side'] == side and b['id'] == branch:
            return b
    raise SessionError('no_branch', '没有登记的分支 {}/{}'.format(side, branch))


def mode_of(sess, side, branch='main', review=False):
    """本次操作生效的模式。review 是只读访问，压过分支自身的模式。"""
    if review or sess['mode'] == 'review' or sess.get('closed'):
        return 'review'
    return branch_entry(sess, side, branch)['mode']


def guard(mode, op):
    need(op in MATRIX[mode]['ops'], 'mode_forbids', '{} 模式下不允许 {}'.format(mode, op))


# 目录约定 --------------------------------------------------------------
def seat_dir(root, sess, side, branch='main'):
    need(side in sess['seats'] and sess['seats'][side]['control'] == 'harness', 'not_managed',
         '{} 不由本机代管，没有私有目录'.format(side))
    need(NAME.match(branch), 'bad_name', '分支名不合法')
    top = MATRIX[branch_entry(sess, side, branch)['mode']]['root']
    return Path(root) / top / side / branch


def layout(root, sess, side, branch='main'):
    d = seat_dir(root, sess, side, branch)
    return dict(seat=d, run=d / 'run.sqlite', work=d / 'run.work', memory=d / 'memory.sqlite', plan=d / 'plan',
                batches=d / 'batches', control=d / 'control.json', log=d / 'control.jsonl',
                handoff=d / 'handoff', rewind=d / 'rewind')


def common(root):
    root = Path(root)
    return dict(session=root / 'session.json', inbox=root / 'inbox', shared=root / 'shared',
                archive=root / 'archive', review=root / 'review')


def resolve(root, path):
    """session.json 里的相对路径以对局目录为基准。"""
    p = Path(path)
    return p if p.is_absolute() else (Path(root) / p).resolve()


# 时序与授权 -------------------------------------------------------------
def sop_rows(sess, root=None):
    path = (sess.get('rules') or {}).get('sop')
    path = resolve(root or '.', path) if path else STANDARD_SOP
    with open(str(path), encoding='utf-8-sig', newline='') as f:
        rows = list(csv.DictReader(f))
    if not rows or [int(r['sop']) for r in rows] != list(range(len(rows))):
        raise ValueError('时序表须从 0 连续编号')
    return rows


def authority(sess, side, branch='main'):
    """席位的现行授权。模式上限压过席位配置；非 execute 时委托清单不生效。"""
    seat = sess['seats'][side]
    need(seat['control'] == 'harness', 'not_managed', side + ' 不由本机代管')
    cap = MATRIX[branch_entry(sess, side, branch)['mode']]['cap']
    want = seat.get('permission', 'plan_only')
    permission = 'execute' if want == 'execute' and cap == 'execute' else 'plan_only'
    authors = dict(AUTHORS)
    authors.update(seat.get('authors', {}))
    return dict(permission=permission, capped=want != permission,
                delegated=list(seat.get('delegated', ['*'])) if permission == 'execute' else [],
                defaults=dict(seat.get('defaults', {})), authors=authors, stop=seat.get('stop'),
                budget=dict(seat.get('budget', {})), trust=list(seat.get('trust', [])),
                token_required=bool(seat.get('auth', {}).get('player')))


def node_problems(stop, rows, clock=None):
    out = []
    if stop is None:
        return out
    if rows is not None and stop['sop'] >= len(rows):
        out.append('授权终点的 sop 超出时序表')
    if clock and (stop['turn'], stop['sop']) < (clock.get('turn', 1), clock.get('sop', 0)):
        out.append('授权终点早于当前时点 T{}/{}'.format(clock.get('turn', 1), clock.get('sop', 0)))
    return out


def authority_problems(sess, side, rows=None, line=None):
    seat = sess['seats'][side]
    out = node_problems(seat.get('stop'), rows, sess.get('start'))
    line = line or line_mode(sess)
    if seat.get('permission') == 'execute' and MATRIX[line]['cap'] != 'execute':
        out.append('{} 模式下 permission 不能是 execute'.format(line))
    delegated = seat.get('delegated', ['*'])
    if '*' in delegated and len(delegated) > 1:
        out.append('delegated 写了 * 就不要再列其他项')
    if '*' not in delegated:
        extra = sorted(set(seat.get('defaults', {})) - set(delegated))
        if extra:
            out.append('defaults 里有未委托的选择：' + '、'.join(extra))
    return out


# 标识 -----------------------------------------------------------------
def identity(sess, side, branch='main'):
    """一方一分支的定位。key 是会话层的唯一键，ledger 和 memory_scope 是另外两个组件里的对应写法。"""
    b = branch_entry(sess, side, branch)
    return dict(key='{}/{}/{}'.format(sess['game_id'], side, branch), game_id=sess['game_id'], game=sess['game'],
                side=side, branch=branch, mode=b['mode'], parent=b.get('parent'), origin=b.get('from'),
                ledger=dict(game=sess['game'], side=side, branch=branch),
                memory_scope='{}/{}'.format(sess['game'], branch))


def identities(sess):
    out = []
    for side in sess['sides']:
        if sess['seats'][side]['control'] != 'harness':
            continue
        out.append(identity(sess, side))
        out += [identity(sess, side, b['id']) for b in sess.get('branches', []) if b['side'] == side]
    return out


def versions(sess):
    b = sess['bindings']
    return dict(session_revision=sess['revision'], module=(b.get('module') or {}).get('sha256'),
                module_version=(b.get('module') or {}).get('version'),
                scenario=(b.get('scenario') or {}).get('id'), scenario_sha=(b.get('scenario') or {}).get('sha256'),
                start_vsav=(b.get('start_vsav') or {}).get('sha256'),
                rules=(sess.get('rules') or {}).get('version'))


# 存档和剧本绑定 ----------------------------------------------------------
def module_info(path):
    """VASSAL 模组包里的名称和版本。任何模组都有 moduledata，读不出时只留指纹。"""
    try:
        with zipfile.ZipFile(str(path)) as z:
            meta = ET.fromstring(z.read('moduledata'))
        return dict(name=meta.findtext('name') or '', version=meta.findtext('version') or '')
    except (zipfile.BadZipFile, KeyError, ET.ParseError, OSError):
        return {}


def file_entry(root, path, note=None, module=False):
    full = resolve(root, path)
    need(full.is_file(), 'missing_file', '找不到文件：' + str(full))
    out = dict(path=str(path), sha256=sha(full), bytes=full.stat().st_size)
    if module:
        out.update(module_info(full))
    if note:
        out['note'] = note
    return out


def scenario_entry(root, scenario, module_path=None):
    out = {k: v for k, v in scenario.items() if k != 'sha256' and v is not None}
    need(out.get('id'), 'bad_scenario', '剧本须有 id')
    need(not (out.get('path') and out.get('entry')), 'bad_scenario', '剧本的 path 和 entry 只给一个')
    if out.get('path'):
        full = resolve(root, out['path'])
        need(full.is_file(), 'missing_file', '找不到剧本文件：' + str(full))
        out['sha256'] = sha(full)
    elif out.get('entry'):
        need(module_path, 'bad_scenario', '按模组内条目绑定剧本须先绑定模组')
        try:
            with zipfile.ZipFile(str(resolve(root, module_path))) as z:
                out['sha256'] = hashlib.sha256(z.read(out['entry'])).hexdigest()
        except (KeyError, zipfile.BadZipFile):
            raise SessionError('missing_file', '模组包里没有条目 ' + out['entry'])
    return out


def bind(root, sess, module=None, vsav=None, vlogs=(), scenario=None, started=False):
    """把文件指纹写进 bindings。只读这些文件。已装配后模组、起点存档和剧本不能改绑，日志只追加。"""
    b = sess.setdefault('bindings', {})
    if module is not None:
        new = file_entry(root, module, module=True)
        need(not started or (b.get('module') or {}).get('sha256') == new['sha256'], 'bound',
             '对局已装配，模组不能改绑。换模组版本请另开对局')
        b['module'] = new
    if vsav is not None:
        new = file_entry(root, vsav)
        need(not started or (b.get('start_vsav') or {}).get('sha256') == new['sha256'], 'bound',
             '对局已装配，起点存档不能改绑')
        b['start_vsav'] = new
    if scenario is not None:
        new = scenario_entry(root, scenario, (b.get('module') or {}).get('path'))
        old = b.get('scenario') or {}
        need(not started or (old.get('id'), old.get('sha256')) == (new['id'], new.get('sha256')), 'bound',
             '对局已装配，剧本不能改绑')
        b['scenario'] = new
    have = {x['sha256'] for x in b.get('vlogs', [])}
    for item in vlogs:
        path, note = (item, None) if isinstance(item, str) else (item['path'], item.get('note'))
        new = file_entry(root, path, note)
        if new['sha256'] not in have:
            b.setdefault('vlogs', []).append(new)
            have.add(new['sha256'])
    return b


def check_bindings(root, sess):
    """逐个文件核对现状。返回 files 和 problems，不改任何东西。"""
    b = sess.get('bindings', {})
    files, problems = [], []

    def one(role, entry):
        full = resolve(root, entry['path'])
        state = 'missing' if not full.is_file() else 'ok' if sha(full) == entry['sha256'] else 'changed'
        files.append(dict(role=role, path=entry['path'], sha256=entry['sha256'], state=state))
        if state != 'ok':
            problems.append('{} {}：{}'.format(role, '不存在' if state == 'missing' else '内容已变化', entry['path']))

    for role in ('module', 'start_vsav'):
        if b.get(role):
            one(role, b[role])
        elif MATRIX[line_mode(sess)]['needs_binding']:
            problems.append('未绑定 ' + role)
    for entry in b.get('vlogs', []):
        one('vlog', entry)
    sc = b.get('scenario')
    if sc and sc.get('sha256'):
        try:
            cur = scenario_entry(root, sc, (b.get('module') or {}).get('path')).get('sha256')
            state = 'ok' if cur == sc['sha256'] else 'changed'
        except SessionError:
            state = 'missing'
        files.append(dict(role='scenario', path=sc.get('path') or 'module:' + sc['entry'], sha256=sc['sha256'],
                          state=state))
        if state != 'ok':
            problems.append('剧本{}：{}'.format('不存在' if state == 'missing' else '内容已变化', sc['id']))
    return dict(ok=not problems, files=files, problems=problems)


# 新建 -----------------------------------------------------------------
def create(parent, draft, module=None, vsav=None, vlogs=(), scenario=None):
    """由草稿建立对局目录。草稿里 bindings 的条目可以只写 path，指纹在这里计算。"""
    sess = json.loads(json.dumps(draft))
    need(isinstance(sess.get('game_id'), str) and NAME.match(sess['game_id']), 'bad_name', 'game_id 不合法')
    root = Path(parent) / sess['game_id']
    need(not (root / 'session.json').exists(), 'exists', '该对局已存在：' + str(root))
    sess.setdefault('schema', SCHEMA)
    sess['revision'] = 1
    sess['created'] = now()
    sess.setdefault('branches', [])
    sess.setdefault('closed', None)
    b = sess.setdefault('bindings', {})
    module = module or (b.get('module') or {}).get('path')
    vsav = vsav or (b.get('start_vsav') or {}).get('path')
    scenario = scenario or b.get('scenario')
    logs = list(vlogs) + [x for x in b.get('vlogs', [])]
    sess['bindings'] = dict(module=None, start_vsav=None, vlogs=[], scenario=None)
    root.mkdir(parents=True, exist_ok=True)
    bind(root, sess, module, vsav, logs, scenario)
    bad = validate(sess, root.resolve())
    need(not bad, 'invalid_session', 'session.json 不合格：' + '；'.join(bad))
    for d in ('inbox', 'shared', 'archive'):
        (root / d).mkdir(exist_ok=True)
    write_json(root / 'session.json', sess)
    return root, sess
