import Cocoa
import WebKit
let app = NSApplication.shared
app.setActivationPolicy(.prohibited)
let parent = NSView(frame:NSRect(x:0,y:0,width:1150,height:800))
final class Probe: NSObject, WKNavigationDelegate {
 let web:WKWebView
 let name:String
 init(_ mode:String) {
  name=mode
  let cfg=WKWebViewConfiguration(); cfg.websiteDataStore = .nonPersistent()
  web=WKWebView(frame:parent.bounds,configuration:cfg)
  super.init(); parent.addSubview(web); web.navigationDelegate=self
  let address="https://sf-alidocs.dingtalk.com/"
  if name=="native" { web.load(URLRequest(url:URL(string:address)!)) }
  else {web.loadHTMLString("<iframe width='1100' height='750' sandbox='allow-scripts' srcdoc=\"<iframe width='1000' height='680' src='https://sf-alidocs.dingtalk.com/'></iframe>\"></iframe>",baseURL:URL(string:"http://127.0.0.1:8787/"))}
 }
 func webView(_ w:WKWebView,decidePolicyFor response:WKNavigationResponse,decisionHandler:@escaping(WKNavigationResponsePolicy)->Void){
 if let r=response.response as? HTTPURLResponse {print(name,r.url?.host ?? "local",r.statusCode,response.isForMainFrame,r.value(forHTTPHeaderField:"X-Frame-Options") ?? "-")}; decisionHandler(.allow)
 }
 func webView(_ w:WKWebView,didFailProvisionalNavigation n:WKNavigation!,withError e:Error){print(name,"provisional",(e as NSError).code)}
 func inspect(){web.evaluateJavaScript("""
 (()=>({ready:document.readyState,len:document.body?.innerText.length,storage:(()=>{try{return typeof window.localStorage}catch(e){return e.name}})(),loginButton:[...document.querySelectorAll('a,button,[role=button]')].some(e=>e.getBoundingClientRect().width&&/登录|sign in/i.test(e.innerText)),login:/登录|扫码|sign in/i.test(document.body?.innerText||''),qr:!!document.querySelector('canvas,[class*=qrcode]'),frames:document.querySelectorAll('iframe').length}))()
 """){ v,e in print(self.name,self.web.url?.host ?? "-", v ?? "unknown",(e as NSError?)?.code ?? 0) }}
}
let a=Probe("native"),b=Probe("sandbox")
RunLoop.main.run(until:Date().addingTimeInterval(13));a.inspect();b.inspect();RunLoop.main.run(until:Date().addingTimeInterval(2))
