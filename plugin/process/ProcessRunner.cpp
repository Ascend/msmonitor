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
#include "ProcessRunner.h"

#include <glog/logging.h>

#include <algorithm>
#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <fstream>
#include <map>
#include <memory>
#include <mutex>
#include <set>
#include <string>
#include <system_error>
#include <thread>
#include <utility>

#include "JsonRecord.h"
#include "ProcessHeartbeat.h"
#include "ProcessRunnerDetail.h"
#include "ProcessTimeUtil.h"
#include "Processor.h"
#include "StepDataAnalyser.h"
#include "metric/StepMetricExporter.h"
#include "metric/StepMetricReporter.h"
#include "trace/StepTraceExporter.h"

namespace msmonitor::process_runner
{
namespace
{

using detail::ParseRankFileName;
using process::NowStampMilliseconds;
using process::Options;
using process::Processor;
using RankFile = detail::RankFile;

class DisabledMetrics final : public process::MetricExporter
{
    void ExportStep(const process::StepDataOutput &) override {}
};

class DisabledTrace final : public process::TraceExporter
{
    void WriteStep(process::StepDataPtr) override {}
};

// Widen the scan interval when directory traversal slows down noticeably, to avoid saturating NFS;
// has no effect on local disks.
constexpr std::chrono::milliseconds MAX_SCAN_INTERVAL{60000};

// Grace period for keeping workers when the directory disappears during a run; covers transient glitches
// such as NFS unmount/remount. Only reclaim workers as if the directory were empty after the grace period
// expires.
constexpr std::chrono::seconds MISSING_INPUT_DIR_GRACE{60};

// One pipeline and one thread per rank: tasks are long-lived with a fixed count, so there is no
// second-level pooling within the process.
class RankWorker
{
   public:
    RankWorker(const RunnerConfig &config, const RankFile &rankFile, std::atomic<bool> &firstStepComplete)
        : rank_(rankFile.rank), processId_(rankFile.processId)
    {
        VLOG(1) << "rank worker init: rank=" << rank_ << " pid=" << processId_
                << " input_dir=" << config.inputDir.string() << " job_id=" << config.jobId
                << " trace=" << config.enableTrace << " metric=" << config.enableMetric;

        Options options;
        options.inputDir = config.inputDir;
        options.rank = rank_;
        options.processId = processId_;
        options.pollInterval = config.pollInterval;
        options.emptyPollGrace = config.jsonlDumpInterval + config.pollInterval;
        options.queueCapacity = config.queueCapacity;
        options.enableMetric = config.enableMetric;
        options.recursiveInput = false;
        options.onLiveStep = [&firstStepComplete](const process::StepDataOutput &) { firstStepComplete.store(true); };
        analyser_ = std::make_unique<process::StepDataAnalyser>(
            options, [this](const process::JsonRecord &record) { ReadGroups(record); });
        if (config.enableMetric && config.writeMetric)
        {
            metricExporter_ = std::make_unique<process::LocalMetricExporter>(config.jobId, config.metricStepsPerFile,
                                                                             config.writeMetric);
        }
        else if (config.enableMetric)
        {
            metricExporter_ = std::make_unique<process::StepMetricReporter>(config.jobId, config.remoteWriteUrl,
                                                                            config.token, config.caFile);
        }
        else
        {
            metricExporter_ = std::make_unique<DisabledMetrics>();
        }
        const bool traceReady = !config.prepareOutput || config.prepareOutput(rank_, processId_);
        traceUnavailable_ = config.enableTrace && !traceReady;
        if (config.enableTrace && traceReady)
        {
            process::TraceOptions traceOptions;
            traceOptions.outputDir = config.traceDir;
            traceOptions.writeTrace = config.writeTrace;
            traceOptions.keepFiles = static_cast<std::size_t>(config.traceKeepFiles);
            traceOptions.stepsPerFile = std::max(1, config.traceStepsPerFile);
            traceExporter_ = std::make_unique<process::StepTraceExporter>(std::move(traceOptions));
        }
        else
        {
            traceExporter_ = std::make_unique<DisabledTrace>();
        }
        processor_ = std::make_unique<Processor>(std::move(options), *analyser_, *metricExporter_, *traceExporter_);
    }

