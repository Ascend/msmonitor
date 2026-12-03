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
#ifndef METRIC_MANAGER_H
#define METRIC_MANAGER_H

#include <atomic>
#include <vector>

#include "MetricProcessBase.h"
#include "MsptiDataProcessBase.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace metric
{
class MetricManager : public MsptiDataProcessBase
{
   public:
    MetricManager();
    ~MetricManager() = default;
    ErrCode ConsumeMsptiData(msptiActivity *record) override;
    void SetReportInterval(uint32_t intervalTimes) override;
    void ExecuteTask() override;
    void EnableKindSwitch(msptiActivityKind kind, bool flag) override;
    void RunPostTask() override;

   private:
    void SendMetricMsg();

   private:
    std::vector<std::atomic<bool>> kindSwitches_;
    std::vector<std::atomic<bool>> consumeStatus_;
    std::atomic<uint32_t> reportInterval_;
    std::vector<std::shared_ptr<MetricProcessBase>> metrics;
};
}  // namespace metric
}  // namespace ipc_monitor
}  // namespace dynolog_npu
#endif  // METRIC_MANAGER_H
