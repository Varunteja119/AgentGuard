from contextlib import closing
from pathlib import Path

from agentguard import connect, submit
from app.schemas.actions import Action, Result


def evaluate(path: Path, request_id: str, action: Action) -> Result:
    # Local demo identity. Only the trusted host can choose this context.
    with closing(connect(path)) as db:
        decision, reason = submit(
            db,
            tenant="shop",
            actor="sam",
            role="support",
            request=request_id,
            call=action.model_dump(),
        )
    return Result(decision=decision, reason=reason)
