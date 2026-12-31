# -*- coding: utf-8 -*-
"""main.py — WeChat ADB collector, RESIDENT-GROUP mode.

The phone lives inside one chat (home_chat, default "示例家庭群"). Loop:
  ensure screen is in that chat -> OCR -> cursor-diff new messages ->
  forward only @-mentions / wake-keyword hits to the AstrBot bridge ->
  reply_worker types answers back into the same window.

No list navigation, no row hunting, no scrolling backlog: the window is home.

Usage:
  python main.py                # normal run (device attached)
  python main.py --selftest     # protocol test against bridge, no adb
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import difflib
import hashlib
import io
import json
import logging
import os
import random
import re
import sys
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

from adb_client import Adb, AdbError  # noqa: E402
from gate import Gate  # noqa: E402
import ocr_channel as oc  # noqa: E402
import bridge_cfg  # noqa: E402

try:
    import websockets
except ImportError:
    print("websockets missing: python -m pip install websockets")
    raise SystemExit(1)

log = logging.getLogger("collector")

_TITLE_NORM = re.compile(r"[（(]\d+[)）]\s*$")
_PUNCT_STRIP = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)


def norm_text(t: str) -> str:
    """OCR-stable key basis: drop punctuation/space noise (它对。/它对· -> same)."""
    return _PUNCT_STRIP.sub("", t)[:40]


def msg_key(chat: str, m: dict, prev_text: str = "") -> str:
    # context-aware: same sender+text at a different position (newer predecessor)
    # is a NEW occurrence (repeated "@鲸鲸"), while restart re-scans of the same
    # position still hash identically and stay deduped.
    raw = (f"{chat}|{m.get('sender','')}|{norm_text(m.get('text',''))}"
           f"|{norm_text(prev_text)[:16]}")
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]


def msg_fp(chat: str, m: dict) -> str:
    """OCR-jitter-stable fingerprint: head+tail of normalized text only.
    Line-split differences (multi-line bubbles, dropped quote lines) keep the
    same fingerprint, so one real message can never be answered twice."""
    t = norm_text(m.get("text", ""))
    tail = t[-8:] if len(t) > 22 else ""
    raw = f"{chat}|{t[:14]}|{tail}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:12]


_SHINGLE_K = 6      # characters per shingle
_SKETCH_N = 64      # min-hash sketch size per bubble


def text_sketch(text: str, k: int = _SHINGLE_K, n: int = _SKETCH_N) -> tuple:
    """Order-insensitive min-hash sketch of a bubble's character k-grams.

    A crop only DROPS whole OCR lines - it never rewrites the remaining text - so
    two reads of the same bubble keep most of their 6-grams. The old head+tail
    fingerprint is blind to exactly this, because the head is what a crop removes;
    that is why one message was re-answered over and over (2026-11-28).

    CRC32 is used instead of hash() on purpose: Python's str hash is randomised per
    process, and these sketches are persisted in state.json across restarts.
    """
    t = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", text or "")
    if len(t) < k:
        return ()
    grams = {zlib.crc32(t[i:i + k].encode("utf-8")) for i in range(len(t) - k + 1)}
    return tuple(sorted(grams)[:n])


def sketch_overlap(a: tuple, b: tuple) -> float:
    """Containment-style similarity of two sketches: |A∩B| / min(|A|,|B|).

    Containment rather than Jaccard: a cropped re-read is a SUBSET of the original,
    and Jaccard would score that low precisely because the original is longer.
    """
    if not a or not b:
        return 0.0
    sa, sb = set(a), set(b)
    return len(sa & sb) / min(len(sa), len(sb))


_TITLE_LOOKALIKE = str.maketrans({
    "×": "x", "✕": "x", "✖": "x", "⨯": "x", "ⅹ": "x", "Ｘ": "x", "ｘ": "x",
})


def norm_title(t: str) -> str:
    """Chat title as we compare it: no spaces, no trailing member count, no case,
    and OCR lookalikes folded to their ASCII twin.

    WeChat titles are matched against `home_chat` on every cycle, so a single
    misread character makes the collector blind: on 2026-12-03 OCR read the group
    name "我不能再xx群" as "我不能再×x群" (multiplication sign) and the list lookup
    failed 888 times over 7.5 hours - the bot simply never found its own chat.
    """
    s = str(t or "").replace(" ", "").translate(_TITLE_LOOKALIKE).lower()
    return _TITLE_NORM.sub("", s)


_SENT_END = "。！？!?～~…"
_PUNCT_KEEP = "。！？!?～~…，,、;；："

# Quote the answered message whenever at least one newer bubble sits between it and the
# reply. Raise quote_gap in config.json only if a busy group makes quotes feel mechanical.
QUOTE_GAP_DEFAULT = 1


def flatten_reply(text: str) -> str:
    """Collapse LLM line breaks into ONE natural WeChat line.

    The persona tends to draft 'paragraphs' with \\n\\n; on a phone chat those
    breaks look machine-made (2026-11-03 feedback: no newlines inside a reply).
    Segments after sentence-final punctuation join directly, otherwise with a
    comma — everything stays one single line."""
    parts = [p.strip() for p in re.split(r"[ \t]*\n+[ \t]*", text) if p.strip()]
    if not parts:
        return ""
    out = parts[0]
    for p in parts[1:]:
        out += p if out[-1] in _PUNCT_KEEP else "，" + p
    return out


class Collector:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.adb = Adb(cfg["adb_path"], cfg.get("serial") or None)
        self.home = norm_title(cfg.get("home_chat", "示例家庭群"))
        self.nicknames = [str(x) for x in cfg.get("bot_nicknames", ["小鲸"])]
        self.wake_kw = [str(x).lower() for x in cfg.get("wake_keywords", [])]
        # Forward non-trigger group chatter too. The bridge marks it at=False so it
        # never wakes the agent; LivingMemory's passive group capture stores it for
        # summaries and per-member profiles.
        self.capture_all = bool(cfg.get("capture_all_group_messages", False))
        if self.capture_all:
            log.info("capture_all_group_messages enabled: non-trigger group "
                     "messages will be forwarded with at=false")
        self.poll = float(cfg.get("list_poll_s", 5.0))
        self.gate = Gate(cfg, os.path.join(ROOT, "PAUSE"))
        bridge = cfg["bridge_ws"]
        self.token = bridge_cfg.resolve_token(cfg)
        self.bridge_url = f"{bridge}?token={self.token}" if self.token else bridge

        self._ws = None
        self._replies: asyncio.Queue = asyncio.Queue()
        self._ui_lock = asyncio.Lock()
        self._cursor: str = ""            # normalized newest-seen text in home chat
        self._seen: dict[str, float] = {}  # msgkey -> ts (TTL-pruned)
        self._self_sent: set[str] = set()
        self._reply_sent_ts = 0.0
        self._started = False
        self._quote_texts: list[str] = []   # @-messages forwarded in current batch
        self._backlog: list[dict] = []      # startup history @-mentions, answered one-by-one
        self._history_answered: set[str] = set()
        self._fp_answered: set[str] = set()   # OCR-stable fingerprints already answered
        self._fp_recent: dict[str, float] = {}  # fp -> last forward ts (15min window)
        # Full normalized texts of recently forwarded bubbles. A history page re-read
        # can crop a bubble mid-way (only its tail lines visible), which changes both
        # msg_key and msg_fp and slipped past every hash-based dedup: the same message
        # was answered twice (2026-11-27 18:26 and 18:41). Text overlap catches that.
        self._recent_forwarded: list[tuple[float, str, str, tuple]] = []
        self._mid_fp: dict[str, str] = {}    # sent msg_id -> fp (for answer marking)
        self._fp_inflight: dict[str, tuple] = {}  # fp -> (ts, batch): cross-path dup claim
        self._batch_seq = 0
        self._self_full: list[str] = []      # untruncated norms of my own bubbles
        self._self_fps: set[str] = set()     # fingerprints of self-side bubbles seen
        self._last_member_sender: str | None = None  # sticky group name for OCR parsing
        self._recovery_done = False
        # adb-loss bookkeeping: a dropped cable used to be invisible (every adb
        # call returned "" instead of raising), so the collector could sit blind
        # for hours while heartbeats kept ticking. Now the first failure is loud.
        self._adb_down_since: float | None = None
        self._adb_last_nag = 0.0
        # frame the last OCR pass came from (picture-bubble detection, see _parse_messages_sync)
        self._last_png: bytes | None = None
        self._last_png_ts = 0.0
        self._state_file = os.path.join(HERE, "state.json")
        self._load_state()

    def _load_state(self) -> None:
        """Persist cursor/seen across restarts so a restart never re-forwards old @s."""
        try:
            st = json.load(open(self._state_file, encoding="utf-8"))
            self._cursor = st.get("cursor", "")
            self._seen = {k: v for k, v in (st.get("seen") or {}).items()
                          if time.time() - v < 86400}
            self._self_sent = set(st.get("self_sent") or [])
            self._fp_answered = set(st.get("fp_answered") or [])
            self._fp_recent = {k: v for k, v in (st.get("fp_recent") or {}).items()
                               if time.time() - v < 86400}
            self._history_answered = set(st.get("history_answered") or [])
            self._mid_fp = {k: v for k, v in (st.get("mid_fp") or {}).items()}
            self._self_full = list(st.get("self_full") or [])
            self._self_fps = set(st.get("self_fps") or [])
            # crop-proof dedup must survive restarts: a cropped re-read right after a
            # restart re-answered an already-answered message (2026-11-27 18:47)
            now = time.time()
            self._recent_forwarded = []
            for ent in (st.get("recent_forwarded") or []):
                try:
                    if len(ent) == 5:
                        ts, snd, txt, lines, sk = ent
                        self._recent_forwarded.append(
                            (float(ts), str(snd), str(txt), tuple(lines or ()),
                             tuple(sk or ()) or text_sketch(str(txt))))
                    elif len(ent) == 4:
                        ts, snd, txt, lines = ent
                        self._recent_forwarded.append(
                            (float(ts), str(snd), str(txt), tuple(lines or ()),
                             text_sketch(str(txt))))
                    elif len(ent) == 2:      # v1.1.1 shape: only (ts, text)
                        ts, txt = ent
                        self._recent_forwarded.append(
                            (float(ts), "", str(txt), self._lines_of(str(txt)),
                             text_sketch(str(txt))))
                except Exception:
                    continue
            self._recent_forwarded = [e for e in self._recent_forwarded
                                      if now - e[0] < 86400]
            self._started = bool(self._seen)
            if self._started:
                log.info("state restored: cursor=%r, %d seen", self._cursor[:20], len(self._seen))
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("state load failed: %s", e)

    def _save_state(self) -> None:
        try:
            json.dump({"cursor": self._cursor, "seen": self._seen,
                       "self_sent": list(self._self_sent)[-100:],
                       "history_answered": list(self._history_answered)[-100:],
                       "fp_answered": list(self._fp_answered)[-200:],
                       "mid_fp": dict(list(self._mid_fp.items())[-60:]),
                       "self_full": self._self_full[-80:],
                       "self_fps": list(self._self_fps)[-150:],
                       "fp_recent": {k: v for k, v in sorted(
                           self._fp_recent.items(), key=lambda kv: -kv[1])[:200]},
                       "recent_forwarded": self._recent_forwarded[-60:]},
                      open(self._state_file + ".tmp", "w", encoding="utf-8"), ensure_ascii=False)
            os.replace(self._state_file + ".tmp", self._state_file)
        except Exception as e:
            log.warning("state save failed: %s", e)

    # ---- self memory ---------------------------------------------------------
    def _note_self(self, text: str) -> None:
        """Remember a self-side bubble so a later OCR misread (first line of a
        long reply re-seen as a left bubble from 'someone else') can be caught:
        the fragment is then matched as a SUBSTRING of our full text."""
        nf = _PUNCT_STRIP.sub("", text)
        if nf and nf not in self._self_full:
            self._self_full.append(nf)
            if len(self._self_full) > 120:
                self._self_full = self._self_full[-100:]
            self._self_fps.add(msg_fp(self.home, {"text": text}))

    def _note_self_from_screen(self, m: dict) -> None:
        """Refresh self memory for a bubble the parser considers ours.

        Geometry cannot be trusted for long bubbles on this phone (own and member
        bubbles have identical margins), so only accept it when the TEXT confirms
        ownership. Otherwise a member message gets recorded as ours and is then
        permanently filtered out by _is_my_text - a member reply was silently
        swallowed this way (2026-11-28).
        """
        if m.get("is_self") and self._is_my_text(m["text"]):
            self._note_self(m["text"])

    def _self_sketch(self, full: str) -> tuple:
        """Cached n-gram sketch of one of our own texts (see text_sketch)."""
        cache = self.__dict__.setdefault("_self_sk_cache", {})
        if full not in cache:
            if len(cache) > 240:
                cache.clear()
            cache[full] = text_sketch(full)
        return cache[full]

    def _is_my_text(self, text: str) -> bool:
        t = norm_text(text)
        if not t:
            return False
        if t in self._self_sent:
            return True
        if msg_fp(self.home, {"text": text}) in self._self_fps:
            return True
        if len(t) >= 5:
            for full in reversed(self._self_full[-60:]):
                if t in full:
                    return True
        # OCR-jitter tolerant fallback: a single misread character (诶 -> 矣) breaks
        # the substring test above, and the bubble was then filed as a member's
        # message - a member got blamed for our reply (2026-11-28). Sketches survive
        # that kind of noise.
        sk = text_sketch(text)
        if sk:
            for full in reversed(self._self_full[-30:]):
                if sketch_overlap(sk, self._self_sketch(full)) >= 0.8:
                    return True
        return False

    # ---- wake rules --------------------------------------------------------
    _QUOTE_ECHO_RE = re.compile(r"\s([^\s:：@]{1,24})[:：]")

    def _own_text(self, text: str) -> str:
        """Strip the quoted-echo tail (' <someone>：<quoted old msg>') from a merged
        bubble: the echo is someone else's OLD text, its @/keywords must NOT count
        as a fresh call — quoting an already-answered @ used to double-trigger.
        Colon segments at the very start (member's own 'X：...' line) are kept;
        quotes of MY messages wake via _is_quoting_me on the full text."""
        for m in self._QUOTE_ECHO_RE.finditer(text):
            name = m.group(1)
            if any(n in name or name in n for n in self.nicknames):
                continue          # '鲸鲸: ...' segment — quoting me, wake allowed
            return text[:m.start()].strip()
        return text

    def _is_quoting_me(self, text: str) -> bool:
        """A member quoting one of MY messages: merged quote line contains
        '鲸鲸: ...' — semantically a reply to me, deserves an answer back."""
        t = text.replace("＠", "@")
        return any(f"{n}:" in t or f"{n}：" in t for n in self.nicknames)

    def _should_forward(self, text: str) -> bool:
        own = self._own_text(text).replace("＠", "@")
        if any(f"@{n}" in own for n in self.nicknames):
            return True
        if self._is_quoting_me(text):
            return True
        low = own.lower()
        return any(k in low for k in self.wake_kw)

    def _is_at(self, text: str) -> bool:
        own = self._own_text(text).replace("＠", "@")
        return (any(f"@{n}" in own for n in self.nicknames)
                or self._is_quoting_me(text))

    def _is_real_at(self, text: str) -> bool:
        """Only a literal @nickname in the member's OWN text.

        The rescue sweep uses this instead of _is_at(): a quote-echo ("<me>: ...")
        counts as a reply in the live path, but when history pages are re-read a
        bubble can be cropped down to just its quote line, and treating that as a
        fresh @ re-answers a message that was already handled.
        """
        own = self._own_text(text).replace("＠", "@")
        return any(f"@{n}" in own for n in self.nicknames)

    @staticmethod
    def _norm_full(text: str) -> str:
        """Normalize for overlap comparison WITHOUT the 40-char cut of norm_text()."""
        return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", text or "")

    @staticmethod
    def _lines_of(text: str) -> tuple[str, ...]:
        """Normalized OCR lines long enough to identify a bubble.

        A crop only DROPS lines, it never rewrites them: two reads of the same
        bubble that were cropped differently still share at least one whole line.
        """
        out = []
        for ln in (text or "").split("\n"):
            n = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", ln)
            if len(n) >= 8:
                out.append(n)
        return tuple(out)

    @staticmethod
    def _same_sender(a: str | None, b: str | None) -> bool:
        """Lenient sender match: OCR truncates and drifts, so a short nickname and the
        same nickname with a suffix must compare equal (e.g. "X" vs "X听歌").

        Empty on either side counts as "unknown, do not block on it" - the other
        signals (hashes/overlap) still have to fire.
        """
        x, y = Collector._norm_full(a or ""), Collector._norm_full(b or "")
        if not x or not y:
            return True
        return x == y or x in y or y in x

    @staticmethod
    def _char_edits(a: str, b: str) -> int:
        """How many characters a reader would call "different" between two texts.

        Insertions and deletions count their full span, substitutions count one - which
        is the shape of an OCR slip (衢 read as 戳), the thing this is used to absorb.
        """
        sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
        cost = 0
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                continue
            cost += max(i2 - i1, j2 - j1)
        return cost

    def _read_more_than(self, prev: str, text: str, min_new: int = 6) -> bool:
        """True when this read says substantially MORE than an earlier forwarded crop.

        `prev` is the normalized text `_recent_dup` matched. A bubble that was read
        while clipped (only its first line above the input bar) is recorded as
        forwarded; the complete read then CONTAINS that crop, so containment and
        n-gram overlap both scream "duplicate" and the message is never answered.
        Only a strict prefix with real new content counts, and the earlier crop must
        be clearly shorter - OCR noise glued onto a full read must not resurrect it.
        """
        cur = self._norm_full(text)
        if not prev or len(cur) <= len(prev) or not cur.startswith(prev):
            return False
        # `_recent_dup` returns the FIRST match in time order, which can be an older
        # and shorter crop. If ANY recent forward already contains this whole read,
        # the bubble was answered in a more complete form - this is a re-read, not
        # new content. Without this the sweep re-answered a 30-char crop of a
        # 43-char message that had just been answered (2026-12-14 00:26).
        now = time.time()
        for ts, _s, p, _l, _k in self._recent_forwarded:
            if now - ts < 7200 and len(p) >= len(cur) and cur in p:
                return False
        return len(cur) - len(prev) >= min_new and len(prev) <= 0.8 * len(cur)

    def _recent_dup(self, text: str, sender: str | None = None,
                    window_s: float = 7200, min_overlap: int = 18) -> str | None:
        """Matched earlier text when `text` looks like a re-crop of what we sent.

        Hash-based dedup (msg_key/msg_fp) cannot see this: cropping changes the head
        of the text, so both hashes change. Three signals, cheapest first:
          - one normalized text contains the other (classic prefix/suffix crop),
          - an 18+ character common substring,
          - a WHOLE shared OCR line plus the same sender name. This last one is what
            catches two different crops of one bubble: crop A keeps the first line,
            crop B keeps the second line plus a quote-echo line appended by OCR, and
            their 12-char overlap alone stayed under the substring threshold
            (2026-11-28 09:21 / 09:22, same message answered three times).

        Rescue paths always ask (gate=True). The live path asks only when the cursor
        is gone, i.e. when position-based semantics no longer apply.
        """
        cur = self._norm_full(text)
        cur_lines = set(self._lines_of(text))
        cur_sketch = text_sketch(text)
        if len(cur) < 8 and not cur_lines:
            return None
        now = time.time()
        keep: list[tuple] = []
        hit: str | None = None
        for ts, s_prev, prev, prev_lines, prev_sk in self._recent_forwarded:
            if now - ts >= window_s:
                continue
            keep.append((ts, s_prev, prev, prev_lines, prev_sk))
            if hit is not None or not prev:
                continue
            # Character n-gram sketch: the fingerprint that survives a crop, because
            # cropping drops lines instead of rewriting the rest. Sender is ignored
            # (OCR reassigns it between reads of one bubble).
            if sketch_overlap(cur_sketch, prev_sk) >= 0.75:
                hit = prev
                continue
            # Sender is NOT part of the strong signals: OCR reassigns it between
            # reads of the same bubble (observed two different member names for a
            # single message, 2026-11-28), so gating on it re-admitted duplicates.
            # Only the weak line-level signal keeps the sender check.
            if len(cur) >= 10 and (cur in prev or prev in cur):
                hit = prev
                continue
            if len(cur) >= min_overlap:
                m = difflib.SequenceMatcher(None, cur, prev, autojunk=False).find_longest_match(
                    0, len(cur), 0, len(prev))
                if m.size >= min_overlap:
                    hit = prev
                    continue
            if cur_lines and self._same_sender(sender, s_prev):
                # A crop drops lines but never rewrites them: any whole OCR line of
                # the candidate still appears as a substring of the earlier text.
                # crop A keeps the first line (caught by containment above), crop B
                # keeps the second line plus a quote-echo line (caught here), and
                # their 12-char overlap alone stayed under the substring threshold.
                if any(len(ln) >= 10 and ln in prev for ln in cur_lines):
                    hit = prev
                    continue
            # One wrong glyph breaks every signal above: containment fails, the
            # 18-char LCS floor is longer than the whole message, and a single
            # substitution kills half of the 6-gram sketch. On 2026-11-30 22:32 the
            # same 16-char bubble ("把你做成衢州菜应该是什么菜@肥鱼酱") was rescued and
            # answered again an hour later only because the sweep read 衢 as 戳.
            # Short texts are compared as whole strings: same length (+/-1), same
            # sender, and at most one wrong character per dozen.
            if (10 <= len(cur) <= 40 and abs(len(cur) - len(prev)) <= 1
                    and self._same_sender(sender, s_prev)
                    and self._char_edits(cur, prev) <= max(1, len(cur) // 12)):
                hit = prev
        self._recent_forwarded = keep
        return hit

    # ---- screen helpers ------------------------------------------------------
    def _in_home_sync(self) -> tuple[bool, list]:
        png = self.adb.screencap()
        self._remember_png(png)
        lines = oc.ocr_png(png)
        title = norm_title(oc.top_title(lines, self._w))
        return (bool(title) and title == self.home), lines

    # ---- picture bubbles ---------------------------------------------------
    def _remember_png(self, png: bytes) -> None:
        """Keep the frame that the last OCR pass came from.

        Picture bubbles are found on pixels, so the parser needs the PNG the lines
        were read from. Threading it through every call site would touch a dozen
        signatures; the loop is strictly grab-then-parse, so a short TTL is enough
        and a stale frame is dropped rather than mis-attributed.
        """
        self._last_png = png
        self._last_png_ts = time.time()

    def _open_image_sync(self, block: dict) -> str | None:
        """Tap a picture open, screenshot the viewer, come back; None for stickers.

        A sticker does not leave the chat, a photo opens WeChat's viewer - the caller
        uses that to decide, so a sticker keeps the cheap bubble crop while a real
        picture is captured at up to screen width from the viewer's (better) cached
        copy instead of the ~450 px chat thumbnail.
        """
        x = (block["left"] + block["right"]) // 2
        y = (block["top"] + block["bottom"]) // 2
        self.adb.tap(x, y)
        time.sleep(1.3)
        shot = self.adb.screencap()
        photo = oc.viewer_photo_crop(shot)
        if photo is None:
            # The crop failed. If we are no longer looking at the chat, the tap DID open
            # something (viewer with a blurred backdrop, or a context menu) - back out so
            # the collector is never left stranded outside the conversation.
            if norm_title(oc.top_title(oc.ocr_png(shot), self._w)) != self.home:
                log.info("picture tap opened something else, backing out")
                self.adb.keyevent(4)
                time.sleep(0.9)
                if norm_title(oc.top_title(oc.ocr_png(self.adb.screencap()), self._w)) != self.home:
                    self._goto_home_sync()
            return None                   # sticker / nothing opened: keep the bubble crop
        # hide the viewer chrome (a tap toggles it) so the picture is unobstructed
        self.adb.tap(self._w // 2, self._h // 2)
        time.sleep(0.5)
        again = oc.viewer_photo_crop(self.adb.screencap())
        if again is not None:
            photo = again
        self.adb.keyevent(4)              # back to the chat
        time.sleep(1.0)
        if norm_title(oc.top_title(oc.ocr_png(self.adb.screencap()), self._w)) != self.home:
            log.info("after closing the picture viewer, returning to the chat")
            self._goto_home_sync()
        try:
            from PIL import Image
            img = Image.open(io.BytesIO(photo)).convert("RGB")
            if img.width > 1024:
                img = img.resize((1024, max(1, int(img.height * 1024 / img.width))))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=85, optimize=True)
            encoded = base64.b64encode(buf.getvalue()).decode()
            log.info("picture opened full-screen: %dx%d -> %d KB", img.width, img.height,
                     len(buf.getvalue()) // 1024)
            return encoded
        except Exception as e:
            log.warning("viewer crop encode failed: %s", e)
            return None

    def _open_merged_sync(self, card: dict) -> str | None:
        """Open a merged-chat-history card, OCR every page of the record, come back.

        The chat bubble only carries a preview ("Chat History for Group Chat" +
        two lines + "聊天记录"). Tapping it opens WeChat's RecordDetailUI with the
        full record, message by message (sender + time + text). We read that page
        top to bottom (swiping until the screen stops changing), then BACK to the
        chat. Returns a plain-text transcript to attach to the triggering message.
        """
        def find_now():
            ls = oc.ocr_png(self.adb.screencap())
            for c in oc.find_merged_cards(ls, self._w, self._h):
                if oc.same_merged_card(c, card):
                    return c, ls
            return None, ls

        def restore_bottom() -> None:
            if scrolled:
                try:
                    self._settle_bottom_sync()
                except Exception:
                    log.debug("settle after merged read failed", exc_info=True)

        found, lines = find_now()
        scrolled = 0
        while found is None and scrolled < 5:
            # The view may have been settled to the bottom after a catch-up or the
            # startup recovery - the card's coordinates from the earlier page are
            # stale then. Scroll up (older) until the same preview is visible again.
            self.adb.swipe(self._w // 2, int(self._h * 0.35),
                           self._w // 2, int(self._h * 0.72), 400)
            time.sleep(0.7)
            scrolled += 1
            found, lines = find_now()
        if found is None:
            log.info("merged card for this message is not on screen; skipping")
            restore_bottom()
            return None
        card = found
        x = int((card["left"] + card["right"]) // 2)
        y = int(card.get("y") or (card["top"] + card["bottom"]) // 2)
        self.adb.tap(x, y)
        time.sleep(1.5)
        focus = self.adb.current_focus() or ""
        lines = oc.ocr_png(self.adb.screencap())
        in_detail = "RecordDetailUI" in focus
        if not in_detail:
            if norm_title(oc.top_title(lines, self._w)) == self.home:
                log.info("merged card tap did not open the detail page")
                restore_bottom()
                return None
            # Some other page opened (or the title no longer matches): back out so
            # the collector is never stranded outside the conversation.
            log.info("merged card tap opened something else (%r), backing out", focus[:60])
            self.adb.keyevent(4)
            time.sleep(1.0)
            if norm_title(oc.top_title(oc.ocr_png(self.adb.screencap()), self._w)) != self.home:
                self._goto_home_sync()
            restore_bottom()
            return None
        msgs: list[dict] = []
        last_sig = None
        for _page in range(10):
            parsed = oc.parse_merged_history(lines, self._w, self._h)
            oc.merge_merged_pages(msgs, parsed)
            sig = "\n".join(f"{m.get('time', '')}|{m.get('name', '')}|{m.get('text', '')}"
                            for m in parsed)
            if sig == last_sig:
                break
            last_sig = sig
            self.adb.swipe(self._w // 2, int(self._h * 0.75),
                           self._w // 2, int(self._h * 0.35), 400)
            time.sleep(0.8)
            lines = oc.ocr_png(self.adb.screencap())
        self.adb.keyevent(4)
        time.sleep(1.0)
        if norm_title(oc.top_title(oc.ocr_png(self.adb.screencap()), self._w)) != self.home:
            log.info("after closing the merged history, returning to the chat")
            self._goto_home_sync()
        restore_bottom()
        if not msgs:
            log.info("merged chat history opened but OCR found no messages")
            return None
        log.info("merged chat history read: %d message(s), %d chars",
                 len(msgs), sum(len(m.get("text", "")) for m in msgs))
        return oc.format_merged_history(msgs)

    def _encode_images(self, blocks: list[dict], png: bytes, limit: int = 2) -> list[str]:
        """Crop the picture bubbles and return base64 JPEGs, small enough for the bridge.

        The ceiling is set by what the CHAT BUBBLE actually renders, not by taste: a
        measured bubble on this phone is 800-930 px wide, so 1024 keeps every native
        pixel (no downscale, and never an upscale of a smaller sticker). JPEG q85 is
        the point where text baked into a picture survives re-encoding; going wider
        than the bubble only interpolates what WeChat already threw away.
        """
        out: list[str] = []
        for b in blocks[:limit]:
            try:
                from PIL import Image
                img = Image.open(io.BytesIO(png)).convert("RGB")
                crop = img.crop((max(0, b["left"] - 2), max(0, b["top"] - 2),
                                 min(img.width, b["right"] + 2), min(img.height, b["bottom"] + 2)))
                if crop.width > 1024:
                    ratio = 1024.0 / crop.width
                    crop = crop.resize((1024, max(1, int(crop.height * ratio))))
                buf = io.BytesIO()
                crop.save(buf, format="JPEG", quality=85, optimize=True)
                out.append(base64.b64encode(buf.getvalue()).decode())
            except Exception as e:
                log.warning("image encode failed: %s", e)
        return out

    def _goto_home_sync(self) -> bool:
        """Return to the home chat WITHOUT ever BACKing out of WeChat:
        on the list page tap the row directly; only BACK from other chat pages."""
        scrolled = 0
        for _ in range(5):
            ok, lines = self._in_home_sync()
            if ok:
                return True
            title = norm_title(oc.top_title(lines, self._w))
            if title and not oc.is_list_header(title) and not oc.is_non_chat_page(title):
                # some other chat page -> BACK lands on the list
                self.adb.keyevent(4)
                time.sleep(1.0)
                continue
            # First make sure WeChat is the app in front at all. The tab tap below is
            # a coordinate on WECHAT's chrome; on the launcher the same point is the
            # phone/dialer icon, which is how the collector spent 15:41-15:42 tapping
            # the home screen every few seconds while the bot stayed blind.
            focus = self.adb.current_focus() or ""
            if focus and "com.tencent.mm" not in focus:
                log.info("WeChat is not in front (%r), bringing it up", focus[:40])
                self.adb.shell("monkey -p com.tencent.mm -c android.intent.category.LAUNCHER 1")
                time.sleep(2.0)
                continue
            # list page (or unknown screen): find and tap our row by y
            rows = oc.list_rows(lines, self._w, self._h)
            row = next((r for r in rows if norm_title(r["title"]) == self.home), None)
            if row is None:
                # Two very different reasons the row is missing, and the old code gave
                # up on both: the phone sat on another tab (通讯录/发现/我) - 2026-12-03
                # 01:18-08:57 logged "home row not visible" 888 times and the bot was
                # blind for 7.5 hours - or the list was scrolled past the row.
                if oc.is_non_chat_page(title):
                    log.info("WeChat sits on %r, tapping the 微信 tab", title)
                    self.adb.tap(int(self._w * 0.125), int(self._h * 0.975))
                    time.sleep(1.2)
                    continue
                if not title and not rows:
                    # no WeChat chrome at all (launcher, another app, a blank frame):
                    # current_focus is empty on this ROM, so use the screen itself
                    log.info("no WeChat chrome on screen, bringing WeChat up")
                    self.adb.shell("monkey -p com.tencent.mm -c android.intent.category.LAUNCHER 1")
                    time.sleep(2.0)
                    continue
                if scrolled < 3:
                    scrolled += 1
                    log.info("home row not visible, scrolling the list down (%d/3)", scrolled)
                    self.adb.swipe(self._w // 2, int(self._h * 0.72),
                                   self._w // 2, int(self._h * 0.35), 400)
                    time.sleep(0.8)
                    continue
                log.info("home row not visible on list page")
                return False
            self.adb.tap(self._w // 2, int(row["y"]))
            time.sleep(1.5)
            ok, _ = self._in_home_sync()
            if ok:
                return True
            self.adb.keyevent(4)  # tapped wrong thing: one BACK lands on list (not out of app from a chat)
            time.sleep(0.8)
        return False

    # ---- message handling -----------------------------------------------------
    def _prune_seen(self):
        # 24h window, aligned with state.json persistence: the same message
        # (msg_key = text hash) is never re-forwarded across restarts.
        now = time.time()
        for k in [k for k, ts in self._seen.items() if now - ts > 86400]:
            del self._seen[k]
        if len(self._seen) > 1000:  # hard cap: keep newest
            newest = sorted(self._seen.items(), key=lambda kv: -kv[1])[:800]
            self._seen = dict(newest)

    # ---- screen capture seam + upward collection ---------------------------
    def _parse_messages_sync(self, lines: list, png: bytes | None = None) -> list[dict]:
        """Parse bubbles, carrying the last real member name across screens.

        WeChat paints a sender label only above the FIRST bubble of a consecutive
        run. When that label was scrolled off the top, or OCR missed it, the bubble
        used to be filed under the generic "群友" name — which is what made AstrBot's
        memory record real members (including the persona's "father") as an anonymous
        group member. Hand the last name actually read to the parser as the fallback.

        Pictures are handled here too: a photo has no OCR text, and a sticker with
        baked-in text ("已老实") reads as a text message from whoever spoke last.
        Blocks are found on the pixels, their inner text is dropped, and each block
        is hung on the message it belongs to so a mention can carry the picture.
        """
        png = png if png is not None else getattr(self, "_last_png", None)
        fresh = (time.time() - getattr(self, "_last_png_ts", 0)) < 8
        blocks: list[dict] = []
        cards: list[dict] = []
        if png and fresh:
            # Only inside the home chat. On the conversation list the group avatar is a
            # mosaic of photos and the unread badges are red, so the colour test finds a
            # "picture" that is really the list row - it was attached to a message and the
            # model answered about it (2026-12-03 15:45, "图里就一句衢州和良渚的话").
            in_home = norm_title(oc.top_title(lines, self._w)) == self.home
            if in_home:
                try:
                    blocks = oc.find_image_blocks(png, self._w, self._h, lines)
                except Exception as e:
                    log.warning("image block detect failed: %s", e)
                try:
                    cards = oc.find_merged_cards(lines, self._w, self._h)
                except Exception as e:
                    log.warning("merged card detect failed: %s", e)
        if blocks:
            lines = [l for l in lines
                     if not any(b["top"] - 4 <= l.cy <= b["bottom"] + 4 for b in blocks)]
        if cards:
            # A merged-chat card's title/preview/footer are not ordinary messages.
            # Keep them away from the message parser (otherwise the footer "聊天记录"
            # becomes a sender and the preview is glued to whatever came before);
            # the block is re-attached to the nearby message as `cards`.
            lines = [l for l in lines
                     if not any(c["top"] - 4 <= l.cy <= c["bottom"] + 4 for c in cards)]
        msgs = oc.extract_chat_messages(lines, self._w, self._h,
                                        bot_names=self.nicknames,
                                        last_sender=self._last_member_sender,
                                        is_mine=self._is_my_text)
        for m in msgs:
            # Belt and braces: the parser only sees single OCR lines, so a long own
            # bubble whose first line was cropped may still come back as a member
            # message. Re-check the assembled text.
            if not m["is_self"] and self._is_my_text(m["text"]):
                m["is_self"] = True
                m["sender"] = None
        for m in msgs:
            sender = m.get("sender")
            if not m["is_self"] and sender and sender not in self.nicknames:
                self._last_member_sender = sender
        self._attach_images(msgs, blocks, png)
        self._attach_cards(msgs, cards)
        return msgs

    def _attach_images(self, msgs: list[dict], blocks: list[dict], png: bytes | None) -> None:
        """Hang each picture on the message it belongs to.

        In a chat window a picture sits between two text bubbles. People usually
        post the picture first and the question second ("@我 这图里是什么"), so the
        preference is the FIRST message below the block; only when nothing follows
        close enough does it belong to the message above.
        """
        if not blocks or png is None:
            return
        for b in blocks:
            below = next((m for m in msgs if m["y"] > b["bottom"]), None)
            if below is not None and below["y"] - b["bottom"] < 300:
                below.setdefault("images", []).append({"box": b, "png": png})
                continue
            above = [m for m in msgs if m["y"] < b["top"]]
            if above and b["top"] - above[-1]["y"] < 200:
                above[-1].setdefault("images", []).append({"box": b, "png": png})

    def _attach_cards(self, msgs: list[dict], cards: list[dict]) -> None:
        """Hang each merged-chat-history card on the message that refers to it.

        Same preference as pictures: the first message below the card (people
        post the record, then "@bot 看这个"), else the message just above it.
        """
        for c in cards:
            below = next((m for m in msgs if m["y"] > c["bottom"]), None)
            if below is not None and below["y"] - c["bottom"] < 300:
                below.setdefault("cards", []).append(c)
                continue
            above = [m for m in msgs if m["y"] < c["top"]]
            if above and c["top"] - above[-1]["y"] < 200:
                above[-1].setdefault("cards", []).append(c)

    def _screen_msgs_sync(self) -> list[dict]:
        """One screen of messages; taps the unread pill first when the view is not at bottom."""
        png = self.adb.screencap()
        self._remember_png(png)
        lines = oc.ocr_png(png)
        import re as _re
        pill = [l for l in lines
                if _re.search(r"(new messages|条新消息|条消息)", l.text)
                and l.cx > self._w * 0.70 and self._h * 0.45 < l.cy < self._h * 0.85]
        if pill:
            self.adb.tap(int(pill[0].cx), int(pill[0].cy))
            time.sleep(1.0)
            png = self.adb.screencap()
            self._remember_png(png)
            lines = oc.ocr_png(png)
        return self._parse_messages_sync(lines, png)

    def _collect_upward_sync(self, max_pages: int) -> list[dict]:
        """Scroll up collecting pages, then return to the bottom.

        Returns messages in chronological order: reverse at PAGE level only
        (oldest page first) while preserving top-to-bottom order WITHIN each
        page — reversing the flat list would scramble message order and make
        the cursor jump backwards, causing missed and duplicate forwards.
        """
        screens: list[list[dict]] = []
        seen_keys: set[str] = set()
        pages_scrolled = 0
        for page in range(max(1, max_pages)):
            msgs = self._screen_msgs_sync()
            # dedup ACROSS pages only; two identical texts on the SAME screen are
            # two real messages (member re-sent) and must both survive
            page_keys = {msg_key(self.home, m) for m in msgs}
            kept = [m for m in msgs if msg_key(self.home, m) not in seen_keys]
            seen_keys |= page_keys
            if kept:
                screens.append(kept)
            if page == 0 or kept:
                self.adb.swipe(self._w // 2, int(self._h * 0.32),
                               self._w // 2, int(self._h * 0.72), 450)
                pages_scrolled += 1
                time.sleep(0.6)
            else:
                break  # no new content: history exhausted
        # return to bottom
        for _ in range(pages_scrolled):
            self.adb.swipe(self._w // 2, int(self._h * 0.72),
                           self._w // 2, int(self._h * 0.32), 350)
            time.sleep(0.4)
        # Blind swipe-back is not proof: WeChat can still sit a screen above the
        # newest message, and a message that arrives right then is clipped by the
        # input bar. Only its first line stayed readable, it was forwarded as a
        # complete message, and the model answered a half sentence (2026-12-13:
        # "@肥鱼酱小泉在群里的备注就是" arrived without "折腾怪，你结合…字写多点").
        # Converge on the bottom here so the next live read sees whole bubbles.
        try:
            self._settle_bottom_sync()
        except Exception:
            log.debug("settle after upward scan failed", exc_info=True)
        # screens[0] = newest (bottom) page; oldest first overall
        out: list[dict] = []
        for scr in reversed(screens):
            out.extend(scr)
        return out

    def _ensure_bottom_sync(self) -> bool:
        """One silent 'settle to bottom' probe, used ONLY on idle cycles.

        WeChat parks the chat wherever the last finger left it: if a human
        scrolled mid-history, every newer message (including @-mentions) sits
        BELOW the viewport and pure upward catch-up can never reach them
        (2026-11-03 '主人凶你啦' deadlock: cursor stayed visible inside a stale
        window, so 'after cursor' looked empty forever). Swipe once toward the
        newest, compare before/after signatures: unchanged = we were already at
        the bottom; changed = pull again next cycle until it stops moving.
        Cached for 30s so a settled screen is left completely alone."""
        now = time.time()
        if getattr(self, "_bottom_ok", False) and now - getattr(self, "_bottom_ts", 0.0) < 30:
            return True
        try:
            def sig() -> str:
                ls = oc.ocr_png(self.adb.screencap())
                return "|".join(sorted(l.text for l in ls if l.cy > self._h * 0.55)[:6])
            before = sig()
            self.adb.swipe(self._w // 2, int(self._h * 0.80),
                           self._w // 2, int(self._h * 0.30), 300)
            time.sleep(0.8)
            after = sig()
        except Exception:
            return False
        self._bottom_ts, self._bottom_ok = now, (before == after)
        return self._bottom_ok

    def _settle_bottom_sync(self, max_pulls: int = 4) -> list:
        """Drag the viewport down to the newest message; return fresh OCR lines.

        `_ensure_bottom_sync` only PROVES where the window is parked; this one
        moves it, so a page left standing in old history can never be read as
        live traffic (2026-11-05: a scroll back to Tuesday made hours-old
        messages look brand new). Bounded by max_pulls: a stuck screen must not
        spin here forever.
        """
        def sig(ls: list) -> str:
            return "|".join(sorted(l.text for l in ls if l.cy > self._h * 0.55)[:6])

        png = self.adb.screencap()
        self._remember_png(png)
        lines = oc.ocr_png(png)
        # With unread messages WeChat parks the viewport in history and swiping up
        # walks through them slowly; the pill jumps straight to the newest.
        import re as _re
        pill = [l for l in lines
                if _re.search(r"(new messages|条新消息|条消息)", l.text)
                and l.cx > self._w * 0.55 and self._h * 0.35 < l.cy < self._h * 0.90]
        if pill:
            self.adb.tap(int(pill[0].cx), int(pill[0].cy))
            time.sleep(1.0)
            png = self.adb.screencap()
            self._remember_png(png)
            lines = oc.ocr_png(png)
        for _ in range(max(1, max_pulls)):
            before = sig(lines)
            self.adb.swipe(self._w // 2, int(self._h * 0.80),
                           self._w // 2, int(self._h * 0.30), 300)
            time.sleep(0.8)
            png = self.adb.screencap()
            self._remember_png(png)
            lines = oc.ocr_png(png)
            if sig(lines) == before:
                break
        self._bottom_ts, self._bottom_ok = time.time(), True
        return lines

    def _settle_screen_sync(self) -> list[dict]:
        """Messages on the newest screen after settling down (the seam sims replace)."""
        return self._parse_messages_sync(self._settle_bottom_sync())

    def _locate_cursor(self, others: list[dict]) -> int:
        """Index of the cursor bubble on this screen, or -1.

        An empty cursor must never match: it would 'find' an emoji-only bubble
        and treat everything from the top of the screen as new.
        """
        if not self._cursor:
            return -1
        for i in range(len(others) - 1, -1, -1):
            if norm_text(others[i]["text"]) == self._cursor:
                return i
        return -1

    def _age_ok(self, m: dict, limit_s: float) -> bool:
        """False when WeChat's own stamp proves this bubble is older than the limit.

        No stamp above the bubble means 'unknown' and stays allowed, so normal
        live traffic is never blocked by this guard.
        """
        age = m.get("age_s")
        return age is None or age <= limit_s

    async def _handle_screen(self, lines: list) -> bool:
        """Cursor-diff; forward wake-rule hits. Returns True if anything forwarded."""
        msgs = self._parse_messages_sync(lines)
        for m in msgs:
            self._note_self_from_screen(m)
        others = [m for m in msgs if not m["is_self"] and not self._is_my_text(m["text"])]
        self._prune_seen()
        if not self._started:
            # startup: scan a few pages of history for unanswered @s
            self._started = True
            pages = int(self.cfg.get("history_pages", 3))
            if pages > 0:
                hist = await asyncio.to_thread(self._collect_upward_sync, pages)
                for m in hist:
                    self._note_self_from_screen(m)
                hist_others = [m for m in hist if not m["is_self"]
                               and not self._is_my_text(m["text"])]
                log.info("history scan: %d msgs across pages, %d from others", len(hist), len(hist_others))
                msgs = hist
                others = hist_others
            # Never erase a restored anchor just because this scan found no member
            # messages (a parked/self-only screen would do exactly that, and an empty
            # cursor is never locatable: settle + catch-up + sweep every cycle).
            if others:
                self._cursor = norm_text(others[-1]["text"])
            for m in msgs:
                self._seen[msg_key(self.home, m)] = time.time()
            log.info("home %r baseline: %d visible, cursor=%r", self.home, len(msgs), self._cursor[:20])
            hits = [m for m in others if self._is_real_at(m["text"])
                    and self._age_ok(m, float(self.cfg.get("backlog_max_age_s", 3 * 86400)))
                    and msg_key(self.home, m) not in getattr(self, "_history_answered", set())
                    and msg_fp(self.home, m) not in getattr(self, "_fp_answered", set())
                    and self._recent_dup(m["text"], m.get("sender")) is None]
            if hits:
                log.info("history has %d unanswered @-mention(s), queueing one-by-one", len(hits))
                self._backlog.extend(hits)
                return True
            return False
        # --- bottom-bubble completeness gate -------------------------------------
        # A fresh message can enter the read window clipped by the input bar: only
        # its first lines are visible, the rest is cut at body_bottom, and the half
        # text goes out as a whole message - the model then answers a sentence that
        # stopped mid-way (2026-12-13/14: an @-mention lost its last two lines), and
        # the sweep later re-answers the longer read as a new mention.
        # When the newest member message is a new trigger, settle to the bottom and
        # read again; if that read says more, it is the whole bubble - use it.
        if (others and self._should_forward(others[-1]["text"])
                and msg_key(self.home, others[-1]) not in self._seen):
            before = self._norm_full(others[-1]["text"])
            msgs2 = await asyncio.to_thread(self._settle_screen_sync)
            for m in msgs2:
                self._note_self_from_screen(m)
            others2 = [m for m in msgs2
                       if not m["is_self"] and not self._is_my_text(m["text"])]
            if others2:
                after = self._norm_full(others2[-1]["text"])
                if (len(after) > len(before)
                        and (after.startswith(before[:10]) or before.startswith(after[:10]))):
                    log.info("bottom bubble was clipped; re-read %d -> %d chars: %s",
                             len(before), len(after), after[:30])
                    msgs, others = msgs2, others2
        idx = self._locate_cursor(others)
        if idx < 0:
            # Not finding the anchor has two very different causes. Either the
            # window is PARKED in old history (a human scrolled up, a quote scroll
            # left it there) - then the page in front of us is NOT live traffic and
            # answering it means replying to hours-old messages (2026-11-05) - or
            # the chat simply moved past the cursor. Pull to the newest first and
            # re-locate there; the settled screen becomes the base either way.
            log.info("cursor lost: settling to the newest before reading")
            msgs2 = await asyncio.to_thread(self._settle_screen_sync)
            for m in msgs2:
                self._note_self_from_screen(m)
            msgs, others = msgs2, [m for m in msgs2
                                   if not m["is_self"] and not self._is_my_text(m["text"])]
            idx = self._locate_cursor(others)
            if idx < 0:
                log.info("still no anchor after settling down")
        catch = int(self.cfg.get("catchup_pages", 3))
        if idx < 0 and catch > 0:
            # cursor scrolled off (fast chatter): catch up by scanning upward
            log.info("cursor lost, catching up %d page(s) upward", catch)
            hist = await asyncio.to_thread(self._collect_upward_sync, catch)
            for m in hist:
                self._note_self_from_screen(m)
            hist_others = [m for m in hist if not m["is_self"]
                           and not self._is_my_text(m["text"])]
            if hist_others:
                others = hist_others
                msgs = hist
                # re-locate cursor inside the merged history
                idx = self._locate_cursor(others)
        if idx < 0:
            # Still no anchor. After a restart or a long unread backlog the stored
            # cursor can be far out of view, and the end-of-cycle update refuses to
            # move backwards onto an already-answered message - so this loop would
            # spin forever (2026-11-28: 3+ minutes of settling/catch-up, no traffic
            # read at all). Re-anchor to the newest message on a settled bottom
            # screen, mark the screen as seen, and skip traffic for one cycle.
            bottom_lines = await asyncio.to_thread(self._settle_bottom_sync)
            b_msgs = self._parse_messages_sync(bottom_lines)
            b_others = [m for m in b_msgs if not m["is_self"]
                        and not self._is_my_text(m["text"])]
            if b_others:
                # prefer a substantial message as the anchor: an "@nick" line that
                # OCR split off on its own normalizes to 3 chars and would be found
                # again only while that exact bubble is on screen
                solid = [m for m in b_others if len(norm_text(m["text"])) >= 8]
                anchor = (solid or b_others)[-1]
                self._cursor = norm_text(anchor["text"])
                # A mention can land exactly while the anchor was lost - the phone is
                # being used, the viewport bounces to the chat list and comes back with
                # no cursor. Marking the whole bottom screen as seen swallowed such a
                # message: on 2026-12-03 09:03 the bubble "肥鱼酱还愣着干啥快祝..."
                # became the new anchor and was never answered. Rescue the newest
                # trigger messages before swallowing the rest of the screen.
                rescue: list[tuple[dict, str, str]] = []
                live_limit = float(self.cfg.get("live_max_age_s", 7200))
                for m in b_others[-3:]:
                    if not self._should_forward(m["text"]):
                        continue
                    if not self._age_ok(m, live_limit):
                        continue
                    k2, fp2 = msg_key(self.home, m), msg_fp(self.home, m)
                    if k2 in self._seen or fp2 in self._fp_answered:
                        continue
                    if self._recent_dup(m["text"], m.get("sender")) is not None:
                        continue
                    rescue.append((m, k2, fp2))
                for m in b_msgs:
                    self._seen[msg_key(self.home, m)] = time.time()
                log.info("cursor re-anchored to newest: %r", self._cursor[:20])
                self._save_state()
                if rescue:
                    log.info("re-anchor rescued %d trigger message(s) before marking the screen seen",
                             len(rescue))
                    return await self._forward_hits(rescue, gate=True)
                return False
        fresh = others[idx + 1:] if idx >= 0 else others
        forwarded = False
        hits = []
        captures: list[tuple[dict, str, str]] = []
        now = time.time()
        live_limit = float(self.cfg.get("live_max_age_s", 7200))
        for j, m in enumerate(fresh):
            prev = fresh[j - 1] if j else (others[idx] if idx >= 0 else None)
            k = msg_key(self.home, m, prev["text"] if prev else "")
            fp = msg_fp(self.home, m)
            # Belt against the catch-up rewind storm: a fingerprint that was
            # ANSWERED never re-forwards, even via the position-first path.
            if fp in self._fp_answered:
                continue
            if not self._age_ok(m, live_limit):
                # provably old bubble in a freshly-read window: that is backlog,
                # not traffic - answer it only after a human actually asks for it
                log.info("live path skips %ds-old message: %s",
                         int(m.get("age_s") or 0), m["text"][:30])
                self._seen[k] = time.time()
                continue
            # Position is the primary dedup: everything AFTER the cursor is new,
            # even if identical text was seen before (same person re-sending).
            # Text overlap is checked on EVERY live read, not only when the cursor is
            # gone: after a catch-up the cursor can be FOUND again while the "fresh"
            # window still holds messages that were already forwarded (lagging cursor
            # plus re-read crops). Hashes cannot see those variants - one question was
            # answered three times this way at 11:41 (2026-11-28).
            dup = self._recent_dup(m["text"], m.get("sender"))
            # ...unless this read simply says MORE than the earlier crop. A bubble
            # clipped by the input bar got forwarded as half a sentence; when the
            # same bubble is read whole, every dedup signal calls it a duplicate
            # and the message stays unanswered (2026-12-14: the resent message was
            # skipped for 20 minutes as a "duplicate" of its own first half).
            if dup is not None and not self._read_more_than(dup, m["text"]):
                self._seen[k] = time.time()
                log.info("skip live re-read of an already forwarded bubble: %s",
                         m["text"][:30])
                continue
            if idx < 0:
                if k in self._seen:
                    continue
                # OCR-jitter guard on re-scan: same REAL message (stable head+tail
                # fingerprint) answered or forwarded within 15min -> artifact
                if fp in self._fp_answered or now - self._fp_recent.get(fp, 0) < 900:
                    continue
            self._seen[k] = time.time()
            if not self._should_forward(m["text"]):
                if self.capture_all:
                    captures.append((m, k, fp))
                continue  # cursor advances silently for non-trigger chatter
            hits.append((m, k, fp))
        # Passive capture goes out before the trigger hits so the next summary window
        # already contains the surrounding chatter, and it does not count as a wake.
        if captures:
            await self._forward_capture_hits(captures)
        # spread @-mentions beyond the bridge's debounce window (2s + adaptive)
        # so EACH gets its own answer with its own quote card, right sender
        forwarded = await self._forward_hits(hits, gate=False)
        if len(self._fp_recent) > 300:
            newest = sorted(self._fp_recent.items(), key=lambda kv: -kv[1])[:200]
            self._fp_recent = dict(newest)
        if others:
            cand = others[-1]
            # never REWIND the cursor onto an old answered message: a stale
            # mid-history viewport + upward catch-up used to reset the anchor
            # backwards every cycle (2026-11-03 parked-window amnesia loop)
            if idx >= 0 or msg_fp(self.home, cand) not in self._fp_answered:
                self._cursor = norm_text(cand["text"])
        self._save_state()
        return forwarded

    async def _forward_capture_hits(
        self, hits: list[tuple[dict, str, str]]
    ) -> int:
        """Push non-trigger group messages to the bridge for passive memory capture.

        These frames carry ``at=False`` and are deliberately NOT added to the
        trigger dedup bookkeeping (``_recent_forwarded`` / ``_fp_inflight`` /
        ``_quote_texts``). They are not replies waiting for an answer, do not
        wake AstrBot, and do not use the 6-second trigger spread.
        """
        if self._ws is None or not hits:
            return 0
        sent = 0
        for m, k, fp in hits:
            payload = {
                "t": "inbound",
                "kind": "group",
                "group": self.home,
                "sender": m.get("sender") or "群友",
                "text": m["text"],
                "at": False,
                "msg_id": f"cap:{k}",
                "ts": int(time.time()),
            }
            try:
                await self._ws.send(json.dumps(payload, ensure_ascii=False))
                sent += 1
                log.info("capture -> bridge: [%s] %s",
                         payload["sender"], m["text"][:50])
            except Exception as e:
                log.warning("capture ws send failed: %s", e)
                break
        return sent

    async def _forward_hits(self, hits: list[tuple[dict, str, str]],
                            batch: int | None = None, gate: bool = True) -> bool:
        """Send collected hits to the bridge, spaced beyond the debounce window so
        each mention gets its own answer with its own quote card.

        Cross-path dedup (gate=True, rescue paths — backlog/sweep): the stable fp
        is CLAIMED synchronously before the await, so no other gated path can also
        send the same physical message while this one is in flight (2026-11-03
        double-answer incident). The LIVE path calls with gate=False: identical
        text appearing AFTER the cursor is an intentional human re-send there —
        position, not fp, decides (S5/S16 semantics). Every call claims the fp,
        and the recovery cursor boundary keeps live and rescue from covering the
        same message, so turning the live gate off loses nothing."""
        if batch is None:
            batch = self._batch_seq
            self._batch_seq += 1
        now = time.time()
        self._fp_inflight = {k: v for k, v in self._fp_inflight.items()
                             if now - v[0] < 600}
        forwarded = False
        span = float(self.cfg.get("at_spread_s", 6.0))
        for n, (m, k, fp) in enumerate(hits):
            if self._ws is None:
                break
            prev = self._fp_inflight.get(fp)
            if gate and prev and prev[1] != batch and time.time() - prev[0] < 120:
                log.info("skip duplicate forward (other path claimed): %s", m["text"][:30])
                continue
            if gate:
                dup = self._recent_dup(m["text"], m.get("sender"))
                # Same exception as the live path: a crop that merely said less than
                # this read is not a duplicate, it is the rest of the sentence.
                if dup is not None and not self._read_more_than(dup, m["text"]):
                    log.info("skip re-crop of an already forwarded bubble: %s",
                             m["text"][:30])
                    continue
            self._fp_inflight[fp] = (time.time(), batch)
            self._fp_recent[fp] = time.time()
            self._mid_fp[k] = fp
            payload = {
                "t": "inbound", "kind": "group", "group": self.home,
                "sender": m.get("sender") or "群友", "text": m["text"],
                "at": self._is_at(m["text"]), "msg_id": k, "ts": int(time.time()),
            }
            # pictures the message refers to ("@我 这图里是什么"): the bridge hands
            # them to AstrBot as Image components, so the model can actually look
            imgs = m.get("images") or []
            if imgs:
                encoded: list[str] = []
                for idx, item in enumerate(imgs):
                    shot = None
                    # Only the first picture gets the full-screen treatment: that round
                    # trip leaves and re-enters the chat, so any older coordinates are
                    # stale for the next tap. Extra pictures keep the bubble crop.
                    if idx == 0 and self.cfg.get("image_open_view", True):
                        shot = self._open_image_sync(item["box"])
                    if shot:
                        encoded.append(shot)
                    else:
                        encoded.extend(self._encode_images([item["box"]], item["png"]))
                if encoded:
                    payload["images"] = encoded
                    log.info("  + %d picture(s) attached (%d KB)", len(encoded),
                             sum(len(s) for s in encoded) // 1024)
            cards = m.get("cards") or []
            if cards:
                merged: list[str] = []
                for card in cards[:2]:
                    # Off the event loop: this is a long chain of OCR screens and
                    # swipes, and blocking it for >20s makes the bridge's websocket
                    # keepalive time out just as the message is about to be sent
                    # (2026-12-18 20:03:29: sent, then immediately 1011/timeout).
                    text = await asyncio.to_thread(self._open_merged_sync, card)
                    if text:
                        merged.append(text)
                if merged:
                    # The merged transcript rides on the same message text so the
                    # plugin needs no protocol change; msg_key/msg_fp stay based on
                    # m["text"], and the mention line stays at the front for the
                    # quote-target lookup.
                    payload["text"] = (m["text"] + "\n\n" + "\n\n".join(merged)).strip()
                    log.info("  + %d merged chat history attached (%d chars)",
                             len(merged), sum(len(x) for x in merged))
            try:
                await self._ws.send(json.dumps(payload, ensure_ascii=False))
                forwarded = True
                self._recent_forwarded.append(
                    (time.time(), str(m.get("sender") or ""), self._norm_full(m["text"]),
                     self._lines_of(m["text"]), text_sketch(m["text"])))
                if len(self._recent_forwarded) > 300:
                    self._recent_forwarded = self._recent_forwarded[-200:]
                if payload["at"]:
                    self._quote_texts.append(m["text"])
                log.info("inbound -> bridge: [%s] %s (at=%s, images=%d)",
                         payload["sender"], m["text"][:50], payload["at"],
                         len(payload.get("images") or []))
            except Exception as e:
                self._fp_inflight.pop(fp, None)
                self._fp_recent.pop(fp, None)
                self._mid_fp.pop(k, None)
                log.warning("ws send failed: %s", e)
                break
            if n < len(hits) - 1:
                await asyncio.sleep(span)
        return forwarded

    # ---- loops --------------------------------------------------------------
    async def _startup_recovery(self) -> None:
        """One-time sweep after a state-restored start: queue @-mentions STRICTLY
        ABOVE the cursor that were forwarded but never answered (or missed).
        Anything at/below the cursor is the live path's job (fresh-after-cursor);
        queueing it here double-forwards within milliseconds (2026-11-03)."""
        try:
            pages = int(self.cfg.get("history_pages", 3))
            hist = await asyncio.to_thread(self._collect_upward_sync, pages)
            for m in hist:
                self._note_self_from_screen(m)
            recovered = 0
            now = time.time()
            idx = -1
            if self._cursor:
                for i in range(len(hist) - 1, -1, -1):
                    if norm_text(hist[i]["text"]) == self._cursor:
                        idx = i
                        break
            for j, m in enumerate(hist):
                if idx >= 0 and j > idx:
                    continue              # strictly after cursor: live path owns these
                if m["is_self"] or self._is_my_text(m["text"]):
                    continue
                if not self._is_at(m["text"]):
                    continue
                if not self._age_ok(m, float(self.cfg.get("live_max_age_s", 7200))):
                    continue      # hours old: rescue is for recently-missed, not backlog
                prev = hist[j - 1] if j else None
                k = msg_key(self.home, m, prev["text"] if prev else "")
                plain = msg_key(self.home, m)
                if k in self._history_answered or plain in self._history_answered:
                    continue
                pending = fp_mine = msg_fp(self.home, m) in set(self._mid_fp.values())
                if k in self._seen and k not in self._mid_fp and not fp_mine:
                    continue          # seen AND not a lost-reply pending item
                fp = msg_fp(self.home, m)
                if not pending:
                    if fp in self._fp_answered or now - self._fp_recent.get(fp, 0) < 900:
                        continue
                    p = self._fp_inflight.get(fp)
                    if p and now - p[0] < 120:
                        continue
                self._seen[k] = now
                self._backlog.append(m)
                recovered += 1
            if recovered:
                log.info("startup recovery: %d unanswered @-mention(s) queued", recovered)
            else:
                log.info("startup recovery: nothing missed")
        except Exception:
            log.exception("startup recovery")

    async def _periodic_sweep(self) -> None:
        """Runs every ~60s (hardcoded: sweep_beats = 60 / poll, see poll_loop) - scroll up
        and re-read history pages to
        catch @-mentions missed while the reply flow held the UI lock.
        Replying to already-answered messages is impossible here: a mention is
        skipped if its context key is in seen, or its stable fingerprint was
        answered or forwarded inside the dedup window."""
        try:
            hist = await asyncio.to_thread(self._collect_upward_sync,
                                           int(self.cfg.get("sweep_pages", 2)))
            if not hist:
                return
            now = time.time()
            for m in hist:
                self._note_self_from_screen(m)
            hits = []
            for j, m in enumerate(hist):
                if m["is_self"] or self._is_my_text(m["text"]):
                    continue
                if not self._is_real_at(m["text"]):
                    # rescue real @-mentions only. A quote-echo ("<me>: ...") counts
                    # as a reply on the live path, but here a history page can be
                    # cropped so only that echo line is visible - treating it as a
                    # fresh @ re-answered an already-answered message (2026-11-27).
                    continue
                if not self._age_ok(m, float(self.cfg.get("live_max_age_s", 7200))):
                    continue          # hours old: the sweep rescues recent misses only
                prev = hist[j - 1] if j else None
                k = msg_key(self.home, m, prev["text"] if prev else "")
                fp = msg_fp(self.home, m)
                if k in self._seen or k in self._history_answered:
                    continue
                plain = msg_key(self.home, m)
                if plain in self._history_answered or fp in self._fp_answered:
                    continue
                if now - self._fp_recent.get(fp, 0) < 900:
                    continue          # forwarded <15min ago: same real message re-read
                p = self._fp_inflight.get(fp)
                if p and now - p[0] < 120:
                    continue          # another path is sending it right now
                self._seen[k] = now
                hits.append((m, k, fp))
            if hits:
                log.info("periodic sweep: %d missed mention(s) rescued", len(hits))
                await self._forward_hits(hits)
                self._save_state()
        except Exception:
            log.exception("periodic sweep")

    async def poll_loop(self) -> None:
        self._w, self._h = await asyncio.to_thread(self.adb.screen_size)
        beat = 0
        sweep_beats = max(1, int(60.0 / max(self.poll, 0.5)))
        while True:
            try:
                await asyncio.sleep(self.poll)
                beat += 1
                if beat % 12 == 0:  # ~1/min heartbeat: alive vs stuck, at a glance
                    log.info("heartbeat: poll #%d, in-chat=%s", beat, self._started)
                if self.gate.paused():
                    continue
                focus = await asyncio.to_thread(self.adb.current_focus)
                if self._adb_down_since is not None:
                    log.info("adb is back after %ds (screen reads resumed)",
                             int(time.time() - self._adb_down_since))
                    self._adb_down_since = None
                    self._adb_last_nag = 0.0
                if "com.tencent.mm" not in focus:
                    await asyncio.to_thread(self.adb.wake)
                    await asyncio.to_thread(
                        self.adb.shell,
                        "monkey -p com.tencent.mm -c android.intent.category.LAUNCHER 1",
                    )
                    await asyncio.sleep(3)
                    continue
                async with self._ui_lock:
                    ok, lines = await asyncio.to_thread(self._in_home_sync)
                    if not ok:
                        ok = await asyncio.to_thread(self._goto_home_sync)
                        if not ok:
                            log.debug("not in home chat, retry next cycle")
                            continue
                        _, lines = await asyncio.to_thread(self._in_home_sync)
                    if self._started and not self._recovery_done:
                        # state was restored from a previous run: sweep history
                        # pages once for @-mentions that were never answered
                        self._recovery_done = True
                        await self._startup_recovery()
                    forwarded = await self._handle_screen(lines)
                    if self._started and not forwarded:
                        # idle: make sure the viewport is not parked ABOVE the
                        # newest messages before concluding 'nothing to do'
                        if not await asyncio.to_thread(self._ensure_bottom_sync):
                            ok2, lines2 = await asyncio.to_thread(self._in_home_sync)
                            if ok2:
                                forwarded = await self._handle_screen(lines2)
                    if (self._started and not forwarded
                            and beat % sweep_beats == 0):
                        # every ~60s of quiet: scroll up and rescue mentions that
                        # arrived while a reply flow held the lock
                        await self._periodic_sweep()
                if forwarded:
                    # wait (lock released) for reply_worker to type the answer
                    start = time.time()
                    while time.time() - start < 40 and self._reply_sent_ts < start:
                        await asyncio.sleep(1)
            except AdbError as e:
                now = time.time()
                if self._adb_down_since is None:
                    self._adb_down_since = now
                    self._adb_last_nag = now
                    log.error("ADB UNAVAILABLE - the phone is not reachable, no messages "
                              "are being read: %s", e)
                    log.error("retrying every 5s; check the cable and the phone's USB mode "
                              "(another USB mode may expose ADB where this one does not)")
                elif now - self._adb_last_nag >= 60:
                    self._adb_last_nag = now
                    log.error("ADB still unavailable for %ds: %s",
                              int(now - self._adb_down_since), e)
                await asyncio.sleep(5)
            except Exception:
                log.exception("poll loop")

    async def ws_loop(self) -> None:
        backoff = 1.0
        while True:
            try:
                async with websockets.connect(self.bridge_url, max_size=2_000_000) as ws:
                    self._ws = ws
                    backoff = 1.0
                    log.info("bridge ws connected")
                    await ws.send(json.dumps({"t": "hello", "role": "collector-adb-home"}))
                    async for raw in ws:
                        try:
                            f = json.loads(raw)
                        except Exception:
                            continue
                        if f.get("t") == "send":
                            await self._replies.put(f)
            except Exception as e:
                self._ws = None
                log.warning("bridge ws down: %s (retry %ss)", e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    async def reply_worker(self) -> None:
        while True:
            frame = await self._replies.get()
            try:
                target = frame.get("target") or {}
                name = norm_title(target.get("name") or "")
                text = flatten_reply((frame.get("text") or "").strip())
                if not text:
                    continue
                if name and name != self.home:
                    log.info("reply for %r ignored (home-only mode)", name)
                    continue
                sess = f"group:{self.home}"
                ok_wait = False
                for _ in range(60):
                    if self.gate.paused():
                        break
                    if self.gate.allow(sess):
                        ok_wait = True
                        break
                    await asyncio.sleep(2)
                if not ok_wait:
                    log.warning("reply throttled/dropped: %s", text[:40])
                    continue
                await asyncio.sleep(self.gate.think_delay())
                async with self._ui_lock:
                    ok = await asyncio.to_thread(self._deliver_in_home_sync,
                                                 text, frame.get("reply_to"))
                if ok:
                    self.gate.record_send(sess)
                    self._self_sent.add(norm_text(text))
                    self._note_self(text)
                    if len(self._self_sent) > 400:
                        self._self_sent = set(list(self._self_sent)[-200:])
                    src_mid = frame.get("src_mid")
                    if src_mid:
                        self._history_answered.add(src_mid)
                        fp = self._mid_fp.pop(src_mid, None)
                        if fp:
                            self._fp_answered.add(fp)
                    self._save_state()
                    self._reply_sent_ts = time.time()
                    log.info("replied: %s", text[:60])
                else:
                    log.warning("reply failed to deliver: %s", text[:40])
            except Exception:
                log.exception("reply worker")

    # ---- typing -------------------------------------------------------------
    @staticmethod
    def _quote_segments(tnorm: str) -> list[str]:
        segs = [tnorm[:8]]
        if len(tnorm) > 16:
            segs.append(tnorm[8:16])
        elif len(tnorm) > 8:
            segs.append(tnorm[-8:])
        return segs

    def _quote_rank(self, tnorm: str, segs: list[str], mn: str) -> int:
        """0 = exact, 1 = good enough, -1 = not this bubble.

        The "good enough" tier has to absorb OCR drift: the target text comes from the
        reading that was FORWARDED, which can differ from the reading on screen by a
        glyph or two (再 read as 冉, 衢 as 戳). Exact and segment matching then both
        fail and the answer goes out without a quote card - 3 of the last 4 quote
        attempts died that way.
        """
        if mn == tnorm:
            return 0
        if len(tnorm) >= 8 and any(s and s in mn for s in segs):
            return 1
        if len(tnorm) >= 10 and abs(len(mn) - len(tnorm)) <= 4:
            if self._char_edits(mn, tnorm) <= max(1, len(tnorm) // 10):
                return 1
        return -1

    def _locate_for_quote_sync(self, target_text: str):
        """Scroll up (max 3 pages) to find the message being answered.

        Returns (msgs_on_page, index, pages_up) or None (restored to bottom).
        """
        tnorm = norm_text(target_text)[:20]
        if not tnorm:
            return None
        # segmented matching: merged quote-lines make target longer than any
        # single OCR line; match on head segments instead of one long prefix
        segs = self._quote_segments(tnorm)

        def rank(mn: str) -> int:
            return self._quote_rank(tnorm, segs, mn)

        pages_up = 0
        for page in range(4):
            msgs = self._screen_msgs_sync()
            best = (-1, -1)  # (rank, index): prefer exact(first), then fuzzy(last)
            for i, m in enumerate(msgs):
                r = rank(norm_text(m["text"]))
                if r == 0:
                    best = (0, i)
                    break
                if r == 1 and best[0] != 0:
                    best = (1, i)
            if best[1] >= 0:
                return msgs, best[1], page
            if page < 3:
                self.adb.swipe(self._w // 2, int(self._h * 0.32),
                               self._w // 2, int(self._h * 0.72), 450)
                pages_up += 1
                time.sleep(0.6)
        for _ in range(pages_up):  # restore bottom
            self.adb.swipe(self._w // 2, int(self._h * 0.72),
                           self._w // 2, int(self._h * 0.32), 350)
            time.sleep(0.4)
        return None

    def _quote_at_sync(self, msg: dict) -> bool:
        """Long-press an ALREADY located bubble and pick 引用.

        Preferred over re-matching the text: the parser just saw this bubble, so its
        coordinates are known, and a fresh OCR pass cannot drift away from it while a
        busy group pushes new messages in (2026-12-03 09:07 lost the quote target that
        way between locating it and pressing it).
        """
        x = int((float(msg.get("left") or self._w * 0.25)
                 + float(msg.get("right") or self._w * 0.60)) / 2)
        y = int(float(msg.get("y") or 0))
        if y <= 0:
            return False
        self.adb.long_press(x, y, 900)
        time.sleep(1.2)
        if self._tap_quote_menu_sync():
            log.info("quoting target: %s", str(msg.get("text"))[:30])
            return True
        log.info("quote menu item not found, dismissing")
        self._dismiss_menu_sync()
        return False

    def _tap_quote_menu_sync(self) -> bool:
        """Tap 引用 in the long-press menu if it is on screen."""
        for item in oc.ocr_png(self.adb.screencap()):
            label = re.sub(r"\s+", "", item.text or "").lower()
            if label in ("引用", "quote", "回复", "reply"):
                self.adb.tap(int(item.cx), int(item.cy))
                time.sleep(0.9)
                return True
        return False

    def _dismiss_menu_sync(self) -> None:
        """Close a context menu WITHOUT leaving the chat.

        The old code sent BACK here. When the menu had not actually opened, BACK
        navigated out of the conversation to the chat list, so the retry then found
        nothing on screen and the reply lost its quote (2026-12-03 09:22).
        Tapping the title bar is a no-op inside a menu and harmless in a chat.
        """
        self.adb.tap(self._w // 2, int(self._h * 0.09))
        time.sleep(0.5)

    def _quote_bubble_sync(self, target_text: str) -> bool:
        """Long-press the visible bubble matching target_text, tap 引用.
        WeChat auto-jumps back to the bottom with the quote card in the input."""
        tnorm = norm_text(target_text)[:20]
        lines = oc.ocr_png(self.adb.screencap())
        segs = self._quote_segments(tnorm)

        def rank(mn: str) -> int:
            return self._quote_rank(tnorm, segs, mn)

        bubbles = [l for l in lines if l.cy < self._h * 0.85]
        exact = [l for l in bubbles if rank(norm_text(l.text)) == 0]
        fuzzy = [l for l in bubbles if rank(norm_text(l.text)) == 1]
        pool = exact or fuzzy
        if not pool:
            log.info("quote target %r not matchable on screen, plain reply", target_text[:20])
            return False
        l = pool[0] if exact else pool[-1]
        self.adb.long_press(int(l.cx), int(l.cy), 900)
        time.sleep(1.2)
        if self._tap_quote_menu_sync():
            log.info("quoting target: %s", target_text[:30])
            return True
        log.info("quote menu item not found, dismissing")
        self._dismiss_menu_sync()
        return False

    def _maybe_quote_sync(self, reply_to: str | None) -> bool:
        """Gap rule: the reply is a QUOTE as soon as the answered message is even ONE
        bubble behind (or needs scrolling up to find). Only a reply that lands directly
        under the newest message goes out plain - otherwise the group can't tell which
        question this answer belongs to.

        Returns True when a quote card is actually sitting in the input box: it makes
        the field grow upwards, which moves the tap target (see _focus_input_sync)."""
        if not reply_to:
            return False
        need = int(self.cfg.get("quote_gap", QUOTE_GAP_DEFAULT))
        loc = self._locate_for_quote_sync(reply_to)
        if loc is None:
            log.info("quote target scrolled away unrecoverably, plain reply")
            return False
        msgs, i, pages_up = loc
        gap = len(msgs) - 1 - i + pages_up * 6  # off-screen pages count as ~6 each
        if gap >= need:
            # press the bubble the parser just located; re-matching its text can
            # drift (a new OCR pass, or the group pushing the bubble off the page)
            if self._quote_at_sync(msgs[i]) or self._quote_bubble_sync(reply_to):
                return True
            log.info("quote action failed, falling back to plain reply")
        else:
            for _ in range(pages_up):  # close enough: go back to the bottom
                self.adb.swipe(self._w // 2, int(self._h * 0.72),
                               self._w // 2, int(self._h * 0.32), 350)
                time.sleep(0.6)
        return False

    def _focus_input_sync(self, quoted: bool = False) -> bool:
        """Put the caret in WeChat's text field, wherever this phone keeps it.

        The bar is bottom-anchored, but a quote card makes the field grow UPWARDS
        (HONOR 1200x2664: plain field ~0.97h, quoted field ~0.916h). The old single
        ``h - 80`` anchor therefore landed on the quote card and every ADBKeyboard
        broadcast after it went nowhere, so the send aborted with "draft not
        visible". Walk a few candidate rows and keep the first one that actually
        services an editable view instead of trusting a per-phone pixel constant.
        """
        px, _ = oc.chat_input_point(self._w, self._h)
        order = (0.90, 0.916, 0.93, 0.95, 0.97) if quoted else (0.95, 0.97, 0.93, 0.916, 0.90)
        for frac in order:
            try:
                self.adb.tap(px, int(self._h * frac))
            except AdbError:
                continue
            time.sleep(0.7)
            try:
                dump = self.adb.shell("dumpsys input_method")
            except AdbError:
                return True  # cannot verify; let the draft check decide
            if ("mInputShown=true" in dump
                    and "mServedView=com.tencent.mm.ui.widget.MMEditText" in dump):
                return True
        log.info("input box never took focus; sending broadcast anyway")
        return False

    def _quote_last_sync(self) -> bool:
        """Long-press the newest @-message and tap 引用 so the reply carries a quote card."""
        if not self._quote_texts:
            return False
        probe = self._quote_texts[-1][:10].replace(" ", "")
        lines = oc.ocr_png(self.adb.screencap())
        cand = [l for l in lines if probe in l.text.replace(" ", "") and l.cy < self._h * 0.85]
        if not cand:
            log.info("quote target not on screen, replying plain")
            return False
        l = cand[-1]
        # long-press the bubble (swipe with equal endpoints, 800ms)
        self.adb.swipe(int(l.cx), int(l.cy), int(l.cx), int(l.cy), 800)
        time.sleep(0.7)
        menu = oc.ocr_png(self.adb.screencap())
        for item in menu:
            if item.text.strip().lower() in ("引用", "quote", "回复", "reply"):
                self.adb.tap(int(item.cx), int(item.cy))
                time.sleep(0.6)
                log.info("quoting: %s", probe)
                return True
        log.info("quote menu item not found, dismissing")
        self.adb.keyevent(4)
        time.sleep(0.5)
        return False

    def _draft_ready(self) -> bool:
        """Ground truth that text is in the input box: ADBKeyboard shows its
        Send button only while a draft exists."""
        lines = oc.ocr_png(self.adb.screencap())
        return any(l.cy > self._h * 0.85 and l.text.strip().lower() in ("send", "发送")
                   for l in lines)

    def _ensure_text_mode_sync(self) -> None:
        """WeChat may sit in hold-to-talk mode; the leftmost icon toggles back.

        Two traps learned on a HONOR/MagicOS 1200x2664 phone (2026-11-25):

        * WeChat 8.0.80 also paints a "可按住转文字" hint inside the NORMAL text
          bar. Matching any line containing "按住" flipped the bar INTO voice
          mode before every send, so the draft never landed in the input box.
          Only a bare hold-to-talk button counts as voice mode.
        * The toggle must be hit at the button's OWN row. The old fixed
          ``h - 75`` anchor assumed the bar sits 75px above the screen bottom;
          on this phone the bar is ~100px higher, so the tap missed the toggle
          (and in text mode it hit nothing useful).
        """
        def voice_row() -> int | None:
            lines = oc.ocr_png(self.adb.screencap())
            hits = [l for l in lines
                    if l.cy > self._h * 0.90 and "转文字" not in l.text
                    and ("hold to talk" in l.text.lower() or l.text.startswith("按住"))]
            return int(hits[-1].cy) if hits else None

        y = voice_row()
        if y is None:
            return
        # first shot: the detected row; second: legacy anchor, in case the bar
        # shifted between the screenshot and the tap.
        for tap_y in (y, self._h - 75):
            self.adb.tap(int(self._w * 0.06), tap_y)
            time.sleep(0.8)
            if voice_row() is None:
                return

    def _input_focused(self) -> bool:
        """True when WeChat's edit field currently has the IME served."""
        try:
            dump = self.adb.shell("dumpsys input_method")
        except AdbError:
            return False
        return ("mInputShown=true" in dump
                and "mServedView=com.tencent.mm.ui.widget.MMEditText" in dump)

    def _clear_input_sync(self) -> bool:
        """Empty the input box before typing. Returns True when the box is clean.

        WeChat keeps whatever is in the input box and the next reply is APPENDED to
        it, so one undelivered answer went out glued onto the next one (two replies
        answering two different members arrived as a single bubble, 2026-11-25).

        How to clear was measured on this phone (HONOR MagicOS, WeChat 8.0.80):
          - ADBKeyboard's ADB_CLEAR_TEXT broadcast is accepted but IGNORED;
          - long-pressing the field shows no 全选 popup (it only moves the caret);
          - `input keycombination 113 29` (Ctrl+A) is not handled by the field;
          - one DEL removes exactly one character, and only while the field has
            focus (WeChat drops that focus on its own — deleting without re-checking
            it is what left a 5-char residue glued onto the next reply).

        So: delete in bounded rounds, re-asserting focus each round, and verify after
        each round. The caller MUST refuse to send when this returns False: a dropped
        reply is recoverable, a merged one is not.
        """
        try:
            if not self._draft_ready():
                return True
            for round_no in range(6):
                if not self._input_focused():
                    self._focus_input_sync()
                for _ in range(80):
                    self.adb.keyevent(67)   # also drains a leftover quote card
                    time.sleep(0.01)
                time.sleep(0.2)
                if not self._draft_ready():
                    log.info("cleared stale draft in %d round(s)", round_no + 1)
                    return True
            log.warning("stale draft survived the clear")
            return False
        except AdbError:
            return False

    def _wait_draft_complete(self, text: str, timeout_s: float = 10.0) -> bool:
        """Wait until the IME has finished committing the reply into the box.

        ADBKeyboard commits an ADB_INPUT_TEXT broadcast asynchronously (two chunks
        0.3-0.8s apart). Sending the moment the box is merely non-empty made a long
        reply go out cut mid-sentence while the tail kept arriving into the freshly
        emptied box, where it then merged into the NEXT reply (observed 2026-11-25).

        Two acceptance paths, one screenshot per poll:
          - the tail of the reply is visible (the box scrolls to the caret), or
          - the box content is IDENTICAL across two consecutive samples, i.e. the
            IME has gone quiet. This second path is what actually holds up: exact
            tail matching flapped on OCR jitter and caused a duplicate retry.
        """
        want = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", text)[-12:]
        prev: str | None = None
        start = time.time()
        while time.time() - start < timeout_s:
            lines = oc.ocr_png(self.adb.screencap())
            ready = any(l.cy > self._h * 0.85 and l.text.strip().lower() in ("send", "发送")
                        for l in lines)
            box = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "",
                         "".join(l.text for l in lines if l.cy > self._h * 0.78))
            if ready and want and want in box:
                return True
            if ready and prev is not None and box == prev:
                return True
            prev = box if ready else None
            time.sleep(0.6)
        return False

    def _deliver_in_home_sync(self, text: str, reply_to: str | None = None) -> bool:
        ok, _ = self._in_home_sync()
        if not ok:
            if not self._goto_home_sync():
                return False
        # an earlier aborted send can leave its text in the box: clear it BEFORE
        # quoting, and refuse to send at all if it cannot be cleared, so a stale
        # draft can never be glued onto this reply
        if not self._clear_input_sync():
            log.error("send aborted: input box still holds a stale draft")
            return False
        # gap rule: quote the answered message when it's far behind the newest
        quoted = self._maybe_quote_sync(reply_to)
        self._quote_texts.clear()
        method = self.cfg.get("input_method", "adbkeyboard")
        delivered = False
        for attempt in range(2):
            self._ensure_text_mode_sync()
            self._focus_input_sync(quoted=quoted)
            if attempt > 0:
                # a failed first attempt leaves its text in the box; appending the
                # same reply again would send it twice (observed 2026-11-25)
                if not self._clear_input_sync():
                    log.error("send aborted: could not clear the partial draft")
                    return False
            chunks = [text[i:i + 200] for i in range(0, len(text), 200)]
            for i, chunk in enumerate(chunks):
                self.adb.input_text(chunk, method=method)
                if i < len(chunks) - 1:
                    time.sleep(random.uniform(0.3, 0.8))
            time.sleep(0.7)
            # do NOT commit the moment the box is merely non-empty: the IME is still
            # streaming chunks in, and an early send truncates the message
            if self._wait_draft_complete(text):
                delivered = True
                break
            log.warning("draft incomplete after input (attempt %d)", attempt + 1)
        if not delivered:
            log.error("send aborted: text never reached the input box")
            return False
        time.sleep(min(self.gate.typing_delay(text), 3.0))
        sent = self._commit_send_sync(text)
        # close keyboard so the poll loop sees a clean chat screen
        try:
            self.adb.keyevent(4)
        except AdbError:
            pass
        time.sleep(0.5)
        return sent

    def _commit_send_sync(self, text: str) -> bool:
        """Send with ADBKeyboard: the floating Send button only exists while the
        input box has content, so its disappearance is the ground truth."""
        def send_visible() -> bool:
            lines = oc.ocr_png(self.adb.screencap())
            return any(l.cy > self._h * 0.85 and l.text.strip().lower() in ("send", "发送")
                       for l in lines)

        # ADBKeyboard's editor action is the cheapest send, but the action id
        # matters: 4 is IME_ACTION_SEND (3 is SEARCH, which WeChat ignores). Some
        # ROMs swallow even that, so fall back to Enter and then to the button.
        for action in (4, 3):
            try:
                self.adb.shell(f"am broadcast -a ADB_EDITOR_CODE --ei i {action}")
                time.sleep(0.8)
                if not send_visible():
                    return True
            except AdbError:
                pass
        self.adb.keyevent(66)
        time.sleep(0.8)
        if not send_visible():
            return True
        for attempt in range(3):  # OCR can catch the button mid-animation
            hit = next((l for l in oc.ocr_png(self.adb.screencap())
                        if l.cy > self._h * 0.85
                        and l.text.strip().lower() in ("send", "发送")), None)
            if hit is None:
                return True
            self.adb.tap(int(hit.cx) + attempt * int(self._w * 0.03), int(hit.cy))
            time.sleep(0.9)
            if not send_visible():
                return True
        log.warning("send NOT confirmed (Send button still up): %s", text[:40])
        return False

    async def backlog_worker(self) -> None:
        """Answer startup-history @-mentions one-by-one: send, await reply, next.
        Sending itself goes through _forward_hits, so the shared fp claim makes it
        impossible for the live path to ALSO forward the same message (and vice
        versa) — the 00:37 double inbound(history)/inbound race is closed here."""
        while True:
            await asyncio.sleep(1.5)
            if not self._backlog or self.gate.paused():
                continue
            m = self._backlog.pop(0)
            k = msg_key(self.home, m)
            fp = msg_fp(self.home, m)
            # fp covers the sender-name drift that msg_key cannot: OCR labelled the
            # same bubble with a generic name on one scan and the member's nickname
            # on the next, so a restart re-queued an @-mention that had already been
            # forwarded and the group got the same answer three times (2026-11-25).
            if k in self._history_answered or fp in self._fp_answered:
                continue
            if self._is_my_text(m["text"]):
                continue
            if self._ws is None:
                self._backlog.insert(0, m)
                continue
            if not await self._forward_hits([(m, k, fp)]):
                continue
            self._history_answered.add(k)
            # claim the fingerprint at FORWARD time, not only after delivery: a
            # failed send must not turn into duplicate forwards on the next restart
            self._fp_answered.add(fp)
            self._save_state()
            # wait for this answer to be typed before feeding the next
            start = time.time()
            while time.time() - start < 60 and self._reply_sent_ts < start:
                await asyncio.sleep(1)
            await asyncio.sleep(2)

    async def run(self) -> None:
        if self.cfg.get("input_method") == "adbkeyboard":
            try:
                if "com.android.adbkeyboard" in self.adb.ime_list():
                    self.adb.ime_set("com.android.adbkeyboard/.AdbIME")
                    log.info("IME switched to ADBKeyboard")
                else:
                    log.warning("ADBKeyboard not installed; unicode input will fail")
            except AdbError as e:
                log.warning("IME setup skipped: %s", e)
        await asyncio.gather(self.ws_loop(), self.poll_loop(), self.reply_worker(),
                             self.backlog_worker())


async def selftest(cfg: dict) -> None:
    tok = bridge_cfg.resolve_token(cfg)
    if not tok:
        raise SystemExit("selftest: no bridge token (bridge_token / bridge_token_file both empty)")
    async with websockets.connect(f"{cfg['bridge_ws']}?token={tok}", max_size=2_000_000) as ws:
        await ws.send(json.dumps({
            "t": "inbound", "kind": "group", "group": cfg.get("home_chat", "示例家庭群"),
            "sender": "主人", "text": "小鲸，链路自检", "at": True,
            "msg_id": f"selftest-{int(time.time())}", "ts": int(time.time()),
        }, ensure_ascii=False))
        print("selftest inbound sent, waiting reply 120s...")
        try:
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=120)
                f = json.loads(raw)
                if f.get("t") == "send":
                    print("REPLY OK:", f["text"][:120])
                    return
        except asyncio.TimeoutError:
            print("SELFTEST TIMEOUT")
            raise SystemExit(2)


