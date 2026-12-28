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
        const auto kind = data.value("kind", "");
        const auto duration = (event->endNs - event->startNs) / MetricConstants::NsPerSecond;
        if (kind == "Kernel" || kind == "Communication")
        {
            const auto type = data.value("type", kind);
            const auto originalName = data.value("name", "unknown");
            // Split only at an explicit token boundary: Add and AddN remain distinct.
            const auto name = kind == "Kernel" ? originalName.substr(0, originalName.find('_')) : originalName;
            if (kind == "Kernel")
            {
                auto &totals = result.kernelTypes[type];
                ++totals.count;
                totals.sum += duration;
            }
            const KernelKey key{data.at("deviceId").get<std::uint64_t>(),
                                data.at("streamId").get<std::uint64_t>(),
                                type,
                                name,
                                kind,
                                data.value("commName", "")};
            result.kernels[key].push_back(duration);
        }
        else if (kind == "Marker" && event->endNs > event->startNs)
        {
            const auto name = data.value("name", "");
            // Step markers define ownership; user ranges are discovered without a name allowlist.
            if (name.rfind("step ", 0) != 0)
            {
                auto &totals =
                    result.ranges[{data.value("sourceKind", "unknown"), data.value("domain", "default"), name}];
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

using Json = nlohmann::ordered_json;

Json ActivityRatios(const StepMetricData &step)
{
    auto result = Json::array();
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
        Json ratios{{"device", device}};
        if (computing)
        {
            ratios["computing"] = ratio(analysis.computing);
        }
        if (communication)
        {
            ratios["communication"] = ratio(analysis.communication);
        }
        if (analysis.CanAnalyseOverlap())
        {
            ratios["overlap"] = ratio(analysis.overlap);
            ratios["communication_not_overlapped"] = ratio(analysis.uncoveredCommunication);
            ratios["free"] = ratio(analysis.free);
        }
        result.push_back(std::move(ratios));
    }
    return result;
}

Json Ranges(const StepSummary &summary)
{
    auto result = Json::array();
    for (const auto &[key, totals] : summary.ranges)
    {
        result.push_back({{"source", key.source},
                          {"domain", key.domain},
                          {"name", key.name},
                          {"calls", totals.count},
                          {"sum_seconds", totals.sum},
                          {"mean_seconds", totals.sum / totals.count}});
    }
    return result;
}

void AddOperators(Json &row, const StepSummary &summary)
{
    auto kernels = Json::array();
    auto communications = Json::array();
    for (const auto &[key, stats] : summary.operators)
    {
        auto clusters = Json::array();
        for (const auto &cluster : summary.kernels.at(key))
        {
            clusters.push_back({{"calls", cluster.count},
                                {"p50_seconds", cluster.p50},
                                {"p99_seconds", cluster.p99},
                                {"min_seconds", cluster.minimum},
                                {"max_seconds", cluster.maximum}});
        }
        const bool kernel = key.kind == "Kernel";
        auto &operators = kernel ? kernels : communications;
        operators.push_back({{"device", key.device},
                             {"stream", key.stream},
                             {"name", key.name},
                             {kernel ? "type" : "comm_group", kernel ? key.type : key.commGroup},
                             {"calls", stats.count},
                             {"total_seconds", stats.total},
                             {"mean_seconds", stats.mean},
                             {"min_seconds", stats.minimum},
                             {"max_seconds", stats.maximum},
                             {"p50_seconds", stats.p50},
                             {"p99_seconds", stats.p99},
                             {"clusters", std::move(clusters)}});
    }
    row["kernels"] = std::move(kernels);
    row["communications"] = std::move(communications);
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
    Json row{{"job_id", job_}, {"rank", step.rank},
             {"step", id},     {"start_ns", start},
             {"end_ns", end},  {"duration_seconds", (end - start) / MetricConstants::NsPerSecond}};
    auto metrics = CollectStepMetrics(step);
    row["activity_ratios"] = ActivityRatios(metrics);
    const auto summary = BuildStepSummary(std::move(metrics), {});
    row["complete"] = summary.complete;
    row["valid"] = summary.valid;
    row["ranges"] = Ranges(summary);
    AddOperators(row, summary);
    if (!groups_.names.empty())
    {
        row["groups"] = groups_.names;
        row["groups_timestamp_ms"] = groups_.timestampMs;
    }
    jsonl_ += row.dump();
    jsonl_.push_back('\n');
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
