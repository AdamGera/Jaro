import SwiftUI

enum WhatsNew {
    static let version = "0.0.23"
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

                highlight("Favorite emoji", icon: "star") {
                    Text("Save the emoji you use most in the keyboard’s emoji panel.")
                }
                highlight("Hold space to dictate", icon: "mic") {
                    Text("Turn this on in Settings → Experiments to start dictating from the space bar. It replaces cursor movement on hold.")
                }
                highlight("More punctuation", icon: "ellipsis") {
                    Text("Try punctuation on the period key in Settings → Experiments.")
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
