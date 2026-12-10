# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""终端渲染：msmonitor 大 LOGO、命令结果表格与实时日志行。

每条命令执行后统一输出「LOGO + 字段表格」：字段两列对齐，长值按显示宽度折行且
不截断。终端不支持 UTF-8 时退回 ASCII 边框；非交互输出（管道、文件）不加颜色。
"""

from __future__ import annotations

import os
import shutil
import sys
import unicodedata
from typing import Dict, List, Optional, Sequence, TextIO, Tuple

# figlet "big" 字体的 MSMONITOR，每行 66 列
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

# 结果等级到状态字段颜色的映射
LEVEL_COLORS = {"ok": _GREEN, "warn": _YELLOW, "error": _RED}
# 实时日志各来源的固定前缀颜色
SOURCE_COLORS = {"collector": _CYAN, "processor": _MAGENTA}

# 表格总宽上限；终端更宽时也不拉满，避免字段被隔得太远
MAX_TABLE_WIDTH = 120
MIN_VALUE_WIDTH = 24
# 折行优先在这些字符之后断开（空白、路径分隔符、列表分隔符）
_BREAK_AFTER = " /,;"
# 没有上述断点时退而求其次，避免把一个长文件名从中间劈开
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
    """终端显示宽度：全角字符占 2 列，组合字符不占列。"""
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
    """返回显示宽度不超过 ``width`` 的最大字符下标。"""
    used = 0
    for index, char in enumerate(text):
        if used + _char_width(char) > width:
            return index
        used += _char_width(char)
    return len(text)


def _break_index(text: str, fit: int) -> int:
    """在 ``fit`` 之前的可选断点里取最后一个：先空白与分隔符，再标点，最后才硬折。"""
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
        # 至少前进一个字符，保证任何宽度下都能收敛
        fit = max(1, _fit_index(rest, width))
        cut = _break_index(rest, fit)
        lines.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip(" ")
    if rest:
        lines.append(rest)
    return lines


def wrap_value(text: str, width: int) -> List[str]:
    """按显示宽度折行，保留原始换行；任何内容都不会被截断。"""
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
    """渲染两列表格：左列为字段名，右列为取值；没有表头行。

    ``highlight`` 给出字段名到 ANSI 颜色的映射，仅用于给取值上色；宽度按纯文本计算。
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
    """大 LOGO；版本与构建信息只在 ``msmonitor -V`` 里给出。"""
    lines = [_paint(line, _CYAN, color) for line in LOGO_LINES]
    lines.append("")
    return "\n".join(lines) + "\n"


def harden_output(*streams: TextIO) -> None:
    """让输出流在编码装不下非 ASCII 字符时用转义代替抛异常。

    终端、管道或日志文件的编码不是 UTF-8 时（例如显式的 latin-1 locale、
    PYTHONIOENCODING=ascii），路径、作业名或日志里的中文会触发 UnicodeEncodeError，
    进程会带着 traceback 中途退出。CLI 与两个子进程都要调用。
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
    """输出 LOGO 与结果表格；失败时由调用方传 ``level="error"`` 并写到 stderr。"""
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
    """实时日志区之前的分隔提示。"""
    rule = ("─" if unicode else "-") * 3
    text = "{rule} live logs | Ctrl+C stops msmonitor, 'msmonitor stop' in another terminal also stops {rule}".format(
        rule=rule
    )
    return _paint(text, _DIM, color) + "\n"


def format_log_line(source: str, line: str, color: bool = False) -> str:
    """给子进程日志行加来源前缀；空行只保留前缀，避免行尾空白。"""
    prefix = _paint("[{}]".format(source), SOURCE_COLORS.get(source, ""), color)
    return "{} {}\n".format(prefix, line) if line else prefix + "\n"
