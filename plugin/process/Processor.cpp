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
#include "Processor.h"

#include <glog/logging.h>

#include <atomic>
#include <condition_variable>
#include <exception>
#include <mutex>
#include <stdexcept>
#include <thread>
#include <utility>

#include "JsonlReader.h"
#include "StepQueue.h"

namespace msmonitor::process
{

struct Processor::Impl
{
    Impl(Options config, StepAnalyser &analyser, MetricExporter &metricExporter, TraceExporter &traceExporter)
        : options_(std::move(config)),
          reader_(options_),
          analyser_(analyser),
          metricExporter_(metricExporter),
          traceExporter_(traceExporter),
          metricQueue_(options_.queueCapacity),
          traceQueue_(options_.queueCapacity)
    {
    }

    // Start concurrent consumers, process input, then drain queues and join both workers.
    void Run()
    {
        if (used_.exchange(true))
        {
            throw std::logic_error("Processor is single-use");
        }
        LOG(INFO) << "Process started, rank: " << options_.rank << ", input: " << options_.inputDir.string();
        try
        {
            metricThread_ =
                StartExportWorker("metric export", metricQueue_, [this] { metricExporter_.Flush(options_.rank); });
            traceThread_ = StartExportWorker("trace export", traceQueue_, [this] { traceExporter_.Flush(); });
            ReadJsonlAndPublishSteps();
        }
        catch (...)
        {
            Fail("JSONL pipeline/startup", std::current_exception());
        }
        DrainAndJoinWorkers();
        if (failure_)
        {
            std::rethrow_exception(failure_);
        }
        LOG(INFO) << "Process finished, rank: " << options_.rank;
    }

    void PublishGroups(GroupSnapshot groups)
    {
        traceQueue_.Push([this, groups] { traceExporter_.UpdateGroups(groups); });
        metricQueue_.Push([this, groups = std::move(groups)] { metricExporter_.ExportGroups(options_.rank, groups); });
    }

    void RequestOutputFlush(std::uint64_t generation)
    {
        {
            std::lock_guard<std::mutex> lock(waitMutex_);
            flushRequested_ = generation;
        }
        wake_.notify_all();
    }

    bool FlushComplete(std::uint64_t generation) const
    {
        return metricFlushed_ >= generation && (traceFlushed_ >= generation || traceFailed_);
    }

    bool IncompleteTail() const { return incompleteTail_; }
    bool TraceFailed() const { return traceFailed_; }

    // Change scheduling state without accessing stage objects from another thread.
    void RequestStop()
    {
        {
            // Synchronise with the wait predicate so a stop cannot miss a sleeping reader.
            std::lock_guard<std::mutex> lock(waitMutex_);
            stop_ = true;
        }
        wake_.notify_all();
    }

   private:
    // Each consumer owns its queue and exporter.
    template <typename FinishExport>
    std::thread StartExportWorker(const char *stage, StepQueue &queue, FinishExport finish)
    {
        return std::thread(
            [this, stage, &queue, finish]
            {
                try
                {
                    while (auto task = queue.Pop())
                    {
                        task();
                    }
                    finish();
                }
                catch (...)
                {
                    if (&queue == &traceQueue_ && options_.enableMetric)
                    {
                        queue.Cancel();
                        traceExporter_.Discard();
                        traceFailed_ = true;
                        LogFailure("Trace disabled, metrics continue", stage, std::current_exception());
                        return;
                    }
                    Fail(stage, std::current_exception());
                }
            });
    }

    void ReadJsonlAndPublishSteps()
    {
        const EmitStepData publish = [this](StepDataPtr step) { EnqueueStepForExport(std::move(step)); };
        bool firstRecordLogged = false;
        std::uint64_t pendingFlush = 0;
        const auto analyseLine = [&](const JsonlLine &line)
        {
            if (!firstRecordLogged)
            {
                firstRecordLogged = true;
                LOG(INFO) << "Process first JSONL record, rank: " << options_.rank
                          << ", pid: " << (options_.processId ? std::to_string(*options_.processId) : "-")
                          << ", file: " << line.file.string() << ", line: " << line.lineNumber;
            }
            try
            {
                if (analyser_.ProcessLine(line))
                {
                    analyser_.Finish(true, publish);
                    EnqueueOutputFlush();
                }
            }
            catch (const std::exception &e)
            {
                throw std::runtime_error(line.file.string() + ":" + std::to_string(line.lineNumber) + ": " + e.what());
            }
        };
        while (!stop_.load())
        {
            const auto nextPoll = std::chrono::steady_clock::now() + options_.pollInterval;
            if (const auto requested = flushRequested_.exchange(0))
            {
                pendingFlush = requested;
            }
            const auto batch = reader_.Poll(analyseLine, pendingFlush != 0);
            // A stop retry must report the same corruption until the next collection supplies new input.
            if (batch.incompleteTail || batch.hasData)
            {
                incompleteTail_ = batch.incompleteTail;
            }
            if (batch.incompleteTail)
            {
                analyser_.Finish(false, publish);
            }
            analyser_.EndBatch(batch, publish);
            // Without a footer the analyser still enforces its normal quiet period.
            if (pendingFlush && !batch.hasPartialLine && !analyser_.HasPendingSteps())
            {
                EnqueueOutputFlush(pendingFlush);
                pendingFlush = 0;
            }
            // Pace polls even when new data was read.
            if (std::chrono::steady_clock::now() > nextPoll)
            {
                LOG(WARNING) << "Process read/analysis batch exceeded poll interval, rank: " << options_.rank
                             << ", poll interval ms: " << options_.pollInterval.count();
            }
            std::unique_lock<std::mutex> lock(waitMutex_);
            wake_.wait_until(lock, nextPoll, [this] { return stop_.load() || flushRequested_.load(); });
        }
        // A writer may have appended complete lines while the reader was asleep.
        if (std::filesystem::is_directory(options_.inputDir))
        {
            reader_.Poll(analyseLine);
        }
        reader_.WarnPartialLines();
        analyser_.Finish(false, publish);
    }

