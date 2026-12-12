"""Minimal private Ollama-on-RunPod workflow."""
import argparse
from datetime import datetime, timezone
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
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


def run_progress(command, label):
    try:
        with tempfile.TemporaryFile(mode="w+") as output:
            process = subprocess.Popen(command, text=True, stdout=output, stderr=subprocess.STDOUT)
            frames = "|/-\\"
            frame = 0
            announced = False
            while process.poll() is None:
                if sys.stderr.isatty():
                    sys.stderr.write(f"\r{label} {frames[frame % len(frames)]}")
                    sys.stderr.flush()
                    frame += 1
                elif not announced:
                    print(label, file=sys.stderr, flush=True)
                    announced = True
                time.sleep(.1)
            if sys.stderr.isatty(): print(f"\r{label} done.   ", file=sys.stderr)
            output.seek(0)
            return subprocess.CompletedProcess(command, process.returncode, output.read())
    except FileNotFoundError:
        die(f"missing dependency: {command[0]}")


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


# GGUF metadata value types (ggml.h gguf_type enum). 9 (array) and 8 (string)
# are handled separately in _gguf_value; the rest are fixed-size scalars.
_GGUF_SCALAR_FMT = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "B", 10: "Q", 11: "q", 12: "d"}


def _gguf_u32(buf, off): return struct.unpack_from("<I", buf, off)[0], off + 4
def _gguf_u64(buf, off): return struct.unpack_from("<Q", buf, off)[0], off + 8


def _gguf_string(buf, off):
    length, off = _gguf_u64(buf, off)
    return buf[off:off + length].decode("utf-8", "replace"), off + length


def _gguf_value(buf, off, vtype):
    if vtype == 8: return _gguf_string(buf, off)
    if vtype == 9:
        elem_type, off = _gguf_u32(buf, off)
        count, off = _gguf_u64(buf, off)
        values = []
        for _ in range(count):
            value, off = _gguf_value(buf, off, elem_type)
            values.append(value)
        return values, off
    fmt = _GGUF_SCALAR_FMT.get(vtype)
    if fmt is None: raise ValueError(f"unsupported GGUF value type {vtype}")
    size = struct.calcsize("<" + fmt)
    return struct.unpack_from("<" + fmt, buf, off)[0], off + size


def gguf_metadata(buf):
    """Parse the key/value metadata header of a GGUF file (no tensor data)."""
    if buf[:4] != b"GGUF": raise ValueError("not a GGUF file")
    off = 4
    _, off = _gguf_u32(buf, off)  # version
    _, off = _gguf_u64(buf, off)  # tensor_count
    kv_count, off = _gguf_u64(buf, off)
    meta = {}
    for _ in range(kv_count):
        key, off = _gguf_string(buf, off)
        vtype, off = _gguf_u32(buf, off)
        meta[key], off = _gguf_value(buf, off, vtype)
    return meta


