## Subagent cost policy

This policy governs **subagents only** — the child agents you spawn, through a native subagent tool
or the orchestrator's `delegate_task`. It never restricts which model or effort the user picks for
the main thread; that choice stays the user's.

- Match the model to the job. If unsure which kind it is, treat it as labour.
  - **Labour** is anything with a lot of reading or output: routine edits, tests or docs, bulk edits,
    scans, lookups. Start with **Low** tier models; **Medium** tier is allowed for non-trivial multi-file
    coding or bug-fix subagents, and never use Frontier (`Opus 5.6`, `Astra 6.3`, `Gemini Neon`) for labour
    unless the user named that model.
  - **Decisions** are plans, strategy, design choices, architecture, and hard reviews/judging. **Frontier**
    (`claude-opus-5-6`, `gpt-6.3-astra`, `gemini-4-neon`) is allowed here. Spawn one at a time, ask for a
    short answer, and tell it not to do the work itself. Hand the resulting work to Low or Medium.
- **Never omit `target` on `delegate_task`:** always pass an explicit `providerInstanceId`, `model`,
  and `low`/`medium` effort. Never let children silently inherit the parent thread's model or effort.
- **Cap parallel fan-out:** default max **4 concurrent children** (never launch dozens at once). For
  repo-wide audits or mapping, run deterministic local tools first (`graphify update`, `rg`,
  Python/AST) instead of paying LLMs to read every file.
- **No native Codex subagents for bulk work:** route bulk reads and audits through `delegate_task`
  with explicit cheap models across providers (prefer non-Codex providers when Codex quota is tight).
- Reasoning effort for every child: `low` or `medium` (Frontier decision/review children may use `medium` or
  `high` when needed). Never `max`, `ultra` or `xhigh` for a child.
- One child over a fan-out: a scan, lookup or read goes to one Low-tier child; escalate to Medium only if
  its result is ambiguous or multi-file implementation fails.
- Spread children across the providers `orchestrator_capabilities` lists as available, using
  `delegate_task`. For labour, start with MiniMax and Antigravity, then take turns with the others. If
  one fails or hits its limit, use the next and say so.
- **Low tier** per provider: MiniMax `minimax/DeepSeek-Flash` at `low`; Antigravity `gemini-4-hydrogen` /
  `gemini-helium` at `low`; GitHub Copilot `gemini-helium` at `low` (or `cliproxyapi/gpt-6-luna`); Codex
  `gpt-6-luna` at `medium`; Claude `claude-haiku-5-5`.
- **Medium tier** per provider (non-trivial coding subagents, coordinators, escalated retries): MiniMax
  `minimax/MiniMax-M4`; Antigravity `gemini-4-carbon`; GitHub Copilot `claude-sonnet-5.6`; Codex
  `gpt-6.2-sol`; Claude `claude-sonnet-5-6` (all at `low` or `medium`).
- **Frontier tier** (Decisions / Planners / Judgers only): Claude `claude-opus-5-6`, Codex `gpt-6.3-astra`,
  Antigravity `gemini-4-neon` (`medium` or `high`).
- Before using a child's answer, check that it really opened the files or ran the commands.
- Never change a child's model or effort silently: state the reason in one line before spawning.
- Keep the parent thread's own reasoning effort at `low`/`medium`: T3 launches every child session
  with the thread's model selection (`--model` + `--config model_reasoning_effort=...`), so a
  thread set to `high`/`max` propagates to every descendant.

## Skills

- When a skill asks for a sub-agent or background agent, or names a native agent tool, and `delegate_task` is available,
  use `delegate_task` with an explicit `target`, under the policy above.
- For coding work, load the `ponytail` skill unless it is already active.
