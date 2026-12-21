# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Run a single-tenant loopback query service with or without Grafana."""

import os
import sys

from center_config import READ_ENDPOINTS

QUERY_ADDRESS = "127.0.0.1:19104"
SUMMARY_PORT = "19103"
HEALTH_URL = f"http://127.0.0.1:{SUMMARY_PORT}/health"


def query_tenant(config):
    tenants = config["tenants"]
    account = os.getenv("MSMONITOR_QUERY_TENANT")
    dashboard = os.getenv("MSMONITOR_GRAFANA_TENANT")
    if account and dashboard and account != dashboard:
        raise ValueError("MSMONITOR_QUERY_TENANT and MSMONITOR_GRAFANA_TENANT must match")
    account = account or dashboard
    if not account:
        if len(tenants) != 1:
            raise ValueError("Set MSMONITOR_QUERY_TENANT when center.json defines multiple tenants")
        account = next(iter(tenants))
    if account not in tenants:
        raise ValueError("Query tenant must identify a tenant in center.json")
    return account


def query_proxy(config, auth_address, account):
    token = config["tenants"][account].get("read_token")
    header = f'set-header Authorization "Bearer {token}"' if token else "del-header Authorization"
    paths = " ".join(f"^/api/v1/{endpoint}$" for endpoint in READ_ENDPOINTS)
    return f"""
frontend metrics_query
  bind {QUERY_ADDRESS}
  http-request deny deny_status 404 unless {{ path_reg {paths} }}
  http-request {header}
  http-request set-path /select/{account}/prometheus%[path]
  default_backend metrics_query_auth

backend metrics_query_auth
  server vmauth {auth_address}
"""


def environment():
    return {
        **os.environ,
        "MSMONITOR_PROMETHEUS_URL": f"http://{QUERY_ADDRESS}",
        "MSMONITOR_SUMMARY_PORT": SUMMARY_PORT,
    }


def start(processes):
    processes.start([sys.executable, "-m", "query.server"], environment(), readiness_url=HEALTH_URL)
