"""Parameter-level resolution. Each stage commits to the shadow board before reading the next."""
from copy import deepcopy
from collections import Counter
import math
import re
from field_ops import Field, other, distance, attrition, MOVE, COMBAT, ALLOWED, WINDOW, SIDE
from field_ops import clock as _clock
# 2.3 First Player Determination Segment; 12.8e Breakout Segment
ALLOWED = dict(ALLOWED, initiative=['initiative'], breakout=['breakout'])
import fire_branches
ALLOWED.update({w: ALLOWED[w]+['naval'] for w in fire_branches.NAVAL_WINDOWS})
import modes
ALLOWED.update({w: ALLOWED[w]+['release'] for w in ('reaction_move','reaction_fire','exploitation_move',
                                                   'exploitation_fire','exploitation_combat')})
BREAKOUT_RANGE = 15     # 12.8e B
import breakout_rules
import logistics
import supply_trace
import internals
from native import require
from actions import crt
from analysis_tools.probability import modifiers, flak, FACILITY
from results import Results
from ground_combat import GroundCombat, parse_options
import air_missions
from air_missions import AirMissions
ALLOWED.update({w: ALLOWED[w]+list(air_missions.MOVE_OPS) for w in ('movement','reaction_move','exploitation_move')})
import transport_ops
from transport_ops import TransportOps
ALLOWED.update({w: ALLOWED[w]+list(transport_ops.ANY_MOVE)+(list(transport_ops.MOVEMENT_ONLY) if w=='movement' else [])
                for w in ('movement','reaction_move','exploitation_move')})

# pay() 的 reason → logistics.CONSEQUENCE 的键
PAID_FOR={'formation fuel':'编队燃油','single unit fuel':'单枚燃油','HQ fuel':'HQ 燃油','overrun':'进攻补给','regular':'进攻补给',
          'defense':'防守补给','artillery':'炮击补给','eat off map':'吃补给'}

class Wait(Exception):
    pass

def clock(phase,first,pending=None,authorized=(),profile=None):
    """field_ops.clock plus the task windows added in this file."""
    r=_clock(phase,first,pending,authorized)
    w=r['window']
    if r['status']=='REVIEW' and w in ALLOWED and (r['decision_side'] or (w=='initiative' and not first)):
        r.update(status='READY',candidates=ALLOWED[w])
    if w in fire_branches.NAVAL_WINDOWS and r['status']=='READY':
        ships=fire_branches.has_ships(profile,r['decision_side'])
        r['candidates']=[c for c in r['candidates'] if c!='naval']+(['naval'] if ships else [])
    return r

def query(board,profile,previous,d):
    q=d['op']
    if q=='next':
        return clock(board.phase,previous.get('first') or profile.get('first'),previous.get('pending'),d.get('authority',[]),
                     profile)
    state=deepcopy(previous.get('field',{}))
    f=Field(board,profile,state)
    f.refresh()
    modes.attach(f,previous.get('modes') or state.get('modes'))
    if q=='hex':
        return f.describe(d['hex'])
    if q=='unit':
        return f.stats(d['unit'])
    if q=='route':
        ways=f.route(d['unit'])
        if 'target' in d:
            return dict(reachable=d['target'] in ways,route=ways.get(d['target']))
        return ways
    if q=='supply':
        return f.supply(d['unit'],d['source'],d.get('hq'),d.get('trace',False))
    raise ValueError('unknown field query')

