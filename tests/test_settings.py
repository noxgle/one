# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from one.config import default_web_connect_user_agent
from one.core.settings_manager import SettingsManager

pytestmark = pytest.mark.smoke


def test_default_subagents_has_timeout_sec_1800() -> None:
    """DEFAULT_SETTINGS subagents dict includes timeoutSec=1800."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert "subagents" in DEFAULT_SETTINGS
    assert DEFAULT_SETTINGS["subagents"]["timeoutSec"] == 1800


def test_thinking_on_is_valid_and_persisted_default() -> None:
    settings = SettingsManager.in_memory()
    settings.set_default_thinking_level("on")
    assert settings.get_default_thinking_level() == "on"


def test_get_subagents_timeout_sec_default() -> None:
    """With default settings, get_subagents_timeout_sec returns 1800."""
    settings = SettingsManager.in_memory()
    assert settings.get_subagents_timeout_sec() == 1800


def test_get_subagents_timeout_sec_custom() -> None:
    """Custom timeoutSec in subagents is respected."""
    settings = SettingsManager.in_memory(initial={"subagents": {"timeoutSec": 60}})
    assert settings.get_subagents_timeout_sec() == 60


def test_get_subagents_timeout_sec_invalid_fallback() -> None:
    """Invalid timeoutSec values fall back to 1800."""
    settings = SettingsManager.in_memory(initial={"subagents": {"timeoutSec": -1}})
    assert settings.get_subagents_timeout_sec() == 1800
    settings2 = SettingsManager.in_memory(initial={"subagents": {"timeoutSec": "bad"}})
    assert settings2.get_subagents_timeout_sec() == 1800


def test_tool_output_pruning_defaults_to_evidence_preservation_and_allows_opt_in() -> None:
    settings = SettingsManager.in_memory()
    assert settings.get_tool_output_pruning_enabled() is False
    assert settings.get_tool_output_pruning_recent_tokens() == 8192
    assert settings.get_tool_output_pruning_min_result_tokens() == 2048

    enabled = SettingsManager.in_memory({"toolOutputPruning": {"enabled": True}})
    assert enabled.get_tool_output_pruning_enabled() is True


def test_chatgpt_stable_session_id_defaults_on_and_supports_rollback() -> None:
    assert SettingsManager.in_memory().get_chatgpt_stable_session_id() is True
    rollback = SettingsManager.in_memory(
        {"providerProfiles": {"chatgpt": {"experimentalStableSessionId": False}}}
    )
    assert rollback.get_chatgpt_stable_session_id() is False
    invalid = SettingsManager.in_memory(
        {"providerProfiles": {"chatgpt": {"experimentalStableSessionId": "false"}}}
    )
    assert invalid.get_chatgpt_stable_session_id() is True
    other_provider = SettingsManager.in_memory(
        {"providerProfiles": {"openai": {"experimentalStableSessionId": False}}}
    )
    assert other_provider.get_chatgpt_stable_session_id() is True


def test_chatgpt_stable_session_id_project_override_wins(tmp_path: Path) -> None:
    agent_dir = tmp_path / "agent"
    project = tmp_path / "project"
    agent_dir.mkdir()
    (project / ".one").mkdir(parents=True)
    (agent_dir / "settings.json").write_text(json.dumps(
        {"providerProfiles": {"chatgpt": {"experimentalStableSessionId": True}}}
    ))
    (project / ".one" / "settings.json").write_text(json.dumps(
        {"providerProfiles": {"chatgpt": {"experimentalStableSessionId": False}}}
    ))
    settings = SettingsManager(str(project), str(agent_dir))
    assert settings.get_chatgpt_stable_session_id() is False


@pytest.mark.parametrize(
    "tool_output_pruning",
    [{}, None, {"enabled": None}, {"enabled": "true"}, {"enabled": 1}],
)
def test_tool_output_pruning_malformed_or_absent_config_does_not_enable_it(tool_output_pruning: object) -> None:
    settings = SettingsManager.in_memory({"toolOutputPruning": tool_output_pruning})
    assert settings.get_tool_output_pruning_enabled() is False


def test_explicit_tool_output_pruning_opt_in_survives_global_and_project_settings_reload(tmp_path) -> None:
    agent_dir = tmp_path / "agent"
    project_dir = tmp_path / "project"
    agent_dir.mkdir()
    project_dir.mkdir()
    (agent_dir / "settings.json").write_text('{"toolOutputPruning": {"enabled": true}}', encoding="utf-8")

    global_enabled = SettingsManager(str(project_dir), str(agent_dir))
    assert global_enabled.get_tool_output_pruning_enabled() is True

    project_settings_dir = project_dir / ".one"
    project_settings_dir.mkdir()
    (project_settings_dir / "settings.json").write_text(
        '{"toolOutputPruning": {"enabled": true}}', encoding="utf-8"
    )
    reloaded = SettingsManager(str(project_dir), str(agent_dir))
    assert reloaded.get_tool_output_pruning_enabled() is True


# ── Default settings: effective getter values ───────────────────────────────


def test_default_retry_enabled_is_true() -> None:
    """retry.enabled defaults to True in DEFAULT_SETTINGS and via getter."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["retry"]["enabled"] is True
    settings = SettingsManager.in_memory()
    assert settings.get_retry_enabled() is True


def test_default_retry_max_retries_is_three() -> None:
    """retry.maxRetries defaults to a finite three retry attempts."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["retry"]["maxRetries"] == 3
    settings = SettingsManager.in_memory()
    assert settings.get_retry_settings()["maxRetries"] == 3


def test_default_retry_mode_is_on() -> None:
    """retry.mode defaults to 'on'."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["retry"]["mode"] == "on"
    settings = SettingsManager.in_memory()
    assert settings.get_retry_mode() == "on"


def test_default_retry_base_delay_ms() -> None:
    """retry.baseDelayMs defaults to 1500."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["retry"]["baseDelayMs"] == 1500
    settings = SettingsManager.in_memory()
    assert settings.get_retry_settings()["baseDelayMs"] == 1500


def test_default_retry_max_delay_ms() -> None:
    """retry.maxDelayMs defaults to 20000."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["retry"]["maxDelayMs"] == 20000
    settings = SettingsManager.in_memory()
    assert settings.get_retry_settings()["maxDelayMs"] == 20000


def test_default_image_auto_resize_is_true() -> None:
    """image.autoResize defaults to True."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["image"]["autoResize"] is True
    settings = SettingsManager.in_memory()
    assert settings.get_image_auto_resize() is True


def test_default_image_block_images_is_false() -> None:
    """image.blockImages defaults to False."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["image"]["blockImages"] is False
    settings = SettingsManager.in_memory()
    assert settings.get_block_images() is False


def test_default_theme_is_hacker() -> None:
    """theme defaults to 'hacker'."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["theme"] == "hacker"
    settings = SettingsManager.in_memory()
    assert settings.get_theme() == "hacker"


@pytest.mark.parametrize(("value", "expected"), [("top", "top"), ("sidebar", "sidebar"), ("wide", "top"), (None, "top")])
def test_tui_info_panel_is_validated(value: object, expected: str) -> None:
    settings = SettingsManager.in_memory({"tui": {"infoPanel": value}})
    assert settings.get_tui_info_panel() == expected


@pytest.mark.parametrize("value", [None, 1, True, [], {}])
def test_tui_manual_bash_mode_malformed_values_fail_closed(value: object) -> None:
    assert SettingsManager.in_memory({"tui": {"manualBashMode": value}}).get_tui_manual_bash_mode() == "strict"


@pytest.mark.parametrize(
    ("value", "expected"),
    [(1, 1), (99, 99), (100, 100), (101, 101), (1000, 1000), (True, 100), ("100", 100), (-1, 100), (1001, 100)],
)
def test_tui_tool_result_preview_lines_is_positive_bounded_integer(value: object, expected: int) -> None:
    settings = SettingsManager.in_memory({"tui": {"toolResultPreviewLines": value}})
    assert settings.get_tui_tool_result_preview_lines() == expected


def test_default_quiet_startup_is_false() -> None:
    """quietStartup defaults to False."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["quietStartup"] is False
    settings = SettingsManager.in_memory()
    assert settings.get_quiet_startup() is False


def test_default_steering_mode_is_interrupt() -> None:
    """steeringMode defaults to 'interrupt'."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["steeringMode"] == "interrupt"
    settings = SettingsManager.in_memory()
    assert settings.get_steering_mode() == "interrupt"


def test_default_follow_up_mode_is_queue() -> None:
    """followUpMode defaults to 'queue'."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["followUpMode"] == "queue"
    settings = SettingsManager.in_memory()
    assert settings.get_follow_up_mode() == "queue"


def test_default_transport_is_http() -> None:
    """transport defaults to 'http'."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["transport"] == "http"
    settings = SettingsManager.in_memory()
    assert settings.get_transport() == "http"


def test_default_thinking_budgets_is_empty_dict() -> None:
    """thinkingBudgets defaults to empty dict."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["thinkingBudgets"] == {}
    settings = SettingsManager.in_memory()
    assert settings.get_thinking_budgets() == {}


def test_default_shell_command_prefix_is_none() -> None:
    """shellCommandPrefix defaults to None."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["shellCommandPrefix"] is None
    settings = SettingsManager.in_memory()
    assert settings.get_shell_command_prefix() is None


def test_default_packages_is_empty_list() -> None:
    """packages defaults to empty list."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["packages"] == []
    settings = SettingsManager.in_memory()
    assert settings.get_packages() == []


def test_default_tools_max_steps_is_100() -> None:
    """tools.maxSteps defaults to 100."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["tools"]["maxSteps"] == 100
    settings = SettingsManager.in_memory()
    assert settings.get_tool_max_steps() == 100


def test_default_tools_timeout_sec_preserved() -> None:
    """tools.timeoutSec stays at 30."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["tools"]["timeoutSec"] == 30
    settings = SettingsManager.in_memory()
    assert settings.get_tool_timeout_sec() == 30


