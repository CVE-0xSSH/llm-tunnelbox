#!/usr/bin/env bash
set -euo pipefail

log() { printf '[entrypoint] %s\n' "$*" >&2; }

# 1. authorized_keys from env var (PUBLIC_KEY is RunPod's convention; SSH_PUBLIC_KEY accepted too)
mkdir -p /root/.ssh
chmod 700 /root/.ssh

PUBKEY="${PUBLIC_KEY:-${SSH_PUBLIC_KEY:-}}"
if [ -z "$PUBKEY" ]; then
  log "ERROR: no public key provided (set PUBLIC_KEY or SSH_PUBLIC_KEY). Refusing to start."
  exit 1
fi
printf '%s\n' "$PUBKEY" > /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys

# 2. sshd runtime dir + host keys.
# Generated once into /workspace (persistent storage) so they survive a
# Stop -> Start of the same pod, not just regenerated (and flagged as
# "changed") on every restart. A fresh set is expected on Destroy -> Recreate,
# since that's genuinely a new host.
mkdir -p /run/sshd
# Must match the HostKey paths in config/sshd_config.
HOSTKEY_DIR=/workspace/ssh_host_keys
mkdir -p "$HOSTKEY_DIR"
[ -f "$HOSTKEY_DIR/ssh_host_ed25519_key" ] || ssh-keygen -q -t ed25519 -N "" -f "$HOSTKEY_DIR/ssh_host_ed25519_key"
[ -f "$HOSTKEY_DIR/ssh_host_rsa_key" ] || ssh-keygen -q -t rsa -b 4096 -N "" -f "$HOSTKEY_DIR/ssh_host_rsa_key"
chmod 600 "$HOSTKEY_DIR"/ssh_host_*_key

# 3. models dir (works whether /workspace is a Volume Disk or a Network Volume)
mkdir -p "${OLLAMA_MODELS:-/workspace/ollama/models}"

# 4. start sshd in background
/usr/sbin/sshd
sleep 1
if ! pgrep -x sshd >/dev/null; then
  log "ERROR: sshd failed to start"
  exit 1
fi
log "sshd up on :22"

# 5. ollama serve is the foreground process; tini (PID 1) forwards signals to it
# and reaps sshd's per-connection children.
log "starting ollama serve (models: ${OLLAMA_MODELS:-/workspace/ollama/models})"
exec ollama serve
