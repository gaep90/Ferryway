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

class BackupFailure(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    BACKUP_FAILURE_UNSPECIFIED: _ClassVar[BackupFailure]
    BACKUP_FAILURE_NONE: _ClassVar[BackupFailure]
    BACKUP_FAILURE_PREFLIGHT_REPO_MISSING: _ClassVar[BackupFailure]
    BACKUP_FAILURE_PREFLIGHT_LOCKED: _ClassVar[BackupFailure]
    BACKUP_FAILURE_PREFLIGHT_PASSWORD: _ClassVar[BackupFailure]
    BACKUP_FAILURE_PREFLIGHT_UNREACHABLE: _ClassVar[BackupFailure]
    BACKUP_FAILURE_PREFLIGHT_PARENT: _ClassVar[BackupFailure]
    BACKUP_FAILURE_STACK_CHANGED: _ClassVar[BackupFailure]
    BACKUP_FAILURE_JOURNAL: _ClassVar[BackupFailure]
    BACKUP_FAILURE_STOP: _ClassVar[BackupFailure]
    BACKUP_FAILURE_COPY: _ClassVar[BackupFailure]
    BACKUP_FAILURE_REPOSITORY_UNREACHABLE: _ClassVar[BackupFailure]
    BACKUP_FAILURE_DOWNTIME_LIMIT: _ClassVar[BackupFailure]
    BACKUP_FAILURE_CANCELLED: _ClassVar[BackupFailure]
    BACKUP_FAILURE_RESTART_UNHEALTHY: _ClassVar[BackupFailure]
    BACKUP_FAILURE_INTERRUPTED: _ClassVar[BackupFailure]
    BACKUP_FAILURE_SERVICE_CONTAINER: _ClassVar[BackupFailure]
    BACKUP_FAILURE_PREFLIGHT_FAILED: _ClassVar[BackupFailure]
    BACKUP_FAILURE_HOT_PASS: _ClassVar[BackupFailure]

class RestoreFailure(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    RESTORE_FAILURE_UNSPECIFIED: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_NONE: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_DOCKER: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_CONFLICT: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_VOLUME_MISSING: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_VOLUME_NOT_LOCAL: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_IN_USE: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_USED_OUTSIDE_STACK: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_TARGET_NOT_EMPTY: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_SOURCE_MISSING: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_SYSTEM_PATH: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_UNSUPPORTED_PATH: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_REPOSITORY: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_RESTIC: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_HELPER: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_DEFINITION_MISSING: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_DEFINITION_INVALID: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_STACK_EXISTS: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_NETWORK_MISSING: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_IMAGE_UNAVAILABLE: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_FILES_DIFFER: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_COMPOSE: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_START: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_NOT_HEALTHY: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_CANCELLED: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_TIMED_OUT: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_STACK_UNKNOWN: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_OWN_CONTAINER: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_UNSAFE_SETTING: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_TARGET_OUTSIDE_STACK: _ClassVar[RestoreFailure]
    RESTORE_FAILURE_STATE: _ClassVar[RestoreFailure]

class RestoreItemKind(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    RESTORE_ITEM_KIND_UNSPECIFIED: _ClassVar[RestoreItemKind]
    RESTORE_ITEM_KIND_VOLUME: _ClassVar[RestoreItemKind]
    RESTORE_ITEM_KIND_BIND: _ClassVar[RestoreItemKind]
    RESTORE_ITEM_KIND_BIND_TO_VOLUME: _ClassVar[RestoreItemKind]

class RestoreImageState(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    RESTORE_IMAGE_STATE_UNSPECIFIED: _ClassVar[RestoreImageState]
    RESTORE_IMAGE_STATE_PRESENT: _ClassVar[RestoreImageState]
    RESTORE_IMAGE_STATE_PULLED: _ClassVar[RestoreImageState]
    RESTORE_IMAGE_STATE_PULLABLE: _ClassVar[RestoreImageState]
    RESTORE_IMAGE_STATE_UNAVAILABLE: _ClassVar[RestoreImageState]

class RestoreDefinitionSource(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    RESTORE_DEFINITION_SOURCE_UNSPECIFIED: _ClassVar[RestoreDefinitionSource]
    RESTORE_DEFINITION_SOURCE_COMPOSE_FILES: _ClassVar[RestoreDefinitionSource]
    RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION: _ClassVar[RestoreDefinitionSource]

class RestorePolicyAction(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    RESTORE_POLICY_ACTION_UNSPECIFIED: _ClassVar[RestorePolicyAction]
    RESTORE_POLICY_ACTION_SET_NO: _ClassVar[RestorePolicyAction]
    RESTORE_POLICY_ACTION_RESTORE: _ClassVar[RestorePolicyAction]

class StackHoldPurpose(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    STACK_HOLD_PURPOSE_UNSPECIFIED: _ClassVar[StackHoldPurpose]
    STACK_HOLD_PURPOSE_RESTORE_IN_PLACE: _ClassVar[StackHoldPurpose]
    STACK_HOLD_PURPOSE_RELOCATE: _ClassVar[StackHoldPurpose]

class StackFailure(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    STACK_FAILURE_UNSPECIFIED: _ClassVar[StackFailure]
    STACK_FAILURE_NONE: _ClassVar[StackFailure]
    STACK_FAILURE_STACK_UNKNOWN: _ClassVar[StackFailure]
    STACK_FAILURE_DOCKER: _ClassVar[StackFailure]
    STACK_FAILURE_JOURNAL: _ClassVar[StackFailure]
    STACK_FAILURE_STOP: _ClassVar[StackFailure]
    STACK_FAILURE_POLICY: _ClassVar[StackFailure]
    STACK_FAILURE_START: _ClassVar[StackFailure]
    STACK_FAILURE_NOT_HEALTHY: _ClassVar[StackFailure]
    STACK_FAILURE_HOLD_NOT_FOUND: _ClassVar[StackFailure]
    STACK_FAILURE_HELD: _ClassVar[StackFailure]
    STACK_FAILURE_CANCELLED: _ClassVar[StackFailure]

class StackStartMode(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    STACK_START_MODE_UNSPECIFIED: _ClassVar[StackStartMode]
    STACK_START_MODE_HELD: _ClassVar[StackStartMode]
    STACK_START_MODE_CHECK: _ClassVar[StackStartMode]
    STACK_START_MODE_LISTED: _ClassVar[StackStartMode]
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
BACKUP_FAILURE_UNSPECIFIED: BackupFailure
BACKUP_FAILURE_NONE: BackupFailure
BACKUP_FAILURE_PREFLIGHT_REPO_MISSING: BackupFailure
BACKUP_FAILURE_PREFLIGHT_LOCKED: BackupFailure
BACKUP_FAILURE_PREFLIGHT_PASSWORD: BackupFailure
BACKUP_FAILURE_PREFLIGHT_UNREACHABLE: BackupFailure
BACKUP_FAILURE_PREFLIGHT_PARENT: BackupFailure
BACKUP_FAILURE_STACK_CHANGED: BackupFailure
BACKUP_FAILURE_JOURNAL: BackupFailure
BACKUP_FAILURE_STOP: BackupFailure
BACKUP_FAILURE_COPY: BackupFailure
BACKUP_FAILURE_REPOSITORY_UNREACHABLE: BackupFailure
BACKUP_FAILURE_DOWNTIME_LIMIT: BackupFailure
BACKUP_FAILURE_CANCELLED: BackupFailure
BACKUP_FAILURE_RESTART_UNHEALTHY: BackupFailure
BACKUP_FAILURE_INTERRUPTED: BackupFailure
BACKUP_FAILURE_SERVICE_CONTAINER: BackupFailure
BACKUP_FAILURE_PREFLIGHT_FAILED: BackupFailure
BACKUP_FAILURE_HOT_PASS: BackupFailure
RESTORE_FAILURE_UNSPECIFIED: RestoreFailure
RESTORE_FAILURE_NONE: RestoreFailure
RESTORE_FAILURE_DOCKER: RestoreFailure
RESTORE_FAILURE_CONFLICT: RestoreFailure
RESTORE_FAILURE_VOLUME_MISSING: RestoreFailure
RESTORE_FAILURE_VOLUME_NOT_LOCAL: RestoreFailure
RESTORE_FAILURE_IN_USE: RestoreFailure
RESTORE_FAILURE_USED_OUTSIDE_STACK: RestoreFailure
RESTORE_FAILURE_TARGET_NOT_EMPTY: RestoreFailure
RESTORE_FAILURE_SOURCE_MISSING: RestoreFailure
RESTORE_FAILURE_SYSTEM_PATH: RestoreFailure
RESTORE_FAILURE_UNSUPPORTED_PATH: RestoreFailure
RESTORE_FAILURE_REPOSITORY: RestoreFailure
RESTORE_FAILURE_RESTIC: RestoreFailure
RESTORE_FAILURE_HELPER: RestoreFailure
RESTORE_FAILURE_DEFINITION_MISSING: RestoreFailure
RESTORE_FAILURE_DEFINITION_INVALID: RestoreFailure
RESTORE_FAILURE_STACK_EXISTS: RestoreFailure
RESTORE_FAILURE_NETWORK_MISSING: RestoreFailure
RESTORE_FAILURE_IMAGE_UNAVAILABLE: RestoreFailure
RESTORE_FAILURE_FILES_DIFFER: RestoreFailure
RESTORE_FAILURE_COMPOSE: RestoreFailure
RESTORE_FAILURE_START: RestoreFailure
RESTORE_FAILURE_NOT_HEALTHY: RestoreFailure
RESTORE_FAILURE_CANCELLED: RestoreFailure
RESTORE_FAILURE_TIMED_OUT: RestoreFailure
RESTORE_FAILURE_STACK_UNKNOWN: RestoreFailure
RESTORE_FAILURE_OWN_CONTAINER: RestoreFailure
RESTORE_FAILURE_UNSAFE_SETTING: RestoreFailure
RESTORE_FAILURE_TARGET_OUTSIDE_STACK: RestoreFailure
RESTORE_FAILURE_STATE: RestoreFailure
RESTORE_ITEM_KIND_UNSPECIFIED: RestoreItemKind
RESTORE_ITEM_KIND_VOLUME: RestoreItemKind
RESTORE_ITEM_KIND_BIND: RestoreItemKind
RESTORE_ITEM_KIND_BIND_TO_VOLUME: RestoreItemKind
RESTORE_IMAGE_STATE_UNSPECIFIED: RestoreImageState
RESTORE_IMAGE_STATE_PRESENT: RestoreImageState
RESTORE_IMAGE_STATE_PULLED: RestoreImageState
RESTORE_IMAGE_STATE_PULLABLE: RestoreImageState
RESTORE_IMAGE_STATE_UNAVAILABLE: RestoreImageState
RESTORE_DEFINITION_SOURCE_UNSPECIFIED: RestoreDefinitionSource
RESTORE_DEFINITION_SOURCE_COMPOSE_FILES: RestoreDefinitionSource
RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION: RestoreDefinitionSource
RESTORE_POLICY_ACTION_UNSPECIFIED: RestorePolicyAction
RESTORE_POLICY_ACTION_SET_NO: RestorePolicyAction
RESTORE_POLICY_ACTION_RESTORE: RestorePolicyAction
STACK_HOLD_PURPOSE_UNSPECIFIED: StackHoldPurpose
STACK_HOLD_PURPOSE_RESTORE_IN_PLACE: StackHoldPurpose
STACK_HOLD_PURPOSE_RELOCATE: StackHoldPurpose
STACK_FAILURE_UNSPECIFIED: StackFailure
STACK_FAILURE_NONE: StackFailure
STACK_FAILURE_STACK_UNKNOWN: StackFailure
STACK_FAILURE_DOCKER: StackFailure
STACK_FAILURE_JOURNAL: StackFailure
STACK_FAILURE_STOP: StackFailure
STACK_FAILURE_POLICY: StackFailure
STACK_FAILURE_START: StackFailure
STACK_FAILURE_NOT_HEALTHY: StackFailure
STACK_FAILURE_HOLD_NOT_FOUND: StackFailure
STACK_FAILURE_HELD: StackFailure
STACK_FAILURE_CANCELLED: StackFailure
STACK_START_MODE_UNSPECIFIED: StackStartMode
STACK_START_MODE_HELD: StackStartMode
STACK_START_MODE_CHECK: StackStartMode
STACK_START_MODE_LISTED: StackStartMode

class Frame(_message.Message):
    __slots__ = ("hello", "heartbeat", "inventory", "operation_accepted", "operation_rejected", "progress", "log_lines", "operation_result", "resync", "certificate_renewal_request", "certificate_installed", "welcome", "refused", "operation", "cancel", "new_certificate", "log_ack", "backup_step_event", "backup_result_ack")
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
    BACKUP_STEP_EVENT_FIELD_NUMBER: _ClassVar[int]
    BACKUP_RESULT_ACK_FIELD_NUMBER: _ClassVar[int]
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
    backup_step_event: BackupStepEvent
    backup_result_ack: BackupResultAck
    def __init__(self, hello: _Optional[_Union[Hello, _Mapping]] = ..., heartbeat: _Optional[_Union[Heartbeat, _Mapping]] = ..., inventory: _Optional[_Union[Inventory, _Mapping]] = ..., operation_accepted: _Optional[_Union[OperationAccepted, _Mapping]] = ..., operation_rejected: _Optional[_Union[OperationRejected, _Mapping]] = ..., progress: _Optional[_Union[Progress, _Mapping]] = ..., log_lines: _Optional[_Union[LogLines, _Mapping]] = ..., operation_result: _Optional[_Union[OperationResult, _Mapping]] = ..., resync: _Optional[_Union[Resync, _Mapping]] = ..., certificate_renewal_request: _Optional[_Union[CertificateRenewalRequest, _Mapping]] = ..., certificate_installed: _Optional[_Union[CertificateInstalled, _Mapping]] = ..., welcome: _Optional[_Union[Welcome, _Mapping]] = ..., refused: _Optional[_Union[Refused, _Mapping]] = ..., operation: _Optional[_Union[Operation, _Mapping]] = ..., cancel: _Optional[_Union[Cancel, _Mapping]] = ..., new_certificate: _Optional[_Union[NewCertificate, _Mapping]] = ..., log_ack: _Optional[_Union[LogAck, _Mapping]] = ..., backup_step_event: _Optional[_Union[BackupStepEvent, _Mapping]] = ..., backup_result_ack: _Optional[_Union[BackupResultAck, _Mapping]] = ...) -> None: ...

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
    __slots__ = ("operation_id", "step", "percent", "bytes_done", "total_bytes", "files_done", "total_files", "seconds_remaining")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    STEP_FIELD_NUMBER: _ClassVar[int]
    PERCENT_FIELD_NUMBER: _ClassVar[int]
    BYTES_DONE_FIELD_NUMBER: _ClassVar[int]
    TOTAL_BYTES_FIELD_NUMBER: _ClassVar[int]
    FILES_DONE_FIELD_NUMBER: _ClassVar[int]
    TOTAL_FILES_FIELD_NUMBER: _ClassVar[int]
    SECONDS_REMAINING_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    step: str
    percent: int
    bytes_done: int
    total_bytes: int
    files_done: int
    total_files: int
    seconds_remaining: int
    def __init__(self, operation_id: _Optional[str] = ..., step: _Optional[str] = ..., percent: _Optional[int] = ..., bytes_done: _Optional[int] = ..., total_bytes: _Optional[int] = ..., files_done: _Optional[int] = ..., total_files: _Optional[int] = ..., seconds_remaining: _Optional[int] = ...) -> None: ...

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
    __slots__ = ("operation_id", "outcome", "detail", "payload", "inventory", "definition", "backup", "restore_volume_create", "restore_network_create", "restore_data", "restore_images_check", "restore_stack_recreate", "restore_restart_policy", "stack_stop", "stack_start", "restore_data_check", "restore_stack_check")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_FIELD_NUMBER: _ClassVar[int]
    INVENTORY_FIELD_NUMBER: _ClassVar[int]
    DEFINITION_FIELD_NUMBER: _ClassVar[int]
    BACKUP_FIELD_NUMBER: _ClassVar[int]
    RESTORE_VOLUME_CREATE_FIELD_NUMBER: _ClassVar[int]
    RESTORE_NETWORK_CREATE_FIELD_NUMBER: _ClassVar[int]
    RESTORE_DATA_FIELD_NUMBER: _ClassVar[int]
    RESTORE_IMAGES_CHECK_FIELD_NUMBER: _ClassVar[int]
    RESTORE_STACK_RECREATE_FIELD_NUMBER: _ClassVar[int]
    RESTORE_RESTART_POLICY_FIELD_NUMBER: _ClassVar[int]
    STACK_STOP_FIELD_NUMBER: _ClassVar[int]
    STACK_START_FIELD_NUMBER: _ClassVar[int]
    RESTORE_DATA_CHECK_FIELD_NUMBER: _ClassVar[int]
    RESTORE_STACK_CHECK_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    outcome: OperationOutcome
    detail: str
    payload: bytes
    inventory: InventoryResult
    definition: DefinitionResult
    backup: BackupResult
    restore_volume_create: RestoreVolumeCreateResult
    restore_network_create: RestoreNetworkCreateResult
    restore_data: RestoreDataResult
    restore_images_check: RestoreImagesCheckResult
    restore_stack_recreate: RestoreStackRecreateResult
    restore_restart_policy: RestoreRestartPolicyResult
    stack_stop: StackStopResult
    stack_start: StackStartResult
    restore_data_check: RestoreDataResult
    restore_stack_check: RestoreStackRecreateResult
    def __init__(self, operation_id: _Optional[str] = ..., outcome: _Optional[_Union[OperationOutcome, str]] = ..., detail: _Optional[str] = ..., payload: _Optional[bytes] = ..., inventory: _Optional[_Union[InventoryResult, _Mapping]] = ..., definition: _Optional[_Union[DefinitionResult, _Mapping]] = ..., backup: _Optional[_Union[BackupResult, _Mapping]] = ..., restore_volume_create: _Optional[_Union[RestoreVolumeCreateResult, _Mapping]] = ..., restore_network_create: _Optional[_Union[RestoreNetworkCreateResult, _Mapping]] = ..., restore_data: _Optional[_Union[RestoreDataResult, _Mapping]] = ..., restore_images_check: _Optional[_Union[RestoreImagesCheckResult, _Mapping]] = ..., restore_stack_recreate: _Optional[_Union[RestoreStackRecreateResult, _Mapping]] = ..., restore_restart_policy: _Optional[_Union[RestoreRestartPolicyResult, _Mapping]] = ..., stack_stop: _Optional[_Union[StackStopResult, _Mapping]] = ..., stack_start: _Optional[_Union[StackStartResult, _Mapping]] = ..., restore_data_check: _Optional[_Union[RestoreDataResult, _Mapping]] = ..., restore_stack_check: _Optional[_Union[RestoreStackRecreateResult, _Mapping]] = ...) -> None: ...

class Resync(_message.Message):
    __slots__ = ("entries",)
    ENTRIES_FIELD_NUMBER: _ClassVar[int]
    entries: _containers.RepeatedCompositeFieldContainer[JournalEntry]
    def __init__(self, entries: _Optional[_Iterable[_Union[JournalEntry, _Mapping]]] = ...) -> None: ...

class JournalEntry(_message.Message):
    __slots__ = ("operation_id", "state", "outcome", "detail", "backup", "type", "restore_result", "stack_hold")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    BACKUP_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    RESTORE_RESULT_FIELD_NUMBER: _ClassVar[int]
    STACK_HOLD_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    state: str
    outcome: OperationOutcome
    detail: str
    backup: BackupResult
    type: str
    restore_result: OperationResult
    stack_hold: StackHoldState
    def __init__(self, operation_id: _Optional[str] = ..., state: _Optional[str] = ..., outcome: _Optional[_Union[OperationOutcome, str]] = ..., detail: _Optional[str] = ..., backup: _Optional[_Union[BackupResult, _Mapping]] = ..., type: _Optional[str] = ..., restore_result: _Optional[_Union[OperationResult, _Mapping]] = ..., stack_hold: _Optional[_Union[StackHoldState, _Mapping]] = ...) -> None: ...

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
    __slots__ = ("operation_id", "type", "deadline_unix_ms", "params", "inventory", "read_definition", "backup", "restore_volume_create", "restore_network_create", "restore_data", "restore_images_check", "restore_stack_recreate", "restore_restart_policy", "stack_stop", "stack_start", "restore_data_check", "restore_stack_check")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    DEADLINE_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    PARAMS_FIELD_NUMBER: _ClassVar[int]
    INVENTORY_FIELD_NUMBER: _ClassVar[int]
    READ_DEFINITION_FIELD_NUMBER: _ClassVar[int]
    BACKUP_FIELD_NUMBER: _ClassVar[int]
    RESTORE_VOLUME_CREATE_FIELD_NUMBER: _ClassVar[int]
    RESTORE_NETWORK_CREATE_FIELD_NUMBER: _ClassVar[int]
    RESTORE_DATA_FIELD_NUMBER: _ClassVar[int]
    RESTORE_IMAGES_CHECK_FIELD_NUMBER: _ClassVar[int]
    RESTORE_STACK_RECREATE_FIELD_NUMBER: _ClassVar[int]
    RESTORE_RESTART_POLICY_FIELD_NUMBER: _ClassVar[int]
    STACK_STOP_FIELD_NUMBER: _ClassVar[int]
    STACK_START_FIELD_NUMBER: _ClassVar[int]
    RESTORE_DATA_CHECK_FIELD_NUMBER: _ClassVar[int]
    RESTORE_STACK_CHECK_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    type: str
    deadline_unix_ms: int
    params: bytes
    inventory: InventoryParams
    read_definition: ReadDefinitionParams
    backup: BackupParams
    restore_volume_create: RestoreVolumeCreateParams
    restore_network_create: RestoreNetworkCreateParams
    restore_data: RestoreDataParams
    restore_images_check: RestoreImagesCheckParams
    restore_stack_recreate: RestoreStackRecreateParams
    restore_restart_policy: RestoreRestartPolicyParams
    stack_stop: StackStopParams
    stack_start: StackStartParams
    restore_data_check: RestoreDataParams
    restore_stack_check: RestoreStackRecreateParams
    def __init__(self, operation_id: _Optional[str] = ..., type: _Optional[str] = ..., deadline_unix_ms: _Optional[int] = ..., params: _Optional[bytes] = ..., inventory: _Optional[_Union[InventoryParams, _Mapping]] = ..., read_definition: _Optional[_Union[ReadDefinitionParams, _Mapping]] = ..., backup: _Optional[_Union[BackupParams, _Mapping]] = ..., restore_volume_create: _Optional[_Union[RestoreVolumeCreateParams, _Mapping]] = ..., restore_network_create: _Optional[_Union[RestoreNetworkCreateParams, _Mapping]] = ..., restore_data: _Optional[_Union[RestoreDataParams, _Mapping]] = ..., restore_images_check: _Optional[_Union[RestoreImagesCheckParams, _Mapping]] = ..., restore_stack_recreate: _Optional[_Union[RestoreStackRecreateParams, _Mapping]] = ..., restore_restart_policy: _Optional[_Union[RestoreRestartPolicyParams, _Mapping]] = ..., stack_stop: _Optional[_Union[StackStopParams, _Mapping]] = ..., stack_start: _Optional[_Union[StackStartParams, _Mapping]] = ..., restore_data_check: _Optional[_Union[RestoreDataParams, _Mapping]] = ..., restore_stack_check: _Optional[_Union[RestoreStackRecreateParams, _Mapping]] = ...) -> None: ...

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

class BackupParams(_message.Message):
    __slots__ = ("stack_key", "stack_id", "volumes", "binds", "containers", "repository_url", "repository_password", "parent_snapshot_id", "downtime_limit_s", "health_timeout_s", "repository_unreachable_grace_s", "hot_limit_s", "full_check")
    STACK_KEY_FIELD_NUMBER: _ClassVar[int]
    STACK_ID_FIELD_NUMBER: _ClassVar[int]
    VOLUMES_FIELD_NUMBER: _ClassVar[int]
    BINDS_FIELD_NUMBER: _ClassVar[int]
    CONTAINERS_FIELD_NUMBER: _ClassVar[int]
    REPOSITORY_URL_FIELD_NUMBER: _ClassVar[int]
    REPOSITORY_PASSWORD_FIELD_NUMBER: _ClassVar[int]
    PARENT_SNAPSHOT_ID_FIELD_NUMBER: _ClassVar[int]
    DOWNTIME_LIMIT_S_FIELD_NUMBER: _ClassVar[int]
    HEALTH_TIMEOUT_S_FIELD_NUMBER: _ClassVar[int]
    REPOSITORY_UNREACHABLE_GRACE_S_FIELD_NUMBER: _ClassVar[int]
    HOT_LIMIT_S_FIELD_NUMBER: _ClassVar[int]
    FULL_CHECK_FIELD_NUMBER: _ClassVar[int]
    stack_key: str
    stack_id: str
    volumes: _containers.RepeatedScalarFieldContainer[str]
    binds: _containers.RepeatedScalarFieldContainer[str]
    containers: _containers.RepeatedScalarFieldContainer[str]
    repository_url: str
    repository_password: str
    parent_snapshot_id: str
    downtime_limit_s: int
    health_timeout_s: int
    repository_unreachable_grace_s: int
    hot_limit_s: int
    full_check: bool
    def __init__(self, stack_key: _Optional[str] = ..., stack_id: _Optional[str] = ..., volumes: _Optional[_Iterable[str]] = ..., binds: _Optional[_Iterable[str]] = ..., containers: _Optional[_Iterable[str]] = ..., repository_url: _Optional[str] = ..., repository_password: _Optional[str] = ..., parent_snapshot_id: _Optional[str] = ..., downtime_limit_s: _Optional[int] = ..., health_timeout_s: _Optional[int] = ..., repository_unreachable_grace_s: _Optional[int] = ..., hot_limit_s: _Optional[int] = ..., full_check: _Optional[bool] = ...) -> None: ...

class BackupResult(_message.Message):
    __slots__ = ("snapshot_id", "failure", "stack_touched", "stopped_at_unix_ms", "started_at_unix_ms", "healthy_at_unix_ms", "summary", "unreadable", "unreadable_count", "restic_exit_code", "stale_lock_possible", "containers", "complete", "downtime_ms", "steps", "warnings", "hot_snapshot_id", "hot_summary", "full_check_reason")
    SNAPSHOT_ID_FIELD_NUMBER: _ClassVar[int]
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    STACK_TOUCHED_FIELD_NUMBER: _ClassVar[int]
    STOPPED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    STARTED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    HEALTHY_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    SUMMARY_FIELD_NUMBER: _ClassVar[int]
    UNREADABLE_FIELD_NUMBER: _ClassVar[int]
    UNREADABLE_COUNT_FIELD_NUMBER: _ClassVar[int]
    RESTIC_EXIT_CODE_FIELD_NUMBER: _ClassVar[int]
    STALE_LOCK_POSSIBLE_FIELD_NUMBER: _ClassVar[int]
    CONTAINERS_FIELD_NUMBER: _ClassVar[int]
    COMPLETE_FIELD_NUMBER: _ClassVar[int]
    DOWNTIME_MS_FIELD_NUMBER: _ClassVar[int]
    STEPS_FIELD_NUMBER: _ClassVar[int]
    WARNINGS_FIELD_NUMBER: _ClassVar[int]
    HOT_SNAPSHOT_ID_FIELD_NUMBER: _ClassVar[int]
    HOT_SUMMARY_FIELD_NUMBER: _ClassVar[int]
    FULL_CHECK_REASON_FIELD_NUMBER: _ClassVar[int]
    snapshot_id: str
    failure: BackupFailure
    stack_touched: bool
    stopped_at_unix_ms: int
    started_at_unix_ms: int
    healthy_at_unix_ms: int
    summary: BackupResticSummary
    unreadable: _containers.RepeatedScalarFieldContainer[str]
    unreadable_count: int
    restic_exit_code: int
    stale_lock_possible: bool
    containers: _containers.RepeatedCompositeFieldContainer[BackupContainerState]
    complete: bool
    downtime_ms: int
    steps: _containers.RepeatedCompositeFieldContainer[BackupStepEvent]
    warnings: _containers.RepeatedScalarFieldContainer[str]
    hot_snapshot_id: str
    hot_summary: BackupResticSummary
    full_check_reason: str
    def __init__(self, snapshot_id: _Optional[str] = ..., failure: _Optional[_Union[BackupFailure, str]] = ..., stack_touched: _Optional[bool] = ..., stopped_at_unix_ms: _Optional[int] = ..., started_at_unix_ms: _Optional[int] = ..., healthy_at_unix_ms: _Optional[int] = ..., summary: _Optional[_Union[BackupResticSummary, _Mapping]] = ..., unreadable: _Optional[_Iterable[str]] = ..., unreadable_count: _Optional[int] = ..., restic_exit_code: _Optional[int] = ..., stale_lock_possible: _Optional[bool] = ..., containers: _Optional[_Iterable[_Union[BackupContainerState, _Mapping]]] = ..., complete: _Optional[bool] = ..., downtime_ms: _Optional[int] = ..., steps: _Optional[_Iterable[_Union[BackupStepEvent, _Mapping]]] = ..., warnings: _Optional[_Iterable[str]] = ..., hot_snapshot_id: _Optional[str] = ..., hot_summary: _Optional[_Union[BackupResticSummary, _Mapping]] = ..., full_check_reason: _Optional[str] = ...) -> None: ...

class BackupResticSummary(_message.Message):
    __slots__ = ("files_new", "files_changed", "files_unmodified", "total_files_processed", "total_bytes_processed", "data_added", "data_added_packed", "total_duration_s", "backup_start", "backup_end")
    FILES_NEW_FIELD_NUMBER: _ClassVar[int]
    FILES_CHANGED_FIELD_NUMBER: _ClassVar[int]
    FILES_UNMODIFIED_FIELD_NUMBER: _ClassVar[int]
    TOTAL_FILES_PROCESSED_FIELD_NUMBER: _ClassVar[int]
    TOTAL_BYTES_PROCESSED_FIELD_NUMBER: _ClassVar[int]
    DATA_ADDED_FIELD_NUMBER: _ClassVar[int]
    DATA_ADDED_PACKED_FIELD_NUMBER: _ClassVar[int]
    TOTAL_DURATION_S_FIELD_NUMBER: _ClassVar[int]
    BACKUP_START_FIELD_NUMBER: _ClassVar[int]
    BACKUP_END_FIELD_NUMBER: _ClassVar[int]
    files_new: int
    files_changed: int
    files_unmodified: int
    total_files_processed: int
    total_bytes_processed: int
    data_added: int
    data_added_packed: int
    total_duration_s: float
    backup_start: str
    backup_end: str
    def __init__(self, files_new: _Optional[int] = ..., files_changed: _Optional[int] = ..., files_unmodified: _Optional[int] = ..., total_files_processed: _Optional[int] = ..., total_bytes_processed: _Optional[int] = ..., data_added: _Optional[int] = ..., data_added_packed: _Optional[int] = ..., total_duration_s: _Optional[float] = ..., backup_start: _Optional[str] = ..., backup_end: _Optional[str] = ...) -> None: ...

class BackupContainerState(_message.Message):
    __slots__ = ("name", "was_running", "status", "health", "restart_count", "last_health_output", "up", "started_by_agent")
    NAME_FIELD_NUMBER: _ClassVar[int]
    WAS_RUNNING_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    HEALTH_FIELD_NUMBER: _ClassVar[int]
    RESTART_COUNT_FIELD_NUMBER: _ClassVar[int]
    LAST_HEALTH_OUTPUT_FIELD_NUMBER: _ClassVar[int]
    UP_FIELD_NUMBER: _ClassVar[int]
    STARTED_BY_AGENT_FIELD_NUMBER: _ClassVar[int]
    name: str
    was_running: bool
    status: str
    health: str
    restart_count: int
    last_health_output: str
    up: bool
    started_by_agent: bool
    def __init__(self, name: _Optional[str] = ..., was_running: _Optional[bool] = ..., status: _Optional[str] = ..., health: _Optional[str] = ..., restart_count: _Optional[int] = ..., last_health_output: _Optional[str] = ..., up: _Optional[bool] = ..., started_by_agent: _Optional[bool] = ...) -> None: ...

class BackupStepEvent(_message.Message):
    __slots__ = ("operation_id", "step", "state", "at_unix_ms", "detail")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    STEP_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    step: str
    state: str
    at_unix_ms: int
    detail: str
    def __init__(self, operation_id: _Optional[str] = ..., step: _Optional[str] = ..., state: _Optional[str] = ..., at_unix_ms: _Optional[int] = ..., detail: _Optional[str] = ...) -> None: ...

class BackupResultAck(_message.Message):
    __slots__ = ("operation_id",)
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    def __init__(self, operation_id: _Optional[str] = ...) -> None: ...

class RestoreRepository(_message.Message):
    __slots__ = ("url", "password")
    URL_FIELD_NUMBER: _ClassVar[int]
    PASSWORD_FIELD_NUMBER: _ClassVar[int]
    url: str
    password: str
    def __init__(self, url: _Optional[str] = ..., password: _Optional[str] = ...) -> None: ...

class RestoreVolumeCreateParams(_message.Message):
    __slots__ = ("name", "driver", "driver_opts", "labels")
    class DriverOptsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    class LabelsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    NAME_FIELD_NUMBER: _ClassVar[int]
    DRIVER_FIELD_NUMBER: _ClassVar[int]
    DRIVER_OPTS_FIELD_NUMBER: _ClassVar[int]
    LABELS_FIELD_NUMBER: _ClassVar[int]
    name: str
    driver: str
    driver_opts: _containers.ScalarMap[str, str]
    labels: _containers.ScalarMap[str, str]
    def __init__(self, name: _Optional[str] = ..., driver: _Optional[str] = ..., driver_opts: _Optional[_Mapping[str, str]] = ..., labels: _Optional[_Mapping[str, str]] = ...) -> None: ...

class RestoreVolumeCreateResult(_message.Message):
    __slots__ = ("failure", "created", "existed", "labels_differ")
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    CREATED_FIELD_NUMBER: _ClassVar[int]
    EXISTED_FIELD_NUMBER: _ClassVar[int]
    LABELS_DIFFER_FIELD_NUMBER: _ClassVar[int]
    failure: RestoreFailure
    created: bool
    existed: bool
    labels_differ: bool
    def __init__(self, failure: _Optional[_Union[RestoreFailure, str]] = ..., created: _Optional[bool] = ..., existed: _Optional[bool] = ..., labels_differ: _Optional[bool] = ...) -> None: ...

class RestoreNetworkCreateParams(_message.Message):
    __slots__ = ("name", "driver", "options", "labels", "internal", "attachable", "enable_ipv6", "ipam_driver", "ipam")
    class OptionsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    class LabelsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    NAME_FIELD_NUMBER: _ClassVar[int]
    DRIVER_FIELD_NUMBER: _ClassVar[int]
    OPTIONS_FIELD_NUMBER: _ClassVar[int]
    LABELS_FIELD_NUMBER: _ClassVar[int]
    INTERNAL_FIELD_NUMBER: _ClassVar[int]
    ATTACHABLE_FIELD_NUMBER: _ClassVar[int]
    ENABLE_IPV6_FIELD_NUMBER: _ClassVar[int]
    IPAM_DRIVER_FIELD_NUMBER: _ClassVar[int]
    IPAM_FIELD_NUMBER: _ClassVar[int]
    name: str
    driver: str
    options: _containers.ScalarMap[str, str]
    labels: _containers.ScalarMap[str, str]
    internal: bool
    attachable: bool
    enable_ipv6: bool
    ipam_driver: str
    ipam: _containers.RepeatedCompositeFieldContainer[IpamPool]
    def __init__(self, name: _Optional[str] = ..., driver: _Optional[str] = ..., options: _Optional[_Mapping[str, str]] = ..., labels: _Optional[_Mapping[str, str]] = ..., internal: _Optional[bool] = ..., attachable: _Optional[bool] = ..., enable_ipv6: _Optional[bool] = ..., ipam_driver: _Optional[str] = ..., ipam: _Optional[_Iterable[_Union[IpamPool, _Mapping]]] = ...) -> None: ...

class RestoreNetworkCreateResult(_message.Message):
    __slots__ = ("failure", "created", "existed", "differences", "labels_differ")
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    CREATED_FIELD_NUMBER: _ClassVar[int]
    EXISTED_FIELD_NUMBER: _ClassVar[int]
    DIFFERENCES_FIELD_NUMBER: _ClassVar[int]
    LABELS_DIFFER_FIELD_NUMBER: _ClassVar[int]
    failure: RestoreFailure
    created: bool
    existed: bool
    differences: _containers.RepeatedScalarFieldContainer[str]
    labels_differ: bool
    def __init__(self, failure: _Optional[_Union[RestoreFailure, str]] = ..., created: _Optional[bool] = ..., existed: _Optional[bool] = ..., differences: _Optional[_Iterable[str]] = ..., labels_differ: _Optional[bool] = ...) -> None: ...

class RestoreDataItem(_message.Message):
    __slots__ = ("kind", "source", "target", "overwrite_nonempty")
    KIND_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_NUMBER: _ClassVar[int]
    OVERWRITE_NONEMPTY_FIELD_NUMBER: _ClassVar[int]
    kind: RestoreItemKind
    source: str
    target: str
    overwrite_nonempty: bool
    def __init__(self, kind: _Optional[_Union[RestoreItemKind, str]] = ..., source: _Optional[str] = ..., target: _Optional[str] = ..., overwrite_nonempty: _Optional[bool] = ...) -> None: ...

class RestoreDataParams(_message.Message):
    __slots__ = ("repository", "snapshot_id", "stack_key", "items", "overwrite_nonempty", "timeout_s")
    REPOSITORY_FIELD_NUMBER: _ClassVar[int]
    SNAPSHOT_ID_FIELD_NUMBER: _ClassVar[int]
    STACK_KEY_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    OVERWRITE_NONEMPTY_FIELD_NUMBER: _ClassVar[int]
    TIMEOUT_S_FIELD_NUMBER: _ClassVar[int]
    repository: RestoreRepository
    snapshot_id: str
    stack_key: str
    items: _containers.RepeatedCompositeFieldContainer[RestoreDataItem]
    overwrite_nonempty: bool
    timeout_s: int
    def __init__(self, repository: _Optional[_Union[RestoreRepository, _Mapping]] = ..., snapshot_id: _Optional[str] = ..., stack_key: _Optional[str] = ..., items: _Optional[_Iterable[_Union[RestoreDataItem, _Mapping]]] = ..., overwrite_nonempty: _Optional[bool] = ..., timeout_s: _Optional[int] = ...) -> None: ...

class RestoreItemResult(_message.Message):
    __slots__ = ("kind", "source", "target", "done", "was_empty", "total_files", "files_restored", "files_skipped", "files_deleted", "total_bytes", "bytes_restored", "restic_exit_code", "failure", "write_started", "in_use_by_stack")
    KIND_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_NUMBER: _ClassVar[int]
    DONE_FIELD_NUMBER: _ClassVar[int]
    WAS_EMPTY_FIELD_NUMBER: _ClassVar[int]
    TOTAL_FILES_FIELD_NUMBER: _ClassVar[int]
    FILES_RESTORED_FIELD_NUMBER: _ClassVar[int]
    FILES_SKIPPED_FIELD_NUMBER: _ClassVar[int]
    FILES_DELETED_FIELD_NUMBER: _ClassVar[int]
    TOTAL_BYTES_FIELD_NUMBER: _ClassVar[int]
    BYTES_RESTORED_FIELD_NUMBER: _ClassVar[int]
    RESTIC_EXIT_CODE_FIELD_NUMBER: _ClassVar[int]
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    WRITE_STARTED_FIELD_NUMBER: _ClassVar[int]
    IN_USE_BY_STACK_FIELD_NUMBER: _ClassVar[int]
    kind: RestoreItemKind
    source: str
    target: str
    done: bool
    was_empty: bool
    total_files: int
    files_restored: int
    files_skipped: int
    files_deleted: int
    total_bytes: int
    bytes_restored: int
    restic_exit_code: int
    failure: RestoreFailure
    write_started: bool
    in_use_by_stack: bool
    def __init__(self, kind: _Optional[_Union[RestoreItemKind, str]] = ..., source: _Optional[str] = ..., target: _Optional[str] = ..., done: _Optional[bool] = ..., was_empty: _Optional[bool] = ..., total_files: _Optional[int] = ..., files_restored: _Optional[int] = ..., files_skipped: _Optional[int] = ..., files_deleted: _Optional[int] = ..., total_bytes: _Optional[int] = ..., bytes_restored: _Optional[int] = ..., restic_exit_code: _Optional[int] = ..., failure: _Optional[_Union[RestoreFailure, str]] = ..., write_started: _Optional[bool] = ..., in_use_by_stack: _Optional[bool] = ...) -> None: ...

class RestoreDataResult(_message.Message):
    __slots__ = ("failure", "items")
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    failure: RestoreFailure
    items: _containers.RepeatedCompositeFieldContainer[RestoreItemResult]
    def __init__(self, failure: _Optional[_Union[RestoreFailure, str]] = ..., items: _Optional[_Iterable[_Union[RestoreItemResult, _Mapping]]] = ...) -> None: ...

class RestoreImageStatus(_message.Message):
    __slots__ = ("reference", "state", "reason", "containers", "differs_from_copy")
    REFERENCE_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    CONTAINERS_FIELD_NUMBER: _ClassVar[int]
    DIFFERS_FROM_COPY_FIELD_NUMBER: _ClassVar[int]
    reference: str
    state: RestoreImageState
    reason: str
    containers: _containers.RepeatedScalarFieldContainer[str]
    differs_from_copy: bool
    def __init__(self, reference: _Optional[str] = ..., state: _Optional[_Union[RestoreImageState, str]] = ..., reason: _Optional[str] = ..., containers: _Optional[_Iterable[str]] = ..., differs_from_copy: _Optional[bool] = ...) -> None: ...

class RestoreImagesCheckParams(_message.Message):
    __slots__ = ("repository", "meta_snapshot_id", "pull", "timeout_s")
    REPOSITORY_FIELD_NUMBER: _ClassVar[int]
    META_SNAPSHOT_ID_FIELD_NUMBER: _ClassVar[int]
    PULL_FIELD_NUMBER: _ClassVar[int]
    TIMEOUT_S_FIELD_NUMBER: _ClassVar[int]
    repository: RestoreRepository
    meta_snapshot_id: str
    pull: bool
    timeout_s: int
    def __init__(self, repository: _Optional[_Union[RestoreRepository, _Mapping]] = ..., meta_snapshot_id: _Optional[str] = ..., pull: _Optional[bool] = ..., timeout_s: _Optional[int] = ...) -> None: ...

class RestoreImagesCheckResult(_message.Message):
    __slots__ = ("failure", "images")
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    IMAGES_FIELD_NUMBER: _ClassVar[int]
    failure: RestoreFailure
    images: _containers.RepeatedCompositeFieldContainer[RestoreImageStatus]
    def __init__(self, failure: _Optional[_Union[RestoreFailure, str]] = ..., images: _Optional[_Iterable[_Union[RestoreImageStatus, _Mapping]]] = ...) -> None: ...

class RestoreStackRecreateParams(_message.Message):
    __slots__ = ("repository", "meta_snapshot_id", "source", "confirm_overwrite_files", "pull", "health_timeout_s", "timeout_s")
    REPOSITORY_FIELD_NUMBER: _ClassVar[int]
    META_SNAPSHOT_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    CONFIRM_OVERWRITE_FILES_FIELD_NUMBER: _ClassVar[int]
    PULL_FIELD_NUMBER: _ClassVar[int]
    HEALTH_TIMEOUT_S_FIELD_NUMBER: _ClassVar[int]
    TIMEOUT_S_FIELD_NUMBER: _ClassVar[int]
    repository: RestoreRepository
    meta_snapshot_id: str
    source: RestoreDefinitionSource
    confirm_overwrite_files: bool
    pull: bool
    health_timeout_s: int
    timeout_s: int
    def __init__(self, repository: _Optional[_Union[RestoreRepository, _Mapping]] = ..., meta_snapshot_id: _Optional[str] = ..., source: _Optional[_Union[RestoreDefinitionSource, str]] = ..., confirm_overwrite_files: _Optional[bool] = ..., pull: _Optional[bool] = ..., health_timeout_s: _Optional[int] = ..., timeout_s: _Optional[int] = ...) -> None: ...

class RestoreContainerState(_message.Message):
    __slots__ = ("name", "status", "health", "restart_count", "up", "exit_code")
    NAME_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    HEALTH_FIELD_NUMBER: _ClassVar[int]
    RESTART_COUNT_FIELD_NUMBER: _ClassVar[int]
    UP_FIELD_NUMBER: _ClassVar[int]
    EXIT_CODE_FIELD_NUMBER: _ClassVar[int]
    name: str
    status: str
    health: str
    restart_count: int
    up: bool
    exit_code: int
    def __init__(self, name: _Optional[str] = ..., status: _Optional[str] = ..., health: _Optional[str] = ..., restart_count: _Optional[int] = ..., up: _Optional[bool] = ..., exit_code: _Optional[int] = ...) -> None: ...

class RestoreStackRecreateResult(_message.Message):
    __slots__ = ("failure", "stack_key", "files_written", "files_unchanged", "files_differ", "images", "containers", "compose_exit_code", "conflicts", "unsafe_settings")
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    STACK_KEY_FIELD_NUMBER: _ClassVar[int]
    FILES_WRITTEN_FIELD_NUMBER: _ClassVar[int]
    FILES_UNCHANGED_FIELD_NUMBER: _ClassVar[int]
    FILES_DIFFER_FIELD_NUMBER: _ClassVar[int]
    IMAGES_FIELD_NUMBER: _ClassVar[int]
    CONTAINERS_FIELD_NUMBER: _ClassVar[int]
    COMPOSE_EXIT_CODE_FIELD_NUMBER: _ClassVar[int]
    CONFLICTS_FIELD_NUMBER: _ClassVar[int]
    UNSAFE_SETTINGS_FIELD_NUMBER: _ClassVar[int]
    failure: RestoreFailure
    stack_key: str
    files_written: _containers.RepeatedScalarFieldContainer[str]
    files_unchanged: _containers.RepeatedScalarFieldContainer[str]
    files_differ: _containers.RepeatedScalarFieldContainer[str]
    images: _containers.RepeatedCompositeFieldContainer[RestoreImageStatus]
    containers: _containers.RepeatedCompositeFieldContainer[RestoreContainerState]
    compose_exit_code: int
    conflicts: _containers.RepeatedScalarFieldContainer[str]
    unsafe_settings: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, failure: _Optional[_Union[RestoreFailure, str]] = ..., stack_key: _Optional[str] = ..., files_written: _Optional[_Iterable[str]] = ..., files_unchanged: _Optional[_Iterable[str]] = ..., files_differ: _Optional[_Iterable[str]] = ..., images: _Optional[_Iterable[_Union[RestoreImageStatus, _Mapping]]] = ..., containers: _Optional[_Iterable[_Union[RestoreContainerState, _Mapping]]] = ..., compose_exit_code: _Optional[int] = ..., conflicts: _Optional[_Iterable[str]] = ..., unsafe_settings: _Optional[_Iterable[str]] = ...) -> None: ...

class RestoreContainerPolicy(_message.Message):
    __slots__ = ("container", "name", "max_retries")
    CONTAINER_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    MAX_RETRIES_FIELD_NUMBER: _ClassVar[int]
    container: str
    name: str
    max_retries: int
    def __init__(self, container: _Optional[str] = ..., name: _Optional[str] = ..., max_retries: _Optional[int] = ...) -> None: ...

class RestoreRestartPolicyParams(_message.Message):
    __slots__ = ("stack_key", "action", "policies")
    STACK_KEY_FIELD_NUMBER: _ClassVar[int]
    ACTION_FIELD_NUMBER: _ClassVar[int]
    POLICIES_FIELD_NUMBER: _ClassVar[int]
    stack_key: str
    action: RestorePolicyAction
    policies: _containers.RepeatedCompositeFieldContainer[RestoreContainerPolicy]
    def __init__(self, stack_key: _Optional[str] = ..., action: _Optional[_Union[RestorePolicyAction, str]] = ..., policies: _Optional[_Iterable[_Union[RestoreContainerPolicy, _Mapping]]] = ...) -> None: ...

class RestoreRestartPolicyResult(_message.Message):
    __slots__ = ("failure", "previous", "applied", "missing", "running")
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    PREVIOUS_FIELD_NUMBER: _ClassVar[int]
    APPLIED_FIELD_NUMBER: _ClassVar[int]
    MISSING_FIELD_NUMBER: _ClassVar[int]
    RUNNING_FIELD_NUMBER: _ClassVar[int]
    failure: RestoreFailure
    previous: _containers.RepeatedCompositeFieldContainer[RestoreContainerPolicy]
    applied: _containers.RepeatedCompositeFieldContainer[RestoreContainerPolicy]
    missing: _containers.RepeatedScalarFieldContainer[str]
    running: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, failure: _Optional[_Union[RestoreFailure, str]] = ..., previous: _Optional[_Iterable[_Union[RestoreContainerPolicy, _Mapping]]] = ..., applied: _Optional[_Iterable[_Union[RestoreContainerPolicy, _Mapping]]] = ..., missing: _Optional[_Iterable[str]] = ..., running: _Optional[_Iterable[str]] = ...) -> None: ...

class StackStopParams(_message.Message):
    __slots__ = ("stack_key", "stack_id", "purpose", "set_restart_policy_no", "hold_idle_timeout_s", "timeout_s", "keep_stopped")
    STACK_KEY_FIELD_NUMBER: _ClassVar[int]
    STACK_ID_FIELD_NUMBER: _ClassVar[int]
    PURPOSE_FIELD_NUMBER: _ClassVar[int]
    SET_RESTART_POLICY_NO_FIELD_NUMBER: _ClassVar[int]
    HOLD_IDLE_TIMEOUT_S_FIELD_NUMBER: _ClassVar[int]
    TIMEOUT_S_FIELD_NUMBER: _ClassVar[int]
    KEEP_STOPPED_FIELD_NUMBER: _ClassVar[int]
    stack_key: str
    stack_id: str
    purpose: StackHoldPurpose
    set_restart_policy_no: bool
    hold_idle_timeout_s: int
    timeout_s: int
    keep_stopped: bool
    def __init__(self, stack_key: _Optional[str] = ..., stack_id: _Optional[str] = ..., purpose: _Optional[_Union[StackHoldPurpose, str]] = ..., set_restart_policy_no: _Optional[bool] = ..., hold_idle_timeout_s: _Optional[int] = ..., timeout_s: _Optional[int] = ..., keep_stopped: _Optional[bool] = ...) -> None: ...

class StackStopResult(_message.Message):
    __slots__ = ("failure", "stopped", "already_stopped", "previous_policies", "held", "containers", "stopped_at_unix_ms", "hold_operation_id")
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    STOPPED_FIELD_NUMBER: _ClassVar[int]
    ALREADY_STOPPED_FIELD_NUMBER: _ClassVar[int]
    PREVIOUS_POLICIES_FIELD_NUMBER: _ClassVar[int]
    HELD_FIELD_NUMBER: _ClassVar[int]
    CONTAINERS_FIELD_NUMBER: _ClassVar[int]
    STOPPED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    HOLD_OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    failure: StackFailure
    stopped: _containers.RepeatedScalarFieldContainer[str]
    already_stopped: _containers.RepeatedScalarFieldContainer[str]
    previous_policies: _containers.RepeatedCompositeFieldContainer[RestoreContainerPolicy]
    held: bool
    containers: _containers.RepeatedCompositeFieldContainer[RestoreContainerState]
    stopped_at_unix_ms: int
    hold_operation_id: str
    def __init__(self, failure: _Optional[_Union[StackFailure, str]] = ..., stopped: _Optional[_Iterable[str]] = ..., already_stopped: _Optional[_Iterable[str]] = ..., previous_policies: _Optional[_Iterable[_Union[RestoreContainerPolicy, _Mapping]]] = ..., held: _Optional[bool] = ..., containers: _Optional[_Iterable[_Union[RestoreContainerState, _Mapping]]] = ..., stopped_at_unix_ms: _Optional[int] = ..., hold_operation_id: _Optional[str] = ...) -> None: ...

class StackStartParams(_message.Message):
    __slots__ = ("stack_key", "mode", "hold_operation_id", "restore_restart_policy", "policies", "containers", "health_timeout_s")
    STACK_KEY_FIELD_NUMBER: _ClassVar[int]
    MODE_FIELD_NUMBER: _ClassVar[int]
    HOLD_OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    RESTORE_RESTART_POLICY_FIELD_NUMBER: _ClassVar[int]
    POLICIES_FIELD_NUMBER: _ClassVar[int]
    CONTAINERS_FIELD_NUMBER: _ClassVar[int]
    HEALTH_TIMEOUT_S_FIELD_NUMBER: _ClassVar[int]
    stack_key: str
    mode: StackStartMode
    hold_operation_id: str
    restore_restart_policy: bool
    policies: _containers.RepeatedCompositeFieldContainer[RestoreContainerPolicy]
    containers: _containers.RepeatedScalarFieldContainer[str]
    health_timeout_s: int
    def __init__(self, stack_key: _Optional[str] = ..., mode: _Optional[_Union[StackStartMode, str]] = ..., hold_operation_id: _Optional[str] = ..., restore_restart_policy: _Optional[bool] = ..., policies: _Optional[_Iterable[_Union[RestoreContainerPolicy, _Mapping]]] = ..., containers: _Optional[_Iterable[str]] = ..., health_timeout_s: _Optional[int] = ...) -> None: ...

class StackStartResult(_message.Message):
    __slots__ = ("failure", "started", "already_running", "missing", "policies_restored", "hold_released", "healthy", "containers", "healthy_at_unix_ms")
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    STARTED_FIELD_NUMBER: _ClassVar[int]
    ALREADY_RUNNING_FIELD_NUMBER: _ClassVar[int]
    MISSING_FIELD_NUMBER: _ClassVar[int]
    POLICIES_RESTORED_FIELD_NUMBER: _ClassVar[int]
    HOLD_RELEASED_FIELD_NUMBER: _ClassVar[int]
    HEALTHY_FIELD_NUMBER: _ClassVar[int]
    CONTAINERS_FIELD_NUMBER: _ClassVar[int]
    HEALTHY_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    failure: StackFailure
    started: _containers.RepeatedScalarFieldContainer[str]
    already_running: _containers.RepeatedScalarFieldContainer[str]
    missing: _containers.RepeatedScalarFieldContainer[str]
    policies_restored: bool
    hold_released: bool
    healthy: bool
    containers: _containers.RepeatedCompositeFieldContainer[RestoreContainerState]
    healthy_at_unix_ms: int
    def __init__(self, failure: _Optional[_Union[StackFailure, str]] = ..., started: _Optional[_Iterable[str]] = ..., already_running: _Optional[_Iterable[str]] = ..., missing: _Optional[_Iterable[str]] = ..., policies_restored: _Optional[bool] = ..., hold_released: _Optional[bool] = ..., healthy: _Optional[bool] = ..., containers: _Optional[_Iterable[_Union[RestoreContainerState, _Mapping]]] = ..., healthy_at_unix_ms: _Optional[int] = ...) -> None: ...

class StackHoldState(_message.Message):
    __slots__ = ("hold_operation_id", "stack_key", "purpose", "state", "released_by", "released_at_unix_ms", "healthy", "running")
    HOLD_OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    STACK_KEY_FIELD_NUMBER: _ClassVar[int]
    PURPOSE_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    RELEASED_BY_FIELD_NUMBER: _ClassVar[int]
    RELEASED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    HEALTHY_FIELD_NUMBER: _ClassVar[int]
    RUNNING_FIELD_NUMBER: _ClassVar[int]
    hold_operation_id: str
    stack_key: str
    purpose: StackHoldPurpose
    state: str
    released_by: str
    released_at_unix_ms: int
    healthy: bool
    running: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, hold_operation_id: _Optional[str] = ..., stack_key: _Optional[str] = ..., purpose: _Optional[_Union[StackHoldPurpose, str]] = ..., state: _Optional[str] = ..., released_by: _Optional[str] = ..., released_at_unix_ms: _Optional[int] = ..., healthy: _Optional[bool] = ..., running: _Optional[_Iterable[str]] = ...) -> None: ...
