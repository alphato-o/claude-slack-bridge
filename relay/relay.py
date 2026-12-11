#!/usr/bin/env python3
"""
relay.py: a pure Slack <-> live Claude session relay. It never runs a model.

Messages from known people in the configured channels become JSON files in ``inbox/``;
JSON files the session drops in ``outbox/`` (via relayctl.py) are posted back. One standing
Claude session reads and writes those files, so Slack is just another way of talking to it.

How it differs from the brain mode in ../src:
  * No Claude CLI or SDK anywhere, so no message can ever start a second Claude.
  * Fire and forget. Nothing waits on the session, so there is no reply timeout, a late answer
    still posts, and messages sent while the session is busy are separate events (files too).
  * Durable: a restart loses nothing, and a catch-up sweep reads channel history for anything
    sent while this machine was asleep or offline.
  * Only messages meant for the bot are relayed: ones that @mention it, or that continue a thread
    between it and one person. Set "answer_all" on a channel to relay everything in it.
  * Only people listed in the config are relayed. A stranger's text is never delivered: the
    session is told that someone unknown spoke, not what they said.
"""

import argparse
import asyncio
import html
import json
import logging
import os
import re
import shutil
import ssl
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
import certifi
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode.aiohttp import SocketModeClient
from slack_sdk.socket_mode.response import SocketModeResponse
from slack_sdk.web.async_client import AsyncWebClient

from common import Config, ear_armed, pending, text_problem, write_json

logger = logging.getLogger("relay")

# Plain messages, plus these. Everything else (edits, deletions, joins, topic changes, and the
# bot's own message_changed echoes) is noise or a loop waiting to happen.
OK_SUBTYPES = {None, "", "file_share", "thread_broadcast"}
CATCH_UP_EVERY = 180
THREAD_LOOKBACK = 14 * 86400
WATCHDOG_GRACE = 300
MAX_FILE = 50 * 1024 * 1024
CHUNK = 11000                    # Slack's markdown_text limit is 12,000
MAX_ATTEMPTS = 8
PERMANENT = {"channel_not_found", "not_in_channel", "is_archived", "invalid_auth", "account_inactive",
             "token_revoked", "missing_scope", "msg_too_long", "no_text", "thread_not_found",
             "invalid_arguments", "restricted_action"}
# The request never reached Slack, so retrying for as long as it takes cannot post twice. A timeout
# is not in here: that one may have been posted.
OFFLINE = (aiohttp.ClientConnectorError,)


class Refused(Exception):
    """This can never be posted. Not a ValueError: a TLS certificate failure is one of those."""


def chunks(text: str) -> list[str]:
    out, rest = [], text.strip()
    while len(rest) > CHUNK:
        cut = rest.rfind("\n", 0, CHUNK)
        cut = cut if cut > CHUNK // 2 else CHUNK
        out.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    return out + ([rest] if rest else [])


def safe_name(name: str) -> str:
    name = re.sub(r"[^\w.\- ]+", "_", os.path.basename(name or "file")).lstrip(".") or "file"
    stem, ext = os.path.splitext(name)
    ext = ext[:16]
    # The filesystem's limit is 255 bytes, and one Chinese character is three.
    return stem.encode()[:180 - len(ext.encode())].decode(errors="ignore") + ext


