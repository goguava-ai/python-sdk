import json
import logging
import queue
from functools import cached_property

import httpx


from .commands import (
    Command,
    SetTaskCommand,
    SetPersona,
    SendInstructionCommand,
    TransferCommand,
    HangupCommand,
    RetryTaskCommand,
    SetVariableCommand,
    SetLanguageMode,
    ReadScriptCommand,
    SetAgentDTMFCommand,
    SendAgentDTMFCommand,
    SendWebRTCMessageCommand,
    SpeedPreset,
    BackchannelFrequency,
)
from . import types
from .types import Field, Say, DTMFDigit

from typing import Optional, Union, Any, cast, get_args
from typing_extensions import override
from guava.types import Language
from guava.telemetry import telemetry_client
from guava.call_controller import CommandQueueEnd
from guava.client import Client
from guava.utils import check_response, idempotent_post, is_jsonable
from pydantic import BaseModel
from guava.types.call_info import CallInfo
from guava.sip import SipUri

logger = logging.getLogger("guava.call")

class ReachPersonOutcome(BaseModel):
    """
    Defines a possible outcome when attempting to reach a contact.

    Attributes:
        key: Unique identifier for this outcome (e.g., 'available', 'wrong_number').
        description: Optional human-readable description of what this outcome represents.
        next_action_preview: Optional preview of the next action in 2nd person, starting with
            a verb (e.g., "pull up the first question", "record their response"). This helps
            the LLM transition smoothly by saying "Let me just [next_action_preview]" instead
            of awkwardly stalling.
    """
    key: str
    description: Optional[str] = None
    next_action_preview: Optional[str] = None

DEFAULT_REACH_PERSON_OUTCOMES: list[ReachPersonOutcome] = [
    ReachPersonOutcome(key='available',      description='The intended contact is confirmed on the line.'),
    ReachPersonOutcome(key='unavailable',    description='The contact could not be reached. A third party, gatekeeper, or IVR was unable to transfer the call to the contact.'),
    ReachPersonOutcome(key='voicemail',      description='An answering machine or voicemail system was reached.'),
    ReachPersonOutcome(key='wrong_number',   description='The number does not reach the intended contact.'),
    ReachPersonOutcome(key='do_not_contact', description='The person on the line has indicated this number should not be called.'),
]

def _voicemail_hangup_instruction() -> str:
    return "DO NOT leave a message. REMAIN SILENT AND HANG UP WITHOUT RESPONDING."

def _voicemail_message_instruction(message: str) -> str:
    return f"Say this message VERBATIM: \"{message}\" Then hang up."


