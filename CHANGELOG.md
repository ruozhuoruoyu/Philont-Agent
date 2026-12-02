# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed (2026-12-02 — skill recall saw only the preamble of long messages)

- **The aux skill selector now sees the end of a long message, where the ask usually is.** It read
  `query.slice(0, 1200)`; on AppWorld the instruction starts at char 2129, so every task in a slice got
  the same skills (exp 137) — task-blind recall, which exp 103/112 measured as harmful. Messages up to
  2400 chars go in whole; longer ones keep the first 600 and the last 1800 (`taskViewForSelector`).

### Fixed (2026-12-02 — LLM call timeout sized for the real output ceiling)

- **The per-call LLM timeout now uses the same `PHILONT_LLM_MAX_TOKENS` as the request.** The adapter
  defaulted to 16000 tokens (cap 65536) while the timeout parsed the env separately with default 4096
  (cap 32768): with the env unset the timeout (439.6 s) covered a quarter of the ceiling sent, and values
  above 32768 fell back to 4096 in the timeout only. One parser now (`configuredMaxOutputTokens`,
  `server/src/providers/base.ts`). Behaviour change: with the env unset the default per-call timeout goes
  from 439.6 s to the 900 s clamp; calls inside a turn are still bounded by the turn's remaining time, and
  the endpoint circuit breaker still fails fast on a dead endpoint. Set `PHILONT_LLM_CALL_TIMEOUT_MS` or
  `PHILONT_LLM_TOKEN_RATE_MS_PER_TOKEN` to tune it.

### Added (2026-10-10 — onboarding)

- **One-line install for macOS and Linux** (`website/install.sh`, served at
  `https://philont.ai/install.sh`): the counterpart of `install.ps1`. Downloads a pinned,
  checksum-verified portable Node.js (no sudo, no version manager), the source for a ref (default
  `main`) or a local checkout (`--source-dir`, used by CI), builds with `scripts/build-all.sh`, writes
  a stable `philont` launcher command and starts the setup page. A previous install is moved aside and
  restored if the build fails. CI exercises it from an empty user environment on Linux and drives the
  real Web UI through the installed copy, as the Windows job does. Measured on a warm npm cache: clean
  clone → built in 24 s; launcher ready in 2 s; agent answering in 1 s after the key is saved.
- DEPLOYMENT.md's "tested on Windows only" warning was stale: Linux and macOS have been built and
  booted in CI on every push for a while. It now says what CI covers and what it does not.

### Added (2026-10-09 — learning admission, after RRSI)
- **Learning admission** (`learning_admission.ts`, `PHILONT_LEARNING_ADMISSION=off|observe|gate`, default observe): RRSI's selection side (arXiv 2609.24972) on the truth signals the conversation now has. The skills, playbooks and routing rules a turn's prompt carried are credited with the owner's verdict on the reply or a headless acceptance check's first result (`creditTurnTruth`; schema v53 `memory_skills.truth_pass/truth_fail`). An artifact shown ≥ 8 times with no positive signal and a negative one — or ≥ 20 times with no signal — is unproven; `gate` keeps it out of the prompt except through one rotating exploration slot, `observe` only counts (`admission.*.would_hide`). Nothing is deleted; the maturity ladder, disuse retirement and routing decay are unchanged.
- **Leakage critic** (`artifact_leakage.ts`, `PHILONT_LEARN_LEAKAGE_CHECK`, default on): a new skill that repeats the session's task-specific literals (paths, ids, emails, quoted names, long numbers) is skipped and counted (`reflector.leaky_skipped`); a distilled acceptance convention is skipped unless the literal is the one the failing check demands.

### Fixed (2026-10-09 — a day's production log on glm5.3-flash-b30t)

- **GLM thinking was never on the wire.** `glm*` resolved to the empty OpenAI-compat profile, so the
  endpoint's default-on thinking ran until `max_tokens` on every call — 31 "thinking consumed the whole
  16000-token budget" retries in one day, one of them 32000 thinking tokens on a 61-token prompt — and
  "retrying at effort=low" changed nothing. New `GlmProfile` (`server/src/providers/glm.ts`): the
  toggle is pinned on both wire formats, `effort=low` is thinking OFF (GLM has no effort knob), high/max
  raise `max_tokens` to `PHILONT_LLM_REASONING_MAX_TOKENS`; the adapter's thinking-only retry goes
  straight to thinking off on a profile without an effort knob (`supportsEffort`).
- **The aux ladder never turned thinking off for GLM.** Every aux call walked 256 → 512 → 1024 and threw
  with `content_chars=0, reasoning_chars=4315`: the ladder only disabled thinking when the reasoning
  was *invisible*. A reply with no content and a visible reasoning block (`thinkingStarved`) now takes
  the same path — thinking off at the same budget, then the decisive budget — and `glm` is on the
  aux thinking-off list from the first call. This is what made the skill-relevance selector fail on
  nearly every turn and the idle consolidator time out.
