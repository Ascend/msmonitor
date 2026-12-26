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

#include <gtest/gtest.h>

#include <cstdlib>
#include <set>
#include <string>
#include <string_view>
#include <vector>

#include "plugin/ipc_monitor/utils/YYJsonDoc.h"

class YYJsonDocTest : public ::testing::Test
{
   protected:
    void SetUp() override {}
    void TearDown() override {}
};

TEST_F(YYJsonDocTest, DefaultConstruction)
{
    YYJsonDoc doc;
    EXPECT_TRUE(doc.IsValid());
}

TEST_F(YYJsonDocTest, AddStr)
{
    YYJsonDoc doc;
    EXPECT_TRUE(doc.IsValid());
    doc.AddStr("key", "value");
    EXPECT_TRUE(doc.IsValid());
}

TEST_F(YYJsonDocTest, AddStrEmpty)
{
    YYJsonDoc doc;
    doc.AddStr("empty", "");
    EXPECT_TRUE(doc.IsValid());
    std::string json = doc.Dump();
    EXPECT_NE(json.find("\"empty\":\"\""), std::string::npos);
}

TEST_F(YYJsonDocTest, AddStrStringView)
{
    YYJsonDoc doc;
    std::string_view value("view");
    doc.AddStr("key", value);
    EXPECT_TRUE(doc.IsValid());
    EXPECT_EQ(doc.Dump(), "{\"key\":\"view\"}");
}

TEST_F(YYJsonDocTest, AddStrEmptyStringView)
{
    YYJsonDoc doc;
    doc.AddStr("key", std::string_view());
    EXPECT_TRUE(doc.IsValid());
    EXPECT_EQ(doc.Dump(), "{\"key\":\"\"}");
}

TEST_F(YYJsonDocTest, AddStrNullptr)
{
    YYJsonDoc doc;
    doc.AddStr("nullptr", static_cast<const char*>(nullptr));
    EXPECT_FALSE(doc.IsValid());
    EXPECT_EQ(doc.Dump(), "");
}

TEST_F(YYJsonDocTest, AddInt)
{
    YYJsonDoc doc;
    EXPECT_TRUE(doc.IsValid());
    doc.AddInt("int_key", -42);
    EXPECT_TRUE(doc.IsValid());
}

TEST_F(YYJsonDocTest, AddUint)
{
    YYJsonDoc doc;
    EXPECT_TRUE(doc.IsValid());
    doc.AddUint("uint_key", 42);
    EXPECT_TRUE(doc.IsValid());
}

TEST_F(YYJsonDocTest, AddReal)
{
    YYJsonDoc doc;
    EXPECT_TRUE(doc.IsValid());
    doc.AddReal("real_key", 3.14);
    EXPECT_TRUE(doc.IsValid());
}

TEST_F(YYJsonDocTest, AddUintArray)
{
    YYJsonDoc doc;
    EXPECT_TRUE(doc.IsValid());
    std::vector<uint64_t> values = {1, 2, 3};
    doc.AddUintArray("arr", values);
    EXPECT_TRUE(doc.IsValid());
}

TEST_F(YYJsonDocTest, AddUintArrayEmpty)
{
    YYJsonDoc doc;
    std::vector<uint64_t> empty;
    doc.AddUintArray("arr", empty);
    EXPECT_TRUE(doc.IsValid());
    std::string json = doc.Dump();
    EXPECT_NE(json.find("\"arr\":[]"), std::string::npos);
}

TEST_F(YYJsonDocTest, AddUintArrayWithSet)
{
    YYJsonDoc doc;
    std::set<uint32_t> deviceSet = {1, 3, 5};
    doc.AddUintArray("device", deviceSet);
    EXPECT_TRUE(doc.IsValid());
    std::string json = doc.Dump();
    EXPECT_NE(json.find("\"device\":"), std::string::npos);
    EXPECT_NE(json.find("1"), std::string::npos);
    EXPECT_NE(json.find("3"), std::string::npos);
    EXPECT_NE(json.find("5"), std::string::npos);
}

TEST_F(YYJsonDocTest, DumpEmpty)
{
    YYJsonDoc doc;
    std::string json = doc.Dump();
    EXPECT_EQ(json, "{}");
}

TEST_F(YYJsonDocTest, DumpWithFields)
{
    YYJsonDoc doc;
    doc.AddStr("name", "test");
    doc.AddInt("count", 42);
    doc.AddUint("id", 1);
    doc.AddReal("score", 9.5);
    std::string json = doc.Dump();
    EXPECT_TRUE(doc.IsValid());
    EXPECT_NE(json.find("\"name\":\"test\""), std::string::npos);
    EXPECT_NE(json.find("\"count\":42"), std::string::npos);
    EXPECT_NE(json.find("\"id\":1"), std::string::npos);
    EXPECT_NE(json.find("\"score\":"), std::string::npos);
}

TEST_F(YYJsonDocTest, DumpWithArray)
{
    YYJsonDoc doc;
    std::vector<uint64_t> values = {10, 20, 30};
    doc.AddUintArray("items", values);
    std::string json = doc.Dump();
    EXPECT_TRUE(doc.IsValid());
    EXPECT_NE(json.find("\"items\":[10,20,30]"), std::string::npos);
}

TEST_F(YYJsonDocTest, MoveConstructor)
{
    YYJsonDoc doc;
    doc.AddStr("key", "value");
    EXPECT_TRUE(doc.IsValid());
    YYJsonDoc moved(std::move(doc));
    EXPECT_TRUE(moved.IsValid());
    std::string json = moved.Dump();
    EXPECT_NE(json.find("\"key\":\"value\""), std::string::npos);
}

