"""Cerebrotrust: observability and evaluation for AI apps you did not build.

Public API:

    import cerebrotrust as ct

    ct.init("acme-support")                 # where traces go
    @ct.traced                              # trace a function
    ct.start_span("retrieve", "tool")       # trace a block
    ct.wrap_anthropic(client)               # trace an SDK client
    ct.complete("anthropic:claude-opus-5-5", "Hi")   # call any model, traced
    ct.Dataset("acme-support", "golden")    # versioned dataset
    ds.view(split="dev")                    # one version, one split (keep "holdout" for confirming)
    ct.Eval("acme-support", data, task, scores=[...])  # run an experiment
"""

__version__ = "0.2.0"

from .datasets import Dataset, DatasetView  # noqa: E402
from .evals import Eval, ExperimentResult, compare  # noqa: E402
from .providers import Completion, complete, register_mock  # noqa: E402
from .scorers import Score  # noqa: E402
from . import scorers  # noqa: E402
from .store import Store, get_store, set_store  # noqa: E402
from .tracing import current_span, flush, init, start_span, traced  # noqa: E402
from .wrappers import wrap_anthropic, wrap_openai  # noqa: E402

__all__ = [
    "Dataset", "DatasetView", "Eval", "ExperimentResult", "compare", "Completion", "complete", "register_mock",
    "Score", "scorers", "Store", "get_store", "set_store", "current_span", "flush", "init",
    "start_span", "traced", "wrap_anthropic", "wrap_openai", "__version__",
]
