from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, model_validator


class StrictModel(BaseModel):
    # Enum values arrive from json.loads as strings. Field-level strict types retain
    # strictness for all scalar data while allowing Pydantic to parse those enums.
    model_config = ConfigDict(extra="forbid")


class EventStatus(str, Enum):
    fact_in_corpus = "fact_in_corpus"
    reported = "reported"


class SourcePosition(str, Enum):
    fact = "fact"
    reported = "reported"
    claim = "claim"
    opinion = "opinion"
    inference = "inference"


class Confidence(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"


class EntityType(str, Enum):
    person = "person"
    organization = "organization"
    location = "location"
    state = "state"
    diplomatic_mission = "diplomatic_mission"
    government_body = "government_body"
    media = "media"
    military_unit = "military_unit"
    other = "other"


class MentionStatus(str, Enum):
    explicit = "explicit"
    normalized = "normalized"
    inferred = "inferred"
    unknown = "unknown"


class RelationSource(str, Enum):
    explicit = "explicit"
    normalized = "normalized"
    inferred = "inferred"


class RelationType(str, Enum):
    represents = "represents"
    member_of = "member_of"
    works_for = "works_for"
    belongs_to = "belongs_to"
    located_in = "located_in"
    part_of = "part_of"
    affiliated_with = "affiliated_with"
    reports_to = "reports_to"
    owns = "owns"
    operates = "operates"
    associated_with = "associated_with"
    other = "other"


class ContradictionType(str, Enum):
    direct = "direct"
    partial = "partial"
    contextual = "contextual"


class Entity(StrictModel):
    name: StrictStr = Field(min_length=1)
    # Defaults preserve previously stored {"name": "..."} JSON records.
    entity_type: EntityType = EntityType.other
    mention_status: MentionStatus = MentionStatus.unknown
    confidence: Confidence = Confidence.medium


class EntityRelation(StrictModel):
    from_entity: StrictStr = Field(alias="from", min_length=1)
    to: StrictStr = Field(min_length=1)
    relation: RelationType
    source: RelationSource
    confidence: Confidence

    model_config = ConfigDict(extra="forbid", populate_by_name=True, serialize_by_alias=True)


class Event(StrictModel):
    text: StrictStr = Field(min_length=1)
    status: EventStatus


class Claim(StrictModel):
    text: StrictStr = Field(min_length=1)
    source_position: SourcePosition
    confidence: Confidence


class Contradiction(StrictModel):
    text: StrictStr = Field(min_length=1)
    type: ContradictionType = ContradictionType.contextual


class Entities(StrictModel):
    persons: list[Entity] = Field(default_factory=list)
    organizations: list[Entity] = Field(default_factory=list)
    locations: list[Entity] = Field(default_factory=list)
    other: list[Entity] = Field(default_factory=list)


class AnalysisResult(StrictModel):
    importance: StrictInt = Field(ge=1, le=5)
    events: list[Event] = Field(default_factory=list)
    claims: list[Claim] = Field(default_factory=list)
    contradictions: list[Contradiction] = Field(default_factory=list)
    entities: Entities
    entity_relations: list[EntityRelation] = Field(default_factory=list)
    needs_verification: StrictBool

    @model_validator(mode="after")
    def relation_endpoints_are_declared_entities(self) -> "AnalysisResult":
        entity_names = {
            entity.name
            for group in (self.entities.persons, self.entities.organizations, self.entities.locations, self.entities.other)
            for entity in group
        }
        missing = {
            endpoint
            for relation in self.entity_relations
            for endpoint in (relation.from_entity, relation.to)
            if endpoint not in entity_names
        }
        if missing:
            raise ValueError(f"Связи ссылаются на отсутствующие сущности: {', '.join(sorted(missing))}")
        return self


class DuplicateGroup(StrictModel):
    duplicate_group: StrictStr = Field(min_length=1)
    source_count: StrictInt = Field(ge=1)
    source_post_ids: list[StrictStr] = Field(min_length=1)
    source_channels: list[StrictStr] = Field(min_length=1)
    source_urls: list[StrictStr] = Field(default_factory=list)


class DigestEvent(StrictModel):
    text: StrictStr = Field(min_length=1)
    status: EventStatus
    source_post_ids: list[StrictStr] = Field(default_factory=list)
    source_count: StrictInt = Field(ge=1)


class DigestClaim(StrictModel):
    text: StrictStr = Field(min_length=1)
    source_position: SourcePosition
    confidence: Confidence
    source_post_ids: list[StrictStr] = Field(default_factory=list)
    source_count: StrictInt = Field(ge=1)


class DigestContradiction(StrictModel):
    text: StrictStr = Field(min_length=1)
    type: ContradictionType = ContradictionType.contextual
    source_post_ids: list[StrictStr] = Field(default_factory=list)


class DailySynthesisResult(StrictModel):
    date: StrictStr = Field(min_length=10)
    key_events: list[DigestEvent] = Field(default_factory=list)
    claims: list[DigestClaim] = Field(default_factory=list)
    contradictions: list[DigestContradiction] = Field(default_factory=list)
    themes: list[StrictStr] = Field(default_factory=list)
    needs_verification: list[StrictStr] = Field(default_factory=list)
    duplicate_groups: list[DuplicateGroup] = Field(default_factory=list)
    entities: Entities
