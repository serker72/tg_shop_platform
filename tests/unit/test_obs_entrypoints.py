"""Render entrypoints of docker-compose.obs.yml: Alertmanager config, Prometheus flags.

Follow-up round 3 (task-18): ALERT_TELEGRAM_BOT_PROXY_URL -> http_config.proxy_url,
PROMETHEUS_EXTERNAL_URL -> conditional --web.external-url. The exec tail is cut off and
the render prefix runs in a local sh with the container paths remapped into tmp_path.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.obs.yml"
AM_TEMPLATE = ROOT / "ops" / "observability" / "alertmanager" / "alertmanager.yml"

pytestmark = [
    pytest.mark.req("R8"),
    pytest.mark.skipif(shutil.which("sh") is None, reason="sh is required"),
]


def _service(name: str) -> dict[str, Any]:
    doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    return cast(dict[str, Any], doc["services"][name])


def _render(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - script comes from the repo compose file
        ["sh", "-c", script],  # noqa: S607 - sh from PATH
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _am_run(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "alertmanager.yml").write_text(
        AM_TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8"
    )
    command = _service("alertmanager")["command"][0].replace("$$", "$")
    # /tmp first: tmp_path itself lives under /tmp, so the second replace must not hit it
    command = command.replace("/tmp", str(tmp_path)).replace(  # noqa: S108 - container path remap
        "/etc/alertmanager-src", str(src_dir)
    )
    return _render(command.split("exec /bin/alertmanager")[0], env)


def _am_render(tmp_path: Path, **env: str) -> str:
    result = _am_run(tmp_path, **env)
    assert result.returncode == 0, result.stderr
    return (tmp_path / "alertmanager.yml").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "url",
    ["socks5://u:p&x@127.0.0.1:10808", "http://proxy.local:3128"],
    ids=["socks5-special-chars", "http"],
)
def test_alertmanager_proxy_url_is_rendered(tmp_path: Path, url: str) -> None:
    text = _am_render(
        tmp_path,
        ALERT_TELEGRAM_BOT_TOKEN="123:tok",
        ALERT_TELEGRAM_CHAT_ID="-100123",
        ALERT_TELEGRAM_BOT_PROXY_URL=url,
    )
    doc = yaml.safe_load(text)
    assert doc["route"]["receiver"] == "telegram"
    telegram = next(r for r in doc["receivers"] if r["name"] == "telegram")
    config = telegram["telegram_configs"][0]
    # awk replaces literally: '&' and friends in credentials are not sed-expanded
    assert config["http_config"]["proxy_url"] == url
    assert config["chat_id"] == -100123
    assert "__TELEGRAM_PROXY_URL__" not in text
    assert (tmp_path / "telegram_bot_token").read_text(encoding="utf-8") == "123:tok"


@pytest.mark.parametrize("unset", [False, True], ids=["empty", "unset"])
def test_alertmanager_without_proxy_has_no_http_config(tmp_path: Path, *, unset: bool) -> None:
    env = {"ALERT_TELEGRAM_BOT_TOKEN": "123:tok", "ALERT_TELEGRAM_CHAT_ID": "-100123"}
    if not unset:
        env["ALERT_TELEGRAM_BOT_PROXY_URL"] = ""
    text = _am_render(tmp_path, **env)
    doc = yaml.safe_load(text)
    telegram = next(r for r in doc["receivers"] if r["name"] == "telegram")
    assert "http_config" not in telegram["telegram_configs"][0]
    assert "# BEGIN tg-proxy" not in text
    assert "proxy_url:" not in text


@pytest.mark.parametrize("proxy", ["", "socks5://127.0.0.1:1080"])
def test_alertmanager_blackhole_when_token_or_chat_empty(tmp_path: Path, proxy: str) -> None:
    text = _am_render(
        tmp_path,
        ALERT_TELEGRAM_BOT_TOKEN="",
        ALERT_TELEGRAM_CHAT_ID="",
        ALERT_TELEGRAM_BOT_PROXY_URL=proxy,
    )
    doc = yaml.safe_load(text)
    assert doc["route"]["receiver"] == "blackhole"
    assert [r["name"] for r in doc["receivers"]] == ["blackhole"]
    assert "telegram_configs" not in text


@pytest.mark.parametrize(
    "url",
    ["socks5://h:1080 #frag", "socks5://h:1080 x", "socks5://h:1080\r", "socks5://h:1080\x01"],
    ids=["hash", "space", "cr", "control"],
)
def test_alertmanager_rejects_unsafe_proxy_url(tmp_path: Path, url: str) -> None:
    """A plain YAML scalar would be truncated by ' #', broken by ': ' or CRLF: fail fast."""
    result = _am_run(
        tmp_path,
        ALERT_TELEGRAM_BOT_TOKEN="123:tok",
        ALERT_TELEGRAM_CHAT_ID="-100123",
        ALERT_TELEGRAM_BOT_PROXY_URL=url,
    )
    assert result.returncode != 0
    assert "ALERT_TELEGRAM_BOT_PROXY_URL" in result.stderr


def _prom_args(**env: str) -> list[str]:
    command = _service("prometheus")["command"][0].replace("$$", "$")
    result = _render(command.replace("exec /bin/prometheus", "printf '%s\\n'"), env)
    assert result.returncode == 0, result.stderr
    return [line for line in result.stdout.splitlines() if line]


def test_prometheus_external_url_flag_is_added() -> None:
    args = _prom_args(PROMETHEUS_EXTERNAL_URL="http://127.0.0.1:49090")
    assert "--web.external-url=http://127.0.0.1:49090" in args
    assert "--web.route-prefix=/" in args
    assert "--config.file=/etc/prometheus/prometheus.yml" in args
    assert "--storage.tsdb.path=/prometheus" in args
    assert "--web.enable-lifecycle" in args
    assert "--web.enable-remote-write-receiver" in args


@pytest.mark.parametrize("unset", [False, True], ids=["empty", "unset"])
def test_prometheus_empty_external_url_omits_flag(*, unset: bool) -> None:
    env = {} if unset else {"PROMETHEUS_EXTERNAL_URL": ""}
    args = _prom_args(**env)
    assert not any(arg.startswith("--web.external-url") for arg in args)
    assert not any(arg.startswith("--web.route-prefix") for arg in args)
    assert "--config.file=/etc/prometheus/prometheus.yml" in args


def test_prometheus_path_url_keeps_root_route_prefix() -> None:
    """Prod behind a reverse proxy: the path must not move /-/ready or /api/v1/* routes."""
    args = _prom_args(PROMETHEUS_EXTERNAL_URL="https://host/prometheus/")
    assert "--web.external-url=https://host/prometheus/" in args
    assert "--web.route-prefix=/" in args


def test_prometheus_default_external_url_follows_host_port() -> None:
    environment = _service("prometheus")["environment"]
    assert environment["PROMETHEUS_EXTERNAL_URL"] == (
        "${PROMETHEUS_EXTERNAL_URL-http://127.0.0.1:${PROMETHEUS_PORT_HOST:-9090}}"
    )
