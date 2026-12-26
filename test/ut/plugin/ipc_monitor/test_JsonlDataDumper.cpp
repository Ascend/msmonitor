/*
 * -------------------------------------------------------------------------
 * This file is part of the MindStudio project.
 * Copyright (c) 2026 Huawei Technologies Co.,Ltd.
 *
 * MindStudio is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *
 *          http://license.coscl.org.cn/MulanPSL2
 *
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 * -------------------------------------------------------------------------
 */

#include <gtest/gtest.h>
#include <unistd.h>

#include <cerrno>
#include <chrono>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <memory>
#include <mockcpp/mockcpp.hpp>
#include <string>
#include <thread>
#include <vector>

#include "plugin/ipc_monitor/jsonl/JsonlDataDumper.h"
#include "plugin/ipc_monitor/utils/YYJsonDoc.h"
#include "plugin/ipc_monitor/utils/utils.h"

using dynolog_npu::ipc_monitor::GetRankId;
using dynolog_npu::ipc_monitor::jsonl::JsonlDataDumper;

namespace
{

class TempDir
{
   public:
    TempDir()
    {
        std::string tmpl = "/tmp/msmonitor_jsonl_XXXXXX";
        buf_.assign(tmpl.begin(), tmpl.end());
        buf_.push_back('\0');
        char *dir = mkdtemp(buf_.data());
        if (dir != nullptr)
        {
            path_ = dir;
        }
    }

    ~TempDir()
    {
        if (!path_.empty())
        {
            std::error_code ec;
            std::filesystem::remove_all(path_, ec);
        }
    }

    const std::string &Path() const { return path_; }

   private:
    std::vector<char> buf_;
    std::string path_;
};

thread_local JsonlDataDumper *startingDumper = nullptr;
thread_local bool failCreate = false;
thread_local size_t preCreateRecordAttempts = 0;
thread_local std::vector<bool> preCreateRecordResults;

std::unique_ptr<YYJsonDoc> MakeJsonDoc()
{
    YYJsonDoc doc;
    doc.AddInt("k", 1);
    return std::make_unique<YYJsonDoc>(std::move(doc));
}

size_t CountJsonlLines(const std::string &dir, size_t &fileCount)
{
    size_t totalLines = 0;
    fileCount = 0;
    for (const auto &ent : std::filesystem::directory_iterator(dir))
    {
        if (ent.path().extension() != ".jsonl")
        {
            continue;
        }
        ++fileCount;
        std::ifstream input(ent.path());
        for (std::string line; std::getline(input, line);)
        {
            ++totalLines;
        }
    }
    return totalLines;
}

}  // namespace

extern "C" int __real_pthread_create(pthread_t *, const pthread_attr_t *, void *(*)(void *), void *);

extern "C" int __wrap_pthread_create(pthread_t *tid, const pthread_attr_t *attr, void *(*entry)(void *), void *arg)
{
    if (startingDumper != nullptr && arg == static_cast<dynolog_npu::ipc_monitor::Thread *>(startingDumper))
    {
        if (failCreate)
        {
            return EAGAIN;
        }
        if (preCreateRecordAttempts == 0)
        {
            // Exercise the running flag before pthread_create can return to Start().
            startingDumper->Record(MakeJsonDoc());
        }
        else
        {
            preCreateRecordResults.reserve(preCreateRecordAttempts);
            for (size_t i = 0; i < preCreateRecordAttempts; ++i)
            {
                preCreateRecordResults.push_back(startingDumper->Record(MakeJsonDoc()));
            }
        }
    }
    return __real_pthread_create(tid, attr, entry, arg);
}

class JsonlDataDumperTest : public ::testing::Test
{
   protected:
    void SetUp() override
    {
        ASSERT_FALSE(dir_.Path().empty());
        MOCKER_CPP(&GetRankId).stubs().will(returnValue(-1));
    }

    void TearDown() override { GlobalMockObject::verify(); }

    TempDir dir_;
};

TEST_F(JsonlDataDumperTest, RecordReturnValueReflectsQueueStatus)
{
    JsonlDataDumper dumper;
    EXPECT_FALSE(dumper.Record(nullptr));
    EXPECT_FALSE(dumper.Record(MakeJsonDoc()));

    constexpr size_t kCapacity = 8;
    dumper.Init(dir_.Path(), kCapacity, 1000, "200", "-1");
    EXPECT_FALSE(dumper.Record(MakeJsonDoc()));

    startingDumper = &dumper;
    preCreateRecordAttempts = kCapacity;
    preCreateRecordResults.clear();
    dumper.Start();
    startingDumper = nullptr;
    preCreateRecordAttempts = 0;

    ASSERT_EQ(preCreateRecordResults.size(), kCapacity);
    for (size_t i = 0; i + 1 < preCreateRecordResults.size(); ++i)
    {
        EXPECT_TRUE(preCreateRecordResults[i]);
    }
    EXPECT_FALSE(preCreateRecordResults.back());
    preCreateRecordResults.clear();

    dumper.Stop();
    dumper.UnInit();

    size_t fileCount = 0;
    EXPECT_EQ(CountJsonlLines(dir_.Path(), fileCount), kCapacity - 1);
    EXPECT_EQ(fileCount, 1U);
}

