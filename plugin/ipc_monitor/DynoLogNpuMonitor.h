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
#ifndef DYNOLOG_NPU_MONITOR_H
#define DYNOLOG_NPU_MONITOR_H

#include <chrono>
#include <mutex>

#include "InputParser.h"
#include "MonitorBase.h"
#include "NpuIpcClient.h"
#include "singleton.h"

namespace dynolog_npu
{
namespace ipc_monitor
{

class DynoLogNpuMonitor : public MonitorBase, public Singleton<DynoLogNpuMonitor>
{
    friend class Singleton<DynoLogNpuMonitor>;

   public:
    DynoLogNpuMonitor();
    bool Init() override;
    ErrCode DealMonitorReq(MsptiMonitorCfg& cmd);
    std::string Poll() override;
    void EnableMsptiMonitor(std::unordered_map<std::string, std::string>& cfg_map);
    void Finalize();
    bool UpdateNpuStatus(const NpuStatus& status, const std::string& msgType);
    void SetNpuId(int id) override { npuId_ = id; }
    // Whether dynolog rejected the latest libkineto context registration.
    bool IsRegistrationRejected() const { return ipcClient_.IsRegistrationRejected(); }

    IpcClient* GetIpcClient() { return &ipcClient_; }

   private:
    void SyncMonitorStatus(bool force);
    void MaybeRefreshRegistration();
    bool SendNpuStatusLocked(const NpuStatus& status, const std::string& msgType);

    bool isInitialized_ = false;
    bool rejectionReported_ = false;
    int32_t npuId_ = 0;
    int32_t lastReportedMonitorStatus_ = PROFILER_STATUS::UNINITIALIZED;
    std::chrono::steady_clock::time_point lastRegistrationTime_{};
    std::mutex statusMutex_;
    IpcClient ipcClient_;
};

}  // namespace ipc_monitor
}  // namespace dynolog_npu

#endif  // DYNOLOG_NPU_MONITOR_H
