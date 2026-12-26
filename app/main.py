from contextlib import asynccontextmanager
import asyncio
import os
from pathlib import Path
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import inspect
import logging

from app.database import SessionLocal, engine
from app.config import get_private_docs_root, get_storage_root, settings
from app.middleware.cors import setup_cors
from app.middleware.api_cache import ApiNoStoreMiddleware
from app.middleware.csrf import CsrfMiddleware
from app.middleware.error_handlers import register_error_handlers

from app.models.roles import Role
from app.models.admin_modules import AdminModule
from app.models.permissions import Permission, RolePermission
from app.models.users import User
from app.models.settings import ApiSetting, AppSetting, PaymentSetting
from app.models.email_templates import EmailTemplate
from app.models.audit import AuditLog
from app.models.customers import Customer, CustomerCommunication, CustomerSavedTraveller, CustomerCancellationRequest, CustomerWishlistItem
from app.models.cms import Country, State, City, TourCategory, TourSubcategory, TourSubcategoryMap, Tour
from app.models.bookings import Booking, BookingTraveller, BookingOptionalActivity, BookingAccommodation, BookingExtension, BookingStatusHistory, BookingCommunication, MessageReply, EmailLog
from app.models.payments import Payment, PaymentTransaction, PaymentHold
from app.models.tours import (
    TourOverview, TourItinerary, TourInclusion, TourExclusion, TourHighlight,
    TourSimilar, TourExtension, TourGalleryImage,
    TourPricing, TourOptionalActivity, TourAccommodationExtra,
    TourCalendar, TourUnavailableDate, TourDiscount,
)
from app.models.suppliers import Supplier, SupplierApprovalHistory, SupplierContact, SupplierBusinessInfo, SupplierVehicle, SupplierInvoicing, SupplierDocument
from app.models.agents import Agent, AgentContact, AgentBusinessInfo, AgentInvoicing, AgentDocument
from app.models.affiliates import Affiliate, AffiliateMarketingInfo, AffiliateInvoicing, AffiliateDocument
from app.seed import seed_default_roles_and_permissions
from app.services.email_templates import seed_email_templates

from app.api.router import register_api_routes
from app.models.invoices import Invoice, InvoiceItem
from app.models.notifications import Notification, NotificationLog
from app.models.sessions import UserSession, LoginHistory
from app.models.chatbot import ChatFAQ, ChatSession, ChatMessage

# New modules
from app.models.tour_versions import TourVersion, TourReviewComment
from app.models.supplier_ledger import SupplierLedger, SupplierPayout, SupplierPayoutItem
from app.models.checkout import CheckoutSession
from app.models.website_cms import (
    HomepageBanner, PopularDestination, PopularTour, TourOnDeal,
    Blog, CustomerReview, HelpCentreArticle, CmsPolicy,
    PromotionalPopup, ExternalLink, SitemapEntry,
)
from app.models.cancellations import CancellationRequest, RefundRule
from app.models.reviews import TourReview
from app.models.booking_calendar import BookingCalendarEvent
from app.models.affiliate_tracking import (
    AffiliateLink,
    AffiliateClick,
    AffiliateAttribution,
    AffiliateCommissionRule,
    AffiliateConversion,
    AffiliatePayoutMethod,
    AffiliatePayout,
    AffiliatePayoutItem,
    AffiliateWalletTransaction,
)

logger = logging.getLogger(__name__)


