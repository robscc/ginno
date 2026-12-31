// Only linked into PaneLab. Use the WebKit API after both WK processes exit.
#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>

int lab_clear_restore_store(const unsigned char *bytes) {
  @autoreleasepool {
    if (@available(macOS 14.0, *)) {
      [NSApplication sharedApplication];
      [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
      // Start WebKit's main RunLoop before its asynchronous removal callback.
      // A bare NSApplication alone does not initialize JavaScriptCore.
      WKWebViewConfiguration *config = [[WKWebViewConfiguration alloc] init];
      config.websiteDataStore = WKWebsiteDataStore.nonPersistentDataStore;
      __attribute__((objc_precise_lifetime)) WKWebView *bootstrap =
          [[WKWebView alloc] initWithFrame:NSZeroRect configuration:config];
      if (!bootstrap)
        return 2;
      NSUUID *uid = [[NSUUID alloc] initWithUUIDBytes:bytes];
      __block int status = -1;
      [WKWebsiteDataStore removeDataStoreForIdentifier:uid completionHandler:^(NSError *error) {
        if (error) {
          status = 2;
          return;
        }
        [WKWebsiteDataStore fetchAllDataStoreIdentifiers:^(NSArray<NSUUID *> *stores) {
          status = [stores containsObject:uid] ? 2 : 0;
        }];
      }];
      NSDate *stop = [NSDate dateWithTimeIntervalSinceNow:8];
      while (status < 0 && stop.timeIntervalSinceNow > 0)
        [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.05]];
      return status < 0 ? 2 : status;
    }
    return 2;
  }
}
