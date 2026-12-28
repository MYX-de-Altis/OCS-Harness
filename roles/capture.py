"""观察者报告的实盘截图。

本模块只管“绑定、核验、登记、待补”，不自己画图：
  - 每张图绑定一个已取证的槽位（reporting.record_boundary 建的），即该玩家回合清理完成那一刻的
    边界快照、时点和清理事件；视角取 public 或玩家授权的 omniscient（visibility 的当前视角）；
  - 先全局图，再按调用方给的重点方向各出一张局部图（至多 MAX_FOCUS 张）；
  - 真正出图的渲染器由宿主注入：renderer(request) -> result。现成的实现是 vassal/board_image.py 的
    renderer(mod=..., engine=...)：经离屏的 VASSAL 进程按存档画图板、格网和算子，不经屏幕。它要启动 VASSAL，
    所以不设为默认，由宿主在有引擎和模组时 use_renderer(board_image.renderer(...)) 注入；
    没有渲染器时只记待补图，报告先用槽位里有依据的文字（basis），之后用 retake 补拍，不新建报告；
  - 渲染结果逐项核验：来源存档的指纹须等于槽位的边界快照（错盘）、视角须与请求一致（错方 / 单方视角）、
    时点与事件须是该槽位的、产物须是写在指定位置的真图片（路径替换、非图片）、只含地图窗口（无关窗口）、
    不能是别的时点已登记过的同一张图（旧图冒充）。核不过的不登记，只留待补图记录和原因；
  - 核过的图经 visibility.register_image 登记到 observer/<viewer>/images，报告只能引用登记项。

记录存放：observer/captures.json（观察者专用）；渲染时的临时产物放 observer/<viewer>/staging，登记后删除。
本模块不写短报、不管交付与补发。Python 3.6+。

渲染器约定
  request = {key, game_id, branch, source(存档路径), snapshot(其 sha256), clock{turn,sop,first}, event,
             viewer(public|omniscient), view{kind: global|focus, id, region?}, window:'map', out(须写到的 PNG/JPEG 路径)}
  result  = {file(=out), source_sha256, viewer, clock, event, view(=view.id), window:'map', extras?:[...],
             renderer?:{name, version}}
"""
import hashlib
import json
import os
import re
import struct
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for extra in (str(ROOT), str(ROOT / 'session')):
    if extra not in sys.path:
        sys.path.append(extra)

from roles import entry, reporting, visibility   # noqa: E402
from roles.state import RoleError                # noqa: E402

CAPTURES = 'ocs.observer.captures/1'
MAX_FOCUS = 3
NO_RENDERER = '没有注入存档渲染器（可用 vassal/board_image.renderer，须本机有 VASSAL 引擎和模组）；图待补'
PNG = b'\x89PNG\r\n\x1a\n'
JPEG = b'\xff\xd8\xff'

_default = [None]       # 宿主注入的默认渲染器


def fail(code, why):
    raise RoleError(why, code)


def check(ok, code, why):
    if not ok:
        fail(code, why)


def use_renderer(fn):
    """宿主注入默认渲染器（None 表示撤掉）。返回之前的那个。"""
    check(fn is None or callable(fn), 'bad_renderer', '渲染器须可调用')
    old, _default[0] = _default[0], fn
    return old


def default_renderer():
    """当前默认渲染器；没有注入时为 None（现成实现见 vassal/board_image.renderer，须宿主注入）。"""
    return _default[0]


# 存放 -----------------------------------------------------------------------
def store_file(project):
    return visibility.base(project) / 'captures.json'


def read_store(project):
    f = store_file(project)
    if not f.is_file():
        return dict(schema=CAPTURES, captures={})
    data = json.loads(f.read_text('utf8'))
    check(data.get('schema') == CAPTURES, 'bad_store', '截图记录格式不符：' + str(f))
    return data


def staging(project, viewer):
    return visibility.base(project) / viewer / 'staging'


# 槽位与视角 -----------------------------------------------------------------
def slot_of(project, key):
    s = reporting.find_slot(project, key)
    check(s is not None, 'no_slot', '没有这个已取证的报告槽位：{}。截图只按历史边界取，不凭当前盘面'.format(key))
    return s


def pick_viewer(project, viewer):
    v = visibility.view(project)
    viewer = viewer or v['mode']
    check(viewer in visibility.AUDIENCES, 'side_view', '报告用图只能是公开视角或玩家授权的全知视角，单方视角的图不收')
    if viewer == 'omniscient':
        visibility.need_omniscient(project)
    return viewer, v


def plan(focus=()):
    """要出的图：先全局，再各重点方向。focus 为 [{id, region?}]（region 原样交给渲染器）。"""
    views = [dict(kind='global', id='global')]
    seen = {'global'}
    for f in list(focus or ())[:MAX_FOCUS]:
        check(isinstance(f, dict) and isinstance(f.get('id'), str) and f['id'].strip(), 'bad_focus',
              '重点方向须为 {id, region?}')
        fid = 'focus-' + re.sub(r'[^0-9A-Za-z_.-]+', '_', f['id'].strip())
        check(fid not in seen, 'bad_focus', '重点方向重复：' + f['id'])
        seen.add(fid)
        views.append(dict(kind='focus', id=fid, region=f.get('region'), name=f['id']))
    return views


