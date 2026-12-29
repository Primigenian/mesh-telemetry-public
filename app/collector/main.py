"""Collector: the only process that talks to the MeshCore radio.

Loop (every few seconds):
  * run queued admin commands (scan radios, select radio, sync contacts, reconnect)
  * keep a connection to the active companion radio
  * log every advert heard (via the radio's RX log)
  * poll monitored nodes when due: login -> status -> telemetry
      - default every 30 min (per-node, admin-set)
      - no reply: retry 2 more times (RETRY_DELAYS, default 20 s apart), then wait for next cycle
      - no successful poll AND no advert for DROPOUT_HOURS (72): pause node + record reason
"""
import asyncio
import glob
import json
import logging
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from meshcore import EventType, MeshCore

from app import crypto, db

log = logging.getLogger("collector")

TZ = ZoneInfo(os.environ.get("TZ") or "UTC")
RETRY_DELAYS = [int(x) for x in os.environ.get("RETRY_DELAYS", "20,20").split(",")]
DROPOUT_HOURS = float(os.environ.get("DROPOUT_HOURS", "72"))
LOGIN_REFRESH_S = int(float(os.environ.get("LOGIN_REFRESH_HOURS", "3")) * 3600)
REQ_TIMEOUT = float(os.environ.get("REQUEST_TIMEOUT", "12"))
CONTACT_SYNC_S = 600
FW_CHECK_S = int(float(os.environ.get("FIRMWARE_CHECK_DAYS", "7")) * 86400)
FW_RETRY_S = 86400  # no answer: try again a day later
SERIAL_GLOBS = os.environ.get("SERIAL_GLOBS", "/dev/serial/by-id/*").split(",")


def fmt_local(ts: int | None) -> str:
    if not ts:
        return "never"
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")


def _jsonable(d: dict) -> dict:
    out = {}
    for k, v in d.items():
        if isinstance(v, (bytes, bytearray)):
            out[k] = v.hex()
        elif isinstance(v, (str, int, float, bool, list, dict)) or v is None:
            out[k] = v
        else:
            out[k] = str(v)
    return out


