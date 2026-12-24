// Copyright (c) Meta Platforms, Inc. and affiliates.
//
// This source code is licensed under the MIT license found in the
// LICENSE file in the root directory of this source tree.

#pragma once

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <map>
#include <memory>
#include <mutex>
#include <set>
#include <string>
#include <thread>
#include <tuple>
#include <utility>
#include <vector>

#include "dynolog/src/LibkinetoTypes.h"

namespace dynolog
{

const std::string kLibkinetoTraceStatus = "npuTraceStatus";
const std::string kLibkinetoMonitorStatus = "npuMonitorStatus";
const std::string kCommandStatusEffective = "effective";
const std::string kCommandStatusIneffective = "ineffective";
const std::string kCommandStatusUnknown = "unknown";

enum PROFILER_STATUS : int32_t
{
    UNINITIALIZED = -1,
    IDLE = 0,
    RUNNING = 1,
    READY = 2,
};

struct NpuStatus
{
    int32_t status = -1;
    int32_t currentStep = -1;
    int32_t startStep = -1;
    int32_t stopStep = -1;
    pid_t pid = 0;
    int64_t jobId = 0;
    // Append-only; keep in sync with NpuIpcClient.h (older plugins send a shorter struct).
    char traceId[40]{};      // trace id of the running / next queued config, "" if none
    int32_t queueDepth = 0;  // configs still waiting on the model-process side
    int32_t rejected = 0;    // cumulative configs rejected by the model process
    int32_t extended = 0;    // 1 when the fields above were reported by the plugin
    // Append-only; keep in sync with NpuIpcClient.h (-1 for legacy plugins).
    int32_t device = -1;
};

struct OnDemandBatch
{
    std::string payload;         // IPC message body: optional event section + activity frame
    size_t activityCount = 0;    // activity configs covered by this batch
    bool eventIncluded = false;  // payload carries the pending event config
    uint64_t seq = 0;            // acked-count base of this batch; rejects duplicate/stale acks
};

class LibkinetoConfigManager
{
   public:
    LibkinetoConfigManager();
    virtual ~LibkinetoConfigManager();

    int32_t registerLibkinetoContext(const std::string& jobId, int32_t pid, int32_t gpu);
    static std::shared_ptr<LibkinetoConfigManager> getInstance();

    std::string getBaseConfig()
    {
        std::lock_guard<std::mutex> guard(mutex_);
        return baseConfig_;
    }

    // Peek pending configs; the queue is unchanged until ackOnDemandBatch().
    OnDemandBatch obtainOnDemandBatch(const std::string& jobId, const std::vector<int32_t>& pids, int32_t configType);

    bool ackOnDemandBatch(const std::string& jobId, const std::vector<int32_t>& pids, int32_t configType,
                          const OnDemandBatch& batch);

    GpuProfilerResult setOnDemandConfig(const std::string& jobId, const std::set<int32_t>& pids,
                                        const std::string& config, int32_t configType, int32_t limit);

    void updateNpuStatus(const NpuStatus& status, const std::string& msgType);
    // Aggregated views for getStatus.
    NpuStatus getNpuTraceStatus() const;
    NpuStatus getNpuMonitorStatus() const;
    // Returns "effective", "ineffective" or "unknown" for the request targets.
    std::string getNpuCommandStatus(bool monitorStart, const std::string& jobId, const std::set<int32_t>& pids) const;
    void clearNpuStatuses();

    // Return the number of active libkineto processes
    // with the given Chronos / Tangram Job Id
    int processCount(const std::string& jobId) const;

    // Live registrations created by registerLibkinetoContext().
    size_t registeredContextCount() const;

    // Rejected contexts get no config; the rejection expires in runGc().
    bool shouldRejectOnDemandRequest(const std::string& jobId, int32_t pid);

   protected:
    struct LibkinetoProcess
    {
        int32_t pid;
        std::chrono::system_clock::time_point lastRequestTime;
        std::string eventProfilerConfig;
        std::vector<std::string> activityProfilerConfigs;  // pending queue, capped at kMaxPendingActivityConfigs
        uint64_t ackedActivityCount = 0;                   // cursor advanced by matching acks
    };

    // A few callbacks for additional instrumentation.
    virtual void onRegisterProcess(const std::set<int32_t>& /* pids */) {}

    virtual void preCheckOnDemandConfig(const LibkinetoProcess& /* process */) {}

    virtual void onSetOnDemandConfig(const std::set<int32_t>& /* pids */) {}

    virtual void onProcessCleanup(const std::set<int32_t>& /* pids */) {}

    // Map of pid ancestry -> LibkinetoProcess
    using ProcessMap = std::map<std::set<int32_t>, LibkinetoProcess>;
    std::map<std::string, ProcessMap> jobs_;

    // Registration quota: (job id, gpu id, pid) -> lastSeen.
    using RegisteredContextMap =
        std::map<std::tuple<std::string, int32_t, int32_t>, std::chrono::system_clock::time_point>;
    RegisteredContextMap tracked_;
    // (job id, pid) -> last rejection time; blocks configs for rejected contexts.
    using RejectedContextMap = std::map<std::pair<std::string, int32_t>, std::chrono::system_clock::time_point>;
    RejectedContextMap rejected_;
    mutable std::mutex mutex_;

    // Requires mutex_; `now` is injectable for tests.
    void runGc(std::chrono::system_clock::time_point now);

    void setOnDemandConfigForProcess(GpuProfilerResult& res, LibkinetoProcess& process, const std::string& config,
                                     int32_t configType, int32_t limit);

   private:
    // Garbage collection and config refresh - periodically clean up
    // data from terminated processes.
    void start();
    void refreshBaseConfig();

    struct NpuStatusEntry
    {
        NpuStatus status;
        std::chrono::system_clock::time_point lastUpdate;
    };
    // (pid, device) -> status; pid 0 is a legacy wildcard.
    using NpuStatusMap = std::map<std::pair<int32_t, int32_t>, NpuStatusEntry>;

    std::string baseConfig_;
    std::thread managerThread_;
    std::atomic_bool stopFlag_{false};
    std::condition_variable managerCondVar_;
    NpuStatusMap npuTraceStatuses_;
    NpuStatusMap npuMonitorStatuses_;
};

}  // namespace dynolog
