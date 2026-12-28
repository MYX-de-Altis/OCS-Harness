"""局部请求的正式宿主工厂：在默认部署件之外接上模型通道、报价工具、真人确认通道和盘面投影。Python 3.6+。

  python -B roles/cli.py request 项目 请求.json --session 会话
  python -B loop/cli.py scoped-start 项目 spec.json          两处都可省 --host，缺省就是 roles.integration.scoped_adapter:open_host

  respond、recall   model_channel.py。缺省由上层宿主代答，配置见该文件开头
  checks.cost       vassal/quote.py。数值取自规则表、启动交接包登记的数据包与算子数值，以及执行账里的起点存档
  vouch、token      vouch_channel.py。要由用户在自己的终端里确认
  board             host_adapter/board_projection.py，本回合天气另取 weather_book.py 里用户的声明
  audit             vassal/quote.py 的对账，执行确认后由宿主自动跑
  gate、plan、impact   不给，用宿主按本局登记自己打开的
  checks.check:L1   vassal/check.py，批次准入前的核算，与写入入口落子前用的是同一个。没有批次的 L1 提案它核不了，转玩家确认
  checks.check:L2 等  plan_checks.py，L2、L3、ORG、L4 的计划与席位、盘面、启动交接包核对。L3 接了方向台时由方向台校验，这里不给；
                    启动交接包没有胜利条件时不给 L4，发布停在 check_missing

报价与对账的明细（只读）
  python -B roles/integration/scoped_adapter.py quote     项目 批次.json --session 会话    逐项报价，列出算不出的
  python -B roles/integration/scoped_adapter.py plan      项目 草稿.json --session 会话    计划草稿的核验结论，另可给 --level（缺省 L2）
  python -B roles/integration/scoped_adapter.py reconcile 项目 指令编号 --session 会话     报价、已发布动作、盘面差额三者是否相符
怎样配置、测过什么见 README.md。
"""
import argparse
import importlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from roles import access, scoped_host, state                 # noqa: E402  loop/ 随之放上搜索路径
from roles.integration import model_channel, plan_checks, vouch_channel, weather_book     # noqa: E402
from scoped_effects import EffectBlocked                     # noqa: E402
from scoped_view import read_formal                          # noqa: E402

VASSAL = str(ROOT / 'vassal')


def _vassal(name):
    if VASSAL not in sys.path:
        sys.path.append(VASSAL)
    return importlib.import_module(name)


def _quote():
    return _vassal('quote')


def _seat(project, caller):
    ws, _ = state.session_modules()
    project = Path(str(project)).resolve()
    return read_formal(ws.layout(project, ws.load(project), caller['side'], caller['branch'])['run'])['state']


def quote_context(project, caller):
    """报价用的核算配置，全部取自本局登记。每次报价时现取，建局后才登记的执行账也认得到。"""
    from startup.package import Package
    ws, control = state.session_modules()
    project = Path(str(project)).resolve()
    sess = ws.load(project)
    package = Package.open(project, _seat(project, caller)['startup']['seal'])
    pack = package.pack()
    links = control.formal_links(project, sess, caller['side'], caller['branch'])
    out = dict(side=caller['side'], sides=package.sides(), execlog=None if links['trial'] else links.get('execlog'),
               source=package.setup().get('path'), profile=pack['sector_path'], pack=pack['pack_dir'],
               counters={x['name'].casefold(): x for x in package.counters()['items'] if x.get('name')})
    return {k: v for k, v in out.items() if v}


def cost(project, caller):
    """宿主的 checks.cost。报不全时请求停在 held（quote_partial），不给数，没报出的项记在 quoted.unpriced，由 roles.director 带进结果。"""
    def quoted(payload):
        quote, quoted.unpriced = _quote(), []
        got = quote.quote(payload, quote_context(project, caller))
        try:
            return quote.settled(got)
        except quote.QuoteError as e:
            quoted.unpriced = got['unpriced']
            raise EffectBlocked(e.code, 'host.checks.cost', str(e))
    quoted.unpriced = []
    return quoted


def batch_check(project, caller):
    """宿主的 checks['check:L1']。"""
    def checked(payload):
        check = _vassal('check')
        if (payload.get('report') or {}).get('batch') is None:
            return check.verdict([], [], [], ['提案不带批次，执行前核算核不了它'])
        return check.check(payload, quote_context(project, caller))
    return checked


def plan_board(project, caller):
    from host_adapter import reservation_check
    from host_adapter.board_projection import BoardProjection
    return BoardProjection(project, caller['side'], caller['branch'],
                           weather=weather_book.WeatherBook(project, caller['side'], caller['branch']),
                           reservations=reservation_check.open_book(project, caller))


