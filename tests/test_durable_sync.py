"""Regression checks for healthy-device progress and deferred-state recovery."""
import asyncio
from types import SimpleNamespace
import simulate_adapter_acceptance as fixture

m, models, const = fixture.manager_module, fixture.models, fixture.const

async def check_progress_and_recovery():
    source = models.SourceSnapshot(frozenset({'binary_sensor.missing', 'binary_sensor.rain'}))
    actual = {p: frozenset({'binary_sensor.missing'}) for p in const.TargetPlatform}
    deferred = frozenset({'binary_sensor.missing'})
    sync_requests = 0
    writes = []
    async def read_source(*args): return source
    async def apple_tv(*args): return frozenset()
    async def read_target(hass, config, platform): return actual[platform]
    async def validate(*args, **kwargs): return {'loaded': True}
    async def prepare(hass, config, platform): return SimpleNamespace(platform=platform)
    async def apply(hass, config, plan, rooms, **kwargs):
        actual[plan.platform] = plan.desired
        writes.append(plan)
    async def room_updates(*args): return ()
    async def payload(*args): return {'native_sync_payload_match': True}
    async def request(*args):
        nonlocal sync_requests
        sync_requests += 1
        return {'request_sync_accepted': True}
    m.async_read_source, m.async_read_target = read_source, read_target
    m.async_find_apple_tv_entities = apple_tv
    m.async_validate_target, m.async_prepare_target, m.async_apply_plan = validate, prepare, apply
    m.async_google_room_updates = room_updates
    m._google_native_sync_payload_snapshot, m._request_google_sync = payload, request
    m.google_deferred_state_entities = lambda hass, expected: deferred & expected
    manager = m.PlatformSyncManager(SimpleNamespace(bus=fixture.TransactionBus()), fixture.transaction_config())
    result = await manager.async_reconcile('startup_scan', True)
    assert result['status'] == 'synced_pending_entities'
    assert all(actual[p] == source.entities for p in const.TargetPlatform)
    assert all(not plan.removed for plan in writes)
    assert result['plans']['google']['deferred_missing_state'] == ['binary_sensor.missing']
    # A missing discovery event is repaired by the existing health timer.
    deferred = frozenset()
    # An intervening UI preview must not acknowledge recovery on Google's behalf.
    preview = await manager.async_reconcile('service_preview', False)
    assert preview['plans']['google']['deferred_missing_state'] == []
    assert sync_requests == 0 and len(writes) == 3
    recovered = await manager.async_reconcile('target_health_audit', True)
    assert recovered['status'] == 'synced' and sync_requests == 1
    assert len(writes) == 3
    assert manager.state.plans['google']['deferred_missing_state'] == []
    await manager.async_reconcile('target_health_audit', True)
    assert sync_requests == 1 and len(writes) == 3
    deferred = frozenset({'binary_sensor.missing'})
    await manager.async_reconcile('service_preview', False)
    pending = await manager.async_reconcile('target_health_audit', True)
    assert pending['status'] == 'synced_pending_entities'
    assert sync_requests == 2 and len(writes) == 3
    await manager.async_reconcile('target_health_audit', True)
    assert sync_requests == 2 and len(writes) == 3

