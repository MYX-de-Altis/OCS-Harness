"""本回合天气的登记处：入场以后，用户对着盘面当场说明的天气记在这里，盘面投影据此补齐。Python 3.6+。

  python -B roles/cli.py confirm-weather 项目 天气.json --session 会话 --reason 用户原话
  天气.json   {区: {ground, flight}}，区名和取值同数据包天气表，地面也可写表上的名称。只写确认过的栏，没写的照旧报缺

  declare(project, caller, value, words)     登记，返回 {turn, sop, sides, weather, by, source_ref, left}
  WeatherBook(project, side, branch)         作 BoardProjection 的 weather：(turn, snapshot) → {value, source_ref} 或 None

谁能登记：对弈者、主导者的主会话，观察者局的协调者会话（各席一并登记）。分方会话和子任务背后没有用户，不收。这里只核会话，和
request-answer 一样不核是不是真人，所以来源写明 user:weather:…，不冒充执行账核实过的天气骰；执行账有天气骰时以骰为准，不收声明。
什么时候有效：同一回合，且登记时的盘面就是此刻的盘面，或经席位库里已确认的回执走到此刻。撤回重来、手工走子之后须重新确认。
同一回合再登记一次，以最后一次为准，整份替换。与记录板标志不同时投影列为矛盾，不择一。
"""
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from roles import access, scoped_host, state                 # noqa: F401  scoped_host 把 loop/ 放上搜索路径
from roles.integration.model_channel import seat_file
from roles.state import RoleError
from model import brief
from scoped_view import read_formal


def _run(project, side, branch):
    ws, _ = state.session_modules()
    project = Path(str(project)).resolve()
    return ws.layout(project, ws.load(project), side, branch)['run']


class WeatherBook(object):
    def __init__(self, project, side, branch='main'):
        self.project, self.side, self.branch = project, side, branch
        self.path = seat_file(project, dict(side=side, branch=branch), 'weather.sqlite')

    def rows(self, turn=None):
        """登记过的声明，先后为序。"""
        if not self.path.is_file():
            return []
        with closing(sqlite3.connect(str(self.path), timeout=30)) as db:
            rows = [dict(json.loads(body), n=n) for n, body in db.execute('select n,body from said order by n')]
        return [r for r in rows if turn in (None, r['turn'])]

    def _add(self, row):
        with closing(sqlite3.connect(str(self.path), timeout=30)) as db, db:
            db.execute('create table if not exists said(n integer primary key autoincrement, body text)')
            return db.execute('insert into said(body) values(?)', (json.dumps(row, ensure_ascii=False, sort_keys=True),)).lastrowid

    def _trail(self, snapshot):
        """此刻的盘面，以及经已确认回执走到这里的各个盘面。"""
        asked, back = {}, {}
        with closing(sqlite3.connect(Path(str(_run(self.project, self.side, self.branch))).resolve().as_uri() + '?mode=ro', uri=True)) as db:
            for kind, text in db.execute("select kind,body from journal where kind in ('instruction','report') order by n"):
                row = json.loads(text)
                if kind == 'instruction':
                    asked[row.get('id')] = row.get('snapshot')
                elif row.get('status') == 'confirmed' and row.get('snapshot') and asked.get(row.get('id')) not in (None, row['snapshot']):
                    back[row['snapshot']] = asked[row['id']]
        seen = [snapshot]
        while back.get(seen[-1]) not in [None] + seen:
            seen.append(back[seen[-1]])
        return seen

    @staticmethod
    def ref(row):
        return 'user:weather:{}@T{}.{}:{}'.format(row['n'], row['turn'], row['sop'], row['snapshot'][:12])

    def __call__(self, turn, snapshot):
        rows = self.rows(turn)
        trail = self._trail(snapshot) if rows else []
        row = next((r for r in reversed(rows) if r['snapshot'] in trail), None)
        return dict(value=row['value'], source_ref=self.ref(row)) if row else None


