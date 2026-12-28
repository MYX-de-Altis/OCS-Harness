"""可选规则目录（rules/options43.json）的读法：规则名对到条目、影响领域、是否已实现、会不会阻断地面战斗。

只读这份 JSON，不依赖 VASSAL 模组和执行脚本，供 ground_combat（结算、核算）和 roles.options（用户声明）共用。
目录只登记编号、名称和领域，不含规则数值。目录里没有的规则，影响哪些领域只能由用户或数据包声明。Python 3.6+。
"""
import json
import re
from pathlib import Path

CATALOG = Path(__file__).resolve().parent / 'rules' / 'options43.json'
# 会改变普通战斗/突袭结算的领域。已启用的选规若影响这些领域而未实现，地面战斗拒绝。
COMBAT_DOMAINS = {'ground_combat', 'unit_strength', 'combat_supply', 'internal_stocks'}
FORT_DOMAIN = 'hedgehog_capture'        # 只在目标格有工事时影响地面战斗
# 目录里没有出现、但用户可以声明的领域。other = 不在列表里，且确定不影响地面战斗
EXTRA_DOMAINS = {'victory', 'weather', 'other'}
_data = []


def catalog():
    if not _data:
        _data.append(json.loads(CATALOG.read_text(encoding='utf-8')))
    return _data[0]


def domains():
    """声明影响领域时可用的全部名称。"""
    return sorted(set(d for r in catalog()['options'] for d in r['affects']) | COMBAT_DOMAINS | EXTRA_DOMAINS)


def lookup(text):
    """把一个选规字符串对到目录条目，返回条目列表（组编号如 21.11 展开为各子项）；认不出返回 []。"""
    data = catalog()
    rows = {r['id'].lower(): r for r in data['options']}
    groups = {k.lower(): v for k, v in data['groups'].items()}
    s = ' '.join(str(text).split()).lower()
    m = re.match(r'^(?:§\s*)?(21\.\d+[a-z]?|hr-\d+)\b', s)
    if m:
        key = m.group(1)
        if key in rows:
            return [rows[key]]
        if key in groups:
            return [rows[x.lower()] for x in groups[key]]
        parent = key.rstrip('abcdefghijklmnopqrstuvwxyz')
        if parent != key and parent in rows:       # 21.8a → 21.8
            return [rows[parent]]
        return []
    return [r for r in data['options'] if s == r['title'].lower()]


def unimplemented(rule):
    """这条规则影响、但执行层没有实现的领域。"""
    return set(rule['affects']) - set(rule.get('implemented', []))


def blocks(rule):
    """未实现的部分对地面战斗的影响：'all' 阻断全部地面战斗，'fort' 只阻断对工事格的，None 不阻断。"""
    rest = unimplemented(rule)
    return 'all' if rest & COMBAT_DOMAINS else 'fort' if FORT_DOMAIN in rest else None


def unknown_text(name):
    return '可选规则 {} 是否影响地面战斗未知（规则目录里没有这一条，也没有声明影响领域），请声明影响领域：由用户再次声明这条规则' \
           '并给出 affects，例如 ["victory"] 或 ["ground_combat"]。声明之前普通战斗与突袭暂不结算，其他行动不受此限'.format(name)
