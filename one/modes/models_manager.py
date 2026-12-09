"""TUI Models manager: list, add, edit, delete model configurations.

The screen only talks to the runtime through ``models_registry_operation`` (in
process) or ``TuiSessionView`` facade commands (detached).  API keys are sent to
the service and written to ``auth.json``; they are never rendered back.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from typing import Any

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static
from textual.widgets.option_list import Option

from one.core.models_manager import models_registry_operation
from one.core.sampling import normalize_top_k, normalize_top_p
from one.core.temperature import normalize_temperature
from one.providers.registry import supported_provider_names

_LOCAL_PROVIDERS = frozenset({"ollama", "llama.cpp", "strata"})

# Declared sampling capability.  A single Select keeps the states unambiguous:
# the runtime treats a non-empty declaration as authoritative, so two
# independent checkboxes could silently disable a parameter the adapter
# supports.  ``none`` means "no declaration" and is stored as key absence.
_CAPABILITY_OPTIONS = [
    ("Provider decides (no declaration)", "none"),
    ("top_p only", "top_p"),
    ("top_k only", "top_k"),
    ("top_p + top_k", "top_p,top_k"),
]


def _value(item: Any, name: str, default: Any = None) -> Any:
    return item.get(name, default) if isinstance(item, dict) else getattr(item, name, default)


def _is_detached(session: Any) -> bool:
    return callable(getattr(session, "model_entries", None))


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _capability_value(entry: Any) -> str:
    declared = {str(name) for name in (_value(entry, "supportedParameters", ()) or ())}
    found = [name for name in ("top_p", "top_k") if name in declared]
    return ",".join(found) or "none"


def _parse_top_p(text: str) -> float | None:
    raw = text.strip()
    if not raw:
        return None
    try:
        return normalize_top_p(float(raw))
    except ValueError as exc:
        raise ValueError(f"top_p: {exc}") from exc


def _parse_temperature(text: str) -> float | None:
    raw = text.strip()
    if not raw:
        return None
    try:
        return normalize_temperature(float(raw))
    except ValueError as exc:
        raise ValueError(f"temperature: {exc}") from exc


def _parse_top_k(text: str) -> int | None:
    raw = text.strip()
    if not raw:
        return None
    if not raw.isdigit():
        raise ValueError("top_k must be a whole number from 0 to 1000000.")
    return normalize_top_k(int(raw))


def _parse_capability(value: Any) -> list[str] | None:
    if not isinstance(value, str) or not value or value == "none":
        return None
    return [name for name in value.split(",") if name]


async def _entries(session: Any) -> list[dict[str, Any]]:
    if _is_detached(session):
        return await session.model_entries()
    result = await models_registry_operation(session, "models_entries", {})
    entries = result.get("entries")
    return [dict(item) for item in entries] if isinstance(entries, list) else []


async def _operation(session: Any, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
    if _is_detached(session):
        try:
            result = await session.ui(operation, **payload, epoch=session.epoch)
        except Exception:  # pragma: no cover - facade transport errors
            return {"ok": False, "error": "The runtime rejected the model change. Retry or restart the TUI."}
        finally:
            session.invalidate_model_cache()
        return result if isinstance(result, dict) else {"ok": False, "error": "Empty runtime reply."}
    return await models_registry_operation(session, operation, payload)


class _ConfirmDelete(ModalScreen[bool]):
    """Small yes/no confirmation for destructive model removal."""

    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    _ConfirmDelete { align: center middle; background: $background 75%; }
    #confirm-delete { width: 60; max-width: 90%; height: auto; padding: 1 2;
        border: round $error; background: $panel; color: $foreground; }
    #confirm-delete Static { height: auto; }
    #confirm-delete-actions { height: 3; margin-top: 1; }
    #confirm-delete-actions Button { width: 1fr; }
    """

    def __init__(self, label: str) -> None:
        super().__init__()
        self.label = label

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-delete"):
            yield Static(f"Delete {self.label}?", markup=False)
            yield Static("Builtin models are hidden permanently (a disabled tombstone is written).", markup=False)
            with Horizontal(id="confirm-delete-actions"):
                yield Button("Delete", id="confirm-delete-yes", variant="error")
                yield Button("Cancel", id="confirm-delete-no")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id == "confirm-delete-yes")

    def action_cancel(self) -> None:
        self.dismiss(False)


