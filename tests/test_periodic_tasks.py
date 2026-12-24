"""Tests that periodic script tasks stay referenced and report their outcome."""

import asyncio
import logging

import schedule

from octopus_bot import bot as bot_module
from octopus_bot.bot import OctopusBotHandler
from octopus_bot.config import BotConfig, PeriodicScript


def _make_handler() -> OctopusBotHandler:
    config = BotConfig(
        telegram_token="test_token",
        long_running_scripts=[],
        one_time_scripts=[],
        monitored_devices=[],
        periodic_scripts=[
            PeriodicScript(
                name="test-job",
                path="./scripts/health_check.sh",
                interval=3600,
            )
        ],
    )
    return OctopusBotHandler(config)


def test_scheduled_task_is_referenced_until_done(monkeypatch):
    """The handler holds the task while it runs and releases it afterwards."""
    handler = _make_handler()

    async def fake_run_script_streaming(script):
        yield "fake-output"

    monkeypatch.setattr(
        bot_module, "run_script_streaming", fake_run_script_streaming
    )

    async def fake_broadcast_chunks(title, chunks, send_title=True):
        pass

    async def fake_broadcast_message(message):
        return 0, 0

    monkeypatch.setattr(handler, "broadcast_chunks", fake_broadcast_chunks)
    monkeypatch.setattr(handler, "broadcast_message", fake_broadcast_message)

    schedule.clear()
    handler._schedule_periodic_scripts()

    async def runner():
        schedule.run_all(delay_seconds=0)
        assert len(handler._periodic_tasks) == 1
        await asyncio.sleep(0.05)
        assert len(handler._periodic_tasks) == 0

    asyncio.run(runner())


def test_periodic_task_exception_is_logged(monkeypatch, caplog):
    """An uncaught exception in a periodic task is logged by the done callback."""
    handler = _make_handler()

    async def failing(script_name):
        raise RuntimeError("boom")

    monkeypatch.setattr(handler, "execute_periodic_script", failing)

    schedule.clear()
    handler._schedule_periodic_scripts()

    async def runner():
        schedule.run_all(delay_seconds=0)
        await asyncio.sleep(0.05)
        assert len(handler._periodic_tasks) == 0

    with caplog.at_level(logging.ERROR, logger="octopus_bot.bot"):
        asyncio.run(runner())

    assert any("boom" in record.getMessage() for record in caplog.records)


def test_periodic_task_cancellation_is_logged(monkeypatch, caplog):
    """A cancelled periodic task logs a warning and leaves the set."""
    handler = _make_handler()
    started = asyncio.Event()

    async def hanging(script_name):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(handler, "execute_periodic_script", hanging)

    schedule.clear()
    handler._schedule_periodic_scripts()

    async def runner():
        schedule.run_all(delay_seconds=0)
        task = next(iter(handler._periodic_tasks))
        await started.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
        assert len(handler._periodic_tasks) == 0

    with caplog.at_level(logging.WARNING, logger="octopus_bot.bot"):
        asyncio.run(runner())

    assert any(
        "test-job" in record.getMessage() and "cancelled" in record.getMessage()
        for record in caplog.records
    )
