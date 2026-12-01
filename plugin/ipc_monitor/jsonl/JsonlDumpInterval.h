// Copyright (c) 2026 Huawei Technologies Co.,Ltd.
// Licensed under Mulan PSL v2. See the repository license.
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
