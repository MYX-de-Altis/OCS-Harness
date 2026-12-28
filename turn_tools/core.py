"""Shared read-only contracts. Only the host supplies a projection of the game."""
import csv
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


RULES = read(ROOT / 'vassal/rules/ocs43.json')
with (ROOT / 'memory-design/sop.csv').open(encoding='utf-8-sig', newline='') as file:
    SOP = list(csv.DictReader(file))


def require(condition, why):
    if not condition:
        raise ValueError(why)


def natural(x):
    return type(x) is int and x >= 0


def number(x):
    return type(x) in (int, float) and 0 <= x < float('inf')


def known(document, path):
    if any(path[:len(p)] == p for p in document.get('unknown', [])):
        return None
    value = document
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


class Query:
    def __init__(self, ctx, source, *, pack_dir=None, ask=None):
        self.ctx = ctx
        self.clock = ctx['clock']
        self.src = source if source is not None else {}
        require(len(set(ctx['sides'])) == 2 and all(
            s in ctx['sides'] for s in (ctx['side'], ctx['viewer'])), 'bad sides')
        for s in [ctx['actor'], self.clock['first']]:
            require(s is None or s in ctx['sides'], 'bad actor or first')
        require(ctx['point'] != 'after_event' or ctx.get('event_id'), 'event_id required')
        if source is not None:
            require(source.get('ctx') == ctx, 'source.ctx differs from the current read point')
            require(ctx['snapshot'] or ctx['mode'] == 'trial', 'live source must have a snapshot')
        bound = self.src.get('pack_dir')
        if bound is not None and pack_dir is not None:
            require(Path(bound).resolve() == Path(pack_dir).resolve(), 'conflicting pack_dir')
        self.pack_dir = pack_dir if pack_dir is not None else bound
        self.ask = ask
        self.refs = ['sop:{}:{}'.format(self.clock['turn'], self.clock['sop'])]
        if ctx['snapshot']:
            self.refs.append('snapshot:' + ctx['snapshot'])
        self.refs.append('rules:' + ctx['rules_rev'])
        self.gaps = []

    def gap(self, code, *path):
        entry = dict(code=code, path=list(path), reason=code.replace('_', ' '))
        if entry not in self.gaps:
            self.gaps.append(entry)

    def noted(self, *path):
        """盘面投影在 projection_missing 里写明、且关系到 path 的缺口，原样记为本次结果的缺口。

        用到这项来源的工具在用到时调用。缺口的路径是 path 的开头（更笼统），或 path 是它的开头（其中一部分）都算。"""
        path = [str(k) for k in path]
        for g in self.src.get('projection_missing', []):
            n = min(len(path), len(g['path']))
            if g['path'][:n] == path[:n] and g not in self.gaps:
                self.gaps.append(g)

    def result(self, data, useful=False):
        return dict(coverage=('partial' if useful else 'unknown') if self.gaps else 'complete',
                    gaps=self.gaps, evidence=sorted(set(self.refs)), data=data)

    def table(self, key):
        if self.pack_dir is None and self.ask is not None:
            self.pack_dir = self.ask('本项目的数据包目录在哪里（包含 pack.json）？')
        if self.pack_dir is None or not str(self.pack_dir).strip():
            self.gap('missing_pack_dir', 'pack_dir')
            return {}
        folder = Path(self.pack_dir).expanduser().resolve()
        if not (folder / 'pack.json').is_file():
            self.gap('missing_pack_manifest', 'pack_dir')
            return {}
        manifest = read(folder / 'pack.json')
        if (self.ctx['pack_id'] != manifest['id'] or self.ctx['pack_version'] != manifest['version']
                or self.ctx['module_id'] != manifest['id']):
            self.gap('pack_mismatch', key)
            return {}
        name = manifest.get('files', {}).get(key)
        if not name or not (folder / name).is_file():
            self.gap('missing_pack_table', 'files', key)
            return {}
        table = (folder / name).resolve()
        require(folder in table.parents, 'table path outside pack_dir')
        self.refs.append('{}@{}:{}'.format(manifest['id'], manifest['version'], key))
        return read(table)

    def row(self, supplied=None):
        rows = self.src.get('sop', SOP)
        n = self.clock['sop']
        require(n < len(rows) and int(rows[n]['sop']) == n, 'invalid SoP')
        row = rows[n]
        if supplied is not None:
            require(int(supplied['sop']) == n and all(
                k in row and str(v) == str(row[k]) for k, v in supplied.items()), 'SoP row mismatch')
        self.refs.append('sop.csv:' + row['segment'] if rows is SOP else self.src['sop_ref'])
        return row

    def actor(self, row):
        if row['segment_actor'] not in ('first', 'second'):
            return self.ctx['actor']
        first = self.clock['first']
        if first is None:
            return None
        return first if row['segment_actor'] == 'first' else next(
            s for s in self.ctx['sides'] if s != first)

    def events(self):
        events = self.src.get('events')
        if events is None:
            self.gap('missing_event_ledger', 'events')
            return {}
        result = {}
        seen = set()
        for e in events:
            require(e['id'] and e['id'] not in seen, 'duplicate event id')
            seen.add(e['id'])
            require(natural(e['turn']) and e['turn'] > 0 and natural(e['sop']), 'invalid event clock')
            if e.get('turn') == self.clock['turn'] and e.get('sop') == self.clock['sop']:
                result[e['id']] = e
        return result

    def conditions(self, tests):
        """Flat facts are host observations, never supplied by an option request."""
        missing = False
        for k, expected in tests.items():
            value = self.src.get('facts', {}).get(k)
            if value is None or self.src['facts'].get('known:' + k) is False:
                self.gap('unknown_fact', 'facts', k)
                missing = True
            elif type(value) != type(expected) or value != expected:
                return False
        return None if missing else True
