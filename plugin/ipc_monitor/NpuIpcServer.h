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

// IPC 服务端：与 PTA 侧 IpcClient 的收发方向严格对齐。
//   bind   $HOME/<base>[_<uid>].sock   路径名 SOCK_DGRAM，由本端创建
//   收包   PTA 发往上述路径名，本端按 Metadata 两段式读取
//   回包   发往 PTA 绑定的抽象地址 @<src>
class NpuIpcServer
{
   public:
    explicit NpuIpcServer(const std::string &baseName = DYNO_IPC_NAME);
    ~NpuIpcServer() = default;

    NpuIpcServer(const NpuIpcServer &) = delete;
    NpuIpcServer &operator=(const NpuIpcServer &) = delete;

    // 非阻塞取一条消息，成功时填充 type/payload/src
    bool PollOnce(std::string &type, std::string &payload, std::string &src);

    // 以 type 把 payload 回给 src（抽象地址）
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
