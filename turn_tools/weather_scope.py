"""天气表的适用范围：剧本级覆盖、额外天气区、专规条件效果和冻结/解冻变化。

全部数据来自数据包 weather.json，逻辑不认任何具体剧本、天气区或地物名。可选字段：

  tables       {名: {status, version, source, missing_pages, columns, rows, turn_days?}} 具名备用表
  extra_zones  {区: {label, status, table, resolution, reason, missing_pages}}  regions 之外另行掷骰/查表的区
  scenarios    {剧本: {status, table?, zones?: {区: 表名}, overrides?, source, reason}} 剧本级覆盖
  scenarios_complete  true 表示 scenarios 已列全，未列出的剧本确定用默认表

status 不是 modeled 的表/区/剧本一律返回待核，不退回默认表。未知（年份、历史、剧本）不当成不适用。
view() 返回一个可直接交给 weather_table 现有函数（row_for、plan、resolve、possibilities、triggers）的表视图。
"""
from .core import require

MODELED = 'modeled'


def _named(w, name):
    table = w.get('tables', {}).get(name)
    require(table is not None, 'weather table not declared: ' + name)
    require(table.get('status', MODELED) == MODELED and table.get('rows') and table.get('columns'),
            'weather table pending: {} ({})'.format(name, table.get('reason') or 'no rows'))
    return table


def known_zone(w, zone):
    return zone in w.get('regions', {}) or zone in w.get('extra_zones', {})


def view(w, zone=None, scenario=None):
    """该剧本、该天气区实际适用的表视图。无覆盖时原样返回 w；待核或缺表时抛 ValueError。"""
    scenarios = w.get('scenarios') or {}
    entry = scenarios.get(scenario) if scenario is not None else None
    require(scenario is not None or not scenarios, 'weather scenario required: pack declares scenario tables')
    if entry is not None:
        require(entry.get('status', MODELED) == MODELED,
                'scenario weather table pending: {} ({})'.format(scenario, entry.get('reason') or 'not modeled'))
    extra = w.get('extra_zones', {}).get(zone) if zone is not None else None
    if zone is not None and zone not in w.get('regions', {}):
        require(extra is not None, 'unknown weather zone: ' + str(zone))
        require(extra.get('status') == MODELED and extra.get('resolution') and extra.get('table'),
                'weather zone pending: {} ({})'.format(zone, extra.get('reason') or 'not modeled'))
    name = extra.get('table') if extra else None
    if entry is not None:
        name = (entry.get('zones') or {}).get(zone, entry.get('table', name))
    if name is None and extra is None and not (entry and 'overrides' in entry):
        return w
    out = dict(w)
    if name is not None:
        table = _named(w, name)
        out['table'] = table
        out['turn_days'] = table.get('turn_days', w['turn_days'])
    if entry is not None and 'overrides' in entry:
        out['overrides'] = entry['overrides']
    if extra is not None:
        out['regions'] = {zone: extra.get('label', zone)}
        out['resolution'] = dict(w['resolution'], zones={zone: extra['resolution']})
    return out


def pending(w, zone=None, scenario=None):
    """None 表示有表可用；否则返回待核原因。"""
    try:
        view(w, zone, scenario)
        return None
    except (ValueError, KeyError) as e:
        return str(e)


def source(w, zone=None, scenario=None):
    """所用表的版本、出处和缺页；scenario 未在包内核对时列入 unchecked。"""
    v = view(w, zone, scenario)
    t = v['table']
    out = dict(version=t.get('version', w['version']), source=t.get('source') or w['resolution'].get('aid_ref'),
               missing_pages=list(t.get('missing_pages', [])), unchecked=[])
    for z, e in sorted(w.get('extra_zones', {}).items()):
        if e.get('status') != MODELED:
            out['missing_pages'] += ['{}: {}'.format(z, p) for p in e.get('missing_pages') or [e.get('reason') or z]]
    if scenario is not None and scenario not in (w.get('scenarios') or {}) and w.get('scenarios_complete') is not True:
        out['unchecked'].append('scenario:' + str(scenario))
    return out


def conditional(w, day, zones, previous):
    """专规条件效果（weather.json triggers）。previous 为 None 表示历史不明；年份缺失也不当成不适用。

    返回 dict(applies=[...], unknown=[...])；每项带 key、zone、ref、text、pending（效果本身是否已建模）。
    """
    from .weather_table import triggers
    applies, unknown = [], []
    for rule in w.get('triggers', []):
        no_year = 'year' in rule and not day.get('year')
        probe = dict(rule, zones=[z for z in rule.get('zones', zones) if z in zones])
        if no_year:
            probe.pop('year')
        hits = triggers(dict(w, triggers=[probe]), day, zones, () if previous is None else previous)
        for h in hits:
            item = dict(h, pending=rule.get('status', 'review') != MODELED)
            if no_year:
                unknown.append(dict(item, why='year unknown'))
            elif previous is None and rule.get('once'):
                unknown.append(dict(item, why='history unknown'))
            else:
                applies.append(item)
    return dict(applies=applies, unknown=unknown)


def transition(w, before, after):
    """地面状态从 before 变为 after 时哪些地物冻结、解冻，移动列如何变化。任一状态未知则抛错。"""
    states = w['states']
    require(before in states and after in states, 'unknown ground state')
    def feats(s, key):
        return set(states[s].get(key, []))
    return dict(before=before, after=after,
                thawed=sorted(feats(before, 'frozen') - feats(after, 'frozen')),
                frozen=sorted(feats(after, 'frozen') - feats(before, 'frozen')),
                ice_cleared=sorted(feats(before, 'ice_pak') - feats(after, 'ice_pak')),
                ice_added=sorted(feats(after, 'ice_pak') - feats(before, 'ice_pak')),
                column=dict(before=states[before]['column'], after=states[after]['column']))
