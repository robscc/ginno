"""Offline Chromium smoke tests with a scripted, opaque-origin MCP App host."""

import unittest
from pathlib import Path

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None

HTML = (Path(__file__).parents[1] / "ui/index.html").read_text()
HOST = r"""<button id="outside">outside</button><iframe sandbox="allow-scripts" style="display:block;border:none;width:100%;height:90vh"></iframe>
<script>
const frame=document.querySelector('iframe'), calls=[], states=[];
const nodeId='A'.repeat(32), url='https://alidocs.dingtalk.com/i/nodes/'+nodeId;
const doc={documentRef:'doc_test',nodeId,title:'测试文档',host:'alidocs.dingtalk.com',url};
const watch={...doc,observedId:'seen',observedAt:150,baselineAt:100,intervalSec:60,baselineMode:'hash',unread:true,metadataChanged:true};
let fail='',watched=false;
function send(data){frame.contentWindow.postMessage({jsonrpc:'2.0',...data},'*')}
function push(d){send({method:'ui/notifications/tool-result',params:{structuredContent:d}})}
window.onmessage=({data:m})=>{
 if(m.method==='ui/initialize')return send({id:m.id,result:{hostCapabilities:{experimental:{'io.ginno/view-state':{}}},hostContext:{theme:'dark'}}});
 if(m.method==='ui/notifications/initialized' && window.reopen){
   send({method:'io.ginno/restore-view-state',params:JSON.stringify(states.at(-1))});
   return push({...doc,view:'document'});
 }
 if(m.method==='ui/notifications/initialized')return push({view:'workspace',connected:true,message:'就绪'});
 if(m.method==='io.ginno/document-closed')return window.closedDocument=true;
 if(m.method==='io.ginno/view-state')return states.push(JSON.parse(m.params));
 const {name,arguments:a}=m.params; calls.push(m.params);
 if(window.rpcError){const message=window.rpcError;window.rpcError=null;return send({id:m.id,error:{message}})}
 if(fail){const text=fail;fail='';return send({id:m.id,result:{isError:true,content:[{type:'text',text}]}})}
 let d;
 switch(name){
 case 'open_document':d={...doc,view:'document',watching:watched,accountHint:'demo'};break;
 case 'read_document':d={...doc,scope:a.scope,observedAt:123,...(a.scope==='outline'?{outline:[{blockId:'b',level:1,title:'第一节'}]}:a.scope==='section'?{text:'章节内容'}:{version:0,markdown:'# 标题\n<img src=x onerror=alert()>\n![图](https://invalid.example/)\n|A|B|C|\n|---|---|---|\n|1|2|3|\n'+Array.from({length:80},(_,i)=>'段落'+i).join('\n')})};break;
 case 'search_documents':case 'recent_documents':d={items:[doc],nextCursor:a.cursor?null:'next'};break;
 case 'watch_document':watched=true;d={...watch,unread:false,metadataChanged:false};break;
 case 'unwatch_document':watched=false;d={watching:false,cleared:a.clearBaseline};break;
 case 'list_watches':d={watches:watched?[watch]:[]};break;
 case 'mark_as_read':d={...watch,observedId:'newer'};break;
 case 'compare_versions':case 'get_document_changes':d={...doc,...(name==='compare_versions'?a:watch),view:'changes',changed:true,message:'比较',changes:[{type:'replace',before:'之前',after:'之后'}]};break;
 default:throw Error(name);
 }
 send({id:m.id,result:{structured:d}});push(d);
};
</script>"""


