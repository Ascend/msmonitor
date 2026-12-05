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
#ifndef METRIC_API_PROCESS_H
#define METRIC_API_PROCESS_H

#include <memory>
#include <vector>

#include "MetricProcessBase.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace metric
{

struct ApiMetric
{
    uint64_t duration;
    uint64_t timestamp;
    uint32_t deviceId;
    std::string kind;

   public:
    std::string seriesToJson() const;
};

class MetricApiProcess : public MetricProcessBase
{
   public:
    explicit MetricApiProcess(const std::string &kind) : MetricProcessBase(), apiKind(kind) {}
    void ConsumeMsptiData(msptiActivity *record) override;
    std::vector<ApiMetric> AggregatedData();
    void SendProcessMessage() override;
    void Clear() override;

   private:
    std::string apiKind;
    std::mutex dataMutex;
    std::vector<std::shared_ptr<msptiActivityApi>> records;
};
}  // namespace metric
}  // namespace ipc_monitor
}  // namespace dynolog_npu
#endif  // METRIC_API_PROCESS_H
