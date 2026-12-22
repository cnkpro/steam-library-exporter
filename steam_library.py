#!/usr/bin/env python3
"""Export one Steam account's games and cached inventory next to this script.

Python standard library only. Reads local Steam files and does not use the network.
Playtime comes from that account's userdata. Item names come from the local
inventory cache. Game names and the game/type filter come from appcache/appinfo.vdf.
"""
import argparse
import csv
import json
import os
import platform
import re
import struct
import sys
from datetime import date
from pathlib import Path


APPINFO_MAGIC_V28 = 0x07564428
APPINFO_MAGIC_V29 = 0x07564429
APPINFO_ENTRY_HEADER = 60
# SteamID64 = userdata account id + this universe offset. Not an account id.
STEAM_ID64_BASE = 76561197960265728

TYPE_MAP = 0x00
TYPE_STRING = 0x01
TYPE_INT32 = 0x02
TYPE_FLOAT32 = 0x03
TYPE_UINT64 = 0x07
TYPE_END = 0x08
TYPE_INT64 = 0x0A

CSV_FIELDS = ["appid", "name", "playtime_hours", "last_played", "installed"]
INVENTORY_FIELDS = [
    "appid", "game", "itemid", "name", "quantity", "type", "tradable", "marketable", "acquired",
]


def fail(message, bar=None):
    if bar is not None:
        bar.abort()
    print(f"error: {message}", file=sys.stderr)
    sys.exit(1)


class ProgressBar:
    """One-line terminal loading bar. Does nothing when stderr is not a terminal."""

    def __init__(self, total=100, label="Loading", width=32, stream=None):
        self.stream = sys.stderr if stream is None else stream
        self.total = max(int(total), 1)
        self.n = 0
        self.label = label
        self.width = width
        self.enabled = bool(getattr(self.stream, "isatty", lambda: False)())
        self._last = None
        self._cursor_hidden = False
        if self.enabled:
            self.stream.write("\x1b[?25l")
            self._cursor_hidden = True
            self.stream.flush()
            self._draw()

    def set(self, n):
        self.n = min(self.total, max(0, int(n)))
        self._draw()

    def advance(self, n, label=None):
        """Move the bar, optionally changing the step name, and draw once."""
        if label is not None:
            self.label = label
        self.set(n)

    def _line(self):
        filled = int(self.width * self.n / self.total)
        if filled >= self.width:
            body = "=" * self.width
        elif filled <= 0:
            body = ">" + " " * (self.width - 1)
        else:
            body = "=" * (filled - 1) + ">" + " " * (self.width - filled)
        pct = int(100 * self.n / self.total)
        return f"\r{self.label:<20} [{body}] {pct:3d}%"

    def _draw(self):
        if not self.enabled:
            return
        line = self._line()
        if line == self._last:
            return
        self._last = line
        self.stream.write(line)
        self.stream.flush()

    def abort(self):
        """End the bar line so the next message starts underneath it."""
        if not self.enabled:
            self._restore_cursor()
            return
        self.stream.write("\n")
        self._restore_cursor()
        self.stream.flush()

    def finish(self, label=None):
        if not self.enabled:
            self._restore_cursor()
            return
        if label is not None:
            self.label = label
        self.n = self.total
        self._last = None
        self._draw()
        self.stream.write("\n")
        self._restore_cursor()
        self.stream.flush()

    def _restore_cursor(self):
        if self._cursor_hidden:
            self.stream.write("\x1b[?25h")
            self._cursor_hidden = False
        self.enabled = False


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Export one Steam account's games and cached inventory to CSV files"
    )
    parser.add_argument(
        "--account",
        help="userdata account id to export; a SteamID64 is converted",
    )
    parser.add_argument(
        "--hide-playtime",
        action="store_true",
        help="omit playtime hours from the CSV and do not order rows by hours",
    )
    parser.add_argument(
        "--hide-personal",
        action="store_true",
        help="omit last-played dates and the account id from the output",
    )
    return parser.parse_args(argv)


