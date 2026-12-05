"""Routes of src/serena/agent.py that no other test reaches, each driven on a stand-in for the agent's state."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from serena.agent import DashboardManager, SerenaAgent
from solidlsp.util.serial_executor import SerialExecutor


def test_a_pin_outside_any_session_holds_the_legacy_slots_project() -> None:
    project = object()
    agent = SimpleNamespace(_legacy_active_project=project, _projects_held_by_calls={}, _hold_for_call=MagicMock())
    hold = SerenaAgent._pin(agent, None, MagicMock())
    assert hold.project is project
    agent._hold_for_call.assert_called_once_with(project, hold)


def test_a_pin_in_a_session_holds_the_sessions_project() -> None:
    project = object()
    agent = SimpleNamespace(
        _active_projects_by_session={"s": project}, _legacy_active_project=None, _projects_held_by_calls={}, _hold_for_call=MagicMock()
    )
    hold = SerenaAgent._pin(agent, "s", MagicMock())
    assert hold.project is project and agent._projects_held_by_calls[id(hold)] is hold


def test_every_held_instance_of_one_root_is_held_once_each() -> None:
    # a project.yml reload leaves a session on the instance it replaced while another session holds its replacement
    replaced, replacement = SimpleNamespace(project_root="/r"), SimpleNamespace(project_root="/r")
    agent = SimpleNamespace(
        _active_projects_by_session={"a": replaced, "b": replacement, "c": replacement}, _legacy_active_project=replaced
    )
    held = SerenaAgent._held_projects(agent)
    assert len(held) == 2 and replaced in held and replacement in held


def test_ending_the_owner_of_a_session_without_one_retires_nothing() -> None:
    agent = SimpleNamespace(_session_owners={})
    SerenaAgent._end_session_owner(agent, "gone")
    assert agent._session_owners == {}


def test_a_session_end_off_its_owner_thread_ends_nothing() -> None:
    owner = MagicMock()
    owner.is_owner_thread.return_value = False
    agent = SimpleNamespace(_session_owners={"s": owner}, _drop_session_holders=MagicMock())
    SerenaAgent._end_session(agent, "s")
    agent._drop_session_holders.assert_not_called()


def test_a_task_executor_asked_for_off_the_sessions_owner_raises_ended() -> None:
    agent = SimpleNamespace(_session_owners={})
    with pytest.raises(SerialExecutor.Ended):
        SerenaAgent._task_executor_of_session(agent, "evicted")


def test_a_failed_stop_of_a_released_project_is_logged_and_marked_stopped() -> None:
    project = MagicMock(project_name="p")
    SerenaAgent._released_project_stopped(project, RuntimeError("stop failed"))
    project.mark_language_servers_stopped.assert_called_once_with()


def test_a_warning_already_entered_for_a_session_is_not_entered_again() -> None:
    agent = SimpleNamespace(_warned_missing_forwarded_session_keys={"s": object()})
    assert SerenaAgent._enters_missing_forwarded_session_warning(agent, "s") is False


def _released_cursor_manager_use(unhold_decided_release: bool) -> SimpleNamespace:
    """
    :param unhold_decided_release: whether the use's unhold was the last of an ending registration, deciding its release
    :return: an agent double whose cursor manager use was released
    """
    use = SimpleNamespace(cursor_manager=MagicMock(), uncounted=False)
    agent = SimpleNamespace(
        _cursor_manager_uses={id(use.cursor_manager): use},
        _unhold=MagicMock(return_value=unhold_decided_release),
        _release_project_if_unheld_soon=MagicMock(),
    )
    SerenaAgent._release_project_of_cursor_manager(agent, use)
    return agent


def test_a_cursor_managers_project_another_holder_keeps_is_not_released() -> None:
    agent = _released_cursor_manager_use(unhold_decided_release=True)
    agent._release_project_if_unheld_soon.assert_not_called()


def test_a_cursor_managers_project_left_by_its_use_is_released_if_unheld() -> None:
    agent = _released_cursor_manager_use(unhold_decided_release=False)
    agent._release_project_if_unheld_soon.assert_called_once_with(agent._unhold.call_args.args[0])


def test_a_calls_unpin_of_a_project_released_by_its_unhold_posts_no_release() -> None:
    project = MagicMock()
    project.holders_owner.post.side_effect = lambda work: work()
    agent = SimpleNamespace(
        _projects_held_by_calls={},
        _language_server_idle_stop=MagicMock(),
        _unhold=MagicMock(return_value=True),
        _release_project_if_unheld_soon=MagicMock(),
    )
    agent._unpin_on_owner = lambda call_hold, held: SerenaAgent._unpin_on_owner(agent, call_hold, held)
    SerenaAgent._unpin_project_for_call(agent, SimpleNamespace(cursor_manager_uses=[], project=project, uncounted=set()))
    agent._release_project_if_unheld_soon.assert_not_called()


def test_a_non_lsp_backend_initialises_the_project_and_sets_initialised() -> None:
    initialised = MagicMock()
    agent = SimpleNamespace(_language_backend=MagicMock(**{"is_lsp.return_value": False}))
    SerenaAgent._init_language_backend(agent, MagicMock(), initialised)
    agent._language_backend.init_active_project.assert_called_once_with(agent)
    initialised.set.assert_called_once_with()


def test_work_on_a_session_that_ends_meanwhile_is_dropped_without_raising() -> None:
    owners: dict = {}
    owner = MagicMock()
    owner.run.side_effect = lambda work: (owners.clear(), (_ for _ in ()).throw(SerialExecutor.Ended("ended")))
    owners["s"] = owner
    SerenaAgent._run_unless_session_ended(SimpleNamespace(_session_owners=owners), "s", MagicMock())
    assert owners == {}


def test_a_session_end_another_eviction_ended_is_not_raised() -> None:
    owner = MagicMock(**{"run.side_effect": SerialExecutor.Ended("ended")})
    agent = SimpleNamespace(_session_owners={"s": owner}, _end_session=MagicMock())
    SerenaAgent._run_session_end(agent, "s", False)
    owner.run.assert_called_once()


def test_forgetting_a_session_whose_key_has_a_new_owner_leaves_that_owner() -> None:
    new_owner, owner = MagicMock(), MagicMock()
    maps = {name: {} for name in ("_active_modes_by_session", "_active_tools_by_session", "_mode_overrides_by_session")}
    agent = SimpleNamespace(
        **maps,
        _explicit_project_roots_by_session={},
        _warned_missing_forwarded_session_keys={},
        _session_close_registrations={},
        _session_owners={"s": new_owner},
    )
    SerenaAgent._forget_session(agent, "s", owner, True)
    assert agent._session_owners == {"s": new_owner}
    owner.end.assert_called_once_with()


def test_the_legacy_cursor_manager_over_a_replaced_instance_is_dropped() -> None:
    replaced = object()
    agent = SimpleNamespace(
        _legacy_active_project=object(), _legacy_cursor_manager=SimpleNamespace(project=replaced), _set_legacy_cursor_manager=MagicMock()
    )
    SerenaAgent._move_legacy_holders(agent, None, replaced, object())
    agent._set_legacy_cursor_manager.assert_called_once_with(None)


def test_stopping_the_viewers_stops_and_forgets_the_gui_log_window() -> None:
    viewer = MagicMock()
    agent = SimpleNamespace(_gui_log_viewer=viewer, _stop_dashboard=MagicMock())
    SerenaAgent._stop_viewers(agent, 1.0)
    viewer.stop.assert_called_once_with()
    assert agent._gui_log_viewer is None


def test_closing_the_cursor_managers_drops_the_sessions_and_the_legacy_ones() -> None:
    session_manager, legacy_manager = MagicMock(), MagicMock()
    agent = SimpleNamespace(
        _cursor_managers_by_session={"s": session_manager},
        _legacy_cursor_manager=legacy_manager,
        _cursor_manager_closes={},
        _cursor_manager_drops={},
        _drop_cursor_manager=MagicMock(),
    )
    SerenaAgent._close_cursor_managers(agent)
    assert [c.args[0] for c in agent._drop_cursor_manager.call_args_list] == [session_manager, legacy_manager]


def _tray_manager(monkeypatch: pytest.MonkeyPatch, stops: list[bool]) -> tuple[SimpleNamespace, MagicMock]:
    tray = MagicMock()
    monkeypatch.setattr("serena.agent.SerenaDashboardTrayManager", tray)
    stopped = MagicMock(**{"is_set.side_effect": stops})
    return SimpleNamespace(_stopped=stopped, served_port=1, served_url="u", _active_project_name=lambda: None), tray


@pytest.mark.parametrize("stops", [[True], [False, True]])
def test_a_stopped_dashboard_registers_with_no_tray_manager(monkeypatch: pytest.MonkeyPatch, stops: list[bool]) -> None:
    manager, tray = _tray_manager(monkeypatch, stops)
    DashboardManager._register_with_tray_manager(manager, False)
    tray.register_instance.assert_not_called()


def test_a_registration_the_stop_meets_is_withdrawn(monkeypatch: pytest.MonkeyPatch) -> None:
    manager, tray = _tray_manager(monkeypatch, [False, False, True])
    DashboardManager._register_with_tray_manager(manager, False)
    tray.unregister_instance.assert_called_once_with(port=1)


def test_an_update_of_a_serving_dashboard_is_pushed_to_the_tray(monkeypatch: pytest.MonkeyPatch) -> None:
    manager, tray = _tray_manager(monkeypatch, [False])
    manager._port, manager._tray_manager_work = 1, MagicMock(**{"post.side_effect": lambda work: work()})
    DashboardManager.update_active_project(manager, MagicMock())
    tray.update_project.assert_called_once_with(port=1, project=None)


def test_a_warning_already_emitted_for_a_session_is_not_logged_again() -> None:
    agent = SimpleNamespace(_enters_missing_forwarded_session_warning=MagicMock(return_value=False))
    SerenaAgent._warn_missing_forwarded_session_id_once(agent, "s")
    agent._enters_missing_forwarded_session_warning.assert_called_once_with("s")
