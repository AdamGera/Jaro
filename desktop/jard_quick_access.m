#import "jard_quick_access.h"
#import "jard_annotation.h"

extern bool jaro_mark_rect(uint8_t *, size_t, size_t, size_t, size_t, size_t, size_t, bool);

// Selections use the same top-left origin as the Rust pixel buffer.
@interface JardQuickCanvas : NSView
@property(nonatomic, strong) NSImage *image;
@property(nonatomic) NSRect selection;
@property(nonatomic) NSPoint anchor;
@property(nonatomic) BOOL editing;
@end

@implementation JardQuickCanvas
- (BOOL)isFlipped { return YES; }
- (NSRect)imageFrame {
    NSSize size = self.image.size;
    CGFloat ratio = MIN(self.bounds.size.width / size.width, self.bounds.size.height / size.height);
    size = NSMakeSize(size.width * ratio, size.height * ratio);
    return NSMakeRect(NSMidX(self.bounds) - size.width/2, NSMidY(self.bounds) - size.height/2, size.width, size.height);
}
- (void)drawRect:(NSRect)dirty {
    [self.image drawInRect:self.imageFrame fromRect:NSZeroRect operation:NSCompositingOperationCopy
                  fraction:1 respectFlipped:YES hints:nil];
    if (!NSIsEmptyRect(self.selection)) {
        [NSColor.controlAccentColor setStroke];
        NSFrameRectWithWidth(self.selection, 2);
    }
}
- (void)mouseDown:(NSEvent *)event {
    if (!self.editing) return;
    self.anchor = [self convertPoint:event.locationInWindow fromView:nil];
    self.selection = NSZeroRect;
    self.needsDisplay = YES;
}
- (void)mouseDragged:(NSEvent *)event {
    if (!self.editing || !NSPointInRect(self.anchor, self.imageFrame)) return;
    NSPoint p = [self convertPoint:event.locationInWindow fromView:nil];
    NSRect rect = NSMakeRect(MIN(p.x,self.anchor.x), MIN(p.y,self.anchor.y), fabs(p.x-self.anchor.x), fabs(p.y-self.anchor.y));
    self.selection = NSIntersectionRect(rect, self.imageFrame);
    self.needsDisplay = YES;
}
- (NSImage *)apply:(NSInteger)mode {
    if (NSIsEmptyRect(self.selection)) return nil;
    NSRect frame = self.imageFrame;
    CGFloat scale = self.image.size.width / frame.size.width;
    NSRect area = NSOffsetRect(self.selection, -frame.origin.x, -frame.origin.y);
    area = NSIntegralRect(NSMakeRect(area.origin.x * scale, area.origin.y * scale, area.size.width * scale, area.size.height * scale));
    CGImageRef source = [self.image CGImageForProposedRect:NULL context:nil hints:nil];
    if (!source) return nil;
    size_t w = CGImageGetWidth(source), h = CGImageGetHeight(source);
    area = NSIntersectionRect(area, NSMakeRect(0,0,w,h));
    if (NSIsEmptyRect(area)) return nil;
    CGImageRef result = NULL;
    if (mode == 0) {
        result = CGImageCreateWithImageInRect(source, area);
    } else {
        CGColorSpaceRef color = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
        CGContextRef context = CGBitmapContextCreate(NULL,w,h,8,w*4,color,kCGImageAlphaPremultipliedLast | kCGBitmapByteOrder32Big);
        CGColorSpaceRelease(color);
        if (!context) return nil;
        CGContextDrawImage(context, CGRectMake(0,0,w,h), source);
        if (jaro_mark_rect(CGBitmapContextGetData(context),w,h,area.origin.x,area.origin.y,area.size.width,area.size.height,mode == 2))
            result = CGBitmapContextCreateImage(context);
        CGContextRelease(context);
    }
    if (!result) return nil;
    NSImage *image = [[NSImage alloc] initWithCGImage:result size:NSMakeSize(CGImageGetWidth(result),CGImageGetHeight(result))];
    CGImageRelease(result);
    return image;
}
@end

@interface JardQuickAccess () <NSWindowDelegate>
@property(nonatomic, strong) NSPanel *panel;
@property(nonatomic, strong) JardQuickCanvas *canvas;
@property(nonatomic, strong) NSMutableArray<NSImage *> *undo;
@property(nonatomic, strong) NSTextField *hint;
@property(nonatomic, copy) void (^openLibrary)(void);
@property(nonatomic, copy) void (^saveCopy)(NSString *, void (^)(BOOL));
@property(nonatomic) BOOL saving;
@end

