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

The command looks up Ollama model weights, adds approximately 20% for context/KV-cache overhead, and lists offers with available GPUs first and then by price. The estimate is useful for filtering, not a guarantee that a model, context length, and workload will fit. Use an explicit requirement if needed:

```bash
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

Add `--volume-gb 200` when the default 100 GB is insufficient. Use `--cloud COMMUNITY` only after reading the trust and networking notes below; the CLI requests a public IP there because RunPod needs it for the SSH readiness check.

### 3. Configure and use OpenCode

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

### 4. Check cost and stop when finished

```bash
tunnelbox status
tunnelbox down
```

`down` closes the managed SSH connection and stops the Pod. It preserves `/workspace`, including downloaded models, but a running Pod bills even when idle.

## Command reference

```text
tunnelbox gpus <model> [--vram-gb N]
tunnelbox up <model> --gpu <gpu> [--cloud SECURE|COMMUNITY] [--volume-gb N]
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
