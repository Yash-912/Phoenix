from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

# What may appear in an image reference, a git reference or a config value. They are later
# used to build tags and compose overrides, so nothing but plain characters gets in here.
IMAGE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/@-]*$"
GIT_REF_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._/@-]*$"
CONFIG_VALUE_PATTERN = r"^[^\x00-\x1f\x7f]*$"


class DeploymentRecord(BaseModel):
    """One deployment, as the user's deploy step reports it.

    Nothing here can set the marker's state or the marker it replaced: a new marker is
    always unverified, and the store finds what it replaced. Extra fields are refused so
    a caller that sends a state is told no, not ignored.
    """

    model_config = ConfigDict(extra="forbid")

    service: str = Field(min_length=1, max_length=200)
    image: str = Field(min_length=1, max_length=500, pattern=IMAGE_PATTERN)
    git_ref: str | None = Field(default=None, min_length=1, max_length=200, pattern=GIT_REF_PATTERN)
    config: dict[str, Annotated[str, Field(max_length=1000, pattern=CONFIG_VALUE_PATTERN)]] = Field(default_factory=dict, max_length=100)


class ApprovalDecision(BaseModel):
    """An answer to one approval request. approver must be on the configured list.

    channel says which route the answer came through and is recorded as given. The caller
    already holds the approval token, so this is an assertion by a trusted caller, the same
    as the approver name. An older client that sends no channel is recorded as "api".
    """

    decision: Literal["approve", "deny"]
    approver: str = Field(min_length=1, max_length=200)
    channel: Literal["api", "dashboard", "slack"] = "api"


class MarkGood(BaseModel):
    """An approver's request to mark one marker good. The name must be on the approver list.

    Nothing else can be sent: the marker is in the path and the new state is not a choice.
    """

    model_config = ConfigDict(extra="forbid")

    approver: str = Field(min_length=1, max_length=200)


class AlertmanagerAlert(BaseModel):
    status: str
    labels: dict[str, str]
    annotations: dict[str, str] = {}
    startsAt: datetime
    endsAt: datetime | None = None
    generatorURL: str | None = None
    fingerprint: str | None = None
    # No label is required here. An alert missing the alertname or the service label is
    # recorded as ignored by intake.classify, not rejected, so it can never be a 422 or a 500.


class AlertmanagerWebhookPayload(BaseModel):
    version: str
    groupKey: str
    status: str
    receiver: str
    alerts: list[AlertmanagerAlert]
