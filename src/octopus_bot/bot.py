"""Telegram bot handler for Octopus Bot."""

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta
from typing import Set
from urllib.parse import urlsplit

import schedule
from telegram import Update
from telegram.error import NetworkError, RetryAfter, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes
from telegram.request import HTTPXRequest

from .config import BotConfig, load_config
from .server_ops import (
    get_cpu_load,
    get_disk_usage,
    get_uptime,
    run_script_once,
    run_script_streaming,
)

logger = logging.getLogger(__name__)


def redact_proxy_url(proxy: str) -> str:
    """Return scheme://host:port for a proxy URL, without credentials."""
    try:
        parts = urlsplit(proxy)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return "<proxy>"
    if not parts.scheme or not host:
        return "<proxy>"
    if ":" in host:
        host = f"[{host}]"
    if port is not None:
        host += f":{port}"
    return f"{parts.scheme}://{host}"


def escape_markdown(text: str) -> str:
    """
    Escape special Markdown characters in text to prevent parsing errors.

    Args:
        text: Text to escape

    Returns:
        Escaped text safe for Markdown parsing
    """
    # Escape underscores and asterisks which have special meaning in Markdown
    # Order matters: escape backslashes first to avoid double escaping
    escape_chars = [
        ("\\", "\\\\"),  # Backslash first
        ("_", "\\_"),  # Underscore
        ("*", "\\*"),  # Asterisk
        ("[", "\\["),  # Square brackets
        ("]", "\\]"),  # Square brackets
        ("(", "\\("),  # Parentheses
        (")", "\\)"),  # Parentheses
        ("`", "\\`"),  # Backtick
        (">", "\\>"),  # Greater than
        ("#", "\\#"),  # Hash
        ("+", "\\+"),  # Plus
        ("-", "\\-"),  # Minus
        ("=", "\\="),  # Equals
        ("|", "\\|"),  # Pipe
        ("{", "\\{"),  # Curly braces
        ("}", "\\}"),  # Curly braces
        (".", "\\."),  # Period
        ("!", "\\!"),  # Exclamation mark
    ]

    escaped_text = text
    for char, replacement in escape_chars:
        escaped_text = escaped_text.replace(char, replacement)

    return escaped_text


