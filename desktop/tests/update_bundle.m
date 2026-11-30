#import "../jard_updater.h"
#import <assert.h>

int main(int argc, const char **argv) {
    @autoreleasepool {
        assert(argc == 8);
        NSURL *installed = [NSURL fileURLWithPath:@(argv[1])];
        NSURL *candidate = [NSURL fileURLWithPath:@(argv[2])];
        NSURL *foreign = [NSURL fileURLWithPath:@(argv[3])];
        NSURL *tampered = [NSURL fileURLWithPath:@(argv[4])];
        NSURL *changedHelper = [NSURL fileURLWithPath:@(argv[5])];
        NSURL *missingHelper = [NSURL fileURLWithPath:@(argv[6])];
        NSURL *legacy = [NSURL fileURLWithPath:@(argv[7])];
        NSString *reason = nil;
        assert(JardVerifyUpdateBundle(installed, candidate, @"1.2.0", &reason));
        assert(!JardVerifyUpdateBundle(installed, candidate, @"1.3.0", &reason));
        assert(!JardVerifyUpdateBundle(installed, foreign, @"1.2.0", &reason));
        assert(!JardVerifyUpdateBundle(installed, tampered, @"1.2.0", &reason));
        assert(!JardVerifyUpdateBundle(installed, changedHelper, @"1.2.0", &reason));
        assert([reason containsString:@"recording helper"]);
        assert(!JardVerifyUpdateBundle(installed, missingHelper, @"1.2.0", &reason));
        assert(JardVerifyUpdateBundle(legacy, candidate, @"1.2.0", &reason));
        assert(!JardSwapUpdateBundles(installed, [tampered URLByAppendingPathComponent:@"absent"], &reason));
        assert(JardVerifyUpdateBundle(installed, candidate, @"1.2.0", &reason));
        assert(JardSwapUpdateBundles(installed, candidate, &reason));
        assert(JardVerifyUpdateBundle(candidate, installed, @"1.2.0", &reason));
        assert(JardVerifyUpdateBundle(installed, candidate, @"1.1.0", &reason));
        puts("Updater verifies the app and recording helper identities, rejects tampering, and atomically exchanges bundles.");
    }
}
