/*
 * Copyright (c) 2025 Huawei Technologies Co.,Ltd.
 * MindStudio is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *          http://license.coscl.org.cn/MulanPSL2
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 */
#ifndef SINGLETON_H
#define SINGLETON_H
#include <memory>

namespace dynolog_npu
{
namespace ipc_monitor
{

template <typename T>
class Singleton
{
   public:
    static T *GetInstance() noexcept(std::is_nothrow_constructible<T>::value)
    {
        static T instance;
        return &instance;
    }

    virtual ~Singleton() = default;

   protected:
    explicit Singleton() = default;

   private:
    explicit Singleton(const Singleton &obj) = delete;
    Singleton &operator=(const Singleton &obj) = delete;
    explicit Singleton(Singleton &&obj) = delete;
    Singleton &operator=(Singleton &&obj) = delete;
};

}  // namespace ipc_monitor
}  // namespace dynolog_npu

#endif
