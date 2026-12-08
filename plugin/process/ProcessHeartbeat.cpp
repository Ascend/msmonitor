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
#include "ProcessHeartbeat.h"

#include <arpa/inet.h>
#include <glog/logging.h>
#include <ifaddrs.h>
#include <net/if.h>

#include <algorithm>
#include <cerrno>
#include <memory>
#include <utility>

namespace msmonitor::process_runner
{
namespace
{
constexpr std::chrono::seconds HEARTBEAT_INTERVAL{15};
constexpr std::chrono::milliseconds MIN_INPUT_FRESHNESS{60000};

std::string NodeAddress()
{
    ifaddrs *interfaces = nullptr;
    if (getifaddrs(&interfaces) != 0)
    {
        const int error = errno;
        LOG(WARNING) << "Cannot enumerate network interfaces for processor heartbeat, errno: " << error;
        return {};
    }
    char address[INET6_ADDRSTRLEN]{};
    std::unique_ptr<ifaddrs, decltype(&freeifaddrs)> guard(interfaces, freeifaddrs);
    // Prefer a non-loopback IPv4 address, then a non-link-local IPv6 address.
    for (const int family : {AF_INET, AF_INET6})
    {
        for (const auto *it = interfaces; it; it = it->ifa_next)
        {
            if (!it->ifa_addr || it->ifa_addr->sa_family != family || !(it->ifa_flags & IFF_UP) ||
                (it->ifa_flags & IFF_LOOPBACK))
            {
                continue;
            }
            const void *ip;
            if (family == AF_INET)
            {
                ip = &reinterpret_cast<const sockaddr_in *>(it->ifa_addr)->sin_addr;
            }
            else
            {
                const auto &v6 = reinterpret_cast<const sockaddr_in6 *>(it->ifa_addr)->sin6_addr;
                if (IN6_IS_ADDR_LINKLOCAL(&v6))
                {
                    continue;
                }
                ip = &v6;
            }
            if (inet_ntop(family, ip, address, sizeof(address)) != nullptr)
            {
                return address;
            }
        }
    }
    LOG(WARNING) << "No active interface with a node IP for the processor heartbeat";
    return {};
}
}  // namespace

ProcessHeartbeat::ProcessHeartbeat(const RunnerConfig &config)
    : job_(config.jobId),
      nodeIp_(NodeAddress()),
      freshness_(std::max(MIN_INPUT_FRESHNESS, config.jsonlDumpInterval * 3)),
      transport_(config.remoteWriteUrl, config.token, config.caFile)
{
    if (!nodeIp_.empty())
    {
        thread_ = std::thread([this] { Run(); });
    }
}

ProcessHeartbeat::~ProcessHeartbeat()
{
    {
        std::lock_guard<std::mutex> lock(mutex_);
        stopping_ = true;
    }
    wake_.notify_one();
    if (thread_.joinable())
    {
        thread_.join();
    }
}

void ProcessHeartbeat::Update(RankFiles files)
{
    std::lock_guard<std::mutex> lock(mutex_);
    files_ = std::move(files);
}

void ProcessHeartbeat::Run()
{
    std::unique_lock<std::mutex> lock(mutex_);
    while (!stopping_)
    {
        const auto next = std::chrono::steady_clock::now() + HEARTBEAT_INTERVAL;
        auto files = files_;
        lock.unlock();
        try
        {
            Send(files);
        }
        catch (const std::exception &e)
        {
            LOG(WARNING) << "Process heartbeat failed: " << e.what();
        }
        lock.lock();
        wake_.wait_until(lock, next, [this] { return stopping_; });
    }
}

void ProcessHeartbeat::Send(const RankFiles &files)
{
    const auto now = std::chrono::steady_clock::now();
    const auto stamp =
        std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::system_clock::now().time_since_epoch())
            .count();
    const double seconds = static_cast<double>(stamp) / 1000.0;
    std::map<std::string, std::string> labels{{"job_name", job_}, {"node_ip", nodeIp_}};
    std::vector<process::MetricSample> samples{{"msmonitor_process_heartbeat", labels, seconds, stamp}};
    std::map<std::int64_t, InputActivity> observed;
    for (const auto &[rank, path] : files)
    {
        std::error_code error;
        const auto size = std::filesystem::file_size(path, error);
        auto previous = activity_.find(rank);
        if (previous == activity_.end())
        {
            // The first successful stat is only a baseline, including for historical files.
            if (!error)
            {
                observed.emplace(rank, InputActivity{path, size});
            }
            continue;
        }
        auto &activity = previous->second;
        // A transient stat error during rotation keeps the existing expiry.
        if (!error && (path != activity.path || size != activity.size))
        {
            activity = {path, size, now + freshness_};
        }
        if (now <= activity.activeUntil)
        {
            labels["rank"] = std::to_string(rank);
            samples.push_back({"msmonitor_rank_heartbeat", labels, seconds, stamp});
        }
        observed.emplace(rank, std::move(activity));
    }
    activity_ = std::move(observed);
    transport_.Write(samples);
}
}  // namespace msmonitor::process_runner
