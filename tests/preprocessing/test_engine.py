import asyncio
import base64
import copy
import hashlib

import httpx
import pytest
from engine_peer import DENY, MODEL, Peer, default_profile

from preprocessing.engine import OpenCodeServerEngine, _Operation
from preprocessing.engine_evidence import operation_marker
from preprocessing.errors import ServiceError


@pytest.fixture
def make(tmp_path):
    def factory(fault='', bind=True, descriptor_loader=None, version='2.0.19'):
        peer = Peer(tmp_path, fault)
        peer.version = version
        descriptor = {'serverUrl': 'http://localhost:1234', 'password': 'private',
            'version': version, 'engineInstanceId': 'engine-1', 'mode': 'standalone',
            'owner': 'test-owner', 'directory': str(tmp_path), 'contextVerified': True,
            'recovery': {'managed': False, 'extractionExcluded': True,
                         'fencedGenerations': ['generation-old'], 'deadEngineInstances': []}}
        client = httpx.AsyncClient(transport=httpx.MockTransport(peer.handle))
        engine = OpenCodeServerEngine(descriptor, input_roots=[tmp_path], rpc_seconds=.2,
                                      cancel_seconds=.2, client=client,
                                      descriptor_loader=descriptor_loader)
        if bind:
            engine.bind(peer.persist)
        return engine, peer

    return factory


async def start(engine, profile=None, refs=None, job='job'):
    return await engine.start('op-' + job, job, 'generation-1', profile or default_profile(),
                              refs or [], {'prompt': 'Read this.'})


@pytest.mark.parametrize('version', ['2.0.19', '2.0.19-geocluster.1', '2.0.19-geocluster.2',
                                     '2.0.20', '2.0.19-other.2', None])
async def test_supported_versions_extract_and_recover(make, version):
    engine, peer = make(version=version)
    try:
        ready = await engine.ready(default_profile())
        assert ready['ready'] and ready['version'] == version
        assert (await start(engine))['text'] == 'transcribed 42'
        record = pending_record(engine)
        peer.sessions[record['sessionId']] = {
            'id': record['sessionId'], 'agent': record['agent'], 'model': record['model'],
            'location': record['location'], 'permissions': DENY,
            'metadata': {'preprocessing': operation_marker(record)},
            'input': {'id': record['inputId'], 'text': 'Read this.',
                      'metadata': {'requestHash': record['requestHash']}}}
        before = len(peer.calls)
        assert (await engine.recover([record]))['settled']
        assert not peer.sessions
        assert not any(c[1].endswith('/prompt') for c in peer.calls[before:])
    finally:
        await engine.close()


@pytest.mark.parametrize('version', ['opencode v2.0.19', [], '', '2.0.19\nsecret', '2.0.' + '1' * 256])
async def test_unsupported_descriptor_versions_rejected_before_http(make, version):
    engine, peer = make()
    try:
        descriptor = {**engine.descriptor, 'version': version}
        with pytest.raises(ServiceError):
            OpenCodeServerEngine(descriptor)
        assert not peer.calls
    finally:
        await engine.close()


@pytest.mark.parametrize('actual', ['2.0.19', '2.0.19-geocluster.1', '2.0.20'])
async def test_different_server_version_blocks_admission_and_recovery_mutations(make, actual):
    engine, peer = make(version='2.0.19-geocluster.2')
    peer.version = actual
    try:
        readiness = await engine.ready(default_profile())
        assert not readiness['ready']
        assert readiness['compatibility']['classification'] == 'inconsistent'
        assert readiness['compatibility']['httpVersion'] == actual
        assert readiness['compatibility']['descriptorVersion'] == '2.0.19-geocluster.2'
        assert 'version_observations_contradict' in readiness['compatibility']['warnings']
        with pytest.raises(ServiceError):
            await start(engine)
        record = pending_record(engine)
        report = await engine.recover([record])
        assert not report['settled'] and 'version' in report['reason'].lower()
        assert peer.calls and all(c[0] == 'GET' and c[1] == '/api/info' for c in peer.calls)
    finally:
        await engine.close()


async def test_enveloped_info_version_mismatch_blocks_readiness_and_recovery(make):
    engine, peer = make(version='2.0.19-geocluster.2')
    original = peer.handle

    async def handle(request):
        if request.url.path == '/api/info':
            return httpx.Response(200, json={'data': {'version': '2.0.20'}})
        return await original(request)

    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        readiness = await engine.ready(default_profile())
        assert not readiness['ready']
        assert readiness['compatibility']['classification'] == 'inconsistent'
        assert readiness['compatibility']['httpVersion'] == '2.0.20'
        assert 'version_observations_contradict' in readiness['compatibility']['warnings']
        report = await engine.recover([pending_record(engine)])
        assert not report['settled'] and 'version' in report['reason'].lower()
    finally:
        await engine.close()