def validate_production_config() -> None:
    """Refuse to start with unsafe settings when APP_ENV=production.

    APP_ENV defaults to "production" (see app/config/__init__.py) so any
    deployment that forgets to set it explicitly gets these checks too -
    that's the point, not an oversight.
    """
    if not settings.is_production:
        return

    errors: list[str] = []

    if settings.APP_DEBUG:
        errors.append("APP_DEBUG must be false in production")

    # ALLOWED_ORIGINS=="*" in production is already refused at Settings()
    # construction time (see config/_require_explicit_cors_in_production),
    # before this function can even run.

    if settings.SUPER_ADMIN_PASSWORD == "Admin@123":
        errors.append("SUPER_ADMIN_PASSWORD must be changed from its default value in production")

    admin_secret = settings.get_auth_secret("admin")
    normal_secret = settings.get_auth_secret("normal")
    if len(admin_secret) < 32:
        errors.append("ADMIN_JWT_SECRET_KEY must be at least 32 characters in production")
    if len(normal_secret) < 32:
        errors.append("NORMAL_JWT_SECRET_KEY must be at least 32 characters in production")
    if admin_secret == normal_secret:
        errors.append("ADMIN_JWT_SECRET_KEY and NORMAL_JWT_SECRET_KEY must be different")

    if not settings.STRIPE_WEBHOOK_SECRET:
        errors.append("STRIPE_WEBHOOK_SECRET must be set in production (Stripe webhooks are otherwise rejected at runtime)")

    if not settings.PAYPAL_WEBHOOK_ID:
        errors.append("PAYPAL_WEBHOOK_ID must be set in production (PayPal webhooks are otherwise rejected at runtime)")

    if errors:
        raise RuntimeError(
            "Refusing to start with unsafe production configuration:\n- " + "\n- ".join(errors)
        )


def validate_worker_concurrency() -> None:
    """Refuse to start with more than one worker process unless Redis is
    configured to back the state that would otherwise be process-local.

    Scheduled sweeps (`start_background_jobs`, below) take a Redis-backed
    per-tick lock (`app/utils/distributed_lock.py`) so only one worker runs
    each sweep per interval, and the /ws/messages ticket store + socket
    registry (`app/services/messaging_ws.py`) fall back to Redis-backed
    tickets plus a Redis pub/sub relay so a message reaches a user's socket
    regardless of which worker holds it. Both degrade to their original
    process-local behavior when REDIS_URL is unset, which is only safe for
    WEB_CONCURRENCY=1 - hence this still requires Redis for anything more.
    """
    workers = int(os.environ.get("WEB_CONCURRENCY", "1") or "1")
    if workers > 1 and not settings.REDIS_URL:
        raise RuntimeError(
            f"WEB_CONCURRENCY={workers} requires REDIS_URL to be set: background job "
            "sweeps and /ws/messages state fall back to process-local behavior without "
            "Redis, which is only correct for a single worker/instance. Set REDIS_URL "
            "to a shared Redis instance, or set WEB_CONCURRENCY=1."
        )


def validate_pdf_rendering_dependencies() -> None:
    """Fail production startup instead of silently emitting invalid .pdf files."""
    if not settings.is_production:
        return

    from app.utils import invoices_pdf, itinerary_pdf

    unavailable = []
    for label, module in (
        ("invoice", invoices_pdf),
        ("itinerary", itinerary_pdf),
    ):
        if not module.REPORTLAB_AVAILABLE:
            error = getattr(module, "REPORTLAB_IMPORT_ERROR", None)
            detail = f"{type(error).__name__}: {error}" if error else "unknown import error"
            unavailable.append(f"{label} PDFs ({detail})")

    if unavailable:
        raise RuntimeError(
            "Refusing to start because PDF rendering dependencies are unavailable: "
            + "; ".join(unavailable)
        )


validate_worker_concurrency()
validate_production_config()
validate_pdf_rendering_dependencies()


def database_migration_heads() -> tuple[frozenset[str], frozenset[str]]:
    """Return (database heads, code heads) using Alembic's own metadata."""
    from alembic.config import Config
    from alembic.migration import MigrationContext
    from alembic.script import ScriptDirectory

    backend_root = Path(__file__).resolve().parents[1]
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("path_separator", "os")
    # Do not depend on the process working directory used by uvicorn/systemd.
    config.set_main_option("script_location", str(backend_root / "alembic"))
    code_heads = frozenset(ScriptDirectory.from_config(config).get_heads())
    with engine.connect() as connection:
        database_heads = frozenset(MigrationContext.configure(connection).get_current_heads())
    return database_heads, code_heads


