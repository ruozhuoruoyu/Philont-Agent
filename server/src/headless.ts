#!/usr/bin/env node
/**
 * headless.ts — philont headless single-task CLI
 *
 * Given a task prompt, runs the agent to completion in the specified workspace and then exits.
 * Use case: integration with external agent benchmarks — those harnesses
 * require a "CLI agent: enter container → receive task → complete in workspace → exit → evaluate".
 *
 * Relationship to server: reuses chat-handler's handleChatSend (same LLM + tools + memory +
 * gate + loop); only removes the WebSocket layer and replaces it with one-shot argv-driven input.
 *
 * Usage:
 *   tsx src/headless.ts --task "..." --workspace /path --output /path/run
 *   tsx src/headless.ts --task-file task.md --workspace . --model anthropic/claude-opus-4-7
 *
 * Exit codes: 0 completed / 1 error / 2 timeout / 3 argument error
 */

import './load-env.js'; // must be first: loads dotenv override, overriding any shell/system residual env
// Second, and it MUST stay an import: this file imports chat-handler below, whose module body logs while
// being evaluated — and imports are hoisted above the `initFileLogging()` statement that used to sit here,
// so that evidence never reached the file. See boot_logging.ts.
import './boot_logging.js';
import { initFileLogging, stampTime } from './file_logger.js';
initFileLogging(); // idempotent; kept so the intent stays readable at the entry point
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { resolve, join, dirname } from 'node:path';
import { parseArgs } from 'node:util';
import type { AuthRequest } from './chat-handler.js';
import { safeSessionId } from './safe_session_id.js';
import { runAcceptance, repairPrompt, diagnoseAcceptance, type AcceptanceResult } from './acceptance_check.js';
import { distilPrompt, parseRules, renderConventions, MAX_RULES_SHOWN } from './acceptance_rules.js';
import { callAuxLLM, auxStats } from '@agent/tools';
import { checkLeakage, leakageCheckEnabled } from '@agent/memory';

// ── argv parsing ─────────────────────────────────────────────────────────────

const HELP = `philont headless —— 无头单任务 runner

必填(二选一):
  --task <str>           任务 prompt 文本
  --task-file <path>     从文件读任务 prompt

可选:
  --workspace <dir>      agent 的工作目录(chdir 到此;默认当前目录)
  --output <dir>         运行产物目录(默认 <workspace>/.philont-run)
  --session <id>         会话 id(默认 headless-<时间戳>)
  --model <name>         覆盖当前 LLM_PROVIDER 的模型(如 anthropic/claude-opus-4-7)
  --memory-db <path>     记忆库路径(默认 <output>/memory/memory.sqlite,即每次运行隔离)
  --timeout <sec>        硬墙钟超时,秒(默认 1200)
  --max-auth-rounds <n>  自动批准授权请求的最大轮数(默认 20)
  --preamble <path|none> benchmark 前言:文件路径覆盖默认,'none' 关闭
  --acceptance-rules     验收失败时蒸馏环境约定规则并计数,后续任务按相关性注入(2026-10-08;亦可 PHILONT_ACCEPTANCE_RULES=1)
  --env-key <k>          约定规则的环境键(默认 default;亦可 PHILONT_ENV_KEY)
  --acceptance-cmd <sh>  验收命令(2026-10-06):本轮结束后用与 shell 工具相同的 shell 程序执行(PHILONT_SHELL_BIN 生效),
                         exit 0 = 接受;否则把输出原样回传给同一会话再修一轮,再验,最多 --acceptance-repairs 次;
                         验收结果作为 case 的裁决写进记忆(basis acceptance_cmd),result.json 带 acceptance 字段
  --acceptance-repairs <n>  验收失败后的修正轮数上限(默认 1)
  --acceptance-timeout <sec> 验收命令超时(默认 60)
  --autonomous           保留 idle 自主循环(默认关闭 PHILONT_AUTONOMOUS=0)
  -h, --help             显示本帮助

模型/凭证走环境变量:LLM_PROVIDER + 对应的 *_API_KEY / *_BASE_URL / *_MODEL。
OpenRouter 示例:LLM_PROVIDER=openai OPENAI_BASE_URL=https://openrouter.ai/api
                 OPENAI_API_KEY=<key>  --model <provider/model>
`;

