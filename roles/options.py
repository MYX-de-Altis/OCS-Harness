"""可选规则（选用规则）：默认不考虑，用户声明启用后才生效。

本局已启用的可选规则只有两个来源：
  startup  启动交接包 Package.rules()['options']，且包里注明由用户确认（rules()['options_by'] == 'user'）。没有这个标注的
           清单（模型读剧本书得来，或来自 structured/ 文件）不算启用，由 candidates 列为候选，待用户声明
  user     推演中用户声明：declare_option 写进 play.json 的 events（kind=option_declared），整局有效，换角色不作废

胜利条件用 check.option 写明所需的可选规则名（与已启用的名称逐字相同才算）。没有启用时该项不计分、不触发快速胜利、
不参与停点判断，也不因资料不全而待核；略过的项连同规则名列在 skipped，不悄悄丢。

每条规则影响哪些领域（affects）：规则名在 vassal/rules/options43.json 里的以该表为准；不在表里的由用户在声明时给出，
也可以事后再声明一次补上或更正（kind=option_affects，以最后一次为准）。两者都没有就是未知，由各领域的执行层保守处理：
地面战斗拒绝并要求用户声明影响领域（vassal/ground_combat.blocking），其他领域不拦。

  enabled(project, pkg, play)              [{option, by: startup|user, ref}]
  domains(project, pkg, play)              enabled 的每一行另带 {rules, affects, basis: catalog|user|unknown, affects_ref}
  in_domain(project, domain, pkg, play)    {enabled: 影响该领域的, unknown: 影响领域未知的}
  candidates(project, pkg, play)           [{option, source, why}] 启动包里列着、但未经用户确认也未声明的
  select(victory, options, certified)      略过未启用的项，条文序号不变
  convert(victory, sides, scenario, ...)   select 之后交 vassal.victory_table.convert，另带 skipped
  score_table(pkg, certified)              本局 SETTLE 计分表（按已启用的可选规则），可直接喂 host_adapter.settlement.Settlement
  declare_option(project, source, option)  登记用户声明，重编派发记录里的快速胜利资料，列出需要补齐的记忆与计划
Python 3.6+。
"""
import copy
from pathlib import Path

from vassal import option_catalog, victory_table

from .limits import digest, need

KIND = 'option_declared'
AFFECTS_KIND = 'option_affects'
USER = ('user', 'player')


def text(x):
    return isinstance(x, str) and bool(x.strip())


# 已启用清单 -------------------------------------------------------------------
def confirmed(pkg):
    """启动包的可选规则清单是否由用户确认。启动阶段在用户确认后写 options_by='user'；没有这个标注的包（含旧包）一律不算。"""
    return pkg.rules().get('options_by') == 'user'


def enabled(project, pkg=None, play=None):
    """本局已启用的可选规则（只读）。还没有 play.json（未选角色）时只有启动成果里经用户确认的。"""
    from roles import state
    if pkg is None:
        pkg = state.Package.open(project)
    rows = [dict(option=o, by='startup', ref='startup:' + str(pkg.ref()['id'])) 
            for o in (pkg.rules().get('options') or [] if confirmed(pkg) else [])]
    if play is None and state.play_path(project).is_file():
        play = state.read_state(project)
    for e in (play or {}).get('events') or []:
        if isinstance(e, dict) and e.get('kind') == KIND and e['option'] not in [r['option'] for r in rows]:
            rows.append(dict(option=e['option'], by='user', ref=e['id']))
    return rows


def affects_of(play):
    """用户声明过的影响领域 {规则名: (affects, 事件 id)}，以最后一次为准。"""
    out = {}
    for e in (play or {}).get('events') or []:
        if isinstance(e, dict) and e.get('kind') in (KIND, AFFECTS_KIND) and e.get('affects'):
            out[e['option']] = (list(e['affects']), e.get('id'))
    return out


def describe(option, given=None):
    """一条规则的影响领域与依据。given 为 affects_of 的一项。目录里有的以目录为准；都没有时 affects 为 None（未知）。"""
    rules = copy.deepcopy(option_catalog.lookup(option))
    if rules:
        return dict(rules=rules, basis='catalog', affects=sorted(set(d for r in rules for d in r['affects'])), affects_ref=None)
    affects, ref = given or (None, None)
    return dict(rules=[], basis='user' if affects else 'unknown', affects=affects, affects_ref=ref)


