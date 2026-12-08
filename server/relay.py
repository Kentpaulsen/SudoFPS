#!/usr/bin/env python3
"""PixelEscape relay server.

Pairs players by a short join code and forwards game traffic between them
over WebSocket. No game logic lives here; the host player's game is the
authority. Works behind Caddy or a Cloudflare Tunnel (plain ws on localhost).

Control messages are JSON text frames:
  client -> {"op":"host"}                      server -> {"op":"hosted","code":"K7QXM","id":1,"token":"..."}
  client -> {"op":"host","keep":300}           same, and if the host's socket drops the room is kept for up to `keep` seconds
                                               (others get peer_left id 1, not closed) so the host can come back
  client -> {"op":"host","code":"K7QXM","token":"..."}   the host comes back to its room (token from the first hosted reply):
                                               the old socket, if the relay has not noticed it is dead yet, is replaced;
                                               others get peer_joined id 1. A code with no room (after a relay restart, or
                                               after the grace ran out) is simply created again if it is free.
  client -> {"op":"join","code":"K7QXM"}       server -> {"op":"joined","code":"K7QXM","id":N,"peers":[1,...]}
  host   <- {"op":"peer_joined","id":N}        all    <- {"op":"peer_left","id":N}
  all    <- {"op":"closed","reason":"host_left"}
  client -> {"op":"ping"}                      server -> {"op":"pong"}
  errors    {"op":"error","reason":"..."}

Game messages are binary frames: 4-byte big-endian target id (0 = everyone
else in the room) followed by the payload. The server replaces the target id
with the sender's id before forwarding.

Works with websockets 10.x (Debian 12) and 13+ (Debian 13).
"""
import asyncio
import json
import logging
import os
import secrets
import signal
import struct
import time
from http import HTTPStatus

import websockets

try:                                    # websockets 13+ (Debian 13): new asyncio API
    from websockets.asyncio.server import serve as ws_serve
    NEW_API = True
except ImportError:                     # websockets 10-12 (Debian 12)
    ws_serve = websockets.serve
    NEW_API = False

HOST = os.environ.get("RELAY_HOST", "127.0.0.1")
PORT = int(os.environ.get("RELAY_PORT", "8090"))
MAX_PEERS = int(os.environ.get("RELAY_MAX_PEERS", "8"))
MAX_ROOMS = int(os.environ.get("RELAY_MAX_ROOMS", "200"))
MAX_MSG = 64 * 1024
MAX_KEEP = 900          # longest grace a host may ask for, seconds
CODE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no I, L, O, 0, 1
CODE_LEN = 5
VERSION = "1"

log = logging.getLogger("relay")
rooms = {}          # code -> Room
started = time.time()


class Room:
    def __init__(self, code, host_ws):
        self.code = code
        self.peers = {1: host_ws}
        self.next_id = 2
        self.created = time.time()
        self.token = secrets.token_urlsafe(12)
        self.keep = 0               # seconds the room outlives its host (0 = closed at once, the original behaviour)
        self.grace = None           # the task that closes the room when the host does not come back

    def add(self, ws):
        pid = self.next_id
        self.next_id += 1
        self.peers[pid] = ws
        return pid


def new_code():
    for _ in range(100):
        c = "".join(secrets.choice(CODE_CHARS) for _ in range(CODE_LEN))
        if c not in rooms:
            return c
    raise RuntimeError("no free code")


async def send_json(ws, obj):
    try:
        await ws.send(json.dumps(obj))
    except websockets.ConnectionClosed:
        pass


async def send_bin(ws, data):
    try:
        await ws.send(data)
    except websockets.ConnectionClosed:
        pass


def _status_body():
    return json.dumps({
        "service": "pixelescape-relay",
        "version": VERSION,
        "rooms": len(rooms),
        "players": sum(len(r.peers) for r in rooms.values()),
        "uptime_s": int(time.time() - started),
    }) + "\n"


def health_new(connection, request):
    """Plain HTTP answers for anything that is not a WebSocket upgrade (websockets 13+)."""
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return None
    resp = connection.respond(HTTPStatus.OK, _status_body())
    resp.headers["Content-Type"] = "application/json"
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


async def health(path, headers):
    """Same for websockets 10-12."""
    if headers.get("Upgrade", "").lower() == "websocket":
        return None
    body = _status_body().encode()
    return HTTPStatus.OK, [("Content-Type", "application/json"),
                           ("Access-Control-Allow-Origin", "*")], body


