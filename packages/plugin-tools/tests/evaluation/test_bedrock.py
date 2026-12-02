"""Exercise Bedrock routing and SDK request signing without a network call."""

import asyncio
import json

import pytest
import yaml
from openstudio_si_harness.evaluation import hosts, judge
from openstudio_si_harness.evaluation.contracts import validate
from openstudio_si_harness.evaluation.deepeval_backend import build_model
from openstudio_si_harness.evaluation.environment import BEDROCK_KEY

REGION = "us-east-1"
MODEL = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
TOKEN = "synthetic-bedrock-api-key"


def settings():
    return {
        "framework": "deepeval",
        "provider": "bedrock",
        "model": MODEL,
        "region": REGION,
        "api_key_env": "SI_JUDGE_KEY",
        "max_output_tokens": 256,
        "temperature": 0.1,
        "cost_per_input_token": 0.000003,
        "cost_per_output_token": 0.000015,
    }


@pytest.mark.parametrize("key_name", [None, "SI_AGENT_KEY"])
def test_claude_bedrock_uses_only_explicit_aws_settings(
    tmp_path, monkeypatch, key_name
):
    effective_key = key_name or BEDROCK_KEY
    monkeypatch.setenv(effective_key, TOKEN)
    unwanted = {
        "ANTHROPIC_API_KEY": "other-api-key",
        "ANTHROPIC_BASE_URL": "https://other.example",
        "AWS_REGION": "us-west-2",
        "AWS_ENDPOINT_URL_BEDROCK_RUNTIME": "https://other.example",
        "CLAUDE_CODE_USE_VERTEX": "1",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
    }
    for key, value in unwanted.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("AWS_PROFILE", "opensearch-profile")
    monkeypatch.setenv("OPENSEARCH_AWS_REGION", "us-west-2")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "approved-haiku-profile")
    monkeypatch.setenv("ANTHROPIC_SMALL_FAST_MODEL", "approved-fast-profile")
    package = tmp_path / "plugin"
    package.mkdir()
    (package / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "opensearch": {
                        "command": "opensearch",
                        "env": {
                            "AWS_PROFILE": "${AWS_PROFILE}",
                            "AWS_REGION": "${OPENSEARCH_AWS_REGION}",
                        },
                    }
                }
            }
        )
    )
    config = {
        "schema_version": "0.1",
        "host": "claude",
        "plugins": ["demo"],
        "agent": {
            "provider": "bedrock",
            "region": REGION,
            "model": MODEL,
            "env": ["ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL"],
        },
    }
    if key_name:
        config["agent"]["api_key_env"] = key_name
    validate("evaluation-run", config)
    monkeypatch.setattr(hosts.shutil, "which", lambda _: "/fake/claude")

    def version(command, cwd, environment, timeout, max_bytes):
        assert command[-1] == "--version"
        assert environment[BEDROCK_KEY] == TOKEN
        return {"returncode": 0, "gaps": [], "stdout": "fake", "stderr": ""}

    monkeypatch.setattr(hosts, "process", version)
    captured = hosts.capture(config, tmp_path, [package], tmp_path, 30)
    env = captured["env"]
    assert env[BEDROCK_KEY] == TOKEN
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert env["AWS_REGION"] == env["AWS_DEFAULT_REGION"] == REGION
    assert not (set(unwanted) - {"AWS_REGION"}) & env.keys()
    assert env["AWS_PROFILE"] == "opensearch-profile"
    assert env["OPENSEARCH_AWS_REGION"] == "us-west-2"
    mcp = json.loads((tmp_path / "mcp.json").read_text())
    assert (
        mcp["mcpServers"]["opensearch"]["env"]["AWS_REGION"]
        == "${OPENSEARCH_AWS_REGION}"
    )
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "approved-haiku-profile"
    assert env["ANTHROPIC_SMALL_FAST_MODEL"] == "approved-fast-profile"
    if key_name:
        assert key_name not in env
    assert TOKEN not in captured["command"]
    assert captured["command"][captured["command"].index("--model") + 1] == MODEL


def test_conflicting_mcp_and_agent_settings_are_reported_before_launch(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(BEDROCK_KEY, TOKEN)
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://example.test")
    monkeypatch.setattr(hosts.shutil, "which", lambda _: "/fake/claude")
    monkeypatch.setattr(
        hosts, "process", lambda *_: pytest.fail("Unexpected host launch")
    )
    package = tmp_path / "plugin"
    package.mkdir()
    (package / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "opensearch": {
                        "command": "opensearch",
                        "env": {"AWS_REGION": "${AWS_REGION}"},
                    }
                }
            }
        )
    )
    config = {
        "host": "claude",
        "agent": {
            "provider": "bedrock",
            "region": REGION,
            "model": MODEL,
            "env": ["ANTHROPIC_BASE_URL"],
        },
    }
    with pytest.raises(ValueError, match="ANTHROPIC_BASE_URL, AWS_REGION") as error:
        hosts.capture(config, tmp_path, [package], tmp_path, 30)
    assert "example.test" not in str(error.value) and "us-west-2" not in str(
        error.value
    )