    ~RankWorker()
    {
        if (thread_.joinable())
        {
            processor_->RequestStop();
            thread_.join();
        }
    }

    RankWorker(const RankWorker &) = delete;
    RankWorker &operator=(const RankWorker &) = delete;
    RankWorker(RankWorker &&) = delete;
    RankWorker &operator=(RankWorker &&) = delete;

    std::uint64_t ProcessId() const { return processId_; }
    bool RequestAndCheckFlush(std::uint64_t generation)
    {
        if (requestedFlush_ != generation)
        {
            processor_->RequestOutputFlush(generation);
            requestedFlush_ = generation;
        }
        return processor_->FlushComplete(generation);
    }

    bool IncompleteTail() const { return processor_->IncompleteTail(); }
    bool TraceFailed() const { return traceUnavailable_ || processor_->TraceFailed(); }

    bool IsRunning() const { return running_.load(); }

    void Start()
    {
        running_.store(true);
        thread_ = std::thread(
            [this]()
            {
                try
                {
                    processor_->Run();
                }
                catch (const std::exception &e)
                {
                    LOG(ERROR) << "rank=" << rank_ << " processor exited: " << e.what();
                }
                catch (...)
                {
                    LOG(ERROR) << "rank=" << rank_ << " processor exited with unknown error";
                }
                running_.store(false);
            });
    }

   private:
    void ReadGroups(const process::JsonRecord &record)
    {
        if (rank_ < 0 || !yyjson_equals_str(record.Get("kind"), process::ProcessConstants::ParallelGroupInfoKind))
        {
            return;
        }
        const auto *value = record.Get("value");
        const auto *timestamp = record.Get("timestamp_ns");
        if (!yyjson_is_str(value) || (timestamp && !yyjson_is_uint(timestamp)))
        {
            return;
        }
        const auto doc = process::JsonRecord::Parse({yyjson_get_str(value), yyjson_get_len(value)});
        const auto *groups = yyjson_doc_get_root(doc.get());
        if (yyjson_obj_size(groups) == 0)
        {
            return;
        }
        process::GroupSnapshot snapshot{};
        // Stop records have no capture timestamp. Use the observation time for their membership sample.
        snapshot.timestampMs = timestamp ? static_cast<std::int64_t>(yyjson_get_uint(timestamp) / 1000000)
                                         : std::chrono::duration_cast<std::chrono::milliseconds>(
                                               std::chrono::system_clock::now().time_since_epoch())
                                               .count();
        auto entries = yyjson_obj_iter_with(groups);
        while (auto *id = yyjson_obj_iter_next(&entries))
        {
            const auto *group = yyjson_obj_iter_get_val(id);
            const auto *name = yyjson_obj_get(group, "group_name");
            const auto *ranks = yyjson_obj_get(group, "global_ranks");
            if (!yyjson_is_str(name) || yyjson_get_len(name) == 0 || !yyjson_is_arr(ranks))
            {
                continue;
            }
            auto members = yyjson_arr_iter_with(ranks);
            while (const auto *member = yyjson_arr_iter_next(&members))
            {
                if (yyjson_is_uint(member) && yyjson_get_uint(member) == static_cast<std::uint64_t>(rank_))
                {
                    const std::string key(yyjson_get_str(id), yyjson_get_len(id));
                    snapshot.names[key].assign(yyjson_get_str(name), yyjson_get_len(name));
                    break;
                }
            }
        }
        if (snapshot.names.empty() || snapshot.timestampMs <= 0 || snapshot.names == knownGroups_)
        {
            return;
        }
        LOG(INFO) << "Process received communication groups, rank: " << rank_;
        knownGroups_ = snapshot.names;
        processor_->PublishGroups(std::move(snapshot));
    }

