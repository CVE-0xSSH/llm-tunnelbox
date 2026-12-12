"""Minimal private Ollama-on-RunPod workflow."""
import argparse
from datetime import datetime, timezone
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

STATE = Path.home() / ".config" / "tunnelbox"
POD = STATE / "pod-id"
KNOWN_HOSTS = STATE / "known_hosts"
CONTROL = STATE / "ssh-control"
IMAGE = "ghcr.io/cve-0xssh/llm-tunnelbox:latest"
MODEL = re.compile(r"^[A-Za-z0-9._:/-]+$")


def die(message, code=1):
    print(message, file=sys.stderr)
    raise SystemExit(code)


def state():
    STATE.mkdir(parents=True, exist_ok=True)
    STATE.chmod(0o700)


def run(command, check=True, capture=True):
    try:
        result = subprocess.run(command, text=True, capture_output=capture, check=False)
    except FileNotFoundError:
        die(f"missing dependency: {command[0]}")
    if check and result.returncode:
        if capture:
            sys.stderr.write(result.stderr)
        die(f"command failed ({result.returncode}): {' '.join(command)}", result.returncode)
    return result


def run_json(command):
    result = run(command)
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        die(f"expected JSON from: {' '.join(command)}\ngot: {result.stdout[:500]}")


def check_model(name):
    if not MODEL.fullmatch(name):
        die("invalid model name")


def current(explicit):
    if explicit:
        return explicit
    if POD.exists() and POD.read_text().strip():
        return POD.read_text().strip()
    die("No managed pod. Run 'tunnelbox up <model>' or pass a pod id.")


def save_pod(value):
    state(); POD.write_text(value + "\n"); POD.chmod(0o600)


def pod_name():
    return f"tunnelbox-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{os.getpid()}"


def rows(headers, data):
    widths = [len(h) for h in headers]
    for row in data:
        for index, value in enumerate(row): widths[index] = max(widths[index], len(str(value)))
    for row in [headers, *data]: print("  ".join(str(value).ljust(widths[i]) for i, value in enumerate(row)))