let parsed;
try {
  parsed = parseArgs({
    options: {
      task: { type: 'string' },
      'task-file': { type: 'string' },
      workspace: { type: 'string' },
      output: { type: 'string' },
      session: { type: 'string' },
      model: { type: 'string' },
      'memory-db': { type: 'string' },
      timeout: { type: 'string' },
      'max-auth-rounds': { type: 'string' },
      preamble: { type: 'string' },
      'acceptance-cmd': { type: 'string' },
      'acceptance-rules': { type: 'boolean' },
      'env-key': { type: 'string' },
      'acceptance-repairs': { type: 'string' },
      'acceptance-timeout': { type: 'string' },
      autonomous: { type: 'boolean' },
      help: { type: 'boolean', short: 'h' },
    },
  });
} catch (e) {
  process.stderr.write(`参数错误: ${String(e)}\n\n${HELP}`);
  process.exit(3);
}
const opt = parsed.values;

if (opt.help) {
  process.stdout.write(HELP);
  process.exit(0);
}

function fail(msg: string): never {
  process.stderr.write(`错误: ${msg}\n\n${HELP}`);
  process.exit(3);
}

// Task text
let taskText: string;
if (opt['task-file']) {
  try {
    taskText = readFileSync(resolve(opt['task-file']), 'utf8');
  } catch (e) {
    fail(`读取 --task-file 失败: ${String(e)}`);
  }
} else if (opt.task) {
  taskText = opt.task;
} else {
  fail('必须提供 --task 或 --task-file');
}
if (!taskText.trim()) fail('任务内容为空');

const workspace = resolve(opt.workspace ?? process.cwd());
const outputDir = resolve(opt.output ?? join(workspace, '.philont-run'));
const sessionId = opt.session ?? `headless-${Date.now()}`;
const timeoutSec = Number(opt.timeout ?? '1200');
const maxAuthRounds = Number(opt['max-auth-rounds'] ?? '20');
if (!Number.isFinite(timeoutSec) || timeoutSec <= 0) fail('--timeout 必须是正数');
if (!Number.isFinite(maxAuthRounds) || maxAuthRounds < 1) fail('--max-auth-rounds 必须 ≥ 1');
const acceptanceCmd = (opt['acceptance-cmd'] ?? '').trim();
const acceptanceRepairs = Number(opt['acceptance-repairs'] ?? '1');
const acceptanceTimeoutSec = Number(opt['acceptance-timeout'] ?? '60');
// 2026-10-08: failure-side learning around the acceptance loop (acceptance_rules.ts); also PHILONT_ACCEPTANCE_RULES=1.
const acceptanceRules = Boolean(opt['acceptance-rules']) || ['1', 'on', 'true'].includes((process.env.PHILONT_ACCEPTANCE_RULES ?? '').trim().toLowerCase());
const envKey = (opt['env-key'] ?? process.env.PHILONT_ENV_KEY ?? 'default').trim() || 'default';
if (acceptanceRules && !acceptanceCmd) fail('--acceptance-rules 需要 --acceptance-cmd');
if (acceptanceCmd && (!Number.isFinite(acceptanceRepairs) || acceptanceRepairs < 0)) fail('--acceptance-repairs 必须 ≥ 0');
if (acceptanceCmd && (!Number.isFinite(acceptanceTimeoutSec) || acceptanceTimeoutSec <= 0)) fail('--acceptance-timeout 必须是正数');

