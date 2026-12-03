/*
 * Copyright (c) 2026 Huawei Technologies Co.,Ltd.
 * MindStudio is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *          http://license.coscl.org.cn/MulanPSL2
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 */

#ifndef MSMONITOR_ACTIVITY_DATA_H
#define MSMONITOR_ACTIVITY_DATA_H

#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <cstdint>
#include <string>

namespace py = pybind11;

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace monitor
{
constexpr double NS_TO_US = 1000.0;
struct API
{
    std::string name;
    uint64_t startNs;
    uint64_t endNs;
    uint32_t pid;
    uint32_t tid;
    uint64_t correlationId;
    py::tuple to_tuple() const
    {
        return py::make_tuple(name, startNs / NS_TO_US, endNs / NS_TO_US, pid, tid, correlationId);
    }
};

struct Kernel
{
    std::string name;
    uint64_t startNs;
    uint64_t endNs;
    uint32_t deviceId;
    uint32_t streamId;
    uint64_t correlationId;
    std::string type;
    py::tuple to_tuple() const
    {
        return py::make_tuple(name, startNs / NS_TO_US, endNs / NS_TO_US, deviceId, streamId, correlationId, type);
    }
};

struct Communication
{
    std::string name;
    uint64_t startNs;
    uint64_t endNs;
    uint32_t deviceId;
    uint32_t streamId;
    uint64_t count;
    std::string dataType;
    std::string commName;
    std::string algType;
    uint64_t correlationId;
    py::tuple to_tuple() const
    {
        return py::make_tuple(name, startNs / NS_TO_US, endNs / NS_TO_US, deviceId, streamId, count, dataType, commName,
                              algType, correlationId);
    }
};

struct Marker
{
    std::string name;
    std::string sourceKind;
    std::string domain;
    uint64_t id;
    uint64_t startNs;
    uint64_t endNs;
    uint32_t pid;
    uint32_t tid;
    uint32_t deviceId;
    uint32_t streamId;
    py::tuple to_tuple() const
    {
        return py::make_tuple(name, sourceKind, domain, id, startNs / NS_TO_US, endNs / NS_TO_US, pid, tid, deviceId,
                              streamId);
    }
};
}  // namespace monitor
}  // namespace ipc_monitor
}  // namespace dynolog_npu
#endif  // MSMONITOR_ACTIVITY_DATA_H
