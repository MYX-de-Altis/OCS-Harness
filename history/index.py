"""历史索引。只读打开调度器库、记忆库和批次目录，给每条记录统一事件号并建立关联边。Python 3.6+。

事件号：`类:对局/阵营/分支#本地号`，对局、阵营、分支各自做 URL 转义。本地号取自来源自身的稳定标识
（指令号、尝试序号、问题键、批次指纹、文件 SHA-256、记忆库版本号），重建索引不会变号。
本模块不写任何被查询的库：SQLite 一律用 mode=ro 打开，批次目录只读文件。
"""
import hashlib
import json
import re
import sqlite3
import zlib
from pathlib import Path
from urllib.parse import quote, unquote

HERE = Path(__file__).resolve().parent
FIELDS = json.loads((HERE / 'fields.json').read_text(encoding='utf-8'))
KINDS = dict(init='init', ins='instruction', rep='report', note='note', q='question', att='attempt',
             grant='grant', lin='lineage', esc='escalation', evt='event', batch='batch', file='file',
             rev='revision', rec='record', ann='annotation', use='usage', io='io', snap='snapshot')
RECEIPTS = ('EXECUTE', 'ADVANCE', 'RECOVER')
RANK = ['L4', 'ORG', 'L3', 'L2', 'L1', 'L0']
FAR = 10 ** 9
POINT = re.compile(r'^T(\d+)(?:/(\d+))?$')


class HistoryError(ValueError):
    """带错误码的失败。code 见 README 的错误表。"""
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code, self.message = code, message


