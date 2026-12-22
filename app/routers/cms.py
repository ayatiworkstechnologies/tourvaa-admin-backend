from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.cms import City, Country, Currency, State, Tour, TourCategory, TourSubcategory
from app.schemas.cms import CategoryPayload, CityPayload, CountryPayload, CurrencyPayload, StatePayload, StatusUpdate, SubcategoryPayload, TourCommissionUpdate, TourPayload
from app.services.cms import _category, _city, _country, _currency, _state, _subcategory, _tour, delete_tour, get_tour, is_tour_publish_ready, list_categories, list_cities, list_countries, list_currencies, list_states, list_subcategories, list_tours, save_category, save_city, save_country, save_currency, save_state, save_subcategory, save_tour, update_status, update_tour_commission
from app.services.cms import delete_tour_taxonomy
from app.services.tour_import_export import build_import_template_workbook, build_tour_detail_workbook, import_tours, parse_tour_import_rows
from app.auth.permissions import get_current_user, require_any_permission
from app.utils.pagination import pagination_params
from app.models.users import User

_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_TOUR_AUDIT_FIELDS = {"created_at", "updated_at"}


def _tour_for_actor(data: dict, actor: User) -> dict:
    """Expose lifecycle dates only to Tourvaa administrators."""
    role_slugs = {
        role.role.slug.lower()
        for role in (actor.user_roles or [])
        if role.role and role.role.slug
    }
    if actor.role and actor.role.slug:
        role_slugs.add(actor.role.slug.lower())
    is_admin = (
        str(getattr(actor, "user_type", "") or "").lower() == "admin"
        or bool({"admin", "super-admin"} & role_slugs)
    )
    return data if is_admin else {key: value for key, value in data.items() if key not in _TOUR_AUDIT_FIELDS}


def _get_actor_supplier_id(db: Session, user: User) -> int | None:
    """Returns the Supplier.id for the given user, or None if user is not a supplier."""
    role_slug = (user.role.slug if user.role else "") or ""
    user_type = str(getattr(user, "user_type", "") or "").lower()
    if "supplier" not in role_slug.lower() and user_type != "supplier":
        return None
    from app.models.suppliers import Supplier
    supplier = db.query(Supplier).filter(Supplier.user_id == user.id).first()
    return supplier.id if supplier else None


def _require_approved_supplier(db: Session, supplier_id: int) -> None:
    """Pending/more-information-required suppliers may not create or manage tours."""
    from app.models.suppliers import Supplier
    supplier = db.query(Supplier).filter(Supplier.id == supplier_id).first()
    if not supplier or (supplier.approval_status or "").upper() != "APPROVED":
        raise HTTPException(status_code=403, detail="Your supplier account is pending admin approval. Tour management is unavailable until approved.")

router = APIRouter(tags=["CMS"])


@router.get("/countries")
def countries(params: dict = Depends(pagination_params), db: Session = Depends(get_db)):
    return {"status": "success", **list_countries(db, params["page"], params["limit"], params["search"])}


@router.post("/countries")
def add_country(data: CountryPayload, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("countries.create"))):
    return {"status": "success", "data": save_country(db, data, current_user, request)}


@router.patch("/countries/bulk-disable")
def bulk_disable_countries(request: Request, search: str = Query(default="", max_length=120), db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("countries.disable", "countries.edit"))):
    from sqlalchemy import or_
    from app.services.audit import log_audit

    query = db.query(Country).filter(Country.status == "active")
    if search.strip():
        pattern = f"%{search.strip()}%"
        query = query.filter(or_(Country.country_name.ilike(pattern), Country.country_code.ilike(pattern)))
    countries = query.all()
    for country in countries:
        old = _country(country)
        country.status = "inactive"
        log_audit(db, actor=current_user, action="update_country_status", entity_type="country", entity_id=country.id, old_values=old, new_values=_country(country), request=request)
    db.commit()
    return {"status": "success", "updated": len(countries)}


@router.get("/countries/{country_id}")
def country_detail(country_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    from app.utils.operations import get_or_404
    return {"status": "success", "data": _country(get_or_404(db, Country, country_id, "Country"))}


@router.put("/countries/{country_id}")
def edit_country(country_id: int, data: CountryPayload, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("countries.edit"))):
    return {"status": "success", "data": save_country(db, data, current_user, request, country_id)}


@router.patch("/countries/{country_id}/status")
def country_status(country_id: int, data: StatusUpdate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("countries.disable", "countries.edit"))):
    return {"status": "success", "data": update_status(db, Country, _country, country_id, data, current_user, "country", request)}


