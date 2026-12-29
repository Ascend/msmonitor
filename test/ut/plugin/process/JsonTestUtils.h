// Copyright (c) 2026 Huawei Technologies Co.,Ltd.
// Licensed under Mulan PSL v2. See the repository license.
#pragma once

#include <nlohmann/json.hpp>

#include "ProcessTypes.h"

namespace msmonitor::process::test
{
inline StepEventPtr MakeEvent(std::uint64_t start, std::uint64_t end, const nlohmann::json &data)
{
    return std::make_shared<StepEvent>(StepEvent{start, end, JsonRecord(data.dump())});
}
}  // namespace msmonitor::process::test
