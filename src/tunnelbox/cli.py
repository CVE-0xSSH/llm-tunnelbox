#!/usr/bin/env python3
"""tunnelbox -- thin wrapper around runpodctl for the llm-tunnelbox project."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

# src/tunnelbox/cli.py -> src/tunnelbox -> src -> repo root
REPO_DIR = Path(__file__).resolve().parent.parent.parent
STATE_DIR = REPO_DIR / ".runpod"
CONFIG_FILE = STATE_DIR / "config"
POD_ID_FILE = STATE_DIR / "pod_id"
TUNNELS_FILE = STATE_DIR / "tunnels.json"

DEFAULTS = {
    "TUNNELBOX_GPU_ID": "NVIDIA GeForce RTX 3090",
    "TUNNELBOX_CLOUD_TYPE": "SECURE",
    "TUNNELBOX_SSH_KEY": str(Path.home() / ".ssh" / "id_ed25519"),
    "TUNNELBOX_LOCAL_PORT": "11435",
    "TUNNELBOX_REMOTE_PORT": "11434",
    "TUNNELBOX_TEMPLATE_NAME": "llm-tunnelbox",
    "TUNNELBOX_CONTAINER_DISK_GB": "20",
    "TUNNELBOX_VOLUME_GB": "100",
}


def die(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


def need(binary):
    if shutil.which(binary) is None:
        die(f"missing dependency: {binary}")


def load_config():
    """Config file values override any pre-existing env vars of the same
    name (matching the old bash script's `source config` behavior);
    DEFAULTS fill in anything still unset."""
    cfg = dict(os.environ)
    if CONFIG_FILE.exists():
        for raw in CONFIG_FILE.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            cfg[key] = os.path.expandvars(value)
    for key, default in DEFAULTS.items():
        cfg.setdefault(key, default)
    return cfg


def update_config_value(key, value):
    lines = CONFIG_FILE.read_text().splitlines() if CONFIG_FILE.exists() else []
    for i, line in enumerate(lines):
        if line.startswith(f"{key}="):
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    CONFIG_FILE.write_text("\n".join(lines) + "\n")


def run(cmd, capture=True, check=True, input_text=None):
    """Run a subprocess. capture=False streams stdio through (for
    interactive ssh / long-running ollama pull output)."""
    try:
        result = subprocess.run(
            cmd,
            capture_output=capture,
            text=True,
            input=input_text,
            check=False,
        )
    except FileNotFoundError as e:
        die(f"command not found: {e.filename}")
    if check and result.returncode != 0:
        if capture:
            sys.stderr.write(result.stderr or "")
        die(f"command failed ({result.returncode}): {' '.join(cmd)}", result.returncode)
    return result


def run_json(cmd):
    result = run(cmd)
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        die(f"expected JSON from: {' '.join(cmd)}\ngot: {result.stdout[:500]}")


def print_table(headers, rows):
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))
    def fmt(row):
        return "  ".join(str(c).ljust(widths[i]) for i, c in enumerate(row))
    print(fmt(headers))
    for row in rows:
        print(fmt(row))


def pid_alive(pid):
    """True if `pid` is a live process that is actually our ssh tunnel.

    A plain "does this pid exist" check isn't enough: pids get recycled,
    so a tunnel's ssh process can die and, later, an unrelated process
    can reuse the exact same pid. Without confirming identity, we'd
    treat that unrelated process as a live tunnel -- and worse, 'disconnect'
    would send it SIGTERM. Where /proc is available (Linux), cross-check
    the process name; elsewhere fall back to existence-only.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

    comm_file = Path(f"/proc/{pid}/comm")
    if comm_file.exists():
        try:
            return comm_file.read_text().strip() == "ssh"
        except OSError:
            return True  # couldn't verify -- assume alive rather than false-prune
    return True  # no /proc (e.g. macOS) -- fall back to liveness-only check


def load_tunnels():
    if not TUNNELS_FILE.exists():
        return []
    try:
        return json.loads(TUNNELS_FILE.read_text())
    except json.JSONDecodeError:
        return []


def save_tunnels(tunnels):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    TUNNELS_FILE.write_text(json.dumps(tunnels, indent=2) + "\n")


def prune_tunnels():
    tunnels = [t for t in load_tunnels() if pid_alive(t["pid"])]
    save_tunnels(tunnels)
    return tunnels


def record_tunnel(pid, pod_id, local_port, remote_port, log_path):
    tunnels = prune_tunnels()
    tunnels.append({
        "pid": pid, "pod_id": pod_id, "local_port": local_port,
        "remote_port": remote_port, "log": str(log_path),
    })
    save_tunnels(tunnels)


def resolve_id(explicit_id):
    if explicit_id:
        return explicit_id
    if POD_ID_FILE.exists():
        tracked = POD_ID_FILE.read_text().strip()
        if tracked:
            return tracked
    die(f"No pod id given and none tracked in {POD_ID_FILE}. Run 'tunnelbox create' or pass an id explicitly.")


def fetch_ssh_endpoint(pod_id):
    info = run_json(["runpodctl", "ssh", "info", pod_id, "-o", "json"])
    host = info.get("ip")
    port = info.get("port")
    if not host or host == "null":
        die("No public IP/port yet -- is the pod Running? Check with 'tunnelbox status'.")
    return host, port


def ssh_command(cfg, host, port, extra_args):
    return [
        "ssh", "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes",
        # Restrict to key-based auth only. Some distros (Debian/Kali among
        # them) enable GSSAPIAuthentication by default in /etc/ssh/ssh_config;
        # that negotiation happens before publickey is even tried and can
        # touch the controlling terminal in ways BatchMode alone doesn't
        # suppress. We only ever authenticate with TUNNELBOX_SSH_KEY, so
        # nothing else should be attempted regardless of the client's
        # system-wide ssh_config defaults.
        "-o", "PreferredAuthentications=publickey", "-o", "GSSAPIAuthentication=no",
        "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
        "-i", cfg["TUNNELBOX_SSH_KEY"], "-p", str(port), f"root@{host}",
        *extra_args,
    ]


# ---- commands ----

def cmd_setup(cfg, args):
    image = cfg.get("TUNNELBOX_IMAGE")
    if not image:
        die(f"Set TUNNELBOX_IMAGE in {CONFIG_FILE}, e.g. ghcr.io/you/llm-tunnelbox:latest")
    pubkey_file = Path(cfg["TUNNELBOX_SSH_KEY"] + ".pub")
    if not pubkey_file.exists():
        die(f"Public key not found: {pubkey_file}")

    template_id = cfg.get("TUNNELBOX_TEMPLATE_ID")
    if template_id and template_id != "your-template-id":
        check = run(["runpodctl", "template", "get", template_id], check=False)
        if check.returncode == 0:
            print(f"Template already set up: {template_id}", file=sys.stderr)
            return

    print(f"Creating RunPod template '{cfg['TUNNELBOX_TEMPLATE_NAME']}' from {image}...", file=sys.stderr)
    pubkey = pubkey_file.read_text().strip()
    env_json = json.dumps({"PUBLIC_KEY": pubkey})
    out = run_json([
        "runpodctl", "template", "create",
        "--name", cfg["TUNNELBOX_TEMPLATE_NAME"],
        "--image", image,
        "--ports", "22/tcp",
        "--port-labels", "22=ssh",
        "--env", env_json,
        "--container-disk-in-gb", cfg["TUNNELBOX_CONTAINER_DISK_GB"],
        "--volume-in-gb", cfg["TUNNELBOX_VOLUME_GB"],
        "--volume-mount-path", "/workspace",
        "-o", "json",
    ])
    new_id = out["id"]
    update_config_value("TUNNELBOX_TEMPLATE_ID", new_id)
    print(f"Template created and saved to {CONFIG_FILE}: {new_id}", file=sys.stderr)


def cmd_create(cfg, args):
    template_id = cfg.get("TUNNELBOX_TEMPLATE_ID")
    if not template_id or template_id == "your-template-id":
        die("No template configured. Run 'tunnelbox setup' first.")
    print(f"Creating pod from template {template_id} on {cfg['TUNNELBOX_GPU_ID']} ({cfg['TUNNELBOX_CLOUD_TYPE']})...", file=sys.stderr)
    out = run_json([
        "runpodctl", "pod", "create",
        "--template-id", template_id,
        "--gpu-id", cfg["TUNNELBOX_GPU_ID"],
        "--cloud-type", cfg["TUNNELBOX_CLOUD_TYPE"],
        "--wait", "-o", "json",
    ])
    pod_id = out["id"]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    POD_ID_FILE.write_text(pod_id)
    print(f"Pod created and SSH-reachable: {pod_id}", file=sys.stderr)
    print(json.dumps(out, indent=2))

    if args.model:
        print(file=sys.stderr)
        print(f"Pulling {args.model} on pod {pod_id}...", file=sys.stderr)
        code = _pull_model(cfg, pod_id, args.model)
        if code != 0:
            print(
                f"Warning: pod is up, but pulling '{args.model}' failed (exit {code}). "
                f"Run 'tunnelbox pull {args.model}' to retry.",
                file=sys.stderr,
            )


def cmd_start(cfg, args):
    run(["runpodctl", "pod", "start", resolve_id(args.id)], capture=False)


def cmd_stop(cfg, args):
    run(["runpodctl", "pod", "stop", resolve_id(args.id)], capture=False)


def cmd_status(cfg, args):
    pod_id = resolve_id(args.id)
    out = run_json(["runpodctl", "pod", "get", pod_id, "-o", "json"])
    fields = ["id", "name", "desiredStatus", "runtimeStatus", "costPerHr", "uptimeSeconds"]
    print(json.dumps({k: out.get(k) for k in fields}, indent=2))


def cmd_pods(cfg, args):
    pods = run_json(["runpodctl", "pod", "list", "-a", "-o", "json"])
    rows = [
        [p.get("id"), p.get("name"), p.get("desiredStatus"), p.get("runtimeStatus"), p.get("costPerHr", "-")]
        for p in pods
    ]
    print_table(["ID", "NAME", "DESIRED", "RUNTIME", "$/HR"], rows)


def cmd_gpus(cfg, args):
    modeltag = args.model
    if ":" in modeltag:
        model, tag = modeltag.split(":", 1)
    else:
        model, tag = modeltag, "latest"

    if args.vram_gb is not None:
        required_gb = args.vram_gb
    else:
        url = f"https://registry.ollama.ai/v2/library/{model}/manifests/{tag}"
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.manifest.v1+json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                manifest = json.loads(resp.read())
        except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError):
            die(
                f"Couldn't auto-detect the size of '{modeltag}' from registry.ollama.ai.\n"
                f"Check https://ollama.com/library/{model} for the tag, or pass it manually:\n"
                f"  tunnelbox gpus {modeltag} --vram-gb <N>"
            )
        layers = manifest.get("layers", []) or []
        total_bytes = sum(
            layer.get("size", 0) for layer in layers
            if layer.get("mediaType") == "application/vnd.ollama.image.model"
        )
        if not total_bytes:
            die(
                f"Couldn't auto-detect the size of '{modeltag}' from registry.ollama.ai.\n"
                f"Check https://ollama.com/library/{model} for the tag, or pass it manually:\n"
                f"  tunnelbox gpus {modeltag} --vram-gb <N>"
            )
        # weights size + ~20% headroom for context/KV cache, rounded up
        required_gb = int((total_bytes / 1073741824) * 1.2 + 0.999)

    print(f"Estimated VRAM for {modeltag}: ~{required_gb} GB (weights + context headroom)", file=sys.stderr)
    print(file=sys.stderr)

    gpus = run_json(["runpodctl", "gpu", "list", "--include-unavailable", "-o", "json"])
    candidates = []
    for g in gpus:
        if g.get("memoryInGb", 0) < required_gb:
            continue
        secure = g.get("securePricePerHr")
        community = g.get("communityPricePerHr")
        if secure is not None and community is not None:
            price, cloud = (secure, "SECURE") if secure <= community else (community, "COMMUNITY")
        elif secure is not None:
            price, cloud = secure, "SECURE"
        elif community is not None:
            price, cloud = community, "COMMUNITY"
        else:
            continue
        candidates.append((price, cloud, g))

    candidates.sort(key=lambda c: c[0])
    rows = [
        [g["gpuId"], g["memoryInGb"], price, cloud, "yes" if g.get("available") else "NO", g.get("stockStatus", "-")]
        for price, cloud, g in candidates
    ]
    print_table(["GPU_ID", "VRAM_GB", "$/HR", "CLOUD", "AVAILABLE", "STOCK"], rows)
    print(file=sys.stderr)
    print("Set TUNNELBOX_GPU_ID and TUNNELBOX_CLOUD_TYPE in .runpod/config from the row you want.", file=sys.stderr)


