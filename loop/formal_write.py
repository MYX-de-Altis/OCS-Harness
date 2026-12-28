"""正式线只认写入入口的批次。Python 3.6+。

正式盘面的唯一写入入口是 vassal/gate.py：它做核算、持写入锁、按执行账去重，并按授权落子。
vassal/turn.py 等底层入口也能产出格式一样的批次目录，但这些目录没有经过上面几步。
本模块只读执行账（links.execlog），判断一个批次目录能不能作为正式回执入账：
  - 试算线（links.trial 为真）不入正式账，不查；
  - 正式线没接执行账、执行账不存在、目录不在执行账里、批次未发布、不是当前指令的批次、
    起点不是当前盘面、发布后文件被改动，一律给出缺陷，调用方据此拒收。
不写执行账，不建新文件；执行账文件不存在时不会替它新建。
"""
import sys
from pathlib import Path

VASSAL = Path(__file__).resolve().parents[1] / 'vassal'


def registry():
    """执行账模块按 vassal 目录的约定用裸名导入。放在搜索路径末尾，避免与 loop 的同名模块冲突。"""
    if str(VASSAL) not in sys.path:
        sys.path.append(str(VASSAL))
    import execlog
    import l0
    return execlog, l0


def formal(links):
    """这条线的回执会不会进正式账。只有明确标为试算的线不算。"""
    return not (links or {}).get('trial')


def origin(ins):
    """RECOVER 核对的是被冻结的原指令。"""
    if ins.get('kind') == 'RECOVER' and ins.get('frozen'):
        return ins['frozen']['instruction']
    return ins


def belongs(row, ins, l0):
    """执行账里这一批是不是这条指令要执行的那一批。指令号相同，或同一批内容，或同一推进节点。"""
    o = origin(ins)
    if row['instruction'] is not None and row['instruction'] == o.get('id'):
        return True
    if o.get('mode') == 'batch' and o.get('batch') is not None and row['batch_sha'] == l0.digest(o['batch']):
        return True
    to = o.get('to') if o.get('kind') == 'ADVANCE' else None
    if isinstance(to, dict):
        parts = [p for s in row['plan'] or [] for p in (s.get('part') or [])]
        want = 'ADV.T{}.{}'.format(to.get('turn'), to.get('sop'))
        return any(isinstance(p, dict) and p.get('event') == want for p in parts)
    return False


def find_row(reg, folder):
    for (n,) in reg.db.execute('select n from batch order by n desc').fetchall():
        row = reg.row(n)
        if any(Path(s['dir']).resolve() == folder for s in row['plan'] or []):
            return row
    return None


def problems(links, ins, batch_dir, snapshot=None):
    """返回缺陷列表。空表表示该目录是执行账里本条指令已发布的最后一段，可以作为正式回执。"""
    links = links or {}
    if not formal(links):
        return []
    path = links.get('execlog')
    if not path:
        return ['正式线没有接执行账（links.execlog）。turn.py 等底层入口的产物不能直接入正式账，须经 vassal/gate.py 执行']
    if not Path(path).is_file():
        return ['执行账不存在：' + str(path)]
    if not batch_dir or not Path(batch_dir).is_dir():
        return ['回执须给出批次目录']
    execlog, l0 = registry()
    folder = Path(batch_dir).resolve()
    reg = execlog.Registry(path)
    try:
        row = find_row(reg, folder)
        if row is None:
            return ['该目录不在执行账里：没有经过写入入口（vassal/gate.py）执行，不得入正式账']
        if row['status'] != 'published':
            return ['执行账里该批次尚未发布（{}），先按 RECOVER 恢复原批'.format(row['status'])]
        done = [s for s in row['plan'] if s.get('status') == 'published']
        if not done or Path(done[-1]['dir']).resolve() != folder:
            return ['回执目录不是该批次最后发布的分段']
        if not belongs(row, ins, l0):
            return ['执行账里该批次属于指令 {}，不是当前指令的批次'.format(row['instruction'])]
        if snapshot is not None and row['start'] != snapshot:
            return ['执行账里该批次的起点与当前盘面不符']
        out = []
        for s in done:
            try:
                execlog.published(s['dir'])
                for name, digest in sorted((s.get('hashes') or {}).items()):
                    if execlog.sha(Path(s['dir']) / name) != digest:
                        out.append('发布后文件变化 ' + name)
            except (ValueError, KeyError, OSError) as e:
                out.append('分段文件核对不通过：' + str(e))
        return out
    finally:
        reg.close()
