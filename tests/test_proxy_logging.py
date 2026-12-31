"""Tests for redacting proxy credentials from log output."""

import logging
from unittest.mock import MagicMock, patch

import pytest

from octopus_bot.bot import OctopusBotHandler, redact_proxy_url
from octopus_bot.config import BotConfig


@pytest.mark.parametrize(
    ("proxy", "expected"),
    [
        (
            "socks5://user:secret@181.177.84.218:9443",
            "socks5://181.177.84.218:9443",
        ),
        ("http://user@proxy.example:8080", "http://proxy.example:8080"),
        ("socks5://user:p%40ss@proxy.example:1080", "socks5://proxy.example:1080"),
        ("socks5://user:secret@[::1]:1080", "socks5://[::1]:1080"),
        ("http://proxy.example:8080", "http://proxy.example:8080"),
        ("socks5://user:secret@[broken", "<proxy>"),
        ("user:secret@proxy.example:1080", "<proxy>"),
        ("socks5://user:secret@proxy.example:notaport", "<proxy>"),
    ],
)
def test_redact_proxy_url_removes_credentials(proxy: str, expected: str) -> None:
    assert redact_proxy_url(proxy) == expected


def test_init_logs_proxy_without_credentials(caplog: pytest.LogCaptureFixture) -> None:
    config = BotConfig(
        telegram_token="test_token",
        long_running_scripts=[],
        one_time_scripts=[],
        monitored_devices=[],
        periodic_scripts=[],
        proxy="socks5://user:secret@proxy.example:1080",
    )

    with (
        patch("octopus_bot.bot.Application.builder") as mock_builder,
        patch("octopus_bot.bot.HTTPXRequest"),
        caplog.at_level(logging.INFO, logger="octopus_bot.bot"),
    ):
        mock_builder.return_value.token.return_value.request.return_value.get_updates_request.return_value.build.return_value = MagicMock()
        OctopusBotHandler(config)

    proxy_lines = [
        record.getMessage()
        for record in caplog.records
        if "Using proxy" in record.getMessage()
    ]
    assert proxy_lines == ["Using proxy: socks5://proxy.example:1080"]
    assert "secret" not in caplog.text
