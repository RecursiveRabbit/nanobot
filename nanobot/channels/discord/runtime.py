"""Discord channel implementation using discord.py."""
# pyright: reportPrivateUsage=false, reportUnusedFunction=false

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import Field

from nanobot.bus.events import OutboundMessage
from nanobot.utils.house_time import house_time
from nanobot.bus.outbound_events import ContextCompactionEvent, ProgressEvent
from nanobot.bus.queue import MessageBus
from nanobot.channels.base import BaseChannel
from nanobot.command.builtin import build_help_text
from nanobot.config.paths import get_data_dir, get_media_dir
from nanobot.config.schema import Base
from nanobot.utils.helpers import safe_filename, split_message

DISCORD_AVAILABLE = importlib.util.find_spec("discord") is not None
if TYPE_CHECKING:
    import aiohttp
    import discord
    from discord import app_commands
    from discord.abc import Messageable

if DISCORD_AVAILABLE:
    import discord
    from discord import app_commands
    from discord.abc import Messageable

MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # 20MB
MAX_MESSAGE_LEN = 2000  # Discord message character limit
TYPING_INTERVAL_S = 8


def _house_time(created_at: object) -> str | None:
    """An inbound message's time, in the house's zone, never UTC.

    Discord hands us a UTC-aware datetime. The header renders ``[:19]`` of it,
    which drops the offset — so a UTC stamp comes out looking exactly like a
    local one. 2026-11-14/15: every message a resident received was stamped in
    UTC and read as local, and she told the patron to go to bed at eight in the
    morning when it was three. Eastern is house law (Evans 2026-10-05, no
    compromise): produced by us, it is Eastern.
    """
    if not isinstance(created_at, datetime):
        return None
    return house_time(created_at)


def _route_state_path() -> Path:
    """Where the unified session's last real inbound channel is remembered.

    In-memory routes die with every gateway restart, which left a
    system-triggered unified delivery no route until a human spoke first
    (discord:main acceptance probe, 2026-11-09). The durable copy heals that.
    """
    return get_data_dir() / "discord-route.json"


@dataclass
class _StreamBuf:
    """Per-chat streaming accumulator for progressive Discord message edits."""

    text: str = ""
    message: discord.Message | None = None
    last_edit: float = 0.0
    stream_id: str | None = None
    # The channel manager retries a failed delivery by re-running send_delta
    # with the SAME delta, so both mutation steps are guarded:
    # - initial_uncertain: the initial target.send() raised AFTER Discord may
    #   have accepted it; the next call recovers the orphan from recent
    #   history instead of sending a duplicate copy.
    # - inflight_delta: the delta whose flush (initial send or edit) raised;
    #   already appended to text, so a retry must not append it again.
    initial_uncertain: bool = False
    inflight_delta: str | None = None


# How far back an uncertain initial send searches channel history for the
# message Discord accepted before the client saw the response.
_RECOVERY_HISTORY_LIMIT = 10


class DiscordConfig(Base):
    """Discord channel configuration."""

    enabled: bool = False
    token: str = ""
    allow_from: list[str] = Field(default_factory=list)
    allow_channels: list[str] = Field(default_factory=list)  # Allowed channel IDs (empty = all)
    intents: int = 37377
    group_policy: Literal["mention", "open"] = "mention"
    unify_session: bool = False  # One session for the whole channel (DMs, guilds, threads)
    read_receipt_emoji: str = "👀"
    working_emoji: str = "🔧"
    working_emoji_delay: float = 2.0
    streaming: bool = True
    proxy: str | None = None
    proxy_username: str | None = None
    proxy_password: str | None = None


