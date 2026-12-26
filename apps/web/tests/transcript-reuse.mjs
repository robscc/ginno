// Run from apps/web with Playwright installed. BASE_REF=HEAD also measures the
// five display files from a local Git revision against the same dependencies.
import { createRequire } from 'node:module';
import { execFileSync } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import { relative } from 'node:path';
const require = createRequire(import.meta.url);
const { chromium } = require('playwright');
const vite = require.resolve('vite', { paths: [require.resolve('vitest')] });
const { build } = require(require.resolve('esbuild', { paths: [vite] }));

const findHistory = ['first', 'second'].map(id => ({
  role:'assistant', id, blocks:[{kind:'text', text:id+' **needle**'}],
}));

async function fixture(ref) {
  const bundle = await build({
    loader: {'.svg':'dataurl'}, bundle: true, write: false, minify: true, jsx: 'automatic',
    define: { 'process.env.NODE_ENV': '"production"', 'process.env': '{}' },
    plugins: [{ name: 'fixture', setup(api) {
      api.onResolve({ filter: /^next\/navigation$/ }, () => ({ path: 'router', namespace: 'mock' }));
      api.onLoad({ filter: /.*/, namespace: 'mock' }, () => ({ contents: 'export const useRouter=()=>({})' }));
      api.onLoad({ filter: /\/lib\/store\.tsx$/ }, () => ({ loader:'tsx', resolveDir: process.cwd(), contents: `
        import {createContext,useContext} from 'react';
        export const Store=createContext(null);
        export const useGinno=()=>useContext(Store);
      ` }));
      api.onLoad({ filter: /\/chat\/(stream\/TranscriptList|streamCards|blocks|blocks\/(ProcessFold|toolBlocks))\.tsx$/ }, async ({path}) => {
        const rowProbe = !ref && path.endsWith('/TranscriptList.tsx');
        let contents = ref ? execFileSync('git', ['show', `${ref}:./${relative(process.cwd(), path)}`], { encoding:'utf8' }) : await readFile(path, 'utf8');
        // Count function bodies, not parent JSX calls. Count creation of hidden
        // detail elements separately from calls to mounted ToolBlock instances.
        contents = contents
          .replace('const hex = agentHex(agent?.color);\n// 子会话', 'window.hit(streaming ? "tail" : "history"); const hex = agentHex(agent?.color);\n// 子会话')
          .replace('const td = useTranslations("delegatedChat")', 'window.hit("user"); const td = useTranslations("delegatedChat")')
          .replace('const refMap = webRefMap(blocks)', 'window.hit(streaming ? "tailContent" : "historyContent"); const refMap = webRefMap(blocks)')
          .replace('snapshot={b.snapshot}', 'snapshot={(window.hit("create:"+b.id), b.snapshot)}')
          .replace('const [loaded, setLoaded]', 'window.hit("tool:"+callId); const [loaded, setLoaded]');
        if (rowProbe) contents = contents.replace('  const router = useRouter();\n  // chat 域翻译', '  const router = useRouter(); window.hit("row:"+m.id);\n  // chat 域翻译');
        return { loader: 'tsx', contents };
      });
    } }],
    stdin: { resolveDir: process.cwd(), loader:'tsx', contents: `
      import {useMemo} from 'react';
      import {createRoot} from 'react-dom/client';
      import {flushSync,createPortal} from 'react-dom';
      import {useSessionFind} from './src/components/chat/stream/useSessionFind';
      import {FindBar} from './src/components/chat/stream/FindBar';
      import {FIND_REVEAL_ROW} from '@/lib/sessionFind';
      import {NextIntlClientProvider} from 'next-intl';
      import {Store} from '@/lib/store';
      import {TranscriptList,useTranscriptProjection} from './src/components/chat/stream/TranscriptList';
      ${['en','zh-CN'].map((locale,i)=>['chat','composer','code','devswap','delegatedChat'].map(name=>`import ${name}${i} from './messages/${locale}/${name}.json';`).join('\n')).join('\n')}
      const catalogs=[{...chat0,...composer0,...code0,...devswap0,...delegatedChat0},{...chat1,...composer1,...code1,...devswap1,...delegatedChat1}];
      const root=createRoot(document.querySelector('main'));
      window.counts={}; window.hit=k=>counts[k]=(counts[k]||0)+1;
      const text=text=>({kind:'text',text});
      const tool=id=>({kind:'tool',id,name:'read_file',pending:false,content:'result-'+id});
      const history=[{role:'user',id:'user',blocks:[text('prompt')]},
        {role:'assistant',id:'past',blocks:[text('select me'),tool('shown'),text('after')]},
        {role:'assistant',id:'fold',blocks:[tool('a'),tool('b')]},
        {role:'assistant',id:'ask',blocks:[{kind:'question',id:'q',question:'choose',status:'pending',options:['YES','NO']}]}];
      const refs={scrollRef:{current:document.querySelector('main')},stickRef:{current:true},resetTranscriptWindowRef:{},transcriptScrollInputRef:{},onWindowEndChange:()=>{}};
      const agents=[];
      const findHistory=${JSON.stringify(findHistory)};
      const visibleMessages=rows=>rows;
      const mapHistory=response=>response.messages;
      window.addEventListener(FIND_REVEAL_ROW,({detail})=>{
        if(detail.scrollEl===refs.scrollRef.current) window.revealed=detail.rowKey;
      });
      function List({n,sid,type,result}) {
        const searching=sid.startsWith('find-');
        const rows=searching?findHistory:history;
        // Search state changes alone do not append another stream chunk.
        const messages=useMemo(()=>[...rows,{role:'assistant',id:'tail',blocks:[tool('hidden'),tool('hidden2'),text(searching?'delta'.repeat(n):'delta'+n),{...tool('visible'),name:'bg_run',content:result}]}],[rows,n,result,searching]);
        const projection=useTranscriptProjection(messages,sid);
        const state=useSessionFind({messages,projection,sessionId:sid,scrollRef:refs.scrollRef,
          sourceMessages:messages,liveId:'tail',visibleMessages,mapHistory,historyRevision:sid,
          historyLoading:false,loadHistory:()=>{throw Error('unexpected page read')}});
        return <><TranscriptList {...refs} messages={messages} projection={projection} session={{id:sid,type}} liveId='tail' running wsStatus='live'
          answerQuestion={(...args)=>window.answer=[sid,n,...args]} />
          {createPortal(<FindBar state={state}/>,document.querySelector('aside'))}</>;
      }
      window.show=(n,sid='one',type='main',lang=0,result='output')=>flushSync(()=>root.render(
        <NextIntlClientProvider locale={lang?'zh-CN':'en'} timeZone='UTC' messages={catalogs[lang]}>
          <Store.Provider value={{activeSessionId:sid,agents,sessions:[],plansBySession:{},openInCode:()=>{}}}>
            <List {...{n,sid,type,result}}/>
          </Store.Provider>
        </NextIntlClientProvider>));
    ` },
  });
  return bundle.outputFiles[0].text;
}
const browser=await chromium.launch({executablePath:process.env.CHROME});
try {
  for (const ref of [process.env.BASE_REF, null].filter(v=>v!==undefined)) {
    const page=await browser.newPage({offline:true});
    const errors=[];
    page.on('pageerror', e=>errors.push(e.message));
    await page.route('**/*', r=>r.request().isNavigationRequest()?r.fulfill({contentType:'text/html',body:'<aside></aside><main style="height:180px;overflow:auto"></main>'}):r.abort());
    await page.route(/\/sessions\/find-(one|two)\/history\?index=true/, route=>{
      const revision=new URL(route.request().url()).pathname.split('/').at(-2);
      return route.fulfill({json:{ok:true,revision,messages:findHistory}});
    });
    await page.goto('http://fixture.test');
    await page.addScriptTag({content:await fixture(ref)});
    const result=await page.evaluate(async baseline=>{
      const check=(v,msg)=>{if(!v)throw Error(msg)};
      const tick=()=>new Promise(resolve=>setTimeout(resolve,50));
      const $=s=>document.querySelector(s);
      const option=()=>Array.from(document.querySelectorAll('button')).find(b=>b.textContent==='YES');
      Object.defineProperty(navigator,'clipboard',{value:{writeText:t=>window.copied=t}});
      show(0); await tick();
      const p=$('[data-msg-id=past] p');
      const selection=new Range();selection.selectNodeContents(p);getSelection().addRange(selection);
      const main=$('main');main.scrollTop=20;
      check(counts.history && counts.user && counts['create:hidden'] && counts['tool:shown'] && counts['tool:visible'] && counts.historyContent ||
        !baseline && counts.history && counts.user && !counts['create:hidden'] && counts['tool:shown'] && counts['tool:visible'] && counts.historyContent,JSON.stringify(counts));
      window.counts={};
      for(let i=1;i<=20;i++)show(i);
      const measured={...counts};
      check(counts.tail===20 && counts.tailContent===20 && main.textContent.includes('delta20'),JSON.stringify(counts));
      if(baseline)return measured;
      const expected=['row:tail','tail','tailContent','create:visible'];
      check(expected.every(k=>counts[k]===20) && Object.keys(counts).length===expected.length,
        'unexpected history, hidden detail or tool render '+JSON.stringify(counts));
      check(getSelection().toString()==='select me' && main.scrollTop===20,'selection/scroll '+getSelection().toString()+' '+main.scrollTop+' '+JSON.stringify(measured));
      $('[data-msg-id=past] button').click();check(window.copied==='select me\n\nafter','copy');
      option().click();check(window.answer.join()==='one,20,q,YES,0,false','latest callback');
      const fold=$('[data-msg-id=fold] section');
      fold.dispatchEvent(new Event('ginno:reveal-process-block'));await tick();
      check(fold.querySelector('[data-block-idx="1"] [data-tool-row]'),'find');
      const header=fold.querySelector('[data-reveal-record]');header.click();await tick();
      show(21);check(header.getAttribute('aria-expanded')==='false' && header.isConnected,'toggle');
      $('[data-process-live] button').click();await tick();
      check($('[data-process-detail] [data-tool-row]'),'dialog');
      show(22,'one','main',0,'updated');
      check(main.textContent.includes('updated') && !option().disabled,'tool result');
      show(22,'one','channel',0,'updated');
      check(option().disabled,'channel');
      show(22,'one','channel',1,'updated');
      check($('[data-msg-id=past] button').title.match(/[\u4e00-\u9fff]/),'locale');
      show(23,'two');option().click();check(window.answer[0]==='two','session');
      check(!$('[data-process-dialog]') && !header.isConnected,'session isolation');
      return measured;
    },!!ref).catch(e=>{throw Error([e,...errors].join('\n'))});
    if(!ref) await verifyFind(page);
    if(errors.length)throw Error(errors.join('\n'));
    console.log(ref || 'worktree',result);
    await page.close();
  }
} finally { await browser.close(); }

