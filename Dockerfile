# Kirana shop agent — Telegram long-polling worker.
#
# There is no web server here. The container's only job is to keep one process
# polling Telegram and to keep /data on a volume, so nothing in this file is
# specific to a host: it runs the same on Fly, on Railway, on a Hetzner box with
# docker compose, or on a laptop.
#
# Two things about this image are worth reading before changing it.
#
# 1. **Debian, not Alpine.** The Claude Agent SDK drives the `claude` CLI as a
#    subprocess, and the SDK's manylinux wheel *bundles* that binary
#    (~85 MB compressed). That means no Node, no `npm install -g`, and no version
#    skew between the SDK and the CLI. But it is a glibc binary and there is no
#    musl wheel — on Alpine, pip falls back to the 300 KB sdist, which contains
#    no CLI at all, and the failure only shows up at the first message with
#    "Claude Code not found". A slim Debian base costs ~40 MB and removes the
#    whole class of problem.
#
# 2. **CLAUDE_CONFIG_DIR points at the volume.** The CLI stores conversation
#    sessions under its config directory. The shop's durable state is in SQLite
#    and does not depend on this, but `resume` after a restart does: without it,
#    every deploy silently starts every chat from scratch.

FROM python:3.12-slim-bookworm AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Certificates for the Anthropic and Telegram APIs; tini so a docker stop
# actually stops the poller instead of waiting out the timeout.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates tini \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies first, against a stub package, so editing a source file does not
# re-download the 85 MB SDK wheel on every build.
COPY pyproject.toml ./
COPY src/kirana/__init__.py src/kirana/__init__.py
RUN pip install --no-cache-dir .

COPY src/ src/
COPY .claude/skills/ .claude/skills/
RUN pip install --no-cache-dir --no-deps --force-reinstall .

# /data is the volume: the SQLite database, the generated PDFs and decks, the
# CLI's session store, and matplotlib's font cache. Everything mutable, one mount.
RUN useradd --create-home --uid 10001 kirana \
 && mkdir -p /data/artifacts /data/claude /data/mpl /data/agent-cwd \
 && chown -R kirana:kirana /data /app

ENV KIRANA_DB_PATH=/data/kirana.db \
    KIRANA_ARTIFACTS_DIR=/data/artifacts \
    KIRANA_AGENT_CWD=/data/agent-cwd \
    KIRANA_SKILLS_DIR=/app/.claude/skills \
    CLAUDE_CONFIG_DIR=/data/claude \
    MPLCONFIGDIR=/data/mpl \
    HOME=/home/kirana

USER kirana
VOLUME ["/data"]

# Fails if the database cannot be opened or migrated — which is the failure this
# container can actually have, since there is no port to probe.
HEALTHCHECK --interval=60s --timeout=20s --start-period=30s --retries=3 \
    CMD ["python", "-m", "kirana", "--check"]

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "kirana"]
