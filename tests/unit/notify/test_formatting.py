"""Messages for a phone (spec section 14): plain text, fixed-width tables, under 40 lines.

Telegram also caps one message at 4 096 characters, counted in UTF-16 code units. Times are shown
in the display zone; tokens never reach a log line.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from kestrel.notify.formatting import (
    ELLIPSIS,
    FENCE,
    MAX_CHARS,
    MAX_LINES,
    as_float,
    fit_message,
    fmt_money,
    fmt_pct,
    fmt_price,
    fmt_qty,
    fmt_ts,
    parse_ts,
    scrub,
    table,
    tg_len,
    to_telegram_html,
)
from tests.unit.notify._doubles import fake_token

BANGKOK = ZoneInfo("Asia/Bangkok")


def _balanced(text: str) -> bool:
    return sum(1 for line in text.split("\n") if line.strip() == FENCE) % 2 == 0


# --------------------------------------------------------------------------- caps


def test_the_caps_are_the_spec_and_telegram_limits() -> None:
    assert MAX_LINES == 40 and MAX_CHARS == 4096


def test_a_message_that_fits_is_unchanged_apart_from_line_endings() -> None:
    assert fit_message("a\r\nb\nc") == "a\nb\nc"
    text = "\n".join(f"line {i}" for i in range(40))
    assert fit_message(text) == text


def test_more_than_forty_lines_are_cut_with_an_ellipsis() -> None:
    out = fit_message("\n".join(f"line {i}" for i in range(100)))
    lines = out.split("\n")
    assert len(lines) == MAX_LINES
    assert lines[-1] == ELLIPSIS and lines[-2] == "line 38"


def test_a_cut_inside_a_table_closes_the_block() -> None:
    text = "\n".join(["positions", *table(["symbol"], [[f"S{i}"] for i in range(80)])])
    out = fit_message(text)
    lines = out.split("\n")
    assert len(lines) <= MAX_LINES
    assert lines[-2:] == [FENCE, ELLIPSIS]
    assert _balanced(out)


def test_the_character_cap_counts_utf16_units() -> None:
    emoji = "\U0001f985"  # an eagle: two UTF-16 units
    assert tg_len(emoji) == 2 and tg_len("abc") == 3
    out = fit_message("\n".join([emoji * 1000] * 3))
    assert tg_len(out) <= MAX_CHARS
    assert out.endswith(ELLIPSIS)
    assert "�" not in out  # never half a surrogate pair


def test_one_line_longer_than_the_budget_is_cut_inside_the_line() -> None:
    out = fit_message("x" * 10_000)
    assert tg_len(out) <= MAX_CHARS
    assert out.split("\n")[0] == "x" * (MAX_CHARS - 4)
    assert out.split("\n")[-1] == ELLIPSIS


def test_custom_caps() -> None:
    assert fit_message("a\nb\nc\nd", max_lines=3) == "a\nb\n..."
    assert fit_message("abcdef", max_chars=5) == "a\n..."


def test_a_long_table_line_inside_a_block_keeps_the_fences_balanced() -> None:
    text = "\n".join(["head", FENCE, "y" * 5000, FENCE])
    out = fit_message(text)
    assert tg_len(out) <= MAX_CHARS and _balanced(out)


# --------------------------------------------------------------------------- tables and HTML


def test_table_aligns_columns_inside_fences() -> None:
    lines = table(["symbol", "qty"], [["BTC/USDT", "1.5"], ["ETH/USDT", "12.25"]])
    assert lines == [
        FENCE,
        "symbol      qty",
        "BTC/USDT    1.5",
        "ETH/USDT  12.25",
        FENCE,
    ]


def test_table_alignment_padding_and_empty() -> None:
    assert table(None, [["a", "b"], ["ccc"]], align="<<") == [FENCE, "a    b", "ccc", FENCE]
    assert table(None, [["a", "b", "c"]], align="<") == [FENCE, "a  b  c", FENCE]
    assert table(None, []) == [FENCE, FENCE]


def test_telegram_html_escapes_text_and_turns_blocks_into_pre() -> None:
    text = "\n".join(["<b>1 & 2</b>", FENCE, "a < b", FENCE, "after"])
    assert to_telegram_html(text) == "&lt;b&gt;1 &amp; 2&lt;/b&gt;\n<pre>a &lt; b</pre>\nafter"


def test_telegram_html_closes_an_unclosed_block() -> None:
    assert to_telegram_html(f"x\n{FENCE}\ny") == "x\n<pre>y</pre>"


def test_telegram_html_is_never_longer_in_visible_text() -> None:
    text = "\n".join(["status", *table(["k", "v"], [["a", "1"]])])
    html = to_telegram_html(text)
    visible = html.replace("<pre>", "").replace("</pre>", "")
    assert len(visible) <= len(text)


# --------------------------------------------------------------------------- scrubbing


def test_scrub_removes_a_token_inside_a_telegram_url() -> None:
    """PTB and httpx errors carry the request URL ``https://api.telegram.org/bot<token>/...``."""
    token = fake_token()
    for text in (
        f"https://api.telegram.org/bot{token}/sendMessage failed",
        f"https://api.telegram.org/file/bot{token}/doc.html",
        f"token {token}.",
        f"{token}",
    ):
        cleaned = scrub(text)
        assert token not in cleaned and token.split(":")[1] not in cleaned, cleaned
        assert "<redacted>" in cleaned