def basis(slot):
    """无图时报告可用的有依据的文字：只取槽位里已取证的内容。"""
    return dict(key=slot['key'], game_turn=slot['game_turn'], player_turn=slot['player_turn'], side=slot['side'],
                clock=slot['clock'], snapshot=slot['snapshot'], event=slot['event_id'], events=slot['events'])


# 产物核验 -------------------------------------------------------------------
def image_kind(f):
    """('png'|'jpeg', 宽, 高)；不是可识别的图片返回 None。"""
    head = Path(f).read_bytes()[:32]
    if head.startswith(PNG) and head[12:16] == b'IHDR':
        w, h = struct.unpack('>II', head[16:24])
        return ('png', w, h) if w and h else None
    if head.startswith(JPEG):
        return ('jpeg', None, None)
    return None


def same_clock(a, b):
    a, b = a or {}, b or {}
    return all(a.get(k) == b.get(k) for k in ('turn', 'sop', 'first'))


def verify(project, req, result, slot):
    """核对一份渲染结果。通过返回 (path, kind)；否则抛 RoleError（code 即待补原因）。"""
    check(isinstance(result, dict), 'bad_result', '渲染器须返回对象')
    out = Path(req['out'])
    got = Path(str(result.get('file') or ''))
    check(str(got) and got.resolve() == out.resolve(), 'path_substituted',
          '渲染结果指向 {}，不是这次请求写出的 {}：不收别处的文件冒充截图'.format(got, out))
    check(out.is_file() and not out.is_symlink(), 'missing_image', '渲染器没有在指定位置写出图片：' + str(out))
    kind = image_kind(out)
    check(kind is not None, 'not_image', '产物不是 PNG/JPEG 图片：' + str(out))
    check(result.get('source_sha256') == slot['snapshot'], 'wrong_board',
          '图片来源盘面 {} 不是槽位的边界快照 {}'.format(result.get('source_sha256'), slot['snapshot']))
    check(result.get('viewer') == req['viewer'], 'wrong_viewer',
          '图片视角是 {}，请求的是 {}：单方视角或别的视角不能冒充'.format(result.get('viewer'), req['viewer']))
    check(same_clock(result.get('clock'), slot['clock']), 'wrong_time',
          '图片时点 {} 不是槽位的 {}'.format(result.get('clock'), slot['clock']))
    check(result.get('event') == slot['event_id'], 'wrong_event',
          '图片绑定事件 {} 不是槽位的 {}'.format(result.get('event'), slot['event_id']))
    check(result.get('view') == req['view']['id'], 'wrong_view',
          '图片是 {}，请求的是 {}'.format(result.get('view'), req['view']['id']))
    check(result.get('window') == 'map' and not result.get('extras'), 'unrelated_window',
          '图片含地图以外的窗口或面板（{}）：须只截地图'.format(result.get('extras') or result.get('window')))
    digest = visibility.sha(out)
    for aud in visibility.AUDIENCES:
        for i in visibility.image_index(project, aud)['images']:
            check(i['sha256'] != digest or (i['event'] == slot['event_id'] and same_clock(i['clock'], slot['clock'])),
                  'stale_image', '这张图已按 {} / {} 登记过：不能拿别的时点的图冒充'.format(i['clock'], i['event']))
    return out, kind


# 出图 -----------------------------------------------------------------------
def request(project, slot, source, viewer, view):
    d = staging(project, viewer)
    d.mkdir(parents=True, exist_ok=True)
    out = d / '{}-{}.png'.format('-'.join(slot['key'].split('/')[1:]), view['id'])
    if out.exists() or out.is_symlink():
        out.unlink()                   # 不让上次留下的文件冒充这次的产物
    return dict(key=slot['key'], game_id=slot['game_id'], branch=slot['branch'], source=str(Path(source).resolve()),
                snapshot=slot['snapshot'], clock=dict(slot['clock']), event=slot['event_id'], viewer=viewer,
                view=dict(view), window='map', out=str(out))


