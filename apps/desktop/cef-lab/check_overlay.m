// Hidden AppKit fixture. Neither the user's windows nor the system input stream
// participate in this test.
#import "ControlOverlay.h"
#import <QuartzCore/QuartzCore.h>

static void verify(NSView *host, NSView *page, BOOL english) {
  NSDictionary *labels = @{
    @"status" : english ? @"Agent in control" : @"智能体操作中",
    @"take" : english ? @"Take over" : @"我来接管",
    @"accent" : @[ @124, @58, @237 ]
  };
  __block NSInteger takeovers = 0;
  ControlOverlay *mask = [[ControlOverlay alloc] initWithFrame:host.bounds
                                                     indicator:labels
                                                          take:^{
                                                            takeovers++;
                                                          }];
  [host addSubview:mask positioned:NSWindowAbove relativeTo:nil];
  NSButton *button = (NSButton *)mask.subviews.firstObject;
  NSCAssert([button isKindOfClass:NSButton.class] &&
                [button.title isEqual:labels[@"take"]],
            @"Missing takeover button");
  NSCAssert([button.accessibilityLabel containsString:labels[@"status"]],
            @"Missing agent status");
  NSSize sizes[] = {NSMakeSize(460, 575), NSMakeSize(195, 170),
                    NSMakeSize(80, 60), NSMakeSize(379, 575)};
  for (int i = 0; i < 4; i++) {
    [host setFrameSize:sizes[i]];
    [mask setNeedsLayout:YES];
    NSCAssert([mask verifyInWindow], @"Misplaced or inactive takeover button");
    NSCAssert((NSWidth(button.frame) < 200) == (sizes[i].width < 230),
              @"Wrong compact layout");
    NSCAssert([host hitTest:NSMakePoint(12, NSHeight(host.bounds) - 8)] == page,
              @"Overlay blocked page input");
  }
  NSCAssert(takeovers == 0, @"Resizing changed ownership");
  NSPoint center = NSMakePoint(NSMidX(button.frame), NSMidY(button.frame));
  NSCAssert([host hitTest:center] == button,
            @"Takeover click would reach the page");
  [NSApp sendAction:button.action to:button.target from:button];
  NSCAssert(takeovers == 1, @"Expected exactly one takeover");
  [mask removeFromSuperview];
  NSCAssert([host hitTest:center] == page, @"Takeover left a blocked region");
}

int main(void) {
  @autoreleasepool {
    [NSApplication sharedApplication];
    [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
    NSWindow *window =
        [[NSWindow alloc] initWithContentRect:NSMakeRect(0, 0, 480, 600)
                                    styleMask:NSWindowStyleMaskBorderless
                                      backing:NSBackingStoreBuffered
                                        defer:NO];
    NSView *host = [[NSView alloc] initWithFrame:window.contentView.bounds];
    [window.contentView addSubview:host];
    NSView *page = [[NSView alloc] initWithFrame:host.bounds];
    page.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    [host addSubview:page];
    verify(host, page, NO);
    verify(host, page, YES);
    puts("ControlOverlay PASS: two languages, four sizes, takeover and "
         "click-through");
  }
  return 0;
}