@implementation JardQuickAccess
- (void)dismiss {
    [self.panel orderOut:nil];
    self.panel.delegate = nil;
    self.panel = nil;
    self.canvas = nil;
    self.undo = nil;
    self.openLibrary = nil;
    self.saveCopy = nil;
    self.saving = NO;
}
- (void)windowWillClose:(NSNotification *)note { [self dismiss]; }
- (void)showJPEG:(NSString *)jpeg open:(void (^)(void))open
            save:(void (^)(NSString *, void (^)(BOOL)))save {
    if (self.canvas.editing) return; // Never replace an edit in progress.
    [self dismiss];
    NSData *bytes = [[NSData alloc] initWithBase64EncodedString:jpeg options:0];
    NSBitmapImageRep *rep = [NSBitmapImageRep imageRepWithData:bytes];
    if (!rep || rep.pixelsWide < 1 || rep.pixelsHigh < 1 || rep.pixelsWide > 1600 || rep.pixelsHigh > 1600) return;
    self.canvas = JardQuickCanvas.new;
    self.canvas.image = [[NSImage alloc] initWithCGImage:rep.CGImage size:NSMakeSize(rep.pixelsWide,rep.pixelsHigh)];
    self.undo = NSMutableArray.array;
    self.openLibrary = open;
    self.saveCopy = save;
    NSPanel *panel = [[NSPanel alloc] initWithContentRect:NSMakeRect(0,0,328,224)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskNonactivatingPanel
        backing:NSBackingStoreBuffered defer:NO];
    self.panel = panel;
    panel.delegate = self;
    panel.title = @"Jaro · Quick Access";
    panel.releasedWhenClosed = NO;
    panel.hidesOnDeactivate = NO;
    panel.sharingType = NSWindowSharingNone;
    panel.level = NSFloatingWindowLevel;
    panel.collectionBehavior = NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorFullScreenAuxiliary;
    NSRect screen = (NSScreen.mainScreen ?: NSScreen.screens.firstObject).visibleFrame;
    [panel setFrameOrigin:NSMakePoint(NSMaxX(screen)-panel.frame.size.width-16,NSMinY(screen)+16)];
    [self layout];
    [panel orderFrontRegardless];
    __weak NSPanel *shown = panel;
    __weak typeof(self) weak = self;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 12*NSEC_PER_SEC), dispatch_get_main_queue(), ^{
        if (shown && weak.panel == shown && !weak.canvas.editing) [weak dismiss];
    });
}
- (void)layout {
    BOOL edit = self.canvas.editing;
    NSView *view = self.panel.contentView;
    for (NSView *child in view.subviews.copy) [child removeFromSuperview];
    NSRect frame = view.bounds;
    self.canvas.frame = NSInsetRect(NSMakeRect(0,46,frame.size.width,frame.size.height-(edit ? 72 : 46)),8,4);
    [view addSubview:self.canvas];
    if (edit) {
        self.hint = [NSTextField labelWithString:@"Drag over the image, then choose Crop, Mask or Highlight."];
        self.hint.frame = NSMakeRect(14,frame.size.height-24,frame.size.width-28,20);
        [view addSubview:self.hint];
    }
    NSArray *labels = edit ? @[@"Crop",@"Mask",@"Highlight",@"Undo",@"Copy",@"Save copy"] : @[@"Copy",@"Edit",@"Open library"];
    NSStackView *bar = NSStackView.new;
    for (NSUInteger i = 0; i < labels.count; i++) {
        NSButton *button = [NSButton buttonWithTitle:labels[i] target:self action:@selector(performAction:)];
        button.tag = edit ? i : (i == 0 ? 4 : i + 5);
        [bar addArrangedSubview:button];
    }
    [view addSubview:bar];
    NSSize size = bar.fittingSize;
    bar.frame = NSMakeRect((frame.size.width-size.width)/2,10,size.width,size.height);
}
- (void)performAction:(NSButton *)sender {
    if (self.saving) return;
    NSInteger action = sender.tag;
    if (action == 6) {
        self.canvas.editing = YES;
        NSSize space = self.panel.screen.visibleFrame.size;
        [self.panel setContentSize:NSMakeSize(MIN(920,space.width-40),MIN(680,space.height-80))];
        [self.panel center];
        [self layout];
        [self.panel makeKeyAndOrderFront:nil];
    } else if (action == 7) {
        if (self.openLibrary) self.openLibrary();
        [self dismiss];
    } else if (action <= 3) {
        NSImage *next = action == 3 ? self.undo.lastObject : [self.canvas apply:action];
        if (!next) { NSBeep(); return; }
        if (action == 3) [self.undo removeLastObject];
        else {
            if (self.undo.count == 6) [self.undo removeObjectAtIndex:0];
            [self.undo addObject:self.canvas.image];
        }
        self.canvas.image = next;
        self.canvas.selection = NSZeroRect;
        self.canvas.needsDisplay = YES;
        self.hint.stringValue = @"Copy the result or save a new screenshot in Quick Access.";
    } else if (!NSIsEmptyRect(self.canvas.selection)) {
        self.hint.stringValue = @"Apply the selection or click the image to clear it first.";
    } else if (action == 4) {
        NSPasteboard *board = NSPasteboard.generalPasteboard;
        [board clearContents];
        if (![board writeObjects:@[self.canvas.image]]) { NSBeep(); return; }
        if (!self.canvas.editing) [self dismiss];
        else self.hint.stringValue = @"Copied.";
    } else if (self.saveCopy) {
        self.saving = YES;
        self.hint.stringValue = @"Saving…";
        __weak NSPanel *current = self.panel;
        __weak typeof(self) weak = self;
        void (^save)(NSString *, void (^)(BOOL)) = self.saveCopy;
        CGImageRef image = CGImageRetain([self.canvas.image CGImageForProposedRect:NULL context:nil hints:nil]);
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0), ^{
            NSString *encoded = [JardScreenshotJPEG(image) base64EncodedStringWithOptions:0];
            CGImageRelease(image);
            dispatch_async(dispatch_get_main_queue(), ^{
                void (^finish)(BOOL) = ^(BOOL success) {
                    if (!current || weak.panel != current) return;
                    weak.saving = NO;
                    if (success) [weak dismiss];
                    else weak.hint.stringValue = @"Could not save. Try copying the image instead.";
                };
                if (encoded) save(encoded, finish);
                else finish(NO);
            });
        });
    }
}
@end
