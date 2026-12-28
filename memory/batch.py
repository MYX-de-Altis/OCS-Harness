"""Read-only importer for already published local VASSAL turn batches."""
from pathlib import Path
import sys
from rules import HERE, check, read, sha
import store

VASSAL=HERE.parent/'vassal'


def start(s,path,module,first=None,pack=None):
    """绑定起始盘面。pack 是数据包目录；省略时按模组自述的名称和版本在工程自带的数据包里找。"""
    check(not s['snapshot'] and not s['simulation_only'],'只能绑定新局')
    digest=sha(path)
    pack=str(Path(pack).resolve()) if pack else find_pack(module)
    phase,assets=board(path,s['viewer'],pack)
    check(digest==sha(path),'盘面已变化')
    for asset in assets:
        asset['snapshot']=digest
    s.update(snapshot=digest,visible=assets,
             checkpoint=dict(phase=phase or 0,first=first,vsav=digest,module=sha(module),events={},pending=None),
             origin=dict(vsav=str(Path(path).resolve()),module=str(Path(module).resolve()),pack=pack))


def find_pack(module):
    """工程自带的数据包里，为这个模组这一版本准备的那一个。"""
    import zipfile
    import xml.etree.ElementTree as ET
    try:
        with zipfile.ZipFile(str(module)) as z:
            meta=ET.fromstring(z.read('moduledata'))
    except (OSError,KeyError,zipfile.BadZipFile,ET.ParseError):
        return None
    name,version=meta.findtext('name'),meta.findtext('version')
    hits=[]
    for f in sorted((HERE.parent/'perception'/'packs').glob('*/pack.json')):
        m=read(f).get('module') or {}
        if m.get('name')==name and str(m.get('version'))==version:
            hits.append(str(f.parent))
    return hits[0] if len(hits)==1 else None


def board(path,side,pack=None):
    """读盘面上属于 side 的算子。怎么认阵营、怎么读阶段都取自数据包清单，不写死在这里。

    清单的 adapter 指明专用读法；没有 adapter 时用通用读法：按清单里的 owners 表（算子名 -> 阵营、类别）
    或 sides 的名称规则判定归属。阶段按清单的 clock（存档里回合钟那一行）读，清单没有 clock、
    或存档里找不到那一行时记为 None（模组没有回合钟时就是这样）；格号按数据包的格网表算，没有格网表时记为 None。
    """
    # 没给数据包时按存档里记的模组名和版本找工程自带的那一个（存档和模组文件都带 moduledata）
    pack=pack or find_pack(path)
    check(pack and (Path(pack)/'pack.json').is_file(),
          '读盘面需要数据包目录（内有 pack.json）：由启动阶段确定，或用 --pack 指定')
    manifest=read(Path(pack)/'pack.json')
    reader=ADAPTERS.get(manifest.get('adapter'),generic_board)
    return reader(path,side,manifest,Path(pack))


def owner_rule(manifest,side):
    rule=(manifest.get('sides') or {}).get(side) or {}
    return rule.get('owners') or [side], rule.get('supply'), rule.get('name')


def gbii_board(path,side,manifest,folder):
    from board import Board
    from native import segment
    if folder and (manifest.get('grid') or {}).get('adapter'):
        try:        # 格号按这份数据包的格网表算
            from perception import base as _base
            import board as _board
            _board.use_pack(_base.Pack(folder))
        except Exception:
            pass
    b=Board(segment.read(path)[1])
    owners,supply,_=owner_rule(manifest,side)
    limit=(manifest.get('grid') or {}).get('calibrated')
    assets=[]
    for uid,u in b.units.items():
        if not any(('sides:'+o+':') in b.g[uid] for o in owners) and u['name']!=supply:
            continue
        _,x,y=u['position']
        inside=limit and limit['x'][0]<=x<limit['x'][1] and limit['y'][0]<=y<limit['y'][1]
        kind='supply' if u['name']==supply else 'counter'
        assets.append(dict(asset_id=uid,name=u['name'],side=side,kind=kind,loc=u['hex'] if inside else None,
                           position=list(u['position']),actual_T=u['state'].get('T'),observed_state=u['state']))
    return b.phase,assets


def generic_board(path,side,manifest,folder):
    import re
    if str(HERE.parent) not in sys.path:
        sys.path.append(str(HERE.parent))
    from startup import scan
    owners={}
    table=(manifest.get('files') or {}).get('owners')
    if table:
        owners={k.casefold():v for k,v in read(folder/table)['names'].items()}
    _,supply,pattern=owner_rule(manifest,side)
    check(owners or pattern,'数据包里没有判定算子归属的资料：需要 owners 表，或清单 sides 里的名称规则')
    locate=grid_of(path,folder)
    assets=[]
    for p in scan.save_pieces(path):
        known=owners.get(p['name'].casefold())
        if known:
            if known.get('side')!=side:
                continue
            kind='supply' if known.get('kind')=='supply' else 'counter'
        elif pattern and re.search(pattern,p['name']):
            kind='supply' if p['name']==supply else 'counter'
        else:
            continue
        where=locate(p['map'],p['x'],p['y']) if locate and p['map'] and p['x'] is not None else None
        assets.append(dict(asset_id=p['id'],name=p['name'],side=side,kind=kind,loc=where,
                           position=[p['map'],p['x'],p['y']],actual_T=None,observed_state={}))
    return phase_of(path,manifest),assets


