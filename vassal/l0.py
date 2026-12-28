"""L0 行动参数：结构校验、批次指纹、执行信封。不读存档，不依赖执行脚本。Python 3.6+，需 jsonschema。

批次有两种形态：
  原生动作列表  [{"event":..,"action":..}, ...]          交 turn.py apply
  参数单        {"tasks":[..],"authority":[..],"decisions":{..}}   交 turn.py resolve
批次指纹与调度器一致：规范化 JSON 的 SHA-256 前 16 位。
"""
import hashlib
import json
import sys
from pathlib import Path

if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parents[1]))
import harness_imports  # noqa: E402,F401  裸名按固定归属表查找

HERE = Path(__file__).resolve().parent
SCHEMA = json.loads((HERE / 'l0.schema.json').read_text('utf-8'))
DEFS = SCHEMA['definitions']
ENVELOPE_ONLY = tuple(DEFS['envelope_only']['enum'])


def canon(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def digest(x):
    """与 loop/ledger.py 的 digest 同一算法。"""
    return hashlib.sha256(canon(x).encode('utf8')).hexdigest()[:16]


def kind(batch):
    if isinstance(batch, list):
        return 'native'
    if isinstance(batch, dict) and ('tasks' in batch or 'answer' in batch):
        return 'order'
    return None


def _validator(common, spec):
    from jsonschema import Draft7Validator
    props = dict(DEFS[common]['properties'])
    props.update(spec.get('properties', {}))
    doc = {'definitions': DEFS, 'type': 'object', 'additionalProperties': False,
           'required': DEFS[common]['required'] + spec.get('required', []), 'properties': props}
    if 'patternProperties' in DEFS[common]:
        doc['patternProperties'] = DEFS[common]['patternProperties']
    return Draft7Validator(doc)


def _errors(validator, obj, where):
    out = []
    for e in sorted(validator.iter_errors(obj), key=lambda e: list(map(str, e.path))):
        path = '.'.join(map(str, e.path))
        out.append('{}{}：{}'.format(where, ' ' + path if path else '', e.message))
    return out


def _action(i, a):
    where = '动作 {}'.format(a.get('event', '#' + str(i)) if isinstance(a, dict) else '#' + str(i))
    if not isinstance(a, dict):
        return [where + '：须为对象']
    spec = DEFS['actions'].get(a.get('action'))
    if spec is None:
        return [where + '：未知 action ' + str(a.get('action'))]
    bad = _errors(_validator('common', spec), a, where)
    if bad:
        return bad
    op = a['action']
    if op=='note' and (a.get('purpose')=='weather' or set(a).intersection(('source','weather_sha','weather_choice','count'))):
        if not (a.get('purpose')=='weather' and a.get('source')=='vassal' and a.get('count')==0 and a.get('weather_sha')):
            bad.append(where+'：固定天气须按项目表执行且不得掷骰')
    if op == 'marker':
        want = ('type', 'target') if a['operation'] == 'place' else ('id', 'target') if a['operation'] == 'move' else ('id',)
        bad += [where + '：marker ' + a['operation'] + ' 缺 ' + k for k in want if k not in a]
    if op == 'roll':
        if a.get('source') == 'vassal':
            if a.get('purpose') != 'weather' or not a.get('weather_sha'):
                bad.append(where + '：VASSAL 天气骰须绑定项目天气表')
        elif 'weather_sha' in a or 'weather_choice' in a or a.get('purpose') == 'weather':
            bad.append(where + '：天气必须使用 VASSAL 原骰')
        if ('dice' in a) == ('source' in a):
            bad.append(where + '：roll 须在录入原骰 dice 与本机掷骰 source=local 中二选一')
        elif 'dice' in a and len(a['dice']) != a['count']:
            bad.append(where + '：dice 个数与 count 不符')
    if op == 'lookup':
        want = ('attack', 'defense', 'terrain', 'drm') if a['table'] == 'crt' else ('strength',)
        bad += [where + '：lookup ' + a['table'] + ' 缺 ' + k for k in want if k not in a]
    if op == 'phase' and a['expected'] == a['next']:
        bad.append(where + '：phase 的 expected 与 next 相同')
    if op == 'transfer' and a['source'] == a['destination']:
        bad.append(where + '：transfer 的两端相同')
    return bad


def _order(batch):
    from jsonschema import Draft7Validator
    bad = ['参数单不得自带 ' + k + '，它由执行入口填写或只用于隔离测试' for k in ENVELOPE_ONLY if k in batch]
    if bad:
        return bad
    doc = dict(DEFS['order'], definitions=DEFS)
    bad = _errors(Draft7Validator(doc), batch, '参数单')
    if bad:
        return bad
    if ('tasks' in batch) == ('answer' in batch):
        bad.append('参数单须在 tasks（新任务）与 answer（答复待决）中二选一')
    for i, t in enumerate(batch.get('tasks', [])):
        where = '任务 #{}'.format(i)
        spec = DEFS['tasks'].get(t.get('op')) if isinstance(t, dict) else None
        if spec is None:
            bad.append(where + '：未知 op ' + str(t.get('op') if isinstance(t, dict) else t))
            continue
        bad += _errors(_validator('task_common', spec), t, where + ' ' + t['op'])
    for side in batch.get('decisions', {}):
        if side not in batch['authority']:
            bad.append('decisions 里有未列入 authority 的一方：' + side)
    return bad


def validate(batch):
    """返回缺陷列表，空表示结构合格。只查结构和批内自洽，规则与资源另由 check.py 核算。"""
    k = kind(batch)
    if k is None:
        return ['批次须为原生动作列表，或含 tasks / answer 的参数单']
    if k == 'order':
        return _order(batch)
    if not batch:
        return ['原生动作列表为空']
    bad = []
    seen = set()
    rolls = set()
    for i, a in enumerate(batch):
        got = _action(i, a)
        bad += got
        e = a.get('event') if isinstance(a, dict) else None
        if isinstance(e, str):
            if e in seen:
                bad.append('事件号重复：' + e)
            seen.add(e)
        if got:
            continue
        op = a['action']
        if op == 'roll':
            rolls.add(e)
        if op == 'resume' and i:
            bad.append('动作 ' + e + '：resume 只能是批次的第一条')
        if op == 'checkpoint' and i != len(batch) - 1:
            bad.append('动作 ' + e + '：checkpoint 之后不得再有动作，不能预写待决之后的步骤')
    return bad


def events(batch):
    return [a['event'] for a in batch] if kind(batch) == 'native' else []


def request(batch, start, order_id=None, profile=None, profile_sha=None, options=None):
    """把已授权批次装进 turn.py 的请求信封。批次本身不改动。

    options 是本局启用的选规（启动时经用户确认的加上用户中途声明的，见 ground_combat.context_options），进 intent.options
    供结算器读；None 表示宿主没有给，信封里不写该键，结算器按没有启用任何选规处理（默认不考虑，与空列表相同）。
    """
    if kind(batch) == 'native':
        return dict(sha256=start, actions=batch)
    assert order_id and profile is not None and profile_sha, '参数单需要批次号和区域资料'
    order = dict(batch, id=order_id, sha256=start)
    intent = dict(origin=start, profile=profile, profile_sha=profile_sha, order=order)
    if options is not None:
        intent['options'] = options
    return dict(sha256=start, intent=intent)


def authorized(req):
    """从已发布的 request.json 的 request 还原被授权的批次，用于计算 batch_sha。"""
    if 'intent' in req:
        return {k: v for k, v in req['intent']['order'].items() if k not in ENVELOPE_ONLY}
    return req['actions']


def main():
    raw = sys.stdin.buffer.read().decode('utf-8-sig') if len(sys.argv) < 2 or sys.argv[1] == '-' else \
        Path(sys.argv[1]).read_text('utf-8-sig')
    batch = json.loads(raw)
    bad = validate(batch)
    out = dict(ok=not bad, defects=bad, kind=kind(batch), batch_sha=digest(batch) if not bad else None)
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=2) + '\n').encode('utf8'))
    return 0 if not bad else 1


if __name__ == '__main__':
    sys.exit(main())
