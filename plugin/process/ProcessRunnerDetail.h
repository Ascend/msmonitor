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
#pragma once

#include <charconv>
#include <cstdint>
#include <filesystem>
#include <string>
#include <string_view>
#include <system_error>

#include "ProcessConstants.h"

// Internal implementation detail; split into a separate header only to make it unit-testable, not a public
// interface.
namespace msmonitor::process_runner::detail
{

// The current latest data file for a rank
struct RankFile
{
    std::int64_t rank{process::ProcessConstants::Unranked};
    std::uint64_t processId{0};
    // The timestamp in the filename is fixed-width at 17 digits, so it can be compared directly, avoiding
    // per-file stat
    std::uint64_t timestamp{0};
    // True when the timestamp segment parsed; on failure timestamp degrades to 0 and the file is still processed,
    // only without startup filtering.
    bool timestampValid{false};
    std::filesystem::path path;
};

// File naming convention msmonitor_<pid>_<timestamp>_<rank>.jsonl; rank is after the last '_'.
inline bool ParseRankFileName(const std::filesystem::path &path, RankFile &rankFile)
{
    const std::string name = path.filename().string();
    // Bind string constants with string_view to avoid constructing a std::string for each directory entry
    constexpr std::string_view prefix{process::ProcessConstants::FilePrefix};
    constexpr std::string_view suffix{process::ProcessConstants::FileExtension};
    if (name.size() <= prefix.size() + suffix.size() || name.compare(0, prefix.size(), prefix) != 0 ||
        name.compare(name.size() - suffix.size(), suffix.size(), suffix) != 0)
    {
        return false;
    }

    // Only create a view over name; do not copy the filename body
    const std::string_view body(name.data() + prefix.size(), name.size() - prefix.size() - suffix.size());
    const auto first = body.find('_');
    const auto last = body.rfind('_');
    if (first == std::string_view::npos || first == last)
    {
        return false;
    }

    std::uint64_t processId = 0;
    auto pidResult = std::from_chars(body.data(), body.data() + first, processId);
    if (pidResult.ec != std::errc() || pidResult.ptr != body.data() + first || processId == 0)
    {
        return false;
    }

    std::uint64_t timestamp = 0;
    bool timestampValid = false;
    auto stampResult = std::from_chars(body.data() + first + 1, body.data() + last, timestamp);
    if (stampResult.ec == std::errc() && stampResult.ptr == body.data() + last)
    {
        timestampValid = true;
    }
    else
    {
        // Do not drop the file when the timestamp is missing or non-numeric; degrade to the minimum value
        // for comparison
        timestamp = 0;
    }

    std::int64_t rank = process::ProcessConstants::Unranked;
    auto rankResult = std::from_chars(body.data() + last + 1, body.data() + body.size(), rank);
    if (rankResult.ec != std::errc() || rankResult.ptr != body.data() + body.size() || rank < 0)
    {
        return false;
    }

    rankFile = RankFile{rank, processId, timestamp, timestampValid, path};
    return true;
}

// Only files stamped later than the processor startup moment are replayed; older ones would replay history;
// files whose timestamp failed to parse (timestamp degrades to 0) are kept and still replayed, preserving the
// "never drop a file" contract of the parsing layer.
inline bool ShouldReplayFile(const RankFile &file, std::uint64_t startupStamp)
{
    return !file.timestampValid || file.timestamp > startupStamp;
}

}  // namespace msmonitor::process_runner::detail
