#import <AppKit/AppKit.h>

@interface JardQuickAccess : NSObject
- (void)showJPEG:(NSString *)jpeg open:(void (^)(void))open
            save:(void (^)(NSString *encoded, void (^finished)(BOOL success)))save;
- (void)dismiss;
@end