class Resolver(GroundCombat,Results,AirMissions,TransportOps,Field):
    def __init__(self,plan,intent,previous):
        self.plan=plan
        self.d=intent['order']
        self.auth=self.d['authority']
        require(isinstance(self.auth,list) and all(x in SIDE for x in self.auth),'invalid authority')
        self.prefix=self.d['id']
        require(re.fullmatch(r'[A-Za-z0-9_-]+',self.prefix),'bad order id')
        self.actions=[]
        self.report=[]
        self.fixture=self.d.get('test',False)
        require(type(self.fixture)==bool and (self.fixture or not {'rolls','setup_phase'}.intersection(self.d)),
                'only isolated tests may calibrate SoP or prescribe dice')
        self.rolls=self.d.get('rolls',{})
        self.policy=self.d.get('decisions',{})
        self.seq=0
        self.options=parse_options(intent.get('options'))   # host-provided (startup package + user declarations); None = none enabled
        self.transport_host=intent.get('transport')
        state=deepcopy(previous.get('field',{}))
        if state:
            require(state['profile']==intent['profile_sha'] and state['test']==self.fixture,'sector or test/live mismatch')
            require(state['phase']==plan.b.phase,'new phase requires new field context')
        super().__init__(plan.b,intent['profile'],state)
        self.refresh()
        internals.load(self,previous)
        self.todo=self.s.pop('queue',[])
        self.s.update(test=self.fixture,profile=intent['profile_sha'])
        if 'setup_phase' in self.d:
            require(not set(previous)-{'modes','internals'} and self.phase==0 and intent['origin']==self.p['setup_sha'],
                    'fixture only on original setup')
            self.note('TEST ONLY. Independent fixture. Prior turn phases not played.')
            known=dict(first=self.first) if self.first else {}
            self.emit('phase',expected=0,next=self.d['setup_phase'],sync_reason='isolated test fixture',**known)
            self.phase=self.b.phase
        self.first=plan.first or self.first
        self.s.update(first=self.first,phase=self.phase)
        modes.attach(self,self.s.pop('modes',None) or previous.get('modes'))
        self.plan.first=self.first
        self.actor=clock(self.phase,self.first)['actor']
        if plan.pending:
            pending=plan.pending
            require(self.todo and not self.d.get('tasks') and pending['side'] in self.auth,'wrong side or new tasks before resume')
            require('answer' in self.d,'missing answer')
            self.emit('resume',pending=pending,decision={'answer':self.d['answer']})
            self.todo[0].setdefault('_answers',{})[pending['key']]=self.d['answer']
        else:
            require(self.d.get('tasks') and not self.todo,'need tasks')
            for t in self.d['tasks']:
                require(t['op'] in ALLOWED.get(WINDOW[self.phase],[]) and all(not x.startswith('_') for x in t),
                        'unsupported task or wrong phase '+t['op'])
                self.todo.append(dict(t,_stage='start',_origin=[self.prefix,len(self.todo)]))
        self.note(('TEST ' if self.fixture else '')+'order '+self.prefix+' '+WINDOW[self.phase])

    def emit(self,action,**params):
        key=self.prefix+'.'+str(len(self.actions)+1)
        a=dict(action=action,event=key,**params)
        if getattr(self,'current',None):
            a['task']='{}#{}'.format(*self.current)
        self.plan.compile([a])
        self.actions.append(a)
        if action in ('marker','move','spend','receive','transfer','split','reown'):
            self.refresh()
        return self.plan.history[key]

    def note(self,text,**detail):
        self.report.append(dict(text=text,**detail))
        self.emit('note',text=text,**detail)

    def roll(self,label,n):
        self.seq+=1
        kw=dict(source='local')
        if self.rolls:
            require(str(self.seq) in self.rolls,'missing test roll '+str(self.seq))
            kw=dict(dice=self.rolls[str(self.seq)])
        return self.emit('roll',count=n,purpose=label,**kw)['dice']

    def ask(self,t,side,key,choices=None):
        answers=t.setdefault('_answers',{})
        if key in answers:
            value=answers[key]
        elif side in self.auth and key in self.policy.get(side,{}):
            value=self.policy[side][key]
            answers[key]=value
        else:
            self.wait(side,key,choices)
        if choices is not None:
            if value not in choices:
                del answers[key]
                self.wait(side,key,choices)
        return value

    def wait(self,side,key,choices=None):
        self.emit('checkpoint',pending=dict(side=side,key=key,actor=side,choice=key,combat=self.prefix,
                                          choices=choices,stage=self.todo[0]['_stage'],
                                          target=self.todo[0].get('target')))
        raise Wait()

    def execute(self):
        try:
            while self.todo:
                t=self.todo[0]
                self.current=t.get('_origin')
                step=t['_stage']
                nxt=getattr(self,'do_'+step)(t)
                if nxt:
                    t['_stage']=nxt
                else:
                    self.todo.pop(0)
        except Wait:
            self.s['queue']=self.todo
        self.s['summary']=self.report
        if self.modes is not None:
            self.s['modes']=self.modes.dump()
        self.s['next']=clock(self.phase,self.first,self.plan.pending,self.auth,self.p)
        return self.actions,self.s

    def do_start(self,t):
        if not t.get('_declared'):
            if t['op']!='initiative' and self.actor not in self.auth:
                self.ask(t,self.actor,'authorize',[True])
            t['_declared']=True
        op=t['op']
        h=t.get('target')
        if t.get('when'):
            require(t['when'] in ('dg','occupied'),'unknown condition')
            if not self.group(h,other(self.actor)) or (t['when']=='dg' and not self.markers(h,'DG '+other(self.actor))):
                self.note('condition not met',task=op,hex=h)
                return
        fac=fire_branches.facility_kind(t)    # 10.0d: one announced target; rejects facility on other ops
        self.note('declare '+op,hex=h,participants=t.get('units',[]),side=self.actor,**({'facility':fac} if t.get('facility') else {}))
        return {'move':'move','supply_check':'supply','regular':'attack','overrun':'attack','naval':'naval',
                'barrage':'gun','initiative':'initiative','breakout':'breakout','release':'release',
                **air_missions.STAGE,**transport_ops.STAGE}.get(op,'sortie')

    def do_release(self,t):
        return modes.do_release(self,t)

    def do_naval(self,t):
        return fire_branches.naval(self,t)

    def do_antiship(self,t):
        return fire_branches.antiship(self,t)

    def do_initiative(self,t):
        # Both players roll 2d6, reroll ties. The high roller elects first or second (2.3).
        require(self.first is None and not self.plan.first,'first player already determined this turn')
        while True:
            totals=[sum(self.roll('initiative '+s,2)) for s in SIDE]
            if totals[0]!=totals[1]:
                break
            self.note('initiative tied, reroll',totals=totals)
        t['_winner']=SIDE[totals[1]>totals[0]]
        self.note('initiative',totals=dict(zip(SIDE,totals)),winner=t['_winner'])
        return 'first'

    def do_first(self,t):
        choice=self.ask(t,t['_winner'],'first_player',list(SIDE))
        self.first=self.plan.first=choice
        self.s['first']=choice
        self.note('first player',chosen_by=t['_winner'],first=choice)

    def change(self,k,field,value):
        old=self.unit(k)['state'][field]
        if old!=value:
            self.emit('set_state',id=self.unit(k)['id'],state=field,value=value,**{'from':old})

    def walk(self,keys,path):
        require(keys and path,'empty move')
        extra=internals.follow(self,keys,path)
        self.emit('move',ids=[self.unit(k)['id'] for k in keys]+extra,path=path)

    def mark(self,h,name,remove=False):
        matches=self.markers(h,name)
        if remove:
            for k in matches:
                self.emit('marker',operation='remove',id=k)
        elif not matches:
            self.emit('marker',operation='place',type=name,target=h)

    def kill(self,k):
        self.walk([k],[self.p['dead'][self.profiles[k]['side']]])

    def loss(self,keys,n,order,leader=None):
        require(set(order)>=set(keys),'missing loss priorities')
        available=list(keys)
        used=Counter()
        lost=[]
        while available and len(lost)<n:
            if leader and not lost:
                require(leader in available,'leader not a participant')
                k=leader
            else:
                k=min(available,key=lambda j:(used[j] if leader else 0,order.index(j)))
            used[k]+=1
            lost.append(k)
            if self.stats(k)['steps']==1:
                self.kill(k)
                available.remove(k)
            else:
                self.change(k,'losses',self.unit(k)['state']['losses']+1)
        if lost:
            self.note('steps lost',units=lost,remaining=available)
        return available

    def pay(self,units,method,n,reason,default_hq=None):

        # for reach and balance before the first spend, so a short source rejects the whole payment.
        # The refusal text (shortage and its rule consequence) is the same one check.py and quote.py give.
        parts=logistics.payment_parts(method,n,default_hq)
        for source,_,_ in parts:
            require(source in self.profiles,'unavailable supply for '+reason+': unknown source '+source)
        what=PAID_FOR.get(reason,reason)
        after=(lambda: internals.outlook(self,units,method=method)) if what=='进攻补给' else None
        checked,why=transport_ops.Stock().payable(self,units,parts,what,after)
        require(not why,'unavailable supply for {}: {}'.format(reason,why))
        for source,amount,checks in checked:
            self._spend(source,amount,reason,checks)

    def _spend(self,source,n,reason,checks):
        # Spend change first. A 6T balance, for example, occupies 4T and 2T pieces.
        tokens=self.stats(source)['token_ids']
        new=[]
        for uid in reversed(tokens):
            if not n:
                break
            take=min(n,self.b.unit(uid)['state']['T'])
            serial=self.plan.serial
            self.emit('spend',source=uid,amount_T=take,side=self.profiles[source]['side'],
                      purpose=reason,paths=checks)
            n-=take
            new.extend('@new'+str(i) for i in range(serial+1,self.plan.serial+1))
        require(n==0,'incomplete payment')
        self.s.setdefault('change_T',{})[source]=[i for i in tokens[1:]+new if i in self.b.units]
        if self.profiles[source]['id'] not in self.b.units:
            self.s.setdefault('depleted',[]).append(source)
            del self.profiles[source]

    def mobile(self,keys,t):
        require(keys and len(set(keys))==len(keys) and len({self.loc(k) for k in keys})==1,'need a single moving stack')
        require(len({self.s['starts'][k] for k in keys})==1,'cannot combine stacks in movement')
        last=self.s.get('moving',[])
        if last:
            self.s['spent'].extend(k for k in last if k not in keys)
            require(not (set(keys)&set(last)) or set(keys)<=set(last),'cannot add to a moving stack')
        self.s['moving']=keys[:]
        need=[]
        for k in keys:
            x=self.stats(k)
            require(x.get('mode_known') is not False,'unknown mode '+k+': '+str(x.get('mode_why')))
            require(x['side']==self.actor and x['mp_left']>0 and k not in self.p.get('stationary',[]),'not mobile '+k)
            if x['mobility']!='leg' and not x['state'].get('fueled') and k not in self.s['fuel']:
                need.append(k)
        if need:
            method=t['fuel']
            formation=method.get('formation')
            logistics.fuel_method(method)
            if method.get('fuel_hq'):
                self.fuel_by_hq(need,method)
            elif formation:
                members=self.p['formations'][formation]
                require(set(need)<=set(members),'not in formation')
                self.pay(members,method,4,'formation fuel')
                for j in members:
                    self.change(j,'fueled',True)
            else:
                self.pay(need,method,len(need),'single unit fuel')
            self.s['fuel'].extend(need)

    def fuel_by_hq(self,need,method):
        # 12.5c B: 1 SP fuels the HQ and every independent unit in its throw range until the friendly
        # Clean Up Phase. 12.5e: range counted as each unit begins to move; one throw location per phase.
        hq=method['fuel_hq']
        require(hq in self.profiles and self.profiles[hq]['kind']=='hq' and self.profiles[hq]['side']==self.actor,
                'not a friendly HQ '+str(hq))
        at=self.loc(hq)
        where=self.s.setdefault('hq_fuel_at',{})
        require(where.get(hq,at)==at,'a fueled HQ throws fuel from one location per phase (12.5e)')
        covered,refused=logistics.hq_fuel_cover(self,hq,need,self.p.get('formations'))
        require(not refused,'HQ fuel cannot cover '+'; '.join('{}: {}'.format(k,why) for k,why in refused))
        if not self.unit(hq)['state'].get('fueled'):
            require('source' in method or 'sources' in method,'HQ fuel needs a paying source (12.5c B)')
            self.pay([hq],method,logistics.limit('hq_fuel_T'),'HQ fuel',default_hq=hq)
            self.change(hq,'fueled',True)
        where[hq]=at
        self.note('HQ fuel',hq=hq,units=covered,hex=at)

    def use_mp(self,k,n):
        require(n<=self.stats(k)['mp_left'],'insufficient MP '+k)
        self.s['mp'][k]=self.s['mp'].get(k,0)+n

    def do_move(self,t):
        keys=t['units']
        if 'mode' in t:
            # 5.4: voluntary change only in the Movement Phase, as the unit begins to move, at no MP cost.
            require(t['mode'] in modes.VOLUNTARY and self.phase in (7,22),'voluntary mode change only in the Movement Phase')
            for k in keys:
                require(self.stats(k)['side']==self.actor and not self.s['mp'].get(k) and k not in self.s['spent'],
                        'mode changes as the unit begins to move '+k)
            modes.begin(self,keys,t)
            if t['target']==self.loc(keys[0]) and not t.get('path'):
                return modes.finish(self,keys,[t['target']])     # mode change in place
        origins=[self.loc(k) for k in keys]
        self.mobile(keys,t)
        require(not any(self.stats(k)['dg'] for k in keys),'DG stack movement needs marker allocation')
        path=t.get('path') or self.route(keys[0])[t['target']]['path']
        require(path and path[-1]==t['target'],'path endpoint')
        modes.check_path(self,keys,path)        # 5.8a
        for h in path:
            require(not self.markers(h,other(self.actor)+' Supply') and not self.markers(h,'Airbase'),
                    'destination with dump or base needs occupation check')
            for k in keys:
                x=self.stats(k)
                require(k not in self.s.get('truck_stop',[]) and not self.group(h,other(self.actor)),'blocked move')
                self.use_mp(k,self.cost(x['hex'],h,x['mobility'],side=self.actor))
                if x['mobility']=='truck' and self.zoc(h,self.actor):
                    self.s.setdefault('truck_stop',[]).append(k)
            self.walk(keys,[h])
        require(self.describe(path[-1])['stack_re']<=10,'overstack at stopping hex')
        self.note('movement',paid_mp=self.s['mp'].copy())
        modes.finish(self,keys,origins)

    def traced(self,keys,side):
        """Trace supply for a stack: one source, drawn directly or thrown by one HQ (12.6), incl. Extenders (12.7).
        : a found path needs no certificate; no path is out of supply only when certified, else unknown -> reject."""
        r=supply_trace.trace_status(self,keys,side)
        require(r['status'] is not None,'trace network not certified for side: unknown, '+'; '.join(r['reasons']))
        return r['status']

    def do_breakout(self,t):
        # 12.8e. Voluntary, per unit. 1-4 the unit goes to the Dead Pile, 5-6 it leaves the map and
        # returns as a Reinforcement after as many turns as a second die shows.
        side=self.actor
        keys=t['units']
        done=self.s.setdefault('breakout',[])
        box=self.p.get('breakout',{}).get(side)
        require(keys and len(set(keys))==len(keys) and not set(keys)&set(done),'repeated breakout unit')
        require(box,'sector has no breakout holding box for '+side)
        first=bool(t.get('first_turn'))
        combat=[k for k,v in self.profiles.items() if v['side']==side and v['kind'] in ('ground','hq','gun')
                and self.loc(k) in self.tiles]
        friends=None
        for k in keys:
            require(k in self.profiles,'unknown breakout unit '+k)
            if breakout_rules.is_transport(self.profiles,k):
                n=breakout_rules.attempt_of(t,k,self.unit(k)['state'].get('transport_points'))
                bad=breakout_rules.transport_problem(self,k,side,first,self.p,n,
                                                     callable(getattr(self.plan,'split_transport',None)))
                require(not bad,bad and '{} transport breakout: {}'.format(*bad))
                continue
            require(k not in (t.get('points') or {}),'points given for a non-transport breakout unit '+k)
            require(k in combat and self.profiles[k]['move'][2]>=1,'not a combat unit with a printed MA '+k)
            require(not self.traced([k],side),'unit is in trace supply '+k)
            if first:
                # The waiver applies on the first turn out of trace only. The board cannot show that
                # (a stack that ate off the map carries no marker either), so the sector must certify it.
                require(k in self.p.get('first_oos',[]),'first turn out of supply not certified '+k)
                continue
            if friends is None:
                friends=[j for j in combat if j not in keys and self.traced([j],side)]
            start=self.loc(k)
            sure=breakout_rules.area_certified(self.p,side)
            if not any(distance(start,self.loc(j))<=BREAKOUT_RANGE for j in friends):
                outside=None if sure else breakout_rules.unmapped_within(self,start,BREAKOUT_RANGE)
                require(not outside,'unknown: friendly supply within 15 hexes of {} reaches unmapped hex {}'.format(k,outside))
                require(False,'no friendly unit in trace supply within 15 hexes of '+k)
            mob=self.profiles[k]['move'][3]
            seen,todo={start},[start]
            while todo:
                h=todo.pop()
                for v in self.edges[h]:
                    if v in seen or self.group(v,other(side)) or (mob=='truck' and self.zoc(v,side)):
                        continue
                    if math.isfinite(self.cost(h,v,mob,side=side,allmp=1)):
                        seen.add(v)
                        todo.append(v)
            if not any(self.loc(j) in seen for j in friends):
                edge=None if sure else breakout_rules.open_border(self,seen)
                require(not edge,'unknown: breakout path of {} may leave the mapped sector at {}'.format(k,edge))
                require(False,'no open path to a friendly unit in trace supply '+k)
        origins={self.loc(k) for k in keys}
        require(set(t.get('points') or {})<=set(keys),'points given for a unit not breaking out')
        for k in keys:
            if breakout_rules.is_transport(self.profiles,k):
                breakout_rules.resolve_transport(self,k,t,first,box,side)
                done.append(k)
                continue
            die=self.roll('breakout '+k,1)[0]
            if die+int(first)>=5:
                turns=self.roll('breakout return '+k,1)[0]
                # Unique per success: the return roll's event key. breakout_rules.arrival_records turns it into a due item.
                ret=dict(unit=k,turns=turns,id='breakout:{}.{}'.format(self.prefix,len(self.actions)),side=side,
                         entity_ids=[self.profiles[k]['id']])
                self.walk([k],[box])
                self.s.setdefault('returns',[]).append(ret)
                self.note('breakout succeeded',unit=k,die=die,drm=int(first),returns_in_turns=turns)
            else:
                self.kill(k)
                self.note('breakout failed',unit=k,die=die,drm=int(first))
            done.append(k)
        for o in origins:
            if not self.group(o,side):
                for marker in ('DG '+side,'Out of Supply','Exploit'):
                    self.mark(o,marker,True)

    def do_supply(self,t):
        side=self.actor
        h=t['target']
        keys=self.group(h,side)
        require(keys and h not in self.s['supply_checked'],'invalid or repeated supply check')
        rec=internals.phase_recovery(self,t,side)
        trace=self.traced(keys,side)
        self.s['supply_checked'].append(h)
        if trace or t.get('eat'):
            if not trace:
                require(rec['status']!='unknown','cannot eat off map: '+str(rec.get('reason'))+' (12.10e A)')
                self.pay(keys,t['eat'],math.ceil(sum(self.stats(k)['re'] for k in keys)/2),'eat off map')
            self.mark(h,'Out of Supply',True)
            self.note('supplied',hex=h,trace=trace)
        else:
            self.mark(h,'Out of Supply')
            n=attrition(max(self.stats(k)['printed_ar'] for k in keys),sum(self.stats(k)['steps'] for k in keys),
                        self.roll('attrition',2))
            t.update(_n=n,_group=keys,_side=side)
            return 'fire_losses'

    def do_attack(self,t):
        a=t['units']
        side=self.actor
        h=t['target']
        d=self.group(h,other(side))
        over=t['op']=='overrun'
        empty=self.combat_gate(t,d)
        require((d or empty) and a and len(set(a))==len(a),'need attackers and defenders')
        for k in a:
            x=self.stats(k)
            require(x['side']==side and self.profiles[k].get('capable',True) and x['attack']>0,'ineligible attacker')
            if self.modes is not None:
                why=modes.combat_reasons(self,k,t['op'])
                require(not why,'; '.join(why))
            elif self.phase in (16,31):
                require(k in self.p.get('released',[]) or self.markers(x['hex'],'Exploit'),'not released')
            cost=self.cost(x['hex'],h,x['mobility'],natural=over,side=side)
            require(math.isfinite(cost) and (not over or (cost<=3 and not x['dg'] and x['mp_left']>=3)),
                    'illegal attack terrain, mode or MP')
        if over:
            require(self.describe(self.loc(a[0]))['stack_re']<=10,'overstack at overrun start')
            self.require_capture(h,side)    # overrun advance is compulsory (9.12g D): refuse before paying or rolling
            self.mobile(a,t)
            for k in a:
                self.use_mp(k,3)
        else:
            require(not set(a)&set(self.s['attacked']) and h not in self.s['targets'],'repeat regular combat')
            self.s['attacked'].extend(a)
            self.s['targets'].append(h)
        self.attack_supply(a,t['supply'],t['op'])
        self.note('attack committed',units=a,mp=self.s['mp'].copy())
        t.update(_d=d,_origins={k:self.loc(k) for k in a+d})
        if empty:   # 21.8b: no Combat Table roll, no exploit; the units paid for may advance
            t.update(_raw='',_attackers=list(a),_retreated=False,_cleared=True,_empty=True)
            return 'advance'
        return 'defend'

    def do_defend(self,t):
        side=other(self.actor)
        a,d,h=t['units'],t['_d'],t['target']
        method=self.ask(t,side,'defense_supply')
        leader=self.ask(t,side,'defense_lead',d) if len(d)>1 else d[0]
        lead=t.get('lead',a[0] if len(a)==1 else None)
        require(lead in a,'select attacking lead')
        origins=sorted(set(self.loc(k) for k in a))
        edges={o:self.edges[o][h] for o in origins}
        choices={o:self.ask(t,side,'terrain_'+o,['hex','edge']) if 'attack' in edges[o] else 'hex' for o in origins}
        tec=self.p['terrain'][self.tiles[h]]
        fort=self.fort(h)
        at=max([self.profiles[k].get('at',0) for k in d]+[2 if fort else 0])
        def factor(k):
            o=self.loc(k)
            cls=self.profiles[k].get('class',0)
            f=(edges[o] if choices[o]=='edge' else tec)['attack'][cls]
            return 1.5 if f==2 and at>=(2 if cls==1 else 1) else f
        att=sum(self.stats(k)['attack']*factor(k) for k in a)
        half=self.defense_supply(d,method)
        defense=sum(self.stats(k)['defense']*tec['defend'][self.profiles[k].get('class',0)]*(.5 if k in half else 1)
                    for k in d)
        t.update(_a_lead=lead,_d_lead=leader)
        line=tec['line']
        diff=self.stats(lead)['ar']-self.stats(leader)['ar']
        self.note('combat inputs',attack=att,defense=defense,terrain=choices,line=line,fort=fort,
                  attack_lead=lead,defense_lead=leader,ar_delta=diff)
        over=t['op']=='overrun'
        surprise=sum(self.roll('surprise',2))+diff-int(fort>0)
        direction=1 if surprise>=(9 if over else 10) else -1 if surprise<=(6 if over else 5) else 0
        shift=direction*self.roll('surprise shift',1)[0] if direction else 0
        self.note('surprise',modified=surprise,shift=shift)
        self.roll('combat',2)
        r=self.emit('lookup',roll=self.actions[-1]['event'],table='crt',attack=att,defense=defense,
                    terrain=line,drm=diff-fort,shift=shift)
        t['_raw']=r['result']
        self.note('CRT',result=r['result'],odds=r['column'],row=r['row'])
        return 'attacker'

    def do_attacker(self,t):
        return self.resolve_side(t,True)

    def do_defender(self,t):
        return self.resolve_side(t,False)

    def resolve_side(self,t,attacking):
        side=self.actor if attacking else other(self.actor)
        name='attack' if attacking else 'defense'
        keys=t['units'] if attacking else t['_d']
        leader=t['_a_lead' if attacking else '_d_lead']
        raw=t['_raw']
        m=re.search(('A' if attacking else 'D')+r'(?:L(\d+))?(?:o(\d+))?',raw)
        loss,opt=map(int,m.groups('0')) if m else (0,0)
        steps=sum(self.stats(k)['steps'] for k in keys)
        if not attacking and t['_waive'] and opt and steps>loss:
            if self.ask(t,side,'waive',[True,False]):
                opt=0
        path=[]
        groups=[]
        split={}
        if opt and steps>loss:
            choice=self.ask(t,side,name+'_option')
            if choice!='loss':
                groups=self.retreat_plan(t,keys,choice,opt)
                path=groups[0]['path']
                split=self.retreat_record(choice,groups)
        n=loss+opt-len(path)
        order=self.ask(t,side,name+'_loss_order') if len(keys)>1 and (n>=2 or path) else keys
        self.note('combat allocation',side=side,mandatory=loss,options=opt,losses=min(n,steps),retreat=path,**split)
        if not attacking and 'DG' in raw:
            self.mark(t['target'],'DG '+side)
        alive=self.loss(keys,n,order,leader)
        if path and alive:
            alive=self.retreat_groups(t,alive,groups,side,order)
        if not alive:
            for o in set(t['_origins'][k] for k in keys):
                if not self.group(o,side):
                    for marker in ('DG '+side,'Out of Supply','Exploit'):
                        self.mark(o,marker,True)
        if attacking:
            if path:
                self.s['spent'].extend(alive)
            t.update(_attackers=alive,_retreated=bool(path),_waive=bool(path) or steps<loss+opt)
            return 'defender'
        t['_cleared']=not self.group(t['target'],side)
        return 'advance'

    def retreat(self,t,alive,path,side,order,tag=()):
        start=self.loc(alive[0])
        tag=list(tag)
        require(distance(start,path[-1])==len(path),'retreat must cover full distance')
        for i,h in enumerate(path):
            old=self.loc(alive[0])
            require(h not in {v for k,v in t['_origins'].items() if self.profiles[k]['side']!=side}
                    and not self.group(h,other(side)),'retreat through enemy')
            require(all(math.isfinite(self.cost(old,h,self.stats(k)['mobility'])) for k in alive)
                    and all(math.isfinite(self.cost(old,h,self.tag_mobility(k))) for k in tag),'impassable retreat')
            dg=bool(self.markers(old,'DG '+side))
            z=self.zoc(h,side,False)
            want=self.carried_markers(old,side,dg or i>=1 or z)
            self.stack_markers(h,side,alive+tag,want,bool(z))
            self.walk(alive+tag,[h])
            for mark in ('DG '+side,'Out of Supply'):
                if not self.group(old,side):
                    self.mark(old,mark,True)
            self.place_markers(h,want)
            if z and dg:
                alive=self.loss(alive,1,order)
                if not alive:
                    if not self.group(h,side):
                        self.mark(h,'DG '+side,True)
                    break
        require(self.describe(path[-1])['stack_re']<=10,'overstack after retreat')
        return alive

    def do_advance(self,t):
        keys=t['_attackers']
        h=t['target']
        advance=[]
        if keys and not t['_retreated'] and t['_cleared']:
            advance=keys if t['op']=='overrun' else self.ask(t,self.actor,'advance')
            require(isinstance(advance,list) and set(advance)<=set(keys),'bad advance')
            if advance:
                found=self.require_capture(h,self.actor)    # 9.12g C, 9.14; refuses before any write
                self.walk(advance,[h])
                t['_displace']=self.capture(t,h,found)
                self.s['truck_stop']=[k for k in self.s.get('truck_stop',[]) if k not in advance]
                require(self.describe(h)['stack_re']<=10,'overstack on advance')
        e=re.search(r'e(\d)',t['_raw'])
        origins={t['_origins'][k] for k in t['units']}
        if e and not t['_retreated'] and t['op']=='regular' and self.phase in (13,28) and len(origins)<=2 and all(
                distance(x,y)<=1 for x in origins for y in origins):
            for k in keys:
                if not self.stats(k)['dg'] and self.stats(k)['ar']>=int(e[1]):
                    self.mark(self.loc(k),'Exploit')
        self.note('combat complete',hex=h,raw=t['_raw'],cleared=t['_cleared'],advance=advance,
                  exploit_ignored=bool(e and t['op']=='overrun'))
        return 'displace' if t.get('_displace') or t.get('_collapse') or t.get('_transport') else None

    def do_sortie(self,t):
        h,planes=t['target'],t['units']
        space=self.airspace(h)
        require(self.p['flight'] and 1<=len(planes)<=4 and len(set(planes))==len(planes),'illegal mission')
        homes={}
        for k in planes:
            x=self.stats(k)
            homes[k]=x['hex']
            require(x['side']==self.actor and x['active'] and (self.air_base(x['hex']) or {}).get('side')==self.actor
                    and distance(h,x['hex'])<=x['radius'] and k not in self.s['fired'],'aircraft ineligible '+k)
        require(sum(self.stats(k)['fire'] for k in planes)>=1,'no firepower')
        if t['op']=='hip_shoot':
            require(len(planes)==1 and self.profiles[planes[0]]['nation'] in self.p['hip'],'invalid Hip Shoot')
            self.spot(t)
        else:
            self.reserve(h)
        hip_fac=t['op']=='hip_shoot' and fire_branches.facility_kind(t)
        if t['op'] in ('hip_shoot','bombing') and not hip_fac:
            require(self.group(h,other(self.actor)),'empty air target')
            self.spot(t)
        elif t['op']=='port' or hip_fac=='port':
            require('port_hits' in space,'port status unknown')
        elif t['op']=='airbase' or hip_fac=='airbase':
            require('base_marker' in space,'base marker unknown')
        self.s['fired'].extend(planes)
        t.update(_planes=planes[:],_homes=homes)
        self.walk(planes,[h])
        return self.air_arrive(t)   # 14.2f C: air combat first if the mission hex holds active enemy aircraft

    def do_intercept(self,t):
        h=t['target']
        side=other(self.actor)
        fighters=[k for k in self.airspace(h)['patrol'] if self.stats(k)['active'] and
                  self.profiles[k]['side']==side and self.profiles[k].get('fighter') and distance(self.loc(k),h)<=10]
        t['_patrol']=bool(fighters)
        if fighters:
            k=self.ask(t,side,'intercept',['pass']+fighters)
            if k!='pass':
                t['_homes'][k]=self.loc(k)
                t['_fighter']=k
                self.walk([k],[h])
                return 'air_precombat'  # 14.3d A voluntary aborts, then airfight
        return 'flak'

    def home(self,t,k):
        h=t['_homes'][k]
        if self.loc(k)!=h:
            self.walk([k],[h])
        self.change(k,'active',False)

    def air_hit(self,k):
        if self.unit(k)['state']['reduced']:
            self.kill(k)
            return True
        self.change(k,'reduced',True)
        return False

    def do_airfight(self,t):
        f=t['_fighter']
        planes=t['_planes']
        n=t.get('_round',0)+1
        k=self.ask(t,self.actor,'pair_'+str(n),planes[:]) if len(planes)>1 else planes[0]
        t['_round']=n
        row=sum(self.roll('air combat',2))+self.stats(f)['air_ar']-self.stats(k)['air_ar']
        loss=self.roll('air loss',1)[0]>=5
        self.note('air combat',interceptor=f,opponent=k,modified=row,loss=loss)
        for j in ([f] if row<7 else [k] if row>7 else [f,k]):
            if not loss or not self.air_hit(j):
                self.home(t,j)
            if j==k:
                planes.remove(k)
        if row>7 and planes:
            return 'airfight'
        if row>7 and self.loc(f)!=t['_homes'][f]:
            self.walk([f],[t['_homes'][f]])  # A successful interceptor stays active, 14.5.
        return 'air_postcombat'     # 14.3d C voluntary aborts, then flak

    def do_flak(self,t):
        planes=t['_planes']
        if not planes:
            self.note('mission aborted')
            return
        h=t['target']
        if t['op'] in air_missions.PZ_ONLY_FLAK and not t['_patrol']:
            return t['_resolve']    # 14.4a: transport, drop and transfer face flak only inside an enemy Patrol Zone
        zone=self.airspace(h)
        drm=flak(dict(dict(target_level=zone['level']) if t['op']=='airbase' else {},
                      event=t['op'],patrol=t['_patrol'],fighter=any(self.profiles[k].get('fighter') for k in planes),
                      hq=any(self.profiles[k]['kind']=='hq' for k in self.group(h,other(self.actor))),
                      aa=zone['aa'],enemy_air_level=zone['level']),planes)
        hit=sum(self.roll('flak',2))+drm>=11
        self.note('flak',drm=drm,hit=hit)
        if hit:
            i=crt.MISSION_LOSS_TABLE[len(planes)][self.roll('mission loss',1)[0]-1] if len(planes)>1 else 0
            if isinstance(i,str):
                values=[self.stats(k)['fire'] for k in planes]
                v=(min if i=='W' else max)(values)
                t['_choices']=[k for k in planes if self.stats(k)['fire']==v]
            else:
                t['_choices']=[planes[i]]
            return 'airloss'
        return t.get('_resolve','shoot')

    def do_airloss(self,t):
        options=t['_choices']
        k=options[0] if len(options)==1 else self.ask(t,self.actor,'flak_loss',options)
        if self.air_hit(k):
            t['_planes'].remove(k)
        return t.get('_resolve','shoot')

    def spot(self,t):
        k=t.get('spotter')
        if k is None and t['op']!='hip_shoot':
            return False
        require(k and self.profiles[k]['side']==self.actor and self.profiles[k]['kind'] in ('ground','gun','hq')
                and distance(self.loc(k),t['target'])==1,'invalid observation')
        return True

    def reserve(self,h):
        require(h not in self.s.setdefault('barraged',[]),'already barraged')
        self.s['barraged'].append(h)

    def do_gun(self,t):
        h=t['target']
        keys=t['units']
        fac=t.get('facility') and fire_branches.facility_target(self,t)    # 10.0c airbase/port, no enemy unit needed
        require(keys and len(set(keys))==len(keys) and (fac or self.group(h,other(self.actor))),'invalid gun task')
        self.reserve(h)
        fire=0
        for k in keys:
            x=self.stats(k)
            g=self.profiles[k]
            require(g['kind']=='gun' and x['side']==self.actor and x['mode']=='combat'
                    and 1<=distance(x['hex'],h)<=g['range'] and k not in self.s['fired'],'gun ineligible')
            why=modes.combat_reasons(self,k,'barrage')
            require(not why,'; '.join(why))
            fire+=g['fire']*(.5 if x['dg'] else 1)
        self.s['fired'].extend(keys)
        self.pay(keys,t['supply'],fire_branches.facility_cost(fire,self.p) if fac else
                 (1,1,2,2,2,3,3,4,6,8,10)[crt.barrage_column_index(fire)],'artillery')
        t['_fire']=fire
        return 'shoot'

    def do_shoot(self,t):
        h=t['target']
        air='_planes' in t
        planes=t.get('_planes',[])
        strength=sum(self.stats(k)['fire'] for k in planes) if air else t['_fire']
        if strength<1:
            self.note('no fire after flak')
            return 'return'
        side=other(self.actor)
        fac=fire_branches.facility_kind(t)    # air facility missions, or artillery/naval with facility=
        if fac:
            col=sum(strength>=s for s in (2,3,5,11,21,41,81))
            die=self.roll('facility',1)[0]
            hits,tb,threshold=map(int,FACILITY[die-1][col])
            space=self.airspace(h) if air else self.p['airspace'][h]
            if fac=='trainbusting' and tb:
                self.mark(h,'Trainbusting - '+self.actor)
            if fac=='port':
                ids=self.markers(h,'Port Damage')
                require(len(ids)<=1,'ambiguous port damage')
                old=self.b.unit(ids[0])['state']['hits'] if ids else 0
                require(old==space['port_hits'],'stale port state')
                if hits and old<4:
                    uid=ids[0] if ids else self.emit('marker',operation='place',type='Port Damage w/Hits',target=h)['alias']
                    if min(4,old+hits)!=self.b.unit(uid)['state']['hits']:
                        self.emit('set_state',id=uid,state='hits',value=min(4,old+hits))
            if fac=='airbase':
                uid=space['base_marker']
                require(self.b.unit(uid)['hex']==h and self.b.unit(uid)['state']['level']==space['level'],'wrong base')
                if hits and space['level']>1:
                    self.emit('set_state',id=uid,state='level',value=max(1,space['level']-hits))
                for k in self.profiles:
                    if self.loc(k)==h and self.profiles[k]['kind']=='air' and self.profiles[k]['side']==side:
                        if threshold and self.roll('base loss '+k,1)[0]>=threshold:
                            self.air_hit(k)
            self.note('facility table',strength=strength,cell=FACILITY[die-1][col])
            return 'return'
        targets=self.group(h,side)
        spot=self.spot(t)
        groups=Counter()
        for k in targets:
            groups[self.profiles[k].get('division',k)]+=self.stats(k)['re']
        details=dict(target_re=sum(min(3,n) for n in groups.values()),hedgehog=self.fort(h),
                     terrain=self.p['terrain'][self.tiles[h]]['line'],spotter=spot)
        if air:
            details['short_range']=all(distance(t['_homes'][k],h)<=10 and not self.profiles[k].get('strategic') for k in planes)
        shift,fortified=modifiers(details,air,False)
        self.roll('barrage',2)
        value=self.emit('lookup',roll=self.actions[-1]['event'],table='barrage',strength=strength,shift=shift)['result']
        if value=='[1/2]' and (air or fortified or not spot):
            value='DG'
        value=fire_branches.ship_to_shore(self,t,value)    # 18.3b, naval only
        if value in ('1/2','[1/2]'):
            value='1' if self.roll('half loss',1)[0]>=4 else 'DG'
        self.note('fire result',strength=strength,shift=shift,modifiers=details,result=value)
        if value!='-':
            self.mark(h,'DG '+side)
        if value.isdigit():
            t.update(_n=int(value),_group=targets,_side=side)
            return 'fire_losses'
        return 'return'

    def do_fire_losses(self,t):
        n,keys,side=t['_n'],t['_group'],t['_side']
        if n:
            order=self.ask(t,side,'loss_order') if len(keys)>1 else keys
            if not self.loss(keys,n,order):
                self.mark(t['target'],'DG '+side,True)
                self.mark(t['target'],'Out of Supply',True)
        return 'return'

    def do_return(self,t):
        for k in t.get('_planes',[]):
            self.home(t,k)
