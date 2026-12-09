from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from adapters.claude_code_adapter import ClaudeCodeAdapter
from adapters.codex_adapter import CodexAdapter
from adapters.contracts import RUNTIME_MODES, HostAdapterConfig
from adapters.runtime_helpers import (
    marketplace_mcp_args,
    runtime_uvx_command,
)
from harness.plugins import (
    HVAC_PLUGIN_ID,
    PLUGIN_DESCRIPTOR,
    plugin_readiness,
    read_plugin_descriptor,
)
from openstudio_si_mcp.compatibility import (
    PLUGIN_CONTRACT_VERSION,
    evaluate_plugin_compatibility,
    package_version,
    plugin_mcp_environment,
)
from openstudio_si_mcp.runtime.learning_curation import curate_learning
from openstudio_si_mcp.runtime.learning_store import LearningStore
from openstudio_si_mcp.runtime_config import (
    openstudio_version_from_output,
    resolve_openstudio_executable_with_source,
    set_openstudio_path,
    user_data_dir,
)

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 uses the declared tomli dependency.
    import tomli as tomllib


def _version() -> str:
    """Return the installed package version, falling back during source checkout use."""
    return package_version()


def _default_root() -> Path:
    """Return the harness root for source checkout or installed flat-package use."""
    return Path(__file__).resolve().parent


def _user_data_dir() -> Path:
    """Return a cross-platform local data directory."""
    return user_data_dir()


def _command_available(command: str) -> dict[str, Any]:
    """Return simple command availability information for doctor output."""
    path = shutil.which(command)
    if path is None:
        executable_dir = Path(sys.executable).parent
        candidates = [executable_dir / command]
        if os.name == "nt":
            candidates.append(executable_dir / f"{command}.exe")
        for candidate in candidates:
            if candidate.exists():
                path = str(candidate)
                break
    return {"command": command, "available": path is not None, "path": path}


def _launched_by_uvx() -> bool:
    """Whether this process runs in uv's ephemeral `uvx` environment.

    Marketplace plugins start the runtime with `uvx`, which sets `UV` and runs
    from uv's `archive-v0` cache. There, `openstudio-si` is not on the user's
    PATH, so remediation must name the pinned `uvx` command instead.
    """
    return bool(os.getenv("UV")) and "archive-v0" in Path(sys.prefix).parts


def _runtime_command(*args: str) -> str:
    """Return the runtime CLI command a user can run in this installation mode."""
    if _launched_by_uvx():
        return runtime_uvx_command("openstudio-si", *args)
    return shlex.join(["openstudio-si", *args])


def _reinstall_hint() -> str:
    """Return how to rebuild a damaged runtime in this installation mode."""
    if _launched_by_uvx():
        rebuild = runtime_uvx_command("openstudio-si", "install-runtime", reinstall=True)
        return f"Rebuild the cached runtime with `{rebuild}`"
    return f"Reinstall openstudio-si, or run `{_runtime_command('repair')}` if this is an editable development checkout"


def _version_tuple(value: object) -> tuple[int, ...] | None:
    match = re.match(r"\s*(\d+)\.(\d+)", str(value or ""))
    return (int(match.group(1)), int(match.group(2))) if match else None


