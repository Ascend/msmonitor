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
#include "NpuIpcClient.h"

#include <glog/logging.h>

#include <cstring>

#include "utils.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace
{
// Bound on registration replies consumed by one poll.
constexpr int kMaxContextRepliesPerPoll = 8;
}  // namespace

std::string IpcClient::GetDynoIpcName(const std::string &suffix)
{
    auto hostUid = GetHostUid();
    auto ipcName = (hostUid.empty() ? DYNO_IPC_NAME + suffix : DYNO_IPC_NAME + suffix + "_" + hostUid);
    return ipcName;
}

IpcClient::IpcClient()
{
    // GetDynoIpcName() logs, so initialize glog before constructing the name.
    InitMsMonitorLog();
    ipcName_ = GetDynoIpcName();
}

bool IpcClient::Init()
{
    pids_ = GetPids();
    return true;
}

bool IpcClient::RegisterInstance(int32_t npu)
{
    NpuContext context{npu, getpid(), JOB_ID};
    std::unique_ptr<Message> message = Message::ConstructMessage<decltype(context)>(context, MSG_TYPE_CONTEXT);
    try
    {
        if (!SyncSendMessage(*message, ipcName_))
        {
            LOG(WARNING) << "Failed to send register ctxt for pid " << context.pid << " with dyno";
            return false;
        }
    }
    catch (const std::exception &e)
    {
        LOG(WARNING) << "Error when SyncSendMessage: " << e.what();
        return false;
    }
    LOG(INFO) << "Resigter pid " << context.pid << " for dynolog success!";
    return true;
}

bool IpcClient::SendNpuStatus(const NpuStatus &status, const std::string &msgType)
{
    std::unique_ptr<Message> message = Message::ConstructMessage(status, msgType);
    try
    {
        if (!SyncSendMessage(*message, ipcName_))
        {
            LOG(WARNING) << "Failed to send msmonitor status for pid " << status.pid << " with dyno";
            return false;
        }
    }
    catch (const std::exception &e)
    {
        LOG(WARNING) << "Error when SyncSendMessage: " << e.what();
        return false;
    }
    return true;
}

std::string IpcClient::IpcClientNpuConfig()
{
    auto size = pids_.size();
    auto *req = ReinterpretConvert<NpuRequest *>(malloc(sizeof(NpuRequest) + sizeof(int32_t) * size));
    if (req == nullptr)
    {
        LOG(ERROR) << " Malloc for NpuRequest failed !";
        return "";
    }
    req->type = DYNO_IPC_TYPE;
    req->pidSize = size;
    req->jobId = JOB_ID;
    for (size_t i = 0; i < size; i++)
    {
        req->pids[i] = pids_[i];
    }
    std::unique_ptr<Message> message;
    try
    {
        message = Message::ConstructMessage<NpuRequest, int32_t>(*req, MSG_TYPE_REQUEST, size);
    }
    catch (const std::exception &e)
    {
        LOG(ERROR) << "ConstructMessage failed: " << e.what();
        free(req);
        req = nullptr;
        throw;
    }
    if (!message || !SyncSendMessage(*message, ipcName_))
    {
        LOG(WARNING) << "Failed to send config to dyno server";
        free(req);
        req = nullptr;
        return "";
    }
    free(req);
    req = nullptr;
    message = PollRecvMessage(MAX_IPC_RETRIES, MAX_SLEEP_US);
    // Consume registration replies so they are not returned as config.
    for (int i = 0; message && i < kMaxContextRepliesPerPoll && IsContextReply(*message); ++i)
    {
        HandleContextReply(*message);
        message = PollRecvMessage(MAX_IPC_RETRIES, MAX_SLEEP_US);
    }
    if (!message || IsContextReply(*message))
    {
        LOG(WARNING) << "Failed to receive on-demand config";
        return "";
    }
    if (message->metadata.size == 0)
    {
        return "";
    }
    if (registrationRejected_)
    {
        // Non-empty payload: dynolog no longer treats us as rejected.
        LOG(WARNING) << "Received on-demand config while local registration is marked rejected; accepting it";
    }
    std::string res = std::string(ReinterpretConvert<char *>(message->buf.get()), message->metadata.size);
    return res;
}

bool IpcClient::IsContextReply(const Message &message)
{
    return std::strncmp(message.metadata.type, MSG_TYPE_CONTEXT.c_str(), sizeof(message.metadata.type)) == 0;
}

