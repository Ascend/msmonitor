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

#include <map>
#include <vector>

#include "ProcessTypes.h"

namespace msmonitor::process
{

// One reader owns one rank and one training process across all rotated files.
class JsonlReader
{
   public:
    using LineConsumer = std::function<void(const JsonlLine &)>;

    explicit JsonlReader(const Options &options) : options_(options), processId_(options.processId) {}

    // Snapshot the names first, then read each file up to its observed size in small chunks.
    // Only a confirmed producer stop seals unterminated records. Keep offsets across collections.
    ReadBatch Poll(const LineConsumer &consume, bool producerStopped = false);
    void WarnPartialLines() const;

   private:
    struct Cursor
    {
        std::uintmax_t offset{0};
        std::uintmax_t line{0};
        std::string pending;
    };

    struct FileSnapshot
    {
        std::filesystem::path file;
        std::uintmax_t size;
    };

    std::vector<FileSnapshot> SnapshotFiles();
    bool ReadAppendedBytes(const FileSnapshot &snapshot, Cursor &cursor, const LineConsumer &consume);
    void EmitCompleteLines(const std::filesystem::path &file, Cursor &cursor, const LineConsumer &consume);
    bool EmitTail(const std::filesystem::path &file, Cursor &cursor, const LineConsumer &consume);

    Options options_;
    std::optional<std::uint64_t> processId_;
    std::map<std::filesystem::path, Cursor> cursors_;
};
}  // namespace msmonitor::process
