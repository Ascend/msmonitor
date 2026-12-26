/*
 * -------------------------------------------------------------------------
 * This file is part of the MindStudio project.
 * Copyright (c) 2026 Huawei Technologies Co.,Ltd.
 *
 * MindStudio is licensed under Mulan PSL v2.
 *
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *          http://license.coscl.org.cn/MulanPSL2
 *
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 * -------------------------------------------------------------------------
 */
#ifndef MSPTI_BUFFER_POOL_H
#define MSPTI_BUFFER_POOL_H

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <mutex>
#include <unordered_map>
#include <vector>

namespace dynolog_npu
{
namespace ipc_monitor
{
class MsptiBufferPool
{
   public:
    MsptiBufferPool(size_t bufferSize, uint32_t maxBufferCount) : bufferSize_(bufferSize), bufferSlots_(maxBufferCount)
    {
        freeSlots_.reserve(maxBufferCount);
        slotIndexByBuffer_.reserve(maxBufferCount);
    }
    ~MsptiBufferPool() = default;
    MsptiBufferPool(const MsptiBufferPool &) = delete;
    MsptiBufferPool &operator=(const MsptiBufferPool &) = delete;

    uint8_t *Acquire();
    void Release(uint8_t *buffer);
    void Clear();
    void CancelPendingClear();
    uint32_t InUseCount() const { return inUseCount_.load(); }
    size_t BufferSize() const { return bufferSize_; }

   private:
    struct BufferSlot
    {
        std::vector<uint8_t> buffer;
        bool inUse{false};
    };

    void ClearLocked();

    size_t bufferSize_;
    std::mutex poolMtx_;
    std::vector<BufferSlot> bufferSlots_;
    std::vector<size_t> freeSlots_;
    std::unordered_map<uint8_t *, size_t> slotIndexByBuffer_;
    size_t nextSlot_{0};
    bool pendingClear_{false};
    uint64_t newCount_{0};
    uint64_t reuseCount_{0};
    uint64_t acquireFailCount_{0};
    uint64_t peakInUseCount_{0};
    std::atomic<uint32_t> inUseCount_{0};
};
}  // namespace ipc_monitor
}  // namespace dynolog_npu

#endif  // MSPTI_BUFFER_POOL_H