    std::int64_t rank_;
    std::uint64_t processId_;
    std::uint64_t requestedFlush_{0};
    bool traceUnavailable_{false};
    std::map<std::string, std::string> knownGroups_;
    // stage must be declared before processor_: Processor only holds references to them.
    std::unique_ptr<process::StepDataAnalyser> analyser_;
    std::unique_ptr<process::MetricExporter> metricExporter_;
    std::unique_ptr<process::TraceExporter> traceExporter_;
    std::unique_ptr<Processor> processor_;
    std::atomic<bool> running_{false};
    std::thread thread_;
};

class RankSupervisor
{
   public:
    explicit RankSupervisor(RunnerConfig config) : config_(std::move(config))
    {
        if (config_.ReportsMetrics())
        {
            heartbeat_ = std::make_unique<ProcessHeartbeat>(config_);
        }
    }

    bool PollGroupRequest()
    {
        if (groupRequestIssued_ || !firstStepComplete_.load())
        {
            return false;
        }
        groupRequestIssued_ = true;
        return true;
    }

    void RequestOutputFlush()
    {
        {
            std::lock_guard<std::mutex> lock(waitMutex_);
            flushResult_.clear();
            ++flushGeneration_;
        }
        waitCv_.notify_all();
    }

    std::string PollOutputFlush()
    {
        std::lock_guard<std::mutex> lock(waitMutex_);
        return flushResult_;
    }

    ~RankSupervisor() { Stop(); }
    RankSupervisor(const RankSupervisor &) = delete;
    RankSupervisor &operator=(const RankSupervisor &) = delete;
    RankSupervisor(RankSupervisor &&) = delete;
    RankSupervisor &operator=(RankSupervisor &&) = delete;

    void Start()
    {
        supervisor_ = std::thread([this]() { Run(); });
    }

    void Stop()
    {
        if (stopped_.exchange(true))
        {
            return;
        }
        // Wake the waiting scan thread to avoid waiting up to a full scan period to exit
        waitCv_.notify_all();
        if (supervisor_.joinable())
        {
            supervisor_.join();
        }
        workers_.clear();  // RankWorker stops and joins its thread on destruction.
        heartbeat_.reset();
    }

   private:
    void Run()
    {
        auto interval = config_.scanInterval;
        while (true)
        {
            // A short collection may first create its JSONL while the supervisor is asleep.
            const bool finalScan = stopped_.load();
            const auto begin = std::chrono::steady_clock::now();
            try
            {
                Reconcile();
            }
            catch (const std::exception &e)
            {
                // A single rank failing to build its pipeline must not crash the supervisor thread
                // (otherwise std::terminate)
                LOG(ERROR) << "reconcile failed: " << e.what();
            }
            catch (...)
            {
                LOG(ERROR) << "reconcile failed with unknown error";
            }
            if (finalScan)
            {
                break;
            }
            const auto cost =
                std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now() - begin);
            if (cost > config_.scanInterval / 2)
            {
                LOG(WARNING) << "scan slow: " << cost.count() << "ms, ranks=" << workers_.size()
                             << ", input_dir=" << config_.inputDir.string();
            }
            VLOG(1) << "scan cost=" << cost.count() << "ms, ranks=" << workers_.size();

            // When scan time grows, widen the interval to 10x the cost, keeping traversal overhead around 10%;
            // see MAX_SCAN_INTERVAL for the cap.
            interval = std::clamp(std::max(config_.scanInterval, cost * 10), config_.scanInterval, MAX_SCAN_INTERVAL);
            std::unique_lock<std::mutex> lock(waitMutex_);
            waitCv_.wait_for(lock, interval, [this] { return stopped_.load() || flushGeneration_ != scannedFlush_; });
        }
    }

