"""Lekki rejestr metryk Prometheusa (bez zewnętrznych zależności).

Metryki są procesowe i thread-safe — wystarczające dla jednego workera
uvicorna. Ekspozycja jest zgodna z formatem tekstowym Prometheusa
(``text/plain; version=0.0.4``).
"""
from __future__ import annotations

import threading
from typing import Iterable, Sequence

#: Domyślne kubełki czasu odpowiedzi HTTP (sekundy).
HTTP_BUCKETS = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

#: Kubełki czasu joba (sekundy) — dłuższe tury modelu.
JOB_BUCKETS = (
    0.1,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
    120.0,
    300.0,
    600.0,
    1800.0,
)


def _escape_label(value: object) -> str:
    """Zakoduj wartość etykiety zgodnie z formatem Prometheusa."""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


def _format_number(value: float) -> str:
    """Sformatuj liczbę bez zbędnych zer (Prometheus akceptuje oba warianty)."""
    if float(value).is_integer():
        return str(int(value))
    return repr(float(value))


def _labels_text(labels: dict[str, str]) -> str:
    """Zbuduj ``{k="v",...}`` (pusty string, gdy brak etykiet)."""
    if not labels:
        return ""
    body = ",".join(
        f'{name}="{_escape_label(value)}"'
        for name, value in sorted(labels.items())
    )
    return "{" + body + "}"


