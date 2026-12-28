"""L-S.01 局部调用的读取侧：核对身份与读点，从正式库只读取数，投影成 Context 和 View。Python 3.6+。

本模块对正式库只用 mode=ro 连接，不构造正式 Scheduler（其构造函数会建表），不调用 next、sync 或 note。
隔离实例的建立与存储在 scoped_store.py。字段以 loop/scoped.schema.json 为准。

宿主（受信任，由调用方注入，不来自模型）须提供两个回调，每次捕获在读前、读后各调一次：
  host.scoped_source(spec) → {caller, point, db[, store]}
      caller  建立宿主时绑定的调用身份；point  R4 核实的当前读点；db  本席位正式 run.sqlite 的路径
      store   可选，本席位隔离库的绝对路径，缺省为 db 同目录的 <db 文件名>.scoped.sqlite
      spec    只按请求 ID 定位已有请求时（scoped_store.locate）为 None
  host.guard(action, point) → {caller, action, point}，caller 是登记处现行身份；不允许时抛 ValueError/PermissionError
      action 沿用 roles/roles.json：query 用 query，其余用 local_loop。捕获不授予任何正式写入权

续办时另用两个回调。需要而没有提供时报 host_callback_missing，不跳过核对
  host.scoped_grant(grant_id) → 授权现状，字段同 L-E 的 GRANT（可直接用 grants.read）。publish、execute_one 续办必需
  host.scoped_records(state, event) → {tool_results: {引用: 原始结果}, evidence: {引用: 记录}}，两键均可省略
      只交宿主自己保存的原件，不得转抄模型文本。event 是正在收件的回报；为 None 时只取已核提案凭据
      能收哪些见 check_records。工具观察的 coverage 不是 unknown 时必须给出 result_ref 的正文
"""
import hashlib
import json
import sqlite3
import sys
import zlib
from contextlib import closing
from copy import deepcopy
from pathlib import Path

from jsonschema import Draft7Validator

from ledger import canon
from scheduler import RANK, level_of
from scoped_basis import reported_of
from scoped_effects import GRANT, PROPOSAL, seal_proposal
from scoped_frames import CHANGE, CREDENTIAL, PLAN, complete, seal_plan  # 导入时已把工程根放进 sys.path
from model.brief import public

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = ROOT / 'loop' / 'scoped.schema.json'
LEDGER = ('question', 'attempt', 'alias', 'grant_log', 'lineage_log')
PRIVATE = ('batch', 'delegation', 'confirmed', 'contingency')   # 已授权的执行内容不进交换视图，隔离实例里仍有
_definitions = {}


class ScopedError(ValueError):
    """status 取 Result 的 rejected、stale、limit 或 unclear；code 供调用方分支；path 是出错字段。"""

    def __init__(self, code, why, path='', status='rejected'):
        ValueError.__init__(self, '{}{}：{}'.format(code, ' ' + path if path else '', why))
        self.code, self.path, self.status = code, path, status


def check(ok, code, why, path='', status='rejected'):
    if not ok:
        raise ScopedError(code, why, path, status)


def fingerprint(x):
    return hashlib.sha256(canon(x).encode('utf8')).hexdigest()


# 格式 -----------------------------------------------------------------
def conform(kind, body, code='bad_format'):
    """按公共 Schema 的一项定义校验，报出第一个出错字段。"""
    if not _definitions:
        _definitions.update(json.loads(SCHEMA.read_text('utf-8-sig'))['definitions'])
    rule = {'$ref': '#/definitions/' + kind, 'definitions': _definitions}
    bad = sorted(Draft7Validator(rule).iter_errors(body), key=lambda e: [str(p) for p in e.absolute_path])
    if bad:
        raise ScopedError(code, bad[0].message, '/'.join([kind] + [str(p) for p in bad[0].absolute_path]))
    return body


def check_spec(spec):
    conform('spec', spec)
    root, allow = spec['root'], spec['allow']
    check(root['target'] in allow['targets'], 'scope_expansion', '根目标不在白名单内', 'spec/allow/targets')
    check(root['level'] in allow['levels'], 'scope_expansion', '根层级不在白名单内', 'spec/allow/levels')
    if spec['kind'] == 'query':
        check(spec['tool']['name'] in allow['tools'], 'scope_expansion', '工具不在白名单内', 'spec/tool/name')
    return spec


