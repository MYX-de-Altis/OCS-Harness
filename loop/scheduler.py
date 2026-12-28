"""OCS 主循环调度器。Python 3.6+。

调度器只回答三件事：现在轮到谁做什么、已有计划是否还能兑现、要改计划时谁有权决定。
它不调用模型、不读写存档、不掷骰。每次给出一条指令，等外部把结果报回来再给下一条。
时序用调度器自己的 OCS 时钟，不依赖某个模组的回合轨。
"""
import contextlib
import csv
import hashlib
import json
import sqlite3
import sys
import math
import subprocess
from pathlib import Path

if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parents[1]))
import harness_imports  # noqa: E402,F401  裸名按固定归属表查找
from ledger import Ledger, LinkedLedger, canon, digest, need
import reuse
import reorg
import initiative

HERE = Path(__file__).resolve().parent


def startup_required():
    """每个对局都必须先完成启动阶段（startup/）。只有各模块自己的测试用环境变量关掉这道闸门。"""
    import os
    return os.environ.get('OCS_TEST_NO_STARTUP') != '1'


def startup_ref(ref):
    """核对启动档案，返回登记用的引用。没有完成启动阶段时抛错。"""
    import sys
    if str(HERE.parent) not in sys.path:
        sys.path.append(str(HERE.parent))
    from startup import package
    try:
        project = ref.get('project') if isinstance(ref, dict) else ref
        need(project, '没有启动档案：每个项目都要先完成启动阶段（startup/cli.py）')
        p = package.Package.open(project, ref.get('seal') if isinstance(ref, dict) else None)
    except package.StartupError as e:
        raise ValueError(str(e))
    out = p.ref()
    s = p.summary()
    out.update(game=s['game'], scenario=s['scenario'], module=s['module'], sides=s['sides'], binding=p.binding(),
               pack_dir=p.pack()['pack_dir'],
               first_player=p.start().get('first_player'), start_turn=p.start().get('turn'))
    return out
STANDARD = HERE.parent / 'memory-design' / 'sop.csv'
RANK = ['L4', 'ORG', 'L3', 'L2', 'L1', 'L0']
PROFILE = dict(L4='grand_strategy', ORG='organization', L3='direction', L2='turn_plan', L1='tactical',
               L0='execute', choice='resume')
AUTHORS = dict(L4='player', ORG='player', L3='model', L2='model', L1='model', L0='model')
ESCALATION = ('event', 'evidence', 'threatens', 'gap', 'tried', 'waiting_cost', 'needs')
OPEN_ITEM = ('ready', 'active', 'blocked')
RULINGS = ('approve', 'reject', 'amend', 'defer')
RECEIPT = {'status', 'start', 'snapshot', 'events', 'pending', 'first', 'facts', 'more', 'defects', 'why',
           'clock', 'batch_sha', 'source', 'invalidate', 'native_sop', 'revalidate', 'spent', 'random'}
ALLOW = dict(
    VALIDATE={'status', 'reason', 'snapshot', 'pending', 'first', 'facts', 'directions', 'invalidate', 'events'},
    SURVEY={'status', 'items', 'pending', 'first', 'facts', 'directions', 'invalidate', 'events'},
    TOOL={'status', 'defects', 'facts', 'events', 'pending', 'invalidate'},
    CLOSE={'status', 'resolve', 'items', 'facts', 'events', 'invalidate', 'pending'},
    SETTLE={'final', 'continue', 'facts', 'events'},
    MODEL={'candidate', 'proposal', 'batch', 'done', 'escalate', 'wait', 'rulings', 'watch', 'input', 'cache_review',
           'delegation'},
    EXECUTE=RECEIPT, ADVANCE=RECEIPT, RECOVER=RECEIPT,
    WAIT={'publish', 'proceed', 'decision', 'text', 'wake', 'returned', 'snapshot', 'clock', 'pending', 'first',
          'facts', 'events', 'grant', 'batch', 'watch', 'approve', 'defects', 'invalidate', 'items', 'directions',
          'token', 'handback', 'lineage', 'recheck'},
    STOP={'continue', 'stop', 'token'})
ITEM_GUARDED = ('cleared', 'batch', 'question', 'rejected', 'delegation', 'track', 'spent', 'failed', 'seen_stops',
                'recalled', 'supervision', 'sup_wake', 'contingency', 'suspended', 'spent_unknown', 'spent_seen')
SUPERVISION = ('continue', 'wait', 'takeover', 'escalate', 'blocked')
# 这些停止原因只是在等玩家授权继续，不是故障
WAITING_STOPS = ('到达授权终点', '本游戏回合结束', '终局')


def load_sop(path=None):
    """读时序表。列为 sop、segment、turn_owner、segment_actor，其余列原样保留。"""
    with open(str(path or STANDARD), encoding='utf-8-sig', newline='') as f:
        rows = list(csv.DictReader(f))
    need(rows and [int(r['sop']) for r in rows] == list(range(len(rows))), '时序表须从 0 连续编号')
    for r in rows:
        need(r['turn_owner'] in ('none', 'first', 'second') and
             r['segment_actor'] in ('per_rule', 'first', 'second'), '时序表的归属取值有误')
    return rows


def level_of(key):
    return key.split(':')[0]


class Refused(ValueError):
    """单批准入未通过。code 是稳定的错误码，status 取 held、rejected、stale。"""

    def __init__(self, code, detail='', status='held'):
        super().__init__(code + ('：' + detail if detail else ''))
        self.code, self.detail, self.status = code, detail, status


