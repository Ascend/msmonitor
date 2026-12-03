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
#ifndef METRIC_COMMUNICATION_PROCESS_H
#define METRIC_COMMUNICATION_PROCESS_H

#include <memory>
#include <vector>

#include "MetricProcessBase.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace metric
{

struct CommunicationMetric
{
    std::string kindName;
    uint64_t duration;
    uint64_t timestamp;
    uint32_t deviceId;

   public:
    std::string seriesToJson() const;
};

class MetricCommunicationProcess : public MetricProcessBase
{
   public:
    MetricCommunicationProcess() = default;
    void ConsumeMsptiData(msptiActivity *record) override;
    std::vector<CommunicationMetric> AggregatedData();
    void SendProcessMessage() override;
    void Clear() override;

   private:
    std::mutex dataMutex;
    std::vector<std::shared_ptr<msptiActivityCommunication>> records;
};
}  // namespace metric
}  // namespace ipc_monitor
}  // namespace dynolog_npu

#endif
