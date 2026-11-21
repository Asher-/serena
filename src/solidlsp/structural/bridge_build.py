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
from pathlib import Path

from solidlsp.structural.errors import ParseError
from solidlsp.util import supervise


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

    Each session that finds the product absent builds its own in a private staging directory beside the published
    path, then publishes it with one atomic file-system operation that fails where the product is already published
    (a hard link for a file, a rename for a directory). The first build to publish wins; every other build is
    discarded and its session uses the published product. The published path therefore only ever holds one complete
    product.
    """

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

        # a private build beside the published path, discarded whether or not it is published
        self._path.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=self._path.parent, prefix=f".{self._path.name}."))
        try:
            self._publish(self._builder.build(staging))
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return self._path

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
