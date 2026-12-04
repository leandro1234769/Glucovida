from datetime import datetime, timezone
from decimal import Decimal
from re import fullmatch
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BeforeValidator, BaseModel, ConfigDict, Field, StrictBool
from pydantic import model_validator

GlucoseUnit = Literal["mg/dL", "mmol/L"]
GlucoseContext = Literal["fasting", "before_meal", "after_meal", "other"]
_RANGES = {
    "mg/dL": (Decimal("20"), Decimal("600")),
    "mmol/L": (Decimal("1.1"), Decimal("33.3")),
}


def require_timestamp(value):
    if not isinstance(value, str) or not fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})",
        value,
    ):
        raise ValueError("Measurement date requires a time and UTC offset")
    return value

def normalize_timestamp(value: datetime) -> datetime:
    try:
        return value.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError("Measurement timestamp is outside the supported range") from None

MeasurementTimestamp = Annotated[
    AwareDatetime, BeforeValidator(require_timestamp), AfterValidator(normalize_timestamp),
]


def require_numeric(value):
    if type(value) not in (int, float, Decimal):
        raise ValueError("Glucose value must be numeric")
    return value


def normalize_notes(value: str) -> str | None:
    if "\x00" in value:
        raise ValueError("Notes cannot contain null characters")
    return value.strip() or None


GlucoseValue = Annotated[
    Decimal, Field(allow_inf_nan=False, decimal_places=2), BeforeValidator(require_numeric),
]
GlucoseNotes = Annotated[str, Field(max_length=500), AfterValidator(normalize_notes)]


class GlucoseMeasurementFields(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    value: GlucoseValue
    unit: GlucoseUnit
    measured_at: MeasurementTimestamp
    context: GlucoseContext | None = None
    notes: GlucoseNotes | None = None

    @model_validator(mode="after")
    def require_supported_range(self):
        minimum, maximum = _RANGES[self.unit]
        if not minimum <= self.value <= maximum:
            raise ValueError("Glucose value is outside the supported range for the unit")
        return self


class GlucoseMeasurementInput(GlucoseMeasurementFields):
    confirm_duplicate: StrictBool = False


class GlucoseMeasurementUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    expected_version: Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]
    value: GlucoseValue | None = None
    unit: GlucoseUnit | None = None
    measured_at: MeasurementTimestamp | None = None
    context: GlucoseContext | None = None
    notes: GlucoseNotes | None = None

    @model_validator(mode="after")
    def require_editable_fields(self):
        fields = self.model_fields_set - {"expected_version"}
        if not fields or any(getattr(self, name) is None for name in fields & {"value", "unit", "measured_at"}):
            raise ValueError("Provide editable fields; value, unit and timestamp cannot be null")
        return self


class GlucoseMeasurementSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    value: Decimal
    unit: GlucoseUnit
    measured_at: Annotated[AwareDatetime, AfterValidator(normalize_timestamp)]
    context: GlucoseContext | None


class GlucoseMeasurementResponse(GlucoseMeasurementSummary):
    notes: str | None
    created_at: Annotated[AwareDatetime, AfterValidator(normalize_timestamp)]
    updated_at: Annotated[AwareDatetime, AfterValidator(normalize_timestamp)] | None
    version: int


class GlucosePeriodQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    from_at: MeasurementTimestamp | None = None
    to_at: MeasurementTimestamp | None = None
    context: GlucoseContext | None = None

    @model_validator(mode="after")
    def validate_interval(self):
        if self.from_at is not None and self.to_at is not None and self.from_at > self.to_at:
            raise ValueError("from_at must be before or equal to to_at")
        return self


class GlucoseHistoryQuery(GlucosePeriodQuery):
    order: Literal["asc", "desc"] = "desc"
    limit: Annotated[int, Field(ge=1, le=100)] = 25
    offset: Annotated[int, Field(ge=0, le=2_147_483_647)] = 0


class GlucoseHistoryResponse(BaseModel):
    items: list[GlucoseMeasurementSummary]
    next_offset: int | None


class GlucoseMeasurementDelete(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    confirm: StrictBool
    expected_version: Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]

    @model_validator(mode="after")
    def require_confirmation(self):
        if not self.confirm:
            raise ValueError("Explicit confirmation is required")
        return self


class GlucoseDisplayQuery(GlucosePeriodQuery):
    unit: GlucoseUnit = "mg/dL"

    @model_validator(mode="after")
    def require_complete_interval(self):
        if (self.from_at is None) != (self.to_at is None):
            raise ValueError("Provide both interval boundaries")
        return self


class GlucoseStatisticsResponse(BaseModel):
    from_at: Annotated[AwareDatetime, AfterValidator(normalize_timestamp)]
    to_at: Annotated[AwareDatetime, AfterValidator(normalize_timestamp)]
    context: GlucoseContext | None
    unit: GlucoseUnit
    count: int
    average: Decimal | None
    minimum: Decimal | None
    maximum: Decimal | None


class GlucoseEvolutionQuery(GlucoseDisplayQuery):
    days: Literal["7", "30", "90"] | None = None
    limit: Annotated[int, Field(ge=1, le=500)] = 200
    offset: Annotated[int, Field(ge=0, le=2_147_483_647)] = 0

    @model_validator(mode="after")
    def require_single_period(self):
        if self.days is not None and self.from_at is not None:
            raise ValueError("Provide a preset or an explicit interval")
        return self


class GlucoseEvolutionResponse(BaseModel):
    from_at: Annotated[AwareDatetime, AfterValidator(normalize_timestamp)]
    to_at: Annotated[AwareDatetime, AfterValidator(normalize_timestamp)]
    unit: GlucoseUnit
    context: GlucoseContext | None
    points: list[GlucoseMeasurementSummary]
    next_offset: int | None
