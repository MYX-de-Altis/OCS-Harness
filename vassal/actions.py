"""Compile public decisions into ordered engine commands, retaining preconditions."""
from collections import Counter
import json
import re
import sys
from native import require, HERE
import board as _board
import logistics
import harness_imports
from board import face_values, printed

# Load the dice journal by path. A bare "import ledger" would pick up loop/ledger.py
# when the scheduler shares the process.
ledger = harness_imports.turn_script('ledger')

sys.path.insert(0, str(HERE.parent))
from analysis_tools import ocs_crt_calculator as crt
from analysis_tools.combat import column


def lookup(spec, dice):
    ledger.validate(dice)
    require(len(dice)==2,'expected 2d6')
    shift=spec.get('shift',0)
    require(type(shift)==int,'expected integer shift')
    if spec['table']=='barrage':
        require(spec['strength']>0,'invalid fire strength')
        col=crt.shifted_barrage_column_index(spec['strength'],shift)
        return dict(column=crt.BARRAGE_COLUMNS[col], result=crt.BARRAGE_TABLE[sum(dice)][col])
    require(spec['table']=='crt','supported tables: crt, barrage')
    a,d,t=spec['attack'],spec['defense'],spec['terrain']
    require(a>=0 and d>=0 and t in crt.TERRAIN_ROWS,'invalid battle parameters')
    col=crt.shift_column(column(a,d,t),shift)
    row=crt.clamp_roll(sum(dice)+spec['drm'])
    return dict(column=crt.TERRAIN_ROWS[t][crt.CRT_COLUMNS.index(col)],row=row,result=crt.CRT[col][row])


def clean():
    """各阵营的清理命令，取自数据包清单的 board.cleanup。"""
    return _board.cleanup()


