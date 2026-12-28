"""反应与进击窗口：逐单位列出合格单位、授权方、可用额度和放弃权。

规则（OCS 4.3，原文见 memory/local/rules.json.gz）：
  7.0a  反应阶段只能用非行动方已释放的预备单位；释放多少由该方自定（5.7b）。
  5.7b  释放即移除预备标志；进击阶段释放有完整 MA（A），反应阶段释放以半数 MA 移动（B）。
  5.7c  已在预备的单位可正常进出敌 ZOC。ZOC 只作参考列出，不作为资格条件。
  5.9、11.0a、11.0b  进击阶段只能用进击模式单位（半数 MA）和已释放的预备（全 MA），不要求释放。
额度比例取 modes.factor（rules/ocs43.json limits，区域资料 mode_rules 可覆盖），不再读手填的 ma_fraction。
模式取 modes.status：账与盘面标志对不上即未知，未知单位列入 unknown，不当作不合格也不当作合格。

玩家回合归属（owner）与本环节行动方（actor）由调用方按时序表给出：反应阶段 actor 是非回合方，
进击阶段 actor 是回合方。本模块只核对二者关系，不改归属。
"""
import modes
from field_ops import WINDOW

GROUPS = ('reaction', 'exploitation')
KINDS = ('ground', 'hq', 'gun')
REFS = {'reaction': ['ocs:7.0', 'ocs:7.0a', 'ocs:5.7b', 'ocs:5.7c'],
        'exploitation': ['ocs:11.0a', 'ocs:11.0b', 'ocs:5.7b', 'ocs:5.9']}
WAIVE = {'reaction': 'ocs:7.0a', 'exploitation': 'ocs:11.0b'}
USABLE = ('released', 'exploit', 'releasable')


def span(sop):
    """本阶段的起止节点（反应、进击各含多个环节）。"""
    g, end = modes.group(sop), sop
    while end + 1 in WINDOW and modes.group(end + 1) == g:
        end += 1
    return [modes.instance(sop), end]


def actions(fld, k, group, segment, x):
    """当前环节这枚单位还能做的事。x 是 fld.stats(k)。"""
    t = fld.profiles[k]
    if segment.endswith('_move'):
        return ['move', 'overrun'] if x['mp_left'] > 0 else []
    if segment.endswith('_fire'):
        return ['barrage'] if t.get('fire') and not modes.combat_reasons(fld, k, 'barrage') else []
    if segment == 'exploitation_combat':
        return ['regular'] if t.get('capable', True) and x['attack'] > 0 and \
            not modes.combat_reasons(fld, k, 'attack') else []
    return []


def preview(fld, k, st):
    """预备单位若现在释放可得的额度。"""
    f = modes.factor(fld, dict(st, released=True))
    if f is None:
        return None
    ma = fld.profiles[k][st['face']][2] * f
    used = fld.s['mp'].get(k, 0)
    return dict(basis='if_released', factor=f, ma=ma, used=used,
                mp_left=0 if k in fld.s['spent'] else max(ma - used, 0))


def survey(fld, actor, owner):
    """fld 须已 modes.attach（mode_sop 设为调度器节点）。返回窗口说明，gaps 非空时结论不完整。"""
    sop = modes.sop_of(fld)
    g = modes.group(sop)
    out = dict(sop=sop, segment=WINDOW.get(sop), group=g, owner=owner, actor=actor, window=None,
               units=[], unknown=[], gaps=[], waiver=None, refs=[])
    if g not in GROUPS:
        out['gaps'].append(dict(code='not_a_window', why='{} 不是反应或进击阶段'.format(out['segment'])))
        return out
    out['window'], out['refs'] = span(sop), list(REFS[g])
    if actor is None or owner is None:
        out['gaps'].append(dict(code='first_player_unknown', why='先手未定，不能确定回合归属与行动方'))
        return out
    if (actor == owner) != (g == 'exploitation'):
        out['gaps'].append(dict(code='actor_mismatch', why='{} 的行动方应为{}，给出 owner={} actor={}'.format(
            g, '回合方' if g == 'exploitation' else '非回合方', owner, actor)))
        return out
    # 5.7b、11.0b：释放与否、动与不动都由行动方自定；放弃不需对方同意。
    out['waiver'] = dict(actor=actor, allowed=True, ref=WAIVE[g])
    if getattr(fld, 'modes', None) is None:
        out['gaps'].append(dict(code='missing_mode_ledger',
                                why='区域资料没有 mode_markers，无法核对预备、释放与进击模式（不读手填 ma_fraction）'))
        return out
    seg = out['segment']
    for k in sorted(fld.profiles):
        t = fld.profiles[k]
        if t['side'] != actor or t['kind'] not in KINDS:
            continue
        u = fld.unit(k)
        e = dict(unit=k, id=u['id'], hex=u['hex'], authorized=actor, status=None, mode=None, actions=[],
                 allowance=None, enemy_zoc=None, why=[])
        if not u['hex']:
            e.update(status='ineligible', why=['{} 不在地图上'.format(k)])
            out['units'].append(e)
            continue
        st = modes.status(fld, k)
        e['mode'] = st['mode']
        if not st['known']:
            e.update(status='unknown', why=[st['why']])
            out['units'].append(e)
            out['unknown'].append(e)
            continue
        e['enemy_zoc'] = fld.zoc(u['hex'], actor, False)            # 5.7c 仅参考
        f = modes.factor(fld, st)
        if f is None:
            e.update(status='unknown', why=['rules/ocs43.json 或区域资料缺 {} 的移动额度比例'.format(g)])
            out['unknown'].append(e)
        elif st['released'] or (g == 'exploitation' and st['exploit']):
            x = fld.stats(k)
            s = 'released' if st['released'] else 'exploit'
            e.update(status=s, actions=actions(fld, k, g, seg, x),
                     allowance=dict(basis=s, factor=f, ma=x['ma'], used=fld.s['mp'].get(k, 0),
                                    mp_left=max(x['mp_left'], 0)))
        elif st['mode'] == 'reserve':
            why = modes.release_reasons(fld, k, actor)
            if why:
                e.update(status='ineligible', why=why)
            else:
                p = preview(fld, k, st)
                if p is None:
                    e.update(status='unknown', why=['缺释放后的移动额度比例'])
                    out['unknown'].append(e)
                else:
                    e.update(status='releasable', allowance=p, actions=['release'])
        else:
            e.update(status='ineligible', why=[
                '{} 不是已释放的预备（7.0a）'.format(k) if g == 'reaction' else
                '{} 既不在进击模式也不是已释放的预备（11.0a）'.format(k)])
        out['units'].append(e)
    return out


def usable(report):
    return [u for u in report['units'] if u['status'] in USABLE]
