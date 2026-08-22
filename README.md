# llm-tunnelbox

Run LLMs privately on a rented GPU, from your own machine, without exposing anything to the internet.

## Why

This project exists to make it easy to test and run local LLMs on hardware you don't own, keeping it secure through an SSH tunnel.

Not everyone has a GPU powerful enough for today's larger models. Renting one in the cloud solves that, but usually creates a new problem: reaching the inference server securely means manual setup that's easy to get wrong and tedious to repeat every time.

llm-tunnelbox removes that trade-off. It provisions a GPU pod where Ollama only listens on its internal loopback interface, reachable exclusively through a single hardened SSH port. Your own machine connects to it through an encrypted SSH tunnel, so the model behaves as if it were running locally. A CLI (`tunnelbox`) drives the entire lifecycle — create, connect, pull a model, stop, destroy — so testing a new model becomes a matter of minutes: spin up a pod, point your client at it, try it out, and tear it down, with the same security guarantees every time.

## Architecture

```mermaid
flowchart TB
    subgraph local["Local machine"]
        subgraph harness["AI coding harness (OpenCode, Claude Code, ...)"]
            agents["Agents · MCP servers · Skills · dev tools"]
        end
        api["Direct API access<br/>curl · any OpenAI-compatible client"]
        endpoint["http://127.0.0.1:11435"]
        harness --> endpoint
        api --> endpoint
    end

    endpoint -->|"encrypted SSH tunnel<br/>ssh -L 11435:127.0.0.1:11434"| internet(("Internet"))

    subgraph pod["RunPod GPU Pod"]
        direction TB
        ssh["SSH :22<br/>(only exposed port)"]
        ollama["Ollama<br/>127.0.0.1:11434 (loopback only)"]
        workspace[("/workspace (persistent)<br/>models")]
        ssh --> ollama
        ollama --- workspace
    end

    internet --> ssh
```

