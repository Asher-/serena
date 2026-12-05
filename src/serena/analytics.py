# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING

from dotenv import load_dotenv

from solidlsp.util.serial_executor import SerialExecutor

if TYPE_CHECKING:
    # Imported for annotations only: loading the anthropic package costs seconds on some
    # machines (see #2012) and is only needed when the Anthropic token counter is used.
    from anthropic.types import MessageTokensCount

log = logging.getLogger(__name__)


class TokenCountEstimator(ABC):
    @abstractmethod
    def estimate_token_count(self, text: str) -> int:
        """
        Estimate the number of tokens in the given text.
        This is an abstract method that should be implemented by subclasses.
        """


class TiktokenCountEstimator(TokenCountEstimator):
    """
    Approximate token count using tiktoken.
    """

    def __init__(self, model_name: str = "gpt-4o"):
        """
        The tokenizer will be downloaded on the first initialization, which may take some time.

        :param model_name: see `tiktoken.model` to see available models.
        """
        import tiktoken

        log.info(f"Loading tiktoken encoding for model {model_name}, this may take a while on the first run.")
        self._encoding = tiktoken.encoding_for_model(model_name)

    def estimate_token_count(self, text: str) -> int:
        return len(self._encoding.encode_ordinary(text))


class AnthropicTokenCount(TokenCountEstimator):
    """
    The exact count using the Anthropic API.
    Counting is free, but has a rate limit and will require an API key,
    (typically, set through an env variable).
    See https://docs.anthropic.com/en/docs/build-with-claude/token-counting
    """

    def __init__(self, model_name: str, api_key: str | None = None):
        import anthropic

        self._model_name = model_name
        if api_key is None:
            load_dotenv()
        self._anthropic_client = anthropic.Anthropic(api_key=api_key)

    def _send_count_tokens_request(self, text: str) -> MessageTokensCount:
        return self._anthropic_client.messages.count_tokens(
            model=self._model_name,
            messages=[{"role": "user", "content": text}],
        )

    def estimate_token_count(self, text: str) -> int:
        return self._send_count_tokens_request(text).input_tokens


class CharCountEstimator(TokenCountEstimator):
    """
    A naive character count estimator that estimates tokens based on character count.
    """

    def __init__(self, avg_chars_per_token: int = 4):
        self._avg_chars_per_token = avg_chars_per_token

    def estimate_token_count(self, text: str) -> int:
        # Assuming an average of 4 characters per token
        return len(text) // self._avg_chars_per_token


_registered_token_estimator_instances_cache: dict[RegisteredTokenCountEstimator, TokenCountEstimator] = {}


class RegisteredTokenCountEstimator(Enum):
    TIKTOKEN_GPT4O = "TIKTOKEN_GPT4O"
    ANTHROPIC_CLAUDE_SONNET_4 = "ANTHROPIC_CLAUDE_SONNET_4"
    CHAR_COUNT = "CHAR_COUNT"

    @classmethod
    def get_valid_names(cls) -> list[str]:
        """
        Get a list of all registered token count estimator names.
        """
        return [estimator.name for estimator in cls]

    def _create_estimator(self) -> TokenCountEstimator:
        match self:
            case RegisteredTokenCountEstimator.TIKTOKEN_GPT4O:
                return TiktokenCountEstimator(model_name="gpt-4o")
            case RegisteredTokenCountEstimator.ANTHROPIC_CLAUDE_SONNET_4:
                return AnthropicTokenCount(model_name="claude-sonnet-4-6")
            case RegisteredTokenCountEstimator.CHAR_COUNT:
                return CharCountEstimator(avg_chars_per_token=4)
            case _:
                raise ValueError(f"Unknown token count estimator: {self}")

    def load_estimator(self) -> TokenCountEstimator:
        estimator_instance = _registered_token_estimator_instances_cache.get(self)
        if estimator_instance is None:
            estimator_instance = self._create_estimator()
            _registered_token_estimator_instances_cache[self] = estimator_instance
        return estimator_instance


