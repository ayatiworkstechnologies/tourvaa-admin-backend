import pytest
from pydantic import ValidationError

from app.schemas.affiliates import AffiliateSelfUpdate, AffiliateUpdate
from app.schemas.agents import AgentSelfUpdate, AgentUpdate
from app.schemas.bookings import BookingTravellerPayload
from app.schemas.customers import CustomerProfileUpdate, CustomerUpdate
from app.schemas.suppliers import SupplierSelfUpdate, SupplierUpdate


@pytest.mark.parametrize("portal_schema, update_schema, nested", [
    (CustomerProfileUpdate, CustomerUpdate, False),
    (AgentSelfUpdate, AgentUpdate, True),
    (SupplierSelfUpdate, SupplierUpdate, True),
    (AffiliateSelfUpdate, AffiliateUpdate, False),
])
def test_profile_landline_survives_self_update_mapping(portal_schema, update_schema, nested):
    def payload(value):
        field = {"landline": value}
        return {"business_info": field} if nested else field

    def normalized(value):
        incoming = portal_schema(**payload(value))
        mapped = update_schema(**incoming.model_dump(exclude_unset=True))
        return (mapped.business_info if nested else mapped).landline

    assert normalized("+64 9 379 2020") == "+6493792020"
    assert normalized("+64 9 222 3434") == "+6492223434"
    assert normalized("") is None
    assert "landline" not in portal_schema().model_dump(exclude_unset=True)
    with pytest.raises(ValidationError, match="valid landline"):
        normalized("+64 21 123 4567")


def test_booking_contact_keeps_mobile_and_normalizes_landline():
    traveller = BookingTravellerPayload(
        traveller_type="adult", first_name="Test", last_name="Traveller", is_primary_contact=True,
        phone="+64211234567", landline="+44 20 7946 0018",
    )
    assert traveller.phone == "+64211234567"
    assert traveller.landline == "+442079460018"


def test_portal_profile_updates_persist_and_clear_landline_without_changing_mobile():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.database import Base
    from app.models.affiliates import Affiliate
    from app.models.agents import Agent
    from app.models.customers import Customer
    from app.models.suppliers import Supplier
    from app.models.users import User
    from app.services import affiliates, agents, customers, suppliers

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    mobile = "+64211234567"
    with Session(engine) as db:
        customer = Customer(full_name="Customer", email="customer@example.test", phone=mobile)
        agent = Agent(agent_name="Agent")
        supplier = Supplier(supplier_name="Supplier")
        affiliate = Affiliate(name="Affiliate", email="affiliate@example.test", phone=mobile)
        owner = User(name="Profile Owner", email="owner@example.test", phone=mobile)
        db.add_all([customer, agent, supplier, affiliate, owner])
        db.flush()
        for item in (customer, agent, supplier, affiliate):
            item.user_id = owner.id
        db.commit()

        for row, update, schema, nested in [
            (customer, customers.update_customer, CustomerUpdate, False),
            (agent, agents.update_agent, AgentUpdate, True),
            (supplier, suppliers.update_supplier, SupplierUpdate, True),
            (affiliate, affiliates.update_affiliate, AffiliateUpdate, False),
        ]:
            def save(value):
                field = {"landline": value}
                return update(db, row.id, schema(**({"business_info": field} if nested else field)), owner)

            saved = save("+64 9 379 2020")
            assert (saved["business_info"] if nested else saved)["landline"] == "+6493792020"
            update(db, row.id, schema(), owner)
            db.refresh(row)
            assert (row.business_info if nested else row).landline == "+6493792020"
            save(None)
            db.refresh(row)
            assert (row.business_info if nested else row).landline is None
            assert owner.phone == mobile
        assert customer.phone == affiliate.phone == mobile
    engine.dispose()


@pytest.mark.parametrize("number", ["+6493792020", "+6492223434"])
def test_booking_create_persists_lead_landline(number):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.database import Base
    from app.models.bookings import Booking
    from app.models.customers import Customer
    from app.schemas.bookings import BookingCreate
    from app.services.bookings import create_booking

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        customer = Customer(full_name="Test Traveller", email="traveller@example.test")
        db.add(customer)
        db.commit()
        result = create_booking(db, BookingCreate(
            customer_id=customer.id, booking_source="customer", agreed_terms=True,
            travellers=[{
                "traveller_type": "adult", "full_name": "Test Traveller", "age": 30,
                "is_primary_contact": True, "phone": "+64211234567", "landline": number,
            }],
        ))
        traveller = db.get(Booking, result["id"]).travellers[0]
        assert traveller.landline == number
        assert traveller.phone == "+64211234567"
    engine.dispose()


def test_agent_landline_retains_entered_format_through_admin_update_schema():
    incoming = AgentSelfUpdate(business_info={
        "landline": "+914435031878",
        "landline_display": "044 3503 1878",
    })
    mapped = AgentUpdate(**incoming.model_dump(exclude_unset=True))
    assert mapped.business_info.landline == "+914435031878"
    assert mapped.business_info.landline_display == "044 3503 1878"

    with pytest.raises(ValidationError, match="must match"):
        AgentSelfUpdate(business_info={
            "landline": "+914435031878",
            "landline_display": "044 3503 1879",
        })
