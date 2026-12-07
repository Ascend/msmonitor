# Copyright (c) 2025 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

from importlib import import_module

# 对外 API 通过 __all__ 声明，由 __getattr__ 按需导入；子模块和 C 扩展按需导入，仅使用包内纯 Python 模块时不加载 C 扩展
# pylint: disable=undefined-all-variable
_exports = {
    "PyDynamicMonitorProxy": "dynamic_monitor_proxy",
    "ActivityKind": "monitor",
    "DcmiLayer": "monitor",
    "Monitor": "monitor",
}

__all__ = ["PyDynamicMonitorProxy", "ActivityKind", "DcmiLayer", "Monitor"]


def __getattr__(name):
    # 对外 API 从其所在子模块取，其余按同名子模块导入
    module_name = _exports.get(name, name)
    try:
        module = import_module("." + module_name, __name__)
    except ModuleNotFoundError as error:
        if error.name != "{}.{}".format(__name__, module_name):
            raise
        raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name)) from None
    value = getattr(module, name, module)
    globals()[name] = value
    return value
