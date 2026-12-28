<div align="center">

<h1><img src="docs/assets/ocs-mark.svg" width="360" alt="OCS Harness" /></h1>

[English](README.md) · **简体中文**

**OCS Harness 让 AI 在 OCS 兵棋中担任参谋或对手，帮你比较方案、核算补给与战斗概率，并在授权后通过 VASSAL 执行和回放行动。**

[下载 v1.0 运行包](https://github.com/MYX-de-Altis/OCS-Harness/releases/download/v1.0/OCS-Harness-v1.0.zip) · [快速部署](#install) · [离线演示](#demos) · [使用自己的模型账号](#model) · [实局运行](#game) · [故障排查](#help) · [架构说明](#architecture)

</div>

---

**OCS Harness** 把一局兵棋中的决策、核算和落子分开。玩家选择剧本、席位和授权范围，大模型根据本席可见的资料提出方案，Python 工具核对规则、概率、补给与行动顺序。需要对方反应、玩家批准或补充证据时，系统保留当前请求，等答复后再继续。

<p align="center"><img src="docs/assets/ocs-task.svg" alt="桥头算例。单机空袭造成 DG 或更重结果的概率为 69.68%，后续突击按两条路径加权后满足指定损失判据的概率为 24.67%。" width="100%" /></p>

**图 1　从局部战果到任务判据。** 地图为示意图。数值来自 [T1B 算例](analysis_tools/task_example.json)，可以用[演示二](#demo2)复算。这里的成功只表示突击结果含指定的守方损失代码，能否过桥还要看分损、退却和通路。

> **第一次使用**　有 Python 3.12 就能跑前两个演示，无需模型、模组或 GPU。想用已开通的账号当参谋，请看 [ChatGPT 和 DeepSeek 接入指南](#model)。准备让程序写入 VASSAL 时，请先看平台限制。

<a id="architecture"></a>
## 架构与运行流程

<p align="center"><img src="docs/assets/ocs-architecture.svg" width="100%" alt="席位与模型提交提案，局面与规则工具核算，授权通过后交执行器落子，回执与新状态返回席位。仅规划、缺授权和结果不明均有停点。" /></p>

**图 2　一次决策如何闭环。** 实线表示提案、执行与回执，蓝色虚线表示请求，橙色虚线表示交还控制权。完整回合和单次参谋请求共用核算组件。局部请求只办理指定目标及获准的依赖。

| 阶段 | 输入与处理 | 可检查的输出 |
| --- | --- | --- |
| 启动 | 匹配游戏、剧本、规则、模组及当前盘面 | 启动交接包 `package.json` 与资料指纹 |
| 规划 | L4 总战略 → ORG 划分方向 → L3 方向战略 → L2 回合计划 → L1 战术任务 → L0 行动参数 | 有目标编号、成功条件和资源限制的提案 |
| 核算 | 检查依赖、资源占用、代价、行动权限 | 建议、缺口、待决问题或获准批次 |
| 执行与恢复 | 核对起点、生成动作、回放并对账 | 执行回执、末盘 `.vsav`、回放 `.vlog`。结果不明时先恢复原批次 |

<a id="install"></a>
## 环境要求与三平台部署

| 功能 | Windows | Linux | macOS |
| --- | --- | --- | --- |
| 离线分析、概率核算、示例回放 | Python 3.12 | Python 3.12 | Python 3.12 |
| 启动问答、模型通道、仅规划 | 可用 | 使用相同的 Python 入口 | 使用相同的 Python 入口 |
| VASSAL 原生写盘与回放核验 | 已有 Windows 执行路径 | 请用 Windows 执行端 | 请用 Windows 执行端 |

Linux 和 macOS 的命令按 Bash / Zsh 编写，尚未在这两个系统上完成端到端验证。当前 [执行器](vassal/native.py)和[席位检查](roles/entry.py)会找 `jre/bin/java.exe`。若要自动落子，请从一开始就把正式对局建在 Windows 上。另两端可以独立做分析，或提供兼容的模型服务。仓库没有内置跨机同步服务。

### 1. 获取源码

**下载运行包**　安装 Python 3.12，将 [OCS-Harness-v1.0.zip](https://github.com/MYX-de-Altis/OCS-Harness/releases/download/v1.0/OCS-Harness-v1.0.zip) 解压到一个新目录。保留 `ocs-decision-harness` 和 `ocs-vassal-turn` 两个目录的同级关系。进入 `ocs-decision-harness`，按第 2 步安装依赖，然后跳到第 4 步检查安装。运行包已含第 3 步所需的桥接脚本。

**从 Git 获取源码**　准备 Git 和 Python 3.12。部分路径会向上查找多级父目录，建议在 `D:/OCS/work` 或 `~/OCS/work` 中克隆。已有源码可以直接进入仓库根目录。

```sh
git clone https://github.com/MYX-de-Altis/OCS-Harness.git ocs-decision-harness
cd ocs-decision-harness
```

### 2. 创建独立 Python 环境

选择一个系统执行。下文命令均从仓库根目录运行。重开终端时再次激活环境，并恢复本次需要的环境变量。

**Windows · PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
python -m pip install jsonschema Pillow numpy
```

若终端限制激活脚本，直接把后续命令开头的 `python` 换成 `.\.venv\Scripts\python.exe`。无需调整全局执行策略。

**Linux · Bash**

```bash
# Ubuntu 24.04 示例，其他发行版使用对应的 Python 3.12 和 venv 包
sudo apt-get update
sudo apt-get install -y python3.12 python3.12-venv poppler-utils
python3.12 -m venv .venv
source .venv/bin/activate
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8
python -m pip install jsonschema Pillow numpy
```

**macOS · Zsh**

```zsh
# 使用 Homebrew 时
brew install python@3.12 poppler
"$(brew --prefix python@3.12)/bin/python3.12" -m venv .venv
source .venv/bin/activate
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8
python -m pip install jsonschema Pillow numpy
```

`jsonschema` 校验计划和模型报文，Pillow 负责读图，NumPy 用于部分图像处理。需要从规则 PDF 建索引时，请让 `pdftotext` 在 PATH 中可用。Windows 可单独安装 Poppler 并用 `pdftotext -v` 检查。外接方向规划工具需 Node.js。模型 API 示例只用 Python 标准库。

### 3. 补齐 VASSAL 桥接脚本

只跑三个离线演示可跳过。完整读盘与执行会从**仓库的同级目录**加载三个文件，单独克隆本仓库不会带上它们。若已有匹配版本，请直接核对目录。

```text
work/
├── ocs-decision-harness/       ← 当前目录
│   ├── startup/
│   ├── roles/
│   └── vassal/
└── ocs-vassal-turn/
    └── scripts/
        ├── segment.py
        ├── ledger.py
        └── VerifyGame.java
```

缺少时，下载 [OCS Skill System v2.0.1 的运行包](https://github.com/MYX-de-Altis/ocs-skill-system/releases/download/v2.0.1/ocs-skills-2.0.zip)，将 `ocs-skills-2.0.zip` 放到仓库上一级目录。以下命令先核对固定版本的 SHA-256，成功后再解压到一个新目录。

```sh
python -c "import hashlib,pathlib,zipfile; p=pathlib.Path('../ocs-skills-2.0.zip'); import sys; hashlib.sha256(p.read_bytes()).hexdigest()=='be8f846b3f97b7eef0ca29ea4c744d0e23ceb4ca2538d832188ba0a70bfb8833' or sys.exit('SHA-256 mismatch'); d=p.parent/'ocs-kit-201'; d.mkdir(); zipfile.ZipFile(p).extractall(d)"
python -c "import shutil; shutil.copytree('../ocs-kit-201/.agents/skills/ocs-play/scripts/tools/ocs-vassal-turn','../ocs-vassal-turn')"
```

复制命令遇到已有目录会停止。保留包内的 `LICENSE`。这里只用桥接脚本，不需要把五项技能装进你的智能体。

### 4. 检查安装

```sh
python --version
python -B -c "import jsonschema, PIL, numpy; print('dependencies OK')"
python -B -c "from pathlib import Path; d=Path('../ocs-vassal-turn/scripts'); print('missing:', [n for n in ('segment.py','ledger.py','VerifyGame.java') if not (d/n).is_file()])"
python -B startup/cli.py --help
python -B roles/cli.py roles
```

应看到 `missing: []`、启动命令列表以及 `opponent`、`director`、`observer` 三种角色。这一步不启动 VASSAL，也不请求模型。

<a id="demos"></a>
## 三个可复现的演示

### 演示一 · 单次空袭的结果分布

```sh
python -B -c "from analysis_tools import evaluate; r=evaluate(dict(event='hip_shoot',aircraft=[12],damaged=[6],shift=0)); print({k:format(r[k],'.2%') for k in ('p_flak_hit','p_dg','p_step_loss')})"
```

| 防空命中 | 目标 DG 或更重 | 目标至少损失一步 |
| ---: | ---: | ---: |
| 8.33% | 69.68% | 5.44% |

三个指标可以重叠。把 `aircraft=[12]` 改成其他火力值，观察结果如何变化。更多输入见[批量算例](analysis_tools/examples.json)。

<a id="demo2"></a>
### 演示二 · 先空袭，再突击

```sh
python -B analysis_tools/task_estimate.py analysis_tools/task_example.json
```

程序读取 [任务树](analysis_tools/task_example.json)，分别计算空袭后的两个分支。这里假定突击一定发起，成功条件为有效结果匹配 `DL\d`。

| 分支 | 到达该分支的概率 | 突击攻防值 | 该分支达到判据的概率 |
| --- | ---: | ---: | ---: |
| 目标已混乱 | 301/432 | 10 对 12 | 1049/3888 ≈ 26.98% |
| 目标未混乱 | 131/432 | 10 对 24 | 251/1296 ≈ 19.37% |

查看输出的 `p_success.fraction`，应为 **51799/209952 ≈ 24.67%**。`expected_cost` 列出各账户的期望消耗。计算器不掷正式骰，也不写入游戏存档。

### 演示三 · 回放桥头推演，查看为什么停下

```sh
python -B run.py demo bridge ../ocs-demo-01
python -B run.py status ../ocs-demo-01
```

用浏览器打开 `../ocs-demo-01/index.html`。程序按顺序重放[九条既有输入](bridge/reviews/)，不请求新模型。最终应看到 `09  hold` 和“地面战果待分配，未判让格或推进”。检查 `events/`、`frames/` 和 `policy.json` 可以追溯每一步。重复演示请改用全新的输出目录。

也可下载仓库后直接打开[两步推演](walkthrough/index.html)和[首轮宽搜索](wide/index.html)，比较停在 `hold` 和等待 `observe` 的区别。GitHub 页面展示 HTML 源码，交互查看请用本地浏览器。

<details>
<summary><b>实局对话示例</b>　已接入宿主并选好角色后，可以怎样提问？</summary>

**主导者 · 比较两条补给线**

> 我指挥苏军。只用本席可见资料，比较守住北线铁路和主动后撤两种方案。分别列出本回合的补给消耗、最早能到达的增援及关键未知项。给出建议就停，不落子。

**对弈者 · 约定交接边界**

> 我指挥苏军，你负责轴心国。先核对存档时点和未决事项。按已有授权推进，一旦需要我拦截、反应或分配损失，就给出合法选项并等我答复。不要替我选择。

**观察者 · 比较双方行动**

> 两个席位各自独立推演，最多到当前游戏回合结束。每方行动结束后，按公开视角报告控制区变化、可见损失和下一处停点。不要披露任何一方尚未实施的计划。

这些话用于描述任务。实际能走到哪一步，还取决于已登记的会话、权限、工具和执行器。

</details>

<a id="model"></a>
## 用自己的 ChatGPT 或 DeepSeek 账号玩

**已经开了套餐？先在原来的客户端里登录。** OCS Harness 默认使用 `mailbox`（席位收件箱）。它把本席的问题存下来，你用已登录的模型作答，再把答案交回同一局。使用这个流程无需给 OCS 填 API Key，也无需把账号密码、Cookie 或登录令牌交给任何脚本。

| 我用的账号 | 在哪里回答 | 用量算在哪里 |
| --- | --- | --- |
| ChatGPT Plus / Pro | [Codex](#gpt-account) 或 ChatGPT 网页 | 在 Codex 中看套餐的 Codex 可用额度，在网页中看当前模型的使用限制 |
| DeepSeek 官方账号 | [DeepSeek Harness 桌面端](#deepseek-account) 或 DeepSeek 网页 | 按所选客户端、账号及模型的实际权益结算，先看余额和计费提示 |
| 第三方平台的 DeepSeek 包月套餐 | 在购买套餐的平台选择 DeepSeek，用[手动方式](#mailbox)回答 | 以该平台的套餐范围为准，先确认所选模型在套餐内 |

一次咨询可能需要模型回答多轮。**先用一个席位试一轮**，核对客户端里的用量，再决定是否继续。登录和扣费都由所选客户端处理，OCS 不会自动把聊天套餐兑换成 API 余额。

<a id="gpt-account"></a>
### 示例一 · 用 ChatGPT Plus / Pro 当参谋

1. 按 [Codex CLI 安装指南](https://developers.openai.com/codex/cli/)安装，在 OCS 仓库根目录运行 `codex`。选择 **Sign in with ChatGPT**，用开通套餐的账号完成浏览器授权。已有 Codex 桌面端的玩家也可以直接用它打开此目录。
2. 确认当前账号和工作区。CLI 中输入 `/status` 查看用量，或在 ChatGPT 设置中查看用量。要用订阅额度，请选择 ChatGPT 登录方式。若客户端当前使用 API Key，先切换登录方式。[官方套餐说明](https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan) · [API 计费说明](https://help.openai.com/en/articles/9039756-managing-billing-for-chatgpt-and-the-api-platform)
3. 保留这个会话，另开终端完成[下面的首次咨询](#mailbox)。如果只想用浏览器，登录 [ChatGPT](https://chatgpt.com/)，新开一个仅供本席使用的对话，按手动方式操作即可。

<a id="deepseek-account"></a>
### 示例二 · 用 DeepSeek 账号或包月套餐当参谋

- **在第三方平台买了包月套餐**，就登录购买套餐的平台，选择套餐内的 DeepSeek 模型。先确认页面显示使用套餐次数或额度。第三方权益能否用于其他客户端，由套餐提供方决定。
- **使用 DeepSeek 官方账号**，可以直接登录 [DeepSeek 网页](https://chat.deepseek.com/)。想让客户端帮你读写收件箱，可安装 [DeepSeek Harness（DSH）桌面端](https://www.deepseek.com/zh/harness/)，用账号登录，打开 OCS 仓库并新建本席会话，选择账号可用的 DeepSeek 模型。

两种方式任选其一，继续[首次咨询](#mailbox)。如果页面提示按量扣费、充值或添加 API Key，先查清费用再发送。[DeepSeek 开放平台 API](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)按用量扣余额。DSH 的[默认无界面模式](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/bundle/headless/README.md)也不会沿用桌面登录。

<a id="mailbox"></a>
### 首次咨询 · 让参谋评估北线铁路

**第一步　确认收件箱模式。** 按[实局流程第 1 至 3 步](#game)建局，选主导者、仅规划，登记主会话 `player-01`。以下命令在仓库根目录、已激活 Python 环境且已设置 `$game` 的终端运行，适用于 PowerShell、Bash 和 Zsh。

```sh
python -B -c "import sys; from roles.integration.model_channel import load_config; print(load_config(sys.argv[1])['mode'])" "$game"
```

预期输出 `mailbox`。此检查不调用模型。如果显示 `command`，先不要发起咨询。检查 `OCS_MODEL_CHANNEL` 指向的配置和对局目录的 `model-channel.json`，前者优先。新局两者都不设置即为 `mailbox`，也可以在生效的配置中明确写 `{"mode":"mailbox"}`。已有待决请求的对局先处理原请求。

**第二步　发起咨询。** 按[实局流程第 4 步](#consult)保存 `ask.json` 并执行一次 `request`。当 `rail-01` 进入 `waiting` 时，选下面一种方式回答。不要两种都做。

**方式 A · 让 Codex 或 DSH 桌面会话代办。** 如果客户端有本地终端和文件权限，把下面这段发给已登录的会话。将示例目录换成真实绝对路径，确认客户端可使用仓库的 Python 环境，且有权读写本席的答复文件。新会话通常看不到另一个终端里的 `$game`。

```text
请为我的 OCS 对局 D:/OCS/games/axis-01 处理一次北线铁路咨询。
使用仓库的 Python 环境，按 README“首次咨询”里的收件箱命令操作。
只处理 player-01 当前待答的一轮。先查 pending，若为空或无法确定对应请求就停下问我。
用 show 读取完整问题，只依据本席收到的内容作答，不读取对方资料，不调用其他模型。
按问题要求的格式把答案原文保存为本轮独立的 UTF-8 文本，用同一个 key 交回 reply。
用原 ask.json 续办一次，报告 rail-01 的 request-status，然后停止。
不代替玩家批准，不掷骰，不写游戏存档。
```

**方式 B · 在网页或 App 中手动回答。** 先列出本席待答的请求。把后续命令中的 `KEY` 换成对应条目的 `key`，它和咨询编号 `rail-01` 用途不同。

```sh
python -B roles/integration/model_channel.py pending "$game" --session player-01
python -B roles/integration/model_channel.py show "$game" KEY --session player-01
```

把 `show` 的完整输出粘贴到本席专用对话，要求模型严格按原文指定的格式回答。只分享获准发送的本席内容，无须上传存档或整个对局目录。把答案原文保存为对局目录中的 UTF-8 文件 `reply-01.txt`，不要加说明、Markdown 围栏或 `raw` 外壳。确认文件对应本轮，再逐条运行。

```sh
python -B roles/integration/model_channel.py reply "$game" KEY "$game/reply-01.txt" --session player-01
python -B roles/cli.py request "$game" "$game/ask.json" --session player-01
python -B roles/cli.py request-status "$game" rail-01 --session player-01
```

**第三步　核对结果。** `reply` 返回 `state: done` 表示本轮答复已收下。以 `request-status` 为准，拿到建议后检查两条方案的补给约束和风险。若再次等待模型，重新查 `pending`，用新一轮的 `key` 和新文件名，续办仍用原 `ask.json`。如果列表为空，查看停因，可能在等玩家、对手或证据。额度耗尽时保留原请求，等额度恢复后继续。

> **账号模式无需运行 `ping`。** 它只测外部命令，未指定配置时可能调用本机 Claude 并产生费用。当前 [OCS 模型通道](roles/integration/model_channel.py)没有内置 GPT 或 DeepSeek 账号登录按钮，收件箱模式每轮都需要玩家或已登录的客户端参与。

<details>
<summary><b>进阶 · 已有独立 API 或自建模型服务时使用 command</b>（仅用聊天套餐可跳过）</summary>

以下示例需要独立的推理服务。只有供应商明确提供 API 权益时，才可使用相应额度。请勿将网页登录凭据当作 API Key。


下面的示例适用于接受非流式 `POST /v1/chat/completions` 并返回 `choices[0].message.content` 的服务。使用其他协议时，替换示例中的 `chat` 函数即可。每轮只发 `text` 中的本席请求，不传整个项目目录。请求中可能仍包含己方计划，只使用获准接收这些数据的服务。

<details>
<summary><b>1. 保存适配器</b>　将下面的 Python 代码保存为仓库上一级的 <code>ocs-peer.py</code></summary>

```python
import http.client
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit


def chat(model, text):
    u = urlsplit(os.environ["OCS_CHAT_URL"])
    if u.username or u.password or u.query or u.fragment or not u.hostname:
        raise ValueError("Use a complete endpoint without credentials or query parameters")
    if u.scheme == "https":
        connection = http.client.HTTPSConnection
    elif u.scheme == "http" and u.hostname in {"localhost", "127.0.0.1", "::1"}:
        connection = http.client.HTTPConnection
    else:
        raise ValueError("Use HTTPS for remote endpoints")
    headers = {"Content-Type": "application/json"}
    key = os.environ.get("OCS_CHAT_KEY")
    if key:
        headers["Authorization"] = "Bearer " + key
    payload = {"model": model, "stream": False,
               "messages": [{"role": "user", "content": text}]}
    conn = connection(u.hostname, u.port, timeout=120)
    try:
        conn.request("POST", u.path, json.dumps(payload).encode("utf-8"), headers)
        res = conn.getresponse()
        if res.status != 200:
            raise RuntimeError("HTTP " + str(res.status))
        content = json.loads(res.read())["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Missing text response")
        return content
    finally:
        conn.close()


if __name__ == "__main__":
    if sys.argv[1:2] == ["config"]:
        _, _, dest, model = sys.argv
        cfg = {"mode": "command", "model": model,
               "argv": [sys.executable, "-B", str(Path(__file__).resolve())],
               "wait_s": 150, "peer_timeout_s": 180, "retries": 0}
        with open(dest, "x", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    else:
        msg = json.load(sys.stdin.buffer)
        if msg["schema"] != "ocs.model_request/1":
            raise ValueError("Unexpected request schema")
        print(json.dumps({"raw": chat(msg["model"], msg["text"])}))
```

</details>

**2. 生成通道配置。** 把 `my-model` 换成推理服务实际提供的模型 ID。在已激活的 Python 环境中运行一次。命令会记下解释器和适配器的绝对路径，因为外部命令在临时空目录中运行。配置文件已存在时，请换一个新文件名。

```sh
python -B ../ocs-peer.py config ../ocs-channel.json my-model
```

**3. 指定服务。** 假设本机服务已监听 `127.0.0.1:8000`。按实际端口替换完整 URL。远端服务请使用 HTTPS。若服务需要 Bearer 凭据，通过本机凭据管理器向当前进程注入 `OCS_CHAT_KEY`，不要把密钥写进脚本、配置、命令参数或仓库。

Windows PowerShell

```powershell
$env:OCS_MODEL_CHANNEL = (Resolve-Path '../ocs-channel.json').Path
$env:OCS_CHAT_URL = 'http://127.0.0.1:8000/v1/chat/completions'
```

Linux / macOS

```bash
export OCS_MODEL_CHANNEL="$(cd .. && pwd)/ocs-channel.json"
export OCS_CHAT_URL='http://127.0.0.1:8000/v1/chat/completions'
```

**4. 检查通道。** 先验证配置和命令路径，这一步不发请求。

```sh
python -B -c "from roles.integration.model_channel import load_config,peer_argv; c=load_config(); print(c['mode'],c['model'],peer_argv(c)[0])"
```

确认服务和计费后再运行下一条。它会真实请求一次模型。应看到 `ok: true`、`state: done`，并核对 `raw` 是否为“收到”。这只验证通道，正式请求还要通过结构和权限检查。

```sh
python -B roles/integration/model_channel.py ping --config ../ocs-channel.json
```

> **不要省略配置直接试 ping。** 若既未传 `--config` 也未设置 `OCS_MODEL_CHANNEL`，`ping` 默认会尝试本机 Claude 命令。正常对局查找配置的顺序是环境变量 → 对局目录的 `model-channel.json` → `mailbox`。更换通道前先处置原来的待决请求。

</details>

<details>
<summary><b>已有 CLI、完整回合及多席位接入</b></summary>

- 自有 CLI 采用 `{"mode":"command","model":"my-model","argv":["/absolute/path/to/peer"]}`。标准输入为一个 UTF-8 JSON 对象，包含 `schema`（`ocs.model_request/1`）、`id`、`n`、`model` 和 `text`。标准输出只写 `{"raw":"模型原文"}`，可附整数 `tokens_in` 和 `tokens_out`。启动命令继承环境变量，仅运行可信程序。
- 主机按请求编号及轮次登记。`wait_s` 到期可能只是暂时未返回。先查询 `status`，不要换编号重发。只有确认从未送达时才允许程序返回 `{"error":{"retry":true}}`。外部命令的标准错误不会出现在登记里。
- `roles/cli.py request` 有默认局部宿主。完整回合的 `roles/cli.py run` 还需要可信 `--host 模块:工厂` 提供 `seat_callbacks`、核算和回执处理。按[宿主适配器](host_adapter/README.md)组装，用 `ch = model_channel.open_channel(project, caller)`，将 `ch.respond` 和 `ch.recall` 分别接到 `SeatHost` 的 `respond` 与 `recover`。
- 观察者需要协调者和两个隔离席位。为每席使用独立上下文，确保私有日志和模型历史互不可见，才可在对局的 `session-host.json` 中声明 `{"isolation":"context"}` 并复用已配置的通道。这个声明本身不提供隔离。详见[会话宿主](roles/integration/README.md#会话宿主)。

</details>

<a id="game"></a>
## 从存档开始一局

### 1. 准备资料与工作目录

准备合法取得的 `.vmod`、游戏专规、剧本书和开局资料。接续棋局时先在 VASSAL 保存最新 `.vsav`，记录当前回合、阶段、先手、天气及待决事项。客户端里尚未保存的走子不会出现在输入中。

把资料集中到专用目录。每一局使用独立且可写的目录，避免把存档、口令和私有战役记录放进源码树。下列两个变量在本节和上文的代答命令中通用。在所用终端依次执行对应行的两条赋值命令。

| 系统 | 资料目录 | 新对局目录 |
| --- | --- | --- |
| PowerShell | `$files = 'D:/OCS/input'` | `$game = 'D:/OCS/games/axis-01'` |
| Bash / Zsh | `files="$HOME/OCS/input"` | `game="$HOME/OCS/games/axis-01"` |

<details>
<summary><b>Windows 原生执行准备</b>　仅分析或手工走子可跳过</summary>

当前原生执行针对无隐藏信息的 **Case Blue & GB II 6.22.0**。本项目记录的实测组合为 VASSAL 3.8.4 与该模组。安装带 `javac` 的 JDK，将其 `bin` 加入 PATH，并将下面的路径改为实际安装目录。

```powershell
$env:OCS_VASSAL = 'C:/Program Files/VASSAL-3.8.4'
javac -version
Test-Path "$env:OCS_VASSAL/lib/Vengine.jar"
Test-Path "$env:OCS_VASSAL/jre/bin/java.exe"
python -B -c "from vassal import native; print(native.engines())"
```

两次文件检查都应返回 `True`。引擎不得早于模组的保存版本。当前盘面还需符合数据包、地形及区域标定要求。进场后检查 `brief` 的 `executor` 和缺口提示，确认已登记可用的执行账。真实写入前请通读[执行、恢复与核验](vassal/README.md)。

</details>

### 2. 初始化并封存资料

```sh
python -B startup/cli.py init "$game" --search "$files"
python -B startup/cli.py next "$game"
```

首次通常会得到 `kind=ASK`、`step=game`。当提示确实在问游戏名称时，下面的命令读取当前编号并生成第一份答复。示例名称按实际游戏修改。

```sh
python -B startup/cli.py next "$game" | python -c "import json,sys; s=json.load(sys.stdin); assert s['step']=='game'; print(json.dumps(dict(id=s['id'],game='Case Blue & GB II')))" | python -B startup/cli.py report "$game" -
python -B startup/cli.py next "$game"
```

第二步回答剧本。把下例中的编号、名称和路径改成实际值，在对局目录内将答案保存为 `answer.json`。从开局开始时删除 `current` 字段。

```json
{
  "id": "替换成当前指令的 id",
  "scenario": {"id": "剧本编号", "title": "剧本名称"},
  "current": "D:/OCS/input/start.vsav"
}
```

```sh
python -B startup/cli.py report "$game" "$game/answer.json"
python -B startup/cli.py next "$game"
```

每一轮都按新的 `reply` 模板填写，原样带回 `id`。轮到模型读资料时，由上层会话处理并附上来源页码。找不到依据的内容保留为未知。启动流程还会核对胜利条件、增援、地图、算子、数据包和入场时点。完整字段见[启动与中途入局](startup/README.md)。

当 `next` 返回 `DONE` 时运行以下检查。只有 `ready` 为 `true` 且 `problems` 为空才继续。

```sh
python -B startup/cli.py verify "$game"
python -B roles/cli.py roles "$game"
```

### 3. 选择角色

| 模式 | 谁指挥 | 停点示例 |
| --- | --- | --- |
| **主导者** `director` | 你指挥己方，AI 就指定问题提供参谋建议 | 一项咨询办完即停 |
| **对弈者** `opponent` | AI 指挥受托的一方，你指挥另一方 | 需要你反应、分损或作决定时停 |
| **观察者** `observer` | 两个独立席位推演，协调者按可见范围报告 | 每方回合结束汇报，达到约定终点后停 |

首次建议从主导者开始。按 `roles` 输出替换阵营名。下文的咨询示例沿用这个选择。

```sh
python -B roles/cli.py enter "$game" director --side Allied --permission plan_only
python -B roles/cli.py register-main "$game" player-01
python -B roles/cli.py brief "$game"
python -B roles/cli.py stops "$game"
```

<details>
<summary><b>另外两种进场方式</b>　每个新对局只选一种</summary>

```sh
# 对弈者。--side 指 AI 执掌的一方
python -B roles/cli.py enter "$game" opponent --side Axis --permission plan_only

# 观察者。先配置三个隔离会话
python -B roles/cli.py enter "$game" observer --permission plan_only
```

示例显式限制为仅规划。对弈者和观察者省略权限参数时默认可执行，主导者默认仅规划。`enter` 负责建立席位，完整回合仍需宿主驱动。换边、授权和解除仅规划的条件见[角色命令](roles/README.md#命令行)。

</details>

<a id="consult"></a>
### 4. 发起一次有边界的模型咨询

将下例保存为对局目录中的 `ask.json`。示例对应第 1 回合，其他回合请把 `L2:1` 改成当前有效的计划键。每个新问题使用新编号，原问题续办沿用原编号。默认工具范围为空，这次只按现有证据提出建议。

```json
{
  "request_id": "rail-01",
  "kind": "consult",
  "level": "L2",
  "target": "L2:1",
  "objective": "评估本回合保住北线铁路的两种方案。列出补给约束、风险和缺失证据。只分析，不落子。",
  "limits": {
    "steps": 12, "decisions": 6, "requests": 8,
    "tools": 2, "depth": 3, "elapsed_ms": 600000
  }
}
```

```sh
python -B roles/cli.py request "$game" "$game/ask.json" --session player-01
python -B roles/cli.py request-status "$game" rail-01 --session player-01
```

- **需要模型答复**　使用自己的 ChatGPT 或 DeepSeek 账号时，按[收件箱流程第二步](#mailbox)交回答复。使用 `command` 时等原调用返回，再用同一份 `ask.json` 续办。
- **需要真人决定**　检查 `pending` 和 `accepts`，只提交玩家本次的真实选择。模型文本、天气假设和计划草稿不能充当批准。
- **拿到建议**　检查依据、补给账和未决风险。咨询到此结束。若要发布计划或执行单项指令，另走[保存批次、批准、核销](roles/README.md#命令行里执行一批)流程。

### 5. 恢复与回看

重开终端后先恢复 Python 环境、原对局路径和必要的模型配置。运行 `brief`、`stops` 及原编号的 `request-status`，不要重复 `init` 或 `enter`。若执行结果不明，先核对执行账和回执，避免重复支付、重掷或重复落子。

有正式输出时，从 `brief` 的 `latest_save` 找到最新盘面。用 VASSAL 打开 `.vsav` 续局，或用 `.vlog` 查看行动过程。默认保留原存档。换角色或阵营前暂停，并为新视角提供独立会话。

<a id="help"></a>
## 故障排查

| 现象 | 优先检查 |
| --- | --- |
| 找不到 `segment.py`、`ledger.py` 或 `VerifyGame.java` | 确认 `ocs-vassal-turn` 与本仓库同级，三个文件位于其 `scripts/` 下。 |
| `No module named jsonschema` 或 `PIL` | 用 `python -c "import sys; print(sys.executable)"` 确认解释器，在同一环境中用 `python -m pip` 安装。 |
| 回放出现 `wrong step or stale response` | 用 Python 3.12 和未修改的 `bridge/` 重新跑到新目录。 |
| 已登录账号，但 `pending` 为空 | 确认对局路径和会话名，检查 `request-status`。已通过 `command` 发出的请求不能改由收件箱交回。 |
| `ping` 找不到命令或没有 `raw` | 检查绝对路径、模型 ID、完整 API 地址和环境变量。外部命令必须只在标准输出写一个 JSON 对象。 |
| `waiting`、`held` 或 `confirmation_required` | 查本席的 `pending` 和 `request-status`，区分等模型、资料不足与等玩家。不要连续重试。 |
| `host_missing` 或 `no_isolation` | 检查所选入口要求的宿主回调及隔离配置。单独配置模型通道不会提供完整回合宿主。 |
| `verify` 不通过或没有可用的写入入口 | 检查封存文件、模组版本、引擎路径、JDK 和已登记的执行账。先保留只读分析能力。 |

## 使用指南与示例

| 我想做什么 | 入口 |
| --- | --- |
| 创建对局、读取盘面、切换角色 | [启动交接](startup/OUTPUT.md) · [盘面读取](perception/README.md) · [角色与授权](roles/README.md) |
| 接入模型与工具 | [模型通道](roles/integration/README.md) · [模型协议](model/README.md) · [工具目录](tools/README.md) |
| 制订计划、计算、执行和复盘 | [计划](planning/README.md) · [计算器](analysis_tools/README.md) · [主循环](loop/README.md) · [执行与回放](vassal/README.md) · [复盘](review/README.md) |
| 按格统计补给 | [示例脚本](examples/stock_by_hex.py) |

在仓库根目录运行 `python -B examples/stock_by_hex.py`，可查看位置已知、空格、跨图幅和位置不明时的补给统计。无法定位的算子可能影响结果，此时程序会说明原因。

游戏模组、规则书和玩家存档由使用者自行准备。

## 许可证

OCS Harness 采用 [MIT 许可证](LICENSE)。运行包包含的 VASSAL 桥接脚本来自 [OCS Skill System v2.0.1](https://github.com/MYX-de-Altis/ocs-skill-system/releases/tag/v2.0.1)，对应的 MIT 许可保存在 `ocs-vassal-turn/LICENSE`。游戏模组、规则书和第三方软件由使用者另行准备，使用时请遵守各自的许可条款。
