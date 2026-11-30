import SwiftUI
import UIKit

private struct AppRecordingClockLabel: View {
    let dictation: DictationController

    var body: some View {
        Text(JaroTheme.formatClock(TimeInterval(dictation.recordingWholeSeconds)))
            .font(.system(size: 13, weight: .medium))
            .monospacedDigit()
            .foregroundStyle(JaroTheme.textBase)
    }
}

private struct AppWarmRemainingLabel: View {
    let dictation: DictationController

    var body: some View {
        Text(dictation.keyboardSessionDisplayRemaining)
            .font(.system(size: 13, weight: .medium))
            .monospacedDigit()
            .foregroundStyle(JaroTheme.textMuted)
    }
}

struct ContentView: View {
    private enum AppStageMode: Equatable {
        case idle
        case recording
        case transcribing
        case preparing
        case permission
        case failed
    }

    @Environment(\.openURL) private var openURL
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Bindable var dictation: DictationController
    @Binding var openedFromKeyboard: Bool
    @Binding var showSetup: Bool
    /// A settings page the keyboard asked for (`KeyboardLaunchRequest.translationSettings`).
    var openPage: Binding<SettingsPage?> = .constant(nil)
    var openedByLink: Binding<Bool> = .constant(false)
    @State private var setupMonitor = KeyboardSetupMonitor()
    @State private var keyboardSpeech = KeyboardSpeechPreparation()
    @State private var onboardingPage = OnboardingProgress.launchPage
    @State private var settingsPath = SettingsSnapshotFixture.initialPath
    /// Settings › Dictation opened from the speech model card: it starts at that card's row.
    @State private var dictationOpensAtSpeechModel = false
    @State private var showAcknowledgements = false
    @State private var showWhatsNew = false
    /// Whether Jaro went to the background, so only a real return starts the keyboard's check over.
    @State private var keyboardCheckWasInBackground = false

    private static let stageWellHeight: CGFloat = 48
    private static let stageControlHeight: CGFloat = 36
    private static let stageInset: CGFloat = 6
    private static let stageCancelWidth: CGFloat = 36
    private static let stageDoneWidth: CGFloat = 70

    private static var simulatesHomeButtonDevice: Bool {
        let args = ProcessInfo.processInfo.arguments
        guard let idx = args.firstIndex(of: "--snap-state"), idx + 1 < args.count else { return false }
        return args[idx + 1] == "handoff-no-home-bar"
    }

