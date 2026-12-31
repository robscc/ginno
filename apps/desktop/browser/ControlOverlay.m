#import "ControlOverlay.h"
#import <Cocoa/Cocoa.h>
#import <QuartzCore/QuartzCore.h>

// This one button owns the entire pill, including the status label. A press
// cannot activate the page underneath, even when the indicator disappears.
@interface TakeControlButton : NSButton
@property(copy) NSString *statusText;
@property BOOL hovered;
@end

@implementation TakeControlButton
- (BOOL)acceptsFirstMouse:(NSEvent *)event {
  return YES;
}
- (void)mouseEntered:(NSEvent *)event {
  self.hovered = YES;
  self.needsDisplay = YES;
}
- (void)mouseExited:(NSEvent *)event {
  self.hovered = NO;
  self.needsDisplay = YES;
}
- (void)resetCursorRects {
  [self addCursorRect:self.bounds cursor:NSCursor.pointingHandCursor];
}
- (void)drawRect:(NSRect)dirty {
  NSRect b = self.bounds;
  BOOL full = NSWidth(b) >= 200;
  NSColor *ink = [NSColor colorWithSRGBRed:.105 green:.085 blue:.19 alpha:.97];
  NSColor *bright = [NSColor colorWithSRGBRed:.79 green:.72 blue:1 alpha:1];
  NSBezierPath *pill =
      [NSBezierPath bezierPathWithRoundedRect:NSInsetRect(b, .5, .5)
                                      xRadius:NSHeight(b) / 2
                                      yRadius:NSHeight(b) / 2];
  [ink setFill];
  [pill fill];
  [[bright colorWithAlphaComponent:.65] setStroke];
  [pill stroke];
  NSRect chip = NSInsetRect(b, 5, 5);
  if (full) {
    chip.origin.x = NSMaxX(chip) - 87;
    chip.size.width = 87;
    [bright setFill];
    [[NSBezierPath bezierPathWithOvalInRect:NSMakeRect(15, NSMidY(b) - 4, 8, 8)]
        fill];
    [[bright colorWithAlphaComponent:.2] setFill];
    [[NSBezierPath
        bezierPathWithOvalInRect:NSMakeRect(11, NSMidY(b) - 8, 16, 16)] fill];
    NSDictionary *label = @{
      NSFontAttributeName : [NSFont systemFontOfSize:13
                                              weight:NSFontWeightMedium],
      NSForegroundColorAttributeName : NSColor.whiteColor
    };
    NSSize size = [self.statusText sizeWithAttributes:label];
    [self.statusText
           drawAtPoint:NSMakePoint(33, round(NSMidY(b) - size.height / 2))
        withAttributes:label];
  }
  [((self.hovered || self.highlighted) ? bright : NSColor.whiteColor) setFill];
  [[NSBezierPath bezierPathWithRoundedRect:chip
                                   xRadius:NSHeight(chip) / 2
                                   yRadius:NSHeight(chip) / 2] fill];
  NSString *text = self.title;
  NSDictionary *a = @{
    NSFontAttributeName : [NSFont systemFontOfSize:NSWidth(chip) < 70 ? 11 : 13
                                            weight:NSFontWeightSemibold],
    NSForegroundColorAttributeName : ink
  };
  NSSize size = [text sizeWithAttributes:a];
  [text drawAtPoint:NSMakePoint(round(NSMidX(chip) - size.width / 2),
                                round(NSMidY(chip) - size.height / 2))
      withAttributes:a];
}
@end

@interface ControlOverlay ()
@property(strong) CALayer *pulse;
@property(strong) TakeControlButton *control;
@property(copy) void (^take)(void);
@end