async def test_global_context_ready_without_models_but_explicit_selection_is_not(make):
    engine, peer = make(version=None)
    original = peer.handle

    async def handle(request):
        if request.url.path == '/api/model':
            return httpx.Response(200, json={'data': []})
        return await original(request)

    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        observed = await engine.ready()
        assert observed['ready'] is True
        assert observed['compatibility']['descriptorVersion'] is None
        assert 'descriptor_version_missing' in observed['compatibility']['warnings']
        assert observed['observedAt'].endswith('+00:00')
        assert observed['models'] == []
        explicit = await engine.ready(default_profile())
        assert explicit['ready'] is False and explicit['executionReady'] is True
    finally:
        await engine.close()


async def test_service_model_only_failure_preserves_verified_global_execution(make, tmp_path):
    from preprocessing.service import Service
    engine, _peer = make()
    requested = default_profile()
    requested['models']['vision'] = 'opencode/missing-preference'
    service = Service(tmp_path / 'state', tmp_path, profile=requested, engine=engine)
    await service.start()
    try:
        dependency = (await service.refresh_capabilities())['dependency']
        assert dependency['ready'] is False
        assert dependency['executionReady'] is True
        assert dependency['observedAt']
    finally:
        await service.close()


async def test_persistence_before_create_dispatch_and_evidence_before_delete(make):
    engine, peer = make()
    result = await start(engine)
    assert result['text'] == 'transcribed 42'
    assert result['returnedModel'] == 'opencode/space-bunny-free'
    assert result['usage']['tokens']['input'] == 17
    assert [p['state'] for p in peer.patches] == [
        'prepared', 'prepared', 'dispatch_intent', 'admitted', 'evidence', 'cleanup_pending', 'settled']
    assert peer.patches[0]['mutationAttempted'] is False
    assert peer.patches[1]['mutationAttempted'] is True
    prepared = peer.patches[0]
    assert prepared['sessionId'].startswith('ses_') and prepared['inputId'].startswith('msg_')
    assert prepared['settlement']['settled'] is False
    assert peer.patches[-1]['settlement']['sessionClosed'] is True
    assert not peer.sessions
    await engine.close()


@pytest.mark.parametrize('fault', ['create-lost', 'prompt-lost'])
async def test_lost_ack_readback_never_replays_mutations(make, fault):
    engine, peer = make(fault)
    assert (await start(engine))['text'] == 'transcribed 42'
    assert len([c for c in peer.calls if c[:2] == ('POST', '/api/session')]) == 1
    assert len([c for c in peer.calls if c[1].endswith('/prompt')]) == 1
    await engine.close()


async def test_prompt_that_never_arrived_does_not_block_later_work(make):
    engine, peer = make('prompt-absent')
    profile = default_profile()
    profile['limits'] = {**profile.get('limits', {}), 'modelSeconds': .05}
    with pytest.raises(ServiceError) as error:
        await start(engine, profile)
    assert error.value.settlement['settled'] is True
    assert peer.sessions == {}
    assert len([c for c in peer.calls if c[1].endswith('/prompt')]) == 1
    peer.fault = ''
    assert (await start(engine, job='next'))['text'] == 'transcribed 42'
    await engine.close()


async def test_lost_delete_acknowledgement_settles_when_the_session_is_gone(make):
    engine, _ = make('delete-lost')
    with pytest.raises(ServiceError) as error:
        await start(engine)
    assert error.value.settlement['settled'] is False
    assert (await engine.cancel('job'))['settled'] is True
    assert (await start(engine, job='next'))['text'] == 'transcribed 42'
    await engine.close()


async def test_requests_survive_a_server_that_closes_idle_connections(tmp_path):
    # The server answers once per connection, then drops the next request on it,
    # as a server does when its idle timeout expires while a request is in flight.
    async def serve(reader, writer):
        try:
            await reader.readuntil(b'\r\n\r\n')
            body = b'{"version":"2.0.19","data":[]}'
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n' % len(body) + body)
            await writer.drain()
            await reader.read(1)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    engine = OpenCodeServerEngine({'serverUrl': f'http://127.0.0.1:{port}', 'password': 'private',
        'version': '2.0.19', 'engineInstanceId': 'engine-1', 'mode': 'standalone', 'owner': 'test-owner',
        'directory': str(tmp_path), 'contextVerified': True,
        'recovery': {'managed': False, 'extractionExcluded': True, 'fencedGenerations': [],
                     'deadEngineInstances': []}}, input_roots=[tmp_path], rpc_seconds=2)
    try:
        for _ in range(3):
            assert await engine._http('GET', '/api/session') == []
    finally:
        await engine.close()
        server.close()


