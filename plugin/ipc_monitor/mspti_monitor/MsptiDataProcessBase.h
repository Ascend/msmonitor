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
#ifndef MSPTI_DATA_PROCESS_BASE_H
#define MSPTI_DATA_PROCESS_BASE_H

#include "TimerTask.h"
#include "mspti.h"
#include "utils.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
class MsptiDataProcessBase : public TimerTask
{
   public:
    explicit MsptiDataProcessBase(const std::string& name) : TimerTask(name, DEFAULT_FLUSH_INTERVAL) {}
    ~MsptiDataProcessBase() = default;
    void ExecuteTask() override {}
    virtual void EnableKindSwitch(msptiActivityKind kind, bool flag) {}
    virtual ErrCode ConsumeMsptiData(msptiActivity* record) { return ErrCode::SUC; }
    virtual void SetReportInterval(uint32_t interval) {}
};
}  // namespace ipc_monitor
}  // namespace dynolog_npu
#endif  // MSPTI_DATA_PROCESS_BASE_H
