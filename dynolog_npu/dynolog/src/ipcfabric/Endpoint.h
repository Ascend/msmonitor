// Copyright (c) Meta Platforms, Inc. and affiliates.
//
// This source code is licensed under the MIT license found in the
// LICENSE file in the root directory of this source tree.

#pragma once

#include <fcntl.h>
#include <glog/logging.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#include "dynolog/src/utils.h"

namespace dynolog
{
namespace ipcfabric
{
// Define a type for fds to improve readibility.
using fd_t = int;
constexpr int SOCK_PATH_PERMISSION = 0600;

struct Payload
{
    explicit Payload(size_t size, void *data) : size(size), data(data) {}
    size_t size{0};
    void *data{nullptr};
};

struct EndPointCtxt
{
    explicit EndPointCtxt(size_t n) : iov{std::vector<struct iovec>(n)} {}
    struct sockaddr_un msg_name
    {
    };
    size_t msg_namelen{0};
    struct msghdr msghdr
    {
    };
    std::vector<struct iovec> iov;
};

class EndPoint final
{
   public:
    // Maximum defined in man unix, but minus 2 because abstract sockets, first and last are '\0'.
    constexpr static size_t kAbsSockFixLen = 2;
    constexpr static size_t kMaxNameLen = 108 - kAbsSockFixLen;

    explicit EndPoint(std::string address) : EndPoint(std::move(address), GetHostUid()) {}

    // host_uid is explicit so callers can bind an exact host identifier;
    // the single-argument form delegates with GetHostUid().
    EndPoint(std::string address, std::string host_uid)
    {
        socket_fd_ = socket(AF_UNIX, SOCK_DGRAM, 0);
        if (socket_fd_ == -1)
        {
            throw std::runtime_error(std::strerror(errno));
        }
        try
        {
            if (!checkAndSetSocketPath_(address, host_uid))
            {
                throw std::runtime_error("Invalid socket path: " + address);
            }
            struct sockaddr_un addr;
            size_t addrlen = setAddress_(address, addr, false);
            if (addr.sun_path[0] != '\0')
            {
                // Serialize instance startup and reject a live socket before
                // touching the path. The lock is held for the endpoint lifetime.
                acquireSocketLock_();
                removeStaleSocket_(addr.sun_path);
            }

            int ret = bind(socket_fd_, (const struct sockaddr *)&addr, addrlen);
            if (ret == -1)
            {
                throw std::runtime_error(std::strerror(errno));
            }
            if (addr.sun_path[0] != '\0')
            {
                // Remember the inode of the socket we just bound so the
                // destructor never removes a path that now belongs to another
                // instance.
                if (lstat(addr.sun_path, &socket_stat_) != 0)
                {
                    const int stat_errno = errno;
                    unlink(addr.sun_path);
                    throw std::runtime_error(std::string("Failed to stat IPC socket: ") + std::strerror(stat_errno));
                }
                socket_bound_ = true;
                // set correct permissions for the socket. We avoid using umask because
                // of multithreaded nature. A short window exists between bind and chmod
                // where the permissions are wrong but it's ok for our use case.
                if (chmod(addr.sun_path, SOCK_PATH_PERMISSION) == -1)
                {
                    throw std::runtime_error(std::string("Failed to set socket path permission: ") +
                                             std::strerror(errno));
                }
            }
        }
        catch (...)
        {
            cleanup_();
            throw;
        }
    }

    ~EndPoint() { cleanup_(); }

    [[nodiscard]] auto buildSendCtxt(const std::string &dest_name, const std::vector<Payload> &payload)
    {
        if (dest_name.empty())
        {
            throw std::invalid_argument("Cannot send to empty socket name");
        }

        auto ctxt = buildCtxt_(payload);
        ctxt->msghdr.msg_namelen = setAddress_(dest_name, ctxt->msg_name, true);
        return ctxt;
    }

    // Reply to the exact peer address returned by recvmsg(). This preserves the
    // client's abstract-name length convention (POSIX or legacy +NUL) instead
    // of rebuilding the address from a C string.
    [[nodiscard]] auto buildSendCtxt(const struct sockaddr_un &dest, socklen_t dest_len,
                                     const std::vector<Payload> &payload)
    {
        auto ctxt = buildCtxt_(payload);
        ctxt->msg_name = dest;
        ctxt->msghdr.msg_namelen = dest_len;
        return ctxt;
    }

    // non-blocking. The error ECONNREFUSED may be caused by socket not being yet
    // initialized. See man unix.
    [[nodiscard]] bool trySendMsg(EndPointCtxt const &ctxt, bool retryOnConnRefused = true)
    {
        ssize_t ret = sendmsg(socket_fd_, &ctxt.msghdr, MSG_DONTWAIT);
        // Enforce correct number of bytes sent.
        if (ret > 0)
        {
            return true;
        }
        if (ret == -1 && (errno == EAGAIN || errno == EWOULDBLOCK))
        {
            return false;
        }
        if (ret == -1 && retryOnConnRefused && errno == ECONNREFUSED)
        {
            return false;
        }
        throw std::runtime_error(std::strerror(errno));
    }