if DISCORD_AVAILABLE:

    class DiscordBotClient(discord.Client):
        """discord.py client that forwards events to the channel."""

        def __init__(
            self,
            channel: DiscordChannel,
            *,
            intents: discord.Intents,
            proxy: str | None = None,
            proxy_auth: aiohttp.BasicAuth | None = None,
        ) -> None:
            super().__init__(intents=intents, proxy=proxy, proxy_auth=proxy_auth)
            self._channel = channel
            self.tree = app_commands.CommandTree(self)
            self._register_app_commands()

        async def on_ready(self) -> None:
            self._channel._bot_user_id = str(self.user.id) if self.user else None
            self._channel.logger.info("bot connected as user {}", self._channel._bot_user_id)
            try:
                synced = await self.tree.sync()
                self._channel.logger.info("app commands synced: {}", len(synced))
            except Exception as e:
                self._channel.logger.warning("app command sync failed: {}", e)

        async def on_message(self, message: discord.Message) -> None:
            await self._channel._handle_discord_message(message)

        async def on_thread_delete(self, thread: discord.Thread) -> None:
            self._channel._forget_channel(thread)

        async def on_thread_update(self, before: discord.Thread, after: discord.Thread) -> None:
            if getattr(after, "archived", False):
                self._channel._forget_channel(after)
            else:
                self._channel._remember_channel(after)

        async def _reply_ephemeral(self, interaction: discord.Interaction, text: str) -> bool:
            """Send an ephemeral interaction response and report success."""
            try:
                await interaction.response.send_message(text, ephemeral=True)
                return True
            except Exception as e:
                self._channel.logger.warning("interaction response failed: {}", e)
                return False

        async def _resolve_interaction_channel(
            self,
            interaction: discord.Interaction,
        ) -> Any | None:
            channel_id = interaction.channel_id
            if channel_id is None:
                return None
            channel = getattr(interaction, "channel", None) or self.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.fetch_channel(channel_id)
                except Exception as e:
                    self._channel.logger.warning("interaction channel {} unavailable: {}", channel_id, e)
                    return None
            self._channel._remember_channel(channel)
            return channel

        async def _interaction_channel_allowed(
            self,
            interaction: discord.Interaction,
            channel: Any | None,
        ) -> bool:
            allow_channels = self._channel.config.allow_channels
            if not allow_channels:
                return True
            if channel is None:
                channel_id = interaction.channel_id
                return channel_id is not None and str(channel_id) in allow_channels
            channel_ids = self._channel._channel_allow_keys(channel)
            return not channel_ids.isdisjoint(allow_channels)

        async def _forward_slash_command(
            self,
            interaction: discord.Interaction,
            command_text: str,
        ) -> None:
            sender_id = str(interaction.user.id)
            channel_id = interaction.channel_id

            if channel_id is None:
                self._channel.logger.warning("slash command missing channel_id: {}", command_text)
                return

            if not self._channel.is_allowed(sender_id):
                await self._reply_ephemeral(interaction, "You are not allowed to use this bot.")
                return

            channel = await self._resolve_interaction_channel(interaction)
            if not await self._interaction_channel_allowed(interaction, channel):
                await self._reply_ephemeral(interaction, "This channel is not allowed for this bot.")
                return

            await self._reply_ephemeral(interaction, f"Processing {command_text}...")

            metadata: dict[str, Any] = {
                "interaction_id": str(interaction.id),
                "guild_id": str(interaction.guild_id) if interaction.guild_id else None,
                "is_slash_command": True,
            }
            session_key = None
            if self._channel.config.unify_session:
                session_key = f"{self._channel.name}:main"
            elif channel is not None:
                parent_channel_id = self._channel._channel_parent_key(channel)
                if parent_channel_id is not None:
                    metadata["parent_channel_id"] = parent_channel_id
                    metadata["context_chat_id"] = parent_channel_id
                    metadata["thread_id"] = str(channel_id)
                    session_key = f"{self._channel.name}:{parent_channel_id}:thread:{channel_id}"

            await self._channel._handle_message(
                sender_id=sender_id,
                chat_id=str(channel_id),
                content=command_text,
                metadata=metadata,
                session_key=session_key,
            )

        def _register_app_commands(self) -> None:
            commands = (
                ("new", "Stop current task and start a new conversation", "/new"),
                ("stop", "Stop the current task", "/stop"),
                ("restart", "Restart the bot", "/restart"),
                ("status", "Show bot status", "/status"),
                ("history", "Show recent conversation messages", "/history"),
            )

            for name, description, command_text in commands:

                @self.tree.command(name=name, description=description)
                async def command_handler(
                    interaction: discord.Interaction,
                    _command_text: str = command_text,
                ) -> None:
                    await self._forward_slash_command(interaction, _command_text)

            @self.tree.command(name="model", description="Show or switch runtime model preset")
            @app_commands.describe(preset="Optional model preset name, such as default")
            async def model_command(
                interaction: discord.Interaction,
                preset: str | None = None,
            ) -> None:
                preset = (preset or "").strip()
                command_text = f"/model {preset}" if preset else "/model"
                await self._forward_slash_command(interaction, command_text)

            @self.tree.command(name="trigger", description="Create a named local trigger for this chat")
            @app_commands.describe(name="Trigger name")
            async def trigger_command(
                interaction: discord.Interaction,
                name: str,
            ) -> None:
                name = name.strip()
                command_text = f"/trigger {name}" if name else "/trigger"
                await self._forward_slash_command(interaction, command_text)

            @self.tree.command(name="help", description="Show available commands")
            async def help_command(interaction: discord.Interaction) -> None:
                sender_id = str(interaction.user.id)
                if not self._channel.is_allowed(sender_id):
                    await self._reply_ephemeral(interaction, "You are not allowed to use this bot.")
                    return
                channel = await self._resolve_interaction_channel(interaction)
                if not await self._interaction_channel_allowed(interaction, channel):
                    await self._reply_ephemeral(interaction, "This channel is not allowed for this bot.")
                    return
                await self._reply_ephemeral(interaction, build_help_text())

            @self.tree.error
            async def on_app_command_error(
                interaction: discord.Interaction,
                error: app_commands.AppCommandError,
            ) -> None:
                command_name = interaction.command.qualified_name if interaction.command else "?"
                self._channel.logger.warning(
                    "app command failed user={} channel={} cmd={} error={}",
                    interaction.user.id,
                    interaction.channel_id,
                    command_name,
                    error,
                )

        def _resolve_outbound_chat_id(self, chat_id: str) -> str:
            """Resolve numeric ids and the unified `main` alias without a crash."""
            # The resolver lives on the channel (it owns the alias cache and
            # the last-inbound marker); the client only delegates. d4ea8772
            # read both off the client, which raised AttributeError for every
            # non-numeric chat_id (discord:main, 2026-11-09: compaction
            # notices and `message` deliveries failed three retries with
            # "no attribute '_known_channels'").
            return self._channel._resolve_outbound_chat_id(chat_id)

        async def send_outbound(self, msg: OutboundMessage) -> None:
            """Send a nanobot outbound message using Discord transport rules."""
            compaction = msg.event if isinstance(msg.event, ContextCompactionEvent) else None
            # A compaction's outcome replaces its own start notice in place, so
            # the lifecycle stays visible as one message instead of two (#5719).
            # Without a stored notice (restart, edit refused) it is sent as usual.
            if compaction is not None and compaction.phase != "started":
                notice = self._channel._compaction_notices.pop(
                    (msg.chat_id, compaction.compaction_id),
                    None,
                )
                if notice is not None and await self._edit_compaction_notice(notice, msg.content or ""):
                    return

            channel_id = int(self._resolve_outbound_chat_id(msg.chat_id))
            channel = self._channel._known_channels.get(msg.chat_id) or self.get_channel(channel_id)
            fetch_error: Exception | None = None
            if channel is None:
                try:
                    channel = await self.fetch_channel(channel_id)
                except Exception as e:
                    fetch_error = e
            if channel is None:
                # Proactive DM: chat_id may be a user id. Open a DM and cache it.
                try:
                    user = await self.fetch_user(channel_id)
                    dm = await user.create_dm()
                    self._channel._known_channels[msg.chat_id] = dm
                    channel = dm
                except Exception as e:
                    self._channel.logger.warning(
                        "DM resolution failed for {}: {}", msg.chat_id, e
                    )
                    if fetch_error is not None:
                        raise fetch_error
            if channel is None:
                raise RuntimeError(
                    f"Discord target {msg.chat_id} is not a reachable channel or user"
                )

            messageable_channel = cast(Messageable, channel)
            reference, mention_settings = self._build_reply_context(messageable_channel, msg.reply_to)
            sent_media = False
            failed_media: list[str] = []

            for index, media_path in enumerate(msg.media or []):
                if await self._send_file(
                    messageable_channel,
                    media_path,
                    reference=reference if index == 0 else None,
                    mention_settings=mention_settings,
                ):
                    sent_media = True
                else:
                    failed_media.append(Path(media_path).name)

            for index, chunk in enumerate(
                self._build_chunks(msg.content or "", failed_media, sent_media)
            ):
                kwargs: dict[str, Any] = {"content": chunk}
                if index == 0 and reference is not None and not sent_media:
                    kwargs["reference"] = reference
                    kwargs["allowed_mentions"] = mention_settings
                sent = await messageable_channel.send(**kwargs)
                if compaction is not None and compaction.phase == "started" and index == 0:
                    self._channel._remember_compaction_notice(
                        msg.chat_id,
                        compaction.compaction_id,
                        sent,
                    )

        async def _edit_compaction_notice(self, notice: discord.Message, content: str) -> bool:
            """Replace a start notice's text with the outcome; False when Discord refused."""
            if not content:
                return False
            try:
                await notice.edit(content=content)
            except Exception as e:
                self._channel.logger.warning("compaction notice edit failed, sending instead: {}", e)
                return False
            return True

        async def _send_file(
            self,
            channel: Messageable,
            file_path: str,
            *,
            reference: discord.PartialMessage | None,
            mention_settings: discord.AllowedMentions,
        ) -> bool:
            """Send a file attachment via discord.py."""
            path = Path(file_path)
            if not path.is_file():
                self._channel.logger.warning("file not found, skipping: {}", file_path)
                return False

            if path.stat().st_size > MAX_ATTACHMENT_BYTES:
                self._channel.logger.warning("file too large (>20MB), skipping: {}", path.name)
                return False

            try:
                kwargs: dict[str, Any] = {"file": discord.File(path)}
                if reference is not None:
                    kwargs["reference"] = reference
                    kwargs["allowed_mentions"] = mention_settings
                await channel.send(**kwargs)
                self._channel.logger.info("file sent: {}", path.name)
                return True
            except Exception:
                self._channel.logger.exception("Error sending file {}", path.name)
                return False

        @staticmethod
        def _build_chunks(content: str, failed_media: list[str], sent_media: bool) -> list[str]:
            """Build outbound text chunks, including attachment-failure fallback text."""
            chunks = split_message(content, MAX_MESSAGE_LEN)
            if chunks or not failed_media or sent_media:
                return chunks
            fallback = "\n".join(f"[attachment: {name} - send failed]" for name in failed_media)
            return split_message(fallback, MAX_MESSAGE_LEN)

        def _build_reply_context(
            self,
            channel: Messageable,
            reply_to: str | None,
        ) -> tuple[discord.PartialMessage | None, discord.AllowedMentions]:
            """Build reply context for outbound messages."""
            mention_settings = discord.AllowedMentions(replied_user=False)
            if not reply_to:
                return None, mention_settings
            try:
                message_id = int(reply_to)
            except ValueError:
                self._channel.logger.warning("Invalid reply target: {}", reply_to)
                return None, mention_settings

            return cast(Any, channel).get_partial_message(message_id), mention_settings