- **A reply the output limit cut was shipped as a finished one.** The text path dropped
  `stop_reason`. Both adapters now ask the model once to continue from where it stopped and join the
  halves (`joinContinuation` drops a restarted last line); a reply still cut after that ends with
  `TRUNCATION_MARKER`, and `LLMResponse` carries `stopReason` / `truncated`.
  `PHILONT_LLM_CONTINUE_ON_CAP=0` disables the extra request.
- **Owner-facing text was cut mid-sentence with no marker**: the WeChat progress relay (`slice(0, 900)`
  — four deliberation reports in one day), the auto-advance milestone template (claims at 120 chars,
  next step at 160, the end-of-session summary at 600). `clipAtBoundary` (`server/src/text_clip.ts`)
  cuts at a sentence/line boundary and appends a marker; deep_explore hands metered channels a
  `renderReportDigest` of the full report (the web-ui bubble keeps the whole text).
- **Deliberate reviewers refuted for lack of access, not on the merits.** They lost the web on
  2026-06-29 and were told to judge "against the cited evidence" — but only got the prover's argument
  text; the fetched pages lived in tool outputs nobody handed over (node 59c1bd57: refused three
  times in forty minutes, every refusal "本会话事实库/笔记中无 HAT、GEM 原文…"). Each round now records
  its retrievals (`withEvidenceCapture`: webFetch / webSearch / readFile, 40 entries, 2400 chars each);
  the skeptic prompt carries the excerpts the argument cites first (`renderRetrievedEvidence`). A
  reviewer may answer `VERDICT: UNVERIFIABLE`: an abstention, not a refutation; when *nobody* could
  reach the evidence the finding stays open with that objection instead of passing fail-open.
- **A deliberate session had no compute tool while the checkable-object tooth demanded a machine
  check.** The model went to api.mathjs.org, a wolframalpha DEMO appid, bing, duckduckgo, brave,
  google, symbolab and searx to evaluate `max(2,−5,3)` and `σ(4)` — fifteen minutes of fetches.
  `pariGp` and `magnitude` are on the deliberate tool list under a per-round cap
  (`PHILONT_DEEP_EXPLORE_DELIBERATE_PARI_CALLS`, default 6); z3 stays formal-only.
- **The honesty gate withheld three replies in a row over a VRAM figure.** The owner asked whether an
  8-GPU server could run DeepSeek V4; the reply's "84GB" (usable memory per card) was compared with
  this turn's `dir` listing, ruled a fabricated FILE size, and — since the rewrite necessarily said
  84GB again — replaced by the ledger-only fallback, which named neither the sentence nor the number.
  The owner's "which claim is unsupported?" got the same fallback. Three changes. The size-claim
  branch now follows the house rule for reading the agent's own output: a deterministic FLOOR from
  ledger ground truth (the sentence names a file this turn's size tools touched ⇒ the figure is about
  a file and is compared with the ledger), and for any other unmatched figure a PROVISIONAL verdict
  (`HonestyEvaluation.confirm`) that the caller confirms with the aux model, asked only what the
  sentence asserts (`honesty_confirm.ts`) — cleared or unavailable drops it. A keyword list for "is
  this about a file" was tried and withdrawn the same day: a list cannot tell VRAM from a download.
  The fallback names the rejected claim. And a reply whose only pass-2 verdict is an unsourced figure
  is published with a caveat naming it (`honestyPassTwoAction` = flag) instead of withheld — a number
  can be marked in place, a fabricated run cannot.
- **An unrelated question was force-continued into the bound reasoning session.** A clause-by-clause
  question about a licensing agreement was routed deep_explore:deliberate (selfContained=false: it
  depended on the uploaded contract, not on any tree) and advanced the "why does nobody notice
  philont" session — a web search on GitHub star statistics — before the clause got its answer; the
  recall query and the learning judge likewise used the stale tree leaf as the goal (judged
  "failure": no distribution investigation happened). `messageRelatesToGoal` (short cue ⇒ related;
  otherwise ≥ 2 shared content tokens with the goal or an open claim) now gates the force-continue,
  the preempt, the recall query and the judge's active-work goal.
- **The honesty gate's size-claim check flagged a quotation.** "24GB" was the paper appendix's own
  wording (main.tex line 410), compared against this turn's `ls` numbers and ruled fabricated —
  rewrite, judge=failure, reflection withheld. A figure attributed to a document (论文/原文/附录/the
  paper/reported/…) is now part of the aux confirmation question above; a figure present verbatim in
  any tool output this turn is sourced and never judged.

### Added

