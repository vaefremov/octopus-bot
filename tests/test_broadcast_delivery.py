"""Tests for broadcast send pacing, retries and send-receipt logging."""

import asyncio
import logging
import time
from types import SimpleNamespace

import pytest
from telegram.error import Forbidden, NetworkError, RetryAfter

from octopus_bot import bot as bot_module
from octopus_bot.bot import OctopusBotHandler
from octopus_bot.config import BotConfig


def _make_handler(send_message) -> OctopusBotHandler:
    config = BotConfig(
        telegram_token="test_token",
        long_running_scripts=[],
        one_time_scripts=[],
        monitored_devices=[],
        periodic_scripts=[],
    )
    handler = OctopusBotHandler(config)
    handler.app = SimpleNamespace(
        bot=SimpleNamespace(send_message=send_message)
    )
    handler._min_chat_send_interval = 0.0
    handler.subscribers = {1}
    return handler


def test_send_logs_message_id_and_summary(caplog):
    async def fake_send(chat_id, text, **kwargs):
        return SimpleNamespace(message_id=101)

    handler = _make_handler(fake_send)

    with caplog.at_level(logging.INFO, logger="octopus_bot.bot"):
        result = asyncio.run(handler.broadcast_message("hello"))

    assert result == (1, 0)
    assert "Sent message to chat 1: message_id=101" in caplog.text
    assert "Broadcast message: 1 sent, 0 failed" in caplog.text


def test_retry_after_waits_and_retries(monkeypatch):
    calls = []
    results = [RetryAfter(2), SimpleNamespace(message_id=7)]

    async def fake_send(chat_id, text, **kwargs):
        calls.append(chat_id)
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(bot_module.asyncio, "sleep", fake_sleep)
    handler = _make_handler(fake_send)

    ok = asyncio.run(handler._send_chat_message(1, "x"))

    assert ok is True
    assert len(calls) == 2
    assert sleeps == [2.5]


def test_network_error_retries_then_fails(monkeypatch, caplog):
    calls = []

    async def fake_send(chat_id, text, **kwargs):
        calls.append(chat_id)
        raise NetworkError("Bad Gateway")

    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(bot_module.asyncio, "sleep", fake_sleep)
    handler = _make_handler(fake_send)

    with caplog.at_level(logging.ERROR, logger="octopus_bot.bot"):
        ok = asyncio.run(handler._send_chat_message(1, "x", max_attempts=3))

    assert ok is False
    assert len(calls) == 3
    assert sleeps == [1.0, 2.0]
    assert "Failed to send message to 1 after 3 attempts" in caplog.text


def test_blocked_user_is_removed(monkeypatch, caplog):
    async def fake_send(chat_id, text, **kwargs):
        raise Forbidden("Forbidden: bot was blocked by the user")

    handler = _make_handler(fake_send)
    handler.subscribers = {5, 6}
    monkeypatch.setattr(handler, "_save_subscribers", lambda: None)

    with caplog.at_level(logging.ERROR, logger="octopus_bot.bot"):
        result = asyncio.run(handler.broadcast_message("hi"))

    assert result == (0, 2)
    assert handler.subscribers == set()
    assert "Failed to send message to 5" in caplog.text


def test_messages_to_the_same_chat_are_spaced():
    times = []

    async def fake_send(chat_id, text, **kwargs):
        times.append(time.monotonic())
        return SimpleNamespace(message_id=1)

    handler = _make_handler(fake_send)
    handler._min_chat_send_interval = 0.05

    async def runner():
        await handler._send_chat_message(1, "a")
        await handler._send_chat_message(1, "b")

    asyncio.run(runner())

    assert len(times) == 2
    assert times[1] - times[0] >= 0.045
