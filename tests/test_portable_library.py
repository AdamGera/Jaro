"""Portable native library helper and desktop import boundary."""
import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.responses import JSONResponse

import jardctl
import server
from saved_meetings import meetings
from session_store import SessionStore

WORKER = Path(os.environ.get("JARO_TEST_LIBRARY_WORKER", jardctl.library_worker()))


class PortableLibraryTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.library = SessionStore(self.root / "library")
        self.state = SimpleNamespace(library=self.library, status="ready", draining=False, portable_recording=None)
        self.audio = self.root / "Review.wav"
        self.audio.write_bytes(b"example")

    def test_import_owner_rejects_symlinks_and_unrecognized_languages(self):
        key = uuid4()
        command = server.PortableMeetingImport(action="import", fileId=key, name="talk.wav", languages=["invalid"])
        staged = self.library.root / f".meeting-import-{key}"
        with self.assertRaises(HTTPException) as failure:
            asyncio.run(server.import_portable_meeting(self.state, command))
        self.assertEqual(failure.exception.status_code, 422)
        command.languages = []
        if os.name != "nt":
            staged.symlink_to(self.audio)
            with self.assertRaises(HTTPException) as failure:
                asyncio.run(server.import_portable_meeting(self.state, command))
            self.assertEqual(failure.exception.status_code, 422)
            self.assertEqual(self.audio.read_bytes(), b"example")

    @skipUnless(WORKER.is_file(), "Build the Rust portable library helper")
    def test_tags_import_and_retry_use_private_files(self):
        root = self.library.root
        key, original = self.library.create(self.audio, "Review.wav", "audio/wav",
                                             {"recording": False, "meeting": True}, 1)
        with self.library.connection() as db:
            db.execute("UPDATE sessions SET status='failed' WHERE id=?", (key,))
            db.execute("DELETE FROM meeting_finalization WHERE session_id=?", (key,))
            db.commit()

        def send(folder, action, **options):
            self.assertEqual(folder, root)
            command = server.PortableMeetingImport(action=action, **options)
            return asyncio.run(server.import_portable_meeting(self.state, command))

        async def accept(state, path, name, mime, languages, *args, **kwargs):
            self.assertEqual(path.read_bytes(), original.read_bytes())
            self.assertNotEqual(path, original)
            self.assertEqual(languages, ("en", "fr"))
            self.assertTrue(kwargs["imported_meeting"])
            return JSONResponse({"id": "queued"})

        with patch.object(jardctl, "library_worker", return_value=WORKER), \
             patch.object(jardctl, "_portable_commands", return_value=SimpleNamespace(dispatch_meeting=send)), \
             patch.object(server, "accept_audio", side_effect=accept):
            for name in ("Design", "design"):
                tags = jardctl.run_library(root, "tags", "add", key[:8], name)
                self.assertEqual(tags["tags"], ["Design"])
            self.assertEqual(jardctl.run_library(root, "tags", "list")["tags"][0]["meetings"], 1)
            self.assertEqual([row["id"] for row in meetings(self.library, tag="DESIGN")], [key])
            for action, target in (("import", original), ("retranscribe", key)):
                args = SimpleNamespace(action=action, target=target, language=["en", "fr"])
                self.assertEqual(jardctl.run_portable_meeting_import(root, args), {"id": "queued"})
                self.assertFalse(list(root.glob(".meeting-import-*")))
                self.assertEqual(original.read_bytes(), b"example")
            jardctl.run_library(root, "tags", "remove", key, "design")
            self.assertEqual(meetings(self.library, tag="design"), [])
