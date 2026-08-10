"""Focused regression tests for reliable location and contact-number extraction."""

from __future__ import annotations

import pytest

from extractor import EmailExtractionEngine


@pytest.mark.parametrize(
    ("label", "number"),
    [
        ("Mobile", "9876543210"),
        ("Mob", "+91 9876543210"),
        ("Phone", "+1 212 555 1234"),
        ("Phone No", "011-12345678"),
        ("Contact", "+91-98765-43210"),
        ("Contact No", "9876543210"),
        ("Tel", "+1 212 555 1234"),
        ("Telephone", "+91 9876543210"),
        ("M", "+91-98765-43210"),
        ("T", "+1 212 555 1234"),
    ],
)
def test_labelled_contact_numbers_preserve_readable_format(label: str, number: str) -> None:
    assert EmailExtractionEngine().extract_mobile_numbers(f"{label}: {number}") == [number]


@pytest.mark.parametrize(
    "text",
    [
        "Invoice No: 9876543210",
        "Order No: 9876543210",
        "Date: 12-08-2026",
        "PIN: 560029",
        "GST No: 29ABCDE1234F1Z5",
        "Ticket No: 9876543210",
    ],
)
def test_business_identifiers_are_not_contact_numbers(text: str) -> None:
    assert EmailExtractionEngine().extract_mobile_numbers(text) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Office: Noida, Uttar Pradesh", "Noida, Uttar Pradesh"),
        ("Address: Bangalore, Karnataka 560029", "Bangalore, Karnataka"),
        ("Location: Mumbai", "Mumbai"),
        ("City: Pune", "Pune"),
        ("Registered Office: Hyderabad, Telangana 500081", "Hyderabad, Telangana"),
        ("Corporate Office: Chennai, Tamil Nadu 600001", "Chennai, Tamil Nadu"),
    ],
)
def test_explicit_location_labels_are_extracted(text: str, expected: str) -> None:
    result = EmailExtractionEngine().extract(text, graph_sender_email="person@example.com")
    assert result["location"] == expected


def test_location_is_derived_from_structured_postal_address() -> None:
    text = """Address:
12 Business Park Road,
Pune, Maharashtra 411001"""
    result = EmailExtractionEngine().extract(text, graph_sender_email="person@example.com")
    assert result["location"] == "Pune, Maharashtra"


def test_missing_location_and_phone_remain_blank() -> None:
    result = EmailExtractionEngine().extract("Thank you for your enquiry.", graph_sender_email="person@example.com")
    assert result["location"] == ""
    assert result["mobile_number"] == ""


@pytest.mark.parametrize(
    ("text", "expected_location"),
    [
        ("Venue: CCIL Bhavan, S. K. Bole Road, Dadar (W), Mumbai 400028", "Mumbai"),
        ("8th Floor, Express Trade Towers, Plot 15 & 16,\nSector 16-A, Noida - 201301, India", "Noida"),
        ("8th Floor, Tower A, DLF Infinity, Cyber City, Phase II, Gurugram-122002, Haryana", "Gurugram, Haryana"),
        ("Plot No:38, Sector-32, Gurgaon, Haryana, 122001", "Gurgaon, Haryana"),
        ("Office: Bengaluru - India - 560029", "Bengaluru"),
    ],
)
def test_indian_postal_patterns_produce_reliable_location(text: str, expected_location: str) -> None:
    result = EmailExtractionEngine().extract(text, graph_sender_email="customer@example.com")
    assert result["location"] == expected_location
    assert result["address"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("(Mobile) +91 98993 66844", "+91 98993 66844"),
        ("Regards\nSynthetic Person\ncustomer@example.com\n+91-98715 68787", "+91-98715 68787"),
        ("Tel No : +91 124 4518100 Ext: 207", "+91 124 4518100 Ext: 207"),
        ("Phone: 0124-4155755 (Ext 421)", "0124-4155755 Ext: 421"),
        ("Phone: 0124-4155755 (Ext 421) | Mobile: +91-98998 03544", "+91-98998 03544"),
    ],
)
def test_signature_phone_patterns_and_mobile_precedence(text: str, expected: str) -> None:
    result = EmailExtractionEngine().extract(text, graph_sender_email="customer@example.com")
    assert result["mobile_number"] == expected


@pytest.mark.parametrize(
    "text",
    [
        "PIN Code: 122001",
        "PO No: 9871568787",
        "Invoice No: 9899366844",
        "Order No: 9871568787",
    ],
)
def test_postal_and_business_numbers_are_never_phones(text: str) -> None:
    assert EmailExtractionEngine().extract_mobile_numbers(text) == []


def test_internal_itsipl_signature_fields_are_ignored() -> None:
    text = """Regards
Internal Employee
employee@itsipl.com
I. T. Solutions India Private Limited
D-88/5, Okhla Industrial Area, Phase-I, New Delhi-110020
Tel: 91-11-47695000"""
    result = EmailExtractionEngine().extract(text, graph_sender_email="customer@example.com")
    assert result["address"] == ""
    assert result["location"] == ""
    assert result["mobile_number"] == ""


def test_external_signature_wins_when_internal_signature_is_also_present() -> None:
    text = """Regards
Synthetic Customer
customer@example.com
Venue: CCIL Bhavan, S. K. Bole Road, Mumbai 400028
Mobile: +91 98993 66844

Regards
Internal Employee
employee@itsipl.com
I. T. Solutions India Private Limited
D-88/5, Okhla Industrial Area, Phase-I, New Delhi-110020
Tel: 91-11-47695000"""
    result = EmailExtractionEngine().extract(
        text, graph_sender_email="customer@example.com", graph_sender_name="Synthetic Customer"
    )
    assert result["location"] == "Mumbai"
    assert result["mobile_number"] == "+91 98993 66844"
    assert "Okhla" not in result["address"]


def test_identity_fields_are_unchanged_while_contact_fields_are_enriched() -> None:
    result = EmailExtractionEngine().extract(
        "Regards\nAnita Rao\nanita@example.com\nVenue: Tower A, Mumbai 400028\nMobile: +91 98993 66844",
        graph_sender_email="anita@example.com",
        graph_sender_name="Anita Rao",
    )
    assert result["customer_name"] == "Anita Rao"
    assert result["email"] == "anita@example.com"