    // The directory may not exist yet: warn only once before startup and keep waiting for the training side
    // to write. Returning false means this scan pass is incomplete; the caller should skip additions/removals
    // to avoid misjudging a rank as gone.
    bool Scan(std::map<std::int64_t, RankFile> &latestFiles)
    {
        latestFiles.clear();
        std::error_code ec;
        const bool dirExists = std::filesystem::exists(config_.inputDir, ec);
        if (ec)
        {
            // Errors such as permission issues or NFS glitches must not be treated as "directory empty",
            // or all workers would be reclaimed
            LOG(WARNING) << "scan failed: " << ec.message();
            return false;
        }
        if (!dirExists)
        {
            if (!warnedMissingInputDir_)
            {
                LOG(WARNING) << "input_dir not found: " << config_.inputDir.string();
                warnedMissingInputDir_ = true;
            }
            // Before startup the directory is not created yet: there are no workers to reclaim, so keep
            // an empty result
            if (!inputDirSeen_)
            {
                return true;
            }
            // The directory disappearing during a run is usually an NFS glitch/unmount: within the grace
            // period treat it as "incomplete traversal" and keep workers, to avoid rebuilding the pipeline
            // after recovery and re-reading history from offset 0, which would duplicate metrics.
            const auto now = std::chrono::steady_clock::now();
            if (!inputDirMissing_)
            {
                inputDirMissing_ = true;
                inputDirMissingSince_ = now;
                LOG(WARNING) << "input_dir disappeared, keep workers for up to " << MISSING_INPUT_DIR_GRACE.count()
                             << "s";
            }
            if (now - inputDirMissingSince_ < MISSING_INPUT_DIR_GRACE)
            {
                return false;
            }
            // Beyond the grace period, treat the artifact directory as cleaned up: reclaim workers once
            // and return to waiting for the directory to appear
            LOG(WARNING) << "input_dir missing beyond grace period, release workers";
            inputDirMissing_ = false;
            inputDirSeen_ = false;
            return true;
        }
        if (warnedMissingInputDir_)
        {
            LOG(INFO) << "input_dir found again: " << config_.inputDir.string();
        }
        inputDirMissing_ = false;
        inputDirSeen_ = true;
        warnedMissingInputDir_ = false;

        // Dumped files are flat under input_dir, not recursive. Traversal only reads directory entries and
        // parses filenames, without accessing metadata; more historical files only add string-parsing
        // overhead, not system calls.
        std::filesystem::directory_iterator it(config_.inputDir, ec);
        const std::filesystem::directory_iterator end;
        if (ec)
        {
            LOG(WARNING) << "scan failed: " << ec.message();
            return false;
        }
        for (; it != end; it.increment(ec))
        {
            RankFile rankFile;
            if (!ParseRankFileName(it->path(), rankFile))
            {
                continue;
            }
            // Files stamped no later than startupStamp_ predate this run: skip them instead of replaying history.
            // Files whose timestamp failed to parse are not filtered here.
            if (!ShouldReplayFile(rankFile, startupStamp_))
            {
                continue;
            }
            auto found = latestFiles.find(rankFile.rank);
            if (found == latestFiles.end() || rankFile.timestamp > found->second.timestamp)
            {
                latestFiles[rankFile.rank] = rankFile;
            }
        }
        // increment(ec) sets the iterator to end on error. Never acknowledge a partial scan.
        if (ec)
        {
            LOG(WARNING) << "scan incomplete: " << ec.message();
            return false;
        }

        // Only the winning file per rank is type-checked once; other entries no longer access the filesystem.
        for (auto it = latestFiles.begin(); it != latestFiles.end();)
        {
            std::error_code fileEc;
            if (!std::filesystem::is_regular_file(it->second.path, fileEc))
            {
                if (fileEc)
                {
                    LOG(WARNING) << "cannot inspect rank=" << it->first << " input: " << fileEc.message();
                    return false;
                }
                VLOG(1) << "skip non-regular file: " << it->second.path.string();
                it = latestFiles.erase(it);
                continue;
            }
            ++it;
        }
        return true;
    }

