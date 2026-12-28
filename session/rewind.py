"""对手回档后的差异核对。Python 3.6+，只用标准库。

只读存档。按 VASSAL 存档的通用格式列出算子，不含任何模组的格号、阶段或单位知识。
本工具只给出差异和待复核清单，不替对手解释改动，不向调度器报回任何结果。
"""
import zipfile
from pathlib import Path

import control
import workspace as ws
from workspace import need

ESC, BS = chr(27), chr(92)
SCHEMA = 'ocs-session-rewind/1'


def read_rows(path):
    """解开 VSAV 的 savedGame。格式不认识时报错，不猜。"""
    try:
        with zipfile.ZipFile(str(path)) as z:
            buf = z.read('savedGame')
    except (zipfile.BadZipFile, KeyError, OSError) as e:
        raise ws.SessionError('bad_save', '不是可读的 VASSAL 存档：{}（{}）'.format(path, e))
    need(buf.startswith(b'!VCSK'), 'bad_save', '存档序列化格式不支持：' + str(path))
    raw = bytes.fromhex(buf[5:].decode('ascii'))
    return raw[1:].translate(bytes(i ^ raw[0] for i in range(256))).decode('utf8').split(ESC)


def pieces(rows):
    """算子表：编号 → 名称、位置和整行内容。堆叠行单列。解析不了的行只留内容，不丢。"""
    units, stacks, other = {}, {}, []
    for row in rows:
        if not row.startswith('+/'):
            other.append(row)
            continue
        uid = row.split('/', 2)[1]
        body = row[:-1] if row.endswith(BS) else row
        if body.split('/', 2)[-1].startswith('stack/'):
            stacks[uid] = body
            continue
        name, at = None, None
        try:
            if 'piece;' in body:
                face = body.rsplit('piece;', 1)[1].replace(BS + '/', '\x00').split('/', 1)[0]
                name = face.replace('\x00', '/').split(';')[-1]
            loc = body.split('\t')[-1].split(';')[:3]
            at = [loc[0].replace(BS + '/', '/'), int(loc[1]), int(loc[2])]
        except (IndexError, ValueError):
            pass
        units[uid] = dict(id=uid, name=name, at=at, row=body)
    return units, stacks, other


def diff(old_rows, new_rows, limit=200):
    a, sa, oa = pieces(old_rows)
    b, sb, ob = pieces(new_rows)

    def show(u):
        return dict(id=u['id'], name=u['name'], at=u['at'])
    added = [show(b[k]) for k in sorted(set(b) - set(a))]
    removed = [show(a[k]) for k in sorted(set(a) - set(b))]
    moved, changed = [], []
    for k in sorted(set(a) & set(b)):
        if a[k]['row'] == b[k]['row']:
            continue
        if a[k]['at'] != b[k]['at']:
            moved.append(dict(id=k, name=b[k]['name'], **{'from': a[k]['at'], 'to': b[k]['at']}))
        else:
            changed.append(show(b[k]))
    turn = [r for r in set(oa) ^ set(ob) if r.startswith('TURN')]
    out = dict(pieces=dict(old=len(a), new=len(b)),
               counts=dict(added=len(added), removed=len(removed), moved=len(moved), changed=len(changed),
                           stacks=len({k for k in set(sa) | set(sb) if sa.get(k) != sb.get(k)}),
                           other_rows=len(set(oa) ^ set(ob))),
               turn_track_changed=bool(turn),
               added=added[:limit], removed=removed[:limit], moved=moved[:limit], changed=changed[:limit])
    out['truncated'] = any(out['counts'][k] > limit for k in ('added', 'removed', 'moved', 'changed'))
    return out


def known(root, seat):
    """本方见过的盘面指纹，按先后排列，附能找到的存档文件。"""
    out, seen = [], set()

    def add(digest, label, path=None):
        if not digest:
            return
        if digest in seen:
            for x in out:
                if x['sha256'] == digest and path and not x.get('path'):
                    x['path'] = str(path)
            return
        seen.add(digest)
        out.append(dict(sha256=digest, label=label, path=str(path) if path else None))

    b = seat.sess['bindings'].get('start_vsav')
    if b:
        add(b['sha256'], 'start_vsav', ws.resolve(root, b['path']))
    if seat.p['memory'].is_file():
        try:
            m = control.loop()[1].mem()[0].get(seat.p['memory'])
            for n, r in enumerate(m['batches'], 1):
                add(r['start'], 'batch {} start'.format(n))
                add(r['vsav'], 'batch {} end'.format(n), Path(r['root']) / 'turn.vsav')
        except Exception:
            pass
    for j in seat.sch.journal(10 ** 6):
        body = j['body']
        if isinstance(body, dict) and isinstance(body.get('snapshot'), str):
            add(body['snapshot'], 'scheduler seq {}'.format(j['seq']))
    for r in ws.read_jsonl(seat.p['handoff'] / 'relay.jsonl'):
        for f in r.get('files', []):
            add(f['sha256'], 'relay {}'.format(r['n']), f['path'])
    return out


