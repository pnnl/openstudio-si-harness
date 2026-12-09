"""Shared marketplace runtime launch commands and setup guidance for host adapters."""

from __future__ import annotations

import shlex
import shutil
from pathlib import Path

from openstudio_si_mcp.compatibility import PLUGIN_CONTRACT_VERSION, package_version

STANDARDS_SERVER_NAME = "building_energy_standards"
STANDARDS_SERVER_COMMAND = "besd-mcp"


def optional_mcp_servers(runtime_mode: str) -> dict[str, dict[str, object]]:
    """Return optional companion MCP servers available on this machine.

    The building energy standards server ships in the optional ``standards``
    extra. It is registered only when ``besd-mcp`` is on PATH, and never for
    marketplace exports, where the command cannot be verified at export time.
    """
    if runtime_mode == "marketplace" or not shutil.which(STANDARDS_SERVER_COMMAND):
        return {}
    return {
        STANDARDS_SERVER_NAME: {
            "command": STANDARDS_SERVER_COMMAND,
            "args": ["--transport", "stdio"],
        }
    }

# Marketplace plugins launch the runtime through `uvx` with an exact package spec,
# so the plugin, MCP server, and SDK-script interpreter all come from one pinned,
# isolated environment.
RUNTIME_PYTHON_VERSION = ">=3.10,<3.14"
# Keep in step with the `openstudio` version in uv.lock (enforced by tests).
OPENSTUDIO_PYTHON_SDK_VERSION = "3.11.0"


def runtime_uvx_options(*, version: str | None = None) -> list[str]:
    """Return the `uvx` options that select the pinned runtime environment.

    The spec is always exact: `version` defaults to this package's version, and
    export validation passes the version a plugin declares so historical exports
    can be checked exactly.
    """
    return [
        "--python",
        RUNTIME_PYTHON_VERSION,
        "--from",
        f"openstudio-si=={version or package_version()}",
        "--with",
        f"openstudio=={OPENSTUDIO_PYTHON_SDK_VERSION}",
    ]


def runtime_uvx_args(command: str, *, version: str | None = None) -> list[str]:
    """Return `uvx` arguments that run a runtime console script from the pinned spec."""
    return [*runtime_uvx_options(version=version), command]


def runtime_uvx_command(
    command: str, *args: str, reinstall: bool = False, offline: bool = False
) -> str:
    """Return a copyable shell command for a runtime console script via `uvx`.

    `offline` runs from uv's cache without contacting the package index. It is a
    `uvx` flag rather than `UV_OFFLINE=1` so the command works in every shell,
    and it must precede the console script, or the script would receive it.
    """
    options = [
        *(["--offline"] if offline else []),
        *(["--reinstall"] if reinstall else []),
    ]
    return shlex.join(["uvx", *options, *runtime_uvx_args(command), *args])


def runtime_doctor_command(*, offline: bool = False) -> str:
    """Return the doctor command that checks this plugin against its runtime."""
    return runtime_uvx_command(
        "openstudio-si",
        "doctor",
        "--json",
        "--plugin-version",
        package_version(),
        "--plugin-contract-version",
        PLUGIN_CONTRACT_VERSION,
        offline=offline,
    )

MCP_LAUNCHER_PATH = Path(__file__).with_name("mcp_launcher.py")


def mcp_launcher_source() -> str:
    """Return the standard-library launcher that prefers uv's cache."""
    return MCP_LAUNCHER_PATH.read_text(encoding="utf-8")


def marketplace_mcp_args(*, version: str | None = None) -> list[str]:
    """Return the complete marketplace `uv` argument list for the MCP server.

    `uv run` finds an in-range Python for the launcher (downloading one only if
    none exists); `-I` keeps modules in the host's working directory from
    shadowing the standard library. The launcher then runs the pinned
    `uv tool run` spec offline when cached, online otherwise. `version` is
    optional only because it defaults to this package's exact version.
    """
    return [
        "run",
        "--no-project",
        "--python",
        RUNTIME_PYTHON_VERSION,
        "python",
        "-I",
        "-c",
        mcp_launcher_source(),
        *runtime_uvx_options(version=version),
        "--",
        "openstudio-si-mcp",
        "--transport",
        "stdio",
    ]


def marketplace_runtime_spec(args: list[str]) -> list[str]:
    """Return the pinned `uv tool run` options embedded in marketplace MCP args."""
    return list(args[args.index("-c") + 2 : args.index("--")])


def marketplace_mcp_server_config(env: dict[str, str]) -> dict[str, object]:
    """Return the marketplace MCP server launch config shared by all hosts."""
    return {"command": "uv", "args": marketplace_mcp_args(), "env": env}


def prepare_runtime_guidance(host: str) -> str:
    """Setup-skill text for the runtime preparation step, including its side effects."""
    install = runtime_uvx_command("openstudio-si", "install-runtime")
    return (
        f"Prepare the runtime with `{install}`. Before running it, tell the user what "
        "it changes and ask for approval: it downloads about 100 MB (the pinned runtime "
        "and its own Python) into uv's cache, and it creates OpenStudio SI's user-local "
        "data folder, which holds model workspaces and simulation runs; the command "
        "prints that folder's location. It does not change project files or any other "
        "Python environment. Use a long command timeout. Filling uv's cache lets the MCP "
        f"server start within {host}'s startup timeout.\n"
    )


