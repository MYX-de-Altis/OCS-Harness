"""启动阶段：进入推演循环之前，把“哪套棋、哪个剧本”以及所需的全部资料查清并记录。

一个项目一份 startup.json。和调度器一样，一次只给一条指令（next），外部做完后报回（report）。
本层不调用模型、不联网、不改模组和存档；找不到的资料由模型或玩家取来放进项目缓存后报回，本层只核对和登记。
全部步骤完成后封存，ready 才为真；会话装配和调度器建局只认 ready 的启动档案。Python 3.6+。
"""
import copy
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

from . import scan
from .scan import StartupError, need

HERE = Path(__file__).resolve().parent
SCHEMA = 'ocs-startup/1'
ANCHORS = 2      # 读图时每块切片至少报几个格的格心位置，用来对照模组格网与印刷格号
STEPS = ['game', 'scenario', 'rules.game', 'rules.scenario_book', 'module', 'setup',
         'data.victory', 'data.reinforcements', 'data.counters', 'data.map', 'data.board', 'pack', 'entry', 'options', 'memory']
TITLE = {'game': '哪套棋', 'scenario': '哪个剧本', 'rules.game': '专规', 'rules.scenario_book': '剧本书',
         'module': 'VASSAL 模组', 'setup': '初设存档', 'data.reinforcements': '增援表', 'data.victory': '胜利条件',
         'data.counters': '算子数据', 'data.map': '地图数据', 'data.board': '盘面读法', 'pack': '数据包目录',
         'entry': '入场时点', 'options': '可选规则',
         'memory': '录入记忆'}
# 可以从别的项目沿用的步骤，以及沿用的前提
ADOPT = {'rules.game': 'game', 'rules.scenario_book': 'game', 'module': 'game', 'data.counters': 'module',
         'data.map': 'module', 'setup': 'scenario', 'data.reinforcements': 'scenario', 'data.victory': 'scenario'}


def canon(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(x):
    return hashlib.sha256(canon(x).encode('utf8')).hexdigest()


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S')


def read(path):
    return json.loads(Path(path).read_text('utf8'))


def write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), 'utf8')
    os.replace(str(tmp), str(path))


def series(name):
    path = HERE / 'series' / (name + '.json')
    need(path.is_file(), '没有规则系列资料 ' + name + '，见 startup/series/')
    return read(path)


