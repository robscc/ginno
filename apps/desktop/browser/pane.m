#import "ControlOverlay.h"
#include "include/capi/cef_app_capi.h"
#include "include/capi/cef_browser_capi.h"
#include "include/capi/cef_client_capi.h"
#include "include/capi/cef_context_menu_handler_capi.h"
#include "include/capi/cef_dialog_handler_capi.h"
#include "include/capi/cef_display_handler_capi.h"
#include "include/capi/cef_download_handler_capi.h"
#include "include/capi/cef_life_span_handler_capi.h"
#include "include/capi/cef_load_handler_capi.h"
#include "include/capi/cef_request_context_capi.h"
#include "include/capi/cef_request_handler_capi.h"
#include "include/capi/cef_values_capi.h"
#include "include/cef_api_hash.h"
#import "include/cef_application_mac.h"
#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>
#include <fcntl.h>
#import <objc/runtime.h>

// Preserve Tao's original event dispatch and expose CEF's nesting state.
static BOOL inEvent;
static void (*previousSend)(id, SEL, NSEvent *);
static void browserSend(id self, SEL cmd, NSEvent *event) {
  BOOL saved = inEvent;
  inEvent = YES;
  @try {
    previousSend(self, cmd, event);
  } @finally {
    inEvent = saved;
  }
}
static BOOL handling(id self, SEL cmd) { return inEvent; }
static void setHandling(id self, SEL cmd, BOOL value) { inEvent = value; }
static void supportTao(void) {
  if (class_addMethod(NSApp.class, @selector(isHandlingSendEvent),
                      (IMP)handling, "B@:")) {
    Method m = class_getInstanceMethod(NSApp.class, @selector(sendEvent:));
    previousSend = (void *)method_getImplementation(m);
    class_replaceMethod(NSApp.class, @selector(sendEvent:), (IMP)browserSend,
                        method_getTypeEncoding(m));
  }
  class_addMethod(NSApp.class, @selector(setHandlingSendEvent:),
                  (IMP)setHandling, "v@:B");
}

// Process-lifetime callbacks for this one browser.
static void inc(cef_base_ref_counted_t *self) {}
static int zero(cef_base_ref_counted_t *self) { return 0; }
static int one(cef_base_ref_counted_t *self) { return 1; }
#define LIFETIME(x)                                                            \
  do {                                                                         \
    x.base = (cef_base_ref_counted_t){sizeof(x), inc, zero, zero, one};        \
  } while (0)

