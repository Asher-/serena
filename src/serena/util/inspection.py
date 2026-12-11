# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import os
from collections import Counter
from collections.abc import Callable, Iterator
from typing import TypeVar

from serena.util.file_system import GitignoreParser, scan_directory
from solidlsp.ls_config import LanguageServerId, LanguageServerIdLike

T = TypeVar("T")

log = logging.getLogger(__name__)


def iter_subclasses(
    cls: type[T], recursive: bool = True, inclusion_predicate: Callable[[type[T]], bool] = lambda t: True
) -> Iterator[type[T]]:
    """Iterate over all subclasses of a class, yielding each subclass once (even if it is reachable via multiple base classes).

    :param cls: The class whose subclasses to iterate over.
    :param recursive: If True, also iterate over all subclasses of all subclasses.
    :param inclusion_predicate: a predicate function to decide whether to include a subclass in the result
    """
    seen: set[type] = set()

    def iterate(c: type[T]) -> Iterator[type[T]]:
        for subclass in c.__subclasses__():
            if subclass in seen:
                continue
            seen.add(subclass)
            if inclusion_predicate(subclass):
                yield subclass
            if recursive:
                yield from iterate(subclass)

    yield from iterate(cls)


def compute_language_server_support_composition(
    repo_path: str, ls_ids: list[LanguageServerIdLike] | None = None
) -> dict[LanguageServerIdLike, float]:
    """
    Walks the repository's tree once, skipping what its .gitignore files ignore.

    :param repo_path: the root of the repository
    :param ls_ids: the language servers to count for; if None, the primary server of each robust programming language
    :return: each of ``ls_ids``, in their order, that reads a file of the tree, with the percentage of the files any of
        them reads that it reads; empty when none reads one
    """
    if ls_ids is None:
        ls_ids = list(
            LanguageServerId.iter_all(include_experimental=False, include_secondary=False, include_non_programming_languages=False)
        )
    gitignore_parser = GitignoreParser(repo_path)
    _, files = scan_directory(
        repo_path, recursive=True, is_ignored_dir=gitignore_parser.should_ignore, is_ignored_file=gitignore_parser.should_ignore
    )
    matchers = {ls_id: ls_id.get_source_fn_matcher() for ls_id in ls_ids}
    readers = [[ls_id for ls_id, matcher in matchers.items() if matcher.is_relevant_filename(os.path.basename(f))] for f in files]
    recognised_files = sum(1 for file_readers in readers if file_readers)
    file_counts = Counter(ls_id for file_readers in readers for ls_id in file_readers)
    return {ls_id: file_counts[ls_id] / recognised_files * 100 for ls_id in matchers if ls_id in file_counts}
