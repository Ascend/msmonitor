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
#include <string_view>
#include <unordered_set>

#include "JsonWriter.h"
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
    const auto emit = [&](const JsonWriter &json)
    {
        if (!first)
        {
            output.put(',');
        }
        first = false;
        json.Write(output);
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
                processId = event->data.Uint("processId", ChromeConstants::DefaultEventId);
            }
        }
    }
    const auto rank = steps.front()->rank;
    const auto meta = [&](std::uint64_t pid, std::uint64_t tid, const char *name, const char *key, const auto &value)
    {
        JsonWriter json;
        const auto row = json.Root();
        json.Set(row, "ph", "M");
        json.Set(row, "name", name);
        json.Set(row, "pid", pid);
        json.Set(row, "tid", tid);
        json.Set(json.Object(row, "args"), key, value);
        emit(json);
    };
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
            meta(pid, 0, "process_name", "name", name);
            meta(pid, 0, "process_labels", "labels", host ? "CPU" : "NPU " + std::to_string(device));
            meta(pid, 0, "process_sort_index", "sort_index", layer.order);
        }
        return pid;
    };
    std::set<std::pair<std::uint64_t, std::uint64_t>> threads;
    const auto track = [&](std::uint64_t pid, std::uint64_t tid, const std::string &label)
    {
        meta(pid, tid, "thread_name", "name", label);
        meta(pid, tid, "thread_sort_index", "sort_index", tid);
    };
    std::map<std::uint64_t, std::map<std::string, std::uint64_t>> communicationTracks;
    const auto interval = [&](std::string_view name, std::string_view category, std::uint64_t pid, std::uint64_t tid,
                              std::uint64_t start, std::uint64_t end, const yyjson_val *args, std::uint64_t device = 0)
    {
        JsonWriter json;
        const auto row = json.Root();
        json.Set(row, "ph", start == end ? "i" : "X");
        json.Set(row, "name", name);
        json.Set(row, "cat", category);
        json.Set(row, "pid", pid);
        json.Set(row, "tid", tid);
        json.Set(row, "ts", (start - base) / ChromeConstants::NsPerUs);
        if (start == end)
        {
            json.Set(row, "s", "t");
        }
        else
        {
            json.Set(row, "dur", (end - start) / ChromeConstants::NsPerUs);
        }
        if (args)
        {
            json.SetArgs(row, args);
        }
        else
        {
            json.Set(json.Object(row, "args"), "deviceId", device);
        }
        emit(json);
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
    JsonWriter metadata;
    const auto root = metadata.Root();
    metadata.Set(root, "baseNs", base);
    metadata.Set(root, "rank", rank);
    const auto stepList = metadata.Array(root, "steps");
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
            const auto kind = data.StringView(ProcessConstants::KindKey, "unknown");
            const bool device = data.Get("deviceId") && data.StringView("sourceKind", "Device") != "Host";
            const auto id = data.Uint(device ? "deviceId" : "processId", device ? 0 : processId);
            if (device && kind == "Communication")
            {
                const auto pid = group(Communication, id);
                auto commName = data.String("commName", "");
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
                interval(data.StringView("name", kind), kind, pid, it->second, event->startNs, event->endNs,
                         data.Root());
                continue;
            }
            const auto pid = group(device ? Hardware : Host, id);
            const auto tid = data.Uint(device ? "streamId" : "threadId", ChromeConstants::DefaultEventId);
            if (threads.emplace(pid, tid).second)
            {
                track(pid, tid, (device ? "Stream " : "Thread ") + std::to_string(tid));
            }
            interval(data.StringView("name", kind), kind, pid, tid, event->startNs, event->endNs, data.Root());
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
                    interval(name, "StepAnalysis", pid, tid, start, end, nullptr, device);
                }
                ++tid;
            }
        }
        const auto addStep = [&](JsonWriter::Value target)
        {
            metadata.Set(target, "stepId", step.boundary.stepId);
            metadata.Set(target, "startNs", step.boundary.startNs);
            metadata.Set(target, "endNs", step.boundary.endNs);
            metadata.Set(target, "completion", static_cast<int>(step.completion));
        };
        addStep(metadata.AppendObject(stepList));
        if (steps.size() == 1)
        {
            addStep(root);
        }
    }
    metadata.SetGroups(root, groupNames);
    output << R"(],"displayTimeUnit":"ms","metadata":)";
    metadata.Write(output);
    output.put('}');
}
}  // namespace msmonitor::process
