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

#include "MetricTypes.h"
#include "ProcessStages.h"
#include "StepWindow.h"

namespace msmonitor::process
{
// One instance per rank, used exclusively by the existing metric worker.
class StepMetricExporter final : public MetricExporter
{
   public:
    StepMetricExporter(MetricOptions options, StepMetricSink stepSink, StepSummarySink summarySink);
    void ExportStep(const StepDataOutput &step) override;

   private:
    MetricOptions options_;
    StepMetricSink stepSink_;
    StepSummarySink summarySink_;
};

// A rank's metric worker accumulates JSONL in memory until a file is ready.
class LocalMetricExporter final : public MetricExporter
{
   public:
    LocalMetricExporter(std::string job, int stepsPerFile, MetricSink write);
    void ExportGroups(std::int64_t rank, const GroupSnapshot &groups) override;
    void ExportStep(const StepDataOutput &step) override;
    void Flush(std::int64_t rank) override;

   private:
    void WriteWindow(std::int64_t rank, std::uint64_t lastStep);

    std::string job_;
    int stepsPerFile_;
    MetricSink write_;
    GroupSnapshot groups_;
    std::string jsonl_;
    StepWindow window_;
    std::uint64_t lastStep_{0};
};
}  // namespace msmonitor::process
