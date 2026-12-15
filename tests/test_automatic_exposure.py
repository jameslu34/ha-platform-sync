"""Exercise the event -> native flow -> pairing notice -> removal path."""
import asyncio
from types import ModuleType, SimpleNamespace
import sys

import simulate_adapter_acceptance as fixture

m = fixture.manager_module


async def check_automatic_side_entry():
    main = fixture.FakeEntry(
        'main', options={'mode': 'bridge', 'filter': {'include_entities': ['light.keep']}}
    )
    main.runtime_data.homekit.driver = SimpleNamespace(
        state=SimpleNamespace(paired_clients={'existing': True})
    )
    external = fixture.FakeEntry('outside', options={'mode': 'bridge', 'filter': {}})
    retired = fixture.FakeEntry(
        'retired', options={'mode': 'accessory', 'filter': {'include_entities': ['camera.new']}}
    )
    retired.disabled_by = 'user'
    retired.state = 'not_loaded'
    retired.runtime_data = None
    original = [main, external, retired]
    hass, profile, config = fixture.lifecycle_manager_fixture(homekit_entries=original.copy())
    hass.config.language = 'zh-Hant'
    entries = hass.config_entries
    selected = {'light.keep', 'camera.new'}
    actions, notices = [], {}
    native_const = ModuleType('homeassistant.components.homekit.const')
    native_const.DEFAULT_CONFIG_FLOW_PORT = 21063
    sys.modules[native_const.__name__] = native_const
    util = sys.modules['homeassistant.components.homekit.util']
    util.async_find_next_available_port = lambda hass, port: port + 1
    util.state_needs_accessory_mode = lambda s: s.entity_id.startswith('camera.')
    bus = sys.modules['homeassistant.components.persistent_notification']
    bus.async_create = lambda hass, msg, *, title, notification_id: notices.update({notification_id: msg})
    bus.async_dismiss = lambda hass, key: notices.pop(key, None)

    async def read(*args):
        return fixture.models.SourceSnapshot(frozenset(selected))

    async def provenance(*args):
        return frozenset()

    async def native_flow(domain, *, context, data):
        assert domain == 'homekit' and context == {'source': 'accessory'}
        assert data == {'entity_id': 'camera.new', 'port': 21064}
        entry = fixture.FakeEntry(
            'new', data={'name': 'Side', 'port': data['port']}, source='accessory',
            options={'homekit_mode': 'accessory', 'filter': {'include_entities': ['camera.new']}},
        )
        entry.runtime_data.homekit.driver = SimpleNamespace(state=SimpleNamespace(paired_clients={}))
        entries.homekit_entries.append(entry)
        actions.append('create')
        return {'type': 'create_entry', 'result': entry}

    async def remove(entry_id):
        assert entry_id == 'new'
        entries.homekit_entries.remove(entries.async_get_entry(entry_id))
        actions.append('remove')
        return {'require_restart': False}

    entries.flow = SimpleNamespace(async_init=native_flow)
    entries.async_remove = remove
    hass.async_create_task = lambda coro, **kw: asyncio.create_task(coro)
    profile.async_create_background_task = lambda hass, coro, *a, **kw: asyncio.create_task(coro)
    m.async_find_apple_tv_entities = provenance
    m.homekit_external_entities = fixture.targets.homekit_external_entities
    m.async_read_source = read
    m.INTERNAL_DEBOUNCE_SECONDS = 0
    manager = m.PlatformSyncManager(hass, config, profile)

    async def update():
        manager._handle_event(SimpleNamespace(event_type=m.EVENT_LOVELACE_UPDATED, data={}))
        await asyncio.wait_for(manager._debounce_task, 1)

    await update()
    assert actions == ['create'] and len(notices) == 1
    assert 'camera.new' in next(iter(notices.values()))
    assert set(manager.config.homekit_lifecycle_entry_ids) == {'new'}
    await update()
    assert actions == ['create']
    selected.remove('camera.new')
    await update()
    assert manager.state.status == 'pending_confirmation' and actions == ['create']
    selected.add('camera.new')
    await update()
    assert not manager.state.pending_homekit_prune
    selected.remove('camera.new')
    await update()
    manager._homekit_prune_first_seen -= 16  # advance the confirmation clock only
    manager._handle_homekit_prune_confirmation(None)
    await asyncio.wait_for(manager._debounce_task, 1)
    assert actions == ['create', 'remove'] and not notices
    assert entries.homekit_entries == original and not manager.config.homekit_lifecycle_entry_ids
    assert retired.disabled_by == 'user'
    assert external.options == {'mode': 'bridge', 'filter': {}}
    await update()
    assert actions == ['create', 'remove']
    print('PASS: event-driven creation, notice, cancellation, confirmed removal, idempotency')


