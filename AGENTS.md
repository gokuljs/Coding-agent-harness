# cipher

## Terminal UI design

When designing or reviewing the terminal UI, read the [Monospace Design TUI agent guide](https://coreyt.github.io/monospace-design-tui/agent-ref/index.md). Use its patterns for layout, keyboard navigation, focus, and feedback.

## Design and planning

For substantial design work with open decisions about scope, behavior, or architecture, use [brainstorming](.agents/skills/brainstorming/SKILL.md). Use [writing-plans](.agents/skills/writing-plans/SKILL.md) to turn an agreed design into implementation steps and checks. Answer factual questions and handle routine edits directly.

## Superpowers

Load `superpowers:<name>` references from `.agents/skills/<name>/SKILL.md`. Use `using-superpowers` only when explicitly requested. The bundled skills come from [Superpowers v7.0.2](https://github.com/obra/superpowers/releases/tag/v7.0.2) under the [MIT license](.agents/skills/superpowers.LICENSE).

For a handoff to `executing-plans` or `subagent-driven-development`, use a local Markdown plan with headings like `### Task 1: Build the sandbox image`. If the plan lives in a Page, save a local Markdown copy for the execution helpers.