// Limit the total number of open pages across all chats.
#define CAP 12
typedef struct {
  cef_client_t client;
  cef_life_span_handler_t life;
  cef_display_handler_t display;
  cef_load_handler_t load;
  cef_dev_tools_message_observer_t observer;
  cef_registration_t *registration;
  cef_browser_host_t *host;
  NSView *__strong container;
  ControlOverlay *__strong overlay;
  __weak NSView *view;
  NSString *__strong title, *__strong sid, *__strong url;
  NSInteger tid, epoch, controlEpoch;
  NSString *__strong controlRequest, *__strong pendingReturn;
  NSTimeInterval returnDeadline;
  BOOL opening, closing, agent, failed, allowBackground, sharedStorage, preview;
} Pane;
static Pane pages[CAP];
static __weak WKWebView *web;
static NSTimer *pump;
static BOOL closing, smoke;
static double heartbeat;
// Distinguish the originally exposed page from a replacement while a caller
// is waiting for the page to finish loading or the window to regain focus.
static NSInteger visibleGeneration;
static int active = -1;
static uint32_t lastSeq;
static NSInteger generation;
static NSString *startURL;
// All tabs live in the main WK window. Receive only the two supported locales,
// never a user-supplied HTTP header or CEF preference name.
static NSString *webLanguages;
#ifdef GINNO_CEF_LAB
static NSString *fixtureOrigin;
#endif
static cef_request_handler_t requestHandler;
static cef_download_handler_t downloadHandler;
static cef_dialog_handler_t dialogs;
static cef_context_menu_handler_t menu;
#define OWNER(field, ptr) ((Pane *)((char *)ptr - offsetof(Pane, field)))
static void setstr(cef_string_t *d, NSString *s) {
  const char *u = s.UTF8String;
  cef_string_utf8_to_utf16(u, strlen(u), d);
}
static NSString *string(const cef_string_t *s) {
  return s && s->str
             ? [[NSString alloc] initWithCharacters:s->str length:s->length]
             : @"";
}
static void hold(Pane *p) {
  p->agent = NO;
  p->controlEpoch = 0;
  p->controlRequest = nil;
  p->allowBackground = NO;
  p->epoch = ++generation;
  if (p->overlay) {
    [p->overlay removeFromSuperview];
    p->overlay = nil;
    if (smoke)
      fprintf(stderr, "cef-lab: mask off\n");
  }
}
static void hideAll(void) {
  if (active >= 0) {
    Pane *p = &pages[active];
    visibleGeneration++;
    p->pendingReturn = nil;
    hold(p);
    p->container.hidden = YES;
  }
  active = -1;
}
static Pane *lookup(NSString *sid, NSInteger tid) {
  for (int i = 0; i < CAP; i++)
    if (pages[i].tid == tid && [pages[i].sid isEqual:sid] && !pages[i].closing)
      return &pages[i];
  return NULL;
}
static BOOL allowed(NSString *url) {
  if (!url.length || url.length > 4096 || [url containsString:@"\\"] ||
      [url rangeOfCharacterFromSet:NSCharacterSet.controlCharacterSet]
              .location != NSNotFound)
    return NO;
  if ([url isEqual:startURL])
    return YES;
  NSURLComponents *c = [NSURLComponents componentsWithString:url];
  if (!c.host.length || c.user || c.password)
    return NO;
#ifdef GINNO_CEF_LAB
  if (getenv("LAB_HANDOFF"))
    return [url isEqual:startURL];
  if ([url hasPrefix:[fixtureOrigin stringByAppendingString:@"/"]])
    return YES;
  if (smoke)
    return getenv("LAB_HTTPS") && [url isEqual:@"https://example.com/"];
#endif
  return [c.scheme.lowercaseString isEqual:@"https"];
}
// Check renderer and redirect navigations as well as address-bar requests.
static int beforeBrowse(cef_request_handler_t *h, cef_browser_t *b,
                        cef_frame_t *frame, cef_request_t *request, int gesture,
                        int redirect) {
  cef_string_userfree_t raw = request->get_url(request);
  NSString *url = string(raw);
  cef_string_userfree_free(raw);
  return !allowed(url) &&
         !(!frame->is_main(frame) && [url isEqual:@"about:blank"]);
}
static int noPopup(cef_life_span_handler_t *h, cef_browser_t *b, cef_frame_t *f,
                   int popup, const cef_string_t *url,
                   const cef_string_t *target,
                   cef_window_open_disposition_t disposition, int gesture,
                   const cef_popup_features_t *pf, cef_window_info_t *wi,
                   cef_client_t **c, cef_browser_settings_t *bs,
                   cef_dictionary_value_t **extra, int *nojs) {
  return 1;
}
static int noTab(cef_request_handler_t *h, cef_browser_t *b, cef_frame_t *f,
                 const cef_string_t *url, cef_window_open_disposition_t target,
                 int gesture) {
  return 1;
}
static int noDownload(cef_download_handler_t *h, cef_browser_t *b,
                      const cef_string_t *url, const cef_string_t *method) {
  return 0;
}
static int noFile(cef_dialog_handler_t *h, cef_browser_t *b,
                  cef_file_dialog_mode_t mode, const cef_string_t *title,
                  const cef_string_t *path, cef_string_list_t filters,
                  cef_string_list_t ext, cef_string_list_t desc,
                  cef_file_dialog_callback_t *cb) {
  cb->cancel(cb);
  return 1;
}
static void noMenu(cef_context_menu_handler_t *h, cef_browser_t *b,
                   cef_frame_t *f, cef_context_menu_params_t *params,
                   cef_menu_model_t *model) {
  model->clear(model);
}
static cef_request_handler_t *requests(cef_client_t *c) {
  return &requestHandler;
}
static cef_dialog_handler_t *dialog(cef_client_t *c) { return &dialogs; }
static cef_download_handler_t *downloads(cef_client_t *c) {
  return &downloadHandler;
}
static cef_context_menu_handler_t *menus(cef_client_t *c) { return &menu; }
static cef_display_handler_t *display(cef_client_t *c) {
  return &((Pane *)c)->display;
}
static cef_load_handler_t *load(cef_client_t *c) { return &((Pane *)c)->load; }
static cef_life_span_handler_t *life(cef_client_t *c) {
  return &((Pane *)c)->life;
}
// A user-approved continuous handoff spans navigation in this one tab.
// Even then, the new document never accepts a reference from the old one.
static void documentChanged(Pane *p) {
  if (p->agent && p->controlRequest && active == p - pages)
    p->epoch = ++generation;
  else
    hold(p);
}
static void loadedURL(cef_display_handler_t *h, cef_browser_t *b,
                      cef_frame_t *f, const cef_string_t *url) {
  if (!f->is_main(f))
    return;
  Pane *p = OWNER(display, h);
  NSString *value = string(url);
  if (!allowed(value))
    hold(p);
  else if (![p->url isEqual:value])
    documentChanged(p);
  p->url = value;
}
static void changed(cef_display_handler_t *h, cef_browser_t *b,
                    const cef_string_t *s) {
  NSString *text = string(s);
  OWNER(display, h)->title =
      text.length > 512 ? [text substringToIndex:512] : text;
}
static void loadStart(cef_load_handler_t *h, cef_browser_t *b, cef_frame_t *f,
                      cef_transition_type_t type) {
  if (!f->is_main(f))
    return;
  Pane *p = OWNER(load, h);
  documentChanged(p);
  p->failed = NO;
  p->title = nil;
}
static void loadError(cef_load_handler_t *h, cef_browser_t *b, cef_frame_t *f,
                      cef_errorcode_t code, const cef_string_t *msg,
                      const cef_string_t *url) {
  if (code == ERR_ABORTED || !f->is_main(f))
    return;
  Pane *p = OWNER(load, h);
  hold(p);
  p->failed = YES;
}
// Use Chromium's live preferences on the CEF UI thread. A fixed
// cs.accept_language_list pins the HTTP header at context creation even when
// navigator.language subsequently changes. Do not rebuild the login context.
static BOOL setLanguagePref(cef_preference_manager_t *prefs, NSString *name) {
  cef_string_t key = {0}, languages = {0}, error = {0};
  setstr(&key, name);
  setstr(&languages, webLanguages);
  BOOL ok = NO;
  if (prefs->can_set_preference(prefs, &key)) {
    cef_value_t *value = cef_value_create();
    if (value && value->set_string(value, &languages)) {
      // The C API unwraps the supplied value reference when setting the pref.
      ok = prefs->set_preference(prefs, &key, value, &error);
    } else if (value) {
      value->base.release(&value->base);
    }
  }
  cef_string_clear(&error);
  cef_string_clear(&languages);
  cef_string_clear(&key);
  return ok;
}

