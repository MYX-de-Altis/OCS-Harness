"""用户答复与外部导入。复用 PlayerLoop 的 answer、answer_text、import_batch、handback，只在外面加三道核验
和一本票据账，不另造落账路径。

对外三件事：
  match_text(options, text)            自然语言 → 当前唯一合法选项；歧义时列出候选及差别，不猜
  reply(loop, ticket, answer, source)  用户或另一棋手对一个 WAIT 问题的答复
  import_in(loop, ticket, item, source, verify)
                                       外部交来的批次（turn.py 已发布目录）、回档（review_return 的审查结果）
                                       或裸文件；裸文件、未经独立核验的批次和来源未绑定的回档只供检查，不落账

每次答复或导入依次核：
  1. 票据账：同一票据（指令 ID + binding）已生效过的，同内容同来源直接返回原结果（duplicate=True，无第二次效果），
     内容或来源不同则拒绝（ticket_used）。
  2. 席位：调用方点名的目标席位须是本席（wrong_seat）。
  3. 来源：只收宿主绑定的来源 source={kind, side, ...}。对方的环节或待决只能由持有对方的一方答复——对弈者模式是
     用户（kind=user，side=对方），观察者模式是对方已登记的席位（kind=seat，带  上下文，须经 vouch 核实）；
     本方待决只收用户。本席自己或别的阵营不能替对方作答（不替对手做决定）。
  4. 读点：给了 point 时，game_id、branch、seal、snapshot、clock、event_seq 须与本席现值一致（stale_point）。
  5. 票据：须对上当前打开的 WAIT（PlayerLoop._waiting，binding 一致；ticket_mismatch）。
  6. guard：PlayerLoop 注入的  重验（guard_refused）。
任一不过返回 state='refused'（reason、text），调度器与票据账都不动。通过后先在票据账记 pending，再调原有方法，
成功记 done；调度器拒收则撤掉 pending。合法答复只关闭原 WAIT，之后 run()/run_seat() 从原 WAIT 续接。

票据账存在本席对局库旁（<run>.sqlite.player_io.json），由宿主持有，不进模型答复。Python 3.6+。
"""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import unicodedata

SOURCE_KINDS = ('user', 'seat')
POINT_KEYS = ('game_id', 'branch', 'seal', 'snapshot', 'clock', 'event_seq')
ITEM_KINDS = ('batch', 'return', 'file')
# 否定或排除的说法：非逐字命中时出现这些词，一律当成说不清，交回用户
NEGATION = ('不', '别', '非', '勿', '除了', '除', 'not', "don't", 'dont', 'no', 'except', 'never')


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
                          .encode('utf8')).hexdigest()


def _refused(reason, text, **more):
    out = dict(state='refused', reason=reason, text=text)
    out.update(more)
    return out


# 自然语言匹配 -------------------------------------------------------------
def _norm(v):
    return re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', str(v)).strip().casefold())


def _key(option):
    return option['id'] if isinstance(option, dict) else option


def _terms(option):
    out = [_norm(_key(option))]
    if isinstance(option, dict) and option.get('label'):
        out.append(_norm(option['label']))
    return [t for t in out if t]


def _hit(term, text):
    if re.fullmatch(r'[0-9a-z_.\-]+', term):          # 纯字母数字的 ID 只按整词命中，A 不命中 Axis
        return re.search(r'(?<![0-9a-z_])' + re.escape(term) + r'(?![0-9a-z_])', text) is not None
    return term in text


def _negated(text, hits):
    rest = text
    for t in hits:
        rest = rest.replace(t, ' ')
    words = set(re.findall(r'[a-z\']+', rest))
    return any((n in words) if re.fullmatch(r"[a-z']+", n) else (n in rest) for n in NEGATION)


def _differences(cands):
    """候选之间取值不同的字段：{字段: {候选ID: 值}}。字符串选项没有字段，只列 ID。"""
    dicts = [c for c in cands if isinstance(c, dict)]
    keys = sorted({k for c in dicts for k in c} - {'id'})
    diff = {}
    for k in keys:
        vals = {str(_key(c)): (c.get(k) if isinstance(c, dict) else None) for c in cands}
        if len({json.dumps(v, sort_keys=True, ensure_ascii=False, default=str) for v in vals.values()}) > 1:
            diff[k] = vals
    return diff