def test_default_tools_approval_false() -> None:
    """tools.approval defaults to False."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["tools"]["approval"] is False
    settings = SettingsManager.in_memory()
    assert settings.get_tool_approval() is False


def test_tool_approval_persists_and_preserves_approval_tools(tmp_path) -> None:
    agent_dir = tmp_path / "agent"
    project_dir = tmp_path / "project"
    agent_dir.mkdir()
    project_dir.mkdir()
    settings = SettingsManager(str(project_dir), str(agent_dir))

    settings.set_tool_approval(True)
    assert settings.get_tool_approval() is True
    assert settings.get_tool_approval_tools() == ["bash", "write", "edit", "plan", "apply_patch"]

    reloaded = SettingsManager(str(project_dir), str(agent_dir))
    assert reloaded.get_tool_approval() is True
    assert reloaded.get_tool_approval_tools() == ["bash", "write", "edit", "plan", "apply_patch"]

    reloaded.set_tool_approval(False)
    assert SettingsManager(str(project_dir), str(agent_dir)).get_tool_approval() is False


def test_default_agent_autonomous_is_true() -> None:
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["agent"]["autonomous"] is True
    settings = SettingsManager.in_memory()
    assert settings.get_agent_autonomous() is True
    assert settings.has_explicit_agent_autonomous() is False


def test_approval_without_explicit_autonomy_derives_non_autonomous_read_only() -> None:
    """Historical cooperation configs (approval on, no agent key) stay non-autonomous."""
    settings = SettingsManager.in_memory({"tools": {"approval": True}})

    assert settings.get_agent_autonomous() is False
    assert settings.has_explicit_agent_autonomous() is False
    # The compatibility rule is a read-time projection, not a persisted write.
    assert "autonomous" not in settings.get_agent_settings() or settings.get_agent_settings()["autonomous"] is True


def test_explicit_agent_autonomous_wins_over_approval_migration() -> None:
    settings = SettingsManager.in_memory({"tools": {"approval": True}, "agent": {"autonomous": True}})
    assert settings.has_explicit_agent_autonomous() is True
    assert settings.get_agent_autonomous() is True

    explicit_off = SettingsManager.in_memory({"tools": {"approval": False}, "agent": {"autonomous": False}})
    assert explicit_off.get_agent_autonomous() is False


def test_set_agent_autonomous_is_independent_and_persists(tmp_path) -> None:
    agent_dir = tmp_path / "agent"
    project_dir = tmp_path / "project"
    agent_dir.mkdir()
    project_dir.mkdir()
    settings = SettingsManager(str(project_dir), str(agent_dir))

    settings.set_agent_autonomous(False)
    assert settings.get_agent_autonomous() is False
    assert settings.get_tool_approval() is False
    assert json.loads((agent_dir / "settings.json").read_text(encoding="utf-8")) == {
        "agent": {"autonomous": False}
    }

    reloaded = SettingsManager(str(project_dir), str(agent_dir))
    assert reloaded.get_agent_autonomous() is False
    assert reloaded.get_tool_approval() is False

    # Switching approval must not move the autonomy axis.
    reloaded.set_tool_approval(True)
    assert reloaded.get_tool_approval() is True
    assert reloaded.get_agent_autonomous() is False


def test_set_agent_autonomous_respects_explicit_project_scope(tmp_path) -> None:
    agent_dir = tmp_path / "agent"
    project_dir = tmp_path / "project"
    agent_dir.mkdir()
    project_dir.mkdir()
    global_settings = agent_dir / "settings.json"
    global_settings.write_text('{"agent": {"autonomous": true}}', encoding="utf-8")
    project_settings_dir = project_dir / ".one"
    project_settings_dir.mkdir()
    project_settings = project_settings_dir / "settings.json"
    project_settings.write_text('{"agent": {"autonomous": false}}', encoding="utf-8")

    settings = SettingsManager(str(project_dir), str(agent_dir))
    settings.set_agent_autonomous(True)

    assert settings.get_agent_autonomous() is True
    assert json.loads(project_settings.read_text(encoding="utf-8")) == {"agent": {"autonomous": True}}
    # Global scope is untouched when the project pins the value.
    assert json.loads(global_settings.read_text(encoding="utf-8")) == {"agent": {"autonomous": True}}


def test_set_subagents_enabled_persists_to_explicit_project_scope(tmp_path) -> None:
    agent_dir = tmp_path / "agent"
    project_dir = tmp_path / "project"
    agent_dir.mkdir()
    project_dir.mkdir()
    global_settings = agent_dir / "settings.json"
    global_settings.write_text('{"subagents": {"enabled": true, "maxDepth": 2}}', encoding="utf-8")
    project_settings_dir = project_dir / ".one"
    project_settings_dir.mkdir()
    project_settings = project_settings_dir / "settings.json"
    project_settings.write_text('{"subagents": {"enabled": false, "maxConcurrent": 1}}', encoding="utf-8")

    settings = SettingsManager(str(project_dir), str(agent_dir))
    settings.set_subagents_enabled(True)

    assert settings.get_subagents_enabled() is True
    assert json.loads(project_settings.read_text(encoding="utf-8")) == {
        "subagents": {"enabled": True, "maxConcurrent": 1}
    }
    assert json.loads(global_settings.read_text(encoding="utf-8")) == {
        "subagents": {"enabled": True, "maxDepth": 2}
    }
    assert SettingsManager(str(project_dir), str(agent_dir)).get_subagents_enabled() is True


def test_set_subagents_enabled_does_not_overwrite_malformed_project_settings(tmp_path) -> None:
    agent_dir = tmp_path / "agent"
    project_dir = tmp_path / "project"
    agent_dir.mkdir()
    project_settings_dir = project_dir / ".one"
    project_settings_dir.mkdir(parents=True)
    project_settings = project_settings_dir / "settings.json"
    project_settings.write_text("{not json", encoding="utf-8")
    settings = SettingsManager(str(project_dir), str(agent_dir))

    # A malformed project does not explicitly select project scope, so this
    # persists globally and leaves the broken project file untouched.
    settings.set_subagents_enabled(False)

    assert project_settings.read_text(encoding="utf-8") == "{not json"
    assert json.loads((agent_dir / "settings.json").read_text(encoding="utf-8")) == {
        "subagents": {"enabled": False}
    }
    assert settings.drain_errors()[0]["scope"] == "project"


def test_set_tool_approval_refuses_malformed_global_settings(tmp_path) -> None:
    agent_dir = tmp_path / "agent"
    project_dir = tmp_path / "project"
    agent_dir.mkdir()
    project_dir.mkdir()
    settings_path = agent_dir / "settings.json"
    settings_path.write_text("{not json", encoding="utf-8")
    settings = SettingsManager(str(project_dir), str(agent_dir))

    with pytest.raises(RuntimeError, match="malformed"):
        settings.set_tool_approval(True)
    assert settings_path.read_text(encoding="utf-8") == "{not json"


def test_default_bash_show_output_is_false() -> None:
    """bash.showOutput defaults to False."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["bash"]["showOutput"] is False
    settings = SettingsManager.in_memory()
    assert settings.get_bash_show_output() is False


def test_default_getters_fall_back_when_nested_settings_are_null() -> None:
    """Malformed nested settings use the current defaults rather than stale literals."""
    settings = SettingsManager.in_memory(
        {
            "compaction": None,
            "theme": None,
            "tools": None,
            "bash": None,
        }
    )

    assert settings.get_compaction_threshold_percent() == 80
    assert settings.get_theme() == "hacker"
    assert settings.get_tool_max_steps() == 100
    assert settings.get_bash_show_output() is False


# ── Retry enabled/maxRetries semantics ─────────────────────────────────────


def test_retry_enabled_true_with_max_retries_zero_no_retries() -> None:
    """retry.enabled=True AND maxRetries=0 → get_retry_enabled is True but
    effective retry loop will not retry because attempt(0) < maxRetries(0) is False."""
    settings = SettingsManager.in_memory({"retry": {"enabled": True, "maxRetries": 0}})
    assert settings.get_retry_enabled() is True
    assert settings.get_retry_settings()["maxRetries"] == 0
    # Explicit zero retains the no-retry compatibility contract.
    retries_enabled = settings.get_retry_settings().get("enabled", True)
    max_retries = settings.get_retry_settings().get("maxRetries", 3)
    will_retry = retries_enabled and 0 < max_retries
    assert will_retry is False  # 0 < 0 is False


def test_explicit_retry_toggle_reenables_legacy_disable_sentinels() -> None:
    settings = SettingsManager.in_memory({"retry": {"enabled": False, "maxRetries": 0}})
    assert settings.get_retry_enabled() is False
    settings.set_retry_enabled(True)
    assert settings.get_retry_enabled() is True
    assert settings.get_retry_settings()["maxRetries"] == 3


def test_retry_enabled_false_no_retries_even_with_max_retries() -> None:
    """retry.enabled=False → no retries regardless of maxRetries value."""
    settings = SettingsManager.in_memory(initial={"retry": {"enabled": False, "maxRetries": 3}})
    assert settings.get_retry_settings().get("enabled", True) is False
    retries_enabled = settings.get_retry_settings().get("enabled", True)
    max_retries = settings.get_retry_settings().get("maxRetries", 3)
    will_retry = retries_enabled and 0 < max_retries
    assert will_retry is False


def test_retry_enabled_true_with_positive_max_retries_allows_retries() -> None:
    """retry.enabled=True AND maxRetries=3 → retries allowed up to 3 attempts."""
    settings = SettingsManager.in_memory(initial={"retry": {"enabled": True, "maxRetries": 3}})
    retries_enabled = settings.get_retry_settings().get("enabled", True)
    max_retries = settings.get_retry_settings().get("maxRetries", 3)
    # attempt 0 < 3 → retry
    assert (retries_enabled and 0 < max_retries) is True
    # attempt 2 < 3 → retry
    assert (retries_enabled and 2 < max_retries) is True
    # attempt 3 < 3 → no more retries
    assert (retries_enabled and 3 < max_retries) is False


def test_retry_mode_on_gets_enabled_true() -> None:
    """Default mode 'on' → get_retry_enabled() is True."""
    settings = SettingsManager.in_memory()
    assert settings.get_retry_mode() == "on"
    assert settings.get_retry_enabled() is True


def test_retry_mode_off_gets_enabled_false() -> None:
    """Mode 'off' → get_retry_enabled() is False."""
    settings = SettingsManager.in_memory(initial={"retry": {"mode": "off"}})
    assert settings.get_retry_mode() == "off"
    assert settings.get_retry_enabled() is False


def test_retry_mode_unlimited_gets_enabled_true() -> None:
    """Mode 'unlimited' → get_retry_enabled() is True."""
    settings = SettingsManager.in_memory(initial={"retry": {"mode": "unlimited"}})
    assert settings.get_retry_mode() == "unlimited"
    assert settings.get_retry_enabled() is True


@pytest.mark.parametrize(
    ("retry", "expected"),
    [
        ({}, True),  # Older configurations omitted retry.enabled.
        ({"enabled": True, "mode": "on"}, True),
        ({"enabled": True, "mode": "unlimited"}, True),
        ({"enabled": False, "mode": "on"}, False),
        ({"enabled": True, "mode": "off"}, False),
        (None, True),
    ],
)
def test_retry_enabled_honors_legacy_flag_and_mode(retry: dict[str, object] | None, expected: bool) -> None:
    settings = SettingsManager.in_memory(initial={"retry": retry})
    assert settings.get_retry_enabled() is expected