class Plan:
    def __init__(self, board, catalog, journal, previous, first=None):
        self.b=board
        self.sop,self.slots=catalog
        self.journal=journal
        self.pending=previous.get('pending')
        # 前一份 checkpoint 没有先手（中途入局的起点存档没有 checkpoint）时，用写入入口从正式时点给的 first。
        # 只在归某一方的节点 3–32 采用：0–2 先手可以未定，33 之后重定。
        require(first is None or first in _board.sides(),'bad first side')
        self.first=previous.get('first') or (first if 3<=board.phase<=32 else None)
        self.history=previous.get('events',{}).copy()
        self.instructions=[]
        self.messages=[]
        self.phases=[]
        self.changed=set()
        self.moved=set()
        self.removed=set()
        self.serial=0

    def emit(self,*args):
        self.instructions.append(args)

    def change(self,k,key,value):
        u=self.b.unit(k)
        layer=self.b.layers[k].get(key)
        require(layer is not None,'unsupported layer '+key+' on '+k)
        ix,old,options,offset=layer
        require(type(value)==type(options[0]) and value in options,'invalid value for '+key)
        new=options.index(value)+offset
        require(old!=new,'no change to '+key+' on '+k)
        if key=='losses' and u['state']['show_loss']!=bool(value):
            self.change(k,'show_loss',bool(value))
        fmt=lambda n:str(bool(n)).lower() if key=='show_loss' else str(n)
        self.emit('set',k,ix,fmt(old),fmt(new))
        layer[1]=new
        u['state']=face_values(self.b.layers[k])
        self.changed.add((k,key))

    def remove(self,k):
        self.b.unit(k)
        self.emit('remove',k)
        self.removed.add(k)
        del self.b.units[k]

    def walk(self, ids, path):
        require(isinstance(path,list) and path and isinstance(ids,list) and ids and len(set(ids))==len(ids),
                'expected unique ids and a nonempty path')
        for target in path:
            pt,snap=self.b.target(target)
            for k in ids:
                u=self.b.unit(k)
                require(pt!=u['position'],'same destination '+k)
                self.emit('move',k,*pt,str(snap).lower())
                self.moved.add(k)
                u['position']=pt
                u['hex']=printed(pt) if self.b.gb else None

    def create(self,name,where,alias=None):
        require(name in self.slots,'marker unavailable '+name)
        pt,snap=where
        self.serial+=1
        k=alias or '@new'+str(self.serial)
        require(re.fullmatch(r'@[a-zA-Z0-9_-]+',k) and k not in self.b.units and k not in self.removed,'bad alias')
        self.emit('place',k,self.slots[name],*pt,str(snap).lower())
        self.moved.add(k)
        self.b.layers[k]=_board.placed(name)     # 新放的标志带哪些状态层，按数据包的 board.placed
        self.b.units[k]=dict(name=name,id=k,position=pt,hex=printed(pt) if self.b.gb else None,
                             state=face_values(self.b.layers[k]))
        return k

    def split_transport(self,k,sizes):
        """把一枚多点运输算子拆成几枚，各带 sizes 里的点数，原算子留作第一枚。每点装载不变，所以合计装载不变。
        返回各枚的编号（第一枚是原编号，其余是新放的 @ 别名）。备件数不设上限（rules/ocs43.json 的裁定）。"""
        u=self.b.unit(k)
        tr=_board.profile().get('transport') or {}
        key,total=tr.get('points'),tr.get('total')
        size=self.b.layers[k].get(key) if key else None
        require(size is not None,'not a multi-point transport counter '+k)
        ix,old,options,offset=size
        points=options[old-offset]
        require(isinstance(sizes,list) and len(sizes)>=2 and all(type(n)==int and n in options for n in sizes)
                and sum(sizes)==points,'transport split must conserve '+str(points)+' points')
        load=self.b.layers[k].get(total)
        per=tuple(c//points for c in load[2]) if load else None
        require(load is None or all(c==n*points for c,n in zip(load[2],per)),'uneven transport load on '+k)
        ids=[k]
        for n in sizes[1:]:
            self.serial+=1
            x='@split'+str(self.serial)
            require(x not in self.b.units and x not in self.removed,'bad alias')
            self.emit('clone',x,k)
            self.moved.add(x)
            self.b.layers[x]={name:list(v) for name,v in self.b.layers[k].items()}
            self.b.g[x]=self.b.g[k]
            self.b.units[x]=dict(u,id=x,state=dict(u['state']))
            ids.append(x)
        for x,n in zip(ids,sizes):
            layer=self.b.layers[x][key]
            new=options.index(n)+offset
            if new!=layer[1]:
                self.emit('set',x,ix,str(layer[1]),str(new))
                layer[1]=new
                self.changed.add((x,key))
            if load:
                self.b.layers[x][total][2]=tuple(c*n for c in per)
            self.b.units[x]['state']=face_values(self.b.layers[x])
        return ids

    def change_owner(self,k,name):
        """把运输算子 k 换成算子面板里的 name（另一方的同类运输算子）：在原处放一枚 name，设成同样的点数和每点装载，
        再移除 k。返回新算子的别名。缴获运输点（9.14c）时用。"""
        u=self.b.unit(k)
        tr=_board.profile().get('transport') or {}
        key,total=tr.get('points'),tr.get('total')
        old=self.b.layers[k]
        require(key and key in old,'not a transport counter '+k)
        text=getattr(self.slots,'text',{}).get(name)
        require(text and name in self.slots and name!=u['name'],'no other transport counter '+str(name))
        new=_board.fields(text,name)
        require(key in new and (total in new)==(total in old),name+' does not carry the same layers as '+u['name'])
        n=old[key][2][old[key][1]-old[key][3]]
        require(n in new[key][2],name+' has no '+str(n)+'-point side')
        first=new[key][2][new[key][1]-new[key][3]]
        x=self.create(name,(u['position'],False))
        self.b.layers[x]={a:list(v) for a,v in new.items()}
        self.b.g[x]=text
        size=self.b.layers[x][key]
        at=size[2].index(n)+size[3]
        if at!=size[1]:
            self.emit('set',x,size[0],str(size[1]),str(at))
            size[1]=at
            self.changed.add((x,key))
        if total in old:
            was=tuple(c//n for c in old[total][2])
            per=tuple(c//first for c in new[total][2])
            load=was[old[total][1]-old[total][3]]
            require(load in per,name+' cannot carry '+str(load)+'T a point')
            lay=self.b.layers[x][total]
            at=per.index(load)+lay[3]
            if at!=lay[1]:
                self.emit('set',x,lay[0],str(lay[1]),str(at))
                lay[1]=at
                self.changed.add((x,total))
            lay[2]=tuple(c*n for c in per)
        self.b.units[x]['state']=face_values(self.b.layers[x])
        self.remove(k)
        return x

    def loose(self,where,name):
        pt,_=where
        return [k for k,u in self.b.units.items() if u['name']==name and u['position']==pt]

    def set_dump(self,where,name,ids,total):
        require(0<=total<=4000 and name in _board.supply(),'invalid dump')
        for amount in reversed(_board.tokens()):
            while total>=amount:
                k=ids.pop(0) if ids else self.create(name,where)
                if self.b.unit(k)['state']['T']!=amount:
                    self.change(k,'T',amount)
                total-=amount
        for k in ids:
            self.remove(k)

    def adjust(self,ref,amount,side,what='支出'):
        def cover(old):         # same refusal text as check.py and quote.py
            require(old+amount>=0,logistics.shortage(what,'{} 需 {}T，可用 {}T，缺 {}T'.format(ref,-amount,old,-amount-old)))
        require(side in _board.sides(),'supply side must be one of '+', '.join(_board.sides()))
        name=_board.supply_of(side)
        require(name,'no supply counter registered for '+side)
        if isinstance(ref,str) and ref in self.b.units:
            u=self.b.unit(ref)
            require('T' in u['state'],'unsupported supply source '+ref)
            old=u['state']['T']
            if u['name'] not in _board.supply():
                mark=_board.transport_mark(side)
                require(mark,'no transport mark registered for '+side)
                require(mark in self.b.g[ref],'wrong truck side')
                cover(old)
                self.change(ref,'T',old+amount)
                return [old,old+amount]
            require(u['name']==name,'wrong supply side')
            ids=[ref]
            where=(u['position'],False)
        else:
            where=self.b.target(ref)
            ids=self.loose(where,name)
            old=sum(self.b.unit(k)['state']['T'] for k in ids)
        cover(old)
        self.set_dump(where,name,ids,old+amount)
        return [old,old+amount]

    def apply(self,d):
        op=d['action']
        k=d.get('id')
        if op=='move':
            self.walk(d['ids'],d['path'])
        elif op=='set_state':
            require(d['state'] not in ['T','show_loss','transport_points','load_per_point'],'use inventory or losses operation')
            if 'from' in d:
                require(self.b.unit(k)['state'][d['state']]==d['from'],'old state mismatch')
            self.change(k,d['state'],d['value'])
        elif op=='split':
            return dict(ids=self.split_transport(k,d['sizes']))
        elif op=='reown':
            return dict(id=self.change_owner(k,d['counter']))
        elif op=='marker':
            if d['operation']=='place':
                require(_board.markers().match(d['type']),'not a generic marker')
                return dict(alias=self.create(d['type'],self.b.target(d['target']),d.get('alias')))
            if d['operation']=='remove':
                require(_board.markers().match(self.b.unit(k)['name']),'only generic markers may be removed')
                self.remove(k)
            else:
                require(d['operation']=='move','unknown marker operation')
                self.walk([k],[d['target']])
        elif op in ('spend','transfer','receive','refit'):
            n=1 if op=='refit' else d['amount_T']
            require(type(n)==int and n>0,'amount_T must be a positive integer')
            side=d['side']
            result={}
            if op!='receive':
                result['debit']=self.adjust(d['source'],-n,side,logistics.native_kind(d))
            if op in ('transfer','receive'):
                if op=='transfer':
                    require(d['source']!=d['destination'],'identical endpoints')
                result['credit']=self.adjust(d['destination'],n,side)
            if op=='refit':
                base=self.b.target(d['base'])[0]
                require(0<len(d['ids'])<=2*d['level'],'refit capacity exceeded')
                for p in d['ids']:
                    require(self.b.unit(p)['position']==base,'aircraft away from base')
                    self.change(p,'active',True)
            return result
        elif op=='phase':
            old=self.b.phase
            new=d['next']
            require(d['expected']==old and type(new)==int and 0<=new<34 and old!=new,'unexpected phase')
            require(new==(old+1)%34 or d.get('sync_reason'),'skipping SoP requires sync_reason')
            if old==33 and new==0:
                track=_board.track()
                require(track.get('turn'),'no date marker registered for this module')
                require(self.b.unit(d['turn_marker'])['name']==track['turn'],'expected date marker')
                self.walk([d['turn_marker']],[d['date_position']])
                if 'month_marker' in d:
                    require(track.get('month'),'no month marker registered for this module')
                    require(self.b.unit(d['month_marker'])['name']==track['month'],'expected month marker')
                    self.walk([d['month_marker']],[d['month_position']])
                self.first=None
            if 'first' in d:
                require(d['first'] in clean() and (self.first in (None,d['first']) or d.get('sync_reason')),'bad first side')
                self.first=d['first']
            self.emit('phase',old,new)
            self.b.phase=new
            actor=None
            if self.first and 3<=new<=32:
                actor=self.first if (new<18) != (new in (10,11,25,26)) else next(s for s in clean() if s!=self.first)
            return dict(sop=self.sop[new],actor=actor)
        elif op=='menu':
            self.b.unit(k)
            unsafe=_board.unsafe_menu()
            require(unsafe is not None,'menu commands are not registered for this module')
            require(d['command'] and d['command'] not in unsafe,'unsafe or interactive menu action')
            self.emit('menu',k,d['command'])
        elif op=='cleanup':
            require(self.b.phase in (17,32) and self.first,'cleanup requires known player and cleanup phase')
            side=self.first if self.b.phase==17 else next(s for s in clean() if s!=self.first)
            require(side==d['side'],'wrong cleanup side')
            for label in clean()[side]:
                self.emit('global',label)
        elif op=='roll':
            if d.get('source') == 'vassal':
                require(hasattr(self, 'weather_roll'), 'weather roll requires the bound VASSAL executor')
                return self.weather_roll(d)
            count=d['count']
            require(type(count)==int and (d.get('source')=='local')!=('dice' in d),'choose recorded dice or local')
            event=d['event']
            self.journal.order(event,d)
            roll=self.journal.roll(event,event,count,d.get('dice'),d.get('source')=='local')
            return dict(dice=roll['d6'],total=roll['total'],source=roll['source'])
        elif op=='lookup':
            return lookup(d,self.history[d['roll']]['dice'])
        elif op=='checkpoint':
            self.pending=d['pending']
            require(isinstance(self.pending,dict) and self.pending,'need a pending decision')
        elif op=='resume':
            require(self.pending and d['pending']==self.pending and d['decision'],'unmatched decision')
            self.pending=None
        elif op=='note':
            if d.get('source')=='vassal':
                require(hasattr(self,'weather_roll'),'fixed weather requires project table')
                return self.weather_roll(d)
            require(d['text'].strip(),'empty note')
        else:
            raise ValueError('unknown action '+op)
        return {}

    def compile(self, actions):
        require(isinstance(actions,list) and actions,'empty actions')
        for i,d in enumerate(actions):
            key=d['event']
            require(re.fullmatch(r'[\w.-]+',key) and key not in self.history,'duplicate or invalid event '+key)
            require(not self.pending or d['action']=='resume','resolve pending decision first')
            if d['action'] in ('menu','cleanup'):
                require(i==len(actions)-1,'native menu or cleanup must finish the batch')
            self.emit('step',len(self.messages))
            result=self.apply(d)
            self.history[key]=dict(action=d['action'],**result)
            self.phases.append(self.b.phase)
            text=json.dumps(dict(d, outcome=result),ensure_ascii=False,separators=(',',':'))
            require('\\' not in text, 'avoid quotes, backslashes and newlines in VLOG fields')
            self.messages.append(text)
        return self

    def validate(self,events,end):
        from board import Board
        after=Board(end)
        alias={e[1]:e[2] for e in events if e[0]=='ALIAS'}
        require(after.phase==self.b.phase,'wrong final phase')
        for k in self.removed:
            require(alias.get(k,k) not in after.units,'removal not applied '+k)
        for k in self.moved-self.removed:
            expected=self.b.unit(k)
            u=after.unit(alias.get(k,k))
            if k.startswith('@'):
                require(u['name']==expected['name'],'wrong marker '+k)
            if expected['hex']:
                require(u['hex']==expected['hex'],'wrong landing hex '+k)
                others=[o for o in after.units.values() if o['hex']==u['hex']]
                require(len({o['position'] for o in others})==1,'split landing in '+u['hex'])
            else:
                require(u['position']==expected['position'],'wrong landing position '+k)
        for k,key in self.changed:
            if k not in self.removed:
                require(after.unit(alias.get(k,k))['state'][key]==self.b.unit(k)['state'][key],'wrong state '+k)
        # Verify resource quantities independently from the encoded move list.
        def inventory(board):
            return Counter((u['position'][0],u['hex'] or u['position'],u['name'],u['state']['T'])
                           for u in board.units.values() if 'T' in u['state'])
        require(inventory(after)==inventory(self.b),'inventory mismatch after native commands')
        return alias
