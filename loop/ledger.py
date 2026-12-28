"""OCS 决策账。按“同一问题”保存每次尝试，回答调用模型前的检查。Python 3.6+。

同一问题由 game、side、branch、lineage、item、point 六项定位，与会话、层级、任务编号无关。
本模块不调用模型，也不判断依据的真伪；依据的事件号和事实值由调用方提供并留档。
"""
import contextlib
import datetime
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parents[1]))
import harness_imports  # noqa: E402,F401  裸名按固定归属表查找

IDENT = ('game', 'side', 'branch', 'lineage', 'item', 'point')
OUTCOMES = ('accepted', 'rejected', 'repeat', 'revoked', 'escalated', 'waiting', 'done', 'dropped')
STATUS = dict(accepted='decided', rejected='open', repeat='open', revoked='open', escalated='escalated',
              waiting='waiting', done='closed', dropped='closed')
BUDGET = 3

TABLES = """
create table if not exists question(key text primary key, ident text, level text, status text,
  budget integer, used integer, watch text, wake text, result text, basis text);
create table if not exists attempt(n integer primary key autoincrement, key text, step text unique,
  grounds text, facts text, fp text, evidence text, candidate text, params text, affects text,
  outcome text, reasons text, result text, target text, note text, at text);
create table if not exists alias(scope text, lineage text, root text, primary key(scope, lineage));
create table if not exists grant_log(n integer primary key autoincrement, key text, amount integer,
  by text, reason text, at text);
create table if not exists lineage_log(n integer primary key autoincrement, scope text, old text, new text,
  kind text, reason text, step text, at text);
"""
LINEAGE = ('inherit', 'rename', 'split', 'merge', 'resume')


