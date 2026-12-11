from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from app.models.tours import TourPricing

from app.config import settings
from app.database import get_db
from app.services.cms import list_tours, get_tour, _tour
from app.services.tours import (
    get_overview,
    list_itineraries,
    list_inclusions,
    list_exclusions,
    list_highlights,
    list_similar_tours,
    list_gallery,
    list_activities,
    list_calendar,
    list_pricing,
)

router = APIRouter(prefix="/client", tags=["Client"])


def _ensure_published(db: Session, tour_id: int) -> None:
    """Sub-resource endpoints below only exist to be called for a tour that's
    already publicly visible - mirrors the check public_tour_detail does
    inline, so draft/pending-approval/rejected tour content (itineraries,
    gallery, pricing, ...) can't be pulled by guessing a tour_id."""
    tour = get_tour(db, tour_id)
    if tour.status != "published":
        raise HTTPException(status_code=404, detail="Tour not found")


@router.get("/config")
def client_config():
    return {
        "status": "success",
        "message": "Client configuration loaded",
        "data": {
            "api_base_url": settings.API_BASE_URL,
            "api_prefix": "/api",
            "auth": {
                "type": "bearer",
                "header": "Authorization",
                "format": "Bearer <access_token>",
            },
            "clients": {
                "web": {
                    "reset_password_url": f"{settings.FRONTEND_URL}/reset-password",
                },
                "mobile": {
                    "reset_password_url": settings.MOBILE_DEEP_LINK_URL,
                },
            },
            "uploads": {
                "profile_image": {
                    "max_size_mb": 2,
                    "mime_types": ["image/png", "image/jpeg", "image/webp", "image/avif"],
                }
            },
            "headers": {
                "client_type": "X-Client-Type",
                "client_version": "X-Client-Version",
                "device_id": "X-Device-Id",
            },
        },
    }

@router.get("/tours")
def public_tours(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=10, ge=1, le=100),
    search: str = Query(default=""),
    country_id: str = Query(default=""),
    city_id: str = Query(default=""),
    category_id: str = Query(default=""),
    db: Session = Depends(get_db)
):
    result = list_tours(db, page, limit, search, country_id, city_id, category_id, status="published")
    return {
        "status": "success",
        **result,
        "items": [_public_tour_data(item) for item in result["items"]],
    }

# Public endpoints reuse the operations serializer for consistent tour data.
# Keep staff audit metadata (and the identities behind it) in the authenticated
# admin/supplier APIs only.
_CLIENT_INTERNAL_FIELDS = (
    "commission_percentage",
    "created_by",
    "updated_by",
    "created_at",
    "updated_at",
)


def _public_tour_data(data: dict) -> dict:
    return {key: value for key, value in data.items() if key not in _CLIENT_INTERNAL_FIELDS}


@router.get("/tours/{tour_id}")
def public_tour_detail(tour_id: int, db: Session = Depends(get_db)):
    tour = get_tour(db, tour_id)
    if tour.status != "published":
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Tour not found")
    # _tour() is the admin CMS serializer and includes internal fields
    # (commission rate and audit metadata) that must not reach an unauthenticated
    # caller -- strip them here rather than changing the shared serializer.
    data = _public_tour_data(_tour(tour))
    return {"status": "success", "data": data}

@router.get("/tours/{tour_id}/overview")
def public_tour_overview(tour_id: int, db: Session = Depends(get_db)):
    _ensure_published(db, tour_id)
    return {"status": "success", "data": get_overview(db, tour_id)}

@router.get("/tours/{tour_id}/itineraries")
def public_tour_itineraries(tour_id: int, db: Session = Depends(get_db)):
    _ensure_published(db, tour_id)
    return {"status": "success", "data": list_itineraries(db, tour_id, active_only=True)}

@router.get("/tours/{tour_id}/inclusions")
def public_tour_inclusions(tour_id: int, db: Session = Depends(get_db)):
    _ensure_published(db, tour_id)
    return {"status": "success", "data": list_inclusions(db, tour_id)}

@router.get("/tours/{tour_id}/exclusions")
def public_tour_exclusions(tour_id: int, db: Session = Depends(get_db)):
    _ensure_published(db, tour_id)
    return {"status": "success", "data": list_exclusions(db, tour_id)}

@router.get("/tours/{tour_id}/highlights")
def public_tour_highlights(tour_id: int, db: Session = Depends(get_db)):
    _ensure_published(db, tour_id)
    return {"status": "success", "data": list_highlights(db, tour_id)}

@router.get("/tours/{tour_id}/similar-tours")
def public_tour_similar_tours(tour_id: int, db: Session = Depends(get_db)):
    _ensure_published(db, tour_id)
    return {"status": "success", "data": list_similar_tours(db, tour_id)}

@router.get("/tours/{tour_id}/gallery")
def public_tour_gallery(tour_id: int, db: Session = Depends(get_db)):
    _ensure_published(db, tour_id)
    return {"status": "success", "data": list_gallery(db, tour_id)}

@router.get("/tours/{tour_id}/optional-activities")
def public_tour_activities(tour_id: int, db: Session = Depends(get_db)):
    _ensure_published(db, tour_id)
    return {"status": "success", "data": list_activities(db, tour_id)}

@router.get("/tours/{tour_id}/calendar")
def public_tour_calendar(tour_id: int, db: Session = Depends(get_db)):
    _ensure_published(db, tour_id)
    return {"status": "success", "data": list_calendar(db, tour_id)}

@router.get("/tours/{tour_id}/pricing")
def public_tour_pricing(tour_id: int, db: Session = Depends(get_db)):
    _ensure_published(db, tour_id)
    # Return the storefront (admin-marked-up) price -- the same price
    # bookings.py._price_booking actually charges at checkout (see
    # public.py's slab selection) -- never the supplier's raw net cost in
    # adult_price/child_price, which would leak margin and quote the wrong
    # price to an unauthenticated caller.
    rows = list_pricing(db, tour_id)
    slabs = {
        row.id: row
        for row in db.query(TourPricing).filter(TourPricing.tour_id == tour_id).all()
    }
    from app.services.markup import storefront_price
    safe_rows = [
        {
            "id": row.get("id"),
            "tour_id": row.get("tour_id"),
            "passenger_from": row.get("passenger_from"),
            "passenger_to": row.get("passenger_to"),
            # Recalculate from the supplier base using the shared markup
            # resolver. Persisted storefront fields can be stale after a
            # settings change; booking quotes use this same calculation.
            "adult_price": float(storefront_price(db, slabs[row["id"]], slabs[row["id"]].adult_price)) if row.get("id") in slabs else row.get("adult_price"),
            "child_price": float(storefront_price(db, slabs[row["id"]], slabs[row["id"]].child_price)) if row.get("id") in slabs else row.get("child_price"),
            "currency": row.get("currency"),
            "status": row.get("status"),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        }
        for row in rows
    ]
    return {"status": "success", "data": safe_rows}
