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

#include "jsonl/JsonlProcessManager.h"

#include <algorithm>
#include <array>
#include <string_view>

#include "JsonlDumpInterval.h"
#include "MsptiMonitor.h"
#include "YYJsonDoc.h"
#include "singleton.h"
#include "utils.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace jsonl
{
namespace
{
uint32_t GetRingBufferCapacity()
{
    constexpr uint32_t DEFAULT_CAPACITY = 1024 * 512;
    constexpr uint32_t MIN_CAPACITY = 1024 * 8;
    constexpr uint32_t MAX_CAPACITY = 1024 * 1024 * 2;
    const char *capacityEnvVal = std::getenv("MSMONITOR_JSONL_BUFFER_CAPACITY");
    std::string capacityStr = SafeCstrToString(capacityEnvVal);
    uint32_t capacity = DEFAULT_CAPACITY;
    if (!capacityStr.empty())
    {
        if (Str2Uint32(capacity, capacityStr))
        {
            if ((capacity & (capacity - 1)) != 0)
            {
                LOG(WARNING) << "Jsonl GetRingBufferCapacity capacity: " << capacity
                             << " is not power of 2, use default capacity: " << DEFAULT_CAPACITY;
                capacity = DEFAULT_CAPACITY;
            }
            auto clampedCapacity = std::clamp(capacity, MIN_CAPACITY, MAX_CAPACITY);
            if (clampedCapacity != capacity)
            {
                LOG(WARNING) << "Jsonl GetRingBufferCapacity capacity: " << capacity << " is out of range ["
                             << MIN_CAPACITY << ", " << MAX_CAPACITY << "],"
                             << " clamped to: " << clampedCapacity;
            }
            return clampedCapacity;
        }
        else
        {
            LOG(WARNING) << "Jsonl GetRingBufferCapacity invalid capacity: " << capacityStr
                         << ", use default capacity: " << DEFAULT_CAPACITY;
        }
    }
    return DEFAULT_CAPACITY;
}

const std::string API_KIND = "API";
const std::string ACL_API_KIND = "AclAPI";
const std::string NODE_API_KIND = "NodeAPI";
const std::string RUNTIME_API_KIND = "RuntimeAPI";

constexpr uint64_t kJsonAddFailureLogInterval = 1000;
constexpr std::size_t kJsonAddFailureSourceCount = static_cast<std::size_t>(JsonAddFailureSource::Count);
constexpr std::array<const char *, kJsonAddFailureSourceCount> kJsonAddFailureSourceNames = {
    "parallel_group_info",
    "rank_device_map",
    "api",
    "communication",
    "kernel",
    "mstx_host_instant",
    "mstx_host_range",
    "mstx_device_instant",
    "mstx_device_range",
};

void LogJsonAddFailure(JsonAddFailureSource source)
{
    static std::array<std::atomic<uint64_t>, kJsonAddFailureSourceCount> failureCounts{};
    const std::size_t index = static_cast<std::size_t>(source);
    const uint64_t count = failureCounts[index].fetch_add(1, std::memory_order_relaxed) + 1;
    if (count == 1 || count % kJsonAddFailureLogInterval == 0)
    {
        LOG(ERROR) << "JsonlProcessManager json add failed, where: " << kJsonAddFailureSourceNames[index]
                   << ", failures: " << count;
    }
}

void LogJsonEnqueueFailure(JsonAddFailureSource source)
{
    static std::array<std::atomic<uint64_t>, kJsonAddFailureSourceCount> failureCounts{};
    const std::size_t index = static_cast<std::size_t>(source);
    const uint64_t count = failureCounts[index].fetch_add(1, std::memory_order_relaxed) + 1;
    if (count == 1 || count % kJsonAddFailureLogInterval == 0)
    {
        LOG(ERROR) << "JsonlProcessManager record enqueue failed, where: " << kJsonAddFailureSourceNames[index]
                   << ", failures: " << count;
    }
}

MstxHostData MakeMstxHostData(const msptiActivityMarker &record, uint64_t timestamp)
{
    return MstxHostData{timestamp, SafeCstrToString(record.domain), SafeCstrToString(record.name)};
}

YYJsonDoc BuildMstxHostMarker(std::string_view name, std::string_view domain, uint64_t startNs, uint64_t endNs,
                              const msptiActivityMarker &record, uint64_t connectionId)
{
    YYJsonDoc jsonDoc;
    jsonDoc.AddStr("kind", "Marker")
        .AddStr("sourceKind", "Host")
        .AddStr("name", name)
        .AddUint("startNs", startNs)
        .AddUint("endNs", endNs)
        .AddStr("domain", domain)
        .AddUint("processId", record.objectId.pt.processId)
        .AddUint("threadId", record.objectId.pt.threadId)
        .AddUint("id", connectionId);
    return jsonDoc;
}

YYJsonDoc BuildMstxDeviceMarker(const msptiActivityMarker &record, const MstxHostData *hostData, uint64_t startNs,
                                uint64_t endNs, uint32_t deviceId, uint64_t connectionId)
{
    std::string_view name = record.name != nullptr ? record.name : "";
    std::string_view domain = record.domain != nullptr ? record.domain : "";
    if (hostData != nullptr)
    {
        name = hostData->message;
        domain = hostData->domain;
    }

    YYJsonDoc jsonDoc;
    jsonDoc.AddStr("kind", "Marker")
        .AddStr("sourceKind", "Device")
        .AddStr("name", name)
        .AddUint("startNs", startNs)
        .AddUint("endNs", endNs)
        .AddStr("domain", domain)
        .AddUint("deviceId", deviceId)
        .AddUint("streamId", record.objectId.ds.streamId)
        .AddUint("id", connectionId);
    return jsonDoc;
}
}  // namespace

bool JsonlProcessManager::RecordJsonDoc(YYJsonDoc &jsonDoc, JsonAddFailureSource source)
{
    if (UNLIKELY(!jsonDoc.IsValid()))
    {
        LogJsonAddFailure(source);
        return false;
    }
    if (UNLIKELY(!dataDumper_.Record(std::make_unique<YYJsonDoc>(std::move(jsonDoc)))))
    {
        LogJsonEnqueueFailure(source);
        return false;
    }
    return true;
}

void JsonlProcessManager::SetReportInterval(uint32_t interval)
{
    if (reportInterval_.load() != interval)
    {
        LOG(INFO) << "JsonlProcessManager SetReportInterval interval: " << interval;
        if (IsRunning())
        {
            SaveData();
        }
        SetInterval(interval);
        reportInterval_.store(interval);
    }
}

void JsonlProcessManager::RunPreTask()
{
    sessionStartTime_ = getCurrentTimestamp64();
    LOG(INFO) << "JsonlProcessManager data will be save to: " << savePath_;
    auto capacity = GetRingBufferCapacity();
    auto maxInterval = GetDataDumpMaxInterval();
    dataDumper_.Init(savePath_, capacity, maxInterval, jsons_rotate_log_lines_, jsons_rotate_log_files_);
    dataDumper_.Start();
    LOG(INFO) << "JsonlProcessManager data dump max interval: " << maxInterval
              << ", ring buffer capacity: " << capacity;
}

void JsonlProcessManager::ExecuteTask()
{
    if (!SaveData())
    {
        LOG(ERROR) << "JsonlProcessManager SaveData failed";
    }
}

void JsonlProcessManager::RunPostTask()
{
    SaveData();

    std::lock_guard<std::mutex> lock(dataMutex_);
    SaveParallelGroupData();
    SaveRankDeviceData();
    sessionStartTime_ = 0;
    reportInterval_.store(0);
    deviceSet_.clear();
    mstxMarkerHostData_.clear();
    mstxRangeHostData_.clear();
    mstxRangeDeviceData_.clear();
    savePath_.clear();
    jsons_rotate_log_lines_.clear();
    jsons_rotate_log_files_.clear();
    dataDumper_.Stop();
    dataDumper_.UnInit();
    LOG(INFO) << "JsonlProcessManager finish";
}

bool JsonlProcessManager::SaveData()
{
    LOG(INFO) << "JsonlProcessManager SaveData";
    return true;
}

bool JsonlProcessManager::SaveParallelGroupData()
{
    const std::string parallel_group_info_key = "parallel_group_info";
    auto clusterConfigData = MsptiMonitor::GetInstance()->GetClusterConfigData();
    auto iter = clusterConfigData.find(parallel_group_info_key);
    if (iter == clusterConfigData.end())
    {
        LOG(WARNING) << "JsonlProcessManager SaveParallelGroupData parallel_group_info is not found";
        return true;
    }
    RecordParallelGroups(iter->second);
    return true;
}

void JsonlProcessManager::RecordOnlineGroups(const std::string &groups)
{
    std::lock_guard<std::mutex> lock(dataMutex_);
    RecordParallelGroups(groups, getCurrentTimestamp64());
}

void JsonlProcessManager::RecordParallelGroups(const std::string &groups, uint64_t timestampNs)
{
    YYJsonDoc jsonDoc;
    jsonDoc.AddStr("kind", "parallel_group_info").AddStr("value", groups);
    if (timestampNs != 0)
    {
        jsonDoc.AddUint("timestamp_ns", timestampNs);
    }
    RecordJsonDoc(jsonDoc, JsonAddFailureSource::ParallelGroupInfo);
}

bool JsonlProcessManager::SaveRankDeviceData()
{
    if (deviceSet_.empty())
    {
        return false;
    }

    YYJsonDoc jsonDoc;
    jsonDoc.AddStr("kind", "rank_device_map").AddInt("rank", GetRankId()).AddUintArray("device", deviceSet_);
    return RecordJsonDoc(jsonDoc, JsonAddFailureSource::RankDeviceMap);
}

void JsonlProcessManager::ProcessApiData(msptiActivityApi *record, const std::string &kind)
{
    uint64_t endTime = record->end;
    if (endTime < sessionStartTime_)
    {
        return;
    }

    YYJsonDoc jsonDoc;
    jsonDoc.AddStr("kind", kind)
        .AddCStr("name", record->name)
        .AddUint("startNs", record->start)
        .AddUint("endNs", endTime)
        .AddUint("processId", record->pt.processId)
        .AddUint("threadId", record->pt.threadId)
        .AddUint("correlationId", record->correlationId);
    std::lock_guard<std::mutex> lock(dataMutex_);
    RecordJsonDoc(jsonDoc, JsonAddFailureSource::Api);
}

void JsonlProcessManager::ProcessCommunicationData(msptiActivityCommunication *record)
{
    uint64_t endTime = record->end;
    if (endTime < sessionStartTime_)
    {
        return;
    }

    uint32_t deviceId = record->ds.deviceId;
    YYJsonDoc jsonDoc;
    jsonDoc.AddStr("kind", "Communication")
        .AddCStr("name", record->name)
        .AddUint("startNs", static_cast<uint64_t>(record->start))
        .AddUint("endNs", endTime)
        .AddUint("deviceId", deviceId)
        .AddUint("streamId", record->ds.streamId)
        .AddStr("dataType", GetCommunicationDataTypeName(record->dataType))
        .AddUint("count", record->count)
        .AddCStr("commName", record->commName)
        .AddCStr("algType", record->algType)
        .AddUint("correlationId", record->correlationId);
    std::lock_guard<std::mutex> lock(dataMutex_);
    if (RecordJsonDoc(jsonDoc, JsonAddFailureSource::Communication))
    {
        deviceSet_.insert(deviceId);
    }
}

void JsonlProcessManager::ProcessKernelData(msptiActivityKernel *record)
{
    uint64_t endTime = record->end;
    if (endTime < sessionStartTime_)
    {
        return;
    }

    uint32_t deviceId = record->ds.deviceId;
    YYJsonDoc jsonDoc;
    jsonDoc.AddStr("kind", "Kernel")
        .AddCStr("name", record->name)
        .AddUint("startNs", record->start)
        .AddUint("endNs", endTime)
        .AddUint("deviceId", deviceId)
        .AddUint("streamId", record->ds.streamId)
        .AddCStr("type", record->type)
        .AddUint("correlationId", record->correlationId);
    std::lock_guard<std::mutex> lock(dataMutex_);
    if (RecordJsonDoc(jsonDoc, JsonAddFailureSource::Kernel))
    {
        deviceSet_.insert(deviceId);
    }
}

void JsonlProcessManager::ProcessMstxData(msptiActivityMarker *record)
{
    if (record->timestamp < sessionStartTime_)
    {
        return;
    }
    std::lock_guard<std::mutex> lock(dataMutex_);
    if (record->sourceKind == msptiActivitySourceKind::MSPTI_ACTIVITY_SOURCE_KIND_HOST)
    {
        ProcessMstxHostData(record);
    }
    else if (record->sourceKind == msptiActivitySourceKind::MSPTI_ACTIVITY_SOURCE_KIND_DEVICE)
    {
        ProcessMstxDeviceData(record);
    }
}

void JsonlProcessManager::ProcessMstxHostData(msptiActivityMarker *record)
{
    uint64_t connectionId = record->id;
    uint64_t timestamp = record->timestamp;
    if (record->flag == msptiActivityFlag::MSPTI_ACTIVITY_FLAG_MARKER_INSTANTANEOUS ||
        record->flag == msptiActivityFlag::MSPTI_ACTIVITY_FLAG_MARKER_INSTANTANEOUS_WITH_DEVICE)
    {
        MstxHostData hostData = MakeMstxHostData(*record, timestamp);
        YYJsonDoc jsonDoc =
            BuildMstxHostMarker(hostData.message, hostData.domain, timestamp, timestamp, *record, connectionId);
        RecordJsonDoc(jsonDoc, JsonAddFailureSource::MstxHostInstant);
        if (record->flag == msptiActivityFlag::MSPTI_ACTIVITY_FLAG_MARKER_INSTANTANEOUS_WITH_DEVICE)
        {
            mstxMarkerHostData_.emplace(connectionId, std::move(hostData));
        }
    }
    else if (record->flag == msptiActivityFlag::MSPTI_ACTIVITY_FLAG_MARKER_START ||
             record->flag == msptiActivityFlag::MSPTI_ACTIVITY_FLAG_MARKER_START_WITH_DEVICE)
    {
        mstxRangeHostData_.emplace(connectionId, MakeMstxHostData(*record, timestamp));
    }
    else if (record->flag == msptiActivityFlag::MSPTI_ACTIVITY_FLAG_MARKER_END ||
             record->flag == msptiActivityFlag::MSPTI_ACTIVITY_FLAG_MARKER_END_WITH_DEVICE)
    {
        auto it = mstxRangeHostData_.find(connectionId);
        if (it != mstxRangeHostData_.end() && !it->second.hostEnded)
        {
            YYJsonDoc jsonDoc = BuildMstxHostMarker(it->second.message, it->second.domain, it->second.timestamp,
                                                    timestamp, *record, connectionId);
            RecordJsonDoc(jsonDoc, JsonAddFailureSource::MstxHostRange);
            if (it->second.MarkHostEnd(record->flag))
            {
                mstxRangeHostData_.erase(it);
            }
        }
    }
}

void JsonlProcessManager::ProcessMstxDeviceData(msptiActivityMarker *record)
{
    uint64_t connectionId = record->id;
    uint64_t timestamp = record->timestamp;
    uint32_t deviceId = static_cast<uint32_t>(record->objectId.ds.deviceId);
    if (record->flag == msptiActivityFlag::MSPTI_ACTIVITY_FLAG_MARKER_INSTANTANEOUS_WITH_DEVICE)
    {
        auto it = mstxMarkerHostData_.find(connectionId);
        const MstxHostData *hostData = it != mstxMarkerHostData_.end() ? &it->second : nullptr;
        YYJsonDoc jsonDoc = BuildMstxDeviceMarker(*record, hostData, timestamp, timestamp, deviceId, connectionId);
        RecordJsonDoc(jsonDoc, JsonAddFailureSource::MstxDeviceInstant);
        if (hostData != nullptr)
        {
            mstxMarkerHostData_.erase(it);
        }
    }
    else if (record->flag == msptiActivityFlag::MSPTI_ACTIVITY_FLAG_MARKER_START_WITH_DEVICE)
    {
        mstxRangeDeviceData_.emplace(connectionId, MstxDeviceData{timestamp});
    }
    else if (record->flag == msptiActivityFlag::MSPTI_ACTIVITY_FLAG_MARKER_END_WITH_DEVICE)
    {
        auto it = mstxRangeDeviceData_.find(connectionId);
        if (it != mstxRangeDeviceData_.end())
        {
            auto hostIt = mstxRangeHostData_.find(connectionId);
            MstxHostData *hostData = hostIt != mstxRangeHostData_.end() ? &hostIt->second : nullptr;
            YYJsonDoc jsonDoc =
                BuildMstxDeviceMarker(*record, hostData, it->second.timestamp, timestamp, deviceId, connectionId);
            RecordJsonDoc(jsonDoc, JsonAddFailureSource::MstxDeviceRange);
            mstxRangeDeviceData_.erase(it);
            if (hostData != nullptr && hostData->MarkDeviceEnd())
            {
                mstxRangeHostData_.erase(hostIt);
            }
        }
    }
    deviceSet_.insert(deviceId);
}

ErrCode JsonlProcessManager::ConsumeMsptiData(msptiActivity *record)
{
    if (record == nullptr)
    {
        LOG(ERROR) << "JsonlProcessManager::ConsumeMsptiData record is null";
        return ErrCode::VALUE;
    }
    switch (record->kind)
    {
        case msptiActivityKind::MSPTI_ACTIVITY_KIND_API:
            ProcessApiData(ReinterpretConvert<msptiActivityApi *>(record), API_KIND);
            break;
        case msptiActivityKind::MSPTI_ACTIVITY_KIND_COMMUNICATION:
            ProcessCommunicationData(ReinterpretConvert<msptiActivityCommunication *>(record));
            break;
        case msptiActivityKind::MSPTI_ACTIVITY_KIND_KERNEL:
            ProcessKernelData(ReinterpretConvert<msptiActivityKernel *>(record));
            break;
        case msptiActivityKind::MSPTI_ACTIVITY_KIND_MARKER:
            ProcessMstxData(ReinterpretConvert<msptiActivityMarker *>(record));
            break;
        case msptiActivityKind::MSPTI_ACTIVITY_KIND_ACL_API:
            ProcessApiData(ReinterpretConvert<msptiActivityApi *>(record), ACL_API_KIND);
            break;
        case msptiActivityKind::MSPTI_ACTIVITY_KIND_NODE_API:
            ProcessApiData(ReinterpretConvert<msptiActivityApi *>(record), NODE_API_KIND);
            break;
        case msptiActivityKind::MSPTI_ACTIVITY_KIND_RUNTIME_API:
            ProcessApiData(ReinterpretConvert<msptiActivityApi *>(record), RUNTIME_API_KIND);
            break;
        default:
            LOG(WARNING) << record->kind << " is not supported for JsonlProcessManager";
            break;
    }
    return ErrCode::SUC;
}
}  // namespace jsonl
}  // namespace ipc_monitor
}  // namespace dynolog_npu
