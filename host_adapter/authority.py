"""Host-owned authorization for director requests. Does not change scheduler permission.

授权绑定角色代次。
  Authority(rt, quote, project=None, branch='main')
    给了 project 时，签发的授权记下当时的角色状态 bind={state_id, epoch, role, side}（roles.state.read_state）；
    使用（reserve、PlanGrants.read/reserve）时持当前 play.json 比对，state_id 或 epoch 不同即拒绝——换角色、换边
    都会使 epoch 加一，切回原角色也不会回到原 epoch，所以旧授权不能复用，不依赖迁移流程来清。
     迁移冻结期间（roles.commit.frozen）既不签发也不使用。没给 project 时（旧调用）不绑定，只认未绑定的授权；
    已绑定的授权交给未接角色状态的授权账一律拒绝。
  单次授权（persistent=False，默认）三种绑定，都只能用一次（本授权已有任何占用即拒绝）：
    已打开的 EXECUTE 批次      ins 全文指纹（原行为）
    计划发布                    当前等待计划答复的 MODEL 指令（原行为）
    草案批次（request_id+batch）请求编号 + 事项 + 批次指纹 batch_mark（事项、批次、起点快照、时钟，不含指令号），
                                准入后得到的正式指令只要批次相同就认；请求编号由 PlanDesk 核对（request_of）
  持续授权（persistent=True）只按用户主动给出的原文签发：须有截止点和非空额度，额度跨请求累计核算；
    操作不能是完整循环类（LOOP_OPS），事项不能是通配。

长期执行权：derive(record, 请求, 事项[, 批次]) 为一项正式请求签发一张
  来自它的单次授权，编号 standing/<长期授权>/<请求>，额度就是这一批的可信报价（发布为 1 次），正文另记 standing=<长期授权>。
  使用时持当前 play.json 核对那份长期授权仍有效，用户取消后已签未用的随即失效；其余核对与单次授权完全相同。

资源核销。director_use 的表结构不变（instruction 主键、grant_id、fingerprint、cost），余额仍是 caps 减去
  该授权全部 director_use.cost；另两张表只加不改：
    director_quote   占用时的可信报价分解：reserve（预留，执行前整笔占住的上限）、move（调拨）、spend（消耗）
    director_settle  按原指令号（计划发布为 publish:<hash>）与回执核销的结论，每个键只写一次
  一笔占用的三种状态
    held       已预留、结果未明（无回执、回执 unclear、retry 而无未执行的证据）：整笔 reserve 保持占用
    consumed   回执 confirmed：实用 = move + spend（报价没有分解时整笔算消耗），预留多出的部分退回余额
    released   确认未执行（回执 rejected，或宿主给出 not_executed 证据，例如执行器从未调用且授权已失效）：整笔退回
  核销时把 director_use.cost 改写为仍计入额度的金额（consumed 为实用，released 为各项 0），原预留记在 director_settle，
  所以各处按 director_use 求余额的写法（含 scoped_effects 在账本副本上的试占）都不用改。
  同一键再次核销：回执相同原样返回、累计不变；回执不同一律拒绝。released 的键不能再占用（不能借重发恢复额度），
  单次授权释放后仍算用过，须由用户重新授予。
  cost_quote(rt, name='cost') 把 quote 接到调度器登记的可信核算工具（经 Scheduler.call 调用并留痕，模型不经手）。
  ledger(grant_id=None) 给出授权与未结费用摘要（供  查询）；usable(grant_id) 给出授权此刻不能用的原因或 None。
"""
import json
import os
import sqlite3
from contextlib import closing
from copy import deepcopy

from model.core import canon, digest, need

PUBLISH = 'publish'                  # 计划发布授权的操作名；额度单位同名，一次发布占 1
STANDING = 'standing'               # 由长期执行权签发的单次授权，编号以此开头
LOOP_OPS = ('full_loop', 'local_loop', 'loop', 'run')     # 授权不能打开或续跑循环，只能限定一项正式效果
WILD = ('*', 'all', 'ALL', 'any')


