import io
import json
import os
import sys
import threading

import pytest

from preprocessing.errors import ServiceError
from preprocessing.worker import Context


class Pipes:
    """The worker's stdin/stdout, with the coordinator's ends for the test."""

    def __init__(self, monkeypatch):
        read_in, self.to_worker = os.pipe()
        self.from_worker, write_out = os.pipe()
        stdin = io.TextIOWrapper(os.fdopen(read_in, 'rb'))
        monkeypatch.setattr(sys, 'stdin', stdin)
        monkeypatch.setattr(sys, 'stdout', io.TextIOWrapper(os.fdopen(write_out, 'wb'), line_buffering=True))
        self.requests = os.fdopen(self.from_worker, 'rb')
        self.replies = os.fdopen(self.to_worker, 'wb')

    def read(self):
        return json.loads(self.requests.readline())

    def reply(self, message):
        self.replies.write((json.dumps(message) + '\n').encode())
        self.replies.flush()


def test_concurrent_model_requests_each_get_their_own_reply(tmp_path, monkeypatch):
    pipes = Pipes(monkeypatch)
    context = Context(tmp_path, 10**9, concurrency=3)
    results = {}

    def ask(name):
        results[name] = context.model({'kind': 'page-ocr', 'prompt': name}, [])['text']

    threads = [threading.Thread(target=ask, args=(name,)) for name in 'abc']
    for thread in threads:
        thread.start()
    requests = [pipes.read() for _ in threads]
    assert all(r['type'] == 'model' for r in requests)
    # The coordinator answers in reverse order; each answer names its request.
    for request in reversed(requests):
        pipes.reply({'requestId': request['requestId'], 'result': {'text': 'for ' + request['operation']['prompt']}})
    for thread in threads:
        thread.join(5)
    assert results == {'a': 'for a', 'b': 'for b', 'c': 'for c'}


def test_only_concurrency_requests_wait_at_once(tmp_path, monkeypatch):
    pipes = Pipes(monkeypatch)
    context = Context(tmp_path, 10**9, concurrency=2)
    threads = [threading.Thread(target=context.model, args=({'kind': 'page-ocr', 'prompt': str(n)}, [])) for n in range(3)]
    for thread in threads:
        thread.start()
    first = [pipes.read(), pipes.read()]
    # The third request is written only once a slot frees.
    pipes.reply({'requestId': first[0]['requestId'], 'result': {'text': 'x'}})
    third = pipes.read()
    assert third['requestId'] not in {r['requestId'] for r in first}
    for request in (first[1], third):
        pipes.reply({'requestId': request['requestId'], 'result': {'text': 'x'}})
    for thread in threads:
        thread.join(5)
    assert not any(thread.is_alive() for thread in threads)


def test_a_closed_coordinator_fails_every_waiting_request(tmp_path, monkeypatch):
    pipes = Pipes(monkeypatch)
    context = Context(tmp_path, 10**9, concurrency=2)
    errors = []

    def ask():
        try:
            context.model({'kind': 'page-ocr', 'prompt': 'x'}, [])
        except ServiceError as error:
            errors.append(error.code)

    threads = [threading.Thread(target=ask) for _ in range(2)]
    for thread in threads:
        thread.start()
    pipes.read(), pipes.read()
    pipes.replies.close()
    for thread in threads:
        thread.join(5)
    assert errors == ['RUNTIME_INTERRUPTED'] * 2
    with pytest.raises(ServiceError):
        context.model({'kind': 'page-ocr', 'prompt': 'x'}, [])