def test_retry_disabled_via_enabled_field_no_retry_in_loop() -> None:
    """Explicit retry.enabled=False prevents retries even with positive maxRetries."""
    settings = SettingsManager.in_memory(
        initial={"retry": {"enabled": False, "maxRetries": 5, "mode": "on"}}
    )
    retries_enabled = settings.get_retry_settings().get("enabled", True)
    max_retries = settings.get_retry_settings().get("maxRetries", 3)
    will_retry = retries_enabled and 0 < max_retries
    assert will_retry is False


def test_user_settings_override_defaults_deep_merge() -> None:
    """User/project settings override defaults through deep merge."""
    settings = SettingsManager.in_memory(
        initial={
            "theme": "dracula",
            "bash": {"showOutput": True},
            "tools": {"maxSteps": 50},
            "retry": {"enabled": False, "maxRetries": 5},
            "image": {"autoResize": False},
        }
    )
    assert settings.get_theme() == "dracula"
    assert settings.get_bash_show_output() is True
    assert settings.get_tool_max_steps() == 50
    assert settings.get_retry_settings()["enabled"] is False
    assert settings.get_retry_settings()["maxRetries"] == 5
    assert settings.get_image_auto_resize() is False
    # Unchanged defaults still present
    assert settings.get_retry_mode() == "on"
    assert settings.get_block_images() is False
    assert settings.get_tool_timeout_sec() == 30


def test_compaction_defaults_preserved() -> None:
    """Compaction defaults are unchanged: enabled=True, threshold=80."""
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["compaction"]["enabled"] is True
    assert DEFAULT_SETTINGS["compaction"]["thresholdPercent"] == 80
    settings = SettingsManager.in_memory()
    assert settings.get_compaction_settings()["enabled"] is True
    assert settings.get_compaction_threshold_percent() == 80


def test_compaction_v2_defaults_and_detached_values() -> None:
    settings = SettingsManager.in_memory()
    result = settings.get_compaction_settings()
    assert {key: result[key] for key in (
        "experimentalV2", "strategy", "cacheAware", "elideToolResults", "buffer", "summary", "constraints",
        "failure", "native", "rehydrate", "precompute",
    )} == {
        "experimentalV2": True, "strategy": "auto", "cacheAware": True, "elideToolResults": True,
        "buffer": {"percent": 15, "minTokens": 16000},
        "summary": {"schema": "v2", "maxOutputTokens": 4000, "toolOutputs": "clipped", "clipChars": 2000, "retryOnInvalid": 1},
        "constraints": {"enabled": True, "maxTokens": 2000, "overflowPolicy": "archive"},
        "failure": {"mode": "keep_history", "latchAfter": 2},
        "native": {"chatgpt": "auto", "anthropic": "off"},
        "rehydrate": {"enabled": False, "maxFiles": 5, "maxTokens": 12000},
        "precompute": {"enabled": False},
    }
    result["summary"]["clipChars"] = 1
    assert settings.get_compaction_settings()["summary"]["clipChars"] == 2000


def test_compaction_v2_validation_and_precedence() -> None:
    settings = SettingsManager.in_memory({"compaction": {
        "experimentalV2": True, "strategy": "extractive", "cacheAware": "yes",
        "buffer": {"percent": 101, "minTokens": True},
        "summary": {"schema": [], "maxOutputTokens": 0, "toolOutputs": "bad", "clipChars": -1, "retryOnInvalid": False},
        "constraints": {"enabled": 1, "maxTokens": None},
        "failure": {"mode": "bad", "latchAfter": 0},
        "native": {"chatgpt": [], "anthropic": "bad"},
        "rehydrate": {"enabled": True, "maxFiles": False, "maxTokens": -1},
        "precompute": None,
    }})
    settings._project = {"compaction": {"strategy": "native_openai", "buffer": {"percent": 25}}}
    result = settings.get_compaction_settings()
    assert result["experimentalV2"] is True
    assert result["strategy"] == "native_openai"
    assert result["cacheAware"] is True
    assert result["buffer"] == {"percent": 25, "minTokens": 16000}
    defaults = SettingsManager.in_memory().get_compaction_settings()
    for key in ("summary", "constraints", "failure", "native", "precompute"):
        assert result[key] == defaults[key]
    assert result["rehydrate"] == {"enabled": True, "maxFiles": 5, "maxTokens": 12000}
    result["buffer"]["percent"] = 0
    assert settings._project["compaction"]["buffer"]["percent"] == 25
    assert settings._global["compaction"]["buffer"]["minTokens"] is True


def test_compaction_v2_invalid_sections_and_valid_boundaries() -> None:
    settings = SettingsManager.in_memory({"compaction": {
        "strategy": {}, "buffer": None, "summary": [], "constraints": False, "failure": 0,
        "native": None, "rehydrate": [], "precompute": "bad",
    }})
    defaults = SettingsManager.in_memory().get_compaction_settings()
    assert settings.get_compaction_settings() == defaults
    settings = SettingsManager.in_memory({"compaction": {
        "buffer": {"percent": 0, "minTokens": 0}, "summary": {"retryOnInvalid": 0},
        "native": {"chatgpt": "off", "anthropic": "auto"},
    }})
    result = settings.get_compaction_settings()
    assert result["buffer"] == {"percent": 0, "minTokens": 0}
    assert result["summary"]["retryOnInvalid"] == 0
    assert result["native"] == {"chatgpt": "off", "anthropic": "auto"}


def test_get_default_tool_max_steps_default_is_hundred() -> None:
    """get_tool_max_steps() returns 100 with default settings."""
    settings = SettingsManager.in_memory()
    assert settings.get_tool_max_steps() == 100


def test_get_tool_max_steps_custom_override() -> None:
    """Custom maxSteps from initial settings is respected."""
    settings = SettingsManager.in_memory(initial={"tools": {"maxSteps": 25}})
    assert settings.get_tool_max_steps() == 25


def test_get_tool_max_steps_zero_means_unlimited() -> None:
    """maxSteps=0 is valid and means unlimited."""
    settings = SettingsManager.in_memory(initial={"tools": {"maxSteps": 0}})
    assert settings.get_tool_max_steps() == 0


def test_web_connect_defaults_and_project_merge_are_validated() -> None:
    settings = SettingsManager.in_memory({"webConnect": {"maxRedirects": 0, "maxOutputChars": 7}})
    assert settings.get_web_connect_settings() == {
        "timeoutSec": 15,
        "maxResponseBytes": 2_000_000,
        "maxOutputChars": 7,
        "maxRedirects": 0,
        "extractMainContent": True,
        "preserveLinks": True,
        "preserveCodeBlocks": True,
        "userAgent": default_web_connect_user_agent(),
    }


def test_web_connect_user_agent_default_tracks_the_package_version() -> None:
    """The default User-Agent comes from `one.config.VERSION` and is never written to disk."""
    from one.config import VERSION
    from one.core.settings_manager import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["webConnect"]["userAgent"] == f"ONE/{VERSION} (+https://one.noxgle.com)"
    assert SettingsManager.in_memory().get_web_connect_settings()["userAgent"] == f"ONE/{VERSION} (+https://one.noxgle.com)"
    assert SettingsManager.in_memory().get_web_connect_settings()["userAgent"] == default_web_connect_user_agent()


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({"timeoutSec": True}, "timeoutSec"),
        ({"timeoutSec": float("inf")}, "timeoutSec"),
        ({"maxResponseBytes": 0}, "maxResponseBytes"),
        ({"maxOutputChars": False}, "maxOutputChars"),
        ({"maxRedirects": -1}, "maxRedirects"),
        ({"extractMainContent": 1}, "extractMainContent"),
        ({"userAgent": 1}, "userAgent"),
        ({"userAgent": None}, "userAgent"),
        ({"userAgent": ""}, "userAgent"),
        ({"userAgent": "One/1.0\r\nX-Injected: 1"}, "userAgent"),
        ({"userAgent": "zażółć"}, "userAgent"),
        ({"userAgent": "a" * 513}, "userAgent"),
    ],
)
def test_web_connect_malformed_settings_fail_closed(value: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        SettingsManager.in_memory({"webConnect": value}).get_web_connect_settings()


def test_read_only_layers_preserve_alias_and_files(tmp_path: Path) -> None:
    agent = tmp_path / "agent"
    project = tmp_path / "project"
    agent.mkdir()
    (project / ".one").mkdir(parents=True)
    global_path = agent / "settings.json"
    project_path = project / ".one" / "settings.json"
    global_path.write_text('{"subagents":{"idleTimeoutSec":0}}', encoding="utf-8")
    project_path.write_text('{"subagents":{"timeoutSec":42}}', encoding="utf-8")
    global_path.chmod(0o644)
    before = [(p.read_bytes(), p.stat().st_mode) for p in (global_path, project_path)]
    settings = SettingsManager.read_only(str(project), str(agent))
    assert settings.get_subagents_idle_timeout_sec() == 0
    settings.set_theme("test")
    assert [(p.read_bytes(), p.stat().st_mode) for p in (global_path, project_path)] == before


def test_read_only_reports_invalid_layers(tmp_path: Path) -> None:
    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "settings.json").write_text('{', encoding="utf-8")
    (tmp_path / ".one").mkdir()
    (tmp_path / ".one" / "settings.json").write_text('[]', encoding="utf-8")
    before = {
        p.relative_to(tmp_path): (p.stat().st_mode, p.read_bytes() if p.is_file() else None)
        for p in tmp_path.rglob("*")
    }
    settings = SettingsManager.read_only(str(tmp_path), str(agent))
    assert [e["scope"] for e in settings.drain_errors()] == ["global", "project"]
    assert before == {
        p.relative_to(tmp_path): (p.stat().st_mode, p.read_bytes() if p.is_file() else None)
        for p in tmp_path.rglob("*")
    }


def test_read_only_tree_and_normal_load_semantics(tmp_path: Path) -> None:
    agent = tmp_path / "agent"
    project = tmp_path / "project"
    agent.mkdir(mode=0o755)
    (project / ".one").mkdir(parents=True)
    global_file = agent / "settings.json"
    project_file = project / ".one" / "settings.json"
    global_file.write_text('{"subagents":{"idleTimeoutSec":7},"generation":{"maxOutputTokens":100}}')
    project_file.write_text('{"subagents":{"timeoutSec":42},"theme":"dark"}')
    global_file.chmod(0o644)
    project_file.chmod(0o640)

    def snapshot():
        return {str(p.relative_to(tmp_path)): (p.stat().st_mode, p.read_bytes() if p.is_file() else None)
                for p in tmp_path.rglob('*')}

    before = snapshot()
    readonly = SettingsManager.read_only(str(project), str(agent))
    assert readonly.drain_errors() == []
    assert snapshot() == before
    normal = SettingsManager(str(project), str(agent))
    assert readonly.merged() == normal.merged()
    assert readonly.get_subagents_idle_timeout_sec() == normal.get_subagents_idle_timeout_sec() == 7
    assert readonly.get_explicit_generation_max_output_tokens() == normal.get_explicit_generation_max_output_tokens() == 100
    assert global_file.stat().st_mode & 0o777 == 0o600
    assert agent.stat().st_mode & 0o777 == 0o700


