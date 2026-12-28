"""验收结果回到依赖管理器与调度器（宿主侧接线）。

宿主在两个触发点调用：
  执行后    回执入账后的观测（Runtime.bind_impact，见 impact_source：reader.read_save + 当前回合计划 + 任务号映射）
  阶段结束  交到宿主手上的 VALIDATE、SURVEY、CLOSE（没有登记处理器时 Runtime 交回）：Acceptance.settle
settle 一次走完 feedback → deliver → sync_memory → 依赖唤醒：
  - feedback 按当前打开的指令评（CLOSE 时给 resolve），seen 取调度器已入账事件，重放的同一转换不再发事件；
  - deliver 作为该指令的报回入账，报回里的 accept:<目标> 事实与事件号由调度器的 wake 交给决策账（D）
    唤醒按事实/事件挂起的问题；
  - sync_memory 把每个目标的验收结论写进对应记忆记录（目标版本 rev、证据、事件号）；
  - 依赖唤醒：计划依赖（after/all/any/alt）因这次转换由 blocked/standby 变为 ready 的任务，以及 impact
    要求重开的任务，映射到调度器事项后由一条可信 note 放回 ready，并把事件号记进 evidence 作为新依据。
    已被决策账唤醒、已在办或已结束的事项不再动，所以同一转换只唤醒一次，只出现一次复评指令。
不按单一模组写死：阵营取调度器，数据包取启动交接包（或调用方给），计划、验收目标、事实都由宿主的 source 给。
"""
import copy
import json
import os
from pathlib import Path

from model.core import need
from .feedback import feedback, deliver, sync_memory

KINDS = ('VALIDATE', 'SURVEY', 'CLOSE')
ASLEEP = ('waiting', 'blocked')                       # 调度器事项里可以被唤醒的状态
DORMANT = ('blocked', 'standby', 'waiting_window')    # planning/deps 里等前置的状态
MEMORY_KINDS = ('grand', 'strategy', 'turn', 'task')  # 与 feedback.sync_memory 相同


# ---- 计划任务号 ↔ 调度器事项号 -------------------------------------------------------
def task_items(plan, s, specs=None, bindings=None, extra=None):
    """计划任务号 → 调度器事项号。来源：调用方显式给的 extra、L1 验收目标的 bind.item、调度器事项上的
    task 字段，几处须一致；都没有时取同名事项。一个任务对两个事项或两个任务对同一事项时拒绝；找不到的任务不列出。"""
    tasks = [t['id'] for t in plan['tasks']]
    items = s.get('items') or {}
    out = {}

    def put(task, iid, why):
        if task not in tasks or iid is None:
            return
        need(out.get(task, iid) == iid, '任务 %s 同时对应事项 %s 与 %s（%s）' % (task, out.get(task), iid, why))
        out[task] = iid

    for task, iid in sorted((extra or {}).items()):
        need(task in tasks, '映射里的任务 %s 不在本回合计划中' % task)
        put(task, iid, '显式映射')
    for gid, task in sorted((bindings or {}).items()):
        put(task, ((specs or {}).get(gid) or {}).get('bind', {}).get('item'), '验收目标 ' + gid)
    for iid, item in sorted(items.items()):
        if item.get('task'):
            put(item['task'], iid, '事项 task 字段')
    for task in tasks:
        if task not in out and task in items:
            out[task] = task
    back = {}
    for task, iid in out.items():
        need(back.setdefault(iid, task) == task, '事项 %s 同时对应任务 %s 与 %s' % (iid, back[iid], task))
    return out


