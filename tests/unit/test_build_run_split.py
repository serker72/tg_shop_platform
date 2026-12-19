"""Build/run split: run targets do not rebuild, BUILD=1 switch, pull_policy, GOPROXY, GOMEMLIMIT."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
MAKEFILE = ROOT / "Makefile"
OBS_COMPOSE = ROOT / "docker-compose.obs.yml"
MAIN_COMPOSE = ROOT / "docker-compose.yml"
ENV_EXAMPLE = ROOT / ".env.example"
WAIT_READY = ROOT / "ops" / "scripts" / "wait_ready.sh"

_needs_make = pytest.mark.skipif(shutil.which("make") is None, reason="make is required")


def _make_n(target: str, *params: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["make", "--no-print-directory", "-n", target, "ENV_FILE=.env.example", *params],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@_needs_make
@pytest.mark.parametrize("target", ["up", "obs-up", "agent-up"])
def test_run_targets_do_not_rebuild_by_default(target: str) -> None:
    proc = _make_n(target)
    assert proc.returncode == 0, proc.stderr
    assert "--build" not in proc.stdout, proc.stdout
    if target == "obs-up":
        # prefix before a bare `docker compose` (no load_env define) reaches compose
        assert "COMPOSE_PARALLEL_LIMIT=1" in proc.stdout


@_needs_make
@pytest.mark.parametrize("target", ["up", "obs-up", "agent-up"])
def test_run_targets_rebuild_with_build_1(target: str) -> None:
    proc = _make_n(target, "BUILD=1")
    assert proc.returncode == 0, proc.stderr
    assert "--build" in proc.stdout


@_needs_make
@pytest.mark.parametrize("target", ["up", "agent-up"])
def test_run_targets_export_parallel_limit_to_docker(tmp_path: Path, target: str) -> None:
    """A1: a VAR=1 prefix binds to load_env's `test`, not compose — env must reach docker."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log, env_log = tmp_path / "docker.log", tmp_path / "docker.env"
    stub = bin_dir / "docker"
    stub.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{log}"\n'
        f'printenv COMPOSE_PARALLEL_LIMIT >> "{env_log}" || echo UNSET >> "{env_log}"\n'
        "exit 1\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    data = tmp_path / "data"
    env_file = tmp_path / "stub.env"
    env_file.write_text(
        "PROJECT_NAME=stubproj\nALLOY_SINGLE_HOST=0\nOBS_TEMPO_OTLP_ENDPOINT=tempo:4317\n"
        f"POSTGRES_DATA_DIR={data}/pg\nREDIS_DATA_DIR={data}/redis\n"
        f"RABBITMQ_DATA_DIR={data}/rmq\nMINIO_DATA_DIR={data}/minio\nLOGS_DATA_DIR={data}/logs\n",
        encoding="utf-8",
    )
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    # N1: an externally set COMPOSE_PARALLEL_LIMIT (CI/shell) must not mask an export regression
    env.pop("COMPOSE_PARALLEL_LIMIT", None)
    proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["make", "--no-print-directory", target, f"ENV_FILE={env_file}"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env=env,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    ups = [c for c in calls if c.startswith("compose ") and " up -d" in c]
    assert len(ups) == 1, (calls, proc.stderr)
    assert env_log.read_text(encoding="utf-8").splitlines() == ["1"]


@_needs_make
@pytest.mark.parametrize("target", ["build", "obs-build", "agent-build"])
def test_build_targets_are_sequential(target: str) -> None:
    proc = _make_n(target)
    assert proc.returncode == 0, proc.stderr
    assert "COMPOSE_PARALLEL_LIMIT=1" in proc.stdout
    assert " build" in proc.stdout


@_needs_make
def test_build_flag_injection_is_not_executed(tmp_path: Path) -> None:
    """R3: BUILD='$(shell ...)' must be rejected, never expanded (make >= 4.4 export trap)."""
    marker = tmp_path / "injected"
    proc = _make_n("up", f"BUILD=$(shell touch {marker})")
    assert proc.returncode != 0
    assert not marker.exists()
    assert "BUILD" in proc.stderr


@_needs_make
@pytest.mark.parametrize("value", ["yes", "0", "1 1", "1 1 1"])
def test_build_flag_rejects_non_one(value: str) -> None:
    proc = _make_n("up", f"BUILD={value}")
    assert proc.returncode != 0
    assert "BUILD" in proc.stderr


def test_unexport_build_precedes_any_shell_call() -> None:
    """GNU make >= 4.4 passes exported (expanded) command-line vars to every $(shell)."""
    code = [
        line
        for line in MAKEFILE.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]
    unexport = next(
        (i for i, line in enumerate(code) if line.split()[:2] == ["unexport", "BUILD"]), None
    )
    assert unexport is not None, "`unexport BUILD` not found in Makefile"
    first_shell = next(i for i, line in enumerate(code) if "$(shell" in line)
    assert unexport < first_shell, "`unexport BUILD` must precede the first $(shell ...)"


def test_obs_own_images_pull_policy_never() -> None:
    text = OBS_COMPOSE.read_text(encoding="utf-8")
    assert "pull_policy: build" not in text
    compose = yaml.safe_load(text)
    for svc in ("urgentry", "caddy"):
        assert compose["services"][svc]["pull_policy"] == "never"


def test_docker_events_has_explicit_image() -> None:
    compose = yaml.safe_load(MAIN_COMPOSE.read_text(encoding="utf-8"))
    svc = compose["services"]["docker-events"]
    assert svc["image"] == "${PROJECT_NAME:-tg_shop_platform}-docker-events"


@pytest.mark.parametrize(
    ("service", "var", "default"),
    [
        ("db_update", "DB_UPDATE_MEM_LIMIT", "768m"),
        ("master_bot", "MASTER_BOT_MEM_LIMIT", "512m"),
        ("bot_worker", "BOT_WORKER_MEM_LIMIT", "512m"),
        ("userbot_worker", "USERBOT_WORKER_MEM_LIMIT", "512m"),
    ],
)
def test_app_services_have_per_service_mem_limit(service: str, var: str, default: str) -> None:
    text = MAIN_COMPOSE.read_text(encoding="utf-8")
    assert "APP_MEM_LIMIT" not in text
    compose = yaml.safe_load(text)
    assert "mem_limit" not in compose["x-app"]
    assert compose["services"][service]["mem_limit"] == f"${{{var}:-{default}}}"
    # .env.example must carry the same default as the compose fallback (template/compose drift)
    env_lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
    assert f"{var}={default}" in env_lines, f"{var}={default} missing in .env.example"


def test_wait_ready_waits_for_userbot_worker() -> None:
    assert "services=(master_bot bot_worker userbot_worker)" in WAIT_READY.read_text(
        encoding="utf-8"
    )


def test_urgentry_goproxy_falls_back_on_any_error() -> None:
    compose = yaml.safe_load(OBS_COMPOSE.read_text(encoding="utf-8"))
    goproxy = compose["services"]["urgentry"]["build"]["args"]["GOPROXY"]
    assert goproxy == (
        "${URGENTRY_BUILD_GOPROXY:-https://goproxy.cn|https://proxy.golang.org|direct}"
    )
    dockerfile = (ROOT / "ops" / "observability" / "urgentry" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "ARG GOPROXY=https://goproxy.cn|https://proxy.golang.org|direct" in dockerfile


@pytest.mark.parametrize("service", ["caddy", "urgentry"])
def test_go_builder_has_gomemlimit(service: str) -> None:
    dockerfile = (ROOT / "ops" / "observability" / service / "Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "ARG GO_BUILD_MEMLIMIT=512MiB" in dockerfile
    assert "ENV GOMEMLIMIT=${GO_BUILD_MEMLIMIT}" in dockerfile
