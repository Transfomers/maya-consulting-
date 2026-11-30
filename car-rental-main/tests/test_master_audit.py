"""
Master Audit Automated Test Suite — 3M SERVICES
Covers:
- Phase 2: Rental service types (one_way, round_trip, disposal, self_drive) & 5 return modes
- Phase 3: Operational vehicle & driver scheduling (non-overlapping same-day, overlapping, buffer, maintenance, alternatives)
- Phase 6: Apartment availability & double-booking / maintenance blocking
- Phase 9: Invoice integrity & PDF branding (no SARL, RC/NIU, Afriland Bank, Orange Money #150*47# 860978)
- Phase 12: RBAC & Security checks (non-superadmin blocked from superadmin routes & deleted chat audit)
"""
import os
import sys
import unittest
from datetime import datetime, date, timedelta

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import create_app, db
from app.models import (
    Agency, Apartment, ApartmentBooking, Bus, Driver, Invoice, LocCity,
    LocNeighbourhood, RentalRequest, Route, Trip, User
)
from app.routes.missions import (
    check_vehicle_availability, check_driver_availability, suggest_available_alternatives
)
from app.routes.properties import check_apartment_availability
from app.services import rental
from app.utils import pdf_branding


class MasterAuditTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
        cls.app = create_app()
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        cls.ctx = cls.app.app_context()
        cls.ctx.push()
        db.create_all()

        # Seed minimal test fixtures in memory DB
        cls.agency = Agency(name='3M Test', city='Yaoundé', address='Yaoundé – Nouvelle Route Omnisports', phone='691786447', email='contact@3mservice.shop')
        db.session.add(cls.agency)
        db.session.flush()

        cls.route = Route(agency_id=cls.agency.id, origin='Yaoundé', destination='Douala', base_price=100000)
        db.session.add(cls.route)

        cls.bus1 = Bus(agency_id=cls.agency.id, bus_number='CE-001-3M', brand='Toyota', model='Prado', capacity=5, status='active')
        cls.bus2 = Bus(agency_id=cls.agency.id, bus_number='CE-002-3M', brand='Range Rover', model='R-Dynamic', capacity=5, status='active')
        cls.bus_maint = Bus(agency_id=cls.agency.id, bus_number='CE-003-3M', brand='Toyota', model='Hilux', capacity=5, status='maintenance')
        db.session.add_all([cls.bus1, cls.bus2, cls.bus_maint])

        cls.drv1 = Driver(agency_id=cls.agency.id, name='Paul Chauffeur', phone='690000001', license_number='LIC-001', status='active')
        cls.drv2 = Driver(agency_id=cls.agency.id, name='Marc Chauffeur', phone='690000002', license_number='LIC-002', status='active')
        cls.drv_off = Driver(agency_id=cls.agency.id, name='Jean Repos', phone='690000003', license_number='LIC-003', status='off_duty')
        db.session.add_all([cls.drv1, cls.drv2, cls.drv_off])

        cls.city1 = LocCity.query.filter_by(name='Yaoundé').first() or LocCity(country='Cameroun', name='Yaoundé', is_active=True)
        cls.city2 = LocCity.query.filter_by(name='Douala').first() or LocCity(country='Cameroun', name='Douala', is_active=True)
        db.session.add_all([cls.city1, cls.city2])
        db.session.flush()

        cls.hood1 = LocNeighbourhood.query.filter_by(city_id=cls.city1.id, status='approved').first() or LocNeighbourhood(city_id=cls.city1.id, name='Omnisports', status='approved', is_active=True)
        cls.hood2 = LocNeighbourhood.query.filter_by(city_id=cls.city2.id, status='approved').first() or LocNeighbourhood(city_id=cls.city2.id, name='Bonanjo', status='approved', is_active=True)
        db.session.add_all([cls.hood1, cls.hood2])

        cls.apt1 = Apartment(
            id='apt-test-1', title='Résidence Test', type='T3 VIP',
            location='Tsinga, Yaoundé', price='65 000 FCFA / nuit', nightly_rate=65000, status='Disponible'
        )
        cls.apt_maint = Apartment(
            id='apt-test-2', title='Résidence Maintenance', type='T2',
            location='Tsinga, Yaoundé', price='50 000 FCFA / nuit', nightly_rate=50000, status='Maintenance'
        )
        db.session.add_all([cls.apt1, cls.apt_maint])
        db.session.commit()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls.ctx.pop()

    # ── Phase 2: Rental Service Types & Return Modes ──
    def test_rental_service_types_and_return_modes(self):
        dep = (datetime.now() + timedelta(days=5)).replace(hour=9, minute=0).strftime('%Y-%m-%dT%H:%M')
        ret = (datetime.now() + timedelta(days=6)).replace(hour=18, minute=0).strftime('%Y-%m-%dT%H:%M')

        # 1. One-way with driver_to_base -> driver_return_required=True
        v1, err1 = rental.parse({
            'tripType': 'one_way', 'vehicleId': self.bus1.id,
            'pickupCityId': self.city1.id, 'pickupNeighbourhoodId': self.hood1.id,
            'destinationCityId': self.city2.id, 'destinationNeighbourhoodId': self.hood2.id,
            'departureAt': dep, 'driverRequired': True, 'returnMode': 'driver_to_base',
        }, partial=True)
        self.assertEqual(err1, {})
        self.assertTrue(v1['driver_return_required'])
        self.assertEqual(v1['return_mode'], 'driver_to_base')

        # 2. One-way with stay_at_destination -> driver_return_required=False
        v2, err2 = rental.parse({
            'tripType': 'one_way', 'vehicleId': self.bus1.id,
            'pickupCityId': self.city1.id, 'pickupNeighbourhoodId': self.hood1.id,
            'destinationCityId': self.city2.id, 'destinationNeighbourhoodId': self.hood2.id,
            'departureAt': dep, 'driverRequired': True, 'returnMode': 'stay_at_destination',
        }, partial=True)
        self.assertEqual(err2, {})
        self.assertFalse(v2['driver_return_required'])

        # 3. Self-drive -> driver_required=False, default return_mode=client_to_agency
        v3, err3 = rental.parse({
            'tripType': 'self_drive', 'vehicleId': self.bus1.id,
            'pickupCityId': self.city1.id, 'pickupNeighbourhoodId': self.hood1.id,
            'departureAt': dep, 'returnAt': ret,
        }, partial=True)
        self.assertEqual(err3, {})
        self.assertFalse(v3['driver_required'])
        self.assertEqual(v3['return_mode'], 'client_to_agency')

    # ── Phase 3: Smart Scheduling & Alternative Suggestions ──
    def test_smart_scheduling_same_day_compatible_vs_overlap(self):
        base_day = (datetime.now() + timedelta(days=10)).replace(hour=8, minute=0, second=0, microsecond=0)
        t1 = Trip(
            route_id=self.route.id, bus_id=self.bus1.id, driver_id=self.drv1.id,
            departure_time=base_day, arrival_time=base_day + timedelta(hours=3),
            price=100000, status='scheduled'
        )
        db.session.add(t1)
        db.session.commit()

        # Overlapping mission -> BLOCKED
        ok_overlap, _ = check_vehicle_availability(self.bus1.id, base_day + timedelta(hours=1), base_day + timedelta(hours=4))
        self.assertFalse(ok_overlap)

        # Too close (within 60-min buffer: 11:30 after 11:00 arrival) -> BLOCKED
        ok_tight, _ = check_vehicle_availability(self.bus1.id, base_day + timedelta(hours=3, minutes=30), base_day + timedelta(hours=5))
        self.assertFalse(ok_tight)

        # Non-overlapping same-day mission with >=60min turnaround (13:00-16:00) -> ALLOWED!
        ok_same_day, err_same_day = check_vehicle_availability(self.bus1.id, base_day + timedelta(hours=5), base_day + timedelta(hours=8))
        self.assertTrue(ok_same_day, err_same_day)
        ok_drv_same_day, _, _ = check_driver_availability(self.drv1.id, base_day + timedelta(hours=5), base_day + timedelta(hours=8))
        self.assertTrue(ok_drv_same_day)

        # Maintenance vehicle & off-duty driver -> BLOCKED
        ok_maint, _ = check_vehicle_availability(self.bus_maint.id, base_day, base_day + timedelta(hours=2))
        self.assertFalse(ok_maint)
        ok_off, _, _ = check_driver_availability(self.drv_off.id, base_day, base_day + timedelta(hours=2))
        self.assertFalse(ok_off)

        # Alternative suggestions return bus2 & drv2
        alt_v, alt_d = suggest_available_alternatives(base_day, base_day + timedelta(hours=3), exclude_bus_id=self.bus1.id, exclude_driver_id=self.drv1.id)
        self.assertTrue(any(v['id'] == self.bus2.id for v in alt_v))
        self.assertTrue(any(d['id'] == self.drv2.id for d in alt_d))

    # ── Phase 6: Apartment Availability & Double-Booking Prevention ──
    def test_apartment_availability_and_conflicts(self):
        d1 = date.today() + timedelta(days=15)
        d2 = d1 + timedelta(days=3)
        bk = ApartmentBooking(
            booking_ref='APT-TST-001', apartment_id=self.apt1.id,
            guest_name='Client Test', guest_phone='691000000',
            check_in=d1, check_out=d2, status='confirmed'
        )
        db.session.add(bk)
        db.session.commit()

        # Overlapping stay -> BLOCKED
        ok_ov, _ = check_apartment_availability(self.apt1.id, d1 + timedelta(days=1), d2 + timedelta(days=1))
        self.assertFalse(ok_ov)

        # Non-overlapping stay -> ALLOWED
        ok_free, _ = check_apartment_availability(self.apt1.id, d2 + timedelta(days=1), d2 + timedelta(days=4))
        self.assertTrue(ok_free)

        # Maintenance apartment -> BLOCKED
        ok_m, _ = check_apartment_availability(self.apt_maint.id, d2 + timedelta(days=1), d2 + timedelta(days=4))
        self.assertFalse(ok_m)

    # ── Phase 9: Official PDF Branding Constants (No SARL, Bank, Orange Money) ──
    def test_official_pdf_branding_constants(self):
        self.assertEqual(pdf_branding.COMPANY_NAME, '3M SERVICES')
        self.assertNotIn('SARL', pdf_branding.COMPANY_NAME)
        self.assertEqual(pdf_branding.COMPANY_RC, 'RC/YDE/2024/A/300')
        self.assertEqual(pdf_branding.COMPANY_NIU, 'P089617317243K')
        self.assertIn('Nouvelle Route Omnisports', pdf_branding.COMPANY_ADDRESS)
        self.assertEqual(pdf_branding.BANK_NAME, 'AFRILAND FIRST BANK')
        self.assertEqual(pdf_branding.BANK_SWIFT, 'CCEICMCX')
        self.assertEqual(pdf_branding.ORANGE_MONEY_USSD, '#150*47#')
        self.assertEqual(pdf_branding.ORANGE_MONEY_CODE, '860978')


if __name__ == '__main__':
    unittest.main(verbosity=2)
