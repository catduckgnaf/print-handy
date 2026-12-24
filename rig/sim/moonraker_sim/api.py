"""Moonraker's endpoints for one simulated printer, and the request log and holds a test uses."""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import re
import time

from . import gcode
from .control import Control
from .gcode import GcodeError
from .printer import NOT_CONNECTED
from .server import ApiError, Drop, Raw

LOG_LIMIT = 20000
# JSON-RPC names that are not simply GET on the path the dots spell.
RPC = {
    "printer.gcode.script": ("POST", "/printer/gcode/script"),
    "printer.print.start": ("POST", "/printer/print/start"),
    "printer.print.pause": ("POST", "/printer/print/pause"),
    "printer.print.resume": ("POST", "/printer/print/resume"),
    "printer.print.cancel": ("POST", "/printer/print/cancel"),
    "printer.emergency_stop": ("POST", "/printer/emergency_stop"),
    "printer.restart": ("POST", "/printer/restart"),
    "printer.firmware_restart": ("POST", "/printer/firmware_restart"),
    "server.files.get_directory": ("GET", "/server/files/directory"),
    "server.database.get_item": ("GET", "/server/database/item"),
    "server.database.post_item": ("POST", "/server/database/item"),
    "server.database.delete_item": ("DELETE", "/server/database/item"),
    "server.spoolman.get_spool_id": ("GET", "/server/spoolman/spool_id"),
    "server.spoolman.post_spool_id": ("POST", "/server/spoolman/spool_id"),
    "server.spoolman.proxy": ("POST", "/server/spoolman/proxy"),
}