def canon(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def digest(x):
    return hashlib.sha256(canon(x).encode('utf8')).hexdigest()[:16]


def need(ok, why):
    if not ok:
        raise ValueError(why)


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


class Ledger:
    def __init__(self, path=None, db=None):
        """单独使用时给 path。与调度器共用一个连接时给 db，写入并入调度器的同一笔事务。"""
        self.db = db or sqlite3.connect(str(path), isolation_level=None)
        self.db.row_factory = sqlite3.Row
        for statement in TABLES.split(';'):
            if statement.strip():
                self.db.execute(statement)

    @contextlib.contextmanager
    def tx(self):
        if self.db.in_transaction:
            yield
            return
        self.db.execute('begin immediate')
        try:
            yield
            self.db.execute('commit')
        except BaseException:
            self.db.execute('rollback')
            raise

    # 定位 ---------------------------------------------------------------
    def resolve(self, ident):
        need(isinstance(ident, dict) and set(ident) == set(IDENT), '问题需给出 ' + '、'.join(IDENT))
        ident = {k: str(ident[k]) for k in IDENT}
        scope = canon([ident['game'], ident['side'], ident['branch']])
        seen = set()
        while True:
            row = self.db.execute('select root from alias where scope=? and lineage=?',
                                  (scope, ident['lineage'])).fetchone()
            if not row or row['root'] in seen:
                break
            seen.add(ident['lineage'])
            ident['lineage'] = row['root']
        return digest(ident), ident

    def inherit(self, game, side, branch, old, new, kind='inherit', reason='', step=None):
        """任务改号、方向重组或续接后，新沿革继承旧沿革的全部尝试记录。

        alias 只保留当前指向；每次调用另在 lineage_log 留一行，拆分、合并和改号的沿革不会被覆盖。
        kind 取 inherit、rename、split、merge、resume。合并时逐个旧沿革各调一次，决策账只沿最后一次指向的
        旧沿革继承尝试记录，其余旧沿革仍可用 lineage 查到。
        """
        need(old != new, '新旧沿革相同')
        need(kind in LINEAGE, '沿革变更类型取 ' + '、'.join(LINEAGE))
        scope = canon([str(game), str(side), str(branch)])
        with self.tx():
            self.db.execute('insert or replace into alias values(?,?,?)', (scope, str(new), str(old)))
            self.db.execute('insert into lineage_log(scope,old,new,kind,reason,step,at) values(?,?,?,?,?,?,?)',
                            (scope, str(old), str(new), kind, str(reason or ''),
                             None if step is None else str(step), now()))

    def lineage(self, game, side, branch, name=None):
        """沿革变更记录。给 name 时只返回与它相连的前身和后继，按登记顺序排列。"""
        scope = canon([str(game), str(side), str(branch)])
        rows = [dict(r) for r in self.db.execute(
            'select n,old,new,kind,reason,step,at from lineage_log where scope=? order by n', (scope,))]
        if name is None:
            return rows
        linked, grew = {str(name)}, True
        while grew:
            grew = False
            for r in rows:
                if (r['old'] in linked) != (r['new'] in linked):
                    linked.update((r['old'], r['new']))
                    grew = True
        return [r for r in rows if r['old'] in linked]

    def question(self, key):
        row = self.db.execute('select * from question where key=?', (key,)).fetchone()
        if not row:
            return None
        q = dict(row)
        for k in ('ident', 'watch', 'wake', 'result'):
            q[k] = json.loads(q[k])
        return q

    def attempts(self, key):
        out = []
        for row in self.db.execute('select * from attempt where key=? order by n', (key,)):
            a = dict(row)
            for k in ('facts', 'evidence', 'params', 'affects', 'reasons', 'result'):
                a[k] = json.loads(a[k])
            out.append(a)
        return out

    # 调用前检查 -----------------------------------------------------------
    def ask(self, ident, facts=None, evidence=(), candidate=None, affects=(), budget=None):
        """上次判断后具体变了什么？它可能改变哪项选择或验收结果？答不出就不允许再调。"""
        key, ident = self.resolve(ident)
        q = self.question(key)
        rows = self.attempts(key)
        facts = dict(facts or {})
        cand = digest(candidate) if candidate is not None else None
        out = dict(key=key, ident=ident, allow=False, grounds=None, changed={}, evidence=[],
                   candidate=cand, ignored=[], reason=None, reuse=None, reuse_current=False,
                   status=q['status'] if q else 'new')
        if not rows:
            left = (q['budget'] - q['used']) if q else (budget or BUDGET)
            out.update(grounds='first', evidence=list(evidence), remaining=left, facts=facts, fp=digest(facts))
            out['allow'] = left > 0
            out['reason'] = None if left > 0 else 'budget'
            return out
        last = rows[-1]['facts']
        out['ignored'] = sorted(k for k in facts if k not in q['watch'])
        current = dict(last)
        current.update({k: v for k, v in facts.items() if k in q['watch']})
        fp = digest(current)
        if not any(fp in seen for seen in self.prints(rows)):
            out['changed'] = {k: [last.get(k), v] for k, v in current.items() if last.get(k) != v}
        used = {e for r in rows for e in r['evidence']}
        out['evidence'] = [e for e in evidence if e not in used]
        fresh = cand is not None and cand not in {r['candidate'] for r in rows}
        out['grounds'] = ('fact' if out['changed'] else 'counterexample' if out['evidence']
                          else 'candidate' if fresh else None)
        out.update(remaining=q['budget'] - q['used'], facts=current, fp=fp)
        if q['status'] == 'decided':
            out.update(reuse=q['result'], reuse_current=q['basis'] == fp)
        if not out['grounds']:
            out['reason'] = 'no_new_basis'
        elif not list(affects):
            out['reason'] = 'no_stated_effect'
        elif out['remaining'] <= 0:
            out['reason'] = 'budget'
        else:
            out['allow'] = True
        return out

    @staticmethod
    def prints(rows):
        """每次尝试的事实指纹，与 rows 同序，每项是一个集合。

        关注键可以是后来才登记的（见 record 的 follow）。更早的尝试另按登记时的值补齐后算一个，
        否则多一个键就会让以前评估过的事实和否决过的候选显得没有见过。"""
        out, known = [], {}
        for r in reversed(rows):
            later = known.setdefault(r['key'], {})
            out.append({r['fp'], digest(dict(later, **r['facts']))})
            later.update(r['facts'])
        return out[::-1]

    def record(self, ident, outcome, facts=None, evidence=(), candidate=None, affects=(), result=None,
               reasons=(), target=None, level=None, budget=None, watch=None, wake=None, note='',
               step=None, spend=True, follow=None):
        """如实记下一次尝试。不合检查的调用也会记录，grounds 写 none。

        follow 是随结论一起生效的关注 {事实名: 此刻的值}，未知写 None。首问时没有登记的并入问题的关注键，
        此刻的值是以后比较的起点。已登记的键不变，仍以提问时的值为准。
        """
        need(outcome in OUTCOMES, '未知结果 ' + str(outcome))
        if step is not None:
            row = self.db.execute('select n,key from attempt where step=?', (str(step),)).fetchone()
            if row:
                return dict(key=row['key'], attempt=row['n'], duplicate=True)
        t = self.ask(ident, facts, evidence, candidate, affects, budget)
        key = t['key']
        q = self.question(key)
        with self.tx():
            if not q:
                names = sorted(watch if watch is not None else (facts or {}))
                self.db.execute('insert into question values(?,?,?,?,?,?,?,?,?,?)',
                                (key, canon(t['ident']), level, 'open', budget or BUDGET, 0,
                                 canon(names), 'null', 'null', None))
                stored = {k: v for k, v in (facts or {}).items() if k in names}
                t.update(facts=stored, fp=digest(stored))
            own = self.question(key)['watch']
            fresh = sorted(set(follow or ()) - set(own))
            if fresh:
                joined = dict({k: follow[k] for k in fresh}, **t['facts'])
                t.update(facts=joined, fp=digest(joined))
                self.db.execute('update question set watch=? where key=?', (canon(sorted(own + fresh)), key))
            cur = self.db.execute(
                'insert into attempt(key,step,grounds,facts,fp,evidence,candidate,params,affects,outcome,'
                'reasons,result,target,note,at) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (key, None if step is None else str(step), t['grounds'] or 'none', canon(t['facts']), t['fp'],
                 canon(list(evidence)), t['candidate'], canon(candidate), canon(list(affects)), outcome,
                 canon(list(reasons)), canon(result), target, note, now()))
            sets = ['status=?', 'used=used+?', 'wake=?']
            args = [STATUS[outcome], 1 if spend else 0, canon(wake if outcome == 'waiting' else None)]
            if outcome == 'accepted':
                sets += ['result=?', 'basis=?']
                args += [canon(result), t['fp']]
            if level:
                sets.append('level=?')
                args.append(level)
            self.db.execute('update question set ' + ','.join(sets) + ' where key=?', args + [key])
        return dict(key=key, attempt=cur.lastrowid, grounds=t['grounds'] or 'none', duplicate=False)

    def revoke(self, ident, reasons, step=None):
        """执行器拒绝了已通过的方案：撤回结论，该候选记为已否决，之后不得复用。不消耗预算。"""
        key, _ = self.resolve(ident)
        rows = self.attempts(key)
        last = next((a for a in reversed(rows) if a['outcome'] == 'accepted'), None)
        if not last or self.db.execute('select 1 from attempt where step=?', (str(step),)).fetchone():
            return None
        with self.tx():
            self.db.execute(
                'insert into attempt(key,step,grounds,facts,fp,evidence,candidate,params,affects,outcome,'
                'reasons,result,target,note,at) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (key, None if step is None else str(step), 'none', canon(rows[-1]['facts']), rows[-1]['fp'], '[]',
                 last['candidate'], canon(last['params']), '[]', 'revoked', canon(list(reasons)),
                 canon(last['result']), None, 'executor rejected', now()))
            self.db.execute("update question set status='open', result='null', basis=null where key=?", (key,))
        return key

    def refused(self, ident, fp):
        """在同一组事实下已被否决或撤回的候选。"""
        key, _ = self.resolve(ident)
        rows = self.attempts(key)
        return {a['candidate'] for a, seen in zip(rows, self.prints(rows))
                if a['outcome'] in ('rejected', 'repeat', 'revoked') and fp in seen and a['candidate']}

    def set_wake(self, ident, wake):
        key, _ = self.resolve(ident)
        with self.tx():
            self.db.execute("update question set status='waiting', wake=? where key=?", (canon(wake), key))

    def wait(self, ident, wake, reason, facts=None, level=None, budget=None, watch=None, step=None):
        """没有新依据或缺事实时挂起，写明由什么唤醒。不消耗预算。"""
        need(isinstance(wake, dict) and any(wake.get(k) for k in ('facts', 'events', 'after')),
             '挂起须写明唤醒条件 facts、events 或 after')
        return self.record(ident, 'waiting', facts=facts, wake=wake, note=reason, level=level,
                           budget=budget, watch=watch, step=step, spend=False)

    def wake(self, facts=None, events=(), clock=None):
        """按事实值、事件号和时点找出应唤醒的问题。唤醒只恢复可调度状态，再次调用仍须通过 ask。"""
        facts = facts or {}
        out = []
        for row in self.db.execute("select key from question where status='waiting'").fetchall():
            q = self.question(row['key'])
            w = q['wake'] or {}
            rows = self.attempts(q['key'])
            last = rows[-1]['facts'] if rows else {}
            why = dict(facts=[k for k in w.get('facts', []) if k in facts and facts[k] != last.get(k)],
                       events=[e for e in events for p in w.get('events', [])
                               if e == p or (p.endswith('*') and e.startswith(p[:-1]))])
            after = w.get('after')
            if after and clock and (clock['turn'], clock['sop']) >= (after['turn'], after.get('sop', 0)):
                why['after'] = after
            if any(why.values()):
                with self.tx():
                    self.db.execute("update question set status='open' where key=?", (q['key'],))
                out.append(dict(key=q['key'], ident=q['ident'], why={k: v for k, v in why.items() if v}))
        return out

    def grant(self, ident, amount, by, reason):
        """有权方追加预算。只改余额，不抹去历史。"""
        key, _ = self.resolve(ident)
        need(self.question(key), '没有这个问题')
        need(isinstance(amount, int) and amount > 0 and by and reason, '追加预算须给正整数、批准人和理由')
        with self.tx():
            self.db.execute('update question set budget=budget+? where key=?', (amount, key))
            self.db.execute('insert into grant_log(key,amount,by,reason,at) values(?,?,?,?,?)',
                            (key, amount, by, reason, now()))
        return self.question(key)

    # 查询 ---------------------------------------------------------------
    def history(self, ident=None, key=None):
        if key is None:
            key, _ = self.resolve(ident)
        q = self.question(key)
        need(q, '没有这个问题')
        q['attempts'] = self.attempts(key)
        return q

    def summary(self):
        return [dict(key=r['key'], ident=json.loads(r['ident']), level=r['level'], status=r['status'],
                     used=r['used'], budget=r['budget'])
                for r in self.db.execute('select * from question order by rowid')]


