# llm-tunnelbox

Run LLMs privately on a rented GPU, from your own machine, without exposing anything to the internet.

## Why

This project exists to make it easy to test and run local LLMs on hardware you don't own, keeping it secure through an SSH tunnel.

Not everyone has a GPU powerful enough for today's larger models. Renting one in the cloud solves that, but usually creates a new problem: reaching the inference server securely means manual setup that's easy to get wrong and tedious to repeat every time.

llm-tunnelbox removes that trade-off. It provisions a GPU pod where Ollama only listens on its internal loopback interface, reachable exclusively through a single hardened SSH port. Your own machine connects to it through an encrypted SSH tunnel, so the model behaves as if it were running locally. A CLI (`tunnelbox`) drives the lifecycle: choose a GPU, create a pod, download a model, connect, stop it, and use `runpodctl` directly for broader administration.

## Architecture

```mermaid
flowchart TB
  subgraph LOCAL["Local machine"]
    CLIENT["OpenCode or OpenAI-compatible client"] --> ENDPOINT["http://127.0.0.1:11435"]
  end
  ENDPOINT -->|"Encrypted SSH tunnel"| SSH["SSH port 22"]
  subgraph POD["RunPod GPU Pod"]
    SSH --> OLLAMA["Ollama on 127.0.0.1:11434"]
    OLLAMA --- MODELS["Persistent /workspace/ollama/models"]
  end
```

The local port is never exposed beyond your machine. On the Pod, port 11434 is not published; the custom image publishes only SSH and stores downloaded models in `/workspace`.

## Prerequisites

Before starting, you need:

