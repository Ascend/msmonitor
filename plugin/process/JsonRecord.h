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

#include <yyjson.h>

#include <cstdint>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>

namespace msmonitor::process
{
// The document owns all decoded strings until the last consumer releases the StepEvent.
class JsonRecord
{
   public:
    struct Invalid final : std::runtime_error
    {
        using std::runtime_error::runtime_error;
    };

    using Document = std::unique_ptr<yyjson_doc, decltype(&yyjson_doc_free)>;

    static Document Parse(std::string_view text)
    {
        yyjson_read_err error{};
        return Read(text, error);
    }

    explicit JsonRecord(std::string_view text) : doc_(nullptr, yyjson_doc_free)
    {
        yyjson_read_err error{};
        doc_ = Read(text, error);
        if (!doc_)
        {
            throw Invalid("invalid JSON at byte " + std::to_string(error.pos) + ": " +
                          (error.msg ? error.msg : "unknown error"));
        }
        if (!yyjson_is_obj(Root()))
        {
            throw Invalid("expected a JSON object");
        }
    }

    const yyjson_val *Root() const { return yyjson_doc_get_root(doc_.get()); }
    const yyjson_val *Get(const char *key) const { return yyjson_obj_get(Root(), key); }

    std::string_view StringView(const char *key, std::optional<std::string_view> fallback = {}) const
    {
        const auto value = Get(key);
        if (!value && fallback)
        {
            return *fallback;
        }
        if (!yyjson_is_str(value))
        {
            throw Invalid(std::string("missing or invalid string: ") + key);
        }
        return {yyjson_get_str(value), yyjson_get_len(value)};
    }

    std::string String(const char *key, std::optional<std::string_view> fallback = {}) const
    {
        return std::string(StringView(key, fallback));
    }

    std::uint64_t Uint(const char *key, std::optional<std::uint64_t> fallback = {}) const
    {
        const auto value = Get(key);
        if (!value && fallback)
        {
            return *fallback;
        }
        if (!yyjson_is_uint(value))
        {
            throw Invalid(std::string("missing or invalid unsigned integer: ") + key);
        }
        return yyjson_get_uint(value);
    }

   private:
    static Document Read(std::string_view text, yyjson_read_err &error)
    {
        // yyjson leaves the input unchanged without YYJSON_READ_INSITU.
        auto *doc = yyjson_read_opts(const_cast<char *>(text.data()), text.size(), YYJSON_READ_NOFLAG, nullptr, &error);
        if (!doc && error.code == YYJSON_READ_ERROR_MEMORY_ALLOCATION)
        {
            throw std::bad_alloc();
        }
        return Document(doc, yyjson_doc_free);
    }

    Document doc_;
};
}  // namespace msmonitor::process
