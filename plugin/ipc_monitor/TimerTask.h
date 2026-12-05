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
#ifndef TIMER_TASK_H
#define TIMER_TASK_H

#include <glog/logging.h>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <mutex>
#include <thread>

namespace dynolog_npu
{
namespace ipc_monitor
{
class TimerTask
{
   public:
    TimerTask(const std::string& name, int interval)
        : interval(interval), name(name), manual_trigger(false), running(false)
    {
    }

    virtual ~TimerTask() { Stop(); }

    void Run()
    {
        if (running)
        {
            LOG(ERROR) << name << " Timer task is already running.";
            return;
        }
        running = true;
        taskThread = std::thread(&TimerTask::TaskRun, this);
    }

    void Trigger()
    {
        std::unique_lock<std::mutex> lock(cv_mutex);
        manual_trigger = true;
        if (running.load())
        {
            cv.notify_one();
        }
    }

    // 停止定时任务
    void Stop()
    {
        if (!running)
        {
            LOG(WARNING) << name << " Timer task is not running.";
            return;
        }

        running = false;
        cv.notify_one();
        if (taskThread.joinable())
        {
            taskThread.join();
        }
    }

    void SetInterval(int intervalTimes) { interval.store(intervalTimes); }

    virtual void RunPreTask() {};
    virtual void RunPostTask() {};
    virtual void ExecuteTask() = 0;
    bool IsRunning() { return running.load(); }

   private:
    // 定时任务线程函数
    void TaskRun()
    {
        LOG(INFO) << name << " Timer task started.";
        RunPreTask();
        while (running)
        {
            std::unique_lock<std::mutex> lock(cv_mutex);
            if (interval.load())
            {
                cv.wait_for(lock, std::chrono::seconds(interval.load()), [&] { return manual_trigger || !running; });
            }
            else
            {
                cv.wait(lock, [&] { return manual_trigger || !running; });
            }
            if (!running)
            {
                break;
            }
            if (manual_trigger)
            {
                manual_trigger = false;
            }
            if (running)
            {
                ExecuteTask();
            }
        }
        RunPostTask();
        LOG(INFO) << name << " Timer task stopped.";
    }

    std::atomic<int> interval;
    std::string name;
    std::condition_variable cv;
    std::mutex cv_mutex;
    std::atomic<bool> manual_trigger;
    std::atomic<bool> running;
    std::thread taskThread;
};
}  // namespace ipc_monitor
}  // namespace dynolog_npu
#endif  // TIMER_TASK_H
