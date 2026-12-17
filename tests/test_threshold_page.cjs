// Panel aturan model dan dashboard admin. Jalankan dengan node --test tests/test_threshold_page.cjs.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { createRequire } = require('node:module');

const frontend = path.resolve(__dirname, '../frontend');
const frontendRequire = createRequire(path.join(frontend, 'package.json'));
const ts = frontendRequire('typescript');
const rulesProviderPath = 'components/layout/AdminModelRulesProvider.tsx';

function pageHarness(get, relativePath = 'app/admin/threshold/page.tsx', exportName = 'default') {
    const state = [];
    const effects = [];
    const callbacks = [];
    const refs = [];
    let stateIndex = 0;
    let effectIndex = 0;
    let callbackIndex = 0;
    let refIndex = 0;
    let updates = 0;
    const requests = [];
    const writes = [];
    const intervals = new Map();
    let nextInterval = 0;
    const browserWindow = Object.assign(new EventTarget(), {
        setInterval(callback, delay) {
            const id = ++nextInterval;
            intervals.set(id, { callback, delay });
            return id;
        },
        clearInterval(id) { intervals.delete(id); },
    });
    const browserDocument = Object.assign(new EventTarget(), { visibilityState: 'visible' });
    const react = {
        createContext(value) {
            const context = { value };
            context.Provider = props => {
                context.value = props.value;
                return props.children;
            };
            return context;
        },
        useContext(context) {
            return context.value;
        },
        useState(initial) {
            const slot = stateIndex++;
            if (!(slot in state)) state[slot] = initial;
            return [state[slot], value => {
                updates++;
                state[slot] = typeof value === 'function' ? value(state[slot]) : value;
            }];
        },
        useEffect(callback, deps) {
            const slot = effectIndex++;
            const previous = effects[slot];
            if (!previous || deps.some((value, i) => !Object.is(value, previous.deps[i]))) {
                effects[slot] = { deps, callback, cleanup: previous?.cleanup, pending: true };
            }
        },
        useCallback(callback, deps) {
            const slot = callbackIndex++;
            const previous = callbacks[slot];
            if (!previous || deps.some((value, i) => !Object.is(value, previous.deps[i]))) {
                callbacks[slot] = { callback, deps };
            }
            return callbacks[slot].callback;
        },
        useRef(initial) {
            const slot = refIndex++;
            if (!(slot in refs)) refs[slot] = { current: initial };
            return refs[slot];
        },
    };
    const apiClient = {
        get: async (url, config) => {
            requests.push({ url, config });
            return get(url, config);
        },
    };
    for (const method of ['put', 'post', 'patch', 'delete']) {
        apiClient[method] = (...args) => {
            writes.push({ method, args });
            throw new Error('Threshold page must not write settings');
        };
    }
    const modules = new Map();
    function load(relativeModule) {
        if (modules.has(relativeModule)) return modules.get(relativeModule);
        const filename = path.join(frontend, 'src', relativeModule);
        const { outputText } = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
            fileName: filename,
            compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
        });
        const module = { exports: {} };
        vm.runInNewContext(outputText, {
            module, exports: module.exports, AbortController,
            window: browserWindow, document: browserDocument,
            require(name) {
                if (name === 'react') return react;
                if (name === '@/lib/apiClient') return { apiClient };
                if (name === '@/components/layout/AdminModelRulesProvider') return load(rulesProviderPath);
                if (name === '@/hooks/useAdminDashboard') return load('hooks/useAdminDashboard.ts');
                if (name === '@/components/admin/TrendChart') return { default: 'chart' };
                if (name === '@/components/admin/GuestTrialSummary') return load('components/admin/GuestTrialSummary.tsx');
                if (name === '@/components/shared/NavigationLink') return { default: 'a' };
                return frontendRequire(name);
            },
        }, { filename });
        modules.set(relativeModule, module.exports);
        return module.exports;
    }
    const component = load(relativePath)[exportName];
    const rulesProvider = modules.get(rulesProviderPath)?.AdminModelRulesProvider;
    return {
        requests, writes,
        get updates() { return updates; },
        get intervalDelays() { return [...intervals.values()].map(interval => interval.delay); },
        tick() {
            for (const { callback } of intervals.values()) callback();
        },
        setVisibility(visibilityState) {
            browserDocument.visibilityState = visibilityState;
            browserDocument.dispatchEvent(new Event('visibilitychange'));
        },
        focus() { browserWindow.dispatchEvent(new Event('focus')); },
        render() {
            stateIndex = 0;
            effectIndex = 0;
            callbackIndex = 0;
            refIndex = 0;
            if (rulesProvider) {
                const provider = rulesProvider({ children: null });
                provider.type(provider.props);
            }
            return component();
        },
        flushEffects() {
            for (const effect of effects) {
                if (!effect.pending) continue;
                effect.cleanup?.();
                effect.pending = false;
                effect.cleanup = effect.callback();
            }
        },
        unmount() {
            for (const effect of effects) effect.cleanup?.();
        },
    };
}