def _scope(state):
    return [state['game'], state['branch'], state['side'], state['links'].get('session'),
            (state.get('startup') or {}).get('seal')]


def _amounts(values):
    need(isinstance(values, dict) and all(isinstance(k, str) and k and type(v) is int and v >= 0
                                          for k, v in values.items()), '资源须按最小单位填非负整数')
    return values


def batch_mark(ins):
    """草案批次的指纹：事项、批次、起点快照与时钟。不含指令号，准入前后的同一批次指纹相同。"""
    clock = ins.get('clock') or {}
    return digest(dict(kind=ins.get('kind'), mode=ins.get('mode'), by=ins.get('by'), item=ins.get('item'),
                       batch=ins.get('batch'), snapshot=ins.get('snapshot'),
                       clock=dict((k, clock.get(k)) for k in ('turn', 'sop', 'first'))))


def holds(run, grant_id, ins):
    """席位库 run 的授权账上，正式指令 ins 是否正由 grant_id 占用、尚未核销，且内容与占用时相同（seat 是提交时附上的，不计）。
    单次授权的执行窗口据此认定正在落子的就是用户批准的那一批。只读。"""
    path = str(run) + '.staff.sqlite'
    if not os.path.isfile(path) or not isinstance(ins, dict):
        return False
    with closing(sqlite3.connect(path)) as db:
        _settle_tables(db)
        row = db.execute('select u.grant_id,u.fingerprint,s.outcome from director_use u left join director_settle s '
                         'on s.instruction=u.instruction where u.instruction=?', (ins.get('id'),)).fetchone()
    return bool(row) and row[0] == grant_id and row[2] is None and \
        row[1] in (digest(ins), digest(dict((k, v) for k, v in ins.items() if k != 'seat')))



RECEIPTS = ('confirmed', 'rejected', 'unclear', 'retry')     # 同 scoped_effects.RECEIPT_STATUS
QUOTE_FIELDS = {'operation', 'reserve', 'move', 'spend', 'by'}


def _plus(a, b):
    out = dict(a)
    for k, v in b.items():
        out[k] = out.get(k, 0) + v
    return out


def read_quote(got):
    """可信核算工具的输出 → quote 的返回值 {operation, cost, move, spend, by}。

    工具须给 operation、by（工具名或依据），move（调拨）与 spend（消耗）按最小单位填非负整数；reserve（预留上限）可省，
    缺省为 move + spend，给了须逐项不小于它。cost 即 reserve，是执行前整笔占用的金额。格式不符一律拒绝报价。
    """
    need(isinstance(got, dict) and set(got) <= QUOTE_FIELDS and isinstance(got.get('operation'), str)
         and got['operation'] and isinstance(got.get('by'), str) and got['by'].strip(),
         '成本核算的输出须为 {operation, move, spend, reserve?, by}')
    move, spend = _amounts(dict(got.get('move') or {})), _amounts(dict(got.get('spend') or {}))
    used = _plus(move, spend)
    reserve = _amounts(dict(got['reserve'])) if 'reserve' in got else dict(used)
    need(all(v <= reserve.get(k, -1) for k, v in used.items()), '预留不能少于调拨与消耗之和')
    return dict(operation=got['operation'], cost=reserve, move=move, spend=spend, by=got['by'])


def cost_quote(rt, name='cost'):
    """Authority 的 quote：调度器登记的可信核算工具（Runtime(checks={name: 工具})）按完整批次报价。

    经 Scheduler.call 调用并记入历史，模型不经手；没有登记工具、工具出错或输出不合格时拒绝报价（不执行）。
    工具收到 {instruction}，返回见 read_quote。"""
    need(isinstance(name, str) and name, '缺少成本核算工具名')

    def quote(ins):
        tool = rt.sch.tool(name)
        need(tool is not None, '没有登记可信成本核算工具 {}，不能报价'.format(name))
        return read_quote(rt.sch.call(tool, dict(instruction=deepcopy(ins))))
    quote.tool = name
    return quote


