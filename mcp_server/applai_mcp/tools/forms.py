"""Application forms: Claude answers the posting's questions; the user's browser fills them; the user submits."""
from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import ToolAnnotations
from pydantic import Field

from applai_mcp.models import ApplicationId, FormAnswerInput, FormAnswersResult, FormGuide
from applai_mcp.state import state
from applai_mcp.tools.scoring import READ_ONLY

# Stores answers in ApplAI only; nothing is filled or sent
ANSWER = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)


def register(server: MCPServer) -> None:
    @server.tool(annotations=READ_ONLY)
    async def get_form_context(
        ctx: Context,
        application_id: ApplicationId,
        refresh: Annotated[bool, Field(description="Read the form from the company's ATS again")] = False,
    ) -> FormGuide:
        """
        The application form of an application that waits in the dashboard: its questions, the job, the
        profile (with the salary floor and target) and the rules for answering. Greenhouse, Ashby, Lever,
        Personio, Recruitee and JOIN forms only; 'unavailable' says why when there is none. Use the application_id from
        generate_application or list_applications (include_unsent).
        """
        context = await state(ctx).api.form_context(application_id, refresh)
        return FormGuide(**context.model_dump())

    @server.tool(annotations=ANSWER)
    async def record_form_answers(
        ctx: Context,
        application_id: ApplicationId,
        answers: Annotated[list[FormAnswerInput], Field(min_length=1, max_length=200)],
        revise: Annotated[bool, Field(description="Replace answers already recorded. Only when the user asked "
                                                  "you to change them")] = False,
    ) -> FormAnswersResult:
        """
        Store your answers to the form from get_form_context, all in one call. ApplAI checks each against
        its field and lists problems to fix. Nothing is filled or sent: the user opens the form with Fill &
        open in the dashboard, checks it and submits it themselves.
        """
        payload = {"answers": [a.model_dump() for a in answers], "revise": revise}
        plan = await state(ctx).api.record_form_answers(application_id, payload)
        return FormAnswersResult(**plan.model_dump())