async def check_three_platform_events():
    """Drive the real scheduler, extractor, rule engine and audit from a dashboard."""
    target = fixture.const.TargetPlatform
    config = fixture.transaction_config()
    config.source_kind = fixture.const.SourceKind.DASHBOARD
    config.source_pages = (('lovelace', 'default-view'),)
    config.locked_homekit_apple_tv_exclusion = True
    home, apple, arrival = ('input_boolean.' + x for x in ('google', 'apple', 'arrival'))
    helpers = {home, apple, arrival}
    wanted = {target.GOOGLE: {home, arrival}, target.HOMEKIT: {apple, arrival}, target.MATTER: set()}
    config.locked_rules = {
        p: fixture.models.PlatformRule(frozenset(wanted[p]), frozenset(helpers - wanted[p]))
        for p in target
    }
    config.locked_rules[target.HOMEKIT] = fixture.models.PlatformRule(
        frozenset(wanted[target.HOMEKIT]), frozenset({home, 'light.native'})
    )
    selected = ['light.keep', 'light.native', 'media_player.apple', *sorted(helpers)]
    actual = {p: frozenset({'light.keep'}) for p in target}
    writes, requests, handlers = [], [], {}
    during_read = None
    bus = fixture.TransactionBus()
    def listen(event, handler):
        handlers[event] = handler
        return lambda: handlers.pop(event, None)
    bus.async_listen = bus.async_listen_once = listen
    hass = SimpleNamespace(
        bus=bus, state=m.CoreState.starting, config=SimpleNamespace(language='en'),
        states={'light.keep': object()}, async_create_task=lambda coro, **kw: asyncio.create_task(coro)
    )

    async def read(*args):
        nonlocal during_read
        snapshot = fixture.sources_module.extract_dashboard_entities(
            {'views': [{'path': 'default-view', 'sections': [{'cards': [
                {'type': 'entities', 'entities': list(selected)}
            ]}]}]}, 'default-view'
        )
        if during_read is not None:
            callback, during_read = during_read, None
            await asyncio.sleep(0)
            callback()
        return snapshot

    async def read_target(hass, cfg, platform): return actual[platform]
    async def provenance(*args): return frozenset({'media_player.apple'})
    async def validate(*args, **kwargs): return {'loaded': True}
    async def prepare(*args): return object()
    async def apply(hass, cfg, plan, *args, **kwargs):
        actual[plan.platform] = plan.desired
        writes.append(plan.platform)
    async def rooms(*args): return ()
    async def snapshot(*args): return {'native_sync_payload_match': True}
    async def sync(*args):
        requests.append(1)
        return {'request_sync_accepted': True}

    m.async_read_source, m.async_read_target = read, read_target
    m.async_find_apple_tv_entities = provenance
    m.async_validate_target, m.async_prepare_target, m.async_apply_plan = validate, prepare, apply
    m.async_google_room_updates = rooms
    m._google_native_sync_payload_snapshot, m._request_google_sync = snapshot, sync
    m.homekit_external_entities = lambda *args: frozenset()
    manager = m.PlatformSyncManager(hass, config)
    await manager.async_start()
    manager.schedule('source_revision_audit')
    assert manager._debounce_task is None
    hass.state = m.CoreState.running
    handlers[m.EVENT_HOMEASSISTANT_STARTED](None)

    async def verify():
        await asyncio.wait_for(manager._debounce_task, 2)
        for p in target:
            expected = (set(selected) - helpers) | wanted[p]
            if p == target.HOMEKIT:
                expected -= {'light.native', 'media_player.apple'}
            assert actual[p] == expected
        assert manager.state.startup_scan_completed

    await verify()
    assert len(writes) == 3
    selected.append('light.added')
    for _ in range(4):
        handlers[m.EVENT_LOVELACE_UPDATED](SimpleNamespace(event_type=m.EVENT_LOVELACE_UPDATED, data={}))
    await verify()
    assert len(writes) == 6
    selected.remove('light.added')
    await manager._handle_source_audit(None)
    await verify()
    assert len(writes) == 9
    actual[target.MATTER] |= {'light.drift'}
    manager._handle_health_audit(None)
    await verify()
    assert len(writes) == 10 and writes[-1] == target.MATTER
    manager._handle_health_audit(None)
    await verify()
    assert len(writes) == 10 and not requests
    await manager.async_stop()
    print('PASS: startup, merged dashboard pushes, missed deletion, nine policy cells, drift repair')

    # Reload an enabled profile in a running Core. Save between the source
    # snapshot and the first target read, then verify the final device sets.
    def change_while_scanning():
        selected.append('light.late')
        for _ in range(100):
            handlers[m.EVENT_LOVELACE_UPDATED](
                SimpleNamespace(event_type=m.EVENT_LOVELACE_UPDATED, data={})
            )

    during_read = change_while_scanning
    await manager.async_start()
    await verify()
    assert len(requests) == 1
    assert len(writes) == 13 and set(writes[-3:]) == set(target)
    assert all('light.late' in actual[p] for p in target)
    # Repair simultaneous target-side additions and omissions without a push.
    for p in target:
        actual[p] = (actual[p] - {'light.keep'}) | {'light.unwanted'}
    manager._handle_health_audit(None)
    await verify()
    assert len(writes) == 16 and set(writes[-3:]) == set(target)
    assert await manager.async_stop()
    print('PASS: reload, in-flight dashboard save, simultaneous drift on all targets')


