# syntax=docker/dockerfile:1
FROM runpod/base:1.1.0-ubuntu2404

RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        openssh-server \
        curl \
        ca-certificates \
        git \
        tini \
        procps \
        iproute2 \
        less \
    && rm -rf /var/lib/apt/lists/*

# Official install method: https://ollama.com/download/linux
RUN curl -fsSL https://ollama.com/install.sh | sh

RUN mkdir -p /run/sshd /workspace/ollama/models

COPY config/sshd_config /etc/ssh/sshd_config
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV OLLAMA_HOST=127.0.0.1:11434 \
    OLLAMA_MODELS=/workspace/ollama/models \
    OLLAMA_CONTEXT_LENGTH=32768

# Only SSH is meant to be reachable from outside the pod.
# Ollama's port is intentionally NOT declared here.
EXPOSE 22

ENTRYPOINT ["tini", "--", "/entrypoint.sh"]