class Api:
    def __init__(self, printer):
        self.printer = printer
        self.log, self.sequence = [], 0
        self.holds = []    # waiting for a request
        self.holding = []  # used up, but still keeping a request waiting
        self.control = Control(self)
        get, post = "GET", "POST"
        self.routes = {
            (get, "/server/info"): self.server_info,
            (get, "/server/config"): self.server_config,
            (post, "/server/restart"): self.server_restart,
            (get, "/server/gcode_store"): self.gcode_store,
            (get, "/server/job_queue/status"): lambda a: {"queued_jobs": [], "queue_state": "ready"},
            (get, "/server/webcams/list"): lambda a: {"webcams": []},
            (get, "/server/history/list"): self.history_list,
            (get, "/server/history/job"): self.history_job,
            (get, "/server/history/totals"): self.history_totals,
            (get, "/server/files/list"): self.files_list,
            (get, "/server/files/directory"): self.files_directory,
            (get, "/server/files/metadata"): self.files_metadata,
            (get, "/server/database/item"): self.database_get,
            (post, "/server/database/item"): self.database_post,
            ("DELETE", "/server/database/item"): self.database_delete,
            (get, "/printer/info"): self.printer_info,
            (get, "/printer/objects/list"): lambda a: {"objects": printer.personality.listed_objects()},
            (get, "/printer/objects/query"): self.objects_query,
            (post, "/printer/objects/query"): self.objects_query,
            (post, "/printer/gcode/script"): self.gcode_script,
            (post, "/printer/print/start"): self.print_start,
            (post, "/printer/print/pause"): lambda a: self.script("PAUSE"),
            (post, "/printer/print/resume"): lambda a: self.script("RESUME"),
            (post, "/printer/print/cancel"): lambda a: self.script("CANCEL_PRINT"),
            (post, "/printer/emergency_stop"): self.emergency_stop,
            (post, "/printer/restart"): self.restart,
            (post, "/printer/firmware_restart"): self.restart,
        }
        if printer.spoolman:
            self.routes.update({
                (get, "/server/spoolman/spool_id"): lambda a: {"spool_id": printer.spoolman.spool_id},
                (post, "/server/spoolman/spool_id"): self.spool_set,
                (get, "/server/spoolman/status"): self.spoolman_status,
                (post, "/server/spoolman/proxy"): self.spoolman_proxy,
            })

    # ---------------------------------------------------------------- entry points
    async def handle(self, request):
        self.printer.advance()
        if request.path.startswith("/_sim"):
            result = self.control.handle(request)
            result = await result if inspect.isawaitable(result) else result
            self.printer.advance()
            self.printer.publish()
            return result
        entry = self.note(request)
        try:
            await self._hold(request, "before", entry)
            result = await self._dispatch(request, entry)
            await self._hold(request, "after", entry)
        except ApiError as exc:
            entry.update(status=exc.code, error=exc.message)
            raise
        except Drop:
            entry.update(status=0, error="connection dropped by a hold")
            raise
        entry["status"] = result.status if isinstance(result, Raw) else 200
        self.printer.publish()
        return result

    async def call(self, connection, method, params):
        """One JSON-RPC call: the subscription here, everything else through the HTTP routes."""
        from .server import Request
        if method == "server.connection.identify":
            return {"connection_id": id(connection)}
        verb, path = RPC.get(method, ("GET", "/" + method.replace(".", "/")))
        if method == "printer.objects.subscribe":
            path = "/printer/objects/subscribe"
        if not isinstance(params, dict):
            raise ApiError(-32602, "Invalid params")
        request = Request(verb, path, [], source="websocket", json_body=params, args=dict(params))
        if method != "printer.objects.subscribe":
            result = await self.handle(request)
            return result.body if isinstance(result, Raw) else result
        entry = self.note(request)
        self.printer.advance()
        self.need_klippy()
        objects = params.get("objects") or {}
        connection.subscriptions = dict(objects)
        status = self.printer.query(objects)
        connection.sent = {name: dict(fields) for name, fields in status.items()}
        entry["status"] = 200
        return {"eventtime": self.printer.now, "status": status}

    def opened(self, connection):
        self.printer.connections.add(connection)

    def closed(self, connection):
        self.printer.connections.discard(connection)

    def note(self, request):
        self.sequence += 1
        entry = {"n": self.sequence, "time": time.time(), "source": request.source, "method": request.method,
                 "path": request.path, "query": dict(request.query), "body": request.json_body, "status": None}
        self.log.append(entry)
        del self.log[:-LOG_LIMIT]
        return entry

    async def _hold(self, request, when, entry):
        """Apply a matching hold from /_sim/hold: wait, then answer, fail or hang up."""
        for hold in list(self.holds):
            if not hold.matches(request, when):
                continue
            hold.used += 1
            if hold.count and hold.used >= hold.count:
                self.holds.remove(hold)
            entry["held"] = hold.id
            self.holding.append(hold)
            try:
                await asyncio.wait_for(hold.released.wait(), hold.seconds)
            except TimeoutError:
                pass
            finally:
                self.holding.remove(hold)
            self.printer.advance()
            if hold.drop:
                raise Drop
            if hold.status:
                raise ApiError(hold.status, hold.message)
            return

    async def _dispatch(self, request, entry):
        method, path = request.method, request.path
        fixed = self.printer.personality.responses.get(path)
        handler = self.routes.get((method, path))
        if handler is not None:
            result = handler(request.args)
        elif fixed is not None and method == "GET":
            result = fixed
        elif method == "POST" and path == "/server/files/upload":
            result = await self.upload(request, entry)
        elif path.startswith("/server/files/") and method in ("GET", "DELETE"):
            result = self.file(method, path[len("/server/files/"):])
        else:
            entry["unhandled"] = True
            raise ApiError(404, "Not Found")
        return await result if inspect.isawaitable(result) else result

    # ---------------------------------------------------------------- printer
    def need_klippy(self):
        if self.printer.klippy == "disconnected":
            raise ApiError(503, NOT_CONNECTED)

    def printer_info(self, _args):
        self.need_klippy()
        return {**self.printer.personality.printer_info,
                **{k: self.printer.objects["webhooks"][k] for k in ("state", "state_message")}}

    def objects_query(self, args):
        self.need_klippy()
        wanted = args["objects"] if isinstance(args.get("objects"), dict) else {
            name: [f for f in fields.split(",") if f] or None for name, fields in args.items()}
        return {"eventtime": self.printer.now, "status": self.printer.query(wanted)}

    async def script(self, text):
        self.need_klippy()
        try:
            await self.printer.run(text)
        except GcodeError as exc:
            raise ApiError(400, str(exc)) from None
        return "ok"

    def gcode_script(self, args):
        if not isinstance(args.get("script"), str):
            raise ApiError(400, "Missing Argument: script")
        return self.script(args["script"])

    def print_start(self, args):
        name = args.get("filename")
        if not name:
            raise ApiError(400, "Missing Argument: filename")
        return self.script(f'SDCARD_PRINT_FILE FILENAME="{name}"')

    def emergency_stop(self, _args):
        self.need_klippy()
        self.printer.shutdown("Shutdown due to webhooks request")
        return "ok"

    def restart(self, _args):
        self.printer.klippy_down(self.printer.personality.restart_s)
        return "ok"

    # ---------------------------------------------------------------- server
    def server_info(self, _args):
        up = self.printer.klippy != "disconnected"
        info = {"components": [], "failed_components": [], "warnings": [], "registered_directories": [],
                "moonraker_version": "?", "api_version": [1, 5, 0], "api_version_string": "1.5.0"}
        return {**info, **self.printer.personality.server_info, "klippy_connected": up,
                "klippy_state": self.printer.klippy, "websocket_count": len(self.printer.connections)}

    def server_config(self, _args):
        spoolman = self.printer.spoolman
        config = {"server": {"host": "0.0.0.0", "port": 7125}}
        if spoolman and spoolman.url:
            config["spoolman"] = {"server": spoolman.url, "sync_rate": 5}
        return {"config": config, "orig": config, "files": [{"filename": "moonraker.conf",
                                                              "sections": sorted(config)}]}

    def server_restart(self, _args):
        for connection in list(self.printer.connections):
            asyncio.get_running_loop().call_later(0.2, connection.close)
        return "ok"

    def gcode_store(self, args):
        count = int(args.get("count") or 1000)
        return {"gcode_store": list(self.printer.console)[-count:]}

    # ---------------------------------------------------------------- history
    def history_list(self, args):
        jobs = list(self.printer.records["history"])
        if args.get("order", "desc") == "desc":
            jobs.reverse()
        since, before = float(args.get("since") or 0), float(args.get("before") or 1e12)
        jobs = [j for j in jobs if since <= j["start_time"] <= before]
        start, limit = int(args.get("start") or 0), int(args.get("limit") or 50)
        return {"count": len(jobs), "jobs": jobs[start:start + limit]}

    def history_job(self, args):
        for job in self.printer.records["history"]:
            if job["job_id"] == args.get("uid"):
                return {"job": job}
        raise ApiError(404, f"Invalid job uid: {args.get('uid')}")

    def history_totals(self, _args):
        zero = dict.fromkeys(("total_time", "total_print_time", "total_filament_used", "longest_job",
                              "longest_print"), 0.0)
        return {"job_totals": {"total_jobs": 0, **zero, **self.printer.records["totals"]}}

    # ---------------------------------------------------------------- files
    def _item(self, root, path):
        base, stat = self.printer.files[root], path.stat()
        return {"path": path.relative_to(base).as_posix(), "modified": stat.st_mtime, "size": stat.st_size,
                "permissions": "rw"}

    def files_list(self, args):
        root = args.get("root") or "gcodes"
        if root not in self.printer.files:
            return []
        return [self._item(root, p) for p in sorted(self.printer.files[root].rglob("*")) if p.is_file()]

    def files_directory(self, args):
        root, _, below = (args.get("path") or "gcodes").strip("/").partition("/")
        answer = {"dirs": [], "files": [], "disk_usage": {"total": 1, "used": 0, "free": 1},
                  "root_info": {"name": root, "permissions": "rw"}}
        if root == "logs":
            answer["files"] = [{"filename": "klippy.log", "modified": time.time(), "size": len(self._klippy_log()),
                                "permissions": "r"}]
        elif root in self.printer.files:
            folder = self.printer.path(root, below or ".")
            if folder is None or not folder.is_dir():
                raise ApiError(400, f"Directory does not exist ({root}/{below})")
            for path in sorted(folder.iterdir()):
                stat = path.stat()
                entry = {"modified": stat.st_mtime, "size": stat.st_size, "permissions": "rw"}
                if path.is_dir():
                    answer["dirs"].append({**entry, "dirname": path.name})
                else:
                    answer["files"].append({**entry, "filename": path.name})
        elif root not in self.printer.personality.server_info.get("registered_directories", ()):
            raise ApiError(400, f"Invalid root path ({root})")
        return answer

    def files_metadata(self, args):
        name = args.get("filename") or ""
        path = self.printer.path("gcodes", name)
        if path is None or not path.is_file() or path.suffix != ".gcode":
            raise ApiError(404, f"Metadata not available for <{name}>")
        jobs = [j for j in self.printer.records["history"] if j["filename"] == name]
        return {**gcode.metadata(path), "filename": name, "print_start_time": jobs[-1]["start_time"] if jobs else None,
                "job_id": jobs[-1]["job_id"] if jobs else None}

    def _klippy_log(self):
        return "\n".join(row["message"] for row in self.printer.console).encode()

    def file(self, method, name):
        root, _, below = name.partition("/")
        if method == "GET" and name in ("klippy.log", "logs/klippy.log"):
            return Raw(self._klippy_log(), "text/plain")
        path = self.printer.path(root, below)
        if path is None or not path.is_file():
            raise ApiError(404, f"File {name} does not exist")
        if method == "GET":
            return Raw(path.read_bytes(), "application/json" if path.suffix == ".json" else "application/octet-stream")
        self._refuse_in_use(path)
        item = {**self._item(root, path), "root": root}
        path.unlink()
        self.printer.notify("notify_filelist_changed", {"action": "delete_file", "item": item})
        return {"item": item, "action": "delete_file"}

    def _refuse_in_use(self, path):
        if self.printer.job and self.printer.job.path == path:
            raise ApiError(403, "File is loaded, upload not permitted")

    async def upload(self, request, entry):
        fields, file_name, content = multipart(request.body, request.content_type)
        root = fields.get("root", "gcodes")
        folder = fields.get("path", "").strip("/")
        name = f"{folder}/{file_name}" if folder else file_name.lstrip("/")
        path = self.printer.path(root, name)
        digest = hashlib.sha256(content).hexdigest()
        entry["upload"] = {"root": root, "name": name, "size": len(content), "sha256": digest,
                           "checksum": fields.get("checksum")}
        if path is None:
            raise ApiError(400, f"Invalid upload target: {root}/{name}")
        self._refuse_in_use(path)
        expected = fields.get("checksum")
        if expected and expected.lower() != digest:
            raise ApiError(422, f"File checksum mismatch: expected {expected}, calculated {digest}")
        action = "modify_file" if path.exists() else "create_file"
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_bytes, content)
        item = {**self._item(root, path), "root": root}
        self.printer.notify("notify_filelist_changed", {"action": action, "item": item})
        started = False
        if root == "gcodes" and fields.get("print", "").lower() == "true":
            await self.print_start({"filename": name})
            started = True
        # Moonraker answers an upload without its usual "result" wrapper.
        return Raw({"item": item, "print_started": started, "print_queued": False, "action": action}, status=201)

    # ---------------------------------------------------------------- database
    def _namespace(self, args, create=False):
        name, database = args.get("namespace"), self.printer.records["database"]
        if not name:
            raise ApiError(400, "Missing Argument: namespace")
        if create:
            database.setdefault(name, {})
        if name not in database:
            raise ApiError(404, f"Namespace '{name}' not found")
        return name, database[name]

    def database_get(self, args):
        name, items = self._namespace(args)
        key = args.get("key")
        if key is not None and key not in items:
            raise ApiError(404, f"Key '{key}' in namespace '{name}' not found")
        return {"namespace": name, "key": key, "value": items if key is None else items[key]}

    def database_post(self, args):
        name, items = self._namespace(args, create=True)
        if "key" not in args or "value" not in args:
            raise ApiError(400, "Missing Argument: key and value")
        items[args["key"]] = args["value"]
        self.printer.save_records()
        return {"namespace": name, "key": args["key"], "value": args["value"]}

    def database_delete(self, args):
        found = self.database_get({"namespace": args.get("namespace"), "key": args.get("key") or ""})
        del self.printer.records["database"][found["namespace"]][found["key"]]
        self.printer.save_records()
        return found

    # ---------------------------------------------------------------- spoolman
    def spool_set(self, args):
        spool_id = args.get("spool_id")
        self.printer.set_spool(None if spool_id is None else int(spool_id))
        return {"spool_id": self.printer.spoolman.spool_id}

    def spoolman_status(self, _args):
        spoolman = self.printer.spoolman
        return {"spoolman_connected": bool(spoolman.url) and not spoolman.error, "spool_id": spoolman.spool_id,
                "pending_reports": [{"spool_id": s, "filament_used": mm} for s, mm in spoolman.pending.items()]}

    async def spoolman_proxy(self, args):
        method, path = args.get("request_method"), args.get("path") or ""
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE") or not path.startswith("/v1/"):
            raise ApiError(400, "Invalid spoolman proxy request")
        status, answer = await asyncio.to_thread(self.printer.spoolman.request, method, path, args.get("query"),
                                                 args.get("body"))
        failed = not 200 <= status < 300
        if not args.get("use_v2_response"):
            if failed:
                raise ApiError(status or 503, f"Spoolman request failed: {answer}")
            return answer
        error = {"status_code": status or 503, "message": str(answer)} if failed else None
        return {"response": None if failed else answer, "error": error}


_DISPOSITION = re.compile(rb'(\w+)="((?:[^"\\]|\\.)*)"')


def multipart(body, content_type):
    """(form fields, file name, file bytes) of an upload."""
    boundary = re.search(r'boundary="?([^";]+)"?', content_type)
    if not boundary:
        raise ApiError(400, "Upload is not multipart/form-data")
    mark = b"--" + boundary.group(1).encode()
    fields, name, content = {}, None, None
    at = body.find(mark)
    while at >= 0:
        start = at + len(mark) + 2
        after = body.find(b"\r\n" + mark, start)
        head_end = body.find(b"\r\n\r\n", start)
        if after < 0 or head_end < 0:
            break
        given = dict(_DISPOSITION.findall(body[start:head_end]))
        value = body[head_end + 4:after]
        if b"filename" in given:
            name = given[b"filename"].decode("utf-8", "replace").replace('\\"', '"').replace("%22", '"')
            content = value
        elif b"name" in given:
            fields[given[b"name"].decode()] = value.decode("utf-8", "replace")
        at = after + 2
    if not name or content is None:
        raise ApiError(400, "No file name specified in upload form")
    return fields, name, content
