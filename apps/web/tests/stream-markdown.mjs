// Run from apps/web with Playwright installed. No runtime, network or profile.
import { createRequire } from 'node:module';
import { readFile } from 'node:fs/promises';
const require = createRequire(import.meta.url);
const { chromium } = require('playwright');
const vite = require.resolve('vite', { paths: [require.resolve('vitest')] });
const { build } = require(require.resolve('esbuild', { paths: [vite] }));
const bundle = await build({
  bundle: true, write: false, minify: true, jsx: 'automatic',
  define: { 'process.env': '{}', 'process.env.NODE_ENV': '"production"' },
  plugins: [{ name: 'count-parses', setup(api) {
    api.onLoad({ filter: /\/chat\/Markdown\.tsx$/ }, async ({ path }) => ({
      loader: 'tsx', contents: (await readFile(path, 'utf8')).replace('  const [highlight,', '  window.parses.push(src.length); const [highlight,'),
    }));
  } }],
  stdin: { resolveDir: process.cwd(), loader: 'tsx', contents: `
    import {createRoot} from 'react-dom/client';
    import {flushSync} from 'react-dom';
    import {NextIntlClientProvider} from 'next-intl';
    import messages from './messages/en/composer.json';
    import {Markdown} from './src/components/chat/Markdown';
    import {useTranscriptViewport} from './src/components/chat/stream/useTranscriptViewport';
    const wiki = value => window.wiki = value;
    const file = value => window.file = value;
    const root = createRoot(document.querySelector('main'));
    function Chat({text,live,sid}) {
      const v = window.viewportHook = useTranscriptViewport({messages:[text],sessionId:sid});
      return <div id="scroll" ref={v.scrollRef} onScroll={e=>v.trackScrollPosition(e.currentTarget)}>
        <div ref={v.innerRef}><Markdown key={sid} text={text} streaming={live} typing="snapshot" onWikilink={sid==="links"?wiki:undefined} onFileLink={file} /></div>
      </div>;
    }
    window.show=(text,live,sid)=>flushSync(()=>root.render(<NextIntlClientProvider locale="en" timeZone="UTC" messages={messages}><Chat {...{text,live,sid}}/></NextIntlClientProvider>));
  ` },
});
const browser = await chromium.launch({ executablePath: process.env.CHROME, args: ['--enable-precise-memory-info'] });
try {
  const page = await browser.newPage({ offline: true });
  page.on('pageerror', e => console.error(e));
  await page.route('**/*', route => route.fulfill({contentType:'text/html', body:'<html></html>'}));
  await page.goto('http://fixture.test');
  await page.setContent('<style>#scroll{height:500px;width:720px;overflow:auto}pre{overflow-x:auto}.break-words{overflow-wrap:break-word}</style><input><main></main>');
  await page.addScriptTag({content: bundle.outputFiles[0].text});
  await page.evaluate(async () => {
    window.parses = [];
    window.frame = () => new Promise(resolve => requestAnimationFrame(resolve));
    window.wait = ms => new Promise(resolve => setTimeout(resolve, ms));
    window.check = (ok, msg) => { if (!ok) throw Error(msg); };
    const $ = s => document.querySelector(s);
    const code = '```js\n' + 'const x = 123;\n'.repeat(300) + 'x'.repeat(300);
    show(code, true, 'a'); await wait(120);
    const pre = $('pre'); pre.scrollLeft = 100;
    const range = new Range(); range.selectNodeContents($('pre span'));
    getSelection().addRange(range);
    const selected = getSelection().toString();
    show(code + 'ABC', true, 'a'); await wait(100);
    check(selected && selected === getSelection().toString(), 'selection');
    Object.defineProperty(navigator,'clipboard',{value:{writeText:t=>window.copied=t}});
    $('button').click(); check(window.copied === code.slice(6) + 'ABC','copy');
    show(code + 'ABC\n```', false, 'a');
    check(pre === $('pre') && pre.scrollLeft === 100 && $('pre span'), 'code scroll/highlight');
    const closed = code + 'ABC\n```';
    show(closed,true,'a'); parses.length=0;
    show(closed+'\n\nnext',true,'a'); await wait(100);
    check(pre === $('pre') && pre.scrollLeft === 100 && !parses.some(n=>n>4096),'reuse closed '+parses);
    show('intro\n```js\n\n'+'x'.repeat(5000),true,'a');
    check($('pre').textContent==='\n'+'x'.repeat(5000)+'\n','blank code line');
    show('---\ntitle: Demo\n---\n[[Wiki|go]]\n\n[bad](javascript:alert)\n\n[file](/tmp/file.ts#L2)',true,'links');
    $('button').click();check(window.wiki==='Wiki' && !$('a').getAttribute('href') && $('main').textContent.includes('Demo'),'wiki, frontmatter, URLs');
    document.querySelectorAll('button')[1].click();check(window.file.path==='/tmp/file.ts','file link');
    show('a\n\nb', true, 'a'); parses.length = 0;
    show('a\n\nbc', true, 'a'); check(parses.join() === '2', 'stable parse '+parses);
    const table = '|a|b|\n|--|--|\n' + '|1|2|\n'.repeat(100);
    show(table,true,'a'); const row = $('tbody tr'); show(table+'|x|y|',true,'a');
    check(row === $('tbody tr') && $('tbody').children.length === 101, 'rows');
    await wait(120);
    const v = viewportHook, el = $('#scroll');
    let requests = 0; const raf = window.requestAnimationFrame;
    window.requestAnimationFrame = cb => {requests++;return raf(cb)};
    for(let i=0;i<100;i++) v.pinToBottom();
    window.requestAnimationFrame = raf;
    check(requests === 1, 'raf '+requests);
    v.noteScrollInput(el,false); el.scrollTop -= 30; const top = el.scrollTop;
    await frame(); await frame(); check(el.scrollTop === top && !v.stickRef.current, 'up');
    v.jumpToLatest(); await frame(); check(el.scrollTop+el.clientHeight===el.scrollHeight,'jump');
    el.firstChild.style.paddingBottom='300px'; await frame(); await frame(); await frame();
    check(el.scrollTop+el.clientHeight===el.scrollHeight,'resize');
    v.pinToBottom(); v.stickRef.current=false; el.scrollTop=200;
    await frame(); check(el.scrollTop===200,'search anchor');
    v.onWindowEndChange(true); v.pinToBottom(); await frame(); check(el.scrollTop===200,'history window');
    v.onWindowEndChange(false);
    v.pinToBottom(); show(table+'|y|z|',true,'new'); el.scrollTop=150;
    await frame(); check(el.scrollTop===150,'old frame');
    show('z'.repeat(5000),true,'a');show('z'.repeat(6000),true,'a');
    show('replacement',true,'b');await wait(150);check($('main').textContent==='replacement','switch');
    show('z'.repeat(5000),true,'b'); show('z'.repeat(6000),true,'b');show('end',false,'b');
    check($('main').textContent==='end','stop');
  });
  console.log('interaction checks passed');
  for (const kind of [14,64,256,'code','table','complex','paragraph']) for (const live of [false,true]) {
    console.log(kind, live?'stream':'full', await page.evaluate(async ({kind,live}) => {
      const prose='A **report** with `inline` tokens and ' + 'ordinary text '.repeat(12) + '\n\n';
      let text = typeof kind==='number' ? prose.repeat(Math.floor(kind*1024/prose.length))+'tail'
        : kind==='code' ? '```js\n'+'const a = 42;\n'.repeat(1000)
        : kind==='table' ? '|a|b|\n|--|--|\n'+'|alpha|beta|\n'.repeat(500)
        : kind==='paragraph' ? 'a'.repeat(65536)
        : '---\ntitle: Demo\n---\n[first][x]\n\nTitle\n===\n\n> a\n> b\n\n1. a\n\n   - nested\n\n[^1]\n\n[x]: https://example.org\n\n[^1]: note\n\n';
      const sid=String(kind)+live, input=document.querySelector('input');
      const now=()=>performance.now(), heap=()=>performance.memory.usedJSHeapSize/1048576;
      const t=now();show(text,live,sid);const mount=now()-t;
      await wait(250); const before=heap();parses.length=0;
      const samples=[],tasks=[],inputs=[];
      let commits=0;
      const changes=new MutationObserver(()=>commits++);
      changes.observe(document.querySelector('main'),{childList:true,characterData:true,subtree:true});
      const observer=new PerformanceObserver(list=>tasks.push(...list.getEntries()));observer.observe({type:'longtask'});
      for(let i=0;i<15;i++) {
        await frame(); text+=kind==='table'?'|a|b|\n':kind==='code'?'const b=1;\n':' token';
        const start=now();const event=new Promise(resolve=>setTimeout(()=>{input.value+='a';input.dispatchEvent(new Event('input'));inputs.push(now()-start);resolve()},0));
        show(text,live,sid); void document.querySelector('main').offsetHeight;
        samples.push(now()-start);await event;
      }
      await wait(150);observer.disconnect();changes.disconnect();const after=heap();
      const parsed=parses.reduce((a,b)=>a+b,0);
      const finish=now(); show(text,false,sid);const stop=now()-finish;
      const html=()=>document.querySelector('.selectable').innerHTML;
      await wait(180);const actual=html();show(text,false,sid+'ref');await wait(180);
      check(actual===html(),'final DOM '+kind);
      const med=a=>a.sort((a,b)=>a-b)[7].toFixed(1);
      return {commits,mount:mount.toFixed(1),median:med(samples),max:Math.max(...samples).toFixed(1),input:med(inputs),tasks:tasks.length,heapDelta:(after-before).toFixed(1),parsed,stop:stop.toFixed(1)};
    },{kind,live}));
  }
} finally { await browser.close(); }
