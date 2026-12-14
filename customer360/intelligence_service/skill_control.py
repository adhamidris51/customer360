"""Authenticated chat access to the existing shared skill revision registry."""
from typing import Literal

from fastapi import Depends, HTTPException
from pydantic import Field, model_validator

from .automation_control import verified_chat_actor
from .automation_store import AutomationStore
from .models import StrictModel, RuntimeAssetRevisionCreate, RuntimeAssetPublish


class ChatSkillControl(StrictModel):
    principal_id: str = Field(min_length=1)
    requester_staff_id: str = ""
    audit_turn_id: str | None = None
    background_event: bool = False
    action: Literal["list", "get", "history", "save", "publish"]
    asset_id: str | None = Field(default=None, min_length=1, max_length=128)
    display_name: str | None = Field(default=None, min_length=1, max_length=255)
    content: str | None = Field(default=None, min_length=1, max_length=1_000_000)
    expected_revision_id: str | None = Field(default=None, max_length=255)
    revision_id: str | None = Field(default=None, min_length=1, max_length=255)

    @model_validator(mode="after")
    def consistent(self):
        if self.action != "list" and not self.asset_id:
            raise ValueError("Choose a skill asset_id.")
        if self.action == "save" and (not self.display_name or not self.content or self.expected_revision_id is None):
            raise ValueError("Saving needs display_name, full content and expected_revision_id; use an empty revision for a new skill.")
        if self.action == "publish" and not self.revision_id:
            raise ValueError("Publish the exact saved revision_id.")
        allowed = {"list": set(), "get": {"asset_id"}, "history": {"asset_id"},
                   "save": {"asset_id", "display_name", "content", "expected_revision_id"},
                   "publish": {"asset_id", "revision_id"}}[self.action]
        for name in ("asset_id", "display_name", "content", "expected_revision_id", "revision_id"):
            if getattr(self, name) is not None and name not in allowed:
                raise ValueError(f"{name} does not apply to {self.action}.")
        return self


def control(db, value: ChatSkillControl):
    actor, _, _ = verified_chat_actor(AutomationStore(db), value)
    # The registry enforces strategies.manage, as for the dashboard. Do not grant
    # skill editing merely because someone can schedule or run an analysis.
    assets = db.list_runtime_assets(actor_principal_id=actor)
    if value.action == "list":
        return {"skills": [{k: v for k, v in a.items() if k != "latest_content"}
                           for a in assets if a["asset_type"] == "skill"]}
    asset = next((a for a in assets if a["asset_id"] == value.asset_id), None)
    if asset is not None and asset["asset_type"] != "skill":
        raise ValueError("This control edits skills, not core instructions.")
    if value.action == "save":
        return db.save_runtime_asset_revision(value.asset_id, RuntimeAssetRevisionCreate(
            asset_type="skill", display_name=value.display_name, content=value.content,
            expected_revision_id=value.expected_revision_id), actor_principal_id=actor)
    if asset is None:
        raise KeyError("Skill not found.")
    if value.action == "get":
        published = next((a for a in db.published_runtime_assets() if a["asset_id"] == value.asset_id), None)
        return {"skill": asset, "published": published}
    if value.action == "history":
        return {"history": db.runtime_asset_history(value.asset_id, actor_principal_id=actor)}
    result = db.publish_runtime_asset(value.asset_id, RuntimeAssetPublish(revision_id=value.revision_id),
                                      actor_principal_id=actor)
    return {**result, "effective": "Existing and new conversations read published skills on their next turn. Active task guidance remains frozen for its run."}


def register(app, db, service_access):
    @app.post("/internal/v1/skills/chat-control", dependencies=[Depends(service_access)])
    def skill_control(value: ChatSkillControl):
        try:
            return control(db, value)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except KeyError as error:
            raise HTTPException(404, str(error)) from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
