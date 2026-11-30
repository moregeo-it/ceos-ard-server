from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.models.comment import ThreadStatus

# Markdown; long enough for a detailed review, short enough to keep threads readable
CommentBody = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10000)]


class CommentAuthor(BaseModel):
    user_id: str | None = Field(description="The author's account in the editor; null once the account is deleted")
    github_id: str = Field(description="The author's GitHub account id, which never changes")
    username: str = Field(description="The author's GitHub username at the time")


class CommentResponse(BaseModel):
    id: str
    author: CommentAuthor
    body: str | None = Field(description="Markdown; null for a deleted comment that has replies after it")
    deleted: bool
    created_at: datetime
    edited_at: datetime | None = None


class TextPosition(BaseModel):
    """A range of the file's text, in UTF-16 code units with `\\n` line breaks, as editors and browsers count."""

    model_config = ConfigDict(populate_by_name=True)

    from_: int = Field(alias="from")
    to: int
    start_line: int = Field(description="1-based")
    end_line: int = Field(description="1-based, inclusive")


class LineRange(BaseModel):
    start: int
    end: int


class ThreadAnchor(BaseModel):
    view: Literal["source", "preview", "form"] = Field(description="Where the text was selected")
    field: str | None = Field(
        description="JSON Pointer of the field the text is in: in the YAML file, where it is now if found, or in the form data of other formats"
    )
    quote: str = Field(description="The selected text")
    prefix: str = Field(description="The text before it, up to 30 characters")
    suffix: str = Field(description="The text after it, up to 30 characters")
    lines: LineRange = Field(description="The lines of the selection when the thread was started")
    commit: str | None = Field(description="The commit the workspace was at then")
    position: TextPosition | None = Field(description="Where the text is now; null if it can't be found")


class ThreadResponse(BaseModel):
    id: str
    workspace_id: str
    path: str
    previous_paths: list[str]
    status: ThreadStatus
    outdated: bool = Field(description="The file no longer exists in the workspace, or the selected text can't be found in it")
    anchor: ThreadAnchor | None = Field(description="The selected text the thread is on; null for the whole file")
    created_by: CommentAuthor
    created_at: datetime
    updated_at: datetime
    resolved_by: CommentAuthor | None = None
    resolved_at: datetime | None = None
    comments: list[CommentResponse]


class SourceSelection(BaseModel):
    """Text selected in the source of the file, as saved."""

    model_config = ConfigDict(populate_by_name=True)

    view: Literal["source"]
    from_: int = Field(alias="from", ge=0, description="UTF-16 offset in the text with `\\n` line breaks")
    to: int = Field(gt=0)
    text: str = Field(min_length=1, max_length=10000, description="The selected text, as the client has it")


class FormSelection(BaseModel):
    """Text selected in a field of the form editor, with its context in the field's value."""

    view: Literal["form"]
    field: str = Field(description="JSON Pointer of the field in the form data, e.g. /description")
    text: str = Field(min_length=1, max_length=10000, description="The selected text")
    prefix: str = Field("", max_length=1000, description="The text of the field before it")
    suffix: str = Field("", max_length=1000, description="The text of the field after it")


Selection = Annotated[SourceSelection | FormSelection, Field(discriminator="view")]


class ThreadCreateRequest(BaseModel):
    path: str = Field(..., min_length=1, description="The file the thread is about")
    body: CommentBody
    selection: Selection | None = Field(None, description="The text the thread is on; the whole file if omitted")


class ThreadUpdateRequest(BaseModel):
    status: ThreadStatus


class CommentRequest(BaseModel):
    body: CommentBody