class ModelEditor(ModalScreen[bool]):
    """Add or edit one model.  Blank API key keeps the stored provider key."""

    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ModelEditor { align: center middle; background: $background 75%; }
    #model-editor { width: 95%; max-width: 90; height: 90%; max-height: 34;
        padding: 0 1; border: round $primary; background: $panel; color: $foreground; }
    #model-editor-form { height: 1fr; min-height: 3; scrollbar-size: 1 1; }
    #model-editor-form > Static { height: auto; }
    #model-editor-form Input, #model-editor-form Select { width: 1fr; height: 3; min-height: 3; }
    #model-editor-message { height: auto; max-height: 5; overflow-y: auto; color: $foreground; }
    #model-editor-message.error { color: $error; }
    #model-editor-actions { height: 3; min-height: 3; }
    #model-editor-actions Button { width: 1fr; min-width: 0; border: round $border;
        background: $panel; color: $foreground; }
    #model-editor-actions Button.-primary { border: round $primary; color: $primary; }
    """

    def __init__(self, entry: Any | None = None, *, provider: str | None = None) -> None:
        super().__init__()
        self._entry = entry
        self._initial_provider = provider
        self._busy = False
        self._discovered: list[str] = []

    @property
    def editing(self) -> bool:
        return self._entry is not None

    def compose(self) -> ComposeResult:
        providers = sorted(supported_provider_names())
        current_provider = str(_value(self._entry, "provider", self._initial_provider or "openai"))
        if current_provider not in providers:
            providers.append(current_provider)
        with Vertical(id="model-editor"):
            title = "Add model"
            if self.editing:
                title = "Enable model" if _value(self._entry, "suppressed") else "Edit model"
            yield Static(title, id="model-editor-title", markup=False)
            with VerticalScroll(id="model-editor-form"):
                yield Static("Provider")
                yield Select([(name, name) for name in providers], value=current_provider, allow_blank=False, id="model-provider")
                yield Static("Model ID")
                yield Input(value=str(_value(self._entry, "id", "")), placeholder="Exact model ID served by the provider", id="model-id")
                yield Static("Base URL (optional; required for local servers)")
                yield Input(value=str(_value(self._entry, "storedUrl", "") or ""), placeholder="http://127.0.0.1:8080", id="model-url")
                with Horizontal(id="model-local-actions"):
                    yield Button("Fetch models", id="model-fetch")
                yield Select([], prompt="Fetched models (optional)", id="model-discovered", allow_blank=True)
                yield Static("Context window (optional; tokens; blank uses the catalog/provider value)")
                yield Input(value=str(_value(self._entry, "storedContextWindow", "") or ""), placeholder="e.g. 32768", id="model-context")
                yield Static("Temperature default (optional; 0.0–1.2, rounded to tenths; blank = no forced value)")
                yield Input(value=_text(_value(self._entry, "defaultTemperature")), placeholder="e.g. 0.5", id="model-temperature")
                yield Static("top_p default (optional; 0.0–1.0, not rounded; blank = no forced value)")
                yield Input(value=_text(_value(self._entry, "defaultTopP")), placeholder="e.g. 0.95", id="model-top-p")
                yield Static("top_k default (optional; whole number ≥ 0; blank = no forced value)")
                yield Input(value=_text(_value(self._entry, "defaultTopK")), placeholder="e.g. 20", id="model-top-k")
                yield Static("Sampling support declared for this model (runtime gating; separate from the defaults above)")
                yield Select(_CAPABILITY_OPTIONS, value=_capability_value(self._entry), allow_blank=False, id="model-capability")
                yield Static("API key (optional; stored per provider in auth.json and never shown again)")
                yield Input(password=True, placeholder="Leave blank to keep the current key" if self.editing else "Paste the provider API key", id="model-api-key")
                yield Static("A key applies to every model of this provider, not just this entry.")
                yield Checkbox("Reasoning model", value=bool(_value(self._entry, "reasoning", True)), id="model-reasoning")
                yield Checkbox("Image input", value=bool(_value(self._entry, "inputImage", False)), id="model-image")
                yield Checkbox("Set as default model", value=bool(_value(self._entry, "isDefault", False)), id="model-default")
            yield Static("", id="model-editor-message", markup=False)
            with Horizontal(id="model-editor-actions"):
                yield Button("Save", id="model-save", variant="primary")
                yield Button("Remove stored key", id="model-clear-key")
                yield Button("Cancel", id="model-cancel")

    def on_mount(self) -> None:
        self.query_one("#model-editor").border_title = "Models"
        self.query_one("#model-id", Input).focus()

    def _state(self) -> dict[str, Any]:
        select = self.query_one("#model-provider", Select)
        provider = select.value if isinstance(select.value, str) else ""
        context_text = self.query_one("#model-context", Input).value.strip()
        context_window: int | None = None
        if context_text:
            if not context_text.isdigit() or int(context_text) <= 0:
                raise ValueError("Context window must be a positive integer.")
            context_window = int(context_text)
        return {
            "provider": provider,
            "model": self.query_one("#model-id", Input).value.strip(),
            "url": self.query_one("#model-url", Input).value.strip(),
            "contextWindow": context_window,
            "defaultTemperature": _parse_temperature(self.query_one("#model-temperature", Input).value),
            "defaultTopP": _parse_top_p(self.query_one("#model-top-p", Input).value),
            "defaultTopK": _parse_top_k(self.query_one("#model-top-k", Input).value),
            "supportedParameters": _parse_capability(self.query_one("#model-capability", Select).value),
            "reasoning": bool(self.query_one("#model-reasoning", Checkbox).value),
            "inputImage": bool(self.query_one("#model-image", Checkbox).value),
            "apiKey": self.query_one("#model-api-key", Input).value,
            "clearKey": False,
            "makeDefault": bool(self.query_one("#model-default", Checkbox).value),
        }

    def _message(self, text: str, *, error: bool = False) -> None:
        message = self.query_one("#model-editor-message", Static)
        message.set_class(error, "error")
        message.update(text)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        for button in self.query("#model-editor-actions Button"):
            button.disabled = busy

    async def _submit(self, *, clear_key: bool = False) -> None:
        if self._busy:
            return
        try:
            payload = self._state()
        except ValueError as exc:
            self._message(str(exc), error=True)
            return
        if not payload["provider"]:
            self._message("Choose a provider.", error=True)
            return
        if not payload["model"]:
            self._message("Enter a model ID.", error=True)
            return
        payload["clearKey"] = clear_key
        if clear_key:
            # Clearing is explicit; never pair it with a typed key the user left over.
            payload["apiKey"] = ""
        self._set_busy(True)
        self._message("Saving…")
        try:
            result = await _operation(self.app.session, "models_save", payload)
        except Exception:
            result = {"ok": False, "error": "Unable to save the model. Check permissions and retry."}
        finally:
            if self.is_attached and self.is_mounted:
                self._set_busy(False)
        if not self.is_attached or not self.is_mounted:
            return
        if result.get("ok"):
            self.dismiss(True)
        else:
            self._message(str(result.get("error") or "Save failed."), error=True)

    async def _fetch(self) -> None:
        if self._busy:
            return
        try:
            payload = self._state()
        except ValueError as exc:
            self._message(str(exc), error=True)
            return
        if payload["provider"] not in _LOCAL_PROVIDERS:
            self._message("Fetching models is only available for ollama, llama.cpp, and strata.", error=True)
            return
        if not payload["url"]:
            self._message("Enter the server base URL first.", error=True)
            return
        self._set_busy(True)
        self._message("Fetching server models… (no downloads)")
        try:
            result = await _operation(
                self.app.session,
                "models_discover",
                {"provider": payload["provider"], "url": payload["url"]},
            )
        except Exception:
            result = {"ok": False, "error": "Unable to reach the server. Check the URL and retry."}
        finally:
            if self.is_attached and self.is_mounted:
                self._set_busy(False)
        if not self.is_attached or not self.is_mounted:
            return
        models = result.get("models") if result.get("ok") else None
        if not isinstance(models, list):
            self._message(str(result.get("error") or "No models returned."), error=True)
            return
        self._discovered = [str(name) for name in models]
        self.query_one("#model-discovered", Select).set_options(
            [(name, name) for name in self._discovered] or [("No models found", "", True)]
        )
        self._message(f"Found {len(self._discovered)} model(s). Select one or type an ID.")

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "model-discovered" and isinstance(event.value, str) and event.value:
            self.query_one("#model-id", Input).value = event.value

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "model-cancel":
            self.action_cancel()
        elif event.button.id == "model-fetch":
            self.run_worker(self._fetch(), exclusive=False)
        elif event.button.id == "model-save":
            self.run_worker(self._submit(), exclusive=False)
        elif event.button.id == "model-clear-key":
            self.run_worker(self._submit(clear_key=True), exclusive=False)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        if event.input.id in {
            "model-id", "model-context", "model-temperature", "model-top-p", "model-top-k", "model-api-key",
        }:
            self.run_worker(self._submit(), exclusive=False)

    def action_cancel(self) -> None:
        if self._busy:
            self._message("Saving; wait for it to finish.")
            return
        self.dismiss(False)


class ModelsManager(ModalScreen[bool]):
    """List and manage every registered model, including builtin tombstones."""

    BINDINGS = [("escape", "close", "Close")]
    DEFAULT_CSS = """
    ModelsManager { align: center middle; background: $background 75%; }
    #models-manager { width: 95%; max-width: 110; height: 88%; max-height: 36;
        padding: 0 1; border: round $primary; background: $panel; color: $foreground; }
    #models-manager-title { height: 1; color: $text-muted; }
    #models-filters { height: 3; margin: 1 0 0 0; }
    #models-search { width: 2fr; margin: 0 1 0 0; border: tall $border; }
    #models-provider { width: 1fr; min-width: 16; margin: 0; }
    #models-list { height: 1fr; min-height: 3; border: none; padding: 0;
        background: $panel; scrollbar-size: 1 1; }
    #models-list > .option-list--option { padding: 0 1; }
    #models-list > .option-list--option-highlighted { background: $primary 25%; text-style: bold; }
    #models-details { height: 4; padding: 0 1; border-top: solid $border; color: $text-muted; }
    #models-message { height: auto; max-height: 3; }
    #models-message.error { color: $error; }
    #models-actions { height: 3; min-height: 3; }
    #models-actions Button { width: 1fr; border: round $border; background: $panel; color: $foreground; }
    #models-actions Button.-primary { border: round $primary; color: $primary; }
    """

    def __init__(self, *, provider: str | None = None) -> None:
        super().__init__()
        self._provider_filter = provider or ""
        self._entries: list[dict[str, Any]] = []
        self._filtered: list[dict[str, Any]] = []
        self._busy = False

    def compose(self) -> ComposeResult:
        with Vertical(id="models-manager"):
            yield Static("", id="models-manager-title", markup=False)
            with Horizontal(id="models-filters"):
                yield Input(placeholder="Search models…", id="models-search")
                yield Select([("All providers", "")], value="", allow_blank=False, id="models-provider")
            yield OptionList(id="models-list", markup=False)
            yield Static("", id="models-details", markup=False)
            yield Static("", id="models-message", markup=False)
            with Horizontal(id="models-actions"):
                yield Button("Add model", id="models-add", variant="primary")
                yield Button("Edit", id="models-edit")
                yield Button("Delete", id="models-delete")
                yield Button("Set default", id="models-default")
                yield Button("Close", id="models-close")

    def on_mount(self) -> None:
        self.query_one("#models-manager").border_title = "Models"
        pairs = [("All providers", "")] + [
            (name, name) for name in sorted({str(_value(entry, "provider")) for entry in self._entries})
        ]
        self.query_one("#models-provider", Select).set_options(pairs)
        self.query_one("#models-search", Input).focus()
        self.call_after_refresh(self._reload)

    def _valid(self) -> bool:
        return self.is_attached and self.is_mounted

    def _message(self, text: str, *, error: bool = False) -> None:
        message = self.query_one("#models-message", Static)
        message.set_class(error, "error")
        message.update(text)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        for button in self.query("#models-actions Button"):
            button.disabled = busy and button.id not in {"models-close"}

    async def _reload(self) -> None:
        if self._busy or not self._valid():
            return
        self._set_busy(True)
        try:
            entries = await _entries(self.app.session)
        except Exception:
            entries = []
            self._message("Unable to load models. Retry or restart the TUI.", error=True)
        finally:
            if self._valid():
                self._set_busy(False)
        if not self._valid():
            return
        self._entries = [dict(entry) for entry in entries]
        providers = sorted({str(_value(entry, "provider")) for entry in self._entries})
        self.query_one("#models-provider", Select).set_options(
            [("All providers", "")] + [(name, name) for name in providers]
        )
        self._refresh_list()

    def _refresh_list(self) -> None:
        query = self.query_one("#models-search", Input).value.casefold().split()
        provider = self.query_one("#models-provider", Select).value
        self._filtered = [
            entry for entry in self._entries
            if (not provider or _value(entry, "provider") == provider)
            and all(
                token in " ".join(
                    str(_value(entry, key, "")) for key in ("provider", "id", "url")
                ).casefold()
                for token in query
            )
        ]
        options: list[Option] = []
        for entry in self._filtered:
            marks = []
            if _value(entry, "isCurrent"):
                marks.append("●")
            if _value(entry, "isDefault"):
                marks.append("D")
            if _value(entry, "suppressed"):
                marks.append("disabled")
            elif _value(entry, "builtin"):
                marks.append("builtin")
            elif _value(entry, "persisted"):
                marks.append("models.json")
            suffix = f"  [{' '.join(marks)}]" if marks else ""
            options.append(
                Option(f"{_value(entry, 'provider')}/{_value(entry, 'id')}{suffix}")
            )
        listing = self.query_one("#models-list", OptionList)
        listing.set_options(options or [Option("No models configured", disabled=True)])
        if self._filtered:
            listing.highlighted = 0
        self.query_one("#models-manager-title", Static).update(
            f"{len(self._filtered)} / {len(self._entries)} models"
        )
        self._details()

    def _selected(self) -> dict[str, Any] | None:
        if not self._filtered:
            return None
        listing = self.query_one("#models-list", OptionList)
        index = listing.highlighted if listing.highlighted is not None else 0
        return self._filtered[min(index, len(self._filtered) - 1)]

    def _details(self) -> None:
        entry = self._selected()
        if entry is None:
            self.query_one("#models-details", Static).update("Add a model to get started.")
            return
        context = _value(entry, "contextWindow")
        auth = "configured" if _value(entry, "authConfigured") else (
            "required" if _value(entry, "requiresApiKey") else "not required"
        )
        top_p = _value(entry, "defaultTopP")
        top_k = _value(entry, "defaultTopK")
        temperature = _value(entry, "defaultTemperature")
        declared = _value(entry, "supportedParameters") or []
        self.query_one("#models-details", Static).update(
            f"{_value(entry, 'provider')}/{_value(entry, 'id')}\n"
            f"URL: {_value(entry, 'url') or 'provider default'} · "
            f"Context: {context if isinstance(context, int) else 'unknown'} · "
            f"Reasoning: {'yes' if _value(entry, 'reasoning') else 'no'} · "
            f"Vision: {'yes' if _value(entry, 'inputImage') else 'no'} · Auth: {auth}\n"
            f"Sampling: temperature={temperature if temperature is not None else '—'} · "
            f"top_p={top_p if top_p is not None else '—'} · "
            f"top_k={top_k if top_k is not None else '—'} · "
            f"declared: {','.join(str(name) for name in declared) or 'provider'}"
        )

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "models-search":
            self._refresh_list()

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "models-provider":
            self._refresh_list()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self._details()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._edit()

    def _guard_idle(self) -> bool:
        if self.app.session.is_streaming:
            self._message("Wait for the current response to finish before changing models.", error=True)
            return False
        return True

    def _edit(self) -> None:
        entry = self._selected()
        if entry is None or not self._guard_idle():
            return
        # Editing a disabled entry reuses it: saving clears the tombstone and
        # re-enables the model instead of opening an empty add form.
        self._open_editor(entry)

    def _add(self) -> None:
        if not self._guard_idle():
            return
        provider = self.query_one("#models-provider", Select).value
        self._open_editor(None, provider=provider if isinstance(provider, str) and provider else None)

    def _open_editor(self, entry: dict[str, Any] | None, *, provider: str | None = None) -> None:
        def saved(ok: bool | None) -> None:
            if ok and self.is_attached and self.is_mounted:
                self.run_worker(self._reload(), exclusive=False)

        self.app.push_screen(ModelEditor(entry, provider=provider), saved)

    def _delete(self) -> None:
        entry = self._selected()
        if entry is None or not self._guard_idle():
            return
        if _value(entry, "isCurrent") or _value(entry, "isDefault"):
            self._message("Cannot delete the model in use or the default. Switch first.", error=True)
            return
        label = f"{_value(entry, 'provider')}/{_value(entry, 'id')}"

        def confirmed(answer: bool | None) -> None:
            if answer:
                self.run_worker(self._delete_entry(entry), exclusive=False)

        self.app.push_screen(_ConfirmDelete(label), confirmed)

    async def _delete_entry(self, entry: dict[str, Any]) -> None:
        if self._busy or not self._valid():
            return
        self._set_busy(True)
        self._message("Deleting…")
        try:
            result = await _operation(
                self.app.session,
                "models_delete",
                {"provider": str(_value(entry, "provider")), "model": str(_value(entry, "id"))},
            )
        except Exception:
            result = {"ok": False, "error": "Unable to delete the model. Check permissions and retry."}
        finally:
            if self._valid():
                self._set_busy(False)
        if not self._valid():
            return
        if not result.get("ok"):
            self._message(str(result.get("error") or "Delete failed."), error=True)
            return
        self._message("")
        await self._reload()

    def _set_default(self) -> None:
        entry = self._selected()
        if entry is None or not self._guard_idle():
            return
        if _value(entry, "suppressed"):
            self._message("Enable the model before making it the default.", error=True)
            return
        # Default selection only: never rewrite the model's stored config.
        payload = {
            "provider": str(_value(entry, "provider")),
            "model": str(_value(entry, "id")),
        }
        self.run_worker(self._apply_default(payload), exclusive=False)

    async def _apply_default(self, payload: dict[str, Any]) -> None:
        if self._busy or not self._valid():
            return
        self._set_busy(True)
        self._message("Applying default…")
        try:
            result = await _operation(self.app.session, "models_default", payload)
        except Exception:
            result = {"ok": False, "error": "Unable to set the default model."}
        finally:
            if self._valid():
                self._set_busy(False)
        if not self._valid():
            return
        if not result.get("ok"):
            self._message(str(result.get("error") or "Default change failed."), error=True)
            return
        self._message("Default model updated.")
        await self._reload()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "models-close":
            self.dismiss(True)
        elif self._busy:
            return
        elif event.button.id == "models-add":
            self._add()
        elif event.button.id == "models-edit":
            self._edit()
        elif event.button.id == "models-delete":
            self._delete()
        elif event.button.id == "models-default":
            self._set_default()

    def action_close(self) -> None:
        self.dismiss(True)


__all__ = ["ModelEditor", "ModelsManager"]