RELAY = 'ocs-session-relay/1'  # 与 overview.RELAY 相同


def find_packet(root, side, digest):
    """共享目录里发给本方、列出了这份存档的最新一份交接包。没有就返回 None。"""
    shared = ws.common(root)['shared']
    hit = None
    for f in sorted(shared.glob('relay-*.json')) if shared.is_dir() else []:
        try:
            p = ws.read_json(f)
        except ValueError:
            continue
        if isinstance(p, dict) and p.get('to') == side and any(
                isinstance(x, dict) and x.get('sha256') == digest for x in p.get('files') or []):
            hit = (f, p)
    return hit


def source(root, seat, side, returned, digest, clock, current, history, packet=None):
    """交回存档的来源绑定。只用存档自带的 moduledata 和对手交接包，读不出的记为 unknown，不当成相符。

    status：mismatch 表示能证明不是本局本席位的交档；match 表示模组名和交接包都对得上；其余为 unknown。
    """
    out = dict(module='unknown', packet='unknown', problems=[], unknown=[], notes=[])
    bound = (seat.sess['bindings'].get('module') or {}).get('name')
    got = ws.module_info(returned).get('name')
    if bound and got:
        out['module'] = 'match' if bound == got else 'mismatch'
        if bound != got:
            out['problems'].append('存档的模组是「{}」，本局绑定的是「{}」'.format(got, bound))
    else:
        out['unknown'].append('存档或本局绑定缺少模组名，无法核对模组')
    where = None
    if packet is None:
        hit = find_packet(root, side, digest)
        if hit:
            where, packet = hit
    elif not isinstance(packet, dict):
        where = Path(packet).resolve()
        need(where.is_file(), 'missing_file', '找不到交接包：' + str(where))
        try:
            packet = ws.read_json(where)
        except ValueError:
            packet = None
        need(isinstance(packet, dict), 'bad_packet', '交接包不是 JSON 对象：' + str(where))
    if packet is None:
        out['unknown'].append('没有对手交接包，局号、交出方和时点无从核对')
    else:
        out['packet_path'] = str(where) if where else None
        bad = []
        others = [x for x in seat.sess['sides'] if x != side]
        if packet.get('schema') != RELAY:
            bad.append('交接包格式不认识：{}'.format(packet.get('schema')))
        if packet.get('game_id') != seat.sess['game_id']:
            bad.append('交接包属于另一局：{}'.format(packet.get('game_id')))
        if packet.get('to') != side or packet.get('from') not in others:
            bad.append('交接包不是对方交给本方的：{} → {}'.format(packet.get('from'), packet.get('to')))
        if not any(isinstance(x, dict) and x.get('sha256') == digest for x in packet.get('files') or []):
            bad.append('交接包没有列出这份存档')
        pc = packet.get('clock') or {}
        try:
            if (int(pc['turn']), int(pc['sop'])) < (int(clock['turn']), int(clock['sop'])):
                bad.append('交接包时点 T{}/{} 早于本方等待的环节 T{}/{}，是旧档'.format(
                    pc['turn'], pc['sop'], clock['turn'], clock['sop']))
        except (KeyError, TypeError, ValueError):
            out['unknown'].append('交接包没有可读的时点')
        start = packet.get('base_snapshot')
        if start is None:
            out['unknown'].append('交接包没有写起点指纹')
        elif start != digest and start not in history:
            bad.append('交接包的起点不是本方见过的盘面')
        elif start not in (digest, current):
            out['notes'].append('交接包从本方较早的盘面接续')
        out['packet'] = 'mismatch' if bad else 'match'
        out['problems'] += bad
    out['status'] = 'mismatch' if out['problems'] else (
        'match' if out['module'] == 'match' and out['packet'] == 'match' else 'unknown')
    return out


