#!/usr/bin/python3
# -------------------------------------------------------------------------
# This file is part of the MindStudio project.
# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
#
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#
#          http://license.coscl.org.cn/MulanPSL2
#
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
# -------------------------------------------------------------------------
"""DDP 训练示例,由 torchrun 拉起。

    torchrun --nproc_per_node=2 test/pre_smoke/src/dynamic_model_train.py

直接 python 运行时会退化为单进程(world_size=1),便于本地调试。
"""

import os
import socket
import time
from datetime import datetime

import torch
import torch.distributed as dist
import torch_npu
from torch import nn, optim
from torch.nn.parallel import DistributedDataParallel as DDP

DEFAULT_MASTER_PORT = '55234'


def get_local_ip():
    """获取本机 IP,供不经 torchrun 启动时兜底设置 MASTER_ADDR。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return '127.0.0.1'


class AllReduceTrainingModel(nn.Module):
    def __init__(self, input_size=5, hidden_size=10, output_size=5):
        super().__init__()
        self.network = nn.Sequential(nn.Linear(input_size, hidden_size), nn.ReLU(), nn.Linear(hidden_size, output_size))

    def forward(self, x):
        return self.network(x)

    def get_training_data(self, rank, batch_size=10):
        inputs = torch.ones(batch_size, 5) * (rank + 1)
        labels = torch.ones(batch_size, 5) * (2 - rank)
        return (
            inputs.npu() if torch.npu.is_available() else inputs,
            labels.npu() if torch.npu.is_available() else labels,
        )


def init_distributed():
    """按 torchrun 注入的环境变量初始化分布式环境，返回 (rank, world_size, local_rank)。"""
    local_rank = int(os.environ.get('LOCAL_RANK', 0))
    world_size = int(os.environ.get('WORLD_SIZE', 1))
    # torchrun 未覆盖到的变量在这里兜底，保证单进程直跑也能初始化
    os.environ.setdefault('RANK', '0')
    os.environ.setdefault('MASTER_ADDR', get_local_ip())
    os.environ.setdefault('MASTER_PORT', DEFAULT_MASTER_PORT)
    rank = int(os.environ['RANK'])

    torch_npu.npu.set_device(local_rank)
    dist.init_process_group(backend='hccl', world_size=world_size, rank=rank)
    return rank, world_size, local_rank


def train(rank, world_size, local_rank, steps=30):
    """执行 DDP 训练，每个进程按自己的 rank 构造训练数据。"""
    model = AllReduceTrainingModel().npu()
    ddp_model = DDP(model, device_ids=[local_rank])
    optimizer = optim.SGD(ddp_model.parameters(), lr=0.001)
    criterion = nn.MSELoss()
    input_data, labels = model.get_training_data(rank)
    print(f"Rank {rank} before training: input mean = {input_data.mean().cpu().item()}")

    for j in range(steps):
        time.sleep(1)
        optimizer.zero_grad()
        outputs = ddp_model(input_data)
        loss = criterion(outputs, labels)
        loss.backward()
        optimizer.step()
        print(f"{datetime.now()} Rank {rank} step {j}, loss: {loss.cpu().item()}")

    if world_size > 1:
        dist.barrier()


def main():
    rank, world_size, local_rank = init_distributed()
    try:
        train(rank, world_size, local_rank)
    finally:
        if dist.is_initialized():
            dist.destroy_process_group()
    if rank == 0:
        print("model train over...")


if __name__ == '__main__':
    main()