class Collector:
    def __init__(self):
        db.init()
        self.conn = db.connect()
        self.mc: MeshCore | None = None
        self.radio_path: str | None = None
        self.last_error: str | None = None
        self.next_connect_try = 0.0
        self.last_contact_sync = 0.0
        self.last_dropout_check = 0.0
        self.capture: dict | None = None  # SNR capture for the reply of the current poll
        self.radio_hash_mode = 0          # radio's path hash setting: 0 = 1-byte, 1 = 2-byte, ...
        self.static_kind = "static"       # static | backup: which static path the current attempt uses

    # ------------------------------------------------------------ status
    def heartbeat(self):
        info = {
            "ts": db.now(),
            "connected": self.mc is not None,
            "radio_path": self.radio_path,
            "error": self.last_error,
        }
        if self.mc is not None:
            si = self.mc.self_info or {}
            info.update(radio_name=si.get("name"), radio_pubkey=si.get("public_key"),
                        radio_freq=si.get("radio_freq"), radio_bw=si.get("radio_bw"),
                        radio_sf=si.get("radio_sf"), radio_cr=si.get("radio_cr"),
                        contacts=len(self.mc.contacts or {}), path_hash_size=self.radio_hash_mode + 1,
                        heard_1h=self.conn.execute("SELECT COUNT(*) FROM heard_packets WHERE ts>?",
                                                   (db.now() - 3600,)).fetchone()[0])
        db.set_setting(self.conn, "collector", json.dumps(info))

    # ------------------------------------------------------------ radio discovery
    def serial_candidates(self) -> list[str]:
        paths = []
        for g in SERIAL_GLOBS:
            paths.extend(sorted(glob.glob(g.strip())))
        return paths

    async def probe(self, path: str) -> dict | None:
        mc = None
        try:
            mc = await asyncio.wait_for(MeshCore.create_serial(path), timeout=10)
            if mc is None:
                return None
            si = dict(mc.self_info or {})
            dev = await mc.commands.send_device_query()
            if dev is not None and dev.type != EventType.ERROR:
                si["device"] = dev.payload
            return si
        except Exception as e:  # not a MeshCore companion, busy, or timed out
            log.info("probe %s: %s", path, e)
            return None
        finally:
            if mc is not None:
                try:
                    await mc.disconnect()
                except Exception:
                    pass

    async def scan_radios(self) -> list[dict]:
        found = []
        for path in self.serial_candidates():
            if self.mc is not None and path == self.radio_path:
                si = dict(self.mc.self_info or {})
            else:
                si = await self.probe(path)
            ok = 1 if si else 0
            self.conn.execute(
                "INSERT INTO radios(path,name,pubkey,info_json,last_seen,ok) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET name=excluded.name, pubkey=excluded.pubkey, "
                "info_json=excluded.info_json, last_seen=excluded.last_seen, ok=excluded.ok",
                (path, (si or {}).get("name"), (si or {}).get("public_key"),
                 json.dumps(_jsonable(si or {})), db.now(), ok))
            if si:
                found.append({"path": path, "name": si.get("name")})
        # forget radios that are no longer plugged in
        present = set(self.serial_candidates())
        for row in self.conn.execute("SELECT path FROM radios").fetchall():
            if row["path"] not in present:
                self.conn.execute("UPDATE radios SET ok=0 WHERE path=?", (row["path"],))
        return found

    # ------------------------------------------------------------ connection
    async def ensure_connected(self):
        if self.mc is not None or time.time() < self.next_connect_try:
            return
        self.next_connect_try = time.time() + 30
        path = db.get_setting(self.conn, "active_radio")
        if not path:
            found = await self.scan_radios()
            if len(found) == 1:
                path = found[0]["path"]
                db.set_setting(self.conn, "active_radio", path)
                log.info("auto-selected only radio found: %s", path)
            else:
                self.last_error = ("No MeshCore radio found" if not found
                                   else "Several radios found - choose one in Admin > Radio")
                return
        if not os.path.exists(path):
            self.last_error = f"Selected radio not plugged in ({path})"
            return
        try:
            mc = await asyncio.wait_for(MeshCore.create_serial(path), timeout=15)
        except Exception as e:
            mc = None
            self.last_error = f"Connect failed: {e}"
        if mc is None:
            self.last_error = self.last_error or "Radio did not answer (companion USB firmware?)"
            return
        self.mc = mc
        self.radio_path = path
        self.last_error = None
        mc.subscribe(EventType.RX_LOG_DATA, self.on_rx)
        mc.subscribe(EventType.DISCONNECTED, self.on_disconnect)
        try:
            await mc.commands.set_time(db.now())
        except Exception as e:
            log.warning("set_time: %s", e)
        try:
            dev = await mc.commands.send_device_query()
            if dev is not None and dev.type != EventType.ERROR:
                self.radio_hash_mode = int(dev.payload.get("path_hash_mode") or 0)
        except Exception as e:
            log.warning("device_query: %s", e)
        await self.sync_contacts()
        log.info("connected to %s (%s)", path, (mc.self_info or {}).get("name"))

    async def on_disconnect(self, ev):
        log.warning("radio disconnected: %s", ev.payload)
        await self.drop_connection("Radio disconnected")

    async def drop_connection(self, reason: str):
        mc, self.mc = self.mc, None
        self.last_error = reason
        self.next_connect_try = time.time() + 10
        if mc is not None:
            try:
                await mc.disconnect()
            except Exception:
                pass

    # ------------------------------------------------------------ passive logging
    async def on_rx(self, ev):
        p = ev.payload or {}
        kind = p.get("payload_typename")
        try:
            self.record_path(p)
            if kind == "ADVERT" and p.get("adv_key"):
                self.record_advert(p)
            elif kind == "RESPONSE" and self.capture is not None:
                pkt = p.get("pkt_payload") or b""
                src = pkt[1] if isinstance(pkt, (bytes, bytearray)) and len(pkt) >= 2 else None
                if src == self.capture["src"] or self.capture.get("snr") is None:
                    self.capture["snr"] = p.get("snr")
                    self.capture["rssi"] = p.get("rssi")
        except Exception:
            log.exception("rx handler")

    def record_path(self, p: dict):
        """Passive map data: every flooded packet lists the repeaters it went through.
        Consecutive codes are real radio links; the last one (or the sender, if no hops) reached us."""
        route = p.get("route_typename") or ""
        if "FLOOD" not in route or p.get("payload_typename") in ("TRACE", None):
            return
        size = int(p.get("path_hash_size") or 1)
        path = (p.get("path") or "").lower()
        if len(path) % (2 * size):
            return
        ts = db.now()
        origin = (p.get("adv_key") or "").lower() or None
        self.conn.execute(
            "INSERT INTO heard_packets(ts,ptype,route,origin,path_hex,hash_size,snr,rssi) VALUES(?,?,?,?,?,?,?,?)",
            (ts, p.get("payload_typename"), route, origin, path, size, p.get("snr"), p.get("rssi")))
        hops = [path[i:i + 2 * size] for i in range(0, len(path), 2 * size)]
        chain = ([origin[:8]] if origin else []) + hops + ["me"]
        if len(chain) < 2:
            return
        day = datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d")
        for i in range(len(chain) - 1):
            a, b = chain[i], chain[i + 1]
            last = b == "me"
            snr = p.get("snr") if last else None
            rssi = p.get("rssi") if last else None
            self.conn.execute(
                "INSERT INTO links_daily(day,a,b,n,first_ts,last_ts,snr_sum,snr_n,rssi_sum) VALUES(?,?,?,1,?,?,?,?,?) "
                "ON CONFLICT(day,a,b) DO UPDATE SET n=n+1, last_ts=excluded.last_ts, "
                "snr_sum=snr_sum+excluded.snr_sum, snr_n=snr_n+excluded.snr_n, rssi_sum=rssi_sum+excluded.rssi_sum",
                (day, a, b, ts, ts, snr or 0.0, 1 if snr is not None else 0, rssi or 0))

    def record_advert(self, p: dict):
        pk = p["adv_key"].lower()
        ts = db.now()
        lat, lon = p.get("adv_lat"), p.get("adv_lon")
        if lat == 0 and lon == 0:
            lat = lon = None
        name = p.get("adv_name")
        # The same advert arrives several times via different repeaters: store it once.
        dup = self.conn.execute(
            "SELECT 1 FROM adverts WHERE pubkey=? AND adv_ts=? AND ts>?",
            (pk, p.get("adv_timestamp"), ts - 3600)).fetchone()
        if not dup:
            self.conn.execute(
                "INSERT INTO adverts(pubkey,ts,adv_ts,name,type,lat,lon,snr,rssi,path_len,route) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (pk, ts, p.get("adv_timestamp"), name, p.get("adv_type"), lat, lon,
                 p.get("snr"), p.get("rssi"), p.get("path_len"), p.get("route_typename")))
        self.conn.execute(
            """INSERT INTO nodes(pubkey,name,type,lat,lon,first_heard,last_heard,last_snr,last_rssi,last_path_len)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(pubkey) DO UPDATE SET
                 name=COALESCE(excluded.name, nodes.name),
                 type=COALESCE(excluded.type, nodes.type),
                 lat=COALESCE(excluded.lat, nodes.lat), lon=COALESCE(excluded.lon, nodes.lon),
                 last_heard=excluded.last_heard,
                 last_snr=excluded.last_snr, last_rssi=excluded.last_rssi,
                 last_path_len=excluded.last_path_len,
                 heard_again=CASE WHEN nodes.monitored=1 AND nodes.state='paused' THEN 1 ELSE nodes.heard_again END""",
            (pk, name, p.get("adv_type"), lat, lon, ts, ts, p.get("snr"), p.get("rssi"), p.get("path_len")))
        if not dup and p.get("adv_timestamp"):
            # Advert carries the sender's clock. Login replies are more exact, so only use the
            # advert when we have no login reading from the last 6 hours.
            self.conn.execute(
                "UPDATE nodes SET clock_offset_s=?, clock_checked_at=?, clock_source='advert' "
                "WHERE pubkey=? AND NOT (COALESCE(clock_source,'')='login' AND clock_checked_at>?)",
                (int(p["adv_timestamp"]) - ts, ts, pk, ts - 6 * 3600))

    async def sync_contacts(self):
        """Pull the radio's contact list so names/types are known even without an RX log."""
        if self.mc is None:
            return
        self.last_contact_sync = time.time()
        try:
            await self.mc.commands.get_contacts()
        except Exception as e:
            log.warning("get_contacts: %s", e)
            return
        ts = db.now()
        for c in (self.mc.contacts or {}).values():
            pk = c.get("public_key", "").lower()
            if len(pk) != 64:
                continue
            lat, lon = c.get("adv_lat"), c.get("adv_lon")
            if not lat and not lon:
                lat = lon = None
            # Use the node's own advert time, not the radio's 'lastmod': lastmod also changes when
            # *we* touch the contact (login, path reset), which would make a dead node look alive.
            # Ignore advert times from nodes with a wrong clock (e.g. reset to 2024 after a reboot).
            adv = c.get("last_advert") or 0
            heard = adv if ts - 30 * 86400 < adv <= ts + 60 else None
            self.conn.execute(
                """INSERT INTO nodes(pubkey,name,type,lat,lon,first_heard,last_heard)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(pubkey) DO UPDATE SET
                     name=COALESCE(excluded.name, nodes.name),
                     type=COALESCE(excluded.type, nodes.type),
                     lat=COALESCE(excluded.lat, nodes.lat), lon=COALESCE(excluded.lon, nodes.lon),
                     last_heard=MAX(COALESCE(nodes.last_heard,0), COALESCE(excluded.last_heard,0))""",
                (pk, c.get("adv_name"), c.get("type"), lat, lon, heard or ts, heard))

    # ------------------------------------------------------------ active polling
    async def find_contact(self, node) -> dict | None:
        pk = node["pubkey"]
        c = (self.mc.contacts or {}).get(pk)
        if c:
            return c
        await self.sync_contacts()
        c = (self.mc.contacts or {}).get(pk)
        if c:
            return c
        # Not in the radio's list: add it from what we know (flood route until a path is learnt).
        contact = {
            "public_key": pk, "type": node["type"] or 2, "flags": 0,
            "out_path": "", "out_path_len": -1, "out_path_hash_mode": 0,
            "adv_name": (node["name"] or pk[:8])[:31], "last_advert": node["last_heard"] or 0,
            "adv_lat": node["lat"] or 0.0, "adv_lon": node["lon"] or 0.0,
        }
        res = await self.mc.commands.add_contact(contact)
        if res is None or res.type == EventType.ERROR:
            return None
        await self.sync_contacts()
        return (self.mc.contacts or {}).get(pk)

    @staticmethod
    def route_of(contact) -> str:
        n = contact.get("out_path_len", -1)
        if n is None or n < 0:
            return "flood"
        size = (contact.get("out_path_hash_mode") or 0) + 1
        return f"direct, {n} hop{'s' if n != 1 else ''}, {size}-byte path"

    async def forget_path(self, contact):
        """Drop the learnt direct path so the next request floods and a fresh path is learnt."""
        try:
            await self.mc.commands.reset_path(contact)
        except Exception as e:
            log.info("reset_path: %s", e)

    async def login(self, contact, pk: str, password: str) -> str | None:
        """Returns None on success, else an error string."""
        failed = asyncio.create_task(self.mc.dispatcher.wait_for_event(
            EventType.LOGIN_FAILED, attribute_filters={"pubkey_prefix": pk[:12]},
            timeout=REQ_TIMEOUT + 5))
        try:
            res = await self.mc.commands.send_login_sync(contact, password, min_timeout=REQ_TIMEOUT)
        finally:
            got_fail = failed.done() and failed.result() is not None
            failed.cancel()
        if res is not None and res.type == EventType.LOGIN_SUCCESS:
            pl = res.payload or {}
            log.info("login ok %s: %s", pk[:8], _jsonable(pl))
            ts = db.now()
            if pl.get("server_timestamp"):
                self.conn.execute(
                    "UPDATE nodes SET clock_offset_s=?, clock_checked_at=?, clock_source='login' WHERE pubkey=?",
                    (int(pl["server_timestamp"]) - ts, ts, pk))
            if pl.get("fw_ver_level") is not None:
                self.conn.execute("UPDATE nodes SET fw_level=? WHERE pubkey=?", (pl["fw_ver_level"], pk))
            return None
        if got_fail:
            return "Login refused (wrong password?)"
        return "Login: no reply"

    # ------------------------------------------------------------ routing
    @staticmethod
    def path_of(contact) -> tuple[str | None, int | None]:
        """(path hex, hash size) the radio currently uses for this contact; (None, None) = flood."""
        n = contact.get("out_path_len", -1)
        if n is None or n < 0:
            return None, None
        return contact.get("out_path") or "", (contact.get("out_path_hash_mode") or 0) + 1

    async def refresh_contact(self, pk, contact):
        try:
            await self.mc.ensure_contacts(follow=True)
        except Exception:
            pass
        return (self.mc.contacts or {}).get(pk, contact)

    async def apply_route(self, node, contact, attempt: int = 1) -> tuple[dict, str | None]:
        """Put the radio's stored path for this node into the state its routing mode asks for.
        Static mode with a backup path: attempt 2 of a cycle uses the backup, 1 and 3 the primary.
        Returns (contact, error)."""
        pk = node["pubkey"]
        mode = node["route_mode"] or "auto"
        if node["route_dirty"] and mode != "static":
            await self.forget_path(contact)
            self.conn.execute("UPDATE nodes SET route_dirty=0 WHERE pubkey=?", (pk,))
            contact = await self.refresh_contact(pk, contact)
        if mode == "flood":
            if self.path_of(contact)[0] is not None:
                await self.forget_path(contact)
        elif mode == "static":
            size = self.radio_hash_mode + 1
            backup = node["static_path2"] if attempt == 2 else None
            self.static_kind = "backup" if backup is not None else "static"
            hops = [h for h in ((backup if backup is not None else node["static_path"]) or "").split(",") if h]
            if any(len(h) < 2 * size for h in hops):
                return contact, f"Static path has a hop shorter than the radio's {size}-byte path setting"
            want = "".join(h[:2 * size] for h in hops)
            have, have_size = self.path_of(contact)
            if have != want or have_size != size:
                res = await self.mc.commands.change_contact_path(contact, want, path_hash_mode=self.radio_hash_mode)
                if res is None or res.type == EventType.ERROR:
                    return contact, "Radio refused the static path"
                contact = dict(contact, out_path=want, out_path_len=len(hops),
                               out_path_hash_mode=self.radio_hash_mode)
            if node["route_dirty"]:
                self.conn.execute("UPDATE nodes SET route_dirty=0 WHERE pubkey=?", (pk,))
        return contact, None

    async def do_poll(self, node) -> tuple[bool, str | None, dict]:
        """One attempt. Returns (ok, error, route info for the log)."""
        pk = node["pubkey"]
        mode = node["route_mode"] or "auto"
        info = {"route": None, "path": None, "size": None}
        contact = await self.find_contact(node)
        if contact is None:
            return False, "Not in radio contact list (radio contacts full?)", info
        self.static_kind = "static"
        contact, err = await self.apply_route(node, contact, (node["attempt"] or 0) + 1)
        if err:
            return False, err, info

        def note_route(c):
            path, size = self.path_of(c)
            info.update(route=self.static_kind if mode == "static" else ("flood" if path is None else "direct"),
                        path=path, size=size)

        async def failed(msg):
            note_route(contact)
            where = self.route_of(contact)
            if mode == "static":
                where = where.replace("direct", "backup path" if self.static_kind == "backup" else "static path", 1)
            if mode == "auto" and info["route"] == "direct":
                await self.forget_path(contact)
                return False, f"{msg} (route: {where}; path reset, next try floods)", info
            return False, f"{msg} (route: {where})", info

        ts = db.now()
        if not node["last_login_at"] or ts - node["last_login_at"] > LOGIN_REFRESH_S:
            note_route(contact)
            err = await self.login(contact, pk, crypto.decrypt(node["password_enc"]))
            if err:
                return await failed(err)
            self.conn.execute("UPDATE nodes SET last_login_at=? WHERE pubkey=?", (ts, pk))
            contact = await self.refresh_contact(pk, contact)  # a flood login teaches the radio a path
            if mode == "flood" and self.path_of(contact)[0] is not None:
                learnt = self.path_of(contact)  # remember the route the mesh found, then flood again
                await self.forget_path(contact)
                contact = dict(contact, out_path=learnt[0], out_path_len=-1)

        note_route(contact)
        self.capture = {"src": bytes.fromhex(pk)[0], "snr": None, "rssi": None}
        try:
            status = await self.mc.commands.req_status_sync(contact, min_timeout=REQ_TIMEOUT)
        finally:
            cap, self.capture = self.capture, None
        if not status:
            # next attempt logs in again in case the repeater rebooted and forgot us
            self.conn.execute("UPDATE nodes SET last_login_at=NULL WHERE pubkey=?", (pk,))
            return await failed("Status: no reply")

        # After a flood request the radio learns which way the reply came: that is the route used.
        if info["route"] == "flood":
            learnt = await self.refresh_contact(pk, contact)
            path, size = self.path_of(learnt)
            if path is not None:
                info.update(path=path, size=size)
                if mode == "flood":
                    await self.forget_path(learnt)

        bat = status.get("bat")
        self.conn.execute(
            """INSERT INTO readings(pubkey,ts,source,bat_v,uptime_s,snr_pc,rssi_pc,snr_rpt,rssi_rpt,
                 noise_floor,tx_queue,nb_recv,nb_sent,airtime_s,rx_airtime_s,sent_flood,sent_direct,
                 recv_flood,recv_direct,flood_dups,direct_dups,recv_errors,raw_json,route,path_hex,hash_size)
               VALUES(?,?,'poll',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (pk, db.now(), (bat / 1000.0) if bat else None, status.get("uptime"),
             cap.get("snr"), cap.get("rssi"), status.get("last_snr"), status.get("last_rssi"),
             status.get("noise_floor"), status.get("tx_queue_len"), status.get("nb_recv"),
             status.get("nb_sent"), status.get("airtime"), status.get("rx_airtime"),
             status.get("sent_flood"), status.get("sent_direct"), status.get("recv_flood"),
             status.get("recv_direct"), status.get("flood_dups"), status.get("direct_dups"),
             status.get("recv_errors"), json.dumps(_jsonable(status)),
             info["route"], info["path"], info["size"]))

        # Telemetry (temperature etc.) is a bonus: a missing reply doesn't fail the poll.
        try:
            lpp = await self.mc.commands.req_telemetry_sync(contact, min_timeout=REQ_TIMEOUT)
        except Exception as e:
            log.info("telemetry %s: %s", pk[:8], e)
            lpp = None
        for item in lpp or []:
            val = item.get("value")
            num = float(val) if isinstance(val, (int, float)) else None
            self.conn.execute(
                "INSERT INTO sensors(pubkey,ts,channel,kind,value,raw_json) VALUES(?,?,?,?,?,?)",
                (pk, db.now(), item.get("channel"), str(item.get("type")), num, json.dumps(item)))

        # Weekly: firmware version + owner info (one small request; older firmware won't answer).
        if not node["fw_checked_at"] or db.now() - node["fw_checked_at"] > FW_CHECK_S:
            await self.check_firmware(pk, contact)
        return True, None, info

    async def check_firmware(self, pk, contact):
        ts = db.now()
        try:
            res = await self.mc.commands.req_owner_info_sync(contact, min_timeout=REQ_TIMEOUT)
        except Exception as e:
            log.info("owner info %s: %s", pk[:8], e)
            res = None
        if res and res.get("firmware_version"):
            self.conn.execute(
                "UPDATE nodes SET fw_version=?, owner_info=?, fw_checked_at=?, fw_error=NULL WHERE pubkey=?",
                (res["firmware_version"][:60], (res.get("owner") or "")[:200], ts, pk))
            log.info("firmware %s: %s", pk[:8], res["firmware_version"])
        else:
            # Mark as checked a day ago-ish so it is retried tomorrow, not every poll.
            self.conn.execute(
                "UPDATE nodes SET fw_checked_at=?, fw_error=? WHERE pubkey=?",
                (ts - FW_CHECK_S + FW_RETRY_S, "No answer to version request (older firmware, or reply lost)", pk))

    async def poll_due(self):
        ts = db.now()
        node = self.conn.execute(
            "SELECT * FROM nodes WHERE monitored=1 AND state='active' "
            "AND COALESCE(next_poll_at,0)<=? ORDER BY next_poll_at LIMIT 1", (ts,)).fetchone()
        if node is None or self.mc is None:
            return
        attempt = (node["attempt"] or 0) + 1
        info = {"route": None, "path": None, "size": None}
        try:
            ok, err, info = await self.do_poll(node)
        except Exception as e:
            log.exception("poll %s", node["pubkey"][:8])
            ok, err = False, f"Error: {e}"
        ts = db.now()
        final = (not ok) and attempt > len(RETRY_DELAYS)
        self.conn.execute(
            "INSERT INTO polls(pubkey,ts,attempt,ok,final,error,route,path_hex,hash_size) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (node["pubkey"], ts, attempt, int(ok), int(final), err,
             info["route"], info["path"], info["size"]))
        # re-read interval in case admin changed it mid-cycle
        interval = self.conn.execute("SELECT poll_interval FROM nodes WHERE pubkey=?",
                                     (node["pubkey"],)).fetchone()["poll_interval"]
        if ok:
            self.conn.execute(
                "UPDATE nodes SET attempt=0, last_poll_at=?, last_success_at=?, last_error=NULL, "
                "next_poll_at=? WHERE pubkey=?", (ts, ts, ts + interval * 60, node["pubkey"]))
        elif final:
            self.conn.execute(
                "UPDATE nodes SET attempt=0, last_poll_at=?, last_error=?, next_poll_at=? WHERE pubkey=?",
                (ts, err, ts + interval * 60, node["pubkey"]))
        else:
            self.conn.execute(
                "UPDATE nodes SET attempt=?, last_poll_at=?, last_error=?, next_poll_at=? WHERE pubkey=?",
                (attempt, ts, err, ts + RETRY_DELAYS[attempt - 1], node["pubkey"]))
        log.info("poll %s attempt %d: %s", node["name"] or node["pubkey"][:8], attempt, "ok" if ok else err)

    def check_dropouts(self):
        self.last_dropout_check = time.time()
        ts = db.now()
        limit = ts - int(DROPOUT_HOURS * 3600)
        rows = self.conn.execute(
            "SELECT pubkey, last_success_at, last_heard, monitored_since FROM nodes "
            "WHERE monitored=1 AND state='active'").fetchall()
        for r in rows:
            ref = max(r["last_success_at"] or 0, r["last_heard"] or 0, r["monitored_since"] or 0)
            if ref and ref < limit:
                reason = (f"No reply to polls and no advert heard for {DROPOUT_HOURS:g} h "
                          f"(last heard {fmt_local(ref)})")
                self.conn.execute(
                    "UPDATE nodes SET state='paused', paused_at=?, paused_reason=?, heard_again=0, "
                    "attempt=0 WHERE pubkey=?", (ts, reason, r["pubkey"]))
                log.warning("paused %s: %s", r["pubkey"][:8], reason)

    def nightly_backup(self, keep: int = 14):
        """Once a day after 3 am local: consistent copy of the DB to /data/backups, keep 14."""
        local = datetime.now(TZ)
        stamp = local.strftime("%Y-%m-%d")
        if local.hour < 3 or db.get_setting(self.conn, "last_backup") == stamp:
            return
        folder = os.path.join(os.path.dirname(db.DB_PATH), "backups")
        os.makedirs(folder, exist_ok=True)
        dest = os.path.join(folder, f"telemetry-{stamp}.db")
        try:
            import sqlite3
            out = sqlite3.connect(dest)
            self.conn.backup(out)
            out.close()
            db.set_setting(self.conn, "last_backup", stamp)
            self.conn.execute("DELETE FROM heard_packets WHERE ts<?", (db.now() - 14 * 86400,))
            for old in sorted(glob.glob(os.path.join(folder, "telemetry-*.db")))[:-keep]:
                os.remove(old)
            log.info("backup written: %s", dest)
        except Exception:
            log.exception("backup failed")

    # ------------------------------------------------------------ admin commands
    async def process_commands(self):
        rows = self.conn.execute(
            "SELECT * FROM commands WHERE status='queued' ORDER BY id LIMIT 5").fetchall()
        for c in rows:
            args = json.loads(c["args"] or "{}")
            status, result = "done", None
            try:
                if c["cmd"] == "scan_radios":
                    result = json.dumps(await self.scan_radios())
                elif c["cmd"] == "select_radio":
                    db.set_setting(self.conn, "active_radio", args["path"])
                    await self.drop_connection("Switching radio")
                    self.next_connect_try = 0
                elif c["cmd"] == "reconnect":
                    await self.drop_connection("Reconnect requested")
                    self.next_connect_try = 0
                elif c["cmd"] == "sync_contacts":
                    await self.sync_contacts()
                else:
                    status, result = "error", "unknown command"
            except Exception as e:
                log.exception("command %s", c["cmd"])
                status, result = "error", str(e)
            self.conn.execute("UPDATE commands SET status=?, result=?, done_ts=? WHERE id=?",
                              (status, result, db.now(), c["id"]))
        # keep the queue table small
        self.conn.execute("DELETE FROM commands WHERE status!='queued' AND done_ts<?", (db.now() - 7 * 86400,))

    # ------------------------------------------------------------ main loop
    async def run(self):
        log.info("collector starting")
        while True:
            try:
                await self.process_commands()
                await self.ensure_connected()
                if self.mc is not None:
                    if time.time() - self.last_contact_sync > CONTACT_SYNC_S:
                        await self.sync_contacts()
                    await self.poll_due()
                if time.time() - self.last_dropout_check > 300:
                    self.check_dropouts()
                    self.nightly_backup()
                self.heartbeat()
            except Exception as e:
                log.exception("main loop")
                self.last_error = str(e)
                if self.mc is not None and "serial" in str(e).lower():
                    await self.drop_connection(f"Serial error: {e}")
            await asyncio.sleep(3)


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("meshcore").setLevel(logging.WARNING)
    asyncio.run(Collector().run())


if __name__ == "__main__":
    main()
