#!/usr/bin/env bash
# artex-jadx-mcp — one-shot systemd installer for Linux hosts.
#
# Run as root (or with sudo) on the server that will host the MCP.
# Assumes a clean Debian/Ubuntu/RHEL-ish box; adjust the package manager calls
# if you're on something else.
#
# What this does:
#   1. Installs jadx + JRE + python venv
#   2. Creates the artex-mcp system user and directories
#   3. Installs the Python package into a venv under /opt/artex-jadx-mcp
#   4. Generates a bearer token, saves it to /etc/artex-jadx-mcp.env (0600)
#   5. Installs and enables the systemd unit
#   6. Prints the token + ARTEX registration row
#
# What this does NOT do:
#   - Install a reverse proxy or TLS. Sort that separately if you need it
#     (the service listens on $HOST:$PORT, default 0.0.0.0:9876).
#   - Open any firewall ports. If you have one, allow $PORT/tcp from ARTEX_IP.
#
# Change host/port at install time:
#   sudo PORT=12345 bash deploy/install.sh
#   sudo HOST=127.0.0.1 PORT=12345 bash deploy/install.sh
#
# Change port later without reinstalling: edit /etc/artex-jadx-mcp.env and
# run `sudo systemctl restart artex-jadx-mcp`.

set -euo pipefail

JADX_VERSION="${JADX_VERSION:-1.5.0}"
INSTALL_DIR="${INSTALL_DIR:-/opt/artex-jadx-mcp}"
DATA_DIR="${DATA_DIR:-/var/lib/artex-jadx-mcp}"
SERVICE_USER="${SERVICE_USER:-artex-mcp}"
ENV_FILE="${ENV_FILE:-/etc/artex-jadx-mcp.env}"
UNIT_FILE="/etc/systemd/system/artex-jadx-mcp.service"
# Listening host/port. Override at install time:
#   sudo PORT=12345 bash deploy/install.sh
#   sudo HOST=127.0.0.1 PORT=12345 bash deploy/install.sh
# After install, edit /etc/artex-jadx-mcp.env and `systemctl restart artex-jadx-mcp`
# to change them without reinstalling.
PORT="${PORT:-9876}"
HOST="${HOST:-0.0.0.0}"

# Where this script lives — we copy the sibling package from here.
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"

if [[ $EUID -ne 0 ]]; then
  echo "ERROR: run as root (sudo bash $0)" >&2
  exit 1
fi

say() { printf "\n\033[1;34m==>\033[0m %s\n" "$*"; }

# -- 1. packages -------------------------------------------------------------

say "Installing system packages"
if command -v apt-get >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y --no-install-recommends \
    python3 python3-venv python3-pip \
    default-jre-headless curl unzip ca-certificates
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y python3 python3-pip java-17-openjdk-headless curl unzip ca-certificates
elif command -v yum >/dev/null 2>&1; then
  yum install -y python3 python3-pip java-17-openjdk-headless curl unzip ca-certificates
else
  echo "ERROR: no supported package manager found. Install python3, pip, JRE, curl, unzip manually." >&2
  exit 1
fi

# -- 2. jadx ------------------------------------------------------------------

if ! command -v jadx >/dev/null 2>&1; then
  say "Installing jadx ${JADX_VERSION}"
  curl -fsSLo /tmp/jadx.zip \
    "https://github.com/skylot/jadx/releases/download/v${JADX_VERSION}/jadx-${JADX_VERSION}.zip"
  mkdir -p /opt/jadx
  unzip -oq /tmp/jadx.zip -d /opt/jadx
  ln -sf /opt/jadx/bin/jadx /usr/local/bin/jadx
  rm /tmp/jadx.zip
  jadx --version
else
  say "jadx already installed: $(jadx --version 2>&1 | head -n1)"
fi

# -- 3. user + directories ---------------------------------------------------

say "Creating service user and directories"
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd -r -s /usr/sbin/nologin "$SERVICE_USER"
fi
mkdir -p "$INSTALL_DIR" "$DATA_DIR" "$DATA_DIR/inputs"
chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR" "$DATA_DIR"

# -- 4. venv + package install -----------------------------------------------
#
# We copy sources into $INSTALL_DIR/src (owned by $SERVICE_USER) and install
# from there. This dodges two common footguns:
#   - $REPO_DIR may live under /home/<user> which $SERVICE_USER can't traverse
#     (mode 700), so pip can't read pyproject.toml.
#   - Editable install writes .egg-info into the source tree; $SERVICE_USER
#     typically has no write access to $REPO_DIR.

