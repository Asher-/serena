"""
The one-time build of a structural bridge's product (a binary, jar, assembly directory or dependency tree), safe for
concurrent first uses without any lock.
"""

from __future__ import annotations

import errno
import os
import shutil
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Sequence
from concurrent.futures import Future
from pathlib import Path
from typing import ClassVar

from solidlsp.structural.errors import ParseError
from solidlsp.util import supervise
from solidlsp.util.claim_file import ClaimFile


class ArtifactBuilder(ABC):
    """A strategy building a product into a directory private to one build."""

    @abstractmethod
    def build(self, staging: Path) -> Path:
        """
        Builds the product.

        :param staging: an empty directory private to this build, on the file system of the published product.
        :return: the path of the complete product (a file or a directory) under ``staging``.
        """


class PublishedArtifact:
    """
    A product published at a fixed path, built where absent.

    One build runs for all the first uses of an absent product. Within a process, the first use elects itself by one
    setdefault and the others wait for its outcome; across processes, the builder is the process that claims the build
    (see :class:`ClaimFile`), and the others wait for it to release the claim or end, then use the product or claim the
    build anew. The product is built in a private staging directory beside the published path and published whole with
    one atomic file-system operation (a hard link for a file, a rename for a directory).
    """

    _builds: ClassVar[dict[Path, "Future[Path]"]] = {}
    """the builds under way in this process, by published path; each is removed once it has ended"""

    def __init__(self, path: Path, builder: ArtifactBuilder) -> None:
        """
        :param path: the path the product is published at.
        :param builder: the build of the product.
        """
        self._path = path
        self._builder = builder

    def ensure(self) -> Path:
        """
        :return: the path of the published product, built and published first where absent.
        :raises ParseError: when the build fails.
        """
        if self._path.exists():
            return self._path

        # the first use of this process to find the product absent ensures it; every other one waits for that
        build: Future[Path] = Future()
        elected = self._builds.setdefault(self._path, build)
        if elected is not build:
            return elected.result()
        try:
            build.set_result(self._ensure_published())
        except BaseException as e:
            build.set_exception(e)
            raise
        finally:
            del self._builds[self._path]
        return self._path

    def _ensure_published(self) -> Path:
        """
        :return: the path of the published product, built by this process if it claims the build while the product is
            absent, else by the process holding the claim, whose release or end is awaited.
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        claim = ClaimFile(self._path.with_name(f".{self._path.name}.build"), signalled=True)
        ended = None
        while not self._path.exists():
            outcome = claim.claim(ended)
            if not outcome.took:
                ended = claim.await_holder(outcome)
                continue
            try:
                if not self._path.exists():
                    self._build()
            finally:
                claim.release()
        return self._path

    def _build(self) -> None:
        """
        Builds the product in a private staging directory beside the published path, and publishes it.
        """
        staging = Path(tempfile.mkdtemp(dir=self._path.parent, prefix=f".{self._path.name}."))
        try:
            self._publish(self._builder.build(staging))
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _publish(self, built: Path) -> None:
        """
        Publishes a complete product at the published path, unless one is already published there.

        :param built: the complete product.
        """
        try:
            if built.is_dir():
                os.rename(built, self._path)
            else:
                os.link(built, self._path)
        except OSError as failure:
            if failure.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise


class ToolchainBuilder(ArtifactBuilder, ABC):
    """A build of a bridge's product by a toolchain command."""

    def __init__(self, language_key: str) -> None:
        """:param language_key: the language of the bridge, for the errors raised."""
        self._language_key = language_key

    def _run(self, command: Sequence[str], cwd: Path, product: Path) -> Path:
        """
        Runs a toolchain command expected to write the product.

        :param command: the toolchain command.
        :param cwd: the directory the command runs in.
        :param product: the path at which the command writes the product.
        :return: ``product``.
        :raises ParseError: when the command fails or writes no product.
        """
        result = supervise.run(list(command), check=False, cwd=str(cwd), capture_output=True, text=True)
        if result.returncode != 0:
            raise ParseError(
                language_key=self._language_key,
                source_preview="",
                detail=f"failed to run {' '.join(command)}:\n{result.stdout}\n{result.stderr}",
            )
        if not product.exists():
            raise ParseError(
                language_key=self._language_key,
                source_preview="",
                detail=f"{' '.join(command)} reported success but wrote no {product.name} at {product}",
            )
        return product


class PackageCopyBuilder(ToolchainBuilder):
    """A build running a toolchain command in a private copy of a bridge's package directory."""

    def __init__(self, language_key: str, package_dir: Path, product: Path, command: Sequence[str], outputs: frozenset[str]) -> None:
        """
        :param language_key: the language of the bridge, for the errors raised.
        :param package_dir: the bridge's package directory, holding the sources the command builds.
        :param product: the path, relative to the package directory, at which the command writes the product.
        :param command: the toolchain command building the product.
        :param outputs: the names of the package directory's entries that builds write; they are not copied.
        """
        super().__init__(language_key)
        self._package_dir = package_dir
        self._product = product
        self._command = list(command)
        self._outputs = outputs

    def build(self, staging: Path) -> Path:
        # a copy of the package directory's sources, leaving out build outputs and the staging directory itself
        def left_out(directory: str, names: list[str]) -> set[str]:
            if Path(directory) == self._package_dir:
                return {name for name in names if name in self._outputs or self._package_dir / name == staging}
            return {name for name in names if Path(directory) / name == staging}

        self._package_dir.mkdir(parents=True, exist_ok=True)
        workdir = staging / self._package_dir.name
        shutil.copytree(self._package_dir, workdir, ignore=left_out)

        return self._run(self._command, workdir, workdir / self._product)
