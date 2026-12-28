import tarfile
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import List, Optional
from uuid import uuid4

from cantok import AbstractToken, DefaultToken
from suby import SubprocessResult, run

from throng.abstracts.abstract_isolate import AbstractIsolate, ManagerFieldsProvider
from throng.abstracts.meta import Benchmarks, IsolateResourcesDescription
from throng.errors import CannotInstallDependencyError, InterruptedInstallationError
from throng.extensions.directories.errors import DirectoryDoesNotExistError
from throng.extensions.directories.read import read_directory


class DirectoriesIsolate(AbstractIsolate):
    def __init__(self, state: bytes, exclude: Optional[List[str]], *, manager: ManagerFieldsProvider) -> None:
        self.manager = manager
        self.lock = Lock()
        self.exclude = exclude
        self.used = False
        self.directory = TemporaryDirectory()
        self.path = Path(self.directory.name)
        self.id = uuid4().hex

        try:
            self.set_state(state)
        except BaseException:
            self.kill()
            raise

    def _run(self, command: str, token: AbstractToken = DefaultToken()) -> SubprocessResult:  # noqa: B008
        with self.lock:
            if self.used:
                raise DirectoryDoesNotExistError('You cannot reuse a destroyed isolate.')
            return run(command, token=token, catch_output=True, catch_exceptions=True, directory=self.path)

    def read(self) -> bytes:
        with self.lock:
            if self.used:
                raise DirectoryDoesNotExistError('You cannot re-read the state of a destroyed isolate.')
            return read_directory(self.path, self.exclude)

    def set_state(self, state: bytes) -> None:
        with self.lock:
            if self.used:
                raise DirectoryDoesNotExistError('You cannot reuse a destroyed isolate.')
            with tarfile.open(fileobj=BytesIO(state), mode="r:*") as tar:
                tar.extractall(path=self.path)

    def kill(self) -> None:
        with self.lock:
            self.directory.cleanup()
            self.used = True

    def install(self, *packages: str, token: AbstractToken = DefaultToken()) -> None:  # noqa: B008
        for package in packages:
            if not token:
                raise InterruptedInstallationError(f'The installation of package {package!r} has been cancelled.')
            install_result = self.run(f'pip install {package}', token=token)
            if not install_result.success:
                raise CannotInstallDependencyError(f'The installation of package {package!r} failed.', install_result)

    def get_resources_description(self) -> IsolateResourcesDescription:
        return IsolateResourcesDescription(
            shared=True,
            shared_with=None,
            internet=True,
        )

    def get_benchmarks(self) -> Benchmarks:
        return Benchmarks(None, None)

    def get_id(self) -> str:
        return self.id