    [[nodiscard]] auto buildRcvCtxt(const std::vector<Payload> &payload) { return buildCtxt_(payload); }

    // If false, must retry. Only enabled for bound sockets.
    [[nodiscard]] bool tryRcvMsg(EndPointCtxt &ctxt) noexcept
    {
        ssize_t ret = recvmsg(socket_fd_, &ctxt.msghdr, MSG_DONTWAIT);
        // Enforce correct number of bytes received.
        if (ret > 0)
        {
            return true;
        }
        if (ret == 0)
        {
            return false;  // Receiver is down.
        }
        if (errno == EAGAIN || errno == EWOULDBLOCK)
        {
            return false;
        }

        throw std::runtime_error("tryRcvMsg() got " + std::string(std::strerror(errno)));
    }

    [[nodiscard]] bool tryPeekMsg(EndPointCtxt &ctxt) noexcept
    {
        ssize_t ret = recvmsg(socket_fd_, &ctxt.msghdr, MSG_DONTWAIT | MSG_PEEK);
        // Enforce correct number of bytes received.
        if (ret > 0)
        {
            return true;
        }
        if (ret == 0)
        {
            return false;  // Receiver is down.
        }
        if (errno == EAGAIN || errno == EWOULDBLOCK)
        {
            return false;
        }
        throw std::runtime_error("tryPeekMsg() got " + std::string(std::strerror(errno)));
    }

    const char *getName(EndPointCtxt const &ctxt, bool is_abstract) const
    {
        if (is_abstract)
        {
            if (ctxt.msg_name.sun_path[0] != '\0')
            {
                throw std::runtime_error("Expected abstract socket, got " + std::string(ctxt.msg_name.sun_path));
            }
            return ctxt.msg_name.sun_path + 1;
        }
        else
        {
            auto home_path = GetCurrentUserHomePath();
            if (!home_path.empty())
            {
                if (strncmp(home_path.c_str(), ctxt.msg_name.sun_path, home_path.size()) != 0 ||
                    ctxt.msg_name.sun_path[home_path.size()] != '/')
                {
                    throw std::runtime_error("Unexpected socket name: " + std::string(ctxt.msg_name.sun_path) +
                                             ". Expected to start with " + std::string(home_path));
                }
                return ctxt.msg_name.sun_path + home_path.size() + 1;
            }
        }
        return nullptr;
    }

   protected:
    fd_t socket_fd_{-1};
    std::string socket_path_;
    fd_t lock_fd_{-1};
    bool socket_bound_{false};
    struct stat socket_stat_
    {
    };

    // Initialize <dest> with address provided in <src>.
    size_t setAddress_(const std::string &src, struct sockaddr_un &dest, bool is_abstract)
    {
        dest.sun_family = AF_UNIX;
        if (is_abstract)
        {
            if (src.size() > kMaxNameLen)
            {
                throw std::invalid_argument("Abstract UNIX Socket path cannot be larger than kMaxNameLen");
            }
            dest.sun_path[0] = '\0';
            if (src.empty())
            {
                return sizeof(sa_family_t);  // autobind socket.
            }
            src.copy(dest.sun_path + 1, src.size());
            dest.sun_path[src.size() + 1] = '\0';
            return sizeof(sa_family_t) + src.size() + kAbsSockFixLen;
        }
        else
        {
            if (!socket_path_.empty())
            {
                socket_path_.copy(dest.sun_path, socket_path_.size());
                dest.sun_path[socket_path_.size()] = '\0';
                return sizeof(sa_family_t) + socket_path_.size() + 1;
            }
        }
        return sizeof(sa_family_t);
    }

    std::unique_ptr<EndPointCtxt> buildCtxt_(const std::vector<Payload> &payload)
    {
        auto ctxt = std::make_unique<EndPointCtxt>(payload.size());
        for (size_t i = 0; i < payload.size(); i++)
        {
            ctxt->iov[i] = {payload[i].data, payload[i].size};
        }
        ctxt->msghdr.msg_name = &ctxt->msg_name;
        ctxt->msghdr.msg_namelen = sizeof(decltype(ctxt->msg_name));
        ctxt->msghdr.msg_iov = ctxt->iov.data();
        ctxt->msghdr.msg_iovlen = payload.size();
        ctxt->msghdr.msg_control = nullptr;
        ctxt->msghdr.msg_controllen = 0;
        return ctxt;
    }

