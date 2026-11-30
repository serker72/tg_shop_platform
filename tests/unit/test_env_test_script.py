"""``ops/scripts/env_test.sh``: the test env must point at a ``*_test`` database."""

from __future__ import annotations

import base64
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "ops" / "scripts" / "env_test.sh"


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Subprocess environment without an inherited ``PORT_OFFSET``.

    The tests assert the default offset (20000); an intentional offset must be
    passed explicitly via ``extra`` and never leaks in from the outer shell
    (e.g. ``PORT_OFFSET=-35000 make test-report`` on an acceptance clone).
    """
    env = {k: v for k, v in os.environ.items() if k != "PORT_OFFSET"}
    if extra:
        env.update(extra)
    return env


pytestmark = [
    pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required"),
    pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is required"),
]


def _write_source(tmp_path: Path, *, postgres_db: str | None) -> Path:
    lines = [
        "PROJECT_ENVIRONMENT=loc",
        'PROJECT_NAME="shop"',
        f'PROJECT_DATA_DIR="{tmp_path}/data/shop"',
        "POSTGRES_PORT_HOST=5432",
        "POSTGRES_PASSWORD=dummy-password",
        f"ENCRYPTION_KEY={Fernet.generate_key().decode()}",
    ]
    if postgres_db is not None:
        lines.append(f"POSTGRES_DB={postgres_db}")
    source = tmp_path / "src.env"
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return source


def _run(
    source: Path, target: Path, *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed script path, arguments are tmp files
        ["bash", str(SCRIPT), str(source), str(target)],  # noqa: S607 - bash from PATH
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        timeout=120,
        env=_env() if env is None else env,
    )


def _values(target: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in target.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            result[key] = value.strip('"')
    return result


def test_postgres_db_gets_test_suffix(tmp_path: Path) -> None:
    target = tmp_path / "dst.env"
    result = _run(_write_source(tmp_path, postgres_db='"shop_db"'), target)

    assert result.returncode == 0, result.stderr
    values = _values(target)
    assert values["POSTGRES_DB"] == "shop_db_test"
    assert values["PROJECT_ENVIRONMENT"] == "test"
    assert values["PROJECT_NAME"] == "shop_test"
    assert values["POSTGRES_PORT_HOST"] == "25432"


def test_port_offset_is_explicit_not_inherited(tmp_path: Path) -> None:
    """An intentional offset is set via the subprocess env, never inherited."""
    target = tmp_path / "dst.env"
    result = _run(
        _write_source(tmp_path, postgres_db="shop_db"),
        target,
        env=_env({"PORT_OFFSET": "1000"}),
    )

    assert result.returncode == 0, result.stderr
    assert _values(target)["POSTGRES_PORT_HOST"] == "6432"


@pytest.mark.parametrize(
    ("port", "offset", "shown_offset"),
    [
        ("5432", "-24568", "-24568"),  # negative offset drives the result below 1
        ("0", None, "20000"),  # invalid source port stays rejected with the default offset
    ],
    ids=["negative-offset", "zero-port-default-offset"],
)
def test_port_offset_below_one_is_rejected(
    tmp_path: Path, port: str, offset: str | None, shown_offset: str
) -> None:
    """Ports outside 1..65535 (source or shifted) must fail, not be written."""
    source = _write_source(tmp_path, postgres_db="shop_db")
    source.write_text(
        source.read_text(encoding="utf-8").replace(
            "POSTGRES_PORT_HOST=5432", f"POSTGRES_PORT_HOST={port}"
        ),
        encoding="utf-8",
    )
    target = tmp_path / "dst.env"
    original = b"KEEP=1\n"
    target.write_bytes(original)

    result = _run(source, target, env=_env({"PORT_OFFSET": offset} if offset is not None else None))

    assert result.returncode != 0
    assert f"POSTGRES_PORT_HOST={port} + offset {shown_offset}" in result.stderr
    assert "is outside 1..65535" in result.stderr
    assert target.read_bytes() == original
    assert not (tmp_path / ".dst.env.lock").exists()
    assert {p.name for p in tmp_path.iterdir()} == {"src.env", "dst.env"}


@pytest.mark.parametrize("raw", ["  shop_db  ", '"  shop_db  "'], ids=["bare", "quoted"])
def test_postgres_db_surrounding_spaces_are_trimmed(tmp_path: Path, raw: str) -> None:
    target = tmp_path / "dst.env"
    result = _run(_write_source(tmp_path, postgres_db=raw), target)

    assert result.returncode == 0, result.stderr
    assert 'POSTGRES_DB="shop_db_test"' in target.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("postgres_db", "reason"),
    [
        ("shop_test", "POSTGRES_DB already ends with _test"),
        (None, "POSTGRES_DB is empty"),
        ("   ", "POSTGRES_DB is empty"),
        ('"   "', "POSTGRES_DB is empty"),
        ("' '", "POSTGRES_DB is empty"),
    ],
    ids=["test-suffix", "missing", "blank", "blank-double-quoted", "blank-single-quoted"],
)
def test_bad_postgres_db_is_rejected(tmp_path: Path, postgres_db: str | None, reason: str) -> None:
    target = tmp_path / "dst.env"
    result = _run(_write_source(tmp_path, postgres_db=postgres_db), target)

    assert result.returncode != 0
    assert reason in result.stderr
    assert not target.exists()


# --- --init mode (make env) ---

HEX48 = re.compile(r"^[0-9a-f]{48}$")


def _run_init(source: Path, target: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed script path, arguments are tmp files
        ["bash", str(SCRIPT), "--init", str(source), str(target)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        timeout=120,
        env=_env(),
    )


def _write_template(tmp_path: Path) -> Path:
    source = tmp_path / "example.env"
    source.write_text(
        "\n".join(
            [
                "# comment stays",
                "PROJECT_ENVIRONMENT=stage",
                "PROJECT_DATA_DIR=/opt/tg_shop_platform_data",
                'LOGS_DATA_DIR="${PROJECT_DATA_DIR}/logs"',
                "POSTGRES_PASSWORD=change_me",
                "REDIS_PASSWORD=change_me",
                "MINIO_SECRET_KEY=change_me_min_8_chars",
                "ENCRYPTION_KEY=",
                "POSTGRES_MONITORING_PASSWORD=",
                "MASTER_BOT_TOKEN=",
                "URGENTRY_BOOTSTRAP_PASSWORD=",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return source


def test_init_generates_secrets_and_copies_the_rest(tmp_path: Path) -> None:
    target = tmp_path / "out.env"
    result = _run_init(_write_template(tmp_path), target)

    assert result.returncode == 0, result.stderr
    values = _values(target)
    secrets = [
        values[k]
        for k in (
            "POSTGRES_PASSWORD",
            "REDIS_PASSWORD",
            "MINIO_SECRET_KEY",
            "POSTGRES_MONITORING_PASSWORD",
        )
    ]
    assert all(HEX48.match(s) for s in secrets), secrets
    assert len(set(secrets)) == len(secrets)
    Fernet(values["ENCRYPTION_KEY"].encode())
    assert values["PROJECT_ENVIRONMENT"] == "stage"
    assert values["PROJECT_DATA_DIR"] == "/opt/tg_shop_platform_data"
    assert values["LOGS_DATA_DIR"] == "${PROJECT_DATA_DIR}/logs"
    assert values["MASTER_BOT_TOKEN"] == ""
    assert values["URGENTRY_BOOTSTRAP_PASSWORD"] == ""
    assert "# comment stays" in target.read_text(encoding="utf-8")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert "POSTGRES_PASSWORD" in result.stdout
    assert "MASTER_BOT_TOKEN" in result.stdout
    assert secrets[0] not in result.stdout


def test_init_refuses_existing_target(tmp_path: Path) -> None:
    target = tmp_path / "out.env"
    target.write_text("KEEP=1\n", encoding="utf-8")
    result = _run_init(_write_template(tmp_path), target)

    assert result.returncode != 0
    assert "already exists" in result.stderr
    assert target.read_text(encoding="utf-8") == "KEEP=1\n"


def test_init_does_not_change_default_mode(tmp_path: Path) -> None:
    """Legacy ``env_test.sh <src> <dst>`` still applies the test transformations."""
    target = tmp_path / "dst.env"
    result = _run(_write_source(tmp_path, postgres_db="shop_db"), target)

    assert result.returncode == 0, result.stderr
    assert _values(target)["PROJECT_ENVIRONMENT"] == "test"


def test_init_fails_without_openssl(tmp_path: Path) -> None:
    """No openssl -> non-zero exit, no target, no temp file left behind."""
    out = tmp_path / "out"
    out.mkdir()
    target = out / "x.env"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("realpath", "mktemp", "dirname", "basename", "chmod", "rm", "ln", "tr"):
        found = shutil.which(tool)
        assert found is not None
        (bindir / tool).symlink_to(found)
    bash = shutil.which("bash") or "bash"
    source = _write_template(tmp_path)
    result = subprocess.run(  # noqa: S603 - fixed script path, arguments are tmp files
        [bash, str(SCRIPT), "--init", str(source), str(target)],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        timeout=120,
        env={"PATH": str(bindir)},
    )

    assert result.returncode != 0
    assert not target.exists()
    assert list(out.iterdir()) == []


@pytest.mark.skipif(shutil.which("make") is None, reason="make is required")
def test_make_env_tops_up_missing_keys_and_force(tmp_path: Path) -> None:
    target = tmp_path / "x.env"

    def make(*extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            ["make", "--no-print-directory", "env", f"ENV_FILE={target}", *extra],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            cwd=ROOT,
            timeout=120,
            env=_env(),
        )

    first = make()
    assert first.returncode == 0, first.stderr
    old_pw = _values(target)["POSTGRES_PASSWORD"]

    # Simulate an old .env: a secret key and a plain key are missing, the rest is intact.
    kept = "".join(
        line
        for line in target.read_text(encoding="utf-8").splitlines(keepends=True)
        if not line.startswith(("POSTGRES_MONITORING_PASSWORD=", "GRAFANA_PORT_HOST="))
    )
    target.write_text(kept, encoding="utf-8")

    top_up = make()
    assert top_up.returncode == 0, top_up.stderr
    text = target.read_text(encoding="utf-8")
    assert text.startswith(kept)
    values = _values(target)
    assert values["POSTGRES_PASSWORD"] == old_pw
    assert HEX48.match(values["POSTGRES_MONITORING_PASSWORD"])
    assert values["GRAFANA_PORT_HOST"] == "3000"
    assert "POSTGRES_MONITORING_PASSWORD" in top_up.stdout
    assert values["POSTGRES_MONITORING_PASSWORD"] not in top_up.stdout + top_up.stderr

    again = make()
    assert again.returncode == 0, again.stderr
    assert "nothing to add" in again.stdout
    assert target.read_text(encoding="utf-8") == text

    forced = make("FORCE=1")
    assert forced.returncode == 0, forced.stderr
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert _values(target)["POSTGRES_PASSWORD"] != old_pw
    assert {p.name for p in tmp_path.iterdir()} == {target.name, f".{target.name}.lock"}
    for proc in (first, top_up, again, forced):
        assert old_pw not in proc.stdout + proc.stderr


# --- --merge mode (make env with an existing file) ---


def _run_merge(source: Path, target: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed script path, arguments are tmp files
        ["bash", str(SCRIPT), "--merge", str(source), str(target)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        timeout=120,
        env=_env(),
    )


_EXISTING_ENV = (
    "# custom header stays\n"
    "PROJECT_ENVIRONMENT=prod\n"
    "POSTGRES_PASSWORD=old-kept-password\n"
    "ENCRYPTION_KEY=\n"
    "MASTER_BOT_TOKEN=\n"
)


def _write_merge_source(tmp_path: Path) -> Path:
    source = _write_template(tmp_path)
    with source.open("a", encoding="utf-8") as fh:
        fh.write("CROWDSEC_BOUNCER_KEY=\nAPP_UID=\n")
    return source


def test_merge_appends_missing_keys_and_keeps_existing_bytes(tmp_path: Path) -> None:
    target = tmp_path / "x.env"
    target.write_bytes(_EXISTING_ENV.encode("utf-8"))

    result = _run_merge(_write_merge_source(tmp_path), target)

    assert result.returncode == 0, result.stderr
    assert target.read_bytes().startswith(_EXISTING_ENV.encode("utf-8"))
    values = _values(target)
    # existing keys/values (including empty ones) are never changed
    assert values["PROJECT_ENVIRONMENT"] == "prod"
    assert values["POSTGRES_PASSWORD"] == "old-kept-password"
    assert values["ENCRYPTION_KEY"] == ""
    assert values["MASTER_BOT_TOKEN"] == ""
    # missing plain keys get the template defaults (quotes/${REF} kept)
    assert values["PROJECT_DATA_DIR"] == "/opt/tg_shop_platform_data"
    assert values["LOGS_DATA_DIR"] == "${PROJECT_DATA_DIR}/logs"
    assert values["URGENTRY_BOOTSTRAP_PASSWORD"] == ""
    assert values["APP_UID"] == str(os.getuid())
    # missing secrets are generated, non-empty and distinct
    secrets = [
        values[k] for k in ("REDIS_PASSWORD", "MINIO_SECRET_KEY", "POSTGRES_MONITORING_PASSWORD")
    ]
    assert all(HEX48.match(s) for s in secrets), secrets
    assert len(set(secrets)) == len(secrets)
    assert re.fullmatch(r"[0-9a-f]{64}", values["CROWDSEC_BOUNCER_KEY"])
    assert "# --- added by make env" in target.read_text(encoding="utf-8")
    # report: key names only, never secret values
    assert "REDIS_PASSWORD" in result.stdout
    for key in (
        "REDIS_PASSWORD",
        "MINIO_SECRET_KEY",
        "POSTGRES_MONITORING_PASSWORD",
        "CROWDSEC_BOUNCER_KEY",
    ):
        assert values[key] not in result.stdout + result.stderr


def test_merge_second_run_is_noop(tmp_path: Path) -> None:
    target = tmp_path / "x.env"
    target.write_bytes(_EXISTING_ENV.encode("utf-8"))
    source = _write_merge_source(tmp_path)

    first = _run_merge(source, target)
    assert first.returncode == 0, first.stderr
    data = target.read_bytes()

    second = _run_merge(source, target)
    assert second.returncode == 0, second.stderr
    assert "nothing to add" in second.stdout
    assert target.read_bytes() == data
    assert data.count(b"# --- added by make env") == 1


def test_merge_keeps_bytes_without_trailing_newline(tmp_path: Path) -> None:
    target = tmp_path / "x.env"
    original = b"PROJECT_ENVIRONMENT=prod"  # no trailing newline
    target.write_bytes(original)

    result = _run_merge(_write_merge_source(tmp_path), target)

    assert result.returncode == 0, result.stderr
    assert target.read_bytes().startswith(original)
    assert _values(target)["PROJECT_ENVIRONMENT"] == "prod"


def test_merge_requires_existing_target(tmp_path: Path) -> None:
    target = tmp_path / "absent.env"
    result = _run_merge(_write_template(tmp_path), target)

    assert result.returncode != 0
    assert "not found" in result.stderr
    assert not target.exists()


def test_merge_real_env_example_passes_env_check(tmp_path: Path) -> None:
    target = tmp_path / "real.env"
    target.write_text("PROJECT_NAME=keep-name\n", encoding="utf-8")
    # fake docker: obs_auth.sh must take the "docker unavailable" path (no real container)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    docker.chmod(0o755)
    result = subprocess.run(  # noqa: S603 - fixed script path, arguments are tmp files
        ["bash", str(SCRIPT), "--merge", str(ROOT / ".env.example"), str(target)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        timeout=120,
        env=_env({"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}),
    )

    assert result.returncode == 0, result.stderr
    assert _values(target)["PROJECT_NAME"] == "keep-name"
    check = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "bash",
            str(ROOT / "ops" / "scripts" / "env_check.sh"),
            str(ROOT / ".env.example"),
            str(target),
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        timeout=60,
        env=_env(),
    )
    assert check.returncode == 0, check.stdout + check.stderr


def test_merge_sets_mode_600_before_append(tmp_path: Path) -> None:
    target = tmp_path / "x.env"
    target.write_bytes(_EXISTING_ENV.encode("utf-8"))
    target.chmod(0o644)

    result = _run_merge(_write_merge_source(tmp_path), target)

    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_merge_parallel_runs_append_once(tmp_path: Path) -> None:
    target = tmp_path / "x.env"
    target.write_bytes(_EXISTING_ENV.encode("utf-8"))
    source = _write_merge_source(tmp_path)
    cmd = ["bash", str(SCRIPT), "--merge", str(source), str(target)]
    procs = [
        subprocess.Popen(  # noqa: S603, S607 - fixed script path, arguments are tmp files
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT, env=_env()
        )
        for _ in range(2)
    ]
    outputs = [p.communicate(timeout=120) for p in procs]
    for proc, (_out, err) in zip(procs, outputs, strict=True):
        assert proc.returncode == 0, err
    text = target.read_text(encoding="utf-8")
    assert text.startswith(_EXISTING_ENV)
    assert text.count("# --- added by make env") == 1
    keys = [
        line.split("=", 1)[0]
        for line in text.splitlines()
        if line and not line.startswith("#") and "=" in line
    ]
    assert len(keys) == len(set(keys)), keys


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("x.env", "PROJECT_ENVIRONMENT=test\n"),
        ("x.env.test", "PROJECT_ENVIRONMENT=prod\n"),
        ("x.env", "PROJECT_ENVIRONMENT=test # c\n"),
        ("x.env", "PROJECT_ENVIRONMENT= test \n"),
        ("x.env", 'PROJECT_ENVIRONMENT="test" # c\n'),
    ],
    ids=[
        "test-value",
        "test-name",
        "inline-comment",
        "surrounding-spaces",
        "quoted-inline-comment",
    ],
)
def test_merge_rejects_test_target(tmp_path: Path, name: str, content: str) -> None:
    target = tmp_path / name
    target.write_bytes(content.encode("utf-8"))

    result = _run_merge(_write_template(tmp_path), target)

    assert result.returncode != 0
    assert "make env-test" in result.stderr
    assert target.read_bytes() == content.encode("utf-8")
    assert not (tmp_path / f".{name}.lock").exists()  # rejected before the lock/append


def test_merge_keeps_duplicate_target_keys_untouched(tmp_path: Path) -> None:
    original = _EXISTING_ENV + "POSTGRES_PASSWORD=second-kept-password\n"
    target = tmp_path / "x.env"
    target.write_bytes(original.encode("utf-8"))

    result = _run_merge(_write_merge_source(tmp_path), target)

    assert result.returncode == 0, result.stderr
    assert target.read_bytes().startswith(original.encode("utf-8"))
    lines = [
        line
        for line in target.read_text(encoding="utf-8").splitlines()
        if line.startswith("POSTGRES_PASSWORD=")
    ]
    assert lines == [
        "POSTGRES_PASSWORD=old-kept-password",
        "POSTGRES_PASSWORD=second-kept-password",
    ]


def test_merge_fails_without_openssl(tmp_path: Path) -> None:
    target = tmp_path / "x.env"
    original = _EXISTING_ENV.encode("utf-8")
    target.write_bytes(original)
    target.chmod(0o644)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in (
        "realpath",
        "id",
        "tr",
        "sed",
        "sort",
        "grep",
        "tail",
        "dirname",
        "basename",
        "chmod",
        "flock",
    ):
        found = shutil.which(tool)
        assert found is not None
        (bindir / tool).symlink_to(found)
    bash = shutil.which("bash") or "bash"

    result = subprocess.run(  # noqa: S603 - fixed script path, arguments are tmp files
        [bash, str(SCRIPT), "--merge", str(_write_merge_source(tmp_path)), str(target)],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        timeout=120,
        env={"PATH": str(bindir)},
    )

    assert result.returncode == 1
    assert target.read_bytes() == original
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def _fake_docker_hash(bindir: Path) -> None:
    """Fake docker: ``info`` ok, ``run ... caddy hash-password`` returns a bcrypt-like hash."""
    docker = bindir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "info" ]; then exit 0; fi\n'
        "cat >/dev/null\n"
        "printf '%s\\n' '$2b$12$KIXhGgQ1VvGZ0YQ4nQZ5Yu'\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)


@pytest.mark.parametrize(
    ("user_line", "expected_user"),
    [
        ("", "admin"),  # OBS_AUTH_USER missing: obs_auth.sh appends its default
        ("OBS_AUTH_USER=\n", "admin"),  # documented exception: empty existing -> admin
        ("OBS_AUTH_USER=custom-user\n", "custom-user"),
    ],
    ids=["missing-user", "empty-user-admin", "custom-user-kept"],
)
def test_merge_obs_auth_docker_path_and_user_exception(
    tmp_path: Path, user_line: str, expected_user: str
) -> None:
    source = _write_template(tmp_path)
    with source.open("a", encoding="utf-8") as fh:
        fh.write("OBS_AUTH_USER=\nOBS_AUTH_HASH=\n")
    target = tmp_path / "x.env"
    target.write_bytes((_EXISTING_ENV + user_line).encode("utf-8"))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _fake_docker_hash(bindir)

    result = subprocess.run(  # noqa: S603 - fixed script path, arguments are tmp files
        ["bash", str(SCRIPT), "--merge", str(source), str(target)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        timeout=120,
        env=_env({"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}),
    )

    assert result.returncode == 0, result.stderr
    assert "Generated Caddy Basic Auth" in result.stdout
    values = _values(target)
    assert values["OBS_AUTH_USER"] == expected_user
    assert base64.b64decode(values["OBS_AUTH_HASH"]).decode().startswith("$2b$")
    # the other existing values survive the obs_auth.sh rewrite
    assert values["POSTGRES_PASSWORD"] == "old-kept-password"
    assert values["ENCRYPTION_KEY"] == ""


def test_init_real_env_example(tmp_path: Path) -> None:
    target = tmp_path / "real.env"
    result = _run_init(ROOT / ".env.example", target)

    assert result.returncode == 0, result.stderr
    text = target.read_text(encoding="utf-8")
    values = _values(target)
    assert "change_me" not in "\n".join(values.values())
    Fernet(values["ENCRYPTION_KEY"].encode())
    assert HEX48.match(values["POSTGRES_MONITORING_PASSWORD"])
    assert text.count("\n") == (ROOT / ".env.example").read_text(encoding="utf-8").count("\n")


_TEST_PG_PROFILE = {
    "PG_MEM_LIMIT": "512m",
    "PG_SHARED_BUFFERS": "128MB",
    "PG_EFFECTIVE_CACHE_SIZE": "384MB",
    "PG_MAINTENANCE_WORK_MEM": "64MB",
    "PG_MAX_CONNECTIONS": "50",
    "PG_WORK_MEM": "2MB",
    "PG_AUTOVACUUM_WORK_MEM": "32MB",
}


def test_test_stack_gets_small_postgres_profile(tmp_path: Path) -> None:
    # prod values in the source are overridden, missing ones are added
    source = _write_source(tmp_path, postgres_db="shop")
    with source.open("a", encoding="utf-8") as fh:
        fh.write("PG_MEM_LIMIT=4g\nPG_SHARED_BUFFERS=1GB\nPG_MAX_CONNECTIONS=200\n")
    target = tmp_path / "dst.env"

    result = _run(source, target)

    assert result.returncode == 0, result.stderr
    values = _values(target)
    assert {k: values[k] for k in _TEST_PG_PROFILE} == _TEST_PG_PROFILE