def test_read_only_missing_and_io_errors(tmp_path: Path, monkeypatch) -> None:
    import one.core.settings_manager as module

    agent = tmp_path / "missing-agent"
    project = tmp_path / "missing-project"
    manager = SettingsManager.read_only(str(project), str(agent))
    assert manager.drain_errors() == []
    assert list(tmp_path.iterdir()) == []
    failure = PermissionError("denied")
    monkeypatch.setattr(module, "load_json_text_safe", lambda path: (None, failure))
    manager = SettingsManager.read_only(str(project), str(agent))
    errors = manager.drain_errors()
    assert [(e["scope"], e["error"]) for e in errors] == [("global", failure), ("project", failure)]
    assert list(tmp_path.iterdir()) == []


def test_compaction_v2_section_getters_use_normalized_detached_settings():
    settings = SettingsManager.in_memory(initial={"compaction": {
        "experimentalV2": True, "buffer": {"percent": 200, "minTokens": 7},
        "strategy": "extractive", "summary": {"clipChars": 9},
    }})
    assert settings.get_compaction_experimental_v2() is True
    assert settings.get_compaction_strategy() == "extractive"
    assert settings.get_compaction_cache_aware() is True
    assert settings.get_compaction_buffer() == {"percent": 15, "minTokens": 7}
    assert settings.get_compaction_summary()["clipChars"] == 9
    for name in ("constraints", "failure", "native", "rehydrate", "precompute"):
        assert getattr(settings, f"get_compaction_{name}")() == settings.get_compaction_settings()[name]
    settings.get_compaction_buffer()["minTokens"] = 99
    assert settings.get_compaction_buffer()["minTokens"] == 7


def test_effective_v2_retention_defaults_and_explicit_scopes(tmp_path):
    settings = SettingsManager.in_memory({"compaction": {"experimentalV2": True}})
    assert (settings.get_effective_compaction_recent_tokens(), settings.get_effective_compaction_min_kept_messages()) == (15000, 8)
    assert (settings.get_compaction_recent_tokens(), settings.get_compaction_min_kept_messages()) == (8192, 20)
    settings.set_config_value("compaction.recentTokens", 8192)
    assert settings.get_effective_compaction_recent_tokens() == 8192
    settings.set_config_value("compaction.minKeptMessages", True)
    assert settings.get_effective_compaction_min_kept_messages() == 8
    agent = tmp_path / "agent"
    project = tmp_path / "project"
    agent.mkdir()
    (project / ".one").mkdir(parents=True)
    (agent / "settings.json").write_text(json.dumps({"compaction": {"experimentalV2": True, "recentTokens": 42}}))
    (project / ".one" / "settings.json").write_text(json.dumps({"compaction": {"recentTokens": 23, "minKeptMessages": 3}}))
    settings = SettingsManager(str(project), str(agent))
    assert (settings.get_effective_compaction_recent_tokens(), settings.get_effective_compaction_min_kept_messages()) == (23, 3)


def test_compaction_elide_tool_results_setting() -> None:
    assert SettingsManager.in_memory().get_compaction_elide_tool_results() is True
    disabled = SettingsManager.in_memory({"compaction": {"elideToolResults": False}})
    assert disabled.get_compaction_elide_tool_results() is False
    # A non-boolean value falls back to the safe default instead of truthiness.
    invalid = SettingsManager.in_memory({"compaction": {"elideToolResults": "no"}})
    assert invalid.get_compaction_elide_tool_results() is True


def test_compaction_v2_is_the_default_and_can_be_opted_out() -> None:
    """A fresh install uses V2; legacy stays reachable by explicit opt-out."""
    fresh = SettingsManager.in_memory()
    assert fresh.get_compaction_experimental_v2() is True
    # V2 defaults imply the V2 retention budget, not the legacy one.
    assert fresh.get_effective_compaction_recent_tokens() == 15000
    assert fresh.get_effective_compaction_min_kept_messages() == 8

    legacy = SettingsManager.in_memory({"compaction": {"experimentalV2": False}})
    assert legacy.get_compaction_experimental_v2() is False
    assert legacy.get_effective_compaction_recent_tokens() == 8192
    assert legacy.get_effective_compaction_min_kept_messages() == 20


def test_compaction_v2_default_survives_a_malformed_value() -> None:
    """A non-boolean value must fall back to the default, not to legacy."""
    settings = SettingsManager.in_memory({"compaction": {"experimentalV2": "yes"}})
    assert settings.get_compaction_experimental_v2() is True


def test_temperature_default_layer_semantics() -> None:
    from one.core.settings_manager import SettingsManager

    # Absent key: historical balanced default is the settings layer.
    assert SettingsManager.in_memory().get_temperature_default() == 0.5
    assert SettingsManager.in_memory().get_default_temperature() == 0.5
    # Explicit null opts out of forcing a value; the legacy getter is unchanged.
    opted_out = SettingsManager.in_memory({"defaultTemperature": None})
    assert opted_out.get_temperature_default() is None
    assert opted_out.get_default_temperature() == 0.5
    # A value is normalized to tenths.
    assert SettingsManager.in_memory({"defaultTemperature": 0.74}).get_temperature_default() == 0.7
    # Invalid values keep the historical fallback rather than crashing.
    assert SettingsManager.in_memory({"defaultTemperature": 9}).get_temperature_default() == 0.5


def test_autonomy_override_survives_in_memory_setter_without_mutating_raw_map() -> None:
    settings = SettingsManager.in_memory({"tools": {"approval": True}})
    assert settings.get_agent_autonomous() is False
    settings.set_agent_autonomous(True)
    assert settings.get_agent_autonomous() is True
    # The derived value must not masquerade as an explicit raw key.
    assert settings._initial == {"tools": {"approval": True}}


def test_subagents_timeout_sec_write_persists_idle_timeout_in_the_same_layer(tmp_path) -> None:
    """Writing the legacy name must not leave a newer key in another layer shadowing it."""
    agent_dir = tmp_path / "agent"
    project_dir = tmp_path / "project"
    agent_dir.mkdir()
    project_dir.mkdir()
    (agent_dir / "settings.json").write_text(json.dumps({"subagents": {"idleTimeoutSec": 60}}), encoding="utf-8")
    (project_dir / ".one").mkdir(parents=True)
    (project_dir / ".one" / "settings.json").write_text(json.dumps({"subagents": {"timeoutSec": 30}}), encoding="utf-8")

    settings = SettingsManager(str(project_dir), str(agent_dir))
    settings.set_config_value("subagents.timeoutSec", 900)

    global_data = json.loads((agent_dir / "settings.json").read_text(encoding="utf-8"))
    assert global_data["subagents"]["timeoutSec"] == 900
    assert global_data["subagents"]["idleTimeoutSec"] == 900

    # A fresh manager sees the written value; the project legacy key no longer
    # shadows the global idle key the user just wrote.
    reloaded = SettingsManager(str(project_dir), str(agent_dir))
    assert reloaded.get_subagents_idle_timeout_sec() == 900
    assert reloaded.get_subagents_timeout_sec() == 900


def test_in_memory_subagents_timeout_sec_write_updates_the_raw_initial_map() -> None:
    settings = SettingsManager.in_memory({"subagents": {"idleTimeoutSec": 60}})
    settings.set_config_value("subagents.timeoutSec", 900)
    assert settings._initial["subagents"] == {"idleTimeoutSec": 900, "timeoutSec": 900}
    assert settings.get_subagents_idle_timeout_sec() == 900


def test_idle_timeout_write_does_not_reintroduce_the_legacy_key() -> None:
    settings = SettingsManager.in_memory({})
    settings.set_config_value("subagents.idleTimeoutSec", 120)
    assert settings._initial["subagents"] == {"idleTimeoutSec": 120}
    assert settings.get_subagents_idle_timeout_sec() == 120


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (1e18, 1800),  # absurd: no operator means it, and it would disarm the watchdog
        (float("inf"), 1800),
        (float("nan"), 1800),
        (True, 1800),
        (-5, 1800),
        ("120", 120),
        (300.0, 300),
        (300.5, 1800),
        (86400, 86400),
        (86401, 1800),
    ],
)
def test_subagents_idle_timeout_guard_band_falls_back_to_default(raw, expected) -> None:
    settings = SettingsManager.in_memory({"subagents": {"idleTimeoutSec": raw}})
    assert settings.get_subagents_idle_timeout_sec() == expected
    assert isinstance(settings.get_subagents_idle_timeout_sec(), int)


def test_subagents_max_duration_above_ceiling_falls_back_to_default() -> None:
    settings = SettingsManager.in_memory({"subagents": {"maxDurationSec": 1e18}})
    assert settings.get_subagents_max_duration_sec() == 0


def test_favorite_models_default_is_empty_and_identity_helper_round_trips() -> None:
    from one.core.settings_manager import model_identity, split_model_identity

    settings = SettingsManager.in_memory()
    assert settings.get_favorite_models() == []

    assert model_identity("openai", "gpt-6.2-sol") == "openai/gpt-6.2-sol"
    assert split_model_identity("openai/gpt-6.2-sol") == ("openai", "gpt-6.2-sol")
    # Model IDs may contain ``/``: only the first separator splits the provider.
    assert model_identity("ollama", "library/models:7b") == "ollama/library/models:7b"
    assert split_model_identity("ollama/library/models:7b") == ("ollama", "library/models:7b")
    assert split_model_identity(model_identity("ollama", "library/models:7b")) == ("ollama", "library/models:7b")

    assert split_model_identity("no-separator") is None
    assert split_model_identity("/only-id") is None
    assert split_model_identity("provider/") is None
    assert split_model_identity("  /  ") is None
    assert split_model_identity(None) is None
    assert split_model_identity(7) is None
    assert model_identity("", "model") is None
    assert model_identity("provider", "") is None
    assert model_identity(None, "model") is None


def test_favorite_models_getter_drops_malformed_stored_entries() -> None:
    settings = SettingsManager.in_memory(
        {"favoriteModels": ["openai/gpt-6.2-sol", "broken", "", "  /  ", None, 5, "openai/gpt-6.2-sol"]}
    )
    assert settings.get_favorite_models() == ["openai/gpt-6.2-sol"]

    assert SettingsManager.in_memory({"favoriteModels": "not-a-list"}).get_favorite_models() == []
    assert SettingsManager.in_memory({"favoriteModels": None}).get_favorite_models() == []