def phase_of(path,manifest):
    """存档里的当前阶段号：按清单 clock 的 row_prefix 找回合钟那一行，取其后的序号。
    清单没有 clock、存档里没有或不止一行、序号超出 clock.nodes 时返回 None。"""
    import re
    clock=manifest.get('clock') or {}
    prefix=clock.get('row_prefix')
    if not prefix:
        return None
    if str(HERE.parent) not in sys.path:
        sys.path.append(str(HERE.parent))
    try:
        from startup import scan
        rows=[r for r in scan.segment().read(str(path))[1] if r.startswith(prefix)]
    except Exception:
        return None
    m=re.match(r'\d+',rows[0][len(prefix):]) if len(rows)==1 else None
    if not m or (clock.get('nodes') and int(m.group())>=clock['nodes']):
        return None
    return int(m.group())


def grid_of(path,folder):
    """数据包的格号换算：(地图, x, y) -> 格号。格网表出自模组自带的格网定义（数据包的 grid.json），
    图板位置随这份存档的布局走。数据包没有格网表或读不了时返回 None，格号一律记为未知。"""
    if str(HERE.parent) not in sys.path:
        sys.path.append(str(HERE.parent))
    try:
        from perception import base,reader
        from startup import scan
        return reader.grid(base.Pack(folder),scan.segment().read(str(path))[1])
    except Exception:
        return None


ADAPTERS={'vassal_gbii':gbii_board}


def inspect_batch(root):
    root=Path(root).resolve()
    check(not (root.parent/(root.name+'.journal')/'active').exists(),'批次执行中或存在未解决的恢复锁')
    cp=read(root/'checkpoint.json')
    manifest=read(root/'request.json')
    req=manifest['request']
    v=cp['verification']
    check(manifest['module']==cp['module'] and v['status']=='MATCH' and v['states']>0,'批次未通过回放')
    check(len(req['actions'])==v['steps']==len(v['sop']) and cp['phase']==v['sop'][-1],'阶段或步数不符')
    check(sha(root/'turn.vsav')==cp['vsav'] and sha(root/'turn.vlog')==cp['vlog'],'存档或日志指纹不符')
    seen=set()
    for a in req['actions']:
        key=a['event']
        check(key not in seen and cp['events'][key]['action']==a['action'],'事件不一致')
        seen.add(key)
        if a['action']=='spend':
            pre,post=cp['events'][key]['debit']
            check(pre-post==a['amount_T'],'扣费额不符')
        if a['action']=='roll' and 'dice' in a:
            check(a['dice']==cp['events'][key]['dice'],'骰序不符')
    if cp['pending']:
        last=req['actions'][-1]
        check(last['action']=='checkpoint' and last['pending']==cp['pending'],'待决不一致')
    return cp,req,dict(root=str(root),module=cp['module'],start=req['sha256'],vsav=cp['vsav'],
                       vlog=cp['vlog'],request=sha(root/'request.json'),checkpoint=sha(root/'checkpoint.json'))


def known_first(old,cp):
    """执行器没写先手（null）而记忆库已知时，返回应保留的先手，否则返回 None。

    执行器只从前一份 checkpoint 取先手；中途入局的起点存档没有 checkpoint，它就一直写 null，直到某次 phase 动作带上 first。
    先手每回合重定：节点在这一批里往回走过（33→0，或带 sync_reason 的回跳）就算进了新回合，旧值不带过去，照旧报待核。"""
    if cp.get('first') is not None or old.get('first') is None:
        return None
    nodes=[old['phase']]+cp['verification']['sop']
    return None if any(b<a for a,b in zip(nodes,nodes[1:])) else old['first']