def _split(quoted, cost):
    """占用时记下的报价分解。没有分解（旧式报价只给 cost）时整笔按消耗计。"""
    if 'move' not in quoted and 'spend' not in quoted:
        return dict(reserve=dict(cost), move={}, spend=dict(cost), by=quoted.get('by'))
    move, spend = _amounts(dict(quoted.get('move') or {})), _amounts(dict(quoted.get('spend') or {}))
    need(all(v <= cost.get(k, -1) for k, v in _plus(move, spend).items()), '报价的调拨与消耗超出预留')
    return dict(reserve=dict(cost), move=move, spend=spend, by=quoted.get('by'))


def _settle_tables(db):
    db.execute('create table if not exists director_quote(instruction text primary key, quote text)')
    db.execute('create table if not exists director_settle(instruction text primary key, grant_id text, outcome text, '
               'reserved text, moved text, spent text, released text, receipt text, evidence text)')


def _quoted(db, key, reserved):
    row = db.execute('select quote from director_quote where instruction=?', (key,)).fetchone()
    return json.loads(row[0]) if row else dict(reserve=dict(reserved), move={}, spend=dict(reserved), by=None)


def _entries(db, where='', args=()):
    rows = db.execute('select u.instruction,u.grant_id,u.cost,s.outcome,s.reserved,s.moved,s.spent,s.released,q.quote '
                      'from director_use u left join director_settle s on s.instruction=u.instruction '
                      'left join director_quote q on q.instruction=u.instruction ' + where + ' order by u.rowid',
                      args).fetchall()
    out = []
    for key, gid, cost, outcome, reserved, moved, spent, released, quote in rows:
        cost = json.loads(cost)
        plan = json.loads(quote) if quote else dict(move={}, spend=dict(cost))
        if outcome is None:                    # 已预留、未核销：整笔占住
            out.append(dict(key=key, grant_id=gid, status='held', reserved=cost, counted=cost, moved={}, spent={},
                            released={}, quoted=dict(move=plan['move'], spend=plan['spend'])))
        else:
            out.append(dict(key=key, grant_id=gid, status=outcome, reserved=json.loads(reserved), counted=cost,
                            moved=json.loads(moved), spent=json.loads(spent), released=json.loads(released),
                            quoted=dict(move=plan['move'], spend=plan['spend'])))
    return out


