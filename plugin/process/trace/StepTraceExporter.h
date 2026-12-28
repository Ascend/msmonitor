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

#include <deque>
#include <filesystem>
#include <vector>

#include "ProcessStages.h"
#include "StepWindow.h"

namespace msmonitor::process
{
enum class TraceFormat
{
    ChromeTrace,
    MindStudioDb
};

struct TraceOptions
{
    // Trace root shared by all ranks of a job.
    std::filesystem::path outputDir;
    TraceFormat format{TraceFormat::ChromeTrace};
    std::size_t keepFiles{0};
    std::size_t stepsPerFile{1};
    TraceSink writeTrace;
};

// One instance per rank's trace worker. Files are closed before publication.
class StepTraceExporter final : public TraceExporter
{
   public:
    explicit StepTraceExporter(TraceOptions options);
    void UpdateGroups(const GroupSnapshot &groups) override { groupNames_ = groups.names; }
    void WriteStep(StepDataPtr step) override;
    void Flush() override;
    void Discard() noexcept override { steps_.clear(); }

   private:
    void WriteWindow(std::uint64_t lastStep);

    std::map<std::string, std::string> groupNames_;
    TraceOptions options_;
    StepWindow window_;
    std::vector<StepDataPtr> steps_;
    // Filename timestamp of the last export (serialized on the export thread); keeps names monotonic
    // when two exports land in the same millisecond or the clock regresses.
    std::uint64_t lastStamp_{0};
    std::deque<std::filesystem::path> traceFiles_;
};
}  // namespace msmonitor::process
