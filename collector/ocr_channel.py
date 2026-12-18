# -*- coding: utf-8 -*-
"""ocr_channel.py — screenshot + RapidOCR reading path.

WeChat 8.0.7x actively blanks the uiautomator accessibility tree, so the
primary structural channel is dead on WeChat windows. This module reads the
same information from pixels instead. Coordinates are screen pixels.
"""
from __future__ import annotations

import io
import re
import time
import difflib
from dataclasses import dataclass

import numpy as np
from PIL import Image

_ENGINE = None  # lazy singleton: RapidOCR init costs ~2s


@dataclass
class Line:
    cx: float
    cy: float
    text: str
    conf: float
    left: float = 0.0
    right: float = 0.0
    top: float = 0.0
    bottom: float = 0.0


def _engine():
    global _ENGINE
    if _ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR
        _ENGINE = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=2)
    return _ENGINE


def ocr_png(png_bytes: bytes) -> list[Line]:
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    arr = np.asarray(img)[:, :, ::-1].copy()
    res, _ = _engine()(arr)
    lines: list[Line] = []
    for box, text, conf in res or []:
        text = str(text).strip()
        if not text or float(conf) < 0.6:
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        lines.append(Line((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2, text, float(conf),
                          min(xs), max(xs), min(ys), max(ys)))
    lines.sort(key=lambda l: l.cy)
    return lines


# ---- structural guesses ---------------------------------------------------
_TIME_RE = re.compile(
    r"^(\d{1,2}:\d{2}|昨天\s*\d{1,2}:\d{2}|星期[一二三四五六日]\s*\d{1,2}:\d{2}"
    r"|\d{1,2}月\d{1,2}日.*|\d{4}年\d{1,2}月\d{1,2}日.*)$"
)
# "name: text" is how a quote card renders, but an ordinary wrapped line that
# happens to contain a colon looks identical: a sentence like "…结论：下周一"
# was parsed as a speaker named after its own first half, which split one bubble
# into a fake sender plus a bare tail (2026-12-14 duplicate).
# A nickname is short and has no sentence punctuation; keep the split to that.
_SENDER_PREFIX_RE = re.compile(r"^([^:：，。！？、；…~～]{1,12})[:：](.+)$")
# Input-bar chrome that OCR turns into a "message" (see the bottom-band filter).
_TOOLBAR_RE = re.compile(r"(录转写|录音转写|AI创作|A创作|语音输入)")

# WeChat paints a member's CURRENT STATUS next to their nickname in group bubbles
# (a small status pill after the nickname). OCR returns it either as a box on the
# same row ("<name>（" + status) or merged into the label ("<name><status>"), so
# a member's own messages were filed under a nickname suffixed with that status
# The bracket form is unambiguous; the merged form is matched against the common
# status words, and only when at least 2 characters of name remain.
_STATUS_WORDS = (
    "听歌", "听广播", "在忙", "忙", "睡觉中", "睡觉", "吃饭", "学习中", "学习",
    "游戏", "游戏中", "看剧", "追剧", "看电影", "发呆", "喝咖啡", "健身", "运动",
    "加班", "出差", "旅行", "阅读", "开车", "摸鱼", "休闲", "宅", "刷剧",
)


def clean_sender_name(name: str) -> str:
    """Strip a WeChat status pill off a name label: "<name>（<status>" / "<name><status>"."""
    s = (name or "").strip().strip("：:·.。 ")
    s = re.sub(r"[（(].*$", "", s).strip()
    for w in _STATUS_WORDS:
        if len(s) - len(w) >= 2 and s.endswith(w):
            return s[: -len(w)].strip()
    return s

# WeChat stamps a chat with relative day labels ("Tue 18:32", "Yesterday 23:51",
# "昨天 09:12", "11月3日"). They are the ONLY age signal the OCR channel has, and
# without them a window parked hours in the past looks exactly like a live one:
# 2026-11-05 an accidental scroll back to Tuesday made the collector answer
# six-hour-old messages as if they had just arrived. Parsing the stamps turns
# "is this fresh?" into a fact the live path can check.
_WEEK_EN = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_WEEK_CN = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
_TIME_LABEL_RES = (
    (re.compile(r"^(\d{4})年(\d{1,2})月(\d{1,2})日(?:.*?(\d{1,2}):(\d{2}))?$"), "ymd"),
    (re.compile(r"^(\d{1,2})月(\d{1,2})日(?:.*?(\d{1,2}):(\d{2}))?$"), "md"),
    (re.compile(r"^(?:昨天|yesterday)\s*(\d{1,2}):(\d{2})$", re.I), "yesterday"),
    (re.compile(r"^星期([一二三四五六日天])\s*(\d{1,2}):(\d{2})$"), "weekday"),
    (re.compile(r"^(mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?\s*(\d{1,2}):(\d{2})$", re.I),
     "weekday_en"),
    (re.compile(r"^(\d{1,2}):(\d{2})$"), "clock"),
)


def parse_time_label(text: str, now: float | None = None) -> float | None:
    """Approximate unix ts of a chat time separator, or None if it is not one.

    Deliberately forgiving: callers only ever ask "older than N hours?", so a
    wrong guess of +/-1 week on an odd OCR string is harmless, and a missed label
    just means 'age unknown' (the caller then treats the message as live).
    """
    t = (text or "").replace(" ", "").strip()
    if not t:
        return None
    now = time.time() if now is None else now
    base = time.localtime(now)
    midnight = now - (base.tm_hour * 3600 + base.tm_min * 60 + base.tm_sec)
    for rx, kind in _TIME_LABEL_RES:
        m = rx.match(t)
        if not m:
            continue
        g = m.groups()
        try:
            if kind == "ymd":
                return time.mktime((int(g[0]), int(g[1]), int(g[2]),
                                    int(g[3] or 0), int(g[4] or 0), 0, 0, 0, -1))
            if kind == "md":
                hh, mi = int(g[2] or 0), int(g[3] or 0)
                ts = time.mktime((base.tm_year, int(g[0]), int(g[1]), hh, mi, 0, 0, 0, -1))
                if ts > now + 86400:          # Jan 2 read on Dec 31: last year
                    ts = time.mktime((base.tm_year - 1, int(g[0]), int(g[1]),
                                      hh, mi, 0, 0, 0, -1))
                return ts
            if kind == "yesterday":
                return midnight - 86400 + int(g[0]) * 3600 + int(g[1]) * 60
            if kind in ("weekday", "weekday_en"):
                wd = _WEEK_CN.get(g[0], _WEEK_EN.get(g[0].lower()))
                if wd is None:
                    continue
                hh, mi = int(g[1]), int(g[2])
                return midnight - ((base.tm_wday - wd) % 7) * 86400 + hh * 3600 + mi * 60
            if kind == "clock":
                hh, mi = int(g[0]), int(g[1])
                ts = midnight + hh * 3600 + mi * 60
                if ts > now + 1800:            # a future clock time = yesterday's
                    ts -= 86400
                return ts
        except (ValueError, OverflowError):
            continue
    return None


def is_home(lines: list[Line], w: int, h: int) -> bool:
    labels = {l.text for l in lines if l.cy > h * 0.93}
    return ("微信" in labels or "通讯录" in labels)


def find_conversation_row(lines: list[Line], title: str, w: int) -> Line | None:
    """A list row whose name line equals/starts with title (left side, below top bar)."""
    best: Line | None = None
    for l in lines:
        if l.cy > 150 and l.cx < w * 0.62:
            t = l.text.replace(" ", "")
            if t == title or (t.startswith(title) and len(t) <= len(title) + 10):
                best = l
                break
    return best


def extract_chat_messages(lines: list[Line], w: int, h: int,
                          bot_names: list[str] | None = None,
                          last_sender: str | None = None,
                          is_mine=None) -> list[dict]:
    """Chat-window bubbles oldest-first, label-tracking state machine.

    Geometry alone cannot separate long left bubbles from short right ones
    (both can end at ~0.81w). Reliable signals instead:
      - group senders get a small-font name label above their FIRST bubble
      - left bubbles always START near the bubble's left padding (~0.19w)
      - own bubbles are right-aligned: text left edge pushed right (>0.24w)
      - continuation lines of a multi-line bubble sit <80px below the previous

    `last_sender` seeds the sticky name (see below) so a bubble whose label was
    scrolled off the top of this screen still gets its real sender instead of the
    generic "群友" fallback.
    """
    # Bottom limit: WeChat pins the newest bubble just above the input bar, so a flat
    # 0.86h cut silently drops the one message that matters most (measured on a 1080x2412
    # phone: newest bubble at 0.90h, its sender label at 0.87h - both outside the window,
    # so the last message in a quiet group was never read at all). Take the deeper of
    # 0.86h and (h - 190): tall screens gain coverage, short ones keep the old behaviour,
    # and the 190px guard band keeps the input bar / an unsent draft out of the reading zone.
    body_bottom = max(h * 0.86, h - 190)
    body = sorted((l for l in lines if 200 < l.cy < body_bottom), key=lambda l: l.cy)
    raw: list[dict] = []
    pending_sender: str | None = None
    last_label_y: float | None = None   # row of the previous name label (status pill)
    # Sticky member name. WeChat paints a name label only above the FIRST bubble of a
    # consecutive run, and that label can also be scrolled off or dropped by OCR. Such
    # bubbles used to fall through to the generic "群友" fallback, which made AstrBot
    # record real members (and the persona's "father") as an anonymous group member.
    # Remember the last member name actually read instead.
    sticky: str | None = (last_sender
                          if last_sender and last_sender not in (bot_names or []) else None)
    last_ts: float | None = None      # time separator directly above the next bubble
    now_ts = time.time()

    def age_of() -> float | None:
        """Seconds from this bubble's stamp to now; None when no stamp was seen."""
        return None if last_ts is None else max(0.0, now_ts - last_ts)

    i, n = 0, len(body)
    while i < n:
        l = body[i]
        s = l.text.strip()
        i += 1
        stamp = parse_time_label(s, now_ts)
        if stamp is not None:
            last_ts = stamp
            continue
        if (abs(l.cx / w - 0.5) < 0.10 and l.left > w * 0.30
                and l.right < w * 0.72 and len(s) <= 30):
            continue  # centered system note ("xx joined" etc.)
        # Inline segments: WeChat renders an @mention as its own OCR box which can sit
        # on the SAME visual row as the rest of the line ("@nick" + "text"). Without
        # this the bubble split into two messages and the bare "@nick" line even
        # looked like a name label (2026-11-28: the cursor anchored on such fragment).
        if (raw and abs(l.cy - raw[-1]["y"]) < 15
                and (abs(l.left - raw[-1].get("left", l.left)) < w * 0.10
                     # inline continuation starts AT/after where the previous
                     # segment ended: the @mention box can begin far right of the
                     # bubble padding ("@nick" at 0.19w, text at 0.33w), so a
                     # left-edge comparison alone split the bubble - and the tail
                     # then looked like a fresh right-side bubble and was filed as
                     # our own message (2026-11-28).
                     or l.left >= raw[-1].get("right", 0) - w * 0.02)):
            raw[-1]["text"] += " " + s
            raw[-1]["right"] = max(raw[-1].get("right", l.right), l.right)
            continue
        nxt = next((x for x in body[i:] if 0 < x.cy - l.cy < 130), None)
        # Name labels are a smaller font than message text: 44-47px tall on a
        # 1200x2664 MagicOS phone where message lines are 48-64px. The old <46 cut
        # dropped 46px labels (two/three-character nicknames) and the old 95px gap
        # dropped a label 96px above its bubble, both of which silently demoted the
        # speaker to "群友".
        # Name-label boxes are 42-52 px tall on this phone (the same nickname is
        # measured 46 one read and 50 the next), while message lines are 48-64.
        # 47 dropped the 50 px labels: an @-mention was filed under the card
        # footer "聊天记录" instead of the real member (2026-12-18). 52 covers the measured
        # labels; the short-tail guard above still keeps wrapped text lines out.
        is_label = ((l.bottom - l.top) <= 52 and l.cx < w * 0.30 and len(s) <= 20
                    and not s.startswith(("@", "＠")))
        if is_label:
            # A SHORT LAST LINE of a wrapped bubble is geometrically identical to a
            # name label: three chars, ~44px tall, left of 0.30w. Dropping it
            # truncated a real message to its first line, so the model answered a
            # half sentence ("话说一半又停住", 2026-12-13). A real label
            # always has its bubble below it; a wrapped tail has nothing below, sits
            # right under the previous text line and shares its left edge. Keep the
            # test conservative - a mis-filed label would glue a nickname onto the
            # previous message.
            if (nxt is None and raw
                    and 0 < l.cy - raw[-1]["y"] < 80
                    and abs(l.left - float(raw[-1].get("left") or 0)) < 24):
                raw[-1]["text"] += s
                raw[-1]["y"] = l.cy
                continue
            label = clean_sender_name(s)
            if (pending_sender is not None and last_label_y is not None
                    and abs(l.cy - last_label_y) < 15):
                # Second box of the SAME name row: WeChat renders the member's
                # status pill next to the nickname, so OCR yields "<name>（" plus
                # the status word. Overwriting instead of joining turned that
                # member's messages into a member named after the status word,
                # so the real speaker was lost (2026-11-28).
                pending_sender = clean_sender_name(pending_sender + label) or None
            else:
                pending_sender = label if nxt is not None else None
            last_label_y = l.cy
            if pending_sender is not None:
                sticky = pending_sender
            continue
        # quote line inside a bubble ("name: quoted text", small font, indented,
        # sits right below the member's own text) -> append to that message
        mm = _SENDER_PREFIX_RE.match(s)
        if (raw and mm and (l.bottom - l.top) < 52 and l.left > w * 0.18
                and 0 < l.cy - raw[-1]["y"] < 120):
            raw[-1]["text"] += " " + s
            raw[-1]["y"] = l.cy
            continue
        m = _SENDER_PREFIX_RE.match(s)
        if m and l.left < w * 0.30 and len(m.group(1)) <= 24:
            sender = m.group(1).strip()
            raw.append({"text": m.group(2).strip(), "sender": sender,
                        "is_self": False, "y": l.cy, "left": l.left, "right": l.right, "age_s": age_of()})
            if sender not in (bot_names or []):
                sticky = sender
            pending_sender = None
            continue
        mine = bool(is_mine and is_mine(s))
        if mine:
            # Geometry cannot separate long OWN bubbles from member bubbles on this
            # phone (both L~0.186w R~0.812w, measured 2026-11-28), so the old
            # left-margin rule filed bot replies as member messages. Consecutive
            # same-side + sticky-sender merging then glued a bot reply INTO the
            # member message above it. Own text is known, so use it instead.
            is_self = True
            sender = ""
        elif pending_sender is not None:
            is_self = False                      # bubble directly under a name label
            sender = pending_sender
        elif raw and 0 < l.cy - raw[-1]["y"] < 80:
            is_self = raw[-1]["is_self"]         # continuation line of same bubble
            sender = raw[-1]["sender"] or (sticky or "")   # inherit side AND sender
        else:
            is_self = l.left > w * 0.24          # fresh bubble: left-margin decides side
            sender = "" if is_self else (sticky or "")
        raw.append({"text": s, "sender": None if is_self else sender,
                    "is_self": is_self, "y": l.cy, "left": l.left, "right": l.right, "age_s": age_of()})
        pending_sender = None
    # merge multi-line bubbles into single messages
    merged: list[dict] = []
    for m in raw:
        prev = merged[-1] if merged else None
        same_side = prev is not None and m["is_self"] == prev["is_self"]
        same_sender = prev is not None and (m["sender"] or "") == (prev["sender"] or "")
        close = prev is not None and 0 < m["y"] - prev["y"] < 80
        if prev is not None and same_side and same_sender and close:
            prev["text"] += m["text"]
            prev["y"] = m["y"]  # advance so a 3rd+ continuation line still chains
        else:
            merged.append(dict(m))
    # quote-artifact pass: a message "sent by" one of OUR nicknames that isn't
    # self is really a member quoting us (merge failed upstream). Merge into the
    # previous member bubble, or keep as an explicit quote-reply.
    if bot_names:
        fixed: list[dict] = []
        for m in merged:
            if not m["is_self"] and (m["sender"] or "") in bot_names:
                prev = fixed[-1] if fixed else None
                if prev is not None and not prev["is_self"] and 0 < m["y"] - prev["y"] < 150:
                    prev["text"] += f" {m['sender']}: {m['text']}"
                    prev["y"] = m["y"]
                else:
                    m = dict(m)
                    m["text"] = f"{m['sender']}: {m['text']}"
                    m["sender"] = "群友(引用我)"
                continue
            fixed.append(m)
        merged = fixed
    # Input-bar quote card: WeChat renders the quoted original ABOVE the text field,
    # which on this phone reaches into the read window (measured y~2357 while
    # body_bottom was 2474). OCR then sees it as "<member>: <text>" and, because the
    # same text is already on screen, the window held the message TWICE - and a
    # re-forwarded duplicate re-answers an answered message. Drop a bottom-band entry
    # whose text (minus the "name:" prefix) is already present earlier on the screen.
    kept: list[dict] = []
    seen_texts: set[str] = set()
    for m in merged:
        body = re.sub(r"^[^:：]{1,24}[:：]\s*", "", m["text"] or "")
        key = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", body)[:40]
        # WeChat's input toolbar ("录转写 A创作") sits inside the read window on this
        # phone (y~2391 vs body_bottom 2474). It parses as a member message with a
        # garbage speaker, then becomes the cursor - an anchor that never matches a
        # real bubble, so the collector settled and rescanned every cycle
        # (2026-12-14). It is chrome, never a message: drop it in the bottom band.
        if m["y"] > h * 0.85 and _TOOLBAR_RE.search(body or ""):
            continue
        if m["y"] > h * 0.80 and key and key in seen_texts:
            continue
        if key:
            seen_texts.add(key)
        kept.append(m)
    return kept


def find_image_blocks(png_bytes: bytes, w: int, h: int,
                      lines: list["Line"] | None = None,
                      top_frac: float = 0.075, bottom_frac: float = 0.90,
                      min_h: int = 150, min_w: int = 200) -> list[dict]:
    """Picture / sticker bubbles as {top,bottom,left,right} boxes (screen pixels).

    Pure OCR sees nothing inside a photo, so an image message used to be invisible;
    worse, a sticker with baked-in text ("已老实") was read as a text message from
    whoever spoke last. Rows are classified by COLOUR, not by edge energy: WeChat
    draws text bubbles as white-on-grey (saturation 0), pictures are colourful, and
    unlike a variance test that survives a long bubble full of glyphs
    (measured 2026-11-30: a text row scored photo_frac 0.30, an image row 0.45).

    Only the chat body is scanned: the avatar column (<13.5% width) is a photo too,
    and the top bar / input bar are excluded by the y window.
    """
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    arr = np.asarray(img).astype(np.int16)
    bg = np.median(arr[:, int(w * 0.93):int(w * 0.99)].reshape(-1, 3), axis=0)
    lum = arr.mean(axis=2)
    sat = arr.max(axis=2) - arr.min(axis=2)
    x0, x1 = int(w * 0.135), int(w * 0.865)
    near_bg = (np.abs(arr - bg).max(axis=2) <= 6)
    near_white = (lum >= 250) & (sat <= 4)
    photo = (~near_bg) & (~near_white)
    color = sat > 10

    photo_frac = photo[:, x0:x1].mean(axis=1)
    color_frac = color[:, x0:x1].mean(axis=1)
    row_img = (color_frac > 0.06) | (photo_frac > 0.60)
    row_img[:int(h * top_frac)] = False
    row_img[int(h * bottom_frac):] = False

    runs: list[list[int]] = []
    for y in np.where(row_img)[0]:
        if runs and int(y) - runs[-1][1] <= 50:
            runs[-1][1] = int(y)
        else:
            runs.append([int(y), int(y)])

    def extent(a: int, b: int) -> tuple[int, int]:
        seg = photo[a:b + 1, x0:x1]
        cols = np.where(seg.mean(axis=0) > 0.20)[0]
        if len(cols) == 0:
            return (x0, x1 - 1)
        return (x0 + int(cols[0]), x0 + int(cols[-1]))

    boxes = [{"top": a, "bottom": b, "left": extent(a, b)[0], "right": extent(a, b)[1]}
             for a, b in runs]

    # A pale band inside one picture splits the run. Join neighbours only when the
    # gap is small, the left edges line up, and no OCR text sits between them - a
    # name label or a text bubble always breaks the merge (measured: two pictures
    # separated by the "年轻的老石头" label 86px apart must stay separate).
    if lines:
        merged: list[dict] = []
        for b in boxes:
            prev = merged[-1] if merged else None
            joinable = (
                prev is not None
                and b["top"] - prev["bottom"] <= 140
                and abs(b["left"] - prev["left"]) <= 24
                and not any(prev["bottom"] - 6 <= l.cy <= b["top"] + 6 for l in lines)
            )
            if joinable:
                prev["bottom"] = b["bottom"]
                prev["left"] = min(prev["left"], b["left"])
                prev["right"] = max(prev["right"], b["right"])
            else:
                merged.append(dict(b))
        boxes = merged

    return [b for b in boxes
            if b["bottom"] - b["top"] >= min_h and b["right"] - b["left"] >= min_w]


def viewer_photo_crop(png_bytes: bytes) -> bytes | None:
    """Crop the picture out of WeChat's full-screen image viewer, or None.

    Tapping a photo bubble opens the viewer: a black canvas with the picture centred,
    which is a completely different frame from the chat (light background, bubbles).
    A sticker does not open anything at all, so this single test separates the two
    kinds of "image" the group posts - no shape guessing needed.

    Returns PNG bytes of the picture area when the frame really is the viewer.
    """
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    arr = np.asarray(img).astype(np.int16)
    lum = arr.mean(axis=2)
    if float((lum < 18).mean()) < 0.25:
        return None                       # not a viewer frame: light background
    bright = lum > 14
    rows = np.where(bright.mean(axis=1) > 0.30)[0]
    cols = np.where(bright.mean(axis=0) > 0.30)[0]
    if len(rows) < 2 or len(cols) < 2:
        return None
    top, bottom = int(rows[0]), int(rows[-1])
    left, right = int(cols[0]), int(cols[-1])
    if bottom - top < 200 or right - left < 200:
        return None                       # too small for a photo: leave it to the bubble crop
    buf = io.BytesIO()
    img.crop((left, top, right, bottom)).save(buf, format="PNG")
    return buf.getvalue()


def chat_input_point(w: int, h: int) -> tuple[int, int]:
    """Center of the WeChat input bar. NEVER the far-left column (voice/keyboard
    toggle icon lives there; tapping it switches WeChat into hold-to-talk mode)."""
    return int(w * 0.40), h - 80


_TITLE_NORM_RE = re.compile(r"[（(]\s*\d+\s*[)）]\s*$")
LIST_HEADER_TEXTS = {"微信", "weixin", "wechat", "chats", "消息"}
NON_CHAT_HEADERS = {"通讯录", "联系人", "我", "discover", "发现", "设置", "settings",
                    "公众号", "服务", "widgets", "me"}


def top_title(lines: list[Line], w: int) -> str:
    """The centered title in the top bar (chat name / '微信' / section name).

    Status-bar glyphs live at the same height as the title and some of them OCR as a
    single letter ("i" from a notification badge), which used to win because the first
    matching line was returned. Prefer the longest text in the title band, and only
    fall back to the wider band when that finds nothing.
    """
    for lo, hi in ((95, 215), (0, 215)):
        best = ""
        for l in lines:
            if lo < l.cy < hi and 0.25 * w < l.cx < 0.75 * w and len(l.text) <= 30:
                if len(l.text.strip()) > len(best.strip()):
                    best = l.text
        if best.strip():
            return best.replace(" ", "")
    return ""


def is_list_header(title: str) -> bool:
    return _TITLE_NORM_RE.sub("", title.lower()).strip() in LIST_HEADER_TEXTS


def is_non_chat_page(title: str) -> bool:
    return title.lower() in NON_CHAT_HEADERS


def list_rows(lines: list[Line], w: int, h: int) -> list[dict]:
    """Group conversation-list OCR lines into rows: {title, preview, time, y}.

    Layout per row: name line (left), time (right, same y), preview (below name).
    Unread badges are pure-digit short lines at the far left -> never a title.
    """
    cand = [l for l in lines if 230 < l.cy < h * 0.90]
    rows: list[dict] = []
    used: set[int] = set()
    for i, l in enumerate(cand):
        if i in used or l.cx > w * 0.62 or len(l.text) > 32:
            continue
        if _TIME_RE.match(l.text.strip()) or re.fullmatch(r"\d{1,4}", l.text):
            continue  # time separator or unread badge
        if l.cx < w * 0.20:
            continue  # badge zone on the left edge
        preview = ""
        when = ""
        j = i + 1
        while j < len(cand) and cand[j].cy - l.cy < 100:
            nx = cand[j]
            if nx.cx > w * 0.75 and abs(nx.cy - l.cy) < 45 and not preview:
                when = nx.text
                used.add(j)
            elif 20 < nx.cy - l.cy < 90 and nx.cx < w * 0.72 and not preview:
                preview = nx.text
                used.add(j)
            j += 1
        if preview:
            title = _TITLE_NORM_RE.sub("", l.text.replace(" ", ""))
            # unread red badge: a pure-digit line at the far left of this row
            badge = 0
            for b in cand:
                if (b is not l and re.fullmatch(r"\d{1,3}", b.text) and b.cx < w * 0.20
                        and abs(b.cy - l.cy) < 45):
                    try:
                        badge = int(b.text)
                    except ValueError:
                        pass
                    break
            rows.append({"title": title, "preview": preview, "time": when, "y": l.cy, "badge": badge})
    return rows


# ---- merged / forwarded chat-history cards ---------------------------------
# A merged card in the chat is only a preview: title + a couple of preview lines
# + footer "聊天记录". The full record lives in a separate page (WeChat's
# RecordDetailUI) that opens when the card is tapped. The helpers below turn
# OCR lines into (a) the card's bounding box on the chat screen and (b) the
# messages on its detail page.
_MERGED_TITLE_RE = re.compile(r"^(?:chat\s*history.*|.+的聊天记录|合并转发的聊天记录)$", re.I)
_MERGED_FOOTER_NORMS = {"聊天记录", "chathistory"}
_DETAIL_TIME_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")
_DETAIL_DATE_RE = re.compile(r"^\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日$")


def _squash_text(s: str) -> str:
    return re.sub(r"\s+", "", (s or "")).lower()


def find_merged_cards(lines: list[Line], w: int, h: int) -> list[dict]:
    """Chat-history cards visible in the conversation (chat screen only).

    Returns blocks {title, top, bottom, left, right, y}. `y` is the middle of the
    title..footer span - a point inside the card, used for tapping it open.
    `top/bottom` cover every OCR line of the card so the caller can keep its
    preview lines out of the normal message parser.
    """
    body = [l for l in lines if l.cy > 200]
    out: list[dict] = []
    for i, l in enumerate(body):
        if not _MERGED_TITLE_RE.match(_squash_text(l.text)):
            continue
        footer = None
        for m in body[i + 1:]:
            if m.cy - l.cy > 700:
                break
            if _squash_text(m.text) in _MERGED_FOOTER_NORMS and m.cy - l.cy > 60:
                footer = m
                break
        if footer is None:
            continue
        block_lines = [x for x in body if l.top - 8 <= x.cy <= footer.bottom + 8]
        if len(block_lines) < 2:
            continue
        out.append({
            "title": l.text.strip(),
            # What the card previews - used to recognise the same card again after
            # the view has scrolled (the block's screen coordinates go stale).
            "preview": " ".join(x.text.strip() for x in block_lines
                                if x is not l and x is not footer),
            "top": min(x.top for x in block_lines) - 4,
            "bottom": max(x.bottom for x in block_lines) + 4,
            "left": min(x.left for x in block_lines),
            "right": max(x.right for x in block_lines),
            "y": int((l.cy + footer.cy) / 2),
        })
    # Drop blocks nested inside another (e.g. a preview line that itself reads
    # like a title): the outer card is the one to tap.
    out.sort(key=lambda b: b["top"])
    kept: list[dict] = []
    for b in out:
        if kept and b["top"] < kept[-1]["bottom"]:
            continue
        kept.append(b)
    return kept


def same_merged_card(a: dict, b: dict) -> bool:
    """True when two find_merged_cards() blocks describe the same card.

    OCR is never byte-stable, so compare the visible preview text rather than
    the bounding box (which changes with scroll)."""
    pa, pb = _squash_text(a.get("preview") or ""), _squash_text(b.get("preview") or "")
    if not pa or not pb:
        return False
    if pa == pb or pa in pb or pb in pa:
        return True
    sm = difflib.SequenceMatcher(None, pa, pb, autojunk=False)
    return sm.find_longest_match(0, len(pa), 0, len(pb)).size >= 8


def parse_merged_history(lines: list[Line], w: int, h: int) -> list[dict]:
    """Messages on a merged-history detail page: [{name, time, date, text}].

    Layout (MagicOS 1200x2664, WeChat 8.0.81): a centered header title, an
    optional date separator, then for each message a right-aligned time on the
    same row as the sender name on the left, followed by the message text lines.
    """
    header = None
    for l in lines:
        if 120 < l.cy < 320 and _MERGED_TITLE_RE.match(_squash_text(l.text)):
            header = l
            break
    start = (header.bottom + 4) if header is not None else h * 0.085
    body = sorted((l for l in lines if start < l.cy < h - 20), key=lambda l: l.cy)
    msgs: list[dict] = []
    cur = None
    date = ""
    skip: set[int] = set()
    for i, l in enumerate(body):
        if i in skip:
            continue
        s = l.text.strip()
        if not s:
            continue
        if _DETAIL_DATE_RE.match(s):
            date = s.replace(" ", "")
            cur = None
            continue
        if l.cx > w * 0.72 and _DETAIL_TIME_RE.match(s):
            name = ""
            for j, m in enumerate(body):
                if j != i and abs(m.cy - l.cy) <= 32 and m.cx < w * 0.55:
                    name = m.text.strip()
                    skip.add(j)
                    break
            cur = {"name": name, "time": s, "date": date, "text": ""}
            msgs.append(cur)
            continue
        if cur is None:
            continue
        cur["text"] += s
    return msgs


def merge_merged_pages(acc: list[dict], page: list[dict]) -> None:
    """Append a page's parsed messages; same (time,name) across pages = one
    message seen twice while scrolling (keep the longer, more complete read)."""
    for pm in page:
        if not pm.get("text") and not pm.get("name"):
            continue
        found = next((am for am in acc
                      if am.get("time") == pm.get("time") and am.get("name") == pm.get("name")), None)
        if found is None:
            acc.append(dict(pm))
        elif len(pm.get("text", "")) > len(found.get("text", "")):
            found.update(pm)


def format_merged_history(msgs: list[dict]) -> str:
    """Plain-text transcript attached to the triggering message."""
    out = [f"[合并转发的聊天记录，共 {len(msgs)} 条]"]
    for m in msgs:
        when = ((m.get("date") or "") + " " + (m.get("time") or "")).strip()
        out.append(f"{m.get('name') or '?'} {when}：{m.get('text', '')}")
    return "\n".join(out)
