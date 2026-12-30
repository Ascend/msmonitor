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

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const test = require('node:test');
const { runInNewContext } = require('node:vm');

test('sparse Step markers can be hovered and picked while the gap stays inactive', () => {
  const rows = Array.from({ length: 11 }, (_, index) => ({ step: index * 100, value: 10 + index }));
  const markers = [];
  const ctx = new Proxy({ arc: (x) => markers.push(x) }, { get: (target, key) => target[key] ?? (() => {}) });
  const canvas = { clientWidth: 1000, clientHeight: 240, getContext: () => ctx,
    getBoundingClientRect: () => ({ left: 30 }) };
  const state = [];
  let stateIndex;
  let refIndex;
  const react = {
    createElement: (type, props, ...children) => ({ type, props, children }),
    useRef: (value) => ({ current: refIndex++ === 0 ? canvas : value }),
    useState(initial) {
      const index = stateIndex++;
      if (index === state.length) state.push(initial);
      return [state[index], (next) => { state[index] = typeof next === 'function' ? next(state[index]) : next; }];
    },
    useMemo: (compute) => compute(),
    useLayoutEffect: (effect) => effect(),
  };
  const filename = resolve(__dirname, '../../../deploy/center/grafana/plugins/msmonitor-step-panel/module.js');
  const source = readFileSync(filename, 'utf8');
  const registration = '\n  return {\n    setters: [';
  assert.ok(source.includes(registration));
  let Chart;
  runInNewContext(source.replace(registration, `
  React = testReact;
  h = React.createElement;
  exports('Chart', Chart);
${registration}`), {
    testReact: react,
    System: { register(_dependencies, declare) { declare((_name, chart) => { Chart = chart; }); } },
    window: { devicePixelRatio: 1 },
    ResizeObserver: class { observe() {} },
  }, { filename });

  const picked = [];
  const props = {
    rows, series: [{ label: 'Overlap', get: (row) => row.value }], unit: 'ms', colors: {},
    unitOnAxis: true, label: 'Overlap Analysis', selectionDisplay: 'none',
    seriesDetail: (line, _row, value, duration) => `${line.label} · ${duration(value)}`,
    onPickStep: (step) => picked.push(step),
  };
  const render = () => {
    stateIndex = refIndex = 0;
    return Chart(props).children[0].children;
  };
  const [plot] = render();
  const event = (x) => ({ clientX: x + canvas.getBoundingClientRect().left, currentTarget: canvas });
  const nearMarker = event(markers[5] + 2);
  plot.props.onMouseMove(nearMarker);
  const tooltip = render().find((element) => element?.props?.className === 'msm-tooltip');
  assert.equal(tooltip?.children[0].children[0], 'Step 500');
  plot.props.onClick(nearMarker);
  assert.deepEqual(picked, [500]);

  const inGap = event((markers[5] + markers[6]) / 2);
  plot.props.onMouseMove(inGap);
  assert.equal(render().find((element) => element?.props?.className === 'msm-tooltip'), undefined);
  plot.props.onClick(inGap);
  assert.deepEqual(picked, [500]);
});

test('L3 domain changes filter both trends but keep job-wide operator options', () => {
  const filename = resolve(__dirname, '../../../deploy/center/grafana/plugins/msmonitor-step-panel/module.js');
  const source = readFileSync(filename, 'utf8');
  const registration = '\n  return {\n    setters: [';
  const calls = [];
  const groups = [{ id: 'tp_0', type: 'tp', ranks: [0, 1] }];
  const operators = { Kernel: ['MatMulV2', 'Other'], Communication: ['hcom_allReduce_'] };
  const state = [];
  let index;
  let render;
  runInNewContext(source.replace(registration, `
  React = testReact;
  h = React.createElement;
  useRemote = (endpoint, scope, filters, enabled = true) => {
    if (!enabled) return {};
    if (endpoint === 'groups') return { data: { groups } };
    calls.push(queryTarget(endpoint, scope, filters).url);
    return endpoint === 'operator-trend-options' ? { data: { operators } } : {};
  };
  exports('OperatorTrends', OperatorTrends);
${registration}`), {
    System: { register(_dependencies, declare) { declare((_name, view) => { render = view; }); } },
    URLSearchParams, calls, groups, operators,
    testReact: {
      createElement: (type, props, ...children) => ({ type, props, children }),
      useMemo: (compute) => compute(),
      useState(initial) {
        const i = index++;
        if (i === state.length) state.push(initial);
        return [state[i], (next) => { state[i] = typeof next === 'function' ? next(state[i]) : next; }];
      },
    },
  }, { filename });

  const scope = { job: 'demo', from: 1, to: 100 };
  function draw(selection, kernel = 'MatMulV2') {
    index = 0;
    calls.length = 0;
    const view = render({ scope });
    const [options, ...trends] = calls.map((url) => new URL(url, 'http://localhost'));
    assert.ok(options.pathname.endsWith('/operator-trend-options'));
    assert.deepEqual(Object.fromEntries(options.searchParams), { job: scope.job, from: '1', to: '100' });
    assert.equal(trends.length, selection ? 2 : 0);
    for (const url of trends) {
      assert.ok(url.pathname.endsWith('/operator-trends'));
      assert.deepEqual(JSON.parse(url.searchParams.get('selections')), [selection]);
    }
    if (selection) {
      assert.deepEqual(trends.map((url) => url.searchParams.get('kind')), ['Kernel', 'Communication']);
      assert.deepEqual(JSON.parse(trends[0].searchParams.get('operators')), [kernel]);
    }
    return view.children[0].children;
  }
  const [domain, calculation] = draw({});
  calculation.props.change(['Other']);
  domain.props.groups.setTypes(['tp']);
  draw({ framework: 'tp' }, 'Other');
  domain.props.groups.setIds(['tp_0']);
  draw({ group: 'tp_0' }, 'Other');
  groups.length = 0;
  draw(null);
});

test('all dashboard job variables use summary discovery with the selected time range', async () => {
  const root = resolve(__dirname, '../../../deploy/center/grafana');
  const filename = resolve(root, 'plugins/msmonitor-summary-datasource/module.js');
  const calls = [];
  let Source;
  const backend = {
    async get(url, params) {
      calls.push([url, params.from, params.to]);
      return { jobs: ['train', 'heartbeat-only'] };
    },
  };
  runInNewContext(readFileSync(filename, 'utf8'), {
    System: {
      register(_dependencies, declare) {
        const plugin = declare(() => {});
        plugin.setters[0]({
          DataSourceApi: class {},
          DataSourcePlugin: class { constructor(source) { Source = source; } },
        });
        plugin.setters[1]({ getBackendSrv: () => backend });
        plugin.execute();
      },
    },
  }, { filename });
  const source = new Source({ url: '/proxy' });
  const range = { from: new Date(123), to: new Date(456) };
  for (const level of ['l1', 'l2', 'l3']) {
    const dashboard = JSON.parse(readFileSync(resolve(root, 'dashboards', level + '.json'), 'utf8'));
    const variable = dashboard.templating.list.find((item) => item.name === 'job');
    assert.equal(variable.datasource.uid, 'msmonitor-summary');
    const jobs = await source.metricFindQuery(variable.query, { range });
    assert.deepEqual(calls.pop(), ['/proxy/summary/jobs', 123, 456]);
    assert.deepEqual(jobs.map((job) => job.value), ['train', 'heartbeat-only']);
  }
});
