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

Everything below goes through `scripts/tunnelbox` and `runpodctl`.

**Prerequisites:**

- A RunPod account with a positive balance.
- An Ed25519 SSH key pair: `ssh-keygen -t ed25519`.
- [`runpodctl`](https://github.com/runpod/runpodctl): `wget -qO- cli.runpod.net | sudo bash`
- `jq`
- Your RunPod API key (`runpod.io/console/user/settings`), set via `export RUNPOD_API_KEY=...` or `runpodctl doctor`.
- Docker, only if you want to build your own image instead of the published one (see below).

**One-time setup:**

```bash
git clone https://github.com/CVE-0xSSH/llm-tunnelbox.git
cd llm-tunnelbox

cp .runpod/config.example .runpod/config
# edit .runpod/config if needed:
#   TUNNELBOX_IMAGE      -> defaults to ghcr.io/cve-0xssh/llm-tunnelbox:latest,
#                           the image this repo publishes. Point it at your own
#                           build instead if you want to customize the image.
#   TUNNELBOX_SSH_KEY    -> path to your ed25519 key (default: ~/.ssh/id_ed25519)
#   TUNNELBOX_GPU_ID     -> GPU to request (default: RTX 3090)
#   TUNNELBOX_CLOUD_TYPE -> SECURE (default) or COMMUNITY, see Cost notes below

chmod +x scripts/tunnelbox
scripts/tunnelbox setup   # creates the RunPod Template once; safe to re-run
```

`tunnelbox setup` takes the image named in `TUNNELBOX_IMAGE` and turns it into a RunPod Template — the object a Pod actually gets created from. It's a thin wrapper around `runpodctl`, and you can run the same step yourself:

```bash
runpodctl template create \
  --name llm-tunnelbox \
  --image ghcr.io/cve-0xssh/llm-tunnelbox:latest \
  --ports "22/tcp" \
  --port-labels "22=ssh" \
  --env '{"PUBLIC_KEY":"<contents of ~/.ssh/id_ed25519.pub>"}' \
  --container-disk-in-gb 20 \
  --volume-in-gb 100 \
  --volume-mount-path /workspace
```

Either way you get a Template id back. `tunnelbox setup` saves it to `.runpod/config` for you; with the raw command you'd need to pass `--template-id` yourself on every `pod create` after this.

**Every time you want to try a model:**

```bash
scripts/tunnelbox create                 # new pod, waits until SSH answers
scripts/tunnelbox connect &               # opens 127.0.0.1:11435 -> pod's Ollama
scripts/tunnelbox pull qwen3-coder:30b    # or any other model name
```

`tunnelbox create` runs `runpodctl pod create --template-id <id> --gpu-id "..." --cloud-type SECURE --wait` and tracks the resulting pod id in `.runpod/pod_id`, so `status`/`connect`/`stop`/`destroy` don't need an id passed explicitly afterward. `tunnelbox connect` is `ssh -L 11435:127.0.0.1:11434 root@<pod-ip> -p <pod-port>` using the endpoint from `runpodctl ssh info`; `tunnelbox pull` runs `ollama pull <model>` over that same SSH connection.

Point your client at `http://127.0.0.1:11435` (see [OpenCode](#opencode) below).

**Swapping models** doesn't need a new pod or any config changes:

```bash
scripts/tunnelbox pull deepseek-coder-v2:16b
```

**When you're done:**

```bash
scripts/tunnelbox stop      # keeps /workspace (models), stops GPU billing
# or
scripts/tunnelbox destroy   # terminates the pod, wipes /workspace
```

`stop` is for "I'll be back later today." `destroy` is for "I'm done with this experiment."

### Command reference

| Command | What it does |
|---|---|
| `tunnelbox setup` | Create (or reuse) the RunPod Template for the configured image |
| `tunnelbox create` | Create a pod from the template, block until SSH is reachable |
| `tunnelbox start [id]` | Start a stopped pod (tracked id if omitted) |
| `tunnelbox stop [id]` | Stop a running pod (keeps `/workspace`) |
| `tunnelbox status [id]` | Show status and cost/hr |
| `tunnelbox connect [id]` | Open the SSH tunnel to Ollama |
| `tunnelbox pull <model> [id]` | `ollama pull <model>` on the pod |
| `tunnelbox models [id]` | `ollama list` on the pod |
| `tunnelbox ssh [cmd...]` | Run a command on the pod, or open a shell |
| `tunnelbox destroy [id]` | Terminate the pod (irreversible: wipes `/workspace`) |

Commands that take `[id]` fall back to whichever pod id `tunnelbox create` last wrote to `.runpod/pod_id`.

### Cost notes

- A `Running` pod bills GPU-hours whether or not you're actively using it — `stop` or `destroy` when you're not.
- `stop` keeps `/workspace`, including the SSH host key identity — no "host key changed" warning on the next connect, though the public IP/port can still change (re-run `tunnelbox connect`).
- `destroy` wipes `/workspace` and the host identity — the next `create` starts from zero, which is expected: it's a genuinely new pod.
- `TUNNELBOX_CLOUD_TYPE=COMMUNITY` (default: `SECURE`) trades RunPod's own T3/T4 data centers for cheaper, vetted individual providers on a peer-to-peer network — lower price, more variable availability. Security posture is unaffected either way: it's set entirely by this image and entrypoint, not by who operates the physical machine.

## OpenCode

With the tunnel open (`tunnelbox connect`), add a provider to `~/.config/opencode/opencode.json`:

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

Add any other model you `tunnelbox pull` as another entry under `models`. Then in OpenCode: `/models` → pick it from "RunPod (Ollama tunnel)".

This config applies no matter which OpenCode interface you use — the TUI (`opencode`), the web UI (`opencode web`, opens in your browser), or the desktop app all read the same `opencode.json`.

## Status

Validated end-to-end: image build, SSH hardening, entrypoint, local + live pod tests, Stop→Start and Destroy→Recreate persistence behavior, `tunnelbox` CLI, and OpenCode consuming a model through the tunnel with tools working.

## Contributing

This started as one backend (Ollama) on one provider (RunPod), but it's not meant to stay that narrow. Adding a new inference backend (vLLM, llama.cpp, ...) or a new GPU provider should follow the same shape already used here: a minimal image built from the backend's official install method, SSH hardened the same way, an entrypoint that behaves correctly as PID 1, and a CLI wrapper around whatever official API or CLI the provider ships — never a scraped or unofficial one.

A few things worth holding onto in any addition:

- The security posture stays non-negotiable: no inference port exposed publicly, key-only SSH, nothing secret committed.
- Prefer a vendor's official install script, image, or CLI over reimplementing what they already maintain.
- Shell scripts should pass `shellcheck` clean.

Issues and PRs welcome.

## License

GPL-3.0 — see [LICENSE](./LICENSE).