def check_discovery_trigger():
    manager = m.PlatformSyncManager(SimpleNamespace(), fixture.transaction_config())
    manager._registry_watch_entity_ids = frozenset({'binary_sensor.rain'})
    reasons = []
    manager.schedule = reasons.append
    def emit(eid, old, new):
        manager._handle_state_availability(SimpleNamespace(data={'entity_id': eid, 'old_state': old, 'new_state': new}))
    off = SimpleNamespace(attributes={'device_class': 'moisture'}, state='off')
    on = SimpleNamespace(attributes={'device_class': 'moisture'}, state='on')
    emit('binary_sensor.rain', off, on)
    emit('binary_sensor.unrelated', None, on)
    assert reasons == []
    emit('binary_sensor.rain', None, off)
    emit('binary_sensor.rain', off, None)
    emit('binary_sensor.rain', off, SimpleNamespace(attributes={'device_class': 'smoke'}))
    assert reasons == ['entity_availability_changed'] * 3
    emit('binary_sensor.rain', SimpleNamespace(attributes=off.attributes, state='unknown'), off)
    assert reasons == ['entity_availability_changed'] * 4
    manager._registry_watch_entity_ids = frozenset({'climate.restored'})
    emit('climate.restored', SimpleNamespace(attributes={'restored': True}, state='unavailable'),
         SimpleNamespace(attributes={'temperature_unit': '°C'}, state='unavailable'))
    assert reasons == ['entity_availability_changed'] * 5
    # Include overrides must remain watched even when absent from the canvas.
    config = fixture.transaction_config()
    config.user_rules = {p: models.PlatformRule(include=frozenset({'binary_sensor.override'})) for p in const.TargetPlatform}
    manager.config = config
    manager._refresh_registry_watch_scope(frozenset({'binary_sensor.rain'}))
    assert 'binary_sensor.override' in manager._registry_watch_entity_ids

def check_external_homekit_scope():
    external = fixture.FakeEntry('external', options={'filter': {'include_entities': ['camera.external']}})
    hass = fixture.FakeHass([external])
    cfg = SimpleNamespace(homekit_managed_entry_ids=())
    desired = frozenset({'camera.external', 'binary_sensor.rain'})
    assert fixture.targets.homekit_external_entities(hass, cfg, desired) == frozenset({'camera.external'})
    assert cfg.homekit_managed_entry_ids == () and not hass.config_entries.updated
    external.runtime_data.homekit.status = 0
    try:
        fixture.targets.homekit_external_entities(hass, cfg, desired)
    except fixture.targets.HomeKitRuntimeUnavailableError:
        pass
    else:
        raise AssertionError('Stopped external entries must remain unverified')