class ToolUsageStats:
    """
    A class to record and manage tool usage statistics.
    """

    def __init__(
        self, token_count_estimator: RegisteredTokenCountEstimator = RegisteredTokenCountEstimator.TIKTOKEN_GPT4O, tool_names: Iterable[str] = ()
    ):
        """
        :param token_count_estimator: the estimator of the tokens of a call's input and output
        :param tool_names: the tools whose owners are made now, none started before its tool's first recording; the owner
            of another tool is made at that tool's first recording
        """
        self._token_count_estimator = token_count_estimator.load_estimator()
        self._token_estimator_name = token_count_estimator.value
        self._tool_stats: dict[str, ToolUsageStats.Entry] = {}
        """
        the statistics of each tool; each tool's entry changed only by that tool's owner (see :meth:`_owner`), each change
        replacing one immutable entry, so that a read takes them as they stand without waiting on it
        """
        self._owners: dict[str, SerialExecutor] = {}
        """the owner of each tool's entry, elected by one setdefault at the tool's first recording and kept for the life of
        the statistics; a recording is posted to it without waiting
        (decision://serena/lock_removal/tool_usage_stats_permanent_per_tool_owners)"""
        for tool_name in tool_names:
            self._owner(tool_name)
        self._recorded: set[str] = set()
        """the tools recorded at least once, whose owners have been started"""
        self._closed = False

    @property
    def token_estimator_name(self) -> str:
        """
        Get the name of the registered token count estimator used.
        """
        return self._token_estimator_name

    @dataclass(kw_only=True, frozen=True)
    class Entry:
        num_times_called: int = 0
        input_tokens: int = 0
        output_tokens: int = 0

        def after_call(self, input_tokens: int, output_tokens: int) -> "ToolUsageStats.Entry":
            """
            :return: the entry updated with the number of tokens used for a single call
            """
            return replace(
                self,
                num_times_called=self.num_times_called + 1,
                input_tokens=self.input_tokens + input_tokens,
                output_tokens=self.output_tokens + output_tokens,
            )

    def _estimate_token_count(self, text: str) -> int:
        return self._token_count_estimator.estimate_token_count(text)

    def get_stats(self, tool_name: str) -> ToolUsageStats.Entry:
        """
        Get the current usage statistics for a specific tool, which reflect every recording applied so far.
        """
        return self._tool_stats.get(tool_name, ToolUsageStats.Entry())

    def record_tool_usage(self, tool_name: str, input_str: str, output_str: str) -> None:
        """
        Records a call of a tool without waiting: the statistics reflect it once the tool's owner has applied it, and at the
        latest once :meth:`close` returns.
        """

        def record() -> None:
            # the statistics of a closed agent take no further call
            if not self._closed:
                input_tokens = self._estimate_token_count(input_str)
                output_tokens = self._estimate_token_count(output_str)
                self._tool_stats[tool_name] = self._tool_stats.get(tool_name, ToolUsageStats.Entry()).after_call(
                    input_tokens, output_tokens
                )

        self._recorded.add(tool_name)
        self._owner(tool_name).post(record)

    def _owner(self, tool_name: str) -> SerialExecutor:
        """
        :param tool_name: the name of a tool
        :return: the owner of the tool's entry; the recordings of different tools never wait on each other
        """
        owner = self._owners.get(tool_name)
        if owner is None:
            candidate = SerialExecutor(f"tool-usage-stats[{tool_name}]", starts_on_first_work=True)
            owner = self._owners.setdefault(tool_name, candidate)
            if owner is not candidate:
                candidate.retire()
        return owner

    def close(self) -> None:
        """
        Closes the statistics once they reflect every recording made before this call; a later recording or clearing does
        nothing. Called at the agent's shutdown.
        """
        if self._closed:
            return
        for tool_name in list(self._recorded):
            self._owners[tool_name].run(lambda: None)
        self._closed = True
        for owner in list(self._owners.values()):
            owner.retire()

    def get_tool_stats_dict(self) -> dict[str, dict[str, int]]:
        # the entries as they stand, taken in one step, so that no recording changes the mapping while it is read
        return {name: asdict(entry) for name, entry in dict(self._tool_stats).items()}

    def clear(self) -> None:
        """
        Discards the recordings made before this call; on closed statistics, does nothing.
        """
        for tool_name, owner in list(self._owners.items()):
            self._clear_entry(tool_name, owner)

    def _clear_entry(self, tool_name: str, owner: SerialExecutor) -> None:
        """
        Discards the recordings of one tool made before this call, on the tool's owner; on closed statistics, whose owners
        are retired, does nothing.
        """

        def clear_entry() -> None:
            if not self._closed:
                self._tool_stats.pop(tool_name, None)

        try:
            owner.run(clear_entry)
        except SerialExecutor.Ended:
            pass
