"""Authenticated, bounded migration uploads that survive proxy timeouts/restarts."""
import hashlib
import json
import os
import threading

CHUNK_BYTES = 4 * 1024**2
MAX_ARCHIVE_BYTES = 1024**3


class ResumableUpload:
    def _init_upload(self):
        self.upload_lock = threading.Lock()
        self.upload_part = self.directory / 'migration-parts.tmp'
        self.upload_meta = self.directory / 'migration-parts.json'
        self.import_error = None
        # A restart may leave disposable extraction files, but never discard an
        # imported database, its credentials, or the resumable upload archive.
        if not self.imported.exists() and not self.cfg.db_file.exists():
            for name in ('migration-source.tmp', 'migration-source.tmp-wal',
                         'migration-source.tmp-shm', 'migration-clean.tmp',
                         'migration-clean.tmp-wal', 'migration-clean.tmp-shm'):
                (self.directory / name).unlink(missing_ok=True)

    def _receive_allowed(self):
        if self.importing:
            raise ValueError('Migration already in progress; check runtime status')
        if self.marker.exists() or self.child is not None or self.imported.exists() or self.cfg.db_file.exists():
            raise ValueError('Existing imported/enabled state is preserved')

    def _upload_info(self, upload_id):
        if not self.upload_meta.exists():
            raise ValueError('Start the upload first')
        info = json.loads(self.upload_meta.read_text(encoding='utf-8'))
        if upload_id != info['sha256']:
            raise ValueError('Upload ID does not match the pending archive')
        return info

    def start_upload(self, size, sha256):
        if (type(size) is not int or not 16 <= size <= MAX_ARCHIVE_BYTES
                or not isinstance(sha256, str) or len(sha256) != 64
                or any(c not in '0123456789abcdef' for c in sha256)):
            raise ValueError('Invalid migration archive size or SHA-256')
        with self.upload_lock:
            self._receive_allowed()
            if self.upload_meta.exists():
                info = self._upload_info(sha256)
                if info['size'] != size:
                    raise ValueError('Pending archive size differs')
            else:
                # Discard only the disposable partial body from the old upload route.
                (self.directory / 'migration-upload.tmp').unlink(missing_ok=True)
                self.upload_part.unlink(missing_ok=True)
                self.upload_meta.write_text(json.dumps({'size': size, 'sha256': sha256}), encoding='utf-8')
                os.chmod(self.upload_meta, 0o600)
            offset = self.upload_part.stat().st_size if self.upload_part.exists() else 0
            if offset > size:
                raise ValueError('Pending archive is oversized')
            self.import_error = None
            return {'upload_id': sha256, 'offset': offset, 'chunk_bytes': CHUNK_BYTES}

    def upload_chunk(self, upload_id, offset, stream, length, sha256):
        if type(offset) is not int or offset < 0 or not 1 <= length <= CHUNK_BYTES:
            raise ValueError('Invalid chunk offset or size')
        # Read/validate a small bounded body before appending anything to disk.
        data = stream.read(length)
        if len(data) != length or hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError('Incomplete chunk or SHA-256 mismatch')
        with self.upload_lock:
            self._receive_allowed()
            info = self._upload_info(upload_id)
            current = self.upload_part.stat().st_size if self.upload_part.exists() else 0
            if offset + length > info['size']:
                raise ValueError('Chunk exceeds the archive size')
            if offset < current:
                with self.upload_part.open('rb') as source:
                    source.seek(offset)
                    if offset + length > current or source.read(length) != data:
                        raise ValueError('Conflicting duplicate chunk')
                return {'offset': current}  # Response may have been lost; retry is safe.
            if offset != current:
                raise ValueError('Chunk offset differs; resume from server offset')
            with self.upload_part.open('ab') as target:
                os.chmod(self.upload_part, 0o600)
                target.write(data)
                target.flush()
                os.fsync(target.fileno())
            return {'offset': current + length}

    def finish_upload(self, upload_id):
        with self.upload_lock:
            self._receive_allowed()
            info = self._upload_info(upload_id)
            if not self.upload_part.exists() or self.upload_part.stat().st_size != info['size']:
                raise ValueError('Archive upload is incomplete')
            if not self.import_lock.acquire(blocking=False):
                raise ValueError('Migration already in progress')
            self.importing = True
            self.import_error = None
            threading.Thread(target=self._finish_upload, args=(info,), daemon=True).start()
            return {'processing': True}

    def _finish_upload(self, info):
        try:
            digest = hashlib.sha256()
            with self.upload_part.open('rb') as source:
                for block in iter(lambda: source.read(1024**2), b''):
                    digest.update(block)
            if digest.hexdigest() != info['sha256']:
                self.upload_part.unlink(missing_ok=True)
                raise ValueError('Archive SHA-256 mismatch; upload it again')
            self._import_database(None, info['size'], prepared_path=self.upload_part)
            self.upload_meta.unlink(missing_ok=True)
        except Exception as error:
            # Avoid exposing imported configuration or credentials in diagnostics.
            self.import_error = str(error) if type(error) is ValueError else type(error).__name__
            print('Migration background import failed: ' + type(error).__name__, flush=True)
        finally:
            self.importing = False
            self.import_lock.release()