@router.get("/currencies")
def currencies(params: dict = Depends(pagination_params), db: Session = Depends(get_db)):
    return {"status": "success", **list_currencies(db, params["page"], params["limit"], params["search"])}


@router.post("/currencies")
def add_currency(data: CurrencyPayload, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("currencies.create"))):
    return {"status": "success", "data": save_currency(db, data, current_user, request)}


@router.get("/currencies/{currency_id}")
def currency_detail(currency_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    from app.utils.operations import get_or_404
    return {"status": "success", "data": _currency(get_or_404(db, Currency, currency_id, "Currency"))}


@router.put("/currencies/{currency_id}")
def edit_currency(currency_id: int, data: CurrencyPayload, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("currencies.edit"))):
    return {"status": "success", "data": save_currency(db, data, current_user, request, currency_id)}


@router.patch("/currencies/{currency_id}/status")
def currency_status(currency_id: int, data: StatusUpdate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("currencies.disable", "currencies.edit"))):
    return {"status": "success", "data": update_status(db, Currency, _currency, currency_id, data, current_user, "currency", request)}


@router.get("/states")
def states(params: dict = Depends(pagination_params), country_id: str = Query(default=""), db: Session = Depends(get_db)):
    return {"status": "success", **list_states(db, params["page"], params["limit"], params["search"], country_id)}


@router.post("/states")
def add_state(data: StatePayload, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("countries.create"))):
    return {"status": "success", "data": save_state(db, data, current_user, request)}


@router.get("/states/{state_id}")
def state_detail(state_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    from app.utils.operations import get_or_404
    return {"status": "success", "data": _state(get_or_404(db, State, state_id, "State"))}


@router.put("/states/{state_id}")
def edit_state(state_id: int, data: StatePayload, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("countries.edit"))):
    return {"status": "success", "data": save_state(db, data, current_user, request, state_id)}


@router.patch("/states/{state_id}/status")
def state_status(state_id: int, data: StatusUpdate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("countries.edit"))):
    return {"status": "success", "data": update_status(db, State, _state, state_id, data, current_user, "state", request)}


@router.get("/cities")
def cities(params: dict = Depends(pagination_params), country_id: str = Query(default=""), state_id: str = Query(default=""), db: Session = Depends(get_db)):
    return {"status": "success", **list_cities(db, params["page"], params["limit"], params["search"], country_id, state_id)}


@router.post("/cities")
def add_city(data: CityPayload, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("cities.create"))):
    return {"status": "success", "data": save_city(db, data, current_user, request)}


@router.get("/cities/{city_id}")
def city_detail(city_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    from app.utils.operations import get_or_404
    return {"status": "success", "data": _city(get_or_404(db, City, city_id, "City"))}


@router.put("/cities/{city_id}")
def edit_city(city_id: int, data: CityPayload, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("cities.edit"))):
    return {"status": "success", "data": save_city(db, data, current_user, request, city_id)}


@router.patch("/cities/{city_id}/status")
def city_status(city_id: int, data: StatusUpdate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("cities.disable", "cities.edit"))):
    return {"status": "success", "data": update_status(db, City, _city, city_id, data, current_user, "city", request)}


@router.get("/tour-categories")
def categories(params: dict = Depends(pagination_params), db: Session = Depends(get_db), _=Depends(require_any_permission("categories.view"))):
    return {"status": "success", **list_categories(db, params["page"], params["limit"], params["search"])}


@router.post("/tour-categories")
def add_category(data: CategoryPayload, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("categories.create"))):
    return {"status": "success", "data": save_category(db, data, current_user, request)}


@router.get("/tour-categories/{category_id}")
def category_detail(category_id: int, db: Session = Depends(get_db), _=Depends(require_any_permission("categories.view"))):
    from app.utils.operations import get_or_404
    return {"status": "success", "data": _category(get_or_404(db, TourCategory, category_id, "Category"))}


@router.put("/tour-categories/{category_id}")
def edit_category(category_id: int, data: CategoryPayload, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("categories.edit"))):
    return {"status": "success", "data": save_category(db, data, current_user, request, category_id)}


@router.patch("/tour-categories/{category_id}/status")
def category_status(category_id: int, data: StatusUpdate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("categories.disable", "categories.edit"))):
    return {"status": "success", "data": update_status(db, TourCategory, _category, category_id, data, current_user, "category", request)}


