#include "include/capi/cef_app_capi.h"
#include "include/capi/cef_browser_capi.h"
#include "include/capi/cef_client_capi.h"
#include "include/capi/cef_display_handler_capi.h"
#include "include/capi/cef_life_span_handler_capi.h"
#include "include/cef_api_hash.h"
#import "include/cef_application_mac.h"
#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

// Minimal, non-activating Cocoa host. Keep the probe independent of Tao and
// the production pane so a regression in the integration can be isolated.
@interface PaneApp : NSApplication <CefAppProtocol>
@property(nonatomic, getter=isHandlingSendEvent) BOOL handlingSendEvent;
@end
@implementation PaneApp
- (void)sendEvent:(NSEvent *)evt {
  BOOL before = self.handlingSendEvent;
  self.handlingSendEvent = YES;
  @try {
    [super sendEvent:evt];
  } @finally {
    self.handlingSendEvent = before;
  }
}
@end

// One browser per process. Callback tables are static and outlive cef_shutdown.
// Only CEF's own host reference is retained and released in beforeClose.
static void inc(cef_base_ref_counted_t *self) {}
static int zero(cef_base_ref_counted_t *self) { return 0; }
static int one(cef_base_ref_counted_t *self) { return 1; }
#define LIFETIME(x)                                                            \
  do {                                                                         \
    x.base = (cef_base_ref_counted_t){sizeof(x), inc, zero, zero, one};        \
  } while (0)
static cef_client_t client;
static cef_life_span_handler_t life;
static cef_display_handler_t display;
static cef_browser_host_t *host;
// AppKit owns the child. A strong reference here would keep the view alive
// after removal and prevent CEF from sending on_before_close.
static __weak NSView *native;
static NSString *title = @"";
static BOOL closed, closing;
static void setstr(cef_string_t *d, NSString *s) {
  const char *u = s.UTF8String;
  cef_string_utf8_to_utf16(u, strlen(u), d);
}
static void after(cef_life_span_handler_t *_, cef_browser_t *b) {
  host = b->get_host(b);
  native = (__bridge NSView *)host->get_window_handle(host);
  if (closing)
    host->close_browser(host, 1);
}
static int detachPane(cef_life_span_handler_t *_, cef_browser_t *b) {
  // Suppress the default action, which would close the shared NSWindow.
  NSView *view = native;
  dispatch_async(dispatch_get_main_queue(), ^{
    [view removeFromSuperview];
  });
  return 1;
}
static void beforeClose(cef_life_span_handler_t *_, cef_browser_t *b) {
  closed = YES;
  native = nil;
  host->base.release(&host->base);
  host = NULL;
}
static void changed(cef_display_handler_t *_, cef_browser_t *b,
                    const cef_string_t *s) {
  title = s && s->str
      ? [[NSString alloc] initWithCharacters:(const unichar *)s->str length:s->length]
      : @"";
}
static cef_display_handler_t *dsp(cef_client_t *c) { return &display; }
static cef_life_span_handler_t *lifespan(cef_client_t *c) { return &life; }
static BOOL hits(NSView *root, NSPoint p, NSView *expected) {
  NSView *target = [root hitTest:p];
  return expected && target &&
         (target == expected || [target isDescendantOf:expected]);
}

// Pump both event loops until the expected callback or a monotonic deadline.
static BOOL awaitCondition(BOOL (^ready)(void)) {
  NSTimeInterval end = NSProcessInfo.processInfo.systemUptime + 10;
  while (!ready()) {
    if (NSProcessInfo.processInfo.systemUptime >= end)
      return NO;
    @autoreleasepool {
      cef_do_message_loop_work();
      [NSRunLoop.currentRunLoop
             runMode:NSDefaultRunLoopMode
          beforeDate:[NSDate dateWithTimeIntervalSinceNow:.005]];
    }
  }
  return YES;
}

