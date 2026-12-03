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
#pragma once

#include <cstdint>
#include <map>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

namespace msmonitor::process
{
class RemoteWriteError final : public std::runtime_error
{
   public:
    using std::runtime_error::runtime_error;
};

struct MetricSample
{
    std::string name;
    std::map<std::string, std::string> labels;
    double value;
    std::int64_t timestampMs;
};

// Prometheus Remote Write 1.0: protobuf WriteRequest + Snappy block + HTTP POST.
// Transport is optional at build time; the metric core has no HTTP dependency.
class PrometheusRemoteWrite final
{
   public:
    explicit PrometheusRemoteWrite(std::string url, std::string token = {}, std::string caFile = {});
    ~PrometheusRemoteWrite();
    void Write(const std::vector<MetricSample> &samples);

   private:
    struct Connection;
    std::unique_ptr<Connection> connection_;
};
}  // namespace msmonitor::process