def match_text(options, text):
    """把一句话对到当前唯一的合法选项。
    返回 state=match（decision=选项 ID，exact=是否逐字）或 state=ambiguous / none / unclear（candidates=候选原样，
    differences=候选间取值不同的字段，text=说明）。只认选项 ID 和 label，不从话里推断选项以外的内容。"""
    opts = list(options or [])
    if not isinstance(text, str) or not text.strip():
        return dict(state='none', candidates=deepcopy(opts), differences=_differences(opts), text='缺少文字答复')
    said = _norm(text)
    exact = [o for o in opts if said in _terms(o)]
    if len(exact) == 1:
        return dict(state='match', decision=_key(exact[0]), exact=True)
    found, hits = (exact, []) if exact else ([], [])
    if not exact:
        for o in opts:
            got = [t for t in _terms(o) if _hit(t, said)]
            if not got and isinstance(o, dict) and o.get('label') and len(said) >= 2 and said in _norm(o['label']):
                got = [said]
            if got:
                found.append(o)
                hits.extend(got)
    if len(found) == 1 and not _negated(said, hits):
        return dict(state='match', decision=_key(found[0]), exact=False)
    if len(found) == 1:
        return dict(state='unclear', candidates=deepcopy(opts), differences=_differences(opts),
                    text='答复里有否定或排除的说法，无法确定选的是哪一项，请直接给出选项')
    if found:
        return dict(state='ambiguous', candidates=deepcopy(found), differences=_differences(found),
                    text='文字同时对上 {} 个选项：{}，请指明其一'.format(
                        len(found), '、'.join(str(_key(o)) for o in found)))
    return dict(state='none', candidates=deepcopy(opts), differences=_differences(opts),
                text='文字没有对上任何合法选项：' + '、'.join(str(_key(o)) for o in opts))


# 票据账 -------------------------------------------------------------------
class Receipts:
    """本席的答复与导入票据账。键为 digest([指令 ID, binding])；值记来源、内容指纹、状态与原结果。"""

    def __init__(self, loop):
        self.path = Path(str(loop.rt.db) + '.player_io.json')

    def read(self):
        if not self.path.is_file():
            return dict(schema='ocs.player_io/1', tickets={})
        return json.loads(self.path.read_text('utf8'))

    def get(self, key):
        return self.read()['tickets'].get(key)

    def put(self, key, row):
        d = self.read()
        if row is None:
            d['tickets'].pop(key, None)
        else:
            d['tickets'][key] = row
        tmp = self.path.with_name(self.path.name + '.tmp')
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1, default=str), 'utf8')
        os.replace(str(tmp), str(self.path))


def ticket_key(ticket):
    return _digest([ticket.get('id'), ticket.get('binding')])


# 核验 ---------------------------------------------------------------------
def _seat_side(loop):
    return loop.scope[2]


def check_seat(loop, seat):
    if seat is not None and seat != _seat_side(loop):
        return _refused('wrong_seat', '导入点名的席位 {} 不是本席 {}'.format(seat, _seat_side(loop)))
    return None


