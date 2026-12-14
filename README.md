# artex-jadx-mcp

Static-analysis **Model Context Protocol** (MCP) server for **desktop Java thick clients**
(`.jar` / `.war`). It decompiles a target archive, indexes its structure, and gives any MCP
client a set of bounded, structured navigation tools over the result — so a local LLM can walk
a thick client by calling functions instead of trying to hold the source tree in context.

Built first for [ARTEX](https://github.com/BaaRai/ARTEX) — the ARTEX planner is the primary
consumer and the companion [`skill/`](skill/) is written as an ARTEX skill — but the server
speaks standard MCP (stdio and Streamable HTTP) and works with any compliant client: Claude
Desktop, your own agent built on the mcp SDK, or any other MCP orchestrator.

> **Scope.** Desktop Java only. Not Android (no APK/dex/resources). Not Spring Boot or any
> other server-side web framework. **Phase 1 is static-only** — no execution of the target
> archive, no network traffic, no bytecode patching.

> **Deployment.** Designed to run **remotely**, on a server you control; clients connect over
> authenticated HTTP. Stdio mode is also available for local development. One-shot systemd
> installer at [`deploy/install.sh`](deploy/install.sh); full guide at [`deploy/README.md`](deploy/README.md).

The full design spec lives in the ARTEX repository at [`docs/jadx-mcp-spec.md`](https://github.com/BaaRai/ARTEX/blob/main/docs/jadx-mcp-spec.md). Read it before changing tool shapes.

## What the server gives the model

Eighteen tools grouped as:

| Group        | Tools                                                                                       |
|--------------|--------------------------------------------------------------------------------------------|
| Lifecycle    | `decompile`, `fingerprint`, `manifest`                                                      |
| Discovery    | `summarize_app`, `list_packages`, `list_classes`, `list_entry_points`                       |
| Inspection   | `describe_class`, `describe_method`, `method_body`                                          |
| Data flow    | `callers_of`, `callees_of`, `readers_of`, `writers_of`, `trace_calls`                       |
| Search       | `method_search`, `string_search`                                                            |
| Bundles      | `find_sinks`, `find_sources`                                                                |

Every tool returns structured JSON bounded to a response budget the planner's context window
can hold (default ≤10k tokens). Every response includes `next_hints` — a short list of
reasonable follow-up tool names — so a local model has explicit affordances to pick from.

## How it works

```
target.jar
   │
   ▼
┌──────────────┐   ┌─────────────────────┐   ┌──────────────────┐
│ jadx CLI     │─▶ │ tree-sitter-java    │─▶ │ SQLite index     │
│ (decompile)  │   │ (AST walk)          │   │ (per-jar DB)     │
└──────────────┘   └─────────────────────┘   └──────────────────┘
                                                    │
                                                    ▼
                                          ┌──────────────────┐
                                          │ MCP tools query  │
                                          │ the index, not   │
                                          │ the source tree  │
                                          └──────────────────┘
```

Decompile + index runs once per archive (keyed by SHA-256) and is cached across sessions.
The index DB is addressable as evidence: ARTEX can zip it with findings for audit.

## Install

### Host requirements

- Python ≥ 3.11
- [`jadx`](https://github.com/skylot/jadx) ≥ 1.5 on `PATH` (`apt install jadx` on Debian/Ubuntu,
  or unzip a release and expose `bin/jadx`). Override with `ARTEX_JADX_BIN=/path/to/jadx`.
- A Java runtime to launch jadx itself (JRE 11+). No runtime for the *target* archive is used.

Everything else is Python-packaged.

### From source

```bash
git clone https://github.com/<you>/artex-jadx-mcp.git
cd artex-jadx-mcp
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[http]"       # [http] pulls uvicorn + starlette for remote mode
artex-jadx-mcp --self-check     # verify jadx + tree-sitter + schema
```

## Deployment modes

### Remote (preferred — host-neutral)

Run the MCP on a server you fully control; MCP clients connect over
authenticated HTTP. Nothing about this model is ARTEX-specific — the same
endpoint works for Claude Desktop, custom agents, or any other MCP client.

**Fastest path — one-shot systemd installer** (on a clean Linux host, as root):

```bash
git clone https://github.com/0xCaffra/Thick-MCP.git /tmp/thick-mcp
cd /tmp/thick-mcp
sudo bash deploy/install.sh
# prints the bearer token + client registration snippet at the end
```

This installs jadx + JRE, creates a service user, puts the Python package in a
venv, generates a bearer token under `/etc/artex-jadx-mcp.env`, and enables the
systemd unit listening on `0.0.0.0:9876` by default.

**Pick a different host/port** — either at install time or later, no reinstall needed:

```bash
# Install-time override:
sudo PORT=12345 bash deploy/install.sh
sudo HOST=127.0.0.1 PORT=12345 bash deploy/install.sh   # bind to loopback only

# After install, change without reinstalling:
sudoedit /etc/artex-jadx-mcp.env         # set ARTEX_JADX_HTTP_PORT=12345
sudo systemctl restart artex-jadx-mcp
```

Both `ARTEX_JADX_HTTP_HOST` and `ARTEX_JADX_HTTP_PORT` live in
`/etc/artex-jadx-mcp.env` alongside the bearer token; systemd reads them on
every restart.

**Manual path, or non-systemd hosts:**

```bash
# On your MCP host:
artex-jadx-mcp --generate-token    # generate and save a bearer token
export ARTEX_JADX_HTTP_TOKEN="<paste>"
artex-jadx-mcp --http --host 0.0.0.0 --port 9876
# or drive via env:
export ARTEX_JADX_HTTP_HOST=0.0.0.0 ARTEX_JADX_HTTP_PORT=9876
artex-jadx-mcp --http
```

Docker image is at [`Dockerfile`](Dockerfile); alternative recipes (reverse
proxy, firewall rules, host-native systemd without the installer) live in
[`deploy/README.md`](deploy/README.md).

**Register in ARTEX** (`mcp_servers` row):

| column       | value                                                                  |
|--------------|-----------------------------------------------------------------------|
| `name`       | `jadx`                                                                 |
| `transport`  | `http` (Streamable HTTP; use `sse` if you launched with `--sse`)       |
| `url`        | `https://jadx-mcp.yourdomain.tld/mcp`                                  |
| `env`        | `{"Authorization": "Bearer <your token>"}`                             |
| `enabled`    | `true`                                                                 |
| `insecure`   | `false`                                                                |
| `timeout_seconds` | `180` (first decompile of a large jar can take minutes)           |

### Local stdio (dev or same-host client)

For ARTEX, the `mcp_servers` row:

| column       | value                                                                  |
|--------------|-----------------------------------------------------------------------|
| `name`       | `jadx`                                                                 |
| `transport`  | `stdio`                                                                |
| `command`    | `/abs/path/to/artex-jadx-mcp/.venv/bin/artex-jadx-mcp`                  |
| `args`       | `[]`                                                                   |
| `env`        | `{"ARTEX_JADX_WORKSPACE":"/app/data/tasks"}`                           |

For Claude Desktop, add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "jadx": {
      "command": "/abs/path/to/artex-jadx-mcp/.venv/bin/artex-jadx-mcp",
      "env": {"ARTEX_JADX_WORKSPACE": "/your/workspace"}
    }
  }
}
```

ARTEX exposes the tools to the planner with its own `mcp__<server>__<tool>`
convention (`mcp__jadx__decompile`, etc.). Other clients see the tools under
their bare names (`decompile`, `summarize_app`, …). On the ARTEX side, the
approval surface defaults to **always-allow** for every tool in phase 1 (all
tools are read-only on local files; no network, no code execution).

### Sharing jars with a remote MCP

The MCP reads **local** filesystem paths. In remote mode the server cannot see
a file that lives only on the client's host. Two patterns:

1. **Shared mount.** NFS/SMB/synced bucket between client and MCP host; pass
   the server's local path.
2. **Per-task upload.** `scp`/`rsync` the jar to
   `$ARTEX_JADX_WORKSPACE/inputs/<task-id>/<name>.jar` on the MCP host, then
   call `decompile` with that path.

See [`deploy/README.md`](deploy/README.md) for details.

## Companion skill (ARTEX-flavoured)

The `skill/` directory ships a `thick-client-static` skill written as a navigation protocol —
an eight-state machine that walks the planner from intake through handoff, with per-state tool
recipes and hunting playbooks. Copy it into your ARTEX install's `skills/` directory:

```bash
cp -r skill/thick-client-static /abs/path/to/ARTEX/skills/
```

The skill format is ARTEX-specific, but the protocol itself (states, decision points, tool
sequences) transfers to any MCP client — you can lift it into a system prompt or an agent
instruction with minor rewording.

## Safety boundaries

- **Local paths only.** Tools accept paths on the host filesystem. URLs, archive URLs, and any
  non-`.jar/.war` extension are rejected.
- **Workspace confinement.** All generated artifacts (decompiled trees, index DBs) live under
  `ARTEX_JADX_WORKSPACE`. Path traversal outside the workspace is refused.
- **No execution.** The server never runs `java`, `javac`, or the target archive. No subshell
  touches the target.
- **No outbound network from the tools.** Tool code performs no network I/O. HTTP mode listens,
  it does not initiate.
- **Bearer-token auth in HTTP mode.** The server refuses to start without
  `ARTEX_JADX_HTTP_TOKEN` or `--token`. Requests without a matching
  `Authorization: Bearer …` header are rejected 401. The only unauthenticated endpoint is
  `/health`, which returns `{"ok":true}` and nothing else.

## Repository layout

```
artex-jadx-mcp/
├── artex_jadx_mcp/
│   ├── __main__.py        # CLI (stdio / --http / --self-check / --generate-token)
│   ├── server.py          # FastMCP tool registration + HTTP bearer middleware
│   ├── decompile.py       # jadx subprocess wrapper
│   ├── indexer.py         # tree-sitter walk → SQLite
│   ├── schema.py          # SQL DDL for the per-jar index
│   ├── store.py           # path safety + DB open
│   ├── taxonomy.py        # entry-point classifier
│   ├── fingerprint.py     # framework detection + obfuscation score
│   └── tools.py           # tool implementations
├── skill/
│   └── thick-client-static/SKILL.md
├── deploy/
│   ├── install.sh              # one-shot installer (jadx + venv + systemd + token)
│   ├── artex-jadx-mcp.service  # systemd unit
│   └── README.md               # manual deployment guide (Docker, systemd, nginx)
├── tests/
│   ├── sample/            # tiny Java fixtures
│   └── test_indexer.py
├── Dockerfile             # builds a self-contained image (python + jadx + JRE)
├── .dockerignore
├── .gitignore
├── pyproject.toml
├── LICENSE                # AGPL-3.0-or-later
└── README.md              # this file
```

## Status

Alpha. Milestones M1–M4 from the ARTEX spec are implemented at a working-draft level.
M5 (navigation-protocol skill) ships in `skill/`. Phase 2 (Semgrep), phase 3 (exploration-graph
nodes in ARTEX core), and phase 4 (runtime bridge) are separate specs.

## License

AGPL-3.0-or-later. See [LICENSE](LICENSE).
