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
#include "StepDataAnalyser.h"

#include <glog/logging.h>

#include <algorithm>
#include <array>
#include <charconv>
#include <chrono>
#include <deque>
#include <iterator>
#include <limits>
#include <map>
#include <stdexcept>
#include <string_view>
#include <utility>

#include "StepAnalysis.h"

namespace msmonitor::process
{
namespace
{

enum EventSide : std::size_t
{
    Device,
    Host,
    SideCount
};

// Check fields used by analysis and the asynchronous exporters before publishing a record.
EventSide ValidateEvent(const JsonRecord &data, std::string_view kind)
{
    data.StringView("name", "");
    data.Uint("processId", 0);
    const auto source = data.StringView("sourceKind", "");
    const bool isOp = kind == "Kernel" || kind == "Communication";
    const bool onDevice = isOp || data.Get("deviceId");
    if (onDevice)
    {
        data.Uint("deviceId");
        if (isOp)
        {
            data.Uint("streamId");
            data.StringView("type", "");
            data.StringView("commName", "");
        }
        else
        {
            data.Uint("streamId", 0);
        }
    }
    if (!onDevice || source == "Host")
    {
        data.Uint("threadId", 0);
    }
    if (kind == ProcessConstants::MarkerKind)
    {
        data.Uint("id", 0);
        data.StringView("domain", "");
    }
    return source == "Device" || (source.empty() && onDevice) ? Device : Host;
}

std::optional<StepBoundary> DecodeStepMarker(const StepEvent &event)
{
    const auto &data = event.data;
    const auto source = data.StringView("sourceKind", "");
    if ((source != "Device" && source != "Host") || data.StringView("domain", "") != "default")
    {
        return {};
    }
    const auto name = data.StringView("name", "");
    constexpr std::string_view prefix{"step "};
    if (name.rfind(prefix, 0) != 0)
    {
        return {};
    }
    std::uint64_t id{};
    const auto end = name.data() + name.size();
    const auto parsed = std::from_chars(name.data() + prefix.size(), end, id);
    if (parsed.ec != std::errc{} || parsed.ptr != end)
    {
        return {};
    }
    return StepBoundary{id, event.startNs, event.endNs};
}

std::optional<std::uint64_t> MarkerId(const StepEventPtr &event)
{
    const auto id = event->data.Get("id");
    return yyjson_is_uint(id) ? std::optional{yyjson_get_uint(id)} : std::nullopt;
}

std::uint64_t IntervalEnd(std::uint64_t start, std::uint64_t end)
{
    // A point at UINT64_MAX cannot belong to a representable half-open step.
    return end == start && end != std::numeric_limits<std::uint64_t>::max() ? end + 1 : end;
}

// Treat instantaneous markers as points in a half-open step interval.
bool Intersects(const StepEvent &event, const StepBoundary &step)
{
    return event.startNs < step.endNs &&
           (event.endNs > step.startNs || (event.startNs == event.endNs && event.startNs >= step.startNs));
}

const char *CompletionReason(StepCompletion completion)
{
    switch (completion)
    {
        case StepCompletion::QuietBatch:
            return "quiet batch";
        case StepCompletion::EndOfInput:
            return "end of input";
        case StepCompletion::Stopped:
            return "incomplete";
    }
    return "unknown";
}
}  // namespace

struct StepDataAnalyser::Impl
{
    struct CachedEvent
    {
        StepEventPtr event;
        std::size_t inputBytes;
        bool assigned{false};
        bool owned{false};
    };

    using Boundaries = std::map<std::pair<std::uint64_t, std::uint64_t>, StepBoundary>;

    struct Lane
    {
        std::deque<CachedEvent> events;
        std::vector<Interval> batchIntervals;
        std::optional<std::uint64_t> publishedEnd;
        std::uint64_t discardedUntil{0};
        bool sorted{true};
    };

    struct StepMarker
    {
        StepBoundary boundary;
        StepEventPtr event;
        std::size_t inputBytes;
    };

