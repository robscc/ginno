#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>

// Values returned to dingdocs.rs. No page URLs or page-provided strings cross the bridge.
typedef NS_ENUM(int, DDState) {
    DDClosed = -1, DDLoading, DDLogin, DDOriginal, DDFocused, DDFallback, DDBlocked, DDFailed, DDHidden
};

static DDState destination(NSURL *url, NSURL *target, BOOL authenticating) {
    if (!url || !target) return DDBlocked;
    NSURLComponents *parts = [NSURLComponents componentsWithURL:url resolvingAgainstBaseURL:YES];
    if (![parts.scheme isEqual:@"https"] || parts.user || parts.password || parts.port) return DDBlocked;
    if ([parts.percentEncodedHost isEqual:target.host] && [parts.percentEncodedPath isEqual:target.path])
        return DDOriginal;
    if (authenticating && [target.host isEqual:@"sf-alidocs.dingtalk.com"] &&
        [parts.percentEncodedHost isEqual:@"sf-login.dingtalk.com"]) return DDLogin;
    return DDBlocked;
}

// Remove WebKit's external-open / save-as context menu and file chooser.
@interface GinnoDocumentPage : WKWebView
@end
@implementation GinnoDocumentPage
- (void)willOpenMenu:(NSMenu *)menu withEvent:(NSEvent *)event {
    [menu removeAllItems];
}
@end

@interface GinnoDocument : NSObject <WKNavigationDelegate, WKUIDelegate>
@property uint32_t owner;
@property(strong) NSURL *target;
@property(strong) WKWebView *page;
@property(weak) WKWebView *parent;
@property BOOL authenticating, focusMode, evaluating, blocked;
@property DDState state;
@property NSTimeInterval heartbeat, lastEvaluation;
@property(strong) NSTimer *timer;
@end

static GinnoDocument *active;
@implementation GinnoDocument
- (void)close {
    [self.timer invalidate];
    [self.page stopLoading];
    self.page.navigationDelegate = nil;
    self.page.UIDelegate = nil;
    [self.page removeFromSuperview];
    self.page = nil;
    if (active == self) active = nil;
}
- (void)checkLease:(NSTimer *)timer {
    // Page reload, renderer crash or a lost close command must not leave a floating login surface.
    NSTimeInterval age = NSProcessInfo.processInfo.systemUptime - self.heartbeat;
    if (!self.parent.window || age > 8) [self close];
    else if (age > 1.5 || !self.parent.window.visible || self.parent.isHiddenOrHasHiddenAncestor) self.page.hidden = YES;
}
- (void)webView:(WKWebView *)page decidePolicyForNavigationAction:(WKNavigationAction *)action
 decisionHandler:(void (^)(WKNavigationActionPolicy))reply {
    BOOL allow = action.targetFrame != nil;
    if (@available(macOS 11.3, *)) allow &= !action.shouldPerformDownload;
    // Only the initial enterprise navigation may enter SSO. No popup, link click or child frame can start it.
    BOOL login = self.authenticating && action.targetFrame.mainFrame && action.sourceFrame.mainFrame &&
        (action.navigationType == WKNavigationTypeOther || destination(page.URL, self.target, YES) == DDLogin);
    DDState route = destination(action.request.URL, self.target, login);
    allow &= route != DDBlocked;
    if (!allow && (!action.targetFrame || action.targetFrame.mainFrame)) self.blocked = YES;
    reply(allow ? WKNavigationActionPolicyAllow : WKNavigationActionPolicyCancel);
}
- (void)webView:(WKWebView *)page decidePolicyForNavigationResponse:(WKNavigationResponse *)response
 decisionHandler:(void (^)(WKNavigationResponsePolicy))reply {
    NSHTTPURLResponse *http = (NSHTTPURLResponse *)response.response;
    BOOL allow = [http isKindOfClass:NSHTTPURLResponse.class] && response.canShowMIMEType &&
        destination(http.URL, self.target, self.authenticating && response.isForMainFrame) != DDBlocked &&
        [http.MIMEType isEqual:@"text/html"] &&
        ![[http valueForHTTPHeaderField:@"Content-Disposition"] localizedCaseInsensitiveContainsString:@"attachment"];
    if (!allow && response.isForMainFrame) self.blocked = YES;
    reply(allow ? WKNavigationResponsePolicyAllow : WKNavigationResponsePolicyCancel);
}
- (void)webView:(WKWebView *)page runOpenPanelWithParameters:(WKOpenPanelParameters *)parameters
 initiatedByFrame:(WKFrameInfo *)frame completionHandler:(void (^)(NSArray<NSURL *> *))reply {
    self.blocked = YES;
    reply(nil);
}
- (WKWebView *)webView:(WKWebView *)page createWebViewWithConfiguration:(WKWebViewConfiguration *)config
   forNavigationAction:(WKNavigationAction *)action windowFeatures:(WKWindowFeatures *)features {
    self.blocked = YES;
    return nil;
}
- (void)webView:(WKWebView *)page didStartProvisionalNavigation:(WKNavigation *)navigation {
    self.state = DDLoading;
    self.blocked = NO;
}
- (void)webView:(WKWebView *)page didCommitNavigation:(WKNavigation *)navigation {
    self.state = destination(page.URL, self.target, self.authenticating);
    if (self.state == DDOriginal) self.authenticating = NO;
}
- (void)webView:(WKWebView *)page didFailNavigation:(WKNavigation *)navigation withError:(NSError *)error {
    if (error.code != NSURLErrorCancelled && !self.blocked) self.state = DDFailed;
}
- (void)webView:(WKWebView *)page didFailProvisionalNavigation:(WKNavigation *)navigation withError:(NSError *)error {
    [self webView:page didFailNavigation:navigation withError:error];
}
- (void)webViewWebContentProcessDidTerminate:(WKWebView *)page { self.state = DDFailed; }
- (void)adapt:(BOOL)focus script:(const char *)script {
    if (self.state == DDLoading || self.state == DDLogin || self.state == DDFailed || self.evaluating ||
        destination(self.page.URL, self.target, NO) != DDOriginal) return;
    NSTimeInterval now = NSProcessInfo.processInfo.systemUptime;
    if (self.focusMode == focus && now - self.lastEvaluation < 1) return;
    self.focusMode = focus;
    self.lastEvaluation = now;
    if (@available(macOS 11.0, *)) {
        self.evaluating = YES;
        [self.page callAsyncJavaScript:@(script) arguments:@{@"focusMode": @(focus), @"path": self.target.path}
            inFrame:nil inContentWorld:WKContentWorld.defaultClientWorld completionHandler:^(id value, NSError *error) {
            self.evaluating = NO;
            if (self.state == DDLoading || destination(self.page.URL, self.target, NO) != DDOriginal) return;
            self.state = error ? DDFallback : !focus ? DDOriginal : [value isEqual:@YES] ? DDFocused : DDFallback;
        }];
    } else self.state = focus ? DDFallback : DDOriginal;
}
@end