async def test_version_change_after_prompt_blocks_normal_cleanup_mutations(make):
    engine, peer = make()
    original = peer.transcript
    def changed(sid):
        peer.version = '2.0.20'
        return original(sid)
    peer.transcript = changed
    try:
        with pytest.raises(ServiceError) as error:
            await start(engine)
        assert error.value.settlement['settled'] is False
        assert peer.sessions and peer.prompted.is_set()
        assert not any(method == 'DELETE' or path.endswith('/interrupt') for method, path, *_ in peer.calls)
    finally:
        await engine.close()


async def test_session_create_that_times_out_does_not_block_later_work(make):
    engine, peer = make('create-absent')
    with pytest.raises(ServiceError) as error:
        await start(engine)
    # A late create can still add the empty session, so it is not reported as closed.
    settlement = error.value.settlement
    assert (settlement['settled'], settlement['sessionClosed']) == (True, False)
    assert settlement['remoteOutcome'] == 'not-dispatched'
    assert len([c for c in peer.calls if c[:2] == ('POST', '/api/session')]) == 1
    assert not peer.prompted.is_set()
    peer.fault = ''
    assert (await start(engine, job='next'))['text'] == 'transcribed 42'
    await engine.close()


async def test_recovery_settles_a_session_create_that_timed_out(make):
    engine, peer = make()
    record = {**pending_record(engine), 'dispatchIntent': False}
    report = await engine.recover([record])
    assert report['settled'] is True
    assert report['operations'][0]['settlement']['remoteOutcome'] == 'not-dispatched'
    assert not any(c[0] != 'GET' for c in peer.calls)
    assert (await engine.ready(default_profile()))['ready']
    await engine.close()


async def test_selection_mismatch_never_prompts(make):
    engine, peer = make('selection')
    with pytest.raises(ServiceError) as error:
        await start(engine)
    assert error.value.code == 'PROVIDER_ISOLATION_FAILED'
    assert not peer.prompted.is_set()
    assert error.value.settlement['settled'] is True
    assert peer.sessions == {}
    await engine.close()


async def test_observed_input_survives_malformed_evidence_and_empty_cleanup(make, monkeypatch):
    engine, peer = make('prompt-lost')
    transcript = peer.transcript
    reads = 0

    def evidence(sid):
        nonlocal reads
        reads += 1
        return [transcript(sid)[0], {'type': 'assistant', 'content': None}] if reads == 1 else []

    monkeypatch.setattr(peer, 'transcript', evidence)
    with pytest.raises(ServiceError) as error:
        await start(engine)
    assert (error.value.code, error.value.status, error.value.retry) == (
        'PROVIDER_ISOLATION_FAILED', 503, 'operator-action')
    assert error.value.settlement['settled'] is True
    assert peer.sessions == {}
    assert len([c for c in peer.calls if c[1].endswith('/prompt')]) == 1
    await engine.close()


async def test_idle_marker_without_completed_assistant_is_not_success(make):
    engine, peer = make('idle-only')
    profile = default_profile()
    profile['limits']['modelSeconds'] = .03
    with pytest.raises(ServiceError) as error:
        await start(engine, profile)
    assert error.value.code == 'PROVIDER_OUTCOME_UNKNOWN'
    assert len([c for c in peer.calls if c[1].endswith('/prompt')]) == 1
    await engine.close()


@pytest.mark.parametrize('fault', ['length', 'refusal', 'multiple', 'empty'])
async def test_terminal_invalid_answer_fails_promptly_preserving_boundaries_and_settlement(make, monkeypatch, fault):
    engine, peer = make()
    transcript = peer.transcript

    def invalid(sid):
        messages = transcript(sid)
        answer = messages[1]
        if fault == 'multiple':
            other = copy.deepcopy(answer)
            other.update(id='msg_other', content=[{'type': 'text', 'text': 'unrelated commentary'}])
            messages.insert(1, other)
        elif fault == 'refusal':
            answer['content'].append({'type': 'refusal', 'refusal': 'cannot transcribe'})
        elif fault == 'empty':
            answer['content'] = [{'type': 'text', 'text': ''}]
        else:
            answer['finish'] = 'length'
        return messages

    monkeypatch.setattr(peer, 'transcript', invalid)
    try:
        # The short outer deadline catches waiting until the 180s model timeout.
        async with asyncio.timeout(1):
            with pytest.raises(ServiceError) as error:
                await start(engine)
        assert error.value.code == 'OUTPUT_INVALID'
        assert error.value.settlement['settled'] is True
        evidence = error.value.evidence
        assert evidence['operationId'] == 'op-job'
        assert evidence['inputId'].startswith('msg_')
        assert [a['id'] for a in evidence['assistantMessages']] == (
            ['msg_other', 'msg_answer'] if fault == 'multiple' else ['msg_answer'])
        if fault == 'length':
            assert evidence['assistantMessages'][0]['finish'] == 'length'
        if fault == 'multiple':
            assert evidence['text'] == ''
        assert not peer.sessions
        assert len([c for c in peer.calls if c[1].endswith('/prompt')]) == 1
    finally:
        await engine.close()


