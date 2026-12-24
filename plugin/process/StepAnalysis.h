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

#include <cstdint>
#include <map>
#include <memory>
#include <utility>
#include <vector>

#include "ProcessTypes.h"

namespace msmonitor::process
{
using Interval = std::pair<std::uint64_t, std::uint64_t>;
using Intervals = std::vector<Interval>;

struct DeviceAnalysis
{
    Intervals computing;
    Intervals communication;
    Intervals overlap;
    Intervals uncoveredCommunication;
    Intervals free;

    // Missing activity may mean collection was disabled. Disjoint inputs still give a valid zero overlap.
    bool CanAnalyseOverlap() const { return !computing.empty() && !communication.empty(); }
};

// Shared by metrics and trace export. All ranges are clipped to the step.
struct StepAnalysis
{
    std::map<std::uint64_t, DeviceAnalysis> devices;
};

Intervals MergeIntervals(Intervals intervals);
std::uint64_t IntervalLength(const Intervals &intervals);
std::shared_ptr<const StepAnalysis> AnalyseStepIntervals(const StepDataOutput &step);
}  // namespace msmonitor::process