def domains(project, pkg=None, play=None):
    """已启用的可选规则连同影响领域（只读）。"""
    from roles import state
    if play is None and state.play_path(project).is_file():
        play = state.read_state(project)
    given = affects_of(play)
    return [dict(r, **describe(r['option'], given.get(r['option']))) for r in enabled(project, pkg, play)]


def in_domain(project, domain, pkg=None, play=None):
    """按领域取已启用的可选规则。unknown 是影响领域未知的，执行层不能当作与本领域无关。"""
    need(domain in option_catalog.domains(), '没有这个影响领域：{}'.format(domain), 'bad_affects')
    rows = domains(project, pkg, play)
    return dict(enabled=[r for r in rows if domain in (r['affects'] or [])],
                unknown=[r for r in rows if r['basis'] == 'unknown'])


def candidates(project, pkg=None, play=None):
    """启动包里列着、但未经用户确认、也没有声明过的可选规则（只读）。只供提示用户，不参与任何结算。"""
    from roles import state
    if pkg is None:
        pkg = state.Package.open(project)
    on, rules = names(enabled(project, pkg, play)), pkg.rules()
    rows = rules.get('options_candidates')      # 启动时列出的全部候选及来源；用户只启用一部分时 options 里已没有其余的
    if rows is None:                            # 旧包没有这一项：未经确认的 options 就是候选
        source = pkg.summary()['data']['victory']['source']
        rows = [dict(option=o, source=source) for o in rules.get('options') or []]
    return [dict(option=r['option'], source=r.get('source'), why='启动包列有这条可选规则，但没有用户确认，未启用；待用户声明')
            for r in rows if r['option'] not in on]


def names(rows):
    return [r['option'] for r in rows]


# 胜利条件的取舍 -----------------------------------------------------------------
def select(victory, options=None, certified=None):
    """把未启用可选规则的条件项换成不计分的 note，条文序号与项编号（c4、c4.2）不变。只读，返回：
    victory、certified（换过的副本；核定表的条文指纹随之更新，原本就不符的照样不符）、
    skipped [{id, condition, option, kind, at, text, source, why}]、invalid（check.option 写法无效的项，须待核）。"""
    on = set(options or [])
    victory = copy.deepcopy(victory or {})
    certified = copy.deepcopy(certified)
    conds = list(victory.get('conditions') or [])
    match = bool(certified) and certified.get('victory_sha') == victory_table.conditions_sha(victory)
    used = victory_table._certified(certified, victory, [])[0]          # 被采用的核定项优先于条文自带的 check
    skipped, invalid = [], []
    for n, c in enumerate(conds, 1):
        src = used[n] if n in used else c.get('check')
        rows = victory_table._clauses(src)
        if rows is None:
            continue
        for k, cl in enumerate(rows):
            opt = cl.get('option')
            if opt is None or (text(opt) and opt in on):
                continue
            row = dict(id='c{}'.format(n) if len(rows) == 1 else 'c{}.{}'.format(n, k + 1), condition=n, option=opt,
                       kind=cl.get('kind'), at=cl.get('at'), text=c.get('text'), source=c.get('source'))
            if text(opt):
                row['why'] = '可选规则 {} 未启用（默认不考虑，用户声明后才生效）'.format(opt)
                skipped.append(row)
            else:
                row['why'] = 'check.option 须为选用规则名'
                invalid.append(row)
            rows[k] = dict(kind='note', why=row['why'], at=cl.get('at'), skipped=text(opt))
        new = rows[0] if isinstance(src, dict) else rows
        if n in used:
            next(e for e in certified['entries'] if e.get('condition') == n and e.get('text') == c.get('text'))['check'] = new
        else:
            c['check'] = new
    if match:
        certified['victory_sha'] = victory_table.conditions_sha(victory)
    return dict(victory=victory, certified=certified, skipped=skipped, invalid=invalid)


def convert(victory, sides, scenario, options=None, certified=None, **kw):
    """select 之后转计分表。返回 (table, chosen)：table 同 victory_table.convert，另带 skipped，出处里的条文指纹仍是原条文的。"""
    chosen = select(victory, options, certified)
    table = victory_table.convert(chosen['victory'], sides, scenario, certified=chosen['certified'], **kw)
    table['skipped'] = chosen['skipped']
    if chosen['invalid']:
        table['pending'] += [dict(condition=x['condition'], text=x['text'], source=x['source'], why=x['why'])
                             for x in chosen['invalid']]
        table.update(status='pending', scenario=None)
    if table['scenario']:
        table['scenario']['source']['victory_sha'] = victory_table.conditions_sha(victory or {})
    return table, chosen


