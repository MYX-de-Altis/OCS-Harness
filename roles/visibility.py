"""观察者报告的公开与全知隔离。

  - 默认公开：没有用户授权时，报告与图片只用双方都能看到的内容；
  - 全知由玩家授权启用（grant 记授权号、范围和原因），启用后才按授权范围读取双方隐蔽部署、资源和已记录计划；
  - 观察者专用资料和图片放在对局目录的 observer/ 下，公开版与全知版分开：
        observer/view.json                 当前视角、代次、授权与查阅记录（供换角色时核对玩家曾阅信息）
        observer/public/{reports,images}   公开版报告与图片
        observer/omniscient/{materials,reports,images}  全知资料、全知版报告与图片
    不写进双方可读的 sides/、sim/、shared/，也不写进任何一方的记忆库；
  - 每次切换视角代次加一。全知图带代次，切回公开后不再可用，再次启用全知也只认新代次的图。
本模块不生成截图、不写短报正文、不管交付状态。Python 3.6+。
"""
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for extra in (str(ROOT), str(ROOT / 'session')):
    if extra not in sys.path:
        sys.path.append(extra)

from roles import access, entry              # noqa: E402
from roles.state import RoleError            # noqa: E402

VIEW = 'ocs.observer.view/1'
IMAGES = 'ocs.observer.images/1'
MATERIAL = 'ocs.observer.material/1'
AUDIENCES = ('public', 'omniscient')
KINDS = ('deployment', 'resources', 'plans')     # 隐蔽部署、资源、已记录计划
PLAYER_DIRS = ('sides', 'sim', 'shared', 'inbox')  # 双方会话可读的目录


def fail(code, why):
    raise RoleError(why, code)


def check(ok, code, why):
    if not ok:
        fail(code, why)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_json(f, data):
    f = Path(f)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), 'utf8')
    os.replace(str(tmp), str(f))


# 存放位置 -------------------------------------------------------------------
def base(project):
    return Path(project).resolve() / 'observer'


def folder(project, audience, part):
    """观察者专用目录：audience 取 public / omniscient，part 取 reports / images / materials（materials 只有全知）。"""
    check(audience in AUDIENCES, 'bad_audience', 'audience 取 public 或 omniscient')
    check(part in ('reports', 'images', 'materials') and not (part == 'materials' and audience == 'public'),
          'bad_part', '没有这个观察者目录：{}/{}'.format(audience, part))
    return base(project) / audience / part


def observer_play(project):
    play = entry.current(project)     # 同时核对启动封存仍是登记的那一份
    check(play.get('role') == 'observer', 'not_observer', '本局不是观察者模式，没有公开 / 全知视角')
    return play


# 视角 -----------------------------------------------------------------------
def view_file(project):
    return base(project) / 'view.json'


def read_view(project):
    f = view_file(project)
    if not f.is_file():
        return dict(schema=VIEW, mode='public', generation=0, grant=None, history=[])
    data = json.loads(f.read_text('utf8'))
    check(data.get('schema') == VIEW, 'bad_store', '视角文件格式不符：' + str(f))
    return data


def view(project):
    """当前视角 {mode, generation, grant}。没有设过时为公开。"""
    observer_play(project)
    v = read_view(project)
    return dict(mode=v['mode'], generation=v['generation'], grant=v['grant'])


