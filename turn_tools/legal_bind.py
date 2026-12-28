"""L1 候选来源：MODEL（L1）备料时调用 actions.legal，把当前合法候选写到 <备料目录>/legal.json。

host(payload) 每次调用都须返回当前读点的可信投影 {"ctx", "source", "args"}：ctx/source 同 SURVEY 提供者
（survey_bind.bind 核对与本条指令一致），args 是 actions.legal 的参数，item_id 须是本条指令的 focus。
模型不能提供 ctx、source 或 args。宿主出错或资料不足时照样写文件，coverage 为 unknown 并带缺口，
不写成“没有候选”。
候选按写文件时本局已启用的可选规则核算（source.startup → vassal/ground_combat.context_options）。用户中途声明可选规则
不回溯：本条指令已写出的 legal.json 不重做，从下一条指令起按新的核算；旧候选真要执行时，写入入口仍按现行的重新核对。
用法：Runtime.bind_legal(host, pack_dir=None)。
"""
import json
import os
from pathlib import Path

from . import run, survey_bind
from .core import require

VERSION = 'actions.legal-provider/1'


def collect(payload, host, pack_dir=None):
    ins = payload['instruction']
    out = dict(version=VERSION, instruction=ins['id'], focus=ins.get('focus'), level=ins.get('level'),
               clock=ins.get('clock'))
    try:
        got = host(payload)
        ctx, source = survey_bind.bind(payload, dict(ctx=got['ctx'], source=got['source']))
        args = got['args']
        require(args.get('item_id') == ins.get('focus'), 'host args.item_id is not the focus of this instruction')
        result = run('actions.legal', ctx, args, source, pack_dir=pack_dir)
    except (ValueError, KeyError, TypeError) as e:
        out.update(coverage='unknown', gaps=[dict(code='legal_unavailable', path=['host'], reason=str(e))],
                   evidence=[], candidates=[], excluded=[])
        return out
    out.update(coverage=result['coverage'], gaps=result['gaps'], evidence=result['evidence'],
               snapshot=ctx['snapshot'], candidates=result['data']['candidates'], excluded=result['data']['excluded'])
    return out


def write(payload, host, folder, pack_dir=None):
    """写 legal.json（已有则不重做，与 packet.json 一致）。返回路径。"""
    path = Path(folder) / 'legal.json'
    if path.exists():
        return path
    tmp = Path(str(path) + '.tmp')
    tmp.write_text(json.dumps(collect(payload, host, pack_dir), ensure_ascii=False, indent=1), 'utf8')
    os.replace(str(tmp), str(path))
    return path


def make(host, pack_dir=None):
    """返回 Runtime 在 L1 备料时调用的候选来源 fn(payload, folder) -> 路径。"""
    def actions_legal(payload, folder):
        return write(payload, host, folder, pack_dir)
    actions_legal.version = VERSION
    return actions_legal
