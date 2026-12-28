"""Inputs come from the trusted host, never a model."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys

from model.core import need


def _call(op, data):
    cmd = [sys.executable, '-B', str(Path(__file__).with_name('_worker.py')), op]
    p = subprocess.run(cmd, input=json.dumps(data).encode('utf8'), stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=60)
    need(p.returncode == 0, p.stderr.decode('utf8', 'replace')[:500])
    return json.loads(p.stdout.decode('utf8'))


def review_return(root, side, returned, branch='main', base=None, packet=None):
    """packet: the opponent's relay packet. Without it the session looks one up in shared by sha256."""
    return _call('rewind', dict(root=str(root), side=side, returned=str(returned),
                                branch=branch, base=str(base) if base else None,
                                packet=str(packet) if packet else None))


def accept_return(rt, review, verify):
    """verify checks independent replay evidence, side, clock and pending authority."""
    rt.sch.load()
    s = rt.sch.s
    ins = s.get('open') or {}
    file = review['returned']
    need(Path(rt.db).resolve() == Path(review['run']), '交档与对局库不符')
    need(review['identity'] == '/'.join([review['game_id'], s['side'], s['branch']]), '交档席位不符')
    if s['snapshot'] == file['sha256']:
        return dict(state='unchanged')
    need(review['verdict'] == 'advanced' and review['current'] == s['snapshot']
         and s['clock'] == review['clock'], '回档或读点已改变')
    report = dict(id=ins.get('id'), returned=True, snapshot=file['sha256'])
    need(ins.get('kind') == 'WAIT' and ins.get('to') in s['sides'] and ins['to'] != s['side']
         and review['suggest']['applies'] and review['suggest']['report'] == report, '不是当前的对手交档')
    origin = review.get('source') or {}
    need(origin.get('status') in ('match', 'unknown'), '存档或交接包表明这不是本局本席位的交档')
    need(verify(copy.deepcopy(review), copy.deepcopy(ins)) is True, '来源或待决权未核实')
    with open(file['path'], 'rb') as source:
        h = hashlib.sha256()
        for block in iter(lambda: source.read(1024 * 1024), b''):
            h.update(block)
    need(h.hexdigest() == file['sha256'], '交回文件已变化')
    # A save alone never proves the opponent's actions. Keep the doubt in the scheduler, not in the event ledger.
    recheck = [str(x) for x in review.get('recheck', [])]
    if origin.get('status') != 'match':
        recheck.append('来源绑定未完全核实，模组名或对手交接包缺失')
    return rt.submit(dict(report, lineage='unverified', recheck=recheck), run=False)


class BoardObservation:
    """Project explicitly bound friendly asset values from the exact registered VSAV."""
    def __init__(self, gate, bindings):
        self.gate, self.bindings = gate, dict(bindings)

    def __call__(self, payload):
        from loop.runtime import wire
        module = wire.mem()[3]
        side, snapshot = payload['side'], payload['snapshot']
        need(self.gate.ctx['side'] == side, '观测阵营不符')
        path = self.gate.reg.locate(snapshot)
        need(path and module.sha(path) == snapshot, '找不到已核实的盘面')
        ctx = self.gate.ctx
        pack = ctx.get('pack') or module.find_pack(path) or (module.find_pack(ctx['module']) if ctx.get('module') else None)
        if not pack:
            import native                                # 与写入口同目录，写入口缺省用的模组
            pack = module.find_pack(native.MOD)
        phase, visible = module.board(path, side, pack)
        need(module.sha(path) == snapshot and (not self.gate.ctx.get('native', True)
                                              or phase == payload['clock']['sop']), '观测时点或指纹不符')
        from .facts import placer, project
        from . import board_facts
        board_specs, rest = board_facts.split(self.bindings)
        facts, unknown, why = project(visible, rest, json.loads((Path(pack) / 'pack.json').read_text('utf8')),
                                      placer(path, pack) if rest else None)
        if board_specs:
            more, lost = board_facts.observe(path, side, pack, board_specs, snapshot)
            facts.update(more)
            unknown, why = unknown + sorted(lost), dict(why, **lost)
        return dict(viewer=side, snapshot=snapshot, clock=payload['clock'], facts=facts, unknown=unknown,
                    unknown_why=why)


class Supervision:
    """Runtime(checks={'supervise': Supervision(observe)}). Never append to track."""
    def __init__(self, observe):
        self.observe = observe
        self.last_after = None

    def __call__(self, payload):
        if payload['phase'] == 'after':
            self.last_after = None
        p = copy.deepcopy(payload)
        view = self.observe(copy.deepcopy(p))
        need(view and view['viewer'] == p['side'] and view['snapshot'] == p['snapshot']
             and all(view['clock'][k] == p['clock'][k] for k in ('turn', 'sop')), '监督观测已失效')
        p['facts'] = dict(view['facts'])
        for k in view.get('unknown', []):
            p['facts'].pop(k, None)
        unique, track = {}, []
        for row in p['item'].get('track', []):
            if row['kind'] == 'execute':
                step = row['step']
                if step in unique:
                    need(unique[step] == row, '同一步出现不同回执')
                    continue
                unique[step] = row
            track.append(row)
        p['item']['track'] = track
        if p['phase'] == 'after':
            r = p['receipt']
            need(r['status'] == 'confirmed' and (r['snapshot'] == p['snapshot'] or r.get('recheck') is True) and track
                 and track[-1]['kind'] == 'execute'
                 and track[-1].get('start') == r.get('start') and track[-1]['snapshot'] == r['snapshot']
                 and track[-1]['events'] == (r.get('events') or []),
                 '轨迹与已核实回执不一致')
        out = _call('supervise', p)
        missing = [f for f in out['findings'] if f['kind'] == 'deviation' and f.get('unknown')]
        if missing and out['status'] == 'continue':
            # An earlier segment has already executed. Hold the next one until evidence arrives.
            names = sorted({k for f in missing for k in f['detail'].get('missing', [])})
            out.pop('switch', None)
            out.update(status='wait' if names else 'blocked', to='self',
                       reasons=[f['text'] for f in missing])
            if names:
                out['wake'] = dict(facts=names)
        if p['phase'] == 'after':
            self.last_after = dict(step=track[-1]['step'], snapshot=p['snapshot'], item=p['item']['id'],
                                   events=list(track[-1]['events']), verdict=copy.deepcopy(out))
        return out
