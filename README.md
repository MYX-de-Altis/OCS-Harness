<div align="center">

<h1><img src="docs/assets/ocs-mark.svg" width="360" alt="OCS Harness" /></h1>

**English** · [简体中文](README.zh-CN.md)

**OCS Harness lets AI act as your staff officer or opponent in Operational Combat Series wargames, comparing plans, checking supply and combat odds, and executing and replaying authorized moves in VASSAL.**

[Download v1.0](https://github.com/MYX-de-Altis/OCS-Harness/releases/download/v1.0/OCS-Harness-v1.0.zip) · [Install](#install) · [Demos](#demos) · [Connect a model](#model) · [Start a game](#game) · [Troubleshooting](#help) · [Architecture](#architecture)

</div>

---

You choose a scenario, assign each seat and decide what the AI may do. The model proposes a plan using only the information available to its seat. Python tools check the rules, probabilities, supply costs and order of actions. When a move needs a reaction, approval or more evidence, the harness saves the request and waits.

<p align="center"><img src="docs/assets/ocs-task.svg" alt="Bridgehead example. An air strike has a 69.68% chance of DG or worse. The follow-up attack has a 24.67% chance of meeting its loss criterion." width="100%" /></p>

**Figure 1. What counts as success?** In the [T1B example](analysis_tools/task_example.json), success means the attack produces a specified defender loss code. Crossing the bridge still depends on loss allocation, retreats and the route. The map is schematic. [Reproduce the calculation](#demo2).

> **New here?** Try the first two demos with Python 3.12. They run without a model, game module or GPU. For advice from a model you already use, see [ChatGPT and DeepSeek](#model). Check the platform requirements before writing VASSAL saves.

<a id="architecture"></a>
## How a decision becomes a move

<p align="center"><img src="docs/assets/ocs-architecture.svg" width="100%" alt="Seats propose actions. Rules and board tools check them. Authorized actions go to the executor, which returns receipts and the updated state." /></p>

**Figure 2. The decision cycle.** Solid lines trace proposals, execution and receipts. Blue dashes show requests and orange dashes show control returning to a player. A single consultation uses the same checks as a full turn, limited to the stated objective and its permitted dependencies.

| Stage | What happens | What you can inspect |
| --- | --- | --- |
| Setup | Match the game, scenario, rules, module and board state | Startup package `package.json` and file fingerprints |
| Planning | L4 overall strategy → ORG sectors → L3 sector strategy → L2 turn plan → L1 tactical task → L0 action parameters | Objectives, success criteria and resource limits |
| Checks | Verify dependencies, resource commitments, costs and permissions | Advice, missing information, pending decisions or an authorized batch |
| Execution and recovery | Verify the starting position, generate moves, replay and reconcile | Receipts, final `.vsav` and replay `.vlog`. Recover the original batch first if the result is uncertain. |

<a id="install"></a>
## Installation

| Feature | Windows | Linux | macOS |
| --- | --- | --- | --- |
| Offline analysis, probability calculations and demo replay | Python 3.12 | Python 3.12 | Python 3.12 |
| Setup, model connections and planning | Supported | Same Python entry points | Same Python entry points |
| Native VASSAL moves and replay verification | Windows executor | Use a Windows executor | Use a Windows executor |

The [executor](vassal/native.py) and [seat checks](roles/entry.py) look for `jre/bin/java.exe`. For automatic moves, start the game on Windows. Linux and macOS can run analysis independently or host a compatible model service. The Bash and Zsh instructions have not been tested end to end on those platforms. There is no built-in synchronization between machines.

### 1. Get OCS Harness

**Release ZIP.** Install Python 3.12 and extract [OCS-Harness-v1.0.zip](https://github.com/MYX-de-Altis/OCS-Harness/releases/download/v1.0/OCS-Harness-v1.0.zip) into a new directory. Keep `ocs-decision-harness` and `ocs-vassal-turn` side by side. Open a terminal in `ocs-decision-harness`, follow step 2 and skip to step 4. The ZIP includes the bridge scripts.

**Git clone.** Install Git and Python 3.12. Some tools look several directories up the tree. Start in a directory such as `D:/OCS/work` or `~/OCS/work`.

```sh
git clone https://github.com/MYX-de-Altis/OCS-Harness.git ocs-decision-harness
cd ocs-decision-harness
```

### 2. Create a Python environment

Run the commands for your platform from the repository root. In a new terminal, activate the environment again and restore any environment variables you need.

**Windows · PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
python -m pip install jsonschema Pillow numpy
```

If PowerShell blocks activation, use `.\.venv\Scripts\python.exe` in place of `python`. You can leave the system execution policy unchanged.

**Linux · Bash**

```bash
# Ubuntu 24.04. Adapt the Python 3.12 and venv packages for other distributions.
sudo apt-get update
sudo apt-get install -y python3.12 python3.12-venv poppler-utils
python3.12 -m venv .venv
source .venv/bin/activate
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8
python -m pip install jsonschema Pillow numpy
```

**macOS · Zsh**

```zsh
# With Homebrew
brew install python@3.12 poppler
"$(brew --prefix python@3.12)/bin/python3.12" -m venv .venv
source .venv/bin/activate
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8
python -m pip install jsonschema Pillow numpy
```

`jsonschema` checks plans and model messages. Pillow and NumPy handle images. To index rulebooks, put Poppler’s `pdftotext` on your PATH and check it with `pdftotext -v`. The sector planning tools use Node.js. The API adapter below uses only the Python standard library.

### 3. Add the VASSAL bridge if you cloned the repository

Skip this step for the three offline demos or if you downloaded the release ZIP. Reading and executing full positions requires three files in a sibling directory.

```text
work/
├── ocs-decision-harness/       ← current directory
│   ├── startup/
│   ├── roles/
│   └── vassal/
└── ocs-vassal-turn/
    └── scripts/
        ├── segment.py
        ├── ledger.py
        └── VerifyGame.java
```

If they are missing, save [OCS Skill System v2.0.1](https://github.com/MYX-de-Altis/ocs-skill-system/releases/download/v2.0.1/ocs-skills-2.0.zip) as `ocs-skills-2.0.zip` in the parent directory. These commands verify the pinned SHA-256 before extraction.

```sh
python -c "import hashlib,pathlib,zipfile; p=pathlib.Path('../ocs-skills-2.0.zip'); import sys; hashlib.sha256(p.read_bytes()).hexdigest()=='be8f846b3f97b7eef0ca29ea4c744d0e23ceb4ca2538d832188ba0a70bfb8833' or sys.exit('SHA-256 mismatch'); d=p.parent/'ocs-kit-201'; d.mkdir(); zipfile.ZipFile(p).extractall(d)"
python -c "import shutil; shutil.copytree('../ocs-kit-201/.agents/skills/ocs-play/scripts/tools/ocs-vassal-turn','../ocs-vassal-turn')"
```

The copy stops if the destination exists. Keep the package’s `LICENSE`. You only need the bridge scripts and can skip installing the five agent skills.

### 4. Check your installation

```sh
python --version
python -B -c "import jsonschema, PIL, numpy; print('dependencies OK')"
python -B -c "from pathlib import Path; d=Path('../ocs-vassal-turn/scripts'); print('missing:', [n for n in ('segment.py','ledger.py','VerifyGame.java') if not (d/n).is_file()])"
python -B startup/cli.py --help
python -B roles/cli.py roles
```

With the bridge installed, expect `missing: []`, the startup commands and the roles `opponent`, `director` and `observer`. This check runs without starting VASSAL or calling a model.

<a id="demos"></a>
## Three offline demos

### 1. Check the odds of an air strike

```sh
python -B -c "from analysis_tools import evaluate; r=evaluate(dict(event='hip_shoot',aircraft=[12],damaged=[6],shift=0)); print({k:format(r[k],'.2%') for k in ('p_flak_hit','p_dg','p_step_loss')})"
```

| Flak hit | DG or worse | At least one step lost |
| ---: | ---: | ---: |
| 8.33% | 69.68% | 5.44% |

These outcomes can overlap. Change `aircraft=[12]` to try another strength or explore the [batch examples](analysis_tools/examples.json).

<a id="demo2"></a>
### 2. Follow an air strike with a ground attack

```sh
python -B analysis_tools/task_estimate.py analysis_tools/task_example.json
```

The [task tree](analysis_tools/task_example.json) assumes the attack goes ahead in either branch. A result matching `DL\d` counts as success.

| Target after the strike | Branch probability | Attack vs. defense | Chance of success in this branch |
| --- | ---: | ---: | ---: |
| Disorganized | 301/432 | 10 vs. 12 | 1049/3888 ≈ 26.98% |
| Still organized | 131/432 | 10 vs. 24 | 251/1296 ≈ 19.37% |

Expect `p_success.fraction` to be **51799/209952 ≈ 24.67%**. `expected_cost` breaks down the expected expenditure by account. The calculator leaves official dice and game saves untouched.

### 3. Replay a bridgehead decision and inspect the stop

```sh
python -B run.py demo bridge ../ocs-demo-01
python -B run.py status ../ocs-demo-01
```

Open `../ocs-demo-01/index.html` in a browser. The demo replays [nine saved inputs](bridge/reviews/) without calling a model. It ends at `09  hold` because ground combat losses still need allocation before a retreat or advance can be resolved. Trace the decision in `events/`, `frames/` and `policy.json`. Use a fresh directory for each run.

Open the [two-step replay](walkthrough/index.html) and [first-round search](wide/index.html) locally to compare `hold` and `observe`. GitHub displays the HTML source.

<details>
<summary><b>Example prompts for each role</b></summary>

**Director**

> I command the Soviets. Use only what my seat can see. Compare holding the northern railway with withdrawing. List this turn’s supply costs, earliest reinforcements and key unknowns for each option. Stop after your recommendation.

**Opponent**

> I command the Soviets and you command the Axis. Check the saved turn and pending decisions. Proceed within your authority. When I must intercept, react or allocate losses, show my legal choices and wait for me.

**Observer**

> Run two isolated seats through the end of this game turn. After each side finishes, report publicly visible changes in control, losses and the next stop. Keep unexecuted plans private.

Your registered sessions, permissions, tools and executor determine which actions are available.

</details>

<a id="model"></a>
## Use your ChatGPT or DeepSeek account

Sign in to your usual client. In the default `mailbox` mode, OCS saves a question for one seat. You answer in the signed-in client and return the reply to the same game. Keep passwords, cookies and login tokens out of scripts. This workflow requires no API key.

| Account | Where to answer | Where to check usage |
| --- | --- | --- |
| ChatGPT Plus or Pro | [Codex](#gpt-account) or ChatGPT on the web | Codex allowance or the active chat model’s limits |
| DeepSeek | [DeepSeek Harness desktop](#deepseek-account) or DeepSeek on the web | Your client’s balance, plan and billing prompts |
| Third-party DeepSeek subscription | Use the model on your provider’s platform and [reply manually](#mailbox) | Confirm the model is included in that plan |

A consultation may take several exchanges. Start with one seat and one exchange, then check usage in your client. Chat subscriptions do not automatically provide API credit.

<a id="gpt-account"></a>
### ChatGPT Plus or Pro

1. [Install Codex CLI](https://developers.openai.com/codex/cli/), run `codex` in the repository root and choose **Sign in with ChatGPT**. Complete the browser authorization with your subscribed account. Alternatively, open this folder in the Codex desktop app.
2. Check your account and workspace. Use `/status` in the CLI or check usage in ChatGPT settings. To use a subscription, select ChatGPT sign-in instead of API key billing. See [plan usage](https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan) and [API billing](https://help.openai.com/en/articles/9039756-managing-billing-for-chatgpt-and-the-api-platform).
3. Keep the session open and use a second terminal for the [first consultation](#mailbox). For the manual workflow, open a dedicated [ChatGPT](https://chatgpt.com/) conversation for this seat.

<a id="deepseek-account"></a>
### DeepSeek accounts and subscriptions

- With a third-party plan, sign in where you purchased it. Select an included model and check whether the request uses your allowance. Portability depends on your provider.
- With a DeepSeek account, sign in on the [web](https://chat.deepseek.com/) or open the repository in [DeepSeek Harness (DSH) desktop](https://www.deepseek.com/zh/harness/). Create a session for this seat and choose an available model.

Continue to the [first consultation](#mailbox). Check costs before accepting a metered request, top-up or API key prompt. The [DeepSeek API](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/) bills by usage. The [default headless DSH mode](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/bundle/headless/README.md) does not inherit desktop sign-in.

<a id="mailbox"></a>
### First consultation · Should we hold the northern railway?

**Step 1. Confirm mailbox mode.** Complete [game setup steps 1–3](#game) as a planning-only director and register `player-01`. Run the following commands from the repository root with your Python environment active and `$game` set. They work in PowerShell, Bash and Zsh.

```sh
python -B -c "import sys; from roles.integration.model_channel import load_config; print(load_config(sys.argv[1])['mode'])" "$game"
```

Expect `mailbox`. This check makes no model call. If it prints `command`, check `OCS_MODEL_CHANNEL` first, then `model-channel.json` in the game directory. For a new game, leave both unset or set `{"mode":"mailbox"}` in the active configuration. Resolve any pending request before switching channels.

**Step 2. Ask for advice.** Save `ask.json` and run `request` once as shown in [step 4](#consult). When `rail-01` enters `waiting`, choose **one** reply method.

**A. Use a signed-in Codex or DSH session.** The client needs terminal access, the project Python environment and permission to read and write this seat’s replies. Replace the path with an absolute path. A separate session may not inherit `$game`.

```text
Handle one northern railway consultation for D:/OCS/games/axis-01.
Use the project Python environment and the mailbox commands in this README.
Check pending for player-01. If the request is missing or ambiguous, stop and ask me.
Use show to read the full question. Use only this seat's input. Do not read
the other side's files or call another model.
Save the exact reply in the requested format to a new UTF-8 file for this round.
Submit it with reply using the same key. Resume once with the original ask.json.
Report request-status for rail-01 and stop. Do not approve, roll dice or write saves.
```

**B. Reply manually in a browser or app.** Replace `KEY` with the entry’s `key`. The consultation ID `rail-01` serves a different purpose.

```sh
python -B roles/integration/model_channel.py pending "$game" --session player-01
python -B roles/integration/model_channel.py show "$game" KEY --session player-01
```

Paste the full `show` output into this seat’s conversation and ask for the exact response format. Share only authorized seat information. Keep the saves and project directory local. Save the unmodified answer in `reply-01.txt` in the game directory as UTF-8, without commentary, code fences or a `raw` wrapper. Check that it belongs to this round, then run each command.

```sh
python -B roles/integration/model_channel.py reply "$game" KEY "$game/reply-01.txt" --session player-01
python -B roles/cli.py request "$game" "$game/ask.json" --session player-01
python -B roles/cli.py request-status "$game" rail-01 --session player-01
```

**Step 3. Check the outcome.** A `state: done` reply confirms receipt for this round. Check `request-status` for the consultation result and review supply limits and risks. If another round is pending, get a fresh key and use a new reply file. Resume with the original `ask.json`. If the list is empty, check whether the harness needs a player, opponent or evidence. If you run out of quota, keep the original request and resume later.

> **Skip `ping` for mailbox mode.** It tests external commands and may invoke a local Claude client at your expense. The [model channel](roles/integration/model_channel.py) relies on you or a signed-in client for each mailbox round.

<details>
<summary><b>Optional API or self-hosted model via command mode</b></summary>

Use a separate inference service with API access. Keep web login credentials out of API requests. This adapter expects a non-streaming `POST /v1/chat/completions` response in `choices[0].message.content`. Replace `chat` for other protocols. Only the seat’s `text` is sent, but it may contain private plans. Choose a service authorized to receive them.

<details>
<summary><b>1. Save the adapter</b> as <code>ocs-peer.py</code> one directory above the repository</summary>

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

**2. Generate the channel configuration.** Replace `my-model` with the service’s model ID. Run this once in the active environment. Commands start in an empty temporary directory, so the configuration records absolute interpreter and adapter paths. Choose another filename if the file exists.

```sh
python -B ../ocs-peer.py config ../ocs-channel.json my-model
```

**3. Set the endpoint.** Replace the example address with the actual URL. Use HTTPS for remote services. If a bearer token is required, inject `OCS_CHAT_KEY` into this process via a credential manager. Keep it out of scripts, configuration files, command arguments and Git.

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

**4. Check the channel.** This first check validates the configuration and command path without sending a request.

```sh
python -B -c "from roles.integration.model_channel import load_config,peer_argv; c=load_config(); print(c['mode'],c['model'],peer_argv(c)[0])"
```

The following command makes one real model request. Check the service and billing first. Expect `ok: true`, `state: done` and a `raw` response of “收到” (“received”). Game requests still need schema and permission checks.

```sh
python -B roles/integration/model_channel.py ping --config ../ocs-channel.json
```

> Always specify the configuration for `ping`. Without `--config` or `OCS_MODEL_CHANNEL`, it may run the local Claude command. Regular games check the environment variable, the game’s `model-channel.json` and finally `mailbox`. Resolve pending requests before switching.

</details>

<details>
<summary><b>Custom CLIs, full turns and multiple seats</b></summary>

- For a CLI, use `{"mode":"command","model":"my-model","argv":["/absolute/path/to/peer"]}`. Read one UTF-8 JSON object with `schema` (`ocs.model_request/1`), `id`, `n`, `model` and `text` from stdin. Write only `{"raw":"model reply"}` to stdout, optionally including integer `tokens_in` and `tokens_out`. Commands inherit environment variables. Run trusted programs only.
- The host tracks request IDs and rounds. If `wait_s` expires, check `status` first. Keep the same ID. Return `{"error":{"retry":true}}` only if delivery definitely failed. The registry omits command stderr.
- `roles/cli.py request` includes a host for scoped tasks. Full turns via `roles/cli.py run` require a trusted `--host module:factory` supplying `seat_callbacks`, checks and receipt handling. Follow the [host adapter guide](host_adapter/README.md). Create `ch = model_channel.open_channel(project, caller)` and wire `ch.respond` and `ch.recall` to `SeatHost.respond` and `SeatHost.recover` respectively.
- Observer mode needs a coordinator and two isolated seats. Separate the contexts, private logs and model histories first. Only then declare `{"isolation":"context"}` in `session-host.json` to reuse the configured channel. The declaration alone does not isolate sessions. See [session hosts](roles/integration/README.md#会话宿主).

</details>

<a id="game"></a>
## Start a game from a save

### 1. Prepare the files and game directory

Gather your legally obtained `.vmod`, game-specific rules, scenario book and setup materials. To resume play, save a fresh `.vsav` in VASSAL and record the turn, phase, first player, weather and pending decisions. Unsaved moves are invisible to the harness.

Use one input folder and a separate writable directory for each game. Keep saves, passwords and private campaign records outside the source tree. Set both variables for your shell. The mailbox examples use the same paths.

| Shell | Input directory | New game directory |
| --- | --- | --- |
| PowerShell | `$files = 'D:/OCS/input'` | `$game = 'D:/OCS/games/axis-01'` |
| Bash / Zsh | `files="$HOME/OCS/input"` | `game="$HOME/OCS/games/axis-01"` |

<details>
<summary><b>Native execution on Windows</b> · Skip for analysis or manual play</summary>

The native executor targets **Case Blue & GB II 6.22.0** with no hidden information. The tested pairing uses VASSAL 3.8.4. Install a JDK with `javac`, add its `bin` folder to PATH and adjust the installation path.

```powershell
$env:OCS_VASSAL = 'C:/Program Files/VASSAL-3.8.4'
javac -version
Test-Path "$env:OCS_VASSAL/lib/Vengine.jar"
Test-Path "$env:OCS_VASSAL/jre/bin/java.exe"
python -B -c "from vassal import native; print(native.engines())"
```

Both file checks should return `True`. The engine must be at least as recent as the version that saved the module. Check the data pack, terrain and sector calibration for your position. Inspect `executor` and any gaps in `brief` after entering the game. Confirm that an execution ledger is registered and read [execution, recovery and verification](vassal/README.md) before writing a live save.

</details>

### 2. Initialize the game and confirm the input files

```sh
python -B startup/cli.py init "$game" --search "$files"
python -B startup/cli.py next "$game"
```

The first response is usually `kind=ASK` and `step=game`. When prompted for the game name, use the current prompt ID and substitute the name of your game.

```sh
python -B startup/cli.py next "$game" | python -c "import json,sys; s=json.load(sys.stdin); assert s['step']=='game'; print(json.dumps(dict(id=s['id'],game='Case Blue & GB II')))" | python -B startup/cli.py report "$game" -
python -B startup/cli.py next "$game"
```

For the scenario prompt, replace the placeholders and save the answer as `answer.json` in the game directory. Omit `current` when starting from the initial setup.

```json
{
  "id": "current prompt ID",
  "scenario": {"id": "scenario ID", "title": "scenario title"},
  "current": "D:/OCS/input/start.vsav"
}
```

```sh
python -B startup/cli.py report "$game" "$game/answer.json"
python -B startup/cli.py next "$game"
```

Use the new `reply` template each time and preserve the prompt’s `id`. When the host session reads source materials, include page references and leave unsupported facts unknown. Setup also checks victory conditions, reinforcements, maps, counters, data packs and the point of entry. See [starting and resuming games](startup/README.md).

Once `next` returns `DONE`, run these checks. Continue only if `ready` is `true` and `problems` is empty.

```sh
python -B startup/cli.py verify "$game"
python -B roles/cli.py roles "$game"
```

### 3. Choose a role

| Role | Who commands | When the harness pauses |
| --- | --- | --- |
| `director` | You command your side and ask the AI for advice | After the consultation |
| `opponent` | The AI commands the delegated side and you command the other | When you must react, allocate losses or make a decision |
| `observer` | Two isolated seats play and a coordinator reports visible events | Reports after each side’s turn and stops at the agreed endpoint |

Start with the director role for the consultation below. Use a side name from the output of `roles`.

```sh
python -B roles/cli.py enter "$game" director --side Allied --permission plan_only
python -B roles/cli.py register-main "$game" player-01
python -B roles/cli.py brief "$game"
python -B roles/cli.py stops "$game"
```

<details>
<summary><b>Other roles</b> · Choose one per game</summary>

```sh
# Opponent mode. --side names the side controlled by the AI.
python -B roles/cli.py enter "$game" opponent --side Axis --permission plan_only

# Observer mode. Configure three isolated sessions first.
python -B roles/cli.py enter "$game" observer --permission plan_only
```

These examples specify planning only. Without an explicit permission, opponent and observer modes default to execution, while director mode defaults to planning. `enter` creates seats. A full turn still requires a host. See [role commands](roles/README.md#命令行) for switching sides, delegation and changing permissions.

</details>

<a id="consult"></a>
### 4. Ask one focused question

Save this as `ask.json` in the game directory. Replace `L2:1` with the current plan key for turns after turn 1. Assign a new ID to each new question and keep the original ID when resuming. The default tool scope is empty, so the model reasons from existing evidence.

```json
{
  "request_id": "rail-01",
  "kind": "consult",
  "level": "L2",
  "target": "L2:1",
  "objective": "Compare two ways to hold the northern railway this turn. List supply constraints, risks and missing evidence. Give advice only. Do not move units.",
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

- **Waiting for a model.** For ChatGPT or DeepSeek accounts, follow [the mailbox steps](#mailbox). In `command` mode, wait for the original call to return and resume with the same `ask.json`.
- **Waiting for a person.** Inspect `pending` and `accepts`. Submit only the player’s actual choice. Model text, weather assumptions and draft plans cannot grant approval.
- **Advice received.** Review the evidence, supply ledger and unresolved risks. This ends the consultation. To publish a plan or execute an order, follow the separate [batch approval and reconciliation workflow](roles/README.md#命令行里执行一批).

### 5. Resume or review play

Restore your Python environment, game path and model configuration. Run `brief`, `stops` and `request-status` with the original ID. Avoid repeating `init` or `enter`. If a result is unclear, check the ledger and receipts before acting again to avoid duplicate payments, dice rolls or moves.

Find `latest_save` in `brief` once output is available. Open the `.vsav` to continue play or the `.vlog` to review moves in VASSAL. The original save is preserved by default. Pause before changing roles or sides and use a separate session for the new perspective.

<a id="help"></a>
## Troubleshooting

| Symptom | First check |
| --- | --- |
| Missing `segment.py`, `ledger.py` or `VerifyGame.java` | Check that `ocs-vassal-turn/scripts/` is next to the harness as shown in [installation](#install). |
| Missing `jsonschema` or `PIL` | Run `python -c "import sys; print(sys.executable)"`, then use `python -m pip` in that environment. |
| `wrong step or stale response` | Replay the original `bridge/` inputs in a new directory with Python 3.12. |
| Signed in but `pending` is empty | Check the game path, session and `request-status`. A request sent via `command` cannot be answered through the mailbox. |
| `ping` fails or returns no `raw` | Verify absolute paths, model ID, endpoint and environment variables. The peer must write a single JSON object to stdout. |
| `waiting`, `held` or `confirmation_required` | Check `pending` and `request-status` for a model reply, missing evidence or player confirmation before retrying. |
| `host_missing` or `no_isolation` | Check host callbacks and session isolation. A model channel alone cannot run a full turn. |
| `verify` fails or writing is unavailable | Check input fingerprints, module version, engine path, JDK and ledger. Continue in read-only mode until resolved. |

## Guides and examples

| Task | Guides |
| --- | --- |
| Create a game, read the board or change roles | [Startup](startup/OUTPUT.md) · [Board state](perception/README.md) · [Roles](roles/README.md) |
| Connect models and tools | [Channels](roles/integration/README.md) · [Model protocol](model/README.md) · [Tool catalog](tools/README.md) |
| Plan, calculate, execute and review | [Planning](planning/README.md) · [Calculators](analysis_tools/README.md) · [Main loop](loop/README.md) · [Execution](vassal/README.md) · [Review](review/README.md) |
| Count supply by hex | [Example script](examples/stock_by_hex.py) |

Run `python -B examples/stock_by_hex.py` from the repository root to see known locations, empty hexes, multiple maps and uncertain positions. The script explains when an unlocated counter could affect a total. Some diagrams, command output and supporting guides are in Chinese.

## License

OCS Harness uses the [MIT License](LICENSE). The release includes the VASSAL bridge from [OCS Skill System v2.0.1](https://github.com/MYX-de-Altis/ocs-skill-system/releases/tag/v2.0.1) with its MIT notice in `ocs-vassal-turn/LICENSE`. Supply your own game modules, rulebooks and saves. Third-party materials and software remain subject to their respective terms.