    struct PendingStep
    {
        std::array<std::optional<StepMarker>, SideCount> markers;
        std::uint64_t observedBatch{0};
        std::size_t quietBatches{0};

        const StepBoundary &Boundary(std::size_t side) const
        {
            return markers[side] ? markers[side]->boundary : markers[side == Host ? Device : Host]->boundary;
        }
    };

    Impl(Options config, StepMarkerDecoder decoder, std::function<void(const JsonRecord &)> metadataSink)
        : options_(std::move(config)), decodeStep_(std::move(decoder)), metadataSink_(std::move(metadataSink))
    {
    }

    bool ProcessLine(const JsonlLine &line, const EmitStepData &emit)
    {
        if (line.text.find_first_not_of(" \t\r\n") == std::string_view::npos)
        {
            return false;
        }
        std::optional<StepEvent> parsed;
        EventSide side;
        std::string_view kind{"unknown"};
        try
        {
            auto &event = parsed.emplace(StepEvent{0, 0, JsonRecord(line.text)});
            const auto &data = event.data;
            kind = data.StringView(ProcessConstants::KindKey);
            if (kind.empty())
            {
                throw JsonRecord::Invalid("empty event kind");
            }
            const bool footer = kind == ProcessConstants::RankDeviceMapKind;
            if (footer || kind == ProcessConstants::ParallelGroupInfoKind)
            {
                if (footer && (!yyjson_is_int(data.Get("rank")) || !yyjson_is_arr(data.Get("device"))))
                {
                    throw JsonRecord::Invalid("invalid rank or device list");
                }
                if (metadataSink_)
                {
                    metadataSink_(data);
                }
                VLOG(1) << "Process received non-timed metadata, kind: " << kind << ", rank: " << options_.rank;
                // JsonlProcessManager::RunPostTask writes this after the last activity records.
                return footer && yyjson_get_sint(data.Get("rank")) == options_.rank;
            }
            event.startNs = data.Uint(ProcessConstants::StartNsKey);
            event.endNs = data.Uint(ProcessConstants::EndNsKey);
            if (event.endNs < event.startNs)
            {
                throw JsonRecord::Invalid("event end precedes start, start_ns: " + std::to_string(event.startNs) +
                                          ", end_ns: " + std::to_string(event.endNs));
            }
            side = ValidateEvent(data, kind);
        }
        catch (const JsonRecord::Invalid &e)
        {
            ++stats_.invalid;
            if (stats_.invalid <= 5 || stats_.invalid % 1000 == 0)
            {
                kind = kind.substr(0, 64);
                LOG(ERROR) << "Process skipped invalid record, rank: " << options_.rank << ", file: " << line.file
                           << ", line: " << line.lineNumber << ", kind: " << kind.substr(0, kind.find_first_of("\r\n"))
                           << ", count: " << stats_.invalid << ", reason: " << e.what();
            }
            return false;
        }
        auto &event = *parsed;
        const auto start = event.startNs;
        const auto end = event.endNs;
        const auto boundary = kind == ProcessConstants::MarkerKind ? decodeStep_(event) : std::nullopt;
        auto &lane = lanes_[side];
        // Step markers identify their own step. Other ranges may cross a sealed interval.
        const bool late = boundary ? (publishedStep_ && boundary->stepId <= *publishedStep_)
                                   : (lane.publishedEnd && start < *lane.publishedEnd && end <= *lane.publishedEnd);
        if (late)
        {
            ++stats_.late;
            if (boundary)
            {
                LOG(ERROR) << "Process skipped late step marker, rank: " << options_.rank
                           << ", step: " << boundary->stepId << ", last published: " << *publishedStep_;
            }
            else if (stats_.late <= 5 || stats_.late % 1000 == 0)
            {
                LOG(ERROR) << "Process skipped late record, rank: " << options_.rank << ", file: " << line.file
                           << ", line: " << line.lineNumber << ", start_ns: " << start << ", end_ns: " << end;
            }
            return false;
        }
        auto record = std::make_shared<StepEvent>(std::move(event));
        if (boundary)
        {
            if (!RecordStepMarker(side, {*boundary, std::move(record), line.text.size()}))
            {
                return false;
            }
        }
        else
        {
            lane.sorted = lane.sorted && (lane.events.empty() || lane.events.back().event->startNs <= start);
            lane.events.push_back({std::move(record), line.text.size()});
        }
        lane.batchIntervals.emplace_back(start, IntervalEnd(start, end));
        bufferedInputBytes_ += line.text.size();
        if (bufferedInputBytes_ > options_.maxBufferedInputBytes)
        {
            RelievePressure(emit);
        }
        return false;
    }

