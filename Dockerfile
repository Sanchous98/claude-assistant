# syntax=docker/dockerfile:1.7
#
# Claude development assistant container:
#   - Slack Socket Mode bot (full two-way dialogue per thread, streaming replies)
#   - Claude Agent SDK / Claude Code CLI with OAuth support
#   - MCP ops tools (Slack, Splunk Enterprise, GitHub issues, persistent memory)
#   - Linux tooling + persistent cron daemon; project source mounted read-only

FROM node:22-bookworm-slim

ARG DEBIAN_FRONTEND=noninteractive
ARG CLAUDE_CODE_VERSION=2.1.352
ARG USER_UID=1000
ARG USER_GID=1000

ENV TZ=UTC \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/assistant \
    DISABLE_AUTOUPDATER=1 \
    PATH=/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# ------------------------------------------------------------------ base packages
RUN apt-get update && apt-get install -y --no-install-recommends \
      bash \
      ca-certificates \
      cron \
      curl \
      git \
      jq \
      less \
      nano \
      procps \
      python3 \
      python3-pip \
      python3-venv \
      ripgrep \
      supervisor \
      tzdata \
      vim-tiny \
    && rm -rf /var/lib/apt/lists/*

# The official node image ships a `node` user with UID/GID 1000. Rename it to
# `claude` (and honor optional host UID/GID build args) so bind-mounted and
# named volumes stay owned by the expected unprivileged user.
RUN groupmod -o -g "${USER_GID}" node \
    && usermod -o -u "${USER_UID}" -s /bin/bash -l claude -d /home/claude -m node \
    && groupmod -n claude node \
    && usermod -aG crontab claude \
    && mkdir -p /home/claude/.claude /home/claude/.assistant \
    && chown -R claude:claude /home/claude

# --------------------------------------------------------------- python venv
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip

COPY requirements.txt /opt/assistant/requirements.txt
RUN /opt/venv/bin/pip install --no-cache-dir -r /opt/assistant/requirements.txt

# ------------------------------------------------------------------ Claude Code CLI
# Pinned for reproducible builds; override with --build-arg CLAUDE_CODE_VERSION=...
RUN npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force \
    && /usr/local/bin/claude --version

# -------------------------------------------------------------------- app files
COPY assistant /opt/assistant/assistant
COPY config /opt/assistant/config
COPY tests /opt/assistant/tests
COPY scripts /opt/assistant/scripts
COPY supervisord.conf /opt/assistant/supervisord.conf
RUN chmod 0755 /opt/assistant/scripts/smoke-test.sh

COPY bin/ops-mcp /usr/local/bin/ops-mcp
COPY bin/splunk-mcp /usr/local/bin/splunk-mcp
COPY bin/slack-bot /usr/local/bin/slack-bot
COPY bin/claude-ask /usr/local/bin/claude-ask
COPY bin/healthcheck /usr/local/bin/healthcheck
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 \
      /usr/local/bin/ops-mcp \
      /usr/local/bin/splunk-mcp \
      /usr/local/bin/slack-bot \
      /usr/local/bin/claude-ask \
      /usr/local/bin/healthcheck \
      /usr/local/bin/entrypoint.sh

# ------------------------------------------------------------- runtime layout
RUN mkdir -p \
        /workspace/project \
        /workspace/work/logs \
        /workspace/.claude \
        /data/memory \
        /data/state \
        /var/log/supervisor \
        /var/spool/cron/crontabs \
    && chown -R claude:claude /workspace/work /data/memory /data/state \
    && chmod 755 /workspace /data \
    && chown root:crontab /var/spool/cron/crontabs \
    && chmod 1730 /var/spool/cron/crontabs

COPY config/CLAUDE.md /workspace/CLAUDE.md
COPY config/settings.json /workspace/.claude/settings.json
COPY config/mcp.json /workspace/.mcp.json
RUN chmod 0644 /workspace/CLAUDE.md /workspace/.mcp.json /workspace/.claude/settings.json

WORKDIR /workspace

# Entrypoint runs as root to initialize volumes/ownership + cron spool, then
# starts supervisord (cron as root, Slack bot as unprivileged `claude`).
# One-off commands (`docker compose run ...`) are automatically run as claude.
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["/usr/bin/supervisord", "-n", "-c", "/opt/assistant/supervisord.conf"]