def validate_database_migration_head() -> None:
    """Fail startup clearly when deployed code and database schema diverge."""
    database_heads, code_heads = database_migration_heads()
    if database_heads == code_heads:
        return

    current = ", ".join(sorted(database_heads)) if database_heads else "<none>"
    expected = ", ".join(sorted(code_heads)) if code_heads else "<none>"
    raise RuntimeError(
        "Database migration mismatch: "
        f"database head(s) [{current}], application head(s) [{expected}]. "
        "Run `python -m alembic upgrade head` before starting the API."
    )


def schema_is_ready():
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    required_tables = {
        "roles",
        "permissions",
        "role_permissions",
        "users",
        "email_templates",
        "app_settings",
        "payment_settings",
        "api_settings",
        "audit_logs",
        "admin_modules",
        "user_roles",
        "customers",
        "customer_communications",
        "customer_saved_travellers",
        "customer_cancellation_requests",
        "customer_wishlist_items",
        "countries",
        "cities",
        "tour_categories",
        "tour_subcategories",
        "tour_subcategory_map",
        "tours",
        "suppliers",
        "supplier_contacts",
        "supplier_business_info",
        "supplier_vehicles",
        "supplier_invoicing",
        "supplier_documents",
        "supplier_approval_history",
        "agents",
        "agent_contacts",
        "agent_business_info",
        "agent_invoicing",
        "agent_documents",
        "affiliates",
        "affiliate_marketing_info",
        "affiliate_invoicing",
        "affiliate_documents",
        "bookings",
        "payments",
        "booking_travellers",
        "booking_optional_activities",
        "booking_accommodations",
        "booking_extensions",
        "booking_status_history",
        "booking_communications",
        "payment_transactions",
        "payment_holds",
        "invoices",
        "invoice_items",
        "notifications",
        "user_sessions",
        "message_replies",
        "email_logs",
        "notification_logs",
        "login_history",
        "chat_faqs",
        "chat_sessions",
        "chat_messages",
        "states",
        "tour_versions",
        "tour_review_comments",
        "supplier_ledgers",
        "supplier_payouts",
        "supplier_payout_items",
        "checkout_sessions",
        "cms_homepage_banners",
        "cms_popular_destinations",
        "cms_popular_tours",
        "cms_tours_on_deals",
        "cms_blogs",
        "cms_customer_reviews",
        "cms_help_centre",
        "cms_policies",
        "cms_promotional_popups",
        "cms_external_links",
        "cms_sitemap_entries",
        "cancellation_requests",
        "refund_rules",
        "tour_reviews",
        "booking_calendar_events",
        "affiliate_links",
        "affiliate_clicks",
        "affiliate_conversions",
        "affiliate_payouts",
        "affiliate_attributions",
        "affiliate_commission_rules",
        "affiliate_payout_methods",
        "affiliate_payout_items",
        "affiliate_wallet_transactions",
        "user_status_history",
    }

    if not required_tables.issubset(tables):
        return False

    required_columns = {
        "roles": {"is_system"},
        "permissions": {"action", "is_system"},
        "customers": {"phone_country_code", "date_of_birth", "gender", "email_verified", "phone_verified"},
        "supplier_payouts": {"paid_by"},
        "supplier_vehicles": {"vehicle_type", "registration_number"},
        "affiliate_links": {"link_type", "custom_alias", "status", "attribution_window_days"},
        "affiliate_conversions": {"commission_rule_id", "eligible_amount", "final_commission"},
        "affiliate_payouts": {"payout_method_id", "requested_at", "rejection_reason"},
        "bookings": {"affiliate_attribution_id"},
        "users": {
            "approval_status",
            "reset_password_token",
            "reset_password_expires_at",
            "token_version",
            "email_verified_at",
            "email_verification_token",
            "email_verification_expires_at",
            "two_factor_enabled",
            "force_password_reset",
            "user_type",
            "country_code",
            "mobile_number",
            "email_verified",
            "password_created_at",
            "account_status",
            "admin_verified",
            "admin_verified_at",
            "admin_verified_by",
            "deactivated_at",
            "deactivated_by",
            "deactivation_reason",
            "last_login_at",
            "updated_at",
            "failed_login_attempts",
            "locked_until",
            "auth_provider",
        },
    }

    for table_name, column_names in required_columns.items():
        existing_columns = {
            column["name"] for column in inspector.get_columns(table_name)
        }
        if not column_names.issubset(existing_columns):
            return False

    return True


