# syntax=docker/dockerfile:1
#
# DeerFlow desktop bridge: a pure-MIT remote desktop for `computer_use.backend:
# remote_cua`. It runs Firefox ESR on a virtual X display and serves the call
# surface DeerFlow's CuaRemoteBackend speaks (GET /health, POST/DELETE /mcp) on
# top of MIT `cua-driver`. No FSL-1.1-MIT or AGPL component is installed.
#
# DeerFlow publishes no image of this; build it yourself:
#   docker build -t deer-flow/desktop-bridge docker/desktop-bridge
#
# The build context is this directory.

FROM debian:bookworm-slim

ARG APT_MIRROR
ARG PIP_INDEX_URL=https://pypi.org/simple

RUN if [ -n "${APT_MIRROR}" ]; then \
      sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      at-spi2-core \
      ca-certificates \
      dbus-x11 \
      firefox-esr \
      fonts-dejavu-core \
      openbox \
      python3 \
      python3-venv \
      x11-utils \
      xdotool \
      xvfb \
    && rm -rf /var/lib/apt/lists/* \
    # dbus-launch needs a machine id, and the root filesystem is read-only at run time.
    && dbus-uuidgen --ensure=/etc/machine-id

# Every package, cua-driver included, is installed against a pinned SHA-256.
COPY requirements.txt /opt/desktop-bridge/requirements.txt
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --require-hashes --index-url "${PIP_INDEX_URL}" \
       -r /opt/desktop-bridge/requirements.txt

COPY bridge.py /opt/desktop-bridge/bridge.py
COPY firefox-policies.json /usr/lib/firefox-esr/distribution/policies.json
COPY firefox-prefs.js /etc/firefox-esr/deerflow-desktop.js
COPY --chmod=755 entrypoint.sh /usr/local/bin/desktop-bridge-entrypoint
COPY --chmod=755 desktop-reset /usr/local/bin/desktop-reset

RUN useradd --uid 1000 --user-group --no-create-home --home-dir /tmp/desktop/services --shell /usr/sbin/nologin desktop

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DESKTOP_BRIDGE_PORT=3211

USER 1000:1000
WORKDIR /tmp
EXPOSE 3211
ENTRYPOINT ["/usr/local/bin/desktop-bridge-entrypoint"]