    bool RecordStepMarker(EventSide side, StepMarker marker)
    {
        const auto &boundary = marker.boundary;
        if (boundary.endNs <= boundary.startNs)
        {
            ++stats_.invalidMarkers;
            LOG(ERROR) << "Process skipped invalid step marker, rank: " << options_.rank
                       << ", step: " << boundary.stepId;
            return false;
        }
        auto &step = steps_[boundary.stepId];
        auto &current = step.markers[side];
        if (current)
        {
            if (current->boundary.startNs != boundary.startNs || current->boundary.endNs != boundary.endNs ||
                MarkerId(current->event) != MarkerId(marker.event))
            {
                ++stats_.invalidMarkers;
                LOG(ERROR) << "Process skipped conflicting step marker, rank: " << options_.rank
                           << ", step: " << boundary.stepId << ", side: " << (side == Host ? "Host" : "Device");
            }
            return false;
        }
        const auto &other = step.markers[side == Host ? Device : Host];
        if (other)
        {
            const auto markerId = MarkerId(marker.event);
            const auto otherId = MarkerId(other->event);
            if (markerId && otherId && markerId != otherId)
            {
                ++stats_.invalidMarkers;
                LOG(ERROR) << "Process step marker IDs disagree, rank: " << options_.rank
                           << ", step: " << boundary.stepId << ", ignoring Host marker";
                if (side == Host)
                {
                    return false;
                }
                bufferedInputBytes_ -= other->inputBytes;
                step.markers[Host].reset();
            }
        }
        current = std::move(marker);
        step.observedBatch = batchId_;
        step.quietBatches = 0;
        return true;
    }

    void EndBatch(const ReadBatch &batch, const EmitStepData &emit)
    {
        for (auto &lane : lanes_)
        {
            lane.batchIntervals = MergeIntervals(std::move(lane.batchIntervals));
        }
        // Empty polls may fall between two writer flushes; allow a full flush interval before sealing.
        const auto now = std::chrono::steady_clock::now();
        const bool timed = !lanes_[Host].batchIntervals.empty() || !lanes_[Device].batchIntervals.empty();
        if (timed || batch.hasPartialLine)
        {
            lastInput_ = now;
        }
        const bool canConfirm = timed || now - lastInput_ >= options_.emptyPollGrace;
        for (auto &[id, step] : steps_)
        {
            bool quiet = canConfirm && !batch.hasPartialLine && batchId_ > step.observedBatch;
            for (std::size_t side = 0; side < SideCount && quiet; ++side)
            {
                const auto &boundary = step.Boundary(side);
                const auto &intervals = lanes_[side].batchIntervals;
                const auto found = std::lower_bound(intervals.begin(), intervals.end(), boundary.startNs,
                                                    [](const Interval &interval, std::uint64_t time)
                                                    { return interval.second <= time; });
                quiet = found == intervals.end() || found->first >= boundary.endNs;
            }
            step.quietBatches = quiet ? step.quietBatches + 1 : 0;
        }
        PublishSteps(StepCompletion::QuietBatch, emit);
        for (auto &lane : lanes_)
        {
            lane.batchIntervals.clear();
        }
        ++batchId_;
    }

    using Progress = std::array<std::uint64_t, SideCount>;