# The interactive docs (/docs, /redoc) and the raw schema (/openapi.json)
# are disabled in production - they're a public, unauthenticated map of
# every route/model in the API, and were being hit repeatedly with no
# legitimate frontend caller (the admin/portal UIs never fetch this schema
# at runtime; only a human or a scanner browsing /docs would). Still fully
# available in non-production for local development and API exploration.
_docs_enabled = not settings.is_production


class _QuietDocsAccessLog(logging.Filter):
    """Drop uvicorn access-log lines for the OpenAPI schema / Swagger docs.

    An open Swagger UI tab or an editor's OpenAPI extension can re-fetch
    /openapi.json every few seconds, which buries the log lines that matter."""

    _NOISY = ("GET /openapi.json ", "GET /docs ", "GET /redoc ")

    def filter(self, record: logging.LogRecord) -> bool:
        return not any(token in record.getMessage() for token in self._NOISY)


logging.getLogger("uvicorn.access").addFilter(_QuietDocsAccessLog())

app = FastAPI(
    title="Tourvaa Backend",
    version="1.0.0",
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)


register_error_handlers(app)


def warn_if_redis_unconfigured():
    from app.config import settings

    if settings.APP_ENV == "production" and not settings.REDIS_URL:
        logger.warning(
            "REDIS_URL is not set: rate limiting, sweep locks and realtime messaging are per-process. "
            "Run a single worker/instance, or set REDIS_URL before scaling out."
        )


def run_seed():
    if schema_is_ready():
        db = SessionLocal()
        try:
            seed_default_roles_and_permissions(db)
            seed_email_templates(db)
        finally:
            db.close()
    else:
        logger.warning(
            "Database schema is not ready; skipping seed. Run `python -m alembic upgrade head` before starting the API."
        )

# How often to sweep for, and how long to wait before expiring, unpaid
# bookings that would otherwise hold their TourCalendar seats forever.
BOOKING_EXPIRY_SWEEP_INTERVAL_SECONDS = 15 * 60
BOOKING_EXPIRY_HOLD_MINUTES = 60


async def _expire_stale_bookings_loop():
    from app.services.bookings import expire_stale_pending_bookings
    from app.utils.distributed_lock import acquire_sweep_lock

    while True:
        await asyncio.sleep(BOOKING_EXPIRY_SWEEP_INTERVAL_SECONDS)
        try:
            if not await asyncio.to_thread(acquire_sweep_lock, "expire_stale_bookings", BOOKING_EXPIRY_SWEEP_INTERVAL_SECONDS - 60):
                continue
            db = SessionLocal()
            try:
                # Run the blocking DB work off the event loop thread.
                await asyncio.to_thread(expire_stale_pending_bookings, db, BOOKING_EXPIRY_HOLD_MINUTES)
                from app.services.bookings import notify_overdue_agent_balances
                await asyncio.to_thread(notify_overdue_agent_balances, db)
            finally:
                db.close()
        except Exception:
            logger.exception("Stale booking expiry sweep failed")


# Cadences are daily/weekly/monthly at the coarsest, so a check every hour
# is frequent enough to catch a due schedule promptly without polling hard.
REPORT_SCHEDULE_SWEEP_INTERVAL_SECONDS = 60 * 60


