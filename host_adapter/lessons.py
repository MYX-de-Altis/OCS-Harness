"""Optional read-only lookup through the existing review command, outside the model tool list."""
import datetime
import json
import re
from pathlib import Path
import subprocess
import sys
import tempfile

from model import brief, core
from model.core import need


DATE = re.compile(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}$')


class Lessons:
    def __init__(self, db, match, rules_version, overridden_rules=(), limit=5, today=None):
        """today: 'YYYY-MM-DD', a callable returning one, or None for the date at each query."""
        self.db = Path(db).resolve()
        need(match and rules_version and type(limit) is int and limit > 0, '经验查询缺少对局、规则或条数')
        need(today is None or callable(today) or isinstance(today, str) and DATE.match(today),
             '经验查询的 today 须为 YYYY-MM-DD')
        self.match, self.rules_version = match, rules_version
        self.overridden_rules, self.limit = list(overridden_rules), limit
        self.today = today

    def _today(self):
        # Always explicit in the context, so expiry never depends on the review tool's own clock.
        # A resolver that cannot tell the date is unknown, not "now".
        if self.today is None:
            day = datetime.date.today().isoformat()
        else:
            day = self.today() if callable(self.today) else self.today
        need(isinstance(day, str) and DATE.match(day), '经验查询的 today 须为 YYYY-MM-DD')
        return day

    def parts(self, state):
        ins, clock = state['open'], state['clock']
        facts = state['facts']
        ctx = dict(game=state['game'], side=state['side'], scenario=state.get('scenario'),
                   module=state.get('module'), match=self.match, rules_version=self.rules_version,
                   branch=state['branch'], clock=clock, level=ins['level'], today=self._today(),
                   segment=state['sop'][clock['sop']]['segment'], overridden_rules=self.overridden_rules,
                   facts={k: v for k, v in facts.items() if v is not None
                          and facts.get('known:' + k) is not False and brief.public({k: v}, state['side'], clock)})
        # review.cli expects a file, not stdin. Never pass model-supplied paths or raw task packets.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'context.json'
            core.write(path, ctx)
            raw = subprocess.check_output(
                [sys.executable, '-B', str(core.H / 'review' / 'cli.py'), 'lesson',
                 str(self.db), 'search', str(path), '--limit', str(self.limit)],
                stderr=subprocess.PIPE, timeout=20)
        hits = json.loads(raw.decode('utf8'))
        need(hits.get('authority') == 'advisory', '经验查询的来源不符')
        lessons = []
        for rec in hits['lessons']:
            if rec.get('status') != 'verified' or rec.get('advisory') is not True:
                continue
            row = {k: rec[k] for k in ('id', 'rev', 'statement', 'scope', 'boundaries',
                                       'unchecked_assumptions', 'counterexamples')}
            row['source_ref'] = 'lesson:{}@{}'.format(rec['id'], rec['rev'])
            if brief.public(row, state['side'], clock):
                lessons.append(row)
        if not lessons:
            return []
        return [dict(section='T6', required=False, viewer=state['side'], snapshot=state['snapshot'],
                     source_ref='lessons:' + core.digest(lessons), body=dict(lessons=lessons))]
