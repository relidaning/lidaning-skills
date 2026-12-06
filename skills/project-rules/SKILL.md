---
name: project-rules
description: Apply engineering rules when explaining, onboarding to, building, editing, reviewing, configuring, or optimizing executable projects. Trace behavior from entrypoints and apply scoped rules for architecture, layout, configuration, runtime recovery, daily logs, and metric visualizations.
---

# Project rules

Respect user and project constraints. Explanations and reviews are read-only. Keep specific fixes, features, and configuration requests within the affected area. Project-wide optimization includes inspecting and addressing existing file layout, portable configuration, the technology map, and relevant runtime paths. Implement justified moves with their reference updates. Global installation gives no authority over unrelated projects or running services.

- **Understand.** Read project guidance, manifests, and entrypoints. Search by symbol, route, command, event, or setting and trace the real path through callers, logic, dependencies, data ownership, side effects, and tests. Identify the owner, affected consumers, changed invariant, and behavior to preserve. Distinguish observations from assumptions. For onboarding, explanations, or unfamiliar or cross-component work, read [project understanding](references/understanding.md).
- **Design.** Read [architecture guidance](references/architecture.md) for structural work. Assess reuse, contracts, and dependency injection. Implement justified extractions during refactors. Keep durable verified knowledge in the established concepts or architecture guide and link it from agent entrypoints.
- **Organize and configure.** Read [layout and configuration](references/layout-and-config.md) for project-wide optimization or changes to layout, settings, or technology. Keep one authoritative home for files and settings. Separate source, persistent data, and logs. Reuse established layouts, avoid gratuitous package layers, and update dependent paths together. Use portable defaults, explicit precedence, and secret-free tracked examples. Map technologies to their authoritative settings and replacement contracts.
- **Measure and recover.** Read [runtime efficiency and recovery](references/runtime.md) for project-wide optimization or relevant performance, memory, concurrency, or recovery work. Prioritize measured bottlenecks and correctness risks.
- **Log and visualize.** When creating or changing an executable app, including a CLI, script, job, or service, inspect and repair missing or incomplete observability. Follow [application observability](references/observability.md) for persistent daily `<app-root>/logs/YYYY-MM-DD.log` files and documented visualizations derived from them. Reviews report gaps.
- **Verify and report.** Test affected entrypoints, imports, references, and deployment paths. Test config loading from another working directory, precedence, and invalid values in isolation. Keep live data and services out of incidental validation, including paid sessions and production dependencies. Report path moves, updated references, configuration location, checks, and unresolved blockers. For project-wide optimization, explain the layout outcome. Support runtime claims with measurements or observed recovery behavior.

The host must load the skill for its rules to apply.