async def test_cancel_only_owned_input_and_session_preserves_other_chat(make):
    engine, peer = make('hang')
    peer.sessions['ses_chat'] = {'id': 'ses_chat', 'text': 'keep me'}
    task = asyncio.create_task(start(engine))
    await peer.prompted.wait()
    settlement = await engine.cancel('job')
    assert settlement['settled'] is True and settlement['sessionClosed'] is True
    with pytest.raises(ServiceError) as error:
        await task
    assert error.value.code == 'RUNTIME_INTERRUPTED'
    assert peer.sessions == {'ses_chat': {'id': 'ses_chat', 'text': 'keep me'}}
    assert any('/inbox/msg_' in c[1] for c in peer.calls)
    await engine.close()


@pytest.mark.parametrize('fault', ['', 'evidence-persistence'])
async def test_persistence_absent_or_failed_prevents_unsafe_mutations(make, fault):
    engine, peer = make(fault, bind=bool(fault))
    with pytest.raises(ServiceError):
        await start(engine)
    if not fault:
        assert not peer.calls
    else:
        assert not any(c[0] == 'DELETE' for c in peer.calls)
        assert peer.sessions
    await engine.close()


async def test_unowned_child_prevents_recursive_delete(make):
    engine, peer = make('child')
    with pytest.raises(ServiceError):
        await start(engine)
    assert not any(c[0] == 'DELETE' and '/inbox/' not in c[1] for c in peer.calls)
    await engine.close()


async def test_readiness_checks_all_roles_and_image_capability_without_prompt(make):
    engine, peer = make()
    assert (await engine.ready(default_profile()))['ready'] is True
    profile = default_profile()
    profile['models']['text'] = 'missing/model'
    assert (await engine.ready(profile))['ready'] is False
    assert not any(c[0] != 'GET' for c in peer.calls)
    assert all(c[3]['location[directory]'] == peer.directory for c in peer.calls if c[1] in ('/api/model', '/api/agent'))
    await engine.close()


async def test_image_hash_and_size_verified_before_network(make, tmp_path):
    from PIL import Image
    image = tmp_path / 'image.png'
    Image.new('RGB', (3, 3), 'white').save(image)
    data = image.read_bytes()
    ref = {'path': str(image), 'mediaType': 'image/png', 'bytes': len(data),
           'sha256': hashlib.sha256(data).hexdigest()}
    for bad in ({'bytes': len(data) + 1}, {'sha256': '0' * 64}, {'path': str(tmp_path / '../bad.png')}):
        engine, peer = make()
        with pytest.raises(ServiceError) as error:
            await start(engine, refs=[{**ref, **bad}])
        assert error.value.code == 'INPUT_LIMIT' and not peer.calls
        await engine.close()
    engine, peer = make()
    await start(engine, refs=[ref])
    prompt = next(c[2] for c in peer.calls if c[1].endswith('/prompt'))
    assert prompt['files'][0]['uri'].startswith('data:image/png;base64,')
    await engine.close()


async def test_recovery_requires_fencing_and_never_replays(make):
    engine, peer = make()
    record = {**pending_record(engine), 'generation': 'not-fenced'}
    report = await engine.recover([record])
    assert report['settled'] is False and 'fenc' in report['reason'].lower()
    assert not any(c[0] != 'GET' for c in peer.calls)
    await engine.close()


async def test_replaced_engine_requires_confirmed_death_and_exclusion(make):
    engine, peer = make()
    record = {**pending_record(engine), 'engineInstanceId': 'engine-old'}
    assert not (await engine.recover([record]))['settled']
    engine.descriptor['recovery']['deadEngineInstances'].append('engine-old')
    report = await engine.recover([record])
    assert report['settled'] is True
    assert report['operations'][0]['settlement']['remoteOutcome'] == 'unknown'
    assert not any(c[1].endswith('/prompt') for c in peer.calls)
    await engine.close()


async def test_prepare_commit_is_a_real_async_barrier(make):
    engine, peer = make()
    entered, committed = asyncio.Event(), asyncio.Event()

    async def persist(oid, jid, patch):
        if patch['state'] == 'prepared':
            entered.set()
            await committed.wait()
        await peer.persist(oid, jid, patch)

    engine.bind(persist)
    task = asyncio.create_task(start(engine))
    await entered.wait()
    assert not any(c[0] != 'GET' for c in peer.calls)
    committed.set()
    assert (await task)['text'] == 'transcribed 42'
    await engine.close()


