from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from annotation_assets import staged_annotation_paths
import cli_completion
from engine_paths import ENGINE_ROOT
import jardctl
import meeting_mcp
from personal_notes import NoteEdit, save as save_note
from portable_dictation_history import PortableDictationHistory
import saved_dictations
from session_notes import publish
from session_store import SessionStore


class CliAndMcpTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.library_root = self.root / "library"
        self.cli = [sys.executable, str(ENGINE_ROOT / "jardctl.py")]
        self.env = {
            **os.environ,
            "RUMBLE_DATA_DIR": str(self.library_root),
            "RUMBLE_PORT": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def run_cli(self, *args, stdin=None, check=True):
        result = subprocess.run(
            [*self.cli, *args],
            input=stdin,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=15,
        )
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def run_mcp(self, *requests):
        payload = "".join(
            (item if isinstance(item, str) else json.dumps({"jsonrpc": "2.0", **item})) + "\n"
            for item in requests
        )
        output = self.run_cli("mcp", stdin=payload).stdout
        return [json.loads(line) for line in output.splitlines()]

    def seed_library(self):
        store = SessionStore(self.library_root)
        # 1. Regular non-meeting session
        audio1 = self.root / "voice-memo.wav"
        audio1.write_bytes(b"memo audio")
        session_id, _ = store.create(
            audio1, "Architecture memo", "audio/wav",
            {"recording": True, "diarization": True, "meeting": False}, 8,
        )
        store.append(session_id, {
            "text": "Keep the CLI simple and fast.",
            "language": "English",
            "words": [],
            "segments": [{"speaker": 1, "start": 1.0, "end": 4.0, "text": "Keep the CLI simple and fast."}],
        }, 4)
        store.finish(session_id)
        with store.connection() as db:
            save_note(db, session_id, NoteEdit(revision=0, document={
                "type": "doc",
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Ship sessions in MCP."}]}],
            }))

        # 2. Meeting session
        audio2 = self.root / "sync.wav"
        audio2.write_bytes(b"sync audio")
        meeting_id, _ = store.create(
            audio2, "Weekly sync", "audio/wav",
            {"recording": True, "diarization": True, "meeting": True, "meetingProvider": "Zoom"}, 10,
        )
        store.append(meeting_id, {
            "text": "Review the quarterly roadmap.",
            "language": "English",
            "words": [],
            "segments": [{"speaker": 2, "start": 2.0, "end": 5.0, "text": "Review the quarterly roadmap."}],
        }, 5)
        store.finish(meeting_id)

        # 3. Screen annotation session
        movie = self.root / "demo.mp4"
        movie.write_bytes(b"demo movie")
        artifacts = staged_annotation_paths(movie)
        artifacts["manifest"].write_text(json.dumps({
            "version": 1,
            "coordinateSpace": "normalized-bottom-left",
            "events": [
                {"stroke": 1, "time": 1.2, "liftedAt": 2.4, "from": [0.1, 0.2], "to": [0.4, 0.5]},
            ],
        }))
        artifacts["contact-sheet"].write_bytes(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x04\x00\x00\x00\xb5\x1c\x0c\x02"
            b"\x00\x00\x00\x0bIDATx\xdac\xfc\xff\x1f\x00\x03\x03\x02\x00\xee\x8c\x2f\x5b\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        annotation_id, _ = store.create(
            movie, "Button layout bug.mp4", "video/mp4",
            {"recording": False, "diarization": False, "languageHints": ["en"]}, 6,
            annotation={"version": 1, "source": "display", "frames": [1.0, 3.0], "strokeCount": 1},
        )
        store.append(annotation_id, {
            "text": "The submit button clips on narrow screens.",
            "language": "English",
            "words": [],
            "segments": [{"speaker": None, "start": 0.5, "end": 3.5, "text": "The submit button clips on narrow screens."}],
        }, 3.5)
        store.finish(annotation_id)
        return session_id, meeting_id, annotation_id

    def test_empty_library_works_offline_without_creating_database(self):
        self.assertFalse(self.library_root.exists())
        self.assertEqual(json.loads(self.run_cli("meetings", "list", "--json").stdout), [])
        self.assertEqual(json.loads(self.run_cli("sessions", "list", "--json").stdout), [])
        self.assertEqual(json.loads(self.run_cli("annotate", "list", "--json").stdout), {"version": 1, "annotations": []})
        self.assertEqual(json.loads(self.run_cli("meetings", "search", "anything", "--json").stdout), [])
        self.assertEqual(json.loads(self.run_cli("sessions", "search", "anything", "--json").stdout), [])

        init, tools, m_list, s_list, s_search, missing = self.run_mcp(
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"id": 2, "method": "tools/list", "params": None},
            {"id": 3, "method": "tools/call", "params": {"name": "list_meetings", "arguments": None}},
            {"id": 4, "method": "tools/call", "params": {"name": "list_sessions", "arguments": None}},
            {"id": 5, "method": "tools/call", "params": {"name": "search_transcripts", "arguments": {"query": "roadmap"}}},
            {"id": 6, "method": "tools/call", "params": {"name": "get_transcript", "arguments": {"meeting_id": "latest"}}},
        )
        self.assertEqual(init["result"]["serverInfo"]["name"], "jaro")
        self.assertIn("instructions", init["result"])
        self.assertTrue(all(
            t["annotations"]["readOnlyHint"] and not t["annotations"]["destructiveHint"]
            for t in tools["result"]["tools"]
        ))
        self.assertEqual(json.loads(m_list["result"]["content"][0]["text"]), {"meetings": []})
        self.assertEqual(json.loads(s_list["result"]["content"][0]["text"]), {"sessions": []})
        self.assertEqual(json.loads(s_search["result"]["content"][0]["text"])["totalMatches"], 0)
        self.assertTrue(missing["result"]["isError"])
        self.assertEqual(missing["result"]["content"][0]["text"], "Meeting not found.")
        self.assertFalse(self.library_root.exists())

    def test_completion_scripts_and_queries_work_without_a_library(self):
        for shell, registration in (
            ("bash", "complete -o default -F"),
            ("zsh", "compdef _jardctl jardctl"),
            ("fish", "complete -c jardctl"),
            ("elvish", "edit:completion:arg-completer[jardctl]"),
            ("powershell", "Register-ArgumentCompleter -Native"),
        ):
            with self.subTest(shell=shell):
                result = self.run_cli("completions", shell)
                self.assertIn(registration, result.stdout)
                self.assertEqual(result.stderr, "")
        self.assertEqual(self.run_cli("completions", "--query=ch", "--json", "meetings").stdout, "chapters\n")
        self.assertEqual(self.run_cli("completions", "--query=--s", "sessions", "show", "latest").stdout, "--srt\n")
        self.assertEqual(self.run_cli("completions", "invalid", check=False).returncode, 2)
        self.assertFalse(self.library_root.exists())

    def test_completion_uses_the_current_command_and_option_value(self):
        parser, *_ = jardctl.build_parser()
        for words, prefix, expected in (
            ([], "cap", ["capture"]),
            (["capture", "start"], "--source=w", ["--source=window"]),
            (["capture", "start", "--source"], "w", ["window"]),
            (["capture", "start", "--source=window"], "--so", []),
            (["window", "show"], "his", ["history"]),
            (["history", "--query", "clear"], "--o", ["--offset", "--oldest-first"]),
            (["history", "clear"], "--y", ["--yes"]),
            (["sessions", "show", "--", "latest"], "--", []),
            (["transcribe", "--language", "en"], "--lang", ["--language"]),
        ):
            with self.subTest(words=words, prefix=prefix):
                self.assertEqual(cli_completion.candidates(parser, words, prefix), expected)

    def test_published_chapters_copy_their_source_across_one_continuous_turn(self):
        store = SessionStore(self.library_root)
        audio = self.root / "clip.wav"
        audio.write_bytes(b"fixture")
        key, _ = store.create(audio, "Project log", "audio/wav",
                              {"meeting": True, "recording": True, "diarization": True}, 15)
        text = "We shipped the revised layout. Café stickers are next."
        words = [{"speaker": 1, "start": float(i), "end": i + 0.5, "text": word}
                 for i, word in enumerate(text.split(), 1)]
        store.append(key, {"text": text, "language": "English", "words": words, "speakerNames": {"1": "Maria"},
                           "segments": [{"speaker": 1, "start": 1.0, "end": 9.5, "text": text}]}, 15)
        store.finish(key)
        with store.connection() as db:
            publish(db, key, "en", {"title": "Project log", "summary": "", "language": "en", "topics": [
                {"id": 1, "start": 1.0, "label": "Layout", "detail": "The finished redesign."},
                {"id": 2, "start": 6.0, "label": "Stickers [P2]", "detail": "Next on the list."},
            ]})
            # Reading while fresh writing is queued still uses the last displayed revision.
            db.execute("UPDATE overviews SET status='queued' WHERE id=?", (key,))

        listing = json.loads(self.run_cli("meetings", "chapters", key[:12], "--json").stdout)
        self.assertEqual(listing["chapters"], [
            {"number": 1, "start": 1.0, "end": 6.0, "label": "Layout", "detail": "The finished redesign."},
            {"number": 2, "start": 6.0, "end": None, "label": "Stickers", "detail": "Next on the list."},
        ])
        self.assertEqual(self.run_cli("meetings", "show", key, "--chapter", "1").stdout,
                         "## Layout\n\nThe finished redesign.\n\n**0:01 Maria**  We shipped the revised layout.\n")
        self.assertEqual(self.run_cli("sessions", "show", key, "--chapter=2").stdout,
                         "## Stickers\n\nNext on the list.\n\n**0:06 Maria**  Café stickers are next.\n")
        with store.connection() as db:
            self.assertEqual(db.execute("SELECT status FROM overviews WHERE id=?", (key,)).fetchone()[0], "queued")

        def tool(identifier, name, **arguments):
            return {"id": identifier, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        chapters, detail, conflict, missing = self.run_mcp(
            tool(1, "get_chapters", session_id=key),
            tool(2, "get_transcript", meeting_id=key, chapter=2, speaker="MARIA"),
            tool(3, "get_transcript", meeting_id=key, chapter=2, start=0),
            tool(4, "get_transcript", meeting_id=key, chapter=3),
        )
        self.assertEqual(json.loads(chapters["result"]["content"][0]["text"]), listing)
        excerpt = json.loads(detail["result"]["content"][0]["text"])
        self.assertEqual(excerpt["turns"], [{"start": 6.0, "end": 9.5, "speaker": "Maria", "text": "Café stickers are next."}])
        self.assertIsNone(excerpt["next_cursor"])
        self.assertTrue(conflict["result"]["isError"])
        self.assertTrue(missing["result"]["isError"])

    def test_mcp_protocol_handles_blank_lines_nulls_nan_and_broken_pipe(self):
        responses = self.run_mcp(
            "",
            "   ",
            {"id": 1, "method": "ping", "params": None},
            '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_transcript","arguments":{"meeting_id":"latest","start":NaN}}}',
            {"id": 3, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {"kind": "invalid"}}},
            {"id": 4, "method": "tools/call", "params": {"name": "get_transcript", "arguments": {"meeting_id": "latest", "session_id": "latest"}}},
            '{"jsonrpc":"2.0","id":1e309,"method":"ping"}',
            {"id": 6, "method": "ping"},
        )
        self.assertEqual(len(responses), 6)
        self.assertEqual(responses[0], {"jsonrpc": "2.0", "id": 1, "result": {}})
        self.assertEqual(responses[1]["error"]["code"], -32700)
        self.assertTrue(responses[2]["result"]["isError"])
        self.assertTrue(responses[3]["result"]["isError"])
        self.assertEqual(responses[4]["error"]["code"], -32700)
        self.assertEqual(responses[5], {"jsonrpc": "2.0", "id": 6, "result": {}})

        reader = SessionStore(self.library_root, read_only=True)
        with patch.object(sys, "stdin", io.StringIO('{"jsonrpc":"2.0","id":1,"method":"ping"}\n')), \
                patch("builtins.print", side_effect=BrokenPipeError):
            meeting_mcp.serve(reader)

    def test_sessions_and_meetings_in_cli_and_mcp(self):
        session_id, meeting_id, annotation_id = self.seed_library()

        # CLI: meetings list sees only meetings; sessions list sees all recordings
        listed_meetings = json.loads(self.run_cli("meetings", "list", "--json").stdout)
        listed_sessions = json.loads(self.run_cli("sessions", "list", "--json").stdout)
        self.assertEqual([row["id"] for row in listed_meetings], [meeting_id])
        self.assertEqual({row["id"] for row in listed_sessions}, {session_id, meeting_id, annotation_id})

        shown_session = json.loads(self.run_cli("sessions", "show", session_id[:8], "--json").stdout)
        self.assertEqual(shown_session["id"], session_id)
        self.assertEqual(shown_session["turns"][0]["text"], "Keep the CLI simple and fast.")
        self.assertEqual(shown_session["notes"]["personalNotes"], "Ship sessions in MCP.")
        self.assertIn("Keep the CLI simple and fast.", self.run_cli("sessions", "show", session_id, "--md").stdout)

        search_hits = json.loads(self.run_cli("sessions", "search", "simple", "--json").stdout)
        self.assertEqual([hit["id"] for hit in search_hits], [session_id])

        # MCP: list_sessions, search_transcripts, get_transcript, get_meeting_notes, resources, strokes
        (all_sessions, only_regular, meeting_search, all_search,
         regular_transcript, latest_meeting_transcript, regular_notes,
         templates, session_resource, annotation_with_strokes) = self.run_mcp(
            {"id": 1, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {}}},
            {"id": 2, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {"kind": "session"}}},
            {"id": 3, "method": "tools/call", "params": {"name": "search_transcripts", "arguments": {"query": "simple"}}},
            {"id": 4, "method": "tools/call", "params": {"name": "search_transcripts", "arguments": {"query": "simple", "include_sessions": True}}},
            {"id": 5, "method": "tools/call", "params": {"name": "get_transcript", "arguments": {"session_id": session_id}}},
            {"id": 6, "method": "tools/call", "params": {"name": "get_transcript", "arguments": {"meeting_id": "latest"}}},
            {"id": 7, "method": "tools/call", "params": {"name": "get_meeting_notes", "arguments": {"session_id": session_id}}},
            {"id": 8, "method": "resources/templates/list"},
            {"id": 9, "method": "resources/read", "params": {"uri": f"jard-session://{session_id}"}},
            {"id": 10, "method": "tools/call", "params": {"name": "get_annotation", "arguments": {"annotation_id": annotation_id, "include_strokes": True}}},
        )
        self.assertEqual(
            {row["id"]: row["kind"] for row in json.loads(all_sessions["result"]["content"][0]["text"])["sessions"]},
            {session_id: "session", meeting_id: "meeting", annotation_id: "annotation"},
        )
        self.assertEqual(
            [row["id"] for row in json.loads(only_regular["result"]["content"][0]["text"])["sessions"]],
            [session_id],
        )
        self.assertEqual(json.loads(meeting_search["result"]["content"][0]["text"])["passages"], [])
        self.assertEqual(json.loads(all_search["result"]["content"][0]["text"])["passages"][0]["id"], session_id)
        self.assertEqual(json.loads(regular_transcript["result"]["content"][0]["text"])["turns"][0]["text"], "Keep the CLI simple and fast.")
        self.assertEqual(json.loads(latest_meeting_transcript["result"]["content"][0]["text"])["id"], meeting_id)
        self.assertEqual(json.loads(regular_notes["result"]["content"][0]["text"])["personalNotes"], "Ship sessions in MCP.")
        self.assertIn("jard-session://{session_id}", {t["uriTemplate"] for t in templates["result"]["resourceTemplates"]})
        self.assertIn("Keep the CLI simple and fast.", session_resource["result"]["contents"][0]["text"])
        annotation_data = json.loads(annotation_with_strokes["result"]["content"][0]["text"])
        self.assertEqual(annotation_data["strokes"], [{"stroke": 1, "start": 1.2, "end": 2.4, "segments": 1}])

    def test_mcp_list_dictations_and_portable_vocabulary_search(self):
        self.library_root.mkdir(parents=True)
        history = PortableDictationHistory(self.library_root)
        history.initialize()
        now = datetime.now(timezone.utc).timestamp()
        history.record({
            "id": "d1", "time": now - 60, "text": "Spoke with May Lean about the schedule.",
            "app": "Notes", "seconds": 3.0, "inferenceMs": 40, "totalMs": 80, "kind": "dictation",
        })
        history.record({
            "id": "d2", "time": now - 30, "text": "Check the deployment status.",
            "app": "Terminal", "seconds": 2.0, "inferenceMs": 30, "totalMs": 60, "kind": "dictation",
        })

        # Portable vocabulary add/merge/list/remove
        added = jardctl.portable_vocabulary(self.library_root, "add", term="MeiLin", sounds_like=["May Lean", "May Linn"])
        self.assertTrue(added["changed"])
        self.assertEqual(added["entries"], [{"term": "MeiLin", "soundsLike": ["May Lean", "May Linn"]}])
        same = jardctl.portable_vocabulary(self.library_root, "add", term="meilin", sounds_like=["may lean"])
        self.assertFalse(same["changed"])

        # Portable history search uses vocabulary aliases
        found = history.page(search="MeiLin", legacy=False)
        self.assertEqual([entry["id"] for entry in found["entries"]], ["d1"])

        # Cross-platform shared_vocabulary and search_vocabulary read portable DB on non-macOS
        with patch.object(saved_dictations.sys, "platform", "linux"), \
                patch.object(saved_dictations, "library_path", return_value=self.library_root):
            self.assertEqual(saved_dictations.shared_vocabulary(), ("MeiLin",))
            self.assertEqual(saved_dictations.search_vocabulary(), (("MeiLin", ("May Lean", "May Linn")),))

        # MCP list_dictations uses the history reader
        reader = SessionStore(self.library_root, read_only=True)
        response = meeting_mcp.reply(
            reader,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "list_dictations", "arguments": {"app": "Terminal", "limit": 5}}},
            history_reader=lambda **filters: history.page(**filters),
        )
        payload = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual([entry["id"] for entry in payload["entries"]], ["d2"])

        removed = jardctl.portable_vocabulary(self.library_root, "remove", term="MEILIN")
        self.assertTrue(removed["changed"])
        self.assertEqual(removed["entries"], [])

    def test_trailing_json_flag_and_cross_platform_status_and_guards(self):
        # Trailing --json works on status (previously failed!)
        status = json.loads(self.run_cli("status", "--json").stdout)
        self.assertEqual(status["engine"], "stopped")
        self.assertEqual(status["model"], "Reson8/Rumble-2-Flash")

        # Portable status checks SDK service instead of macOS port 8765
        output = io.StringIO()
        with patch.object(jardctl.sys, "platform", "linux"), \
                patch.object(jardctl, "portable_engine_status", return_value="ready") as check, \
                patch("sys.argv", ["jardctl", "status", "--json"]), \
                patch("sys.stdout", output):
            jardctl.main()
        check.assert_called_once()
        self.assertEqual(json.loads(output.getvalue())["engine"], "ready")

        # macOS-only commands exit cleanly with a clear error on Linux instead of crashing
        errors = io.StringIO()
        with patch.object(jardctl.sys, "platform", "linux"), \
                patch("sys.argv", ["jardctl", "update-channel"]), \
                patch("sys.stderr", errors):
            with self.assertRaises(SystemExit) as failure:
                jardctl.main()
        self.assertEqual(failure.exception.code, 2)
        self.assertIn("macOS", errors.getvalue())

    def test_portable_window_commands_use_the_platform_transport(self):
        for platform, module in (("linux", "wayland_dictation_commands"), ("win32", "windows_dictation_commands")):
            for args, options in ((["show", "meeting-library"], {"pane": "meeting-library"}), (["hide"], {})):
                with (self.subTest(platform=platform, args=args), patch.object(jardctl.sys, "platform", platform),
                      patch.object(jardctl, "library_path", return_value=self.library_root),
                      patch(f"{module}.dispatch_window", return_value={"status": "accepted"}) as dispatch,
                      patch("sys.argv", ["jardctl", "window", *args]), patch("sys.stdout", io.StringIO()) as stdout):
                    jardctl.main()
                    dispatch.assert_called_once_with(self.library_root, args[0], **options)
                    self.assertEqual(json.loads(stdout.getvalue()), {"status": "accepted"})

    def test_portable_settings_apply_offline_and_use_the_running_owner_when_locked(self):
        from desktop_owner import desktop_lock, try_desktop_lock

        history = PortableDictationHistory(self.library_root)
        changes = {"dictation.sound": False, "dictation.languages": ["es"], "dictation.placement": "bottom"}
        document = self.root / "settings.json"
        document.write_text(json.dumps(changes))
        with (patch.object(jardctl.sys, "platform", "linux"),
              patch.object(jardctl, "library_path", return_value=self.library_root),
              patch("sys.argv", ["jardctl", "settings", "apply", str(document)]),
              patch("sys.stdout", io.StringIO()) as stdout):
            jardctl.main()
            self.assertEqual(json.loads(stdout.getvalue()), changes)
            saved = history.cli_settings()
            self.assertEqual({key: saved[key] for key in changes}, changes)
            document.write_text(json.dumps({"dictation.placement": "top", "dictation.soundVolume": True}))
            with self.assertRaisesRegex(ValueError, "soundVolume"):
                jardctl.apply_portable_offline_settings(self.library_root, json.loads(document.read_text()))
            self.assertEqual(history.cli_settings(), saved)

            elsewhere = {"dictation.soundVolume": 30}
            document.write_text(json.dumps(elsewhere))
            stdout.seek(0)
            stdout.truncate()
            with (desktop_lock(self.library_root) as lock,
                  patch("wayland_dictation_commands.dispatch_settings", return_value=elsewhere) as send):
                self.assertTrue(try_desktop_lock(lock))
                jardctl.main()
                send.assert_called_once_with(self.library_root, "apply", changes=elsewhere)
            self.assertEqual(json.loads(stdout.getvalue()), elsewhere)
            self.assertEqual(history.cli_settings(), saved)

    def test_portable_start_uses_the_installed_launcher_and_an_authenticated_library(self):
        launcher = self.root / "jaro"
        output = io.StringIO()
        with (patch.object(jardctl.sys, "platform", "linux"),
              patch.object(jardctl, "library_path", return_value=self.library_root),
              patch.object(jardctl, "portable_engine_health", side_effect=[None, {"status": "loading"}]) as check,
              patch("portable_login.installed_launcher", return_value=launcher),
              patch.object(jardctl.subprocess, "Popen") as spawn,
              patch.object(jardctl, "open_log", return_value=io.BytesIO()),
              patch.dict(os.environ, {"JARO_UPDATE_PROBE": "1", "JARO_UPDATE_STARTUP": "staged"}),
              patch("sys.argv", ["jardctl", "start", "--hidden", "--json"]), patch("sys.stdout", output)):
            spawn.return_value.poll.return_value = None
            jardctl.main()
        self.assertEqual(json.loads(output.getvalue()), {"status": "running", "engine": "loading", "changed": True})
        self.assertEqual(spawn.call_args.args, ([launcher, "--background"],))
        options = spawn.call_args.kwargs
        self.assertTrue(options["start_new_session"])
        self.assertEqual(options["env"]["RUMBLE_DATA_DIR"], str(self.library_root))
        self.assertNotIn("JARO_UPDATE_PROBE", options["env"])
        self.assertNotIn("JARO_UPDATE_STARTUP", options["env"])
        self.assertTrue(all(entry.kwargs["require_desktop"] for entry in check.call_args_list))

        transient = RuntimeError("Could not check the local service.")
        transient.__cause__ = ConnectionResetError()
        with (patch.object(jardctl, "portable_engine_health", side_effect=[
                  None, transient, {"status": "loading", "workspaceOpen": False}, {"status": "error", "workspaceOpen": True},
              ]) as check,
              patch("portable_login.installed_launcher", return_value=launcher),
              patch.object(jardctl, "open_log", return_value=io.BytesIO()),
              patch.object(jardctl.time, "sleep"),
              patch.object(jardctl.subprocess, "Popen") as spawn):
            spawn.return_value.poll.return_value = None
            self.assertEqual(jardctl.start_portable_desktop(self.library_root),
                             {"status": "running", "engine": "error", "changed": True})
            self.assertEqual(spawn.call_args.args, ([launcher],))
            self.assertEqual(check.call_count, 4)

        with (patch.object(jardctl, "portable_engine_health", side_effect=[
                  None, RuntimeError("Jaro engine has not confirmed desktop ownership."),
              ]),
              patch("portable_login.installed_launcher", return_value=launcher),
              patch.object(jardctl, "open_log", return_value=io.BytesIO()),
              patch.object(jardctl.subprocess, "Popen") as spawn):
            spawn.return_value.poll.return_value = None
            with self.assertRaisesRegex(RuntimeError, "ownership"):
                jardctl.start_portable_desktop(self.library_root)

        with (patch.object(jardctl, "portable_engine_health", return_value={"status": "ready"}),
              patch.object(jardctl.subprocess, "Popen") as spawn):
            self.assertEqual(jardctl.start_portable_desktop(self.library_root),
                             {"status": "running", "engine": "ready", "changed": False})
            spawn.assert_not_called()

    def test_windows_start_retries_without_breakaway_if_the_job_forbids_it(self):
        launcher = self.root / "Jaro.exe"
        child = Mock()
        child.poll.return_value = None
        with (patch.object(jardctl.sys, "platform", "win32"),
              patch.object(jardctl, "portable_engine_health", side_effect=[None, {"status": "ready", "workspaceOpen": True}]),
              patch.object(jardctl, "open_log", return_value=io.BytesIO()),
              patch.object(jardctl.subprocess, "DETACHED_PROCESS", 8, create=True),
              patch.object(jardctl.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True),
              patch.object(jardctl.subprocess, "CREATE_BREAKAWAY_FROM_JOB", 16_777_216, create=True),
              patch.object(jardctl.subprocess, "Popen", side_effect=[PermissionError, child]) as spawn):
            self.assertEqual(jardctl.start_portable_desktop(self.library_root, launcher=launcher)["status"], "running")
        self.assertEqual([call.kwargs["creationflags"] for call in spawn.call_args_list], [16_777_736, 520])

    def test_mac_restart_opens_closed_app_and_leaves_busy_or_unreachable_hosts_alone(self):
        launcher = self.root / "Jaro.app"
        manifest = launcher / "Contents" / "Info.plist"
        manifest.parent.mkdir(parents=True)
        manifest.touch()
        status = {"pid": 42, "bundle": str(launcher)}

        for cause in (FileNotFoundError(), ConnectionRefusedError()):
            with self.subTest(cause=type(cause).__name__):
                missing = jardctl.DesktopUnavailable("Open Jaro before using desktop controls.")
                missing.__cause__ = cause
                with (patch.object(jardctl, "desktop", side_effect=missing),
                      patch.object(jardctl, "desktop_bundle", return_value=launcher),
                      patch.object(jardctl, "wait_for_desktop", return_value=status),
                      patch.object(jardctl.subprocess, "run") as open_app):
                    open_app.return_value.returncode = 0
                    self.assertEqual(jardctl.desktop_lifecycle(self.library_root, "restart"),
                                     {**status, "status": "running", "changed": True})
                    command = open_app.call_args.args[0]
                    self.assertEqual(command[:2], ["/usr/bin/open", "-g"])
                    self.assertIn("RUMBLE_DATA_DIR=" + str(self.library_root), command)
                    self.assertEqual(command[-1], str(launcher))

        for cause in (TimeoutError(), PermissionError(), ValueError()):
            with self.subTest(cause=type(cause).__name__):
                unavailable = jardctl.DesktopUnavailable("Could not reach the desktop app.")
                unavailable.__cause__ = cause
                with (patch.object(jardctl, "desktop", side_effect=unavailable),
                      patch.object(jardctl.subprocess, "run") as open_app):
                    with self.assertRaises(jardctl.DesktopUnavailable):
                        jardctl.desktop_lifecycle(self.library_root, "restart")
                    open_app.assert_not_called()
        with (patch.object(jardctl, "desktop", side_effect=RuntimeError("Finish your recording")),
              patch.object(jardctl.subprocess, "run") as open_app):
            with self.assertRaisesRegex(RuntimeError, "Finish your recording"):
                jardctl.desktop_lifecycle(self.library_root, "restart")
            open_app.assert_not_called()

    def test_portable_restart_uses_guarded_quit_and_waits_before_relaunching(self):
        launcher = self.root / "jaro"
        with (patch("portable_login.installed_launcher", return_value=None) as installed,
              patch.object(jardctl, "quit_portable_desktop") as quit_app,
              patch("desktop_owner.wait_for_desktop_release") as wait,
              patch.object(jardctl, "start_portable_desktop") as start):
            with self.assertRaisesRegex(RuntimeError, "Install Jaro"):
                jardctl.restart_portable_desktop(self.library_root)
            quit_app.assert_not_called()

            installed.return_value = launcher
            quit_app.side_effect = RuntimeError("Active recording")
            with self.assertRaisesRegex(RuntimeError, "Active recording"):
                jardctl.restart_portable_desktop(self.library_root)
            wait.assert_not_called()

            quit_app.side_effect = None
            wait.return_value = False
            with self.assertRaisesRegex(RuntimeError, "still finishing shutdown"):
                jardctl.restart_portable_desktop(self.library_root)
            start.assert_not_called()

            quit_app.reset_mock()
            wait.reset_mock()
            wait.return_value = True

            def launch(root, *, launcher):
                quit_app.assert_called_once_with(root, force=False)
                wait.assert_called_once_with(root)
                self.assertEqual(launcher, self.root / "jaro")
                return {"status": "running", "changed": True}

            start.side_effect = launch
            output = io.StringIO()
            with (patch.object(jardctl.sys, "platform", "linux"),
                  patch.object(jardctl, "library_path", return_value=self.library_root),
                  patch("sys.argv", ["jardctl", "restart", "--json"]), patch("sys.stdout", output)):
                jardctl.main()
            self.assertEqual(json.loads(output.getvalue()), {"status": "running", "changed": True})

    def test_portable_force_quit_uses_the_owned_desktop_command(self):
        with (patch.object(jardctl, "portable_engine_health", return_value={"status": "ready"}),
              patch.object(jardctl, "_portable_commands") as transport):
            transport.return_value.dispatch_quit.return_value = {"status": "quitting"}
            result = jardctl.quit_portable_desktop(self.library_root, force=True)
            transport.return_value.dispatch_quit.assert_called_once_with(self.library_root, force=True)
            self.assertEqual(result, {"status": "quitting", "changed": True})

    def test_portable_agent_setup_endpoint(self):
        from types import SimpleNamespace
        from fastapi import HTTPException
        import server

        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(portable_workspace=False)))
        with self.assertRaises(HTTPException) as missing:
            server.portable_agent_setup(request)
        self.assertEqual(missing.exception.status_code, 404)

        request.app.state.portable_workspace = True
        with patch("portable_login.installed_launcher", return_value=Path("/usr/bin/jaro")):
            response = server.portable_agent_setup(request)
        self.assertEqual(json.loads(response.body), {"cli": "/usr/bin/jardctl"})
        with patch("portable_login.installed_launcher", return_value=None):
            fallback = server.portable_agent_setup(request)
        self.assertEqual(json.loads(fallback.body), {"cli": "jardctl"})

    def test_mcp_transcribe_file_toggles_diarization_and_validates_args(self):
        store = SessionStore(self.library_root, read_only=True)
        calls = []

        def fake_transcriber(target, **options):
            calls.append((target, options))
            if options["diarize"]:
                return {
                    "text": "Hi. Hello.",
                    "requestedModel": "Reson8/Rumble-2-Flash",
                    "model": "Reson8/Rumble-2-Flash",
                    "models": ["Reson8/Rumble-2-Flash"],
                    "diarization": True,
                    "turns": [
                        {"speaker": "Speaker A", "start": 0.0, "end": 1.0, "text": "Hi."},
                        {"speaker": "Speaker B", "start": 1.2, "end": 2.0, "text": "Hello."},
                    ],
                }
            return {
                "text": "Hi. Hello.",
                "requestedModel": "Reson8/Rumble-2-Flash",
                "model": "Reson8/Rumble-2-Flash",
                "models": ["Reson8/Rumble-2-Flash"],
            }

        on = meeting_mcp.reply(
            store,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "transcribe_file", "arguments": {"path": "/tmp/a.wav", "diarize": True, "languages": ["en"], "model": "cohere-nano"}}},
            transcriber=fake_transcriber,
        )
        off = meeting_mcp.reply(
            store,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "transcribe_file", "arguments": {"path": "/tmp/b.wav", "diarize": False}}},
            transcriber=fake_transcriber,
        )
        bad_diarize = meeting_mcp.reply(
            store,
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "transcribe_file", "arguments": {"path": "/tmp/a.wav", "diarize": "yes"}}},
            transcriber=fake_transcriber,
        )
        bad_langs = meeting_mcp.reply(
            store,
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "transcribe_file", "arguments": {"path": "/tmp/a.wav", "languages": [123]}}},
            transcriber=fake_transcriber,
        )
        empty_path = meeting_mcp.reply(
            store,
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "transcribe_file", "arguments": {"path": "   "}}},
            transcriber=fake_transcriber,
        )

        self.assertEqual(calls, [
            ("/tmp/a.wav", {"languages": ["en"], "model": "cohere-nano", "diarize": True}),
            ("/tmp/b.wav", {"languages": (), "model": None, "diarize": False}),
        ])
        self.assertTrue(json.loads(on["result"]["content"][0]["text"])["diarization"])
        self.assertNotIn("diarization", json.loads(off["result"]["content"][0]["text"]))
        self.assertTrue(bad_diarize["result"]["isError"])
        self.assertTrue(bad_langs["result"]["isError"])
        self.assertTrue(empty_path["result"]["isError"])

    def test_python_mcp_stays_responsive_during_transcribe_and_cancels(self):
        import threading

        store = SessionStore(self.library_root, read_only=True)
        started = threading.Event()
        cancelled = threading.Event()

        def slow_transcriber(_target, *, cancel=None, **_opts):
            started.set()
            assert cancel is not None
            if cancel.wait(5.0):
                cancelled.set()
                raise RuntimeError("Transcription cancelled.")
            return {"text": "late"}

        read_fd, write_fd = os.pipe()
        out_r, out_w = os.pipe()
        stdin_stream = os.fdopen(read_fd, "r", encoding="utf-8", buffering=1)
        stdout_stream = os.fdopen(out_w, "w", encoding="utf-8", buffering=1)

        def run_server():
            with patch.object(meeting_mcp.sys, "stdin", stdin_stream), patch.object(meeting_mcp.sys, "stdout", stdout_stream):
                meeting_mcp.serve(store, transcriber=slow_transcriber)
            stdout_stream.close()
            stdin_stream.close()

        server_thread = threading.Thread(target=run_server, daemon=True)
        server_thread.start()
        try:
            with os.fdopen(write_fd, "w", encoding="utf-8", buffering=1) as client_in, \
                    os.fdopen(out_r, "r", encoding="utf-8", buffering=1) as client_out:
                client_in.write(json.dumps({
                    "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                    "params": {"name": "transcribe_file", "arguments": {"path": "/tmp/slow.wav", "diarize": True}},
                }) + "\n")
                self.assertTrue(started.wait(3.0))
                # Ping must succeed immediately while transcribe_file is in flight.
                client_in.write(json.dumps({"jsonrpc": "2.0", "id": 11, "method": "ping"}) + "\n")
                ping_reply = json.loads(client_out.readline())
                self.assertEqual(ping_reply["id"], 11)
                self.assertEqual(ping_reply["result"], {})
                # Cancel the slow transcription; no response should be emitted for id 10.
                client_in.write(json.dumps({
                    "jsonrpc": "2.0", "method": "notifications/cancelled",
                    "params": {"requestId": 10},
                }) + "\n")
                self.assertTrue(cancelled.wait(3.0))
            remaining = ""
        finally:
            server_thread.join(timeout=5.0)
        self.assertFalse(server_thread.is_alive())
        self.assertEqual(remaining, "")