function* elements(node) {
    if (!node || typeof node !== 'object') return;
    if (Array.isArray(node)) {
        for (const child of node) yield* elements(child);
    } else if (node.props) {
        yield node;
        yield* elements(node.props.children);
    }
}

function text(node) {
    if (Array.isArray(node)) return node.map(text).join(' ');
    if (node && typeof node === 'object') return text(node.props?.children);
    return typeof node === 'string' || typeof node === 'number' ? String(node) : '';
}

const settle = () => new Promise(resolve => setImmediate(resolve));
function result(threshold, decisionRule = 'unanimous', overrides = {}) {
    const nonHoax = { status: 'dinilai', label: 'TIDAK BERPOLA HOAKS' };
    const hoax = { status: 'dinilai', label: 'BERPOLA HOAKS' };
    const ambiguous = { status: 'ambigu', label: 'PERLU VERIFIKASI (SEED TIDAK SEPAKAT)' };
    const outcomes = decisionRule === 'unanimous'
        ? [nonHoax, ambiguous, ambiguous, hoax]
        : [nonHoax, nonHoax, hoax, hoax];
    return { data: { status: 'success', data: {
        threshold,
        editable: false,
        comparison: '>=',
        model_name: 'indobenchmark/indobert-base-p1',
        model_label: 'IndoBERT Cross-Entropy',
        seeds: [42, 123, 999],
        decision_rule: decisionRule,
        outcomes: outcomes.map((outcome, hoax_votes) => ({ hoax_votes, ...outcome })),
        ...overrides,
    } } };
}

function assertReadOnly(tree, harness) {
    assert.equal([...elements(tree)].some(node => node.type === 'input'), false);
    const buttons = [...elements(tree)].filter(node => node.type === 'button');
    assert.equal(buttons.length, 1);
    assert.match(text(buttons[0]), /Muat ulang|Coba lagi/);
    assert.doesNotMatch(text(tree), /Terapkan Sekarang|Simulasi Dampak|Belum disimpan/);
    assert.equal(harness.writes.length, 0);
}

test('threshold page reads the actual configuration and has no save controls', async () => {
    const harness = pageHarness(async () => result(0.5));
    const initial = harness.render();
    assert.match(text(initial), /Memuat konfigurasi/);
    assert.doesNotMatch(text(initial), /0[.,]50|0[.,]60/);
    harness.flushEffects();
    await settle();
    const tree = harness.render();
    assert.equal(harness.requests.length, 1);
    assert.equal(harness.requests[0].url, '/api/v1/admin/threshold');
    assert.equal(harness.requests[0].config.signal.aborted, false);
    assert.match(text(tree), /≥\s+0,50/);
    assert.match(text(tree), /Hanya baca/);
    assert.match(text(tree), /IndoBERT Cross-Entropy/);
    assert.match(text(tree), /Suara bulat/);
    assert.match(text(tree), /42 · 123 · 999/);
    assert.match(text(tree), /2\s*\/\s*3\s+PERLU VERIFIKASI/);
    assertReadOnly(tree, harness);
    harness.unmount();
});

