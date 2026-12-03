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

#ifndef IPC_MONITOR_DB_BASE_H
#define IPC_MONITOR_DB_BASE_H

#include <unordered_map>

#include "db/Connection.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace db
{
using TableColumns = std::vector<TableColumn>;

class Database
{
   public:
    Database() = default;
    virtual ~Database() = default;
    Database(const Database &) = delete;
    Database &operator=(const Database &) = delete;
    Database(Database &&) = delete;
    Database &operator=(Database &&) = delete;
    void SetDBName(std::string dbName) { dbName_ = std::move(dbName); }
    std::string GetDBName() const { return dbName_; }
    const TableColumns &GetTableCols(const std::string &tableName);

   protected:
    std::string dbName_;
    std::unordered_map<std::string, TableColumns> tableColumns_;
};

class MsMonitorDB : public Database
{
   public:
    MsMonitorDB();
};
}  // namespace db
}  // namespace ipc_monitor
}  // namespace dynolog_npu

#endif  // IPC_MONITOR_DB_BASE_H
