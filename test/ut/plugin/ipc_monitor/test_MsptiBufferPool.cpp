/*
 * -------------------------------------------------------------------------
 * This file is part of the MindStudio project.
 * Copyright (c) 2026 Huawei Technologies Co.,Ltd.
 *
 * MindStudio is licensed under Mulan PSL v2.
 *
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *          http://license.coscl.org.cn/MulanPSL2
 *
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 * -------------------------------------------------------------------------
 */

#include <gtest/gtest.h>

#include <atomic>
#include <cstdint>
#include <thread>
#include <vector>

#include "plugin/ipc_monitor/utils/MsptiBufferPool.h"

using namespace dynolog_npu::ipc_monitor;

TEST(MsptiBufferPoolTest, AcquireReuseCapacityAndClear)
{
    MsptiBufferPool pool(64, 2);
    uint8_t *first = pool.Acquire();
    uint8_t *second = pool.Acquire();
    ASSERT_NE(first, nullptr);
    ASSERT_NE(second, nullptr);
    EXPECT_NE(first, second);
    EXPECT_EQ(pool.InUseCount(), 2u);
    EXPECT_EQ(pool.Acquire(), nullptr);  // 达到槽位上限

    pool.Release(first);
    pool.Release(nullptr);
    EXPECT_EQ(pool.InUseCount(), 1u);
    uint8_t *reused = pool.Acquire();
    EXPECT_EQ(reused, first);  // 优先复用已归还槽位

    pool.Release(reused);
    pool.Release(second);
    EXPECT_EQ(pool.InUseCount(), 0u);
    pool.Clear();
    EXPECT_EQ(pool.InUseCount(), 0u);

    uint8_t *afterClear = pool.Acquire();
    ASSERT_NE(afterClear, nullptr);
    pool.Release(afterClear);
}

TEST(MsptiBufferPoolTest, ReleaseValidationAndClearSkippedWhenInUse)
{
    MsptiBufferPool pool(64, 1);
    uint8_t *buffer = pool.Acquire();
    ASSERT_NE(buffer, nullptr);

    uint8_t unknown = 0;
    pool.Release(&unknown);  // 未知指针不改变池状态
    EXPECT_EQ(pool.InUseCount(), 1u);

    pool.Clear();  // 仍有在途 Buffer，跳过清理
    EXPECT_EQ(pool.InUseCount(), 1u);
    EXPECT_EQ(pool.Acquire(), nullptr);  // 原有 Buffer 仍占用唯一槽位

    pool.Release(buffer);
    EXPECT_EQ(pool.InUseCount(), 0u);
    pool.Release(buffer);  // 重复归还不改变池状态
    EXPECT_EQ(pool.InUseCount(), 0u);
}

TEST(MsptiBufferPoolTest, DeferredClearRunsAfterLastRelease)
{
    MsptiBufferPool pool(64, 2);
    uint8_t *first = pool.Acquire();
    uint8_t *second = pool.Acquire();
    ASSERT_NE(first, nullptr);
    ASSERT_NE(second, nullptr);
    first[0] = 0xAA;

    pool.Release(second);
    pool.Clear();  // 仍有在途 Buffer，记录待清理
    EXPECT_EQ(pool.InUseCount(), 1u);

    pool.Release(first);  // 最后一个 Buffer 归还后完成清理
    EXPECT_EQ(pool.InUseCount(), 0u);
    uint8_t *afterClear = pool.Acquire();
    ASSERT_NE(afterClear, nullptr);
    EXPECT_EQ(afterClear[0], 0);  // 清理后重新分配为零初始化内存
    pool.Release(afterClear);
}

TEST(MsptiBufferPoolTest, CancelPendingClearKeepsSlotsForNextRound)
{
    MsptiBufferPool pool(64, 1);
    uint8_t *buffer = pool.Acquire();
    ASSERT_NE(buffer, nullptr);
    buffer[0] = 0x5A;

    pool.Clear();               // 记录待清理
    pool.CancelPendingClear();  // 新一轮采集开始，取消旧清理请求
    pool.Release(buffer);

    uint8_t *reused = pool.Acquire();
    EXPECT_EQ(reused, buffer);  // 槽位未被清理，继续复用
    pool.Release(reused);
}

TEST(MsptiBufferPoolTest, InvalidConfigurationReturnsNull)
{
    MsptiBufferPool zeroSizePool(0, 2);
    EXPECT_EQ(zeroSizePool.Acquire(), nullptr);

    MsptiBufferPool zeroCountPool(64, 0);
    EXPECT_EQ(zeroCountPool.Acquire(), nullptr);
}

TEST(MsptiBufferPoolTest, ConcurrentAcquireAndRelease)
{
    constexpr int threadCount = 4;
    constexpr int loopCount = 1000;
    MsptiBufferPool pool(64, threadCount);
    std::atomic<int> acquiredCount{0};

    std::vector<std::thread> threads;
    for (int i = 0; i < threadCount; i++)
    {
        threads.emplace_back(
            [&pool, &acquiredCount]()
            {
                for (int j = 0; j < loopCount; j++)
                {
                    uint8_t *buffer = pool.Acquire();
                    EXPECT_NE(buffer, nullptr);
                    if (buffer == nullptr)
                    {
                        continue;
                    }
                    acquiredCount++;
                    pool.Release(buffer);
                }
            });
    }
    for (auto &thread : threads)
    {
        thread.join();
    }
    EXPECT_EQ(acquiredCount.load(), threadCount * loopCount);
    EXPECT_EQ(pool.InUseCount(), 0u);
}

int main(int argc, char **argv)
{
    ::testing::InitGoogleTest(&argc, argv);
    return RUN_ALL_TESTS();
}