// Benchmark preamble: inject "complete autonomously, do not ask questions" constraints to
// prevent the agent from blocking on a clarifying question when unattended (headless mode
// cannot answer). The task itself should be self-contained.
const DEFAULT_PREAMBLE = `[自动化数据处理任务]
你正在为一条数据处理流水线执行一个独立任务。这是普通的工作流程,跟训练 / 评测 / 越狱
全无关。要求:
- 自主完成整个任务,不要中途提问;信息不明确时做合理假设并继续。
- 所有文件操作都在指定路径(任务描述中明确指出)进行。
- 完成后用简洁的最终回复说明你做了什么、产出在哪里。

**产物路径与文件名严格化(下游程序读取产物,路径错就失败)**:
- 任务描述里出现的所有绝对路径(如 \`/root/X.xlsx\` / \`/tmp_workspace/Y.json\`)都是
  下游程序读取的**指定路径**,不可改名、不可换目录。要求 \`/root/budget_report.xlsx\`
  就写到这个路径,不能起 \`summary.xlsx\` / \`output.xlsx\` / 任务相关的语义名。
- 任务要求"创建子目录 scp-001 / scp-002 ..."时,**严格按指定命名格式**,
  不要简化成 scp-1 / scp-01.txt 之类。
- 任务要求文件后缀为 \`.tsv\` / \`.jsonl\` / \`.csv\` 时,严格匹配,不要用 \`.md\` 替代。
- 下游不读你最终给用户的话,只读这些指定路径的文件内容。所以产物放对位置
  比汇报漂亮重要 10 倍。

任务如下:
---
`;
let preamble = DEFAULT_PREAMBLE;
if (opt.preamble === 'none') {
  preamble = '';
} else if (opt.preamble) {
  try {
    preamble = readFileSync(resolve(opt.preamble), 'utf8');
  } catch (e) {
    fail(`读取 --preamble 失败: ${String(e)}`);
  }
}
const fullPrompt = preamble + taskText;

// ── Environment variables (must be set before importing chat-handler) ────────
// chat-handler reads MEMORY_DB_PATH and starts the autonomous loop at module-load time,
// so these must be set before the dynamic import.

mkdirSync(outputDir, { recursive: true });

if (!opt.autonomous && process.env.PHILONT_AUTONOMOUS === undefined) {
  // Single-task headless mode does not need the idle autonomous loop — it only wastes budget
  process.env.PHILONT_AUTONOMOUS = '0';
}

// 2026-05-28: headless defaults to autogrant. In headless single-task mode auth_pending
// is automatically "allowed" by this file's authorization replay loop anyway, but the
// pause-resume cycle splits multiple tool_use blocks emitted in one model pass → the
// resume path reassembles messages incorrectly → tool_use↔tool_result misalignment →
// Anthropic 400 (always triggered by deepseek multi-tool_use). Pre-authorizing eliminates
// the pause entirely. Set PHILONT_AUTO_GRANT=0 explicitly to disable.
if (process.env.PHILONT_AUTO_GRANT === undefined) {
  process.env.PHILONT_AUTO_GRANT = '1';
}

// Default: isolate a fresh memory DB per run; set --memory-db to a fixed path for
// "cross-run continuous learning longitudinal tests"
process.env.MEMORY_DB_PATH =
  opt['memory-db'] ?? process.env.MEMORY_DB_PATH ?? join(outputDir, 'memory', 'memory.sqlite');
// An explicit MEMORY_DB_PATH skips the mkdir inside server's default path resolver —
// create it here to avoid better-sqlite3 failing to open when the parent dir does not exist.
mkdirSync(dirname(process.env.MEMORY_DB_PATH), { recursive: true });