Everything on the local side runs on your own machine, and it's not limited to one tool: the tunnel can be pointed at different AI coding harnesses, along with everything each one brings with it — agents, MCP servers, Skills. Not every harness connects the same way, though — some have specific requirements. OpenCode speaks the same OpenAI-compatible protocol Ollama exposes, so it connects directly with no extra setup, which is why it's the one we recommend and document here (see [OpenCode](#opencode) below). A harness built around a different protocol, like Claude Code, needs a small translation proxy in between.

The project is just as compatible with direct API access, no harness involved: the tunnel exposes Ollama's API on `127.0.0.1:11435`, so `curl`, a script, or any OpenAI-compatible client can talk to it directly:

```text
localhost:11435 → SSH tunnel → pod → 127.0.0.1:11434 → Ollama
```

## Design principles

- Ollama binds to `127.0.0.1:11434` only, never exposed as an HTTP/TCP port. Reachable only via the SSH tunnel.
- Only port 22 is exposed, via RunPod's direct TCP mapping.
- SSH: Ed25519 only, password auth disabled, root login via public key only.
- No secrets in the image or in git; public key injected via env var at pod start.
- No model baked into the image — `/workspace` holds models/data, separate from the image.
- Reproducible across GPU types (3090, 4090, A5000, A6000, ...).
- Not hard-coupled to Ollama or Qwen — same pattern extensible to other backends (e.g. vLLM).

## Quick Start

Follow these in order. Everything runs through the `tunnelbox` command (installed in step 3 below), a thin wrapper around `runpodctl` — see [How it maps to runpodctl](#how-it-maps-to-runpodctl) if you'd rather run the underlying commands yourself.

### 1. Install prerequisites

- A RunPod account with a positive balance.
- An Ed25519 SSH key pair: `ssh-keygen -t ed25519`.
- [`runpodctl`](https://github.com/runpod/runpodctl): `wget -qO- cli.runpod.net | sudo bash`
- [`uv`](https://docs.astral.sh/uv/): `curl -LsSf https://astral.sh/uv/install.sh | sh` -- installs the `tunnelbox` command (it'll provision a Python 3 interpreter itself if your system doesn't have one).
- Docker, only if you want to build your own image instead of the published one.

### 2. Set your RunPod API key

Get it from `runpod.io/console/user/settings`, then:

```bash
export RUNPOD_API_KEY=your-key-here
```

Add that line to `~/.bashrc` (or your shell profile) so it persists across terminals. This is the only way to authenticate `runpodctl` for scripted use — `runpodctl doctor` just diagnoses your CLI setup, it doesn't accept a key.

### 3. Clone and configure

```bash
git clone https://github.com/CVE-0xSSH/llm-tunnelbox.git
cd llm-tunnelbox

cp .runpod/config.example .runpod/config
uv tool install --editable .
```

`uv tool install --editable .` puts a `tunnelbox` command on your `PATH`, backed directly by this checkout — no rebuild needed after a `git pull` (unless a future update adds a dependency, in which case just re-run the same command). If `tunnelbox` isn't found afterward, run `uv tool update-shell` and restart your terminal.

Defaults work as-is. Edit `.runpod/config` only if you want to change something — every variable is listed in [Command reference](#command-reference).

### 4. Create the RunPod Template (one-time)

```bash
tunnelbox setup
```

### 5. Check which GPU to use

GPU stock changes constantly, and the default (`TUNNELBOX_GPU_ID`, RTX 3090) can be temporarily out of stock. Before creating a pod, ask what actually fits your model right now, cheapest and in-stock first:

```bash
tunnelbox gpus qwen3-coder:30b
```

```text
GPU_ID                   VRAM_GB  $/HR  CLOUD      AVAILABLE  STOCK
NVIDIA GeForce RTX 3090  24       0.22  COMMUNITY  NO         None
NVIDIA GeForce RTX 4090  24       0.34  COMMUNITY  yes        High
NVIDIA A100 80GB PCIe    80       1.19  COMMUNITY  yes        Low
```

It figures out the model's real size from Ollama's own registry, adds headroom for context, and lists every RunPod GPU with enough VRAM. Pick a row with `AVAILABLE: yes` and set `TUNNELBOX_GPU_ID` (and `TUNNELBOX_CLOUD_TYPE` if the cheapest option is `COMMUNITY`) in `.runpod/config` accordingly. If it can't detect a model's size, pass it yourself: `tunnelbox gpus <model> --vram-gb 24`.

### 6. Spin up a pod and connect

```bash
tunnelbox create                 # new pod, waits until SSH answers
tunnelbox connect &               # opens 127.0.0.1:11435 -> pod's Ollama
tunnelbox pull qwen3-coder:30b    # or any other model name
```

If you already know which model you want, `tunnelbox create --model qwen3-coder:30b` pulls it for you right after the pod comes up, so you can skip the separate `pull` call above. It's entirely optional -- plain `tunnelbox create` still gives you an empty pod with nothing preinstalled, same as before.

### 7. Point your client at it

`http://127.0.0.1:11435` — see [OpenCode](#opencode) below.

### 8. Swap models any time

No new pod, no config changes:

```bash
tunnelbox pull deepseek-coder-v2:16b
```

### 9. When you're done

```bash
tunnelbox stop      # keeps /workspace (models), stops GPU billing
# or
tunnelbox destroy   # terminates the pod, wipes /workspace
```

`stop` is for "I'll be back later today." `destroy` is for "I'm done with this experiment."

### Command reference

| Command | What it does |
|---|---|
| `tunnelbox setup` | Create (or reuse) the RunPod Template for the configured image |
| `tunnelbox create [--model <model>]` | Create a pod from the template, block until SSH is reachable; with `--model`, pulls it right after |
| `tunnelbox start [id]` | Start a stopped pod (tracked id if omitted) |
| `tunnelbox stop [id]` | Stop a running pod (keeps `/workspace`) |
| `tunnelbox status [id]` | Show status and cost/hr |
| `tunnelbox pods` | List every pod in your account, with status and cost/hr |
| `tunnelbox gpus <model> [--vram-gb N]` | List RunPod GPUs that fit a model, cheapest and in-stock first |
| `tunnelbox connect [id]` | Open the SSH tunnel to Ollama |
| `tunnelbox tunnels` | List active SSH tunnels opened by `connect` (pid, pod, ports) |
| `tunnelbox disconnect [pid\|id]` | Stop a tunnel (by pid or pod id; no arg needed if only one is open) |
| `tunnelbox pull <model> [id]` | `ollama pull <model>` on the pod |
| `tunnelbox models [id]` | `ollama list` on the pod |
| `tunnelbox ssh [cmd...]` | Run a command on the pod, or open a shell |
| `tunnelbox destroy [id]` | Terminate the pod (irreversible: wipes `/workspace`) |

Commands that take `[id]` fall back to whichever pod id `tunnelbox create` last wrote to `.runpod/pod_id`.

**Running more than one pod:** `tunnelbox` only tracks the single most recent pod (`.runpod/pod_id` gets overwritten on every `create`). Running several at once still works -- every command accepts an explicit `[id]` -- but the zero-argument convenience (`tunnelbox stop` with no id, etc.) always targets whichever one you created last. If you only ever run one pod at a time, which is the common case this tool is built around, you won't notice this at all. See every pod you have with `tunnelbox pods`, and pass an id explicitly when you need to: `tunnelbox stop <id>`.

Each `tunnelbox connect` you run is tracked as its own tunnel, independent of pods -- `tunnelbox tunnels` lists every one currently open (pid, pod, local/remote port, and a log file path), and `tunnelbox disconnect [pid|id]` closes a specific one without you having to hunt down and kill the SSH process yourself (it also deletes that tunnel's log). With only one tunnel open, plain `tunnelbox disconnect` closes it; with more than one, it'll ask you to specify which.

`connect` never lets ssh write to your terminal directly -- its own output (host-key notices, connection errors) goes to `.runpod/tunnel-<pid>.log` instead. This is deliberate: a backgrounded ssh (`tunnelbox connect &`) that writes straight to the terminal can get stopped by the shell (`SIGTTOU`) the moment it tries, which looks exactly like a hung tunnel -- alive in `ps`, but not actually forwarding anything. If `curl 127.0.0.1:11435` ever fails right after connecting, check that log file first.

`.runpod/config` variables: `TUNNELBOX_IMAGE`, `TUNNELBOX_SSH_KEY`, `TUNNELBOX_GPU_ID`, `TUNNELBOX_CLOUD_TYPE` (`SECURE` or `COMMUNITY`, see [Cost notes](#cost-notes)), `TUNNELBOX_CONTAINER_DISK_GB`, `TUNNELBOX_VOLUME_GB`, `TUNNELBOX_LOCAL_PORT`, `TUNNELBOX_REMOTE_PORT`, `TUNNELBOX_TEMPLATE_NAME`, `TUNNELBOX_TEMPLATE_ID` (filled in automatically by `setup`).

### How it maps to runpodctl

`llm-tunnelbox` doesn't replace `runpodctl` — it wraps it. These are the exact calls `tunnelbox` makes on your behalf, so you can run any of them yourself if you'd rather:

| tunnelbox command | Underlying runpodctl call |
|---|---|
| `tunnelbox setup` | `runpodctl template create --name ... --image ... --ports "22/tcp" --port-labels "22=ssh" --env '{"PUBLIC_KEY":"..."}' --container-disk-in-gb ... --volume-in-gb ... --volume-mount-path /workspace` |
| `tunnelbox create [--model <model>]` | `runpodctl pod create --template-id <id> --gpu-id "..." --cloud-type SECURE --wait`, then `ollama pull <model>` over SSH if `--model` was given |
| `tunnelbox pods` | `runpodctl pod list -a` |
| `tunnelbox connect` | `ssh -L 11435:127.0.0.1:11434 root@<pod-ip> -p <pod-port>` (endpoint from `runpodctl ssh info`) |
| `tunnelbox pull <model>` | `ollama pull <model>` over that same SSH connection |

### Cost notes

- A `Running` pod bills GPU-hours whether or not you're actively using it — `stop` or `destroy` when you're not.
- `stop` keeps `/workspace`, including the SSH host key identity — no "host key changed" warning on the next connect, though the public IP/port can still change (re-run `tunnelbox connect`).
- `destroy` wipes `/workspace` and the host identity — the next `create` starts from zero, which is expected: it's a genuinely new pod.
- `TUNNELBOX_CLOUD_TYPE=COMMUNITY` (default: `SECURE`) trades RunPod's own T3/T4 data centers for cheaper, vetted individual providers on a peer-to-peer network — lower price, more variable availability. Security posture is unaffected either way: it's set entirely by this image and entrypoint, not by who operates the physical machine.
- GPU stock changes constantly — a specific model (like the RTX 3090 default) can be temporarily unavailable. `tunnelbox gpus <model>` (step 5 above) shows every GPU that fits, its price, and whether it's in stock right now; the raw data comes from `runpodctl gpu list --include-unavailable -o json`.

## OpenCode

### 1. Install it (if you haven't)

```bash
curl -fsSL https://opencode.ai/install | bash
```

The binary lands in `~/.opencode/bin`, which isn't on `PATH` by default. Add it: `export PATH="$HOME/.opencode/bin:$PATH"` (and to `~/.bashrc` so it persists).

### 2. Add the provider to your config

Where the config file goes matters: OpenCode reads a **project** `opencode.json` (in whatever folder you run `opencode` from) before your **global** one at `~/.config/opencode/opencode.json` -- if a project folder already has its own `opencode.json` (even an empty one, or one left over from `/init`), it silently shadows the global config and your provider won't show up. Pick one location and make sure nothing else overrides it.

For most people, the global path is the right place -- it applies everywhere, not just one project:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "runpod-ollama": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "RunPod (Ollama tunnel)",
      "options": {
        "baseURL": "http://127.0.0.1:11435/v1"
      },
      "models": {
        "qwen3-coder:30b": { "name": "qwen3-coder:30b" }
      }
    }
  }
}
```

Add any other model you `tunnelbox pull` as another entry under `models`.

### 3. Open the tunnel before starting OpenCode

```bash
tunnelbox connect &
```

OpenCode needs `127.0.0.1:11435` to already be answering when it starts.

### 4. Verify it in the terminal first

```bash
opencode
```

`/models` -> pick "RunPod (Ollama tunnel)" -> pick `qwen3-coder:30b`. Send a message and confirm you get an actual response before trying anything else -- this isolates a config problem from anything about the web UI or desktop app specifically.

### 5. Then, if you want, the web UI or desktop app

```bash
opencode web
```

Same `opencode.json` -- once step 4 works, this works too, since both read the same config and go through the same OpenCode server process.

### Troubleshooting

- **Provider/model doesn't show up in `/models`**: almost always the project-vs-global config precedence issue from step 2 -- check for a stray `opencode.json` in the folder you're running `opencode` from.
- **Nothing happens in `opencode web` even though the TUI worked**: the web UI and desktop app are just a different front end to the same OpenCode server and config -- if step 4 genuinely worked, this is more likely a browser/port issue than a `tunnelbox` or Ollama one. Confirm the tunnel is still open (`curl 127.0.0.1:11435` should say "Ollama is running").
- **Replies come back but tool use (reading/editing files) is broken or inconsistent**: local models need enough context window for tool-calling to work reliably. The published image now sets `OLLAMA_CONTEXT_LENGTH=32768` by default -- if you built your own image before this change, rebuild it, or set it manually for a running pod: `tunnelbox ssh "OLLAMA_CONTEXT_LENGTH=32768 ollama serve"`.

## Status

Validated end-to-end: image build, SSH hardening, entrypoint, local + live pod tests, Stop→Start and Destroy→Recreate persistence behavior, `tunnelbox` CLI, and OpenCode consuming a model through the tunnel with tools working.

## Contributing

This started as one backend (Ollama) on one provider (RunPod), but it's not meant to stay that narrow. Adding a new inference backend (vLLM, llama.cpp, ...) or a new GPU provider should follow the same shape already used here: a minimal image built from the backend's official install method, SSH hardened the same way, an entrypoint that behaves correctly as PID 1, and a CLI wrapper around whatever official API or CLI the provider ships — never a scraped or unofficial one.

A few things worth holding onto in any addition:

- The security posture stays non-negotiable: no inference port exposed publicly, key-only SSH, nothing secret committed.
- Prefer a vendor's official install script, image, or CLI over reimplementing what they already maintain.
- Shell scripts (e.g. `entrypoint.sh`) should pass `shellcheck` clean. CLI wrappers like `tunnelbox` are plain Python (standard library only, no dependencies), packaged with a minimal `pyproject.toml` and installed via `uv tool install --editable .` -- keep new provider/backend wrappers in the same style.

Issues and PRs welcome.

## License

GPL-3.0 — see [LICENSE](./LICENSE).