- **The acceptance loop, inside the conversation.** The 2026-10 measurements say the one lever that
  moves a capable model is a *real* acceptance signal fed back for a bounded repair; headless had it
  from a benchmark checker, a chat had none. Two layers now supply it without a checker:
  - **Artifact read-back** (`artifact_readback.ts`, controller `artifact_readback`, default on,
    `PHILONT_ARTIFACT_READBACK=0` disables): before the final reply of a turn that ran an effect tool,
    every file a tool wrote and every produced-file path the reply names is read back from disk —
    missing, empty, or a docx/xlsx/pptx/pdf/json that does not open structurally — and the
    differences are handed back verbatim for one regeneration. Paths the owner's own message named
    are never treated as the reply's claims. The honesty gate checks that a write tool ran; this
    checks what it left on disk.
  - **Owner verdict** (`owner_verdict.ts`, controller `owner_verdict`): a short message within two
    hours of the previous reply that is an unmistakable acceptance (whole-message "好的"/"ok") or a
    rejection the aux model confirms ("不对，少了第三章") is recorded as that reply's verdict — on
    its case (schema v52 `memory_cases.owner_verdict`), and against the learning judge's and the
    honesty gate's own calls (`judge.vs_owner.*`, `honesty.vs_owner.*`: the truth column both
    lacked). A rejection makes the next turn an explicit repair of the previous reply.
  Not yet: criteria extracted from the owner's words ("three sheets") run as read-only checks —
  the layer that needs the self-authored-verifier safeguards first.

- **Learning layer measured against the 2026 self-improvement field, and rebuilt around what moved
  the needle** (philosophers experiments 100–116; `docs/design/memory_interface_evidence.md`,
  `docs/design/rsi_survey_2026.md`). On LifelongAgentBench OS every memory form — ours and every
  published method — tied with a memoryless agent on the same model; the one lever that moved a
  frontier-class model was feeding the *real* acceptance check's failure back for a bounded repair
  turn. Shipped, each behind a flag or in shadow unless stated:
  - `headless --acceptance-cmd` acceptance–repair loop (clause-level diagnosis of silent `&&`
    chains; verdict recorded as a judge-independent case; controller `acceptance_gate`), and
    `--acceptance-rules` / `PHILONT_ACCEPTANCE_RULES`: environment-keyed conventions distilled from
    failed checks, shown on later tasks and credited with each task's first-check outcome
    (schema v51, `memory_conventions`).
  - Judge-verified **cases** (schema v50, `memory_cases`): the run itself with its verdict, recorded
    at turn close; `PHILONT_CASE_RECALL` renders similar earlier runs, `PHILONT_CASE_REPLAY=success`
    renders similar *successful* runs as compact trajectories (what was actually run). Default off.
  - Pre-call **failure predictor** (`PHILONT_FAILURE_PREDICTOR`, shadow by default): P(fail) from tool
    identity and the recent failure streak, logged against the real outcome; drives nothing yet.
  - Learn-time gates: **keep-best** recipe revision (`PHILONT_SKILL_KEEP_BEST`, shadow) and a
    **self-authored skill safety scan** (`PHILONT_SKILL_SAFETY_SCAN`, default on: destructive,
    exfiltrating or gate-disabling commands quarantine the skill as deprecated).
  - Skill recall: the relevance pull was starved (FTS on the whole multi-word query returned
    nothing), so every slot came from the popularity fill — the "same six skills every turn". The
    pull now ranks the whole small corpus, and `PHILONT_SKILL_RECALL_NO_FILL` is **default on**: a
    section holds only what matched. Set it to `0` to restore the fill.
  - `PHILONT_SHELL_BIN`: an explicit shell program for the shell/process tools (test harnesses that
    redirect commands into a container). Unset in production.
  - `scripts/learning-ab.ts`: paired A/B harness for the learning layer with held-out tasks.

- **Hours of autonomous work no longer collapse to one line, and a silent owner still gets one
  digest.** The mailbox's series rule deleted every older pending report when a newer one arrived;
  a morning of forty-five auto-advance rounds reached the owner as the newest card only. A deferred
  report now folds what it replaced (count, span, recent headlines; schema v49
  `deferred_pushes.folded_json`) and the fold is appended to whichever card is finally delivered.
  When reports have been pending for a whole silence window (`PHILONT_PUSH_SILENCE_DIGEST_MS`,
  default 2h) with no inbound, one routine report may spend the allowance slot reserved for
  blocking cards — once per window — so the silence itself is reported.
- **In-turn heartbeats respect the peer's allowance.** The progress relay had a per-turn cap but
  never looked at the metered allowance: a "已运行 N 分钟" heartbeat spent one of four messages and
  every later milestone bounced. Heartbeats now yield below the same reserve the dispatcher uses
  (and never on a peer whose whole allowance is tiny); a milestone never takes the final reply's
  slot and rides the reply instead.
- **Status questions run nothing.** "进展如何？" produced an authorization card and a two-minute
  shell command before an answer. A short, action-free status question now refuses execute- and
  write-class tools for the turn with a tool_result that says to report from what is known; read
  tools stay open (`status_gate.blocked`).
- **Findings about what the owner just asked about are owner-visible.** Curiosity found
  `openai/ten-proofs` an hour after the owner asked about that very claim, with new facts, and the
  funnel dropped it at gate 1. A finding whose token the owner literally saw in the last day (their
  messages) or in the agent's replies of the last six hours now passes gate 1 when it carries at
  least one new fact (`visibleBy=owner_recent` in the funnel log).

