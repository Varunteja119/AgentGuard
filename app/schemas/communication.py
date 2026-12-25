"""Strict local corporate tool arguments and typed data snapshots."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.schemas.actions import ToolCommand

ResourceID = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
EmailAddress = Annotated[
    str,
    StringConstraints(
        max_length=254,
        pattern=r"^[a-z0-9][a-z0-9._+-]{0,63}@[a-z0-9][a-z0-9.-]*\.[a-z]{2,24}$",
    ),
]
Version = Annotated[int, Field(gt=0, le=2**31 - 1)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class EmailArguments(StrictModel):
    recipient: EmailAddress
    subject: str = Field(pattern=r"\S", max_length=200)
    body: str = Field(pattern=r"\S", max_length=4000)

    @field_validator("subject")
    @classmethod
    def subject_printable(cls, value):
        if not value.isprintable():
            raise ValueError("invalid subject")
        return value

    @field_validator("body")
    @classmethod
    def body_printable(cls, value):
        if any(not char.isprintable() and char not in "\n\t" for char in value):
            raise ValueError("invalid body")
        return value


class ReadArguments(StrictModel):
    document: ResourceID


class ShareArguments(ReadArguments):
    recipient: EmailAddress
    expected_version: Version


class ExportArguments(StrictModel):
    dataset: ResourceID
    expected_version: Version


class SendEmailCommand(ToolCommand, EmailArguments):
    tool: Literal["send_email"] = "send_email"


class ReadDocumentCommand(ToolCommand, ReadArguments):
    tool: Literal["read_document"] = "read_document"


class ShareDocumentCommand(ToolCommand, ShareArguments):
    tool: Literal["share_document"] = "share_document"


class ExportDataCommand(ToolCommand, ExportArguments):
    tool: Literal["export_data"] = "export_data"


class DocumentContent(StrictModel):
    title: str = Field(pattern=r"\S", max_length=200)
    body: str = Field(pattern=r"\S", max_length=4000)

    _title = field_validator("title")(EmailArguments.subject_printable.__func__)
    _body = field_validator("body")(EmailArguments.body_printable.__func__)


class DatasetRow(StrictModel):
    department: str = Field(pattern=r"^[A-Za-z0-9 _-]{1,80}$")
    metric: str = Field(pattern=r"^[A-Za-z0-9 _-]{1,80}$")
    value: int = Field(ge=-(2**53 - 1), le=2**53 - 1)


class DatasetContent(StrictModel):
    rows: list[DatasetRow] = Field(max_length=100)


class EmailReceipt(StrictModel):
    recipient: EmailAddress
    status: Literal["recorded_locally"] = "recorded_locally"


class DocumentReceipt(DocumentContent):
    document: ResourceID
    version: Version


class ShareReceipt(StrictModel):
    document: ResourceID
    version: Version
    recipient: EmailAddress
    status: Literal["shared_locally"] = "shared_locally"


class ExportReceipt(DatasetContent):
    dataset: ResourceID
    version: Version
