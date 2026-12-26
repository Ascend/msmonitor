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

#ifndef IPC_MONITOR_ROTATE_LOGGER_H
#define IPC_MONITOR_ROTATE_LOGGER_H

#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <string>
#include <string_view>
#include <vector>

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace jsonl
{
class RotateLogger
{
   public:
    RotateLogger(const std::string& logDir, const uint32_t maxLines, const int32_t maxFiles)
        : logDir_(logDir), maxLines_(maxLines), maxFiles_(maxFiles), initialized_(true)
    {
    }
    ~RotateLogger();
    void UnInit();
    void Log(std::string_view message);
    void LogBatch(std::string_view messages, size_t lineCount);
    uint32_t GetRemainingLines() const;
    void Flush();

   private:
    bool OpenNewFile();
    void Rotate();
    void ManageFiles();
    void CloseCurrentFile();

   private:
    std::filesystem::path logDir_;
    uint32_t maxLines_{10000};
    int32_t maxFiles_{-1};
    bool initialized_{false};
    uint32_t curLines_{0};
    std::ofstream logFile_;
    uint64_t lastLogFileTime_{0};
    std::vector<std::filesystem::path> logFiles_;
};
}  // namespace jsonl
}  // namespace ipc_monitor
}  // namespace dynolog_npu

#endif  // IPC_MONITOR_ROTATE_LOGGER_H