# 身份 -----------------------------------------------------------------
def authorize(host, spec, action=None):
    """宿主绑定的身份与登记处现行身份逐项相同才放行。返回本次读取的来源。没有 spec 时须给 action。"""
    action = action or ('query' if spec['kind'] == 'query' else 'local_loop')
    src = host.scoped_source(deepcopy(spec))
    check(isinstance(src, dict) and set(src) - {'store'} == {'caller', 'point', 'db'}, 'bad_source',
          '宿主须给出 caller、point、db，另可给 store')
    src = deepcopy(src)
    caller = conform('caller', src['caller'], 'bad_identity')
    point = conform('point', src['point'], 'bad_point')
    try:
        current = host.guard(action, deepcopy(point))
    except (ValueError, PermissionError) as e:
        raise ScopedError('guard_denied', '登记处拒绝本次调用：' + str(e))
    check(isinstance(current, dict) and isinstance(current.get('caller'), dict), 'guard_denied', '登记处没有给出现行身份')
    current = conform('caller', current['caller'], 'bad_identity')
    check(caller['epoch'] == current['epoch'], 'epoch_mismatch', '调用方的代次已失效', 'caller/epoch')
    for key in sorted(set(caller) | set(current)):
        check(caller.get(key) == current.get(key), 'identity_mismatch', '与登记身份不符', 'caller/' + key)
    check(caller['kind'] != 'coordinator' and caller['side'], 'role_denied', '协调者不持有任一方席位', 'caller/kind')
    check(caller['kind'] != 'child' or caller.get('parent_id') and caller.get('task_id'), 'identity_mismatch',
          '子任务须带 parent_id 和 task_id', 'caller/task_id')
    for key in ('game_id', 'branch'):
        check(caller[key] == point[key], 'identity_mismatch', '身份与读点不属于同一局或分支', 'point/' + key)
    return src


def callback(host, name):
    fn = getattr(host, name, None)
    check(callable(fn), 'host_callback_missing', '宿主没有提供该回调，不能续办', 'host.' + name)
    return fn


def check_grant(host, spec, caller, clock):
    """授权仍属于本席位、覆盖根目标、未撤销、在期内。余额和费用由 L-E 提交前复核。"""
    try:
        grant = callback(host, 'scoped_grant')(spec['grant_id'])
    except ScopedError:
        raise
    except (ValueError, KeyError, PermissionError) as e:
        raise ScopedError('grant_refused', str(e), 'spec/grant_id')
    ends = [grant.get(k) for k in ('start', 'end')] if isinstance(grant, dict) else []
    check(ends and set(grant) == GRANT and isinstance(grant['items'], list) and all(
        isinstance(x, (list, tuple)) and len(x) == 2 and all(type(v) is int for v in x) for x in ends),
        'bad_grant', '授权现状的字段不符', 'host.scoped_grant')
    check(grant['id'] == spec['grant_id'] and grant['side'] == caller['side'], 'wrong_grant', '不是本请求或本席位的授权',
          'spec/grant_id')
    check(grant['revoked'] is None, 'grant_revoked', '授权已撤销', 'spec/grant_id')
    check(list(ends[0]) <= [clock['turn'], clock['sop']] <= list(ends[1]), 'grant_expired', '当前时点不在授权期内',
          'spec/grant_id')
    check(spec['root']['target'] in grant['items'], 'scope_expansion', '授权不含根目标', 'spec/grant_id')


def same_context(old, new):
    """逐项比对读点。身份由 scoped_store 先核。"""
    pairs = [('point/' + k, old['point'][k], new['point'][k]) for k in sorted(old['point'])]
    pairs += [(k, old[k], new[k]) for k in ('rules_rev', 'memory_seq', 'plans', 'open_id', 'view_rev') if k in new]
    for path, was, now in pairs:
        check(was == now, 'stale', '读点已变化，须由原调用者另发请求重新绑定', 'context/' + path, 'stale')


