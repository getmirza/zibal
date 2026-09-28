from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field


class PaymentInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    amount: int = Field(gt=0)
    callback_url: AnyHttpUrl
    description: str = Field(default="Mirza", max_length=500)
    phone: str | None = None
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=255)
