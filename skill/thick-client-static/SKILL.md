---
name: thick-client-static
description: "Invoke this skill when the operator hands in a Java desktop thick-client archive (.jar/.war) and wants static-only intelligence out of it under an authorized engagement. Decompiles, indexes, and walks the application through bounded MCP tool calls (mcp__jadx__*) to find hardcoded secrets, weak crypto, unsafe deserialization, trust-all TLS, local-only authorization checks, and the backend hosts the client calls — then promotes those hosts into ARTEX scope so web-app-pentest and api-security can take the dynamic phase. Does not execute the archive, does not touch the backend; execution/traffic/patching is phase 4 and stays manual until a sandboxed runtime is available."
---

# Thick-client static analysis (navigation protocol for the planner)

Under an **authorized** engagement, extract everything the shipped desktop Java archive is willing
to tell you — hardcoded secrets, backend hosts, URL literals, framework usage, unsafe sinks,
client-side authorization checks — and use it to seed the rest of the ARTEX pipeline. This skill
is **static-only** and runs entirely through the `jadx` MCP server (`mcp__jadx__*`). It never
executes the archive and never contacts the target backend.

The dynamic side of a thick-client engagement (traffic interception against a running instance,
bytecode patching, Frida hooks, heap dumps) is deliberately out of scope here — those need an
execution sandbox that this skill's MCP does not provide. See **Handoff** at the bottom.

This skill is the recon layer. The neighbours own the next phases:

| You need | Skill |
|---|---|
| Attack the backends recovered from the archive | **web-app-pentest** |
| Attack the REST/GraphQL surface those backends expose | **api-security** |
| White-box source review (with real sources, not decompiled) | **codeaudit** |
| Record facts, bind evidence, report findings | **finding-evidence** |

## Boundaries (read before touching the archive)

- **Authorization and provenance.** The archive must be the operator's or delivered under the
  engagement. A jar fished from a third-party CDN "to look at" is intel, not scope. Never
  decompile paid/licensed software the operator does not own the right to analyze.
- **Static-only invariant.** None of this skill's tools execute the target. Do not invoke `java`,
  `javac`, `adb`, or any wrapper that would run the decompiled code. The archive is a document
  here, not a program.
- **Backends are the real scope.** Hosts recovered from the archive are **candidates** until the
  operator confirms each one is in-scope for the engagement. Never auto-attack them; record and
  ask.
- **Secrets hygiene.** Hardcoded credentials you recover are the operator's secrets even when the
  archive ships publicly. Treat them as sensitive: never echo them in full into chat summaries or
  external calls. Bind them as `finding-evidence` quotes and refer by anchor afterward.
- **Impact budget.** Zero — static phase sends no bytes to the target. The noise governor does
  not apply.

## Preconditions

- `mcp__jadx__*` tools visible (server registered and enabled in ARTEX).
- A local filesystem path to a `.jar` or `.war` archive, confirmed by the operator.
- An ARTEX task with the engagement's authorization context attached.

---

## State machine

The planner walks between the states below. Each state lists its entry tools, a decision point,
and the state to move to next. **Do not skip states.** A finding is filed only from `confirm`,
never from `scan`.

```
┌──────────┐  decompile      ┌──────────────┐  summarize_app   ┌──────────┐
│  intake  │────────────────▶│ fingerprint  │─────────────────▶│  briefing│
└──────────┘                 └──────────────┘                  └────┬─────┘
                                                                   │ pick category
                                                                   ▼
                                                           ┌───────────────┐
                                                           │ surface_scan  │
                                                           └──────┬────────┘
                                                                  │ per method of interest
                                                                  ▼
                                                           ┌───────────────┐
                                                           │  depth_dive   │
                                                           └──────┬────────┘
                                                                  │ hypothesis formed
                                                                  ▼
                                                           ┌───────────────┐
                                                           │  flow_trace   │
                                                           └──────┬────────┘
                                                                  │
                            ┌─────────────────────────────────────┤
                            ▼                                     ▼
                     ┌──────────────┐                     ┌──────────────┐
                     │   confirm    │                     │   dismiss    │
                     │ (file finding)                     │ (drop lead)  │
                     └──────┬───────┘                     └──────────────┘
                            │
                            ▼
                     ┌──────────────┐
                     │   handoff    │
                     └──────────────┘
```

