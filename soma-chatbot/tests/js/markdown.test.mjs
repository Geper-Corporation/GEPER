// Tests for the browser's Markdown renderer, run with:  node tests/js/markdown.test.mjs
// A minimal stand-in for the page's document is enough: the renderer only
// creates elements and text nodes.
import assert from 'node:assert/strict';

class Node_ {
  constructor() { this.childNodes = []; }
  append(...items) { for (const i of items) this.childNodes.push(typeof i === 'string' ? new Text_(i) : i); }
  get textContent() { return this.childNodes.map((c) => c.textContent).join(''); }
  set textContent(v) { this.childNodes = [new Text_(String(v))]; }
}
class Text_ extends Node_ { constructor(t) { super(); this.text = t; } get textContent() { return this.text; } }
class Element_ extends Node_ {
  constructor(tag) { super(); this.tagName = tag.toUpperCase(); this.attributes = {}; this.style = {}; this.dataset = {}; }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  addEventListener() {}
  set className(v) { this.attributes.class = v; }
  find(tag) { return this.all().filter((n) => n.tagName === tag.toUpperCase()); }
  all() { return this.childNodes.flatMap((c) => (c instanceof Element_ ? [c, ...c.all()] : [])); }
}
globalThis.Node = Node_;
globalThis.document = {
  createElement: (tag) => new Element_(tag),
  createElementNS: (_, tag) => new Element_(tag),
  createTextNode: (t) => new Text_(t),
};

const { renderMarkdown } = await import('../../soma/web/static/js/core/markdown.js');

function within(ms, work) {
  const start = Date.now();
  const result = work();
  assert.ok(Date.now() - start < ms, `took longer than ${ms} ms`);
  return result;
}

const tests = {
  'nested emphasis does not loop'() {
    const md = within(500, () => renderMarkdown('- Result: **DIFFERENCES FOUND** and *both* `code` **a _b_ c**'));
    assert.equal(md.find('strong').length, 2);
    assert.equal(md.find('em').length, 2);
  },
  'report-shaped text renders'() {
    const text = [
      '# SOMA variant comparison report', '', '> SOMA compares variant identity only.', '',
      '- Generated: 2026-12-07', '- Patient id: abc', '', '## Summary', '', '```', 'Analysis x: DIFFERENCES FOUND', '```', '',
      '### In both: 1', '', '| Chrom | Position | REF | ALT |', '|---|---|---|---|', '| 1 | 100 | A | G |', '',
    ].join('\n');
    const md = within(500, () => renderMarkdown(text));
    assert.equal(md.find('table').length, 1);
    assert.equal(md.find('td').length, 4);
    assert.equal(md.find('blockquote').length, 1);
    assert.equal(md.find('pre').length, 1);
  },
  'unsafe links are not links'() {
    const md = renderMarkdown('[click](javascript:alert(1)) and [ok](https://example.org)');
    const links = md.find('a');
    assert.equal(links.length, 1);
    assert.equal(links[0].attributes.href, 'https://example.org');
    assert.equal(links[0].attributes.rel, 'noopener noreferrer');
  },
  'markup in text stays text'() {
    const md = renderMarkdown('<img src=x onerror=alert(1)> **<b>bold</b>**');
    assert.equal(md.find('img').length, 0);
    assert.ok(md.textContent.includes('<img src=x onerror=alert(1)>'));
  },
  'nested lists'() {
    const md = renderMarkdown('1. one\n   - inner\n2. two');
    assert.equal(md.find('ol').length, 1);
    assert.equal(md.find('ul').length, 1);
    assert.equal(md.find('li').length, 3);
  },
  'unfinished streaming text is safe'() {
    for (const text of ['**bold', '```py\nprint(1)', '| a | b |\n|--', '- item\n  ', '`code', '[link](http']) {
      within(200, () => renderMarkdown(text));
    }
  },
  'adversarial input stays fast'() {
    const nasty = ['*'.repeat(3000), '_a'.repeat(2000), '**x '.repeat(1500), '`'.repeat(2000), '[a]('.repeat(1000), '~~'.repeat(2000)];
    for (const text of nasty) within(1500, () => renderMarkdown(text));
  },
};

let failed = 0;
for (const [name, test] of Object.entries(tests)) {
  try {
    test();
    console.log(`ok    ${name}`);
  } catch (error) {
    failed += 1;
    console.log(`FAIL  ${name}\n      ${error.message}`);
  }
}
console.log(failed ? `${failed} failed` : 'all passed');
process.exit(failed ? 1 : 0);
