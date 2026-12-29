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
#include "StepMetricExporter.h"

#include <stdexcept>
#include <utility>

#include "JsonWriter.h"

namespace msmonitor::process
{
namespace
{
StepMetricData CollectStepMetrics(const StepDataOutput &step)
{
    StepMetricData result{
        step.rank, step.boundary, step.completion, step.analysis ? step.analysis : AnalyseStepIntervals(step), {}, {},
        {}};
    for (const auto &event : step.ownedEvents)
    {
        const auto &data = event->data;
        const auto kind = data.String("kind", "");
        const auto duration = (event->endNs - event->startNs) / MetricConstants::NsPerSecond;
        if (kind == "Kernel" || kind == "Communication")
        {
            const auto type = data.String("type", kind);
            const auto originalName = data.String("name", "unknown");
            // Split only at an explicit token boundary: Add and AddN remain distinct.
            const auto name = kind == "Kernel" ? originalName.substr(0, originalName.find('_')) : originalName;
            if (kind == "Kernel")
            {
                auto &totals = result.kernelTypes[type];
                ++totals.count;
                totals.sum += duration;
            }
            const KernelKey key{data.Uint("deviceId"),      data.Uint("streamId"), type, name, kind,
                                data.String("commName", "")};
            result.kernels[key].push_back(duration);
        }
        else if (kind == "Marker" && event->endNs > event->startNs)
        {
            const auto name = data.String("name", "");
            // Step markers define ownership; user ranges are discovered without a name allowlist.
            if (name.rfind("step ", 0) != 0)
            {
                auto &totals =
                    result.ranges[{data.String("sourceKind", "unknown"), data.String("domain", "default"), name}];
                ++totals.count;
                totals.sum += duration;
            }
        }
    }
    return result;
}

StepSummary BuildStepSummary(StepMetricData step, const MetricOptions &options)
{
    StepSummary summary;
    summary.rank = step.rank;
    summary.stepId = step.boundary.stepId;
    summary.startNs = step.boundary.startNs;
    summary.endNs = step.boundary.endNs;
    summary.complete = step.completion != StepCompletion::Stopped;
    summary.valid = summary.complete;
    summary.ranges = std::move(step.ranges);
    if (!summary.complete)
    {
        return summary;
    }
    for (auto &[key, samples] : step.kernels)
    {
        summary.operators.emplace(key, SummariseDurations(samples));
        summary.kernels.emplace(key, ClusterDurations(samples));
        if (options.includeOperatorSamples)
        {
            summary.operatorSamples.emplace(key, std::move(samples));
        }
    }
    return summary;
}

void AddActivityRatios(JsonWriter &json, const StepMetricData &step)
{
    const auto result = json.Array(json.Root(), "activity_ratios");
    const auto duration = step.boundary.endNs - step.boundary.startNs;
    const auto ratio = [duration](const Intervals &intervals)
    { return static_cast<double>(IntervalLength(intervals)) / duration; };
    for (const auto &[device, analysis] : step.analysis->devices)
    {
        const bool computing = !analysis.computing.empty();
        const bool communication = !analysis.communication.empty();
        if (!computing && !communication)
        {
            continue;
        }
        const auto ratios = json.AppendObject(result);
        json.Set(ratios, "device", device);
        if (computing)
        {
            json.Set(ratios, "computing", ratio(analysis.computing));
        }
        if (communication)
        {
            json.Set(ratios, "communication", ratio(analysis.communication));
        }
        if (analysis.CanAnalyseOverlap())
        {
            json.Set(ratios, "overlap", ratio(analysis.overlap));
            json.Set(ratios, "communication_not_overlapped", ratio(analysis.uncoveredCommunication));
            json.Set(ratios, "free", ratio(analysis.free));
        }
    }
}

void AddRanges(JsonWriter &json, const StepSummary &summary)
{
    const auto ranges = json.Array(json.Root(), "ranges");
    for (const auto &[key, totals] : summary.ranges)
    {
        const auto range = json.AppendObject(ranges);
        json.Set(range, "source", key.source);
        json.Set(range, "domain", key.domain);
        json.Set(range, "name", key.name);
        json.Set(range, "calls", totals.count);
        json.Set(range, "sum_seconds", totals.sum);
        json.Set(range, "mean_seconds", totals.sum / totals.count);
    }
}

void AddOperators(JsonWriter &json, const StepSummary &summary)
{
    const auto kernels = json.Array(json.Root(), "kernels");
    const auto communications = json.Array(json.Root(), "communications");
    for (const auto &[key, stats] : summary.operators)
    {
        const bool kernel = key.kind == "Kernel";
        const auto op = json.AppendObject(kernel ? kernels : communications);
        json.Set(op, "device", key.device);
        json.Set(op, "stream", key.stream);
        json.Set(op, "name", key.name);
        json.Set(op, kernel ? "type" : "comm_group", kernel ? key.type : key.commGroup);
        json.Set(op, "calls", stats.count);
        json.Set(op, "total_seconds", stats.total);
        json.Set(op, "mean_seconds", stats.mean);
        json.Set(op, "min_seconds", stats.minimum);
        json.Set(op, "max_seconds", stats.maximum);
        json.Set(op, "p50_seconds", stats.p50);
        json.Set(op, "p99_seconds", stats.p99);
        const auto clusters = json.Array(op, "clusters");
        for (const auto &cluster : summary.kernels.at(key))
        {
            const auto item = json.AppendObject(clusters);
            json.Set(item, "calls", cluster.count);
            json.Set(item, "p50_seconds", cluster.p50);
            json.Set(item, "p99_seconds", cluster.p99);
            json.Set(item, "min_seconds", cluster.minimum);
            json.Set(item, "max_seconds", cluster.maximum);
        }
    }
}
}  // namespace

StepMetricExporter::StepMetricExporter(MetricOptions options, StepMetricSink stepSink, StepSummarySink summarySink)
    : options_(std::move(options)), stepSink_(std::move(stepSink)), summarySink_(std::move(summarySink))
{
    if (!stepSink_ || !summarySink_)
    {
        throw std::invalid_argument("missing metric sink");
    }
}

void StepMetricExporter::ExportStep(const StepDataOutput &step)
{
    auto metrics = CollectStepMetrics(step);
    stepSink_(metrics);
    summarySink_(BuildStepSummary(std::move(metrics), options_));
}

LocalMetricExporter::LocalMetricExporter(std::string job, int stepsPerFile, MetricSink write)
    : job_(std::move(job)), stepsPerFile_(stepsPerFile), write_(std::move(write))
{
    if (!write_ || stepsPerFile_ <= 0)
    {
        throw std::invalid_argument("invalid local metric output");
    }
}

void LocalMetricExporter::ExportGroups(std::int64_t, const GroupSnapshot &groups) { groups_ = groups; }

void LocalMetricExporter::ExportStep(const StepDataOutput &step)
{
    const auto &[id, start, end] = step.boundary;
    if (id > window_.last)
    {
        WriteWindow(step.rank, window_.last);
        window_ = window_.Next(id, stepsPerFile_);
    }
    lastStep_ = id;
    JsonWriter json;
    const auto row = json.Root();
    json.Set(row, "job_id", job_);
    json.Set(row, "rank", step.rank);
    json.Set(row, "step", id);
    json.Set(row, "start_ns", start);
    json.Set(row, "end_ns", end);
    json.Set(row, "duration_seconds", (end - start) / MetricConstants::NsPerSecond);
    auto metrics = CollectStepMetrics(step);
    AddActivityRatios(json, metrics);
    const auto summary = BuildStepSummary(std::move(metrics), {});
    json.Set(row, "complete", summary.complete);
    json.Set(row, "valid", summary.valid);
    AddRanges(json, summary);
    AddOperators(json, summary);
    if (!groups_.names.empty())
    {
        json.SetGroups(row, groups_.names);
        json.Set(row, "groups_timestamp_ms", groups_.timestampMs);
    }
    json.AppendLineTo(jsonl_);
    if (id == window_.last)
    {
        WriteWindow(step.rank, id);
    }
}

void LocalMetricExporter::Flush(std::int64_t rank)
{
    WriteWindow(rank, lastStep_);
    window_ = {};
}

void LocalMetricExporter::WriteWindow(std::int64_t rank, std::uint64_t lastStep)
{
    if (!jsonl_.empty())
    {
        write_(rank, window_.first, lastStep, jsonl_);
        jsonl_.clear();
    }
}
}  // namespace msmonitor::process
