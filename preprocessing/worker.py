"""One short-lived parser, bounded IPC, no SQLite or provider credentials."""
import ctypes
import json
import os
import resource
import signal
import sys
import threading
import time
from pathlib import Path

from preprocessing.archive_limits import (
    ARCHIVE_MANIFEST_BYTES,
    ARCHIVE_OUTPUT_BYTES,
    Budget,
)
from preprocessing.errors import ServiceError
from preprocessing.table_recovery import RECOVERY_EVENT_FIELDS, validate_page_range


class Context:
    def __init__(self, output, limit, response_bytes=256 * 1024, *, work_deadline=None, resume=None,
                 concurrency=1):
        self.output, self.limit = output, limit
        # Up to `concurrency` model requests wait at once. Lines to the coordinator
        # are written whole under one lock; one reader thread hands each reply to
        # the request with its ID.
        self.concurrency = concurrency
        self._slots = threading.BoundedSemaphore(concurrency)
        self._writing = threading.Lock()
        self._waiting = {}
        self._waiting_lock = threading.Lock()
        self._reader = None
        self._closed = None
        self._serial = 0
        self.resume = resume
        # Coordinator and subprocess share the host monotonic clock. This value
        # is transient IPC only, never a reusable persisted timestamp.
        self.work_deadline = work_deadline
        # JSON escaping can expand every output byte sixfold, plus envelope metadata.
        self.ipc_bytes = response_bytes * 8 + 65536

    def work_remaining(self):
        return float('inf') if self.work_deadline is None else max(0, self.work_deadline - time.monotonic())

    def event(self, name, **data):
        if not isinstance(name, str) or not name.startswith('table.'):
            return
        compact = {key: value for key, value in data.items() if key in RECOVERY_EVENT_FIELDS
                   and type(value) in {str, int, float, bool, type(None)}}
        self.send({'type': 'event', 'name': name, 'data': compact})

    def progress(self, stage_id, completed_units, total_units):
        self.send({'type': 'progress', 'stage': {
            'id': stage_id, 'completedUnits': completed_units, 'totalUnits': total_units,
        }})

    def send(self, message):
        line = json.dumps(message, allow_nan=False) + '\n'
        with self._writing:
            sys.stdout.write(line)
            sys.stdout.flush()

    def check_output(self):
        total = 0
        for path in self.output.rglob('*'):
            if path == self.output / 'extraction.json':
                continue
            if path.is_file():
                total += path.stat().st_size
                if total > self.limit:
                    raise ServiceError('RESOURCE_LIMIT', 'Staged files exceed the output-byte limit.')
        return total

    def model(self, operation, input_refs):
        self.check_output()
        with self._slots:
            with self._waiting_lock:
                if self._closed is not None:
                    raise self._closed
                self._serial += 1
                request_id = str(self._serial)
                waiter = self._waiting[request_id] = {'done': threading.Event()}
                if self._reader is None:
                    self._reader = threading.Thread(target=self._read_replies, daemon=True)
                    self._reader.start()
            self.send({'type': 'model', 'requestId': request_id, 'operation': operation, 'inputRefs': input_refs})
            waiter['done'].wait()
        if 'failure' in waiter:
            raise waiter['failure']
        reply = waiter['reply']
        if 'error' in reply:
            error = reply['error']
            raise ServiceError(error['code'], error['message'])
        return reply['result']

    def _read_replies(self):
        while True:
            raw = sys.stdin.buffer.readline(self.ipc_bytes + 1)
            failure = None
            if not raw:
                failure = ServiceError('RUNTIME_INTERRUPTED', 'Coordinator disconnected.')
            elif len(raw) > self.ipc_bytes or not raw.endswith(b'\n'):
                failure = ServiceError('RESOURCE_LIMIT', 'Model reply exceeds the configured IPC limit.')
            else:
                reply = json.loads(raw)
                with self._waiting_lock:
                    # A reply without an ID belongs to the only request waiting, as in serial IPC.
                    identity = (str(reply['requestId']) if 'requestId' in reply
                                else next(iter(self._waiting)) if len(self._waiting) == 1 else None)
                    waiter = self._waiting.pop(identity, None)
                if waiter is None:
                    failure = ServiceError('RUNTIME_INTERRUPTED', 'A model reply matched no waiting request.')
                else:
                    waiter['reply'] = reply
                    waiter['done'].set()
                    continue
            # The reply stream can no longer be attributed: every waiting request fails.
            with self._waiting_lock:
                self._closed = failure
                waiters, self._waiting = list(self._waiting.values()), {}
            for waiter in waiters:
                waiter['failure'] = failure
                waiter['done'].set()
            return