    bool IsReady(const PendingStep &step, const Progress *progress) const
    {
        if (progress)
        {
            for (std::size_t side = 0; side < SideCount; ++side)
            {
                if (step.markers[side] && (*progress)[side] < step.Boundary(side).endNs)
                {
                    return false;
                }
            }
            return steps_.size() > 2;
        }
        // Give an identified marker one more quiet batch to receive its peer.
        if (step.quietBatches < options_.quietBatches)
        {
            return false;
        }
        if (step.markers[Device] && step.markers[Host])
        {
            return true;
        }
        const auto &marker = step.markers[Device] ? *step.markers[Device] : *step.markers[Host];
        return !MarkerId(marker.event) || step.quietBatches > options_.quietBatches;
    }

    void RelievePressure(const EmitStepData &emit)
    {
        ++stats_.reclaims;
        // Leave the newest two steps open. Host and Device markers can arrive separately.
        if (steps_.size() > 2)
        {
            Progress progress{};
            for (std::size_t side = 0; side < SideCount; ++side)
            {
                const auto later = std::find_if(std::next(steps_.rbegin()), steps_.rend(), [side](const auto &entry)
                                                { return entry.second.markers[side].has_value(); });
                if (later != steps_.rend())
                {
                    progress[side] = later->second.Boundary(side).startNs;
                }
            }
            PublishSteps(StepCompletion::QuietBatch, emit, &progress);
        }
        lastInput_ = std::chrono::steady_clock::now();
        // Retained steps must see a fresh poll before their quiet period can begin.
        for (auto &[id, step] : steps_)
        {
            step.observedBatch = batchId_;
        }
        for (auto &lane : lanes_)
        {
            lane.batchIntervals.clear();
        }
        if (bufferedInputBytes_ <= options_.maxBufferedInputBytes)
        {
            return;
        }
        // A single oversized step or a missing marker can prevent all progress.
        // Do not flush the exporters or reset their step windows.
        const auto incomplete = steps_.size();
        PublishSteps(StepCompletion::Stopped, emit);
        const auto lost = ClearEvents(true);
        stats_.discarded += lost;
        LOG(ERROR) << "Process input budget exhausted, rank: " << options_.rank << ", incomplete steps: " << incomplete
                   << ", discarded events: " << lost;
    }

    std::size_t ClearEvents(bool discarded = false)
    {
        std::size_t unassigned = 0;
        for (auto &lane : lanes_)
        {
            for (const auto &cached : lane.events)
            {
                unassigned += !cached.assigned;
                if (discarded)
                {
                    // A marker may arrive after its records were evicted.
                    const auto &event = *cached.event;
                    lane.discardedUntil = std::max(lane.discardedUntil, IntervalEnd(event.startNs, event.endNs));
                }
            }
            if (!discarded)
            {
                lane.discardedUntil = 0;
            }
            lane.events.clear();
            lane.batchIntervals.clear();
        }
        bufferedInputBytes_ = 0;
        return unassigned;
    }

    void PublishSteps(StepCompletion completion, const EmitStepData &emit, const Progress *progress = nullptr)
    {
        const auto ready = [&](const PendingStep &step)
        { return completion != StepCompletion::QuietBatch || IsReady(step, progress); };
        if (steps_.empty() || !ready(steps_.begin()->second))
        {
            return;
        }
        std::array<Boundaries, SideCount> boundaries;
        for (std::size_t side = 0; side < SideCount; ++side)
        {
            auto &lane = lanes_[side];
            if (!lane.sorted)
            {
                std::stable_sort(lane.events.begin(), lane.events.end(),
                                 [](const CachedEvent &left, const CachedEvent &right)
                                 { return left.event->startNs < right.event->startNs; });
                lane.sorted = true;
            }
            for (const auto &[id, step] : steps_)
            {
                const auto &boundary = step.Boundary(side);
                boundaries[side].emplace(std::make_pair(boundary.startNs, id), boundary);
            }
        }

        while (!steps_.empty() && ready(steps_.begin()->second))
        {
            const auto first = steps_.begin();
            BuildAndPublishStep(first->second, boundaries, completion, emit);
            const auto id = first->first;
            if (!stats_.published)
            {
                stats_.first = id;
            }
            else if (id - *publishedStep_ > 1)
            {
                stats_.missing += id - *publishedStep_ - 1;
                LOG(ERROR) << "Process missing steps, rank: " << options_.rank << ", first: " << *publishedStep_ + 1
                           << ", last: " << id - 1;
            }
            ++stats_.published;
            publishedStep_ = id;
            steps_.erase(first);
        }
    }