def check_source(loop, ticket, source, vouch=None):
    """来源须由宿主绑定。返回 None 表示通过，否则返回拒绝结果。"""
    s = loop.rt.sch.s
    me, sides = _seat_side(loop), s['sides']
    actor = ticket.get('actor')
    if not isinstance(source, dict) or source.get('kind') not in SOURCE_KINDS:
        return _refused('bad_source', '来源不明：只收宿主绑定的 user 或已登记席位 seat')
    kind, side = source['kind'], source.get('side')
    if actor in sides and actor != me:              # 对方的环节或待决：只能由持有对方的一方作答
        if side != actor:
            return _refused('wrong_side', '这是 {} 的选择，{} 不能替它作答'.format(actor, side or '未写阵营的来源'))
        if loop.role == 'opponent' and kind != 'user':
            return _refused('bad_source', '对弈者模式下对方由用户持有，只收用户的答复')
        if loop.role == 'observer':
            if kind != 'seat':
                return _refused('bad_source', '观察者模式下对方由其已登记席位作答，用户不能代答')
            c = loop.caller or {}
            if source.get('session_id') in (None, '', c.get('session_id')):
                return _refused('bad_source', '本席会话不能替对方作答')
            if any(source.get(k) != c.get(k) for k in ('game_id', 'branch')):
                return _refused('bad_source', '来源席位不属于本局本分支')
    elif actor in (me, 'player'):                   # 本方待决：只收用户
        if kind != 'user' or side not in (None, me, 'player'):
            return _refused('wrong_side', '本方的待决只由用户作答，{} 不能代答'.format(side or kind))
    else:
        return _refused('not_answerable', '这个问题不归任何一方（{}），走公共入口处理'.format(actor))
    if kind == 'seat' and vouch is None:
        return _refused('bad_source', '席位来源须经 R0/R3 核实（缺 vouch）')
    if vouch is not None:
        try:
            ok = vouch(deepcopy(source))
        except ValueError as e:
            return _refused('bad_source', '来源未通过核实：' + str(e))
        if ok is not True:
            return _refused('bad_source', '来源未通过核实')
    return None


def check_point(loop, point):
    if point is None:
        return None
    from .play import seat_point
    if not isinstance(point, dict):
        return _refused('stale_point', 'point 须为 dict')
    here = loop.point() if hasattr(loop, 'point') else seat_point(loop.rt.sch.s)
    bad = [k for k in POINT_KEYS if point.get(k) is not None and point[k] != here[k]]
    if bad:
        return _refused('stale_point', '读点已过期（{} 不符），请按当前问题重新取'.format('、'.join(bad)), stale=bad)
    return None


def _ticket_ok(loop, ticket):
    try:
        return loop._waiting(ticket), None
    except (ValueError, KeyError, TypeError) as e:
        return None, _refused('ticket_mismatch', '票据对不上当前打开的问题：' + str(e))


def _guarded(loop, stage):
    try:
        loop._guard(stage)
    except ValueError as e:
        return _refused('guard_refused', str(e))
    return None


def _source_id(source):
    return _digest({k: source.get(k) for k in ('kind', 'side', 'session_id', 'epoch')})


def _replayed(loop, store, key, payload, source):
    """已生效的票据：同内容同来源返回原结果；否则拒绝。pending 且原 WAIT 已关闭的按已生效补记。"""
    row = store.get(key)
    if row is None:
        return None
    if row['payload'] != payload or row['source'] != _source_id(source):
        return _refused('ticket_used', '该问题已按另一份答复或另一来源办结，不再受理')
    if row['status'] == 'pending':
        open_ = loop.rt.sch.s.get('open') or {}
        if open_.get('id') == row['instruction']:
            return None                              # 上次没走到调度器：原样重做
        row = dict(row, status='done', result=dict(state='accepted', recovered=True))
        store.put(key, row)
    out = deepcopy(row['result'])
    out.update(duplicate=True, ticket=row['instruction'])
    return out


def _gate(loop, ticket, source, seat, point, vouch, stage):
    loop.rt.sch.load()
    refused = check_seat(loop, seat)
    if refused:
        return None, refused
    ins, refused = _ticket_ok(loop, ticket)
    if refused:
        return None, refused
    for refused in (check_source(loop, ticket, source, vouch), check_point(loop, point), _guarded(loop, stage)):
        if refused:
            return None, refused
    return ins, None


