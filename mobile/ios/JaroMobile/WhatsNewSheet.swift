import SwiftUI

enum WhatsNew {
    static let version = "0.0.12"
    static let seenKey = "whatsNew.seen"

    static var appVersion: String {
        Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? ""
    }

    static func isAvailable(in appVersion: String) -> Bool {
        !appVersion.isEmpty && appVersion.compare(version, options: .numeric) != .orderedAscending
    }

    static func isDue(appVersion: String, onboardingAtLaunch: Bool, defaults: UserDefaults = .standard) -> Bool {
        guard isAvailable(in: appVersion) else { return false }
        if let seen = defaults.string(forKey: seenKey),
           seen.compare(version, options: .numeric) != .orderedAscending {
            return false
        }
        if onboardingAtLaunch {
            markSeen(defaults: defaults)
            return false
        }
        return true
    }

    static func markSeen(defaults: UserDefaults = .standard) {
        defaults.set(version, forKey: seenKey)
    }
}

struct WhatsNewSheet: View {
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 24) {
                Text("What’s New in Jaro")
                    .font(.largeTitle.bold())
                    .accessibilityAddTraits(.isHeader)

                highlight("More keyboard layouts", icon: "keyboard") {
                    Text("Choose Dutch, Swedish, or Slovak in Keyboard → Languages.")
                }
                highlight("Word replacements", icon: "text.badge.checkmark") {
                    Text("Set how Jaro writes names and phrases in Dictation → Custom vocabulary. You can share your vocabulary as a file.")
                }
                highlight("Keep interrupted dictation", icon: "lock.open") {
                    Text("If your iPhone locks mid-dictation, tap Paste when you return to the keyboard to use the words Jaro saved.")
                }
            }
            .frame(maxWidth: 500, alignment: .leading)
            .padding(28)
            .frame(maxWidth: .infinity)
        }
        .scrollBounceBehavior(.basedOnSize)
        .safeAreaInset(edge: .bottom) {
            Button {
                dismiss()
            } label: {
                Text("Continue")
                    .fontWeight(.semibold)
                    .frame(maxWidth: 500)
                    .padding(.vertical, 7)
            }
            .buttonStyle(.borderedProminent)
            .padding(.horizontal, 28)
            .padding(.vertical, 12)
            .frame(maxWidth: .infinity)
            .background(.regularMaterial)
        }
    }

    private func highlight(_ title: LocalizedStringKey, icon: String, description: () -> Text) -> some View {
        HStack(alignment: .top, spacing: 14) {
            Image(systemName: icon)
                .font(.title2)
                .frame(width: 34)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 5) {
                Text(title).font(.headline)
                description().foregroundStyle(.secondary)
            }
        }
    }
}