@pytest.mark.parametrize("provider", ["bedrock", "openai"])
def test_eval_judge_preflights_credentials_before_rejudging(
    tmp_path, monkeypatch, capsys, provider
):
    from openstudio_si_harness.evaluation import cli

    config = (
        settings()
        if provider == "bedrock"
        else {
            "framework": "deepeval",
            "provider": "openai",
            "model": "test",
            "api_key_env": "SI_JUDGE_KEY",
        }
    )
    path = tmp_path / "eval-run.local.yaml"
    path.write_text(yaml.safe_dump({"host": "claude", "judge": config}))
    command = ["judge", "--run", str(tmp_path), "--config", str(path)]
    calls = []

    def rejudge(root, selected):
        calls.append((root, selected))
        return {"status": "passed"}

    monkeypatch.setattr(cli, "rejudge", rejudge)
    monkeypatch.delenv("SI_JUDGE_KEY", raising=False)
    assert cli.main(command) == 2
    assert (
        "Judge credential environment variable is missing: SI_JUDGE_KEY"
        in capsys.readouterr().err
    )
    assert calls == []
    monkeypatch.setenv("SI_JUDGE_KEY", TOKEN)
    assert cli.main(command) == 0
    assert calls == [(tmp_path.resolve(), config)]


@pytest.mark.parametrize("change", ["codex", "no-region", "endpoint"])
def test_invalid_bedrock_agent_config_fails_before_launch(change):
    config = {
        "schema_version": "0.1",
        "host": "claude",
        "plugins": ["demo"],
        "agent": {"provider": "bedrock", "region": REGION, "model": MODEL},
    }
    if change == "codex":
        config["host"] = "codex"
    elif change == "no-region":
        del config["agent"]["region"]
    else:
        config["agent"]["base_url"] = "https://example.test"
    with pytest.raises(ValueError, match="evaluation-run"):
        validate("evaluation-run", config)


@pytest.mark.parametrize("schema", ["evaluation-judge-config", "evaluation-run"])
@pytest.mark.parametrize("change", ["no-region", "endpoint", "only-one-rate"])
def test_bedrock_judge_validates_the_same_fields_in_both_configs(schema, change):
    configuration = settings()
    if change == "no-region":
        del configuration["region"]
    elif change == "endpoint":
        configuration["base_url"] = "https://example.test"
    else:
        del configuration["cost_per_output_token"]
    if schema == "evaluation-run":
        configuration = {
            "schema_version": "0.1",
            "host": "claude",
            "plugins": ["demo"],
            "agent": {"model": "offline"},
            "judge": configuration,
        }
    with pytest.raises(ValueError, match=schema):
        validate(schema, configuration)


def test_judge_worker_receives_bearer_only_in_its_environment(monkeypatch):
    monkeypatch.setenv("AWS_PROFILE", "other-profile")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://other.example")
    monkeypatch.setenv("OPENAI_API_KEY", "other-api-key")

    def process(command, cwd, env, timeout, max_bytes, payload):
        assert env[BEDROCK_KEY] == TOKEN
        assert not {"AWS_PROFILE", "AWS_ENDPOINT_URL", "OPENAI_API_KEY"} & env.keys()
        assert TOKEN not in payload and TOKEN not in command
        assert json.loads(payload)["settings"]["region"] == REGION
        return {"returncode": 0, "gaps": [], "stdout": '{"result":{"ok":true}}'}

    monkeypatch.setattr(judge, "process", process)
    assert judge.invoke(settings(), {"case": "offline"}, TOKEN, 20) == {"ok": True}


def test_deepeval_converse_sends_bearer_auth_without_sigv4(monkeypatch):
    from os import environ

    for name in list(environ):
        if name.startswith("AWS_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv(BEDROCK_KEY, TOKEN)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")

    class Intercepted(Exception):
        pass

    observed = {}

    def before_send(request, **_):
        observed["authorization"] = request.headers["Authorization"]
        observed["url"] = request.url
        observed["payload"] = json.loads(request.body)
        raise Intercepted

    async def converse():
        model = build_model(settings(), None)
        async with model._get_client() as client:
            client.meta.events.register(
                "before-send.bedrock-runtime.Converse", before_send
            )
            await client.converse(
                modelId=MODEL,
                messages=[
                    {"role": "user", "content": [{"text": "Synthetic question"}]}
                ],
                inferenceConfig=model.generation_kwargs,
            )

    with pytest.raises(Intercepted):
        asyncio.run(converse())
    assert observed["authorization"] == ("Bearer " + TOKEN).encode()
    assert f"bedrock-runtime.{REGION}.amazonaws.com" in observed["url"]
    assert observed["payload"]["inferenceConfig"] == {
        "maxTokens": 256,
        "temperature": 0.1,
    }