class Scheduler:
    def __init__(self, path, tools=None):
        """tools 是本进程登记的核算工具，如 {'check:L3': 函数, 'receipt': 函数}。配置里的 tools 是外部命令。"""
        self.path = str(path)
        self.tools = dict(tools or {})
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.execute('create table if not exists state(id integer primary key, seq integer, body text)')
        self.db.execute('create table if not exists journal(n integer primary key autoincrement,'
                        'seq integer, kind text, body text)')
        self.ledger = LinkedLedger(db=self.db)
        self.load()

    def load(self):
        row = self.db.execute('select seq,body from state where id=1').fetchone()
        self.seq, self.s = (row[0], json.loads(row[1])) if row else (0, None)

    @contextlib.contextmanager
    def tx(self):
        """决策账和调度状态同在一笔事务里。任何一步失败都整体回滚，内存状态从库里重读。"""
        self.db.execute('begin immediate')
        try:
            row = self.db.execute('select seq from state where id=1').fetchone()
            need((row[0] if row else 0) == self.seq, '对局已被另一进程更新，请重新打开')
            yield
            self.db.execute('commit')
        except BaseException:
            self.db.execute('rollback')
            self.load()
            raise

    # 建立与保存 -----------------------------------------------------------
    def init(self, cfg):
        need(self.s is None, '该文件已有对局，换一个文件名')
        need(cfg.get('game') and cfg.get('side') and len(cfg.get('sides', [])) == 2 and
             cfg['side'] in cfg['sides'], '需给出 game、side 和双方名称 sides')
        need(cfg.get('permission', 'plan_only') in ('execute', 'plan_only'), 'permission 取 execute 或 plan_only')
        startup = None
        if startup_required() or cfg.get('startup'):
            need(cfg.get('startup'), '没有启动档案：每个项目都要先完成启动阶段（startup/cli.py），再在配置里用 startup 指向项目目录')
            startup = startup_ref(cfg['startup'])
            cfg = dict(cfg)
            cfg.setdefault('module', startup['module'])
            cfg.setdefault('scenario', startup['scenario'].get('id') or startup['scenario'].get('title'))
        sop = load_sop(cfg.get('sop'))
        clock = dict(turn=1, sop=0, first=None)
        clock.update(cfg.get('clock', {}))
        need(0 <= clock['sop'] < len(sop) and clock['first'] in (None,) + tuple(cfg['sides']), '起始时点有误')
        first_rule = initiative.from_config(startup, cfg, clock)
        authors = dict(AUTHORS)
        authors.update(cfg.get('authors', {}))
        with self.tx():
            self.s = dict(
                game=cfg['game'], side=cfg['side'], sides=list(cfg['sides']), branch=cfg.get('branch', 'main'),
                module=cfg.get('module'), scenario=cfg.get('scenario'), startup=startup,
                semantic_cache=reuse.options(cfg),
                permission=cfg.get('permission', 'plan_only'), delegated=cfg.get('delegated', ['*']),
                defaults=cfg.get('defaults', {}), authors=authors, budget=cfg.get('budget', {}),
                trust=list(cfg.get('trust', [])), tools=dict(cfg.get('tools', {})), auth=dict(cfg.get('auth', {})),
                stop=cfg.get('stop'), links=dict(cfg.get('links', {})),
                l3_round=bool(cfg.get('l3_round')), sop=sop, clock=clock, snapshot=cfg.get('snapshot'),
                validated=False, pending=cfg.get('pending'), answer=None, frozen=None, stopped=None, confirm=None,
                directions=list(cfg.get('directions', [])), plans={}, items={}, facts=dict(cfg.get('facts', {})),
                escalations={}, seen_events=[], retries={},
                surveyed=[], yielded=[], closed=[], settled=[], asked=[], open=None)
            self.s['initiative'] = first_rule
            self.save('init', cfg)
        return self.status()

    def save(self, kind, body):
        """只在事务内调用。"""
        self.seq += 1
        self.db.execute('insert or replace into state values(1,?,?)', (self.seq, canon(self.s)))
        self.db.execute('insert into journal(seq,kind,body) values(?,?,?)', (self.seq, kind, canon(body)))

    def status(self):
        s = self.s
        need(s, '尚未建立对局')
        return dict(game=s['game'], side=s['side'], seq=self.seq, clock=s['clock'], node=self.row()['segment'],
                    turn_weather=s.get('turn_weather', {}).get(str(s['clock']['turn'])),
                    startup=s.get('startup') and s['startup']['id'],
                    snapshot=s['snapshot'], pending=s['pending'], frozen=bool(s['frozen']), stopped=s['stopped'],
                    confirm=s['confirm'] and s['confirm']['kind'],
                    control=s.get('control') and dict(holder=s['control']['holder'], by=s['control']['by'],
                                                      since=s['control']['since'], after=s['control'].get('after')),
                    escalations={k: e['status'] for k, e in s['escalations'].items()},
                    plans={k: dict(status=p['status'], version=p['version']) for k, p in s['plans'].items()},
                    items={k: i['status'] for k, i in s['items'].items()},
                    open=s['open'] and dict(id=s['open']['id'], kind=s['open']['kind']))

    def journal(self, last=20):
        rows = self.db.execute('select seq,kind,body from journal order by n desc limit ?', (last,)).fetchall()
        return [dict(seq=r[0], kind=r[1], body=json.loads(r[2])) for r in reversed(rows)]

    # 时序 ---------------------------------------------------------------
    def row(self):
        return self.s['sop'][self.s['clock']['sop']]

    def actor(self):
        """本环节的行动方。未定先手或按规则双方参与的节点返回 None。"""
        role, first = self.row()['segment_actor'], self.s['clock']['first']
        if role == 'per_rule' or first is None:
            return None
        other = next(x for x in self.s['sides'] if x != first)
        return first if role == 'first' else other

    def node(self):
        return [self.s['clock']['turn'], self.s['clock']['sop']]

    def point(self):
        return 'T{}/{}'.format(*self.node())

    # 需要哪些计划 -----------------------------------------------------------
    def plan(self, key):
        return self.s['plans'].setdefault(key, dict(status='missing', version=0, evidence=[], watch=[]))

    def required(self):
        keys = ['L4', 'ORG'] + ['L3:' + d for d in self.s['directions']]
        if self.s['clock']['first'] is not None:
            keys.append('L2:{}'.format(self.s['clock']['turn']))
        return keys

    def parents(self, key):
        lvl = level_of(key)
        if lvl == 'ORG':
            return ['L4']
        if lvl == 'L3':
            return ['L4', 'ORG']
        if lvl == 'L2':
            return ['L3:' + d for d in self.s['directions']]
        if lvl == 'L1':
            return ['L2:{}'.format(self.s['clock']['turn'])]
        return []

    # 调用前检查 -----------------------------------------------------------
    def gate(self, level, target, item, lineage, point, obj, extra=None):
        s = self.s
        watch = obj.get('watch') or []
        conditions = dict(watch) if isinstance(watch, dict) else {k: k for k in watch}
        facts = {k: s['facts'][k] for k in conditions if k in s['facts']}
        facts.update(extra or {})
        ident = dict(game=s['game'], side=s['side'], branch=s['branch'], lineage=lineage, item=item, point=point)
        evidence = list(obj.get('evidence', []))
        affects = sorted(set(conditions.values()) | set(extra or {})) + (['acceptance'] if evidence else [])
        budget = s['budget'].get(level, s['budget'].get('default'))
        t = self.ledger.ask(ident, facts, evidence, obj.get('candidate'), affects or ['first'], budget)
        q = dict(ident=ident, facts=facts, evidence=evidence, affects=affects or ['first'], level=level,
                 target=target, budget=budget, watch=sorted(facts))
        return t, q

    def model(self, level, target, t, q, why):
        """发给模型的指令。上报给本层的请求和上级对本对象的答复都原文附上。"""
        esc = self.s['escalations'].values()
        round_ = level == 'L3' and self.s.get('l3_round')
        ins = dict(kind='MODEL', level=level, profile=PROFILE.get(level, 'execute'), focus=target,
                   question=q, grounds=t['grounds'], changed=t['changed'], new_evidence=t['evidence'],
                   remaining=t['remaining'], reason=why,
                   escalations=[dict(id=e['id'], source=e['source'], level=e['level'], request=e['request'],
                                     candidate=e['candidate']) for e in esc if e['status'] == 'open' and
                                (e['to'] == target or round_ and level_of(e['to']) == 'L3')],
                   rulings=[dict(id=e['id'], request=e['request'], answer=e['answer']) for e in esc
                            if e['status'] == 'answered' and not e['delivered'] and e['source'] == target])
        sup = self.s['items'].get(target, {}).get('supervision')
        parents = self.parents(target) if target in self.s['plans'] else ['L2:{}'.format(self.s['clock']['turn'])]
        ins['plan_refs'] = ['plan:{}@{}'.format(k,self.s['plans'][k]['version']) for k in parents
                            if self.s['plans'].get(k,{}).get('version')]
        if sup:
            ins['supervision'] = sup
        return ins

    def hold(self, q, t, parents):
        """没有新依据：挂起并写明唤醒条件。已挂起的问题不重复登记。"""
        if t['status'] == 'waiting':
            return
        wake = dict(facts=q['watch'], events=['plan:' + k + '@*' for k in parents] + ['answer:' + q['target']])
        self.ledger.wait(q['ident'], wake, t['reason'], facts=q['facts'], level=q['level'],
                         budget=q['budget'], watch=q['watch'])

    # 下一条指令 -----------------------------------------------------------
    def next(self):
        s = self.s
        need(s, '尚未建立对局')
        # 局部隔离实例只办指定目标（loop/scoped_select.py），不从全局议程领取
        need(s.get('scope_kind') != 'scoped', 'scoped_uses_select_target')
        if s['open']:
            return s['open']
        with self.tx():
            s = self.s
            for _ in range(1000):
                ins = self.decide()
                if ins:
                    break
            need(ins, '调度未能收敛，请检查事项和计划状态')
            self.issue(ins)
        return ins

    def issue(self, ins, offer=True):
        """给指令编号、绑定读点并登记为当前指令。next 与 admit 共用，只在事务内调用。"""
        s = self.s
        ins['id'] = '{}-{}'.format(self.seq + 1, ins['kind'])
        ins['clock'] = dict(s['clock'])
        ins['snapshot'] = s['snapshot']
        if offer:
            reuse.offer(self, ins)
        s['open'] = ins
        self.save('instruction', ins)

    def ahead(self):
        """办理事项之前还有什么没办，返回 (原因, 对象)，没有则为 (None, None)。decide 与 admit 共用同一判断。

        只补建缺失计划的空记录，其余只读，不调用工具。
        """
        s = self.s
        if s['stopped']:
            return 'stopped', None
        if s.get('control') and not s['confirm']:
            return 'control', None
        if s['frozen']:
            return 'frozen', None
        if s['confirm']:
            return 'confirm', None
        if not s['validated']:
            return 'unvalidated', None
        if s['answer']:
            return 'answer', None
        if s['pending']:
            return 'pending', None
        if (getattr(self,'weather_order',None) and self.row()['segment']=='weather'
                and str(s['clock']['turn']) not in s.get('turn_weather',{})):
            return 'weather', None
        if self.node() not in s['surveyed']:
            return 'survey', None
        req = self.required()
        for key in req:
            if self.plan(key)['status'] in ('missing', 'stale') and self.settled(self.parents(key), req):
                return 'plan', key
        held = [k for k in req if self.plan(k)['status'] == 'hold' and k not in s['asked']]
        if held:
            return 'plan_held', held[0]
        actor = self.actor()
        if actor and actor != s['side'] and self.node() not in s['yielded']:
            return 'segment', actor
        return None, None

    def standing(self):
        """(是否本方可办, 所需计划是否都已定)。"""
        req = self.required()
        return self.actor() in (None, self.s['side']), self.settled(req, req)

    def allowed(self, item, ours, planned):
        """这件事项现在能不能办：对方环节只办待决，计划未定时只办已授权批次和工具事项。"""
        return (ours or item.get('kind') == 'choice') and \
            bool(planned or item.get('cleared') or item.get('needs') == 'tool')

    def decide(self):
        """返回一条指令；返回 None 表示内部状态已更新，需要再判一次。"""
        s = self.s
        why, key = self.ahead()
        if why == 'stopped':
            return dict(kind='STOP', reason=s['stopped'])
        if why == 'control':
            return dict(kind='WAIT', to='player', choice='control', control=s['control'],
                        reason='玩家已接管。交回时报 handback 为 true，可同时给 snapshot、clock、facts、pending、items、'
                               'invalidate。已提交的事件、已付费用和已掷的骰保持原值')
        if why == 'frozen':
            return dict(kind='RECOVER', frozen=s['frozen'],
                        reason='上一批结果未确认。先核同一批次和原骰，不得换目录重做或重掷')
        if why == 'confirm':
            c = s['confirm']
            return dict(kind='WAIT', to='player', choice='confirm', subject=c['kind'], about=c['instruction']['id'],
                        report=c['report'], **(dict(critical=c['critical'], reason=
                            '核算工具列出关键未核项，不能自动落子。请玩家逐条核对后报 approve，否决时给 defects')
                            if c.get('critical') else dict(reason=
                            '这一层没有登记核算工具，调度器无法自行确认。请玩家核对后报 approve，否决时给 defects')))
        if why == 'unvalidated':
            back = self.unverified_return()
            return dict(kind='VALIDATE', reason='校验起点：模组、剧本、日期、阶段、视角、账和可见变化',
                        **(dict(returned=back) if back else {}))
        if why == 'answer':
            return dict(kind='EXECUTE', mode='resume', by=self.hands(), answer=s['answer'],
                        reason='落实已收到的决定，不重掷、不重复付款')
        if why == 'pending':
            return self.choice(s['pending'])
        if why == 'weather':
            action = self.weather_order(s['clock']['turn'])
            if action.get('pending'):
                return dict(kind='WAIT', to='player', choice='unresolved', key=action['event'], gaps=action['pending'],
                            reason='天气表未认证或待核，不生成掷骰指令。补齐认证表后再结算本回合天气')
            need(action['event'] not in s['seen_events'], '天气已发布，须从原回执恢复，禁止重掷')
            return dict(kind='EXECUTE',mode='batch',by=self.hands(),weather=True,batch=[action],
                        reason='按本项目专规和辅助表结算天气，已有原骰只读')
        if why == 'survey':
            return dict(kind='SURVEY', segment=self.row()['segment'], actor=self.actor(),
                        topics=self.row().get('rule_topics', ''), required_state=self.row().get('required_state', ''),
                        reason='列出本节点的强制事项、未决权、到期事项和已授权分支')
        if why == 'plan':
            return self.planning(key)
        if why == 'plan_held':
            s['asked'].append(key)
            return dict(kind='WAIT', to='player', choice='unresolved', key=key,
                        reason='该计划没有新依据可重算，也没有可复用的结论。请给新事实、改约束、追加预算或同意暂不制定')
        if why == 'segment':
            return dict(kind='WAIT', to=key, choice='segment', reason='对方环节。交出存档，等对方回档或提出待决')
        ours, planned = self.standing()
        self.resume()
        for item in self.agenda():
            if self.allowed(item, ours, planned):
                return self.item_step(item)
        stuck = [i for i in s['items'].values() if i['status'] == 'blocked' and (i.get('chain') or i.get('recalled'))
                 and self.here(i) and i['id'] not in s['asked']]
        if stuck:
            s['asked'].append(stuck[0]['id'])
            back = stuck[0].get('recalled')
            return dict(kind='WAIT', to='player', choice='unresolved', key=stuck[0]['id'],
                        **(dict(recalled=back, reason='执行权已收回，交玩家决定：' + str(back.get('reason', '')))
                           if back else dict(reason='正在结算的行动缺少可用决定，正式推进已冻结')))
        if self.node() not in s['closed']:
            left = [i['id'] for i in s['items'].values() if i['status'] in OPEN_ITEM and self.here(i)]
            return dict(kind='CLOSE', unresolved=left,
                        reason='核强制项、放弃决定、阶段末效果与期限。未完成任务先登记失败、延期或等待')
        if s['stop'] and self.node() == [s['stop']['turn'], s['stop']['sop']]:
            s['stopped'] = '到达授权终点'
            return None
        last = s['clock']['sop'] == len(s['sop']) - 1
        if last and s['clock']['turn'] not in s['settled']:
            return dict(kind='SETTLE', reason='核胜负、结账、保留未竟任务、归档')
        lapsed = [i['id'] for i in s['items'].values() if i['status'] in OPEN_ITEM and i.get('sop')
                  and i['sop'][1] == s['clock']['sop']]
        nxt = dict(turn=s['clock']['turn'] + 1, sop=0,
                   first=initiative.fixed(s.get('initiative'), s['clock']['turn'] + 1)) if last else \
            dict(turn=s['clock']['turn'], sop=s['clock']['sop'] + 1, first=s['clock']['first'])
        return dict(kind='ADVANCE', by=self.hands(), to=nxt, lapsed=lapsed,
                    reason='按时序推进。模组有原生回合轨时同步并校验，没有则只记调度器时钟')

    def choice(self, p):
        s = self.s
        who, name = p.get('actor'), p.get('choice')
        mine = who == s['side'] and s['permission'] == 'execute' and \
            ('*' in s['delegated'] or name in s['delegated'])
        if not mine:
            to = 'player' if who == s['side'] else who
            return dict(kind='WAIT', to=to, choice=name, pending=p, reason='该决定属于对应有权方。存档等待，不代为决定')
        lineage = str(p.get('ref') or p.get('combat') or name)
        obj = dict(watch=p.get('watch', []), evidence=p.get('evidence', []))
        core = {k: v for k, v in p.items() if k not in ('evidence', 'watch', 'rejected')}
        t, q = self.gate('choice', 'pending', 'choice:' + str(name), lineage, self.point(), obj,
                         {'pending': digest(core)})
        refused = p.get('rejected', [])
        if t['allow']:
            return self.model('choice', 'pending', t, q, '结算链上的本方选择')
        if t['reuse_current'] and digest(t['reuse'].get('proposal')) not in refused:
            s['answer'] = dict(pending=p, decision=t['reuse'].get('proposal'), source='reuse', question=q['ident'])
            return None
        if name in s['defaults'] and digest(s['defaults'][name]) not in refused:
            s['answer'] = dict(pending=p, decision=s['defaults'][name], source='default')
            return None
        return dict(kind='WAIT', to='player', choice=name, pending=p,
                    reason='没有新依据可再调模型（{}），也没有可用的预设缺省。请玩家决定'.format(t['reason']))

    def settled(self, keys, req):
        return all(self.plan(k)['status'] in ('valid', 'waived') for k in keys if k in req)

    def planning(self, key):
        s = self.s
        lvl, plan = level_of(key), self.plan(key)
        if s['authors'].get(lvl) == 'player':
            return dict(kind='WAIT', to='player', choice='plan', key=key, reason=lvl + ' 由玩家确定')
        # 上级计划只读：局部调用时缺的上级按版本 0 计，不在这里补建记录
        extra = {'plan:' + k: s['plans'].get(k, {}).get('version', 0) for k in self.parents(key)}
        point = self.point().split('/')[0] if lvl in ('L2', 'L1') else 'campaign'
        lineage, obj = key, plan
        if lvl == 'L3' and s.get('l3_round'):
            # 方向台一轮划定全部方向，所有 L3 是同一个问题，不能换一个方向再问一遍
            watch = sorted({w for k, p in s['plans'].items() if level_of(k) == 'L3' for w in p.get('watch') or []})
            lineage, obj = 'L3', dict(plan, watch=watch)
        t, q = self.gate(lvl, key, 'plan:' + lvl, lineage, point, obj, extra)
        if t['allow']:
            return self.model(lvl, key, t, q, '规划或重规划 ' + key)
        if t['reuse_current']:
            plan['status'] = 'valid'
            return None
        plan.update(status='hold', held=t['reason'])
        self.hold(q, t, self.parents(key))
        return None

    def hands(self):
        return 'executor' if self.s['permission'] == 'execute' else 'player'

    def here(self, item):
        w = item.get('sop')
        return not w or w[0] <= self.s['clock']['sop'] <= w[1]

    def item_ready(self, item):
        return item['status'] in ('ready', 'active') and self.here(item)

    def agenda(self):
        items = [i for i in self.s['items'].values() if self.item_ready(i)]
        return sorted(items, key=lambda i: (i['status'] != 'active', (i.get('sop') or [0, 999])[1],
                                            -i.get('priority', 0), i['id']))

    def item_step(self, item):
        if item.get('cleared') and item.get('batch') is not None:
            v = self.oversee('before', item, batch=item['batch'])
            if v and self.recall(item, v, item['batch'], 'before', None):
                return None
            return dict(kind='EXECUTE', mode='batch', by=self.hands(), item=item['id'], batch=item['batch'],
                        authorized_by=item.get('authorized_by'),
                        **(dict(contingency=item['contingency']) if item.get('contingency') else {}),
                        **(dict(confirmed=item['confirmed']) if item.get('confirmed') else {}),
                        reason='已授权且条件明确。执行到下一个未知分支即交还')
        if item.get('needs') == 'tool':
            return dict(kind='TOOL', item=item['id'], tool=item.get('tool'), reason='工具可直接确定的事项')
        level = item.get('level', 'L0')
        t, q = self.gate(level, item['id'], 'act:' + item.get('kind', 'task'), item.get('lineage', item['id']),
                         item.get('point', self.point().split('/')[0]), item)
        if t['allow']:
            return self.model(level, item['id'], t, q, '需要在合法候选中取舍')
        if t['reuse_current'] and self.s.get('scope_kind') == 'scoped' and isinstance(t['reuse'], dict) \
                and t['reuse'].get('answer') is not None:
            return None     # 局部咨询已有结论：事项保持可办，不生成批次
        if t['reuse_current'] and isinstance(t['reuse'], dict) and t['reuse'].get('batch') is not None \
                and not self.refused_batch(item, t['reuse']['batch']):
            item.update(batch=t['reuse']['batch'], cleared=True, question=q['ident'])
            return None
        item.update(status='blocked', held=t['reason'])
        self.hold(q, t, self.required())
        return None

    # 报回结果 -------------------------------------------------------------
    def report(self, r, change=None):
        """change 是宿主对本次上报的核证记录（见 escalate），只能由宿主另给，不从 r 读取。"""
        need(self.s and self.s['open'], '没有等待中的指令，先取 next')
        with self.tx():
            woke = self.take(r, change)
        out = self.status()
        out['woke'] = woke
        return out

    def take(self, r, change=None):
        """收下当前指令的结果并入账，返回被唤醒的问题。report 与 admit 共用，只在事务内调用。"""
        s = self.s
        ins = s['open']
        need(r.get('id') == ins['id'], '结果与当前指令不符，当前是 ' + ins['id'])
        kind = ins['kind']
        if kind == 'MODEL':
            r = reuse.prepare(self, ins, r)
        extra = sorted(set(r) - ALLOW[kind] - {'id'})
        need(not extra, kind + ' 的结果不接受这些字段：' + '、'.join(extra))
        need(change is None or kind == 'MODEL' and 'escalate' in r, '核证记录只随模型上报提交')
        if kind == 'STOP' or kind == 'WAIT' and ins['to'] == 'player':
            self.authorize(r)
        was = (s['pending'], self.node())
        getattr(self, 'on_' + kind.lower())(ins, r, **({} if change is None else dict(change=change)))
        self.resurvey(kind, *was)
        s['open'] = None
        for i in s['items'].values():
            if i.get('recalled') and i['status'] in ('ready', 'active'):
                i.update(status='blocked', cleared=False, batch=None)
        # 未确认或待玩家确认的回执，其事件不算已入账
        held = kind in ('EXECUTE', 'ADVANCE', 'RECOVER', 'MODEL') and (s['frozen'] or s['confirm'])
        woke = self.wake([] if held else r.get('events', []))
        self.save('report', r)
        return woke

    # 单批准入 -------------------------------------------------------------
    def admit(self, key, batch, report=None, verify=None):
        """为指定事项取得一条正式 EXECUTE 并登记为当前指令，返回该指令。不提交批次，不看议程里的其他事项。

        batch 是已复核的批次，最终指令须与它逐字相同。事项尚未核准时，report 按原 MODEL 指令的答复走同一套
        收件：监督 vet、核算工具、决策账各一次。verify(ins) 在登记之后、提交事务之前调用，抛错即撤回。
        任何一步不通过都整笔回滚：不留指令，不改事项，不占决策次数。不通过抛 Refused。
        """
        need(self.s and self.s.get('scope_kind') != 'scoped', '单批准入只用于正式实例')
        with self.tx():
            s = self.s
            if s['open']:
                raise Refused('formal_busy', '正式待办是 ' + s['open']['id'], 'rejected')
            item = self.admissible(key)
            if not self.approved(item):
                self.approve(item, report)
                item = self.admissible(key)          # 核算结果可能带来待决或使计划失效
            ins = self.item_step(item)
            if ins is None:
                why = item.get('supervision') or {}
                raise Refused('supervision_refused', '；'.join(why.get('reasons') or []) or '监督没有放行')
            if canon(ins['batch']) != canon(batch):
                raise Refused('proposal_mismatch', '事项 {} 核准的批次不是这份提案'.format(key), 'stale')
            old = self.issued(ins)
            if old:
                raise Refused('already_issued', '同一批次已由 {} 发出，先查它的回执'.format(old))
            self.issue(ins)
            if verify:
                verify(json.loads(canon(ins)))
        return self.s['open']

    @staticmethod
    def approved(item):
        return bool(item.get('cleared')) and item.get('batch') is not None

    def admissible(self, key):
        """返回可以现在办理的指定事项，否则抛 Refused。判断与 decide 相同，只是不排队、不代办前置事项。"""
        why, what = self.ahead()
        if why:
            raise Refused(why, '先办理{}'.format(' ' + str(what) if what else '正式流程中的前置事项'))
        item = self.s['items'].get(key)
        if not item:
            raise Refused('unknown_item', key, 'rejected')
        if not self.item_ready(item):
            raise Refused('item_not_ready', '{} status={}'.format(key, item['status']))
        if not self.allowed(item, *self.standing()):
            raise Refused('plans_not_settled', key)
        return item

    def approve(self, item, report):
        """让指定事项经原提问、收件和核算取得批准。不通过抛 Refused，由 admit 回滚。"""
        s, key = self.s, item['id']
        ins = self.item_step(item)
        if ins is None:
            if self.approved(item):                  # 决策账中相同依据的结论仍有效
                return
            raise Refused('question_closed', str(item.get('held') or ''))
        if ins['kind'] != 'MODEL':
            raise Refused('wrong_effect', '{} 由工具办理，没有批次'.format(key), 'rejected')
        if not isinstance(report, dict) or report.get('batch') is None:
            raise Refused('check_required', '{} 尚未核准，须给出含 batch 的答复'.format(key))
        if self.owed(key):
            raise Refused('ruling_pending', '尚有须同时裁决的上报：' + '、'.join(self.owed(key)))
        # 局部模型没有看过相似方案，不能替它投票，因此不附 cache_review
        self.issue(ins, offer=False)
        self.take(dict(json.loads(canon(report)), id=ins['id']))
        if s['confirm']:
            raise Refused('confirmation_required', '核算工具缺失或有关键未核项，须由玩家在正式流程中确认')
        if not self.approved(item):
            rows = self.ledger.attempts(self.ledger.resolve(ins['question']['ident'])[0])
            raise Refused('check_rejected', '；'.join(str(x) for x in rows[-1]['reasons']) if rows else '', 'rejected')

    def issued(self, ins):
        """同一事项、批次、盘面和时点以前发出过的执行指令号。调度状态里没有保存已办完的指令，从日志查。"""
        same = ('item', 'batch')
        point = dict(snapshot=self.s['snapshot'], clock=self.s['clock'])
        for (raw,) in self.db.execute("select body from journal where kind='instruction' order by n desc"):
            old = json.loads(raw)
            if old['kind'] == 'EXECUTE' and canon([old.get(k) for k in same]) == canon([ins[k] for k in same]) \
                    and all(old[k] == point[k] for k in point):
                return old['id']

    def resurvey(self, kind, pending, node):
        """同一节点内出现新待决（拦截、对方选择）或待决解除后，清掉本节点的清点标记，下一步重新 SURVEY。"""
        s = self.s
        if kind != 'SURVEY' and s['pending'] != pending and self.node() == node and node in s['surveyed']:
            s['surveyed'].remove(node)

    def authorize(self, r):
        """配置了玩家口令时，发给玩家的指令只接受带口令的答复。口令不进日志。"""
        want = self.s['auth'].get('player')
        token = r.pop('token', None)
        if want:
            need(token is not None and hashlib.sha256(str(token).encode('utf8')).hexdigest() == want,
                 '这条指令只有玩家能答复，口令不符')

    def wake(self, events):
        s = self.s
        s['seen_events'] += [e for e in events if e not in s['seen_events']]
        woke = self.ledger.wake(s['facts'], events, s['clock'])
        for w in woke:
            self.unblock(w)
        return [w['key'] for w in woke]

    def note(self, r, why='external'):
        """指令之外的可信更新，例如方向台和记忆库的同步。进行中的模型调用和执行不受打断。"""
        with self.tx():
            s = self.s
            need(not s['open'] or s['open']['kind'] in ('VALIDATE', 'SURVEY', 'CLOSE', 'WAIT'),
                 '当前指令正在办理，先报回结果')
            if s['open'] and s['open'].get('choice') == 'segment':
                need('snapshot' not in r, '对方环节中的新盘面应作为回档报回')
            if s['open'] and s['open'].get('choice') == 'confirm':
                need(False, '有待玩家确认的结果，先答复')
            s['open'] = None
            if 'reorg' in r:
                r = dict(r, reorg=dict(r['reorg'], applied=reorg.apply(self, r['reorg'])))
            self.apply(r, trusted=True)
            self.wake(r.get('events', []))
            self.save('note', dict(r, why=why))
        return self.status()

    def unblock(self, w):
        target = w['ident']['lineage']
        events = w['why'].get('events', [])
        if target == 'L3':
            for k, p in self.s['plans'].items():
                if level_of(k) == 'L3' and p['status'] == 'hold':
                    p['status'] = 'stale'
                    p['evidence'] += [e for e in events if e not in p['evidence']]
                    if k in self.s['asked']:
                        self.s['asked'].remove(k)
        if target in self.s['plans'] and self.s['plans'][target]['status'] == 'hold':
            self.s['plans'][target]['status'] = 'stale'
            self.s['plans'][target]['evidence'] += [e for e in events if e not in self.s['plans'][target]['evidence']]
        for i in self.s['items'].values():
            if i.get('lineage', i['id']) == target and i['status'] in ('blocked', 'waiting'):
                i['status'] = 'ready'
                i.setdefault('evidence', [])
                i['evidence'] += [e for e in events if e not in i['evidence']]
        for k in (target,):
            if k in self.s['asked']:
                self.s['asked'].remove(k)

    def apply(self, r, trusted=False):
        """各类结果共有的事实更新。计划状态和已授权批次只接受可信来源，报回的结果不能直接写入。"""
        s = self.s
        need(trusted or 'plans' not in r, '计划状态不能由报回方直接写入')
        if 'snapshot' in r:
            s['snapshot'] = r['snapshot']
        if 'pending' in r:
            p = r['pending']
            need(p is None or isinstance(p, dict) and p.get('actor') and p.get('choice'), '待决须写明 actor 和 choice')
            s['pending'] = p
        if 'first' in r:
            need(r['first'] in s['sides'], '先手须为双方之一')
            initiative.check(s.get('initiative'), s['clock']['turn'], r['first'])
            s['clock']['first'] = r['first']
        s['facts'].update(r.get('facts', {}))
        if 'directions' in r:
            s['directions'] = list(r['directions'])
        for i in r.get('items', []):
            need(i.get('id'), '事项须有 id')
            need(trusted or not any(k in i for k in ITEM_GUARDED), '已授权批次不能由报回方直接写入')
            old = s['items'].get(i['id'], dict(status='ready'))
            old.update(i)
            s['items'][i['id']] = old
        for key, body in r.get('plans', {}).items():
            self.plan(key).update(body)
        for key in r.get('invalidate', []):
            self.invalidate(key, r.get('events', []))

    def invalidate(self, key, events):
        """只让被点名的计划失效。没有失效的方向保持原版本。"""
        plan = self.plan(key)
        if plan['status'] in ('valid', 'hold', 'waived'):
            plan['status'] = 'stale'
        plan['evidence'] += [e for e in events if e not in plan['evidence']]
        if key in self.s['asked']:
            self.s['asked'].remove(key)

    def on_stop(self, ins, r):
        need(r.get('continue') is True, '已停止。玩家授权继续时报回 continue 为 true，可同时给新的 stop')
        self.s['stopped'] = None
        self.s['stop'] = r.get('stop')
        if self.s['stop'] and self.node() == [self.s['stop']['turn'], self.s['stop']['sop']]:
            self.s['stop'] = None
        self.apply(r)

    def on_validate(self, ins, r):
        self.apply(r)
        if r.get('status') == 'ok':
            self.s['validated'] = True
        else:
            self.s['stopped'] = '起点校验未通过：' + str(r.get('reason', ''))

    def on_survey(self, ins, r):
        need(r.get('status') == 'ok', '清点未完成时不要报回')
        self.apply(r)
        self.s['surveyed'].append(self.node())

    def on_tool(self, ins, r):
        self.apply(r)
        item = self.s['items'][ins['item']]
        if r.get('status') == 'ok':
            item['status'] = 'done'
        else:
            item.update(needs='model', evidence=item.get('evidence', []) + self.defects(r))

    def on_close(self, ins, r):
        self.apply(r)
        for key, state in r.get('resolve', {}).items():
            need(state in ('done', 'dropped', 'deferred', 'failed'), '任务结局取 done、dropped、deferred、failed')
            self.s['items'][key]['status'] = state
        if r.get('status') == 'ok':
            self.s['closed'].append(self.node())

    def on_settle(self, ins, r):
        self.apply(r)
        self.s['settled'].append(self.s['clock']['turn'])
        if r.get('final'):
            self.s['stopped'] = '终局'
        elif not r.get('continue') and not self.s['stop']:
            self.s['stopped'] = '本游戏回合结束，等待玩家授权继续'

    def record_return(self, ins, r):
        """仅凭存档的对手交档：来源未证实，记下待复核项，不算已验证批次，也不入事件账。"""
        if 'lineage' not in r and 'recheck' not in r:
            return
        need(ins.get('choice') == 'segment' and r.get('returned') is True and 'snapshot' in r,
             'lineage 和 recheck 只用于对方环节的交档')
        need(r.get('lineage') == 'unverified', '仅凭存档的交档只能报 lineage 为 unverified，已验证的批次按批次报回')
        need(not r.get('events') and 'batch' not in r, '仅凭存档的交档不能带事件或批次')
        rc = r.get('recheck', [])
        need(isinstance(rc, list) and all(isinstance(x, str) for x in rc), 'recheck 须为文字列表')
        self.s.setdefault('returns', []).append(dict(
            instruction=ins['id'], snapshot=r['snapshot'], base=self.s['snapshot'], lineage='unverified',
            recheck=list(rc), node=self.node(), seq=self.seq + 1))

    def unverified_return(self):
        """当前盘面若来自仅凭存档的交档，返回那条记录。"""
        last = (self.s.get('returns') or [None])[-1]
        return dict(last) if last and last['snapshot'] == self.s['snapshot'] else None

    def on_wait(self, ins, r):
        s = self.s
        choice = ins['choice']
        r.setdefault('events', [])
        if choice == 'confirm':
            need(isinstance(r.get('approve'), bool), '确认须报 approve 为 true 或 false')
            c, s['confirm'] = s['confirm'], None
            if c['kind'] == 'check':
                need(r['approve'] or r.get('defects'), '否决须给出 defects')
                self.finish(c['instruction'], c['report'],
                            dict(ok=r['approve'], defects=r.get('defects', []), by='player',
                                 **(dict(confirmed=c['critical']) if r['approve'] and c.get('critical') else {})),
                            r['events'])
            elif r['approve']:
                c['report']['verified_by'] = 'player'
                self.settle(c['instruction'], c['report'])
                if not s['frozen']:
                    r['events'] += [e for e in c['report'].get('events', []) if e not in r['events']]
            else:
                s['frozen'] = dict(instruction=c['instruction'], receipt=c['report'], why='玩家未确认该回执')
            return
        moved = False
        if choice == 'control':
            need(r.get('handback') is True, '玩家持有控制权。交回时报 handback 为 true，可同时给 snapshot、clock、facts、'
                                            'pending、items、invalidate')
            moved = 'snapshot' in r and r['snapshot'] != s['snapshot']
            mark = 'handback:{}'.format(self.seq + 1)
            for i in s['items'].values():
                sha = i.pop('suspended', None)
                if sha and moved:
                    # 盘面变了：接管前授权的旧批次不能原样执行，带着这条依据重新检查
                    i.setdefault('rejected', []).append([sha, r['snapshot']])
                    i['evidence'] = i.get('evidence', []) + [mark]
            s['control'] = None
            r['events'].append('control:' + mark)
        else:
            need('handback' not in r, '当前没有由玩家持有的控制权可交回')
        for key, g in r.get('grant', {}).items():
            q = self.ledger.history(key=key)
            self.ledger.grant(q['ident'], g['amount'], g.get('by', ins['to']), g.get('reason', '玩家追加'))
        if choice == 'segment':
            s['yielded'].append(self.node())
        if 'clock' in r:
            need(0 <= r['clock']['sop'] < len(s['sop']), '时点超出时序表')
            s['clock'].update(r['clock'])
        if r.get('returned') or 'snapshot' in r and r['snapshot'] != s['snapshot']:
            s['validated'] = False
        self.record_return(ins, r)
        self.apply({k: v for k, v in r.items() if k not in ('batch', 'handback')})
        if moved and self.node() in s['surveyed']:
            s['surveyed'].remove(self.node())
        if choice == 'ruling':
            need('decision' in r, '裁决须给出 decision')
            self.answer_escalation(ins['pending']['escalation'],
                                   dict(decision=r['decision'], text=r.get('text', ''), wake=r.get('wake'),
                                        by=ins['to']), r['events'])
            s['pending'] = None
        elif 'decision' in r:
            need(ins.get('pending'), '当前没有待决事项可答复')
            s['answer'] = dict(pending=ins['pending'], decision=r['decision'], source=ins['to'])
        key = ins.get('key')
        if choice in ('plan', 'unresolved') and key in s['plans']:
            plan = s['plans'][key]
            if r.get('proceed'):
                plan['status'] = 'waived'
            elif r.get('publish'):
                self.publish(key, r)
            elif plan['status'] == 'hold':
                plan['status'] = 'stale'
        if choice == 'unresolved' and key in s['items']:
            item = s['items'][key]
            item.pop('recalled', None)
            item.pop('suspended', None)
            if r.get('proceed'):
                item['status'] = 'dropped'
            elif 'batch' in r:
                # 玩家亲自给的批次以玩家为准，原委托随之作废
                item.update(batch=r['batch'], cleared=True, status='ready', question=None)
                item.pop('delegation', None)
            else:
                item['status'] = 'ready'
        if key:
            r['events'].append('answer:' + key)

    def publish(self, key, r):
        plan = self.plan(key)
        plan.update(status='valid', version=plan['version'] + 1, evidence=[], held=None)
        if 'watch' in r:
            plan['watch'] = r['watch']
        r.setdefault('events', []).append('plan:{}@{}'.format(key, plan['version']))

    def followed(self, key, r):
        """计划 key 随答复 r 发布后，它的问题关注哪些事实，连同此刻的值。取键口径同 planning。

        首问时计划还没有 watch，不在发布时登记进决策账，这些事实以后变了也会被当成无关事实。"""
        s = self.s
        lists = [r['watch'] if 'watch' in r else self.plan(key).get('watch')]
        if level_of(key) == 'L3' and s.get('l3_round'):
            lists += [p.get('watch') for k, p in s['plans'].items() if level_of(k) == 'L3' and k != key]
        return {k: s['facts'].get(k) for names in lists for k in names or []}

    def defects(self, r):
        out = []
        for d in r.get('defects', []):
            out.append(d['id'] if isinstance(d, dict) and d.get('id') else 'defect:' + digest(d))
        return out

    # 核算工具 -------------------------------------------------------------
    def tool(self, name):
        return self.tools.get(name) or self.s['tools'].get(name)

    def call(self, tool, payload):
        """调度器自己调用核算工具并读它的输出。模型不经手这一步。"""
        if str(HERE.parent) not in sys.path:
            sys.path.append(str(HERE.parent))
        from history.store import recorded
        if not hasattr(self, 'path'):  # 未经 __init__ 的对象没有库，也就没有调用记录可写
            return self.command(tool, payload)
        name = next((k for d in (self.tools, self.s['tools']) for k,v in d.items() if v is tool), 'check')
        fn = tool if callable(tool) else lambda p: self.command(tool,p)
        return recorded(self.path,self.s,name,fn,payload,getattr(tool,'version',None) or
                        ('command:'+digest(tool) if not callable(tool) else None))

    def command(self, tool, payload):
        if callable(tool):
            return tool(payload)
        p = subprocess.run(list(tool), input=canon(payload).encode('utf8'), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=600)
        need(p.returncode == 0, '核算工具失败：' + p.stderr.decode('utf8', 'replace').strip()[:300])
        return json.loads(p.stdout.decode('utf8'))

    def refused_batch(self, item, batch):
        return [digest(batch), self.s['snapshot']] in item.get('rejected', [])

    # 上报与答复 -----------------------------------------------------------
    def escalation_basis(self, q, e):
        if 'ask' not in e:
            return 'E' + digest([q['target'], e])[:8], None, None
        if str(HERE.parent) not in sys.path:
            sys.path.append(str(HERE.parent))
        from planning.requests import duplicate
        ask = e['ask']
        need(isinstance(ask, dict) and isinstance(ask.get('account'), str) and ask['account'].strip()
             and type(ask.get('amount')) in (int, float) and math.isfinite(ask['amount']) and ask['amount'] > 0,
             '调拨须提供账户和正数额度')
        s, ident = self.s, q['ident']
        source = e.get('source') or ident['lineage']
        source = (s['items'].get(source, {}).get('question') or {}).get('lineage', source)
        source = self.ledger.resolve(dict(ident, lineage=source))[1]['lineage']
        account = ask['account']
        keys = [account, 'account:' + account]
        if ask.get('from'):
            keys.append('account:' + ask['from'])
        facts = {k:s['facts'].get(k) for k in keys}
        basis = dict(turn=s['clock']['turn'], request=dict(source=source, ask=ask, threatens=[]), facts=facts)
        prior = [dict(a['basis'], id=a['id'], status=(a.get('answer') or {}).get('decision','open'))
                 for a in s['escalations'].values() if (a.get('basis') or {}).get('turn') == basis['turn']]
        result = duplicate(prior, basis)
        return 'E' + digest([basis['turn'], result['fingerprint'], facts])[:8], basis, result.get('of')

    def escalate(self, ins, r, base, change=None, allow=None, claim=None):
        """登记一份上报并定收件人。

        change、allow、claim 只由宿主传入，不从 r 读取。change 是核证记录（scoped_frames.decision_input），
        allow 是局部请求的白名单，claim 是上报方另行自报的内容，缺省取上报本身，只用来发现冲突。
        给出 change 或 allow 时按实际要改的承诺定裁决层，权限不明、冲突或超出 allow 都交玩家。
        两者都没给时，仍交 threatens 里最高的一层。局部请求必须给 allow，否则收件人出自模型自报。
        """
        s, q = self.s, ins['question']
        target, e = q['target'], r['escalate']
        need(isinstance(e, dict) and all(e.get(k) not in (None, '', []) for k in ESCALATION),
             '上报须写明 ' + '、'.join(ESCALATION))
        eid, basis, prior = self.escalation_basis(q, e)
        need(not prior, '同一上报已提交过，原裁决或等待仍有效 ' + str(prior))
        need(eid not in s['escalations'], '同一上报已提交过，等待答复即可')
        if change is None and allow is None:
            route, top = None, min(e['threatens'],
                                   key=lambda k: RANK.index(level_of(k)) if level_of(k) in RANK else -1)
        else:
            from scoped_frames import route_change  # 它引用本模块，只能在用到时导入
            # 核证的是另一份原文时，不能拿来给这一份定权限
            same = isinstance(change, dict) and change.get('request') == e
            route = route_change(self, dict(level=q['level'], target=target), change if same else None,
                                 e if claim is None else claim, allow)
            top = route['to']
            need(level_of(top) in RANK or not s['pending'], 'pending_exists：已有待决未答复，不能再交出新的裁决')
        s['escalations'][eid] = dict(id=eid, source=target, level=q['level'], to=top, request=e,
                                     candidate=r.get('candidate'), question=q['ident'], status='open',
                                     answer=None, delivered=False, basis=basis)
        if route:
            s['escalations'][eid].update({k: route[k] for k in ('reason', 'impact', 'decider')},
                                         request_ref=(claim or (change if same else {})).get('request_ref'),
                                         ticket=(claim or {}).get('escalation_id'))
        self.ledger.record(q['ident'], 'escalated', result=dict(escalation=eid, request=e), target=top, **base)
        if target != 'pending':
            obj = s['plans'].get(target) or s['items'][target]
            obj['status'] = 'hold' if target in s['plans'] else 'waiting'
            self.ledger.set_wake(q['ident'], dict(events=['ruling:' + eid]))
        if level_of(top) in RANK:
            self.invalidate(top, ['esc:' + eid])
        else:
            s['pending'] = dict(actor=top, choice='ruling', escalation=eid, request=e, source=target)

    def answer_escalation(self, eid, answer, events):
        """上级的答复原文存档。批准、拒绝、改约束立即送回下级，延期则按给定条件再唤醒。"""
        e = self.s['escalations'][eid]
        need(answer.get('decision') in RULINGS and (answer['decision'] != 'defer' or answer.get('wake')),
             '答复取 approve、reject、amend、defer；defer 须写明 wake')
        e.update(status='answered', answer=answer)
        if answer['decision'] == 'defer':
            self.ledger.set_wake(e['question'], answer['wake'])
        else:
            events.append('ruling:' + eid)

    def owed(self, target):
        return [e['id'] for e in self.s['escalations'].values() if e['status'] == 'open' and
                (e['to'] == target or self.s.get('l3_round') and level_of(target) == 'L3' and level_of(e['to']) == 'L3')]

    # 模型结果 -------------------------------------------------------------
    def on_model(self, ins, r, change=None, allow=None, claim=None):
        """后三项只随上报使用，见 escalate。"""
        s, q = self.s, ins['question']
        target = q['target']
        base = dict(facts=q['facts'], evidence=q['evidence'], candidate=r.get('candidate'), affects=q['affects'],
                    level=q['level'], budget=q['budget'], watch=q['watch'], step=ins['id'])
        for e in s['escalations'].values():
            if e['source'] == target and e['status'] == 'answered':
                e['delivered'] = True
        if 'escalate' in r:
            return self.escalate(ins, r, base, change, allow, claim)
        if 'wait' in r:
            need(r['wait'].get('wake'), '等待须写明唤醒条件')
            self.ledger.record(q['ident'], 'waiting', wake=r['wait']['wake'], note=r['wait'].get('reason', ''), **base)
            if target != 'pending':
                obj = s['plans'].get(target) or s['items'][target]
                obj['status'] = 'hold' if target in s['plans'] else 'blocked'
            return
        if 'answer' in r:
            return self.advise(q, r, base)
        owed = self.owed(target)
        if owed:
            given = r.get('rulings') or {}
            need(all(k in given and isinstance(given[k], dict) and given[k].get('decision') in RULINGS and
                     given[k].get('text') and (given[k]['decision'] != 'defer' or given[k].get('wake'))
                     for k in owed), '须逐条答复上报 ' + '、'.join(owed) + '，写明 decision 和 text，defer 另写 wake')
        if target in s['items'] and not r.get('done'):
            need(r.get('batch') is not None, '行动提案须给出可交执行器的 batch，或报 done')
        if 'delegation' in r:
            need(target in s['items'] and r.get('batch') is not None and isinstance(r['delegation'], dict) and
                 r['delegation'].get('item') == target, '委托只随行动批次提交，且 item 须为当前事项')
        fp = self.ledger.ask(q['ident'], q['facts'])['fp']
        cand = r.get('candidate')
        barred = None
        if cand is not None and digest(cand) in self.ledger.refused(q['ident'], fp):
            barred = dict(ok=False, defects=['该候选在相同事实下已被否决或被执行器拒绝'], by='ledger')
        elif target in s['items'] and r.get('batch') is not None and self.refused_batch(s['items'][target], r['batch']):
            barred = dict(ok=False, defects=['这一批次在同一盘面上已被执行器拒绝或被监督收回'], by='ledger')
        elif target in s['items']:
            barred = self.vet(s['items'][target], r)
        if barred:
            verdict = barred
        else:
            tool = self.tool('check:' + q['level']) or self.tool('check:*')
            if tool:
                verdict = self.call(tool, dict(instruction=ins, report=r, snapshot=s['snapshot']))
                need(isinstance(verdict, dict) and isinstance(verdict.get('ok'), bool) and
                     (verdict['ok'] or verdict.get('defects')), '核算工具须返回 ok，否决时给 defects')
                verdict.setdefault('by', 'tool:check:' + q['level'])
                if verdict.get('critical') and verdict.get('status') != 'reject':
                    # 只差关键未核项（路线、MP、堆叠等）：不落子，转玩家确认；确认随指令交写入入口复核
                    s['confirm'] = dict(kind='check', instruction=ins, report=r, critical=list(verdict['critical']))
                    return
            elif q['level'] in s['trust']:
                verdict = dict(ok=True, defects=[], by='unverified:trusted-level')
            else:
                s['confirm'] = dict(kind='check', instruction=ins, report=r)
                return
        self.finish(ins, r, verdict, r.setdefault('events', []))

    def advise(self, q, r, base):
        """局部咨询的答复只记进隔离决策账，供同一问题复用。不发布计划、不改版本、不授权批次。"""
        need(self.s.get('scope_kind') == 'scoped', '咨询答复只用于局部隔离实例')
        self.ledger.record(q['ident'], 'accepted', result=dict(answer=r['answer'], checked_by='scoped:evidence'),
                           note='checked_by:scoped:evidence', **base)

    def finish(self, ins, r, verdict, events):
        """核算结论落账。verdict 只来自调度器调用的工具、决策账或玩家确认。"""
        s, q = self.s, ins['question']
        target = q['target']
        obj = s['pending'] if target == 'pending' else s['plans'].get(target) or s['items'][target]
        base = dict(facts=q['facts'], evidence=q['evidence'], candidate=r.get('candidate'), affects=q['affects'],
                    level=q['level'], budget=q['budget'], watch=q['watch'], step=ins['id'],
                    note='checked_by:' + verdict['by'])
        if verdict.get('apply'):
            self.apply(verdict['apply'], trusted=True)
            events += [e for e in verdict['apply'].get('events', []) if e not in events]
        if verdict['ok']:
            result = dict(proposal=r.get('proposal'), batch=r.get('batch'), checked_by=verdict['by'])
            reuse.remember(s, ins, result)
            self.ledger.record(q['ident'], 'accepted', result=result,
                               follow=self.followed(target, r) if target in s['plans'] else None, **base)
            if target == 'pending':
                s['answer'] = dict(pending=s['pending'], decision=r.get('proposal'), source='model',
                                   question=q['ident'])
            elif target in s['plans']:
                owed = self.owed(target)
                carrier = dict(watch=r['watch']) if 'watch' in r else {}
                self.publish(target, carrier)
                events += carrier['events']
                for eid in owed:
                    self.answer_escalation(eid, dict(r['rulings'][eid], by=target), events)
            elif r.get('done'):
                obj['status'] = 'done'
            else:
                obj.update(batch=r['batch'], cleared=True, evidence=[], question=q['ident'], authorized_by=ins['id'])
                obj.pop('recalled', None)
                obj.pop('confirmed', None)
                if verdict.get('confirmed') and verdict['by'] == 'player':      # 玩家逐条确认过的关键未核项，只对这一批有效
                    obj['confirmed'] = dict(by='player', batch_sha=digest(r['batch']), critical=list(verdict['confirmed']),
                                            step=ins['id'])
                if isinstance(r.get('delegation'), dict):
                    self.delegate(obj, r['delegation'])
            return
        # 决策账自己挡下的重复提案不算新反例，否则会借此再调一次模型
        found = [] if verdict['by'] in ('ledger', 'supervise:dedup') else self.defects(verdict)
        key = self.ledger.resolve(q['ident'])[0]
        seen = r.get('candidate') is not None and \
            digest(r['candidate']) in {a['candidate'] for a in self.ledger.attempts(key)}
        self.ledger.record(q['ident'], 'repeat' if seen else 'rejected', reasons=verdict['defects'], **base)
        obj['evidence'] = obj.get('evidence', []) + [d for d in found if d not in obj.get('evidence', [])]
        if target in s['plans']:
            obj['status'] = 'stale'

    # 监督与控制权回收 -------------------------------------------------------
    def oversee(self, phase, item, batch=None, receipt=None, delegation=None, strict=False):
        """调用登记的监督工具（tools 里的 supervise）。没有登记，或事项没有委托时不介入。

        phase 取 accept、before、after。工具出错时，accept 让本次报回失败；其余按阻塞处理，不丢回执。
        """
        tool = self.tool('supervise')
        d = delegation if delegation is not None else item.get('delegation')
        if not tool or not isinstance(d, dict):
            return None
        s = self.s
        keep = ('id', 'level', 'kind', 'sop', 'status', 'track', 'spent', 'failed', 'seen_stops', 'evidence',
                'contingency', 'spent_unknown')
        payload = dict(phase=phase, delegation=d, batch=batch, receipt=receipt,
                       item={k: item[k] for k in keep if k in item}, facts=s['facts'], clock=s['clock'],
                       point=self.point(), snapshot=s['snapshot'], pending=s['pending'], side=s['side'],
                       plans={k: dict(status=p['status'], version=p['version']) for k, p in s['plans'].items()})
        try:
            v = self.call(tool, payload)
            need(isinstance(v, dict) and v.get('status') in SUPERVISION,
                 '监督工具须返回 status，取 ' + '、'.join(SUPERVISION))
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as e:
            if strict:
                raise
            v = dict(status='blocked', reasons=['监督工具未通过：' + str(e)], marks=['supervise:error'])
        return v

    def vet(self, item, r):
        """新批次先过监督工具：委托是否合格、是否越界，以及是否重复了失败过的委托。通过返回 None。"""
        d = r.get('delegation', item.get('delegation'))
        if r.get('batch') is None or not isinstance(d, dict) or not self.tool('supervise'):
            return None
        v = self.oversee('accept', item, batch=r['batch'], delegation=d, strict=True)
        if v['status'] == 'continue':
            item['baseline'] = v.get('metrics')
            return None
        marks = v.get('marks') or []
        return dict(ok=False, defects=[str(x) for x in v.get('reasons') or []] or ['监督工具未放行这份委托'],
                    by='supervise:dedup' if marks and all(str(m).startswith('dedup:') for m in marks)
                    else 'tool:supervise')

    def delegate(self, item, d):
        """核算通过的委托挂到事项上，并在轨迹里记一个起点。用量按事项累计，换委托不清零。"""
        item['delegation'] = d
        entry = dict(kind='accept', point=self.point(), snapshot=self.s['snapshot'], delegation=digest(d),
                     metrics=item.pop('baseline', None))
        item['track'] = (item.get('track', []) + [entry])[-30:]

    def watched(self, item):
        w = item.get('watch') or []
        return list(w)

    def fail(self, item, batch, status, v=None, reasons=None):
        """记下一批失败的委托：被执行器拒绝，或被监督收回。之后不复用，也不接受无新依据的原样重提。"""
        s = self.s
        mark = [digest(batch), s['snapshot']]
        if mark not in item.setdefault('rejected', []):
            item['rejected'].append(mark)
        v = v or {}
        names = sorted(set(self.watched(item)) | set(v.get('watch') or []))
        item['failed'] = (item.get('failed', []) + [dict(
            batch=batch, sha=mark[0], snapshot=s['snapshot'], status=status, at=self.point(),
            findings=list(v.get('marks') or []), reasons=list(reasons or v.get('reasons') or []),
            facts={k: s['facts'].get(k) for k in names}, evidence=list(item.get('evidence', [])))])[-12:]

    def wake_base(self, w):
        """把监督工具给的唤醒条件连同当前取值存下来，之后只在发生变化时唤醒。"""
        s = self.s
        if not isinstance(w, dict):
            return None
        out = dict(seen=len(s['seen_events']))
        if w.get('facts'):
            out['facts'] = {k: s['facts'].get(k) for k in w['facts']}
        if w.get('events'):
            out['events'] = list(w['events'])
        if isinstance(w.get('after'), dict) and 'turn' in w['after']:
            out['after'] = dict(turn=w['after']['turn'], sop=w['after'].get('sop', 0))
        if w.get('pending'):
            out['pending'] = True
        return out if len(out) > 1 else None

    def due(self, w):
        s = self.s
        if any(s['facts'].get(k) != v for k, v in w.get('facts', {}).items()):
            return True
        fresh = s['seen_events'][w.get('seen', 0):]
        if any(e == p or (p.endswith('*') and e.startswith(p[:-1])) for e in fresh for p in w.get('events', [])):
            return True
        a = w.get('after')
        if a and (s['clock']['turn'], s['clock']['sop']) >= (a['turn'], a['sop']):
            return True
        return bool(w.get('pending')) and not s['pending'] and not s['answer']

    def resume(self):
        """监督要求等待的事项，条件满足后回到可调度状态。再次执行前仍要过监督检查。"""
        for i in self.s['items'].values():
            w = i.get('sup_wake')
            if w and i['status'] in ('waiting', 'blocked') and self.due(w):
                i['status'] = w.get('resume', 'ready')
                del i['sup_wake']
                if w.get('then'):
                    i.setdefault('rejected', []).append([w['then'], self.s['snapshot']])
                    i['evidence'] = i.get('evidence', []) + [w['sid']]
                    entry = i['track'][-1]
                    r = dict(status='confirmed', start=entry['start'], snapshot=entry['snapshot'],
                             events=entry['events'], spent=entry['spent'], more=True, recheck=True)
                    v = self.oversee('after', i, receipt=r)
                    if not v or (v['status'] == 'continue' and not v.get('switch')):
                        v = dict(status='takeover', to=i.get('level','L1'), reasons=['恢复后无有效预案'])
                    self.recall(i, v, w.get('original'), 'after', entry['step'])

    def recall(self, item, v, batch, phase, step):
        """按监督结论处置。返回真表示执行权已收回，这一批不交执行器。收回本身不记决策账、不扣预算。"""
        s = self.s
        st = v['status']
        reasons = [str(x) for x in v.get('reasons') or []]
        sid = 'sup:' + digest([item['id'], st, v.get('marks'), reasons, s['snapshot']])
        if st == 'continue' and not v.get('switch'):
            return False
        item['supervision'] = dict(id=sid, phase=phase, status=st, to=v.get('to'), reasons=reasons,
                                   marks=list(v.get('marks') or []), at=self.point(), step=step)
        seen = item.setdefault('seen_stops', [])
        seen += [f for f in v.get('fired') or [] if f not in seen]
        item['seen_stops'] = seen[-50:]
        if st == 'continue':
            sw = v['switch']
            plan = next((c for c in item['delegation'].get('contingencies') or []
                         if isinstance(sw, dict) and c.get('id') == sw.get('contingency')), None)
            if plan is not None and not self.refused_batch(item, plan['batch']):
                # 预案随委托一起核算过，调度器只取委托里的那一批，不采用工具另给的内容
                if batch is not None:
                    self.fail(item, batch, 'recalled', v)
                item.update(batch=plan['batch'], cleared=True, contingency=plan['id'])
                item['supervision']['switch'] = plan['id']
                self.count('switch')
                return False
            st, reasons = 'blocked', reasons + ['监督工具给出的预案不在已核定的委托里']
        resume = item['status'] if item['status'] in ('ready', 'active') else 'ready'
        wake = self.wake_base(v.get('wake'))
        if st == 'wait':
            if wake and not self.due(wake):
                item.update(status='waiting', sup_wake=dict(wake, resume=resume))
                if batch is not None and phase == 'after' and v.get('deferred'):
                    # 这一批已经执行过，且另有收回类的发现被等待压住：恢复时不得原样再执行
                    item['sup_wake'].update(then=digest(batch), sid=sid, original=batch)
                self.count('wait')
                return True
            st, reasons = 'blocked', reasons + ['等待条件缺失或已经满足，无法据此恢复']
        item['supervision'].update(status=st, reasons=reasons)
        if batch is not None:
            self.fail(item, batch, 'recalled', dict(v, reasons=reasons))
        item.update(cleared=False, batch=None)
        item['evidence'] = item.get('evidence', []) + [sid]
        self.count(st)
        if st == 'escalate' and self.raise_up(item, v, sid):
            return True
        if st == 'blocked':
            item.update(status='blocked', held='；'.join(reasons))
            if wake and not self.due(wake):
                item['sup_wake'] = dict(wake, resume=resume)
            return True
        if st == 'takeover' and v.get('to') != 'player':
            # 回到制定这份委托的那一层。还没执行的那一批，原结论一并撤回
            if phase == 'before' and item.get('question'):
                self.ledger.revoke(item['question'], reasons, step='{}@{}'.format(sid, self.seq))
            return True
        item.update(status='blocked', recalled=dict(by='supervisor', reason='；'.join(reasons), at=self.point()))
        if item['id'] in s['asked']:
            s['asked'].remove(item['id'])
        return True

    def count(self, name):
        c = self.s.setdefault('recalls', {})
        c[name] = c.get(name, 0) + 1

    def raise_up(self, item, v, sid):
        """监督要求上报：按上报的同一条路走，但不消耗调用预算。同一上报不重复提交。"""
        s = self.s
        req, ident = v.get('request'), item.get('question')
        if not (isinstance(req, dict) and ident and isinstance(req.get('threatens'), list) and
                all(req.get(k) not in (None, '', []) for k in ESCALATION)):
            return False
        if s['pending'] and any(level_of(str(k)) not in RANK for k in req['threatens']):
            return False
        q = dict(target=item['id'], level=item.get('level', 'L0'), ident=ident)
        eid, _, prior = self.escalation_basis(q, req)
        old = s['escalations'].get(prior or eid)
        if old:
            if old['status'] == 'open':
                item['status'] = 'waiting'
            else:
                item.update(status='blocked', held='同一上报已有答复，之后没有新依据，不再重复上报')
            return True
        self.escalate(dict(question=q), dict(escalate=req),
                      dict(evidence=[sid], candidate=None, affects=['supervision'], level=q['level'],
                           step='{}@{}'.format(sid, self.seq), spend=False))
        return True

    def account(self, ins, r, item):
        """把一份回执的 spent 计入事项累计，返回本次计入的数值。规则见 supervise/spend.py receipt_spent：
        缺 spent 或非数值的额度记入 item['spent_unknown']，不当作零；事件全部计过的重复回执不再计入。"""
        import importlib.util
        path = HERE.parent / 'supervise' / 'spend.py'
        spec = importlib.util.spec_from_file_location('ocs_supervise_spend', str(path))
        sp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sp)
        ids = [l['id'] for l in item['delegation'].get('limits') or []
               if isinstance(l, dict) and l.get('id') and not l.get('source')]
        got = sp.receipt_spent(r, ids, item.get('spent_seen') or [])
        total = item.setdefault('spent', {})
        for k, v in got['spent'].items():
            total[k] = total.get(k, 0) + v
        for k, why in got['unknown'].items():
            item.setdefault('spent_unknown', {}).setdefault(k, []).append('{}：{}'.format(ins['id'], why))
        if got['events']:
            item['spent_seen'] = (item.get('spent_seen') or []) + got['events']
        return got['spent']

    def observe(self, ins, r, item):
        """有委托的事项：记下这次执行、累计用量，再由监督工具判断是否收回执行权。"""
        if not isinstance(item.get('delegation'), dict):
            return
        s = self.s
        spent = self.account(ins, r, item)
        entry = dict(kind='execute', step=ins['id'], point=self.point(), batch=digest(ins['batch']),
                     start=r.get('start'), snapshot=s['snapshot'], events=list(r.get('events') or []), spent=spent,
                     metrics=None, contingency=item.pop('contingency', None),
                     pending=r.get('pending'), random=r.get('random'))
        item['track'] = (item.get('track', []) + [entry])[-30:]
        receipt = {k: r[k] for k in ('status', 'start', 'snapshot', 'events', 'pending', 'more', 'spent', 'random')
                   if k in r}
        v = self.oversee('after', item, receipt=receipt)
        if not v:
            return
        entry['metrics'] = v.get('metrics')
        if item['status'] != 'done':
            self.recall(item, v, ins['batch'], 'after', ins['id'])

    def takeover(self, r):
        """玩家主动接管。不是某条指令的答复，随时可以提出。

        r 为 {reason, scope, token}。scope 缺省 all，即整局交玩家；也可给事项 id 的列表，只收回这些事项。
        正在办理的执行、推进和恢复不打断，等回执入账后生效；尚未提交的已授权批次一律收回。
        正在等待的模型调用直接作废，不记决策账、不扣预算。
        """
        need(self.s, '尚未建立对局')
        r = dict(r)
        with self.tx():
            s = self.s
            self.authorize(r)
            extra = sorted(set(r) - {'reason', 'scope'})
            need(not extra, '接管不接受这些字段：' + '、'.join(extra))
            need(isinstance(r.get('reason'), str) and r['reason'].strip(), '接管须写明 reason')
            scope = r.get('scope', 'all')
            need(scope == 'all' or isinstance(scope, list) and scope and
                 all(isinstance(k, str) and k in s['items'] for k in scope), 'scope 取 all 或已有事项 id 的列表')
            ins = s['open']
            need(not (ins and ins.get('choice') == 'confirm'), '有待玩家确认的结果，先答复')
            need(not s.get('control'), '玩家已持有控制权')
            running = bool(ins) and ins['kind'] in ('EXECUTE', 'ADVANCE', 'RECOVER')
            dropped, held = None, []
            if scope == 'all':
                for i in s['items'].values():
                    if i.get('cleared') and i.get('batch') is not None and not (running and ins.get('item') == i['id']):
                        i['suspended'] = digest(i['batch'])
                        i.update(cleared=False, batch=None)
                        held.append(i['id'])
                s['control'] = dict(holder='player', by='player', reason=r['reason'], since=self.point(),
                                    snapshot=s['snapshot'], after=ins['id'] if running else None, suspended=held)
                if ins and not running:
                    dropped, s['open'] = ins['id'], None
            else:
                for k in scope:
                    i = s['items'][k]
                    need(i['status'] in OPEN_ITEM + ('waiting',), '事项 ' + k + ' 已经结束')
                    mine = bool(ins) and k in (ins.get('item'), ins.get('focus'), ins.get('key'))
                    i['recalled'] = dict(by='player', reason=r['reason'], at=self.point())
                    if k in s['asked']:
                        s['asked'].remove(k)
                    if mine and running:
                        continue
                    if i.get('batch') is not None:
                        i['suspended'] = digest(i['batch'])
                        held.append(k)
                    i.update(status='blocked', cleared=False, batch=None)
                    i.pop('sup_wake', None)
                    if mine:
                        dropped, s['open'] = ins['id'], None
            self.count('player')
            after = ins['id'] if running else None
            self.save('takeover', dict(reason=r['reason'], scope=scope, dropped=dropped, after=after, suspended=held))
        out = self.status()
        out.update(dropped=dropped, after=after, suspended=held)
        return out

    def drafts(self):
        """还没有落子而已经定下的东西：在办的执行、冻结的批次、已授权的批次、待落实的答复。手工改盘面会使它们失去读点。"""
        s = self.s
        o, out = s['open'], []
        if o and o['kind'] in ('EXECUTE', 'ADVANCE', 'RECOVER'):
            out.append(dict(kind='open', id=o['id'], item=o.get('item'), by=o.get('by')))
        if s['frozen']:
            out.append(dict(kind='frozen', id=s['frozen']['instruction']['id'], item=s['frozen']['instruction'].get('item')))
        out += [dict(kind='batch', id=None, item=k) for k, i in sorted(s['items'].items())
                if i['status'] in OPEN_ITEM + ('waiting',) and self.approved(i) and not any(x['item'] == k for x in out)]
        if s['answer']:
            out.append(dict(kind='answer', id=None, item=None))
        return out

    def rebase(self, r):
        """盘面在写入入口之外被改动、已登记为执行账的手工段后，把本席移到新盘面。由受信任的宿主调用，模型不经手。

        r 为 {segment, start, snapshot, clock, pending: keep|done, void, why}。clock 是新盘面的回合、节点和先手。
        void 表示用户明说以当前盘面为准：未落的批次（见 drafts）撤回并记为 superseded，要按新盘面重新决定；不给而有未落的就拒绝。
        进行中的模型调用和等待作废，不记决策账。之后重走起点检查。已入账的事件、已花的预算和决策账保持原值。
        重复调用不再改动。"""
        with self.tx():
            s = self.s
            if (s.get('manual') or {}).get('segment') == r['segment']:
                return dict(done=False, voided=[])
            need(not s['confirm'], '有待玩家确认的结果，先答复')
            need(not s.get('control'), '玩家已持有控制权，用交回（handback）带上新盘面')
            need(s['snapshot'] in (r['start'], r['snapshot']), '本席不在改动前的盘面上，先补同步')
            left = self.drafts()
            need(r.get('void') or not left, '有未落的批次或决定，须明说作废')
            for x in left:
                item = s['items'].get(x['item']) if x['item'] else None
                if item and item.get('batch') is not None:
                    self.fail(item, item['batch'], 'superseded', reasons=[r['why']])
                    if item.get('question'):
                        self.ledger.revoke(item['question'], [r['why']], step='manual:{}'.format(r['segment']))
                    item.update(cleared=False, batch=None,
                                evidence=item.get('evidence', []) + ['manual:{}'.format(r['segment'])])
                elif x['kind'] == 'answer' and s['answer'].get('question'):
                    self.ledger.revoke(s['answer']['question'], [r['why']], step='manual:{}'.format(r['segment']))
            gone = {x['id'] for x in left if x['kind'] in ('open', 'frozen')}
            for kind, body in self.db.execute("select kind,body from journal where kind='instruction' order by n").fetchall():
                body = json.loads(body)         # 核过它的 RECOVER 一并了结
                if body['kind'] == 'RECOVER' and body['frozen']['instruction']['id'] in gone:
                    gone.add(body['id'])
            s.update(answer=None, frozen=None, open=None)
            for k in sorted(gone):              # 没有落子就作废：按拒绝入账，等它结果的局部请求据此了结
                self.save('report', dict(id=k, status='rejected', start=r['start'], defects=[r['why']], why=r['why'],
                                         verified_by='execlog.manual'))
            old, new = s['clock'], dict(r['clock'])
            if r['pending'] == 'done':
                s['pending'] = None
            for i in s['items'].values():       # 走过的环节不再补办
                w = i.get('sop')
                if i['status'] in OPEN_ITEM + ('waiting',) and w and (new['turn'] > old['turn'] or w[1] < new['sop']):
                    i['status'] = 'expired'
            if new.get('first') is not None:
                initiative.check(s.get('initiative'), new['turn'], new['first'])
            s.update(snapshot=r['snapshot'], clock=new, validated=False,
                     manual=dict(segment=r['segment'], start=r['start'], snapshot=r['snapshot']))
            if str(s['stopped'] or '').startswith(('起点校验未通过', '批次无法恢复')):
                s['stopped'] = None
            self.save('manual', dict(r, voided=left, was=old))
        return dict(done=True, voided=left)

    def recheck_start(self, why):
        """只因起点检查没通过而停下的，重新检查一次。别的停点不动。"""
        if str(self.s['stopped'] or '').startswith('起点校验未通过'):
            with self.tx():
                s = self.s
                if s['open'] and s['open']['kind'] == 'STOP':
                    s['open'] = None
                s.update(stopped=None, validated=False)
                self.save('recheck', dict(why=why))

    def supervision(self):
        """监督状态回报。把现在停在哪里分成四类：takeover 接管、wait 等待、blocked 阻塞、escalate 向上反馈。

        每一项写明范围、对象、由谁处理、原因和恢复方式。只读，不改状态。
        """
        s = self.s
        need(s, '尚未建立对局')
        rows = []

        def add(state, scope, key, holder, reason, resume):
            rows.append(dict(state=state, scope=scope, key=key, holder=holder, reason=reason, resume=resume))
        c = s.get('control')
        if c:
            add('takeover', 'game', None, 'player', c['reason'],
                '当前执行的回执入账后生效' if c.get('after') and s['open'] and s['open']['id'] == c['after']
                else '玩家答复 WAIT control，报 handback 为 true')
        if s['stopped']:
            benign = str(s['stopped']).startswith(WAITING_STOPS)
            add('wait' if benign else 'blocked', 'game', None, 'player', s['stopped'], 'STOP 报 continue 为 true')
        if s['frozen']:
            add('blocked', 'batch', s['frozen']['instruction']['id'], 'executor', s['frozen']['why'],
                'RECOVER：核同一批次和原骰后给回执')
        if s['confirm']:
            add('wait', 'confirm', s['confirm']['instruction']['id'], 'player', '结果待玩家确认',
                'WAIT confirm 报 approve')
        p = s['pending']
        if p and p.get('choice') == 'ruling':
            add('escalate', 'pending', p.get('escalation'), p['actor'], str(p.get('request', {}).get('gap', '')),
                '有权方答复 decision 和 text')
        elif p:
            add('wait', 'pending', p['choice'], p['actor'], '结算链上的待决选择', '有权方给出 decision')
        o = s['open']
        if o and o['kind'] == 'WAIT' and o.get('choice') == 'segment':
            add('wait', 'segment', None, o['to'], o['reason'], '对方回档或提出待决')
        raised = set()
        for e in s['escalations'].values():
            if e['status'] == 'open':
                raised.add(e['source'])
                add('escalate', 'plan' if e['source'] in s['plans'] else 'item', e['source'], e['to'],
                    str(e['request'].get('gap', '')), '上级答复后以 ruling:' + e['id'] + ' 唤醒')
        for k, plan in s['plans'].items():
            if plan['status'] == 'hold' and k not in raised:
                add('wait', 'plan', k, s['authors'].get(level_of(k), 'model'), str(plan.get('held') or ''),
                    '相关事实变化、上级新版本或玩家答复')
        for k, i in s['items'].items():
            sup = i.get('supervision') or {}
            if i.get('recalled'):
                add('takeover', 'item', k, 'player', i['recalled'].get('reason', ''), 'WAIT unresolved：给 batch、proceed 或交回')
            elif k in raised:
                continue
            elif i['status'] == 'waiting':
                add('wait', 'item', k, sup.get('to') or 'self', '；'.join(sup.get('reasons') or []),
                    dict(i['sup_wake']) if i.get('sup_wake') else '上级答复或相关事实变化')
            elif i['status'] == 'blocked':
                add('blocked', 'item', k, 'self', str(i.get('held') or ''),
                    dict(i['sup_wake']) if i.get('sup_wake') else '新依据、追加预算，或在节点末登记结局')
            elif i['status'] in ('ready', 'active') and sup.get('id') in i.get('evidence', []):
                add('takeover', 'item', k, i.get('level', 'L0'), '；'.join(sup.get('reasons') or []),
                    '本层带着监督结论重新决定')
        state = next((x for x in ('takeover', 'blocked', 'escalate', 'wait') if any(r['state'] == x for r in rows)),
                     'running')
        return dict(state=state, entries=rows, recalls=dict(s.get('recalls') or {}),
                    counts={x: sum(r['state'] == x for r in rows) for x in ('takeover', 'wait', 'blocked', 'escalate')})

    # 执行回执 -------------------------------------------------------------
    def freeze(self, ins, r, why):
        self.s['frozen'] = dict(instruction=ins, receipt=r, why=why)

    def batch_sha(self, ins):
        return digest(ins['batch']) if ins.get('mode') == 'batch' else None

    def receive(self, ins, r):
        """收执行回执。先定来源，再逐项核对。任何一项不符都按结果未确认冻结。"""
        s = self.s
        need(r.get('status') in ('confirmed', 'unclear', 'rejected', 'retry'),
             '回执 status 取 confirmed、unclear、rejected、retry')
        tool = self.tool('receipt')
        r.pop('turn_weather',None)
        if ins.get('weather') and not tool:
            return self.freeze(ins,r,'天气需要原生回执核验器')
        if tool:
            try:
                v = self.call(tool, dict(instruction=ins, receipt=r, snapshot=s['snapshot']))
                need(isinstance(v, dict) and v.get('status') in ('confirmed', 'unclear', 'rejected', 'retry'),
                     '回执核验器输出无效')
            except (ValueError, KeyError, OSError, subprocess.SubprocessError) as e:
                return self.freeze(ins, r, '回执核验器未通过：' + str(e))
            # 核验器没有返回的字段不能由上报方补齐，尤其是事件、支出和盘面指纹。
            for field in RECEIPT:
                if field not in v:
                    r.pop(field,None)
            r.update(v)
            r['verified_by'] = v.get('by', 'tool:receipt')
        elif ins.get('by') == 'player':
            r['verified_by'] = 'player'
        elif r['status'] == 'confirmed':
            s['confirm'] = dict(kind='receipt', instruction=ins, report=r)
            return
        self.settle(ins, r)

    def strict(self, ins, r):
        s = self.s
        bad = []
        if s['snapshot'] is not None and r.get('start') != s['snapshot']:
            bad.append('起点指纹缺失或与当前盘面不符')
        if r['status'] == 'rejected':
            if r.get('snapshot') not in (None, s['snapshot']):
                bad.append('声称未提交，却给出了不同的终点盘面')
            return bad
        if not isinstance(r.get('snapshot'), str) or not r['snapshot']:
            bad.append('缺终点盘面指纹')
        want = self.batch_sha(ins)
        if want and r.get('verified_by') != 'player' and r.get('batch_sha') != want:
            bad.append('回执没有证明执行的是已授权的那一批')
        ev = r.get('events', [])
        if not isinstance(ev, list) or len(set(ev)) != len(ev) or not all(isinstance(e, str) and e for e in ev):
            bad.append('事件号须为不重复的字符串')
        elif set(ev) & set(s['seen_events']):
            bad.append('事件号与已入账的重复：' + '、'.join(sorted(set(ev) & set(s['seen_events']))))
        if ins['kind'] == 'ADVANCE':
            got = r.get('clock', ins['to'])
            if (got.get('turn', ins['to']['turn']), got.get('sop')) != (ins['to']['turn'], ins['to']['sop']):
                bad.append('推进后的时点与时序不符')
        return bad

    def settle(self, ins, r):
        s = self.s
        st = r['status']
        if st == 'unclear':
            return self.freeze(ins, r, r.get('why', '结果未确认'))
        if st == 'retry':
            key = self.batch_sha(ins) or ins['kind']
            s['retries'][key] = s['retries'].get(key, 0) + 1
            if s['retries'][key] > 2:
                self.freeze(ins, r, '同一批次已重试两次仍未完成')
            return
        bad = self.strict(ins, r)
        if bad:
            return self.freeze(ins, r, '；'.join(bad))
        if ins['kind'] == 'ADVANCE':
            if st == 'rejected':
                return self.freeze(ins, r, '推进被拒绝')
            for i in s['items'].values():
                if i['id'] in ins['lapsed'] and i['status'] in OPEN_ITEM:
                    i['status'] = 'expired'
            s['clock'] = dict(ins['to'])
            self.apply(self.facts_of(r))
            return
        if ins.get('weather'):
            w = r.get('turn_weather') or {}
            turn = s['clock']['turn']
            action = ins['batch'][0]
            if (st!='confirmed' or w.get('turn')!=turn or w.get('event_id')!=action['event']
                    or r.get('events')!=[action['event']] or w.get('table_sha')!=action['weather_sha']
                    or str(turn) in s.get('turn_weather',{}) or not w.get('zones')
                    or len(w.get('dice',[]))!=action['count']
                    or any(type(d)!=int or not 1<=d<=6 for d in w['dice'])):
                return self.freeze(ins,r,'天气未确认或与当前回合不符')
            s.setdefault('turn_weather',{})[str(turn)] = w
            self.apply(self.facts_of(r))
            return
        item = s['items'].get(ins.get('item')) if ins.get('item') else None
        if st == 'rejected':
            return self.refuse(ins, r, item)
        if ins['mode'] == 'resume':
            s['answer'] = None
            s['pending'] = None
        self.apply(self.facts_of(r))
        if item:
            if r.get('more'):
                item.update(cleared=False, batch=None, status='active')
            else:
                item['status'] = 'done'
            if ins['mode'] == 'batch':
                self.observe(ins, r, item)

    def facts_of(self, r):
        return {k: r[k] for k in ('snapshot', 'pending', 'first', 'facts', 'invalidate', 'events') if k in r}

    def refuse(self, ins, r, item):
        """执行器拒绝：撤回决策账里的结论，记下这一批，之后不得原样再交执行。"""
        s = self.s
        found = self.defects(r) or ['defect:' + digest(['rejected', ins.get('batch'), ins.get('answer'), s['snapshot']])]
        reasons = r.get('defects') or [r.get('why') or '执行器拒绝，未说明原因']
        if item:
            self.fail(item, ins['batch'], 'rejected', reasons=reasons)
            if item.get('question'):
                self.ledger.revoke(item['question'], reasons, step=ins['id'])
            item.update(cleared=False, batch=None,
                        evidence=item.get('evidence', []) + [d for d in found if d not in item.get('evidence', [])])
            return
        a, p = s['answer'], s['pending']
        if a and a['source'] in ('model', 'reuse', 'default'):
            p.setdefault('rejected', []).append(digest(a['decision']))
            if a.get('question'):
                self.ledger.revoke(a['question'], reasons, step=ins['id'])
            p['evidence'] = p.get('evidence', []) + [d for d in found if d not in p.get('evidence', [])]
            s['answer'] = None
            return
        self.freeze(ins, r, '有权方的决定未能落实')

    def on_execute(self, ins, r):
        self.receive(ins, r)

    def on_advance(self, ins, r):
        self.receive(ins, r)

    def on_recover(self, ins, r):
        s = self.s
        frozen = s['frozen']
        s['frozen'] = None
        if r.get('status') == 'unclear':
            s['stopped'] = '批次无法恢复，需人工核对：' + str(r.get('why', frozen['why']))
            return
        self.receive(frozen['instruction'], r)
        if s['frozen']:
            s['stopped'] = '恢复后仍不一致：' + s['frozen']['why']
        elif s['confirm'] is None and r.get('revalidate', True):
            s['validated'] = False
