"""内置目录协议。保留模块原 schema，从 L0 定义生成逐动作约束。"""
import json
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFS = json.loads((ROOT/'vassal/l0.schema.json').read_text('utf8'))['definitions']
TEXT = dict(type='string', minLength=1)
SHA = dict(type='string',pattern='^[a-f0-9]{64}$')
NUMBER = dict(type='integer',minimum=0)
OBJ = dict(type='object')
BOOL = dict(type='boolean')


def obj(keys='', **props):
    row = dict(type='object',properties=props)
    if keys:
        row['required'] = keys.split()
    return row


def array(items, minimum=0):
    return dict(type='array',items=items,minItems=minimum)


def either(*options):
    return dict(anyOf=list(options))


def many(row):
    return either(row,array(row,1))


def inline(node):
    if isinstance(node,list):
        return [inline(v) for v in node]
    if not isinstance(node,dict):
        return node
    if '$ref' in node:
        return inline(DEFS[node['$ref'].split('/')[-1]])
    return {k:inline(v) for k,v in node.items()}


def variants(group, common, field):
    forms=[]
    for op,spec in DEFS[group].items():
        fields=dict(DEFS[common]['properties'],**spec.get('properties',{}))
        fields[field]=dict(const=op)
        required=DEFS[common]['required']+spec.get('required',[])
        forms.append(dict(type='object',additionalProperties=False,required=required,properties=inline(fields)))
    return dict(oneOf=forms)


def action_schemas(name, schema):
    props=schema['properties']
    if name=='turn.apply':
        req=obj('sha256 actions',sha256=SHA,actions=array(variants('actions','common','action'),1))
        props['request']=either(TEXT,req)
    if name=='turn.resolve':
        order=inline(DEFS['order'])
        order['properties'].update(id=TEXT,sha256=SHA,tasks=array(variants('tasks','task_common','op'),1),
                                   test=BOOL,setup_phase=NUMBER,rolls=dict(type=['object','array']))
        order['required']+=['id','sha256']
        order['oneOf']=[dict(required=[k]) for k in ('tasks','answer')]
        props['input']=order
    if name=='turn.field':
        forms=[]
        for op,fields in [('next',[]),('route',['unit']),('unit',['unit']),('hex',['hex']),
                          ('supply',['unit','source']),('compare',['returned'])]:
            forms.append(obj(' '.join(['op']+fields),op=dict(const=op),unit=TEXT,source=TEXT,hex=TEXT,
                             target=TEXT,hq=TEXT,trace=BOOL,returned=TEXT,authority=array(TEXT)))
        props['input']=many(dict(oneOf=forms))
    if name=='loop.report':
        props['result']=either(TEXT,obj('id',id=TEXT,status=TEXT,events=array(TEXT),start=TEXT,
                                snapshot=TEXT,batch_sha=TEXT,source=TEXT))
    if name in ('analysis.evaluate','turn.probability','analysis.calculate','turn.calc'):
        for sub in props['input'].get('anyOf',[]):
            sub=sub.get('items',sub)
            fields=sub.setdefault('properties',{})
            for k in ('aircraft','damaged'):
                fields[k]=array(dict(type='number',minimum=0))
            for k in ('att','def','ar_a','ar_d','strength'):
                fields[k]=dict(type='number')


STATE=obj('game side seq clock',game=TEXT,side=TEXT,seq=NUMBER,clock=obj('turn sop',turn=NUMBER,sop=NUMBER))
RUNTIME=obj('scheduler runtime',scheduler=STATE,runtime=OBJ)
RUN=obj('state',state=TEXT)
HEAD=obj('scope viewer seq snapshot records simulation_only',viewer=TEXT,seq=NUMBER,records=NUMBER,simulation_only=BOOL)
VERIFY=obj('status states steps sop',status=dict(const='MATCH'),states=dict(type='integer',minimum=1),
           steps=NUMBER,sop=array({}))
RECEIPT=obj('status start snapshot events batch_sha source',status=dict(enum=['confirmed','unclear']),
            start=SHA,snapshot=SHA,events=dict(array(TEXT,1),uniqueItems=True),
            batch_sha=dict(type='string',pattern='^[a-f0-9]{16}$'),source=TEXT,
            pending=dict(type=['object','null']),native_sop=NUMBER,first=TEXT,why=TEXT)
RECEIPT['additionalProperties']=False
CALC=many(either(obj('ways denominator probability',ways=OBJ,denominator=NUMBER,probability=OBJ),
                 obj('event status',event=TEXT,status=TEXT)))