@router.delete("/tour-categories/{category_id}")
def remove_category(category_id: int, request: Request, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    delete_tour_taxonomy(db, category_id, current_user, request)
    return {"status": "success", "message": "Category deleted successfully."}


@router.get("/tour-subcategories")
def subcategories(params: dict = Depends(pagination_params), category_id: str = Query(default=""), db: Session = Depends(get_db), _=Depends(require_any_permission("subcategories.view"))):
    return {"status": "success", **list_subcategories(db, params["page"], params["limit"], params["search"], category_id)}


@router.post("/tour-subcategories")
def add_subcategory(data: SubcategoryPayload, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("subcategories.create"))):
    return {"status": "success", "data": save_subcategory(db, data, current_user, request)}


@router.get("/tour-subcategories/{subcategory_id}")
def subcategory_detail(subcategory_id: int, db: Session = Depends(get_db), _=Depends(require_any_permission("subcategories.view"))):
    from app.utils.operations import get_or_404
    return {"status": "success", "data": _subcategory(get_or_404(db, TourSubcategory, subcategory_id, "Subcategory"))}


@router.put("/tour-subcategories/{subcategory_id}")
def edit_subcategory(subcategory_id: int, data: SubcategoryPayload, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("subcategories.edit"))):
    return {"status": "success", "data": save_subcategory(db, data, current_user, request, subcategory_id)}


@router.patch("/tour-subcategories/{subcategory_id}/status")
def subcategory_status(subcategory_id: int, data: StatusUpdate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("subcategories.disable", "subcategories.edit"))):
    return {"status": "success", "data": update_status(db, TourSubcategory, _subcategory, subcategory_id, data, current_user, "subcategory", request)}


@router.delete("/tour-subcategories/{subcategory_id}")
def remove_subcategory(subcategory_id: int, request: Request, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    delete_tour_taxonomy(db, subcategory_id, current_user, request, subcategory=True)
    return {"status": "success", "message": "Subcategory deleted successfully."}


@router.get("/tours")
def tours(params: dict = Depends(pagination_params), country_id: str = Query(default=""), city_id: str = Query(default=""), category_id: str = Query(default=""), status: str = Query(default=""), supplier_id: str = Query(default=""), db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("tours.view", "view-tours"))):
    # Suppliers only see their own tours; admins can filter by any supplier_id or see all
    actor_supplier_id = _get_actor_supplier_id(db, current_user)
    effective_supplier_id = str(actor_supplier_id) if actor_supplier_id else supplier_id
    result = list_tours(db, params["page"], params["limit"], params["search"], country_id, city_id, category_id, status, effective_supplier_id)
    return {"status": "success", **result, "items": [_tour_for_actor(item, current_user) for item in result["items"]]}


@router.post("/tours")
def add_tour(
    data: TourPayload,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("tours.create", "create-tours")),
):
    actor_supplier_id = _get_actor_supplier_id(db, current_user)
    if actor_supplier_id:
        _require_approved_supplier(db, actor_supplier_id)
        # Supplier-created tours must always remain attached to the caller's profile.
        data = data.model_copy(update={"supplier_id": actor_supplier_id})
    return {"status": "success", "data": save_tour(db, data, current_user, request)}


@router.get("/tours/import-template")
def tours_import_template(db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("tours.create", "create-tours"))):
    # A supplier acting on their own portal never gets to pick a supplier -
    # a row's tour is always attached to them - so their template omits that
    # column entirely rather than showing a field they can't use.
    actor_supplier_id = _get_actor_supplier_id(db, current_user)
    include_supplier_column = actor_supplier_id is None
    supplier_currency = None
    if actor_supplier_id:
        from app.models.suppliers import Supplier

        supplier = db.query(Supplier).filter(Supplier.id == actor_supplier_id).first()
        supplier_currency = (supplier.currency or "").strip().upper() if supplier else None
    buffer = build_import_template_workbook(db, include_supplier_column, supplier_currency)
    return StreamingResponse(
        buffer,
        media_type=_XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": 'attachment; filename="tour-import-template.xlsx"'},
    )


