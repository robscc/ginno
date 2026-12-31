#import <Cocoa/Cocoa.h>

// The agent indicator belongs to the browser host, never to untrusted web
// content.
@interface ControlOverlay : NSView
- (instancetype)initWithFrame:(NSRect)frame
                    indicator:(NSDictionary *)indicator
                         take:(void (^)(void))take;
- (void)takeControl;
- (BOOL)verifyInWindow;
@end
