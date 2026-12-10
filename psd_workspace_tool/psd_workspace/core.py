"""Versioned, re-openable tile-revision store over a read-only PSD base draft.

One :class:`Workspace` is one directory holding everything the base draft
does not provide:

* ``workspace.json`` -- config: base draft path and its sha256;
* ``journal.log``    -- append-only operation journal, the only source of
  truth after a restart;
* ``data/vNNNNNNNN.bin`` -- one file per committed batch, holding that
  batch's tile payloads concatenated in journal-record order;
* ``workspace.lock`` -- advisory lock guaranteeing a single opener.

Version model
-------------
Version 0 is the untouched base draft.  Every confirmed batch is journaled
before it is acknowledged and receives the next integer version.  A tile
never written by any batch reads from the base draft at every version.

Conflict rule
-------------
A batch submitted against a credential is rejected as a whole when any of
its target tiles was written by a batch confirmed *after* the credential's
base version.  The check compares version numbers only, so a tile whose
colour was later restored to the base value still counts as written.  The
per-tile last-write table is rebuilt from the full journal on open and is
never pruned, so compaction cannot make an old credential miss a conflict.

Compaction
----------
``gc(G)`` advances the retention start to a committed version ``G``.  A
tile's history is then reduced to: the newest entry at or before ``G``
(the baseline every later version may fall back to), every entry after
``G``, and, for every live credential pinned at ``p``, the newest entry at
or before ``p``.  Everything else is deleted, in chunks, while reads and
commits continue.

Crash model
-----------
Every operation is durable before it is confirmed: payload file first
(fsync file and directory), then the journal record (fsync).  On open, a
torn or corrupt journal tail is truncated, unreferenced payload files are
deleted, and referenced ones are verified (size and CRC).  An operation
that was not confirmed is therefore either wholly applied or wholly gone.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import threading
import time
import zlib

from .psdread import BaseDraft, PSDReadError

TILE = 128
TILE_BYTES = TILE * TILE * 3

CONFIG_NAME = "workspace.json"
JOURNAL_NAME = "journal.log"
DATA_DIR = "data"
TRIAL_DATA_DIR = "trial_data"
LOCK_NAME = "workspace.lock"
SOCKET_NAME = "server.sock"

_FORMAT = 1
_GC_DELETE_CHUNK = 32


class WorkspaceError(Exception):
    """Any rejected workspace operation; ``code`` is a stable machine tag."""

    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


class ConflictError(WorkspaceError):
    """A batch was rejected; ``conflicts`` lists the contested tiles."""

    def __init__(self, conflicts):
        self.conflicts = [tuple(c) for c in conflicts]
        super().__init__(
            "conflict",
            "tile(s) written after the credential's version: "
            + ", ".join(
                "layer %d tile (%d,%d)" % c for c in self.conflicts
            ),
            conflicts=[list(c) for c in self.conflicts],
        )


class ReleaseConflictError(ConflictError):
    """A release order is stale on one or both sides of its approval."""

    def __init__(self, changes):
        self.changes = [dict(change) for change in changes]
        tiles = []
        for change in self.changes:
            key = tuple(change["tile"])
            if key not in tiles:
                tiles.append(key)
        self.conflicts = tiles
        details = []
        for change in self.changes:
            key = tuple(change["tile"])
            sheet_name = change.get("sheet_name") or "trial sheet %s" % change.get(
                "sheet_id"
            )
            details.append(
                "%s layer %d tile (%d,%d) changed on the %s side"
                % (sheet_name, key[0], key[1], key[2], change["side"])
            )
        message = "release order cannot be delivered: " + "; ".join(details)
        WorkspaceError.__init__(
            self,
            "release_conflict",
            message,
            conflicts=[list(key) for key in tiles],
            changes=self.changes,
        )


class SheetRef(int):
    """Integer sheet identifier with the sheet's pinned formal base version."""

    _owner: object | None

    def __new__(cls, sheet_id: int, base_version: int, name: str = ""):
        obj = int.__new__(cls, sheet_id)
        obj.name = name
        obj.base_version = base_version
        obj._owner = None
        return obj

    @property
    def sheet_id(self) -> int:
        return int(self)

    @property
    def id(self) -> int:
        return int(self)

    def bind(self, owner) -> "SheetRef":
        self._owner = owner
        return self

    def info(self) -> dict:
        return self._owner.get_trial_sheet(self)

    def get(self, key: str | None = None, default=None):
        if key is None:
            return self.info()
        mapping = {
            "id": int(self),
            "sheet_id": int(self),
            "name": self.name,
            "base_version": self.base_version,
        }
        return mapping.get(key, default)

    def submit(self, tiles) -> int:
        return self._owner.submit_trial(self, tiles)

    def read(self, layer: int, tx: int, ty: int, revision=None) -> bytes:
        return self._owner.read_trial(self, layer, tx, ty, revision)

    def create_release_order(self, tiles, name=None, **kwargs) -> "OrderRef":
        return self._owner.create_release_order([(self, tiles)], name, **kwargs)

    def __iter__(self):
        yield int(self)
        yield self.base_version

    def __getitem__(self, index):
        if isinstance(index, str):
            return {
                "id": int(self),
                "sheet_id": int(self),
                "name": self.name,
                "base_version": self.base_version,
            }.get(index)
        if index == 0:
            return int(self)
        if index == 1:
            return self.base_version
        raise IndexError("SheetRef has only id and base_version")

    def __repr__(self) -> str:
        return "SheetRef(%d, base_version=%d, name=%r)" % (
            int(self),
            self.base_version,
            self.name,
        )


