// Link the native canvas with .build/jaro-paste.a and AppKit/CoreGraphics.
#import "../jard_quick_access.m"
#import <assert.h>

NSData *JardScreenshotJPEG(CGImageRef image) {
    return [[[NSBitmapImageRep alloc] initWithCGImage:image] representationUsingType:NSBitmapImageFileTypeJPEG properties:@{}];
}

static int red(NSImage *image, int x, int y) {
    NSBitmapImageRep *rep = [[NSBitmapImageRep alloc] initWithCGImage:[image CGImageForProposedRect:NULL context:nil hints:nil]];
    return (int)([rep colorAtX:x y:y].redComponent * 255);
}

int main(void) {
    @autoreleasepool {
        [NSApplication sharedApplication];
        JardQuickCanvas *canvas = [[JardQuickCanvas alloc] initWithFrame:NSMakeRect(0,0,200,200)];
        NSBitmapImageRep *input = [[NSBitmapImageRep alloc] initWithBitmapDataPlanes:NULL pixelsWide:100 pixelsHigh:50
            bitsPerSample:8 samplesPerPixel:4 hasAlpha:YES isPlanar:NO colorSpaceName:NSDeviceRGBColorSpace bytesPerRow:400 bitsPerPixel:32];
        memset(input.bitmapData, 255, 20000);
        canvas.image = [[NSImage alloc] initWithCGImage:input.CGImage size:NSMakeSize(100,50)];
        assert(![canvas apply:1]);
        assert(NSEqualRects(canvas.imageFrame, NSMakeRect(0,50,200,100)));
        canvas.selection = NSMakeRect(10.5,60.5,19,19);
        NSImage *masked = [canvas apply:1];
        assert(red(masked,5,5) == 0 && red(masked,14,14) == 0);
        assert(red(masked,4,4) == 255 && red(masked,5,44) == 255);
        assert(red(canvas.image,5,5) == 255);
        canvas.image = masked;
        NSImage *crop = [canvas apply:0];
        assert(NSEqualSizes(crop.size,NSMakeSize(10,10)) && red(crop,9,9) == 0);
        NSImage *frame = [canvas apply:2];
        assert(red(frame,5,5) == 255 && red(frame,10,10) == 0);
        puts("Quick Access verified top-left scaling, outward rounding, crop, mask, border and original preservation.");
    }
}
