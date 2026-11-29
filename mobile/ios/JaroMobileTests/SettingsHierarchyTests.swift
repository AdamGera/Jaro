import Foundation
import XCTest
@testable import Jaro

final class SettingsHierarchyTests: XCTestCase {
    private var suiteName = ""
    private var defaults: UserDefaults!

    override func setUp() async throws {
        suiteName = "jaro.tests.settings.\(UUID().uuidString)"
        defaults = UserDefaults(suiteName: suiteName)!
    }

    override func tearDown() async throws {
        defaults.removePersistentDomain(forName: suiteName)
    }

    func testLiveDictationModeMapsCleanlyToExistingSettingsKeys() {
        let settings = LiveDictationSettings(defaults: defaults)
        // Default: preview on, typing off -> .preview
        XCTAssertEqual(LiveDictationMode.read(from: settings), .preview)

        LiveDictationMode.off.write(to: settings)
        XCTAssertFalse(settings.showsPreview)
        XCTAssertFalse(settings.typesIntoField)
        XCTAssertFalse(settings.wantsLiveWords)
        XCTAssertEqual(LiveDictationMode.read(from: settings), .off)

        LiveDictationMode.typeIntoField.write(to: settings)
        XCTAssertFalse(settings.showsPreview)
        XCTAssertTrue(settings.typesIntoField)
        XCTAssertTrue(settings.wantsLiveWords)
        XCTAssertEqual(LiveDictationMode.read(from: settings), .typeIntoField)

        LiveDictationMode.preview.write(to: settings)
        XCTAssertTrue(settings.showsPreview)
        XCTAssertFalse(settings.typesIntoField)
        XCTAssertTrue(settings.wantsLiveWords)
        XCTAssertEqual(LiveDictationMode.read(from: settings), .preview)
    }

    func testLegacyBothEnabledReadsAsTypeIntoField() {
        let settings = LiveDictationSettings(defaults: defaults)
        settings.showsPreview = true
        settings.typesIntoField = true
        XCTAssertEqual(LiveDictationMode.read(from: settings), .typeIntoField)
    }

    func testWhatsNewWaitsForItsVersionAndStopsAfterItIsSeen() {
        XCTAssertFalse(WhatsNew.isDue(appVersion: "", onboardingAtLaunch: false, defaults: defaults))
        XCTAssertFalse(WhatsNew.isDue(appVersion: "0.0.9", onboardingAtLaunch: false, defaults: defaults))
        XCTAssertTrue(WhatsNew.isDue(appVersion: WhatsNew.version, onboardingAtLaunch: false, defaults: defaults))
        XCTAssertNil(defaults.string(forKey: WhatsNew.seenKey))
        WhatsNew.markSeen(defaults: defaults)
        XCTAssertFalse(WhatsNew.isDue(appVersion: "0.1.0", onboardingAtLaunch: false, defaults: defaults))
    }

    func testWhatsNewDoesNotInterruptNewOrResumedOnboarding() {
        XCTAssertFalse(WhatsNew.isDue(appVersion: WhatsNew.version, onboardingAtLaunch: true, defaults: defaults))
        XCTAssertEqual(defaults.string(forKey: WhatsNew.seenKey), WhatsNew.version)
        XCTAssertFalse(WhatsNew.isDue(appVersion: WhatsNew.version, onboardingAtLaunch: false, defaults: defaults))
    }
}
