# Helios-Ai Agent PC (Phase 1) — honest status

> It describes only what is actually built and tested; anything not listed
> under "does" should be assumed not to work yet.

The agent PC is Helios-Ai's attempt at a supervised "computer the agent can
use": a browser/workspace session you can **watch live**, **pause**, **take
over**, and **stop**, with explicit **approvals** before consequential
actions. Phase 1 is the foundation — session state, live view, controls,
and approvals — not a finished autonomous operator.

## What Phase 1 does

- **Live view dashboard** at `/agent-pc` on the existing Helios-Ai dashboard
  (port 8000): latest screenshot frame, step log, pending approvals with
  Approve/Reject buttons, workspace file/artifact list, and
  Pause / Resume / Take over / Stop controls. It polls the API every
  2 seconds; it is a near-live view, not a video stream.
- **Dashboard API** under `/api/agent-pc/`:
  - `GET /status` — session state (`not_running`, `running`, `paused`,
    `takeover`, `stopped`, `error`), task, pending-approval count.
  - `GET /screenshot?format=ref|base64` — latest frame metadata/reference,
    or the frame inline as base64 when it is within the 1.5 MB inline
    limit (larger frames are reference-only and return HTTP 413 for
    `format=base64`).
  - `GET /steps?limit=&after=` — bounded step log (most recent 500 kept).
  - `GET /approvals`, `POST /approvals/{id}/decide` — approval queue;
    each approval can be decided exactly once.
  - `POST /control/{pause|resume|stop|takeover}` — session controls with
    validated state transitions (for example, you cannot pause a stopped
    session, and `stop` is idempotent).
  - `GET /workspace/files` (alias `/artifacts`) — workspace artifact
    listing by relative name. Listing only: this API does not serve file
    contents.
- **Honest empty state.** If no agent-PC session is running, the API says
  so (`state: "not_running"`, `frame: null`, empty lists, controls return
  HTTP 409). It never shows a placeholder screenshot or invented steps.
- **Session interface for the browser/workspace core.**
  `dashboard/agent_pc_liveview.py` defines the `AgentPcSession` protocol
  plus a thread-safe in-memory reference implementation
  (`InMemoryAgentPcSession`). The browser-core workstream registers the
  real session with `set_agent_pc_session(...)`; until it does, the live
  view correctly reports that nothing is running.

## What Phase 1 does not do (yet)

- End-to-end browsing is verified only against a local test page in a
  sandbox Chromium (navigate/snapshot/extract/screenshot/live-view
  frame/audit). Live sites, sign-ins, downloads and Windows/laptop
  behaviour are not yet proven on a real machine.
- No video-rate streaming, no remote mouse/keyboard injection from the
  live view page. "Take over" pauses the agent and marks the session as
  human-driven; it does not turn the dashboard into a remote desktop.
- No multi-session support: one agent-PC session at a time.
- No artifact download through this API, and no persistence of step logs
  or approvals across restarts in the reference implementation.

## Approvals

Consequential actions (submitting forms, sending messages, purchases,
deletions — the exact policy is set by the browser-core workstream) are
supposed to pause and ask first. Pending approvals appear in the live view
with a plain-language summary; **Approve** lets that one action proceed,
**Reject** refuses it. Decisions are one-shot: an approval that was
already decided cannot be flipped, and deciding an unknown approval is an
error. Approving is per-action — it is not a blanket "always allow."

If you do not recognize an approval request, reject it and stop the
session. The summary text comes from the session itself; treat anything
vague ("continue?") as a reason to say no.

## Credentials and auth

- Every `/api/agent-pc/*` endpoint requires the **gateway admin token**
  (`HELIOS_GATEWAY_ADMIN_TOKEN`, sent as `X-Admin-Token` or
  `Authorization: Bearer ...`) — the same token and fail-closed behavior
  as the Helios-Ai Connect gateway: if no admin token is configured, the
  API returns HTTP 503 and serves nothing.
- On the dashboard mount, a valid **dashboard session token** (the normal
  PIN/QR login) is required *in addition* to the admin token. The
  `/agent-pc` page shell itself contains no data and no token, like the
  existing dashboard pages; it asks for the admin token and keeps it in
  the tab's session storage only.
- The agent PC must never type, display, log, or store your passwords,
  one-time codes, or payment details in step text, approval summaries, or
  artifact names — those are shown on the dashboard. Sign-ins that need a
  password or code are a **takeover** moment: you drive, the agent waits.
- Keep the dashboard and gateway on your trusted LAN only. Do not
  port-forward them to the internet; the admin token is a control-plane
  credential for the whole machine, not just this page.