    // Create a worker for a new rank, rebuild when pid changes, reclaim when the file disappears.
    void Reconcile()
    {
        // Include ranks whose JSONL was already on disk when collect stop was requested.
        const auto flushGeneration = flushGeneration_.load();
        scannedFlush_ = flushGeneration;
        std::map<std::int64_t, RankFile> latestFiles;
        if (!Scan(latestFiles))
        {
            // When traversal is incomplete, keep existing workers and wait for the next scan result
            return;
        }
        TrackObservedRanks(latestFiles);
        for (const auto &[rank, file] : latestFiles)
        {
            auto found = workers_.find(rank);
            if (found != workers_.end())
            {
                // Restarting a worker for the same process would replay exports without a checkpoint.
                if (found->second->ProcessId() == file.processId)
                {
                    continue;
                }
                workers_.erase(found);
            }
            try
            {
                auto worker = std::make_unique<RankWorker>(config_, file, firstStepComplete_);
                worker->Start();
                workers_.emplace(rank, std::move(worker));
            }
            catch (const std::exception &e)
            {
                // Retry this rank on the next scan without skipping other ranks or their flush requests.
                LOG(ERROR) << "rank=" << rank << " worker startup failed: " << e.what();
            }
        }

        ProcessHeartbeat::RankFiles sources;
        for (auto it = workers_.begin(); it != workers_.end();)
        {
            const auto file = latestFiles.find(it->first);
            if (file == latestFiles.end())
            {
                LOG(INFO) << "rank=" << it->first << " worker released, input file no longer present";
                it = workers_.erase(it);
                continue;
            }
            if (heartbeat_ && it->second->IsRunning())
            {
                sources.emplace(it->first, file->second.path);
            }
            ++it;
        }
        if (heartbeat_)
        {
            heartbeat_->Update(std::move(sources));
        }
        if (flushGeneration != completedFlush_)
        {
            CheckOutputFlush(flushGeneration, latestFiles);
        }
    }

    // Only the supervisor reads workers_. Python polls the result without waiting under the GIL.
    void CheckOutputFlush(std::uint64_t generation, const std::map<std::int64_t, RankFile> &files)
    {
        bool pending = false;
        std::string result = "ok";
        for (const auto &[rank, file] : files)
        {
            auto it = workers_.find(rank);
            if (it == workers_.end() || !it->second->IsRunning())
            {
                result = "processor failed for rank " + std::to_string(rank);
            }
            else if (!it->second->RequestAndCheckFlush(generation))
            {
                pending = true;
            }
            else if (it->second->IncompleteTail())
            {
                result = "incomplete JSONL tail for rank " + std::to_string(rank);
            }
            else if (it->second->TraceFailed())
            {
                result = "Trace export failed for rank " + std::to_string(rank);
            }
        }
        if (pending)
        {
            return;
        }
        std::lock_guard<std::mutex> lock(waitMutex_);
        if (generation == flushGeneration_)
        {
            flushResult_ = std::move(result);
            completedFlush_ = generation;
        }
    }

    // Pre-startup files were already filtered out by the scan; every entry here is JSONL written by this run,
    // so its rank joins the observed set.
    void TrackObservedRanks(const std::map<std::int64_t, RankFile> &latestFiles)
    {
        for (const auto &entry : latestFiles)
        {
            observedRanks_.insert(entry.first);
        }
        // Log only when the count changes; a 1s coalescing window avoids bursts when adjacent ranks show up together.
        if (observedRanks_.size() != reportedObserved_ &&
            std::chrono::steady_clock::now() - lastObservedLog_ > std::chrono::seconds{1})
        {
            reportedObserved_ = observedRanks_.size();
            lastObservedLog_ = std::chrono::steady_clock::now();
            LOG(INFO) << "observed_ranks=" << observedRanks_.size();
        }
    }

