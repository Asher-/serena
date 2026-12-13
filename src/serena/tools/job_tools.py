"""
The tools that report, list and cancel the jobs a tool runs detached (convention://global/tool/long_running).
"""

from serena.tools.tools_base import Tool, ToolCallError, ToolMarkerSymbolicRead


class JobStatusTool(Tool, ToolMarkerSymbolicRead):
    """
    Reports the status of a job a tool runs detached: its phase, its progress, the unit it works on and its error, and, once
    it has ended, its result.
    """

    def apply(self, job_uri: str) -> str:
        """
        Reports the status of a job. Once the job has ended, its status is reported once and the job dropped.

        :param job_uri: the job's URI, as the tool that started it returned it
        :return: the job's phase, progress and error, and its result once it has ended
        """
        job = self.agent.job_service.get(job_uri)
        if job is None or (job.ended.is_set() and not self.agent.job_service.drop(job_uri)):
            raise ToolCallError(f"Error: no job {job_uri}: it never ran here, or its end was already reported.")
        return job.status()


class JobListTool(Tool, ToolMarkerSymbolicRead):
    """
    Lists the jobs tools run detached, which job_status reports and job_cancel cancels.
    """

    def apply(self) -> str:
        """
        Lists the jobs, in the order they were started.

        :return: one line per job: its URI, phase and progress
        """
        return "\n".join(job.status().split("\n")[0] for job in self.agent.job_service.jobs()) or "No jobs."


class JobCancelTool(Tool, ToolMarkerSymbolicRead):
    """
    Cancels a job a tool runs detached: a queued job ends before it starts, a running one stops at its next unit.
    """

    def apply(self, job_uri: str) -> str:
        """
        Cancels a job; its end is then sent by message to the session that started it, or else reported by job_status.

        :param job_uri: the job's URI, as the tool that started it returned it
        :return: the job's status as the cancel left it
        """
        job = self.agent.job_service.cancel(job_uri)
        if job is None:
            raise ToolCallError(f"Error: no job {job_uri}: it never ran here, or its end was already reported.")
        return job.status()