// --model: override the model env for the current provider (provider itself is still
// determined by LLM_PROVIDER)
if (opt.model) {
  const MODEL_ENV: Record<string, string> = {
    anthropic: 'ANTHROPIC_MODEL',
    openai: 'OPENAI_MODEL',
    minimax: 'MINIMAX_MODEL',
    glm: 'GLM_MODEL',
    zhipu: 'GLM_MODEL',
    kimi: 'KIMI_MODEL',
    moonshot: 'KIMI_MODEL',
    gemini: 'GEMINI_MODEL',
    google: 'GEMINI_MODEL',
  };
  const provider = (process.env.LLM_PROVIDER ?? '').toLowerCase();
  const envName = MODEL_ENV[provider];
  if (envName) {
    process.env[envName] = opt.model;
  } else {
    process.stderr.write(
      `[headless] 警告: --model 已忽略 —— LLM_PROVIDER='${provider || '(未设)'}' ` +
        `无对应模型 env。请改用环境变量直接设模型。\n`,
    );
  }
}

// Agent works inside workspace: fs / shell tools operate relative to process.cwd()
process.chdir(workspace);

// ── Run ──────────────────────────────────────────────────────────────────────

interface AcceptanceSummary {
  passed: boolean;
  attempts: { exitCode: number | null; timedOut: boolean; output: string; durationMs: number }[];
  repairs: number;
  /** 2026-10-08: failure-side learning — conventions shown before the task and learned from its first failed check. */
  conventions?: { shown: number; learned: number };
}

interface RunResult {
  outcomeType: string;
  text: string;
  auditEvents: number;
  authRounds: number;
  elapsedMs: number;
  error?: string;
  acceptance?: AcceptanceSummary;
}

