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
#ifndef NPU_IPC_SERVER_H
#define NPU_IPC_SERVER_H

#include <string>

#include "NpuIpcClient.h"

namespace dynolog_npu
{
namespace ipc_monitor
{

// IPC server: strictly aligned with the send/receive directions of IpcClient on the PTA side.
//   bind   $HOME/<base>[_<uid>].sock   pathname SOCK_DGRAM, created by this side
//   recv   PTA sends to the above pathname; this side reads it in two stages via Metadata
//   reply  sent to the abstract address @<src> bound by PTA
class NpuIpcServer
{
   public:
    explicit NpuIpcServer(const std::string &baseName = DYNO_IPC_NAME);
    ~NpuIpcServer() = default;

    NpuIpcServer(const NpuIpcServer &) = delete;
    NpuIpcServer &operator=(const NpuIpcServer &) = delete;

    // Non-blocking retrieval of one message; fills type/payload/src on success
    bool PollOnce(std::string &type, std::string &payload, std::string &src);

    // Send payload back to src (abstract address) with type
    bool Reply(const std::string &src, const std::string &type, const std::string &payload);

    const std::string &Name() const { return name_; }

   private:
    static std::string MakeName(const std::string &baseName);

    std::string name_;
    NpuIpcEndPoint<0> ep_;
};

}  // namespace ipc_monitor
}  // namespace dynolog_npu

#endif  // NPU_IPC_SERVER_H
