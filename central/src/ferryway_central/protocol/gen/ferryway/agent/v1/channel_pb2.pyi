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

class StackKind(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    STACK_KIND_UNSPECIFIED: _ClassVar[StackKind]
    STACK_KIND_COMPOSE_PROJECT: _ClassVar[StackKind]
    STACK_KIND_SINGLE_CONTAINER: _ClassVar[StackKind]

class MountType(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    MOUNT_TYPE_UNSPECIFIED: _ClassVar[MountType]
    MOUNT_TYPE_BIND: _ClassVar[MountType]
    MOUNT_TYPE_VOLUME: _ClassVar[MountType]
    MOUNT_TYPE_TMPFS: _ClassVar[MountType]
    MOUNT_TYPE_OTHER: _ClassVar[MountType]

class VolumeKind(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    VOLUME_KIND_UNSPECIFIED: _ClassVar[VolumeKind]
    VOLUME_KIND_LOCAL: _ClassVar[VolumeKind]
    VOLUME_KIND_BIND_BACKED: _ClassVar[VolumeKind]
    VOLUME_KIND_NFS: _ClassVar[VolumeKind]
    VOLUME_KIND_CIFS: _ClassVar[VolumeKind]
    VOLUME_KIND_PLUGIN: _ClassVar[VolumeKind]

class ImageOrigin(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    IMAGE_ORIGIN_UNSPECIFIED: _ClassVar[ImageOrigin]
    IMAGE_ORIGIN_UNKNOWN: _ClassVar[ImageOrigin]
    IMAGE_ORIGIN_PULLED: _ClassVar[ImageOrigin]
    IMAGE_ORIGIN_BUILT: _ClassVar[ImageOrigin]

class FileRole(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    FILE_ROLE_UNSPECIFIED: _ClassVar[FileRole]
    FILE_ROLE_COMPOSE: _ClassVar[FileRole]
    FILE_ROLE_DOTENV: _ClassVar[FileRole]
    FILE_ROLE_ENV_FILE_LABEL: _ClassVar[FileRole]
    FILE_ROLE_SERVICE_ENV_FILE: _ClassVar[FileRole]

class DefinitionDrift(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    DEFINITION_DRIFT_UNSPECIFIED: _ClassVar[DefinitionDrift]
    DEFINITION_DRIFT_NONE: _ClassVar[DefinitionDrift]
    DEFINITION_DRIFT_NEWER: _ClassVar[DefinitionDrift]
    DEFINITION_DRIFT_MOVED: _ClassVar[DefinitionDrift]
    DEFINITION_DRIFT_UNKNOWN: _ClassVar[DefinitionDrift]
    DEFINITION_DRIFT_NOT_APPLICABLE: _ClassVar[DefinitionDrift]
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
STACK_KIND_UNSPECIFIED: StackKind
STACK_KIND_COMPOSE_PROJECT: StackKind
STACK_KIND_SINGLE_CONTAINER: StackKind
MOUNT_TYPE_UNSPECIFIED: MountType
MOUNT_TYPE_BIND: MountType
MOUNT_TYPE_VOLUME: MountType
MOUNT_TYPE_TMPFS: MountType
MOUNT_TYPE_OTHER: MountType
VOLUME_KIND_UNSPECIFIED: VolumeKind
VOLUME_KIND_LOCAL: VolumeKind
VOLUME_KIND_BIND_BACKED: VolumeKind
VOLUME_KIND_NFS: VolumeKind
VOLUME_KIND_CIFS: VolumeKind
VOLUME_KIND_PLUGIN: VolumeKind
IMAGE_ORIGIN_UNSPECIFIED: ImageOrigin
IMAGE_ORIGIN_UNKNOWN: ImageOrigin
IMAGE_ORIGIN_PULLED: ImageOrigin
IMAGE_ORIGIN_BUILT: ImageOrigin
FILE_ROLE_UNSPECIFIED: FileRole
FILE_ROLE_COMPOSE: FileRole
FILE_ROLE_DOTENV: FileRole
FILE_ROLE_ENV_FILE_LABEL: FileRole
FILE_ROLE_SERVICE_ENV_FILE: FileRole
DEFINITION_DRIFT_UNSPECIFIED: DefinitionDrift
DEFINITION_DRIFT_NONE: DefinitionDrift
DEFINITION_DRIFT_NEWER: DefinitionDrift
DEFINITION_DRIFT_MOVED: DefinitionDrift
DEFINITION_DRIFT_UNKNOWN: DefinitionDrift
DEFINITION_DRIFT_NOT_APPLICABLE: DefinitionDrift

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
    __slots__ = ("inventory_id", "taken_at_unix_ms", "payload", "operation_id", "chunk_index", "chunk_count", "host", "stacks", "volumes", "networks", "images", "excluded_ferryway_containers", "warnings")
    INVENTORY_ID_FIELD_NUMBER: _ClassVar[int]
    TAKEN_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    CHUNK_INDEX_FIELD_NUMBER: _ClassVar[int]
    CHUNK_COUNT_FIELD_NUMBER: _ClassVar[int]
    HOST_FIELD_NUMBER: _ClassVar[int]
    STACKS_FIELD_NUMBER: _ClassVar[int]
    VOLUMES_FIELD_NUMBER: _ClassVar[int]
    NETWORKS_FIELD_NUMBER: _ClassVar[int]
    IMAGES_FIELD_NUMBER: _ClassVar[int]
    EXCLUDED_FERRYWAY_CONTAINERS_FIELD_NUMBER: _ClassVar[int]
    WARNINGS_FIELD_NUMBER: _ClassVar[int]
    inventory_id: str
    taken_at_unix_ms: int
    payload: bytes
    operation_id: str
    chunk_index: int
    chunk_count: int
    host: InventoryHost
    stacks: _containers.RepeatedCompositeFieldContainer[InvStack]
    volumes: _containers.RepeatedCompositeFieldContainer[InvVolume]
    networks: _containers.RepeatedCompositeFieldContainer[InvNetwork]
    images: _containers.RepeatedCompositeFieldContainer[InvImage]
    excluded_ferryway_containers: int
    warnings: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, inventory_id: _Optional[str] = ..., taken_at_unix_ms: _Optional[int] = ..., payload: _Optional[bytes] = ..., operation_id: _Optional[str] = ..., chunk_index: _Optional[int] = ..., chunk_count: _Optional[int] = ..., host: _Optional[_Union[InventoryHost, _Mapping]] = ..., stacks: _Optional[_Iterable[_Union[InvStack, _Mapping]]] = ..., volumes: _Optional[_Iterable[_Union[InvVolume, _Mapping]]] = ..., networks: _Optional[_Iterable[_Union[InvNetwork, _Mapping]]] = ..., images: _Optional[_Iterable[_Union[InvImage, _Mapping]]] = ..., excluded_ferryway_containers: _Optional[int] = ..., warnings: _Optional[_Iterable[str]] = ...) -> None: ...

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
    __slots__ = ("operation_id", "outcome", "detail", "payload", "inventory", "definition")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_FIELD_NUMBER: _ClassVar[int]
    INVENTORY_FIELD_NUMBER: _ClassVar[int]
    DEFINITION_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    outcome: OperationOutcome
    detail: str
    payload: bytes
    inventory: InventoryResult
    definition: DefinitionResult
    def __init__(self, operation_id: _Optional[str] = ..., outcome: _Optional[_Union[OperationOutcome, str]] = ..., detail: _Optional[str] = ..., payload: _Optional[bytes] = ..., inventory: _Optional[_Union[InventoryResult, _Mapping]] = ..., definition: _Optional[_Union[DefinitionResult, _Mapping]] = ...) -> None: ...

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
    __slots__ = ("operation_id", "type", "deadline_unix_ms", "params", "inventory", "read_definition")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    DEADLINE_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    PARAMS_FIELD_NUMBER: _ClassVar[int]
    INVENTORY_FIELD_NUMBER: _ClassVar[int]
    READ_DEFINITION_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    type: str
    deadline_unix_ms: int
    params: bytes
    inventory: InventoryParams
    read_definition: ReadDefinitionParams
    def __init__(self, operation_id: _Optional[str] = ..., type: _Optional[str] = ..., deadline_unix_ms: _Optional[int] = ..., params: _Optional[bytes] = ..., inventory: _Optional[_Union[InventoryParams, _Mapping]] = ..., read_definition: _Optional[_Union[ReadDefinitionParams, _Mapping]] = ...) -> None: ...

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

class InventoryHost(_message.Message):
    __slots__ = ("docker_root_dir", "image_store", "api_version")
    DOCKER_ROOT_DIR_FIELD_NUMBER: _ClassVar[int]
    IMAGE_STORE_FIELD_NUMBER: _ClassVar[int]
    API_VERSION_FIELD_NUMBER: _ClassVar[int]
    docker_root_dir: str
    image_store: str
    api_version: str
    def __init__(self, docker_root_dir: _Optional[str] = ..., image_store: _Optional[str] = ..., api_version: _Optional[str] = ...) -> None: ...

class InvStack(_message.Message):
    __slots__ = ("key", "kind", "name", "containers")
    KEY_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    CONTAINERS_FIELD_NUMBER: _ClassVar[int]
    key: str
    kind: StackKind
    name: str
    containers: _containers.RepeatedCompositeFieldContainer[InvContainer]
    def __init__(self, key: _Optional[str] = ..., kind: _Optional[_Union[StackKind, str]] = ..., name: _Optional[str] = ..., containers: _Optional[_Iterable[_Union[InvContainer, _Mapping]]] = ...) -> None: ...

class InvContainer(_message.Message):
    __slots__ = ("id", "name", "image_ref", "image_id", "state", "health", "restart_policy", "restart_max_retries", "created_unix_ms", "compose", "mounts", "networks", "network_mode", "ports")
    ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    IMAGE_REF_FIELD_NUMBER: _ClassVar[int]
    IMAGE_ID_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    HEALTH_FIELD_NUMBER: _ClassVar[int]
    RESTART_POLICY_FIELD_NUMBER: _ClassVar[int]
    RESTART_MAX_RETRIES_FIELD_NUMBER: _ClassVar[int]
    CREATED_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    COMPOSE_FIELD_NUMBER: _ClassVar[int]
    MOUNTS_FIELD_NUMBER: _ClassVar[int]
    NETWORKS_FIELD_NUMBER: _ClassVar[int]
    NETWORK_MODE_FIELD_NUMBER: _ClassVar[int]
    PORTS_FIELD_NUMBER: _ClassVar[int]
    id: str
    name: str
    image_ref: str
    image_id: str
    state: str
    health: str
    restart_policy: str
    restart_max_retries: int
    created_unix_ms: int
    compose: ComposeLabels
    mounts: _containers.RepeatedCompositeFieldContainer[InvMount]
    networks: _containers.RepeatedScalarFieldContainer[str]
    network_mode: str
    ports: _containers.RepeatedCompositeFieldContainer[PublishedPort]
    def __init__(self, id: _Optional[str] = ..., name: _Optional[str] = ..., image_ref: _Optional[str] = ..., image_id: _Optional[str] = ..., state: _Optional[str] = ..., health: _Optional[str] = ..., restart_policy: _Optional[str] = ..., restart_max_retries: _Optional[int] = ..., created_unix_ms: _Optional[int] = ..., compose: _Optional[_Union[ComposeLabels, _Mapping]] = ..., mounts: _Optional[_Iterable[_Union[InvMount, _Mapping]]] = ..., networks: _Optional[_Iterable[str]] = ..., network_mode: _Optional[str] = ..., ports: _Optional[_Iterable[_Union[PublishedPort, _Mapping]]] = ...) -> None: ...

class ComposeLabels(_message.Message):
    __slots__ = ("project", "service", "working_dir", "config_files", "environment_file", "container_number", "oneoff", "depends_on", "config_hash", "compose_version", "environment_files")
    PROJECT_FIELD_NUMBER: _ClassVar[int]
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    WORKING_DIR_FIELD_NUMBER: _ClassVar[int]
    CONFIG_FILES_FIELD_NUMBER: _ClassVar[int]
    ENVIRONMENT_FILE_FIELD_NUMBER: _ClassVar[int]
    CONTAINER_NUMBER_FIELD_NUMBER: _ClassVar[int]
    ONEOFF_FIELD_NUMBER: _ClassVar[int]
    DEPENDS_ON_FIELD_NUMBER: _ClassVar[int]
    CONFIG_HASH_FIELD_NUMBER: _ClassVar[int]
    COMPOSE_VERSION_FIELD_NUMBER: _ClassVar[int]
    ENVIRONMENT_FILES_FIELD_NUMBER: _ClassVar[int]
    project: str
    service: str
    working_dir: str
    config_files: _containers.RepeatedScalarFieldContainer[str]
    environment_file: str
    container_number: int
    oneoff: bool
    depends_on: _containers.RepeatedCompositeFieldContainer[ComposeDependency]
    config_hash: str
    compose_version: str
    environment_files: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, project: _Optional[str] = ..., service: _Optional[str] = ..., working_dir: _Optional[str] = ..., config_files: _Optional[_Iterable[str]] = ..., environment_file: _Optional[str] = ..., container_number: _Optional[int] = ..., oneoff: _Optional[bool] = ..., depends_on: _Optional[_Iterable[_Union[ComposeDependency, _Mapping]]] = ..., config_hash: _Optional[str] = ..., compose_version: _Optional[str] = ..., environment_files: _Optional[_Iterable[str]] = ...) -> None: ...

class ComposeDependency(_message.Message):
    __slots__ = ("service", "condition", "restart")
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    CONDITION_FIELD_NUMBER: _ClassVar[int]
    RESTART_FIELD_NUMBER: _ClassVar[int]
    service: str
    condition: str
    restart: bool
    def __init__(self, service: _Optional[str] = ..., condition: _Optional[str] = ..., restart: _Optional[bool] = ...) -> None: ...

class InvMount(_message.Message):
    __slots__ = ("type", "source", "destination", "read_only", "propagation", "system_path", "system_reason")
    TYPE_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    DESTINATION_FIELD_NUMBER: _ClassVar[int]
    READ_ONLY_FIELD_NUMBER: _ClassVar[int]
    PROPAGATION_FIELD_NUMBER: _ClassVar[int]
    SYSTEM_PATH_FIELD_NUMBER: _ClassVar[int]
    SYSTEM_REASON_FIELD_NUMBER: _ClassVar[int]
    type: MountType
    source: str
    destination: str
    read_only: bool
    propagation: str
    system_path: bool
    system_reason: str
    def __init__(self, type: _Optional[_Union[MountType, str]] = ..., source: _Optional[str] = ..., destination: _Optional[str] = ..., read_only: _Optional[bool] = ..., propagation: _Optional[str] = ..., system_path: _Optional[bool] = ..., system_reason: _Optional[str] = ...) -> None: ...

class PublishedPort(_message.Message):
    __slots__ = ("host_ip", "host_port", "container_port", "protocol")
    HOST_IP_FIELD_NUMBER: _ClassVar[int]
    HOST_PORT_FIELD_NUMBER: _ClassVar[int]
    CONTAINER_PORT_FIELD_NUMBER: _ClassVar[int]
    PROTOCOL_FIELD_NUMBER: _ClassVar[int]
    host_ip: str
    host_port: int
    container_port: int
    protocol: str
    def __init__(self, host_ip: _Optional[str] = ..., host_port: _Optional[int] = ..., container_port: _Optional[int] = ..., protocol: _Optional[str] = ...) -> None: ...

class InvVolume(_message.Message):
    __slots__ = ("name", "driver", "scope", "created_unix_ms", "compose_project", "compose_volume", "kind", "bind_device", "anonymous")
    NAME_FIELD_NUMBER: _ClassVar[int]
    DRIVER_FIELD_NUMBER: _ClassVar[int]
    SCOPE_FIELD_NUMBER: _ClassVar[int]
    CREATED_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    COMPOSE_PROJECT_FIELD_NUMBER: _ClassVar[int]
    COMPOSE_VOLUME_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    BIND_DEVICE_FIELD_NUMBER: _ClassVar[int]
    ANONYMOUS_FIELD_NUMBER: _ClassVar[int]
    name: str
    driver: str
    scope: str
    created_unix_ms: int
    compose_project: str
    compose_volume: str
    kind: VolumeKind
    bind_device: str
    anonymous: bool
    def __init__(self, name: _Optional[str] = ..., driver: _Optional[str] = ..., scope: _Optional[str] = ..., created_unix_ms: _Optional[int] = ..., compose_project: _Optional[str] = ..., compose_volume: _Optional[str] = ..., kind: _Optional[_Union[VolumeKind, str]] = ..., bind_device: _Optional[str] = ..., anonymous: _Optional[bool] = ...) -> None: ...

class InvNetwork(_message.Message):
    __slots__ = ("id", "name", "driver", "scope", "internal", "attachable", "enable_ipv6", "compose_project", "compose_network", "ipam", "parent")
    ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    DRIVER_FIELD_NUMBER: _ClassVar[int]
    SCOPE_FIELD_NUMBER: _ClassVar[int]
    INTERNAL_FIELD_NUMBER: _ClassVar[int]
    ATTACHABLE_FIELD_NUMBER: _ClassVar[int]
    ENABLE_IPV6_FIELD_NUMBER: _ClassVar[int]
    COMPOSE_PROJECT_FIELD_NUMBER: _ClassVar[int]
    COMPOSE_NETWORK_FIELD_NUMBER: _ClassVar[int]
    IPAM_FIELD_NUMBER: _ClassVar[int]
    PARENT_FIELD_NUMBER: _ClassVar[int]
    id: str
    name: str
    driver: str
    scope: str
    internal: bool
    attachable: bool
    enable_ipv6: bool
    compose_project: str
    compose_network: str
    ipam: _containers.RepeatedCompositeFieldContainer[IpamPool]
    parent: str
    def __init__(self, id: _Optional[str] = ..., name: _Optional[str] = ..., driver: _Optional[str] = ..., scope: _Optional[str] = ..., internal: _Optional[bool] = ..., attachable: _Optional[bool] = ..., enable_ipv6: _Optional[bool] = ..., compose_project: _Optional[str] = ..., compose_network: _Optional[str] = ..., ipam: _Optional[_Iterable[_Union[IpamPool, _Mapping]]] = ..., parent: _Optional[str] = ...) -> None: ...

class IpamPool(_message.Message):
    __slots__ = ("subnet", "gateway", "ip_range")
    SUBNET_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_FIELD_NUMBER: _ClassVar[int]
    IP_RANGE_FIELD_NUMBER: _ClassVar[int]
    subnet: str
    gateway: str
    ip_range: str
    def __init__(self, subnet: _Optional[str] = ..., gateway: _Optional[str] = ..., ip_range: _Optional[str] = ...) -> None: ...

class InvImage(_message.Message):
    __slots__ = ("id", "repo_tags", "repo_digests", "origin", "created_unix_ms", "size_bytes")
    ID_FIELD_NUMBER: _ClassVar[int]
    REPO_TAGS_FIELD_NUMBER: _ClassVar[int]
    REPO_DIGESTS_FIELD_NUMBER: _ClassVar[int]
    ORIGIN_FIELD_NUMBER: _ClassVar[int]
    CREATED_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    SIZE_BYTES_FIELD_NUMBER: _ClassVar[int]
    id: str
    repo_tags: _containers.RepeatedScalarFieldContainer[str]
    repo_digests: _containers.RepeatedScalarFieldContainer[str]
    origin: ImageOrigin
    created_unix_ms: int
    size_bytes: int
    def __init__(self, id: _Optional[str] = ..., repo_tags: _Optional[_Iterable[str]] = ..., repo_digests: _Optional[_Iterable[str]] = ..., origin: _Optional[_Union[ImageOrigin, str]] = ..., created_unix_ms: _Optional[int] = ..., size_bytes: _Optional[int] = ...) -> None: ...

class InventoryParams(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class ReadDefinitionParams(_message.Message):
    __slots__ = ("stack_key", "read_compose_files")
    STACK_KEY_FIELD_NUMBER: _ClassVar[int]
    READ_COMPOSE_FILES_FIELD_NUMBER: _ClassVar[int]
    stack_key: str
    read_compose_files: bool
    def __init__(self, stack_key: _Optional[str] = ..., read_compose_files: _Optional[bool] = ...) -> None: ...

class InventoryResult(_message.Message):
    __slots__ = ("inventory_id", "chunk_count")
    INVENTORY_ID_FIELD_NUMBER: _ClassVar[int]
    CHUNK_COUNT_FIELD_NUMBER: _ClassVar[int]
    inventory_id: str
    chunk_count: int
    def __init__(self, inventory_id: _Optional[str] = ..., chunk_count: _Optional[int] = ...) -> None: ...

class DefinitionResult(_message.Message):
    __slots__ = ("stack_key", "working_dir", "config_files", "environment_file", "working_dir_mixed", "files", "missing_files", "drift", "service_hashes", "docker_description", "compose_version", "warnings", "environment_files")
    STACK_KEY_FIELD_NUMBER: _ClassVar[int]
    WORKING_DIR_FIELD_NUMBER: _ClassVar[int]
    CONFIG_FILES_FIELD_NUMBER: _ClassVar[int]
    ENVIRONMENT_FILE_FIELD_NUMBER: _ClassVar[int]
    WORKING_DIR_MIXED_FIELD_NUMBER: _ClassVar[int]
    FILES_FIELD_NUMBER: _ClassVar[int]
    MISSING_FILES_FIELD_NUMBER: _ClassVar[int]
    DRIFT_FIELD_NUMBER: _ClassVar[int]
    SERVICE_HASHES_FIELD_NUMBER: _ClassVar[int]
    DOCKER_DESCRIPTION_FIELD_NUMBER: _ClassVar[int]
    COMPOSE_VERSION_FIELD_NUMBER: _ClassVar[int]
    WARNINGS_FIELD_NUMBER: _ClassVar[int]
    ENVIRONMENT_FILES_FIELD_NUMBER: _ClassVar[int]
    stack_key: str
    working_dir: str
    config_files: _containers.RepeatedScalarFieldContainer[str]
    environment_file: str
    working_dir_mixed: bool
    files: _containers.RepeatedCompositeFieldContainer[DefinitionFile]
    missing_files: _containers.RepeatedScalarFieldContainer[str]
    drift: DefinitionDrift
    service_hashes: _containers.RepeatedCompositeFieldContainer[ServiceHash]
    docker_description: bytes
    compose_version: str
    warnings: _containers.RepeatedScalarFieldContainer[str]
    environment_files: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, stack_key: _Optional[str] = ..., working_dir: _Optional[str] = ..., config_files: _Optional[_Iterable[str]] = ..., environment_file: _Optional[str] = ..., working_dir_mixed: _Optional[bool] = ..., files: _Optional[_Iterable[_Union[DefinitionFile, _Mapping]]] = ..., missing_files: _Optional[_Iterable[str]] = ..., drift: _Optional[_Union[DefinitionDrift, str]] = ..., service_hashes: _Optional[_Iterable[_Union[ServiceHash, _Mapping]]] = ..., docker_description: _Optional[bytes] = ..., compose_version: _Optional[str] = ..., warnings: _Optional[_Iterable[str]] = ..., environment_files: _Optional[_Iterable[str]] = ...) -> None: ...

class DefinitionFile(_message.Message):
    __slots__ = ("path", "role", "content", "sha256", "mtime_unix_ms")
    PATH_FIELD_NUMBER: _ClassVar[int]
    ROLE_FIELD_NUMBER: _ClassVar[int]
    CONTENT_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    MTIME_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    path: str
    role: FileRole
    content: bytes
    sha256: str
    mtime_unix_ms: int
    def __init__(self, path: _Optional[str] = ..., role: _Optional[_Union[FileRole, str]] = ..., content: _Optional[bytes] = ..., sha256: _Optional[str] = ..., mtime_unix_ms: _Optional[int] = ...) -> None: ...

class ServiceHash(_message.Message):
    __slots__ = ("service", "label_hash", "current_hash", "deployed_compose_version", "not_deployed")
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    LABEL_HASH_FIELD_NUMBER: _ClassVar[int]
    CURRENT_HASH_FIELD_NUMBER: _ClassVar[int]
    DEPLOYED_COMPOSE_VERSION_FIELD_NUMBER: _ClassVar[int]
    NOT_DEPLOYED_FIELD_NUMBER: _ClassVar[int]
    service: str
    label_hash: str
    current_hash: str
    deployed_compose_version: str
    not_deployed: bool
    def __init__(self, service: _Optional[str] = ..., label_hash: _Optional[str] = ..., current_hash: _Optional[str] = ..., deployed_compose_version: _Optional[str] = ..., not_deployed: _Optional[bool] = ...) -> None: ...