def plan_check(project, caller, level='L2', board=None):
    """宿主的 checks['check:<层级>']，见 plan_checks.py。"""
    return plan_checks.checker(lambda: _seat(project, caller), caller, board or plan_board(project, caller), level)


def plan_levels(project, caller):
    """这一局有正式依据可核的计划层级。其余的不登记，发布停在 check_missing。"""
    from startup.package import Package
    try:
        s = _seat(project, caller)
        package = Package.open(Path(str(project)).resolve(), s['startup']['seal'])
    except (ValueError, KeyError, TypeError, OSError):       # 席位库或交接包读不到：不登记，其余部件照常打开，由宿主报出原因
        return []
    return [x for x in plan_checks.LEVELS if plan_checks.basis(x, s, package)]


def explain(project, caller, batch, item=None):
    """一个批次按席位此刻的盘面和时点报价，返回完整报价单（逐项、依据、未报价的项）。只算，不登记。"""
    s = _seat(project, caller)
    return _quote().quote(dict(instruction=dict(item=item, batch=batch, snapshot=s['snapshot'], clock=s['clock'])),
                          quote_context(project, caller))


def reconcile(project, caller, instruction):
    """执行后对账。instruction 是  提交账里已执行的正式指令，或它的编号。见 vassal/quote.py 的 reconcile。"""
    if isinstance(instruction, str):
        from roles import commit
        rows = [c['instruction'] for c in commit.read_ledger(project, caller['branch'])['commits']
                if (c.get('instruction') or {}).get('id') == instruction]
        if not rows:
            raise state.RoleError('R4 提交账没有这条指令：' + instruction, 'unknown_instruction')
        instruction = rows[-1]
    return _quote().reconcile(dict(instruction=instruction), quote_context(project, caller))


def build(project, caller):
    channel, human = model_channel.open_channel(project, caller), vouch_channel.VouchChannel(project, caller)
    return dict(respond=channel.respond, recall=channel.recall, vouch=human, token=human.token,
                checks=dict({'cost': cost(project, caller), 'check:L1': batch_check(project, caller)}, **{
                    'check:' + x: plan_check(project, caller, x) for x in plan_levels(project, caller)}),
                board=plan_board(project, caller),
                audit=lambda instruction: reconcile(project, caller, instruction))


def adapter(build=build):
    """由 build 做出工厂，并把真人确认通道接到打开的宿主上。部署方要增减部件时包一层 build 再传进来。"""
    make = scoped_host.factory(build)

    def open_host(project, session=None):
        host = make(project, session)
        if isinstance(host._vouch, vouch_channel.VouchChannel):
            host._vouch.attach(host)
        return host
    open_host.takes_session = make.takes_session          # 命令行据此把 --session 交进来，分方会话和子任务才打得开
    return open_host


open_host = adapter()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd')
    sub.required = True
    for name, what in (('quote', 'batch'), ('plan', 'draft'), ('reconcile', 'instruction')):
        c = sub.add_parser(name)
        c.add_argument('project')
        c.add_argument(what)
        c.add_argument('--session', required=True)
        if name == 'plan':
            c.add_argument('--level', choices=plan_checks.LEVELS, default='L2')
            c.add_argument('--target', help='计划键，如 L3:D1。只有 L3 用它核方向')
    a = p.parse_args(argv)
    caller = access.issue(a.project, a.session)
    if a.cmd == 'reconcile':
        return reconcile(a.project, caller, a.instruction)
    source = a.batch if a.cmd == 'quote' else a.draft
    body = json.loads((sys.stdin.buffer.read() if source == '-' else Path(source).read_bytes()).decode('utf-8-sig'))
    if a.cmd == 'plan':                                  # request-draft 用的那种文件，或计划正文本身
        if a.level not in plan_levels(a.project, caller):
            raise state.RoleError('{} 没有核验件：{}'.format(a.level, plan_checks.LACKS[a.level]), 'check_missing')
        return plan_check(a.project, caller, a.level)(dict(
            instruction=dict(focus=a.target), report=body if isinstance(body, dict) and 'proposal' in body else dict(proposal=body)))
    saved = isinstance(body, dict) and 'item' in body and 'batch' in body      # request-batch 用的那种文件也收
    return explain(a.project, caller, body['batch'] if saved else body, body['item'] if saved else None)


if __name__ == '__main__':
    try:
        out = main()
    except (ValueError, OSError) as e:
        sys.stderr.buffer.write((json.dumps(dict(error=str(e), code=getattr(e, 'code', type(e).__name__)), ensure_ascii=False) + '\n').encode('utf8'))
        sys.exit(2)
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False, indent=1) + '\n').encode('utf8'))
