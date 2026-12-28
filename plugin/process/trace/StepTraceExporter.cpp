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
#include <fstream>
#include <mutex>
#include <numeric>
#include <stdexcept>
#include <utility>

#include "ProcessTimeUtil.h"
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
    const auto id = step->boundary.stepId;
    if (id > window_.last)
    {
        WriteWindow(window_.last);
        window_ = window_.Next(id, options_.stepsPerFile);
    }
    steps_.push_back(std::move(step));
    if (id == window_.last)
    {
        WriteWindow(id);
    }
}

void StepTraceExporter::Flush()
{
    if (!steps_.empty())
    {
        WriteWindow(steps_.back()->boundary.stepId);
    }
    window_ = {};
}

void StepTraceExporter::WriteWindow(std::uint64_t lastStep)
{
    if (steps_.empty())
    {
        return;
    }
    const auto &first = *steps_.front();
    const auto rank = first.rank;
    const auto firstStep = window_.first;
    const auto stepCount = steps_.size();
    if (options_.writeTrace && options_.format == TraceFormat::ChromeTrace)
    {
        options_.writeTrace(rank, firstStep, lastStep,
                            [steps = std::move(steps_), names = groupNames_](std::ostream &output)
                            { WriteChromeTrace(steps, output, names); });
        steps_.clear();
        return;
    }
    const auto eventCount =
        std::accumulate(steps_.begin(), steps_.end(), std::size_t{0},
                        [](std::size_t count, const StepDataPtr &step) { return count + step->events.size(); });
    const auto traceStart = std::chrono::steady_clock::now();
    auto directoryName = "step_" + std::to_string(firstStep);
    if (firstStep != lastStep)
    {
        directoryName += "_" + std::to_string(lastStep);
    }
    const bool chrome = options_.format == TraceFormat::ChromeTrace;
    const auto directory = options_.outputDir / directoryName;
    // All ranks share the per-step directory: the rank is already the last segment of the filename, so a separate
    // rank_<id> directory would only add one level of nesting without disambiguating anything.
    // The filename shares its source with the JSONL stream: collector pid + export moment. The pid identifies the
    // collector process (stable for the worker lifetime) and the moment keeps every export unique across training
    // runs; chrome trace and db outputs differ only in the extension.
    // Monotonic guard: two exports within the same millisecond or a regressed clock (0) bump the stamp by 1ms.
    auto stamp = NowStampMilliseconds();
    if (stamp <= lastStamp_)
    {
        stamp = lastStamp_ + 1;
    }
    lastStamp_ = stamp;
    const auto fileName = "msmonitor_trace_" + std::to_string(first.processId) + "_" + std::to_string(stamp) + "_" +
                          std::to_string(rank) + (chrome ? ".json" : ".db");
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
        std::ofstream stream;
        stream.exceptions(std::ios::failbit | std::ios::badbit);
        stream.open(stagedFile, std::ios::binary);
        WriteChromeTrace(steps_, stream, groupNames_);
        stream.close();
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