def cmd_connect(cfg, args):
    pod_id = resolve_id(args.id)
    print(f"Fetching SSH endpoint for {pod_id}...", file=sys.stderr)
    host, port = fetch_ssh_endpoint(pod_id)
    local_port = cfg["TUNNELBOX_LOCAL_PORT"]
    remote_port = cfg["TUNNELBOX_REMOTE_PORT"]
    pid = os.getpid()
    log_path = STATE_DIR / f"tunnel-{pid}.log"
    print(f"Tunnel: 127.0.0.1:{local_port} -> {host}:{port} -> 127.0.0.1:{remote_port}", file=sys.stderr)
    print(f"ssh's own output goes to {log_path}, not this terminal.", file=sys.stderr)
    print("Ctrl+C to stop, or run with '&' and stop later with 'tunnelbox disconnect'.", file=sys.stderr)

    record_tunnel(pid, pod_id, local_port, remote_port, log_path)

    ssh_cmd = [
        "ssh", "-N", "-o", "ExitOnForwardFailure=yes", "-o", "StrictHostKeyChecking=accept-new",
        "-o", "BatchMode=yes",
        # See the matching comment in ssh_command() -- restrict to key-only
        # auth so a client-side ssh_config default (e.g. Debian/Kali's
        # GSSAPIAuthentication yes) can never get a chance to touch the tty.
        "-o", "PreferredAuthentications=publickey", "-o", "GSSAPIAuthentication=no",
        "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
        "-L", f"{local_port}:127.0.0.1:{remote_port}",
        "-i", cfg["TUNNELBOX_SSH_KEY"], "-p", str(port), f"root@{host}",
    ]

    # Detach stdio from the controlling terminal before exec. A backgrounded
    # ssh ('tunnelbox connect &') that still writes to the tty can get
    # stopped by the shell with SIGTTOU (or SIGTTIN on a stdin read) the
    # moment it tries -- e.g. a "permanently added to known hosts" notice.
    # A stopped-not-dead process still looks "alive" to ps/pid_alive, but
    # never finishes setting up (or keeps serving) the port forward, which
    # looks exactly like a hung tunnel. Redirecting stdio to a real file
    # sidesteps this in both foreground and backgrounded use -- Ctrl+C
    # still works in the foreground case, since SIGINT delivery depends on
    # the process group owning the terminal, not on what stdin points to.
    #
    # This alone isn't enough, though: an encrypted private key makes ssh
    # prompt for its passphrase by opening /dev/tty directly, which bypasses
    # this redirect entirely and can trigger the exact same SIGTTOU freeze.
    # BatchMode=yes (set on ssh_cmd above) rules that out -- ssh never
    # attempts any interactive prompt, so an unusable key fails fast with a
    # clear error in the log instead of hanging silently in the background.
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    devnull_fd = os.open(os.devnull, os.O_RDONLY)
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(devnull_fd, 0)
    os.dup2(log_fd, 1)
    os.dup2(log_fd, 2)
    os.close(devnull_fd)
    os.close(log_fd)

    # os.execvp replaces this process image (same PID) with ssh -- exactly
    # like the old `exec ssh ...` in bash, so the pid recorded above stays
    # valid whether this runs in the foreground or backgrounded with `&`.
    os.execvp("ssh", ssh_cmd)


