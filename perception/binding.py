"""启动包到已加载 VSAV 的只读投影。未标定的格边及印刷数值不能补猜。"""
from collections import defaultdict
import re
from .base import need


def counters(package, snap):
    by = defaultdict(list)
    for r in package.counters()['items']:
        by[r['name'].casefold()].append(r)
    bound, missing = {}, {}
    for p in snap['pieces']:
        if p['category'] not in ('ground','air','transport','ship','masked'):
            continue
        uid, state = p['id'], p['state']
        need(uid not in bound and uid not in missing,'bad_request','重复原生 ID '+uid)
        choices = [r for r in by[(p['name'] or '').casefold()]
                   if r.get('id',uid)==uid and r.get('art',p.get('art'))==p.get('art')]
        precise = [r for r in choices if r.get('id')==uid]
        choices = precise or choices
        if len(choices)!=1 or p['category']=='masked':
            missing[uid]='ambiguous' if len(choices)>1 else 'unidentified'
            continue
        r = choices[0]
        v = dict(r.get('values',{}))
        back = state.get('mode')=='move' or state.get('reduced') is True
        face = 'back' if back else 'front'
        if ('front' in v or 'back' in v) and (not v.get(face) or
                ('mode' not in state and 'reduced' not in state)):
            missing[uid]='unknown face'
            continue
        v.update(v.get(face,{}))
        for key in ('front','back'):
            v.pop(key,None)
        if not v.get('side') or v['side']!=p['side']:
            missing[uid]='side'
            continue
        if p['category']=='ground':
            if type(v.get('steps'))!=int or not 0<=state.get('losses',0)<v['steps']:
                missing[uid]='steps'
                continue
            v['remaining_steps']=v['steps']-state.get('losses',0)
        bound[uid]=dict(name=p['name'],art=p.get('art'),hex=p['hex'],face=face,kind=r['kind'],
                        formation=v.get('formation') or v.get('unit_type'),values=v)
    return dict(denominator=len(bound)+len(missing),matched=len(bound),bound=bound,missing=missing)


def overlay(package, pack, snap, state, first, boards):
    from .world import build_profile
    from field_ops import ring
    hx=pack.get('hexes')
    tiles=dict(hx['hexes'])
    edges={tuple(sorted((a,b))):v for a,b,v in hx['edges']}
    mapped, gaps, restrictions = {}, [], {}
    def key(r):
        name=str(r['hex']).upper()
        board=boards.get(r.get('board'),r.get('board'))
        if name[0].isdigit():
            name=str(board)+name
        need(re.fullmatch(r'[ABC][1-9][0-9]?\.[0-9]{2}',name) and
             (board not in ('A','B','C') or name[0]==board),'not_covered','图版格号无法对齐 '+name)
        return name
    for r in package.map()['hexes']:
        h=key(r)
        need(h not in mapped,'bad_request','重复格 '+h)
        mapped[h]=r
        tiles[h]=dict(terrain=r['terrain'],ground=r.get('ground',r['terrain']))
    tec=pack.get('terrain')
    for a,r in mapped.items():
        for direction, features in r.get('sides',{}).items():
            names=dict(zip(('N','S','NE','SE','NW','SW'),ring(a)))
            b=names.get(direction.upper(),direction)
            if b not in tiles or b not in ring(a):
                gaps.append([a,b,'unmapped'])
                continue
            pair=tuple(sorted((a,b)))
            fs=set(features if isinstance(features,list) else [features])
            rivers=fs.intersection(tec['rivers'])
            roads=fs.intersection(tec['roads'])
            unknown=fs-rivers-roads-{'bridge','ferry','ford','impassable','plain','no_zoc'}
            if unknown or len(roads)>1 or len(rivers)>1:
                gaps.append([a,b,'unrated'])
                fs.add('impassable')
            spec=dict(road=next(iter(roads),None),river=next(iter(rivers),None))
            if pair in restrictions and restrictions[pair]!=fs:
                gaps.append([a,b,'asymmetric'])
                fs=fs|restrictions[pair]|{'impassable'}
            restrictions[pair]=fs
            edges[pair]=spec
    class Overlay:
        id=pack.id
        param=pack.param
        def get(self,name):
            return dict(hx,hexes=tiles,edges=[[a,b,v] for (a,b),v in edges.items()]) if name=='hexes' else pack.get(name)
    p=build_profile(Overlay(),snap,state,first)
    for row in p['edges']:
        fs=restrictions.get(tuple(sorted(row[:2])))
        if fs:
            code=row[2]+'/'+'+'.join(sorted(fs))
            p['edges_tec'][code]=dict(p['edges_tec'][row[2]],features=sorted(fs),
                                       blocked='impassable' in fs,no_zoc='no_zoc' in fs)
            row[2]=code
    p['alignment']=dict(hexes=len(mapped),edges=len(restrictions),missing=gaps)
    return p
