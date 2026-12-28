import sys
from pathlib import Path
from threading import Lock
from typing import Any, Optional

import pytest

from throng import AbstractIsolate
from throng.abstracts.abstract_isolate import ManagerFieldsProvider
from throng.extensions.directories.manager import DirectoriesManager
from throng.extensions.local.isolate import LocalIsolate
from throng.extensions.local.manager import LocalManager


@pytest.mark.mypy_testing
def test_manager_fields_provider_accepts_managers_and_custom_implementations(tmp_path: Path) -> None:
    """Check that managers and minimal custom classes satisfy the narrow protocol.

    ManagerFieldsProvider declares a single method, so any object with a
    compatible get_python() declaration can be injected into an isolate,
    including managers that narrow the optional return type to str.
    """
    class StrPython:
        def get_python(self) -> str:
            return sys.executable

    class OptionalPython:
        def get_python(self) -> Optional[str]:
            return None

    local: ManagerFieldsProvider = LocalManager(tmp_path, None)
    directories: ManagerFieldsProvider = DirectoriesManager(tmp_path)
    narrowed: ManagerFieldsProvider = StrPython()
    optional: ManagerFieldsProvider = OptionalPython()

    assert local.get_python() == sys.executable
    assert directories.get_python() == sys.executable
    assert narrowed.get_python() == sys.executable
    assert optional.get_python() is None


@pytest.mark.mypy_testing
def test_manager_fields_provider_rejects_objects_without_declaration() -> None:
    """Reject an object missing the protocol method at the injection site.

    mypy reports a plain arg-type diagnostic for a class lacking the method,
    while the constructor still stores the object, so the test asserts the
    runtime consequence: calling the declaration accessor on such an isolate
    surfaces AttributeError instead of answering silently.
    """
    class WithoutGetPython:
        pass

    missing = LocalIsolate(Lock(), manager=WithoutGetPython())  # E: [arg-type]
    with pytest.raises(AttributeError):
        missing.get_python()


@pytest.mark.mypy_testing
def test_isolate_get_python_reports_optional_declaration(tmp_path: Path) -> None:
    """Check the manager attribute type and the isolate declaration accessor.

    The attribute keeps the protocol type regardless of the concrete manager,
    and the accessor keeps Optional[str] so consumers handle the absent
    declaration a plugin may choose.
    """
    isolate: AbstractIsolate = LocalIsolate(Lock(), manager=LocalManager(tmp_path, None))
    reveal_type(isolate.manager)  # R: throng.abstracts.abstract_isolate.ManagerFieldsProvider
    reveal_type(isolate.get_python())  # R: Union[builtins.str, None]
    assert isolate.get_python() == sys.executable


@pytest.mark.mypy_testing
def test_isolate_constructor_requires_keyword_manager() -> None:
    """Reject an isolate built without the mandatory manager keyword.

    The manager is the isolate's only source of the Python declaration, so the
    constructor must refuse to build without it; mypy reports the missing named
    argument and the runtime raises TypeError.
    """
    with pytest.raises(TypeError, match='missing 1 required keyword-only argument'):
        LocalIsolate(Lock())  # E: [call-arg]


@pytest.mark.mypy_testing
def test_isolate_constructor_rejects_positional_manager(tmp_path: Path) -> None:
    """Keep the manager keyword-only by refusing a positional provider.

    Passing the provider positionally overfills the signature: mypy reports too
    many positional arguments and the runtime raises TypeError. This pins the
    keyword-only guarantee that a silent reordering could not break by accident.
    """
    provider = LocalManager(tmp_path, None)
    with pytest.raises(TypeError, match='positional arguments but 4 were given'):
        LocalIsolate(Lock(), tmp_path, provider)  # E: [misc]


@pytest.mark.mypy_testing
def test_isolate_manager_attribute_rejects_incompatible_assignment(tmp_path: Path) -> None:
    """Type-check the manager attribute against a non-provider assignment.

    The annotation must govern not only the constructor but also later
    reassignment: mypy rejects ``manager = 42``, and at runtime the bogus value
    makes get_python() raise AttributeError rather than answer silently.
    """
    isolate: AbstractIsolate = LocalIsolate(Lock(), manager=LocalManager(tmp_path, None))
    isolate.manager = 42  # E: [assignment]
    with pytest.raises(AttributeError):
        isolate.get_python()