// Called only on the AppKit thread via Tauri with_webview. The child is never registered with Wry.
int ginno_dingdocs(void *parent, uint32_t owner, int action, const char *url, const double *r, const char *script) {
    WKWebView *host = (__bridge WKWebView *)parent;
    if (action == 0) {
        if (!host.superview || !host.window) return DDClosed;
        [active close];
        active = [GinnoDocument new];
        active.owner = owner;
        active.parent = host;
        active.target = [NSURL URLWithString:@(url)];
        active.authenticating = YES;
        WKWebViewConfiguration *config = [WKWebViewConfiguration new];
        config.websiteDataStore = WKWebsiteDataStore.nonPersistentDataStore;
        config.preferences.javaScriptCanOpenWindowsAutomatically = NO;
        active.page = [[GinnoDocumentPage alloc] initWithFrame:NSZeroRect configuration:config];
        active.page.hidden = YES;
        active.page.navigationDelegate = active;
        active.page.UIDelegate = active;
        [host.superview addSubview:active.page positioned:NSWindowAbove relativeTo:host];
        active.heartbeat = NSProcessInfo.processInfo.systemUptime;
        active.timer = [NSTimer scheduledTimerWithTimeInterval:0.5 target:active selector:@selector(checkLease:) userInfo:nil repeats:YES];
        [active.page loadRequest:[NSURLRequest requestWithURL:active.target]];
        return DDLoading;
    }
    if (!active || active.owner != owner || active.parent != host) return DDClosed;
    if (action == 4) { [active close]; return DDHidden; }
    active.heartbeat = NSProcessInfo.processInfo.systemUptime;
    if (action == 3 || !host.window.visible || host.isHiddenOrHasHiddenAncestor || !host.superview ||
        !(r[0] >= 0 && r[1] >= 0 && r[2] > 0 && r[3] > 0 && r[4] >= r[0]+r[2] && r[5] >= r[1]+r[3])) {
        active.page.hidden = YES;
        return DDHidden;
    }
    // Same-document history changes may bypass navigation delegates.
    if (active.page.URL && destination(active.page.URL, active.target, active.authenticating) == DDBlocked) {
        active.page.hidden = YES;
        [active.page stopLoading];
        return DDBlocked;
    }
    CGFloat sx = host.bounds.size.width / r[4], sy = host.bounds.size.height / r[5];
    CGFloat y = host.flipped ? r[1] : r[5] - r[1] - r[3];
    NSRect frame = NSMakeRect(r[0]*sx, y*sy, r[2]*sx, r[3]*sy);
    active.page.frame = [host convertRect:frame toView:host.superview];
    active.page.hidden = NO;
    [active adapt:action == 1 script:script];
    return active.blocked ? DDBlocked : active.state;
}
