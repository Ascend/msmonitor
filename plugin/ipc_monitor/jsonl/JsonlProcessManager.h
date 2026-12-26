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
#ifndef MSMONITOR_JSONL_PROCESS_MANAGER_H
#define MSMONITOR_JSONL_PROCESS_MANAGER_H

#include <atomic>
#include <cstddef>
#include <mutex>
#include <unordered_map>
#include <unordered_set>

#include "MsptiDataProcessBase.h"
#include "MstxData.h"
#include "jsonl/JsonlDataDumper.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace jsonl
{

enum class JsonAddFailureSource : std::size_t
{
    ParallelGroupInfo,
    RankDeviceMap,
    Api,
    Communication,
    Kernel,
    MstxHostInstant,
    MstxHostRange,
    MstxDeviceInstant,
    MstxDeviceRange,
    Count
};

class JsonlProcessManager : public MsptiDataProcessBase
{
   public:
    JsonlProcessManager(std::string savePath, std::string jsons_rotate_log_lines, std::string jsons_rotate_log_files)
        : MsptiDataProcessBase("JsonlProcessManager"),
          savePath_(std::move(savePath)),
          jsons_rotate_log_lines_(std::move(jsons_rotate_log_lines)),
          jsons_rotate_log_files_(std::move(jsons_rotate_log_files))
    {
    }
    ~JsonlProcessManager() = default;
    ErrCode ConsumeMsptiData(msptiActivity *record) override;
    void SetReportInterval(uint32_t interval) override;
    void RunPreTask() override;
    void ExecuteTask() override;
    void RunPostTask() override;
    void RecordOnlineGroups(const std::string &groups);

   private:
    void ProcessApiData(msptiActivityApi *record, const std::string &kind);
    void ProcessCommunicationData(msptiActivityCommunication *record);
    void ProcessKernelData(msptiActivityKernel *record);
    void ProcessMstxData(msptiActivityMarker *record);
    void ProcessMstxHostData(msptiActivityMarker *record);
    void ProcessMstxDeviceData(msptiActivityMarker *record);
    bool SaveData();
    bool SaveParallelGroupData();
    void RecordParallelGroups(const std::string &groups, uint64_t timestampNs = 0);
    bool SaveRankDeviceData();
    bool RecordJsonDoc(YYJsonDoc &jsonDoc, JsonAddFailureSource source);

   private:
    uint64_t sessionStartTime_{0};
    std::string savePath_;
    std::string jsons_rotate_log_lines_;
    std::string jsons_rotate_log_files_;
    std::mutex fileMutex_;
    std::atomic<uint32_t> reportInterval_{0};
    JsonlDataDumper dataDumper_;

    std::mutex dataMutex_;
    std::unordered_set<uint32_t> deviceSet_;
    // mstx data
    std::unordered_map<uint64_t, MstxHostData> mstxMarkerHostData_;
    std::unordered_map<uint64_t, MstxHostData> mstxRangeHostData_;
    std::unordered_map<uint64_t, MstxDeviceData> mstxRangeDeviceData_;
};
}  // namespace jsonl
}  // namespace ipc_monitor
}  // namespace dynolog_npu
#endif  // MSMONITOR_JSONL_PROCESS_MANAGER_H
