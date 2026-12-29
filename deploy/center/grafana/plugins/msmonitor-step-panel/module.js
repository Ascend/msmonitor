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
System.register(['react', '@grafana/data', '@grafana/runtime', '@grafana/ui'], function (exports) {
  let React, PanelPlugin, RefreshEvent, config, getBackendSrv, Combobox, MultiCombobox, useTheme2;
  let h;

  const API = '/api/datasources/proxy/uid/msmonitor-summary/summary/';
  const groupOrder = new Intl.Collator(undefined, { numeric: true });
  const RANK_PAGE_SIZE = 32;
  const MIN_STEP_HIT_RADIUS = 4;
  const PALETTE = ['#5794f2', '#73bf69', '#f2cc0c', '#b877d9', '#ff9830', '#56c0a9'];
  const requests = new Map();
  const EMPTY_GROUPS = [];

  function number(value, digits = 2) {
    return value == null ? '—' : new Intl.NumberFormat('zh-CN', { maximumFractionDigits: digits }).format(value);
  }

  function percent(value) {
    return value == null ? '—' : `${number(value * 100)}%`;
  }

  function fetchShared(url) {
    if (!requests.has(url)) {
      requests.set(url, getBackendSrv().get(url, undefined, undefined, { showErrorAlert: false })
        .finally(() => requests.delete(url)));
    }
    return requests.get(url);
  }

  function queryTarget(endpoint, scope, filters = {}) {
    const { job, from, to, step, windowKey, stepSelection } = scope;
    // A relative time window advances on refresh. Its original selection identifies the view.
    const key = JSON.stringify([endpoint, job, windowKey, stepSelection ?? step, filters]);
    const params = new URLSearchParams();
    for (const [name, value] of Object.entries({ job, from, to, step, ...filters })) {
      if (value != null && value !== '') params.set(name, value);
    }
    return { key, url: API + endpoint + '?' + params, step };
  }

  function useRemote(endpoint, scope, filters = {}, enabled = true) {
    const target = queryTarget(endpoint, scope, filters);
    const latest = React.useRef(target);
    latest.current = target;
    const schedule = React.useRef(null);
    const [state, setState] = React.useState({});
    const key = target.key;
    React.useEffect(() => {
      if (!enabled) return undefined;
      let active = true;
      let busy = false;
      let complete = false;
      let refreshQueued = false;
      let timer;
      const current = () => active && latest.current.key === key;
      const load = async () => {
        timer = undefined;
        const request = latest.current;
        if (!current()) return;
        refreshQueued = false;
        busy = true;
        try {
          let data;
          do {
            data = await fetchShared(request.url);
            if (current() && (!complete || !data.partial)) setState({ key, data, step: request.step });
          } while (current() && data.partial);
          complete = true;
        } catch (err) {
          if (current()) {
            const error = err.data?.message || err.message || '查询失败';
            setState((previous) => ({ ...(previous.key === key ? previous : {}), key, error }));
          }
        } finally {
          busy = false;
          if (current() && refreshQueued) enqueue();
        }
      };
      // Finish the running request, then fetch the newest tick even if several arrived.
      const enqueue = () => {
        refreshQueued = true;
        if (!busy && timer === undefined) timer = setTimeout(load, 120);
      };
      schedule.current = enqueue;
      return () => { active = false; clearTimeout(timer); schedule.current = null; };
    }, [key, enabled]);
    React.useEffect(() => { schedule.current?.(); }, [key, target.url, scope.refresh, scope.tick, enabled]);
    if (!enabled) return {};
    return state.key === key ? state : { pending: true };
  }

  function Hint({ children, error = false }) {
    return h('div', { className: 'msm-hint' + (error ? ' msm-error' : ''), role: error ? 'alert' : undefined }, children);
  }

  function State({ query, children }) {
    if (query.data != null) return h(React.Fragment, null, children(query.data),
      query.error && h(Hint, { error: true }, '刷新失败，显示上次结果。' + query.error));
    if (query.error) return h(Hint, { error: true }, query.error);
    return query.pending ? h(Hint, null, '正在查询…') : null;
  }

  function Select({ label, value, change, options, disabled }) {
    const items = React.useMemo(() => options.map(([key, text]) => h('option', { key, value: key }, text)), [options]);
    return h('label', { className: 'msm-field' }, label,
      h('select', { value, onChange: (event) => change(event.target.value), disabled, 'aria-label': label }, items));
  }

  function Input({ label, value, change, placeholder, type = 'text', width }) {
    return h('label', { className: 'msm-field' }, label,
      h('input', {
        value, type, placeholder, onChange: (event) => change(event.target.value),
        style: width ? { width } : undefined, min: type === 'number' ? 0 : undefined,
      }));
  }

  function Controls({ children }) {
    return h('div', { className: 'msm-controls' }, children);
  }

  function rankRangeLabel(ranks) {
    if (!ranks?.length) return '';
    const spans = [];
    for (let start = 0; start < ranks.length;) {
      let end = start;
      while (end + 1 < ranks.length && ranks[end + 1] === ranks[end] + 1) end++;
      if (end - start >= 2) spans.push(`${ranks[start]}–${ranks[end]}`);
      else spans.push(...ranks.slice(start, end + 1));
      start = end + 1;
    }
    if (spans.length <= 8) return `[${spans.join(', ')}]`;
    return `[${spans.slice(0, 4).join(', ')}, …, ${spans[spans.length - 1]}] · ${ranks.length} 个 Rank`;
  }

  function chartScale(rows, series, unit) {
    const isDuration = unit === 'ms';
    const durations = [];
    let minimum = Infinity;
    let maximum = -Infinity;
    for (const row of rows) {
      for (const line of series) {
        const value = line.get(row);
        if (!Number.isFinite(value)) continue;
        minimum = Math.min(minimum, value);
        maximum = Math.max(maximum, value);
        if (isDuration) durations.push(value);
      }
    }
    if (!durations.length) return { minY: 0, maxY: maximum > 0 ? maximum : 1, unit, divisor: 1 };

    const spread = maximum - minimum;
    let span = spread * 1.1;
    // Sort only when the median's 2% minimum span could exceed the padded data range.
    if (span < Math.max(Math.abs(minimum), Math.abs(maximum)) * 0.02) {
      durations.sort((a, b) => a - b);
      const middle = (durations.length - 1) / 2;
      const median = (durations[Math.floor(middle)] + durations[Math.ceil(middle)]) / 2;
      span = Math.max(span, Math.abs(median) * 0.02);
    }
    if (!span) span = 0.001;
    const lower = minimum - (span - spread) / 2;
    const minY = minimum >= 0 ? Math.max(0, lower) : lower;
    const bounds = { minY, maxY: minY + span };
    if (maximum >= 1000) return { ...bounds, unit: 's', divisor: 1000 };
    if (maximum > 0 && maximum < 1) return { ...bounds, unit: 'μs', divisor: 0.001 };
    return { ...bounds, unit, divisor: 1 };
  }

  function paintChart(canvas, { rows, series, scale, colors, unitOnAxis }) {
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    if (width < 120 || !height || !rows.length) return undefined;
    const ratio = window.devicePixelRatio || 1;
    const pixelWidth = Math.round(width * ratio);
    const pixelHeight = Math.round(height * ratio);
    if (canvas.width !== pixelWidth) canvas.width = pixelWidth;
    if (canvas.height !== pixelHeight) canvas.height = pixelHeight;
    const ctx = canvas.getContext('2d');
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, width, height);
    ctx.setLineDash([]);
    ctx.lineWidth = 1;
    ctx.textAlign = 'start';
    ctx.font = '11px system-ui, sans-serif';
    const padding = { top: 14, right: 20, bottom: 34, left: unitOnAxis ? 74 : 58 };
    const first = rows[0].step;
    const last = rows[rows.length - 1].step;
    const plotWidth = width - padding.left - padding.right;
    const plotHeight = height - padding.top - padding.bottom;
    const bottom = padding.top + plotHeight;
    const x = (step) => padding.left + (last === first ? 0.5 : (step - first) / (last - first)) * plotWidth;
    const { minY, maxY, unit, divisor } = scale;
    const span = maxY - minY;
    const y = (value) => bottom - (value - minY) / span * plotHeight;
    const gridCount = unit === 'Rank' && maxY < 4 ? Math.ceil(maxY) : 4;
    const tickSize = span / gridCount / divisor;
    const tickDigits = Math.min(20, Math.max(3, Math.ceil(-Math.log10(tickSize))));
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    for (let tick = 0; tick <= gridCount; tick++) {
      const value = minY + span * tick / gridCount;
      ctx.strokeStyle = colors.border;
      ctx.beginPath();
      ctx.moveTo(padding.left, y(value));
      ctx.lineTo(width - padding.right, y(value));
      ctx.stroke();
      ctx.fillStyle = colors.muted;
      ctx.fillText(number(value / divisor, tickDigits), padding.left - 7, y(value));
    }

    if (unitOnAxis) {
      ctx.save();
      ctx.translate(12, padding.top + plotHeight / 2);
      ctx.rotate(-Math.PI / 2);
      ctx.textAlign = 'center';
      ctx.fillText(unit, 0, 0);
      ctx.restore();
    }

    ctx.textAlign = 'center';
    ctx.fillStyle = colors.muted;
    const ticks = Math.max(1, Math.min(8, last - first, Math.floor(plotWidth / 75)));
    for (const step of new Set(Array.from({ length: ticks + 1 }, (_, tick) => Math.round(first + (last - first) * tick / ticks)))) {
      ctx.fillText(String(step), x(step), bottom + 12);
    }
    ctx.fillText('Step', padding.left + plotWidth / 2, height - 7);

    for (const [index, line] of series.entries()) {
      ctx.setLineDash(line.dash ?? []);
      ctx.strokeStyle = ctx.fillStyle = line.color ?? PALETTE[index % PALETTE.length];
      ctx.lineWidth = 1.8;
      let previousStep;
      ctx.beginPath();
      for (const row of rows) {
        const value = line.get(row);
        if (!Number.isFinite(value)) continue;
        const pointX = x(row.step);
        const pointY = y(value);
        if (line.bar) {
          const barWidth = Math.min(24, Math.max(2, 0.65 * plotWidth / Math.max(1, last - first + 1)));
          ctx.fillRect(pointX - barWidth / 2, Math.min(pointY, bottom - 2), barWidth, Math.max(2, bottom - pointY));
        } else if (previousStep === row.step - 1) {
          ctx.lineTo(pointX, pointY);
        } else {
          ctx.moveTo(pointX, pointY);
        }
        previousStep = row.step;
      }
      ctx.stroke();
      if (!line.bar) {
        for (const [index, row] of rows.entries()) {
          const value = line.get(row);
          if (!Number.isFinite(value)) continue;
          const previous = rows[index - 1];
          const next = rows[index + 1];
          const connected = (previous?.step === row.step - 1 && Number.isFinite(line.get(previous))) ||
            (next?.step === row.step + 1 && Number.isFinite(line.get(next)));
          if (rows.length > 160 && connected) continue;
          ctx.beginPath();
          ctx.arc(x(row.step), y(value), rows.length < 60 ? 2.6 : 1.6, 0, 2 * Math.PI);
          ctx.fill();
        }
      }
    }

    return x;
  }

  function nearest(rows, axis, cursor) {
    let low = 0;
    let high = rows.length - 1;
    while (low < high) {
      const current = (low + high) >> 1;
      if (axis(rows[current].step) < cursor) low = current + 1;
      else high = current;
    }
    if (low > 0 && Math.abs(axis(rows[low - 1].step) - cursor) < Math.abs(axis(rows[low].step) - cursor)) low--;
    const row = rows[low];
    const center = axis(row.step);
    const halfStep = Math.abs(axis(row.step + 1) - center) / 2;
    const hitRadius = Math.max(halfStep, MIN_STEP_HIT_RADIUS);
    return !halfStep || Math.abs(cursor - center) <= hitRadius ? row : undefined;
  }

  function seriesMark(line, index) {
    const color = line.color ?? PALETTE[index % PALETTE.length];
    const style = { color };
    if (line.dash) style.borderTopStyle = !line.dash.length ? 'solid' : line.dash[0] === 2 ? 'dotted' : 'dashed';
    return h('i', { className: line.dash ? 'msm-series-mark msm-line-mark' : 'msm-series-mark', style, 'aria-hidden': true });
  }

  function Chart({ rows, series, unit, colors, detail, seriesDetail, link, label, unitOnAxis = false, hoverStep, onHoverStep, onPickStep, highlightedStep, selectionDisplay = 'details' }) {
    const canvas = React.useRef(null);
    const axis = React.useRef(null);
    const repaint = React.useRef(null);
    const [hover, setHover] = React.useState(null);
    const [localStep, setSelected] = React.useState(null);
    const selected = highlightedStep === undefined ? localStep : highlightedStep;
    const selectedRow = selected == null ? null : rows.find((row) => row.step === selected);
    const hoveredRow = hover && rows.find((row) => row.step === hover.step);
    const current = hoveredRow ?? (selectionDisplay === 'none' ? null : selectedRow);
    const scale = React.useMemo(() => chartScale(rows, series, unit), [rows, series, unit]);
    const duration = (ms) => ms == null ? '—' : `${number(ms / scale.divisor, 4)} ${scale.unit}`;
    React.useLayoutEffect(() => {
      const node = canvas.current;
      if (!node) return undefined;
      const draw = () => {
        axis.current = paintChart(node, { rows, series, scale, colors, unitOnAxis });
      };
      repaint.current = draw;
      draw();
    }, [rows, series, scale, colors, unitOnAxis]);
    const hasRows = rows.length > 0;
    React.useLayoutEffect(() => {
      if (!hasRows || !canvas.current) return undefined;
      const observer = new ResizeObserver(() => repaint.current?.());
      observer.observe(canvas.current);
      return () => observer.disconnect();
    }, [hasRows]);

    if (!rows.length) return h(Hint, null, '所选范围内没有 Step 样本。');
    const pointerRow = (event) => axis.current && nearest(rows, axis.current,
      event.clientX - event.currentTarget.getBoundingClientRect().left);
    const clearHover = () => { setHover(null); onHoverStep?.(null); };
    const move = (event) => {
      const row = pointerRow(event);
      if (!row) {
        clearHover();
        return;
      }
      const left = Math.max(4, Math.min(axis.current(row.step) + 12, event.currentTarget.clientWidth - 228));
      setHover((previous) => previous?.step === row.step && previous.left === left ? previous : { step: row.step, left });
      onHoverStep?.(row.step);
    };
    const samples = current ? series.flatMap((line, index) => {
      const value = line.get(current);
      return Number.isFinite(value) ? [{ line, index, value }] : [];
    }) : [];
    const details = !samples.length ? [] : seriesDetail
      ? samples.map(({ line, index, value }) => ({ line, index, text: seriesDetail(line, current, value, duration) }))
      : detail(current, duration, samples).map((text) => ({ text }));
    const focused = hoveredRow?.step ?? hoverStep ?? selected;
    const span = rows[rows.length - 1].step - rows[0].step;
    const fraction = span ? (focused - rows[0].step) / span : 0.5;
    const padding = unitOnAxis ? 74 : 58;
    return h('div', { className: 'msm-chart' },
      h('div', { className: 'msm-chart-plot' },
        h('canvas', {
          ref: canvas, 'aria-label': `${label}（${scale.unit}）`, role: 'img',
          onMouseMove: move, onMouseLeave: clearHover,
          onClick: (event) => {
            const row = pointerRow(event);
            if (!row) return;
            setSelected(row.step);
            onPickStep?.(row.step);
          },
        }),
        focused != null && h('i', { className: 'msm-crosshair', 'aria-hidden': true,
          style: { left: `calc(${fraction * 100}% + ${padding - fraction * (padding + 20)}px)` } }),
        hoveredRow && details.length > 0 && h('div', { className: 'msm-tooltip', style: { left: hover.left } },
          h('strong', null, `Step ${hoveredRow.step}`),
          details.map(({ line, index, text }) => line
            ? h('div', { className: 'msm-tooltip-series', key: line.label }, seriesMark(line, index), h('span', null, text))
            : h('div', { key: text }, text)))),
      h('div', { className: 'msm-legend' },
        series.map((line, index) => h('span', { key: line.label },
          seriesMark(line, index), line.label)),
        !unitOnAxis && h('span', { className: 'msm-muted' }, scale.unit),
        selectedRow && link && h('a', { href: link(selectedRow.step), className: 'msm-link' }, `查看 Step ${selectedRow.step} 的算子分析 →`)),
      selectedRow && !hover && selectionDisplay !== 'none' && details.length > 0 && h('div', { className: 'msm-muted' },
        `Step ${selectedRow.step} · ${selectionDisplay === 'count' ? samples.length + ' 条曲线' : details.map(({ text }) => text).join(' · ')}`));
  }


  function Brand({ page, scope, timeRange }) {
    const pages = [['l1', 'Step 耗时'], ['l2', '打点与通算掩盖'], ['l3', '域与算子分析']];
    const params = new URLSearchParams(window.location.search);
    const nav = (id) => {
      const query = new URLSearchParams();
      for (const key of ['orgId', 'timezone', 'refresh', 'var-step']) {
        if (params.has(key)) query.set(key, params.get(key));
      }
      for (const key of ['from', 'to']) {
        const raw = timeRange.raw?.[key];
        query.set(key, typeof raw === 'string' ? raw : scope[key]);
      }
      if (scope.job && scope.job !== '$job') query.set('var-job', scope.job);
      return `${config.appSubUrl || ''}/d/msmonitor-${id}?${query}`;
    };
    return h('header', { className: 'msm-brand' },
      h('div', { className: 'msm-wordmark', 'aria-label': 'msMonitor' },
        h('span', { className: 'msm-brand-mark', 'aria-hidden': true }),
        h('span', null, 'ms', h('b', null, 'Monitor'))),
      h('nav', { 'aria-label': '作业监控看板' }, pages.map(([id, title]) => h('a', {
        key: id, href: nav(id), 'aria-current': id === page ? 'page' : undefined,
      }, h('b', null, id.toUpperCase()), title))));
  }

  const STEP_SERIES = [
    { id: 'mean', label: 'mean · 平均', get: (row) => row.mean, color: PALETTE[0] },
    { id: 'max', label: 'max · 最慢', get: (row) => row.slow?.ms, color: '#e08020' },
    { id: 'min', label: 'min · 最快', get: (row) => row.fast?.ms, color: '#24a68d' },
    { id: 'max_diff', label: 'max_diff · 最大差值', get: (row) => row.spread, color: '#9571c8' },
  ];

  function L1Overview({ scope, colors }) {
    const [selected, setSelected] = React.useState(['mean']);
    const [hover, setHover] = React.useState(null);
    const query = useRemote('overview', scope);
    const toggle = (id) => setSelected((values) =>
      values.includes(id) ? values.filter((value) => value !== id) : [...values, id]);
    const series = STEP_SERIES.slice(0, 3).filter(({ id }) => selected.includes(id));
    const diff = selected.includes('max_diff');
    const link = (step) => {
      const params = new URLSearchParams({ from: scope.from, to: scope.to, 'var-job': scope.job, 'var-step': step });
      return (config.appSubUrl || '') + '/d/msmonitor-l3?' + params;
    };
    const details = (row, duration) => [
      ...(selected.includes('mean') && Number.isFinite(row.mean) ? [`平均 ${duration(row.mean)}`] : []),
      ...(selected.includes('max') && Number.isFinite(row.slow?.ms) ? [`最慢 Rank ${row.slow.rank} · ${duration(row.slow.ms)}`] : []),
      ...(selected.includes('min') && Number.isFinite(row.fast?.ms) ? [`最快 Rank ${row.fast.rank} · ${duration(row.fast.ms)}`] : []),
      `${number(row.count)} 个 Rank 已上报${row.expected == null ? '' : ` / 应报 ${number(row.expected)}`}`,
    ];
    return h(React.Fragment, null,
      h('div', { className: 'msm-aggregates', role: 'group', 'aria-label': 'Step 耗时聚合方式' },
        h('span', { className: 'msm-muted' }, '聚合方式'),
        STEP_SERIES.map(({ id, label, color }) => h('button', {
          key: id, type: 'button', 'aria-pressed': selected.includes(id), style: { '--series': color },
          disabled: selected.includes(id) && selected.length === 1, onClick: () => toggle(id),
        }, h('i'), label))),
      h(State, { query }, ({ rows }) => h(React.Fragment, null,
        series.length > 0 && h(Chart, { rows, series, colors, unit: 'ms', label: 'Step 耗时', detail: details,
          unitOnAxis: true, link, hoverStep: hover, onHoverStep: setHover }),
        diff && h('div', { className: 'msm-diff-title' }, 'Step 耗时差异'),
        diff && h(Chart, { rows, colors, unit: 'ms', series: [STEP_SERIES[3]], unitOnAxis: true,
          label: 'Step 耗时差异', hoverStep: hover, onHoverStep: setHover, link,
          detail: (row, duration) => [
            `最慢 Rank ${row.slow.rank} · ${duration(row.slow.ms)}`, `最快 Rank ${row.fast.rank} · ${duration(row.fast.ms)}`,
            `差值 ${duration(row.spread)}`,
          ] }),
        rows.some((row) => row.missing != null) && h('details', { className: 'msm-missing-history' },
          h('summary', null, '逐 Step 缺报 Rank 数'),
          h(Chart, { rows, colors, unit: 'Rank', label: '缺报 Rank 数',
            series: [{ label: '缺报 Rank 数', get: (row) => row.missing, bar: true }],
            detail: (row) => [`实报 ${number(row.count)} / 应报 ${number(row.expected)}`, row.status] })))));
  }

  function SingleRank({ scope, colors }) {
    const [rank, setRank] = React.useState('0');
    const [all, setAll] = React.useState(false);
    const [first, setFirst] = React.useState('');
    const [last, setLast] = React.useState('');
    const validRank = /^[0-9]+$/.test(rank);
    const validRange = /^[0-9]*$/.test(first) && /^[0-9]*$/.test(last) && (!first || !last || +first <= +last);
    const query = useRemote('rank-trend', scope, { rank, all }, validRank);
    return h(React.Fragment, null,
      h(Controls, null,
        h(Input, { label: 'Rank ID', value: rank, change: setRank, type: 'number', width: 96 }),
        h(Select, { label: 'Step 范围', value: String(all), change: (value) => setAll(value === 'true'), options: [['false', '当前时间范围'], ['true', '全部保留 Step']] }),
        h(Input, { label: '起始 Step', value: first, change: setFirst, type: 'number', width: 96 }),
        h(Input, { label: '结束 Step', value: last, change: setLast, type: 'number', width: 96 })),
      !validRank && h(Hint, null, '请输入有效的 Rank ID。'),
      !validRange && h(Hint, null, '请输入有效的起止 Step。'),
      validRange && h(State, { query }, ({ rows }) => h(Chart, {
        rows: rows.filter((row) => (!first || row.step >= +first) && (!last || row.step <= +last)),
        colors, unit: 'ms', label: '单 Rank 与全体平均耗时',
        series: [{ label: `Rank ${rank}`, get: (row) => row.duration }, { label: '各 Rank 平均', get: (row) => row.mean }],
        detail: (_row, duration, samples) => samples.map(({ line, value }) => `${line.label} · ${duration(value)}`),
      })));
  }


  function ageLabel(seconds) {
    if (seconds < 60) return `${seconds} 秒`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`;
    return `${Math.floor(seconds / 3600)} 小时 ${Math.floor(seconds % 3600 / 60)} 分`;
  }

  function Recent({ scope }) {
    const [now, setNow] = React.useState(Date.now);
    React.useEffect(() => {
      const timer = setInterval(() => setNow(Date.now()), 1000);
      return () => clearInterval(timer);
    }, []);
    const query = useRemote('recent', { job: scope.job, refresh: scope.refresh, tick: Math.floor(now / 15000) });
    return h(State, { query }, ({ received, state, step, source }) => {
      if (received == null) return h(Hint, null, '近期没有 Step 上报。');
      const age = Math.max(0, Math.floor(now / 1000 - received));
      const timestamp = new Date(received * 1000).toISOString();
      return h('div', { className: 'msm-stat' },
        h('div', { className: 'msm-muted' }, source === 'receiver' ? '距中心收到最近上报' : '距最近 Step 结束'),
        h('strong', null, ageLabel(age)),
        step != null && h('div', null, `Step ${number(step, 0)}`),
        h('time', { dateTime: timestamp, className: 'msm-muted' },
          timestamp.replace('T', ' ').slice(0, 19) + ' UTC'),
        state && h('div', { className: 'msm-muted' }, `作业状态 · ${state}`));
    });
  }

  function missingMembers(ranks, expected) {
    const spans = [];
    let next = 0;
    let count = 0;
    for (const rank of ranks) {
      if (rank >= expected) break;
      if (rank > next) {
        spans.push(next === rank - 1 ? `${next}` : `${next}–${rank - 1}`);
        count += rank - next;
      }
      next = rank + 1;
    }
    if (next < expected) {
      spans.push(next === expected - 1 ? `${next}` : `${next}–${expected - 1}`);
      count += expected - next;
    }
    return { count, spans };
  }

  function HeartbeatRanks({ ranks }) {
    return h('span', { className: 'msm-heart-ranks' }, ranks.length ? ranks.join(', ') : '暂无 Rank');
  }

  function NodeConnections({ scope }) {
    const [tick, setTick] = React.useState(0);
    const [filter, setFilter] = React.useState('');
    const [selected, setSelected] = React.useState('');
    const [page, setPage] = React.useState(0);
    const storageKey = `msmonitor.expected-ranks.${scope.job}`;
    const [total, setTotal] = React.useState(() => {
      try { return sessionStorage.getItem(storageKey) || ''; } catch { return ''; }
    });
    const setExpected = (value) => {
      setTotal(value);
      try { sessionStorage.setItem(storageKey, value); } catch { /* Some browser modes disable storage. */ }
    };
    React.useEffect(() => {
      const timer = setInterval(() => setTick((value) => value + 1), 15000);
      return () => clearInterval(timer);
    }, []);
    const query = useRemote('nodes', { job: scope.job, refresh: scope.refresh, tick });
    const invalid = total !== '' && (!/^[1-9]\d*$/.test(total) || !Number.isSafeInteger(Number(total)));
    return h(React.Fragment, null,
      h(Controls, null, h(Input, { label: '作业总 Rank 数', type: 'number', value: total, change: setExpected, width: 140, placeholder: '如 8' }),
        h(Input, { label: '查找节点 IP', value: filter, change: (value) => { setFilter(value); setPage(0); }, placeholder: '输入 IP 筛选' })),
      invalid && h(Hint, { error: true }, '总 Rank 数须为正整数。'),
      h(State, { query }, ({ nodes, asOf, timeoutSeconds }) => {
        if (!nodes.length) return h(Hint, null, '尚无 process 心跳，无法判定在线节点或缺报 Rank。');
        const online = nodes.filter((node) => node.online);
        const ranks = [...new Set(online.flatMap((node) => node.ranks))].sort((a, b) => a - b);
        const expected = total && !invalid ? Number(total) : null;
        const missing = expected == null ? null : missingMembers(ranks, expected);
        const chosen = nodes.find((node) => node.ip === selected);
        const matches = nodes.filter((node) => node.ip.includes(filter.trim()));
        const pageSize = 24;
        const pages = Math.max(1, Math.ceil(matches.length / pageSize));
        const visiblePage = Math.min(page, pages - 1);
        return h(React.Fragment, null,
          h('div', { className: 'msm-heart-totals' },
            h('span', null, h('i', { className: 'msm-led online' }), '在线节点 ', h('b', null, number(online.length))),
            h('span', null, h('i', { className: 'msm-led offline' }), '超时节点 ', h('b', null, number(nodes.length - online.length))),
            h('span', null, '已报 Rank ', h('b', null, number(ranks.length))),
            missing && h('span', null, '缺报 Rank ', h('b', { className: missing.count ? 'msm-heart-warn' : '' }, number(missing.count)))),
          missing && h('div', { className: 'msm-heart-missing' },
            h('span', { className: 'msm-muted' }, `应报范围 0–${expected - 1}`),
            missing.count === 0 ? h('span', null, 'Rank 已报齐') : missing.spans.length <= 10
              ? h('span', { className: 'msm-heart-warn' }, `缺报 ${missing.spans.join(', ')}`)
              : h('details', null, h('summary', null, `查看 ${number(missing.count)} 个缺报 Rank`),
                h('span', { className: 'msm-heart-ranks' }, missing.spans.join(', ')))),
          matches.length ? h('div', { className: 'msm-node-grid' },
            matches.slice(visiblePage * pageSize, (visiblePage + 1) * pageSize).map((node) => h('button', {
              type: 'button', className: 'msm-node', key: node.ip, 'aria-pressed': node.ip === selected,
              'aria-label': `${node.ip} ${node.online ? '在线' : '超时'}，${node.ranks.length} 个 Rank`,
              onClick: () => setSelected(node.ip === selected ? '' : node.ip),
            }, h('i', { className: 'msm-led ' + (node.online ? 'online' : 'offline') }), h('b', null, node.ip),
            h('small', null, `${node.online ? '在线' : '超时'} · ${number(node.ranks.length)} Rank`))))
            : h(Hint, null, '无匹配节点。'),
          pages > 1 && h('div', { className: 'msm-pagination' },
            h('button', { disabled: !visiblePage, onClick: () => setPage(visiblePage - 1) }, '上一页'),
            h('span', null, `${visiblePage + 1} / ${pages}`),
            h('button', { disabled: visiblePage + 1 >= pages, onClick: () => setPage(visiblePage + 1) }, '下一页')),
          chosen && h('section', { className: 'msm-node-detail', 'aria-label': `节点 ${chosen.ip} 的 Rank` },
            h('strong', null, chosen.ip), h('span', { className: 'msm-muted' },
              `距最近心跳 ${ageLabel(Math.max(0, Math.floor(asOf - chosen.lastSeen)))} · 最近上报 ${number(chosen.ranks.length)} 个 Rank`),
            h(HeartbeatRanks, { ranks: chosen.ranks })),
          h('div', { className: 'msm-muted' }, `每 15 秒刷新 · 心跳超过 ${timeoutSeconds} 秒标记为超时`));
      }));
  }

  const COVERAGE_LABELS = {
    overlap: 'Communication(Overlapped)',
    uncovered_communication: 'Communication(Not Overlapped)',
    communication: 'Communication',
    kernel_active: 'Computing',
    observed_free: 'Free',
  };
  const AGGREGATIONS = ['mean', 'max', 'min'];
  const AGGREGATE_DASHES = { mean: [], max: [8, 4], min: [2, 4] };

  function PickerField({ label, multiple, className, inputKey, children, ...props }) {
    const id = React.useId();
    const fieldClass = 'msm-field msm-operator-type' + (className ? ' ' + className : '');
    return h('div', { className: fieldClass },
      h('label', { id, htmlFor: id + '-input' }, label),
      h(multiple ? MultiCombobox : Combobox, { key: inputKey, id: id + '-input', 'aria-labelledby': id, ...props }),
      children);
  }

  function MultiSelectField({ label, options, value, change, placeholder, width, className = 'msm-l2-select' }) {
    return h(PickerField, {
      label, multiple: true, className, width, placeholder, disabled: !options.length, isClearable: true, value,
      options: options.map(([value, label]) => ({ value, label })),
      onChange: (items) => change(items.map((item) => item.value)),
    });
  }

  function useGroupSelections(scope) {
    const domains = useRemote('groups', scope);
    const [types, setTypes] = React.useState([]);
    const [ids, setIds] = React.useState([]);
    const groups = domains.data?.groups ?? EMPTY_GROUPS;
    const choices = React.useMemo(() => {
      const names = [...new Set(groups.map((group) => group.type))].sort(groupOrder.compare);
      const selectedTypes = types.filter((type) => names.includes(type));
      const visible = groups.filter((group) => !selectedTypes.length || selectedTypes.includes(group.type))
        .sort((a, b) => groupOrder.compare(a.type, b.type) || (a.ranks?.[0] ?? Infinity) - (b.ranks?.[0] ?? Infinity) || groupOrder.compare(a.id, b.id));
      const rankLabels = visible.map((g) => `${g.type || '未命名'} ${rankRangeLabel(g.ranks) || '成员未上报'}`);
      const duplicates = new Set(), seen = new Set();
      for (const label of rankLabels) {
        if (seen.has(label)) duplicates.add(label);
        seen.add(label);
      }
      const groupOptions = visible.map((g, i) => [g.id, rankLabels[i] + (duplicates.has(rankLabels[i]) ? ` · ${g.id}` : '')]);
      const selectedIds = new Set(ids);
      const selected = visible.filter((group) => selectedIds.has(group.id));
      const selectedFamilies = new Set(selected.map((group) => group.type));
      const captions = new Map(groupOptions);
      // A framework without an explicit range represents the union of its groups.
      const cohorts = [
        ...selectedTypes.filter((type) => !selectedFamilies.has(type)).map((framework) => ({ match: { framework }, label: framework || '未命名' })),
        ...selected.map((g) => ({ match: { group: g.id }, label: captions.get(g.id) })),
      ];
      const missing = [...types.filter((type) => !names.includes(type)), ...ids.filter((id) => !captions.has(id))];
      return { names: [...new Set([...names, ...types])], types, ids, missing,
        groupOptions: [...groupOptions, ...ids.filter((id) => !captions.has(id)).map((id) => [id, id])],
        cohorts: cohorts.length ? cohorts : [{ match: {}, label: '' }] };
    }, [groups, types, ids]);
    return { ...choices, missing: domains.data ? choices.missing : [], ready: !choices.missing.length && (Boolean(domains.data) || (!types.length && !ids.length)),
      missingTopology: Boolean(domains.data) && !groups.length && !choices.missing.length, error: domains.error, setIds,
      setTypes: (next) => {
        setTypes(next);
        if (next.length) setIds((current) => current.filter((id) => groups.some((g) => g.id === id && next.includes(g.type))));
      } };
  }

  function DomainControls({ groups, aggregates, setAggregates }) {
    return h(React.Fragment, null,
      h(MultiSelectField, { label: '聚合方式', value: aggregates, options: AGGREGATIONS.map((a) => [a, a]), placeholder: 'mean',
        change: (next) => setAggregates(next.length ? next : ['mean']) }),
      h(MultiSelectField, { label: '框架通信域名称', value: groups.types, change: groups.setTypes, placeholder: '全部 Rank',
        options: groups.names.map((name) => [name, name || '未命名']) }),
      h(MultiSelectField, { label: '成员 Rank 范围', value: groups.ids, change: groups.setIds, placeholder: '全部范围', options: groups.groupOptions }),
      groups.missing.length > 0 && h(Hint, null, '当前时间范围没有所选通信域或成员组：' + groups.missing.join('、') + '。请调整时间范围或清除筛选。'));
  }

  function groupedSeries(keys, cohorts, aggregates, rows, labels, colorOffset = 0) {
    const result = [];
    for (const [i, cohort] of cohorts.entries()) {
      // A source or framework may have no samples for some marker names.
      const present = new Set();
      for (const row of rows) {
        for (const key of Object.keys(row.series[i] ?? {})) present.add(key);
      }
      for (const [j, key] of keys.entries()) {
        if (!present.has(key)) continue;
        const name = labels?.[key] ?? key;
        const index = colorOffset + i * keys.length + j;
        const color = PALETTE[index] ?? `hsl(${Math.round(index * 137.508) % 360} 59% 52%)`;
        for (const aggregate of aggregates) {
          const field = aggregate === 'mean' ? 'value' : aggregate;
          const label = [name, cohort.label, aggregate].filter(Boolean).join(' · ');
          result.push({ label, color, dash: aggregates.length > 1 ? AGGREGATE_DASHES[aggregate] : undefined,
            stat: (row) => row.series[i]?.[key], get: (row) => row.series[i]?.[key]?.[field] });
        }
      }
    }
    return result;
  }

  function CoverageRankTable({ scope, steps, selected, onSelect, selections, ranks, enabled }) {
    const listId = React.useId();
    const [sort, setSort] = React.useState({ field: 'uncovered_communication', order: 'desc' });
    const pageKey = JSON.stringify([selected, ranks, selections]);
    const [paging, setPaging] = React.useState({});
    const page = paging.key === pageKey ? paging.page : 1;
    const setPage = (value) => setPaging({ key: pageKey, page: value });
    const valid = selected === '' || (/^\d+$/.test(selected) && Number.isSafeInteger(Number(selected)));
    const query = useRemote('coverage-ranks', scope, { step: selected, ranks, selections,
      sort: sort?.field ?? 'rank', order: sort?.order ?? 'asc', page, page_size: 64 }, enabled && valid);
    const columns = [['rank', 'Rank'], ...Object.entries(COVERAGE_LABELS)];
    const applySort = (next) => { setSort(next); setPage(1); };
    const changeSort = (field) => {
      const first = field === 'rank' ? 'asc' : 'desc';
      if (sort?.field !== field) {
        applySort({ field, order: first });
      } else if (sort.order === first) {
        applySort({ field, order: first === 'desc' ? 'asc' : 'desc' });
      } else {
        applySort(null);
      }
    };
    const showStep = (value) => { setPage(1); onSelect(value); };
    return h('section', { className: 'msm-rank-detail', 'aria-label': '各 Rank 耗时排名' },
      h('div', { className: 'msm-rank-toolbar' }, h('strong', null, '各 Rank 耗时排名'),
        h('label', { className: 'msm-field' }, 'Step 选择',
          h('input', { 'aria-label': 'Step 选择', inputMode: 'numeric', list: listId, placeholder: '最新 Step', value: selected,
            onChange: (event) => showStep(event.target.value) })),
        h('datalist', { id: listId }, steps.map((s) => h('option', { key: s, value: String(s) }))),
        selected !== '' && h('button', { type: 'button', onClick: () => showStep('') }, '查看最新 Step'),
        sort && h('button', { type: 'button', onClick: () => applySort(null) }, '取消排序')),
      !valid && h(Hint, { error: true }, '请输入有效的 Step 编号。'),
      h(State, { query }, ({ step, rows, total, page: current, page_size: size }) => h(React.Fragment, null,
        step != null && h('span', { className: 'msm-muted' }, `Step ${step} · 耗时（ms）`),
        rows.length ? h('div', { className: 'msm-table-wrap' },
          h('table', { className: 'msm-table msm-coverage-ranks', 'aria-label': `Step ${step} 各 Rank 耗时（ms）` },
            h('thead', null, h('tr', null, h('th', { scope: 'col' }, sort && sort.field !== 'rank' ? '名次' : '序号'), columns.map(([field, title]) => {
              const active = sort?.field === field;
              return h('th', { key: field, scope: 'col', 'aria-sort': active ? sort.order === 'asc' ? 'ascending' : 'descending' : 'none' },
                h('button', { type: 'button', onClick: () => changeSort(field), 'aria-label': `按 ${title} 排序` },
                  title, field === 'rank' ? '' : ' (ms)', active ? sort.order === 'desc' ? ' ↓' : ' ↑' : ''));
            }))),
            h('tbody', null, rows.map((row, i) => h('tr', { key: row.rank },
              h('td', null, (current - 1) * size + i + 1), h('td', null, row.rank),
              Object.keys(COVERAGE_LABELS).map((field) => h('td', { key: field }, number(row.values[field], 3))))))))
          : h(Hint, null, '当前 Step 和筛选范围内没有 Rank 数据。'),
        total > 0 && h('div', { className: 'msm-pagination' },
          h('span', { className: 'msm-muted' }, `共 ${number(total)} 个 Rank · 每页 ${size} 个 · 第 ${current} / ${Math.ceil(total / size)} 页`),
          h('button', { type: 'button', disabled: current <= 1, onClick: () => setPage(current - 1) }, '上一页'),
          h('button', { type: 'button', disabled: current * size >= total, onClick: () => setPage(current + 1) }, '下一页')))));
  }

  function L2({ scope, colors, mode }) {
    const coverage = mode === 'coverage';
    const groups = useGroupSelections(scope);
    const [aggregates, setAggregates] = React.useState(['mean']);
    const [sources, setSources] = React.useState([]);
    const [names, setNames] = React.useState([]);
    const [ranks, setRanks] = React.useState('');
    const [picked, setPicked] = React.useState('');
    const cohorts = groups.cohorts.flatMap((group) => sources.length ? sources.map((source) => ({
      match: { ...group.match, source }, label: [group.label, source].filter(Boolean).join(' · '),
    })) : [group]);
    const selections = JSON.stringify(cohorts.map((c) => c.match));
    const query = useRemote(coverage ? 'coverage-duration' : 'ranges', scope, { selections, ranks, progressive: true }, groups.ready);
    const availableNames = query.data?.names ?? [];
    const nameOptions = [...new Set([...availableNames, ...names])].map((n) => [n, n]);
    return h(React.Fragment, null,
      h(Controls, null,
        h(DomainControls, { groups, aggregates, setAggregates }),
        coverage ? h(Input, { label: 'Rank', value: ranks, change: setRanks, placeholder: '全部，如 1,2', width: 120 })
          : h(React.Fragment, null,
            h(MultiSelectField, { label: '打点名称', value: names, change: setNames, placeholder: '全部打点', options: nameOptions }),
            h(MultiSelectField, { label: '采集来源', value: sources, change: setSources, placeholder: '全部来源',
              options: [['Host', 'Host'], ['Device', 'Device']] }))),
      groups.error && h(Hint, { error: true }, groups.error),
      query.data?.partial && h('div', { className: 'msm-muted', role: 'status' }, `已加载 ${number(query.data.rows.length)} 个 Step，正在补齐所选时间范围…`),
      h(State, { query }, ({ rows, names: allNames }) => {
        const keys = coverage ? Object.keys(COVERAGE_LABELS) : names.length ? names : allNames;
        const series = groupedSeries(keys, cohorts, aggregates, rows, coverage ? COVERAGE_LABELS : undefined);
        if (!series.length) return h(Hint, null, '筛选范围内没有符合条件的样本。');
        const seriesDetail = (line, row, value, duration) => {
          const stat = line.stat(row);
          return `${line.label} · ${duration(value)}${coverage ? '' : ` · 共 ${number(stat.count)} 次`} · ${number(stat.ranks)} 个 Rank`;
        };
        const selected = picked !== '' && rows.some((row) => row.step === Number(picked)) ? Number(picked) : null;
        return h(Chart, { rows, series, colors, seriesDetail, unit: 'ms', unitOnAxis: true, selectionDisplay: coverage ? 'none' : 'details',
          label: `${coverage ? 'Overlap Analysis' : '每次调用平均耗时'} · ${aggregates.join(', ')}`,
          onPickStep: coverage ? (s) => setPicked(String(s)) : undefined, highlightedStep: coverage ? selected : undefined });
      }),
      coverage && h(CoverageRankTable, { scope, steps: (query.data?.rows ?? []).map((r) => r.step),
        selected: picked, onSelect: setPicked, selections, ranks, enabled: groups.ready }));
  }

  function rankIntervals(tokens, band) {
    if (!band) return tokens.join(',');
    if (!tokens.length) return band.first + '-' + band.last;
    const spans = [];
    for (const token of tokens) {
      for (const span of token.split(',')) {
        const [first, last = first] = span.split('-').map(Number);
        const lo = Math.max(first, band.first);
        const hi = Math.min(last, band.last);
        if (lo <= hi) spans.push(lo === hi ? String(lo) : lo + '-' + hi);
      }
    }
    return spans.join(',');
  }

  function useSearch(endpoint, scope, filters) {
    const target = queryTarget(endpoint, scope, filters);
    const latest = React.useRef(target.url);
    latest.current = target.url;
    // An open menu keeps its input across ticks. The next search uses the current window.
    const search = React.useCallback((q) => fetchShared(latest.current + '&q=' + encodeURIComponent(q)), []);
    return { key: target.key, search };
  }

  function ComparisonPicker({ scope, list, label, placeholder, selection, framework, value, change }) {
    const multiple = list === 'ranks';
    const { key, search } = useSearch('group-search', scope, { list, framework, selections: selection, limit: 20 });
    const options = React.useCallback(async (input) => {
      const q = input.trim();
      if (multiple && /[,-]/.test(q)) {
        const spans = q.replace(/\s/g, '').split(',');
        if (!spans.every((span) => /^\d+(?:-\d+)?$/.test(span))) return [];
        if (spans.some((span) => { const [a, b = a] = span.split('-').map(Number); return b < a; })) return [];
        return [{ value: spans.join(','), label: 'Rank ' + spans.join(',') }];
      }
      const reply = await search(q);
      return reply.items.map((item) => {
        const key = String(item.id);
        if (multiple) return { value: key, label: 'Rank ' + key };
        if (list === 'frameworks') return { value: key, label: key || '未命名' };
        const sample = item.sample_ranks || [];
        const prefix = rankRangeLabel(sample);
        return { value: key, label: (sample.length < item.count ? prefix + '… (' + item.count + ' Rank)' : prefix) + ' · ' + key };
      });
    }, [search, multiple, list]);
    return h(PickerField, { label, multiple, inputKey: key, width: 32, placeholder, options,
      isClearable: true, value, onChange: (items) => change(items || (multiple ? [] : null)) });
  }

  function RankBars({ data, series, sort, order, setSort, setOrder, setPage, zoom, setZoom }) {
    const totalPages = Math.max(1, Math.ceil(data.total / data.page_size));
    const page = data.page;
    const [pageText, setPageText] = React.useState(String(page));
    React.useEffect(() => setPageText(String(page)), [page]);
    const jump = () => {
      if (/^\d+$/.test(pageText)) setPage(Math.min(totalPages, Math.max(1, Number(pageText))));
      else setPageText(String(page));
    };
    const max = data.max_ms || 0;
    const unit = max >= 1000 ? 's' : max > 0 && max < 1 ? 'µs' : 'ms';
    const divisor = unit === 's' ? 1000 : unit === 'µs' ? 0.001 : 1;
    const valueText = (ms) => ms == null ? '未上报' : number(ms / divisor, 5) + ' ' + unit;
    const bins = data.overview || [];
    const binScale = Math.max(0, ...bins.map((b) => b.max_ms ?? 0));
    const overviewName = data.overview_operator?.name;
    return h(React.Fragment, null,
      h('div', { className: 'msm-controls msm-rank-toolbar' },
        h(Select, { label: '排序指标', options: [['rank', 'Rank'], ...series.map((s) => [s.key, s.label])],
          value: sort, change: setSort }),
        h(Select, { label: '排序方向', options: [['asc', '升序'], ['desc', '降序']], value: order, change: setOrder }),
        h('span', { className: 'msm-muted' }, 'Step ' + data.step + ' · 已上报 ' + number(data.reported) + ' / ' + number(data.total) + ' 个 Rank'),
        zoom && h('button', { onClick: () => setZoom(null) }, '清除概览范围 ' + zoom.first + '–' + zoom.last)),
      bins.length > 0 && data.total > RANK_PAGE_SIZE && h('div', { className: 'msm-rank-overview' },
        h('span', { className: 'msm-muted' }, 'Rank 范围概览 · ' + overviewName + ' 最大值（点击查看成员）'),
        h('div', { className: 'msm-rank-bins' }, bins.map((b) => {
          const label = 'Rank ' + b.first + '–' + b.last + ' · ' + b.count + ' 个 Rank · ' +
            (b.max_ms == null ? '未上报' : '最大值 ' + valueText(b.max_ms) + ' · Rank ' + b.max_rank);
          return h('button', { key: b.first, title: label, 'aria-label': label, onClick: () => setZoom(b) },
            h('span', { style: { height: (binScale && b.max_ms != null ? 100 * b.max_ms / binScale : 0) + '%' } }));
        })),
        h('div', { className: 'msm-rank-ends' }, h('span', null, 'Rank ' + bins[0].first), h('span', null, 'Rank ' + bins[bins.length - 1].last))),
      !data.rows.length ? h(Hint, null, '所选范围内没有成员 Rank。') : h(React.Fragment, null,
        h('div', { className: 'msm-legend msm-rank-legend' }, series.map((s) => h('span', { key: s.key },
          seriesMark(s), s.label))),
        h('div', { className: 'msm-rank-plot', 'aria-label': '所选 Step 各 Rank 的算子累计耗时' },
          data.rows.map((row) => h('div', { key: row.rank, className: 'msm-rank-bargroup' },
            h('strong', null, 'Rank ' + row.rank),
            h('div', null, series.map((s) => {
              const ms = row.values?.[s.kind]?.[s.name];
              const detail = 'Step ' + data.step + ' · Rank ' + row.rank + ' · ' + s.label + ' · ' +
                (ms == null ? '未上报' : number(ms, 6) + ' ms');
              return h('div', { key: s.key, className: 'msm-rank-barline', title: detail, 'aria-label': detail },
                h('div', { className: 'msm-rank-bartrack' }, ms != null && h('i', {
                  style: { width: (max > 0 ? 100 * ms / max : 0) + '%', backgroundColor: s.color } })),
                h('span', null, ms == null ? '—' : valueText(ms)));
            }))))),
        h('div', { className: 'msm-pagination' },
          h('span', null, '每页 ' + data.page_size + ' 个 Rank · 共 ' + number(totalPages) + ' 页'),
          h('button', { disabled: page <= 1, onClick: () => setPage(page - 1) }, '上一页'),
          h('input', { 'aria-label': '页码', type: 'number', min: 1, max: totalPages, value: pageText,
            onChange: (e) => setPageText(e.target.value), onBlur: jump, onKeyDown: (e) => { if (e.key === 'Enter') jump(); } }),
          h('button', { disabled: page >= totalPages, onClick: () => setPage(page + 1) }, '下一页'))));
  }

  function OperatorRankComparison({ scope, stepPicker }) {
    const [framework, setFramework] = React.useState(null);
    const [group, setGroup] = React.useState(null);
    const [ranks, setRanks] = React.useState([]);
    const [sort, setSort] = React.useState('rank');
    const [order, setOrder] = React.useState('asc');
    const [page, setPage] = React.useState(1);
    const [zoom, setZoom] = React.useState(null);
    const selections = JSON.stringify([group ? { group: group.value } : framework ? { framework: framework.value } : {}]);
    const members = rankIntervals(ranks.map((r) => r.value), zoom);
    const types = useRemote('operator-rank-options', scope, { selections, ranks: members }, !zoom || members !== '');
    const options = types.step === scope.step ? types.data?.operators : undefined;
    const kernel = useOperatorNames(options?.Kernel ?? [], 'MatMulV2');
    const comm = useOperatorNames(options?.Communication ?? [], 'hcom_allReduce_');
    const operators = { Kernel: kernel.selected, Communication: comm.selected };
    const series = Object.entries(operators).flatMap(([kind, names]) => names.map((name) => ({
      key: kind + ':' + name, kind, name, label: (kind === 'Kernel' ? '计算 · ' : '通信 · ') + name,
    }))).map((s, i) => ({ ...s, color: i < PALETTE.length ? PALETTE[i] : 'hsl(' + (i * 137.5 % 360) + ', 62%, 52%)' }));
    const activeSort = series.some((s) => s.key === sort) ? sort : 'rank';
    const query = useRemote('operator-ranks', scope, { selections, ranks: members, operators: JSON.stringify(operators),
      sort: activeSort, order, page, page_size: RANK_PAGE_SIZE }, series.length > 0 && (!zoom || members !== ''));
    const resetPage = () => { setPage(1); setZoom(null); };
    const pickNames = (label, names) => h(OperatorTypeSelect, { label, names: names.names, value: names.selected,
      change: (next) => { names.change(next); resetPage(); } });
    const changeOrder = (next) => { setOrder(next); setPage(1); };
    const changeSort = (next) => { setSort(next); setOrder(next === 'rank' ? 'asc' : 'desc'); resetPage(); };
    return h(React.Fragment, null,
      h(Controls, null, stepPicker,
        h(ComparisonPicker, { scope, list: 'frameworks', label: '框架通信域名称', placeholder: '全部通信域', value: framework,
          change: (next) => { setFramework(next); setGroup(null); setRanks([]); resetPage(); } }),
        h(ComparisonPicker, { scope, list: 'groups', framework: framework?.value, label: '成员 Rank 范围',
          placeholder: '全部范围', value: group, change: (next) => { setGroup(next); setRanks([]); resetPage(); } }),
        h(ComparisonPicker, { scope, list: 'ranks', selection: selections, label: 'Rank 子集', placeholder: '全部成员，可输入 1,3-7',
          value: ranks, change: (next) => { setRanks(next); resetPage(); } }),
        pickNames('计算算子类型', kernel), pickNames('通信算子类型', comm)),
      h(State, { query: types }, () => series.length
        ? h(State, { query }, (data) => h(RankBars, { data, series, sort: activeSort, order, setSort: changeSort,
          setOrder: changeOrder, setPage, zoom, setZoom: (next) => { setZoom(next); setPage(1); } }))
        : h(Hint, null, options?.Kernel?.length || options?.Communication?.length
          ? '请选择要比较的算子类型。' : '所选范围内没有算子类型。')));
  }

  function KdeDistribution({ rank, step, profiles, max }) {
    const streamCounts = new Map();
    const devicesByStream = new Map();
    for (const { stream, device } of profiles) {
      streamCounts.set(stream, (streamCounts.get(stream) || 0) + 1);
      if (!devicesByStream.has(stream)) devicesByStream.set(stream, new Set());
      devicesByStream.get(stream).add(device);
    }
    const groups = profiles.map((profile) => ({
      ...profile,
      label: streamCounts.get(profile.stream) > 1
        ? [profile.stream || '—', devicesByStream.get(profile.stream).size > 1 && '设备 ' + (profile.device || '—'),
          profile.comm_group, profile.name, profile.execution].filter(Boolean).join(' · ')
        : profile.stream || '—',
    }));
    const columns = ['Stream', '簇', '调用次数', '占比', '最小 · ms', 'P50 · ms', 'P99 · ms', '最大 · ms'];

    const chartRows = groups.map((group, index) => {
      const bars = group.clusters.map((row) => h('div', { className: 'msm-bar-row', key: row.id },
        h('span', null, `簇 ${row.id}`),
        h('div', { className: 'msm-kde-track' },
          h('i', { style: { left: `${row.min / max * 100}%`, width: `${(row.max - row.min) / max * 100}%` } }),
          h('b', { style: { left: `${row.p50 / max * 100}%` } }))));
      return h(React.Fragment, { key: index },
        h('div', { className: 'msm-kde-stream' }, h('span', null, `Stream ${group.label}`),
          group.calls != null && h('span', { className: 'msm-muted' }, `${number(group.calls)} 次调用`)),
        bars);
    });
    const tableRows = groups.flatMap((group, index) => group.clusters.map((row) => {
      const cells = [group.label, row.id, number(row.calls), percent(row.share),
        number(row.min, 5), number(row.p50, 5), number(row.p99, 5), number(row.max, 5)];
      return h('tr', { key: `${index}:${row.id}` }, cells.map((value, column) => h('td', { key: columns[column] }, value)));
    }));

    return h(React.Fragment, null,
      h('div', { className: 'msm-bars msm-kde', role: 'group', 'aria-label': `Rank ${rank} · Step ${step} KDE 分布，线段表示最小到最大耗时，圆点表示 P50` },
        chartRows,
        h('div', { className: 'msm-bar-row msm-axis' }, h('span', null, '耗时 · ms'),
          h('div', { className: 'msm-axis-labels' }, h('span', null, '0'), h('span', null, number(max / 2, 5)), h('span', null, number(max, 5))))),
      h('div', { className: 'msm-table-wrap msm-kde-table' },
        h('table', { className: 'msm-table', 'aria-label': `Rank ${rank} · Step ${step} KDE 簇明细` },
          h('thead', null, h('tr', null, columns.map((column) => h('th', { key: column, scope: 'col' }, column)))),
          h('tbody', null, tableRows))));
  }

  function RankKde({ scope, kind, rank, max, updateScale }) {
    const [operator, setOperator] = React.useState('');
    const [stream, setStream] = React.useState('');

    const picks = useRemote('kde-options', scope, { kind, rank });
    const choices = picks.data?.choices || [];
    const preferred = kind === 'Kernel' ? 'FlashAttentionScore' : 'hcom_allReduce_';
    const distinct = (values) => [...new Set(values)].sort(groupOrder.compare);
    const names = distinct(choices.map((choice) => choice.operator));
    const chosenOperator = names.includes(operator) ? operator : names.includes(preferred) ? preferred : names[0];
    const streams = distinct(choices.filter((choice) => choice.operator === chosenOperator)
      .map((choice) => choice.stream).filter(Boolean));
    const chosenStream = streams.includes(stream) ? stream : '';
    const query = useRemote('kde', scope, { kind, rank, operator: chosenOperator }, Boolean(chosenOperator));
    const profiles = (query.data?.profiles || []).filter((profile) => !chosenStream || profile.stream === chosenStream);
    const localMax = profiles.reduce((limit, profile) =>
      profile.clusters.reduce((largest, row) => Math.max(largest, row.max), limit), 0);
    React.useEffect(() => {
      updateScale(rank, localMax);
      return () => updateScale(rank, 0);
    }, [rank, localMax, updateScale]);
    const options = (values) => values.length ? values.map((value) => [value, value || '—']) : [['', '无可用项']];

    return h('section', { className: 'msm-kde-rank', 'aria-label': `Rank ${rank} 分簇结果` },
      h('h3', null, `Rank ${rank}`),
      h(Controls, null,
        h(Select, {
          label: '算子类型', value: chosenOperator ?? '', options: options(names), disabled: !names.length,
          change: (value) => { setOperator(value); setStream(''); },
        }),
        h(Select, {
          label: 'Stream', value: chosenStream, change: setStream, disabled: !streams.length,
          options: [['', '全部 Stream'], ...streams.map((value) => [value, value])],
        })),
      picks.error && h(Hint, { error: true }, picks.data ? '刷新失败，显示上次筛选项。' + picks.error : picks.error),
      picks.pending && h(Hint, null, '正在查询筛选项…'),
      picks.data && !chosenOperator && h(Hint, null, `Rank ${rank} 在 Step ${picks.step} 没有该类别的算子样本。`),
      query.data && query.step !== scope.step && h('span', { className: 'msm-muted' }, '当前显示 Step ' + query.step),
      h(State, { query }, () => profiles.length
        ? h(KdeDistribution, { rank, step: query.step, profiles, max: Math.max(max, localMax, 0.000001) })
        : h(Hint, null, `Rank ${rank} 在当前筛选条件下没有分簇数据。`)));
  }

  function Kde({ scope, mode, stepPicker }) {
    const kind = mode === 'kde-communication' ? 'Communication' : 'Kernel';
    const [ranks, setRanks] = React.useState(null);
    const [maxByRank, setMaxByRank] = React.useState({});
    const setDefaultRank = React.useCallback((id) => setRanks((previous) => previous ?? [String(id)]), []);
    const updateScale = React.useCallback((rank, value) => {
      setMaxByRank((previous) => {
        if ((previous[rank] || 0) === value) return previous;
        const next = { ...previous };
        if (value) next[rank] = value;
        else delete next[rank];
        return next;
      });
    }, []);
    const selected = ranks ?? [];
    const max = selected.reduce((largest, rank) => Math.max(largest, maxByRank[rank] || 0), 0);
    return h(React.Fragment, null,
      h(Controls, null, stepPicker, h(RankPicker, {
        scope, value: selected, change: setRanks, placeholder: '选择 Rank',
        onDefaultRank: ranks === null ? setDefaultRank : undefined,
      })),
      !selected.length && h(Hint, null, '请选择 Rank 查看分簇数据。'),
      selected.map((rank) => h(RankKde, { key: rank, rank, scope, kind, max, updateScale })));
  }

  function RankPicker({ scope, value, change, placeholder, onDefaultRank }) {
    const { job, from, to, windowKey, refresh } = scope;
    const rankScope = { job, from, to, windowKey, refresh };
    const { key, search } = useSearch('rank-search', rankScope);
    const loadOptions = React.useCallback(async (input) => {
      const prefix = input.trim().replace(/^rank\s*/i, '');
      if (prefix && !/^\d+$/.test(prefix)) return [];
      const result = await search(prefix);
      return result.ranks.map((rank) => ({ value: String(rank), label: 'Rank ' + rank }));
    }, [search]);
    const initial = useRemote('rank-search', rankScope, {}, Boolean(onDefaultRank));
    const first = initial.data?.ranks[0];
    React.useEffect(() => {
      if (first != null && onDefaultRank) onDefaultRank(String(first));
    }, [first, onDefaultRank]);
    return h(PickerField, { label: 'Rank', multiple: true, inputKey: key, width: 32,
      placeholder, options: loadOptions, isClearable: true,
      value: value.map((rank) => ({ value: rank, label: `Rank ${rank}` })),
      onChange: (items) => change(items.map((item) => item.value)) },
    initial.error && h(Hint, { error: true }, initial.error));
  }

  function OperatorTypeSelect({ label, names, value, change }) {
    return h(MultiSelectField, { label, value, change, width: 32, className: '', placeholder: '选择算子类型',
      options: names.map((name) => [name, name]) });
  }

  function useOperatorNames(names, preferred) {
    const [picked, change] = React.useState(null);
    const selected = React.useMemo(() => {
      const available = picked?.filter((name) => names.includes(name)) ?? [];
      const fallback = names.includes(preferred) ? preferred : names[0];
      return available.length || picked?.length === 0 || !fallback ? available : [fallback];
    }, [picked, names, preferred]);
    return { names, selected, change };
  }

  function useOperatorTrend(scope, selections, kind, names, preferred) {
    const { selected, change } = useOperatorNames(names, preferred);
    const query = useRemote('operator-trends', scope,
      { kind, selections, operators: JSON.stringify(selected) }, selections !== null && selected.length > 0);
    return { names, selected, change, query };
  }

  function OperatorTrends({ scope, colors }) {
    const groups = useGroupSelections(scope);
    const [aggregates, setAggregates] = React.useState(['mean']);
    const [hoverStep, setHoverStep] = React.useState(null);
    // Keep the operator list stable across domain changes. Only the trends need membership.
    const typesQuery = useRemote('operator-trend-options', scope);
    const selections = groups.ready ? JSON.stringify(groups.cohorts.map((cohort) => cohort.match)) : null;
    const types = typesQuery.data?.operators;
    const kernel = useOperatorTrend(scope, selections, 'Kernel', types?.Kernel ?? [], 'MatMulV2');
    const communication = useOperatorTrend(scope, selections, 'Communication',
      types?.Communication ?? [], 'hcom_allReduce_');

    // Keep both step axes aligned even when only one operator kind reported a step.
    const aligned = React.useMemo(() => {
      const kernelRows = new Map((kernel.query.data?.rows ?? []).map((row) => [row.step, row]));
      const commRows = new Map((communication.query.data?.rows ?? []).map((row) => [row.step, row]));
      const steps = [...new Set([...kernelRows.keys(), ...commRows.keys()])].sort((a, b) => a - b);
      return [kernelRows, commRows].map((rows) => steps.map((step) => rows.get(step) ?? { step, series: [] }));
    }, [kernel.query.data, communication.query.data]);

    const chart = (title, { names, selected, query }, rows, colorOffset) =>
      h('section', { className: 'msm-operator-trend', 'aria-label': title },
        h('strong', { className: 'msm-muted' }, title),
        selected.length ? h(State, { query }, () => {
          const series = groupedSeries(selected, groups.cohorts, aggregates, rows, undefined, colorOffset);
          return series.length ? h(Chart, {
            rows, colors, label: title, series, unit: 'ms', unitOnAxis: true,
            hoverStep, onHoverStep: setHoverStep, selectionDisplay: 'count',
            seriesDetail: (line, row, value, duration) =>
              `${line.label} · ${duration(value)} · ${number(line.stat(row).ranks)} 个实报 Rank`,
          }) : h(Hint, null, '所选成员范围内没有此类算子的耗时样本。');
        }) : h(Hint, null, names.length ? '请选择算子类型。' : '所选范围内没有可用算子类型。'));

    return h(React.Fragment, null,
      h(Controls, null,
        h(DomainControls, { groups, aggregates, setAggregates }),
        h(OperatorTypeSelect, { label: '计算算子类型', names: kernel.names, value: kernel.selected, change: kernel.change }),
        h(OperatorTypeSelect, { label: '通信算子类型', names: communication.names, value: communication.selected, change: communication.change })),
      groups.error && h(Hint, { error: true }, groups.error),
      groups.missingTopology && h(Hint, null, '当前时间范围未找到通信域成员，趋势按全部实报 Rank 聚合。'),
      groups.ready && h(State, { query: typesQuery }, () => h('div', { className: 'msm-operator-trends' },
        chart('计算算子耗时', kernel, aligned[0], 0),
        chart('通信算子耗时', communication, aligned[1], 2))));
  }

  function StepPicker({ steps, latest, value, change }) {
    const catalog = React.useRef(steps);
    catalog.current = steps;
    const latestLabel = (step) => step == null ? '最新 Step' : '最新 Step（' + step + '）';
    const loadOptions = React.useCallback(async (input) => {
      const prefix = input.trim().replace(/^step\s*/i, '');
      const available = catalog.current;
      const options = [];
      if (!prefix || '最新'.includes(prefix)) options.push({ value: 'latest', label: latestLabel(latest) });
      const add = (step) => options.push({ value: step, label: 'Step ' + step });
      if (available.includes(prefix)) add(prefix);
      for (const step of available) {
        if (step !== prefix && step.startsWith(prefix)) add(step);
        if (options.length >= 50) break;
      }
      return options;
    }, [latest]);
    return h(PickerField, { label: 'Step', width: 24, options: loadOptions,
      value: { value, label: value === 'latest' ? latestLabel(latest) : 'Step ' + value },
      onChange: (item) => change(item.value) });
  }

  function StepAnalysis({ scope, mode, linkedStep }) {
    const [preferred, setStep] = React.useState(() => /^\d+$/.test(linkedStep) ? linkedStep : 'latest');
    const catalog = useRemote('overview', scope);
    const steps = React.useMemo(() => (catalog.data?.rows || []).map((row) => String(row.step)).reverse(), [catalog.data]);
    return h(State, { query: catalog }, () => {
      const latest = catalog.data.latest_step == null ? null : String(catalog.data.latest_step);
      const picker = h(StepPicker, { steps, latest, value: preferred, change: setStep });
      const step = preferred === 'latest' ? latest : preferred;
      if (step == null || !steps.includes(step)) return h(React.Fragment, null, h(Controls, null, picker),
        h(Hint, null, step == null ? '当前时间范围没有已上报的 Step。' : '当前时间范围没有所选 Step，请调整时间范围或选择其他 Step。'));
      return h(mode === 'operator-ranks' ? OperatorRankComparison : Kde,
        { mode, scope: { ...scope, step, stepSelection: preferred }, stepPicker: picker });
    });
  }

  const panelModes = new Map([
    ['brand', { view: Brand, label: 'msMonitor 导航' }],
    ['steps', { view: L1Overview, label: 'Step 耗时' }],
    ['nodes', { view: NodeConnections, label: '节点连接' }],
    ['recent', { view: Recent, label: '最近 Step 上报' }],
    ['single', { view: SingleRank, label: '单 Rank 趋势' }],
    ['ranges', { view: L2, label: '自定义打点耗时监控' }],
    ['coverage', { view: L2, label: 'Overlap Analysis' }],
    ['operator-ranks', { view: StepAnalysis, label: '域内 Rank 算子耗时对比' }],
    ['kde-kernel', { view: StepAnalysis, label: '计算算子 KDE 分布' }],
    ['kde-communication', { view: StepAnalysis, label: '通信算子 KDE 分布' }],
    ['operator-trends', { view: OperatorTrends, label: '算子累计耗时趋势' }],
  ]);

  function Panel({ options, timeRange, replaceVariables, eventBus }) {
    const theme = useTheme2();
    const [refresh, setRefresh] = React.useState(0);
    React.useEffect(() => {
      const subscription = eventBus.getStream(RefreshEvent).subscribe(() => setRefresh((value) => value + 1));
      return () => subscription.unsubscribe();
    }, [eventBus]);
    const style = {
      '--msm-text': theme.colors.text.primary,
      '--msm-muted': theme.colors.text.secondary,
      '--msm-border': theme.colors.border.medium,
      '--msm-surface': theme.colors.background.secondary,
      '--msm-input': theme.colors.background.primary,
      '--msm-accent': theme.colors.primary.main,
      '--msm-warn': theme.colors.warning.text,
    };
    const colors = { muted: style['--msm-muted'], border: style['--msm-border'] };
    const scope = {
      job: replaceVariables('$job'),
      from: timeRange.from.valueOf(),
      to: timeRange.to.valueOf(),
      refresh,
      windowKey: JSON.stringify(timeRange.raw || [timeRange.from.valueOf(), timeRange.to.valueOf()]),
    };
    const mode = options.mode ?? 'steps';
    const View = panelModes.get(mode)?.view;
    let content;
    if (!View) {
      content = h(Hint, null, '请选择有效的面板内容。');
    } else if (View === Brand) {
      content = h(Brand, { page: options.page, scope, timeRange });
    } else if (!scope.job || scope.job === '$job') {
      content = h(Hint, null, '请选择训练作业。');
    } else if (View === StepAnalysis) {
      content = h(StepAnalysis, { key: scope.job, scope, mode, linkedStep: replaceVariables('$step') });
    } else {
      content = h(View, { key: scope.job, scope, mode, colors });
    }
    return h('div', { className: 'msm-panel', style }, content);
  }

  return {
    setters: [
      (react) => { React = react.default || react; },
      (data) => { ({ PanelPlugin } = data); },
      (runtime) => { ({ RefreshEvent, config, getBackendSrv } = runtime); },
      (ui) => { ({ Combobox, MultiCombobox, useTheme2 } = ui); },
    ],
    execute() {
      h = React.createElement;
      const style = document.createElement('link');
      style.rel = 'stylesheet';
      const version = config.panels?.['msmonitor-step-panel']?.info?.version;
      style.href = (config.appSubUrl || '') + '/public/plugins/msmonitor-step-panel/panel.css' + (version ? `?v=${encodeURIComponent(version)}` : '');
      document.head.appendChild(style);
      exports('plugin', new PanelPlugin(Panel).setPanelOptions((builder) => builder.addSelect({
        path: 'mode', name: '面板内容', defaultValue: 'steps',
        settings: {
          options: Array.from(panelModes, ([value, { label }]) => ({ value, label })),
        },
      })));
    },
  };
});