class Startup:
    def __init__(self, project):
        self.root = Path(project).resolve()
        self.file = self.root / 'startup.json'
        self.m = read(self.file) if self.file.is_file() else None

    # 基本读写 ------------------------------------------------------------
    def init(self, search=(), series_name='ocs', setup_generator=None):
        need(self.m is None, '这个项目已经有启动档案；每个项目只有一份')
        self.root.mkdir(parents=True, exist_ok=True)
        roots = [str(Path(p).resolve()) for p in search]
        series(series_name)
        self.m = dict(schema=SCHEMA, id='SU-' + hashlib.sha256((str(self.root) + now()).encode()).hexdigest()[:10],
                      created=now(), series=series_name, search=roots, seq=0, open=None, ready=False, seal=None,
                      steps={k: dict(status='pending') for k in STEPS}, log=[])
        if setup_generator:
            self.m['setup_generator'] = setup_generator
        self.save('init')
        return self.status()

    def save(self, what, detail=None):
        self.m['seq'] += 1
        self.m['log'].append(dict(seq=self.m['seq'], at=now(), what=what, detail=detail))
        self.m['log'] = self.m['log'][-200:]
        write(self.file, self.m)

    def loaded(self):
        need(self.m is not None, '项目还没有启动档案：先运行 init')
        need(self.m.get('schema') == SCHEMA, '启动档案版本不符')
        if not self.m['ready']:         # 档案建于某一步加入之前且尚未封存：补上这一步
            for k in STEPS:
                self.m['steps'].setdefault(k, dict(status='pending'))
        return self.m

    def order(self):
        """本档案的步骤，按顺序。已封存的旧档案里没有后来加入的步骤，照它封存时的样子算。"""
        return [k for k in STEPS if k in self.m['steps']]

    def step(self, name):
        return self.m['steps'][name]

    def done(self, name):
        return self.step(name)['status'] == 'done'

    def result(self, name):
        need(self.done(name), TITLE[name] + ' 尚未确定')
        return self.step(name)['result']

    def roots(self):
        return [self.root] + [Path(p) for p in self.m['search']]

    def cache(self, *parts):
        return self.root.joinpath('cache', *parts)

    def data(self, name):
        return self.root / 'data' / (name + '.json')

    def profile(self):
        return series(self.m['series'])

    def finish(self, name, result, by, note=None):
        st = self.step(name)
        st.update(status='done', result=result, by=by, at=now())
        st.pop('stage', None)
        if note:
            st['note'] = note
        self.m['open'] = None

    def file_entry(self, path, **extra):
        p = Path(path)
        need(p.is_file() and p.stat().st_size > 0, '文件不存在或为空：' + str(path))
        out = dict(path=str(p.resolve()), sha256=scan.sha(p), size=p.stat().st_size)
        out.update({k: v for k, v in extra.items() if v is not None})
        return out

    # 状态 ----------------------------------------------------------------
    def status(self):
        m = self.loaded()
        return dict(id=m['id'], project=str(self.root), ready=m['ready'], series=m['series'],
                    steps=[dict(step=k, title=TITLE[k], status=m['steps'][k]['status'], by=m['steps'][k].get('by'),
                                inherited=m['steps'][k].get('inherited'))
                           for k in self.order()],
                    open=m['open'] and dict(id=m['open']['id'], kind=m['open']['kind'], step=m['open']['step'],
                                            to=m['open']['to']))

    def issue(self, kind, step, to, **body):
        ins = dict(id='{}-{}-{}'.format(self.m['seq'] + 1, kind, step), kind=kind, step=step, title=TITLE[step],
                   to=to)
        ins.update(body)
        self.m['open'] = ins
        self.save('instruction', ins['id'])
        return ins

    def next(self):
        m = self.loaded()
        if m['open']:
            return m['open']
        if m['ready']:
            return dict(id='ready', kind='DONE', ready=True, startup=self.ref())
        for name in self.order():
            if not self.done(name):
                ins = getattr(self, 'do_' + name.replace('.', '_'))()
                if ins is not None:
                    return ins
        return self.next()

    def report(self, r):
        m = self.loaded()
        ins = m['open']
        need(ins and r.get('id') == ins['id'], '结果与当前指令不符：当前是 ' + (ins['id'] if ins else '无'))
        backup = copy.deepcopy(m)
        try:
            getattr(self, 'on_' + ins['step'].replace('.', '_'))(ins, r)
        except Exception:
            self.m = backup
            raise
        self.save('report', dict(id=ins['id'], step=ins['step']))
        return self.status()

    # 1、2 哪套棋、哪个剧本 --------------------------------------------------
    def do_game(self):
        found = []
        for p in scan.walk(self.roots(), ('.vmod',), depth=3, limit=300):
            try:
                found.append(scan.module_meta(p)['name'])
            except StartupError:
                pass
        return self.issue('ASK', 'game', 'player', ask='这次推演用哪套棋？',
                          reply={'game': '游戏名称'}, seen=sorted(set(found))[:40])

    def on_game(self, ins, r):
        g = r.get('game')
        g = dict(name=g) if isinstance(g, str) else dict(g or {})
        need(str(g.get('name') or '').strip(), '需给出游戏名称')
        g['name'] = g['name'].strip()
        self.finish('game', g, 'player')

    def do_scenario(self):
        return self.issue('ASK', 'scenario', 'player', ask='打哪个剧本？给出剧本编号或名称',
                          reply={'scenario': {'id': '剧本编号，可省', 'title': '剧本名称，可省'},
                                 'current': '从中途进入时，当前盘面存档的路径；从开局打就省略'},
                          game=self.result('game')['name'])

    def on_scenario(self, ins, r):
        s = r.get('scenario')
        s = dict(title=s) if isinstance(s, str) else dict(s or {})
        s = {k: str(v).strip() for k, v in s.items() if v not in (None, '')}
        need(s.get('id') or s.get('title'), '需给出剧本编号或名称')
        self.finish('scenario', s, 'player')
        if r.get('current'):
            self.use_current(r['current'])

    # 3、4 专规和剧本书 ------------------------------------------------------
    def documents(self, words):
        game = self.result('game')['name']
        rows = []
        for p in scan.walk(self.roots(), scan.DOCS):
            a = scan.score(p.name, game)
            b = max(scan.score(p.name, w) for w in words)
            if a or b:
                rows.append((a * 2 + b, str(p)))
        return [p for _, p in sorted(rows, key=lambda x: (-x[0], x[1]))[:15]]

    def locate(self, name, words, what):
        hints = [h for h in self.profile().get('sources', []) if what in h.get('for', [what])]
        body = dict(what=what, game=self.result('game')['name'], scenario=self.result('scenario'),
                    candidates=self.documents(words), into=str(self.cache('rules')), sources=hints,
                    reply={'path': '项目目录或缓存里的文件', 'url': '下载来源，本地已有可省', 'pages': '相关页码，可省'},
                    rule='先在 candidates 里确认；都不是就下载到 into 再报回。只登记确实是该资料的文件')
        if name == 'rules.scenario_book':
            body['reply']['same_as'] = 'rules.game（剧本就在专规里时）'
        return self.issue('LOCATE', name, 'model', **body)

    def located(self, name, r):
        if name == 'rules.scenario_book' and r.get('same_as') == 'rules.game':
            base = dict(self.result('rules.game'))
            base.update(same_as='rules.game', pages=r.get('pages'))
            return self.finish(name, base, 'model')
        need(r.get('path'), '需给出文件路径')
        p = Path(r['path'])
        need(scan.inside(p, self.roots()), '文件必须在项目目录或登记的查找目录之内')
        if r.get('url'):
            need(scan.inside(p, [self.cache()]), '下载的文件要放在项目缓存 cache/ 里')
        need(p.suffix.lower() in scan.DOCS, '不是文档文件：' + p.name)
        self.finish(name, self.file_entry(p, url=r.get('url'), pages=r.get('pages'), note=r.get('note')), 'model')

    def do_rules_game(self):
        return self.locate('rules.game', ['rules', 'rulebook', '专规', '规则'], '专规')

    def on_rules_game(self, ins, r):
        self.located('rules.game', r)

    def do_rules_scenario_book(self):
        return self.locate('rules.scenario_book', ['scenario', 'scenarios', '剧本', 'playbook'], '剧本书')

    def on_rules_scenario_book(self, ins, r):
        self.located('rules.scenario_book', r)

    # 5 模组 ----------------------------------------------------------------
    def module_entry(self, path, **extra):
        meta = scan.module_meta(path)
        out = self.file_entry(path, **extra)
        out.update(name=meta['name'], version=meta['version'], vassal=meta['vassal'],
                   matches_game=scan.score(meta['name'] + ' ' + Path(path).stem, self.result('game')['name']) >= 0.5)
        return out

    def do_module(self):
        st = self.step('module')
        stage = st.get('stage')
        game = self.result('game')['name']
        if stage is None:
            return self.issue('ASK', 'module', 'player', ask='模组文件在哪里？不想指定就回 skip，由工具在项目目录里找',
                              reply={'path': '.vmod 文件路径', 'skip': True}, game=game)
        found = []
        for p in scan.walk(self.roots(), ('.vmod',), depth=4, limit=500):
            try:
                meta = scan.module_meta(p)
            except StartupError:
                continue
            if scan.score(meta['name'] + ' ' + p.stem, game) >= 0.5:
                found.append(dict(path=str(p), name=meta['name'], version=meta['version']))
        if len(found) == 1 and stage == 'search':
            self.finish('module', self.module_entry(found[0]['path']), 'tool', '在查找目录里找到唯一匹配的模组')
            self.save('auto', 'module')
            return None
        if len(found) > 1:
            return self.issue('ASK', 'module', 'player', ask='找到多个可能的模组，用哪一个？', options=found,
                              reply={'path': 'options 之一'})
        hints = [h for h in self.profile().get('sources', []) if '模组' in h.get('for', [])]
        return self.issue('FETCH', 'module', 'model', what='模组', game=game, into=str(self.cache('modules')),
                          sources=hints, reply={'path': '下载到 into 里的 .vmod', 'url': '下载来源'},
                          rule='玩家没有指定，查找目录里也没有。从 VASSAL 官网模组库下载该游戏的模组到 into 后报回')

    def on_module(self, ins, r):
        st = self.step('module')
        if ins['kind'] == 'ASK' and r.get('skip') and not ins.get('options'):
            st['stage'] = 'search'
            self.m['open'] = None
            return
        need(r.get('path'), '需给出模组路径')
        p = Path(r['path'])
        if ins['kind'] == 'FETCH':
            need(r.get('url'), '下载的模组要给出来源')
            need(scan.inside(p, [self.cache()]), '下载的模组要放在项目缓存 cache/ 里')
        if ins.get('options'):
            need(str(p.resolve()) in [str(Path(o['path']).resolve()) for o in ins['options']], '请从 options 里选')
        entry = self.module_entry(p, url=r.get('url'))
        self.finish('module', entry, 'model' if ins['kind'] == 'FETCH' else 'player')

    def module_cache(self):
        mod = self.result('module')
        folder = self.cache('module', mod['sha256'][:12])
        return folder, scan.cache_module(mod['path'], folder)

    # 6 初设 ----------------------------------------------------------------
    def setup_matches(self, index):
        sc = self.result('scenario')
        hits = []
        for s in index['setups']:
            name = s['name'] + ' ' + Path(s['file']).stem
            by_id = bool(sc.get('id')) and re.search(r'(?<![\d.])' + re.escape(sc['id']) + r'(?![\d.])', name)
            by_title = bool(sc.get('title')) and scan.score(name, sc['title']) >= 0.99
            if by_id or by_title:
                hits.append(dict(s, by_id=bool(by_id), by_title=bool(by_title)))
        both = [h for h in hits if h['by_title'] and (h['by_id'] or not sc.get('id'))]
        return both if len(both) == 1 else hits

    def adopt_setup(self, source, path, by, **extra):
        pieces = scan.save_pieces(path)
        need(pieces, '初设存档里没有算子')
        entry = self.file_entry(path, source=source, pieces=len(pieces), **extra)
        self.finish('setup', entry, by)

    def do_setup(self):
        st = self.step('setup')
        now_at = self.m.get('current')
        if now_at:          # 中途入局：盘面就是玩家给的当前存档，不取剧本的预置初设
            need(Path(now_at['path']).is_file() and scan.sha(now_at['path']) == now_at['sha256'],
                 '当前盘面存档不见了或已变化，请重新登记：' + now_at['path'])
            self.adopt_setup('provided', now_at['path'], 'player')
            self.save('auto', 'setup')
            return None
        folder, index = self.module_cache()
        mod = self.result('module')
        if st.get('stage') == 'generate':
            return self.issue(
                'GENERATE', 'setup', 'model', scenario=self.result('scenario'),
                book=self.result('rules.scenario_book'), counters=str(folder / 'counters.json'),
                maps=str(folder / 'maps.json'), bases=index['setups'],
                reply={'plan': {'base': '作为底稿的预置初设文件名，或一份 .vsav 路径',
                                'clear_maps': ['先清空这些地图上的全部算子，可为空'],
                                'place': [{'piece': '算子槽名称', 'gpid': '同名多个时指定', 'map': '地图名',
                                           'location': '格号或区域名', 'count': 1, 'source': {'page': 0}}]}},
                rule='模组里没有这个剧本的初设。按剧本书列出每一枚算子放在哪里，由工具生成存档。'
                     '每一行写明出处页码，不得凭印象补')
        hits = self.setup_matches(index)
        if len(hits) == 1 and not st.get('asked'):
            path = scan.extract(mod['path'], hits[0]['file'], self.cache('setup', scan.safe(hits[0]['file'])))
            self.adopt_setup('module', path, 'tool', name=hits[0]['name'], member=hits[0]['file'])
            self.save('auto', 'setup')
            return None
        st['asked'] = True
        return self.issue('CHOOSE', 'setup', 'model', scenario=self.result('scenario'), setups=index['setups'],
                          likely=hits, book=self.result('rules.scenario_book'),
                          reply={'setup': 'setups 里的 file', 'none': True, 'vsav': '玩家提供的现成初设',
                                 'current': '玩家说这份 vsav 是中途的当前盘面时为 true，可省'},
                          rule='对照剧本书确认哪一个预置初设就是这个剧本。没有就回 none，转为按剧本书生成')

    def on_setup(self, ins, r):
        st = self.step('setup')
        mod = self.result('module')
        folder, index = self.module_cache()
        if ins['kind'] == 'GENERATE':
            from . import setup as generator
            plan = read(r['plan']) if isinstance(r.get('plan'), str) else r.get('plan')
            need(isinstance(plan, dict), '需给出初设方案 plan')
            out = generator.generate(self, plan, folder)
            self.adopt_setup('generated', out['path'], 'model', plan=out['plan'], base=out['base'],
                             placed=out['placed'], engine=out.get('engine'))
            return
        if r.get('none'):
            st['stage'] = 'generate'
            st['why_none'] = r.get('reason')
            self.m['open'] = None
            return
        if r.get('vsav'):
            p = Path(r['vsav'])
            need(scan.inside(p, self.roots()), '初设存档必须在项目目录或登记的查找目录之内')
            if r.get('current') is True:
                return self.use_current(r['vsav'])
            return self.adopt_setup('provided', p, 'player')
        hit = [s for s in index['setups'] if r.get('setup') in (s['file'], s['name'])]
        need(len(hit) == 1, '请给出 setups 里的一个 file')
        path = scan.extract(mod['path'], hit[0]['file'], self.cache('setup', scan.safe(hit[0]['file'])))
        self.adopt_setup('module', path, 'model', name=hit[0]['name'], member=hit[0]['file'])

    # 7 数据：先找结构化文本，没有再从模组缓存，读不出的交模型读 ------------------
    def structured(self, name):
        """玩家或其他项目提供的结构化文本：项目目录 structured/<名称>.json。"""
        p = self.root / 'structured' / (name + '.json')
        return read(p) if p.is_file() else None

    def cited(self, row, where):
        src = row.get('source') or {}
        need(src.get('page') not in (None, '') or src.get('ref'), where + ' 缺出处（source.page 或 source.ref）')

    def catalog(self):
        folder, index = self.module_cache()
        return folder, index, scan.load(folder / 'counters.json')

    def names(self):
        return {c['name'].casefold(): c['name'] for c in self.catalog()[2] if c['name']}

    def check_reinforcements(self, d):
        if d.get('none'):
            self.cited(d, '“本剧本没有增援”')
            return dict(rows=[], none=True, source=d['source'])
        rows = d.get('rows')
        need(isinstance(rows, list) and rows, '增援表为空；确实没有增援时回 none 并给出处')
        sides = read(self.data('victory'))['sides']
        names = self.names()
        for n, row in enumerate(rows):
            where = '增援第 {} 行'.format(n + 1)
            need(str(row.get('when') or '').strip() and row.get('side') in sides + ['public'],
                 where + ' 缺到达时间，或阵营不是 ' + '、'.join(sides))
            need(isinstance(row.get('units'), list) and row['units'], where + ' 没有单位')
            for u in row['units']:
                need(isinstance(u, dict) and u.get('name'), where + ' 的单位须写成 {name, count}')
                if u['name'].casefold() not in names:
                    need(u.get('generic') and u.get('note'),
                         where + ' 的 “{}” 不是模组里的算子名；确属泛指（如补给点数）时标 generic 并写 note'.format(u['name']))
            self.cited(row, where)
        return dict(rows=rows)

    def check_victory(self, d):
        conds = d.get('conditions')
        need(isinstance(conds, list) and conds, '胜利条件为空')
        for n, c in enumerate(conds):
            where = '胜利条件第 {} 条'.format(n + 1)
            need(str(c.get('text') or '').strip(), where + ' 缺条文内容')
            self.cited(c, where)
        sides = d.get('sides')
        need(isinstance(sides, list) and len(sides) == 2 and sides[0] != sides[1]
             and all(isinstance(x, str) and x.strip() for x in sides), '需给出双方阵营名称 sides（两个）')
        for c in conds:
            need(c.get('side') in sides + [None, 'public'], '胜利条件的阵营不是 ' + '、'.join(sides))
        out = dict(conditions=conds, sides=sides)
        date = d.get('start_date')
        if date is not None:
            # 起始回合对应的历日。天气表按日期分行，没有它排不出当回合用哪一行
            need(isinstance(date, dict) and all(type(date.get(k)) == int for k in ('year', 'month', 'day'))
                 and 1 <= date['month'] <= 12 and 1 <= date['day'] <= 31,
                 '起始日期 start_date 须给 year、month、day（整数）；剧本没写就写 null，不要推算')
            self.cited(date, '起始日期')
            out['start_date'] = {k: date[k] for k in ('year', 'month', 'day', 'source')}
        for k in ('turns', 'first_player', 'notes', 'options', 'pending', 'constraints'):
            if d.get(k) is not None:
                out[k] = d[k]
        return out

    def book_step(self, name, what, reply, check):
        given = self.structured(name.split('.')[1])
        if given is not None:
            data = check(given)
            write(self.data(name.split('.')[1]), data)
            self.finish(name, dict(source='structured', file=str(self.data(name.split('.')[1])),
                                   sha256=digest(data)), 'tool')
            self.save('auto', name)
            return None
        return self.issue('READ', name, 'model', what=what, scenario=self.result('scenario'),
                          book=self.result('rules.scenario_book'), rules=self.result('rules.game'),
                          counters=str(self.catalog()[0] / 'counters.json'), reply=reply,
                          rule='没有找到结构化文本。读剧本书后按 reply 的格式报回，每一项写出处页码；看不清的不要猜')

    def do_data_reinforcements(self):
        return self.book_step('data.reinforcements', '剧本的增援与撤回日程',
                              {'rows': [{'when': '回合或日期', 'side': '阵营', 'kind': 'arrival 或 withdrawal',
                                         'units': [{'name': '算子名', 'count': 1}], 'entry': '入场位置',
                                         'condition': '条件，可省', 'source': {'page': 0}}],
                               'none': '确无增援时为 true，并给 source'}, self.check_reinforcements)

    def on_data_reinforcements(self, ins, r):
        data = self.check_reinforcements(r)
        write(self.data('reinforcements'), data)
        self.finish('data.reinforcements', dict(source='model_read', file=str(self.data('reinforcements')),
                                                sha256=digest(data), rows=len(data['rows'])), 'model')

    def do_data_victory(self):
        return self.book_step('data.victory', '剧本的胜利条件、回合范围和先手',
                              {'sides': ['阵营一', '阵营二'],
                               'options': ['本局启用的选用规则，没有则空'],
                               'pending': ['开局时尚未了结的事项，没有则空'],
                               'conditions': [{'side': '阵营', 'level': '胜利等级', 'text': '条文内容',
                                               'check': '可由程序判定的条件，可省', 'source': {'page': 0}}],
                               'turns': {'first': '起始回合', 'last': '结束回合'},
                               'start_date': {'year': 0, 'month': 0, 'day': 0, 'source': {'page': 0},
                                              '说明': '起始回合对应的历日（年、月、日）；剧本没写明时整项写 null，不要推算'},
                               'first_player': '剧本指定的先手；由掷骰等决定时写 null，不要代定'},
                              self.check_victory)

    def on_data_victory(self, ins, r):
        data = self.check_victory(r)
        write(self.data('victory'), data)
        self.finish('data.victory', dict(source='model_read', file=str(self.data('victory')), sha256=digest(data),
                                         conditions=len(data['conditions'])), 'model')

    # 算子 --------------------------------------------------------------------
    def required_counters(self):
        folder, index, cat = self.catalog()
        by_name = {}
        for c in cat:
            by_name.setdefault(c['name'].casefold(), []).append(c)
        want, off = {}, []
        for p in scan.save_pieces(self.result('setup')['path']):
            if p['name']:
                want[p['name'].casefold()] = p['name']
        if self.data('reinforcements').is_file():
            for row in read(self.data('reinforcements'))['rows']:
                for u in row['units']:
                    if not u.get('generic'):
                        want[u['name'].casefold()] = u['name']
        for key in sorted(want):
            if key not in by_name:
                off.append(want[key])
        return want, by_name, off

    def check_counter(self, item):
        prof = self.profile()['counter']
        name = item.get('name')
        need(name, '算子缺名称')
        kind = item.get('kind')
        need(kind in prof['kinds'], '“{}” 的 kind 须为 {}'.format(name, '、'.join(prof['kinds'])))
        values = item.get('values') or {}
        for f in prof['fields'].get(kind, []):
            need(values.get(f) not in (None, ''), '“{}”（{}）缺 {}'.format(name, kind, f))
        return dict(name=name, kind=kind, values=values, note=item.get('note'))

    def counters_state(self):
        p = self.data('counters')
        return read(p) if p.is_file() else dict(items={})

    def do_data_counters(self):
        st = self.step('data.counters')
        want, by_name, off = self.required_counters()
        have = self.counters_state()
        given = self.structured('counters')
        if given is not None and not st.get('merged'):
            for item in given.get('items', given if isinstance(given, list) else []):
                row = self.check_counter(item)
                row['source'] = 'structured'
                have['items'][row['name'].casefold()] = row
            st['merged'] = True
            write(self.data('counters'), have)
        folder = self.catalog()[0]
        mod = self.result('module')['path']
        todo = [k for k in sorted(want) if k not in have['items']]
        if not todo:
            self.finish('data.counters', dict(file=str(self.data('counters')), sha256=digest(have),
                                              required=len(want), not_in_module=off,
                                              sources=sorted({v['source'] for v in have['items'].values()})), 'tool')
            self.save('auto', 'data.counters')
            return None
        stuck = [k for k in todo if k in st.get('unreadable', {})]
        if stuck and len(stuck) == len(todo):
            return self.issue('ASK', 'data.counters', 'player',
                              ask='这些算子模型读不出数值，请提供（或放一份 structured/counters.json）',
                              items=[dict(name=want[k], why=st['unreadable'][k]) for k in stuck],
                              fields=self.profile()['counter'], reply={'items': [{'name': '', 'kind': '', 'values': {}}]})
        batch = []
        for k in [x for x in todo if x not in st.get('unreadable', {})][:self.profile()['batch']['counters']]:
            slots = by_name.get(k, [])
            images = []
            for s in slots[:1]:
                for img in s['images'][:6]:
                    try:
                        images.append(str(scan.extract(mod, img, folder / 'images' / scan.safe(img))))
                    except StartupError:
                        pass
            batch.append(dict(name=want[k], gpids=[s['gpid'] for s in slots], group=slots[0]['group'] if slots else [],
                              prototypes=slots[0]['prototypes'] if slots else [], images=images,
                              in_module=bool(slots)))
        return self.issue('READ', 'data.counters', 'model', what='算子正反面的印刷数值', items=batch,
                          remaining=len(todo), fields=self.profile()['counter'], rules=self.result('rules.game'),
                          reply={'items': [{'name': '与 items 相同', 'kind': '类别', 'values': {'字段': '值'},
                                            'unreadable': '读不出时写原因，不要猜'}]},
                          rule='没有结构化的算子数据。看 images 里的算子图，按 fields 逐枚填写；标记类算子只需 kind')

    def on_data_counters(self, ins, r):
        st = self.step('data.counters')
        have = self.counters_state()
        asked = {i['name'].casefold() for i in ins['items']}
        items = r.get('items')
        need(isinstance(items, list) and items, '需报回 items')
        by = 'player' if ins['kind'] == 'ASK' else 'model'
        for item in items:
            key = str(item.get('name') or '').casefold()
            need(key in asked, '“{}” 不在这一批里'.format(item.get('name')))
            if item.get('unreadable'):
                need(by == 'model', '玩家需给出数值')
                st.setdefault('unreadable', {})[key] = str(item['unreadable'])
                continue
            row = self.check_counter(item)
            row['source'] = 'player' if by == 'player' else 'model_read'
            have['items'][key] = row
            st.get('unreadable', {}).pop(key, None)
        missing = [i['name'] for i in ins['items'] if i['name'].casefold() not in have['items']
                   and i['name'].casefold() not in st.get('unreadable', {})]
        need(not missing, '这一批还有没答的：' + '、'.join(missing[:8]))
        write(self.data('counters'), have)
        self.m['open'] = None

    # 地图 --------------------------------------------------------------------
    def map_state(self):
        p = self.data('map')
        return read(p) if p.is_file() else dict(areas=[], tiles={}, hexes={}, terrain_extra=[])

    def do_data_map(self):
        st = self.step('data.map')
        folder, index = self.module_cache()
        maps = scan.load(folder / 'maps.json')
        given = self.structured('map')
        if given is not None:
            need(isinstance(given.get('hexes'), (dict, list)) and given['hexes'], 'structured/map.json 缺 hexes')
            need(given.get('complete') is True, 'structured/map.json 须声明 complete: true（覆盖本剧本全部作战区域）')
            write(self.data('map'), dict(given, source='structured'))
            self.finish('data.map', dict(source='structured', file=str(self.data('map')), sha256=digest(given),
                                         hexes=len(given['hexes'])), 'tool')
            self.save('auto', 'data.map')
            return None
        state = self.map_state()
        if not state['areas']:
            boxes = {}
            for p in scan.save_pieces(self.result('setup')['path']):
                if p['map'] and p['x'] is not None:
                    b = boxes.setdefault(p['map'], [p['x'], p['y'], p['x'], p['y'], 0])
                    b[0], b[1], b[2], b[3], b[4] = min(b[0], p['x']), min(b[1], p['y']), max(b[2], p['x']), max(b[3], p['y']), b[4] + 1
            return self.issue('AREA', 'data.map', 'model', what='本剧本的作战区域和各图幅的格号叫法', maps=maps,
                              setup_extent={k: dict(box=v[:4], pieces=v[4]) for k, v in boxes.items()},
                              scenario=self.result('scenario'), book=self.result('rules.scenario_book'),
                              sheets=scan.sheets(self.module_grid()),
                              reply={'areas': [{'map': '地图名', 'board': '图板名', 'box': ['x0', 'y0', 'x1', 'y1'],
                                                'source': {'page': 0}}],
                                     'labels': [{'map': '地图名', 'board': '图板名', 'zone': 'sheets 里的分区名',
                                                 'label': '剧本书写这张图幅的格号时用的前缀，没有前缀写空串',
                                                 'source': {'page': 0}}]},
                              rule='按剧本书确定哪些图板、图板上的哪个范围在本剧本内（图板底图的像素坐标）。'
                                   'setup_extent 是初设算子的分布范围（地图坐标），仅供参考；增援入场区也要包含在内。'
                                   'sheets 是模组里的各张图幅和模组给它的格号前缀（module_prefix）：坐标换格号由工具按模组的'
                                   '格网定义算，不用模型算；模型只报作战区域内各图幅在剧本书里的格号前缀（labels），'
                                   '与 module_prefix 相同的可以不报。不同图幅的前缀不能相同')
        todo = [k for k in sorted(state['tiles']) if not state['tiles'][k].get('read')]
        if not todo:
            self.finish('data.map', dict(source='model_read', file=str(self.data('map')), sha256=digest(state),
                                         tiles=len(state['tiles']), hexes=len(state['hexes'])), 'tool')
            self.save('auto', 'data.map')
            return None
        batch = [dict(file=k, board=state['tiles'][k]['board'], box=state['tiles'][k]['box'])
                 for k in todo[:self.profile()['batch']['tiles']]]
        return self.issue('READ', 'data.map', 'model', what='底图切片上每个格的地形', tiles=batch, remaining=len(todo),
                          terrain=self.profile()['terrain'], rules=self.result('rules.game'),
                          reply={'tiles': [{'file': '与 tiles 相同', 'empty': '切片上没有完整的格时为 true',
                                            'hexes': [{'hex': '印在图上的格号', 'terrain': '地形', 'features': [],
                                                       'sides': {'方向': '格边地形'},
                                                       'at': ['格心在切片上的像素 x', 'y（每块切片至少两个格要给）']}]}],
                                 'terrain_extra': [{'name': '专规新增的地形', 'source': {'page': 0}}]},
                          anchors=ANCHORS if state.get('grid') else 0,
                          rule='没有结构化的地图数据。读切片上印的格号和地形，只报格心在切片内的格；看不清的格写进 unclear。'
                               '格号写剧本书的写法（带图幅前缀）。anchors 大于 0 时，每块有格的切片至少给这么多个格的格心位置 at'
                               '（切片左上角为原点的像素坐标），工具拿它核对模组的格网与印刷格号是否一致')

    def on_data_map(self, ins, r):
        st = self.step('data.map')
        folder, index = self.module_cache()
        state = self.map_state()
        mod = self.result('module')['path']
        if ins['kind'] == 'AREA':
            areas = r.get('areas')
            need(isinstance(areas, list) and areas, '需给出作战区域 areas')
            boards = {(m['name'], b['name']): b for m in ins['maps'] for b in m['boards']}
            size = self.profile()['tile']
            for a in areas:
                b = boards.get((a.get('map'), a.get('board')))
                need(b, '没有这块图板：{} / {}'.format(a.get('map'), a.get('board')))
                need(b.get('image'), '图板 {} 没有底图，需要玩家提供 structured/map.json'.format(b['name']))
                need(isinstance(a.get('box'), list) and len(a['box']) == 4, '区域须给 box: [x0, y0, x1, y1]')
                self.cited(a, '作战区域 ' + a['board'])
                image = scan.extract(mod, b['image'], folder / 'boards' / scan.safe(b['image']))
                cut = scan.tiles(image, folder / 'tiles' / scan.safe(b['name']), a['box'], size['size'], size['overlap'])
                for t in cut['tiles']:
                    state['tiles'].setdefault(t['file'], dict(board=b['name'], map=a['map'], box=t['box'], read=False))
            state['areas'] = areas
            state['grids'] = {b['name']: b['grids'] for (m, n), b in boards.items()}
            # 格网表：模组自带的定义，加上模型按剧本书报的各图幅叫法
            table = self.module_grid()
            known = {(s['map'], s['board'], s['zone']) for s in ins.get('sheets') or scan.sheets(table)}
            labels = []
            for row in r.get('labels') or []:
                key = (row.get('map'), row.get('board'), row.get('zone'))
                need(key in known, '没有这张图幅：{} / {} / {}'.format(*key))
                need(isinstance(row.get('label'), str), '图幅 {} 的 label 须为文字（没有前缀写空串）'.format(row.get('zone')))
                self.cited(row, '图幅叫法 ' + str(row.get('zone')))
                labels.append(dict(map=key[0], board=key[1], zone=key[2], label=row['label'], source=row['source']))
            if labels:
                try:
                    table = scan.hexgrid().relabel(table, labels)
                except ValueError as e:
                    raise StartupError(str(e))
            wanted = {(a['map'], a['board']) for a in areas}
            seen = {}
            for m, d in table['maps'].items():
                for b, v in d['boards'].items():
                    for z in v['zones']:
                        if (m, b) in wanted:
                            name = z.get('label', z['prefix'])
                            other = seen.setdefault((m, name), (b, z.get('name')))
                            # 同名图幅跨两张图板拼接是常事（同一张印刷图切成两块）；同一图板上重名才是错
                            need(other == (b, z.get('name')) or other[0] != b,
                                 '图板 {} 上有两张图幅的格号前缀都是 “{}”，格号会重名'.format(b, name))
            state['grid'] = table if any((m, b) in wanted for m, d in table['maps'].items() for b in d['boards']) else None
            state['labels'] = labels
            state['grid_check'] = {}
            write(self.data('map'), state)
            self.m['open'] = None
            return
        asked = {t['file'] for t in ins['tiles']}
        vocab = set(ins['terrain']['hex']) | {x['name'] for x in state.get('terrain_extra', [])}
        for extra in r.get('terrain_extra') or []:
            need(extra.get('name'), '新增地形缺名称')
            self.cited(extra, '新增地形 ' + extra['name'])
            if extra['name'] not in vocab:
                state.setdefault('terrain_extra', []).append(extra)
                vocab.add(extra['name'])
        tiles = r.get('tiles')
        need(isinstance(tiles, list) and {t.get('file') for t in tiles} == asked, '需逐块报回这一批切片')
        check = self.grid_checker(state)
        for t in tiles:
            info = state['tiles'][t['file']]
            hexes = t.get('hexes') or []
            need(hexes or t.get('empty') is True, '切片 {} 没有格：确无完整的格时写 empty'.format(Path(t['file']).name))
            if check and hexes and check(info, None) is not None:
                marked = [h for h in hexes if h.get('at') is not None]
                need(len(marked) >= min(ins.get('anchors') or 0, len(hexes)),
                     '切片 {} 至少要给 {} 个格的格心位置 at'.format(Path(t['file']).name, ins.get('anchors')))
                for h in marked:
                    need(isinstance(h['at'], list) and len(h['at']) == 2 and all(isinstance(v, (int, float)) for v in h['at'])
                         and 0 <= h['at'][0] <= info['box'][2] - info['box'][0]
                         and 0 <= h['at'][1] <= info['box'][3] - info['box'][1],
                         '格 {} 的 at 须为切片内的像素坐标 [x, y]'.format(h.get('hex')))
                    check(dict(info, file=t['file']), h)
            for h in hexes:
                need(h.get('hex') and h.get('terrain') in vocab,
                     '格 {} 的地形 “{}” 不在地形表里；专规新增的先在 terrain_extra 里给出处'.format(h.get('hex'), h.get('terrain')))
                key = info['board'] + ':' + str(h['hex'])
                state['hexes'][key] = dict(board=info['board'], hex=str(h['hex']), terrain=h['terrain'],
                                           features=h.get('features') or [], sides=h.get('sides') or {},
                                           tile=Path(t['file']).name)
            info.update(read=True, hexes=len(hexes), unclear=t.get('unclear') or [])
        write(self.data('map'), state)
        self.m['open'] = None

    def module_grid(self):
        """模组的格网表。模组读不出格网定义时给一张空表：没有图幅可报，也不做印刷格号核对。"""
        try:
            return scan.grid_table(self.result('module')['path'])
        except StartupError:
            return dict(schema=scan.hexgrid().SCHEMA, version='1.0.0', maps={}, skipped=[])

    def grid_checker(self, state):
        """对照印刷格号：模型报了格心位置的格，拿模组格网算出的格号和它读到的印刷格号比。
        结果按图幅记在 state['grid_check']，不因为不一致拒收这批读图：哪一边错要看累计结果。"""
        table = state.get('grid')
        if not table:
            return None
        hg = scan.hexgrid()
        grids = {}

        def check(info, h):
            key = (info['map'], info['board'])
            if key not in grids:
                one = table['maps'].get(info['map'], {}).get('boards', {}).get(info['board'])
                # 只看这一张图板：切片坐标就是图板底图的像素坐标
                grids[key] = hg.Grid(dict(table, maps={info['map']: dict(edge=[0, 0], boards={info['board']: one})})) \
                    if one else None
            g = grids[key]
            if g is None or h is None:
                return g
            x, y = info['box'][0] + h['at'][0], info['box'][1] + h['at'][1]
            z = g.zone(info['map'], x, y)
            sheet = '{} / {}'.format(info['board'], z.name if z else '?')
            row = state['grid_check'].setdefault(sheet, dict(match=0, mismatch=0, samples=[]))
            got = g.locate(info['map'], x, y, exact=True)
            if got == str(h['hex']):
                row['match'] += 1
            else:
                row['mismatch'] += 1
                if len(row['samples']) < 8:
                    row['samples'].append(dict(printed=str(h['hex']), module=got, at=[x, y], tile=Path(info.get('file', '')).name))
            return g
        return check

    # 8 录入记忆并封存 -------------------------------------------------------
    # 数据包目录：回合查询工具（turn_tools）和感知层（perception）查表的地方 ----------
    def packs(self):
        """查找目录和工程自带的数据包里，为本模组这一版本准备的那些。"""
        mod = self.result('module')
        out = []
        for f in scan.walk(self.roots() + [HERE.parent / 'perception' / 'packs'], ('pack.json',), depth=5):
            if f.name != 'pack.json':
                continue
            try:
                m = read(f)
            except (OSError, ValueError):
                continue
            mm = m.get('module') or {}
            if m.get('id') and m.get('version') and mm.get('name') == mod['name'] \
                    and str(mm.get('version')) == mod['version']:
                out.append(dict(dir=str(f.parent), id=m['id'], version=m['version']))
        return out

    def sector(self):
        """为本局初设标定的区域文件（sector.json）。只认 setup_sha 与初设相同的；没有或不唯一时为 None。"""
        want, hits = self.result('setup')['sha256'], []
        for f in scan.walk(self.roots(), ('sector.json',), depth=5):
            try:
                if read(f).get('setup_sha') == want:
                    hits.append(f)
            except (OSError, ValueError, AttributeError):
                continue
        return hits[0] if len(hits) == 1 else None

    def use_pack(self, folder, origin, by):
        manifest = Path(folder) / 'pack.json'
        m = read(manifest)
        sector = self.sector()
        # 天气表：清单 files.weather 指向的文件，与 turn_tools 查表同样只认数据包目录内、确实存在的文件；没有时不登记
        base = Path(folder).resolve()
        name = (m.get('files') or {}).get('weather')
        weather = (base / name).resolve() if name else None
        if weather is not None and not (base in weather.parents and weather.is_file()):
            weather = None
        self.finish('pack', self.file_entry(manifest, dir=str(base), id=m['id'], version=m['version'],
                                            origin=origin, tables=sorted(m.get('files', {})),
                                            sector=str(sector) if sector else None,
                                            sector_sha256=scan.sha(sector) if sector else None,
                                            weather=str(weather) if weather else None,
                                            weather_sha256=scan.sha(weather) if weather else None), by)

    def do_pack(self):
        found = self.packs()
        if len(found) > 1:
            return self.issue('ASK', 'pack', 'player', ask='找到多个适用于本模组的数据包，用哪一个？', options=found,
                              reply={'dir': 'options 之一的 dir'})
        if found:
            self.use_pack(found[0]['dir'], 'found', 'tool')
        else:
            # 没有现成的数据包：在项目目录里建一个。有为本局初设标定的区域文件时，用它生成算子表和格表
            mod = self.result('module')
            folder = self.root / 'pack'
            folder.mkdir(parents=True, exist_ok=True)
            files = {}
            sector = self.sector()
            if sector:
                if str(HERE.parent) not in sys.path:
                    sys.path.append(str(HERE.parent))
                from perception import gen_pack
                try:
                    gen_pack.generate(str(sector), str(folder))
                    files = dict(counters='counters.json', hexes='hexes.json')
                except (KeyError, ValueError, OSError) as e:
                    raise StartupError('区域文件 {} 生成数据表失败：{}'.format(sector, e))
            # 算子归属表：记忆库等读盘面时据此判定每枚算子属于哪一方
            items = read(self.data('counters'))['items']
            write(folder / 'owners.json', dict(schema='ocs-perception/owners/1', version='1.0.0', source=dict(
                origin='startup ' + self.m['id'] + ' 的 data/counters.json', method='启动阶段读出的算子数据',
                verified='随启动交接包封存'), names={
                v['name']: dict(side=(v.get('values') or {}).get('side'), kind=v['kind']) for v in items.values()}))
            files['owners'] = 'owners.json'
            sides = read(self.data('victory'))['sides']
            # 主图：初设里算子最多的那张图
            count = {}
            for piece in scan.save_pieces(self.result('setup')['path']):
                if piece['map']:
                    count[piece['map']] = count.get(piece['map'], 0) + 1
            main = max(sorted(count), key=lambda k: count[k]) if count else None
            grid = self.pack_grid(folder, main)
            if grid:
                files['grid'] = 'grid.json'
            clock = self.pack_clock()
            board, marks = self.pack_board(sides)
            write(folder / 'pack.json', dict(
                schema='ocs-perception/pack/1', id=scan.safe('{}-{}'.format(mod['name'], mod['version'])).lower(),
                version='0.1.0', title='{} {}'.format(mod['name'], mod['version']),
                module=dict(name=mod['name'], version=mod['version']), ruleset=self.profile()['rules']['series'],
                sides={s: dict(dict(owners=[s]), **marks.get(s, {})) for s in sides}, maps=dict(main=main), files=files,
                source='startup ' + self.m['id'], **dict(dict(grid=grid) if grid else {}, **dict(
                    dict(clock=clock) if clock else {}, **(dict(board=board) if board else {}))),
                note='启动阶段建立的项目数据包。未列出的表（规则参数、天气、日历、运输网等）尚无数据，查询工具会报缺表'))
            self.use_pack(folder, 'created', 'tool')
        self.save('auto', 'pack')
        return None

    # 盘面读法（pack.json 的 board 一节）里各项的格式。执行器（vassal/board.py）按这些项读盘面和编译动作
    BOARD = {
        'supply_tokens': lambda v: isinstance(v, list) and v and all(type(x) == int and x > 0 for x in v),
        'markers': lambda v: isinstance(v, str) and bool(v),
        'passive': lambda v: isinstance(v, str) and bool(v),
        'layers': lambda v: isinstance(v, list) and all(
            isinstance(r, dict) and isinstance(r.get('label'), str) and isinstance(r.get('key'), str)
            and (r.get('values') == 'images' or (isinstance(r.get('values'), list) and r['values'])) for r in v),
        'props': lambda v: isinstance(v, list) and all(
            isinstance(r, dict) and isinstance(r.get('prefix'), str) and isinstance(r.get('key'), str)
            and r.get('values') in ('range', 'bool') for r in v),
        'transport': lambda v: isinstance(v, dict) and all(isinstance(v.get(k), str) for k in ('points', 'per_point', 'total')),
        'placed': lambda v: isinstance(v, list) and all(
            isinstance(r, dict) and isinstance(r.get('key'), str) and type(r.get('index')) == int
            and type(r.get('start')) == int and (r.get('supply') is True or isinstance(r.get('name'), str)) for r in v),
        'status': lambda v: isinstance(v, dict) and all(
            (isinstance(x, str) and x) or (isinstance(x, dict) and x and all(isinstance(y, str) and y for y in x.values()))
            for x in v.values()),
        'fort': lambda v: isinstance(v, dict) and all(isinstance(v.get(k), str) and v[k] for k in ('name', 'label')),
        'track': lambda v: isinstance(v, dict) and all(isinstance(x, str) and x for x in v.values()),
        'unsafe_menu': lambda v: isinstance(v, list) and all(isinstance(x, str) for x in v),
        'cleanup': lambda v: isinstance(v, dict) and all(
            isinstance(x, list) and all(isinstance(n, str) for n in x) for x in v.values()),
    }

    BOARD_REPLY = {
        'board': {
            'layers': [{'label': '图层标签（evidence 的 layers.label）', 'key': '状态名', 'values': '各档的值，或 "images"（一档一张图，值为 1..档数）',
                        'name': '只适用于算子名匹配这条正则的算子，可省', 'supply': '只适用于补给标记时为 true，可省',
                        'trait': '只适用于图层定义里含这段文字的，可省'}],
            'props': [{'prefix': '动态属性名的开头', 'key': '状态名', 'values': 'range（0..上限）或 bool'}],
            'transport': {'points': '记点数的状态名', 'per_point': '记每点装载的状态名', 'total': '合计装载的状态名',
                          'max_points': '一枚算子最多几点'},
            'supply_tokens': ['一枚补给标记各档代表的数量'],
            'markers': '可随手放置、移除的通用标志名（正则）',
            'placed': [{'name': '算子名正则（或 supply: true）', 'key': '状态名', 'values': '各档的值，补给标记可省',
                        'index': '该图层在算子定义里倒数第几个（负数）', 'start': '刚放下时是第几档'}],
            'status': {'dg': '混乱标志的算子名开头', 'oos': '断补标志的算子名开头', 'trainbusting': '炸轨标志的算子名开头',
                       '说明': '带阵营的写 {side}；标志名里的阵营叫法与 sides 不同时写成 {阵营: 开头}'},
            'fort': {'name': '工事标志的算子名开头', 'label': '记工事等级的图层标签'},
            'passive': '格内不算战斗单位的标志名（正则）',
            'track': {'turn': '日期轨上回合标志的算子名', 'month': '月份标志的算子名'},
            'unsafe_menu': ['不许自动触发的右键命令：删除、复制、改名、遮盖，以及会弹出对话框或直接改数量的命令'],
            'cleanup': {'阵营': ['该方清理阶段要触发的全局命令（evidence 的 globals）']}},
        'sides': {'阵营': {'supply': '该方补给标记的算子名', 'transport': '该方运输算子定义里的归属标记（evidence 的 tags）',
                          'transport_counters': {'trucks': '该方通用卡车运输算子的算子名', 'wagons': '该方通用马车运输算子的算子名',
                                                 '说明': '缴获对方运输点后换用的己方算子；模组里没有就不写'}}},
        'unknown': ['确定不了而没填的项，写明原因']}

    def check_board(self, d, sides, ev=None):
        """核对盘面读法的格式。给了 ev（模组里扫出的定义，见 scan.board_evidence）时，再核对填的名字确实出自模组。"""
        where = 'board.json'
        need(isinstance(d, dict) and not set(d) - {'board', 'sides', 'note', 'unknown'}, where + ' 只能有 board、sides、unknown、note')
        board = d.get('board') or {}
        need(isinstance(board, dict), where + ' 的 board 应为对象')
        for k, v in board.items():
            need(k == 'note' or k in self.BOARD, where + ' 的 board 里有不认识的项 {}：可用 {}'.format(
                k, '、'.join(sorted(self.BOARD))))
            need(k == 'note' or self.BOARD[k](v), where + ' 的 board.{} 格式不对'.format(k))
        patterns = [('board.' + k, board[k]) for k in ('markers', 'passive') if k in board]
        patterns += [('board.layers 的 name', r['name']) for r in board.get('layers', []) if 'name' in r]
        patterns += [('board.placed 的 name', r['name']) for r in board.get('placed', []) if 'name' in r]
        for label, text in patterns:
            try:
                re.compile(text)
            except re.error as e:
                raise StartupError('{} 的 {} 不是合法的正则：{}'.format(where, label, e))
        marks = d.get('sides') or {}
        need(isinstance(marks, dict) and not set(marks) - set(sides),
             where + ' 的 sides 只能写本剧本的阵营：{}'.format('、'.join(sides)))
        need(not set(board.get('cleanup') or {}) - set(sides), where + ' 的 board.cleanup 只能按本剧本的阵营分列')
        for s, row in marks.items():
            need(isinstance(row, dict) and not set(row) - {'supply', 'transport', 'transport_counters'}
                 and all(isinstance(row[k], str) and row[k] for k in ('supply', 'transport') if k in row),
                 where + ' 的 sides.{} 只能有 supply、transport、transport_counters，前两项的值为算子名或标记名'.format(s))
            tc = row.get('transport_counters', {})
            need(isinstance(tc, dict) and all(isinstance(k, str) and isinstance(v, str) and v for k, v in tc.items()),
                 where + ' 的 sides.{}.transport_counters 须为 {{夺取表列名: 算子名}}'.format(s))
        status = {}
        for k, v in (board.get('status') or {}).items():
            if isinstance(v, dict):
                need(not set(v) - set(sides), where + ' 的 board.status.{} 只能按本剧本的阵营分列'.format(k))
                status[k] = list(v.values())
            else:
                status[k] = [v.replace('{side}', s) for s in sides] if '{side}' in v else [v]
        if ev is not None:
            names = [n['name'] for n in ev['names']]
            labels = {r['label'] for r in ev['layers']}
            def real(ok, what):
                need(ok, '{} 里的 {} 在模组里找不到；确定不了的项不要填，写进 unknown'.format(where, what))
            for r in board.get('layers', []):
                real(r['label'] in labels, 'board.layers 的图层标签 ' + r['label'])
            for r in board.get('props', []):
                real(any(x['name'].startswith(r['prefix']) for x in ev['props']), 'board.props 的属性 ' + r['prefix'])
            for label, text in patterns:
                real(any(re.search(text, n) for n in names), label + ' ' + text)
            for k, starts in status.items():
                for x in starts:
                    real(any(n.startswith(x) for n in names), 'board.status.{} 的算子名开头 {}'.format(k, x))
            if 'fort' in board:
                real(any(n.startswith(board['fort']['name']) for n in names), 'board.fort 的算子名开头 ' + board['fort']['name'])
                real(board['fort']['label'] in labels, 'board.fort 的图层标签 ' + board['fort']['label'])
            for k, v in (board.get('track') or {}).items():
                real(v in names, 'board.track.{} 的算子名 {}'.format(k, v))
            for s, rows in (board.get('cleanup') or {}).items():
                for x in rows:
                    real(x in ev['globals'], 'board.cleanup 的全局命令 ' + x)
            for s, row in marks.items():
                if 'supply' in row:
                    real(row['supply'] in names, 'sides.{} 的补给标记 {}'.format(s, row['supply']))
                if 'transport' in row:
                    real(any(row['transport'] in t for t in ev['tags']), 'sides.{} 的运输归属标记 {}'.format(s, row['transport']))
                for col, x in row.get('transport_counters', {}).items():
                    real(x in names, 'sides.{} 的 {} 运输算子 {}'.format(s, col, x))
        out = dict(board=dict(board), sides={s: dict(row) for s, row in marks.items()})
        unknown = d.get('unknown')
        if unknown:
            need(isinstance(unknown, list) and all(isinstance(x, str) for x in unknown), where + ' 的 unknown 应为文字列表')
            out['unknown'] = unknown
        return out

    def do_data_board(self):
        """盘面读法：模组里哪个图层是什么状态、各种标志和补给标记叫什么、清理用哪些全局命令。
        有结构化文本就用它；已有现成数据包时不需要；否则把模组里扫出的定义交给模型填写。"""
        sides = read(self.data('victory'))['sides']
        given = self.structured('board')
        if given is not None:
            data = self.check_board(given, sides)
            write(self.data('board'), data)
            self.finish('data.board', dict(source='structured', file=str(self.data('board')), sha256=digest(data),
                                           items=sorted(data['board'])), 'tool')
            self.save('auto', 'data.board')
            return None
        why = None
        if self.packs():
            why = '已有为本模组准备的数据包，盘面读法以数据包清单为准'
        else:
            try:
                ev = scan.board_evidence(self.result('module')['path'])
                if not ev['names']:
                    why = '模组里没有算子定义'
            except StartupError as e:
                why = str(e)
        if why:
            self.finish('data.board', dict(source='none', note=why), 'tool')
            self.save('auto', 'data.board')
            return None
        file = self.module_cache()[0] / 'board-evidence.json'
        write(file, ev)
        return self.issue(
            'READ', 'data.board', 'model', what='模组的盘面读法：图层含义、标志和补给标记的名字、清理命令',
            evidence=str(file), sides=sides, layers=ev['layers'], props=ev['props'], globals=ev['globals'],
            tags=ev['tags'], menu=ev['menu'], names=len(ev['names']), rules=self.result('rules.game'),
            counters=str(self.data('counters')), reply=self.BOARD_REPLY,
            rule='evidence 是从模组里扫出的定义（names 是全部算子名，只在文件里）。对照它和专规，按 reply 的格式填写；'
                 '每个名字都必须出自 evidence，工具会逐项核对。确定不了的项不要填、不要猜，写进 unknown；一项都确定不了时回空的 board')

    def on_data_board(self, ins, r):
        sides = read(self.data('victory'))['sides']
        data = self.check_board({k: r[k] for k in ('board', 'sides', 'unknown') if r.get(k) is not None}, sides,
                                read(ins['evidence']))
        write(self.data('board'), data)
        self.finish('data.board', dict(source='model_read', file=str(self.data('board')), sha256=digest(data),
                                       items=sorted(data['board']), unknown=len(data.get('unknown', []))), 'model')

    def pack_board(self, sides):
        """盘面读法，写进新建数据包的 pack.json：board 一节，加各阵营的补给标记名（supply）和运输算子的归属标记（transport）。
        取自“盘面读法”这一步写出的 data/board.json；这一步没有产出时返回 (None, {})。"""
        p = self.data('board')
        if not p.is_file():
            return None, {}
        d = read(p)
        return (d.get('board') or None), d.get('sides') or {}

    def pack_clock(self):
        """回合钟的读法，写进 pack.json 的 clock：存档里哪一行记着当前阶段。
        只在模组自带一个回合钟、它只有一层且各项与标准时序表（memory-design/sop.csv）逐项对得上时才写；
        这样读出的序号就是时序表的阶段号。其余情况（模组没有回合钟、分层或次序不同）返回 None：
        存档里读不出阶段，阶段以调度自己的记录为准。"""
        try:
            trackers = scan.turn_trackers(self.result('module')['path'])
        except StartupError:
            return None
        if len(trackers) != 1 or len(trackers[0]['levels']) != 1:
            return None
        level = trackers[0]['levels'][0]
        if level['kind'] != 'list' or level['nested']:
            return None
        import csv
        with open(str(HERE.parent / 'memory-design' / 'sop.csv'), encoding='utf-8-sig', newline='') as f:
            standard = [r['module_label'] for r in sorted(csv.DictReader(f), key=lambda r: int(r['sop']))]

        def norm(names):
            return [re.sub(r'[^a-z0-9]', '', n.casefold()) for n in names]
        if norm(level['labels']) != norm(standard):
            return None
        # 存档行：TURN + 回合钟编号 + 制表符 + 当前层号 | 该层状态（当前项序号在最前）。唯一的回合钟编号是 TurnTracker0
        return dict(row_prefix='TURNTurnTracker0\t0|', nodes=len(standard),
                    source='模组的回合钟「{}」，各项与标准时序表逐项一致'.format(trackers[0]['name']))

    def pack_grid(self, folder, main):
        """把格网表写进项目数据包（grid.json），返回 pack.json 里的 grid 条目；模组没有可用的六角格网时返回 None。
        格网表出自模组自带的定义；图幅叫法和对照印刷格号的结果取自地图这一步（读图时才有）。"""
        state = self.map_state()
        try:
            table = state.get('grid') or scan.grid_table(self.result('module')['path'])
        except StartupError:
            return None         # 模组读不出格网定义：数据包不带格网表，用到格号的查询会报缺
        if not table.get('maps'):
            return None
        checks = state.get('grid_check') or {}
        notes = []
        for m, d in table['maps'].items():
            for b, v in d['boards'].items():
                for z in v['zones']:
                    c = checks.get('{} / {}'.format(b, z.get('name')))
                    if c:
                        z['verified'] = c['match'] >= ANCHORS and not c['mismatch']
                        if c['mismatch']:
                            notes.append('{} / {}：{} 处与印刷格号不一致'.format(b, z.get('name'), c['mismatch']))
        checked = sum(1 for c in checks.values() if c['match'] or c['mismatch'])
        table['source'] = dict(
            origin='模组 {} 的格网定义（图板、分区、六角格网、编号）'.format(Path(self.result('module')['path']).name),
            method='vassal/hexgrid.py table() 生成；图幅叫法由启动 {} 按剧本书登记 {} 处'.format(
                self.m['id'], len(state.get('labels') or [])),
            verified=('读图时对照印刷格号 {} 张图幅'.format(checked) + ('；' + '；'.join(notes) if notes else '')) if checked
            else '未对照印刷格号')
        table['check'] = checks
        write(folder / 'grid.json', table)
        return dict(adapter=scan.hexgrid().ADAPTER, map=main, layout=scan.save_layout(self.result('setup')['path']),
                    note='格号按模组自带的格网算。图幅的 verified 为假或缺省表示未与印刷格号对上，用到该图幅的格号时要留意')

    def on_pack(self, ins, r):
        hit = [o for o in ins['options'] if r.get('dir') and Path(o['dir']).resolve() == Path(r['dir']).resolve()]
        need(len(hit) == 1, '请从 options 里选')
        self.use_pack(hit[0]['dir'], 'found', 'player')

    # 入场时点：从开局进场时自动跳过；中途入局时收集当前盘面的时点 ----------------
    ENTRY = {'turn': '当前回合', 'sop': '当前节点', 'first': '本回合先手', 'weather': '本回合天气',
             'settled': '已结算回合', 'pending': '当前待决'}
    MAYBE = ('weather', 'pending')      # 只有这两项可以标为未知；回合、节点、已定的先手缺了就不能入场

    def use_current(self, path):
        """登记当前盘面存档：以它代替剧本的预置初设。封存之前都可以登记或更换，与盘面有关的步骤随之重做。"""
        m = self.loaded()
        need(not m['ready'], '启动档案已封存，不能再换当前盘面')
        need(isinstance(path, str) and path, '需给出当前盘面存档的路径')
        p = Path(path)
        need(scan.inside(p, self.roots()), '当前盘面存档必须在项目目录或登记的查找目录之内')
        row = self.file_entry(p)
        need(scan.save_pieces(p), '当前盘面存档里没有算子')
        again = ('setup', 'data.counters', 'pack', 'entry')
        made = self.done('pack') and self.result('pack').get('origin') == 'created'
        m['current'] = row
        for k in again:
            m['steps'][k] = dict(status='pending')
        if m['open'] and m['open']['step'] in again:
            m['open'] = None
        if made:            # 本项目自建的数据包照旧盘面建成，按新盘面重建
            (self.root / 'pack' / 'pack.json').unlink()

    def current(self, path):
        """use_current 的对外入口：登记并存盘。"""
        self.use_current(str(path))
        self.save('current', self.m['current']['sha256'])
        return self.status()

    def sop_rows(self):
        import csv
        with open(str(HERE.parent / 'memory-design' / 'sop.csv'), encoding='utf-8-sig', newline='') as f:
            return sorted(csv.DictReader(f), key=lambda r: int(r['sop']))

    def node_of(self, segment):
        """时序表里某个环节（weather、initiative）的节点号。"""
        return next(int(r['sop']) for r in self.sop_rows() if r['segment'] == segment)

    def turns(self):
        """剧本的起始、结束回合；没写成整数的，起始按 1、结束按 None。"""
        t = read(self.data('victory')).get('turns') or {}
        first, last = t.get('first'), t.get('last')
        return first if type(first) is int and first > 0 else 1, last if type(last) is int else None

    def fixed_first(self, turn):
        """剧本规定的该回合先手；没有规定或读不懂时为 None。"""
        if str(HERE.parent) not in sys.path:
            sys.path.append(str(HERE.parent))
        from loop import initiative
        vic = read(self.data('victory'))
        try:
            return initiative.fixed(initiative.schedule(vic.get('first_player'), self.turns()[0], vic['sides']), turn)
        except ValueError:
            return None

    def day_track(self, folder, manifest):
        """日期轨资料：数据包日历表的 track，没有时取执行器资料（vassal/module.json）里与本模组名称、版本相符的那份。"""
        name = (manifest.get('files') or {}).get('calendar')
        if name and (folder / name).is_file():
            track = read(folder / name).get('track')
            if track:
                return track
        mod, f = self.result('module'), HERE.parent / 'vassal' / 'module.json'
        d = read(f) if f.is_file() else {}
        if d.get('name_contains') and d['name_contains'] in mod['name'] and str(d.get('version')) == mod['version']:
            return d.get('calendar')
        return None

    def save_point(self):
        """不启动 VASSAL，从当前盘面存档读得出的时点：(值, 来源, 读不出的原因, 提示)。

        节点取自存档的回合轨，回合取自日期轨标志的位置。读不出的可由宿主另行读盘后注入：
        structured/point.json = {sha256: 所读存档的指纹, by: 用什么读的, turn, sop, first, weather, settled, pending 中读得出的几项}。
        指纹不是当前盘面的不用。"""
        setup, pack = self.result('setup'), self.result('pack')
        folder = Path(pack['dir'])
        manifest = read(folder / 'pack.json')
        values, sources, why, notes = {}, {}, {}, []

        def put(key, got):
            if got[0] is None:
                why[key] = got[1]
            else:
                values[key], sources[key] = got[0], dict(by='save', detail=got[1])
        put('sop', scan.save_node(setup['path'], manifest.get('clock')))
        rows = self.sop_rows()
        if values.get('sop', 0) >= len(rows):
            why['sop'] = '存档回合轨的节点 {} 不在时序表里'.format(values.pop('sop'))
            sources.pop('sop')
        first, last = self.turns()
        date = read(self.data('victory')).get('start_date')
        track = self.day_track(folder, manifest) or {}
        marks = (manifest.get('board') or {}).get('track') or {}
        names = {k: marks.get(k) or track.get(k + '_marker') for k in ('turn', 'month')}
        if 'sop' in values and rows[values['sop']]['segment'] == 'turn_end':
            why['turn'] = '回合结束节点上日期标志可能已推进，不据此判断回合'
        else:
            put('turn', scan.save_turn(setup['path'], track, names, date and dict(date, turn=first), last))
        host = self.structured('point')
        if host is not None:
            need(isinstance(host, dict) and host.get('sha256') and str(host.get('by') or '').strip()
                 and not set(host) - set(self.ENTRY) - {'sha256', 'by'},
                 'structured/point.json 须给 sha256、by，其余只能是 ' + '、'.join(self.ENTRY))
            if host['sha256'] != setup['sha256']:
                notes.append('structured/point.json 读的是另一份存档，没有采用')
            else:
                given = {k: host[k] for k in self.ENTRY if host.get(k) is not None}
                self.check_entry(given)
                self.same_point(values, given, '宿主读盘')
                for k in given:
                    why.pop(k, None)
                    if k not in values:
                        values[k], sources[k] = given[k], dict(by='host_read', detail=str(host['by']))
        return values, sources, why, notes

    def check_entry(self, values):
        """逐项核对格式和范围，不管是谁给的。"""
        sides, rows = read(self.data('victory'))['sides'], self.sop_rows()
        first, last = self.turns()
        if 'turn' in values:
            t = values['turn']
            need(type(t) is int and t >= first and (last is None or t <= last),
                 '当前回合 {} 不在剧本范围（{} 至 {}）'.format(t, first, '未写明' if last is None else last))
        if 'sop' in values:
            need(type(values['sop']) is int and 0 <= values['sop'] < len(rows),
                 '当前节点 {} 不在时序表里，须为 nodes 里的 sop'.format(values['sop']))
        if 'first' in values:
            need(values['first'] in sides, '本回合先手须为 {}；还没决定就写 null'.format('、'.join(sides)))
        if 'weather' in values:
            w = values['weather']
            need(isinstance(w, (str, dict)) and (w.strip() if isinstance(w, str) else w), '本回合天气须为文字或对象')
        if 'settled' in values:
            need(type(values['settled']) is int, '已结算回合须为整数')
        if 'pending' in values:
            need(isinstance(values['pending'], list), '当前待决须为列表；确认没有时写空列表')
            for p in values['pending']:
                need(isinstance(p, dict) and not set(p) - {'text', 'actor', 'choice'} and str(p.get('text') or '').strip()
                     and p.get('actor') in sides + [None] and isinstance(p.get('choice', ''), str),
                     '当前待决每项须为 {{text, actor, choice}}，actor 取 {}'.format('、'.join(sides)))

    def same_point(self, have, given, who, base='存档'):
        """同一项两处说法不同就拒绝，逐项列出两边的值；不替用户择一。"""
        off = ['{}：{}读出 {}，{}给出 {}'.format(self.ENTRY[k], base, canon(have[k]), who, canon(given[k]))
               for k in self.ENTRY if k in have and k in given and canon(have[k]) != canon(given[k])]
        need(not off, '入场时点不符，不能放行：' + '；'.join(off) + '。请核实后更正声明，或换成正确的当前盘面存档')

    def entry_gaps(self, values, unknown=()):
        """还缺哪几项。天气只在过了天气节点才要，先手只在过了先手节点且剧本没有规定时才要。"""
        out = [k for k in ('turn', 'sop') if k not in values]
        sop, turn = values.get('sop'), values.get('turn')
        if 'first' not in values and (sop is None or sop > self.node_of('initiative')) \
                and not (turn is not None and self.fixed_first(turn)):
            out.append('first')
        if 'weather' not in values and 'weather' not in unknown and (sop is None or sop > self.node_of('weather')):
            out.append('weather')
        if 'pending' not in values and 'pending' not in unknown:
            out.append('pending')
        return out

    def entry_unknown(self, r, allowed):
        unknown = r.get('unknown') or []
        need(isinstance(unknown, list) and not set(map(str, unknown)) - set(allowed),
             'unknown 只能列 ' + '、'.join(allowed))
        need(not [k for k in unknown if r.get(k) is not None], 'unknown 里的项又给了值')
        return list(unknown)

    def entry_reply(self, sides):
        return {'turn': '当前回合（整数）', 'sop': 'nodes 里的节点号',
                'first': '本回合先手（{}）；还没决定写 null'.format('、'.join(sides)),
                'weather': '本回合已定的天气，文字或对象；还没到天气节点可省',
                'pending': [{'text': '当前待决或反应，只写双方都看得到的事实', 'actor': '该谁决定，可省', 'choice': '决定的名称，可省'}],
                'settled': '已结算到哪个回合，省略时按当前回合的前一回合',
                'unknown': ['确实不知道的项，只能是 ' + '、'.join(self.MAYBE)]}

    def do_entry(self):
        st, setup = self.step('entry'), self.result('setup')
        declared = bool(self.m.get('current'))
        if not declared and setup['source'] != 'provided':
            # 模组预置或按剧本书生成的初设就是剧本起点
            self.finish('entry', dict(mode='opening', entry=None), 'tool')
            self.save('auto', 'entry')
            return None
        have, sources, why, notes = self.save_point()
        first = self.turns()[0]
        if not declared and not (have.get('sop', 0) > 0 or have.get('turn', first) > first):
            self.finish('entry', dict(mode='opening', entry=None), 'tool',
                        '；'.join('{}没有核对：{}'.format(self.ENTRY[k], why[k]) for k in ('turn', 'sop') if k in why) or None)
            self.save('auto', 'entry')
            return None
        sides = read(self.data('victory'))['sides']
        body = dict(board=dict(path=setup['path'], sha256=setup['sha256']), scenario_start=dict(turn=first, sop=0),
                    from_save=have, unread=why, sides=sides,
                    nodes=[dict(sop=int(x['sop']), name=x['module_label']) for x in self.sop_rows()])
        if notes:
            body['notes'] = notes
        draft = st.get('draft') or dict(values={}, sources={}, unknown=[])
        reply = self.entry_reply(sides)
        if st.get('stage') == 'read':
            got = dict(have, **draft['values'])
            return self.issue('READ', 'entry', 'model', what='当前盘面的时点', given=draft['values'], images=st.get('images') or [],
                              items=self.entry_gaps(got, draft['unknown']),
                              reply={'items': {'项名（见 items）': {'value': '值，写法见 format', 'source': {'ref': '哪张图、哪枚标志'}}},
                                     'unknown': ['读不出的项，不要猜']}, format=reply,
                              rule='看玩家给的图或当前盘面，逐项读出 items 并写出处。读不出的写进 unknown。读出的值要经玩家确认才算数', **body)
        if st.get('stage') == 'confirm':
            got = dict(have, **draft['values'])
            return self.issue('ASK', 'entry', 'player', ask='下面是模型从盘面读出的时点，对不对？对的回 confirm；有错的同时给出正确的值',
                              values={k: dict(value=draft['values'][k], source=v['source'])
                                      for k, v in draft['sources'].items() if v['by'] == 'model_read'},
                              given={k: draft['values'][k] for k, v in draft['sources'].items() if v['by'] == 'player'},
                              missing=self.entry_gaps(got, draft['unknown']),
                              reply=dict({'confirm': True, '说明': '某项其实还没定或读错时写 null 去掉它', 'vsav': '存档给错了时，换成正确的当前盘面存档'}, **reply), **body)
        return self.issue('ASK', 'entry', 'player', ask='这是中途进入的棋局。当前盘面走到哪里了？',
                          missing=self.entry_gaps(have),
                          reply=dict(reply, read='想让模型看图读时写 true，或列出盘面截图的路径；读出的值还要你确认',
                                     vsav='存档给错了时，换成正确的当前盘面存档'),
                          rule='from_save 是工具从存档里读出的，已读出的可以不填；填了就要一致，不一致时不放行。'
                               'unread 是存档里读不出的项和原因', **body)

    def on_entry(self, ins, r):
        st = self.step('entry')
        if r.get('vsav') and ins['to'] == 'player':
            return self.use_current(r['vsav'])
        have, sources, _, _ = self.save_point()
        draft = st.get('draft') or dict(values={}, sources={}, unknown=[])
        if ins['kind'] == 'READ':
            items = r.get('items') or {}
            need(isinstance(items, dict) and not set(items) - set(ins['items']), '只报 items 里的项：' + '、'.join(ins['items']))
            unread = self.entry_unknown(r, ins['items'])
            for k, v in items.items():
                need(isinstance(v, dict) and v.get('value') is not None, self.ENTRY[k] + ' 须写成 {value, source}；读不出的写进 unknown')
                self.cited(v, self.ENTRY[k])
            left = [k for k in ins['items'] if k not in items and k not in unread]
            need(not left, '还有没答的：' + '、'.join(left))
            values = {k: v['value'] for k, v in items.items()}
            self.check_entry(values)
            self.same_point(have, values, '模型')
            draft['values'].update(values)
            draft['sources'].update({k: dict(by='model_read', source=v['source']) for k, v in items.items()})
            st.update(stage='confirm', draft=draft)
            self.m['open'] = None
            return
        values = {k: r[k] for k in self.ENTRY if r.get(k) is not None}
        unknown = self.entry_unknown(r, self.MAYBE)
        self.check_entry(values)
        self.same_point(have, values, '玩家')
        if st.get('stage') == 'confirm':
            need(r.get('confirm') is True, '模型读出的值须由玩家确认：回 confirm: true，有错的同时给出正确的值')
            for row in draft['sources'].values():
                if row['by'] == 'model_read':
                    row['confirmed_by'] = 'player'
        for k in set(unknown) | {k for k in self.ENTRY if k in r and r[k] is None}:     # 写 null 表示去掉先前读出的值
            draft['values'].pop(k, None)
            draft['sources'].pop(k, None)
        draft['values'].update(values)
        draft['sources'].update({k: dict(by='player') for k in values})
        draft['unknown'] = [k for k in self.MAYBE if k in set(draft['unknown']) | set(unknown) and k not in draft['values']]
        if r.get('read') and st.get('stage') != 'confirm':
            images = r['read'] if isinstance(r['read'], list) else []
            need(all(isinstance(x, str) and Path(x).is_file() and scan.inside(x, self.roots()) for x in images),
                 '截图须是项目目录或登记的查找目录之内的文件')
            if self.entry_gaps(dict(have, **draft['values']), draft['unknown']):
                st.update(stage='read', draft=draft, images=images)
                self.m['open'] = None
                return
        self.seal_entry(have, sources, draft)

    def seal_entry(self, have, read_by, draft):
        """各项齐了：合成 entry 一节。存档读得出的以存档为来源，其余按谁给的登记。"""
        values, sources = dict(draft['values'], **have), dict(draft['sources'], **read_by)
        unknown = [k for k in draft['unknown'] if k not in values]
        gaps = self.entry_gaps(values, unknown)
        need(not gaps, '入场时点还缺：' + '、'.join('{}（{}）'.format(self.ENTRY[k], k) for k in gaps)
             + '。天气和待决确实不知道的写进 unknown')
        turn, sop = values['turn'], values['sop']
        want = self.fixed_first(turn)
        if want:
            need(values.get('first') in (None, want), '入场时点不符，不能放行：本回合先手：剧本规定第 {} 回合为 {}，给出的是 {}'.format(
                turn, want, values.get('first')))
            if 'first' not in values:
                values['first'], sources['first'] = want, dict(by='scenario')
        due = self.node_of('weather')
        if sop < due:
            unknown = [k for k in unknown if k != 'weather']
        need(sop >= due or 'weather' not in values, '节点 {} 还没到天气节点（{}），本回合不应已有天气'.format(sop, due))
        first = self.turns()[0]
        before = turn - 1 if turn > first else None
        if 'settled' in values:
            need(first <= values['settled'] < turn, '已结算回合 {} 须早于当前回合 {}、不早于起始回合 {}'.format(
                values['settled'], turn, first))
        else:
            values['settled'], sources['settled'] = before, dict(by='derived', detail='当前回合的前一回合')
        sources.setdefault('first', dict(by='undecided'))
        for k in self.MAYBE:
            sources.setdefault(k, dict(by='unknown' if k in unknown else 'not_due'))
        # 没能与存档核对的时点：照给出的用，但写明没有核过
        why = self.save_point()[2]
        setup = self.result('setup')
        entry = dict(board={k: setup[k] for k in ('path', 'sha256', 'pieces')}, turn=turn, sop=sop,
                     node=self.sop_rows()[sop]['module_label'], first=values.get('first'), weather=values.get('weather'),
                     settled=values['settled'], pending=values.get('pending'), unknown=unknown,
                     unchecked={k: why[k] for k in ('turn', 'sop') if k in why},
                     sources={k: sources[k] for k in self.ENTRY})
        self.finish('entry', dict(mode='midgame', entry=entry), 'player')
        self.step('entry').pop('draft', None)

    # 可选规则：默认不启用。剧本书或结构化文本里列出的只是候选，用户确认的才算启用 ----------------
    def do_options(self):
        listed = read(self.data('victory')).get('options') or []
        need(isinstance(listed, list) and all(isinstance(x, str) and x.strip() for x in listed), '可选规则清单须为文字列表')
        found = [dict(option=x, source=self.result('data.victory').get('source')) for x in listed]
        if not found:
            self.finish('options', dict(by=None, candidates=[]), 'tool')
            self.save('auto', 'options')
            return None
        return self.issue('ASK', 'options', 'player', ask='资料里列有这些可选规则。默认都不启用，要启用哪几条？',
                          candidates=found, reply={'options': ['要启用的规则名；都不启用写空列表'],
                                                   'later': '先不定时写 true：只留作候选，推演中可以再声明'})

    def on_options(self, ins, r):
        found = ins['candidates']
        if r.get('later') is True:
            need(r.get('options') is None, 'later 与 options 只能给一个')
            return self.finish('options', dict(by=None, candidates=found), 'player')
        need(isinstance(r.get('options'), list) and all(isinstance(x, str) and x.strip() for x in r['options']),
             '需给出 options（规则名列表，都不启用写空列表），或 later: true')
        fold = lambda x: ' '.join(x.split()).casefold()
        known, on = {fold(c['option']): c['option'] for c in found}, []
        for x in r['options']:
            name = known.get(fold(x), ' '.join(x.split()))
            if name not in on:
                on.append(name)
        self.finish('options', dict(by='user', options=on, candidates=found), 'player')

    def do_memory(self):
        from . import package
        body = package.build(self)
        write(self.root / 'package.json', body)
        self.finish('memory', dict(file=str(self.root / 'package.json'), sha256=digest(body)), 'tool')
        self.m['ready'] = True
        self.m['seal'] = self.fingerprint()
        self.save('ready', self.m['seal'])
        return None

    def fingerprint(self):
        return digest({k: self.m['steps'][k].get('result') for k in self.order()})

    def ref(self):
        return dict(id=self.m['id'], project=str(self.root), seal=self.m['seal'])

    def files(self):
        out = []
        for k in self.order():
            res = self.m['steps'][k].get('result') or {}
            if res.get('path') and res.get('sha256') and res.get('size'):
                out.append((k, res['path'], res['sha256']))
        return out

    def verify(self):
        """启动档案是否完整可用。返回问题列表，空表示可以进入推演。"""
        m = self.loaded()
        problems = [TITLE[k] + ' 未完成' for k in self.order() if not self.done(k)]
        if problems:
            return problems
        if not m['ready'] or m['seal'] != self.fingerprint():
            problems.append('启动档案在封存后被改动')
        for step, path, want in self.files():
            p = Path(path)
            if not p.is_file():
                problems.append(TITLE[step] + ' 的文件不见了：' + path)
            elif scan.sha(p) != want:
                problems.append(TITLE[step] + ' 的文件内容已变化：' + path)
        pack = self.root / 'package.json'
        if not pack.is_file() or digest(read(pack)) != self.result('memory')['sha256']:
            return problems + ['交接包 package.json 不见了或已被改动']
        for name, entry in read(pack)['data'].items():
            f = self.root / entry['file']
            if not f.is_file():
                problems.append('缺数据文件 ' + entry['file'])
            elif digest(read(f)) != entry['sha256']:
                problems.append('数据文件已变化：' + entry['file'])
        return problems

    # 跨项目沿用 --------------------------------------------------------------
    def adopt(self, other, steps=None):
        """沿用另一个项目已完成的步骤。前提相同才沿用（同一套棋、同一模组或同一剧本），文件仍要在且未变。"""
        m = self.loaded()
        need(not m['ready'] and not m['open'], '已封存或有未结指令，不能再沿用')
        src = Startup(other)
        sm = src.loaded()
        took = []
        for name in STEPS:
            if name not in ADOPT or (steps and name not in steps) or self.done(name):
                continue
            # 中途的当前盘面不是剧本初设：自己登记了当前盘面的不取别人的初设，别人的当前盘面也不当初设沿用
            if name == 'setup' and (m.get('current') or sm.get('current') or (
                    (sm['steps'].get('entry') or {}).get('result') or {}).get('mode') == 'midgame'):
                continue
            base = ADOPT[name]
            if not (src.done(name) and src.done(base) and self.done(base)):
                continue
            a, b = self.result(base), src.result(base)
            same = a.get('sha256') == b.get('sha256') if base == 'module' else \
                all(str(a.get(k) or '').casefold() == str(b.get(k) or '').casefold() for k in set(a) | set(b)
                    if k in ('name', 'id', 'title'))
            if base == 'scenario':
                same = same and self.done('game') and src.done('game') and \
                    self.result('game')['name'].casefold() == src.result('game')['name'].casefold()
            if not same:
                continue
            res = copy.deepcopy(sm['steps'][name]['result'])
            if res.get('path') and res.get('size'):
                p = Path(res['path'])
                if not p.is_file() or scan.sha(p) != res['sha256']:
                    continue
            if name.startswith('data.'):
                part = name.split('.')[1]
                if not src.data(part).is_file():
                    continue
                write(self.data(part), read(src.data(part)))
                res['file'] = str(self.data(part))
            self.finish(name, res, sm['steps'][name].get('by'))
            self.step(name)['inherited'] = dict(project=str(src.root), startup=sm['id'], step=name)
            took.append(name)
        if took:
            self.save('adopt', dict(source=sm['id'], steps=took))
        return dict(adopted=took, status=self.status())


def gate(ref):
    """推演入口的闸门。ref 是项目目录，或 {project: ...}。启动阶段没有完成就抛错。"""
    project = ref.get('project') if isinstance(ref, dict) else ref
    need(project, '没有启动档案：每个项目都要先完成启动阶段（startup/cli.py）')
    s = Startup(project)
    need(s.m is not None, '项目没有启动档案：' + str(project))
    problems = s.verify()
    need(not problems, '启动阶段未完成，不能进入推演：' + '；'.join(problems[:6]))
    if isinstance(ref, dict) and ref.get('seal'):
        need(ref['seal'] == s.m['seal'], '启动档案与建局时登记的不是同一份')
    return s