def _run_probe(command: list[str], *, timeout_seconds: int = 10) -> dict[str, Any]:
    """Run a bounded command probe and return JSON-safe status details."""
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except FileNotFoundError:
        return {"ok": False, "error": "command not found"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timed out after {timeout_seconds} seconds"}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}

    stdout = completed.stdout.strip()
    stderr = completed.stderr.strip()
    return {
        "ok": completed.returncode == 0,
        "returncode": completed.returncode,
        "stdout": stdout[:2000],
        "stderr": stderr[:2000],
    }


def _python_openstudio_probe() -> dict[str, Any]:
    """Check whether the current Python can import the OpenStudio SDK."""
    try:
        import openstudio

        version = None
        if hasattr(openstudio, "openStudioVersion"):
            version = str(openstudio.openStudioVersion())
        return {"ok": True, "version": version}
    except (
        Exception
    ) as exc:  # pragma: no cover - import failures depend on environment.
        return {"ok": False, "error": str(exc)}


def _python_runtime_status() -> dict[str, Any]:
    """Report whether this interpreter meets the published runtime floor."""
    minimum = (3, 10)
    return {
        "executable": sys.executable,
        "version": sys.version.split()[0],
        "minimum_version": ".".join(str(part) for part in minimum),
        "supported": sys.version_info >= minimum,
    }


def _docker_status() -> dict[str, Any]:
    """Return a non-blocking Docker availability check for optional MCPs."""
    command = _command_available("docker")
    if not command["available"]:
        return {"installed": False, "running": False, "command": command}

    probe = _run_probe([command["path"] or "docker", "info"])
    return {
        "installed": True,
        "running": probe["ok"],
        "command": command,
        "probe": probe,
    }


def _nlr_mcp_status() -> dict[str, Any]:
    """Find an optional NLR MCP declaration without changing host configuration."""
    checked_paths: list[str] = []
    codex_config = Path.home() / ".codex" / "config.toml"
    checked_paths.append(str(codex_config))
    if codex_config.is_file():
        try:
            config = tomllib.loads(codex_config.read_text(encoding="utf-8"))
            servers = config.get("mcp_servers")
            if isinstance(servers, dict):
                if "openstudio-mcp" in servers:
                    return {
                        "configured": True,
                        "name": "openstudio-mcp",
                        "source": str(codex_config),
                        "checked_paths": checked_paths,
                    }
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            pass

    try:
        current_directory = Path.cwd()
    except OSError:
        return {"configured": False, "checked_paths": checked_paths}

    for directory in (current_directory, *current_directory.parents):
        mcp_config = directory / ".mcp.json"
        checked_paths.append(str(mcp_config))
        if not mcp_config.is_file():
            continue
        try:
            config = json.loads(mcp_config.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        servers = config.get("mcpServers") if isinstance(config, dict) else None
        if isinstance(servers, dict) and "openstudio-mcp" in servers:
            return {
                "configured": True,
                "name": "openstudio-mcp",
                "source": str(mcp_config),
                "checked_paths": checked_paths,
            }

    return {"configured": False, "checked_paths": checked_paths}


def _optional_capabilities() -> dict[str, Any]:
    """Report optional integrations without making them core setup blockers."""
    docker = _docker_status()
    nlr = _nlr_mcp_status()
    if nlr["configured"] and docker["running"]:
        status = "configured"
        message = "NLR OpenStudio-MCP is configured; reconnect the host to verify it."
    elif nlr["configured"] and not docker["installed"]:
        status = "unavailable"
        message = "NLR OpenStudio-MCP is configured, but Docker is not installed."
    elif nlr["configured"]:
        status = "needs_docker"
        message = "NLR OpenStudio-MCP is configured, but Docker is not running."
    elif not docker["installed"]:
        status = "unavailable"
        message = "Docker is not installed, so NLR OpenStudio-MCP is unavailable."
    elif not docker["running"]:
        status = "unavailable"
        message = (
            "Docker is installed but not running, so NLR OpenStudio-MCP is unavailable."
        )
    else:
        status = "not_configured"
        message = "NLR OpenStudio-MCP is optional and has not been configured."
    return {
        "nlr_openstudio": {
            "blocking": False,
            "status": status,
            "message": message,
            "docker": docker,
            "mcp": nlr,
        }
    }


def _sdk_docs_probe() -> dict[str, Any]:
    """Verify the configured SDK YAML bundle has a readable metadata header."""
    configured_dir = os.getenv("OPENSTUDIO_SDK_DOCS_DIR", "").strip()
    try:
        from openstudio_si_mcp.sdk_docs import OpenStudioSdkDocLookup

        lookup = OpenStudioSdkDocLookup.from_env()
        docs_dir = lookup.docs_dir
        result: dict[str, Any] = {
            "ok": False,
            "configured": docs_dir is not None,
            "source": lookup.source,
            "path": str(docs_dir) if docs_dir else None,
            "selected_version": lookup.selected_version(),
        }
        if lookup.override_path is not None:
            result["override_path"] = str(lookup.override_path)
            result["override_warning"] = lookup.override_warning
        if not lookup.available():
            result["available"] = False
            result["error"] = "The configured SDK documentation bundle is unavailable."
            return result

        result.update(
            {
                "ok": True,
                "available": True,
                "document_probe": lookup.health_probe(),
            }
        )
        return result
    except Exception as exc:  # pragma: no cover - filesystem and YAML failures vary.
        return {
            "ok": False,
            "available": False,
            "configured": bool(configured_dir),
            "source": "environment" if configured_dir else "bundled",
            "path": configured_dir or None,
            "selected_version": None,
            "error": str(exc),
        }


def _check_runtime_assets(root: Path) -> dict[str, Any]:
    """Check package assets that the MCP runtime and exports depend on."""
    required_files = {
        "measure_registry": root / "policy" / "measure_registry.yaml",
        "sdk_recipes": root / "knowledge" / "openstudio_sdk_recipes.md",
        "blackboard_schema": root
        / "blackboard"
        / "schemas"
        / "workflow_state.schema.json",
    }
    required_dirs = {
        "skills": root / "skills",
        "knowledge": root / "knowledge",
        "sdk_index": root / "sdk_index",
        "approved_measures": root / "measures" / "approved",
    }
    files = {
        name: {"path": str(path), "exists": path.is_file()}
        for name, path in required_files.items()
    }
    dirs = {
        name: {"path": str(path), "exists": path.is_dir()}
        for name, path in required_dirs.items()
    }
    missing_files = [name for name, item in files.items() if not item["exists"]]
    missing_dirs = [name for name, item in dirs.items() if not item["exists"]]
    ok = not missing_files and not missing_dirs
    result: dict[str, Any] = {
        "ok": ok,
        "files": files,
        "directories": dirs,
        "missing_files": missing_files,
        "missing_directories": missing_dirs,
    }
    if not ok:
        result["message"] = f"Packaged runtime assets are missing. {_reinstall_hint()}."
    return result


def _runtime_storage_status(workspace_dir: Path) -> dict[str, Any]:
    """Return user runtime storage status without creating directories."""
    data_dir = workspace_dir.parent
    status: dict[str, Any] = {
        "initialized": workspace_dir.is_dir(),
        "data_dir_exists": data_dir.exists(),
        "workspace_dir": str(workspace_dir),
        "writable": None,
        "ok": False,
    }
    if not workspace_dir.exists():
        status["message"] = (
            "Runtime storage is not initialized yet. Run "
            f"`{_runtime_command('install-runtime')}` to create user-local storage."
        )
        return status
    if not workspace_dir.is_dir():
        status["message"] = (
            f"Runtime workspace path exists but is not a directory: {workspace_dir}"
        )
        return status
    try:
        probe = workspace_dir / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        status["writable"] = True
        status["ok"] = True
    except OSError as exc:
        status["writable"] = False
        status["error"] = str(exc)
        status["message"] = f"Runtime storage is not writable: {workspace_dir}"
    return status


def _sqlite_registry_probe() -> dict[str, Any]:
    """Check SQLite support in a temporary directory without touching user data."""
    try:
        with tempfile.TemporaryDirectory(prefix="openstudio-si-doctor-") as tmp:
            db_path = Path(tmp) / "doctor_registry_probe.sqlite"
            with sqlite3.connect(str(db_path)) as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS doctor_probe (id INTEGER PRIMARY KEY)"
                )
                conn.execute("INSERT INTO doctor_probe DEFAULT VALUES")
                conn.execute("SELECT COUNT(*) FROM doctor_probe").fetchone()
        return {"ok": True}
    except (OSError, sqlite3.Error) as exc:
        return {"ok": False, "error": str(exc)}


def _diagnostic(
    code: str,
    severity: str,
    message: str,
    remediation: str,
    detail: str | None = None,
) -> dict[str, str]:
    """Create a stable, user-facing doctor diagnostic."""
    result = {
        "code": code,
        "severity": severity,
        "message": message,
        "remediation": remediation,
    }
    if detail:
        result["detail"] = detail[:1000]
    return result


def _doctor_diagnostics(checks: dict[str, Any]) -> list[dict[str, str]]:
    """Translate low-level checks into actionable user-facing failures."""
    diagnostics: list[dict[str, str]] = []
    if not checks["python"]["supported"]:
        diagnostics.append(
            _diagnostic(
                "python_version_unsupported",
                "error",
                "The current Python version is unsupported for OpenStudio SI.",
                "Install Python 3.10 or newer, then rerun setup with that Python.",
                (
                    f"Found Python {checks['python']['version']}; requires "
                    f"{checks['python']['minimum_version']} or newer."
                ),
            )
        )
    compatibility = checks["plugin_compatibility"]
    if not compatibility["ok"]:
        diagnostics.append(
            _diagnostic(
                "plugin_runtime_incompatible",
                "error",
                compatibility["message"],
                compatibility["remediation"],
                (
                    "Plugin contract "
                    f"{compatibility['plugin_contract_version']}; runtime contract "
                    f"{compatibility['runtime_contract_version']}."
                ),
            )
        )
    elif compatibility["status"] == "not_declared":
        diagnostics.append(
            _diagnostic(
                "plugin_contract_not_declared",
                "warning",
                compatibility["message"],
                compatibility["remediation"],
            )
        )

    mcp_command = checks["commands"]["openstudio_si_mcp"]
    if not mcp_command["available"]:
        diagnostics.append(
            _diagnostic(
                "mcp_command_missing",
                "error",
                "The OpenStudio SI MCP command is not available to this Python environment.",
                "Run the OpenStudio SI setup workflow to install or repair the runtime, then reload or reconnect the plugin.",
            )
        )
    elif not mcp_command["help_probe"].get("ok"):
        probe = mcp_command["help_probe"]
        diagnostics.append(
            _diagnostic(
                "mcp_command_failed",
                "error",
                "The OpenStudio SI MCP command was found but could not start cleanly.",
                "Run the OpenStudio SI setup workflow to reinstall the runtime, then reload or reconnect the plugin.",
                str(
                    probe.get("stderr") or probe.get("error") or "unknown startup error"
                ),
            )
        )

    mcp_startup = checks["mcp_startup"]
    if not mcp_startup["ok"]:
        diagnostics.append(
            _diagnostic(
                "mcp_startup_failed",
                "error",
                "The OpenStudio SI MCP runtime could not initialize its services.",
                "Run the OpenStudio SI setup workflow to repair the runtime. If the issue remains, share the technical detail with your support contact.",
                str(mcp_startup.get("error") or "unknown startup error"),
            )
        )

    storage = checks["runtime_storage"]
    if not storage["ok"]:
        diagnostics.append(
            _diagnostic(
                "runtime_storage_not_ready",
                "error",
                storage.get("message", "OpenStudio SI runtime storage is not ready."),
                f"Run `{_runtime_command('install-runtime')}` to initialize user-local storage.",
                storage.get("error"),
            )
        )

    if not checks["assets"]["ok"]:
        diagnostics.append(
            _diagnostic(
                "runtime_assets_missing",
                "error",
                checks["assets"]["message"],
                f"{_reinstall_hint()}.",
                ", ".join(
                    checks["assets"]["missing_files"]
                    + checks["assets"]["missing_directories"]
                ),
            )
        )

    if not checks["python_openstudio"]["ok"]:
        diagnostics.append(
            _diagnostic(
                "openstudio_python_sdk_unavailable",
                "error",
                "The OpenStudio Python SDK is unavailable, so model editing and measures are not ready.",
                (
                    f"{_reinstall_hint()}, then rerun doctor."
                    if _launched_by_uvx()
                    else "Install the native OpenStudio application, then reinstall "
                    "openstudio-si and rerun doctor."
                ),
                str(checks["python_openstudio"].get("error") or "SDK import failed"),
            )
        )

    sdk_docs = checks["sdk_docs"]
    if not sdk_docs.get("ok"):
        diagnostics.append(
            _diagnostic(
                "sdk_docs_unavailable",
                "warning",
                "The OpenStudio SDK documentation bundle cannot answer SDK lookups.",
                "Remove or correct OPENSTUDIO_SDK_DOCS_DIR. The MCP runtime remains available; when a selected versioned gzip is unavailable, SDK lookup falls back to the available default bundle.",
                str(sdk_docs.get("error") or "SDK docs probe failed"),
            )
        )

    if not checks["openstudio"]["ok"]:
        diagnostics.append(
            _diagnostic(
                "openstudio_command_unavailable",
                "error",
                "The native OpenStudio command is unavailable, so simulations are not ready.",
                "Install OpenStudio, save a confirmed executable with "
                f"`{_runtime_command('configure-openstudio', '--path', '<executable>')}`, "
                "set OPENSTUDIO_PATH, or add openstudio to PATH; then rerun doctor.",
                str(
                    checks["openstudio"].get("error")
                    or "OpenStudio version probe failed"
                ),
            )
        )

    sdk_version = checks["python_openstudio"].get("version")
    cli_version = checks["openstudio"].get("version_probe", {}).get("openstudio_version")
    sdk_release, cli_release = _version_tuple(sdk_version), _version_tuple(cli_version)
    if sdk_release and cli_release and sdk_release > cli_release:
        diagnostics.append(
            _diagnostic(
                "openstudio_sdk_cli_version_mismatch",
                "warning",
                f"The OpenStudio Python SDK ({sdk_version}) used for model edits is newer "
                f"than the native OpenStudio CLI ({cli_version}) used for simulations.",
                f"Install OpenStudio {sdk_release[0]}.{sdk_release[1]} or newer and save it "
                "with "
                f"`{_runtime_command('configure-openstudio', '--path', '<executable>')}`. "
                "Until then, models saved by SDK scripts may load only with version "
                "translation warnings or fail to simulate.",
            )
        )
    return diagnostics


def _doctor_payload(
    *,
    plugin_version: str | None = None,
    plugin_contract_version: str | None = None,
    plugin_dir: Path | None = None,
) -> dict[str, Any]:
    """Collect runtime readiness checks without mutating user models or projects."""
    harness_root = _default_root()
    data_dir = _user_data_dir()
    workspace_dir = data_dir / "workspace"
    checks: dict[str, Any] = {
        "version": _version(),
        "python": _python_runtime_status(),
        "paths": {
            "harness_root": str(harness_root),
            "data_dir": str(data_dir),
            "workspace_dir": str(workspace_dir),
        },
        "commands": {
            "openstudio_si_mcp": _command_available("openstudio-si-mcp"),
            "openstudio": _command_available("openstudio"),
        },
        "imports": {},
        "assets": _check_runtime_assets(harness_root),
        "runtime_storage": _runtime_storage_status(workspace_dir),
        "sqlite_registry": _sqlite_registry_probe(),
        "mcp_startup": {"ok": False},
        "sdk_docs": {},
        "measures": {"ok": False},
        "plugin_compatibility": evaluate_plugin_compatibility(
            plugin_version=plugin_version,
            plugin_contract_version=plugin_contract_version,
        ).to_dict(),
        "python_openstudio": _python_openstudio_probe(),
        "openstudio": {
            "ok": False,
            "required_for": ["model edits", "simulations", "measure execution"],
        },
    }

    try:
        from openstudio_si_mcp.server import BASE_DIR, OpenStudioService, create_server

        checks["imports"]["openstudio_si_mcp"] = {"ok": True, "base_dir": str(BASE_DIR)}
    except (
        Exception
    ) as exc:  # pragma: no cover - exact import failure is environment-specific.
        checks["imports"]["openstudio_si_mcp"] = {"ok": False, "error": str(exc)}
        OpenStudioService = None  # type: ignore[assignment]
        create_server = None  # type: ignore[assignment]

    if create_server is not None:
        try:
            with tempfile.TemporaryDirectory(
                prefix="openstudio-si-mcp-startup-"
            ) as tmp:
                create_server(
                    workspace_root=Path(tmp) / "workspace",
                    learning_db_path=Path(tmp) / "learning.sqlite",
                )
            checks["mcp_startup"] = {"ok": True}
        except (
            Exception
        ) as exc:  # pragma: no cover - environment-specific startup failures.
            checks["mcp_startup"] = {"ok": False, "error": str(exc)}

    mcp_command = checks["commands"]["openstudio_si_mcp"]
    if mcp_command["available"]:
        mcp_probe = _run_probe([mcp_command["path"] or "openstudio-si-mcp", "--help"])
        mcp_command["help_probe"] = mcp_probe
    else:
        mcp_command["help_probe"] = {"ok": False, "error": "command not found"}

    checks["sdk_docs"] = _sdk_docs_probe()

    if OpenStudioService is not None:
        try:
            with tempfile.TemporaryDirectory(prefix="openstudio-si-service-") as tmp:
                service = OpenStudioService(
                    workspace_root=Path(tmp) / "workspace",
                    learning_db_path=Path(tmp) / "learning.sqlite",
                )
                public_measures = service.measure_registry.list_public_specs()
                missing_entrypoints = [
                    spec.measure_id
                    for spec in service.measure_registry._measures.values()
                    if spec.allowed and not spec.entrypoint.exists()
                ]
            checks["measures"] = {
                "ok": bool(public_measures) and not missing_entrypoints,
                "count": len(public_measures),
                "missing_entrypoints": missing_entrypoints,
            }
        except (
            Exception
        ) as exc:  # pragma: no cover - environment-specific service failures.
            checks["measures"] = {"ok": False, "error": str(exc)}

    resolved_openstudio, openstudio_source = resolve_openstudio_executable_with_source()
    checks["commands"]["openstudio"] = {
        "command": resolved_openstudio or "openstudio",
        "available": resolved_openstudio is not None,
        "path": resolved_openstudio,
        "source": openstudio_source,
    }
    checks["openstudio"].update(
        {
            "command": resolved_openstudio or "openstudio",
            "available": resolved_openstudio is not None,
            "path": resolved_openstudio,
            "source": openstudio_source,
        }
    )
    if resolved_openstudio:
        version_probe = _run_probe([resolved_openstudio, "--version"])
        version_output = str(
            version_probe.get("stdout") or version_probe.get("stderr") or ""
        )
        version = openstudio_version_from_output(version_output)
        version_probe["openstudio_version"] = version
        checks["openstudio"]["version_probe"] = version_probe
        checks["openstudio"]["ok"] = version_probe["ok"] and version is not None
        if checks["openstudio"]["ok"] is False:
            checks["openstudio"]["error"] = (
                "The configured executable did not return a recognized OpenStudio "
                "version from `--version`."
            )
    else:
        checks["openstudio"]["error"] = (
            "OpenStudio executable not found. Save a confirmed path with "
            f"`{_runtime_command('configure-openstudio', '--path', '<executable>')}`, "
            "set OPENSTUDIO_PATH, or add openstudio to PATH before model edits or "
            "simulations."
        )

    checks["mcp_ready"] = (
        checks["imports"].get("openstudio_si_mcp", {}).get("ok") is True
        and checks["assets"].get("ok") is True
        and checks["runtime_storage"].get("ok") is True
        and checks["sqlite_registry"].get("ok") is True
        and checks["mcp_startup"].get("ok") is True
        and checks["commands"]["openstudio_si_mcp"].get("help_probe", {}).get("ok")
        is True
        and checks["measures"].get("ok") is True
    )
    checks["simulation_ready"] = (
        checks["mcp_ready"]
        and checks["python"].get("supported") is True
        and checks["python_openstudio"].get("ok") is True
        and checks["openstudio"].get("ok") is True
    )
    checks["core_ready"] = (
        checks["simulation_ready"] and checks["plugin_compatibility"].get("ok") is True
    )
    checks["plugin_ready"] = (
        checks["mcp_ready"] and checks["plugin_compatibility"].get("ok") is True
    )
    checks["ready"] = checks["core_ready"]
    checks["plugins"] = plugin_readiness(checks, plugin_dir)
    checks["optional_capabilities"] = _optional_capabilities()
    checks["diagnostics"] = _doctor_diagnostics(checks)
    return checks


def _print_json_or_text(payload: dict[str, Any], *, as_json: bool) -> None:
    """Print command output as JSON for automation or text for users."""
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=True))
        return

    print(f"OpenStudio SI {payload.get('version', _version())}")
    if "mcp_ready" in payload:
        status = "ready" if payload["mcp_ready"] else "not ready"
        print(f"MCP runtime status: {status}")
    if "core_ready" in payload:
        status = "ready" if payload["core_ready"] else "not ready"
        print(f"Core plugin readiness: {status}")
    if "simulation_ready" in payload:
        sim_status = "ready" if payload["simulation_ready"] else "not ready"
        print(f"OpenStudio execution status: {sim_status}")
    if "paths" in payload:
        print("\nPaths:")
        for key, value in payload["paths"].items():
            print(f"- {key}: {value}")
    if "commands" in payload:
        print("\nCommands:")
        for item in payload["commands"].values():
            found = "found" if item["available"] else "missing"
            suffix = f" at {item['path']}" if item.get("path") else ""
            print(f"- {item['command']}: {found}{suffix}")
    print("\nChecks:")
    check_rows = [
        ("runtime assets", payload.get("assets", {}).get("ok")),
        ("runtime storage", payload.get("runtime_storage", {}).get("ok")),
        ("sqlite registry", payload.get("sqlite_registry", {}).get("ok")),
        ("mcp startup", payload.get("mcp_startup", {}).get("ok")),
        ("measure registry", payload.get("measures", {}).get("ok")),
        ("plugin compatibility", payload.get("plugin_compatibility", {}).get("ok")),
        ("supported Python", payload.get("python", {}).get("supported")),
        ("python openstudio sdk", payload.get("python_openstudio", {}).get("ok")),
        ("sdk docs lookup", payload.get("sdk_docs", {}).get("ok")),
        ("openstudio command", payload.get("openstudio", {}).get("ok")),
    ]
    for name, ok in check_rows:
        if ok is True:
            status = "ok"
        elif name == "plugin compatibility":
            status = "attention required"
        elif ok is False:
            status = "failed"
        else:
            status = "not checked"
        print(f"- {name}: {status}")
    diagnostics = payload.get("diagnostics", [])
    if diagnostics:
        print("\nDiagnostics:")
        for diagnostic in diagnostics:
            print(f"- [{diagnostic['code']}] {diagnostic['message']}")
            print(f"  Next step: {diagnostic['remediation']}")
            if diagnostic.get("detail"):
                print(f"  Technical detail: {diagnostic['detail']}")
    if payload.get("core_ready") is False:
        print(
            "\nOpenStudio SI is not ready for energy modeling. Resolve the blocking "
            "checks above, reconnect the MCP server, and rerun setup."
        )
        storage_message = payload.get("runtime_storage", {}).get("message")
        if storage_message:
            print(f"Runtime storage: {storage_message}")
        asset_message = payload.get("assets", {}).get("message")
        if asset_message:
            print(f"Runtime assets: {asset_message}")
    if payload.get("plugins"):
        print("\nOpenStudio SI plugins:")
        for plugin in payload["plugins"].values():
            print(f"- {plugin['name']} [{plugin['status']}]")
            print(f"  {plugin['description']} {plugin['message']}")
    nlr = payload.get("optional_capabilities", {}).get("nlr_openstudio")
    if nlr:
        print("\nOptional capabilities:")
        print(f"- NLR OpenStudio-MCP: {nlr['status']} — {nlr['message']}")


