"""Plain-text formatting for the owner's phone: fixed-width tables, hard size caps, local times.

Messages are plain text. A table sits between two lines that hold only a fence (three backticks);
the Telegram sender turns that block into a ``<pre>`` element so the columns line up on a phone,
and the console shows the text as is. Every message is capped at :data:`MAX_LINES` lines and
:data:`MAX_CHARS` characters (Telegram's own limit, counted in UTF-16 code units as Telegram does)
and ends with a ``...`` line when it was cut.
"""

from __future__ import annotations

import html
import math
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

MAX_LINES = 40
"""Hard cap on lines per message (spec section 14), the final ``...`` line included."""

MAX_CHARS = 4096
"""Telegram's limit for one message (``telegram.constants.MessageLimit.MAX_TEXT_LENGTH``)."""

MAX_CAPTION = 1024
"""Telegram's limit for a document caption (``telegram.constants.MessageLimit.CAPTION_LENGTH``)."""

MAX_DOCUMENT_BYTES = 50_000_000
"""Telegram's bot upload limit (``telegram.constants.FileSizeLimit.FILESIZE_UPLOAD``)."""

FENCE = "```"
"""A line holding only this opens or closes a fixed-width block."""

ELLIPSIS = "..."
"""The final line of a message that was cut."""

# No word boundary before the digits: in a Bot API URL the token follows "bot" directly
# (https://api.telegram.org/bot<token>/...). The greedy tail takes every token character.
_TOKEN_RE = re.compile(r"(?<!\d)\d{5,}:[A-Za-z0-9_-]{20,}")


def tg_len(text: str) -> int:
    """Length as Telegram counts it: UTF-16 code units.

    Args:
        text: Any text.

    Returns:
        The number of UTF-16 code units, which is at least the number of code points.
    """
    return len(text.encode("utf-16-le")) // 2


def _cut(text: str, budget: int) -> str:
    """Longest prefix of ``text`` whose :func:`tg_len` is at most ``budget``."""
    if budget <= 0:
        return ""
    raw = text.encode("utf-16-le")[: budget * 2]
    return raw.decode("utf-16-le", errors="ignore")


def _is_fence(line: str) -> bool:
    return line.strip() == FENCE


def fit_message(text: str, *, max_lines: int = MAX_LINES, max_chars: int = MAX_CHARS) -> str:
    """Cap ``text`` at ``max_lines`` lines and ``max_chars`` characters.

    A message that fits is returned unchanged (line endings normalised). One that does
    not is cut at a line boundary and ends with a ``...`` line; a fixed-width block left open by
    the cut is closed first, so the fences stay balanced. A single line longer than the whole
    budget is cut inside the line.

    Args:
        text: The message.
        max_lines: Line cap, the final ``...`` line included.
        max_chars: Character cap in UTF-16 code units.

    Returns:
        A message within both caps.
    """
    lines = text.splitlines()
    joined = "\n".join(lines)
    if len(lines) <= max_lines and tg_len(joined) <= max_chars:
        return joined
    kept: list[str] = []
    used = 0  # tg_len("\n".join(kept))
    in_block = False
    for line in lines:
        next_in_block = (not in_block) if _is_fence(line) else in_block
        tail = [FENCE, ELLIPSIS] if next_in_block else [ELLIPSIS]
        tail_chars = sum(1 + tg_len(t) for t in tail)
        sep = 1 if kept else 0
        if len(kept) + 1 + len(tail) > max_lines:
            break
        if used + sep + tg_len(line) + tail_chars > max_chars:
            room = max_chars - used - sep - tail_chars
            if room > 0 and not _is_fence(line):
                kept.append(_cut(line, room))
            break
        kept.append(line)
        used += sep + tg_len(line)
        in_block = next_in_block
    if in_block:
        kept.append(FENCE)
    kept.append(ELLIPSIS)
    return "\n".join(kept)


def table(
    header: Sequence[str] | None, rows: Sequence[Sequence[str]], *, align: str | None = None
) -> list[str]:
    """Lay rows out as a fixed-width block, fences included.

    Args:
        header: Column titles, or ``None`` for a block without a header row.
        rows: Cells, already formatted as text.
        align: One character per column, ``<`` (left) or ``>`` (right). The default puts the
            first column on the left and the rest on the right.

    Returns:
        The lines of the block, starting and ending with a fence line.
    """
    all_rows = [list(header)] if header is not None else []
    all_rows.extend(list(r) for r in rows)
    if not all_rows:
        return [FENCE, FENCE]
    n_cols = max(len(r) for r in all_rows)
    for r in all_rows:
        r.extend([""] * (n_cols - len(r)))
    spec = align or ("<" + ">" * (n_cols - 1))
    widths = [max(len(r[i]) for r in all_rows) for i in range(n_cols)]
    out = [FENCE]
    for r in all_rows:
        cells = [
            f"{cell:{spec[i] if i < len(spec) else '>'}{widths[i]}}" for i, cell in enumerate(r)
        ]
        out.append("  ".join(cells).rstrip())
    out.append(FENCE)
    return out