test('unavailable configuration shows a readable error and can be retried', async () => {
    let fail = true;
    const harness = pageHarness(async () => {
        if (fail) throw { isAxiosError: true, response: { data: { detail: 'Layanan belum tersedia.' } } };
        return result(0.5);
    });
    harness.render();
    harness.flushEffects();
    await settle();
    const failed = harness.render();
    assert.match(text(failed), /Layanan belum tersedia/);
    assert.doesNotMatch(text(failed), /0[.,]50|0[.,]60/);
    assert.ok([...elements(failed)].some(node => node.props.role === 'alert'));
    const retry = [...elements(failed)].find(node => node.type === 'button');
    assert.match(text(retry), /Coba lagi/);
    assert.equal(retry.props.disabled, false);
    fail = false;
    retry.props.onClick();
    harness.render();
    harness.flushEffects();
    await settle();
    const recovered = harness.render();
    assert.equal(harness.requests.length, 2);
    assert.equal(harness.requests[0].config.signal.aborted, true);
    assert.match(text(recovered), /0,50/);
    assert.doesNotMatch(text(recovered), /Layanan belum tersedia/);
    assertReadOnly(recovered, harness);
    harness.unmount();
});

test('malformed values and unexpected editable settings are not displayed as active', async () => {
    const payloads = [
        ...[NaN, Infinity, -0.1, 1.1, '0.5', null].map(threshold => result(threshold)),
        result(0.5, 'unanimous', { editable: true }),
        result(0.5, 'unanimous', { editable: undefined }),
        result(0.5, 'unanimous', { comparison: '>' }),
        result(0.5, 'unknown'),
        result(0.5, 'unanimous', { seeds: [42, 42, 999] }),
        result(0.5, 'unanimous', { outcomes: [] }),
        { data: { status: 'success' } },
    ];
    for (const payload of payloads) {
        const harness = pageHarness(async () => payload);
        harness.render();
        harness.flushEffects();
        await settle();
        const tree = harness.render();
        assert.match(text(tree), /Konfigurasi aturan model belum dapat dimuat/);
        assert.doesNotMatch(text(tree), /Hanya baca|0[.,]50|0[.,]60|Keputusan berdasarkan suara/);
        assertReadOnly(tree, harness);
        harness.unmount();
    }
});

test('the threshold, majority rule, and vote table follow the API response', async () => {
    const harness = pageHarness(async () => result(0.75, 'majority'));
    harness.render();
    harness.flushEffects();
    await settle();
    const tree = harness.render();
    assert.match(text(tree), /0,75/);
    assert.match(text(tree), /Mayoritas/);
    assert.match(text(tree), /2\s*\/\s*3\s+BERPOLA HOAKS/);
    assert.doesNotMatch(text(tree), /0[.,]50|0[.,]60|PERLU VERIFIKASI/);
    assertReadOnly(tree, harness);
    harness.unmount();
});

test('unmount aborts the read and ignores a late response', async () => {
    let resolve;
    const harness = pageHarness(() => new Promise(done => { resolve = done; }));
    const tree = harness.render();
    assert.equal([...elements(tree)].find(node => node.type === 'button').props.disabled, true);
    harness.flushEffects();
    const beforeUnmount = harness.updates;
    harness.unmount();
    assert.equal(harness.requests[0].config.signal.aborted, true);
    resolve(result(0.5));
    await settle();
    assert.equal(harness.updates, beforeUnmount);
    assert.equal(harness.writes.length, 0);
});