async def _report_schedule_loop():
    from app.services.reports import run_due_report_schedules
    from app.utils.distributed_lock import acquire_sweep_lock

    while True:
        await asyncio.sleep(REPORT_SCHEDULE_SWEEP_INTERVAL_SECONDS)
        try:
            if not await asyncio.to_thread(acquire_sweep_lock, "report_schedule", REPORT_SCHEDULE_SWEEP_INTERVAL_SECONDS - 60):
                continue
            db = SessionLocal()
            try:
                await asyncio.to_thread(run_due_report_schedules, db)
            finally:
                db.close()
        except Exception:
            logger.exception("Report schedule sweep failed")


# Balance-due reminders only need to change once a day (stage boundaries are
# whole days), so an hourly check is plenty responsive without extra load.
BALANCE_DUE_REMINDER_SWEEP_INTERVAL_SECONDS = 60 * 60

# Booking reminders use durable communication markers and may be checked
# hourly; this avoids duplicate sends after an application restart.
BOOKING_REMINDER_SWEEP_INTERVAL_SECONDS = 60 * 60
EMAIL_RETRY_SWEEP_INTERVAL_SECONDS = 15 * 60
PUSH_RETRY_SWEEP_INTERVAL_SECONDS = 15 * 60
PAYMENT_HOLD_SWEEP_INTERVAL_SECONDS = 60 * 60
PAYMENT_CAPTURE_RETRY_SWEEP_INTERVAL_SECONDS = 15 * 60


async def _booking_reminder_loop():
    from app.services.bookings import check_booking_reminders
    from app.utils.distributed_lock import acquire_sweep_lock

    while True:
        await asyncio.sleep(BOOKING_REMINDER_SWEEP_INTERVAL_SECONDS)
        try:
            if not await asyncio.to_thread(acquire_sweep_lock, "booking_reminder", BOOKING_REMINDER_SWEEP_INTERVAL_SECONDS - 60):
                continue
            db = SessionLocal()
            try:
                await asyncio.to_thread(check_booking_reminders, db)
            finally:
                db.close()
        except Exception:
            logger.exception("Booking reminder sweep failed")


async def _email_retry_loop():
    from app.services.notification_delivery import retry_failed_lifecycle_emails
    from app.utils.distributed_lock import acquire_sweep_lock

    while True:
        await asyncio.sleep(EMAIL_RETRY_SWEEP_INTERVAL_SECONDS)
        try:
            if not await asyncio.to_thread(acquire_sweep_lock, "lifecycle_email_retry", EMAIL_RETRY_SWEEP_INTERVAL_SECONDS - 60):
                continue
            db = SessionLocal()
            try:
                await asyncio.to_thread(retry_failed_lifecycle_emails, db)
            finally:
                db.close()
        except Exception:
            logger.exception("Lifecycle email retry sweep failed")


async def _push_retry_loop():
    from app.services.notifications_push import retry_failed_push_deliveries
    from app.utils.distributed_lock import acquire_sweep_lock

    while True:
        await asyncio.sleep(PUSH_RETRY_SWEEP_INTERVAL_SECONDS)
        try:
            if not await asyncio.to_thread(acquire_sweep_lock, "push_delivery_retry", PUSH_RETRY_SWEEP_INTERVAL_SECONDS - 60):
                continue
            db = SessionLocal()
            try:
                await asyncio.to_thread(retry_failed_push_deliveries, db)
            finally:
                db.close()
        except Exception:
            logger.exception("Push delivery retry sweep failed")


async def _payment_hold_loop():
    """Release authorizations that reached Tourvaa's four-day decision window."""
    from app.services.payments import release_expired_gateway_holds
    from app.utils.distributed_lock import acquire_sweep_lock

    while True:
        await asyncio.sleep(PAYMENT_HOLD_SWEEP_INTERVAL_SECONDS)
        try:
            if not await asyncio.to_thread(acquire_sweep_lock, "payment_hold_release", PAYMENT_HOLD_SWEEP_INTERVAL_SECONDS - 60):
                continue
            db = SessionLocal()
            try:
                await asyncio.to_thread(release_expired_gateway_holds, db)
            finally:
                db.close()
        except Exception:
            logger.exception("Payment-hold release sweep failed")