class OrderRef(int):
    """Integer release-order identifier with its current lifecycle state."""

    _owner: object | None

    def __new__(
        cls,
        order_id: int,
        name: str = "",
        status: str = "approved",
        version: int | None = None,
    ):
        obj = int.__new__(cls, order_id)
        obj.name = name
        obj.status = status
        obj.version = version
        obj._owner = None
        return obj

    @property
    def order_id(self) -> int:
        return int(self)

    @property
    def id(self) -> int:
        return int(self)

    def bind(self, owner) -> "OrderRef":
        self._owner = owner
        return self

    def get(self, key: str | None = None, default=None):
        if key is None:
            return self._owner.get_release_order(self)
        mapping = {
            "id": int(self),
            "order_id": int(self),
            "name": self.name,
            "status": self.status,
            "version": self.version,
        }
        return mapping.get(key, default)

    def check(self) -> dict:
        return self._owner.check_release_order(self)

    def deliver(self) -> dict:
        return self._owner.deliver_release_order(self)

    def read_tile(self, layer: int, tx: int, ty: int) -> bytes:
        return self._owner.read_release_order_tile(self, layer, tx, ty)

    def __getitem__(self, index):
        if isinstance(index, str):
            return {
                "id": int(self),
                "order_id": int(self),
                "name": self.name,
                "status": self.status,
                "version": self.version,
            }.get(index)
        raise IndexError("OrderRef is an identifier")

    def __repr__(self) -> str:
        return "OrderRef(%d, status=%s, version=%r)" % (
            int(self),
            self.status,
            self.version,
        )


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class Workspace:
    """One open workspace directory.  All public methods are thread-safe."""

    TILE = TILE
    TILE_BYTES = TILE_BYTES

    # ------------------------------------------------------------------
    # construction
    # ------------------------------------------------------------------

    @classmethod
    def init(cls, path: str, base_path: str) -> "Workspace":
        """Create a fresh workspace directory over ``base_path`` and open it."""
        path = os.path.abspath(path)
        base_path = os.path.abspath(base_path)
        if os.path.exists(path):
            if not os.path.isdir(path):
                raise WorkspaceError(
                    "workspace_exists", "workspace path %r exists and is not a "
                    "directory" % path
                )
            if os.listdir(path):
                raise WorkspaceError(
                    "workspace_not_empty",
                    "workspace directory %r is not empty" % path,
                )
        else:
            os.makedirs(path)
        try:
            draft = BaseDraft(base_path)
        except PSDReadError as exc:
            raise WorkspaceError("bad_base", "base draft rejected: %s" % exc)
        try:
            digest = _sha256_file(base_path)
            config = {
                "format": _FORMAT,
                "base_path": base_path,
                "base_sha256": digest,
                "tile": TILE,
                "canvas": [draft.width, draft.height],
            }
        finally:
            draft.close()
        os.mkdir(os.path.join(path, DATA_DIR))
        _atomic_write_json(os.path.join(path, CONFIG_NAME), config)
        journal = os.path.join(path, JOURNAL_NAME)
        with open(journal, "wb"):
            pass
        _fsync_dir(path)
        return cls.open(path)

    @classmethod
    def open(cls, path: str, gc_chunk_delay: float = 0.0) -> "Workspace":
        """Open an existing workspace, recovering from any torn tail first."""
        return cls(path, gc_chunk_delay)

    def __init__(self, path: str, gc_chunk_delay: float = 0.0):
        self._path = os.path.abspath(path)
        self._gc_chunk_delay = gc_chunk_delay
        self._lock = threading.RLock()
        self._closed = False

        lock_path = os.path.join(self._path, LOCK_NAME)
        self._lock_fp = open(lock_path, "a+b")
        try:
            fcntl.flock(self._lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._lock_fp.close()
            raise WorkspaceError(
                "workspace_in_use",
                "workspace %r is already opened by another process" % self._path,
            )
        try:
            self._open_locked()
        except Exception:
            try:
                if getattr(self, "_draft", None) is not None:
                    self._draft.close()
            finally:
                self._lock_fp.close()
            raise

    def _open_locked(self) -> None:
        config_path = os.path.join(self._path, CONFIG_NAME)
        try:
            with open(config_path, "rb") as fp:
                config = json.load(fp)
        except (OSError, ValueError) as exc:
            raise WorkspaceError(
                "not_a_workspace",
                "workspace config unreadable at %r: %s" % (config_path, exc),
            )
        if not isinstance(config, dict) or config.get("format") != _FORMAT:
            raise WorkspaceError(
                "not_a_workspace", "unsupported workspace config in %r" % config_path
            )
        base_path = config["base_path"]
        digest = _sha256_file(base_path)
        if digest != config.get("base_sha256"):
            raise WorkspaceError(
                "base_mismatch",
                "base draft %r no longer matches the workspace (sha256 "
                "mismatch); the base draft must stay immutable" % base_path,
            )
        try:
            self._draft = BaseDraft(base_path)
        except PSDReadError as exc:
            raise WorkspaceError("bad_base", "base draft rejected: %s" % exc)
        self._base_sha256 = digest
        self._base_path = base_path

        self._journal_path = os.path.join(self._path, JOURNAL_NAME)
        self._data_path = os.path.join(self._path, DATA_DIR)
        self._trial_data_path = os.path.join(self._path, TRIAL_DATA_DIR)
        os.makedirs(self._data_path, exist_ok=True)
        os.makedirs(self._trial_data_path, exist_ok=True)

        self._replay()
        self._fsck()

        self._journal_fp = open(self._journal_path, "ab", buffering=0)
        self._data_dir_fd = os.open(self._data_path, os.O_RDONLY | os.O_DIRECTORY)
        self._trial_dir_fd = os.open(
            self._trial_data_path, os.O_RDONLY | os.O_DIRECTORY
        )
        self._base_tile_cache = {}
        self._gc_in_progress = False
        self._gc_done = threading.Condition(self._lock)

    # ------------------------------------------------------------------
    # journal
    # ------------------------------------------------------------------

    @staticmethod
    def _encode_record(rec: dict) -> bytes:
        payload = json.dumps(rec, separators=(",", ":"), sort_keys=True).encode()
        return payload + b" " + b"%08x" % zlib.crc32(payload) + b"\n"

    @staticmethod
    def _decode_line(line: bytes):
        line = line.rstrip(b"\n")
        if not line:
            return None
        try:
            payload, crc_text = line.rsplit(b" ", 1)
            if not payload.startswith(b"{"):
                return None
            if int(crc_text, 16) != zlib.crc32(payload):
                return None
            rec = json.loads(payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return rec if isinstance(rec, dict) else None

    def _journal_append(self, rec: dict) -> None:
        """Persist one record; the operation is confirmed once this returns."""
        self._journal_fp.write(self._encode_record(rec))
        os.fsync(self._journal_fp.fileno())

    def _replay(self) -> None:
        self._creds = {}  # credential id -> base version (live credentials)
        self._cred_kinds = {}  # credential id -> "user" or "trial_sheet"
        self._released = set()  # released credential ids (never reusable)
        self._entries = {}  # (layer,tx,ty) -> [(version, file, offset)] asc
        self._last_write = {}  # (layer,tx,ty) -> newest version ever
        self._file_index = {}  # file -> [((layer,tx,ty), version, offset)]
        self._file_crc = {}  # file -> crc32 of its content
        self._sheets = {}  # sheet id -> durable trial-sheet state
        self._sheet_names = {}  # unique sheet name -> sheet id
        self._orders = {}  # release-order id -> immutable approval state
        self._order_names = {}  # optional unique order name -> order id
        self._trial_entries = {}  # tile -> [(revision, file, offset)] asc
        self._trial_current = {}  # tile -> newest trial revision
        self._trial_file_index = {}  # trial file -> [((sheet,tile), rev, off)]
        self._trial_file_crc = {}  # trial file -> crc32 of its content
        self._retention_start = 0
        self._latest = 0
        self._next_cred_id = 1
        self._next_sheet_id = 1
        self._next_order_id = 1
        self._next_trial_rev = 1

        good_end = 0
        with open(self._journal_path, "rb") as fp:
            while True:
                line = fp.readline()
                if not line:
                    break
                rec = self._decode_line(line)
                if rec is None or not self._apply_record(rec):
                    break
                good_end = fp.tell()
        if os.path.getsize(self._journal_path) > good_end:
            # Torn or corrupt tail: the operation it belonged to was never
            # confirmed, so dropping it wholesale is the recovery contract.
            with open(self._journal_path, "r+b") as fp:
                fp.truncate(good_end)
                fp.flush()
                os.fsync(fp.fileno())

    def _apply_record(self, rec: dict) -> bool:
        """Apply one journaled record during replay; False means corrupt."""
        kind = rec.get("t")
        if kind == "n":
            cid, base = rec.get("id"), rec.get("b")
            if not (_is_int(cid) and _is_int(base)):
                return False
            if cid != self._next_cred_id or base < 0:
                return False
            self._creds[cid] = base
            kind_name = rec.get("k", "user")
            self._cred_kinds[cid] = kind_name if isinstance(kind_name, str) else "user"
            self._next_cred_id += 1
            return True
        if kind == "r":
            cid = rec.get("id")
            if not _is_int(cid) or cid not in self._creds:
                return False
            del self._creds[cid]
            self._released.add(cid)
            return True
        if kind == "c":
            version, tiles, fname, crc = (
                rec.get("v"),
                rec.get("tiles"),
                rec.get("f"),
                rec.get("crc"),
            )
            if version != self._latest + 1:
                return False
            if (
                not isinstance(tiles, list)
                or not tiles
                or not isinstance(fname, str)
                or not _is_int(crc)
            ):
                return False
            keys = []
            for item in tiles:
                if (
                    not isinstance(item, list)
                    or len(item) != 3
                    or not all(_is_int(v) for v in item)
                ):
                    return False
                key = tuple(item)
                if key in keys or not self._tile_valid(*key):
                    return False
                keys.append(key)
            order_id = rec.get("order")
            if order_id is not None:
                if not _is_int(order_id) or order_id not in self._orders:
                    return False
                order = self._orders[order_id]
                wanted = [tuple(item["k"]) for item in order["items"]]
                if keys != wanted:
                    return False
                if order["version"] is not None and order["version"] != version:
                    return False
            entries = []
            for offset_index, key in enumerate(keys):
                offset = offset_index * TILE_BYTES
                self._entries.setdefault(key, []).append((version, fname, offset))
                self._last_write[key] = version
                entries.append((key, version, offset))
            self._file_index[fname] = entries
            self._file_crc[fname] = crc
            self._latest = version
            if order_id is not None:
                self._orders[order_id]["status"] = "delivered"
                self._orders[order_id]["version"] = version
            return True
        if kind == "s":
            return self._apply_sheet_record(rec)
        if kind == "t":
            return self._apply_trial_record(rec)
        if kind == "a":
            return self._apply_approval_record(rec)
        if kind == "g":
            start = rec.get("g")
            if not _is_int(start) or start < self._retention_start:
                return False
            self._retention_start = start
            return True
        return False

    def _apply_sheet_record(self, rec: dict) -> bool:
        sid = rec.get("id")
        name = rec.get("name")
        base = rec.get("b")
        cred_id = rec.get("c")
        if not (
            _is_int(sid)
            and sid == self._next_sheet_id
            and isinstance(name, str)
            and name
            and _is_int(base)
            and base >= 0
            and _is_int(cred_id)
            and cred_id in self._creds
        ):
            return False
        if base < self._retention_start or base > self._latest:
            return False
        if name in self._sheet_names:
            return False
        self._sheets[sid] = {
            "id": sid,
            "name": name,
            "base": base,
            "cred": cred_id,
        }
        self._sheet_names[name] = sid
        self._next_sheet_id += 1
        return True

    def _apply_trial_record(self, rec: dict) -> bool:
        revision = rec.get("rv")
        sid = rec.get("sid")
        tiles = rec.get("tiles")
        fname = rec.get("f")
        crc = rec.get("crc")
        if not (
            _is_int(revision)
            and revision == self._next_trial_rev
            and _is_int(sid)
            and sid in self._sheets
            and isinstance(tiles, list)
            and tiles
            and isinstance(fname, str)
            and _is_int(crc)
        ):
            return False
        keys = []
        for item in tiles:
            if (
                not isinstance(item, list)
                or len(item) != 3
                or not all(_is_int(v) for v in item)
            ):
                return False
            key = tuple(item)
            if key in keys or not self._tile_valid(*key):
                return False
            keys.append(key)
        entries = []
        for offset_index, key in enumerate(keys):
            offset = offset_index * TILE_BYTES
            trial_key = (sid, *key)
            self._trial_entries.setdefault(trial_key, []).append(
                (revision, fname, offset)
            )
            self._trial_current[trial_key] = revision
            entries.append(((sid, key), revision, offset))
        self._trial_file_index[fname] = entries
        self._trial_file_crc[fname] = crc
        self._next_trial_rev += 1
        return True

    def _apply_approval_record(self, rec: dict) -> bool:
        oid = rec.get("id")
        name = rec.get("name")
        items = rec.get("items")
        if not (
            _is_int(oid)
            and oid == self._next_order_id
            and (name is None or isinstance(name, str))
            and isinstance(items, list)
            and items
        ):
            return False
        normalized = []
        seen = set()
        for item in items:
            if not isinstance(item, dict):
                return False
            raw_key = item.get("k")
            sid = item.get("s")
            revision = item.get("r")
            fname = item.get("f")
            offset = item.get("o")
            if (
                not isinstance(raw_key, list)
                or len(raw_key) != 3
                or not all(_is_int(v) for v in raw_key)
                or not _is_int(sid)
                or sid not in self._sheets
                or not _is_int(revision)
                or not isinstance(fname, str)
                or not _is_int(offset)
                or offset < 0
                or offset % TILE_BYTES
            ):
                return False
            key = tuple(raw_key)
            if key in seen or not self._tile_valid(*key):
                return False
            seen.add(key)
            entry = next(
                (
                    entry
                    for entry in self._trial_entries.get((sid, *key), [])
                    if entry[0] == revision
                    and entry[1] == fname
                    and entry[2] == offset
                ),
                None,
            )
            if entry is None:
                return False
            normalized.append(
                {
                    "k": list(key),
                    "s": sid,
                    "r": revision,
                    "f": fname,
                    "o": offset,
                    "c": item.get("c"),
                }
            )
        order_name = name or "release-%d" % oid
        if order_name in self._order_names:
            return False
        self._orders[oid] = {
            "id": oid,
            "name": order_name,
            "status": "approved",
            "version": None,
            "items": normalized,
            "groups": rec.get("groups", []),
        }
        self._order_names[order_name] = oid
        self._next_order_id += 1
        return True

    # ------------------------------------------------------------------
    # startup verification and orphan cleanup
    # ------------------------------------------------------------------

    def _fsck(self) -> None:
        keep = self._compute_keep_files()
        for fname in sorted(keep):
            fpath = os.path.join(self._data_path, fname)
            expected_size = len(self._file_index[fname]) * TILE_BYTES
            try:
                with open(fpath, "rb") as fp:
                    blob = fp.read()
            except OSError as exc:
                raise WorkspaceError(
                    "corrupt_data",
                    "confirmed payload %r is unreadable: %s" % (fname, exc),
                )
            if len(blob) != expected_size or zlib.crc32(blob) != self._file_crc[fname]:
                raise WorkspaceError(
                    "corrupt_data",
                    "confirmed payload %r fails integrity check" % fname,
                )
        for name in os.listdir(self._data_path):
            fpath = os.path.join(self._data_path, name)
            if name not in keep and os.path.isfile(fpath):
                os.unlink(fpath)
        self._prune_to(keep)
        self._fsck_trial_data()

    def _fsck_trial_data(self) -> None:
        """Verify durable trial payloads and remove unreferenced files."""
        for fname in sorted(self._trial_file_index):
            fpath = os.path.join(self._trial_data_path, fname)
            expected_size = len(self._trial_file_index[fname]) * TILE_BYTES
            try:
                with open(fpath, "rb") as fp:
                    blob = fp.read()
            except OSError as exc:
                raise WorkspaceError(
                    "corrupt_data",
                    "confirmed trial payload %r is unreadable: %s" % (fname, exc),
                )
            if (
                len(blob) != expected_size
                or zlib.crc32(blob) != self._trial_file_crc[fname]
            ):
                raise WorkspaceError(
                    "corrupt_data",
                    "confirmed trial payload %r fails integrity check" % fname,
                )
        for name in os.listdir(self._trial_data_path):
            fpath = os.path.join(self._trial_data_path, name)
            if name not in self._trial_file_index and os.path.isfile(fpath):
                os.unlink(fpath)

    def _compute_keep_files(self) -> set:
        """Payload files still reachable after compaction rules are applied."""
        start = self._retention_start
        pins = set(self._creds.values())
        keep = set()
        for key, entries in self._entries.items():
            versions = sorted(version for version, _, _ in entries)
            chosen = {v for v in versions if v > start}
            older = [v for v in versions if v <= start]
            if older:
                chosen.add(max(older))
            for pin in pins:
                at_or_before = [v for v in versions if v <= pin]
                if at_or_before:
                    chosen.add(max(at_or_before))
            for version, fname, _offset in entries:
                if version in chosen:
                    keep.add(fname)
        return keep

    def _prune_to(self, keep: set) -> None:
        for key in list(self._entries):
            entries = [e for e in self._entries[key] if e[1] in keep]
            if entries:
                self._entries[key] = entries
            else:
                del self._entries[key]
        self._file_index = {
            f: entries for f, entries in self._file_index.items() if f in keep
        }
        self._file_crc = {f: c for f, c in self._file_crc.items() if f in keep}

    # ------------------------------------------------------------------
    # geometry
    # ------------------------------------------------------------------

    def _tile_valid(self, layer: int, tx: int, ty: int) -> bool:
        if not (_is_int(layer) and _is_int(tx) and _is_int(ty)):
            return False
        if layer < 0 or layer >= len(self._draft.layers) or tx < 0 or ty < 0:
            return False
        x0, y0 = tx * TILE, ty * TILE
        if x0 + TILE > self._draft.width or y0 + TILE > self._draft.height:
            return False
        lay = self._draft.layers[layer]
        return (
            lay.left <= x0
            and lay.top <= y0
            and x0 + TILE <= lay.right
            and y0 + TILE <= lay.bottom
        )

    def _check_tile(self, layer: int, tx: int, ty: int) -> None:
        if not self._tile_valid(layer, tx, ty):
            raise WorkspaceError(
                "invalid_tile",
                "tile (%d,%d) of layer %r does not fall fully inside both the "
                "%dx%d canvas and the layer bounds" % (tx, ty, layer,
                                                       self._draft.width,
                                                       self._draft.height),
            )

    def _base_tile(self, layer: int, tx: int, ty: int) -> bytes:
        key = (layer, tx, ty)
        data = self._base_tile_cache.get(key)
        if data is None:
            data = self._draft.read_rect(layer, tx * TILE, ty * TILE, TILE, TILE)
            self._base_tile_cache[key] = data
        return data

    # ------------------------------------------------------------------
    # credentials
    # ------------------------------------------------------------------

    def _cred_base(self, cred_id) -> int:
        if not _is_int(cred_id):
            raise WorkspaceError("unknown_credential", "credential %r is unknown"
                                 % (cred_id,))
        if cred_id in self._creds:
            return self._creds[cred_id]
        if cred_id in self._released:
            raise WorkspaceError(
                "released_credential",
                "credential %d was released and cannot be reused" % cred_id,
            )
        raise WorkspaceError(
            "unknown_credential", "credential %d is unknown" % cred_id
        )

    def _allocate_credential_locked(self, version: int, kind: str = "user") -> tuple:
        """Durably allocate one snapshot pin; caller holds ``self._lock``."""
        cred_id = self._next_cred_id
        self._journal_append({"t": "n", "id": cred_id, "b": version, "k": kind})
        self._creds[cred_id] = version
        self._cred_kinds[cred_id] = kind
        self._next_cred_id += 1
        return cred_id, version

    def create_credential(self, version=None) -> tuple:
        """Pin a snapshot; returns ``(credential_id, base_version)``.

        ``version=None`` pins the current version.  After compaction, only
        versions at or beyond the retention start accept new credentials;
        credentials issued earlier stay readable and submittable.
        """
        with self._lock:
            self._ensure_open()
            if version is None:
                version = self._latest
            if not _is_int(version) or not (
                self._retention_start <= version <= self._latest
            ):
                raise WorkspaceError(
                    "version_out_of_range",
                    "version %r is not a committed version at or beyond the "
                    "retention start %d" % (version, self._retention_start),
                )
            return self._allocate_credential_locked(version)

    def release_credential(self, cred_id) -> None:
        """Release a snapshot; a released credential can never be reused."""
        with self._lock:
            self._ensure_open()
            self._cred_base(cred_id)
            self._journal_append({"t": "r", "id": cred_id})
            del self._creds[cred_id]
            self._released.add(cred_id)

    # ------------------------------------------------------------------
    # reads
    # ------------------------------------------------------------------

    def _read_payload_entry(self, directory: str, fname: str, offset: int) -> bytes:
        fpath = os.path.join(directory, fname)
        with open(fpath, "rb") as fp:
            fp.seek(offset)
            data = fp.read(TILE_BYTES)
        if len(data) != TILE_BYTES:
            raise WorkspaceError(
                "corrupt_data", "payload %r at offset %d is truncated" % (fname, offset)
            )
        return data

    def _read_formal_at(self, version: int, key: tuple) -> bytes:
        entries = self._entries.get(key)
        chosen = None
        if entries:
            for entry in entries:
                if entry[0] <= version:
                    chosen = entry
                else:
                    break
        if chosen is None:
            return self._base_tile(*key)
        return self._read_payload_entry(self._data_path, chosen[1], chosen[2])

    def read(self, cred_id, layer: int, tx: int, ty: int) -> bytes:
        """Read one tile as of the credential's version (current if None)."""
        with self._lock:
            self._ensure_open()
            version = self._latest if cred_id is None else self._cred_base(cred_id)
            self._check_tile(layer, tx, ty)
            return self._read_formal_at(version, (layer, tx, ty))

    @staticmethod
    def _normalize_tile_batch(tiles) -> list:
        """Validate and normalize ``(layer, tx, ty, data)`` request tiles."""
        if not tiles:
            raise WorkspaceError("empty_batch", "a batch needs at least one tile")
        seen = set()
        normed = []
        for item in tiles:
            try:
                layer, tx, ty, data = item
            except (TypeError, ValueError):
                raise WorkspaceError(
                    "bad_request", "each tile must be (layer, tx, ty, data)"
                )
            key = (layer, tx, ty)
            # Geometry is checked by the caller's workspace because it needs
            # the draft and lock; integer/type validation happens here.
            if not all(_is_int(value) for value in key):
                raise WorkspaceError("invalid_tile", "tile coordinates must be integers")
            if key in seen:
                raise WorkspaceError(
                    "duplicate_tile",
                    "tile layer %d (%d,%d) appears twice in one batch" % key,
                )
            seen.add(key)
            if not isinstance(data, (bytes, bytearray, memoryview)):
                raise WorkspaceError(
                    "bad_tile_data", "tile data must be bytes-like RGB8"
                )
            data = bytes(data)
            if len(data) != TILE_BYTES:
                raise WorkspaceError(
                    "bad_tile_data",
                    "tile data has %d byte(s), expected %d (128x128 RGB8)"
                    % (len(data), TILE_BYTES),
                )
            normed.append((key, data))
        return normed

    def _write_payload(self, directory_fd: int, directory: str, fname: str, payload: bytes) -> None:
        fpath = os.path.join(directory, fname)
        with open(fpath, "wb") as fp:
            fp.write(payload)
            fp.flush()
            os.fsync(fp.fileno())
        os.fsync(directory_fd)

    def _install_formal_commit(self, version: int, keys: list, fname: str, crc: int) -> None:
        file_entries = []
        for offset_index, key in enumerate(keys):
            offset = offset_index * TILE_BYTES
            self._entries.setdefault(key, []).append((version, fname, offset))
            self._last_write[key] = version
            file_entries.append((key, version, offset))
        self._file_index[fname] = file_entries
        self._file_crc[fname] = crc
        self._latest = version

    # ------------------------------------------------------------------
    # commits
    # ------------------------------------------------------------------

    def commit(self, cred_id, tiles) -> int:
        """Commit one batch of tile replacements; returns the new version.

        ``tiles`` is a list of ``(layer, tx, ty, data)`` with exactly
        ``TILE_BYTES`` of RGB8 per tile.  The batch appears atomically or,
        when any target tile was written after the credential's version,
        not at all (:class:`ConflictError` names the contested tiles).
        """
        with self._lock:
            self._ensure_open()
            base = self._cred_base(cred_id)
            normed = self._normalize_tile_batch(tiles)
            seen = {key for key, _data in normed}
            for key, _data in normed:
                self._check_tile(*key)
            conflicts = sorted(
                key for key in seen if self._last_write.get(key, 0) > base
            )
            if conflicts:
                raise ConflictError(conflicts)

            version = self._latest + 1
            fname = "v%08d.bin" % version
            payload = b"".join(data for _key, data in normed)
            crc = zlib.crc32(payload)
            self._write_payload(self._data_dir_fd, self._data_path, fname, payload)
            self._journal_append(
                {
                    "t": "c",
                    "v": version,
                    "b": base,
                    "cid": cred_id,
                    "tiles": [list(key) for key, _ in normed],
                    "f": fname,
                    "crc": crc,
                }
            )
            self._install_formal_commit(
                version, [key for key, _ in normed], fname, crc
            )
            return version

    # ------------------------------------------------------------------
    # named trial sheets
    # ------------------------------------------------------------------

    def _resolve_sheet_locked(self, sheet_ref) -> dict:
        if isinstance(sheet_ref, SheetRef):
            sid = int(sheet_ref)
        elif isinstance(sheet_ref, dict):
            sid = sheet_ref.get("sheet_id", sheet_ref.get("id"))
        elif _is_int(sheet_ref):
            sid = sheet_ref
        elif isinstance(sheet_ref, str):
            sid = self._sheet_names.get(sheet_ref)
            if sid is None:
                raise WorkspaceError(
                    "unknown_trial_sheet",
                    "trial sheet %r is unknown" % sheet_ref,
                )
        else:
            raise WorkspaceError(
                "unknown_trial_sheet", "trial sheet reference %r is invalid" % (sheet_ref,)
            )
        if not _is_int(sid):
            raise WorkspaceError(
                "unknown_trial_sheet", "trial sheet reference %r has no integer id" % (sheet_ref,)
            )
        sheet = self._sheets.get(sid)
        if sheet is None:
            raise WorkspaceError("unknown_trial_sheet", "trial sheet %d is unknown" % sid)
        return sheet

    def _resolve_order_locked(self, order_ref) -> dict:
        if isinstance(order_ref, OrderRef):
            oid = int(order_ref)
        elif isinstance(order_ref, dict):
            oid = order_ref.get("order_id", order_ref.get("id"))
        elif _is_int(order_ref):
            oid = order_ref
        elif isinstance(order_ref, str):
            oid = self._order_names.get(order_ref)
            if oid is None:
                raise WorkspaceError(
                    "unknown_release_order",
                    "release order %r is unknown" % order_ref,
                )
        else:
            raise WorkspaceError(
                "unknown_release_order", "release order reference %r is invalid" % (order_ref,)
            )
        if not _is_int(oid):
            raise WorkspaceError(
                "unknown_release_order", "release order reference %r has no integer id" % (order_ref,)
            )
        order = self._orders.get(oid)
        if order is None:
            raise WorkspaceError("unknown_release_order", "release order %d is unknown" % oid)
        return order

    def _sheet_public_locked(self, sheet: dict) -> dict:
        tiles = []
        for trial_key, revision in sorted(self._trial_current.items()):
            sid, layer, tx, ty = trial_key
            if sid == sheet["id"]:
                tiles.append(
                    {
                        "layer": layer,
                        "tx": tx,
                        "ty": ty,
                        "revision": revision,
                    }
                )
        return {
            "sheet_id": sheet["id"],
            "id": sheet["id"],
            "name": sheet["name"],
            "base_version": sheet["base"],
            "credential_id": sheet["cred"],
            "tile_count": len(tiles),
            "tiles": tiles,
        }

    def create_trial_sheet(
        self,
        name=None,
        version=None,
        *,
        base_version=None,
        base=None,
        credential_id=None,
        cred_id=None,
    ) -> SheetRef:
        """Open a named trial sheet from a claimable formal version.

        The sheet inherits every tile at ``version`` and keeps its own
        trial revisions.  An internal snapshot pin preserves the sheet's
        opening colours through compaction.  Returns a :class:`SheetRef`,
        which behaves as the sheet id and also unpacks as
        ``(sheet_id, base_version)``.
        """
        with self._lock:
            self._ensure_open()
            if _is_int(name) and version is None and base_version is None and base is None:
                version = name
                name = None
            if base_version is None and base is not None:
                base_version = base
            if base_version is not None:
                version = base_version
            credential_ref = credential_id if credential_id is not None else cred_id
            if credential_ref is not None:
                base = self._cred_base(credential_ref)
            else:
                if version is None:
                    version = self._latest
                if not _is_int(version) or not (
                    self._retention_start <= version <= self._latest
                ):
                    raise WorkspaceError(
                        "version_out_of_range",
                        "trial sheet base version %r is not a committed version "
                        "at or beyond retention start %d"
                        % (version, self._retention_start),
                    )
                base = version

            sid = self._next_sheet_id
            if name is None:
                name = "trial-sheet-%d" % sid
            if not isinstance(name, str):
                name = str(name)
            if not name:
                raise WorkspaceError("bad_request", "a trial sheet needs a name")
            if name in self._sheet_names:
                raise WorkspaceError(
                    "trial_sheet_name_exists",
                    "trial sheet name %r is already used by sheet %d"
                    % (name, self._sheet_names[name]),
                    sheet_id=self._sheet_names[name],
                )

            cred_id_value, base = self._allocate_credential_locked(
                base, kind="trial_sheet"
            )
            record = {"t": "s", "id": sid, "name": name, "b": base, "c": cred_id_value}
            self._journal_append(record)
            self._sheets[sid] = {
                "id": sid,
                "name": name,
                "base": base,
                "cred": cred_id_value,
            }
            self._sheet_names[name] = sid
            self._next_sheet_id += 1
            return SheetRef(sid, base, name).bind(self)

    def list_trial_sheets(self) -> list:
        """Return summary and trial-tile index for every named sheet."""
        with self._lock:
            self._ensure_open()
            return [
                self._sheet_public_locked(self._sheets[sid])
                for sid in sorted(self._sheets)
            ]

    def get_trial_sheet(self, sheet_ref) -> dict:
        """Return one sheet's opening version and current trial revisions."""
        with self._lock:
            self._ensure_open()
            sheet = self._resolve_sheet_locked(sheet_ref)
            return self._sheet_public_locked(sheet)

    def submit_trial(self, sheet_ref, tiles) -> int:
        """Submit an atomic batch of colours to one trial sheet.

        Trial revisions are private to the sheet.  Returns the monotonic
        trial revision number.  The same formal tile may be revised on
        multiple sheets independently.
        """
        with self._lock:
            self._ensure_open()
            sheet = self._resolve_sheet_locked(sheet_ref)
            normed = self._normalize_tile_batch(tiles)
            for key, _data in normed:
                self._check_tile(*key)

            sid = sheet["id"]
            revision = self._next_trial_rev
            fname = "t%08d.bin" % revision
            payload = b"".join(data for _key, data in normed)
            crc = zlib.crc32(payload)
            self._write_payload(self._trial_dir_fd, self._trial_data_path, fname, payload)
            self._journal_append(
                {
                    "t": "t",
                    "rv": revision,
                    "sid": sid,
                    "tiles": [list(key) for key, _ in normed],
                    "f": fname,
                    "crc": crc,
                }
            )
            file_entries = []
            for offset_index, (key, _data) in enumerate(normed):
                offset = offset_index * TILE_BYTES
                trial_key = (sid, *key)
                self._trial_entries.setdefault(trial_key, []).append(
                    (revision, fname, offset)
                )
                self._trial_current[trial_key] = revision
                file_entries.append(((sid, key), revision, offset))
            self._trial_file_index[fname] = file_entries
            self._trial_file_crc[fname] = crc
            self._next_trial_rev += 1
            return revision

    def read_trial(
        self, sheet_ref, layer: int, tx: int, ty: int, revision=None
    ) -> bytes:
        """Read a sheet's current trial tile, or a pinned trial revision."""
        with self._lock:
            self._ensure_open()
            sheet = self._resolve_sheet_locked(sheet_ref)
            self._check_tile(layer, tx, ty)
            trial_key = (sheet["id"], layer, tx, ty)
            entries = self._trial_entries.get(trial_key)
            if revision is not None:
                if not _is_int(revision):
                    raise WorkspaceError("bad_request", "trial revision must be an integer")
                chosen = next(
                    (entry for entry in entries or [] if entry[0] == revision), None
                )
                if chosen is None:
                    raise WorkspaceError(
                        "unknown_trial_revision",
                        "trial sheet %d has no revision %d for tile (%d,%d)"
                        % (sheet["id"], revision, tx, ty),
                    )
            elif entries:
                chosen = entries[-1]
            else:
                # An untried cell continues the formal version from which
                # this named sheet was opened.
                return self._read_formal_at(sheet["base"], (layer, tx, ty))
            return self._read_payload_entry(self._trial_data_path, chosen[1], chosen[2])

    # ------------------------------------------------------------------
    # approval / release orders
    # ------------------------------------------------------------------

    @staticmethod
    def _coerce_selection_key(value) -> tuple:
        if isinstance(value, dict):
            if "key" in value:
                return Workspace._coerce_selection_key(value["key"])
            value = (
                value.get("layer", value.get("l")),
                value.get("tx", value.get("x")),
                value.get("ty", value.get("y")),
            )
        try:
            sequence = tuple(value)
        except TypeError as exc:
            raise WorkspaceError("bad_request", "selection tile must be a coordinate") from exc
        if len(sequence) < 3:
            raise WorkspaceError("bad_request", "selection tile needs (layer, tx, ty)")
        key = tuple(sequence[:3])
        if not all(_is_int(part) for part in key):
            raise WorkspaceError("invalid_tile", "selection coordinates must be integers")
        return key

    def _normalize_selection_groups(self, selections) -> list:
        if selections is None:
            return []
        if isinstance(selections, dict):
            if any(
                key in selections
                for key in ("sheet", "sheet_id", "sheet_name", "name")
            ):
                raw_groups = [selections]
            else:
                raw_groups = list(selections.items())
        elif isinstance(selections, (list, tuple)):
            raw_groups = list(selections)
        else:
            raise WorkspaceError("bad_request", "selections must be groups of sheet tiles")

        groups = []
        for group in raw_groups:
            if isinstance(group, dict):
                sheet_ref = group.get(
                    "sheet",
                    group.get(
                        "sheet_id", group.get("sheet_name", group.get("name"))
                    ),
                )
                raw_tiles = group.get(
                    "tiles", group.get("tile", group.get("keys", group.get("key")))
                )
                if raw_tiles is None:
                    if any(
                        key in group
                        for key in ("layer", "tx", "ty", "l", "x", "y")
                    ):
                        tiles = [self._coerce_selection_key(group)]
                    else:
                        raw_tiles = []
                else:
                    if isinstance(raw_tiles, dict):
                        tiles = [self._coerce_selection_key(raw_tiles)]
                    elif isinstance(raw_tiles, (list, tuple)) and len(raw_tiles) == 3 and all(
                        _is_int(part) for part in raw_tiles
                    ) and not any(key in group for key in ("tiles", "keys")):
                        # A bare coordinate tuple supplied as the "tile" field.
                        tiles = [self._coerce_selection_key(raw_tiles)]
                    elif isinstance(raw_tiles, (list, tuple)):
                        tiles = [
                            self._coerce_selection_key(tile) for tile in raw_tiles
                        ]
                    else:
                        raise WorkspaceError(
                            "bad_request", "a selection group needs tile coordinates"
                        )
            elif isinstance(group, (list, tuple)):
                if len(group) == 2:
                    sheet_ref, raw_tiles = group
                    if isinstance(raw_tiles, dict):
                        tiles = [self._coerce_selection_key(raw_tiles)]
                    elif isinstance(raw_tiles, (list, tuple)):
                        if len(raw_tiles) == 3 and all(
                            _is_int(part) for part in raw_tiles
                        ):
                            tiles = [self._coerce_selection_key(raw_tiles)]
                        else:
                            tiles = [
                                self._coerce_selection_key(tile) for tile in raw_tiles
                            ]
                    else:
                        raise WorkspaceError(
                            "bad_request", "a selection group needs tile coordinates"
                        )
                elif (
                    len(group) >= 4
                    and _is_int(group[1])
                    and _is_int(group[2])
                    and _is_int(group[3])
                ):
                    sheet_ref = group[0]
                    tiles = [(group[1], group[2], group[3])]
                elif len(group) == 3 and all(_is_int(part) for part in group):
                    raise WorkspaceError(
                        "bad_request",
                        "each selection group must name a trial sheet",
                    )
                else:
                    raise WorkspaceError("bad_request", "invalid selection group %r" % (group,))
            else:
                raise WorkspaceError("bad_request", "invalid selection group %r" % (group,))
            if not tiles:
                raise WorkspaceError(
                    "empty_release_order",
                    "a release order must circle at least one trialed tile",
                )
            groups.append((sheet_ref, tiles))
        return groups

    def _group_flat_items(self, items) -> list:
        groups = []
        index = {}
        for item in items:
            if isinstance(item, dict):
                sheet_ref = item.get(
                    "sheet", item.get("sheet_id", item.get("sheet_name", item.get("name")))
                )
                key = self._coerce_selection_key(item)
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                sheet_ref, raw_key = item
                key = self._coerce_selection_key(raw_key)
            elif isinstance(item, (list, tuple)) and len(item) >= 4:
                sheet_ref = item[0]
                key = self._coerce_selection_key(item[1:4])
            else:
                raise WorkspaceError("bad_request", "invalid flat selection item %r" % (item,))
            if sheet_ref not in index:
                index[sheet_ref] = len(groups)
                groups.append((sheet_ref, []))
            groups[index[sheet_ref]][1].append(key)
        return groups

    def create_release_order(
        self,
        selections=None,
        name=None,
        tiles=None,
        *,
        items=None,
        groups=None,
    ) -> OrderRef:
        """Circle trialed revisions from one or more sheets into one order.

        The order pins the exact trial revision visible at approval time.
        Formal target keys are unique across the whole order.  Approval does
        not change the formal draft and does not lock further trial edits.
        """
        with self._lock:
            self._ensure_open()
            if isinstance(name, (list, tuple)) and tiles is None:
                tiles = name
                name = None
            if groups is not None:
                normalized_groups = self._normalize_selection_groups(groups)
            elif items is not None:
                normalized_groups = self._group_flat_items(items)
            elif selections is not None:
                if self._is_sheet_reference(selections) and tiles is not None:
                    normalized_groups = self._normalize_selection_groups(
                        [(selections, tiles)]
                    )
                else:
                    normalized_groups = self._normalize_selection_groups(selections)
            elif tiles is not None:
                raise WorkspaceError(
                    "bad_request", "create_release_order needs a sheet and tiles"
                )
            else:
                raise WorkspaceError(
                    "empty_release_order",
                    "a release order must circle at least one trialed tile",
                )
            if not normalized_groups:
                raise WorkspaceError(
                    "empty_release_order",
                    "a release order must circle at least one trialed tile",
                )

            record_items = []
            group_records = []
            target_seen = set()
            for sheet_ref, tile_keys in normalized_groups:
                sheet = self._resolve_sheet_locked(sheet_ref)
                sid = sheet["id"]
                group_keys = []
                for key in tile_keys:
                    self._check_tile(*key)
                    if key in target_seen:
                        raise WorkspaceError(
                            "duplicate_tile",
                            "formal target layer %d tile (%d,%d) appears more "
                            "than once in the release order" % key,
                        )
                    target_seen.add(key)
                    trial_key = (sid, *key)
                    revision = self._trial_current.get(trial_key)
                    if revision is None:
                        raise WorkspaceError(
                            "tile_not_trialed",
                            "sheet %r has no trial revision for layer %d tile (%d,%d)"
                            % (sheet["name"], key[0], key[1], key[2]),
                        )
                    entry = next(
                        entry
                        for entry in self._trial_entries[trial_key]
                        if entry[0] == revision
                    )
                    data = self._read_payload_entry(
                        self._trial_data_path, entry[1], entry[2]
                    )
                    record_items.append(
                        {
                            "k": list(key),
                            "s": sid,
                            "r": revision,
                            "f": entry[1],
                            "o": entry[2],
                            "c": zlib.crc32(data),
                        }
                    )
                    group_keys.append(list(key))
                group_records.append(
                    {
                        "sheet_id": sid,
                        "name": sheet["name"],
                        "base_version": sheet["base"],
                        "tiles": group_keys,
                    }
                )

            oid = self._next_order_id
            if name is None:
                name = "release-%d" % oid
            if not isinstance(name, str):
                name = str(name)
            if not name:
                raise WorkspaceError("bad_request", "a release order needs a name")
            if name in self._order_names:
                raise WorkspaceError(
                    "release_order_name_exists",
                    "release order name %r is already used by order %d"
                    % (name, self._order_names[name]),
                    order_id=self._order_names[name],
                )

            self._journal_append(
                {
                    "t": "a",
                    "id": oid,
                    "name": name,
                    "groups": group_records,
                    "items": record_items,
                }
            )
            self._orders[oid] = {
                "id": oid,
                "name": name,
                "status": "approved",
                "version": None,
                "items": record_items,
                "groups": group_records,
            }
            self._order_names[name] = oid
            self._next_order_id += 1
            return OrderRef(oid, name, "approved", None).bind(self)

    @staticmethod
    def _is_sheet_reference(value) -> bool:
        return isinstance(value, (int, str, SheetRef)) and not isinstance(value, bool)

    def _order_public_locked(self, order: dict) -> dict:
        return {
            "order_id": order["id"],
            "id": order["id"],
            "name": order["name"],
            "status": order["status"],
            "version": order["version"],
            "formal_version": order["version"],
            "groups": [dict(group) for group in order["groups"]],
            "selections": [dict(group) for group in order["groups"]],
            "items": [dict(item) for item in order["items"]],
            "tiles": [list(item["k"]) for item in order["items"]],
        }

    def get_release_order(self, order_ref) -> dict:
        """Return the immutable approval record and current delivery state."""
        with self._lock:
            self._ensure_open()
            order = self._resolve_order_locked(order_ref)
            return self._order_public_locked(order)

    def list_release_orders(self) -> list:
        """Return all release orders in creation order."""
        with self._lock:
            self._ensure_open()
            return [
                self._order_public_locked(self._orders[oid])
                for oid in sorted(self._orders)
            ]

    def _order_changes_locked(self, order: dict) -> list:
        changes = []
        for item in order["items"]:
            key = tuple(item["k"])
            sid = item["s"]
            sheet = self._sheets[sid]
            trial_key = (sid, *key)
            current_revision = self._trial_current.get(trial_key)
            if current_revision != item["r"]:
                changes.append(
                    {
                        "tile": list(key),
                        "side": "trial",
                        "sheet_id": sid,
                        "sheet_name": sheet["name"],
                        "approved_revision": item["r"],
                        "current_revision": current_revision,
                    }
                )
            formal_version = self._last_write.get(key, 0)
            if formal_version > sheet["base"]:
                changes.append(
                    {
                        "tile": list(key),
                        "side": "formal",
                        "sheet_id": sid,
                        "sheet_name": sheet["name"],
                        "base_version": sheet["base"],
                        "last_version": formal_version,
                    }
                )
        return changes

    def check_release_order(self, order_ref) -> dict:
        """Report current trial/formal drift without delivering the order."""
        with self._lock:
            self._ensure_open()
            order = self._resolve_order_locked(order_ref)
            changes = self._order_changes_locked(order)
            return {
                "order_id": order["id"],
                "status": order["status"],
                "version": order["version"],
                "valid": not changes and order["status"] == "approved",
                "changes": changes,
                "conflicts": sorted({tuple(change["tile"]) for change in changes}),
            }

    def read_release_order_tile(self, order_ref, layer=None, tx=None, ty=None, tile=None) -> bytes:
        """Read the exact tile revision captured by an approval."""
        with self._lock:
            self._ensure_open()
            order = self._resolve_order_locked(order_ref)
            if tile is not None:
                key = self._coerce_selection_key(tile)
            else:
                key = (layer, tx, ty)
                self._check_tile(*key)
            item = next(
                (item for item in order["items"] if tuple(item["k"]) == key), None
            )
            if item is None:
                raise WorkspaceError(
                    "tile_not_in_order",
                    "release order %d does not contain tile %r" % (order["id"], key),
                )
            return self._read_payload_entry(
                self._trial_data_path, item["f"], item["o"]
            )

    def _delivery_receipt_locked(self, order: dict, idempotent: bool) -> dict:
        return {
            "order_id": order["id"],
            "release_order_id": order["id"],
            "name": order["name"],
            "status": "delivered",
            "version": order["version"],
            "formal_version": order["version"],
            "tiles": [list(item["k"]) for item in order["items"]],
            "idempotent": idempotent,
        }

    def deliver_release_order(self, order_ref) -> dict:
        """Atomically deliver every circled revision as one formal version.

        A successful order is idempotent: repeating the same order returns
        the original formal version without consuming another one.  Any
        trial-side or formal-side drift makes the whole order fail and no
        selected colour reaches the formal history.
        """
        with self._lock:
            self._ensure_open()
            order = self._resolve_order_locked(order_ref)
            if order["status"] == "delivered" and order["version"] is not None:
                return self._delivery_receipt_locked(order, True)

            changes = self._order_changes_locked(order)
            if changes:
                raise ReleaseConflictError(changes)

            keys = [tuple(item["k"]) for item in order["items"]]
            payload_parts = []
            for item in order["items"]:
                data = self._read_payload_entry(
                    self._trial_data_path, item["f"], item["o"]
                )
                expected_crc = item.get("c")
                if _is_int(expected_crc) and zlib.crc32(data) != expected_crc:
                    raise WorkspaceError(
                        "corrupt_data",
                        "approved tile revision %s offset %d fails CRC"
                        % (item["f"], item["o"]),
                    )
                payload_parts.append(data)
            payload = b"".join(payload_parts)
            crc = zlib.crc32(payload)
            version = self._latest + 1
            fname = "v%08d.bin" % version
            self._write_payload(self._data_dir_fd, self._data_path, fname, payload)
            self._journal_append(
                {
                    "t": "c",
                    "v": version,
                    "kind": "delivery",
                    "order": order["id"],
                    "order_id": order["id"],
                    "tiles": [list(key) for key in keys],
                    "f": fname,
                    "crc": crc,
                }
            )
            self._install_formal_commit(version, keys, fname, crc)
            order["status"] = "delivered"
            order["version"] = version
            return self._delivery_receipt_locked(order, False)

    # Convenience aliases for the trial/review vocabulary.
    open_trial_sheet = create_trial_sheet
    create_trial = create_trial_sheet
    new_trial_sheet = create_trial_sheet
    create_sheet = create_trial_sheet
    open_sheet = create_trial_sheet
    create_color_sheet = create_trial_sheet
    create_proof_sheet = create_trial_sheet
    create_swatch_sheet = create_trial_sheet
    commit_trial = submit_trial
    trial_commit = submit_trial
    update_trial = submit_trial
    submit_sheet = submit_trial
    commit_sheet = submit_trial
    submit_color = submit_trial
    commit_color = submit_trial
    add_trial_tiles = submit_trial
    read_trial_tile = read_trial
    read_sheet_tile = read_trial
    read_color_sheet = read_trial
    get_trial = get_trial_sheet
    get_sheet = get_trial_sheet
    get_color_sheet = get_trial_sheet
    list_trials = list_trial_sheets
    list_sheets = list_trial_sheets
    list_color_sheets = list_trial_sheets
    create_approval = create_release_order
    create_approval_order = create_release_order
    approve_release_order = create_release_order
    approve_tiles = create_release_order
    circle_tiles = create_release_order
    make_release_order = create_release_order
    create_review_order = create_release_order
    create_print_order = create_release_order
    create_delivery_order = create_release_order
    get_approval = get_release_order
    get_approval_order = get_release_order
    get_order = get_release_order
    list_approvals = list_release_orders
    list_orders = list_release_orders
    check_approval = check_release_order
    check_order = check_release_order
    read_approval_tile = read_release_order_tile
    read_order_tile = read_release_order_tile
    deliver_approval = deliver_release_order
    deliver_order = deliver_release_order
    submit_release_order = deliver_release_order
    submit_order = deliver_release_order
    release_order = deliver_release_order
    publish_release_order = deliver_release_order
    publish_order = deliver_release_order
    print_release_order = deliver_release_order
    print_order = deliver_release_order

    # ------------------------------------------------------------------
    # compaction
    # ------------------------------------------------------------------

    def gc(self, retention_start) -> dict:
        """Advance the retention start to a committed version.

        New credentials can no longer be issued for earlier versions;
        credentials already issued keep reading and submitting, with full
        conflict detection.  Reads and commits proceed while old payloads
        are deleted in the background of this call.
        """
        with self._lock:
            self._ensure_open()
            start = retention_start
            if not _is_int(start) or start < 1 or start > self._latest:
                raise WorkspaceError(
                    "unknown_version",
                    "retention start %r is not a committed version (latest is %d)"
                    % (start, self._latest),
                )
            if start < self._retention_start:
                raise WorkspaceError(
                    "retention_regress",
                    "retention start cannot move back (%d < %d)"
                    % (start, self._retention_start),
                )
            if self._gc_in_progress:
                raise WorkspaceError(
                    "gc_in_progress", "another compaction is already running"
                )
            # Takes effect at once for new credentials; if the process dies
            # before the journal record lands, the whole gc is discarded.
            self._retention_start = start
            self._gc_in_progress = True
        try:
            with self._lock:
                self._journal_append({"t": "g", "g": start})
                keep = self._compute_keep_files()
                victims = sorted(set(self._file_index) - keep)
                self._prune_to(keep)
            deleted = 0
            for i in range(0, len(victims), _GC_DELETE_CHUNK):
                chunk = victims[i : i + _GC_DELETE_CHUNK]
                with self._lock:
                    for name in chunk:
                        try:
                            os.unlink(os.path.join(self._data_path, name))
                            deleted += 1
                        except FileNotFoundError:
                            pass
                if self._gc_chunk_delay and i + _GC_DELETE_CHUNK < len(victims):
                    time.sleep(self._gc_chunk_delay)
            with self._lock:
                return {
                    "retention_start": start,
                    "deleted_files": deleted,
                    "kept_files": len(self._file_index),
                    "workspace_allocated_bytes": self._allocated_bytes(),
                }
        finally:
            with self._lock:
                self._gc_in_progress = False
                self._gc_done.notify_all()

    # ------------------------------------------------------------------
    # introspection and lifecycle
    # ------------------------------------------------------------------

    def info(self) -> dict:
        with self._lock:
            self._ensure_open()
            return {
                "canvas": [self._draft.width, self._draft.height],
                "tile_size": TILE,
                "tile_bytes": TILE_BYTES,
                "layers": [
                    {
                        "index": lay.index,
                        "name": lay.name,
                        "bbox": [lay.left, lay.top, lay.right, lay.bottom],
                        "visible": lay.visible,
                        "opacity": lay.opacity,
                    }
                    for lay in self._draft.layers
                ],
                "base_path": self._base_path,
                "base_sha256": self._base_sha256,
                "latest_version": self._latest,
                "retention_start": self._retention_start,
            }

    def status(self) -> dict:
        with self._lock:
            self._ensure_open()
            return {
                "latest_version": self._latest,
                "retention_start": self._retention_start,
                "gc_in_progress": self._gc_in_progress,
                "credentials": dict(self._creds),
                "released_credentials": len(self._released),
                "data_files": len(self._file_index),
                "trial_sheets": len(self._sheets),
                "trial_payload_files": len(self._trial_file_index),
                "release_orders": len(self._orders),
                "delivered_release_orders": sum(
                    1 for order in self._orders.values() if order["status"] == "delivered"
                ),
                "journal_bytes": os.path.getsize(self._journal_path),
                "workspace_allocated_bytes": self._allocated_bytes(),
            }

    def _allocated_bytes(self) -> int:
        """Disk blocks actually allocated to the workspace (st_blocks based)."""
        total = 0
        for root, _dirs, files in os.walk(self._path):
            for name in files:
                try:
                    total += os.stat(os.path.join(root, name)).st_blocks * 512
                except OSError:
                    pass
        return total

    @property
    def path(self) -> str:
        return self._path

    def _ensure_open(self) -> None:
        if self._closed:
            raise WorkspaceError("closed", "workspace is closed")

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            # A graceful close lets an in-flight compaction finish first.
            while self._gc_in_progress:
                self._gc_done.wait()
            self._closed = True
            try:
                self._journal_fp.flush()
                os.fsync(self._journal_fp.fileno())
                self._journal_fp.close()
            except Exception:
                pass
            try:
                os.close(self._data_dir_fd)
            except Exception:
                pass
            try:
                os.close(self._trial_dir_fd)
            except Exception:
                pass
            try:
                self._draft.close()
            except Exception:
                pass
            try:
                self._lock_fp.close()
            except Exception:
                pass

    def __enter__(self) -> "Workspace":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_json(path: str, obj) -> None:
    tmp = path + ".tmp-%d" % os.getpid()
    with open(tmp, "wb") as fp:
        fp.write(json.dumps(obj, indent=2, sort_keys=True).encode())
        fp.write(b"\n")
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(tmp, path)
    _fsync_dir(os.path.dirname(path) or ".")


def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