# ---- 依赖唤醒 ------------------------------------------------------------------------
def dependents(frame, bindings):
    """这次验收转换在计划里放开的任务 {任务: 原因}：前置结束后由等待变为 ready，或 impact 要求重开。
    验收目标自己绑定的任务不算（它的结局由 CLOSE 的 resolve 或回执登记）。"""
    own = set((bindings or {}).values())
    hit = frame.get('impact') or {}
    out = {}
    for row in hit.get('changed_states', []):
        if row['task'] not in own and row['was'] in DORMANT and row['now'] == 'ready':
            out[row['task']] = '前置已结束（%s → ready）' % row['was']
    why = {a['key'][5:]: a.get('why') for a in hit.get('affected', []) if a['key'].startswith('task:')}
    for task in hit.get('items', []):
        if task not in own:
            out.setdefault(task, why.get(task) or '影响范围要求复评')
    return out


def wake_note(s, frame, mapping, bindings):
    """依赖唤醒的可信 note（纯计算）。返回 (note, woke, already, unmapped)。"""
    events = [n['id'] for n in frame.get('notifications', [])]
    rows, woke, already, unmapped = [], [], [], []
    if not events:
        return {}, woke, already, unmapped                    # 重放或没有转换：不唤醒
    for task, why in sorted(dependents(frame, bindings).items()):
        iid = mapping.get(task)
        cur = (s.get('items') or {}).get(iid) if iid else None
        if cur is None:
            unmapped.append(task)
            continue
        if cur['status'] not in ASLEEP:
            already.append(iid)                               # 已被决策账唤醒、在办或已结束
            continue
        ev = list(cur.get('evidence', []))
        ev += [e for e in events if e not in ev]
        rows.append(dict(id=iid, status='ready', evidence=ev, held=None,
                         woke=dict(by='acceptance', task=task, why=why, events=events, snapshot=frame['snapshot'])))
        woke.append(iid)
    note = dict(items=rows) if rows else {}
    return note, woke, already, unmapped


