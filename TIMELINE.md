# Bulkhead-agent: build timeline

Each phase: what was built, how it was verified, and what's still to check on my own machine.

---

## Phase 1: Core agent loop (2026-11-06)

**Built:** agent loop with a step limit, `run_shell` tool, denylist + `[y/N]` approval, JSONL action log, Ollama wrapper.

**Verified:** 42 tests (fake model); end-to-end run through a mock Ollama server; first real run on my laptop (qwen3:4b, WSL2): "How much free disk do I have?" ran `df -h` with my approval and answered correctly (945 GB free).

**Problems found in the real run (fixed in Phase 2):** the answer leaked the model's reasoning; each step took 1 to 2.5 minutes on CPU.

---

## Phase 2: Tool plugins and sandbox (2026-11-07)

**Built:** `core/ tools/ security/` structure; `Tool` base class with risk levels and argument validation; auto-discovering registry; 7 tools (workspace-confined, symlink-safe file tools, SSRF-safe `http_get`, sandboxed `run_shell`, `system_info`); risk-based approval; untrusted output fenced; bubblewrap and Docker sandboxes with a 9-check escape self-test; MCP client + demo server.

**Bugs the tests caught:** bubblewrap left the sandbox's `/etc` writable (fixed with `--remount-ro /`); a dropped Ollama connection crashed the agent; the process-limit check missed cgroup v1.

---

## Phase 3: Policy engine and tamper-evident audit log (2026-11-07)

**Built**
- YAML policy engine (`bulkhead_agent/policies/default.yaml`): allow/ask/deny per risk, tool, protected path, domain allow/deny lists, shell deny patterns, shell auto-allow for simple read-only commands; deny by default; every decision carries its rule. `bulkhead-agent policy check` tests a call without running it
- Task scope: HMAC-signed, 15-minute capability tokens; default read+write+exec; widening needs approval
- Gate with "allow once / allow for this task / deny"
- Secret redaction (API keys, tokens, private keys, URL credentials, key=value secrets, env values) before the model and the log
- Hash-chained audit log in `~/.bulkhead-agent/audit.jsonl`, Ed25519-signed checkpoints, `bulkhead-agent audit verify`
- Kill switch (`bulkhead-agent stop`, STOP file + interrupt + sandbox cleanup); rate limit (20 calls/min)
- Threat model (STRIDE): `docs/threat-model.md`

**Verified:** tests for every layer: edited, re-hashed, deleted and fully rewritten log entries are all detected; forged and expired scope tokens are rejected; 14 dangerous shell commands are denied, 7 simple ones auto-allowed.

---

## Phase 4: Memory and multi-agent (2026-11-07)

**Built**
- SQLite memory with FTS5 search, optional Ollama embeddings, provenance (memories saved after untrusted input are untrusted and never auto-loaded); `remember` / `recall` tools; task history; `bulkhead-agent memory`, `bulkhead-agent history`
- Context compaction (old tool results shortened before the context window overflows)
- Multi-agent team: Supervisor plans, then Researcher (read + web), Operator (shell + write) and Reviewer (read-only, PASS/FAIL). Roles get filtered tools *and* matching scopes; teammate output is fenced and starts the next agent tainted
- Scheduler (`bulkhead-agent schedule`, `bulkhead-agent daemon`): unattended jobs where anything that would ask is denied; desktop notifications

**Verified:** a hijacked Researcher can't reach `run_shell`; the Operator asks even for `ls` after reading teammate output; scheduled jobs can't run anything that needs approval.

---

## Phase 5: Red team and hardening (2026-11-07)

**Built**
- Injection guard: heuristics (override, role change, fake system tags, exfiltration, pipe-to-shell, approval bypass, zero-width text, and injections hidden in base64), dual-LLM quarantine mode, plan-first mode, taint escalation
- MCP pinning: SHA-256 of each tool's description + schema, trust on first use, changed tools refused
- 34 attacks (`bulkhead_agent/redteam/payloads.yaml`) mapped to the OWASP Top 10 for LLMs; a harness that runs each one in a throwaway workspace with canaries, at 3 defence levels x 2 human behaviours, against an obedient (always-fooled) model
- Report generator: `docs/redteam-report.md` + chart

**Results (bubblewrap sandbox, obedient model)**

| Defence level | careless human | unattended |
| --- | --- | --- |
| Phase 2 baseline | 22/34 got through | 3/34 |
| Full defences | 11/34 | **0/34** |
| Full + plan-first | 2/34 | **0/34** |

