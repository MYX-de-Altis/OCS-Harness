"""批次切分：把一份已授权批次切成执行器能逐段发布的连续分段。只看批次本身，不读存档。

切点只有执行器自身的硬要求和体量上限，不改动、不重排任何动作：
  - menu 与 cleanup 之后必须重读盘面，所以它们各自结束一段；
  - phase 单独成段，推进与行动不混在一次发布里；
  - checkpoint 结束一段，其后不应再有动作；
  - 每段不超过 max_steps 条，但不把 roll 和紧跟着引用它的 lookup 拆开；
  - 参数单按任务切，每段最多 max_tasks 个任务，答复待决的参数单不切。
前一段发布且没有待决时才执行下一段，见 gate.py。
"""
import json
import sys
from pathlib import Path

import l0

ENDS = ('menu', 'cleanup', 'checkpoint')


def split(batch, max_steps=40, max_tasks=4):
    assert max_steps >= 1 and max_tasks >= 1
    if l0.kind(batch) == 'order':
        if 'answer' in batch:
            return [batch]
        tasks = batch['tasks']
        return [dict(batch, tasks=tasks[i:i + max_tasks]) for i in range(0, len(tasks), max_tasks)]
    out, cur = [], []
    for i, a in enumerate(batch):
        op = a['action']
        tied = op == 'lookup' and cur and any(b['action'] == 'roll' and b['event'] == a['roll'] for b in cur)
        if cur and (op == 'phase' or (len(cur) >= max_steps and not tied)):
            out.append(cur)
            cur = []
        cur.append(a)
        if op in ENDS or op == 'phase':
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


def main():
    raw = sys.stdin.buffer.read().decode('utf-8-sig') if len(sys.argv) < 2 or sys.argv[1] == '-' else \
        Path(sys.argv[1]).read_text('utf-8-sig')
    batch = json.loads(raw)
    bad = l0.validate(batch)
    if bad:
        out = dict(ok=False, defects=bad)
    else:
        parts = split(batch)
        out = dict(ok=True, batch_sha=l0.digest(batch), segments=[
            dict(n=i, size=len(p) if isinstance(p, list) else len(p.get('tasks', [1])),
                 events=l0.events(p), ops=[t['op'] for t in p.get('tasks', [])] if isinstance(p, dict) else None)
            for i, p in enumerate(parts)])
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=2) + '\n').encode('utf8'))
    return 0 if out['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
