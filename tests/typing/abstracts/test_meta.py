from dataclasses import FrozenInstanceError
from datetime import datetime
from pathlib import Path
from threading import Lock

import pytest

from throng import AbstractIsolate
from throng.abstracts.meta import (
    BenchmarkResult,
    Benchmarks,
    IsolateMeta,
    IsolateResourcesDescription,
    Resources,
)
from throng.extensions.local.isolate import LocalIsolate
from throng.extensions.local.manager import LocalManager


@pytest.mark.mypy_testing
def test_metadata_accepts_supported_values_and_access(tmp_path: Path) -> None:
    """Check the metadata exposed by an isolate and read a populated benchmark.

    Separate tuple lengths cover the variadic peer type in mypy.
    """
    isolate: AbstractIsolate = LocalIsolate(Lock(), manager=LocalManager(tmp_path, None))
    when = datetime(2026, 10, 19)
    single = BenchmarkResult(7, when, '0.0.2', equivalent=1.5)
    multi = BenchmarkResult(7.5, when, 'custom-3', benchmarker='other-suite', equivalent=2.5)
    Benchmarks(single, None)
    Benchmarks(None, multi)
    benchmarks = Benchmarks(single, multi, 2.0)
    IsolateResourcesDescription(False, None, True)
    IsolateResourcesDescription(True, (), False)
    IsolateResourcesDescription(True, ('peer',), True)
    IsolateResourcesDescription(True, ('peer-a', 'peer-b'), False)
    Resources(benchmarks, False, None, True)
    Resources(benchmarks, True, (), False)
    Resources(benchmarks, True, ('peer',), True)
    resources = Resources(benchmarks, True, ('peer-a', 'peer-b'), False)
    stored = IsolateMeta('isolate', resources)
    assert stored.resources.shared_with == ('peer-a', 'peer-b')

    meta = isolate.meta
    reveal_type(meta)  # R: throng.abstracts.meta.IsolateMeta
    reveal_type(meta.id)  # R: builtins.str
    reveal_type(meta.resources)  # R: throng.abstracts.meta.Resources
    reveal_type(meta.resources.benchmarks)  # R: throng.abstracts.meta.Benchmarks
    reveal_type(meta.resources.benchmarks.equivalent)  # R: Union[builtins.float, None]
    reveal_type(meta.resources.shared)  # R: builtins.bool
    reveal_type(meta.resources.shared_with)  # R: Union[builtins.tuple[builtins.str, ...], None]
    reveal_type(meta.resources.internet)  # R: builtins.bool
    reveal_type(isolate.get_id())  # R: builtins.str
    reveal_type(isolate.get_benchmarks())  # R: throng.abstracts.meta.Benchmarks
    reveal_type(isolate.get_resources_description())  # R: throng.abstracts.meta.IsolateResourcesDescription
    assert meta.id == isolate.get_id()
    assert meta.resources == Resources(Benchmarks(None, None), True, None, True)

    result = stored.resources.benchmarks.single_core
    reveal_type(result)  # R: Union[throng.abstracts.meta.BenchmarkResult, None]
    reveal_type(stored.resources.benchmarks.multi_core)  # R: Union[throng.abstracts.meta.BenchmarkResult, None]
    assert result is not None
    assert result is single
    assert stored.resources.benchmarks.multi_core is multi
    reveal_type(result.number)  # R: Union[builtins.int, builtins.float]
    reveal_type(result.when)  # R: datetime.datetime
    reveal_type(result.benchmarker_version)  # R: builtins.str
    reveal_type(result.benchmarker)  # R: builtins.str
    reveal_type(result.equivalent)  # R: Union[builtins.float, None]


@pytest.mark.mypy_testing
def test_metadata_rejects_unknown_fields(tmp_path: Path) -> None:
    """Catch misspelled fields at each metadata level and misspelled constructor keywords."""
    isolate: AbstractIsolate = LocalIsolate(Lock(), manager=LocalManager(tmp_path, None))
    when = datetime(2026, 10, 19)
    result = BenchmarkResult(1, when, '0.0.2')

    with pytest.raises(AttributeError):
        _ = isolate.meta.resource  # E: [attr-defined]
    with pytest.raises(AttributeError):
        _ = isolate.meta.resources.benchmarks.single_cor  # E: [attr-defined]
    with pytest.raises(AttributeError):
        _ = result.benchmarker_verison  # E: [attr-defined]
    with pytest.raises(TypeError):
        BenchmarkResult(1, when, '0.0.2', benchmaker='other-suite')  # E: [call-arg]


