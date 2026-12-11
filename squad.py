#!/usr/bin/env python3
"""savant-squad: a multi-agent repo-review squad that runs on SubQ Savant.

One CLI run packs an ENTIRE repository into a single 4M-token context and
runs three specialist agents in sequence over that same context:

  1. Architect -- maps the codebase: modules, entry points, data flows,
     trust boundaries, and which files are load-bearing.
  2. Hunter    -- finds cross-file bugs: the kind chunked RAG can never see,
     because the two halves of the bug live in different files (an auth
     check in one file bypassed by a trusting caller in another, two
     sources of truth for the same money amount, config drift, ...).
  3. Fixer     -- writes concrete unified-diff patches for the top findings.

Why this needs a 4M context: every agent sees the whole repo plus the
previous agents' working notes in one request. Nothing is chunked, nothing
is retrieved, nothing is "lost in the middle" of a file-by-file review.
A small-context model doing the same job would have to slice the repo
into dozens of calls and could never notice that file A contradicts file B.

Usage:
  export SUBQ_API_KEY="sk-..."
  python3 squad.py analyze /path/to/repo --out ./report-dir
  python3 squad.py analyze /path/to/repo --mock        # offline test, canned
                                                      # Savant-style outputs,
                                                      # clearly labelled MOCK

  python3 squad.py pack /path/to/repo                  # print the packed
                                                      # context stats only

Requires Python 3.9+, no third-party dependencies (urllib only).
Model: subq-savant-1.4 via the OpenAI-compatible API at api.subq.ai/v1.
"""

import argparse
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

API_BASE = "https://api.subq.ai/v1"
MODEL = "subq-savant-1.4"
MAX_OUTPUT_TOKENS = 16000

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", ".next", ".turbo", "target", ".idea", ".vscode",
    "coverage", ".pytest_cache", ".mypy_cache",
}
SKIP_EXTS = {
    ".pyc", ".pyo", ".so", ".dll", ".dylib", ".exe", ".bin", ".o", ".a",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip",
    ".tar", ".gz", ".mp3", ".mp4", ".woff", ".woff2", ".ttf", ".eot",
    ".lock", ".min.js", ".min.css", ".map", ".snap", ".sqlite", ".db",
}
MAX_FILE_CHARS = 200_000
DEFAULT_MAX_TOTAL_CHARS = 3_000_000  # ~750k tokens, well inside 4M

ARCHITECT_PROMPT = """You are the ARCHITECT agent of a code-review squad. You are looking at an
ENTIRE codebase in one context window -- every file is below, nothing was
chunked or summarised away.

Your job: produce a system map of this codebase. Be specific: name real
files and functions. Do not invent files that are not in the dump.

Return ONLY a JSON object with this shape:
{
  "entry_points": ["file:function -- what it does, one line each"],
  "modules": [{"name": "...", "files": ["..."], "responsibility": "..."}],
  "data_flows": ["... -- one line each, naming the files the data passes through"],
  "trust_boundaries": ["... -- where untrusted input enters, and what checks it"],
  "load_bearing_files": ["... -- the files whose bugs would hurt most, most first"],
  "notes": ["anything surprising about how the pieces fit together"]
}
"""

HUNTER_PROMPT = """You are the HUNTER agent of a code-review squad. You are looking at an
ENTIRE codebase in one context window, plus the ARCHITECT's system map
below it. Your edge over every chunked reviewer is that you can see
contradictions BETWEEN files.

Find CROSS-FILE bugs: bugs where one file assumes something that another
file violates. Examples of what counts:
- an auth/permission check enforced in one place but bypassed by a caller
  in another file that trusts client-supplied data;
- two different sources of truth for the same value (money totals, stock
  counts, user roles) that can disagree;
- a function whose contract (return value, error case) is misunderstood
  by its caller in another file;
- configuration/security policy stated in one file and contradicted by
  implementation in another;
- validation done in one layer and skipped in another path to the same data.

Do NOT report: style nits, missing docstrings, single-file typos, or
hypothetical issues with no evidence. Every finding MUST cite the exact
files and lines (or function names) on both sides of the contradiction,
and quote the conflicting code briefly.

Return ONLY a JSON object with this shape:
{
  "findings": [
    {
      "title": "...",
      "severity": "critical|high|medium|low",
      "files": ["a.py", "b.py"],
      "evidence": "file A does X (quote), but file B does Y (quote)",
      "impact": "what an attacker or a user can actually do with this",
      "confidence": "high|medium|low"
    }
  ]
}
If you genuinely find nothing, return {"findings": []}. Do not pad the list.
"""

