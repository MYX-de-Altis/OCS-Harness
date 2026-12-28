"""Read the startup package for exactly one runtime seat. Never send this object to a model."""
from pathlib import Path

from loop.runtime import scheduler
from model.core import need
from .observations import _call


def startup_for(state):
    ref = state.get('startup')
    if not ref and not scheduler.startup_required():
        return None  # Existing test-only scheduler mode.
    need(ref and ref.get('project') and ref.get('seal'), '缺少已封存的启动交接包')
    from startup.package import Package
    package = Package.open(ref['project'], ref['seal'])
    seat = package.for_seat(state['side'])
    need(seat['ref']['id'] == ref['id'] and set(package.sides()) == set(state['sides'])
         and seat['binding'] == ref['binding'], '启动交接包、阵营或规则绑定已变化')
    if state.get('scenario'):
        scenario = seat['summary']['scenario']
        need(state['scenario'] in (scenario.get('id'), scenario.get('title')), '剧本与启动交接包不符')
    return seat


def check_session(rt, root=None, startup=None):
    s = rt.sch.s
    if not s['links'].get('session'):
        return None
    ref = s.get('startup') or {}
    root = root or ref.get('project')
    need(root, '缺少会话根目录')
    seat = _call('seat', dict(root=str(root), side=s['side'], branch=s['branch']))
    need(seat['session'] == s['links']['session'] and Path(seat['run']) == rt.db, '席位与运行库不符')
    need(seat['mode'] == 'formal' or s['permission'] == 'plan_only', '席位权限不符')
    if ref:
        package = startup or startup_for(s)
        need(package['ref']['seal'] == ref['seal'] and package['module']['sha256'] == seat['module'],
             '模组与启动交接包不符')
    c = seat['status']
    need(c['holder'] == 'model' and not c['queued'] and c['state'] == 'running', '存在接管或待生效授权')
    return seat
