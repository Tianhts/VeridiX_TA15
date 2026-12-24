const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { createRequire } = require('node:module');

const frontend = path.resolve(__dirname, '../frontend');
const frontendRequire = createRequire(path.join(frontend, 'package.json'));
const ts = frontendRequire('typescript');
const settingsKey = 'veridix_user_settings';

function* elements(node) {
    if (Array.isArray(node)) {
        for (const child of node) yield* elements(child);
    } else if (node?.props) {
        yield node;
        yield* elements(node.props.children);
    }
}

function text(node) {
    if (Array.isArray(node)) return node.map(text).join('');
    if (typeof node === 'number' || typeof node === 'string') return String(node);
    return node?.props ? text(node.props.children) : '';
}

function settingsBrowser(initial) {
    let stored = initial ? JSON.stringify(initial) : null;
    let writeFailure = false;
    const changes = [];
    const localStorage = {
        getItem: key => key === settingsKey ? stored : null,
        setItem(key, value) {
            assert.equal(key, settingsKey);
            if (writeFailure) throw new Error('localStorage tidak tersedia');
            stored = value;
        },
    };
    const window = Object.assign(new EventTarget(), { localStorage });
    window.addEventListener('veridix:settings-changed', () => changes.push(JSON.parse(stored)));

    const mount = () => {
        const state = [];
        const effects = [];
        let stateIndex = 0;
        let effectIndex = 0;
        let pending = [];
        const react = {
            useState(initialValue) {
                const slot = stateIndex++;
                if (!(slot in state)) state[slot] = typeof initialValue === 'function' ? initialValue() : initialValue;
                return [state[slot], next => {
                    state[slot] = typeof next === 'function' ? next(state[slot]) : next;
                }];
            },
            useEffect(effect, deps) {
                const slot = effectIndex++;
                const previous = effects[slot];
                if (!previous || deps.some((dep, index) => !Object.is(dep, previous.deps[index]))) {
                    pending.push(() => {
                        previous?.cleanup?.();
                        effects[slot] = { deps, cleanup: effect() };
                    });
                }
            },
        };
        const load = relativePath => {
            const filename = path.join(frontend, 'src', relativePath);
            const { outputText } = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
                fileName: filename,
                compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
            });
            const module = { exports: {} };
            vm.runInNewContext(outputText, { module, exports: module.exports, window, localStorage, Event,
                require(name) {
                    if (name === 'react') return react;
                    if (name === '@/hooks/useAuth') return { useAuth: () => ({ isGuest: false }) };
                    if (name.startsWith('@/components/')) return { default: name };
                    if (name.startsWith('@/lib/')) return load(`${name.slice(2)}.ts`);
                    return frontendRequire(name);
                },
            }, { filename });
            return module.exports;
        };
        const SettingsPage = load('app/settings/page.tsx').default;
        const render = () => {
            stateIndex = 0;
            effectIndex = 0;
            pending = [];
            const tree = SettingsPage();
            pending.forEach(effect => effect());
            return Array.from(elements(tree));
        };
        render();
        return {
            render,
            button(label) {
                const found = render().find(node => node.type === 'button' &&
                    (node.props['aria-label'] === label || text(node) === label));
                assert.ok(found, `Tombol ${label} tersedia`);
                return found.props;
            },
            unmount() { effects.forEach(effect => effect.cleanup?.()); },
        };
    };
    return { mount, changes, persisted: () => JSON.parse(stored), failWrites() { writeFailure = true; } };
}

test('Top 5 and Top 7 persist immediately after re-entering Settings', () => {
    const browser = settingsBrowser();
    let page = browser.mount();
    assert.equal(page.button('Top 3')['aria-pressed'], true);
    for (const count of [5, 7]) {
        page.button(`Top ${count}`).onClick();
        assert.equal(browser.persisted().lime_top_words, count);
        page.unmount();
        page = browser.mount();
        assert.equal(page.button(`Top ${count}`)['aria-pressed'], true);
    }
    page.button('Tampilkan grafik LIME').onClick();
    page.unmount();
    page = browser.mount();
    assert.equal(page.button('Tampilkan grafik LIME')['aria-checked'], false);
    assert.equal(page.button('Top 7')['aria-pressed'], true);
    page.button('Reset Default').onClick();
    page.unmount();
    page = browser.mount();
    assert.equal(page.button('Top 3')['aria-pressed'], true);
    assert.equal(page.button('Tampilkan grafik LIME')['aria-checked'], true);
    assert.deepEqual(browser.changes.map(value => [value.lime_top_words, value.show_lime_chart]),
        [[5, true], [7, true], [7, false], [3, true]]);
    page.unmount();
});

test('a failed preference write preserves the previous choice and shows an alert', () => {
    const browser = settingsBrowser({ lime_top_words: 7, show_lime_chart: false });
    const page = browser.mount();
    browser.failWrites();
    page.button('Top 5').onClick();
    assert.equal(page.button('Top 7')['aria-pressed'], true);
    assert.equal(browser.persisted().lime_top_words, 7);
    const alert = page.render().find(node => node.props.role === 'alert');
    assert.match(text(alert), /gagal disimpan/i);
    assert.deepEqual(browser.changes, []);
    page.unmount();
});