test('admin hook starts with an unknown threshold and loads the actual value', async () => {
    const harness = pageHarness(async url => {
        if (url === '/api/v1/admin/stats') {
            return { data: { status: 'success', data: { active_threshold: 0.5, threshold_editable: false } } };
        }
        assert.equal(url, '/api/v1/admin/logs/recent');
        return { data: { data: [] } };
    }, 'hooks/useAdminDashboard.ts', 'useAdminDashboard');
    assert.equal(harness.render().threshold, null);
    harness.flushEffects();
    await settle();
    const state = harness.render();
    assert.equal(state.threshold, 0.5);
    assert.equal(state.loading, false);
    assert.equal(state.error, null);
    assert.deepEqual(harness.requests.map(request => request.url), [
        '/api/v1/admin/stats', '/api/v1/admin/logs/recent',
    ]);
    harness.flushEffects();
    await settle();
    assert.deepEqual(harness.intervalDelays, []);
    harness.focus();
    harness.setVisibility('visible');
    harness.tick();
    assert.equal(harness.requests.length, 2);
    assert.equal(harness.writes.length, 0);
    harness.unmount();
});

test('admin hook keeps missing or malformed thresholds unknown instead of inventing 0.60', async () => {
    for (const active of [undefined, null, NaN, Infinity, -0.1, 1.1, '0.5']) {
        const harness = pageHarness(async url => ({ data: { status: 'success', data:
            url === '/api/v1/admin/stats'
                ? { active_threshold: active }
                : [],
        } }), 'hooks/useAdminDashboard.ts', 'useAdminDashboard');
        assert.equal(harness.render().threshold, null);
        harness.flushEffects();
        await settle();
        assert.equal(harness.render().threshold, null);
        assert.equal(harness.writes.length, 0);
        harness.unmount();
    }
});

test('admin hook distinguishes zero detection counts from missing or invalid trends', async () => {
    const zero = { start_date: '2026-12-01', end_date: '2026-12-01', non_hoax: 0, hoax: 0 };
    const valid = { minggu: [zero], bulan: [zero], tahun: [zero] };

    for (const [payload, expected, invalid] of [
        [valid, valid, false],
        [undefined, null, false],
        [{ ...valid, minggu: [{ ...zero, hoax: '0' }] }, null, true],
        [{ ...valid, tahun: [{ ...zero, end_date: '2026-11-31' }] }, null, true],
    ]) {
        const harness = pageHarness(async url => ({ data: { status: 'success', data:
            url === '/api/v1/admin/stats' ? { detection_trends: payload } : [],
        } }), 'hooks/useAdminDashboard.ts', 'useAdminDashboard');
        harness.render();
        harness.flushEffects();
        await settle();
        const state = harness.render();
        assert.deepEqual(state.trends, expected);
        assert.equal(Boolean(state.trendError), invalid);
        harness.unmount();
    }
});

function dashboardPage(stats, logs = []) {
    return pageHarness(async url => ({
        data: { status: 'success', data: url === '/api/v1/admin/stats' ? stats : logs },
    }), 'app/admin/page.tsx');
}

test('guest trial panel shows real counts and anonymous activity and can retry', async () => {
    let payload = { total_completed: 0, recent_completed_at: [] };
    const harness = pageHarness(async () => ({ data: payload }), 'components/admin/GuestTrialSummary.tsx');
    const refresh = async () => {
        [...elements(harness.render())].find(node => node.type === 'button').props.onClick();
        harness.render();
        harness.flushEffects();
        await settle();
    };
    harness.render();
    harness.flushEffects();
    await settle();
    assert.match(text(harness.render()), /0\s+analisis selesai/);
    assert.equal(harness.requests[0].url, '/api/v1/admin/trials');

    payload = { total_completed: 1, recent_completed_at: ['2026-12-17T06:00:00Z'] };
    await refresh();
    assert.match(text(harness.render()), /1\s+analisis selesai/);
    const rows = [...elements(harness.render())].filter(node => node.type === 'li');
    assert.equal(rows.length, 1);
    assert.match(text(rows[0]), /^Tamu\s+.*13[.:]00\s+WIB$/);

    payload = { total_completed: 2, recent_completed_at: [] };
    await refresh();
    assert.match(text(harness.render()), /Data uji coba tamu belum tersedia/);
    assert.doesNotMatch(text(harness.render()), /0\s+analisis selesai/);
    harness.unmount();
});