def test_scrub_keeps_ordinary_text_and_removes_named_secrets() -> None:
    assert scrub("chat 424242 said hi at 2026-12-10T01:00:00") == (
        "chat 424242 said hi at 2026-12-10T01:00:00"
    )
    assert scrub("key s3cr3t-value here", "s3cr3t-value") == "key <redacted> here"
    assert scrub("nothing", "") == "nothing"


# --------------------------------------------------------------------------- numbers and times


@pytest.mark.parametrize(
    ("value", "want"),
    [
        (1, 1.0),
        ("2.5", 2.5),
        (None, None),
        (True, None),
        ("abc", None),
        (float("inf"), None),
        (float("nan"), None),
        ([1], None),
    ],
)
def test_as_float(value: object, want: float | None) -> None:
    assert as_float(value) == want


def test_money_quantity_price_and_percent_formats() -> None:
    assert fmt_money(1234567.891) == "1,234,567.89"
    assert fmt_money(-1234.5, signed=True) == "-1,234.50"
    assert fmt_money(5678.25, signed=True) == "+5,678.25"
    assert fmt_money(None) == "-"
    assert fmt_qty(1234.5) == "1,234.5"
    assert fmt_qty(0.00012) == "0.00012"
    assert fmt_qty(2.0) == "2"
    assert fmt_qty(0) == "0" and fmt_qty("x") == "-"
    assert fmt_price(60000) == "60,000.00"
    assert fmt_price(0.00001234) == "0.00001234"
    assert fmt_price(0.5) == "0.5000"  # four significant digits below 1
    assert fmt_price(0) == "0.00" and fmt_price(None) == "-"
    assert fmt_pct(0.0123) == "1.23%"
    assert fmt_pct(-0.0345, digits=1) == "-3.5%"
    assert fmt_pct(0.05, signed=True) == "+5.00%"
    assert fmt_pct(None) == "-"


def test_parse_ts_reads_naive_values_as_utc() -> None:
    assert parse_ts("2026-12-10T01:00:00") == datetime(2026, 12, 10, 1, tzinfo=UTC)
    aware = datetime(2026, 12, 10, 8, tzinfo=timezone(timedelta(hours=7)))
    assert parse_ts(aware) is aware
    assert parse_ts(datetime(2026, 12, 10, 1)) == datetime(2026, 12, 10, 1, tzinfo=UTC)
    assert parse_ts("yesterday") is None and parse_ts("") is None and parse_ts(3) is None


def test_times_are_shown_in_the_display_zone() -> None:
    assert fmt_ts("2026-12-10T01:00:00+00:00", BANGKOK) == "2026-12-10 08:00 +07"
    assert fmt_ts("2026-12-10T01:00:00", BANGKOK, short=True) == "12-10 08:00"
    assert fmt_ts("2026-06-10T13:30:00Z", ZoneInfo("America/New_York")) == "2026-06-10 09:30 EDT"
    assert fmt_ts("not a time", BANGKOK) == "not a time"
    assert fmt_ts(None, BANGKOK) == "-" and fmt_ts("  ", BANGKOK) == "-"
