"""SURVEY 提供者：把 phase.survey 接到 loop/runtime.py 的 SURVEY 指令。

host(payload) 每次调用都须返回当前读点的可信投影 {"ctx": ..., "source": ...}（或二元组），
由宿主（L）从会话、调度器和感知结果组装。模型不能提供 ctx 或 source。
输出只含 SURVEY 白名单字段；obligations 另存到 <work>/phase/ 供 CLOSE 对照。
"""
import json
import os
from pathlib import Path

from . import run, phase, duties
from .core import require

VERSION = 'phase.survey-provider/1'
REPORT = ('items', 'pending', 'facts', 'events', 'invalidate')


def bind(payload, got):
    """核对宿主投影与本条指令一致。不一致是宿主错误，直接拒绝。"""
    ins = payload['instruction']
    ctx, source = (got['ctx'], got['source']) if isinstance(got, dict) else got
    require(ctx.get('instruction_id') == ins['id'], 'host ctx is not bound to this SURVEY instruction')
    require([ctx['clock']['turn'], ctx['clock']['sop']] == [ins['clock']['turn'], ins['clock']['sop']],
            'host ctx clock differs from the SURVEY instruction')
    for k in ('side', 'branch', 'mode', 'permission'):
        require(ctx.get(k) == payload.get(k), 'host ctx.{} differs from the runtime'.format(k))
    require(ctx['clock']['first'] == payload['status']['clock'].get('first'), 'host ctx first player differs')
    return ctx, source


def store(payload, ctx, result, extra):
    work = payload.get('work')
    if not work:
        return None
    folder = Path(work) / 'phase'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / 'T{}-{}-survey.json'.format(ctx['clock']['turn'], ctx['clock']['sop'])
    tmp = Path(str(path) + '.tmp')
    tmp.write_text(json.dumps(dict(instruction=payload['instruction']['id'], snapshot=ctx['snapshot'],
                                   coverage=result['coverage'], gaps=result['gaps'] + extra['gaps'],
                                   evidence=result['evidence'], obligations=result['data']['obligations'],
                                   choices=extra['choices'], enumerators=extra['ran']),
                              ensure_ascii=False, indent=1), 'utf8')
    os.replace(str(tmp), str(path))
    return path


def survey(payload, host, enumerators=None, pack_dir=None):
    ctx, source = bind(payload, host(payload))
    projected, extra = duties.collect(ctx, source, enumerators, pack_dir)
    args = dict(row=payload['row'], items=payload['items'], pending=payload['status']['pending'])
    result = run('phase.survey', ctx, args, projected, pack_dir=pack_dir)
    store(payload, ctx, result, extra)
    report = phase.to_report(result)
    out = {k: report[k] for k in REPORT if k in report}
    complete = report['status'] == 'ok' and not extra['gaps']
    out['status'] = 'ok' if complete else 'incomplete'
    if not complete:
        out['items'] = []
    elif payload.get('work'):
        remember(payload['work'], payload['instruction'], result['data']['obligations'])
    return out


def remember(work, ins, obligations):
    """交给 的 CLOSE（loop/phase_close.py）：存下本次清点的应办项，CLOSE 用 recall 对照。"""
    import sys
    from .core import ROOT
    loop = str(ROOT / 'loop')
    if loop not in sys.path:
        sys.path.append(loop)
    import phase_close
    return phase_close.remember(work, ins['clock'], obligations, ins['id'])


def make(host, enumerators=None, pack_dir=None):
    """返回可登记给 Runtime 的 SURVEY 处理器（只读）。"""
    def phase_survey(payload):
        return survey(payload, host, enumerators, pack_dir)
    phase_survey.version = VERSION
    return phase_survey
