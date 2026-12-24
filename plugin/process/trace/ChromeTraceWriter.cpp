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
#include <limits>
#include <map>
#include <set>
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
    static constexpr std::uint64_t HostDevice{31};
};

// msprof packs the process, layer and device into the trace pid. Display order is separate.
struct Layer
{
    const char *name;
    std::uint64_t id;
    int order;
};
constexpr Layer Host{"Process", 6, 6};
constexpr Layer Hardware{"Ascend Hardware", 14, 15};
constexpr Layer Communication{"Communication", 16, 17};
constexpr Layer Analysis{"Overlap Analysis", 31, 32};
}  // namespace

void WriteChromeTrace(const std::vector<StepDataPtr> &steps, std::ostream &output,
                      const std::map<std::string, std::string> &groupNames)
{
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
    auto processId = steps.front()->processId;
    for (const auto &step : steps)
    {
        base = std::min(base, step->boundary.startNs);
        for (const auto &event : step->events)
        {
            base = std::min(base, event->startNs);
            if (processId == 0)
            {
                processId = event->data.value("processId", ChromeConstants::DefaultEventId);
            }
        }
    }
    const auto rank = steps.front()->rank;
    const auto meta = [&](std::uint64_t pid, std::uint64_t tid, const char *name, const nlohmann::json &args)
    { emit({{"ph", "M"}, {"name", name}, {"pid", pid}, {"tid", tid}, {"args", args}}); };
    std::unordered_set<std::uint64_t> groups;
    std::map<std::pair<std::uint64_t, std::uint64_t>, std::uint64_t> extendedDevices;
    const auto group = [&](const Layer &layer, std::uint64_t id)
    {
        const bool host = layer.id == Host.id;
        const auto device = host ? ChromeConstants::HostDevice : id;
        auto pid = ((host ? id : processId) << 10) | (layer.id << 5) | device;
        if (device > ChromeConstants::HostDevice)
        {
            // Keep virtual device IDs wider than msprof's five-bit field on distinct, unused layer-zero pids.
            pid = extendedDevices.try_emplace({layer.id, device}, (extendedDevices.size() + 1) << 10).first->second;
        }
        if (groups.insert(pid).second)
        {
            std::string name = layer.name;
            if (host)
            {
                name += " " + std::to_string(id);
            }
            meta(pid, 0, "process_name", {{"name", name}});
            meta(pid, 0, "process_labels", {{"labels", host ? "CPU" : "NPU " + std::to_string(device)}});
            meta(pid, 0, "process_sort_index", {{"sort_index", layer.order}});
        }
        return pid;
    };
    std::set<std::pair<std::uint64_t, std::uint64_t>> threads;
    const auto track = [&](std::uint64_t pid, std::uint64_t tid, const std::string &label)
    {
        meta(pid, tid, "thread_name", {{"name", label}});
        meta(pid, tid, "thread_sort_index", {{"sort_index", tid}});
    };
    std::map<std::uint64_t, std::map<std::string, std::uint64_t>> communicationTracks;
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
            const auto id = data.value(device ? "deviceId" : "processId", device ? 0 : processId);
            if (device && kind == "Communication")
            {
                const auto pid = group(Communication, id);
                auto commName = data.value("commName", "");
                if (commName == "N/A")
                {
                    commName.clear();
                }
                auto &tracks = communicationTracks[id];
                const auto [it, inserted] = tracks.try_emplace(commName, tracks.size());
                if (inserted)
                {
                    auto label = commName.empty() ? "Communication" : "Group " + commName + " Communication";
                    const auto mapping = groupNames.find(commName);
                    if (!commName.empty() && mapping != groupNames.end() && !mapping->second.empty())
                    {
                        label = mapping->second + ":" + label;
                    }
                    track(pid, it->second, label);
                }
                interval(data.value("name", kind), kind, pid, it->second, event->startNs, event->endNs, data);
                continue;
            }
            const auto pid = group(device ? Hardware : Host, id);
            const auto tid = data.value(device ? "streamId" : "threadId", ChromeConstants::DefaultEventId);
            if (threads.emplace(pid, tid).second)
            {
                track(pid, tid, (device ? "Stream " : "Thread ") + std::to_string(tid));
            }
            interval(data.value("name", kind), kind, pid, tid, event->startNs, event->endNs, data);
        }
        const auto analysis = step.analysis ? step.analysis : AnalyseStepIntervals(step);
        for (const auto &[device, ranges] : analysis->devices)
        {
            if (!ranges.CanAnalyseOverlap())
            {
                continue;
            }
            const auto pid = group(Analysis, device);
            std::uint64_t tid = 0;
            const std::pair<const char *, const Intervals *> views[]{
                {"Computing", &ranges.computing},
                {"Communication", &ranges.communication},
                {"Communication(Not Overlapped)", &ranges.uncoveredCommunication},
                {"Free", &ranges.free},
            };
            for (const auto &[name, intervals] : views)
            {
                if (threads.emplace(pid, tid).second)
                {
                    track(pid, tid, name);
                }
                for (const auto &[start, end] : *intervals)
                {
                    interval(name, "StepAnalysis", pid, tid, start, end, {{"deviceId", device}});
                }
                ++tid;
            }
        }
        metadata.push_back({{"stepId", step.boundary.stepId},
                            {"startNs", step.boundary.startNs},
                            {"endNs", step.boundary.endNs},
                            {"completion", static_cast<int>(step.completion)}});
    }
    nlohmann::json traceMetadata{{"baseNs", base}, {"rank", rank}, {"steps", metadata}};
    if (!groupNames.empty())
    {
        traceMetadata["groups"] = groupNames;
    }
    if (steps.size() == 1)
    {
        traceMetadata.update(metadata.front());
    }
    output << "],\"displayTimeUnit\":\"ms\",\"metadata\":" << traceMetadata << '}';
}
}  // namespace msmonitor::process