# 宿主记录 ---------------------------------------------------------------
def check_records(got, state, event=None):
    """核对宿主交来的记录，返回 [(box, ref, body)]。每种记录只能随对应的回报进来，引用须与回报一致。

    observation  tool_results[result_ref]，覆盖程度与回报相同，回报引用的来源都在正文的 evidence 里
    ruling       evidence 里的裁决核证记录（ruling_answer），引用列在答复的 evidence，票据相同
    escalate     evidence 里的变更核证记录（authority_change），引用即 request_ref。上报原文不齐的不保存，等于没有
    record       同上，补交时原文须齐全
    plan         evidence 里的玩家计划（player_plan），引用即 plan_ref，编号与内容相符
    answer 或无事件   evidence 里的已核提案凭据，编号即内容摘要，请求、效果、目标、授权和读点与本请求相同
    """
    check(isinstance(got, dict) and set(got) <= {'tool_results', 'evidence'} and all(
        isinstance(box, dict) and all(isinstance(k, str) and k and isinstance(v, dict) for k, v in box.items())
        for box in got.values()), 'bad_record', '宿主记录的格式不符', 'host.scoped_records')
    try:
        got = json.loads(canon(got))
    except (TypeError, ValueError) as e:
        raise ScopedError('bad_record', '宿主记录不是 JSON 数据：' + str(e), 'host.scoped_records')
    reply = event['reply'] if event else dict(kind='answer', data={})
    kind, data, out = reply['kind'], reply['data'], []
    for ref, body in sorted(got.get('tool_results', {}).items()):
        path = 'tool_results/' + ref
        check(kind == 'observation' and ref == data['result_ref'], 'record_refused', '不是本次工具观察的结果', path)
        check(body.get('coverage') == data['coverage'] and isinstance(body.get('evidence'), list)
              and all(e in body['evidence'] for e in data['evidence']), 'bad_record', '回报与工具正文的覆盖或来源不符', path)
        out.append(('tool_results', ref, body))
    for ref, body in sorted(got.get('evidence', {}).items()):
        path = 'evidence/' + ref
        if body.get('schema') == PROPOSAL:
            check(kind == 'answer' and 'grant_id' in state['spec'], 'record_refused', '此时不接受提案凭据', path)
            _proposal(ref, body, state, path)
        elif body.get('kind') == 'ruling_answer':
            check(kind == 'ruling' and ref in data['evidence'], 'record_refused', '不是本次裁决引用的记录', path)
            check(set(body) == CREDENTIAL and body['escalation_id'] == data['escalation_id'] and _named(body), 'bad_record',
                  '裁决核证记录的字段或票据不符', path)
        elif body.get('kind') == 'authority_change':
            check(kind in ('escalate', 'record') and ref == data['request_ref'], 'record_refused', '不是本次上报引用的记录', path)
            check(set(body) == CHANGE and body['request_ref'] == ref and _named(body), 'bad_record',
                  '变更核证记录的字段或引用不符', path)
            if not complete(body['request']):
                check(kind == 'escalate', 'record_incomplete', '补来的上报原文仍不齐全', path)
                continue
        elif body.get('kind') == 'player_plan':
            check(kind == 'plan' and ref == data['plan_ref'], 'record_refused', '不是本次交回的计划', path)
            check(set(body) == PLAN and seal_plan(body) == body and body['plan_ref'] == ref and _named(body), 'bad_record',
                  '玩家计划的字段或编号不符', path)
            check(public(body['proposal'], state['context']['caller']['side'], state['context']['point']['clock']), 'not_public',
                  '计划含路径或非公开内容', path)
        else:
            raise ScopedError('record_refused', '不是可以保存的宿主记录种类', path)
        out.append(('evidence', ref, body))
    return out


def _named(body):
    return isinstance(body['verified_by'], str) and bool(body['verified_by'].strip())


