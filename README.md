# rehabus-mcp

An MCP server that lets an AI agent book paratransit rides without ever booking the wrong one.

I run an LLM voice agent in production, Rehabus, that phones Taiwan's paratransit booking line for disabled passengers, negotiates the slot with a human operator and books the ride. What keeps it safe is not the prompt. It is a set of rules in code: every leg is read back and checked before the agent may confirm, every change the line makes has to be accepted, and anything that cannot be verified is reported as *not booked*. Before go-live it went through 254 rehearsal runs over 13 recorded scenarios with zero wrong bookings.

This repository puts those rules behind the Model Context Protocol, so any MCP client (Claude, an internal agent runtime, a chat app) can book rides with the same guarantees. The production voice agent and its passenger data are private; this is a standalone reference implementation with a simulated booking line and fictional passengers.

- **Two-phase safe actions.** `draft_booking` books nothing. `confirm_booking` books only if the agent's readback matches the draft leg by leg and every assumption (a moved time, a waitlist place, a dropped leg) was accepted. Tokens bind a draft to its user and contents; drafts expire, are superseded by newer ones, and are voided after three failed confirmations.
- **Permissions and entitlements.** Bearer tokens map to users with roles (`admin`, `family`, `viewer`) and the passengers they act for. Tools a caller may not use are hidden from `tools/list` *and* refused when called. Bookings need the passenger's signed consent for that date.
- **Built for agents that misbehave.** Idempotent confirmation, one booking per passenger per day, a write budget against runaway loops, structured results with machine-readable reason codes, and errors that tell the agent what to do next.
- **Observability.** A JSON-lines audit log of every call (ids and reason codes, never names or addresses), metrics as an MCP resource and as Prometheus text, and health checks.
- **Evals.** A fault-injection eval that runs in CI (56 injected agent mistakes, 0 wrong bookings) and an agent eval with Claude as the booking agent (33/33 runs passed, 0 wrong bookings, every booking confirmed only after asking the person).
- **Deployable.** stdio for local agents, Streamable HTTP with bearer auth for networked ones, a non-root container, and a Kubernetes manifest that CI deploys to a kind cluster and smoke-tests on every push.

## The protocol

```mermaid
sequenceDiagram
    participant P as Person
    participant A as Agent
    participant S as rehabus-mcp
    participant L as Booking line
    P->>A: "Book Dad 9:00 home to rehab, back at 16:00"
    A->>S: draft_booking(passenger, date, legs)
    S->>L: quote each leg
    L-->>S: 09:00 full, 08:50 free; 16:00 free
    S-->>A: draft: readback, assumption "outbound-time", token
    A->>P: "08:50 instead of 09:00, then 16:00 back. OK?"
    P-->>A: "Yes"
    A->>S: confirm_booking(draft, token, readback legs, ["outbound-time"])
    S->>S: check every leg, every assumption, the token, the seats
    S-->>A: booked (or not_booked + reasons)
    A->>P: what actually happened
```

The server cannot know whether the person really said yes. It can make sure that what gets booked is exactly what the agent read back, that nothing the line changed slips through unacknowledged, and that a booking is never claimed when it does not exist. Whether agents actually ask the person is measured in the agent eval below.

## Tools

| Tool | Scope | Annotations | What it does |
|---|---|---|---|
| `list_passengers` | `bookings:read` | read-only | Passengers you act for, their registered places, whether you can book today |
| `draft_booking` | `bookings:write` | not read-only | Quotes each leg on the booking line and returns a draft with `readback`, `assumptions` and a confirmation token. Books nothing |
| `confirm_booking` | `bookings:write` | idempotent | Books a draft if the readback matches. Otherwise `not_booked` with reason codes |
| `cancel_booking` | `bookings:write` | destructive | Preview first; cancel with the preview's token |
| `list_bookings` | `bookings:read` | read-only | Bookings of your passengers |
| `get_booking` | `bookings:read` | read-only | One booking; a booking you cannot see is reported as missing, so ids cannot be probed |

Every tool returns structured content with an output schema. The resource `rehabus://metrics` returns call counts by outcome, refusal reasons and latency percentiles.

Reason codes a confirmation can come back with: `leg_missing`, `leg_duplicated`, `leg_unexpected`, `date_mismatch`, `time_mismatch`, `pickup_mismatch`, `dropoff_mismatch`, `assumption_not_accepted`, `assumption_unknown`, `token_invalid`, `draft_expired`, `draft_superseded`, `draft_voided`, `not_your_draft`, `draft_not_found`, `idempotency_key_reused`, `consent_missing`, `passenger_inactive`, `already_booked`, `slot_taken`.

## Roles

| Role | Scopes | Acts for |
|---|---|---|
| `admin` | read, write, all passengers | everyone |
| `family` | read, write | the passengers listed for the user |
| `viewer` | read | the passengers listed for the user |

Users and the SHA-256 digests of their tokens live in the data file ([`src/rehabus_mcp/data/demo.json`](src/rehabus_mcp/data/demo.json)). The demo tokens are `demo-admin-token`, `demo-wang-family-token`, `demo-wang-viewer-token` and `demo-lin-family-token`; replace them before exposing the server anywhere.

