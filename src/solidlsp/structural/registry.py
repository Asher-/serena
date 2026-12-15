"""Structural backend registry: maps languages and file extensions to :class:`StructuralLanguage` instances.

Callers that need a structural backend for a given file (Serena's cursor layer,
refactor tooling, upcoming LSP wrappers) go through :class:`StructuralBackendRegistry`
rather than importing each backend directly. The registry is the single place where
language -> backend bindings are declared, which keeps consumers from knowing about
every concrete backend and lets optional backends (libclang / swift bridge) stay
lazy until something asks for them.

Registry semantics:

* Each language is registered with a factory callable and a set of file extensions.
* The factory is invoked at most once per language; the returned instance is
  memoized and reused. Backends are trusted to be stateless over their inputs,
  so reuse is safe.
* :meth:`StructuralBackendRegistry.for_relative_path` looks up by the file's
  lowercase extension; :meth:`StructuralBackendRegistry.for_language` looks up
  by the normalized language key (``"python"``, ``"cpp"``, ``"markdown"``,
  ``"swift"``). Both return ``None`` when the language is unsupported so
  callers can fall back cleanly.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from solidlsp.structural.backends.plaintext import PlaintextFloor
    from solidlsp.structural.base import StructuralLanguage


class StructuralBackendRegistry:
    """Registry mapping language keys and file extensions to structural backends.

    Factories are stored lazily so that importing the registry does not force a
    concrete backend import (libclang / swift bridge) until the corresponding
    language is first requested.

    :ivar _factories: map from normalized language key to a zero-argument factory
        that returns a :class:`StructuralLanguage` instance.
    :ivar _instances: memoized backend instances keyed by language; populated on
        the first :meth:`for_language` call for that key.
    :ivar _language_by_extension: map from lowercase file extension (including
        the leading ``.``) to normalized language key.
    """

    def __init__(self) -> None:
        self._factories: dict[str, Callable[[], StructuralLanguage]] = {}
        self._instances: dict[str, StructuralLanguage] = {}
        self._language_by_extension: dict[str, str] = {}
        # optional unknown-extension fallback (the tree-sitter rung, spec-v2 §5.8);
        # consulted by structural_backend_for only after the explicit map misses
        self._fallback_resolver: Callable[[str], "StructuralLanguage | None"] | None = None

    def register(
        self,
        language: str,
        extensions: Iterable[str],
        factory: Callable[[], StructuralLanguage],
    ) -> None:
        """Register ``factory`` as the structural backend constructor for ``language``.

        :param language: normalized language key (lowercase, e.g. ``"python"``).
        :param extensions: file extensions this backend should match. Each must
            start with ``.`` and is matched case-insensitively.
        :param factory: zero-argument callable returning a
            :class:`StructuralLanguage` instance. Invoked at most once per
            language; the result is memoized.
        """
        # validate inputs so misregistrations fail loudly at registration time
        if not language:
            raise ValueError("language key must be a non-empty string")
        language_key = language.lower()

        # record extension -> language mapping, normalized to lowercase with leading dot
        for ext in extensions:
            if not ext.startswith("."):
                raise ValueError(f"extension must start with '.': {ext!r}")
            self._language_by_extension[ext.lower()] = language_key

        # store the factory; any previously cached instance for this language is dropped, and closed with it
        self._factories[language_key] = factory
        _close_backend(self._instances.pop(language_key, None))

    def for_language(self, language: str) -> "StructuralLanguage | None":
        """Return the backend registered for ``language``, or ``None`` if unsupported.

        The backend is instantiated on first access and memoized for subsequent
        calls. Lookups are case-insensitive.

        :param language: language key to resolve.
        :return: the memoized backend or ``None`` when no factory is registered.
        """
        # normalize the key before lookup; unregistered languages return None
        key = language.lower()
        factory = self._factories.get(key)
        if factory is None:
            return None

        # instantiate on first access, then reuse
        instance = self._instances.get(key)
        if instance is None:
            instance = factory()
            self._instances[key] = instance
        return instance

    def for_relative_path(self, relative_path: str) -> "StructuralLanguage | None":
        """Return the backend matching the extension of ``relative_path``.

        :param relative_path: POSIX-style path relative to a project root. Only
            the suffix is used; the rest of the path is ignored.
        :return: the backend registered for the file's extension, or ``None``
            when the extension is not mapped to any language.
        """
        # extract the lowercase suffix and route through the language map
        suffix = PurePosixPath(relative_path).suffix.lower()
        if not suffix:
            return None
        language_key = self._language_by_extension.get(suffix)
        if language_key is None:
            return None
        return self.for_language(language_key)

    def register_fallback(self, resolver: Callable[[str], "StructuralLanguage | None"]) -> None:
        """Register the unknown-extension fallback resolver (the tree-sitter rung).

        :param resolver: a callable taking a relative path and returning a
            structural backend for it, or ``None``. Consulted by
            :meth:`structural_backend_for` only when the explicit extension map
            has no entry, so the explicit backends always win.
        """
        self._fallback_resolver = resolver

    def default_backend_for_unknown_extension(self, relative_path: str) -> "StructuralLanguage | None":
        """Return the fallback backend for an extension no explicit backend owns.

        Returns ``None`` when an explicit backend already claims the extension (so
        the explicit backend is never shadowed), when no fallback is registered,
        or when the fallback itself declines the path.

        :param relative_path: POSIX-style path relative to a project root.
        :return: the fallback backend, or ``None``.
        """
        # explicit backends win: never let the fallback shadow a registered extension
        if self.for_relative_path(relative_path) is not None:
            return None
        if self._fallback_resolver is None:
            return None
        return self._fallback_resolver(relative_path)

    def structural_backend_for(self, relative_path: str) -> "StructuralLanguage | None":
        """Return the structural backend serving ``relative_path``: explicit first, then fallback.

        The single resolver the cursor layer consults, so the explicit
        extension-keyed backends and the tree-sitter fallback rung compose behind
        one call. ``None`` means neither claims the file (the caller drops to the
        plaintext floor).

        :param relative_path: POSIX-style path relative to a project root.
        :return: the explicit backend for the extension, else the fallback
            backend, else ``None``.
        """
        return self.for_relative_path(relative_path) or self.default_backend_for_unknown_extension(relative_path)

    def close(self) -> None:
        """Close every backend this registry made, for an owner that discards the registry.

        A backend running a bridge process stops it here; one with no ``close`` is left as it is. The registry makes no
        backend after the close that a later lookup does not make anew, and a second close closes none again.
        """
        while self._instances:
            _, instance = self._instances.popitem()
            _close_backend(instance)

    def registered_languages(self) -> frozenset[str]:
        """Return the set of normalized language keys currently registered.

        :return: immutable snapshot of registered language keys.
        """
        return frozenset(self._factories)


def _close_backend(backend: "StructuralLanguage | None") -> None:
    """:param backend: a backend a registry made, closed if it has a ``close`` (the bridge-backed backends do), or None, closing none."""
    close = getattr(backend, "close", None)
    if close is not None:
        close()


def _python_backend_factory() -> "StructuralLanguage":
    # lazy import so registry consumers do not pay Python-backend import cost until needed
    from solidlsp.structural.backends.python import PythonStructuralLanguage

    return PythonStructuralLanguage()


def _cpp_backend_factory() -> "StructuralLanguage":
    # lazy import: the libclang-backed C++ backend only imports when requested
    from solidlsp.structural.backends.cpp import CppStructuralLanguage

    return CppStructuralLanguage()


def _markdown_backend_factory() -> "StructuralLanguage":
    # lazy import: markdown-it-py is only loaded when the markdown backend is requested
    from solidlsp.structural.backends.markdown import MarkdownStructuralLanguage

    return MarkdownStructuralLanguage()


def _json_backend_factory() -> "StructuralLanguage":
    # lazy import: the hand-rolled JSON CST parser only loads when the backend is requested
    from solidlsp.structural.backends.json import JsonStructuralLanguage

    return JsonStructuralLanguage()


def _yaml_backend_factory() -> "StructuralLanguage":
    # lazy import: ruamel.yaml is only loaded when the yaml backend is requested
    from solidlsp.structural.backends.yaml import YamlStructuralLanguage

    return YamlStructuralLanguage()


def _toml_backend_factory() -> "StructuralLanguage":
    # lazy import: tomlkit is only loaded when the toml backend is requested
    from solidlsp.structural.backends.toml import TomlStructuralLanguage

    return TomlStructuralLanguage()


def _swift_backend_factory(session: str | None) -> "StructuralLanguage":
    # lazy import: the swift bridge subprocess is only spun up when requested
    from solidlsp.structural.backends.swift import SwiftStructuralLanguage

    return SwiftStructuralLanguage(session=session)


def _typescript_backend_factory(session: str | None) -> "StructuralLanguage":
    # lazy import: the typescript bridge subprocess is only spun up when requested
    from solidlsp.structural.backends.typescript import TypeScriptStructuralLanguage

    return TypeScriptStructuralLanguage(session=session)


def _go_backend_factory(session: str | None) -> "StructuralLanguage":
    # lazy import: the go bridge subprocess is only spun up when requested
    from solidlsp.structural.backends.go import GoStructuralLanguage

    return GoStructuralLanguage(session=session)


def _rust_backend_factory(session: str | None) -> "StructuralLanguage":
    # lazy import: the rust bridge subprocess is only spun up when requested
    from solidlsp.structural.backends.rust import RustStructuralLanguage

    return RustStructuralLanguage(session=session)


def _java_backend_factory(session: str | None) -> "StructuralLanguage":
    # lazy import: the java bridge subprocess is only spun up when requested
    from solidlsp.structural.backends.java import JavaStructuralLanguage

    return JavaStructuralLanguage(session=session)


def _ruby_backend_factory(session: str | None) -> "StructuralLanguage":
    # lazy import: the ruby bridge subprocess is only spun up when requested.
    # Prism ships as a Ruby stdlib module since Ruby 3.3, so no gem install
    # step is needed -- only a recent enough ruby binary on PATH.
    from solidlsp.structural.backends.ruby import RubyStructuralLanguage

    return RubyStructuralLanguage(session=session)


def _csharp_backend_factory(session: str | None) -> "StructuralLanguage":
    # lazy import: the csharp bridge subprocess is only spun up when requested
    # and `dotnet build` runs on demand on the first request.
    from solidlsp.structural.backends.csharp import CSharpStructuralLanguage

    return CSharpStructuralLanguage(session=session)


def _tree_sitter_fallback(relative_path: str) -> "StructuralLanguage | None":
    # lazy import: the tree-sitter language pack loads only when an unknown
    # extension actually reaches the fallback, keeping registry construction cheap.
    from solidlsp.structural.backends.treesitter import tree_sitter_fallback_resolver

    return tree_sitter_fallback_resolver(relative_path)


def default_structural_backend_registry(session: str | None = None) -> StructuralBackendRegistry:
    """Build the default registry pre-populated with Serena's thirteen structural backends.

    The default registry covers the languages that currently have a
    :class:`StructuralLanguage` implementation: Python, C++, Markdown, Swift,
    JSON, YAML, TOML, TypeScript, Go, Rust, Java, Ruby and C#. Backends are
    registered with lazy factories so simply constructing the registry imposes
    no import cost beyond this module itself.

    :param session: the key of the session whose bridges the bridge-backed backends run, or None outside any session.
    :return: a fresh :class:`StructuralBackendRegistry` with defaults registered.
    """
    registry = StructuralBackendRegistry()

    # Python: libcst-backed backend; the only one with a widened walk_nodes today.
    registry.register("python", [".py", ".pyi"], _python_backend_factory)

    # C++: libclang range-anchored backend; walk_nodes still defaults to walk_symbols.
    registry.register(
        "cpp",
        [".cpp", ".cc", ".cxx", ".c", ".h", ".hpp", ".hxx"],
        _cpp_backend_factory,
    )

    # Markdown: markdown-it-py range-anchored backend.
    registry.register("markdown", [".md", ".markdown"], _markdown_backend_factory)

    # Swift: SwiftSyntax via subprocess bridge; kept lazy because it spawns a process on first use.
    registry.register("swift", [".swift"], lambda: _swift_backend_factory(session))

    # JSON: in-house round-trip CST backend; no LSP component, structural-only.
    registry.register("json", [".json"], _json_backend_factory)

    # YAML: ruamel.yaml round-trip backend; no LSP component, structural-only.
    registry.register("yaml", [".yaml", ".yml"], _yaml_backend_factory)

    # TOML: tomlkit round-trip backend; no LSP component, structural-only.
    registry.register("toml", [".toml"], _toml_backend_factory)

    # TypeScript: TS compiler via Node.js subprocess bridge; lazy because it spawns a process on first use.
    registry.register("typescript", [".ts", ".mts", ".cts"], lambda: _typescript_backend_factory(session))

    # Go: go/ast via subprocess bridge; lazy because it spawns a process on first use.
    registry.register("go", [".go"], lambda: _go_backend_factory(session))

    # Rust: syn via subprocess bridge; lazy because it spawns a process on first use
    # and cargo builds on demand on the first request.
    registry.register("rust", [".rs"], lambda: _rust_backend_factory(session))

    # Java: javaparser-core via subprocess bridge; lazy because it spawns a
    # process on first use and mvn package builds on demand on the first request.
    registry.register("java", [".java"], lambda: _java_backend_factory(session))

    # Ruby: Prism via subprocess bridge; lazy because it spawns a process on
    # first use. Prism is stdlib since Ruby 3.3, so no gem install is needed.
    registry.register("ruby", [".rb"], lambda: _ruby_backend_factory(session))

    # C#: Roslyn via subprocess bridge; lazy because it spawns a process on
    # first use and `dotnet build` runs on demand on the first request.
    registry.register("csharp", [".cs"], lambda: _csharp_backend_factory(session))

    # tree-sitter fallback rung (spec-v2 §5.8): the unknown-extension resolver,
    # below the explicit thirteen, so any unmapped-but-parseable file still reads
    # structurally instead of dropping straight to the plaintext floor.
    registry.register_fallback(_tree_sitter_fallback)

    return registry


def default_plaintext_floor() -> PlaintextFloor:
    """Construct the universal plaintext floor -- the read ladder's bottom rung.

    The floor (spec-v2 §5.1 rung3) is the terminal fallback consulted for any file
    no LSP or structural rung claims. It is deliberately NOT a
    :class:`StructuralLanguage` (a file's bytes are not an AST), so it lives outside
    the extension-keyed backend registry; this factory is co-located here as the one
    place the cursor layer obtains it, mirroring
    :func:`default_structural_backend_registry`.

    :return: a fresh :class:`~solidlsp.structural.backends.plaintext.PlaintextFloor`.
    """
    from solidlsp.structural.backends.plaintext import PlaintextFloor

    return PlaintextFloor()


__all__ = [
    "StructuralBackendRegistry",
    "default_plaintext_floor",
    "default_structural_backend_registry",
]
