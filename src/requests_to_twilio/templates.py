"""Create WhatsApp content templates and submit them to Meta for approval.

Any message a survey sends *before* the respondent has replied is
business-initiated, and WhatsApp requires those to come from an approved
template. Since 1 April 2025 sending template text in ``Body`` fails outright
with error 63016; templates must be sent by ``ContentSid``. So the opt-in
message of every flow has to exist here first.

Template definitions live as JSON under ``templates/`` so the exact wording sent
to respondents is version-controlled and reviewable. That matters more than
usual here for one reason:

    **A submitted template can never be edited.**

Meta has no update operation. Changing a word means creating a new template,
under a new name, and waiting for approval again. Reviewing a diff beforehand is
the only chance to get it right.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from twilio.base.exceptions import TwilioRestException
from twilio.rest import Client
from twilio.rest.content.v1.content import ContentList
from twilio.rest.content.v1.content.approval_create import ApprovalCreateList

from .log import get_logger

logger = get_logger()

#: Categories Meta recognises. UTILITY covers transactional messages tied to
#: something the recipient has already signed up for, which is what a research
#: survey invitation is. MARKETING is subject to per-user limits and easier
#: opt-outs, so it delivers less reliably. Meta assigns the final category and
#: can disagree with whatever is requested here.
CATEGORIES = ("UTILITY", "MARKETING", "AUTHENTICATION")

#: Content types WhatsApp will not review, mapped to why. Submitting one is not
#: a slow no - Twilio accepts the request and it sits unresolved, which reads
#: exactly like a template still in review and can burn the days before a round.
UNSUBMITTABLE_TYPES = {
    "twilio/list-picker": (
        "list pickers cannot be approved and cannot open a session; they only "
        "work inside the 24-hour customer service window, so they need no "
        "approval in the first place"
    ),
    "twilio/location": (
        "location messages cannot be approved and are not supported for "
        "business-initiated sends"
    ),
}

#: Keys in a definition file that are documentation, not payload.
#: Which spec a generated definition came from; see `rtt survey content`.
GENERATED_FROM = "_generated_from"

_COMMENT_KEYS = ("_comment", "_comments", "_note", GENERATED_FROM)


class TemplateError(Exception):
    """Raised when a template cannot be created, submitted, or read."""


class _RawTypes:
    """Passes a plain dict through the SDK's ``types`` field.

    ``ContentCreateRequest.to_dict()`` calls ``.to_dict()`` on whatever it is
    given, so a bare dict raises AttributeError. This wrapper satisfies that
    without forcing callers to build the SDK's nested type objects by hand.
    """

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def to_dict(self) -> dict[str, Any]:
        """Return the wrapped dict unchanged."""
        return self._data


def load_definition(path: Path) -> dict[str, Any]:
    """Read and validate a template definition file.

    Args:
        path: A JSON file under ``templates/``.

    Returns:
        The definition, with documentation keys stripped.

    Raises:
        TemplateError: If the file is unreadable or missing required fields.

    """
    if not path.is_file():
        raise TemplateError(f"Template definition not found: {path}")

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise TemplateError(f"{path} is not valid JSON: {exc}") from exc

    definition = {k: v for k, v in raw.items() if k not in _COMMENT_KEYS}

    for field in ("friendly_name", "language", "types"):
        if not definition.get(field):
            raise TemplateError(f"{path} is missing required field {field!r}")

    if not isinstance(definition["types"], dict) or not definition["types"]:
        raise TemplateError(f"{path}: 'types' must be a non-empty object")

    return definition


def check_variables(definition: dict[str, Any]) -> list[str]:
    """Warn about wording Meta commonly rejects.

    Args:
        definition: A loaded template definition.

    Returns:
        Human-readable warnings, empty if nothing looks risky. These are
        advisory: Meta is the only authority on what it will approve, and a
        rejection costs a whole review cycle.

    """
    warnings: list[str] = []
    declared = definition.get("variables") or {}

    warnings.extend(
        f"{type_name}: {EDGE_VARIABLE}"
        for type_name in edge_variables(definition["types"])
    )

    for type_name, body in definition["types"].items():
        text = (body.get("body") or body.get("title") or "").strip()
        if not text:
            continue

        placeholders = {p for p in _placeholders(text)}
        missing = placeholders - set(declared)
        if missing:
            warnings.append(
                f"{type_name}: {{{{{'}}, {{'.join(sorted(missing))}}}}} used but no "
                "sample given in 'variables'. Meta rejects templates whose "
                "variables have no sample."
            )

        for action in body.get("actions") or []:
            title = action.get("title") or ""
            if len(title) > 20:
                warnings.append(
                    f"{type_name}: button title {title!r} is {len(title)} characters; "
                    "WhatsApp truncates at 20."
                )

    return warnings


#: Meta's rule, not a habit of its reviewers: a template whose text begins or
#: ends with a parameter is rejected every time.
EDGE_VARIABLE = (
    "the text starts or ends with a variable, which Meta always rejects; put "
    "words before it and after it (a closing period is enough)"
)

_EDGE = re.compile(r"^\{\{\s*\w+\s*\}\}|\{\{\s*\w+\s*\}\}$")


def edge_variables(types: dict[str, Any]) -> list[str]:
    """Return the content types whose body or title starts or ends with a variable.

    Both fields are read: a card carries its main text in ``title`` and may
    carry more in ``body``, and either one reaches Meta.
    """
    return [
        type_name
        for type_name, fields in types.items()
        if any(
            _EDGE.search(str(fields.get(key) or "").strip())
            for key in ("body", "title")
        )
    ]


def _placeholders(text: str) -> list[str]:
    """Extract ``{{1}}``-style placeholder names from template text."""
    return re.findall(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}", text)


def find_by_name(client: Client, name: str) -> Any | None:
    """Return the content resource with this friendly name, or None."""
    for content in client.content.v1.contents.list(limit=1000):
        if content.friendly_name == name:
            return content
    return None


def _comparable(types: dict[str, Any]) -> dict[str, Any]:
    """Reduce a template's types to the text a respondent actually sees.

    Compares bodies, button and item labels - not SIDs, timestamps or whatever
    else the API decorates a stored template with. Anything a reader would
    notice is in here; anything they would not is deliberately left out, so this
    does not cry drift over a field Twilio added.
    """
    out: dict[str, Any] = {}
    for type_name, spec in sorted((types or {}).items()):
        spec = spec or {}
        out[type_name] = {
            "body": (spec.get("body") or "").strip(),
            "title": (spec.get("title") or "").strip(),
            "button": (spec.get("button") or "").strip(),
            "actions": [
                (a.get("title") or "").strip() for a in (spec.get("actions") or [])
            ],
            "items": [
                (
                    (i.get("id") or "").strip(),
                    (i.get("item") or "").strip(),
                    (i.get("description") or "").strip(),
                )
                for i in (spec.get("items") or [])
            ],
        }
    return out


def drifted_types(existing: Any, definition: dict[str, Any]) -> list[str]:
    """Return the type names where the live template no longer matches the file.

    The failure this exists to catch: a question is reworded in the source, the
    definition file is regenerated, and the template on Twilio keeps its old
    text because `create` refuses to overwrite one that already exists. The flow
    is correct, the checks pass, the tests pass - and respondents are read the
    previous wording, because the flow references the template by SID and the
    drift lives on the account rather than in the repo.

    It happened: six questions went out numbered "of 5" after a sixth was added,
    and nothing in the build, the linter or 548 tests could see it. Only reading
    a real respondent's transcript did.
    """
    live = _comparable(getattr(existing, "types", None) or {})
    local = _comparable(definition.get("types") or {})
    return sorted(
        name for name in set(live) | set(local) if live.get(name) != local.get(name)
    )


def unsubmittable_types(client: Client, sid: str) -> list[tuple[str, str]]:
    """Return the template's content types that Meta will not approve.

    Args:
        client: An authenticated Twilio client.
        sid: The content SID, starting ``HX``.

    Returns:
        ``(type_name, reason)`` pairs, empty if the template is submittable.

    A network failure here returns empty rather than raising: this exists to
    stop a pointless submission, and it should not be the reason a legitimate
    one cannot go out.

    """
    try:
        content = client.content.v1.contents(sid).fetch()
    except TwilioRestException:
        logger.warning("Could not fetch %s to check its content types", sid)
        return []

    types = content.types or {}
    blocked = [
        (name, why) for name, why in UNSUBMITTABLE_TYPES.items() if name in types
    ]
    return blocked + [(name, EDGE_VARIABLE) for name in edge_variables(types)]


def create(client: Client, definition: dict[str, Any]) -> Any:
    """Create a content template in Twilio.

    This does not submit it to Meta; the template exists only in Twilio until
    :func:`submit` is called, so it can still be deleted and redone at this
    stage.

    Args:
        client: An authenticated Twilio client.
        definition: A loaded definition.

    Returns:
        The created content resource.

    Raises:
        TemplateError: If Twilio rejects the request.

    """
    # From twilio 9.11.2 the request parses `types` into its own nested classes
    # as it is constructed, which fails on anything but a plain dict and would
    # drop keys it does not model. So it is built without them, and the raw
    # types are set afterwards, where only `to_dict()` reads them.
    request = ContentList.ContentCreateRequest(
        {key: value for key, value in definition.items() if key != "types"}
    )
    request.types = _RawTypes(definition["types"])

    try:
        content = client.content.v1.contents.create(content_create_request=request)
    except TwilioRestException as exc:
        raise TemplateError(
            f"Could not create {definition['friendly_name']!r}: "
            f"HTTP {exc.status} (code {exc.code}): {exc.msg}"
        ) from exc

    logger.info("Created %s (%s)", content.friendly_name, content.sid)
    return content


def submit(client: Client, sid: str, name: str, category: str) -> Any:
    """Submit a template to Meta for WhatsApp approval.

    Args:
        client: An authenticated Twilio client.
        sid: The content SID, starting ``HX``.
        name: The template name Meta will see. Lowercase, underscores only.
        category: One of :data:`CATEGORIES`.

    Returns:
        The approval request resource.

    Raises:
        TemplateError: On a bad category, or if Twilio rejects the submission.

    This step is irreversible. Once submitted, the wording is frozen: Meta has
    no edit operation, so a change means a new template and a new review.

    """
    if category not in CATEGORIES:
        raise TemplateError(
            f"category must be one of {', '.join(CATEGORIES)}, got {category!r}"
        )

    blocked = unsubmittable_types(client, sid)
    if blocked:
        detail = "\n".join(f"  {name}: {why}" for name, why in blocked)
        raise TemplateError(
            f"Refusing to submit {sid}: Meta would not approve it.\n{detail}"
        )

    request = ApprovalCreateList.ContentApprovalRequest(
        {"name": name, "category": category}
    )

    try:
        result = client.content.v1.contents(sid).approval_create.create(
            content_approval_request=request
        )
    except TwilioRestException as exc:
        raise TemplateError(
            f"Could not submit {sid}: HTTP {exc.status} (code {exc.code}): {exc.msg}"
        ) from exc

    logger.info("Submitted %s to Meta as %r (%s)", sid, name, category)
    return result


def delete(client: Client, sid: str) -> None:
    """Delete a content template from Twilio.

    Args:
        client: An authenticated Twilio client.
        sid: The content SID, starting ``HX``.

    Raises:
        TemplateError: If Twilio rejects the request.

    This is what makes "created but not submitted" genuinely reversible. Twilio
    has no update operation for content, so revising the wording of a template
    that has not gone to Meta yet means deleting it and creating it again.

    Callers are responsible for checking the approval status first - see
    :func:`approval_status`. Deleting a template a live flow references breaks
    that flow.

    """
    try:
        client.content.v1.contents(sid).delete()
    except TwilioRestException as exc:
        raise TemplateError(
            f"Could not delete {sid}: HTTP {exc.status} (code {exc.code}): {exc.msg}"
        ) from exc
    logger.info("Deleted %s", sid)


def approval_status(client: Client, sid: str) -> dict[str, Any]:
    """Fetch a template's WhatsApp approval status.

    Args:
        client: An authenticated Twilio client.
        sid: The content SID.

    Returns:
        A mapping with at least ``status``; also ``category`` and
        ``rejection_reason`` when Meta supplies them.

    Raises:
        TemplateError: If the status cannot be read.

    """
    try:
        approval = client.content.v1.contents(sid).approval_fetch().fetch()
    except TwilioRestException as exc:
        raise TemplateError(
            f"Could not read approval for {sid}: "
            f"HTTP {exc.status} (code {exc.code}): {exc.msg}"
        ) from exc

    whatsapp = getattr(approval, "whatsapp", None) or {}
    return {
        "status": whatsapp.get("status", "unknown"),
        "category": whatsapp.get("category"),
        "rejection_reason": whatsapp.get("rejection_reason"),
        "name": whatsapp.get("name"),
    }


def list_templates(
    client: Client, name_filter: str | None = None
) -> list[dict[str, Any]]:
    """List content templates with their approval status.

    Args:
        client: An authenticated Twilio client.
        name_filter: Case-insensitive substring to match against friendly names.

    Returns:
        One dict per template, newest first.

    """
    try:
        items = client.content.v1.content_and_approvals.list(limit=1000)
    except TwilioRestException as exc:
        raise TemplateError(
            f"Could not list templates: HTTP {exc.status} (code {exc.code}): {exc.msg}"
        ) from exc

    rows = []
    for item in items:
        if name_filter and name_filter.lower() not in item.friendly_name.lower():
            continue
        approvals = item.approval_requests or {}
        rows.append(
            {
                "sid": item.sid,
                "friendly_name": item.friendly_name,
                "language": item.language,
                "status": approvals.get("status", "unsubmitted"),
                "category": approvals.get("category"),
                "types": list((item.types or {}).keys()),
            }
        )
    return rows


def content_placeholders(types: dict[str, Any]) -> list[str]:
    """Return the ``{{n}}`` placeholders a content resource's text uses, sorted.

    Every type is read, because a template's fallback can use a placeholder its
    rich type does not, and either one left empty fails the send.
    """
    found: set[str] = set()
    for body in (types or {}).values():
        if not isinstance(body, dict):
            continue
        for text in (body.get("body"), body.get("title")):
            found.update(_placeholders(text or ""))
    return sorted(found, key=lambda p: (len(p), p))


def approved_messages(client: Client) -> list[dict[str, Any]]:
    """List the WhatsApp-approved templates a survey can open or close with.

    What the survey builder shows in its picker: the name, the text and the
    buttons a respondent would see, and the placeholders the survey has to
    fill. Only approved ones, because nothing else can reach somebody who has
    not written to you.

    Raises:
        TemplateError: If the templates cannot be read.

    """
    try:
        items = client.content.v1.content_and_approvals.list(limit=1000)
    except TwilioRestException as exc:
        raise TemplateError(
            f"Could not list templates: HTTP {exc.status} (code {exc.code}): {exc.msg}"
        ) from exc

    messages = []
    for item in items:
        if (item.approval_requests or {}).get("status") != "approved":
            continue
        types = item.types or {}
        body = next(
            (
                t.get("body")
                for t in types.values()
                if isinstance(t, dict) and t.get("body")
            ),
            "",
        )
        buttons = [
            action.get("title", "")
            for t in types.values()
            if isinstance(t, dict)
            for action in t.get("actions") or []
        ]
        messages.append(
            {
                "name": item.friendly_name,
                "language": item.language,
                "body": body,
                "buttons": buttons,
                "placeholders": content_placeholders(types),
                "samples": dict(item.variables or {}),
            }
        )
    return sorted(messages, key=lambda m: (m["language"], m["name"]))