async function verifyFind(page) {
  const input=page.locator('aside input');
  const open=()=>page.evaluate(()=>window.dispatchEvent(new Event('ginno:find-open')));
  const append=(n,sid='find-one')=>page.evaluate(([n,sid])=>show(n,sid),[n,sid]);
  const expectHit=async (active,other,status,n)=>{
    await page.waitForFunction(({active,other,status,n})=>{
      const row=id=>document.querySelector(`[data-msg-id="${id}"]`);
      const matches=(name,id)=>{
        const ranges=CSS.highlights.get(name);
        if(ranges?.size!==1) return false;
        const [range]=ranges;
        const owner=range.startContainer.parentElement?.closest('[data-find-row]');
        return range.toString()==='needle' && owner?.isConnected && owner===row(id) &&
          owner.dataset.findRow===JSON.stringify(['message',id])+':0';
      };
      const viewport=document.querySelector('main').getBoundingClientRect();
      if(document.querySelector('aside [role=status]')?.textContent!==status ||
        !row('tail').textContent.includes('delta'.repeat(n)) ||
        !matches('find-hit-active',active) || !matches('find-hit',other) ||
        window.revealed!==row(active).dataset.findRow) return false;
      const [range]=CSS.highlights.get('find-hit-active');
      const rect=range.getBoundingClientRect();
      return rect.height>0 && rect.top>=viewport.top && rect.bottom<=viewport.bottom;
    },{active,other,status,n},{timeout:5000});
  };
  await append(1);
  await open();
  await input.fill('needle');
  await expectHit('first','second','1/2',1);
  await page.evaluate(()=>{window.counts={}});
  await append(2);
  await input.press('Enter');
  await expectHit('second','first','2/2',2);
  await append(3);
  await expectHit('second','first','2/2',3);
  await input.press('Shift+Enter');
  await expectHit('first','second','1/2',3);
  const counts=await page.evaluate(()=>window.counts);
  if(counts.history || counts.historyContent || counts['row:first'] || counts['row:second'] || counts['row:tail']!==2 || counts.tailContent!==2)
    throw Error('find rerenders '+JSON.stringify(counts));
  await input.fill('');
  await page.waitForFunction(()=>document.querySelector('aside [role=status]').textContent==='' &&
    !CSS.highlights.get('find-hit')?.size && !CSS.highlights.get('find-hit-active')?.size);
  await input.fill('needle');
  await expectHit('first','second','1/2',3);
  // Reuse identical row IDs and text so leaked state would still be visible.
  await append(4,'find-two');
  await page.waitForFunction(()=>!document.querySelector('aside input') &&
    !CSS.highlights.has('find-hit') && !CSS.highlights.has('find-hit-active'));
  await open();
  await input.waitFor();
  if(await input.inputValue() || await page.locator('aside [role=status]').textContent())
    throw Error('search leaked across sessions');
  console.log('find: 1/2 -> 2/2 -> 2/2 -> 1/2, clear, session reset, data-find-row OK',counts);
}
