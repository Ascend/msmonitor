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

#ifndef IPC_MONITOR_YYJSON_DOC_H
#define IPC_MONITOR_YYJSON_DOC_H

#include <yyjson.h>

#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <string>
#include <string_view>
#include <utility>

#include "Likely.h"

class YYJsonDoc
{
   private:
    using DocPtr = std::unique_ptr<yyjson_mut_doc, void (*)(yyjson_mut_doc*)>;

   public:
    YYJsonDoc() : doc_(yyjson_mut_doc_new(nullptr), &yyjson_mut_doc_free)
    {
        if (doc_)
        {
            root_ = yyjson_mut_obj(doc_.get());
            if (root_)
            {
                yyjson_mut_doc_set_root(doc_.get(), root_);
            }
        }
        valid_ = (root_ != nullptr);
    }
    ~YYJsonDoc() = default;

    YYJsonDoc(const YYJsonDoc& other) = delete;
    YYJsonDoc& operator=(const YYJsonDoc& other) = delete;

    YYJsonDoc(YYJsonDoc&& other) noexcept
        : doc_(std::move(other.doc_)),
          root_(std::exchange(other.root_, nullptr)),
          valid_(std::exchange(other.valid_, false))
    {
    }
    YYJsonDoc& operator=(YYJsonDoc&& other) noexcept
    {
        if (this != &other)
        {
            doc_ = std::move(other.doc_);
            root_ = std::exchange(other.root_, nullptr);
            valid_ = std::exchange(other.valid_, false);
        }
        return *this;
    }

    bool IsValid() const { return valid_; }

    YYJsonDoc& AddStr(const char* key, const std::string& value)
    {
        if (UNLIKELY(!valid_))
        {
            return *this;
        }
        auto str = yyjson_mut_strncpy(doc_.get(), value.c_str(), value.size());
        if (UNLIKELY(!str || !yyjson_mut_obj_add_val(doc_.get(), root_, key, str)))
        {
            valid_ = false;
        }
        return *this;
    }

    YYJsonDoc& AddStr(const char* key, std::string_view value)
    {
        if (UNLIKELY(!valid_))
        {
            return *this;
        }
        if (value.empty())
        {
            return AddStr(key, "");
        }
        auto str = yyjson_mut_strncpy(doc_.get(), value.data(), value.size());
        if (UNLIKELY(!str || !yyjson_mut_obj_add_val(doc_.get(), root_, key, str)))
        {
            valid_ = false;
        }
        return *this;
    }

    YYJsonDoc& AddStr(const char* key, const char* value)
    {
        if (UNLIKELY(!valid_))
        {
            return *this;
        }
        if (UNLIKELY(value == nullptr))
        {
            valid_ = false;
            return *this;
        }
        auto str = yyjson_mut_strcpy(doc_.get(), value);
        if (UNLIKELY(!str || !yyjson_mut_obj_add_val(doc_.get(), root_, key, str)))
        {
            valid_ = false;
        }
        return *this;
    }

    // Known-length C string.
    YYJsonDoc& AddStr(const char* key, const char* value, size_t len)
    {
        if (UNLIKELY(!valid_))
        {
            return *this;
        }
        if (UNLIKELY(value == nullptr))
        {
            valid_ = false;
            return *this;
        }
        auto str = yyjson_mut_strncpy(doc_.get(), value, len);
        if (UNLIKELY(!str || !yyjson_mut_obj_add_val(doc_.get(), root_, key, str)))
        {
            valid_ = false;
        }
        return *this;
    }

    // Null-safe C string; nullptr becomes "".
    YYJsonDoc& AddCStr(const char* key, const char* value)
    {
        if (UNLIKELY(value == nullptr))
        {
            return AddStr(key, "");
        }
        return AddStr(key, value, std::strlen(value));
    }

    YYJsonDoc& AddInt(const char* key, int64_t value)
    {
        if (UNLIKELY(!valid_))
        {
            return *this;
        }
        if (UNLIKELY(!yyjson_mut_obj_add_int(doc_.get(), root_, key, value)))
        {
            valid_ = false;
        }
        return *this;
    }

    YYJsonDoc& AddUint(const char* key, uint64_t value)
    {
        if (UNLIKELY(!valid_))
        {
            return *this;
        }
        if (UNLIKELY(!yyjson_mut_obj_add_uint(doc_.get(), root_, key, value)))
        {
            valid_ = false;
        }
        return *this;
    }

    YYJsonDoc& AddReal(const char* key, double value)
    {
        if (UNLIKELY(!valid_))
        {
            return *this;
        }
        if (UNLIKELY(!yyjson_mut_obj_add_real(doc_.get(), root_, key, value)))
        {
            valid_ = false;
        }
        return *this;
    }

    template <typename Container>
    YYJsonDoc& AddUintArray(const char* key, const Container& values)
    {
        if (UNLIKELY(!valid_))
        {
            return *this;
        }
        yyjson_mut_val* arr = yyjson_mut_arr(doc_.get());
        if (UNLIKELY(!arr))
        {
            valid_ = false;
            return *this;
        }
        for (const auto& v : values)
        {
            yyjson_mut_val* item = yyjson_mut_uint(doc_.get(), static_cast<uint64_t>(v));
            if (UNLIKELY(!item || !yyjson_mut_arr_append(arr, item)))
            {
                valid_ = false;
                return *this;
            }
        }
        if (UNLIKELY(!yyjson_mut_obj_add_val(doc_.get(), root_, key, arr)))
        {
            valid_ = false;
        }
        return *this;
    }

    // Returns malloc'ed buffer; caller frees. nullptr on invalid/failure.
    char* WriteRaw(size_t* len, yyjson_write_flag flag = YYJSON_WRITE_NOFLAG) const
    {
        if (UNLIKELY(!IsValid()))
        {
            return nullptr;
        }
        return yyjson_mut_write(doc_.get(), flag, len);
    }

    std::string Dump(yyjson_write_flag flag = YYJSON_WRITE_NOFLAG) const
    {
        size_t len = 0;
        std::unique_ptr<char, decltype(&std::free)> json(WriteRaw(&len, flag), &std::free);
        if (UNLIKELY(json == nullptr))
        {
            return "";
        }
        return std::string(json.get(), len);
    }

   private:
    DocPtr doc_;
    yyjson_mut_val* root_{nullptr};
    bool valid_{false};
};

#endif  // IPC_MONITOR_YYJSON_DOC_H