class Authority:
    """Only the trusted host may issue/revoke. The quote callback prices the exact approved batch."""
    def __init__(self, rt, quote, project=None, branch='main'):
        self.rt, self.quote = rt, quote
        self.project, self.branch = project, branch
        self.path = str(rt.db) + '.staff.sqlite'
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('create table if not exists director_grant(id text primary key, body text, revoked text)')
            db.execute('create table if not exists director_use(instruction text primary key, grant_id text, '
                       'fingerprint text, cost text)')
            _settle_tables(db)

    # 角色代次 ---------------------------------------------------------------
    def _frozen(self):
        from roles import commit
        need(not commit.frozen(self.project, self.branch), '角色迁移冻结中，不能签发或使用授权')

    def _bind(self):
        """签发时的角色状态。没接 project 时为 None（旧调用）。"""
        if self.project is None:
            return None
        from roles.state import read_state
        self._frozen()
        play = read_state(self.project)
        return dict(state_id=play['state_id'], epoch=play['epoch'], role=play.get('role'), side=play.get('side'))

    def check_bind(self, g):
        """授权的角色代次须与当前 play.json 相同，且不在迁移冻结中。不符抛 ValueError。"""
        bind = g.get('bind')
        if self.project is None:
            need(bind is None, '授权绑定了角色代次，本授权账没有接角色状态，无法核对')
            return
        need(bind is not None, '授权没有绑定角色代次，不能在接了角色状态的授权账上使用')
        from roles.state import read_state
        self._frozen()
        play = read_state(self.project)
        need(play['state_id'] == bind['state_id'] and play['epoch'] == bind['epoch'],
             '授权属于此前的角色代次（换过角色或换过边），已失效：签发时 {}，现为 {}'.format(bind['epoch'], play['epoch']))
        if g.get('standing'):
            from roles.authorization import standing
            now = standing(play)
            need(now and now['id'] == g['standing'], '签发它的长期执行权 {} 已由用户取消'.format(g['standing']))

    def request_of(self, grant_id):
        """单次授权绑定的请求编号；没有绑定或找不到授权时为 None。"""
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('select body from director_grant where id=?', (grant_id,)).fetchone()
        return json.loads(row[0]).get('request') if row else None

    def issue(self, grant_id, original, items, operation, caps, until=None, persistent=False,
              request_id=None, batch=None, standing=None):
        self.rt.sch.load()
        s = self.rt.sch.s
        ins = s.get('open') or {}
        need(type(persistent) is bool and isinstance(grant_id, str) and grant_id.strip()
             and isinstance(original, str) and original.strip(), '缺少授权编号或原文')
        need(isinstance(items, list) and items and all(isinstance(i, str) and i for i in items)
             and isinstance(operation, str) and operation, '缺少限定事项或操作')
        need(operation not in LOOP_OPS, '授权只限定一项正式效果，不能打开完整循环')
        need(request_id is None or isinstance(request_id, str) and request_id.strip(), '请求编号须为非空字符串')
        need((standing is not None) == grant_id.startswith(STANDING + '/'), '这类编号只由长期执行权签发')
        mark = None
        if persistent:
            need(request_id is None and batch is None, '持续授权不绑定单个请求或批次')
            need(not set(items) & set(WILD), '持续授权须逐项列明事项，不能用通配')
            need(isinstance(caps, dict) and caps, '持续授权须给出资源上限')
            need(isinstance(until, dict) and set(until) == {'turn', 'sop'}
                 and all(type(v) is int for v in until.values()) and 0 <= until['sop'] < len(s['sop']),
                 '持续授权须明确截止回合和节点')
        elif batch is not None:
            # 单次授权绑定草案：请求编号 + 事项 + 批次指纹。草案还没有指令号，准入后同一批次的正式指令才认
            need(request_id and operation != PUBLISH and len(items) == 1, '草案单次授权须给出请求编号和唯一事项')
            mark = batch_mark(dict(kind='EXECUTE', mode='batch', by='executor', item=items[0], batch=batch,
                                   snapshot=s['snapshot'], clock=s['clock']))
            until = {k: s['clock'][k] for k in ('turn', 'sop')}
        elif operation == PUBLISH:
            # 单次发布授权绑定当前等待计划答复的正式 MODEL 指令；items 须含它问的计划（联合 L3 另列其余方向）
            need(ins.get('kind') == 'MODEL' and ins.get('focus') in items, '单次发布授权须绑定当前计划指令')
            until = {k: s['clock'][k] for k in ('turn', 'sop')}
        else:
            need(ins.get('kind') == 'EXECUTE' and ins.get('mode') == 'batch' and items == [ins['item']],
                 '单次授权须绑定当前完整批次')
            until = {k: s['clock'][k] for k in ('turn', 'sop')}
        start = [s['clock']['turn'], s['clock']['sop']]
        end = [until['turn'], until['sop']]
        need(start <= end, '授权已经到期')
        body = dict(original=original, scope=_scope(s), items=items, operation=operation,
                    caps=_amounts(caps), start=start, end=end, persistent=persistent,
                    fingerprint=None if persistent or mark else digest(ins), revoke='Authority.revoke')
        bind = self._bind()
        if bind is not None:                   # 未接角色状态时沿用旧格式，不加字段
            body['bind'] = bind
        if standing is not None:
            need(not persistent and bind is not None, '长期执行权只签发绑定角色代次的单次授权')
            body['standing'] = standing
            self.check_bind(body)
        if mark is not None:
            body['mark'] = mark
        if request_id is not None:
            body['request'] = request_id
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute('select body from director_grant where id=?', (grant_id,)).fetchone()
            if row:
                need(row[0] == canon(body), '授权编号已被占用')
            else:
                db.execute('insert into director_grant values(?,?,null)', (grant_id, canon(body)))
        return grant_id

    def derived(self, record, request_id):
        """长期执行权为某个请求签发的授权编号，及它是否已经签发过。"""
        gid = '/'.join((STANDING, record['id'], request_id))
        with closing(sqlite3.connect(self.path)) as db:
            return gid, bool(db.execute('select 1 from director_grant where id=?', (gid,)).fetchone())

    def derive(self, record, request_id, items, publish=False, batch=None):
        """按有效的长期执行权（roles.authorization.standing 的记录）为一项请求签发单次授权，返回编号。同一请求只签一次。

        publish=True 为计划发布；batch 为草案批次；两者都不给时绑定已打开的 EXECUTE（request_id 用它的指令号）。"""
        gid, done = self.derived(record, request_id)
        if done:
            return gid
        if publish:
            return self.issue(gid, record['reason'], items, PUBLISH, {PUBLISH: 1}, request_id=request_id,
                              standing=record['id'])
        self.rt.sch.load()
        s = self.rt.sch.s
        ins = dict(kind='EXECUTE', mode='batch', by='executor', item=items[0], batch=deepcopy(batch), snapshot=s['snapshot'],
                   clock=dict(s['clock']), id='draft') if batch is not None else deepcopy(s['open'])
        need(ins, '没有要执行的批次')
        quoted = self.quote(ins)
        return self.issue(gid, record['reason'], items, quoted['operation'], quoted['cost'],
                          request_id=None if batch is None else request_id, batch=batch, standing=record['id'])

    def revoke(self, grant_id, reason):
        need(isinstance(reason, str) and reason.strip(), '缺少撤销理由')
        with closing(sqlite3.connect(self.path)) as db, db:
            result = db.execute('update director_grant set revoked=coalesce(revoked,?) where id=?',
                                (reason, grant_id))
            need(result.rowcount == 1, '找不到授权')

    def reserve(self, grant_id, ins):
        """Debit the maximum quoted cost before effect. Never refund on an ambiguous receipt."""
        quoted = self.quote(deepcopy(ins))
        cost = _amounts(quoted['cost'])
        split = _split(quoted, cost)
        self.rt.sch.load()
        s = self.rt.sch.s
        need(s['open'] == ins and s['permission'] == 'execute' and ins['snapshot'] == s['snapshot']
             and ins['clock'] == s['clock'], '授权读点已改变')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('begin immediate')
            row = db.execute('select body,revoked from director_grant where id=?', (grant_id,)).fetchone()
            need(row and row[1] is None, '授权不存在或已撤销')
            g = json.loads(row[0])
            self.check_bind(g)
            need(g['scope'] == _scope(s) and g['start'] <= [s['clock']['turn'], s['clock']['sop']] <= g['end'],
                 '授权已过期或席位不符')
            need(ins['item'] in g['items'] and quoted['operation'] == g['operation'], '超出授权事项')
            need(g['persistent'] or (g['mark'] == batch_mark(ins) if g.get('mark') else g['fingerprint'] == digest(ins)),
                 '不能复用单次授权')
            need(not db.execute('select 1 from director_use where instruction=?', (ins['id'],)).fetchone(),
                 '本条执行已占用授权，须先核对原回执')
            need(g['persistent'] or not db.execute('select 1 from director_use where grant_id=?', (grant_id,)).fetchone(),
                 '不能复用单次授权')
            left = dict(g['caps'])
            for entry, in db.execute('select cost from director_use where grant_id=?', (grant_id,)):
                for k, amount in json.loads(entry).items():
                    left[k] -= amount
            need(all(k in left and v <= left[k] for k, v in cost.items()), '资源用量超出授权')
            db.execute('insert into director_use values(?,?,?,?)',
                       (ins['id'], grant_id, digest(ins), canon(cost)))
            db.execute('insert or replace into director_quote values(?,?)', (ins['id'], canon(split)))


    def settle(self, key, receipt, evidence=None):
        """按原指令号（或 publish:<hash>）与回执核销一笔占用，返回 entry(key)。

        receipt   正式账上的回执原文（须有 status，取 confirmed、rejected、unclear、retry），没有回执时为 None
        evidence  宿主给出的证据（dict，可省）。not_executed=True 并写明 why 时按“确认未执行”整笔释放，
                  用于执行器从未调用、此后也不会再按这笔占用执行的情形；retry 回执只有带这项证据才释放。
        unclear、无回执也无证据、retry 而无证据：保持占用，不写库。只能由受信任的宿主调用，模型不经手。
        """
        need(isinstance(key, str) and key, '缺少占用键')
        need(receipt is None or isinstance(receipt, dict) and receipt.get('status') in RECEIPTS, '回执格式有误')
        need(evidence is None or isinstance(evidence, dict), '证据须为对象')
        evidence = deepcopy(evidence or {})
        proven = evidence.get('not_executed') is True and isinstance(evidence.get('why'), str) and evidence['why'].strip()
        status = (receipt or {}).get('status')
        if status == 'confirmed':
            need(not proven, '回执已确认执行，不能按未执行释放')
            outcome = 'consumed'
        elif status == 'rejected' or proven and status in (None, 'retry'):
            outcome = 'released'
        else:
            return self.entry(key)             # 结果不明：保持整笔占用
        mark = digest(dict(outcome=outcome, receipt=receipt) if receipt is not None else dict(outcome=outcome,
                                                                                            evidence=evidence))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('begin immediate')
            row = db.execute('select grant_id,cost from director_use where instruction=?', (key,)).fetchone()
            need(row, '这个键没有占用，无从核销')
            done = db.execute('select outcome,receipt from director_settle where instruction=?', (key,)).fetchone()
            if done:                           # 同一回执再来（或已释放的再证一次未执行）：累计不变
                need(done[0] == outcome and (outcome == 'released' or done[1] == mark),
                     '这笔占用已按另一回执核销为 {}，不改'.format(done[0]))
            else:
                reserved = json.loads(row[1])
                split = _quoted(db, key, reserved)
                if outcome == 'consumed':
                    used = _plus(split['move'], split['spend'])
                    used = dict((k, used.get(k, 0)) for k in reserved)
                else:
                    used = dict.fromkeys(reserved, 0)
                    split = dict(split, move={}, spend={})
                released = dict((k, reserved[k] - used[k]) for k in reserved)
                db.execute('insert into director_settle values(?,?,?,?,?,?,?,?,?)',
                           (key, row[0], outcome, canon(reserved), canon(split['move']), canon(split['spend']),
                            canon(released), mark, canon(dict(receipt=receipt, evidence=evidence))))
                if used != reserved:
                    db.execute('update director_use set cost=? where instruction=?', (canon(used), key))
        return self.entry(key)

    def entry(self, key):
        """一笔占用的现状：{key, grant_id, status: held/consumed/released, reserved, moved, spent, released, counted}。
        counted 是仍计入额度的金额。没有占用时为 None。"""
        with closing(sqlite3.connect(self.path)) as db:
            _settle_tables(db)
            rows = _entries(db, 'where u.instruction=?', (key,))
        return rows[0] if rows else None

    def ledger(self, grant_id=None):
        """授权与未结费用摘要（ 可查）。grants[编号] = {caps, held, moved, spent, released, left, revoked, persistent,
        items, operation, end}；uses 是逐笔 entry。held 即结果未明、仍整笔占住的预留。"""
        with closing(sqlite3.connect(self.path)) as db:
            _settle_tables(db)
            where, args = ('where id=?', (grant_id,)) if grant_id is not None else ('', ())
            grants = db.execute('select id,body,revoked from director_grant ' + where + ' order by id', args).fetchall()
            uses = _entries(db, 'where u.grant_id=?' if grant_id is not None else '', args)
        out = {}
        for gid, body, revoked in grants:
            g = json.loads(body)
            mine = [u for u in uses if u['grant_id'] == gid]
            total = dict((k, 0) for k in g['caps'])
            sums = dict(held=dict(total), moved=dict(total), spent=dict(total), released=dict(total))
            for u in mine:
                for name, field in (('held', 'counted'), ('moved', 'moved'), ('spent', 'spent'), ('released', 'released')):
                    if name == 'held' and u['status'] != 'held':
                        continue
                    for k, v in u[field].items():
                        sums[name][k] = sums[name].get(k, 0) + v
            left = dict(g['caps'])
            for u in mine:
                for k, v in u['counted'].items():
                    left[k] = left.get(k, 0) - v
            out[gid] = dict(sums, caps=dict(g['caps']), left=left, revoked=revoked, persistent=g['persistent'],
                            items=list(g['items']), operation=g['operation'], end=list(g['end']),
                            open=[u['key'] for u in mine if u['status'] == 'held'])
        return dict(grants=out, uses=uses)

    def usable(self, grant_id):
        """授权此刻能否再用（续办尚未调用执行器的原指令前核对）：不能用时返回原因，能用时返回 None。只读。"""
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('select body,revoked from director_grant where id=?', (grant_id,)).fetchone()
        if not row:
            return '授权不存在'
        if row[1] is not None:
            return '授权已撤销：' + row[1]
        g = json.loads(row[0])
        try:
            self.check_bind(g)
        except ValueError as e:
            return str(e)
        self.rt.sch.load()
        s = self.rt.sch.s
        if g['scope'] != _scope(s):
            return '授权属于另一席位或另一盘对局'
        if not g['start'] <= [s['clock']['turn'], s['clock']['sop']] <= g['end']:
            return '授权已过期'
        return None

    def plans(self):
        """计划发布的授权占用入口，即 loop/scoped_effects 的 grants 适配器。与本账同一张表。"""
        return PlanGrants(self)


