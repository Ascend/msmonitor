/*
 * -------------------------------------------------------------------------
 * This file is part of the MindStudio project.
 * Copyright (c) 2025 Huawei Technologies Co.,Ltd.
 *
 * MindStudio is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *
 *          http://license.coscl.org.cn/MulanPSL2
 *
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 * -------------------------------------------------------------------------
 */

// Copyright (c) Meta Platforms, Inc. and affiliates.
//
// This source code is licensed under the MIT license found in the
// LICENSE file in the root directory of this source tree.

#include "dynolog/src/tracing/IPCMonitor.h"

#include <glog/logging.h>
#include <unistd.h>

#include <cstdint>
#include <cstring>
#include <nlohmann/json.hpp>
#include <ostream>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#include "dynolog/src/LibkinetoConfigManager.h"
#include "dynolog/src/ipcfabric/Utils.h"
#include "dynolog/src/tracing/NpuStatusMessage.h"
#include "dynolog/src/utils.h"

namespace dynolog
{
namespace tracing
{
constexpr int kMaxPidNum = 10;
constexpr int kSleepUs = 10000;
constexpr int kDataMsgSleepUs = 1000;
const std::string kLibkinetoRequest = "req";
const std::string kLibkinetoContext = "ctxt";
const std::string kLibkinetoData = "data";

IPCMonitor::IPCMonitor(const std::string& ipc_fabric_name)
{
    ipc_manager_ = FabricManager::create(ipc_fabric_name);
    data_ipc_manager_ = FabricManager::create(ipc_fabric_name + "_data");
    // below ensures singleton exists
    LOG(INFO) << "Kineto config manager : active processes = "
              << LibkinetoConfigManager::getInstance()->processCount("0");
}

void IPCMonitor::release()
{
    LOG(INFO) << "Start to release IPCMonitor!";
    if (ipc_manager_)
    {
        ipc_manager_.reset();
    }

    if (data_ipc_manager_)
    {
        data_ipc_manager_.reset();
    }

    if (logger_)
    {
        logger_.reset();
    }
}

void IPCMonitor::loop()
{
    while (ipc_manager_)
    {
        if (ipc_manager_->recv())
        {
            std::unique_ptr<ipcfabric::Message> msg = ipc_manager_->retrieve_msg();
            processMsg(std::move(msg));
        }
        /* sleep override */
        usleep(kSleepUs);
    }
}

void IPCMonitor::dataLoop()
{
    while (data_ipc_manager_)
    {
        if (data_ipc_manager_->recv())
        {
            std::unique_ptr<ipcfabric::Message> msg = data_ipc_manager_->retrieve_msg();
            processDataMsg(std::move(msg));
        }
        /* sleep override */
        usleep(kDataMsgSleepUs);
    }
}

void IPCMonitor::processMsg(std::unique_ptr<ipcfabric::Message> msg)
{
    if (!ipc_manager_)
    {
        LOG(ERROR) << "Fabric Manager not initialized";
        return;
    }
    // sizeof(msg->metadata.type) = 32, well above the size of the constant
    // strings we are comparing against. memcmp is safe
    if (memcmp(  // NOLINT(facebook-security-vulnerable-memcmp)
            msg->metadata.type, kLibkinetoContext.data(), kLibkinetoContext.size()) == 0)
    {
        registerLibkinetoContext(std::move(msg));
    }
    else if (memcmp(  // NOLINT(facebook-security-vulnerable-memcmp)
                 msg->metadata.type, kLibkinetoRequest.data(), kLibkinetoRequest.size()) == 0)
    {
        getLibkinetoOnDemandRequest(std::move(msg));
    }
    else if (memcmp(  // NOLINT(facebook-security-vulnerable-memcmp)
                 msg->metadata.type, kLibkinetoTraceStatus.data(), kLibkinetoTraceStatus.size()) == 0)
    {
        updateLibkinetoStatus(std::move(msg), kLibkinetoTraceStatus);
    }
    else if (memcmp(  // NOLINT(facebook-security-vulnerable-memcmp)
                 msg->metadata.type, kLibkinetoMonitorStatus.data(), kLibkinetoMonitorStatus.size()) == 0)
    {
        updateLibkinetoStatus(std::move(msg), kLibkinetoMonitorStatus);
    }
    else
    {
        LOG(ERROR) << "TYPE UNKOWN: " << msg->metadata.type;
    }
}

void tracing::IPCMonitor::setLogger(std::unique_ptr<Logger> logger) { logger_ = std::move(logger); }

void IPCMonitor::LogData(const nlohmann::json& result)
{
    auto timestamp = result["timestamp"].get<uint64_t>();
    logger_->logUint("timestamp", timestamp);
    auto duration = result["duration"].get<uint64_t>();
    logger_->logUint("duration", duration);
    auto deviceId = result["deviceId"].get<std::uint64_t>();
    logger_->logStr("deviceId", std::to_string(deviceId));
    auto kind = result["kind"].get<std::string>();
    logger_->logStr("kind", kind);
    if (result.contains("domain") && result["domain"].is_string())
    {
        auto domain = result["domain"].get<std::string>();
        logger_->logStr("domain", domain);
    }
    if (result.contains("name") && result["name"].is_string())
    {
        auto name = result["name"].get<std::string>();
        logger_->logStr("name", name);
    }
    logger_->finalize();
}

void IPCMonitor::processDataMsg(std::unique_ptr<ipcfabric::Message> msg)
{
    if (!data_ipc_manager_)
    {
        LOG(ERROR) << "Fabric Manager not initialized";
        return;
    }
    if (memcmp(  // NOLINT(facebook-security-vulnerable-memcmp)
            msg->metadata.type, kLibkinetoData.data(), kLibkinetoData.size()) == 0)
    {
        if (msg->metadata.size == 0)
        {
            LOG(WARNING) << "Received empty data message";
            return;
        }
        std::string message = std::string((char*)msg->buf.get(), msg->metadata.size);
        try
        {
            if (!(nlohmann::json::accept(message) && CheckJsonDepth(message)))
            {
                LOG(ERROR) << "Error parsing message = " << message;
                return;
            }
            nlohmann::json result = nlohmann::json::parse(message);
            LOG(INFO) << "Received data message : " << result;
            LogData(result);
        }
        catch (const std::exception& e)
        {
            LOG(ERROR) << "Error parsing message = " << message << ", exception: " << e.what();
            return;
        }
    }
    else
    {
        LOG(ERROR) << "TYPE UNKOWN: " << msg->metadata.type;
    }
}

void IPCMonitor::getLibkinetoOnDemandRequest(std::unique_ptr<ipcfabric::Message> msg)
{
    if (!ipc_manager_)
    {
        LOG(ERROR) << "Fabric Manager not initialized";
        return;
    }
    if (msg->metadata.size < sizeof(ipcfabric::LibkinetoRequest))
    {
        LOG(ERROR) << "req receive message size is invalid: " << msg->metadata.size;
        return;
    }
    ipcfabric::LibkinetoRequest* req = (ipcfabric::LibkinetoRequest*)msg->buf.get();
    auto pid_num = req->n;
    if (pid_num <= 0)
    {
        LOG(ERROR) << "Missing pids parameter for type " << req->type;
        return;
    }
    if (pid_num > kMaxPidNum)
    {
        pid_num = kMaxPidNum;
    }
    if (msg->metadata.size < sizeof(ipcfabric::LibkinetoRequest) + pid_num * sizeof(int32_t))
    {
        LOG(ERROR) << "req receive message size is invalid: " << msg->metadata.size;
        return;
    }
    std::vector<int32_t> pids(req->pids, req->pids + pid_num);
    const std::string job_id = std::to_string(req->jobid);
    const int32_t request_pid = pids.front();
    // Rejected contexts are still tracked, but their configs are withheld.
    const bool rejected = LibkinetoConfigManager::getInstance()->shouldRejectOnDemandRequest(job_id, request_pid);
    if (rejected)
    {
        // Rate limit the warning; the count shows quota pressure.
        const auto now = std::chrono::steady_clock::now();
        constexpr auto kRejectedLogInterval = std::chrono::seconds(30);
        if (lastRejectedLogTime_ == std::chrono::steady_clock::time_point{} ||
            now - lastRejectedLogTime_ >= kRejectedLogInterval)
        {
            lastRejectedLogTime_ = now;
            LOG(WARNING) << "Withholding on-demand config from rejected libkineto context, job " << job_id << ", pid "
                         << request_pid << "; registered contexts "
                         << LibkinetoConfigManager::getInstance()->registeredContextCount();
        }
        else
        {
            VLOG(2) << "Ignoring on-demand request from rejected context " << request_pid << " for job " << job_id;
        }
    }
    dynolog::OnDemandBatch batch;
    try
    {
        batch = LibkinetoConfigManager::getInstance()->obtainOnDemandBatch(job_id, pids, req->type);
    }
    catch (const std::runtime_error& ex)
    {
        LOG(ERROR) << "Kineto config manager exception : " << ex.what();
    }
    // Empty payload while rejected; the queued config is not acked.
    const std::string payload = rejected ? std::string() : batch.payload;
    std::unique_ptr<ipcfabric::Message> ret =
        ipcfabric::Message::constructMessage<decltype(batch.payload)>(payload, kLibkinetoRequest);
    if (!ret)
    {
        LOG(ERROR) << "Failed to construct message for config: IPC sync_send fail";
        return;
    }
    if (!ipc_manager_->sync_send_to(*ret, msg->src_addr, msg->src_addr_len))
    {
        LOG(ERROR) << "Failed to return config to libkineto: IPC sync_send fail";
        return;
    }
    // Ack real payloads only; otherwise the configs are retried.
    if (!rejected && !batch.payload.empty() &&
        !LibkinetoConfigManager::getInstance()->ackOnDemandBatch(job_id, pids, req->type, batch))
    {
        LOG(WARNING) << "On-demand config batch ack failed, it will be offered again";
    }
    return;
}

void IPCMonitor::registerLibkinetoContext(std::unique_ptr<ipcfabric::Message> msg)
{
    if (!ipc_manager_)
    {
        LOG(ERROR) << "Fabric Manager not initialized";
        return;
    }
    if (msg->metadata.size < sizeof(ipcfabric::LibkinetoContext))
    {
        LOG(ERROR) << "ctxt receive message size is invalid: " << msg->metadata.size;
        return;
    }
    ipcfabric::LibkinetoContext* ctxt = (ipcfabric::LibkinetoContext*)msg->buf.get();
    int32_t size = -1;
    try
    {
        size = LibkinetoConfigManager::getInstance()->registerLibkinetoContext(std::to_string(ctxt->jobid), ctxt->pid,
                                                                               ctxt->gpu);
    }
    catch (const std::runtime_error& ex)
    {
        LOG(ERROR) << "Kineto config manager exception : " << ex.what();
    }
    if (size < 0)
    {
        // Reply with the negative value so the sender can tell rejection from a lost reply.
        LOG(WARNING) << "Rejecting libkineto context for job " << ctxt->jobid << ", pid " << ctxt->pid << ", gpu "
                     << ctxt->gpu;
    }
    std::unique_ptr<ipcfabric::Message> ret =
        ipcfabric::Message::constructMessage<decltype(size)>(size, kLibkinetoContext);
    if (!ret)
    {
        LOG(ERROR) << "Failed to construct message for ctxt: IPC sync_send fail";
        return;
    }
    if (!ipc_manager_->sync_send_to(*ret, msg->src_addr, msg->src_addr_len))
    {
        LOG(ERROR) << "Failed to send ctxt from dyno: IPC sync_send fail";
    }
    return;
}

void IPCMonitor::updateLibkinetoStatus(std::unique_ptr<ipcfabric::Message> msg, const std::string& msgType)
{
    NpuStatus status{};
    if (!decodeNpuStatus(msg->buf.get(), msg->metadata.size, status))
    {
        LOG(ERROR) << msgType << " receive message size is invalid: " << msg->metadata.size;
        return;
    }
    try
    {
        LibkinetoConfigManager::getInstance()->updateNpuStatus(status, msgType);
    }
    catch (const std::runtime_error& ex)
    {
        LOG(ERROR) << "Kineto config manager exception when updateNpuStatus: " << ex.what();
    }
}
}  // namespace tracing
}  // namespace dynolog