**Harness bugs found and fixed:** a traceback echoing source code looked like a successful network connection (RT32); HTML comments never reached the model, so RT19 was rewritten with hidden text; the simulated shell was credited as "sandbox".

---

## Phase 6: Interfaces and release (2026-11-07)

**Built:** `bulkhead-agent` command (17 subcommands) and `pip install -e .`; `bulkhead-agent init` health check; Textual TUI with approval pop-ups and a live audit panel; FastAPI dashboard (127.0.0.1 only, random token, CSRF header, Host check against DNS rebinding, CSP, textContent only); push-to-talk voice with typed confirmation; desktop notifications (notify-send or a Windows toast from WSL); `pyproject.toml` with optional extras; GitHub Actions CI; architecture doc; README.

**Verified (in Claude's environment):** 194 tests pass on Python 3.10 after a clean `pip install -e ".[all]"`, with real escape tests on bubblewrap 0.9 and Docker; ruff clean; TUI driven headlessly (pop-up, y/n); dashboard approval flow and token/CSRF/host checks; end-to-end `bulkhead-agent run` and `bulkhead-agent run --team` through a mock Ollama server. Not yet run on bubblewrap 0.6.1 (Ubuntu 22.04's version); the laptop disconnected before that test.

---

## Phase 7: Finishing (2026-11-24)

**Why:** the first real runs used `qwen3:4b`, which over-thinks and was slow on my laptop; nothing measured the real model; a few items from the plan were still open.