async def check_matter_entity_selection():
    from homeassistant.helpers import entity_registry as er
    targets = fixture.targets
    desired = frozenset({'binary_sensor.rain', 'light.individual', 'switch.disabled'})
    registry = SimpleNamespace(entities={
        'binary_sensor.rain': SimpleNamespace(device_id='aqara', disabled_by=None),
        'light.individual': SimpleNamespace(device_id=None, disabled_by=None),
        'switch.disabled': SimpleNamespace(device_id='disabled', disabled_by='user'),
    })
    old_get = er.async_get
    er.async_get = lambda hass: registry
    try:
        assert targets.matter_device_bound_entities(SimpleNamespace(), desired) == frozenset({'binary_sensor.rain'})
        assert targets._supports_matter_splits({'version': '1.6.1'})
        assert not targets._supports_matter_splits({'version': '1.7.1', 'splitEntities': ['stale']})
        registry.entities['vacuum.bot'] = SimpleNamespace(id='server-1', device_id='vac', disabled_by=None)
        registry.entities['light.individual'].id = 'light-1'
        snapshot = SimpleNamespace(plugin={'version': '1.6.1'}, plugin_config={'enableServerRvc': True}, devices=[
            {'serial': 'server-1'}, {'serial': 'light-1'}
        ])
        base = frozenset({'light.individual'})
        selected = base | {'vacuum.bot'}
        audit = targets._matter_endpoint_audit(None, snapshot, selected)
        assert audit['matched_entity_endpoints'] == 2 and not audit['pending_endpoint_entities']
        assert targets._matter_endpoint_audit(None, snapshot, base)['unmatched_endpoints'] == 1
        snapshot.devices.pop(0)
        assert targets._matter_endpoint_audit(None, snapshot, base)['unmatched_endpoints'] == 0
        assert targets._matter_endpoint_audit(None, snapshot, selected)['pending_endpoint_entities'] == ['vacuum.bot']
        row = {'plugin': targets.MATTER_PLUGIN, 'number': 45, 'serialNumber': 'light-1', 'uniqueId': 'device-one'}
        snapshot.devices = [row]
        plugin = {'registeredDevices': 1}
        assert targets._matter_loaded_device_count(plugin, [row], base) == 1
        assert targets._matter_endpoint_audit(None, snapshot, base)['matched_entity_endpoints'] == 1
        for invalid in (dict(plugin='other'), dict(number=True), dict(serialNumber=''), dict(endpoint=7)):
            assert targets._matter_loaded_device_count(plugin, [row | invalid], base) is None
        for field in row:
            assert targets._matter_loaded_device_count(plugin, [{k:v for k,v in row.items() if k != field}], base) is None
    finally:
        er.async_get = old_get
    valid = {'whiteList': sorted(desired), 'splitEntities': ['binary_sensor.rain']}
    targets._require_empty_matter_filters(valid)
    for invalid in [['light.outside'], ['binary_sensor.rain', 'binary_sensor.rain'], 'binary_sensor.rain']:
        try:
            targets._require_empty_matter_filters({**valid, 'splitEntities': invalid})
        except RuntimeError:
            pass
        else:
            raise AssertionError('Split selection must not broaden or hide invalid rows')
    calls = 0
    old_request, old_sleep = targets._matter_request, targets.asyncio.sleep
    async def request(*args):
        nonlocal calls
        calls += 1
        return [{'name': targets.MATTER_PLUGIN, 'configJson': {**valid, 'splitEntities': [] if calls == 1 else ['binary_sensor.rain']}}]
    async def no_sleep(*args): pass
    targets._matter_request, targets.asyncio.sleep = request, no_sleep
    try:
        await targets._wait_matter_config_persisted(SimpleNamespace(), desired, timeout=1, expected_split=frozenset({'binary_sensor.rain'}))
        assert calls == 2, 'Saving the whitelist alone must not satisfy split readback'
    finally:
        targets._matter_request, targets.asyncio.sleep = old_request, old_sleep

async def check_matter_mapping_drift():
    selected = frozenset({'binary_sensor.rain'})
    split_missing = True
    writes = []
    async def source(*args): return models.SourceSnapshot(selected)
    async def current(*args): return selected
    async def validate(hass, config, platform, expected, **kwargs):
        if platform is const.TargetPlatform.MATTER:
            return {'loaded': True, 'entity_split_match': not split_missing, 'entity_split_updates': ['binary_sensor.rain'] if split_missing else []}
        return {'loaded': True}
    async def apply(hass, config, plan, *args, **kwargs):
        nonlocal split_missing
        writes.append(plan)
        split_missing = False
    m.async_read_source, m.async_read_target = source, current
    m.async_validate_target, m.async_apply_plan = validate, apply
    m.google_deferred_state_entities = lambda *args: frozenset()
    manager = m.PlatformSyncManager(SimpleNamespace(bus=fixture.TransactionBus()), fixture.transaction_config())
    result = await manager.async_reconcile('target_health_audit', True)
    assert result['status'] == 'synced' and len(writes) == 1
    assert writes[0].platform is const.TargetPlatform.MATTER and not writes[0].added and not writes[0].removed
    assert writes[0].metadata_updates == ('binary_sensor.rain',)
    await manager.async_reconcile('target_health_audit', True)
    assert len(writes) == 1, 'Stable mapping must remain idempotent'

