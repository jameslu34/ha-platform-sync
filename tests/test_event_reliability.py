"""Exercise the scheduler under load, without external devices or services."""
import asyncio
from types import SimpleNamespace

import simulate_adapter_acceptance as fixture

m = fixture.manager_module


async def test_window_and_startup():
    config = fixture.transaction_config()
    hass = SimpleNamespace(async_create_task=lambda coro, **kw: asyncio.create_task(coro))
    manager = m.PlatformSyncManager(hass, config)
    reads = []
    source = {'light.before'}

    async def scan(reason, **kwargs):
        reads.append((reason, source.copy()))
        if len(reads) == 1:
            source.add('light.after')
            manager.schedule(m.EVENT_LOVELACE_UPDATED)
            manager.schedule('source_poll')
            await asyncio.sleep(0)
        return {'status': 'synced'}

    manager.async_reconcile = scan
    manager.schedule('startup_scan')
    await asyncio.wait_for(manager._debounce_task, 1)
    assert len(reads) == 2 and reads[-1][1] == source, reads
    assert manager.state.startup_scan_completed
    manager.schedule('source_poll')
    worker = manager._debounce_task
    for _ in range(1000):
        manager.schedule('entity_availability_changed')
    manager.schedule('homeassistant_reload_all')
    manager.schedule('target_health_audit')
    assert manager._debounce_task is worker
    await asyncio.wait_for(worker, 1)
    assert len(reads) == 3 and reads[-1][0] == 'homeassistant_reload_all'
    assert await manager.async_stop()
    manager.schedule('startup_scan')
    assert manager._debounce_task is None
    print('PASS: bounded 1000-event burst, refresh priority, in-flight startup, stop')


async def test_google_refresh():
    entity = 'light.example'
    ids = frozenset({entity})
    states = {entity: SimpleNamespace(state='on', attributes={'friendly_name': 'Desk'})}
    hass = SimpleNamespace(
        bus=fixture.TransactionBus(), states=states,
        async_create_task=lambda coro, **kw: asyncio.create_task(coro),
    )
    failed = False
    revision = 'a'
    requests = []

    async def source(*args):
        if failed:
            raise RuntimeError('simulated source outage')
        return fixture.models.SourceSnapshot(ids, {}, revision)

    async def existing(*args): return ids
    async def empty(*args): return frozenset()
    async def validate(*args, **kw): return {'loaded': True}
    async def payload(*args): return {'native_sync_payload_match': True}
    async def request(*args):
        requests.append(revision)
        return {'request_sync_accepted': True}

    m.async_read_source, m.async_read_target = source, existing
    m.async_find_apple_tv_entities = m.async_google_room_updates = empty
    m.async_validate_target = validate
    m._google_native_sync_payload_snapshot, m._request_google_sync = payload, request
    config = fixture.transaction_config()
    manager = m.PlatformSyncManager(hass, config)
    await manager.async_reconcile('startup_scan', True)
    for _ in range(44):
        await manager.async_reconcile('entity_availability_changed', True)
    assert requests == ['a']
    states[entity].attributes['friendly_name'] = 'Lamp'
    await manager.async_reconcile('service_preview', False)
    assert requests == ['a']
    await manager.async_reconcile('target_health_audit', True)
    assert requests == ['a', 'a']
    failed = True
    manager.schedule('homeassistant_reload_all')
    await asyncio.sleep(0)
    while not manager._retry_backoff_active:
        await asyncio.sleep(0)
    failed = False
    worker = manager._debounce_task
    manager.schedule('source_poll')
    assert manager._debounce_task is worker
    await asyncio.wait_for(worker, 1)
    assert requests == ['a'] * 3
    await manager.async_reconcile('startup_scan', True)
    await manager.async_reconcile('service_sync_now', True)
    revision = 'b'
    await manager.async_reconcile('source_revision_audit', True)
    revision = 'a'
    await manager.async_reconcile('source_revision_audit', True)
    assert requests == ['a'] * 5 + ['b', 'a']
    print('PASS: 44 unchanged recoveries, metadata audit, failed reload, retry, boot, manual, revert')