TEST_F(YYJsonDocTest, MoveAssignment)
{
    YYJsonDoc doc;
    doc.AddStr("a", "b");
    YYJsonDoc doc2;
    doc2.AddStr("c", "d");
    doc2 = std::move(doc);
    EXPECT_TRUE(doc2.IsValid());
    std::string json = doc2.Dump();
    EXPECT_NE(json.find("\"a\":\"b\""), std::string::npos);
}

TEST_F(YYJsonDocTest, MultipleFields)
{
    YYJsonDoc doc;
    doc.AddStr("str1", "hello");
    doc.AddStr("str2", "world");
    doc.AddInt("pos", 100);
    doc.AddInt("neg", -1);
    doc.AddUint("big", 9999999999ULL);
    doc.AddReal("pi", 3.1415926);
    std::vector<uint64_t> arr = {1, 1, 2, 3, 5, 8};
    doc.AddUintArray("fib", arr);
    EXPECT_TRUE(doc.IsValid());
    std::string json = doc.Dump();
    EXPECT_NE(json.find("\"str1\":\"hello\""), std::string::npos);
    EXPECT_NE(json.find("\"str2\":\"world\""), std::string::npos);
    EXPECT_NE(json.find("\"pos\":100"), std::string::npos);
    EXPECT_NE(json.find("\"neg\":-1"), std::string::npos);
    EXPECT_NE(json.find("\"big\":9999999999"), std::string::npos);
    EXPECT_NE(json.find("\"fib\":[1,1,2,3,5,8]"), std::string::npos);
}

TEST_F(YYJsonDocTest, ChainedCalls)
{
    YYJsonDoc doc;
    doc.AddStr("a", "1").AddStr("b", "2").AddInt("c", 3);
    EXPECT_TRUE(doc.IsValid());
    std::string json = doc.Dump();
    EXPECT_NE(json.find("\"a\":\"1\""), std::string::npos);
    EXPECT_NE(json.find("\"b\":\"2\""), std::string::npos);
    EXPECT_NE(json.find("\"c\":3"), std::string::npos);
}

TEST_F(YYJsonDocTest, DumpAfterMoveIsEmptyAndSafe)
{
    YYJsonDoc doc;
    doc.AddStr("key", "value");
    YYJsonDoc moved(std::move(doc));
    std::string json = doc.Dump();
    EXPECT_EQ(json, "");
    EXPECT_FALSE(doc.IsValid());
}

TEST_F(YYJsonDocTest, DumpAfterMoveAssignmentIsEmptyAndSafe)
{
    YYJsonDoc doc;
    doc.AddStr("a", "b");
    YYJsonDoc doc2;
    doc2.AddStr("c", "d");
    doc2 = std::move(doc);
    std::string json = doc.Dump();
    EXPECT_EQ(json, "");
    EXPECT_FALSE(doc.IsValid());
}

TEST_F(YYJsonDocTest, AddAfterMoveIsNoOp)
{
    YYJsonDoc doc;
    doc.AddStr("key", "value");
    YYJsonDoc moved(std::move(doc));
    doc.AddStr("should", "notappear");
    EXPECT_FALSE(doc.IsValid());
    EXPECT_EQ(doc.Dump(), "");
}

TEST_F(YYJsonDocTest, RepeatedMoveDoesNotDoubleFree)
{
    YYJsonDoc doc;
    doc.AddStr("key", "value");
    YYJsonDoc moved1(std::move(doc));
    YYJsonDoc moved2(std::move(moved1));
    std::string json = moved2.Dump();
    EXPECT_NE(json.find("\"key\":\"value\""), std::string::npos);
    EXPECT_EQ(doc.Dump(), "");
    EXPECT_EQ(moved1.Dump(), "");
}

TEST_F(YYJsonDocTest, EscapesSpecialCharacters)
{
    YYJsonDoc doc;
    doc.AddStr("name", std::string("a\"b\\c\n"));
    EXPECT_EQ(doc.Dump(), "{\"name\":\"a\\\"b\\\\c\\n\"}");
}

TEST_F(YYJsonDocTest, AddCStrHandlesNullAndLength)
{
    YYJsonDoc doc;
    doc.AddCStr("null_value", nullptr).AddCStr("text", "hello");
    EXPECT_TRUE(doc.IsValid());
    EXPECT_EQ(doc.Dump(), "{\"null_value\":\"\",\"text\":\"hello\"}");
}

TEST_F(YYJsonDocTest, WriteRawReturnsBuffer)
{
    YYJsonDoc doc;
    doc.AddInt("a", 1);
    size_t len = 0;
    char* raw = doc.WriteRaw(&len, YYJSON_WRITE_NEWLINE_AT_END);
    ASSERT_NE(raw, nullptr);
    EXPECT_EQ(std::string(raw, len), "{\"a\":1}\n");
    std::free(raw);
}

TEST_F(YYJsonDocTest, WriteRawReturnsNullWhenInvalid)
{
    YYJsonDoc doc;
    doc.AddStr("nullptr", static_cast<const char*>(nullptr));
    EXPECT_EQ(doc.WriteRaw(nullptr), nullptr);
}

TEST_F(YYJsonDocTest, DumpWithNewlineAtEnd)
{
    YYJsonDoc doc;
    doc.AddInt("a", 1);
    EXPECT_EQ(doc.Dump(YYJSON_WRITE_NEWLINE_AT_END), "{\"a\":1}\n");
}

int main(int argc, char** argv)
{
    ::testing::InitGoogleTest(&argc, argv);
    return RUN_ALL_TESTS();
}
