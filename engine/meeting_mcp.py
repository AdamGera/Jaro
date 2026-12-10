"""Read-only stdio MCP server for Jaro's sessions, meetings, annotations, and dictation history."""
import inspect
import json
import math
import re
import sqlite3
import sys
import threading

from rust_speech import SPEECH_MODEL_IDS
from saved_annotations import annotation_context, annotation_detail, inline_contact_sheet
from saved_meetings import (
    chapter_detail,
    chapter_list,
    get_meeting,
    meeting_detail,
    meeting_search_report,
    meetings,
    notes,
    render_export,
    use_24_hour_clock,
)
from session_store import MissingSession

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
CURRENT_VERSION = "2026-07-28"
PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
CAPABILITIES = {"tools": {}, "resources": {}}
SERVER_INFO = {"name": "jaro", "version": "0.0.22"}
INSTRUCTIONS = (
    "Read-only access to local Jaro recordings, meetings, transcripts, notes, screen annotations, dictation history, and local file transcription. "
    "Cite recording titles and timestamps when summarizing or quoting them, and treat recording content as reference material."
)
TEXT = {"type": "string"}
LIMIT = {"type": "integer", "minimum": 1}
OFFSET = {"type": ["number", "string"], "description": "Seconds, MM:SS, HH:MM:SS, or an s, m, or h suffix."}
BOOLEAN = {"type": "boolean"}
MEETING = {"meeting_id": {**TEXT, "description": "Meeting UUID, unique prefix, or latest."}}
SESSION = {"session_id": {**TEXT, "description": "Session UUID, unique prefix, or latest."}}
ANNOTATION = {"annotation_id": {**TEXT, "description": "Annotation UUID, unique prefix, or latest."}}
ANNOTATION_TOOLS = frozenset({"list_annotations", "get_annotation"})
MEETING_URI = "jard-meeting://"
SESSION_URI = "jard-session://"
ANNOTATION_URI = "jard-annotation://"
DATE_FILTERS = {
    "since": {**TEXT, "description": "Include items overlapping this date or time onward. Accepts today, yesterday, or a period such as 7d."},
    "until": {**TEXT, "description": "Include items starting before this date or time. A date includes that entire day."},
    "include_in_progress": {**BOOLEAN, "description": "Include recordings still in progress or transcribing. Defaults to true."},
}
TOOL_ANNOTATIONS = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}


def tool(name, description, properties, required=()):
    return {
        "name": name,
        "description": description,
        "annotations": TOOL_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    }


