"""按格统计补给。示例使用虚构局面，不读取存档。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from host_adapter.facts import total

GRID = dict(grid=dict(map='Board', calibrated=dict(x=[0, 1000], y=[0, 1000])))


def unit(i, loc, pos, kind='counter', T=None, **state):
    if T is not None:
        state['T'] = T
    return dict(asset_id=i, name='u' + i, side='S', kind=kind, loc=loc, position=pos,
                actual_T=T, observed_state=state)


ASSETS = [
    unit('1', 'X1', ['Board', 10, 10], mode='move', fueled=True, losses=0),
    unit('2', 'X1', ['Board', 10, 10], kind='supply', T=4),
    unit('3', 'X1', ['Board', 10, 10], kind='supply', T=2),
    unit('4', 'X2', ['Board', 50, 50], kind='supply', T=8),
    unit('5', None, ['Board', 5000, 20], kind='supply', T=1),
    unit('6', None, ['Holding Box', 1, 1], kind='supply', T=12),
    unit('7', 'X1', ['Board', 10, 10], T=0, transport_points=3),
]


def place(name, x, y):
    """The grid conversion: a sheet beyond the graded area still has hexes; (12, 13) is in none."""
    return {('Board', 5000, 20): 'Z5', ('Board', 10, 10): 'X1'}.get((name, x, y))


def show(rows, loc):
    query = dict(op='sum', field='actual_T', where=dict(kind='supply', loc=loc))
    value, why = total(rows, query, GRID, place)
    print(loc, str(value) + ' T' if value is not None else '位置不明，无法合计。' + why)


if __name__ == '__main__':
    for loc in ('X1', 'X9', 'Z5'):
        show(ASSETS, loc)
    extra = unit('8', None, ['Board', 7000, 13], kind='supply', T=4)
    show(ASSETS + [extra], 'X1')
