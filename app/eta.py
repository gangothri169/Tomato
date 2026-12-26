import math


EARTH_RADIUS_KM = 6371.0088


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance between two GPS coordinates in kilometers."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)

    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return EARTH_RADIUS_KM * c


def bearing_degrees(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Forward azimuth bearing in degrees [0, 360)."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dlambda = math.radians(lng2 - lng1)
    y = math.sin(dlambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlambda)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def angular_difference(b1: float, b2: float) -> float:
    """Smallest angular difference between two bearings in degrees [0, 180]."""
    diff = abs(b1 - b2) % 360.0
    return 360.0 - diff if diff > 180.0 else diff


def estimate_eta_seconds(
    status: str,
    pickup_lat: float,
    pickup_lng: float,
    dropoff_lat: float,
    dropoff_lng: float,
    rider_lat: float | None = None,
    rider_lng: float | None = None,
    speed_mps: float | None = None,
    default_speed_kmh: float = 24.0,
    prep_minutes_remaining: int = 0,
) -> tuple[int, float]:
    """
    Compute realistic ETA in seconds and remaining route distance in km.
    Uses live rider speed (clamped to realistic urban range) when available.
    """
    if status == "DELIVERED":
        return 0, 0.0
    if status == "CANCELLED":
        return 0, 0.0

    # Clamp speed between 10 km/h and 45 km/h for city traffic realism
    if speed_mps is not None and speed_mps > 1.0:
        speed_kmh = max(10.0, min(45.0, speed_mps * 3.6))
    else:
        speed_kmh = default_speed_kmh

    # Urban road factor (~1.25x straight-line Haversine)
    road_factor = 1.25
    pickup_to_dropoff = haversine_km(pickup_lat, pickup_lng, dropoff_lat, dropoff_lng) * road_factor

    if status == "PICKED_UP":
        if rider_lat is not None and rider_lng is not None:
            rem_km = haversine_km(rider_lat, rider_lng, dropoff_lat, dropoff_lng) * road_factor
        else:
            rem_km = pickup_to_dropoff
        travel_sec = int(round((rem_km / speed_kmh) * 3600))
        return max(30, travel_sec), round(rem_km, 3)

    if rider_lat is not None and rider_lng is not None:
        to_pickup = haversine_km(rider_lat, rider_lng, pickup_lat, pickup_lng) * road_factor
        rem_km = to_pickup + pickup_to_dropoff
        travel_sec = int(round((rem_km / speed_kmh) * 3600))
        buffer_sec = 90  # handover buffer at restaurant
        return max(60, travel_sec + buffer_sec + max(0, prep_minutes_remaining * 60)), round(rem_km, 3)

    # No rider assigned yet: prep + estimated delivery travel + dispatch buffer
    travel_sec = int(round((pickup_to_dropoff / speed_kmh) * 3600))
    dispatch_buf = 180 if status in {"PLACED", "ACCEPTED"} else 120
    total_sec = travel_sec + dispatch_buf + max(0, prep_minutes_remaining * 60)
    return max(60, total_sec), round(pickup_to_dropoff, 3)


def are_orders_batchable(
    pickup1: tuple[float, float],
    dropoff1: tuple[float, float],
    pickup2: tuple[float, float],
    dropoff2: tuple[float, float],
    max_pickup_km: float = 1.5,
    max_dropoff_km: float = 2.5,
    max_bearing_diff: float = 65.0,
) -> bool:
    """
    Bonus: check if two READY orders share a route corridor and can be batched
    onto one rider with capacity >= 2 without large detours.
    """
    pickup_dist = haversine_km(pickup1[0], pickup1[1], pickup2[0], pickup2[1])
    if pickup_dist > max_pickup_km:
        return False

    dropoff_dist = haversine_km(dropoff1[0], dropoff1[1], dropoff2[0], dropoff2[1])
    if dropoff_dist <= max_dropoff_km:
        return True

    # Also allow batching if both dropoffs lie in roughly the same direction from pickup
    b1 = bearing_degrees(pickup1[0], pickup1[1], dropoff1[0], dropoff1[1])
    b2 = bearing_degrees(pickup2[0], pickup2[1], dropoff2[0], dropoff2[1])
    return angular_difference(b1, b2) <= max_bearing_diff and dropoff_dist <= max_dropoff_km * 1.6