def test_bedrock_agent_run_redacts_default_key_from_saved_evidence(
    tmp_path, monkeypatch
):
    from .test_host_sessions import host
    from .test_runner import run_fixture

    monkeypatch.setenv(BEDROCK_KEY, TOKEN)
    agent = host(
        tmp_path,
        f"assert os.environ['CLAUDE_CODE_USE_BEDROCK']=='1'\n"
        f"assert os.environ['AWS_REGION']=={REGION!r}\n"
        f"emit({{'type':'assistant','message':{{'content':[{{'type':'text','text':os.environ[{BEDROCK_KEY!r}]}}]}}}})",
    )
    del agent["api_key_env"]
    agent.update(provider="bedrock", region=REGION, model=MODEL)
    result, root, _ = run_fixture(
        tmp_path,
        monkeypatch,
        case_updates={"required_skills": []},
        config_updates={"agent": agent},
    )
    assert result["status"] == "passed"
    assert (
        json.loads((root / "run.json").read_text())["configuration"]["agent"]["region"]
        == REGION
    )
    files = [path for path in root.rglob("*") if path.is_file()]
    assert not any(TOKEN.encode() in path.read_bytes() for path in files)
    assert any(b"[REDACTED]" in path.read_bytes() for path in files)


def test_geval_scores_through_the_native_bedrock_adapter(monkeypatch):
    from aiobotocore.client import AioBaseClient
    from openstudio_si_harness.evaluation.deepeval_backend import evaluate

    monkeypatch.setenv(BEDROCK_KEY, TOKEN)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    calls = []

    async def converse(self, operation_name, params):
        assert operation_name == "Converse" and params["modelId"] == MODEL
        calls.append(params)
        return {
            "output": {
                "message": {
                    "content": [{"text": '{"score":8,"reason":"Matches the fixture."}'}]
                }
            },
            "usage": {"inputTokens": 20, "outputTokens": 10},
        }

    monkeypatch.setattr(AioBaseClient, "_make_api_call", converse)
    result = evaluate(
        settings(),
        {
            "test_case": {
                "input": "Summarize the fixture",
                "actual_output": "Two zones",
            },
            "metrics": [
                {
                    "id": "correctness",
                    "evaluation_params": ["actual_output"],
                    "evaluation_steps": ["Check that the answer says two zones."],
                    "threshold": 0.7,
                }
            ],
        },
        None,
    )
    assert len(calls) == 1
    assert result["metrics"][0]["score"] == 0.8
    assert result["metrics"][0]["passed"]


def test_minimal_generated_yaml_runs_with_config_only(tmp_path, monkeypatch):
    from openstudio_si_harness.evaluation.cli import main
    from openstudio_si_harness.export import export_plugin
    from openstudio_si_harness.generator import init_project

    from .test_runner import fake_claude, write_case

    project = tmp_path / "project"
    init_project(project, identity="eval-demo", license_identifier="MIT")
    source = project / "plugin"
    (source / "evals/cases/layout-demo.json").unlink()
    write_case(source)
    export_plugin(source, project / "dist/plugin")
    config_path = project / "eval-run.local.yaml"
    config_path.write_text((project / "eval-run.example.yaml").read_text())
    (fake_claude(tmp_path)).rename(tmp_path / "claude")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv(BEDROCK_KEY, TOKEN)
    monkeypatch.chdir(tmp_path)

    # Relative paths come from the YAML, even outside the project directory.
    assert main(["run", "--config", str(config_path)]) == 0
    output = project / "outputs/evals/run-001"
    assert (output / "report.md").is_file()
    assert main(["run", "--config", str(config_path)]) == 2
    assert main(["judge", "--run", str(output), "--config", str(config_path)]) == 2
    config_path.write_text(config_path.read_text() + "\npaths:\n  output: next-run\n")
    assert main(["run", "--config", str(config_path)]) == 0
    assert (project / "next-run/report.md").is_file()
    assert main(["run", "--config", str(config_path), "--output", "override"]) == 0
    assert (tmp_path / "override/report.md").is_file()
