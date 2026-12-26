"""What is wrong in the whole cluster, and why: DNS, nodes, scheduling, networking, the control plane, storage, access,
rollouts and jobs.

Every check is a plain function over a ``Snapshot`` (what the API server and Prometheus said, as plain dicts). It
returns ``Finding``s: what is broken, the evidence it rests on, the likely cause and one next step. No model, no I/O
and no changes. A check whose data could not be read is reported as not checked, never as fine.

Adding one: write ``@check("dns", needs=("pods",))`` above a function in the area's module. ``run`` finds it.
"""

from .base import AREAS, SEVERITIES, Finding, Report, Snapshot, check, run

__all__ = ["AREAS", "SEVERITIES", "Finding", "Report", "Snapshot", "check", "run"]
