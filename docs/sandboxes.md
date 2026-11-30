# Sandboxes

Setup, backends, mounts and how the pieces fit.

## Setup

Then set up a sandbox backend (once per machine, from a checkout of this repo):

**libkrun (recommended: a real microVM per session; macOS on Apple Silicon, or Linux with KVM)**
```bash
# macOS: libkrun from its maintainer's Homebrew tap
brew tap slp/krun
brew trust --formula slp/krun/libkrun slp/krun/libkrunfw slp/krun/virglrenderer-krun
brew install slp/krun/libkrun

agentd/sandbox/build.sh                       # from a checkout only: build + sign the launcher
python -m agentd.sandbox.rootfs build agents  # base image

# Linux (KVM): one command installs pinned, checksum-verified libkrunfw + libkrun,
# grants /dev/kvm access, builds the launcher and the base image (it asks first; uses sudo)
agentd-sandbox linux status
agentd-sandbox linux setup
```

**libkrun inside Colima (macOS on M3 or later, macOS 15+)**: the same microVMs, run with Linux libkrun on KVM inside a Colima VM with nested virtualization:
```bash
agentd-sandbox colima status    # read-only: what's missing
agentd-sandbox colima setup     # shows the plan, asks, then sets it up
```
Setup uses its own Colima profile (`agentd`, 4 CPUs / 8 GiB / 60 GiB by default), so your other Colima VMs are never touched. It enables nested virtualization, turns on transparent huge pages (without them, nested microVMs boot ~5 s slower per GiB of memory), raises the open files limit, installs pinned, checksum-verified libkrun/libkrunfw, builds the launcher, and builds the base image on the VM's own disk. It also restores your active Docker context afterwards (Colima switches it to the VM it starts). Nothing is changed without your approval; recreating an existing VM needs a separate confirmation (or `--yes --recreate`). Then use `KrunExecutor(colima=True)` or `AGENTD_SANDBOX=krun-colima`. Paths are the same inside, since Colima shares `$HOME`.

**Docker (a container per session)**
```bash
python -m agentd.sandbox.rootfs build agents   # also tags agentd-sandbox-agents
```

The `agents` image contains Python, git, ripgrep, Claude Code and Codex, with an `agent` user at your uid. On macOS with Docker Desktop or Colima, workspaces must be inside a directory shared with the Docker VM (`$HOME` by default); agentd checks this and tells you if not.

**Custom images.** Any Dockerfile directory can be a sandbox image. It can build on the `agents` image (`FROM agentd-sandbox-agents`) or start from scratch; it needs `python3` 3.9+ and `bash`, and agentd adds the `agent` user itself. In Colima:
```bash
agentd-sandbox colima setup --image-dir ble-mic/sandbox --image rosey   # builds agents first if needed
agentd-sandbox colima setup --image rosey     # later: rebuilds from the same directory if anything changed
agentd-sandbox colima images                  # what's built, and from where
```
```python
KrunExecutor(colima=True, image="rosey")
```
The directory is streamed into the VM, so it doesn't need to be shared with it, and its `.dockerignore` applies. An image is rebuilt when its files, an agentd image it builds `FROM`, or the VM user changes. For native libkrun, `python -m agentd.sandbox.rootfs build DIR NAME` and `KrunExecutor(image=NAME)`.

By default agentd uses native libkrun if it is set up, then libkrun in Colima, then Docker (`agentd-sandbox status` shows which are ready; `AGENTD_SANDBOX=krun|krun-colima|docker` picks one). Code never runs directly on the host.

### Prebuilt binaries

The macOS arm64 and Linux x86_64/aarch64 wheels carry the `agentd-krun` launcher (ad-hoc signed with the hypervisor entitlement on macOS), `agentd-net`, and libkrun built with networking for Linux (the macOS wheel also has the Linux aarch64 launcher and libkrun, for Colima). `linux setup` and `colima setup` install those instead of compiling, so they need no compiler, Rust or libclang; libkrunfw is still downloaded (pinned, sha256-checked). `bin/prebuilt.json` records the `launcher.c` and libkrun they were built from, and binaries that don't match the installed code are ignored, so a checkout with edited sources builds as before.

## Backends

