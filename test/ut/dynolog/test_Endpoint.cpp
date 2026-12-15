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
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#include <cstddef>
#include <cstring>
#include <memory>
#include <string>
#include <vector>

#include "dynolog/src/ipcfabric/Endpoint.h"
#include "dynolog/src/ipcfabric/FabricManager.h"
#include "dynolog/src/utils.h"

namespace dynolog
{
namespace ipcfabric
{
namespace
{

std::string SocketPath(const std::string& address, const std::string& host_uid)
{
    const auto home = GetCurrentUserHomePath();
    if (host_uid.empty())
    {
        return home + "/" + address + ".sock";
    }
    return home + "/" + address + "_" + host_uid + ".sock";
}

std::string SocketPath(const std::string& address) { return SocketPath(address, GetHostUid()); }

int BindRawSocket(const std::string& path)
{
    int fd = socket(AF_UNIX, SOCK_DGRAM, 0);
    if (fd == -1)
    {
        return -1;
    }
    struct sockaddr_un addr
    {
    };
    if (path.size() + 1 > sizeof(addr.sun_path))
    {
        close(fd);
        return -1;
    }
    addr.sun_family = AF_UNIX;
    std::memcpy(addr.sun_path, path.c_str(), path.size() + 1);
    const socklen_t addrlen = static_cast<socklen_t>(sizeof(sa_family_t) + path.size() + 1);
    if (bind(fd, reinterpret_cast<const struct sockaddr*>(&addr), addrlen) != 0)
    {
        close(fd);
        return -1;
    }
    return fd;
}

TEST(EndPointTest, RejectsDuplicateInstance)
{
    const std::string address = "ut_endpoint_dup_" + std::to_string(getpid());
    EndPoint first(address);
    EXPECT_THROW(EndPoint second(address), std::runtime_error);
    EXPECT_TRUE(PathUtils::Exist(SocketPath(address)));
}

TEST(EndPointTest, ReclaimsStaleSocket)
{
    const std::string address = "ut_endpoint_stale_" + std::to_string(getpid());
    const std::string path = SocketPath(address);
    unlink(path.c_str());

    int fd = BindRawSocket(path);
    ASSERT_NE(-1, fd);
    close(fd);
    ASSERT_TRUE(PathUtils::Exist(path));
    struct stat stale_stat
    {
    };
    ASSERT_EQ(0, lstat(path.c_str(), &stale_stat));
    EXPECT_TRUE(S_ISSOCK(stale_stat.st_mode));
    EXPECT_FALSE(PathUtils::IsFile(path));

    EXPECT_NO_THROW({ EndPoint endpoint(address); });
    EXPECT_FALSE(PathUtils::Exist(path));
}

TEST(EndPointTest, DoesNotUnlinkReplacedSocket)
{
    const std::string address = "ut_endpoint_inode_" + std::to_string(getpid());
    const std::string path = SocketPath(address);
    unlink(path.c_str());

    auto endpoint = std::make_unique<EndPoint>(address);
    ASSERT_EQ(0, unlink(path.c_str()));

    int fd = BindRawSocket(path);
    ASSERT_NE(-1, fd);

    endpoint.reset();
    EXPECT_TRUE(PathUtils::Exist(path));

    close(fd);
    unlink(path.c_str());
}

TEST(EndPointTest, RepliesToPosixAbstractClient)
{
    const std::string address = "ut_endpoint_posix_" + std::to_string(getpid());
    EndPoint server(address);

    const std::string client_name = "utposix" + std::to_string(getpid());
    int client = socket(AF_UNIX, SOCK_DGRAM, 0);
    ASSERT_NE(-1, client);

    struct sockaddr_un client_addr
    {
    };
    client_addr.sun_family = AF_UNIX;
    client_addr.sun_path[0] = '\0';
    ASSERT_LE(client_name.size() + 1, sizeof(client_addr.sun_path));
    std::memcpy(client_addr.sun_path + 1, client_name.data(), client_name.size());
    const auto client_len = static_cast<socklen_t>(offsetof(struct sockaddr_un, sun_path) + 1 + client_name.size());
    ASSERT_EQ(0, bind(client, reinterpret_cast<const struct sockaddr*>(&client_addr), client_len));

    struct sockaddr_un server_addr
    {
    };
    server_addr.sun_family = AF_UNIX;
    const std::string path = SocketPath(address);
    ASSERT_LE(path.size() + 1, sizeof(server_addr.sun_path));
    std::memcpy(server_addr.sun_path, path.c_str(), path.size() + 1);
    const auto server_len = static_cast<socklen_t>(offsetof(struct sockaddr_un, sun_path) + path.size() + 1);

    const char request[] = "ping";
    ASSERT_EQ(4, sendto(client, request, 4, 0, reinterpret_cast<const struct sockaddr*>(&server_addr), server_len));

    char request_buf[8]{};
    std::vector<Payload> request_payload{Payload(4, request_buf)};
    auto rcv_ctxt = server.buildRcvCtxt(request_payload);
    ASSERT_TRUE(server.tryPeekMsg(*rcv_ctxt));
    ASSERT_TRUE(server.tryRcvMsg(*rcv_ctxt));

    char reply[] = "pong";
    std::vector<Payload> reply_payload{Payload(4, reply)};
    auto send_ctxt = server.buildSendCtxt(rcv_ctxt->msg_name, rcv_ctxt->msghdr.msg_namelen, reply_payload);
    ASSERT_TRUE(server.trySendMsg(*send_ctxt));

    char received[8]{};
    const ssize_t received_len = recv(client, received, sizeof(received), 0);
    EXPECT_EQ(4, received_len);
    EXPECT_EQ(std::string("pong"), std::string(received, 4));
    close(client);
}

TEST(EndPointTest, FabricManagerRepliesToPosixAbstractClient)
{
    const std::string address = "ut_endpoint_fabric_" + std::to_string(getpid());
    FabricManager server(address);
    const std::string path = SocketPath(address);

    const std::string client_name = "utfabric" + std::to_string(getpid());
    int client = socket(AF_UNIX, SOCK_DGRAM, 0);
    ASSERT_NE(-1, client);

    struct sockaddr_un client_addr
    {
    };
    client_addr.sun_family = AF_UNIX;
    client_addr.sun_path[0] = '\0';
    ASSERT_LE(client_name.size() + 1, sizeof(client_addr.sun_path));
    std::memcpy(client_addr.sun_path + 1, client_name.data(), client_name.size());
    const auto client_len = static_cast<socklen_t>(offsetof(struct sockaddr_un, sun_path) + 1 + client_name.size());
    ASSERT_EQ(0, bind(client, reinterpret_cast<const struct sockaddr*>(&client_addr), client_len));

    struct sockaddr_un server_addr
    {
    };
    server_addr.sun_family = AF_UNIX;
    ASSERT_LE(path.size() + 1, sizeof(server_addr.sun_path));
    std::memcpy(server_addr.sun_path, path.c_str(), path.size() + 1);
    const auto server_len = static_cast<socklen_t>(offsetof(struct sockaddr_un, sun_path) + path.size() + 1);

    Metadata request_metadata;
    request_metadata.size = 4;
    std::memcpy(request_metadata.type, "req", 3);
    const char request[] = "ping";
    std::vector<char> frame(sizeof(request_metadata) + request_metadata.size);
    std::memcpy(frame.data(), &request_metadata, sizeof(request_metadata));
    std::memcpy(frame.data() + sizeof(request_metadata), request, request_metadata.size);
    ASSERT_EQ(static_cast<ssize_t>(frame.size()),
              sendto(client, frame.data(), frame.size(), 0, reinterpret_cast<const struct sockaddr*>(&server_addr),
                     server_len));

    auto msg = server.poll_recv(10, 1000);
    ASSERT_NE(nullptr, msg);
    EXPECT_EQ(client_name, msg->src);
    EXPECT_GT(msg->src_addr_len, 0);
    EXPECT_EQ(request_metadata.size, msg->metadata.size);
    EXPECT_EQ(std::string(request, request_metadata.size),
              std::string(reinterpret_cast<char*>(msg->buf.get()), msg->metadata.size));

    auto reply = Message::constructMessage<std::string>(std::string("pong"), "req");
    ASSERT_NE(nullptr, reply);
    ASSERT_TRUE(server.sync_send_to(*reply, msg->src_addr, msg->src_addr_len));

    char reply_frame[sizeof(Metadata) + 4]{};
    const ssize_t reply_len = recv(client, reply_frame, sizeof(reply_frame), 0);
    ASSERT_EQ(static_cast<ssize_t>(sizeof(Metadata) + 4), reply_len);
    Metadata reply_metadata;
    std::memcpy(&reply_metadata, reply_frame, sizeof(reply_metadata));
    EXPECT_EQ(static_cast<size_t>(4), reply_metadata.size);
    EXPECT_EQ(std::string("pong"), std::string(reply_frame + sizeof(Metadata), 4));
    close(client);
}

TEST(EndPointTest, BindsExplicitStableAndLegacyHostUids)
{
    const std::string address = "ut_endpoint_hostuid_" + std::to_string(getpid());
    const std::string stable_uid = "utstable" + std::to_string(getpid());
    const std::string legacy_uid = "utlegacy" + std::to_string(getpid());
    const std::string stable_path = SocketPath(address, stable_uid);
    const std::string legacy_path = SocketPath(address, legacy_uid);
    unlink(stable_path.c_str());
    unlink(legacy_path.c_str());

    {
        EndPoint stable(address, stable_uid);
        EndPoint legacy(address, legacy_uid);
        EXPECT_TRUE(PathUtils::Exist(stable_path));
        EXPECT_TRUE(PathUtils::Exist(legacy_path));
    }
    EXPECT_FALSE(PathUtils::Exist(stable_path));
    EXPECT_FALSE(PathUtils::Exist(legacy_path));
}

}  // namespace
}  // namespace ipcfabric
}  // namespace dynolog

int main(int argc, char** argv)
{
    ::testing::InitGoogleTest(&argc, argv);
    return RUN_ALL_TESTS();
}
