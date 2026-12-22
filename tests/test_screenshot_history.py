import base64
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from fastapi import FastAPI
import httpx
import server
import session_images
from session_store import SessionStore


class ScreenshotHistoryTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(sys.platform == "darwin", "AppKit bridge")
    async def test_global_shortcut_uses_same_workspace_storage(self):
        from desktop.mac_bridge import MacBridge
        with TemporaryDirectory() as folder:
            app = FastAPI()
            app.state.draining = False
            app.state.library = SessionStore(Path(folder))
            app.router.routes.extend(r for r in server.app.routes if getattr(r, "path", "").startswith("/api/screenshots"))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=server.URL) as client:
                bridge = MacBridge(Path(folder), client)
                jpeg = bytes.fromhex("ffd8 ffc0 000b 08 0002 0003 01 01 1100 ffd9")
                jpeg = jpeg[:-2] + bytes(512 * 1024 - len(jpeg)) + jpeg[-2:]
                args = {"jpeg": base64.b64encode(jpeg).decode()}
                with self.assertRaises(ValueError):
                    await bridge.dispatch("jard.saveScreenshot", args)
                bridge.connected = True
                for invalid in ("", "!!", "a" * 699053):
                    with self.assertRaises(ValueError):
                        await bridge.dispatch("jard.saveScreenshot", {"jpeg": invalid})
                asset = await bridge.dispatch("jard.saveScreenshot", args)
                self.assertEqual([asset], (await client.get("/api/screenshots")).json())
                self.assertEqual(jpeg, (await client.get(asset["url"])).content)

    async def test_standalone_capture_list_read_export_delete(self):
        with TemporaryDirectory() as folder:
            app = FastAPI()
            app.state.draining = False
            app.state.library = library = SessionStore(Path(folder))
            app.router.routes.extend(r for r in server.app.routes if getattr(r, "path", "").startswith("/api/screenshots"))
            client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=server.URL)
            self.addAsyncCleanup(client.aclose)
            path = "/api/screenshots"
            jpeg = bytes.fromhex("ffd8 ffc0 000b 08 0002 0003 01 01 1100 ffd9")
            client.headers.update({"Content-Type": "image/jpeg"})
            self.assertEqual((await client.post(path, content=jpeg)).status_code, 403)
            client.headers.update({"Origin": server.URL})
            self.assertEqual((await client.post(path, content=b"bad")).status_code, 422)
            self.assertEqual((await client.post(path, content=b"a" * 524289)).status_code, 413)
            response = await client.post(path, content=jpeg)
            self.assertEqual(response.status_code, 201)
            asset = response.json()
            self.assertEqual([asset], (await client.get(path)).json())
            self.assertEqual(jpeg, (await client.get(asset["url"])).content)
            key = asset["id"]
            reader = SessionStore(Path(folder), read_only=True)
            self.assertEqual(session_images.image_for_export(reader, key, image_id=key)[1], jpeg)
            with library.connection() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM sessions").fetchone()[0], 0)
            self.assertEqual((await client.delete(asset["url"], headers={"Origin": "https://example.com"})).status_code, 403)
            self.assertEqual((await client.delete(asset["url"])).status_code, 204)
            self.assertEqual((await client.get(asset["url"])).status_code, 404)
            with self.assertRaises(ValueError):
                session_images.image_for_export(reader, key, image_id=key)
