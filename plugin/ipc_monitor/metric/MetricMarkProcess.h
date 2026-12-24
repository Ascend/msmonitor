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
#ifndef METRIC_MARK_PROCESS_H
#define METRIC_MARK_PROCESS_H

#include <map>
#include <memory>
#include <mutex>
#include <unordered_map>
#include <vector>

#include "MetricProcessBase.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace metric
{
struct MarkMetric
{
    std::string name;
    std::string domain;
    uint64_t duration;
    uint64_t timestamp;
    uint32_t deviceId;

   public:
    std::string seriesToJson() const;
};

struct RangeMarkData
{
    std::string name;
    std::string domain;
    uint64_t duration;
    uint64_t start{0};
    uint64_t end{0};
    uint64_t deviceStart{0};
    uint64_t deviceEnd{0};
    uint32_t deviceId;
};

class MetricMarkProcess : public MetricProcessBase
{
   public:
    MetricMarkProcess() = default;
    void ConsumeMsptiData(msptiActivity* record) override;
    std::vector<MarkMetric> AggregatedData();
    void SendProcessMessage() override;
    void Clear() override;

   private:
    bool TransMarkData2Range(const std::vector<std::shared_ptr<msptiActivityMarker>>& markDatas,
                             RangeMarkData& rangemarkData);

   private:
    std::mutex dataMutex;
    std::unordered_map<uint64_t, std::shared_ptr<std::string>> domainMsg;
    std::vector<std::shared_ptr<msptiActivityMarker>> records;
    std::map<uint64_t, std::vector<std::shared_ptr<msptiActivityMarker>>> id2Marker;
};
}  // namespace metric
}  // namespace ipc_monitor
}  // namespace dynolog_npu

#endif  // METRIC_MARK_PROCESS_H
