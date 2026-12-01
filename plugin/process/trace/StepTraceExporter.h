// Copyright (c) 2026 Huawei Technologies Co.,Ltd.
// Licensed under Mulan PSL v2. See the repository license.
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
