from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class RejectReason(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    REJECT_REASON_UNSPECIFIED: _ClassVar[RejectReason]
    REJECT_REASON_EXPIRED: _ClassVar[RejectReason]
    REJECT_REASON_DUPLICATE: _ClassVar[RejectReason]
    REJECT_REASON_BUSY: _ClassVar[RejectReason]
    REJECT_REASON_INVALID: _ClassVar[RejectReason]
    REJECT_REASON_UNKNOWN_TYPE: _ClassVar[RejectReason]

class LogLevel(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    LOG_LEVEL_UNSPECIFIED: _ClassVar[LogLevel]
    LOG_LEVEL_DEBUG: _ClassVar[LogLevel]
    LOG_LEVEL_INFO: _ClassVar[LogLevel]
    LOG_LEVEL_WARN: _ClassVar[LogLevel]
    LOG_LEVEL_ERROR: _ClassVar[LogLevel]

class OperationOutcome(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    OPERATION_OUTCOME_UNSPECIFIED: _ClassVar[OperationOutcome]
    OPERATION_OUTCOME_SUCCEEDED: _ClassVar[OperationOutcome]
    OPERATION_OUTCOME_FAILED: _ClassVar[OperationOutcome]
    OPERATION_OUTCOME_CANCELLED: _ClassVar[OperationOutcome]
    OPERATION_OUTCOME_TIMED_OUT: _ClassVar[OperationOutcome]

class RefusedReason(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    REFUSED_REASON_UNSPECIFIED: _ClassVar[RefusedReason]
    REFUSED_REASON_PROTOCOL_VERSION: _ClassVar[RefusedReason]
    REFUSED_REASON_REVOKED: _ClassVar[RefusedReason]
    REFUSED_REASON_UNKNOWN_NODE: _ClassVar[RefusedReason]
    REFUSED_REASON_SUPERSEDED: _ClassVar[RefusedReason]
REJECT_REASON_UNSPECIFIED: RejectReason
REJECT_REASON_EXPIRED: RejectReason
REJECT_REASON_DUPLICATE: RejectReason
REJECT_REASON_BUSY: RejectReason
REJECT_REASON_INVALID: RejectReason
REJECT_REASON_UNKNOWN_TYPE: RejectReason
LOG_LEVEL_UNSPECIFIED: LogLevel
LOG_LEVEL_DEBUG: LogLevel
LOG_LEVEL_INFO: LogLevel
LOG_LEVEL_WARN: LogLevel
LOG_LEVEL_ERROR: LogLevel
OPERATION_OUTCOME_UNSPECIFIED: OperationOutcome
OPERATION_OUTCOME_SUCCEEDED: OperationOutcome
OPERATION_OUTCOME_FAILED: OperationOutcome
OPERATION_OUTCOME_CANCELLED: OperationOutcome
OPERATION_OUTCOME_TIMED_OUT: OperationOutcome
REFUSED_REASON_UNSPECIFIED: RefusedReason
REFUSED_REASON_PROTOCOL_VERSION: RefusedReason
REFUSED_REASON_REVOKED: RefusedReason
REFUSED_REASON_UNKNOWN_NODE: RefusedReason
REFUSED_REASON_SUPERSEDED: RefusedReason

class Frame(_message.Message):
    __slots__ = ("hello", "heartbeat", "inventory", "operation_accepted", "operation_rejected", "progress", "log_lines", "operation_result", "resync", "certificate_renewal_request", "certificate_installed", "welcome", "refused", "operation", "cancel", "new_certificate", "log_ack")
    HELLO_FIELD_NUMBER: _ClassVar[int]
    HEARTBEAT_FIELD_NUMBER: _ClassVar[int]
    INVENTORY_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ACCEPTED_FIELD_NUMBER: _ClassVar[int]
    OPERATION_REJECTED_FIELD_NUMBER: _ClassVar[int]
    PROGRESS_FIELD_NUMBER: _ClassVar[int]
    LOG_LINES_FIELD_NUMBER: _ClassVar[int]
    OPERATION_RESULT_FIELD_NUMBER: _ClassVar[int]
    RESYNC_FIELD_NUMBER: _ClassVar[int]
    CERTIFICATE_RENEWAL_REQUEST_FIELD_NUMBER: _ClassVar[int]
    CERTIFICATE_INSTALLED_FIELD_NUMBER: _ClassVar[int]
    WELCOME_FIELD_NUMBER: _ClassVar[int]
    REFUSED_FIELD_NUMBER: _ClassVar[int]
    OPERATION_FIELD_NUMBER: _ClassVar[int]
    CANCEL_FIELD_NUMBER: _ClassVar[int]
    NEW_CERTIFICATE_FIELD_NUMBER: _ClassVar[int]
    LOG_ACK_FIELD_NUMBER: _ClassVar[int]
    hello: Hello
    heartbeat: Heartbeat
    inventory: Inventory
    operation_accepted: OperationAccepted
    operation_rejected: OperationRejected
    progress: Progress
    log_lines: LogLines
    operation_result: OperationResult
    resync: Resync
    certificate_renewal_request: CertificateRenewalRequest
    certificate_installed: CertificateInstalled
    welcome: Welcome
    refused: Refused
    operation: Operation
    cancel: Cancel
    new_certificate: NewCertificate
    log_ack: LogAck
    def __init__(self, hello: _Optional[_Union[Hello, _Mapping]] = ..., heartbeat: _Optional[_Union[Heartbeat, _Mapping]] = ..., inventory: _Optional[_Union[Inventory, _Mapping]] = ..., operation_accepted: _Optional[_Union[OperationAccepted, _Mapping]] = ..., operation_rejected: _Optional[_Union[OperationRejected, _Mapping]] = ..., progress: _Optional[_Union[Progress, _Mapping]] = ..., log_lines: _Optional[_Union[LogLines, _Mapping]] = ..., operation_result: _Optional[_Union[OperationResult, _Mapping]] = ..., resync: _Optional[_Union[Resync, _Mapping]] = ..., certificate_renewal_request: _Optional[_Union[CertificateRenewalRequest, _Mapping]] = ..., certificate_installed: _Optional[_Union[CertificateInstalled, _Mapping]] = ..., welcome: _Optional[_Union[Welcome, _Mapping]] = ..., refused: _Optional[_Union[Refused, _Mapping]] = ..., operation: _Optional[_Union[Operation, _Mapping]] = ..., cancel: _Optional[_Union[Cancel, _Mapping]] = ..., new_certificate: _Optional[_Union[NewCertificate, _Mapping]] = ..., log_ack: _Optional[_Union[LogAck, _Mapping]] = ...) -> None: ...

class Hello(_message.Message):
    __slots__ = ("agent_version", "protocol_versions", "node_name", "docker_version", "docker_engine_id", "docker_api_version", "architecture")
    AGENT_VERSION_FIELD_NUMBER: _ClassVar[int]
    PROTOCOL_VERSIONS_FIELD_NUMBER: _ClassVar[int]
    NODE_NAME_FIELD_NUMBER: _ClassVar[int]
    DOCKER_VERSION_FIELD_NUMBER: _ClassVar[int]
    DOCKER_ENGINE_ID_FIELD_NUMBER: _ClassVar[int]
    DOCKER_API_VERSION_FIELD_NUMBER: _ClassVar[int]
    ARCHITECTURE_FIELD_NUMBER: _ClassVar[int]
    agent_version: str
    protocol_versions: _containers.RepeatedScalarFieldContainer[int]
    node_name: str
    docker_version: str
    docker_engine_id: str
    docker_api_version: str
    architecture: str
    def __init__(self, agent_version: _Optional[str] = ..., protocol_versions: _Optional[_Iterable[int]] = ..., node_name: _Optional[str] = ..., docker_version: _Optional[str] = ..., docker_engine_id: _Optional[str] = ..., docker_api_version: _Optional[str] = ..., architecture: _Optional[str] = ...) -> None: ...

class Heartbeat(_message.Message):
    __slots__ = ("docker", "current_operation_id", "agent_time_unix_ms")
    DOCKER_FIELD_NUMBER: _ClassVar[int]
    CURRENT_OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    AGENT_TIME_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    docker: DockerHealth
    current_operation_id: str
    agent_time_unix_ms: int
    def __init__(self, docker: _Optional[_Union[DockerHealth, _Mapping]] = ..., current_operation_id: _Optional[str] = ..., agent_time_unix_ms: _Optional[int] = ...) -> None: ...

class DockerHealth(_message.Message):
    __slots__ = ("reachable", "error", "docker_version")
    REACHABLE_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    DOCKER_VERSION_FIELD_NUMBER: _ClassVar[int]
    reachable: bool
    error: str
    docker_version: str
    def __init__(self, reachable: _Optional[bool] = ..., error: _Optional[str] = ..., docker_version: _Optional[str] = ...) -> None: ...

class Inventory(_message.Message):
    __slots__ = ("inventory_id", "taken_at_unix_ms", "payload")
    INVENTORY_ID_FIELD_NUMBER: _ClassVar[int]
    TAKEN_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_FIELD_NUMBER: _ClassVar[int]
    inventory_id: str
    taken_at_unix_ms: int
    payload: bytes
    def __init__(self, inventory_id: _Optional[str] = ..., taken_at_unix_ms: _Optional[int] = ..., payload: _Optional[bytes] = ...) -> None: ...

class OperationAccepted(_message.Message):
    __slots__ = ("operation_id",)
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    def __init__(self, operation_id: _Optional[str] = ...) -> None: ...

class OperationRejected(_message.Message):
    __slots__ = ("operation_id", "reason", "detail")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    reason: RejectReason
    detail: str
    def __init__(self, operation_id: _Optional[str] = ..., reason: _Optional[_Union[RejectReason, str]] = ..., detail: _Optional[str] = ...) -> None: ...

class Progress(_message.Message):
    __slots__ = ("operation_id", "step", "percent")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    STEP_FIELD_NUMBER: _ClassVar[int]
    PERCENT_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    step: str
    percent: int
    def __init__(self, operation_id: _Optional[str] = ..., step: _Optional[str] = ..., percent: _Optional[int] = ...) -> None: ...

class LogLines(_message.Message):
    __slots__ = ("operation_id", "lines")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    LINES_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    lines: _containers.RepeatedCompositeFieldContainer[LogLine]
    def __init__(self, operation_id: _Optional[str] = ..., lines: _Optional[_Iterable[_Union[LogLine, _Mapping]]] = ...) -> None: ...

class LogLine(_message.Message):
    __slots__ = ("seq", "at_unix_ms", "level", "text")
    SEQ_FIELD_NUMBER: _ClassVar[int]
    AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    LEVEL_FIELD_NUMBER: _ClassVar[int]
    TEXT_FIELD_NUMBER: _ClassVar[int]
    seq: int
    at_unix_ms: int
    level: LogLevel
    text: str
    def __init__(self, seq: _Optional[int] = ..., at_unix_ms: _Optional[int] = ..., level: _Optional[_Union[LogLevel, str]] = ..., text: _Optional[str] = ...) -> None: ...

class OperationResult(_message.Message):
    __slots__ = ("operation_id", "outcome", "detail", "payload")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    outcome: OperationOutcome
    detail: str
    payload: bytes
    def __init__(self, operation_id: _Optional[str] = ..., outcome: _Optional[_Union[OperationOutcome, str]] = ..., detail: _Optional[str] = ..., payload: _Optional[bytes] = ...) -> None: ...

class Resync(_message.Message):
    __slots__ = ("entries",)
    ENTRIES_FIELD_NUMBER: _ClassVar[int]
    entries: _containers.RepeatedCompositeFieldContainer[JournalEntry]
    def __init__(self, entries: _Optional[_Iterable[_Union[JournalEntry, _Mapping]]] = ...) -> None: ...

class JournalEntry(_message.Message):
    __slots__ = ("operation_id", "state", "outcome", "detail")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    state: str
    outcome: OperationOutcome
    detail: str
    def __init__(self, operation_id: _Optional[str] = ..., state: _Optional[str] = ..., outcome: _Optional[_Union[OperationOutcome, str]] = ..., detail: _Optional[str] = ...) -> None: ...

class CertificateRenewalRequest(_message.Message):
    __slots__ = ("csr_pem",)
    CSR_PEM_FIELD_NUMBER: _ClassVar[int]
    csr_pem: str
    def __init__(self, csr_pem: _Optional[str] = ...) -> None: ...

class CertificateInstalled(_message.Message):
    __slots__ = ("serial",)
    SERIAL_FIELD_NUMBER: _ClassVar[int]
    serial: str
    def __init__(self, serial: _Optional[str] = ...) -> None: ...

class Welcome(_message.Message):
    __slots__ = ("protocol_version", "central_time_unix_ms", "node_id", "log_acks")
    class LogAcksEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: int
        def __init__(self, key: _Optional[str] = ..., value: _Optional[int] = ...) -> None: ...
    PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    CENTRAL_TIME_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    LOG_ACKS_FIELD_NUMBER: _ClassVar[int]
    protocol_version: int
    central_time_unix_ms: int
    node_id: str
    log_acks: _containers.ScalarMap[str, int]
    def __init__(self, protocol_version: _Optional[int] = ..., central_time_unix_ms: _Optional[int] = ..., node_id: _Optional[str] = ..., log_acks: _Optional[_Mapping[str, int]] = ...) -> None: ...

class Refused(_message.Message):
    __slots__ = ("reason", "detail")
    REASON_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    reason: RefusedReason
    detail: str
    def __init__(self, reason: _Optional[_Union[RefusedReason, str]] = ..., detail: _Optional[str] = ...) -> None: ...

class Operation(_message.Message):
    __slots__ = ("operation_id", "type", "deadline_unix_ms", "params")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    DEADLINE_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    PARAMS_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    type: str
    deadline_unix_ms: int
    params: bytes
    def __init__(self, operation_id: _Optional[str] = ..., type: _Optional[str] = ..., deadline_unix_ms: _Optional[int] = ..., params: _Optional[bytes] = ...) -> None: ...

class Cancel(_message.Message):
    __slots__ = ("operation_id",)
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    def __init__(self, operation_id: _Optional[str] = ...) -> None: ...

class NewCertificate(_message.Message):
    __slots__ = ("certificate_pem", "serial", "not_after_unix_ms")
    CERTIFICATE_PEM_FIELD_NUMBER: _ClassVar[int]
    SERIAL_FIELD_NUMBER: _ClassVar[int]
    NOT_AFTER_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    certificate_pem: str
    serial: str
    not_after_unix_ms: int
    def __init__(self, certificate_pem: _Optional[str] = ..., serial: _Optional[str] = ..., not_after_unix_ms: _Optional[int] = ...) -> None: ...

class LogAck(_message.Message):
    __slots__ = ("operation_id", "seq")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    SEQ_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    seq: int
    def __init__(self, operation_id: _Optional[str] = ..., seq: _Optional[int] = ...) -> None: ...
