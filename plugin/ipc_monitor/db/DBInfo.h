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

#ifndef IPC_MONITOR_DB_INFO_H
#define IPC_MONITOR_DB_INFO_H

#include "db/DBRunner.h"
#include "db/DataBase.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace db
{
struct DBInfo
{
    DBInfo() = default;

    bool ConstructDBRunner(const std::string& dbPath)
    {
        dbRunner = std::make_shared<DBRunner>(dbPath);
        return dbRunner != nullptr;
    }

    std::shared_ptr<Database> database{nullptr};
    std::shared_ptr<DBRunner> dbRunner{nullptr};
};
}  // namespace db
}  // namespace ipc_monitor
}  // namespace dynolog_npu

#endif  // IPC_MONITOR_DB_INFO_H