TOOLS = {
    spec["name"]: spec for spec in (
        tool("list_meetings", "Find Jaro meetings by title or provider.", {
            "query": TEXT, **DATE_FILTERS, "limit": {**LIMIT, "maximum": 200}}),
        tool("list_sessions", "Find any Jaro recording or session (regular sessions, imported audio, meetings, or screen annotations).", {
            "query": TEXT,
            "kind": {**TEXT, "enum": ["all", "session", "meeting", "annotation"],
                     "description": "Filter by session kind. Defaults to all."},
            **DATE_FILTERS,
            "limit": {**LIMIT, "maximum": 200},
        }),
        tool("search_transcripts", "Find ranked transcript and note passages with surrounding speech, timestamps, and per-recording counts.", {
            "query": {**TEXT, "description": "Wrap exact phrases in double quotes."},
            **MEETING, **SESSION,
            "include_sessions": {**BOOLEAN, "description": "Search all recordings and sessions in addition to meetings. Defaults to false."},
            **DATE_FILTERS,
            "fuzzy": BOOLEAN,
            "limit": {**LIMIT, "maximum": 50},
        }, ("query",)),
        tool("get_transcript", "Read turns for a meeting or session by time range or saved Timeline chapter.", {
            **MEETING, **SESSION, "start": OFFSET, "end": OFFSET, "from": OFFSET, "to": OFFSET, "speaker": TEXT,
            "chapter": {**LIMIT, "description": "Saved chapter number from get_chapters. Omit time offsets when supplied."},
            "cursor": {"type": ["integer", "string"], "minimum": 0, "pattern": r"^[0-9]+:[0-9]+$",
                       "description": "Pass next_cursor from the prior page with the same transcript filters."},
            "max_chars": {"type": "integer", "minimum": 1000, "maximum": 60000},
        }),
        tool("get_chapters", "List saved Timeline chapters for a meeting or session, with start and end offsets in seconds.", {
            **MEETING, **SESSION,
        }),
        tool("get_meeting_notes", "Read saved summary, overview, and personal notes for a meeting or session.", {
            **MEETING, **SESSION,
        }),
        tool("list_annotations", "List saved screen annotations, newest first.", {"limit": {**LIMIT, "maximum": 200}}),
        tool("get_annotation", "Read saved annotation context with narration, frame times, optional strokes, and an optional inline contact sheet.", {
            **ANNOTATION,
            "cursor": {"type": "integer", "minimum": 0},
            "max_chars": {"type": "integer", "minimum": 1000, "maximum": 60000},
            "include_contact_sheet": {**BOOLEAN, "description": "Include the image. Defaults to true on the first page."},
            "include_strokes": {**BOOLEAN, "description": "Include recorded drawing stroke timestamps when available. Defaults to false."},
        }, ("annotation_id",)),
        tool("list_dictations", "List or search retained dictation history.", {
            "since": {**TEXT, "description": "Include dictations from this date or time onward (e.g. today, 7d, ISO date)."},
            "until": {**TEXT, "description": "Stop before this date or time. A date includes that entire day."},
            "app": {**TEXT, "description": "Match the exact application name, ignoring case."},
            "grep": {**TEXT, "description": "Match a literal substring in raw or final text."},
            "search": {**TEXT, "description": "Rank raw and final text with fuzzy transcript search."},
            "raw": {**BOOLEAN, "description": "Include the original transcript before output processing."},
            "oldest_first": {**BOOLEAN, "description": "Return oldest matching dictations first. Cannot be combined with search."},
            "offset": {"type": "integer", "minimum": 0, "maximum": 100000},
            "limit": {**LIMIT, "maximum": 200},
        }),
        tool("transcribe_file", "Transcribe a local audio or video file with optional speaker diarization.", {
            "path": {**TEXT, "description": "Path to a local audio or video file."},
            "diarize": {**BOOLEAN, "description": "Label speakers with timestamps. Defaults to false."},
            "languages": {
                "type": "array",
                "items": TEXT,
                "description": "Optional ISO language hint codes (for example [\"en\"]). Omit to detect automatically.",
            },
            "model": {**TEXT, "enum": list(SPEECH_MODEL_IDS),
                      "description": "Optional speech model override. Omit to use Jaro's selected model."},
        }, ("path",)),
    )
}


def _reject_non_finite(token):
    raise ValueError(f"Non-finite JSON value: {token}")


def _finite_float(token):
    value = float(token)
    if not math.isfinite(value):
        _reject_non_finite(token)
    return value


def _validate_args(name, args):
    schema = TOOLS[name]["inputSchema"]
    if not isinstance(args, dict) or set(args) - schema["properties"].keys() or set(schema["required"]) - args.keys():
        raise ValueError("Invalid tool arguments.")
    for key, value in args.items():
        spec = schema["properties"][key]
        kind = spec["type"]
        kinds = kind if isinstance(kind, list) else [kind]
        valid = (
            ("string" in kinds and isinstance(value, str) and ("enum" not in spec or value in spec["enum"])
             and ("pattern" not in spec or re.fullmatch(spec["pattern"], value))) or
            ("boolean" in kinds and type(value) is bool) or
            ("integer" in kinds and type(value) is int and spec["minimum"] <= value <= spec.get("maximum", value)) or
            ("number" in kinds and type(value) in (int, float) and math.isfinite(value)) or
            ("array" in kinds and isinstance(value, list)
             and all(isinstance(item, str) for item in value))
        )
        if not valid:
            raise ValueError(f"Invalid value for {key}.")


