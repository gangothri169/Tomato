from typing import Any
from pydantic import BaseModel, ConfigDict, Field, field_validator


class LatLng(BaseModel):
    lat: float = Field(..., ge=-90.0, le=90.0)
    lng: float = Field(..., ge=-180.0, le=180.0)


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=6, max_length=128)
    name: str = Field(..., min_length=1, max_length=255)
    role: str = Field(..., description="customer | restaurant | rider | admin")
    # Optional role-specific fields
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    capacity: int = Field(default=2, ge=1, le=10)
    restaurant_name: str | None = None

    @field_validator("role")
    @classmethod
    def validate_role(cls, v: str) -> str:
        allowed = {"customer", "restaurant", "rider", "admin"}
        lv = v.lower().strip()
        if lv not in allowed:
            raise ValueError(f"role must be one of {sorted(allowed)}")
        return lv


class LoginRequest(BaseModel):
    email: str
    password: str


class AuthResponse(BaseModel):
    token: str
    user_id: str
    role: str
    name: str
    email: str
    rider_id: str | None = None
    restaurant_id: str | None = None


class OrderItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = "Item"
    quantity: int = Field(default=1, ge=1)
    price: float = Field(default=0.0, ge=0.0)


class CreateOrderRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    restaurant_id: str | None = None
    items: list[dict[str, Any]] = Field(default_factory=list)
    total: float | None = Field(default=None, ge=0.0)
    amount: float | None = Field(default=None, ge=0.0)
    currency: str = "INR"
    pickup: LatLng | None = None
    dropoff: LatLng | None = None
    delivery_location: LatLng | None = None
    delivery_lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    delivery_lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    pickup_lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    pickup_lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    estimated_prep_minutes: int | None = Field(default=None, ge=1, le=180)


class UpdateOrderStatusRequest(BaseModel):
    status: str = Field(..., description="ACCEPTED | READY | PICKED_UP | DELIVERED | CANCELLED")
    reason: str | None = Field(default=None, max_length=500)

    @field_validator("status")
    @classmethod
    def normalize_status(cls, v: str) -> str:
        allowed = {"PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"}
        uv = v.upper().strip()
        if uv not in allowed:
            raise ValueError(f"status must be one of {sorted(allowed)}")
        return uv


class RiderLocationRequest(BaseModel):
    lat: float = Field(..., ge=-90.0, le=90.0)
    lng: float = Field(..., ge=-180.0, le=180.0)
    heading: float | None = Field(default=None, ge=0.0, le=360.0)
    speed_mps: float | None = Field(default=None, ge=0.0, le=60.0)


class EvalActorsRequest(BaseModel):
    riders: int = Field(default=1, ge=0, le=500)
    restaurants: int = Field(default=1, ge=0, le=200)
    customers: int = Field(default=1, ge=0, le=500)
    near: LatLng = Field(default_factory=lambda: LatLng(lat=12.9716, lng=77.5946))
    rider_capacity: int = Field(default=2, ge=1, le=10)


class SupportAskRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=1000)
    order_id: str | None = None
