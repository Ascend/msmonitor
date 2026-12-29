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

#include "ProcessStages.h"

namespace msmonitor::process
{

// One rank-local pipeline per instance. A daemon may run multiple instances concurrently,
// each with distinct analyser and exporter objects.
// The caller owns all stages and joins Run before destroying this object. No cross-rank barrier.
class Processor
{
    // Architecture (all state and workers belong to Options.rank):
    //
    // Every 1 s: snapshot JSONL sizes -> read all visible appends in bounded chunks
    //                                      |
    //                                StepAnalyser
    //                      ProcessLine -> EndBatch -> Finish
    //                                      |
    //                           immutable StepDataOutput
    //                             +---------+--------+
    //                       metric queue          trace queue
    //                            |                    |
    //                      MetricExporter        TraceExporter
    //                      (own worker)          (own worker)
    //
    // Rank-local backpressure never waits for another rank's queue.

   public:
    Processor(Options options, StepAnalyser &analyser, MetricExporter &metricExporter, TraceExporter &traceExporter);
    ~Processor();
    Processor(const Processor &) = delete;
    Processor &operator=(const Processor &) = delete;

    // Blocking and single-use. Poll for new data until RequestStop().
    void Run();
    void PublishGroups(GroupSnapshot groups);
    // Request a fresh read after the producer has stopped, then drain both FIFO queues.
    void RequestOutputFlush(std::uint64_t generation);
    bool FlushComplete(std::uint64_t generation) const;
    bool TraceFailed() const;
    // Only queried after Run() has exited. Do not expose raw exception text to the CLI.
    const char *FailureStage() const;

    // Thread-safe stop request. Normal shutdown drains published steps; stage calls must return in finite time.
    void RequestStop();

   private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};
}  // namespace msmonitor::process
