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
#include "DynoLogNpuMonitor.h"

#include <glog/logging.h>

#include <algorithm>
#include <iterator>

#include "MsptiMonitor.h"
#include "utils.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
DynoLogNpuMonitor::DynoLogNpuMonitor()
{
    // init glog
    InitMsMonitorLog();
    msptiActivityDisableMarkerDomain("communication");  // filter inner communication marker data for now
    MsptiMonitor::GetInstance()->SetStateChangeCallback([this]() { SyncMonitorStatus(false); });
}

bool DynoLogNpuMonitor::Init()
{
    if (isInitialized_)
    {
        LOG(WARNING) << "DynoLog npu monitor already initialized";
        return true;
    }
    if (!ipcClient_.Init())
    {
        LOG(ERROR) << "DynoLog npu monitor ipcClient init failed";
        return false;
    }
    bool res = ipcClient_.RegisterInstance(npuId_);
    if (res)
    {
        isInitialized_ = true;
        lastRegistrationTime_ = std::chrono::steady_clock::now();
        LOG(INFO) << "DynoLog npu monitor initialized successfully";
    }
    return res;
}

void DynoLogNpuMonitor::MaybeRefreshRegistration()
{
    if (!isInitialized_)
    {
        return;
    }
    constexpr auto kRegistrationRefreshInterval = std::chrono::seconds(25);
    const auto now = std::chrono::steady_clock::now();
    if (now - lastRegistrationTime_ < kRegistrationRefreshInterval)
    {
        return;
    }
    lastRegistrationTime_ = now;
    // Refresh keep-alive and let a restarted daemon rediscover this context.
    if (!ipcClient_.RegisterInstance(npuId_))
    {
        LOG(WARNING) << "Failed to refresh dynolog context registration";
    }
}

void DynoLogNpuMonitor::SyncMonitorStatus(bool force)
{
    std::lock_guard<std::mutex> guard(statusMutex_);
    const int32_t current = static_cast<int32_t>(MsptiMonitor::GetInstance()->IsStarted());
    if (!force && current == lastReportedMonitorStatus_)
    {
        return;
    }
    NpuStatus status{};
    status.status = current;
    if (SendNpuStatusLocked(status, MSG_TYPE_MONITOR_STATUS))
    {
        lastReportedMonitorStatus_ = current;
    }
}

ErrCode DynoLogNpuMonitor::DealMonitorReq(MsptiMonitorCfg& cmd)
{
    auto msptiMonitor = MsptiMonitor::GetInstance();
    if (cmd.monitorStop)
    {
        if (msptiMonitor->IsStarted())
        {
            msptiMonitor->Stop();
            LOG(INFO) << "Stop mspti monitor thread successfully";
        }
        return ErrCode::SUC;
    }

    if (cmd.reportIntervals != 0)
    {
        msptiMonitor->SetFlushInterval(cmd.reportIntervals);
    }

    if (cmd.monitorStart && !msptiMonitor->IsStarted())
    {
        if (!cmd.savePath.empty() && !msptiMonitor->CheckAndSetSavePath(cmd.savePath))
        {
            LOG(ERROR) << "Invalid log path, mspti monitor start failed";
            return ErrCode::PERMISSION;
        }
        if (cmd.duration > 0.0f)
        {
            msptiMonitor->SetDuration(cmd.duration);
        }
        if (!msptiMonitor->IsMetricMode())
        {
            msptiMonitor->SetExportType(cmd.export_type);
        }
        msptiMonitor->Start(cmd);
        LOG(INFO) << "Start mspti monitor thread successfully, rankid: " << GetRankId();
    }
    if (msptiMonitor->IsStarted())
    {
        msptiMonitor->SetFilterItems(cmd.filterItems);
    }
    if (msptiMonitor->IsStarted() && !cmd.enableActivities.empty())
    {
        auto curActivities = msptiMonitor->GetEnabledActivities();
        std::vector<msptiActivityKind> enableKinds;
        std::vector<msptiActivityKind> disableKinds;
        std::set_difference(cmd.enableActivities.begin(), cmd.enableActivities.end(), curActivities.begin(),
                            curActivities.end(), std::back_inserter(enableKinds));
        std::set_difference(curActivities.begin(), curActivities.end(), cmd.enableActivities.begin(),
                            cmd.enableActivities.end(), std::back_inserter(disableKinds));
        for (auto activity : enableKinds)
        {
            msptiMonitor->EnableActivity(activity);
        }
        for (auto activity : disableKinds)
        {
            msptiMonitor->DisableActivity(activity);
        }
    }
    return ErrCode::SUC;
}

std::string DynoLogNpuMonitor::Poll()
{
    MaybeRefreshRegistration();
    std::string res = ipcClient_.IpcClientNpuConfig();
    // Sync on the training loop so duration expiry reaches dynolog.
    SyncMonitorStatus(false);
    if (IsRegistrationRejected())
    {
        if (!rejectionReported_)
        {
            LOG(WARNING) << "dynolog rejected libkineto context registration: register quota full";
            rejectionReported_ = true;
        }
        if (res.empty())
        {
            return "";
        }
        // dynolog sent a real config, so apply it instead of dropping it.
        LOG(WARNING) << "Applying on-demand config despite stale rejected registration state";
    }
    else
    {
        rejectionReported_ = false;
    }
    // Registration replies are already consumed by IpcClient.
    if (res.empty())
    {
        return "";
    }
    LOG(INFO) << "Received NPU configuration successfully";
    return res;
}

void DynoLogNpuMonitor::EnableMsptiMonitor(std::unordered_map<std::string, std::string>& cfg_map)
{
    auto cmd = InputParser::GetInstance()->DynoLogGetOpts(cfg_map);
    if (cmd.isMonitor)
    {
        auto ans = DealMonitorReq(cmd);
        if (ans != ErrCode::SUC)
        {
            LOG(ERROR) << "Deal monitor request failed, because" << IPC_ERROR(ans);
        }
        SyncMonitorStatus(true);
    }
}

void DynoLogNpuMonitor::Finalize()
{
    MsptiMonitor::GetInstance()->Uninit();
    // Best-effort terminal state; SIGKILL/OOM is handled by the daemon lease.
    NpuStatus idle{};
    idle.status = PROFILER_STATUS::IDLE;
    UpdateNpuStatus(idle, MSG_TYPE_TRACE_STATUS);
    if (UpdateNpuStatus(idle, MSG_TYPE_MONITOR_STATUS))
    {
        lastReportedMonitorStatus_ = PROFILER_STATUS::IDLE;
    }
}

bool DynoLogNpuMonitor::UpdateNpuStatus(const NpuStatus& status, const std::string& msgType)
{
    std::lock_guard<std::mutex> guard(statusMutex_);
    return SendNpuStatusLocked(status, msgType);
}

bool DynoLogNpuMonitor::SendNpuStatusLocked(const NpuStatus& status, const std::string& msgType)
{
    NpuStatus normalized = status;
    if (normalized.pid <= 0)
    {
        normalized.pid = GetProcessId();
    }
    if (normalized.device < 0)
    {
        normalized.device = npuId_;
    }
    bool res = ipcClient_.SendNpuStatus(normalized, msgType);
    if (!res)
    {
        LOG(WARNING) << "Send NPU status failed: msgType=" << msgType;
    }
    return res;
}
}  // namespace ipc_monitor
}  // namespace dynolog_npu
