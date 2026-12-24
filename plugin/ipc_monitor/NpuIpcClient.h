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
#ifndef NPU_IPC_CLIENT_H
#define NPU_IPC_CLIENT_H

#include <deque>
#include <memory>
#include <mutex>
#include <string>
#include <unordered_map>

#include "NpuIpcEndPoint.h"
#include "securec.h"
#include "utils.h"

namespace dynolog_npu
{
namespace ipc_monitor
{

constexpr int TYPE_SIZE = 32;
constexpr int JOB_ID = 0;
constexpr const int DYNO_IPC_TYPE = 3;
constexpr const int MAX_IPC_RETRIES = 5;
constexpr const int MAX_SLEEP_US = 10000;
constexpr size_t MAX_IPC_MESSAGE_SIZE = 4096;
const std::string DYNO_IPC_NAME = "dynolog";
const std::string MSG_TYPE_REQUEST = "req";
const std::string MSG_TYPE_CONTEXT = "ctxt";
const std::string MSG_TYPE_TRACE_STATUS = "npuTraceStatus";
const std::string MSG_TYPE_MONITOR_STATUS = "npuMonitorStatus";
const std::string MSG_TYPE_DATA = "data";

enum PROFILER_STATUS : int32_t
{
    UNINITIALIZED = -1,
    IDLE = 0,
    RUNNING = 1,
    READY = 2,
};

// 状态上报信息
const std::string PROFILER_STATUS = "profiler_status";
const std::string CURRENT_STEP = "current_step";
const std::string START_STEP = "start_step";
const std::string STOP_STEP = "stop_step";
const std::string TRACE_ID = "trace_id";
const std::string QUEUE_DEPTH = "queue_depth";
const std::string REJECTED = "rejected";

struct NpuRequest
{
    int type;
    int pidSize;
    int64_t jobId;
    int32_t pids[0];
};

struct NpuContext
{
    int32_t npu;
    pid_t pid;
    int64_t jobId;
};

struct NpuStatus
{
    int32_t status = -1;
    int32_t currentStep = -1;
    int32_t startStep = -1;
    int32_t stopStep = -1;
    pid_t pid = GetProcessId();
    int64_t jobId = JOB_ID;
    char traceId[40] = "";
    int32_t queueDepth = 0;
    int32_t rejected = 0;
    // Append-only; keep in sync with dynolog's LibkinetoConfigManager.h.
    int32_t extended = 0;  // 1 when trace_id/queue_depth/rejected were reported
    int32_t device = -1;   // NPU device id
};

struct Metadata
{
    size_t size = 0;
    char type[TYPE_SIZE] = "";
};

struct Message
{
    Metadata metadata;
    std::unique_ptr<unsigned char[]> buf;
    std::string src;
    template <class T>
    static std::unique_ptr<Message> ConstructMessage(const T &data, const std::string &type)
    {
        std::unique_ptr<Message> ipcNpuMessage = std::make_unique<Message>(Message());
        if (type.size() + 1 > sizeof(ipcNpuMessage->metadata.type))
        {
            throw std::runtime_error("Type string is too long to fit in metadata.type" + IPC_ERROR(ErrCode::PARAM));
        }
        if (memcpy_s(ipcNpuMessage->metadata.type, sizeof(ipcNpuMessage->metadata.type), type.c_str(),
                     type.size() + 1) != EOK)
        {
            throw std::runtime_error("memcpy_s failed" + IPC_ERROR(ErrCode::MEMORY));
        }
#if __cplusplus >= 201703L
        if constexpr (std::is_same<std::string, T>::value == true)
        {
            ipcNpuMessage->metadata.size = data.size();
            ipcNpuMessage->buf = std::make_unique<unsigned char[]>(ipcNpuMessage->metadata.size);
            if (memcpy_s(ipcNpuMessage->buf.get(), ipcNpuMessage->metadata.size, data.c_str(), data.size()) != EOK)
            {
                throw std::runtime_error("memcpy_s failed" + IPC_ERROR(ErrCode::MEMORY));
            }
            return ipcNpuMessage;
        }
#endif
        static_assert(std::is_trivially_copyable<T>::value);
        ipcNpuMessage->metadata.size = sizeof(data);
        ipcNpuMessage->buf = std::make_unique<unsigned char[]>(ipcNpuMessage->metadata.size);
        if (memcpy_s(ipcNpuMessage->buf.get(), ipcNpuMessage->metadata.size, &data, sizeof(data)) != EOK)
        {
            throw std::runtime_error("memcpy_s failed" + IPC_ERROR(ErrCode::MEMORY));
        }
        return ipcNpuMessage;
    }

