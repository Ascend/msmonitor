// Copyright (c) 2026 Huawei Technologies Co.,Ltd.
// Licensed under Mulan PSL v2. See the repository license.
#include <glog/logging.h>
#include <gtest/gtest.h>

#include <algorithm>
#include <atomic>
#include <cstdlib>
#include <fstream>
#include <future>
#include <iterator>
#include <map>
#include <nlohmann/json.hpp>
#include <stdexcept>
#include <thread>
#include <vector>

#include "JsonlReader.h"
#include "Processor.h"
#include "StepDataAnalyser.h"
#include "metric/StepMetricExporter.h"
#include "trace/StepTraceExporter.h"

namespace msmonitor::process
{
namespace
{
using namespace std::chrono_literals;

std::string MarkerLine(int id, const char *side = "Device")
{
    const nlohmann::json marker = {{"kind", "Marker"},    {"name", "step " + std::to_string(id)},
                                   {"sourceKind", side},  {"domain", "default"},
                                   {"startNs", id * 100}, {"endNs", (id + 1) * 100}};
    return marker.dump() + "\n";
}

// Trace filenames carry the export moment and the rank; match by prefix and by rank suffix to locate a file.
std::filesystem::path FindTraceFile(const std::filesystem::path &dir, int rank)
{
    std::error_code error;
    const auto tail = "_" + std::to_string(rank) + ".json";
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

bool WaitFor(const std::function<bool()> &ready)
{
    const auto deadline = std::chrono::steady_clock::now() + 2s;
    while (!ready() && std::chrono::steady_clock::now() < deadline)
    {
        std::this_thread::sleep_for(1ms);
    }
    return ready();
}

// Turn each complete line into one synthetic step to exercise reader and queue behavior.
class RecordingAnalyser final : public StepAnalyser
{
   public:
    std::int64_t Rank() const override { return rank; }
    bool ProcessLine(const JsonlLine &line, const EmitStepData &) override
    {
        lines.emplace_back(line.text);
        if (onLine)
        {
            onLine();
        }
        return false;
    }

    void EndBatch(const ReadBatch &batch, const EmitStepData &emit) override
    {
        PublishNewLines(emit);
        if (onBatch)
        {
            onBatch(batch);
        }
    }

    void Finish(bool inputComplete, const EmitStepData &emit) override
    {
        complete = inputComplete;
        PublishNewLines(emit);
    }

    std::vector<std::string> lines;
    std::int64_t rank{2};
    std::function<void()> onLine;
    std::function<void(const ReadBatch &)> onBatch;
    std::optional<bool> complete;

   private:
    void PublishNewLines(const EmitStepData &emit)
    {
        while (published_ < lines.size())
        {
            auto step = std::make_shared<StepDataOutput>();
            step->boundary = {++published_, 1, 2};
            step->rank = Rank();
            step->processId = 10;
            emit(std::move(step));
        }
    }

    std::uint64_t published_{0};
};

class RecordingMetrics final : public MetricExporter
{
   public:
    void Flush(std::int64_t) override { onFlush(); }
    void ExportStep(const StepDataOutput &step) override
    {
        if (onExport)
        {
            onExport(step);
        }
        steps.push_back(step.boundary.stepId);
    }

    std::function<void(const StepDataOutput &)> onExport;
    std::function<void()> onFlush = [] {};
    std::vector<std::uint64_t> steps;
};

class RecordingTrace final : public TraceExporter
{
   public:
    void WriteStep(StepDataPtr step) override
    {
        steps.push_back(step->boundary.stepId);
        onWrite();
    }
    void Flush() override { onFlush(); }
    void UpdateGroups(const GroupSnapshot &) override { onGroups(); }
    void Discard() noexcept override { discarded = true; }

    std::function<void()> onWrite = [] {};
    std::function<void()> onFlush = [] {};
    std::function<void()> onGroups = [] {};
    bool discarded{false};
    std::vector<std::uint64_t> steps;
};

class ProcessorTest : public ::testing::Test
{
   protected:
    void SetUp() override
    {
        auto path = (std::filesystem::temp_directory_path() / "msmonitor-process-XXXXXX").string();
        const auto *created = mkdtemp(path.data());
        ASSERT_NE(created, nullptr);
        options.inputDir = created;
        options.rank = analyser.Rank();
        options.readChunkBytes = 8;
        options.queueCapacity = 1;
        options.pollInterval = 2ms;
        options.emptyPollGrace = 0ms;
    }

    void TearDown() override
    {
        if (!options.inputDir.empty())
        {
            std::filesystem::remove_all(options.inputDir);
        }
    }

    void Append(const std::string &name, const std::string &content)
    {
        std::ofstream file;
        file.exceptions(std::ios::failbit | std::ios::badbit);
        file.open(options.inputDir / name, std::ios::binary | std::ios::app);
        file << content;
        file.close();
    }

    Options options;
    RecordingAnalyser analyser;
    RecordingMetrics metrics;
    RecordingTrace trace;
};

TEST_F(ProcessorTest, ReadsSelectedRankInOrderAndDrainsBothExporters)
{
    options.rank = analyser.rank = ProcessConstants::Unranked;
    options.processId = 10;
    Append("msmonitor_10_100_-1.jsonl", "{\"id\":1}\n{\"id\":2}\r\n");
    Append("msmonitor_10_200_-1.jsonl", "{\"id\":3}\n");
    Append("msmonitor_11_100_-1.jsonl", "other process\n");
    Append("msmonitor_10_100_3.jsonl", "other rank\n");

    // A metric blocked on the first step must not prevent trace export of that same step.
    std::promise<void> firstTrace;
    auto traceReady = firstTrace.get_future();
    trace.onWrite = [&]
    {
        if (trace.steps.size() == 1)
        {
            firstTrace.set_value();
        }
    };
    metrics.onExport = [&](const StepDataOutput &step)
    {
        if (step.boundary.stepId == 1 && traceReady.wait_for(3s) != std::future_status::ready)
        {
            throw std::runtime_error("trace export did not run concurrently");
        }
    };

    Processor processor(options, analyser, metrics, trace);
    analyser.onBatch = [&](const ReadBatch &) { processor.RequestStop(); };
    processor.Run();

    EXPECT_EQ(analyser.complete, false);
    EXPECT_EQ(analyser.lines, (std::vector<std::string>{"{\"id\":1}", "{\"id\":2}", "{\"id\":3}"}));
    EXPECT_EQ(metrics.steps, (std::vector<std::uint64_t>{1, 2, 3}));
    EXPECT_EQ(trace.steps, metrics.steps);
}

TEST(JsonRecordTest, DistinguishesSyntaxErrorsFromNonObjectRecords)
{
    try
    {
        JsonRecord invalid("{]");
        FAIL() << "malformed object accepted";
    }
    catch (const std::runtime_error &e)
    {
        EXPECT_EQ(std::string(e.what()).find("invalid JSON at byte 1: "), 0U);
    }
    try
    {
        JsonRecord array("[]");
        FAIL() << "array accepted";
    }
    catch (const std::runtime_error &e)
    {
        EXPECT_STREQ(e.what(), "expected a JSON object");
    }
}

TEST_F(ProcessorTest, RejectsNullStep)
{
    class NullStepAnalyser final : public StepAnalyser
    {
       public:
        std::int64_t Rank() const override { return 2; }
        bool ProcessLine(const JsonlLine &, const EmitStepData &) override { return false; }
        void EndBatch(const ReadBatch &, const EmitStepData &emit) override { emit({}); }
        void Finish(bool, const EmitStepData &) override {}
    } nullAnalyser;
    Processor processor(options, nullAnalyser, metrics, trace);
    EXPECT_THROW(processor.Run(), std::invalid_argument);
}

TEST_F(ProcessorTest, TraceAndMetricAnchorAtResumeAndStopAtActualLastStep)
{
    using Windows = std::vector<std::pair<std::uint64_t, std::uint64_t>>;
    Windows traces, metrics;
    TraceOptions config;
    config.outputDir = options.inputDir;
    config.stepsPerFile = 10;
    config.writeTrace = [&](std::int64_t, std::uint64_t first, std::uint64_t last, RenderTrace)
    { traces.emplace_back(first, last); };
    StepTraceExporter trace(config);
    LocalMetricExporter metric("job", 10,
                               [&](std::int64_t, std::uint64_t first, std::uint64_t last, const std::string &)
                               { metrics.emplace_back(first, last); });
    const auto collect = [&](std::initializer_list<std::uint64_t> ids)
    {
        for (auto id : ids)
        {
            auto step = std::make_shared<StepDataOutput>();
            step->rank = 2;
            step->boundary = {id, 100, 200};
            metric.ExportStep(*step);
            trace.WriteStep(step);
        }
        metric.Flush(2);
        trace.Flush();
    };
    collect({3, 5, 11, 13, 15});  // Missing 12 must not shift the second window.
    collect({17, 18});
    const Windows expected{{3, 12}, {13, 15}, {17, 18}};
    EXPECT_EQ(traces, expected);
    EXPECT_EQ(metrics, expected);
}

TEST_F(ProcessorTest, GroupsTracesAndFlushesTailWhileExportingEachMetric)
{
    options.processId = 10;
    Append("msmonitor_10_100_2.jsonl", "{}\n{}\n{}\n{}\n{}\n");
    TraceOptions traceOptions;
    options.recursiveInput = false;  // The live reader must not scan transient export directories.
    traceOptions.outputDir = options.inputDir / "traces";
    traceOptions.stepsPerFile = 2;
    StepTraceExporter traceExporter(traceOptions);
    Processor processor(options, analyser, metrics, traceExporter);
    analyser.onBatch = [&](const ReadBatch &) { processor.RequestStop(); };
    processor.Run();

    EXPECT_EQ(metrics.steps, (std::vector<std::uint64_t>{1, 2, 3, 4, 5}));
    const auto &output = traceOptions.outputDir;
    for (const auto &[directory, expected] :
         std::map<std::string, std::vector<std::uint64_t>>{{"step_1_2", {1, 2}}, {"step_3_4", {3, 4}}, {"step_5", {5}}})
    {
        const auto traceFile = FindTraceFile(output / directory, 2);
        EXPECT_TRUE(traceFile.filename().string().rfind("msmonitor_trace_10_", 0) == 0);
        std::ifstream file(traceFile);
        ASSERT_TRUE(file.is_open());
        const auto document = nlohmann::json::parse(file);
        std::vector<std::uint64_t> ids;
        for (const auto &step : document.at("metadata").at("steps"))
        {
            ids.push_back(step.at("stepId").get<std::uint64_t>());
        }
        EXPECT_EQ(ids, expected);
        for (const auto &event : document.at("traceEvents"))
        {
            EXPECT_NE(event.value("cat", ""), "Step");
        }
    }
    EXPECT_EQ(std::distance(std::filesystem::directory_iterator(output), std::filesystem::directory_iterator()), 3);
}

TEST_F(ProcessorTest, FlushesPendingTraceBeforeStopAndContinuesReading)
{
    // Match RankWorker: the input scan must not recurse into the live trace output.
    options.recursiveInput = false;
    const auto appendStep = [&](int id)
    { Append("msmonitor_10_100_2.jsonl", MarkerLine(id, "Host") + MarkerLine(id)); };
    options.processId = 10;
    appendStep(38);
    appendStep(39);
    StepDataAnalyser stepAnalyser(options);
    TraceOptions traceOptions;
    traceOptions.outputDir = options.inputDir / "trace";
    traceOptions.stepsPerFile = 5;
    StepTraceExporter traceExporter(traceOptions);
    Processor processor(options, stepAnalyser, metrics, traceExporter);
    const auto waitForTrace = [&](const char *batch)
    {
        const auto deadline = std::chrono::steady_clock::now() + 3s;
        for (;;)
        {
            const auto file = FindTraceFile(traceOptions.outputDir / batch, 2);
            if (!file.empty())
            {
                return true;
            }
            if (std::chrono::steady_clock::now() >= deadline)
            {
                return false;
            }
            std::this_thread::sleep_for(2ms);
        }
    };

    processor.RequestOutputFlush(1);
    auto worker = std::async(std::launch::async, [&] { processor.Run(); });
    EXPECT_NO_THROW({
        EXPECT_TRUE(waitForTrace("step_38_39"));
        appendStep(41);
        processor.RequestOutputFlush(2);
        EXPECT_TRUE(waitForTrace("step_41"));
    });
    processor.RequestStop();
    EXPECT_NO_THROW(worker.get());
    EXPECT_EQ(metrics.steps, (std::vector<std::uint64_t>{38, 39, 41}));
}

TEST_F(ProcessorTest, EndsEachCollectionAtItsRankFooterEvenWhenStopPrecedesTheLastSteps)
{
    options.emptyPollGrace = 1h;
    const std::string file = "msmonitor_10_100_2.jsonl";
    const std::string next = "msmonitor_10_200_2.jsonl";
    const std::string footer = R"({"kind":"rank_device_map","rank":2,"device":[0]})"
                               "\n";
    Append(file, MarkerLine(42) + R"({"kind":"parallel_group_info","value":"{}"})"
                                  "\n");
    StepDataAnalyser stepAnalyser(
        options,
        [&](const JsonRecord &metadata)
        {
            if (metadata.String("kind") == "parallel_group_info")
            {
                // The current snapshot ends at 42. The writer then appends, rotates and starts a new collection.
                Append(file, MarkerLine(43) + MarkerLine(44) + MarkerLine(45));
                Append(next, R"({"kind":"Kernel","name":"late","startNs":4501,"endNs":4510,"deviceId":0,"streamId":1})"
                             "\n" +
                                 footer + MarkerLine(46) + footer);
            }
        });
    Processor processor(options, stepAnalyser, metrics, trace);
    std::vector<std::size_t> windows;
    std::promise<void> flushed;
    auto ready = flushed.get_future();
    trace.onFlush = [&]
    {
        if (windows.empty() || windows.back() != trace.steps.size())
        {
            windows.push_back(trace.steps.size());
            if (trace.steps.size() == 5)
            {
                flushed.set_value();
            }
        }
    };
    metrics.onExport = [](const StepDataOutput &step)
    {
        EXPECT_EQ(step.completion, StepCompletion::EndOfInput);
        if (step.boundary.stepId == 45)
        {
            ASSERT_EQ(step.ownedEvents.size(), 1U);
            EXPECT_EQ(step.ownedEvents.front()->data.String("name"), "late");
        }
    };
    processor.RequestOutputFlush(1);
    auto worker = std::async(std::launch::async, [&] { processor.Run(); });
    EXPECT_EQ(ready.wait_for(2s), std::future_status::ready);
    processor.RequestStop();
    worker.get();
    EXPECT_EQ(windows, (std::vector<std::size_t>{4, 5}));
    EXPECT_EQ(metrics.steps, (std::vector<std::uint64_t>{42, 43, 44, 45, 46}));
    EXPECT_EQ(trace.steps, metrics.steps);
}

TEST_F(ProcessorTest, AnalysesDeviceStepAfterLateEventsAndBuildsMetrics)
{
    StepDataAnalyser stepAnalyser(options);
    std::vector<StepDataPtr> steps;
    const EmitStepData emit = [&](StepDataPtr step) { steps.push_back(std::move(step)); };
    const auto read = [&](const char *line) { stepAnalyser.ProcessLine({{}, 1, line}, emit); };
    read(R"({"kind":"Marker","name":"host range","sourceKind":"Host","domain":"default","startNs":100,"endNs":200})");
    read(R"({"kind":"Marker","name":"step 98","sourceKind":"Device","domain":"custom","startNs":100,"endNs":200})");
    read(R"({"kind":"Marker","name":"step 7","sourceKind":"Device","domain":"default","startNs":100,"endNs":200})");
    stepAnalyser.EndBatch({true, false}, emit);
    EXPECT_TRUE(steps.empty());

    read(R"({"kind":"Communication","name":"AllReduce","deviceId":0,"streamId":1,"startNs":140,"endNs":180})");
    read(R"({"kind":"Kernel","name":"Add_hash","deviceId":0,"streamId":2,"startNs":120,"endNs":160})");
    stepAnalyser.EndBatch({true, false}, emit);
    EXPECT_TRUE(steps.empty());

    read(R"({"kind":"Marker","name":"step 8","sourceKind":"Device","domain":"default","startNs":200,"endNs":300})");
    stepAnalyser.EndBatch({true, false}, emit);
    ASSERT_EQ(steps.size(), 1U);
    EXPECT_EQ(steps.front()->completion, StepCompletion::QuietBatch);
    EXPECT_EQ(steps.front()->boundary.stepId, 7U);
    const auto &device = steps.front()->analysis->devices.at(0);
    EXPECT_EQ(device.overlap, (Intervals{{140, 160}}));
    EXPECT_EQ(device.uncoveredCommunication, (Intervals{{160, 180}}));

    StepSummary summary;
    StepMetricExporter exporter(
        {}, [](const StepMetricData &) {}, [&](StepSummary result) { summary = std::move(result); });
    exporter.ExportStep(*steps.front());
    EXPECT_TRUE(summary.valid);
    EXPECT_EQ(summary.stepId, 7U);
    const KernelKey add{0, 2, "Kernel", "Add", "Kernel"};
    EXPECT_EQ(summary.operators.at(add).count, 1U);
    EXPECT_EQ(summary.kernels.at(add).size(), 1U);

    std::string record;
    std::int64_t flushedRank = -1;
    LocalMetricExporter local("job", 10,
                              [&](std::int64_t rank, std::uint64_t, std::uint64_t, const std::string &batch)
                              {
                                  record = batch;
                                  flushedRank = rank;
                              });
    local.ExportStep(*steps.front());
    EXPECT_TRUE(record.empty());
    local.Flush(steps.front()->rank);
    EXPECT_EQ(flushedRank, steps.front()->rank);
    const auto row = nlohmann::json::parse(record);
    EXPECT_EQ(row.at("step"), 7U);
    EXPECT_EQ(row.at("kernels").at(0).at("name"), "Add");
    EXPECT_EQ(row.at("communications").at(0).at("name"), "AllReduce");

    stepAnalyser.Finish(false, emit);
    ASSERT_EQ(steps.size(), 2U);
    EXPECT_EQ(steps.back()->boundary.stepId, 8U);
}

TEST_F(ProcessorTest, DrainsRotatedBacklogLargerThanBudgetBeforeAcknowledgingFlush)
{
    options.maxBufferedInputBytes = 4096;
    options.emptyPollGrace = 1h;
    std::vector<std::uint64_t> expected;
    for (int id = 1; id <= 40; ++id)
    {
        expected.push_back(id);
        Append(id <= 20 ? "msmonitor_10_100_2.jsonl" : "msmonitor_10_200_2.jsonl",
               MarkerLine(id, "Host") + MarkerLine(id));
    }
    Append("msmonitor_10_200_2.jsonl", R"({"kind":"rank_device_map","rank":2,"device":[0]})");
    StepDataAnalyser steps(options);
    Processor processor(options, steps, metrics, trace);
    processor.RequestOutputFlush(1);
    auto worker = std::async(std::launch::async, [&] { processor.Run(); });
    EXPECT_TRUE(WaitFor([&] { return processor.FlushComplete(1); }));
    processor.RequestStop();
    EXPECT_NO_THROW(worker.get());
    EXPECT_EQ(metrics.steps, expected);
    EXPECT_EQ(trace.steps, expected);
}

TEST_F(ProcessorTest, FinalScanAlsoReclaimsStepsFromALargeSnapshot)
{
    options.maxBufferedInputBytes = 2048;
    std::string input;
    for (int id = 1; id <= 40; ++id)
    {
        input += MarkerLine(id);
    }
    Append("msmonitor_10_100_2.jsonl", input);
    StepDataAnalyser steps(options);
    Processor processor(options, steps, metrics, trace);
    processor.RequestStop();
    EXPECT_NO_THROW(processor.Run());
    ASSERT_EQ(metrics.steps.size(), 40U);
    EXPECT_EQ(metrics.steps.back(), 40U);
    EXPECT_EQ(trace.steps, metrics.steps);
}

TEST_F(ProcessorTest, PressureWaitsForProgressOnBothSidesAndPreservesTheQuietPeriod)
{
    const std::vector<std::string> lines = {MarkerLine(1),         MarkerLine(1, "Host"), MarkerLine(2),
                                            MarkerLine(2, "Host"), MarkerLine(3, "Host"), MarkerLine(4)};
    options.maxBufferedInputBytes = 0;
    for (const auto &line : lines)
    {
        options.maxBufferedInputBytes += line.size();
    }
    options.emptyPollGrace = 1h;
    StepDataAnalyser reader(options);
    std::vector<StepDataPtr> steps;
    const EmitStepData emit = [&](StepDataPtr step) { steps.push_back(std::move(step)); };
    for (const auto &line : lines)
    {
        reader.ProcessLine({{}, 1, line}, emit);
    }
    EXPECT_TRUE(steps.empty());  // Exactly at the budget.
    reader.ProcessLine({{}, 2, MarkerLine(4, "Host")}, emit);
    reader.EndBatch({true, false}, emit);
    reader.EndBatch({}, emit);
    ASSERT_EQ(steps.size(), 1U);
    EXPECT_EQ(steps.front()->completion, StepCompletion::QuietBatch);
    reader.ProcessLine({{}, 3, MarkerLine(3)}, emit);
    reader.Finish(true, emit);
    ASSERT_EQ(steps.size(), 4U);
    EXPECT_EQ(steps[2]->events.size(), 2U);
}

TEST_F(ProcessorTest, PressureAllowsIdentifiedHostOnlyStepsToProgress)
{
    options.maxBufferedInputBytes = 512;
    StepDataAnalyser reader(options);
    std::vector<StepDataPtr> steps;
    const EmitStepData emit = [&](StepDataPtr step) { steps.push_back(std::move(step)); };
    for (int id = 1; id <= 10; ++id)
    {
        auto marker = nlohmann::json::parse(MarkerLine(id, "Host"));
        marker["id"] = id;
        reader.ProcessLine({{}, 1, marker.dump()}, emit);
    }
    ASSERT_FALSE(steps.empty());
    EXPECT_EQ(steps.front()->completion, StepCompletion::QuietBatch);
    reader.Finish(true, emit);
    EXPECT_EQ(steps.size(), 10U);
}

TEST_F(ProcessorTest, PressureMarksEvictedStepIncompleteEvenIfMarkerArrivesLater)
{
    options.maxBufferedInputBytes = 256;
    StepDataAnalyser reader(options);
    std::vector<StepDataPtr> steps;
    const EmitStepData emit = [&](StepDataPtr step) { steps.push_back(std::move(step)); };
    for (int n = 0; n < 7; ++n)
    {
        reader.ProcessLine({{}, 1, R"({"kind":"API","startNs":150,"endNs":200})"}, emit);
    }
    reader.ProcessLine({{}, 2, MarkerLine(1, "Host")}, emit);
    reader.ProcessLine({{}, 3, MarkerLine(2, "Host")}, emit);
    reader.Finish(true, emit);
    ASSERT_EQ(steps.size(), 2U);
    EXPECT_EQ(steps[0]->completion, StepCompletion::Stopped);
    EXPECT_EQ(steps[1]->completion, StepCompletion::EndOfInput);
}

TEST_F(ProcessorTest, PressureDropsUnassignedBacklogAndRecoversOnNextBoundary)
{
    options.maxBufferedInputBytes = 512;
    std::string records;
    for (int n = 0; n < 20; ++n)
    {
        records += R"({"kind":"API","startNs":50,"endNs":70})"
                   "\n";
    }
    Append("msmonitor_10_100_2.jsonl", records + MarkerLine(3) + MarkerLine(4) +
                                           R"({"kind":"rank_device_map","rank":2,"device":[0]})"
                                           "\n");
    StepDataAnalyser steps(options);
    Processor processor(options, steps, metrics, trace);
    processor.RequestStop();
    EXPECT_NO_THROW(processor.Run());
    EXPECT_EQ(metrics.steps, (std::vector<std::uint64_t>{3, 4}));
    EXPECT_EQ(trace.steps, metrics.steps);
}

TEST_F(ProcessorTest, ReportsOnlyInternalStepGapsWithinEachCollection)
{
    StepDataAnalyser reader(options);
    std::vector<std::uint64_t> ids;
    const auto publish = [&](StepDataPtr step) { ids.push_back(step->boundary.stepId); };
    const auto marker = [&](int id) { reader.ProcessLine({{}, 1, MarkerLine(id, "Host")}, publish); };
    testing::internal::CaptureStderr();
    marker(3);
    marker(7);
    reader.Finish(true, publish);
    marker(12);
    reader.Finish(true, publish);
    const auto log = testing::internal::GetCapturedStderr();
    EXPECT_NE(log.find("missing steps, rank: 2, first: 4, last: 6"), std::string::npos);
    EXPECT_EQ(log.find("first: 8, last: 11"), std::string::npos);
    EXPECT_EQ(ids, (std::vector<std::uint64_t>{3, 7, 12}));
}

TEST_F(ProcessorTest, InvalidRecordsDoNotStopTheRankOrReachExporters)
{
    Append("msmonitor_10_100_2.jsonl",
           R"({"kind":"Marker","sourceKind":"Host","domain":"default","name":"step 1","startNs":1,"endNs":10}
{"kind":"API","startNs":2,"endNs":2}
{"kind":]
[]
{}
{"kind":"Kernel","startNs":3,"endNs":4,"streamId":0}
{"kind":"Communication","startNs":3,"endNs":4,"deviceId":0}
{"kind":"Kernel","startNs":3,"endNs":4,"deviceId":0,"streamId":1,"name":false}
{"kind":"API","startNs":4,"endNs":3}
{"kind":"API","startNs":4,"endNs":5,"threadId":-1}
{"kind":"rank_device_map","rank":2,"device":"bad"}
{"kind":"Marker","sourceKind":"Host","domain":"default","name":"step 2","startNs":10,"endNs":20}
{"kind":"Kernel","deviceId":0,"streamId":1,"startNs":11,"endNs":12}
{"kind":"rank_device_map","rank":2,"device":[0]}
)");
    StepDataAnalyser stepAnalyser(options);
    Processor processor(options, stepAnalyser, metrics, trace);
    metrics.onExport = [&](const StepDataOutput &step)
    {
        ASSERT_EQ(step.ownedEvents.size(), 1U);
        EXPECT_EQ(step.ownedEvents.front()->data.String("kind"), step.boundary.stepId == 1 ? "API" : "Kernel");
    };
    processor.RequestOutputFlush(1);
    auto task = std::async(std::launch::async, [&] { processor.Run(); });
    EXPECT_TRUE(WaitFor([&] { return processor.FlushComplete(1); }));
    processor.RequestStop();
    EXPECT_NO_THROW(task.get());
    EXPECT_EQ(metrics.steps, (std::vector<std::uint64_t>{1, 2}));
    EXPECT_EQ(trace.steps, metrics.steps);
}

TEST_F(ProcessorTest, KeepsStepLikeUserRangeWithoutCreatingBoundary)
{
    StepDataAnalyser stepAnalyser(options);
    std::vector<StepDataPtr> steps;
    const EmitStepData emit = [&](StepDataPtr step) { steps.push_back(std::move(step)); };
    stepAnalyser.ProcessLine(
        {{},
         1,
         R"({"kind":"Marker","name":"step 7","sourceKind":"Device","domain":"default","startNs":100,"endNs":200})"},
        emit);
    stepAnalyser.ProcessLine(
        {{},
         2,
         R"({"kind":"Marker","name":"step warmup","sourceKind":"Device","domain":"default","startNs":110,"endNs":120})"},
        emit);
    stepAnalyser.Finish(true, emit);
    ASSERT_EQ(steps.size(), 1U);
    EXPECT_EQ(steps.front()->boundary.stepId, 7U);
    ASSERT_EQ(steps.front()->events.size(), 2U);
    EXPECT_TRUE(std::any_of(steps.front()->events.begin(), steps.front()->events.end(),
                            [](const auto &event) { return event->data.String("name") == "step warmup"; }));
}

TEST_F(ProcessorTest, EmptyPollBetweenWriterFlushesKeepsStepOpen)
{
    options.emptyPollGrace = 30s;
    StepDataAnalyser analyser(options);
    std::vector<StepDataPtr> steps;
    const EmitStepData emit = [&](StepDataPtr step) { steps.push_back(std::move(step)); };
    analyser.ProcessLine(
        {{},
         1,
         R"({"kind":"Marker","sourceKind":"Device","domain":"default","name":"step 1","startNs":100,"endNs":200})"},
        emit);
    analyser.EndBatch({true, false}, emit);
    analyser.EndBatch({false, false}, emit);
    EXPECT_TRUE(steps.empty());
    analyser.ProcessLine({{}, 2, R"({"kind":"Kernel","deviceId":0,"streamId":1,"startNs":120,"endNs":150})"}, emit);
    analyser.EndBatch({true, false}, emit);
    analyser.Finish(true, emit);
    ASSERT_EQ(steps.size(), 1U);
    EXPECT_EQ(steps.front()->analysis->devices.at(0).computing, (Intervals{{120, 150}}));
}

TEST_F(ProcessorTest, AcceptsLateRecordForPendingOverlappingStep)
{
    StepDataAnalyser stepAnalyser(options);
    std::vector<StepDataPtr> steps;
    const EmitStepData emit = [&](StepDataPtr step) { steps.push_back(std::move(step)); };
    const auto read = [&](const char *line) { stepAnalyser.ProcessLine({{}, 1, line}, emit); };
    read(R"({"kind":"Marker","name":"step 1","sourceKind":"Device","domain":"default","startNs":100,"endNs":200})");
    read(R"({"kind":"Marker","name":"step 2","sourceKind":"Device","domain":"default","startNs":150,"endNs":250})");
    stepAnalyser.EndBatch({true, false}, emit);
    read(R"({"kind":"Kernel","deviceId":0,"streamId":1,"startNs":210,"endNs":220})");
    stepAnalyser.EndBatch({true, false}, emit);
    ASSERT_EQ(steps.size(), 1U);
    read(R"({"kind":"Kernel","deviceId":0,"streamId":1,"startNs":170,"endNs":180})");
    stepAnalyser.Finish(true, emit);
    ASSERT_EQ(steps.size(), 2U);
    EXPECT_EQ(steps[1]->boundary.stepId, 2U);
    EXPECT_EQ(steps[1]->analysis->devices.at(0).computing, (Intervals{{170, 180}, {210, 220}}));
}

TEST_F(ProcessorTest, KeepsProcessingAfterLateRecords)
{
    StepDataAnalyser stepAnalyser(options);
    std::vector<StepDataPtr> steps;
    const EmitStepData emit = [&](StepDataPtr step) { steps.push_back(std::move(step)); };
    const auto read = [&](const char *line) { stepAnalyser.ProcessLine({{}, 1, line}, emit); };
    const char *first =
        R"({"kind":"Marker","name":"step 1","sourceKind":"Device","domain":"default","startNs":100,"endNs":200})";
    read(first);
    stepAnalyser.EndBatch({true, false}, emit);
    read(R"({"kind":"Kernel","deviceId":0,"streamId":1,"startNs":210,"endNs":220})");
    stepAnalyser.EndBatch({true, false}, emit);
    ASSERT_EQ(steps.size(), 1U);
    read(first);
    read(R"({"kind":"Kernel","deviceId":0,"streamId":1,"startNs":170,"endNs":200})");
    read(R"({"kind":"Marker","name":"step 2","sourceKind":"Host","domain":"default","startNs":198,"endNs":298})");
    read(R"({"kind":"Marker","name":"step 2","sourceKind":"Device","domain":"default","startNs":200,"endNs":300})");
    stepAnalyser.EndBatch({true, false}, emit);
    ASSERT_EQ(steps.size(), 1U);
    stepAnalyser.EndBatch({false, true}, emit);
    ASSERT_EQ(steps.size(), 1U);
    stepAnalyser.EndBatch({false, false}, emit);
    ASSERT_EQ(steps.size(), 2U);
    EXPECT_EQ(steps[1]->completion, StepCompletion::QuietBatch);
    EXPECT_EQ(steps[1]->boundary.stepId, 2U);
    ASSERT_EQ(steps[1]->events.size(), 3U);
    ASSERT_TRUE(steps[1]->hostBoundary);
    EXPECT_EQ(steps[1]->hostBoundary->startNs, 198U);
    EXPECT_EQ(steps[1]->analysis->devices.at(0).computing, (Intervals{{210, 220}}));
}

TEST_F(ProcessorTest, UsesSeparateHostAndDeviceWindowsForPairedSteps)
{
    StepDataAnalyser stepAnalyser(options);
    std::vector<StepDataPtr> steps;
    const EmitStepData emit = [&](StepDataPtr step) { steps.push_back(std::move(step)); };
    const auto read = [&](const char *line) { stepAnalyser.ProcessLine({{}, 1, line}, emit); };
    read(
        R"({"kind":"Marker","name":"step 1","sourceKind":"Host","domain":"default","id":18,"startNs":80,"endNs":180})");
    stepAnalyser.EndBatch({true, false}, emit);
    read(R"({"kind":"Marker","name":"after step","sourceKind":"Host","startNs":350,"endNs":360})");
    stepAnalyser.EndBatch({true, false}, emit);
    EXPECT_TRUE(steps.empty());
    read(
        R"({"kind":"Marker","name":"step 1","sourceKind":"Device","domain":"default","id":18,"startNs":100,"endNs":200})");
    read(
        R"({"kind":"Marker","name":"step 2","sourceKind":"Device","domain":"default","id":19,"startNs":200,"endNs":300})");
    read(
        R"({"kind":"Marker","name":"step 2","sourceKind":"Host","domain":"default","id":19,"startNs":180,"endNs":280})");
    read(R"({"kind":"Marker","name":"cpu","sourceKind":"Host","startNs":185,"endNs":195})");
    read(R"({"kind":"Kernel","name":"npu","deviceId":0,"streamId":1,"startNs":185,"endNs":195})");
    stepAnalyser.Finish(true, emit);
    ASSERT_EQ(steps.size(), 2U);
    EXPECT_EQ(steps[1]->boundary.startNs, 200U);
    ASSERT_TRUE(steps[1]->hostBoundary);
    EXPECT_EQ(steps[1]->hostBoundary->startNs, 180U);
    ASSERT_EQ(steps[0]->ownedEvents.size(), 1U);
    ASSERT_EQ(steps[1]->ownedEvents.size(), 1U);
    EXPECT_EQ(steps[0]->ownedEvents.front()->data.String("name"), "npu");
    EXPECT_EQ(steps[1]->ownedEvents.front()->data.String("name"), "cpu");
}

TEST_F(ProcessorTest, FallsBackToHostWindowWithoutDeviceMarker)
{
    StepDataAnalyser stepAnalyser(options);
    std::vector<StepDataPtr> steps;
    const EmitStepData emit = [&](StepDataPtr step) { steps.push_back(std::move(step)); };
    const auto read = [&](const char *line) { stepAnalyser.ProcessLine({{}, 1, line}, emit); };
    read(
        R"({"kind":"Marker","name":"step 1","sourceKind":"Host","domain":"default","id":18,"startNs":80,"endNs":180})");
    read(R"({"kind":"Marker","name":"cpu","sourceKind":"Host","startNs":85,"endNs":95})");
    stepAnalyser.EndBatch({true, false}, emit);
    stepAnalyser.EndBatch({false, false}, emit);
    EXPECT_TRUE(steps.empty());
    stepAnalyser.EndBatch({false, false}, emit);
    ASSERT_EQ(steps.size(), 1U);
    EXPECT_EQ(steps[0]->boundary.startNs, 80U);
    EXPECT_EQ(steps[0]->boundary.endNs, 180U);
    ASSERT_EQ(steps[0]->ownedEvents.size(), 1U);
    EXPECT_EQ(steps[0]->ownedEvents.front()->data.String("name"), "cpu");
}

TEST_F(ProcessorTest, DoesNotPairConflictingMarkerIds)
{
    StepDataAnalyser stepAnalyser(options);
    std::vector<StepDataPtr> steps;
    const EmitStepData emit = [&](StepDataPtr step) { steps.push_back(std::move(step)); };
    const auto read = [&](const char *line) { stepAnalyser.ProcessLine({{}, 1, line}, emit); };
    read(
        R"({"kind":"Marker","name":"step 1","sourceKind":"Host","domain":"default","id":18,"startNs":80,"endNs":180})");
    read(
        R"({"kind":"Marker","name":"step 1","sourceKind":"Device","domain":"default","id":19,"startNs":100,"endNs":200})");
    stepAnalyser.Finish(true, emit);
    ASSERT_EQ(steps.size(), 1U);
    EXPECT_FALSE(steps[0]->hostBoundary);
    EXPECT_EQ(steps[0]->boundary.startNs, 100U);
    ASSERT_EQ(steps[0]->events.size(), 1U);
    EXPECT_EQ(steps[0]->events.front()->data.String("sourceKind"), "Device");
}

TEST_F(ProcessorTest, FollowsAppendsAndRotatedFilesUntilStopped)
{
    const std::string active = "msmonitor_10_100_2.jsonl";
    Append(active, "{\"id\":");
    Processor processor(options, analyser, metrics, trace);
    unsigned polls = 0;
    analyser.onBatch = [&](const ReadBatch &batch)
    {
        switch (++polls)
        {
            case 1:
                EXPECT_TRUE(batch.hasPartialLine);
                EXPECT_TRUE(analyser.lines.empty());
                Append(active, "1}\n");
                Append("msmonitor_10_200_2.jsonl", "{\"id\":2}\n");
                break;
            case 2:
                EXPECT_TRUE(batch.hasData);
                EXPECT_FALSE(batch.hasPartialLine);
                EXPECT_EQ(analyser.lines.size(), 2U);
                break;
            case 3:
                EXPECT_FALSE(batch.hasData);
                processor.RequestStop();
                break;
        }
    };

    processor.Run();

    EXPECT_EQ(analyser.complete, false);
    EXPECT_EQ(analyser.lines, (std::vector<std::string>{"{\"id\":1}", "{\"id\":2}"}));
    EXPECT_EQ(metrics.steps, (std::vector<std::uint64_t>{1, 2}));
    EXPECT_EQ(trace.steps, metrics.steps);
}

TEST_F(ProcessorTest, TraceFailureUnblocksFullQueueAndKeepsMetricsAcrossPolls)
{
    const std::string active = "msmonitor_10_100_2.jsonl";
    Append(active, "{}\n{}\n{}\n{}\n");
    trace.onWrite = [] { throw std::runtime_error("trace sink failed"); };
    Processor processor(options, analyser, metrics, trace);
    unsigned polls = 0;
    analyser.onBatch = [&](const ReadBatch &)
    {
        if (++polls == 1)
        {
            Append(active, "{}\n");
        }
        else
        {
            processor.RequestStop();
        }
    };

    EXPECT_NO_THROW(processor.Run());
    EXPECT_TRUE(trace.discarded);
    EXPECT_EQ(trace.steps, std::vector<std::uint64_t>{1});
    EXPECT_EQ(metrics.steps, (std::vector<std::uint64_t>{1, 2, 3, 4, 5}));
}

TEST_F(ProcessorTest, TraceGroupFailureKeepsMetrics)
{
    Append("msmonitor_10_100_2.jsonl", "{}\n{}\n");
    trace.onGroups = [] { throw std::runtime_error("trace groups failed"); };
    Processor processor(options, analyser, metrics, trace);
    processor.PublishGroups({});
    analyser.onBatch = [&](const ReadBatch &) { processor.RequestStop(); };

    EXPECT_NO_THROW(processor.Run());
    EXPECT_TRUE(trace.discarded);
    EXPECT_TRUE(trace.steps.empty());
    EXPECT_EQ(metrics.steps, (std::vector<std::uint64_t>{1, 2}));
}

TEST_F(ProcessorTest, FlushAcknowledgesEachGenerationOnlyAfterBothWritersReturn)
{
    Processor processor(options, analyser, metrics, trace);
    std::atomic<unsigned> traceCalls{0}, metricCalls{0};
    std::promise<void> releaseTrace, releaseMetric;
    trace.onFlush = [&]
    {
        if (++traceCalls == 1)
        {
            EXPECT_EQ(releaseTrace.get_future().wait_for(5s), std::future_status::ready);
        }
    };
    metrics.onFlush = [&]
    {
        if (++metricCalls == 2)
        {
            EXPECT_EQ(releaseMetric.get_future().wait_for(5s), std::future_status::ready);
        }
    };
    processor.RequestOutputFlush(1);
    auto worker = std::async(std::launch::async, [&] { processor.Run(); });
    EXPECT_TRUE(WaitFor([&] { return traceCalls == 1; }));
    processor.RequestOutputFlush(2);
    // Metric reached its second flush while Trace is still inside the first.
    EXPECT_TRUE(WaitFor([&] { return metricCalls == 2; }));
    EXPECT_FALSE(processor.FlushComplete(1));
    releaseTrace.set_value();
    EXPECT_TRUE(WaitFor([&] { return traceCalls == 2 && processor.FlushComplete(1); }));
    EXPECT_FALSE(processor.FlushComplete(2));
    releaseMetric.set_value();
    EXPECT_TRUE(WaitFor([&] { return processor.FlushComplete(2); }));
    processor.RequestStop();
    worker.get();
    EXPECT_FALSE(processor.TraceFailed());
}

TEST_F(ProcessorTest, FailedTraceStillWaitsForMetricBeforeAcknowledgingFlush)
{
    Append("msmonitor_10_100_2.jsonl", "{}\n");
    Processor processor(options, analyser, metrics, trace);
    std::promise<void> releaseMetric;
    metrics.onExport = [&](const StepDataOutput &)
    { EXPECT_EQ(releaseMetric.get_future().wait_for(5s), std::future_status::ready); };
    trace.onFlush = [] { throw std::runtime_error("trace flush failed"); };
    processor.RequestOutputFlush(1);
    auto worker = std::async(std::launch::async, [&] { processor.Run(); });
    EXPECT_TRUE(WaitFor([&] { return processor.TraceFailed(); }));
    EXPECT_FALSE(processor.FlushComplete(1));
    releaseMetric.set_value();
    EXPECT_TRUE(WaitFor([&] { return processor.FlushComplete(1); }));
    processor.RequestStop();
    worker.get();
    EXPECT_TRUE(processor.TraceFailed());
    EXPECT_EQ(metrics.steps, std::vector<std::uint64_t>{1});
}

TEST_F(ProcessorTest, TraceFlushFailureIsNotRetriedAtShutdown)
{
    Append("msmonitor_10_100_2.jsonl", "{}\n");
    unsigned flushes = 0;
    trace.onFlush = [&]
    {
        ++flushes;
        throw std::runtime_error("trace flush failed");
    };
    Processor processor(options, analyser, metrics, trace);
    processor.RequestOutputFlush(1);
    analyser.onBatch = [&](const ReadBatch &) { processor.RequestStop(); };

    EXPECT_NO_THROW(processor.Run());
    EXPECT_TRUE(trace.discarded);
    EXPECT_EQ(flushes, 1U);
    EXPECT_EQ(metrics.steps, std::vector<std::uint64_t>{1});
}

TEST_F(ProcessorTest, PropagatesTraceFailureWhenMetricsDisabled)
{
    options.enableMetric = false;
    Append("msmonitor_10_100_2.jsonl", "{}\n");
    trace.onWrite = [] { throw std::runtime_error("trace sink failed"); };
    Processor processor(options, analyser, metrics, trace);
    analyser.onBatch = [&](const ReadBatch &) { processor.RequestStop(); };
    EXPECT_THROW(processor.Run(), std::runtime_error);
    EXPECT_STREQ(processor.FailureStage(), "trace export");
}

TEST_F(ProcessorTest, PropagatesExporterFailureWithBoundedQueues)
{
    Append("msmonitor_10_100_2.jsonl", "{}\n{}\n{}\n{}\n");
    metrics.onExport = [](const StepDataOutput &) { throw std::runtime_error("metric sink failed"); };
    Processor processor(options, analyser, metrics, trace);

    try
    {
        processor.Run();
        FAIL() << "Expected the worker error";
    }
    catch (const std::runtime_error &error)
    {
        EXPECT_STREQ(error.what(), "metric sink failed");
        EXPECT_STREQ(processor.FailureStage(), "metric export");
    }
}

TEST_F(ProcessorTest, StopFromAnotherThreadWakesPollingReader)
{
    options.pollInterval = 3s;
    Append("msmonitor_10_100_2.jsonl", "{}\n");
    Processor processor(options, analyser, metrics, trace);
    std::promise<void> firstBatch;
    auto batchReady = firstBatch.get_future();
    unsigned polls = 0;
    analyser.onBatch = [&](const ReadBatch &)
    {
        if (++polls == 1)
        {
            firstBatch.set_value();
        }
        else
        {
            processor.RequestStop();
        }
    };
    auto run = std::async(std::launch::async, [&] { processor.Run(); });
    const auto batchStatus = batchReady.wait_for(1s);
    if (batchStatus == std::future_status::ready)
    {
        // Give Run time to enter the timed wait after the callback returns.
        std::this_thread::sleep_for(30ms);
    }
    processor.RequestStop();

    EXPECT_EQ(batchStatus, std::future_status::ready);
    EXPECT_EQ(run.wait_for(1s), std::future_status::ready);
    run.get();
    EXPECT_EQ(polls, 1U);
    EXPECT_EQ(metrics.steps, std::vector<std::uint64_t>{1});
    EXPECT_EQ(trace.steps, metrics.steps);
}

TEST_F(ProcessorTest, StopReadsLinesCompletedSinceTheLastPoll)
{
    const std::string file = "msmonitor_10_100_2.jsonl";
    Append(file, "first\npar");
    Processor processor(options, analyser, metrics, trace);
    analyser.onBatch = [&](const ReadBatch &)
    {
        Append(file, "tial\nlast\nunfinished");
        processor.RequestStop();
    };
    processor.Run();
    EXPECT_EQ(analyser.lines, (std::vector<std::string>{"first", "partial", "last"}));
    EXPECT_EQ(metrics.steps, (std::vector<std::uint64_t>{1, 2, 3}));
    EXPECT_EQ(trace.steps, metrics.steps);
    EXPECT_EQ(analyser.complete, false);
}

TEST_F(ProcessorTest, StopsWithPartialTailAndDrainsCompleteLines)
{
    Append("msmonitor_10_100_2.jsonl", "{}\n{\"id\":");
    Processor processor(options, analyser, metrics, trace);
    analyser.onBatch = [&](const ReadBatch &batch)
    {
        EXPECT_TRUE(batch.hasPartialLine);
        processor.RequestStop();
    };

    processor.Run();

    EXPECT_EQ(analyser.complete, false);
    EXPECT_EQ(analyser.lines, std::vector<std::string>{"{}"});
    EXPECT_EQ(metrics.steps, std::vector<std::uint64_t>{1});
    EXPECT_EQ(trace.steps, metrics.steps);
}

TEST_F(ProcessorTest, CollectStopConsumesUnterminatedJsonOnceAndKeepsReadOffsets)
{
    Append("msmonitor_10_100_2.jsonl", "{\"id\":1}\n{\"id\":2}\r");
    Processor processor(options, analyser, metrics, trace);
    unsigned polls = 0;
    analyser.onBatch = [&](const ReadBatch &batch)
    {
        if (++polls == 1)
        {
            EXPECT_TRUE(batch.hasPartialLine);
            EXPECT_EQ(analyser.lines.size(), 1U);
            Append("msmonitor_10_200_2.jsonl", "{\"id\":3}\n");
            processor.RequestOutputFlush(1);
        }
        else
        {
            EXPECT_FALSE(batch.hasPartialLine);
            EXPECT_FALSE(batch.incompleteTail);
            processor.RequestStop();
        }
    };

    processor.Run();

    EXPECT_TRUE(processor.FlushComplete(1));
    EXPECT_EQ(analyser.lines, (std::vector<std::string>{"{\"id\":1}", "{\"id\":2}", "{\"id\":3}"}));
    EXPECT_EQ(metrics.steps, (std::vector<std::uint64_t>{1, 2, 3}));
    EXPECT_EQ(trace.steps, metrics.steps);
}

TEST_F(ProcessorTest, CollectStopWaitsForSplitRecordAndExportsEachLineOnce)
{
    options.emptyPollGrace = 1h;
    const std::string file = "msmonitor_10_100_2.jsonl";
    // Reproduce a 224-byte record split at byte 119, with the suffix starting in the name.
    const auto prefix = "{\"name\":\"" + std::string(110, 'a');
    const auto suffix = "6_" + std::string(101, 'b') + "\"}";
    Append(file, prefix);
    Processor processor(options, analyser, metrics, trace);
    processor.RequestOutputFlush(1);
    unsigned polls = 0;
    analyser.onBatch = [&](const ReadBatch &batch)
    {
        EXPECT_FALSE(batch.incompleteTail);
        EXPECT_FALSE(analyser.complete.has_value());
        if (++polls <= 2)
        {
            EXPECT_TRUE(batch.hasPartialLine);
            EXPECT_TRUE(analyser.lines.empty());
            EXPECT_FALSE(processor.FlushComplete(1));
            if (polls == 2)
            {
                Append(file, suffix + "\n{}\n");
            }
            return;
        }
        EXPECT_FALSE(batch.hasPartialLine);
        processor.RequestStop();
    };
    processor.Run();
    EXPECT_TRUE(processor.FlushComplete(1));
    EXPECT_EQ(analyser.lines, (std::vector<std::string>{prefix + suffix, "{}"}));
    EXPECT_EQ(metrics.steps, (std::vector<std::uint64_t>{1, 2}));
    EXPECT_EQ(trace.steps, metrics.steps);
}

TEST_F(ProcessorTest, SkipsOversizedLinesAcrossReadsAndKeepsLineNumbers)
{
    options.maxLineBytes = 8;
    options.readChunkBytes = 16;
    JsonlReader reader(options);
    const std::string file = "msmonitor_10_100_2.jsonl";
    Append(file, "0123456789\n0123456789");
    std::vector<std::uintmax_t> lines;
    const auto consume = [&](const JsonlLine &line)
    {
        EXPECT_EQ(line.text, "{}");
        lines.push_back(line.lineNumber);
    };
    EXPECT_FALSE(reader.Poll(consume, true).hasPartialLine);
    Append(file, "{}\n{}\n");
    EXPECT_FALSE(reader.Poll(consume, true).hasPartialLine);
    EXPECT_EQ(lines, (std::vector<std::uintmax_t>{3}));
}

TEST_F(ProcessorTest, LateAppendCompletesReportedTailAtOriginalLineNumber)
{
    const std::string file = "msmonitor_10_100_2.jsonl";
    Append(file, "{\"id\":");
    JsonlReader reader(options);
    std::vector<std::string> lines;
    const auto consume = [&](const JsonlLine &line)
    {
        EXPECT_EQ(line.lineNumber, 1U);
        lines.emplace_back(line.text);
    };
    EXPECT_TRUE(reader.Poll(consume, true).hasPartialLine);
    EXPECT_TRUE(reader.Poll(consume, true).incompleteTail);
    EXPECT_TRUE(lines.empty());
    Append(file, "42}\n");
    EXPECT_FALSE(reader.Poll(consume, true).incompleteTail);
    ASSERT_EQ(lines.size(), 1U);
    EXPECT_EQ(lines.front(), "{\"id\":42}");
}

TEST_F(ProcessorTest, CollectStopDrainsDespiteTruncatedTailAndAcceptsNextCollection)
{
    Append("msmonitor_10_100_2.jsonl",
           R"({"kind":"Marker","name":"step 1","sourceKind":"Host","domain":"default","startNs":1,"endNs":2})"
           "\n{\"kind\":");
    // Expire the reader's grace on the next poll while the analyser still waits for the step.
    auto analyserOptions = options;
    analyserOptions.emptyPollGrace = 1h;
    StepDataAnalyser stepAnalyser(analyserOptions);
    Processor processor(options, stepAnalyser, metrics, trace);
    metrics.onExport = [](const StepDataOutput &step)
    { EXPECT_EQ(step.completion, step.boundary.stepId == 1 ? StepCompletion::Stopped : StepCompletion::EndOfInput); };
    processor.RequestOutputFlush(1);
    auto worker = std::async(std::launch::async, [&] { processor.Run(); });
    EXPECT_TRUE(WaitFor([&] { return processor.FlushComplete(1); }));
    processor.RequestOutputFlush(2);
    EXPECT_TRUE(WaitFor([&] { return processor.FlushComplete(2); }));
    Append("msmonitor_10_200_2.jsonl",
           R"({"kind":"Marker","name":"step 2","sourceKind":"Host","domain":"default","startNs":2,"endNs":3})"
           "\n"
           R"({"kind":"rank_device_map","rank":2,"device":[0]})");
    processor.RequestOutputFlush(3);
    EXPECT_TRUE(WaitFor([&] { return processor.FlushComplete(3); }));
    processor.RequestStop();
    worker.get();

    EXPECT_EQ(metrics.steps, (std::vector<std::uint64_t>{1, 2}));
    EXPECT_EQ(trace.steps, metrics.steps);
}

TEST_F(ProcessorTest, ContinuesWhenRotationRemovesAnUnreadFile)
{
    Append("msmonitor_10_100_2.jsonl", "{}\n");
    const std::string removed = "msmonitor_10_200_2.jsonl";
    Append(removed, "removed\n");
    Append("msmonitor_10_300_2.jsonl", "{\"id\":3}\n");
    Processor processor(options, analyser, metrics, trace);
    analyser.onLine = [&]
    {
        if (analyser.lines.size() == 1)
        {
            EXPECT_TRUE(std::filesystem::remove(options.inputDir / removed));
        }
    };
    analyser.onBatch = [&](const ReadBatch &batch)
    {
        EXPECT_TRUE(batch.hasPartialLine);
        processor.RequestStop();
    };

    processor.Run();

    EXPECT_EQ(analyser.lines, (std::vector<std::string>{"{}", "{\"id\":3}"}));
    EXPECT_EQ(metrics.steps, (std::vector<std::uint64_t>{1, 2}));
    EXPECT_EQ(trace.steps, metrics.steps);
}

TEST_F(ProcessorTest, RetiresDeletedCursorWhileKeepingActiveOffset)
{
    const std::string retired = "msmonitor_10_100_2.jsonl";
    const std::string active = "msmonitor_10_200_2.jsonl";
    Append(retired, "{\"old\":1}\n");
    Append(active, "{}\n");
    Processor processor(options, analyser, metrics, trace);
    unsigned polls = 0;
    analyser.onBatch = [&](const ReadBatch &)
    {
        if (++polls == 1)
        {
            EXPECT_TRUE(std::filesystem::remove(options.inputDir / retired));
        }
        else if (polls == 2)
        {
            Append(active, "{}\n");
            Append(retired, "{}\n");
        }
        else
        {
            processor.RequestStop();
        }
    };
    processor.Run();
    EXPECT_EQ(analyser.lines, (std::vector<std::string>{"{\"old\":1}", "{}", "{}", "{}"}));
}

TEST_F(ProcessorTest, RestartsCursorWhenUnreadFileDisappearsAndIsRecreatedInSamePoll)
{
    const std::string earlier = "msmonitor_10_100_2.jsonl";
    const std::string replaced = "msmonitor_10_200_2.jsonl";
    Append(replaced, "{\"id\":1}\n{\"id\":");
    Processor processor(options, analyser, metrics, trace);
    unsigned polls = 0;
    analyser.onBatch = [&](const ReadBatch &batch)
    {
        switch (++polls)
        {
            case 1:
                EXPECT_TRUE(batch.hasPartialLine);
                Append(earlier, "{\"remove\":true}\n");
                Append(replaced, "2}\n");
                Append("msmonitor_10_300_2.jsonl", "{\"recreate\":true}\n");
                break;
            case 2:
                EXPECT_TRUE(batch.hasPartialLine);
                break;
            default:
                EXPECT_FALSE(batch.hasPartialLine);
                processor.RequestStop();
                break;
        }
    };
    analyser.onLine = [&]
    {
        if (analyser.lines.back() == "{\"remove\":true}")
        {
            EXPECT_TRUE(std::filesystem::remove(options.inputDir / replaced));
        }
        else if (analyser.lines.back() == "{\"recreate\":true}")
        {
            Append(replaced, "{\"replacement\":12345}\n");
        }
    };

    processor.Run();

    EXPECT_EQ(analyser.lines, (std::vector<std::string>{"{\"id\":1}", "{\"remove\":true}", "{\"recreate\":true}",
                                                        "{\"replacement\":12345}"}));
}
}  // namespace
}  // namespace msmonitor::process

int main(int argc, char **argv)
{
    google::InitGoogleLogging(argv[0]);
    ::testing::InitGoogleTest(&argc, argv);
    return RUN_ALL_TESTS();
}
