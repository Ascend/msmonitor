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

namespace msmonitor::process
{
// One instance per rank, used exclusively by the existing metric worker.
class StepMetricExporter final : public MetricExporter
{
   public:
    StepMetricExporter(MetricOptions options, StepMetricSink stepSink, StepSummarySink summarySink);
    void ExportStep(const StepDataOutput &step) override;

   private:
    StepMetricData CollectStepMetrics(const StepDataOutput &step) const;
    StepSummary BuildStepSummary(StepMetricData step) const;

    MetricOptions options_;
    StepMetricSink stepSink_;
    StepSummarySink summarySink_;
};
}  // namespace msmonitor::process
