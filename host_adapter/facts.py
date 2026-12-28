"""Project board assets into supervision facts: unit state and stock totals.

Assets are rows from memory.batch.board(): asset_id, name, side, kind, loc, position, actual_T and
observed_state (the adapter's face values such as mode, fueled, losses, T, transport_points).
Which keys exist is decided by the pack's adapter, not here. Anything that cannot be read is
reported as unknown, never as zero, empty or False.

Bindings, name -> spec:
  (asset_id, field)                       one counter's field
  dict(op='sum', field=F, where={...})    total of F over the matching counters (stock)
  dict(op='count', where={...})           number of matching counters
where: key -> value or list of allowed values; keys are the same fields. 'loc' is the printed hex.
A row without a hex is placed by its position with place(map, x, y) -> hex, the same conversion the
board reader uses (placer() below; it also covers sheets never collated with the printed map).
A counter without a hex counts as elsewhere only when it is on another map; one on the main map that
is in no hex of any board makes the total unknown.
"""
import zipfile

from model.core import need

TOP = ('asset_id', 'name', 'side', 'kind', 'loc', 'position', 'actual_T')
OFF = object()


def field(row, name):
    if name in TOP:
        return row.get(name)
    return (row.get('observed_state') or {}).get(name)


def placer(path, pack):
    """(map, x, y) -> hex for the save at path, by its own board layout; same as perception.reader.read_save.
    None when the pack has no usable grid or cannot be read."""
    from perception import base, reader
    try:
        return reader.grid(base.Pack(pack), reader._segment().read(str(path))[1])
    except (base.PerceptionError, ValueError, KeyError, OSError, zipfile.BadZipFile):
        return None


def located(row, manifest, place=None):
    """The counter's hex, OFF when it is on another map than the pack's main one, else None (unreadable)."""
    if row.get('loc'):
        return row['loc']
    grid = (manifest or {}).get('grid') or {}
    pos = row.get('position') or []
    if len(pos) != 3 or not grid.get('map'):
        return None
    if pos[0] != grid['map']:
        return OFF
    return place(*pos) if place and all(type(v) == int for v in pos[1:]) else None


def _match(row, where, manifest, place=None):
    """True / False, or None when the row cannot be decided. Any failed condition decides False."""
    open_ = False
    for key, want in where.items():
        allowed = want if isinstance(want, list) else [want]
        have = located(row, manifest, place) if key == 'loc' else field(row, key)
        if have is OFF:
            return False
        if have is None:
            open_ = True
        elif have not in allowed:
            return False
    return None if open_ else True


def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def total(assets, spec, manifest=None, place=None):
    """(value, None) or (None, reason)."""
    op, where = spec.get('op'), spec.get('where') or {}
    need(op in ('sum', 'count') and isinstance(where, dict) and where
         and (op == 'count' or isinstance(spec.get('field'), str)), '库存绑定格式不对：' + repr(spec))
    ids = where.get('asset_id')
    if ids is not None:
        present = {str(a.get('asset_id')) for a in assets}
        lost = [str(i) for i in (ids if isinstance(ids, list) else [ids]) if str(i) not in present]
        if lost:
            return None, '盘面上看不到 ' + ','.join(lost)
        where = dict(where, asset_id=[str(i) for i in (ids if isinstance(ids, list) else [ids])])
    value, count = 0, 0
    for row in assets:
        row = dict(row, asset_id=str(row.get('asset_id')))
        hit = _match(row, where, manifest, place)
        if hit is None:
            return None, '%s 的条件读不出' % row['asset_id']
        if not hit:
            continue
        count += 1
        if op == 'sum':
            v = field(row, spec['field'])
            if not _number(v):
                return None, '%s 的 %s 读不出' % (row['asset_id'], spec['field'])
            value += v
    return (value if op == 'sum' else count), None


def project(assets, bindings, manifest=None, place=None):
    """-> facts, unknown (names), why (name -> reason)."""
    by_id = {str(a['asset_id']): a for a in assets}
    facts, unknown, why = {}, [], {}
    for name, spec in bindings.items():
        if isinstance(spec, dict):
            value, reason = total(assets, spec, manifest, place)
        else:
            need(isinstance(spec, (list, tuple)) and len(spec) == 2, '单位绑定应为 (算子, 字段)：' + repr(spec))
            asset, key = spec
            row = by_id.get(str(asset))
            value = field(row, key) if row else None
            if row and key == 'loc' and value is None:       # same reading as the totals use
                value = located(row, manifest, place)
                value = None if value is OFF else value
            reason = None if row else '盘面上看不到 ' + str(asset)
            if row and value is None:
                reason = '%s 没有 %s' % (asset, key)
        if value is None:
            unknown.append(name)
            why[name] = reason or '读不出'
        else:
            facts[name] = value
    return facts, unknown, why