static void updateLanguages(Pane *p) {
  cef_request_context_t *context = p->host->get_request_context(p->host);
  if (!context)
    return;
  BOOL selected = setLanguagePref(&context->base, @"intl.selected_languages");
  BOOL accepted = setLanguagePref(&context->base, @"intl.accept_languages");
  if (!selected || !accepted)
    fprintf(stderr, "browser: language preferences selected=%d accepted=%d\n",
            selected, accepted);
  context->base.base.release(&context->base.base);
}

static void after(cef_life_span_handler_t *h, cef_browser_t *b) {
  Pane *p = OWNER(life, h);
  p->opening = NO;
  p->host = b->get_host(b);
  p->view = (__bridge NSView *)p->host->get_window_handle(p->host);
  if (closing || p->closing)
    p->host->close_browser(p->host, 1);
  else
    // CEF fires on_after_created before the initial or restored navigation.
    updateLanguages(p);
}
static int detach(cef_life_span_handler_t *h, cef_browser_t *b) {
  Pane *p = OWNER(life, h);
  p->closing = YES;
  hold(p);
  if (active == p - pages)
    hideAll();
  NSView *view = p->view;
  dispatch_async(dispatch_get_main_queue(), ^{
    [view removeFromSuperview];
  });
  return 1;
}
static void beforeClose(cef_life_span_handler_t *h, cef_browser_t *b) {
  Pane *p = OWNER(life, h);
  if (active == p - pages)
    hideAll();
  if (p->registration) {
    p->registration->base.release(&p->registration->base);
    p->registration = NULL;
  }
  p->host->base.release(&p->host->base);
  p->host = NULL;
  [p->container removeFromSuperview];
  p->container = nil;
  p->sid = nil;
  p->pendingReturn = nil;
  p->url = nil;
  p->title = nil;
  if (smoke)
    fprintf(stderr, "cef-lab: before_close\n");
}
static void closePage(Pane *p) {
  if (p->closing)
    return;
  if (active == p - pages)
    hideAll();
  p->closing = YES;
  if (p->host)
    p->host->close_browser(p->host, 1);
}
int ginno_cef_start(const char *dir, int headless) {
  if (!NSApp)
    return 0;
#ifdef GINNO_CEF_LAB
  const char *inherited = getenv("LAB_FD");
  if (!inherited || fcntl(atoi(inherited), F_SETFD, FD_CLOEXEC) == -1)
    return 0;
  smoke = headless;
  fixtureOrigin = [NSString stringWithUTF8String:getenv("LAB_FIXTURE")];
  startURL = getenv("LAB_BACKGROUND") ? @"about:blank"
                                       : [fixtureOrigin stringByAppendingString:@"/start"];
#else
  startURL = @"about:blank";
#endif
  NSEventMask inputs = NSEventMaskLeftMouseDown | NSEventMaskRightMouseDown |
                       NSEventMaskOtherMouseDown | NSEventMaskKeyDown |
                       NSEventMaskScrollWheel;
  [NSEvent
      addLocalMonitorForEventsMatchingMask:inputs
                                   handler:^NSEvent *(NSEvent *event) {
                                     if (active < 0 || !event.window ||
                                         event.window != web.window)
                                       return event;
                                     Pane *p = &pages[active];
                                     if (!p->agent)
                                       return event;
                                     NSPoint point = [p->container
                                         convertPoint:event.locationInWindow
                                             fromView:nil];
                                     // Let the native button consume mouseDown.
                                     // Removing the overlay here would send
                                     // that same click through to a site
                                     // underneath the button.
                                     if (event.type ==
                                             NSEventTypeLeftMouseDown &&
                                         [p->overlay hitTest:point])
                                       return event;
                                     NSResponder *responder =
                                         event.window.firstResponder;
                                     BOOL inside =
                                         event.type == NSEventTypeKeyDown
                                             ? [responder
                                                   isKindOfClass:NSView
                                                                     .class] &&
                                                   [(NSView *)responder
                                                       isDescendantOf:p->
                                                                      container]
                                             : NSPointInRect(
                                                   point, p->container.bounds);
                                     if (inside)
                                       hold(p);
                                     return event;
                                   }];
  LIFETIME(requestHandler);
  requestHandler.on_before_browse = beforeBrowse;
  requestHandler.on_open_urlfrom_tab = noTab;
  LIFETIME(downloadHandler);
  downloadHandler.can_download = noDownload;
  LIFETIME(dialogs);
  dialogs.on_file_dialog = noFile;
  LIFETIME(menu);
  menu.on_before_context_menu = noMenu;
  [NSNotificationCenter.defaultCenter
      addObserverForName:NSApplicationDidResignActiveNotification
                  object:NSApp
                   queue:nil
              usingBlock:^(NSNotification *note) {
                if (!smoke && active >= 0 && pages[active].agent &&
                    !pages[active].allowBackground)
                  hold(&pages[active]);
              }];
  supportTao();
  if (!cef_api_hash(CEF_API_VERSION, 0))
    return 0;
  // Ephemeral local test pages only. Ad-hoc builds must not request access
  // to the user's keychain on startup. Never reuse this test switch for logins.
#ifdef GINNO_CEF_LAB
  static char *argsv[] = {
    "PaneLab",
    "--use-mock-keychain",
#else
  static char *argsv[]={"Ginno",
#endif
    "--disable-background-networking",
    "--disable-component-update",
    "--no-first-run",
    "--disable-sync",
    NULL
  };
  cef_main_args_t args = {sizeof(argsv) / sizeof(argsv[0]) - 1, argsv};
  NSString *cache = [NSString stringWithUTF8String:dir];
  cef_settings_t cfg = {0};
  cfg.size = sizeof(cfg);
  // The host drives cef_do_message_loop_work from its own main-thread timer.
  cfg.external_message_pump = 0;
  NSString *base = NSBundle.mainBundle.bundlePath;
  setstr(
      &cfg.framework_dir_path,
      [base stringByAppendingPathComponent:
                @"Contents/Frameworks/Chromium Embedded Framework.framework"]);
#ifdef GINNO_CEF_LAB
  NSString *helper = @"PaneLab Helper";
#else
  NSString *helper = @"Ginno Helper";
#endif
  setstr(
      &cfg.browser_subprocess_path,
      [base stringByAppendingPathComponent:
                [NSString stringWithFormat:
                              @"Contents/Frameworks/%@.app/Contents/MacOS/%@",
                              helper, helper]]);
  setstr(&cfg.main_bundle_path, base);
  // In-memory request contexts, with a dedicated root for subprocess state.
  setstr(&cfg.root_cache_path, cache);
  cfg.log_severity = LOGSEVERITY_WARNING;
  setstr(&cfg.log_file, [cache stringByAppendingPathComponent:@"probe.log"]);
  if (!cef_initialize(&args, &cfg, NULL, NULL))
    return 0;
  cef_string_clear(&cfg.framework_dir_path);
  cef_string_clear(&cfg.browser_subprocess_path);
  cef_string_clear(&cfg.main_bundle_path);
  cef_string_clear(&cfg.root_cache_path);
  cef_string_clear(&cfg.log_file);

  pump = [NSTimer
      timerWithTimeInterval:0.012
                    repeats:YES
                      block:^(NSTimer *t) {
                        @autoreleasepool {
                          cef_do_message_loop_work();
                          if (active >= 0 &&
                              (NSProcessInfo.processInfo.systemUptime -
                                       heartbeat >
                                   1.8 ||
                               !web.window || (!smoke && !web.window.visible)))
                            hideAll();
                        }
                      }];
  [NSRunLoop.mainRunLoop addTimer:pump forMode:NSRunLoopCommonModes];
  return 1;
}

// The socket is inherited from the isolated Python process. WebView IPC never
// accepts DevTools messages, file paths or JavaScript from the UI.
extern void ginno_cef_reply(int id, int ok, const void *data, size_t len);
static void onReply(cef_dev_tools_message_observer_t *o, cef_browser_t *b,
                    int mid, int success, const void *result, size_t len) {
  ginno_cef_reply(mid, success, result, len);
}
static Pane *openPage(NSString *sid, int tid, WKWebView *wk, NSRect frame,
                      BOOL share, NSString *initialURL) {
  Pane *p = NULL;
  cef_request_context_t *context = NULL;
  for (int i = 0; i < CAP; i++) {
    if (!pages[i].sid && !p)
      p = &pages[i];
    if (share && pages[i].sharedStorage && [pages[i].sid isEqual:sid] &&
        pages[i].host && !pages[i].closing && !context)
      context = pages[i].host->get_request_context(pages[i].host);
  }
  if (!p) {
    if (context)
      context->base.base.release(&context->base.base);
    return NULL;
  }
  if (!context) {
    cef_request_context_settings_t cs = {0};
    cs.size = sizeof(cs);
    context = cef_request_context_create_context(&cs, NULL);
  }
  if (!context)
    return NULL;
  p->sid = sid;
  p->sharedStorage = share;
  p->tid = tid;
  p->closing = NO;
  p->failed = NO;
  hold(p);
  p->container = [[NSView alloc] initWithFrame:frame];
  p->container.wantsLayer = YES;
  [wk.superview addSubview:p->container positioned:NSWindowAbove relativeTo:wk];
  LIFETIME(p->client);
  LIFETIME(p->life);
  LIFETIME(p->display);
  LIFETIME(p->load);
  LIFETIME(p->observer);
  p->client.get_life_span_handler = life;
  p->client.get_display_handler = display;
  p->client.get_load_handler = load;
  p->client.get_request_handler = requests;
  p->client.get_download_handler = downloads;
  p->client.get_dialog_handler = dialog;
  p->client.get_context_menu_handler = menus;
  p->life.on_after_created = after;
  p->life.on_before_close = beforeClose;
  p->life.do_close = detach;
  p->life.on_before_popup = noPopup;
  p->display.on_title_change = changed;
  p->display.on_address_change = loadedURL;
  p->load.on_load_start = loadStart;
  p->load.on_load_error = loadError;
  p->observer.on_dev_tools_method_result = onReply;
  cef_window_info_t wi = {0};
  wi.size = sizeof(wi);
  wi.parent_view = (__bridge void *)p->container;
  wi.bounds.width = frame.size.width;
  wi.bounds.height = frame.size.height;
  wi.runtime_style = CEF_RUNTIME_STYLE_ALLOY;
  cef_browser_settings_t bs = {0};
  bs.size = sizeof(bs);
  cef_string_t url = {0};
  // The first load uses the saved location directly. Never navigate an
  // existing page on a layout heartbeat, or replay a previous form POST.
  setstr(&url, allowed(initialURL) ? initialURL : startURL);
  p->opening = cef_browser_host_create_browser(&wi, &p->client, &url, &bs, NULL,
                                               context);
  // The CEF C-to-C++ wrapper takes the context reference above.
  cef_string_clear(&url);
  if (!p->opening) {
    [p->container removeFromSuperview];
    p->container = nil;
    p->sid = nil;
    return NULL;
  }
  return p;
}
static BOOL hits(NSView *root, NSPoint pt, NSView *expected) {
  NSView *v = [root hitTest:pt];
  return expected && v && (v == expected || [v isDescendantOf:expected]);
}
static NSDictionary *info(Pane *p) {
  cef_browser_t *b = p->host ? p->host->get_browser(p->host) : NULL;
  BOOL back = b && b->can_go_back(b), forward = b && b->can_go_forward(b),
       loading = !b || b->is_loading(b);
  if (b)
    b->base.release(&b->base);
  NSString *url = p->url ?: @"";
  return @{
    @"id" : @(p->tid),
    @"title" : p->title ?: @"",
    @"url" : url,
    @"back" : @(back),
    @"forward" : @(forward),
    @"loading" : @(loading),
    @"failed" : @(p->failed),
    @"epoch" : @(p->epoch),
    @"agent" : @(p->agent),
    // In Objective-C `&&` has type int. Boxing it directly emits JSON 1/0,
    // while the runtime deliberately requires a real boolean for this grant.
    @"continuous" : (p->agent && p->controlRequest != nil) ? @YES : @NO,
#ifdef GINNO_CEF_LAB
    @"home" : ([url isEqual:startURL] || [url hasPrefix:[fixtureOrigin stringByAppendingString:@"/"]]) ? @YES : @NO
#else
    @"home" : @([url isEqual:startURL])
#endif
  };
}
static NSDictionary *view(WKWebView *wk, NSString *sid, int tid, int op,
                          const double *r, NSString *url, uint64_t expected,
                          NSDictionary *indicator, BOOL share) {
  if (!pump || closing || !wk.window || !wk.superview)
    return nil;
  web = wk;
  Pane *p = lookup(sid, tid);
  if (op == 1) {
    if (p && active == p - pages) {
      hideAll();
      if (smoke) {
        NSView *root = wk.window.contentView;
        NSPoint pt =
            [p->container convertPoint:NSMakePoint(NSMidX(p->container.bounds),
                                                   NSMidY(p->container.bounds))
                                toView:root.superview];
        if (!p->container.hidden || !hits(root, pt, wk))
          return nil;
        fprintf(stderr, "cef-lab: hidden=ok\n");
      }
    }
    return @{};
  }
  if (op == 2) {
    if (p)
      closePage(p);
    return @{};
  }
  // Cross-chat previews belong to the original session but are user-only.
  BOOL preview = op == 11;
  if (op != 0 && !preview) {
    if (!p || active != p - pages || !p->host || p->container.hidden)
      return nil;
    if (op == 3) {
      if (expected && expected != (uint64_t)p->controlEpoch && expected != (uint64_t)p->epoch)
        return nil;
      [p->overlay takeControl];
      return info(p);
    }
    if (op == 4) {
      if (p->preview || !allowed(p->url) || p->failed || p->agent ||
          p->epoch != (NSInteger)expected || [info(p)[@"loading"] boolValue])
        return nil;
      if (!indicator)
        return nil;
      hold(p);
      NSInteger lease = p->epoch;
      p->controlEpoch = lease;
      // Only the explicit Give gesture can consume a suspended login. While
      // the user had the page, redirects carried no active browser authority.
      if ([indicator[@"request"] isKindOfClass:NSString.class])
        p->controlRequest = indicator[@"request"];
      else if (p->pendingReturn && NSProcessInfo.processInfo.systemUptime < p->returnDeadline)
        p->controlRequest = p->pendingReturn;
      p->pendingReturn = nil;
      p->overlay = [[ControlOverlay alloc]
          initWithFrame:p->container.bounds
              indicator:indicator
                   take:^{
                     if (active == p - pages && p->agent && p->controlEpoch == lease)
                       hold(p);
                   }];
      [p->container addSubview:p->overlay
                    positioned:NSWindowAbove
                    relativeTo:nil];
      [p->overlay setNeedsLayout:YES];
      if (![p->overlay verifyInWindow]) {
        hold(p);
        return nil;
      }
      p->allowBackground = [indicator[@"background"] boolValue];
      p->agent = YES;
      if (smoke)
        fprintf(stderr, "cef-lab: mask on button-hit=1\n");
      return info(p);
    }
    if (op == 9)
      url = startURL;
    if ((op == 5 || op == 9) && !allowed(url))
      return nil;
    hold(p);
    cef_browser_t *b = p->host->get_browser(p->host);
    if (!b)
      return nil;
    if (op == 5 || op == 9) {
      cef_frame_t *f = b->get_main_frame(b);
      if (f) {
        cef_string_t next = {0};
        setstr(&next, url);
        f->load_url(f, &next);
        cef_string_clear(&next);
        f->base.release(&f->base);
      }
    }
    if (op == 6 && b->can_go_back(b))
      b->go_back(b);
    if (op == 7 && b->can_go_forward(b))
      b->go_forward(b);
    if (op == 8)
      b->reload(b);
    if (op == 10)
      b->stop_load(b);
    b->base.release(&b->base);
    return info(p);
  }
  if (!r || (!smoke && !wk.window.visible)) {
    hideAll();
    return @{};
  }
  CGFloat scale = NSWidth(wk.bounds) / r[4],
          fromBottom = (r[5] - r[1] - r[3]) * scale;
  CGFloat y = wk.flipped ? NSMaxY(wk.bounds) - fromBottom - r[3] * scale
                         : NSMinY(wk.bounds) + fromBottom;
  NSRect box = NSMakeRect(r[0] * scale, y, r[2] * scale, r[3] * scale);
  if (!NSContainsRect(wk.bounds, box)) {
    hideAll();
    return nil;
  }
  NSRect frame = [wk convertRect:box toView:wk.superview];
  if (!p || active != p - pages || p->preview != preview)
    hideAll();
  if (!p)
    p = openPage(sid, tid, wk, frame, share, url);
  if (!p)
    return nil;
  p->preview = preview;
  active = p - pages;
  heartbeat = NSProcessInfo.processInfo.systemUptime;
  if (!NSEqualRects(frame, p->container.frame))
    p->container.frame = frame;
  p->container.hidden = NO;
  if (p->host) {
    NSView *root = wk.window.contentView;
    // Even the minimum-height panel must have a clear area for page hits.
    NSPoint pt = [p->container
        convertPoint:NSMakePoint(NSMidX(p->container.bounds),
                                 NSHeight(box) < 120
                                     ? NSHeight(box) - 8
                                     : NSMidY(p->container.bounds))
              toView:root.superview];
    if (!p->view || p->view.window != wk.window ||
        ![p->view isDescendantOf:p->container] ||
        p->host->get_runtime_style(p->host) != CEF_RUNTIME_STYLE_ALLOY ||
        !hits(root, pt, p->view) ||
        (p->agent && ![p->overlay verifyInWindow])) {
      hideAll();
      return nil;
    }
#ifdef GINNO_CEF_LAB
    if (smoke && getenv("LAB_HTTPS") &&
        [p->url isEqual:@"https://example.com/"] &&
        [p->title isEqual:@"Example Domain"] && !p->failed)
      fprintf(stderr, "cef-lab: verified public HTTPS title\n");
    if (smoke && [p->title hasPrefix:@"CEF_"])
      fprintf(stderr,
              "cef-lab: same-window=1 hit=1 tab=%d rect=%.0fx%.0f state=%s\n",
              tid, box.size.width, box.size.height, p->title.UTF8String);
  }
  if (getenv("LAB_HANDOFF") && [p->title hasPrefix:@"Postcard-"] && !smoke) {
    static BOOL ready = NO;
    if (!ready) {
      ready = YES;
      fprintf(stderr, "handoff: visible=%d native-ready=1 waiting-for-user\n",
              wk.window.visible);
    }
  }
#else
  }
#endif
  return info(p);
}
int ginno_cef_view(void *raw, uint32_t seq, int op, int tid, const char *sid,
                   const double *r, const char *url, uint64_t expected,
                   int share, int chinese, const char *skin, char *buf, size_t cap) {
  @autoreleasepool {
    if (seq <= lastSeq)
      return -1;
    lastSeq = seq;
    NSString *languages = chinese ? @"zh-CN,zh,en-US,en" : @"en-US,en";
    if (![webLanguages isEqual:languages]) {
      webLanguages = languages;
      for (int i = 0; i < CAP; ++i) {
        Pane *p = &pages[i];
        if (p->host && !p->closing)
          updateLanguages(p);
      }
    }
    NSDictionary *indicator =
        skin ? [NSJSONSerialization
                   JSONObjectWithData:[NSData dataWithBytes:skin
                                                     length:strlen(skin)]
                              options:0
                                error:nil]
             : nil;
    NSDictionary *value =
        view((__bridge WKWebView *)raw, [NSString stringWithUTF8String:sid],
             tid, op, r, [NSString stringWithUTF8String:url], expected,
             indicator, share != 0);
    if (!value)
      return 0;
    NSData *json = [NSJSONSerialization dataWithJSONObject:value
                                                   options:0
                                                     error:nil];
    if (!json || json.length >= cap)
      return 0;
    memcpy(buf, json.bytes, json.length);
    buf[json.length] = 0;
    return 1;
  }
}
// Normal headless regressions simulate a foreground application. The dedicated
// background scenario uses the real non-activating lab application's focus.
static BOOL browserAppActive(void) {
#ifdef GINNO_CEF_LAB
  if (smoke && !getenv("LAB_BACKGROUND"))
    return YES;
#endif
  return NSApp.active;
}