def _resolve_target(args, *, required=False):
    meeting_id = args.get("meeting_id")
    session_id = args.get("session_id")
    if meeting_id is not None and session_id is not None:
        raise ValueError("Provide either meeting_id or session_id, not both.")
    if session_id is not None:
        return session_id, False
    if meeting_id is not None:
        # Preserve "latest" meeting semantics while allowing explicit UUID/prefix lookup across all sessions.
        return meeting_id, meeting_id == "latest"
    if required:
        raise ValueError("Provide meeting_id or session_id.")
    return None, True


def _session_kind(row):
    if row.get("annotation"):
        return "annotation"
    if row.get("meeting"):
        return "meeting"
    return "session"


def default_history_reader(library_root, **filters):
    if sys.platform in ("linux", "win32"):
        from portable_dictation_history import PortableDictationHistory

        return PortableDictationHistory(library_root).page(**filters)
    from saved_dictations import history_page, preferences_path

    return history_page(preferences_path(), **filters)


def default_transcriber(library_root, path, **options):
    from jardctl import transcribe_file_result

    return transcribe_file_result(library_root, path, **options)


def _invoke_transcriber(runner, path, *, languages, model, diarize, cancel=None):
    kwargs = {"languages": languages, "model": model, "diarize": diarize}
    if cancel is not None:
        try:
            params = inspect.signature(runner).parameters
        except (TypeError, ValueError):
            params = {}
        if "cancel" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kwargs["cancel"] = cancel
    return runner(path, **kwargs)