    std::atomic<bool> firstStepComplete_{false};
    bool groupRequestIssued_{false};  // PollGroupRequest is serialized by g_runnerMutex.
    std::atomic<std::uint64_t> flushGeneration_{0};
    std::uint64_t scannedFlush_{0};
    std::uint64_t completedFlush_{0};
    std::string flushResult_;
    RunnerConfig config_;
    std::unique_ptr<ProcessHeartbeat> heartbeat_;
    std::atomic<bool> stopped_{false};
    bool warnedMissingInputDir_{false};
    // Once the directory has appeared, disappearance during a run is treated as a glitch first; workers are
    // reclaimed only after the grace period
    bool inputDirSeen_{false};
    bool inputDirMissing_{false};
    std::chrono::steady_clock::time_point inputDirMissingSince_{};
    // Wait for the scan interval using a condition variable; Stop wakes it immediately, with no busy polling
    std::mutex waitMutex_;
    std::condition_variable waitCv_;
    std::thread supervisor_;
    std::map<std::int64_t, std::unique_ptr<RankWorker>> workers_;

    // Filename timestamp of the processor startup moment (same format as RotateLogger);
    // JSONL stamped no later than this predates the run, so the scan skips it and it never joins observed_ranks.
    std::uint64_t startupStamp_{NowStampMilliseconds()};
    std::set<std::int64_t> observedRanks_;
    std::size_t reportedObserved_{0};
    std::chrono::steady_clock::time_point lastObservedLog_{};
};

std::mutex g_runnerMutex;
std::unique_ptr<RankSupervisor> g_supervisor;
}  // namespace

bool Start(const RunnerConfig &config)
{
    std::lock_guard<std::mutex> lock(g_runnerMutex);
    if (g_supervisor)
    {
        LOG(WARNING) << "process runner already started";
        return false;
    }
    if (config.writeMetric && config.metricStepsPerFile <= 0)
    {
        throw std::invalid_argument("metric steps per file must be positive");
    }
    if (config.traceStepsPerFile < 0 || config.traceKeepFiles < 0)
    {
        throw std::invalid_argument("trace step count and retention must be non-negative");
    }
    LOG(INFO) << "process runner start: input_dir=" << config.inputDir.string()
              << " scan_interval_ms=" << config.scanInterval.count()
              << " poll_interval_ms=" << config.pollInterval.count() << " queue_capacity=" << config.queueCapacity
              << " trace_steps_per_file=" << config.traceStepsPerFile << " trace_keep_files=" << config.traceKeepFiles;
    auto resolved = config;
    if (resolved.ReportsMetrics() && !resolved.tokenFile.empty())
    {
        std::ifstream tokenFile(resolved.tokenFile);
        if (!(tokenFile >> resolved.token))
        {
            throw std::invalid_argument("could not read Remote Write token file");
        }
    }
    g_supervisor = std::make_unique<RankSupervisor>(std::move(resolved));
    g_supervisor->Start();
    return true;
}

bool PollGroupRequest()
{
    std::lock_guard<std::mutex> lock(g_runnerMutex);
    return g_supervisor && g_supervisor->PollGroupRequest();
}

void RequestOutputFlush()
{
    std::lock_guard<std::mutex> lock(g_runnerMutex);
    if (g_supervisor)
    {
        g_supervisor->RequestOutputFlush();
    }
}

std::string PollOutputFlush()
{
    std::lock_guard<std::mutex> lock(g_runnerMutex);
    return g_supervisor ? g_supervisor->PollOutputFlush() : "processor is not running";
}

void Stop()
{
    std::unique_ptr<RankSupervisor> supervisor;
    {
        std::lock_guard<std::mutex> lock(g_runnerMutex);
        supervisor = std::move(g_supervisor);
    }
    if (supervisor)
    {
        supervisor->Stop();
        LOG(INFO) << "process runner stopped";
    }
}
}  // namespace msmonitor::process_runner
