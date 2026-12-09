# OpenStudio SI Runtime Installation Contract

This contract defines what a Claude, Codex, or future host plugin may assume
about the local OpenStudio SI runtime.

## Required Command

Every distributed plugin starts this command. `installed` plugins expect it on
the user's `PATH`; `marketplace` plugins launch it through `uvx` with an exact
package spec (see Adapter Runtime Modes):

```bash
openstudio-si-mcp
```

The command must start the OpenStudio SI MCP server. The plugin connects to it
with stdio:

```json
{
  "mcpServers": {
    "openstudio_si": {
      "command": "openstudio-si-mcp",
      "args": ["--transport", "stdio"]
    }
  }
}
```

## Runtime Commands

The runtime package provides:

```bash
openstudio-si doctor
openstudio-si install-runtime
openstudio-si repair
```

## Plugin And Runtime Compatibility

An OpenStudio SI plugin contains skills that call MCP tools. A newer plugin can
therefore require MCP tool names or argument shapes that an older runtime does
not provide. Plugin exports include these MCP environment fields:

```text
OPENSTUDIO_SI_PLUGIN_VERSION
OPENSTUDIO_SI_PLUGIN_CONTRACT_VERSION
```

Release **0.4.2** declares contract **`6.0`**. The package version identifies the
release; the contract version identifies the plugin-to-MCP interface baseline.
Contract strings are compared exactly: `5` and `6` do not match `6.0`. A runtime
starts when the contract differs, reports a compatibility notice, and continues
to expose tools that remain compatible. The user should refresh the plugin or
upgrade the runtime before relying on newly added skill workflows.

Contract version `2` requires `runtime_openstudio_status`. Contract version `3`
adds `model_export_geometry_viewer`, required by the standalone geometry-viewer
skill. Contract version `4` adds the personal-learning tools used by the
curate-learning workflow. Contract version `5` adds durable engineering-session,
finding, and checkpoint tools. Contract version `6.0` is the current coordinated
runtime/plugin baseline for the skill-bound SDK release. The version bump alone
does not add planned diagnostic MCP tools. The simulation skill uses its preflight
as an MCP-only workflow and must not fall back to direct OpenStudio, EnergyPlus,
workflow, or SQL commands when the tool or MCP reconnection is unavailable.

Marketplace doctor helpers run:

```bash
openstudio-si doctor \
  --plugin-version <plugin-version> \
  --plugin-contract-version <contract-version>
```

Use this form after exporting a plugin or when repairing a failed MCP
connection. Re-exporting the plugin and upgrading the runtime are the normal
recovery path for a contract mismatch. A host discovers MCP tools when it
starts its server connection; updating a plugin or runtime cannot add a newly
contracted tool to an already-running conversation. After an upgrade, restart
the host or reconnect the MCP server before retrying the workflow.

`doctor` reports `mcp_ready` for the runtime itself and `plugin_ready` when the
selected plugin has no known incompatibility with that running MCP runtime.
`core_ready` is the blocking energy-modeling readiness signal: it additionally
requires supported Python, the OpenStudio Python SDK, and a native OpenStudio
executable that returns a recognized version. A declared contract mismatch
blocks both `plugin_ready` and `core_ready`. An undeclared contract produces a
warning that compatibility cannot be verified, but does not block readiness so
existing marketplace exports without contract metadata remain usable.

`openstudio-si doctor` returns exit code `0` only when `core_ready` is true. It
returns `1` when a core readiness check fails, including a contract mismatch or
a missing/unusable native OpenStudio CLI. Setup automation must treat a
nonzero exit code as not ready for energy modeling; optional MCP capabilities
such as NLR do not affect this result.

`openstudio-si validate-export` validates the structure and presence of
compatibility metadata for any export by default. Use
`--strict-runtime-version` only when an artifact must match the currently
installed runtime exactly.

Expected behavior:

- `openstudio-si doctor`: checks Python, MCP startup, initialized runtime
  storage, SQLite support, package assets, measure registry, and a bounded gzip
  health probe against the resolved versioned SDK documentation bundle. The JSON
  result reports the SDK docs source, path, selected version, and header
  metadata. An invalid `OPENSTUDIO_SDK_DOCS_DIR` raises a warning but does not
  block MCP readiness. When a selected versioned gzip is unavailable, SDK
  lookup falls back to the available default bundle. Doctor also checks
  OpenStudio Python SDK availability, native OpenStudio CLI availability, and
  basic simulation readiness.

