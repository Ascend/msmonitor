/*
 * Copyright (c) 2026 Huawei Technologies Co.,Ltd.
 * This file is part of the MindStudio project, licensed under Mulan PSL v2.
 * See the LICENSE file in the root directory of this source tree.
 */

#include <gtest/gtest.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

#include <limits>
#include <memory>
#include <set>
#include <stdexcept>
#include <string>

#include "dynolog/src/LibkinetoConfigManager.h"
#include "dynolog/src/rpc/SimpleJsonServerInl.h"

namespace dynolog
{
namespace
{

using json = nlohmann::json;

int FindFreePort()
{
    const int sock = ::socket(AF_INET6, SOCK_STREAM, 0);
    if (sock < 0)
    {
        throw std::runtime_error("Failed to create test socket");
    }
    sockaddr_in6 addr{};
    addr.sin6_family = AF_INET6;
    addr.sin6_addr = in6addr_any;
    socklen_t size = sizeof(addr);
    const bool ok = ::bind(sock, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0 &&
                    ::getsockname(sock, reinterpret_cast<sockaddr*>(&addr), &size) == 0;
    ::close(sock);
    if (!ok)
    {
        throw std::runtime_error("Failed to find a free test port");
    }
    return ntohs(addr.sin6_port);
}

struct RecordingHandler
{
    int calls = 0;
    int limit = -1;

    std::string getVersion() { return "test"; }

    GpuProfilerResult setKinetOnDemandRequest(int, const std::set<int>&, const std::string&, int processLimit)
    {
        ++calls;
        limit = processLimit;
        GpuProfilerResult result;
        result.processesMatched = {1};
        return result;
    }
};

class SimpleJsonServerTest : public ::testing::Test
{
   protected:
    void SetUp() override
    {
        auto manager = LibkinetoConfigManager::getInstance();
        manager->clearNpuStatuses();
        NpuStatus idle;
        idle.status = PROFILER_STATUS::IDLE;
        idle.pid = 1;
        idle.device = 1;
        manager->updateNpuStatus(idle, kLibkinetoTraceStatus);
        manager->updateNpuStatus(idle, kLibkinetoMonitorStatus);
    }

    void TearDown() override { LibkinetoConfigManager::getInstance()->clearNpuStatuses(); }

    json request_ = {{"fn", "setKinetOnDemandRequest"}, {"config", "ACTIVITIES_ITERATIONS=2"}, {"pids", {1}}};
    std::shared_ptr<RecordingHandler> handler_ = std::make_shared<RecordingHandler>();
    SimpleJsonServer<RecordingHandler> server_{handler_, FindFreePort()};
};

TEST_F(SimpleJsonServerTest, RejectsInvalidProcessLimitBeforeCallingHandler)
{
    for (const auto* value : {"-1", "-2147483648", "2147483648", "4294967295", "18446744073709551615", "3.0", "-0.5",
                              "true", "\"3\"", "null", "[]", "{}"})
    {
        SCOPED_TRACE(value);
        request_["process_limit"] = json::parse(value);
        const auto response = json::parse(server_.processOneImpl(request_.dump()));
        EXPECT_EQ(response, json({{"status", "failed"}}));
        EXPECT_EQ(handler_->calls, 0);
    }
}

TEST_F(SimpleJsonServerTest, PreservesValidProcessLimit)
{
    for (int limit : {0, 1, 3, 1000, std::numeric_limits<int>::max()})
    {
        SCOPED_TRACE(limit);
        handler_->calls = 0;
        request_["process_limit"] = limit;
        const auto response = json::parse(server_.processOneImpl(request_.dump()));
        EXPECT_EQ(response.at("commandStatus"), "effective");
        EXPECT_EQ(handler_->calls, 1);
        EXPECT_EQ(handler_->limit, limit);
    }
}

TEST_F(SimpleJsonServerTest, PreservesDefaultProcessLimit)
{
    const auto response = json::parse(server_.processOneImpl(request_.dump()));
    EXPECT_EQ(response.at("commandStatus"), "effective");
    EXPECT_EQ(handler_->calls, 1);
    EXPECT_EQ(handler_->limit, 1000);
}

TEST_F(SimpleJsonServerTest, OtherWorkerMonitorDoesNotBlockTrace)
{
    auto manager = LibkinetoConfigManager::getInstance();
    NpuStatus monitor;
    monitor.status = PROFILER_STATUS::RUNNING;
    monitor.pid = 2;
    monitor.device = 0;
    manager->updateNpuStatus(monitor, kLibkinetoMonitorStatus);
    // pid 1's trace request is unrelated to pid 2's monitor status.
    auto response = json::parse(server_.processOneImpl(request_.dump()));
    EXPECT_EQ(response.at("commandStatus"), "effective");
    EXPECT_EQ(handler_->calls, 1);
}

TEST_F(SimpleJsonServerTest, SingleWorkerMonitorBlocksTrace)
{
    auto manager = LibkinetoConfigManager::getInstance();
    NpuStatus monitor;
    monitor.status = PROFILER_STATUS::RUNNING;
    monitor.pid = 1;
    monitor.device = 1;
    manager->updateNpuStatus(monitor, kLibkinetoMonitorStatus);
    auto response = json::parse(server_.processOneImpl(request_.dump()));
    EXPECT_EQ(response.at("commandStatus"), "ineffective");
    EXPECT_EQ(handler_->calls, 0);
}

}  // namespace
}  // namespace dynolog

int main(int argc, char** argv)
{
    ::testing::InitGoogleTest(&argc, argv);
    return RUN_ALL_TESTS();
}
