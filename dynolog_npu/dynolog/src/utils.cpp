/*
 * -------------------------------------------------------------------------
 * This file is part of the MindStudio project.
 * Copyright (c) 2025 Huawei Technologies Co.,Ltd.
 *
 * MindStudio is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *
 *          http://license.coscl.org.cn/MulanPSL2
 *
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 * -------------------------------------------------------------------------
 */

#include "dynolog/src/utils.h"

#include <glog/logging.h>
#include <ifaddrs.h>
#include <libgen.h>
#include <net/if.h>
#include <netinet/in.h>
#include <netpacket/packet.h>
#include <pwd.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <climits>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <nlohmann/json.hpp>
#include <sstream>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace dynolog
{
namespace
{
constexpr int INPUT_DIR_CHECK_MODE = R_OK | X_OK;
constexpr mode_t OTHERS_WRITE_MASK = S_IWGRP | S_IWOTH;
const std::unordered_map<std::string, std::string> INVALID_CHAR = {
    {"\n", "\\n"},         {"\f", "\\f"},  {"\r", "\\r"}, {"\b", "\\b"},  {"\t", "\\t"}, {"\v", "\\v"},
    {"\u007F", "\\u007F"}, {"\"", "\\\""}, {"'", "\'"},   {"\\", "\\\\"}, {"%", "\\%"},  {">", "\\>"},
    {"<", "\\<"},          {"|", "\\|"},   {"&", "\\&"},  {"$", "\\$"}};

// Escapes and truncates external input before it is written to the log.
std::string SanitizeLogString(const std::string &value)
{
    constexpr size_t MAX_LOG_LEN = 64;
    std::string result;
    for (size_t i = 0; i < value.size() && result.size() < MAX_LOG_LEN; ++i)
    {
        unsigned char c = static_cast<unsigned char>(value[i]);
        if (c >= 0x20 && c < 0x7F && c != '\\' && c != '"')
        {
            result += static_cast<char>(c);
            continue;
        }
        char buffer[8] = {0};
        std::snprintf(buffer, sizeof(buffer), "\\x%02X", c);
        result += buffer;
    }
    if (value.size() > MAX_LOG_LEN)
    {
        result += "...";
    }
    return result;
}
}  // namespace

bool PathUtils::Access(const std::string &path, const int &mode)
{
    if (path.empty())
    {
        LOG(ERROR) << "The file path is empty.";
        return false;
    }
    return access(path.c_str(), mode) == 0;
}

bool PathUtils::Exist(const std::string &path) { return Access(path, F_OK); }

bool PathUtils::IsSoftLink(const std::string &path)
{
    if (path.empty())
    {
        LOG(ERROR) << "The file path is empty.";
        return false;
    }
    return std::filesystem::exists(path) && std::filesystem::is_symlink(path);
}

bool PathUtils::IsFile(const std::string &path)
{
    if (path.empty())
    {
        LOG(ERROR) << "The file path is empty.";
        return false;
    }
    struct stat fileStat;
    if (stat(path.c_str(), &fileStat) != 0)
    {
        LOG(ERROR) << "The file stat failed, path: " << path;
        return false;
    }
    return S_ISREG(fileStat.st_mode);
}

bool PathUtils::IsDirectory(const std::string &path)
{
    if (path.empty())
    {
        LOG(ERROR) << "The file path is empty.";
        return false;
    }
    return std::filesystem::exists(path) && std::filesystem::is_directory(path);
}

bool PathUtils::IsWritableByOthers(const std::string &path)
{
    struct stat fileStat;
    if (stat(path.c_str(), &fileStat) != 0)
    {
        LOG(ERROR) << "The file stat failed, path: " << path;
        return true;
    }
    return (fileStat.st_mode & OTHERS_WRITE_MASK) != 0;
}

bool PathUtils::IsOwner(const std::string &path)
{
    struct stat info;
    if (stat(path.c_str(), &info) != 0)
    {
        LOG(ERROR) << "The file stat failed, path: " << path;
        return false;
    }
    uid_t current_uid = getuid();
    if (info.st_uid != current_uid)
    {
        return false;
    }
    return true;
}

std::string PathUtils::GetAbsolutePath(const std::string &path)
{
    try
    {
        std::string absPath = std::filesystem::absolute(path).lexically_normal().string();
        if (absPath != "/" && !absPath.empty() && absPath.back() == '/')
        {
            absPath.pop_back();
        }
        return absPath;
    }
    catch (const std::filesystem::filesystem_error &e)
    {
        LOG(ERROR) << "Failed to get absolute path: " << e.what();
        return "";
    }
}

bool PathUtils::DirPathCheck(const std::string &path)
{
    if (path.empty())
    {
        LOG(ERROR) << "The path is empty.";
        return false;
    }
    if (path.size() > PATH_MAX)
    {
        LOG(ERROR) << "The length of path is too long, max allowed: " << PATH_MAX;
        return false;
    }
    for (auto &item : INVALID_CHAR)
    {
        if (path.find(item.first) != std::string::npos)
        {
            LOG(WARNING) << "The path contains invalid character: " << item.first;
        }
    }
    std::string absPath = GetAbsolutePath(path);
    if (!Exist(path))
    {
        LOG(ERROR) << "The path does not exists: " << absPath;
        return false;
    }
    if (!IsDirectory(absPath))
    {
        LOG(ERROR) << "The path is not a directory: " << absPath;
        return false;
    }
    if (IsSoftLink(absPath))
    {
        LOG(WARNING) << "The path is a soft link: " << absPath;
    }
    if (!Access(absPath, INPUT_DIR_CHECK_MODE))
    {
        LOG(WARNING) << "The path is not readable: " << absPath;
    }
    return true;
}

bool IsRoot() { return getuid() == 0; }

class JsonDepthCheckSAX : public nlohmann::json::json_sax_t
{
   public:
    bool null() override { return true; }
    bool boolean(bool) override { return true; }
    bool number_integer(nlohmann::json::number_integer_t) override { return true; }
    bool number_unsigned(nlohmann::json::number_unsigned_t) override { return true; }
    bool number_float(nlohmann::json::number_float_t, const std::string &) override { return true; }
    bool string(nlohmann::json::string_t &) override { return true; }
    bool binary(nlohmann::json::binary_t &) override { return true; }
    bool key(nlohmann::json::string_t &val) override
    {
        if (objectKeys_.empty())
        {
            return true;
        }
        if (!objectKeys_.back().insert(val).second)
        {
            throw std::runtime_error("JSON object contains duplicate key: " + SanitizeLogString(val));
        }
        return true;
    }
    bool parse_error(std::size_t, const std::string &, const nlohmann::json::exception &) override { return false; }

    bool start_object(std::size_t) override
    {
        depth_++;
        objectKeys_.emplace_back();
        if (depth_ > MAX_DEPTH)
        {
            throw std::runtime_error("JSON depth exceeds maximum allowed depth");
        }
        return true;
    }

    bool end_object() override
    {
        depth_--;
        if (!objectKeys_.empty())
        {
            objectKeys_.pop_back();
        }
        return true;
    }

    bool start_array(std::size_t) override
    {
        depth_++;
        if (depth_ > MAX_DEPTH)
        {
            throw std::runtime_error("JSON depth exceeds maximum allowed depth");
        }
        return true;
    }

    bool end_array() override
    {
        depth_--;
        return true;
    }

   private:
    int depth_ = 0;
    const int MAX_DEPTH = 10;
    std::vector<std::unordered_set<std::string>> objectKeys_;
};

bool CheckJsonDepth(const std::string &json_str)
{
    JsonDepthCheckSAX sax;
    try
    {
        return nlohmann::json::sax_parse(json_str, &sax);
    }
    catch (const std::exception &e)
    {
        LOG(ERROR) << "JSON structure check failed: " << e.what();
        return false;
    }
}

std::string GetCurrentUserHomePath()
{
    static std::string home_path = []() -> std::string
    {
        struct passwd *pw = getpwuid(getuid());
        if (pw == nullptr || pw->pw_dir == nullptr)
        {
            LOG(ERROR) << "Failed to get current user info";
            return "";
        }
        return std::string(pw->pw_dir);
    }();
    return home_path;
}

std::string Join(const std::vector<std::string> &strs, const std::string &delimiter)
{
    std::stringstream ss;
    for (size_t i = 0, len = strs.size(); i < len; ++i)
    {
        ss << strs[i] << (i == len - 1 ? "" : delimiter);
    }
    return ss.str();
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

template <typename T>
std::string IntToHexStr(T number)
{
    std::stringstream strStream;
    strStream << std::hex << number;
    return strStream.str();
}

namespace
{
// Keep in sync with plugin/ipc_monitor/utils/utils.cpp.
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
        struct sockaddr_ll *lladdr = reinterpret_cast<struct sockaddr_ll *>(ifa->ifa_addr);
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
    return std::to_string(CalcHashId(Join(macAddrs, "-")));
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
}  // namespace dynolog
