"""
The one-time build of a structural bridge's product (a binary, jar, assembly directory or dependency tree), safe for
concurrent first uses without any lock.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Sequence
from concurrent.futures import Future
from pathlib import Path
from typing import ClassVar

from solidlsp.structural.errors import ParseError
from solidlsp.util import supervise
from solidlsp.util.claim_file import ClaimFile

log = logging.getLogger(__name__)


class ArtifactBuilder(ABC):
    """A strategy building a product at the path it is published at."""

    def __init__(self, language_key: str) -> None:
        """:param language_key: the language of the bridge, for the errors raised."""
        self.language_key = language_key

    @abstractmethod
    def build(self, path: Path) -> None:
        """
        Builds the product, replacing whatever an earlier build that did not complete left there.

        :param path: the path the product is published at.
        :raises ParseError: when the build fails or writes no product there.
        """


class PublishedArtifact:
    """
    A product published at a fixed path, built where absent.

    One build runs for all the first uses of an absent product. Within a process, the first use elects itself by one
    setdefault and the others wait for its outcome; across processes, the builder is the process that claims the build
    (see :class:`ClaimFile`), and the others wait for it to release the claim or end, then use the product or fail, as
    its build did; none of them claims the build after its wait. The builder builds the product at its published path
    and, once it is complete, creates the product's ready marker beside it; the product counts as published only while
    the marker is there, so a build that did not complete is built again by the next use.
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
        self._ready = path.with_name(f".{path.name}.ready")

    def ensure(self) -> Path:
        """
        :return: the path of the published product, built and published first where absent.
        :raises ParseError: when the build fails.
        """
        if self._ready.exists():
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
        :return: the path of the published product, built by this process if it claims the build, else by the process
            holding the claim, whose release or end is awaited.
        :raises ParseError: when the build fails, here or in the process awaited, or that process ends.
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        claim = ClaimFile(self._path.with_name(f".{self._path.name}.build"), signalled=True)
        outcome = claim.claim()
        if outcome.took:
            try:
                if not self._ready.exists():
                    self._builder.build(self._path)
                    self._ready.touch()
            finally:
                claim.release()
        else:
            self._await_build(claim, outcome)
        return self._path

    def _await_build(self, claim: ClaimFile, outcome: ClaimFile.Outcome) -> None:
        """
        Awaits the release or end of the process holding the build's claim.

        :param claim: the build's claim, which this process did not take
        :param outcome: the outcome of the claim, naming the process holding it
        :raises ParseError: when that process's build failed or the process ended without publishing the product
        """
        log.info("The build of %s by process %s is awaited", self._path, outcome.holder_tag)
        claim.await_holder(outcome)
        if not self._ready.exists():
            raise ParseError(
                language_key=self._builder.language_key,
                source_preview="",
                detail=f"the build of {self._path} by process {outcome.holder_tag} failed or its process ended; the next use builds it",
            )


class ToolchainBuilder(ArtifactBuilder, ABC):
    """A build of a bridge's product by a toolchain command."""

    def _run(self, command: Sequence[str], cwd: Path, product: Path) -> None:
        """
        Runs a toolchain command expected to write the product.

        :param command: the toolchain command.
        :param cwd: the directory the command runs in.
        :param product: the path at which the command writes the product.
        :raises ParseError: when the command fails or writes no product.
        """
        result = supervise.run(list(command), check=False, cwd=str(cwd), capture_output=True, text=True)
        if result.returncode != 0:
            raise ParseError(
                language_key=self.language_key,
                source_preview="",
                detail=f"failed to run {' '.join(command)}:\n{result.stdout}\n{result.stderr}",
            )
        if not product.exists():
            raise ParseError(
                language_key=self.language_key,
                source_preview="",
                detail=f"{' '.join(command)} reported success but wrote no {product.name} at {product}",
            )


class PackageBuilder(ToolchainBuilder):
    """A build running a toolchain command in a bridge's package directory, which writes the product there."""

    def __init__(self, language_key: str, package_dir: Path, command: Sequence[str]) -> None:
        """
        :param language_key: the language of the bridge, for the errors raised.
        :param package_dir: the bridge's package directory, holding the sources the command builds.
        :param command: the toolchain command building the product.
        """
        super().__init__(language_key)
        self._package_dir = package_dir
        self._command = list(command)

    def build(self, path: Path) -> None:
        self._run(self._command, self._package_dir, path)