async def check_homekit_conflict_is_pending():
    all_entities = frozenset({'binary_sensor.rain', 'media_player.new'})
    async def source(*args): return models.SourceSnapshot(all_entities)
    async def current(hass, config, platform):
        return all_entities - {'media_player.new'} if platform is const.TargetPlatform.HOMEKIT else all_entities
    async def validate(*args, **kwargs): return {'loaded': True}
    async def conflict(*args, **kwargs): raise m.HomeKitExposureConflictError('pre-existing broad bridge')
    m.async_read_source, m.async_read_target = source, current
    m.async_validate_target = validate
    old_classifier, old_create = m.homekit_new_accessory_mode_entities, m.async_create_homekit_accessory
    m.homekit_new_accessory_mode_entities = lambda *args: frozenset({'media_player.new'})
    m.async_create_homekit_accessory = conflict
    hass = SimpleNamespace(config=SimpleNamespace(language='zh-Hant'), bus=fixture.TransactionBus(), states=SimpleNamespace(get=lambda eid: SimpleNamespace(attributes={'friendly_name': eid})))
    manager = m.PlatformSyncManager(hass, fixture.transaction_config())
    try:
        result = await manager.async_reconcile('lovelace_updated', True)
        assert result['status'] == 'synced_manual_pairing_required'
        assert manager.state.error is None and manager.state.source_fingerprint is not None
        assert any(r['entity_id'] == 'media_player.new' for r in result['manual_pairing'])
        assert result['plans']['homekit']['deferred_accessory_mode'] == ['media_player.new']
    finally:
        m.homekit_new_accessory_mode_entities, m.async_create_homekit_accessory = old_classifier, old_create

async def check_split_restarts_process_once():
    t = fixture.targets
    selected = frozenset({'binary_sensor.rain'})
    pc = {'whiteList': sorted(selected), 'splitEntities': []}
    generation = {'matterbridgeInformation': {'startupAt': 100, 'runningTimes': 1}}
    snapshot = t.MatterRuntimeSnapshot(generation, {}, pc, [], selected)
    calls = []
    async def request(config, command, *args):
        if command == 'plugins': return [{'name': t.MATTER_PLUGIN, 'configJson': pc}]
        if command == 'settings': return generation
        raise AssertionError(command)
    async def read(*args): return snapshot
    async def persist(config, updated):
        assert updated['whiteList'] == ['binary_sensor.rain'] and updated['splitEntities'] == ['binary_sensor.rain']
        calls.append('persist')
    async def fire(config, command, *args):
        assert command == 'restart'; calls.append(command)
    async def wait(config, expected, **kwargs):
        assert kwargs['after_generation'].startup_at == 100
        calls.append('generation_readback')
    names = ['_matter_request', '_read_matter_runtime_snapshot', '_persist_matter_config', '_matter_fire_and_forget', '_wait_matter_runtime']
    originals = {name: getattr(t, name) for name in names}
    for name, value in zip(names, [request, read, persist, fire, wait]): setattr(t, name, value)
    try:
        result = await t._apply_matter(SimpleNamespace(), selected, split_entities=selected, before_matter_process_restart=lambda: True)
        assert result is True and calls == ['persist', 'restart', 'generation_readback']
    finally:
        for name, value in originals.items(): setattr(t, name, value)

async def check_v161_reconnect():
    """No plugin-only restart on the version that keeps its socket bound."""
    from unittest.mock import AsyncMock, patch
    t = fixture.targets
    snap = fixture.matter_snapshot(plugin_updates={'version': '1.6.1', 'restartRequired': True})
    commands = []
    async def restart(config, command, payload):
        commands.append(command)
    async def ready(config, expected, after_generation):
        assert after_generation == t.MatterProcessGeneration(1000, 4)
        return {'process_generation_verified': True}
    with patch.object(t, '_read_matter_runtime_snapshot', AsyncMock(return_value=snap)), \
            patch.object(t, '_matter_create_backup_ready', AsyncMock()) as backup, \
            patch.object(t, '_matter_request', AsyncMock(side_effect=AssertionError('plugin reload'))), \
            patch.object(t, '_matter_fire_and_forget', restart), \
            patch.object(t, '_wait_matter_runtime', ready):
        def reserve():
            assert backup.await_count == 1
            return True
        result = await t.async_recover_matter_runtime(None, snap.allowlist, before_matter_process_restart=reserve)
        assert result['process_generation_verified'] and commands == ['restart']
        try:
            await t.async_recover_matter_runtime(None, snap.allowlist, before_matter_process_restart=lambda: False)
        except RuntimeError as error:
            assert 'blocked' in str(error)
        else:
            raise AssertionError('Recovery requires a reservation')
        assert commands == ['restart']
    print('PASS: 1.6.1 backup, one guarded process restart, generation readback, denied retry')


