/*
 * Copyright (c) 2026 Huawei Technologies Co.,Ltd.
 * MindStudio is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of this software at:
 *          http://license.coscl.org.cn/MulanPSL2
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 */
#pragma once

#include <chrono>
#include <cstdint>
#include <ctime>

namespace msmonitor::process
{
// Same source as the RotateLogger filename timestamp: current time as a fixed-width YYYYMMDDHHMMSSmmm value.
inline std::uint64_t NowStampMilliseconds()
{
    const auto now = std::chrono::system_clock::now();
    const auto ms = std::chrono::duration_cast<std::chrono::milliseconds>(now.time_since_epoch()).count();
    std::time_t timeT = std::chrono::system_clock::to_time_t(now);
    std::tm tm{};
    if (localtime_r(&timeT, &tm) == nullptr)
    {
        // Degrade to 0 when formatting fails; callers fall back to their own safe behavior.
        return 0;
    }
    const std::uint64_t seconds =
        static_cast<std::uint64_t>(tm.tm_year + 1900) * 10000000000ULL +
        static_cast<std::uint64_t>(tm.tm_mon + 1) * 100000000ULL + static_cast<std::uint64_t>(tm.tm_mday) * 1000000ULL +
        static_cast<std::uint64_t>(tm.tm_hour) * 10000ULL + static_cast<std::uint64_t>(tm.tm_min) * 100ULL +
        static_cast<std::uint64_t>(tm.tm_sec);
    return seconds * 1000ULL + static_cast<std::uint64_t>(ms % 1000);
}
}  // namespace msmonitor::process