def _cmd_doctor(args: argparse.Namespace) -> int:
    payload = _doctor_payload(
        plugin_version=args.plugin_version,
        plugin_contract_version=args.plugin_contract_version,
        plugin_dir=args.plugin_dir,
    )
    _print_json_or_text(payload, as_json=args.json)
    return 0 if payload["ready"] else 1


def _cmd_paths(args: argparse.Namespace) -> int:
    payload = {
        "version": _version(),
        "paths": {
            "harness_root": str(_default_root()),
            "data_dir": str(_user_data_dir()),
            "workspace_dir": str(_user_data_dir() / "workspace"),
        },
    }
    _print_json_or_text(payload, as_json=args.json)
    return 0


def _cmd_version(_: argparse.Namespace) -> int:
    print(_version())
    return 0


def _cmd_install_runtime(_: argparse.Namespace) -> int:
    data_dir = _user_data_dir()
    workspace_dir = data_dir / "workspace"
    workspace_dir.mkdir(parents=True, exist_ok=True)
    print("OpenStudio SI runtime installer")
    print("The runtime package is already installed if this command is available.")
    print(f"Initialized runtime workspace at: {workspace_dir}")
    print(f"Run `{_runtime_command('doctor')}` to validate MCP readiness.")
    return 0


def _cmd_configure_openstudio(args: argparse.Namespace) -> int:
    """Persist a user-confirmed OpenStudio executable for future MCP launches."""
    path = args.path.expanduser().resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        print(
            f"OpenStudio path must be an executable file. Received: {path}",
            file=sys.stderr,
        )
        return 2
    version_probe = _run_probe([str(path), "--version"])
    version_output = str(
        version_probe.get("stdout") or version_probe.get("stderr") or ""
    )
    version = openstudio_version_from_output(version_output)
    if not version_probe["ok"] or version is None:
        print(
            "OpenStudio path did not return a recognized OpenStudio version from "
            f"`--version`: {path}",
            file=sys.stderr,
        )
        return 2
    try:
        destination = set_openstudio_path(path)
    except OSError as exc:
        print(
            "Could not save the OpenStudio runtime configuration. Check write "
            f"permissions for the user data directory, then retry: {exc}",
            file=sys.stderr,
        )
        return 2
    print(f"Saved OpenStudio executable: {path.resolve()} ({version})")
    print(f"Runtime configuration: {destination}")
    print(f"Reconnect Claude Code or Codex, then run `{_runtime_command('doctor')}`.")
    return 0


