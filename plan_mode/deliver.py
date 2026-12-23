"""Send a submitted plan to the chat when the model's own copy never reached the user.

Newer Claude models return longer notes between tool calls as thinking summaries, so asking the model to show the plan
can fail every time. Hermes clamps a plugin message that is over the chat's limit and still reports success, so the plan
is split here into parts that fit every surface below.
"""

from __future__ import annotations

import contextvars
import logging
import re
import threading
from typing import Any, Callable

log = logging.getLogger(__name__)

# Chats where a plugin message arrives like any other, in the thread of the approval card, and whole up to PART_BYTES.
# Not here: local sessions (the text would be a notice), SMS (every part costs money), IRC (450 characters), Matrix (the
# admin can set a lower limit) and Google Chat (a send can replace the typing message of another thread).
SURFACES = frozenset({
    "telegram", "discord", "slack", "mattermost", "whatsapp", "whatsapp_cloud", "signal", "teams", "bluebubbles",
})
PART_BYTES = 1800  # UTF-8, never less than the UTF-16 units or characters chats count; the smallest limit above is 2000
MAX_PARTS = 12  # a longer plan is left to the model
SECONDS = 20.0  # enough for MAX_PARTS on Telegram; after 30 s Hermes stops a pre_tool_call hook and blocks every tool for a minute
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")


def _size(text: str) -> int:
    return len(text.encode("utf-8", "replace"))


def _pieces(line: str, limit: int) -> list[str]:
    """Split one overlong line, at a space where there is one. Joined, the pieces are the line again."""
    pieces = []
    while _size(line) > limit:
        head = line.encode("utf-8", "replace")[:limit].decode("utf-8", "ignore")
        space = head.rfind(" ")
        cut = space + 1 if space > len(head) // 2 else len(head)
        pieces.append(line[:cut])
        line = line[cut:]
    return pieces + [line]


def split_plan(text: str, limit: int = PART_BYTES) -> list[str]:
    """Split at line ends. A code block that spans two parts is closed in the first and reopened in the second.

    An overlong line of prose continues in the next message, so no line break is invented inside one. Returns [] when the
    text can't be split without changing what the user reads: an overlong line of code, for example a command.
    """
    parts: list[str] = []
    lines: list[str] = []
    reopened = 0  # 1 when the part starts with a repeated fence line
    fence = close = ""  # the opening line of the code block we are in, and what closes it

    def flush() -> None:
        nonlocal lines, reopened
        if len(lines) > reopened:
            parts.append("\n".join([*lines, close] if fence else lines))
        lines = [fence] if fence else []
        reopened = len(lines)

    for line in text.strip("\r\n").splitlines():
        match = _FENCE.match(line)
        # ```code``` in one line opens nothing
        opens = match[1] if match and not fence and not (match[1][0] == "`" and "`" in match[2]) else ""
        room = limit - (_size(close or opens) + 1 if fence or opens else 0)  # space for the closing line
        if lines and _size("\n".join([*lines, line])) > room:
            flush()
        if _size("\n".join([*lines, line])) > room:
            if fence or opens or line.expandtabs(4).startswith("    "):  # code
                return []
            *full, line = _pieces(line, limit)
            parts.extend(full)
        lines.append(line)
        if opens:
            fence, close = line, opens
        elif match and fence and match[1].startswith(close) and not match[2].strip():
            fence = close = ""
    if len(lines) > reopened:
        parts.append("\n".join(lines))
    parts = [part for part in parts if part.strip()]
    return parts if all(_size(part) <= limit for part in parts) else []


def send_plan(post: Callable[[str], Any], title: str, text: str, seconds: float = SECONDS) -> bool:
    """Post the whole plan in order. True only when the host confirmed every part within the time limit."""
    parts = split_plan(f"{title}\n\n{text}")
    if not parts or len(parts) > MAX_PARTS:
        return False
    confirmed = []
    stop = threading.Event()

    def send() -> None:
        for part in parts:
            if stop.is_set():
                return
            try:
                if not getattr(post(part), "ok", False):
                    return
            except Exception as exc:
                log.debug("Posting the plan failed (%s)", type(exc).__name__)
                return
            confirmed.append(part)

    # The host reads the chat from the caller's context, so the thread runs in a copy of it.
    worker = threading.Thread(target=contextvars.copy_context().run, args=(send,), name="plan-mode-send", daemon=True)
    worker.start()
    worker.join(seconds)
    stop.set()
    return not worker.is_alive() and len(confirmed) == len(parts)