RESULTS={
    'loop.init':STATE,'loop.report':STATE,'loop.link':STATE,'loop.start':RUNTIME,
    'loop.status':either(STATE,RUNTIME),'loop.submit':RUN,'loop.resume':either(RUN,RUNTIME),
    'loop.pause':obj('paused',paused=OBJ),'loop.receipt':RECEIPT,
    'loop.cache':obj('offered reuse revise reject',offered=NUMBER,reuse=NUMBER,revise=NUMBER,reject=NUMBER),
    'loop.journal':array(obj('seq kind body',seq=NUMBER,kind=TEXT,body=OBJ)),
    'loop.ledger':either(array(obj('key ident status',key=TEXT,ident=OBJ,status=TEXT)),obj('attempts',attempts=array(OBJ))),
    'loop.record':obj('key attempt duplicate',key=TEXT,attempt=NUMBER,duplicate=BOOL),
    'loop.inherit':obj('inherited root',inherited=TEXT,root=TEXT),
    'loop.l3':obj('accepted',accepted=BOOL),'loop.board':obj('memory next',next=OBJ),
    'loop.executed':obj('receipt memory_seq',receipt=dict(enum=['confirmed','unclear'])),
    'memory.init':HEAD,'memory.fork':HEAD,'memory.sync':HEAD,'memory.patch':HEAD,'memory.head':HEAD,
    'memory.build':dict(type='object',minProperties=1,additionalProperties=obj('file sha256 pages',file=TEXT,sha256=SHA,pages=NUMBER)),
    'memory.history':array(OBJ),'memory.list':array(obj('id title kind level rev',id=TEXT,title=TEXT,kind=TEXT,rev=NUMBER)),
    'memory.export':obj('private_export seq',private_export=TEXT,seq=NUMBER),
    'memory.handoff':obj('viewer time pending',viewer=TEXT,time=OBJ,pending=OBJ),
    'memory.check':obj('read_point_current requires_legality_check',read_point_current=BOOL,requires_legality_check=BOOL),
    'memory.context':obj('result missing',result=TEXT,missing=array(TEXT)),
    'memory.rules':obj('topics cards gaps',topics=array(TEXT),cards=array(OBJ),gaps=array(TEXT)),
    'bridge.offline':dict(type='object',additionalProperties=obj('cost event p exact',event=TEXT,p=dict(type='number'))),
    'play.session':dict(type='object',minProperties=1),'play.practice':dict(type='object',minProperties=1),
    'directions.board':obj('directions',directions=array(obj('id',id=TEXT))),
    'analysis.calculate':CALC,'analysis.evaluate':CALC,'turn.calc':CALC,'turn.probability':CALC,
    'turn.menu':array(array(dict(type='string'))),
    'turn.apply':obj('verification vsav vlog events',verification=VERIFY,vsav=SHA,vlog=SHA,
                     events=dict(type='object',minProperties=1,additionalProperties=obj('action',action=TEXT))),
    'turn.resolve':obj('status verification pending summary output',verification=VERIFY,
                       status=dict(enum=['MATCH','WAIT']),output=TEXT,pending=dict(type=['object','null'])),
    'turn.verify':VERIFY,'play.execute_commit':obj('verified vsav vlog',verified=VERIFY,vsav=TEXT,vlog=TEXT)
}


def complete(spec):
    name=spec['name']
    output=spec['output']
    if name in RESULTS:
        output['schema']=RESULTS[name]
    elif output['format'] in ('text','html'):
        output['schema']=obj('text',text=dict(type='string'))
    else:
        schema=output.get('schema',{})
        props=schema.setdefault('properties',{})
        typed=dict(id=TEXT,kind=TEXT,allow=BOOL,instruction=OBJ,state=TEXT,matches=array(OBJ),
                   seq=NUMBER,viewer=TEXT,record=OBJ,sha256=SHA,phase=NUMBER,counters=array(OBJ),
                   ready=BOOL,results=array(OBJ),approval_token=TEXT,mode=TEXT)
        if name=='turn.inspect':
            typed.update(matches=NUMBER)
        for k in schema.get('required',[]):
            if k in typed:
                props.setdefault(k,typed[k])
    action_schemas(name,spec['input']['schema'])


def receipt_check(folder, result=None):
    """核对原始批次文件。独立核验器不使用调用方提供的成功标志。"""
    folder=Path(folder).resolve()
    cp=json.loads((folder/'checkpoint.json').read_text('utf-8-sig'))
    manifest=json.loads((folder/'request.json').read_text('utf-8-sig'))
    req=manifest['request']
    actions=req['actions']
    events=[a['event'] for a in actions]
    v=cp['verification']
    fp=hashlib.sha256(json.dumps(actions,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode('utf8')).hexdigest()[:16]
    if (not events or len(set(events))!=len(events) or not cp.get('module') or manifest['module']!=cp['module']
            or v['status']!='MATCH' or v['states']<=0 or v['steps']!=len(actions) or len(v['sop'])!=len(actions)
            or any(cp['events'][a['event']]['action']!=a['action'] for a in actions)
            or any(hashlib.sha256((folder/('turn.'+ext)).read_bytes()).hexdigest()!=cp[ext] for ext in ('vsav','vlog'))):
        raise ValueError('回放或事件与批次文件不符')
    expected=dict(status='confirmed',start=req['sha256'],snapshot=cp['vsav'],batch_sha=fp,events=events,
                  source=str(folder),pending=cp.get('pending'),native_sop=cp.get('phase'),first=cp.get('first'))
    if result is not None and any(result.get(k)!=v for k,v in expected.items()):
        raise ValueError('回执与原始批次不符')
    return cp


def check_files(name,args,result):
    if name=='loop.receipt':
        if result['status']=='confirmed':
            receipt_check(args['batch'],result)
        return
    if name not in ('turn.apply','turn.resolve','play.execute_commit'):
        return
    folder=Path(args['output']) if 'output' in args else Path(result['vsav']).parent
    cp=receipt_check(folder)
    if result.get('verification',result.get('verified'))!=cp['verification']:
        raise ValueError('回放核验记录不符')
    if name=='turn.apply':
        if any(result.get(k)!=cp.get(k) for k in ('vsav','vlog','events','pending','module','phase')):
            raise ValueError('动作结果与检查点不符')
    elif name=='turn.resolve':
        if (Path(result['output']).resolve()!=folder.resolve() or result['pending']!=cp.get('pending')
                or result['status']!=('WAIT' if cp.get('pending') else 'MATCH')
                or result['summary']!=cp['field']['summary']):
            raise ValueError('结算结果与检查点不符')
    elif any(Path(result[e]).resolve()!=(folder/('turn.'+e)).resolve() for e in ('vsav','vlog')):
        raise ValueError('回放路径不符')