say "Staging sources into $INSTALL_DIR/src"
mkdir -p "$INSTALL_DIR/src"
# rsync if available for nicer diffs, else cp.
if command -v rsync >/dev/null 2>&1; then
  rsync -a --delete --exclude='.git' --exclude='.venv' --exclude='__pycache__' \
    --exclude='.pytest_cache' --exclude='src' \
    "$REPO_DIR"/ "$INSTALL_DIR/src"/
else
  rm -rf "$INSTALL_DIR/src"/*
  cp -r "$REPO_DIR"/. "$INSTALL_DIR/src"/
  rm -rf "$INSTALL_DIR/src/.git" "$INSTALL_DIR/src/.venv" "$INSTALL_DIR/src/__pycache__" \
         "$INSTALL_DIR/src/.pytest_cache"
fi
chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR/src"

say "Installing MCP Python package into $INSTALL_DIR/.venv"
if [[ ! -d "$INSTALL_DIR/.venv" ]]; then
  sudo -u "$SERVICE_USER" python3 -m venv "$INSTALL_DIR/.venv"
fi
sudo -u "$SERVICE_USER" "$INSTALL_DIR/.venv/bin/pip" install --quiet --no-cache-dir --upgrade pip
sudo -u "$SERVICE_USER" "$INSTALL_DIR/.venv/bin/pip" install --quiet --no-cache-dir "$INSTALL_DIR/src[http]"

# Smoke-check jadx + tree-sitter + schema.
say "Self-check"
sudo -u "$SERVICE_USER" "$INSTALL_DIR/.venv/bin/artex-jadx-mcp" --self-check

# -- 5. token ----------------------------------------------------------------

if [[ ! -f "$ENV_FILE" ]]; then
  say "Generating bearer token into $ENV_FILE (host=$HOST port=$PORT)"
  TOKEN=$(sudo -u "$SERVICE_USER" "$INSTALL_DIR/.venv/bin/artex-jadx-mcp" --generate-token 2>/dev/null)
  umask 077
  {
    printf 'ARTEX_JADX_HTTP_TOKEN=%s\n' "$TOKEN"
    printf 'ARTEX_JADX_HTTP_HOST=%s\n' "$HOST"
    printf 'ARTEX_JADX_HTTP_PORT=%s\n' "$PORT"
  } > "$ENV_FILE"
  chown root:root "$ENV_FILE"
  chmod 0600 "$ENV_FILE"
else
  say "Token file $ENV_FILE already exists — updating host/port only (token kept)"
  TOKEN=$(. "$ENV_FILE"; printf '%s' "${ARTEX_JADX_HTTP_TOKEN:-}")
  # Rewrite HOST/PORT in place; leave everything else as-is.
  sed -i '/^ARTEX_JADX_HTTP_HOST=/d; /^ARTEX_JADX_HTTP_PORT=/d' "$ENV_FILE"
  printf 'ARTEX_JADX_HTTP_HOST=%s\n' "$HOST" >> "$ENV_FILE"
  printf 'ARTEX_JADX_HTTP_PORT=%s\n' "$PORT" >> "$ENV_FILE"
fi

# -- 6. systemd unit ---------------------------------------------------------

say "Installing systemd unit"
cp "$REPO_DIR/deploy/artex-jadx-mcp.service" "$UNIT_FILE"
systemctl daemon-reload
systemctl enable --now artex-jadx-mcp
sleep 1
systemctl --no-pager --full status artex-jadx-mcp | head -n 12

# -- 7. final info -----------------------------------------------------------

cat <<EOF

=============================================================================
artex-jadx-mcp is up.

  Endpoint:      http://$(hostname -I 2>/dev/null | awk '{print $1}'):$PORT/mcp
  Health:        http://$(hostname -I 2>/dev/null | awk '{print $1}'):$PORT/health
  Workspace:     $DATA_DIR
  Place jars:    $DATA_DIR/inputs/<task-id>/<name>.jar
  Service unit:  $UNIT_FILE
  Token file:    $ENV_FILE  (chmod 0600 root:root)

Register in ARTEX (mcp_servers row):
  name        : jadx
  transport   : http
  url         : http://<this-host>:$PORT/mcp
  env         : {"Authorization": "Bearer $TOKEN"}
  enabled     : true
  timeout_seconds : 180

Change port later: edit ARTEX_JADX_HTTP_PORT in $ENV_FILE and restart.

Useful commands:
  systemctl status  artex-jadx-mcp
  systemctl restart artex-jadx-mcp
  journalctl -u     artex-jadx-mcp -f
  curl -s http://127.0.0.1:$PORT/health
=============================================================================
EOF
