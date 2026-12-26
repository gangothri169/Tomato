from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import AuthContext, create_access_token, get_current_auth, hash_password, verify_password
from app.database import get_db
from app.errors import AppError
from app.models import Restaurant, Rider, Role, User, new_id
from app.schemas import AuthResponse, LoginRequest, RegisterRequest

router = APIRouter(prefix="/api/auth", tags=["Auth"])


@router.post("/register", response_model=AuthResponse, status_code=201)
def register(payload: RegisterRequest, db: Session = Depends(get_db)) -> AuthResponse:
    existing = db.execute(select(User).where(User.email == payload.email.lower().strip())).scalar_one_or_none()
    if existing:
        raise AppError("EMAIL_EXISTS", "A user with this email already exists", status_code=409)

    user = User(
        id=new_id("usr"),
        email=payload.email.lower().strip(),
        name=payload.name.strip(),
        role=payload.role,
        password_hash=hash_password(payload.password),
    )
    db.add(user)
    db.flush()

    rider_id = None
    restaurant_id = None
    extra: dict = {}

    if payload.role == Role.RIDER.value:
        rider = Rider(
            id=new_id("rid"),
            user_id=user.id,
            name=user.name,
            capacity=payload.capacity,
            lat=payload.lat,
            lng=payload.lng,
            is_online=False,
        )
        db.add(rider)
        db.flush()
        rider_id = rider.id
        extra["rider_id"] = rider_id
    elif payload.role == Role.RESTAURANT.value:
        rest = Restaurant(
            id=new_id("rest"),
            owner_user_id=user.id,
            name=payload.restaurant_name or f"{user.name} Kitchen",
            lat=payload.lat if payload.lat is not None else 12.9716,
            lng=payload.lng if payload.lng is not None else 77.5946,
        )
        db.add(rest)
        db.flush()
        restaurant_id = rest.id
        extra["restaurant_id"] = restaurant_id

    db.commit()
    token = create_access_token(user.id, user.role, extra=extra)
    return AuthResponse(
        token=token,
        user_id=user.id,
        role=user.role,
        name=user.name,
        email=user.email,
        rider_id=rider_id,
        restaurant_id=restaurant_id,
    )


@router.post("/login", response_model=AuthResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)) -> AuthResponse:
    user = db.execute(select(User).where(User.email == payload.email.lower().strip())).scalar_one_or_none()
    if not user or not verify_password(payload.password, user.password_hash):
        raise AppError("INVALID_CREDENTIALS", "Invalid email or password", status_code=401)

    extra: dict = {}
    rider_id = None
    restaurant_id = None
    if user.role == Role.RIDER.value:
        rider = db.execute(select(Rider).where(Rider.user_id == user.id)).scalar_one_or_none()
        if rider:
            rider_id = rider.id
            extra["rider_id"] = rider_id
    elif user.role == Role.RESTAURANT.value:
        rest = db.execute(select(Restaurant).where(Restaurant.owner_user_id == user.id)).scalar_one_or_none()
        if rest:
            restaurant_id = rest.id
            extra["restaurant_id"] = restaurant_id

    token = create_access_token(user.id, user.role, extra=extra)
    return AuthResponse(
        token=token,
        user_id=user.id,
        role=user.role,
        name=user.name,
        email=user.email,
        rider_id=rider_id,
        restaurant_id=restaurant_id,
    )


@router.get("/me")
def me(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)) -> dict:
    user = db.get(User, auth.user_id)
    return {
        "user_id": auth.user_id,
        "role": auth.role,
        "name": user.name if user else None,
        "email": user.email if user else None,
        "rider_id": auth.rider_id,
        "restaurant_id": auth.restaurant_id,
    }
