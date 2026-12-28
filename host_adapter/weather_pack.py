"""宿主装配天气入参：从启动交接包的席位整包组出 vassal/weather_turn、vassal/gate 要的 weather_pack。

weather_pack = {weather: 天气表内容或 None, weather_sha: weather_turn.stamp(表) 或 None,
                scenario_id: 剧本号, weather_path: 表文件, gaps: [缺口]（仅 weather 为 None 时）}
天气表没写起始日期（start）时，取交接包 start 里启动阶段从剧本书登记的起始回合和历日补上；两处都没有时
weather_turn 报缺口 weather_start_unknown，不掷骰。

天气表路径与文件指纹是启动阶段封存时登记的（交接包 pack.weather / pack.weather_sha256，
经 Package.pack() 给出 weather_path、weather_sha256）。每次装配都重读文件并核对登记的指纹，被改动就拒绝；
数据包没有天气表、或旧交接包没有登记时不报错，给出 weather=None 和缺口，由 weather_turn.pending 转成待核结果。
"""
import hashlib
import json
from pathlib import Path

from model.core import need


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def assemble(seat):
    """seat 是 startup.package.Package.for_seat() 的结果（PlayerLoop.startup）。"""
    pack = (seat or {}).get('pack') or {}
    scenario = ((seat or {}).get('binding') or {}).get('scenario_id')
    out = dict(scenario_id=scenario, weather=None, weather_sha=None, weather_path=pack.get('weather_path'))
    if 'weather_path' not in pack:
        out['gaps'] = [dict(code='missing_weather_table', zone=None,
                            why='启动交接包没有登记天气表及其校验值（该项加入之前封存的交接包），需重新封存启动阶段')]
        return out
    if not pack['weather_path']:
        out['gaps'] = [dict(code='missing_weather_table', zone=None, why='数据包清单没有天气表（files.weather）')]
        return out
    path = Path(pack['weather_path'])
    need(path.is_file() and _sha(path) == pack.get('weather_sha256'), '天气表已变化：' + str(path))
    import weather_turn
    w = json.loads(path.read_text('utf8'))
    start = (seat or {}).get('start') or {}
    if not isinstance(w.get('start'), dict) and start.get('date') and start.get('turn') is not None:
        # 天气表自己没写起始日期：用启动阶段从剧本书登记的（起始回合及其历日）。表里写了就以表为准
        w['start'] = dict(start['date'], turn=start['turn'])
        out['start_source'] = 'startup'
    out.update(weather=w, weather_sha=weather_turn.stamp(w))
    return out
