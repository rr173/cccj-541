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
        os.makedirs(self._data_path, exist_ok=True)

        self._replay()
        self._fsck()

        self._journal_fp = open(self._journal_path, "ab", buffering=0)
        self._data_dir_fd = os.open(self._data_path, os.O_RDONLY | os.O_DIRECTORY)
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
        self._released = set()  # released credential ids (never reusable)
        self._entries = {}  # (layer,tx,ty) -> [(version, file, offset)] asc
        self._last_write = {}  # (layer,tx,ty) -> newest version ever
        self._file_index = {}  # file -> [((layer,tx,ty), version, offset)]
        self._file_crc = {}  # file -> crc32 of its content
        self._retention_start = 0
        self._latest = 0
        self._next_cred_id = 1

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
            entries = []
            for offset_index, key in enumerate(keys):
                offset = offset_index * TILE_BYTES
                self._entries.setdefault(key, []).append((version, fname, offset))
                self._last_write[key] = version
                entries.append((key, version, offset))
            self._file_index[fname] = entries
            self._file_crc[fname] = crc
            self._latest = version
            return True
        if kind == "g":
            start = rec.get("g")
            if not _is_int(start) or start < self._retention_start:
                return False
            self._retention_start = start
            return True
        return False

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
            cred_id = self._next_cred_id
            self._journal_append({"t": "n", "id": cred_id, "b": version})
            self._creds[cred_id] = version
            self._next_cred_id += 1
            return cred_id, version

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

    def read(self, cred_id, layer: int, tx: int, ty: int) -> bytes:
        """Read one tile as of the credential's version (current if None)."""
        with self._lock:
            self._ensure_open()
            version = self._latest if cred_id is None else self._cred_base(cred_id)
            self._check_tile(layer, tx, ty)
            key = (layer, tx, ty)
            entries = self._entries.get(key)
            chosen = None
            if entries:
                for entry in entries:
                    if entry[0] <= version:
                        chosen = entry
                    else:
                        break
            if chosen is None:
                return self._base_tile(layer, tx, ty)
            fpath = os.path.join(self._data_path, chosen[1])
            with open(fpath, "rb") as fp:
                fp.seek(chosen[2])
                data = fp.read(TILE_BYTES)
            if len(data) != TILE_BYTES:
                raise WorkspaceError(
                    "corrupt_data", "payload %r is truncated" % chosen[1]
                )
            return data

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
                self._check_tile(layer, tx, ty)
                key = (layer, tx, ty)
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
            conflicts = sorted(
                key for key in seen if self._last_write.get(key, 0) > base
            )
            if conflicts:
                raise ConflictError(conflicts)

            version = self._latest + 1
            fname = "v%08d.bin" % version
            payload = b"".join(data for _, data in normed)
            crc = zlib.crc32(payload)
            fpath = os.path.join(self._data_path, fname)
            with open(fpath, "wb") as fp:
                fp.write(payload)
                fp.flush()
                os.fsync(fp.fileno())
            os.fsync(self._data_dir_fd)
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
            file_entries = []
            for offset_index, (key, _data) in enumerate(normed):
                offset = offset_index * TILE_BYTES
                self._entries.setdefault(key, []).append((version, fname, offset))
                self._last_write[key] = version
                file_entries.append((key, version, offset))
            self._file_index[fname] = file_entries
            self._file_crc[fname] = crc
            self._latest = version
            return version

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