### State: `intake`

**Entry tool:** `mcp__jadx__manifest(jar_path)` — cheap, no decompile. Confirms the archive is a
real jar/war, extracts `Main-Class` and signing status, gives the operator a sanity check that
ARTEX is looking at the right artifact.

**Decision:** does the archive look like what the operator described? If `Main-Class` is empty
and there are no `META-INF/*.RSA` entries, pause and ask — this may not be the shipped build.

**Transition:** on operator confirmation → `fingerprint`.

### State: `fingerprint`

**Entry tool:** `mcp__jadx__decompile(jar_path)` — runs jadx + builds the per-jar index. May take
a minute or two on a large archive. Response includes `jar_sha256`, `class_count`, `partial`.

**Decision:** was decompilation partial (`partial=true`)? If yes, note it on **every** subsequent
finding — "static claim holds on the recovered classes only". It does not block the walk.

**Transition:** on success → `briefing`.

### State: `briefing`

**Entry tool:** `mcp__jadx__summarize_app(jar_sha256)`. **This is the only time you ask for the
whole picture.** Returns a one-page structured briefing: `main_class`, `java_version`,
`frameworks`, `obfuscation`, `entry_points_by_category`, `top_packages`.

**Decision:** pick one surface to attack first. Rank by the briefing:

1. If `obfuscation.likely == "high"` → file a finding-note ("static has reduced ceiling; flag for
   runtime phase"), keep going but lower confidence on structural claims.
2. If `entry_points_by_category.deserialization > 0` AND `frameworks` includes
   `jackson-databind|snakeyaml` → start with `deserialization`.
3. Else if `entry_points_by_category.network_outbound > 0` → start with `network_outbound` (TLS
   trust posture and backend recovery live here).
4. Else if `entry_points_by_category.crypto_init > 0` → start with `crypto_init`.
5. Else start with `ui_handler` (smallest-signal, biggest-surface — treat as last resort).

Record the choice as a `method_of_interest` in the exploration graph: `{kind, reason, status:
open}`. All subsequent per-category work is scoped to this choice; you return to `briefing` only
after reaching `confirm` or `dismiss` on the current chosen category.

**Transition:** → `surface_scan` with the chosen category.

### State: `surface_scan`

**Entry tool:** `mcp__jadx__list_entry_points(jar_sha256, category)`. Returns up to 200 method
IDs, ordered by confidence.

**Decision:** of those, pick the first 3–5 with confidence ≥ 0.7 AND a `class_fqn` outside
obviously-vendored packages (ignore anything under `org.bouncycastle.`, `com.google.gson.`,
`com.fasterxml.jackson.`, `javafx.`, `org.slf4j.`, `org.apache.`, unless the operator asked you
to audit those specifically).

**Transition:** for each pick → `depth_dive`. Visit them one at a time; do not fan out.

### State: `depth_dive`

**Entry tools, in this order:**

1. `mcp__jadx__describe_method(method_id)` — metadata, calls out, string literals, annotations.
2. `mcp__jadx__method_body(method_id)` — up to 300 lines of decompiled source.

**Decision:** does the body support a vulnerability hypothesis? Common positive signals per
category:

- `deserialization`: calls `ObjectInputStream.readObject` without a filter, or uses `ObjectMapper`
  with `enableDefaultTyping`, or `XMLDecoder.readObject`, or `yaml.load` on non-constant input.
- `network_outbound`: custom `X509TrustManager` whose `checkServerTrusted` has an empty body or
  returns unconditionally; `HostnameVerifier` returning `true`; `SSLContext.init` passed
  `TrustManager[]{new …{}}` inline.
- `crypto_init`: `Cipher.getInstance("DES"|"RC4"|"AES/ECB/…")`; `MessageDigest.getInstance("MD5"|"SHA1")`;
  hardcoded IV/salt constants used alongside the init.
- `ui_handler`: handler performs an authorization check locally (`isAdmin`, `isDeveloper`,
  `BuildConfig.DEBUG`) and only then calls a privileged method.
- `ipc`: `ServerSocket` bound to `0.0.0.0` or without authentication on first request; RMI
  registry exported without `java.rmi.server.useCodebaseOnly=true`.
- `jni`: `System.loadLibrary` path built from user-controlled input, or `native` method taking
  a `String` and no visible input validation.

If no signal survives reading the body, **transition to `dismiss`.** Do not stretch a hypothesis
to fit — small models do this and it wastes the walk.

If a signal survives, record it as `flow_hypothesis` in the exploration graph: `{source_hint,
sink_method_id, status: proposed}`. Transition to `flow_trace`.

### State: `flow_trace`

**Entry tools:**

- `mcp__jadx__callers_of(method_id)` — who calls this sink?
- `mcp__jadx__callees_of(method_id)` — what does this method reach next?
- `mcp__jadx__trace_calls(from_method_id, to_method_id, direction="down", max_depth=6)` — the
  flagship tool. If you can connect a known source (e.g. a UI input handler, a socket read, a
  `main(String[])`) to the sink through a bounded path, the hypothesis is **data-flow-backed**,
  not just "a dangerous API was called somewhere".

**Decision budget:** cap yourself at **8 tool calls** per flow trace. If the budget is exhausted
with no path found, downgrade the finding to "dangerous API usage without reachability proof"
(valid, lower severity) or `dismiss` if the API call is obviously in a test/debug class.

When you find a path, update the hypothesis: `{status: confirmed, path: […]}`.

**Transition:** on confirmed path → `confirm`. On no path but strong local signal → still
`confirm` (with noted caveat). Otherwise → `dismiss`.

### State: `confirm`

**File the finding through `finding-evidence`.** The evidence record MUST include:

- **Asset anchor:** the archive's `jar_sha256` for pure-static findings; the backend host AND
  `jar_sha256` for findings whose impact lands server-side (weak signing scheme, trust-all TLS,
  local-only authz).
- **Evidence quote:** the output of `method_body` as of this call, trimmed to the relevant
  method, citing `file_path:lines` from the response.
- **Flow trace** when available: the list of `{class_fqn, method_sig}` hops from
  `trace_calls`.
- **Caveat line** when the fingerprint reported `partial_decompile=true`: "decompilation partial;
  claim holds on the recovered classes only."
- **Secrets handling:** if the finding is a hardcoded credential, store the value as a
  `secret_artifact` (ARTEX will redact in chat views) rather than inlining it. Refer by anchor.

Then mark the `method_of_interest` as `advanced` and **return to `briefing`** to pick the next
category — unless the operator has asked for a focused review and only wanted one category
covered.

### State: `dismiss`

Mark the `method_of_interest` as `dismissed` with a one-line reason ("vendored dependency", "test
class", "no reachable source", "obfuscated; rely on runtime"). Return to `surface_scan` to try
the next pick in the current category; when picks exhaust, return to `briefing`.

### State: `handoff`

Reached after at least one pass through the category priority list (the operator may also stop
you early). Produce a handoff summary for the next skill:

1. **Archive fingerprint:** sha256, main_class, java_version, size, class_count, frameworks,
   obfuscation level, signed/unsigned.
2. **Confirmed scope hosts:** list of hosts the archive calls, each with:
   - the string literals that revealed it,
   - the method that uses it,
   - a preliminary auth scheme guess (Bearer / Basic / custom-signed / none) based on nearby
     header-setting calls.
3. **Thick-client-only endpoints:** URLs that appear in the archive but have no obvious web/UI
   counterpart. These are the **shadow API**. Flag them specifically — they are statistically
   under-tested.
4. **TLS posture:** trust-all / hostname-verifier-bypass / pinned / default. Dynamic phase needs
   this to decide whether to MITM straight away or patch bytecode first.
5. **Open leads:** any `flow_hypothesis` left `proposed` with a note on what runtime data would
   confirm it.

Propose the next skill in one line: **web-app-pentest** against the confirmed hosts, or
**api-security** if the endpoints are a clean REST/GraphQL surface. Do not start it from here —
the operator picks.

Explicitly name every dynamic step this skill did not cover (traffic interception against the
running client, bytecode patching, Frida, heap dumps, deserialization gadget-chain execution),
mark them **out-of-skill** in the task log, and recommend they stay manual until the runtime
MCP ships (phase 4).

---

## Hunting recipes

Concrete sequences showing how the states compose. Each is ≤ 15 MCP calls end to end.

### Recipe 1: unsafe deserialization

```
manifest → decompile → summarize_app
  → list_entry_points("deserialization")           # pick sink candidate
    → describe_method → method_body                # confirm readObject() without filter
      → callers_of                                 # who feeds it?
        → trace_calls(from=socket_read_source,     # bind data flow
                      to=readObject_sink)
          → confirm
```

### Recipe 2: trust-all TLS

```
summarize_app
  → method_search(name_regex="checkServerTrusted") # three hits
    → method_body on each                          # one is empty-body
      → callers_of empty-body method               # used by production HTTP client
        → describe_class on that client            # verify it's not test code
          → confirm (host-scoped finding + runtime note)
```

### Recipe 3: credential storage review

```
list_entry_points("crypto_init")
  → describe_method on each                        # pick Cipher.getInstance("DES")
    → method_body                                  # see the key field name
      → readers_of(key_field_id)
      → writers_of(key_field_id)                   # key read from Preferences with hardcoded default
        → confirm (weak crypto + hardcoded fallback key)
```

### Recipe 4: backend host recovery

```
string_search("https://")
string_search("http://")
  → group by host                                  # emit candidate asset list
    → for each: method_body of a representative method
      → describe_class to see nearby auth-header setters
        → handoff with scheme guess per host
```

---

## Evidence shape (reference)

A static finding filed from this skill carries, at minimum:

- `asset`: `java_artifact(jar_sha256)` for pure-static, or `host(…)` + `code_ref(jar_sha256,
  method_id, lines)` for server-impact findings.
- `evidence_quote`: output of `method_body` at the moment of filing, with `file_path:lines` as
  citation.
- `trace` (optional): path from `trace_calls` that justifies the data-flow claim.
- `caveats` (array): "partial-decompile", "obfuscated", "vendored-package-adjacent".

## Failure modes to call out

- **Obfuscated builds (ProGuard/R8).** Class names collapse to `a.a.a`, strings get encrypted.
  Entry-point classifier under-reports; endpoint extraction may miss URLs built at runtime. Say
  so in the handoff — static-only has a lower ceiling on these. Recommend earlier runtime phase.
- **Shaded dependencies.** A "secret" in `org/bouncycastle/...` is almost certainly a test vector
  from the vendored library. Filter in `surface_scan` by rejecting `class_fqn` under common
  vendored package prefixes unless the operator asked for a dependency audit.
- **Partial decompile.** The index covers what parsed; any `claim` you make is bounded by that
  set. Declare it on every affected finding.

## What this skill will not do

- Start the dynamic phase itself. That is the operator's call, and the tools for it are not in
  this skill's MCP.
- Verify a recovered credential against a live backend. Hand it over under operator approval; the
  live check belongs in `api-security` or `web-app-pentest`, bound by scope.
- Emit a finding without an anchored evidence quote. If the anchor is missing, the walk is not
  finished — return to `depth_dive`.
