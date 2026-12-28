"""Read only an authorized, unmasked setup and derive the compact bridge fixture."""
from pathlib import Path
from hashlib import sha256
import argparse, json, sys

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('setup',type=Path)
    parser.add_argument('calculator',type=Path,nargs='?',
                        default=Path(__file__).resolve().parent/'analysis_tools/ocs_crt_calculator.py')
    parser.add_argument('output',type=Path)
    parser.add_argument('--skill',type=Path,default=Path.home()/'.codex/skills/ocs-vassal-turn')
    a=parser.parse_args()
    from harness_imports import turn_script
    segment,tactics=[turn_script(x,a.skill/'scripts') for x in ('segment','tactics')]
    records=segment.read(a.setup)[1]
    if any(x.startswith('LOG\t') for x in records):
        raise ValueError('expected setup, not log')
    units={row['id']:row for row in segment.inventory(segment.index(records))}
    wanted={
        'B19.26':[10738], 'B19.25':[10603], 'B20.25':[8004,8017,8018],
        'B21.26':[9892,9893,9882], 'B12.23':[12426,12427,12428,12429,12430,7286,7288,7287],
        'B17.30':[6490,6502,6503,6504,6487,6486], 'B18.26':[8830,8833],
        'B17.31':[7346,7347,7361,7362],'B14.18':[12411,12413,12414],
        'B19.12':[10004,10005,10017,10018,10019,10002], 'B20.12':[7081,7080,7083,7082,7065],
        'B21.13':[10381], 'B16.10':[9272,9274], 'Axis Set Up':[12441]}
    roster={}
    for loc,ids in wanted.items():
        for i in ids:
            p=units['17056471'+str(i).zfill(5)]
            m,x,y=p['location']
            c=round((int(x)-104)/91.8256)-21
            r=round(69.5+.5*(c%2)-(int(y)-73)/105.1)
            grid=f'B{c:02}.{r:02}' if m=='Main Map' else m
            if grid!=loc: raise ValueError((i,grid,loc))
            roster[str(i)]=dict(uid=p['id'],name=p['name'],start=grid,stack=p['stack'],tail=p['tail'])
    # The ground exchange stops before allocation of actual losses.
    ground={}
    for key,defense,ar in [('fresh',24,2),('dg',12,1),('reduced',9,1)]:
        d={'mode':'overrun','att':10,'def':defense,'terrain':'close','ar_a':4,'ar_d':ar,
           'surprise_def_bonus':1,'combat_def_bonus':1}
        ground[key]=dict(inputs=d,**tactics.crt(str(a.calculator),d))
    # Hip Shoot only. Use the same verified calculator and preserve every column result.
    from importlib.util import spec_from_file_location,module_from_spec
    spec=spec_from_file_location('local_crt',str(a.calculator))
    crt=module_from_spec(spec)
    spec.loader.exec_module(crt)
    air={}
    for strength in [12,6]:
        outcomes,_,column=crt.barrage_probabilities(strength,0,True)
        air[str(strength)]=dict(ways=dict(outcomes),column=column)
    def digest(file):return sha256(file.read_bytes()).hexdigest()
    output=dict(source=a.setup.name,setup_sha=digest(a.setup),calculator_sha=digest(a.calculator),
                skill_sha=digest(a.skill/'SKILL.md'),roster=roster,ground=ground,air=air)
    with a.output.open('x',encoding='utf8')as f:json.dump(output,f,indent=2,ensure_ascii=False)
    print(len(roster),'selected pieces |',output['setup_sha'])
if __name__=='__main__':main()

