"""从模组自带的到达表抽取逐项到达日，写成数据包的扩展表 extensions/arrivals.json。可重跑，不联网，不改模组和数据包清单。

  python -B -m startup.arrivals_scan --module 模组.vmod --setup "CB 7.1 + 7.2.vsav" --pack 数据包目录 [--check]

到达表是模组里的图（每月一张），预置初设把算子摆在各自条目旁边。抽取只用三样东西，互相核对：
  日期   图上“数字加长横”的行标。个数须等于该月的回合日数，且一位数、两位数的宽窄次序相符，两样都对才认；
         单独读出数字的，读数也须相同。对不上的月份整月不要
  条目   Windows 自带文字识别（Windows.Media.Ocr，en-US）读出的原文，按空行分段。识别会有错字，原文照存，不改正
  算子   预置初设里摆在该段旁边的算子编号和名称。名称里的番号或名字须在该段原文里找得到，找不到的不进到达项，列在 unresolved

不做的：入场格（要看控制权、铁路连通和地图边缘）、撤回和换装对应哪枚算子、一般条件是否成立。这些只存原文。
--check 重新抽取并与已有文件比较，不写文件。需要 Windows、Pillow、numpy。
"""
import argparse
import difflib
import hashlib
import io
import json
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))

from startup import scan                    # noqa: E402
from startup.scan import StartupError, need  # noqa: E402

SCHEMA = 'ocs-pack-extension/arrivals/1'
VERSION = '1.0.0'
SCALE = 2
MONTHS = ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec')
OCR = r'''param([string]$list,[string]$out)
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]|Out-Null
[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics,ContentType=WindowsRuntime]|Out-Null
[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime]|Out-Null
[Windows.Globalization.Language,Windows.Globalization,ContentType=WindowsRuntime]|Out-Null
$as=([System.WindowsRuntimeSystemExtensions].GetMethods()|?{$_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'})[0]
function Wait-Op($op,$t){$k=$as.MakeGenericMethod($t).Invoke($null,@($op));try{$k.Wait()}catch{throw $_.Exception.InnerException.InnerException.ToString()};$k.Result}
$eng=[Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage((New-Object Windows.Globalization.Language 'en-US'))
if($null -eq $eng){throw 'no en-US OCR'}
$all=@()
foreach($p in [IO.File]::ReadAllLines($list)){
 $f=Wait-Op ([Windows.Storage.StorageFile]::GetFileFromPathAsync($p)) ([Windows.Storage.StorageFile])
 $s=Wait-Op ($f.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
 $d=Wait-Op ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($s)) ([Windows.Graphics.Imaging.BitmapDecoder])
 $b=Wait-Op ($d.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
 $r=Wait-Op ($eng.RecognizeAsync($b)) ([Windows.Media.Ocr.OcrResult])
 $lines=@(foreach($l in $r.Lines){ ,@(foreach($w in $l.Words){ ,@($w.Text,[int]$w.BoundingRect.X,[int]$w.BoundingRect.Y,[int]$w.BoundingRect.Width,[int]$w.BoundingRect.Height) }) })
 $all+=@{lines=$lines}
 $s.Dispose()
}
[IO.File]::WriteAllText($out,(ConvertTo-Json -InputObject $all -Depth 6 -Compress),(New-Object Text.UTF8Encoding $false))
'''


def ocr(images):
    """[PIL 图] → 每张图的词 [[文字, x, y, 宽, 高], …]，按识别出的行分组。"""
    with tempfile.TemporaryDirectory() as d:
        d = Path(d).resolve()
        names = []
        for n, im in enumerate(images):
            im.convert('RGB').save(str(d / '{}.png'.format(n)))
            names.append(str(d / '{}.png'.format(n)))
        (d / 'list.txt').write_text('\n'.join(names), 'utf8')
        (d / 'ocr.ps1').write_text(OCR, 'ascii')
        p = subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(d / 'ocr.ps1'),
                            str(d / 'list.txt'), str(d / 'out.json')], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        need(p.returncode == 0 and (d / 'out.json').is_file(), '文字识别失败：' + p.stdout.decode('utf8', 'replace')[:400])
        got = json.loads((d / 'out.json').read_text('utf8'))
    # PowerShell 会把只有一个元素的数组展开成元素本身
    out = []
    for x in got if isinstance(got, list) else [got]:
        lines = x['lines'] or []
        if lines and isinstance(lines[0], str):
            lines = [[lines]]
        out.append([[ln] if isinstance(ln[0], str) else ln for ln in lines])
    return out