async def test_prepare_persistence_failure_has_no_mutation(make):
    engine, peer = make()

    async def persist(*args):
        raise OSError('SQLite unavailable')

    engine.bind(persist)
    with pytest.raises(ServiceError) as error:
        await start(engine)
    assert error.value.settlement['settled'] is False
    assert engine._known['op-job'].record['mutationAttempted'] is False
    assert not any(c[0] != 'GET' for c in peer.calls)
    await engine.close()


async def test_vision_readiness_requires_image_capability(make):
    engine, peer = make('no-image')
    assert not (await engine.ready(default_profile()))['ready']
    assert not peer.prompted.is_set()
    await engine.close()


async def test_later_permission_allow_override_is_not_deny_all(make):
    engine, peer = make('permission-override')
    assert not (await engine.ready(default_profile()))['ready']
    assert not peer.prompted.is_set()
    await engine.close()


async def test_fenced_recovery_preserves_terminal_evidence_then_cleans(make):
    engine, peer = make('unsettled')
    profile = default_profile()
    profile['limits']['modelSeconds'] = .02
    with pytest.raises(ServiceError) as error:
        await start(engine, profile)
    assert not error.value.settlement['settled']
    # Start attempts cleanup once: a lost interrupt ack does not trigger retry.
    assert len([c for c in peer.calls if c[1].endswith('/interrupt')]) == 1
    record = copy.deepcopy(peer.records['op-job'])
    peer.fault = ''
    engine.descriptor['recovery']['fencedGenerations'].append(record['generation'])
    report = await engine.recover([record])
    assert report['settled']
    assert report['operations'][0]['evidence']['text'] == 'transcribed 42'
    assert report['operations'][0]['settlement']['sessionClosed']
    assert len([c for c in peer.calls if c[1].endswith('/prompt')]) == 1
    await engine.close()


async def test_invalid_recovery_binding_blocks_fresh_admission(make):
    engine, peer = make()
    report = await engine.recover([{'id': 'broken', 'settlement': {'settled': False}}])
    assert not report['settled']
    assert not (await engine.ready(default_profile()))['ready']
    with pytest.raises(ServiceError):
        await start(engine)
    assert not any(c[0] != 'GET' for c in peer.calls)
    await engine.close()


async def test_output_limit_retains_session_instead_of_truncating_success(make):
    engine, peer = make()
    profile = default_profile()
    profile['limits']['responseBytes'] = 3
    with pytest.raises(ServiceError) as error:
        await start(engine, profile)
    assert error.value.code == 'OUTPUT_INVALID'
    assert not error.value.settlement['settled']
    assert peer.sessions and not any(c[0] == 'DELETE' for c in peer.calls)
    await engine.close()


async def test_image_symlink_and_pixel_budget_rejected_before_network(make, tmp_path):
    from PIL import Image
    image = tmp_path / 'bounded.png'
    Image.new('RGB', (30, 30), 'white').save(image)
    link = tmp_path / 'link.png'
    link.symlink_to(image)
    data = image.read_bytes()
    profile = default_profile()
    profile['limits']['pixels'] = 800
    for path in (image, link):
        engine, peer = make()
        with pytest.raises(ServiceError) as error:
            await start(engine, profile, [{'path': str(path), 'bytes': len(data),
                'sha256': hashlib.sha256(data).hexdigest(), 'mediaType': 'image/png'}])
        assert error.value.code == 'INPUT_LIMIT' and not peer.calls
        await engine.close()


def pending_record(engine, oid='op-old', sid='ses_old'):
    return {'id': oid, 'jobId': 'job', 'generation': 'generation-old',
        'engineInstanceId': engine.descriptor['engineInstanceId'], 'sessionId': sid,
        'inputId': 'msg_' + oid.replace('-', '_'), 'requestHash': 'a' * 64,
        'agent': 'preprocessing', 'model': MODEL,
        'location': {'directory': engine.descriptor['directory']},
        'state': 'outcome_unknown', 'dispatchIntent': True, 'settlement': {'settled': False}}


def cleanup_receipt(record):
    return {key: record[key] for key in ('jobId', 'generation', 'engineInstanceId', 'sessionId', 'inputId', 'requestHash')} | {
        'operationId': record['id'],
        'evidence': {'text': 'owner recovered 42', 'usage': {'tokens': {'input': 19}},
                     'outcome': 'succeeded', 'inputId': record['inputId']},
        'settlement': {'settled': True, 'sessionClosed': True, 'remoteOutcome': 'unknown'}}


