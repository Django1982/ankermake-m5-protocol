"""HA print_status while the printer heats outside an active job (issue #146)."""
import tests.test_mqttqueue_service as base
from web.service.mqtt import PrintState


def _fresh():
    base.ha_updates, base.history_calls, base.timelapse_calls, base.events = [], [], [], []
    return base._queue()


def _statuses():
    return [u["print_status"] for u in base.ha_updates if "print_status" in u]


def _temps(queue, nozzle_target, bed_target, nozzle=2100, bed=2100):
    queue._forward_to_ha({"commandType": 1003, "currentTemp": nozzle, "targetTemp": nozzle_target})
    queue._forward_to_ha({"commandType": 1004, "currentTemp": bed, "targetTemp": bed_target})


def test_targets_above_zero_while_idle_publish_heating_once():
    queue = _fresh()
    _temps(queue, 15000, 4000)
    _temps(queue, 15000, 4000, nozzle=8000, bed=3000)  # repeated reports
    assert _statuses() == ["heating"]


def test_heating_replaces_previous_job_complete_or_failed():
    for previous in ("complete", "failed"):
        queue = _fresh()
        queue._ha_update(print_status=previous)
        _temps(queue, 0, 0)
        _temps(queue, 15000, 8000)
        assert _statuses() == [previous, "heating"]


def test_targets_back_to_zero_return_heating_to_idle():
    queue = _fresh()
    _temps(queue, 15000, 4000)
    _temps(queue, 0, 4000)  # bed still on: stays heating
    _temps(queue, 0, 0)
    assert _statuses() == ["heating", "idle"]


def test_targets_dropping_after_a_finished_job_keep_complete():
    queue = _fresh()
    queue._state = PrintState.PRINTING
    _temps(queue, 21000, 6000)
    queue._ha_update(print_status="complete")
    queue._state = PrintState.IDLE
    _temps(queue, 0, 0)
    assert _statuses() == ["complete"]


def test_no_heating_while_a_job_is_active():
    for state in (PrintState.PRE_PRINT, PrintState.PRINTING, PrintState.PAUSED):
        queue = _fresh()
        queue._state = state
        _temps(queue, 21000, 6000)
        assert _statuses() == [], state


def test_steady_targets_do_not_overwrite_a_new_status():
    # A failure published while the targets are still up must not be replaced.
    queue = _fresh()
    _temps(queue, 21000, 6000)
    queue._ha_update(print_status="failed")
    _temps(queue, 21000, 6000)
    assert _statuses() == ["heating", "failed"]


def test_ha_disabled_publishes_nothing():
    queue = _fresh()
    queue._ha.enabled = False
    _temps(queue, 15000, 4000)
    assert base.ha_updates == []