| | `KrunExecutor` | `DockerExecutor` |
|---|---|---|
| Boundary | libkrun microVM (own kernel) | Docker container (shared kernel) |
| Network | none (no NIC, no TSI) | `--network none` |
| Channel to host | one host-dialed vsock connection (with Colima: relayed over `colima ssh` stdio) | the host-held `docker run -i` stdio |
| Base image | shared read-only + per-session in-memory overlay | image + container layer |
| Startup | ~0.3s | ~0.2s |

Both behave the same:

- **One sandbox per client**, started on first use. The workspace (`cwd`) appears at the same path inside, as do the skills dir and transcript folders. Nothing else from the host is visible unless you add it with `mounts=` or `writable_mounts=`.
- **No network.** The only way out is a few sandbox-side endpoints tunneled over the host's one connection: the MCP bridge and the model proxies. Each has a fixed host target. The only way in is a port the host [serves](#serving-a-sandbox-port), with a grant.
- **No host environment.** Code runs as the `agent` user with an explicit environment; your keys and env vars don't leak in.
- Files written outside the workspace (e.g. `/tmp`) disappear when the session ends.

```python
from agentd import patch_openai_with_ptc, KrunExecutor, DockerExecutor

client = patch_openai_with_ptc(OpenAI(), cwd="./ws", executor=KrunExecutor())
client = patch_openai_with_ptc(OpenAI(), cwd="./ws", executor=DockerExecutor(timeout=120))
```

**Read-only mounts:** give the sandbox extra host directories it can read but never change:

```python
KrunExecutor(mounts=["~/datasets", "/opt/models"])        # each at the same path inside
DockerExecutor(mounts={"~/notes": "/home/agent/notes"})   # or {host_path: sandbox_path}
```

