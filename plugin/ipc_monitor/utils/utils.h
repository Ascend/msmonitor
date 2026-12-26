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

#ifndef IPC_MONITOR_UTILS_H
#define IPC_MONITOR_UTILS_H

#include <sys/types.h>

#include <cstdint>
#include <memory>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

#include "Likely.h"
#include "mspti.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
constexpr int MaxParentPids = 5;
int32_t GetProcessId();
bool ParseProcStat(const std::string& line, std::string& command, int& parentPid);
std::string GenerateUuidV4();
std::vector<int32_t> GetPids();
std::pair<int32_t, std::string> GetParentPidAndCommand(int32_t pid);
std::vector<std::pair<int32_t, std::string>> GetPidCommandPairsofAncestors();
std::string getCurrentTimestamp();
uint64_t getCurrentTimestamp64();
bool Str2Uint32(uint32_t& dest, const std::string& str);
bool Str2Float(float& dest, const std::string& str);
bool Str2Int32(int32_t& dest, const std::string& str);
bool Str2Bool(bool& dest, const std::string& str);
std::string& trim(std::string& str);
std::vector<std::string> split(const std::string& str, char delimiter);
std::string join(const std::vector<std::string>& strs, const std::string& delimiter);

constexpr size_t ALIGN_SIZE = 8;
void* MsptiMalloc(size_t size, size_t alignment);
void MsptiFree(uint8_t* ptr);
const mode_t DATA_FILE_AUTHORITY = 0640;
const mode_t DATA_DIR_AUTHORITY = 0750;
const uint32_t DEFAULT_FLUSH_INTERVAL = 60;

enum class SubModule
{
    IPC = 0
};

enum class ErrCode
{
    SUC = 0,
    PARAM = 1,
    TYPE = 2,
    VALUE = 3,
    PTR = 4,
    INTERNAL = 5,
    MEMORY = 6,
    NOT_SUPPORT = 7,
    NOT_FOUND = 8,
    UNAVAIL = 9,
    SYSCALL = 10,
    TIMEOUT = 11,
    PERMISSION = 12,
};

std::string formatErrorCode(SubModule submodule, ErrCode errorCode);

inline std::string IPC_ERROR(ErrCode error) { return formatErrorCode(SubModule::IPC, error); }

template <typename T, typename V>
inline T ReinterpretConvert(V ptr)
{
    return reinterpret_cast<T>(ptr);
}

template <typename Types, typename... Args>
inline void MakeSharedPtr(std::shared_ptr<Types>& ptr, Args&&... args)
{
    try
    {
        ptr = std::make_shared<Types>(std::forward<Args>(args)...);
    }
    catch (std::bad_alloc& e)
    {
        throw;
    }
    catch (...)
    {
        ptr = nullptr;
        return;
    }
}

template <typename Container, typename KeyFunc>
auto groupby(const Container& vec, KeyFunc keyFunc)
{
    using KeyType = decltype(keyFunc(*vec.begin()));
    using ValueType = typename Container::value_type;
    std::unordered_map<KeyType, std::vector<ValueType>> grouped;
    for (const auto& item : vec)
    {
        grouped[keyFunc(item)].push_back(item);
    }
    return grouped;
}

inline std::string SafeCstrToString(const char* cstr) { return cstr != nullptr ? std::string(cstr) : ""; }

int GetRankId();
uint64_t CalcHashId(const std::string& data);
std::string GetHostName();
// IPC socket identity: machine-id, falling back to GetMacHostUid().
std::string GetHostUid();
// Legacy MAC id for HOST_INFO; not for socket names.
std::string GetMacHostUid();
bool CreateMsmonitorLogPath(std::string& path);
std::string GetCurrentUserHomePath();
void InitMsMonitorLog();
std::string GetCommunicationDataTypeName(msptiCommunicationDataType dataType);

struct PathUtils
{
    static bool IsFileExist(const std::string& path);
    static bool IsFileWritable(const std::string& path);
    static bool IsDir(const std::string& path);
    static bool CreateDir(const std::string& path);
    static std::string RealPath(const std::string& path);
    static std::string RelativeToAbsPath(const std::string& path);
    static std::string DirName(const std::string& path);
    static bool CreateFile(const std::string& path);
    static bool IsSoftLink(const std::string& path);
    static bool DirPathCheck(const std::string& path);
    static bool IsOwner(const std::string& path);
};
}  // namespace ipc_monitor
}  // namespace dynolog_npu

#endif  // IPC_MONITOR_UTILS_H