OpenStudio SI has a two-part OpenStudio prerequisite:

1. the PyPI `openstudio` Python package, installed as a required dependency of
   `openstudio-si`;
2. the native OpenStudio application/CLI, resolved through `OPENSTUDIO_PATH`, a
   user-confirmed path saved by `openstudio-si configure-openstudio`, or `PATH`.

The MCP runtime resolves an executable `OPENSTUDIO_PATH` first. If it is unset,
it resolves the user-confirmed path saved by `openstudio-si configure-openstudio`.
Finally, it resolves `openstudio` from the MCP server's `PATH` using
`shutil.which("openstudio")`. Use the environment variable to select a
temporary or externally managed override; use `configure-openstudio` to persist
a nonstandard installation or a specific version.

Before a simulation, hosts should call `runtime_openstudio_status`. It reports
the executable path and discovery source from the MCP process itself, not from
the host shell. When unavailable, the simulation workflow performs read-only
platform-specific discovery before offering installation guidance.
Other runtime commands:

- `openstudio-si install-runtime`: creates OpenStudio SI's user-local data folder
  and prints next steps. It does not install the package: in marketplace mode,
  running it through `uvx` is what downloads the pinned runtime into uv's cache.
- `openstudio-si repair`: attempts non-destructive fixes such as rebuilding
  indexes, recreating runtime folders, and explaining missing prerequisites.

## Adapter Runtime Modes

Adapters must support three runtime modes:

| Mode | MCP command | Intended use |
| --- | --- | --- |
| `local` | current Python executable with `-m openstudio_si_mcp.server` | Developer checkout testing. |
| `installed` | `openstudio-si-mcp` | User or enterprise already installed the runtime. |
| `marketplace` | `uv run --no-project --python ">=3.10,<3.14" python -I -c <launcher> --python ">=3.10,<3.14" --from openstudio-si==<plugin-version> --with openstudio==<sdk-version> -- openstudio-si-mcp` plus setup skills | Marketplace/no-code onboarding. Requires only uv. |

`local` mode may reference a source checkout. `installed` and `marketplace`
mode must not require a developer path such as `/Users/...`.

Marketplace mode pins the runtime release to the plugin version, so the plugin
and runtime contracts match as long as that version is a distinct release.
Publish the matching `openstudio-si` release to PyPI before publishing the
plugin export, and bump the package version for every release that changes
runtime behavior or the MCP contract: an export whose pinned version already
exists on PyPI launches that existing release, not the code it was exported
from, and `--reinstall` fetches the same release again. SDK skills run
scripts through the native OpenStudio CLI verified by their skill-local
`scripts/doctor.py`, not through the MCP runtime's Python environment.

The marketplace `.mcp.json` inlines a small standard-library launcher
([adapters/mcp_launcher.py](../adapters/mcp_launcher.py)) instead of calling
`uvx` directly. Inlining avoids plugin-relative paths, which Codex does not
expand in plugin `.mcp.json` files, and keeps the server in the host's working
directory. The launcher checks whether uv can build the pinned environment with
`--offline`. If it can, it starts the server with `uv tool run --offline`; if
not (first launch, or after a plugin upgrade), it runs the same spec online. The
pins are exact, so a cached environment matches its pin; this relies on every
change to the runtime shipping under a new version. `uv run` passes
`-I` so modules in the host's working directory cannot shadow the launcher's
standard-library imports.

`validate-export --runtime-mode marketplace` checks the complete launcher
argument list. It accepts an older export only when its `--from` pin matches the
`OPENSTUDIO_SI_PLUGIN_VERSION` it declares; `--strict-runtime-version` requires
the current release.

### Network and offline behavior

Once setup has filled uv's cache, the marketplace launch starts offline: the
launcher runs cached runtimes with `--offline`. It needs the network only for
the first download and after a plugin upgrade changes the pin.

Plain `uvx` commands, such as setup's `install-runtime` and the doctor, behave
differently. uv rechecks the package index for cached responses that are more
than about 10 minutes old, even for an exact pin with a fully cached runtime:

- Offline users run those commands with `uvx --offline ...` after setup has
  filled uv's cache.
- Organizations with an internal mirror set `UV_DEFAULT_INDEX`. `UV_NO_INDEX`
  alone does not stop `uvx` from contacting PyPI.
- Air-gapped installs also need a Python from 3.10 to 3.13 provided ahead of
  time (an existing system Python, `uv python install 3.12` while connected, or
  `UV_PYTHON_INSTALL_MIRROR`),
  plus a local wheelhouse through `UV_FIND_LINKS`.

With an empty cache and no network, a launch fails after uv's retries (about
30 seconds), which is close to a host's MCP startup timeout.

### Migrating from pipx or pip installs

Older setup flows installed the runtime with pipx or pip under its pre-rename
name, `openstudio-ai`. Marketplace plugins no longer use that installation, but
its `openstudio-ai` command can remain on PATH and report an older version from
a terminal. Users can remove it with `pipx uninstall openstudio-ai` (or `pip uninstall openstudio-ai`) once the
`uvx` setup reports `core_ready: true`.

## Marketplace Setup Contract

Marketplace exports must include setup files that let an SI host guide a
non-programmer through installation.

Claude Code marketplace exports place setup as Claude-native skills:

```text
skills/
  setup-openstudio-si/
    SKILL.md
    scripts/
      doctor_runtime.py
  doctor-openstudio-si/
    SKILL.md
  repair-openstudio-si/
    SKILL.md
```

`doctor_runtime.py` is a standard-library helper, written in every runtime mode,
whose only job is `--core-metadata`: it reads the core plugin's manifest and
`.mcp.json` contract metadata from disk with host Python, without the runtime.
Specialist plugins such as HVAC Modeler use it as their core preflight. Runtime
readiness comes from the pinned `uvx` doctor command, not from this helper.

Codex marketplace exports expose the same setup skills. Do not export root
`commands/` or `installers/` folders for Codex.

Codex does not activate a plugin agent prompt as the main conversation policy.
After enabling the marketplace plugin, users who want plain-language OpenStudio
requests to follow the shared orchestration policy run:

```bash
openstudio-si install codex --target-dir /path/to/codex-project
```

This creates or updates only the marked OpenStudio block in that project's
`AGENTS.md`; it never replaces unrelated project instructions.

The setup workflow should ask the host agent to:

1. Check whether `uvx` is available. If not, ask before installing uv,
   preferring `pipx install uv` when pipx is present. pipx installs only uv,
   never the runtime itself.
2. Prepare the pinned runtime with `uvx ... openstudio-si install-runtime` so
   uv's cache is warm before the host's MCP startup timeout matters. Explain
   its persistent effects and ask for approval first: it downloads about 100 MB
   into uv's cache and creates OpenStudio SI's user-local data folder for model
   workspaces and simulation runs. It does not change project files or other
   Python environments.
3. Run `uvx ... openstudio-si doctor --json` with the plugin version and
   contract.
4. If `plugin_ready` is false, act on the diagnostic codes:
   `runtime_storage_not_ready` means step 2 has not run (run it with approval);
   `plugin_runtime_incompatible` means the cached runtime is stale, so rebuild it
   with `uvx --reinstall ...` after explaining what will happen and receiving
   approval. In marketplace mode the doctor's remediation text names the pinned
   `uvx` commands, because `openstudio-si` is not on PATH.
5. Diagnose a `uv` missing from the PATH that launches the host.
6. Explain the network dependency described above. When a setup or doctor
   command fails offline before printing a result, retry the generated
   `uvx --offline ...` form of that command.
7. Explain failures in normal energy-modeler language.
8. (Codex only.) Warn at the start that setup also enables automatic OpenStudio routing in
   the current project. It is a required completion step, not a separate
   opt-in process. After the runtime is ready, preview
   `openstudio-si install codex --target-dir . --dry-run --force`, then run
   `openstudio-si install codex --target-dir . --force`. The command creates
   `AGENTS.md`, updates its marked block, or appends that block to an unmanaged
   file without replacing existing project instructions.

Organizations that do not install from PyPI configure uv's package index (for
example `UV_DEFAULT_INDEX`) rather than editing the plugin's launch command;
see Network and offline behavior above.