@telemetry_client.track_class()
class CallMetadata:
    """Custom metadata attached to a call."""

    def __init__(self, client: Client, call_id: str) -> None:
        self._client = client
        self._conversation_url = client.get_http_url(f"v1/conversations/{call_id}")
        self._url = client.get_http_url(f"v1/conversations/{call_id}/metadata")

    def get(self) -> dict[str, Any]:
        """Fetch the call's custom metadata.

        Returns:
            The call's metadata, or an empty dict if none has been set.
        """
        response = check_response(httpx.get(self._conversation_url, headers=self._client._get_headers()))
        return response.json()["metadata"] or {}

    def replace(self, metadata: dict[str, Any]) -> None:
        """Store custom metadata on the call, replacing any existing metadata.

        The metadata is returned when fetching the conversation.

        Args:
            metadata: A JSON-serializable dict.
        """
        check_response(httpx.put(self._url, headers=self._client._get_headers(), json=metadata))

    def patch(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Apply a JSON merge patch (RFC 7396) to the call's custom metadata.

        Keys set to None are removed, nested dicts are merged recursively, and all other
        values replace the existing value.

        Args:
            patch: A JSON-serializable dict to merge into the existing metadata.

        Returns:
            The metadata after applying the patch.
        """
        response = check_response(httpx.patch(self._url, headers=self._client._get_headers(), json=patch))
        return response.json()["metadata"]


@telemetry_client.track_class()
class CallTags:
    """Tags attached to a call."""

    def __init__(self, client: Client, call_id: str) -> None:
        self._client = client
        self._conversation_url = client.get_http_url(f"v1/conversations/{call_id}")
        self._url = client.get_http_url(f"v1/conversations/{call_id}/tags")

    def get(self) -> list[str]:
        """Fetch the call's tags.

        Returns:
            The call's tags.
        """
        response = check_response(httpx.get(self._conversation_url, headers=self._client._get_headers()))
        return response.json()["tags"]

    def replace(self, tags: list[str]) -> None:
        """Set the call's tags, replacing any existing tags.

        Tags can be used to filter conversations when listing them.

        Args:
            tags: A list of unique tags.
        """
        check_response(httpx.put(self._url, headers=self._client._get_headers(), json=tags))

    def update(self, add: list[str] | None = None, remove: list[str] | None = None) -> list[str]:
        """Add and remove tags on the call.

        Adding a tag the call already has, or removing one it doesn't, is a no-op.

        Args:
            add: Tags to add.
            remove: Tags to remove.

        Returns:
            The tags after applying the update.
        """
        response = check_response(httpx.patch(
            self._url,
            headers=self._client._get_headers(),
            json={"add": add or [], "remove": remove or []},
        ))
        return response.json()["tags"]

    def add(self, *tags: str) -> list[str]:
        """Add tags to the call. Tags the call already has are ignored.

        Args:
            *tags: Tags to add.

        Returns:
            The tags after adding.
        """
        # The server rejects duplicates.
        return self.update(add=list(dict.fromkeys(tags)))

    def remove(self, *tags: str) -> list[str]:
        """Remove tags from the call. Tags the call doesn't have are ignored.

        Args:
            *tags: Tags to remove.

        Returns:
            The tags after removing.
        """
        return self.update(remove=list(dict.fromkeys(tags)))


@telemetry_client.track_class()
class BaseCall:
    def __init__(self, call_id: str) -> None:
        self._call_id = call_id

    @cached_property
    def _client(self) -> Client:
        """Construct client lazily."""
        return Client()

    @cached_property
    def metadata(self) -> CallMetadata:
        return CallMetadata(self._client, self._call_id)

    @cached_property
    def tags(self) -> CallTags:
        return CallTags(self._client, self._call_id)

    @property
    def id(self) -> str:
        return self._call_id

    def send_command(self, command: Command):
        raise NotImplementedError()

    def set_language_mode(
            self,
            primary: Language = "english",
            secondary: Optional[list[Language]] = None,
    ):
        self.send_command(
            SetLanguageMode(
                primary=primary,
                secondary=secondary or [],
            )
        )

    def set_persona(
            self,
            organization_name: Optional[str] = None,
            agent_name: Optional[str] = None,
            agent_purpose: Optional[str] = None,
            voice: Optional[str] = None,
            pronunciations: Optional[dict[str, str]] = None,
            speech_speed: Optional[SpeedPreset] = None,
            backchannel_frequency: Optional[BackchannelFrequency] = None,
    ):
        self.send_command(
            SetPersona(
                organization_name=organization_name,
                agent_name=agent_name,
                agent_purpose=agent_purpose,
                voice=voice,
                tts_replacements=pronunciations,
                tts_speed=speech_speed,
                backchannel_frequency=backchannel_frequency,
            )
        )

    def retry_task(self, reason: str):
        self.send_command(RetryTaskCommand(reason=reason))

    def read_script(self, script: str | dict[Language, str]):
        self.send_command(ReadScriptCommand(script=script))

    def add_info(self, label: str, info: Any):
        self.send_instruction(f"Here is some information about the following topic {label}:\n{json.dumps(info, indent=2, ensure_ascii=False)}")

    def send_instruction(self, instruction: str):
        self.send_command(SendInstructionCommand(instruction=instruction))

    def hangup(self, final_instructions: str =''):
        if final_instructions:
            instructions = f"Start ending the conversation. Here are your final instructions: {final_instructions} Once you've completed the final instructions, naturally end the conversation and hang up the call."
        else:
            instructions = "Naturally end the conversation and hang up the call."
        self.send_instruction(instructions)

    def transfer(self, destination: str | SipUri, instructions: str | None = None):
        """Transfer the call to another destination.

        This method does not interfere with turn-taking — use this when
        you want the agent to naturally transfer the call.

        Args:
            destination: The phone number, SIP address, or SipUri to transfer the call to.
            instructions: Optional guidance for how the agent should handle the transfer.
        """
        # TODO: Verify that destination is a phone number or SIP address.
        self.send_command(
            TransferCommand(
                transfer_message=instructions or "Notify the caller that you will be transferring them, and then transfer.",
                to_number=str(destination),
                soft_transfer=True
            )
        )

    def immediate_transfer(self, destination: str | SipUri, final_script: str | None = None):
        """Transfer the call immediately.

        Unlike transfer(), this does not respect turn-taking. The agent immediately
        initiates the transfer, saying the script (if provided).

        Args:
            destination: The phone number, SIP address, or SipUri to transfer the call to.
            final_script: Optional message for the agent to deliver immediately
                before transferring. Defaults to no message.
        """
        self.send_command(
            TransferCommand(
                transfer_message=final_script or "",
                to_number=str(destination),
                soft_transfer=False
            )
        )

    def immediate_hangup(self, final_script: str | None = None):
        """Hang up the call immediately.

        Unlike hangup(), this does not respect turn-taking. Any speech the agent
        has already queued finishes, then the agent says the script (if provided)
        and the call ends. The caller cannot interrupt once this has been sent.

        Args:
            final_script: Optional message for the agent to deliver word-for-word
                immediately before hanging up. Defaults to no message.
        """
        self.send_command(HangupCommand(final_script=final_script))


@telemetry_client.track_class()
class RemoteCall(BaseCall):
    """Controls a call from outside the process handling it."""

    def __init__(self, call_id: str) -> None:
        super().__init__(call_id)

    @override
    def send_command(self, command: Command):
        check_response(idempotent_post(
            self._client.get_http_url(f"v1/call/{self._call_id}/send-commands"),
            headers=self._client._get_headers(),
            json=[command.model_dump(mode="json")],
        ))


@telemetry_client.track_class()
class Call(BaseCall):
    def __init__(self, call_id: str, call_info: CallInfo) -> None:
        super().__init__(call_id)
        self._call_info = call_info

        self._command_queue: queue.Queue[Command | CommandQueueEnd] = queue.Queue()
        self._field_values: dict[str, Any] = {}
        self._variables: dict[str, Any] = {}
        self._field_keys_by_task_id: dict[str, list[str]] = {}

        # Set by Agent._init_call if an edge wake trigger started this call.
        self._edge_trigger: str | None = None

    @property
    def call_info(self) -> CallInfo:
        return self._call_info

    def set_variable(self, key: str, value: Any) -> None:
        if not is_jsonable(value):
            raise ValueError(f"Variable value for key '{key}' must be JSON-serializable.")
        self._variables[key] = value
        self.send_command(SetVariableCommand(
            key=key,
            value=value
        ))

    def get_variable(self, key: str, default: Any = None) -> Any:
        return self._variables.get(key, default)

    set_var = set_variable
    get_var = get_variable

    def set_agent_dtmf(self, enabled: bool):
        if self.call_info.call_type == 'webrtc':
            raise RuntimeError("WebRTC calls do not support sending DTMF.")
        self.send_command(SetAgentDTMFCommand(enabled=enabled))

    def send_dtmf(
            self, 
            digits: list[DTMFDigit] | str 
    ):  
        if self.call_info.call_type == 'webrtc':
            raise RuntimeError("WebRTC calls do not support sending DTMF.")
        
        digits_list = list(digits) if isinstance(digits, str) else digits

        if not set(digits).issubset(set(get_args(DTMFDigit))):
            raise ValueError(f'Please input a valid set of DTMF digits. The valid DTMF digits are: {get_args(DTMFDigit)}.')

        self.send_command(SendAgentDTMFCommand(digits=cast(list[DTMFDigit], digits_list)))

    def send_webrtc_message(self, payload: dict[str, Any]):
        """Send a message to a connected WebRTC client.

        Args:
            payload: A JSON-serializable dict delivered to the client.
        """
        if self.call_info.call_type != 'webrtc':
            raise RuntimeError("Only WebRTC calls support sending WebRTC messages.")
        if not is_jsonable(payload):
            raise ValueError("WebRTC message payload must be JSON-serializable.")
        self.send_command(SendWebRTCMessageCommand(payload=payload))

    def set_voicemail_action(self, hangup: bool = False, message: str | None = None):
        """
        Instruct the bot how to handle an answering machine or voicemail system.

        If you are using reach_person(), use the voicemail_message or voicemail_hangup
        parameters there instead — they integrate voicemail as a tracked outcome so
        on_reach_person fires correctly.
        """
        if self.get_variable("_voicemail_handler") == "reach_person":
            raise ValueError(
                "Cannot call set_voicemail_action() after reach_person(). "
                "Use the voicemail_message or voicemail_hangup parameters on reach_person() instead."
            )
        self.set_variable("_voicemail_handler", "set_voicemail_action")

        if hangup and message:
            raise ValueError("Cannot specify both 'hangup' and 'message'.")
        if not hangup and not message:
            raise ValueError("Must specify either 'hangup' or 'message'.")
        
        if hangup:
            self.send_instruction(f"If you encounter an answering machine, {_voicemail_hangup_instruction()} You should only do this when it's clear you are unable to reach the person.")

        if message:
            self.send_instruction(f"If you encounter an answering machine, {_voicemail_message_instruction(message)} You should only do this when it's clear you are unable to reach the person.")

    @override
    def send_command(self, command: Command):
        self._command_queue.put(command)
        logger.debug("Command queued: %r", command)

    def get_field(self, field_key: str, default: Any = None) -> Any:
        return self._field_values.get(field_key, default)

    def has_field(self, field_key: str) -> bool:
        return field_key in self._field_values

    def set_task(
        self,
        task_id: str,
        objective: str = "",
        checklist: Optional[list[Union[Field, Say, str]]] = None,
        completion_criteria: Optional[str] = "",
    ):
        assert objective or checklist, "At least one of args ['objective','checklist'] must be provided."
        
        field_keys = []
        checklist = checklist or []
        
        action_items : list[Union[types.Todo, types.SerializableField, Say]] = []
        for item in checklist:
            if isinstance(item, str):
                action_items.append(types.Todo(item))
            elif isinstance(item, Field):
                if item.choice_generator:
                    raise NotImplementedError("choice_generator is not compatible with the Agent / Call API. Use searchable=True and register a handler.")
                
                action_items.append(types.SerializableField(
                    item_type=item.item_type,
                    key=item.key,
                    description=item.description,
                    question=item.question,
                    field_type=item.field_type,
                    required=item.required,
                    choices=item.choices,
                    is_search_field=item.searchable,
                    sensitive=item.sensitive,
                ))
                field_keys.append(item.key)
            else:
                action_items.append(item)
        self._field_keys_by_task_id[task_id] = field_keys
        self.send_command(
            SetTaskCommand(
                task_id=task_id,
                objective=objective,
                action_items=action_items,
                completion_criteria=completion_criteria,
            )
        )

    def _shutdown_queue(self):
        self._command_queue.put(CommandQueueEnd())


    def reach_person(
        self,
        contact_full_name: str,
        *,
        greeting: str | None = None,
        voicemail_message: str | None = None,
        voicemail_hangup: bool = False,
        outcomes: list[ReachPersonOutcome] | None = None,
    ):
        """
        Helper for reaching a specific contact on an outbound call and recording their
        availability. Defined in terms of set_task - use set_task directly for fully
        custom scenarios.

        Args:
            contact_full_name: The name of the person to reach.
            greeting: If provided, the bot reads this verbatim as its opening.
            voicemail_message: If voicemail is reached, leave this message verbatim then hang up.
            voicemail_hangup: If True, hang up immediately when voicemail is reached
                without leaving a message.
            outcomes: Override the set of possible contact_availability outcomes. Defaults to
                DEFAULT_REACH_PERSON_OUTCOMES. To extend the defaults, pass
                DEFAULT_REACH_PERSON_OUTCOMES + [ReachPersonOutcome(...)].
        """
        outcomes = outcomes or DEFAULT_REACH_PERSON_OUTCOMES

        # Build choice descriptions for the Multiple Choice field.
        availability_field_description = f"The availability of {contact_full_name}."
        choice_lines = [
            f" - {outcome.key}: {outcome.description}" 
            for outcome in outcomes
            if outcome.description is not None
        ]
        if choice_lines:
            availability_field_description += (
                "\nDetailed descriptions of each choice:\n" + "\n".join(choice_lines)
            )


        # Define voicemail action.
        if self.get_variable("_voicemail_handler") == "set_voicemail_action":
            raise ValueError(
                "Cannot call reach_person() after set_voicemail_action(). "
                "Use the voicemail_message or voicemail_hangup parameters on reach_person() instead."
            )
        self.set_variable("_voicemail_handler", "reach_person")

        if voicemail_message and voicemail_hangup:
            raise ValueError("Cannot specify both 'voicemail_message' and 'voicemail_hangup'.")

        # Build the voicemail instruction for the objective.
        if voicemail_hangup:
            voicemail_rule = _voicemail_hangup_instruction()
        elif voicemail_message:
            voicemail_rule = _voicemail_message_instruction(voicemail_message)
        else:
            voicemail_rule = "Leave an appropriate voicemail message."

        # Define objective.
        objective = f"""
OBJECTIVE:
Your goal is to reach {contact_full_name} and confirm they are on the line.

RULES:
1. If someone other than {contact_full_name} answers - including a person or IVR:
   - Politely ask to speak with {contact_full_name}, or navigate menus and prompts to reach them.
   - Wait to be transferred or for {contact_full_name} to come to the phone.
   - If {contact_full_name} cannot be reached, record `contact_availability` appropriately.
2. Once {contact_full_name} is confirmed on the line:
   - Briefly restate who you are and the purpose of your call
   - Record their availability as available, or equivalent, in `contact_availability`.
3. If it is clearly a wrong number or you have been asked not to call, politely end the call and hang up.
4. If you reach an answering machine or voicemail: {voicemail_rule}
"""

        completion_criteria = f"""
TASK COMPLETION REQUIREMENTS:
- The availability of {contact_full_name} must be recorded in `contact_availability`.
"""

        # Build checklist.
        checklist = [
            Say(greeting) if greeting is not None
            else f"Greet the person, IVR, or system who answered the phone. "
                 f"Notify them who you are calling on behalf of and the purpose of the call. "
                 f"Ask to speak with {contact_full_name}. "
                 f"Do not greet if you detect an answering machine or voicemail system.",
            Field(
                key='contact_availability',
                description=availability_field_description,
                field_type='multiple_choice',
                choices=[outcome.key for outcome in outcomes],
                required=True,
            )
        ]

        # Append transition instructions for any outcomes that define a next_action_preview.
        next_action_lines = [
            f"- {outcome.key} → {outcome.next_action_preview}"
            for outcome in outcomes
            if outcome.next_action_preview is not None
        ]
        if next_action_lines:
            checklist.append(
                "If a next action is defined below for the recorded value of `contact_availability`, "
                "briefly let the contact know while you perform it.\n"
                + "\n".join(next_action_lines)
            )

        # Set the "Reach Person" task.
        self.set_task("reach_person", objective, checklist, completion_criteria)
