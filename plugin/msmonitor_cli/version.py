# -------------------------------------------------------------------------
# This file is part of the MindStudio project.
# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
#
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#
#          http://license.coscl.org.cn/MulanPSL2
#
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
# -------------------------------------------------------------------------

"""Banner and build info printed by ``msmonitor -V``.

The wheel ships ``msmonitor_cli/version.info`` generated at build time by
``setup.py``; when it is missing (source checkout) or carries no version, the
installed package metadata is used as a fallback. The msmonitor logo printed by
the commands is rendered by ``msmonitor_cli.render``; this module keeps the
MindStudio banner for ``-V`` and the version data, so ``setup.py`` can import
it at build time without pulling in the renderer.
"""

from __future__ import annotations

import configparser
import datetime
import importlib.metadata
import sys
from pathlib import Path

DEFAULT_REPO_URL = "https://gitcode.com/Ascend/msmonitor"
VERSION_INFO_FILE_NAME = "version.info"
VERSION_INFO_DEFAULTS = {
    "version": "",
    "commit": "unknown",
    "date": "unknown",
    "repo": DEFAULT_REPO_URL,
}
VERSION_INFO_PATH = Path(__file__).with_name(VERSION_INFO_FILE_NAME)

_LOGO = (
    "=================================================================\n"
    "                   >>>>>   MindStudio   <<<<<\n"
    "    THE END-TO-END TOOLCHAIN TO UNLEASH HUAWEI ASCEND COMPUTE\n"
    "=================================================================\n\n"
)


def write_version_info(build_lib, package_version: str, commit: str = "") -> Path:
    """Generate ``version.info`` inside the build output directory."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    parser["PACKAGE"] = {
        "Version": package_version,
        "Commit": commit or "unknown",
        "Date": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "Repo": DEFAULT_REPO_URL,
    }
    target_dir = Path(build_lib) / "msmonitor_cli"
    target_dir.mkdir(parents=True, exist_ok=True)
    info_path = target_dir / VERSION_INFO_FILE_NAME
    with info_path.open("w", encoding="utf-8", newline="\n") as version_info:
        parser.write(version_info)
    return info_path


def _installed_version() -> str:
    try:
        return importlib.metadata.version("mindstudio_monitor")
    except importlib.metadata.PackageNotFoundError:
        return ""


def _load_version_info():
    if VERSION_INFO_PATH.is_file():
        try:
            parser = configparser.ConfigParser(interpolation=None)
            parser.read(VERSION_INFO_PATH, encoding="utf-8")
            section = parser["PACKAGE"]
        except (configparser.Error, KeyError, OSError, UnicodeError):
            pass
        else:
            values = {
                key: (section.get(key, "") or "").strip() or default for key, default in VERSION_INFO_DEFAULTS.items()
            }
            if not values["version"]:
                values["version"] = _installed_version()
            return values
    fallback = dict(VERSION_INFO_DEFAULTS)
    fallback["version"] = _installed_version()
    return fallback


def _copyright_year(build_date: str) -> str:
    return build_date[:4] if len(build_date) >= 4 and build_date[:4].isdigit() else "2026"


def build_version_text() -> str:
    version_info = _load_version_info()
    lines = [
        "msmonitor {} ({})".format(version_info["version"] or "unknown", version_info["commit"]),
        "Copyright (C) {} Huawei Technologies Co., Ltd.".format(_copyright_year(version_info["date"])),
        "License: Mulan PSL v2.",
        "",
        "Build Info:",
        "  Date : {}".format(version_info["date"]),
        "  Repo : {}".format(version_info["repo"]),
    ]
    return "\n".join(lines) + "\n"


def print_version() -> None:
    sys.stdout.write(_LOGO)
    sys.stdout.write(build_version_text())
    sys.stdout.flush()