async def _payment_capture_retry_loop():
    """Recover gateway captures that failed after supplier acceptance."""
    from app.services.payments import retry_authorized_gateway_captures
    from app.utils.distributed_lock import acquire_sweep_lock

    while True:
        await asyncio.sleep(PAYMENT_CAPTURE_RETRY_SWEEP_INTERVAL_SECONDS)
        try:
            if not await asyncio.to_thread(acquire_sweep_lock, "payment_capture_retry", PAYMENT_CAPTURE_RETRY_SWEEP_INTERVAL_SECONDS - 60):
                continue
            db = SessionLocal()
            try:
                await asyncio.to_thread(retry_authorized_gateway_captures, db)
            finally:
                db.close()
        except Exception:
            logger.exception("Gateway capture retry sweep failed")


async def _balance_due_reminder_loop():
    from app.services.invoices import check_balance_due_reminders
    from app.utils.distributed_lock import acquire_sweep_lock

    while True:
        await asyncio.sleep(BALANCE_DUE_REMINDER_SWEEP_INTERVAL_SECONDS)
        try:
            if not await asyncio.to_thread(acquire_sweep_lock, "balance_due_reminder", BALANCE_DUE_REMINDER_SWEEP_INTERVAL_SECONDS - 60):
                continue
            db = SessionLocal()
            try:
                await asyncio.to_thread(check_balance_due_reminders, db)
            finally:
                db.close()
        except Exception:
            logger.exception("Balance-due reminder sweep failed")


# Tour end-date reminders only need to change once a day (the 30-day/resend
# windows are whole-day boundaries), so an hourly check is plenty responsive.
TOUR_AVAILABILITY_REMINDER_SWEEP_INTERVAL_SECONDS = 60 * 60


async def _tour_availability_reminder_loop():
    from app.services.tour_availability import check_availability_end_date_reminders
    from app.utils.distributed_lock import acquire_sweep_lock

    while True:
        await asyncio.sleep(TOUR_AVAILABILITY_REMINDER_SWEEP_INTERVAL_SECONDS)
        try:
            if not await asyncio.to_thread(acquire_sweep_lock, "tour_availability_reminder", TOUR_AVAILABILITY_REMINDER_SWEEP_INTERVAL_SECONDS - 60):
                continue
            db = SessionLocal()
            try:
                await asyncio.to_thread(check_availability_end_date_reminders, db)
            finally:
                db.close()
        except Exception:
            logger.exception("Tour availability end-date reminder sweep failed")


# Each wishlist item's own weekly cadence is tracked per-row
# (last_reminder_sent_at) - a daily sweep is frequent enough to catch every
# item within a day of its 7-day mark without checking hourly.
WISHLIST_REMINDER_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60


async def _wishlist_reminder_loop():
    from app.services.wishlist_reminders import check_wishlist_reminders
    from app.utils.distributed_lock import acquire_sweep_lock

    while True:
        await asyncio.sleep(WISHLIST_REMINDER_SWEEP_INTERVAL_SECONDS)
        try:
            if not await asyncio.to_thread(acquire_sweep_lock, "wishlist_reminder", WISHLIST_REMINDER_SWEEP_INTERVAL_SECONDS - 300):
                continue
            db = SessionLocal()
            try:
                await asyncio.to_thread(check_wishlist_reminders, db)
            finally:
                db.close()
        except Exception:
            logger.exception("Wishlist reminder sweep failed")


CHAT_RETENTION_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60


async def _chat_retention_loop():
    from app.services.chatbot import purge_old_chat_data
    from app.utils.distributed_lock import acquire_sweep_lock

    while True:
        await asyncio.sleep(CHAT_RETENTION_SWEEP_INTERVAL_SECONDS)
        try:
            if not await asyncio.to_thread(acquire_sweep_lock, "chat_retention", CHAT_RETENTION_SWEEP_INTERVAL_SECONDS - 300):
                continue
            db = SessionLocal()
            try:
                await asyncio.to_thread(purge_old_chat_data, db)
            finally:
                db.close()
        except Exception:
            logger.exception("Chat retention sweep failed")


