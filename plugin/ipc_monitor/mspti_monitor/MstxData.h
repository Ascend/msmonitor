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
#ifndef MSMONITOR_MSTX_DATA_H
#define MSMONITOR_MSTX_DATA_H

#include <cstdint>
#include <string>

#include "mspti.h"

namespace dynolog_npu::ipc_monitor
{
struct MstxHostData
{
    uint64_t timestamp;
    std::string domain;
    std::string message;
    bool hostEnded{false};
    bool deviceEnded{false};

    // Both callbacks need the host start. Return true when it can be erased.
    bool MarkHostEnd(msptiActivityFlag flag)
    {
        hostEnded = true;
        return flag == MSPTI_ACTIVITY_FLAG_MARKER_END || deviceEnded;
    }

    bool MarkDeviceEnd()
    {
        deviceEnded = true;
        return hostEnded;
    }
};

struct MstxDeviceData
{
    uint64_t timestamp;
};
}  // namespace dynolog_npu::ipc_monitor

#endif  // MSMONITOR_MSTX_DATA_H