def test_toggle_favorite_model_adds_then_removes_and_survives_a_new_manager(tmp_path) -> None:
    agent_dir = tmp_path / "agent"
    project_dir = tmp_path / "project"
    agent_dir.mkdir()
    project_dir.mkdir()

    settings = SettingsManager(str(project_dir), str(agent_dir))
    assert settings.get_favorite_models() == []

    assert settings.toggle_favorite_model("openai", "gpt-6.2-sol") == ["openai/gpt-6.2-sol"]
    # Stored globally only: the project layer stays untouched.
    global_data = json.loads((agent_dir / "settings.json").read_text(encoding="utf-8"))
    assert global_data["favoriteModels"] == ["openai/gpt-6.2-sol"]
    assert not (project_dir / ".one").exists()

    # Order is stored sorted and de-duplicated regardless of toggle order.
    settings.toggle_favorite_model("anthropic", "claude-x")
    settings.toggle_favorite_model("local", "a/b")
    assert settings.get_favorite_models() == ["anthropic/claude-x", "local/a/b", "openai/gpt-6.2-sol"]

    reloaded = SettingsManager(str(project_dir), str(agent_dir))
    assert reloaded.get_favorite_models() == ["anthropic/claude-x", "local/a/b", "openai/gpt-6.2-sol"]

    assert reloaded.toggle_favorite_model("openai", "gpt-6.2-sol") == ["anthropic/claude-x", "local/a/b"]
    assert SettingsManager(str(project_dir), str(agent_dir)).get_favorite_models() == ["anthropic/claude-x", "local/a/b"]


def test_favorite_model_toggle_writes_once_and_rejects_invalid_identity(tmp_path) -> None:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    settings = SettingsManager(str(tmp_path / "project"), str(agent_dir))

    settings.toggle_favorite_model("openai", "gpt-6.2-sol")
    written_once = (agent_dir / "settings.json").read_text(encoding="utf-8")
    settings.toggle_favorite_model("openai", "gpt-6.2-sol")
    written_twice = (agent_dir / "settings.json").read_text(encoding="utf-8")
    assert json.loads(written_once)["favoriteModels"] == ["openai/gpt-6.2-sol"]
    assert json.loads(written_twice)["favoriteModels"] == []

    with pytest.raises(ValueError, match="Invalid favorite model identity"):
        settings.toggle_favorite_model("", "model")
    with pytest.raises(ValueError, match="Invalid favorite model identity"):
        settings.toggle_favorite_model("provider", "   ")


def test_favorite_model_limit_is_24_with_an_actionable_error() -> None:
    from one.core.settings_manager import FAVORITE_MODEL_LIMIT

    settings = SettingsManager.in_memory()
    models = [f"provider/model-{index}" for index in range(FAVORITE_MODEL_LIMIT)]
    assert FAVORITE_MODEL_LIMIT == 24
    for identity in models[: FAVORITE_MODEL_LIMIT - 1]:
        settings.toggle_favorite_model(*identity.split("/", 1))
    settings.toggle_favorite_model("provider", "model-23")
    assert len(settings.get_favorite_models()) == FAVORITE_MODEL_LIMIT

    with pytest.raises(ValueError, match="Favorite model limit is 24; remove one first"):
        settings.toggle_favorite_model("provider", "model-24")
    assert len(settings.get_favorite_models()) == FAVORITE_MODEL_LIMIT

    with pytest.raises(ValueError, match="Favorite model limit is 24; remove one first"):
        settings.set_favorite_models(models + ["provider/model-24"])
    assert settings.set_favorite_models(["z/z", "a/a", "a/a"]) == ["a/a", "z/z"]


def test_favorite_models_survive_a_malformed_global_settings_file_without_writing(tmp_path) -> None:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "settings.json").write_text("{not json", encoding="utf-8")
    settings = SettingsManager(str(tmp_path / "project"), str(agent_dir))

    with pytest.raises(RuntimeError, match="global settings file is malformed"):
        settings.toggle_favorite_model("openai", "gpt-6.2-sol")
    with pytest.raises(RuntimeError, match="global settings file is malformed"):
        settings.set_favorite_models(["openai/gpt-6.2-sol"])
    assert (agent_dir / "settings.json").read_text(encoding="utf-8") == "{not json"


def test_in_memory_and_read_only_favorite_toggles_do_not_write_files(tmp_path) -> None:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "settings.json").write_text(json.dumps({"theme": "hacker"}), encoding="utf-8")

    read_only = SettingsManager.read_only(str(tmp_path / "project"), str(agent_dir))
    assert read_only.toggle_favorite_model("openai", "gpt-6.2-sol") == ["openai/gpt-6.2-sol"]
    assert read_only.get_favorite_models() == ["openai/gpt-6.2-sol"]
    assert json.loads((agent_dir / "settings.json").read_text(encoding="utf-8")) == {"theme": "hacker"}

    in_memory = SettingsManager.in_memory()
    assert in_memory.toggle_favorite_model("openai", "gpt-6.2-sol") == ["openai/gpt-6.2-sol"]
    assert in_memory.get_favorite_models() == ["openai/gpt-6.2-sol"]


def test_favorite_models_are_not_read_from_the_project_layer_for_persistence(tmp_path) -> None:
    """A repository cannot inject favorites into the user's persisted list."""
    agent_dir = tmp_path / "agent"
    project_dir = tmp_path / "project"
    agent_dir.mkdir()
    project_dir.mkdir()
    (project_dir / ".one").mkdir()
    (project_dir / ".one" / "settings.json").write_text(
        json.dumps({"favoriteModels": ["project/model"]}), encoding="utf-8"
    )

    settings = SettingsManager(str(project_dir), str(agent_dir))
    assert settings.get_favorite_models() == ["project/model"]
    settings.toggle_favorite_model("openai", "gpt-6.2-sol")
    global_data = json.loads((agent_dir / "settings.json").read_text(encoding="utf-8"))
    assert global_data["favoriteModels"] == ["openai/gpt-6.2-sol", "project/model"]
    assert json.loads((project_dir / ".one" / "settings.json").read_text(encoding="utf-8")) == {
        "favoriteModels": ["project/model"]
    }


def test_set_config_value_rejects_an_unusable_web_connect_user_agent(tmp_path) -> None:
    """A rejected User-Agent fails at write time instead of persisting a broken tool."""
    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / "settings.json"
    settings = SettingsManager(str(agent), str(agent))
    for bad in ("", "   ", "MyAgent/1.0\r\nX-Injected: 1", "a" * 513, 5):
        with pytest.raises(ValueError, match="userAgent"):
            settings.set_config_value("webConnect.userAgent", bad)
    assert not path.exists()
    settings.set_config_value("webConnect.userAgent", "  MyAgent/1.0  ")
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert persisted["webConnect"]["userAgent"] == "MyAgent/1.0"
    assert settings.get_web_connect_settings()["userAgent"] == "MyAgent/1.0"


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        # The exact parent writes from issue #137: previously exit 0 and a file
        # the getters then rejected.
        ("webConnect", {"userAgent": "bad\r\ninject", "maxRedirects": -5}, "webConnect"),
        ("webConnect", {"maxRedirects": -5}, "maxRedirects must be a non-negative integer"),
        ("webConnect", {"timeoutSec": 0}, "timeoutSec must be a positive finite number"),
        ("webConnect", {"maxResponseBytes": 0}, "maxResponseBytes must be a positive integer"),
        ("webConnect", {"maxOutputChars": False}, "maxOutputChars"),
        ("webConnect", {"extractMainContent": 1}, "extractMainContent must be a boolean"),
        ("webConnect", {"userAgent": "MyAgent/1.0\r\nX-Injected: 1"}, "userAgent"),
        ("generation", {"maxOutputTokens": 0}, "generation.maxOutputTokens must be a positive integer"),
        ("generation", {"maxOutputTokens": 1, "defaultTopP": 1.5}, "top_p must be between 0.0 and 1.0"),
        ("generation", {"maxOutputTokens": 1, "defaultTopK": 1.5}, "top_k must be a whole number"),
        ("context", {"policy": "nonsense"}, "context.policy must be 'endpoint-max' or 'provider-default'"),
        ("askUser", {"timeoutSec": -1}, "askUser.timeoutSec must be an integer >= 0"),
        ("providers", {"timeoutSec": 9}, "providers.timeoutSec must be an integer >= 10"),
        ("runBudget", {"maxTokens": -1}, "runBudget.maxTokens must be a non-negative integer"),
        ("presets", {"overrides": {"Bad ID": {}}}, "Invalid preset ID"),
        # A leaf write is validated through the same rule as its parent.
        ("webConnect.maxRedirects", -5, "maxRedirects must be a non-negative integer"),
        ("generation.defaultTopP", "0.5", "top_p must be a number from 0.0 to 1.0"),
        ("askUser.timeoutSec", -1, "askUser.timeoutSec"),
        ("providers.timeoutSec", "300", "providers.timeoutSec"),
    ],
)
def test_set_config_value_validates_parent_and_leaf_writes(
    tmp_path: Path, key: str, value: object, message: str
) -> None:
    """Validation belongs to the setting, not to the exact dotted key typed (#137)."""
    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / "settings.json"
    settings = SettingsManager(str(agent), str(agent))
    with pytest.raises(ValueError, match=message):
        settings.set_config_value(key, value)
    # Nothing persisted and nothing mutated in memory: no half-written file, and
    # a fresh manager still reads the defaults.
    assert not path.exists()
    # Assert on the RAW layer, not through a getter: a getter normalizes an
    # invalid stored value to the default, so a getter-only assertion would pass
    # even if the rejected value had been persisted (#137 review m1).
    assert settings.get_global_settings() == SettingsManager(str(agent), str(agent)).get_global_settings()
    assert "context" not in settings._global or "policy" not in settings._global["context"]
    assert "generation" not in settings._global or "maxOutputTokens" not in settings._global["generation"]
    assert "webConnect" not in settings._global or "maxRedirects" not in settings._global["webConnect"]
    assert settings.get_web_connect_settings()["maxRedirects"] == 5
    assert settings.get_generation_max_output_tokens() == 16_384
    assert settings.get_context_policy() == "endpoint-max"
    assert SettingsManager(str(agent), str(agent)).get_context_policy() == "endpoint-max"