    template <class T, class U>
    static std::unique_ptr<Message> ConstructMessage(const T &data, const std::string &type, int n)
    {
        std::unique_ptr<Message> ipcNpuMessage = std::make_unique<Message>(Message());
        if (type.size() + 1 > sizeof(ipcNpuMessage->metadata.type))
        {
            throw std::runtime_error("Type string is too long to fit in metadata.type" + IPC_ERROR(ErrCode::PARAM));
        }
        if (memcpy_s(ipcNpuMessage->metadata.type, sizeof(ipcNpuMessage->metadata.type), type.c_str(),
                     type.size() + 1) != EOK)
        {
            throw std::runtime_error("memcpy_s failed" + IPC_ERROR(ErrCode::MEMORY));
        }
        static_assert(std::is_trivially_copyable<T>::value);
        static_assert(std::is_trivially_copyable<U>::value);
        ipcNpuMessage->metadata.size = sizeof(data) + sizeof(U) * n;
        ipcNpuMessage->buf = std::make_unique<unsigned char[]>(ipcNpuMessage->metadata.size);
        if (memcpy_s(ipcNpuMessage->buf.get(), ipcNpuMessage->metadata.size, &data, ipcNpuMessage->metadata.size) !=
            EOK)
        {
            throw std::runtime_error("memcpy_s failed" + IPC_ERROR(ErrCode::MEMORY));
        }
        return ipcNpuMessage;
    }

    static std::unique_ptr<Message> ConstructStrMessage(const std::string &data, const std::string &type)
    {
        std::unique_ptr<Message> ipcNpuMessage = std::make_unique<Message>(Message());
        if (type.size() + 1 > sizeof(ipcNpuMessage->metadata.type))
        {
            throw std::runtime_error("Type string is too long to fit in metadata.type" + IPC_ERROR(ErrCode::PARAM));
        }
        if (memcpy_s(ipcNpuMessage->metadata.type, sizeof(ipcNpuMessage->metadata.type), type.c_str(),
                     type.size() + 1) != EOK)
        {
            throw std::runtime_error("memcpy_s failed" + IPC_ERROR(ErrCode::MEMORY));
        }
        ipcNpuMessage->metadata.size = data.size();
        ipcNpuMessage->buf = std::make_unique<unsigned char[]>(ipcNpuMessage->metadata.size);
        if (memcpy_s(ipcNpuMessage->buf.get(), ipcNpuMessage->metadata.size, data.c_str(), data.size()) != EOK)
        {
            throw std::runtime_error("memcpy_s failed" + IPC_ERROR(ErrCode::MEMORY));
        }
        return ipcNpuMessage;
    }
};

class IpcClient
{
   public:
    IpcClient(const IpcClient &) = delete;
    IpcClient &operator=(const IpcClient &) = delete;
    IpcClient();
    bool Init();
    bool RegisterInstance(int32_t npu);
    bool SendNpuStatus(const NpuStatus &status, const std::string &msgType);
    std::string IpcClientNpuConfig();
    bool SyncSendMessage(const Message &message, const std::string &destName, int numRetry = 10,
                         int seepTimeUs = 10000);
    static std::string GetDynoIpcName(const std::string &suffix = "");
    // Whether dynolog rejected the last context registration.
    bool IsRegistrationRejected() const { return registrationRejected_; }

   private:
    std::string ipcName_;
    std::vector<int32_t> pids_;
    NpuIpcEndPoint<0> ep_{"dynoconfigclient" + GenerateUuidV4()};
    std::mutex dequeLock_;
    std::deque<std::unique_ptr<Message>> msgDynoDeque_;
    std::unique_ptr<Message> ReceiveMessage();
    bool Recv();
    std::unique_ptr<Message> PollRecvMessage(int maxRetry, int sleeTimeUs);
    // Registration replies share the config socket.
    static bool IsContextReply(const Message &message);
    bool HandleContextReply(const Message &message);
    bool registrationRejected_ = false;
};
}  // namespace ipc_monitor
}  // namespace dynolog_npu

#endif  // NPU_IPC_CLIENT_H
