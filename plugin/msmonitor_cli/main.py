# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Entry point for the ``msmonitor`` command.

``--help`` follows the MindStudio unified CLI layout: Description, Usage,
Required arguments, Optional arguments and Examples, with 3-column aligned
argument rows and ``[default: xxx]`` annotations.
"""

from __future__ import annotations

import argparse
import sys
import textwrap
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from . import render
from .commands import (
    COLLECT_STOP_TIMEOUT_S,
    EXIT_CONFIG,
    EXIT_ERROR,
    cmd_collect_start,
    cmd_collect_stop,
    cmd_start,
    cmd_stop,
)
from .config import (
    JSONL_EXPORTABLE_KINDS,
    JSONL_ROTATE_LOG_FILES_DEFAULT,
    JSONL_ROTATE_LOG_LINES_DEFAULT,
    ROTATE_FILES_MIN,
    ROTATE_LINES_MAX,
    ROTATE_LINES_MIN,
    STRING_MAX_LEN,
    ConfigError,
    MonitorConfig,
    _readable_file_problem,
    normalize_monitor_target,
    split_csv,
)
from .version import print_version

# Wrap width for help text: example commands stay on one line; only descriptions wrap at this width
_HELP_WIDTH = 100
# Defaults come only from MonitorConfig, so help text and implementation do not duplicate them
_DEFAULTS = MonitorConfig()


def _int32(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected an integer: {!r}".format(value))
    if not -0x80000000 <= number <= 0x7FFFFFFF:
        raise argparse.ArgumentTypeError("must be within [-2147483648, 2147483647] (int32)")
    return number


def _non_negative_int32(value: str) -> int:
    number = _int32(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return number


def _positive_int32(value: str) -> int:
    number = _int32(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def _rotate_lines(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected an integer: {!r}".format(value))
    if not ROTATE_LINES_MIN <= number <= ROTATE_LINES_MAX:
        raise argparse.ArgumentTypeError("must be within [{}, {}]".format(ROTATE_LINES_MIN, ROTATE_LINES_MAX))
    return number


def _rotate_files(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected an integer: {!r}".format(value))
    if number != -1 and number < ROTATE_FILES_MIN:
        raise argparse.ArgumentTypeError("must be -1 (no cleanup) or at least {}".format(ROTATE_FILES_MIN))
    return number


def _bounded_text(value: str) -> str:
    if len(value) > STRING_MAX_LEN:
        raise argparse.ArgumentTypeError("must not exceed {} characters".format(STRING_MAX_LEN))
    return value


def _job_id(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("job ID must not be empty")
    return _bounded_text(value)


def _check_directory_path(value: str) -> None:
    try:
        path = Path(value).expanduser()
    except (OSError, RuntimeError):
        raise argparse.ArgumentTypeError("expected a directory, got an invalid path: {}".format(value))
    if path.is_symlink():
        raise argparse.ArgumentTypeError("expected a directory, got a symlink: {}".format(value))
    if path.exists() and not path.is_dir():
        raise argparse.ArgumentTypeError("expected a directory, got a file: {}".format(value))


def _export_dir(value: str) -> str:
    if not value.strip() or "\n" in value or "\r" in value:
        raise argparse.ArgumentTypeError("expected a non-empty directory without line breaks")
    _check_directory_path(value)
    return _bounded_text(value)


def _output_dir(value: str) -> str:
    if not value.strip() or any(ch in value for ch in "=\n\r"):
        raise argparse.ArgumentTypeError("expected a non-empty directory without '=' or line breaks")
    _check_directory_path(value)
    return _bounded_text(value)


def _monitor_target(value: str) -> str:
    try:
        return ",".join(normalize_monitor_target(value))
    except ConfigError as exc:
        raise argparse.ArgumentTypeError(str(exc))


def _readable_file(value: str) -> str:
    _bounded_text(value)
    problem = _readable_file_problem(value)
    if problem:
        raise argparse.ArgumentTypeError(problem)
    return str(Path(value).expanduser())


def _activity_kind(value: str) -> str:
    kinds = split_csv(value)
    if not kinds:
        raise argparse.ArgumentTypeError("must not be empty")
    unsupported = [kind for kind in kinds if kind not in JSONL_EXPORTABLE_KINDS]
    if unsupported:
        raise argparse.ArgumentTypeError("unsupported activity type(s): {}".format(", ".join(unsupported)))
    return ",".join(kinds)


class _VersionAction(argparse.Action):
    """Print the MindStudio banner and build info, then exit."""

    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, **kwargs):
        super().__init__(option_strings=option_strings, dest=dest, default=default, nargs=0, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        print_version()
        parser.exit()


class UnifiedHelpParser(argparse.ArgumentParser):
    """Prints ``--help`` in the MindStudio unified CLI layout.

    Sections are emitted in the mandated order: Description, Usage, Required
    arguments, Optional arguments and Examples.
    """

    def __init__(self, *args, **kwargs):
        self.examples: Sequence[Tuple[str, str]] = kwargs.pop("examples", ())
        self.output_lines: Sequence[str] = kwargs.pop("output_lines", ())
        self.hint: str = kwargs.pop("hint", "")
        super().__init__(*args, **kwargs)
        # -h/--help still works, but is not listed in the help text
        for action in self._actions:
            if action.dest == "help":
                action.hidden_in_help = True

    # -- rendering helpers -------------------------------------------------
    @staticmethod
    def _short_option(action: argparse.Action) -> str:
        for option in action.option_strings:
            if not option.startswith("--"):
                return option + ","
        return ""

    @staticmethod
    def _signature(action: argparse.Action) -> str:
        if not action.option_strings:
            choices = getattr(action, "choices", None)
            if choices:
                return "{" + ",".join(str(choice) for choice in choices) + "}"
            return action.metavar or action.dest
        long_options = [option for option in action.option_strings if option.startswith("--")]
        name = long_options[0] if long_options else action.option_strings[0]
        if action.nargs == 0:
            return name
        return "{} {}".format(name, action.metavar or action.dest.upper())

    def _visible(self, required: bool) -> List[argparse.Action]:
        return [
            action
            for action in self._actions
            if action.required == required
            and action.help is not argparse.SUPPRESS
            and not getattr(action, "hidden_in_help", False)
        ]

    def _usage_line(self) -> str:
        parts = [self.prog]
        parts.extend(self._signature(action) for action in self._visible(True))
        if self._visible(False):
            parts.append("[options]")
        return " ".join(parts)

    def _render_arguments(self, actions: Sequence[argparse.Action]) -> List[str]:
        rows = []
        for action in actions:
            description = action.help or ""
            default = getattr(action, "help_default", None)
            if default is not None:
                description = (
                    "{} [default: {}]".format(description, default) if description else "[default: {}]".format(default)
                )
            rows.append((self._short_option(action), self._signature(action), description))
        if not rows:
            return []

        short_width = max(len(row[0]) for row in rows)
        signature_width = max(len(row[1]) for row in rows)
        if short_width:
            prefix_width = 2 + short_width + 1 + signature_width + 2
        else:
            prefix_width = 2 + signature_width + 2

        lines: List[str] = []
        for short, signature, description in rows:
            if short_width:
                prefix = "  {:<{}} {:<{}}  ".format(short, short_width, signature, signature_width)
            else:
                prefix = "  {:<{}}  ".format(signature, signature_width)
            wrapped = textwrap.wrap(
                description,
                width=_HELP_WIDTH,
                subsequent_indent=" " * prefix_width,
                break_on_hyphens=False,
                break_long_words=False,
            ) or [""]
            lines.append(prefix + wrapped[0])
            lines.extend(wrapped[1:])
        return lines

    @staticmethod
    def _render_description(text: str) -> str:
        return textwrap.fill(
            " ".join(text.split()),
            width=_HELP_WIDTH,
            initial_indent="  ",
            subsequent_indent="  ",
            break_on_hyphens=False,
            break_long_words=False,
        )

    def _render_examples(self) -> str:
        lines: List[str] = []
        for comment, command in self.examples:
            if lines:
                lines.append("")
            lines.append("  # " + comment)
            lines.append("  " + command)
        return "\n".join(lines)

    # -- argparse overrides ------------------------------------------------
    def error(self, message):
        print("Error: {}".format(message), file=sys.stderr)
        self.exit(2)

    def format_usage(self) -> str:
        return "Usage:\n  {}\n".format(self._usage_line())

    def format_help(self) -> str:
        blocks: List[str] = []
        if self.description:
            blocks.append("Description:\n" + self._render_description(self.description))
        blocks.append("Usage:\n  " + self._usage_line())

        required = self._render_arguments(self._visible(True))
        if required:
            blocks.append("Required arguments:\n" + "\n".join(required))
        optional = self._render_arguments(self._visible(False))
        if optional:
            blocks.append("Optional arguments:\n" + "\n".join(optional))
        if self.examples:
            blocks.append("Examples:\n" + self._render_examples())
        if self.output_lines:
            blocks.append("Output:\n" + "\n".join("  " + line for line in self.output_lines))
        if self.hint:
            blocks.append("  " + self.hint)
        return "\n\n".join(blocks) + "\n"


def _add_option(parser: argparse.ArgumentParser, *flags: str, **kwargs) -> argparse.Action:
    """``add_argument`` wrapper carrying the ``[default: xxx]`` help annotation."""
    default_text = kwargs.pop("default_text", None)
    action = parser.add_argument(*flags, **kwargs)
    if default_text is not None:
        action.help_default = default_text
    return action


def _add_collector_arguments(parser: argparse.ArgumentParser) -> None:
    _add_option(
        parser,
        "--output-dir",
        required=True,
        default=None,
        type=_output_dir,
        metavar="<DIR>",
        help="output root; each job writes to its own subdirectory",
    )
    _add_option(
        parser,
        "--job-id",
        required=True,
        type=_job_id,
        metavar="<ID>",
        help="job identifier; reused by 'collect start'",
    )
    _add_option(
        parser,
        "--trace-dir",
        type=_export_dir,
        metavar="<DIR>",
        help="trace output directory",
        default_text="<output-dir>/<job-id>/trace",
    )
    _add_option(
        parser,
        "--trace-steps-per-file",
        type=_non_negative_int32,
        default=None,
        metavar="<STEPS>",
        help="maximum steps per rank's trace file; 0 writes one step per file",
        default_text=str(_DEFAULTS.trace_steps_per_file),
    )
    _add_option(
        parser,
        "--trace-keep-files",
        type=_non_negative_int32,
        default=None,
        metavar="<COUNT>",
        help="trace files to keep per rank; 0 disables automatic removal",
        default_text=str(_DEFAULTS.trace_keep_files),
    )
    _add_option(
        parser,
        "--metric-dir",
        type=_export_dir,
        metavar="<DIR>",
        help="local JSONL metric output directory, incompatible with --remote-write-url",
        default_text="<output-dir>/<job-id>/metric",
    )
    _add_option(
        parser,
        "--metric-step-per-file",
        type=_positive_int32,
        metavar="<STEPS>",
        help="maximum steps per local metric file for each rank",
        default_text=str(_DEFAULTS.metric_step_per_file),
    )
    _add_option(
        parser,
        "--compress",
        choices=("on", "off"),
        metavar="<on|off>",
        help="gzip Trace files only",
        default_text=_DEFAULTS.compress,
    )
    _add_option(
        parser,
        "--remote-write-url",
        default=None,
        type=_bounded_text,
        metavar="<URL>",
        help="send metrics to a dedicated or shared center address or full HTTP(S) Remote Write URL",
    )
    _add_option(
        parser,
        "--token-file",
        default=None,
        type=_readable_file,
        metavar="<FILE>",
        help="path to the authentication token file",
    )
    _add_option(
        parser,
        "--ca-file",
        default=None,
        type=_readable_file,
        metavar="<FILE>",
        help="CA certificate for private PKI; defaults to the system trust store",
    )
    _add_option(
        parser,
        "--monitor-target",
        type=_monitor_target,
        default=None,
        metavar="<TARGET>[,<TARGET>...]",
        help="comma-separated targets (trace, metric). Metrics are local unless --remote-write-url is set",
        default_text=",".join(_DEFAULTS.monitor_target),
    )


def _add_collect_arguments(parser: argparse.ArgumentParser) -> None:
    _add_option(
        parser,
        "--mspti-activity-kind",
        type=_activity_kind,
        default=None,
        metavar="<KIND>[,<KIND>...]",
        help="activity kinds, comma separated: {}. Marker marks step boundaries and is always collected: "
        "it is part of the default and is added automatically when omitted.".format(", ".join(JSONL_EXPORTABLE_KINDS)),
        default_text=",".join(_DEFAULTS.activity_kind),
    )
    _add_option(
        parser,
        "--json-rotate-log-lines",
        type=_rotate_lines,
        default=None,
        metavar="<LINES>",
        help=f"maximum lines per JSONL file, range [{ROTATE_LINES_MIN}, {ROTATE_LINES_MAX}]",
        default_text=str(JSONL_ROTATE_LOG_LINES_DEFAULT),
    )
    _add_option(
        parser,
        "--json-rotate-log-files",
        type=_rotate_files,
        default=None,
        metavar="<COUNT>",
        help="JSONL files to keep per training process, including the active file; -1 disables cleanup",
        default_text=str(JSONL_ROTATE_LOG_FILES_DEFAULT),
    )


_OUTPUT_FILES = (
    "<output-dir>/<job-id>/jsonl/msmonitor_<pid>_<timestamp>_<rank>.jsonl  collected events per rank",
    "<output-dir>/<job-id>/trace/step_<range>/msmonitor_trace_<pid>_<timestamp>_<rank>.json[.gz]",
    "<output-dir>/<job-id>/metric/step_<range>/msmonitor_metric_<pid>_<timestamp>_<rank>.jsonl",
)


def build_parser() -> argparse.ArgumentParser:
    parser = UnifiedHelpParser(
        prog="msmonitor",
        description="Lightweight online performance collection CLI for Ascend "
        "NPU. It runs a background collector that delivers "
        "collection config to training processes, plus a data "
        "processing process that exports per-rank results.",
        examples=(
            (
                "Start the collector and the data processing process",
                "msmonitor start --output-dir /data/msmonitor --job-id job-42 --monitor-target trace",
            ),
            (
                "Start and stream both process logs in the terminal",
                "msmonitor start --output-dir /data/msmonitor --job-id job-42 --monitor-target trace --follow",
            ),
            (
                "Configure collection before or during training",
                "msmonitor collect start",
            ),
            (
                "Stop collection and wait for local output",
                "msmonitor collect stop",
            ),
            ("Stop the collector and the data processing process", "msmonitor stop"),
        ),
        hint="use 'msmonitor start --help' or 'msmonitor collect --help' for details",
    )
    parser.add_argument("-V", "--version", action=_VersionAction, help="Show version and exit.")
    subparsers = parser.add_subparsers(dest="command", required=True, help="Subcommand to run")

    start = subparsers.add_parser(
        "start",
        allow_abbrev=False,
        description="Start the collector and the data processing process. No "
        "collection config is sent; run 'msmonitor collect start' "
        "afterwards. With --follow the terminal stays attached and "
        "streams both process logs until Ctrl+C or 'msmonitor stop'.",
        examples=(
            (
                "Start and only write trace files locally",
                "msmonitor start --output-dir /data/msmonitor --job-id job-42 --monitor-target trace",
            ),
            (
                "Start and stream both process logs in the terminal",
                "msmonitor start --output-dir /data/msmonitor --job-id job-42 --monitor-target trace --follow",
            ),
            (
                "Write trace and metrics locally",
                "msmonitor start --output-dir /data/msmonitor --job-id job-42",
            ),
            (
                "Start with a Remote Write URL and the shared enrollment directory",
                "msmonitor start --output-dir /data/msmonitor --job-id job-42 --remote-write-url https://center.example:8443",
            ),
            (
                "Write trace locally and report metrics to the data center",
                "msmonitor start --output-dir /data/msmonitor --job-id job-42 --monitor-target trace,metric "
                "--remote-write-url https://center/api/write "
                "--token-file /etc/msmonitor/token --ca-file /etc/msmonitor/ca.pem",
            ),
        ),
        output_lines=_OUTPUT_FILES
        + (
            "<output-dir>/<job-id>/log/msmonitor_collector.<host>.<user>.log.<timestamp>  collector log",
            "<output-dir>/<job-id>/log/msmonitor_processor.<host>.<user>.log.<timestamp>  data processing log",
            "terminal  live collector and data processing logs when --follow is set",
        ),
        help="start collector and data processing process",
    )
    _add_collector_arguments(start)
    _add_option(
        start,
        "-f",
        "--follow",
        action="store_true",
        help="keep the terminal attached and stream the collector and data processing logs; "
        "Ctrl+C or 'msmonitor stop' stops both processes",
    )
    start.set_defaults(handler=cmd_start)

    stop = subparsers.add_parser(
        "stop",
        description="Stop the data processing process, then the collector. Pending collection config is discarded.",
        examples=(("Stop the collector and the data processing process", "msmonitor stop"),),
        help="stop collector and data processing process",
    )
    stop.set_defaults(handler=cmd_stop)

    collect = subparsers.add_parser(
        "collect",
        description="Manage the collection config delivered to training processes.",
        examples=(
            (
                "Configure collection before or during training",
                "msmonitor collect start",
            ),
            ("Stop collection and wait for local output", "msmonitor collect stop"),
        ),
        hint="use 'msmonitor collect start --help' for details",
        help="collection configuration",
    )
    collect_sub = collect.add_subparsers(dest="collect_command", required=True, help="Subcommand to run")

    collect_start = collect_sub.add_parser(
        "start",
        description="Run 'msmonitor start' first. You can enable collection before or during training. "
        "Training processes apply the configuration on their next poll. "
        "Repeat for each training run.",
        examples=(
            ("Collect the default activity kinds", "msmonitor collect start"),
            (
                "Collect Kernel activities",
                "msmonitor collect start --mspti-activity-kind Kernel",
            ),
            (
                "Tune the JSONL rotation",
                "msmonitor collect start --mspti-activity-kind Kernel "
                "--json-rotate-log-lines 5000 --json-rotate-log-files 5",
            ),
        ),
        output_lines=_OUTPUT_FILES,
        help="send collection configuration",
    )
    _add_collect_arguments(collect_start)
    collect_start.set_defaults(handler=cmd_collect_start)

    collect_stop = collect_sub.add_parser(
        "stop",
        description="Stop collection and wait for local processing and file exports. The collector keeps running.",
        examples=(("Stop collection and wait for output", "msmonitor collect stop"),),
        help="stop collection and wait for local output",
    )
    _add_option(
        collect_stop,
        "--timeout",
        type=_positive_int32,
        default=COLLECT_STOP_TIMEOUT_S,
        metavar="<SECONDS>",
        help="maximum seconds to wait for training clients and local output",
        default_text=str(COLLECT_STOP_TIMEOUT_S),
    )
    collect_stop.set_defaults(handler=cmd_collect_stop)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    render.harden_output(sys.stdout, sys.stderr)
    parser = build_parser()
    # argparse echoes unknown arguments, including credentials from older launch scripts.
    argv = sys.argv[1:] if argv is None else argv
    if any(arg == "--token" or arg.startswith("--token=") for arg in argv):
        parser.error("--token was removed. Use --token-file instead.")
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except ConfigError as exc:
        print("Error: {}".format(exc), file=sys.stderr)
        return EXIT_CONFIG
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