class Relay:
    def __init__(self, cfg: Config, web: AsyncWebClient, bot_token: str, ssl_ctx=None) -> None:
        self.cfg, self.web, self.bot_token, self.ssl = cfg, web, bot_token, ssl_ctx
        self.bot_user = ""
        self._busy: set[str] = set()
        self._alerted: set[str] = set()
        self.cursor_file = cfg.dir / ".cursor"

    # ---- Slack -> session ------------------------------------------------------------

    async def ingest(self, event: dict, channel: str) -> None:
        ts, user = event.get("ts", ""), event.get("user", "")
        if (channel not in self.cfg.channels or not ts or not user or event.get("bot_id")
                or user == self.bot_user or event.get("subtype") not in OK_SUBTYPES):
            return
        eid = "evt_" + ts.replace(".", "_")
        target = self.cfg.dir / "inbox" / f"{eid}.json"
        if eid in self._busy or target.exists():
            return
        if not await self._for_us(event, channel):
            return
        if user not in self.cfg.users:
            await self._unknown(user, channel)
            return
        if eid in self._busy or target.exists():   # it may have been taken during that await
            return
        self._busy.add(eid)
        try:
            who = self.cfg.users[user]
            attachments = [await self._download(f, eid) for f in event.get("files") or []]
            write_json(target, {
                "id": eid, "channel": channel, "thread_ts": event.get("thread_ts") or ts,
                "message_ts": ts, "user": user, "user_name": who.get("name", user),
                "role": who.get("role", "guest"), "text": html.unescape(event.get("text", "")),
                "attachments": attachments,
            })
            logger.info("queued %s from %s (%d files)", eid, who.get("name", user), len(attachments))
            await self._react(channel, ts, "eyes")
        finally:
            self._busy.discard(eid)

    async def _for_us(self, event: dict, channel: str) -> bool:
        """Is this message addressed to the bot? The same rule as ../src/slack_daemon.py."""
        if self.cfg.channels[channel].get("answer_all"):
            return True
        text, thread, me = event.get("text") or "", event.get("thread_ts"), self.bot_user
        if self._mentions_me(text):
            return True
        # History gives a top-level message that has replies its own ts as thread_ts.
        if thread in (None, event["ts"]) or re.search(r"<@[A-Z0-9]+", text):   # to the room, or to someone else
            return False
        # A thread follow-up needs no mention while the thread is just the bot and one person.
        # An API error propagates, so the catch-up sweep tries again instead of losing the message.
        ours, others = False, {event["user"]}
        try:
            async for m in self._pages(self.web.conversations_replies, channel=channel, ts=thread):
                if m.get("user") == me:
                    ours = True
                else:
                    ours = ours or self._mentions_me(m.get("text") or "")
                    others.add(m.get("user") or m.get("bot_id"))
        except SlackApiError as exc:
            if exc.response.get("error") in PERMANENT:   # the thread is gone: never retry it
                return False
            raise
        return ours and len(others) == 1

    def _mentions_me(self, text: str) -> bool:
        return bool(re.search(rf"<@{re.escape(self.bot_user)}[|>]", text))

    async def _unknown(self, user: str, channel: str) -> None:
        target = self.cfg.dir / "inbox" / f"sys_unknown_{user}.json"
        if target.exists():
            return
        name = user
        try:
            u = (await self.web.users_info(user=user))["user"]
            name = u.get("real_name") or u.get("name") or user
        except Exception as exc:
            logger.info("users.info failed for %s: %s", user, exc)
        logger.warning("message from unlisted user %s (%s) was NOT relayed", user, name)
        write_json(target, {
            "id": target.stem, "type": "unknown_user", "user": user, "user_name": name,
            "channel": channel, "note": "Not in the allowlist, so their messages are not relayed. "
            "Ask the owner, then add them under users in the relay config and restart the relay.",
        })

    async def _download(self, f: dict, eid: str) -> dict:
        name = safe_name(f.get("name", ""))
        info = {"name": name, "mimetype": f.get("mimetype", ""), "path": None}
        try:
            url = f.get("url_private_download") or f.get("url_private")
            if not url:   # Slack Connect uploads can arrive as a bare id
                f = (await self.web.files_info(file=f["id"]))["file"]
                url = f.get("url_private_download") or f.get("url_private")
                info["name"] = name = safe_name(f.get("name", name))
                info["mimetype"] = f.get("mimetype", info["mimetype"])
            u = urlparse(url or "")
            if u.scheme != "https" or not (u.hostname or "").endswith(".slack.com"):
                raise ValueError("not a Slack-hosted file")   # never send the token elsewhere
            dest = self.cfg.dir / "files" / eid / f"{safe_name(f.get('id', 'f'))}_{name}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=self.ssl)) as s:
                async with s.get(url, headers={"Authorization": f"Bearer {self.bot_token}"},
                                 timeout=aiohttp.ClientTimeout(total=120)) as r:
                    r.raise_for_status()
                    if r.content_type == "text/html" and "html" not in info["mimetype"]:
                        raise ValueError("Slack returned a login page, not the file")
                    if (r.content_length or 0) > MAX_FILE:
                        raise ValueError("file too large")
                    size = 0
                    with open(dest, "wb") as out:
                        async for block in r.content.iter_chunked(65536):
                            size += len(block)
                            if size > MAX_FILE:
                                raise ValueError("file too large")
                            out.write(block)
            info["path"] = str(dest)
        except Exception as exc:
            logger.warning("attachment %s failed: %s", name, exc)
            info["error"] = str(exc)
        return info

    async def _pages(self, method, **kw):
        cursor = None
        while True:
            r = await method(**kw, limit=200, cursor=cursor)
            for m in r.get("messages") or []:
                yield m
            cursor = (r.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return

    def _cursors(self) -> dict[str, float]:
        try:
            saved = json.loads(self.cursor_file.read_text())
        except (FileNotFoundError, ValueError):
            return {}
        # Older versions kept one number for every channel.
        return saved if isinstance(saved, dict) else dict.fromkeys(self.cfg.channels, saved)

    async def catch_up(self) -> None:
        """Read history for anything the socket missed. ingest() is idempotent."""
        cursors = self._cursors()
        for channel in self.cfg.channels:
            started = time.time()
            if channel not in cursors:
                cursors[channel] = started
                write_json(self.cursor_file, cursors)
            try:
                await self._catch_up_channel(channel, cursors[channel], started)
            except Exception as exc:   # one broken channel must not deafen the others
                logger.warning("catch-up of %s: %s: %s", channel, type(exc).__name__, exc)
                continue
            # Only a completed sweep moves the cursor, and it overlaps the next one by a minute.
            cursors[channel] = started - 60
            write_json(self.cursor_file, cursors)

    async def _catch_up_channel(self, channel: str, oldest: float, started: float) -> None:
        missed = {}
        async for m in self._pages(self.web.conversations_history, channel=channel,
                                   oldest=f"{min(oldest, started - THREAD_LOOKBACK):.6f}"):
            if float(m["ts"]) >= oldest:
                missed[m["ts"]] = m
            if float(m.get("latest_reply") or 0) >= oldest:
                async for reply in self._pages(self.web.conversations_replies, channel=channel,
                                               ts=m["ts"], oldest=f"{oldest:.6f}"):
                    if float(reply["ts"]) >= oldest:
                        missed[reply["ts"]] = reply
        for ts in sorted(missed, key=float):   # history comes newest first
            await self.ingest(missed[ts], channel)

    # ---- session -> Slack ------------------------------------------------------------

    async def pump_once(self) -> None:
        for path in sorted((self.cfg.dir / "outbox").glob("*.json")):
            try:
                msg = json.loads(path.read_text())
                if not isinstance(msg, dict):
                    raise ValueError("not an object")
            except ValueError as exc:
                self._fail(path, f"unreadable outbox file: {exc}")
                continue
            if msg.get("retry_at", 0) > time.time():
                continue
            try:
                await self._deliver(path, msg)
                path.rename(self.cfg.dir / "sent" / path.name)
                shutil.rmtree(path.with_name(f"{path.stem}_files"), ignore_errors=True)
                if msg.get("react_ts"):
                    await self._react(msg["channel"], msg["react_ts"], "white_check_mark")
            except OFFLINE as exc:
                # Not an attempt: a laptop can be offline for hours, and the answer must still post.
                msg["offline"] = msg.get("offline", 0) + 1
                msg["retry_at"] = time.time() + min(30, 2 ** min(msg["offline"], 5))
                if msg["offline"] == 1:
                    logger.warning("post %s is waiting for the network: %s", path.name, exc)
                write_json(path, msg)
            except Exception as exc:
                code = exc.response.get("error", "") if isinstance(exc, SlackApiError) else ""
                msg["attempts"] = msg.get("attempts", 0) + 1
                msg["error"] = code or f"{type(exc).__name__}: {exc}"
                logger.warning("post %s failed (attempt %d): %s", path.name, msg["attempts"], msg["error"])
                msg["retry_at"] = time.time() + min(120, 2 ** msg["attempts"])
                write_json(path, msg)
                if code in PERMANENT or isinstance(exc, Refused) or msg["attempts"] >= MAX_ATTEMPTS:
                    self._fail(path, msg["error"])

    def _fail(self, path: Path, error: str) -> None:
        """Give up on a post, and wake the session to say so."""
        path.rename(self.cfg.dir / "failed" / path.name)
        write_json(self.cfg.dir / "inbox" / f"sys_failed_{path.stem}.json", {
            "id": f"sys_failed_{path.stem}", "type": "post_failed",
            "error": error, "file": f"failed/{path.name}"})

    async def _deliver(self, path: Path, msg: dict) -> None:
        if msg["channel"] not in self.cfg.channels:
            raise Refused("channel is not configured")
        if problem := text_problem(self.cfg, msg.get("text", "")):
            raise Refused(problem)
        parts = chunks(msg.get("text", ""))
        # Progress is saved after every step, so a retry never repeats what already posted.
        for part in parts[msg.get("posted", 0):]:
            r = await self.web.chat_postMessage(
                channel=msg["channel"], thread_ts=msg.get("thread_ts") or None, markdown_text=part)
            msg["posted"], msg["ts"] = msg.get("posted", 0) + 1, r["ts"]
            write_json(path, msg)
        root = (self.cfg.dir / "outbox").resolve()
        files = msg.get("files") or []
        for name in files[msg.get("uploaded", 0):]:
            f = Path(name).resolve()
            if root not in f.parents:
                raise Refused("file is not staged in outbox")
            await self.web.files_upload_v2(
                channel=msg["channel"], thread_ts=msg.get("thread_ts") or None,
                file=str(f), filename=f.name, title=f.name)
            msg["uploaded"] = msg.get("uploaded", 0) + 1
            write_json(path, msg)

    async def _react(self, channel: str, ts: str, name: str) -> None:
        try:
            await self.web.reactions_add(channel=channel, timestamp=ts, name=name)
        except Exception as exc:
            logger.info("reaction %s failed: %s", name, exc)

    # ---- housekeeping ----------------------------------------------------------------

    def check_unanswered(self) -> None:
        """Nobody is listening and a message is waiting: tell the owner, once per message."""
        if not self.cfg.alert_command or ear_armed(self.cfg):
            return
        for f in pending(self.cfg):
            if f.stem not in self._alerted and time.time() - f.stat().st_mtime > self.cfg.alert_after:
                self._alerted.add(f.stem)
                logger.warning("no ear armed and %s is waiting", f.stem)
                subprocess.Popen(self.cfg.alert_command, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
                return


async def forever(name: str, every: float, fn) -> None:
    while True:
        try:
            result = fn()
            if asyncio.iscoroutine(result):
                await result
        except Exception as exc:
            logger.warning("%s: %s: %s", name, type(exc).__name__, exc)
        await asyncio.sleep(every)


def _hard_exit() -> None:
    logging.shutdown()
    os._exit(1)


class Watchdog:
    """slack_sdk reconnects by itself but has been seen to wedge while the process stays alive, so
    after five minutes down we exit and let launchd or Docker start us fresh."""

    def __init__(self, client, cfg: Config, clock=time.monotonic, exit_fn=_hard_exit) -> None:
        self.client, self.cfg, self.clock, self.exit_fn = client, cfg, clock, exit_fn
        self.last_ok = clock()

    async def check(self) -> None:
        try:
            up = await self.client.is_connected()
        except Exception as exc:
            logger.warning("connection check failed: %s: %s", type(exc).__name__, exc)
            up = False
        now = self.clock()
        if up:
            self.last_ok = now
        write_json(self.cfg.dir / ".heartbeat", {"t": time.time(), "connected": up})
        if now - self.last_ok > WATCHDOG_GRACE:
            logger.error("Socket Mode down too long, exiting for a restart")
            self.exit_fn()


async def main(config_path: str) -> None:
    cfg = Config(config_path)
    ctx = ssl.create_default_context(cafile=certifi.where())
    token = cfg.bot_token_file.read_text().strip()
    web = AsyncWebClient(token=token, ssl=ctx)
    relay = Relay(cfg, web, token, ctx)
    relay.bot_user = (await web.auth_test())["user_id"]
    client = SocketModeClient(app_token=cfg.app_token_file.read_text().strip(), web_client=web)

    async def on_request(c, req) -> None:
        await c.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
        event = req.payload.get("event", {}) if req.type == "events_api" else {}
        if event.get("type") in ("message", "app_mention"):
            try:
                await relay.ingest(event, event.get("channel", ""))
            except Exception:
                logger.exception("ingest failed; the catch-up sweep will retry")

    client.socket_mode_request_listeners.append(on_request)
    # Before connect(), which can retry for ever inside slack_sdk.
    watchdog = asyncio.create_task(forever("watchdog", 30, Watchdog(client, cfg).check))
    await client.connect()
    logger.info("relay up: bot=%s channels=%s users=%d", relay.bot_user,
                list(cfg.channels), len(cfg.users))

    await asyncio.gather(
        forever("outbox", 0.7, relay.pump_once),
        forever("catch-up", CATCH_UP_EVERY, relay.catch_up),
        watchdog,
        forever("alerts", 60, relay.check_unanswered),
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main(ap.parse_args().config))
