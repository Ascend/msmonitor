/*
 * Copyright (C) 2025-2025. Huawei Technologies Co., Ltd. All rights reserved.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#ifndef DYNOLOG_UTIL_H
#define DYNOLOG_UTIL_H

#include <cstdint>
#include <string>

namespace dynolog
{
struct PathUtils
{
    static bool DirPathCheck(const std::string &path);
    static bool Access(const std::string &path, const int &mode);
    static bool Exist(const std::string &path);
    static bool IsSoftLink(const std::string &path);
    static bool IsFile(const std::string &path);
    static bool IsDirectory(const std::string &path);
    static bool IsWritableByOthers(const std::string &path);
    static bool IsOwner(const std::string &path);
    static std::string GetAbsolutePath(const std::string &path);
};
bool IsRoot();
// Validates JSON nesting depth and rejects objects containing duplicate keys.
bool CheckJsonDepth(const std::string &json_str);
std::string GetCurrentUserHomePath();
uint64_t CalcHashId(const std::string &data);
std::string GetHostUid();
}  // namespace dynolog
#endif
