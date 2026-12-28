"""Combat results after the CRT lookup: split retreats, stack markers and 9.14 captures ().

Mixed into resolve.Resolver. Rule basis OCS 4.3:
  9.12   all involved units retreat the remaining option, ending the full distance from their start hex
  9.12c  players retreat their own units, as a stack or split up
  9.12d  tagalongs: non-participating combat units and Organic Trucks in the hex may join a retreat;
         ships, aircraft, ports, hedgehogs, non-organic trucks and dumps stay
  9.12e  a retreat into enemy ZOC turns the retreating units and any friendly units in that hex DG
  9.12g  advance after combat captures or destroys per 9.14
  9.14b  supply dump: Capture Table gives the captured share, rounded to the nearest token; the rest is destroyed
  9.14c  Transport Points: "Trucks" column for printed MA over 10, "Wagons" for 10 or less; the share is captured
         (points to the nearest full point, loaded SP to the nearest token), the rest displaces
  9.14d  Extender collapse: displace within its draw range to a hex in trace supply and flip to its Transport
         Point side; with no legal hex it flips in place and checks capture per 9.14c
  9.14e  hedgehog captured
  9.14f  air base captured; each aircraft rolls on the Air Base Capture Table, survivors displace
         to a friendly base within twice their range and turn inactive, otherwise they are destroyed
  9.14g  ships destroyed
  9.14h  port captured
Table values come from rules/ocs43.json capture_table / air_base_capture (transcribed from the charts, source
named there). A sector profile key of the same name overrides them for a game with its own chart. A missing or
incomplete table is refused as unverified, never assumed to be zero.
9.14c on the board: the captured share of points and of loaded SP is figured per column (transport_capture), the
counters are split to fit (Plan.split_transport), the captured part is replaced by the capturing side's own
counter (Plan.change_owner, counter named by the pack: sides[side].transport_counters) and the rest goes to a hex
its owner picks. SP that the remaining points cannot carry lie in the hex as a supply token. Not done, refused
before dice: a column mixing different counters or organic with regular points (the owner decides which are
captured), and an Extender that flips in place.
"""
import heapq
import json
import math
from pathlib import Path
from native import require
from field_ops import other, distance, SIDE
import board as _board
import supply_trace
import transport_ops

RULES = json.loads((Path(__file__).resolve().parent / 'rules' / 'ocs43.json').read_text('utf-8-sig'))
MOBS = ('leg', 'track', 'truck')
NATIVE_TRANSPORT_GAP = ('9.14c captured Transport Points change owner and may split a counter; '
                        'the native action layer (actions.py) has no such operation')
EXTENDER_CAPTURE_GAP = '9.14c capture check of an Extender flipped in place is not implemented'


def spread(points, load, cap):
    """Lay load T on points Transport Points, at most cap T a point: ([(points, T a point)], T left over)."""
    if not points:
        return [], load
    over = max(0, load - points*cap)
    q, r = divmod(load - over, points)
    return [(n, per) for n, per in ((r, q+1), (points-r, q)) if n], over


def check_table(table, column, valid):
    """{"dice":1|2, "source":..., column:{"<total>":value}} with a row for every possible total."""
    if not isinstance(table, dict) or table.get('dice') not in (1, 2) or not isinstance(table.get(column), dict):
        return False
    n = table['dice']
    return all(str(i) in table[column] and valid(table[column][str(i)]) for i in range(n, 6*n+1))


def percent(v):
    return type(v) in (int, float) and 0 <= v <= 100


def capture_column_ok(table, column):
    """Capture Table column plus, for Transport Points, the displacement distance and the truck/wagon split."""
    if not check_table(table, column, percent):
        return False
    if column == 'supply':
        return True
    hexes = (table.get('displace_hexes') or {}).get(column)
    return type(hexes) == int and hexes > 0 and type(table.get('wagon_max_ma')) in (int, float)


def air_table_ok(table):
    """{"dice":1|2, "reduce_max":n, "drm":{"active":n, "advance":n}}: modified total <= reduce_max loses a step."""
    if not isinstance(table, dict) or table.get('dice') not in (1, 2) or type(table.get('reduce_max')) != int:
        return False
    drm = table.get('drm')
    return isinstance(drm, dict) and all(type(drm.get(k)) == int for k in ('active', 'advance'))


