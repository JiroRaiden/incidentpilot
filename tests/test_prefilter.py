"""Pre-filter statistics on synthetic data."""

import statistics

from incidentpilot.backends.loki import LogLine
from incidentpilot.backends.prometheus import Series
from incidentpilot.prefilter import Prefilter, rank_services, render, run_prefilter
from incidentpilot.prefilter.logs import LogAnomaly, log_anomalies
from incidentpilot.prefilter.metrics import MetricAnomaly, metric_anomalies, robust_z

from .fakes import NOW, FakeProm, backends


def test_robust_z_ignores_a_dirty_baseline():
    # 2 h of history at 10 ms, with a previous incident at 2000 ms for 20% of it
    history = [10.0] * 96 + [2000.0] * 24
    z, med = robust_z(12.0, history, "up", floor_abs=5, floor_rel=0.15)
    assert med == 10.0 and z < 1                     # 12 ms is normal
    z_now, _ = robust_z(1600.0, history, "up", 5, 0.15)
    assert z_now > 100                               # a new incident still stands out
    # the mean/std version would have called 1600 ms unremarkable
    mean, sd = statistics.mean(history), statistics.stdev(history)
    assert (1600 - mean) / sd < 3


def test_robust_z_directions_and_new_series():
    assert robust_z(0.0, [4.0] * 50, "up", 0.05, 0.15)[0] == 0.0      # drops ignored for "up"
    assert robust_z(0.0, [4.0] * 50, "both", 0.05, 0.15)[0] > 5       # traffic to zero matters
    assert robust_z(0.0, [1.0] * 50, "down", 0.1, 0)[0] == 10.0      # lost its only replica
    assert robust_z(2.0, [1.0] * 50, "down", 0.1, 0)[0] == 0.0       # scaling up isn't an anomaly
    z, med = robust_z(3.0, [], "up", 0.5, 0)                          # series never existed before
    assert med == 0.0 and z == 6.0


class Prom(FakeProm):
    def range(self, promql, start, end, step_s):
        recent = end - start <= 300
        if "restarts_total" in promql:
            return [Series({"svc": "paymentservice"}, [(start, 3.0 if recent else 0.0), (end, 3.0 if recent else 0.0)])]
        if "service_requests" in promql:
            v = 0.0 if recent else 0.4
            return [Series({"svc": "paymentservice"}, [(start, v), (end, v)]),
                    Series({"svc": "frontend"}, [(start, 5.0), (end, 5.0)])]
        if "replicas_available" in promql:
            return [Series({"svc": "redis-cart"}, [(start, 0.0 if recent else 1.0), (end, 0.0 if recent else 1.0)])]
        if "service_error_ratio" in promql and not recent:
            return [Series({"svc": "loadgenerator"}, [(start, 0.0)])]   # not an app service: ignored
        return []


def test_metric_anomalies_finds_restarts_and_traffic_drop():
    found = metric_anomalies(Prom(), "boutique", started_at=NOW - 120, now=NOW)
    by = {(a.service, a.signal) for a in found}
    assert ("paymentservice", "restarts") in by
    assert ("paymentservice", "request_rate") in by       # dropped to zero: "both" direction
    assert ("redis-cart", "available_replicas") in by     # scaled to zero: pod series vanish, this doesn't
    assert not any(a.service in ("frontend", "loadgenerator") for a in found)


class Loki:
    def query_range(self, logql, time_range, limit=100, newest_first=True):
        recent = time_range.end - time_range.start <= 300
        if 'app="cartservice"' not in logql:
            return []
        steady = [LogLine(int(time_range.end * 1e9) - i, {"app": "cartservice"}, f"GetCart took {i} ms") for i in range(30)]
        if not recent:
            return steady
        new = [LogLine(int(time_range.end * 1e9) - i, {"app": "cartservice"},
                       f"Can't access cart storage. StackExchange.Redis.RedisTimeoutException: Timeout performing GET {i}")
               for i in range(25)]
        return steady[:5] + new


def test_log_anomalies_flags_the_new_template_only():
    [a] = log_anomalies(Loki(), "boutique", started_at=NOW - 120, now=NOW)
    assert a.service == "cartservice" and a.errorish and a.recent_count == 25
    assert "RedisTimeoutException" in a.template and a.baseline_per_window == 0.0


def test_ranking_and_render():
    metrics = [MetricAnomaly("frontend", "error_ratio", 0.4, 0.0, 39.0),
               MetricAnomaly("cartservice", "restarts", 2, 0, 4.0)]
    logs = [LogAnomaly("cartservice", "Can't access cart storage <*>", 25, 0.0, 26.0, True)]
    ranking = rank_services(metrics, logs)
    # frontend's single huge z is capped at 20; cartservice's two agreeing signals (18.8 + 4/2) win
    assert ranking == [("cartservice", 20.8), ("frontend", 20.0)]
    text = render(Prefilter(metrics, logs, ranking))
    assert "1. cartservice (20.8), 2. frontend (20.0)" in text
    assert "not 'root cause'" in text and "x26" in text
    assert len(text) < 2500


def test_prefilter_survives_a_broken_backend():
    class Broken:
        def query_range(self, *a, **k):
            raise RuntimeError("loki down")

    p = run_prefilter(backends(prom=Prom(), loki=Broken()), NOW - 120, NOW)
    assert p.metrics and p.logs == [] and p.errors == ["logs: loki down"]
    assert "Partial result" in render(p)
