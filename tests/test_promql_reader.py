"""What the agent reads back from Prometheus: instant values, and ranges summed up the way a person reads a graph."""

from contextlib import contextmanager
from types import SimpleNamespace as NS

from sniffdog.cluster import ClusterReader


def _reader(body):
    class Http:
        def get(self, path, params=None):
            return NS(json=lambda: body)

    @contextmanager
    def client():
        yield Http()

    r = ClusterReader(core=NS(), apps=NS(), prometheus_url="")
    r._prometheus = lambda: NS(label="test", client=client)
    return r


def test_an_instant_query_reads_one_value_per_series():
    out = _reader({"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": {"pod": "checkout-1"}, "value": [1797145000, "476000000"]}]}}).promql("x")
    assert out == '{"pod": "checkout-1"} = 476000000'


def test_a_range_query_is_summed_up_instead_of_failing():
    """Seen on a real cluster: `...[10m]` returns a matrix, and the agent got an error instead of the trend."""
    points = [[1797145000 + 60 * i, str(400_000_000 + 1_000_000 * i)] for i in range(11)]
    out = _reader({"status": "success", "data": {"resultType": "matrix", "result": [
        {"metric": {"pod": "checkout-1"}, "values": points}]}}).promql("x[10m]")
    assert '{"pod": "checkout-1"}' in out
    assert "first 4e+08" in out and "last 4.1e+08" in out and "min 4e+08" in out and "max 4.1e+08" in out
    assert "11 points over 10m" in out and "+1e+06/min" in out
