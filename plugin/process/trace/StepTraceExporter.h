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

namespace msmonitor::process
{
enum class TraceFormat
{
    ChromeTrace,
    MindStudioDb
};

struct TraceOptions
{
    // The caller supplies a run root shared by all rank exporters.
    std::filesystem::path outputDir;
    TraceFormat format{TraceFormat::ChromeTrace};
    std::size_t keepFiles{0};
    std::size_t stepsPerFile{1};
};

// One instance per rank's trace worker. Files are closed before publication.
class StepTraceExporter final : public TraceExporter
{
   public:
    explicit StepTraceExporter(TraceOptions options);
    void UpdateGroups(const GroupSnapshot &groups) override { groupNames_ = groups.names; }
    void WriteStep(StepDataPtr step) override;
    void Flush() override;

   private:
    std::map<std::string, std::string> groupNames_;
    TraceOptions options_;
    std::vector<StepDataPtr> steps_;
    std::deque<std::filesystem::path> traceFiles_;
};
}  // namespace msmonitor::process
