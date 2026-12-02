# OpenStudio SI Docs

This folder contains planning, release, architecture, and developer-facing
documentation. Root-level files are kept to operational entry points only:
`README.md`, `HANDOFF.md`, `LICENSE`, `pyproject.toml`, and executable modules.

## Current Docs

- [OSM summary plugin tutorial](PLUGIN_OSM_SUMMARY_TUTORIAL.md): one skill, zero MCP
  servers, SDK evidence, local evaluation and contributor release steps.
- [Plugin publishing](PLUGIN_PUBLISHING.md): central release polling, enrollment,
  source/host verification, scoped PRs, immutable tags and deployment.
- [0.5.3 release notes](RELEASE_NOTES_0.5.3.md). Bedrock evaluation and a minimal run configuration.
- [0.5.2 release notes](RELEASE_NOTES_0.5.2.md). Initialize a plugin inside its project virtual environment.
- [0.5.1 release notes](RELEASE_NOTES_0.5.1.md): OSM summary tutorial and
  central publishing implementation, with deployment still pending.

- [0.5.0 release notes](RELEASE_NOTES_0.5.0.md): core/HVAC separation, contributor
  tools, local evaluation, readiness checks, upgrade guidance and release limits.

- [Plugin readiness](PLUGIN_READINESS.md): draft metadata doctor, capability and
  dependency evidence, explicit selected-runtime profiles/probes, status semantics,
  and remaining MCP/BESD work.

- [Plugin development refactor plan](PLUGIN_DEVELOPMENT_REFACTOR_PLAN.md): ownership,
  contributor tooling, evaluation/readiness contracts, implementation summary and
  remaining marketplace/BESD work.

- [SDK integration and review summary](SDK_INTEGRATION_SUMMARY.md): consolidated
  A–D contracts, completed review fixes, native evidence, reproduction commands
  and the next equipment checkpoint.

- [Skill-bound SDK development summary](SKILL_BOUND_SDK_SUMMARY.md): phases,
  OpenStudio version/routing decisions, VAV source trace, review fixes, verification
  evidence and remaining limits.

- `MULTILAB_WEEK_ONE.md`: practical first-week PNNL checklist and draft NLR/LBNL communication.
- `MULTILAB_ONE_MONTH_PLAN.md`: source-backed PNNL/NLR assessment, proposed lab ownership, integration contract, and September 2026 delivery gates.
- `HARNESS_DETAILS.md`: detailed product architecture and local development map.
- `DEVELOPER_GUIDANCE.md`: developer ownership, module boundaries, and roadmap.
- `PACKAGING_NORTHSTAR.md`: packaging and distribution roadmap.
- `RUNTIME_INSTALLATION_CONTRACT.md`: runtime command contract for plugins.
- `MARKETPLACE_INSTALL_GUIDE.md`: no-code install flow for energy modelers.
- `CLAUDE_DESKTOP_NLR_OPENSTUDIO_MCP.md`: standalone Claude Desktop setup for
  NLR OpenStudio-MCP, including global configuration and Docker mount scope.
- `RELEASE.md`: PyPI/TestPyPI release checklist.
- `ADVANCED_USER_GUIDE.md`: advanced workflow and policy usage.
- `architecture_diagram.md`: sponsor-oriented architecture diagram.

## Schema Notes

The active blackboard schemas live under `blackboard/schemas/` and are exported
by the Claude and Codex adapters. The old root-level `blackboard_schema.json`
was removed because it described an earlier session-level schema and was not
used by runtime code or package exports.

- [Local plugin evaluation](PLUGIN_EVALUATION.md): step-C commands, evidence, model adapters and limits.
