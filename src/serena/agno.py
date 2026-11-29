# SPDX-License-Identifier: GPL-3.0-or-later

import argparse
import logging
import os
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from agno.agent import Agent
from agno.db.sqlite import SqliteDb
from agno.memory import MemoryManager
from agno.models.base import Model
from agno.tools.function import Function
from agno.tools.toolkit import Toolkit
from dotenv import load_dotenv
from sensai.util.logging import LogTime

from serena.agent import SerenaAgent, Tool
from serena.config.context_mode import SerenaAgentContext
from serena.constants import REPO_ROOT
from serena.util.exception import show_fatal_exception_safe

log = logging.getLogger(__name__)


class SerenaAgnoToolkit(Toolkit):
    def __init__(self, serena_agent: SerenaAgent):
        super().__init__("Serena")
        for tool in serena_agent.get_exposed_tool_instances():
            self.functions[tool.get_name_from_cls()] = self._create_agno_function(tool)
        log.info("Agno agent functions: %s", list(self.functions.keys()))

    @staticmethod
    def _create_agno_function(tool: Tool) -> Function:
        def entrypoint(**kwargs: Any) -> str:
            if "kwargs" in kwargs:
                # Agno sometimes passes a kwargs argument explicitly, so we merge it
                kwargs.update(kwargs["kwargs"])
                del kwargs["kwargs"]
            log.info(f"Calling tool {tool}")
            return tool.apply_ex(log_call=True, catch_exceptions=True, **kwargs)

        function = Function.from_callable(tool.get_apply_fn())
        function.name = tool.get_name_from_cls()
        function.entrypoint = entrypoint
        function.skip_entrypoint_processing = True
        return function


class SerenaAgnoAgentProvider:
    _agent: Agent | None = None
    _creations: "dict[type[SerenaAgnoAgentProvider], Future[Agent]]" = {}
    """
    the agent's creation, keyed by the class; the caller whose future a single setdefault stores creates the agent, and
    every other caller receives that future's agent or failure
    """

    @classmethod
    def get_agent(cls, model: Model) -> Agent:
        """
        Returns the singleton instance of the Serena agent or creates it with the given parameters if it doesn't exist.

        NOTE: This is very ugly with poor separation of concerns, but the way in which the Agno UI works (reloading the
            module that defines the `app` variable) essentially forces us to do something like this.

        :param model: the large language model to use for the agent
        :return: the agent instance
        """
        agent = cls._agent
        if agent is not None:
            return agent

        # elect the creating caller, or receive the elected caller's agent or failure
        creation: Future[Agent] = Future()
        elected = cls._creations.setdefault(SerenaAgnoAgentProvider, creation)
        if elected is not creation:
            return elected.result()
        return cls._create_as_elected(model, creation)

    @classmethod
    def _create_as_elected(cls, model: Model, creation: "Future[Agent]") -> Agent:
        """
        Creates the agent as the caller elected to; a creation that fails reaches every caller waiting on it and withdraws
        the election, so that only a later caller creates anew.

        :param model: the large language model to use for the agent
        :param creation: the elected caller's future, set to the agent or to the failure
        :return: the agent
        """
        try:
            agent = cls._create_agent(model)
        except BaseException as e:
            del cls._creations[SerenaAgnoAgentProvider]
            creation.set_exception(e)
            raise
        cls._agent = agent
        creation.set_result(agent)
        return agent

    @classmethod
    def _create_agent(cls, model: Model) -> Agent:
        """
        :param model: the large language model to use for the agent
        :return: a new agent
        """
        # change to Serena root
        os.chdir(REPO_ROOT)
        load_dotenv()

        project_file = cls._project_file_from_arguments()
        with LogTime("Loading Serena agent"):
            try:
                serena_agent = SerenaAgent(project_file, context=SerenaAgentContext.load("agent"))
            except Exception as e:
                show_fatal_exception_safe(e)
                raise
        return cls._agno_agent(model, serena_agent, cls._fresh_database_path())

    @staticmethod
    def _project_file_from_arguments() -> str | None:
        """
        :return: the absolute, normalised path of the project (or project.yml file) the command line names, a relative one
            taken from the Serena root; None if it names none
        """
        parser = argparse.ArgumentParser(description="Serena coding assistant")

        # a mutually exclusive group of two arguments, both pointing to the same destination
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--project-file", required=False, help="Path to the project (or project.yml file).")
        group.add_argument("--project", required=False, help="Path to the project (or project.yml file).")
        args = parser.parse_args()

        args_project_file = args.project or args.project_file
        if not args_project_file:
            return None
        project_file = Path(args_project_file).resolve()
        if not project_file.is_absolute():
            project_file = Path(REPO_ROOT) / args_project_file
        return str(project_file.resolve())

    @staticmethod
    def _fresh_database_path() -> Path:
        """
        Deletes the agent's database, kept on disk so that agno-ui works as a conversation although no history is kept
        between sessions. This might collide with custom options for the agent, like adding vector-search based tools.

        :return: the path of the database, which does not exist
        """
        sql_db_path = (Path("temp") / "agno_agent_storage.db").absolute()
        sql_db_path.parent.mkdir(exist_ok=True)
        log.info(f"Deleting DB from PID {os.getpid()}")
        if sql_db_path.exists():
            sql_db_path.unlink()
        return sql_db_path

    @staticmethod
    def _agno_agent(model: Model, serena_agent: SerenaAgent, sql_db_path: Path) -> Agent:
        """
        :param model: the large language model to use for the agent
        :param serena_agent: the Serena agent whose tools the agent uses
        :param sql_db_path: the path of the agent's database (see :meth:`_fresh_database_path`)
        :return: a new agent
        """
        agno_agent = Agent(
            name="Serena",
            model=model,
            db=SqliteDb(db_file=str(sql_db_path)),
            description="A fully-featured coding assistant",
            tools=[SerenaAgnoToolkit(serena_agent)],
            # tool calls are shown in the UI, configurable per tool; detailed logs come from the serena logger
            markdown=True,
            system_message=serena_agent.create_system_prompt(),
            telemetry=False,
            memory_manager=MemoryManager(),
            add_history_to_context=True,
            num_history_runs=100,  # you might want to adjust this (expense vs. history awareness)
        )
        log.info(f"Agent instantiated: {agno_agent}")
        return agno_agent
