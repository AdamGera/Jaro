import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import desktop.mac_bridge as mac_bridge


class MacBridgeLiveToggleTests(unittest.IsolatedAsyncioTestCase):
    async def test_meeting_controls_reject_stale_ids_and_scope_dictation_exclusion(self):
        with TemporaryDirectory() as directory:
            bridge = mac_bridge.MacBridge(Path(directory), SimpleNamespace())
            take = SimpleNamespace(state={"meeting": "new"}, started=True, finished=False,
                                   child=SimpleNamespace(returncode=None), command=AsyncMock())
            bridge.captures["recording"] = take
            for meeting, action in [("old", "pause"), ("new", "stop"), ("new", "include")]:
                with self.assertRaises(ValueError):
                    await bridge.meeting_control({"meeting": meeting, "action": action})
            await bridge.set_dictation_exclusion(True)
            take.command.assert_not_called()
            take.state["excludeDictation"] = True
            await bridge.meeting_control({"meeting": "new", "action": "mute"})
            await bridge.set_dictation_exclusion(True)
            await bridge.set_dictation_exclusion(False)
            take.finished = True
            await bridge.set_dictation_exclusion(True)
            self.assertEqual([c.args[0] for c in take.command.await_args_list], ["mute", "exclude", "include"])

    async def test_export_a_session_image_uses_the_native_save_panel_and_preserves_the_library(self):
        from annotation_assets import staged_annotation_paths
        from screen_contact_sheet import frame_png

        with TemporaryDirectory() as directory:
            root = Path(directory)
            bridge = mac_bridge.MacBridge(root, SimpleNamespace())
            bridge.root = root / "library"
            library = mac_bridge.SessionStore(bridge.root)
            source = root / "capture.mp4"
            source.write_bytes(b"original video")
            assets = staged_annotation_paths(source)
            assets["manifest"].write_text("{}")
            still = frame_png(1, 1, b"\xff\x00\x00")
            assets["contact-sheet"].write_bytes(still)
            assets["frame-01"].write_bytes(still)
            key, video = library.create(source, "Capture", "video/mp4", {
                "recording": False, "diarization": False, "languageHints": ["en"],
            }, 2, annotation={"version": 1, "source": "display", "frames": [0.8],
                              "keyframes": [1], "strokeCount": 0})
            bridge.api = AsyncMock(return_value=library.get(key))
            bridge.dialog = AsyncMock(return_value={"path": None})
            request = {"id": key, "kind": "session-image", "frame": "frame-01"}
            bridge.connected = True
            self.assertIsNone(await bridge.dispatch("jard.export", request))
            bridge.dialog.assert_awaited_once_with("save", "Jaro image.png")
            bridge.dialog.return_value = {"path": str(video)}
            with self.assertRaisesRegex(ValueError, "outside the session library"):
                await bridge.dispatch("jard.export", request)
            saved = root / "export.png"
            bridge.dialog.return_value = {"path": str(saved)}
            self.assertEqual(await bridge.dispatch("jard.export", request), {"saved": True})
            self.assertEqual(saved.read_bytes(), still)
            self.assertEqual(video.read_bytes(), b"original video")
            self.assertEqual((video.parent / "frame-01.png").read_bytes(), still)
            from base64 import b64encode
            composite = frame_png(1, 1, b"\x00\x00\xff")
            self.assertEqual(await bridge.dispatch("jard.export", {
                "id": key, "kind": "session-image", "composition": b64encode(composite).decode(),
            }), {"saved": True})
            self.assertEqual(saved.read_bytes(), composite)
            bridge.dialog.assert_awaited_with("save", "Jaro composition.png")
            other_location = root / "external captures"
            other_location.mkdir()
            with library.connection() as db:
                db.execute("INSERT INTO annotation_locations(id,folder) VALUES(?,?)", ("other", str(other_location)))
            link = other_location / "alias.png"
            link.symlink_to(saved)
            bridge.dialog.return_value = {"path": str(link)}
            with self.assertRaisesRegex(ValueError, "outside the session library"):
                await bridge.dispatch("jard.export", request)
            self.assertTrue(link.is_symlink())
            self.assertEqual(saved.read_bytes(), composite)
            bridge.dialog.return_value = {"path": str(other_location / "plain.png")}
            with self.assertRaisesRegex(ValueError, "outside the session library"):
                await bridge.dispatch("jard.export", request)
            bridge.dialog.reset_mock()
            with patch.object(mac_bridge, "open_image_preview", new_callable=AsyncMock) as opener:
                request["action"] = "open"
                self.assertEqual(await bridge.dispatch("jard.export", request), {"opened": True})
                opener.assert_awaited_once_with(bridge.root, "Jaro image.png", still)
                bridge.dialog.assert_not_awaited()
                opener.side_effect = OSError
                with self.assertRaisesRegex(ValueError, "open the image in Preview"):
                    await bridge.dispatch("jard.export", request)

            request["action"] = "reveal"
            with patch("desktop_file_dialog._file_manager_command", new_callable=AsyncMock) as launch, \
                    patch("desktop_file_dialog.sys", SimpleNamespace(platform="darwin")):
                launch.return_value = True
                self.assertEqual(await bridge.dispatch("jard.export", request), {"revealed": True})
                launch.assert_awaited_once_with("/usr/bin/open", "-R", video.parent / "frame-01.png")
                bridge.dialog.assert_not_awaited()
                launch.return_value = False
                with self.assertRaisesRegex(ValueError, "show the image in Finder"):
                    await bridge.dispatch("jard.export", request)
                self.assertEqual((video.parent / "frame-01.png").read_bytes(), still)

    async def test_meeting_output_bridge_keeps_the_saved_choice_during_disconnect_and_opt_out(self):
        with TemporaryDirectory() as temp:
            bridge = mac_bridge.MacBridge(Path(temp), SimpleNamespace())
            bridge.root = Path(temp)
            bridge.connected = True
            command = "jard.meetingOutput"
            devices = {"available": True, "outputs": [{"id": "usb", "label": "USB Audio", "default": False}]}
            with patch.object(mac_bridge, "run_helper", new_callable=AsyncMock) as helper:
                helper.side_effect = lambda *args: json.dumps(devices)
                self.assertFalse((await bridge.dispatch(command, {"action": "status"}))["enabled"])
                selected = await bridge.dispatch(command, {"action": "set", "enabled": True, "outputId": "usb"})
                self.assertEqual(selected["outputLabel"], "USB Audio")
                devices["outputs"].clear()
                disconnected = await bridge.dispatch(command, {"action": "status"})
                self.assertEqual((disconnected["outputId"], disconnected["outputs"]), ("usb", []))
                with self.assertRaisesRegex(ValueError, "playback device is unavailable"):
                    await bridge.dispatch(command, {"action": "set", "enabled": True, "outputId": "unknown"})
                disabled = await bridge.dispatch(command, {"action": "set", "enabled": False})
                self.assertEqual((disabled["enabled"], disabled["outputId"]), (False, "usb"))
                bridge.updating = True
                with self.assertRaisesRegex(ValueError, "preparing to restart"):
                    await bridge.dispatch(command, {"action": "set", "enabled": True})

    async def test_meeting_app_choice_stays_saved_when_the_app_exits(self):
        with TemporaryDirectory() as temp:
            bridge = mac_bridge.MacBridge(Path(temp), SimpleNamespace())
            bridge.root = Path(temp)
            bridge.connected = True
            command = "jard.meetingOutput"
            app = {"id": "app:example.call", "label": "Call app"}
            inventory = {"available": True, "outputs": [], "apps": [app]}
            with patch.object(mac_bridge, "run_helper", new_callable=AsyncMock) as helper:
                helper.side_effect = lambda *args: json.dumps(inventory)
                status = await bridge.dispatch(command, {"action": "status"})
                self.assertEqual(status["apps"], [app])
                saved = await bridge.dispatch(command, {"action": "set", "enabled": True, "outputId": app["id"]})
                self.assertEqual((saved["outputId"], saved["outputLabel"]), (app["id"], app["label"]))
                inventory["apps"] = []
                status = await bridge.dispatch(command, {"action": "status"})
                self.assertEqual((status["enabled"], status["outputId"], status["apps"]), (True, app["id"], []))
                with self.assertRaisesRegex(ValueError, "app is not playing audio"):
                    await bridge.dispatch(command, {"action": "set", "enabled": True, "outputId": "app:example.other"})

    async def test_meeting_output_can_recover_a_damaged_preference_without_widening_capture(self):
        with TemporaryDirectory() as temp:
            bridge = mac_bridge.MacBridge(Path(temp), SimpleNamespace())
            bridge.root = Path(temp)
            bridge.connected = True
            command = "jard.meetingOutput"
            path = mac_bridge.meeting_output.settings_path(bridge.root)
            inventory = {"available": True, "outputs": [], "apps": []}
            with patch.object(mac_bridge, "run_helper", new_callable=AsyncMock, return_value=json.dumps(inventory)):
                path.write_bytes(b"\xff")
                cold = await bridge.dispatch(command, {"action": "status"})
                self.assertEqual((cold["enabled"], cold["outputId"]), (False, ""))
                self.assertEqual(path.read_bytes(), b"\xff")

                path.write_text("1\napp:com.apple.avconferenced\navconferenced\n")
                selected = await bridge.dispatch(command, {"action": "status"})
                self.assertEqual((selected["enabled"], selected["outputId"], selected["outputLabel"]),
                                 (True, "app:com.apple.facetime", "FaceTime"))

                path.unlink()
                missing = await bridge.dispatch(command, {"action": "status"})
                self.assertEqual(missing, selected)
                path.write_bytes(b"1\nbroken")
                invalid = await bridge.dispatch(command, {"action": "status"})
                self.assertEqual(invalid, selected)
                bridge.read_meeting_output(path, restore_scope=True)
                self.assertEqual(path.read_text(), "1\napp:com.apple.facetime\nFaceTime\n")
                path.unlink()
                disabled = await bridge.dispatch(command, {"action": "set", "enabled": False})
                self.assertEqual((disabled["enabled"], disabled["outputId"]), (False, "app:com.apple.facetime"))
                self.assertEqual(path.read_text(), "0\napp:com.apple.facetime\nFaceTime\n")

    async def test_meeting_live_preview_continues_when_live_display_toggled_off(self):
        with TemporaryDirectory() as temp:
            wav = Path(temp) / "capture.wav"
            # 44-byte WAV header + 4 seconds of 48 kHz mono 16-bit PCM
            wav.write_bytes(b"\x00" * (44 + 2 * 4 * 48_000))

            bridge = mac_bridge.MacBridge(Path(temp), SimpleNamespace())
            meeting_id = str(uuid4())
            copy_state = {"through": 0, "changed": asyncio.Event()}
            take = mac_bridge.Capture(
                child=None,
                stage={"id": "stage-1", "path": str(wav)},
                marker=None,
                settings={"languageHints": ["en"]},
                state={"live": False, "meeting": meeting_id, "meetingTurns": [], "text": "", "segments": []},
                global_dictation=False,
                started=True,
                copy_state=copy_state,
            )

            preview_response = {
                "text": "hello meeting",
                "segments": [{"speaker": 0, "text": "hello meeting", "start": 0.0, "end": 4.0}],
            }
            emitted = []
            appended = []

            async def fake_api(method, path, **kwargs):
                self.assertEqual(method, "POST")
                self.assertIn("native/staging/stage-1/preview", path)
                return preview_response

            async def fast_sleep(_delay):
                if copy_state["through"] > 0:
                    raise asyncio.CancelledError()

            with (
                patch.object(bridge, "api", side_effect=fake_api) as api_mock,
                patch.object(mac_bridge, "emit", side_effect=lambda *a, **kw: emitted.append((a, kw))),
                patch.object(mac_bridge, "append_rolling", side_effect=lambda *a: appended.append(a)),
                patch.object(mac_bridge.asyncio, "sleep", side_effect=fast_sleep),
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await bridge.live_preview(take)

            api_mock.assert_awaited_once()
            self.assertEqual(len(appended), 1)
            self.assertEqual(copy_state["through"], 4 * 48_000)
            self.assertTrue(copy_state["changed"].is_set())
            self.assertEqual(take.state["text"], "hello meeting")
            self.assertEqual(len(take.state["meetingTurns"]), 1)
            self.assertTrue(any(args == ("preview",) for args, _ in emitted))

    async def test_menu_switches_only_installed_local_models(self):
        with TemporaryDirectory() as temp:
            bridge = mac_bridge.MacBridge(Path(temp), SimpleNamespace())
            bridge.connected = True
            status = {"model": "rumble", "cohereAvailable": True, "installed": ["cohere-nano"]}
            bridge.api = AsyncMock(return_value=status)
            response = await bridge.dispatch("jard.speechMenu", {})
            self.assertEqual(response, {"models": ["rumble", "cohere-nano"], "current": "rumble", "busy": False})
            with self.assertRaises(ValueError):
                await bridge.dispatch("jard.speechMenu", {"model": "cohere"})
            self.assertTrue(all(call.args[0] == "GET" for call in bridge.api.await_args_list))
            bridge.api = AsyncMock(side_effect=[status, {**status, "pending": "cohere-nano"},
                                                {**status, "model": "cohere-nano"}])
            response = await bridge.dispatch("jard.speechMenu", {"model": "cohere-nano"})
            self.assertEqual(response["current"], "cohere-nano")
            change = bridge.api.await_args_list[1]
            self.assertEqual(change.kwargs["headers"]["X-Jaro-Installed-Only"], "1")
            self.assertEqual(change.kwargs["json"], {"model": "cohere-nano"})

    async def test_only_successful_held_translations_are_eligible_for_playback(self):
        with TemporaryDirectory() as temp:
            bridge = mac_bridge.MacBridge(Path(temp), SimpleNamespace())
            bridge.connected = True
            for response in ({"text": "Bonjour."}, {"text": "   "}, None, ValueError("offline")):
                stage = str(uuid4())
                bridge.dictation_stages["capture"] = stage
                bridge.api = AsyncMock(side_effect=[{"text": "Hello."}, response, {}])
                with patch.object(mac_bridge, "write_event"):
                    result = await bridge.dispatch("jard.dictation", {
                        "id": stage, "action": "transcribe", "languages": ["en"], "holdTranslation": "fr",
                    })
                self.assertEqual(result["text"], "Hello.")
                self.assertNotIn("capture", bridge.dictation_stages)
                if response == {"text": "Bonjour."}:
                    self.assertEqual(result["processed"], "Bonjour.")
                    self.assertEqual(result["translationLanguage"], "fr")
                else:
                    self.assertNotIn("translationLanguage", result)
                    self.assertIn("translation failed", result["outputWarning"])
                    self.assertEqual(result.get("processed", result["text"]), "Hello.")

    async def test_speech_cleanup_keeps_the_original_transcript_in_the_native_result(self):
        text = "Um, I I booked Tuesday, no wait, Wednesday."
        rules = "default | cleanup-speech"
        with TemporaryDirectory() as temp:
            bridge = mac_bridge.MacBridge(Path(temp), SimpleNamespace())
            bridge.connected = True
            for languages, output in ((["en"], "I booked Wednesday."), ([], text), (["es"], text)):
                stage = str(uuid4())
                bridge.dictation_stages["capture"] = stage
                bridge.api = AsyncMock(side_effect=[{"text": text}, {}])
                with patch.object(mac_bridge, "write_event"):
                    result = await bridge.dispatch("jard.dictation", {
                        "id": stage, "action": "transcribe", "languages": languages, "outputProfile": {"rules": rules},
                    })
                self.assertEqual(result["text"], text)
                self.assertEqual(result["processed"], output)
                self.assertNotIn("capture", bridge.dictation_stages)

    async def test_empty_recording_distinguishes_stop_from_capture_failure(self):
        stopped = {"event": "finished", "reason": "Stopped"}
        missing = "No audio was captured. Check the selected source and its macOS permission."
        denied = "Microphone access is required."
        cases = [
            ([{"event": "openingAbandoned"}], "cancelled", {}),
            ([stopped], "cancelled", {}),
            ([], "error", {"message": missing}),
            ([{"event": "error", "message": denied, "permission": "mic"}],
             "error", {"message": denied, "permission": "mic"}),
            ([{"event": "error", "message": "Stopped", "permission": "system"}],
             "error", {"message": missing, "permission": "system"}),
        ]
        for received, event, fields in cases:
            with self.subTest(received=received), TemporaryDirectory() as temp:
                folder = Path(temp)
                bridge = mac_bridge.MacBridge(folder, SimpleNamespace())
                bridge.api = AsyncMock()
                bridge.submit = AsyncMock()
                bridge.live_preview = AsyncMock()
                bridge.reconcile_warm = AsyncMock()
                meeting = str(uuid4())
                path = folder / "capture.wav"
                path.write_bytes(bytes(44))
                with (folder / "capture.recording").open("w+b") as marker:
                    events = asyncio.Queue()
                    for message in [*received, {"event": "takeEnded"}]:
                        events.put_nowait(message)
                    take = mac_bridge.Capture(
                        child=SimpleNamespace(returncode=0), stage={"id": meeting, "path": str(path)},
                        marker=marker, settings={}, state={"mode": "both", "meeting": meeting, "warm": True},
                        global_dictation=False, warm_events=events,
                    )
                    bridge.captures["recording"] = take
                    with patch.object(mac_bridge, "emit") as emit, patch.object(mac_bridge, "write_event"):
                        await bridge.record_events("recording", take)
                    emit.assert_called_once_with(event, meeting=meeting, **fields)
                    self.assertEqual(take.meeting_error, fields.get("message"))
                    self.assertNotIn("recording", bridge.captures)
                    self.assertTrue(marker.closed)
                    bridge.api.assert_awaited_once_with("DELETE", "native/staging/" + meeting)
                    bridge.submit.assert_not_awaited()

    async def test_combined_session_reports_each_missing_source_and_still_saves(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / str(uuid4())
            path.write_bytes(b"\x00" * (44 + 2 * 48_000))
            marker = path.with_suffix(".recording")
            marker.touch()
            bridge = mac_bridge.MacBridge(Path(temp), SimpleNamespace())
            events = asyncio.Queue()
            capture = {"mode": "both", "warm": True}
            with marker.open("r+b") as claim:
                take = mac_bridge.Capture(
                    child=SimpleNamespace(returncode=0), stage={"id": path.name, "path": str(path)},
                    marker=claim, settings={}, state=capture, global_dictation=False, warm_events=events,
                )
                bridge.captures["recording"] = take
                for event in [
                    {"event": "started", "microphone": "Unavailable", "microphoneAvailable": False,
                     "microphonePermissionDenied": True},
                    {"event": "meetingSystemAudio", "available": True},
                    {"event": "sourceChanged", "microphone": "Built-in", "microphoneAvailable": True, "message": "Recording"},
                    {"event": "meetingSystemAudio", "available": False},
                    {"event": "sourceChanged", "microphone": "Unavailable", "microphoneAvailable": False, "message": "Disconnected"},
                    {"event": "meetingSystemAudio", "available": True},
                    {"event": "sourceChanged", "microphone": "Built-in", "microphoneAvailable": True, "message": "Recording"},
                    {"event": "meetingSystemAudio", "available": False, "permissionDenied": True},
                    {"event": "finished", "reason": "Stopped"},
                    {"event": "takeEnded"},
                ]:
                    events.put_nowait(event)
                with (
                    patch.object(bridge, "live_preview", new_callable=AsyncMock),
                    patch.object(bridge, "submit", new_callable=AsyncMock, return_value={"id": path.name}) as submit,
                    patch.object(bridge, "reconcile_warm", new_callable=AsyncMock),
                    patch.object(mac_bridge, "emit") as emit,
                    patch.object(mac_bridge, "write_event"),
                ):
                    await asyncio.wait_for(bridge.record_events("recording", take), 1)
                statuses = [call.kwargs for call in emit.call_args_list if call.args == ("sourceStatus",)]
                self.assertEqual([(s["missing"], s["systemPermissionDenied"]) for s in statuses], [
                    ("mic", False), ("", False), ("system", False), ("mic,system", False),
                    ("mic", False), ("", False), ("system", True),
                ])
                self.assertTrue(statuses[0]["microphonePermissionDenied"])
                self.assertTrue(all(not status["microphonePermissionDenied"] for status in statuses[1:]))
                self.assertEqual(capture["sourceStatus"], statuses[-1])
                self.assertNotIn("meeting", capture)
                submit.assert_awaited_once()
                self.assertTrue(submit.call_args.kwargs["recover"])
                emit.assert_any_call("accepted", id=path.name)

    async def test_non_meeting_recording_skips_preview_when_live_off(self):
        with TemporaryDirectory() as temp:
            wav = Path(temp) / "capture.wav"
            wav.write_bytes(b"\x00" * (44 + 2 * 4 * 48_000))

            bridge = mac_bridge.MacBridge(Path(temp), SimpleNamespace())
            take = mac_bridge.Capture(
                child=None,
                stage={"id": "stage-2", "path": str(wav)},
                marker=None,
                settings={"languageHints": ["en"]},
                state={"live": False, "text": "", "segments": []},
                global_dictation=False,
                started=True,
                copy_state=None,
            )

            sleeps = 0

            async def fast_sleep(_delay):
                nonlocal sleeps
                sleeps += 1
                if sleeps > 2:
                    raise asyncio.CancelledError()

            with (
                patch.object(bridge, "api", new_callable=AsyncMock) as api_mock,
                patch.object(mac_bridge.asyncio, "sleep", side_effect=fast_sleep),
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await bridge.live_preview(take)

            api_mock.assert_not_awaited()

    async def test_speech_cleanup_http_failure_delivers_transcript_without_losing_stage(self):
        import httpx

        for error in (
            httpx.ReadTimeout("cleanup timed out"),
            httpx.HTTPStatusError(
                "422",
                request=httpx.Request("POST", "http://127.0.0.1/api/native/speech-cleanup/clean"),
                response=httpx.Response(422),
            ),
        ):
            with self.subTest(error=type(error).__name__), TemporaryDirectory() as temp:
                bridge = mac_bridge.MacBridge(Path(temp), SimpleNamespace())
                bridge.connected = True
                key = str(uuid4())
                bridge.dictation_stages[key] = key

                async def fake_api(method, path, **_kwargs):
                    if path == f"native/staging/{key}/dictate":
                        return {"text": "Um, deliver this safely.", "inferenceMs": 12}
                    if path == "native/speech-cleanup/clean":
                        raise error
                    raise AssertionError(f"unexpected api call {method} {path}")

                bridge.api = AsyncMock(side_effect=fake_api)
                bridge.discard_dictation = AsyncMock()
                with patch.object(mac_bridge, "write_event"):
                    result = await bridge.dispatch("jard.dictation", {
                        "action": "transcribe",
                        "id": key,
                        "languageHints": ["en"],
                        "speechCleanup": True,
                    })

                self.assertEqual(result["text"], "Um, deliver this safely.")
                self.assertEqual(result["processed"], "Um, deliver this safely.")
                self.assertEqual(result["processing"]["fallbacks"], ("cleanup",))
                bridge.discard_dictation.assert_awaited_once_with(key)

    async def test_speech_cleanup_without_profile_preserves_fillers_format_and_replacements(self):
        import httpx

        with TemporaryDirectory() as temp:
            bridge = mac_bridge.MacBridge(Path(temp), SimpleNamespace())
            bridge.connected = True
            key = str(uuid4())
            bridge.dictation_stages[key] = key

            async def fake_api(method, path, **_kwargs):
                if path == f"native/staging/{key}/dictate":
                    return {"text": "Um, foo new line bar", "inferenceMs": 10}
                if path == "native/speech-cleanup/clean":
                    raise httpx.ReadTimeout("timed out")
                raise AssertionError(f"unexpected api call {method} {path}")

            bridge.api = AsyncMock(side_effect=fake_api)
            bridge.discard_dictation = AsyncMock()
            with patch.object(mac_bridge, "write_event"):
                result = await bridge.dispatch("jard.dictation", {
                    "action": "transcribe",
                    "id": key,
                    "languageHints": ["en"],
                    "speechCleanup": True,
                    "outputProfile": {
                        "rules": "",
                        "fillerWords": True,
                        "spokenFormatting": True,
                        "replacements": "foo => baz",
                    },
                })

            self.assertEqual(result["text"], "Um, foo new line bar")
            self.assertEqual(result["processed"], "baz\nbar")
            self.assertEqual(result["processing"]["fallbacks"], ("cleanup",))


if __name__ == "__main__":
    unittest.main()
