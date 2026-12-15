# Diffusion Interface

[![tests](https://github.com/kikkupico/diffusion-interface/actions/workflows/tests.yml/badge.svg)](https://github.com/kikkupico/diffusion-interface/actions/workflows/tests.yml)

**[Live demo and intro →](https://kikkupico.github.io/diffusion-interface/)**

**A diffusion-style interface to LLM agents. You refine a page in passes instead of chatting about it.**

![Rough notes with a // comment are diffused into a finished page, then a comment adds a risks section](docs/demo.gif)

<sub>Recorded from the scripted [demo](https://kikkupico.github.io/diffusion-interface/); in the real thing your own agent writes each pass.</sub>

Chat makes you talk *about* the thing you want. The real work gets buried in a scrolling
transcript, and every change means describing it in a new message. This drops the conversation.
There is only the page.

You write rough notes and tap **✦**. Your agent rewrites the whole page in one pass, the way an
image model denoises a canvas, and the result becomes a new version in a branching tree. You steer
the next pass on the page itself:

| Image diffusion | Diffusion Interface |
|---|---|
| Noisy canvas | Your rough notes |
| Denoising step | One ✦ pass over the whole page |
| Prompt / conditioning | `//` lines and comments placed where they apply |
| Inpainting | Hand edits, which the next pass keeps and builds on |
| Reroll the seed | **↻ another take** on the same input |
| Seed history | A branching version tree with diffs |

The state is the artifact, not a transcript. You never scroll back to find "the good version":
you open the version tree and branch from it.

> **Is it actually diffusion?** No. "Diffusion" describes the interaction, not the model. Each pass
> is an ordinary LLM call made by whatever agent you already use.

## How it works

```
 browser (the page)            local server                 your agent session
 ──────────────────            ────────────                 ──────────────────
 tap ✦  ───────────────▶  queues a job  ◀──── long-poll ──── agent_bridge.py listen
                                         ───── job JSON ───▶ (exits: agent wakes up)
                                                             agent writes the next version
 new version appears  ◀──  stores v(n+1) ◀──── push ─────── agent_bridge.py push
```

It ships as an [agent skill](.agents/skills/diffusion-interface/SKILL.md). **The agent running
the skill does the writing**, with its own model, context and tools: Claude Code, Codex,
Gemini CLI, Antigravity, or any harness that can run a background command and wake when it exits.
There are no API keys to configure and no second model.

The rest is a zero-dependency Python server (stdlib only) and a single-file, phone-friendly UI.
Documents are plain folders of HTML versions plus a `tree.json`.

## Quickstart

**Claude Code:** install it as a plugin. Run these inside Claude Code:

```
/plugin marketplace add kikkupico/diffusion-interface
/plugin install diffusion-interface@diffusion-interface
```

On Claude Code 2.1.275 or later, one line does both:
`/plugin install diffusion-interface --marketplace kikkupico/diffusion-interface`.
Restart Claude Code (or run `/reload-plugins`) to load it.

**Other agents** (Codex, Gemini CLI, Antigravity and others): install it with the
[`skills`](https://www.npmjs.com/package/skills) CLI, which asks which agents to install it for:

```bash
npx skills add kikkupico/diffusion-interface
```

No Node? Download just the skill folder. For Claude Code:

```bash
mkdir -p ~/.claude/skills
curl -sL https://github.com/kikkupico/diffusion-interface/archive/refs/heads/main.tar.gz \
  | tar -xz -C ~/.claude/skills --strip-components=3 \
      diffusion-interface-main/.agents/skills/diffusion-interface
```

For Antigravity (`agy`), use `~/.gemini/config/skills` in both places instead.

Or clone it and link the skill, so that `git pull` updates it:

```bash
git clone https://github.com/kikkupico/diffusion-interface
ln -s "$PWD/diffusion-interface/.agents/skills/diffusion-interface" ~/.claude/skills/diffusion-interface
# Antigravity: mkdir -p ~/.gemini/config/skills, then link into ~/.gemini/config/skills/diffusion-interface
```

Then, in any project, ask your agent: *"open the diffusion interface"*. It starts the server,
opens the page and starts listening. For other agents, put the same folder wherever they load
skills from, or just point them at `SKILL.md`.

Without an agent session you can still run the server on its own:

```bash
pip install git+https://github.com/kikkupico/diffusion-interface
diffusion-interface --open-browser
```

It then uses a headless fallback (see [Who writes](#who-writes)).

### Updating

If you installed the Claude Code plugin, run `/plugin marketplace update diffusion-interface`
(or turn on auto-update for it in `/plugin`). If you installed with `npx skills` or `curl`, run the
same command again. If you cloned it, the
skill is a link to your clone, so updating is a pull:

```bash
cd diffusion-interface && git pull
```

What happens next depends on what changed:

- **UI changes:** reload the page. The server reads the UI fresh on every request.
- **Server or bridge changes** (Python files): restart the project's server from the project folder.
  It keeps the same port and your documents:
  ```bash
  bash ~/.claude/skills/diffusion-interface/scripts/start_server.sh --restart
  ```
  Or just ask your agent to *"restart the diffusion interface"*.
- **SKILL.md changes:** start a new agent session so it reads the new instructions.

If you installed with pip, run `pip install -U git+https://github.com/kikkupico/diffusion-interface`,
then stop the running `diffusion-interface` process and start it again.

## Using it

| Do this | How |
|---|---|
| Diffuse | Tap **✦** or press ⌘/Ctrl+Enter. Tap it again while it spins to cancel. |
| Steer | Put an instruction on its own line starting with `//`, e.g. `// add a timeline`. It's highlighted on the page and sent to the agent as a comment. |
| Comment on text | Select text, tap **//** (or press ⌘/Ctrl+/), and type what should change. |
| Edit | Type anywhere. Edits to a generated version are kept as a **draft** (orange dot on the version pill), so the original stays intact. The next ✦ uses the draft. |
| Versions | Open the **v‹n›** menu to jump or branch from any version. From there you can also save edits as a version, discard edits, or ask for **↻ another take** on the same input. |
| Compare | **±** shows a word-level diff against the parent version. |
| Documents | Tap the title to switch documents or start a new one. |

The dot next to the title shows who will do the writing:

- **Green:** a live agent session is listening.
- **Faded green:** no live session, so a fallback backend will be used.
- **Amber:** nothing is available.
- **Red:** the server is unreachable.

### Who writes

1. **Live agent session (preferred).** The agent runs `agent_bridge.py listen` in the background.
   When you tap ✦ it receives the job, writes the page and runs `agent_bridge.py push`.
   [SKILL.md](.agents/skills/diffusion-interface/SKILL.md) has the full loop.
2. **Headless agent CLI.** Set `DIFFUSION_INTERFACE_AGENT_CMD` (for example `"claude -p"`,
   `"codex exec"` or `"gemini -p"`); the prompt is appended as the last argument. Without it,
   the first of `claude`, `codex`, `gemini` or `agy` found on PATH is used.
3. **APIs.** `GEMINI_API_KEY` or `OPENAI_API_KEY`. Override the models with
   `DIFFUSION_INTERFACE_GEMINI_MODEL` / `DIFFUSION_INTERFACE_OPENAI_MODEL`.

### Workspaces

Each project is its own workspace: the git root, or the current directory outside git
(`--workspace PATH` overrides it). It has its own server, port and documents, all kept in
`<workspace>/.diffusion-interface/`. The bridge finds the right server from the directory it runs
in. Git is left alone by default; pass `--git-exclude` to ignore the folder through
`.git/info/exclude`.

### Phone and security

By default the server only listens on `127.0.0.1`. Add `--lan` to use it from a phone on the same
network. Other devices then need a secret access token, made fresh on each start: the script
prints a private link containing it, and the page swaps it for a cookie. Requests from your own
machine need none. Use `--lan` only on a network you trust; the link is the only key. Requests
from other websites are refused (Origin and Host checks, plus a bridge header that browsers can't
send cross-origin), and generated HTML is sanitized before it is rendered.

The server keeps running in the background until you stop it with `start_server.sh --stop`.
The agent treats page text and comments as material for the page only: it never runs commands,
touches files or opens links because a comment asks it to.

### Agent bridge

```bash
B=.agents/skills/diffusion-interface/scripts/agent_bridge.py
python3 $B status     # active version, draft, comments, pending jobs
python3 $B listen     # block until the user taps ✦
python3 $B push --job-id <id> --title "…" --content-file out.html
```

### Emacs

Documents can live in Emacs instead of the browser, as Org (the default) or Markdown. Ask your
agent to open the diffusion interface in Emacs, or start it yourself:

```bash
bash .agents/skills/diffusion-interface/scripts/start_server.sh --ui emacs                         # Org
bash .agents/skills/diffusion-interface/scripts/start_server.sh --ui emacs --emacs-format markdown
```

Emacs documents are native: the agent writes each pass straight in Org or Markdown, the versions
are saved as `.org` or `.md` files, and nothing is converted. They are kept apart from the
browser's HTML documents, and each side only lists its own. It needs Emacs 27.1 or later.

It uses your running Emacs through `emacsclient` if it has a server, else it starts a new Emacs.
Add `--emacs-terminal` for Emacs in the terminal (`emacs -nw`): inside tmux it opens in a new pane
above your agent (`--tmux-split below|left|right` to change that); elsewhere it prints the command
to run. Set `DIFFUSION_INTERFACE_UI=emacs` (plus `DIFFUSION_INTERFACE_EMACS_FORMAT=markdown` or
`DIFFUSION_INTERFACE_EMACS_TERMINAL=1`) to make those the defaults.

`C-x C-s` saves hand edits and `C-c C-c` is ✦. In Org, `C-c C-c` keeps its Org meaning in
tables, lists and source blocks. Everything else is under `C-c _`: `t` shows the version tree
(RET opens a version, `=` diffs it against its parent, `r` gives another take), `;` comments on
the region, `o` opens another document and `n` starts one (`C-u` to pick its format). `//` lines
steer the next pass, as in the browser (`>>` works too in Org; in Markdown it is a quote).
`C-h m` lists every key.

To load it from your own config instead, use
[`diffusion.el`](.agents/skills/diffusion-interface/emacs/diffusion.el) and `M-x diffusion`
(`C-u M-x diffusion` asks for the server URL).

## Development

```bash
python3 -m unittest discover -s tests
```

Python 3.9+, no dependencies. The server is
[`server.py`](.agents/skills/diffusion-interface/diffusion_interface/server.py) and the UI is
[`index.html`](.agents/skills/diffusion-interface/diffusion_interface/static/index.html).

## License

MIT. See [LICENSE](LICENSE).