def test_set_config_value_rejection_rolls_back_layers_and_keeps_the_file(tmp_path: Path) -> None:
    """A rejected write leaves the stored layer and the file exactly as they were."""
    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / "settings.json"
    original = {"webConnect": {"maxRedirects": 2}, "theme": "hacker"}
    path.write_text(json.dumps(original), encoding="utf-8")
    settings = SettingsManager(str(agent), str(agent))
    # Raw text comparison: `get_global_settings()` merges defaults, so it would
    # hide a persisted `maxRedirects: -1` (#137 review m1).
    before_raw = path.read_text(encoding="utf-8")
    before_layer = json.dumps(settings._global, sort_keys=True)
    with pytest.raises(ValueError, match="maxRedirects"):
        settings.set_config_value("webConnect", {"maxRedirects": -1, "timeoutSec": 3})
    assert json.loads(path.read_text(encoding="utf-8")) == original
    assert path.read_text(encoding="utf-8") == before_raw
    assert json.dumps(settings._global, sort_keys=True) == before_layer
    assert settings.get_web_connect_settings()["maxRedirects"] == 2


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("webConnect", {"maxRedirects": 0, "timeoutSec": 1.5}, {"maxRedirects": 0, "timeoutSec": 1.5}),
        ("context", {"policy": "provider-default"}, {"policy": "provider-default"}),
        ("generation", {"maxOutputTokens": 32_768}, {"maxOutputTokens": 32_768}),
        ("generation", {"maxOutputTokens": 1, "defaultTopP": 0.95, "defaultTopK": 0},
         {"maxOutputTokens": 1, "defaultTopP": 0.95, "defaultTopK": 0}),
        ("providers", {"timeoutSec": 10}, {"timeoutSec": 10}),
        ("askUser", {"timeoutSec": 0}, {"timeoutSec": 0}),
        ("runBudget", {"maxTokens": 1000}, {"maxTokens": 1000}),
    ],
)
def test_set_config_value_accepts_valid_parent_writes(
    tmp_path: Path, key: str, value: object, expected: dict
) -> None:
    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / "settings.json"
    settings = SettingsManager(str(agent), str(agent))
    settings.set_config_value(key, value)
    assert json.loads(path.read_text(encoding="utf-8"))[key.split(".")[0]] == expected
    merged = SettingsManager(str(agent), str(agent)).merged()[key.split(".")[0]]
    assert all(merged[name] == item for name, item in expected.items())


def test_validate_config_value_is_the_shared_normalizing_validator(tmp_path: Path) -> None:
    """The public validator normalizes, names the key, and mutates nothing."""
    agent = tmp_path / "agent"
    agent.mkdir()
    settings = SettingsManager(str(agent), str(agent))
    assert settings.validate_config_value("webConnect.userAgent", "  MyAgent/1.0  ") == "MyAgent/1.0"
    assert settings.validate_config_value("generation.maxOutputTokens", 32_768) == 32_768
    assert settings.validate_config_value("context.policy", "provider-default") == "provider-default"
    # An unvalidated open key keeps its value unchanged.
    assert settings.validate_config_value("theme", "dark") == "dark"
    with pytest.raises(ValueError, match="webConnect.maxRedirects"):
        settings.validate_config_value("webConnect", {"maxRedirects": -1})
    assert not (agent / "settings.json").exists()
    assert settings.get_web_connect_settings()["maxRedirects"] == 5
    with pytest.raises(ValueError, match="Invalid config key segment"):
        settings.validate_config_value("bad key", 1)
    assert settings.validate_config_value("subagents.timeoutSec", 900) == 900


def test_open_ended_groups_stay_unvalidated_on_write(tmp_path: Path) -> None:
    """Documented boundary: getters normalize these today, so writes stay permissive."""
    settings = SettingsManager.in_memory({})
    settings.set_config_value("compaction.minKeptMessages", True)
    settings.set_config_value("tools.maxSteps", 0)
    settings.set_config_value("tui.infoPanel", "anywhere")
    settings.set_config_value("mcpServers.demo", {"command": "true"})
    settings.set_config_value("providerProfiles.chatgpt", {"experimentalStableSessionId": False})
    settings.set_config_value("thinkingBudgets.custom", {"arbitrary": 1})
    assert settings.get_effective_compaction_min_kept_messages() == 8
    assert settings.get_tool_max_steps() == 0
    assert settings.get_tui_info_panel() == "top"


def test_subagents_timeout_alias_write_still_validates_and_persists_both_names(tmp_path: Path) -> None:
    """The alias behavior of ``subagents.timeoutSec`` is unchanged by #137."""
    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / "settings.json"
    settings = SettingsManager(str(agent), str(agent))
    settings.set_config_value("subagents.timeoutSec", 900)
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert persisted["subagents"] == {"timeoutSec": 900, "idleTimeoutSec": 900}
    assert settings.get_subagents_idle_timeout_sec() == 900
    assert SettingsManager(str(agent), str(agent)).get_subagents_idle_timeout_sec() == 900


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        # A 400-digit int makes ``math.isfinite()`` raise OverflowError, and
        # ``1e999``/``-1e999`` are non-finite floats.  Every one of them must
        # arrive as a ValueError naming the setting (#137 review C1).
        ("webConnect.timeoutSec", int("9" * 400), "webConnect.timeoutSec must be a positive finite number"),
        ("webConnect.timeoutSec", 1e999, "webConnect.timeoutSec must be a positive finite number"),
        ("webConnect.timeoutSec", -1e999, "webConnect.timeoutSec must be a positive finite number"),
        ("webConnect", {"timeoutSec": int("9" * 400)}, "webConnect.timeoutSec must be a positive finite number"),
        ("webConnect", {"maxResponseBytes": 1e999}, "webConnect.maxResponseBytes must be a positive integer"),
        ("webConnect", {"timeoutSec": float("inf")}, "webConnect.timeoutSec must be a positive finite number"),
        # ``normalize_top_p()`` calls ``float(value)``: OverflowError for a huge int.
        ("generation.defaultTopP", int("9" * 400), "generation.defaultTopP"),
        ("generation.defaultTopP", 1e999, "top_p must be between 0.0 and 1.0"),
        ("generation.defaultTopK", int("9" * 400), "generation.defaultTopK"),
        ("generation", {"maxOutputTokens": 1, "defaultTopP": int("9" * 400)}, "generation.defaultTopP"),
    ],
)
def test_set_config_value_rejects_non_finite_numbers_as_value_error(
    tmp_path: Path, key: str, value: object, message: str
) -> None:
    """No validator on this surface may raise anything but ValueError (#137 review C1)."""
    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / "settings.json"
    settings = SettingsManager(str(agent), str(agent))
    with pytest.raises(ValueError, match=message):
        settings.set_config_value(key, value)
    # The live manager stays usable: the rejected value never reached a layer, so
    # the getter keeps returning the sane default for the whole session.
    assert not path.exists()
    assert settings.get_web_connect_settings()["timeoutSec"] == 15
    assert settings.get_default_top_p() is None
    assert settings.get_default_top_k() is None
    assert settings.get_run_limits().max_tokens == 0
    # And a later valid write through the same manager still works.
    settings.set_config_value("webConnect.timeoutSec", 30)
    assert settings.get_web_connect_settings()["timeoutSec"] == 30


