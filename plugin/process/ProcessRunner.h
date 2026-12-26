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

#include <chrono>
#include <cstddef>
#include <filesystem>
#include <functional>
#include <string>

#include "ProcessTypes.h"

namespace msmonitor::process_runner
{

// Parameters passed through from msmonitor start: handed over as-is by the CLI Python side to the data
// processing component.
struct RunnerConfig
{
    // Interval for scanning inputDir to discover ranks
    static constexpr std::chrono::milliseconds ScanInterval{2000};

    std::filesystem::path inputDir;
    std::filesystem::path traceDir;
    std::string jobId;
    // Trace output splitting: number of steps per trace file, number of trace files retained.
    int traceStepsPerFile{10};
    int traceKeepFiles{100};
    // Prepare rank-local writers with the PID from the input JSONL filename.
    std::function<bool(std::int64_t, std::uint64_t)> prepareOutput;
    int metricStepsPerFile{10};
    process::TraceSink writeTrace;
    process::MetricSink writeMetric;
    std::string remoteWriteUrl;
    std::string tokenFile;
    std::string token;  // Loaded once from tokenFile for metrics and heartbeats.
    std::string caFile;
    bool enableTrace{true};
    bool enableMetric{true};
    std::chrono::milliseconds pollInterval{process::ProcessConstants::PollInterval};
    std::size_t queueCapacity{process::ProcessConstants::QueueCapacity};
    std::chrono::milliseconds scanInterval{ScanInterval};
    std::chrono::milliseconds jsonlDumpInterval{std::chrono::seconds{30}};

    bool ReportsMetrics() const { return enableMetric && !writeMetric; }
};

// Non-blocking: starts the supervisor thread and returns immediately; repeated calls return false.
bool Start(const RunnerConfig &config);
bool PollGroupRequest();
void RequestOutputFlush();
std::string PollOutputFlush();

// Set the stop flag and wait for the supervisor and each rank thread to exit; may be called repeatedly.
void Stop();

}  // namespace msmonitor::process_runner
