"""SETTLE and L4 share evidence, never the verdict."""
from copy import deepcopy
from pathlib import Path

from loop.runtime import Yield
from model.core import digest, need, read, write
from vassal.victory import score
from vassal import victory_table
from .observations import _call


def effective_rev(base, rows):
    """本局现行规则版本：封存的规则版本加上用户中途声明的可选规则。没有声明时就是封存的版本。
    rows 取自 roles.options.enabled；启动包里的可选规则已算在封存版本内。"""
    more = sorted(r['option'] for r in rows if r['by'] == 'user')
    return digest([base, more])[:12] if more else base


def current_rev(pkg):
    from roles import options
    return effective_rev(pkg.binding()['rules_rev'], options.enabled(pkg.root, pkg))


class Settlement:
    """The scenario and rule version are supplied by the trusted host, never by MODEL.

    rules_rev 是封存的规则版本（与对局登记核对用）；effective_rev 另算入用户声明的可选规则，写进计分读点和证据。"""
    def __init__(self, scenario, rules_rev, observe, pending=None, provenance=None):
        need(rules_rev, '缺少已核定的计分规则版本')
        need(scenario or pending, '缺少胜负表')
        self.scenario = deepcopy(scenario)
        self.rules_rev, self.observe = rules_rev, observe
        self.pending, self.provenance = list(pending or []), list(provenance or [])
        self.effective_rev, self.options, self.skipped = rules_rev, [], []
        self.pkg = self.certified = None

    @classmethod
    def from_package(cls, pkg, observe, certified=None):
        """胜负表取自启动交接包 Package.victory()，规则版本取 Package.binding()。条文转不成计分条件时 SETTLE 停下待核。
        只计已启用可选规则的条文（roles.options.enabled）；未启用而略过的列在 skipped，并写进每次的计分证据。"""
        table, rows = cls.table(pkg, certified)
        out = cls(table['scenario'], pkg.binding()['rules_rev'], observe, table['pending'], table['provenance'])
        out.pkg, out.certified = pkg, deepcopy(certified)
        out.adopt(table, rows)
        return out

    @staticmethod
    def table(pkg, certified):
        from roles import options
        rows = options.enabled(pkg.root, pkg)
        return options.score_table(pkg, certified, options.names(rows)), rows

    def adopt(self, table, rows):
        self.scenario, self.pending = deepcopy(table['scenario']), list(table['pending'])
        self.provenance, self.skipped = list(table['provenance']), deepcopy(table['skipped'])
        self.options = [r['option'] for r in rows]
        self.effective_rev = effective_rev(self.rules_rev, rows)

    def refresh(self):
        """按现行的可选规则重建计分表，返回是否有变化。每次 SETTLE 开始时自动调用。
        只影响之后的结算：已存档的计分证据和已结算的回合不改。直接用计分表构造的（没有交接包）不变。"""
        if self.pkg is None:
            return False
        table, rows = self.table(self.pkg, self.certified)
        if [r['option'] for r in rows] == self.options:
            return False
        self.adopt(table, rows)
        return True


    def assess(self, payload):
        ins = payload['instruction']
        state = payload['status']
        sc = self.scenario
        need(sc is not None and not self.pending, '胜负表待核，不能计分')
        need(payload['scenario'] == sc['scenario'] and set(payload['sides']) == set(sc['sides']),
             '胜负表与剧本或阵营不符')
        need(ins['snapshot'] and ins['snapshot'] == state['snapshot'] and ins['clock'] == state['clock'],
             '指令与计分读点不符')
        point = dict(game=payload['game'], branch=payload['branch'], viewer=payload['side'],
                     scenario=sc['scenario'], rules_rev=self.effective_rev, snapshot=ins['snapshot'],
                     turn=ins['clock']['turn'], sop=ins['clock']['sop'])
        view = deepcopy(self.observe(dict(point)))
        need(view and all(view.get(k) == v for k, v in point.items()), '计分证据不在当前读点')
        need(view.get('provider') and not view['provider'].lower().startswith('model') and view.get('source'),
             '缺少独立计分证据来源')
        facts = dict(turn=point['turn'], certified=[])
        for section in ('control', 'counts'):
            if section in view.get('certified', []):
                facts[section] = {k: v for k, v in view.get(section, {}).items() if v is not None}
                facts['certified'].append(section)
        result = score(sc, facts)
        evidence = dict(point=point, provider=view['provider'], source=view['source'],
                        scenario=sc, facts=facts, result=result,
                        attribution=victory_table.attribution(sc, result),
                        options=list(self.options), skipped=deepcopy(self.skipped))
        return dict(evidence, id='score-' + digest(evidence))

    def __call__(self, payload):
        need(payload['instruction']['kind'] == 'SETTLE', '计分结算仅用于 SETTLE')
        self.refresh()
        if self.pending:
            raise Yield('score_table_pending', 'operator', missing=self.pending)
        assessment = self.assess(payload)
        result = assessment['result']
        if result['status'] == 'insufficient' or result['unknown']:
            raise Yield('score_incomplete', 'operator', missing=result['unknown'])
        folder = Path(payload['work']) / 'archive'
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (assessment['id'] + '.json')
        if path.exists():
            need(read(path) == assessment, '同一计分引用已有不同内容')
        else:
            temp = path.with_suffix('.tmp')
            write(temp, assessment)
            temp.replace(path)
        facts = {'victory.evidence': assessment['id'], 'victory.status': result['status'],
                 'victory.winner': result['winner'], 'victory.vp': result['vp'],
                 'victory.skipped': [{k: x[k] for k in ('id', 'option', 'why')} for x in self.skipped]}
        return dict(final=result['status'] == 'decided', events=[assessment['id']], facts=facts)


def assess_l4(assessment, specs, states=None):
    """Evaluate the current L4 specifications without publishing a plan or declaring a winner."""
    p, result, inputs = assessment['point'], assessment['result'], assessment['facts']
    need(assessment['id'] == 'score-' + digest({k: v for k, v in assessment.items() if k != 'id'})
         and score(assessment['scenario'], inputs) == result, '计分依据或结论已变化')
    need(specs and all(k == g['id'] and g['level'] == 'L4' for k, g in specs.items())
         and set(states or {}) <= set(specs), '需显式绑定 L4 目标和版本')
    values = dict(counts=inputs.get('counts', {}), score_ref=assessment['id'])
    unknown = []
    if result['vp'] is not None:
        values['vp'] = result['vp']
    else:
        unknown.append(['values', 'vp'])
    facts = dict(snapshot=p['snapshot'], viewer=p['viewer'], provider=assessment['provider'],
                 clock=dict(turn=p['turn'], sop=p['sop'], point='end'), values=values, unknown=unknown,
                 hexes={h: dict(control=side) for h, side in inputs.get('control', {}).items()})
    # SETTLE does not accept a SURVEY/CLOSE report. Only produce dependency notifications.
    frame = _call('evaluate', dict(specs=specs, states=states or {}, facts=facts, instruction=None))
    frame.update(score_ref=assessment['id'], point=p, facts=facts)
    return frame