static BOOL browserWindowVisible(void) {
  return web.window && (smoke || (web.window.visible && !web.window.miniaturized && !NSApp.hidden));
}

// Return only readiness codes and an opaque generation, never another chat's
// tab id, URL or title. window visibility and fresh layout remain mandatory.
static NSString *tryAcquire(Pane *p, NSDictionary *msg, NSDictionary *claim) {
  if (closing || !pump)
    return @"disconnected";
  if (p && p->preview)
    return @"pane_hidden";
  if (msg[@"viewGeneration"] &&
      [msg[@"viewGeneration"] integerValue] != visibleGeneration)
    return @"changed";
  if (web.window && !browserWindowVisible())
    return @"window_hidden";
  if (!p || p->closing || ![p->sid isEqual:msg[@"sid"]] || !p->container ||
      p->container.hidden || !browserWindowVisible())
    return @"pane_hidden";
  if (msg[@"tid"] && p->tid != [msg[@"tid"] integerValue])
    return @"changed";
  if (NSProcessInfo.processInfo.systemUptime - heartbeat > 1.8)
    return @"stale_layout";
  if (p->failed)
    return @"load_failed";
  if (!p->host || !p->url.length || [info(p)[@"loading"] boolValue])
    return @"loading";
  if (![claim isKindOfClass:NSDictionary.class] ||
      ![claim[@"request"] isKindOfClass:NSString.class] ||
      [claim[@"request"] length] != 32 || [claim[@"accent"] count] != 3)
    return @"changed";
  // Continuing control and starting control have distinct consent requirements.
  // Only the private runtime bridge can attest to the per-chat auto grant.
  BOOL permitted = p->agent ? p->allowBackground : [msg[@"backgroundStart"] boolValue];
  if (!browserAppActive() && (!permitted || ![msg[@"background"] boolValue] ||
                              ![claim[@"background"] boolValue]))
    return @"foreground_required";
  if (p->agent)
    return @"owned";
  if (p->pendingReturn && NSProcessInfo.processInfo.systemUptime < p->returnDeadline)
    return @"handoff";
  return view(web, p->sid, (int)p->tid, 4, NULL, nil, p->epoch, claim, NO)
             ? @"acquired" : @"changed";
}