def _cmd_repair(_: argparse.Namespace) -> int:
    data_dir = _user_data_dir()
    (data_dir / "workspace").mkdir(parents=True, exist_ok=True)
    print("OpenStudio SI repair completed non-destructive checks.")
    print(f"Ensured runtime workspace exists at: {data_dir / 'workspace'}")
    print(f"Run `{_runtime_command('doctor')}` for the current readiness report.")
    return 0


def _learning_store() -> LearningStore:
    """Return the user-local learning store shared by MCP and CLI workflows."""
    return LearningStore(_user_data_dir() / "learning.sqlite")


def _print_learning_payload(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=True))
        return
    for key, value in payload.items():
        if isinstance(value, list):
            print(f"{key}: {len(value)}")
            for item in value:
                print(f"- {item.get('candidate_id', item)}")
        else:
            print(f"{key}: {value}")


def _cmd_learning_curate(args: argparse.Namespace) -> int:
    result = curate_learning(
        _learning_store(),
        minimum_script_runs=args.minimum_script_runs,
        include_measures=not args.lessons_only,
    )
    _print_learning_payload(result, as_json=args.json)
    return 0


def _cmd_learning_candidates(args: argparse.Namespace) -> int:
    candidates = _learning_store().list_candidates(
        status=args.status,
        candidate_type=args.candidate_type,
    )
    _print_learning_payload({"candidates": candidates}, as_json=args.json)
    return 0


