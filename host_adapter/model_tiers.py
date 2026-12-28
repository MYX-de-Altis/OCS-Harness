"""模型档位：把用户接入的模型分成高低档，按档取通道。只读配置，不调用模型，不联网。Python 3.6+。

  got = pick(project, 'low', need=['isolated'])        {id, model, tier, substitute, why, config}，取不到时 config 为 None
  ChannelHost(project, got['config'])                   交给 roles.workers.Workers 即可派子任务

  python -B host_adapter/model_tiers.py show 项目
  python -B host_adapter/model_tiers.py set  项目 [--tier 编号=low] [--assign low=编号] [--low-may-use-high no]     值写 auto 即取消

界面读用 describe，写用 change。change 只改档位，不收通道和外部命令。load、save 读写整份配置，只给宿主用。

接入的模型：配置里 models 列的，加上会话宿主（session-host.json）和模型通道（model-channel.json）正在用的。同一编号先列的为准。
上层代答又没有写 model 的不算，因为不知道由哪个模型作答。

分档，前面的优先：配置 tiers → 该模型自己的 tier → 型号名规则（配置的 rules，再到同目录 model_tiers.json）。都认不出的不分档。
mid 是两可的：缺哪一档就补哪一档。

配置：环境变量 OCS_MODEL_TIERS 指的 JSON 文件（各局共用），其次 <对局>/model-tiers.json。各项都可省略
  models            [{id, channel, isolation, tier, can}]  channel、isolation 同 session_host.py，须写 channel.model。id 缺省为型号名
  tiers             {编号: high、mid 或 low}                 改档
  assign            {high 或 low: 编号}                      指定某档用哪个模型。它用不了时不换别的
  low_may_use_high  缺省 true。没有低档模型时，低档任务可不可以用别的模型
  rules             [{pattern, tier, why}]                  对小写型号名的正则，排在自带规则之前
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ENV, FILE = 'OCS_MODEL_TIERS', 'model-tiers.json'
RULES = Path(__file__).with_name('model_tiers.json')
TIERS, PICKS = ('high', 'mid', 'low'), ('high', 'low')
NAME = dict(high='高档', mid='中档', low='低档')
EMPTY = dict(models=[], tiers={}, assign={}, low_may_use_high=True, rules=[])
ISOLATED = 'isolated'                                     # need 里的这一项由会话宿主的隔离判定，其余对照模型的 can


def _need(ok, why):
    if not ok:
        raise ValueError('模型档位配置：' + why)


def _read(path):
    try:
        return json.loads(Path(str(path)).read_text('utf-8-sig'))
    except (OSError, ValueError) as e:
        raise ValueError('{} 读不了：{}'.format(Path(str(path)).name, type(e).__name__))


def _text(x):
    return isinstance(x, str) and bool(x.strip())


# 配置 ---------------------------------------------------------------------
def where(project):
    return Path(os.environ.get(ENV) or Path(str(project)) / FILE)


def check(given):
    """核对并补全整份配置。"""
    from roles.integration import model_channel, session_host
    _need(isinstance(given, dict) and not set(given) - set(EMPTY), '只收 ' + '、'.join(sorted(EMPTY)))
    _need(not model_channel.SECRET.search(json.dumps(given, ensure_ascii=False)), '里面像是写了密钥。密钥由外部命令自己从环境变量读')
    c = dict(EMPTY, **given)
    for k in EMPTY:
        _need(type(c[k]) is type(EMPTY[k]), k + ' 的类型不对')
    _need(all(t in TIERS for t in c['tiers'].values()), 'tiers 的值取 ' + '、'.join(TIERS))
    _need(all(k in PICKS and _text(v) for k, v in c['assign'].items()), 'assign 的键取 high、low，值是模型编号')
    for r in c['rules']:
        _need(isinstance(r, dict) and _text(r.get('pattern')) and r.get('tier') in TIERS, 'rules 每项须有 pattern、tier')
        try:
            re.compile(r['pattern'])
        except re.error:
            _need(False, 'rules 里有写错的正则')
    seen = set()
    for m in c['models']:
        _need(isinstance(m, dict) and not set(m) - {'id', 'channel', 'isolation', 'tier', 'can'}, 'models 每项只收 id、channel、isolation、tier、can')
        _need(isinstance(m.get('channel'), dict) and _text(m['channel'].get('model')), 'models 每项须写明 channel.model')
        _need(m.get('id') is None or _text(m['id']), 'id 须是文字')
        _need(m.get('tier') in (None,) + TIERS, 'tier 取 ' + '、'.join(TIERS))
        _need(isinstance(m.get('can', []), list) and all(_text(x) for x in m.get('can', [])), 'can 是文字列表')
        session_host.check_config({k: m[k] for k in ('channel', 'isolation') if k in m})
        uid = m.get('id') or m['channel']['model']
        _need(uid not in seen, 'models 里编号重复：' + uid)
        seen.add(uid)
    return c


def load(project):
    """整份配置，缺的项已补全。没有配置文件时全为缺省。"""
    path = where(project)
    return check(_read(path) if os.environ.get(ENV) or path.is_file() else {})


def save(project, config):
    """核对后整份写入，返回写到的文件。"""
    config, path = check(config), where(project)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps({k: v for k, v in config.items() if v != EMPTY[k]}, ensure_ascii=False, indent=1) + '\n', 'utf8')
    os.replace(str(tmp), str(path))
    return path


def change(project, tiers=None, assign=None, low_may_use_high=None):
    """只改给出的项，值为 None 即取消那一项。返回改后的 describe。编号须是已接入的模型。"""
    config = load(project)
    known = {m['id'] for m in connected(project, config)}
    for uid in [k for k, v in (tiers or {}).items() if v is not None] + [v for v in (assign or {}).values() if v is not None]:
        _need(uid in known, '没有接入这个模型：{}'.format(uid))
    for key, given in (('tiers', tiers), ('assign', assign)):
        config[key] = {k: v for k, v in dict(config[key], **(given or {})).items() if v is not None}
    if low_may_use_high is not None:
        config['low_may_use_high'] = low_may_use_high
    save(project, config)
    return describe(project)


# 接入的模型与分档 -------------------------------------------------------------
def connected(project, config=None):
    """接入的模型 [{id, model, source, tier, can, config, reason}]。model 为 None 表示没有写型号，reason 是没有隔离的原因。"""
    from roles.integration import model_channel, session_host
    config, out = load(project) if config is None else config, []

    def add(source, channel, isolation=None, uid=None, tier=None, can=()):
        c = session_host.check_config(dict(channel=channel, isolation=isolation))
        named = channel.get('model') or (c['channel']['model'] if c['channel']['preset'] == 'claude' else None)
        if not named and c['channel']['mode'] == 'mailbox':
            return
        uid = uid or named or source
        if all(m['id'] != uid for m in out):
            out.append(dict(id=uid, model=named, source=source, tier=tier, can=list(can), reason=c['reason'],
                            config=dict(isolation=c['isolation'], channel=c['channel'])))

    def given(module):
        path = os.environ.get(module.ENV) or Path(str(project)) / module.FILE
        return _read(path) if os.environ.get(module.ENV) or Path(str(path)).is_file() else {}
    for m in config['models']:
        add(FILE, m['channel'], m.get('isolation'), m.get('id'), m.get('tier'), m.get('can', []))
    host, channel = given(session_host), given(model_channel)
    session_host.check_config(host, project)              # 顺带核对两份配置的格式
    model_channel.check_config(channel)
    if host.get('channel') is None:
        add('session-host', channel, host.get('isolation'))
    else:
        add('session-host', host['channel'], host.get('isolation'))
        add('model-channel', channel)
    return out


def _auto(m, rules):
    """(档位, 依据)，不看 tiers。"""
    if m['tier']:
        return m['tier'], '接入时写明的档位'
    if not m['model']:
        return None, '没有写型号，不分档'
    for r in rules:
        if re.search(r['pattern'], m['model'].lower()):
            return r['tier'], str(r.get('why') or '型号名符合规则 ' + r['pattern'])
    return None, '型号名认不出，不分档'


def classify(project, config=None):
    """connected 的各项加上 tier、auto（自动划分的结果）和 why。"""
    config = load(project) if config is None else config
    rules, out = config['rules'] + _read(RULES)['rules'], []
    for m in connected(project, config):
        auto, why = _auto(m, rules)
        mine = config['tiers'].get(m['id'])
        out.append(dict(m, tier=mine or auto, auto=auto, why='用户在 tiers 里指定' if mine else why))
    return out


def _lacks(m, need):
    """这个模型缺哪几项能力。"""
    return [m['reason'] if n == ISOLATED else '没有声明能力 ' + n for n in need
            if (m['config']['isolation'] is None if n == ISOLATED else n not in m['can'])]


def _choose(tier, need, config, models):
    """(选中的模型或 None, 是否替补, 原因)"""
    mine = config['assign'].get(tier)
    if mine:
        m = next((m for m in models if m['id'] == mine), None)
        lacks = _lacks(m, need) if m else ['没有接入']
        return (None if lacks else m), False, '用户指定{}用 {}{}'.format(NAME[tier], mine, '，但' + '；'.join(lacks) if lacks else '')
    if not models:
        return None, False, '没有接入写明型号的模型'
    fit = [m for m in models if not _lacks(m, need)]
    note = ''.join('。{} 不能用：{}'.format(m['id'], '；'.join(_lacks(m, need))) for m in models if m not in fit)
    if not fit:
        return None, False, '接入的模型都不能用' + note
    for t in (tier, 'mid'):
        m = next((m for m in fit if m['tier'] == t), None)
        if m:
            return m, False, '{} 是{}，{}{}'.format(m['id'], NAME[t] + ('' if t == tier else '，补作' + NAME[tier]), m['why'], note)
    if tier == 'low' and not config['low_may_use_high']:
        return None, False, '没有能用的低档模型，配置 low_may_use_high 不许低档任务用别的' + note
    if len(models) == 1:
        return fit[0], True, '只接入了 {} 一个模型，高低档都用它'.format(fit[0]['id'])
    m = next((m for m in fit if m['tier']), None)
    if m:
        return m, True, '没有能用的{}模型，用{}的 {} 代替{}'.format(NAME[tier], NAME[m['tier']], m['id'], note)
    return None, False, '接入的模型都没有分档，请在 tiers 里指定' + note


def pick(project, tier, need=()):
    """按档取通道。tier 是 high 或 low，need 是须具备的能力：isolated 能开互相隔离的会话，其余对照模型声明的 can。
    同档有几个时取先列的。substitute 为真表示该档没有模型，用了别档的。动作权限不在这里管，由 Workers.delegate 的 allow 定。"""
    if tier not in PICKS:
        raise ValueError('档位取 high 或 low')
    config = load(project)
    m, substitute, why = _choose(tier, need, config, classify(project, config))
    got = {k: m[k] if m else None for k in ('id', 'model', 'tier', 'config')}
    return dict(got, substitute=substitute, why=why)


def describe(project):
    """给界面和命令行看的现状。不含外部命令的参数。"""
    config = load(project)
    models = classify(project, config)
    ids, picks = {m['id'] for m in models}, {}
    for t in PICKS:
        m, substitute, why = _choose(t, (), config, models)
        picks[t] = dict(id=m and m['id'], substitute=substitute, why=why)
    return dict(path=str(where(project)), shared=bool(os.environ.get(ENV)), low_may_use_high=config['low_may_use_high'],
                assign=config['assign'], tiers=config['tiers'], pick=picks,
                unknown=sorted((set(config['tiers']) | set(config['assign'].values())) - ids),
                models=[dict({k: m[k] for k in ('id', 'model', 'source', 'tier', 'auto', 'why', 'can')}, mode=m['config']['channel']['mode'],
                             isolated=m['config']['isolation'] is not None) for m in models])


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd')
    sub.required = True
    sub.add_parser('show').add_argument('project')
    c = sub.add_parser('set')
    c.add_argument('project')
    c.add_argument('--tier', action='append', default=[], metavar='编号=档位')
    c.add_argument('--assign', action='append', default=[], metavar='档位=编号')
    c.add_argument('--low-may-use-high', choices=('yes', 'no'))
    a = p.parse_args(argv)
    off = lambda v: None if v == 'auto' else v
    try:
        _need(Path(a.project).is_dir(), '没有这个对局目录')
        if a.cmd == 'show':
            out = describe(a.project)
        else:
            _need(all('=' in x for x in a.tier + a.assign), '--tier、--assign 写成 名=值')
            tiers = dict(x.rsplit('=', 1) for x in a.tier)
            assign = dict(x.split('=', 1) for x in a.assign)
            out = change(a.project, {k: off(v) for k, v in tiers.items()}, {k: off(v) for k, v in assign.items()},
                         a.low_may_use_high and a.low_may_use_high == 'yes')
    except (ValueError, OSError) as e:
        sys.stderr.buffer.write((json.dumps(dict(error=str(e)), ensure_ascii=False) + '\n').encode('utf8'))
        return 2
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=1) + '\n').encode('utf8'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
