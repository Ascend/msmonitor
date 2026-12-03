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
#include "StepTraceExporter.h"

#include <glog/logging.h>

#include <chrono>
#include <mutex>
#include <numeric>
#include <stdexcept>
#include <utility>

#include "TraceWriters.h"

namespace msmonitor::process
{
namespace
{
// Serialize shared directory creation and pruning, while rank files are written in parallel.
std::mutex stepDirectoryMutex;
}  // namespace

StepTraceExporter::StepTraceExporter(TraceOptions options) : options_(std::move(options))
{
    if (options_.outputDir.empty() || options_.stepsPerFile == 0 ||
        (options_.format == TraceFormat::MindStudioDb && options_.stepsPerFile != 1) ||
        (options_.format != TraceFormat::ChromeTrace && options_.format != TraceFormat::MindStudioDb))
    {
        throw std::invalid_argument("invalid trace options");
    }
    options_.outputDir = std::filesystem::absolute(options_.outputDir).lexically_normal();
}

void StepTraceExporter::WriteStep(StepDataPtr step)
{
    if (!step || step->rank < 0 || step->boundary.endNs <= step->boundary.startNs ||
        (!steps_.empty() && steps_.front()->rank != step->rank))
    {
        throw std::logic_error("invalid step for trace export");
    }
    steps_.push_back(std::move(step));
    if (steps_.size() == options_.stepsPerFile)
    {
        Flush();
    }
}

void StepTraceExporter::Flush()
{
    if (steps_.empty())
    {
        return;
    }
    const auto &first = *steps_.front();
    const auto rank = first.rank;
    const auto firstStep = first.boundary.stepId;
    const auto lastStep = steps_.back()->boundary.stepId;
    const auto stepCount = steps_.size();
    const auto eventCount =
        std::accumulate(steps_.begin(), steps_.end(), std::size_t{0},
                        [](std::size_t count, const StepDataPtr &step) { return count + step->events.size(); });
    const auto traceStart = std::chrono::steady_clock::now();
    auto directoryName = "step_" + std::to_string(firstStep);
    if (stepCount > 1)
    {
        directoryName += "_" + std::to_string(lastStep);
    }
    const bool chrome = options_.format == TraceFormat::ChromeTrace;
    const auto rankName = "rank_" + std::to_string(rank);
    const auto directory = options_.outputDir / directoryName / rankName;
    const auto fileName = chrome ? "trace.json" : rankName + "_trace.db";
    const auto output = directory / fileName;
    const auto staging = directory / ("." + fileName + ".tmp");
    {
        std::lock_guard<std::mutex> lock(stepDirectoryMutex);
        std::filesystem::create_directories(directory);
        if (std::filesystem::exists(std::filesystem::symlink_status(output)) ||
            !std::filesystem::create_directory(staging))
        {
            throw std::runtime_error("step trace output already exists: " + output.string());
        }
    }
    const auto stagedFile = staging / fileName;
    if (chrome)
    {
        WriteChromeTrace(steps_, stagedFile, groupNames_);
    }
    else
    {
        WriteMindStudioDb(first, stagedFile);
    }
    // Publish the completed file atomically without replacing an existing file.
    std::filesystem::create_hard_link(stagedFile, output);
    std::filesystem::remove(stagedFile);
    std::filesystem::remove(staging);
    const auto traceUs =
        std::chrono::duration_cast<std::chrono::microseconds>(std::chrono::steady_clock::now() - traceStart);
    std::error_code sizeError;
    const auto outputBytes = std::filesystem::file_size(output, sizeError);
    steps_.clear();
    if (options_.keepFiles != 0)
    {
        traceFiles_.push_back(output);
        if (traceFiles_.size() > options_.keepFiles)
        {
            const auto &oldest = traceFiles_.front();
            std::lock_guard<std::mutex> lock(stepDirectoryMutex);
            const auto parent = oldest.parent_path();
            if (std::filesystem::is_directory(std::filesystem::symlink_status(parent)))
            {
                std::filesystem::remove(oldest);
                if (std::filesystem::is_empty(parent))
                {
                    std::filesystem::remove(parent);
                    const auto stepDirectory = parent.parent_path();
                    if (std::filesystem::is_directory(std::filesystem::symlink_status(stepDirectory)) &&
                        std::filesystem::is_empty(stepDirectory))
                    {
                        std::filesystem::remove(stepDirectory);
                    }
                }
            }
            traceFiles_.pop_front();
        }
    }
    LOG(INFO) << "Process trace file written, rank: " << rank << ", steps: " << firstStep << "-" << lastStep
              << ", step_count: " << stepCount << ", events: " << eventCount
              << ", format: " << (options_.format == TraceFormat::ChromeTrace ? "chrome_trace" : "mindstudio_db")
              << ", output_bytes: " << (sizeError ? "unknown" : std::to_string(outputBytes))
              << ", write_us: " << traceUs.count() << ", path: " << output.string();
}
}  // namespace msmonitor::process
