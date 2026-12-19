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
#pragma once

#include <condition_variable>
#include <deque>
#include <mutex>
#include <utility>

#include "ProcessTypes.h"

namespace msmonitor::process
{

// Bounded queue with backpressure. Close wakes waiters while allowing queued steps to drain.
class StepQueue
{
   public:
    explicit StepQueue(std::size_t capacity) : capacity_(capacity) {}

    using Task = std::function<void()>;

    bool Push(Task task)
    {
        std::unique_lock<std::mutex> lock(mutex_);
        changed_.wait(lock, [&] { return closed_ || items_.size() < capacity_; });
        if (closed_)
        {
            return false;
        }
        items_.push_back(std::move(task));
        changed_.notify_all();
        return true;
    }

    Task Pop()
    {
        std::unique_lock<std::mutex> lock(mutex_);
        changed_.wait(lock, [&] { return closed_ || !items_.empty(); });
        if (items_.empty())
        {
            return {};
        }
        auto step = std::move(items_.front());
        items_.pop_front();
        changed_.notify_all();
        return step;
    }

    void Close()
    {
        std::lock_guard<std::mutex> lock(mutex_);
        closed_ = true;
        changed_.notify_all();
    }

    // A failed consumer cannot drain the remaining tasks or their captured steps.
    void Cancel()
    {
        std::lock_guard<std::mutex> lock(mutex_);
        closed_ = true;
        items_.clear();
        changed_.notify_all();
    }

   private:
    std::size_t capacity_;
    std::mutex mutex_;
    std::condition_variable changed_;
    std::deque<Task> items_;
    bool closed_{false};
};

}  // namespace msmonitor::process