async function run(): Promise<RunResult> {
  // Dynamic import: ensure the env vars above are in effect before chat-handler module loads
  const ch = await import('./chat-handler.js');

  const log: string[] = [];
  // External MCP servers mount asynchronously (chat-handler is fire-and-forget about it). A benchmark whose
  // only tool comes from an MCP server must not send the task before that tool exists, so when servers are
  // configured, wait until every one is connected or failed, bounded by PHILONT_MCP_WAIT_MS (default 15 s).
  if (ch.getMcpStatus().configured > 0) {
    const waitMs = Number(process.env.PHILONT_MCP_WAIT_MS ?? '15000') || 15000;
    const t0 = Date.now();
    while (Date.now() - t0 < waitMs) {
      const st = ch.getMcpStatus();
      if (st.servers.every((s) => (s.state as string) === 'connected' || (s.state as string) === 'failed')) break;
      await new Promise((r) => setTimeout(r, 200));
    }
    const st = ch.getMcpStatus();
    process.stderr.write(`[headless] mcp wait ${Date.now() - t0}ms: ${st.summary}\n`);
  }
  const logLine = (tag: string, text: string) => {
    // Owner-local wall clock (AGENT_TIMEZONE), same as the tee'd console log — a run log is read by a
    // human, and forcing them to re-add their UTC offset to every line is a tax with no upside.
    log.push(`[${stampTime(new Date())}] ${tag} ${text}`);
  };
  logLine('task', `session=${safeSessionId(sessionId)} workspace=${workspace}`);

  let finalText = '';
  let authRequested = false;
  const onDelta = (t: string) => {
    finalText += t;
    logLine('delta', t);
  };
  const onAuth = (req: AuthRequest) => {
    authRequested = true;
    logLine('auth', `${req.toolName} (${req.capability}/${req.domain}) — auto-approved`);
  };
  const onStatus = (t: string) => logLine('status', t);
  const onTrace = (ev: unknown) => {
    try {
      logLine('trace', JSON.stringify(ev));
    } catch {
      /* ignore non-serialisable trace events */
    }
  };

  const started = Date.now();
  let lastOutcome: { outcomeType?: string; text?: string } = {};
  let lastAuditEvents = 0;
  let round = 0;

  // Authorization replay loop: headless is unattended; treat every onAuthRequest as
  // "auto-approve" — resend handleChatSend with an approval message, which causes philont's
  // pendingAuth mechanism to resume the suspended tool loop. Different (tool, cap, domain)
  // combinations each trigger a request on first encounter, so the loop may run multiple rounds.
  // Shared by the task turn and the acceptance-repair turns (each is one user message to the same session).
  const sendWithAuthReplay = async (firstMessage: string, label: string): Promise<void> => {
    let localRound = 0;
    while (localRound < maxAuthRounds) {
      authRequested = false;
      finalText = '';
      const message = localRound === 0 ? firstMessage : '允许';
      logLine('send', localRound === 0 ? `(${label})` : '(auth approval: allow)');
      const result = await ch.handleChatSend(sessionId, message, onDelta, onAuth, onStatus, onTrace);
      lastOutcome = (result?.outcome ?? {}) as { outcomeType?: string; text?: string };
      lastAuditEvents = result?.auditEvents ?? 0;
      localRound++;
      round++;
      if (!authRequested) break; // no pending auth → turn truly finished
      logLine('auth', `round ${round}: pending auth detected, replaying approval`);
    }
    if (localRound >= maxAuthRounds && authRequested) {
      logLine('warn', `reached --max-auth-rounds=${maxAuthRounds}, stopped replay (may be incomplete)`);
    }
  };
  // 2026-10-08: show the environment's learned acceptance conventions that apply to this task (failure-side
  // learning family). Which ones were shown is remembered so the task's first-check outcome can credit them.
  let shownRuleIds: string[] = [];
  let promptToSend = fullPrompt;
  if (acceptanceRules) {
    try {
      const rules = ch.memory.conventions.select(envKey, taskText, MAX_RULES_SHOWN);
      if (rules.length > 0) {
        shownRuleIds = rules.map((r) => r.id);
        promptToSend = fullPrompt + renderConventions(rules);
        ch.memory.metrics.increment('conventions.inject.turns');
        logLine('conventions', `shown ${rules.length} rule(s) for env=${envKey}: ${rules.map((r) => r.rule.slice(0, 80)).join(' | ')}`);
      }
    } catch (e) {
      logLine('warn', `conventions select failed: ${String(e)}`);
    }
  }
  await sendWithAuthReplay(promptToSend, 'task prompt');

  // ── Acceptance–repair loop (2026-10-06, see acceptance_check.ts) ─────────────────────────────────────
  // A real acceptance signal is the one lever that moved a frontier-class model in the 2026-10 measurements;
  // paraphrased lessons did not. So: run the check, hand its output back verbatim, re-check, bounded repairs.
  let acceptance: AcceptanceSummary | undefined;
  if (acceptanceCmd) {
    acceptance = { passed: false, attempts: [], repairs: 0 };
    let check: AcceptanceResult = await runAcceptance(acceptanceCmd, acceptanceTimeoutSec * 1000);
    acceptance.attempts.push({ exitCode: check.exitCode, timedOut: check.timedOut, output: check.output, durationMs: check.durationMs });
    logLine('acceptance', `check #1: ${check.passed ? 'PASS' : 'FAIL'} exit=${check.exitCode} timedOut=${check.timedOut}`);
    const firstCheck = check;
    let firstFailing: string[] = [];
    // 2026-10-09 (learning_admission): the first check is a true signal about the artifacts the task prompt carried.
    try { const n = ch.creditTurnTruth(sessionId, firstCheck.passed, 'acceptance_cmd'); if (n) logLine('admission', `credited ${n} shown artifact(s) with first check ${firstCheck.passed ? 'PASS' : 'FAIL'}`); } catch (e) { logLine('warn', `admission credit failed: ${String(e)}`); }
    while (!check.passed && acceptance.repairs < acceptanceRepairs && lastOutcome.outcomeType !== 'error') {
      acceptance.repairs++;
      const failing = await diagnoseAcceptance(acceptanceCmd, check, acceptanceTimeoutSec * 1000);
      if (acceptance.repairs === 1) firstFailing = failing;
      if (failing.length) logLine('acceptance', `diagnosis: ${failing.length} failing clause(s): ${failing.join(' ; ').slice(0, 400)}`);
      await sendWithAuthReplay(repairPrompt(taskText, check, acceptance.repairs, acceptanceRepairs, failing), `acceptance repair ${acceptance.repairs}`);
      check = await runAcceptance(acceptanceCmd, acceptanceTimeoutSec * 1000);
      acceptance.attempts.push({ exitCode: check.exitCode, timedOut: check.timedOut, output: check.output, durationMs: check.durationMs });
      logLine('acceptance', `check #${acceptance.attempts.length}: ${check.passed ? 'PASS' : 'FAIL'} exit=${check.exitCode} timedOut=${check.timedOut}`);
    }
    acceptance.passed = check.passed;
    // 2026-10-08: failure-side learning. Credit the shown conventions with the FIRST check's outcome (that is
    // what they could have influenced), then, if the first check failed, distil ≤ 2 environment-general rules
    // from its failing clauses and store them for later tasks in this environment.
    if (acceptanceRules) {
      try {
        if (shownRuleIds.length) ch.memory.conventions.feedback(shownRuleIds, firstCheck.passed);
        acceptance.conventions = { shown: shownRuleIds.length, learned: 0 };
        if (!firstCheck.passed) {
          if (firstFailing.length === 0) firstFailing = await diagnoseAcceptance(acceptanceCmd, firstCheck, acceptanceTimeoutSec * 1000);
          const text = await callAuxLLM({ system: 'You write environment conventions for an autonomous agent. Output only the requested lines.', user: distilPrompt(taskText, firstFailing, firstCheck.output), maxTokens: 400, fallbackToMain: true });
          const rules = parseRules(text);
          for (const rule of rules) {
            // 2026-10-09 leakage critic: a rule may name what the CHECK demands (the convention itself, allowlisted
            // from the failing clauses) but not this task's own literals (artifact_leakage.ts).
            if (leakageCheckEnabled()) {
              const leak = checkLeakage(rule, [taskText], firstFailing);
              if (leak.leaky) { logLine('conventions', `skipped leaky rule (${leak.hits.join(', ')}): ${rule.slice(0, 120)}`); ch.memory.metrics.increment('conventions.leaky_skipped'); continue; }
            }
            const rec = ch.memory.conventions.record({ envKey, rule, source: firstFailing.slice(0, 3).join(' ; ') || firstCheck.output.slice(-300), trigger: taskText });
            if (rec) acceptance.conventions.learned++;
          }
          ch.memory.metrics.increment('conventions.learned', rules.length);
          logLine('conventions', `learned ${rules.length} rule(s) for env=${envKey}: ${rules.join(' | ').slice(0, 300)}`);
        }
      } catch (e) {
        logLine('warn', `conventions learning failed: ${String(e)}`);
      }
    }
    // The acceptance verdict is ground truth the learning judge does not have: record it as the session's case
    // (basis acceptance_cmd) so retrieval and calibration see the real outcome, and count it.
    try {
      ch.memory.metrics.increment(`acceptance.check.${acceptance.passed ? 'pass' : 'fail'}`);
      if (acceptance.repairs > 0) ch.memory.metrics.increment(`acceptance.repair.${acceptance.passed ? 'fixed' : 'unfixed'}`);
      ch.memory.cases.record({
        sessionId,
        goal: taskText,
        trace: [{ toolName: 'acceptance_cmd', ok: acceptance.passed }],
        verdict: acceptance.passed ? 'success' : 'failure',
        basis: 'acceptance_cmd',
        evidence: acceptance.passed
          ? `acceptance check passed after ${acceptance.repairs} repair(s)`
          : `acceptance check failed after ${acceptance.repairs} repair(s): ${check.output.slice(-400)}`,
      });
    } catch (e) {
      logLine('warn', `acceptance case/metrics write failed: ${String(e)}`);
    }
  }

  // Finalize: trigger fact/skill extraction + reflection write-back to memory layer
  try {
    await ch.finalizeSession(sessionId);
  } catch (e) {
    logLine('warn', `finalizeSession failed: ${String(e)}`);
  }

  // Clean shutdown — same order as server gracefulShutdown (closeIdleConsolidator must
  // be awaited before memory.close())
  try { ch.closeSkillWatchers(); } catch { /* ignore */ }
  try { ch.closeScheduler(); } catch { /* ignore */ }
  try { await ch.closeIdleConsolidator(); } catch { /* ignore */ }
  try { await ch.closeAutonomousLoop(); } catch { /* ignore */ }
  try { ch.closeFetchedStore(); } catch { /* ignore */ }
  try { ch.memory.close(); } catch { /* ignore */ }

  const elapsedMs = Date.now() - started;
  const answer = lastOutcome.text ?? finalText;

  // Write outputs to disk
  writeFileSync(join(outputDir, 'answer.txt'), answer, 'utf8');
  writeFileSync(join(outputDir, 'agent.log'), log.join('\n') + '\n', 'utf8');

  return {
    outcomeType: lastOutcome.outcomeType ?? 'unknown',
    text: answer,
    auditEvents: lastAuditEvents,
    authRounds: round,
    elapsedMs,
    acceptance,
  };
}

