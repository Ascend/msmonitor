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
#ifndef MSMONITOR_MONITOR_PROCESS_MANAGER_H
#define MSMONITOR_MONITOR_PROCESS_MANAGER_H

#include <atomic>
#include <mutex>
#include <unordered_map>

#include "MsptiDataProcessBase.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace monitor
{

struct MstxHostData
{
    uint64_t timestamp;
    std::string domain;
    std::string message;
};

struct MstxDeviceData
{
    uint64_t timestamp;
};

class MonitorProcessManager : public MsptiDataProcessBase
{
   public:
    MonitorProcessManager() : MsptiDataProcessBase("MonitorProcessManager") {}
    ~MonitorProcessManager() = default;
    ErrCode ConsumeMsptiData(msptiActivity *record) override;
    void RunPreTask() override;
    void RunPostTask() override;

   private:
    void ProcessApiData(msptiActivityApi *record, msptiActivityKind kind);
    void ProcessCommunicationData(msptiActivityCommunication *record);
    void ProcessKernelData(msptiActivityKernel *record);
    void ProcessMstxData(msptiActivityMarker *record);
    void ProcessMstxHostData(msptiActivityMarker *record);
    void ProcessMstxDeviceData(msptiActivityMarker *record);

   private:
    uint64_t sessionStartTime_{0};

    std::mutex dataMutex_;
    // mstx data
    std::unordered_map<uint64_t, MstxHostData> mstxMarkerHostData_;
    std::unordered_map<uint64_t, MstxHostData> mstxRangeHostData_;
    std::unordered_map<uint64_t, MstxDeviceData> mstxRangeDeviceData_;
};
}  // namespace monitor
}  // namespace ipc_monitor
}  // namespace dynolog_npu
#endif  // MSMONITOR_MONITOR_PROCESS_MANAGER_H
