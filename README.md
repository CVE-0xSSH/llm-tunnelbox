# ollama-runpod-tunnel

Reproducible, security-first setup for running LLMs with [Ollama](https://ollama.com) on [RunPod](https://runpod.io) GPUs, consumed privately from a local machine over an SSH tunnel.

## Why

A ready-to-use container for anyone who wants to run local models securely on a RunPod GPU and consume them from local AI coding clients — [OpenCode](https://opencode.ai), [Claude Code](https://claude.com/claude-code), and others — with their own MCP servers, Skills, and dev tools, without ever exposing the inference endpoint to the internet.

It started from a community Ollama template on RunPod with no `openssh-server`, and from finding out RunPod's managed SSH proxy (`ssh.runpod.io`) doesn't support port forwarding. This repo replaces that manual, per-pod patching with a minimal, versioned image that comes up correctly configured every time, with no secrets baked in.

## Architecture

```mermaid
flowchart TB
    subgraph local["Local machine"]
        clients["AI coding clients<br/>OpenCode · Claude Code · others"]
        tools["MCP servers · Skills · dev tools"]
        endpoint["http://127.0.0.1:11435"]
        clients --- tools
        clients --> endpoint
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

Everything on the local side — the client, MCPs, Skills, tools — runs on your own machine. RunPod is only the GPU inference backend, reached exclusively through the tunnel:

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

## Status

Work in progress, built in a fixed order (image → SSH → entrypoint → local build/test → registry → RunPod template → live test → persistence → CLI → OpenCode). Not yet runnable end-to-end on RunPod.

## Requirements

- RunPod account
- Ed25519 SSH key pair
- Docker
- A local AI coding client (e.g. [OpenCode](https://opencode.ai) or [Claude Code](https://claude.com/claude-code))

## License

GPL-3.0 — see [LICENSE](./LICENSE).