async def check_restored_matter_discovery():
    from unittest.mock import AsyncMock, patch
    from homeassistant.helpers import entity_registry as er
    t = fixture.targets
    snapshot = fixture.matter_snapshot(
        plugin_updates={'version': '1.6.1'},
        config_updates={'whiteList': ['light.one', 'light.two'], 'splitEntities': ['light.two']},
    )
    registry = SimpleNamespace(entities={
        'light.one': SimpleNamespace(id='serial-one', device_id=None, disabled_by=None),
        'light.two': SimpleNamespace(id='serial-two', device_id='two', disabled_by=None),
    })
    states = {'light.two': SimpleNamespace(state='unavailable', attributes={'restored': True})}
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    manager = m.PlatformSyncManager(hass, fixture.transaction_config())
    pending = {'process_restart_for_updates': True, 'pending_endpoint_entities': ['light.two']}
    async def check():
        return await manager._rediscover_recovered_matter(pending, snapshot.allowlist, refreshed=False)
    with patch.object(er, 'async_get', return_value=registry), \
            patch.object(t, '_read_matter_runtime_snapshot', AsyncMock(return_value=snapshot)), \
            patch.object(t, '_matter_create_backup_ready', AsyncMock()) as backup, \
            patch.object(t, '_matter_fire_and_forget', AsyncMock()) as fire, \
            patch.object(t, '_wait_matter_runtime', AsyncMock()) as wait, \
            patch.object(m, 'async_validate_target', AsyncMock(return_value={'matched_entity_endpoints': 2})):
        assert await check() == pending and not fire.await_count
        states['light.two'] = SimpleNamespace(state='off', attributes={})
        manager._matter_recovery_guard.last_attempt = asyncio.get_running_loop().time()
        assert await check() == pending and not backup.await_count
        manager._matter_recovery_guard.last_attempt = None
        pending['rediscovery_blocked_entities'] = ['light.two']
        assert await check() == pending and not backup.await_count
        pending['rediscovery_blocked_entities'] = []
        assert (await check())['matched_entity_endpoints'] == 2
        assert fire.await_count == backup.await_count == wait.await_count == 1
        assert wait.await_args.kwargs['after_generation'] == t.MatterProcessGeneration(1000, 4)
        manager._matter_recovery_guard.last_attempt = None
        states['light.two'] = None
        await check()
        states['light.two'] = SimpleNamespace(state='on', attributes={})
        await check()
        assert fire.await_count == 1, 'No repeated restarts on an unsupported device'
        snapshot.devices[0]['serial'] = 'serial-two'
        await t.async_rediscover_matter(hass, None, snapshot.allowlist, frozenset({'light.two'}), lambda: True)
        assert fire.await_count == backup.await_count == 1, 'No restart for already present endpoint'
    print('PASS: restored endpoint recovery, cooldown, backup, fresh identity check, no repeated restart')


if __name__ == '__main__':
    check_discovery_trigger()
    check_external_homekit_scope()
    asyncio.run(check_progress_and_recovery())
    asyncio.run(check_matter_entity_selection())
    asyncio.run(check_matter_mapping_drift())
    asyncio.run(check_homekit_conflict_is_pending())
    asyncio.run(check_split_restarts_process_once())
    asyncio.run(check_v161_reconnect())
    asyncio.run(check_restored_matter_discovery())
    print('PASS: durable sync, missed-event recovery, idempotency, discovery filtering, exact Matter splits, split readback, and unchanged-source drift repair')
