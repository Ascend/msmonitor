// Copyright (c) 2026 Huawei Technologies Co.,Ltd.
// Licensed under Mulan PSL v2. See the repository license.
#include <glog/logging.h>
#include <gtest/gtest.h>
#include <sqlite3.h>

#include <cstdlib>
#include <fstream>
#include <iterator>
#include <limits>
#include <map>
#include <nlohmann/json.hpp>
#include <sstream>

#include "../JsonTestUtils.h"
#include "trace/StepTraceExporter.h"
#include "trace/TraceWriters.h"

namespace msmonitor::process
{
namespace
{
class StepTraceExporterTest : public ::testing::Test
{
   protected:
    void SetUp() override
    {
        auto path = (std::filesystem::temp_directory_path() / "msmonitor-trace-XXXXXX").string();
        const auto *created = mkdtemp(path.data());
        ASSERT_NE(created, nullptr);
        outputDir = created;
    }

    void TearDown() override
    {
        if (!outputDir.empty())
        {
            std::filesystem::remove_all(outputDir);
        }
    }

    std::filesystem::path outputDir;

    // Trace filenames carry the export moment and the rank; match by prefix and by rank suffix to locate a file.
    std::filesystem::path FindTraceFile(const std::filesystem::path &dir, int rank,
                                        const std::string &suffix = ".json") const
    {
        const auto tail = "_" + std::to_string(rank) + suffix;
        std::error_code error;
        for (const auto &entry : std::filesystem::directory_iterator(dir, error))
        {
            const auto &name = entry.path().filename().string();
            if (name.rfind("msmonitor_trace_", 0) == 0 && name.size() > tail.size() &&
                name.compare(name.size() - tail.size(), tail.size(), tail) == 0)
            {
                return entry.path();
            }
        }
        return {};
    }
};

TEST_F(StepTraceExporterTest, PublishesFullTraceBeforeFlushAndRetainsNewestFiles)
{
    TraceOptions traceOptions;
    traceOptions.outputDir = outputDir;
    traceOptions.stepsPerFile = 2;
    traceOptions.keepFiles = 1;
    StepTraceExporter exporter(traceOptions);
    StepTraceExporter otherRank(traceOptions);
    const auto &output = traceOptions.outputDir;
    const auto crossing = test::MakeEvent(1500, 2500, {{"kind", "Marker"}, {"name", "crossing"}});
    const auto writeStep = [&](std::uint64_t id, std::int64_t rank = 2)
    {
        auto step = std::make_shared<StepDataOutput>();
        step->rank = rank;
        step->boundary = {id, id * 1000, (id + 1) * 1000};
        if (id < 3)
        {
            step->events.push_back(crossing);
        }
        (rank == 2 ? exporter : otherRank).WriteStep(std::move(step));
    };
    writeStep(1);
    EXPECT_FALSE(std::filesystem::exists(output / "step_1_2"));
    writeStep(2);
    std::ifstream file(FindTraceFile(output / "step_1_2", 2));
    ASSERT_TRUE(file.is_open());
    const auto trace = nlohmann::json::parse(file);
    file.close();
    std::size_t crossingCount = 0;
    for (const auto &event : trace.at("traceEvents"))
    {
        crossingCount += event.value("name", "") == "crossing";
    }
    EXPECT_EQ(crossingCount, 1U);
    writeStep(1, 3);
    writeStep(2, 3);
    writeStep(3);
    EXPECT_FALSE(std::filesystem::exists(output / "step_3"));
    exporter.Flush();
    EXPECT_FALSE(FindTraceFile(output / "step_3", 2).empty());
    EXPECT_TRUE(FindTraceFile(output / "step_1_2", 2).empty());
    EXPECT_FALSE(FindTraceFile(output / "step_1_2", 3).empty());
    writeStep(3, 3);
    otherRank.Flush();
    EXPECT_FALSE(std::filesystem::exists(output / "step_1_2"));
}

TEST(StepWindowTest, ValidatesWidthAndClampsAtMaximumStep)
{
    StepWindow window;
    EXPECT_THROW(window.Next(3, 0), std::invalid_argument);
    EXPECT_EQ(window.Next(3, 1).last, 3U);
    const auto max = std::numeric_limits<std::uint64_t>::max();
    const auto tail = window.Next(max - 2, 10);
    EXPECT_EQ(tail.first, max - 2);
    EXPECT_EQ(tail.last, max);
}

TEST_F(StepTraceExporterTest, StreamsRankWindowsWithoutIntermediateFiles)
{
    TraceOptions options;
    options.outputDir = outputDir;
    options.stepsPerFile = 10;
    std::vector<std::pair<std::uint64_t, std::uint64_t>> windows;
    std::vector<std::vector<std::uint64_t>> files;
    options.writeTrace = [&](std::int64_t rank, std::uint64_t first, std::uint64_t last, RenderTrace source)
    {
        std::ostringstream stream;
        source(stream);
        const auto metadata = nlohmann::json::parse(stream.str()).at("metadata");
        EXPECT_EQ(metadata.at("rank"), rank);
        auto &ids = files.emplace_back();
        for (const auto &step : metadata.at("steps"))
        {
            ids.push_back(step.at("stepId").get<std::uint64_t>());
        }
        windows.emplace_back(first, last);
    };
    StepTraceExporter exporter(options);
    for (std::uint64_t id : {3, 5, 8, 12, 20, 37})
    {
        auto step = std::make_shared<StepDataOutput>();
        step->rank = 2;
        step->boundary = {id, id * 1000, (id + 1) * 1000};
        exporter.WriteStep(std::move(step));
    }
    EXPECT_EQ(windows.size(), 2U);
    exporter.Flush();
    EXPECT_EQ(windows, (decltype(windows){{3, 12}, {13, 22}, {33, 37}}));
    EXPECT_EQ(files, (decltype(files){{3, 5, 8, 12}, {20}, {37}}));
    EXPECT_TRUE(std::filesystem::is_empty(outputDir));
}

TEST_F(StepTraceExporterTest, PreservesEscapedNamesNestedArgumentsAndExactIds)
{
    auto step = std::make_shared<StepDataOutput>();
    step->rank = 2;
    step->boundary = {1, 100, 200};
    const nlohmann::json record{{"kind", "API"},
                                {"threadId", 2},
                                {"name", std::string("a\0b\n\"", 5)},
                                {"detail", {{"id", 18446744073709551615ULL}, {"flags", {true, false}}}}};
    step->events.push_back(test::MakeEvent(110, 130, record));
    auto largeRecord = record;
    largeRecord["detail"]["payload"] = std::string(8192, 'x');
    step->events.push_back(test::MakeEvent(135, 145, largeRecord));
    std::ostringstream out;
    WriteChromeTrace({step}, out, {});
    const auto trace = nlohmann::json::parse(out.str());
    const auto &events = trace.at("traceEvents");
    ASSERT_GE(events.size(), 2U);
    EXPECT_EQ(events.back().at("args"), largeRecord);
    const auto &event = events.at(events.size() - 2);
    EXPECT_EQ(event.at("name"), record.at("name"));
    EXPECT_EQ(event.at("args"), record);
}

TEST_F(StepTraceExporterTest, WritesMindStudioDbWithStepAndDeviceEvents)
{
    TraceOptions options;
    options.outputDir = outputDir;
    options.format = TraceFormat::MindStudioDb;
    StepTraceExporter exporter(options);
    auto step = std::make_shared<StepDataOutput>();
    step->rank = 2;
    step->boundary = {7, 100, 200};
    step->events.push_back(test::MakeEvent(115, 125, {{"kind", "FutureActivity"}}));
    step->events.push_back(
        test::MakeEvent(120, 180, {{"kind", "Marker"}, {"sourceKind", "Device"}, {"deviceId", 0}, {"streamId", 3}}));
    step->events.push_back(test::MakeEvent(
        130, 150, {{"kind", "Kernel"}, {"name", "Add"}, {"type", "KERNEL_AICORE"}, {"deviceId", 0}, {"streamId", 4}}));
    step->events.push_back(test::MakeEvent(
        140, 160, {{"kind", "Communication"}, {"name", "AllReduce"}, {"deviceId", 0}, {"streamId", 5}}));
    exporter.WriteStep(step);

    const auto path = FindTraceFile(outputDir / "step_7", 2, ".db");
    sqlite3 *handle = nullptr;
    const int status = sqlite3_open_v2(path.c_str(), &handle, SQLITE_OPEN_READONLY, nullptr);
    const std::unique_ptr<sqlite3, decltype(&sqlite3_close)> db(handle, sqlite3_close);
    ASSERT_EQ(status, SQLITE_OK);
    const char *query =
        "SELECT CAST(value AS INTEGER), startTimeNs, endTimeNs, TASK.startNs, TASK.endNs, streamId, "
        "(SELECT COUNT(*) FROM COMPUTE_TASK_INFO), (SELECT COUNT(*) FROM COMMUNICATION_OP), "
        "(SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'MSMONITOR_STEP_ANALYSIS') "
        "FROM META_DATA, SESSION_TIME_INFO, TASK, RANK_DEVICE_MAP "
        "WHERE name = 'msmonitor_step_id' AND rankId = 2 AND RANK_DEVICE_MAP.deviceId = TASK.deviceId AND streamId = 3";
    sqlite3_stmt *raw = nullptr;
    ASSERT_EQ(sqlite3_prepare_v2(db.get(), query, -1, &raw, nullptr), SQLITE_OK);
    const std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)> statement(raw, sqlite3_finalize);
    ASSERT_EQ(sqlite3_step(statement.get()), SQLITE_ROW);
    const int expected[] = {7, 100, 200, 120, 180, 3, 1, 1, 0};
    for (int i = 0; i < static_cast<int>(std::size(expected)); ++i)
    {
        EXPECT_EQ(sqlite3_column_int(statement.get(), i), expected[i]) << "column " << i;
    }
    EXPECT_EQ(sqlite3_step(statement.get()), SQLITE_DONE);
}

TEST_F(StepTraceExporterTest, PreservesSingleActivityAndMarkerWithoutOverlapTracks)
{
    for (const auto *kind : {"Kernel", "Communication"})
    {
        auto step = std::make_shared<StepDataOutput>();
        step->rank = 0;
        step->boundary = {7, 100, 200};
        step->events = {test::MakeEvent(100, 200, {{"kind", "Marker"}, {"name", "step 7"}, {"deviceId", 0}}),
                        test::MakeEvent(110, 150, {{"kind", kind}, {"deviceId", 0}, {"streamId", 1}})};
        std::ostringstream output;
        WriteChromeTrace({step}, output, {});
        const auto trace = nlohmann::json::parse(output.str());
        std::vector<std::string> activities;
        for (const auto &event : trace.at("traceEvents"))
        {
            if (event.at("ph") == "X")
            {
                activities.push_back(event.at("cat").get<std::string>());
            }
            if (event.at("name") == "process_name")
            {
                EXPECT_NE(event.at("args").at("name"), "Overlap Analysis");
            }
        }
        EXPECT_EQ(activities, (std::vector<std::string>{"Marker", kind}));
    }
}

TEST_F(StepTraceExporterTest, KeepsSameStreamOnDifferentDevicesSeparate)
{
    auto step = std::make_shared<StepDataOutput>();
    step->rank = 0;
    step->boundary = {1, 100, 200};
    for (unsigned device : {0, 1, 64})
    {
        step->events.push_back(test::MakeEvent(110, 130, {{"kind", "Kernel"}, {"deviceId", device}, {"streamId", 2}}));
    }
    std::ostringstream output;
    WriteChromeTrace({step}, output, {});
    const auto trace = nlohmann::json::parse(output.str());
    std::map<std::uint64_t, std::string> labels;
    for (const auto &event : trace.at("traceEvents"))
    {
        const auto pid = event.at("pid").get<std::uint64_t>();
        if (event.at("name") == "process_labels")
        {
            labels[pid] = event.at("args").at("labels").get<std::string>();
        }
        else if (event.at("ph") == "X")
        {
            EXPECT_EQ(labels.at(pid), "NPU " + event.at("args").at("deviceId").dump());
            EXPECT_EQ(event.at("tid"), 2);
        }
    }
    EXPECT_EQ(labels.size(), 3U);
}

TEST_F(StepTraceExporterTest, GroupsChromeTraceByHardwareStreamAndCommunicationGroup)
{
    TraceOptions options;
    options.outputDir = outputDir;
    StepTraceExporter exporter(options);
    auto step = std::make_shared<StepDataOutput>();
    step->rank = 2;
    step->boundary = {7, 100, 200};
    const auto addEvent = [&](std::uint64_t start, std::uint64_t end, const nlohmann::json &data)
    { step->events.push_back(test::MakeEvent(start, end, data)); };
    exporter.UpdateGroups({{{"a", "tp"}}, 123});
    addEvent(100, 190, {{"kind", "Marker"}, {"name", "host"}, {"processId", 12}, {"threadId", 34}});
    addEvent(100, 200, {{"kind", "Marker"}, {"name", "device"}, {"deviceId", 0}, {"streamId", 64}, {"domain", "test"}});
    addEvent(110, 140, {{"kind", "Kernel"}, {"name", "kernel"}, {"deviceId", 0}, {"streamId", 64}});
    addEvent(130, 170,
             {{"kind", "Communication"}, {"name", "allreduce"}, {"deviceId", 0}, {"streamId", 64}, {"commName", "a"}});
    addEvent(175, 185,
             {{"kind", "Communication"}, {"name", "broadcast"}, {"deviceId", 0}, {"streamId", 64}, {"commName", "b"}});
    addEvent(186, 190, {{"kind", "Communication"}, {"name", "send"}, {"deviceId", 0}, {"commName", "N/A"}});
    addEvent(190, 195, {{"kind", "Communication"}, {"name", "recv"}, {"deviceId", 0}});
    exporter.WriteStep(step);

    std::ifstream file(FindTraceFile(outputDir / "step_7", 2));
    ASSERT_TRUE(file.is_open());
    const auto trace = nlohmann::json::parse(file);
    EXPECT_EQ(trace.at("metadata").at("groups").at("a"), "tp");
    std::map<std::uint64_t, std::string> groups;
    std::map<std::pair<std::uint64_t, std::uint64_t>, std::string> tracks;
    std::multimap<std::string, std::pair<std::string, std::string>> slices;
    for (const auto &event : trace.at("traceEvents"))
    {
        const auto pid = event.at("pid").get<std::uint64_t>();
        const auto tid = event.at("tid").get<std::uint64_t>();
        const auto name = event.at("name").get<std::string>();
        if (name == "process_name")
        {
            groups[pid] = event.at("args").at("name").get<std::string>();
        }
        else if (name == "thread_name")
        {
            EXPECT_TRUE(
                tracks.emplace(std::make_pair(pid, tid), event.at("args").at("name").get<std::string>()).second);
        }
        else if (name == "thread_sort_index")
        {
            EXPECT_EQ(event.at("args").at("sort_index"), tid);
        }
        else if (event.at("ph") == "X" && event.at("cat") != "Step")
        {
            slices.emplace(name, std::make_pair(groups.at(pid), tracks.at({pid, tid})));
        }
    }
    const auto expectTrack = [&](const char *name, const char *group, const char *track)
    {
        ASSERT_EQ(slices.count(name), 1U);
        EXPECT_EQ(slices.find(name)->second, std::make_pair(std::string(group), std::string(track)));
    };
    expectTrack("host", "Process 12", "Thread 34");
    expectTrack("device", "Ascend Hardware", "Stream 64");
    expectTrack("kernel", "Ascend Hardware", "Stream 64");
    expectTrack("allreduce", "Communication", "tp:Group a Communication");
    expectTrack("broadcast", "Communication", "Group b Communication");
    expectTrack("send", "Communication", "Communication");
    expectTrack("recv", "Communication", "Communication");
    constexpr auto base = 12U << 10;
    EXPECT_EQ(tracks.at({base | (6U << 5) | 31U, 34}), "Thread 34");
    EXPECT_EQ(tracks.at({base | (14U << 5), 64}), "Stream 64");
    EXPECT_EQ(tracks.at({base | (16U << 5), 0}), "tp:Group a Communication");
    EXPECT_EQ(tracks.at({base | (16U << 5), 1}), "Group b Communication");
    const auto analysis = base | (31U << 5);
    EXPECT_EQ(tracks.at({analysis, 0}), "Computing");
    EXPECT_EQ(tracks.at({analysis, 1}), "Communication");
    EXPECT_EQ(tracks.at({analysis, 2}), "Communication(Not Overlapped)");
    EXPECT_EQ(tracks.at({analysis, 3}), "Free");
    EXPECT_EQ(tracks.size(), 9U);
}
}  // namespace
}  // namespace msmonitor::process

int main(int argc, char **argv)
{
    google::InitGoogleLogging(argv[0]);
    ::testing::InitGoogleTest(&argc, argv);
    return RUN_ALL_TESTS();
}
