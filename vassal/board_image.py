"""按存档出棋盘图：图板、格网和算子都由 VASSAL 自己画成 PNG，不经屏幕、不截窗口。

只经 native.call() 启动离屏的 VASSAL 进程（原生指令 image），不改存档、不写模组。
两种用法：
  export(source, out, ...)      直接出一张图，返回 {file, map, size, region, pieces, masked, source_sha256}
  renderer(mod=..., engine=...) 得到 roles/capture.py 约定的渲染器 renderer(request) -> result，
                                宿主用 capture.use_renderer(board_image.renderer(...)) 注入

视角：进程不持任何一方，模组里对旁观者隐藏或遮盖的算子按模组自己的规则画（遮盖面或不画）。
所以这张图天然是公开视角；只有盘面上没有任何被隐藏/遮盖的算子时，它才同时算全知视角——
有的话全知请求会被拒（masked_pieces），不拿公开图冒充。

局部图的区域（request.view.region 或 export 的 region）：
  None                         整幅
  [x, y, w, h] 或 {x, y, w, h}  图板坐标的矩形
  {at: 格号或区域名, radius: 像素}  以模组自己认的那个位置为中心
Python 3.6+。
"""
import hashlib
import os
from pathlib import Path

import native

NAME = 'vassal-native-image'
LIMIT = 2400            # 全局图长边上限（像素）
FOCUS_LIMIT = 1600      # 局部图长边上限
RADIUS = 700            # 局部图只给了位置时的默认半径（图板像素）


def require(ok, why):
    if not ok:
        raise ValueError(why)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def region_text(region):
    """区域写成原生指令的参数。"""
    if region is None:
        return ''
    if isinstance(region, dict) and 'at' in region:
        at, rad = region['at'], region.get('radius', RADIUS)
        require(isinstance(at, str) and at.strip() and ',' not in at and isinstance(rad, int) and rad > 0,
                'region must be {at: name, radius: pixels}')
        return '@{},{}'.format(at.strip(), rad)
    if isinstance(region, dict):
        region = [region.get(k) for k in ('x', 'y', 'w', 'h')]
    require(isinstance(region, (list, tuple)) and len(region) == 4 and all(isinstance(v, int) for v in region)
            and region[2] > 0 and region[3] > 0, 'region must be [x, y, w, h], {x, y, w, h} or {at, radius}')
    return ','.join(str(v) for v in region)


def export(source, out, board=None, limit=LIMIT, region=None, mod=None, engine=None):
    """把存档 source 的一张图板画到 out（须是尚不存在的绝对路径）。board 省略时取算子最多的图板。"""
    source, out = Path(source).resolve(), Path(out).resolve()
    require(source.is_file(), 'no such save: ' + str(source))
    require(not out.exists(), 'image target already exists: ' + str(out))
    require(isinstance(limit, int) and 64 <= limit <= 8192, 'limit must be 64..8192')
    out.parent.mkdir(parents=True, exist_ok=True)
    before = sha(source)
    events = native.call(engine or native.ENGINE, mod or native.MOD, source,
                         [['image', board or '', str(out), limit, region_text(region)]])
    got = [e for e in events if e[0] == 'IMAGE']
    require(len(got) == 1 and out.is_file(), 'the engine wrote no image')
    require(sha(source) == before, 'the save changed while rendering')
    _, name, _, w, h, rect, pieces, masked = got[0]
    return dict(file=str(out), map=name, size=[int(w), int(h)], region=[int(v) for v in rect.split(',')],
                pieces=int(pieces), masked=int(masked), source_sha256=before)


def boards(source, mod=None, engine=None):
    """存档里的各图板：[{name, size, pieces}]，算子多的在前。"""
    events = native.call(engine or native.ENGINE, mod or native.MOD, Path(source).resolve(), [['maps']])
    rows = [dict(name=e[1], size=[int(e[2]), int(e[3])], pieces=int(e[4])) for e in events if e[0] == 'MAP']
    return sorted(rows, key=lambda r: -r['pieces'])


def renderer(mod=None, engine=None, board=None, limit=LIMIT, focus_limit=FOCUS_LIMIT):
    """roles/capture.py 约定的渲染器。mod、engine 由启动成果给出（省略时用本机默认）；board 是主图板名
    （省略时取算子最多的图板）。"""
    eng = Path(engine or native.ENGINE)
    version = native.engine_version(eng)

    def render(request):
        view = request['view']
        focus = view.get('kind') == 'focus'
        region = view.get('region')
        require(not focus or region is not None, 'a focus view needs a region')
        got = export(request['source'], request['out'], board, focus_limit if focus else limit,
                     region if focus else None, mod, eng)
        if request['viewer'] != 'public' and got['masked']:
            os.remove(got['file'])
            raise ValueError('masked_pieces: {} of {} pieces are hidden or masked for a bystander; '
                             'this picture is the public view only'.format(got['masked'], got['pieces']))
        return dict(file=got['file'], source_sha256=got['source_sha256'], viewer=request['viewer'],
                    clock=request['clock'], event=request['event'], view=view['id'], window='map',
                    renderer=dict(name=NAME, version=version, map=got['map'], size=got['size'],
                                  region=got['region'], pieces=got['pieces'], masked=got['masked']))
    return render