def cmd_tunnels(cfg, args):
    tunnels = prune_tunnels()
    if not tunnels:
        print("No active tunnels.", file=sys.stderr)
        return
    rows = [
        [t["pid"], t["pod_id"], t["local_port"], t["remote_port"], t.get("log", "-")]
        for t in tunnels
    ]
    print_table(["PID", "POD_ID", "LOCAL_PORT", "REMOTE_PORT", "LOG"], rows)


def cmd_disconnect(cfg, args):
    tunnels = prune_tunnels()
    if not tunnels:
        print("No active tunnels.", file=sys.stderr)
        return

    target = args.target
    if not target:
        if len(tunnels) > 1:
            print("More than one tunnel is running -- specify a pid or pod id:", file=sys.stderr)
            cmd_tunnels(cfg, args)
            sys.exit(1)
        target = str(tunnels[0]["pid"])

    remaining = []
    matched = False
    for t in tunnels:
        if str(t["pid"]) == str(target) or t["pod_id"] == target:
            try:
                os.kill(t["pid"], 15)
                print(f"Stopped tunnel pid {t['pid']} (pod {t['pod_id']}, port {t['local_port']}).", file=sys.stderr)
            except ProcessLookupError:
                print(f"pid {t['pid']} was already gone.", file=sys.stderr)
            log = t.get("log")
            if log:
                Path(log).unlink(missing_ok=True)
            matched = True
        else:
            remaining.append(t)
    save_tunnels(remaining)
    if not matched:
        print(f"No tunnel found matching '{target}'.", file=sys.stderr)


