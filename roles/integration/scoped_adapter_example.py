"""局部请求的宿主工厂模板：部署方照它写自己的模块，接上模型通道、报价工具和真人确认通道。

  python -B roles/cli.py request-batch 项目 编号 批次.json --session 会话 --host 你的模块:open_host
  python -B roles/cli.py request-grant 项目 编号 --reason 用户原话 --session 会话 --host 你的模块:open_host
  python -B roles/cli.py request 项目 请求.json --session 会话 --host 你的模块:open_host
  python -B roles/cli.py request-answer 项目 编号 裁决.json --session 会话 --host 你的模块:open_host
  python -B loop/cli.py scoped-start 项目 spec.json --host 你的模块:open_host

用法：把本文件复制成本工程内的一个新模块，再把下面返回 None 的函数换成自己的实现。命令行只收工程目录内的模块。
还没有接的函数保持返回 None，请求走到那一步就照实停下，停因写在各函数的说明里。不要用固定答复顶替：答复会当成真的模型意见、
真的报价、真的用户确认写进对局记录。

四样东西本局自己有登记，这里不必给：盘面数据包目录、正式写入入口、本回合计划、影响判定（条件见 roles/scoped_host.py 开头）。
正式写入入口靠 roles/cli.py enter 建局时登记的执行账，没有登记成的原因在 brief 的 executor.reason。
要换掉它们，在 build 的返回值里另给 board、gate、plan、impact。
"""
from roles.scoped_host import factory


def model_channel(project, caller):
    """模型通道，返回 (respond, recall)。没有 respond 时咨询停在 model_transport_missing。

    respond(text, did, n)   把 text 原样发给模型，返回 dict(raw=模型答复原文[, tokens_in=, tokens_out=, seconds=])。
                            没有等到答复时返回 None 或抛 TimeoutError、ConnectionError，不要自己重发
    recall(did, n)          按派发编号 did 和次数 n 取回那一次已发出请求的原答复，格式同上，取不到返回 None。通道不能回查时
                            让 recall 为 None，没有等到答复的请求就一直停在 waiting
    """
    return None, None


def price(project, caller):
    """报价工具，返回 cost(payload)。没有它时签发授权和执行都停在 check_missing，不会落子。授权的操作和额度也取自这里。

    payload['instruction'] 是完整的正式指令（含批次）。返回这一批的资源账：
      dict(operation='move', reserve={'T': 1}, move={'T': 1}, spend={}, by='tool:你的工具名')
    reserve 是预留总额，move 是换地方而没有消耗的，spend 是真正消耗的。算不出来就抛 ValueError，不要估。
    """
    return None


def plan_checks(project, caller):
    """计划和批次的核验工具，返回 {'check:L1': fn, 'check:L2': fn, ...}。fn(payload) 返回 dict(ok=真假, by='tool:名称'[, defects=[...]])。
    缺了哪一级，那一级的计划发布停在 check_missing。"""
    return {}


def human_channel(project, caller):
    """真人确认通道，返回 vouch(source)。没有它时一律不收人工定论（user_unconfirmed）。单次授权、长期执行权、指定子任务不经它，由 roles.authorization.check_user 凭用户原话和口令核对。

    source 是 {kind, side, game_id, session_id, epoch}。要按自己的消息通道核实：这个会话里确有真人刚刚说了这个结论或批准。核实了返回
    True，其他任何值都算没有核实。命令行参数、模型转述和 JSON 里的自述都不能作依据。
    """
    return None


def player_token(project, caller):
    """玩家口令的来源，返回 token()。只有席位配置了口令才用得到，每次用时当场向玩家取，不要写进文件。
    也可以不给，改用 roles/cli.py request-verdict、request-grant 的 --token。"""
    return None


def build(project, caller):
    respond, recall = model_channel(project, caller)
    checks, cost = dict(plan_checks(project, caller)), price(project, caller)
    if cost is not None:
        checks['cost'] = cost
    return dict(respond=respond, recall=recall, checks=checks, vouch=human_channel(project, caller),
                token=player_token(project, caller))


open_host = factory(build)