## CAPTCHA and bot-wall limits

Many sites actively block automation with CAPTCHAs, bot detection,
rate limits, and terms that prohibit automated access. Phase 1 does not
solve, bypass, or evade any of that, and it will not pretend otherwise:
when a site presents a CAPTCHA or bot wall, the correct behavior is to
stop, surface it in the live view, and hand over to you (takeover) or end
the task. Some sites will simply refuse to work with an automated browser
at all — that is a limit of the approach, not a bug to route around.
Only automate sites and accounts you own or are authorized to use, and
respect each site's terms.

## Safety notes

- **Pause / takeover / stop are only as real as the session behind them.**
  The API validates and records the transition; the browser-core session
  must actually halt agent actions when paused, taken over, or stopped.
  Until that integration is verified end-to-end on your machine, treat
  the controls as requested-state, and keep the ability to kill the
  Helios-Ai process itself as the hard stop.
- Screenshots can contain anything visible on the agent's screen,
  including private messages or account pages. Anyone with the admin
  token and a dashboard session can see them. Revoke dashboard devices
  you no longer trust (existing dashboard device controls) and rotate the
  admin token if it may have leaked.
- The step log and approval summaries are only as truthful as the session
  reporting them. Phase 1 provides the plumbing and the one-shot decision
  record; it cannot independently verify that the agent did what the log
  says.
- Nothing here changes Helios-Ai's existing trust model: single user,
  trusted LAN, no port-forwarding, and the agent runs with your user's
  privileges on your machine. Give it tasks accordingly.

## Phase 2 — sandboxed workspace computer

`agent_pc/sandbox.py` gives Helios its own machine for shell/code work.
Backend selection is `auto` = Docker > WSL > local-restricted, and the
isolation level is stated honestly everywhere it surfaces:

- **Docker** is the only real sandbox boundary: only the agent workspace
  is mounted (`/workspace`), capabilities dropped, no-new-privileges,
  read-only root + tmpfs `/tmp`, CPU/memory/PID limits, per-command
  timeout. Snapshot = workspace tarball + `docker commit`; rollback
  restores both.
- **WSL2** is partial isolation: Windows drives are reachable via
  `/mnt/c` unless the distro is configured otherwise. Commands touching
  `/mnt/<drive>` are denied by policy, but that is a policy check, not
  a boundary.
- **Local-restricted** is NOT isolation: a same-user host subprocess
  with scrubbed environment, workspace cwd, command classification and
  timeouts. It reduces accidents; it does not contain a determined
  command. If you configure `backend: docker` explicitly and Docker is
  unavailable, Helios refuses rather than silently falling back weaker.

Command tiers: read runs automatically; write/install/destructive need
human approval (dashboard/HUD approver; no approver = denied); denied
commands never run (`rm -rf /`, mkfs, raw-device writes, fork bombs,
pipe-remote-code-to-shell, sudo, credential paths, host drives,
container control from inside). Unknown commands fail closed as gated
writes. Output is bounded and redacted; every command lands in the same
Phase 1 audit log; new workspace files are registered as artifacts.

Network policy: `off` / `allowlist` (default) / `open`. Only Docker
`off` is packet-level (`--network none`). Allowlist is enforced at
command level for known network tools (curl/wget/git/pip/…) against
allowlisted domains — a process already inside could bypass it, and
the dashboard status says so.

Secrets are injected by name only (`env_names` allowlist in
`config/agent_pc_sandbox.example.json`): Docker receives `-e NAME` and
reads the value from the CLI environment; values never appear in argv,
audit, terminal log or results.

Dashboard: the `/agent-pc` page gains a Sandbox section (status with
isolation level, start/stop/kill, snapshot/rollback, terminal log,
human-typed exec where you are the approver — denied tier still
refuses). API under `/api/agent-pc/sandbox/*`, same fail-closed
admin-token + dashboard-session auth as Phase 1. The `agent_pc_sandbox`
tool exposes it to Helios; settings defaults live in `ui.py`
(`sandbox_backend/image/network/cpus/memory_mb/timeout_s`).

Crucible: skill-synthesis tests run inside the sandbox when Docker/WSL
is available; otherwise the existing isolated subprocess is used and
telemetry states `sandbox_fallback: true`. Local-restricted is never
passed off as a sandbox for Crucible. `HELIOS_CRUCIBLE_SANDBOX=0`
disables the sandbox path.

Unproven until run on Jace's laptop: real Docker container lifecycle,
WSL distro behaviour, image pull, and Windows paths. Tests mock
Docker/WSL CLIs and run the local backend for real.
