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

#include "jsonl/RotateLogger.h"

#include <glog/logging.h>

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <system_error>
#include <utility>
#include <vector>

#include "utils.h"

namespace fs = std::filesystem;

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace jsonl
{
namespace
{
inline uint64_t GetCurrentMilliseconds()
{
    auto now = std::chrono::system_clock::now();
    return std::chrono::duration_cast<std::chrono::milliseconds>(now.time_since_epoch()).count();
}

std::string FormatTimeStampMs(uint64_t ms)
{
    auto time = std::chrono::system_clock::time_point(std::chrono::milliseconds(ms));
    std::time_t timeT = std::chrono::system_clock::to_time_t(time);
    std::tm tm{};
    if (UNLIKELY(localtime_r(&timeT, &tm) == nullptr))
    {
        return {};
    }

    // 使用 C 运行时的 strftime/snprintf：不受进程内多份 libstdc++ 的 locale facet 影响。
    char buffer[32] = {0};
    std::strftime(buffer, sizeof(buffer), "%Y%m%d%H%M%S", &tm);
    constexpr uint64_t kMilliTimeDivisor = 1000;
    const size_t length = std::strlen(buffer);
    std::snprintf(buffer + length, sizeof(buffer) - length, "%03llu",
                  static_cast<unsigned long long>(ms % kMilliTimeDivisor));
    return std::string(buffer, length + 3);
}

fs::path GetMsmonitorJsonlName(uint64_t ms, const fs::path &outputPath)
{
    const std::string identity =
        join({std::to_string(GetProcessId()), FormatTimeStampMs(ms), std::to_string(GetRankId())}, "_");
    return outputPath / ("msmonitor_" + identity + ".jsonl");
}
}  // namespace

RotateLogger::~RotateLogger() { UnInit(); }

void RotateLogger::CloseCurrentFile()
{
    if (logFile_.is_open())
    {
        logFile_.close();
        logFile_.clear();
    }
}

void RotateLogger::UnInit()
{
    if (UNLIKELY(!initialized_))
    {
        LOG(WARNING) << "RotateLogger not initialized";
        return;
    }
    initialized_ = false;
    CloseCurrentFile();
    logFiles_.clear();
    lastLogFileTime_ = 0;
    curLines_ = 0;
}

void RotateLogger::Log(std::string_view message) { LogBatch(message, 1); }

void RotateLogger::LogBatch(std::string_view messages, size_t lineCount)
{
    if (UNLIKELY(!initialized_))
    {
        LOG(WARNING) << "RotateLogger not initialized";
        return;
    }
    if (UNLIKELY(messages.empty() || lineCount == 0))
    {
        LOG(WARNING) << "Empty message";
        return;
    }
    if (UNLIKELY(curLines_ >= maxLines_))
    {
        Rotate();
    }
    if (UNLIKELY(!logFile_.is_open()) && UNLIKELY(!OpenNewFile()))
    {
        LOG(ERROR) << "RotateLogger open new log file failed";
        return;
    }
    logFile_.write(messages.data(), static_cast<std::streamsize>(messages.size()));
    curLines_ += static_cast<uint32_t>(lineCount);
}

uint32_t RotateLogger::GetRemainingLines() const
{
    if (UNLIKELY(!initialized_ || curLines_ >= maxLines_))
    {
        return 0;
    }
    return maxLines_ - curLines_;
}

void RotateLogger::Flush()
{
    if (UNLIKELY(!initialized_))
    {
        LOG(WARNING) << "RotateLogger not initialized";
        return;
    }
    if (logFile_.is_open())
    {
        logFile_.flush();
    }
}

bool RotateLogger::OpenNewFile()
{
    CloseCurrentFile();
    auto curTime = GetCurrentMilliseconds();
    if (lastLogFileTime_ >= curTime)
    {
        curTime = lastLogFileTime_ + 1;
    }
    lastLogFileTime_ = curTime;
    const fs::path filePath = GetMsmonitorJsonlName(lastLogFileTime_, logDir_);
    if (UNLIKELY(!PathUtils::CreateDir(logDir_.string())))
    {
        LOG(ERROR) << "RotateLogger create log dir failed, path: " << logDir_.string();
        return false;
    }
    logFile_.open(filePath, std::ios::out | std::ios::trunc);
    if (UNLIKELY(!logFile_.is_open()))
    {
        LOG(ERROR) << "RotateLogger create log file failed, path: " << filePath.string();
        return false;
    }
    LOG(INFO) << "RotateLogger create log file, path: " << filePath.string();
    curLines_ = 0;
    logFiles_.emplace_back(filePath);
    return true;
}

void RotateLogger::Rotate()
{
    CloseCurrentFile();
    if (maxFiles_ > 0)
    {
        ManageFiles();
    }
    OpenNewFile();
}

void RotateLogger::ManageFiles()
{
    const size_t maxFiles = static_cast<size_t>(maxFiles_);
    if (LIKELY(logFiles_.size() < maxFiles))
    {
        return;
    }

    struct LogFileEntry
    {
        fs::file_time_type writeTime;
        fs::path path;
    };

    std::vector<LogFileEntry> entries;
    entries.reserve(logFiles_.size());
    for (const auto &file : logFiles_)
    {
        const std::string filePath = file.string();
        if (UNLIKELY(!PathUtils::IsFileExist(filePath) || !PathUtils::IsOwner(filePath)))
        {
            continue;
        }
        std::error_code ec;
        const auto writeTime = fs::last_write_time(file, ec);
        if (UNLIKELY(ec))
        {
            LOG(WARNING) << "RotateLogger get log file time failed, path: " << filePath << ", error: " << ec.message();
            continue;
        }
        entries.push_back({writeTime, file});
    }

    std::sort(entries.begin(), entries.end(),
              [](const LogFileEntry &a, const LogFileEntry &b) { return a.writeTime < b.writeTime; });

    const size_t totalAfterRotate = entries.size() + 1;
    const size_t filesToRemove = totalAfterRotate > maxFiles ? totalAfterRotate - maxFiles : 0;
    for (size_t i = 0; i < filesToRemove; ++i)
    {
        std::error_code ec;
        if (UNLIKELY(!fs::remove(entries[i].path, ec)))
        {
            LOG(ERROR) << "RotateLogger remove log file failed, path: " << entries[i].path.string()
                       << ", error: " << ec.message();
        }
        else
        {
            LOG(INFO) << "RotateLogger remove log file, path: " << entries[i].path.string();
        }
    }

    logFiles_.clear();
    logFiles_.reserve(entries.size() - filesToRemove);
    for (size_t i = filesToRemove; i < entries.size(); ++i)
    {
        logFiles_.emplace_back(std::move(entries[i].path));
    }
}
}  // namespace jsonl
}  // namespace ipc_monitor
}  // namespace dynolog_npu
