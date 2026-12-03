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

#include "PrometheusRemoteWrite.h"
#include "StepMetricExporter.h"

namespace msmonitor::process
{
class StepMetricReporter final : public MetricExporter
{
   public:
    StepMetricReporter(std::string job, std::string run, std::string url, std::string token, std::string caFile);
    void ExportGroups(std::int64_t rank, const GroupSnapshot &groups) override;
    void ExportStep(const StepDataOutput &step) override;

   private:
    void AppendStep(const StepMetricData &step);
    void AppendSummary(const StepSummary &summary);

    std::string job_;
    std::string run_;
    PrometheusRemoteWrite transport_;
    std::vector<MetricSample> samples_;
    std::int64_t sampleTimestampMs_{-1};
    StepMetricExporter exporter_;
};
}  // namespace msmonitor::process
