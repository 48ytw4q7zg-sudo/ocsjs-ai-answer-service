'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, 'templates', 'index.html'), 'utf8').match(/<script>([\s\S]*?)<\/script>/)[1];

function fixture(fetch) {
    const nodes = new Map();
    const timers = new Map();
    const navigations = [];
    let nextTimer = 1;
    function node() {
        return {
            value: '', style: {}, listeners: {}, textContent: '', innerHTML: '',
            classList: {add() {}, remove() {}},
            addEventListener(name, callback) { this.listeners[name] = callback; },
            appendChild(child) { this.innerHTML = String(child.text).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); },
            querySelector() { return null; },
            focus() { this.focused = true; },
            parentElement: {before(...children) { for (const child of children) if (child.id) nodes.set(child.id, child); }}
        };
    }
    for (const id of ['search-btn', 'dashboard-link', 'result', 'answer-content', 'ocs-config', 'question', 'question-type', 'options', 'loading']) nodes.set(id, node());
    const context = vm.createContext({
        document: {createElement: node, createTextNode: text => ({text}), getElementById: id => nodes.get(id)},
        window: {location: {host: '127.0.0.1:5000', protocol: 'http:', assign: url => navigations.push(url)}},
        fetch, AbortController, Promise, Error,
        setTimeout(callback) { const id = nextTimer++; timers.set(id, callback); return id; },
        clearTimeout(id) { timers.delete(id); }
    });
    vm.runInContext(source, context);
    return {nodes, timers, navigations, click: () => nodes.get('dashboard-link').listeners.click({preventDefault() {}})};
}

(async () => {
    let request;
    let page = fixture(async (url, options) => { request = {url, options}; return {ok: true, json: async () => ({code: 1})}; });
    page.nodes.get('access-token').value = 'SYNTHETIC_LOCAL_TOKEN';
    await page.click();
    assert.equal(request.url, '/api/session');
    assert.equal(request.options.method, 'POST');
    assert.equal(request.options.credentials, 'same-origin');
    // 令牌走 X-Access-Token 请求头，关闭旧写法（ALLOW_LEGACY_TOKEN_LOCATIONS=false）后仍能进入统计面板
    assert.equal(request.options.headers['X-Access-Token'], 'SYNTHETIC_LOCAL_TOKEN');
    assert.deepEqual(JSON.parse(request.options.body), {});
    assert.deepEqual(page.navigations, ['/dashboard']);
    assert.equal(page.timers.size, 0);

    request = undefined;
    page = fixture(async (url, options) => { request = {url, options}; return {ok: true, json: async () => ({code: 1})}; });
    page.nodes.get('access-token').value = '令牌-SYNTHETIC';
    await page.click();
    assert.equal(request, undefined, 'non-ASCII tokens must be rejected before any network request');
    assert.equal(page.navigations.length, 0);
    assert.match(page.nodes.get('answer-content').innerHTML, /ASCII/);

    page = fixture(async (url, options) => { request = {url, options}; return {ok: true, json: async () => ({code: 1})}; });
    page.nodes.get('access-token').value = 'correct horse battery';
    await page.click();
    assert.equal(request.options.headers['X-Access-Token'], 'correct horse battery', 'inner spaces still fit in a header');
    assert.deepEqual(JSON.parse(request.options.body), {});

    page = fixture(async (url, options) => { request = {url, options}; return {ok: true, json: async () => ({code: 1})}; });
    page.nodes.get('access-token').value = '  pasted-token \n';
    await page.click();
    assert.equal(request.options.headers['X-Access-Token'], 'pasted-token', 'pasted whitespace is trimmed like the server does');

    page = fixture(async () => ({ok: false, json: async () => ({code: 0, msg: '<invalid token>'})}));
    await page.click();
    assert.equal(page.navigations.length, 0);
    assert.match(page.nodes.get('answer-content').innerHTML, /&lt;invalid token&gt;/);
    assert.equal(page.nodes.get('access-token').focused, true);
    assert.equal(page.timers.size, 0);

    for (const stallBody of [false, true]) {
        let calls = 0;
        page = fixture(() => { calls++; return stallBody ? Promise.resolve({ok: true, json: () => new Promise(() => {})}) : new Promise(() => {}); });
        const first = page.click();
        await page.click();
        assert.equal(calls, 1);
        await Promise.resolve();
        for (const callback of [...page.timers.values()]) callback();
        await first;
        assert.equal(page.navigations.length, 0);
        assert.equal(page.timers.size, 0);
        assert.match(page.nodes.get('answer-content').innerHTML, /超时/);
    }
    // 搜索：只接受可见 ASCII 令牌走请求头；非 ASCII 令牌被拒绝，绝不写入 JSON body。
    for (const [token, header, rejected] of [['SYNTHETIC_ASCII_TOKEN', 'SYNTHETIC_ASCII_TOKEN', false], ['中文口令', undefined, true]]) {
        let searchRequest;
        page = fixture(async (url, options) => { searchRequest = {url, options}; return {ok: true, json: async () => ({code: 1, question: 'q', answer: 'a'})}; });
        page.nodes.get('access-token').value = token;
        page.nodes.get('question').value = 'synthetic question';
        await page.nodes.get('search-btn').listeners.click();
        if (rejected) {
            assert.equal(searchRequest, undefined);
            assert.match(page.nodes.get('answer-content').innerHTML, /ASCII/);
        } else {
            assert.equal(searchRequest.url, '/api/search');
            assert.equal(searchRequest.options.headers['X-Access-Token'], header);
            const body = JSON.parse(searchRequest.options.body);
            assert.equal(body.token, undefined);
            assert.equal(body.title, 'synthetic question');
        }
    }
    console.log('Browser navigation: session POST, secret-free URL, header-only search token, error escaping, duplicate guard and request/body timeout checks passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
