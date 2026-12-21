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

#include "utils.h"

#include <fcntl.h>
#include <glog/logging.h>
#include <glog/stl_logging.h>
#include <ifaddrs.h>
#include <libgen.h>
#include <net/if.h>
#include <netinet/in.h>
#include <netpacket/packet.h>
#include <pwd.h>
#include <pybind11/pybind11.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <cctype>
#include <chrono>
#include <climits>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <random>
#include <sstream>
#include <unordered_map>

#include "dcmi/DcmiApiLoader.h"

namespace dynolog_npu
{
namespace ipc_monitor
{
namespace
{
template <typename T>
std::string IntToHexStr(T number)
{
    // 不使用 std::stringstream：动态库静态链接 libstdc++ 时，stringstream 的数字格式化依赖
    // locale facet，可能被进程内另一份 libstdc++ 抢占而静默返回空串。snprintf 只依赖 C 运行时，
    // 输出格式与 std::hex 一致（小写十六进制、无前导零、无 0x 前缀）。
    char buffer[32] = {0};
    std::snprintf(buffer, sizeof(buffer), "%llx", static_cast<unsigned long long>(number));
    return std::string(buffer);
}
}  // namespace

std::unordered_map<SubModule, std::string> submoduleMap = {
    {SubModule::IPC, "IPC"},
};

std::unordered_map<ErrCode, std::string> errCodeMap = {
    {ErrCode::SUC, "success"},
    {ErrCode::PARAM, "invalid parameter"},
    {ErrCode::TYPE, "invalid type"},
    {ErrCode::VALUE, "invalid value"},
    {ErrCode::PTR, "invalid pointer"},
    {ErrCode::INTERNAL, "internal error"},
    {ErrCode::MEMORY, "memory error"},
    {ErrCode::NOT_SUPPORT, "feature not supported"},
    {ErrCode::NOT_FOUND, "resource not found"},
    {ErrCode::UNAVAIL, "resource unavailable"},
    {ErrCode::SYSCALL, "system call failed"},
    {ErrCode::TIMEOUT, "timeout error"},
    {ErrCode::PERMISSION, "permission error"},
};

std::string getCurrentTimestamp()
{
    auto now = std::chrono::system_clock::now();
    auto micros = std::chrono::duration_cast<std::chrono::microseconds>(now.time_since_epoch());
    std::time_t currentTime = std::chrono::system_clock::to_time_t(now);
    std::tm timeInfo;
    if (localtime_r(&currentTime, &timeInfo) == nullptr)
    {
        return std::string();
    }

    // 使用 C 运行时的 strftime/snprintf：不受进程内多份 libstdc++ 的 locale facet 影响。
    char buffer[32] = {0};
    std::strftime(buffer, sizeof(buffer), "%Y%m%d%H%M%S", &timeInfo);
    auto milliTime = std::chrono::duration_cast<std::chrono::milliseconds>(micros).count() % 1000;
    size_t length = std::strlen(buffer);
    std::snprintf(buffer + length, sizeof(buffer) - length, "%03lld", static_cast<long long>(milliTime));
    return std::string(buffer);
}

uint64_t getCurrentTimestamp64()
{
    auto now = std::chrono::system_clock::now();
    auto ns = std::chrono::duration_cast<std::chrono::nanoseconds>(now.time_since_epoch());
    return ns.count();
}

std::string formatErrorCode(SubModule submodule, ErrCode errorCode)
{
    char buffer[128] = {0};
    std::snprintf(buffer, sizeof(buffer), "\n[ERROR] %s (PID:%d)ERR%02d%03d %s %s", getCurrentTimestamp().c_str(),
                  static_cast<int>(getpid()), static_cast<int>(submodule), static_cast<int>(errorCode),
                  submoduleMap[submodule].c_str(), errCodeMap[errorCode].c_str());
    return std::string(buffer);
};

int32_t GetProcessId()
{
    static int32_t pid = []() -> int32_t { return static_cast<int32_t>(getpid()); }();
    return pid;
}

bool ParseProcStat(const std::string &line, std::string &command, int &parentPid)
{
    size_t lparen = line.find('(');
    size_t rparen = line.rfind(')');
    if (lparen == std::string::npos || rparen == std::string::npos || rparen <= lparen + 1)
    {
        LOG(WARNING) << "cannot find command name: " << line;
        return false;
    }
    command = line.substr(lparen + 1, rparen - lparen - 1);

    std::string afterCmd = line.substr(rparen + 1);
    char state[2] = {0};
    if (std::sscanf(afterCmd.c_str(), " %1s %d", state, &parentPid) != 2)
    {
        LOG(WARNING) << "Failed to parse state/ppid from: " << afterCmd;
        return false;
    }
    return true;
}

std::pair<int32_t, std::string> GetParentPidAndCommand(int32_t pid)
{
    std::string fileName = "/proc/" + std::to_string(pid) + "/stat";
    std::ifstream statFile(fileName);
    if (!statFile)
    {
        return std::make_pair(0, "");
    }
    int32_t parentPid = 0;
    std::string command;
    std::string line;
    if (std::getline(statFile, line))
    {
        bool ret = ParseProcStat(line, command, parentPid);
        if (ret)
        {
            return std::make_pair(parentPid, command);
        }
    }
    LOG(WARNING) << "Failed to parse /proc/" << pid << "/stat";
    return std::make_pair(0, "");
}

std::vector<std::pair<int32_t, std::string>> GetPidCommandPairsofAncestors()
{
    std::vector<std::pair<int32_t, std::string>> process_pids_and_cmds;
    process_pids_and_cmds.reserve(MaxParentPids + 1);
    int32_t current_pid = GetProcessId();
    for (int i = 0; i <= MaxParentPids && (i == 0 || current_pid > 1); i++)
    {
        std::pair<int32_t, std::string> parent_pid_and_cmd = GetParentPidAndCommand(current_pid);
        process_pids_and_cmds.push_back(std::make_pair(current_pid, parent_pid_and_cmd.second));
        current_pid = parent_pid_and_cmd.first;
    }
    return process_pids_and_cmds;
}

std::vector<int32_t> GetPids()
{
    const auto &pids = GetPidCommandPairsofAncestors();
    std::vector<int32_t> res;
    res.reserve(pids.size());
    for (const auto &pidPair : pids)
    {
        res.push_back(pidPair.first);
    }
    LOG(INFO) << "Success to get parent pid: " << res;
    return res;
}

std::string GenerateUuidV4()
{
    static std::random_device randomDevice;
    static std::mt19937 gen(randomDevice());
    static std::uniform_int_distribution<> dis(0, 15);   // range (0, 15)
    static std::uniform_int_distribution<> dis2(8, 11);  // range (8, 11)

    // 用固定十六进制字符表拼装，避免 stringstream 的 num_put facet 跨 libstdc++ 副本失效。
    constexpr char kHexDigits[] = "0123456789abcdef";
    std::string uuid;
    uuid.reserve(36);
    for (int i = 0; i < 8; i++)
    {  // 8 times
        uuid.push_back(kHexDigits[dis(gen)]);
    }
    uuid.push_back('-');
    for (int j = 0; j < 4; j++)
    {  // 4 times
        uuid.push_back(kHexDigits[dis(gen)]);
    }
    uuid += "-4";  // add -4
    for (int k = 0; k < 3; k++)
    {  // 3 times
        uuid.push_back(kHexDigits[dis(gen)]);
    }
    uuid.push_back('-');
    uuid.push_back(kHexDigits[dis2(gen)]);
    for (int m = 0; m < 3; m++)
    {  // 3 times
        uuid.push_back(kHexDigits[dis(gen)]);
    }
    uuid.push_back('-');
    for (int n = 0; n < 12; n++)
    {  // 12 times
        uuid.push_back(kHexDigits[dis(gen)]);
    }
    return uuid;
}

bool Str2Uint32(uint32_t &dest, const std::string &str)
{
    if (str.empty())
    {
        LOG(ERROR) << "Str to uint32 failed, input string is null";
        return false;
    }
    size_t pos = 0;
    try
    {
        dest = static_cast<uint32_t>(std::stoul(str, &pos));
    }
    catch (...)
    {
        LOG(ERROR) << "Str to uint32 failed, input string is " << str;
        return false;
    }
    if (pos != str.size())
    {
        LOG(ERROR) << "Str to uint32 failed, input string is " << str;
        return false;
    }
    return true;
}

bool Str2Float(float &dest, const std::string &str)
{
    if (str.empty())
    {
        LOG(ERROR) << "Str to float failed, input string is null";
        return false;
    }
    size_t pos = 0;
    try
    {
        dest = std::stof(str, &pos);
    }
    catch (...)
    {
        LOG(ERROR) << "Str to float failed, input string is " << str;
        return false;
    }
    if (pos != str.size())
    {
        LOG(ERROR) << "Str to float failed, input string is " << str;
        return false;
    }
    return true;
}

bool Str2Int32(int32_t &dest, const std::string &str)
{
    if (str.empty())
    {
        LOG(ERROR) << "Str to int32 failed, input string is null";
        return false;
    }
    size_t pos = 0;
    try
    {
        dest = static_cast<int32_t>(std::stol(str, &pos));
    }
    catch (...)
    {
        LOG(ERROR) << "Str to int32 failed, input string is " << str;
        return false;
    }
    if (pos != str.size())
    {
        LOG(ERROR) << "Str to int32 failed, input string is " << str;
        return false;
    }
    return true;
}

bool Str2Bool(bool &dest, const std::string &str)
{
    std::string lower_str = str;
    std::transform(lower_str.begin(), lower_str.end(), lower_str.begin(), ::tolower);

    if (lower_str == "true" || lower_str == "1")
    {
        dest = true;
        return true;
    }

    if (lower_str == "false" || lower_str == "0")
    {
        dest = false;
        return true;
    }
    LOG(ERROR) << "Str to bool failed, input string is " << str;
    return false;
}

std::string &trim(std::string &str)
{
    if (str.empty())
    {
        return str;
    }
    str.erase(0, str.find_first_not_of(" "));
    str.erase(str.find_last_not_of(" ") + 1);
    return str;
}

// split函数
std::vector<std::string> split(const std::string &str, char delimiter)
{
    std::vector<std::string> tokens;
    std::string token;
    std::istringstream tokenStream(str);

    while (std::getline(tokenStream, token, delimiter))
    {
        if (token.empty())
        {
            continue;
        }
        tokens.push_back(trim(token));
    }

    return tokens;
}

std::string join(const std::vector<std::string> &strs, const std::string &delimiter)
{
    std::stringstream ss;
    for (size_t i = 0, len = strs.size(); i < len; ++i)
    {
        ss << strs[i] << (i == len - 1 ? "" : delimiter);
    }
    return ss.str();
}

void *MsptiMalloc(size_t size, size_t alignment)
{
    if (alignment > 0)
    {
        size = (size + alignment - 1) / alignment * alignment;
    }
#if defined(_POSIX_C_SOURCE) && _POSIX_C_SOURCE >= 200112L
    void *ptr = nullptr;
    if (posix_memalign(&ptr, alignment, size) != 0)
    {
        ptr = nullptr;
    }
    return ptr;
#else
    return malloc(size);
#endif
}

void MsptiFree(uint8_t *ptr)
{
    if (ptr != nullptr)
    {
        free(ptr);
    }
}

bool PathUtils::IsFileExist(const std::string &path)
{
    if (path.empty() || path.size() > PATH_MAX)
    {
        return false;
    }
    return std::filesystem::exists(path);
}

bool PathUtils::IsFileWritable(const std::string &path)
{
    if (path.empty() || path.size() > PATH_MAX)
    {
        return false;
    }
    return access(path.c_str(), W_OK) == 0;
}

bool PathUtils::IsDir(const std::string &path)
{
    if (path.empty() || path.size() > PATH_MAX)
    {
        return false;
    }
    return std::filesystem::exists(path) && std::filesystem::is_directory(path);
}

bool PathUtils::CreateDir(const std::string &path)
{
    if (path.empty() || path.size() > PATH_MAX)
    {
        return false;
    }
    if (IsFileExist(path))
    {
        return IsDir(path);
    }
    std::error_code ec;
    std::filesystem::create_directories(path, ec);
    if (ec)
    {
        LOG(ERROR) << "Failed to create dir: " << path << ", error: " << ec.message();
        return false;
    }
    return true;
}

std::string PathUtils::RealPath(const std::string &path)
{
    if (path.empty() || path.size() > PATH_MAX)
    {
        return "";
    }
    char realPath[PATH_MAX] = {0};
    if (realpath(path.c_str(), realPath) == nullptr)
    {
        return "";
    }
    return std::string(realPath);
}

std::string PathUtils::RelativeToAbsPath(const std::string &path)
{
    if (path.empty() || path.size() > PATH_MAX)
    {
        return "";
    }
    if (path[0] != '/')
    {
        char pwdPath[PATH_MAX] = {0};
        if (getcwd(pwdPath, PATH_MAX) != nullptr)
        {
            return std::string(pwdPath) + "/" + path;
        }
        return "";
    }
    return std::string(path);
}

std::string PathUtils::DirName(const std::string &path)
{
    if (path.empty())
    {
        return "";
    }
    std::filesystem::path fsPath(path);
    if (fsPath.empty())
    {
        return "";
    }
    return fsPath.parent_path().string();
}

bool PathUtils::CreateFile(const std::string &path)
{
    if (path.empty() || path.size() > PATH_MAX || !CreateDir(DirName(path)))
    {
        return false;
    }
    std::ofstream ofs(path, std::ios::out | std::ios::trunc);
    if (!ofs.is_open())
    {
        return false;
    }
    ofs.close();
    return true;
}

bool PathUtils::IsSoftLink(const std::string &path)
{
    if (path.empty() || path.size() > PATH_MAX || !IsFileExist(path))
    {
        return false;
    }
    return std::filesystem::is_symlink(path);
}

bool PathUtils::DirPathCheck(const std::string &path)
{
    if (path.empty() || path.size() > PATH_MAX)
    {
        fprintf(stderr, "[ERROR] The length of Path %s is invalid.\n", path.c_str());
        return false;
    }
    if (IsSoftLink(path))
    {
        fprintf(stderr, "[WARNING] Path %s is soft link.\n", path.c_str());
    }
    if (!IsFileExist(path) && !CreateDir(path))
    {
        fprintf(stderr, "[ERROR] Path %s not exist and create failed.\n", path.c_str());
        return false;
    }
    if (!IsDir(path))
    {
        fprintf(stderr, "[ERROR] %s is not a directory.\n", path.c_str());
        return false;
    }
    return true;
}

bool PathUtils::IsOwner(const std::string &path)
{
    if (path.empty() || path.size() > PATH_MAX)
    {
        return false;
    }
    struct stat info;
    if (stat(path.c_str(), &info) != 0)
    {
        LOG(ERROR) << "Get file stat failed, path: " << path;
        return false;
    }
    return info.st_uid == getuid();
}

int GetRankId()
{
    static int rankId = []() -> int
    {
        pybind11::gil_scoped_acquire gil;
        return pybind11::module::import("IPCMonitor.utils").attr("get_rank_id")().cast<int>();
    }();
    return rankId;
}

uint64_t CalcHashId(const std::string &data)
{
    static const uint32_t UINT32_BITS = 32;
    uint32_t prime[2] = {29, 131};
    uint32_t hash[2] = {0};
    for (char d : data)
    {
        hash[0] = hash[0] * prime[0] + static_cast<uint32_t>(d);
        hash[1] = hash[1] * prime[1] + static_cast<uint32_t>(d);
    }
    return (static_cast<uint64_t>(hash[0]) << UINT32_BITS) | hash[1];
}

std::string GetHostName()
{
    char hostName[PATH_MAX] = {0};
    if (gethostname(hostName, PATH_MAX) != 0)
    {
        return "";
    }
    return std::string(hostName);
}

namespace
{
// Keep in sync with dynolog_npu/dynolog/src/utils.cpp.
constexpr const char *kMachineIdFiles[] = {"/etc/machine-id", "/var/lib/dbus/machine-id"};

std::string ReadMachineIdLine(const char *path)
{
    std::ifstream file(path);
    if (!file)
    {
        return "";
    }
    std::string line;
    std::getline(file, line);
    const size_t begin = line.find_first_not_of(" \t\r\n");
    if (begin == std::string::npos)
    {
        return "";
    }
    const size_t end = line.find_last_not_of(" \t\r\n");
    return line.substr(begin, end - begin + 1);
}

// Placeholder ids would map unrelated hosts to one socket name.
bool IsUsableMachineId(const std::string &id)
{
    if (id.empty() || id == "uninitialized")
    {
        return false;
    }
    return id.find_first_not_of('0') != std::string::npos;
}

std::string GetStableMachineId()
{
    for (const char *path : kMachineIdFiles)
    {
        const std::string id = ReadMachineIdLine(path);
        if (IsUsableMachineId(id))
        {
            return id;
        }
    }
    return "";
}
}  // namespace

std::string GetHostUid()
{
    static const std::string uid = []()
    {
        // machine-id survives NIC changes; the MAC fallback does not.
        const std::string machineId = GetStableMachineId();
        if (!machineId.empty())
        {
            const std::string id = std::to_string(CalcHashId("machine-id:" + machineId));
            LOG(INFO) << "hostUid " << id << " derived from machine-id";
            return id;
        }
        const std::string macId = GetMacHostUid();
        if (macId.empty())
        {
            LOG(WARNING) << "hostUid unavailable: no machine-id or MAC address";
            return std::string();
        }
        LOG(INFO) << "hostUid " << macId << " derived from MAC";
        return macId;
    }();
    return uid;
}

std::string GetMacHostUid()
{
    static const uint8_t SECOND_LEAST_BIT = 1 << 1;
    struct ifaddrs *ifaddr = nullptr;
    if (getifaddrs(&ifaddr) == -1)
    {
        if (ifaddr != nullptr)
        {
            freeifaddrs(ifaddr);
        }
        return "";
    }
    std::vector<std::string> universalMacAddrs;
    std::vector<std::string> localMacAddrs;
    for (struct ifaddrs *ifa = ifaddr; ifa != nullptr; ifa = ifa->ifa_next)
    {
        if (ifa->ifa_addr == nullptr || ifa->ifa_addr->sa_family != AF_PACKET)
        {
            continue;
        }
        if ((ifa->ifa_flags & IFF_LOOPBACK) != 0)
        {
            continue;
        }
        struct sockaddr_ll *lladdr = ReinterpretConvert<struct sockaddr_ll *>(ifa->ifa_addr);
        uint32_t len = static_cast<uint32_t>(lladdr->sll_halen);
        if (len > 0)
        {
            std::string addr;
            for (uint32_t i = 0; i < len; ++i)
            {
                std::string hexAddr = IntToHexStr(static_cast<uint16_t>(lladdr->sll_addr[i]));
                addr += (hexAddr.length() > 1) ? hexAddr : ("0" + hexAddr);
            }
            if ((lladdr->sll_addr[0] & SECOND_LEAST_BIT) == 0)
            {
                universalMacAddrs.emplace_back(addr);
            }
            else
            {
                localMacAddrs.emplace_back(addr);
            }
        }
    }
    if (ifaddr != nullptr)
    {
        freeifaddrs(ifaddr);
    }
    if (universalMacAddrs.empty() && localMacAddrs.empty())
    {
        return "";
    }
    auto &macAddrs = universalMacAddrs.empty() ? localMacAddrs : universalMacAddrs;
    std::sort(macAddrs.begin(), macAddrs.end());
    return std::to_string(CalcHashId(join(macAddrs, "-")));
}

bool CreateMsmonitorLogPath(std::string &path)
{
    const char *logPathEnvVal = getenv("MSMONITOR_LOG_PATH");
    std::string logPath;
    bool envSpecified = (logPathEnvVal != nullptr && logPathEnvVal[0] != '\0');
    if (envSpecified)
    {
        // 显式指定：直接作为日志目录（Python 侧指向会话目录的 log/，glog 从开始就写入最终位置）
        logPath = logPathEnvVal;
    }
    else
    {
        char cwdPath[PATH_MAX] = {0};
        if (getcwd(cwdPath, PATH_MAX) != nullptr)
        {
            logPath = cwdPath;
        }
        if (!logPath.empty())
        {
            // 默认 cwd/msmonitor_log_<设备ID>（取不到设备时 msmonitor_log）
            int32_t devId = -1;
            logPath += dcmi::DcmiApiLoader::GetCurrentDevice(devId) ? "/msmonitor_log_" + std::to_string(devId)
                                                                    : "/msmonitor_log";
        }
    }
    if (logPath.empty())
    {
        fprintf(stderr, "[ERROR] Failed to get msmonitor log path.\n");
        return false;
    }
    std::string absPath = PathUtils::RelativeToAbsPath(logPath);
    if (PathUtils::DirPathCheck(absPath))
    {
        std::string realPath = PathUtils::RealPath(absPath);
        if (PathUtils::CreateDir(realPath))
        {
            path = realPath;
            return true;
        }
        fprintf(stderr, "[ERROR] Create LOG_PATH: %s failed.\n", realPath.c_str());
    }
    else
    {
        fprintf(stderr, "[ERROR] LOG_PATH: %s of Msmonitor is invalid.\n", absPath.c_str());
    }
    return false;
}

std::string GetCurrentUserHomePath()
{
    static std::string homePath = []() -> std::string
    {
        struct passwd *pw = getpwuid(getuid());
        if (pw == nullptr || pw->pw_dir == nullptr)
        {
            LOG(ERROR) << "Failed to get current user info";
            return "";
        }
        return std::string(pw->pw_dir);
    }();
    return homePath;
}

void InitMsMonitorLog()
{
    if (!google::IsGoogleLoggingInitialized())
    {
        std::string logPath;
        if (CreateMsmonitorLogPath(logPath))
        {
            fprintf(stderr, "[INFO] [%d] msMonitor log will record to %s\n", GetProcessId(), logPath.c_str());
            logPath = logPath + "/msmonitor_";
            // 空 basename = 不生成 MsMonitor.INFO 等符号链接（仅指向最新日志）
            google::SetLogSymlink(google::GLOG_INFO, "");
            google::SetLogSymlink(google::GLOG_WARNING, "");
            google::SetLogSymlink(google::GLOG_ERROR, "");
            google::SetLogSymlink(google::GLOG_FATAL, "");
            google::InitGoogleLogging("MsMonitor");
            google::SetStderrLogging(google::GLOG_ERROR);
            google::SetLogDestination(google::GLOG_INFO, logPath.c_str());
            google::SetLogFilenameExtension(".log");
        }
        else
        {
            fprintf(stderr, "Failed to create log path, log will not record\n");
        }
    }
}

std::string GetCommunicationDataTypeName(msptiCommunicationDataType dataType)
{
    static const std::unordered_map<msptiCommunicationDataType, std::string> DATA_TYPE = {
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_INT8, "INT8"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_INT16, "INT16"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_INT32, "INT32"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_INT64, "INT64"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_UINT8, "UINT8"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_UINT16, "UINT16"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_UINT32, "UINT32"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_UINT64, "UINT64"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_FP16, "FP16"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_FP32, "FP32"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_FP64, "FP64"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_BFP16, "BFP16"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_INT128, "INT128"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_HIF8, "HIF8"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_FP8E4M3, "FP8E4M3"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_FP8E5M2, "FP8E5M2"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_FP8E8M0, "FP8E8M0"},
        {msptiCommunicationDataType::MSPTI_ACTIVITY_COMMUNICATION_INVALID_TYPE, "INVALID_TYPE"}};
    auto it = DATA_TYPE.find(dataType);
    return it != DATA_TYPE.end() ? it->second : "INVALID_TYPE";
}
}  // namespace ipc_monitor
}  // namespace dynolog_npu