def fetch_manifest(model):
    name, _, tag = model.partition(":")
    request = urllib.request.Request(f"https://registry.ollama.ai/v2/library/{name}/manifests/{tag or 'latest'}", headers={"Accept": "application/vnd.oci.image.manifest.v1+json"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response: return json.loads(response.read())
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError):
        die(f"cannot fetch manifest for {model}")


def weights_layer(manifest, model):
    name, _, _ = model.partition(":")
    layer = next((item for item in manifest.get("layers", []) if item.get("mediaType") == "application/vnd.ollama.image.model"), None)
    if not layer or not layer.get("size") or not layer.get("digest"): die(f"cannot find model weights for {model}")
    return name, layer["digest"], layer["size"]


def fetch_gguf_metadata(name, digest):
    """Range-fetch just enough of the GGUF header to read its metadata (not the tensor weights)."""
    url = f"https://registry.ollama.ai/v2/library/{name}/blobs/{digest}"
    for size in (2 * 1024**2, 16 * 1024**2, 64 * 1024**2):
        request = urllib.request.Request(url, headers={"Range": f"bytes=0-{size - 1}"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response: buf = response.read()
            return gguf_metadata(buf)
        except (urllib.error.URLError, urllib.error.HTTPError):
            return None
        except (struct.error, ValueError):
            continue  # metadata (e.g. a large vocab array) didn't fit; fetch more
    return None


def model_requirements(model):
    """Weight size plus, when the GGUF header is readable, max context and KV-cache cost per token."""
    manifest = fetch_manifest(model)
    name, digest, weights_bytes = weights_layer(manifest, model)
    info = {"weights_bytes": weights_bytes, "max_context": None, "kv_bytes_per_token": None}
    meta = fetch_gguf_metadata(name, digest)
    if not meta: return info
    arch = meta.get("general.architecture")
    def field(key, default=None): return meta.get(f"{arch}.{key}", default)
    block_count = field("block_count")
    head_count = field("attention.head_count")
    head_count_kv = field("attention.head_count_kv", head_count)
    embedding_length = field("embedding_length")
    key_length = field("attention.key_length") or (embedding_length // head_count if head_count else None)
    value_length = field("attention.value_length", key_length)
    info["max_context"] = field("context_length")
    if all(isinstance(value, int) and value > 0 for value in (block_count, head_count_kv, key_length, value_length)):
        # 2 bytes/element (fp16 KV cache, Ollama's default); K and V are each cached separately.
        info["kv_bytes_per_token"] = block_count * head_count_kv * (key_length + value_length) * 2
    return info


def estimate_vram_gb(info, context):
    total = info["weights_bytes"]
    if context and info["kv_bytes_per_token"]: total += info["kv_bytes_per_token"] * context
    margin = 1.1 if info["kv_bytes_per_token"] else 1.2  # less headroom needed once KV cache is already counted
    return int(total / 1024**3 * margin + .999)


def vram(model, supplied):
    if supplied is not None: return supplied
    info = model_requirements(model)
    return estimate_vram_gb(info, None)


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


def resolve_context(model, requested, info):
    """'max' uses the model's own context_length from its GGUF header; a number is validated against it."""
    if requested == "max":
        if info["max_context"]: return info["max_context"]
        print(f"warning: could not read {model}'s max context from its GGUF metadata; estimating weights only", file=sys.stderr)
        return None
    if not re.fullmatch(r"\d+", requested): die("--context must be a positive integer or 'max'")
    value = int(requested)
    if info["max_context"] and value > info["max_context"]:
        die(f"--context {value} exceeds {model}'s max context of {info['max_context']}")
    return value


def cmd_gpus(args):
    check_model(args.model)
    if args.vram_gb is not None:
        required, context = args.vram_gb, None
    else:
        info = model_requirements(args.model)
        context = resolve_context(args.model, args.context, info)
        required = estimate_vram_gb(info, context)
    gpus = run_json(["runpodctl", "gpu", "list", "--include-unavailable", "--output", "json"])
    data = [[gpu.get("gpuId"), gpu.get("memoryInGb"), price, cloud, "yes" if available else "no", gpu.get("stockStatus", "-")] for _, price, gpu, cloud, available in offers(gpus, required)]
    detail = f"at {context} tokens of context" if context else "weights only; context unknown"
    print(f"Estimated VRAM for {args.model} ({detail}): ~{required} GB (not a compatibility guarantee).", file=sys.stderr)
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
    context = resolve_context(args.model, args.context, model_requirements(args.model))
    env = {"PUBLIC_KEY": public.read_text().strip()}
    if context: env["OLLAMA_CONTEXT_LENGTH"] = str(context)
    command = ["runpodctl", "pod", "create", "--name", pod_name(), "--image", args.image, "--gpu-id", args.gpu, "--cloud-type", args.cloud, "--ports", "22/tcp", "--env", json.dumps(env), "--volume-in-gb", str(args.volume_gb), "--volume-mount-path", "/workspace"]
    created = run_json([*command, "--wait", "--output", "json"])
    value = created["id"]; save_pod(value)
    if context: print(f"Pod {value}: Ollama will load {args.model} with up to {context} tokens of context.", file=sys.stderr)
    if run_progress([*ssh(value), "ollama", "pull", args.model], f"Pod {value} is SSH-ready; pulling {args.model}…").returncode:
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
    gpus = commands.add_parser("gpus"); gpus.add_argument("model"); gpus.add_argument("--vram-gb", type=int); gpus.add_argument("--context", default="max", help="tokens, or 'max' for the model's own context_length (default)"); gpus.set_defaults(func=cmd_gpus)
    up = commands.add_parser("up"); up.add_argument("model"); up.add_argument("--gpu", required=True); up.add_argument("--cloud", choices=("SECURE", "COMMUNITY"), default="SECURE"); up.add_argument("--volume-gb", type=int, default=100); up.add_argument("--image", default=os.environ.get("TUNNELBOX_IMAGE", IMAGE)); up.add_argument("--local-port", type=int, default=11435); up.add_argument("--context", default="max", help="tokens, or 'max' for the model's own context_length (default); sets OLLAMA_CONTEXT_LENGTH on the pod"); up.set_defaults(func=cmd_up)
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
