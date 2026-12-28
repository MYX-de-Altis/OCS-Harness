"""启动交接包：启动阶段存下的全部内容，以及推演阶段读取它们的唯一接口。

存：启动阶段封存时由 build() 写出 <项目>/package.json（格式见 package.schema.json），
    大块数据放在 <项目>/data/ 下，包里只记文件名和指纹。
读：推演阶段一律经 Package 读取，不直接打开 startup.json 或 data/ 下的文件。
    每个读取方法都标明是公共资料还是分方资料；for_seat(side) 给出某一方可以带走的全部内容。
包是只读的。启动阶段没有完成、封存后被改动、文件指纹不符时，open() 直接拒绝。Python 3.6+。
"""
import hashlib
import json
from pathlib import Path

from .scan import StartupError, need

SCHEMA = 'ocs.startup.package/1'
# 接口的全部读取项。public 双方相同；by_side 按阵营过滤后才能交给席位。
SECTIONS = {
    'summary': 'public', 'binding': 'public', 'rules': 'public', 'module': 'public', 'setup': 'public',
    'start': 'public', 'entry': 'public', 'victory': 'public', 'counters': 'public', 'map': 'public',
    'reinforcements': 'by_side', 'pack': 'public',
}
DATA = ('counters', 'map', 'reinforcements', 'victory')


