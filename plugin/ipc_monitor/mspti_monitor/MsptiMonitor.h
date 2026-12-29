/*
 * Copyright (c) 2025 Huawei Technologies Co.,Ltd.
 * MindStudio is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *          http://license.coscl.org.cn/MulanPSL2
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 */
#ifndef MSPTI_MONITOR_H
#define MSPTI_MONITOR_H

#include <atomic>
#include <condition_variable>
#include <functional>
#include <mutex>
#include <set>

#include "InputParser.h"
#include "MsptiBufferPool.h"
#include "MsptiDataProcessBase.h"
#include "mspti.h"
#include "singleton.h"
#include "thread.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
const std::string MSPTI_EXPORT_TYPE_DB = "DB";
const std::string MSPTI_EXPORT_TYPE_JSONL = "Jsonl";

class MsptiMonitor : public Singleton<MsptiMonitor>, public Thread
{
   public:
    virtual ~MsptiMonitor();
    void Start();
    void Start(const MsptiMonitorCfg& cmd);
    void Stop();
    void EnableActivity(msptiActivityKind kind);
    void DisableActivity(msptiActivityKind kind);
    void SetFlushInterval(uint32_t interval);
    void SetDuration(float duration);
    bool IsStarted();
    void SetStateChangeCallback(std::function<void()> callback) { stateChangeCallback_ = std::move(callback); }
    std::set<msptiActivityKind> GetEnabledActivities();
    void Uninit();
    bool CheckAndSetSavePath(const std::string& path);
    bool IsMetricMode() const { return savePath_.empty(); }
    void SetExportType(const std::string& type) { exportType_ = type; }
    void SetDataProcessor(std::shared_ptr<MsptiDataProcessBase> dataProcessor)
    {
        std::atomic_store(&dataProcessor_, std::move(dataProcessor));
    }
    void RecordOnlineGroups(const std::string& groups);
    void SetClusterConfigData(const std::unordered_map<std::string, std::string>& configData)
    {
        clusterConfigData_ = configData;
    }
    void SetFilterItems(const msptiFilterItems& filterItems);
    bool ShouldKeepRecord(msptiActivity* record);
    const std::unordered_map<std::string, std::string>& GetClusterConfigData() const { return clusterConfigData_; }

   private:
    static constexpr size_t DEFAULT_BUFFER_SIZE = 8 * 1024 * 1024;
    static constexpr size_t MAX_BUFFER_SIZE = 256 * 1024 * 1024;
    static constexpr uint32_t MAX_ALLOC_CNT = static_cast<uint32_t>(MAX_BUFFER_SIZE / DEFAULT_BUFFER_SIZE);
    static void BufferRequest(uint8_t** buffer, size_t* size, size_t* maxNumRecords);
    static void BufferComplete(uint8_t* buffer, size_t size, size_t validSize);
    static void BufferConsume(msptiActivity* record);
    std::shared_ptr<MsptiDataProcessBase> GetDataProcessor() const { return std::atomic_load(&dataProcessor_); }

   private:
    void Run() override;
    void NotifyStateChange();

   private:
    std::atomic<bool> start_{false};
    std::function<void()> stateChangeCallback_;
    msptiSubscriberHandle subscriber_{nullptr};
    std::mutex activityMtx_;
    std::set<msptiActivityKind> enabledActivities_;
    std::atomic<uint32_t> flushInterval_{0};
    std::atomic<float> duration_{0.0f};
    std::string savePath_;
    std::string exportType_;
    std::mutex filterMtx_;
    msptiFilterItems filterItems_;
    std::shared_ptr<MsptiDataProcessBase> dataProcessor_{nullptr};
    std::unordered_map<std::string, std::string> clusterConfigData_;
    MsptiBufferPool bufferPool_{DEFAULT_BUFFER_SIZE, MAX_ALLOC_CNT};
};
}  // namespace ipc_monitor
}  // namespace dynolog_npu
#endif  // MSPTI_MONITOR_H
