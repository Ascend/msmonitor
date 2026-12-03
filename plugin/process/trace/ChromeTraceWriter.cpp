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
#include <algorithm>
#include <array>
#include <fstream>
#include <limits>
#include <map>
#include <unordered_set>

#include "TraceWriters.h"

namespace msmonitor::process
{
namespace
{
struct ChromeConstants final
{
    static constexpr double NsPerUs{1000.0};
    static constexpr std::uint64_t DefaultEventId{0};
    static constexpr std::uint64_t ProcessMetadataTid{0};
    static constexpr std::size_t MstxTrackOrder{0};
    static constexpr std::size_t ActivityTrackOrder{1};
    static constexpr const char *DefaultMstxDomain{"default"};
};

enum class TrackGroup
{
    Host,
    Hardware,
    Communication,
    Analysis,
};
}  // namespace

void WriteChromeTrace(const std::vector<StepDataPtr> &steps, const std::filesystem::path &file,
                      const std::map<std::string, std::string> &groupNames)
{
    std::ofstream output;
    output.exceptions(std::ios::failbit | std::ios::badbit);
    output.open(file, std::ios::binary);
    output << "{\"traceEvents\":[";
    bool first = true;
    const auto emit = [&](const nlohmann::json &event, const nlohmann::json *args = nullptr)
    {
        if (!first)
        {
            output << ',';
        }
        first = false;
        if (args == nullptr)
        {
            output << event;
            return;
        }
        // Stream the input record directly instead of cloning it into the trace event.
        auto prefix = event.dump();
        prefix.back() = ',';
        output << prefix << "\"args\":" << *args << '}';
    };
    // Keep integer epoch nanoseconds out of floating-point trace timestamps.
    auto base = steps.front()->boundary.startNs;
    std::unordered_set<std::uint64_t> devices;
    for (const auto &step : steps)
    {
        base = std::min(base, step->boundary.startNs);
        for (const auto &event : step->events)
        {
            base = std::min(base, event->startNs);
            if (event->data.contains("deviceId") && event->data.value("sourceKind", "Device") != "Host")
            {
                devices.insert(event->data.at("deviceId").get<std::uint64_t>());
            }
        }
    }
    const auto rank = steps.front()->rank;
    constexpr std::array sectionNames{"Process", "Ascend Hardware", "Communication", "Overlap Analysis"};
    std::map<std::pair<TrackGroup, std::uint64_t>, std::uint64_t> groups;
    const auto group = [&](TrackGroup kind, std::uint64_t id)
    {
        const auto [position, inserted] = groups.try_emplace(std::make_pair(kind, id), groups.size() + 1);
        const auto pid = position->second;
        if (inserted)
        {
            const auto index = static_cast<std::size_t>(kind);
            std::string label = sectionNames[index];
            if (kind == TrackGroup::Host)
            {
                label += " " + std::to_string(id);
            }
            else if (devices.size() > 1)
            {
                label += " (Device " + std::to_string(id) + ")";
            }
            emit({{"ph", "M"},
                  {"name", "process_name"},
                  {"pid", pid},
                  {"tid", ChromeConstants::ProcessMetadataTid},
                  {"args", {{"name", label}}}});
            emit({{"ph", "M"},
                  {"name", "process_sort_index"},
                  {"pid", pid},
                  {"tid", ChromeConstants::ProcessMetadataTid},
                  {"args", {{"sort_index", index}}}});
        }
        return pid;
    };
    std::map<std::pair<std::uint64_t, std::string>, std::uint64_t> threads;
    const auto track = [&](std::uint64_t pid, const std::string &label, std::size_t order = 0)
    {
        const auto [position, inserted] = threads.try_emplace(std::make_pair(pid, label), threads.size() + 1);
        const auto tid = position->second;
        if (inserted)
        {
            emit({{"ph", "M"}, {"name", "thread_name"}, {"pid", pid}, {"tid", tid}, {"args", {{"name", label}}}});
            emit({{"ph", "M"},
                  {"name", "thread_sort_index"},
                  {"pid", pid},
                  {"tid", tid},
                  {"args", {{"sort_index", order}}}});
        }
        return tid;
    };
    const auto interval = [&](const std::string &name, const std::string &category, std::uint64_t pid,
                              std::uint64_t tid, std::uint64_t start, std::uint64_t end, const nlohmann::json &args)
    {
        nlohmann::json event{{"ph", start == end ? "i" : "X"},
                             {"name", name},
                             {"cat", category},
                             {"pid", pid},
                             {"tid", tid},
                             {"ts", (start - base) / ChromeConstants::NsPerUs}};
        if (start == end)
        {
            event["s"] = "t";
        }
        else
        {
            event["dur"] = (end - start) / ChromeConstants::NsPerUs;
        }
        emit(event, &args);
    };
    std::unordered_set<const StepEvent *> crossingEvents;
    // A later Host window can begin before its paired Device window.
    std::vector<std::uint64_t> earliestStart(steps.size() + 1, std::numeric_limits<std::uint64_t>::max());
    for (std::size_t index = steps.size(); index != 0; --index)
    {
        const auto &step = *steps[index - 1];
        const auto hostStart = step.hostBoundary.value_or(step.boundary).startNs;
        earliestStart[index - 1] = std::min({earliestStart[index], step.boundary.startNs, hostStart});
    }
    auto metadata = nlohmann::json::array();
    for (std::size_t index = 0; index < steps.size(); ++index)
    {
        const auto &step = *steps[index];
        for (const auto &event : step.events)
        {
            // A crossing event can be shared by multiple steps in the same trace file.
            if (crossingEvents.count(event.get()) != 0)
            {
                continue;
            }
            if (event->endNs >= earliestStart[index + 1])
            {
                crossingEvents.insert(event.get());
            }
            const auto &data = event->data;
            const auto kind = data.value(ProcessConstants::KindKey, "unknown");
            const bool device = data.contains("deviceId") && data.value("sourceKind", "Device") != "Host";
            const auto id = data.value(device ? "deviceId" : "processId", ChromeConstants::DefaultEventId);
            const auto laneId = data.value(device ? "streamId" : "threadId", ChromeConstants::DefaultEventId);
            if (device && kind == "Communication")
            {
                const auto pid = group(TrackGroup::Communication, id);
                const auto commName = data.value("commName", "");
                std::string label =
                    commName.empty() ? "Unspecified Group Communication" : "Group " + commName + " Communication";
                const auto mapping = groupNames.find(commName);
                if (mapping != groupNames.end() && !mapping->second.empty())
                {
                    label = mapping->second + ":" + label;
                }
                interval(data.value("name", kind), kind, pid, track(pid, label), event->startNs, event->endNs, data);
                continue;
            }
            const auto pid = group(device ? TrackGroup::Hardware : TrackGroup::Host, id);
            auto label = (device ? "Stream " : "Thread ") + std::to_string(laneId);
            const bool mstx = kind == ProcessConstants::MarkerKind;
            if (mstx)
            {
                const auto domain = data.value("domain", std::string{ChromeConstants::DefaultMstxDomain});
                if (device || domain != ChromeConstants::DefaultMstxDomain)
                {
                    label += (device ? " MSTX domain " : " / MSTX / ") + domain;
                }
            }
            const auto order = mstx ? ChromeConstants::MstxTrackOrder : ChromeConstants::ActivityTrackOrder;
            interval(data.value("name", kind), kind, pid, track(pid, label, order), event->startNs, event->endNs, data);
        }
        const auto analysis = step.analysis ? step.analysis : AnalyseStepIntervals(step);
        for (const auto &[device, ranges] : analysis->devices)
        {
            const auto pid = group(TrackGroup::Analysis, device);
            std::size_t order = 0;
            const std::pair<const char *, const Intervals *> views[]{
                {"Computing", &ranges.computing},
                {"Communication", &ranges.communication},
                {"Communication(Not Overlapped)", &ranges.uncoveredCommunication},
                {"Free", &ranges.free},
            };
            for (const auto &[name, intervals] : views)
            {
                const auto tid = track(pid, name, order++);
                for (const auto &[start, end] : *intervals)
                {
                    interval(name, "StepAnalysis", pid, tid, start, end, {{"deviceId", device}});
                }
            }
        }
        metadata.push_back({{"stepId", step.boundary.stepId},
                            {"startNs", step.boundary.startNs},
                            {"endNs", step.boundary.endNs},
                            {"completion", static_cast<int>(step.completion)}});
    }
    nlohmann::json traceMetadata{{"baseNs", base}, {"rank", rank}, {"steps", metadata}};
    if (steps.size() == 1)
    {
        traceMetadata.update(metadata.front());
    }
    output << "],\"displayTimeUnit\":\"ms\",\"metadata\":" << traceMetadata << '}';
    output.close();
}
}  // namespace msmonitor::process
