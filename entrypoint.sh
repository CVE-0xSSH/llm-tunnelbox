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
# sshd refuses to load a private key that isn't tightly permissioned, and
# /workspace's network filesystem doesn't reliably preserve chmod 600 (seen
# in practice: keys came back as 0666 and sshd exited with "bad permissions").
# So the live keys stay in /etc/ssh (a normal local filesystem, where chmod
# actually sticks), and a backup copy lives in /workspace purely to restore
# the same identity on the next start -- avoiding "host key changed"
# warnings across a Stop -> Start. A fresh identity is expected on
# Destroy -> Recreate, since that's genuinely a new host.
mkdir -p /run/sshd
BACKUP_DIR=/workspace/ssh_host_keys
mkdir -p "$BACKUP_DIR"

if [ -f "$BACKUP_DIR/ssh_host_ed25519_key" ] && [ -f "$BACKUP_DIR/ssh_host_rsa_key" ]; then
  cp "$BACKUP_DIR/ssh_host_ed25519_key" "$BACKUP_DIR/ssh_host_rsa_key" /etc/ssh/
else
  ssh-keygen -A >/dev/null
  cp /etc/ssh/ssh_host_ed25519_key /etc/ssh/ssh_host_rsa_key "$BACKUP_DIR/"
fi
chmod 600 /etc/ssh/ssh_host_ed25519_key /etc/ssh/ssh_host_rsa_key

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
