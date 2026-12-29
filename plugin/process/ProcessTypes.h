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

#include <chrono>
#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <functional>
#include <iosfwd>
#include <map>
#include <memory>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

#include "JsonRecord.h"
#include "ProcessConstants.h"

namespace msmonitor::process
{

struct StepDataOutput;

struct GroupSnapshot
{
    std::map<std::string, std::string> names;  // HCCL commName -> framework group name for this rank.
    std::int64_t timestampMs{0};
};

// Both local exporters call their sink once per complete file.
using MetricSink =
    std::function<void(std::int64_t rank, std::uint64_t first, std::uint64_t last, const std::string &jsonl)>;
using RenderTrace = std::function<void(std::ostream &)>;
using TraceSink = std::function<void(std::int64_t rank, std::uint64_t first, std::uint64_t last, RenderTrace render)>;

struct Options
{
    std::filesystem::path inputDir;
    std::int64_t rank{ProcessConstants::UnspecifiedRank};
    // Required for unranked files or to disambiguate multiple processes for a rank.
    std::optional<std::uint64_t> processId;
    std::chrono::milliseconds pollInterval{ProcessConstants::PollInterval};
    std::size_t queueCapacity{ProcessConstants::QueueCapacity};
    std::size_t readChunkBytes{ProcessConstants::ReadChunkBytes};
    std::size_t maxLineBytes{ProcessConstants::MaxLineBytes};
    // Budget for serialized records retained by the analyser.
    std::size_t maxBufferedInputBytes{ProcessConstants::MaxBufferedInputBytes};
    std::size_t quietBatches{ProcessConstants::QuietBatches};
    std::chrono::milliseconds emptyPollGrace{std::chrono::seconds{30}};
    bool recursiveInput{true};
    std::function<void(const StepDataOutput &)> onLiveStep{};
    bool enableMetric{true};
};

// Both views are borrowed only for the synchronous ProcessLine callback.
struct JsonlLine
{
    const std::filesystem::path &file;
    std::uintmax_t lineNumber{0};
    std::string_view text;
};

struct ReadBatch
{
    bool hasData{false};
    bool hasPartialLine{false};
    bool incompleteTail{false};  // A stopped producer left a malformed final record.
};

struct StepBoundary
{
    std::uint64_t stepId;
    std::uint64_t startNs;
    std::uint64_t endNs;
};

struct StepEvent
{
    std::uint64_t startNs;
    std::uint64_t endNs;
    JsonRecord data;
};

using StepEventPtr = std::shared_ptr<const StepEvent>;
using StepMarkerDecoder = std::function<std::optional<StepBoundary>(const StepEvent &)>;

enum class StepCompletion
{
    QuietBatch,
    EndOfInput,
    Stopped
};
struct StepAnalysis;

struct StepDataOutput
{
    StepBoundary boundary;
    std::int64_t rank;
    // pid of the collector that wrote the source JSONL; workers are rebuilt by pid so a single instance
    // always produces same-origin step data.
    std::uint64_t processId{0};
    StepCompletion completion{StepCompletion::Stopped};
    std::vector<StepEventPtr> events;
    std::vector<StepEventPtr> ownedEvents;
    std::shared_ptr<const StepAnalysis> analysis;
    std::optional<StepBoundary> hostBoundary;
};

using StepDataPtr = std::shared_ptr<const StepDataOutput>;
using EmitStepData = std::function<void(StepDataPtr)>;
}  // namespace msmonitor::process