def _proposal(ref, body, state, path):
    spec = state['spec']
    try:
        sealed_ = seal_proposal(body)
    except (KeyError, TypeError) as e:
        raise ScopedError('bad_record', '提案凭据字段不全：' + str(e), path)
    check(sealed_ == body and body['proposal_ref'] == ref, 'bad_record', '提案凭据的摘要或编号不符', path)
    grant = body.get('grant')
    check([body.get('request_id'), body.get('kind'), body.get('target'), isinstance(grant, dict) and grant.get('id')]
          == [spec['request_id'], spec['kind'], spec['root']['target'], spec['grant_id']], 'record_refused',
          '提案属于别的请求、效果、目标或授权', path)
    check(body.get('read') == state['context'], 'stale', '提案的读点与请求不同', path + '/read', 'stale')


# 正式库，只读 -----------------------------------------------------------
def sqlite_file(path, code):
    """只看文件头就能拒绝的情况先拒绝，不让 SQLite 去碰它。返回绝对路径。"""
    p = Path(str(path)).resolve()
    check(p.is_file(), code, '找不到登记的数据库')
    with open(str(p), 'rb') as f:
        head = f.read(20)
    check(head[:16] == b'SQLite format 3\x00', code, '不是 SQLite 数据库')
    check(head[18:20] == b'\x01\x01', code, 'WAL 库的只读连接会在正式目录新建旁文件，拒绝读取')
    return p


def _readonly(path, code):
    p = sqlite_file(path, code)
    return sqlite3.connect(p.as_uri() + '?mode=ro', uri=True, isolation_level=None)


def read_formal(path):
    """在一笔只读事务里取状态和本席位的决策账。version 用于读后比对。"""
    try:
        with closing(_readonly(path, 'wrong_library')) as db:
            db.row_factory = sqlite3.Row
            db.execute('begin')
            names = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
            row = db.execute('select seq,body from state where id=1').fetchone() if 'state' in names else None
            check(row, 'wrong_library', '该库没有已建立的对局')
            ledger = {t: [dict(r) for r in db.execute('select * from {} order by rowid'.format(t))]
                      if t in names else [] for t in LEDGER}
            seq, body = row
    except sqlite3.Error as e:
        raise ScopedError('wrong_library', '正式库不能只读打开：' + str(e))
    try:
        s = json.loads(body)
        kept = own_ledger(s, ledger)
    except (ValueError, KeyError, TypeError) as e:
        raise ScopedError('wrong_library', '正式库的状态或决策账无法解析：' + str(e))
    return dict(path=str(Path(str(path)).resolve()), seq=seq, state=s, ledger=kept,
                version=fingerprint([seq, body, kept]))


def read_reported(path):
    """正式日志里各条答复来自哪份局部提案，见 scoped_basis.reported_of。日志只增不改，比决策账晚读也不会配错。"""
    try:
        with closing(_readonly(path, 'wrong_library')) as db:
            return reported_of(db)
    except (sqlite3.Error, ValueError) as e:
        if isinstance(e, ScopedError):
            raise
        raise ScopedError('wrong_library', '正式日志不能读取：' + str(e))


def own_ledger(s, ledger):
    """只带走本局、本方、本分支的账。库内若混有其他席位的记录，不进隔离实例。"""
    ident = [str(s['game']), str(s['side']), str(s['branch'])]
    own = [q for q in ledger['question']
           if [json.loads(q['ident'])[k] for k in ('game', 'side', 'branch')] == ident]
    keys, scope = {q['key'] for q in own}, canon(ident)
    kept = dict(question=own)
    for t in ('attempt', 'grant_log'):
        kept[t] = [r for r in ledger[t] if r['key'] in keys]
    for t in ('alias', 'lineage_log'):
        kept[t] = [r for r in ledger[t] if r['scope'] == scope]
    return kept