def score_table(pkg, certified=None, options=None):
    """本局的 SETTLE 计分表。options 省略时取本局已启用的（启动成果与用户声明）。用法：
    t = score_table(pkg); Settlement(t['scenario'], pkg.binding()['rules_rev'], observe, t['pending'], t['provenance'])"""
    on = names(enabled(pkg.root, pkg)) if options is None else options
    return convert(pkg.victory(), pkg.sides(), pkg.binding()['scenario_id'], on, certified,
                   book=pkg.rules().get('scenario_book'), data_source=pkg.summary()['data']['victory']['source'],
                   start=pkg.start())[0]


# 声明 -----------------------------------------------------------------------
def user_source(play, source):
    """声明只收用户来源：'user' / 'player'，或宿主绑定的 {kind: 'user', game_id?, ...}。会话 caller（主会话、协调者、
    席位、子任务）和模型都不能代为声明。"""
    src = dict(kind=source) if isinstance(source, str) else source
    need(isinstance(src, dict) and src.get('kind') in USER, '可选规则只能由用户声明启用（source 须为 user）', 'need_player')
    need(src.get('game_id') in (None, play['game_id']), '这份声明不属于本局', 'wrong_game')
    return copy.deepcopy(src)


def canonical(option, conds, on):
    """只差大小写或空白时取资料里的写法；资料里没有的照用户原文登记。"""
    fold = lambda x: ' '.join(x.split()).casefold()
    known = list(on) + [x['option'] for x in conds]
    return next((k for k in known if fold(k) == fold(option)), ' '.join(option.split()))


def affects_arg(affects):
    """核对用户给的影响领域。名称须在表内：写错的领域名若照收，会被当成“不影响地面战斗”。"""
    if affects is None:
        return None
    rows = [affects] if isinstance(affects, str) else affects
    known = option_catalog.domains()
    need(isinstance(rows, (list, tuple)) and rows and all(isinstance(x, str) and x in known for x in rows),
         'affects 须是影响领域名称的非空列表，可用：' + '、'.join(known), 'bad_affects')
    return sorted(set(rows))


def effect_of(name, conditions, given=None, asked=None):
    """如实说明这条规则在执行层的现状（不改任何行为）。implemented 只认规则目录登记的已实现领域，以及已用 check.option
    标记、随声明生效的胜利条文；其余领域只是登记。blocks_ground_combat：all / fort（只对工事格）/ None。"""
    d = describe(name, given)
    rules = d['rules'] or [dict(affects=d['affects'] or [])]
    open_ = set(x for r in rules for x in option_catalog.unimplemented(r))      # 组编号：有一条子项没实现就算没实现
    if conditions:
        open_.discard('victory')
    done = (set(d['affects'] or []) | ({'victory'} if conditions else set())) - open_
    kinds = [option_catalog.blocks(r) for r in rules]
    block = 'all' if d['basis'] == 'unknown' or 'all' in kinds else 'fort' if 'fort' in kinds else None
    if d['basis'] == 'unknown':
        state, out = 'unknown', [option_catalog.unknown_text(name)]
        out.append('胜利条件部分已生效，其余效果只登记，执行层尚未实现' if done else '这条规则目前只登记，执行层尚未实现其效果')
    elif not open_:
        state, out = 'implemented', ['可选规则 {} 影响的领域（{}）已由程序处理'.format(name, '、'.join(sorted(done)))]
    else:
        state = 'partial' if done else 'registered'
        out = ['可选规则 {} {}：{}'.format(name, '只有一部分生效，执行层尚未实现的领域' if done else
                                     '目前只登记，执行层尚未实现其效果，影响领域', '、'.join(sorted(open_)))]
        out.append({'all': '实现之前，普通战斗与突袭等地面战斗会被拒绝', 'fort': '实现之前，对工事格的地面战斗会被拒绝',
                    None: '相关行动仍按没有这条规则结算'}[block])
    ignored = asked if asked and d['basis'] == 'catalog' and set(asked) != set(d['affects']) else None
    if ignored:
        out.append('影响领域以规则目录为准，未采用所给的 {}'.format('、'.join(ignored)))
    return dict(state=state, basis=d['basis'], affects=d['affects'], implemented=sorted(done), unimplemented=sorted(open_),
                blocks_ground_combat=block, ignored=ignored, text='；'.join(out))