def doctor_triage_guidance() -> str:
    """How to act on `plugin_ready: false` without misreading a fresh machine."""
    install = runtime_uvx_command("openstudio-si", "install-runtime")
    rebuild = runtime_uvx_command("openstudio-si", "install-runtime", reinstall=True)
    offline_doctor = runtime_doctor_command(offline=True)
    offline_install = runtime_uvx_command("openstudio-si", "install-runtime", offline=True)
    return (
        "If the doctor reports `plugin_ready: false`, read its `diagnostics` codes "
        "before acting. `runtime_storage_not_ready` means the runtime has not been "
        f"prepared yet: with approval, run `{install}`. "
        "`plugin_runtime_incompatible` (or `plugin_compatibility.ok: false`) means uv's "
        "cached runtime is stale or damaged: explain that in normal energy-modeler "
        f"language and ask before rebuilding it with `{rebuild}`. For any other code, "
        "follow that diagnostic's `remediation`. If a `uvx` setup or doctor command "
        "itself fails before printing a result, with a network or package-index error "
        "after about 30 seconds, the machine is probably offline. Once setup has filled "
        f"uv's cache, retry with `{offline_doctor}` or `{offline_install}`. These run "
        "from the cache without contacting the package index; if they report that the "
        "requirements are unsatisfiable, the runtime is not cached yet and setup needs "
        "the network once.\n"
    )


def offline_guidance(host: str) -> str:
    """Explain when the marketplace launch and setup commands need the network."""
    return (
        "Explain that after setup has filled uv's cache, the MCP server starts from that "
        "cache without network access; it needs the network only for the first download "
        "and after a plugin upgrade. The `uvx` setup and doctor commands still recheck "
        "the package index about every 10 minutes, so when the user runs them offline, "
        "add `--offline` immediately after `uvx`, before any other option, as in "
        f"`{runtime_doctor_command(offline=True)}`. Organizations with an internal "
        "package mirror can set `UV_DEFAULT_INDEX` in the environment that launches "
        f"{host}. Do not edit `.mcp.json` for this.\n"
    )


def write_runtime_doctor(directory: Path) -> None:
    """Write the core plugin's disk-only metadata helper.

    Specialist plugins such as HVAC Modeler run this with host Python to check the
    core plugin before the runtime exists; runtime readiness itself comes from
    `runtime_doctor_command`.
    """
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "doctor_runtime.py").write_text(
        render_doctor_runtime_script(), encoding="utf-8"
    )


def render_doctor_runtime_script() -> str:
    """Render the standard-library helper that reads core plugin metadata from disk."""
    return '''"""Read the OpenStudio SI core plugin's version and contract from disk.

This helper never starts the runtime or an MCP server, so specialist plugins can
check the core plugin before the runtime is prepared. Check runtime readiness with
the doctor command in the doctor-openstudio-si skill.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

PLUGIN_VERSION = "__OPENSTUDIO_SI_PLUGIN_VERSION__"
PLUGIN_CONTRACT_VERSION = "__OPENSTUDIO_SI_PLUGIN_CONTRACT_VERSION__"


def core_metadata() -> dict[str, object]:
    """Read the colocated host manifest and MCP declaration without starting a service."""
    core = Path(__file__).resolve().parents[3]
    try:
        manifest_path = next(
            core / f".{host}-plugin" / "plugin.json"
            for host in ("claude", "codex")
            if (core / f".{host}-plugin" / "plugin.json").is_file()
        )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        config = json.loads((core / ".mcp.json").read_text(encoding="utf-8"))
        metadata = config["mcpServers"]["openstudio_si"]["env"]
        version = metadata["OPENSTUDIO_SI_PLUGIN_VERSION"]
        contract = metadata["OPENSTUDIO_SI_PLUGIN_CONTRACT_VERSION"]
        if (
            manifest["name"] != "openstudio-si"
            or version != manifest["version"]
            or version != PLUGIN_VERSION
            or contract != PLUGIN_CONTRACT_VERSION
        ):
            raise ValueError("Core plugin manifest, MCP declaration, and doctor disagree.")
    except StopIteration:
        return {"ok": False, "error": "Core host plugin manifest is missing."}
    except (OSError, KeyError, TypeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "plugin_version": version, "plugin_contract_version": contract}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read OpenStudio SI core plugin metadata from disk."
    )
    parser.add_argument(
        "--core-metadata",
        action="store_true",
        help="Report the core plugin version and MCP contract (the only mode).",
    )
    parser.parse_args()
    payload = core_metadata()
    print(json.dumps(payload, indent=2))
    return 0 if payload["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
'''.replace("__OPENSTUDIO_SI_PLUGIN_VERSION__", package_version()).replace(
        "__OPENSTUDIO_SI_PLUGIN_CONTRACT_VERSION__", PLUGIN_CONTRACT_VERSION
    )


def hvac_doctor_guidance(core_metadata_helper: str) -> str:
    """Doctor-skill text for reporting core and HVAC Modeler plugin readiness.

    `core_metadata_helper` is how the host's skill text locates the setup skill's
    `doctor_runtime.py`.
    """
    return (
        "If the current host exposes `hvac-modeler`, append `--plugin-dir` with the "
        "root containing its `skills/` directory to the doctor command. Report each "
        "entry in the doctor's `plugins`, including its description, status, and "
        "diagnostic message. A directory path checks package files and runtime "
        "compatibility; use this session's available skills to confirm that the host "
        "loaded the plugin. For local HVAC work when the runtime is unavailable, run "
        f"{core_metadata_helper} with host Python and `--core-metadata`, then run the "
        "selected capability's local preflight.\n"
    )
