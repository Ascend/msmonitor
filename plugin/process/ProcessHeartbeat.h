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
#include <cstdint>
#include <filesystem>
#include <map>
#include <mutex>
#include <string>
#include <thread>

#include "ProcessRunner.h"
#include "metric/PrometheusRemoteWrite.h"

namespace msmonitor::process_runner
{
// One Remote Write per node and interval, including while no rank has completed a step.
class ProcessHeartbeat final
{
   public:
    using RankFiles = std::map<std::int64_t, std::filesystem::path>;

    explicit ProcessHeartbeat(const RunnerConfig &config);
    ~ProcessHeartbeat();
    void Update(RankFiles files);

   private:
    struct InputActivity
    {
        std::filesystem::path path;
        std::uintmax_t size{};
        std::chrono::steady_clock::time_point activeUntil{std::chrono::steady_clock::time_point::min()};
    };

    void Run();
    void Send(const RankFiles &files);

    std::string job_;
    std::string nodeIp_;
    std::chrono::milliseconds freshness_;
    process::PrometheusRemoteWrite transport_;
    std::map<std::int64_t, InputActivity> activity_;
    std::mutex mutex_;
    std::condition_variable wake_;
    RankFiles files_;
    bool stopping_{false};
    std::thread thread_;
};
}  // namespace msmonitor::process_runner
