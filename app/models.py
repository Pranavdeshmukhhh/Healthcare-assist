"""Pydantic request and response schemas with strict boundary validation."""
from pydantic import BaseModel, Field, field_validator

PATIENT_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
RX_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"


def _validate_drug_list(items: list[str]) -> list[str]:
    if len(items) > 50:
        raise ValueError("Maximum 50 items allowed")
    cleaned: list[str] = []
    for raw in items:
        s = raw.strip()
        if not s:
            continue
        if len(s) > 100:
            raise ValueError("Each item must be 100 characters or fewer")
        cleaned.append(s)
    return cleaned


class VisitRequest(BaseModel):
    patient_id: str = Field(..., min_length=1, max_length=64, pattern=PATIENT_ID_PATTERN)
    symptoms: str = Field(..., min_length=1, max_length=1000)
    notes: str | None = Field(default="", max_length=2000)
    use_memory: bool = True                # toggle memory for with/without demo
    patient_allergies: list[str] = Field(default_factory=list)
    current_meds: list[str] = Field(default_factory=list)

    @field_validator("patient_allergies", "current_meds")
    @classmethod
    def _check_lists(cls, v: list[str]) -> list[str]:
        return _validate_drug_list(v)


class DispenseRequest(BaseModel):
    prescription_id: str = Field(..., min_length=1, max_length=64, pattern=RX_ID_PATTERN)


class SubmitRequest(BaseModel):
    prescription_id: str = Field(..., min_length=1, max_length=64, pattern=RX_ID_PATTERN)
    expected_version: int | None = Field(default=None, ge=1)


class PrescriptionItemInput(BaseModel):
    medicine_name: str = Field(..., min_length=1, max_length=160)
    dosage: str = Field(default="As directed", max_length=255)


class ApproveRequest(BaseModel):
    prescription_id: str = Field(..., min_length=1, max_length=64, pattern=RX_ID_PATTERN)
    medicine_name: str | None = Field(default=None, max_length=120)
    dosage: str | None = Field(default=None, max_length=200)
    items: list[PrescriptionItemInput] | None = Field(default=None, max_length=20)
    override_reason: str | None = Field(default=None, max_length=500)
    acknowledge_major: bool = False
    expected_version: int | None = Field(default=None, ge=1)
    patient_allergies: list[str] = Field(default_factory=list)
    current_meds: list[str] = Field(default_factory=list)

    @field_validator("patient_allergies", "current_meds")
    @classmethod
    def _check_lists(cls, v: list[str]) -> list[str]:
        return _validate_drug_list(v)


class RejectRequest(BaseModel):
    prescription_id: str = Field(..., min_length=1, max_length=64, pattern=RX_ID_PATTERN)
    expected_version: int | None = Field(default=None, ge=1)


class CancelRequest(BaseModel):
    prescription_id: str = Field(..., min_length=1, max_length=64, pattern=RX_ID_PATTERN)
    expected_version: int | None = Field(default=None, ge=1)


class MedicineQuery(BaseModel):
    medicine_name: str = Field(..., min_length=1, max_length=120)
