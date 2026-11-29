# ReconAgent engine: the deterministic command line (reconagent demo, run and score).
# No AI runs in this image. The investigation and review steps need Claude Code and the plugin.
#
#   docker build -t reconagent .
#   docker run --rm -v "${PWD}:/data" reconagent run source.csv target.csv

# Base images are pinned by digest, so a moved tag cannot change what gets built.
# Build stage: uv installs the locked dependencies and the project into /app/.venv.
FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /uvx /bin/

# Use the image's own Python 3.13 instead of downloading one, compile bytecode so the
# command starts faster, and keep uv's download cache out of the image.
ENV UV_PYTHON_DOWNLOADS=0 \
    UV_COMPILE_BYTECODE=1 \
    UV_NO_CACHE=1

WORKDIR /app

# Dependencies first, in their own layer, so a source change does not reinstall them.
# --frozen installs exactly what uv.lock lists and never re-locks.
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project

# Then the project itself, which creates the reconagent command. README.md is needed to
# build it because pyproject.toml names it as the readme. --no-editable installs a real copy
# into the environment, so the runtime stage does not need the source folder.
COPY README.md LICENSE ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

# Runtime stage: the same Python image with only the environment copied in. No uv, no source.
FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

LABEL org.opencontainers.image.title="reconagent" \
      org.opencontainers.image.description="Find out why two versions of a dataset don't match, with SQL proof for every answer." \
      org.opencontainers.image.source="https://github.com/rkraghavkh18/reconagent" \
      org.opencontainers.image.licenses="MIT"

# A non-root user. 1000 is the usual id of the first user on a Linux machine, so files it
# writes to a mounted folder normally end up owned by you. Mount your files at /data: input
# paths are read relative to it, and job folders are written to /data/.reconagent, so the
# user must be able to write there when nothing is mounted.
RUN groupadd --gid 1000 recon \
 && useradd --uid 1000 --gid recon --create-home recon \
 && mkdir /data \
 && chown recon:recon /data

# The environment stays owned by root, so the running user cannot change installed code.
COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"

USER 1000:1000
WORKDIR /data

ENTRYPOINT ["reconagent"]
CMD ["--help"]
