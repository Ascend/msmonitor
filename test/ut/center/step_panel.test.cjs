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
