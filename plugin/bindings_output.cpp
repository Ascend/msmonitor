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
#include "bindings_output.h"

#include <pybind11/functional.h>
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <cstdint>
#include <functional>
#include <ostream>
#include <streambuf>
#include <string>
#include <utility>
#include <vector>

#include "process/ProcessRunner.h"

namespace py = pybind11;

namespace msmonitor::bindings
{
namespace
{
// Stream JSON directly to the rank writer. Acquire the GIL per block, not per event.
class TraceBuffer final : public std::streambuf
{
   public:
    explicit TraceBuffer(py::handle write) : write_(write), buffer_(256 * 1024)
    {
        setp(buffer_.data(), buffer_.data() + buffer_.size());
    }

   protected:
    int sync() override
    {
        if (pptr() != pbase())
        {
            py::gil_scoped_acquire lock;
            write_(py::bytes(pbase(), pptr() - pbase()));
            setp(buffer_.data(), buffer_.data() + buffer_.size());
        }
        return 0;
    }

    int_type overflow(int_type ch) override
    {
        sync();
        if (!traits_type::eq_int_type(ch, traits_type::eof()))
        {
            sputc(traits_type::to_char_type(ch));
        }
        return traits_type::not_eof(ch);
    }

   private:
    py::handle write_;
    std::vector<char> buffer_;
};

py::cpp_function MakeRenderer(process::RenderTrace source)
{
    return py::cpp_function(
        [source = std::move(source)](py::function write)
        {
            py::gil_scoped_release release;
            TraceBuffer buffer(write);
            std::ostream output(&buffer);
            output.exceptions(std::ios::failbit | std::ios::badbit);
            source(output);
            output.flush();
        });
}
}  // namespace

void ConfigureOutput(const py::dict &config, process_runner::RunnerConfig &cfg)
{
    // pybind11's std::function wrapper also holds the GIL when workers copy or release the callback.
    if (config.contains("prepare_output"))
    {
        cfg.prepareOutput = config["prepare_output"].cast<decltype(cfg.prepareOutput)>();
    }
    if (config.contains("metric_write"))
    {
        using WriteMetric = std::function<void(std::int64_t, std::uint64_t, std::uint64_t, py::bytes)>;
        cfg.writeMetric = [write = config["metric_write"].cast<WriteMetric>()](
                              std::int64_t rank, std::uint64_t first, std::uint64_t last, const std::string &jsonl)
        {
            py::gil_scoped_acquire lock;
            write(rank, first, last, py::bytes(jsonl));
        };
    }
    if (config.contains("trace_write"))
    {
        using WriteTrace = std::function<void(std::int64_t, std::uint64_t, std::uint64_t, py::cpp_function)>;
        cfg.writeTrace = [write = config["trace_write"].cast<WriteTrace>()](
                             std::int64_t rank, std::uint64_t first, std::uint64_t last, process::RenderTrace source)
        {
            py::gil_scoped_acquire lock;
            write(rank, first, last, MakeRenderer(std::move(source)));
        };
    }
}
}  // namespace msmonitor::bindings
