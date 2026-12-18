---
name: writing-plans
description: Turn an agreed design or settled requirements for a substantial change into ordered implementation steps and verification. Use when preparing an implementation plan or handoff.
---

# Writing plans

Help an implementer understand what to change, in what order, and how to tell it works.

1. Read the agreed design and inspect the affected entry points, files, and tests. Carry forward the user's constraints and scope. Resolve factual gaps from the repo and raise only open decisions that could change the implementation.
2. Order the work by dependency. Name the relevant paths or interfaces and the behavior each step delivers. Group work that must land together, including configuration or migration steps when the change requires them.
3. Give each step a checkable result. Use an existing test or a concrete scenario where possible. Include failure and recovery checks when they affect the requested behavior.
4. Review the plan against the agreed design. Keep settled decisions, assumptions, and any remaining questions clear. Use the requested format and location. When the user asks for a plan, deliver it for review.

Adapted from [Superpowers v7.0.2](https://github.com/obra/superpowers/blob/v7.0.2/skills/writing-plans/SKILL.md) under the [MIT license](../superpowers.LICENSE).