class OctopusBotHandler:
    """Handler for Telegram bot commands and interactions."""

    def __init__(self, config: BotConfig):
        """
        Initialize the bot handler.

        Args:
            config: Bot configuration
        """
        self.config = config
        builder = Application.builder().token(config.telegram_token)
        if config.proxy:
            logger.info("Using proxy: %s", redact_proxy_url(config.proxy))
            builder = (
                builder
                .request(HTTPXRequest(proxy=config.proxy))
                .get_updates_request(HTTPXRequest(proxy=config.proxy))
            )
        self.app = builder.build()
        self.subscribers: Set[int] = set()
        self.first_subscriber: int | None = None
        self.subscribers_file = "subscribers.json"
        self._load_subscribers()
        # Chunk size for broadcast messages (chars). Read from config (default 4000).
        try:
            self.chunk_size = int(getattr(config, "broadcast_chunk_size", 4000) or 4000)
        except Exception:
            self.chunk_size = 4000

        # Configuration file monitoring
        self.config_file_path = os.getenv("CONFIG_FILE", "config/config.yaml")
        self.config_last_modified = self._get_file_modified_time(self.config_file_path)

        self._main_tasks: list[asyncio.Task] = []
        self._periodic_tasks: set[asyncio.Task] = set()

        # Telegram allows about one message per second per chat.
        self._min_chat_send_interval = 1.1
        self._last_send_at: dict[int, float] = {}

        self._setup_handlers()

    def _get_file_modified_time(self, file_path: str) -> float:
        """Get the last modified time of a file."""
        try:
            return os.path.getmtime(file_path)
        except OSError:
            return 0

    def _load_subscribers(self) -> None:
        """Load subscribers from file."""
        try:
            if os.path.exists(self.subscribers_file):
                with open(self.subscribers_file, "r") as f:
                    subscriber_ids = json.load(f)
                    self.subscribers = set(subscriber_ids)
                    logger.info(f"Loaded {len(self.subscribers)} subscribers")
        except Exception as e:
            logger.error(f"Failed to load subscribers: {e}")

    def _save_subscribers(self) -> None:
        """Save subscribers to file."""
        try:
            with open(self.subscribers_file, "w") as f:
                json.dump(list(self.subscribers), f)
        except Exception as e:
            logger.error(f"Failed to save subscribers: {e}")

    def _setup_handlers(self) -> None:
        """Set up command handlers."""
        self.app.add_handler(CommandHandler("start", self.start_command))
        self.app.add_handler(CommandHandler("help", self.help_command))
        self.app.add_handler(CommandHandler("status", self.status_command))
        self.app.add_handler(CommandHandler("run", self.run_command))
        self.app.add_handler(CommandHandler("stream", self.stream_command))
        # New broadcast-related handlers
        self.app.add_handler(CommandHandler("subscribe", self.subscribe_command))
        self.app.add_handler(CommandHandler("unsubscribe", self.unsubscribe_command))
        self.app.add_handler(CommandHandler("broadcast", self.broadcast_command))
        self.app.add_handler(CommandHandler("shutdown", self.shutdown_command))

    async def start_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /start command."""
        user = update.effective_user
        await update.message.reply_text(
            f"Hello {user.first_name}! I'm the Octopus Bot. "
            "Use /help to see available commands.\n\n"
            "Use /subscribe to receive broadcast messages."
        )

    async def help_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /help command."""
        help_text = (
            "/status [cpu|du|uptime] - Get server status (CPU load, disk usage, uptime)\n"
            "/run <script_name> - Run a one-time script\n"
            "/stream <script_name> - Run a long-running script with streaming output\n"
            "/subscribe - Subscribe to broadcast messages\n"
            "/unsubscribe - Unsubscribe from broadcast messages\n"
            "/start - Start the bot\n"
            "/help - Show this help message"
        )

        # Add admin commands for authorized users
        if self._is_admin_user(update.effective_user.id):
            help_text += "\n\n**Admin Commands:**\n"
            help_text += "/broadcast <message> - Send broadcast to all subscribers\n"
            help_text += "/shutdown - Stop the bot"

        await update.message.reply_text(help_text)

    async def subscribe_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /subscribe command."""
        user_id = update.effective_user.id
        if user_id not in self.subscribers:
            self.subscribers.add(user_id)
            # Track the first subscriber
            if self.first_subscriber is None:
                self.first_subscriber = user_id
            self._save_subscribers()
            await update.message.reply_text(
                "✅ You have been subscribed to broadcast messages!"
            )
        else:
            await update.message.reply_text(
                "ℹ️ You are already subscribed to broadcast messages."
            )

    async def unsubscribe_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /unsubscribe command."""
        user_id = update.effective_user.id
        if user_id in self.subscribers:
            self.subscribers.remove(user_id)
            self._save_subscribers()
            await update.message.reply_text(
                "✅ You have been unsubscribed from broadcast messages."
            )
        else:
            await update.message.reply_text(
                "ℹ️ You are not currently subscribed to broadcast messages."
            )

    @staticmethod
    def _retry_after_seconds(error: RetryAfter) -> float:
        value = error.retry_after
        if isinstance(value, timedelta):
            return value.total_seconds()
        return float(value)

    async def _pace_chat(self, chat_id: int) -> None:
        """Wait until the per-chat send interval has passed."""
        last = self._last_send_at.get(chat_id)
        if last is None:
            return
        wait = self._min_chat_send_interval - (time.monotonic() - last)
        if wait > 0:
            await asyncio.sleep(wait)

    async def _send_chat_message(
        self, chat_id: int, text: str, *, max_attempts: int = 3, **kwargs
    ) -> bool:
        """Send one message to one chat with pacing and retries.

        Sends to the same chat are spaced by ``_min_chat_send_interval``.
        Flood control (``RetryAfter``) waits the time Telegram asks for;
        network errors back off 1 s, 2 s. Every outcome is logged with the
        returned ``message_id`` (or the error), so a broadcast can be checked
        against the chat.

        Returns:
            True when Telegram accepted the message.
        """
        for attempt in range(1, max_attempts + 1):
            await self._pace_chat(chat_id)
            try:
                sent = await self.app.bot.send_message(
                    chat_id=chat_id, text=text, **kwargs
                )
            except RetryAfter as e:
                delay = self._retry_after_seconds(e) + 0.5
                if attempt < max_attempts:
                    logger.warning(
                        "Telegram flood control for chat %d, retrying in %.1f s (attempt %d/%d)",
                        chat_id,
                        delay,
                        attempt,
                        max_attempts,
                    )
                    await asyncio.sleep(delay)
                    continue
                logger.error(
                    "Failed to send message to %d after %d attempts: %s",
                    chat_id,
                    max_attempts,
                    e,
                )
                return False
            except NetworkError as e:
                delay = float(2 ** (attempt - 1))
                if attempt < max_attempts:
                    logger.warning(
                        "Network error sending to chat %d, retrying in %.1f s (attempt %d/%d): %s",
                        chat_id,
                        delay,
                        attempt,
                        max_attempts,
                        e,
                    )
                    await asyncio.sleep(delay)
                    continue
                logger.error(
                    "Failed to send message to %d after %d attempts: %s",
                    chat_id,
                    max_attempts,
                    e,
                )
                return False
            except TelegramError as e:
                logger.error("Failed to send message to %d: %s", chat_id, e)
                if "bot was blocked" in str(e).lower():
                    self.subscribers.discard(chat_id)
                    self._save_subscribers()
                return False
            except Exception as e:
                logger.error("Failed to send message to %d: %s", chat_id, e)
                return False
            self._last_send_at[chat_id] = time.monotonic()
            logger.info(
                "Sent message to chat %d: message_id=%s",
                chat_id,
                getattr(sent, "message_id", None),
            )
            return True
        return False

    async def broadcast_message(self, message: str):
        successful_sends = 0
        failed_sends = 0
        for user_id in self.subscribers.copy():
            if await self._send_chat_message(user_id, message):
                successful_sends += 1
            else:
                failed_sends += 1
        logger.info(
            "Broadcast message: %d sent, %d failed",
            successful_sends,
            failed_sends,
        )
        return successful_sends, failed_sends

    async def broadcast_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /broadcast command - send message to all subscribers."""
        # Check if user is admin
        if not self._is_admin_user(update.effective_user.id):
            await update.message.reply_text(
                "❌ You don't have permission to send broadcast messages."
            )
            return

        # Check if message is provided
        if not context.args:
            await update.message.reply_text("Usage: /broadcast <message>")
            return

        message = "📢 **Broadcast Message**\n\n" + " ".join(context.args)

        # Send broadcast to all subscribers
        successful_sends = 0
        failed_sends = 0

        await self.broadcast_message(message)

        await update.message.reply_text(
            f"✅ Broadcast sent!\n"
            f"Successful: {successful_sends}\n"
            f"Failed: {failed_sends}"
        )

    async def shutdown_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /shutdown command - stop the bot (admin only)."""
        if not self._is_admin_user(update.effective_user.id):
            await update.message.reply_text(
                "❌ You don't have permission to shut down the bot."
            )
            return

        logger.info(
            "Shutdown requested by user %d", update.effective_user.id
        )
        await update.message.reply_text("🛑 Shutting down the bot. Goodbye!")

        for task in [*self._main_tasks, *self._periodic_tasks]:
            task.cancel()

    def _is_admin_user(self, user_id: int) -> bool:
        """
        Check if user is admin.

        Args:
            user_id: Telegram user ID

        Returns:
            True if user is admin, False otherwise
        """
        # For now, we can use environment variable or config
        admin_users = os.getenv("ADMIN_USERS", "")
        if admin_users:
            try:
                admin_ids = [int(id.strip()) for id in admin_users.split(",")]
                return user_id in admin_ids
            except ValueError:
                pass
        # Default: first user to interact with bot is admin
        if self.first_subscriber is None:
            return True  # First user is admin
        # If there is a first subscriber, check if this user is the first one
        return user_id == self.first_subscriber

    async def broadcast_output(self, title: str, output: str) -> None:
        """
        Broadcast script output to all subscribers.

        Args:
            title: Title of the broadcast
            output: Output content
        """
        # Skip if output is empty
        if not output or not output.strip():
            logger.debug(f"Skipping broadcast for '{title}': output is empty")
            return

        # Split output into chunks if too long
        if len(output) > self.chunk_size:
            chunks = [
                output[i : i + self.chunk_size]
                for i in range(0, len(output), self.chunk_size)
            ]
        else:
            chunks = [output]

        await self.broadcast_chunks(title, chunks, send_title=True)

    async def broadcast_chunks(
        self, title: str, chunks: list[str], send_title: bool = True
    ) -> None:
        """
        Broadcast pre-chunked output to subscribers. Title is sent once if `send_title` is True.

        Args:
            title: Title of the broadcast
            chunks: List of output chunks (strings)
            send_title: Whether to send the title before chunks
        """
        # Skip if chunks are empty or contain only whitespace
        if not chunks or all(not (c and c.strip()) for c in chunks):
            logger.debug(f"Skipping broadcast for '{title}': chunks are empty")
            return

        sent_users = 0
        failed_users = 0
        for user_id in self.subscribers.copy():
            ok = True
            if send_title:
                ok = await self._send_chat_message(user_id, f"📢 ** {title} **")
            if ok:
                for chunk in chunks:
                    if not chunk or not chunk.strip():
                        continue
                    ok = await self._send_chat_message(
                        user_id,
                        f"```\n{chunk}\n```",
                        parse_mode="Markdown",
                    )
                    if not ok:
                        break
            if ok:
                sent_users += 1
            else:
                failed_users += 1
        logger.info(
            "Broadcast '%s': %d subscribers sent, %d failed",
            title,
            sent_users,
            failed_users,
        )

    async def broadcast_config_reload(
        self, success: bool, error_message: str = None
    ) -> None:
        """
        Broadcast a message about configuration reload.

        Args:
            success: Whether the reload was successful
            error_message: Error message if reload failed
        """
        if success:
            message = "✅ **Configuration Reloaded**\n\nThe bot configuration has been successfully reloaded."
        else:
            message = f"❌ **Configuration Reload Failed**\n\nFailed to reload configuration: {error_message}"

        # Send to all subscribers
        for user_id in self.subscribers.copy():
            await self._send_chat_message(
                user_id, message, parse_mode="Markdown"
            )

    async def check_config_changes(self) -> None:
        """Check if the configuration file has been modified and reload if necessary."""
        try:
            current_modified_time = self._get_file_modified_time(self.config_file_path)
            if current_modified_time > self.config_last_modified:
                logger.info("Configuration file changed, reloading...")
                try:
                    # Load new configuration
                    new_config = load_config(self.config_file_path)

                    # Update the config and last modified time
                    self.config = new_config
                    self.config_last_modified = current_modified_time

                    # Reschedule periodic scripts
                    self._reschedule_periodic_scripts()

                    # Broadcast success message
                    await self.broadcast_config_reload(success=True)
                    logger.info("Configuration reloaded successfully")
                except Exception as e:
                    logger.error(f"Failed to reload configuration: {e}")
                    # Broadcast error message
                    await self.broadcast_config_reload(
                        success=False, error_message=str(e)
                    )
        except Exception as e:
            logger.error(f"Error checking config file changes: {e}")

    async def execute_periodic_script(self, script_name: str) -> None:
        """
        Execute a periodic script and broadcast its output.

        Args:
            script_name: Name of the script to execute
        """
        # Find the script in periodic scripts
        script = next(
            (s for s in self.config.periodic_scripts if s.name == script_name),
            None,
        )

        if not script:
            logger.warning(f"Periodic script '{script_name}' not found in config")
            return

        try:
            logger.debug(f"Executing periodic script: {script_name}")

            # Execute the script as streaming
            from .config import Script

            script_obj = Script(
                name=script.name, path=script.path, long_running=True, args=script.args
            )

            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            title = f"Periodic Script: {script_name} ({timestamp})"

            buffer = ""
            sent_any = False
            first_send = True

            async for line in run_script_streaming(script_obj):
                buffer += line + "\n"

                # Send buffered output in chunks
                if len(buffer) > self.chunk_size:
                    # Broadcast this chunk (send title only for first send)
                    await self.broadcast_chunks(title, [buffer], send_title=first_send)
                    first_send = False
                    sent_any = True
                    buffer = ""

            # Send remaining buffer
            if buffer:
                await self.broadcast_chunks(title, [buffer], send_title=first_send)
                sent_any = True

            if sent_any:
                # Final completion notification to subscribers
                await self.broadcast_message(f"✅ Script '{script_name}' completed.")
                logger.info(
                    f"Periodic script '{script_name}' completed and broadcasted"
                )
            else:
                logger.debug(
                    f"Periodic script '{script_name}' produced empty output, skipping broadcast"
                )

        except Exception as e:
            logger.error(f"Error executing periodic script '{script_name}': {e}")
            # Broadcast error to subscribers
            error_msg = (
                f"Error executing periodic script '{escape_markdown(script_name)}': {e}"
            )
            await self.broadcast_output(
                f"Error: {escape_markdown(script_name)}", error_msg
            )

    async def status_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /status command - report server status."""
        try:
            # Check for arguments
            arg = context.args[0].lower() if context.args else None

            status_msg = "📊 **Server Status**\n\n"

            # Uptime - show only if no arg or arg is 'uptime'
            if arg is None or arg == "uptime":
                try:
                    uptime = get_uptime()
                    status_msg += f"⏱️ **Uptime:** {uptime}\n\n"
                except Exception as e:
                    logger.error(f"Failed to get uptime: {e}")
                    status_msg += f"⚠️ Could not get uptime: {e}\n\n"

            # CPU load - show only if no arg or arg is 'cpu'
            if arg is None or arg == "cpu":
                try:
                    cpu_load = get_cpu_load()
                    status_msg += (
                        f"🖥️ **CPU Load**\n"
                        f"  1min: {cpu_load['1min']:.2f}\n"
                        f"  5min: {cpu_load['5min']:.2f}\n"
                        f"  15min: {cpu_load['15min']:.2f}\n\n"
                    )
                except Exception as e:
                    logger.error(f"Failed to get CPU load: {e}")
                    status_msg += f"⚠️ Could not get CPU load: {e}\n\n"

            # Disk usage - show only if no arg or arg is 'du'
            if arg is None or arg == "du":
                if self.config.monitored_devices:
                    status_msg += "💾 **Disk Usage**\n"
                    for device in self.config.monitored_devices:
                        try:
                            usage_percent, _ = get_disk_usage(device.path)
                            alert = (
                                "🔴" if usage_percent > device.alert_threshold else "🟢"
                            )
                            status_msg += f"  {alert} {escape_markdown(device.name)}: {usage_percent:.1f}%"
                            if usage_percent > device.alert_threshold:
                                status_msg += (
                                    f" (⚠️ Alert threshold: {device.alert_threshold}%)"
                                )
                            status_msg += "\n"
                        except Exception as e:
                            logger.error(
                                f"Failed to get disk usage for {device.name}: {e}"
                            )
                            status_msg += (
                                f"  ⚠️ {escape_markdown(device.name)}: Error - {e}\n"
                            )
                    status_msg += "\n"

            await update.message.reply_text(status_msg, parse_mode="Markdown")

        except Exception as e:
            logger.error(f"Error in status command: {e}")
            await update.message.reply_text(f"❌ Error getting status: {e}")

    async def run_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /run command - run a one-time script."""
        if not context.args:
            await update.message.reply_text(
                "Usage: /run <script_name>\n"
                f"Available scripts: {', '.join([s.name for s in self.config.one_time_scripts])}"
            )
            return

        script_name = context.args[0]
        script = next(
            (s for s in self.config.one_time_scripts if s.name == script_name),
            None,
        )

        if not script:
            await update.message.reply_text(
                f"❌ Script '{script_name}' not found.\n"
                f"Available scripts: {', '.join([s.name for s in self.config.one_time_scripts])}"
            )
            return
        # Create a copy of script with combined args (default args + command args)
        from .config import Script

        script_args = script.args.copy() if script.args else []
        if len(context.args) > 1:
            script_args.extend(context.args[1:])

        script = Script(
            name=script.name,
            path=script.path,
            long_running=script.long_running,
            admin_only=script.admin_only,
            args=script_args,
        )
        # Enforce admin-only scripts
        if getattr(script, "admin_only", False) and not self._is_admin_user(
            update.effective_user.id
        ):
            await update.message.reply_text(
                "❌ You don't have permission to run this script."
            )
            return

        try:
            await update.message.reply_text(f"⏳ Running script '{script_name}'...")

            output = await run_script_once(script)

            # Split output into chunks if too long (Telegram limit is ~4096 chars)
            if len(output) > self.chunk_size:
                chunks = [
                    output[i : i + self.chunk_size]
                    for i in range(0, len(output), self.chunk_size)
                ]
                for i, chunk in enumerate(chunks):
                    await update.message.reply_text(
                        f"📄 Output (part {i + 1}/{len(chunks)}):\n```\n{chunk}\n```",
                        parse_mode="Markdown",
                    )
            else:
                await update.message.reply_text(
                    f"✅ Script completed:\n```\n{output}\n```",
                    parse_mode="Markdown",
                )

        except Exception as e:
            logger.error(f"Error running script {script_name}: {e}")
            await update.message.reply_text(f"❌ Error running script: {e}")

    async def stream_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /stream command - run a long-running script with streaming output."""
        if not context.args:
            available = (
                ", ".join([s.name for s in self.config.long_running_scripts])
                if self.config.long_running_scripts
                else "None configured"
            )
            await update.message.reply_text(
                f"Usage: /stream <script_name>\nAvailable scripts: {available}"
            )
            return

        script_name = context.args[0]
        await self.run_streaming(update, script_name)

    async def run_streaming(self, update: Update, script_name: str) -> None:
        """
        Run a long-running script with streaming output.

        Args:
            update: Telegram update
            script_name: Name of the script to run
        """
        script = next(
            (s for s in self.config.long_running_scripts if s.name == script_name),
            None,
        )

        if not script:
            await update.message.reply_text(
                f"❌ Long-running script '{script_name}' not found."
            )
            return

        # Enforce admin-only scripts for streaming
        if getattr(script, "admin_only", False) and not self._is_admin_user(
            update.effective_user.id
        ):
            await update.message.reply_text(
                "❌ You don't have permission to run this script."
            )
            return

        try:
            await update.message.reply_text(
                f"▶️ Starting long-running script '{script_name}'..."
            )

            buffer = ""
            async for line in run_script_streaming(script):
                buffer += line + "\n"

                # Send buffered output in chunks
                if len(buffer) > self.chunk_size:
                    await update.message.reply_text(
                        f"📄 Output:\n```\n{buffer}\n```",
                        parse_mode="Markdown",
                    )
                    buffer = ""

            # Send remaining buffer
            if buffer:
                await update.message.reply_text(
                    f"📄 Output:\n```\n{buffer}\n```",
                    parse_mode="Markdown",
                )

            await update.message.reply_text(f"✅ Script '{script_name}' completed.")

        except Exception as e:
            logger.error(f"Error in streaming script {script_name}: {e}")
            await update.message.reply_text(f"❌ Error: {e}")

    async def start(self) -> None:
        """Start the bot and run polling indefinitely."""
        logger.info("Starting Octopus Bot...")
        # Initialize the application
        await self.app.initialize()
        await self.app.start()

        # Verify connectivity by calling getMe
        try:
            me = await self.app.bot.get_me()
            logger.info("Connected to Telegram as @%s (id=%d)", me.username, me.id)
        except Exception as e:
            logger.error("Failed to connect to Telegram: %s", e)
            raise

        # Schedule periodic scripts
        self._schedule_periodic_scripts()

        # Broadcast startup notification to all subscribers
        await self.broadcast_message("🟢 Bot started.")

        # Start polling for updates
        try:
            # Start polling
            polling_task = asyncio.create_task(
                self.app.updater.start_polling(
                    allowed_updates=["message", "callback_query"]
                )
            )

            # Start scheduler task
            scheduler_task = asyncio.create_task(self._run_scheduler())

            # Start config monitoring task
            config_monitor_task = asyncio.create_task(self._run_config_monitor())

            self._main_tasks = [polling_task, scheduler_task, config_monitor_task]

            # Keep all running indefinitely
            await asyncio.gather(polling_task, scheduler_task, config_monitor_task)
        finally:
            # Cleanup on shutdown - try stopping updater in a robust way
            try:
                # Prefer a public stop() if available
                stop_method = getattr(self.app.updater, "stop", None)
                if callable(stop_method):
                    result = stop_method()
                    if asyncio.iscoroutine(result):
                        await result
                else:
                    # Fallbacks for different PTB versions
                    stop_polling = getattr(
                        self.app.updater, "stop_polling", None
                    ) or getattr(self.app.updater, "_stop_polling", None)
                    if stop_polling:
                        res = stop_polling()
                        if asyncio.iscoroutine(res):
                            await res
            except Exception as e:
                logger.warning(f"Error stopping updater: {e}")

            # Stop the application
            try:
                await self.app.stop()
            except Exception as e:
                logger.warning(f"Error stopping application: {e}")

            try:
                await self.app.shutdown()
            except Exception as e:
                logger.warning(f"Error during application shutdown: {e}")

    def _clear_scheduled_jobs(self) -> None:
        """Clear all scheduled jobs."""
        schedule.clear()
        logger.info("Cleared all scheduled jobs")

    def _start_periodic_script(self, script_name: str) -> asyncio.Task:
        """Start a periodic script task and keep a strong reference to it.

        The event loop keeps only weak references to tasks, so a task that
        nothing else references can be garbage-collected mid-run and vanish
        without a log line. Keeping it in ``_periodic_tasks`` until it
        finishes prevents that. The done callback also reports cancellations
        and uncaught exceptions, which ``execute_periodic_script`` does not.
        """
        task = asyncio.create_task(self.execute_periodic_script(script_name))
        self._periodic_tasks.add(task)
        task.add_done_callback(
            lambda done: self._on_periodic_task_done(script_name, done)
        )
        return task

    def _on_periodic_task_done(self, script_name: str, task: asyncio.Task) -> None:
        """Release the task reference and log how it ended."""
        self._periodic_tasks.discard(task)
        if task.cancelled():
            logger.warning("Periodic script '%s' task was cancelled", script_name)
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "Periodic script '%s' task failed: %s",
                script_name,
                exc,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    def _schedule_periodic_scripts(self) -> None:
        """Schedule periodic scripts based on configuration."""
        for script in self.config.periodic_scripts:
            # If a specific daily time is provided (HH:MM), schedule at that time
            if getattr(script, "time", None):
                try:
                    schedule.every().day.at(script.time).do(
                        lambda script_name=script.name: self._start_periodic_script(
                            script_name
                        )
                    )
                    logger.info(
                        f"Scheduled periodic script '{script.name}' daily at {script.time}"
                    )
                    continue
                except Exception as e:
                    logger.error(
                        f"Failed to schedule '{script.name}' at time '{script.time}': {e}"
                    )

            # Fallback: schedule by interval in seconds (if provided)
            if script.interval:
                interval = script.interval
                schedule.every(interval).seconds.do(
                    lambda script_name=script.name: self._start_periodic_script(
                        script_name
                    )
                )
                logger.info(
                    f"Scheduled periodic script '{script.name}' every {interval} seconds"
                )
            else:
                logger.warning(
                    f"Periodic script '{script.name}' has no interval or time configured; skipping"
                )

    def _reschedule_periodic_scripts(self) -> None:
        """Reschedule periodic scripts after configuration change."""
        logger.info("Rescheduling periodic scripts due to configuration change")
        self._clear_scheduled_jobs()
        self._schedule_periodic_scripts()

    async def _run_scheduler(self) -> None:
        """Run the scheduler in the background."""
        while True:
            schedule.run_pending()
            await asyncio.sleep(1)  # Check every second if something needs to run

    async def _run_config_monitor(self) -> None:
        """Monitor configuration file for changes."""
        while True:
            await self.check_config_changes()
            await asyncio.sleep(10)  # Check every 10 seconds

    async def stop(self) -> None:
        """Stop the bot."""
        logger.info("Stopping Octopus Bot...")
        # Note: stop() is called automatically by run_polling on shutdown
        await self.app.stop()