def main():
    # Linux parent-death signal closes the parser lifetime race; the inherited
    # owner lock also blocks replacement ownership until this process exits.
    parent = int(os.environ['PREPROCESSING_PARENT_PID'])
    if ctypes.CDLL(None).prctl(1, signal.SIGKILL) != 0 or os.getppid() != parent:
        sys.exit(70)
    request = json.loads(sys.stdin.buffer.readline(1024 * 1024))
    limits = request['profile']['limits']
    resource.setrlimit(resource.RLIMIT_AS, (limits['workerMemoryBytes'], limits['workerMemoryBytes']))
    resource.setrlimit(resource.RLIMIT_FSIZE, (limits['outputBytes'], limits['outputBytes']))
    resource.setrlimit(resource.RLIMIT_CPU, (limits['jobSeconds'], limits['jobSeconds'] + 1))
    from preprocessing.formats import adapter_for_filename
    from preprocessing.indexes import build_indexes
    output = Path(request['output'])
    resume = None
    if request.get('resumePath'):
        resume = json.loads(Path(request['resumePath']).read_text())
    context = Context(output, limits['outputBytes'], limits['responseBytes'],
                      work_deadline=request.get('workDeadline'), resume=resume,
                      concurrency=limits.get('modelConcurrency', 1))
    stopped = threading.Event()

    def monitor():
        while not stopped.wait(.05):
            try:
                context.check_output()
            except ServiceError as exc:
                context.send({'type': 'error', 'error': exc.as_dict()})
                os._exit(75)
            except OSError:
                # Main extraction reports I/O failures. A disappearing temporary
                # image is expected while the adapter advances to another page.
                time.sleep(.01)
    monitor_thread = threading.Thread(target=monitor, daemon=True)
    monitor_thread.start()
    try:
        adapter = adapter_for_filename(request['snapshot']['filename'])
        archive = '.zip' in adapter.extensions
        if archive:
            context.limit = min(context.limit, ARCHIVE_OUTPUT_BYTES)
        if request['profile'].get('_tableRecoveryOverride') is not None and '.pdf' not in adapter.extensions:
            raise ServiceError('UNSUPPORTED_OPTION', 'tableRecovery overrides require a PDF source.')
        policy = request['profile']['options']['tableRecovery']
        if '.pdf' in adapter.extensions and policy['forcePages']:
            import pypdfium2 as pdfium
            with pdfium.PdfDocument(request['snapshot']['path']) as document:
                validate_page_range(policy, len(document))
        extraction = adapter.extract(request['snapshot'], request['profile'], output, context)
        context.progress('build-index', 0, 1)
        if archive:
            available = Budget(context.limit - context.check_output(), 'Archive files exceed the output-byte limit.')
            build_indexes(extraction, output, limits, charge=available.take)
            metadata = json.dumps(extraction, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            if len(metadata) > ARCHIVE_MANIFEST_BYTES:
                raise ServiceError('RESOURCE_LIMIT', 'Archive result metadata exceeds its byte limit.')
            available.take(len(metadata))
        else:
            build_indexes(extraction, output, limits)
            metadata = json.dumps(extraction).encode('utf-8')
        context.progress('build-index', 1, 1)
        context.check_output()
        stopped.set()
        monitor_thread.join()
        (output / 'extraction.json').write_bytes(metadata)
        context.send({'type': 'complete'})
    except ServiceError as exc:
        context.send({'type': 'error', 'error': exc.as_dict()})
    except (MemoryError, OSError):
        context.send({'type': 'error', 'error': ServiceError('RESOURCE_LIMIT', 'Parser resource limit or I/O failure.').as_dict()})
    except Exception:  # noqa: BLE001 -- process boundary must not disclose input content
        context.send({'type': 'error', 'error': ServiceError('EXTRACTION_FAILED', 'Input could not be extracted.').as_dict()})
    finally:
        stopped.set()


if __name__ == '__main__':
    main()
    # The reply reader may still wait on stdin and cannot be joined; interpreter
    # teardown would then abort on its buffer lock. Every message is already sent.
    sys.stdout.flush()
    os._exit(0)