static BOOL initialize(void) {
  if (!cef_api_hash(CEF_API_VERSION, 0))
    return NO;
  // Never forward CLI flags or open the system keychain for a local fixture.
  static char *argv[] = {"PaneLab", "--use-mock-keychain", "--no-first-run",
                         "--disable-component-update", "--disable-sync",
                         "--disable-background-networking", NULL};
  cef_main_args_t args = {sizeof(argv) / sizeof(argv[0]) - 1, argv};
  NSString *base = NSBundle.mainBundle.bundlePath;
  NSString *cache = [NSFileManager.defaultManager.currentDirectoryPath
      stringByAppendingPathComponent:@"isolated-profile"];
  cef_settings_t cfg = {0};
  cfg.size = sizeof(cfg);
  setstr(&cfg.framework_dir_path, [base stringByAppendingPathComponent:
      @"Contents/Frameworks/Chromium Embedded Framework.framework"]);
  setstr(&cfg.browser_subprocess_path, [base stringByAppendingPathComponent:
      @"Contents/Frameworks/PaneLab Helper.app/Contents/MacOS/PaneLab Helper"]);
  setstr(&cfg.main_bundle_path, base);
  setstr(&cfg.root_cache_path, cache);
  cfg.log_severity = LOGSEVERITY_WARNING;
  setstr(&cfg.log_file, [cache stringByAppendingPathComponent:@"probe.log"]);
  BOOL ok = cef_initialize(&args, &cfg, NULL, NULL);
  cef_string_clear(&cfg.framework_dir_path);
  cef_string_clear(&cfg.browser_subprocess_path);
  cef_string_clear(&cfg.main_bundle_path);
  cef_string_clear(&cfg.root_cache_path);
  cef_string_clear(&cfg.log_file);
  return ok;
}

static BOOL createChild(NSView *right) {
  LIFETIME(client);
  LIFETIME(life);
  LIFETIME(display);
  client.get_life_span_handler = lifespan;
  client.get_display_handler = dsp;
  life.on_after_created = after;
  life.on_before_close = beforeClose;
  life.do_close = detachPane;
  display.on_title_change = changed;
  cef_window_info_t wi = {0};
  wi.size = sizeof(wi);
  wi.parent_view = (__bridge void *)right;
  wi.bounds.width = NSWidth(right.bounds);
  wi.bounds.height = NSHeight(right.bounds);
  wi.runtime_style = CEF_RUNTIME_STYLE_ALLOY;
  cef_browser_settings_t bs = {0};
  bs.size = sizeof(bs);
  NSString *html =
      @"<!doctype html><body>Local page<script>"
      @"const stamp=crypto.getRandomValues(new Uint32Array(1))[0];"
      @"function report(){document.title='CEF_'+innerWidth+'_'+innerHeight+'_'+stamp}"
      @"window.onresize=report; report();</script></body>";
  NSData *data = [html dataUsingEncoding:NSUTF8StringEncoding];
  cef_string_t url = {0};
  setstr(&url, [@"data:text/html;base64," stringByAppendingString:
                   [data base64EncodedStringWithOptions:0]]);
  BOOL accepted = cef_browser_host_create_browser(&wi, &client, &url, &bs, NULL, NULL);
  cef_string_clear(&url);
  return accepted;
}

static BOOL check(BOOL ok, const char *name) {
  fprintf(stderr, "native-probe: %s %s\n", ok ? "PASS" : "FAIL", name);
  return ok;
}