    void acquireSocketLock_()
    {
        const std::string lock_path = socket_path_ + ".lock";
        lock_fd_ = open(lock_path.c_str(), O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, SOCK_PATH_PERMISSION);
        if (lock_fd_ == -1)
        {
            throw std::runtime_error("Failed to open IPC lock file " + lock_path + ": " + std::strerror(errno));
        }
        if (flock(lock_fd_, LOCK_EX | LOCK_NB) != 0)
        {
            const int lock_errno = errno;
            close(lock_fd_);
            lock_fd_ = -1;
            if (lock_errno == EWOULDBLOCK || lock_errno == EAGAIN)
            {
                throw std::runtime_error("IPC socket is already in use by another dynolog instance: " + socket_path_);
            }
            throw std::runtime_error("Failed to lock IPC socket " + lock_path + ": " + std::strerror(lock_errno));
        }
        if (fchmod(lock_fd_, SOCK_PATH_PERMISSION) == -1)
        {
            throw std::runtime_error("Failed to set IPC lock permission: " + lock_path + ": " + std::strerror(errno));
        }
    }

    void removeStaleSocket_(const char *path)
    {
        struct stat st;
        if (lstat(path, &st) != 0)
        {
            if (errno == ENOENT)
            {
                return;
            }
            throw std::runtime_error(std::string("Failed to inspect existing IPC socket: ") + path + ": " +
                                     std::strerror(errno));
        }
        if (st.st_uid != getuid())
        {
            throw std::runtime_error(std::string("Permission denied to delete existing IPC socket: ") + path);
        }
        if (!S_ISSOCK(st.st_mode))
        {
            throw std::runtime_error(std::string("Existing IPC path is not a socket: ") + path);
        }
        if (socketIsAlive_(path))
        {
            throw std::runtime_error(std::string("IPC socket is already in use by another dynolog instance: ") + path);
        }
        if (unlink(path) != 0 && errno != ENOENT)
        {
            throw std::runtime_error(std::string("Failed to delete stale IPC socket: ") + path + ": " +
                                     std::strerror(errno));
        }
        LOG(INFO) << "Removed stale IPC socket " << path;
    }

    bool socketIsAlive_(const char *path) const
    {
        fd_t probe = socket(AF_UNIX, SOCK_DGRAM, 0);
        if (probe == -1)
        {
            throw std::runtime_error(std::string("Failed to create IPC probe socket: ") + std::strerror(errno));
        }
        struct sockaddr_un addr
        {
        };
        addr.sun_family = AF_UNIX;
        const size_t path_len = std::strlen(path);
        if (path_len >= sizeof(addr.sun_path))
        {
            close(probe);
            throw std::runtime_error(std::string("IPC socket path is too long: ") + path);
        }
        std::memcpy(addr.sun_path, path, path_len + 1);
        const socklen_t addrlen = static_cast<socklen_t>(sizeof(sa_family_t) + path_len + 1);
        int ret = -1;
        do
        {
            ret = connect(probe, reinterpret_cast<const struct sockaddr *>(&addr), addrlen);
        } while (ret == -1 && errno == EINTR);
        const int probe_errno = errno;
        close(probe);
        if (ret == 0)
        {
            return true;
        }
        if (probe_errno == ECONNREFUSED || probe_errno == ENOENT)
        {
            return false;
        }
        throw std::runtime_error(std::string("Failed to probe existing IPC socket: ") + path + ": " +
                                 std::strerror(probe_errno));
    }

    void cleanup_() noexcept
    {
        if (socket_fd_ != -1)
        {
            close(socket_fd_);
            socket_fd_ = -1;
        }
        if (socket_bound_ && !socket_path_.empty())
        {
            struct stat st;
            if (lstat(socket_path_.c_str(), &st) != 0)
            {
                if (errno != ENOENT)
                {
                    LOG(WARNING) << "Failed to inspect IPC socket " << socket_path_ << ": " << std::strerror(errno);
                }
            }
            else if (S_ISSOCK(st.st_mode) && st.st_dev == socket_stat_.st_dev && st.st_ino == socket_stat_.st_ino)
            {
                if (unlink(socket_path_.c_str()) != 0 && errno != ENOENT)
                {
                    LOG(WARNING) << "Failed to remove IPC socket " << socket_path_ << ": " << std::strerror(errno);
                }
            }
            else
            {
                LOG(WARNING) << "Skip removing IPC socket " << socket_path_
                             << ": path no longer belongs to this instance";
            }
        }
        if (lock_fd_ != -1)
        {
            close(lock_fd_);
            lock_fd_ = -1;
        }
    }

    bool checkAndSetSocketPath_(const std::string &address, const std::string &hostUid)
    {
        if (address.empty())
        {
            return false;
        }
        auto home_path = GetCurrentUserHomePath();
        if (home_path.empty() || !PathUtils::DirPathCheck(home_path))
        {
            LOG(ERROR) << "Invalid home directory: " << home_path;
            return false;
        }
        auto socket_path =
            hostUid.empty() ? home_path + "/" + address + ".sock" : home_path + "/" + address + "_" + hostUid + ".sock";
        if (socket_path.size() > kMaxNameLen)
        {
            LOG(ERROR) << "Socket path " << socket_path << " is too long";
            return false;
        }
        socket_path_ = socket_path;
        return true;
    }
};
}  // namespace ipcfabric
}  // namespace dynolog