def sync(path,root,expected,source=None,module=None):
    root=Path(root)
    cp,req,receipt=inspect_batch(root)
    if source:
        check(sha(source)==receipt['start'],'起点存档不符')
    if module:
        check(sha(module)==cp['module'],'模组指纹不符')
    last=store.get(path)
    if any(r['request']==receipt['request'] for r in last['batches']):
        check(any(r['request']==receipt['request'] and r['checkpoint']==receipt['checkpoint']
                  for r in last['batches']), '同一请求出现不同结果')
        return last
    pack=(last.get('origin') or {}).get('pack') or find_pack(module or (last.get('origin') or {}).get('module') or '')
    phase,assets=board(root/'turn.vsav',last['viewer'],pack)
    check(phase in (None,cp['phase']) and sha(root/'turn.vsav')==cp['vsav'],'盘面变动或阶段不符')
    for x in assets:
        x['snapshot']=cp['vsav']
    def mutate(s):
        old=s['checkpoint']
        check(not s['simulation_only'],'试算库不能接收正式批次')
        check(not s['snapshot'] or s['snapshot']==receipt['start'],'不能跳过中间盘面')
        check(not old or old['module']==cp['module'],'模组版本变动')
        if not old:
            check(source and module,'首次同步需同时提供本地起始 VSAV 和 VMOD')
        if old.get('pending'):
            a=req['actions'][0]
            check(a['action']=='resume' and a['pending']==old['pending'] and a['decision'],'未正确恢复待决事项')
        check(all(cp['events'].get(k)==x for k,x in old.get('events',{}).items()),'已有事件被修改或遗漏')
        for a in req['actions']:
            check(a['event'] not in s['actions'],'重复事件 '+a['event'])
            s['actions'][a['event']]=a
            if a.get('action')=='phase' and a.get('next')==0:
                s.pop('weather_turn',None)
            if a.get('action') in ('roll','note') and a.get('purpose')=='weather' and a.get('source')=='vassal':
                outcome=cp['events'][a['event']]
                w=outcome['weather']
                key=str(w['turn'])
                check(w['event_id']==a['event']=='Weather.T'+key and w['dice']==outcome['dice']
                      and w['table_sha']==a['weather_sha'] and key not in s.get('turn_weather',{}),'天气记录不一致')
                s.setdefault('turn_weather',{})[key]=w
                s['weather_turn']=key
        s['batches'].append(receipt)
        first=known_first(old,cp)
        s.update(checkpoint=dict(cp,first=first) if first else cp,snapshot=cp['vsav'],visible=assets,decisions={})
        log=dict(type='batch',receipt=receipt,events=[a['event'] for a in req['actions']])
        return dict(log,kept=dict(first=first)) if first else log
    return store.update(path,expected,mutate)


def relink(path,expected,kept):
    """最后一批的存档被用户存盘覆盖、而盘面仍以原批次为准时，把这一批改指完好的副本。kept 同 rebase。没有要改的就不写。"""
    def moved(s):
        b=s['batches'][-1] if s['batches'] else None
        return b and str(kept(b['root'],b['vsav']))!=b['root'] and str(kept(b['root'],b['vsav']))
    if not moved(store.get(path)):
        return store.get(path)
    def mutate(s):
        root=moved(s)
        old,s['batches'][-1]['root']=s['batches'][-1]['root'],root
        return dict(type='relink',was=old,root=root)
    return store.update(path,expected,mutate)


def rebase(path,save,expected,start,phase,first,pending,segment,kept=None):
    """盘面在写入入口之外被改动、已登记为执行账的手工段后，把记忆库移到新盘面。没有批次可核，不写进 batches，不记事件。

    save 是手工段的留底存档，start 是改动前的盘面，segment 为 {n, by, verified, diff}，只作记录。已有事件、行动和批次记录都保留。
    原有的盘面取值全部重读；上一回合的先手、天气由调用方给出现值（first、phase），不沿用。
    kept(目录, 终点) 给出批次目录的完好副本：用户存盘覆盖了最后一批的存档时，改指留底，免得一直报“批次文件已变化”。
    已经在这份盘面上时不写。"""
    digest=sha(save)
    last=store.get(path)
    if last['snapshot']==digest:
        return last
    check(last['snapshot']==start,'记忆库不在改动前的盘面上，先补同步')
    pack=(last.get('origin') or {}).get('pack') or find_pack((last.get('origin') or {}).get('module') or '')
    found,assets=board(save,last['viewer'],pack)
    check(found in (None,phase) and sha(save)==digest,'盘面变动或阶段不符')
    for x in assets:
        x['snapshot']=digest
    def mutate(s):
        old=s['checkpoint']
        check(not s['simulation_only'],'试算库不能接收正式盘面')
        cp={k:v for k,v in old.items() if k not in ('verification','vlog')}
        if phase<old.get('phase',0) or segment.get('new_turn'):
            s.pop('weather_turn',None)
        cp.update(vsav=digest,phase=phase,first=first,pending=pending,manual=dict(n=segment['n'],start=start,verified=segment['verified']))
        if s['batches'] and kept:
            b=s['batches'][-1]
            b['root']=str(kept(b['root'],b['vsav']))
        elif not s['batches'] and s.get('origin'):
            s['origin']=dict(s['origin'],vsav=str(Path(save).resolve()))
        s.update(checkpoint=cp,snapshot=digest,visible=assets,decisions={})
        s['manual']=s.get('manual',[])+[dict(segment,start=start,vsav=digest)]
        return dict(type='manual',segment=segment,start=start,vsav=digest)
    return store.update(path,expected,mutate)