def vram(model, supplied):
    if supplied is not None: return supplied
    name, _, tag = model.partition(":")
    request = urllib.request.Request(f"https://registry.ollama.ai/v2/library/{name}/manifests/{tag or 'latest'}", headers={"Accept": "application/vnd.oci.image.manifest.v1+json"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response: manifest = json.loads(response.read())
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError):
        die(f"cannot estimate {model}; use --vram-gb")
    weights = sum(item.get("size", 0) for item in manifest.get("layers", []) if item.get("mediaType") == "application/vnd.ollama.image.model")
    if not weights: die(f"cannot estimate {model}; use --vram-gb")
    return int(weights / 1024**3 * 1.2 + .999)


def offers(gpus, required):
    result = []
    for gpu in gpus:
        if gpu.get("memoryInGb", 0) < required: continue
        for cloud, price_key, available_key in (("SECURE", "securePricePerHr", "secureAvailable"), ("COMMUNITY", "communityPricePerHr", "communityAvailable")):
            price = gpu.get(price_key)
            if price is not None:
                available = gpu.get(available_key, gpu.get("available", False))
                result.append((not available, price, gpu, cloud, available))
    return sorted(result, key=lambda entry: (entry[0], entry[1]))


def cmd_gpus(args):
    check_model(args.model); required = vram(args.model, args.vram_gb)
    gpus = run_json(["runpodctl", "gpu", "list", "--include-unavailable", "--output", "json"])
    data = [[gpu.get("gpuId"), gpu.get("memoryInGb"), price, cloud, "yes" if available else "no", gpu.get("stockStatus", "-")] for _, price, gpu, cloud, available in offers(gpus, required)]
    print(f"Estimated minimum VRAM: ~{required} GB (weights plus context/KV-cache headroom; not a compatibility guarantee).", file=sys.stderr)
    rows(["GPU", "VRAM", "$/HR", "CLOUD", "AVAILABLE", "STOCK"], data)


def endpoint(value):
    pod = run_json(["runpodctl", "pod", "get", value, "--output", "json"])
    info = pod.get("ssh") or {}
    if not info.get("ip") or not info.get("port"):
        die("SSH is not reachable yet; inspect pod logs.")
    return info["ip"], info["port"]


def ssh(value):
    state(); host, port = endpoint(value)
    key = os.environ.get("TUNNELBOX_SSH_KEY", str(Path.home() / ".ssh" / "id_ed25519"))
    return ["ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "PreferredAuthentications=publickey", "-o", "GSSAPIAuthentication=no", "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={KNOWN_HOSTS}", "-o", "GlobalKnownHostsFile=/dev/null", "-o", "HashKnownHosts=yes", "-i", key, "-p", str(port), f"root@{host}"]


def remote(value, *command): return run([*ssh(value), *command], check=False, capture=False)


def connect(value, port):
    result = run([*ssh(value), "-M", "-S", str(CONTROL), "-fN", "-o", "ExitOnForwardFailure=yes", "-L", f"127.0.0.1:{port}:127.0.0.1:11434"], check=False)
    if result.returncode:
        sys.stderr.write(result.stderr); die("could not establish tunnel", result.returncode)
    print(f"OpenAI-compatible endpoint: http://127.0.0.1:{port}/v1")


def cmd_up(args):
    check_model(args.model)
    key = Path(os.environ.get("TUNNELBOX_SSH_KEY", str(Path.home() / ".ssh" / "id_ed25519")))
    public = key.with_suffix(key.suffix + ".pub")
    if not public.exists(): die(f"public key not found: {public}")
    command = ["runpodctl", "pod", "create", "--name", pod_name(), "--image", args.image, "--gpu-id", args.gpu, "--cloud-type", args.cloud, "--ports", "22/tcp", "--env", json.dumps({"PUBLIC_KEY": public.read_text().strip()}), "--volume-in-gb", str(args.volume_gb), "--volume-mount-path", "/workspace"]
    if args.cloud == "COMMUNITY": command.append("--public-ip")
    created = run_json([*command, "--wait", "--output", "json"])
    value = created["id"]; save_pod(value)
    print(f"Pod {value} is SSH-ready; pulling {args.model}…", file=sys.stderr)
    if remote(value, "ollama", "pull", args.model).returncode:
        run(["runpodctl", "pod", "stop", value], check=False, capture=False)
        die("model pull failed; stopped newly created pod to avoid GPU billing")
    if remote(value, "ollama", "list").returncode: die("Ollama readiness check failed; pod remains running for inspection")
    connect(value, args.local_port)


def cmd_connect(args):
    value = current(args.pod_id)
    if remote(value, "ollama", "list").returncode:
        die("Ollama is not ready; tunnel not opened")
    connect(value, args.local_port)


def cmd_status(args):
    value = current(args.pod_id); pod = run_json(["runpodctl", "pod", "get", value, "--output", "json"])
    runtime = pod.get("runtime") or {}
    print(json.dumps({"id": pod.get("id"), "gpu": pod.get("gpuDisplayName") or runtime.get("gpuDisplayName"), "runtimeStatus": pod.get("runtimeStatus"), "costPerHr": pod.get("costPerHr"), "model": "stored in /workspace", "endpoint": f"http://127.0.0.1:{args.local_port}/v1"}, indent=2))


def cmd_down(args):
    value = current(args.pod_id)
    if CONTROL.exists():
        run(["ssh", "-S", str(CONTROL), "-O", "exit", "ignored"], check=False); CONTROL.unlink(missing_ok=True)
    if run(["runpodctl", "pod", "stop", value], check=False, capture=False).returncode: die("could not stop pod; it may still be billable")
    print(f"Stopped {value}; /workspace and downloaded models are preserved.")


def parser():
    root = argparse.ArgumentParser(prog="tunnelbox"); commands = root.add_subparsers(dest="command", required=True)
    gpus = commands.add_parser("gpus"); gpus.add_argument("model"); gpus.add_argument("--vram-gb", type=int); gpus.set_defaults(func=cmd_gpus)
    up = commands.add_parser("up"); up.add_argument("model"); up.add_argument("--gpu", required=True); up.add_argument("--cloud", choices=("SECURE", "COMMUNITY"), default="SECURE"); up.add_argument("--volume-gb", type=int, default=100); up.add_argument("--image", default=os.environ.get("TUNNELBOX_IMAGE", IMAGE)); up.add_argument("--local-port", type=int, default=11435); up.set_defaults(func=cmd_up)
    for name, func in (("connect", cmd_connect), ("status", cmd_status), ("down", cmd_down)):
        command = commands.add_parser(name); command.add_argument("pod_id", nargs="?")
        if name != "down": command.add_argument("--local-port", type=int, default=11435)
        command.set_defaults(func=func)
    return root


def main():
    args = parser().parse_args()
    for binary in ("runpodctl", "ssh"):
        if shutil.which(binary) is None: die(f"missing dependency: {binary} (runpodctl supported: 3.1.x)")
    args.func(args)


if __name__ == "__main__": main()