// Recheck the currently visible document just before sending every event.
void ginno_cef_rpc(int mid, const char *raw) {
  @autoreleasepool {
    NSData *bytes = [NSData dataWithBytes:raw length:strlen(raw)];
    NSDictionary *msg = [NSJSONSerialization JSONObjectWithData:bytes
                                                        options:0
                                                          error:nil];
    Pane *p = active >= 0 ? &pages[active] : NULL;
    // A pre-authorized local turn may request the indicator through the
    // inherited channel. No CDP command or UI layout can perform this step.
    NSDictionary *claim = msg[@"acquire"];
    if (claim && !msg[@"method"] && !msg[@"confirm"]) {
      NSString *state = tryAcquire(p, msg, claim);
      id result = state;
      BOOL retry = [@[@"foreground_required", @"loading", @"pane_hidden",
                      @"window_hidden", @"stale_layout"] containsObject:state];
      if (retry && msg[@"readiness"]) {
        NSMutableDictionary *wait = [@{@"state" : state} mutableCopy];
        if (p && [p->sid isEqual:msg[@"sid"]])
          wait[@"viewGeneration"] = @(visibleGeneration);
        result = wait;
      } else if (retry) {
        result = @"opening"; // Legacy runtime only understands string replies.
      }
      NSData *data = [NSJSONSerialization dataWithJSONObject:result
                                                     options:NSJSONWritingFragmentsAllowed
                                                       error:nil];
      ginno_cef_reply(mid, 1, data.bytes, data.length);
      return;
    }
    if (!p || p->preview || p->closing || closing || !p->host || p->container.hidden ||
        !browserWindowVisible() || ![p->sid isEqual:msg[@"sid"]]) {
      ginno_cef_reply(mid, 0, NULL, 0);
      return;
    }
    // A cancelled/timed-out wait must not affect a newer explicit handoff.
    if (msg[@"discardReturn"]) {
      if (p->tid == [msg[@"tid"] integerValue]) {
        if ([p->pendingReturn isEqual:msg[@"discardReturn"]])
          p->pendingReturn = nil;
        if ([p->controlRequest isEqual:msg[@"discardReturn"]])
          hold(p);
      }
      ginno_cef_reply(mid, 1, "{}", 2);
      return;
    }
    // A navigation can return only an acknowledgement for the exact expected
    // destination. Redirects, title and contents require fresh authorization.
    if (msg[@"confirm"]) {
      BOOL same = p->tid == [msg[@"tid"] integerValue] &&
                  p->epoch != [msg[@"epoch"] integerValue] && !p->failed &&
                  [p->url isEqual:msg[@"confirm"]] &&
                  ![info(p)[@"loading"] boolValue];
#ifdef GINNO_CEF_LAB
      if (same && smoke && [p->url isEqual:@"https://example.com/"])
        same = [p->title isEqual:@"Example Domain"];
#endif
      const char *result = same ? "true" : "false";
      ginno_cef_reply(mid, 1, result, strlen(result));
      return;
    }
    if (!p->agent || p->failed || !allowed(p->url) ||
        (!browserAppActive() &&
         (!p->allowBackground || ![msg[@"background"] boolValue])) ||
        (!smoke && NSProcessInfo.processInfo.systemUptime - heartbeat > 1.8)) {
      ginno_cef_reply(mid, 0, NULL, 0);
      return;
    }
    if (!msg[@"method"]) {
      // Return the handoff ID only on the private sidecar channel. A web
      // page, a model tool argument or a persisted setting cannot supply it.
      NSMutableDictionary *state = [info(p) mutableCopy];
      if (p->controlRequest) {
        state[@"controlRequest"] = p->controlRequest;
        state[@"controlEpoch"] = @(p->controlEpoch);
      }
      NSData *data = [NSJSONSerialization dataWithJSONObject:state
                                                     options:0
                                                       error:nil];
      ginno_cef_reply(mid, 1, data.bytes, data.length);
      return;
    }
    if (p->epoch != [msg[@"epoch"] integerValue] ||
        p->tid != [msg[@"tid"] integerValue] || ![p->url isEqual:msg[@"url"]]) {
      ginno_cef_reply(mid, 0, NULL, 0);
      return;
    }
    if ([msg[@"method"] isEqual:@"handoff"]) {
      // The receipt never enters the WK page. A single-page grant cannot
      // become continuous via a handoff, even if a caller supplies a nonce.
      NSString *receipt = msg[@"resumeId"];
      if (p->controlRequest && [receipt isKindOfClass:NSString.class] &&
          receipt.length == 32 && [msg[@"controlEpoch"] integerValue] == p->controlEpoch) {
        p->pendingReturn = receipt;
        p->returnDeadline = NSProcessInfo.processInfo.systemUptime + 300;
      }
      hold(p);
      ginno_cef_reply(mid, 1, "{}", 2);
      return;
    }
    if ([msg[@"method"] isEqual:@"Page.navigate"] &&
        !allowed(msg[@"params"][@"url"])) {
      ginno_cef_reply(mid, 0, NULL, 0);
      return;
    }
    if (!p->registration)
      p->registration =
          p->host->add_dev_tools_message_observer(p->host, &p->observer);
    NSDictionary *cmd = @{
      @"id" : @(mid),
      @"method" : msg[@"method"],
      @"params" : msg[@"params"] ?: @{}
    };
    NSData *out = [NSJSONSerialization dataWithJSONObject:cmd
                                                  options:0
                                                    error:nil];
    if (!p->registration || !out ||
        !p->host->send_dev_tools_message(p->host, out.bytes, out.length))
      ginno_cef_reply(mid, 0, NULL, 0);
  }
}
// Runtime restarts must never inherit a previous user's control lease.
void ginno_browser_reset(void) {
  lastSeq = 0;
  if (!pump || closing)
    return;
  hideAll();
  for (int i = 0; i < CAP; i++)
    if (pages[i].sid)
      closePage(&pages[i]);
}
// Tauri polls on its UI thread until all asynchronous OnBeforeClose calls
// have returned. Keep the WKWebView alive until this completes.
int ginno_cef_stop(void) {
  @autoreleasepool {
    if (!pump)
      return !web || web.window ? 1 : -1;
    if (!pump.valid)
      return 0;
    if (!closing) {
      fprintf(stderr, "browser: stopping\n");
      closing = YES;
      hideAll();
      for (int i = 0; i < CAP; i++)
        if (pages[i].sid)
          closePage(&pages[i]);
    }
    for (int i = 0; i < CAP; i++)
      if (pages[i].opening || pages[i].host)
        return 0;
    // Give queued destruction work a few full pump ticks, then let Tao exit.
    static double readyAt;
    double now = NSProcessInfo.processInfo.systemUptime;
    if (readyAt == 0)
      readyAt = now + .4;
    if (now < readyAt)
      return 0;
    [pump invalidate];
    pump = nil;
    fprintf(stderr, "browser: detached wk-attached=%d\n", web.window != nil);
    return !web || web.window ? 1 : -1;
  }
}
void ginno_cef_shutdown(void) {
  @autoreleasepool {
    if (pump)
      return;
    fprintf(stderr, "browser: shutdown begin\n");
    cef_shutdown();
    fprintf(stderr, "browser: shutdown=ok\n");
  }
}