@pytest.mark.parametrize('observed', [False, True])
async def test_recovered_dispatch_settles_without_replaying_the_prompt(make, observed):
    engine, peer = make()
    record = pending_record(engine)
    session = {'id': record['sessionId'], 'agent': record['agent'], 'model': record['model'],
               'location': record['location'], 'permissions': DENY,
               'metadata': {'preprocessing': operation_marker(record)}}
    if observed:
        session['input'] = {'id': record['inputId'], 'text': 'Read this.',
                            'metadata': {'requestHash': record['requestHash']}}
    peer.sessions[record['sessionId']] = session
    report = await engine.recover([record])
    assert report['settled'] is True
    assert report['operations'][0]['settlement']['settled'] is True
    assert not any(c[1].endswith('/prompt') for c in peer.calls)
    assert peer.sessions == {}
    if observed:
        assert report['operations'][0]['evidence']['text'] == 'transcribed 42'
    await engine.close()


async def test_descriptor_refresh_updates_origin_auth_and_instance(make):
    fresh = None
    engine, peer = make(descriptor_loader=lambda: fresh)
    fresh = copy.deepcopy(engine.descriptor)
    fresh.update(serverUrl='https://new.example:9443', username='owner-new', password='rotated', engineInstanceId='engine-2')
    requests = []
    original = peer.handle

    async def inspect(request):
        requests.append(request)
        return await original(request)

    await engine._client.aclose()
    engine._client = httpx.AsyncClient(transport=httpx.MockTransport(inspect))
    assert (await engine.ready(default_profile()))['engineInstanceId'] == 'engine-2'
    assert (await start(engine))['text'] == 'transcribed 42'
    assert all(str(r.url).startswith('https://new.example:9443/') for r in requests)
    assert all(r.headers['authorization'] == 'Basic ' + base64.b64encode(b'owner-new:rotated').decode() for r in requests)
    assert peer.records['op-job']['engineInstanceId'] == 'engine-2'
    await engine.close()


async def test_active_readiness_uses_pinned_descriptor_then_idle_refreshes(make):
    fresh, loads = None, []

    def loader():
        loads.append(True)
        return fresh

    engine, peer = make('hang', descriptor_loader=loader)
    fresh = copy.deepcopy(engine.descriptor)
    task = asyncio.create_task(start(engine))
    await peer.prompted.wait()
    count = len(loads)
    fresh.update(engineInstanceId='engine-2', password='new-secret')
    readiness = await engine.ready(default_profile())
    assert readiness['ready'] and readiness['engineInstanceId'] == 'engine-1'
    assert len(loads) == count
    await engine.cancel('job')
    with pytest.raises(ServiceError):
        await task
    assert (await engine.ready(default_profile()))['engineInstanceId'] == 'engine-2'
    await engine.close()


async def test_start_refreshes_before_generation_fence_check(make):
    fresh = None
    engine, peer = make(descriptor_loader=lambda: fresh)
    fresh = copy.deepcopy(engine.descriptor)
    fresh['recovery']['fencedGenerations'].append('generation-1')
    with pytest.raises(ServiceError) as error:
        await start(engine)
    assert 'fenced' in error.value.message
    assert not peer.calls
    await engine.close()


@pytest.mark.parametrize('fault', ['bad-version', 'loader-error', 'bad-port'])
async def test_descriptor_refresh_failure_sanitizes_secrets_and_keeps_old_snapshot(make, fault):
    fresh = None

    def loader():
        if fault == 'loader-error':
            raise OSError('secret-credential')
        return fresh

    engine, peer = make(descriptor_loader=loader)
    fresh = copy.deepcopy(engine.descriptor)
    if fault == 'bad-version':
        fresh['version'] = 'secret-credential'
    elif fault == 'bad-port':
        fresh['serverUrl'] = 'https://example.com:secret-credential'
    report = await engine.ready(default_profile())
    assert not report['ready'] and 'secret-credential' not in str(report)
    assert engine.descriptor['engineInstanceId'] == 'engine-1'
    with pytest.raises(ServiceError) as error:
        await start(engine)
    assert 'secret-credential' not in str(error.value)
    assert not peer.calls
    await engine.close()


@pytest.mark.parametrize('url', ['http://example.com', 'http://10.0.0.8:1234', 'http://[::]:1234',
                               'https://example.com:bad', 'https://example.com:70000'])
def test_descriptor_rejects_remote_http_and_invalid_ports(make, url):
    engine, _ = make()
    descriptor = copy.deepcopy(engine.descriptor)
    descriptor['serverUrl'] = url
    with pytest.raises(ServiceError):
        OpenCodeServerEngine(descriptor)


