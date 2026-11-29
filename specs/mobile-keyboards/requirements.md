# Mobile keyboard requirements

## Introduction

Bring the native Jaro keyboards and on-device dictation to iPhone, iPad, and Android. Preserve existing keyboards, dictation workflows, and user settings as these apps gain new capabilities.

## Requirements

### Requirement 1. Native keyboards and local dictation

**User Story:** As a mobile user, I want to type or dictate in other apps so I can use Jaro wherever the OS allows a third-party keyboard.

#### Acceptance Criteria

1. WHEN a user installs Jaro on a supported device, Jaro SHALL guide them through keyboard selection and applicable microphone and speech permissions.
2. WHEN the user selects the keyboard, Jaro SHALL provide supported layouts, typing assistance, vocabulary, dictation controls, and applicable opt-in experiments, including iPad layouts and accessibility behavior.
3. WHEN a required model is ready, the supported speech path SHALL run on device. WHEN permissions, model availability, or device capability change, Jaro SHALL present the applicable recovery path.
4. WHEN the user installs an update over Jaro, compatible settings and vocabulary SHALL be retained.
5. WHEN an eligible update is available for the sideloaded Android preview, Jaro SHALL offer the download through the browser. In Google Play builds, the store SHALL manage updates.

### Requirement 2. Jaro identity and distribution

**User Story:** As a Jaro user, I want recognizable, installable packages and clear instructions so I can find the right version for my device.

#### Acceptance Criteria

1. THE apps SHALL use Jaro branding, package identifiers, support links, and signing. Copied source, model, and data artifacts SHALL keep applicable notices.
2. THE distribution instructions SHALL cover the iOS app and extensions, the Android APK and AAB, compatible devices, on-device data, model downloads, and upgrade checks.
3. THE public availability claims SHALL match the signed artifacts and physical-device checks that exist for each platform.
4. THE mobile release work SHALL preserve the desktop release paths.

### Requirement 3. Optional multilingual Rumble2 Flash

**User Story:** As a mobile user who dictates in multiple languages, I want to try Rumble2 Flash on my device while retaining the existing speech engine as my default.

#### Acceptance Criteria

1. WHEN a build includes the Rumble2 Flash runtime, Jaro SHALL offer an optional model download and keep the selection off by default. Jaro SHALL verify the exact downloaded weights before loading them.
2. WHEN the optional model is installed, enabled, and eligible for a take, Jaro SHALL run multilingual inference on the device and return the transcript through its existing dictation path.
3. IF the optional model is unavailable, the device is low on memory, the take exceeds the supported duration, or recognition fails, Jaro SHALL use the existing speech engine with the original take. A canceled or superseded take SHALL never be inserted.
4. WHEN using Rumble2 Flash on iPhone or iPad, Jaro SHALL run it in the containing app. The keyboard SHALL retain its existing typing and supported on-device speech paths.
5. BEFORE distributing a build with the option, verify offline dictation and keyboard handoff, latency, memory pressure, and battery use on supported physical devices. Android release packages SHALL support 16 KiB memory pages.
