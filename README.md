# savant-squad

A multi-agent repo-review squad that runs on **SubQ Savant** — built for the
[Contextmaxxing Competition](https://subq.ai/contextmax) (Best Agent Workflow).

## The idea

Most code review tools slice a repo into chunks and retrieve a few files per
question. That can never catch the bugs that matter most in real codebases:
the ones where **file A assumes something file B violates** — an auth check
in one file bypassed by a trusting caller in another, two sources of truth
for the same money amount, a config policy contradicted by its implementation.

`savant-squad` does the opposite. One CLI run packs the **entire repo into a
single 4M-token context** and runs three specialist agents over that same
context, in sequence:

1. **Architect** — maps the codebase: entry points, modules, data flows,
   trust boundaries, load-bearing files.
2. **Hunter** — finds cross-file bugs, with evidence quoted from both sides
   of each contradiction. No style nits, no padding.
3. **Fixer** — writes concrete unified-diff patches for the top findings.

Every agent sees the whole repo plus the previous agents' notes. Nothing is
chunked, nothing is retrieved. A small-context model doing the same job would
need dozens of calls and could never notice that file A contradicts file B —
that is the whole point, and the reason this only works on a 4M window.

## How Savant is used

- Model: `subq-savant-1.4` via the OpenAI-compatible API at
  `https://api.subq.ai/v1/chat/completions` (Chat Completions, JSON replies).
- Three calls per run, each carrying the **full packed repo** in context
  (prompt tokens are reported in `report.json`, so the long-context use is
  auditable — on a real repo the same context is sent three times).
- No other model is involved. Savant does all the long-context work.
- Zero third-party dependencies: Python 3.9+ stdlib only.

## Quickstart

```bash
export SUBQ_API_KEY="sk-..."   # free at https://console.subq.ai/api-keys
python3 squad.py analyze /path/to/your/repo --out ./squad-report
cat squad-report/report.md
```

Check what will be sent first (no API call):

```bash
python3 squad.py pack /path/to/your/repo
```

Offline test (no key needed — canned outputs, clearly labelled MOCK):

```bash
python3 squad.py analyze demo-shop --mock --out examples/mock-run
```

## Demo: the seeded shop

`demo-shop/` is a tiny store API (auth, sessions, checkout, pricing, orders,
inventory) with seeded cross-file issues — the kind that only show up when
two files are read together. Run the squad on it:

```bash
export SUBQ_API_KEY="sk-..."
python3 squad.py analyze demo-shop --out ./demo-report
```

What the squad finds on it — live Savant run in `examples/live-run/`
(`report.md` + `report.json`, model `subq-savant-1.4`):
**7 findings (1 critical, 4 high, 2 medium), 5 patches.**
Recorded token use: 7,337 prompt + 25,486 completion (Hunter + Fixer
stages; the Architect stage's usage was not returned in its stream, so the
true total is somewhat higher). All 4 seeded bugs found, plus 3 more the
seed list did not anticipate:

- **CRITICAL — staff discount from a client-supplied role.** `auth.py`
  enforces staff-only via the server-side session, but `checkout.py`
  grants the 40% staff discount when the *request body* says
  `role: staff`. Any shopper gets 40% off.
- **HIGH — charged total vs recorded total disagree.** `pricing.total()`
  taxes the pre-discount subtotal; `orders.record_order()` recomputes the
  total inline with tax on the post-discount subtotal. The ledger never
  matches the charge.
- **HIGH — session cookie ignores the security policy.** `config.py`
  requires Secure + HttpOnly, 12h max; `sessions.py` sets the cookie with
  `secure=False, httponly=False`, 30-day expiry.
- **HIGH — `inventory.reserve()` never refuses an oversell** but checkout
  treats its `True` return as "stock secured". Stock goes negative.
- **CRITICAL (extra, not seeded) — unsigned JSON session cookie lets
  clients forge the staff role.** `sessions.py` stores `json.dumps(data)`
  in the cookie with no signature; `require_staff()` trusts
  `sess.get("role")`. A client can send `role: staff` in a cookie and
  reach admin routes.
- **HIGH (extra, not seeded) — cart price and quantity are
  client-controlled** and consumed directly by pricing and inventory.
- **MEDIUM (extra, not seeded) — refund endpoint returns success while
  the refund is a no-op.**

Each finding ships with a unified-diff patch in the report. (The mock run
in `examples/mock-run/` finds the same 4 seeded bugs with canned outputs,
clearly labelled MOCK — the live run above is the real Savant result.)

## Large-repo runs: the long-context proof

The demo-shop live run proves the pipeline end to end, but its prompt is
only ~7k tokens — it does not prove the 4M-context story. So the squad
was run against real public repos, the **whole repo in one context per
call** (no chunking, no retrieval):

- **Flask** (pallets/flask, BSD-3-Clause) — 211 files, 1,172,622 chars,
  ~293k estimated tokens, entire repo packed. Architect stage, live Savant
  call: **291,340 prompt tokens** + 14,485 completion; produced a real
  system map (12 modules, 10 entry points; load-bearing files
  `src/flask/app.py`, `ctx.py`, `sansio/app.py`, `sessions.py`,
  `globals.py`). Checkpoint: `examples/large-repo-run/stage-architect.json`.
- **httpx** (encode/httpx, BSD) — 103 files, ~194k estimated tokens,
  entire repo packed. Architect stage, live: **197,742 prompt tokens** +
  11,454 completion (9 modules, 13 entry points).
  Checkpoint: `examples/large-repo-run-httpx/stage-architect.json`.
- A 48-file / ~100k-token slice of httpx was also run: Architect live
  98,605 prompt tokens. Checkpoint:
  `examples/large-repo-run-httpx-100k/stage-architect.json`.

**Honest limit — the Hunter stage on a large repo is currently blocked,
and this is stated here rather than hidden.** Across 20+ attempts
(Flask, httpx full, httpx 100k slice) the Hunter call never returned
findings. A timed probe of one Hunter call (httpx 100k slice) shows why:
the model streams ~3,400 `reasoning` deltas for ~114 seconds and then
ends the stream with **zero content tokens** — it reasons and never
answers. Long streamed calls on this network path also break at random
(mid-stream cut, truncated SSE event, proxy refusing the tunnel), so the
client now retries those (5 attempts, longer backoff) and checkpoints
each finished stage (`--resume`) instead of redoing a ~10-minute call.
The full-pipeline evidence therefore remains the demo-shop live run
(7 findings); the large-repo evidence above is Architect-only, and the
Hunter-on-large-repo gap is open work, not a claimed result.

## Why this wins on the judging criteria

- **Use of long context** — the product *is* the long context: whole-repo
  packing, three agents sharing it, cross-file contradictions as the
  primary output. On a 128k model this tool cannot exist in this form.
  Proven on real repos: 291k prompt tokens in one call on Flask, 198k on
  httpx — see the large-repo runs above.
- **Technical execution** — single file, stdlib only, runs anywhere;
  token usage and raw stage outputs are saved for audit.
- **Usefulness** — every team with a repo has cross-file bugs; this finds
  the class of bug that RAG review tools structurally miss.
- **Originality** — a squad that argues with itself across one shared
  4M-token view of the code, instead of a chatbot wrapped around retrieval.

## Repo layout

- `squad.py` — the whole tool (packer + 3 agents + report renderer)
- `demo-shop/` — seeded buggy sample app for the demo
- `examples/mock-run/` — offline mock report (labelled MOCK)
- `examples/live-run/` — report from a real Savant run on `demo-shop`
- `examples/large-repo-run/` — Flask Architect checkpoint (291,340 prompt tokens)
- `examples/large-repo-run-httpx/` — httpx Architect checkpoint (197,742 prompt tokens)
- `examples/large-repo-run-httpx-100k/` — httpx 100k-token slice Architect checkpoint

## Contest entry

Built with SubQ Savant for the Contextmaxxing Competition — Best Agent
Workflow. Entry by **souzool**.