def test_watch():
    select = fixture.sources_module.extract_dashboard_entities
    view = {'path': 'active', 'cards': [{'entity': 'light.old'}]}
    other = {'path': 'other', 'cards': []}
    config = {'views': [view, other]}
    initial = select(config, 'active').fingerprint
    other['title'] = 'Other'
    assert initial == select(config, 'active').fingerprint
    view['cards'][0]['name'] = 'Changed'
    assert initial != select(config, 'active').fingerprint
    manager = m.PlatformSyncManager(SimpleNamespace(), fixture.transaction_config())
    manager._registry_watch_entity_ids = frozenset({'light.old'})
    reasons = []
    manager.schedule = reasons.append
    for patch in ({'old_entity_id': 'light.old'}, {'changes': {'entity_id': 'light.old'}}, {}):
        manager._handle_event(SimpleNamespace(
            event_type=m.er.EVENT_ENTITY_REGISTRY_UPDATED,
            data={'entity_id': 'light.new', **patch},
        ))
    assert len(reasons) == 2
    print('PASS: selected view content, unrelated view, watched entity rename')


async def test_late_homekit_start():
    entry = fixture.FakeEntry('main')
    hass = fixture.FakeHass([entry])
    starts = []
    runtime = entry.runtime_data.homekit

    async def reload(entry_id):
        starts.append(entry_id)
        runtime.status = 0
        if len(starts) == 1:
            asyncio.get_running_loop().call_soon(setattr, runtime, 'status', 1)
        return True

    hass.config_entries.async_reload = reload
    target = fixture.targets
    async def refresh():
        await target._reload_homekit_entries(
            hass, [entry], {'main': entry.runtime_data}, force_reload=True
        )

    await asyncio.wait_for(refresh(), 2)
    assert starts == ['main'] and runtime.status == 1
    previous = target.HOMEKIT_RELOAD_TIMEOUT
    target.HOMEKIT_RELOAD_TIMEOUT = 0.03
    try:
        await refresh()
    except RuntimeError as exc:
        assert 'timed out' in str(exc)
    else:
        raise AssertionError('A stopped bridge must never pass the reload check')
    finally:
        target.HOMEKIT_RELOAD_TIMEOUT = previous
    assert starts == ['main', 'main']
    print('PASS: late HomeKit listener, single reload, timeout for a stopped runtime')


def test_matter_split_limits():
    sensor = 'sensor.indoor'
    binary = 'binary_sensor.indoor'
    snapshot = fixture.matter_snapshot(
        plugin_updates={'version': '1.6.1'},
        config_updates={'splitEntities': [sensor, binary], 'splitNameStrategy': 'Friendly name'},
    )
    attrs = {'friendly_name': '室' * 11}
    item = SimpleNamespace(attributes=attrs)
    hass = SimpleNamespace(states={sensor: item, binary: item})
    blocked = fixture.targets._matter_split_blocked
    assert blocked(hass, snapshot, sensor, None)
    attrs['friendly_name'] = 'A' * 33
    assert not blocked(hass, snapshot, sensor, None)
    attrs['friendly_name'] = '室' * 10 + '01'
    assert not blocked(hass, snapshot, sensor, None)
    attrs['device_class'] = 'problem'
    assert blocked(hass, snapshot, binary, None)
    snapshot.plugin['version'] = '1.7.1'
    assert not blocked(hass, snapshot, binary, None)
    print('PASS: Matter split label byte boundary, unsupported type and version guard')


async def main():
    m.INTERNAL_DEBOUNCE_SECONDS = 0
    m.INTERNAL_RETRY_DELAYS_SECONDS = (0.01,)
    await test_window_and_startup()
    test_watch()
    test_matter_split_limits()
    await test_late_homekit_start()
    await asyncio.wait_for(test_google_refresh(), 3)


if __name__ == '__main__':
    asyncio.run(main())