def declare_option(project, source, option, point=None, certified=None, reason=None, affects=None):
    """登记用户声明启用的一条可选规则（整局有效，重复声明不重写），并给出补齐清单。

    point：声明时的读点 {clock, event_seq}，只作记录；certified：本局用的人工核定计分表（用了才给）。
    观察者派发记录里已存的快速胜利资料在同一次提交里换成新编的，下一次停点核对即生效。那份资料不是按本局交接包编出来的
    （宿主自备，或核定表没给）时不替换，victory.run='host_spec'，由宿主重编。
    affects：这条规则影响的领域（option_catalog.domains() 里的名称，如 ['victory']），随事件保存。规则目录里有的以目录为准，
    所给的不采用；目录里没有又不给时为未知，地面战斗暂被拒绝，用户带 affects 再声明一次即可补上或更正（status=amended）。
    不回溯：已结算的回合不重新计分，已过的核验节点不补判，已判定的胜负不改。
    返回 {status: declared|amended|exists, option, by, declared, enabled, effective, effect, victory, memory, manual}。
    effect 如实说明执行层是否已实现（见 effect_of），未全部实现时同一句话也列在 manual。只登记和列清单，
    不改任何一方的记忆库：memory 里的 patch 由宿主核对后经 memory/store.change 提交（过期就再调一次取新的）。"""
    from roles import state, termination
    play = state.read_state(project)
    src = user_source(play, source)
    need(text(option), '须给出可选规则名')
    affects = affects_arg(affects)
    pkg = state.Package.open(project, (play.get('startup') or {}).get('seal'))
    all_ = select(pkg.victory(), (), certified)['skipped']
    name = canonical(option, all_, names(enabled(project, pkg, play)))
    settled = settled_turns(project, play)
    spec_of = lambda on: termination.victory_spec_from_package(pkg, certified, on)
    keep = None if option_catalog.lookup(name) else affects      # 目录里有的以目录为准，不存所给的
    done = dict(status='exists')

    def make(cur):
        old = names(enabled(project, pkg, cur))
        new_, more = name not in old, bool(keep) and affects_of(cur).get(name, (None,))[0] != keep
        done['status'] = 'declared' if new_ else 'amended' if more else 'exists'
        if done['status'] == 'exists':
            return None
        act = termination.active_record(cur)
        need(act is None or act['outcome'] != 'rule_end', '规则已判终局，不能再启用可选规则', 'closed')
        p = point or {}
        ev = dict(option=name, by='user', affects=keep, source=src, reason=reason, epoch=cur['epoch'],
                  clock=copy.deepcopy(p.get('clock')), event_seq=p.get('event_seq'), settled=settled, at=state._now())
        if not new_:                                    # 已启用，只补或更正影响领域
            return dict(events=[dict(ev, id='option-affects-' + digest([name, keep, cur['revision']]), kind=AFFECTS_KIND)])
        patch = dict(events=[dict(ev, id='option-' + digest(name), kind=KIND)])
        d = cur.get('dispatch') or {}
        run = d.get('run') or {}
        done['run'] = 'none'
        if d.get('epoch') == cur['epoch'] and run.get('victory'):
            if run.get('victory_result'):
                done['run'] = 'decided'
            elif run['victory'].get('id') != spec_of(old)['id']:
                done['run'] = 'host_spec'
            else:
                done['run'] = 'updated'
                patch['dispatch'] = dict(d, run=dict(run, victory=spec_of(old + [name])))
        return patch
    change = 'option:declare:' + digest(name) if not keep else \
        'option:affects:' + digest([name, keep, play['revision']])                      # 同样的领域可以隔次再声明
    new = termination.commit(project, change, make)
    rows = enabled(project, pkg, new)
    row = next(r for r in rows if r['option'] == name)
    ev = termination.find(new, KIND, row['ref'])
    hit = [x for x in all_ if x['option'] == name]
    spec = spec_of(names(rows))
    run = (new.get('dispatch') or {}).get('run') or {}
    if 'run' not in done:                               # 早已启用：看现存资料是不是现行的
        mine = (new.get('dispatch') or {}).get('epoch') == new['epoch'] and run.get('victory')
        done['run'] = 'none' if not mine else 'decided' if run.get('victory_result') else \
            'current' if mine.get('id') == spec['id'] else 'host_spec'
    effect = effect_of(name, hit, affects_of(new).get(name), affects)
    return dict(status=done['status'], effect=effect,
                option=name, by=row['by'], declared=copy.deepcopy(ev), enabled=rows,
                effective=dict(since='next_check', settled=list((ev or {}).get('settled') or []),
                               text='自登记后的下一次核验起生效；已结算的回合和已过的核验节点不回溯'),
                victory=dict(conditions=[{k: x[k] for k in ('id', 'condition', 'kind', 'at', 'text', 'source')}
                                         for x in hit], spec=spec, run=done['run']),
                memory=memory_impact(project, new, name, hit, ev), manual=manual(name, hit, done['run'], effect))