def _commit(loop, store, key, ins, payload, source, kind, fn, extra=None):
    """extra：随 pending 一起落盘的续做资料（答复的票据、选项 ID、来源），中断后 recall 据此原样重做。"""
    row = dict(instruction=ins['id'], kind=kind, payload=payload, source=_source_id(source),
               status='pending', result=None)
    row.update(extra or {})
    store.put(key, row)
    try:
        res = fn()
    except ValueError as e:
        store.put(key, None)
        return _refused('rejected', str(e))
    if isinstance(res, dict) and res.get('state') == 'unchanged':     # 交回的就是现盘面：无效果，不占票据
        store.put(key, None)
        return dict(res, duplicate=False, ticket=ins['id'])
    if not isinstance(res, dict) or res.get('state') != 'accepted':
        store.put(key, None)
        return _refused('runtime_rejected', '调度器拒收：' + str((res or {}).get('error') or res), result=res)
    store.put(key, dict(store.get(key), status='done', result=res))
    out = deepcopy(res)
    out.update(duplicate=False, ticket=ins['id'])
    return out


def _ticket_shape(ticket):
    if not isinstance(ticket, dict) or not ticket.get('id') or not ticket.get('binding'):
        return _refused('ticket_mismatch', '票据须带原问题的 id 和 binding')
    return None


def choices(ins):
    """一个 WAIT 问题当前的合法选项：有待决时取待决的 options；本方决策（模型结果待确认、计划由玩家定）
    取 play.own_options 的固定选项；都不是返回 None。"""
    from .play import own_options
    ins = ins or {}
    if ins.get('pending'):
        return (ins.get('pending') or {}).get('options')
    return own_options(ins)


# 答复 ---------------------------------------------------------------------
def reply(loop, ticket, answer, source, point=None, seat=None, vouch=None):
    """对当前 WAIT 问题的答复。answer：dict(decision=选项 ID) 或 dict(text=自然语言)，可带 token；
    本方决策（choice=confirm / plan，见 play.own_options）同样经这里答复，decision 取 approve / reject /
    proceed，否决另带 defects（非空文字列表），落到 PlayerLoop.confirm。
    返回 rt.submit 的结果（另加 duplicate、ticket），或 state='refused'（reason 见模块说明；
    文字歧义时 reason=ambiguous，带 candidates 与 differences）。"""
    bad = _ticket_shape(ticket) or check_seat(loop, seat)       # 席位不符连重放也不受理
    if bad:
        return bad
    if not isinstance(answer, dict) or set(answer) - {'decision', 'text', 'token', 'defects'} or \
            ('decision' in answer) == ('text' in answer):
        return _refused('bad_answer', '答复须且只须给 decision 或 text 之一（可带 token；否决本方结果时带 defects）')
    defects = answer.get('defects')
    store = Receipts(loop)
    key = ticket_key(ticket)
    loop.rt.sch.load()
    if 'text' in answer:
        ins = loop.rt.sch.s.get('open') or {}
        options = choices(ins) if ins.get('id') == ticket['id'] else None
        if options is None:
            row = store.get(key)
            if row is None:
                return _refused('ticket_mismatch', '票据对不上当前打开的问题')
            options = row.get('options') or []
        m = match_text(options, answer['text'])
        if m['state'] != 'match':
            return _refused(m['state'], m['text'], candidates=m['candidates'], differences=m['differences'])
        decision = m['decision']
    else:
        decision = answer['decision']
    # 否决须给 defects；defects 只随否决出现（文字答复也可带 defects）
    if defects is not None and (not isinstance(defects, list) or not defects or
                                not all(isinstance(d, str) and d.strip() for d in defects)):
        return _refused('bad_answer', 'defects 须为非空文字列表')
    payload = _digest(dict(decision=decision)) if defects is None else \
        _digest(dict(decision=decision, defects=list(defects)))
    again = _replayed(loop, store, key, payload, source)
    if again is not None:
        return again
    ins, refused = _gate(loop, ticket, source, seat, point, vouch, 'answer')
    if refused:
        return refused
    own = not ins.get('pending') and choices(ins) is not None
    if own and decision == 'reject' and defects is None:
        return _refused('bad_answer', '否决本方结果须给出 defects（逐条写明哪里不对）')
    if defects is not None and not (own and decision == 'reject'):
        return _refused('bad_answer', '只有否决本方结果时才带 defects')
    options = choices(ins) or []

    keep = dict(ticket={k: deepcopy(ticket.get(k)) for k in ('id', 'actor', 'choice', 'clock', 'binding')},
                decision=decision, src=deepcopy(source), token=answer.get('token') is not None)
    if defects is not None:
        keep['defects'] = list(defects)
    if own:
        call = lambda: loop.confirm(ticket, decision, defects, answer.get('token'))
    else:
        call = lambda: loop.answer(ticket, decision, answer.get('token'))
    res = _commit(loop, store, key, ins, payload, source, 'answer', call, keep)
    if res.get('state') == 'accepted':
        store.put(key, dict(store.get(key), options=options, decision=decision))
    return res


