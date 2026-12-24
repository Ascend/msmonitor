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

#include "jsonl/JsonlDataDumper.h"

#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstdlib>
#include <memory>
#include <string_view>

#include "utils.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace jsonl
{
namespace
{
constexpr uint32_t kMaxWaitTimeUs = 1024;
constexpr uint32_t kDumpNotifyThreshold = 256;
constexpr uint32_t kDumpBatchMaxLines = 4096;
constexpr size_t kDumpBatchMaxBytes = 256 * 1024;
constexpr size_t kDumpBatchReserveBytes = 64 * 1024;

void LogSerializeFailure()
{
    static std::atomic<uint64_t> failureCount{0};
    constexpr uint64_t kSerializeFailureLogInterval = 1000;
    const uint64_t count = failureCount.fetch_add(1, std::memory_order_relaxed) + 1;
    if (count == 1 || count % kSerializeFailureLogInterval == 0)
    {
        LOG(ERROR) << "JsonlDataDumper failed to serialize record, failures: " << count;
    }
}

inline std::string GetRotateLogEnvValue(const char *envName, const std::string &paramName)
{
    const char *envVal = std::getenv(envName);
    if (envVal != nullptr && envVal[0] != '\0')
    {
        LOG(INFO) << "Using " << paramName << " from environment variable: " << envVal;
        return envVal;
    }
    return "";
}

inline std::string ResolveRotateLogValue(const std::string &paramValue, const char *envName,
                                         const std::string &paramName)
{
    if (!paramValue.empty())
    {
        LOG(INFO) << "Using " << paramName << " from parameter: " << paramValue;
        return paramValue;
    }
    return GetRotateLogEnvValue(envName, paramName);
}

template <typename T, typename Converter>
bool ParseRotateLogValue(T &value, const std::string &valueStr, Converter converter, const std::string &funcName,
                         const std::string &valueName)
{
    if (converter(value, valueStr))
    {
        return true;
    }
    LOG(WARNING) << "Jsonl " << funcName << " invalid " << valueName << ": " << valueStr;
    return false;
}

uint32_t GetRotateLogLines(const std::string &jsons_rotate_log_lines)
{
    constexpr uint32_t DEFAULT_LINES = 10000;
    constexpr uint32_t MAX_LINES = 500000;
    constexpr uint32_t MIN_LINES = 100;
    auto linesStr =
        ResolveRotateLogValue(jsons_rotate_log_lines, "MSMONITOR_JSONL_ROTATE_LOG_LINES", "jsons_rotate_log_lines");
    uint32_t lines = DEFAULT_LINES;
    if (!linesStr.empty())
    {
        if (ParseRotateLogValue(lines, linesStr, Str2Uint32, "GetRotateLogLines", "lines"))
        {
            auto clampedLines = std::clamp(lines, MIN_LINES, MAX_LINES);
            if (clampedLines != lines)
            {
                LOG(WARNING) << "Jsonl GetRotateLogLines lines: " << lines << " is out of range [" << MIN_LINES << ", "
                             << MAX_LINES << "],"
                             << " clamped to " << clampedLines;
            }
            return clampedLines;
        }
        else
        {
            LOG(WARNING) << "Use default rotate log lines: " << DEFAULT_LINES;
        }
    }
    return DEFAULT_LINES;
}

int32_t GetRotateLogMaxFiles(const std::string &jsons_rotate_log_files)
{
    constexpr int32_t DEFAULT_NOT_ROTATE = -1;
    constexpr int32_t MIN_ROTATE_FILES = 2;
    auto filesStr =
        ResolveRotateLogValue(jsons_rotate_log_files, "MSMONITOR_JSONL_ROTATE_LOG_FILES", "jsons_rotate_log_files");
    if (filesStr.empty())
    {
        return DEFAULT_NOT_ROTATE;
    }

    int32_t maxFiles = DEFAULT_NOT_ROTATE;
    if (ParseRotateLogValue(maxFiles, filesStr, Str2Int32, "GetRotateLogMaxFiles", "maxFiles"))
    {
        if (maxFiles == DEFAULT_NOT_ROTATE || maxFiles >= MIN_ROTATE_FILES)
        {
            return maxFiles;
        }
        LOG(WARNING) << "Jsonl GetRotateLogMaxFiles invalid maxFiles: " << maxFiles
                     << ", rotate log maxFiles must be -1 or greater than or equal to " << MIN_ROTATE_FILES;
    }
    LOG(WARNING) << "Use default rotate log maxFiles: " << DEFAULT_NOT_ROTATE;
    return DEFAULT_NOT_ROTATE;
}
}  // namespace

void JsonlDataDumper::Init(const std::string &dirPath, size_t capacity, uint32_t maxDumpIntervalMs,
                           const std::string &jsons_rotate_log_lines, const std::string &jsons_rotate_log_files)
{
    dumpDir_ = dirPath;
    dataBuf_.Init(capacity);
    init_.store(true);
    maxDumpIntervalMs_ = std::chrono::milliseconds(maxDumpIntervalMs);
    lastDumpTime_ = std::chrono::steady_clock::now();
    dumpBatch_.clear();
    dumpBatch_.reserve(kDumpBatchReserveBytes);
    auto logLines = GetRotateLogLines(jsons_rotate_log_lines);
    auto maxFiles = GetRotateLogMaxFiles(jsons_rotate_log_files);
    rotateLogger_ = std::make_unique<RotateLogger>(dumpDir_, logLines, maxFiles);
    LOG(INFO) << "JsonlDataDumper Init, logLines: " << logLines
              << (maxFiles < 0 ? " not rotate" : ", maxFiles: " + std::to_string(maxFiles));
}

void JsonlDataDumper::UnInit()
{
    if (init_.load())
    {
        dataBuf_.UnInit();
        init_.store(false);
        start_.store(false);
    }
    if (rotateLogger_ != nullptr)
    {
        rotateLogger_->UnInit();
    }
}

void JsonlDataDumper::Start()
{
    // Run may execute before pthread_create returns to this thread.
    if (!init_.load() || start_.exchange(true))
    {
        return;
    }
    if (Thread::Start() != 0)
    {
        start_.store(false);
        LOG(ERROR) << "JsonlDataDumper failed to start the writer thread";
    }
}

void JsonlDataDumper::Stop()
{
    if (start_.load() == true)
    {
        start_.store(false);
        Thread::Stop();
    }
    Flush();
}

uint32_t JsonlDataDumper::DumpData()
{
    uint32_t processed = 0;
    uint32_t batchLines = 0;
    dumpBatch_.clear();
    while (processed < kDumpBatchMaxLines)
    {
        std::unique_ptr<YYJsonDoc> json = nullptr;
        if (!dataBuf_.Pop(json) || json == nullptr)
        {
            break;
        }
        ++processed;
        size_t len = 0;
        std::unique_ptr<char, decltype(&std::free)> encodeData(json->WriteRaw(&len, YYJSON_WRITE_NEWLINE_AT_END),
                                                               &std::free);
        if (LIKELY(encodeData != nullptr))
        {
            dumpBatch_.append(encodeData.get(), len);
            ++batchLines;
            if (batchLines >= rotateLogger_->GetRemainingLines() || batchLines >= kDumpBatchMaxLines ||
                dumpBatch_.size() >= kDumpBatchMaxBytes)
            {
                rotateLogger_->LogBatch(dumpBatch_, batchLines);
                dumpBatch_.clear();
                batchLines = 0;
            }
        }
        else
        {
            LogSerializeFailure();
        }
    }
    if (batchLines > 0)
    {
        rotateLogger_->LogBatch(dumpBatch_, batchLines);
        dumpBatch_.clear();
    }
    lastDumpTime_ = std::chrono::steady_clock::now();
    return processed;
}

void JsonlDataDumper::Run()
{
    LOG(INFO) << "JsonlDataDumper start run";
    while (true)
    {
        if (!start_.load())
        {
            break;
        }
        if (dataBuf_.Size() > kDumpNotifyThreshold)
        {
            DumpData();
        }
        else
        {
            auto curTime = std::chrono::steady_clock::now();
            if (std::chrono::duration_cast<std::chrono::milliseconds>(curTime - lastDumpTime_) >= maxDumpIntervalMs_)
            {
                DumpData();
                rotateLogger_->Flush();
                LOG(INFO) << "JsonlDataDumper DumpData for timeout, timeout: " << maxDumpIntervalMs_.count() << "ms";
            }
            else
            {
                usleep(kMaxWaitTimeUs);
            }
        }
    }
}

void JsonlDataDumper::Flush()
{
    while (dataBuf_.Size() != 0)
    {
        DumpData();
    }
}

bool JsonlDataDumper::Record(std::unique_ptr<YYJsonDoc> data)
{
    if (!start_.load() || data == nullptr)
    {
        return false;
    }
    return dataBuf_.Push(std::move(data));
}
}  // namespace jsonl
}  // namespace ipc_monitor
}  // namespace dynolog_npu