    var body: some View {
        ZStack {
            JaroTheme.bgDeep
                .ignoresSafeArea()

            if openedFromKeyboard {
                keyboardHandoffView
                    .transition(.opacity)
            } else if onboardingPage != nil {
                OnboardingView(dictation: dictation, monitor: setupMonitor, keyboardSpeech: keyboardSpeech, page: $onboardingPage)
                    .transition(.opacity)
            } else {
                standaloneView
                    .transition(.opacity)
            }
        }
        .preferredColorScheme(.dark)
        .background {
            // Translate what I say's session before iOS 26 (TranslationSessionHost).
            if #available(iOS 26.0, *) {
                EmptyView()
            } else {
                TranslationSessionHostView()
            }
        }
        .task { keyboardSpeech.start { dictation.engine } }
        .task(id: scenePhase) { await showWhatsNewOnForeground() }
        .onChange(of: openedByLink.wrappedValue) { _, opened in
            if opened { showWhatsNew = false }
        }
        .onChange(of: scenePhase) { _, phase in
            switch phase {
            case .background:
                keyboardCheckWasInBackground = true
            case .active:
                // Only after a real background trip: an alert, Face ID or Control Center goes
                // inactive and back without suspending anything, and launch starts active. The
                // app's own preparation resumes in JaroMobileApp, which tracks it the same way.
                if keyboardCheckWasInBackground {
                    keyboardCheckWasInBackground = false
                    keyboardSpeech.resumeOnForeground { dictation.engine }
                }
                // Opened from a keyboard handing its dictations to Jaro: check again whether it must.
                keyboardSpeech.recheckKeyboardHandoff { dictation.engine }
            default:
                break
            }
        }
        .animation(JaroMotion.reducedFade, value: openedFromKeyboard)
        .animation(JaroMotion.reducedFade, value: onboardingPage == nil)
    }

    private func showWhatsNewOnForeground() async {
        guard scenePhase == .active, !OnboardingFixture.isSnapshot,
              WhatsNew.isDue(appVersion: WhatsNew.appVersion,
                             onboardingAtLaunch: OnboardingProgress.launchPage != nil) else { return }
        // Allow incoming links and the normal launch presentations to settle.
        try? await Task.sleep(for: .seconds(1))
        guard !Task.isCancelled, scenePhase == .active, !openedByLink.wrappedValue, !openedFromKeyboard,
              onboardingPage == nil, settingsPath.isEmpty, openPage.wrappedValue == nil,
              !showSetup, !showAcknowledgements, !showWhatsNew,
              ![.recording, .transcribing, .requestingPermission].contains(dictation.phase),
              WhatsNew.isDue(appVersion: WhatsNew.appVersion, onboardingAtLaunch: false) else { return }
        let anotherSheetIsOpen = UIApplication.shared.connectedScenes
            .compactMap { $0 as? UIWindowScene }
            .filter { $0.activationState == .foregroundActive }
            .contains { $0.keyWindow?.rootViewController?.presentedViewController != nil }
        guard !anotherSheetIsOpen else { return }
        openWhatsNew()
    }

    private func openWhatsNew() {
        WhatsNew.markSeen()
        showWhatsNew = true
    }

    private var appStageMode: AppStageMode {
        switch dictation.phase {
        case .recording:
            .recording
        case .transcribing:
            .transcribing
        case .preparingModel:
            .preparing
        case .requestingPermission:
            .permission
        case .failed:
            .failed
        case .modelRequired, .ready:
            .idle
        }
    }

    private var handoffScopePhase: DotScopePhase {
        switch dictation.phase {
        case .recording:
            .recording
        case .transcribing:
            .processing
        default:
            .hidden
        }
    }

    private var stageScopePhase: DotScopePhase {
        switch dictation.phase {
        case .recording:
            .recording
        case .transcribing:
            .processing
        case .preparingModel, .requestingPermission:
            .hidden
        case .failed:
            .failed
        case .modelRequired, .ready:
            .idle
        }
    }

    private var setupStepsLeft: Int {
        // The Jaro key's own model counts: Ready means dictation works in other apps.
        setupMonitor.stepsLeft(modelReady: dictation.isModelReady && keyboardSpeech.isReady)
    }

    private var hasTranscript: Bool {
        !dictation.transcript.isEmpty
    }

    // MARK: - Standalone App

    private var standaloneView: some View {
        NavigationStack(path: $settingsPath) {
            homeView
                .navigationTitle("Jaro")
                .toolbar(.hidden, for: .navigationBar)
                .navigationDestination(for: SettingsPage.self) { page in
                    settingsPage(page)
                }
        }
        .onChange(of: openPage.wrappedValue, initial: true) { _, page in
            guard let page else { return }
            settingsPath = [page]
            openPage.wrappedValue = nil
        }
        .tint(JaroTheme.textBase)
        .sheet(isPresented: $showSetup) {
            SetupSheet(dictation: dictation, monitor: setupMonitor, keyboardSpeech: keyboardSpeech)
        }
        .sheet(isPresented: $showWhatsNew) {
            WhatsNewSheet()
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .active {
                setupMonitor.refresh()
            }
        }
        // While Home or its setup sheet shows, once a second: what changes with Jaro still in
        // front (the keyboard's Allow Paste flag, keyboards added from Settings beside it in
        // Split View) has no notification of its own.
        .task(id: setupIsShowing) {
            while setupIsShowing, !Task.isCancelled {
                setupMonitor.refresh()
                try? await Task.sleep(for: .seconds(1))
            }
        }
        .onChange(of: settingsPath) { _, path in
            if path.isEmpty { dictationOpensAtSpeechModel = false }
        }
    }

    private var setupIsShowing: Bool {
        scenePhase == .active && (settingsPath.isEmpty || showSetup)
    }

    /// Fits one screen: the header and its status line, Dictate, and the four pages.
    private var homeView: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                VStack(alignment: .leading, spacing: 2) {
                    headerRow
                    SetupStatusRow(stepsLeft: setupStepsLeft) {
                        showSetup = true
                    }
                }

                stageBar

                if hasTranscript {
                    transcriptCard
                        .transition(.opacity.combined(with: .scale(scale: 0.98)))
                }

                if case .failed(let message) = dictation.phase {
                    errorBanner(message, offer: dictation.languageOffer)
                        .transition(.opacity.combined(with: .scale(scale: 0.98)))
                } else if let notice = dictation.languageNotice {
                    noticeBanner(notice)
                        .transition(.opacity.combined(with: .scale(scale: 0.98)))
                }

                // Experiments › Multilingual model: its download or load, beside dictation.
                MultilingualModelStatus(
                    download: dictation.multilingualDownload,
                    retry: { dictation.retryMultilingualParakeet() },
                    turnOff: { dictation.turnOffMultilingualParakeet() },
                    useMobileData: { dictation.useMobileDataForMultilingualParakeet() }
                )

                SpeechModelHomeCard(download: KeyboardParakeetDownload.shared, open: {
                    dictationOpensAtSpeechModel = true
                    settingsPath = [.dictation]
                })

                if setupMonitor.needsAllowPasteSetting {
                    AllowPasteBanner(
                        openSettings: {
                            if let url = URL(string: UIApplication.openSettingsURLString) {
                                openURL(url)
                            }
                        },
                        dismiss: { setupMonitor.dismissAllowPasteSetting() }
                    )
                    .transition(.opacity.combined(with: .scale(scale: 0.98)))
                }

                SettingsCard {
                    ForEach(Array(SettingsPage.allCases.enumerated()), id: \.element) { index, page in
                        if index > 0 {
                            SettingsDivider(leading: 50)
                        }
                        NavigationLink(value: page) {
                            SettingsLinkLabel(title: page.title, icon: page.icon)
                        }
                        .buttonStyle(.plain)
                    }
                }
                .padding(.top, 8)

                SettingsCard {
                    Button {
                        if let url = URL(string: UIApplication.openSettingsURLString) {
                            openURL(url)
                        }
                    } label: {
                        SettingsLinkLabel(title: String(localized: "iOS Settings"), icon: "gearshape", trailingIcon: "arrow.up.right")
                    }
                    .buttonStyle(.plain)

                    SettingsDivider(leading: 50)

                    Button {
                        OnboardingProgress.save(.setup)
                        onboardingPage = .setup
                    } label: {
                        SettingsLinkLabel(title: String(localized: "Run setup again"), icon: "arrow.counterclockwise")
                    }
                    .buttonStyle(.plain)

                    if WhatsNew.isAvailable(in: WhatsNew.appVersion) {
                        SettingsDivider(leading: 50)

                        Button(action: openWhatsNew) {
                            SettingsLinkLabel(title: String(localized: "What’s New"), icon: "sparkles")
                        }
                        .buttonStyle(.plain)
                    }
                }

                // The privacy policy link App Review 5.1.1(i) asks for, with support and the
                // licence notices.
                SettingsCard {
                    Button {
                        SafariSheet.present(JaroLinks.privacyPolicy)
                    } label: {
                        SettingsLinkLabel(title: String(localized: "Privacy policy"), icon: "hand.raised", trailingIcon: "arrow.up.right")
                    }
                    .buttonStyle(.plain)

                    SettingsDivider(leading: 50)

                    Button {
                        SafariSheet.present(JaroLinks.support)
                    } label: {
                        SettingsLinkLabel(title: String(localized: "Support"), icon: "questionmark.circle", trailingIcon: "arrow.up.right")
                    }
                    .buttonStyle(.plain)


                    SettingsDivider(leading: 50)

                    Button {
                        showAcknowledgements = true
                    } label: {
                        SettingsLinkLabel(title: String(localized: "Acknowledgements"), icon: "doc.text")
                    }
                    .buttonStyle(.plain)
                    .sheet(isPresented: $showAcknowledgements) {
                        AcknowledgementsView()
                    }
                }
            }
            .frame(maxWidth: 500)
            .padding(.horizontal, 20)
            .padding(.top, 14)
            .padding(.bottom, 28)
            .frame(maxWidth: .infinity)
            .animation(JaroMotion.stageAnimation(reduceMotion: reduceMotion), value: appStageMode)
            .animation(JaroMotion.settleAnimation(reduceMotion: reduceMotion), value: dictation.keyboardSessionEnabled)
            .animation(JaroMotion.settleAnimation(reduceMotion: reduceMotion), value: hasTranscript)
            .animation(JaroMotion.settleAnimation(reduceMotion: reduceMotion), value: setupStepsLeft)
            .animation(JaroMotion.settleAnimation(reduceMotion: reduceMotion), value: setupMonitor.needsAllowPasteSetting)
        }
        .scrollBounceBehavior(.basedOnSize)
        .scrollDismissesKeyboard(.interactively)
        .background(JaroTheme.bgDeep.ignoresSafeArea())
    }

    @ViewBuilder
    private func settingsPage(_ page: SettingsPage) -> some View {
        switch page {
        case .dictation:
            DictationSettingsPage(dictation: dictation, opensAtSpeechModel: dictationOpensAtSpeechModel)
        case .keyboard:
            KeyboardSettingsPage(
                fullAccessOn: setupMonitor.fullAccessOn,
                needsAllowPasteSetting: setupMonitor.needsAllowPasteSetting,
                onDismissAllowPasteSetting: { setupMonitor.dismissAllowPasteSetting() }
            )
        case .privacy:
            PrivacySettingsPage()
        case .experiments:
            ExperimentsSettingsPage()
        }
    }

    private var headerRow: some View {
        let showRecordingPill = appStageMode == .recording
        let showWarmPill = appStageMode != .recording
            && appStageMode != .transcribing
            && dictation.keyboardSessionEnabled

        return HStack(alignment: .center, spacing: 9) {
            JaroMarkView(
                size: 20,
                color: showRecordingPill ? JaroTheme.warmPearl : JaroTheme.textBase
            )

            Text("Jaro")
                .font(.system(size: 17, weight: .semibold))
                .tracking(-0.2)
                .foregroundStyle(JaroTheme.textBase)

            Spacer()

            ZStack(alignment: .trailing) {
                HStack(spacing: 6) {
                    JaroStatusDot(color: JaroTheme.danger, size: 6.5)
                    AppRecordingClockLabel(dictation: dictation)
                }
                .padding(.horizontal, 10)
                .frame(height: 28)
                .background(Color.white.opacity(0.07), in: Capsule())
                .jaroTrayReveal(showRecordingPill, reduceMotion: reduceMotion, offsetY: 2)

                Button {
                    withAnimation(JaroMotion.settleAnimation(reduceMotion: reduceMotion)) {
                        dictation.endWarmSession()
                    }
                } label: {
                    HStack(spacing: 6) {
                        JaroStatusDot(color: JaroTheme.warmMic, size: 6)
                        AppWarmRemainingLabel(dictation: dictation)
                    }
                    .padding(.horizontal, 10)
                    .frame(height: 28)
                    .background(Color.white.opacity(0.07), in: Capsule())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Turn off warm mic")
                .jaroTrayReveal(showWarmPill, reduceMotion: reduceMotion, offsetY: 2)
            }
        }
        .frame(height: 30)
    }

    private var stageBar: some View {
        let mode = appStageMode
        let showScope = stageScopePhase != .hidden
        let showRecordingControls = mode == .recording
        let showIdleTrigger = mode == .idle || mode == .failed
        let showPreparing = mode == .preparing
        let showPermission = mode == .permission
        let idleWidth: CGFloat = (dictation.phase == .modelRequired || mode == .failed) ? 90 : 96

        let leadInset: Float = showRecordingControls
            ? Float(Self.stageInset + Self.stageCancelWidth + 6)
            : 0.0
        let trailInset: Float = if showRecordingControls {
            Float(Self.stageInset + Self.stageDoneWidth + 6)
        } else if showIdleTrigger {
            Float(Self.stageInset + idleWidth + 6)
        } else {
            0.0
        }

        return ZStack {
            JaroRecessedWell(isDark: true)

            // Permanently mounted so phosphor trails and inset springs never reset mid-session.
            DotScopeView(
                phase: stageScopePhase,
                tuning: .bar(leadingInset: leadInset, trailingInset: trailInset, fade: 28.0, spacing: 3.5),
                drawPlate: false,
                loudnessProvider: { [weak dictation] in dictation?.loudnessDB ?? -120.0 }
            )
            .clipShape(Capsule())
            .opacity(showScope ? 1.0 : 0.0)
            .allowsHitTesting(false)

            HStack(spacing: 10) {
                Button {
                    withAnimation(JaroMotion.stageAnimation(reduceMotion: reduceMotion)) {
                        dictation.cancelCurrentJob()
                    }
                } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(JaroTheme.textMuted)
                        .frame(width: Self.stageCancelWidth, height: Self.stageControlHeight)
                        .background(Color.white.opacity(0.085), in: Circle())
                        .frame(minWidth: 44, minHeight: Self.stageWellHeight, alignment: .leading)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Cancel")
                .jaroControlReveal(
                    showRecordingControls,
                    reduceMotion: reduceMotion,
                    scale: 0.90,
                    blur: 2.5,
                    anchor: .leading
                )

                Spacer(minLength: 0)

                Button {
                    withAnimation(JaroMotion.stageAnimation(reduceMotion: reduceMotion)) {
                        dictation.finishRecording()
                    }
                } label: {
                    Text("Done")
                        .font(.system(size: 15, weight: .semibold))
                        .foregroundStyle(JaroTheme.textBase)
                        .frame(width: Self.stageDoneWidth, height: Self.stageControlHeight)
                        .background(Color.white.opacity(0.15), in: Capsule())
                        .frame(minHeight: Self.stageWellHeight, alignment: .trailing)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .jaroControlReveal(
                    showRecordingControls,
                    reduceMotion: reduceMotion,
                    scale: 0.90,
                    blur: 2.5,
                    anchor: .trailing
                )
            }
            .padding(.horizontal, Self.stageInset)

            HStack(spacing: 12) {
                Text(dictation.modelPreparation.detail)
                    .font(.system(size: 13, weight: .medium))
                    .foregroundStyle(JaroTheme.textMuted)
                    .lineLimit(1)
                    .minimumScaleFactor(0.85)
                    .layoutPriority(1)
                ProgressView(value: dictation.modelPreparation.fractionCompleted)
                    .tint(JaroTheme.textBase)
            }
            .padding(.horizontal, 18)
            .jaroControlReveal(showPreparing, reduceMotion: reduceMotion, scale: 0.96, blur: 2.0)

            Text("Allow microphone access…")
                .font(.system(size: 13, weight: .medium))
                .foregroundStyle(JaroTheme.textMuted)
                .jaroControlReveal(showPermission, reduceMotion: reduceMotion, scale: 0.96, blur: 2.0)

            Button {
                withAnimation(JaroMotion.stageAnimation(reduceMotion: reduceMotion)) {
                    dictation.performPrimaryAction()
                }
            } label: {
                HStack(spacing: 0) {
                    Spacer(minLength: 0)
                    HStack(spacing: 6) {
                        Image(systemName: primaryActionIcon)
                            .font(.system(size: 13, weight: .medium))
                            .foregroundStyle(JaroTheme.textMuted)
                        Text(primaryActionLabel)
                            .font(.system(size: 15, weight: .medium))
                            .foregroundStyle(JaroTheme.textBase)
                    }
                    .frame(width: idleWidth, height: Self.stageControlHeight)
                    .background(Color.white.opacity(0.09), in: Capsule())
                }
                .padding(.horizontal, Self.stageInset)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .contentShape(Capsule())
            }
            .buttonStyle(.plain)
            .jaroControlReveal(
                showIdleTrigger,
                reduceMotion: reduceMotion,
                scale: 0.92,
                blur: 2.5,
                anchor: .trailing
            )
        }
        .frame(height: Self.stageWellHeight)
        .clipShape(Capsule())
    }

    private var transcriptCard: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(dictation.transcript)
                .font(.system(size: 17))
                .lineSpacing(3)
                .foregroundStyle(JaroTheme.textBase)
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)

            HStack(spacing: 6) {
                Spacer()

                Button(dictation.copied ? String(localized: "Copied") : String(localized: "Copy")) {
                    dictation.copyTranscript()
                }
                .font(.system(size: 13, weight: .medium))
                .foregroundStyle(dictation.copied ? JaroTheme.success : JaroTheme.textBase)
                .padding(.horizontal, 12)
                .frame(height: 28)
                .background(Color.white.opacity(0.09), in: Capsule())

                Button("Clear") {
                    withAnimation(JaroMotion.settleAnimation(reduceMotion: reduceMotion)) {
                        dictation.clearTranscript()
                    }
                }
                .font(.system(size: 13, weight: .medium))
                .foregroundStyle(JaroTheme.textMuted)
                .padding(.horizontal, 12)
                .frame(height: 28)
                .background(Color.white.opacity(0.055), in: Capsule())
            }
            .buttonStyle(.plain)
        }
        .padding(16)
        .background(
            JaroTheme.bgBase,
            in: RoundedRectangle(cornerRadius: JaroTheme.cardRadius, style: .continuous)
        )
    }

    // MARK: - Cold-Start Handoff Screen (unified bar + home-indicator swipe cue)

    private var keyboardHandoffView: some View {
        GeometryReader { geo in
            let bottomInset: CGFloat = Self.simulatesHomeButtonDevice ? 0 : geo.safeAreaInsets.bottom
            let hasHomeIndicator = bottomInset > 0

            let mode = appStageMode
            let showScope = handoffScopePhase != .hidden
            let showRecordingControls = mode == .recording
            let showFailedRetry = mode == .failed
            let showPreparing = mode == .preparing
            let status = handoffStatusLine
            let showHomeSwipeCue = hasHomeIndicator && (showRecordingControls || dictation.keyboardSessionEnabled)

            let handoffWellHeight: CGFloat = 52
            let handoffControlHeight: CGFloat = 38
            let handoffInset: CGFloat = 7
            let handoffCancelWidth: CGFloat = 38
            let handoffDoneWidth: CGFloat = 74
            let leadInset: Float = showRecordingControls
                ? Float(handoffInset + handoffCancelWidth + 6)
                : 0.0
            let trailInset: Float = showRecordingControls
                ? Float(handoffInset + handoffDoneWidth + 6)
                : 0.0

            ZStack(alignment: .bottom) {
                VStack(spacing: 0) {
                    HStack(alignment: .center, spacing: 9) {
                        JaroMarkView(
                            size: 20,
                            color: showRecordingControls ? JaroTheme.warmPearl : JaroTheme.textBase
                        )

                        Text("Jaro")
                            .font(.system(size: 17, weight: .semibold))
                            .tracking(-0.2)
                            .foregroundStyle(JaroTheme.textBase)

                        Spacer()

                        Button("Settings") {
                            openedFromKeyboard = false
                        }
                        .font(.system(size: 13, weight: .medium))
                        .foregroundStyle(JaroTheme.textMuted)
                        .padding(.horizontal, 12)
                        .frame(height: 30)
                        .background(Color.white.opacity(0.07), in: Capsule())
                        .buttonStyle(.plain)
                    }

                    Spacer()

                    // Centered unified dictation stage platter
                    VStack(spacing: 14) {
                        ZStack {
                            HStack(spacing: 6) {
                                JaroStatusDot(color: JaroTheme.danger, size: 6.5)
                                AppRecordingClockLabel(dictation: dictation)
                            }
                            .padding(.horizontal, 11)
                            .frame(height: 26)
                            .background(Color.white.opacity(0.06), in: Capsule())
                            .jaroTrayReveal(showRecordingControls, reduceMotion: reduceMotion, offsetY: 2)

                            Text(status ?? " ")
                                .font(.system(size: 15, weight: .medium))
                                .foregroundStyle(JaroTheme.textMuted)
                                .multilineTextAlignment(.center)
                                .lineLimit(2)
                                .jaroTrayReveal(!showRecordingControls && status != nil, reduceMotion: reduceMotion, offsetY: 2)
                        }
                        .frame(minHeight: 28)

                        ZStack {
                            ZStack {
                                JaroRecessedWell(isDark: true)

                                DotScopeView(
                                    phase: handoffScopePhase,
                                    tuning: .bar(leadingInset: leadInset, trailingInset: trailInset, fade: 30.0, spacing: 3.5),
                                    drawPlate: false,
                                    loudnessProvider: { [weak dictation] in dictation?.loudnessDB ?? -120.0 }
                                )
                                .clipShape(Capsule())
                                .allowsHitTesting(false)

                                HStack(spacing: 10) {
                                    Button {
                                        withAnimation(JaroMotion.stageAnimation(reduceMotion: reduceMotion)) {
                                            dictation.cancelCurrentJob()
                                        }
                                    } label: {
                                        Image(systemName: "xmark")
                                            .font(.system(size: 13, weight: .semibold))
                                            .foregroundStyle(JaroTheme.textMuted)
                                            .frame(width: handoffCancelWidth, height: handoffControlHeight)
                                            .background(Color.white.opacity(0.085), in: Circle())
                                            .frame(minWidth: 44, minHeight: handoffWellHeight, alignment: .leading)
                                            .contentShape(Rectangle())
                                    }
                                    .buttonStyle(.plain)
                                    .accessibilityLabel("Cancel")
                                    .jaroControlReveal(
                                        showRecordingControls,
                                        reduceMotion: reduceMotion,
                                        scale: 0.90,
                                        blur: 2.5,
                                        anchor: .leading
                                    )

                                    Spacer(minLength: 0)

                                    Button {
                                        withAnimation(JaroMotion.stageAnimation(reduceMotion: reduceMotion)) {
                                            dictation.finishRecording()
                                        }
                                    } label: {
                                        Text("Done")
                                            .font(.system(size: 15, weight: .semibold))
                                            .foregroundStyle(JaroTheme.textBase)
                                            .frame(width: handoffDoneWidth, height: handoffControlHeight)
                                            .background(Color.white.opacity(0.15), in: Capsule())
                                            .frame(minHeight: handoffWellHeight, alignment: .trailing)
                                            .contentShape(Rectangle())
                                    }
                                    .buttonStyle(.plain)
                                    .jaroControlReveal(
                                        showRecordingControls,
                                        reduceMotion: reduceMotion,
                                        scale: 0.90,
                                        blur: 2.5,
                                        anchor: .trailing
                                    )
                                }
                                .padding(.horizontal, handoffInset)
                            }
                            .frame(maxWidth: .infinity)
                            .frame(height: handoffWellHeight)
                            .clipShape(Capsule())
                            .jaroControlReveal(showScope, reduceMotion: reduceMotion, scale: 0.96, blur: 0.0)

                            VStack(spacing: 12) {
                                ProgressView(value: dictation.modelPreparation.fractionCompleted)
                                    .tint(JaroTheme.textBase)
                                    .frame(maxWidth: 200)
                                    .jaroControlReveal(showPreparing, reduceMotion: reduceMotion, scale: 0.96, blur: 2.0)

                                Button("Try again") {
                                    withAnimation(JaroMotion.stageAnimation(reduceMotion: reduceMotion)) {
                                        dictation.prepareModel()
                                    }
                                }
                                .font(.system(size: 15, weight: .semibold))
                                .foregroundStyle(JaroTheme.textBase)
                                .padding(.horizontal, 18)
                                .frame(height: 36)
                                .background(Color.white.opacity(0.15), in: Capsule())
                                .buttonStyle(.plain)
                                .jaroControlReveal(showFailedRetry, reduceMotion: reduceMotion, scale: 0.94, blur: 2.5)
                            }
                            .jaroControlReveal(showPreparing || showFailedRetry, reduceMotion: reduceMotion, scale: 0.96, blur: 2.5)
                        }
                        .frame(minHeight: handoffWellHeight)
                    }
                    .frame(maxWidth: .infinity)

                    Spacer()
                }
                .frame(maxWidth: 500)
                .padding(.horizontal, 20)
                .padding(.top, 14)
                .frame(maxWidth: .infinity, maxHeight: .infinity)

                // Full-bottom-width Home-Indicator return cue (21 pt flush with screen bottom => center 10.5 pt
                // above bottom edge, aligned dead-on the iOS Home Indicator pill across the full screen width).
                if hasHomeIndicator {
                    VStack(spacing: 3) {
                        Text("Swipe bar to return")
                            .font(.system(size: 11.5, weight: .medium))
                            .tracking(0.1)
                            .foregroundStyle(JaroTheme.textFaint)
                            .opacity(showHomeSwipeCue ? 1 : 0)

                        DotSwipeCueView(isActive: showHomeSwipeCue)
                            .frame(width: geo.size.width, height: 21)
                    }
                    .allowsHitTesting(false)
                    .offset(y: bottomInset)
                }
            }
            .animation(JaroMotion.stageAnimation(reduceMotion: reduceMotion), value: mode)
            .animation(JaroMotion.settleAnimation(reduceMotion: reduceMotion), value: showHomeSwipeCue)
        }
        .persistentSystemOverlays(.hidden)
    }

    // MARK: - Pieces

    /// `offer`: a language (BCP 47) that works here, when the one chosen doesn't yet.
    private func errorBanner(_ message: String, offer: String? = nil) -> some View {
        HStack(spacing: 10) {
            Image(systemName: "exclamationmark.circle.fill")
                .font(.system(size: 15))
                .foregroundStyle(JaroTheme.danger)
            Text(message)
                .font(.system(size: 13))
                .foregroundStyle(JaroTheme.textBase)
            Spacer(minLength: 0)
            if let offer {
                Button("Use \(SpeechModelUnavailable.interfaceName(offer))") {
                    dictation.useOfferedLanguage()
                }
                .font(.system(size: 13, weight: .medium))
                .foregroundStyle(JaroTheme.textBase)
                .padding(.horizontal, 12)
                .frame(height: 28)
                .background(Color.white.opacity(0.09), in: Capsule())
                .buttonStyle(.plain)
                .fixedSize()
            }
        }
        .padding(14)
        .background(
            JaroTheme.dangerSurface,
            in: RoundedRectangle(cornerRadius: 14, style: .continuous)
        )
    }

    private func noticeBanner(_ message: String) -> some View {
        HStack(spacing: 10) {
            Image(systemName: "info.circle.fill")
                .font(.system(size: 15))
                .foregroundStyle(JaroTheme.textMuted)
            Text(message)
                .font(.system(size: 13))
                .foregroundStyle(JaroTheme.textBase)
            Spacer(minLength: 0)
        }
        .padding(14)
        .background(
            Color.white.opacity(0.055),
            in: RoundedRectangle(cornerRadius: 14, style: .continuous)
        )
    }

    private var primaryActionLabel: String {
        dictation.primaryActionPreparesModel ? String(localized: "Set up") : String(localized: "Dictate")
    }

    private var primaryActionIcon: String {
        dictation.primaryActionPreparesModel ? "arrow.down" : "mic.fill"
    }

    private var handoffStatusLine: String? {
        if let notice = dictation.handoffNotice {
            return notice
        }
        switch dictation.phase {
        case .failed(let message):
            return message
        case .requestingPermission:
            return String(localized: "Allow microphone access")
        case .preparingModel:
            return dictation.modelPreparation.detail
        case .transcribing:
            return String(localized: "Transcribing…")
        case .ready where dictation.keyboardSessionEnabled:
            return String(localized: "Ready")
        default:
            return nil
        }
    }
}

#Preview {
    ContentView(
        dictation: DictationController.shared,
        openedFromKeyboard: .constant(false),
        showSetup: .constant(false)
    )
}