@pytest.mark.mypy_testing
def test_manager_fields_provider_subclass_must_keep_optional_str_signature() -> None:
    """Pin the protocol's single method against an incompatible override.

    A subclass of the protocol that narrows get_python() to int is rejected by
    mypy with an override diagnostic, while the concrete subclass still runs and
    returns its value — the diagnostic is what guards third-party implementers.
    """
    class BadProvider(ManagerFieldsProvider):
        def get_python(self) -> int:  # E: [override]
            return 42

    provider = BadProvider()
    assert provider.get_python() == 42


@pytest.mark.mypy_testing
def test_manager_fields_provider_is_not_instantiable() -> None:
    """Keep the provider declared as a Protocol, not a concrete class.

    Instantiating the protocol is a mypy error and a runtime TypeError; this
    pins that ManagerFieldsProvider stays a structural contract that third
    parties implement rather than a class anyone can construct.
    """
    with pytest.raises(TypeError, match='Protocols cannot be instantiated'):
        ManagerFieldsProvider()  # E: [misc]


@pytest.mark.mypy_testing
def test_getattr_any_provider_is_accepted() -> None:
    """Accept a dynamic provider whose attributes resolve through __getattr__.

    mypy trusts a __getattr__ returning Any, so a wrapper or proxy that answers
    any attribute is a valid provider; this pins that permissive path so a
    stricter protocol would not silently reject such implementations.
    """
    class DynamicProvider:
        def __getattr__(self, name: str) -> Any:
            return lambda: '/dynamic/python'

    provider: ManagerFieldsProvider = DynamicProvider()
    assert provider.get_python() == '/dynamic/python'


@pytest.mark.mypy_testing
def test_isolate_subclass_get_python_override_rules(tmp_path: Path) -> None:
    """Check how a plugin isolate may narrow the inherited get_python() type.

    A subclass of a concrete isolate may narrow get_python() to str (covariant,
    accepted) but may not change it to int (rejected with an override error);
    both still run, so the test asserts the runtime value of the wrong one.
    """
    class NarrowingIsolate(LocalIsolate):
        def get_python(self) -> str:
            return sys.executable

    class WrongIsolate(LocalIsolate):
        def get_python(self) -> int:  # E: [override]
            return 42

    manager = LocalManager(tmp_path, None)
    assert NarrowingIsolate(Lock(), tmp_path, manager=manager).get_python() == sys.executable
    assert WrongIsolate(Lock(), tmp_path, manager=manager).get_python() == 42


@pytest.mark.mypy_testing
def test_isolate_subclass_without_manager_attribute() -> None:
    """Document that the base never forces a manager assignment.

    ManagerFieldsProvider is only a class annotation, so a subclass is free to
    skip wiring it: mypy accepts such a class and its inherited get_python()
    without complaint, while at runtime the unassigned attribute makes the call
    raise AttributeError instead of answering silently. (The manager attribute's
    own protocol type is revealed by the wired-isolate test above; here the
    point is that nothing forces the assignment.)
    """
    class UnwiredIsolate(LocalIsolate):
        def __init__(self) -> None:
            pass

    isolate = UnwiredIsolate()
    with pytest.raises(AttributeError):
        isolate.get_python()


@pytest.mark.mypy_testing
def test_scope_isolate_reports_manager_fields(tmp_path: Path) -> None:
    """Type the isolate and its declaration through the documented scope() path.

    The README shows ``with manager.scope() as isolate`` then get_python(); this
    pins that the scoped isolate is an AbstractIsolate whose manager is the
    protocol and whose declaration is Optional[str], matching the runtime answer.
    """
    manager = LocalManager(tmp_path, None)
    with manager.scope() as isolate:
        reveal_type(isolate)  # R: throng.abstracts.abstract_isolate.AbstractIsolate
        reveal_type(isolate.manager)  # R: throng.abstracts.abstract_isolate.ManagerFieldsProvider
        reveal_type(isolate.get_python())  # R: Union[builtins.str, None]
        assert isolate.get_python() == sys.executable