static BOOL exercise(NSWindow *window, WKWebView *wk, NSView *right) {
  if (!check(awaitCondition(^BOOL {
        return host && [title hasPrefix:@"CEF_580_760_"] &&
               [wk.title isEqual:@"WK_OK"];
      }), "loaded local pages at 580x760"))
    return NO;
  NSString *stamp = [title componentsSeparatedByString:@"_"].lastObject;
  NSView *root = window.contentView;
  NSPoint left = NSMakePoint(330, 300), split = NSMakePoint(950, 300);
  BOOL good = check(!window.visible && native.window == window && wk.window == window &&
                    [native isDescendantOf:right] && [wk isDescendantOf:root] &&
                    host->get_runtime_style(host) == CEF_RUNTIME_STYLE_ALLOY,
                    "Alloy and WebKit share a hidden window");
  good &= check(hits(root, left, wk) && hits(root, split, native), "split hit testing");
  right.hidden = YES;
  good &= check([native isHiddenOrHasHiddenAncestor] && hits(root, split, wk),
                "hidden pane returns hits to WebKit");
  right.hidden = NO;
  [window setContentSize:NSMakeSize(1150, 690)];
  wk.frame = NSMakeRect(0, 0, 1150, 690);
  right.frame = NSMakeRect(700, 0, 450, 690);
  good &= check(awaitCondition(^BOOL {
    return [title hasPrefix:@"CEF_450_690_"];
  }), "resized Chromium viewport to 450x690");
  good &= check(stamp.length && [title isEqual:[@"CEF_450_690_" stringByAppendingString:stamp]],
                "document survived hide and resize");
  good &= check(![native isHiddenOrHasHiddenAncestor] && native.window == window &&
                hits(root, left, wk) && hits(root, split, native), "restored hit testing");
  return good;
}

int main(void) {
  @autoreleasepool {
    // Also bound a blocking framework call, including cef_shutdown itself.
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 50 * NSEC_PER_SEC),
                   dispatch_get_global_queue(QOS_CLASS_DEFAULT, 0), ^{
      fprintf(stderr, "native-probe: FAIL watchdog expired\n");
      _exit(124);
    });
    [PaneApp sharedApplication];
    [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
    [NSApp finishLaunching];
    if (!check(initialize(), "CEF initialization"))
      return 10;
    NSWindow *window = [[NSWindow alloc]
        initWithContentRect:NSMakeRect(0, 0, 1280, 760)
                  styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskResizable
                    backing:NSBackingStoreBuffered defer:NO];
    window.releasedWhenClosed = NO;
    WKWebViewConfiguration *config = [WKWebViewConfiguration new];
    config.websiteDataStore = WKWebsiteDataStore.nonPersistentDataStore;
    WKWebView *wk = [[WKWebView alloc] initWithFrame:window.contentView.bounds
                                       configuration:config];
    NSView *right = [[NSView alloc] initWithFrame:NSMakeRect(700, 0, 580, 760)];
    right.wantsLayer = YES;
    [window.contentView addSubview:wk];
    [window.contentView addSubview:right];
    [wk loadHTMLString:@"<title>WK_OK</title><div>Chat fixture</div>" baseURL:nil];
    BOOL accepted, good;
    // Drain temporary AppKit references from hit testing before waiting for
    // Chromium to destroy its view and deliver on_before_close.
    @autoreleasepool {
      accepted = check(createChild(right), "create child");
      good = accepted && exercise(window, wk, right);
      closing = YES;
      if (host)
        host->close_browser(host, 1);
    }
    if (accepted) {
      // Never call cef_shutdown if creation or shutdown is still pending.
      if (!check(awaitCondition(^BOOL { return closed; }), "on_before_close"))
        _exit(13);
      // A cached title alone cannot prove that WebKit still processes work.
      [wk loadHTMLString:@"<title>WK_AFTER_CLOSE</title>" baseURL:nil];
      BOOL responsive = awaitCondition(^BOOL {
        return [wk.title isEqual:@"WK_AFTER_CLOSE"];
      });
      good &= check(responsive && wk.window == window &&
                    hits(window.contentView, NSMakePoint(330, 300), wk),
                    "WebKit loads a second page after child close");
    }
    [wk stopLoading];
    [wk removeFromSuperview];
    [window close];
    cef_shutdown();
    fprintf(stderr, "native-probe: shutdown complete, %s\n", good ? "PASS" : "FAIL");
    return good ? 0 : 14;
  }
}
