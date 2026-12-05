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

#ifndef MSMONITOR_JSONL_DATA_DUMPER_H_
#define MSMONITOR_JSONL_DATA_DUMPER_H_

#include <atomic>
#include <chrono>
#include <memory>
#include <nlohmann/json.hpp>

#include "RingBuffer.h"
#include "jsonl/RotateLogger.h"
#include "thread.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace jsonl
{
constexpr uint32_t kMaxWaitTimeUs = 1024;
constexpr uint32_t kNotifyInterval = 256;

class JsonlDataDumper : public Thread
{
   public:
    explicit JsonlDataDumper() : dumpDir_(""), start_(false), init_(false) {}
    virtual ~JsonlDataDumper() { UnInit(); }
    void Init(const std::string &dirPath, size_t capacity, uint32_t maxDumpIntervalMs,
              const std::string &jsons_rotate_log_lines, const std::string &jsons_rotate_log_files);
    void UnInit();
    void Record(std::unique_ptr<nlohmann::json> data);
    void Start();
    void Stop();

   private:
    void Flush();
    void Run();
    void DumpData();

   private:
    std::string dumpDir_;
    std::atomic<bool> start_;
    std::atomic<bool> init_;
    std::chrono::milliseconds maxDumpIntervalMs_;
    std::chrono::time_point<std::chrono::steady_clock> lastDumpTime_;
    RingBuffer<std::unique_ptr<nlohmann::json>> dataBuf_;
    std::unique_ptr<RotateLogger> rotateLogger_{nullptr};
};
}  // namespace jsonl
}  // namespace ipc_monitor
}  // namespace dynolog_npu

#endif  // MSMONITOR_JSONL_DATA_DUMPER_H_
