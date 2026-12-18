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
#include <cmath>
#include <iterator>
#include <numeric>
#include <stdexcept>

#include "MetricTypes.h"

namespace msmonitor::process
{
namespace
{
// Linear interpolation over an already sorted range; callers own sorting and validation.
double SortedQuantile(std::vector<double>::const_iterator begin, std::size_t size, double probability)
{
    const auto position = probability * (size - 1);
    const auto lower = static_cast<std::size_t>(position);
    return begin[lower] + (begin[std::min(lower + 1, size - 1)] - begin[lower]) * (position - lower);
}

std::vector<double> CalculateDensity(const std::vector<double> &logs, double bandwidth)
{
    std::vector<double> density(MetricConstants::KdeGrid, 0);
    const auto spacing = (logs.back() - logs.front()) / (density.size() - 1);
    // Weight equal durations directly from the sorted runs, without a separate frequency table.
    for (std::size_t first = 0; first < logs.size();)
    {
        auto end = first + 1;
        while (end < logs.size() && logs[end] == logs[first])
        {
            ++end;
        }
        for (std::size_t i = 0; i < density.size(); ++i)
        {
            const auto x = logs.front() + i * spacing;
            const auto z = (x - logs[first]) / bandwidth;
            density[i] += (end - first) * std::exp(-0.5 * z * z);
        }
        first = end;
    }
    return density;
}

std::vector<std::size_t> FindClusterCuts(const std::vector<double> &logs, double bandwidth)
{
    std::vector<std::size_t> cuts{0};
    if (logs.size() < MetricConstants::MinKdeSamples || bandwidth <= MetricConstants::MinSigma)
    {
        return cuts;
    }
    const auto density = CalculateDensity(logs, bandwidth);
    auto leftPeaks = density;
    auto rightPeaks = density;
    std::partial_sum(density.begin(), density.end(), leftPeaks.begin(),
                     [](double left, double right) { return std::max(left, right); });
    std::partial_sum(density.rbegin(), density.rend(), rightPeaks.rbegin(),
                     [](double left, double right) { return std::max(left, right); });
    const auto spacing = (logs.back() - logs.front()) / (density.size() - 1);
    auto previous = logs.front() - bandwidth;
    for (std::size_t i = 1; i + 1 < density.size(); ++i)
    {
        if (!(density[i] < density[i - 1] && density[i] <= density[i + 1]))
        {
            continue;
        }
        const auto x = logs.front() + i * spacing;
        const auto index = static_cast<std::size_t>(std::upper_bound(logs.begin(), logs.end(), x) - logs.begin());
        if (std::min(leftPeaks[i - 1], rightPeaks[i + 1]) - density[i] <
                MetricConstants::ValleyProminence * leftPeaks.back() ||
            x - previous < MetricConstants::ValleySpacing * bandwidth ||
            index - cuts.back() < MetricConstants::MinClusterSamples ||
            logs.size() - index < MetricConstants::MinClusterSamples)
        {
            continue;
        }
        cuts.push_back(index);
        previous = x;
    }
    return cuts;
}
}  // namespace

OperatorStatistics SummariseDurations(std::vector<double> &samples)
{
    if (samples.empty())
    {
        throw std::invalid_argument("empty operator duration samples");
    }
    if (!std::is_sorted(samples.begin(), samples.end()))
    {
        std::sort(samples.begin(), samples.end());
    }
    const auto total = std::accumulate(samples.begin(), samples.end(), 0.0);
    return {samples.size(),
            total,
            total / samples.size(),
            samples.front(),
            samples.back(),
            SortedQuantile(samples.begin(), samples.size(), 0.5),
            SortedQuantile(samples.begin(), samples.size(), 0.99)};
}

double Quantile(std::vector<double> values, double probability)
{
    if (values.empty() || !std::isfinite(probability) || probability < 0 || probability > 1)
    {
        throw std::invalid_argument("invalid quantile input");
    }
    std::sort(values.begin(), values.end());
    return SortedQuantile(values.begin(), values.size(), probability);
}

std::vector<KernelCluster> ClusterDurations(const std::vector<double> &durations)
{
    // SummariseDurations already sorted the metric samples. Copy only if filtering or sorting is necessary.
    const auto valid = [](double value) { return value > 0 && std::isfinite(value); };
    const bool reuse = std::all_of(durations.begin(), durations.end(), valid) &&
                       std::is_sorted(durations.begin(), durations.end());
    std::vector<double> filtered;
    if (!reuse)
    {
        filtered.reserve(durations.size());
        std::copy_if(durations.begin(), durations.end(), std::back_inserter(filtered), valid);
        std::sort(filtered.begin(), filtered.end());
    }
    const auto &sorted = reuse ? durations : filtered;
    if (sorted.empty())
    {
        return {};
    }
    if (sorted.front() == sorted.back())
    {
        const auto value = sorted.front();
        return {{sorted.size(), value, value, value, value}};
    }
    std::vector<double> logs;
    logs.reserve(sorted.size());
    for (const auto value : sorted)
    {
        logs.push_back(std::log(value));
    }
    const auto mean = std::accumulate(logs.begin(), logs.end(), 0.0) / logs.size();
    double variance = 0;
    for (const auto value : logs)
    {
        variance += (value - mean) * (value - mean);
    }
    const auto bandwidth = 1.06 * std::sqrt(variance / logs.size()) * std::pow(logs.size(), -0.2);
    auto cuts = FindClusterCuts(logs, bandwidth);
    cuts.push_back(sorted.size());
    std::vector<KernelCluster> result;
    for (std::size_t i = 1; i < cuts.size(); ++i)
    {
        const auto begin = sorted.begin() + cuts[i - 1];
        const auto size = cuts[i] - cuts[i - 1];
        result.push_back(
            {size, SortedQuantile(begin, size, 0.5), SortedQuantile(begin, size, 0.99), *begin, sorted[cuts[i] - 1]});
    }
    return result;
}
}  // namespace msmonitor::process