def settled_turns(project, play):
    """本机代管各席已结算过的回合（任一席结算过即算，声明不回溯它们）。"""
    from roles import dispatch, termination
    facts = dispatch.seat_facts(project, termination.managed_sides(play))
    return sorted(set(t for f in facts.values() for t in f['settled']))


def memory_impact(project, play, name, conditions, declared=None):
    """各代管方记忆库里受这条可选规则影响的条目（只读）。只给 ID 和种类，不带内容，双方各列各的。

    记忆库没有“按规则条目查受影响记录”的接口。能准确指认的只有：M5 规则组合的 enabled_options（附可提交的补丁）、
    按 option 标记的规则卡、登记了该条款的行动（rule_topics）、写有胜利条文的 M4 战役；其余有效记录列在 unindexed，
    须人工复核，不冒充已判明。"""
    from roles import state, termination
    ws, control = state.session_modules()
    sess, out = ws.load(project), []
    for side in termination.managed_sides(play):
        if not ws.layout(Path(project).resolve(), sess, side)['run'].is_file():
            out.append(dict(side=side, state='unassembled', items=[], unindexed=[], plans=[], patch=None))
            continue
        with control.Seat(project, side, 'main') as seat:
            s = seat.open().s
            links, plans = dict(s.get('links') or {}), sorted(s.get('plans') or {})
        fact = state.memory_fact(sess, links, True)
        row = dict(side=side, state=fact['state'], items=[], unindexed=[], plans=plans, patch=None)
        out.append(row)
        if fact['state'] != 'ready':
            row['reason'] = fact['state']
            continue
        store = control.loop()[1].mem()[0]
        m = store.get(fact['path'])
        rec, rid = store.active(m), m['ruleset']
        opts = list(rec[rid]['data'].get('enabled_options') or [])
        if name not in opts:
            row['items'].append(dict(id=rid, kind='rules', need='enabled_options 补入 ' + name))
            row['patch'] = dict(
                expected_seq=m['seq'], source='option ' + ((declared or {}).get('id') or 'startup'),
                reason='启用可选规则 ' + name, player_decision='用户声明启用可选规则 ' + name,
                changes=[dict(id=rid, expect_rev=rec[rid]['rev'], data=dict(enabled_options=opts + [name]))])
        row['items'] += [dict(id=c['rule_id'], kind='card', need='M5 补齐后生效，核对条文') for c in m['cards']
                         if c.get('option') == name]
        for k in sorted(rec):
            r = rec[k]
            if r['kind'] == 'execution' and name in (r['data'].get('rule_topics') or []):
                row['items'].append(dict(id=k, kind=r['kind'], need='行动引用了该条款，复核'))
            elif r['kind'] == 'campaign' and conditions:
                row['items'].append(dict(id=k, kind=r['kind'], need='复核战役的胜利条件说明'))
            elif r['kind'] != 'rules':
                row['unindexed'].append(dict(id=k, kind=r['kind']))
    return out


def manual(name, conditions, run, effect=None):
    """程序补不了、须由人或宿主补齐的范围。"""
    out = ['规则条目 {}：没有按规则条目索引记忆与计划的接口，unindexed 与 plans 所列须人工复核'.format(name)]
    if effect and effect['state'] != 'implemented':
        out.insert(0, effect['text'])
    if conditions:
        out.append('胜利条件 {}：宿主调 host_adapter.runconfig.refresh_options(rt) 就地重建计分表（不调时下一次 SETTLE '
                   '开始时自动重建）；自备计分表的宿主须改用 score_table 重编，否则仍按旧条件计分'.format(
            '、'.join(x['id'] for x in conditions)))
    else:
        out.append('交接包的胜利条件没有标记这条可选规则：若它影响胜负，条文须补 check.option')
    if run == 'host_spec':
        out.append('派发记录里的快速胜利资料不是按本局交接包编出的，未替换：宿主须按现行可选规则重编')
    return out