@pytest.mark.mypy_testing
def test_metadata_rejects_incompatible_constructor_arguments() -> None:
    """Check constructor type diagnostics and the values stored by the dataclasses."""
    when = datetime(2026, 10, 19)
    benchmarks = Benchmarks(None, None)
    resources = Resources(benchmarks, True, None, True)

    assert BenchmarkResult('invalid', when, '0.0.2').number == 'invalid'  # E: [arg-type]
    assert BenchmarkResult(1, 'invalid', '0.0.2').when == 'invalid'  # E: [arg-type]
    assert BenchmarkResult(1, when, 2).benchmarker_version == 2  # E: [arg-type]
    assert BenchmarkResult(1, when, '0.0.2', benchmarker=2).benchmarker == 2  # E: [arg-type]
    assert BenchmarkResult(1, when, '0.0.2', equivalent='fast').equivalent == 'fast'  # E: [arg-type]
    assert Benchmarks('invalid', None).single_core == 'invalid'  # E: [arg-type]
    assert Benchmarks(None, 'invalid').multi_core == 'invalid'  # E: [arg-type]
    assert Benchmarks(None, None, 'fast').equivalent == 'fast'  # E: [arg-type]
    assert IsolateResourcesDescription(2, None, True).shared == 2  # E: [arg-type]
    assert IsolateResourcesDescription(True, 'peer', True).shared_with == 'peer'  # E: [arg-type]
    assert IsolateResourcesDescription(True, ['peer'], True).shared_with == ['peer']  # E: [arg-type]
    assert IsolateResourcesDescription(True, (1,), True).shared_with == (1,)  # E: [arg-type]
    assert IsolateResourcesDescription(True, None, 2).internet == 2  # E: [arg-type]
    assert Resources(resources, True, None, True).benchmarks is resources  # E: [arg-type]
    assert Resources(benchmarks, 2, None, True).shared == 2  # E: [arg-type]
    assert Resources(benchmarks, True, 'peer', True).shared_with == 'peer'  # E: [arg-type]
    assert Resources(benchmarks, True, ['peer'], True).shared_with == ['peer']  # E: [arg-type]
    assert Resources(benchmarks, True, (1,), True).shared_with == (1,)  # E: [arg-type]
    assert Resources(benchmarks, True, None, 'yes').internet == 'yes'  # E: [arg-type]
    assert IsolateMeta(1, resources).id == 1  # E: [arg-type]
    assert IsolateMeta('isolate', benchmarks).resources is benchmarks  # E: [arg-type]


@pytest.mark.mypy_testing
def test_metadata_rejects_frozen_field_assignment() -> None:
    """Reject writes to all five frozen models and to the nested peer tuple.

    Narrow optional values before attempting writes, so the expected errors
    concern immutability rather than unsafe access to None.
    """
    result = BenchmarkResult(1, datetime(2026, 10, 19), '0.0.2')
    description = IsolateResourcesDescription(True, ('peer',), True)
    meta = IsolateMeta('isolate', Resources(Benchmarks(result, None), True, ('peer',), True))

    assert meta.resources.benchmarks.single_core is not None
    with pytest.raises(FrozenInstanceError):
        meta.resources.benchmarks.single_core.number = 2  # E: [misc]
    with pytest.raises(FrozenInstanceError):
        meta.resources.benchmarks.single_core.equivalent = 3.0  # E: [misc]
    with pytest.raises(FrozenInstanceError):
        meta.id = 'other'  # E: [misc]
    with pytest.raises(FrozenInstanceError):
        meta.resources.shared = False  # E: [misc]
    with pytest.raises(FrozenInstanceError):
        meta.resources.internet = False  # E: [misc]
    with pytest.raises(FrozenInstanceError):
        meta.resources.benchmarks.equivalent = 3.0  # E: [misc]
    with pytest.raises(FrozenInstanceError):
        meta.resources.benchmarks.single_core = None  # E: [misc]
    with pytest.raises(FrozenInstanceError):
        description.shared_with = ('other',)  # E: [misc]
    assert meta.resources.shared_with is not None
    with pytest.raises(TypeError):
        meta.resources.shared_with[0] = 'other'  # E: [index]


@pytest.mark.mypy_testing
def test_metadata_requires_optional_result_narrowing() -> None:
    """Require clients to handle unavailable single-core and multi-core results separately."""
    benchmarks = Benchmarks(None, None)

    with pytest.raises(AttributeError):
        _ = benchmarks.single_core.number  # E: [union-attr]
    with pytest.raises(AttributeError):
        _ = benchmarks.multi_core.number  # E: [union-attr]


@pytest.mark.mypy_testing
def test_metadata_provider_overrides_require_declared_return_types(tmp_path: Path) -> None:
    """Check provider override types and build real metadata with a concrete provider."""
    class InvalidId(AbstractIsolate):
        def get_id(self) -> int:  # E: [override]
            return 1

    class InvalidBenchmarks(AbstractIsolate):
        def get_benchmarks(self) -> None:  # E: [override]
            return None

    class InvalidDescription(AbstractIsolate):
        def get_resources_description(self) -> BenchmarkResult:  # E: [override]
            return BenchmarkResult(1, datetime(2026, 10, 19), '0.0.2')

    benchmarks = Benchmarks(BenchmarkResult(7, datetime(2026, 10, 19), '0.0.2'), None)

    class ValidMetadata(LocalIsolate):
        def get_id(self) -> str:
            return 'typed-isolate'

        def get_benchmarks(self) -> Benchmarks:
            return benchmarks

        def get_resources_description(self) -> IsolateResourcesDescription:
            return IsolateResourcesDescription(False, None, True)

    isolate = ValidMetadata(Lock(), manager=LocalManager(tmp_path, None))
    assert isolate.meta == IsolateMeta('typed-isolate', Resources(benchmarks, False, None, True))