    // Share crossing ranges with trace, and give each metric sample a single owner.
    std::size_t CollectLaneEvents(Lane &lane, const Boundaries &boundaries, const StepBoundary &boundary,
                                  StepDataOutput &output)
    {
        std::size_t unassigned = 0;
        const auto scanEnd = std::lower_bound(lane.events.begin(), lane.events.end(), boundary.endNs,
                                              [](const CachedEvent &cached, std::uint64_t time)
                                              { return cached.event->startNs < time; });
        const auto retainFrom = [&]
        {
            auto next = boundaries.begin();
            if (next->first == std::make_pair(boundary.startNs, boundary.stepId))
            {
                ++next;
            }
            return next == boundaries.end() ? boundary.endNs : std::min(boundary.endNs, next->first.first);
        }();
        const auto retained = std::remove_if(
            lane.events.begin(), scanEnd,
            [&](CachedEvent &cached)
            {
                const auto &event = *cached.event;
                if (Intersects(event, boundary))
                {
                    output.events.push_back(cached.event);
                    cached.assigned = true;
                    auto owner =
                        cached.owned
                            ? boundaries.begin()
                            : boundaries.upper_bound({event.startNs, std::numeric_limits<std::uint64_t>::max()});
                    while (owner != boundaries.begin())
                    {
                        --owner;
                        if (event.startNs < owner->second.endNs)
                        {
                            if (owner->second.stepId == boundary.stepId)
                            {
                                output.ownedEvents.push_back(cached.event);
                                cached.owned = true;
                            }
                            break;
                        }
                    }
                }
                // Retain points at the end boundary and ranges crossing it.
                const bool consumed =
                    event.endNs < retainFrom || (event.endNs == retainFrom && event.startNs < event.endNs);
                if (consumed)
                {
                    bufferedInputBytes_ -= cached.inputBytes;
                    unassigned += !cached.assigned;
                }
                return consumed;
            });
        lane.events.erase(retained, scanEnd);
        lane.publishedEnd = std::max(lane.publishedEnd.value_or(0), retainFrom);
        return unassigned;
    }

    void BuildAndPublishStep(const PendingStep &step, std::array<Boundaries, SideCount> &boundaries,
                             StepCompletion completion, const EmitStepData &emit)
    {
        const auto analysisStart = std::chrono::steady_clock::now();
        auto output = std::make_shared<StepDataOutput>();
        const auto &boundary = step.Boundary(Device);
        output->boundary = boundary;
        output->rank = options_.rank;
        output->processId = options_.processId.value_or(0);
        if (step.markers[Host])
        {
            output->hostBoundary = step.markers[Host]->boundary;
        }
        std::size_t unassigned = 0;
        for (std::size_t side = 0; side < SideCount; ++side)
        {
            const auto &sideBoundary = step.Boundary(side);
            if (sideBoundary.startNs < lanes_[side].discardedUntil)
            {
                completion = StepCompletion::Stopped;
            }
            unassigned += CollectLaneEvents(lanes_[side], boundaries[side], sideBoundary, *output);
            boundaries[side].erase({sideBoundary.startNs, sideBoundary.stepId});
            if (const auto &marker = step.markers[side])
            {
                output->events.push_back(marker->event);
                bufferedInputBytes_ -= marker->inputBytes;
            }
        }
        output->completion = completion;
        stats_.incomplete += completion == StepCompletion::Stopped;
        stats_.outside += unassigned;
        output->analysis = AnalyseStepIntervals(*output);
        const auto analysisUs =
            std::chrono::duration_cast<std::chrono::microseconds>(std::chrono::steady_clock::now() - analysisStart);
        const auto eventCount = output->events.size();
        const auto ownedEventCount = output->ownedEvents.size();
        const auto deviceCount = output->analysis->devices.size();
        emit(std::move(output));
        VLOG(1) << "Process step analysis complete, rank: " << options_.rank << ", step: " << boundary.stepId
                << ", events: " << eventCount << ", owned_events: " << ownedEventCount << ", devices: " << deviceCount
                << ", analysis_us: " << analysisUs.count() << ", completion: " << CompletionReason(completion);
    }