- **Routing rules get a rule-specific negative edge.** The confidence machine recorded success on
  clean turns and nothing on failed ones, because a turn-level failure cannot be pinned on one rule.
  A rule's own failure signature can: reflection-minted avoid rules now store the signature they are
  about (schema v48, `routing_rules.failure_signature`), and a rule injected in a turn where that
  signature recurred anyway is recorded as a failure and excluded from that turn's success credit
  (`routing.outcome.contradicted`). Existing confidence tiers handle the rest (disputed → retired).

- **Reflection sees the contrast, and playbooks can finally be wrong.** The "Recurring failures"
  block now pairs each failure class with the same tool's later *successful* input from the ledger,
  so the reflection names the difference instead of restating the failure (ModularRSI's
  success/failure trajectory pairing). Playbooks gain the two negative edges they never had: a
  playbook shown in a turn whose failure class recurred anyway is recorded as contradicted, and three
  in a row deprecate it (`playbook.contradicted`, `playbook.deprecated`); a playbook older than 90 days,
  shown at least 20 times, whose failure class no longer appears in the recent ledger is retired for
  disuse (`playbook.retired_stale`; `PHILONT_PLAYBOOK_RETIRE_DAYS`, `PHILONT_PLAYBOOK_RETIRE_MIN_OFFERS`).
  Reflection-minted playbooks carry their failure signature as a `sig:` keyword so both edges can
  find them; untagged legacy playbooks are subject to disuse retirement only.

- **Avoid rules need their failure to have recurred (the cross-task vote).** Turn-close reflection
  now sees this turn's failure classes counted across the recent ledger ("Recurring failures":
  signature, distinct sessions, occurrences), and an avoid-only routing rule is written only when it
  names a signature seen in ≥2 sessions; otherwise it is withheld and counted
  (`reflect.withheld_unsupported`) — a lesson from one turn is a playbook, not a rule. Prefer-skill
  rules stay behind the judge-verified gate; playbooks are unaffected. This is ModularRSI's
  "modifications supported by distinct tasks" applied to reflection, replacing single-trajectory
  updates over the last 12 messages. `PHILONT_LEARNING_REQUIRE_RECURRENCE=0` restores the old
  behaviour. Draft-recipe validation now tries the pinned bench first, the rolling ledger after.

