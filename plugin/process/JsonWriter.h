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

#include <cstdlib>
#include <map>
#include <memory>
#include <ostream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <type_traits>

namespace msmonitor::process
{
// Build one output object at a time. Child objects and arrays share its allocator.
class JsonWriter
{
   public:
    using Value = yyjson_mut_val *;

    JsonWriter() : doc_(yyjson_mut_doc_new(nullptr), yyjson_mut_doc_free)
    {
        if (!doc_ || !(root_ = yyjson_mut_obj(doc_.get())))
        {
            throw std::bad_alloc();
        }
        yyjson_mut_doc_set_root(doc_.get(), root_);
    }

    Value Root() const { return root_; }

    Value Array(Value object, const char *key) { return Add(object, key, yyjson_mut_arr(doc_.get())); }

    Value AppendObject(Value array)
    {
        auto obj = yyjson_mut_obj(doc_.get());
        if (!yyjson_mut_arr_append(array, obj))
        {
            throw std::bad_alloc();
        }
        return obj;
    }

    Value Object(Value object, const char *key) { return Add(object, key, yyjson_mut_obj(doc_.get())); }

    template <typename T>
    void Set(Value object, const char *key, const T &value)
    {
        auto doc = doc_.get();
        if constexpr (std::is_same_v<T, bool>)
        {
            Add(object, key, yyjson_mut_bool(doc, value));
        }
        else if constexpr (std::is_floating_point_v<T>)
        {
            Add(object, key, yyjson_mut_real(doc, value));
        }
        else if constexpr (std::is_unsigned_v<T>)
        {
            Add(object, key, yyjson_mut_uint(doc, value));
        }
        else if constexpr (std::is_integral_v<T>)
        {
            Add(object, key, yyjson_mut_sint(doc, value));
        }
        else
        {
            const std::string_view text(value);
            Add(object, key, yyjson_mut_strncpy(doc, text.data(), text.size()));
        }
    }

    void SetGroups(Value target, const std::map<std::string, std::string> &names)
    {
        if (names.empty())
        {
            return;
        }
        auto groups = Object(target, "groups");
        for (const auto &[id, name] : names)
        {
            auto key = yyjson_mut_strncpy(doc_.get(), id.data(), id.size());
            auto value = yyjson_mut_strncpy(doc_.get(), name.data(), name.size());
            if (!yyjson_mut_obj_add(groups, key, value))
            {
                throw std::bad_alloc();
            }
        }
    }

    void SetArgs(Value target, const yyjson_val *args)
    {
        // Avoid cloning the event tree for typical records. Large records have no size limit here.
        char buffer[4096];
        const auto size = yyjson_val_write_buf(buffer, sizeof(buffer), args, 0, nullptr);
        Add(target, "args",
            size ? yyjson_mut_rawncpy(doc_.get(), buffer, size) : yyjson_val_mut_copy(doc_.get(), args));
    }

    void Write(std::ostream &out) const
    {
        char buffer[4096];
        size_t size = yyjson_mut_write_buf(buffer, sizeof(buffer), doc_.get(), 0, nullptr);
        if (size)
        {
            out.write(buffer, size);
            return;
        }
        const auto text = Encode(size);
        out.write(text.get(), size);
    }

    void AppendLineTo(std::string &out) const
    {
        size_t size = 0;
        const auto text = Encode(size);
        out.reserve(out.size() + size + 1);
        out.append(text.get(), size).push_back('\n');
    }

   private:
    Value Add(Value object, const char *key, Value value)
    {
        if (!yyjson_mut_obj_add_val(doc_.get(), object, key, value))
        {
            throw std::bad_alloc();
        }
        return value;
    }

    std::unique_ptr<char, decltype(&std::free)> Encode(size_t &size) const
    {
        auto text = yyjson_mut_write(doc_.get(), 0, &size);
        if (!text)
        {
            throw std::runtime_error("cannot encode JSON output");
        }
        return {text, &std::free};
    }

    std::unique_ptr<yyjson_mut_doc, decltype(&yyjson_mut_doc_free)> doc_;
    Value root_;
};
}  // namespace msmonitor::process