Read-only is enforced outside the sandbox (libkrun's read-only virtiofs device; Docker `:ro` bind mounts), so even root inside can't write. Sources must be existing directories, and system paths (`/usr`, `/etc`, ...) can't be mounted over. With Docker on macOS, they must be inside a directory shared with the Docker VM.

**Writable mounts:** `writable_mounts=` takes the same shapes for directories the sandbox may change (`KrunExecutor(writable_mounts={"~/notes": "/home/agent/notes"})`).

agentd refuses any share (workspace or mount) that would expose its own sockets (`~/.agentd/run`, `~/.agentd/serve`), its CA key, grants, audit logs and browser profiles (in every agentd home in use, see below) or your Claude/Codex login files, so e.g. mounting `~` is an error rather than a leak. Mounts are checked when the executor is created.

**Other mounts without a new executor:** `await executor.restart(mounts=..., writable_mounts=...)` stops the sandbox and changes what the next one shares (omitted ones stay). The executor, its served ports and its tools are kept; the next call boots the new sandbox.

## Docker Sandboxes (sbx)

`SbxExecutor` runs the same sandbox in a [Docker Sandboxes](https://docs.docker.com/ai/sandboxes/) microVM, for places where sbx is the sanctioned way to run agents. It is never picked automatically: pass it, or set `AGENTD_SANDBOX=sbx` (and `AGENTD_SBX_PROFILE` for a profile).

```bash
agentd-sandbox sbx setup            # builds the template (asks first; --dry-run shows the plan)
agentd-sandbox sbx status           # sbx, its profiles, the template and its harness CLIs
```

```python
from agentd import SbxExecutor

client = patch_openai_with_ptc(OpenAI(), cwd="~/work/ws", executor=SbxExecutor(profile="internal-only"))
```

**Template.** `sbx setup` boots sbx's stock shell image, installs Codex and Claude Code in it (the versions agentd's own image pins), saves it with `sbx template save` as `agentd-agents:<agentd version>` and records it in `~/.agentd/sbx/templates.json`; `SbxExecutor` boots that one unless given `template=`. No Docker is needed. The build downloads from GitHub and claude.ai: `--build-profile P` runs it under an sbx profile that allows them; without one, those hosts are allowed for the temporary build sandbox only. OpenCode and omp are not in the template.

**Profile.** `profile=` is an sbx governance profile (`sbx policy profile ls`), passed to `sbx create --profile`. Without one, sbx's local policy applies.

**What differs from the other backends:**

- **The sandbox has a network: sbx's.** What the profile (or local policy) allows goes out through sbx's proxy; agentd neither adds to it nor filters it. agentd's own egress proxy, fnox secrets and network approvals are libkrun-only (`egress=` is an error here); use the profile and `sbx secret`. Approvals still grant [served ports](#serving-a-sandbox-port), and with `agentd serve` they also carry sbx's own network approvals (below).
- **What crosses the boundary outside sbx's network policy** is agentd's one channel, the host-held `sbx exec -i` running sandboxd on stdio. It carries commands and their output, MCP tool calls to the host bridge, and model API calls to the host's model proxies (which add the credentials; the sandbox holds none). Nothing else: it reaches only those fixed host targets, not the network.
- Commands inherit sbx's environment (its proxy settings among it), with agentd's loopback endpoints added to `NO_PROXY`.
- Shared directories, and agentd's home, must be under your home directory: sbx does not mount `/tmp`.
- Startup is about 3 s (`sbx create`); later commands take milliseconds. `sbx rm -f` removes the microVM when the sandbox stops. A crashed agentd leaves its sandboxes running: `agentd-sandbox sbx prune` removes them (`agentd serve` does so when it starts).

With `agentd serve`: `"sandbox": {"backend": "sbx", "profile": "internal-only"}` (see [agentd-serve.md](agentd-serve.md)).

**sbx network approvals.** When sbx's policy refuses a connection, sbx keeps a pending approval for it (`sbx policy approval ls`). With `egress.approvals` configured, `agentd serve` follows the sbx daemon's stream of them (the one sbx's TUI reads; nothing is polled) and shows those of its own sandboxes as agentd approvals of kind `sbx_network` (in `/v1/approvals` and the webhook; details: `host`, `sandbox`, `workspace`, sbx's `detail`). Deciding one answers sbx: `session` picks sbx's Allow, `deny` its Dismiss; `once` and `always` are refused, since sbx offers neither. sbx doesn't hold the refused request, so the agent sees a 403 and retries afterwards. What Allow permits and for how long is sbx's rule, not agentd's: it can't be revoked through agentd (`sbx policy rm network`), and one answered in sbx itself closes here as `expired`. That stream is not a documented sbx interface: if an sbx version drops it, agentd logs that and approvals are answered in sbx as before.

## Several setups in one process

Each setup (one per user, say) gets its own executor, `Egress`, `Approvals`, `Connectors`, browser and tools, all given the same `home=`:

```python
from agentd.tool_decorator import ToolSet

home = Path("~/.agentd/people/alex").expanduser()
approvals = Approvals(webhook=..., home=home)                      # <home>/egress/allow.toml
connectors = Connectors([calendar], approvals=approvals, home=home)  # <home>/connectors
browser = Browser(profile=BaseProfile(key="ALEX_BROWSER_KEY", home=home), approvals=approvals)
tools = ToolSet()
enable_connector_skills(connectors, tools=tools)   # this setup's calendar_* tools
enable_browser_skills(browser, tools=tools)
enable_access_skill(approvals, tools=tools)
executor = KrunExecutor(colima=True, home=home, tools=tools, approvals=approvals,
                        egress=Egress(home=home, approvals=approvals))  # <home>/egress/audit.jsonl
```

- **`home=`** (default `~/.agentd`, or `AGENTD_HOME`) holds what a setup keeps: sockets (`run/`), sandbox sessions, transcripts, harness records (`responses/`, `harness-sessions/`), grants and audit logs (`egress/`, `connectors/`) and the browser profile. Rootfs images, the CA, Colima's VM and `agentd serve`'s state stay shared, as do the Claude and Codex logins on the host. Keep homes short (macOS limits socket paths to 104 bytes) and, with Colima, under `~` (the VM shares it).
- **Protected:** every home in use is protected like `~/.agentd`: no sandbox may share its `run`, `egress`, `connectors`, `browser`, `ca` or `serve` directory.
- **Tools:** an executor's `tools=` (a `ToolSet`) is what its sandbox gets: only those go into its `skills/lib/tools.py` and onto its bridge, and a call to any other tool is refused on the host. `enable_connector_skills`, `enable_browser_skills`, `enable_android_skills` and `enable_access_skill` take `tools=` to register one instance into a set, so two setups' `calendar_*` tools don't collide. Without `tools=`, executors use the global set (`@tool`).
- **Two sandboxes at once** each have their own egress session and served ports; stopping one leaves the others running. In Colima, agentd warns when the sandboxes it runs plus a new one need more memory than the VM has (each `mem_mib`, plus 1.5 GiB for the VM's own Linux).

## Serving a sandbox port

A server the agent starts in the sandbox (a dev server, a notebook) can't be reached from outside, and nothing in the sandbox can change that. The host can reach it, with a grant:

```python
approvals = Approvals(webhook="https://approver.example/hook")
ex = KrunExecutor(approvals=approvals)            # or egress=Egress(approvals=...); DockerExecutor too
port = await ex.serve("web", 8000)                # asks; then http://127.0.0.1:<port> on the host
await ex.unserve("web")
```

- `serve(name, sandbox_port, *, host_port=None)` listens on the host's `127.0.0.1:host_port` (a free port if none is given) and returns it. Each connection is dialed into the sandbox's `127.0.0.1:sandbox_port` over the same channel as everything else (`Sandbox.dial(port)`; sandboxd's `dial` stream), so it works the same with libkrun and Docker. sandboxd dials loopback addresses only, never its own endpoints (they lead back to the host's model proxies), and only the host can open a dial.
- It doesn't listen without a grant: an approval of kind `serve` (`{"name", "port", "host_port"}`), announced to the webhook and decided like a `connect` one. `once` and `session` hold until `unserve`; `always` is saved (`serve = ["web:8000"]` in `~/.agentd/egress/allow.toml`) and later calls don't ask. `approvals.save_serve(name, port)` / `unsave_serve(name, port)` save or unsave one after it was decided (or one loaded from `allow.toml`); they only change what the next start has, not what's served now. Not decided within the hold: `ServePending` (call again; it waits on the same approval). Denied: `ServeDenied`.
- Every connection dialed in emits `grant.used` (`kind` `serve`). When the grant is revoked or its `ttl` runs out, the listener closes and open connections drop.
- The listener belongs to the executor and dials whichever sandbox is running, so it keeps working across `stop_session()` restarts (a connection while none is running is closed). `close()` ends it.

## Architecture

```
 patch_openai_with_ptc(client, executor=..., harness=...)
   ├─ harness="ptc"          agentd's loop on the host; code fences run in the sandbox
   │                         (model: LiteLLM with an API key, or `claude -p` with no
   │                          tools inside the sandbox on a Claude subscription)
   ├─ harness="claude-code"  `claude -p --output-format stream-json`, in the sandbox
   └─ harness="codex"        `codex exec --json`, in the sandbox

 HOST                                            SANDBOX (microVM or container, no network)
 ┌──────────────────────────────┐   one host-   ┌────────────────────────────────────┐
 │ SandboxSession               │   held, muxed │ sandboxd: exec, shell, endpoints   │
 │  ├ model proxies (real creds)│◄── channel ──►│  anthropic 127.0.0.1:8080          │
 │  │   → api.anthropic.com,    │               │  openai    127.0.0.1:8081          │
 │  │     chatgpt.com, OpenAI   │               │  chatgpt.com:443 (TLS, agentd CA)  │
 │  ├ MCP bridge (Unix socket)  │               │  /run/agentd/bridge.sock ← skills  │
 │  │   → MCP servers, @tool    │               │                                    │
 │  └ shared: workspace,        │               │ workspace & transcripts at their   │
 │    transcripts               │               │ host paths; `agent` user           │
 └──────────────────────────────┘               └────────────────────────────────────┘
```

| Module | Role |
|---|---|
| `agentd/sandbox/` | `base` (channel, exec/shell, endpoints, dial), `krun` / `docker` backends, `sandboxd` + `mux` (inside the sandbox), `session`, `executor`, `ports` (served ports), `tls`, `rootfs`, `launcher.c` |
| `agentd/model_proxy.py` | Host-side proxies that add credentials |
| `agentd/harness/` | Claude Code and Codex drivers, `harness=` routing for chat and Responses |
| `agentd/ptc.py` | PTC loop, skills generation, client patching |
| `agentd/mcp_bridge.py` | MCP / `@tool` bridge on a Unix socket |
| `agentd/serve/` | `agentd serve`: the session API on Unix sockets (turns, sessions, schedules, legacy transcripts, idle sandboxes) |
| `agentd/egress/` | Egress proxy (policy, per-session CA, HTTP/1.1 + HTTP/2 interception, approvals) |
| `agentd/sandbox/net/` | `agentd-net` (Rust): the sandbox's network card on the host |
| `agentd/secrets.py`, `agentd/devices/` | Host-side secrets from fnox; Android (adb) and browser (Chrome) tools |
| `agentd/remote.py`, `remote_skills.py` | Client for `agentd serve` here or on other boxes (p2claw), and the `fleet_*` skills |