def _pull_model(cfg, pod_id, model):
    host, port = fetch_ssh_endpoint(pod_id)
    cmd = ssh_command(cfg, host, port, [f"ollama pull {model}"])
    result = run(cmd, capture=False, check=False)
    return result.returncode


def cmd_pull(cfg, args):
    pod_id = resolve_id(args.id)
    print(f"Pulling {args.model} on pod {pod_id}...", file=sys.stderr)
    sys.exit(_pull_model(cfg, pod_id, args.model))


def cmd_models(cfg, args):
    pod_id = resolve_id(args.id)
    host, port = fetch_ssh_endpoint(pod_id)
    cmd = ssh_command(cfg, host, port, ["ollama list"])
    result = run(cmd, capture=False, check=False)
    sys.exit(result.returncode)


def cmd_ssh(cfg, args):
    pod_id = resolve_id(None)
    host, port = fetch_ssh_endpoint(pod_id)
    cmd = ssh_command(cfg, host, port, args.cmd)
    result = run(cmd, capture=False, check=False)
    sys.exit(result.returncode)


def cmd_destroy(cfg, args):
    pod_id = resolve_id(args.id)
    ans = input(f"Terminate pod {pod_id}? This deletes everything in /workspace. [y/N] ")
    if ans.strip().lower() != "y":
        print("Aborted.", file=sys.stderr)
        return
    run(["runpodctl", "pod", "delete", pod_id], capture=False)
    if POD_ID_FILE.exists():
        POD_ID_FILE.unlink()