class _Combined(Ledger):
    """同一问题在全部相连沿革上的合并视图（只读）。

    alias 只指向一个旧根；合并多个各有历史的方向时，其余来源只在 lineage_log 里。这里把相连沿革的
    同一 item、point 的尝试按顺序合在一起：已用次数逐个账目相加（同一账目只计一次），预算上限取来源中的
    最大值，不叠加，所以改号、拆分、合并都不能恢复额度。
    """

    def __init__(self, ledger, ident):
        self.db = ledger.db
        key, current = ledger.resolve(ident)
        scope = [current[k] for k in ('game', 'side', 'branch')]
        names = {current['lineage']}
        for r in ledger.lineage(*scope, name=current['lineage']):
            names.update((r['old'], r['new']))
        keys = {digest(dict(current, lineage=n)) for n in names}
        self.rows = sorted((a for k in keys for a in ledger.attempts(k)), key=lambda a: a['n'])
        self.q = None
        if self.rows:
            qs = [q for q in (ledger.question(k) for k in keys) if q]
            self.q = dict(ledger.question(self.rows[-1]['key']), key=key, ident=current,
                          used=sum(q['used'] for q in qs), budget=max(q['budget'] for q in qs),
                          watch=sorted({w for q in qs for w in q['watch']}))

    def question(self, key):
        return self.q

    def attempts(self, key):
        return self.rows


class LinkedLedger(Ledger):
    """能多源继承的决策账。调度器默认使用；全部状态在库里，重启后不必再挂。

    拆分后的子沿革与原沿革共用一个账目：拒绝记录和已用次数共享，已通过的结论不跨拆分复用
    （子方向不继承 L3），须凭新依据重新判断。
    """

    def ask(self, ident, *args, **kwargs):
        out = _Combined(self, ident).ask(ident, *args, **kwargs)
        if out.get('reuse') is not None and self.split_shared(ident):
            out.update(reuse=None, reuse_current=False)
        return out

    def refused(self, ident, fp):
        return _Combined(self, ident).refused(ident, fp)

    def combined_history(self, ident):
        return _Combined(self, ident).history(ident)

    def split_shared(self, ident):
        """该问题的账目是否经拆分与另一沿革共用。"""
        _, cur = self.resolve(ident)
        rows = self.lineage(cur['game'], cur['side'], cur['branch'], name=cur['lineage'])
        return any(r['kind'] == 'split' and self.resolve(dict(cur, lineage=r['new']))[1]['lineage'] == cur['lineage']
                   for r in rows)