def to_telegram_html(text: str) -> str:
    """Convert a plain-text message to Telegram HTML.

    Everything is escaped; each fenced block becomes one ``<pre>`` element. The visible text is
    never longer than the plain text, so a message within :data:`MAX_CHARS` stays within it.

    Args:
        text: A message as built by this module.

    Returns:
        Text for ``parse_mode="HTML"``.
    """
    out: list[str] = []
    block: list[str] | None = None
    for line in text.split("\n"):
        if _is_fence(line):
            if block is None:
                block = []
            else:
                out.append("<pre>" + "\n".join(block) + "</pre>")
                block = None
            continue
        escaped = html.escape(line, quote=False)
        if block is None:
            out.append(escaped)
        else:
            block.append(escaped)
    if block is not None:
        out.append("<pre>" + "\n".join(block) + "</pre>")
    return "\n".join(out)


def scrub(text: str, *secrets: str) -> str:
    """Remove anything that looks like a Telegram bot token, and the given secrets, from text.

    Used on every error string this package logs: PTB and httpx error messages can carry the
    request URL, which holds the token.

    Args:
        text: Text to clean.
        *secrets: Exact values to remove as well.

    Returns:
        The text with tokens replaced by ``<redacted>``.
    """
    for s in secrets:
        if s:
            text = text.replace(s, "<redacted>")
    return _TOKEN_RE.sub("<redacted>", text)


# ----------------------------------------------------------------------------- numbers and times


def as_float(value: object) -> float | None:
    """Return ``value`` as a finite float, or ``None`` when it is missing or not a number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _trim(s: str) -> str:
    return s.rstrip("0").rstrip(".") if "." in s else s


def fmt_money(value: object, *, signed: bool = False) -> str:
    """Two decimals with thousands separators: ``12,345.67`` (``+1,234.50`` when signed)."""
    v = as_float(value)
    if v is None:
        return "-"
    return f"{v:+,.2f}" if signed else f"{v:,.2f}"


def fmt_qty(value: object) -> str:
    """A quantity with thousands separators and no trailing zeros: ``1,234.5``, ``0.00012``."""
    v = as_float(value)
    if v is None:
        return "-"
    if v == 0:
        return "0"
    if abs(v) >= 1:
        return _trim(f"{v:,.4f}")
    return _trim(f"{v:.8f}")


def fmt_price(value: object) -> str:
    """A price: two decimals from 1 up, more below so small prices keep four significant digits."""
    v = as_float(value)
    if v is None:
        return "-"
    if v == 0 or abs(v) >= 1:
        return f"{v:,.2f}"
    decimals = min(10, max(2, 3 - math.floor(math.log10(abs(v)))))
    return f"{v:,.{decimals}f}"


def fmt_pct(value: object, *, digits: int = 2, signed: bool = False) -> str:
    """A fraction as a percentage: ``0.0123`` -> ``1.23%``."""
    v = as_float(value)
    if v is None:
        return "-"
    return f"{v:+.{digits}%}" if signed else f"{v:.{digits}%}"


def parse_ts(value: object) -> datetime | None:
    """Read an ISO 8601 string or a datetime; a naive value is taken as UTC (how kestrel stores)."""
    if isinstance(value, datetime):
        ts = value
    elif isinstance(value, str) and value.strip():
        try:
            ts = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts


def fmt_ts(value: object, tz: ZoneInfo, *, short: bool = False) -> str:
    """A timestamp in the display time zone: ``2026-12-10 08:00 +07`` (``12-10 08:00`` if short).

    Args:
        value: ISO 8601 text or a datetime; naive values are UTC.
        tz: The display time zone.
        short: Drop the year and the zone, for table cells.

    Returns:
        The formatted time, the original text if it does not parse, or ``-`` when empty.
    """
    ts = parse_ts(value)
    if ts is None:
        return str(value) if isinstance(value, str) and value.strip() else "-"
    local = ts.astimezone(tz)
    return local.strftime("%m-%d %H:%M") if short else local.strftime("%Y-%m-%d %H:%M %Z")