def test_set_config_value_rollback_survives_a_validator_that_raises_overflow_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even a buggy validator cannot leave a poisoned layer behind (#137 review C1)."""
    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / "settings.json"
    path.write_text(json.dumps({"webConnect": {"maxRedirects": 2}}), encoding="utf-8")
    settings = SettingsManager(str(agent), str(agent))

    def broken_failure(_settings: dict, _validated: list) -> None:
        raise OverflowError("simulated validator bug")

    monkeypatch.setattr(SettingsManager, "_first_config_failure", staticmethod(broken_failure))
    with pytest.raises(OverflowError, match="simulated validator bug"):
        settings.set_config_value("webConnect.maxRedirects", 7)
    assert json.loads(path.read_text(encoding="utf-8")) == {"webConnect": {"maxRedirects": 2}}
    assert settings._global == {"webConnect": {"maxRedirects": 2}}
    assert settings.get_web_connect_settings()["maxRedirects"] == 2


def test_parent_write_persists_the_normalized_subtree(tmp_path: Path) -> None:
    """A parent write persists what the getter would return, not the raw text (#137 review M3)."""
    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / "settings.json"
    settings = SettingsManager(str(agent), str(agent))
    settings.set_config_value("webConnect", {"userAgent": "  MyAgent/1.0  ", "maxRedirects": 2})
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert persisted["webConnect"] == {"userAgent": "MyAgent/1.0", "maxRedirects": 2}
    # The file equals the validated group for the keys the user wrote.
    validated = settings.get_web_connect_settings()
    assert {name: validated[name] for name in persisted["webConnect"]} == persisted["webConnect"]
    # A leaf write of the same value persists the same bytes.
    leaf_agent = tmp_path / "leaf"
    leaf_agent.mkdir()
    leaf_path = leaf_agent / "settings.json"
    SettingsManager(str(leaf_agent), str(leaf_agent)).set_config_value("webConnect.userAgent", "  MyAgent/1.0  ")
    assert json.loads(leaf_path.read_text(encoding="utf-8"))["webConnect"]["userAgent"] == "MyAgent/1.0"


def test_parent_write_does_not_freeze_derived_defaults(tmp_path: Path) -> None:
    """Normalization must not write the version-tracked User-Agent default to disk."""
    from one.config import default_web_connect_user_agent

    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / "settings.json"
    settings = SettingsManager(str(agent), str(agent))
    settings.set_config_value("webConnect", {"maxRedirects": 0})
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert persisted["webConnect"] == {"maxRedirects": 0}
    assert settings.get_web_connect_settings()["userAgent"] == default_web_connect_user_agent()


def test_invalid_project_layer_names_its_scope_and_remains_repairable(tmp_path: Path) -> None:
    """A bad project value blocks an unrelated write, names its file, and is repairable (#137 review M1)."""
    agent = tmp_path / "agent"
    project = tmp_path / "project"
    agent.mkdir()
    (project / ".one").mkdir(parents=True)
    project_path = project / ".one" / "settings.json"
    project_path.write_text(json.dumps({"webConnect": {"maxRedirects": -5}}), encoding="utf-8")
    global_path = agent / "settings.json"

    settings = SettingsManager(str(project), str(agent))
    # (a) An unrelated valid global write is still rejected — the effective
    # settings the getters read must be valid — but the message names the scope,
    # the real key and the file the user did not touch here.
    with pytest.raises(ValueError) as excinfo:
        settings.set_config_value("webConnect.maxResponseBytes", 100)
    message = str(excinfo.value)
    assert "project settings: webConnect.maxRedirects must be a non-negative integer" in message
    assert str(project_path) in message
    assert not global_path.exists()
    assert json.loads(project_path.read_text(encoding="utf-8")) == {"webConnect": {"maxRedirects": -5}}

    # (b) The repair write of the offending leaf is accepted and lands in the
    # layer that held the bad value, because that is the only layer whose write
    # can make the merged settings valid.
    assert settings.set_config_value("webConnect.maxRedirects", 3) == "project"
    assert json.loads(project_path.read_text(encoding="utf-8")) == {"webConnect": {"maxRedirects": 3}}
    assert not global_path.exists()
    assert settings.get_web_connect_settings()["maxRedirects"] == 3
    assert SettingsManager(str(project), str(agent)).get_web_connect_settings()["maxRedirects"] == 3
    # The previously blocked unrelated write now succeeds.
    assert settings.set_config_value("webConnect.maxResponseBytes", 100) == "global"
    assert settings.get_web_connect_settings()["maxResponseBytes"] == 100


def test_invalid_project_run_budget_names_its_scope_and_remains_repairable(tmp_path: Path) -> None:
    """The same scope/repair rule applies to ``runBudget`` (#137 review M1)."""
    agent = tmp_path / "agent"
    project = tmp_path / "project"
    agent.mkdir()
    (project / ".one").mkdir(parents=True)
    project_path = project / ".one" / "settings.json"
    project_path.write_text(json.dumps({"runBudget": {"maxTokens": -1}}), encoding="utf-8")
    global_path = agent / "settings.json"

    settings = SettingsManager(str(project), str(agent))
    # (a) An unrelated valid write under the same group cannot make the effective
    # budget valid, so it is rejected with the offending scope, key and file named.
    with pytest.raises(ValueError) as excinfo:
        settings.set_config_value("runBudget.maxTimeSec", 60)
    message = str(excinfo.value)
    assert "project settings: runBudget.maxTokens must be a non-negative integer" in message
    assert str(project_path) in message
    assert not global_path.exists()
    assert json.loads(project_path.read_text(encoding="utf-8")) == {"runBudget": {"maxTokens": -1}}
    with pytest.raises(ValueError, match="project settings: runBudget.maxTokens"):
        settings.get_run_limits()

    assert settings.set_config_value("runBudget.maxTokens", 1000) == "project"
    assert json.loads(project_path.read_text(encoding="utf-8")) == {"runBudget": {"maxTokens": 1000}}
    assert settings.get_run_limits().max_tokens == 1000


def test_invalid_global_layer_is_not_repaired_into_the_project_file(tmp_path: Path) -> None:
    """A bad global value never writes project settings: the repair goes global."""
    agent = tmp_path / "agent"
    project = tmp_path / "project"
    agent.mkdir()
    (project / ".one").mkdir(parents=True)
    global_path = agent / "settings.json"
    global_path.write_text(json.dumps({"webConnect": {"maxRedirects": -5}}), encoding="utf-8")
    project_path = project / ".one" / "settings.json"

    settings = SettingsManager(str(project), str(agent))
    with pytest.raises(ValueError) as excinfo:
        settings.set_config_value("webConnect.maxResponseBytes", 100)
    assert "global settings: webConnect.maxRedirects must be a non-negative integer" in str(excinfo.value)
    assert str(global_path) in str(excinfo.value)
    assert not project_path.exists()
    assert settings.set_config_value("webConnect.maxRedirects", 3) == "global"
    assert json.loads(global_path.read_text(encoding="utf-8"))["webConnect"]["maxRedirects"] == 3
    assert not project_path.exists()


@pytest.mark.parametrize(
    ("key", "message"),
    [
        # A key that descends through a validated scalar setting is rejected as a
        # key problem, and the message names the key the user actually typed
        # (#137 review m2).
        # ``webConnect.maxRedirects`` is validated as part of its group, so the
        # group rule fires and the message still names the typed key.
        (
            "webConnect.maxRedirects.extra",
            "webConnect.maxRedirects must be a non-negative integer (from the write to webConnect.maxRedirects.extra)",
        ),
        ("context.policy.deeper", "Invalid config key: context.policy is a setting, not an object"),
        ("webConnect.userAgent.deeper", "Invalid config key: webConnect.userAgent is a setting, not an object"),
        # Empty segments used to collapse silently.
        ("webConnect..maxRedirects", "Invalid config key segment: 'webConnect..maxRedirects' has an empty segment"),
        (".theme", "has an empty segment"),
        ("theme.", "has an empty segment"),
    ],
)
def test_config_key_rejects_deep_and_empty_segments(tmp_path: Path, key: str, message: str) -> None:
    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / "settings.json"
    settings = SettingsManager(str(agent), str(agent))
    with pytest.raises(ValueError, match=re.escape(message)):
        settings.set_config_value(key, 1)
    with pytest.raises(ValueError, match=re.escape(message)):
        settings.validate_config_value(key, 1)
    assert not path.exists()
    assert settings.get_web_connect_settings()["maxRedirects"] == 5
    assert settings.get_context_policy() == "endpoint-max"


def test_parse_config_value_text_is_the_one_raw_value_rule() -> None:
    """CLI, TUI and interactive share this helper; its rule lives in one place (#137 review C2/m4)."""
    from one.core.settings_manager import parse_config_value_text

    settings = SettingsManager.in_memory({})
    # JSON keeps working exactly as before.
    assert parse_config_value_text(settings, "theme", '"dark"') == "dark"
    assert parse_config_value_text(settings, "tools.maxSteps", "9") == 9
    assert parse_config_value_text(settings, "webConnect", '{"maxRedirects": 2}') == {"maxRedirects": 2}
    # Bare text stays a string for a key whose default is a string.
    assert parse_config_value_text(settings, "theme", "dark") == "dark"
    assert parse_config_value_text(settings, "context.policy", "provider-default") == "provider-default"
    # Bare text for a numeric/boolean key is a usage error naming the key once.
    with pytest.raises(ValueError) as excinfo:
        parse_config_value_text(settings, "webConnect.maxRedirects", "not-a-number")
    assert str(excinfo.value) == "webConnect.maxRedirects requires a JSON value (number, boolean, string or object)"
    with pytest.raises(ValueError, match="providers.timeoutSec requires a JSON value"):
        parse_config_value_text(settings, "providers.timeoutSec", "soon")
    # A duck-typed settings double without the shared validator keeps the old behavior.
    class _Legacy:
        pass

    assert parse_config_value_text(_Legacy(), "anything", "plain text") == "plain text"


def test_invalid_global_run_budget_shadowed_by_project_blocks_an_unrelated_write(tmp_path: Path) -> None:
    """A layer the merged view hides is still checked, because `get_run_limits` checks it (#137 review P2).

    `get_run_limits()` validates every raw layer before merging, so a global
    `runBudget.maxTokens = -1` hidden behind a valid project `runBudget` merges
    cleanly and the old merged-only check accepted the write, while the getter the
    write was supposed to fix kept raising.  Accepting such a write leaves the
    setting unusable for the rest of the session.
    """
    agent = tmp_path / "agent"
    project = tmp_path / "project"
    agent.mkdir()
    (project / ".one").mkdir(parents=True)
    global_path = agent / "settings.json"
    project_path = project / ".one" / "settings.json"
    global_path.write_text(json.dumps({"runBudget": {"maxTokens": -1}}), encoding="utf-8")
    project_path.write_text(json.dumps({"runBudget": {"maxTokens": 100}}), encoding="utf-8")

    settings = SettingsManager(str(project), str(agent))
    # The merged view is valid-looking: the project layer shadows the bad global one.
    assert settings.merged()["runBudget"]["maxTokens"] == 100
    with pytest.raises(ValueError) as excinfo:
        settings.set_config_value("runBudget.maxTimeSec", 60)
    message = str(excinfo.value)
    assert "global settings: runBudget.maxTokens must be a non-negative integer" in message
    assert str(global_path) in message
    # Nothing was written, in either file.
    assert json.loads(global_path.read_text(encoding="utf-8")) == {"runBudget": {"maxTokens": -1}}
    assert json.loads(project_path.read_text(encoding="utf-8")) == {"runBudget": {"maxTokens": 100}}
    # The preview validator agrees with the setter, so no mode diverges.
    with pytest.raises(ValueError, match="global settings: runBudget.maxTokens"):
        settings.validate_config_value("runBudget.maxTimeSec", 60)
    with pytest.raises(ValueError, match="global settings: runBudget.maxTokens"):
        settings.get_run_limits()
    # Repairable: the write of the offending key lands in the layer that holds it.
    assert settings.set_config_value("runBudget.maxTokens", 1000) == "global"
    assert json.loads(global_path.read_text(encoding="utf-8")) == {"runBudget": {"maxTokens": 1000}}
    # The getter is usable again.  The effective value is the project one, which
    # shadows the repaired global value exactly as the settings merge always did.
    assert settings.get_run_limits().max_tokens == 100


def test_invalid_global_presets_shadowed_by_project_blocks_a_presets_write(tmp_path: Path) -> None:
    """The same per-layer rule covers `presets`, whose getter validates each scope (#137 review P2)."""
    agent = tmp_path / "agent"
    project = tmp_path / "project"
    agent.mkdir()
    (project / ".one").mkdir(parents=True)
    global_path = agent / "settings.json"
    project_path = project / ".one" / "settings.json"
    global_path.write_text(json.dumps({"presets": {"overrides": {"Bad ID": {}}}}), encoding="utf-8")
    project_path.write_text(json.dumps({"presets": {"overrides": {"explore": {"model": None}}}}), encoding="utf-8")

    settings = SettingsManager(str(project), str(agent))
    with pytest.raises(ValueError) as excinfo:
        settings.set_config_value("presets.overrides.readonly", {"model": None})
    message = str(excinfo.value)
    assert "global settings: Invalid preset ID" in message
    assert str(global_path) in message
    assert json.loads(global_path.read_text(encoding="utf-8")) == {"presets": {"overrides": {"Bad ID": {}}}}
    assert json.loads(project_path.read_text(encoding="utf-8")) == {
        "presets": {"overrides": {"explore": {"model": None}}}
    }
    assert settings.set_config_value("presets", {"overrides": {}}) == "global"
    assert settings.get_preset_overrides() == {"explore": {"model": None}}


def test_unrelated_write_is_blocked_only_for_settings_validated_per_layer(tmp_path: Path) -> None:
    """`webConnect` stays merged-validated, so a shadowed value there does not block writes (#137 review P2).

    `get_web_connect_settings()` validates the merged settings, not each layer, so a
    global value shadowed by a valid project value is a Doctor finding
    (`test_invalid_shadowed_values_and_effective_getters` in `tests/test_doctor_checks.py`)
    and not a reason to reject every write in the group.  The per-layer rule is
    limited to the settings whose getters validate layers.
    """
    agent = tmp_path / "agent"
    project = tmp_path / "project"
    agent.mkdir()
    (project / ".one").mkdir(parents=True)
    global_path = agent / "settings.json"
    project_path = project / ".one" / "settings.json"
    global_path.write_text(json.dumps({"webConnect": {"maxRedirects": -5}}), encoding="utf-8")
    project_path.write_text(json.dumps({"webConnect": {"maxRedirects": 5}}), encoding="utf-8")

    settings = SettingsManager(str(project), str(agent))
    assert settings.get_web_connect_settings()["maxRedirects"] == 5
    assert settings.set_config_value("webConnect.maxResponseBytes", 100) == "global"
    assert json.loads(global_path.read_text(encoding="utf-8")) == {
        "webConnect": {"maxRedirects": -5, "maxResponseBytes": 100}
    }
    assert settings.get_web_connect_settings()["maxResponseBytes"] == 100
    # The pre-existing bad global value is still repairable in its own layer.
    assert settings.set_config_value("webConnect.maxRedirects", 3) == "global"
    # The project value still wins the merge; what matters is that the global layer
    # no longer holds an unusable value a fresh manager would have to normalize.
    assert settings.get_web_connect_settings()["maxRedirects"] == 5
    assert SettingsManager(str(project), str(agent)).get_web_connect_settings()["maxRedirects"] == 5
    assert json.loads(global_path.read_text(encoding="utf-8"))["webConnect"]["maxRedirects"] == 3


def test_valid_layers_do_not_gain_new_write_restrictions(tmp_path: Path) -> None:
    """The per-layer rule adds no friction when no layer holds an invalid value (#137 review P2)."""
    agent = tmp_path / "agent"
    (agent / ".one").mkdir(parents=True)
    (agent / ".one" / "settings.json").write_text(
        json.dumps({"runBudget": {"maxTokens": 100}, "presets": {"overrides": {}}}), encoding="utf-8"
    )
    settings = SettingsManager(str(agent), str(agent))
    assert settings.set_config_value("runBudget.maxTimeSec", 30) == "global"
    assert settings.set_config_value("presets.overrides.explore", {"model": None}) == "global"
    assert settings.set_config_value("theme", "dark") == "global"
    assert settings.get_run_limits().max_tokens == 100
    assert settings.get_preset_overrides() == {"explore": {"model": None}}
    assert SettingsManager.in_memory({"runBudget": {"maxTokens": 500}}).set_config_value(
        "runBudget.maxTimeSec", 30
    ) == "global"


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("budget.maxTimeSec", 1e999, "budget.maxTimeSec must be a finite number"),
        ("budget.maxTimeSec", float("nan"), "budget.maxTimeSec must be a finite number"),
        ("budget.maxTokens", float("-inf"), "budget.maxTokens must be a finite number"),
        ("budget.maxTimeSec", "120", "budget.maxTimeSec must be a finite number"),
        ("budget.maxTokens", True, "budget.maxTokens must be a finite number"),
        ("budget", "nope", "budget must be an object"),
    ],
)
def test_set_config_value_rejects_an_unusable_legacy_budget(
    tmp_path: Path, key: str, value: object, message: str
) -> None:
    """`budget` had no write rule at all, so `1e999` persisted as `inf` (#137 review P3).

    ``get_budget_max_time_sec()`` converts with ``int()``, and ``int(inf)`` raises
    ``OverflowError`` — inside ``AgentSession._budget_exceeded()``, i.e. inside the model
    loop.  The setting now has a rule of its own, so the unusable value is refused before
    anything is persisted, and the shared preview validator agrees with the setter.
    """
    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / "settings.json"
    settings = SettingsManager(str(agent), str(agent))
    with pytest.raises(ValueError, match=re.escape(message)):
        settings.set_config_value(key, value)
    assert not path.exists()
    assert settings.get_budget_max_tokens() == 0
    assert settings.get_budget_max_time_sec() == 0
    with pytest.raises(ValueError, match=re.escape(message)):
        settings.validate_config_value(key, value)
    assert not path.exists()
    # The live manager stays usable for the rest of the session.
    assert settings.set_config_value("budget.maxTimeSec", 60) == "global"
    assert settings.get_budget_max_time_sec() == 60
    assert SettingsManager(str(agent), str(agent)).get_budget_max_time_sec() == 60


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("budget.maxTimeSec", 120, 120),
        ("budget.maxTimeSec", 12.5, 12),
        ("budget.maxTimeSec", None, 0),
        ("budget.maxTokens", 10 ** 400, 10 ** 400),
    ],
)
def test_legacy_budget_values_the_getter_could_already_use_stay_accepted(
    tmp_path: Path, key: str, value: object, expected: int
) -> None:
    """The new rule is the getter's own usability rule, not a stricter one (#137 review P3).

    ``budget`` was never a validated group, so floats, ``null`` and arbitrarily large
    integers were always accepted and ``int()`` handled them (a huge limit simply means
    "effectively no limit").  Refusing them would break existing configs; only a value
    ``int()`` could never convert is now rejected.
    """
    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / "settings.json"
    settings = SettingsManager(str(agent), str(agent))
    name = key.split(".")[1]
    assert settings.set_config_value(key, value) == "global"
    assert json.loads(path.read_text(encoding="utf-8"))["budget"] == {name: value}
    getter = f"get_budget_max_{'time_sec' if name == 'maxTimeSec' else 'tokens'}"
    fresh = SettingsManager(str(agent), str(agent))
    assert getattr(fresh, getter)() == expected
    assert getattr(settings, getter)() == expected


