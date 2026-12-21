/*
 * -------------------------------------------------------------------------
 * This file is part of the MindStudio project.
 * Copyright (c) 2026 Huawei Technologies Co.,Ltd.
 *
 * MindStudio is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *
 *          http://license.coscl.org.cn/MulanPSL2
 *
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 * -------------------------------------------------------------------------
 */
#include <glog/logging.h>
#include <pybind11/pybind11.h>

#include <exception>
#include <memory>
#include <string>

#include "bindings_output.h"
#include "ipc_monitor/NpuIpcServer.h"
#include "process/ProcessRunner.h"

namespace py = pybind11;

namespace
{
// The Python side passes a snake_case dict; defaults are applied uniformly here, and missing keys do not
// affect startup.
std::string DictString(const py::dict& config, const char* key)
{
    return config.contains(key) && !config[key].is_none() ? config[key].cast<std::string>() : std::string();
}

int DictInt(const py::dict& config, const char* key, int fallback)
{
    return config.contains(key) && !config[key].is_none() ? config[key].cast<int>() : fallback;
}

bool DictBool(const py::dict& config, const char* key, bool fallback)
{
    return config.contains(key) && !config[key].is_none() ? config[key].cast<bool>() : fallback;
}

// IPC server used by the collector process of the msmonitor CLI, same protocol as IpcClient on the PTA side
std::unique_ptr<dynolog_npu::ipc_monitor::NpuIpcServer> g_ipcServer;
}  // namespace

PYBIND11_MODULE(msmonitor_cli_C, m)
{
    // ---- IPC server: the msmonitor CLI collector interacts with the PTA monitor process through it ----
    m.def(
        "serve_start",
        [](const std::string& name) -> bool
        {
            try
            {
                // Release the old instance first, ensuring only one instance holds the same socket path at a time.
                g_ipcServer.reset();
                g_ipcServer = std::make_unique<dynolog_npu::ipc_monitor::NpuIpcServer>(name);
                return true;
            }
            catch (const std::exception& e)
            {
                // The specific failure reason (in use, unlink/bind failure, etc.) is only available here and
                // must be logged.
                LOG(ERROR) << "failed to start ipc server: " << e.what();
                g_ipcServer.reset();
                return false;
            }
        },
        py::arg("name") = "dynolog");
    // Returns (type, payload, src); returns None when there is no message
    m.def("serve_poll",
          []() -> py::object
          {
              if (!g_ipcServer)
              {
                  return py::none();
              }
              std::string type;
              std::string payload;
              std::string src;
              if (!g_ipcServer->PollOnce(type, payload, src))
              {
                  return py::none();
              }
              return py::make_tuple(type, py::bytes(payload), src);
          });
    m.def(
        "serve_reply", [](const std::string& src, const std::string& type, const std::string& payload) -> bool
        { return g_ipcServer ? g_ipcServer->Reply(src, type, payload) : false; }, py::arg("src"), py::arg("type"),
        py::arg("payload"));
    m.def("serve_stop", []() -> void { g_ipcServer.reset(); });
    m.def("serve_name", []() -> std::string { return g_ipcServer ? g_ipcServer->Name() : std::string(); });

    // ---- Data processing: invoked by the Python subprocess; C++ starts a thread per rank and calls Processor ----
    m.def(
        "process_start",
        [](const py::dict& config) -> bool
        {
            msmonitor::process_runner::RunnerConfig cfg;
            cfg.inputDir = DictString(config, "input_dir");
            cfg.traceDir = DictString(config, "trace_dir");
            cfg.jobId = DictString(config, "job_id");
            msmonitor::bindings::ConfigureOutput(config, cfg);
            cfg.traceStepsPerFile = DictInt(config, "trace_steps_per_file", cfg.traceStepsPerFile);
            cfg.traceKeepFiles = DictInt(config, "trace_keep_files", cfg.traceKeepFiles);
            cfg.metricStepsPerFile = DictInt(config, "metric_step_per_file", cfg.metricStepsPerFile);
            cfg.remoteWriteUrl = DictString(config, "remote_write_url");
            cfg.tokenFile = DictString(config, "token_file");
            cfg.caFile = DictString(config, "ca_file");
            cfg.enableTrace = DictBool(config, "enable_trace", true);
            cfg.enableMetric = DictBool(config, "enable_metric", true);
            return msmonitor::process_runner::Start(cfg);
        },
        py::arg("config"));
    m.def("process_request_output_flush", &msmonitor::process_runner::RequestOutputFlush);
    m.def("process_poll_output_flush", &msmonitor::process_runner::PollOutputFlush);
    m.def("process_poll_group_request", &msmonitor::process_runner::PollGroupRequest);
    // Joining workers while holding the GIL would deadlock their last output callbacks.
    m.def("process_stop", &msmonitor::process_runner::Stop, py::call_guard<py::gil_scoped_release>());
}