def check_grant(play, grant, caller, project=None):
    """核对一份全知授权。玩家本人授权（by=user）由这里核；带 caller 时另经  access.guard 按宿主登记核它的
    omniscient_view 入口（观察者模式的主对话是 coordinator，kind=main 拒为 wrong_role）。不带 caller 是宿主直接
    转交玩家本人的授权。带 caller 而没给 project 时无从核登记，拒绝。"""
    check(caller is None or (isinstance(caller, dict) and caller.get('kind') in ('main', 'coordinator')),
          'not_user', '全知只能由玩家在主对话里启用：席位会话和子任务不能申请')
    if caller is not None:
        check(project is not None, 'bad_caller', '带 caller 时须给 project，按宿主登记核对')
        access.guard(project, caller, 'omniscient_view', None)
    check(isinstance(grant, dict), 'bad_grant', '全知授权须为对象')
    check(grant.get('by') == 'user', 'not_user', '全知须由玩家本人授权（by=user）')
    check(isinstance(grant.get('grant_id'), str) and grant['grant_id'], 'bad_grant', '授权须有 grant_id')
    check(isinstance(grant.get('reason'), str) and grant['reason'].strip(), 'bad_grant', '授权须说明原因')
    scope = grant.get('scope') or {}
    sides = scope.get('sides', play['sides'])
    kinds = scope.get('kinds', list(KINDS))
    check(isinstance(sides, list) and sides and set(sides) <= set(play['sides']), 'bad_grant',
          '授权范围的阵营须取自本局：' + '、'.join(play['sides']))
    check(isinstance(kinds, list) and kinds and set(kinds) <= set(KINDS), 'bad_grant',
          '授权范围的资料种类取 ' + '、'.join(KINDS))
    return dict(grant_id=grant['grant_id'], by='user', reason=grant['reason'],
                scope=dict(sides=list(sides), kinds=list(kinds)))


def enable_omniscient(project, grant, caller=None):
    """玩家启用全知。同一授权重复调用只返回当前视角；换了授权视为一次新的启用，代次加一。"""
    play = observer_play(project)
    g = check_grant(play, grant, caller, project)
    v = read_view(project)
    if v['mode'] == 'omniscient' and v['grant'] == g:
        return dict(mode=v['mode'], generation=v['generation'], grant=v['grant'], status='exists')
    v.update(mode='omniscient', generation=v['generation'] + 1, grant=g)
    v['history'].append(dict(at=entry.now(), mode='omniscient', generation=v['generation'], grant=g))
    write_json(view_file(project), v)
    return dict(mode='omniscient', generation=v['generation'], grant=g, status='enabled')


def set_public(project, reason=''):
    """切回公开。代次加一：之前的全知图、全知资料不再被引用。"""
    observer_play(project)
    v = read_view(project)
    if v['mode'] == 'public':
        return dict(mode='public', generation=v['generation'], grant=None, status='exists')
    v.update(mode='public', generation=v['generation'] + 1, grant=None)
    v['history'].append(dict(at=entry.now(), mode='public', generation=v['generation'], reason=reason))
    write_json(view_file(project), v)
    return dict(mode='public', generation=v['generation'], grant=None, status='public')


def exposure(project):
    """玩家曾经以全知读过的范围（代次、授权、读到的阵营与资料种类）。供换角色 / 全知转棋手时做资料隔离。"""
    return [h for h in read_view(project)['history'] if h.get('kind') == 'read']


def need_omniscient(project, kind=None, side=None):
    v = read_view(project)
    check(v['mode'] == 'omniscient', 'not_omniscient', '当前是公开视角：先由玩家启用全知')
    scope = v['grant']['scope']
    check(kind is None or kind in scope['kinds'], 'out_of_grant', '授权范围不含 ' + str(kind))
    check(side is None or side in scope['sides'], 'out_of_grant', '授权范围不含 ' + str(side))
    return v


# 读取双方资料 ---------------------------------------------------------------
def plans_reader(project, side, kind):
    """默认的计划读取：该方 main 分支 plan/ 下已记录的方案 JSON，只读。其他种类没有默认读取器。"""
    if kind != 'plans':
        return None
    ws = entry.session_modules()[0]
    root = Path(project).resolve()
    sess = ws.load(root)
    try:
        d = ws.layout(root, sess, side, 'main')['plan']
    except Exception:
        return None
    out = []
    for f in sorted(d.glob('*.json')) if d.is_dir() else []:
        body = json.loads(f.read_text('utf8'))
        pid = body.get('id') if isinstance(body, dict) and isinstance(body.get('id'), str) else f.stem
        out.append(dict(id=pid, visible_to=side, source=f.name, sha256=sha(f), body=body))
    return out