# Log/audit-adjacent tables (login_history, email_logs, notifications,
# expired sessions) only need pruning once a day - see
# app/services/retention.py for the per-table thresholds and for what is
# deliberately excluded (audit_logs and anything financial).
DATA_RETENTION_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60


async def _data_retention_loop():
    from app.services.retention import run_retention_cleanup
    from app.utils.distributed_lock import acquire_sweep_lock

    while True:
        await asyncio.sleep(DATA_RETENTION_SWEEP_INTERVAL_SECONDS)
        try:
            if not await asyncio.to_thread(acquire_sweep_lock, "data_retention", DATA_RETENTION_SWEEP_INTERVAL_SECONDS - 300):
                continue
            db = SessionLocal()
            try:
                await asyncio.to_thread(run_retention_cleanup, db)
            finally:
                db.close()
        except Exception:
            logger.exception("Data retention sweep failed")


_background_tasks: list[asyncio.Task] = []


async def start_background_jobs():
    if schema_is_ready():
        _background_tasks.append(asyncio.create_task(_expire_stale_bookings_loop()))
        _background_tasks.append(asyncio.create_task(_report_schedule_loop()))
        _background_tasks.append(asyncio.create_task(_balance_due_reminder_loop()))
        _background_tasks.append(asyncio.create_task(_booking_reminder_loop()))
        _background_tasks.append(asyncio.create_task(_email_retry_loop()))
        _background_tasks.append(asyncio.create_task(_push_retry_loop()))
        _background_tasks.append(asyncio.create_task(_payment_hold_loop()))
        _background_tasks.append(asyncio.create_task(_payment_capture_retry_loop()))
        _background_tasks.append(asyncio.create_task(_tour_availability_reminder_loop()))
        _background_tasks.append(asyncio.create_task(_wishlist_reminder_loop()))
        _background_tasks.append(asyncio.create_task(_chat_retention_loop()))
        _background_tasks.append(asyncio.create_task(_data_retention_loop()))

    from app.services.messaging_ws import start_redis_subscriber
    _background_tasks.append(asyncio.create_task(start_redis_subscriber()))


async def stop_background_jobs():
    for task in _background_tasks:
        task.cancel()
    await asyncio.gather(*_background_tasks, return_exceptions=True)
    _background_tasks.clear()

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    validate_database_migration_head()
    warn_if_redis_unconfigured()
    run_seed()
    if _docs_enabled:
        try:
            _app.openapi()
        except Exception as e:
            logger.warning("OpenAPI schema pre-warm failed: %s", e)
    await start_background_jobs()
    try:
        yield
    finally:
        await stop_background_jobs()


app.router.lifespan_context = _lifespan

setup_cors(app)
app.add_middleware(CsrfMiddleware)
# Apply response protections to early CSRF rejections as well as routed requests.
app.add_middleware(ApiNoStoreMiddleware)

storage_root = get_storage_root()
private_docs_root = get_private_docs_root()
storage_root.joinpath("uploads", "profile-images").mkdir(parents=True, exist_ok=True)
storage_root.joinpath("uploads", "admin-assets").mkdir(parents=True, exist_ok=True)
app.mount("/storage", StaticFiles(directory=str(storage_root)), name="storage")

# Private document storage -- lives outside the public /storage mount
private_docs_root.joinpath("supplier-documents").mkdir(parents=True, exist_ok=True)
private_docs_root.joinpath("agent-documents").mkdir(parents=True, exist_ok=True)
private_docs_root.joinpath("invoices").mkdir(parents=True, exist_ok=True)
private_docs_root.joinpath("itineraries").mkdir(parents=True, exist_ok=True)

register_api_routes(app)

from app.routers.affiliate_redirect import router as affiliate_redirect_router
app.include_router(affiliate_redirect_router)

@app.get("/")
def home():
    return {
        "status": "success",
        "message": "Tourvaa Backend Running"
    }


@app.get("/api/health")
def health():
    return {
        "status": "success",
        "message": "API working fine"
    }







