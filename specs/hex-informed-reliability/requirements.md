# Requirements for Jaro reliability improvements

## Introduction

Improve dictation and meeting reliability using the Hex `5a9d956cb..eaa615987` changes as reference. Use Jaro `bc278466` and the behavior of the installed Jaro 0.0.17 Mac build as the compatibility baselines. Prioritize the failures that lose words, insert the wrong clipboard contents, or interrupt a recording. Follow with measured performance and mobile improvements.

## Glossary

- **Release tail** — the short span of audio captured after the dictation shortcut is released.
- **Original tracks** — the saved mix and the microphone and system WAVs when present.
- **Pending transcript** — a saved recording whose final speech decode has yet to produce a usable transcript.

## Requirements

### Requirement 1 — Capture the whole take

**User Story:** As a dictation user, I want Jaro’s cue and transcript to match the audio it actually captured.

#### Acceptance Criteria

1. WHEN an explicitly selected Bluetooth microphone switches profiles, Jaro SHALL play its start cue once usable input arrives, with a bounded wait for a quiet working stream. Cancelled, superseded, failed, or stopped takes SHALL emit no late cue.
2. WHEN a real final word straddles release or follows a preview chunk, the final dictation SHALL include it. Quiet room noise and the start or stop cue alone SHALL produce no insertion. Built-in and wired inputs, warm pre-roll, rapid consecutive takes, and the existing Bluetooth avoidance preference SHALL retain their behavior.
3. WHEN using standard cleanup, Jaro SHALL preserve spoken wording, repetitions with meaning, names, numbers, negations, and explicit vocabulary. Raw dictation and user-selected rewrites and replacements SHALL retain their current semantics and ordering.

### Requirement 2 — Insert once and keep recovery available

**User Story:** As a dictation user, I want my text to reach the intended app and my clipboard and saved dictations to stay intact.

#### Acceptance Criteria

1. WHEN a macOS editor reads a paste late, it SHALL receive the dictated text once. Jaro SHALL restore the supported clipboard items and formats only while it still owns the temporary clipboard. Secure input, changed focus, missing permissions, Copy and Paste Last SHALL follow their existing contracts.
2. WHEN a typical accepted take is ready, insertion and command output SHALL proceed during slow History storage. Jaro SHALL keep Paste Last available, preserve accepted take order, obey History Off, Clear, and retention, and report durable write failures. Normal quit and Restart to Update SHALL safely drain accepted History work.

### Requirement 3 — Keep recordings usable through interruption

**User Story:** As a meeting recorder, I want my audio, notes, and transcript to survive device changes and temporary failures.

#### Acceptance Criteria

1. WHEN Phone, FaceTime, or an installed Google Meet app has positive evidence of a call, Jaro SHALL associate it with the right provider. A brief detection or audio-route loss SHALL keep the same recording active. A confirmed call end SHALL keep the existing automatic-stop behavior. A stale completion or stop request SHALL affect only its own recording.
2. WHEN final transcription fails or returns empty after usable speech was captured, the same session SHALL remain playable with its original tracks, notes, and any usable live transcript. Retry or restart SHALL resume the existing recovery path without duplicating the session or replacing user edits. A genuinely silent capture SHALL follow the existing silent-recording policy.

### Requirement 4 — Qualify optional improvements separately

**User Story:** As a Jaro user, I want optional speed and typing improvements to earn their place without changing my existing setup.

#### Acceptance Criteria

1. Candidate speech models, shorter live chunks, AirPods modes, and contextual swipe ranking SHALL keep the current defaults and saved preferences during evaluation. Any candidate offered to users SHALL use the current path when the candidate is disabled or unavailable.
2. Mobile reliability changes SHALL preserve selection and undo, password-field isolation, fast repeated Delete, keyboard app handoff, offline dictation, and existing settings. Media recovery SHALL work after success, cancellation, error, and interruption.
3. WHEN long Annotate narration is evaluated for incremental transcription, the candidate SHALL preserve saved media, marked frames, timestamp alignment, export compatibility, and delivery to the chosen destination. Foreground dictation SHALL remain responsive during capture.

### Requirement 5 — Verify compatibility before release

**User Story:** As someone upgrading Jaro, I want my existing data and workflows to remain usable.

#### Acceptance Criteria

1. An installed-version upgrade and rollback rehearsal SHALL use a disposable copy of an existing library and preserve settings, permissions, saved recordings and notes, History, cached models, and workspace drafts. Existing CLI, SDK, export, and recovery callers SHALL continue to work.
2. Every shipped change SHALL pass the affected automated fixtures and its installed-platform smoke check. Release decisions about Bluetooth behavior, paste timing, and mobile keyboard behavior SHALL include physical-device evidence. Offline capture and inference SHALL remain available with already-installed models.