    Options options_;
    StepMarkerDecoder decodeStep_;
    std::function<void(const JsonRecord &)> metadataSink_;
    std::array<Lane, SideCount> lanes_;
    std::map<std::uint64_t, PendingStep> steps_;
    std::optional<std::uint64_t> publishedStep_;
    std::size_t bufferedInputBytes_{0};
    struct CollectionStats
    {
        std::uint64_t first{0};
        std::uint64_t published{0};
        std::uint64_t missing{0};
        std::size_t invalid{0};
        std::size_t late{0};
        std::size_t invalidMarkers{0};
        std::size_t outside{0};
        std::size_t reclaims{0};
        std::size_t discarded{0};
        std::size_t incomplete{0};
    } stats_;
    std::uint64_t batchId_{0};
    std::chrono::steady_clock::time_point lastInput_{};
};

StepDataAnalyser::StepDataAnalyser(Options options, std::function<void(const JsonRecord &)> metadataSink)
    : StepDataAnalyser(std::move(options), DecodeStepMarker, std::move(metadataSink))
{
}

StepDataAnalyser::StepDataAnalyser(Options options, StepMarkerDecoder decodeStep,
                                   std::function<void(const JsonRecord &)> metadataSink)
{
    if (options.rank < ProcessConstants::Unranked || !options.maxBufferedInputBytes || !options.quietBatches ||
        !decodeStep)
    {
        throw std::invalid_argument("invalid analyser options or step marker decoder");
    }
    impl_ = std::make_unique<Impl>(std::move(options), std::move(decodeStep), std::move(metadataSink));
}

StepDataAnalyser::~StepDataAnalyser() = default;

bool StepDataAnalyser::ProcessLine(const JsonlLine &line, const EmitStepData &emit)
{
    return impl_->ProcessLine(line, emit);
}

void StepDataAnalyser::EndBatch(const ReadBatch &batch, const EmitStepData &emit) { impl_->EndBatch(batch, emit); }

bool StepDataAnalyser::HasPendingSteps() const { return !impl_->steps_.empty(); }

void StepDataAnalyser::Finish(bool inputComplete, const EmitStepData &emit)
{
    const auto completion = inputComplete ? StepCompletion::EndOfInput : StepCompletion::Stopped;
    impl_->PublishSteps(completion, emit);
    const auto unassigned = impl_->ClearEvents();
    auto &stats = impl_->stats_;
    if (stats.published || stats.invalid || stats.late || stats.invalidMarkers || stats.reclaims || unassigned)
    {
        // Only gaps between published steps are known. Events outside a step can be legitimate.
        LOG(INFO) << "Process collection summary, rank: " << impl_->options_.rank
                  << ", first: " << (stats.published ? std::to_string(stats.first) : "-")
                  << ", last: " << (stats.published ? std::to_string(*impl_->publishedStep_) : "-")
                  << ", published: " << stats.published << ", missing: " << stats.missing
                  << ", invalid: " << stats.invalid << ", invalid_markers: " << stats.invalidMarkers
                  << ", late: " << stats.late << ", outside_steps: " << stats.outside << ", tail: " << unassigned
                  << ", reclaims: " << stats.reclaims << ", discarded: " << stats.discarded
                  << ", incomplete: " << stats.incomplete;
        stats = {};
    }
}

std::int64_t StepDataAnalyser::Rank() const { return impl_->options_.rank; }
}  // namespace msmonitor::process
