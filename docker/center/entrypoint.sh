#!/bin/sh
set -eu
printf 'msMonitor Center %s\n' "$MSMONITOR_VERSION"
printf 'Container image Copyright (c) 2026, Huawei Technologies Co., Ltd. All rights reserved.\n'
if [ -s /app/container-license-url ]; then
    cat <<NOTICE
This container image and its contents are governed by the Huawei Container License Agreement ("License"). By pulling and using the container, you accept the terms and conditions of this License.

A copy of this License is made available in this container at: $(cat /app/container-license-url)
NOTICE
else
    printf 'msMonitor source code is licensed under Mulan PSL v2.\n'
fi
printf 'Note: You agree and undertake that when using Huawei or third-party software in this image, you will comply with the license agreement of the corresponding Huawei or third-party software.\n'
exec python /app/center.py "$@"
