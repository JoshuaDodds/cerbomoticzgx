from pathlib import Path


def test_startup_clears_retained_shutdown_flag_after_detecting_restart():
    text = Path("main.py").read_text()

    detect = 'retrieve_message("Cerbomoticzgx/system/shutdown")'
    manual = 'Cerbomoticzgx/system/manual_restart", message="True", retain=True'
    clear = 'Cerbomoticzgx/system/shutdown", message="False", retain=True'

    assert detect in text
    assert manual in text
    assert clear in text
    assert text.index(detect) < text.index(manual) < text.index(clear)


def test_ev_controller_is_backgrounded_and_telemetry_starts_first():
    text = Path("main.py").read_text()

    assert 'name="ev-charge-controller"' in text
    assert 'name="tesla-telemetry-bridge"' in text
    assert "daemon=True" in text
    assert "thread.start()" in text
    telemetry = text.index("_start_tesla_telemetry_bridge()", text.index("def main():"))
    services = text.index("sync_tasks_start()", text.index("def main():"))
    assert telemetry < services


def test_shutdown_flushes_and_stops_tesla_telemetry_bridge():
    text = Path("main.py").read_text()
    shutdown = text[text.index("def shutdown():"):text.index("def init():")]

    assert "_TESLA_TELEMETRY_BRIDGE.stop()" in shutdown
    assert shutdown.index("_TESLA_TELEMETRY_BRIDGE.stop()") < shutdown.index("mqtt_stop()")


def test_control_restoration_precedes_workers_and_uses_canonical_topics():
    import ast
    from types import SimpleNamespace
    helper_tree = ast.parse(Path('lib/helpers/startup_helpers.py').read_text())
    helper = next(n for n in helper_tree.body if isinstance(n, ast.FunctionDef)
                  and n.name == 'restore_and_publish')
    state = {}
    retained = {
        'Cerbomoticzgx/system/grid_charging_enabled': True,
        'Tesla/vehicle0/control/charge_requested': True,
        'Cerbomoticzgx/GlobalState/vehicle_stop_requested': False,
    }
    reads, writes = [], []
    def read(topic):
        reads.append(topic)
        return retained.get(topic)
    ns = {'retrieve_message': read,
          'STATE': SimpleNamespace(has=lambda k: k in state, get=state.get,
                                   set=lambda k,v: state.update({k:v})),
          'retrieve_setting': lambda k: None,
          'publish_message': lambda **kw: writes.append(kw),
          'logging': SimpleNamespace(info=lambda *a: None)}
    exec(compile(ast.Module(body=[helper], type_ignores=[]), '<restore>', 'exec'), ns)
    tree = ast.parse(Path('main.py').read_text())
    restore = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                   and n.name == '_restore_control_state')
    exec(compile(ast.Module(body=[restore], type_ignores=[]), '<startup>', 'exec'), ns)
    ns['_restore_control_state']()
    assert state['grid_charging_enabled'] is True
    assert state['ev_charge_requested'] is True
    assert state['vehicle_stop_requested'] is False
    assert 'grid_charging_enabled' not in reads
    assert any(w['topic'] == 'Tesla/vehicle0/control/charge_requested'
               and w['message'] is True for w in writes)
    # Explicit False/zero must outrank a conflicting live/config fallback.
    retained['Cerbomoticzgx/system/grid_charging_enabled'] = False
    ns['retrieve_setting'] = lambda k: True
    ns['restore_and_publish']('grid_charging_enabled', default=True)
    assert state['grid_charging_enabled'] is False
    retained['Cerbomoticzgx/system/ac_power_setpoint'] = 0
    ns['restore_and_publish']('ac_power_setpoint', default=500)
    assert state['ac_power_setpoint'] == 0
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main')
    calls = [n for n in ast.walk(main) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Name)]
    lines = {n.func.id: n.lineno for n in calls}
    assert lines['_restore_control_state'] < lines['sync_tasks_start']