test('dashboard displays measured totals, real account count and daily hoax bars', async () => {
    const week = [0, 1, 0, 2, 0, 0, 1].map((hoax, index) => {
        const day = `2026-12-0${index + 1}`;
        return { start_date: day, end_date: day, non_hoax: 0, hoax };
    });
    const harness = dashboardPage({
        total_detections: 40,
        total_detections_today: 7,
        total_hoaxes: 4,
        feedbacks: { total: 9, pending_review: 2 },
        active_users_count: 15,
        total_users: 900,
        average_latency_seconds: 0.875,
        active_threshold: 0.5,
        detection_trends: { minggu: week, bulan: week, tahun: week },
    });
    harness.render();
    harness.flushEffects();
    await settle();

    const page = harness.render();
    const shown = text(page).replace(/\s+/g, ' ');
    assert.match(shown, /40 7 deteksi hari ini \(WIB\)/);
    assert.match(shown, /10% dari 40 deteksi tercatat/);
    assert.match(shown, /2 Menunggu tinjauan 9 masukan tersimpan/);
    assert.match(shown, /AKUN PENGGUNA AKTIF 15 Rata-rata latensi analisis 0,875 detik/);
    assert.doesNotMatch(shown, /900|\+0%|Terhubung|Kandidat Dataset Baru/);
    const daily = [...elements(page)].find(node => node.props['aria-label'] === 'Deteksi berpola hoaks per hari');
    const barHeights = [...elements(daily)].flatMap(node => node.props.style?.height ?? []);
    assert.deepEqual(barHeights, ['0%', '50%', '0%', '100%', '0%', '0%', '50%']);
    harness.unmount();
});

function chartResponse(hoaxCounts) {
    const buckets = hoaxCounts.map((hoax, index) => {
        const day = `2026-12-0${index + 1}`;
        return { start_date: day, end_date: day, non_hoax: 0, hoax };
    });
    return { data: { status: 'success', data: {
        detection_trends: { minggu: buckets, bulan: buckets, tahun: buckets },
    } } };
}

test('dashboard refreshes both charts from the latest stats without overlapping or fetching logs again', async () => {
    const statsUrl = '/api/v1/admin/stats';
    let resolveRefresh;
    let count = 0;
    const harness = pageHarness(async url => {
        if (url !== statsUrl) return { data: { status: 'success', data: [] } };
        if (++count === 1) return chartResponse([1, 0]);
        return new Promise(resolve => { resolveRefresh = resolve; });
    }, 'app/admin/page.tsx');
    const chart = page => [...elements(page)].find(node => node.type === 'chart').props;
    const barHeights = page => {
        const bars = [...elements(page)].find(node => node.props['aria-label'] === 'Deteksi berpola hoaks per hari');
        return [...elements(bars)].flatMap(node => node.props.style?.height ?? []);
    };

    harness.render();
    harness.flushEffects();
    await settle();
    assert.deepEqual(harness.intervalDelays, [15000]);
    assert.deepEqual(barHeights(harness.render()), ['100%', '0%']);

    harness.tick();
    harness.tick();
    harness.focus();
    const pending = harness.render();
    assert.equal(chart(pending).isLoading, false);
    assert.deepEqual(chart(pending).data.minggu.map(bucket => bucket.hoax), [1, 0]);
    assert.deepEqual(harness.requests.map(request => request.url), [statsUrl, '/api/v1/admin/logs/recent', statsUrl]);

    resolveRefresh(chartResponse([1, 2]));
    await settle();
    const updated = harness.render();
    assert.deepEqual(chart(updated).data.minggu.map(bucket => bucket.hoax), [1, 2]);
    assert.deepEqual(barHeights(updated), ['50%', '100%']);

    harness.tick();
    const beforeUnmount = harness.updates;
    harness.unmount();
    assert.equal(harness.requests.at(-1).config.signal.aborted, true);
    assert.deepEqual(harness.intervalDelays, []);
    harness.setVisibility('visible');
    harness.focus();
    harness.tick();
    resolveRefresh(chartResponse([1, 3]));
    await settle();
    assert.equal(harness.updates, beforeUnmount);
    assert.equal(count, 3);
});