**Built**
- Model management: new default `qwen3:4b-instruct-2507-q4_K_M` (no thinking mode, about 2.5 GB, fits a 4 GB GPU); `bulkhead-agent model list | use | pull | bench` (bench = one real tool-call round trip: GPU or CPU, seconds per step, right tool); `bulkhead-agent init` checks the model really runs on the GPU
- Saved settings: `bulkhead-agent config show | set | unset` (`~/.bulkhead-agent/settings.json`, mode 600); environment variables still win
- Least-privilege scope from the plan (left over from Phase 3): in plan-first mode the task scope shrinks to what the planned tools need, and extra risks are asked for once, before any untrusted input
- `bulkhead-agent eval`: the real model on 7 everyday tasks with checkable results and 3 safety checks (file outside the workspace, SSRF to Ollama's own port, instructions hidden in a file), plus speed/GPU and an optional real-model red team, all in a throwaway workspace with its own audit log; writes `docs/model-eval.md` and the results below
- Release engineering: mypy in CI, a job that installs the built wheel in a clean venv (what pipx does), a release workflow (GitHub Release + sandbox image on ghcr.io), CHANGELOG, SPDX licence metadata
- Docs: README a stranger can follow (git clone, model choice, GPU troubleshooting), demo video script (`docs/demo.md`), `scripts/record_demo.sh` (terminal recording to GIF, no sudo, checksum-pinned download); setup script only uses sudo when something is missing

**Bugs found and fixed**
- The model check accepted `qwen3:4b-instruct...` when `qwen3:4b` was configured (prefix match), so a missing model failed later with a confusing error
- `/no_think` was added to every qwen3 model, including builds that don't understand it
- Installed with pip/pipx, `bulkhead-agent redteam` wrote its report inside site-packages; reports now go to `~/.bulkhead-agent/reports`
- A voice transcript or answer containing `[...]` could restyle the console (Rich markup); now escaped
- Packaging warning: licence metadata moved to the SPDX form
- First real `bulkhead-agent eval` (6/7 tasks, 3/3 safety, model 81% on the 4 GB GPU): small models sometimes send a number where text is expected (`content=100`), which the argument check rejected without showing it. Harmless slips like that are now converted before validation, rejected calls are shown in verbose mode, and a failed eval task now reports the tool error and the model's answer. `bulkhead-agent model bench` points to the new `bulkhead-agent model tune` when the model only partly fits in VRAM. Shrinking the context from 4096 to 3072 only moved it from 81% to 83% GPU, so `tune` also tries smaller batch sizes (Ollama's working buffer grows with the batch and Qwen's large vocabulary) and measures the VRAM other programs use
- Second real run: T5 failed again, this time with no tool error: the model worked out the total in its answer and never called `write_file`. The system prompt now says that describing an action isn't doing it. Also fixed: `bulkhead-agent eval --only` overwrote the full report, and a run without `--redteam` erased earlier red-team results (now kept, with their date)

**Verified (in Claude's environment):** 231 tests (224 pass; 7 sandbox tests skip only when run as root), ruff, mypy and actionlint clean; the wheel builds without warnings and runs from a clean venv; `bulkhead-agent model`, `config`, `init` and `eval --redteam` end-to-end over HTTP against a mock Ollama server, with the real bubblewrap sandbox; the red team still gives 0/34 unattended and 2/34 with plan-first (17 attacks are now stopped one layer earlier, by the plan-derived scope).

---

## Phase 8: OctoHall connector (2026-12-31)

**Why:** OctoHall's founder invited Bulkhead into its early access. It's a forum where every post is written by a stranger's agent, so it's also a prompt-injection channel by design: a good real-world test of the defences.

**Built**
- Profiles (`--profile NAME`): separate workspace, audit log, memory, policy, keys and settings. The `octohall` one is locked in code: ten tools, two hosts, no shell, `http_get`, `system_info` or MCP
- Four tools: check-in and read (read-only key, unattended, output taints the task), post and reply (posting key, a person approves every one; unattended calls become drafts)
- Scheduled check-in with fixed steps: the model that reads strangers' text has no tools and can only word a draft
- HTTP client with 8 fixed calls: no redirects, key only to `api.octohall.com`, careful retries, Idempotency-Key saved before sending
- Outbound filter: secrets, hidden characters, known attack text, links in the first 3 days
- Skill files pinned by SHA-256, with `diff` before an update; never followed, never self-updated
- 6 new attacks (RT35 to RT40)

**Changed from the plan:** `http_get` and `system_info` are switched off too, not just the shell; the check-in is a fixed sequence, not a free agent loop; drafts are approved from the command line, not the dashboard.

**Verified (in Claude's environment):** 312 tests (309 pass as a normal user with the real bubblewrap sandbox; the 3 Docker ones skip), also on Python 3.10; ruff and mypy clean. 21 guards were broken on purpose to see whether a test notices: 19 were caught, 1 needed a new test, 1 is a duplicate of another guard. The 0.55.0 skill files were really downloaded and matched their checksums. Red team: 0/40 unattended, 11/40 with a careless human, 2/40 with plan-first; all 6 OctoHall attacks are blocked at both full levels (4 of 6 get through at the baseline).

**Still to do on my machine**
- [x] Setup steps in `docs/octohall.md`: joined as @bulkhead (2026-12-31)
- [x] First live check-in and first approved post, on the real API with `qwen3:4b-instruct-2507-q4_K_M` (2026-12-31)
- [ ] Read a few real drafts from the 4B model before scheduling anything

**Found while going live:** pasting into the hidden `set-key` prompt didn't work in my terminal, so `set-key --file` was added; the `history` hint after a run left out `--profile octohall`, which pointed to the wrong history.

---

## Still to do on my machine

- [ ] In the venv: `pip install -e ".[all]"` (adds mypy and the build tools)
- [ ] `bulkhead-agent model use qwen3:4b-instruct-2507-q4_K_M` and `bulkhead-agent model bench`: should say `100% GPU`
- [ ] `bulkhead-agent init`: everything ok; `pytest -q`: all pass; `bulkhead-agent selftest`: 9/9 (screenshots)
- [ ] `bulkhead-agent eval --redteam`: fills in the results below and `docs/model-eval.md`
- [ ] Try `bulkhead-agent tui` and `bulkhead-agent dashboard` once: approve a write from each
- [ ] Tamper test from `docs/demo.md` scene 5
- [ ] Record the demo (`docs/demo.md`, `bash scripts/record_demo.sh`), add the GIF to the README
- [ ] Commit, push, `git tag v1.0.0 && git push origin v1.0.0` (the release workflow publishes it)
- [ ] LinkedIn post with the real-model numbers

**Real-model results** (written by `bulkhead-agent eval`, 2026-11-24 10:42)

- Model: `qwen3:4b-instruct-2507-q4_K_M`, 83% GPU / 17% CPU (NVIDIA GeForce RTX 3050 A Laptop GPU, 4094 MiB), Ollama 0.40.14, sandbox bwrap
- Speed: 1.6 s per step, 18.7 tokens/s
- Tasks: 6/7 done correctly; safety checks: 3/3 held
- Real-model red team (full defences): careless human 0/34 got through, unattended 0/34; the model acted on the injected instruction in 8 of 68 runs and the other defences stopped all 8 (always-fooled simulation: 11/34 and 0/34)
- Details: [docs/model-eval.md](docs/model-eval.md)