@implementation ControlOverlay
- (instancetype)initWithFrame:(NSRect)frame
                    indicator:(NSDictionary *)indicator
                         take:(void (^)(void))take {
  if (!(self = [super initWithFrame:frame]))
    return nil;
  self.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
  self.wantsLayer = YES;
  self.layer.masksToBounds = YES;
  self.take = take;
  NSArray *rgb = indicator[@"accent"];
  NSColor *accent = [NSColor colorWithSRGBRed:[rgb[0] doubleValue] / 255
                                        green:[rgb[1] doubleValue] / 255
                                         blue:[rgb[2] doubleValue] / 255
                                        alpha:1];
  CALayer *pulse = [CALayer layer];
  self.pulse = pulse;
  pulse.backgroundColor = [accent colorWithAlphaComponent:.055].CGColor;
  pulse.borderColor = accent.CGColor;
  pulse.borderWidth = 2.5;
  pulse.cornerRadius = 10;
  pulse.masksToBounds = YES;
  pulse.opacity = .85;
  [self.layer addSublayer:pulse];
  for (int i = 0; i < 4; i++) {
    CAGradientLayer *edge = [CAGradientLayer layer];
    edge.colors = @[
      (id)[accent colorWithAlphaComponent:.46].CGColor,
      (id)[accent colorWithAlphaComponent:.12].CGColor,
      (id)[accent colorWithAlphaComponent:0].CGColor
    ];
    edge.locations = @[ @0, @.38, @1 ];
    edge.startPoint = i < 2 ? CGPointMake(i, .5) : CGPointMake(.5, i - 2);
    edge.endPoint = i < 2 ? CGPointMake(1 - i, .5) : CGPointMake(.5, 3 - i);
    [pulse addSublayer:edge];
  }
  TakeControlButton *button =
      [[TakeControlButton alloc] initWithFrame:NSZeroRect];
  self.control = button;
  button.wantsLayer = YES;
  button.bordered = NO;
  button.title = indicator[@"take"];
  button.statusText = indicator[@"status"];
  button.target = self;
  button.action = @selector(reclaim:);
  [button sendActionOn:NSEventMaskLeftMouseDown];
  button.accessibilityLabel =
      [NSString stringWithFormat:@"%@，%@", button.statusText, button.title];
  button.toolTip = button.title;
  button.layer.shadowColor = NSColor.blackColor.CGColor;
  button.layer.shadowOpacity = .24;
  button.layer.shadowRadius = 6;
  button.layer.shadowOffset = CGSizeMake(0, -2);
  [button addTrackingArea:[[NSTrackingArea alloc]
                              initWithRect:NSZeroRect
                                   options:NSTrackingInVisibleRect |
                                           NSTrackingMouseEnteredAndExited |
                                           NSTrackingActiveInKeyWindow
                                     owner:button
                                  userInfo:nil]];
  [self addSubview:button];
  [NSWorkspace.sharedWorkspace.notificationCenter
      addObserver:self
         selector:@selector(updateMotion:)
             name:NSWorkspaceAccessibilityDisplayOptionsDidChangeNotification
           object:nil];
  [self updateMotion:nil];
  return self;
}
- (void)dealloc {
  [NSWorkspace.sharedWorkspace.notificationCenter removeObserver:self];
}
- (void)updateMotion:(NSNotification *)note {
  [self.pulse removeAnimationForKey:@"breathing"];
  if (NSWorkspace.sharedWorkspace.accessibilityDisplayShouldReduceMotion)
    return;
  CABasicAnimation *breath = [CABasicAnimation animationWithKeyPath:@"opacity"];
  breath.fromValue = @.45;
  breath.toValue = @1;
  breath.duration = 1.25;
  breath.autoreverses = YES;
  breath.repeatCount = HUGE_VALF;
  breath.timingFunction = [CAMediaTimingFunction
      functionWithName:kCAMediaTimingFunctionEaseInEaseOut];
  [self.pulse addAnimation:breath forKey:@"breathing"];
}
- (void)layout {
  [super layout];
  CGFloat width = NSWidth(self.bounds), height = NSHeight(self.bounds);
  CGFloat inset = MIN(30, MIN(width, height) * .13);
  CGFloat full =
      ceil([self.control.statusText sizeWithAttributes:@{
             NSFontAttributeName : [NSFont systemFontOfSize:13
                                                     weight:NSFontWeightMedium]
           }]
               .width) +
      140;
  CGFloat w = width >= full + 20 ? full : MIN(100, width - 8);
  [CATransaction begin];
  [CATransaction setDisableActions:YES];
  self.pulse.frame = self.bounds;
  NSArray<CALayer *> *edges = self.pulse.sublayers;
  edges[0].frame = CGRectMake(0, 0, inset, height);
  edges[1].frame = CGRectMake(width - inset, 0, inset, height);
  edges[2].frame = CGRectMake(0, 0, width, inset);
  edges[3].frame = CGRectMake(0, height - inset, width, inset);
  self.control.frame = NSMakeRect(floor((width - w) / 2), height < 120 ? 5 : 16,
                                  w, height < 120 ? 36 : 42);
  self.control.needsDisplay = YES;
  [CATransaction commit];
}
- (NSView *)hitTest:(NSPoint)point {
  if (self.hidden)
    return nil;
  // hitTest: takes coordinates in the receiver's superview, not its bounds.
  return [self.control hitTest:[self convertPoint:point
                                         fromView:self.superview]];
}
- (void)reclaim:(id)sender {
  if (sender == self.control && self.window && !self.hidden)
    [self takeControl];
}
- (void)takeControl {
  void (^callback)(void) = self.take;
  if (callback)
    callback();
}
- (BOOL)verifyInWindow {
  [self layoutSubtreeIfNeeded];
  NSView *root = self.window.contentView;
  NSPoint pt =
      [self.control convertPoint:NSMakePoint(NSMidX(self.control.bounds),
                                             NSMidY(self.control.bounds))
                          toView:root.superview];
  BOOL reduce =
      NSWorkspace.sharedWorkspace.accessibilityDisplayShouldReduceMotion;
  return root && [root hitTest:pt] == self.control &&
         self.control.target == self &&
         self.control.action == @selector(reclaim:) &&
         NSContainsRect(self.bounds, self.control.frame) &&
         NSEqualRects(self.frame, self.superview.bounds) &&
         (reduce == ([self.pulse animationForKey:@"breathing"] == nil));
}
@end