def canon(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(x):
    return hashlib.sha256(canon(x).encode('utf8')).hexdigest()


def read(path):
    return json.loads(Path(path).read_text('utf8'))


def build(startup):
    """由已完成各步骤的启动档案生成交接包内容。只在封存时调用。"""
    r = {k: startup.result(k) for k in startup.m['steps'] if k != 'memory'}
    vic = read(startup.data('victory'))
    turns = vic.get('turns') or {}
    files = {}
    for name in DATA:
        data = read(startup.data(name))
        files[name] = dict(file='data/' + name + '.json', sha256=digest(data), visibility=SECTIONS[name],
                           source=r['data.' + name].get('source') or ','.join(r['data.' + name].get('sources', [])))
    opt = r['options']       # 用户确认过的可选规则才标 options_by；没确认时 options 只是读到的候选
    options = dict(options=opt['options'], options_by='user') if opt['by'] == 'user' else \
        dict(options=None if vic.get('options') is None else list(vic['options']))
    if opt['candidates']:
        options['options_candidates'] = opt['candidates']
    doc = lambda d: {k: d.get(k) for k in ('path', 'sha256', 'pages', 'url', 'same_as') if d.get(k) is not None}
    return dict(
        schema=SCHEMA, startup=startup.m['id'], series=startup.m['series'],
        game=r['game'], scenario=r['scenario'], sides=list(vic['sides']),
        rules=dict(series=startup.profile()['rules']['series'], game=doc(r['rules.game']),
                   scenario_book=doc(r['rules.scenario_book']), **options),
        module={k: r['module'][k] for k in ('name', 'version', 'vassal', 'path', 'sha256')},
        setup={k: r['setup'].get(k) for k in ('source', 'path', 'sha256', 'pieces', 'name') if r['setup'].get(k) is not None},
        # 起始时点。先手、起始回合在剧本没有写明时为 null，由推演阶段按规则决定，启动阶段不代双方决定
        start=dict(turn=turns.get('first'), last_turn=turns.get('last'), first_player=vic.get('first_player'),
                   date={k: vic['start_date'][k] for k in ('year', 'month', 'day')} if vic.get('start_date') else None,
                   pending=list(vic.get('pending') or []), constraints=list(vic.get('constraints') or [])),
        # 入场时点：中途入局时的当前时点；从开局进场时为 null。start 始终是剧本起点
        entry=r['entry'].get('entry'),
        # 回合查询工具和感知层的入参：数据包目录、区域文件、天气表，以及与清单一致的标识
        pack={k: r['pack'].get(k) for k in ('dir', 'id', 'version', 'sha256', 'origin', 'tables', 'sector', 'sector_sha256',
                                            'weather', 'weather_sha256')},
        data=files,
        inherited={k: v['inherited'] for k, v in startup.m['steps'].items() if v.get('inherited')})


class Package:
    """推演阶段读取启动成果的接口。"""

    def __init__(self, project, body, seal):
        self.root, self.body, self.seal = Path(project), body, seal
        self._cache = {}

    @classmethod
    def open(cls, project, seal=None):
        """打开并核对。project 是项目目录；seal 给出时还要求与建局时登记的是同一份。"""
        from . import core
        s = core.gate(dict(project=str(project), seal=seal) if seal else str(project))
        body = read(s.root / 'package.json')
        need(body.get('schema') == SCHEMA and body.get('startup') == s.m['id'], '交接包与启动档案不是同一份')
        return cls(s.root, body, s.m['seal'])

    # 身份 ------------------------------------------------------------------
    def ref(self):
        """登记到对局里的引用：凭它可以再次打开并核对同一份包。"""
        return dict(id=self.body['startup'], project=str(self.root), seal=self.seal)

    def binding(self):
        """公共接口 ctx 里与资料有关的不透明标识。"""
        b = self.body
        # module_id、pack_id、pack_version 取自数据包清单：turn_tools 查表时要求三者与清单一致
        return dict(module_id=b['pack']['id'], scenario_id=b['scenario'].get('id') or b['scenario'].get('title'),
                    pack_id=b['pack']['id'], pack_version=b['pack']['version'],
                    # 用户确认过的清单另计入 options_by：同一份清单，启用与只作候选不是同一规则版本。没有确认的照旧
                    rules_rev=digest([b['rules']['series'], b['rules']['game'].get('sha256'),
                                      b['rules']['scenario_book'].get('sha256'), b['rules']['options']]
                                     + [x for x in (b['rules'].get('options_by'),) if x])[:12])

    def summary(self):
        b = self.body
        return dict(startup=b['startup'], seal=self.seal, game=b['game']['name'], scenario=b['scenario'],
                    sides=b['sides'], module='{} {}'.format(b['module']['name'], b['module']['version']),
                    rules=b['rules']['series'], start=b['start'],
                    data={k: dict(visibility=v['visibility'], source=v['source']) for k, v in b['data'].items()})

    # 公共资料 --------------------------------------------------------------
    def sides(self):
        return list(self.body['sides'])

    def rules(self):
        return dict(self.body['rules'])

    def module(self):
        return dict(self.body['module'])

    def setup(self):
        return dict(self.body['setup'])

    def start(self):
        return dict(self.body['start'])

    def entry(self):
        """中途入局的入场时点（字段见 OUTPUT.md）。从开局进场，或这一节加入之前封存的旧包，返回 None。"""
        got = self.body.get('entry')
        return json.loads(json.dumps(got)) if got else None

    def entry_start(self):
        """角色入场 enter(start=...) 所需的当前时点；没有中途信息时返回 None，调用方照剧本开局点入场。

        turn、sop、first 三项直接作 start（先手未定时 first 为 None）；其余是可用的附带信息：
        weather、settled、pending（没有值的见 unknown）、board（当前盘面存档及指纹）、sources、unchecked。"""
        e = self.entry()
        return e and {k: e[k] for k in ('turn', 'sop', 'first', 'weather', 'settled', 'pending', 'board',
                                        'unknown', 'unchecked', 'sources')}

    def pack(self):
        """数据包目录和区域文件。pack_dir 传给 turn_tools.run 和 perception；sector_path 传给 perception.gen_pack.generate。

        sector_path 为 None 表示本局没有标定过的区域文件。清单或区域文件在封存后被改动时拒绝。
        weather_path、weather_sha256 是封存时登记的天气表及其文件指纹，数据包没有天气表时为 None；
        这一项加入之前封存的旧交接包没有登记，返回里不带这两个键（按“没有登记”处理）。天气表被改动时拒绝。
        """
        from . import scan
        k = self.body['pack']
        manifest = Path(k['dir']) / 'pack.json'
        need(manifest.is_file() and scan.sha(manifest) == k['sha256'], '数据包清单已变化：' + str(manifest))
        if k['sector']:
            need(Path(k['sector']).is_file() and scan.sha(k['sector']) == k['sector_sha256'], '区域文件已变化：' + k['sector'])
        out = dict(pack_dir=k['dir'], sector_path=k['sector'], id=k['id'], version=k['version'], origin=k['origin'],
                   tables=list(k['tables']))
        if 'weather' in k:
            if k['weather']:
                need(Path(k['weather']).is_file() and scan.sha(k['weather']) == k.get('weather_sha256'),
                     '天气表已变化：' + k['weather'])
            out.update(weather_path=k['weather'], weather_sha256=k.get('weather_sha256'))
        return out

    def _data(self, name):
        if name not in self._cache:
            entry = self.body['data'][name]
            data = read(self.root / entry['file'])
            need(digest(data) == entry['sha256'], '数据文件已变化：' + entry['file'])
            self._cache[name] = data
        return self._cache[name]

    def victory(self):
        v = self._data('victory')
        return dict(conditions=v['conditions'], turns=v.get('turns'), first_player=v.get('first_player'),
                    notes=v.get('notes'))

    def counters(self, names=None):
        """算子的印刷数值。names 给出时只取这些（不分大小写），查不到的列在 missing 里。"""
        items = self._data('counters')['items']
        if names is None:
            return dict(items=list(items.values()), missing=[])
        hit = [items[n.casefold()] for n in names if n.casefold() in items]
        return dict(items=hit, missing=[n for n in names if n.casefold() not in items])

    def counter(self, name):
        return self._data('counters')['items'].get(name.casefold())

    def map(self, board=None, hexes=None):
        """地图格的地形。board、hexes 给出时过滤。返回里带作战区域和地形表的补充项。"""
        m = self._data('map')
        rows = m['hexes']
        rows = list(rows.values()) if isinstance(rows, dict) else list(rows)
        if board is not None:
            rows = [h for h in rows if h.get('board') == board]
        if hexes is not None:
            want = {str(h) for h in hexes}
            rows = [h for h in rows if str(h.get('hex')) in want]
        return dict(hexes=rows, areas=m.get('areas', []), terrain_extra=m.get('terrain_extra', []),
                    source=m.get('source', 'model_read'))

    # 分方资料 --------------------------------------------------------------
    def reinforcements(self, side, when=None):
        """某一方看得到的增援与撤回日程。side 必须给出；when 给出时只取该时间的行。"""
        need(side in self.body['sides'], '未知阵营 ' + str(side))
        rows = [r for r in self._data('reinforcements')['rows'] if r['side'] in (side, 'public')]
        if when is not None:
            rows = [r for r in rows if str(r['when']) == str(when)]
        return rows

    def for_seat(self, side):
        """一个席位可以带走的启动成果：公共资料加上本方的分方资料。不含启动对话，也不含对方的分方资料。"""
        need(side in self.body['sides'], '未知阵营 ' + str(side))
        return dict(schema='ocs.startup.seat/1', viewer=side, ref=self.ref(), binding=self.binding(),
                    summary=self.summary(), rules=self.rules(), module=self.module(), setup=self.setup(),
                    start=self.start(), entry=self.entry(), pack=self.pack(), victory=self.victory(), reinforcements=self.reinforcements(side),
                    data=dict(counters=str(self.root / self.body['data']['counters']['file']),
                              map=str(self.root / self.body['data']['map']['file'])))

    def read(self, section, side=None, **query):
        """按名称读取一项，供命令行和工具目录使用。"""
        need(section in SECTIONS, '没有这一项：{}。可读的有 {}'.format(section, '、'.join(sorted(SECTIONS))))
        if SECTIONS[section] == 'by_side':
            need(side, section + ' 是分方资料，须给出阵营')
            return getattr(self, section)(side, **query)
        return getattr(self, section)(**query)

    # 记忆库 ----------------------------------------------------------------
    def memory_patch(self, state):
        """把启动成果写成记忆库补丁。state 是记忆库当前状态；只写该库视角一方可见的内容。"""
        b = self.body
        rec = state['records']
        rules = next(k for k, r in rec.items() if r['kind'] == 'rules' and r['until'] is None)
        camp = next(k for k, r in rec.items() if r['kind'] == 'campaign' and r['until'] is None)
        sc = b['scenario']
        title = ' '.join(x for x in (sc.get('id'), sc.get('title')) if x)
        vic = self.victory()
        book = Path(b['rules']['scenario_book']['path']).name
        support = [dict(row) for row in state.get('support', []) if not str(row.get('id', '')).startswith('SU-')]
        viewer = state['viewer']
        rows = self.reinforcements(viewer) if viewer in b['sides'] else []
        for n, row in enumerate(rows):
            units = '、'.join('{}×{}'.format(u['name'], u.get('count', 1)) for u in row['units'])
            support.append(dict(id='SU-ARR-{:03d}'.format(n + 1), type='arrival', side=viewer, refs='',
                                source='{} p.{}'.format(book, (row.get('source') or {}).get('page', '?')),
                                text='{} {}：{}{}'.format(row['when'], row.get('kind', 'arrival'), units,
                                                         '，' + row['entry'] if row.get('entry') else ''),
                                since=state['seq'], until=''))
        last = str((vic.get('turns') or {}).get('last') or '')
        return dict(
            expected_seq=state['seq'], source='startup ' + b['startup'], reason='启动阶段录入规则组合、战役和增援日程',
            player_decision='启动档案 {}：玩家指定 {} / {}'.format(b['startup'], b['game']['name'], title),
            changes=[
                dict(id=rules, expect_rev=rec[rules]['rev'], data=dict(
                    series=b['rules']['series'], game_specific=[Path(b['rules']['game']['path']).name],
                    scenario_overrides=[book + ' ' + title], enabled_options=list(b['rules']['options'] or []) if b['rules'].get('options_by') == 'user' else [],
                    coverage='startup ' + b['startup'], missing=[])),
                dict(id=camp, expect_rev=rec[camp]['rev'], title=title or b['game']['name'], data=dict(
                    module='{} {}'.format(b['module']['name'], b['module']['version']), layout=title,
                    victory='；'.join(c['text'] for c in vic['conditions'])[:2000],
                    turn_limit=int(last) if last.isdigit() else 0))],
            support=support)
