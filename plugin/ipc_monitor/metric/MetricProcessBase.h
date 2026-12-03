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
#ifndef METRIC_PROCESS_BASE_H
#define METRIC_PROCESS_BASE_H

#include <glog/logging.h>

#include <nlohmann/json.hpp>

#include "DynoLogNpuMonitor.h"
#include "mspti.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace metric
{
class MetricProcessBase
{
   public:
    void SendMessage(std::string message);
    virtual void ConsumeMsptiData(msptiActivity *record) = 0;
    virtual void Clear() = 0;
    virtual void SendProcessMessage() = 0;
};
}  // namespace metric
}  // namespace ipc_monitor
}  // namespace dynolog_npu

#endif  // METRIC_PROCESS_BASE_H