def gather(project, readers=None):
    """全知：按授权范围读取双方隐蔽部署、资源与已记录计划，存为观察者全知资料。

    readers：{kind: fn(project, side, kind) -> [item] 或 None}。item 至少含 id、visible_to（阵营或 public）。
    隐蔽部署与资源须由宿主给出读取器（需要不按单方视角过滤的盘面读取）；没有读取器或读取器返回 None
    时列入 missing，不按空表处理、不补造。返回 {generation, items, missing, file}。"""
    play = observer_play(project)
    v = need_omniscient(project)
    scope = v['grant']['scope']
    readers = dict(readers or {})
    items, missing = [], []
    for side in scope['sides']:
        for kind in scope['kinds']:
            fn = readers.get(kind) or plans_reader
            got = fn(project, side, kind)
            if got is None:
                missing.append(dict(side=side, kind=kind, reason='没有可用的读取器或资料缺失'))
                continue
            for it in got:
                check(isinstance(it, dict) and isinstance(it.get('id'), str) and it['id'], 'bad_item', '资料项须有 id')
                vis = it.get('visible_to', side)
                check(vis == 'public' or vis in play['sides'], 'bad_item', '资料项的可见方须为本局阵营或 public')
                items.append(dict(it, kind=kind, side=side, visible_to=vis))
    d = folder(project, 'omniscient', 'materials')
    n = len(list(d.glob('*.json'))) + 1 if d.is_dir() else 1
    f = d / 'g{}-{:04d}.json'.format(v['generation'], n)
    write_json(f, dict(schema=MATERIAL, generation=v['generation'], grant_id=v['grant']['grant_id'],
                       at=entry.now(), items=items, missing=missing))
    v['history'].append(dict(at=entry.now(), kind='read', generation=v['generation'], grant_id=v['grant']['grant_id'],
                             sides=sorted({i['visible_to'] for i in items if i['visible_to'] != 'public'}),
                             kinds=sorted({i['kind'] for i in items}), file=f.name))
    write_json(view_file(project), v)
    return dict(generation=v['generation'], items=items, missing=missing, file=str(f))


def for_viewer(items, viewer):
    """按看的人过滤资料项：阵营名只得公开项和本方项；public 只得公开项；omniscient 得全部。"""
    if viewer == 'omniscient':
        return list(items)
    keep = ('public',) if viewer == 'public' else ('public', viewer)
    return [i for i in items if i.get('visible_to') in (None,) + keep]


# 图片 -----------------------------------------------------------------------
def image_index(project, audience):
    f = folder(project, audience, 'images') / 'index.json'
    if not f.is_file():
        return dict(schema=IMAGES, images=[])
    return json.loads(f.read_text('utf8'))


def register_image(project, file, viewer, clock, event):
    """登记一张报告用图并复制到观察者目录。viewer 取 public 或 omniscient；单方视角的图不收。
    全知图只在全知视角下收，记当时的代次。返回登记项（file 为观察者目录里的副本）。"""
    observer_play(project)
    src = Path(file)
    check(src.is_file(), 'missing_image', '截图文件不存在：{}。交不出图时留待补图，不要虚构'.format(src))
    check(viewer in AUDIENCES, 'side_view', '报告用图只能是公开视角或玩家授权的全知视角，单方视角的图不收')
    check(clock and event, 'bad_image', '每张图须绑定时点和事件')
    v = read_view(project)
    if viewer == 'omniscient':
        need_omniscient(project)
    digest = sha(src)
    d = folder(project, viewer, 'images')
    d.mkdir(parents=True, exist_ok=True)
    dst = d / 'g{}-{}{}'.format(v['generation'], digest[:16], src.suffix)
    if not dst.exists():
        shutil.copyfile(str(src), str(dst))
    idx = image_index(project, viewer)
    rec = dict(file=str(dst), sha256=digest, viewer=viewer, clock=clock, event=event, generation=v['generation'])
    old = next((i for i in idx['images'] if i['file'] == rec['file']), None)
    if old:
        return old
    rec['at'] = entry.now()
    idx['images'].append(rec)
    write_json(d / 'index.json', idx)
    return rec


