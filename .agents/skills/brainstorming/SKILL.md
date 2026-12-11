---
name: brainstorming
description: Shape substantial features and changes with open decisions about scope, behavior, or architecture. Use during design discussions. Handle factual questions and routine edits directly.
---

# Brainstorming

1. Read the relevant repository files and the discussion so far. Identify the outcome, constraints, and decisions already settled. Trace one concrete scenario through the current system when it helps clarify what will change.
2. Answer any immediate question first. Ask one question at a time when the answer would materially change the design and cannot be established from the repository or conversation. Describe the consequence of the choice. Use your judgment for routine decisions.
3. When several approaches fit, compare them against the same scenario and recommend one with its main tradeoff. If there is one clear approach, explain it directly.
4. Summarize the agreed design in terms of behavior, scope, and how to tell it works. Keep unresolved choices distinct from decisions. Use `writing-plans` when the user wants implementation steps for the agreed design.

For example, when designing Cipher's sandbox, establish where the agent loop and tool execution should run before choosing AWS services. A question about what Fargate does can be answered directly.

Adapted from [Superpowers v7.0.2](https://github.com/obra/superpowers/blob/v7.0.2/skills/brainstorming/SKILL.md) under the [MIT license](../superpowers.LICENSE).