test('dashboard skips refresh while hidden and recovers the chart when the admin returns', async () => {
    let fail = false;
    const harness = pageHarness(async url => {
        if (url !== '/api/v1/admin/stats') return { data: { status: 'success', data: [] } };
        if (fail) throw new Error('Simulated network failure');
        return chartResponse([1, 0]);
    }, 'app/admin/page.tsx');
    const chart = () => [...elements(harness.render())].find(node => node.type === 'chart').props;

    harness.render();
    harness.flushEffects();
    await settle();
    harness.setVisibility('hidden');
    harness.focus();
    harness.tick();
    assert.equal(harness.requests.length, 2);

    fail = true;
    harness.setVisibility('visible');
    await settle();
    assert.equal(harness.requests.length, 3);
    assert.match(chart().error, /Gagal memuat data statistik/);
    assert.equal(chart().data, null);

    fail = false;
    harness.focus();
    await settle();
    assert.equal(harness.requests.length, 4);
    assert.equal(chart().error, null);
    assert.equal(chart().data.minggu[0].hoax, 1);
    harness.unmount();
});

test('dashboard preserves measured zeros while leaving unknown metrics and a zero-denominator ratio blank', async () => {
    const harness = dashboardPage({
        total_detections: 0,
        total_detections_today: 0,
        total_hoaxes: 0,
        feedbacks: { total: 0, pending_review: 0 },
        active_users_count: '0',
        average_latency_seconds: null,
    });
    assert.match(text(harness.render()), /Memuat metrik/);
    harness.flushEffects();
    await settle();
    const shown = text(harness.render()).replace(/\s+/g, ' ');
    assert.match(shown, /0\s+0 deteksi hari ini \(WIB\)/);
    assert.match(shown, /0\s+Menunggu tinjauan\s+0 masukan tersimpan/);
    assert.match(shown, /AKUN PENGGUNA AKTIF\s+—\s+Latensi analisis belum tersedia/);
    assert.doesNotMatch(shown, /0% dari|0,00 detik/);
    harness.unmount();
});

test('dashboard keeps the real recent logs when the statistics response is invalid', async () => {
    const actualLog = { id: 'persisted', prediction: 'BERPOLA HOAKS' };
    const harness = pageHarness(async url => url === '/api/v1/admin/stats'
        ? { data: { status: 'error', data: { total_detections: 123 } } }
        : { data: { status: 'success', data: [actualLog] } },
    'hooks/useAdminDashboard.ts', 'useAdminDashboard');
    harness.render();
    harness.flushEffects();
    await settle();
    const state = harness.render();
    assert.equal(state.stats, null);
    assert.match(state.error, /Format statistik/);
    assert.deepEqual(state.recentLogs, [actualLog]);
    assert.equal(state.logsError, null);
    harness.unmount();
});

test('dashboard reload ignores a superseded response', async () => {
    let resolveOld;
    let statsRequests = 0;
    const harness = pageHarness(async url => {
        if (url !== '/api/v1/admin/stats') return { data: { status: 'success', data: [] } };
        if (++statsRequests === 1) return new Promise(resolve => { resolveOld = resolve; });
        return { data: { status: 'success', data: { total_detections: 5 } } };
    }, 'hooks/useAdminDashboard.ts', 'useAdminDashboard');
    harness.render();
    harness.flushEffects();
    await harness.render().reload();
    resolveOld({ data: { status: 'success', data: { total_detections: 99 } } });
    await settle();
    assert.equal(harness.requests[0].config.signal.aborted, true);
    assert.equal(harness.render().stats.total_detections, 5);
    harness.unmount();
});