def _table(project, s):
    from host_adapter.board_projection import base
    from startup.package import Package
    try:
        got = base.Pack(Package.open(Path(str(project)).resolve(), s['startup']['seal']).pack()['pack_dir']).get('weather')
    except base.PerceptionError:
        got = None
    if not got:
        raise RoleError('数据包没有天气表，天气声明没有可对照的分区和取值', 'no_weather_table')
    return got


def _checked(w, value):
    """声明 → 统一写成天气表的键。认不得的区、栏、取值即拒绝。"""
    bad = lambda why: RoleError('天气声明不合格：' + why, 'bad_weather')
    if not isinstance(value, dict) or not value:
        raise bad('写成 {区: {ground, flight}}，区取 ' + '、'.join(sorted(w['regions'])))
    grounds = {str(name).casefold(): k for k, v in w['states'].items() for name in (k, v.get('label', k))}
    out = {}
    for zone, row in value.items():
        if zone not in w['regions'] or not isinstance(row, dict) or not row or set(row) - {'ground', 'flight'}:
            raise bad('“{}”须是 {} 之一，只收 ground、flight'.format(zone, '、'.join(sorted(w['regions']))))
        out[zone] = {}
        for k, v in row.items():
            got = grounds.get(str(v).casefold()) if k == 'ground' else v if isinstance(v, str) and v in w['flight'] else None
            if got is None:
                raise bad('{} 的 {} 须取 {}'.format(zone, k, '、'.join(sorted(w['states'] if k == 'ground' else w['flight']))))
            out[zone][k] = got
    return out


def declare(project, caller, value, words):
    """登记用户对本回合天气的声明。由可信界面在用户明说之后调用。各席都核过才写。"""
    access.guard(project, caller, 'query')
    play = state.read_state(project)
    if caller['kind'] not in ('main', 'coordinator'):
        raise RoleError('只有主会话（观察者局为协调者）的用户可以确认天气', 'wrong_role')
    if not isinstance(words, str) or not words.strip():
        raise RoleError('须写明用户原话', 'bad_weather')
    sides = [caller['side']] if caller['kind'] == 'main' else sorted(play['sessions']['seats'])
    todo = []
    for side in sides:
        s = read_formal(_run(project, side, caller['branch']))['state']
        clock, w = s['clock'], _table(project, s)
        clean = _checked(w, value)
        if not brief.public(words, side, clock):
            raise RoleError('原话含路径或非公开内容，没有保存', 'not_public')
        due = next(int(r['sop']) for r in s['sop'] if r['segment'] == 'weather')
        if clock['sop'] < due:
            raise RoleError('本回合还没到天气节点 {}，天气还没有掷'.format(due), 'weather_not_due')
        if (s.get('turn_weather') or {}).get(str(clock['turn'])):
            raise RoleError('执行账已有第 {} 回合核实过的天气骰，以它为准'.format(clock['turn']), 'weather_known')
        if not s['snapshot']:
            raise RoleError('席位没有登记当前盘面', 'no_board')
        todo.append((side, dict(turn=clock['turn'], sop=clock['sop'], snapshot=s['snapshot'], value=clean, by='user', words=words,
                                session_id=caller['session_id'], epoch=caller['epoch'], at=int(time.time()))))
    refs = {}
    for side, row in todo:
        book = WeatherBook(project, side, caller['branch'])
        last = (book.rows() or [{}])[-1]
        if any(last.get(k) != row[k] for k in ('turn', 'snapshot', 'value')):       # 同样的话重复登记只算一次
            last = dict(row, n=book._add(row))
        refs[side] = book.ref(last)
    return dict(turn=row['turn'], sop=row['sop'], sides=sides, weather=clean, by='user', source_ref=refs,
                left=['{}.{}'.format(z, k) for z in sorted(w['regions']) for k in ('ground', 'flight') if k not in clean.get(z, {})])