_SINGLE_NAME = "Local\\AstrBotWxCollectorMain"


def acquire_singleton_lock():
    """Refuse a second collector on the same machine.

    Two collectors = two OCR loops fighting over one phone screen: duplicated
    replies, and a half-typed quote draft left in the WeChat input box if one of
    them gets killed mid-typing. The watchdog only guards itself; this guards the
    worker, so `python main.py` started by hand while the daemon is live bails out
    with instructions instead of corrupting the chat.
    """
    try:
        from ctypes import windll  # Windows only
    except ImportError:
        windll = None
    if windll is not None:
        handle = windll.kernel32.CreateMutexW(None, False, _SINGLE_NAME)
        if windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return None
        return ("win", handle)
    path = os.path.join(ROOT, "logs", "collector.lock")
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        pid = 0
        try:
            pid = int(open(path, encoding="ascii").read().strip() or 0)
            os.kill(pid, 0)
        except Exception:
            pid = 0  # stale lock from a dead process
        if pid:
            return None
        try:
            os.remove(path)
        except OSError:
            return None
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except OSError:
            return None
    os.write(fd, str(os.getpid()).encode("ascii"))
    os.close(fd)
    return ("file", path)


def release_singleton_lock(lock) -> None:
    if not lock:
        return
    kind, obj = lock
    if kind == "win":
        try:
            from ctypes import windll
            windll.kernel32.ReleaseMutex(obj)
            windll.kernel32.CloseHandle(obj)
        except Exception:
            pass
    else:
        try:
            os.remove(obj)
        except OSError:
            pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(os.path.join(ROOT, "logs", "collector.log"), encoding="utf-8"),
        ],
    )
    cfg = bridge_cfg.load_config()
    if args.selftest:
        asyncio.run(selftest(cfg))
        return
    lock = acquire_singleton_lock()
    if lock is None:
        raise SystemExit(
            "已有采集器在跑（多半是 collector-watchdog.ps1 拉起的）。要前台调试就先停守护："
            "watchdog -> cmd 包装 -> python，或直接看 logs\\collector.log")
    try:
        col = Collector(cfg)
        if not col.adb.devices():
            raise SystemExit("no adb device (check cable / USB debugging)")
        asyncio.run(col.run())
    finally:
        release_singleton_lock(lock)


if __name__ == "__main__":
    main()
