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
#pragma once

#include <glog/logging.h>

#include <cstdint>
#include <cstdlib>
#include <string>

#include "../utils/utils.h"

namespace dynolog_npu::ipc_monitor::jsonl
{
inline uint32_t GetDataDumpMaxInterval()
{
    constexpr uint32_t DEFAULT_INTERVAL = 30000;  // 30s
    constexpr uint32_t MIN_INTERVAL = 1000;       // 1s
    const char *intervalEnvVal = std::getenv("MSMONITOR_JSONL_MAX_DUMP_INTERVAL");
    std::string intervalStr = SafeCstrToString(intervalEnvVal);
    uint32_t interval = DEFAULT_INTERVAL;
    if (!intervalStr.empty())
    {
        if (Str2Uint32(interval, intervalStr) && interval >= MIN_INTERVAL)
        {
            return interval;
        }
        else
        {
            LOG(WARNING) << "Jsonl GetDataDumpMaxInterval invalid interval: " << intervalStr
                         << " interval must >= " << MIN_INTERVAL << ", use default interval: " << DEFAULT_INTERVAL;
        }
    }
    return DEFAULT_INTERVAL;
}
}  // namespace dynolog_npu::ipc_monitor::jsonl