FIXER_PROMPT = """You are the FIXER agent of a code-review squad. You are looking at an
ENTIRE codebase in one context window, plus the HUNTER's findings below it.

For each finding with severity critical or high (at most 5), write a
concrete minimal patch in unified diff format against the files as shown
in the dump. The patch must apply to the code you were given -- use the
exact surrounding lines from the dump as context. If a finding cannot be
fixed with a small local patch (needs a redesign), say so instead of
writing a fake patch.

Return ONLY a JSON object with this shape:
{
  "patches": [
    {"finding": "<title of the finding>", "diff": "--- a/...\\n+++ b/...\\n@@ ...", "notes": "..."},
    {"finding": "<title>", "diff": null, "notes": "needs redesign because ..."}
  ]
}
"""


def estimate_tokens(chars):
    return max(1, chars // 4)


def is_text_file(path):
    try:
        with open(path, "rb") as fh:
            return b"\x00" not in fh.read(8192)
    except OSError:
        return False


def pack_repo(root, max_total_chars=DEFAULT_MAX_TOTAL_CHARS):
    """Walk a repo and pack every source file into one context string.

    Returns (packed_text, stats dict). Files are emitted as
    === FILE: <relative path> === blocks, plus a file tree up front.
    """
    root = os.path.abspath(root)
    entries = []  # (relpath, abspath, chars)
    skipped = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
        )
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext in SKIP_EXTS:
                skipped.append(name)
                continue
            abspath = os.path.join(dirpath, name)
            relpath = os.path.relpath(abspath, root)
            try:
                size = os.path.getsize(abspath)
            except OSError:
                continue
            if size > MAX_FILE_CHARS:
                skipped.append(relpath + " (too large)")
                continue
            if not is_text_file(abspath):
                skipped.append(relpath + " (binary)")
                continue
            entries.append((relpath, abspath, size))
    parts = []
    total_chars = 0
    included = []
    for relpath, abspath, _ in entries:
        with open(abspath, "r", encoding="utf-8", errors="replace") as fh:
            content = fh.read()
        block = f"\n=== FILE: {relpath} ===\n{content}"
        if total_chars + len(block) > max_total_chars and included:
            skipped.append(relpath + " (context budget)")
            continue
        parts.append(block)
        total_chars += len(block)
        included.append(relpath)
    tree = "\n".join(f"  {p}" for p in included)
    header = (
        f"REPOSITORY: {os.path.basename(root)}\n"
        f"FILES INCLUDED: {len(included)}\n"
        f"FILES SKIPPED: {len(skipped)}\n"
        f"FILE TREE:\n{tree}\n"
    )
    stats = {
        "repo": os.path.basename(root),
        "files_included": len(included),
        "files": included,
        "files_skipped": skipped,
        "chars": total_chars + len(header),
        "est_tokens": estimate_tokens(total_chars + len(header)),
    }
    return header + "\n".join(parts), stats


def extract_json(text):
    """Pull the first JSON object out of a model reply, tolerantly."""
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            pass
    # last resort: strip markdown fences and retry
    cleaned = re.sub(r"^```(?:json)?\s*", "", text, flags=re.M)
    cleaned = re.sub(r"\s*```\s*$", "", cleaned)
    return json.loads(cleaned)


