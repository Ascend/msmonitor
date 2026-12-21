# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Terminal rendering: the msmonitor large LOGO, command result tables and live log lines.

After each command, output is a LOGO plus a field table: two aligned columns, with long values
wrapped by display width and never truncated. When the terminal does not support UTF-8, fall
back to ASCII borders; non-interactive output (pipes, files) has no color.
"""

from __future__ import annotations

import os
import shutil
import sys
import unicodedata
from typing import Dict, List, Optional, Sequence, TextIO, Tuple

# MSMONITOR in the figlet "big" font, 66 columns per line
LOGO_LINES = (
    r"  __  __   ____    __  __   ___   _   _  ___  _____   ___   ____  ",
    r" |  \/  | / ___|  |  \/  | / _ \ | \ | ||_ _||_   _| / _ \ |  _ \ ",
    r" | |\/| | \___ \  | |\/| || | | ||  \| | | |   | |  | | | || |_) |",
    r" | |  | |  ___) | | |  | || |_| || |\  | | |   | |  | |_| ||  _ < ",
    " |_|  |_| |____/  |_|  |_| \\___/ |_| \\_||___|  |_|   \\___/ |_| \\_\\",
)

_RESET = "\033[0m"
_BOLD = "\033[1m"
_DIM = "\033[2m"
_CYAN = "\033[36m"
_GREEN = "\033[32m"
_YELLOW = "\033[33m"
_RED = "\033[31m"
_MAGENTA = "\033[35m"

# Mapping from result level to status field color
LEVEL_COLORS = {"ok": _GREEN, "warn": _YELLOW, "error": _RED}
# Fixed prefix colors for each live log source
SOURCE_COLORS = {"collector": _CYAN, "processor": _MAGENTA}

# Maximum table width; do not stretch even on wider terminals, to avoid fields being too far apart
MAX_TABLE_WIDTH = 120
MIN_VALUE_WIDTH = 24
# Prefer breaking after these characters (whitespace, path separators, list separators)
_BREAK_AFTER = " /,;"
# Fall back when none of the above exist, to avoid splitting a long file name in the middle
_BREAK_SOFT = ".-_"

Row = Tuple[str, str]


def supports_color(stream: TextIO) -> bool:
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def supports_unicode(stream: TextIO) -> bool:
    try:
        "┌─│".encode(getattr(stream, "encoding", None) or "")
    except (LookupError, UnicodeEncodeError, TypeError):
        return False
    return True


def _paint(text: str, color: str, enabled: bool) -> str:
    return "{}{}{}".format(color, text, _RESET) if enabled and color else text


def display_width(text: str) -> int:
    """Terminal display width: full-width characters take 2 columns, combining characters take 0."""
    width = 0
    for char in text:
        if unicodedata.combining(char):
            continue
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def _char_width(char: str) -> int:
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _fit_index(text: str, width: int) -> int:
    """Return the largest character index whose display width does not exceed ``width``."""
    used = 0
    for index, char in enumerate(text):
        if used + _char_width(char) > width:
            return index
        used += _char_width(char)
    return len(text)


def _break_index(text: str, fit: int) -> int:
    """Take the last optional break before ``fit``: whitespace and separators first,
    then punctuation, then hard break.
    """
    for chars, floor in ((_BREAK_AFTER, fit // 4), (_BREAK_SOFT, fit // 2)):
        for index in range(fit, floor, -1):
            if text[index - 1] in chars:
                return index
    return fit


def _wrap_line(text: str, width: int) -> List[str]:
    if display_width(text) <= width:
        return [text]
    lines: List[str] = []
    rest = text
    while display_width(rest) > width:
        # Advance at least one character so any width converges
        fit = max(1, _fit_index(rest, width))
        cut = _break_index(rest, fit)
        lines.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip(" ")
    if rest:
        lines.append(rest)
    return lines


def wrap_value(text: str, width: int) -> List[str]:
    """Wrap by display width, preserving original newlines; no content is ever truncated."""
    lines: List[str] = []
    for paragraph in str(text).split("\n"):
        lines.extend(_wrap_line(paragraph, width))
    return lines or [""]


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def _terminal_width() -> int:
    return shutil.get_terminal_size((100, 24)).columns


def format_table(
    rows: Sequence[Row],
    *,
    highlight: Optional[Dict[str, str]] = None,
    color: bool = False,
    unicode: bool = True,
    total_width: Optional[int] = None,
) -> str:
    """Render a two-column table: field names on the left, values on the right; no header row.

    ``highlight`` maps field names to ANSI colors, used only to color values; widths are
    computed from plain text.
    """
    highlight = highlight or {}
    label_width = max(display_width(row[0]) for row in rows)
    natural = max(display_width(row[1]) for row in rows)
    limit = min(total_width if total_width is not None else _terminal_width(), MAX_TABLE_WIDTH)
    value_width = min(natural, max(MIN_VALUE_WIDTH, limit - label_width - 7))

    if unicode:
        top, bottom = "┌", "└"
        horizontal, vertical = "─", "│"
        joint, bottom_joint = "┬", "┴"
        top_right, bottom_right = "┐", "┘"
    else:
        top = bottom = joint = bottom_joint = top_right = bottom_right = "+"
        horizontal, vertical = "-", "|"

    def border(left: str, middle: str, right: str) -> str:
        return left + horizontal * (label_width + 2) + middle + horizontal * (value_width + 2) + right

    def line(label: str, value: str, value_color: str = "") -> str:
        painted_label = _paint(_pad(label, label_width), _BOLD, color)
        painted_value = _paint(_pad(value, value_width), value_color, color)
        return "{side} {label} {side} {value} {side}".format(side=vertical, label=painted_label, value=painted_value)

    out = [border(top, joint, top_right)]
    for label, value in rows:
        wrapped = wrap_value(value, value_width)
        out.append(line(label, wrapped[0], highlight.get(label, "")))
        out.extend(line("", extra, highlight.get(label, "")) for extra in wrapped[1:])
    out.append(border(bottom, bottom_joint, bottom_right))
    return "\n".join(out) + "\n"


def build_banner(color: bool = False) -> str:
    """Large LOGO; version and build info are shown only by ``msmonitor -V``."""
    lines = [_paint(line, _CYAN, color) for line in LOGO_LINES]
    lines.append("")
    return "\n".join(lines) + "\n"


def harden_output(*streams: TextIO) -> None:
    """Make output streams escape instead of raising when the encoding cannot hold non-ASCII characters.

    When the terminal, pipe or log file encoding is not UTF-8 (for example an explicit latin-1
    locale or PYTHONIOENCODING=ascii), Chinese in paths, job names or logs would trigger
    UnicodeEncodeError and the process would exit mid-way with a traceback. The CLI and both
    child processes must call this.
    """
    for stream in streams:
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="backslashreplace")
        except (OSError, TypeError, ValueError):
            pass


def print_result(
    rows: Sequence[Row],
    *,
    level: str = "ok",
    stream: Optional[TextIO] = None,
) -> None:
    """Output the LOGO and result table; on failure, the caller passes ``level="error"`` and writes to stderr."""
    stream = stream if stream is not None else sys.stdout
    color = supports_color(stream)
    highlight = {"Error": LEVEL_COLORS["error"]} if level == "error" else {}
    table = format_table(
        rows,
        highlight=highlight,
        color=color,
        unicode=supports_unicode(stream),
    )
    stream.write(build_banner(color))
    stream.write(table)
    stream.flush()


def follow_header(color: bool = False, unicode: bool = True) -> str:
    """Separator hint before the live log area."""
    rule = ("─" if unicode else "-") * 3
    text = "{rule} live logs | Ctrl+C stops msmonitor, 'msmonitor stop' in another terminal also stops {rule}".format(
        rule=rule
    )
    return _paint(text, _DIM, color) + "\n"


def format_log_line(source: str, line: str, color: bool = False) -> str:
    """Add a source prefix to child process log lines; empty lines keep only the prefix to avoid trailing whitespace."""
    prefix = _paint("[{}]".format(source), SOURCE_COLORS.get(source, ""), color)
    return "{} {}\n".format(prefix, line) if line else prefix + "\n"
