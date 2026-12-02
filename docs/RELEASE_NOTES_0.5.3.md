# OpenStudio SI 0.5.3

- Run the Claude Code evaluation agent and optional DeepEval judge through
  Amazon Bedrock using an API key. Agent and judge models and regions can be
  configured independently.
- Start with the generated minimal Bedrock YAML. Run
  `openstudio-si eval run --config ./eval-run.local.yaml` to find the source and
  cases from the project layout. Add an optional judge in the same file to
  score the captured evidence.
- Preserve explicitly requested MCP settings and Claude model overrides.
  Conflicting shared provider or region settings are diagnosed before launch.
  All judge providers check dependencies and credentials before scoring.

Python 3.10 remains the minimum. OpenStudio SDK 3.11.0, MCP contract 6.0,
harness API 0.1.0, and HVAC Modeler 0.2.0 retain their existing versions.
