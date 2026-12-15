# dynolog使用说明

本文档介绍dynolog工具的启动方法与参数说明，dynolog负责接收dyno CLI的RPC请求并触发nputrace和npu-monitor功能，适用于通过systemd或命令行启动dynolog daemon的用户。

## 简介

dynolog负责接收dyno CLI的RPC请求，触发nputrace和npu-monitor功能。

## 功能介绍

**参数说明**

| 命令                  | 参数类型   | 说明                                                    | 是否必选 |
|---------------------|--------|-------------------------------------------------------|:----:|
| --enable-ipc-monitor | action | 是否启用IPC（Inter-Process Communication，进程间通信）监测功能，用于与dyno进行通信，配置该参数表示开启，默认不开启。            |  N   |
| --port              |  i32   | dynolog daemon进程监听的端口号，默认值1778。                      |  N   |
| --certs-dir         | String | 用于指定dyno与dynolog RPC通信时TLS证书的路径，当值为`NO_CERTS`时不使用证书校验，默认值`NO_CERTS`。 |  N   |
| --metric_log_dir    | String | 用于指定metric数据的落盘路径。                                     |  N   |
| --use_JSON          | action | 是否使用JSON格式记录metric数据到日志中，默认不启用。                        |  N   |
| --help              | action | 显示帮助信息，其中包含的dynolog原生参数在此不再赘述。 |  N   |

**使用示例**

dynolog daemon可以通过systemd或命令行任意一种方法启动。

```bash
# 方法1：使用systemd拉起service
# 修改配置文件/etc/dynolog.gflags，使能ipc_monitor功能
echo "--enable-ipc-monitor" | sudo tee -a /etc/dynolog.gflags
sudo systemctl start dynolog
```

```bash
# 方法2：命令行执行
dynolog --enable-ipc-monitor --certs-dir /home/ssl_certs
```

**单实例约束与异常退出清理**

同一用户、同一主机上只能运行一个启用 `--enable-ipc-monitor` 的 dynolog 实例。重复启动时，新实例会因 IPC socket 已被占用而启动失败，并在日志中提示：

```text
IPC socket is already in use by another dynolog instance: /home/<user>/dynolog_<hostUid>.sock
```

dynolog 未注册 SIGTERM/SIGINT 信号处理，异常终止（例如 `kill`、`SIGKILL`、进程崩溃）时不会执行 socket 清理，可能在用户主目录下残留 `dynolog_<hostUid>.sock`、`dynolog_data_<hostUid>.sock` 和 `dynolog_<hostUid>.sock.lock` 等文件。

下一次启动 dynolog 时会自动检测残留 socket：若确认没有进程监听，则清理后重新绑定，无需手动删除。只有在确认没有 dynolog 进程运行、且自动清理失败时，才建议手动删除上述残留文件。