@router.post("/tours/import")
async def tours_import(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("tours.create", "create-tours")),
):
    actor_supplier_id = _get_actor_supplier_id(db, current_user)
    if actor_supplier_id:
        _require_approved_supplier(db, actor_supplier_id)

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="File is required")
    try:
        rows = parse_tour_import_rows(content)
    except HTTPException:
        # parse_tour_import_rows already raises a specific, actionable
        # message (e.g. unrecognized headers) - don't bury it under the
        # generic "Could not read the uploaded file" wrapper below.
        raise
    except Exception as error:
        raise HTTPException(status_code=400, detail=f"Could not read the uploaded file: {error}") from error
    if not rows:
        raise HTTPException(status_code=400, detail="No tour rows found in the uploaded file")

    results = import_tours(db, rows, current_user, actor_supplier_id, request)
    created = sum(1 for row in results if row["status"] == "created")
    failed = sum(1 for row in results if row["status"] == "error")
    return {"status": "success", "data": {"created": created, "failed": failed, "results": results}}


@router.get("/tours/{tour_id}")
def tour_detail(tour_id: int, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("tours.view", "view-tours"))):
    tour = get_tour(db, tour_id)
    actor_supplier_id = _get_actor_supplier_id(db, current_user)
    if actor_supplier_id and tour.supplier_id != actor_supplier_id:
        raise HTTPException(status_code=403, detail="Access denied: this tour belongs to another supplier")
    return {"status": "success", "data": _tour_for_actor(_tour(tour), current_user)}


@router.get("/tours/{tour_id}/export")
def tour_export(tour_id: int, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("tours.view", "view-tours"))):
    tour = get_tour(db, tour_id)
    actor_supplier_id = _get_actor_supplier_id(db, current_user)
    if actor_supplier_id and tour.supplier_id != actor_supplier_id:
        raise HTTPException(status_code=403, detail="Access denied: this tour belongs to another supplier")
    buffer = build_tour_detail_workbook(db, tour)
    filename = f"{tour.tour_code or tour.slug or ('tour-' + str(tour.id))}.xlsx"
    return StreamingResponse(
        buffer,
        media_type=_XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.put("/tours/{tour_id}")
def edit_tour(tour_id: int, data: TourPayload, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("tours.edit", "update-tours"))):
    tour = get_tour(db, tour_id)
    actor_supplier_id = _get_actor_supplier_id(db, current_user)
    if actor_supplier_id and tour.supplier_id != actor_supplier_id:
        raise HTTPException(status_code=403, detail="Access denied: this tour belongs to another supplier")
    # Prevent a supplier from reassigning a tour to a different supplier
    if actor_supplier_id:
        _require_approved_supplier(db, actor_supplier_id)
        data = data.model_copy(update={"supplier_id": actor_supplier_id})
    return {"status": "success", "data": save_tour(db, data, current_user, request, tour_id)}


@router.delete("/tours/{tour_id}")
def remove_tour(tour_id: int, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("tours.delete", "update-tours"))):
    # Admin-only, even though the same EDIT-style permission is shared with
    # suppliers for editing their own tours -- deleting a tour outright is
    # never a supplier action.
    if _get_actor_supplier_id(db, current_user):
        raise HTTPException(status_code=403, detail="Deleting a tour is restricted to administrators")
    delete_tour(db, tour_id, current_user, request)
    return {"status": "success", "message": "Tour deleted"}


@router.patch("/tours/{tour_id}/status")
def tour_status(tour_id: int, data: StatusUpdate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("tours.publish", "tours.disable", "tours.edit", "update-tours"))):
    tour = get_tour(db, tour_id)
    actor_supplier_id = _get_actor_supplier_id(db, current_user)
    if actor_supplier_id:
        # Tour status (including publishing) is managed entirely through the
        # submit-for-approval / admin-review workflow, never set directly by
        # a supplier -- otherwise this generic endpoint lets them bypass review.
        raise HTTPException(status_code=403, detail="Tour status is managed through the approval workflow, not directly by suppliers")
    if data.status == "published" and not is_tour_publish_ready(tour):
        # A supplier-owned tour must have cleared at least one admin review.
        # is_tour_publish_ready also permits republishing a disabled tour that
        # has an approved version, without letting an unreviewed draft go live.
        raise HTTPException(status_code=409, detail="This tour must be submitted for review and approved before it can be published")
    return {"status": "success", "data": update_status(db, Tour, _tour, tour_id, data, current_user, "tour", request)}


@router.patch("/tours/{tour_id}/commission")
def tour_commission(tour_id: int, data: TourCommissionUpdate, request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_any_permission("tours.edit", "update-tours"))):
    # Admin-only, matching the status endpoint above - a per-tour commission
    # override is Tourvaa's own pricing decision, never a supplier action.
    if _get_actor_supplier_id(db, current_user):
        raise HTTPException(status_code=403, detail="Tour commission is restricted to administrators")
    return {"status": "success", "data": update_tour_commission(db, tour_id, data, current_user, request)}