    void EnqueueStepForExport(StepDataPtr step)
    {
        if (!step)
        {
            throw std::invalid_argument("step analyser published a null step");
        }
        // Share immutable results. Either slow consumer applies backpressure without silently dropping steps.
        if (options_.onLiveStep && step->completion == StepCompletion::QuietBatch)
        {
            options_.onLiveStep(*step);
        }
        if (!metricQueue_.Push([this, step] { metricExporter_.ExportStep(*step); }))
        {
            throw std::runtime_error("consumer queue closed");
        }
        // A failed trace worker closes only its own queue when metrics are enabled.
        traceQueue_.Push([this, step] { traceExporter_.WriteStep(step); });
    }

    void EnqueueOutputFlush(std::uint64_t generation = 0)
    {
        // A queued flush is not an acknowledgement. Publish progress only after the writer returns.
        metricQueue_.Push(
            [this, generation]
            {
                metricExporter_.Flush(options_.rank);
                if (generation)
                {
                    metricFlushed_ = generation;
                }
            });
        traceQueue_.Push(
            [this, generation]
            {
                traceExporter_.Flush();
                if (generation)
                {
                    traceFlushed_ = generation;
                }
            });
    }

    // Shared by normal shutdown and failure handling; closing a queue is idempotent.
    void CloseQueues()
    {
        metricQueue_.Close();
        traceQueue_.Close();
    }

    void DrainAndJoinWorkers()
    {
        CloseQueues();
        if (metricThread_.joinable())
        {
            metricThread_.join();
        }
        if (traceThread_.joinable())
        {
            traceThread_.join();
        }
    }

    // Keep the first error, unblock producers, then rethrow after joining. Branches have no atomic rollback.
    void Fail(const char *stage, std::exception_ptr error)
    {
        {
            std::lock_guard<std::mutex> lock(errorMutex_);
            if (failure_)
            {
                return;
            }
            failure_ = error;
        }
        CloseQueues();
        RequestStop();
        LogFailure("Process failed", stage, error);
    }

    void LogFailure(const char *message, const char *stage, const std::exception_ptr &error) const
    {
        try
        {
            std::rethrow_exception(error);
        }
        catch (const std::exception &e)
        {
            LOG(ERROR) << message << ", rank: " << options_.rank << ", stage: " << stage << ": " << e.what();
        }
        catch (...)
        {
            LOG(ERROR) << message << ", rank: " << options_.rank << ", stage: " << stage << ": unknown exception";
        }
    }

    // Own the reader and configuration; the caller owns the three processing stages.
    Options options_;
    JsonlReader reader_;
    StepAnalyser &analyser_;
    MetricExporter &metricExporter_;
    TraceExporter &traceExporter_;

    // Independent bounded queues and consumers share immutable step results.
    StepQueue metricQueue_;
    StepQueue traceQueue_;
    std::thread metricThread_;
    std::thread traceThread_;

    // Lifecycle and failure state; the first error reaches the caller after all workers exit.
    std::atomic<std::uint64_t> flushRequested_{0};
    std::atomic<std::uint64_t> metricFlushed_{0};
    std::atomic<std::uint64_t> traceFlushed_{0};
    std::atomic<bool> incompleteTail_{false};
    std::atomic<bool> traceFailed_{false};
    std::atomic<bool> stop_{false};
    std::atomic<bool> used_{false};
    std::mutex errorMutex_;
    std::mutex waitMutex_;
    std::condition_variable wake_;
    std::exception_ptr failure_;
};

Processor::Processor(Options options, StepAnalyser &analyser, MetricExporter &metricExporter,
                     TraceExporter &traceExporter)
{
    if (options.rank < ProcessConstants::Unranked ||
        (options.rank == ProcessConstants::Unranked && !options.processId) || analyser.Rank() != options.rank ||
        !options.queueCapacity || !options.readChunkBytes || !options.maxLineBytes ||
        options.pollInterval.count() <= 0 || !std::filesystem::is_directory(options.inputDir))
    {
        throw std::invalid_argument("invalid processor options/input directory");
    }
    impl_ = std::make_unique<Impl>(std::move(options), analyser, metricExporter, traceExporter);
}

Processor::~Processor() = default;

void Processor::PublishGroups(GroupSnapshot groups) { impl_->PublishGroups(std::move(groups)); }

void Processor::Run() { impl_->Run(); }

void Processor::RequestOutputFlush(std::uint64_t generation) { impl_->RequestOutputFlush(generation); }
bool Processor::FlushComplete(std::uint64_t generation) const { return impl_->FlushComplete(generation); }
bool Processor::IncompleteTail() const { return impl_->IncompleteTail(); }
bool Processor::TraceFailed() const { return impl_->TraceFailed(); }

void Processor::RequestStop() { impl_->RequestStop(); }
}  // namespace msmonitor::process