def shoot(project, slot, source, viewer, view, renderer):
    """出一张图。返回该图的记录：status 为 done（已登记）或 pending（带 code、reason）。"""
    rec = dict(view=view, viewer=viewer, status='pending')
    if renderer is None:
        return dict(rec, code='no_renderer', reason=NO_RENDERER)
    src = Path(source) if source else None
    if src is None or not src.is_file():
        return dict(rec, code='no_source', reason='没有边界快照对应的存档文件：{}'.format(source))
    if visibility.sha(src) != slot['snapshot']:
        return dict(rec, code='wrong_board', reason='给出的存档 {} 不是槽位的边界快照 {}'.format(src.name, slot['snapshot']))
    req = request(project, slot, src, viewer, view)
    try:
        result = renderer(req)
        out, kind = verify(project, req, result, slot)
        check(visibility.sha(src) == slot['snapshot'], 'wrong_board', '渲染期间存档被改动')
        img = visibility.register_image(project, out, viewer, slot['clock'], slot['event_id'])
    except RoleError as e:
        return dict(rec, code=e.code, reason=str(e))
    except Exception as e:             # 渲染器自身出错：留待补图，不中断报告
        return dict(rec, code='render_failed', reason='{}: {}'.format(type(e).__name__, e))
    finally:
        o = Path(req['out'])
        if o.exists():
            o.unlink()
    return dict(rec, status='done', image=img, format=kind[0], size=list(kind[1:]),
                renderer=(result.get('renderer') if isinstance(result, dict) else None))


def save_shot(project, key, viewer, rec, generation):
    data = read_store(project)
    shots = data['captures'].setdefault(key, {}).setdefault(viewer, {})
    old = shots.get(rec['view']['id']) or {}
    rec = dict(rec, generation=generation, at=entry.now(),
               attempts=(old.get('attempts') or []) + [dict(at=entry.now(), status=rec['status'], code=rec.get('code'))])
    shots[rec['view']['id']] = rec
    visibility.write_json(store_file(project), data)
    return rec


def summary(project, key, viewer, slot):
    shots = list((read_store(project)['captures'].get(key) or {}).get(viewer, {}).values())
    live = {i['file'] for i in usable(project, viewer)}
    done = [s for s in shots if s['status'] == 'done' and s['image']['file'] in live]
    wait = [s for s in shots if s not in done]
    order = lambda s: (s['view']['kind'] != 'global', s['view']['id'])
    return dict(key=key, viewer=viewer, status='done' if not wait else 'partial' if done else 'pending',
                images=[s['image'] for s in sorted(done, key=order)],
                pending=[dict(view=s['view']['id'], code=s.get('code') or 'stale', reason=s.get('reason') or
                              '图已失效（视角代次已变），须重拍') for s in sorted(wait, key=order)],
                basis=basis(slot))


def usable(project, viewer):
    try:
        return visibility.usable_images(project, viewer)
    except RoleError as e:
        if e.code == 'not_omniscient':
            return []
        raise


def capture(project, key, source=None, renderer=None, viewer=None, focus=()):
    """为一个已取证的槽位出图：全局图加各重点方向局部图。

    source：该槽位边界快照对应的存档文件（sha256 须等于 slot.snapshot）；renderer 不给时用 use_renderer 注入的，
    都没有就全部记为待补图（no_renderer）。已登记且仍可用的图不重拍。
    返回 {key, viewer, status: done|partial|pending, images:[登记项], pending:[{view, code, reason}], basis}。"""
    slot = slot_of(project, key)
    viewer, v = pick_viewer(project, viewer)
    renderer = renderer or default_renderer()
    live = {i['file'] for i in usable(project, viewer)}
    have = (read_store(project)['captures'].get(key) or {}).get(viewer, {})
    for view in plan(focus):
        old = have.get(view['id'])
        if old and old['status'] == 'done' and old['image']['file'] in live:
            continue
        save_shot(project, key, viewer, shoot(project, slot, source, viewer, view, renderer), v['generation'])
    return summary(project, key, viewer, slot)


def retake(project, key, source, renderer=None, viewer=None):
    """补拍：只重出该槽位待补或已失效的图，沿用原来的视图清单；不新建、不改写报告。"""
    slot = slot_of(project, key)
    viewer, v = pick_viewer(project, viewer)
    have = (read_store(project)['captures'].get(key) or {}).get(viewer)
    check(have, 'no_capture', '{} 在 {} 视角下没有出图记录：先 capture'.format(key, viewer))
    renderer = renderer or default_renderer()
    live = {i['file'] for i in usable(project, viewer)}
    for vid, old in sorted(have.items()):
        if old['status'] == 'done' and old['image']['file'] in live:
            continue
        save_shot(project, key, viewer, shoot(project, slot, source, viewer, old['view'], renderer), v['generation'])
    return summary(project, key, viewer, slot)


def status_of(project, key, viewer=None):
    """某槽位当前的出图情况（不出图）。"""
    slot = slot_of(project, key)
    viewer = viewer or visibility.view(project)['mode']
    return summary(project, key, viewer, slot)


def pending(project, viewer=None):
    """全部待补图：[{key, viewer, view, code, reason}]。viewer 不给时列出两种视角。"""
    out = []
    for key, by in sorted(read_store(project)['captures'].items()):
        for aud in sorted(by):
            if viewer not in (None, aud):
                continue
            slot = slot_of(project, key)
            out += [dict(p, key=key, viewer=aud) for p in summary(project, key, aud, slot)['pending']]
    return out


def notes(project, key, viewer=None):
    """给报告用的待补图说明（每张一句）。"""
    return ['{}（{}）：{}'.format(p['view'], p['code'], p['reason']) for p in status_of(project, key, viewer)['pending']]