- **The sealed replay bench.** Learned repair lines were only ever tested against whatever the
  failure ledger held in the last 14 days, so no two runs measured the same thing and a rule had
  nothing to be checked against once its failure rolled off. `replay_bench.ts` pins past failures
  into a fixed bank (one per failure class, seen in ≥2 sessions or backed by a rule; capacity
  `PHILONT_REPLAY_BENCH_SIZE`, default 50) and re-runs them on the idle tick under the current rules
  with the tool itself as the oracle. A line distilled for a bench-eligible tool is now a
  *candidate* the agent does not see until a bench run shows it turns a pinned fixture green where
  the accepted rules alone did not; a redundant candidate is dropped, one that fails twice is
  dropped, and an accepted-set change that turns a green fixture red is reverted. The agent never
  sees the bank and acceptance is mechanical (SEAL, arXiv 2607.24300; RSEA's keep-better gate). It
  gates executable learning only — prose artifacts have no oracle and are not pretended to be
  measured. `PHILONT_REPLAY_BENCH=0` disables; the learning report gains a `replay bench:` line.

- **Format-failure recovery: the model sees what it sent.** A tool call rejected before execution
  (arguments that did not parse, a required field missing, a tool name that does not exist) now
  comes back with the model's own input quoted, then the expected shape, then a strict one-call
  template — one rung per repeat on the same tool this turn. Two of its causes were invisible: the
  OpenAI-compatible adapter (the DeepSeek path) turned unparseable argument JSON into `{}`, so the
  model only ever learned "missing required field" and re-sent the same broken text; and an unknown
  tool name was answered but never recorded, so `read_file` for `readFile` could loop to the
  iteration cap. Unknown names now get the closest real names and enter the turn ledger. Format
  failures are their own signature class (`<tool>:input-format`, `<name>:unknown-tool`) and no
  longer trip the strategic gates — before this, two malformed `writeFile` calls disabled `writeFile`
  for the rest of the turn and demanded research. Design source: the `parse_error_recovery` harness
  variant that ModularRSI (arXiv 2609.14857) evolved on DeepSeek-V4-Flash.
- **Inspection-only streak nudge.** A trailing run of read-only local calls (readFile, grep, listDir,
  facts…) with nothing written, run, verified, or answered gets a one-shot reminder to act, answer,
  or say what is missing (`PHILONT_INSPECTION_STREAK_AT`, default 8; 0 disables). Web research is
  read-only by design and never counts. The last entry of ModularRSI's evolved failure catalogue that
  philont did not already guard.
- **Positive learnings need a verified success behind them** (self-learning redesign Phase 2.1). A
  `new_skill`, `skill_refine`, or a routing rule that *prefers* a skill is written at turn close
  only when the learning judge verified the turn as a success; otherwise it is withheld and counted
  (`reflect.withheld_unverified`). Failure lessons — avoid-only rules, playbooks, plan revisions — are
  unaffected. `PHILONT_LEARNING_REQUIRE_VERIFIED=0` restores the old behaviour. Rationale in
  `docs/design/self_evolution_postmortem.md`: a year of production wrote 1022 routing rules with
  validated=0, and the 2026 RSI literature measured the same thing — LLM-authored skills without a
  validation gate show no benefit, and unguarded context evolution is high-variance.

- **Skills install as bundles, not as a single markdown file.** A skill is written as if the
  agent were standing in its directory ("read FORMS.md", "run scripts/fill_fillable_fields.py"),
  and 16 of the 18 skills in `anthropics/skills` ship such companions — philont installed the
  SKILL.md alone, reported success, and produced a skill that could not work. Companions now come
  along under an explicit budget (≤30 files, ≤2 MB, text-ish types), the whole bundle is scanned
  rather than just the entry file, everything the budget drops is **named** in the install result
  and the UI, and `use_skill` ends with a `## Files` section giving the absolute install directory
  and its contents (the loader had always known that path; nothing consumed it).
- **MCP Streamable HTTP transport and real protocol negotiation.** The client spoke stdio and the
  HTTP+SSE transport that 2025-03-26 deprecated, with `2024-11-05` hardcoded into the handshake and
  the server's reply discarded — so essentially no current remote server could be reached. It now
  tries `server/discover`, falls back to an initialize handshake, adopts the version the server
  answers with, walks down known revisions when refused, and carries the agreed version in
  `_meta` (and the `MCP-Protocol-Version` header, where a mismatch is a 400).
- **MCP supervision** (`McpSupervisor`) — mount/unmount, death detection (the stdio `exit` event
  finally has a subscriber; a `tools/list` ping covers remote servers), reconnect with backoff,
  `notifications/tools/list_changed` handling, a `GET /api/mcp/status` endpoint and a boot line.
  Previously a crashed server kept its tools advertised forever and every call failed silently.
- **MCP resources and prompts** are mounted as ordinary tools (`<server>_list_resources`,
  `<server>_read_resource`, `<server>_get_prompt`) when a server declares those capabilities.
  Sampling/roots/logging are deliberately not implemented (deprecated in the 2026-07-28 revision);
  elicitation still needs a server→client request path.
- **Per-tool MCP classification** (`toolCapabilities`) and `toolAllowlist`: one capability label for
  a whole server is either too strict (every read needs approval, so approval becomes reflex) or too
  loose (writes wave through).
- **Dangerous skill installs stay blocked until there is a trustworthy approval channel.** The local
  HTTP API and web UI are unauthenticated, so neither can prove that an override came from the user
  rather than the agent calling its own port. The deleted UI override is not advertised as a safety
  boundary; blocked findings are reported, but the API cannot install past them.

- **A boundary around the local HTTP API.** It answered every caller with
  `Access-Control-Allow-Origin: *` and no authentication — survivable until the install endpoint
  gained a flag that walks a skill past the safety gate, at which point any page the owner has open
  could POST a skill (i.e. instructions the agent then follows) into the library. CORS is now echoed
  only for trusted origins, state-changing requests carrying a foreign `Origin` or
  `Sec-Fetch-Site: cross-site` are refused. That protects the local API from drive-by browser calls,
  but it is not user authentication: any local process can call the same endpoint. Requests are
  therefore recorded as `api`, with raw caller evidence (origin and user-agent), and anonymous HTTP
  callers cannot override the install gate at all.

### Fixed

- **The clawhub source was entirely dead, and said the wrong thing about why.** Availability was
  probed with `clawhub --version`, which that CLI spells `-V` (exit 1 on the long form), so an
  installed CLI was reported missing and the user was told to install it again. Detection is now on
  the executable itself, never on another project's flag spelling. Publisher-scoped slugs were also
  eaten by `split('@')[0]` (`@openclaw/demo` → empty), and keyword search asked for a `--json` flag
  `clawhub search` does not have — so the marketplace's only keyword path silently returned nothing.
  All three are covered by a contract test that runs the real binary and skips (never fake-passes)
  when it is absent.
- **MCP binary results no longer land in the conversation.** Non-text content fell through to
  `JSON.stringify(result)`, so a Playwright screenshot pasted its entire base64 payload into the
  context. Images/audio/blobs are written to disk and represented by a one-line reference, and any
  unrecognised result shape is bounded before being shown.
- **MCP child processes no longer inherit the whole environment.** A server fetched by `npx` at
  startup received every API key philont holds; it now gets an operational base set plus whatever the
  config names explicitly.
- Deterministic entry-file selection inside a bundle (shallowest `SKILL.md`, not whatever `readdir`
  returned first), actionable errors for the per-skill size cap and 404/rate-limit cases, and
  `PHILONT_GITHUB_TOKEN` support so provenance pinning stops degrading silently at 60 requests/hour.

- **Compass** (`compass.md`, template `compass.example.md`) — the owner-authored source
  that orients the intrinsic drives. Others use a `soul.md` to give the *agent* a
  persona; a compass records where the *owner* wants their second mind pointed, and it
  is the missing top-of-stack input to machinery that already existed (constitution,
  trait model, pursuits). Three effects, none of them a prompt suggestion:
  drive lines carry a `[min,max]` **leash** that live trait tuning is clamped into (so
  competitiveness can adapt but never climb into buying a fabricated win); **focus
  areas are seeded as pursuit rows**, which is what *both* self-drive channels select
  from — prompt injection alone never reaches the background drivers, since they run
  without the main system prompt; and the prose is injected verbatim. Parsed by a
  deterministic, auditable grammar (no YAML dependency, never throws on a hand-written
  file). The active compass lives in the install dir, is auto-created from the template
  on first start, and is git-ignored. `PHILONT_COMPASS_PATH` overrides the location.
- **Two-model plan review, ratcheted by the mechanism** — a guide-driven plan is
  reviewed by a deterministic coverage check *and* an independent aux model, and the
  loop now carries the memory neither weak model has: REVISE receives the previous plan
  plus the deliverables no longer contested (ground can be added, never lost), the
  round that **scored best** is the one executed, a complaint raised again after a
  revision is marked `[RAISED AGAIN]`, and a checker-vs-reviewer disagreement is
  retained as CONTESTED and — on repeat — put to the author as a question. The reviewer
  is deliberately never given that memory; its independence is what makes its verdict
  worth anything. Judgement from the models, memory from the mechanism (production:
  deliverables 5→9→12, gaps 8→4→1, where redrafting alone had oscillated).
- **The learning judge** (`server/src/learning_judge.ts`, `PHILONT_LEARNING_JUDGE`,
  shadow-only) — scores each turn `success` / `failure` / `could_not_verify` so skills
  can later be crystallized from verified successes instead of online-attribution
  proxies. Deterministic rails decide the clear cases and the aux LLM is consulted only
  for the ambiguous middle; `success` **requires a successful grounding tool** (shell /
  http / a prover), never a bystander `readFile`, which is what makes it robust to
  rephrasing. Red-teamed before being wired; every finding is a regression test.
- **Controller registry** (`server/src/controller_registry.ts`) — the ~10 answer-time
  gates written one-per-bug are now enumerable as one L3-guard system with fire counters
  forwarded to metrics. A new failure mode registers a row instead of growing an
  eleventh bespoke gate. Purely additive: byte-identical behaviour.
- **`appendJournal`** — a `write:self` tool (no path parameter, append-only, fixed root)
  so an unattended turn can record its own run. Heartbeat turns may not call `writeFile`,
  which made "log to memory/YYYY-MM-DD.md" an unsatisfiable goal that failed identically
  fourteen runs in a row. Paired with an **unsatisfiable-goal detector** that reports
  from evidence — a tool blocked in 3 of the last 5 runs — rather than by classifying
  the goal text, and fires once on the crossing.
- **`AGENT_LANGUAGE`** — the owner declares zh / en / auto. Resolution is declaration >
  observed `user.locale` > channel > mirror; it is the only source available on a turn
  with no user message, which is exactly what a proactive push is.
- **Shell dialect self-correction** — a command that fails as "not found" is corrected at
  the moment it fails, by reading the *shell's own* wording. It holds no list of
  commands and no per-OS replacements deliberately: the OS already knows the answer and
  says it out loud, so one code path serves all three platforms.

### Changed

- **The LLM-compiled service contract is OFF by default** (`PHILONT_SPEC_COMPILE=1` to
  re-enable). Compiling 17k characters of prose into an enforceable contract asks the
  weak model to do, in one shot, the comprehension we already assume it cannot be
  trusted with — and then grants the result authority over every downstream guard. **A
  wrong call gets corrected by the service; a wrong contract has nothing to correct it,
  because the contract *is* the corrector.** Production: every fresh compile landed at
  the confidence floor with paths that were never base-resolved (→ 404s), and
  `rejected_by_spec_request_guard` became the largest single source of tool failures,
  with every investigated case a false block. Kept: the deterministic regex anchor and
  its host allowlist (a wrong host is the one error a service cannot report — it
  surfaces as an opaque `fetch failed`), endpoint/auth/body left to the service to
  answer, and guide coverage handed to the review loop.
- **The replayable service skill is emitted from verified calls + the regex anchor**,
  not from the compiled spec — the artefact worth keeping must not depend on the step
  most likely to fail (a scheduled heartbeat replayed it at 29/29 tools).
- **Retrieval no longer counts as efficacy.** `use_skill` fetching a skill's body ran
  through the outcome recorder, so "confirmed" meant *retrieved twice*, not *worked
  twice*. `recordUsage` now bumps usage stats only; efficacy is credited solely by the
  reflector's attribution of what happened *after* the retrieval. Superseded playbooks
  are retired instead of injected forever (supersession is a real signal; a count cap is
  not, and would recreate the FIFO pathology that deletes still-relevant lessons).
- **`plan_update_step` no longer demands a `plan_id` the model cannot know** — an LLM
  cannot reliably transcribe a 36-char UUID, and a mistyped one now resolves instead of
  deadlocking.
- Every card, error, and conclusion follows the owner's language, not the channel's;
  `deep_explore` sub-agents receive their true self-context instead of a main-prompt
  patch.

### Fixed

- **Authorization replies were graded by keyword matching.** The LLM classifier was
  selected only for `LLM_PROVIDER=anthropic`, so in production every authorization
  decision — the gate in front of every execute/system tool — ran a substring match that
  read *"Can I think about it a bit longer?"*, *"What does this tool even do?"* and
  *"Can you confirm this is safe?"* as **consent**. A keyword list cannot represent
  interrogation, negation or hedging, so it failed in the direction of acting. Replaced
  by a two-layer path: exact matching of the words *we offered on the card* (reading
  back our own closed enum, in both languages), then a fail-closed LLM intent judge.
- **Three independent mechanisms were cancelling the self-learning loop** (14 consecutive
  scheduled runs, judge `success=0`): a fabrication gate fired on the ordinal `第N轮`
  when no reasoning session existed (and its sibling rewrite guard had been replacing
  whole replies); the prefix trimmer shaved *"Lessons I have learned"* first — reflection's
  only channel into the prompt — on thirteen consecutive turns, while an unbounded fact
  series was what had actually grown; and a 24-hour **global** failure window sat in the
  per-turn strong-failure set, so once any failure recurred no turn could ever close
  clean.
- **The push off-switch we promised did not exist** — nobody could make the agent stop
  messaging them — and the constitution-amendment approval path was dead from the user's
  end. `deep_explore`'s own control words (放弃 / 全清 / 自动推进 / 停) were words nothing
  listened for.
- **`fabricated_execution_claim` now latches for the session** — an apology was a free
  exit from the gate.
- **Aux/vision endpoints**: `AUX_LLM_BASE_URL` tolerates all three ways it gets filled
  (bare host / versioned base / full endpoint) — the old code appended only
  `/chat/completions`, turning a bare host into a silent 404 that looked like a bad key;
  vision reuses the same resolver. Each aux call's timeout is now sized to its own output
  budget, and a dead endpoint is circuit-broken instead of waiting out the full timeout.
- **CI actually runs the server test suite** — it never had (module-level timers kept the
  process alive, so the suite had been excluded).
- FTS5 search terms are quoted, so an ordinary note search no longer fails as a
  `SqliteError`; a cleanup command aborts a schedule's in-flight run before deleting what
  it uses, and anchors a fresh viability episode so a clear is not judged on yesterday's
  failures.

## [0.2.0] — 2026-07-13

### Added
- **Loop-engineering spine** (`docs/design/motivation_loop_architecture.md`) — the
  reliability discipline made structural:
  - **Execution-ledger anchor + generation contract** — turns answer from the real
    record of tools that ran, not a remembered narrative; "I ran/compiled/verified X"
    is impossible to write unless the ledger shows it (`PHILONT_TURN_LEDGER_CONTRACT`).
  - **Goal-loop runtime** — a committed goal runs under a Loop Contract
    (trigger/scope/budget/stop/report); a trajectory-scoring metric drives
    continue / stop / escalate / switch-engine; a background driver auto-advances a
    committed `deep_explore` session within a budget (`PHILONT_DEEP_EXPLORE_AUTO_ADVANCE`).
  - **Intent router** — a turn-entry aux-LLM router sends each request to the engine
    that fits (deep_explore / plan / direct), and the harness *guarantees* the engine
    actually runs when the model narrates an advance without calling it
    (`PHILONT_INTENT_ROUTER`).
  - **Drives → goal-loops** — a sustained, high-stake, open theme is promoted to a
    committed goal-loop, tuned by personality traits.
  - **Verified skill recipes** — a spec-covered plan success is authored into a
    callable recipe (steps + tool policy + verification) (`PHILONT_RECIPE_AUTHORING`).
  - **Parallel sub-agent research** — `deep_explore` grounding fans out into isolated
    parallel sub-agents over distinct angles (`PHILONT_SUBAGENT_RESEARCH`).
- Open-source documentation: rewritten `README.md` (now led by the loop-engineering
  thesis), deployment guide (`DEPLOYMENT.md`), `CONTRIBUTING.md`, `SECURITY.md`,
  `CODE_OF_CONDUCT.md`, issue/PR templates, and CI workflow.

### Fixed
- **Honesty** — broadened the recite/fabrication detectors to build/compile/test claims
  and to English phrasing; honest retraction of a prior fabrication no longer re-trips
  the gate; the deep_explore diverge round caps web lookups so it generates candidates
  instead of browsing; cross-round web-fetch/search dedup stops re-fetching the same source.
- **DeepSeek thinking mode** — a harness-synthetic / auth-resume tool_use turn without a
  thinking block no longer 400s ("content[].thinking must be passed back").
- **Windows console** — `start.ps1` disables QuickEdit so a click in the terminal no
  longer pauses output and freezes the whole agent; the file log is written before the
  console so it stays the durable source of truth.

#### Production hardening (from live WeChat/scheduled-agent logs)

- **`deep_explore` now reaches a conclusion.** A deliberate session had no reachable
  terminal state (`judgeConvergence` is proof-shaped), so research goals asked the owner
  to reply "continue" forever while the open frontier grew unbounded (observed: 14 rounds,
  open 3→20). It now delivers a synthesized answer on the same conditions as the old
  auto-answer but keeps the session active, so `continue`/`status` cannot hop to a
  different session (`PHILONT_DEEP_EXPLORE_SOFT_ANSWER`). Reworded repeats of an
  already-run search are deduped (exact-match missed them).
- **The reasoning engine is now actually reachable.** The force-start check lived only in
  the "first LLM response was pure text" branch — but a model that ignores the nudge and
  flat-searches necessarily *opens with a tool call*, so the check was structurally
  unreachable for exactly the behaviour it exists to catch. It is now evaluated wherever a
  turn emits its final text, including the iteration-cap path a flat-searching turn
  reliably lands on.
- **Routing asks instead of guessing.** Router confidence alone no longer force-starts a
  session — everything above the ask threshold asks the owner (entering the engine already
  costs an authorization prompt, so the question is free). An explicit depth request still
  goes straight in. The reply to that question is matched against the words the question
  itself offered, not handed to a generic authorization classifier that read our own
  "decline" word as consent. Debugging an artifact we wrote is routed as work, not research.
- **Honesty gates measure the turn, not their own amnesia.** The zero-tool branch keyed on
  a per-iteration window that resets whenever a gate injects a reminder, so a turn that had
  just sent a file successfully was accused of making zero tool calls; it now trusts the
  turn-durable ledger. A bare "sent it" with no successful send is caught.
- **Deadlocks removed.** A mistyped plan id (an LLM cannot reliably transcribe a 36-char
  UUID) now recovers instead of tripping the circuit breaker; a `plan_draft` against an
  auto-created placeholder promotes it in place; a stale closed plan points at `plan_draft`
  rather than at operations that can only error.
- **Context compaction no longer burns tokens for nothing.** The compactor's in-turn cap
  and the tool-result evictor's budget were misaligned, leaving a dead zone in which
  compaction fired every iteration while the only mechanism that could shrink an oversized
  tail never ran (observed: ~12 LLM summarize calls freeing 0.2%). Eviction now acts at the
  same point, and a compaction that frees too little stops retrying.
- **Self-learned routing rules can finally be validated.** Turn-close attribution counted a
  drained idle-period signal as failure evidence, which is on nearly every turn — so "the
  turn closed clean" was almost unreachable and no rule could ever collect the consecutive
  successes promotion requires (1022 rules stored, 0 validated).

## [0.1.0] — Developer preview

Initial public developer preview.

### Added
- **Mechanism/policy architecture** — a kernel design (`agent-core`, Rust,
  currently dormant) plus userspace TypeScript packages for concrete tools.
- **`agent-policy`** — 3×4 capability×domain permission matrix, validator chain
  (path ACLs, SSRF, dangerous commands, secret-leak detection), SHA-256 audit
  log, and per-session grants.
- **`agent-tools`** — built-in filesystem/runtime/network/git/vision tools,
  capability profiles, and a `SKILL.md` loader.
- **`agent-memory`** — 5-layer persistent memory (raw timeline, actions, notes
  with FTS5 search, structured facts, learned skills), cross-session fact
  extraction, skill reflection, context compaction, and an idle-time autonomous
  loop.
- **`agent-mcp`** — bridge to mount external MCP servers (stdio/SSE) as tools.
- **`agent-plugins`** — sandboxed third-party plugin discovery and loading.
- **`server`** — HTTP + WebSocket chat server with WeChat/Telegram channel
  gateways and a memory REST API.
- **`web-ui`** — Lit-based Web UI with chat, memory, and autonomy dashboards.
- **`launcher`** — supervisor with a setup wizard and process management.
- Multi-provider model support (Anthropic-, OpenAI-compatible: Claude, DeepSeek,
  GLM, Kimi, MiniMax, Gemini).

[Unreleased]: https://github.com/ruozhuoruoyu/Philont-Agent/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/ruozhuoruoyu/Philont-Agent/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/ruozhuoruoyu/Philont-Agent/releases/tag/v0.1.0