def test_legacy_budget_unknown_key_stays_a_doctor_finding_not_a_write_rejection(tmp_path: Path) -> None:
    """Unknown keys in `budget` keep the same treatment as unknown keys in `webConnect` (#137 review P3)."""
    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / "settings.json"
    settings = SettingsManager(str(agent), str(agent))
    assert settings.set_config_value("budget", {"maxTokens": 1, "canary": 1}) == "global"
    assert json.loads(path.read_text(encoding="utf-8"))["budget"] == {"maxTokens": 1, "canary": 1}
    assert settings.get_budget_max_tokens() == 1
    assert SettingsManager(str(agent), str(agent)).get_default_top_p() is None


def test_invalid_global_legacy_budget_shadowed_by_project_does_not_block_a_write(tmp_path: Path) -> None:
    """`budget` is validated against the merged settings only, exactly like `webConnect` (#137 review P2).

    ``get_budget_settings()`` reads the merged settings and never validates a raw layer, so
    a global value the project layer shadows is a Doctor concern, not a reason to reject
    every other write in the group.  The group stays out of ``_PER_LAYER_VALIDATED_SETTINGS``.
    """
    agent = tmp_path / "agent"
    project = tmp_path / "project"
    agent.mkdir()
    (project / ".one").mkdir(parents=True)
    global_path = agent / "settings.json"
    project_path = project / ".one" / "settings.json"
    global_path.write_text(json.dumps({"budget": {"maxTimeSec": 1e999}}), encoding="utf-8")
    project_path.write_text(json.dumps({"budget": {"maxTimeSec": 60}}), encoding="utf-8")

    settings = SettingsManager(str(project), str(agent))
    assert settings.get_budget_max_time_sec() == 60
    assert settings.set_config_value("budget.maxTokens", 1000) == "global"
    assert json.loads(global_path.read_text(encoding="utf-8"))["budget"]["maxTokens"] == 1000
    # The pre-existing bad global value is still repairable in its own layer.
    assert settings.set_config_value("budget.maxTimeSec", 30) == "global"
    assert json.loads(global_path.read_text(encoding="utf-8"))["budget"]["maxTimeSec"] == 30
    # The project value still wins the merge, exactly as the settings merge always did;
    # what matters is that the global layer no longer holds a value no getter can use.
    assert settings.get_budget_max_time_sec() == 60
    assert SettingsManager(str(project), str(agent)).get_budget_max_time_sec() == 60


def test_each_offending_layer_is_reported_as_its_own_defect(tmp_path: Path) -> None:
    """Two layers that break the same group differently are not one defect (#137 review P2 follow-up).

    The message used to repeat the single blamed rule for every offending layer, so a
    project ``runBudget.maxCostUsd = "oops"`` was reported as a ``maxTokens`` problem in
    both scopes.  Each layer now carries the failure message it actually produced.
    """
    agent = tmp_path / "agent"
    project = tmp_path / "project"
    agent.mkdir()
    (project / ".one").mkdir(parents=True)
    global_path = agent / "settings.json"
    project_path = project / ".one" / "settings.json"
    global_path.write_text(json.dumps({"runBudget": {"maxTokens": -1}}), encoding="utf-8")
    project_path.write_text(json.dumps({"runBudget": {"maxCostUsd": "oops"}}), encoding="utf-8")

    settings = SettingsManager(str(project), str(agent))
    with pytest.raises(ValueError) as excinfo:
        settings.set_config_value("runBudget.maxTimeSec", 60)
    message = str(excinfo.value)
    assert "global settings: runBudget.maxTokens must be a non-negative integer" in message
    assert "project settings: runBudget.maxCostUsd must be a non-negative finite number" in message
    assert "global settings: runBudget.maxCostUsd" not in message
    assert "project settings: runBudget.maxTokens" not in message
    assert str(global_path) in message and str(project_path) in message
    assert json.loads(global_path.read_text(encoding="utf-8")) == {"runBudget": {"maxTokens": -1}}
    assert json.loads(project_path.read_text(encoding="utf-8")) == {"runBudget": {"maxCostUsd": "oops"}}
    with pytest.raises(ValueError) as preview:
        settings.validate_config_value("runBudget.maxTimeSec", 60)
    assert str(preview.value) == message


def test_a_layer_that_does_not_name_the_setting_is_not_an_offender(tmp_path: Path) -> None:
    """An empty layer holds no value, so it cannot be blamed for a rejected write (#137 review P2 follow-up).

    ``get_run_limits``/``get_preset_overrides`` validate a scope only when it names the
    setting.  Offender detection has to use the same presence rule: validating a layer that
    merely lacks the key invents a failure ("generation must be an object") and then offers
    a repair write into a layer that holds nothing.
    """
    agent = tmp_path / "agent"
    (agent / ".one").mkdir(parents=True)
    settings = SettingsManager(str(agent), str(agent))
    with pytest.raises(ValueError) as excinfo:
        settings.set_config_value("generation", {"maxOutputTokens": 0})
    message = str(excinfo.value)
    assert "generation.maxOutputTokens must be a positive integer" in message
    assert "the write to generation replaced generation.maxOutputTokens" in message
    assert "fix it in" not in message
    assert "settings:" not in message
    assert not (agent / ".one" / "settings.json").exists()
    assert settings.get_generation_max_output_tokens() == 16_384