# 导入 ---------------------------------------------------------------------
def _sha(path):
    h = hashlib.sha256()
    with open(str(path), 'rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def inspect(path, why):
    """裸文件或无法核验的目录：只给出可查看的指纹与大小，不落账。"""
    p = Path(path)
    files = [p] if p.is_file() else sorted(x for x in p.rglob('*') if x.is_file()) if p.is_dir() else []
    return dict(state='inspect_only', reason='unverified', text=why + '；只供检查，未导入',
                files=[dict(name=str(f.relative_to(p)) if p.is_dir() else f.name, sha256=_sha(f),
                            size=f.stat().st_size) for f in files])


def import_in(loop, ticket, item, source, verify=None, point=None, seat=None, vouch=None):
    """外部导入（对方或用户交来的批次、回档或文件）。item：
      dict(kind='batch', folder=已发布批次目录)      经 PlayerLoop.import_batch（verify(batch, instruction) 独立核验）
      dict(kind='return', review=review_return 的结果) 经 PlayerLoop.handback（verify(review, instruction)）
      dict(kind='file', path=...)                    裸文件：只供检查
    没有 verify、批次未通过独立回放、回档来源未绑定（source.status 不是 match）时都只供检查（state=inspect_only）。
    返回 rt.submit 的结果（另加 duplicate、ticket）、inspect_only 或 refused。"""
    bad = _ticket_shape(ticket) or check_seat(loop, seat)       # 席位不符连重放也不受理
    if bad:
        return bad
    if not isinstance(item, dict) or item.get('kind') not in ITEM_KINDS:
        return _refused('bad_item', '导入物须为 batch、return 或 file')
    kind = item['kind']
    if kind == 'file':
        path = item.get('path')
        if not path or not Path(path).is_file():
            return _refused('bad_item', '找不到要检查的文件')
        return inspect(path, '裸文件无法独立核验来源与操作')
    if kind == 'batch':
        folder = item.get('folder')
        if not folder or not Path(folder).is_dir():
            return _refused('bad_item', '找不到批次目录')
        from .observations import _call
        try:
            batch = _call('published', dict(folder=str(Path(folder).resolve())))
        except ValueError as e:
            return inspect(folder, '批次未通过独立回放核对（{}）'.format(str(e)[:200]))
        if verify is None:
            return inspect(folder, '缺少独立核验（verify）')
        payload = _digest(batch)
        call = lambda: loop.import_batch(ticket, folder, verify)
    else:
        review = item.get('review')
        if not isinstance(review, dict) or not isinstance(review.get('returned'), dict):
            return _refused('bad_item', '回档须给 review_return 的审查结果')
        status = (review.get('source') or {}).get('status')
        if status != 'match' or verify is None:
            path = review['returned'].get('path')
            why = '回档来源未经交接包绑定（{}）'.format(status) if status != 'match' else '缺少独立核验（verify）'
            if status not in ('match', 'unknown', None):
                return _refused('bad_source', '存档或交接包表明这不是本局本席位的交档（{}）'.format(status))
            return inspect(path, why) if path and Path(path).is_file() else \
                dict(state='inspect_only', reason='unverified', text=why + '；只供检查，未导入', files=[])
        payload = _digest(dict(sha256=review['returned'].get('sha256')))
        call = lambda: loop.handback(ticket, review, verify)
    store = Receipts(loop)
    key = ticket_key(ticket)
    loop.rt.sch.load()
    again = _replayed(loop, store, key, payload, source)
    if again is not None:
        return again
    ins, refused = _gate(loop, ticket, source, seat, point, vouch, 'import_batch' if kind == 'batch' else 'handback')
    if refused:
        return refused
    if ins.get('choice') != 'segment' or ins.get('to') == _seat_side(loop):
        return _refused('ticket_mismatch', '当前问题不是交出的对手环节，不能导入批次或回档')
    return _commit(loop, store, key, ins, payload, source, kind, call)



# 续接账（<run>.sqlite.player_resume.json，宿主持有，不进模型答复）记三样关联：
#   last       最近一次 run_seat 停点的 resume_ref（席位、会话、代次、指令、选择、binding、模型调用、读点）
#   questions  已交出的问题：票据键 → 指令 ID、binding、行动方、选择、时点、首次交出时间与次数
#   calls      已发出的模型请求：指令 ID → 调用号（发出即记，进程在发出后、回报前退出也找得到原调用）
# 恢复时（recall）先查已提交结果，再决定要不要做事：
#   1. 模型答复已交调度器、会话账没来得及记 reported：经 ModelHost.submit 按调度器收件记录补记，不重发、不重报；
#      收件记录对不上的列入 unconfirmed，不猜。
#   2. 票据账里 pending 的答复或导入：原 WAIT 已关闭的补记 done（recovered）；原 WAIT 仍开着的答复按落盘的


# 模型请求发出后结果未知时保持原调用（awaiting_reply）；注入了 recover(did, n) 时按原调用号取回结果，

RESUME_SCHEMA = 'ocs.player_resume/1'


class Journal:
    """本席续接账。读写都是整份替换（os.replace），中途退出不留半份。"""

    def __init__(self, loop):
        self.path = Path(str(loop.rt.db) + '.player_resume.json')

    def read(self):
        if not self.path.is_file():
            return dict(schema=RESUME_SCHEMA, last=None, questions={}, calls={})
        return json.loads(self.path.read_text('utf8'))

    def _write(self, d):
        tmp = self.path.with_name(self.path.name + '.tmp')
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1, default=str), 'utf8')
        os.replace(str(tmp), str(self.path))

    def last(self):
        return self.read()['last']

    def sent(self, did, n, at):
        """模型请求发出前记下调用号（在交给传输之前落盘）。"""
        d = self.read()
        row = d['calls'].setdefault(did, dict(calls=[], first=at))
        if n not in row['calls']:
            row['calls'].append(n)
        row['last'] = n
        self._write(d)

    def asked(self, question, at, point=None):
        """登记一个交出的问题。返回 (首次登记的行, 是否重复)。重复交出只加次数，不改首次时间与读点。"""
        key = ticket_key(question)
        d = self.read()
        row = d['questions'].get(key)
        if row is None:
            row = dict(instruction=question.get('id'), binding=question.get('binding'), actor=question.get('actor'),
                       choice=question.get('choice'), clock=deepcopy(question.get('clock')), asked_at=at, asks=1,
                       point=deepcopy(point))
            d['questions'][key] = row
            self._write(d)
            return deepcopy(row), False
        row['asks'] = row.get('asks', 1) + 1
        self._write(d)
        return deepcopy(row), True

    def stop(self, ref, recovered=None):
        d = self.read()
        d['last'] = deepcopy(ref)
        if recovered:
            d.setdefault('recovered', []).append(deepcopy(recovered))
            d['recovered'] = d['recovered'][-20:]
        self._write(d)


