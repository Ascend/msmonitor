/*
 * Copyright (c) 2026 Huawei Technologies Co.,Ltd.
 * MindStudio is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *          http://license.coscl.org.cn/MulanPSL2
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 */
System.register(['@grafana/data', '@grafana/runtime'], function (exports) {
  let DataSourceApi, DataSourcePlugin, getBackendSrv;

  return {
    setters: [
      (data) => { ({ DataSourceApi, DataSourcePlugin } = data); },
      (runtime) => { ({ getBackendSrv } = runtime); },
    ],
    execute() {
      class SummaryDataSource extends DataSourceApi {
        constructor(settings) {
          super(settings);
          this.url = settings.url;
        }

        async query() {
          return { data: [] };
        }

        async metricFindQuery(query, { range }) {
          if (query !== 'jobs') return [];
          const { jobs } = await getBackendSrv().get(`${this.url}/summary/jobs`, {
            from: range.from.valueOf(),
            to: range.to.valueOf(),
          });
          return jobs.map((job) => ({ text: job, value: job }));
        }

        async testDatasource() {
          await getBackendSrv().get(`${this.url}/summary/health`);
          return { status: 'success', message: 'Step 摘要服务可用。' };
        }
      }

      exports('plugin', new DataSourcePlugin(SummaryDataSource));
    },
  };
});
