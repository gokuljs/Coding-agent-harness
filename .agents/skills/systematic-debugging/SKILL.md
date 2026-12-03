---
name: systematic-debugging
description: Trace an unexpected failure to its cause, test a focused hypothesis, and verify the fix against the original symptom.
---

# Systematic debugging

1. **Reproduce the failure.** Record what you expected, what happened, and the smallest command, existing test, or interaction that exposes the issue. For intermittent failures, record the conditions and frequency before choosing a fix.
2. **Trace the first incorrect state.** Read the complete error and compare the failing path with a working one. Follow the data backward to the first point it differs from what you expect. For terminal UI issues, follow the harness event through the view state to the renderer. Capture the terminal width, emulator, or multiplexer when it changes the result.
3. **Test one hypothesis.** State what evidence would confirm your explanation. Use the smallest observation or reversible change that can distinguish it from other causes. If the evidence disagrees, revise the hypothesis before editing the implementation.
4. **Fix and verify.** Change the code at the source of the failure, remove temporary diagnostics, and rerun the original reproduction and relevant existing checks. Add a focused regression test when the existing checks miss the failure. Report any part of the fix you could not verify.

Use the upstream [root-cause tracing guide](https://github.com/obra/superpowers/blob/v7.0.2/skills/systematic-debugging/root-cause-tracing.md) for failures deep in a call chain. Use [condition-based waiting](https://github.com/obra/superpowers/blob/v7.0.2/skills/systematic-debugging/condition-based-waiting.md) for failures tied to asynchronous timing.

Adapted from [Superpowers v7.0.2](https://github.com/obra/superpowers/blob/v7.0.2/skills/systematic-debugging/SKILL.md) under the MIT license.