def canon(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def digest(x):
    """与 loop/ledger.py 的 digest 相同：规范化 JSON 的 SHA-256 前 16 位。"""
    return hashlib.sha256(canon(x).encode('utf8')).hexdigest()[:16]


def sha_file(path):
    h = hashlib.sha256()
    with open(str(path), 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def scope_of(game, side, branch):
    return '/'.join(quote(str(x), safe='') for x in (game, side, branch))


def scope_parts(scope):
    parts = str(scope).split('/')
    if len(parts) != 3 or not all(parts):
        raise HistoryError('bad_request', '范围须为 对局/阵营/分支')
    return dict(zip(('game', 'side', 'branch'), (unquote(p) for p in parts)))


def as_scope(x):
    if isinstance(x, dict):
        if not all(x.get(k) not in (None, '') for k in ('game', 'side', 'branch')):
            raise HistoryError('bad_request', '范围须给出 game、side、branch')
        return scope_of(x['game'], x['side'], x['branch'])
    scope_parts(x)
    return str(x)


def make_id(kind, scope, local):
    if kind not in KINDS:
        raise HistoryError('bad_request', '未知事件类别 ' + str(kind))
    return '{}:{}#{}'.format(kind, scope, local)


def parse_id(eid):
    try:
        kind, rest = str(eid).split(':', 1)
        scope, local = rest.split('#', 1)
        out = scope_parts(scope)
    except (ValueError, HistoryError):
        raise HistoryError('bad_id', '事件号格式应为 类:对局/阵营/分支#本地号：' + str(eid))
    if kind not in KINDS:
        raise HistoryError('bad_id', '未知事件类别 ' + kind)
    out.update(kind=kind, type=KINDS[kind], scope=scope, local=local)
    return out


def ro(path):
    """只读连接。来源库不存在时报错，不会顺手建一个空库。"""
    p = Path(str(path)).resolve()
    if not p.is_file():
        raise HistoryError('not_found', '找不到数据库 ' + str(path))
    db = sqlite3.connect(p.as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    return db


def units_in(obj, keys=None, out=None):
    """从动作、提案等对象里取出算子号、堆号和格号。键名在 fields.json 里配置。"""
    keys = FIELDS['unit_keys'] if keys is None else keys
    out = [] if out is None else out
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys:
                for x in (v if isinstance(v, list) else [v]):
                    if isinstance(x, str) and x and x not in out:
                        out.append(x)
            if isinstance(v, (dict, list)):
                units_in(v, keys, out)
    elif isinstance(obj, list):
        for v in obj:
            units_in(v, keys, out)
    return out


def level_of(key):
    return str(key).split(':')[0]


def defect_ids(defects):
    """与调度器给反例编号的办法相同：自带 id 的用 id，否则取内容指纹。"""
    return [d['id'] if isinstance(d, dict) and d.get('id') else 'defect:' + digest(d) for d in defects or []]


# 读来源 -------------------------------------------------------------------
def read_loop(path):
    db = ro(path)
    try:
        tables = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
        out = dict(path=str(Path(str(path)).resolve()), state=None, seq=0, journal=[], questions={}, attempts=[],
                   grants=[], lineage=[], alias=[], scopes=[])
        if 'state' in tables:
            row = db.execute('select seq,body from state where id=1').fetchone()
            if row:
                out.update(seq=row[0], state=json.loads(row[1]))
        if 'journal' in tables:
            out['journal'] = [dict(n=r[0], seq=r[1], kind=r[2], body=json.loads(r[3]))
                              for r in db.execute('select n,seq,kind,body from journal order by n')]
        if 'question' in tables:
            for r in db.execute('select * from question order by rowid'):
                q = dict(r)
                for k in ('ident', 'watch', 'wake', 'result'):
                    q[k] = json.loads(q[k])
                q['scope'] = scope_of(*(q['ident'][k] for k in ('game', 'side', 'branch')))
                out['questions'][q['key']] = q
        if 'attempt' in tables:
            for r in db.execute('select * from attempt order by n'):
                a = dict(r)
                for k in ('facts', 'evidence', 'params', 'affects', 'reasons', 'result'):
                    a[k] = json.loads(a[k])
                out['attempts'].append(a)
        if 'grant_log' in tables:
            out['grants'] = [dict(r) for r in db.execute('select * from grant_log order by n')]
        for name in ('lineage_log', 'alias'):
            if name in tables:
                rows = [dict(r) for r in db.execute('select * from ' + name)]
                for r in rows:
                    r['scope'] = scope_of(*json.loads(r['scope']))
                out['lineage' if name == 'lineage_log' else 'alias'] = rows

        out['bindings'] = [dict(r) for r in db.execute('select * from plan_binding order by n')] \
            if 'plan_binding' in tables else []
        s = out['state']
        if s:
            out['scopes'] = [scope_of(s['game'], s['side'], s.get('branch', 'main'))]
        else:
            out['scopes'] = sorted({q['scope'] for q in out['questions'].values()} |
                                   {r['scope'] for r in out['lineage'] + out['alias']})
        return out
    finally:
        db.close()


def read_memory(path):
    db = ro(path)
    try:
        rows = db.execute('select seq,data,log from revisions order by seq').fetchall()
    except sqlite3.DatabaseError as e:
        raise HistoryError('bad_source', '不是记忆库：' + str(e))
    finally:
        db.close()
    if not rows:
        raise HistoryError('bad_source', '记忆库没有任何版本')
    versions = [(r[0], json.loads(zlib.decompress(r[1]).decode('utf8')), json.loads(r[2])) for r in rows]
    head = versions[-1][1]
    game, branch = head['scope'].split('/')
    return dict(path=str(Path(str(path)).resolve()), versions=versions, head=head,
                scope=scope_of(game, head['viewer'], branch), origin=head.get('origin'))


def read_batch(root):
    """读一个执行批次目录：请求、检查点、存档、日志和旁边的恢复日志目录。只读，不重放。"""
    root = Path(str(root)).resolve()
    names = FIELDS['batch_files']
    for role in ('request', 'checkpoint'):
        if not (root / names[role]).is_file():
            raise HistoryError('bad_batch', '批次目录缺 {}：{}'.format(names[role], root))
    manifest = json.loads((root / names['request']).read_text(encoding='utf-8-sig'))
    cp = json.loads((root / names['checkpoint']).read_text(encoding='utf-8-sig'))
    req = manifest.get('request', manifest)
    actions = req.get('actions', [])
    files = {role: dict(name=name, sha256=sha_file(root / name), bytes=(root / name).stat().st_size)
             for role, name in sorted(names.items()) if (root / name).is_file()}
    problems = []
    for role in ('vsav', 'vlog'):
        if role not in files:
            problems.append('缺 ' + names[role])
        elif cp.get(role) and cp[role] != files[role]['sha256']:
            problems.append(names[role] + ' 指纹与检查点不符')
    if manifest.get('module') and cp.get('module') and manifest['module'] != cp['module']:
        problems.append('请求与检查点的模组指纹不符')
    v = cp.get('verification') or {}
    if v and v.get('status') != 'MATCH':
        problems.append('回放比对未通过')
    missing = [a.get('event') for a in actions if a.get('event') not in (cp.get('events') or {})]
    if missing:
        problems.append('检查点缺事件：' + '、'.join(str(x) for x in missing))
    jdir = root.parent / (root.name + FIELDS['journal_suffix'])
    journal = dict(path=str(jdir), exists=jdir.is_dir(), locked=False, files={})
    if jdir.is_dir():
        journal['locked'] = (jdir / FIELDS['journal_lock']).exists()
        journal['files'] = {p.name: sha_file(p) for p in sorted(jdir.iterdir()) if p.is_file()}
        if journal['locked']:
            problems.append('批次执行中或存在未解决的恢复锁')
    return dict(root=str(root), sha=digest(actions), start=req.get('sha256'), module=cp.get('module'),
                actions=actions, checkpoint=cp, files=files, journal=journal, problems=problems,
                verification=v, pending=cp.get('pending'), phase=cp.get('phase'))


# 索引 ---------------------------------------------------------------------
class Index:
    """一个范围（对局、阵营、分支）内的全部历史节点和关联边。

    loop 调度器库或单独的决策账库；memory 记忆库；batches 批次目录列表；store 是 history 自己的旁库
    （批注、用量、输入输出留档、状态快照），见 store.py。来源的范围必须一致，否则拒绝，分支之间不混查。
    """

    def __init__(self, loop=None, memory=None, batches=(), scope=None, store=None, directions=None):
        self.nodes, self.edges, self.out, self.inn = {}, [], {}, {}
        self.scope = as_scope(scope) if scope else None
        self.directions = dict(directions or {})
        self.loop = self.memory = None
        self.batches, self.unlinked, self.skipped = [], [], {}
        self.store = store
        if loop:
            self.loop = read_loop(loop)
            scopes = self.loop['scopes']
            if self.scope is None and len(scopes) > 1:
                raise HistoryError('scope_required', '该库里有多个分支，须指定 scope：' + '、'.join(scopes))
            if self.scope is None and scopes:
                self.scope = scopes[0]
            if self.loop['state'] and scopes[0] != self.scope:
                raise HistoryError('scope_mismatch', '调度器库属于 {}，不是 {}'.format(scopes[0], self.scope))
        if memory:
            self.memory = read_memory(memory)
            if self.scope is None:
                self.scope = self.memory['scope']
            if self.memory['scope'] != self.scope:
                raise HistoryError('scope_mismatch', '记忆库属于 {}，不是 {}'.format(self.memory['scope'], self.scope))
        if self.scope is None:
            raise HistoryError('scope_required', '只给批次目录时须指定 scope')
        self.items, self.ins, self.rep, self.emit = {}, {}, {}, {}
        self.plans_now, self.facts_by, self.made = {}, {}, {}
        if self.loop:
            self._loop()
        if self.memory:
            self._memory()
        linked = {n['sha'] for n in self.nodes.values() if n['type'] == 'batch'}
        requests = {n['request'] for n in self.nodes.values() if n['type'] == 'batch' and n.get('request')}
        for root in batches:
            b = read_batch(root)
            req = b['files']['request']['sha256']
            if (self.loop or self.memory) and b['sha'] not in linked and req not in requests:
                # 本范围的回执和记忆库都没有引用它：可能属于别的分支，不并入
                self.unlinked.append(b['root'])
                continue
            self.batches.append(b)
            self._batch(b)
        if store is not None:
            self._store(store)
        self._settle()

    # 基本操作 -------------------------------------------------------------
    def id(self, kind, local):
        return make_id(kind, self.scope, local)

    def add(self, prefix, local, src, seq, **attrs):
        nid = self.id(prefix, local)
        node = self.nodes.get(nid)
        if node is None:
            node = dict(id=nid, type=KINDS[prefix], src=src, seq=seq, turn=None, sop=None, level=None,
                        direction=None, target=None, units=[], title='', data=None)
            self.nodes[nid] = node
        for k, v in attrs.items():
            if k == 'units':
                node['units'] += [u for u in v if u not in node['units']]
            elif v is not None or k not in node:
                node[k] = v
        return node

    def link(self, src, dst, rel, flow=True):
        """flow 为真表示因果或授权方向（上游 → 下游），追溯沿它走；否则只是同属关系。"""
        if src in self.nodes and dst in self.nodes and (src, dst, rel) not in self.out.setdefault(src, {}):
            self.out[src][(src, dst, rel)] = flow
            self.inn.setdefault(dst, {})[(src, dst, rel)] = flow
            self.edges.append(dict(src=src, dst=dst, rel=rel, flow=flow))

    def direction_of(self, target):
        target = '' if target is None else str(target)
        if target in self.directions:
            return self.directions[target]
        if target.startswith('L3:'):
            return target[3:]
        item = self.items.get(target) or {}
        return item.get('direction') or self.directions.get(item.get('lineage'))

    def units_of(self, body):
        out = []
        for k in FIELDS['unit_containers']:
            if isinstance(body, dict) and body.get(k) is not None:
                units_in(body[k] if isinstance(body[k], (dict, list)) else {}, out=out)
        answer = body.get('answer') if isinstance(body, dict) else None
        if isinstance(answer, dict):
            units_in(dict(decision=answer.get('decision'), pending=answer.get('pending')), out=out)
        return out

    def event(self, name, src, seq, **attrs):
        board = not str(name).startswith(tuple(FIELDS['signal_prefixes']))
        return self.add('evt', name, src, seq, title=str(name), board=board, **attrs)

    # 调度器库和决策账 -------------------------------------------------------
    def _loop(self):
        L, scope = self.loop, self.scope
        for row in L['journal']:
            for i in row['body'].get('items') or []:
                if isinstance(i, dict) and i.get('id'):
                    self.items.setdefault(i['id'], {}).update(i)
        clock = {}
        producers = []
        for row in L['journal']:
            body, kind, n = row['body'], row['kind'], row['n']
            base = dict(jseq=row['seq'], data=body)
            if kind == 'init':
                clock = dict(body.get('clock') or {})
                self.add('init', row['seq'], 'loop', n, title='建立对局', turn=clock.get('turn', 1),
                         sop=clock.get('sop', 0), **base)
            elif kind == 'instruction':
                clock = dict(body.get('clock') or clock)
                target = body.get('focus') or body.get('item') or body.get('key')
                if target is None and body.get('choice') == 'confirm':
                    about = self.ins.get(body.get('about'))
                    target = about and about['target']
                if target is None and body.get('frozen'):
                    target = self.ins.get((body['frozen'].get('instruction') or {}).get('id'), {}).get('target')
                pending = body.get('pending') or (body.get('answer') or {}).get('pending')
                if target is None and isinstance(pending, dict):
                    target = 'choice:' + str(pending.get('choice'))
                level = body.get('level') or (level_of(target) if target and level_of(target) in
                                              ('L4', 'ORG', 'L3', 'L2', 'L1', 'L0') else None) or \
                    (self.items.get(target) or {}).get('level')
                node = self.add('ins', body['id'], 'loop', n, title=body['kind'] + (' ' + str(target) if target else ''),
                                turn=clock.get('turn'), sop=clock.get('sop'), level=level, target=target,
                                direction=self.direction_of(target), units=self.units_of(body), kind=body['kind'],
                                **base)
                self.ins[body['id']] = node
                if body.get('choice') == 'confirm' and body.get('about') in self.rep:
                    self.link(self.rep[body['about']]['id'], node['id'], 'confirm')
                frozen = (body.get('frozen') or {}).get('instruction') or {}
                if frozen.get('id') in self.ins:
                    self.link(self.ins[frozen['id']]['id'], node['id'], 'recovers')
                item = str((body.get('question') or {}).get('ident', {}).get('item', ''))
                if body['kind'] == 'MODEL' and not item.startswith('plan:') or \
                        body['kind'] == 'WAIT' and body.get('choice') == 'plan':
                    self._govern(node)
                for k, pair in (body.get('changed') or {}).items() if body['kind'] == 'MODEL' else []:
                    src = self.facts_by.get((k, canon(pair[1])))
                    if src:
                        self.link(src, node['id'], 'fact')
                if body['kind'] == 'EXECUTE':
                    want = digest(body['batch']) if body.get('mode') == 'batch' else \
                        digest((body.get('answer') or {}).get('decision'))
                    found = [p for p in producers if p[0] == want and p[1] in (target, 'pending')] or \
                        [p for p in producers if p[0] == want]
                    origin = self.rep.get(body.get('authorized_by'))
                    if origin and origin['target'] == target:
                        self.link(origin['id'], node['id'], 'authorized_by_id')
                    elif found and not body.get('authorized_by'):
                        self.link(found[-1][2], node['id'], 'authorizes')
                    if body.get('mode') == 'batch':
                        node['batch_sha'] = want
            elif kind == 'report':
                ins = self.ins.get(body.get('id'))
                if ins is None:
                    continue
                node = self.add('rep', body['id'], 'loop', n, title='报回 ' + ins['title'], turn=ins['turn'],
                                sop=ins['sop'], level=ins['level'], target=ins['target'],
                                direction=ins['direction'], units=self.units_of(body), kind=ins['kind'], **base)
                self.rep[body['id']] = node
                self.link(ins['id'], node['id'], 'answered')
                ib = ins['data']
                if body.get('batch') is not None:
                    producers.append((digest(body['batch']), ins['target'], node['id']))
                if 'decision' in body:
                    producers.append((digest(body['decision']), 'pending', node['id']))
                if ib['kind'] == 'MODEL' and ib.get('focus') == 'pending' and 'proposal' in body:
                    producers.append((digest(body['proposal']), 'pending', node['id']))
                self._emit(node, body.get('events') or [])
                self._facts(node, body)
                found = defect_ids(body.get('defects'))
                if ib['kind'] in RECEIPTS and body.get('status') == 'rejected' and not found:
                    found = ['defect:' + digest(['rejected', ib.get('batch'), ib.get('answer'), ib.get('snapshot')])]
                for d in found:
                    self.made.setdefault(d, node['id'])
                if ib['kind'] in RECEIPTS and body.get('status') == 'confirmed':
                    exe = ib if ib['kind'] != 'RECOVER' else (ib.get('frozen') or {}).get('instruction') or {}
                    sha = body.get('batch_sha') or (digest(exe['batch']) if exe.get('mode') == 'batch' else None)
                    if sha:
                        b = self.add('batch', sha, 'loop', n, title='批次 ' + sha, sha=sha, turn=ins['turn'],
                                     sop=ins['sop'], target=ins['target'], direction=ins['direction'],
                                     root=body.get('source'), start=body.get('start'), end=body.get('snapshot'))
                        self.link(node['id'], b['id'], 'receipt')
                        for e in body.get('events') or []:
                            self.link(b['id'], self.id('evt', e), 'contains')
            else:
                node = self.add('note', row['seq'], 'loop', n, title='外部同步 ' + str(body.get('why', '')),
                                turn=clock.get('turn'), sop=clock.get('sop'), **base)
                self._emit(node, body.get('events') or [])
                self._facts(node, body)
        # 决策账
        mine = {k: q for k, q in L['questions'].items() if q['scope'] == scope}
        self.skipped['questions'] = len(L['questions']) - len(mine)
        last = 0
        for a in L['attempts']:
            q = mine.get(a['key'])
            if not q:
                continue
            ins = self.ins.get(a['step'])
            rep = self.rep.get(a['step'])
            last = seq = (rep or ins or {}).get('seq', last)
            m = POINT.match(q['ident']['point'])
            target = (ins or {}).get('target') or q['ident']['lineage']
            node = self.add('att', a['n'], 'loop', seq + 0.5, key=a['key'], outcome=a['outcome'],
                            grounds=a['grounds'], title='{} {}'.format(a['outcome'], q['ident']['lineage']),
                            level=q['level'], target=target, direction=self.direction_of(target),
                            turn=ins['turn'] if ins else (int(m.group(1)) if m else None),
                            sop=ins['sop'] if ins else (int(m.group(2)) if m and m.group(2) else None),
                            units=units_in(dict(candidate=a['params'], result=a['result']),
                                           FIELDS['unit_keys']), at=a['at'], data=a, exact=bool(ins),
                            jseq=(rep or ins or {}).get('jseq'))
            qn = self.add('q', a['key'], 'loop', seq + 0.4, title='问题 {} {}'.format(
                q['ident']['item'], q['ident']['lineage']), level=q['level'], target=target,
                direction=node['direction'], turn=node['turn'], sop=node['sop'], data=q)
            self.link(qn['id'], node['id'], 'attempt', flow=False)
            if ins and ins['kind'] == 'MODEL':
                self.link(ins['id'], node['id'], 'recorded')
                if rep:
                    self.link(node['id'], rep['id'], 'outcome')
            elif rep:
                self.link(rep['id'], node['id'], 'revokes')
            for k, v in a['facts'].items():
                if k.startswith('plan:'):
                    self.link(self.id('evt', '{}@{}'.format(k, v)), node['id'], 'basis')
            for e in a['evidence']:
                self.link(self.id('evt', e), node['id'], 'evidence')
                if str(e).startswith('esc:'):
                    self.link(self.id('esc', str(e)[4:]), node['id'], 'evidence')
            if a['outcome'] == 'escalated' and isinstance(a['result'], dict) and a['result'].get('escalation'):
                esc = self.add('esc', a['result']['escalation'], 'loop', seq + 0.6, title='上报 ' + str(target),
                               level=q['level'], target=a['target'], source=target, turn=node['turn'],
                               sop=node['sop'], direction=node['direction'], data=a['result'].get('request'))
                self.link(node['id'], esc['id'], 'raises')
        for n in [n for n in self.nodes.values() if n['type'] == 'attempt']:
            if n['outcome'] in ('rejected', 'repeat'):
                for d in defect_ids(n['data']['reasons']):
                    self.made.setdefault(d, n['id'])
        for n in [n for n in self.nodes.values() if n['type'] == 'attempt']:
            for e in n['data']['evidence']:
                if self.made.get(e) not in (None, n['id']):
                    self.link(self.made[e], n['id'], 'counterexample')
        for q in mine.values():
            self.add('q', q['key'], 'loop', 0, title='问题 {} {}'.format(q['ident']['item'], q['ident']['lineage']),
                     level=q['level'], data=q, target=self.nodes.get(self.id('q', q['key']), {}).get('target') or
                     q['ident']['lineage'])
        for ins in list(self.ins.values()):
            b = ins['data']
            for e in b.get('escalations') or []:
                self.link(self.id('esc', e.get('id')), ins['id'], 'delivered')
            for e in b.get('rulings') or []:
                self.link(self.id('esc', e.get('id')), ins['id'], 'ruled')
            if isinstance(b.get('pending'), dict) and b['pending'].get('escalation'):
                self.link(self.id('esc', b['pending']['escalation']), ins['id'], 'delivered')
        # 复用旧结论直接执行的批次：没有新的报回可连，按批次指纹连到当初通过的那次尝试
        accepted = {}
        for n in self.nodes.values():
            if n['type'] == 'attempt' and n['outcome'] == 'accepted' and isinstance(n['data']['result'], dict) \
                    and n['data']['result'].get('batch') is not None:
                accepted.setdefault(digest(n['data']['result']['batch']), n['id'])
        for ins in self.ins.values():
            if ins.get('batch_sha') and not ins['data'].get('authorized_by') and not any(k[2] == 'authorizes' for k in self.inn.get(ins['id'], {})):
                if ins['batch_sha'] in accepted:
                    self.link(accepted[ins['batch_sha']], ins['id'], 'authorizes')
        for g in L['grants']:
            if g['key'] in mine:
                node = self.add('grant', g['n'], 'loop', 0, title='追加预算 {}'.format(g['amount']), at=g['at'],
                                data=g, target=self.nodes[self.id('q', g['key'])]['target'])
                self.link(node['id'], self.id('q', g['key']), 'grant', flow=False)
        for r in L['lineage']:
            if r['scope'] == scope:
                self.add('lin', r['n'], 'loop', 0, title='沿革 {} → {}（{}）'.format(r['old'], r['new'], r['kind']),
                         target=r['new'], at=r['at'], data=r, direction=self.direction_of(r['new']))
        self.skipped['lineage'] = sum(r['scope'] != scope for r in L['lineage'])

    def _emit(self, node, events):
        for e in events:
            ev = self.event(e, 'loop', node['seq'] + 0.7, turn=node['turn'], sop=node['sop'])
            if e not in self.emit:
                self.emit[e] = node['id']
                self.link(node['id'], ev['id'], 'emits')
            if str(e).startswith('plan:') and '@' in str(e):
                self.plans_now[str(e)[5:].rsplit('@', 1)[0]] = ev['id']

    def _facts(self, node, body):
        for k, v in (body.get('facts') or {}).items() if isinstance(body.get('facts'), dict) else []:
            self.facts_by[(k, canon(v))] = node['id']

    def _govern(self, node):
        """事项和玩家定的计划没有把上级计划版本写进依据。按当时有效的最近一级上级计划连上。"""
        if node['data'].get('plan_refs'):
            for ref in node['data']['plan_refs']:
                self.link(self.id('evt',ref),node['id'],'plan_version')
            return
        level = node['level']
        above = RANK[:RANK.index(level)] if level in RANK else RANK
        for lv in reversed(above):
            keys = [k for k in self.plans_now if level_of(k) == lv]
            mine = [k for k in keys if k == '{}:{}'.format(lv, node['turn'])]
            for k in mine or keys:
                self.link(self.plans_now[k], node['id'], 'governs')
            if keys:
                return

    # 记忆库 ---------------------------------------------------------------
    def _memory(self):
        M = self.memory
        seen, where = {}, {}
        for i, p in enumerate(M['head'].get('prior') or []):
            self.add('rev', 'prior-{}'.format(i), 'memory', p.get('seq', 0) - 0.5, title='导入前的记录 ' +
                     str(p.get('type', '')), data=p, mseq=p.get('seq'))
        for seq, s, log in M['versions']:
            rev = self.add('rev', seq, 'memory', seq, title='记忆库版本 {} {}'.format(seq, log.get('type', '')),
                           data=log, mseq=seq, snapshot=s.get('snapshot'))
            for k, r in s['records'].items():
                tag = '{}@{}'.format(k, r['rev'])
                if seen.get(k) == r['rev']:
                    continue
                d = r['data']
                direction = k if r['kind'] == 'direction' else d.get('direction') if r['kind'] == 'strategy' \
                    else d.get('owner') if r['kind'] == 'task' else None
                if r['kind'] == 'execution' and d.get('task') in s['records']:
                    direction = s['records'][d['task']]['data'].get('owner')
                node = self.add('rec', tag, 'memory', seq + 0.1, title='{} {}'.format(r['kind'], r['title']),
                                level=r['level'], target=k, direction=direction, kind=r['kind'], rev=r['rev'],
                                retired=r['until'] is not None, data=r, mseq=seq, note=s['notes'].get(k),
                                units=units_in(d))
                self.link(rev['id'], node['id'], 'writes', flow=False)
                if k in where:
                    self.link(where[k], node['id'], 'revised', flow=False)
                seen[k], where[k] = r['rev'], node['id']
            for k, r in s['records'].items():
                for p in self._parents(r):
                    if p in where and p != k:
                        self.link(where[p], where[k], 'guides')
            if log.get('type') == 'batch':
                receipt, events = log['receipt'], log.get('events', [])
                sha = digest([s['actions'][e] for e in events])
                b = self.add('batch', sha, 'memory', seq - 0.1, title='批次 ' + sha, sha=sha,
                             root=receipt.get('root'), start=receipt.get('start'), end=receipt.get('vsav'),
                             request=receipt.get('request'), receipt=receipt)
                self.link(b['id'], rev['id'], 'synced')
                for role in ('start', 'vsav', 'vlog', 'request', 'checkpoint', 'module'):
                    if receipt.get(role):
                        self._file(b, receipt[role], role, seq)
                for e in events:
                    a = s['actions'][e]
                    ev = self.event(e, 'memory', seq - 0.05, units=units_in(a), action=a,
                                    result=(s['checkpoint'].get('events') or {}).get(e))
                    self.link(b['id'], ev['id'], 'contains')
        for e, a in M['head']['actions'].items():
            self.event(e, 'memory', M['head']['seq'], units=units_in(a), action=a,
                       result=(M['head']['checkpoint'].get('events') or {}).get(e))

    @staticmethod
    def _parents(r):
        d = r['data']
        fields = dict(execution=['task'], task=['owner', 'supports', 'depends_on'], turn=['strategy_ids'],
                      strategy=['direction'], direction=['grand_ids']).get(r['kind'], [])
        out = []
        for name in fields:
            v = d.get(name) or []
            out += v if isinstance(v, list) else [v]
        return out

    def _file(self, batch, sha, role, seq, **attrs):
        f = self.add('file', sha, batch['src'], seq, title='{} {}'.format(role, sha[:12]), sha256=sha, **attrs)
        f.setdefault('roles', [])
        if role not in f['roles']:
            f['roles'].append(role)
        self.link(batch['id'], f['id'], role)

    # 批次目录 -------------------------------------------------------------
    def _batch(self, b):
        cp = b['checkpoint']
        node = self.add('batch', b['sha'], 'batch', 0, title='批次 ' + b['sha'], sha=b['sha'], root=b['root'],
                        start=b['start'], end=cp.get('vsav'), request=b['files']['request']['sha256'],
                        problems=b['problems'], journal=b['journal'], verification=b['verification'],
                        pending=b['pending'], phase=b['phase'], on_disk=True)
        if b['start']:
            self._file(node, b['start'], 'start', 0)
        if b['module']:
            self._file(node, b['module'], 'module', 0)
        for role, f in b['files'].items():
            self._file(node, f['sha256'], role, 0, path=str(Path(b['root']) / f['name']), bytes=f['bytes'])
        for name, sha in b['journal']['files'].items():
            self._file(node, sha, 'journal:' + name, 0, path=str(Path(b['journal']['path']) / name))
        for i, a in enumerate(b['actions']):
            result = (cp.get('events') or {}).get(a.get('event'))
            ev = self.event(a.get('event'), 'batch', i, units=units_in(a), action=a, result=result,
                            dice=(result or {}).get('dice') or a.get('dice'))
            self.link(node['id'], ev['id'], 'contains')
            if result and 'vlog' in b['files'] and not b['problems']:
                self.link(ev['id'], self.id('file',b['files']['vlog']['sha256']), 'recorded_in')

    # 旁库 ----------------------------------------------------------------
    def _store(self, store):
        for kind, rows in (('ann', store.annotations(self.scope)), ('use', store.usage(self.scope)),
                           ('io', store.io(self.scope))):
            for r in rows:
                ref = r.get('target') or (self.id('ins', r['step']) if r.get('step') else None)
                near = self.nodes.get(ref) or {}
                node = self.add(kind, r['n'], 'store', r['n'], at=r.get('at'), data=r,
                                title='{} {}'.format(KINDS[kind], r.get('kind') or r.get('name') or ''),
                                turn=near.get('turn'), sop=near.get('sop'), level=near.get('level'),
                                target=near.get('target'), direction=near.get('direction'))
                if near:
                    self.link(node['id'], near['id'], KINDS[kind], flow=False)

    # 收尾：把时点和方向沿关联补齐 ---------------------------------------------
    def _settle(self):
        for _ in range(3):
            for e in self.edges:
                a, b = self.nodes[e['src']], self.nodes[e['dst']]
                if e['rel'] in ('contains', 'receipt', 'synced', 'emits') or b['type'] == 'file':
                    for k in ('turn', 'sop', 'direction', 'target'):
                        if b[k] is None and a[k] is not None and (k != 'target' or b['type'] != 'event'):
                            b[k] = a[k]
                        if e['rel'] in ('contains', 'synced') and a[k] is None and b[k] is not None \
                                and k in ('turn', 'sop'):
                            a[k] = b[k]
            for e in self.edges:
                if e['rel'] == 'contains':
                    a, b = self.nodes[e['src']], self.nodes[e['dst']]
                    a['units'] += [u for u in b['units'] if u not in a['units']]
        rank = dict(loop=0, memory=1, batch=2, store=3)
        for n in self.nodes.values():
            n['order'] = (FAR if n['turn'] is None else n['turn'], FAR if n['sop'] is None else n['sop'],
                          rank[n['src']], n['seq'], n['id'])

    # 概览 ----------------------------------------------------------------
    def summary(self):
        types = {}
        for n in self.nodes.values():
            types[n['type']] = types.get(n['type'], 0) + 1
        return dict(scope=self.scope, parts=scope_parts(self.scope), nodes=len(self.nodes), edges=len(self.edges),
                    types=types, loop=self.loop and dict(path=self.loop['path'], seq=self.loop['seq']),
                    memory=self.memory and dict(path=self.memory['path'], seq=self.memory['head']['seq'],
                                                origin=self.memory['origin']),
                    batches=[b['root'] for b in self.batches], unlinked_batches=self.unlinked,
                    skipped_other_branches=self.skipped)

    def get(self, eid):
        p = parse_id(eid)
        if p['scope'] != self.scope:
            raise HistoryError('cross_branch', '事件 {} 属于 {}，当前范围是 {}'.format(eid, p['scope'], self.scope))
        if eid not in self.nodes:
            raise HistoryError('not_found', '没有这个事件 ' + str(eid))
        return self.nodes[eid]