TEST_F(JsonlDataDumperTest, RetryAfterCreateFailureWritesBeforeStop)
{
    JsonlDataDumper dumper;
    dumper.Init(dir_.Path(), 16, 10, "200", "3");
    startingDumper = &dumper;
    failCreate = true;
    dumper.Start();
    dumper.Record(MakeJsonDoc());
    failCreate = false;
    dumper.Start();
    startingDumper = nullptr;

    // Stop() drains the queue synchronously and would hide an early writer exit.
    std::string line;
    auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(2);
    while (line.empty() && std::chrono::steady_clock::now() < deadline)
    {
        for (const auto &ent : std::filesystem::directory_iterator(dir_.Path()))
        {
            if (ent.path().extension() == ".jsonl")
            {
                std::ifstream input(ent.path());
                std::getline(input, line);
            }
        }
        if (line.empty())
        {
            std::this_thread::sleep_for(std::chrono::milliseconds(5));
        }
    }
    dumper.Stop();
    EXPECT_EQ(line, "{\"k\":1}");
}

TEST_F(JsonlDataDumperTest, InitStartRecordStopWritesAllRecordsInBatches)
{
    JsonlDataDumper dumper;
    constexpr uint32_t kMaxLines = 200;
    constexpr size_t kRecordCount = 1000;
    dumper.Init(dir_.Path(), 2048, 1000, std::to_string(kMaxLines), "-1");
    dumper.Start();
    YYJsonDoc row;
    row.AddStr("kind", "Kernel").AddStr("name", "matmul");
    EXPECT_TRUE(dumper.Record(std::make_unique<YYJsonDoc>(std::move(row))));
    for (size_t i = 1; i < kRecordCount; ++i)
    {
        EXPECT_TRUE(dumper.Record(MakeJsonDoc()));
    }
    dumper.Stop();
    dumper.UnInit();

    size_t fileCount = 0;
    size_t totalLines = 0;
    for (const auto &ent : std::filesystem::directory_iterator(dir_.Path()))
    {
        if (ent.path().extension() != ".jsonl")
        {
            continue;
        }
        ++fileCount;
        std::ifstream input(ent.path());
        size_t lines = 0;
        for (std::string line; std::getline(input, line);)
        {
            ++lines;
        }
        EXPECT_LE(lines, kMaxLines);
        EXPECT_GT(lines, 0U);
        totalLines += lines;
    }
    EXPECT_EQ(fileCount, kRecordCount / kMaxLines);
    EXPECT_EQ(totalLines, kRecordCount);
}

TEST_F(JsonlDataDumperTest, RotateParamsClampAndInvalidFallback)
{
    JsonlDataDumper low;
    low.Init(dir_.Path(), 16, 1000, "50", "1");
    low.Start();
    low.Stop();

    JsonlDataDumper high;
    high.Init(dir_.Path(), 16, 1000, "600000", "-1");
    high.Start();
    high.Stop();

    JsonlDataDumper bad;
    bad.Init(dir_.Path(), 16, 1000, "abc", "zz");
    bad.Start();
    bad.Record(MakeJsonDoc());
    bad.Stop();
}

TEST_F(JsonlDataDumperTest, EmptyParamReadsEnvironment)
{
    ASSERT_EQ(setenv("MSMONITOR_JSONL_ROTATE_LOG_LINES", "4096", 1), 0);
    ASSERT_EQ(setenv("MSMONITOR_JSONL_ROTATE_LOG_FILES", "4", 1), 0);
    JsonlDataDumper fromEnv;
    fromEnv.Init(dir_.Path(), 16, 1000, "", "");
    fromEnv.Start();
    fromEnv.Stop();

    ASSERT_EQ(setenv("MSMONITOR_JSONL_ROTATE_LOG_LINES", "nope", 1), 0);
    ASSERT_EQ(setenv("MSMONITOR_JSONL_ROTATE_LOG_FILES", "0", 1), 0);
    JsonlDataDumper badEnv;
    badEnv.Init(dir_.Path(), 16, 1000, "", "");
    badEnv.Start();
    badEnv.Stop();

    unsetenv("MSMONITOR_JSONL_ROTATE_LOG_LINES");
    unsetenv("MSMONITOR_JSONL_ROTATE_LOG_FILES");
    JsonlDataDumper defaults;
    defaults.Init(dir_.Path(), 16, 1000, "", "");
    defaults.Start();
    defaults.Stop();
}

int main(int argc, char **argv)
{
    ::testing::InitGoogleTest(&argc, argv);
    return RUN_ALL_TESTS();
}