def nearest(x):
    """4.1 rounding: .5 and more rounds up."""
    return int(math.floor(x + .5))


def transport_column(t, table):
    """'trucks' for printed MA over the wagon limit, 'wagons' otherwise (9.14c); None when MA is unknown."""
    ma = transport_ops.printed_ma(t)
    if type(ma) not in (int, float):
        return None
    return 'trucks' if ma > table['wagon_max_ma'] else 'wagons'


def transport_capture(groups, table, rolls):
    """9.14c arithmetic, no board. groups {column: {"points": n, "load_T": t}}, rolls {column: die}.

    Captured Transport Points round to the nearest full point, loaded SP to the nearest token (the counter mix
    question of token-size trucks is left to the caller). The rest displaces up to displace_hexes."""
    out = {}
    for col in sorted(groups):
        g = groups[col]
        share = table[col][str(rolls[col])]
        pts, load = nearest(g['points']*share/100.0), nearest(g['load_T']*share/100.0)
        out[col] = dict(roll=rolls[col], percent=share, points=g['points'], load_T=g['load_T'],
                        captured_points=pts, captured_T=load, displaced_points=g['points']-pts,
                        displaced_T=g['load_T']-load, displace_hexes=table['displace_hexes'][col])
    return out


class Results:
    def stats(self, k):
        """Field.stats has no face for a registered Transport Point (it would raise); give the board facts instead,
        so describe() works on a hex a truck shares with combat units (9.12d tagalongs, 9.14c). Transport Points
        have no RE, steps or mode of their own (13.2d)."""
        t = self.profiles[k]
        if t['kind'] != 'transport':
            return super().stats(k)
        u = self.unit(k)
        return dict(id=u['id'], name=u['name'], hex=u['hex'], kind='transport', side=t['side'], state=u['state'],
                    points=u['state'].get('transport_points'), load_T=u['state'].get('T'), organic=t.get('organic'))

    # ---- 9.12 retreats ---------------------------------------------------------------------------

    def retreat_plan(self, t, keys, choice, opt):
        """Normalise a retreat answer to [{units, path, origin}].

        Legacy {"path":[..]} moves every unit together and still needs one origin.
        {"groups":[{"units":[..],"path":[..]},..]} lets each group take its own path (9.12c). Every
        involved unit appears in exactly one group, each group starts in one hex, and all groups
        retreat the same number of hexes, at most the option result.
        Either form may name "tagalongs": [..] (9.12d), checked by check_tagalongs."""
        origins = t['_origins']
        if isinstance(choice, dict) and 'groups' in choice:
            groups = choice['groups']
            require(isinstance(groups, list) and groups, 'retreat groups must be a nonempty list')
            seen = []
            out = []
            for g in groups:
                require(isinstance(g, dict) and isinstance(g.get('units'), list) and g['units']
                        and isinstance(g.get('path'), list) and g['path'], 'retreat group needs units and path')
                seen.extend(g['units'])
                require(set(g['units']) <= set(keys), 'retreat group names a non-participant')
                start = {origins[k] for k in g['units']}
                require(len(start) == 1, 'retreat group must start in one hex')
                out.append(dict(units=list(g['units']), path=list(g['path']), origin=start.pop(),
                                tagalongs=list(g.get('tagalongs') or [])))
            require(len(seen) == len(set(seen)) and set(seen) == set(keys), 'every involved unit retreats in exactly one group')
            lengths = {len(g['path']) for g in out}
            require(len(lengths) == 1 and lengths.pop() <= opt, 'all retreat groups cover the same distance, at most the option')
            self.check_tagalongs(t, keys, out)
            return out
        require(isinstance(choice, dict) and isinstance(choice.get('path'), list), 'retreat answer needs path or groups')
        path = choice['path'][:opt]
        require(path and len(set(origins[k] for k in keys)) == 1, 'need a common retreat origin')
        out = [dict(units=list(keys), path=path, origin=origins[keys[0]], tagalongs=list(choice.get('tagalongs') or []))]
        self.check_tagalongs(t, keys, out)
        return out

    def retreat_record(self, choice, groups):
        """What the combat allocation note keeps of the answer, so the retreat can be replayed."""
        rec = {}
        if isinstance(choice, dict) and 'groups' in choice:
            rec['groups'] = [dict(units=g['units'], path=g['path'], **({'tagalongs': g['tagalongs']} if g['tagalongs'] else {}))
                             for g in groups]
        elif groups and groups[0]['tagalongs']:
            rec['tagalongs'] = groups[0]['tagalongs']
        return rec

    def tag_mobility(self, k):
        """Movement type a tagalong uses to check the retreat path: the combat face, or the transport type's
        'mobility' (or its move face) for an Organic Truck."""
        v = self.profiles[k]
        if v['kind'] in ('ground', 'hq', 'gun'):
            return self.stats(k)['mobility']
        mv = v.get('move') or []
        mob = v.get('mobility') or (mv[3] if len(mv) > 3 else None)
        require(mob in MOBS, '9.12d tagalong '+k+' needs a known mobility type in the sector types')
        return mob

    def check_tagalongs(self, t, keys, groups):
        """9.12d: combat units that did not take part, and Organic Trucks, may join a retreat from their own hex.
        Anything else in the hex stays; an overrun moves only the overrunning units (8.1g, 8.1h)."""
        side = self.profiles[keys[0]]['side']
        seen = []
        for g in groups:
            for k in g['tagalongs']:
                require(k in self.profiles, '9.12d tagalong '+str(k)+' is not a registered unit (dumps, hedgehogs, '
                        'ports, ships and aircraft never tag along)')
                v = self.profiles[k]
                require(v['side'] == side and k not in keys and k not in seen,
                        '9.12d tagalong '+k+' must be a friendly unit that did not take part, named once')
                require(self.loc(k) == g['origin'], '9.12d tagalong '+k+' must start in the retreating hex '+g['origin'])
                if v['kind'] == 'transport':
                    require(v.get('organic') is not None, '9.12d: whether '+k+' is an Organic Truck is not given')
                    require(v['organic'] is True, '9.12d: non-organic Transport Point '+k+' cannot tag along')
                else:
                    require(v['kind'] in ('ground', 'hq', 'gun'), '9.12d: '+k+' ('+v['kind']+') cannot tag along')
                self.tag_mobility(k)
                seen.append(k)
        if seen:
            require(not (t['op'] == 'overrun' and set(keys) <= set(t['units'])),
                    'units not overrunning cannot move with an overrun stack (8.1g, 8.1h)')

    def retreat_groups(self, t, alive, groups, side, order):
        """Retreat each surviving group along its own path, tagalongs with it. Returns the survivors in loss order.
        A group wiped out before it moves leaves its tagalongs where they are (an Organic Truck never retreats alone)."""
        left = []
        for g in groups:
            units = [k for k in g['units'] if k in alive]
            if units:
                left.extend(self.retreat(t, units, g['path'], side, order, g['tagalongs']))
        return [k for k in alive if k in left]

    def carried_markers(self, old, side, dg):
        """Hex markers a retreating group takes into its next hex."""
        require(not self.markers(old, 'Exploit'), 'retreat of Exploit-marked units needs mode handling (5.9) '+old)
        return {'DG '+side: bool(dg), 'Out of Supply': bool(self.markers(old, 'Out of Supply')), 'Exploit': False}

    def stack_markers(self, h, side, units, want, zoc):
        """Field reads DG, Out of Supply and Exploit per hex. Refuse a move that would give resident units
        a status they do not have, or the arrivals a status they do not have. 9.12e is the exception:
        a retreat into enemy ZOC also turns the friendly units in that hex DG."""
        resident = [k for k in self.group(h, side) if k not in units]
        if not resident:
            return
        for name, on in sorted(want.items()):
            if bool(self.markers(h, name)) != on:
                require(on and zoc and name == 'DG '+side,
                        'mixed-stack marker '+name+' at '+h+' would differ between retreating and resident units')

    def place_markers(self, h, want):
        for name, on in sorted(want.items()):
            if on:
                self.mark(h, name)
            elif self.markers(h, name):
                self.mark(h, name, True)    # stale marker in a hex the arrivals hold alone

    # ---- 9.14 capture on entry -------------------------------------------------------------------

    def table(self, name):
        """A chart from the sector profile (game-specific chart) or else rules/ocs43.json. None when neither has it."""
        if name in self.p:
            return self.p[name]
        return RULES.get(name)

    def base_side(self, h):
        """Owner of the air base in h, read the way (air_missions.air_base: field base_owner after a capture,
        then the sector bases, then the only side with ground units there). None when unknown or no base."""
        try:
            b = self.air_base(h)
        except ValueError:
            return None
        return b['side'] if b else None

    def has_base(self, h):
        return h in self.p.get('bases', {}) or bool(self.markers(h, 'Airbase'))

    def transport_owner(self, uid):
        """Side whose transport mark (pack sides[side].transport) the counter definition carries, else None."""
        row = self.b.g.get(uid, '') if isinstance(getattr(self.b, 'g', None), dict) else ''
        owners = [s for s in SIDE if _board.transport_mark(s) and _board.transport_mark(s) in row]
        return owners[0] if len(owners) == 1 else None

    def hex_trace(self, x, side, skip=None):
        """Could a unit in x trace supply (12.6, 12.7)? True / False / None (unknown), the supply_trace way:
        draw 5 Truck MP to a registered source or an active Extender, or through an HQ throw. skip names an
        Extender that does not count (the one collapsing)."""
        ends = [s for s in self.p.get('trace', {}).get(side, []) if s in self.tiles]
        active, unknown = supply_trace.extenders(self, side)
        ends += [e['hex'] for e in active if e['id'] != skip]
        for end in ends:
            if supply_trace._blocked(self, end, side):
                continue
            if self.link(x, end, side, 'truck', 5):
                return True
            for hq in supply_trace._hqs(self, side):
                st = self.stats(hq)
                m = self.profiles[hq]['throw_type']
                if self.link(st['hex'], end, side, m, 5) and self.link(st['hex'], x, side, m, st['throw']):
                    return True
        certain = self.p.get('trace_complete', {}).get(side) and not self.unknown and not [
            e for e in unknown if e['id'] != skip]
        return False if certain else None

    def collapse_hexes(self, key, row, side, h):
        """9.14d legal hexes for an Extender: within its special draw range and in trace supply now.
        Returns (legal, unknown). The range is counted in the Extender's MP over the sector's terrain at
        supply-path cost (weather ignored, 17.0c), ignoring enemy units and ZOCs as 9.14d says; a step that the
        terrain prohibits is not counted through (interpretation of "prohibited terrain has no effect" to confirm)."""
        reach = self.draw_range(row['hex'], side, row['mobility'], row['range'])
        legal, unknown = [], []
        for x in sorted(reach):
            if x == h or self.group(x, other(side)):
                continue
            st = self.hex_trace(x, side, key)
            if st:
                legal.append(x)
            elif st is None:
                unknown.append(x)
        return legal, unknown

    def draw_range(self, start, side, mob, budget):
        """Hexes within budget MP of start, terrain only (no enemy units, no ZOC)."""
        best = {start: 0}
        todo = [(0, start)]
        while todo:
            n, h = heapq.heappop(todo)
            if best[h] != n:
                continue
            for v in self.edges[h]:
                cost = n + self.cost(h, v, mob, supply=True, side=side)
                if cost <= budget and cost < best.get(v, math.inf):
                    best[v] = cost
                    heapq.heappush(todo, (cost, v))
        return best

    def transport_names(self):
        tr = _board.profile().get('transport') or {}
        return tr.get('points') or 'transport_points', tr.get('total') or 'T'

    def displace_hexes(self, h, n, taker):
        """9.14c: where displaced Transport Points may be put: any mapped hex within n of h (enemy units, ZOC and
        terrain do not matter). Hexes holding the capturing side's units are left out."""
        return sorted(x for x in self.tiles if x != h and distance(x, h) <= n and not self.group(x, taker))

    def transport_gaps(self, keys, h, taker=None):
        """Facts 9.14c needs for each Transport Point, the Capture Table columns, and what the board work needs.
        taker is the capturing side; None for an Extender flipped in place, which is not implemented."""
        gaps = []
        tab = self.table('capture_table')
        points, total = self.transport_names()
        cols = {}
        for k in keys:
            st = self.unit(k)['state']
            if type(st.get(points)) != int or type(st.get(total)) != int:
                gaps.append('9.14c: points or load of '+k+' unreadable on the board')
            col = transport_column(self.profiles[k], tab) if isinstance(tab, dict) and 'wagon_max_ma' in tab else None
            if col is None:
                gaps.append('9.14c: printed MA of '+k+' or the Capture Table truck/wagon limit unknown')
            cols.setdefault(col, []).append(k)
        for col in sorted(c for c in cols if c):
            if not capture_column_ok(tab, col):
                gaps.append('capture_table.'+col+' missing or incomplete: 9.14c Capture Table unverified')
        if taker is None:
            return gaps + [EXTENDER_CAPTURE_GAP+' ('+', '.join(keys)+' at '+h+')']
        if not all(callable(getattr(self.plan, f, None)) for f in ('split_transport', 'change_owner')):
            return gaps + [NATIVE_TRANSPORT_GAP+' ('+', '.join(keys)+' at '+h+')']
        owner = other(taker)
        for col in sorted(c for c in cols if c):
            name = _board.transport_counter(taker, col)
            if not name or name not in self.plan.slots:
                gaps.append('9.14c: the pack names no '+col+' counter for '+taker+
                            ' to take captured Transport Points (sides.'+taker+'.transport_counters)')
            kinds = {(self.unit(k)['name'], self.profiles[k].get('organic')) for k in cols[col]}
            if len(kinds) > 1:
                gaps.append('9.14c: '+', '.join(cols[col])+' at '+h+' are a mixture of Transport Points; their owner '
                            'decides which are captured, which is not implemented')
            for k in cols[col]:
                if self.transport_owner(self.profiles[k]['id']) != owner:
                    gaps.append('9.14c: counter of '+k+' does not carry the transport mark of '+owner)
            if isinstance(tab, dict) and isinstance(tab.get('displace_hexes'), dict) and \
                    not self.displace_hexes(h, tab['displace_hexes'].get(col, 0), taker):
                gaps.append('9.14c: no mapped hex within reach to displace the '+col+' of '+h)
        return gaps

    def roll_transport(self, keys):
        """9.14c dice: one roll for the trucks, then one for the wagons. Returns one record per column."""
        tab = self.table('capture_table')
        points, total = self.transport_names()
        groups = {}
        for k in keys:
            u = self.unit(k)
            g = groups.setdefault(transport_column(self.profiles[k], tab), dict(points=0, load_T=0, keys=[], cap=None))
            g['points'] += u['state'][points]
            g['load_T'] += u['state'][total]
            g['keys'].append(k)
            room = max(self.b.layers[u['id']][total][2]) // u['state'][points]
            g['cap'] = room if g['cap'] is None else min(g['cap'], room)
        rolls = {col: sum(self.roll('transport capture '+col, tab['dice'])) for col in sorted(groups)}
        out = transport_capture(groups, tab, rolls)
        return [dict(out[col], column=col, keys=groups[col]['keys'], cap=groups[col]['cap']) for col in sorted(out)]

    def settle_transport(self, h, g, spot, side, enemy):
        """Board work for one column after the roll: split, set the loads, change owner, displace."""
        points, total = self.transport_names()
        caught, over_c = spread(g['captured_points'], g['captured_T'], g['cap'])
        gone, over_d = spread(g['displaced_points'], g['displaced_T'], g['cap'])
        todo = [('displaced', n, per) for n, per in gone] + [('captured', n, per) for n, per in caught]
        pieces = []
        for k in g['keys']:
            uid = self.profiles[k]['id']
            left = self.b.unit(uid)['state'][points]
            chunks = []
            while left:
                role, n, per = todo[0]
                take = min(n, left)
                chunks.append((role, take, per))
                left -= take
                if take == n:
                    todo.pop(0)
                else:
                    todo[0] = (role, n - take, per)
            ids = [uid]
            if len(chunks) > 1:
                ids = list(self.emit('split', id=uid, sizes=[c[1] for c in chunks])['ids'])
                for i, x in enumerate(ids[1:], 2):       # a split-off counter keeps the type data, with its own id
                    key = '{}#{}'.format(k, i)
                    self.profiles[key] = dict(self.profiles[k], id=x)
                    self.ids[x] = key
            pieces += [dict(id=x, role=c[0], points=c[1], T=c[1]*c[2]) for x, c in zip(ids, chunks)]
        require(not todo and sum(p['T'] for p in pieces) + over_c + over_d == g['load_T'], '9.14c load does not add up')
        for sign, op in ((-1, 'spend'), (1, 'receive')):          # take off first, then put on
            for p in pieces:
                d = p['T'] - self.b.unit(p['id'])['state'][total]
                if d*sign > 0:
                    self.emit(op, amount_T=abs(d), side=enemy, purpose='9.14c',
                              **{'source' if op == 'spend' else 'destination': p['id']})
        name = _board.transport_counter(side, g['column'])
        for p in pieces:
            if p['role'] != 'captured':
                continue
            key = self.ids.pop(p['id'])
            if self.b.unit(p['id'])['name'] != name:
                p['id'] = self.emit('reown', id=p['id'], counter=name)['id']
            self.profiles[key] = dict(self.profiles[key], id=p['id'], side=side)
            self.ids[p['id']] = key
            self.s.setdefault('captured_transport', {})[key] = side
        if over_c:
            self.emit('receive', destination=h, amount_T=over_c, side=side, purpose='9.14c captured')
        moved = [p['id'] for p in pieces if p['role'] == 'displaced']
        if moved:
            self.emit('move', ids=moved, path=[spot])
        if over_d:
            self.emit('receive', destination=spot, amount_T=over_d, side=enemy, purpose='9.14c displaced')
        self.refresh()
        tab = self.table('capture_table')
        self.note('transport captured', hex=h, rule='9.14c', column=g['column'], roll=g['roll'], percent=g['percent'],
                  points=g['points'], load_T=g['load_T'], captured_points=g['captured_points'],
                  captured_T=g['captured_T'], displaced_points=g['displaced_points'], displaced_T=g['displaced_T'],
                  to=spot, pieces=pieces, loose_captured_T=over_c, loose_displaced_T=over_d, counter=name,
                  table=tab.get('source'))

    def extender_plan(self, key, rows, side, h):
        """9.14d for one Extender: (plan or None, gaps). plan {key, options, flip}."""
        row = rows.get(key)
        if not isinstance(row, dict):
            return None, ['9.14d: Extender '+key+' not listed in extenders.'+side]
        if row.get('hex') != h:
            return None, ['9.14d: extenders.'+side+' row for '+key+' says '+str(row.get('hex'))+', counter is at '+h]
        if not isinstance(row.get('range'), (int, float)) or row.get('mobility') not in MOBS:
            return None, ['9.14d: Extender '+key+' draw range or mobility unknown']
        flip = row.get('flip')
        layers = (getattr(self.b, 'layers', {}) or {}).get(self.profiles[key]['id'], {})
        if not (isinstance(flip, dict) and flip.get('state') in layers and 'value' in flip):
            return None, ['9.14d: the layer that flips Extender '+key+' to its Transport Point side is not registered '
                          '(extenders row "flip": {"state", "value"} naming a board layer)']
        legal, unknown = self.collapse_hexes(key, row, side, h)
        if legal:
            return dict(key=key, options=legal, flip=dict(flip)), []
        if unknown:
            return None, ['9.14d: trace supply unknown in '+', '.join(unknown)+' for collapsing Extender '+key]
        # no legal hex: flip in place and check capture per 9.14c
        return None, ['9.14d: no legal collapse hex for Extender '+key+'; it flips in place and checks 9.14c'] + \
            self.transport_gaps([key], h)       # no taker: not implemented

    def capture_scan(self, h, side):
        """What an Attack-Capable unit of side would capture on entering h, and what is missing to do it."""
        enemy = other(side)
        found = dict(supply=[], base=None, aircraft=[], ships=[], port=False, hedgehog=bool(self.fort(h)),
                     transport=[], extenders=[])
        gaps = []
        dump = _board.supply_of(enemy)
        if not dump:
            gaps.append('no supply counter registered for '+enemy+' in the pack')
        rows = {e.get('id'): e for e in self.p.get('extenders', {}).get(enemy, []) if isinstance(e, dict)}
        points = (_board.profile().get('transport') or {}).get('points') or 'transport_points'
        for uid in self.index.get(h, []):
            u = self.b.unit(uid)
            if dump and u['name'] == dump:      # profile dumps and loose change tokens alike
                found['supply'].append(uid)
                continue
            key = self.ids.get(uid)
            if key:
                v = self.profiles[key]
                if v['kind'] == 'transport' and v['side'] == enemy:
                    (found['extenders'] if key in rows or v.get('extender') else found['transport']).append(key)
                continue
            if uid in self.p.get('noncombat', []) or points in u['state']:
                if self.transport_owner(uid) != side:
                    gaps.append('9.14c: non-combat counter '+u['name']+' '+uid+' at '+h+
                                ' is not registered in the sector types (kind transport)')
        for k, v in sorted(self.profiles.items()):
            if v['side'] == enemy and v['kind'] in ('air', 'ship') and self.loc(k) == h:
                found['aircraft' if v['kind'] == 'air' else 'ships'].append(k)
        if found['transport']:
            gaps.extend(self.transport_gaps(found['transport'], h, side))
        plans = []
        for k in found['extenders']:
            plan, why = self.extender_plan(k, rows, enemy, h)
            gaps.extend(why)
            if plan:
                plans.append(plan)
        found['extenders'] = plans
        if self.has_base(h):
            owner = self.base_side(h)
            if owner is None:
                gaps.append('air base owner unknown at '+h)
            elif owner == enemy:
                found['base'] = h
        elif found['aircraft']:
            gaps.append('enemy aircraft at '+h+' without a known air base')
        space = self.p.get('airspace', {}).get(h, {})
        found['port'] = (h in self.p.get('ports', []) or 'port_hits' in space) and \
            self.s.get('port_owner', {}).get(h) != side
        if found['supply'] and not capture_column_ok(self.table('capture_table'), 'supply'):
            gaps.append('capture_table.supply missing or incomplete: 9.14b Capture Table unverified')
        if found['base'] and found['aircraft']:
            if not air_table_ok(self.table('air_base_capture')):
                gaps.append('air_base_capture missing or incomplete: 9.14f Air Base Capture Table unverified')
            for k in found['aircraft']:
                _, unsure = self.refuges(k, h, enemy)
                if unsure:
                    gaps.append('9.14f: owner of air base '+', '.join(unsure)+' unknown, refuge for '+k+' undecided')
        return found, gaps

    def require_capture(self, h, side):
        found, gaps = self.capture_scan(h, side)
        require(not gaps, 'capture unresolved at '+h+': '+'; '.join(gaps))
        return found

    def capture(self, t, h, found, advance=True):
        """Apply 9.14 after the advancing units entered h. Returns aircraft still to displace; Extenders still to
        collapse go to t['_collapse'] (the owner picks the hex in the displace stage).
        Every capture here is made by advance after combat (9.12g C), which the Air Base Capture Table modifies."""
        side = self.actor
        enemy = other(side)
        if found['supply']:
            self.capture_supply(h, found['supply'], side, enemy)
        if found.get('extenders'):
            t['_collapse'] = found['extenders']
        if found.get('transport'):
            t['_transport'] = self.roll_transport(found['transport'])    # the board work waits for the owner's hex
        if found['hedgehog']:
            self.s.setdefault('control', {})[h] = side
        if found['port']:
            self.s.setdefault('port_owner', {})[h] = side
            self.note('port captured', hex=h, rule='9.14h')
        for k in found['ships']:
            self.kill(k)
        if found['ships']:
            self.note('ships destroyed', hex=h, units=found['ships'], rule='9.14g')
        survivors = []
        if found['base']:
            self.s.setdefault('base_owner', {})[h] = side
            tab = self.table('air_base_capture')
            rolls = {}
            for k in found['aircraft']:
                active = bool(self.stats(k)['active'])
                dice = self.roll('air base capture '+k, tab['dice'])
                total = sum(dice) + (tab['drm']['active'] if active else 0) + (tab['drm']['advance'] if advance else 0)
                result = 'reduce' if total <= tab['reduce_max'] else 'none'
                rolls[k] = dict(roll=sum(dice), modified=total, active=active, result=result)
                if result == 'reduce' and self.air_hit(k):
                    rolls[k]['destroyed'] = True
                else:
                    survivors.append(k)
            self.note('air base captured', hex=h, rule='9.14f', aircraft=rolls, table=tab.get('source'))
        return survivors

    def capture_supply(self, h, tokens, side, enemy):
        tab = self.table('capture_table')
        held = [(uid, self.b.unit(uid)['state']['T']) for uid in tokens]
        total = sum(n for _, n in held)
        roll = sum(self.roll('supply capture', tab['dice']))
        share = tab['supply'][str(roll)]
        got = nearest(total*share/100.0)    # nearest token; T is the smallest token
        for uid, n in held:
            if n:
                self.emit('spend', source=uid, amount_T=n, side=enemy, purpose='9.14b capture')
        for k, v in list(self.profiles.items()):
            if v['kind'] == 'dump' and v['id'] not in self.b.units:
                self.s.setdefault('depleted', []).append(k)
                self.s.get('change_T', {}).pop(k, None)
                del self.profiles[k]
        if got:
            self.emit('receive', destination=h, amount_T=got, side=side, purpose='9.14b captured')
        self.note('supply captured', hex=h, rule='9.14b', before_T=total, roll=roll, percent=share,
                  captured_T=got, destroyed_T=total-got, table=tab.get('source'))

    def refuges(self, k, h, side):
        """9.14f friendly air bases within twice the plane's range: (known, owner unknown)."""
        radius = self.profiles[k]['radius']
        near = sorted(set(self.p.get('bases', {})) | {x for x in self.tiles if self.markers(x, 'Airbase')})
        known, unsure = [], []
        for b in near:
            if b == h or distance(b, h) > 2*radius:
                continue
            owner = self.base_side(b)
            if owner == side:
                known.append(b)
            elif owner is None:
                unsure.append(b)
        return known, unsure

    def do_displace(self, t):
        """9.14c Transport Points: the owner picks the hex for the part that was not captured (settle_transport).
        9.14f survivors: the owner picks a friendly base within 2x range, else the plane is destroyed.
        9.14d Extenders: the owner picks a legal hex; the Extender moves there and flips to its Transport Point side."""
        h = t['target']
        enemy = other(self.actor)
        planes = t.get('_displace') or []
        exts = t.get('_collapse') or []
        loads = t.get('_transport') or []
        spots = {}
        for g in loads:                      # 9.14c: the owner picks where the displaced part of each column goes
            if g['displaced_points'] or g['displaced_T']:
                ops = self.displace_hexes(h, g['displace_hexes'], self.actor)
                spots[g['column']] = self.ask(t, enemy, 'displace_transport_'+g['column'], ops) if len(ops) > 1 else ops[0]
        picks = {}
        for k in planes:
            options = self.refuges(k, h, enemy)[0]
            if len(options) > 1:
                picks[k] = self.ask(t, enemy, 'displace_'+k, options)
            else:
                picks[k] = options[0] if options else None
        moves = {}
        for e in exts:
            ops = e['options']
            moves[e['key']] = self.ask(t, enemy, 'collapse_'+e['key'], ops) if len(ops) > 1 else ops[0]
        for k in planes:
            if picks[k]:
                self.walk([k], [picks[k]])
                self.change(k, 'active', False)
            else:
                self.kill(k)
        if planes:
            self.note('aircraft displaced', hex=h, rule='9.14f', to=picks)
        for e in exts:
            self.walk([e['key']], [moves[e['key']]])
            self.change(e['key'], e['flip']['state'], e['flip']['value'])
            self.s.setdefault('collapsed', []).append(e['key'])     # no longer an Extender (supply_trace skips it)
        if exts:
            self.note('extender collapsed', hex=h, rule='9.14d', to=moves)
        for g in loads:
            self.settle_transport(h, g, spots.get(g['column']), self.actor, enemy)
