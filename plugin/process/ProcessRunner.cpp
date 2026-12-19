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

// 目录遍历明显变慢时放宽扫描间隔，避免持续压满 NFS；本地盘上不会生效。
constexpr std::chrono::milliseconds MAX_SCAN_INTERVAL{60000};

// 运行中目录消失时保留 worker 的宽限期，覆盖 NFS 卸载/重挂等瞬时抖动。
// 超过宽限期仍未恢复才按目录为空回收 worker。
constexpr std::chrono::seconds MISSING_INPUT_DIR_GRACE{60};

// 每个 rank 一条流水线一个线程：任务长驻且数量固定，进程内不再二次池化。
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
            options, [this](const nlohmann::json &record) { ReadGroups(record); });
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
    void ReadGroups(const nlohmann::json &record)
    {
        if (record.at("kind") != "parallel_group_info" || rank_ < 0)
        {
            return;
        }
        const auto value = record.find("value");
        const auto timestamp = record.find("timestamp_ns");
        if (value == record.end() || !value->is_string() ||
            (timestamp != record.end() && !timestamp->is_number_unsigned()))
        {
            return;
        }
        auto groups = nlohmann::json::parse(value->get_ref<const std::string &>(), nullptr, false);
        if (!groups.is_object() || groups.empty())
        {
            return;
        }
        process::GroupSnapshot snapshot{};
        // Stop records have no capture timestamp. Use the observation time for their membership sample.
        snapshot.timestampMs = timestamp == record.end() ? std::chrono::duration_cast<std::chrono::milliseconds>(
                                                               std::chrono::system_clock::now().time_since_epoch())
                                                               .count()
                                                         : timestamp->get<std::uint64_t>() / 1000000;
        for (const auto &[id, group] : groups.items())
        {
            if (!group.is_object() || !group.contains("global_ranks") || !group.at("global_ranks").is_array() ||
                !group.contains("group_name") || !group.at("group_name").is_string() ||
                group.at("group_name").get_ref<const std::string &>().empty())
            {
                continue;
            }
            const auto &members = group.at("global_ranks");
            if (std::find(members.begin(), members.end(), rank_) != members.end())
            {
                snapshot.names[id] = group.value("group_name", "");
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
    // stage 必须先于 processor_ 声明：Processor 只持有它们的引用。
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
        // 唤醒等待中的扫描线程，避免最长等一个扫描周期才能退出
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
                // 单个 rank 建流水线失败不能把 supervisor 线程带崩（否则 std::terminate）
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

            // 扫描耗时增长时按十倍耗时放宽间隔，把遍历占用压在 10% 左右，上限见 MAX_SCAN_INTERVAL。
            interval = std::clamp(std::max(config_.scanInterval, cost * 10), config_.scanInterval, MAX_SCAN_INTERVAL);
            std::unique_lock<std::mutex> lock(waitMutex_);
            waitCv_.wait_for(lock, interval, [this] { return stopped_.load() || flushGeneration_ != scannedFlush_; });
        }
    }

    // 目录可能尚不存在：开跑前只提示一次并继续等待训练侧落盘。
    // 返回 false 表示本轮遍历不完整，调用方应跳过增删，避免误判 rank 消失。
    bool Scan(std::map<std::int64_t, RankFile> &latestFiles)
    {
        latestFiles.clear();
        std::error_code ec;
        const bool dirExists = std::filesystem::exists(config_.inputDir, ec);
        if (ec)
        {
            // 权限、NFS 抖动等错误不能当成"目录为空"，否则会回收全部 worker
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
            // 开跑前目录还没建好：此时没有 worker 可回收，保持空结果
            if (!inputDirSeen_)
            {
                return true;
            }
            // 运行中目录消失多为 NFS 抖动/卸载：宽限期内按"遍历不完整"处理，保留 worker，
            // 避免恢复后重建流水线从 offset 0 重读历史行造成指标重复。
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
            // 超过宽限期视为产物目录已被清理：回收一次 worker，回到等待目录出现的状态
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

        // 落盘文件平铺在 input_dir 下，不递归。遍历只读目录项并解析文件名，
        // 不访问元数据；历史文件增多只增加字符串解析开销，不增加系统调用。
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

        // 每个 rank 只对胜出的文件做一次类型校验，其余条目不再访问文件系统。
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

    // 新 rank 建 worker，pid 变化重建，文件消失回收。
    void Reconcile()
    {
        // Include ranks whose JSONL was already on disk when collect stop was requested.
        const auto flushGeneration = flushGeneration_.load();
        scannedFlush_ = flushGeneration;
        std::map<std::int64_t, RankFile> latestFiles;
        if (!Scan(latestFiles))
        {
            // 遍历不完整时保留现有 worker，等下一轮扫描结果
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
    // 目录一旦出现过，运行中消失先按抖动处理，宽限期后才回收 worker
    bool inputDirSeen_{false};
    bool inputDirMissing_{false};
    std::chrono::steady_clock::time_point inputDirMissingSince_{};
    // 等待扫描间隔用条件变量，Stop 时立即唤醒，不轮询空转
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
