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

#include "ProcessTypes.h"

namespace msmonitor::process
{

// Receives raw JSONL in read order and emits completed steps through the callback.
class StepAnalyser
{
   public:
    virtual ~StepAnalyser() = default;
    virtual std::int64_t Rank() const = 0;
    // The line reference is valid only during this call.
    virtual void ProcessLine(const JsonlLine &line) = 0;
    virtual void EndBatch(const ReadBatch &batch, const EmitStepData &emit) = 0;
    // Largest observed step still awaiting publication, if the analyser buffers steps.
    virtual std::optional<std::uint64_t> LastPendingStepId() const { return std::nullopt; }
    virtual void Finish(bool inputComplete, const EmitStepData &emit) = 0;
};

// Use a distinct exporter instance for each rank-local Processor.
// Metric-worker-only export: calculate metrics from shared intervals, build and report step summaries.
class MetricExporter
{
   public:
    virtual ~MetricExporter() = default;
    virtual void Flush(std::int64_t) {}
    virtual void ExportGroups(std::int64_t, const GroupSnapshot &) {}
    virtual void ExportStep(const StepDataOutput &step) = 0;
};

// Use a distinct exporter instance for each rank-local Processor.
// Called by the export worker only. Implementations select Chrome Trace or MindStudio DB.
class TraceExporter
{
   public:
    virtual ~TraceExporter() = default;

    virtual void UpdateGroups(const GroupSnapshot &) {}
    virtual void WriteStep(StepDataPtr step) = 0;
    virtual void Flush() {}
    virtual void Discard() noexcept {}
};
}  // namespace msmonitor::process