# ---- 宿主触发点 ----------------------------------------------------------------------
class Acceptance(object):
    """宿主的验收反馈。source(payload) 返回 None（本读点没有验收材料）或：
      plan       本回合计划（ocs-plan/1）
      specs      验收目标 {id: spec}；bindings {L1 目标: 计划任务}
      facts      本读点的验收事实（acceptance/facts.schema.json，snapshot 须为调度器当前盘面）
      states     上次的目标状态（可省：取本宿主上次交付后保存的状态）
      action / observation / links / items（任务号映射补充） / published（真则按调度器 plans 绑定 L3 版本）
      base       宿主自己的报回底稿（可省；CLOSE 里没有绑定目标的未决事项须由它给 resolve）
    """

    def __init__(self, source, kinds=KINDS, memory=True):
        """memory：True 取对局登记的记忆库（s['links']['memory']），也可直接给记忆库路径；False 不写记忆。"""
        need(set(kinds) <= set(KINDS), '验收反馈只接 ' + '、'.join(KINDS))
        self.source, self.kinds, self.memory = source, tuple(kinds), memory

    # 本宿主的落盘：上次交付后的目标状态与每次交付的结果，重启后据此续做记忆写回
    @staticmethod
    def folder(rt):
        d = Path(rt.work) / 'acceptance'
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def _write(path, data):
        tmp = Path(str(path) + '.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding='utf8')
        os.replace(str(tmp), str(path))

    def saved(self, rt):
        p = self.folder(rt) / 'states.json'
        if not p.exists():
            return {}
        data = json.loads(p.read_text(encoding='utf8'))
        s = rt.sch.s
        need(data.get('scope') == [s['game'], s['side'], s['branch']], '保存的验收状态属于另一局或另一方')
        return data['states']

    def settle(self, rt, ins):
        """ins 为当前交回宿主的指令。返回 None 表示不归这里办（原样交回）；否则返回交付结果。"""
        if not ins or ins.get('kind') not in self.kinds:
            return None
        self.resume(rt)
        rt.sch.load()
        s = rt.sch.s
        need(s['open'] and s['open']['id'] == ins['id'], '指令已变化')
        got = self.source(rt.payload(s['open']))
        if got is None:
            return None
        ins = s['open']
        plan, specs, bindings = got['plan'], got['specs'], got['bindings']
        states = got['states'] if got.get('states') is not None else self.saved(rt)
        frame = feedback(plan, specs, states, got['facts'], ins, bindings, action=got.get('action'),
                         observation=got.get('observation'), links=got.get('links'),
                         seen=sorted(s['seen_events']), published=s['plans'] if got.get('published') else None)
        base = dict(got.get('base') or {}, id=ins['id'])
        base.setdefault('status', 'ok')
        if ins['kind'] == 'CLOSE':
            resolve = dict(frame['report'].get('resolve', {}), **base.get('resolve', {}))
            missing = sorted(k for k in ins.get('unresolved', []) if k not in resolve)
            if missing:
                return dict(state='unresolved', instruction=ins['id'], items=missing,
                            reason='未决事项没有绑定验收目标，须由宿主核对后给结局')
            mine = frame['report'].get('resolve', {})
            deferred = sorted(k for k, v in mine.items() if v == 'deferred')
            if deferred and any(base.get('resolve', {}).get(k) != v for k, v in mine.items()):
                return dict(state='unresolved', instruction=ins['id'], items=deferred,
                            reason='验收未到终态的事项要延期，须宿主核验窗口和授权后在 base.resolve 里确认')
        if frame['unknown']:
            return dict(state='unknown', instruction=ins['id'], facts=frame['unknown'],
                        reason='验收事实读不出，不交付')
        # 交付前先落盘：交付后中断时由 resume 按调度日志确认已入账再续做，不会按旧状态重新算出同一转换
        path = self.folder(rt) / ('%s.json' % ins['id'])
        self._write(path, dict(instruction=ins['id'], kind=ins['kind'], snapshot=frame['snapshot'], frame=frame,
                               scope=[s['game'], s['side'], s['branch']], plan=plan, specs=specs, bindings=bindings,
                               extra=got.get('items'), delivered=None, memory=None))
        try:
            got_out = deliver(rt, frame, base)
            need(got_out.get('state') in ('accepted', 'duplicate'), '调度器拒收验收报回：' + str(got_out.get('error')))
        except ValueError:
            if not self._delivered(rt, ins['id']):
                path.unlink()
            raise
        return self.finish(rt, path, delivered=got_out['state'])

    def _delivered(self, rt, iid):
        return any(r['kind'] == 'report' and r['body'].get('id') == iid for r in rt.sch.journal(-1))

    def finish(self, rt, path, delivered='accepted'):
        """交付之后的几步：保存目标状态、记忆写回、依赖唤醒。都可重做，中断后由 resume 续上。"""
        record = json.loads(Path(path).read_text(encoding='utf8'))
        frame = record['frame']
        rt.sch.load()
        if not record.get('delivered'):
            record['delivered'] = delivered
            record['mapping'] = task_items(record['plan'], rt.sch.s, record['specs'], record['bindings'],
                                           record.get('extra'))
            self._write(self.folder(rt) / 'states.json', dict(
                scope=record['scope'], instruction=record['instruction'], snapshot=frame['snapshot'],
                states={g: r['state'] for g, r in frame['results'].items()}))
            self._write(path, record)
        if record.get('memory') is None or record['memory'].get('state') != 'synced':
            record['memory'] = self.write_memory(rt, frame) if self.memory else dict(state='off')
        rt.sch.load()
        note, woke, already, unmapped = {}, [], [], []
        if not record.get('done'):                            # 依赖只在交付后唤醒一次；续做记忆时不再唤醒
            note, woke, already, unmapped = wake_note(rt.sch.s, frame, record['mapping'], record['bindings'])
        if note:
            rt.sch.note(note, 'acceptance:' + record['instruction'])
        record.update(done=True, woke=sorted(set(record.get('woke', []) + woke)))
        self._write(path, record)
        rep = frame['report']
        return dict(state='delivered', delivered=record['delivered'], instruction=record['instruction'],
                    events=rep.get('events', []), invalidate=rep.get('invalidate', []),
                    resolve=rep.get('resolve', {}), woke=woke, already=sorted(set(already)),
                    unmapped=unmapped, memory=record['memory'])

    def resume(self, rt):
        """交付后没做完的（中断，或当时记忆还没到该读点）按原结果续做；交付前中断、调度器没有入账的丢弃。"""
        out = []
        rt.sch.load()
        for path in sorted(self.folder(rt).glob('*.json')):
            if path.name == 'states.json':
                continue
            rec = json.loads(path.read_text(encoding='utf8'))
            if not rec.get('delivered'):
                if not self._delivered(rt, rec['instruction']):
                    if (rt.sch.s.get('open') or {}).get('id') != rec['instruction']:
                        path.unlink()                         # 指令已不在：这份结果从未入账
                    continue
                out.append(self.finish(rt, path, delivered='recovered'))
            elif not rec.get('done') or (rec.get('memory') or {}).get('state') == 'pending':
                out.append(self.finish(rt, path))
        return out

    def write_memory(self, rt, frame):
        """把验收结论写进记忆记录。记忆还没同步到本读点时记 pending，不写、不当成已写。"""
        from loop.runtime import wire
        s = rt.sch.s
        path = s['links'].get('memory') if self.memory is True else self.memory
        if not path:
            return dict(state='unlinked')
        store = wire.mem()[0]
        m = store.get(path)
        if m['snapshot'] != frame['snapshot']:
            return dict(state='pending', reason='记忆读点 %s 与验收读点 %s 不同' % (m['snapshot'], frame['snapshot']))
        targets, unlinked = {}, []
        for gid in sorted(frame['results']):
            key = frame['bindings'].get(gid, gid)
            rec = m['records'].get(key)
            old = (rec or {}).get('data', {}).get('acceptance', {})
            if rec is None or rec['kind'] not in MEMORY_KINDS or old.get('goal', gid) != gid:
                unlinked.append(gid)                           # 未关联：没有对应记录或记录绑定了别的目标
                continue
            targets[gid] = (key, rec['rev'])
        seq = sync_memory(rt, frame, path, m['seq'], targets) if targets else m['seq']
        return dict(state='synced', seq=seq, targets=sorted(targets), unlinked=unlinked)


# ---- 执行后的观测：给 Runtime.bind_impact 的 source ----------------------------------------
def startup_pack(s):
    """本局启动交接包登记的数据包。没有启动交接包时返回 None（由调用方给数据包）。"""
    from .seat import startup_for
    from perception import base
    seat = startup_for(s)
    return base.Pack(seat['pack']['pack_dir']) if seat else None


def impact_source(rt, save, plan, pack=None, board=None, triggers=None, items=None, links=None,
                  read=None, reader=None):
    """真实运行配置里的观测源：save(payload) 给出本读点的存档路径（None 表示这次没有观测），
    plan(payload) 给出本回合计划。快照经 perception.reader.read_save 按本方视角读出；数据包缺省取启动交接包。
    items 是计划任务号 → 调度器事项号的补充映射，其余按 task_items 从调度器事项推出。
    read(payload, snapshot) 可给出快照对应的调度器盘面指纹（缺省取存档 sha256）。"""
    if reader is None:
        from perception import reader as mod
        reader = mod.read_save

    def source(p):
        path = save(p)
        if path is None:
            return None
        s = rt.sch.s
        pk = pack if pack is not None else startup_pack(s)
        need(pk is not None, '缺数据包：启动交接包未登记，调用方也没有给')
        snap = reader(path, pk, viewer=s['side'])
        cur = plan(p)
        need(cur is not None, '缺本回合计划')
        view = dict(snapshot=snap, pack=pk)
        if read is not None:
            view['read'] = read(p, snap)
        for k, v in (('board', board), ('triggers', triggers)):
            if v:
                view[k] = copy.deepcopy(v)
        return dict(view=view, plan=cur, links=links, items=task_items(cur, s, extra=items))
    return source