bool IpcClient::HandleContextReply(const Message &message)
{
    int32_t registered = 0;
    if (!message.buf || message.metadata.size != sizeof(registered))
    {
        LOG(ERROR) << "Malformed libkineto context reply from dynolog, size=" << message.metadata.size;
        return false;
    }
    if (memcpy_s(&registered, sizeof(registered), message.buf.get(), sizeof(registered)) != EOK)
    {
        LOG(ERROR) << "Failed to read libkineto context reply from dynolog";
        return false;
    }
    if (registered < 0)
    {
        registrationRejected_ = true;
        LOG(ERROR) << "Dynolog rejected libkineto context registration: the register quota is full";
        return false;
    }
    registrationRejected_ = false;
    LOG(INFO) << "Registered libkineto context with dynolog, " << registered << " process(es) on this device";
    return true;
}

std::unique_ptr<Message> IpcClient::ReceiveMessage()
{
    std::lock_guard<std::mutex> wguard(dequeLock_);
    if (msgDynoDeque_.empty())
    {
        return nullptr;
    }
    std::unique_ptr<Message> message = std::move(msgDynoDeque_.front());
    msgDynoDeque_.pop_front();
    return message;
}

bool IpcClient::SyncSendMessage(const Message &message, const std::string &destName, int numRetry, int seepTimeUs)
{
    if (destName.empty())
    {
        LOG(WARNING) << "Can not send to empty socket name!";
        return false;
    }
    int i = 0;
    std::vector<NpuPayLoad> npuPayLoad{NpuPayLoad(sizeof(struct Metadata), (void *)&message.metadata),
                                       NpuPayLoad(message.metadata.size, message.buf.get())};
    try
    {
        auto ctxt = ep_.BuildSendNpuCtxt(destName, npuPayLoad, std::vector<int>());
        while (!ep_.TrySendMessage(*ctxt) && i < numRetry)
        {
            i++;
            usleep(seepTimeUs);
            seepTimeUs *= 2;  // 2: double sleep time
        }
    }
    catch (const std::exception &e)
    {
        LOG(ERROR) << "Error when SyncSendMessage: " << e.what();
        return false;
    }
    return i < numRetry;
}

bool IpcClient::Recv()
{
    try
    {
        Metadata recvMetadata;
        std::vector<NpuPayLoad> PeekNpuPayLoad{NpuPayLoad(sizeof(struct Metadata), &recvMetadata)};
        auto peekCtxt = ep_.BuildNpuRcvCtxt(PeekNpuPayLoad);
        bool successFlag = false;
        try
        {
            successFlag = ep_.TryPeekMessage(*peekCtxt);
        }
        catch (std::exception &e)
        {
            LOG(ERROR) << "Error when TryPeekMessage: " << e.what();
            return false;
        }
        if (successFlag)
        {
            if (recvMetadata.size > MAX_IPC_MESSAGE_SIZE)
            {
                LOG(ERROR) << "Received message size " << recvMetadata.size << " exceeds maximum "
                           << MAX_IPC_MESSAGE_SIZE << ", message will be ignored";
                (void)ep_.TryRcvMessage(*peekCtxt);
                return false;
            }
            std::unique_ptr<Message> npuMessage = std::make_unique<Message>(Message());
            npuMessage->metadata = recvMetadata;
            npuMessage->buf = std::make_unique<unsigned char[]>(recvMetadata.size);
            auto srcName = ep_.GetName(*peekCtxt, false);
            if (srcName == nullptr)
            {
                LOG(ERROR) << "Failed to get source name from peek context";
                (void)ep_.TryRcvMessage(*peekCtxt);
                return false;
            }
            npuMessage->src = std::string(srcName);
            std::vector<NpuPayLoad> npuPayLoad{NpuPayLoad(sizeof(struct Metadata), (void *)&npuMessage->metadata),
                                               NpuPayLoad(recvMetadata.size, npuMessage->buf.get())};
            auto recvCtxt = ep_.BuildNpuRcvCtxt(npuPayLoad);
            try
            {
                successFlag = ep_.TryRcvMessage(*recvCtxt);
            }
            catch (std::exception &e)
            {
                LOG(ERROR) << "Error when TryRecvMsg: " << e.what();
                return false;
            }
            if (successFlag)
            {
                std::lock_guard<std::mutex> wguard(dequeLock_);
                msgDynoDeque_.push_back(std::move(npuMessage));
                return true;
            }
        }
    }
    catch (std::exception &e)
    {
        LOG(ERROR) << "Error in Recv(): " << e.what();
        return false;
    }
    return false;
}

std::unique_ptr<Message> IpcClient::PollRecvMessage(int maxRetry, int sleeTimeUs)
{
    for (int i = 0; i < maxRetry; i++)
    {
        if (Recv())
        {
            return ReceiveMessage();
        }
        usleep(sleeTimeUs);
    }
    return nullptr;
}
}  // namespace ipc_monitor
}  // namespace dynolog_npu