# 版面 ------------------------------------------------------------------------

def _runs(on):
    out, start = [], None
    for i, v in enumerate(list(on) + [False]):
        if v and start is None:
            start = i
        elif not v and start is not None:
            out.append((start, i))
            start = None
    return out


def columns(ink):
    """两栏之间的空白带。先看全幅；上方是通栏说明的图再只看下半幅。单栏图只返回一栏。"""
    h, w = ink.shape
    if w < 900:
        return [(0, w)]
    for top in (0, h // 2):
        empty = ~ink[top:, :].any(0)
        a, b = max(_runs(empty[int(w * .4):int(w * .6)]), key=lambda r: r[1] - r[0], default=(0, 0))
        if b - a >= 20:
            break
    need(20 <= b - a < w * .15, '分不出两栏')
    mid = int(w * .4) + (a + b) // 2
    return [(0, mid), (mid, w)]


def labels(ink, x0, x1):
    """一栏里的日期行标 [(上, 下, 左, 右, 数字右缘)]：靠左、很短、以长横结尾的单独一行。"""
    part = ink[:, x0:x1]
    cols = [i for i, v in enumerate(part.any(0)) if v]
    if not cols:
        return []
    left, out = cols[0], []
    for a, b in _runs(part.any(1)):
        row = part[a:b]
        xs = [i for i, v in enumerate(row.any(0)) if v]
        if b - a < 9 or b - a > 24 or xs[0] > left + 62 or xs[-1] - xs[0] > 66:
            continue
        dash = xs[-1]
        while dash > xs[0] and 0 < row[:, dash].sum() <= 4:
            dash -= 1
        if xs[-1] - dash < 14:
            continue
        rows = [i for i, v in enumerate(row[:, dash + 1:xs[-1] + 1].any(1)) if v]
        if rows[-1] - rows[0] <= 4:
            out.append((a, b, x0 + xs[0], x0 + xs[-1], x0 + dash))
    return out


def turn_days(weather, month):
    """该月的回合日，取自数据包天气表的日期轨。"""
    return sorted(d for d in weather['turn_days'] if d not in weather['track']['skip'].get(str(month), []))


def dated(marks, days, read):
    """行标 → 日。个数、宽窄次序、读出的数字都要相符，不符时返回 (None, 原因)。"""
    if len(marks) != len(days):
        return None, '行标 {} 个，该月应有 {} 个回合日'.format(len(marks), len(days))
    widths = [m[4] - m[2] for m in marks]
    short = [w for w, d in zip(widths, days) if d < 10]
    long = [w for w, d in zip(widths, days) if d >= 10]
    if short and long and max(short) >= min(long):
        return None, '行标的位数次序与回合日不符'
    for m, d in zip(marks, days):
        if read.get(m) not in (None, d):
            return None, '行标读作 {}，按次序应为 {}'.format(read[m], d)
    return list(days), None


# 条目 ------------------------------------------------------------------------

def heading(text):
    m = re.match(r'([A-Z][A-Za-z]{2,8})\.? (19\d\d)\b', text)
    return (MONTHS.index(m.group(1)[:3].lower()) + 1, int(m.group(2))) if m and m.group(1)[:3].lower() in MONTHS else None


SETS = r'(?:GBII|EatG|CB|Case Blue|Any)'


def titled(name):
    """图名里写的年月，如 “Axis OOA Nov-Dec 1941” → [(11, 1941), (12, 1941)]。"""
    m = re.search(r'([A-Z][a-z]+(?:-[A-Z][a-z]+)?) (19\d\d)$', name)
    return [(MONTHS.index(w[:3].lower()) + 1, int(m.group(2))) for w in m.group(1).split('-')] if m else []


def kind_of(text):
    """条目的种类和适用图组，只看冒号前的抬头。返回 (种类, 图组, 入场说明)。"""
    t = re.sub(r'^GB(?:11|1I|I1|H|Il|lI|ll)\b', 'GBII', text)
    head = re.split(r':', t, 1)[0] if ':' in t[:90] else t[:60]
    sets = re.findall(r'GBII|EatG|CB|Case Blue|Any', re.split(r'[—–-]', head)[0])
    sets = ['CB' if s == 'Case Blue' else s for s in sets]
    if re.match(r'(?:.{0,3})Transfer', head):
        return 'transfer', [], None
    for word, kind in (('Exchange', 'exchange'), ('Remove', 'remove'), ('Add to', 'emergency_pool'),
                       ('not already', 'conditional'), ('Release', 'conditional'), ('Option', 'optional'), ('Avail', 'available')):
        if word in head or word in t[:60] and kind in ('conditional', 'available'):
            return kind, sets, None
    m = re.search(r'\S+ (?:or adjacent to )?[Aa]ny \w+ HQ.*', head)     # “At any German HQ in Trace Supply”
    if m:
        return 'arrival', sets, m.group(0)
    if re.match(SETS + r'(?: or ' + SETS + r')?\s*[:.]', t):
        return 'arrival', sets, None
    if re.match(r'Remove', t):
        return 'remove', [], None
    return 'other', sets, None


def compact(s):
    return re.sub(r'[^a-z0-9]', '', s.lower().replace('ü', 'u').translate(str.maketrans('li|o', '1110')))


NATION = {'ge', 'rum', 'ital', 'hun', 'slv', 'sv', 'croat', 'axis', 'allied', 'soviet', 'fr', 'sp'}
# 兵种和编制词：单凭它们认不出是哪一枚。司令部在表上写作 HQ
GENERIC = {'div', 'corps', 'rgt', 'bde', 'bn', 'inf', 'cav', 'army', 'mot', 'arty', 'tank', 'tk', 'sec', 'grp', 'id', 'rd'}
ALIAS = {'supply': ('sps',), 'truck': ('truck',), 'wagon': ('wagon',), 'jager': ('jg',), 'volunteer': ('lvf',),
         'moscow': ('mos',), 'ital': ('it',), 'katyusha': ('katy',), 'composite': ('comp',)}
STRENGTH = r'\(?\d+\)?(?:-\w{1,2})+(?![\w)])'


def _tokens(text):
    words = [compact(w) for w in re.split(r'[\s,;:()]+', text) if compact(w)]
    return set(words) | {a + b for a, b in zip(words, words[1:])}


def designators(text):
    """原文里的番号：去掉 20-4-3 这类战力值之后的数字。"""
    return {str(int(n)) for n in re.findall(r'\d+', re.sub(r'(?<=\d)[lI]|[lI](?=\d)', '1', re.sub(STRENGTH, ' ', text)))}


def names_in(name, text):
    """算子名是否见于条目原文。飞机须整个机型相同；有番号的须番号都在；再没有的比专名。返回依据或 None。"""
    body = [w for w in re.sub(r'\(\d+-step\)|\([IV]+\)', '', name).split() if w.lower() not in NATION]
    model = [w for w in body if re.match(r'[A-Za-z]+\.\d', w)]
    if model:
        return 'model' if compact(model[0]) in _tokens(text) else None
    numbers = {str(int(n)) for n in re.findall(r'\d+', ' '.join(body))}
    if numbers and numbers <= designators(text):
        return 'number'
    if numbers and '(' not in name:
        return None
    words = [w.lower() for w in re.findall(r'[A-Za-zü]+', text)]
    proper = [x.lower() for b in body for x in re.findall(r'[A-Za-zü]+', b) if x.lower() not in GENERIC and len(x) > 1]
    if numbers:                                              # 番号不在表上、括号里另有专名的，如 3 Alp Div (Julia)
        proper = [x.lower() for x in re.findall(r'\(([A-Za-z]{4,})\)', name)]
    for w in proper:
        if any(difflib.get_close_matches(k, words, 1, .8) for k in ALIAS.get(w, ()) + (w,)):
            return 'word'
    if not proper and body:                                  # 没有番号也没有专名（炮兵群等）：每个兵种词都在
        nation = [w for w in name.split() if w.lower() in NATION - {'ge', 'sv'}]
        if all(any(difflib.get_close_matches(x, words, 1, .7) for x in ALIAS.get(k.lower(), ()) + (k.lower(),)) or k.lower() in ('corps', 'army') and 'hq' in words
               for k in body + nation):
            return 'type'
    return None


def sheet(ink, lines, pieces, weather, read_label, months):
    """一张到达表 → (条目, 对不上的算子, 不能用的月份)。lines 是识别出的 (x, y, 下, 文字)，months 是图名里的年月。"""
    rows, lost, bad = [], [], []
    now, open_months = None, []                              # [(年月, [(行标)], 段落)]
    for x0, x1 in columns(ink):
        marks = labels(ink, x0, x1)
        body = sorted((ln for ln in lines if x0 <= ln[0] < x1), key=lambda ln: ln[1])
        items = [(m[0], 'label', m) for m in marks]
        for x, y, bottom, text in body:
            if any(min(bottom, m[1]) - max(y, m[0]) > 4 and x < m[3] for m in marks):
                continue                                     # 行标本身
            items.append((y, 'month' if heading(text) else 'line', (x, y, bottom, text)))
        para = None
        for y, what, it in sorted(items, key=lambda i: i[0]):
            if what == 'month':
                now, para = dict(at=heading(it[3]), marks=[], paras=[]), None
                open_months.append(now)
            elif now is None:
                continue                                     # 月份标题以前是通用说明
            elif what == 'label':
                now['marks'].append(it)
                para = None
            elif para and it[1] - para['last'] < 45:
                para['last'], para['bottom'] = it[1], max(para['bottom'], it[2])
                para['text'].append((it[0], it[3]))
            else:
                para = dict(top=it[1], last=it[1], bottom=it[2], col=(x0, x1), text=[(it[0], it[3])],
                            mark=len(now['marks']) - 1)
                now['paras'].append(para)
    bad += [dict(year=y, month=k, reason='没有认出这个月的标题') for k, y in months if (k, y) not in [m['at'] for m in open_months]]
    for m in open_months:
        month, year = m['at']
        if m['at'] not in months:
            bad.append(dict(year=year, month=month, reason='标题的年月与图名不同'))
            continue
        days, why = dated(m['marks'], turn_days(weather, month), {k: read_label(k) for k in m['marks']})
        if days is None:
            bad.append(dict(year=year, month=month, reason=why))
        for p in m['paras']:
            if p['mark'] < 0:
                continue                                     # 标题下的“历史重点”一行
            text = ' '.join(t for _, t in p['text'])
            kind, sets, entry = kind_of(text)
            rows.append(dict(date=dict(year=year, month=month, day=days[p['mark']]) if days else None, kind=kind, sets=sets,
                             text=text, at=[p['col'][0], p['top'], p['col'][1], p['bottom']], units=[],
                             **(dict(entry=entry) if entry else {})))
    for u in sorted(pieces, key=lambda u: (u['name'], u['id'])):
        near = [(max(r['at'][1] - u['y'], u['y'] - r['at'][3], 0), n) for n, r in enumerate(rows)
                if r['at'][0] <= u['x'] < r['at'][2]]
        gap, n = min(near) if near else (999, None)
        how = names_in(u['name'], rows[n]['text']) if gap <= 30 else None
        # 摆放时压到相邻一段的，按原文归位；归得出且唯一才算
        if how is None:
            other = [k for g, k in sorted(near) if g <= 90 and names_in(u['name'], rows[k]['text'])]
            if len(other) == 1:
                n, how = other[0], names_in(u['name'], rows[other[0]]['text']) + '+moved'
        if how is None or rows[n]['date'] is None:
            lost.append(dict(id=u['id'], name=u['name'], x=u['x'], y=u['y'],
                             reason='日期没有认出' if how else '旁边的条目原文里找不到它的番号或名字'))
            continue
        rows[n]['units'].append(dict(id=u['id'], name=u['name'], by=how))
    for r in rows:                                           # 反向核对：原文括号里有、旁边却没有算子的番号
        if r['kind'] == 'arrival':
            text = ' '.join(re.findall(r'\(([^()]*)\)', re.sub(STRENGTH, ' ', r['text'])))
            roman = any(re.search(r'\b[IV]+\b', u['name']) for u in r['units'])     # 罗马数字常被读成 1、11、111
            left = designators(text) - ({'1', '11', '111'} if roman else set())
            left = sorted(left - {str(int(n)) for u in r['units'] for n in re.findall(r'\d+', u['name'])}, key=int)
            left += short_of(r['text'], [u['name'] for u in r['units']]) + re.findall(r'\(if avail[^)]*\)', r['text'])
            if left:
                r['unmatched'] = left
    return [x for r in rows for x in split_available(r)], lost, bad


def short_of(text, names):
    """原文写了几架、旁边却没有那么多的机型，如 “2x Yak.7b”。机型读错字时也会列出，由人看原文。"""
    have, want = {}, {}
    for n in names:
        k = next((compact(w) for w in n.split() if re.match(r'[A-Za-z]+\.\d', w)), None)
        have[k] = have.get(k, 0) + 1
    for part in re.split(r',(?![^(]*\))', text):
        m = re.search(r'(?:(\d+)[xXK] )?([A-Z][A-Za-z]{0,3} ?\. ?\d+\w*)', part)
        if m:
            k = compact(m.group(2))
            want[k] = want.get(k, 0) + int(m.group(1) or 1)
    return sorted('{} x{}'.format(k, n - have.get(k, 0)) for k, n in want.items() if have.get(k, 0) < n)


def split_available(row):
    """“54 坦克旅, 7x Separate Ski Battalions Available”：后半句是可供组建，不是到达。拆成另一条 available。"""
    m = re.search(r'(?:^|, )(\d+[xX] [^,]*?) Available', row['text'])
    if row['kind'] != 'arrival' or not m:
        return [row]
    pool = [u for u in row['units'] if names_in(u['name'], m.group(1))]
    rest = [u for u in row['units'] if u not in pool]
    out = [dict(row, kind='available', units=pool)]
    return ([dict(row, units=rest)] if rest else []) + out


# 整套 ------------------------------------------------------------------------

def member(module, name):
    with zipfile.ZipFile(str(module)) as z:
        need(name in z.namelist(), '模组里没有 ' + name)
        return z.read(name)


def extract(module, setup, pack):
    """返回扩展表正文。setup 是模组里的预置初设文件名。"""
    import numpy
    from PIL import Image
    pack = Path(pack).resolve()
    load = lambda n: json.loads((pack / n).read_text('utf-8-sig'))
    manifest, weather, calendar = load('pack.json'), load('weather.json'), load('calendar.json')
    meta = scan.module_meta(module)
    need((meta['name'], meta['version']) == (manifest['module']['name'], manifest['module']['version']), '模组与数据包不是同一版本')
    raw = member(module, setup)
    with tempfile.TemporaryDirectory() as d:
        save = Path(d) / 'setup.vsav'
        save.write_bytes(raw)
        pieces, layout = scan.save_pieces(str(save)), scan.save_layout(str(save))
    boards = sorted(b[0] for b in layout.get(manifest['maps']['main'], []))
    need(boards == sorted(b[0] for b in manifest['grid']['layout'][manifest['maps']['main']]),
         '这个初设没有用全各套图，表上的 transfer 条目不能略去，本工具不适用：' + '、'.join(boards))
    charts = {m['name']: [b['image'] for b in m['boards'] if b['image']] for m in scan.maps(scan.tree(module))}
    sheets, images = [], []
    for name in sorted({p['map'] for p in pieces if p['map']}):
        for rule in calendar['arrival_maps']:
            hit = re.match(rule['pattern'], name)
            if hit and len(charts.get(name, [])) == 1:
                data = member(module, 'images/' + charts[name][0])
                sheets.append(dict(map=name, side=rule['side'][hit.group(1)], image=charts[name][0],
                                   image_sha256=hashlib.sha256(data).hexdigest()))
                images.append(Image.open(io.BytesIO(data)).convert('L'))
    need(sheets, '这个初设的到达表上没有算子')
    big = [im.resize((im.width * SCALE, im.height * SCALE), Image.LANCZOS) for im in images]
    inks = [numpy.array(im) < 140 for im in images]
    texts = ocr(big)
    # 行标逐个放大另读一遍；读不出的留空，由个数和宽窄次序把关
    spots, crops = [], []
    for n, ink in enumerate(inks):
        for x0, x1 in columns(ink):
            for m in labels(ink, x0, x1):
                bit = images[n].crop((m[2] - 1, m[0] - 1, m[4] + 2, m[1] + 1))
                bit = bit.resize((bit.width * 4, bit.height * 4), Image.LANCZOS)
                page = Image.new('L', (400, 200), 255)
                page.paste(bit, (150, 60))
                spots.append((n, m))
                crops.append(page)
    digits = {}
    for key, got in zip(spots, ocr(crops)):
        t = ''.join(w[0] for ln in got for w in ln)
        if re.match(r'\d{1,2}$', t):
            digits[key] = int(t)
    out = []
    for n, s in enumerate(sheets):
        lines = []
        for ln in texts[n]:
            x, y = min(w[1] for w in ln) // SCALE, min(w[2] for w in ln) // SCALE
            lines.append((x, y, max(w[2] + w[4] for w in ln) // SCALE, ' '.join(w[0] for w in ln)))
        lines = _join(lines, columns(inks[n]))
        rows, lost, bad = sheet(inks[n], lines, [p for p in pieces if p['map'] == s['map']], weather,
                                lambda m, n=n: digits.get((n, m)), titled(s['map']))
        out.append(dict(s, entries=rows, unresolved=lost, unreadable_months=bad,
                        labels_read=sum(1 for k in digits if k[0] == n), labels=sum(1 for k in spots if k[0] == n)))
    return dict(
        schema=SCHEMA, version=VERSION, pack=dict(id=manifest['id'], version=manifest['version']),
        module=dict(meta, sha256=scan.sha(module)), setup=dict(file=setup, sha256=hashlib.sha256(raw).hexdigest(), boards=boards),
        source=dict(origin='模组内各月到达表底图（sheets[].image）与预置初设里摆在表上的算子',
                    method='startup/arrivals_scan.py：行标定日期，Windows.Media.Ocr 读原文，按位置和名称对应算子',
                    verified='逐枚核对算子名见于条目原文'),
        notes=['text 是文字识别的原样输出，会有错字，不能当作校勘过的条文',
               '各表说明 3：几套图都在用时，transfer 条目不执行；只存原文',
               'remove、exchange、emergency_pool、conditional、optional、available 需要人判断对应哪枚算子、条件是否成立，不换算成到达项',
               '入场地点不在表上，按 Case Blue 规则书 1.8（PDF 第 4、5 页）；entry 只在条目自己写明时给出'],
        entry_rule=dict(Axis='cb:1.8a p4-5', Allied='cb:1.8b-c p5'), sheets=out)


def _join(lines, cols):
    """识别把同一行拆成几段的（两端对齐、长横隔开），按行合并。"""
    out = []
    for x0, x1 in cols:
        mine = sorted((ln for ln in lines if x0 <= ln[0] < x1), key=lambda ln: (ln[1], ln[0]))
        done = []
        for ln in mine:
            if done and abs(ln[1] - done[-1][0][1]) < 14 and ln[2] - ln[1] < 40:
                done[-1].append(ln)
            else:
                done.append([ln])
        for g in done:
            g.sort(key=lambda ln: ln[0])
            # 行标与正文分开，不并进正文
            head = [ln for ln in g if re.match(r'\d{1,2} ?[—–_-]?$', ln[3])] if len(g) > 1 else []
            for part in ([head] if head else []) + [[ln for ln in g if ln not in head]]:
                if part:
                    out.append((part[0][0], min(p[1] for p in part), max(p[2] for p in part), ' '.join(p[3] for p in part)))
    return out


def tally(body):
    kinds, units = {}, 0
    for s in body['sheets']:
        for e in s['entries']:
            kinds[e['kind']] = kinds.get(e['kind'], 0) + 1
            units += len(e['units'])
    return dict(sheets=len(body['sheets']), entries=kinds, units=units,
                unresolved=sum(len(s['unresolved']) for s in body['sheets']),
                unreadable_months=sum(len(s['unreadable_months']) for s in body['sheets']))


def main(argv=None):
    p = argparse.ArgumentParser(description='抽取到达表')
    p.add_argument('--module', required=True)
    p.add_argument('--setup', required=True)
    p.add_argument('--pack', required=True)
    p.add_argument('--out')
    p.add_argument('--check', action='store_true')
    a = p.parse_args(argv)
    body = extract(a.module, a.setup, a.pack)
    target = Path(a.out) if a.out else Path(a.pack) / 'extensions' / 'arrivals.json'
    if a.check:
        need(json.loads(target.read_text('utf8')) == body, '重新抽取的结果与 {} 不同'.format(target))
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(body, ensure_ascii=False, indent=1) + '\n', 'utf8')
    return dict(file=str(target), checked=a.check, **tally(body))


if __name__ == '__main__':
    try:
        result = main()
    except (StartupError, OSError, ValueError, KeyError) as e:
        sys.stderr.write(json.dumps(dict(error=str(e)), ensure_ascii=False) + '\n')
        sys.exit(2)
    sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False, indent=1) + '\n').encode('utf8'))
