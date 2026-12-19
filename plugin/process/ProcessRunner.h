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

// msmonitor start 透传的参数：由 CLI 的 Python 侧原样交给数据处理组件。
struct RunnerConfig
{
    // 扫描 inputDir 发现 rank 的间隔
    static constexpr std::chrono::milliseconds ScanInterval{2000};

    std::filesystem::path inputDir;
    std::filesystem::path traceDir;
    std::string jobId;
    // trace 产物切分：每个 trace 文件包含的 step 数、保留的 trace 文件数。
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

// 非阻塞：起 supervisor 线程后立即返回；重复调用返回 false。
bool Start(const RunnerConfig &config);
bool PollGroupRequest();
void RequestOutputFlush();
std::string PollOutputFlush();

// 置停止位，等待 supervisor 与各 rank 线程退出；可重复调用。
void Stop();

}  // namespace msmonitor::process_runner