def _unreported(loop):
    """模型决策账里未结束、但已有经验证最终答复的决策（不含当前打开的指令）。"""
    host = loop.host
    loop.rt.sch.load()
    cur = (loop.rt.sch.s.get('open') or {}).get('id')
    rows = host.log.db.execute('select id from decision where closed is null').fetchall()
    return [did for (did,) in rows if did != cur and host.session.ready(did)]


def recall(loop, redo=False, vouch=None):
    """恢复时先查已提交结果（见上）。redo=False 只补记已生效的（模型答复、已关闭 WAIT 的票据），不往调度器写新东西；
    redo=True 另把原 WAIT 仍开着的 pending 答复原样重做一次。返回 {reports, replies, waiting, unconfirmed}，
    都为空表示没有中断留下的东西。"""
    out = dict(reports=[], replies=[], waiting=[], unconfirmed=[])
    for did in _unreported(loop):
        try:
            r = loop.host.submit(did)
            out['reports'].append(dict(instruction=did, action=r['action'], duplicate=bool(r.get('duplicate'))))
        except ValueError as e:
            out['unconfirmed'].append(dict(instruction=did, kind='report', why=str(e)[:200]))
    store = Receipts(loop)
    loop.rt.sch.load()
    open_id = (loop.rt.sch.s.get('open') or {}).get('id')
    for key, row in sorted(store.read()['tickets'].items()):
        if row.get('status') != 'pending':
            continue
        if open_id != row['instruction']:
            store.put(key, dict(row, status='done', result=dict(state='accepted', recovered=True)))
            out['replies'].append(dict(instruction=row['instruction'], kind=row['kind'], recovered=True))
        elif not redo:
            continue
        elif row.get('kind') == 'answer' and row.get('ticket') and row.get('src') is not None and not row.get('token'):
            again = dict(decision=row['decision'])
            if row.get('defects'):
                again['defects'] = list(row['defects'])
            res = reply(loop, row['ticket'], again, row['src'], vouch=vouch)
            out['replies'].append(dict(instruction=row['instruction'], kind='answer', redone=True,
                                       state=res.get('state'), reason=res.get('reason')))
        else:
            out['waiting'].append(dict(instruction=row['instruction'], kind=row['kind'],
                                       text='答复或导入已收到但未落账，无法代为重做（{}），须原来源按原票据重交'.format(
                                           '带口令' if row.get('token') else '导入须原核验')))
    return out