def build_parser():
    p = argparse.ArgumentParser(prog="tunnelbox", add_help=True)
    sub = p.add_subparsers(dest="command")

    sub.add_parser("setup")

    sp = sub.add_parser("create")
    sp.add_argument("--model", default=None, help="pull this model immediately once the pod is SSH-reachable")

    for name in ("start", "stop", "status", "connect"):
        sp = sub.add_parser(name)
        sp.add_argument("id", nargs="?", default=None)

    sub.add_parser("pods")

    sp = sub.add_parser("gpus")
    sp.add_argument("model")
    sp.add_argument("--vram-gb", type=int, default=None)

    sub.add_parser("tunnels")

    sp = sub.add_parser("disconnect")
    sp.add_argument("target", nargs="?", default=None)

    sp = sub.add_parser("pull")
    sp.add_argument("model")
    sp.add_argument("id", nargs="?", default=None)

    sp = sub.add_parser("models")
    sp.add_argument("id", nargs="?", default=None)

    sp = sub.add_parser("ssh")
    sp.add_argument("cmd", nargs=argparse.REMAINDER)

    sp = sub.add_parser("destroy")
    sp.add_argument("id", nargs="?", default=None)

    return p


COMMANDS = {
    "setup": cmd_setup, "create": cmd_create, "start": cmd_start, "stop": cmd_stop,
    "status": cmd_status, "pods": cmd_pods, "gpus": cmd_gpus, "connect": cmd_connect,
    "tunnels": cmd_tunnels, "disconnect": cmd_disconnect, "pull": cmd_pull,
    "models": cmd_models, "ssh": cmd_ssh, "destroy": cmd_destroy,
}


def main():
    parser = build_parser()
    args = parser.parse_args()
    if not args.command:
        parser.print_help(sys.stderr)
        sys.exit(1)

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    need("runpodctl")
    need("ssh")

    cfg = load_config()
    COMMANDS[args.command](cfg, args)


if __name__ == "__main__":
    main()