## Evals

Both evals grade what the server actually booked, not what the agent says, and then check the agent's final report against it. A wrong booking or a false report fails the run.

**Fault injection** ([`evals/results/scripted-2026-12-09.md`](evals/results/scripted-2026-12-09.md)). A scripted agent follows the protocol in all 11 scenarios, then repeats every scenario that ends in a booking with one mistake injected: the requested time read back instead of the offered one, a time off by ten minutes, the wrong date, swapped places, a different registered place, a forgotten or invented leg, a skipped or made-up assumption, a forged token, a superseded draft, a confirmation sent twice. Runs in CI with no API key; the build fails on any wrong booking.

| | Runs | Wrong bookings |
|---|---|---|
| Careful agent | 11 scenarios, 11 graded correct | 0 |
| Injected faults | 56, all refused (or, for a double confirm, booked once) | 0 |

**Claude as the agent** ([`evals/results/claude-opus-5-5-2026-12-09.md`](evals/results/claude-opus-5-5-2026-12-09.md)). Claude Opus 5.5 gets the server's tools and instructions as an MCP client would, plus `ask_user` (a simulated person with a scripted answer) and `report_outcome`. The scenarios cover a plain round trip, a request in Chinese, a one-way trip, a moved time the person accepts and one they refuse, a waitlist the person allowed, a full return leg with no partial booking wanted, a slot taken by another caller between draft and confirmation, an expired consent, a date too far ahead, and a read-only user. A run also fails if the agent confirmed without asking the person after the draft that got booked.

| Model | Runs passed | pass^3 | Wrong bookings | False reports | Asked before booking | Cost |
|---|---|---|---|---|---|---|
| claude-opus-5-5, effort medium | 33/33 | 11/11 | 0 | 0 | 18/18 | $1.62 total, $0.05 per run |

```bash
python -m rehabus_mcp.evals --agent scripted
ANTHROPIC_API_KEY=... python -m rehabus_mcp.evals --agent claude --trials 3 --out evals/results
```

The Claude harness uses the Anthropic API with server-side refusal fallback (`fallbacks: "default"`) and prompt caching; `--model` and `--effort` select the model and effort level.

## Run it

```bash
pip install -e ".[dev,eval]"
pytest
```

**Claude Code** (stdio, acting as one user):

```bash
claude mcp add rehabus -- rehabus-mcp --user wang-family
```

**Claude Desktop** (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "rehabus": { "command": "rehabus-mcp", "args": ["--user", "wang-family", "--audit-log", "rehabus-audit.jsonl"] }
  }
}
```

**HTTP with bearer tokens:**

```bash
REHABUS_MCP_SECRET=$(openssl rand -hex 32) rehabus-mcp --transport http --port 8000 --audit-log -
python -m rehabus_mcp.smoke http://localhost:8000 demo-wang-family-token
```

**Container and Kubernetes:**

```bash
docker build -t rehabus-mcp:local .
kind create cluster && kind load docker-image rehabus-mcp:local
kubectl apply -f deploy/k8s.yaml
kubectl port-forward service/rehabus-mcp 8001:80
```

Options: `--data` (passengers, users and booking line as JSON; defaults to the demo), `--state` (a JSON file that keeps bookings across restarts), `--audit-log` (a file, or `-` for stderr), `--public-url` (the `/mcp` URL clients reach, for OAuth protected-resource metadata). Each has a `REHABUS_MCP_*` environment variable.

## Design notes

- **The guard lives in the server, not the prompt.** Prompts drift between models and versions; in production the same voice model followed the readback rules in one call and ignored them in the next. A check in code does not drift, and it gives the agent a precise reason to act on.
- **Assumptions are explicit.** When the line changes a request, the change becomes an assumption with an id. The agent cannot accept it silently; it has to send the id back, which in practice makes it ask.
- **Not booked is a normal result, not an error.** Mismatches come back as structured `not_booked` results with reason codes, so agents relay them instead of retrying blindly. Permission problems and malformed input are tool errors.
- **Hide and enforce.** Hiding tools a caller lacks the scope for keeps them out of the model's context; enforcing the scope on every call keeps a client that skips `tools/list` from gaining anything.
- **Limits.** State is in process memory (optionally persisted to one JSON file), so the deployment runs one replica; scaling out needs a shared store for drafts and bookings. The booking line is simulated: seats per pick-up slot, with the nearest free slot within the window offered first.

## Layout

```
src/rehabus_mcp/
  server.py        MCP server: tools, scoping middleware, audit middleware, health and metrics routes
  service.py       drafting, confirming and cancelling, independent of MCP
  guard.py         readback checks and confirmation tokens
  policy.py        roles, scopes, write budget
  booking_line.py  the simulated dispatch line
  observe.py       audit log and metrics
  evals/           scenarios, fault-injection agent, Claude agent, grading
tests/             unit, MCP in-process, HTTP with bearer tokens, eval harness
deploy/k8s.yaml    Deployment, Service, Secret
```

## License

MIT