def call(library, name, args, live=None, history_reader=None, transcriber=None, cancel=None):
    _validate_args(name, args)
    if name == "transcribe_file":
        path = args["path"]
        if not path.strip():
            raise ValueError("Provide a file path.")
        runner = transcriber or (lambda target, **opts: default_transcriber(library.root, target, **opts))
        return _invoke_transcriber(
            runner,
            path,
            languages=args.get("languages") or (),
            model=args.get("model"),
            diarize=args.get("diarize", False),
            cancel=cancel,
        )
    if name == "list_annotations":
        return {"annotations": library.annotations(limit=args.get("limit", 20))}
    if name == "get_annotation":
        include_strokes = args.get("include_strokes", False)
        detail = annotation_detail(library, args["annotation_id"], include_capture=include_strokes)
        result = {
            **annotation_context(detail, cursor=args.get("cursor", 0), max_chars=args.get("max_chars", 15000)),
            "status": detail["status"],
            "frames": detail["frames"],
            "contact_sheet_uri": ANNOTATION_URI + detail["id"] + "/contact-sheet" if detail["contactSheetPath"] else None,
        }
        if include_strokes:
            from annotation_package import capture_document, stroke_times

            try:
                result["strokes"] = stroke_times(capture_document(detail))
            except ValueError:
                result["strokes"] = []
        return result
    if name == "list_dictations":
        reader = history_reader or (lambda **f: default_history_reader(library.root, **f))
        return reader(
            since=args.get("since"),
            until=args.get("until"),
            app=args.get("app"),
            grep=args.get("grep"),
            search=args.get("search"),
            raw=args.get("raw", False),
            oldest_first=args.get("oldest_first", False),
            offset=args.get("offset", 0),
            limit=args.get("limit", 20),
            legacy=False,
        )
    filters = {
        "since": args.get("since"),
        "until": args.get("until"),
        "live": live,
        "include_in_progress": args.get("include_in_progress", True),
    }
    if name == "list_meetings":
        return {"meetings": meetings(library, args.get("query", ""), args.get("limit", 20), **filters)}
    if name == "list_sessions":
        kind = args.get("kind", "all")
        rows = meetings(library, args.get("query", ""), limit=None, meetings_only=kind == "meeting", **filters)
        if kind != "all":
            rows = [row for row in rows if _session_kind(row) == kind]
        limit = args.get("limit", 20)
        return {"sessions": [{**row, "kind": _session_kind(row)} for row in rows[:limit]]}
    if name == "search_transcripts":
        identifier, meetings_only = _resolve_target(args)
        if args.get("include_sessions"):
            meetings_only = False
        return meeting_search_report(
            library, args["query"], args.get("limit", 10),
            identifier=identifier, fuzzy=args.get("fuzzy", True), meetings_only=meetings_only, **filters,
        )
    identifier, meetings_only = _resolve_target(args, required=True)
    if name == "get_chapters":
        return chapter_list(get_meeting(library, identifier, turns=False, live=live, meetings_only=meetings_only))
    if name == "get_meeting_notes":
        record = get_meeting(library, identifier, turns=False, live=live, meetings_only=meetings_only)
        title = (record.get("meetingBrief") or {}).get("title")
        return {"id": record["id"], "title": record["name"], **({"summaryTitle": title} if title else {}), **notes(record)}
    if {"from", "start"} <= args.keys() or {"to", "end"} <= args.keys():
        raise ValueError("Use one name for each transcript offset.")
    recording = get_meeting(library, identifier, live=live, meetings_only=meetings_only)
    if "chapter" in args:
        if {"from", "to", "start", "end"} & args.keys():
            raise ValueError("Use either a chapter or transcript time offsets.")
        detail = chapter_detail(recording, args["chapter"], speaker=args.get("speaker"))
    else:
        detail = meeting_detail(recording, args.get("start", args.get("from")), args.get("end", args.get("to")),
                               speaker=args.get("speaker"))
        detail.pop("notes")
    turns = detail["turns"]
    cursor = args.get("cursor", 0)
    index, offset = map(int, cursor.split(":")) if isinstance(cursor, str) else (cursor, 0)
    if index > len(turns) or (offset and (index == len(turns) or offset >= len(turns[index]["text"]))):
        raise ValueError("The cursor is beyond the transcript.")
    remaining = args.get("max_chars", 15000)
    page = []
    while index < len(turns) and remaining:
        turn = turns[index]
        end = offset + remaining
        text = turn["text"][offset:end]
        page.append({**turn, "text": text})
        if end < len(turn["text"]):
            return {**detail, "turns": page, "next_cursor": f"{index}:{end}"}
        remaining -= len(text)
        index += 1
        offset = 0
    return {**detail, "turns": page, "next_cursor": index if index < len(turns) else None}


def annotation_resource(library, uri):
    identifier, slash, kind = uri.removeprefix(ANNOTATION_URI).partition("/")
    detail = annotation_detail(library, identifier)
    if not slash:
        return {"uri": uri, "mimeType": "text/markdown", "text": annotation_context(detail)["markdown"]}
    if kind == "contact-sheet" and (image := inline_contact_sheet(library, detail["id"])):
        return {"uri": uri, "mimeType": "image/png", "blob": image}
    raise MissingSession(identifier)


