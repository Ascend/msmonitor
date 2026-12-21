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
#include "NpuIpcServer.h"

#include <algorithm>
#include <cstring>
#include <vector>

namespace dynolog_npu
{
namespace ipc_monitor
{

std::string NpuIpcServer::MakeName(const std::string &baseName)
{
    // Must use the same rule as IpcClient::GetDynoIpcName(), otherwise the PTA side cannot find the socket file
    auto hostUid = GetHostUid();
    return hostUid.empty() ? baseName : baseName + "_" + hostUid;
}

NpuIpcServer::NpuIpcServer(const std::string &baseName) : name_(MakeName(baseName)), ep_(MakeName(baseName), false) {}

bool NpuIpcServer::PollOnce(std::string &type, std::string &payload, std::string &src)
{
    try
    {
        Metadata metadata;
        std::vector<NpuPayLoad> peekLoad{NpuPayLoad(sizeof(struct Metadata), &metadata)};
        auto peekCtxt = ep_.BuildNpuRcvCtxt(peekLoad);
        if (!ep_.TryPeekMessage(*peekCtxt))
        {
            return false;
        }
        if (metadata.size > MAX_IPC_MESSAGE_SIZE)
        {
            // MSG_PEEK does not consume the message; only the header length is probed here. If it exceeds the limit,
            // drain this message, otherwise the next MSG_PEEK sees the same frame and the server stays stuck on the
            // bad message. The buffer uses the fixed upper limit: do not allocate by metadata.size and do not
            // receive in a loop -- SOCK_DGRAM consumes the whole message in one recv, and the kernel truncates and
            // drops the tail that does not fit.
            std::vector<char> drain(MAX_IPC_MESSAGE_SIZE);
            std::vector<NpuPayLoad> drainLoad{NpuPayLoad(drain.size(), drain.data())};
            auto drainCtxt = ep_.BuildNpuRcvCtxt(drainLoad);
            ep_.TryRcvMessage(*drainCtxt);
            return false;
        }

        // PTA binds an abstract address on its side; src is taken from sun_path + 1.
        // GetName throws for non-abstract sources, so this message must be consumed before returning;
        // otherwise MSG_PEEK keeps seeing the same frame and the server hangs on the same message.
        const char *srcName = nullptr;
        size_t srcLen = 0;
        try
        {
            srcName = ep_.GetName(*peekCtxt, true);
            if (srcName != nullptr)
            {
                // Abstract addresses have no trailing '\0'; truncate according to the kernel-filled msg_namelen,
                // otherwise std::string would keep reading uninitialized bytes in sun_path and get a dirty address.
                const size_t prefix = sizeof(sa_family_t) + 1;
                if (peekCtxt->msghdr.msg_namelen > prefix)
                {
                    srcLen = peekCtxt->msghdr.msg_namelen - prefix;
                    // The peer's SetSocketAdress addrlen includes the trailing '\0'; the kernel copies it back as-is.
                    // Strip it here, otherwise src does not match the client name and the reply address has an extra
                    // byte.
                    if (srcLen > 0 && srcName[srcLen - 1] == '\0')
                    {
                        --srcLen;
                    }
                }
                else
                {
                    srcLen = std::strlen(srcName);
                }
            }
        }
        catch (const std::exception &)
        {
            srcName = nullptr;
        }
        if (srcName == nullptr)
        {
            (void)ep_.TryRcvMessage(*peekCtxt);
            return false;
        }
        src.assign(srcName, srcLen);

        std::vector<unsigned char> buf(metadata.size);
        std::vector<NpuPayLoad> recvLoad{NpuPayLoad(sizeof(struct Metadata), &metadata),
                                         NpuPayLoad(metadata.size, buf.data())};
        auto recvCtxt = ep_.BuildNpuRcvCtxt(recvLoad);
        if (!ep_.TryRcvMessage(*recvCtxt))
        {
            return false;
        }

        type = std::string(metadata.type, strnlen(metadata.type, TYPE_SIZE));
        payload.clear();
        if (!buf.empty())
        {
            payload.assign(ReinterpretConvert<const char *>(buf.data()), buf.size());
        }
        return true;
    }
    catch (const std::exception &)
    {
        return false;
    }
}

bool NpuIpcServer::Reply(const std::string &src, const std::string &type, const std::string &payload)
{
    if (src.empty() || type.empty() || type.size() + 1 > TYPE_SIZE || payload.size() > MAX_IPC_MESSAGE_SIZE)
    {
        return false;
    }
    Metadata metadata;
    if (memset_s(&metadata, sizeof(metadata), 0, sizeof(metadata)) != EOK)
    {
        return false;
    }
    metadata.size = payload.size();
    if (memcpy_s(metadata.type, sizeof(metadata.type), type.c_str(), type.size() + 1) != EOK)
    {
        return false;
    }

    std::vector<NpuPayLoad> loads{NpuPayLoad(sizeof(struct Metadata), &metadata),
                                  NpuPayLoad(payload.size(), const_cast<char *>(payload.data()))};
    try
    {
        auto ctxt = ep_.BuildSendNpuCtxt(src, loads, std::vector<int>(), true);
        return ep_.TrySendMessage(*ctxt);
    }
    catch (const std::exception &)
    {
        return false;
    }
}

}  // namespace ipc_monitor
}  // namespace dynolog_npu