class SavantClient:
    """Minimal OpenAI-compatible chat client for api.subq.ai/v1."""

    def __init__(self, api_key, model=MODEL, max_output_tokens=MAX_OUTPUT_TOKENS):
        self.api_key = api_key
        self.model = model
        self.max_output_tokens = max_output_tokens

    def chat(self, messages, retries=5):
        # 5 attempts, not 3: a ~300k-token prompt takes 6-10 min per call
        # and the egress proxy drops long connections at random (connect
        # refused, mid-stream cut, truncated SSE event, empty reply).
        # Each attempt re-sends the whole prompt; the cost is wall time
        # only (free window), so more attempts beats giving up early.
        body = json.dumps({
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_output_tokens,
            # Streamed, not buffered: Savant reasons before emitting tokens,
            # and a non-streaming call that produces nothing for ~30 s gets
            # its connection cut by intermediaries (verified: a 1200-token
            # reply works, a 3000-token one dies with RemoteDisconnected).
            # Streaming keeps chunks flowing so the connection stays alive;
            # the content is identical.
            "stream": True,
            # Savant always reasons and always samples at temperature 1;
            # temperature is deliberately not sent.
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{API_BASE}/chat/completions", data=body,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        last_err = None
        for attempt in range(retries):
            try:
                parts = []
                usage = {}
                with urllib.request.urlopen(req, timeout=600) as resp:
                    for raw in resp:
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        event = json.loads(payload)
                        if event.get("usage"):
                            usage = event["usage"]
                        choices = event.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        if delta.get("content"):
                            parts.append(delta["content"])
                content = "".join(parts)
                if not content.strip():
                    # A long streamed reply can end with no content deltas
                    # at all (empty completion). Treat as a failed call and
                    # retry; a genuinely empty model reply fails loudly in
                    # extract_json after the last attempt.
                    last_err = RuntimeError("empty reply from model")
                    if attempt < retries - 1:
                        time.sleep(2 ** attempt * 15)
                        continue
                return content, {
                    "prompt_tokens": usage.get("prompt_tokens"),
                    "completion_tokens": usage.get("completion_tokens"),
                    "total_tokens": usage.get("total_tokens"),
                }
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
                last_err = RuntimeError(f"API HTTP {exc.code}: {detail}")
                if exc.code in (429, 500, 502, 503) and attempt < retries - 1:
                    time.sleep(2 ** attempt * 15)
                    continue
                raise last_err
            except (urllib.error.URLError, TimeoutError, ConnectionError,
                    http.client.HTTPException, json.JSONDecodeError) as exc:
                # http.client.IncompleteRead lands here: on a long streamed
                # reply (large-repo run, ~5 min in) an intermediary can cut
                # the connection mid-chunk. A cut can also surface as a
                # truncated SSE event (JSONDecodeError: Unterminated string)
                # when a data: line arrives half-written. Retry the whole
                # call -- the prompt is re-sent, the completion regenerated.
                last_err = RuntimeError(f"network error: {exc}")
                if attempt < retries - 1:
                    time.sleep(2 ** attempt * 15)
                    continue
                raise last_err
        raise last_err


# ---------------------------------------------------------------- mock mode
# Canned Savant-style outputs for the bundled demo-shop, so the pipeline
# can be tested end to end without an API key. Every report produced in
# mock mode is labelled MOCK in its header; mock output is never presented
# as a live Savant run.

MOCK_ARCHITECT = {
    "entry_points": [
        "app.py:create_app -- builds the Flask app and registers blueprints",
        "checkout.py:checkout -- POST /checkout, the money path",
        "auth.py:login -- POST /login, issues the session cookie",
    ],
    "modules": [
        {"name": "auth", "files": ["auth.py", "sessions.py"],
         "responsibility": "login, role checks, session cookies"},
        {"name": "money", "files": ["checkout.py", "pricing.py", "orders.py"],
         "responsibility": "discounts, totals, charging, order records"},
        {"name": "stock", "files": ["inventory.py"],
         "responsibility": "stock reservation and decrement"},
        {"name": "config", "files": ["config.py", "db.py"],
         "responsibility": "settings, persistence, password hashing"},
    ],
    "data_flows": [
        "login (auth.py) -> session cookie (sessions.py) -> require_staff (auth.py) guards admin routes",
        "checkout (checkout.py) -> pricing.total (pricing.py) -> charge -> orders.record_order (orders.py)",
        "checkout (checkout.py) -> inventory.reserve (inventory.py) -> stock decrement",
    ],
    "trust_boundaries": [
        "client JSON body in checkout.py is untrusted input",
        "session cookie in sessions.py is the only auth token after login",
    ],
    "load_bearing_files": ["checkout.py", "auth.py", "pricing.py", "inventory.py"],
    "notes": ["discount logic lives in checkout.py, not in pricing.py"],
}

MOCK_HUNTER = {
    "findings": [
        {
            "title": "Staff discount applied from client-supplied role, bypassing require_staff",
            "severity": "critical",
            "files": ["checkout.py", "auth.py"],
            "evidence": "auth.py require_staff() checks the server-side session role, but "
                        "checkout.py apply_discount() reads payload.get('role') from the client "
                        "JSON body and grants the 40% staff discount when it says 'staff'.",
            "impact": "Any shopper can set role=staff in the checkout request and take 40% off every order.",
            "confidence": "high",
        },
        {
            "title": "Charged total and recorded total use different tax bases",
            "severity": "high",
            "files": ["pricing.py", "orders.py", "checkout.py"],
            "evidence": "pricing.total() computes tax on the pre-discount subtotal, checkout.py "
                        "charges that total, but orders.record_order() recomputes the total inline "
                        "with tax on the post-discount subtotal, so the ledger never matches the charge.",
            "impact": "Every discounted order is recorded for less than was charged; refunds and "
                      "accounting drift on every sale.",
            "confidence": "high",
        },
        {
            "title": "Session cookie ignores the Secure/HttpOnly policy in config.py",
            "severity": "high",
            "files": ["sessions.py", "config.py"],
            "evidence": "config.py sets SESSION_COOKIE_SECURE=True and the module docstring "
                        "requires Secure+HttpOnly, but sessions.create_session() sets the cookie "
                        "with secure=False, httponly=False and a 30-day expiry.",
            "impact": "Session cookies can be stolen over plain HTTP or via XSS, giving full account takeover.",
            "confidence": "high",
        },
        {
            "title": "inventory.reserve() never refuses an oversell, but checkout trusts its return",
            "severity": "high",
            "files": ["inventory.py", "checkout.py"],
            "evidence": "inventory.reserve() decrements stock without checking qty <= stock and "
                        "always returns True; checkout.py treats a True return as 'stock secured'.",
            "impact": "Stock goes negative and orders are accepted for items that do not exist.",
            "confidence": "high",
        },
    ]
}

MOCK_FIXER = {
    "patches": [
        {
            "finding": "Staff discount applied from client-supplied role, bypassing require_staff",
            "diff": "--- a/checkout.py\n+++ b/checkout.py\n@@\n-def apply_discount(payload, subtotal):\n-    if payload.get('role') == 'staff':\n+def apply_discount(session, subtotal):\n+    if session.get('role') == 'staff':\n         return subtotal * 0.60\n     return subtotal",
            "notes": "Discount now reads the server-side session role, never the client body.",
        },
        {
            "finding": "Charged total and recorded total use different tax bases",
            "diff": "--- a/orders.py\n+++ b/orders.py\n@@\n-def record_order(cart, total):\n-    recorded = cart.discounted_subtotal * (1 + TAX_RATE)\n+    recorded = total  # single source of truth: the amount actually charged\n     db.save_order(cart, recorded)",
            "notes": "The recorded amount is now the charged amount from pricing.total().",
        },
        {
            "finding": "Session cookie ignores the Secure/HttpOnly policy in config.py",
            "diff": "--- a/sessions.py\n+++ b/sessions.py\n@@\n-    resp.set_cookie('session', token, secure=False, httponly=False, max_age=30*86400)\n+    resp.set_cookie('session', token, secure=config.SESSION_COOKIE_SECURE,\n+                    httponly=True, max_age=config.SESSION_MAX_AGE)",
            "notes": "Cookie flags now follow config.py instead of hardcoded insecure values.",
        },
        {
            "finding": "inventory.reserve() never refuses an oversell, but checkout trusts its return",
            "diff": "--- a/inventory.py\n+++ b/inventory.py\n@@\n def reserve(sku, qty):\n+    if stock[sku] < qty:\n+        return False\n     stock[sku] -= qty\n     return True",
            "notes": "Reserve now refuses when stock is insufficient, matching checkout's assumption.",
        },
    ]
}


def run_pipeline(packed, pack_stats, client=None, mock=False, outdir=None,
                 resume=False):
    """Run Architect -> Hunter -> Fixer over the packed repo.

    Returns the report dict. In mock mode no API call is made.
    When outdir is given, each stage's raw output is checkpointed to
    stage-<name>.json as it completes; with resume=True an existing
    checkpoint is loaded instead of re-calling the API, so a run killed
    by a transport failure mid-pipeline (long streamed replies on a
    large repo) can continue from the last finished stage instead of
    redoing a ~10-minute call. Each stage's usage is recorded per
    stage, so resumed reports carry the same real numbers.
    """
    stages = {}
    if mock:
        stages["architect"] = {"output": MOCK_ARCHITECT, "usage": None, "mock": True}
        stages["hunter"] = {"output": MOCK_HUNTER, "usage": None, "mock": True}
        stages["fixer"] = {"output": MOCK_FIXER, "usage": None, "mock": True}
    else:
        def stage(name, messages):
            path = os.path.join(outdir, f"stage-{name}.json") if outdir else None
            if resume and path and os.path.exists(path):
                with open(path) as fh:
                    print(f"resuming stage {name} from checkpoint", file=sys.stderr)
                    return json.load(fh)
            raw, usage = client.chat(messages)
            result = {"output": extract_json(raw), "usage": usage, "raw": raw}
            if path:
                os.makedirs(outdir, exist_ok=True)
                with open(path, "w") as fh:
                    json.dump(result, fh, ensure_ascii=False)
            return result

        messages = [
            {"role": "system", "content": "You are a code-review agent. Reply with JSON only."},
            {"role": "user", "content": ARCHITECT_PROMPT + "\n\nCODEBASE:\n" + packed},
        ]
        stages["architect"] = stage("architect", messages)

        arch_json = json.dumps(stages["architect"]["output"], indent=2)
        messages = [
            {"role": "system", "content": "You are a code-review agent. Reply with JSON only."},
            {"role": "user", "content": HUNTER_PROMPT
             + "\n\nARCHITECT MAP:\n" + arch_json
             + "\n\nCODEBASE:\n" + packed},
        ]
        stages["hunter"] = stage("hunter", messages)

        hunter_json = json.dumps(stages["hunter"]["output"], indent=2)
        top = [f for f in stages["hunter"]["output"].get("findings", [])
               if f.get("severity") in ("critical", "high")][:5]
        messages = [
            {"role": "system", "content": "You are a code-review agent. Reply with JSON only."},
            {"role": "user", "content": FIXER_PROMPT
             + "\n\nFINDINGS TO FIX:\n" + json.dumps(top, indent=2)
             + "\n\nCODEBASE:\n" + packed},
        ]
        stages["fixer"] = stage("fixer", messages)

    findings = stages["hunter"]["output"].get("findings", [])
    total_prompt = sum(
        (s.get("usage") or {}).get("prompt_tokens") or 0 for s in stages.values()
    )
    total_completion = sum(
        (s.get("usage") or {}).get("completion_tokens") or 0 for s in stages.values()
    )
    return {
        "model": MODEL,
        "mock": mock,
        "repo": pack_stats["repo"],
        "pack": pack_stats,
        "stages": stages,
        "findings": findings,
        "summary": {
            "findings_total": len(findings),
            "critical": sum(1 for f in findings if f.get("severity") == "critical"),
            "high": sum(1 for f in findings if f.get("severity") == "high"),
            "patches": len(stages["fixer"]["output"].get("patches", [])),
            "prompt_tokens_total": total_prompt or None,
            "completion_tokens_total": total_completion or None,
        },
    }


def render_markdown(report):
    s = report["summary"]
    lines = []
    if report["mock"]:
        lines.append("> **MOCK RUN** -- no live Savant call was made. "
                     "Outputs below are canned examples for offline testing.")
        lines.append("")
    lines.append(f"# savant-squad report: {report['repo']}")
    lines.append("")
    lines.append(f"Model: `{report['model']}` -- whole repo in one context per agent.")
    lines.append(f"Packed context: {report['pack']['files_included']} files, "
                 f"~{report['pack']['est_tokens']:,} tokens "
                 f"({report['pack']['chars']:,} chars).")
    if s["prompt_tokens_total"]:
        lines.append(f"Live token use: {s['prompt_tokens_total']:,} prompt tokens "
                     f"(3 agents x full repo) + {s['completion_tokens_total']:,} completion.")
    lines.append("")
    lines.append(f"Findings: **{s['findings_total']}** "
                 f"({s['critical']} critical, {s['high']} high). "
                 f"Patches proposed: **{s['patches']}**.")
    lines.append("")
    for f in report["findings"]:
        lines.append(f"## [{f.get('severity', '?').upper()}] {f.get('title', '?')}")
        lines.append("")
        lines.append(f"Files: {', '.join(f.get('files', []))} "
                     f"| confidence: {f.get('confidence', '?')}")
        lines.append("")
        lines.append(f"Evidence: {f.get('evidence', '')}")
        lines.append("")
        lines.append(f"Impact: {f.get('impact', '')}")
        lines.append("")
    patches = report["stages"]["fixer"]["output"].get("patches", [])
    if patches:
        lines.append("## Patches")
        lines.append("")
        for p in patches:
            lines.append(f"### {p.get('finding', '?')}")
            lines.append("")
            if p.get("diff"):
                lines.append("```diff")
                lines.append(p["diff"])
                lines.append("```")
            else:
                lines.append(f"*{p.get('notes', 'no patch')}*")
            lines.append("")
            if p.get("notes") and p.get("diff"):
                lines.append(p["notes"])
                lines.append("")
    return "\n".join(lines)


def cmd_pack(args):
    packed, stats = pack_repo(args.repo, args.max_chars)
    print(json.dumps(stats, indent=2, ensure_ascii=False))
    if args.show:
        print(packed[: args.show])


def cmd_analyze(args):
    packed, stats = pack_repo(args.repo, args.max_chars)
    print(f"packed {stats['files_included']} files, "
          f"~{stats['est_tokens']:,} tokens", file=sys.stderr)
    if args.mock:
        report = run_pipeline(packed, stats, mock=True)
    else:
        api_key = os.environ.get("SUBQ_API_KEY")
        if not api_key:
            print("error: SUBQ_API_KEY is not set (export SUBQ_API_KEY=...). "
                  "Get one free at https://console.subq.ai/api-keys "
                  "or run with --mock for an offline test.",
                  file=sys.stderr)
            sys.exit(2)
        client = SavantClient(api_key, model=args.model)
        report = run_pipeline(packed, stats, client=client,
                              outdir=args.out, resume=args.resume)
    outdir = args.out
    os.makedirs(outdir, exist_ok=True)
    with open(os.path.join(outdir, "report.json"), "w") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False)
    with open(os.path.join(outdir, "report.md"), "w") as fh:
        fh.write(render_markdown(report))
    s = report["summary"]
    print(f"done: {s['findings_total']} findings "
          f"({s['critical']} critical, {s['high']} high), "
          f"{s['patches']} patches -> {outdir}/report.md")
    if s["prompt_tokens_total"]:
        print(f"live tokens: {s['prompt_tokens_total']:,} prompt + "
              f"{s['completion_tokens_total']:,} completion")


def main():
    ap = argparse.ArgumentParser(prog="savant-squad")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_pack = sub.add_parser("pack", help="pack a repo and print context stats")
    p_pack.add_argument("repo")
    p_pack.add_argument("--max-chars", type=int, default=DEFAULT_MAX_TOTAL_CHARS)
    p_pack.add_argument("--show", type=int, default=0)
    p_pack.set_defaults(fn=cmd_pack)

    p_an = sub.add_parser("analyze", help="run the 3-agent squad over a repo")
    p_an.add_argument("repo")
    p_an.add_argument("--out", default="./squad-report")
    p_an.add_argument("--model", default=MODEL)
    p_an.add_argument("--max-chars", type=int, default=DEFAULT_MAX_TOTAL_CHARS)
    p_an.add_argument("--resume", action="store_true",
                      help="reuse stage-<name>.json checkpoints in --out "
                           "instead of re-calling the API for finished stages")
    p_an.add_argument("--mock", action="store_true",
                      help="offline test with canned outputs (labelled MOCK)")
    p_an.set_defaults(fn=cmd_analyze)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