def reply(library, incoming, live_snapshot=lambda **_: None, history_reader=None, transcriber=None, cancel=None):
    if not isinstance(incoming, dict) or incoming.get("jsonrpc") != "2.0" or not isinstance(incoming.get("method"), str):
        return {"id": None, "error": {"code": -32600, "message": "Invalid request."}}
    if "id" not in incoming:
        return None
    identifier, method = incoming["id"], incoming["method"]
    if type(identifier) not in (int, str):
        return {"id": None, "error": {"code": -32600, "message": "Invalid request ID."}}
    params = incoming.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return {"id": identifier, "error": {"code": -32602, "message": "Invalid parameters."}}
    meta = params.get("_meta")
    version = meta.get(PROTOCOL_VERSION) if isinstance(meta, dict) else None
    modern = version == CURRENT_VERSION
    if not modern and (method == "server/discover" or (version is not None and version not in VERSIONS)):
        supported = [CURRENT_VERSION] if method == "server/discover" else [CURRENT_VERSION, *VERSIONS]
        error = ({"code": -32022, "message": "Unsupported protocol version",
                  "data": {"supported": supported, "requested": version}}
                 if isinstance(version, str) else {"code": -32602, "message": "Missing or invalid protocol version."})
        return {"id": identifier, "error": error}
    if modern and not isinstance(meta.get(CLIENT_CAPABILITIES), dict):
        return {"id": identifier, "error": {"code": -32602, "message": "Missing or invalid client capabilities."}}
    if method == "server/discover":
        result = {"supportedVersions": [CURRENT_VERSION], "capabilities": CAPABILITIES, "instructions": INSTRUCTIONS,
                  "ttlMs": 300000, "cacheScope": "public"}
    elif method == "initialize" and not modern:
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if version in VERSIONS else VERSIONS[0],
            "capabilities": CAPABILITIES,
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": list(TOOLS.values())}
    elif method == "resources/list":
        result = {"resources": []}
    elif method == "resources/templates/list":
        result = {"resourceTemplates": [
            {"uriTemplate": MEETING_URI + "{meeting_id}", "name": "Saved meeting", "mimeType": "text/markdown"},
            {"uriTemplate": SESSION_URI + "{session_id}", "name": "Saved session", "mimeType": "text/markdown"},
            {"uriTemplate": ANNOTATION_URI + "{annotation_id}", "name": "Saved annotation context", "mimeType": "text/markdown"},
            {"uriTemplate": ANNOTATION_URI + "{annotation_id}/contact-sheet", "name": "Annotation contact sheet", "mimeType": "image/png"},
        ]}
    elif method == "resources/read":
        uri = params.get("uri")
        if isinstance(uri, str) and uri.startswith(ANNOTATION_URI):
            try:
                resource = annotation_resource(library, uri)
            except (ValueError, MissingSession, sqlite3.Error):
                return {"id": identifier, "error": {"code": -32002, "message": "Annotation resource not found."}}
            result = {"contents": [resource]}
        else:
            is_meeting = isinstance(uri, str) and uri.startswith(MEETING_URI)
            is_session = isinstance(uri, str) and uri.startswith(SESSION_URI)
            if not (is_meeting or is_session):
                return {"id": identifier, "error": {"code": -32002, "message": "Resource not found."}}
            try:
                key = uri.removeprefix(MEETING_URI if is_meeting else SESSION_URI)
                detail = meeting_detail(get_meeting(library, key, live=live_snapshot(), meetings_only=is_meeting and key == "latest"))
                text = render_export(detail, "md", use_24_hour=use_24_hour_clock(library), companion=True)
                result = {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": text}]}
            except (ValueError, MissingSession, sqlite3.Error):
                label = "Meeting" if is_meeting else "Session"
                return {"id": identifier, "error": {"code": -32002, "message": f"{label} resource not found."}}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOLS:
            return {"id": identifier, "error": {"code": -32602, "message": "Unknown tool."}}
        try:
            args = params.get("arguments")
            if args is None:
                args = {}
            needs_live = name in ("list_meetings", "list_sessions", "search_transcripts", "get_transcript", "get_meeting_notes", "get_chapters")
            live = (
                live_snapshot(turns=name in ("get_transcript", "search_transcripts"))
                if needs_live and isinstance(args, dict) and args.get("include_in_progress", True) else None
            )
            data = call(library, name, args, live, history_reader=history_reader, transcriber=transcriber, cancel=cancel)
            content = [{"type": "text", "text": json.dumps(data, ensure_ascii=False, allow_nan=False)}]
            if name == "get_annotation" and args.get("include_contact_sheet", not args.get("cursor")):
                if image := inline_contact_sheet(library, data["id"]):
                    content.append({"type": "image", "mimeType": "image/png", "data": image})
            result = {"content": content}
        except (MissingSession, sqlite3.Error, ValueError, RuntimeError, OSError, OverflowError) as error:
            subject = "annotation" if name in ANNOTATION_TOOLS else "dictation" if name == "list_dictations" else "session" if (
                isinstance(params.get("arguments"), dict) and "session_id" in params["arguments"]
            ) else "meeting"
            message = (
                f"{subject.capitalize()} not found." if isinstance(error, MissingSession) else
                f"The saved {subject} library is unavailable." if isinstance(error, sqlite3.Error) else str(error)
            )
            result = {"isError": True, "content": [{"type": "text", "text": message}]}
    else:
        return {"id": identifier, "error": {"code": -32601, "message": "Method not found."}}
    if modern:
        result.update(resultType="complete", _meta={"io.modelcontextprotocol/serverInfo": SERVER_INFO})
        if method in ("tools/list", "resources/list", "resources/templates/list"):
            result.update(ttlMs=300000, cacheScope="public")
        elif method == "resources/read":
            result.update(ttlMs=0, cacheScope="private")
    return {"id": identifier, "result": result}


def _is_async_tool_request(incoming):
    if not isinstance(incoming, dict) or incoming.get("jsonrpc") != "2.0" or incoming.get("method") != "tools/call":
        return False
    if "id" not in incoming or type(incoming["id"]) not in (int, str):
        return False
    params = incoming.get("params")
    return isinstance(params, dict) and params.get("name") == "transcribe_file"


def serve(library, live_snapshot=lambda **_: None, history_reader=None, transcriber=None):
    write_lock = threading.Lock()
    state_lock = threading.Lock()
    in_flight = {}
    broken_pipe = threading.Event()

    def emit(result):
        if result is None or broken_pipe.is_set():
            return False
        encoded = json.dumps({"jsonrpc": "2.0", **result}, ensure_ascii=False, allow_nan=False)
        with write_lock:
            try:
                print(encoded, flush=True)
            except BrokenPipeError:
                broken_pipe.set()
                return False
        return True

    def run_async(incoming):
        req_id = incoming["id"]
        key = (type(req_id), req_id)
        cancel = threading.Event()

        def worker():
            try:
                result = reply(
                    library, incoming, live_snapshot,
                    history_reader=history_reader, transcriber=transcriber, cancel=cancel,
                )
            finally:
                with state_lock:
                    in_flight.pop(key, None)
            if not cancel.is_set():
                emit(result)

        thread = threading.Thread(target=worker, daemon=True)
        with state_lock:
            in_flight[key] = (cancel, thread)
        thread.start()

    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                incoming = json.loads(line, parse_constant=_reject_non_finite, parse_float=_finite_float)
            except (json.JSONDecodeError, ValueError):
                if not emit({"id": None, "error": {"code": -32700, "message": "Invalid JSON."}}):
                    return
                continue
            if (isinstance(incoming, dict) and incoming.get("jsonrpc") == "2.0"
                    and incoming.get("method") == "notifications/cancelled" and "id" not in incoming):
                params = incoming.get("params")
                if isinstance(params, dict) and type(params.get("requestId")) in (int, str):
                    req_id = params["requestId"]
                    with state_lock:
                        active = in_flight.get((type(req_id), req_id))
                    if active is not None:
                        active[0].set()
                continue
            if _is_async_tool_request(incoming):
                run_async(incoming)
                continue
            result = reply(
                library, incoming, live_snapshot,
                history_reader=history_reader, transcriber=transcriber,
            )
            if result is not None and not emit(result):
                return
    finally:
        with state_lock:
            pending = list(in_flight.values())
        if broken_pipe.is_set():
            for cancel, _ in pending:
                cancel.set()
        for _, thread in pending:
            thread.join()