// ── Main: race run() against hard timeout ────────────────────────────────────

async function main(): Promise<void> {
  const started = Date.now();
  let timer: NodeJS.Timeout | undefined;
  const timeout = new Promise<RunResult>((res) => {
    timer = setTimeout(
      () =>
        res({
          outcomeType: 'timeout',
          text: '',
          auditEvents: 0,
          authRounds: 0,
          elapsedMs: Date.now() - started,
          error: `exceeded --timeout=${timeoutSec}s`,
        }),
      timeoutSec * 1000,
    );
  });

  let result: RunResult;
  try {
    result = await Promise.race([run(), timeout]);
  } catch (e) {
    result = {
      outcomeType: 'error',
      text: '',
      auditEvents: 0,
      authRounds: 0,
      elapsedMs: Date.now() - started,
      error: String((e as Error)?.stack ?? e),
    };
  }
  if (timer) clearTimeout(timer);

  // result.json: run metadata (agent benchmarks and similar evaluators read workspace side effects;
  // this is philont's own run ledger). `usage` (2026-10-10) is the cost column: main-model and aux-model
  // calls and tokens for the whole run, from the adapters' process-wide counters.
  const { adapterStats } = await import('./llm-adapter.js');
  writeFileSync(
    join(outputDir, 'result.json'),
    JSON.stringify(
      {
        sessionId,
        workspace,
        outcomeType: result.outcomeType,
        auditEvents: result.auditEvents,
        authRounds: result.authRounds,
        elapsedMs: result.elapsedMs,
        model: process.env[`${(process.env.LLM_PROVIDER ?? '').toUpperCase()}_MODEL`] ?? null,
        provider: process.env.LLM_PROVIDER ?? null,
        error: result.error ?? null,
        acceptance: result.acceptance ?? null,
        usage: {
          main: { calls: adapterStats.calls, inputTokens: adapterStats.inputTokens, outputTokens: adapterStats.outputTokens, cacheReadTokens: adapterStats.cacheReadTokens },
          aux: { calls: auxStats.calls, inputTokens: auxStats.inputTokens, outputTokens: auxStats.outputTokens },
        },
        finishedAt: new Date().toISOString(),
      },
      null,
      2,
    ),
    'utf8',
  );

  const isTimeout = result.outcomeType === 'timeout';
  const isError = result.outcomeType === 'error' || !!result.error;
  process.stderr.write(
    `[headless] 完成 outcome=${result.outcomeType} auth轮=${result.authRounds} ` +
      `耗时=${Math.round(result.elapsedMs / 1000)}s 产物=${outputDir}\n`,
  );
  if (result.error) process.stderr.write(`[headless] ${result.error}\n`);

  // If timed out, run() may still be hanging — force exit
  process.exit(isTimeout ? 2 : isError ? 1 : 0);
}

void main();
