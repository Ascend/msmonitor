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
#ifndef IPC_MONITOR_THREAD_H
#define IPC_MONITOR_THREAD_H

#include <pthread.h>
#include <sys/prctl.h>

#include <csignal>
#include <string>

#include "utils.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
class Thread
{
   public:
    Thread() : is_alive_(false), pid_(0), thread_name_("IPCMonitor") {}

    ~Thread()
    {
        if (is_alive_)
        {
            (void)pthread_cancel(pid_);
            (void)pthread_join(pid_, nullptr);
        }
    }

    void SetThreadName(const std::string &name)
    {
        if (!name.empty())
        {
            thread_name_ = name;
        }
    }

    std::string GetThreadName() { return thread_name_; }

    int Start()
    {
        int ret = pthread_create(&pid_, nullptr, Execute, ReinterpretConvert<void *>(this));
        is_alive_ = (ret == 0) ? true : false;
        return ret;
    }

    int Stop() { return Join(); }

    int Join()
    {
        int ret = pthread_join(pid_, nullptr);
        is_alive_ = (ret == 0) ? false : true;
        return ret;
    }

   private:
    static void *Execute(void *args)
    {
        Thread *thr = ReinterpretConvert<Thread *>(args);
        prctl(PR_SET_NAME, ReinterpretConvert<unsigned long>(thr->GetThreadName().data()));
        thr->Run();
        return nullptr;
    }
    virtual void Run() = 0;

   private:
    bool is_alive_;
    pthread_t pid_;
    std::string thread_name_;
};
}  // namespace ipc_monitor
}  // namespace dynolog_npu
#endif  // IPC_MONITOR_THREAD_H
