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
#ifndef INPUT_PARSER_H
#define INPUT_PARSER_H

#include <set>
#include <string>
#include <unordered_map>
#include <unordered_set>

#include "mspti.h"
#include "singleton.h"

namespace dynolog_npu
{
namespace ipc_monitor
{

using msptiFilterItems = std::unordered_map<msptiActivityKind, std::unordered_set<std::string>>;
struct MsptiMonitorCfg
{
    std::set<msptiActivityKind> enableActivities;
    uint32_t reportIntervals;
    float duration;
    bool monitorStart;
    bool monitorStop;
    bool isMonitor;
    std::string savePath;
    std::string export_type;
    msptiFilterItems filterItems;
    std::string json_rotate_log_lines;
    std::string json_rotate_log_files;
};

class InputParser : public Singleton<InputParser>
{
   public:
    MsptiMonitorCfg DynoLogGetOpts(std::unordered_map<std::string, std::string>& cmd);
};

}  // namespace ipc_monitor
}  // namespace dynolog_npu
#endif  // INPUT_PARSER_H
