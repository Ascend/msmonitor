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

#include <algorithm>
#include <cstdint>
#include <limits>
#include <stdexcept>

namespace msmonitor::process
{
// The first positive step anchors the collection. Gaps never shift subsequent windows.
struct StepWindow
{
    std::uint64_t first{0};
    std::uint64_t last{0};

    StepWindow Next(std::uint64_t id, std::uint64_t width) const
    {
        if (width == 0)
        {
            throw std::invalid_argument("step window width must be positive");
        }
        if (id == 0)
        {
            return {};  // Keep step zero separate from the first training window.
        }
        const auto begin = first == 0 || id < first ? id : id - (id - first) % width;
        return {begin, begin + std::min(width - 1, std::numeric_limits<std::uint64_t>::max() - begin)};
    }
};
}  // namespace msmonitor::process