class DiscordChannel(BaseChannel):
    """Discord channel using discord.py."""

    name = "discord"
    display_name = "Discord"
    _STREAM_EDIT_INTERVAL = 0.8

    def should_retry_send_error(self, error: Exception) -> bool:
        """A rejected payload does not become acceptable by repeating it.

        Discord answers an over-length or otherwise invalid payload with a
        deterministic 400 (BASE_TYPE_MAX_LENGTH on `content`, 50035 Invalid
        Form Body). Retrying the same unchanged request turned one bad payload
        into a three-attempt delivery failure with no new information (#1132,
        measured 2026-12-12 15:19:05 / 15:19:08 / 15:19:23).

        Rate limits and server faults stay retryable — they resolve without the
        payload changing. Every other 4xx cannot succeed on replay.
        """
        status = getattr(error, "status", None)
        if isinstance(status, int):
            return status == 429 or status >= 500
        return True

    @classmethod
    def default_config(cls) -> dict[str, Any]:
        return DiscordConfig().model_dump(by_alias=True)

    @staticmethod
    def _channel_key(channel_or_id: Any) -> str:
        """Normalize channel-like objects and ids to a stable string key."""
        channel_id = getattr(channel_or_id, "id", channel_or_id)
        return str(channel_id)

    @classmethod
    def _channel_allow_keys(cls, channel: Any) -> set[str]:
        """Return channel IDs that can satisfy allow_channels for this channel."""
        keys = {cls._channel_key(channel)}
        if parent_key := cls._channel_parent_key(channel):
            keys.add(parent_key)
        return keys

    @classmethod
    def _channel_parent_key(cls, channel: Any) -> str | None:
        """Return the parent channel key for a Discord thread-like channel."""
        parent_id = getattr(channel, "parent_id", None)
        if parent_id is not None:
            return cls._channel_key(parent_id)
        parent = getattr(channel, "parent", None)
        if parent is not None:
            return cls._channel_key(parent)
        return None

    def __init__(self, config: Any, bus: MessageBus):
        if isinstance(config, dict):
            config = DiscordConfig.model_validate(config)
        super().__init__(config, bus)
        self.config: DiscordConfig = config
        self._client: DiscordBotClient | None = None
        self._typing_tasks: dict[str, asyncio.Task[None]] = {}
        self._bot_user_id: str | None = None
        self._pending_reactions: dict[str, Any] = {}  # chat_id -> message object
        self._compaction_notices: dict[tuple[str, str], discord.Message] = {}
        self._working_emoji_tasks: dict[str, asyncio.Task[None]] = {}
        self._stream_bufs: dict[str, _StreamBuf] = {}
        self._known_channels: dict[str, Any] = {}
        self._last_inbound_channel_id: str | None = self._load_persisted_route()

    @staticmethod
    def _load_persisted_route() -> str | None:
        """The last real inbound channel from before a restart, if any."""
        try:
            raw = json.loads(_route_state_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        value = raw.get("last_inbound_channel_id") if isinstance(raw, dict) else None
        return value if isinstance(value, str) and value else None

    def _persist_route(self, channel_id: str) -> None:
        """Remember the last real inbound channel across restarts (atomic)."""
        path = _route_state_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"last_inbound_channel_id": channel_id}),
                encoding="utf-8",
            )
            os.replace(tmp, path)
        except OSError as e:
            self.logger.warning("could not persist discord route state: {}", e)

    def _remember_channel(self, channel: Any) -> None:
        self._known_channels[self._channel_key(channel)] = channel

    def _forget_channel(self, channel_or_id: Any) -> None:
        self._known_channels.pop(self._channel_key(channel_or_id), None)

    async def start(self) -> None:
        """Start the Discord client."""
        if not DISCORD_AVAILABLE:
            self.logger.error("discord.py not installed. Run: nanobot plugins enable discord")
            return

        if not self.config.token:
            self.logger.error("bot token not configured")
            return

        try:
            intents = discord.Intents.none()
            intents.value = self.config.intents

            proxy_auth = None
            has_user = bool(self.config.proxy_username)
            has_pass = bool(self.config.proxy_password)
            if has_user and has_pass:
                import aiohttp

                proxy_auth = aiohttp.BasicAuth(
                    login=cast(str, self.config.proxy_username),
                    password=cast(str, self.config.proxy_password),
                )
            elif has_user != has_pass:
                self.logger.warning(
                    "proxy auth incomplete: both proxy_username and "
                    "proxy_password must be set; ignoring partial credentials",
                )

            proxy = self.config.proxy
            if proxy and "://" not in proxy:
                proxy = f"http://{proxy}"
            self._client = DiscordBotClient(
                self,
                intents=intents,
                proxy=proxy,
                proxy_auth=proxy_auth,
            )
        except Exception:
            self.logger.exception("Failed to initialize client")
            self._client = None
            self._running = False
            return

        self._running = True
        self.logger.info("Starting client via discord.py...")

        try:
            await self._client.start(self.config.token)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger.exception("client startup failed")
        finally:
            self._running = False
            await self._reset_runtime_state(close_client=True)

    async def stop(self) -> None:
        """Stop the Discord channel."""
        self._running = False
        await self._reset_runtime_state(close_client=True)

    def _remember_compaction_notice(
        self,
        chat_id: str,
        compaction_id: str,
        message: discord.Message,
    ) -> None:
        """Keep a start notice until its matching outcome consumes it."""
        self._compaction_notices[(chat_id, compaction_id)] = message

    async def send(self, msg: OutboundMessage) -> None:
        """Send a message through Discord using discord.py."""
        client = self._client
        if client is None or not client.is_ready():
            raise RuntimeError("Discord client is not ready")

        is_progress = isinstance(msg.event, ProgressEvent)

        try:
            await client.send_outbound(msg)
        except Exception:
            self.logger.exception("Error sending message")
            raise
        finally:
            if not is_progress:
                await self._stop_typing(msg.chat_id)
                await self._clear_reactions(msg.chat_id)

    async def send_delta(
        self,
        chat_id: str,
        delta: str,
        metadata: dict[str, Any] | None = None,
        *,
        stream_id: str | None = None,
        stream_end: bool = False,
        resuming: bool = False,
        merge_next: bool = False,
    ) -> None:
        """Progressive Discord delivery: send once, then edit until the stream ends.

        The channel manager retries a failed delivery by re-running this
        method with the SAME delta. Both state steps are idempotent under
        that replay: an applied delta is never appended twice, and an
        initial send that raised after Discord accepted it is recovered
        from recent history instead of being delivered a second time.
        """
        client = self._client
        if client is None or not client.is_ready():
            self.logger.warning("client not ready; dropping stream delta")
            return

        if stream_end and merge_next:
            if not delta:
                return
            stream_end = False
        if stream_end:
            buf = self._stream_bufs.get(chat_id)
            if not buf or buf.message is None or not buf.text:
                return
            if stream_id is not None and buf.stream_id is not None and buf.stream_id != stream_id:
                return
            await self._finalize_stream(chat_id, buf, buf.message)
            return

        buf = self._stream_bufs.get(chat_id)
        if buf is not None and (
            stream_id is not None and buf.stream_id is not None and buf.stream_id != stream_id
        ):
            # A new stream supersedes this buffer. Commit the old buffer's
            # message at its full text first — otherwise the channel keeps a
            # mid-stream orphan while the fresh initial send starts below.
            await self._finalize_replaced_buffer(chat_id, buf)
            buf = None
        if buf is None:
            buf = _StreamBuf(stream_id=stream_id)
            self._stream_bufs[chat_id] = buf
        elif buf.stream_id is None:
            buf.stream_id = stream_id

        target = await self._resolve_channel(chat_id)
        if target is None:
            self.logger.warning("stream target {} unavailable", chat_id)
            return

        now = time.monotonic()
        if buf.message is None and buf.initial_uncertain:
            # The previous initial send raised AFTER Discord may have
            # accepted it. Adopt the orphaned message instead of sending a
            # duplicate copy; when recovery finds nothing the message truly
            # never landed and the resend below is correct.
            #
            # Compare against chunk 0, because chunk 0 is what the initial
            # send now puts on the wire (#1132). Comparing the whole buffer
            # would never match an over-length reply and the retry would
            # double-deliver it.
            sent_chunks = DiscordBotClient._build_chunks(buf.text, [], False)
            recovered = await self._recover_uncertain_initial(
                target, sent_chunks[0] if sent_chunks else buf.text
            )
            if recovered is not None:
                buf.message = recovered
                buf.last_edit = now
            buf.initial_uncertain = False

        if buf.inflight_delta == delta:
            # Retry of the delta whose flush raised: its text is already in
            # buf.text — re-flush without re-appending.
            pass
        else:
            buf.text += delta
            buf.inflight_delta = delta
        if not buf.text.strip():
            return

        if buf.message is None:
            # Discord rejects content longer than MAX_MESSAGE_LEN with a
            # deterministic 400 (BASE_TYPE_MAX_LENGTH on `content`, code
            # 50035). Sending buf.text whole therefore failed at the door for
            # any reply whose FIRST delta already exceeded the limit, and the
            # manager retried the same unchanged payload three times
            # (#1132, measured 2026-12-12 15:19:05/08/23). Send chunk 0 as the
            # streamed message and let _finalize_stream flush the overflow in
            # order — the same contract the edit and finalize paths already
            # use — so every send is within the limit.
            chunks = DiscordBotClient._build_chunks(buf.text, [], False)
            if not chunks:
                return
            try:
                buf.message = await target.send(content=chunks[0])
                buf.last_edit = now
                buf.inflight_delta = None
            except Exception as e:
                # Discord may hold a message the client never saw accepted.
                buf.initial_uncertain = True
                self.logger.warning(
                    "stream initial send failed (Discord may hold it): {} — "
                    "measured {} chars in {} chunk(s), stream_id={}, chat={}",
                    e,
                    len(buf.text),
                    len(chunks),
                    buf.stream_id,
                    chat_id,
                )
                raise
            return

        if (now - buf.last_edit) < self._STREAM_EDIT_INTERVAL:
            return

        try:
            await buf.message.edit(content=DiscordBotClient._build_chunks(buf.text, [], False)[0])
            buf.last_edit = now
            buf.inflight_delta = None
        except Exception as e:
            self.logger.warning("stream edit failed: {}", e)
            raise

    async def _recover_uncertain_initial(self, target: Any, text: str) -> Any | None:
        """Adopt an initial-send message Discord accepted before the client
        saw the response. Searches recent channel history for this bot's own
        message with exactly this content; None when nothing matches."""
        bot_id = self._bot_user_id
        try:
            async for message in target.history(limit=_RECOVERY_HISTORY_LIMIT):
                author_id = getattr(getattr(message, "author", None), "id", None)
                if bot_id is not None and str(author_id) != str(bot_id):
                    continue
                if message.content == text:
                    return message
        except Exception as e:
            self.logger.warning("orphaned stream message recovery failed: {}", e)
        return None

    async def _finalize_replaced_buffer(self, chat_id: str, buf: _StreamBuf) -> None:
        """Commit a superseded stream buffer's message at its full text.

        Called when a new stream_id replaces the buffer mid-chat: without
        this, the old message sits in-channel at its last partial edit while
        the new stream starts afresh. Errors are logged, not raised — a
        failed finalization must not block the new stream, and the buffer
        registry is replaced by the caller right after.
        """
        if buf.message is None or not buf.text:
            return
        chunks = DiscordBotClient._build_chunks(buf.text, [], False)
        if not chunks:
            return
        try:
            await buf.message.edit(content=chunks[0])
        except Exception as e:
            self.logger.warning("replaced stream final edit failed for {}: {}", chat_id, e)
            return
        for extra_chunk in chunks[1:]:
            try:
                await buf.message.channel.send(content=extra_chunk)
            except Exception as e:
                self.logger.warning("replaced stream overflow send failed for {}: {}", chat_id, e)
                break

    async def _handle_discord_message(self, message: discord.Message) -> None:
        """Handle incoming Discord messages from discord.py.

        Self-loop guard: only drop messages from this bot's own account. Messages
        from other bots are allowed through so multi-agent setups (one bot asking
        another for help, a bot mentioning another by @name, etc.) can work.
        Bot-from-bot loops are still prevented per-instance because each bot
        still ignores its own outbound messages. (#3217)
        """
        if self._bot_user_id is not None and str(message.author.id) == self._bot_user_id:
            return
        if self._is_system_message(message):
            return

        sender_id = str(message.author.id)
        channel_id = self._channel_key(message.channel)
        self._last_inbound_channel_id = channel_id
        self._persist_route(channel_id)
        self._remember_channel(message.channel)
        content = message.content or ""

        if not self._should_accept_inbound(message, sender_id, content):
            return

        media_paths, attachment_markers = await self._download_attachments(message.attachments)
        metadata = self._build_inbound_metadata(message)
        full_content = (self._format_inbound_header(metadata) + "\n"
                        + self._compose_inbound_content(content, attachment_markers))
        parent_channel_id = self._channel_parent_key(message.channel)
        session_key = None
        if self.config.unify_session:
            # Evans 2026-09-24: all of Discord is one session — the concierge
            # holds every conversation, DM or guild or thread.
            session_key = f"{self.name}:main"
            if parent_channel_id is not None:
                metadata["parent_channel_id"] = parent_channel_id
                metadata["context_chat_id"] = parent_channel_id
                metadata["thread_id"] = channel_id
        elif parent_channel_id is not None:
            metadata["parent_channel_id"] = parent_channel_id
            metadata["context_chat_id"] = parent_channel_id
            metadata["thread_id"] = channel_id
            session_key = f"{self.name}:{parent_channel_id}:thread:{channel_id}"

        await self._start_typing(message.channel)

        # Add read receipt reaction immediately, working emoji after delay
        try:
            await message.add_reaction(self.config.read_receipt_emoji)
            self._pending_reactions[channel_id] = message
        except Exception as e:
            self.logger.debug("Failed to add read receipt reaction: {}", e)

        # Delayed working indicator (cosmetic — not tied to subagent lifecycle)
        async def _delayed_working_emoji() -> None:
            await asyncio.sleep(self.config.working_emoji_delay)
            with suppress(Exception):
                await message.add_reaction(self.config.working_emoji)

        self._working_emoji_tasks[channel_id] = asyncio.create_task(_delayed_working_emoji())

        try:
            await self._handle_message(
                sender_id=sender_id,
                chat_id=channel_id,
                content=full_content,
                media=media_paths,
                metadata=metadata,
                session_key=session_key,
                is_dm=message.guild is None,
            )
        except Exception:
            await self._clear_reactions(channel_id)
            await self._stop_typing(channel_id)
            raise

    async def _on_message(self, message: discord.Message) -> None:
        """Backward-compatible alias for legacy tests/callers."""
        await self._handle_discord_message(message)

    def _resolve_outbound_chat_id(self, chat_id: str) -> str:
        """Resolve numeric ids and the unified `main` alias without a crash.

        The alias cache and the last-inbound marker both live here, written
        by _remember_channel and _handle_discord_message respectively.
        """
        if chat_id.isdigit():
            return chat_id
        channel = self._known_channels.get(chat_id)
        if channel is not None:
            return str(channel.id)
        # Unified Discord sessions use the non-numeric `main` label. Fall
        # back in order: the most recent real inbound channel (this session,
        # then the pre-restart durable copy), then the configured guild
        # channel list — a system-triggered delivery must not fail hard just
        # because no human has spoken since the restart (discord:main
        # acceptance probe, 2026-11-09, desk ruling: path (b)).
        last = getattr(self, "_last_inbound_channel_id", None)
        if last:
            return last
        if self.config.allow_channels:
            return self.config.allow_channels[0]
        raise RuntimeError(
            f"Discord target {chat_id!r} has no cached route and no configured "
            "guild channel (allowChannels) to fall back to; no inbound message "
            "has established the unified session's numeric channel"
        )

    async def _resolve_channel(self, chat_id: str) -> Any | None:
        """Resolve a Discord channel or DM from cache, fetch, or user create."""
        client = self._client
        if client is None:
            return None
        channel = self._known_channels.get(chat_id)
        if channel is not None:
            return channel
        channel_id = int(self._resolve_outbound_chat_id(chat_id))
        channel = client.get_channel(channel_id)
        if channel is not None:
            return channel
        try:
            return await client.fetch_channel(channel_id)
        except Exception:
            pass
        # Fallback: the chat_id may be a user id. Open a DM and cache it
        # under the user id so proactive DMs keep working.
        try:
            user = await client.fetch_user(channel_id)
            dm = await user.create_dm()
            self._known_channels[chat_id] = dm
            return dm
        except Exception as e:
            self.logger.warning("DM resolution failed for {}: {}", chat_id, e)
            return None

    async def _finalize_stream(
        self,
        chat_id: str,
        buf: _StreamBuf,
        message: discord.Message,
    ) -> None:
        """Commit the final streamed content and flush overflow chunks."""
        chunks = DiscordBotClient._build_chunks(buf.text, [], False)
        if not chunks:
            self._stream_bufs.pop(chat_id, None)
            return

        try:
            await message.edit(content=chunks[0])
        except Exception as e:
            self.logger.warning("final stream edit failed: {}", e)
            raise

        target = message.channel

        for extra_chunk in chunks[1:]:
            await target.send(content=extra_chunk)

        self._stream_bufs.pop(chat_id, None)
        await self._stop_typing(chat_id)
        await self._clear_reactions(chat_id)

    def _should_accept_inbound(
        self,
        message: discord.Message,
        sender_id: str,
        content: str,
    ) -> bool:
        """Check if inbound Discord message should be processed."""
        # Reject unauthorized guild messages before any side effects, but let DMs
        # reach BaseChannel._handle_message so it can issue a pairing code.
        if message.guild is not None and not self.is_allowed(sender_id):
            self.logger.info(
                "guild message from {} in {} ignored (sender not allowed)",
                sender_id, message.channel.id)
            return False
        # Channel-based filtering: only respond in allowed channels
        allow_channels = self.config.allow_channels
        if allow_channels:
            channel_ids = self._channel_allow_keys(message.channel)
            if channel_ids.isdisjoint(allow_channels):
                self.logger.info(
                    "guild message in {} ignored (channel not in allowChannels)",
                    message.channel.id)
                return False
        if message.guild is not None and not self._should_respond_in_group(message, content):
            return False
        return True

    async def _download_attachments(
        self,
        attachments: list[discord.Attachment],
    ) -> tuple[list[str], list[str]]:
        """Download supported attachments and return paths + display markers."""
        media_paths: list[str] = []
        markers: list[str] = []
        media_dir = get_media_dir("discord")

        for attachment in attachments:
            filename = attachment.filename or "attachment"
            if attachment.size and attachment.size > MAX_ATTACHMENT_BYTES:
                markers.append(f"[attachment: {filename} - too large]")
                continue
            try:
                media_dir.mkdir(parents=True, exist_ok=True)
                safe_name = safe_filename(filename)
                file_path = media_dir / f"{attachment.id}_{safe_name}"
                await attachment.save(file_path)
                media_paths.append(str(file_path))
                markers.append(f"[attachment: {file_path.name}]")
            except Exception as e:
                self.logger.warning("Failed to download attachment: {}", e)
                markers.append(f"[attachment: {filename} - download failed]")

        return media_paths, markers

    @staticmethod
    def _compose_inbound_content(content: str, attachment_markers: list[str]) -> str:
        """Combine message text with attachment markers."""
        content_parts = [content] if content else []
        content_parts.extend(attachment_markers)
        return "\n".join(part for part in content_parts if part) or "[empty message]"

    @staticmethod
    def _is_system_message(message: discord.Message) -> bool:
        """Return True for Discord system messages that carry no user prompt."""
        message_type = getattr(message, "type", discord.MessageType.default)
        return message_type not in {discord.MessageType.default, discord.MessageType.reply}

    @staticmethod
    def _build_inbound_metadata(message: discord.Message) -> dict[str, Any]:
        """Build metadata for inbound Discord messages.

        The agent is a concierge: who is speaking and where is load-bearing
        context, so capture everything discord.py already has resolved.
        """
        author = message.author
        guild = message.guild
        channel = message.channel
        reply_to = None
        reply_author = None
        reply_excerpt = None
        if message.reference and message.reference.message_id:
            reply_to = str(message.reference.message_id)
            ref = getattr(message.reference, "resolved", None)
            if isinstance(ref, discord.Message):
                reply_author = getattr(ref.author, "display_name", None) or ref.author.name
                reply_excerpt = (ref.content or "")[:120] or None
        mentions = [
            {"id": str(u.id), "name": getattr(u, "display_name", None) or getattr(u, "name", None) or str(u.id)}
            for u in message.mentions
        ]
        created_at = getattr(message, "created_at", None)
        return {
            "message_id": str(message.id),
            "guild_id": str(guild.id) if guild else None,
            "guild_name": getattr(guild, "name", None) if guild else None,
            "channel_id": str(channel.id),
            "channel_name": getattr(channel, "name", None) or ("DM" if guild is None else None),
            "author_id": str(author.id),
            "author_name": getattr(author, "name", None) or str(author.id),
            "author_display_name": getattr(author, "display_name", None) or getattr(author, "name", None) or str(author.id),
            "author_bot": bool(getattr(author, "bot", False)),
            "reply_to": reply_to,
            "reply_to_author": reply_author,
            "reply_to_excerpt": reply_excerpt,
            "mentions": mentions or None,
            "timestamp": _house_time(created_at),
        }

    @staticmethod
    def _format_inbound_header(metadata: dict[str, Any]) -> str:
        """Render the one-line context header prepended to inbound content."""
        where = metadata.get("channel_name") or metadata.get("channel_id") or "?"
        if metadata.get("guild_name"):
            where = f"{metadata['guild_name']} > #{where}"
        who = (f"{metadata.get('author_display_name')} (@{metadata.get('author_name')}, "
               f"{metadata.get('author_id')})")
        when = str(metadata.get("timestamp") or "")[:19].replace("T", " ")
        lines = [f"[discord · {where} · {who} · {when} · msg {metadata.get('message_id')}]"]
        if metadata.get("reply_to"):
            who_ref = metadata.get("reply_to_author") or f"msg {metadata['reply_to']}"
            excerpt = metadata.get("reply_to_excerpt")
            line = f"[replying to {who_ref}"
            if excerpt:
                line += f': "{excerpt}"'
            lines.append(line + "]")
        if metadata.get("mentions"):
            names = ", ".join(f"{m['name']} ({m['id']})" for m in metadata["mentions"])
            lines.append(f"[mentions: {names}]")
        return "\n".join(lines)

    def _should_respond_in_group(self, message: discord.Message, content: str) -> bool:
        """Check if the bot should respond in a guild channel based on policy."""
        if self.config.group_policy == "open":
            return True

        if self.config.group_policy == "mention":
            bot_user_id = self._bot_user_id
            if bot_user_id is None and self._client and self._client.user:
                bot_user_id = str(self._client.user.id)
            if bot_user_id is None:
                self.logger.debug(
                    "message in {} ignored (bot identity unavailable)", message.channel.id
                )
                return False

            if any(str(user.id) == bot_user_id for user in message.mentions):
                return True
            if bot_user_id in {str(user_id) for user_id in getattr(message, "raw_mentions", [])}:
                return True
            if f"<@{bot_user_id}>" in content or f"<@!{bot_user_id}>" in content:
                return True
            if self._references_bot_message(message, bot_user_id):
                return True

            self.logger.debug("message in {} ignored (bot not mentioned)", message.channel.id)
            return False

        return True

    @staticmethod
    def _references_bot_message(message: discord.Message, bot_user_id: str) -> bool:
        """Return True when a Discord reply targets a message authored by this bot."""
        reference = getattr(message, "reference", None)
        if reference is None:
            return False
        referenced_message = getattr(reference, "resolved", None) or getattr(
            reference, "cached_message", None
        )
        author = getattr(referenced_message, "author", None)
        return str(getattr(author, "id", "")) == bot_user_id

    async def _start_typing(self, channel: Messageable) -> None:
        """Start periodic typing indicator for a channel."""
        channel_id = self._channel_key(channel)
        await self._stop_typing(channel_id)

        async def typing_loop() -> None:
            while self._running:
                try:
                    async with channel.typing():
                        await asyncio.sleep(TYPING_INTERVAL_S)
                except asyncio.CancelledError:
                    return
                except Exception as e:
                    self.logger.debug("typing indicator failed for {}: {}", channel_id, e)
                    return

        self._typing_tasks[channel_id] = asyncio.create_task(typing_loop())

    async def _stop_typing(self, channel_id: str) -> None:
        """Stop typing indicator for a channel."""
        task = self._typing_tasks.pop(self._channel_key(channel_id), None)
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def _clear_reactions(self, chat_id: str) -> None:
        """Remove all pending reactions after bot replies."""
        # Cancel delayed working emoji if it hasn't fired yet
        task = self._working_emoji_tasks.pop(chat_id, None)
        if task and not task.done():
            task.cancel()

        msg_obj = self._pending_reactions.pop(chat_id, None)
        if msg_obj is None:
            return
        bot_user = self._client.user if self._client else None
        for emoji in (self.config.read_receipt_emoji, self.config.working_emoji):
            with suppress(Exception):
                await msg_obj.remove_reaction(emoji, bot_user)

    async def _cancel_all_typing(self) -> None:
        """Stop all typing tasks."""
        channel_ids = list(self._typing_tasks)
        for channel_id in channel_ids:
            await self._stop_typing(channel_id)

    async def _reset_runtime_state(self, close_client: bool) -> None:
        """Reset client and typing state."""
        await self._cancel_all_typing()
        self._compaction_notices.clear()
        self._stream_bufs.clear()
        self._known_channels.clear()
        if close_client and self._client is not None and not self._client.is_closed():
            try:
                await self._client.close()
            except Exception as e:
                self.logger.warning("client close failed: {}", e)
        self._client = None
        self._bot_user_id = None