def check(root, side, returned, base=None, branch='main', limit=200, save=True, packet=None):
    """对手交回 returned 后的核对。base 是本方交出去的那份存档，缺省按当前盘面指纹去找。"""
    root = Path(root).resolve()
    returned = Path(returned).resolve()
    need(returned.is_file(), 'missing_file', '找不到交回的存档：' + str(returned))
    with control.Seat(root, side, branch) as seat:
        ws.guard(seat.mode, 'rewind')
        sch = seat.open()
        s, ins = sch.s, sch.s['open']
        new = ws.sha(returned)
        history = known(root, seat)
        hashes = [h['sha256'] for h in history]
        current = s['snapshot']
        if new == current:
            verdict = 'unchanged'
        elif new in hashes:
            verdict = 'rewound'
        else:
            verdict = 'advanced'
        out = dict(schema=SCHEMA, at=ws.now(), identity=ws.identity(seat.sess, side, branch)['key'],
                   returned=dict(path=str(returned), sha256=new), current=current, verdict=verdict,
                   clock=dict(s['clock']), instruction=control.brief(ins), recheck=[])
        if verdict == 'rewound':
            i = hashes.index(new)
            out['rewound_to'] = history[i]['label']
            out['void'] = [h['label'] for h in history[i + 1:]]
            out['recheck'].append('对手回到了较早的盘面。其后的本方批次和已入账事件须逐项确认是否仍然成立：'
                                  + '、'.join(out['void']))
        if verdict == 'advanced':
            out['lineage'] = 'unverified'
            out['recheck'].append('新盘面不在本方记录里。它是否从本方交出的盘面接续，只凭存档无法证明，'
                                  '需执行器回放对手日志核对')
            out['source'] = source(root, seat, side, returned, new, s['clock'], current, hashes, packet)
            out['recheck'] += out['source']['unknown'] + out['source']['notes']
            if out['source']['status'] == 'mismatch':
                verdict = out['verdict'] = 'foreign'
                out.pop('lineage')
                out['recheck'] = ['这份存档不是本局本席位的交档，拒收：' + '；'.join(out['source']['problems'])]
        if base is None:
            found = next((h for h in history if h['sha256'] == current and h.get('path')
                          and Path(h['path']).is_file()), None)
            base = found['path'] if found else None
        hidden = (seat.sess.get('visibility') or {}).get('hidden_information')
        if verdict in ('unchanged', 'foreign'):
            out['diff'] = None
        elif hidden:
            out['diff'] = None
            out['recheck'].append('本局有隐藏信息，只比对指纹，不列算子差异')
        elif base is None:
            out['diff'] = None
            out['recheck'].append('找不到本方交出的那份存档，无法列出算子差异。用 --base 指定')
        else:
            base = Path(base).resolve()
            need(base.is_file(), 'missing_file', '找不到基准存档：' + str(base))
            out['base'] = dict(path=str(base), sha256=ws.sha(base))
            if out['base']['sha256'] != current:
                out['recheck'].append('基准存档不是调度器当前的盘面，差异仅供参考')
            out['diff'] = diff(read_rows(base), read_rows(returned), limit)
            if out['diff']['turn_track_changed']:
                out['recheck'].append('模组回合轨有变化，核对阶段和先手')
        if verdict not in ('unchanged', 'foreign'):
            out['recheck'].append('调度器收到回档后会重新校验起点（VALIDATE）')
            if seat.p['memory'].is_file():
                out['recheck'].append('记忆库只能同步执行器的已发布批次，对手的改动要经批次或重新绑定才能进入记忆库')
        waiting = bool(ins and ins['kind'] == 'WAIT' and ins.get('to') not in ('player', side))
        out['suggest'] = dict(
            applies=waiting,
            report=dict(id=ins['id'], returned=True, snapshot=new)
            if waiting and verdict not in ('unchanged', 'foreign') else None,
            note='这份存档来源不符，不要报回' if verdict == 'foreign'
            else '核对完差异并确认待决、时点之后，由玩家或运行器把 report 报回。本工具不代报'
            if waiting else '当前指令不是等对方。先确认这份存档为何出现')
        if save:
            seat.p['rewind'].mkdir(parents=True, exist_ok=True)
            n = len(list(seat.p['rewind'].glob('rewind-*.json'))) + 1
            path = seat.p['rewind'] / 'rewind-{:04d}.json'.format(n)
            ws.write_json(path, out)
            out['record'] = str(path)
    return out
