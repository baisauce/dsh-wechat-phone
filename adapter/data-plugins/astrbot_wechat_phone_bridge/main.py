"""WeChat Phone Bridge platform adapter for AstrBot.

Runs an asyncio WebSocket server (LAN only). The Android collector app pushes
inbound WeChat messages; replies produced by the normal AstrBot pipeline come
back through send_by_session and are queued to the phone (humanized delay is
applied on-device by the collector).

Config keys (platform_config, flat):
  ws_host           bind address, default 0.0.0.0 (LAN)
  ws_port           default 6199
  token             shared secret; collector must present it via ?token= query
  auto_accept       true -> every inbound message enters pipeline; false -> whitelist only
  allowed_chats     list of chat titles (group names / contact remarks)
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid

from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Star
from astrbot.core.platform.astr_message_event import MessageSesion
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember, MessageType
from astrbot.core.platform.platform import Platform
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.register import register_platform_adapter
from astrbot.core import logger


class WxBridgeMessageEvent(AstrMessageEvent):
    """Custom event: base send() only records metrics, real delivery needs platform hook."""

    def __init__(self, message_str, message_obj, platform_meta, session_id, platform) -> None:
        super().__init__(message_str, message_obj, platform_meta, session_id)
        self.platform = platform

    async def send(self, message: MessageChain) -> None:
        try:
            sender_name = str(self.message_obj.sender.nickname or "")
        except Exception:
            sender_name = ""
        await self.platform.send_by_session(self.session, message,
                                            reply_to=self.message_obj.message_str,
                                            src_mid=str(self.message_obj.message_id or ""),
                                            reply_sender=sender_name)
        self._has_send_oper = True


class WechatPhoneBridgePlugin(Star):
    """Marker Star class: importing this module registers the platform adapter.

    The adapter itself (WechatPhoneBridgePlatform below) is what does the work;
    AstrBot requires every plugin to expose a Star subclass, even for
    adapter-only plugins.
    """

    def __init__(self, context) -> None:  # noqa: D401
        super().__init__(context)
        # The platform adapter never receives a Star context from AstrBot, but the
        # history trim needs the conversation manager, so keep a module-level handle.
        global _PLUGIN_CONTEXT
        _PLUGIN_CONTEXT = context


_TITLE_COUNT = re.compile(r"[（(]\d+[)）]\s*$")

# set by the Star above; the platform adapter is built by AstrBot without a context
_PLUGIN_CONTEXT = None


def norm_title(name) -> str:
    """Session title the way the collector reports it: spaces stripped, trailing member
    count "(12)" removed. WeChat rewrites that count whenever someone joins/leaves, so an
    exact string match against allowed_chats would silently kill the whole whitelist."""
    return _TITLE_COUNT.sub("", str(name or "").replace(" ", ""))


def prune_image_parts(history: list, keep: int, placeholder: str = "[图片已省略]") -> int:
    """Replace all but the newest `keep` image parts in a stored history, in place.

    A conversation row keeps each picture as an inline base64 part ("image_url"),
    and AstrBot rebuilds the request from that row, so an old picture is resent on
    every later turn. Turning the surplus into a one-line text placeholder keeps the
    dialogue readable (the model still knows a picture was there) at ~4 tokens
    instead of ~350 plus ~75 KB.

    Returns how many parts were replaced.
    """
    if keep < 0:
        keep = 0
    spots: list[tuple[int, int]] = []
    for i, msg in enumerate(history):
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for j, part in enumerate(content):
            if isinstance(part, dict) and part.get("type") == "image_url":
                spots.append((i, j))
    surplus = spots[:-keep] if keep else spots
    for i, j in reversed(surplus):
        history[i]["content"][j] = {"type": "text", "text": placeholder}
    return len(surplus)


def parse_listish(value) -> list:
    """Accept either a JSON list or a hand-typed 'A,B、C' string.

    Iterating a bare string yields single characters, which would turn a whitelist of
    one group into a set of letters and quietly drop every message.
    """
    if not value:
        return []
    if isinstance(value, str):
        return [p.strip() for p in value.replace("，", ",").replace("、", ",").split(",") if p.strip()]
    if isinstance(value, (list, tuple, set)):
        out = []
        for item in value:
            if isinstance(item, str):
                out.extend(parse_listish(item))
            elif item is not None:
                out.append(str(item).strip())
        return [x for x in out if x]
    return [str(value).strip()]


@register_platform_adapter(
    "wechat_phone_bridge",
    "微信群手机桥接：局域网 WebSocket 对接安卓采集端（无障碍/通知，无注入无协议）",
    default_config_tmpl={
        "ws_host": "0.0.0.0",
        "ws_port": 6199,
        "token": "change-me-shared-secret",
        "auto_accept": True,
        "allowed_chats": [],
        "wake_keywords": "哦小鲸,deepseek,鲸鲸,小鲸,大鲸",
    },
    adapter_display_name="微信群手机桥接",
    support_streaming_message=False,
)
class WechatPhoneBridgePlatform(Platform):
    def __init__(self, config: dict, settings: dict, event_queue) -> None:
        super().__init__(config, event_queue)
        pc = config or {}
        self.host = str(pc.get("ws_host") or "0.0.0.0")
        self.port = int(pc.get("ws_port") or 6199)
        self.token = str(pc.get("token") or "")
        self.auto_accept = bool(pc.get("auto_accept", True))
        self.allowed = {norm_title(x) for x in parse_listish(pc.get("allowed_chats"))}
        raw_kw = pc.get("wake_keywords") or "哦小鲸,deepseek,鲸鲸,小鲸,大鲸"
        parts = parse_listish(raw_kw)
        self.wake_keywords = [k.strip().lower() for k in parts if k.strip()]
        # how many pictures may stay inside one stored conversation (each one is
        # inline base64: ~75 KB on disk and ~350 tokens resent on every later turn)
        try:
            self.max_history_images = max(0, int(pc.get("max_history_images", 5)))
        except (TypeError, ValueError):
            self.max_history_images = 5
        self._clients: set = set()
        self._last_inbound: dict[str, tuple[str, float]] = {}  # session -> (text, ts)
        self._outbox: list = []  # (ts, payload) while no collector is attached
        # durable msg_id dedup: survives AstrBot restarts so the same message
        # (stable text-hash id from the collector) is never re-injected as new
        self._seen_file = os.path.join(os.getcwd(), "data", "wxb_seen.json")
        st = self._load_seen()
        self._seen: dict[str, float] = st["seen"]
        self._answered: dict[str, float] = st["answered"]
        self._sender_aliases = self._load_sender_aliases()

    def _load_seen(self) -> dict:
        try:
            with open(self._seen_file, encoding="utf-8") as f:
                raw = json.load(f)
            now = time.time()
            if isinstance(raw, dict) and "seen" in raw:
                seen = {k: v for k, v in raw["seen"].items() if now - v < 86400}
                ansr = {k: v for k, v in raw.get("answered", {}).items() if now - v < 86400}
                return {"seen": seen, "answered": ansr}
            # legacy flat format {mid: ts}
            flat = {k: v for k, v in raw.items() if now - v < 86400} if isinstance(raw, dict) else {}
            return {"seen": flat, "answered": {}}
        except Exception:
            return {"seen": {}, "answered": {}}

    def _save_seen(self) -> None:
        try:
            seen = dict(sorted(self._seen.items(), key=lambda kv: -kv[1])[:500])
            ansr = dict(sorted(self._answered.items(), key=lambda kv: -kv[1])[:500])
            with open(self._seen_file + ".tmp", "w", encoding="utf-8") as f:
                json.dump({"seen": seen, "answered": ansr}, f)
            os.replace(self._seen_file + ".tmp", self._seen_file)
        except Exception:
            pass

    def _load_sender_aliases(self) -> dict:
        """Load optional group-member nickname aliases (raw OCR name -> canonical)."""
        path = os.path.join(os.getcwd(), "data", "wxb_sender_aliases.json")
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                return {}
            aliases = {
                str(k).strip(): str(v).strip()
                for k, v in raw.items()
                if str(k).strip() and str(v).strip()
            }
            if aliases:
                logger.info("[wxb] loaded %d sender alias(es)", len(aliases))
            return aliases
        except FileNotFoundError:
            return {}
        except Exception as e:
            logger.warning("[wxb] sender alias file invalid, ignored: %s", e)
            return {}

    def _canonical_sender(self, name: str, *, is_group: bool) -> str:
        if not is_group:
            return name
        return self._sender_aliases.get(name, name)

    # ---- lifecycle -------------------------------------------------------
    def run(self):
        """Platform contract: return a coroutine object. Actual serving starts there."""
        return self._serve()

    async def _serve(self) -> None:
        try:
            from websockets.asyncio.server import serve
        except Exception:
            from websockets import serve  # type: ignore

        async def handler(ws):
            req = getattr(ws, "request", None)
            q = ""
            if req is not None:
                # websockets 15: Request.path carries the full request target incl. query
                path = str(getattr(req, "path", "") or "")
                url = getattr(req, "url", None)
                if "?" not in path and url is not None:
                    path = f"{getattr(url, 'path', '') or ''}?{getattr(url, 'query', '') or ''}"
                q = path.split("?", 1)[1] if "?" in path else ""
            elif hasattr(ws, "path"):
                p = str(ws.path or "")
                q = p.split("?", 1)[1] if "?" in p else ""
            tok = dict(p.split("=", 1) for p in q.split("&") if "=" in p).get("token", "")
            if self.token and tok != self.token:
                await ws.close(code=4401)
                return
            self._clients.add(ws)
            logger.info("[wxb] collector connected, clients=%d", len(self._clients))
            # flush anything that piled up while the collector was away (10-min TTL)
            now2 = time.time()
            pending = [p for (ts, p) in self._outbox if now2 - ts < 600]
            self._outbox.clear()
            for p in pending:
                try:
                    await ws.send(p)
                    logger.info("[wxb] flushed queued reply")
                except Exception:
                    break
            try:
                async for raw in ws:
                    await self._on_frame(raw)
            finally:
                self._clients.discard(ws)

        self._server = await serve(handler, self.host, self.port, max_size=2_000_000)
        logger.info("[wxb] ws listening on %s:%d", self.host, self.port)

    async def terminate(self) -> None:
        srv = getattr(self, "_server", None)
        if srv is not None:
            try:
                srv.close()
                await srv.wait_closed()
            except Exception:
                pass

    def meta(self) -> PlatformMetadata:
        return PlatformMetadata(
            id=str(self.config.get("id") or "wechat_phone_bridge"),
            name="wechat_phone_bridge",
            description="微信群手机桥接",
        )

    def create_event(self, message):
        return WxBridgeMessageEvent(
            message_str=message.message_str,
            message_obj=message,
            platform_meta=self.meta(),
            session_id=message.session_id,
            platform=self,
        )

    # ---- conversation hygiene ---------------------------------------------
    async def _trim_history_images(self, umo: str, keep: int | None = None) -> int:
        """Drop old picture parts from the stored conversation for this session.

        AstrBot keeps every image inline in the conversation row and rebuilds the
        request from that row, so an old picture is resent (and re-billed) on every
        later turn until the window drops it. `keep` is the number that may survive;
        the caller passes one less than the desired total because the picture of the
        current turn is appended by AstrBot right after this runs.
        """
        keep = self.max_history_images if keep is None else max(0, keep)
        mgr = getattr(_PLUGIN_CONTEXT, "conversation_manager", None)
        if mgr is None:
            logger.warning("[wxb] no conversation manager yet, cannot trim history images")
            return 0
        cid = await mgr.get_curr_conversation_id(umo)
        if not cid:
            return 0
        conv = await mgr.get_conversation(umo, cid)
        history = list(getattr(conv, "history", None) or [])
        if not history:
            return 0
        have = sum(1 for m in history if isinstance(m.get("content"), list)
                   for p in m["content"]
                   if isinstance(p, dict) and p.get("type") == "image_url")
        logger.info("[wxb] history holds %d picture(s), keeping %d", have, keep)
        if have <= keep:
            return 0
        dropped = prune_image_parts(history, keep)
        if dropped:
            await mgr.update_conversation(umo, cid, history=history)
            logger.info("[wxb] trimmed %d old image(s) from history, keeping %d", dropped, keep)
        return dropped

    # ---- inbound ---------------------------------------------------------
    async def _on_frame(self, raw) -> None:
        try:
            frame = json.loads(raw)
        except Exception:
            return
        t = frame.get("t")
        if t == "inbound":
            mid = str(frame.get("msg_id") or "")[:64] or uuid.uuid4().hex
            now = time.time()
            ans_ts = self._answered.get(mid)
            if ans_ts is not None and now - ans_ts < 86400:
                logger.info("[wxb] msg %s already answered, ignored", mid[:12])
                return
            seen_ts = self._seen.get(mid)
            if seen_ts is not None and now - seen_ts < 90:
                logger.info("[wxb] duplicate msg %s ignored (in-flight)", mid[:12])
                return
            # seen long ago but never answered (reply lost / crash mid-flight):
            # accept the resend so the mention gets its answer
            self._seen[mid] = now
            self._save_seen()
            group = str(frame.get("group") or "").strip()
            sender = str(frame.get("sender") or "").strip()
            text = str(frame.get("text") or "").strip()
            kind = str(frame.get("kind") or ("group" if group else "user"))
            chat_name = group or sender
            # pictures the collector cropped off the screen (base64 JPEG)
            raw_images = frame.get("images") or []
            if not isinstance(raw_images, list):
                raw_images = []
            images = [b for b in raw_images if isinstance(b, str) and b][:3]
            if not text and not images:
                return
            if not self.auto_accept and norm_title(chat_name) not in self.allowed:
                return
            abm = AstrBotMessage()
            abm.self_id = self.meta().id
            abm.type = MessageType.GROUP_MESSAGE if kind == "group" else MessageType.FRIEND_MESSAGE
            abm.session_id = f"{kind}:{chat_name}"
            member = self._canonical_sender(sender, is_group=kind == "group")
            abm.sender = MessageMember(user_id=f"{chat_name}|{member or 'unknown'}", nickname=member or chat_name or "未知")
            abm.message_str = text or "[图片]"
            abm.message = [Plain(text)] if text else []
            for b64 in images:
                try:
                    abm.message.append(Image.fromBase64(b64))
                except Exception as e:
                    logger.warning("[wxb] image attach failed: %s", e)
            wake = bool(frame.get("at"))
            if not wake and abm.type == MessageType.GROUP_MESSAGE and self.wake_keywords:
                low = text.lower()
                if any(kw in low for kw in self.wake_keywords):
                    wake = True
                    logger.info("[wxb] keyword wake in group %s: %s", group, text[:40])
            if wake and abm.type == MessageType.GROUP_MESSAGE:
                # explicit @mention or name-drop -> mark as addressed so pipeline wakes
                try:
                    from astrbot.api.message_components import At
                    abm.message.insert(0, At(qq=abm.self_id, name=""))
                except Exception:
                    pass
            abm.message_id = mid
            abm.timestamp = int(frame.get("ts") or now)
            abm.raw_message = frame
            # The model can answer through the send_message_to_user tool, which goes
            # platform.send_message -> send_by_session(session, chain) and carries NO
            # reply_to. Remember what this session last said so the collector can still
            # put a quote card on the answer (the "quote when one bubble behind" rule).
            self._last_inbound[abm.session_id] = (text, time.time())
            ev = self.create_event(abm)
            if images:
                # AstrBot stores image parts inline (base64) inside the conversation
                # row and resends them on every later turn. Keep only the newest few:
                # the picture a group is still talking about is the last one or two,
                # and each leftover costs ~350 tokens per turn plus ~75 KB of DB.
                try:
                    await self._trim_history_images(
                        ev.unified_msg_origin, keep=max(0, self.max_history_images - 1))
                except Exception as e:
                    logger.warning("[wxb] history image trim failed: %s", e)
            self.commit_event(ev)
        elif t == "ack":
            logger.debug("[wxb] ack %s ok=%s err=%s", frame.get("msg_id"), frame.get("ok"), frame.get("err"))

    # ---- outbound --------------------------------------------------------
    async def send_by_session(self, session: MessageSesion, message_chain: MessageChain,
                              reply_to: str | None = None, src_mid: str | None = None,
                              reply_sender: str | None = None) -> None:
        parts = []
        for comp in message_chain.chain:
            if isinstance(comp, Plain):
                parts.append(comp.text)
        body = "\n".join(p for p in parts if p and p.strip()).strip()
        if not body:
            return
        sid = str(session.session_id)
        if not reply_to:
            # tool-sent answers arrive without reply_to; fall back to what this
            # session last asked, but only while it is still the live topic
            last = self._last_inbound.get(sid)
            if last and time.time() - last[1] <= 600 and last[0]:
                reply_to = last[0]
        kind, _, target = sid.partition(":")
        payload = {
            "t": "send",
            "target": {"kind": kind or "user", "name": target},
            "text": body[:1500],
            "msg_id": uuid.uuid4().hex,
            "reply_to": (reply_to or "")[:200] or None,
            "reply_sender": (reply_sender or "")[:30] or None,
            "src_mid": src_mid or None,
        }
        if src_mid:
            self._answered[src_mid] = time.time()
            self._save_seen()
        await self._broadcast(json.dumps(payload, ensure_ascii=False))

    async def _broadcast(self, data: str) -> None:
        if not self._clients:
            self._outbox.append((time.time(), data))
            if len(self._outbox) > 20:
                self._outbox = self._outbox[-20:]
            logger.info("[wxb] no collector attached, reply queued (%d pending)", len(self._outbox))
            return
        dead = []
        for ws in list(self._clients):
            try:
                await ws.send(data)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._clients.discard(ws)