- A RunPod account with credit and an API key.
- `runpodctl` 2.11 or newer. Install it from the [official releases](https://github.com/runpod/runpodctl/releases), then authenticate with `runpodctl doctor` or `RUNPOD_API_KEY`.
- OpenSSH and an Ed25519 key pair:

  ```bash
  ssh-keygen -t ed25519
  ```

- Python 3.9+ and [uv](https://docs.astral.sh/uv/).
- [OpenCode](https://opencode.ai/) if that is your client.

Install tunnelbox from this checkout:

```bash
git clone https://github.com/CVE-0xSSH/llm-tunnelbox.git
cd llm-tunnelbox
uv tool install --editable .
```

`--editable` means later changes in this checkout are immediately used. Optional environment variables are documented in [.runpod/config.example](.runpod/config.example): `TUNNELBOX_IMAGE` selects an image and `TUNNELBOX_SSH_KEY` selects a private SSH key.

## Quick start

### 1. Find an available GPU

```bash
tunnelbox gpus qwen3-coder:30b
```

By default the command reads the model's own `context_length` straight from its GGUF header (a small range request, not a full download) and estimates GPU memory for weights *plus* a full KV cache at that maximum context, then lists offers with available GPUs first and then by price. The estimate is useful for filtering, not a guarantee that a model, context length, and workload will fit. Size it for a smaller context, or give an explicit requirement, if needed:

```bash
tunnelbox gpus qwen3-coder:30b --context 131072
tunnelbox gpus qwen3-coder:30b --vram-gb 24
```

### 2. Start a private inference Pod

Copy a GPU name from the output and run:

```bash
tunnelbox up qwen3-coder:30b \
  --gpu "NVIDIA GeForce RTX 3090" \
  --cloud SECURE
```

`up` assigns the new Pod a unique `tunnelbox-...` name and uses RunPod's native `pod create --wait`, which waits for an SSH banner. Tunnelbox then pulls the selected model into `/workspace`, confirms that Ollama is responding, and creates the local SSH tunnel. If the model download fails, it stops the newly-created Pod so it does not keep incurring GPU charges.

Like `gpus`, `up` defaults to the model's own maximum context (`--context max`) and sets `OLLAMA_CONTEXT_LENGTH` on the Pod to match, so Ollama loads it with that context from the start — no need to reconfigure anything after the fact. Pass `--context <tokens>` to cap it lower (useful to leave more VRAM headroom for concurrent requests); a value above the model's own maximum is rejected.

Add `--volume-gb 200` when the default 100 GB is insufficient. Use `--cloud COMMUNITY` only after reading the trust and networking notes below; RunPod does not guarantee a publicly routable SSH mapping there, so use Secure Cloud when the Pod cannot become SSH-ready.

### 3. Connect to harnesses

The tunnel exposes Ollama on `http://127.0.0.1:11435`. Connect any compatible harness to that local endpoint; it never exposes Ollama directly to the internet.

#### OpenCode

Add this provider to `~/.config/opencode/opencode.json` (or your project's `opencode.json`):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "runpod-ollama": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "RunPod Ollama tunnel",
      "options": { "baseURL": "http://127.0.0.1:11435/v1" },
      "models": {
        "qwen3-coder:30b": { "name": "qwen3-coder:30b" }
      }
    }
  }
}
```

Then start OpenCode and select the provider/model:

```bash
opencode
```

A project-level `opencode.json` takes precedence over the global file. If the provider does not appear, check for a project config that is shadowing the global one.

#### Claude Code

Open the tunnel, then run Claude Code with the model:

```bash
tunnelbox connect
ANTHROPIC_BASE_URL=http://127.0.0.1:11435 \
ANTHROPIC_AUTH_TOKEN=ollama \
ANTHROPIC_API_KEY="" \
claude --model qwen3-coder:30b
```

The variables apply only to that Claude Code process. For details, see the official [Ollama guide for Claude Code](https://docs.ollama.com/integrations/claude-code) and Anthropic's [LLM gateway guide](https://code.claude.com/docs/en/llm-gateway-connect).

#### Claude Desktop

Install the official Ollama plugin for Claude Code, then point it at the tunnel instead of a local Ollama install:

```bash
claude plugin install ollama --marketplace ollama/ollama-claude-mod
```

With the tunnel open, start a Code tab session in Claude Desktop (or a terminal session with the plugin loaded) and run `/ollama`. Under **Advanced**, set the Ollama address to `http://127.0.0.1:11435` — the port `tunnelbox connect` exposes locally, not Ollama's own `11434`. Then pick the model and routing mode:

```text
/ollama model qwen3-coder:30b
/ollama full       # or /ollama subagent to keep Claude in the conversation
/ollama status
```

New chats reuse the saved model, mode, and address until you change them.

**Common issue (Linux):** Claude Desktop on Linux bundles its own Claude Code binary for the Code tab, separate from the standalone CLI (`~/.config/Claude/claude-code/<version>/claude`). That embedded binary has its own updater, which can get stuck behind a remote feature flag — `/ollama` then fails with `Unknown command: /ollama` even though the plugin shows installed and enabled, because the embedded binary is older than the plugin's minimum (`v2.1.326+`). Confirm the real version from inside that Code tab with `/status`; apt-upgrading `claude-desktop` does not fix this by itself, since the embedded binary updates through a separate, independently-gated channel ([anthropics/claude-code#62720](https://github.com/anthropics/claude-code/issues/62720)). Workaround — point the embedded binary at the standalone CLI:

```bash
for d in ~/.config/Claude/claude-code/*/; do
  cp -a "$d/claude" "$d/claude.bak" 2>/dev/null
  ln -sf "$(command -v claude)" "$d/claude"
  touch "$d/.verified"
done
```

Then fully quit (not just close the window) and relaunch Claude Desktop. Re-run this after any Claude Desktop update, since it can re-download its own (older) embedded binary over the symlink. See [aaddrick/claude-desktop-debian#653](https://github.com/aaddrick/claude-desktop-debian/discussions/653) for a launcher override that re-syncs automatically on every start.

**Known plugin bug (routing silently denied):** Claude Code 2.1.345+ sends a newer `thread.type: "none"` value that the released `ollama-claude-mod` (0.2.3) does not recognize, so every Ollama-routed request is denied with *"This conversation continuation is not supported."* — the chat just shows no output. We traced and fixed this; the fix is **not merged upstream yet**:

- Upstream PR (open, unmerged): [ollama/ollama-claude-mod#11](https://github.com/ollama/ollama-claude-mod/pull/11)
- Fixed branch, usable right now: [CVE-0xSSH/ollama-claude-mod @ fix/thread-type-none-routing](https://github.com/CVE-0xSSH/ollama-claude-mod/tree/fix/thread-type-none-routing)

Until the PR merges, apply the fix locally by replacing the installed copy's `hooks/execution.ts` with the one from that branch, e.g.:

```bash
git clone --branch fix/thread-type-none-routing https://github.com/CVE-0xSSH/ollama-claude-mod.git /tmp/ollama-fix
cp /tmp/ollama-fix/hooks/execution.ts ~/.claude/plugins/cache/ollama/ollama/0.2.3-120326/hooks/execution.ts
```

Then fully quit and relaunch Claude Desktop (reloading plugins from a running session does not reliably reload hook code — only a fresh process picks up the change). Adjust the `0.2.3-120326` path segment to match the version actually installed under `~/.claude/plugins/cache/ollama/ollama/`.

**Separately, if routing works but a chat still shows no output:** this isn't a plugin bug — it's `qwen3-coder:30b` failing to generate any text when Claude Code's full tool surface (MCP connectors, built-in tools) is active at once. We reproduced it directly against the tunnel: with ~50 tool definitions in the request it responds reliably, but with Claude Code's typical ~55 it frequently returns an empty response. Disable a few connectors you don't need for the conversation (composer's connector toggle) to bring the count down if you hit this.

### 4. Check cost and stop when finished

```bash
tunnelbox status
tunnelbox down
```

`down` closes the managed SSH connection and stops the Pod. It preserves `/workspace`, including downloaded models, but a running Pod bills even when idle.

## Command reference

```text
tunnelbox gpus <model> [--context N|max] [--vram-gb N]
tunnelbox up <model> --gpu <gpu> [--cloud SECURE|COMMUNITY] [--volume-gb N] [--context N|max]
tunnelbox connect [pod-id]
tunnelbox status [pod-id]
tunnelbox down [pod-id]
```

`connect` opens a tunnel to an existing Pod after checking that Ollama responds. It is useful after a local restart or after manually starting a stopped Pod:

```bash
runpodctl pod start <pod-id>
tunnelbox connect <pod-id>
```

The utility does not automatically reuse stopped Pods from `up`; this is intentional until it can verify GPU, image, storage, and model compatibility without guessing. Use `runpodctl` directly for broader Pod administration, logs, volumes, or destructive deletion.

## Security and trust model

- Ollama is bound to `127.0.0.1:11434` inside the Pod. No inference HTTP port is exposed publicly.
- SSH allows public-key authentication only. The client uses `BatchMode`, `IdentitiesOnly`, disabled GSSAPI, persistent hashed `known_hosts`, and Trust On First Use host-key verification.
- Verify a new host fingerprint through a trusted RunPod channel if an active network attacker is in scope.
- The SSH tunnel encrypts traffic in transit. It does **not** prevent the physical GPU host operator from accessing prompts, outputs, models, or memory. Do not describe Community Cloud as confidential computing.
- Secure Cloud uses RunPod-operated data centers. Community Cloud can be cheaper but has a different infrastructure trust boundary, variable availability, and sometimes no routable SSH mapping.

The Docker image remains custom because no RunPod-native Ollama template was verified to combine GPU-ready Ollama, persistent model storage, a loopback-only inference API, and no unnecessary public service.

## Cost, persistence, and failures

- A running Pod is billable per hour. Run `tunnelbox down` after each session.
- Stopping preserves `/workspace`; deleting a Pod intentionally discards it. Use `runpodctl pod delete <pod-id>` only when you accept losing stored models.
- `runpodctl pod create --wait` timing out or being interrupted can still leave a billable Pod. Run `runpodctl pod list` before retrying.
- For startup failures, inspect `runpodctl pod logs <pod-id>`. For a stopped Pod, start it with `runpodctl pod start <pod-id>` and reconnect with `tunnelbox connect <pod-id>`.

## Migration from the previous CLI

The old `setup`, `create`, `start`, `stop`, `pods`, `tunnels`, `disconnect`, `pull`, `models`, `ssh`, and `destroy` commands are removed. Their supported replacement is the five-command workflow above; use the official `runpodctl` CLI for operations outside that narrow workflow.

## Validation without billing

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 -m tunnelbox --help
runpodctl pod create --help
```

The test suite does not provision a Pod. This refactor was checked against locally installed `runpodctl 2.11.0`; inspect `runpodctl pod create --help` before a live run because provider flags and JSON schemas can evolve.

## License

GPL-3.0 — see [LICENSE](LICENSE).
