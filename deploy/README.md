# Deploying artex-jadx-mcp on your own server

Three supported ways to host the MCP so ARTEX (or any MCP client) connects
over HTTP instead of spawning it over stdio.

## Option 0: one-shot installer (fastest)

On a clean Debian/Ubuntu/Fedora-ish Linux host, as root:

```bash
git clone https://github.com/0xCaffra/Thick-MCP.git
cd Thick-MCP
sudo bash deploy/install.sh
# Prints the bearer token + client registration snippet at the end.
```

Installs jadx + JRE, creates the `artex-mcp` service user, stages sources into
`/opt/artex-jadx-mcp/src`, installs the Python package into a venv, drops a
bearer token into `/etc/artex-jadx-mcp.env` (0600 root), installs the systemd
unit, and starts the service on `0.0.0.0:9876`.

**Change host/port — install time or later:**

```bash
# At install time:
sudo PORT=12345 bash deploy/install.sh
sudo HOST=127.0.0.1 PORT=12345 bash deploy/install.sh   # loopback only

# Later, without reinstalling:
sudoedit /etc/artex-jadx-mcp.env    # set ARTEX_JADX_HTTP_PORT=12345
sudo systemctl restart artex-jadx-mcp
```

Health probe: `curl http://127.0.0.1:$PORT/health` returns `{"ok":true}` (no
auth needed for `/health`).

The rest of this doc covers Docker and the hand-rolled systemd path in case
you can't or don't want to use the installer.

## Option A: Docker

```bash
# On the server that will run the MCP:
git clone https://github.com/<you>/artex-jadx-mcp.git
cd artex-jadx-mcp

# Generate a bearer token once; keep it secret.
docker build -t artex-jadx-mcp:local .
TOKEN=$(docker run --rm artex-jadx-mcp:local --generate-token 2>/dev/null)
echo "$TOKEN" > /etc/artex-jadx-mcp.token    # chmod 0600

# Where the shipped jars live (mount read-only), and persistent index storage.
mkdir -p /srv/jadx-mcp/data
docker run -d --restart=unless-stopped \
  --name artex-jadx-mcp \
  -p 9876:9876 \
  -e ARTEX_JADX_HTTP_TOKEN="$TOKEN" \
  -v /srv/jadx-mcp/data:/workspace \
  -v /srv/jadx-mcp/inputs:/workspace/inputs:ro \
  artex-jadx-mcp:local
```

Health probe: `curl http://<server>:9876/health` returns `{"ok":true}` without auth.

## Option B: systemd (host-native, bound on 0.0.0.0)

End state: MCP runs under its own system user on the host, listens on **all
interfaces** at `0.0.0.0:9876`, and is reached by ARTEX directly over HTTPS
(via a TLS-terminating reverse proxy on the same host) or over a trusted
network (VPN, tailscale, internal VLAN) if you choose to skip TLS.

### 1. Service user + directories

```bash
sudo useradd -r -s /usr/sbin/nologin artex-mcp
sudo mkdir -p /opt/artex-jadx-mcp /var/lib/artex-jadx-mcp
sudo chown artex-mcp:artex-mcp /opt/artex-jadx-mcp /var/lib/artex-jadx-mcp
```

### 2. jadx + JRE on the host

Matching JADX_VERSION in `Dockerfile`:

```bash
JADX_VERSION=1.5.0
sudo apt-get update
sudo apt-get install -y default-jre-headless unzip
sudo curl -fsSLo /tmp/jadx.zip \
  "https://github.com/skylot/jadx/releases/download/v${JADX_VERSION}/jadx-${JADX_VERSION}.zip"
sudo unzip -q /tmp/jadx.zip -d /opt/jadx
sudo ln -sf /opt/jadx/bin/jadx /usr/local/bin/jadx
jadx --version          # smoke check
```

### 3. Install the MCP into its venv

```bash
sudo -u artex-mcp python3 -m venv /opt/artex-jadx-mcp/.venv
sudo -u artex-mcp /opt/artex-jadx-mcp/.venv/bin/pip install \
     -e /path/to/artex-jadx-mcp[http]
```

### 4. Bearer token (outside the unit file)

```bash
TOKEN=$(/opt/artex-jadx-mcp/.venv/bin/artex-jadx-mcp --generate-token 2>/dev/null)
echo "ARTEX_JADX_HTTP_TOKEN=$TOKEN" | sudo tee /etc/artex-jadx-mcp.env > /dev/null
sudo chmod 0600 /etc/artex-jadx-mcp.env
sudo chown root:root /etc/artex-jadx-mcp.env
```

Keep this token out of git, out of chat, and out of ARTEX logs; it is the
single credential anything on the network needs to use the MCP.

### 5. Drop in the unit, start the service

```bash
sudo cp deploy/artex-jadx-mcp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now artex-jadx-mcp
sudo systemctl status artex-jadx-mcp
# 9876 should now be listening on every interface:
ss -tlnp | grep 9876
```

### 6. Firewall — this is the one thing you cannot skip on 0.0.0.0

`0.0.0.0` means "any interface", so the public one too. A firewall rule is what
actually keeps the endpoint off the internet. Pick the one that matches your
distro:

```bash
# ufw (Debian/Ubuntu)
sudo ufw default deny incoming
sudo ufw allow from <ARTEX_IP>/32 to any port 9876 proto tcp
sudo ufw allow OpenSSH
sudo ufw enable

# nftables (anywhere modern)
sudo nft add rule inet filter input tcp dport 9876 ip saddr != <ARTEX_IP> drop

# firewalld (RHEL/Fedora)
sudo firewall-cmd --permanent --new-zone=artex-mcp
sudo firewall-cmd --permanent --zone=artex-mcp --add-source=<ARTEX_IP>/32
sudo firewall-cmd --permanent --zone=artex-mcp --add-port=9876/tcp
sudo firewall-cmd --reload
```