@pytest.mark.parametrize('url', ['http://127.0.0.1:1234', 'http://[::1]:1234', 'http://localhost:1234',
                               'https://engine.example:9443'])
async def test_descriptor_accepts_loopback_http_and_remote_https(make, url):
    engine, _ = make()
    descriptor = copy.deepcopy(engine.descriptor)
    descriptor['serverUrl'] = url
    other = OpenCodeServerEngine(descriptor)
    await other.close()
    await engine.close()


async def test_refresh_receipt_recovers_deleted_session_without_http_and_commits_evidence_first(make):
    fresh = None
    engine, peer = make(descriptor_loader=lambda: fresh)
    record = pending_record(engine)
    fresh = copy.deepcopy(engine.descriptor)
    fresh['recovery']['cleanupReceipts'] = [cleanup_receipt(record)]
    report = await engine.recover([record])
    assert report['settled']
    assert not peer.calls
    assert [p['state'] for p in peer.patches] == ['evidence', 'settled']
    assert report['operations'][0]['evidence']['text'] == 'owner recovered 42'
    assert peer.patches[-1]['settlement']['sessionClosed']
    assert (await engine.ready(default_profile()))['ready']
    await engine.close()


@pytest.mark.parametrize('key', ['operationId', 'jobId', 'generation', 'engineInstanceId',
                                'sessionId', 'inputId', 'requestHash', 'evidence-input',
                                'unfenced', 'unsettled', 'evidence-size'])
async def test_cleanup_receipt_mismatch_cannot_settle_operation(make, key):
    engine, peer = make()
    record = pending_record(engine)
    receipt = cleanup_receipt(record)
    if key == 'evidence-input':
        receipt['evidence']['inputId'] = 'msg_other'
    elif key == 'unfenced':
        engine.descriptor['recovery']['fencedGenerations'] = []
    elif key == 'unsettled':
        receipt['settlement']['settled'] = False
    elif key == 'evidence-size':
        receipt['evidence']['text'] = 'x' * (256 * 1024 + 1)
    else:
        receipt[key] = 'other'
    engine.descriptor['recovery']['cleanupReceipts'] = [receipt]
    report = await engine.recover([record])
    assert not report['settled']
    assert not any(p.get('settlement', {}).get('settled') for p in peer.patches)
    assert not (await engine.ready(default_profile()))['ready']
    await engine.close()


async def test_receipt_persistence_failure_does_not_drop_binding(make):
    engine, peer = make('evidence-persistence')
    record = pending_record(engine)
    engine.descriptor['recovery']['cleanupReceipts'] = [cleanup_receipt(record)]
    report = await engine.recover([record])
    assert not report['settled'] and record['id'] in engine._known
    assert not any(p['state'] == 'settled' for p in peer.patches)
    assert not peer.calls
    await engine.close()


async def test_prepare_cancellation_persists_not_dispatched_settlement(make):
    engine, peer = make()
    entered, release = asyncio.Event(), asyncio.Event()

    async def persist(oid, jid, patch):
        await peer.persist(oid, jid, patch)
        if patch['state'] == 'prepared':
            entered.set()
            await release.wait()

    engine.bind(persist)
    task = asyncio.create_task(start(engine))
    await entered.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert peer.records['op-job']['settlement']['settled']
    assert peer.records['op-job']['settlement']['remoteOutcome'] == 'not-dispatched'
    assert not any(c[0] != 'GET' for c in peer.calls)
    assert (await engine.ready(default_profile()))['ready']
    await engine.close()


async def test_pre_mutation_persistence_failure_retains_durable_no_mutation_proof(make):
    engine, peer = make()

    async def persist(oid, jid, patch):
        await peer.persist(oid, jid, patch)
        raise OSError('projection failed after SQLite commit')

    engine.bind(persist)
    with pytest.raises(ServiceError):
        await start(engine)
    record = copy.deepcopy(peer.records['op-job'])
    assert record['mutationAttempted'] is False
    assert not any(c[0] != 'GET' for c in peer.calls)
    engine.bind(peer.persist)
    engine.descriptor['recovery']['fencedGenerations'].append(record['generation'])
    assert (await engine.recover([record]))['settled']
    assert peer.records['op-job']['settlement']['remoteOutcome'] == 'not-dispatched'
    await engine.close()


async def test_cancel_aggregates_all_owned_settlements_for_job(make):
    engine, peer = make()
    first = _Operation(pending_record(engine, 'op-unknown', 'ses_foreign'))
    second = _Operation(pending_record(engine, 'op-complete', 'ses_complete'))
    for op in (first, second):
        op.record['dispatchIntent'] = False
    peer.sessions['ses_complete'] = {'id': 'ses_complete', 'agent': 'preprocessing', 'model': MODEL,
        'location': second.record['location'], 'metadata': {'preprocessing': operation_marker(second.record)},
        'permissions': DENY}
    peer.sessions['ses_foreign'] = {**peer.sessions['ses_complete'], 'id': 'ses_foreign'}
    engine._known = {first.record['id']: first, second.record['id']: second}
    result = await engine.cancel('job')
    assert result['settled'] is False
    assert len(result['operations']) == 2
    assert first.record['id'] in engine._known and second.record['id'] not in engine._known
    await engine.close()


