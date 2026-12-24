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

#include "MetricMemCpyProcess.h"

#include <numeric>

#include "YYJsonDoc.h"
#include "utils.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace metric
{

std::string MemCpyMetric::seriesToJson() const
{
    YYJsonDoc doc;
    doc.AddStr("kind", "MemCpy")
        .AddUint("deviceId", deviceId)
        .AddUint("duration", duration)
        .AddUint("timestamp", timestamp);
    return doc.Dump();
}

void MetricMemCpyProcess::ConsumeMsptiData(msptiActivity* record)
{
    msptiActivityMemcpy* kernel = ReinterpretConvert<msptiActivityMemcpy*>(record);
    std::shared_ptr<msptiActivityMemcpy> tmp;
    MakeSharedPtr(tmp);
    if (UNLIKELY(tmp == nullptr ||
                 memcpy_s(tmp.get(), sizeof(msptiActivityMemcpy), kernel, sizeof(msptiActivityMemcpy)) != EOK))
    {
        LOG(ERROR) << "memcpy_s failed " << IPC_ERROR(ErrCode::MEMORY);
        return;
    }
    {
        std::unique_lock<std::mutex> lock(dataMutex);
        records.emplace_back(std::move(tmp));
    }
}

std::vector<MemCpyMetric> MetricMemCpyProcess::AggregatedData()
{
    std::vector<std::shared_ptr<msptiActivityMemcpy>> copyRecords;
    {
        std::unique_lock<std::mutex> lock(dataMutex);
        copyRecords = std::move(records);
        records.clear();
    }
    if (copyRecords.empty())
    {
        return {};
    }
    std::unordered_map<uint32_t, std::vector<std::shared_ptr<msptiActivityMemcpy>>> deviceId2Memcpy = groupby(
        copyRecords, [](const std::shared_ptr<msptiActivityMemcpy>& data) -> std::uint32_t { return data->deviceId; });
    std::vector<MemCpyMetric> ans;
    ans.reserve(deviceId2Memcpy.size());
    auto curTimestamp = getCurrentTimestamp64();
    for (auto& pair : deviceId2Memcpy)
    {
        auto deviceId = pair.first;
        MemCpyMetric memCpyMetric{};
        auto& memCpyData = pair.second;
        memCpyMetric.duration = std::accumulate(memCpyData.begin(), memCpyData.end(), 0ULL,
                                                [](uint64_t acc, const std::shared_ptr<msptiActivityMemcpy>& memcpy)
                                                { return acc + memcpy->end - memcpy->start; });
        memCpyMetric.deviceId = deviceId;
        memCpyMetric.timestamp = curTimestamp;
        ans.emplace_back(memCpyMetric);
    }
    return ans;
}

void MetricMemCpyProcess::SendProcessMessage()
{
    auto afterAggregated = AggregatedData();
    for (auto& metric : afterAggregated)
    {
        SendMessage(metric.seriesToJson());
    }
}

void MetricMemCpyProcess::Clear() { records.clear(); }
}  // namespace metric
}  // namespace ipc_monitor
}  // namespace dynolog_npu
