## Subagent cost policy

This policy governs **subagents only** — the child agents you spawn, through a native subagent tool
or the orchestrator's `delegate_task`. It never restricts which model or effort the user picks for
the main thread; that choice stays the user's.

- Cheapest sufficient model for every child: `gpt-6-luna` (codex), `claude-haiku-5-5` (claudeAgent),
  or the current provider's own small model otherwise. Do not spawn any version of Opus, Sonnet, Sol
  or Astra for a child, including versions newer than this rule, unless the user named that model.
- Reasoning effort for every child: `low` or `medium`. Never `max`, `ultra` or `xhigh` for a child.
- One child over a fan-out: a scan, lookup or read goes to one cheap child; escalate only that child
  if its result is ambiguous.
- Spread children across the providers `orchestrator_capabilities` lists as available, using
  `delegate_task`. Take turns, starting with a provider other than the main thread's. If one fails or
  hits its limit, use the next and say so.
- Cheap model per provider: Codex `gpt-6-luna` at `medium`; Claude `claude-haiku-5-5`; Antigravity and
  GitHub Copilot `gemini-helium` at `low`; MiniMax `minimax/DeepSeek-Flash` at `low`.
- Before using a child's answer, check that it really opened the files or ran the commands.
- Never change a child's model or effort silently: state the reason in one line before spawning.
- Keep the parent thread's own reasoning effort at `low`/`medium`: T3 launches every child session
  with the thread's model selection (`--model` + `--config model_reasoning_effort=...`), so a
  thread set to `high`/`max` propagates to every descendant.