async def check_missing_media():
    target = fixture.targets
    util = sys.modules['homeassistant.components.homekit.util']
    util.get_media_player_features = lambda state: ['play_pause']
    util.state_needs_accessory_mode = lambda state: state.attributes.get('device_class') == 'tv'
    entity = 'media_player.desktop'
    expected = frozenset({entity})
    main = fixture.FakeEntry('main', options={'filter': {'include_entities': [entity]}})
    main.runtime_data.homekit.bridge = SimpleNamespace(accessories={})
    hass, profile, config = fixture.lifecycle_manager_fixture(homekit_entries=[main])
    player = SimpleNamespace(entity_id=entity, attributes={'device_class': 'speaker'})
    hass.states = {entity: player}
    attempts = set()
    calls = []
    async def reload(entry_id):
        calls.append(entry_id)
        return True
    hass.config_entries.async_reload = reload
    assert target.homekit_new_accessory_mode_entities(hass, config, expected) == set()
    # Native validation rejects the whole player when a requested feature
    # is unsupported. Repeated bridge reloads cannot repair this configuration.
    player_options = {'feature_list': {'on_off': {}, 'play_pause': {}}}
    main.options['entity_config'] = {entity: player_options}
    assert not await target.async_refresh_missing_media(hass, config, expected, attempts)
    assert not calls and not attempts and 'on_off' in player_options['feature_list']
    util.get_media_player_features = lambda state: ['play_pause', 'on_off']
    assert await target.async_refresh_missing_media(hass, config, expected, attempts)
    assert not await target.async_refresh_missing_media(hass, config, expected, attempts)
    assert calls == ['main']
    main.runtime_data.homekit.bridge.accessories[9] = player
    result = await target.async_validate_target(hass, config, fixture.const.TargetPlatform.HOMEKIT, expected)
    assert result['published_media_players'] == [entity] and not result['missing_accessories']
    player.attributes['device_class'] = 'tv'
    assert target.homekit_new_accessory_mode_entities(hass, config, expected) == expected
    print('PASS: missing player refresh once, published accessory readback, speaker -> dedicated TV')


if __name__ == '__main__':
    asyncio.run(check_automatic_side_entry())
    asyncio.run(check_three_platform_events())
    asyncio.run(check_missing_media())