def usable_images(project, audience=None):
    """本视角下可引用的图。public：只有公开图；omniscient：公开图加本代次的全知图（须正处全知视角）。"""
    observer_play(project)
    v = read_view(project)
    audience = audience or v['mode']
    out = list(image_index(project, 'public')['images'])
    if audience == 'omniscient':
        need_omniscient(project)
        out += [i for i in image_index(project, 'omniscient')['images'] if i['generation'] == v['generation']]
    else:
        check(audience == 'public', 'bad_audience', 'audience 取 public 或 omniscient')
    return out


# 报告内容核查 ---------------------------------------------------------------
def walk(x):
    yield x
    if isinstance(x, dict):
        for v in x.values():
            for y in walk(v):
                yield y
    elif isinstance(x, (list, tuple)):
        for v in x:
            for y in walk(v):
                yield y


def problems(project, audience, body):
    """报告正文在该视角下的问题。public：不得含仅一方可见的资料项、不得引用观察者全知目录；
    两种视角下图片都只能引用 usable_images 里的登记项（旧代次的全知图、未登记的文件都不算）。"""
    usable = {i['file']: i for i in usable_images(project, audience)}
    omni = str(base(project) / 'omniscient')
    out = []
    for x in walk(body):
        if isinstance(x, dict) and x.get('visible_to') not in (None, 'public') and audience == 'public':
            out.append('公开报告含仅 {} 可见的资料：{}'.format(x['visible_to'], x.get('id', '?')))
        if isinstance(x, str) and audience == 'public' and omni in x:
            out.append('公开报告引用了全知目录：' + x)
    for img in (body.get('images') or []) if isinstance(body, dict) else []:
        f = img.get('file') if isinstance(img, dict) else img
        got = usable.get(f)
        if got is None:
            out.append('图片不是本视角下可用的登记图（未登记、单方视角或已失效的旧全知图）：{}'.format(f))
        elif isinstance(img, dict) and img.get('sha256') not in (None, got['sha256']):
            out.append('图片指纹与登记不符：{}'.format(f))
    return out


def vet(project, audience, body):
    found = problems(project, audience, body)
    check(not found, 'leak', '；'.join(found))
    return body


# 隔离检查 -------------------------------------------------------------------
def tree(d):
    return [f for f in sorted(Path(d).rglob('*')) if f.is_file()] if Path(d).is_dir() else []


def audit(project):
    """检查观察者资料没有流进双方可读的目录或记忆库。只读。返回 {ok, problems, checked}。

    - 全知资料里仅某方可见的资料项，其 id 不得出现在另一方的 sides/、sim/ 目录（含记忆库、调度库）或 shared/、inbox/；
    - 观察者目录里的任何文件（图片、报告、资料）不得以相同内容出现在双方可读目录；
    - shared/observer 是旧版 Observer.report 的报告位置，出现即报（应改到 observer/ 下）。"""
    root = Path(project).resolve()
    play = observer_play(root)
    probs = []
    tokens = {}
    for f in tree(base(root) / 'omniscient' / 'materials'):
        for it in json.loads(f.read_text('utf8')).get('items', []):
            if it.get('visible_to') in play['sides']:
                tokens.setdefault(it['id'], set()).add(it['visible_to'])
    mine = {sha(f): f.name for f in tree(base(root))}

    def readers_of(f):
        rel = f.relative_to(root).parts
        if rel[0] in ('sides', 'sim') and len(rel) > 1:
            return {rel[1]}
        return set(play['sides'])          # shared、inbox：双方都能读

    checked = 0
    for top in PLAYER_DIRS:
        for f in tree(root / top):
            checked += 1
            data = f.read_bytes()
            if sha(f) in mine:
                probs.append('{} 与观察者资料 {} 内容相同'.format(f.relative_to(root), mine[sha(f)]))
            for tok, owners in tokens.items():
                if tok.encode('utf8') in data and readers_of(f) - owners:
                    probs.append('{} 含仅 {} 可见的资料 {}'.format(f.relative_to(root), '、'.join(sorted(owners)), tok))
    legacy = root / 'shared' / 'observer'
    if legacy.is_dir() and tree(legacy):
        probs.append('shared/observer 下有观察者报告（旧位置，双方可读）：应改存 observer/<audience>/reports')
    return dict(ok=not probs, problems=probs, checked=checked)