Verify from somewhere **other** than the ARTEX host:

```bash
curl -v http://<MCP_HOST>:9876/health     # should hang / be refused
```

If that call succeeds from a random box, your firewall rule is not in effect.
Fix it before putting a real jar on the server.

### 7. TLS (strongly recommended, even with firewall)

On `0.0.0.0` the token still travels as plaintext in `Authorization: Bearer …`
until TLS wraps it. Two sane options:

**Caddy — single-line TLS with automatic Let's Encrypt:**

```bash
sudo apt-get install -y caddy
```

`/etc/caddy/Caddyfile`:

```caddyfile
jadx-mcp.yourdomain.tld {
    reverse_proxy 127.0.0.1:9876
}
```

Then flip the systemd unit back to `127.0.0.1` in `ExecStart` and reload — Caddy
owns 443/80 and the backend stays off any external interface. This is cleaner
than exposing 9876 on 0.0.0.0 AND running TLS; pick one shape.

**No TLS (only if the network is already trusted — VPN, tailscale, private
VLAN):** keep `--host 0.0.0.0`, leave the firewall allow-rule in place, and use
`http://` (not `https://`) in the ARTEX `mcp_servers.url`. For that to be safe,
the path between ARTEX and MCP must already be encrypted below HTTP — meaning
a VPN tunnel, wireguard overlay, or physically trusted interface. Public
internet does not qualify.

### Why the unit defaults to 0.0.0.0

The unit file ships with `--host 0.0.0.0` so systemd-first deployments work out
of the box on a dedicated MCP host — that is the realistic shape when you
can't change ARTEX. If you add Caddy/nginx, edit `ExecStart` to
`--host 127.0.0.1` and reload; everything else stays the same.

## Reverse proxy (nginx example)

```nginx
server {
    listen 443 ssl http2;
    server_name jadx-mcp.yourdomain.tld;

    ssl_certificate     /etc/letsencrypt/live/jadx-mcp.yourdomain.tld/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/jadx-mcp.yourdomain.tld/privkey.pem;

    # Streamable HTTP keeps a long-lived request; make sure buffers and
    # read-timeouts don't cut it short.
    proxy_read_timeout 1h;
    proxy_send_timeout 1h;
    proxy_buffering off;
    proxy_http_version 1.1;

    location /mcp {
        proxy_pass http://127.0.0.1:9876/mcp;
        proxy_set_header Authorization $http_authorization;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header Host $host;
    }
    location /health {
        proxy_pass http://127.0.0.1:9876/health;
    }
}
```

## Registering in ARTEX

On the ARTEX side, add a row to `mcp_servers` (UI → MCP page or SQL). Example:

| column       | value                                                                  |
|--------------|-----------------------------------------------------------------------|
| `name`       | `jadx`                                                                 |
| `transport`  | `http` (modern Streamable HTTP; use `sse` only if `--sse` is set)      |
| `command`    | *(empty)*                                                              |
| `args`       | `[]`                                                                   |
| `url`        | `https://jadx-mcp.yourdomain.tld/mcp`                                  |
| `env`        | `{"Authorization": "Bearer <your token>"}`                             |
| `enabled`    | `true`                                                                 |
| `insecure`   | `false` (only set `true` for a plain `http://` URL you trust locally)  |
| `timeout_seconds` | `180` (a first-time decompile of a large jar needs time)          |

ARTEX exposes the tools to the planner as `mcp__jadx__decompile`, etc.

## Uploading jars to the remote MCP

The MCP is static-only and reads local paths. In remote mode the ARTEX side
cannot hand the server a path to a file it does not have. Two options:

1. **Shared mount.** Put the jars under a directory both sides can see
   (NFS, SMB, synced bucket, rsync drop target). ARTEX passes the server's
   local path; the server reads it directly.
2. **Per-task upload.** In your ARTEX task flow, `scp`/`rsync` the archive to
   `${ARTEX_JADX_WORKSPACE}/inputs/<task-id>/<name>.jar` on the MCP host, then
   call `mcp__jadx__decompile` with that path. For Docker, that is the
   read-only `/workspace/inputs` mount.

A future helper tool `upload_jar(bytes, name) → path` would let ARTEX push
archives directly over the MCP channel; it is not implemented in phase 1 (the
transport is streaming JSON-RPC; pushing many MB of binary through it bloats
the planner's context budget indirectly). Shared storage is the right answer.

## Operational notes

- **Disk.** `ARTEX_JADX_WORKSPACE` grows with every unique jar — one decompiled
  tree and one SQLite index per `jar_sha256`. Watch it. Rotate per engagement.
- **Memory.** Indexing a 50 MB jar peaks around 1 GB RSS during tree-sitter
  parse. Budget 2 GB for the container to stay comfortable.
- **Concurrency.** The server handles one decompile at a time per jar sha
  (idempotent). Parallel decompiles of *different* jars work but share CPU
  with jadx — four concurrent decompiles is a reasonable ceiling on an
  8-core box.
- **Rotation.** Treat the bearer token as any other long-lived credential.
  Rotate when a teammate leaves or on suspicion; `--generate-token` prints a
  fresh one and `systemctl restart` picks it up from the env file.