def find_steam():
    """Return the Steam installation path for the current OS, or None.

    macOS: ~/Library/Application Support/Steam
    Windows: Registry HKCU\\Software\\Valve\\Steam SteamPath, fallback C:\\Program Files (x86)\\Steam
    Linux: ~/.steam/steam, ~/.local/share/Steam
    """
    system = platform.system()

    if system == "Darwin":
        path = os.path.expanduser("~/Library/Application Support/Steam")
        return path if os.path.isdir(path) else None

    if system == "Windows":
        import winreg
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", 0, winreg.KEY_READ)
            _, steam_path = winreg.QueryValueEx(key, "SteamPath")
            winreg.CloseKey(key)
            if steam_path and os.path.isdir(steam_path):
                return steam_path
        except OSError:
            pass
        fallback = os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Steam")
        return fallback if os.path.isdir(fallback) else None

    if system == "Linux":
        paths = [
            os.path.expanduser("~/.steam/steam"),
            os.path.expanduser("~/.local/share/Steam"),
        ]
        for path in paths:
            if os.path.isdir(path):
                return path
        return None

    path = os.path.expanduser("~/Library/Application Support/Steam")
    return path if os.path.isdir(path) else None


def parse_uint(value):
    """Return a non-negative int, or None when value is not an integer."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def iso_date(timestamp):
    """Calendar day for a Unix timestamp, or '' when the app was never played."""
    ts = parse_uint(timestamp)
    if ts is None or ts <= 0:
        return ""
    try:
        return date.fromtimestamp(ts).isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


def parse_vdf(content):
    """Parse a text VDF/ACF document into nested dicts.

    Steam writes quoted keys and values, with objects in braces. Repeated keys
    become lists. Values stay strings, matching the files on disk.
    """
    tokens = _tokenize_vdf(content)
    index = 0

    def parse_object():
        nonlocal index
        obj = {}
        while index < len(tokens):
            token = tokens[index]
            if token == "}":
                index += 1
                return obj
            if token == "{":
                raise ValueError("unexpected '{' in VDF")
            index += 1
            if index >= len(tokens):
                raise ValueError(f"key {token!r} has no value")
            nxt = tokens[index]
            if nxt == "{":
                index += 1
                value = parse_object()
            else:
                if nxt == "}":
                    raise ValueError(f"key {token!r} has no value")
                index += 1
                value = nxt
            if token in obj:
                existing = obj[token]
                if isinstance(existing, list):
                    existing.append(value)
                else:
                    obj[token] = [existing, value]
            else:
                obj[token] = value
        return obj

    if index < len(tokens) and tokens[index] != "{":
        # A full file is one root key wrapping an object: "libraryfolders" { ... }
        root_key = tokens[index]
        index += 1
        if index >= len(tokens) or tokens[index] != "{":
            raise ValueError("VDF root is not an object")
        index += 1
        return {root_key: parse_object()}

    if index < len(tokens) and tokens[index] == "{":
        index += 1
        return parse_object()

    return {}


def _tokenize_vdf(content):
    tokens = []
    i = 0
    n = len(content)
    while i < n:
        ch = content[i]
        if ch.isspace():
            i += 1
            continue
        if ch == '"':
            i += 1
            chars = []
            while i < n:
                c = content[i]
                if c == "\\":
                    i += 1
                    if i >= n:
                        break
                    esc = content[i]
                    chars.append({"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"'}.get(esc, esc))
                    i += 1
                    continue
                if c == '"':
                    i += 1
                    break
                chars.append(c)
                i += 1
            tokens.append("".join(chars))
            continue
        if ch in "{}":
            tokens.append(ch)
            i += 1
            continue
        # Bare token (not used by current Steam text VDF, kept for robustness).
        start = i
        while i < n and not content[i].isspace() and content[i] not in '{}"':
            i += 1
        tokens.append(content[start:i])
    return tokens


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def ci_get(mapping, *names):
    """Case-insensitive lookup. Returns the first matching value, or None."""
    if not isinstance(mapping, dict):
        return None
    wanted = {name.lower() for name in names}
    for key, value in mapping.items():
        if str(key).lower() in wanted:
            return value
    return None


def library_paths(folders_vdf, steam_base):
    """Return steamapps parent paths from libraryfolders.vdf."""
    paths = []
    folders = _as_dict(ci_get(folders_vdf, "libraryfolders"))
    for _key, folder in folders.items():
        if not isinstance(folder, dict):
            continue
        path = ci_get(folder, "path")
        if isinstance(path, str) and path:
            paths.append(path)
    if not paths and os.path.isdir(os.path.join(steam_base, "steamapps")):
        paths.append(steam_base)
    return paths


def account_id_from_steamid64(steamid64):
    sid = int(steamid64)
    if sid < STEAM_ID64_BASE:
        raise ValueError(f"SteamID64 {sid} is below the Steam base id")
    return str(sid - STEAM_ID64_BASE)


def normalize_account_id(value):
    text = str(value).strip()
    if not text.isdigit():
        raise ValueError("--account must be a numeric userdata id or SteamID64")
    number = int(text)
    if number >= STEAM_ID64_BASE:
        return account_id_from_steamid64(number)
    return str(number)


def choose_account(steam_base, override):
    """Pick a userdata account id.

    --account wins. Otherwise loginusers.vdf: MostRecent "1", else the highest
    Timestamp. The returned id is SteamID64 - 76561197960265728.
    """
    if override:
        return normalize_account_id(override)

    path = os.path.join(steam_base, "config", "loginusers.vdf")
    if not os.path.isfile(path):
        raise ValueError(f"loginusers.vdf not found: {path}")
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            data = parse_vdf(handle.read())
    except OSError as exc:
        raise ValueError(f"Could not read {path}: {exc}") from exc
    except ValueError as exc:
        raise ValueError(f"Could not parse {path}: {exc}") from exc

    users = ci_get(data, "users")
    if not isinstance(users, dict):
        raise ValueError(f"No accounts listed in {path}")

    candidates = []
    for key, info in users.items():
        if not str(key).isdigit() or not isinstance(info, dict):
            continue
        most_recent = str(ci_get(info, "MostRecent") or "").strip() == "1"
        timestamp = parse_uint(ci_get(info, "Timestamp"))
        candidates.append((int(key), most_recent, -1 if timestamp is None else timestamp))
    if not candidates:
        raise ValueError(f"No accounts listed in {path}")

    recent = [item for item in candidates if item[1]]
    pool = recent or candidates
    pool.sort(key=lambda item: (item[2], item[0]), reverse=True)
    return account_id_from_steamid64(pool[0][0])


def read_account_stats(config_path, quiet_paths=False):
    """Map appid -> minutes and last-played unix time from one localconfig.vdf.

    Only the playtime field is used. Playtime2Weeks and PlaytimeDisconnected
    are ignored so they are not treated as total minutes.
    """
    if not os.path.isfile(config_path):
        where = "localconfig.vdf" if quiet_paths else config_path
        print(f"warning: playtime file not found: {where}", file=sys.stderr)
        return {}
    try:
        with open(config_path, encoding="utf-8", errors="replace") as handle:
            config_data = parse_vdf(handle.read())
    except OSError as exc:
        raise ValueError(f"Could not read playtime from {config_path}: {exc}") from exc
    except ValueError as exc:
        raise ValueError(f"Could not parse playtime from {config_path}: {exc}") from exc

    stats = {}
    store = _as_dict(ci_get(config_data, "UserLocalConfigStore"))
    software = _as_dict(ci_get(store, "Software"))
    valve = _as_dict(ci_get(software, "Valve"))
    steam = _as_dict(ci_get(valve, "Steam"))
    apps = _as_dict(ci_get(steam, "apps"))
    for appid, info in apps.items():
        aid = parse_uint(appid)
        if aid is None or not isinstance(info, dict):
            continue
        stats[aid] = {
            "minutes": parse_uint(ci_get(info, "playtime")) or 0,
            "last_played": parse_uint(ci_get(info, "LastPlayed")) or 0,
        }
    return stats


def read_installed(steam_base):
    """Return {appid: manifest name} for apps installed in any library folder."""
    folders_path = os.path.join(steam_base, "steamapps", "libraryfolders.vdf")
    paths = [steam_base]
    if os.path.isfile(folders_path):
        try:
            with open(folders_path, encoding="utf-8", errors="replace") as handle:
                folders_vdf = parse_vdf(handle.read())
            found = library_paths(folders_vdf, steam_base)
            if found:
                paths = found
        except (OSError, ValueError) as exc:
            print(f"warning: could not read library folders: {exc}", file=sys.stderr)

    installed = {}
    seen = set()
    for library_path in paths:
        manifests_dir = os.path.join(library_path, "steamapps")
        normalized = os.path.normpath(manifests_dir)
        if normalized in seen or not os.path.isdir(manifests_dir):
            continue
        seen.add(normalized)
        try:
            names = os.listdir(manifests_dir)
        except OSError as exc:
            print(f"warning: could not list {manifests_dir}: {exc}", file=sys.stderr)
            continue
        for manifest in names:
            if not manifest.startswith("appmanifest_") or not manifest.endswith(".acf"):
                continue
            manifest_path = os.path.join(manifests_dir, manifest)
            try:
                with open(manifest_path, encoding="utf-8", errors="replace") as handle:
                    manifest_data = parse_vdf(handle.read())
            except (OSError, ValueError) as exc:
                print(f"warning: could not read {manifest}: {exc}", file=sys.stderr)
                continue
            appstate = _as_dict(ci_get(manifest_data, "AppState"))
            appid = parse_uint(ci_get(appstate, "appid"))
            if appid is None:
                continue
            name = ci_get(appstate, "name")
            installed[appid] = name.strip() if isinstance(name, str) else ""
    return installed


def _read_cstring(data, offset):
    end = data.find(b"\x00", offset)
    if end < 0:
        raise ValueError("unterminated string")
    return data[offset:end].decode("utf-8", "replace"), end + 1


def _load_string_table(data, offset):
    if offset < 0 or offset + 4 > len(data):
        raise ValueError("string table offset out of range")
    count = struct.unpack_from("<I", data, offset)[0]
    cursor = offset + 4
    strings = []
    for _ in range(count):
        text, cursor = _read_cstring(data, cursor)
        strings.append(text)
    return strings


def _read_key(data, offset, string_table):
    if string_table is None:
        return _read_cstring(data, offset)
    if offset + 4 > len(data):
        raise ValueError("key index out of range")
    index = struct.unpack_from("<I", data, offset)[0]
    if index >= len(string_table):
        raise ValueError(f"string table index {index} out of range")
    return string_table[index], offset + 4


def _parse_binary_map(data, offset, end, string_table):
    """Parse a binary VDF map. Returns (dict, next_offset)."""
    obj = {}
    while offset < end:
        type_id = data[offset]
        offset += 1
        if type_id == TYPE_END:
            return obj, offset
        key, offset = _read_key(data, offset, string_table)
        if type_id == TYPE_MAP:
            value, offset = _parse_binary_map(data, offset, end, string_table)
        elif type_id == TYPE_STRING:
            value, offset = _read_cstring(data, offset)
        elif type_id == TYPE_INT32:
            if offset + 4 > end:
                raise ValueError("truncated int32")
            value = struct.unpack_from("<i", data, offset)[0]
            offset += 4
        elif type_id == TYPE_FLOAT32:
            if offset + 4 > end:
                raise ValueError("truncated float32")
            value = struct.unpack_from("<f", data, offset)[0]
            offset += 4
        elif type_id == TYPE_UINT64:
            if offset + 8 > end:
                raise ValueError("truncated uint64")
            value = struct.unpack_from("<Q", data, offset)[0]
            offset += 8
        elif type_id == TYPE_INT64:
            if offset + 8 > end:
                raise ValueError("truncated int64")
            value = struct.unpack_from("<q", data, offset)[0]
            offset += 8
        else:
            raise ValueError(f"unknown binary VDF type {type_id}")
        obj[key] = value
    raise ValueError("binary map ended without type 0x08")


def parse_appinfo(path, on_progress=None):
    """Return {appid: {"name": str, "type": str}} from appcache/appinfo.vdf.

    Supports magic 0x07564429 (string table, uint32 keys) and 0x07564428
    (inline null-terminated keys). A bad entry is skipped; the next entry
    still starts at entry_start + 8 + size.

    on_progress(done_bytes, total_bytes) is called as the file is walked.
    """
    with open(path, "rb") as handle:
        data = handle.read()
    total = len(data)
    if total < 8:
        return {}

    def report(done):
        if on_progress is not None and total:
            on_progress(min(done, total), total)

    magic, _universe = struct.unpack_from("<II", data, 0)
    if magic == APPINFO_MAGIC_V29:
        if total < 16:
            return {}
        string_offset = struct.unpack_from("<q", data, 8)[0]
        string_table = _load_string_table(data, string_offset)
        cursor = 16
    elif magic == APPINFO_MAGIC_V28:
        string_table = None
        cursor = 8
    else:
        return {}

    report(cursor)
    apps = {}
    while cursor + 8 <= total:
        entry_start = cursor
        appid, size = struct.unpack_from("<II", data, cursor)
        if appid == 0:
            break
        payload = entry_start + 8
        next_entry = payload + size
        if next_entry > total or size < APPINFO_ENTRY_HEADER:
            break
        try:
            info, _end = _parse_binary_map(
                data,
                payload + APPINFO_ENTRY_HEADER,
                next_entry,
                string_table,
            )
            # v29 entries wrap fields in an "appinfo" map; older files put
            # "common" at the root. Accept either.
            root = _as_dict(ci_get(info, "appinfo")) or info
            common = _as_dict(ci_get(root, "common"))
            name = ci_get(common, "name")
            app_type = ci_get(common, "type")
            apps[appid] = {
                "name": name if isinstance(name, str) else "",
                "type": app_type if isinstance(app_type, str) else "",
            }
        except (ValueError, struct.error, IndexError, UnicodeError):
            pass
        cursor = next_entry
        report(cursor)
    report(total)
    return apps


def librarycache_appids(librarycache_dir):
    """Return appids named by librarycache files or folders.

    Entries look like 252490, 252490_header.jpg, or 252490.json. The leading
    digits are the appid. This is the local record of owned apps, including
    ones that have never been played.
    """
    appids = set()
    if not os.path.isdir(librarycache_dir):
        return appids
    for filename in os.listdir(librarycache_dir):
        match = re.match(r"^(\d+)", filename)
        if match:
            appids.add(int(match.group(1)))
    return appids


def owned_appids(steam_base, account_id, installed, stats):
    """Appids that belong to this library: installed, played, or cached.

    The shared appcache/librarycache holds library art for owned apps,
    including never-played ones. The account's own userdata librarycache is
    included as well. Other accounts' userdata is not read.
    """
    owned = set(installed)
    owned.update(stats)
    owned.update(librarycache_appids(os.path.join(steam_base, "appcache", "librarycache")))
    owned.update(librarycache_appids(
        os.path.join(steam_base, "userdata", account_id, "config", "librarycache")
    ))
    return owned


def game_rows(appinfo, installed, stats, owned, hide_playtime=False):
    """Rows for apps whose appinfo type is game. Names come from appinfo."""
    rows = []
    for appid in owned:
        meta = appinfo.get(appid) or {}
        app_type = str(meta.get("type") or "").strip().lower()
        if app_type != "game":
            continue
        name = str(meta.get("name") or "").strip()
        if not name:
            name = str(installed.get(appid) or "").strip()
        if not name:
            name = f"App_{appid}"
        activity = stats.get(appid) or {}
        minutes = activity.get("minutes") or 0
        rows.append({
            "appid": str(appid),
            "name": name,
            "playtime_hours": f"{minutes / 60:.1f}",
            "last_played": iso_date(activity.get("last_played") or 0),
            "installed": "yes" if appid in installed else "no",
        })
    if hide_playtime:
        rows.sort(key=lambda row: (row["name"].lower(), int(row["appid"])))
    else:
        rows.sort(key=lambda row: (-float(row["playtime_hours"]), row["name"].lower(), int(row["appid"])))
    return rows


def csv_fields(hide_playtime, hide_personal):
    """Column list for this run. Hidden fields are left out of the file."""
    skip = set()
    if hide_playtime:
        skip.add("playtime_hours")
    if hide_personal:
        skip.add("last_played")
    return [name for name in CSV_FIELDS if name not in skip]


def display_path(out_path, hide_personal):
    """Full path, or a home-relative path when personal details are hidden."""
    if not hide_personal:
        return str(out_path)
    try:
        relative = out_path.resolve().relative_to(Path.home())
    except ValueError:
        return out_path.name
    return str(Path("~") / relative)


def write_csv(rows, out_path, fieldnames):
    with open(out_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _json_documents(raw):
    """Yield JSON values embedded in a Steam inventory cache file."""
    text = raw.decode("utf-8", "replace")
    decoder = json.JSONDecoder()
    index = 0
    limit = len(text)
    while index < limit:
        while index < limit and text[index] not in "{[":
            index += 1
        if index >= limit:
            break
        try:
            value, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            index += 1
            continue
        yield value
        index = end


def _inventory_dicts(value):
    """Normalize one JSON value into item or item-definition dicts."""
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if not isinstance(value, dict):
        return []
    payload = value.get("response") if isinstance(value.get("response"), dict) else value
    encoded = payload.get("item_json") if isinstance(payload, dict) else None
    if isinstance(encoded, str):
        try:
            parsed = json.loads(encoded)
        except json.JSONDecodeError:
            return []
        return _inventory_dicts(parsed)
    if "itemdefid" in value or "itemid" in value:
        return [value]
    return []


def _yes_no(value):
    if isinstance(value, bool):
        return "yes" if value else "no"
    return ""


def _acquired_date(value):
    """Turn 20240119T154339Z into 2024-01-19. Empty when the cache has no date."""
    text = str(value or "").strip()
    if len(text) >= 8 and text[:8].isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return ""


def read_inventory_cache(cache_dir):
    """Return (owned items, definitions) from one account's inventorymsgcache.

    Owned items have an itemid. Definitions carry the display name for an
    itemdefid. The cache is whatever the Steam client has already saved.
    """
    owned = {}
    definitions = {}
    if not os.path.isdir(cache_dir):
        return owned, definitions
    try:
        names = os.listdir(cache_dir)
    except OSError:
        return owned, definitions
    for name in names:
        path = os.path.join(cache_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            raw = open(path, "rb").read()
        except OSError:
            continue
        for document in _json_documents(raw):
            for item in _inventory_dicts(document):
                appid = str(item.get("appid") or "")
                itemdef = str(item.get("itemdefid") or "")
                if not appid or not itemdef:
                    continue
                itemid = str(item.get("itemid") or "")
                if itemid:
                    owned[(appid, itemid)] = item
                elif item.get("name") or item.get("market_name") or item.get("market_hash_name"):
                    definitions[(appid, itemdef)] = item
    return owned, definitions


def inventory_fields(hide_personal):
    if hide_personal:
        return [name for name in INVENTORY_FIELDS if name != "acquired"]
    return list(INVENTORY_FIELDS)


def inventory_rows(owned, definitions, appinfo, hide_personal):
    """Rows for items saved in the local inventory cache."""
    rows = []
    for (appid, itemid), item in owned.items():
        info = definitions.get((appid, str(item.get("itemdefid") or "")), {})
        meta = appinfo.get(int(appid)) if appid.isdigit() else None
        game = ""
        if isinstance(meta, dict):
            game = str(meta.get("name") or "").strip()
        if not game:
            game = f"App_{appid}"
        name = str(info.get("name") or info.get("market_name") or info.get("market_hash_name") or "").strip()
        if not name:
            name = f"Item_{item.get('itemdefid')}"
        row = {
            "appid": appid,
            "game": game,
            "itemid": itemid,
            "name": name,
            "quantity": str(item.get("quantity") if item.get("quantity") is not None else ""),
            "type": str(info.get("type") or "").strip(),
            "tradable": _yes_no(info.get("tradable")),
            "marketable": _yes_no(info.get("marketable")),
            "acquired": "" if hide_personal else _acquired_date(item.get("acquired")),
        }
        rows.append(row)
    rows.sort(key=lambda row: (row["game"].lower(), row["name"].lower(), row["itemid"]))
    return rows


def main(argv=None):
    args = parse_args(argv)
    bar = ProgressBar(label="Finding Steam")
    try:
        _export(args, bar)
    finally:
        if bar.enabled:
            bar.abort()


def _export(args, bar):
    steam_base = find_steam()
    if not steam_base:
        fail("Could not find the Steam installation folder.", bar)

    bar.advance(4, "Choosing account")
    try:
        account_id = choose_account(steam_base, args.account)
    except ValueError as exc:
        fail(str(exc), bar)

    user_root = os.path.join(steam_base, "userdata", account_id)
    if not os.path.isdir(user_root):
        if args.hide_personal:
            fail("Steam userdata for the selected account was not found.", bar)
        fail(f"Steam userdata for account {account_id} was not found.", bar)

    appinfo_path = os.path.join(steam_base, "appcache", "appinfo.vdf")
    if not os.path.isfile(appinfo_path):
        fail(f"Steam app cache not found: {appinfo_path}", bar)

    bar.advance(8, "Reading app cache")

    def on_appinfo(done, total):
        bar.set(8 + int(78 * done / total))

    try:
        appinfo = parse_appinfo(appinfo_path, on_appinfo)
    except OSError as exc:
        fail(f"Could not read {appinfo_path}: {exc}", bar)
    if not appinfo:
        fail(f"Could not read app names from {appinfo_path}", bar)

    bar.advance(88, "Reading playtime")
    try:
        stats = read_account_stats(
            os.path.join(user_root, "config", "localconfig.vdf"),
            quiet_paths=args.hide_personal,
        )
    except ValueError as exc:
        fail(str(exc), bar)

    bar.advance(92, "Scanning libraries")
    installed = read_installed(steam_base)
    rows = game_rows(
        appinfo,
        installed,
        stats,
        owned_appids(steam_base, account_id, installed, stats),
        hide_playtime=args.hide_playtime,
    )

    bar.advance(94, "Reading inventory")
    owned_items, definitions = read_inventory_cache(
        os.path.join(user_root, "inventorymsgcache")
    )
    items = inventory_rows(owned_items, definitions, appinfo, args.hide_personal)

    bar.advance(97, "Writing CSV")
    out_dir = Path(__file__).resolve().parent
    out_path = out_dir / "steam_library.csv"
    inventory_path = out_dir / "steam_inventory.csv"
    fields = csv_fields(args.hide_playtime, args.hide_personal)
    try:
        write_csv(rows, out_path, fields)
        write_csv(items, inventory_path, inventory_fields(args.hide_personal))
    except OSError as exc:
        fail(f"Could not write the CSV files: {exc}", bar)

    bar.finish("Done")
    shown = display_path(out_path, args.hide_personal)
    shown_items = display_path(inventory_path, args.hide_personal)
    if args.hide_personal:
        print(f"{len(rows)} games -> {shown}")
    else:
        print(f"account {account_id}: {len(rows)} games -> {shown}")
    print(f"inventory: {len(items)} items -> {shown_items}")


if __name__ == "__main__":
    main()