async def handler(ws, path=None):
    room = None
    pid = 0
    try:
        async for msg in ws:
            if isinstance(msg, str):
                try:
                    m = json.loads(msg)
                    op = m.get("op")
                except (ValueError, AttributeError):
                    await send_json(ws, {"op": "error", "reason": "bad_json"})
                    continue
                if op == "ping":
                    await send_json(ws, {"op": "pong"})
                elif op == "host" and room is None:
                    keep = m.get("keep", 0)
                    keep = max(0, min(int(keep), MAX_KEEP)) if isinstance(keep, (int, float)) and not isinstance(keep, bool) else 0
                    want = str(m.get("code", "")).strip().upper()
                    r = rooms.get(want) if want else None
                    if r is not None and m.get("token") and secrets.compare_digest(str(m.get("token")), r.token):
                        # the host is back: take over its room (replacing the old socket if it is still listed)
                        room = r
                        pid = 1
                        old = r.peers.get(1)
                        r.peers[1] = ws
                        r.keep = keep or r.keep
                        if r.grace is not None:
                            r.grace.cancel()
                            r.grace = None
                        if old is not None and old is not ws:
                            try:
                                await old.close()
                            except Exception:
                                pass
                        log.info("room %s: host is back (%d in room)", r.code, len(r.peers))
                        await send_json(ws, {"op": "hosted", "code": r.code, "id": 1, "token": r.token})
                        for oid, ows in list(r.peers.items()):
                            if oid != 1:
                                await send_json(ows, {"op": "peer_joined", "id": 1})
                        continue
                    if want and r is not None:
                        await send_json(ws, {"op": "error", "reason": "code_taken"})
                        continue
                    if len(rooms) >= MAX_ROOMS:
                        await send_json(ws, {"op": "error", "reason": "server_full"})
                        continue
                    if want and len(want) == CODE_LEN and all(ch in CODE_CHARS for ch in want):
                        code = want                     # asking for a code that is free: a returning host after a restart or a lapsed grace
                    else:
                        code = new_code()
                    room = Room(code, ws)
                    room.keep = keep
                    rooms[code] = room
                    pid = 1
                    log.info("room %s hosted (%d rooms, keep %ds)", code, len(rooms), keep)
                    await send_json(ws, {"op": "hosted", "code": code, "id": 1, "token": room.token})
                elif op == "join" and room is None:
                    code = str(m.get("code", "")).strip().upper()
                    r = rooms.get(code)
                    if r is None:
                        await send_json(ws, {"op": "error", "reason": "no_such_room"})
                        continue
                    if len(r.peers) >= MAX_PEERS:
                        await send_json(ws, {"op": "error", "reason": "room_full"})
                        continue
                    room = r
                    others = list(r.peers.keys())
                    pid = r.add(ws)
                    log.info("room %s: player %d joined (%d in room)", code, pid, len(r.peers))
                    await send_json(ws, {"op": "joined", "code": code, "id": pid, "peers": others})
                    for oid in others:
                        await send_json(r.peers[oid], {"op": "peer_joined", "id": pid})
                else:
                    await send_json(ws, {"op": "error", "reason": "bad_op"})
            else:
                if room is None or len(msg) < 4:
                    continue
                if len(msg) > MAX_MSG:
                    await send_json(ws, {"op": "error", "reason": "too_big"})
                    continue
                (target,) = struct.unpack(">I", msg[:4])
                out = struct.pack(">I", pid) + msg[4:]
                if target == 0:
                    for oid, ows in list(room.peers.items()):
                        if oid != pid:
                            await send_bin(ows, out)
                else:
                    tws = room.peers.get(target)
                    if tws is not None and target != pid:
                        await send_bin(tws, out)
    except websockets.ConnectionClosed:
        pass
    finally:
        if room is not None and room.peers.get(pid) is ws:     # a socket that was replaced by a returning host leaves quietly
            room.peers.pop(pid, None)
            if pid == 1 and room.keep > 0 and room.peers:
                log.info("room %s: host dropped, keeping the room for %ds", room.code, room.keep)
                for ows in list(room.peers.values()):
                    await send_json(ows, {"op": "peer_left", "id": 1})
                room.grace = asyncio.create_task(close_after(room))
            elif pid == 1:
                rooms.pop(room.code, None)
                log.info("room %s closed (host left)", room.code)
                for ows in list(room.peers.values()):
                    await send_json(ows, {"op": "closed", "reason": "host_left"})
                    await ows.close()
            else:
                log.info("room %s: player %d left", room.code, pid)
                for ows in list(room.peers.values()):
                    await send_json(ows, {"op": "peer_left", "id": pid})
                if not room.peers and room.code in rooms and rooms[room.code] is room:
                    rooms.pop(room.code, None)


async def close_after(room):
    """The host did not come back inside its grace: close the room as if it had left."""
    try:
        await asyncio.sleep(room.keep)
    except asyncio.CancelledError:
        return
    if rooms.get(room.code) is room and room.peers.get(1) is None:
        rooms.pop(room.code, None)
        log.info("room %s closed (host did not come back in %ds)", room.code, room.keep)
        for ows in list(room.peers.values()):
            await send_json(ows, {"op": "closed", "reason": "host_left"})
            try:
                await ows.close()
            except Exception:
                pass


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stop = asyncio.get_running_loop().create_future()
    for s in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(s, stop.set_result, None)
    async with ws_serve(handler, HOST, PORT, process_request=health_new if NEW_API else health,
                                max_size=MAX_MSG + 16, ping_interval=20, ping_timeout=20):
        log.info("PixelEscape relay listening on %s:%d (websockets %s)", HOST, PORT, websockets.__version__)
        await stop


if __name__ == "__main__":
    asyncio.run(main())