async def test_cancel_without_binding_after_failed_recovery_cannot_claim_settlement(make):
    engine, _ = make()
    assert not (await engine.recover([{'id': 'broken', 'settlement': {'settled': False}}]))['settled']
    assert not (await engine.cancel('job'))['settled']
    await engine.close()


async def test_other_work_continues_while_one_prompt_is_unanswered(make):
    engine, peer = make('prompt-absent')
    profile = default_profile()
    profile['limits'] = {**profile['limits'], 'modelConcurrency': 2}
    lost = asyncio.create_task(start(engine, profile))
    while not any(patch['state'] == 'outcome_unknown' for patch in peer.patches):
        await asyncio.sleep(.001)
    peer.fault = ''
    assert (await start(engine, profile, job='other'))['text'] == 'transcribed 42'
    assert not lost.done()
    assert (await engine.cancel('job'))['settled'] is True
    with pytest.raises(ServiceError):
        await lost
    assert peer.sessions == {}
    await engine.close()


async def test_waiting_for_an_answer_does_not_download_the_page_images(make):
    # The transcript contains the prompt's images, so each read of it can take megabytes.
    engine, peer = make('hang')
    task = asyncio.create_task(start(engine))

    while len([c for c in peer.calls if c[1] == '/api/session/active']) < 5:
        await asyncio.sleep(.001)
    assert not any(c[1].endswith('/message') for c in peer.calls)
    peer.fault = ''
    assert (await task)['text'] == 'transcribed 42'
    await engine.close()


async def test_operations_up_to_model_concurrency_are_in_flight_at_once(make):
    engine, peer = make()
    admitted, both, release = [], asyncio.Event(), asyncio.Event()

    async def persist(oid, jid, patch):
        # Each prompt holds at admission until the third start has been refused.
        if patch.get('state') == 'admitted':
            admitted.append(oid)
            if len(admitted) == 2:
                both.set()
            await release.wait()
        await peer.persist(oid, jid, patch)

    engine.bind(persist)
    profile = default_profile()
    profile['limits']['modelConcurrency'] = 2
    try:
        first = asyncio.create_task(start(engine, profile, job='a'))
        second = asyncio.create_task(start(engine, profile, job='b'))
        await asyncio.wait_for(both.wait(), .15)
        with pytest.raises(ServiceError) as error:
            await start(engine, profile, job='c')
        assert error.value.code == 'PROVIDER_UNAVAILABLE'
        release.set()
        assert [(await task)['text'] for task in (first, second)] == ['transcribed 42'] * 2
        assert not engine._known and not engine._active and not peer.sessions
    finally:
        await engine.close()


@pytest.mark.parametrize('state', ['prepared', 'dispatch_intent', 'admitted', 'evidence', 'cleanup_pending'])
async def test_a_healthy_model_call_never_makes_the_engine_look_unavailable(make, state):
    """New files are accepted while another file is being read, up to the end of each call."""
    engine, peer = make()
    entered, release = asyncio.Event(), asyncio.Event()

    async def persist(oid, jid, patch):
        if patch.get('state') == state:
            entered.set()
            await release.wait()
        await peer.persist(oid, jid, patch)

    engine.bind(persist)
    # The cleanup budget also covers the time this test holds the call open.
    engine.cancel_seconds = 5
    task = asyncio.create_task(start(engine))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        observed = await engine.ready()
        assert observed['ready'] is True, observed.get('reason')
        release.set()
        assert (await task)['text'] == 'transcribed 42'
    finally:
        release.set()
        await engine.close()


async def test_serial_profile_still_admits_one_operation(make):
    engine, peer = make()
    entered, release = asyncio.Event(), asyncio.Event()

    async def persist(oid, jid, patch):
        if patch.get('state') == 'admitted':
            entered.set()
            await release.wait()
        await peer.persist(oid, jid, patch)

    engine.bind(persist)
    profile = default_profile()
    profile['limits']['modelConcurrency'] = 1
    try:
        first = asyncio.create_task(start(engine, profile, job='a'))
        await asyncio.wait_for(entered.wait(), .15)
        with pytest.raises(ServiceError):
            await start(engine, profile, job='b')
        release.set()
        assert (await first)['text'] == 'transcribed 42'
    finally:
        await engine.close()
