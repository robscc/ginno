// From apps/web with Playwright installed: CHROME=/path/to/chrome-headless-shell node tests/artifacts-panel.mjs
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
const { chromium } = require('playwright');
const vite = require.resolve('vite', { paths: [require.resolve('vitest')] });
const { build } = require(require.resolve('esbuild', { paths: [vite] }));
const styles = await require('postcss')([require('tailwindcss')({
  ...require('tailwindcss/loadConfig')(require('node:path').resolve('tailwind.config.ts')),
  content: ['./src/components/right/{RightPanel,PanelHeader,ArtifactsPanel}.tsx'],
})]).process(await readFile('src/app/globals.css', 'utf8'), { from: 'src/app/globals.css' });

// Keep both nested scroll containers, the real filter, registry cache and observer.
const mocks = {
  '@/lib/store': 'export const useGinno = () => window.store',
  '@/lib/runtime': `
    export async function listFiles() { window.calls++; return window.files }
    export async function getArtifactMetadata(id) { return {ok:true,file:window.files.find(f=>f.artifact_id===id)} }
    export const fileInlineUrl = () => 'data:image/svg+xml,%3Csvg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/%3E';
    export const openFileExternal = null, revealFileInFileManager = null, saveFileToDownloads = null, downloadFile = null;`,
  '@/lib/desktop': 'export const isDesktop = () => false',
  '@/lib/notice': 'export const subscribeUnreadCount = () => {}, pushNotice = (...args) => window.errors.push(args)',
  '@/lib/tasksCounts': `export const tasksCountsSnapshot = () => ({counts:{total:0}}), subscribeTasksCounts = () => {},
    refreshTasksCounts = () => {}, setTasksCountsPollMs = () => {}, TASKS_COUNTS_OPEN_PANEL_POLL_MS = 0, TASKS_COUNTS_POLL_MS = 0`,
  '@/components/chat/FileViewer': 'export const FILE_MISSING_EVENT = "missing"',
  '@/components/ConfirmModal': 'export const ConfirmModal = null, hasOpenConfirmModal = () => false',
};
for (const path of ['./code/CodePanel', './ModPaneHost', './McpAppPreviewPanel', './TodoPanel', './TasksOverviewPanel',
  './SessionResources', './SessionWorkSection', './WorkflowPanel', './MemoryPanel', './SynthesisPanel',
  '@/components/notice/NoticeInboxPanel', '@/components/workflow/studio/PanelResizer']) {
  mocks[path] = `export const ${path.split('/').at(-1)} = () => null`;
}
const bundle = await build({
  bundle: true, write: false, minify: true, jsx: 'automatic', outdir: 'out',
  define: { 'process.env': '{}', 'process.env.NODE_ENV': '"production"' },
  plugins: [{ name: 'fixture', setup(api) {
    api.onResolve({ filter: /.*/ }, ({ path }) => Object.hasOwn(mocks, path) ? { path, namespace: 'mock' } : undefined);
    api.onLoad({ filter: /.*/, namespace: 'mock' }, ({ path }) => ({ contents: mocks[path] }));
  } }],
  stdin: { resolveDir: process.cwd(), loader: 'tsx', contents: `
    import {createRoot} from 'react-dom/client';
    import {NextIntlClientProvider} from 'next-intl';
    import right from './messages/en/right.json';
    import composer from './messages/en/composer.json';
    import {RightPanel} from './src/components/right/RightPanel';
    const root = createRoot(document.querySelector('main'));
    const series = (prefix, n, kind, session_id, start) => Array.from({length:n}, (_,i) => {
      const id = prefix+i, name = id+(kind==='image'?'.png':'.txt');
      return {id,name,kind,session_id,ref:'/fixture/'+name,created:start-i};
    });
    const artifacts = [...series('doc',1501,'file','current',2000), ...series('photo',83,'image','current',400)];
    window.files = artifacts.map(a=>({artifact_id:a.id,id:'file-'+a.id,name:a.name,path:a.ref,kind:a.kind}));
    window.calls = 0; window.previews = []; window.errors = [];
    window.store = {ready:true, rightTab:'artifacts', visibleRightTabs:['artifacts'], activeSessionId:'current',
      artifacts, projectArtifacts:[...series('other',100,'file','other',3000),...artifacts],
      reloadProjectArtifacts: async ()=>{}, openPreview: file=>window.previews.push(file)};
    window.flash = (...ids) => {
      window.store.flashArtifactIds = ids;
      root.render(<NextIntlClientProvider locale="en" timeZone="UTC" messages={{...right,...composer}}>
        <RightPanel visible width={400} maxWidth={600} />
      </NextIntlClientProvider>);
    };
    window.flash();
  ` },
});
const browser = await chromium.launch({ executablePath: process.env.CHROME });
try {
  const page = await browser.newPage({ offline: true, viewport: { width: 960, height: 720 } });
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/*', route => route.fulfill({ contentType: 'text/html', body: '<!doctype html><main style="display:flex;height:100vh"></main>' }));
  await page.goto('http://fixture.test');
  await page.addStyleTag({ content: styles.css });
  await page.addStyleTag({ content: bundle.outputFiles.find(f => f.path.endsWith('.css')).text });
  await page.addScriptTag({ content: bundle.outputFiles.find(f => f.path.endsWith('.js')).text });
  const list = page.locator('[data-artifact-list]');
  const row = id => list.locator(`[data-artifact-row="${id}"]`);
  const count = async n => {
    try {
      await page.waitForFunction(n => document.querySelector('[data-artifact-list]')?.children.length === n, n);
    } catch (error) {
      console.error('Expected entries', n, await page.evaluate(() => {
        const el = document.querySelector('[data-artifact-list]');
        return {
          scope: document.querySelector('[aria-pressed=true]')?.textContent,
          focus: document.activeElement.closest('[data-artifact-row]')?.dataset.artifactRow ?? document.activeElement.tagName,
          entries: el?.children.length, top: el?.scrollTop, height: el?.clientHeight, total: el?.scrollHeight,
        };
      }), errors);
      throw error;
    }
  };
  const inView = async id => page.waitForFunction(id => {
    const box = document.querySelector('[data-artifact-list]').getBoundingClientRect();
    const r = document.querySelector('[data-artifact-row="'+id+'"]')?.getBoundingClientRect();
    return r && r.top >= box.top && r.bottom <= box.bottom && r.bottom <= innerHeight;
  }, id);
  const bottom = () => list.evaluate(el => { el.scrollTop = el.scrollHeight; });
  await count(60);
  const layout = await list.evaluate(el => [el, document.querySelector('#right-panel-content')].map(node =>
    [getComputedStyle(node).overflowY, node.clientHeight, node.scrollHeight]));
  console.log(browser.version(), 'initial rows', await list.locator('[data-artifact-row]').count(), 'inner/outer', layout);
  assert.equal(await list.locator('[data-artifact-row]').count(), 60);
  assert.ok(layout[0][1] > 0 && layout[0][2] > layout[0][1] && layout[1][1] === layout[1][2]);
  assert.deepEqual(layout.map(x => x[0]), ['auto','auto']);
  const input = page.getByRole('textbox');
  await input.fill('doc1500.txt');
  await count(1);
  await row('doc1500').getByTestId('artifact-preview').click();
  await page.mouse.move(900, 10);
  await input.press('Escape');
  await count(60);
  // Prevent scroll-driven growth from masking a broken focus handler during this Tab.
  await row('doc54').getByTestId('artifact-delete').evaluate(button => {
    button.focus({preventScroll:true});
    const el = button.closest('[data-artifact-list]');
    const stop = event => event.stopImmediatePropagation();
    document.addEventListener('scroll', stop, true);
    window.restoreScroll = () => document.removeEventListener('scroll', stop, true);
  });
  await page.keyboard.press('Tab');
  await count(120);
  assert.equal(await row('doc55').locator(':focus').count(), 1);
  await page.evaluate(() => window.restoreScroll());
  console.log('filter, preview and Tab 60 -> 120 passed');
  await page.locator('[aria-pressed=false]').click();
  await count(60);
  await list.getByTitle('other', {exact:true}).click();
  await row('doc57').waitFor();
  await bottom();
  await count(120);
  console.log('collapsed first session, scroll -> 120');
  await page.locator('[aria-pressed=false]').click();
  await count(60);
  await list.hover();
  await page.mouse.wheel(0, 5000);
  await count(120);
  await page.mouse.move(900, 10);
  // 鼠标滚动与焦点同帧到达：只追加一片，不跳片、不重复行。
  await list.evaluate(el => {
    const rows = el.querySelectorAll('[data-artifact-row]');
    rows[rows.length - 5].querySelector('[data-testid="artifact-delete"]').focus({preventScroll:true});
    el.scrollTop = el.scrollHeight;
    el.dispatchEvent(new Event('scroll'));
  });
  await count(180);
  await page.waitForTimeout(150);
  assert.equal(await list.locator('[data-artifact-row]').count(), 180);
  assert.equal(await list.locator('[data-artifact-row]').evaluateAll(rows => new Set(rows.map(r => r.dataset.artifactRow)).size), 180);
  console.log('concurrent wheel + focus -> 180 (single chunk)');
  for (let n = 180; n < 1502; n += 60) {
    await bottom();
    await count(Math.min(n + 60, 1502));
  }
  await bottom();
  await inView('doc1500');
  const gallery = list.locator('button[aria-expanded]');
  await gallery.locator('img').nth(3).waitFor();
  assert.equal(await gallery.locator('img').count(), 4);
  console.log('wheel + scroll reached 1502 entries, 4 thumbnails');
  await gallery.click();
  const more = page.getByTestId('artifact-image-group-more');
  const photos = list.locator('[data-artifact-row^=photo]');
  for (const expected of [40,80,83]) {
    if (expected > 40) await more.click();
    assert.equal(await photos.count(), expected);
  }
  await row('photo82').getByTestId('artifact-preview').press('Enter');
  await gallery.click();
  assert.equal(await photos.count(), 0);
  assert.deepEqual(await page.evaluate(() => window.previews.map(f => f.id)), ['file-doc1500','file-photo82']);
  await input.fill('doc1500.txt');
  await count(1);
  await input.press('Escape');
  await count(60);
  await page.evaluate(() => window.flash('doc1500'));
  await inView('doc1500');
  assert.ok(await row('doc1500').evaluate(el => el.classList.contains('ring-1')));
  console.log('images 40 -> 80 -> 83 -> 0, Enter preview, last file flash passed');
  await list.evaluate(el => { el.scrollTop = 0; });
  await gallery.locator('img').first().waitFor({state:'detached'});
  await page.evaluate(() => window.flash('photo82'));
  await inView('photo82');
  assert.equal(await gallery.getAttribute('aria-expanded'), 'true');
  assert.ok(await row('photo82').evaluate(el => el.classList.contains('ring-1')));
  assert.equal(await page.evaluate(() => window.calls), 1);
  assert.deepEqual([...errors, ...await page.evaluate(() => window.errors)], []);
  console.log('last folded image flash passed, registry calls 1');

  // 60 collapsed headers fit without scrolling. Only keyboard focus can load group 61.
  await page.setViewportSize({ width: 960, height: 3200 });
  await page.evaluate(() => {
    window.store.artifacts = [];
    window.store.projectArtifacts = Array.from({length:61}, (_,i) => ({
      id:'item'+i, name:'item'+i+'.txt', kind:'file', session_id:'group'+i, created:5000-i,
    }));
    window.flash();
  });
  await count(1);
  await page.locator('[aria-pressed=false]').click();
  await count(60);
  const headers = list.locator('button[aria-expanded]');
  for (let i = 0; i < 60; i++) await headers.nth(i).evaluate(button => button.click());
  assert.equal(await list.locator('button[aria-expanded=false]').count(), 60);
  assert.equal(await list.evaluate(el => el.scrollHeight === el.clientHeight), true);
  await headers.nth(54).focus();
  assert.equal(await list.evaluate(el => el.children.length), 60);
  await page.keyboard.press('Tab');
  await count(62);
  for (let i = 56; i <= 60; i++) await page.keyboard.press('Tab');
  assert.equal(await headers.nth(60).evaluate(button => button === document.activeElement), true);
  assert.equal(await list.evaluate(el => el.scrollTop), 0);
  console.log('Tab through 60 collapsed headers reached group 61 without scrolling');

  // First valid requested ID wins even when another match is already mounted.
  await page.setViewportSize({ width: 960, height: 720 });
  await page.evaluate(() => {
    const make = (prefix, kind, n, start) => Array.from({length:n}, (_,i) => ({
      id:prefix+i, name:prefix+i, kind, session_id:'group59', created:start-i,
    }));
    window.store.projectArtifacts = [
      {id:'early', name:'early', kind:'file', session_id:'first', created:4000},
      ...make('text','file',100,3000), ...make('deep','image',90,2000),
    ];
    window.flash();
  });
  await count(3);
  assert.equal(await headers.nth(1).getAttribute('aria-expanded'), 'false');
  await page.evaluate(() => window.flash('missing','deep89','early','deep0'));
  await inView('deep89');
  assert.equal(await headers.nth(1).getAttribute('aria-expanded'), 'true');
  assert.equal(await headers.nth(2).getAttribute('aria-expanded'), 'true');
  assert.ok(await row('early').evaluate(el => el.classList.contains('ring-1')));
  assert.ok(await row('deep89').evaluate(el => el.classList.contains('ring-1')));
  assert.deepEqual([...errors, ...await page.evaluate(() => window.errors)], []);
  console.log('multi-ID flash expanded collapsed session, mounted deep gallery and revealed image 90');
} finally {
  await browser.close();
}
