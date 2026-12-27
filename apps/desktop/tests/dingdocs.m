// Standalone macOS regression. No network requests or persistent website data.
#import "../src/dingdocs.m"
#include <assert.h>

// Never order this window on screen. Simulate host visibility for layout tests.
@interface FixtureWindow : NSWindow
@end
@implementation FixtureWindow
- (BOOL)isVisible { return YES; }
@end

static void waitFor(BOOL (^condition)(void)) {
    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:8];
    while (!condition() && deadline.timeIntervalSinceNow > 0)
        [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.02]];
    assert(condition());
}

int main(void) {
    @autoreleasepool {
        NSURL *target = [NSURL URLWithString:@"https://sf-alidocs.dingtalk.com/i/nodes/12345678901234567890123456789012"];
        NSURL *login = [NSURL URLWithString:@"https://sf-login.dingtalk.com/sso"];
        assert(destination(target, target, NO) == DDOriginal);
        assert(destination(login, target, YES) == DDLogin);
        assert(destination(login, target, NO) == DDBlocked);
        assert(destination(login, [NSURL URLWithString:@"https://alidocs.dingtalk.com/"], YES) == DDBlocked);
        for (NSString *bad in @[@"https://sf-alidocs.dingtalk.com/i/nodes/12345678901234567890123456789013",
            @"https://sf-login.dingtalk.com.evil.test/", @"https://user@sf-login.dingtalk.com/",
            @"http://sf-login.dingtalk.com/", @"https://sf-login.dingtalk.com:8080/", @"file:///tmp/x",
            @"https://sf-alidocs.dingtalk.com/i/nodes%2F12345678901234567890123456789012"])
            assert(destination([NSURL URLWithString:bad], target, YES) == DDBlocked);
        [NSApplication sharedApplication];
        GinnoDocument *doc = [GinnoDocument new];
        WKWebViewConfiguration *config = [WKWebViewConfiguration new];
        config.websiteDataStore = WKWebsiteDataStore.nonPersistentDataStore;
        doc.page = [[GinnoDocumentPage alloc] initWithFrame:NSMakeRect(0,0,640,480) configuration:config];
        doc.target = target;
        doc.state = DDOriginal;
        [doc.page loadHTMLString:@"<nav style='display:flex'>Nav</nav><main><article>Fixture</article></main>" baseURL:target];
        waitFor(^BOOL { return !doc.page.loading && doc.page.URL != nil; });
        NSString *script = [NSString stringWithContentsOfFile:@"apps/desktop/src/dingdocs-focus.js" encoding:NSUTF8StringEncoding error:nil];
        assert(script);
        [doc adapt:YES script:script.UTF8String];
        waitFor(^BOOL { return !doc.evaluating; });
        assert(doc.state == DDFocused);
        [doc adapt:NO script:script.UTF8String];
        waitFor(^BOOL { return !doc.evaluating; });
        assert(doc.state == DDOriginal);
        __block BOOL restored = NO;
        [doc.page evaluateJavaScript:@"document.querySelector('nav').style.display === 'flex' && !window.__TAURI_INTERNALS__ && !window.webkit?.messageHandlers?.ipc" completionHandler:^(id value,NSError *error) { restored = [value isEqual:@YES]; }];
        waitFor(^BOOL { return restored; });
        [doc.page loadHTMLString:@"<nav>Nav</nav><main>Unknown</main>" baseURL:target];
        waitFor(^BOOL { return !doc.page.loading; });
        [doc adapt:YES script:script.UTF8String];
        waitFor(^BOOL { return !doc.evaluating; });
        assert(doc.state == DDFallback);
        FixtureWindow *window = [[FixtureWindow alloc] initWithContentRect:NSMakeRect(0,0,900,600)
            styleMask:NSWindowStyleMaskBorderless backing:NSBackingStoreBuffered defer:YES];
        WKWebView *host = [[WKWebView alloc] initWithFrame:NSMakeRect(0,0,900,600) configuration:config];
        [window.contentView addSubview:host];
        [window.contentView addSubview:doc.page positioned:NSWindowAbove relativeTo:host];
        doc.parent = host;
        void *parent = (__bridge void *)host;
        active = doc;
        doc.owner = 1;
        double rect[] = {100, 100, 700, 400, 900, 600};
        ginno_dingdocs(parent, 1, 1, NULL, rect, script.UTF8String);
        assert(!doc.page.hidden && NSEqualSizes(doc.page.frame.size, NSMakeSize(700,400)));
        rect[2] = 300;
        ginno_dingdocs(parent, 1, 1, NULL, rect, script.UTF8String);
        assert(doc.page.frame.size.width == 300);
        rect[2] = 900;
        assert(ginno_dingdocs(parent, 1, 1, NULL, rect, script.UTF8String) == DDHidden && doc.page.hidden);
        assert(ginno_dingdocs(parent, 2, 4, NULL, NULL, NULL) == DDClosed && active == doc);
        assert(ginno_dingdocs(parent, 1, 3, NULL, NULL, NULL) == DDHidden && doc.page.hidden);
        assert(ginno_dingdocs(parent, 1, 4, NULL, NULL, NULL) == DDHidden && !active && !doc.page);
        assert(window.contentView.subviews.count == 1);
        puts("PASS bounds, resize, clipping, navigation, isolated WKWebView, focus, restore, fallback, stale owner, hide and close");
    }
}
