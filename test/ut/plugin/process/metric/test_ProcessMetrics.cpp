// Copyright (c) 2026 Huawei Technologies Co.,Ltd.
// Licensed under Mulan PSL v2. See the repository license.
#include <glog/logging.h>
#include <gtest/gtest.h>

#include <limits>
#include <sstream>

#include "metric/StepMetricExporter.h"

namespace msmonitor::process
{
namespace
{
TEST(ProcessMetrics, SummarisesUnsortedDurations)
{
    std::vector<double> durations{4, 1, 3, 2};
    const auto result = SummariseDurations(durations);
    EXPECT_EQ(result.count, 4U);
    EXPECT_DOUBLE_EQ(result.total, 10);
    EXPECT_DOUBLE_EQ(result.mean, 2.5);
    EXPECT_DOUBLE_EQ(result.minimum, 1);
    EXPECT_DOUBLE_EQ(result.maximum, 4);
    EXPECT_DOUBLE_EQ(result.p50, 2.5);
    EXPECT_DOUBLE_EQ(result.p99, 3.97);
}

TEST(ProcessMetrics, SeparatesTwoDurationClustersAndFiltersInvalidValues)
{
    std::vector<double> durations(20, 100e-6);
    durations.insert(durations.end(), 20, 1e-6);
    durations.insert(durations.end(), {0, -1, std::numeric_limits<double>::infinity()});
    const auto clusters = ClusterDurations(durations);
    ASSERT_EQ(clusters.size(), 2U);
    EXPECT_EQ(clusters[0].count, 20U);
    EXPECT_DOUBLE_EQ(clusters[0].p50, 1e-6);
    EXPECT_EQ(clusters[1].count, 20U);
    EXPECT_DOUBLE_EQ(clusters[1].p99, 100e-6);
}

TEST(ProcessMetrics, UsesOwnedEventsAndGroupsByOperationAndStream)
{
    StepDataOutput step;
    step.rank = 2;
    step.boundary = {7, 100, 300};
    step.completion = StepCompletion::QuietBatch;
    const auto kernel = [](const char *name, unsigned stream)
    {
        return std::make_shared<StepEvent>(
            StepEvent{120, 140, {{"kind", "Kernel"}, {"name", name}, {"deviceId", 0}, {"streamId", stream}}});
    };
    step.ownedEvents = {kernel("Add_hash1", 2), kernel("Add_hash2", 2), kernel("Add_hash1", 3),
                        kernel("AddN_hash1", 2)};
    step.ownedEvents.push_back(std::make_shared<StepEvent>(
        StepEvent{150, 190, {{"kind", "Marker"}, {"sourceKind", "Host"}, {"domain", "custom"}, {"name", "forward"}}}));
    step.events = step.ownedEvents;
    step.events.push_back(kernel("Other_hash", 2));
    StepSummary summary;
    StepMetricExporter exporter(
        {}, [](const StepMetricData &) {}, [&](StepSummary value) { summary = std::move(value); });
    exporter.ExportStep(step);

    EXPECT_TRUE(summary.valid);
    EXPECT_EQ(summary.rank, 2);
    EXPECT_EQ(summary.stepId, 7U);
    ASSERT_EQ(summary.operators.size(), 3U);
    EXPECT_EQ(summary.operators.at({0, 2, "Kernel", "Add"}).count, 2U);
    EXPECT_EQ(summary.operators.at({0, 3, "Kernel", "Add"}).count, 1U);
    EXPECT_EQ(summary.operators.at({0, 2, "Kernel", "AddN"}).count, 1U);
    const auto &range = summary.ranges.at({"Host", "custom", "forward"});
    EXPECT_EQ(range.count, 1U);
    EXPECT_DOUBLE_EQ(range.sum, 40.0 / MetricConstants::NsPerSecond);
}

TEST(ProcessMetrics, WritesOneJsonLineWithExactBoundsCoverageRangesAndClusters)
{
    constexpr std::uint64_t start = 1700000000000000001ULL;
    StepDataOutput step;
    step.rank = 4;
    step.boundary = {7, start, start + 1000};
    step.completion = StepCompletion::QuietBatch;
    for (const auto duration : {2, 200})
    {
        const auto kernel = std::make_shared<StepEvent>(
            StepEvent{start + 100,
                      start + 100 + duration,
                      {{"kind", "Kernel"}, {"name", "Add_0"}, {"deviceId", 4}, {"streamId", 2}}});
        step.ownedEvents.insert(step.ownedEvents.end(), 20, kernel);
    }
    step.ownedEvents.push_back(std::make_shared<StepEvent>(StepEvent{
        start + 200,
        start + 400,
        {{"kind", "Communication"}, {"name", "AllReduce"}, {"deviceId", 4}, {"streamId", 3}, {"commName", "g"}}}));
    step.ownedEvents.push_back(std::make_shared<StepEvent>(
        StepEvent{start, start + 50, {{"kind", "Marker"}, {"sourceKind", "Host"}, {"name", "load\nbatch"}}}));
    step.events = step.ownedEvents;

    std::string line;
    LocalMetricExporter exporter(
        "job", 1,
        [&](std::int64_t rank, std::uint64_t first, std::uint64_t last, const std::string &record)
        {
            EXPECT_EQ(rank, step.rank);
            EXPECT_EQ(first, step.boundary.stepId);
            EXPECT_EQ(last, first);
            line += record;
        });
    exporter.ExportGroups(4, {{{"g", "dp"}}, 123});
    exporter.ExportStep(step);
    ASSERT_FALSE(line.empty());
    EXPECT_EQ(line.find('\n'), line.size() - 1);
    const auto row = nlohmann::json::parse(line);
    EXPECT_EQ(row.at("job_id"), "job");
    EXPECT_EQ(row.at("step"), step.boundary.stepId);
    EXPECT_EQ(row.at("start_ns").get<std::uint64_t>(), start);
    EXPECT_EQ(row.at("end_ns").get<std::uint64_t>(), start + 1000);
    EXPECT_TRUE(row.at("valid").get<bool>());
    EXPECT_EQ(row.at("groups").at("g"), "dp");
    const auto &device = row.at("activity_ratios").at(0);
    EXPECT_DOUBLE_EQ(device.at("kernel").get<double>(), 0.2);
    EXPECT_DOUBLE_EQ(device.at("communication").get<double>(), 0.2);
    EXPECT_DOUBLE_EQ(device.at("overlap").get<double>(), 0.1);
    EXPECT_DOUBLE_EQ(device.at("uncovered_communication").get<double>(), 0.1);
    EXPECT_DOUBLE_EQ(device.at("observed_free").get<double>(), 0.7);
    EXPECT_EQ(row.at("ranges").at(0).at("name"), "load\nbatch");
    EXPECT_DOUBLE_EQ(row.at("ranges").at(0).at("sum_seconds").get<double>(), 50e-9);
    const auto &kernel = row.at("kernels").at(0);
    EXPECT_EQ(kernel.at("name"), "Add");
    EXPECT_EQ(kernel.at("calls"), 40U);
    EXPECT_EQ(kernel.at("clusters").at(0).at("calls"), 20U);
    EXPECT_DOUBLE_EQ(kernel.at("clusters").at(1).at("p99_seconds").get<double>(), 200e-9);
    EXPECT_FALSE(kernel.contains("comm_group"));
    const auto &communication = row.at("communications").at(0);
    EXPECT_EQ(communication.at("comm_group"), "g");
    EXPECT_FALSE(communication.contains("type"));
}

TEST(ProcessMetrics, PublishesWholeBatchesAndFlushesShortTailOnce)
{
    StepDataOutput step;
    step.rank = 2;
    step.completion = StepCompletion::QuietBatch;
    std::vector<std::vector<std::uint64_t>> files;
    LocalMetricExporter exporter(
        "job", 3,
        [&](std::int64_t rank, std::uint64_t first, std::uint64_t last, const std::string &jsonl)
        {
            EXPECT_EQ(rank, step.rank);
            ASSERT_FALSE(jsonl.empty());
            EXPECT_EQ(jsonl.back(), '\n');
            std::istringstream batch(jsonl);
            auto &ids = files.emplace_back();
            for (std::string line; std::getline(batch, line);)
            {
                ids.push_back(nlohmann::json::parse(line).at("step").get<std::uint64_t>());
            }
            ASSERT_FALSE(ids.empty());
            EXPECT_EQ(first, ids.front());
            EXPECT_EQ(last, ids.back());
        });
    const auto emit = [&](std::uint64_t id)
    {
        step.boundary = {id, 100, 200};
        exporter.ExportStep(step);
    };
    emit(0);
    emit(3);
    EXPECT_TRUE(files.empty());
    emit(4);
    emit(5);
    emit(6);
    ASSERT_EQ(files.size(), 1U);
    EXPECT_EQ(files[0], (std::vector<std::uint64_t>{0, 3, 4}));
    exporter.Flush(step.rank);
    exporter.Flush(step.rank);
    ASSERT_EQ(files.size(), 2U);
    EXPECT_EQ(files[1], (std::vector<std::uint64_t>{5, 6}));
}

TEST(ProcessMetrics, ReportsOnlyObservedActivityPerDeviceAndStep)
{
    StepDataOutput step;
    step.rank = 0;
    step.boundary = {1, 100, 200};
    step.completion = StepCompletion::QuietBatch;
    nlohmann::json row;
    LocalMetricExporter exporter("job", 1, [&](std::int64_t, std::uint64_t, std::uint64_t, const std::string &line)
                                 { row = nlohmann::json::parse(line); });
    const auto kernel =
        std::make_shared<StepEvent>(StepEvent{110, 130, {{"kind", "Kernel"}, {"deviceId", 0}, {"streamId", 0}}});
    const auto comm =
        std::make_shared<StepEvent>(StepEvent{150, 180, {{"kind", "Communication"}, {"deviceId", 0}, {"streamId", 1}}});
    const auto other =
        std::make_shared<StepEvent>(StepEvent{90, 110, {{"kind", "Communication"}, {"deviceId", 1}, {"streamId", 2}}});
    const nlohmann::json kernelOnly{{"device", 0}, {"kernel", 0.2}};
    const nlohmann::json commOnly{{"device", 0}, {"communication", 0.3}};
    for (const auto &event : {kernel, comm})
    {
        step.events = step.ownedEvents = {event};
        exporter.ExportStep(step);
        EXPECT_EQ(row.at("activity_ratios").at(0), event == kernel ? kernelOnly : commOnly);
        EXPECT_EQ(row.at("kernels").size(), event == kernel ? 1U : 0U);
        EXPECT_EQ(row.at("communications").size(), event == comm ? 1U : 0U);
    }
    // A call starting in the preceding step contributes coverage but no new call.
    step.events = {kernel, other};
    step.ownedEvents = {kernel};
    exporter.ExportStep(step);
    EXPECT_EQ(row.at("activity_ratios").at(0), kernelOnly);
    EXPECT_EQ(row.at("activity_ratios").at(1), (nlohmann::json{{"device", 1}, {"communication", 0.1}}));
    EXPECT_TRUE(row.at("communications").empty());

    step.events = step.ownedEvents = {kernel, comm};
    exporter.ExportStep(step);
    EXPECT_EQ(row.at("activity_ratios").at(0).at("overlap"), 0.0);

    step.events =
        step.ownedEvents = {std::make_shared<StepEvent>(StepEvent{110, 130, {{"kind", "Marker"}, {"name", "load"}}})};
    exporter.ExportStep(step);
    EXPECT_TRUE(row.at("activity_ratios").empty());
    EXPECT_TRUE(row.at("kernels").empty());
    EXPECT_TRUE(row.at("communications").empty());
    EXPECT_EQ(row.at("ranges").at(0).at("name"), "load");
}

TEST(ProcessMetrics, ExportsAllKernelAndCommunicationGroupsBeyond256)
{
    StepDataOutput step;
    step.rank = 0;
    step.boundary = {1, 100, 200};
    step.completion = StepCompletion::QuietBatch;
    for (unsigned stream = 0; stream < 256; ++stream)
    {
        step.ownedEvents.push_back(std::make_shared<StepEvent>(
            StepEvent{110, 120, {{"kind", "Kernel"}, {"name", "Add"}, {"deviceId", 0}, {"streamId", stream}}}));
    }
    step.ownedEvents.push_back(std::make_shared<StepEvent>(
        StepEvent{130, 140, {{"kind", "Communication"}, {"name", "AllReduce"}, {"deviceId", 0}, {"streamId", 256}}}));
    step.events = step.ownedEvents;
    nlohmann::json row;
    LocalMetricExporter exporter("job", 1, [&](std::int64_t, std::uint64_t, std::uint64_t, const std::string &line)
                                 { row = nlohmann::json::parse(line); });
    exporter.ExportStep(step);
    EXPECT_TRUE(row.at("valid").get<bool>());
    EXPECT_EQ(row.at("kernels").size(), 256U);
    EXPECT_EQ(row.at("communications").at(0).at("name"), "AllReduce");
}

TEST(ProcessMetrics, PreservesExactStatisticsForLargeGroupsAndSteps)
{
    StepDataOutput step;
    step.rank = 0;
    step.boundary = {1, 100, 200};
    step.completion = StepCompletion::QuietBatch;
    step.analysis = std::make_shared<StepAnalysis>();
    // Four groups of 65,537 calls also cross the former per-step limit of 262,144.
    for (unsigned stream = 0; stream < 4; ++stream)
    {
        for (const auto end : {130U, 120U})
        {
            const auto event = std::make_shared<StepEvent>(
                StepEvent{110, end, {{"kind", "Kernel"}, {"name", "Add"}, {"deviceId", 0}, {"streamId", stream}}});
            step.ownedEvents.insert(step.ownedEvents.end(), end == 120 ? 32769 : 32768, event);
        }
    }
    StepSummary summary;
    StepMetricExporter exporter(
        {}, [](const StepMetricData &) {}, [&](StepSummary value) { summary = std::move(value); });
    exporter.ExportStep(step);
    ASSERT_TRUE(summary.valid);
    ASSERT_EQ(summary.operators.size(), 4U);
    for (const auto &[key, stats] : summary.operators)
    {
        EXPECT_EQ(stats.count, 65537U);
        EXPECT_DOUBLE_EQ(stats.p50, 10e-9);
        EXPECT_DOUBLE_EQ(stats.p99, 20e-9);
        const auto &clusters = summary.kernels.at(key);
        ASSERT_EQ(clusters.size(), 2U);
        EXPECT_EQ(clusters.front().count, 32769U);
        EXPECT_EQ(clusters.back().count, 32768U);
    }
}

TEST(ProcessMetrics, InvalidatesIncompleteSummaries)
{
    StepDataOutput step;
    step.rank = 0;
    step.boundary = {1, 100, 200};
    const auto event = std::make_shared<StepEvent>(
        StepEvent{110, 120, {{"kind", "Kernel"}, {"name", "Add"}, {"deviceId", 0}, {"streamId", 0}}});
    step.events = step.ownedEvents = {event};

    StepSummary summary;
    StepMetricExporter exporter(
        {}, [](const StepMetricData &) {}, [&](StepSummary value) { summary = std::move(value); });
    step.completion = StepCompletion::Stopped;
    exporter.ExportStep(step);
    EXPECT_FALSE(summary.complete);
    EXPECT_FALSE(summary.valid);
    EXPECT_TRUE(summary.operators.empty());
    EXPECT_TRUE(summary.kernels.empty());
}
}  // namespace
}  // namespace msmonitor::process

int main(int argc, char **argv)
{
    google::InitGoogleLogging(argv[0]);
    ::testing::InitGoogleTest(&argc, argv);
    return RUN_ALL_TESTS();
}
