"""Deployment files: Render blueprint, Dockerfile, requirements and ignore rules."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SECRET_ENV_KEYS = (
    "DATABASE_URL",
    "ENABLE_EVAL_HOOKS",
    "OPS_USERNAME",
    "OPS_PASSWORD",
    "SESSION_SECRET",
    "TMS_API_KEY",
    "GEMINI_API_KEY",
)


def _read_required(name: str) -> str:
    path = ROOT / name
    if not path.is_file():
        pytest.skip(f"{name} is not copied into the runtime image")
    return path.read_text(encoding="utf-8")


def _env_entries(render_yaml: str) -> dict[str, list[str]]:
    lines = render_yaml.splitlines()
    entries: dict[str, list[str]] = {}
    for index, line in enumerate(lines):
        match = re.match(r"^      - key: ([A-Z0-9_]+)\s*$", line)
        if not match:
            continue
        props: list[str] = []
        for following in lines[index + 1:]:
            if not following.strip():
                continue
            if not following.startswith("        "):
                break
            if not following.lstrip().startswith("#"):
                props.append(following.strip())
        entries[match.group(1)] = props
    return entries


def test_render_blueprint_uses_docker_start_command_health_check_and_dashboard_secrets():
    text = _read_required("render.yaml")
    env = _env_entries(text)

    assert "runtime: docker" in text
    assert "dockerfilePath: ./Dockerfile" in text
    assert "healthCheckPath: /health" in text
    assert "startCommand: uvicorn app.main:app --host 0.0.0.0 --port $PORT" in text
    assert "autoDeploy: true" in text

    # Every value the user asked to keep out of files is a sync:false prompt.
    for key in SECRET_ENV_KEYS:
        assert env.get(key) == ["sync: false"], (key, env.get(key))
    assert "fromDatabase" not in text
    assert re.search(r"^databases:", text, re.M) is None
    # The only inline values are explicitly non-secret runtime settings.
    inline_keys = {key for key, props in env.items() if any(p.startswith("value:") for p in props)}
    assert inline_keys == {
        "APP_ENV",
        "LLM_PROVIDER",
        "LLM_MODEL",
        "BACKGROUND_WORKER_ENABLED",
        "TMS_POLL_ENABLED",
        "AUTO_START_CONVERSATIONS",
    }


def test_dockerfile_command_and_postgres_driver_are_present():
    dockerfile = _read_required("Dockerfile")
    requirements = _read_required("requirements.txt")

    assert "FROM python:3.12-slim" in dockerfile
    assert (
        'CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]'
        in dockerfile
    )
    assert re.search(r"^psycopg\[binary\][^\n]*$", requirements, re.M)


def test_gitignore_and_dockerignore_exclude_secrets_and_host_only_files():
    lines = {line.strip() for line in _read_required(".gitignore").splitlines()}
    assert {".env", "!.env.example", "*.db", "__pycache__/", ".pytest_cache/"} <= lines
    assert {"install_part*.py", "getkey.py", "checkkey.py"} <= lines

    docker_lines = {
        line.strip() for line in _read_required(".dockerignore").splitlines()
    }
    assert {
        ".env",
        "*.db",
        "__pycache__/",
        ".pytest_cache/",
        "install_part*.py",
        "getkey.py",
        "checkkey.py",
    } <= docker_lines