def _order(did):
    m = re.match(r'(\d+)', str(did))
    return (int(m.group(1)) if m else 10 ** 9, str(did))


def trace(loop, commits=()):
    """本席按指令 ID 的轨迹（只读，宿主持有，不进模型答复）。每行 {instruction, kind, ...}，按指令序号排：
      model     ModelHost 决策账：层级、结局、请求调用号与各自状态、工具调用数
      question  续接账里交出的问题：行动方、选择、交出次数、首次交出时间
      answer    票据账：答复或导入的种类、状态、所选项
      commit     提交账（commits 由调用方给出，commit.read_ledger(...)['commits']）：提交号、状态、登入的事件序号
      open      当前仍打开的指令（True）"""
    rows = {}

    def row(did):
        did = str(did)
        return rows.setdefault(did, dict(instruction=did, kind=did.split('-', 1)[1] if '-' in did else None))
    log = getattr(loop.host, 'log', None)
    if log is not None:
        for did, level, outcome in log.db.execute('select id, level, outcome from decision').fetchall():
            reqs = log.calls(did, 'request')
            row(did)['model'] = dict(level=level, outcome=outcome, calls=[c['n'] for c in reqs],
                                     status=[c['status'] for c in reqs], tools=len(log.calls(did, 'tool')))
    for q in Journal(loop).read()['questions'].values():
        row(q['instruction'])['question'] = dict(actor=q.get('actor'), choice=q.get('choice'), asks=q.get('asks'),
                                                 asked_at=q.get('asked_at'))
    for t in Receipts(loop).read()['tickets'].values():
        row(t['instruction'])['answer'] = dict(kind=t.get('kind'), status=t.get('status'), decision=t.get('decision'),
                                               defects=deepcopy(t.get('defects')))
    for c in commits or ():
        ins = c.get('instruction') or {}
        if ins.get('seat', c.get('seat')) not in (None, _seat_side(loop)):
            continue
        row(ins.get('id') or c['request_id'])['commit'] = dict(commit_id=c['commit_id'], status=c['status'],
                                                               event_seq=c.get('event_seq'), kind=c.get('kind'))
    loop.rt.sch.load()
    cur = loop.rt.sch.s.get('open') or {}
    if cur.get('id'):
        row(cur['id'])['open'] = True
    return [rows[k] for k in sorted(rows, key=_order)]
