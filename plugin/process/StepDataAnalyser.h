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
#include <functional>
#include <memory>

#include "ProcessStages.h"

namespace msmonitor::process
{

// One rank-local analyser. Host and device MSTX ranges named "step N" are paired
// within the rank. Each side uses its own interval when available.
class StepDataAnalyser final : public StepAnalyser
{
   public:
    explicit StepDataAnalyser(Options options, std::function<void(const JsonRecord &)> metadataSink = {});
    StepDataAnalyser(Options options, StepMarkerDecoder decodeStep,
                     std::function<void(const JsonRecord &)> metadataSink = {});
    ~StepDataAnalyser() override;
    StepDataAnalyser(const StepDataAnalyser &) = delete;
    StepDataAnalyser &operator=(const StepDataAnalyser &) = delete;

    // A large snapshot may need to release older steps before the next poll.
    bool ProcessLine(const JsonlLine &line, const EmitStepData &emit) override;
    // A step needs a later, nonempty, partial-free batch with no intersecting event.
    // Records arriving after publication are logged and skipped if they cannot enter a pending step.
    void EndBatch(const ReadBatch &batch, const EmitStepData &emit) override;
    bool HasPendingSteps() const override;
    // Only a completed collection or a fully read offline input may use inputComplete=true.
    void Finish(bool inputComplete, const EmitStepData &emit) override;
    std::int64_t Rank() const override;

   private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};
}  // namespace msmonitor::process