class Counter:
    """Metryka ``counter`` z opcjonalnymi etykietami."""

    def __init__(self, name: str, help_text: str, labels: Sequence[str] = ()) -> None:
        self.name = name
        self.help_text = help_text
        self.labels = tuple(labels)
        self._values: dict[tuple[str, ...], float] = {}
        self._lock = threading.Lock()

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        """Zwiększ licznik (brakujące etykiety stają się pustym stringiem)."""
        key = tuple(str(labels.get(name, "")) for name in self.labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def render(self) -> list[str]:
        """Zwróć linie HELP/TYPE i próbki."""
        lines = [f"# HELP {self.name} {self.help_text}", f"# TYPE {self.name} counter"]
        with self._lock:
            items = sorted(self._values.items())
        for key, value in items:
            labels = dict(zip(self.labels, key))
            lines.append(f"{self.name}{_labels_text(labels)} {_format_number(value)}")
        return lines


class Gauge:
    """Metryka ``gauge`` — ostatnia ustawiona wartość."""

    def __init__(self, name: str, help_text: str, labels: Sequence[str] = ()) -> None:
        self.name = name
        self.help_text = help_text
        self.labels = tuple(labels)
        self._values: dict[tuple[str, ...], float] = {}
        self._lock = threading.Lock()

    def set(self, value: float, **labels: str) -> None:
        """Ustaw wartość dla zestawu etykiet."""
        key = tuple(str(labels.get(name, "")) for name in self.labels)
        with self._lock:
            self._values[key] = float(value)

    def render(self) -> list[str]:
        """Zwróć linie HELP/TYPE i próbki."""
        lines = [f"# HELP {self.name} {self.help_text}", f"# TYPE {self.name} gauge"]
        with self._lock:
            items = sorted(self._values.items())
        for key, value in items:
            labels = dict(zip(self.labels, key))
            lines.append(f"{self.name}{_labels_text(labels)} {_format_number(value)}")
        return lines


class Histogram:
    """Metryka ``histogram`` z kumulatywnymi kubełkami."""

    def __init__(
        self,
        name: str,
        help_text: str,
        *,
        buckets: Sequence[float],
        labels: Sequence[str] = (),
    ) -> None:
        self.name = name
        self.help_text = help_text
        self.labels = tuple(labels)
        self.buckets = tuple(sorted(float(bucket) for bucket in buckets))
        self._counts: dict[tuple[str, ...], list[int]] = {}
        self._sums: dict[tuple[str, ...], float] = {}
        self._totals: dict[tuple[str, ...], int] = {}
        self._lock = threading.Lock()

    def observe(self, value: float, **labels: str) -> None:
        """Zarejestruj obserwację (kumulatywnie we wszystkich kubełkach >= value)."""
        key = tuple(str(labels.get(name, "")) for name in self.labels)
        numeric = float(value)
        with self._lock:
            counts = self._counts.setdefault(key, [0] * len(self.buckets))
            for index, bucket in enumerate(self.buckets):
                if numeric <= bucket:
                    counts[index] += 1
            self._sums[key] = self._sums.get(key, 0.0) + numeric
            self._totals[key] = self._totals.get(key, 0) + 1

    def render(self) -> list[str]:
        """Zwróć linie HELP/TYPE, kubełki, ``_sum`` i ``_count``."""
        lines = [
            f"# HELP {self.name} {self.help_text}",
            f"# TYPE {self.name} histogram",
        ]
        with self._lock:
            keys = sorted(
                set(self._counts) | set(self._sums) | set(self._totals)
            )
            snapshot = {
                key: (
                    list(self._counts.get(key, [0] * len(self.buckets))),
                    self._sums.get(key, 0.0),
                    self._totals.get(key, 0),
                )
                for key in keys
            }
        for key in keys:
            labels = dict(zip(self.labels, key))
            counts, total_sum, total_count = snapshot[key]
            for bucket, count in zip(self.buckets, counts):
                bucket_labels = dict(labels)
                bucket_labels["le"] = _format_number(bucket)
                lines.append(
                    f"{self.name}_bucket{_labels_text(bucket_labels)} {count}"
                )
            inf_labels = dict(labels)
            inf_labels["le"] = "+Inf"
            lines.append(f"{self.name}_bucket{_labels_text(inf_labels)} {total_count}")
            lines.append(
                f"{self.name}_sum{_labels_text(labels)} {_format_number(total_sum)}"
            )
            lines.append(
                f"{self.name}_count{_labels_text(labels)} {total_count}"
            )
        return lines


class MetricsRegistry:
    """Zbiór metryk z jednym miejscem ekspozycji."""

    def __init__(self) -> None:
        self._metrics: list[Counter | Gauge | Histogram] = []

    def counter(
        self, name: str, help_text: str, labels: Sequence[str] = ()
    ) -> Counter:
        """Utwórz i zarejestruj licznik."""
        metric = Counter(name, help_text, labels)
        self._metrics.append(metric)
        return metric

    def gauge(
        self, name: str, help_text: str, labels: Sequence[str] = ()
    ) -> Gauge:
        """Utwórz i zarejestruj gauge."""
        metric = Gauge(name, help_text, labels)
        self._metrics.append(metric)
        return metric

    def histogram(
        self,
        name: str,
        help_text: str,
        *,
        buckets: Sequence[float],
        labels: Sequence[str] = (),
    ) -> Histogram:
        """Utwórz i zarejestruj histogram."""
        metric = Histogram(name, help_text, buckets=buckets, labels=labels)
        self._metrics.append(metric)
        return metric

    def render_lines(self) -> list[str]:
        """Zwróć pełną ekspozycję jako listę linii (bez końcowego newline)."""
        lines: list[str] = []
        for metric in self._metrics:
            lines.extend(metric.render())
        return lines

    def render(self) -> str:
        """Zwróć pełną ekspozycję jako tekst zakończony newline."""
        return "\n".join(self.render_lines()) + "\n"


#: Globalny rejestr metryk aplikacji.
metrics = MetricsRegistry()

#: Żądania HTTP (route = szablon ścieżki, code = status).
http_requests_total = metrics.counter(
    "http_requests_total",
    "Liczba żądań HTTP.",
    ("route", "code"),
)
#: Czas obsługi żądania HTTP (sekundy).
http_request_duration_seconds = metrics.histogram(
    "http_request_duration_seconds",
    "Czas obsługi żądania HTTP (sekundy).",
    buckets=HTTP_BUCKETS,
)
#: Zakończone joby wg statusu.
jobs_total = metrics.counter(
    "fone_jobs_total",
    "Liczba zakończonych jobów wg statusu.",
    ("status",),
)
#: Czas wykonania joba (sekundy).
job_duration_seconds = metrics.histogram(
    "fone_job_duration_seconds",
    "Czas wykonania joba (sekundy).",
    buckets=JOB_BUCKETS,
)
#: Odpowiedzi RPC wg komendy i sukcesu.
rpc_responses_total = metrics.counter(
    "fone_rpc_responses_total",
    "Liczba odpowiedzi RPC wg komendy i sukcesu.",
    ("command", "success"),
)
#: Nieparsowalne linie ze stdout `one`.
rpc_unparseable_total = metrics.counter(
    "fone_rpc_unparseable_total",
    "Liczba nieparsowalnych linii RPC.",
)
#: Restarty workerów po crashu.
worker_restarts_total = metrics.counter(
    "fone_worker_restarts_total",
    "Liczba udanych restartów workera.",
)