def publish_key(proposal_ref):
    """计划发布在 director_use 里的占用键。与 scoped_effects.publish_ref 写法相同，不会与正式指令号相撞。"""
    need(isinstance(proposal_ref, str) and proposal_ref.startswith('proposal:') and len(proposal_ref) > 9,
         '不是宿主签发的提案编号')
    return 'publish:' + proposal_ref.split(':', 1)[1]


class PlanGrants:
    """计划发布的授权读取与占用，供 scoped_effects.review_plan、publish_plan、recover_plan 使用。

    read(grant_id)          → GRANT {id, side, operation, items, start, end, revoked, left}。不属于这盘对局（局、分支、
                              会话、封存）时拒绝；席位不符照实给出 side，由 L-E 报 wrong_side
    reserve(effect, record) 在授权账的写事务里核对并占用 record.cost。同一提案再次占用不重复扣，不允许时抛 ValueError
                            且不留下占用。占用后不退还：结果不明时保持占用，由 按回执核销
    reserved(effect)        → 本提案已占用的费用，没有占用时为 None（recover_plan 复核时加回余额）
    单次发布授权（Authority.issue 不带 persistent）绑定签发时的 MODEL 指令，只能用一次。
    """

    def __init__(self, authority):
        self.authority, self.rt = authority, authority.rt

    def _row(self, db, grant_id):
        row = db.execute('select body,revoked from director_grant where id=?', (grant_id,)).fetchone()
        need(row, '授权不存在')
        return json.loads(row[0]), row[1]

    @staticmethod
    def _left(db, grant_id, caps):
        left = dict(caps)
        for entry, in db.execute('select cost from director_use where grant_id=?', (grant_id,)):
            for k, amount in json.loads(entry).items():
                left[k] = left.get(k, 0) - amount
        return left

    def read(self, grant_id):
        need(isinstance(grant_id, str) and grant_id, '缺少授权编号')
        self.rt.sch.load()
        here = _scope(self.rt.sch.s)
        with closing(sqlite3.connect(self.authority.path)) as db:
            g, revoked = self._row(db, grant_id)
            left = self._left(db, grant_id, g['caps'])
        need(g['scope'][:2] + g['scope'][3:] == here[:2] + here[3:], '授权不属于这盘对局')
        self.authority.check_bind(g)           # 换过角色或换边、迁移冻结中：不再给出可用的授权现状
        return dict(id=grant_id, side=g['scope'][2], operation=g['operation'], items=list(g['items']),
                    start=list(g['start']), end=list(g['end']), revoked=revoked, left=left)

    def reserved(self, effect):
        key = publish_key(effect['proposal_ref'])
        with closing(sqlite3.connect(self.authority.path)) as db:
            row = db.execute('select grant_id,cost from director_use where instruction=?', (key,)).fetchone()
        return json.loads(row[1]) if row and row[0] == effect['grant_id'] else None

    def reserve(self, effect, record):
        need(isinstance(effect, dict) and isinstance(record, dict) and effect.get('kind') == record.get('kind') == PUBLISH
             and effect.get('proposal_ref') == record.get('proposal_ref')
             and effect.get('grant_id') == (record.get('grant') or {}).get('id'), '不是这份计划发布的提案')
        key, grant_id = publish_key(effect['proposal_ref']), effect['grant_id']
        cost, changes = _amounts(record['cost']), record['changes']
        ins = record['content']['instruction']
        self.rt.sch.load()
        s = self.rt.sch.s
        need(ins.get('kind') == 'MODEL' and s['open'] == ins and s['clock'] == ins['clock'], '授权读点已改变')
        mark = digest(record['content'])
        with closing(sqlite3.connect(self.authority.path)) as db, db:
            db.execute('begin immediate')
            g, revoked = self._row(db, grant_id)
            need(revoked is None, '授权已撤销')
            self.authority.check_bind(g)
            need(g['operation'] == PUBLISH, '授权不是计划发布')
            need(g['scope'] == _scope(s) and g['start'] <= [s['clock']['turn'], s['clock']['sop']] <= g['end'],
                 '授权已过期或席位不符')
            need(isinstance(changes, list) and changes and all(k in g['items'] for k in changes), '超出授权事项')
            need(g['persistent'] or g['fingerprint'] == digest(ins), '不能复用单次授权')
            used = db.execute('select grant_id,fingerprint from director_use where instruction=?', (key,)).fetchone()
            if used:                                   # 同一提案再次占用：原样认可，不重复扣
                need(tuple(used) == (grant_id, mark), '本提案已按其他授权或内容占用')
                _settle_tables(db)
                gone = db.execute('select outcome from director_settle where instruction=?', (key,)).fetchone()
                need(not gone or gone[0] != 'released', '本提案的占用已按证据释放，不能借原占用再发布')
                return
            need(g['persistent'] or not db.execute('select 1 from director_use where grant_id=?', (grant_id,)).fetchone(),
                 '不能复用单次授权')
            left = self._left(db, grant_id, g['caps'])
            need(all(k in left and v <= left[k] for k, v in cost.items()), '资源用量超出授权')
            db.execute('insert into director_use values(?,?,?,?)', (key, grant_id, mark, canon(cost)))
