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

#include "MsptiBufferPool.h"

#include <glog/logging.h>

#include <exception>

namespace dynolog_npu
{
namespace ipc_monitor
{
uint8_t *MsptiBufferPool::Acquire()
{
    if (bufferSize_ == 0 || bufferSlots_.empty())
    {
        return nullptr;
    }
    uint8_t *result = nullptr;
    bool reused = false;
    uint32_t freeSlotCount = 0;
    {
        std::lock_guard<std::mutex> lock(poolMtx_);
        size_t slotIndex = 0;
        if (!freeSlots_.empty())
        {
            slotIndex = freeSlots_.back();
            freeSlots_.pop_back();
            reused = true;
            reuseCount_++;
        }
        else
        {
            if (nextSlot_ >= bufferSlots_.size())
            {
                acquireFailCount_++;
                return nullptr;
            }
            slotIndex = nextSlot_;
            auto &slot = bufferSlots_[slotIndex];
            try
            {
                slot.buffer.assign(bufferSize_, 0);
                slotIndexByBuffer_.emplace(slot.buffer.data(), slotIndex);
            }
            catch (const std::exception &e)
            {
                std::vector<uint8_t>().swap(slot.buffer);
                acquireFailCount_++;
                LOG(ERROR) << "MsptiBufferPool Acquire failed, allocate size: " << bufferSize_
                           << ", error: " << e.what();
                return nullptr;
            }
            nextSlot_++;
            newCount_++;
        }
        BufferSlot &slot = bufferSlots_[slotIndex];
        slot.inUse = true;
        inUseCount_++;
        if (inUseCount_.load() > peakInUseCount_)
        {
            peakInUseCount_ = inUseCount_.load();
        }
        freeSlotCount = static_cast<uint32_t>(freeSlots_.size());
        result = slot.buffer.data();
    }
    VLOG(1) << "MsptiBufferPool Acquire buffer, type: " << (reused ? "reused" : "new")
            << ", freeCount: " << freeSlotCount;
    return result;
}

void MsptiBufferPool::Release(uint8_t *buffer)
{
    if (buffer == nullptr)
    {
        return;
    }
    bool unknownBuffer = false;
    bool duplicateRelease = false;
    bool released = false;
    uint32_t freeSlotCount = 0;
    {
        std::lock_guard<std::mutex> lock(poolMtx_);
        auto it = slotIndexByBuffer_.find(buffer);
        if (it == slotIndexByBuffer_.end())
        {
            unknownBuffer = true;
        }
        else
        {
            BufferSlot &slot = bufferSlots_[it->second];
            if (!slot.inUse)
            {
                duplicateRelease = true;
            }
            else
            {
                slot.inUse = false;
                inUseCount_--;
                freeSlots_.push_back(it->second);
                released = true;
                if (pendingClear_ && inUseCount_.load() == 0)
                {
                    ClearLocked();
                    freeSlotCount = 0;
                }
                else
                {
                    freeSlotCount = static_cast<uint32_t>(freeSlots_.size());
                }
            }
        }
    }
    if (unknownBuffer)
    {
        LOG(ERROR) << "MsptiBufferPool Release failed, unknown buffer";
    }
    else if (duplicateRelease)
    {
        LOG(ERROR) << "MsptiBufferPool Release failed, duplicate release";
    }
    else if (released)
    {
        VLOG(1) << "MsptiBufferPool Release buffer, freeCount: " << freeSlotCount;
    }
}

void MsptiBufferPool::Clear()
{
    std::lock_guard<std::mutex> lock(poolMtx_);
    if (inUseCount_.load() != 0)
    {
        pendingClear_ = true;
        LOG(WARNING) << "MsptiBufferPool Clear deferred, inUseCount: " << inUseCount_.load();
        return;
    }
    ClearLocked();
}

void MsptiBufferPool::CancelPendingClear()
{
    std::lock_guard<std::mutex> lock(poolMtx_);
    pendingClear_ = false;
}

void MsptiBufferPool::ClearLocked()
{
    if (newCount_ != 0 || reuseCount_ != 0 || acquireFailCount_ != 0)
    {
        LOG(INFO) << "MsptiBufferPool summary, newCount: " << newCount_ << ", reuseCount: " << reuseCount_
                  << ", peakInUse: " << peakInUseCount_ << ", acquireFailed: " << acquireFailCount_;
    }
    newCount_ = 0;
    reuseCount_ = 0;
    acquireFailCount_ = 0;
    peakInUseCount_ = 0;
    for (auto &slot : bufferSlots_)
    {
        std::vector<uint8_t>().swap(slot.buffer);
        slot.inUse = false;
    }
    freeSlots_.clear();
    slotIndexByBuffer_.clear();
    nextSlot_ = 0;
    pendingClear_ = false;
}
}  // namespace ipc_monitor
}  // namespace dynolog_npu