def read_memory(s):
    """登记的记忆库的当前版本。没有接库或库已缺失时 seq 为 None，并写明原因，不推算序号。"""
    path = (s.get('links') or {}).get('memory')
    if not path:
        return dict(seq=None, why='disabled', version=None)
    if not Path(path).is_file():
        return dict(seq=None, why='missing', version=None)
    try:
        with closing(_readonly(path, 'wrong_memory')) as db:
            row = db.execute('select seq,data from revisions order by seq desc limit 1').fetchone()
        check(row, 'wrong_memory', '记忆库没有任何版本')
        m = json.loads(zlib.decompress(row[1]).decode('utf8'))
    except (sqlite3.Error, zlib.error, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ScopedError('wrong_memory', '记忆库不能读取：' + str(e))
    check(m.get('scope') == '{}/{}'.format(s['game'], s['branch']) and m.get('viewer') == s['side']
          and m.get('seq') == row[0], 'wrong_memory', '记忆库不属于本局、本分支或本方')
    check(m.get('snapshot') == s['snapshot'], 'memory_unsynced', '记忆库与正式盘面尚未同步', status='stale')
    return dict(seq=row[0], why=None, version=[row[0], hashlib.sha256(row[1]).hexdigest()])


# 核对 -----------------------------------------------------------------
def verify(raw, src):
    """正式库须属于该席位且已封存，读点须与库内盘面一致。返回规则版本。"""
    s, caller, point = raw['state'], src['caller'], src['point']
    session = (s.get('links') or {}).get('session')
    check((session or s['game']) == point['game_id'], 'wrong_library', '正式库不属于本局', 'point/game_id')
    check(s['branch'] == point['branch'], 'wrong_library', '正式库不属于本分支', 'point/branch')
    check(s['side'] == caller['side'], 'wrong_library', '正式库不属于调用方的席位', 'caller/side')
    check(s.get('scope_kind') is None, 'wrong_library', '来源是局部隔离库，不是正式库')
    rules_rev = sealed(raw, session, point)
    clock = {k: s['clock'].get(k) for k in ('turn', 'sop', 'first')}
    check(not s.get('frozen'), 'formal_unclear', '上一批正式回执未核清，当前盘面不能作依据')
    check(s.get('validated'), 'board_unverified', '正式盘面尚未通过起点校验', status='stale')
    check(s['snapshot'] == point['snapshot'], 'board_mismatch', '存档指纹不符', 'point/snapshot', 'stale')
    check(clock == point['clock'], 'clock_mismatch', '时点或先手不符', 'point/clock', 'stale')
    check((s.get('pending') or {}).get('actor') == point['pending_actor'], 'pending_mismatch', '待决方不符',
          'point/pending_actor', 'stale')
    return rules_rev


def sealed(raw, session, point):
    """按建局登记重新打开启动交接包。没有测试旁路：未封存一律拒绝。"""
    s, ref = raw['state'], raw['state'].get('startup') or {}
    check(ref.get('project') and ref.get('seal'), 'unsealed', '对局没有封存的启动档案')
    check(ref['seal'] == point['seal'], 'seal_mismatch', '读点与建局登记的封存不符', 'point/seal')
    if str(ROOT) not in sys.path:
        sys.path.append(str(ROOT))
    from startup.package import Package
    try:
        package = Package.open(ref['project'], ref['seal'])
        binding, sides, module = package.binding(), package.sides(), package.module()
    except (ValueError, KeyError, OSError) as e:
        raise ScopedError('unsealed', '启动档案未封存或已变化：' + str(e))
    check(package.ref()['id'] == ref.get('id') and binding == ref.get('binding') and set(sides) == set(s['sides']),
          'seal_mismatch', '启动档案、规则绑定或阵营与建局登记不符')
    if session:
        seat(raw, Path(ref['project']), session, module['sha256'])
    return binding['rules_rev']


def seat(raw, project, session, module):
    """有会话登记时，正式库必须正是该席位登记的运行库，同内容的副本也不算。"""
    folder = str(ROOT / 'session')
    if folder not in sys.path:
        sys.path.append(folder)
    import workspace
    s = raw['state']
    try:
        sess = workspace.load(project)
        run = workspace.layout(project, sess, s['side'], s['branch'])['run']
    except (ValueError, KeyError, OSError) as e:
        raise ScopedError('seat_mismatch', '会话没有登记该席位：' + str(e))
    check(sess['game_id'] == session and (sess['bindings'].get('module') or {}).get('sha256') == module,
          'seat_mismatch', '会话登记的对局或模组不符')
    check(run.resolve() == Path(raw['path']), 'wrong_library', '不是该席位登记的运行库')


# 投影 -----------------------------------------------------------------
def targets(work, spec):
    """白名单目标在原生状态中的层级。未知目标和层级冲突在此拒绝。"""
    out, required = {}, work.required()
    for i, key in enumerate(spec['allow']['targets']):
        path = 'spec/allow/targets/{}'.format(i)
        if key in required:
            work.plan(key)          # 原生的惰性登记，status=missing、version=0，只发生在隔离实例
        if key in work.s['plans']:
            level = level_of(key)
        else:
            check(key in work.s['items'], 'unknown_target', '没有这个计划或事项 ' + key, path)
            level = work.s['items'][key].get('level', 'L0')
        check(level in spec['allow']['levels'], 'scope_expansion', key + ' 的层级不在白名单内', path)
        out[key] = level
    check(out[spec['root']['target']] == spec['root']['level'], 'level_conflict', '根目标与层级不符', 'spec/root/level')
    return out


def dependencies(work, levels):
    """白名单内可向下展开的边，全部由原生上下级关系反推。关系没有登记的目标不出现，与空数组区分。"""
    s, now = work.s, 'L2:{}'.format(work.s['clock']['turn'])
    out = {}
    for key, level in levels.items():
        past = level == 'L2' and key != now                       # 事项只登记在当前回合下
        loose = key in s['items'] and level != 'L0' and any(      # 事项之间没有登记父子关系
            k != key and k in s['items'] and RANK.index(v) > RANK.index(level) for k, v in levels.items())
        if not past and not loose:
            out[key] = []
    for key in levels:
        for parent in work.parents(key) if key in s['plans'] else [now]:
            if parent in out:
                out[parent].append(key)
    return {k: sorted(v) for k, v in out.items()}


def watched(work, spec, levels):
    s, keys = work.s, set(spec['root']['watch'])
    for key, level in levels.items():
        group = [p for k, p in s['plans'].items() if level_of(k) == 'L3'] if level == 'L3' and s.get('l3_round') \
            else [s['plans'].get(key) or s['items'].get(key)]
        for obj in group:
            keys.update(obj.get('watch') or [])
    return sorted(keys)


def project(raw, src, spec, work, rules_rev, memory_seq):
    """由隔离实例生成交换视图。只含白名单目标及其关注值；关注但未知的事实写 null。"""
    s = work.s
    levels = targets(work, spec)
    facts = {k: deepcopy(s['facts'].get(k)) for k in watched(work, spec, levels)}
    evidence = {'fact:' + k: dict(key=k, value=v) for k, v in facts.items() if v is not None}
    plans, items = {}, {}
    for key, level in levels.items():
        obj = s['plans'].get(key)
        if obj is not None:
            plans[key] = deepcopy(obj)
        else:
            obj = s['items'][key]
            items[key] = dict({k: deepcopy(v) for k, v in obj.items() if k not in PRIVATE},
                              level=level, lineage=obj.get('lineage', key))
        for ref in obj.get('evidence') or []:
            evidence.setdefault(str(ref), dict(targets=[])).setdefault('targets', []).append(key)
    view = dict(facts=facts, plans=plans, items=items, dependencies=dependencies(work, levels),
                authors={k: v for k, v in s['authors'].items() if k in spec['allow']['levels']},
                evidence=evidence, rules=dict(rules_rev=rules_rev), tool_results={})
    # 上级计划的版本也是问题依据（planning 的 extra），一并登记以便发现过期。没有版本的不登记，与原生 plan_refs 相同
    bound = set(plans)
    for key in levels:
        bound.update(work.parents(key) if key in plans else ['L2:{}'.format(s['clock']['turn'])])
    versions = {k: s['plans'][k]['version'] for k in sorted(bound)
                if s['plans'].get(k, {}).get('version')}
    point, opened = deepcopy(src['point']), raw['state'].get('open')
    context = dict(caller=deepcopy(src['caller']), point=point, rules_rev=rules_rev, memory_seq=memory_seq,
                   plans=versions, open_id=opened['id'] if opened else None,

                   view_rev=fingerprint([view, point, rules_rev, memory_seq, versions, raw['ledger']]))
    return conform('context', context), conform('view', view)