def _cmd_learning_propose_measures(args: argparse.Namespace) -> int:
    result = curate_learning(
        _learning_store(),
        minimum_script_runs=args.minimum_script_runs,
        include_lessons=False,
    )
    _print_learning_payload(result, as_json=args.json)
    return 0


def _cmd_learning_prune_preview(args: argparse.Namespace) -> int:
    candidates = _learning_store().prune_preview(
        candidate_days=args.candidate_days,
        rejected_days=args.rejected_days,
    )
    _print_learning_payload({"candidates": candidates}, as_json=args.json)
    return 0


def _cmd_learning_prune(args: argparse.Namespace) -> int:
    store = _learning_store()
    candidate_ids = list(args.candidate_id)
    if not candidate_ids:
        candidate_ids = [
            candidate["candidate_id"]
            for candidate in store.prune_preview(
                candidate_days=args.candidate_days,
                rejected_days=args.rejected_days,
            )
        ]
    if not args.yes:
        print(
            "Refusing to prune without --yes. Run learning prune-preview first, then "
            "pass --yes with explicit candidate IDs or the configured retention policy.",
            file=sys.stderr,
        )
        return 2
    deleted = store.prune_candidates(candidate_ids)
    _print_learning_payload({"deleted_candidate_ids": deleted}, as_json=args.json)
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    if args.host == "marketplace":
        return _cmd_export_marketplace(args)

    config = HostAdapterConfig(
        host_name=args.host,
        workspace_root=args.workspace_root,
        runtime_mode=args.runtime_mode,
    )
    if args.host == "claude":
        result = ClaudeCodeAdapter(config).export_plugin(
            args.output_dir,
            plugin_name=args.plugin_name,
            dry_run=args.dry_run,
            force=args.force,
            split_hvac=True,
        )
        print(
            f"{'Would export' if result.dry_run else 'Exported'} Claude plugin: {result.plugin_dir}"
        )
        return 0
    if args.host == "codex":
        result = CodexAdapter(config).export_plugin(
            args.output_dir,
            plugin_name=args.plugin_name,
            dry_run=args.dry_run,
            force=args.force,
            split_hvac=True,
        )
        print(
            f"{'Would export' if result.dry_run else 'Exported'} Codex plugin: {result.plugin_dir}"
        )
        return 0
    raise ValueError(f"Unsupported export host: {args.host}")