@unittest.skipUnless(sync_playwright, "Install Playwright and Chromium to run UI tests")
class DingDocsUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = p = self.browser.new_page(
            viewport={"width": 390, "height": 844}, offline=True
        )
        p.set_default_timeout(2500)
        self.errors = []
        p.on("pageerror", lambda e: self.errors.append(str(e)))
        p.clock.install()
        p.set_content(HOST)
        p.evaluate("(html)=>frame.srcdoc=html", HTML)
        self.ui = p.frame_locator("iframe")
        self.el = self.ui.locator
        expect(self.el("#connection")).to_have_text("就绪")
        self.assertEqual(p.evaluate("calls"), [])

    def tearDown(self):
        self.page.close()
        self.assertEqual(self.errors, [])

    def open(self):
        self.el("#url").fill(self.page.evaluate("url") + "?private=1#anchor")
        self.el("#url").press("Enter")
        expect(self.el("#sync")).to_contain_text("同步于")
        expect(self.el("#bar")).to_be_hidden()
        self.page.keyboard.press("Escape")
        expect(self.el("#back")).to_be_focused()

    def test_keyboard_reader(self):
        self.el("#url").fill("https://alidocs.dingtalk.com.invalid/i/nodes/" + "A" * 32)
        self.el("#url").press("Enter")
        expect(self.el("#warning")).to_be_visible()
        self.open()
        self.assertEqual(
            self.page.evaluate("calls.map(x=>x.name)"),
            ["open_document", "read_document"],
        )
        self.assertEqual(self.page.evaluate("calls[0].arguments.url===url"), True)
        expect(self.el("img,article iframe,article script")).to_have_count(0)
        expect(self.el("table")).to_have_count(1)
        self.page.keyboard.press("Tab")
        self.page.keyboard.press("Space")
        expect(self.el("#expand")).to_be_focused()
        self.page.keyboard.press("Escape")
        for width, height in [(1280, 820), (900, 600), (390, 844), (280, 600)]:
            self.page.set_viewport_size({"width": width, "height": height})
            for target in ["html", "#scroll", "#bar"]:
                self.assertTrue(
                    self.el(target).evaluate("e=>e.scrollWidth<=e.clientWidth")
                )
        self.el("#outline").click()
        self.el("#panel button").press("Enter")
        expect(self.el("article")).to_have_text("章节内容")
        self.el("#ask").click()
        self.el("textarea").first.fill("解释一下")
        expect(self.el("textarea").last).to_have_value("解释一下")
        self.el("select").select_option("section")
        self.assertIn("章节内容", self.el("textarea").last.input_value())
        self.page.keyboard.press("Escape")
        expect(self.el("#ask")).to_be_focused()
        self.el("#back").click()
        expect(self.el("#url")).to_be_focused()

    def test_watch_and_compare(self):
        self.open()
        self.el("#watch").click()
        self.el("#panel select").last.select_option("memory")
        self.el("#panel button").click()
        expect(self.el("#watch")).to_have_text("取消关注")
        self.el("#changes").click()
        expect(self.el(".minus")).to_contain_text("之前")
        self.el("article button").click()
        expect(self.el("#notice")).to_contain_text("仍有新变化")
        self.assertEqual(
            self.page.evaluate("calls.at(-1).arguments.observedId"), "seen"
        )
        self.el("#history").click()
        self.el("#panel input").first.fill("0")
        self.el("#panel input").last.fill("2")
        self.el("#panel button").click()
        expect(self.el("#meta")).to_contain_text("V0 → V2")
        expect(self.el("article button")).to_have_count(0)
        self.el("#back").click()
        self.el("#watches").click()
        expect(self.el("#results")).to_contain_text("标题变化")
        self.el("#results button").last.click()
        self.el("#panel button").click()
        expect(self.el("#results")).to_have_text("暂无文档")
        self.assertEqual(
            self.page.evaluate(
                'calls.filter(c=>c.name==="unwatch_document").map(c=>c.arguments.clearBaseline)'
            ),
            [True],
        )

    def test_listing_and_errors(self):
        self.el("#recent").click()
        self.el("#more").click()
        expect(self.el(".item")).to_have_count(2)
        self.el("#query").fill("测试")
        self.el("#query").press("Enter")
        expect(self.el("#heading")).to_have_text("搜索结果")
        self.el(".item button").click()
        expect(self.el("table")).to_be_visible()
        self.el("#expand").click()
        self.page.evaluate("fail='DWS 超时'")
        self.el("#refresh").click()
        expect(self.el("#warning")).to_contain_text("超时")
        expect(self.el("table")).to_be_visible()
        self.page.evaluate("fail='无访问权限或节点不存在'")
        self.el("#refresh").click()
        expect(self.el("#home")).to_be_visible()
        expect(self.el("table,.item")).to_have_count(0)

    def test_timer_scroll(self):
        self.open()
        self.el("#scroll").evaluate("e=>e.scrollTop=500")
        self.el("#auto").check()
        self.page.clock.fast_forward(31000)
        self.page.wait_for_function("calls.length===3")
        expect(self.el("#notice")).to_be_hidden()
        self.assertEqual(self.el("#scroll").evaluate("e=>e.scrollTop"), 500)
        self.assertNotIn("段落", self.page.evaluate("JSON.stringify(states)"))
        self.page.locator("#outside").focus()
        self.page.clock.fast_forward(61000)
        self.assertEqual(self.page.evaluate("calls.length"), 3)

    def test_document_card_and_view_state(self):
        self.open()
        self.el("#scroll").evaluate("e=>e.scrollTop=385")
        self.page.wait_for_function("states.at(-1)?.y===385")
        self.page.evaluate("(html)=>{window.reopen=true;frame.srcdoc=html}", HTML)
        self.page.wait_for_function("calls.length===3")
        expect(self.el("#sync")).to_contain_text("同步于")
        expect(self.el("#bar")).to_be_hidden()
        self.assertEqual(self.el("#scroll").evaluate("e=>e.scrollTop"), 385)
        self.assertEqual(self.page.evaluate("calls.at(-1).name"), "read_document")

    def test_large_and_uncertain_write(self):
        self.open()
        self.page.evaluate("fail='快照过大，请先读取目录'")
        self.el("#refresh").click()
        expect(self.el("#problem")).to_contain_text("过大")
        self.el("#panel button").click()
        expect(self.el("article")).to_have_text("章节内容")
        self.el("#watch").click()
        self.page.evaluate("window.rpcError='timed out'")
        self.el("#panel button").click()
        expect(self.el("#warning")).to_contain_text("未确认")
        self.page.clock.fast_forward(120000)
        self.assertEqual(
            self.page.evaluate('calls.filter(c=>c.name==="watch_document").length'), 1
        )
        self.assertEqual(
            self.page.evaluate("calls.at(-1).arguments.baselineMode"), "hash"
        )