def _source_provenance(workspace_root: Path) -> dict[str, object]:
    """Return stable source provenance without embedding local paths or timestamps."""

    def git_output(*command: str) -> str | None:
        try:
            completed = subprocess.run(
                ["git", "-C", str(workspace_root), *command],
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError:
            return None
        if completed.returncode != 0:
            return None
        value = completed.stdout.strip()
        return value or None

    revision = git_output("rev-parse", "HEAD")
    dirty_output = git_output("status", "--porcelain")
    return {
        "revision": revision,
        "dirty": bool(dirty_output) if dirty_output is not None else None,
    }


def _render_marketplace_readme(
    *, plugin_name: str, runtime_mode: str, provenance: dict[str, object]
) -> str:
    """Render the host-neutral release overview for a paired marketplace export."""
    revision = provenance["revision"] or "unavailable"
    return (
        "# OpenStudio SI Plugins\n\n"
        "This repository is a generated marketplace distribution for the OpenStudio SI "
        "runtime. Do not edit generated plugin files here; change the harness source and "
        "re-export instead.\n\n"
        "## Install\n\n"
        "- [Claude Code installation](INSTALL.claude.md)\n"
        "- [Codex installation](INSTALL.codex.md)\n\n"
        "## HVAC upgrade from 0.4.2\n\n"
        "Enable OpenStudio SI HVAC Modeler alongside the core to continue HVAC work. "
        "Claude Code retains the old names through 0.4.x hotfixes. Codex exposes "
        "the HVAC names from the specialist. Reload the host "
        "and recheck any saved plan before applying it.\n\n"
        "## Contents\n\n"
        f"- Claude Code core plugin: `{plugin_name}/`\n"
        f"- Codex core plugin: `plugins/{plugin_name}/`\n"
        f"- HVAC Modeler: `{HVAC_PLUGIN_ID}/` for Claude Code and "
        f"`plugins/{HVAC_PLUGIN_ID}/` for Codex.\n"
        "- Runtime: install or update through the setup workflow after enabling a plugin.\n\n"
        "## Provenance\n\n"
        f"- Package version: `{_version()}`\n"
        f"- MCP interface contract: `{PLUGIN_CONTRACT_VERSION}`\n"
        f"- Runtime mode: `{runtime_mode}`\n"
        f"- Source revision: `{revision}`\n"
        "- Complete machine-readable metadata: [`.generated.json`](.generated.json)\n"
    )


def _cmd_export_marketplace(args: argparse.Namespace) -> int:
    """Export Claude and Codex packages into one publishable marketplace tree."""
    workspace_root = args.workspace_root.resolve()
    output_dir = args.output_dir.resolve()
    claude = ClaudeCodeAdapter(
        HostAdapterConfig(
            host_name="claude",
            workspace_root=workspace_root,
            runtime_mode=args.runtime_mode,
        )
    )
    codex = CodexAdapter(
        HostAdapterConfig(
            host_name="codex",
            workspace_root=workspace_root,
            runtime_mode=args.runtime_mode,
        )
    )

    if args.dry_run:
        claude.export_plugin(
            output_dir,
            plugin_name=args.plugin_name,
            dry_run=True,
            force=args.force,
            split_hvac=True,
        )
        codex.export_plugin(
            output_dir,
            plugin_name=args.plugin_name,
            dry_run=True,
            force=args.force,
            split_hvac=True,
        )
        print(f"Would export paired Claude and Codex marketplace: {output_dir}")
        return 0

    claude.export_plugin(
        output_dir,
        plugin_name=args.plugin_name,
        dry_run=False,
        force=args.force,
        split_hvac=True,
    )
    claude_install = (output_dir / "INSTALL.md").read_text(encoding="utf-8")

    codex.export_plugin(
        output_dir,
        plugin_name=args.plugin_name,
        dry_run=False,
        force=args.force,
        split_hvac=True,
    )
    codex_install = (output_dir / "INSTALL.md").read_text(encoding="utf-8")

    provenance = {
        "schema_version": 1,
        "generator": "openstudio-si export marketplace",
        "package": {"name": "openstudio-si", "version": _version()},
        "plugin": {
            "name": args.plugin_name,
            "mcp_interface_contract_version": PLUGIN_CONTRACT_VERSION,
            "runtime_mode": args.runtime_mode,
        },
        "source": _source_provenance(workspace_root),
    }
    (output_dir / "INSTALL.claude.md").write_text(claude_install, encoding="utf-8")
    (output_dir / "INSTALL.codex.md").write_text(codex_install, encoding="utf-8")
    (output_dir / "INSTALL.md").unlink()
    (output_dir / "README.md").write_text(
        _render_marketplace_readme(
            plugin_name=args.plugin_name,
            runtime_mode=args.runtime_mode,
            provenance=provenance["source"],
        ),
        encoding="utf-8",
    )
    (output_dir / ".generated.json").write_text(
        json.dumps(provenance, indent=2, ensure_ascii=True) + "\n",
        encoding="utf-8",
    )

    validate_args = argparse.Namespace(
        runtime_mode=args.runtime_mode,
        strict_runtime_version=True,
    )
    for plugin_dir in (
        output_dir / args.plugin_name,
        output_dir / "plugins" / args.plugin_name,
        output_dir / HVAC_PLUGIN_ID,
        output_dir / "plugins" / HVAC_PLUGIN_ID,
    ):
        validate_args.path = plugin_dir
        if _cmd_validate_export(validate_args) != 0:
            return 1

    print(f"Exported paired Claude and Codex marketplace: {output_dir}")
    return 0


def _cmd_install_host_guidance(args: argparse.Namespace) -> int:
    """Install host-specific project guidance without exporting a plugin again."""
    if args.host != "codex":
        raise ValueError(f"Unsupported project-guidance host: {args.host}")

    result = CodexAdapter(
        HostAdapterConfig(host_name="codex", workspace_root=args.workspace_root)
    ).install(args.target_dir, dry_run=args.dry_run, force=args.force)
    mode = "Would write" if result.dry_run else "Wrote"
    for action in result.actions:
        print(f"{mode} {action.path} ({action.action})")
        if result.dry_run:
            print(action.content)
    return 0


def _validate_no_developer_paths(plugin_dir: Path) -> list[str]:
    """Return text files in an export that contain hardcoded developer paths."""
    offenders: list[str] = []
    for path in plugin_dir.rglob("*"):
        if not path.is_file() or path.suffix not in {".json", ".md", ".py"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if "/Users/" in text or "\\Users\\" in text:
            offenders.append(str(path.relative_to(plugin_dir)))
    return offenders


def _cmd_validate_export(args: argparse.Namespace) -> int:
    plugin_dir = args.path.resolve()
    if not plugin_dir.exists():
        print(f"Export path does not exist: {plugin_dir}", file=sys.stderr)
        return 1

    if (plugin_dir / PLUGIN_DESCRIPTOR).is_file():
        try:
            read_plugin_descriptor(plugin_dir)
            if (plugin_dir / ".mcp.json").exists():
                raise ValueError("The HVAC plugin uses the core MCP server.")
            if not any(
                (plugin_dir / f".{host}-plugin" / "plugin.json").is_file()
                for host in ("claude", "codex")
            ):
                raise ValueError("Missing host plugin manifest.")
        except (OSError, TypeError, ValueError) as exc:
            print(f"Invalid specialist export: {exc}", file=sys.stderr)
            return 1
        print(f"Export looks valid: {plugin_dir}")
        return 0

    is_claude = (plugin_dir / ".claude-plugin" / "plugin.json").exists()
    required = (
        [
            ".mcp.json",
            "README.md",
            "CONNECTORS.md",
            "skills",
            "agents",
            "settings.json",
            "monitors",
            "bin",
        ]
        if is_claude
        else [
            ".mcp.json",
            "README.md",
            "CONNECTORS.md",
            "skills",
            "skills/openstudio-modeling-orchestrator/SKILL.md",
            "skills/openstudio-sdk-model-editor/references/openstudio_sdk_recipes.md",
            "skills/openstudio-workflow-state/references/blackboard_contract.md",
            "skills/openstudio-workflow-state/references/workflow_state.schema.json",
            "skills/openstudio-workflow-state/references/state_patch.schema.json",
            "skills/propose-measure/references/candidate_measure.schema.json",
            "skills/capture-session-lesson/references/session_lesson.schema.json",
        ]
    )
    missing = [item for item in required if not (plugin_dir / item).exists()]
    if missing:
        print("Export is missing required files or directories:")
        for item in missing:
            print(f"- {item}")
        return 1

    mcp_config = json.loads((plugin_dir / ".mcp.json").read_text(encoding="utf-8"))
    server = mcp_config.get("mcpServers", {}).get("openstudio_si")
    if not isinstance(server, dict):
        print(
            "Export .mcp.json does not define mcpServers.openstudio_si", file=sys.stderr
        )
        return 1

    server_env = server.get("env")
    required_metadata = plugin_mcp_environment().keys()
    if not isinstance(server_env, dict) or any(
        not isinstance(server_env.get(key), str) or not server_env[key]
        for key in required_metadata
    ):
        print(
            "Export MCP configuration is missing the OpenStudio SI plugin compatibility metadata.",
            file=sys.stderr,
        )
        return 1

    if args.runtime_mode == "installed":
        if server.get("command") != "openstudio-si-mcp" or server.get("args") != [
            "--transport",
            "stdio",
        ]:
            print(
                "Installed exports must point to openstudio-si-mcp.",
                file=sys.stderr,
            )
            print(f"Actual: {server}", file=sys.stderr)
            return 1

    if args.runtime_mode == "marketplace":
        # Validate the complete pinned launch. Non-strict mode accepts an older
        # export by pinning the runtime release that export declares; strict mode
        # requires the current release.
        declared_version = server_env.get("OPENSTUDIO_SI_PLUGIN_VERSION")
        expected_args = (
            marketplace_mcp_args()
            if args.strict_runtime_version
            else marketplace_mcp_args(version=declared_version) if declared_version else None
        )
        if server.get("command") != "uv" or expected_args is None or (
            server.get("args") != expected_args
        ):
            print(
                "Marketplace exports must launch openstudio-si-mcp through the uv "
                "launcher with a pinned spec that matches the declared "
                "OPENSTUDIO_SI_PLUGIN_VERSION.",
                file=sys.stderr,
            )
            print(f"Expected args: {expected_args}", file=sys.stderr)
            print(f"Actual: {server}", file=sys.stderr)
            return 1

    if args.strict_runtime_version and any(
        server_env.get(key) != value for key, value in plugin_mcp_environment().items()
    ):
        print(
            "Export compatibility metadata does not match the current runtime version.",
            file=sys.stderr,
        )
        return 1

    if args.runtime_mode == "local":
        args_list = server.get("args", [])
        if server.get("command") != sys.executable or args_list[:2] != [
            "-m",
            "openstudio_si_mcp.server",
        ]:
            print(
                "Local exports must start the source-checkout MCP module.",
                file=sys.stderr,
            )
            return 1

    if args.runtime_mode == "marketplace":
        marketplace_required = (
            [
                "skills/setup-openstudio-si/SKILL.md",
                "skills/setup-openstudio-si/scripts/doctor_runtime.py",
                "skills/doctor-openstudio-si/SKILL.md",
                "skills/repair-openstudio-si/SKILL.md",
            ]
            if is_claude
            else [
                "skills/setup-openstudio-si/SKILL.md",
                "skills/setup-openstudio-si/scripts/doctor_runtime.py",
                "skills/doctor-openstudio-si/SKILL.md",
                "skills/repair-openstudio-si/SKILL.md",
            ]
        )
        missing_marketplace = [
            item for item in marketplace_required if not (plugin_dir / item).exists()
        ]
        if missing_marketplace:
            print("Marketplace export is missing setup files:")
            for item in missing_marketplace:
                print(f"- {item}")
            return 1

        developer_paths = _validate_no_developer_paths(plugin_dir)
        if developer_paths:
            print("Marketplace export contains hardcoded developer paths:")
            for item in developer_paths:
                print(f"- {item}")
            return 1

    print(f"Export looks valid: {plugin_dir}")
    print(f"MCP command: {server.get('command')}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    """Create the OpenStudio SI CLI parser."""
    parser = argparse.ArgumentParser(
        prog="openstudio-si", description="OpenStudio SI runtime CLI"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser(
        "plugin", help="Develop plugins (install openstudio-si[plugin-dev])."
    )

    subparsers.add_parser("eval", help="Run local agent evaluations (install openstudio-si[eval]).")

    doctor = subparsers.add_parser("doctor", help="Check runtime readiness.")
    doctor.add_argument(
        "--json", action="store_true", help="Print machine-readable JSON."
    )
    doctor.add_argument(
        "--plugin-version",
        help="Plugin package version to include in this compatibility check.",
    )
    doctor.add_argument(
        "--plugin-contract-version",
        help="Plugin MCP interface contract version to check.",
    )
    doctor.add_argument(
        "--plugin-dir",
        type=Path,
        help="Check the HVAC Modeler plugin root exposed by the current host.",
    )
    doctor.set_defaults(func=_cmd_doctor)

    paths = subparsers.add_parser("paths", help="Print runtime paths.")
    paths.add_argument(
        "--json", action="store_true", help="Print machine-readable JSON."
    )
    paths.set_defaults(func=_cmd_paths)

    version = subparsers.add_parser(
        "version", help="Print installed OpenStudio SI version."
    )
    version.set_defaults(func=_cmd_version)

    install_runtime = subparsers.add_parser(
        "install-runtime", help="Validate or complete runtime installation."
    )
    install_runtime.set_defaults(func=_cmd_install_runtime)

    configure_openstudio = subparsers.add_parser(
        "configure-openstudio",
        help="Save a confirmed native OpenStudio executable path.",
    )
    configure_openstudio.add_argument(
        "--path",
        type=Path,
        required=True,
        help="Full path to the OpenStudio executable.",
    )
    configure_openstudio.set_defaults(func=_cmd_configure_openstudio)

    repair = subparsers.add_parser(
        "repair", help="Run non-destructive runtime repair checks."
    )
    repair.set_defaults(func=_cmd_repair)

    learning = subparsers.add_parser(
        "learning", help="Curate, inspect, and prune local personal-learning records."
    )
    learning_subparsers = learning.add_subparsers(
        dest="learning_command", required=True
    )

    learning_curate = learning_subparsers.add_parser(
        "curate", help="Create unreviewed lesson and measure candidates from local evidence."
    )
    learning_curate.add_argument("--minimum-script-runs", type=int, default=3)
    learning_curate.add_argument("--lessons-only", action="store_true")
    learning_curate.add_argument("--json", action="store_true")
    learning_curate.set_defaults(func=_cmd_learning_curate)

    learning_candidates = learning_subparsers.add_parser(
        "candidates", help="List local learning candidates."
    )
    learning_candidates.add_argument(
        "--status", choices=["candidate", "approved", "rejected"]
    )
    learning_candidates.add_argument(
        "--candidate-type", choices=["lesson", "measure"]
    )
    learning_candidates.add_argument("--json", action="store_true")
    learning_candidates.set_defaults(func=_cmd_learning_candidates)

    learning_measures = learning_subparsers.add_parser(
        "propose-measures", help="Create candidate measures from repeated successful scripts."
    )
    learning_measures.add_argument("--minimum-script-runs", type=int, default=3)
    learning_measures.add_argument("--json", action="store_true")
    learning_measures.set_defaults(func=_cmd_learning_propose_measures)

    prune_preview = learning_subparsers.add_parser(
        "prune-preview", help="List expired unapproved candidates without deleting them."
    )
    prune_preview.add_argument("--candidate-days", type=int, default=30)
    prune_preview.add_argument("--rejected-days", type=int, default=7)
    prune_preview.add_argument("--json", action="store_true")
    prune_preview.set_defaults(func=_cmd_learning_prune_preview)

    prune = learning_subparsers.add_parser(
        "prune", help="Delete expired or explicitly selected unapproved candidates."
    )
    prune.add_argument("--candidate-id", action="append", default=[])
    prune.add_argument("--candidate-days", type=int, default=30)
    prune.add_argument("--rejected-days", type=int, default=7)
    prune.add_argument("--yes", action="store_true", help="Confirm candidate deletion.")
    prune.add_argument("--json", action="store_true")
    prune.set_defaults(func=_cmd_learning_prune)

    export = subparsers.add_parser("export", help="Export host plugin packages.")
    export.add_argument(
        "host",
        choices=["claude", "codex", "marketplace"],
        help="Host plugin format, or the paired Claude and Codex marketplace, to export.",
    )
    export.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory to write the export into.",
    )
    export.add_argument(
        "--plugin-name", default="openstudio-si", help="Plugin folder/name."
    )
    export.add_argument(
        "--workspace-root",
        type=Path,
        default=_default_root(),
        help="Harness root containing skills, knowledge, prompts, and MCP files.",
    )
    export.add_argument(
        "--runtime-mode", choices=sorted(RUNTIME_MODES), default="installed"
    )
    export.add_argument(
        "--dry-run", action="store_true", help="Preview files without writing."
    )
    export.add_argument(
        "--force", action="store_true", help="Replace an existing plugin folder."
    )
    export.set_defaults(func=_cmd_export)

    install = subparsers.add_parser(
        "install", help="Install host-specific project guidance."
    )
    install.add_argument(
        "host", choices=["codex"], help="Host project guidance to install."
    )
    install.add_argument(
        "--target-dir",
        type=Path,
        required=True,
        help="Codex project directory where AGENTS.md should be created or updated.",
    )
    install.add_argument(
        "--workspace-root",
        type=Path,
        default=_default_root(),
        help="Harness root containing the shared modeler policy.",
    )
    install.add_argument(
        "--dry-run", action="store_true", help="Preview guidance without writing."
    )
    install.add_argument(
        "--force",
        action="store_true",
        help="Append to an existing unmanaged AGENTS.md.",
    )
    install.set_defaults(func=_cmd_install_host_guidance)

    validate = subparsers.add_parser(
        "validate-export", help="Validate an exported plugin directory."
    )
    validate.add_argument(
        "path", type=Path, help="Plugin directory containing .mcp.json."
    )
    validate.add_argument(
        "--runtime-mode",
        choices=sorted(RUNTIME_MODES),
        default="installed",
        help="Runtime mode contract to validate against.",
    )
    validate.add_argument(
        "--strict-runtime-version",
        action="store_true",
        help="Require exported compatibility metadata to match this runtime exactly.",
    )
    validate.set_defaults(func=_cmd_validate_export)

    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for the `openstudio-si` console script."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in {"plugin", "eval"}:
        from openstudio_si.cli import main as plugin_main

        return plugin_main(arguments)
    parser = _build_parser()
    args = parser.parse_args(arguments)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
