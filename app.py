#!/usr/bin/env python3
"""
Local utility interval analyzer with CLI and web UI.

CLI example:
    python app.py --input path/to/interval.xml --output report.csv

Web example:
    python app.py --serve
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import csv
from dataclasses import dataclass
import hashlib
import hmac
import io
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import sys
import time
import zipfile
from datetime import date as ddate, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit
from xml.sax.saxutils import escape as xml_escape
from urllib.request import Request, urlopen
import urllib.request
import http.client
import ipaddress
import socket
from uuid import uuid4

import aiohttp
from aiodukeenergy import Auth0Client, DukeEnergy, DukeEnergyAuth
from dateutil import tz
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from flask import Flask, abort, flash, g, has_request_context, jsonify, make_response, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.exceptions import HTTPException
import pandas as pd
from lxml import etree
import pyotp
import qrcode
from fido2.cose import CoseKey
from fido2.server import Fido2Server
from fido2.utils import websafe_decode, websafe_encode
from fido2.webauthn import (
    Aaguid,
    AttestedCredentialData,
    AuthenticationResponse,
    PublicKeyCredentialDescriptor,
    PublicKeyCredentialRpEntity,
    PublicKeyCredentialType,
    PublicKeyCredentialUserEntity,
    UserVerificationRequirement,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename

from utility_guides import UTILITY_DOWNLOAD_GUIDES, get_utility_download_guide
import account_cleanup
import alert_rules
import analysis_cache
import breaker_box
import commission_directory
import commission_review
from display_dates import ordinal, long_date, long_datetime, clock_time
import customer_notes
import customer_sections
import equipment_use
import day_insight
import day_report
import affiliate_payments
import affiliate_payouts
import billing_support
import ops_queue
import home_compare
import history_import
import home_profile
import my_home
import period_reports
import provider_status
import signup_recovery
import submit_guard
import table_pages
import usage_alerts
import weather_noaa
import audit_repair
import coned_oru
import national_grid
import xcel
import utility_onboarding
import utility_requirements
import security_checklist
import setup_wizard
import sign_in_codes

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover - SQLite-only runs do not need Postgres support.
    psycopg = None
    dict_row = None

try:
    import stripe
except ImportError:  # pragma: no cover - local tests can use a fake Stripe module.
    stripe = None

try:
    import boto3
except ImportError:  # pragma: no cover - local runs can keep email delivery disabled.
    boto3 = None

DEFAULT_TZ = os.getenv("POWER_TIMEZONE", "America/New_York")
DEFAULT_NIGHT_START = os.getenv("POWER_NIGHT_START", "02:00")
DEFAULT_NIGHT_END = os.getenv("POWER_NIGHT_END", "04:00")
DEFAULT_MIN_NIGHT_KW = float(os.getenv("POWER_MIN_NIGHT_KW", "1.0"))
DEFAULT_NIGHT_MULTIPLIER = float(os.getenv("POWER_NIGHT_MULTIPLIER", "2.0"))
DEFAULT_ALERT_WINDOW_START = os.getenv("POWER_ALERT_WINDOW_START", "00:00")
DEFAULT_ALERT_WINDOW_END = os.getenv("POWER_ALERT_WINDOW_END", "05:00")
DEFAULT_ALERT_MIN_KW = float(os.getenv("POWER_ALERT_MIN_KW", "1.2"))
DEFAULT_ALERT_MULTIPLIER = float(os.getenv("POWER_ALERT_MULTIPLIER", "1.5"))
DEFAULT_ALERT_JUMP_KW = float(os.getenv("POWER_ALERT_JUMP_KW", "0.75"))
DEFAULT_CLI_OUTPUT = "usage_report.csv"
DEFAULT_APP_SECRET = "local-power-data-only"
DEFAULT_STRIPE_API_VERSION = "2026-02-25.clover"
DEFAULT_OWNER_FREE_PLAY_PROMOTION_CODE = "HEW-OWNER-100"
DEFAULT_OWNER_FREE_PLAY_MAX_REDEMPTIONS = 3
DEFAULT_OWNER_FREE_PLAY_VALID_DAYS = 30
OWNER_FREE_PLAY_COUPON_NAME = "Owner free-play code"
OWNER_FREE_PLAY_PURPOSE = "controlled-free-play"
OWNER_FREE_PLAY_PROJECT = "home-energy-watch"
DEFAULT_INPUT_DIR = Path(os.getenv("POWER_INPUT_DIR", "/data/input"))
DEFAULT_OUTPUT_DIR = Path(os.getenv("POWER_OUTPUT_DIR", "/data/output"))
DEFAULT_DB_PATH = Path(os.getenv("POWER_DB_PATH", str(DEFAULT_OUTPUT_DIR / "power-history.db")))
DEFAULT_DATABASE_URL = (os.getenv("POWER_DATABASE_URL") or os.getenv("DATABASE_URL") or "").strip()
MAX_UPLOAD_BYTES = int(os.getenv("POWER_MAX_UPLOAD_MB", "100")) * 1024 * 1024
MAX_EXPORT_REPORT_BYTES = int(os.getenv("POWER_MAX_EXPORT_REPORT_MB", "25")) * 1024 * 1024
ALLOWED_SUFFIXES = {".xml", ".csv"}
STAFF_ROLES = ("Owner", "Admin", "Commissioner", "Analyst", "Investigator")
# Owner runs the business; Admins run the staff desk; Commissioners only review.
STAFF_ADMIN_ROLES = ("Owner", "Admin")
OWNER_EMAIL = "shawn@epistemiccognition.com"
OWNER_FULL_NAME = "Shawn Lawyer"
INVITE_EXPIRY_DAYS = 7
AUTH_RATE_LIMIT_WINDOW_SECONDS = 15 * 60
AUTH_RATE_LIMIT_MAX_ATTEMPTS = 5
AUTH_RATE_LIMIT_BLOCK_SECONDS = 15 * 60
EMAIL_VERIFICATION_EXPIRY_HOURS = 24
PASSWORD_RESET_EXPIRY_MINUTES = 30
MFA_ENROLLMENT_EXPIRY_MINUTES = 15
MFA_CHALLENGE_EXPIRY_MINUTES = 5
MFA_RECOVERY_CODE_COUNT = 10
MFA_RECOVERY_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
MFA_ISSUER = "Home Energy Watch"
PASSKEY_ISSUER = "Home Energy Watch"
PASSKEY_USER_KINDS = ("staff", "customer")
PASSKEY_SESSION_KEY_PREFIX = "pending_passkey_"
PASSKEY_USER_VERIFICATION = UserVerificationRequirement.PREFERRED
# Staff passkeys stand in for the authenticator app, so the device must verify
# the person (PIN or biometric); a bare security-key tap is not enough.
STAFF_PASSKEY_USER_VERIFICATION = UserVerificationRequirement.REQUIRED


def passkey_user_verification(kind: str) -> UserVerificationRequirement:
    return STAFF_PASSKEY_USER_VERIFICATION if kind == "staff" else PASSKEY_USER_VERIFICATION
CUSTOMER_AUTH_TOKEN_PURPOSES = ("verify_email", "password_reset", "login")
STAFF_AUTH_TOKEN_PURPOSES = ("password_reset", "login")
LOGIN_TOKEN_EXPIRY_MINUTES = 15
# One sign-in link is emailed to an address in this long, however many times it is asked for.
SIGN_IN_LINK_SECONDS = 10 * 60
EMAIL_OUTBOX: list[dict[str, str]] = []
CUSTOMER_ACCESS_LEVELS = ("Viewer", "Manager")
APP_LOGGER_NAME = "home_energy_watch"
FLAGGED_INTERVAL_CAVEAT = "Flagged intervals are prompts for review, not proof of theft, tampering, or a billing error."
HOUSEHOLD_ASSISTANT_MAX_QUESTION_CHARS = 2000
HOUSEHOLD_ASSISTANT_RATE_LIMIT = 20
HOUSEHOLD_ASSISTANT_RATE_WINDOW_SECONDS = 60 * 60
# The equipment description helper can call a paid model, so it has the same hourly limit.
EQUIPMENT_PROPOSAL_MAX_STATEMENT_CHARS = 4000
EQUIPMENT_PROPOSAL_RATE_LIMIT = 20
EQUIPMENT_PROPOSAL_RATE_WINDOW_SECONDS = 60 * 60
# Passkey sign-in starts: enough for a household behind one address, too few to probe with.
PASSKEY_START_LIMIT_PER_ADDRESS = 30
PASSKEY_START_LIMIT_PER_EMAIL = 30
PASSKEY_START_WINDOW_SECONDS = 10 * 60
# Guesses at an authenticator code or password by someone already signed in.
STAFF_CONFIRMATION_ATTEMPTS = 5
STAFF_CONFIRMATION_WINDOW_SECONDS = 15 * 60
CUSTOMER_DATA_EXPORT_LIMIT = 5
CUSTOMER_DATA_EXPORT_WINDOW_SECONDS = 10 * 60


def get_application_log_level() -> int:
    configured = (os.getenv("POWER_LOG_LEVEL") or "INFO").strip().upper()
    return getattr(logging, configured, logging.INFO)


def get_application_log_format() -> str:
    configured = (os.getenv("POWER_LOG_FORMAT") or "").strip().lower()
    if configured in {"json", "text"}:
        return configured
    return "json" if is_production_environment() else "text"


def configure_application_logging() -> None:
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        logging.basicConfig(level=get_application_log_level(), format="%(message)s")
    root_logger.setLevel(get_application_log_level())
    logging.getLogger(APP_LOGGER_NAME).setLevel(get_application_log_level())


def get_application_logger() -> logging.Logger:
    return logging.getLogger(APP_LOGGER_NAME)


def summarize_request_route() -> str:
    if not has_request_context():
        return ""
    if request.url_rule is not None:
        return str(request.url_rule.rule)
    if request.endpoint:
        return str(request.endpoint)
    return request.path


def summarize_request_actor() -> str:
    if session.get("staff_user_id") is not None:
        return "staff"
    if session.get("customer_user_id") is not None:
        return "customer"
    return "anonymous"


def emit_application_log(event: str, **fields: object) -> None:
    record = {"event": event, **fields}
    if get_application_log_format() == "json":
        message = json.dumps(record, sort_keys=True, separators=(",", ":"))
    else:
        message = " ".join(f"{key}={value}" for key, value in record.items())
    get_application_logger().info(message)


GENERIC_ERROR_MESSAGE = "Something went wrong. Please try again or contact support."


def log_handled_exception(event: str, exc: BaseException) -> None:
    payload = {
        "event": event,
        "exception_type": exc.__class__.__name__,
        "request_id": str(getattr(g, "request_id", "") or "") if has_request_context() else "",
    }
    get_application_logger().error(
        json.dumps(payload, sort_keys=True, separators=(",", ":")),
        exc_info=(type(exc), exc, exc.__traceback__),
    )


USER_FACING_EXCEPTION_TYPES = (ValueError, PermissionError, FileNotFoundError)


def user_facing_error_message(exc: BaseException, event: str = "request.handled_error") -> str:
    """Return validation messages as-is; log anything unexpected and return a generic message."""
    if isinstance(exc, USER_FACING_EXCEPTION_TYPES):
        return str(exc)
    log_handled_exception(event, exc)
    return GENERIC_ERROR_MESSAGE


ENERGY_COMPANY_GROUPS = (
    {
        "label": "North Carolina: regulated electric companies",
        "companies": (
            "Duke Energy Carolinas, LLC",
            "Duke Energy Progress, LLC",
            "Dominion Energy North Carolina",
            "New River Light and Power Company",
            "Western Carolina University Power",
        ),
    },
    {
        "label": "North Carolina: electric cooperatives",
        "companies": (
            "Haywood EMC",
            "PITT & GREENE EMC",
            "EDGECOMBE-MARTIN EMC",
            "FOUR COUNTY EMC",
            "BLUE RIDGE EMC",
            "RUTHERFORD EMC",
            "ROANOKE EMC",
            "MECKLENBURG EMC",
            "PIEDMONT EMC",
            "HALIFAX EMC",
            "BROAD RIVER EMC",
            "PEE DEE EMC",
            "RANDOLPH EMC",
            "UNION EMC",
            "BRUNSWICK EMC",
            "JONES-ONSLOW EMC",
            "FRENCH BROAD EMC",
            "WAKE EMC",
            "SURRY-YADKIN EMC",
            "TRI-COUNTY EMC",
            "LUMBEE RIVER EMC",
            "Mountain EMC",
            "SOUTH RIVER EMC",
            "CARTERET-CRAVEN EMC",
            "CENTRAL EMC",
            "Tri-State EMC",
            "TIDELAND EMC",
            "CAPE HATTERAS EMC",
            "ALBEMARLE EMC",
            "North Carolina EMC",
            "Blue Ridge Mountain EMC - Georgia",
            "ENERGYUNITED EMC",
        ),
    },
    {
        "label": "North Carolina: public power",
        "companies": (
            "City of Albemarle",
            "Town of Apex",
            "Town of Ayden",
            "Town of Belhaven",
            "Town of Benson",
            "Town of Black Creek",
            "Town of Bostic",
            "City of Cherryville",
            "Town of Clayton",
            "City of Concord",
            "Town of Cornelius",
            "Dallas Electric Department",
            "Town of Drexel",
            "Town of Edenton",
            "City of Elizabeth City",
            "Town of Enfield",
            "Town of Farmville",
            "Fayetteville Public Works Commission",
            "Town of Forest City",
            "Town of Fountain",
            "Town of Fremont",
            "City of Gastonia",
            "Town of Granite Falls",
            "Greenville Utilities Commission",
            "Town of Hamilton",
            "Town of Hertford",
            "City of High Point",
            "Highlands Municipal Plant",
            "Town of Hobgood",
            "Town of Hookerton",
            "Town of Huntersville",
            "City of Kings Mountain",
            "City of Kinston",
            "Town of La Grange",
            "Town of Landis",
            "City of Laurinburg",
            "City of Lexington",
            "City of Lincolnton",
            "Town of Louisburg",
            "Town of Lucama",
            "City of Lumberton",
            "Town of Macclesfield",
            "Town of Maiden",
            "City of Monroe",
            "City of Morganton",
            "City of Murphy",
            "City of New Bern",
            "City of Newton",
            "Town of Oak City",
            "Town of Pikeville",
            "Town of Pinetops",
            "Pineville Electric Co.",
            "Town of Red Springs",
            "City of Robersonville",
            "City of Rocky Mount",
            "Town of Scotland Neck",
            "Town of Selma",
            "Town of Sharpsburg",
            "City of Shelby",
            "Town of Smithfield",
            "City of Southport",
            "Town of Stantonsburg",
            "City of Statesville",
            "Town of Tarboro",
            "Town of Wake Forest",
            "Town of Walstonburg",
            "City of Washington",
            "Town of Waynesville",
            "Wilson Energy",
            "Town of Windsor",
            "Town of Winterville",
            "University of North Carolina, Charlotte",
            "North Carolina State University",
        ),
    },
    {
        "label": "North Carolina: other",
        "companies": (
            "Other North Carolina electric provider",
        ),
    },
)
ARCGIS_GEOCODER_URL = "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates"
# Nationwide retail service territories (EIA/HIFLD data, hosted by Pacific Northwest National Laboratory).
US_ELECTRIC_SERVICE_LAYER = {
    "url": "https://eedgis.pnnl.gov/arcgis/rest/services/Hosted/Electric_Service_Territories/FeatureServer/0/query",
    "owner_field": "name",
    "utility_id_field": "id",
    "holding_company_field": "holding_co",
}
NC_ELECTRIC_SERVICE_LAYERS = (
    {
        "url": "https://services1.arcgis.com/5xTVQvyyE1FPIlHH/arcgis/rest/services/Electric_Utilities/FeatureServer/0/query",
        "owner_field": "OWNER",
        "utility_id_field": "EIA_UTILIT",
    },
    {
        "url": "https://services1.arcgis.com/5xTVQvyyE1FPIlHH/arcgis/rest/services/Electric_Utilities/FeatureServer/1/query",
        "owner_field": "OWNER",
        "utility_id_field": "EIA_UTILIT",
    },
    {
        "url": "https://services1.arcgis.com/5xTVQvyyE1FPIlHH/arcgis/rest/services/Electric_Utilities/FeatureServer/2/query",
        "owner_field": "OWNER_1",
        "utility_id_field": "EIA_UTIL_1",
    },
)
ENERGY_COMPANY_BY_EIA_ID = {
    "19876": "Dominion Energy North Carolina",
    "5416": "Duke Energy Carolinas, LLC",
    "3046": "Duke Energy Progress, LLC",
    "13482": "New River Light and Power Company",
    "6235": "Fayetteville Public Works Commission",
    "7639": "Greenville Utilities Commission",
    "20785": "Wilson Energy",
}
DUKE_USAGE_DETAILS_URL = "https://www.duke-energy.com/my-account/usage?tab=day"
DUKE_OAUTH_HELPER_DOWNLOAD_URL = (
    "https://github.com/hunterjm/aiodukeenergy/releases/latest/download/chrome-extension.zip"
)
DUKE_OAUTH_HELPER_SOURCE_URL = "https://github.com/hunterjm/aiodukeenergy"
DUKE_OAUTH_ACCESS_METHOD = "duke_oauth"
DUKE_OAUTH_CONNECTION_LABEL = "Duke automatic feed"
DUKE_OAUTH_PENDING_SESSION_KEY = "pending_duke_oauth"
DUKE_OAUTH_EXPIRY_MINUTES = 10
DUKE_SYNC_LOOKBACK_DAYS = 30
GREEN_BUTTON_CONNECT_URL = "https://www.greenbuttonalliance.org/green-button-connect-my-data-cmd"
GREEN_BUTTON_DOWNLOAD_URL = "https://www.greenbuttonalliance.org/green-button-download-my-data-dmd"
XCEL_GREEN_BUTTON_APPLICATION_URL = "https://myenergy.xcelenergy.com/greenbutton/green-vendor"
XCEL_MY_ACCOUNT_URL = "https://myenergy.xcelenergy.com/"
NCUC_DATA_ACCESS_ORDER_URL = "https://starw1.ncuc.gov/NCUC/ViewFile.aspx?Id=b18eb0c3-6968-47d0-adbf-9f1b6ea8f680"
UTILITY_ACCESS_GUIDES = (
    {
        "id": "duke_download",
        "name": "Download your Duke history",
        "status": "Works now",
        "summary": "Open Duke's Usage Details page, then use Quick Links to download your data and upload the file here.",
        "action_label": "Open Duke Usage Details",
        "action_url": DUKE_USAGE_DETAILS_URL,
        "secondary_label": "About Green Button files",
        "secondary_url": GREEN_BUTTON_DOWNLOAD_URL,
    },
    {
        "id": "green_button_connect",
        "name": "Green Button customer connection",
        "status": "Ready when Duke opens access",
        "summary": "This is the clean long-term path: the customer approves Home Energy Watch, the utility sends usage history, and the customer can revoke access.",
        "action_label": "See the Green Button connection standard",
        "action_url": GREEN_BUTTON_CONNECT_URL,
        "secondary_label": "",
        "secondary_url": "",
    },
    {
        "id": "xcel_download",
        "name": "Bring in your Xcel Energy history",
        "status": "Works now",
        "summary": "In Xcel Energy My Account, use Green Button Download My Data to save your usage file, then upload the Green Button XML from History. Home Energy Watch accepts the standard Green Button format and keeps overlapping readings from replacing older records.",
        "action_label": "Open Xcel My Account",
        "action_url": XCEL_MY_ACCOUNT_URL,
        "secondary_label": "Open Xcel provider registration",
        "secondary_url": XCEL_GREEN_BUTTON_APPLICATION_URL,
    },
    {
        "id": "ncuc_data_access",
        "name": "North Carolina data-access track",
        "status": "Watching the rule",
        "summary": "North Carolina has ordered a machine-readable customer data path. Home Energy Watch is built to use that path when the utility registration process is available.",
        "action_label": "Read the NCUC order",
        "action_url": NCUC_DATA_ACCESS_ORDER_URL,
        "secondary_label": "",
        "secondary_url": "",
    },
)

INPUT_DIR = DEFAULT_INPUT_DIR
OUTPUT_DIR = DEFAULT_OUTPUT_DIR
DB_PATH = DEFAULT_DB_PATH
DATABASE_URL = DEFAULT_DATABASE_URL
# Where rows from before accounts existed are filed. Never created for any other reason.
LEGACY_ACCOUNT_NUMBER = "primary"
SCHEMA_READY_TARGETS: set[str] = set()
POSTGRES_SCHEMA_LOCK_KEY = 104251906
POSTGRES_AUDIT_LOCK_KEY = 104251907
POSTGRES_STAFF_LOCK_KEY = 104251908
COMPARE_MAJOR_DELTA_KWH_PCT = 15.0
COMPARE_MAJOR_DELTA_BASELINE_KW = 0.25
COMPARE_MAJOR_DELTA_FLAGGED_NIGHTS = 2
WEATHER_HEAT_HIGH_F = float(os.getenv("POWER_WEATHER_HEAT_HIGH_F", "90"))
WEATHER_HEAT_APPARENT_F = float(os.getenv("POWER_WEATHER_HEAT_APPARENT_F", "95"))
WEATHER_HEAT_LOW_F = float(os.getenv("POWER_WEATHER_HEAT_LOW_F", "75"))
WEATHER_COLD_LOW_F = float(os.getenv("POWER_WEATHER_COLD_LOW_F", "32"))
WEATHER_COLD_HIGH_F = float(os.getenv("POWER_WEATHER_COLD_HIGH_F", "45"))
WEATHER_STORM_PRECIP_IN = float(os.getenv("POWER_WEATHER_STORM_PRECIP_IN", "0.5"))
WEATHER_STORM_WIND_MPH = float(os.getenv("POWER_WEATHER_STORM_WIND_MPH", "25"))
BILLING_PLAN_DEFINITIONS = (
    {
        "id": "home-monthly",
        "name": "Home Watch Monthly",
        "price_label": "$9.99 / month",
        "unit_amount": 999,
        "billing_interval": "month",
        "account_limit": 1,
        "offered": True,
        "featured": False,
        "checkout_supported": True,
        "stripe_price_env": "STRIPE_PRICE_HOME_MONTHLY",
        "summary": "For one electric account, billed every month. Cancel any time.",
        "feature_labels": (
            "Usage analytics",
            "Overnight baseline",
            "Anomaly detection",
            "Appliance and weather insights",
            "Unlimited saved reports",
        ),
    },
    {
        "id": "home",
        "name": "Home Watch Yearly",
        "price_label": "$99.99 / year",
        "unit_amount": 9999,
        "billing_interval": "year",
        "account_limit": 1,
        "offered": True,
        "featured": True,
        "badge": "Best value",
        "checkout_supported": True,
        "stripe_price_env": "STRIPE_PRICE_HOME",
        "summary": "For one electric account, billed once a year. Save $19.89 compared with monthly.",
        "feature_labels": (
            "Usage analytics",
            "Overnight baseline",
            "Anomaly detection",
            "Appliance and weather insights",
            "Unlimited saved reports",
        ),
    },
)
DEFAULT_BILLING_PLAN_ID = "home"
LEGACY_BILLING_PLAN_ALIASES = {"review": "home", "agency": "home"}


COMMISSION_REGISTRY_SEED = commission_directory.ENTRIES
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_LONG_CACHE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".avif", ".svg", ".ico", ".woff2")
DEFAULT_SHARE_IMAGE = (
    "social/home-energy-watch-share.jpg",
    1200,
    630,
    "Home Energy Watch: see the pattern behind your electric bill.",
)
# Advertising images offered on /press. Each has a full-size download and a 720px preview.
PRESS_IMAGES = (
    {"slug": "ad-electric-bill-birthday", "title": "The birthday surprise",
     "line": "Surprise! And it's not even your birthday.",
     "alt": "A woman at her kitchen table reading an electric bill with a surprised look."},
    {"slug": "ad-attic-space-program", "title": "The attic space program",
     "line": "You took your son to the Air and Space Museum. Now your electric bill is funding the space program.",
     "alt": "A house cross-section with a brightly lit attic workshop above a father checking his phone."},
    {"slug": "ad-neighbor-air-conditioner", "title": "The generous neighbor",
     "line": "Feeling generous? Your neighbors may be staying cooler than you are.",
     "alt": "A woman looking toward a neighbor relaxing on his porch beside an air conditioner."},
    {"slug": "ad-neighbor-ev-charging", "title": "The neighbor's electric car",
     "line": "Your neighbor thought an electric car would be cheap to charge.",
     "alt": "A man at his window watching a neighbor plug an electric car into the outside of his house."},
    {"slug": "ad-village-homeenergywatch", "title": "The village",
     "line": "You didn't realize you were powering the village that popped up behind your house.",
     "alt": "A woman on her back deck looking at a lit-up village of small cabins behind her house."},
    {"slug": "ad-magnifying-glass-pattern", "title": "The magnifying glass",
     "line": "Your house isn't mysterious. It's just very good at hiding the evidence.",
     "alt": "A friendly magnifying glass examining a house at dusk, with energy lines flowing from it."},
    {"slug": "attic-energy-use", "title": "The attic",
     "line": "What changed while the house was asleep?",
     "alt": "A house cross-section with a busy attic workshop and a puzzled homeowner downstairs."},
)
REFERRAL_POST_TAIL = (
    "Home Energy Watch turns your utility's readings into a clear record of your home's energy use. "
    "(Referral link: I may earn a commission.)"
)
# Approved artwork partners may post. The wording is fixed so every post stays accurate.
REFERRAL_ART = tuple(
    {
        "slug": image["slug"].removeprefix("ad-"),
        "title": image["title"],
        "line": image["line"],
        "alt": image["alt"],
        "image": f"press/{image['slug']}.jpg",
        "preview": f"press/{image['slug']}-720.jpg",
        "width": 1254,
        "height": 1254,
    }
    for image in PRESS_IMAGES
) + (
    {
        "slug": "share-card",
        "title": "See the pattern behind your bill",
        "line": "See the pattern behind your electric bill.",
        "alt": "Home Energy Watch: see the pattern behind your electric bill.",
        "image": "social/home-energy-watch-share.jpg",
        "preview": "social/home-energy-watch-share.jpg",
        "width": 1200,
        "height": 630,
    },
)
SUPPORT_EMAIL = os.getenv("POWER_SUPPORT_EMAIL", "support@homeenergywatch.com")
DEFAULT_MARKETING_HOSTS = ("homeenergywatch.com", "www.homeenergywatch.com")
DEFAULT_APP_HOSTS = ("app.homeenergywatch.com",)
CURRENT_TERMS_VERSION = "2026-07-21"
CURRENT_PRIVACY_VERSION = "2026-12-09"
CURRENT_UTILITY_AUTHORIZATION_VERSION = "2026-07-21"
UTILITY_AUTHORIZATION_SCOPE = (
    "Import, store, analyze, compare, and report electricity usage for this account."
)


class DatabaseConnection:
    def __init__(self, raw_connection: Any, kind: str, target_label: str) -> None:
        self._raw_connection = raw_connection
        self.kind = kind
        self.target_label = target_label

    def __enter__(self) -> "DatabaseConnection":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            self._raw_connection.commit()
        else:
            self._raw_connection.rollback()
        self._raw_connection.close()
        return False

    def _translate_query(self, query: str) -> str:
        if self.kind == "postgres":
            # Escape literal percent signs first (for example LIKE 'prefix_%'), then
            # turn SQLite-style ? placeholders into psycopg's %s.
            return query.replace("%", "%%").replace("?", "%s")
        return query

    def execute(self, query: str, params: tuple | list | None = None):
        cursor = self._raw_connection.cursor()
        cursor.execute(self._translate_query(query), params or ())
        return cursor

    def executemany(self, query: str, seq_of_params):
        cursor = self._raw_connection.cursor()
        cursor.executemany(self._translate_query(query), seq_of_params)
        return cursor

    def copy_rows(self, table: str, columns: tuple[str, ...], rows: list[tuple]) -> None:
        """Add many rows to one table in a single round trip. Names come from code, never from a request."""
        if not rows:
            return
        if self.kind == "postgres":
            with self._raw_connection.cursor() as cursor:
                with cursor.copy(f"COPY {table} ({', '.join(columns)}) FROM STDIN") as copy:
                    for row in rows:
                        copy.write_row(row)
            return
        placeholders = ", ".join("?" for _ in columns)
        self._raw_connection.executemany(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})", rows)

    def commit(self) -> None:
        self._raw_connection.commit()

    def rollback(self) -> None:
        self._raw_connection.rollback()

    def close(self) -> None:
        self._raw_connection.close()


def normalize_database_url(value: str | None) -> str:
    normalized = (value or "").strip()
    if normalized.startswith("postgres://"):
        return "postgresql://" + normalized[len("postgres://") :]
    return normalized


def sqlite_path_from_url(database_url: str) -> Path:
    parsed = urlsplit(database_url)
    path_text = unquote(parsed.path or "")
    if not path_text:
        raise ValueError("Use a file path when POWER_DATABASE_URL points at SQLite.")
    if parsed.netloc:
        path_text = f"//{parsed.netloc}{path_text}"
    return Path(path_text)


def redact_database_url(database_url: str) -> str:
    parsed = urlsplit(database_url)
    hostname = parsed.hostname or "localhost"
    port = f":{parsed.port}" if parsed.port else ""
    user = f"{parsed.username}@" if parsed.username else ""
    path = parsed.path or ""
    return f"{parsed.scheme}://{user}{hostname}{port}{path}"


def get_database_settings() -> dict[str, Any]:
    database_url = normalize_database_url(os.getenv("POWER_DATABASE_URL") or os.getenv("DATABASE_URL") or DATABASE_URL)
    if not database_url:
        return {
            "kind": "sqlite",
            "path": DB_PATH,
            "target_label": DB_PATH.as_posix(),
        }

    if database_url.startswith("sqlite:///"):
        sqlite_path = sqlite_path_from_url(database_url)
        return {
            "kind": "sqlite",
            "path": sqlite_path,
            "target_label": sqlite_path.as_posix(),
        }

    if database_url.startswith("postgresql://"):
        return {
            "kind": "postgres",
            "dsn": database_url,
            "target_label": redact_database_url(database_url),
        }

    raise ValueError("POWER_DATABASE_URL must use sqlite:/// or postgresql://.")


def build_database_status() -> dict[str, str]:
    settings = get_database_settings()
    return {
        "database_backend": str(settings["kind"]),
        "database_target": str(settings["target_label"]),
    }


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Analyze Green Button or Duke-style interval XML for unusual overnight load."
    )
    parser.add_argument("--input", "-i", help="Path to a Green Button or Duke interval XML file")
    parser.add_argument(
        "--compare-to",
        help="Optional second Duke interval XML file to compare against --input",
    )
    parser.add_argument(
        "--output",
        "-o",
        default=DEFAULT_CLI_OUTPUT,
        help="Path to save the single-file CSV report or compare artifact",
    )
    parser.add_argument("--tz", default=DEFAULT_TZ, help="Timezone for interpreting timestamps")
    parser.add_argument(
        "--account-number",
        help="Saved account number to use when adding cached weather context to single-file exports",
    )
    parser.add_argument("--night-start", type=str, default=DEFAULT_NIGHT_START, help="Night window start (HH:MM)")
    parser.add_argument("--night-end", type=str, default=DEFAULT_NIGHT_END, help="Night window end (HH:MM)")
    parser.add_argument(
        "--min-night-kw",
        type=float,
        default=DEFAULT_MIN_NIGHT_KW,
        help="Minimum average kW at night to flag a day",
    )
    parser.add_argument(
        "--night-multiplier",
        type=float,
        default=DEFAULT_NIGHT_MULTIPLIER,
        help="Flag a day when night average kW exceeds baseline times this multiplier",
    )
    parser.add_argument("--serve", action="store_true", help="Run the local web app instead of a one-shot report")
    parser.add_argument(
        "--sync-utilities",
        action="store_true",
        help="Sync saved utility connections once and exit",
    )
    parser.add_argument("--send-affiliate-statements", action="store_true",
                        help="Email each affiliate last month's statement once (safe to run again) and exit")
    parser.add_argument("--statement-month", metavar="YYYY-MM", help="Month for --send-affiliate-statements (default: last month)")
    parser.add_argument("--run-import", metavar="ID",
                        help="Carry one usage-file import through to the end, then exit. Started by the web app for each upload.")
    parser.add_argument("--finish-imports", action="store_true",
                        help="Carry every unfinished usage-file import through to the end, then exit.")
    parser.add_argument("--send-usage-alerts", action="store_true",
                        help="Email the usage and missing-data alerts customers asked for (safe to run again) and exit")
    parser.add_argument("--finish-paid-signups", action="store_true",
                        help="Finish paid sign-ups whose account was never created (safe to run again) and exit")
    parser.add_argument("--audit-chain-report", action="store_true",
                        help="Print a read-only audit integrity evidence report (JSON) and exit")
    parser.add_argument("--audit-mark-removals", metavar="REASON",
                        help="Record signed markers for deliberately removed audit events (dry run unless --confirm-audit-removals)")
    parser.add_argument("--confirm-audit-removals", action="store_true",
                        help="Write the markers found by --audit-mark-removals")
    parser.add_argument(
        "--xcel-check-service",
        action="store_true",
        help="Validate Xcel client credentials (ApplicationInformation, ReadServiceStatus) without customer data",
    )
    parser.add_argument(
        "--xcel-process-queue",
        action="store_true",
        help="Fetch data for queued Xcel notifications and exit",
    )
    parser.add_argument(
        "--ensure-owner-free-play-code",
        action="store_true",
        help="Find or create the bounded owner promotion code for Stripe Checkout testing",
    )
    parser.add_argument(
        "--promotion-code",
        default=DEFAULT_OWNER_FREE_PLAY_PROMOTION_CODE,
        help="Customer-facing promotion code to reuse or create with --ensure-owner-free-play-code",
    )
    parser.add_argument(
        "--promotion-max-redemptions",
        type=int,
        default=DEFAULT_OWNER_FREE_PLAY_MAX_REDEMPTIONS,
        help="Maximum successful redemptions for a created owner promotion code",
    )
    parser.add_argument(
        "--promotion-valid-days",
        type=int,
        default=DEFAULT_OWNER_FREE_PLAY_VALID_DAYS,
        help="Days until expiration for a created owner promotion code",
    )
    parser.add_argument(
        "--reseal-secrets",
        action="store_true",
        help="Re-encrypt all sealed secrets with the first POWER_DATA_ENCRYPTION_KEY and exit",
    )
    parser.add_argument("--list-accounts", action="store_true", help="Print every account with its address, emails, billing and readings, then exit")
    parser.add_argument("--placeholder-account-report", action="store_true", help="Print what, if anything, is filed under the old blank \"primary\" account, then exit")
    parser.add_argument("--purge-accounts", nargs="+", metavar="ACCOUNT_NUMBER", help="Permanently delete these accounts (dry run unless --confirm-purge)")
    parser.add_argument("--purge-all-except", nargs="*", metavar="ACCOUNT_NUMBER", help="Purge every account except these, skipping paid, held or data-bearing accounts (dry run unless --confirm-purge)")
    parser.add_argument("--keep-email", action="append", default=[], metavar="EMAIL", help="With --purge-all-except: also keep every account this sign-in can reach")
    parser.add_argument("--confirm-purge", action="store_true", help="Actually delete the accounts named by --purge-accounts")
    parser.add_argument("--host", default="0.0.0.0", help="Web host to bind when using --serve")
    parser.add_argument("--port", type=int, default=8000, help="Web port to bind when using --serve")
    return parser


def ensure_data_dirs() -> None:
    INPUT_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def is_safe_local_path(value: str | None) -> bool:
    """True only for same-site paths like "/account?x=1".

    Browsers treat a backslash like a forward slash, so "/\\evil.example" would
    otherwise slip past a simple "starts with one slash" check and leave the site.
    """
    candidate = str(value or "")
    if not candidate.startswith("/") or candidate.startswith("//"):
        return False
    if "\\" in candidate or any(ord(char) < 32 or ord(char) == 127 for char in candidate):
        return False
    parts = urlsplit(candidate)
    return not parts.scheme and not parts.netloc


def normalize_account_number(value: str | None) -> str:
    """Trim an account number. Blank stays blank: no account is ever assumed or made up."""
    return (value or "").strip()


def clean_account_number(value: str | None) -> str:
    return clean_form_text(value, "electric account number", max_length=100, required=True)


def clean_meter_value(value: str | None) -> str | None:
    return clean_form_text(value, "meter value", max_length=100)


def normalize_optional_date(value: str | None) -> str | None:
    normalized = (value or "").strip()
    if not normalized:
        return None
    try:
        return ddate.fromisoformat(normalized).isoformat()
    except ValueError as exc:
        raise ValueError("Choose a valid baseline date.") from exc


def clean_baseline_date(value: str | None) -> str | None:
    normalized = normalize_optional_date(value)
    if normalized and ddate.fromisoformat(normalized) > ddate.today():
        raise ValueError("Choose a reference day that is not in the future.")
    return normalized


def timestamp_now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def ensure_equipment_history_table(conn: DatabaseConnection) -> None:
    id_type = "BIGSERIAL" if conn.kind == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    primary_key = "PRIMARY KEY" if conn.kind == "postgres" else ""
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS account_equipment_history (
            id {id_type} {primary_key},
            account_id {'BIGINT' if conn.kind == 'postgres' else 'INTEGER'} NOT NULL,
            category TEXT NOT NULL,
            label TEXT NOT NULL,
            manufacturer TEXT,
            model TEXT,
            fuel_type TEXT NOT NULL DEFAULT 'electric',
            watts_each {'DOUBLE PRECISION' if conn.kind == 'postgres' else 'REAL'} NOT NULL,
            quantity INTEGER NOT NULL DEFAULT 1,
            duty_cycle {'DOUBLE PRECISION' if conn.kind == 'postgres' else 'REAL'} NOT NULL DEFAULT 1.0,
            annual_hours {'DOUBLE PRECISION' if conn.kind == 'postgres' else 'REAL'} NOT NULL DEFAULT 8760.0,
            active_from TEXT NOT NULL,
            active_until TEXT,
            season_start TEXT,
            season_end TEXT,
            notes TEXT,
            source TEXT NOT NULL DEFAULT 'user',
            confidence TEXT NOT NULL DEFAULT 'user_reported',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_account_equipment_history_account_dates "
        "ON account_equipment_history (account_id, active_from, active_until)"
    )
    id_type = "BIGSERIAL" if conn.kind == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    primary_key = "PRIMARY KEY" if conn.kind == "postgres" else ""
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS household_assistant_interactions (
            id {id_type} {primary_key},
            account_id {'BIGINT' if conn.kind == 'postgres' else 'INTEGER'} NOT NULL,
            customer_user_id {'BIGINT' if conn.kind == 'postgres' else 'INTEGER'},
            question TEXT NOT NULL,
            question_date TEXT,
            answer TEXT NOT NULL,
            used_bedrock INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_household_assistant_interactions_account "
        "ON household_assistant_interactions (account_id, created_at)"
    )


def ensure_database() -> None:
    ensure_data_dirs()
    with get_db_connection(ensure_schema=False) as conn:
        ensure_schema_ready(conn)


def ensure_schema_ready(conn: DatabaseConnection) -> None:
    target_label = str(conn.target_label)
    if target_label in SCHEMA_READY_TARGETS:
        return
    try:
        if conn.kind == "postgres":
            conn.execute("SELECT pg_advisory_xact_lock(?)", (POSTGRES_SCHEMA_LOCK_KEY,))
        migrate_database(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    SCHEMA_READY_TARGETS.add(target_label)


def ensure_interval_sources(conn: DatabaseConnection) -> None:
    # Backfill once, in the schema transaction. File-level import counts cannot
    # establish which historical duplicate readings a second source supplied.
    if table_columns(conn, "interval_reading_sources"):
        return
    conn.execute("""
        CREATE TABLE interval_reading_sources (
            account_id BIGINT NOT NULL,
            start_epoch BIGINT NOT NULL,
            duration_s INTEGER NOT NULL,
            source_path TEXT NOT NULL,
            asserted_wh DOUBLE PRECISION NOT NULL,
            matches_retained_value INTEGER NOT NULL CHECK (matches_retained_value IN (0, 1)),
            record_kind TEXT NOT NULL CHECK (record_kind IN ('observed_import', 'retained_before_tracking')),
            adapter_id TEXT NOT NULL,
            guarded_connection_id BIGINT,
            first_observed_at TEXT NOT NULL,
            last_observed_at TEXT NOT NULL,
            PRIMARY KEY (account_id, start_epoch, duration_s, source_path, asserted_wh, record_kind),
            FOREIGN KEY (account_id, start_epoch, duration_s)
                REFERENCES interval_readings(account_id, start_epoch, duration_s) ON DELETE CASCADE
        )
    """)
    conn.execute("""
        INSERT INTO interval_reading_sources
            (account_id, start_epoch, duration_s, source_path, asserted_wh,
             matches_retained_value, record_kind, adapter_id, guarded_connection_id,
             first_observed_at, last_observed_at)
        SELECT account_id, start_epoch, duration_s, source_path, wh,
               1, 'retained_before_tracking', '', NULL, imported_at, imported_at
        FROM interval_readings
    """)


def get_db_connection(*, ensure_schema: bool = True) -> DatabaseConnection:
    settings = get_database_settings()
    if settings["kind"] == "postgres":
        if psycopg is None or dict_row is None:
            raise RuntimeError("Install psycopg to use POWER_DATABASE_URL with Postgres.")
        conn = DatabaseConnection(
            psycopg.connect(settings["dsn"], row_factory=dict_row),
            kind="postgres",
            target_label=settings["target_label"],
        )
    else:
        sqlite_path = Path(settings["path"])
        sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        raw_connection = sqlite3.connect(sqlite_path)
        raw_connection.row_factory = sqlite3.Row
        conn = DatabaseConnection(raw_connection, kind="sqlite", target_label=settings["target_label"])
    if ensure_schema and str(settings["target_label"]) not in SCHEMA_READY_TARGETS:
        try:
            ensure_schema_ready(conn)
        except Exception:
            conn.close()
            raise
    return conn


def table_exists(conn: DatabaseConnection, name: str) -> bool:
    if conn.kind == "postgres":
        row = conn.execute(
            """
            SELECT EXISTS (
                SELECT 1
                FROM information_schema.tables
                WHERE table_schema = 'public' AND table_name = ?
            ) AS exists
            """,
            (name,),
        ).fetchone()
        return bool(row["exists"]) if row is not None else False
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def table_columns(conn: DatabaseConnection, name: str) -> set[str]:
    if not table_exists(conn, name):
        return set()
    if conn.kind == "postgres":
        rows = conn.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = ?
            ORDER BY ordinal_position
            """,
            (name,),
        ).fetchall()
        return {
            row["column_name"].decode("utf-8") if isinstance(row["column_name"], bytes) else str(row["column_name"])
            for row in rows
        }
    return {row[1] for row in conn.execute(f"PRAGMA table_info({name})").fetchall()}


def create_customer_billing_table(conn: DatabaseConnection, table_name: str = "customer_billing") -> None:
    numeric_type = "BIGINT" if conn.kind == "postgres" else "INTEGER"
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {table_name} (
            account_id {numeric_type} PRIMARY KEY,
            customer_user_id {numeric_type} NOT NULL,
            plan_id TEXT NOT NULL,
            subscription_status TEXT NOT NULL,
            checkout_session_id TEXT,
            stripe_customer_id TEXT,
            stripe_subscription_id TEXT,
            stripe_payment_intent_id TEXT,
            stripe_payment_reference TEXT,
            stripe_receipt_url TEXT,
            stripe_amount_total {numeric_type},
            stripe_currency TEXT,
            payments_customer_id TEXT,
            payments_order_id TEXT,
            payments_checkout_session_id TEXT,
            payments_receipt_id TEXT,
            current_period_end TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(customer_user_id) REFERENCES customer_users(id),
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )


def ensure_affiliate_tables(conn: DatabaseConnection) -> None:
    numeric_type = "BIGINT" if conn.kind == "postgres" else "INTEGER"
    id_type = "BIGSERIAL PRIMARY KEY" if conn.kind == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS affiliate_accounts (
            id {id_type}, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL, email TEXT NOT NULL,
            commission_percent NUMERIC NOT NULL DEFAULT 10, status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )
    """)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS affiliate_commissions (
            id {id_type}, affiliate_id {numeric_type} NOT NULL, customer_user_id {numeric_type},
            account_id {numeric_type}, stripe_event_id TEXT NOT NULL UNIQUE, stripe_reference TEXT,
            gross_amount {numeric_type} NOT NULL, commission_percent NUMERIC NOT NULL,
            commission_amount {numeric_type} NOT NULL, currency TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            FOREIGN KEY(affiliate_id) REFERENCES affiliate_accounts(id),
            FOREIGN KEY(customer_user_id) REFERENCES customer_users(id),
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_affiliate_commissions_affiliate ON affiliate_commissions (affiliate_id, created_at)")
    affiliate_columns = table_columns(conn, "affiliate_accounts")
    if "payout_method" not in affiliate_columns:
        conn.execute("ALTER TABLE affiliate_accounts ADD COLUMN payout_method TEXT")
    if "payout_destination" not in affiliate_columns:
        conn.execute("ALTER TABLE affiliate_accounts ADD COLUMN payout_destination TEXT")
    if "application_note" not in affiliate_columns:
        conn.execute("ALTER TABLE affiliate_accounts ADD COLUMN application_note TEXT")
    if "approved_at" not in affiliate_columns:
        conn.execute("ALTER TABLE affiliate_accounts ADD COLUMN approved_at TEXT")
    if "approved_by" not in affiliate_columns:
        conn.execute(f"ALTER TABLE affiliate_accounts ADD COLUMN approved_by {numeric_type}")
    if "terms_version" not in affiliate_columns:
        conn.execute("ALTER TABLE affiliate_accounts ADD COLUMN terms_version TEXT")
    if "terms_agreed_at" not in affiliate_columns:
        conn.execute("ALTER TABLE affiliate_accounts ADD COLUMN terms_agreed_at TEXT")
    if "last_statement_month" not in affiliate_columns:
        conn.execute("ALTER TABLE affiliate_accounts ADD COLUMN last_statement_month TEXT")
    if "statement_emails" not in affiliate_columns:
        conn.execute("ALTER TABLE affiliate_accounts ADD COLUMN statement_emails INTEGER NOT NULL DEFAULT 1")
    # Affiliate portal sign-ins are their own identities: never customer or staff logins.
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS affiliate_users (
            id {id_type}, affiliate_id {numeric_type} NOT NULL UNIQUE, username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL, auth_version INTEGER NOT NULL DEFAULT 1,
            failed_attempts INTEGER NOT NULL DEFAULT 0, locked_until TEXT, last_login_at TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            FOREIGN KEY(affiliate_id) REFERENCES affiliate_accounts(id)
        )
    """)
    commission_columns = table_columns(conn, "affiliate_commissions")
    if "source_tag" not in commission_columns:
        conn.execute("ALTER TABLE affiliate_commissions ADD COLUMN source_tag TEXT")
    # Daily click totals per link. Counts only: no visitor details are kept.
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS affiliate_clicks (
            id {id_type}, affiliate_id {numeric_type} NOT NULL, source_tag TEXT NOT NULL DEFAULT '',
            click_date TEXT NOT NULL, clicks {numeric_type} NOT NULL DEFAULT 0,
            UNIQUE(affiliate_id, source_tag, click_date),
            FOREIGN KEY(affiliate_id) REFERENCES affiliate_accounts(id)
        )
    """)
    # Earlier link names keep working after a partner renames their link.
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS affiliate_slug_aliases (
            slug TEXT PRIMARY KEY, affiliate_id {numeric_type} NOT NULL, created_at TEXT NOT NULL,
            FOREIGN KEY(affiliate_id) REFERENCES affiliate_accounts(id)
        )
    """)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS affiliate_tokens (
            id {id_type}, affiliate_id {numeric_type} NOT NULL, purpose TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE, expires_at TEXT NOT NULL, used_at TEXT, created_at TEXT NOT NULL,
            FOREIGN KEY(affiliate_id) REFERENCES affiliate_accounts(id)
        )
    """)
    affiliate_payments.ensure_tables(sys.modules[__name__], conn)
    affiliate_payouts.ensure_tables(sys.modules[__name__], conn)
    signup_recovery.ensure_tables(sys.modules[__name__], conn)
    submit_guard.ensure_tables(sys.modules[__name__], conn)
    billing_support.ensure_tables(sys.modules[__name__], conn)
    ops_queue.ensure_tables(sys.modules[__name__], conn)
    usage_alerts.ensure_tables(sys.modules[__name__], conn)
    day_insight.ensure_tables(sys.modules[__name__], conn)
    breaker_box.ensure_tables(sys.modules[__name__], conn)
    alert_rules.ensure_tables(sys.modules[__name__], conn)
    commission_review.ensure_tables(sys.modules[__name__], conn)
    customer_notes.ensure_columns(sys.modules[__name__], conn)
    home_profile.ensure_columns(sys.modules[__name__], conn)
    history_import.ensure_tables(conn, table_columns)
    equipment_use.ensure_columns(sys.modules[__name__], conn)
    sign_in_codes.ensure_tables(conn)


def list_affiliate_accounts() -> list[dict[str, object]]:
    with get_db_connection() as conn:
        rows = conn.execute("SELECT * FROM affiliate_accounts ORDER BY name, id").fetchall()
        return [dict(row) for row in rows]


def get_affiliate_by_slug(slug: str | None) -> dict[str, object] | None:
    normalized = re.sub(r"[^a-z0-9-]", "", (slug or "").strip().lower())
    if not normalized:
        return None
    with get_db_connection() as conn:
        row = conn.execute("SELECT * FROM affiliate_accounts WHERE slug = ? AND status = 'active'", (normalized,)).fetchone()
        if row is None:
            row = conn.execute(
                """SELECT affiliate_accounts.* FROM affiliate_slug_aliases
                   JOIN affiliate_accounts ON affiliate_accounts.id = affiliate_slug_aliases.affiliate_id
                   WHERE affiliate_slug_aliases.slug = ? AND affiliate_accounts.status = 'active'""",
                (normalized,),
            ).fetchone()
    return dict(row) if row else None


REFERRAL_COOKIE = "hew_ref"
REFERRAL_COOKIE_DAYS = 60
REFERRAL_COOKIE_SALT = "hew-referral-attribution-v1"
REFERRAL_LANDINGS = (("home", "Home page"), ("pricing", "Pricing"), ("signup", "Sign-up form"))
REFERRAL_BOT_PATTERN = re.compile(r"bot|crawl|spider|slurp|preview|facebookexternalhit|embedly|monitor|curl|wget|python-requests|headless", re.IGNORECASE)
AFFILIATE_SLUG_RESERVED = {"admin", "api", "app", "apply", "affiliate", "affiliates", "help", "home", "kit", "login", "pricing", "signup", "support", "staff", "www"}
AFFILIATE_SLUG_ALIAS_LIMIT = 5


def clean_referral_tag(value: object) -> str:
    """A partner's own label for where a link was posted, e.g. 'facebook' or 'flyer'."""
    return re.sub(r"[^a-z0-9-]", "", str(value or "").strip().lower().replace(" ", "-").replace("_", "-"))[:30].strip("-")


def referral_serializer():
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(get_app_secret(), salt=REFERRAL_COOKIE_SALT)


def referral_cookie_domain(host: str | None) -> str | None:
    """Share the referral cookie between the marketing site and the app when they are sibling hosts."""
    normalized = normalize_host(host)
    for marketing_host in get_marketing_hosts():
        parent = marketing_host[4:] if marketing_host.startswith("www.") else marketing_host
        if "." in parent and (normalized == parent or normalized.endswith("." + parent)):
            return "." + parent
    return None


def set_referral_cookie(response, affiliate: dict[str, object], tag: str = ""):
    """Remember the most recent partner link a visitor clicked, for 60 days."""
    response.set_cookie(
        REFERRAL_COOKIE,
        referral_serializer().dumps({"s": str(affiliate["slug"]), "t": tag}),
        max_age=REFERRAL_COOKIE_DAYS * 24 * 60 * 60,
        secure=request.is_secure, httponly=True, samesite="Lax",
        domain=referral_cookie_domain(request.host), path="/",
    )
    return response


def current_referral() -> tuple[str, str]:
    """(partner link name, source label) credited for this visitor, or ('', '')."""
    if not has_request_context():
        return "", ""
    raw = request.cookies.get(REFERRAL_COOKIE)
    if raw:
        try:
            claims = referral_serializer().loads(raw, max_age=REFERRAL_COOKIE_DAYS * 24 * 60 * 60)
            slug = str(claims.get("s") or "")
            if slug:
                return slug, clean_referral_tag(claims.get("t"))
        except Exception:
            pass
    return str(session.get("affiliate_slug") or ""), clean_referral_tag(session.get("affiliate_tag"))


def record_affiliate_click(affiliate_id: int, tag: str = "") -> None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with get_db_connection() as conn:
        conn.execute(
            """INSERT INTO affiliate_clicks (affiliate_id, source_tag, click_date, clicks) VALUES (?, ?, ?, 1)
               ON CONFLICT(affiliate_id, source_tag, click_date) DO UPDATE SET clicks = affiliate_clicks.clicks + 1""",
            (int(affiliate_id), tag, today),
        )
        conn.commit()


def affiliate_click_summary(affiliate_id: int, days: int = 30) -> dict[str, object]:
    since = (datetime.now(timezone.utc) - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    with get_db_connection() as conn:
        rows = conn.execute(
            """SELECT source_tag, SUM(clicks) AS total, SUM(CASE WHEN click_date >= ? THEN clicks ELSE 0 END) AS recent
               FROM affiliate_clicks WHERE affiliate_id = ? GROUP BY source_tag ORDER BY total DESC, source_tag""",
            (since, int(affiliate_id)),
        ).fetchall()
        signups = conn.execute(
            "SELECT COALESCE(source_tag, '') AS source_tag, COUNT(DISTINCT customer_user_id) AS customers FROM affiliate_commissions WHERE affiliate_id = ? GROUP BY COALESCE(source_tag, '')",
            (int(affiliate_id),),
        ).fetchall()
    customers = {str(row["source_tag"] or ""): int(row["customers"] or 0) for row in signups}
    sources = [
        {"tag": str(row["source_tag"] or ""), "label": str(row["source_tag"] or "") or "Main link",
         "total": int(row["total"] or 0), "recent": int(row["recent"] or 0), "customers": customers.pop(str(row["source_tag"] or ""), 0)}
        for row in rows
    ]
    sources += [{"tag": tag, "label": tag or "Main link", "total": 0, "recent": 0, "customers": count} for tag, count in sorted(customers.items())]
    return {"days": days, "total": sum(item["total"] for item in sources), "recent": sum(item["recent"] for item in sources), "sources": sources}


def build_referral_link(base_url: str, slug: str, landing: str = "home", tag: str = "") -> str:
    params = {}
    if landing in ("pricing", "signup"):
        params["to"] = landing
    if tag:
        params["src"] = tag
    return build_absolute_url(base_url, f"/r/{slug}") + (f"?{urlencode(params)}" if params else "")


def rename_affiliate_slug(affiliate_id: int, new_slug: str) -> str:
    """Give a partner the link name they chose. Their earlier names keep working."""
    slug = (new_slug or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{1,38}[a-z0-9])", slug):
        raise ValueError("Use 3 to 40 lowercase letters, numbers or hyphens, starting and ending with a letter or number.")
    if slug in AFFILIATE_SLUG_RESERVED:
        raise ValueError("That name is reserved. Please choose another.")
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        current = conn.execute("SELECT slug FROM affiliate_accounts WHERE id = ?", (int(affiliate_id),)).fetchone()
        if current is None:
            raise ValueError("That affiliate no longer exists.")
        old_slug = str(current["slug"])
        if slug == old_slug:
            return slug
        taken = conn.execute("SELECT id FROM affiliate_accounts WHERE slug = ? AND id <> ?", (slug, int(affiliate_id))).fetchone()
        alias = conn.execute("SELECT affiliate_id FROM affiliate_slug_aliases WHERE slug = ?", (slug,)).fetchone()
        if taken is not None or (alias is not None and int(alias["affiliate_id"]) != int(affiliate_id)):
            raise ValueError("That link name is already taken. Please choose another.")
        used = conn.execute("SELECT COUNT(*) AS total FROM affiliate_slug_aliases WHERE affiliate_id = ?", (int(affiliate_id),)).fetchone()
        if alias is None and int(used["total"] or 0) >= AFFILIATE_SLUG_ALIAS_LIMIT:
            raise ValueError(f"You've changed your link name {AFFILIATE_SLUG_ALIAS_LIMIT} times. Contact {SUPPORT_EMAIL} to change it again.")
        # Going back to an earlier name of your own frees that alias; the name you leave becomes one.
        conn.execute("DELETE FROM affiliate_slug_aliases WHERE slug = ?", (slug,))
        conn.execute("INSERT INTO affiliate_slug_aliases (slug, affiliate_id, created_at) VALUES (?, ?, ?)", (old_slug, int(affiliate_id), timestamp))
        conn.execute("UPDATE affiliate_accounts SET slug = ?, updated_at = ? WHERE id = ?", (slug, timestamp, int(affiliate_id)))
        conn.commit()
    return slug


AFFILIATE_PAYOUT_METHODS = ("", "paypal", "venmo", "other")


def create_affiliate_account(name: str, email: str, slug: str, commission_percent: str, payout_method: str = "", payout_destination: str = "", status: str = "active") -> dict[str, object]:
    if not re.fullmatch(r"[A-Za-z0-9-]{1,60}", (slug or "").strip()):
        raise ValueError("Choose a referral code of up to 60 letters, numbers, or hyphens.")
    normalized_slug = slug.strip().lower()
    percent = clean_number(commission_percent, "referral percentage", minimum=0, maximum=100)
    name = clean_form_text(name, "partner name", max_length=120, required=True)
    payout_method = clean_choice((payout_method or "").strip().lower(), "payout method", AFFILIATE_PAYOUT_METHODS, default="")
    payout_destination = clean_form_text(payout_destination, "payout details", max_length=200) or ""
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        status = clean_choice(status, "status", ("active", "pending"))
        if conn.execute("SELECT 1 FROM affiliate_slug_aliases WHERE slug = ?", (normalized_slug,)).fetchone() is not None:
            raise ValueError("That referral code is already in use.")
        conn.execute("INSERT INTO affiliate_accounts (slug, name, email, commission_percent, status, payout_method, payout_destination, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (normalized_slug, name.strip(), clean_email(email), percent, status, payout_method.strip().lower(), payout_destination.strip(), timestamp, timestamp))
        conn.commit()
        row = conn.execute("SELECT * FROM affiliate_accounts WHERE slug = ?", (normalized_slug,)).fetchone()
    return dict(row)


def record_affiliate_commission(affiliate: dict[str, object], event_id: str, customer_user_id: int | None, gross_amount: int, currency: str, reference: str | None = None, source_tag: str = "", **payment) -> int | None:
    """Credit one payment to a partner (see affiliate_payments.record_commission)."""
    return affiliate_payments.record_commission(
        sys.modules[__name__], affiliate, event_id, customer_user_id, gross_amount, currency, reference, source_tag, **payment
    )


AFFILIATE_INVITE_HOURS = 72
AFFILIATE_RESET_MINUTES = 60
AFFILIATE_LOCK_AFTER_FAILURES = 5
AFFILIATE_LOCK_MINUTES = 15
AFFILIATE_SESSION_COOKIE = "hew_affiliate"
# Holds a signed reference to a sign-in that is waiting for its emailed code. Not a session.
AFFILIATE_CODE_COOKIE = "hew_affiliate_code"


def affiliate_sign_in_code_required() -> bool:
    """Affiliates sign in with a password, then a code from their email. On everywhere except under test."""
    setting = (os.getenv("POWER_AFFILIATE_SIGN_IN_CODE") or "").strip().lower()
    if setting in {"1", "true", "yes", "on"}:
        return True
    if setting in {"0", "false", "no", "off"}:
        return False
    return (os.getenv("POWER_ENV") or "").strip().lower() != "test"

AFFILIATE_SESSION_SECONDS = 12 * 60 * 60
AFFILIATE_COMMISSION_STATUSES = (
    ("pending", "Pending", "The customer paid. It's held while refunds are still possible."),
    ("approved", "Approved", "Cleared and waiting for the next payout."),
    ("paid", "Paid", "Sent to you."),
    ("reversed", "Reversed", "The payment was refunded or disputed, so it no longer counts."),
)


def get_affiliate(affiliate_id: int) -> dict[str, object] | None:
    with get_db_connection() as conn:
        row = conn.execute("SELECT * FROM affiliate_accounts WHERE id = ?", (int(affiliate_id),)).fetchone()
    return dict(row) if row else None


def list_affiliates_for_admin() -> list[dict[str, object]]:
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT affiliate_accounts.*, affiliate_users.username, affiliate_users.last_login_at,
                   (SELECT COUNT(*) FROM affiliate_commissions WHERE affiliate_commissions.affiliate_id = affiliate_accounts.id) AS commission_count
            FROM affiliate_accounts
            LEFT JOIN affiliate_users ON affiliate_users.affiliate_id = affiliate_accounts.id
            ORDER BY CASE WHEN affiliate_accounts.status = 'pending' THEN 0 ELSE 1 END, affiliate_accounts.name, affiliate_accounts.id
            """
        ).fetchall()
    return [dict(row) for row in rows]


AFFILIATE_TERMS_VERSION = "2026-12-06"
AFFILIATE_TERMS_EFFECTIVE = "December 6, 2026"
AFFILIATE_NOTIFY_LIMIT_PER_HOUR = 6
# Throwaway inbox services: applications from these are treated like other automated ones.
DISPOSABLE_EMAIL_DOMAINS = frozenset("""
10minutemail.com 20minutemail.com 33mail.com burnermail.io discard.email dispostable.com dropmail.me emailondeck.com
fakeinbox.com fakemail.net getairmail.com getnada.com grr.la guerrillamail.biz guerrillamail.com guerrillamail.de
guerrillamail.info guerrillamail.net guerrillamail.org guerrillamailblock.com inboxkitten.com maildrop.cc mailcatch.com
mailinator.com mailnesia.com mailsac.com mintemail.com moakt.com mohmal.com mytemp.email nada.email sharklasers.com
spam4.me spamgourmet.com temp-mail.io temp-mail.org tempail.com tempmail.com tempmail.dev tempmailo.com tempr.email
throwawaymail.com trashmail.com trashmail.de yopmail.com yopmail.fr yopmail.net
""".split())


def is_disposable_email(email: object) -> bool:
    domain = str(email or "").strip().lower().rpartition("@")[2]
    return any(domain == item or domain.endswith("." + item) for item in DISPOSABLE_EMAIL_DOMAINS)


def record_affiliate_terms_agreement(affiliate_id: int) -> None:
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE affiliate_accounts SET terms_version = ?, terms_agreed_at = ?, updated_at = ? WHERE id = ?",
            (AFFILIATE_TERMS_VERSION, timestamp_now(), timestamp_now(), int(affiliate_id)),
        )
        conn.commit()


def affiliate_notification_recipients() -> list[str]:
    """Who hears about new applications: POWER_AFFILIATE_NOTIFY_EMAIL, or else active Owners and Admins."""
    configured = [item.strip() for item in (os.getenv("POWER_AFFILIATE_NOTIFY_EMAIL") or "").split(",") if item.strip()]
    if configured:
        return configured
    return [str(user["email"]) for user in list_staff_users() if user.get("role") in STAFF_ADMIN_ROLES and user.get("is_active")]


def previous_month(today: ddate | None = None) -> str:
    first = (today or ddate.today()).replace(day=1)
    return (first - timedelta(days=1)).strftime("%Y-%m")


def affiliate_statement(affiliate_id: int, month: str) -> dict[str, object]:
    """One partner's numbers for a calendar month ('YYYY-MM') plus what is outstanding now."""
    start = ddate.fromisoformat(f"{month}-01")
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    with get_db_connection() as conn:
        rows = conn.execute(
            "SELECT commission_amount, refund_reversed, dispute_reversed, currency, status, created_at, customer_user_id FROM affiliate_commissions WHERE affiliate_id = ?",
            (int(affiliate_id),),
        ).fetchall()
        clicks = conn.execute(
            "SELECT COALESCE(SUM(clicks), 0) AS total FROM affiliate_clicks WHERE affiliate_id = ? AND click_date >= ? AND click_date < ?",
            (int(affiliate_id), start.isoformat(), end.isoformat()),
        ).fetchone()
    earned = pending = approved = paid = 0
    customers = set()
    currency = "USD"
    for row in rows:
        amount = affiliate_payments.net_amount(dict(row))  # After refunds and disputes.
        currency = str(row["currency"] or currency).upper()
        in_month = start.isoformat() <= str(row["created_at"] or "")[:10] < end.isoformat()
        if in_month and row["status"] != "reversed":
            earned += amount
            if row["customer_user_id"] is not None:
                customers.add(row["customer_user_id"])
        if row["status"] == "pending":
            pending += amount
        elif row["status"] == "approved":
            approved += amount
        elif row["status"] == "paid":
            paid += amount
    return {
        "month": month, "month_label": start.strftime("%B %Y"), "currency": currency, "clicks": int(clicks["total"] or 0),
        "earned": earned, "new_customers": len(customers), "pending": pending, "approved": approved,
        "paid": affiliate_payouts.balance(sys.modules[__name__], int(affiliate_id), currency)["sent"],
        "has_activity": bool(earned or int(clicks["total"] or 0) or pending or approved),
    }


def send_affiliate_statements(month: str | None = None, portal_url: str | None = None) -> dict[str, int]:
    """Email each partner their monthly statement once. Safe to run again: sent months are remembered."""
    month = month or previous_month()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise ValueError("Give the month as YYYY-MM.")
    if month > previous_month():
        raise ValueError("Statements can only be sent for a month that has ended.")
    portal_url = portal_url or build_absolute_url(build_public_base_url(None), "/affiliates")
    with get_db_connection() as conn:
        partners = [dict(row) for row in conn.execute(
            "SELECT * FROM affiliate_accounts WHERE status IN ('active', 'paused') ORDER BY id"
        ).fetchall()]
    result = {"sent": 0, "skipped": 0, "failed": 0}
    for partner in partners:
        if str(partner.get("last_statement_month") or "") >= month or not int(partner.get("statement_emails", 1) or 0):
            result["skipped"] += 1
            continue
        statement = affiliate_statement(int(partner["id"]), month)
        if not statement["has_activity"]:
            result["skipped"] += 1
            continue
        money = lambda cents: format_cents(cents, str(statement["currency"]))
        body = (
            f"Hi {partner['name']},\n\nHere is your Home Energy Watch affiliate statement for {statement['month_label']}.\n\n"
            f"Link clicks: {statement['clicks']}\n"
            f"New customers: {statement['new_customers']}\n"
            f"Commissions recorded: {money(statement['earned'])}\n\n"
            f"Where things stand today:\n"
            f"Pending (held while refunds are possible): {money(statement['pending'])}\n"
            f"Approved, waiting for payout: {money(statement['approved'])}\n"
            f"Sent to you so far: {money(statement['paid'])}\n\n"
            f"See every commission in your portal: {portal_url}\n\n"
            "You can turn these monthly emails off on the Account page of your portal.\n"
        )
        previous = partner.get("last_statement_month")
        with get_db_connection() as conn:
            # Claim the month first: a second run (or a second server) finds it taken and skips.
            claimed = conn.execute(
                "UPDATE affiliate_accounts SET last_statement_month = ? WHERE id = ? AND (last_statement_month IS NULL OR last_statement_month < ?)",
                (month, int(partner["id"]), month),
            ).rowcount
            conn.commit()
        if not claimed:
            result["skipped"] += 1
            continue
        try:
            send_transactional_email(str(partner["email"]), f"Your affiliate statement for {statement['month_label']}", body)
        except Exception as exc:
            log_handled_exception("affiliate.statement_failed", exc)
            with get_db_connection() as conn:  # The email did not go out: release the claim so it can be retried.
                conn.execute("UPDATE affiliate_accounts SET last_statement_month = ? WHERE id = ? AND last_statement_month = ?", (previous, int(partner["id"]), month))
                conn.commit()
            result["failed"] += 1
            continue
        result["sent"] += 1
    return result


AFFILIATE_PARTNER_STATUSES = ("active", "paused", "ended")
AFFILIATE_STATUS_MOVES = {
    "pause": ({"active"}, "paused"),
    "resume": ({"paused", "ended"}, "active"),
    "end": ({"active", "paused"}, "ended"),
}


def set_affiliate_partner_status(affiliate_id: int, move: str) -> dict[str, object]:
    """Pause, resume or end a partner. Their past commissions and history are always kept."""
    if move not in AFFILIATE_STATUS_MOVES:
        raise ValueError("Choose pause, resume or end.")
    allowed_from, new_status = AFFILIATE_STATUS_MOVES[move]
    with get_db_connection() as conn:
        row = conn.execute("SELECT status FROM affiliate_accounts WHERE id = ?", (int(affiliate_id),)).fetchone()
        if row is None:
            raise ValueError("That affiliate no longer exists.")
        if row["status"] not in allowed_from:
            raise ValueError(f"A partner who is {row['status']} can't be changed that way.")
        conn.execute("UPDATE affiliate_accounts SET status = ?, updated_at = ? WHERE id = ?", (new_status, timestamp_now(), int(affiliate_id)))
        if new_status == "ended":
            # Ending a partner signs them out everywhere.
            conn.execute("UPDATE affiliate_users SET auth_version = auth_version + 1 WHERE affiliate_id = ?", (int(affiliate_id),))
        conn.commit()
    return get_affiliate(affiliate_id)


def update_affiliate_rate(affiliate_id: int, commission_percent: object) -> dict[str, object]:
    """Change a partner's rate for future payments. Commissions already recorded keep their rate."""
    percent = clean_number(commission_percent, "commission percentage", minimum=0, maximum=100)
    with get_db_connection() as conn:
        row = conn.execute("SELECT status FROM affiliate_accounts WHERE id = ?", (int(affiliate_id),)).fetchone()
        if row is None or row["status"] not in AFFILIATE_PARTNER_STATUSES:
            raise ValueError("Only an approved partner's rate can be changed.")
        conn.execute("UPDATE affiliate_accounts SET commission_percent = ?, updated_at = ? WHERE id = ?", (percent, timestamp_now(), int(affiliate_id)))
        conn.commit()
    return get_affiliate(affiliate_id)


def affiliate_history(affiliate_id: int, limit: int = 50) -> list[dict[str, object]]:
    with get_db_connection() as conn:
        rows = conn.execute(
            """SELECT occurred_at, actor_type, action, metadata_json FROM audit_events
               WHERE target_type = 'affiliate_account' AND target_id = ? ORDER BY id DESC LIMIT ?""",
            (str(int(affiliate_id)), int(limit)),
        ).fetchall()
    history = []
    for row in rows:
        action = str(row["action"] or "")
        history.append({
            "date": str(row["occurred_at"] or "")[:16].replace("T", " "),
            "who": {"staff": "Admin", "affiliate": "Partner", "system": "System"}.get(str(row["actor_type"]), str(row["actor_type"])),
            "what": action.removeprefix("affiliate.").replace("_", " ").capitalize(),
        })
    return history


def affiliate_recent_clicks_by_partner(days: int = 30) -> dict[int, int]:
    since = (datetime.now(timezone.utc) - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    with get_db_connection() as conn:
        rows = conn.execute("SELECT affiliate_id, SUM(clicks) AS total FROM affiliate_clicks WHERE click_date >= ? GROUP BY affiliate_id", (since,)).fetchall()
    return {int(row["affiliate_id"]): int(row["total"] or 0) for row in rows}


def affiliate_rejected_retention_days() -> int:
    try:
        return max(0, int(os.getenv("POWER_AFFILIATE_REJECTED_RETENTION_DAYS", "90")))
    except ValueError:
        return 90


def cleanup_old_rejected_affiliates() -> int:
    """Delete rejected applications older than the retention period (0 turns this off)."""
    days = affiliate_rejected_retention_days()
    if days <= 0:
        return 0
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with get_db_connection() as conn:
        rows = conn.execute("SELECT id FROM affiliate_accounts WHERE status = 'rejected' AND updated_at < ?", (cutoff,)).fetchall()
    if not rows:
        return 0
    return delete_affiliate_applications([int(row["id"]) for row in rows])["deleted"]


def csv_safe(value: object) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def affiliate_commissions_csv(date_from: str | None = None, date_to: str | None = None) -> str:
    """Every commission, for bookkeeping. Customers appear as an internal number only."""
    clauses, params = [], []
    if date_from:
        clauses.append("affiliate_commissions.created_at >= ?")
        params.append(date_from)
    if date_to:
        clauses.append("affiliate_commissions.created_at < ?")
        params.append((ddate.fromisoformat(date_to) + timedelta(days=1)).isoformat())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_db_connection() as conn:
        rows = conn.execute(
            f"""SELECT affiliate_commissions.*, affiliate_accounts.name, affiliate_accounts.email, affiliate_accounts.slug
                FROM affiliate_commissions JOIN affiliate_accounts ON affiliate_accounts.id = affiliate_commissions.affiliate_id
                {where} ORDER BY affiliate_commissions.created_at, affiliate_commissions.id""",
            tuple(params),
        ).fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Date", "Partner", "Partner email", "Link name", "Link label", "Customer number", "Type", "Payment", "Rate %", "Commission", "Taken back", "Net commission", "Currency", "Status", "Stripe invoice", "Stripe reference"])
    for row in rows:
        writer.writerow([
            str(row["created_at"] or "")[:10], csv_safe(row["name"]), csv_safe(row["email"]), csv_safe(row["slug"]), csv_safe(row["source_tag"] or ""),
            row["customer_user_id"] or "", "First payment" if row["billing_reason"] in (None, "", "subscription_create") else "Renewal",
            f"{int(row['gross_amount'] or 0) / 100:.2f}", f"{float(row['commission_percent'] or 0):g}",
            f"{int(row['commission_amount'] or 0) / 100:.2f}",
            f"{(int(row['commission_amount'] or 0) - affiliate_payments.net_amount(dict(row))) / 100:.2f}",
            f"{affiliate_payments.net_amount(dict(row)) / 100:.2f}", row["currency"], row["status"],
            csv_safe(row["stripe_invoice_id"] or ""), csv_safe(row["stripe_reference"] or ""),
        ])
    return output.getvalue()


def normalize_email_identity(email: object) -> str:
    """The same mailbox written different ways (plus tags, Gmail dots) compares equal."""
    address = str(email or "").strip().lower()
    local, _, domain = address.partition("@")
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}"


AFFILIATE_FORM_SALT = "hew-affiliate-apply-form-v1"
AFFILIATE_FORM_MIN_SECONDS = 3
AFFILIATE_FORM_MAX_SECONDS = 24 * 60 * 60
AFFILIATE_APPLY_LIMIT_PER_HOUR = 3
AFFILIATE_APPLY_LIMIT_PER_DAY = 10
LINK_PATTERN = re.compile(r"https?://|www\.|\[url|<a\s", re.IGNORECASE)


def affiliate_form_serializer():
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(get_app_secret(), salt=AFFILIATE_FORM_SALT)


def issue_affiliate_form_stamp() -> str:
    """A signed 'this form was shown at' stamp. Bots that post without loading the page, or
    post the instant it loads, fail it."""
    return affiliate_form_serializer().dumps({"shown": int(time.time())})


def affiliate_application_spam_reason(form, now_epoch: int | None = None) -> str | None:
    """Why an application looks automated, or None. The reason is logged, never shown."""
    now = int(time.time()) if now_epoch is None else int(now_epoch)
    if (form.get("website") or "").strip():
        return "honeypot"
    try:
        stamp = affiliate_form_serializer().loads(form.get("form_stamp") or "", max_age=AFFILIATE_FORM_MAX_SECONDS)
        shown = int(stamp["shown"])
    except Exception:
        return "missing_or_expired_stamp"
    if now - shown < AFFILIATE_FORM_MIN_SECONDS:
        return "too_fast"
    name = form.get("name") or ""
    note = form.get("note") or ""
    if LINK_PATTERN.search(name) or "@" in name:
        return "link_in_name"
    if len(LINK_PATTERN.findall(note)) > 2:
        return "many_links"
    if is_disposable_email(form.get("email")):
        return "disposable_email"
    return None


def has_open_affiliate_application(email: str) -> bool:
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM affiliate_accounts WHERE LOWER(email) = ? AND status IN ('pending', 'active')",
            (email.strip().lower(),),
        ).fetchone()
    return row is not None


def reject_affiliate_applications(affiliate_ids: list[int], staff_user_id: int) -> int:
    """Mark pending applications rejected. Nothing is deleted; rejected rows stay for the record."""
    ids = sorted({int(item) for item in affiliate_ids})
    if not ids:
        return 0
    timestamp = timestamp_now()
    rejected = 0
    with get_db_connection() as conn:
        for affiliate_id in ids:
            cursor = conn.execute(
                "UPDATE affiliate_accounts SET status = 'rejected', updated_at = ? WHERE id = ? AND status = 'pending'",
                (timestamp, affiliate_id),
            )
            rejected += max(0, int(cursor.rowcount or 0))
        conn.commit()
    return rejected


AFFILIATE_ADMIN_PAGE_SIZE = 25


def paginate_list(items: list, page: int, per_page: int = AFFILIATE_ADMIN_PAGE_SIZE) -> dict[str, object]:
    total = len(items)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(max(1, int(page or 1)), pages)
    start = (page - 1) * per_page
    return {
        "rows": items[start:start + per_page],
        "page": page,
        "pages": pages,
        "total": total,
        "first": start + 1 if total else 0,
        "last": min(start + per_page, total),
    }


def delete_affiliate_applications(affiliate_ids: list[int]) -> dict[str, int]:
    """Permanently delete applications that never became partners.

    Only waiting or rejected applications with no portal login and no commissions can go;
    anything else is skipped so payout history and active partners are never lost.
    """
    ids = sorted({int(item) for item in affiliate_ids})
    deleted = skipped = 0
    with get_db_connection() as conn:
        for affiliate_id in ids:
            row = conn.execute(
                """
                SELECT affiliate_accounts.status,
                       (SELECT COUNT(*) FROM affiliate_commissions WHERE affiliate_id = affiliate_accounts.id) AS commissions,
                       (SELECT COUNT(*) FROM affiliate_users WHERE affiliate_id = affiliate_accounts.id) AS logins
                FROM affiliate_accounts WHERE affiliate_accounts.id = ?
                """,
                (affiliate_id,),
            ).fetchone()
            if row is None:
                continue
            if row["status"] not in ("pending", "rejected") or int(row["commissions"] or 0) or int(row["logins"] or 0):
                skipped += 1
                continue
            conn.execute("DELETE FROM affiliate_tokens WHERE affiliate_id = ?", (affiliate_id,))
            conn.execute("DELETE FROM affiliate_accounts WHERE id = ?", (affiliate_id,))
            deleted += 1
        conn.commit()
    return {"deleted": deleted, "skipped": skipped}


def restore_affiliate_application(affiliate_id: int) -> bool:
    with get_db_connection() as conn:
        cursor = conn.execute(
            "UPDATE affiliate_accounts SET status = 'pending', updated_at = ? WHERE id = ? AND status = 'rejected'",
            (timestamp_now(), int(affiliate_id)),
        )
        conn.commit()
    return bool(cursor.rowcount)


def approve_affiliate(affiliate_id: int, staff_user_id: int) -> dict[str, object]:
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        row = conn.execute("SELECT * FROM affiliate_accounts WHERE id = ?", (int(affiliate_id),)).fetchone()
        if row is None:
            raise ValueError("That affiliate was not found.")
        if row["status"] != "pending":
            raise ValueError("Only a pending application can be approved.")
        conn.execute(
            "UPDATE affiliate_accounts SET status = 'active', approved_at = ?, approved_by = ?, updated_at = ? WHERE id = ?",
            (timestamp, int(staff_user_id), timestamp, int(affiliate_id)),
        )
        conn.commit()
    return get_affiliate(affiliate_id)


def affiliate_token_hash(raw_token: str) -> str:
    return hashlib.sha256(f"affiliate-token:{raw_token}".encode("utf-8")).hexdigest()


def issue_affiliate_token(affiliate_id: int, purpose: str, lifetime: timedelta) -> str:
    purpose = clean_choice(purpose, "token purpose", ("invite", "reset"))
    raw_token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    with get_db_connection() as conn:
        # A new link replaces any earlier unused link for the same purpose.
        conn.execute(
            "UPDATE affiliate_tokens SET used_at = ? WHERE affiliate_id = ? AND purpose = ? AND used_at IS NULL",
            (now.isoformat(), int(affiliate_id), purpose),
        )
        conn.execute(
            "INSERT INTO affiliate_tokens (affiliate_id, purpose, token_hash, expires_at, used_at, created_at) VALUES (?, ?, ?, ?, NULL, ?)",
            (int(affiliate_id), purpose, affiliate_token_hash(raw_token), (now + lifetime).isoformat(), now.isoformat()),
        )
        conn.commit()
    return raw_token


def peek_affiliate_token(raw_token: str | None, purpose: str) -> dict[str, object] | None:
    """The affiliate a still-valid link belongs to, without using it up."""
    if not raw_token or len(raw_token) > 200:
        return None
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT affiliate_tokens.id AS token_id, affiliate_tokens.expires_at, affiliate_accounts.*
            FROM affiliate_tokens JOIN affiliate_accounts ON affiliate_accounts.id = affiliate_tokens.affiliate_id
            WHERE affiliate_tokens.token_hash = ? AND affiliate_tokens.purpose = ? AND affiliate_tokens.used_at IS NULL
            """,
            (affiliate_token_hash(raw_token), purpose),
        ).fetchone()
    if row is None or row["status"] not in ("active", "paused"):
        return None
    if datetime.fromisoformat(str(row["expires_at"])) <= datetime.now(timezone.utc):
        return None
    return dict(row)


def clean_affiliate_username(value: object) -> str:
    username = str(value or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,39}", username):
        raise ValueError("Choose a username of 3 to 40 letters, numbers, dots, dashes or underscores.")
    return username


def complete_affiliate_setup(raw_token: str, username: object, password: str) -> dict[str, object]:
    """Use a one-time invite link to create the affiliate's own portal sign-in."""
    token = peek_affiliate_token(raw_token, "invite")
    if token is None:
        raise ValueError("This invite link has expired or was already used. Ask us for a new one.")
    username = clean_affiliate_username(username)
    password = clean_password(password)
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        if conn.execute("SELECT 1 FROM affiliate_users WHERE username = ?", (username,)).fetchone():
            raise ValueError("That username is taken. Choose another.")
        if conn.execute("SELECT 1 FROM affiliate_users WHERE affiliate_id = ?", (token["id"],)).fetchone():
            raise ValueError("This affiliate already has a sign-in. Use Forgot password to reset it.")
        claimed = conn.execute(
            "UPDATE affiliate_tokens SET used_at = ? WHERE id = ? AND used_at IS NULL", (timestamp, token["token_id"])
        )
        if getattr(claimed, "rowcount", 1) == 0:
            raise ValueError("This invite link was already used.")
        conn.execute(
            "INSERT INTO affiliate_users (affiliate_id, username, password_hash, auth_version, failed_attempts, created_at, updated_at) VALUES (?, ?, ?, 1, 0, ?, ?)",
            (token["id"], username, generate_password_hash(password), timestamp, timestamp),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM affiliate_users WHERE username = ?", (username,)).fetchone()
    return dict(row)


def reset_affiliate_password(raw_token: str, password: str) -> dict[str, object]:
    token = peek_affiliate_token(raw_token, "reset")
    if token is None:
        raise ValueError("This reset link has expired or was already used. Request a new one.")
    password = clean_password(password)
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        claimed = conn.execute(
            "UPDATE affiliate_tokens SET used_at = ? WHERE id = ? AND used_at IS NULL AND expires_at > ?",
            (timestamp, token["token_id"], timestamp),
        )
        if claimed.rowcount != 1:
            raise ValueError("This reset link has expired or was already used. Request a new one.")
        conn.execute(
            """UPDATE affiliate_users SET password_hash = ?, auth_version = auth_version + 1, failed_attempts = 0,
               locked_until = NULL, updated_at = ? WHERE affiliate_id = ?""",
            (generate_password_hash(password), timestamp, token["id"]),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM affiliate_users WHERE affiliate_id = ?", (token["id"],)).fetchone()
    if row is None:
        raise ValueError("This affiliate has no sign-in yet. Use the invite link instead.")
    return dict(row)


_AFFILIATE_DUMMY_HASH = generate_password_hash("not-a-real-password-0000")


def authenticate_affiliate(username: object, password: str) -> dict[str, object] | None:
    """Check an affiliate's own username and password, with a lockout after repeated failures."""
    try:
        normalized = clean_affiliate_username(username)
    except ValueError:
        check_password_hash(_AFFILIATE_DUMMY_HASH, password or "")
        return None
    now = datetime.now(timezone.utc)
    with get_db_connection() as conn:
        row = conn.execute(
            """SELECT affiliate_users.*, affiliate_accounts.status FROM affiliate_users
               JOIN affiliate_accounts ON affiliate_accounts.id = affiliate_users.affiliate_id
               WHERE affiliate_users.username = ?""",
            (normalized,),
        ).fetchone()
        if row is None:
            check_password_hash(_AFFILIATE_DUMMY_HASH, password or "")
            return None
        if row["locked_until"] and datetime.fromisoformat(str(row["locked_until"])) > now:
            return None
        if not check_password_hash(str(row["password_hash"]), password or "") or row["status"] not in ("active", "paused"):
            failures = int(row["failed_attempts"] or 0) + 1
            locked_until = (now + timedelta(minutes=AFFILIATE_LOCK_MINUTES)).isoformat() if failures >= AFFILIATE_LOCK_AFTER_FAILURES else None
            conn.execute(
                "UPDATE affiliate_users SET failed_attempts = ?, locked_until = ? WHERE id = ?",
                (0 if locked_until else failures, locked_until, row["id"]),
            )
            conn.commit()
            return None
        conn.execute(
            "UPDATE affiliate_users SET failed_attempts = 0, locked_until = NULL, last_login_at = ? WHERE id = ?",
            (now.isoformat(), row["id"]),
        )
        conn.commit()
    return dict(row)


def change_affiliate_password(affiliate_user_id: int, current_password: str, new_password: str) -> dict[str, object]:
    new_password = clean_password(new_password)
    with get_db_connection() as conn:
        row = conn.execute("SELECT * FROM affiliate_users WHERE id = ?", (int(affiliate_user_id),)).fetchone()
        if row is None or not check_password_hash(str(row["password_hash"]), current_password or ""):
            raise ValueError("Your current password is not right.")
        conn.execute(
            "UPDATE affiliate_users SET password_hash = ?, auth_version = auth_version + 1, updated_at = ? WHERE id = ?",
            (generate_password_hash(new_password), timestamp_now(), int(affiliate_user_id)),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM affiliate_users WHERE id = ?", (int(affiliate_user_id),)).fetchone()
    return dict(row)


def find_affiliate_for_recovery(identifier: object) -> dict[str, object] | None:
    """The active affiliate with a portal sign-in matching a username or email."""
    text = str(identifier or "").strip().lower()[:254]
    if not text:
        return None
    with get_db_connection() as conn:
        row = conn.execute(
            """SELECT affiliate_accounts.* FROM affiliate_users
               JOIN affiliate_accounts ON affiliate_accounts.id = affiliate_users.affiliate_id
               WHERE affiliate_accounts.status IN ('active', 'paused') AND (affiliate_users.username = ? OR LOWER(affiliate_accounts.email) = ?)""",
            (text, text),
        ).fetchone()
    return dict(row) if row else None


def affiliate_customer_label(affiliate_id: int, customer_user_id: object) -> str:
    """An opaque per-affiliate name for a referred customer; reveals nothing about them."""
    if customer_user_id is None:
        return "Customer"
    digest = hmac.new(get_app_secret().encode(), f"affiliate-customer:{affiliate_id}:{customer_user_id}".encode(), hashlib.sha256).hexdigest()
    return f"Customer {digest[:6].upper()}"


def affiliate_dashboard(affiliate_id: int) -> dict[str, object]:
    """Only this affiliate's own referrals and commissions."""
    with get_db_connection() as conn:
        rows = conn.execute(
            """SELECT id, customer_user_id, gross_amount, commission_percent, commission_amount, currency, status, created_at,
                      refund_reversed, dispute_reversed, billing_reason
               FROM affiliate_commissions WHERE affiliate_id = ? ORDER BY created_at DESC, id DESC""",
            (int(affiliate_id),),
        ).fetchall()
        after_payout = {
            row["commission_id"]: -int(row["total"] or 0)
            for row in conn.execute(
                "SELECT commission_id, SUM(amount) AS total FROM affiliate_adjustments WHERE affiliate_id = ? AND after_payout = 1 GROUP BY commission_id",
                (int(affiliate_id),),
            ).fetchall()
        }
    commissions = []
    totals: dict[str, dict[str, int]] = {}
    customers = set()
    for row in rows:
        item = dict(row)
        status = str(item["status"] or "pending")
        currency = str(item["currency"] or "USD").upper()
        totals.setdefault(currency, {key: 0 for key, _, _ in AFFILIATE_COMMISSION_STATUSES})
        # Work out each figure once, from the amounts as first credited, and reuse it for the row and the totals.
        credited = int(item["commission_amount"] or 0)
        net = affiliate_payments.net_amount(item)
        taken_back = credited - net
        taken_back_after = max(0, min(taken_back, int(after_payout.get(item["id"], 0)))) if status == "paid" else 0
        if status == "reversed":
            shown = credited                    # The row shows what was credited; it all sits in the Reversed total.
        elif status == "paid":
            shown = net + taken_back_after      # What was actually paid out for this commission.
        else:
            shown = net                         # Pending or approved: what it is worth now.
        item["credited_amount"] = credited
        item["taken_back"] = taken_back
        item["taken_back_after_payout"] = taken_back_after
        item["taken_back_before_payout"] = taken_back - taken_back_after
        item["commission_amount"] = shown
        item["kind"] = "First payment" if item.get("billing_reason") in (None, "", "subscription_create") else "Renewal"
        if status in totals[currency] and status != "reversed":
            totals[currency][status] += shown
        totals[currency]["reversed"] += taken_back
        if item["customer_user_id"] is not None:
            customers.add(item["customer_user_id"])
        item["customer_label"] = affiliate_customer_label(affiliate_id, item["customer_user_id"])
        item["date"] = str(item["created_at"] or "")[:10]
        commissions.append(item)
    return {
        "commissions": commissions,
        "totals": totals or {"USD": {key: 0 for key, _, _ in AFFILIATE_COMMISSION_STATUSES}},
        "referred_customers": len(customers),
        "paying_payments": sum(1 for item in commissions if item["status"] != "reversed"),
    }


def format_cents(amount: object, currency: str = "USD") -> str:
    value = int(amount or 0) / 100
    symbol = "$" if str(currency).upper() == "USD" else f"{str(currency).upper()} "
    return f"{symbol}{value:,.2f}"


def migrate_legacy_customer_billing(conn: DatabaseConnection) -> None:
    """Migrate only unambiguous billing mappings, retaining the original records."""
    legacy_table = "customer_billing_legacy"
    if table_exists(conn, legacy_table):
        raise RuntimeError(
            "A previous billing migration left customer_billing_legacy in place; review it before restarting."
        )
    legacy_columns = table_columns(conn, "customer_billing")
    if table_exists(conn, "customer_billing_account_migration"):
        raise RuntimeError("An unfinished billing migration exists; review it before restarting.")
    mappings = []
    mapped_accounts = set()
    for row in conn.execute("SELECT * FROM customer_billing").fetchall():
        explicit_account = row["account_id"] if "account_id" in legacy_columns else None
        if explicit_account is not None:
            accounts = conn.execute("SELECT id AS account_id FROM accounts WHERE id = ?", (explicit_account,)).fetchall()
        else:
            accounts = conn.execute(
                "SELECT DISTINCT access.account_id FROM account_access_emails access "
                "JOIN customer_users users ON users.email = access.email "
                "WHERE users.id = ?", (row["customer_user_id"],)
            ).fetchall()
        if len(accounts) != 1:
            raise RuntimeError("Legacy billing needs exactly one verified account mapping per payer; no billing records were discarded.")
        account_id = int(accounts[0]["account_id"])
        if account_id in mapped_accounts:
            raise RuntimeError("Multiple billing rows map to one electric account; resolve the mapping before migration.")
        mapped_accounts.add(account_id)
        mappings.append((account_id, row["customer_user_id"]))

    # Keep the legacy table and its constraints intact as a recovery record.
    # A distinct new table name also avoids PostgreSQL primary-key index collisions.
    create_customer_billing_table(conn, "customer_billing_account_migration")
    destination_columns = [
        "account_id", "customer_user_id", "plan_id", "subscription_status", "checkout_session_id",
        "stripe_customer_id", "stripe_subscription_id", "stripe_payment_intent_id",
        "stripe_payment_reference", "stripe_receipt_url", "stripe_amount_total", "stripe_currency",
        "payments_customer_id", "payments_order_id", "payments_checkout_session_id",
        "payments_receipt_id", "current_period_end", "created_at", "updated_at",
    ]
    source_columns = ["?"] + [name if name in legacy_columns else "NULL" for name in destination_columns[1:]]
    for account_id, customer_user_id in mappings:
        conn.execute(
            f"INSERT INTO customer_billing_account_migration ({', '.join(destination_columns)}) "
            f"SELECT {', '.join(source_columns)} FROM customer_billing WHERE customer_user_id = ?",
            (account_id, customer_user_id),
        )
    conn.execute("ALTER TABLE customer_billing RENAME TO customer_billing_legacy")
    conn.execute("ALTER TABLE customer_billing_account_migration RENAME TO customer_billing")


def ensure_accounts_table(conn: DatabaseConnection) -> None:
    id_column = "BIGSERIAL PRIMARY KEY" if conn.kind == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS accounts (
            id {id_column},
            account_number TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL,
            energy_company TEXT,
            baseline_date TEXT,
            meter_value TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    account_columns = table_columns(conn, "accounts")
    if "energy_company" not in account_columns:
        conn.execute("ALTER TABLE accounts ADD COLUMN energy_company TEXT")
    if "meter_value" not in account_columns:
        conn.execute("ALTER TABLE accounts ADD COLUMN meter_value TEXT")
    if "disabled_at" not in account_columns:
        conn.execute("ALTER TABLE accounts ADD COLUMN disabled_at TEXT")


def legacy_account_id(conn: DatabaseConnection) -> int:
    """The account that rows saved before accounts existed are filed under.

    Called only while moving such rows, so a database without them never gets this account.
    """
    timestamp = timestamp_now()
    conn.execute(
        """
        INSERT INTO accounts (account_number, display_name, baseline_date, meter_value, created_at, updated_at)
        VALUES (?, ?, NULL, NULL, ?, ?)
        ON CONFLICT(account_number) DO NOTHING
        """,
        (LEGACY_ACCOUNT_NUMBER, "Earlier readings", timestamp, timestamp),
    )
    row = conn.execute("SELECT id FROM accounts WHERE account_number = ?", (LEGACY_ACCOUNT_NUMBER,)).fetchone()
    return int(row["id"] if conn.kind == "postgres" else row[0])


def backfill_billing_accounts(conn: DatabaseConnection) -> None:
    """Give billing rows from before billing was per account the account their payer can open."""
    if conn.execute("SELECT 1 FROM customer_billing WHERE account_id IS NULL LIMIT 1").fetchone() is None:
        return
    conn.execute(
        """
        UPDATE customer_billing
        SET account_id = (
            SELECT MIN(account_access_emails.account_id)
            FROM account_access_emails
            JOIN customer_users ON customer_users.email = account_access_emails.email
            WHERE customer_users.id = customer_billing.customer_user_id
        )
        WHERE account_id IS NULL
        """
    )
    if conn.execute("SELECT 1 FROM customer_billing WHERE account_id IS NULL LIMIT 1").fetchone() is not None:
        # A payer with no account at all: keep the record under the legacy account, as before.
        conn.execute("UPDATE customer_billing SET account_id = ? WHERE account_id IS NULL", (legacy_account_id(conn),))


def migrate_database_postgres(conn: DatabaseConnection) -> None:
    ensure_accounts_table(conn)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS imported_files (
            account_id BIGINT NOT NULL,
            path TEXT NOT NULL,
            modified_time DOUBLE PRECISION NOT NULL,
            interval_count INTEGER NOT NULL,
            imported_at TEXT NOT NULL,
            service_point_id TEXT,
            PRIMARY KEY (account_id, path),
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS interval_readings (
            account_id BIGINT NOT NULL,
            start_epoch BIGINT NOT NULL,
            duration_s INTEGER NOT NULL,
            wh DOUBLE PRECISION NOT NULL,
            source_path TEXT NOT NULL,
            imported_at TEXT NOT NULL,
            PRIMARY KEY (account_id, start_epoch, duration_s),
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_interval_readings_account_start_epoch
        ON interval_readings (account_id, start_epoch)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_load_items (
            id BIGSERIAL PRIMARY KEY,
            account_id BIGINT NOT NULL,
            label TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            watts_each DOUBLE PRECISION NOT NULL,
            include_when_off INTEGER NOT NULL DEFAULT 0,
            notes TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_load_items_account_id
        ON account_load_items (account_id, id)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS household_profiles (
            account_id BIGINT PRIMARY KEY,
            address TEXT,
            zip_code TEXT,
            occupant_count INTEGER,
            year_built INTEGER,
            square_footage INTEGER,
            heating_system TEXT,
            cooling_system TEXT,
            water_heater TEXT,
            notes TEXT,
            updated_at TEXT NOT NULL,
            latitude DOUBLE PRECISION,
            longitude DOUBLE PRECISION,
            weather_location TEXT,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute("ALTER TABLE household_profiles ADD COLUMN IF NOT EXISTS zip_code TEXT")
    conn.execute("ALTER TABLE household_profiles ADD COLUMN IF NOT EXISTS latitude DOUBLE PRECISION")
    conn.execute("ALTER TABLE household_profiles ADD COLUMN IF NOT EXISTS longitude DOUBLE PRECISION")
    conn.execute("ALTER TABLE household_profiles ADD COLUMN IF NOT EXISTS weather_location TEXT")
    conn.execute("ALTER TABLE household_profiles ADD COLUMN IF NOT EXISTS jurisdiction_code TEXT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS weather_daily_cache (
            account_id BIGINT NOT NULL,
            weather_date TEXT NOT NULL,
            latitude DOUBLE PRECISION NOT NULL,
            longitude DOUBLE PRECISION NOT NULL,
            timezone TEXT NOT NULL,
            location_name TEXT,
            data_json TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (account_id, weather_date),
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_access_emails (
            id BIGSERIAL PRIMARY KEY,
            account_id BIGINT NOT NULL,
            email TEXT NOT NULL,
            full_name TEXT,
            access_level TEXT NOT NULL DEFAULT 'Viewer',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(account_id, email),
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_access_emails_account_id
        ON account_access_emails (account_id, email)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS commission_organizations (
            id BIGSERIAL PRIMARY KEY,
            registry_key TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            jurisdiction_code TEXT NOT NULL,
            jurisdiction_type TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS commission_domains (
            id BIGSERIAL PRIMARY KEY,
            commission_id BIGINT NOT NULL,
            domain TEXT NOT NULL UNIQUE,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(commission_id) REFERENCES commission_organizations(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_commission_access (
            account_id BIGINT NOT NULL,
            commission_id BIGINT NOT NULL,
            access_scope TEXT NOT NULL DEFAULT 'read_only',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(account_id, commission_id),
            FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE,
            FOREIGN KEY(commission_id) REFERENCES commission_organizations(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_notes (
            id BIGSERIAL PRIMARY KEY,
            account_id BIGINT NOT NULL,
            note_date TEXT NOT NULL,
            body TEXT NOT NULL,
            author_kind TEXT NOT NULL,
            author_label TEXT NOT NULL,
            customer_user_id BIGINT,
            staff_user_id BIGINT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_notes_account_id
        ON account_notes (account_id, note_date, created_at, id)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS utility_connections (
            id BIGSERIAL PRIMARY KEY,
            account_id BIGINT NOT NULL,
            provider_name TEXT NOT NULL,
            connection_label TEXT NOT NULL,
            access_method TEXT NOT NULL,
            access_identifier TEXT,
            secret_hash TEXT,
            secret_token TEXT,
            secret_last4 TEXT,
            status TEXT NOT NULL,
            last_sync_at TEXT,
            last_sync_status TEXT,
            last_sync_error TEXT,
            last_sync_attempt_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute("ALTER TABLE utility_connections ADD COLUMN IF NOT EXISTS secret_token TEXT")
    conn.execute("ALTER TABLE utility_connections ADD COLUMN IF NOT EXISTS last_sync_status TEXT")
    conn.execute("ALTER TABLE utility_connections ADD COLUMN IF NOT EXISTS last_sync_error TEXT")
    conn.execute("ALTER TABLE utility_connections ADD COLUMN IF NOT EXISTS last_sync_attempt_at TEXT")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_utility_connections_account_id
        ON utility_connections (account_id, provider_name)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS staff_users (
            id BIGSERIAL PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            full_name TEXT NOT NULL,
            role TEXT NOT NULL,
            password_hash TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            invite_token TEXT,
            invite_token_hash TEXT,
            invite_expires_at TEXT,
            auth_version INTEGER NOT NULL DEFAULT 1,
            mfa_secret_token TEXT,
            mfa_pending_secret_token TEXT,
            mfa_pending_created_at TEXT,
            mfa_enabled_at TEXT,
            mfa_last_counter BIGINT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_login_at TEXT
        )
        """
    )
    conn.execute("ALTER TABLE staff_users ADD COLUMN IF NOT EXISTS invite_token_hash TEXT")
    conn.execute("ALTER TABLE staff_users ADD COLUMN IF NOT EXISTS auth_version INTEGER NOT NULL DEFAULT 1")
    conn.execute("ALTER TABLE staff_users ADD COLUMN IF NOT EXISTS mfa_secret_token TEXT")
    conn.execute("ALTER TABLE staff_users ADD COLUMN IF NOT EXISTS mfa_pending_secret_token TEXT")
    conn.execute("ALTER TABLE staff_users ADD COLUMN IF NOT EXISTS mfa_pending_created_at TEXT")
    conn.execute("ALTER TABLE staff_users ADD COLUMN IF NOT EXISTS mfa_enabled_at TEXT")
    conn.execute("ALTER TABLE staff_users ADD COLUMN IF NOT EXISTS mfa_last_counter BIGINT")
    legacy_invites = conn.execute(
        "SELECT id, invite_token FROM staff_users WHERE invite_token IS NOT NULL AND invite_token_hash IS NULL"
    ).fetchall()
    for legacy_invite in legacy_invites:
        conn.execute(
            "UPDATE staff_users SET invite_token = NULL, invite_token_hash = ? WHERE id = ?",
            (staff_invite_token_hash(str(legacy_invite["invite_token"])), int(legacy_invite["id"])),
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS staff_auth_tokens (
            id BIGSERIAL PRIMARY KEY,
            staff_user_id BIGINT NOT NULL,
            purpose TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            expires_at TEXT NOT NULL,
            consumed_at TEXT,
            requested_ip_hash TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(staff_user_id) REFERENCES staff_users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS staff_commission_access (
            staff_user_id BIGINT PRIMARY KEY,
            commission_id BIGINT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(staff_user_id) REFERENCES staff_users(id) ON DELETE CASCADE,
            FOREIGN KEY(commission_id) REFERENCES commission_organizations(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_staff_auth_tokens_user_purpose
        ON staff_auth_tokens (staff_user_id, purpose, created_at)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS staff_mfa_recovery_codes (
            id BIGSERIAL PRIMARY KEY,
            staff_user_id BIGINT NOT NULL,
            code_hash TEXT NOT NULL UNIQUE,
            consumed_at TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(staff_user_id) REFERENCES staff_users(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_staff_mfa_recovery_user
        ON staff_mfa_recovery_codes (staff_user_id, consumed_at)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS passkey_credentials (
            id BIGSERIAL PRIMARY KEY,
            actor_kind TEXT NOT NULL,
            actor_id BIGINT NOT NULL,
            credential_id TEXT NOT NULL UNIQUE,
            nickname TEXT,
            public_key TEXT NOT NULL,
            sign_count BIGINT NOT NULL DEFAULT 0,
            transports TEXT,
            last_used_at TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(actor_kind, actor_id, credential_id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_passkey_credentials_actor
        ON passkey_credentials (actor_kind, actor_id, is_active)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS customer_users (
            id BIGSERIAL PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            full_name TEXT NOT NULL,
            password_hash TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            email_verified_at TEXT,
            auth_version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_login_at TEXT
        )
        """
    )
    customer_columns = table_columns(conn, "customer_users")
    if "email_verified_at" not in customer_columns:
        conn.execute("ALTER TABLE customer_users ADD COLUMN email_verified_at TEXT")
        conn.execute("UPDATE customer_users SET email_verified_at = created_at WHERE email_verified_at IS NULL")
    if "auth_version" not in customer_columns:
        conn.execute("ALTER TABLE customer_users ADD COLUMN auth_version INTEGER NOT NULL DEFAULT 1")
    if "last_account_id" not in customer_columns:
        conn.execute("ALTER TABLE customer_users ADD COLUMN last_account_id BIGINT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS customer_policy_acceptances (
            id BIGSERIAL PRIMARY KEY,
            customer_user_id BIGINT NOT NULL,
            terms_version TEXT NOT NULL,
            privacy_version TEXT NOT NULL,
            accepted_at TEXT NOT NULL,
            remote_hash TEXT,
            user_agent_hash TEXT,
            UNIQUE(customer_user_id, terms_version, privacy_version),
            FOREIGN KEY(customer_user_id) REFERENCES customer_users(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_data_authorizations (
            id BIGSERIAL PRIMARY KEY,
            account_id BIGINT NOT NULL,
            customer_user_id BIGINT NOT NULL,
            authorization_version TEXT NOT NULL,
            authorization_scope TEXT NOT NULL,
            status TEXT NOT NULL,
            granted_at TEXT NOT NULL,
            revoked_at TEXT,
            remote_hash TEXT,
            user_agent_hash TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE,
            FOREIGN KEY(customer_user_id) REFERENCES customer_users(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_data_authorizations_account_status
        ON account_data_authorizations (account_id, status, updated_at)
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_account_data_authorizations_active_user
        ON account_data_authorizations (account_id, customer_user_id)
        WHERE status = 'active'
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_data_requests (
            id BIGSERIAL PRIMARY KEY,
            account_id BIGINT NOT NULL,
            customer_user_id BIGINT NOT NULL,
            request_type TEXT NOT NULL,
            status TEXT NOT NULL,
            requested_at TEXT NOT NULL,
            canceled_at TEXT,
            reviewed_at TEXT,
            reviewed_by_staff_id BIGINT,
            review_note TEXT,
            completed_at TEXT,
            completed_by_staff_id BIGINT,
            policy_version TEXT,
            completion_note TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id),
            FOREIGN KEY(customer_user_id) REFERENCES customer_users(id),
            FOREIGN KEY(reviewed_by_staff_id) REFERENCES staff_users(id),
            FOREIGN KEY(completed_by_staff_id) REFERENCES staff_users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_data_requests_status_time
        ON account_data_requests (status, requested_at, id)
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_account_data_requests_open_customer
        ON account_data_requests (account_id, customer_user_id, request_type)
        WHERE status IN ('pending', 'approved')
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_legal_holds (
            id BIGSERIAL PRIMARY KEY,
            account_id BIGINT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT NOT NULL,
            placed_by_staff_id BIGINT NOT NULL,
            placed_at TEXT NOT NULL,
            released_by_staff_id BIGINT,
            released_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id),
            FOREIGN KEY(placed_by_staff_id) REFERENCES staff_users(id),
            FOREIGN KEY(released_by_staff_id) REFERENCES staff_users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_legal_holds_account_status
        ON account_legal_holds (account_id, status, placed_at)
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_account_legal_holds_active_account
        ON account_legal_holds (account_id)
        WHERE status = 'active'
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS customer_auth_tokens (
            id BIGSERIAL PRIMARY KEY,
            customer_user_id BIGINT NOT NULL,
            purpose TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            expires_at TEXT NOT NULL,
            consumed_at TEXT,
            requested_ip_hash TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(customer_user_id) REFERENCES customer_users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_customer_auth_tokens_user_purpose
        ON customer_auth_tokens (customer_user_id, purpose, created_at)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS auth_rate_limits (
            scope TEXT NOT NULL,
            identity_hash TEXT NOT NULL,
            window_start_epoch BIGINT NOT NULL,
            attempt_count INTEGER NOT NULL,
            blocked_until_epoch BIGINT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (scope, identity_hash)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS report_artifacts (
            filename TEXT PRIMARY KEY,
            account_id BIGINT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_report_artifacts_account_id
        ON report_artifacts (account_id, created_at)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_events (
            id BIGSERIAL PRIMARY KEY,
            occurred_at TEXT NOT NULL,
            actor_type TEXT NOT NULL,
            actor_id BIGINT,
            action TEXT NOT NULL,
            account_id BIGINT,
            target_type TEXT,
            target_id TEXT,
            request_id TEXT NOT NULL,
            remote_hash TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            previous_hash TEXT,
            event_hash TEXT,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute("ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS previous_hash TEXT")
    conn.execute("ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS event_hash TEXT")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_audit_events_account_time
        ON audit_events (account_id, occurred_at)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_audit_events_action_time
        ON audit_events (action, occurred_at)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS processed_stripe_events (
            event_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            created BIGINT,
            subscription_id TEXT,
            processed_at TEXT NOT NULL
        )
        """
    )
    conn.execute("ALTER TABLE processed_stripe_events ADD COLUMN IF NOT EXISTS subscription_id TEXT")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_processed_stripe_events_subscription
        ON processed_stripe_events (subscription_id, created)
        """
    )
    ensure_audit_removals_table(conn)
    backfill_audit_event_hashes(conn)
    billing_columns = table_columns(conn, "customer_billing")
    if not billing_columns:
        create_customer_billing_table(conn)
    elif "account_id" not in billing_columns:
        migrate_legacy_customer_billing(conn)
    conn.execute("ALTER TABLE customer_billing ADD COLUMN IF NOT EXISTS payments_customer_id TEXT")
    conn.execute("ALTER TABLE customer_billing ADD COLUMN IF NOT EXISTS payments_order_id TEXT")
    conn.execute("ALTER TABLE customer_billing ADD COLUMN IF NOT EXISTS payments_checkout_session_id TEXT")
    conn.execute("ALTER TABLE customer_billing ADD COLUMN IF NOT EXISTS payments_receipt_id TEXT")
    conn.execute("ALTER TABLE customer_billing ADD COLUMN IF NOT EXISTS stripe_customer_id TEXT")
    conn.execute("ALTER TABLE customer_billing ADD COLUMN IF NOT EXISTS stripe_subscription_id TEXT")
    conn.execute("ALTER TABLE customer_billing ADD COLUMN IF NOT EXISTS stripe_payment_intent_id TEXT")
    conn.execute("ALTER TABLE customer_billing ADD COLUMN IF NOT EXISTS stripe_payment_reference TEXT")
    conn.execute("ALTER TABLE customer_billing ADD COLUMN IF NOT EXISTS stripe_receipt_url TEXT")
    conn.execute("ALTER TABLE customer_billing ADD COLUMN IF NOT EXISTS stripe_amount_total BIGINT")
    conn.execute("ALTER TABLE customer_billing ADD COLUMN IF NOT EXISTS stripe_currency TEXT")
    ensure_affiliate_tables(conn)
    conn.execute("ALTER TABLE customer_billing ADD COLUMN IF NOT EXISTS account_id BIGINT")
    backfill_billing_accounts(conn)
    duplicate_account = conn.execute(
        """
        SELECT account_id
        FROM customer_billing
        WHERE account_id IS NOT NULL
        GROUP BY account_id
        HAVING COUNT(*) > 1
        LIMIT 1
        """
    ).fetchone()
    if duplicate_account is not None:
        raise RuntimeError(
            "Multiple billing rows map to one electric account; resolve the account mapping before restarting."
        )
    seed_commission_registry(conn)


def migrate_database(conn: DatabaseConnection) -> None:
    migrate_database_tables(conn)
    # The blank "primary" account older versions kept in every database: gone once nothing is filed under it.
    account_cleanup.remove_empty_placeholder(sys.modules[__name__], conn)


def migrate_database_tables(conn: DatabaseConnection) -> None:
    national_grid.ensure_schema(conn)
    xcel.ensure_schema(conn)
    coned_oru.ensure_schema(conn)
    utility_onboarding.ensure_schema(conn)
    utility_requirements.ensure_schema(sys.modules[__name__], conn)
    if conn.kind == "postgres":
        migrate_database_postgres(conn)
        ensure_equipment_history_table(conn)
        migrate_staff_roles(conn)
        ensure_interval_sources(conn)
        return

    ensure_accounts_table(conn)
    imported_columns = table_columns(conn, "imported_files")
    needs_imported_migration = (
        not imported_columns
        or "account_id" not in imported_columns
        or "service_point_id" not in imported_columns
        or len(conn.execute("PRAGMA index_list(imported_files)").fetchall()) == 0
    )
    if needs_imported_migration:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS imported_files_new (
                account_id INTEGER NOT NULL,
                path TEXT NOT NULL,
                modified_time REAL NOT NULL,
                interval_count INTEGER NOT NULL,
                imported_at TEXT NOT NULL,
                service_point_id TEXT,
                PRIMARY KEY (account_id, path),
                FOREIGN KEY(account_id) REFERENCES accounts(id)
            )
            """
        )
        if imported_columns and conn.execute("SELECT 1 FROM imported_files LIMIT 1").fetchone() is not None:
            conn.execute(
                """
                INSERT OR REPLACE INTO imported_files_new (
                    path, account_id, modified_time, interval_count, imported_at, service_point_id
                )
                SELECT path, ?, modified_time, interval_count, imported_at, NULL
                FROM imported_files
                """,
                (legacy_account_id(conn),),
            )
        if imported_columns:
            conn.execute("DROP TABLE imported_files")
        conn.execute("ALTER TABLE imported_files_new RENAME TO imported_files")
    else:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS imported_files (
                account_id INTEGER NOT NULL,
                path TEXT NOT NULL,
                modified_time REAL NOT NULL,
                interval_count INTEGER NOT NULL,
                imported_at TEXT NOT NULL,
                service_point_id TEXT,
                PRIMARY KEY (account_id, path),
                FOREIGN KEY(account_id) REFERENCES accounts(id)
            )
            """
        )

    interval_columns = table_columns(conn, "interval_readings")
    if not interval_columns or "account_id" not in interval_columns:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS interval_readings_new (
                account_id INTEGER NOT NULL,
                start_epoch INTEGER NOT NULL,
                duration_s INTEGER NOT NULL,
                wh REAL NOT NULL,
                source_path TEXT NOT NULL,
                imported_at TEXT NOT NULL,
                PRIMARY KEY (account_id, start_epoch, duration_s),
                FOREIGN KEY(account_id) REFERENCES accounts(id)
            )
            """
        )
        if interval_columns and conn.execute("SELECT 1 FROM interval_readings LIMIT 1").fetchone() is not None:
            conn.execute(
                """
                INSERT OR REPLACE INTO interval_readings_new (
                    account_id, start_epoch, duration_s, wh, source_path, imported_at
                )
                SELECT ?, start_epoch, duration_s, wh, source_path, imported_at
                FROM interval_readings
                """,
                (legacy_account_id(conn),),
            )
        if interval_columns:
            conn.execute("DROP TABLE interval_readings")
        conn.execute("ALTER TABLE interval_readings_new RENAME TO interval_readings")
    else:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS interval_readings (
                account_id INTEGER NOT NULL,
                start_epoch INTEGER NOT NULL,
                duration_s INTEGER NOT NULL,
                wh REAL NOT NULL,
                source_path TEXT NOT NULL,
                imported_at TEXT NOT NULL,
                PRIMARY KEY (account_id, start_epoch, duration_s),
                FOREIGN KEY(account_id) REFERENCES accounts(id)
            )
            """
        )

    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_interval_readings_account_start_epoch
        ON interval_readings (account_id, start_epoch)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_load_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            label TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            watts_each REAL NOT NULL,
            include_when_off INTEGER NOT NULL DEFAULT 0,
            notes TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_load_items_account_id
        ON account_load_items (account_id, id)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS household_profiles (
            account_id INTEGER PRIMARY KEY,
            address TEXT,
            zip_code TEXT,
            occupant_count INTEGER,
            year_built INTEGER,
            square_footage INTEGER,
            heating_system TEXT,
            cooling_system TEXT,
            water_heater TEXT,
            notes TEXT,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    household_columns = table_columns(conn, "household_profiles")
    if "zip_code" not in household_columns:
        conn.execute("ALTER TABLE household_profiles ADD COLUMN zip_code TEXT")
    if "latitude" not in household_columns:
        conn.execute("ALTER TABLE household_profiles ADD COLUMN latitude REAL")
    if "longitude" not in household_columns:
        conn.execute("ALTER TABLE household_profiles ADD COLUMN longitude REAL")
    if "weather_location" not in household_columns:
        conn.execute("ALTER TABLE household_profiles ADD COLUMN weather_location TEXT")
    if "jurisdiction_code" not in table_columns(conn, "household_profiles"):
        conn.execute("ALTER TABLE household_profiles ADD COLUMN jurisdiction_code TEXT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS weather_daily_cache (
            account_id INTEGER NOT NULL,
            weather_date TEXT NOT NULL,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            timezone TEXT NOT NULL,
            location_name TEXT,
            data_json TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (account_id, weather_date),
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_access_emails (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            email TEXT NOT NULL,
            full_name TEXT,
            access_level TEXT NOT NULL DEFAULT 'Viewer',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(account_id, email),
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_access_emails_account_id
        ON account_access_emails (account_id, email)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS commission_organizations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            registry_key TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            jurisdiction_code TEXT NOT NULL,
            jurisdiction_type TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS commission_domains (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            commission_id INTEGER NOT NULL,
            domain TEXT NOT NULL UNIQUE,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(commission_id) REFERENCES commission_organizations(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_commission_access (
            account_id INTEGER NOT NULL,
            commission_id INTEGER NOT NULL,
            access_scope TEXT NOT NULL DEFAULT 'read_only',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(account_id, commission_id),
            FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE,
            FOREIGN KEY(commission_id) REFERENCES commission_organizations(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            note_date TEXT NOT NULL,
            body TEXT NOT NULL,
            author_kind TEXT NOT NULL,
            author_label TEXT NOT NULL,
            customer_user_id INTEGER,
            staff_user_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_notes_account_id
        ON account_notes (account_id, note_date, created_at, id)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS utility_connections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            provider_name TEXT NOT NULL,
            connection_label TEXT NOT NULL,
            access_method TEXT NOT NULL,
            access_identifier TEXT,
            secret_hash TEXT,
            secret_token TEXT,
            secret_last4 TEXT,
            status TEXT NOT NULL,
            last_sync_at TEXT,
            last_sync_status TEXT,
            last_sync_error TEXT,
            last_sync_attempt_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    utility_columns = table_columns(conn, "utility_connections")
    if "secret_token" not in utility_columns:
        conn.execute("ALTER TABLE utility_connections ADD COLUMN secret_token TEXT")
    if "last_sync_status" not in utility_columns:
        conn.execute("ALTER TABLE utility_connections ADD COLUMN last_sync_status TEXT")
    if "last_sync_error" not in utility_columns:
        conn.execute("ALTER TABLE utility_connections ADD COLUMN last_sync_error TEXT")
    if "last_sync_attempt_at" not in utility_columns:
        conn.execute("ALTER TABLE utility_connections ADD COLUMN last_sync_attempt_at TEXT")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_utility_connections_account_id
        ON utility_connections (account_id, provider_name)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS staff_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL UNIQUE,
            full_name TEXT NOT NULL,
            role TEXT NOT NULL,
            password_hash TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            invite_token TEXT,
            invite_token_hash TEXT,
            invite_expires_at TEXT,
            auth_version INTEGER NOT NULL DEFAULT 1,
            mfa_secret_token TEXT,
            mfa_pending_secret_token TEXT,
            mfa_pending_created_at TEXT,
            mfa_enabled_at TEXT,
            mfa_last_counter INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_login_at TEXT
        )
        """
    )
    staff_columns = table_columns(conn, "staff_users")
    if "invite_token_hash" not in staff_columns:
        conn.execute("ALTER TABLE staff_users ADD COLUMN invite_token_hash TEXT")
    if "auth_version" not in staff_columns:
        conn.execute("ALTER TABLE staff_users ADD COLUMN auth_version INTEGER NOT NULL DEFAULT 1")
    if "mfa_secret_token" not in staff_columns:
        conn.execute("ALTER TABLE staff_users ADD COLUMN mfa_secret_token TEXT")
    if "mfa_pending_secret_token" not in staff_columns:
        conn.execute("ALTER TABLE staff_users ADD COLUMN mfa_pending_secret_token TEXT")
    if "mfa_pending_created_at" not in staff_columns:
        conn.execute("ALTER TABLE staff_users ADD COLUMN mfa_pending_created_at TEXT")
    if "mfa_enabled_at" not in staff_columns:
        conn.execute("ALTER TABLE staff_users ADD COLUMN mfa_enabled_at TEXT")
    if "mfa_last_counter" not in staff_columns:
        conn.execute("ALTER TABLE staff_users ADD COLUMN mfa_last_counter INTEGER")
    legacy_invites = conn.execute(
        "SELECT id, invite_token FROM staff_users WHERE invite_token IS NOT NULL AND invite_token_hash IS NULL"
    ).fetchall()
    for legacy_invite in legacy_invites:
        conn.execute(
            "UPDATE staff_users SET invite_token = NULL, invite_token_hash = ? WHERE id = ?",
            (staff_invite_token_hash(str(legacy_invite["invite_token"])), int(legacy_invite["id"])),
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS staff_auth_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            staff_user_id INTEGER NOT NULL,
            purpose TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            expires_at TEXT NOT NULL,
            consumed_at TEXT,
            requested_ip_hash TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(staff_user_id) REFERENCES staff_users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_staff_auth_tokens_user_purpose
        ON staff_auth_tokens (staff_user_id, purpose, created_at)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS staff_commission_access (
            staff_user_id INTEGER PRIMARY KEY,
            commission_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(staff_user_id) REFERENCES staff_users(id) ON DELETE CASCADE,
            FOREIGN KEY(commission_id) REFERENCES commission_organizations(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS staff_mfa_recovery_codes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            staff_user_id INTEGER NOT NULL,
            code_hash TEXT NOT NULL UNIQUE,
            consumed_at TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(staff_user_id) REFERENCES staff_users(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_staff_mfa_recovery_user
        ON staff_mfa_recovery_codes (staff_user_id, consumed_at)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS passkey_credentials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_kind TEXT NOT NULL,
            actor_id INTEGER NOT NULL,
            credential_id TEXT NOT NULL UNIQUE,
            nickname TEXT,
            public_key TEXT NOT NULL,
            sign_count INTEGER NOT NULL DEFAULT 0,
            transports TEXT,
            last_used_at TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(actor_kind, actor_id, credential_id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_passkey_credentials_actor
        ON passkey_credentials (actor_kind, actor_id, is_active)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS customer_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL UNIQUE,
            full_name TEXT NOT NULL,
            password_hash TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            email_verified_at TEXT,
            auth_version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_login_at TEXT
        )
        """
    )
    customer_columns = table_columns(conn, "customer_users")
    if "email_verified_at" not in customer_columns:
        conn.execute("ALTER TABLE customer_users ADD COLUMN email_verified_at TEXT")
        conn.execute("UPDATE customer_users SET email_verified_at = created_at WHERE email_verified_at IS NULL")
    if "auth_version" not in customer_columns:
        conn.execute("ALTER TABLE customer_users ADD COLUMN auth_version INTEGER NOT NULL DEFAULT 1")
    if "last_account_id" not in customer_columns:
        conn.execute("ALTER TABLE customer_users ADD COLUMN last_account_id BIGINT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS customer_policy_acceptances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_user_id INTEGER NOT NULL,
            terms_version TEXT NOT NULL,
            privacy_version TEXT NOT NULL,
            accepted_at TEXT NOT NULL,
            remote_hash TEXT,
            user_agent_hash TEXT,
            UNIQUE(customer_user_id, terms_version, privacy_version),
            FOREIGN KEY(customer_user_id) REFERENCES customer_users(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_data_authorizations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            customer_user_id INTEGER NOT NULL,
            authorization_version TEXT NOT NULL,
            authorization_scope TEXT NOT NULL,
            status TEXT NOT NULL,
            granted_at TEXT NOT NULL,
            revoked_at TEXT,
            remote_hash TEXT,
            user_agent_hash TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE,
            FOREIGN KEY(customer_user_id) REFERENCES customer_users(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_data_authorizations_account_status
        ON account_data_authorizations (account_id, status, updated_at)
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_account_data_authorizations_active_user
        ON account_data_authorizations (account_id, customer_user_id)
        WHERE status = 'active'
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_data_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            customer_user_id INTEGER NOT NULL,
            request_type TEXT NOT NULL,
            status TEXT NOT NULL,
            requested_at TEXT NOT NULL,
            canceled_at TEXT,
            reviewed_at TEXT,
            reviewed_by_staff_id INTEGER,
            review_note TEXT,
            completed_at TEXT,
            completed_by_staff_id INTEGER,
            policy_version TEXT,
            completion_note TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id),
            FOREIGN KEY(customer_user_id) REFERENCES customer_users(id),
            FOREIGN KEY(reviewed_by_staff_id) REFERENCES staff_users(id),
            FOREIGN KEY(completed_by_staff_id) REFERENCES staff_users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_data_requests_status_time
        ON account_data_requests (status, requested_at, id)
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_account_data_requests_open_customer
        ON account_data_requests (account_id, customer_user_id, request_type)
        WHERE status IN ('pending', 'approved')
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_legal_holds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            status TEXT NOT NULL,
            reason TEXT NOT NULL,
            placed_by_staff_id INTEGER NOT NULL,
            placed_at TEXT NOT NULL,
            released_by_staff_id INTEGER,
            released_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id),
            FOREIGN KEY(placed_by_staff_id) REFERENCES staff_users(id),
            FOREIGN KEY(released_by_staff_id) REFERENCES staff_users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_legal_holds_account_status
        ON account_legal_holds (account_id, status, placed_at)
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_account_legal_holds_active_account
        ON account_legal_holds (account_id)
        WHERE status = 'active'
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS customer_auth_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_user_id INTEGER NOT NULL,
            purpose TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            expires_at TEXT NOT NULL,
            consumed_at TEXT,
            requested_ip_hash TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(customer_user_id) REFERENCES customer_users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_customer_auth_tokens_user_purpose
        ON customer_auth_tokens (customer_user_id, purpose, created_at)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS auth_rate_limits (
            scope TEXT NOT NULL,
            identity_hash TEXT NOT NULL,
            window_start_epoch INTEGER NOT NULL,
            attempt_count INTEGER NOT NULL,
            blocked_until_epoch INTEGER,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (scope, identity_hash)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS report_artifacts (
            filename TEXT PRIMARY KEY,
            account_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_report_artifacts_account_id
        ON report_artifacts (account_id, created_at)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            occurred_at TEXT NOT NULL,
            actor_type TEXT NOT NULL,
            actor_id INTEGER,
            action TEXT NOT NULL,
            account_id INTEGER,
            target_type TEXT,
            target_id TEXT,
            request_id TEXT NOT NULL,
            remote_hash TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            previous_hash TEXT,
            event_hash TEXT,
            FOREIGN KEY(account_id) REFERENCES accounts(id)
        )
        """
    )
    audit_columns = table_columns(conn, "audit_events")
    if "previous_hash" not in audit_columns:
        conn.execute("ALTER TABLE audit_events ADD COLUMN previous_hash TEXT")
    if "event_hash" not in audit_columns:
        conn.execute("ALTER TABLE audit_events ADD COLUMN event_hash TEXT")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_audit_events_account_time
        ON audit_events (account_id, occurred_at)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_audit_events_action_time
        ON audit_events (action, occurred_at)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS processed_stripe_events (
            event_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            created INTEGER,
            subscription_id TEXT,
            processed_at TEXT NOT NULL
        )
        """
    )
    if "subscription_id" not in table_columns(conn, "processed_stripe_events"):
        conn.execute("ALTER TABLE processed_stripe_events ADD COLUMN subscription_id TEXT")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_processed_stripe_events_subscription
        ON processed_stripe_events (subscription_id, created)
        """
    )
    ensure_audit_removals_table(conn)
    backfill_audit_event_hashes(conn)
    billing_columns = table_columns(conn, "customer_billing")
    if not billing_columns:
        create_customer_billing_table(conn)
        billing_columns = table_columns(conn, "customer_billing")
    elif "account_id" not in billing_columns:
        migrate_legacy_customer_billing(conn)
        billing_columns = table_columns(conn, "customer_billing")
    if "payments_customer_id" not in billing_columns:
        conn.execute("ALTER TABLE customer_billing ADD COLUMN payments_customer_id TEXT")
    if "payments_order_id" not in billing_columns:
        conn.execute("ALTER TABLE customer_billing ADD COLUMN payments_order_id TEXT")
    if "payments_checkout_session_id" not in billing_columns:
        conn.execute("ALTER TABLE customer_billing ADD COLUMN payments_checkout_session_id TEXT")
    if "payments_receipt_id" not in billing_columns:
        conn.execute("ALTER TABLE customer_billing ADD COLUMN payments_receipt_id TEXT")
    if "stripe_customer_id" not in billing_columns:
        conn.execute("ALTER TABLE customer_billing ADD COLUMN stripe_customer_id TEXT")
    if "stripe_subscription_id" not in billing_columns:
        conn.execute("ALTER TABLE customer_billing ADD COLUMN stripe_subscription_id TEXT")
    if "stripe_payment_intent_id" not in billing_columns:
        conn.execute("ALTER TABLE customer_billing ADD COLUMN stripe_payment_intent_id TEXT")
    if "stripe_payment_reference" not in billing_columns:
        conn.execute("ALTER TABLE customer_billing ADD COLUMN stripe_payment_reference TEXT")
    if "stripe_receipt_url" not in billing_columns:
        conn.execute("ALTER TABLE customer_billing ADD COLUMN stripe_receipt_url TEXT")
    if "stripe_amount_total" not in billing_columns:
        conn.execute("ALTER TABLE customer_billing ADD COLUMN stripe_amount_total INTEGER")
    if "stripe_currency" not in billing_columns:
        conn.execute("ALTER TABLE customer_billing ADD COLUMN stripe_currency TEXT")
    ensure_affiliate_tables(conn)
    if "account_id" not in billing_columns:
        conn.execute("ALTER TABLE customer_billing ADD COLUMN account_id INTEGER")
        backfill_billing_accounts(conn)
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_customer_billing_account_id ON customer_billing (account_id)")
    ensure_equipment_history_table(conn)
    seed_commission_registry(conn)
    migrate_staff_roles(conn)
    ensure_interval_sources(conn)


def clean_email(value: str | None) -> str:
    normalized = (value or "").strip().lower()
    if (
        len(normalized) > 254
        or not re.fullmatch(r"[^@\s]+@[^@\s]+", normalized)
        or any(ord(character) < 32 or ord(character) == 127 for character in normalized)
    ):
        raise ValueError("Enter a valid email address.")
    return normalized


def clean_password(value: str | None) -> str:
    password = value or ""
    if len(password) < 10:
        raise ValueError("Use at least 10 characters for the password.")
    if len(password) > 256:
        raise ValueError("Use a password with 256 characters or fewer.")
    return password


def seed_commission_registry(conn: DatabaseConnection) -> None:
    """Keep the list of commissions in step with commission_directory. Nobody is given access here."""
    timestamp = timestamp_now()
    for entry in COMMISSION_REGISTRY_SEED:
        conn.execute(
            """
            INSERT INTO commission_organizations (
                registry_key, name, jurisdiction_code, jurisdiction_type,
                website, source_url, verified_on, coverage_note,
                is_active, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(registry_key) DO UPDATE SET
                name = excluded.name,
                jurisdiction_code = excluded.jurisdiction_code,
                jurisdiction_type = excluded.jurisdiction_type,
                website = excluded.website,
                source_url = excluded.source_url,
                verified_on = excluded.verified_on,
                coverage_note = excluded.coverage_note,
                is_active = 1,
                updated_at = excluded.updated_at
            """,
            (
                str(entry["key"]),
                str(entry["name"]),
                str(entry["jurisdiction_code"]),
                str(entry["jurisdiction_type"]),
                entry.get("website"),
                entry.get("source_url"),
                entry.get("verified_on"),
                entry.get("coverage_note"),
                timestamp,
                timestamp,
            ),
        )
        commission_row = conn.execute(
            "SELECT id FROM commission_organizations WHERE registry_key = ?",
            (str(entry["key"]),),
        ).fetchone()
        if commission_row is None:
            continue
        for domain in entry.get("domains", ()):
            conn.execute(
                """
                INSERT INTO commission_domains (
                    commission_id, domain, is_active, created_at, updated_at
                )
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                    commission_id = excluded.commission_id,
                    is_active = 1,
                    updated_at = excluded.updated_at
                """,
                (int(commission_row["id"]), str(domain).lower(), timestamp, timestamp),
            )


def commission_domain_for_email(email: str | None) -> str:
    normalized = clean_email(email)
    return normalized.rsplit("@", 1)[1]


def get_commission_for_email(email: str | None) -> dict[str, object] | None:
    try:
        domain = commission_domain_for_email(email)
    except ValueError:
        return None
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT commission_organizations.id, commission_organizations.registry_key,
                   commission_organizations.name, commission_organizations.jurisdiction_code,
                   commission_organizations.jurisdiction_type
            FROM commission_domains
            JOIN commission_organizations ON commission_organizations.id = commission_domains.commission_id
            WHERE commission_domains.domain = ?
              AND commission_domains.is_active = 1
              AND commission_organizations.is_active = 1
            """,
            (domain,),
        ).fetchone()
    return None if row is None else dict(row)


def get_staff_commission_access(staff_user_id: int | None) -> dict[str, object] | None:
    if staff_user_id is None:
        return None
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT commission_organizations.id, commission_organizations.registry_key,
                   commission_organizations.name, commission_organizations.jurisdiction_code,
                   commission_organizations.jurisdiction_type, staff_commission_access.approved_at
            FROM staff_commission_access
            JOIN commission_organizations ON commission_organizations.id = staff_commission_access.commission_id
            WHERE staff_commission_access.staff_user_id = ?
              AND commission_organizations.is_active = 1
            """,
            (int(staff_user_id),),
        ).fetchone()
    if row is not None:
        return dict(row)
    return get_commission_preview(int(staff_user_id))


COMMISSION_PREVIEW_SESSION_KEY = "commission_preview"


def get_commission_preview(staff_user_id: int) -> dict[str, object] | None:
    """The commission a Commissioner is previewing in this browser session, if any.

    While previewing, every permission check treats the Commissioner exactly like a
    member of that commission: read-only, limited to its jurisdiction.
    """
    if not has_request_context():
        return None
    preview = session.get(COMMISSION_PREVIEW_SESSION_KEY)
    if not isinstance(preview, dict) or int(preview.get("staff_user_id") or 0) != int(staff_user_id):
        return None
    commission = get_commission_organization(int(preview.get("commission_id") or 0))
    if commission is None:
        return None
    return {**commission, "preview": True}


def get_commission_organization(commission_id: int) -> dict[str, object] | None:
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT id, registry_key, name, jurisdiction_code, jurisdiction_type
            FROM commission_organizations
            WHERE id = ? AND is_active = 1
            """,
            (int(commission_id),),
        ).fetchone()
    return None if row is None else dict(row)


def list_commission_organizations() -> list[dict[str, object]]:
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, registry_key, name, jurisdiction_code, jurisdiction_type
            FROM commission_organizations
            WHERE is_active = 1
            ORDER BY name
            """
        ).fetchall()
    return [dict(row) for row in rows]


def infer_jurisdiction_code(address: str | None, energy_company: str | None = None) -> str | None:
    """The state a home is in, for matching it to the commission that covers that state."""
    state = commission_review.state_from_address(address)
    if state:
        return state
    text = f"{address or ''} {energy_company or ''}".lower()
    if re.search(r"(?:^|[\s,])(?:nc|north carolina)(?:$|[\s,.-])", text):
        return "NC"
    return None


def commission_can_view_account(staff_user_id: int, account_number: str | None) -> bool:
    """True only while the home's owner has sharing turned on for this reviewer's commission."""
    commission = get_staff_commission_access(int(staff_user_id))
    return commission_review.can_view(sys.modules[__name__], commission, normalize_account_number(account_number))


def list_commission_accounts(staff_user_id: int) -> list[dict[str, object]]:
    return commission_review.allowed_accounts(sys.modules[__name__], get_staff_commission_access(int(staff_user_id)))


def ensure_commission_staff_user(email: str, full_name: str | None = None) -> dict[str, object] | None:
    commission = get_commission_for_email(email)
    if commission is None:
        return None
    normalized_email = clean_email(email)
    normalized_name = clean_form_text(full_name, "name", max_length=120) or normalized_email
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        row = conn.execute("SELECT id FROM staff_users WHERE email = ?", (normalized_email,)).fetchone()
        if row is None:
            conn.execute(
                """
                INSERT INTO staff_users (
                    email, full_name, role, password_hash, is_active,
                    invite_token, invite_token_hash, invite_expires_at,
                    auth_version, created_at, updated_at, last_login_at
                )
                VALUES (?, ?, 'Auditor', NULL, 1, NULL, NULL, NULL, 1, ?, ?, NULL)
                """,
                (normalized_email, normalized_name, timestamp, timestamp),
            )
            row = conn.execute("SELECT id FROM staff_users WHERE email = ?", (normalized_email,)).fetchone()
        staff_id = int(row["id"])
        conn.execute(
            """
            INSERT INTO staff_commission_access (staff_user_id, commission_id, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(staff_user_id) DO UPDATE SET
                commission_id = excluded.commission_id, updated_at = excluded.updated_at
            """,
            (staff_id, int(commission["id"]), timestamp, timestamp),
        )
        conn.commit()
    return get_staff_user_by_id(staff_id)


class EmailVerificationRequired(ValueError):
    def __init__(self, customer_user: dict[str, object]):
        super().__init__("Confirm your email address before signing in.")
        self.customer_user = customer_user


def runtime_environment() -> str:
    return (os.getenv("POWER_ENV") or "development").strip().lower()


def is_production_environment() -> bool:
    return runtime_environment() == "production"


def get_app_secret() -> str:
    return (os.getenv("POWER_APP_SECRET") or DEFAULT_APP_SECRET).strip()


def get_audit_signing_key() -> str:
    configured = (os.getenv("POWER_AUDIT_SIGNING_KEY") or "").strip()
    if configured:
        return configured
    if is_production_environment():
        raise RuntimeError("POWER_AUDIT_SIGNING_KEY is required in production.")
    return f"local-audit:{get_app_secret()}"


def email_delivery_backend() -> str:
    return (os.getenv("POWER_EMAIL_BACKEND") or "disabled").strip().lower()


def email_verification_required() -> bool:
    return email_delivery_backend() != "disabled"


def data_deletion_policy_version() -> str:
    return (os.getenv("POWER_DATA_DELETION_POLICY_VERSION") or "").strip()[:100]


def data_deletion_execution_status() -> dict[str, object]:
    requested = (os.getenv("POWER_DATA_DELETION_ENABLED") or "false").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    policy_version = data_deletion_policy_version()
    return {
        "enabled": bool(requested and policy_version),
        "requested": requested,
        "policy_version": policy_version,
    }


def get_email_sender() -> str:
    return (os.getenv("POWER_EMAIL_FROM") or "").strip()


def get_email_reply_to() -> str:
    return (os.getenv("POWER_EMAIL_REPLY_TO") or "").strip()


def get_email_region() -> str:
    return (os.getenv("POWER_EMAIL_REGION") or "us-east-1").strip()


VOICE_TOKEN_SECONDS = 120


def voice_inventory_settings() -> dict[str, object]:
    """Voice inventory runs in a separate service. Off unless every setting is present."""
    url = (os.getenv("POWER_VOICE_URL") or "").strip()
    secret = (os.getenv("POWER_VOICE_SHARED_SECRET") or "").strip()
    requested = (os.getenv("POWER_VOICE_ENABLED") or "false").strip().lower() in {"1", "true", "yes"}
    allowed = {
        email.strip().lower()
        for email in (os.getenv("POWER_VOICE_ALLOWED_EMAILS") or "").split(",")
        if email.strip()
    }
    valid_url = bool(re.fullmatch(r"wss://[A-Za-z0-9.-]+(?::\d+)?(/[A-Za-z0-9._~/-]*)?", url)) or (
        not is_production_environment() and bool(re.fullmatch(r"ws://(localhost|127\.0\.0\.1)(:\d+)?(/[A-Za-z0-9._~/-]*)?", url))
    )
    return {
        "enabled": bool(requested and valid_url and len(secret) >= 32),
        "url": url,
        "origin": re.sub(r"^(wss?://[^/]+).*$", r"\1", url) if valid_url else "",
        "secret": secret,
        "allowed_emails": allowed,
    }


def voice_inventory_available_for(email: object) -> bool:
    settings = voice_inventory_settings()
    if not settings["enabled"]:
        return False
    allowed = settings["allowed_emails"]
    return not allowed or str(email or "").strip().lower() in allowed


def issue_voice_token(account_number: str, subject: str, *, now: float | None = None) -> str:
    """Short-lived, single-account token the voice service checks with the shared secret."""
    settings = voice_inventory_settings()
    issued = int(now if now is not None else time.time())
    claims = {
        "acct": account_number,
        "sub": subject,
        "iat": issued,
        "exp": issued + VOICE_TOKEN_SECONDS,
        "nonce": secrets.token_urlsafe(12),
    }
    body = base64.urlsafe_b64encode(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode()).decode().rstrip("=")
    signature = hmac.new(str(settings["secret"]).encode(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{signature}"


def bedrock_enabled() -> bool:
    return (os.getenv("POWER_BEDROCK_ENABLED") or "false").strip().lower() in {"1", "true", "yes"}


def get_bedrock_region() -> str:
    return (os.getenv("POWER_BEDROCK_REGION") or os.getenv("AWS_REGION") or "us-east-1").strip()


def get_bedrock_model_id() -> str:
    return (os.getenv("POWER_BEDROCK_MODEL_ID") or "us.amazon.nova-2-lite-v1:0").strip()


def build_household_question_context(account_number: str, question: str, target_date: str | None = None) -> dict[str, object]:
    account = open_account(account_number)
    equipment = list_equipment_history(account_number)
    estimate = estimate_equipment_loads(equipment, target_date)
    context: dict[str, object] = {
        "question": question,
        "account": {"account_number": account.get("account_number"), "display_name": account.get("display_name")},
        "equipment_history": equipment,
        "estimate": estimate,
    }
    if target_date:
        settings = alert_rules.for_account(sys.modules[__name__], account_number)
        df, summary, baseline, alert_events = analyze_history_store(
            account_number=account_number,
            tz_name=settings["tz"],
            night_start_str=settings["night_start"],
            night_end_str=settings["night_end"],
            min_night_kw=settings["min_night_kw"],
            night_multiplier=settings["night_multiplier"],
            baseline_date=account.get("baseline_date"),
        )
        detail = build_day_detail(df, summary, alert_events, target_date, baseline_date=account.get("baseline_date"))
        context["meter_day"] = detail
        context["baseline_kw"] = baseline
    return context


def save_household_assistant_interaction(
    account_number: str,
    question: str,
    question_date: str | None,
    answer: str,
    used_bedrock: bool,
    customer_user_id: int | None = None,
) -> dict[str, object]:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        row = conn.execute(
            """
            INSERT INTO household_assistant_interactions (
                account_id, customer_user_id, question, question_date, answer,
                used_bedrock, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (account["id"], customer_user_id, question, question_date, answer, 1 if used_bedrock else 0, timestamp_now()),
        ).fetchone()
        conn.commit()
    return {"id": int(row["id"] if conn.kind == "postgres" else row[0])}


def list_household_assistant_interactions(account_number: str | None = None) -> list[dict[str, object]]:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        rows = conn.execute(
            """
            SELECT id, question, question_date, answer, used_bedrock, created_at
            FROM household_assistant_interactions
            WHERE account_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT 50
            """,
            (account["id"],),
        ).fetchall()
    return [dict(row) for row in rows]


def household_guide_enabled() -> bool:
    """The Household Guide is switched off for now. Its page, links and API stay out of reach until
    POWER_HOUSEHOLD_GUIDE is set; nothing it saved is removed."""
    return (os.getenv("POWER_HOUSEHOLD_GUIDE") or "").strip().lower() in {"1", "true", "yes"}


def invoke_bedrock_household_assistant(context: dict[str, object]) -> str | None:
    if not bedrock_enabled() or boto3 is None:
        return None
    prompt = (
        "You are the Home Energy Watch household energy analyst. Answer the user's question using only the supplied "
        "account context. Separate measured facts, estimates, and hypotheses. Never identify a person or claim illegal "
        "activity from meter data. If the question asks what could cause a spike, provide a ranked list of plausible "
        "causes with evidence and missing evidence. Keep the answer concise and explain missing evidence.\n\n"
        f"CONTEXT:\n{json.dumps(context, default=str)}"
    )
    response = boto3.client("bedrock-runtime", region_name=get_bedrock_region()).converse(
        modelId=get_bedrock_model_id(),
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"maxTokens": 700, "temperature": 0.1},
    )
    content = response.get("output", {}).get("message", {}).get("content", [])
    text_parts = [str(item.get("text")) for item in content if item.get("text")]
    return "\n".join(text_parts).strip() or None


def extract_equipment_proposal(text: str) -> list[dict[str, object]]:
    """Turn an onboarding statement into proposed records; never saves without confirmation."""
    if bedrock_enabled() and boto3 is not None:
        prompt = (
            "Extract household equipment history from the user's statement. Return ONLY a JSON array. "
            "Each object must contain category, label, fuel_type, watts_each, quantity, duty_cycle, "
            "annual_hours, active_from, active_until, season_start, season_end, notes, confidence. "
            "Use null for unknown dates, use conservative typical estimates, and never invent a manufacturer "
            "or model. Treat inferred values as confidence 'typical_estimate'.\n\nSTATEMENT:\n" + text
        )
        response = boto3.client("bedrock-runtime", region_name=get_bedrock_region()).converse(
            modelId=get_bedrock_model_id(),
            messages=[{"role": "user", "content": [{"text": prompt}]}],
            inferenceConfig={"maxTokens": 1200, "temperature": 0.0},
        )
        content = response.get("output", {}).get("message", {}).get("content", [])
        raw = "\n".join(str(item.get("text")) for item in content if item.get("text")).strip()
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
    lowered = text.lower()
    proposed: list[dict[str, object]] = []
    if "80-gallon" in lowered and "water heater" in lowered:
        proposed.append({"category": "water_heating", "label": "80-gallon electric water heater", "fuel_type": "electric", "watts_each": 4500, "quantity": 1, "duty_cycle": 0.12, "annual_hours": 8760, "active_from": None, "active_until": None, "season_start": None, "season_end": None, "notes": "Extracted from onboarding statement; confirm dates.", "confidence": "user_reported"})
    if "gas tankless" in lowered and "water heater" in lowered:
        proposed.append({"category": "water_heating", "label": "Gas tankless water heater", "fuel_type": "gas", "watts_each": 100, "quantity": 1, "duty_cycle": 0.2, "annual_hours": 8760, "active_from": None, "active_until": None, "season_start": None, "season_end": None, "notes": "Gas consumption is outside the electric meter; controls may use a small amount of electricity.", "confidence": "user_reported"})
    if "electric tankless" in lowered:
        proposed.append({"category": "water_heating", "label": "Electric tankless water heater", "fuel_type": "electric", "watts_each": 3000, "quantity": 1, "duty_cycle": 0.1, "annual_hours": 2200, "active_from": None, "active_until": None, "season_start": "04-01", "season_end": "10-31", "notes": "Seasonal use inferred from onboarding statement; confirm dates.", "confidence": "user_reported"})
    if "greenhouse" in lowered and "light" in lowered:
        proposed.append({"category": "greenhouse_lighting", "label": "Greenhouse lighting", "fuel_type": "electric", "watts_each": 360, "quantity": 1, "duty_cycle": 1.0, "annual_hours": 8760, "active_from": None, "active_until": None, "season_start": None, "season_end": None, "notes": "Confirm fixture wattage and whether lights run continuously.", "confidence": "typical_estimate"})
    return proposed


def deterministic_household_answer(context: dict[str, object]) -> str:
    estimate = context.get("estimate") or {}
    meter_day = context.get("meter_day") or {}
    question = str(context.get("question") or "").strip()
    if meter_day and meter_day.get("current_day"):
        current = meter_day["current_day"]
        peak = current.get("max_kw")
        night = current.get("night_avg_kw")
        modeled = estimate.get("expected_peak_kw")
        answer = f"On {meter_day.get('date')}, the meter recorded a peak of {peak} kW"
        if night is not None:
            answer += f" and an overnight average of {night} kW"
        answer += "."
        if modeled is not None:
            answer += f" The current equipment model estimates an expected peak of {modeled} kW and a theoretical maximum of {estimate.get('theoretical_max_kw')} kW."
        candidates = [
            "1. HVAC or backup heat operating during the interval",
            "2. A large cycling load such as water heating, a dryer, range, or pump",
            "3. A continuous or newly relocated load not yet represented in the timeline",
        ]
        answer += " Possible causes, ranked for investigation: " + "; ".join(candidates) + ". This identifies a difference to investigate; it does not identify a particular device or person."
        return answer
    if estimate.get("active_equipment"):
        top = sorted(estimate["active_equipment"], key=lambda item: item["annual_kwh"], reverse=True)[:3]
        names = ", ".join(str(item["label"]) for item in top)
        return (
            f"The active equipment model estimates {estimate.get('annual_electric_kwh')} annual electric kWh, "
            f"an expected peak of {estimate.get('expected_peak_kw')} kW, and a theoretical maximum of "
            f"{estimate.get('theoretical_max_kw')} kW. The largest modeled contributors are {names}. "
            f"I treated your question as: {question}"
        )
    return "There is not enough household equipment history yet to estimate the cause. Add the major systems, appliances, fuel types, and replacement dates first."


def send_transactional_email(recipient: str, subject: str, text_body: str) -> None:
    """Send one message. A refusal by the mail service is noted for the Admin problems list, then raised as before."""
    try:
        deliver_transactional_email(recipient, subject, text_body)
    except Exception as exc:
        ops_queue.note_email_failure(sys.modules[__name__], recipient, subject, exc)
        raise
    ops_queue.note_email_sent(sys.modules[__name__], recipient, subject)


def deliver_transactional_email(recipient: str, subject: str, text_body: str) -> None:
    normalized_recipient = clean_email(recipient)
    backend = email_delivery_backend()
    if backend == "memory":
        if is_production_environment():
            raise RuntimeError("The in-memory email backend cannot run in production.")
        EMAIL_OUTBOX.append(
            {
                "recipient": normalized_recipient,
                "subject": subject,
                "text_body": text_body,
            }
        )
        return
    if backend != "ses":
        raise RuntimeError("Email delivery is not configured.")
    if boto3 is None:
        raise RuntimeError("Install boto3 to send account email through Amazon SES.")
    sender = get_email_sender()
    if not sender:
        raise RuntimeError("POWER_EMAIL_FROM is required for email delivery.")
    message: dict[str, object] = {
        "FromEmailAddress": sender,
        "Destination": {"ToAddresses": [normalized_recipient]},
        "Content": {
            "Simple": {
                "Subject": {"Data": subject, "Charset": "UTF-8"},
                "Body": {"Text": {"Data": text_body, "Charset": "UTF-8"}},
            }
        },
    }
    reply_to = get_email_reply_to()
    if reply_to:
        message["ReplyToAddresses"] = [reply_to]
    boto3.client("sesv2", region_name=get_email_region()).send_email(**message)


def get_data_encryption_keys() -> list[str]:
    """Comma-separated POWER_DATA_ENCRYPTION_KEY; the first key encrypts, all keys decrypt."""
    keys = [part.strip() for part in (os.getenv("POWER_DATA_ENCRYPTION_KEY") or "").split(",") if part.strip()]
    if not keys:
        if is_production_environment():
            raise RuntimeError("POWER_DATA_ENCRYPTION_KEY is required in production.")
        digest = hashlib.sha256(f"home-energy-watch:{get_app_secret()}".encode("utf-8")).digest()
        keys = [base64.urlsafe_b64encode(digest).decode("ascii")]
    return keys


def get_data_encryption_cipher() -> MultiFernet:
    try:
        return MultiFernet([Fernet(key.encode("ascii")) for key in get_data_encryption_keys()])
    except (TypeError, ValueError) as exc:
        raise RuntimeError("POWER_DATA_ENCRYPTION_KEY must be a valid Fernet key.") from exc


def validate_runtime_security() -> None:
    deletion_status = data_deletion_execution_status()
    if deletion_status["requested"] and not deletion_status["policy_version"]:
        raise RuntimeError(
            "POWER_DATA_DELETION_POLICY_VERSION is required when account-data deletion is enabled."
        )
    if not is_production_environment():
        return
    app_secret = get_app_secret()
    disallowed = {DEFAULT_APP_SECRET, "replace-with-a-long-random-secret", "change-me"}
    if app_secret in disallowed or len(app_secret) < 32:
        raise RuntimeError("POWER_APP_SECRET must be a unique value of at least 32 characters in production.")
    audit_signing_key = get_audit_signing_key()
    if len(audit_signing_key) < 32:
        raise RuntimeError("POWER_AUDIT_SIGNING_KEY must contain at least 32 characters in production.")
    public_base_url = (os.getenv("POWER_PUBLIC_BASE_URL") or "").strip()
    if not public_base_url.startswith("https://"):
        raise RuntimeError("POWER_PUBLIC_BASE_URL must use HTTPS in production.")
    database_url = (os.getenv("POWER_DATABASE_URL") or os.getenv("DATABASE_URL") or "").strip()
    parsed_database_url = urlsplit(database_url)
    if parsed_database_url.scheme not in {"postgres", "postgresql"} or not parsed_database_url.hostname:
        raise RuntimeError("POWER_DATABASE_URL must point to Postgres in production.")
    sslmode = parse_qs(parsed_database_url.query).get("sslmode", [""])[0].lower()
    if sslmode not in {"require", "verify-ca", "verify-full"}:
        raise RuntimeError("POWER_DATABASE_URL must require TLS in production.")
    if sslmode != "verify-full":
        # "require" encrypts but does not check the server certificate or host name.
        emit_application_log(
            "security.database_tls_unverified",
            sslmode=sslmode,
            recommendation="Use sslmode=verify-full with PGSSLROOTCERT pointing at the RDS CA bundle.",
        )
    get_data_encryption_cipher()
    if email_delivery_backend() != "ses":
        raise RuntimeError("POWER_EMAIL_BACKEND must be ses in production.")
    sender = get_email_sender()
    if "@" not in sender:
        raise RuntimeError("POWER_EMAIL_FROM must be a valid sender in production.")
    if boto3 is None:
        raise RuntimeError("boto3 is required for production email delivery.")


def auth_rate_limit_identity(scope: str, email: str | None, remote_address: str | None) -> str:
    normalized_email = (email or "").strip().lower()
    identity = f"{scope}:{normalized_email}:{remote_address or 'unknown'}"
    return hmac.new(get_app_secret().encode("utf-8"), identity.encode("utf-8"), hashlib.sha256).hexdigest()


def auth_rate_limit_status(scope: str, identity_hash: str, now_epoch: int | None = None) -> dict[str, int | bool]:
    now = int(time.time()) if now_epoch is None else int(now_epoch)
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT window_start_epoch, attempt_count, blocked_until_epoch
            FROM auth_rate_limits
            WHERE scope = ? AND identity_hash = ?
            """,
            (scope, identity_hash),
        ).fetchone()
    if row is None:
        return {"blocked": False, "retry_after": 0, "attempt_count": 0}
    blocked_until = int(row["blocked_until_epoch"] or 0)
    return {
        "blocked": blocked_until > now,
        "retry_after": max(0, blocked_until - now),
        "attempt_count": int(row["attempt_count"]),
    }


def count_rate_limit_attempt(
    conn,
    scope: str,
    identity_hash: str,
    now: int,
    window_seconds: int,
    block_at: int | None = None,
    block_seconds: int = 0,
) -> dict[str, int | None]:
    """Add one attempt in a single statement and return the row as it now stands.

    Reading the count and then writing count + 1 lets two requests that arrive together
    both read the same number, so one attempt goes uncounted. Here the database adds one
    to whatever is stored at the moment it writes, so every attempt is counted even when
    many arrive at once.
    """
    first_block = now + block_seconds if block_at is not None and block_at <= 1 else None
    conn.execute(
        """
        INSERT INTO auth_rate_limits (
            scope, identity_hash, window_start_epoch, attempt_count, blocked_until_epoch, updated_at
        )
        VALUES (?, ?, ?, 1, ?, ?)
        ON CONFLICT(scope, identity_hash) DO UPDATE SET
            window_start_epoch = CASE
                WHEN excluded.window_start_epoch - auth_rate_limits.window_start_epoch >= ?
                THEN excluded.window_start_epoch ELSE auth_rate_limits.window_start_epoch END,
            attempt_count = CASE
                WHEN excluded.window_start_epoch - auth_rate_limits.window_start_epoch >= ?
                THEN 1 ELSE auth_rate_limits.attempt_count + 1 END,
            blocked_until_epoch = CASE
                WHEN ? = 0 THEN auth_rate_limits.blocked_until_epoch
                WHEN (CASE
                    WHEN excluded.window_start_epoch - auth_rate_limits.window_start_epoch >= ?
                    THEN 1 ELSE auth_rate_limits.attempt_count + 1 END) >= ?
                THEN excluded.window_start_epoch + ? ELSE NULL END,
            updated_at = excluded.updated_at
        """,
        (
            scope, identity_hash, now, first_block, timestamp_now(),
            window_seconds, window_seconds,
            0 if block_at is None else 1, window_seconds, block_at or 0, block_seconds,
        ),
    )
    row = conn.execute(
        """
        SELECT window_start_epoch, attempt_count, blocked_until_epoch
        FROM auth_rate_limits
        WHERE scope = ? AND identity_hash = ?
        """,
        (scope, identity_hash),
    ).fetchone()
    return {
        "window_start": int(row["window_start_epoch"]),
        "attempt_count": int(row["attempt_count"]),
        "blocked_until": None if row["blocked_until_epoch"] is None else int(row["blocked_until_epoch"]),
    }


def record_auth_failure(scope: str, identity_hash: str, now_epoch: int | None = None) -> dict[str, int | bool]:
    now = int(time.time()) if now_epoch is None else int(now_epoch)
    with get_db_connection() as conn:
        counted = count_rate_limit_attempt(
            conn, scope, identity_hash, now, AUTH_RATE_LIMIT_WINDOW_SECONDS,
            block_at=AUTH_RATE_LIMIT_MAX_ATTEMPTS, block_seconds=AUTH_RATE_LIMIT_BLOCK_SECONDS,
        )
        conn.commit()
    blocked = counted["blocked_until"] is not None
    return {
        "blocked": blocked,
        "retry_after": AUTH_RATE_LIMIT_BLOCK_SECONDS if blocked else 0,
        "attempt_count": int(counted["attempt_count"]),
    }


def clear_auth_failures(scope: str, identity_hash: str) -> None:
    with get_db_connection() as conn:
        conn.execute(
            "DELETE FROM auth_rate_limits WHERE scope = ? AND identity_hash = ?",
            (scope, identity_hash),
        )
        conn.commit()


def consume_rate_limit(
    scope: str,
    identity: str,
    max_attempts: int,
    window_seconds: int,
    now_epoch: int | None = None,
) -> dict[str, int | bool]:
    """Fixed-window limiter stored alongside the auth limits; returns allowed and retry_after."""
    now = int(time.time()) if now_epoch is None else int(now_epoch)
    identity_hash = hmac.new(
        get_app_secret().encode("utf-8"), f"{scope}:{identity}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    with get_db_connection() as conn:
        # Every request is counted, allowed or not, in one statement. The request that
        # takes the count past the limit is the first one refused, however many arrive together.
        counted = count_rate_limit_attempt(conn, scope, identity_hash, now, window_seconds)
        conn.commit()
    if int(counted["attempt_count"]) > max_attempts:
        return {"allowed": False, "retry_after": max(1, int(counted["window_start"]) + window_seconds - now)}
    return {"allowed": True, "retry_after": 0}


def release_rate_limit(scope: str, identity: str) -> None:
    """Give back what consume_rate_limit counted, for something that did not happen after all."""
    identity_hash = hmac.new(
        get_app_secret().encode("utf-8"), f"{scope}:{identity}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    clear_auth_failures(scope, identity_hash)


def clean_role(value: str | None) -> str:
    normalized = (value or "").strip()
    if normalized not in STAFF_ROLES:
        raise ValueError("Choose a valid access role.")
    return normalized


def staff_invite_token_hash(token: str | None) -> str:
    value = (token or "").strip()
    if not value:
        return ""
    key = f"{get_app_secret()}:staff-invite".encode("utf-8")
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()


def staff_auth_token_hash(token: str | None) -> str:
    value = (token or "").strip()
    if not value:
        return ""
    key = f"{get_app_secret()}:staff-auth".encode("utf-8")
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()


def serialize_staff_user_row(row: sqlite3.Row | None) -> dict[str, object] | None:
    if row is None:
        return None
    mapping = dict(row)
    invite_pending = bool(mapping.get("invite_token_hash") or mapping.get("invite_token")) and not bool(
        mapping.get("password_hash")
    )
    return {
        "id": int(mapping["id"]),
        "email": mapping["email"],
        "full_name": mapping["full_name"],
        "role": mapping["role"],
        "is_active": bool(mapping["is_active"]),
        "invite_pending": invite_pending,
        "invite_expires_at": mapping.get("invite_expires_at"),
        "auth_version": int(mapping.get("auth_version") or 1),
        "mfa_enabled": bool(mapping.get("mfa_enabled_at")),
        "mfa_enabled_at": mapping.get("mfa_enabled_at"),
        "last_login_at": mapping.get("last_login_at"),
    }


def normalize_passkey_kind(kind: str | None) -> str:
    normalized = (kind or "").strip().lower()
    if normalized not in PASSKEY_USER_KINDS:
        raise ValueError("Choose a valid account type for passkeys.")
    return normalized


def passkey_session_key(kind: str, purpose: str) -> str:
    return f"{PASSKEY_SESSION_KEY_PREFIX}{kind}_{purpose}"


def normalize_passkey_json_value(value: object) -> object:
    if isinstance(value, dict):
        return {str(key): normalize_passkey_json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [normalize_passkey_json_value(item) for item in value]
    if isinstance(value, (bytes, bytearray)):
        return websafe_encode(bytes(value))
    if hasattr(value, "value") and not isinstance(value, str):
        return getattr(value, "value")
    return value


def serialize_passkey_state(state: dict[str, object] | None) -> dict[str, object] | None:
    if state is None:
        return None
    normalized = normalize_passkey_json_value(state)
    return normalized if isinstance(normalized, dict) else None


def passkey_rp_id(origin: str | None = None) -> str:
    base_origin = (origin or build_public_base_url()).rstrip("/")
    parsed = urlsplit(base_origin)
    hostname = parsed.hostname or current_request_host()
    return hostname.split(":", 1)[0]


def passkey_rp_entity(origin: str | None = None) -> PublicKeyCredentialRpEntity:
    return PublicKeyCredentialRpEntity(id=passkey_rp_id(origin), name=PASSKEY_ISSUER)


def build_passkey_server(origin: str | None = None) -> Fido2Server:
    expected_origin = (origin or build_public_base_url()).rstrip("/")
    return Fido2Server(
        passkey_rp_entity(expected_origin),
        verify_origin=lambda candidate: candidate == expected_origin,
    )


def passkey_user_entity(kind: str, user_id: int, email: str, display_name: str) -> PublicKeyCredentialUserEntity:
    return PublicKeyCredentialUserEntity(
        id=f"{kind}:{int(user_id)}".encode("utf-8"),
        name=email,
        display_name=display_name or email,
    )


def serialize_cose_key(public_key: CoseKey) -> str:
    payload: dict[str, object] = {}
    for key, value in dict(public_key).items():
        if isinstance(value, (bytes, bytearray)):
            payload[str(key)] = {"__type": "bytes", "value": websafe_encode(bytes(value))}
        else:
            payload[str(key)] = value
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def deserialize_cose_key(serialized: str) -> CoseKey:
    raw = json.loads(serialized)
    restored: dict[int, object] = {}
    for key, value in raw.items():
        if isinstance(value, dict) and value.get("__type") == "bytes":
            restored[int(key)] = websafe_decode(str(value.get("value") or ""))
        else:
            restored[int(key)] = value
    return CoseKey.parse(restored)


def passkey_credential_row_to_authenticator(row: sqlite3.Row | dict[str, object]) -> AttestedCredentialData:
    mapping = dict(row)
    credential_id = websafe_decode(str(mapping["credential_id"]))
    public_key = deserialize_cose_key(str(mapping["public_key"]))
    return AttestedCredentialData.create(
        Aaguid.NONE,
        credential_id,
        public_key,
    )


def serialize_passkey_credential_row(row: sqlite3.Row | None) -> dict[str, object] | None:
    if row is None:
        return None
    mapping = dict(row)
    transports_value = mapping.get("transports")
    try:
        transports = json.loads(transports_value) if transports_value else []
    except json.JSONDecodeError:
        transports = []
    return {
        "id": int(mapping["id"]),
        "actor_kind": mapping["actor_kind"],
        "actor_id": int(mapping["actor_id"]),
        "credential_id": mapping["credential_id"],
        "nickname": mapping.get("nickname") or "",
        "public_key": mapping["public_key"],
        "sign_count": int(mapping.get("sign_count") or 0),
        "transports": transports,
        "last_used_at": mapping.get("last_used_at"),
        "created_at": mapping.get("created_at"),
        "updated_at": mapping.get("updated_at"),
        "active": bool(mapping.get("is_active")),
    }


def list_passkey_credentials(actor_kind: str, actor_id: int) -> list[dict[str, object]]:
    kind = normalize_passkey_kind(actor_kind)
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, actor_kind, actor_id, credential_id, nickname, public_key, sign_count,
                   transports, last_used_at, is_active, created_at, updated_at
            FROM passkey_credentials
            WHERE actor_kind = ? AND actor_id = ?
            ORDER BY id DESC
            """,
            (kind, int(actor_id)),
        ).fetchall()
    return [credential for row in rows if (credential := serialize_passkey_credential_row(row)) is not None]


def list_passkey_descriptors(actor_kind: str, actor_id: int) -> list[PublicKeyCredentialDescriptor]:
    descriptors: list[PublicKeyCredentialDescriptor] = []
    for credential in list_passkey_credentials(actor_kind, actor_id):
        if not credential["active"]:
            continue
        descriptors.append(
            PublicKeyCredentialDescriptor(
                type=PublicKeyCredentialType.PUBLIC_KEY,
                id=websafe_decode(str(credential["credential_id"])),
            )
        )
    return descriptors


def create_passkey_credential(
    actor_kind: str,
    actor_id: int,
    credential_id: bytes,
    public_key: CoseKey,
    nickname: str | None = None,
    transports: list[str] | None = None,
    sign_count: int = 0,
) -> dict[str, object]:
    kind = normalize_passkey_kind(actor_kind)
    timestamp = timestamp_now()
    encoded_credential_id = websafe_encode(credential_id)
    public_key_json = serialize_cose_key(public_key)
    transports_json = json.dumps(transports or [], sort_keys=True, separators=(",", ":"))
    with get_db_connection() as conn:
        existing = conn.execute(
            """
            SELECT id FROM passkey_credentials
            WHERE actor_kind = ? AND actor_id = ? AND credential_id = ?
            """,
            (kind, int(actor_id), encoded_credential_id),
        ).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO passkey_credentials (
                    actor_kind, actor_id, credential_id, nickname, public_key, sign_count,
                    transports, last_used_at, is_active, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 1, ?, ?)
                """,
                (
                    kind,
                    int(actor_id),
                    encoded_credential_id,
                    (nickname or "").strip() or None,
                    public_key_json,
                    int(sign_count),
                    transports_json,
                    timestamp,
                    timestamp,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE passkey_credentials
                SET nickname = ?, public_key = ?, sign_count = ?, transports = ?,
                    is_active = 1, updated_at = ?
                WHERE id = ?
                """,
                (
                    (nickname or "").strip() or None,
                    public_key_json,
                    int(sign_count),
                    transports_json,
                    timestamp,
                    int(existing["id"]),
                ),
            )
        if kind == "staff":
            conn.execute(
                "UPDATE staff_users SET auth_version = auth_version + 1, updated_at = ? WHERE id = ?",
                (timestamp, int(actor_id)),
            )
        else:
            conn.execute(
                "UPDATE customer_users SET auth_version = auth_version + 1, updated_at = ? WHERE id = ?",
                (timestamp, int(actor_id)),
            )
        conn.commit()
        row = conn.execute(
            """
            SELECT id, actor_kind, actor_id, credential_id, nickname, public_key, sign_count,
                   transports, last_used_at, is_active, created_at, updated_at
            FROM passkey_credentials
            WHERE actor_kind = ? AND actor_id = ? AND credential_id = ?
            """,
            (kind, int(actor_id), encoded_credential_id),
        ).fetchone()
    return serialize_passkey_credential_row(row) or {}


def update_passkey_credential_use(actor_kind: str, actor_id: int, credential_id: str, sign_count: int) -> None:
    kind = normalize_passkey_kind(actor_kind)
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        conn.execute(
            """
            UPDATE passkey_credentials
            SET sign_count = ?, last_used_at = ?, updated_at = ?
            WHERE actor_kind = ? AND actor_id = ? AND credential_id = ? AND is_active = 1
            """,
            (int(sign_count), timestamp, timestamp, kind, int(actor_id), credential_id),
        )
        conn.commit()


def remove_passkey_credential(actor_kind: str, actor_id: int, credential_id: int) -> dict[str, object]:
    kind = normalize_passkey_kind(actor_kind)
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        target = conn.execute(
            """
            SELECT id, actor_kind, actor_id, credential_id, nickname, public_key, sign_count,
                   transports, last_used_at, is_active, created_at, updated_at
            FROM passkey_credentials
            WHERE id = ? AND actor_kind = ? AND actor_id = ?
            """,
            (int(credential_id), kind, int(actor_id)),
        ).fetchone()
        if target is None:
            raise ValueError("That passkey is no longer available.")
        conn.execute(
            """
            UPDATE passkey_credentials
            SET is_active = 0, updated_at = ?
            WHERE id = ?
            """,
            (timestamp, int(credential_id)),
        )
        if kind == "staff":
            conn.execute(
                "UPDATE staff_users SET auth_version = auth_version + 1, updated_at = ? WHERE id = ?",
                (timestamp, int(actor_id)),
            )
        else:
            conn.execute(
                "UPDATE customer_users SET auth_version = auth_version + 1, updated_at = ? WHERE id = ?",
                (timestamp, int(actor_id)),
            )
        conn.commit()
    return serialize_passkey_credential_row(target) or {}


def get_passkey_user(kind: str, email: str | None) -> dict[str, object] | None:
    normalized_kind = normalize_passkey_kind(kind)
    if normalized_kind == "staff":
        user = get_staff_user_by_email(email)
        if user is not None and user.get("invite_pending"):
            return None
    else:
        user = get_customer_user_by_email(email)
    if user is None or not user.get("is_active"):
        return None
    if normalized_kind == "customer" and email_verification_required() and not user.get("email_verified"):
        return None
    return user


def has_active_passkey(kind: str, user: dict[str, object]) -> bool:
    return any(row["active"] for row in list_passkey_credentials(kind, int(user["id"])))


def resolve_passkey_login(email: str) -> tuple[str, dict[str, object]] | None:
    """Which login a passkey sign-in for this email should use.

    The same email can have a team login and a homeowner login, each with its own
    passkeys. A team login with a passkey wins. A homeowner passkey still works when the
    team login has none, but it only ever opens the homeowner side.
    """
    staff_user = get_passkey_user("staff", email)
    customer_user = get_passkey_user("customer", email)
    if staff_user is not None and has_active_passkey("staff", staff_user):
        return "staff", staff_user
    if customer_user is not None and has_active_passkey("customer", customer_user):
        return "customer", customer_user
    if staff_user is not None:
        return "staff", staff_user
    if customer_user is not None:
        return "customer", customer_user
    return None


def complete_sign_in_passkey(
    response_data: dict[str, object],
    *,
    origin: str | None = None,
) -> tuple[str, dict[str, object], dict[str, object], str]:
    last_error: Exception | None = None
    for kind in PASSKEY_USER_KINDS:
        session_key = passkey_session_key(kind, "login")
        if session_key not in session:
            continue
        try:
            user, credential, next_url = complete_passkey_login(kind, response_data, origin=origin)
        except Exception as exc:
            last_error = exc
            continue
        return kind, user, credential, next_url
    if last_error is not None:
        raise last_error
    raise ValueError("Start passkey sign in again.")


def start_passkey_enrollment(
    kind: str,
    user: dict[str, object],
    *,
    nickname: str | None = None,
    origin: str | None = None,
) -> dict[str, object]:
    normalized_kind = normalize_passkey_kind(kind)
    server = build_passkey_server(origin)
    options, state = server.register_begin(
        passkey_user_entity(
            normalized_kind,
            int(user["id"]),
            str(user["email"]),
            str(user["full_name"]),
        ),
        credentials=list_passkey_descriptors(normalized_kind, int(user["id"])),
        user_verification=passkey_user_verification(normalized_kind),
    )
    session[passkey_session_key(normalized_kind, "enrollment")] = {
        "user_id": int(user["id"]),
        "state": serialize_passkey_state(state),
        "nickname": clean_form_text(nickname, "device name", max_length=60) or "",
        "origin": (origin or build_public_base_url()).rstrip("/"),
    }
    return normalize_passkey_json_value(dict(options.public_key))


def complete_passkey_enrollment(
    kind: str,
    user: dict[str, object],
    response_data: dict[str, object],
    *,
    origin: str | None = None,
) -> dict[str, object]:
    normalized_kind = normalize_passkey_kind(kind)
    session_key = passkey_session_key(normalized_kind, "enrollment")
    pending = session.get(session_key)
    if not isinstance(pending, dict) or int(pending.get("user_id") or 0) != int(user["id"]):
        raise ValueError("Start passkey setup again.")
    server = build_passkey_server(origin or str(pending.get("origin") or ""))
    auth_data = server.register_complete(dict(pending.get("state") or {}), response_data)
    credential_data = auth_data.credential_data
    if credential_data is None:
        raise ValueError("That passkey could not be saved.")
    transports = response_data.get("transports")
    if not isinstance(transports, list):
        transports = response_data.get("response", {}).get("transports", []) if isinstance(response_data.get("response"), dict) else []
    credential = create_passkey_credential(
        normalized_kind,
        int(user["id"]),
        credential_data.credential_id,
        credential_data.public_key,
        nickname=str(pending.get("nickname") or "").strip() or None,
        transports=[str(item) for item in transports] if isinstance(transports, list) else None,
        sign_count=int(auth_data.counter),
    )
    session.pop(session_key, None)
    return credential


def start_passkey_login(
    kind: str,
    user: dict[str, object],
    *,
    next_url: str | None = None,
    origin: str | None = None,
) -> dict[str, object]:
    normalized_kind = normalize_passkey_kind(kind)
    descriptors = list_passkey_descriptors(normalized_kind, int(user["id"]))
    if not descriptors:
        raise ValueError("That passkey sign in did not work.")
    server = build_passkey_server(origin)
    options, state = server.authenticate_begin(
        descriptors,
        # Same value for every account so the challenge does not reveal who is staff;
        # staff user verification is enforced when the assertion is checked.
        user_verification=PASSKEY_USER_VERIFICATION,
    )
    session[passkey_session_key(normalized_kind, "login")] = {
        "user_id": int(user["id"]),
        "state": serialize_passkey_state(state),
        "next": (next_url or "").strip(),
        "origin": (origin or build_public_base_url()).rstrip("/"),
    }
    return normalize_passkey_json_value(dict(options.public_key))


def start_decoy_passkey_login(email: str | None, origin: str | None = None) -> dict[str, object]:
    server = build_passkey_server(origin)
    # Stable per email (like a real credential ID) so repeated calls look the same.
    decoy_id = hmac.new(
        get_app_secret().encode("utf-8"),
        f"passkey-decoy:{(email or '').strip().lower()}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    fake_credential = PublicKeyCredentialDescriptor(type=PublicKeyCredentialType.PUBLIC_KEY, id=decoy_id)
    options, _ = server.authenticate_begin([fake_credential], user_verification=PASSKEY_USER_VERIFICATION)
    for kind in PASSKEY_USER_KINDS:
        session.pop(passkey_session_key(kind, "login"), None)
    return normalize_passkey_json_value(dict(options.public_key))


def complete_passkey_login(
    kind: str,
    response_data: dict[str, object],
    *,
    origin: str | None = None,
) -> tuple[dict[str, object], dict[str, object], str]:
    normalized_kind = normalize_passkey_kind(kind)
    session_key = passkey_session_key(normalized_kind, "login")
    pending = session.get(session_key)
    if not isinstance(pending, dict):
        raise ValueError("Start passkey sign in again.")
    user_id = int(pending.get("user_id") or 0)
    if user_id <= 0:
        raise ValueError("Start passkey sign in again.")
    user = get_staff_user_by_id(user_id) if normalized_kind == "staff" else get_customer_user_by_id(user_id)
    if user is None or not user.get("is_active"):
        raise ValueError("That sign-in did not work.")
    credentials = list_passkey_credentials(normalized_kind, user_id)
    active_credentials = [row for row in credentials if row["active"]]
    if not active_credentials:
        raise ValueError("That sign-in did not work.")
    server = build_passkey_server(origin or str(pending.get("origin") or ""))
    auth_response = AuthenticationResponse.from_dict(response_data)
    verified_credential = server.authenticate_complete(
        dict(pending.get("state") or {}),
        [passkey_credential_row_to_authenticator(row) for row in active_credentials],
        response_data,
    )
    credential_id = websafe_encode(verified_credential.credential_id)
    matching_row = next(
        (row for row in active_credentials if row["credential_id"] == credential_id),
        None,
    )
    if matching_row is None:
        raise ValueError("That sign-in did not work.")
    if (
        passkey_user_verification(normalized_kind) == UserVerificationRequirement.REQUIRED
        and not auth_response.response.authenticator_data.is_user_verified()
    ):
        session.pop(session_key, None)
        raise ValueError("Use a passkey that asks for your PIN, fingerprint, or face to sign in.")
    current_sign_count = int(matching_row.get("sign_count") or 0)
    auth_counter = int(auth_response.response.authenticator_data.counter)
    if auth_counter > 0 and current_sign_count > 0 and auth_counter <= current_sign_count:
        # A counter that fails to advance suggests a cloned authenticator; 0 means counters are unsupported.
        session.pop(session_key, None)
        emit_application_log(
            "passkey.sign_count_regressed",
            actor_kind=normalized_kind,
            credential_row_id=matching_row.get("id"),
        )
        raise ValueError("That sign-in did not work.")
    update_passkey_credential_use(
        normalized_kind,
        user_id,
        credential_id,
        max(current_sign_count, auth_counter),
    )
    session.pop(session_key, None)
    next_url = str(pending.get("next") or "")
    return user, matching_row, next_url


def count_staff_users() -> int:
    with get_db_connection() as conn:
        row = conn.execute("SELECT COUNT(*) AS count FROM staff_users").fetchone()
    return 0 if row is None else int(row["count"])


def list_staff_users() -> list[dict[str, object]]:
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, email, full_name, role, is_active, invite_token, invite_token_hash,
                   invite_expires_at, password_hash, auth_version, mfa_enabled_at, last_login_at
            FROM staff_users
            ORDER BY CASE role WHEN 'Owner' THEN 0 WHEN 'Admin' THEN 1 WHEN 'Commissioner' THEN 2 ELSE 3 END, full_name, email
            """
        ).fetchall()
    staff: list[dict[str, object]] = []
    for row in rows:
        serialized = serialize_staff_user_row(row)
        if serialized is not None:
            staff.append(serialized)
    return staff


def get_staff_user_by_id(staff_user_id: int | None) -> dict[str, object] | None:
    if staff_user_id is None:
        return None
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT id, email, full_name, role, is_active, invite_token, invite_token_hash,
                   invite_expires_at, password_hash, auth_version, mfa_enabled_at, last_login_at
            FROM staff_users
            WHERE id = ?
            """,
            (int(staff_user_id),),
        ).fetchone()
    return serialize_staff_user_row(row)


def migrate_staff_roles(conn) -> None:
    """One-time split of the old top "Commissioner" role into Owner and Admin.

    Before Owner existed, internal staff with full control held the Commissioner
    role. The owner sign-in (POWER_OWNER_EMAIL, default OWNER_EMAIL) becomes
    Owner, created if needed; other internal Commissioners become Admins. Staff
    tied to a commission organization stay Commissioners, which is review-only.
    """
    if conn.execute("SELECT 1 FROM staff_users WHERE role = 'Owner'").fetchone():
        return
    internal = conn.execute(
        """
        SELECT staff_users.id, staff_users.full_name FROM staff_users
        WHERE staff_users.role = 'Commissioner'
          AND NOT EXISTS (SELECT 1 FROM staff_commission_access a WHERE a.staff_user_id = staff_users.id)
        ORDER BY staff_users.id
        """
    ).fetchall()
    if not internal:
        return  # A fresh install gets its Owner from create_first_staff_user.
    owner_email = clean_email(os.getenv("POWER_OWNER_EMAIL") or OWNER_EMAIL)
    for row in internal:
        conn.execute("UPDATE staff_users SET role = 'Admin' WHERE id = ?", (int(row["id"]),))
    timestamp = timestamp_now()
    existing = conn.execute("SELECT id FROM staff_users WHERE email = ?", (owner_email,)).fetchone()
    if existing is not None:
        conn.execute(
            "UPDATE staff_users SET role = 'Owner', is_active = 1, auth_version = auth_version + 1, updated_at = ? WHERE id = ?",
            (timestamp, int(existing["id"])),
        )
        conn.execute("DELETE FROM staff_commission_access WHERE staff_user_id = ?", (int(existing["id"]),))
    else:
        conn.execute(
            """
            INSERT INTO staff_users (email, full_name, role, password_hash, is_active, auth_version, created_at, updated_at)
            VALUES (?, ?, 'Owner', NULL, 1, 1, ?, ?)
            """,
            (owner_email, OWNER_FULL_NAME, timestamp, timestamp),
        )


def create_first_staff_user(email: str, full_name: str, password: str, role: str = "Owner") -> dict[str, object]:
    normalized_email = clean_email(email)
    normalized_name = clean_form_text(full_name, "name", max_length=120) or "Commission user"
    normalized_role = clean_role(role)
    normalized_password = clean_password(password)
    with get_db_connection() as conn:
        existing = conn.execute("SELECT id FROM staff_users LIMIT 1").fetchone()
        if existing is not None:
            raise ValueError("The commission workspace already has an admin account.")
        timestamp = timestamp_now()
        conn.execute(
            """
            INSERT INTO staff_users (
                email, full_name, role, password_hash, is_active, invite_token, invite_expires_at,
                created_at, updated_at, last_login_at
            )
            VALUES (?, ?, ?, ?, 1, NULL, NULL, ?, ?, NULL)
            """,
            (
                normalized_email,
                normalized_name,
                normalized_role,
                generate_password_hash(normalized_password),
                timestamp,
                timestamp,
            ),
        )
        conn.commit()
        row = conn.execute(
            """
            SELECT id, email, full_name, role, is_active, invite_token, invite_token_hash,
                   invite_expires_at, password_hash, auth_version, mfa_enabled_at, last_login_at
            FROM staff_users
            WHERE email = ?
            """,
            (normalized_email,),
        ).fetchone()
    return serialize_staff_user_row(row) or {}


def authenticate_staff_user(email: str, password: str) -> dict[str, object]:
    normalized_email = clean_email(email)
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT id, email, full_name, role, is_active, invite_token, invite_token_hash,
                   invite_expires_at, password_hash, auth_version, mfa_enabled_at, last_login_at
            FROM staff_users
            WHERE email = ?
            """,
            (normalized_email,),
        ).fetchone()
        if row is None or not row["password_hash"] or not bool(row["is_active"]):
            raise ValueError("That sign-in did not work.")
        if not row["password_hash"] or not check_password_hash(row["password_hash"], password or ""):
            raise ValueError("That sign-in did not work.")
    return get_staff_user_by_id(int(row["id"])) or {}


def mark_staff_login_succeeded(staff_user_id: int) -> None:
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE staff_users SET last_login_at = ?, updated_at = ? WHERE id = ?",
            (timestamp, timestamp, int(staff_user_id)),
        )
        conn.commit()


def invite_staff_user(email: str, full_name: str, role: str, invited_by_id: int) -> dict[str, object]:
    normalized_email = clean_email(email)
    normalized_name = clean_form_text(full_name, "name", max_length=120, required=True)
    normalized_role = clean_role(role)
    token = secrets.token_urlsafe(32)
    token_hash = staff_invite_token_hash(token)
    expires_at = (datetime.now() + timedelta(days=INVITE_EXPIRY_DAYS)).isoformat(timespec="seconds")
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        existing = conn.execute(
            "SELECT id, password_hash, role FROM staff_users WHERE email = ?",
            (normalized_email,),
        ).fetchone()
        inviter = conn.execute("SELECT role FROM staff_users WHERE id = ?", (int(invited_by_id),)).fetchone()
        inviter_role = str(inviter["role"]) if inviter is not None else ""
        if inviter_role not in STAFF_ADMIN_ROLES:
            raise ValueError("Admin access is required for that action.")
        if inviter_role != "Owner" and (
            normalized_role == "Owner" or (existing is not None and existing["role"] == "Owner")
        ):
            raise ValueError("Only the owner can grant or change owner access.")
        if existing is None:
            conn.execute(
                """
                INSERT INTO staff_users (
                    email, full_name, role, password_hash, is_active, invite_token, invite_token_hash,
                    invite_expires_at, auth_version, created_at, updated_at, last_login_at
                )
                VALUES (?, ?, ?, NULL, 1, NULL, ?, ?, 1, ?, ?, NULL)
                """,
                (
                    normalized_email,
                    normalized_name,
                    normalized_role,
                    token_hash,
                    expires_at,
                    timestamp,
                    timestamp,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE staff_users
                SET full_name = ?, role = ?, invite_token = NULL, invite_token_hash = ?,
                    invite_expires_at = ?, updated_at = ?, is_active = 1,
                    auth_version = auth_version + 1
                WHERE id = ?
                """,
                (
                    normalized_name,
                    normalized_role,
                    token_hash,
                    expires_at,
                    timestamp,
                    int(existing["id"]),
                ),
            )
        conn.commit()
    return {
        "email": normalized_email,
        "full_name": normalized_name,
        "role": normalized_role,
        "token": token,
        "expires_at": expires_at,
    }


def update_staff_user_access(
    staff_user_id: int,
    *,
    role: str,
    is_active: bool,
    acting_staff_user_id: int,
) -> dict[str, object]:
    target_id = int(staff_user_id)
    actor_id = int(acting_staff_user_id)
    normalized_role = clean_role(role)
    if target_id == actor_id:
        raise ValueError("Ask another admin to change your access.")
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        if conn.kind == "postgres":
            conn.execute("SELECT pg_advisory_xact_lock(?)", (POSTGRES_STAFF_LOCK_KEY,))
        else:
            conn.execute("BEGIN IMMEDIATE")
        target = conn.execute(
            """
            SELECT id, email, full_name, role, is_active, invite_token, invite_token_hash,
                   invite_expires_at, password_hash, auth_version, mfa_enabled_at, last_login_at
            FROM staff_users
            WHERE id = ?
            """,
            (target_id,),
        ).fetchone()
        if target is None:
            conn.rollback()
            raise ValueError("That staff member is no longer available.")
        before = serialize_staff_user_row(target) or {}
        actor = conn.execute("SELECT role, is_active FROM staff_users WHERE id = ?", (actor_id,)).fetchone()
        if actor is None or not bool(actor["is_active"]) or actor["role"] not in STAFF_ADMIN_ROLES:
            conn.rollback()
            raise ValueError("Admin access is required for that action.")
        if actor["role"] != "Owner" and "Owner" in {before["role"], normalized_role}:
            conn.rollback()
            raise ValueError("Only the owner can grant or change owner access.")
        removing_active_owner = (
            bool(before["is_active"])
            and before["role"] == "Owner"
            and (not is_active or normalized_role != "Owner")
        )
        if removing_active_owner:
            owner_count = conn.execute(
                "SELECT COUNT(*) AS count FROM staff_users WHERE role = 'Owner' AND is_active = 1"
            ).fetchone()
            if owner_count is None or int(owner_count["count"]) <= 1:
                conn.rollback()
                raise ValueError("At least one active owner must remain.")
        conn.execute(
            """
            UPDATE staff_users
            SET role = ?, is_active = ?, auth_version = auth_version + 1,
                invite_token = CASE WHEN ? = 1 THEN invite_token ELSE NULL END,
                invite_token_hash = CASE WHEN ? = 1 THEN invite_token_hash ELSE NULL END,
                invite_expires_at = CASE WHEN ? = 1 THEN invite_expires_at ELSE NULL END,
                updated_at = ?
            WHERE id = ?
            """,
            (
                normalized_role,
                1 if is_active else 0,
                1 if is_active else 0,
                1 if is_active else 0,
                1 if is_active else 0,
                timestamp,
                target_id,
            ),
        )
        conn.execute(
            """
            UPDATE staff_auth_tokens
            SET consumed_at = ?
            WHERE staff_user_id = ? AND consumed_at IS NULL
            """,
            (timestamp, target_id),
        )
        conn.commit()
    after = get_staff_user_by_id(target_id)
    if after is None:
        raise RuntimeError("The staff access change could not be confirmed.")
    return {"before": before, "after": after}


def load_invited_staff_user(token: str | None) -> dict[str, object] | None:
    if not token:
        return None
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT id, email, full_name, role, is_active, invite_token, invite_token_hash,
                   invite_expires_at, password_hash, auth_version, mfa_enabled_at, last_login_at
            FROM staff_users
            WHERE invite_token_hash = ? OR invite_token = ?
            """,
            (staff_invite_token_hash(token), token),
        ).fetchone()
    return serialize_staff_user_row(row)


def accept_staff_invite(token: str, password: str, full_name: str | None = None) -> dict[str, object]:
    normalized_password = clean_password(password)
    invited_user = load_invited_staff_user(token)
    if invited_user is None:
        raise ValueError("That setup link is no longer available.")
    expires_at = invited_user.get("invite_expires_at")
    if expires_at and datetime.fromisoformat(expires_at) < datetime.now():
        raise ValueError("That setup link has expired.")
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        conn.execute(
            """
            UPDATE staff_users
            SET full_name = ?, password_hash = ?, invite_token = NULL, invite_token_hash = NULL,
                invite_expires_at = NULL, auth_version = auth_version + 1, updated_at = ?
            WHERE id = ?
            """,
            (
                (full_name or "").strip() or invited_user["full_name"],
                generate_password_hash(normalized_password),
                timestamp,
                invited_user["id"],
            ),
        )
        conn.commit()
    return get_staff_user_by_id(int(invited_user["id"])) or {}


def get_staff_user_by_email(email: str | None) -> dict[str, object] | None:
    try:
        normalized_email = clean_email(email)
    except ValueError:
        return None
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT id, email, full_name, role, is_active, invite_token, invite_token_hash,
                   invite_expires_at, password_hash, auth_version, mfa_enabled_at, last_login_at
            FROM staff_users
            WHERE email = ?
            """,
            (normalized_email,),
        ).fetchone()
    return serialize_staff_user_row(row)


def create_staff_auth_token(staff_user_id: int, purpose: str, lifetime: timedelta) -> str:
    if purpose not in STAFF_AUTH_TOKEN_PURPOSES:
        raise ValueError("Choose a valid staff account token purpose.")
    token = secrets.token_urlsafe(32)
    token_hash = staff_auth_token_hash(token)
    created_at = timestamp_now()
    expires_at = (datetime.now() + lifetime).isoformat(timespec="seconds")
    with get_db_connection() as conn:
        conn.execute(
            """
            UPDATE staff_auth_tokens
            SET consumed_at = ?
            WHERE staff_user_id = ? AND purpose = ? AND consumed_at IS NULL
            """,
            (created_at, int(staff_user_id), purpose),
        )
        conn.execute(
            """
            INSERT INTO staff_auth_tokens (
                staff_user_id, purpose, token_hash, expires_at, consumed_at,
                requested_ip_hash, created_at
            )
            VALUES (?, ?, ?, ?, NULL, ?, ?)
            """,
            (
                int(staff_user_id),
                purpose,
                token_hash,
                expires_at,
                request_remote_hash(),
                created_at,
            ),
        )
        conn.commit()
    return token


def load_valid_staff_auth_token(token: str | None, purpose: str) -> dict[str, object] | None:
    token_hash = staff_auth_token_hash(token)
    if not token_hash or purpose not in STAFF_AUTH_TOKEN_PURPOSES:
        return None
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT staff_auth_tokens.id AS token_id,
                   staff_auth_tokens.expires_at,
                   staff_users.id,
                   staff_users.email,
                   staff_users.full_name,
                   staff_users.role,
                   staff_users.is_active,
                   staff_users.invite_token,
                   staff_users.invite_token_hash,
                   staff_users.invite_expires_at,
                   staff_users.password_hash,
                   staff_users.auth_version,
                   staff_users.last_login_at
            FROM staff_auth_tokens
            JOIN staff_users ON staff_users.id = staff_auth_tokens.staff_user_id
            WHERE staff_auth_tokens.token_hash = ?
              AND staff_auth_tokens.purpose = ?
              AND staff_auth_tokens.consumed_at IS NULL
            """,
            (token_hash, purpose),
        ).fetchone()
    if row is None or not bool(row["is_active"]) or (purpose != "login" and not row["password_hash"]):
        return None
    if datetime.fromisoformat(str(row["expires_at"])) <= datetime.now():
        return None
    return {
        "token_id": int(row["token_id"]),
        "staff_user": serialize_staff_user_row(row) or {},
        "expires_at": str(row["expires_at"]),
    }


def reset_staff_password(token: str | None, password: str | None) -> dict[str, object]:
    normalized_password = clean_password(password)
    token_record = load_valid_staff_auth_token(token, "password_reset")
    if token_record is None:
        raise ValueError("That password link is no longer available.")
    staff_user = token_record["staff_user"]
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE staff_auth_tokens
            SET consumed_at = ?
            WHERE id = ? AND consumed_at IS NULL
            """,
            (timestamp, int(token_record["token_id"])),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise ValueError("That password link is no longer available.")
        conn.execute(
            """
            UPDATE staff_auth_tokens
            SET consumed_at = ?
            WHERE staff_user_id = ? AND purpose = 'password_reset' AND consumed_at IS NULL
            """,
            (timestamp, int(staff_user["id"])),
        )
        conn.execute(
            """
            UPDATE staff_users
            SET password_hash = ?, auth_version = auth_version + 1, updated_at = ?
            WHERE id = ?
            """,
            (generate_password_hash(normalized_password), timestamp, int(staff_user["id"])),
        )
        conn.commit()
    return get_staff_user_by_id(int(staff_user["id"])) or {}


def send_staff_invitation_email(invite: dict[str, object], base_url: str) -> None:
    setup_url = build_absolute_url(base_url, f"/staff/setup/{invite['token']}")
    send_transactional_email(
        str(invite["email"]),
        "Your Home Energy Watch commission access",
        (
            f"Hello {invite['full_name']},\n\n"
            "You have been invited to the Home Energy Watch commission workspace. "
            "Use this one-time link to choose your password.\n\n"
            f"{setup_url}\n\n"
            f"This link expires in {INVITE_EXPIRY_DAYS} days. "
            "If you were not expecting this invitation, you can ignore this message.\n"
        ),
    )


def send_staff_password_reset_email(staff_user: dict[str, object], base_url: str) -> None:
    token = create_staff_auth_token(
        int(staff_user["id"]),
        "password_reset",
        timedelta(minutes=PASSWORD_RESET_EXPIRY_MINUTES),
    )
    reset_url = build_absolute_url(
        base_url,
        f"/staff/reset-password?{urlencode({'token': token})}",
    )
    send_transactional_email(
        str(staff_user["email"]),
        "Reset your Home Energy Watch commission password",
        (
            f"Hello {staff_user['full_name']},\n\n"
            "Use this link to choose a new password for the Home Energy Watch commission workspace.\n\n"
            f"{reset_url}\n\n"
            f"This link expires in {PASSWORD_RESET_EXPIRY_MINUTES} minutes and works once. "
            "If you did not request it, you can ignore this message.\n"
        ),
    )


def serialize_customer_user_row(row: sqlite3.Row | None) -> dict[str, object] | None:
    if row is None:
        return None
    mapping = dict(row)
    return {
        "id": int(mapping["id"]),
        "email": mapping["email"],
        "full_name": mapping["full_name"],
        "is_active": bool(mapping["is_active"]),
        "email_verified_at": mapping.get("email_verified_at"),
        "email_verified": bool(mapping.get("email_verified_at")),
        "auth_version": int(mapping.get("auth_version") or 1),
        "last_login_at": mapping.get("last_login_at"),
    }


def get_customer_user_by_id(customer_user_id: int | None) -> dict[str, object] | None:
    if customer_user_id is None:
        return None
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT id, email, full_name, is_active, email_verified_at, auth_version, last_login_at
            FROM customer_users
            WHERE id = ?
            """,
            (int(customer_user_id),),
        ).fetchone()
    return serialize_customer_user_row(row)


def create_customer_user(email: str, full_name: str, password: str | None = None) -> dict[str, object]:
    # Empty hashes disable password authentication and support legacy NOT NULL schemas.
    normalized_email = clean_email(email)
    normalized_name = clean_form_text(full_name, "name", max_length=120) or normalized_email
    timestamp = timestamp_now()
    email_verified_at = None if email_verification_required() else timestamp
    with get_db_connection() as conn:
        existing = conn.execute(
            "SELECT id FROM customer_users WHERE email = ?",
            (normalized_email,),
        ).fetchone()
        if existing is not None:
            raise ValueError("An account already uses that email address.")
        conn.execute(
            """
            INSERT INTO customer_users (
                email, full_name, password_hash, is_active, email_verified_at, auth_version,
                created_at, updated_at, last_login_at
            )
            VALUES (?, ?, '', 1, ?, 1, ?, ?, NULL)
            """,
            (
                normalized_email,
                normalized_name,
                email_verified_at,
                timestamp,
                timestamp,
            ),
        )
        conn.commit()
        row = conn.execute(
            """
            SELECT id, email, full_name, is_active, email_verified_at, auth_version, last_login_at
            FROM customer_users
            WHERE email = ?
            """,
            (normalized_email,),
        ).fetchone()
    return serialize_customer_user_row(row) or {}


def authenticate_customer_user(email: str, password: str) -> dict[str, object]:
    normalized_email = clean_email(email)
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT id, email, full_name, password_hash, is_active, email_verified_at, auth_version, last_login_at
            FROM customer_users
            WHERE email = ?
            """,
            (normalized_email,),
        ).fetchone()
        if row is None or not bool(row["is_active"]):
            raise ValueError("That sign-in did not work.")
        if not row["password_hash"] or not check_password_hash(row["password_hash"], password or ""):
            raise ValueError("That sign-in did not work.")
        customer_user = serialize_customer_user_row(row) or {}
        if email_verification_required() and not customer_user.get("email_verified"):
            raise EmailVerificationRequired(customer_user)
        conn.execute(
            "UPDATE customer_users SET last_login_at = ?, updated_at = ? WHERE id = ?",
            (timestamp_now(), timestamp_now(), int(row["id"])),
        )
        conn.commit()
    return get_customer_user_by_id(int(row["id"])) or {}


def get_customer_user_by_email(email: str | None) -> dict[str, object] | None:
    try:
        normalized_email = clean_email(email)
    except ValueError:
        return None
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT id, email, full_name, is_active, email_verified_at, auth_version, last_login_at
            FROM customer_users
            WHERE email = ?
            """,
            (normalized_email,),
        ).fetchone()
    return serialize_customer_user_row(row)


def customer_auth_token_hash(token: str | None) -> str:
    value = (token or "").strip()
    if not value:
        return ""
    return hmac.new(get_app_secret().encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()


def request_remote_hash() -> str | None:
    if not has_request_context():
        return None
    remote_address = (request.remote_addr or "").strip()
    if not remote_address:
        return None
    return hmac.new(
        get_app_secret().encode("utf-8"),
        remote_address.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def request_user_agent_hash() -> str | None:
    if not has_request_context():
        return None
    user_agent = (request.headers.get("User-Agent") or "").strip()
    if not user_agent:
        return None
    return hmac.new(
        get_app_secret().encode("utf-8"),
        user_agent.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def create_customer_auth_token(
    customer_user_id: int,
    purpose: str,
    lifetime: timedelta,
) -> str:
    if purpose not in CUSTOMER_AUTH_TOKEN_PURPOSES:
        raise ValueError("Choose a valid account token purpose.")
    token = secrets.token_urlsafe(32)
    token_hash = customer_auth_token_hash(token)
    created_at = timestamp_now()
    expires_at = (datetime.now() + lifetime).isoformat(timespec="seconds")
    with get_db_connection() as conn:
        conn.execute(
            """
            UPDATE customer_auth_tokens
            SET consumed_at = ?
            WHERE customer_user_id = ? AND purpose = ? AND consumed_at IS NULL
            """,
            (created_at, int(customer_user_id), purpose),
        )
        conn.execute(
            """
            INSERT INTO customer_auth_tokens (
                customer_user_id, purpose, token_hash, expires_at, consumed_at,
                requested_ip_hash, created_at
            )
            VALUES (?, ?, ?, ?, NULL, ?, ?)
            """,
            (
                int(customer_user_id),
                purpose,
                token_hash,
                expires_at,
                request_remote_hash(),
                created_at,
            ),
        )
        conn.commit()
    return token


def load_valid_customer_auth_token(token: str | None, purpose: str) -> dict[str, object] | None:
    token_hash = customer_auth_token_hash(token)
    if not token_hash or purpose not in CUSTOMER_AUTH_TOKEN_PURPOSES:
        return None
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT customer_auth_tokens.id AS token_id,
                   customer_users.id AS id,
                   customer_auth_tokens.expires_at,
                   customer_users.email,
                   customer_users.full_name,
                   customer_users.is_active,
                   customer_users.email_verified_at,
                   customer_users.auth_version,
                   customer_users.last_login_at
            FROM customer_auth_tokens
            JOIN customer_users ON customer_users.id = customer_auth_tokens.customer_user_id
            WHERE customer_auth_tokens.token_hash = ?
              AND customer_auth_tokens.purpose = ?
              AND customer_auth_tokens.consumed_at IS NULL
            """,
            (token_hash, purpose),
        ).fetchone()
    if row is None or not bool(row["is_active"]):
        return None
    if datetime.fromisoformat(str(row["expires_at"])) <= datetime.now():
        return None
    return {
        "token_id": int(row["token_id"]),
        "customer_user": serialize_customer_user_row(row) or {},
        "expires_at": str(row["expires_at"]),
    }


def verify_customer_email(token: str | None) -> dict[str, object]:
    token_record = load_valid_customer_auth_token(token, "verify_email")
    if token_record is None:
        raise ValueError("That confirmation link is no longer available.")
    customer_user = token_record["customer_user"]
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE customer_auth_tokens
            SET consumed_at = ?
            WHERE id = ? AND consumed_at IS NULL
            """,
            (timestamp, int(token_record["token_id"])),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise ValueError("That confirmation link is no longer available.")
        conn.execute(
            """
            UPDATE customer_users
            SET email_verified_at = COALESCE(email_verified_at, ?), updated_at = ?
            WHERE id = ?
            """,
            (timestamp, timestamp, int(customer_user["id"])),
        )
        conn.commit()
    return get_customer_user_by_id(int(customer_user["id"])) or {}


def reset_customer_password(token: str | None, password: str | None) -> dict[str, object]:
    normalized_password = clean_password(password)
    token_record = load_valid_customer_auth_token(token, "password_reset")
    if token_record is None:
        raise ValueError("That password link is no longer available.")
    customer_user = token_record["customer_user"]
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE customer_auth_tokens
            SET consumed_at = ?
            WHERE id = ? AND consumed_at IS NULL
            """,
            (timestamp, int(token_record["token_id"])),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise ValueError("That password link is no longer available.")
        conn.execute(
            """
            UPDATE customer_auth_tokens
            SET consumed_at = ?
            WHERE customer_user_id = ? AND purpose = 'password_reset' AND consumed_at IS NULL
            """,
            (timestamp, int(customer_user["id"])),
        )
        conn.execute(
            """
            UPDATE customer_users
            SET password_hash = ?, auth_version = auth_version + 1, updated_at = ?
            WHERE id = ?
            """,
            (generate_password_hash(normalized_password), timestamp, int(customer_user["id"])),
        )
        conn.commit()
    return get_customer_user_by_id(int(customer_user["id"])) or {}


def mask_email_address(email: str | None) -> str:
    normalized = (email or "").strip()
    if "@" not in normalized:
        return "your email address"
    local, domain = normalized.rsplit("@", 1)
    visible = local[:1] if local else ""
    return f"{visible}{'*' * max(3, len(local) - 1)}@{domain}"


def send_customer_verification_email(customer_user: dict[str, object], base_url: str) -> None:
    token = create_customer_auth_token(
        int(customer_user["id"]),
        "verify_email",
        timedelta(hours=EMAIL_VERIFICATION_EXPIRY_HOURS),
    )
    confirmation_url = build_absolute_url(
        base_url,
        f"/customer/verify-email?{urlencode({'token': token})}",
    )
    send_transactional_email(
        str(customer_user["email"]),
        "Confirm your Home Energy Watch account",
        (
            f"Hello {customer_user['full_name']},\n\n"
            "Confirm your email address before opening your energy history or continuing to payment.\n\n"
            f"{confirmation_url}\n\n"
            f"This link expires in {EMAIL_VERIFICATION_EXPIRY_HOURS} hours. "
            "If you did not create this account, you can ignore this message.\n"
        ),
    )


def send_customer_password_reset_email(customer_user: dict[str, object], base_url: str) -> None:
    token = create_customer_auth_token(
        int(customer_user["id"]),
        "password_reset",
        timedelta(minutes=PASSWORD_RESET_EXPIRY_MINUTES),
    )
    reset_url = build_absolute_url(
        base_url,
        f"/customer/reset-password?{urlencode({'token': token})}",
    )
    send_transactional_email(
        str(customer_user["email"]),
        "Reset your Home Energy Watch password",
        (
            f"Hello {customer_user['full_name']},\n\n"
            "Use this link to choose a new password for Home Energy Watch.\n\n"
            f"{reset_url}\n\n"
            f"This link expires in {PASSWORD_RESET_EXPIRY_MINUTES} minutes and works once. "
            "If you did not request it, you can ignore this message.\n"
        ),
    )


def ensure_customer_user_for_email(email: str, full_name: str | None = None) -> dict[str, object] | None:
    normalized_email = clean_email(email)
    customer = get_customer_user_by_email(normalized_email)
    if customer is not None:
        return customer
    with get_db_connection() as conn:
        access = conn.execute(
            "SELECT 1 FROM account_access_emails WHERE email = ? LIMIT 1",
            (normalized_email,),
        ).fetchone()
        if access is None:
            return None
        timestamp = timestamp_now()
        conn.execute(
            """
            INSERT INTO customer_users (
                email, full_name, password_hash, is_active, email_verified_at,
                auth_version, created_at, updated_at, last_login_at
            )
            VALUES (?, ?, '', 1, NULL, 1, ?, ?, NULL)
            """,
            (normalized_email, (full_name or "").strip() or normalized_email, timestamp, timestamp),
        )
        conn.commit()
    return get_customer_user_by_email(normalized_email)


FIRST_SIGN_IN_TOKEN_PREFIX = "first_"
FIRST_SIGN_IN_SALT = "home-energy-watch.first-sign-in"


def first_sign_in_serializer():
    from itsdangerous import URLSafeTimedSerializer

    return URLSafeTimedSerializer(get_app_secret(), salt=FIRST_SIGN_IN_SALT)


def create_first_sign_in_token(email: str, kind: str) -> str:
    """A signed link for someone who has access but no sign-in record yet.

    Nothing is written when the link is requested; the sign-in record is created
    only when the emailed link is used, and the link stops working once it exists.
    """
    signed = first_sign_in_serializer().dumps({"email": clean_email(email), "kind": kind})
    # Same character set as the stored one-time tokens, so links survive any mail client.
    return FIRST_SIGN_IN_TOKEN_PREFIX + base64.urlsafe_b64encode(signed.encode("utf-8")).decode("ascii").rstrip("=")


def read_first_sign_in_token(token: str | None) -> dict[str, str] | None:
    from itsdangerous import BadSignature

    value = str(token or "")
    if not value.startswith(FIRST_SIGN_IN_TOKEN_PREFIX):
        return None
    encoded = value[len(FIRST_SIGN_IN_TOKEN_PREFIX):]
    try:
        signed = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")
        payload = first_sign_in_serializer().loads(signed, max_age=LOGIN_TOKEN_EXPIRY_MINUTES * 60)
    except (BadSignature, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("kind") not in {"customer", "commission"} or not payload.get("email"):
        return None
    email = clean_email(str(payload["email"]))
    # Single use: once the sign-in record exists, this link is spent.
    if get_staff_user_by_email(email) is not None or get_customer_user_by_email(email) is not None:
        return None
    if payload["kind"] == "commission" and get_commission_for_email(email) is None:
        return None
    if payload["kind"] == "customer" and not email_has_account_access(email):
        return None
    return {"email": email, "kind": str(payload["kind"])}


def email_has_account_access(email: str) -> bool:
    with get_db_connection() as conn:
        return conn.execute(
            "SELECT 1 FROM account_access_emails WHERE email = ? LIMIT 1",
            (clean_email(email),),
        ).fetchone() is not None


def send_first_sign_in_email(email: str, kind: str, base_url: str) -> None:
    token = create_first_sign_in_token(email, kind)
    login_url = build_absolute_url(base_url, f"/login/token?{urlencode({'token': token})}")
    send_transactional_email(
        clean_email(email),
        "Your Home Energy Watch sign-in link",
        (
            "Hello,\n\n"
            "Use this one-time link to open Home Energy Watch.\n\n"
            f"{login_url}\n\n"
            f"This link expires in {LOGIN_TOKEN_EXPIRY_MINUTES} minutes and works once. "
            "If you did not request it, you can ignore this message.\n"
        ),
    )


def send_account_access_email(access: dict[str, object], *, added_by: str, account_number: str, base_url: str) -> None:
    """Tell someone they can now open a shared account, so advisers know where to look."""
    login_url = build_absolute_url(base_url, "/login")
    level = str(access.get("access_level") or "Viewer")
    send_transactional_email(
        str(access["email"]),
        "You have access to a Home Energy Watch account",
        (
            "Hello,\n\n"
            f"{added_by} gave you {level} access to electric account {account_number} on Home Energy Watch.\n\n"
            f"Sign in with this email address at {login_url}. "
            "Every account shared with you appears under the same sign-in, and you can switch between them from the account list.\n\n"
            "If you were not expecting this, you can ignore this message.\n"
        ),
    )


def send_customer_login_link_email(customer_user: dict[str, object], base_url: str) -> None:
    token = create_customer_auth_token(
        int(customer_user["id"]),
        "login",
        timedelta(minutes=LOGIN_TOKEN_EXPIRY_MINUTES),
    )
    login_url = build_absolute_url(base_url, f"/login/token?{urlencode({'token': token})}")
    send_transactional_email(
        str(customer_user["email"]),
        "Your Home Energy Watch sign-in link",
        (
            f"Hello {customer_user['full_name']},\n\n"
            "Use this one-time link to open Home Energy Watch.\n\n"
            f"{login_url}\n\n"
            f"This link expires in {LOGIN_TOKEN_EXPIRY_MINUTES} minutes and works once. "
            "If you did not request it, you can ignore this message.\n"
        ),
    )


def send_staff_login_link_email(staff_user: dict[str, object], base_url: str) -> None:
    token = create_staff_auth_token(
        int(staff_user["id"]),
        "login",
        timedelta(minutes=LOGIN_TOKEN_EXPIRY_MINUTES),
    )
    login_url = build_absolute_url(base_url, f"/login/token?{urlencode({'token': token})}")
    send_transactional_email(
        str(staff_user["email"]),
        "Your Home Energy Watch commission sign-in link",
        (
            f"Hello {staff_user['full_name']},\n\n"
            "Use this one-time link to open the commission records available to your organization.\n\n"
            f"{login_url}\n\n"
            f"This link expires in {LOGIN_TOKEN_EXPIRY_MINUTES} minutes and works once. "
            "If you did not request it, you can ignore this message.\n"
        ),
    )


def consume_customer_login_token(token: str | None) -> dict[str, object]:
    record = load_valid_customer_auth_token(token, "login")
    if record is None:
        raise ValueError("That sign-in link is no longer available.")
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        cursor = conn.execute(
            "UPDATE customer_auth_tokens SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
            (timestamp, int(record["token_id"])),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise ValueError("That sign-in link is no longer available.")
        conn.execute(
            "UPDATE customer_users SET email_verified_at = COALESCE(email_verified_at, ?), last_login_at = ?, updated_at = ? WHERE id = ?",
            (timestamp, timestamp, timestamp, int(record["customer_user"]["id"])),
        )
        conn.commit()
    return get_customer_user_by_id(int(record["customer_user"]["id"])) or {}


def consume_staff_login_token(token: str | None) -> dict[str, object]:
    record = load_valid_staff_auth_token(token, "login")
    if record is None:
        raise ValueError("That sign-in link is no longer available.")
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        cursor = conn.execute(
            "UPDATE staff_auth_tokens SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
            (timestamp, int(record["token_id"])),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise ValueError("That sign-in link is no longer available.")
        conn.execute("UPDATE staff_users SET last_login_at = ?, updated_at = ? WHERE id = ?", (timestamp, timestamp, int(record["staff_user"]["id"])))
        conn.commit()
    return get_staff_user_by_id(int(record["staff_user"]["id"])) or {}


def audit_event_hash(
    event: dict[str, object],
    previous_hash: str | None,
) -> str:
    payload = {
        "previous_hash": previous_hash or "",
        "occurred_at": str(event.get("occurred_at") or ""),
        "actor_type": str(event.get("actor_type") or ""),
        "actor_id": event.get("actor_id"),
        "action": str(event.get("action") or ""),
        "account_id": event.get("account_id"),
        "target_type": event.get("target_type"),
        "target_id": event.get("target_id"),
        "request_id": str(event.get("request_id") or ""),
        "remote_hash": event.get("remote_hash"),
        "metadata_json": str(event.get("metadata_json") or "{}"),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hmac.new(
        get_audit_signing_key().encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


AUDIT_EVENT_COLUMNS = (
    "id", "occurred_at", "actor_type", "actor_id", "action", "account_id", "target_type",
    "target_id", "request_id", "remote_hash", "metadata_json", "previous_hash", "event_hash",
)


def ensure_audit_removals_table(conn: DatabaseConnection) -> None:
    """Signed markers for audit events that were deliberately removed.

    Removed events are gone. Each marker records where the gap is (the surviving
    event before it and its hash, the first surviving event after it and the
    hash that event links to), how many events were removed and why, signed with
    the audit key. The integrity check accepts a gap only where a matching,
    correctly signed marker exists, so every surviving event is still verified
    and any other change to the record still fails.
    """
    id_type = "BIGSERIAL" if conn.kind == "postgres" else "INTEGER"
    autoincrement = "" if conn.kind == "postgres" else " AUTOINCREMENT"
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS audit_chain_removals (
            id {id_type} PRIMARY KEY{autoincrement},
            after_event_id BIGINT,
            after_hash TEXT NOT NULL,
            before_event_id BIGINT NOT NULL,
            bridge_hash TEXT NOT NULL,
            removed_count INTEGER NOT NULL,
            removed_ids TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL,
            signature TEXT NOT NULL
        )
        """
    )


AUDIT_REMOVAL_FIELDS = (
    "after_event_id", "after_hash", "before_event_id", "bridge_hash",
    "removed_count", "removed_ids", "reason", "created_at",
)


def audit_removal_signature(marker: dict[str, object]) -> str:
    canonical = json.dumps(
        {field: marker.get(field) for field in AUDIT_REMOVAL_FIELDS},
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    )
    return hmac.new(
        ("audit-removal:" + get_audit_signing_key()).encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def load_audit_chain_rows(conn: DatabaseConnection) -> list[dict[str, object]]:
    columns = ", ".join(AUDIT_EVENT_COLUMNS)
    return [dict(row) for row in conn.execute(f"SELECT {columns} FROM audit_events ORDER BY id ASC").fetchall()]


def load_audit_removals(conn: DatabaseConnection) -> list[dict[str, object]]:
    if not table_exists(conn, "audit_chain_removals"):
        return []
    return [dict(row) for row in conn.execute("SELECT * FROM audit_chain_removals ORDER BY id").fetchall()]


def audit_chain_status(conn: DatabaseConnection) -> dict[str, object]:
    return audit_chain_status_for_rows(load_audit_chain_rows(conn), load_audit_removals(conn))


def _compress_ids(ids) -> str:
    ranges: list[str] = []
    start = prev = None
    for value in sorted(ids):
        if start is None:
            start = prev = value
        elif value == prev + 1:
            prev = value
        else:
            ranges.append(str(start) if start == prev else f"{start}-{prev}")
            start = prev = value
    if start is not None:
        ranges.append(str(start) if start == prev else f"{start}-{prev}")
    return ",".join(ranges)


def _removal_bridges(removals) -> dict[tuple[str, int, str], dict[str, object]]:
    bridges = {}
    for marker in removals or ():
        if hmac.compare_digest(str(marker.get("signature") or ""), audit_removal_signature(marker)):
            bridges[(str(marker["after_hash"]), int(marker["before_event_id"]), str(marker["bridge_hash"]))] = marker
    return bridges


def audit_chain_status_for_rows(
    rows: list[dict[str, object]],
    removals: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    bridges = _removal_bridges(removals)
    previous_hash = ""
    removed_events = 0
    for row in rows:
        mapping = dict(row)
        saved_previous = str(mapping.get("previous_hash") or "")
        saved_hash = str(mapping.get("event_hash") or "")
        if saved_hash and not hmac.compare_digest(saved_previous, previous_hash):
            marker = bridges.get((previous_hash, int(mapping["id"]), saved_previous))
            if marker is not None:
                removed_events += int(marker["removed_count"])
                previous_hash = saved_previous
        if not saved_hash or not hmac.compare_digest(saved_previous, previous_hash):
            return {
                "valid": False,
                "checked_events": len(rows),
                "failure_event_id": int(mapping["id"]),
            }
        expected_hash = audit_event_hash(mapping, previous_hash)
        if not hmac.compare_digest(saved_hash, expected_hash):
            return {
                "valid": False,
                "checked_events": len(rows),
                "failure_event_id": int(mapping["id"]),
            }
        previous_hash = saved_hash
    return {
        "valid": True,
        "checked_events": len(rows),
        "failure_event_id": None,
        "latest_hash": previous_hash,
        "removed_events": removed_events,
    }


def lock_audit_chain(conn: DatabaseConnection) -> None:
    """Serialize audit repair/removal with event writers for the whole transaction."""
    if conn.kind == "postgres":
        conn.execute("SELECT pg_advisory_xact_lock(?)", (POSTGRES_AUDIT_LOCK_KEY,))
        conn.execute("LOCK TABLE audit_events IN SHARE ROW EXCLUSIVE MODE")
    else:
        conn.execute("BEGIN IMMEDIATE")


def record_audit_removals(conn: DatabaseConnection, reason: str, *,
                          authorized_before=None, removed_event_ids=None) -> list[dict[str, object]]:
    """Mark every gap left by deliberately removed audit events.

    Only a pure gap qualifies: ids are missing between two surviving events and
    the later event's own hash recomputes. Any other break (an edited event, a
    changed key) is refused and nothing is written. Call inside the transaction
    that removed the events.
    """
    clean_reason = (reason or "").strip()[:200]
    if not clean_reason:
        raise ValueError("Give a reason for removing audit events.")
    ensure_audit_removals_table(conn)
    rows = load_audit_chain_rows(conn)
    removals = load_audit_removals(conn)
    if authorized_before is not None:
        if removed_event_ids is None or not audit_chain_status_for_rows(authorized_before, removals)["valid"]:
            raise ValueError("The audit chain was not intact before account removal.")
        authorized_ids = set(removed_event_ids)
        before_ids = {int(row["id"]) for row in authorized_before}
        if not authorized_ids <= before_ids:
            raise ValueError("Account removal named unknown audit events.")
        expected = [row for row in authorized_before if int(row["id"]) not in authorized_ids]
        if rows != expected:
            raise ValueError("Audit changes exceed the authorized account removal; nothing was written.")
    elif removed_event_ids is not None:
        raise ValueError("An intact pre-removal audit snapshot is required.")
    bridges = _removal_bridges(removals)
    created: list[dict[str, object]] = []
    previous_hash, previous_id = "", 0
    for row in rows:
        saved_previous = str(row.get("previous_hash") or "")
        row_id = int(row["id"])
        if not hmac.compare_digest(saved_previous, previous_hash) and (previous_hash, row_id, saved_previous) not in bridges:
            own_hash_ok = hmac.compare_digest(str(row.get("event_hash") or ""), audit_event_hash(row, saved_previous))
            missing = list(range(previous_id + 1, row_id))
            if not own_hash_ok or not missing:
                raise ValueError(
                    f"Audit event {row_id} does not follow a removal gap; the record was changed in another way. "
                    "Nothing was written."
                )
            marker = {
                "after_event_id": previous_id or None,
                "after_hash": previous_hash,
                "before_event_id": row_id,
                "bridge_hash": saved_previous,
                "removed_count": len(missing),
                "removed_ids": _compress_ids(missing),
                "reason": clean_reason,
                "created_at": timestamp_now(),
            }
            marker["signature"] = audit_removal_signature(marker)
            created.append(marker)
        if not hmac.compare_digest(str(row.get("event_hash") or ""), audit_event_hash(row, saved_previous)):
            raise ValueError(f"Audit event {row_id} was changed; nothing was written.")
        previous_hash, previous_id = str(row.get("event_hash") or ""), row_id
    for marker in created:
        conn.execute(
            f"INSERT INTO audit_chain_removals ({', '.join(AUDIT_REMOVAL_FIELDS)}, signature) "
            f"VALUES ({', '.join('?' for _ in AUDIT_REMOVAL_FIELDS)}, ?)",
            (*[marker[f] for f in AUDIT_REMOVAL_FIELDS], marker["signature"]),
        )
    if not audit_chain_status(conn)["valid"]:
        conn.rollback()
        raise ValueError("The audit record still does not verify; nothing was written.")
    return created


def backfill_audit_event_hashes(conn: DatabaseConnection) -> None:
    rows = load_audit_chain_rows(conn)
    if not rows:
        return
    saved_hashes = [str(dict(row).get("event_hash") or "") for row in rows]
    if all(not saved_hash for saved_hash in saved_hashes):
        previous_hash = ""
        for row in rows:
            mapping = dict(row)
            event_hash_value = audit_event_hash(mapping, previous_hash)
            conn.execute(
                "UPDATE audit_events SET previous_hash = ?, event_hash = ? WHERE id = ?",
                (previous_hash or None, event_hash_value, int(mapping["id"])),
            )
            previous_hash = event_hash_value
        return
    if any(not saved_hash for saved_hash in saved_hashes):
        raise RuntimeError("The audit record has an incomplete integrity chain.")
    status = audit_chain_status(conn)
    if not status["valid"]:
        raise RuntimeError("The audit record did not pass its integrity check.")


def verify_audit_chain() -> dict[str, object]:
    with get_db_connection() as conn:
        return audit_chain_status(conn)


def record_history_import_finished(job: dict[str, object] | None) -> None:
    """The audit entry for a usage file that has been added. Called by whichever process finished it."""
    if job is None or job["status"] != "succeeded":
        return
    record_audit_event(
        "history.imported",
        actor_type=str(job["actor_kind"]),
        actor_id=None if job.get("actor_id") is None else int(job["actor_id"]),
        account_number=str(job["account_number"]),
        target_type="history_import",
        target_id=str(job["public_id"]),
        metadata={
            "readings_in_file": int(job["total_count"] or 0),
            "added": int(job["added_count"]),
            "already_saved": int(job["present_count"]),
            "different_from_saved": int(job["conflict_count"]),
        },
    )


def record_audit_event(
    action: str,
    *,
    actor_type: str = "system",
    actor_id: int | None = None,
    account_number: str | None = None,
    target_type: str | None = None,
    target_id: object | None = None,
    metadata: dict[str, object] | None = None,
) -> int:
    normalized_action = (action or "").strip()
    if not normalized_action:
        raise ValueError("Audit actions require a name.")
    request_id = str(getattr(g, "request_id", "") or uuid4().hex) if has_request_context() else uuid4().hex
    metadata_json = json.dumps(metadata or {}, sort_keys=True, separators=(",", ":"))
    if len(metadata_json) > 4000:
        metadata_json = json.dumps({"detail": "Audit metadata exceeded the storage limit."})
    with get_db_connection() as conn:
        if conn.kind == "postgres":
            conn.execute("SELECT pg_advisory_xact_lock(?)", (POSTGRES_AUDIT_LOCK_KEY,))
        else:
            conn.execute("BEGIN IMMEDIATE")
        account_id = None
        if account_number:
            account_row = conn.execute(
                "SELECT id FROM accounts WHERE account_number = ?",
                (normalize_account_number(account_number),),
            ).fetchone()
            account_id = None if account_row is None else int(account_row["id"])
        previous_row = conn.execute(
            "SELECT event_hash FROM audit_events ORDER BY id DESC LIMIT 1"
        ).fetchone()
        previous_hash = "" if previous_row is None else str(previous_row["event_hash"] or "")
        if previous_row is not None and not previous_hash:
            conn.rollback()
            raise RuntimeError("The audit record has an incomplete integrity chain.")
        event = {
            "occurred_at": timestamp_now(),
            "actor_type": actor_type,
            "actor_id": actor_id,
            "action": normalized_action,
            "account_id": account_id,
            "target_type": clean_optional_text(target_type),
            "target_id": None if target_id is None else str(target_id),
            "request_id": request_id,
            "remote_hash": request_remote_hash(),
            "metadata_json": metadata_json,
        }
        event_hash_value = audit_event_hash(event, previous_hash)
        values = (
            event["occurred_at"],
            event["actor_type"],
            event["actor_id"],
            event["action"],
            event["account_id"],
            event["target_type"],
            event["target_id"],
            event["request_id"],
            event["remote_hash"],
            event["metadata_json"],
            previous_hash or None,
            event_hash_value,
        )
        insert_sql = """
            INSERT INTO audit_events (
                occurred_at, actor_type, actor_id, action, account_id, target_type,
                target_id, request_id, remote_hash, metadata_json, previous_hash, event_hash
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        if conn.kind == "postgres":
            row = conn.execute(f"{insert_sql} RETURNING id", values).fetchone()
            event_id = int(row["id"])
        else:
            cursor = conn.execute(insert_sql, values)
            event_id = int(cursor.lastrowid)
        conn.commit()
    return event_id


def list_audit_events(
    *,
    account_number: str | None = None,
    action: str | None = None,
    page: int = 1,
    per_page: int = 50,
) -> dict[str, object]:
    safe_page = max(1, int(page or 1))
    safe_per_page = min(100, max(25, int(per_page or 50)))
    clauses: list[str] = []
    params: list[object] = []
    if account_number:
        clauses.append("accounts.account_number = ?")
        params.append(normalize_account_number(account_number))
    normalized_action = (action or "").strip()
    if normalized_action:
        clauses.append("audit_events.action = ?")
        params.append(normalized_action)
    where_clause = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_db_connection() as conn:
        total_row = conn.execute(
            f"""
            SELECT COUNT(*) AS count
            FROM audit_events
            LEFT JOIN accounts ON accounts.id = audit_events.account_id
            {where_clause}
            """,
            tuple(params),
        ).fetchone()
        total = 0 if total_row is None else int(total_row["count"])
        total_pages = max(1, (total + safe_per_page - 1) // safe_per_page)
        safe_page = min(safe_page, total_pages)
        rows = conn.execute(
            f"""
            SELECT audit_events.*, accounts.account_number,
                   staff_users.full_name AS staff_name,
                   customer_users.full_name AS customer_name
            FROM audit_events
            LEFT JOIN accounts ON accounts.id = audit_events.account_id
            LEFT JOIN staff_users
              ON audit_events.actor_type = 'staff' AND staff_users.id = audit_events.actor_id
            LEFT JOIN customer_users
              ON audit_events.actor_type = 'customer' AND customer_users.id = audit_events.actor_id
            {where_clause}
            ORDER BY audit_events.id DESC
            LIMIT ? OFFSET ?
            """,
            tuple([*params, safe_per_page, (safe_page - 1) * safe_per_page]),
        ).fetchall()
    events: list[dict[str, object]] = []
    for row in rows:
        mapping = dict(row)
        actor_name = mapping.get("staff_name") or mapping.get("customer_name") or mapping["actor_type"].title()
        try:
            event_metadata = json.loads(mapping.get("metadata_json") or "{}")
        except json.JSONDecodeError:
            event_metadata = {}
        events.append(
            {
                "id": int(mapping["id"]),
                "occurred_at": mapping["occurred_at"],
                "actor_type": mapping["actor_type"],
                "actor_name": actor_name,
                "action": mapping["action"],
                "account_number": mapping.get("account_number"),
                "target_type": mapping.get("target_type"),
                "target_id": mapping.get("target_id"),
                "request_id": mapping["request_id"],
                "previous_hash": mapping.get("previous_hash") or "",
                "event_hash": mapping.get("event_hash") or "",
                "metadata": event_metadata,
            }
        )
    return {
        "events": events,
        "account_number": account_number or "",
        "action": normalized_action,
        "page": safe_page,
        "per_page": safe_per_page,
        "total": total,
        "total_pages": total_pages,
        "has_previous": safe_page > 1,
        "has_next": safe_page < total_pages,
    }


def audit_csv_value(value: object | None) -> object:
    if value is None:
        return ""
    if not isinstance(value, str):
        return value
    # A spreadsheet runs a cell as a formula when it starts with one of these, and some
    # skip leading spaces, tabs and line breaks before deciding.
    if value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
        return f"'{value}"
    return value


def build_audit_export_csv(account_number: str | None = None, action: str | None = None) -> str:
    clauses: list[str] = []
    params: list[object] = []
    if account_number:
        clauses.append("accounts.account_number = ?")
        params.append(normalize_account_number(account_number))
    normalized_action = (action or "").strip()
    if normalized_action:
        clauses.append("audit_events.action = ?")
        params.append(normalized_action)
    where_clause = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_db_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT audit_events.*, accounts.account_number,
                   staff_users.full_name AS staff_name,
                   customer_users.full_name AS customer_name
            FROM audit_events
            LEFT JOIN accounts ON accounts.id = audit_events.account_id
            LEFT JOIN staff_users
              ON audit_events.actor_type = 'staff' AND staff_users.id = audit_events.actor_id
            LEFT JOIN customer_users
              ON audit_events.actor_type = 'customer' AND customer_users.id = audit_events.actor_id
            {where_clause}
            ORDER BY audit_events.id ASC
            """,
            tuple(params),
        ).fetchall()
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(
        (
            "event_id",
            "occurred_at",
            "action",
            "actor_type",
            "actor_name",
            "account_number",
            "target_type",
            "target_id",
            "request_id",
            "previous_hash",
            "event_hash",
            "metadata_json",
        )
    )
    for row in rows:
        mapping = dict(row)
        actor_name = mapping.get("staff_name") or mapping.get("customer_name") or mapping["actor_type"].title()
        writer.writerow(
            tuple(
                audit_csv_value(value)
                for value in (
                    int(mapping["id"]),
                    mapping["occurred_at"],
                    mapping["action"],
                    mapping["actor_type"],
                    actor_name,
                    mapping.get("account_number"),
                    mapping.get("target_type"),
                    mapping.get("target_id"),
                    mapping["request_id"],
                    mapping.get("previous_hash"),
                    mapping.get("event_hash"),
                    mapping.get("metadata_json") or "{}",
                )
            )
        )
    return output.getvalue()


def customer_export_accounts(email: str) -> list[dict[str, object]]:
    normalized_email = clean_email(email)
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT accounts.id, accounts.account_number, accounts.display_name,
                   accounts.energy_company, accounts.baseline_date,
                   accounts.created_at, accounts.updated_at,
                   account_access_emails.access_level
            FROM account_access_emails
            JOIN accounts ON accounts.id = account_access_emails.account_id
            WHERE account_access_emails.email = ?
            ORDER BY accounts.account_number
            """,
            (normalized_email,),
        ).fetchall()
    return [dict(row) for row in rows]


def customer_export_json(value: object) -> str:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


def build_customer_data_archive(customer_user: dict[str, object]) -> tuple[bytes, int]:
    customer_id = int(customer_user["id"])
    email = clean_email(str(customer_user["email"]))
    accounts = customer_export_accounts(email)
    archive_buffer = io.BytesIO()
    with get_db_connection() as conn, zipfile.ZipFile(
        archive_buffer,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
    ) as archive:
        user_row = conn.execute(
            """
            SELECT email, full_name, email_verified_at, created_at, updated_at, last_login_at
            FROM customer_users
            WHERE id = ?
            """,
            (customer_id,),
        ).fetchone()
        billing_row = conn.execute(
            """
            SELECT plan_id, subscription_status, stripe_payment_reference, stripe_receipt_url,
                   stripe_amount_total, stripe_currency, current_period_end, created_at, updated_at
            FROM customer_billing
            WHERE customer_user_id = ?
            """,
            (customer_id,),
        ).fetchone()
        policy_rows = conn.execute(
            """
            SELECT terms_version, privacy_version, accepted_at
            FROM customer_policy_acceptances
            WHERE customer_user_id = ?
            ORDER BY accepted_at, id
            """,
            (customer_id,),
        ).fetchall()
        manifest = {
            "format_version": 4,
            "generated_at": timestamp_now(),
            "customer": {} if user_row is None else dict(user_row),
            "billing": {} if billing_row is None else dict(billing_row),
            "policy_acceptances": [dict(row) for row in policy_rows],
            "account_count": len(accounts),
        }
        archive.writestr("manifest.json", customer_export_json(manifest))

        for account in accounts:
            account_id = int(account["id"])
            account_number = str(account["account_number"])
            path_name = secure_filename(account_number) or f"account-{account_id}"
            prefix = f"accounts/{path_name}-{account_id}"
            household_row = conn.execute(
                """
                SELECT address, zip_code, occupant_count, year_built, square_footage,
                       heating_system, cooling_system, water_heater, notes,
                       latitude, longitude, weather_location, updated_at
                FROM household_profiles
                WHERE account_id = ?
                """,
                (account_id,),
            ).fetchone()
            inventory_rows = conn.execute(
                """
                SELECT label, quantity, watts_each, include_when_off, notes, created_at, updated_at
                FROM account_load_items
                WHERE account_id = ?
                ORDER BY id
                """,
                (account_id,),
            ).fetchall()
            connection_rows = conn.execute(
                """
                SELECT provider_name, connection_label, access_method, status,
                       last_sync_at, last_sync_status, last_sync_attempt_at,
                       created_at, updated_at
                FROM utility_connections
                WHERE account_id = ?
                ORDER BY provider_name, connection_label
                """,
                (account_id,),
            ).fetchall()
            authorization_rows = conn.execute(
                """
                SELECT authorization_version, authorization_scope, status,
                       granted_at, revoked_at
                FROM account_data_authorizations
                WHERE account_id = ? AND customer_user_id = ?
                ORDER BY created_at, id
                """,
                (account_id, customer_id),
            ).fetchall()
            request_rows = conn.execute(
                """
                SELECT request_type, status, requested_at, canceled_at,
                       reviewed_at, completed_at, policy_version
                FROM account_data_requests
                WHERE account_id = ? AND customer_user_id = ?
                ORDER BY created_at, id
                """,
                (account_id, customer_id),
            ).fetchall()
            import_rows = conn.execute(
                """
                SELECT path, interval_count, imported_at, service_point_id
                FROM imported_files
                WHERE account_id = ?
                ORDER BY imported_at, path
                """,
                (account_id,),
            ).fetchall()
            imports = [
                {
                    "source_file": Path(str(row["path"])).name,
                    "interval_count": int(row["interval_count"]),
                    "imported_at": row["imported_at"],
                    "service_point_id": row["service_point_id"],
                }
                for row in import_rows
            ]
            profile = {
                "account": {
                    "account_number": account_number,
                    "display_name": account["display_name"],
                    "energy_company": account["energy_company"],
                    "baseline_date": account["baseline_date"],
                    "created_at": account["created_at"],
                    "updated_at": account["updated_at"],
                },
                "access_level": account["access_level"],
                "household": {} if household_row is None else dict(household_row),
                "inventory": [dict(row) for row in inventory_rows],
                "utility_connections": [dict(row) for row in connection_rows],
                "data_authorizations": [dict(row) for row in authorization_rows],
                "data_requests": [dict(row) for row in request_rows],
                "imports": imports,
            }
            archive.writestr(f"{prefix}/profile.json", customer_export_json(profile))

            interval_rows = conn.execute(
                """
                SELECT start_epoch, duration_s, wh, source_path, imported_at
                FROM interval_readings
                WHERE account_id = ?
                ORDER BY start_epoch, duration_s
                """,
                (account_id,),
            ).fetchall()
            interval_output = io.StringIO(newline="")
            interval_writer = csv.writer(interval_output)
            interval_writer.writerow(
                ("start_epoch", "start_utc", "duration_seconds", "usage_wh", "usage_kwh", "source_file", "imported_at")
            )
            for row in interval_rows:
                start_epoch = int(row["start_epoch"])
                wh = float(row["wh"])
                interval_writer.writerow(
                    (
                        start_epoch,
                        datetime.fromtimestamp(start_epoch, tz=timezone.utc).isoformat(),
                        int(row["duration_s"]),
                        wh,
                        wh / 1000.0,
                        audit_csv_value(Path(str(row["source_path"])).name),
                        audit_csv_value(row["imported_at"]),
                    )
                )
            archive.writestr(f"{prefix}/interval-readings.csv", interval_output.getvalue())

            source_rows = conn.execute("""
                SELECT start_epoch, duration_s, source_path, asserted_wh,
                       matches_retained_value, record_kind, adapter_id,
                       first_observed_at, last_observed_at
                FROM interval_reading_sources WHERE account_id = ?
                ORDER BY start_epoch, duration_s, source_path, asserted_wh, record_kind
            """, (account_id,)).fetchall()
            source_output = io.StringIO(newline="")
            source_writer = csv.writer(source_output)
            source_writer.writerow(("start_epoch", "duration_seconds", "source_file", "asserted_wh",
                                    "matches_retained_value", "record_kind", "adapter_id",
                                    "first_observed_at", "last_observed_at"))
            for row in source_rows:
                source_writer.writerow(tuple(audit_csv_value(value) for value in (
                    row["start_epoch"], row["duration_s"], Path(str(row["source_path"])).name,
                    row["asserted_wh"], row["matches_retained_value"], row["record_kind"],
                    row["adapter_id"], row["first_observed_at"], row["last_observed_at"],
                )))
            archive.writestr(f"{prefix}/interval-sources.csv", source_output.getvalue())

            weather_rows = conn.execute(
                """
                SELECT weather_date, timezone, location_name, data_json, fetched_at
                FROM weather_daily_cache
                WHERE account_id = ?
                ORDER BY weather_date
                """,
                (account_id,),
            ).fetchall()
            weather: list[dict[str, object]] = []
            for row in weather_rows:
                try:
                    weather_data = json.loads(row["data_json"] or "{}")
                except json.JSONDecodeError:
                    weather_data = {}
                weather.append(
                    {
                        "date": row["weather_date"],
                        "timezone": row["timezone"],
                        "location": row["location_name"],
                        "fetched_at": row["fetched_at"],
                        "weather": weather_data,
                    }
                )
            archive.writestr(f"{prefix}/weather.json", customer_export_json(weather))

            report_rows = conn.execute(
                """
                SELECT filename
                FROM report_artifacts
                WHERE account_id = ?
                ORDER BY created_at, filename
                """,
                (account_id,),
            ).fetchall()
            for report_row in report_rows:
                filename = normalize_report_filename(str(report_row["filename"]))
                report_path = OUTPUT_DIR / filename
                if report_path.is_file() and report_path.stat().st_size <= MAX_EXPORT_REPORT_BYTES:
                    archive.write(report_path, arcname=f"{prefix}/reports/{filename}")
    return archive_buffer.getvalue(), len(accounts)


def list_billing_plans() -> list[dict[str, object]]:
    plans: list[dict[str, object]] = []
    for plan in BILLING_PLAN_DEFINITIONS:
        plan_copy = dict(plan)
        plan_copy["feature_labels"] = list(plan_copy.get("feature_labels") or ())
        # Older templates and records read this name; it now carries any interval.
        plan_copy["annual_price_label"] = plan_copy["price_label"]
        plan_copy["payment_ready"] = bool(
            plan_copy.get("checkout_supported")
            and billing_checkout_enabled()
            and get_stripe_secret_key()
            and get_stripe_price_id(plan_copy)
        )
        plans.append(plan_copy)
    return plans


def list_offered_billing_plans() -> list[dict[str, object]]:
    return [plan for plan in list_billing_plans() if plan.get("offered")]


def list_energy_company_groups() -> list[dict[str, object]]:
    """Every electric company a customer can pick, nationwide companies first, then state lists."""
    national = sorted({guide.provider for guide in UTILITY_DOWNLOAD_GUIDES}, key=str.lower)
    seen = {company.lower() for company in national}
    groups: list[dict[str, object]] = [{"label": "Electric companies", "companies": national}]
    for group in ENERGY_COMPANY_GROUPS:
        companies = [company for company in group["companies"] if company.lower() not in seen]
        seen.update(company.lower() for company in companies)
        if companies:
            groups.append({"label": group["label"], "companies": companies})
    return groups


def energy_company_option_groups(current: str | None = None) -> list[dict[str, object]]:
    """Dropdown groups; a saved company that is not on the list stays selectable."""
    groups = list_energy_company_groups()
    current_name = (current or "").strip()
    if current_name and current_name.lower() not in {company.lower() for company in list_energy_companies()}:
        groups = [{"label": "Saved for this account", "companies": [current_name]}] + groups
    return groups


def clean_selected_energy_company(value: object, *, allowed_current: str | None = None) -> str | None:
    """A company chosen from the dropdown. Blank means: find it from the ZIP code."""
    text = clean_form_text(None if value is None else str(value), "electric company", max_length=100)
    if not text:
        return None
    if allowed_current and text.lower() == str(allowed_current).strip().lower():
        return str(allowed_current).strip()
    companies_by_lower = {company.lower(): company for company in list_energy_companies()}
    if text.lower() not in companies_by_lower:
        raise ValueError("Choose your electric company from the list, or leave it blank to find it from your ZIP code.")
    return companies_by_lower[text.lower()]


def list_energy_companies() -> list[str]:
    companies: list[str] = []
    for group in list_energy_company_groups():
        companies.extend(str(company) for company in group["companies"])
    return companies


def list_utility_access_guides() -> list[dict[str, str]]:
    return [dict(guide) for guide in UTILITY_ACCESS_GUIDES]


def clean_energy_company(value: str | None) -> str:
    normalized = clean_form_text(value, "utility or provider name", max_length=100)
    if not normalized:
        return ""
    companies_by_lower = {company.lower(): company for company in list_energy_companies()}
    return companies_by_lower.get(normalized.lower(), normalized)


def clean_zip_code(value: str | None, *, required: bool = False) -> str:
    normalized = (value or "").strip()
    if not normalized:
        if required:
            raise ValueError("Enter the ZIP code for the service address.")
        return ""
    if not re.fullmatch(r"\d{5}(?:-\d{4})?", normalized):
        raise ValueError("Enter a five-digit ZIP code.")
    return normalized[:5]


def canonical_energy_company_name(raw_name: str, utility_id: object = None) -> str:
    normalized_id = ""
    if utility_id is not None:
        try:
            normalized_id = str(int(float(str(utility_id))))
        except (TypeError, ValueError):
            normalized_id = str(utility_id).strip()
    if normalized_id in ENERGY_COMPANY_BY_EIA_ID:
        return ENERGY_COMPANY_BY_EIA_ID[normalized_id]

    cleaned = re.sub(r"\s+-\s+\(NC\)$", "", (raw_name or "").strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned)
    known = clean_energy_company(cleaned)
    if known != cleaned or known in list_energy_companies():
        return known
    if cleaned.isupper():
        return cleaned.title().replace(" E M C", " EMC").replace(" Llc", " LLC")
    return cleaned


def get_billing_plan(plan_id: str | None) -> dict[str, object]:
    normalized_plan_id = (plan_id or DEFAULT_BILLING_PLAN_ID).strip().lower()
    normalized_plan_id = LEGACY_BILLING_PLAN_ALIASES.get(normalized_plan_id, normalized_plan_id)
    for plan in list_billing_plans():
        if plan["id"] == normalized_plan_id:
            return plan
    raise ValueError("Choose a valid plan.")


def resolve_customer_account_id(customer_user_id: int, account_number: str | None = None) -> int | None:
    customer = get_customer_user_by_id(int(customer_user_id))
    if customer is None:
        return None
    normalized_account = normalize_account_number(account_number) if account_number else None
    with get_db_connection() as conn:
        if normalized_account:
            row = conn.execute(
                """
                SELECT accounts.id
                FROM accounts
                JOIN account_access_emails ON account_access_emails.account_id = accounts.id
                WHERE accounts.account_number = ? AND account_access_emails.email = ?
                """,
                (normalized_account, str(customer["email"])),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT account_access_emails.account_id
                FROM account_access_emails
                WHERE account_access_emails.email = ?
                ORDER BY account_access_emails.account_id
                LIMIT 1
                """,
                (str(customer["email"]),),
            ).fetchone()
    return None if row is None else int(row["id"] if "id" in row.keys() else row["account_id"])


def serialize_customer_billing_row(row: sqlite3.Row | None, customer_user_id: int, account_id: int | None = None) -> dict[str, object]:
    if row is None:
        plan = get_billing_plan(DEFAULT_BILLING_PLAN_ID)
        return {
            "customer_user_id": int(customer_user_id),
            "account_id": int(account_id or 0),
            "plan_id": plan["id"],
            "plan_name": plan["name"],
            "annual_price_label": plan["annual_price_label"],
            "billing_interval": plan["billing_interval"],
            "payment_ready": plan["payment_ready"],
            "status": "not_started",
            "status_label": "Not started",
            "checkout_session_id": "",
            "stripe_customer_id": "",
            "stripe_subscription_id": "",
            "stripe_payment_intent_id": "",
            "stripe_payment_reference": "",
            "stripe_receipt_url": "",
            "stripe_amount_total": None,
            "stripe_currency": "",
            "payments_customer_id": "",
            "payments_order_id": "",
            "payments_checkout_session_id": "",
            "payments_receipt_id": "",
            "current_period_end": "",
        }
    mapping = dict(row)
    plan = get_billing_plan(str(mapping.get("plan_id") or "home"))
    status = mapping.get("subscription_status") or "not_started"
    status_labels = {
        "not_started": "Not started",
        "checkout_started": "Checkout started",
        "active": "Active",
        "trialing": "Trialing",
        "past_due": "Past due",
        "canceled": "Canceled",
        "incomplete": "Incomplete",
    }
    return {
        "customer_user_id": int(mapping["customer_user_id"]),
        "account_id": int(mapping.get("account_id") or account_id or 0),
        "plan_id": plan["id"],
        "plan_name": plan["name"],
        "annual_price_label": plan["annual_price_label"],
        "billing_interval": plan["billing_interval"],
        "payment_ready": plan["payment_ready"],
        "status": status,
        "status_label": status_labels.get(str(status), str(status).replace("_", " ").title()),
        "checkout_session_id": mapping.get("checkout_session_id") or "",
        "stripe_customer_id": mapping.get("stripe_customer_id") or "",
        "stripe_subscription_id": mapping.get("stripe_subscription_id") or "",
        "stripe_payment_intent_id": mapping.get("stripe_payment_intent_id") or "",
        "stripe_payment_reference": mapping.get("stripe_payment_reference") or "",
        "stripe_receipt_url": mapping.get("stripe_receipt_url") or "",
        "stripe_amount_total": mapping.get("stripe_amount_total"),
        "stripe_currency": mapping.get("stripe_currency") or "",
        "payments_customer_id": mapping.get("payments_customer_id") or "",
        "payments_order_id": mapping.get("payments_order_id") or "",
        "payments_checkout_session_id": mapping.get("payments_checkout_session_id") or "",
        "payments_receipt_id": mapping.get("payments_receipt_id") or "",
        "current_period_end": mapping.get("current_period_end") or "",
    }


def load_customer_billing(customer_user_id: int, account_number: str | None = None, account_id: int | None = None) -> dict[str, object]:
    resolved_account_id = int(account_id) if account_id is not None else resolve_customer_account_id(int(customer_user_id), account_number)
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT account_id, customer_user_id, plan_id, subscription_status, checkout_session_id,
                   stripe_customer_id, stripe_subscription_id, stripe_payment_intent_id,
                   stripe_payment_reference, stripe_receipt_url, stripe_amount_total,
                   stripe_currency,
                   payments_customer_id, payments_order_id, payments_checkout_session_id,
                   payments_receipt_id, current_period_end
            FROM customer_billing
            WHERE account_id = ?
            """,
            (int(resolved_account_id or 0),),
        ).fetchone()
    return serialize_customer_billing_row(row, int(customer_user_id), resolved_account_id)


def upsert_customer_billing(
    customer_user_id: int,
    plan_id: str,
    status: str,
    account_id: int | None = None,
    checkout_session_id: str | None = None,
    stripe_customer_id: str | None = None,
    stripe_subscription_id: str | None = None,
    stripe_payment_intent_id: str | None = None,
    stripe_payment_reference: str | None = None,
    stripe_receipt_url: str | None = None,
    stripe_amount_total: int | None = None,
    stripe_currency: str | None = None,
    payments_customer_id: str | None = None,
    payments_order_id: str | None = None,
    payments_checkout_session_id: str | None = None,
    payments_receipt_id: str | None = None,
    current_period_end: str | None = None,
) -> dict[str, object]:
    plan = get_billing_plan(plan_id)
    resolved_account_id = int(account_id or 0) or resolve_customer_account_id(int(customer_user_id))
    if resolved_account_id is None:
        raise ValueError("Choose an electric account before starting billing.")
    existing = load_customer_billing(int(customer_user_id), account_id=resolved_account_id)
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO customer_billing (
                account_id, customer_user_id, plan_id, subscription_status, checkout_session_id,
                stripe_customer_id, stripe_subscription_id, stripe_payment_intent_id,
                stripe_payment_reference, stripe_receipt_url, stripe_amount_total,
                stripe_currency,
                payments_customer_id, payments_order_id,
                payments_checkout_session_id, payments_receipt_id, current_period_end, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                plan_id = excluded.plan_id,
                subscription_status = excluded.subscription_status,
                checkout_session_id = excluded.checkout_session_id,
                stripe_customer_id = excluded.stripe_customer_id,
                stripe_subscription_id = excluded.stripe_subscription_id,
                stripe_payment_intent_id = excluded.stripe_payment_intent_id,
                stripe_payment_reference = excluded.stripe_payment_reference,
                stripe_receipt_url = excluded.stripe_receipt_url,
                stripe_amount_total = excluded.stripe_amount_total,
                stripe_currency = excluded.stripe_currency,
                payments_customer_id = excluded.payments_customer_id,
                payments_order_id = excluded.payments_order_id,
                payments_checkout_session_id = excluded.payments_checkout_session_id,
                payments_receipt_id = excluded.payments_receipt_id,
                current_period_end = excluded.current_period_end,
                updated_at = excluded.updated_at
            """,
            (
                int(resolved_account_id),
                int(customer_user_id),
                plan["id"],
                status,
                checkout_session_id if checkout_session_id is not None else existing["checkout_session_id"],
                stripe_customer_id if stripe_customer_id is not None else existing["stripe_customer_id"],
                stripe_subscription_id if stripe_subscription_id is not None else existing["stripe_subscription_id"],
                stripe_payment_intent_id
                if stripe_payment_intent_id is not None
                else existing["stripe_payment_intent_id"],
                stripe_payment_reference
                if stripe_payment_reference is not None
                else existing["stripe_payment_reference"],
                stripe_receipt_url if stripe_receipt_url is not None else existing["stripe_receipt_url"],
                stripe_amount_total if stripe_amount_total is not None else existing["stripe_amount_total"],
                stripe_currency if stripe_currency is not None else existing["stripe_currency"],
                payments_customer_id if payments_customer_id is not None else existing["payments_customer_id"],
                payments_order_id if payments_order_id is not None else existing["payments_order_id"],
                payments_checkout_session_id
                if payments_checkout_session_id is not None
                else existing["payments_checkout_session_id"],
                payments_receipt_id if payments_receipt_id is not None else existing["payments_receipt_id"],
                current_period_end if current_period_end is not None else existing["current_period_end"],
                timestamp,
                timestamp,
            ),
        )
        conn.commit()
    return load_customer_billing(int(customer_user_id), account_id=resolved_account_id)


def record_customer_plan_selection(customer_user_id: int, plan_id: str | None, account_id: int | None = None) -> dict[str, object]:
    plan = get_billing_plan(plan_id)
    billing = load_customer_billing(int(customer_user_id), account_id=account_id)
    status = str(billing["status"] or "not_started")
    if status == "active" and plan["id"] != billing["plan_id"]:
        status = "checkout_started"
    return upsert_customer_billing(int(customer_user_id), str(plan["id"]), status, account_id=account_id)


def normalize_host(value: str | None) -> str:
    host = (value or "").strip().lower()
    if not host:
        return ""
    if host.startswith("[") and "]" in host:
        return host.split("]", 1)[0] + "]"
    return host.split(":", 1)[0]


def parse_host_list(env_name: str, defaults: tuple[str, ...]) -> tuple[str, ...]:
    configured = tuple(
        normalized
        for normalized in (normalize_host(part) for part in (os.getenv(env_name, "") or "").split(","))
        if normalized
    )
    return configured or defaults


def get_marketing_hosts() -> tuple[str, ...]:
    return parse_host_list("POWER_MARKETING_HOSTS", DEFAULT_MARKETING_HOSTS)


def get_app_hosts() -> tuple[str, ...]:
    return parse_host_list("POWER_APP_HOSTS", DEFAULT_APP_HOSTS)


def is_marketing_host(host: str | None) -> bool:
    return normalize_host(host) in set(get_marketing_hosts())


def is_app_host(host: str | None) -> bool:
    return normalize_host(host) in set(get_app_hosts())


def current_request_host() -> str:
    if not has_request_context():
        return ""
    # Forwarded headers are applied by ProxyFix only when POWER_TRUST_PROXY is on,
    # so request.host is already the proxy-reported host when that is trusted and
    # the real Host header otherwise. Reading X-Forwarded-Host directly here would
    # let any client choose the host used in emailed links.
    return normalize_host(request.host)


def infer_request_scheme() -> str:
    if not has_request_context():
        return "https"
    scheme = (request.scheme or "").strip()
    return scheme or "https"


def build_base_url_for_host(host: str | None, fallback_url_root: str | None = None) -> str:
    normalized_host = normalize_host(host)
    if not normalized_host:
        return (fallback_url_root or "").strip().rstrip("/")

    if fallback_url_root:
        parsed = urlsplit(fallback_url_root)
        scheme = parsed.scheme or infer_request_scheme()
    else:
        scheme = infer_request_scheme()
    return f"{scheme}://{normalized_host}"


def build_marketing_base_url(fallback_url_root: str | None = None) -> str:
    configured = (os.getenv("POWER_MARKETING_BASE_URL") or "").strip()
    if configured:
        return configured.rstrip("/")

    current_host = current_request_host()
    if current_host and not is_app_host(current_host):
        return build_base_url_for_host(current_host, fallback_url_root)

    marketing_hosts = get_marketing_hosts()
    if marketing_hosts:
        return build_base_url_for_host(marketing_hosts[0], fallback_url_root)
    return (fallback_url_root or "").strip().rstrip("/")


def build_public_base_url(fallback_url_root: str | None = None) -> str:
    configured = (os.getenv("POWER_PUBLIC_BASE_URL") or "").strip()
    if configured:
        return configured.rstrip("/")

    current_host = current_request_host()
    if current_host and not is_marketing_host(current_host):
        return build_base_url_for_host(current_host, fallback_url_root)

    app_hosts = get_app_hosts()
    if app_hosts:
        return build_base_url_for_host(app_hosts[0], fallback_url_root)
    return (fallback_url_root or "").strip().rstrip("/")


def build_absolute_url(base_url: str, path: str) -> str:
    clean_base = (base_url or "").rstrip("/")
    clean_path = path if path.startswith("/") else f"/{path}"
    return f"{clean_base}{clean_path}"


def get_stripe_secret_key() -> str:
    return (os.getenv("STRIPE_SECRET_KEY") or "").strip()


def get_stripe_webhook_secret() -> str:
    return (os.getenv("STRIPE_WEBHOOK_SECRET") or "").strip()


def get_stripe_connect_webhook_secret() -> str:
    """Signing secret of the separate Stripe endpoint that receives events about partners' own Stripe accounts."""
    return (os.getenv("STRIPE_CONNECT_WEBHOOK_SECRET") or "").strip()


def process_stripe_connect_event(event: object) -> str:
    """Apply a verified event about a partner's Stripe account once. Returns handled, ignored, stale or duplicate."""
    event_id = str(extract_mapping_value(event, "id") or "").strip()
    if event_id:
        with get_db_connection() as conn:
            claimed = conn.execute(
                """
                INSERT INTO processed_stripe_events (event_id, event_type, created, subscription_id, processed_at)
                VALUES (?, ?, ?, NULL, ?)
                ON CONFLICT (event_id) DO NOTHING
                """,
                (event_id, str(extract_mapping_value(event, "type") or ""), stripe_event_created_epoch(event), timestamp_now()),
            ).rowcount
            conn.commit()
        if not claimed:
            return "duplicate"
    try:
        return affiliate_payouts.handle_connect_event(sys.modules[__name__], event)
    except Exception:
        if event_id:
            # Release the claim so Stripe's retry can apply the event.
            with get_db_connection() as conn:
                conn.execute("DELETE FROM processed_stripe_events WHERE event_id = ?", (event_id,))
                conn.commit()
        raise


def get_stripe_api_version() -> str:
    return (os.getenv("STRIPE_API_VERSION") or DEFAULT_STRIPE_API_VERSION).strip()


def get_stripe_account_id() -> str:
    return (os.getenv("STRIPE_ACCOUNT_ID") or "").strip()


def billing_checkout_enabled() -> bool:
    return (os.getenv("POWER_BILLING_ENABLED") or "false").strip().lower() in {"1", "true", "yes"}


def get_stripe_price_id(plan: dict[str, object]) -> str:
    env_name = str(plan.get("stripe_price_env") or "")
    return (os.getenv(env_name) or "").strip()


def clean_promotion_code(value: str | None) -> str:
    normalized = (value or "").strip().upper()
    if not normalized:
        raise ValueError("Promotion code is required.")
    if not re.fullmatch(r"[A-Z0-9-]+", normalized):
        raise ValueError("Promotion codes can only use letters, numbers, and dashes.")
    return normalized


def extract_mapping_value(obj: object, key: str) -> object:
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def normalize_stripe_id(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    candidate = extract_mapping_value(value, "id")
    return str(candidate or "")


def normalize_stripe_timestamp(value: object) -> str:
    if value in {None, ""}:
        return ""
    try:
        return datetime.fromtimestamp(int(value), tz=tz.UTC).isoformat()
    except Exception:
        return str(value)


def configure_stripe() -> None:
    if stripe is None:
        raise ValueError("Payment is not available in this build.")
    secret_key = get_stripe_secret_key()
    if not secret_key:
        raise ValueError("Payment is not connected yet.")
    stripe.api_key = secret_key
    stripe.api_version = get_stripe_api_version()


def build_stripe_metadata(customer_user: dict[str, object], plan: dict[str, object], account_id: int | None = None) -> dict[str, str]:
    customer_user_id = str(customer_user["id"])
    metadata = {
        "project": "home-energy-watch",
        "project_name": "Home Energy Watch",
        "project_domain": "app.homeenergywatch.com",
        "customer_user_id": customer_user_id,
        "plan_id": str(plan["id"]),
        "billing_interval": str(plan["billing_interval"]),
        "reference": f"customer_billing:{customer_user_id}:{plan['id']}",
    }
    affiliate_slug, affiliate_tag = current_referral()
    referring_affiliate = get_affiliate_by_slug(affiliate_slug) if affiliate_slug else None
    if referring_affiliate:
        metadata["affiliate_slug"] = str(referring_affiliate["slug"])
        if affiliate_tag:
            metadata["affiliate_tag"] = affiliate_tag
    return metadata


def validated_stripe_price_id(plan: dict[str, object]) -> str:
    """Return the plan's Stripe price after checking it charges what the plan says."""
    price_id = get_stripe_price_id(plan)
    if not price_id:
        raise ValueError("Payment is not connected for that plan yet.")
    verify_configured_stripe_account()
    price = stripe.Price.retrieve(price_id)
    recurring = extract_mapping_value(price, "recurring")
    if (
        not extract_mapping_value(price, "active")
        or extract_mapping_value(price, "unit_amount") != int(plan["unit_amount"])
        or extract_mapping_value(price, "currency") != "usd"
        or extract_mapping_value(recurring, "interval") != str(plan["billing_interval"])
        or extract_mapping_value(recurring, "interval_count") != 1
        or bool(extract_mapping_value(price, "livemode")) != get_stripe_secret_key().startswith("sk_live_")
    ):
        raise ValueError(f"The {plan['name']} price is not configured correctly. Payment cannot start.")
    return price_id


# New customers pay before anything they typed is written to the database.
# Until payment completes, the sign-up form lives only in the encrypted
# session cookie; Stripe sees the email and an opaque reference.
SIGNUP_CHECKOUT_REFERENCE_PREFIX = "signup:"
PENDING_SIGNUP_SESSION_KEY = "pending_signup"
PENDING_SIGNUP_MAX_AGE_SECONDS = 24 * 3600
PENDING_SIGNUP_MAX_SEALED_LENGTH = 3000
SIGNUP_FORM_FIELDS = (
    "full_name", "email", "account_number", "energy_company", "meter_value", "address", "zip_code",
    "plan_id", "occupant_count", "year_built", "square_footage", "heating_system", "cooling_system",
    "water_heater", "notes",
)
PAID_CHECKOUT_PAYMENT_STATUSES = {"paid", "no_payment_required"}


def create_signup_checkout_session(
    email: str,
    plan_id: str | None,
    reference: str,
    base_url: str,
    affiliate_slug: str | None = None,
) -> dict[str, object]:
    if not billing_checkout_enabled():
        raise ValueError("Online payment is not open yet.")
    configure_stripe()
    plan = get_billing_plan(plan_id)
    if not plan.get("offered"):
        raise ValueError("That plan is no longer offered.")
    price_id = validated_stripe_price_id(plan)
    metadata = {
        "project": "home-energy-watch",
        "project_name": "Home Energy Watch",
        "project_domain": "app.homeenergywatch.com",
        "plan_id": str(plan["id"]),
        "billing_interval": str(plan["billing_interval"]),
        "signup_reference": reference,
    }
    if affiliate_slug and get_affiliate_by_slug(affiliate_slug):
        metadata["affiliate_slug"] = affiliate_slug
    session_obj = stripe.checkout.Session.create(
        mode="subscription",
        customer_email=clean_email(email),
        line_items=[{"price": price_id, "quantity": 1}],
        success_url=f"{base_url}/signup/complete?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{base_url}/signup?resume=1",
        client_reference_id=SIGNUP_CHECKOUT_REFERENCE_PREFIX + reference,
        metadata=metadata,
        subscription_data={"metadata": metadata},
        allow_promotion_codes=True,
    )
    session_id = normalize_stripe_id(session_obj)
    session_url = str(extract_mapping_value(session_obj, "url") or "")
    if not session_id or not session_url:
        raise ValueError("Payment could not start. Please try again.")
    return {"id": session_id, "url": session_url}


def retrieve_paid_signup_checkout(session_id: str, reference: str) -> object:
    """Load a sign-up checkout and confirm it is this browser's and is paid."""
    configure_stripe()
    session_obj = stripe.checkout.Session.retrieve(
        session_id,
        expand=["subscription", "payment_intent.charges", "invoice"],
    )
    owner = str(extract_mapping_value(session_obj, "client_reference_id") or "")
    if not reference or not secrets.compare_digest(owner, SIGNUP_CHECKOUT_REFERENCE_PREFIX + reference):
        raise PermissionError("That payment belongs to a different sign-up.")
    payment_status = str(extract_mapping_value(session_obj, "payment_status") or "")
    if payment_status not in PAID_CHECKOUT_PAYMENT_STATUSES:
        raise ValueError("Payment has not finished yet. Please wait a moment and try again.")
    return session_obj


def link_signup_subscription(customer_user: dict[str, object], plan_id: str, account_id: int, session_obj: object) -> None:
    """Tag the Stripe subscription so later webhooks find the new account."""
    subscription_id = normalize_stripe_id(extract_mapping_value(session_obj, "subscription"))
    if not subscription_id or not hasattr(stripe, "Subscription"):
        return
    metadata = build_stripe_metadata(customer_user, get_billing_plan(plan_id))
    metadata["account_id"] = str(account_id)
    stripe.Subscription.modify(subscription_id, metadata=metadata)


def open_checkout_for_billing(customer_user: dict[str, object], plan_id: str, account_id: int) -> dict[str, object] | None:
    """Stop one electric account being charged twice.

    - An account whose plan is already active is refused: a second checkout would be a second subscription.
    - A checkout already started for the same plan and still open at Stripe is reused, so clicking
      twice, or coming back in another tab, leads to the same payment page instead of a second one.
    - A started checkout that Stripe says is already paid is applied, and no new one is opened.
    """
    billing = load_customer_billing(int(customer_user["id"]), account_id=account_id)
    if str(billing.get("status") or "") in {"active", "trialing"} and billing.get("stripe_subscription_id"):
        raise ValueError("This electric account already has an active plan. Use Manage billing to change or cancel it.")
    previous_id = str(billing.get("checkout_session_id") or "")
    if str(billing.get("status") or "") != "checkout_started" or not previous_id or str(billing.get("plan_id") or "") != plan_id:
        return None
    try:
        previous = stripe.checkout.Session.retrieve(previous_id)
    except Exception as exc:
        log_handled_exception("billing.previous_checkout_lookup_failed", exc)
        return None
    if str(extract_mapping_value(previous, "client_reference_id") or "") != str(customer_user["id"]):
        return None
    if str(extract_mapping_value(previous, "payment_status") or "") in PAID_CHECKOUT_PAYMENT_STATUSES:
        try:
            refresh_customer_billing_from_stripe(customer_user, previous_id)
        except Exception as exc:
            log_handled_exception("billing.status_refresh_failed", exc)
        raise ValueError("Your payment already went through and is being confirmed. Reload this page in a moment.")
    previous_url = str(extract_mapping_value(previous, "url") or "")
    if str(extract_mapping_value(previous, "status") or "") == "open" and previous_url:
        return {"id": previous_id, "url": previous_url}
    return None


def create_customer_checkout_session(
    customer_user: dict[str, object],
    plan_id: str | None,
    base_url: str,
    account_number: str | None = None,
) -> dict[str, object]:
    if not billing_checkout_enabled():
        raise ValueError("Online payment is not open yet.")
    configure_stripe()
    plan = get_billing_plan(plan_id)
    if not plan.get("offered"):
        raise ValueError("That plan is no longer offered.")
    account_id = resolve_customer_account_id(int(customer_user["id"]), account_number)
    if account_id is None:
        raise ValueError("Choose an electric account before starting billing.")
    price_id = validated_stripe_price_id(plan)
    existing = open_checkout_for_billing(customer_user, str(plan["id"]), int(account_id))
    if existing is not None:
        return existing
    metadata = build_stripe_metadata(customer_user, plan)
    metadata["account_id"] = str(account_id)
    session_obj = stripe.checkout.Session.create(
        mode="subscription",
        customer_email=str(customer_user["email"]),
        line_items=[{"price": price_id, "quantity": 1}],
        success_url=f"{base_url}/billing/success?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{base_url}/billing/cancel",
        client_reference_id=str(customer_user["id"]),
        metadata=metadata,
        subscription_data={"metadata": metadata},
        allow_promotion_codes=True,
    )
    session_id = normalize_stripe_id(session_obj)
    session_url = str(extract_mapping_value(session_obj, "url") or "")
    if not session_id or not session_url:
        raise ValueError("Payment could not start. Please try again.")
    upsert_customer_billing(
        int(customer_user["id"]),
        str(plan["id"]),
        "checkout_started",
        account_id=account_id,
        checkout_session_id=session_id,
        stripe_customer_id=normalize_stripe_id(extract_mapping_value(session_obj, "customer")),
        stripe_subscription_id=normalize_stripe_id(extract_mapping_value(session_obj, "subscription")),
        stripe_payment_intent_id=normalize_stripe_id(extract_mapping_value(session_obj, "payment_intent")),
        stripe_payment_reference=resolve_stripe_payment_reference(session_obj),
    )
    return {"id": session_id, "url": session_url}


def create_customer_portal_session(customer_user: dict[str, object], base_url: str, account_number: str | None = None) -> dict[str, object]:
    configure_stripe()
    billing = load_customer_billing(int(customer_user["id"]), account_number=account_number)
    stripe_customer_id = str(billing["stripe_customer_id"] or "")
    if not stripe_customer_id:
        raise ValueError("Billing is not active yet.")
    session_obj = stripe.billing_portal.Session.create(
        customer=stripe_customer_id,
        return_url=f"{base_url}/customer/billing",
    )
    session_url = str(extract_mapping_value(session_obj, "url") or "")
    if not session_url:
        raise ValueError("Billing portal could not start. Please try again.")
    return {"url": session_url}


def stripe_subscription_status_to_billing_status(status: str) -> str:
    normalized = (status or "").strip().lower()
    if normalized in {"active", "trialing"}:
        return normalized
    if normalized in {"past_due", "unpaid", "incomplete", "incomplete_expired"}:
        return "past_due" if normalized in {"past_due", "unpaid"} else "incomplete"
    if normalized in {"canceled", "cancelled"}:
        return "canceled"
    return normalized or "checkout_started"


def read_checkout_metadata(session_obj: object) -> dict[str, object]:
    metadata = extract_mapping_value(session_obj, "metadata") or {}
    return metadata if isinstance(metadata, dict) else {}


def read_subscription_metadata(subscription_obj: object) -> dict[str, object]:
    metadata = extract_mapping_value(subscription_obj, "metadata") or {}
    return metadata if isinstance(metadata, dict) else {}


def extract_stripe_receipt_url(session_obj: object) -> str:
    invoice_obj = extract_mapping_value(session_obj, "invoice")
    hosted_invoice_url = extract_mapping_value(invoice_obj, "hosted_invoice_url")
    if hosted_invoice_url:
        return str(hosted_invoice_url)
    payment_intent = extract_mapping_value(session_obj, "payment_intent")
    charges = extract_mapping_value(payment_intent, "charges")
    data = extract_mapping_value(charges, "data")
    if isinstance(data, list) and data:
        receipt_url = extract_mapping_value(data[0], "receipt_url")
        if receipt_url:
            return str(receipt_url)
    return ""


def normalize_stripe_amount(value: object) -> int | None:
    if value in {None, ""}:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def extract_stripe_amount_total(session_obj: object) -> int | None:
    return normalize_stripe_amount(extract_mapping_value(session_obj, "amount_total"))


def extract_stripe_currency(session_obj: object) -> str:
    currency = extract_mapping_value(session_obj, "currency")
    return str(currency or "").strip().lower()


def resolve_stripe_payment_reference(session_obj: object) -> str:
    payment_intent_id = normalize_stripe_id(extract_mapping_value(session_obj, "payment_intent"))
    if payment_intent_id:
        return payment_intent_id
    return normalize_stripe_id(session_obj)


def customer_can_reach_account_id(email: str, account_id: int) -> bool:
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT id FROM account_access_emails WHERE account_id = ? AND email = ?",
            (int(account_id), clean_email(email)),
        ).fetchone()
    return row is not None


def refresh_customer_billing_from_stripe(customer_user: dict[str, object], session_id: str | None = None) -> dict[str, object]:
    configure_stripe()
    billing = load_customer_billing(int(customer_user["id"]))
    target_session_id = (session_id or str(billing.get("checkout_session_id") or "")).strip()
    if not target_session_id:
        return billing
    session_obj = stripe.checkout.Session.retrieve(
        target_session_id,
        expand=["subscription", "payment_intent.charges", "invoice"],
    )
    metadata = read_checkout_metadata(session_obj)
    # Only accept a checkout session this customer started, for an account they can reach.
    session_owner = str(
        extract_mapping_value(session_obj, "client_reference_id") or metadata.get("customer_user_id") or ""
    ).strip()
    if session_owner != str(customer_user["id"]):
        raise PermissionError("That checkout session belongs to a different sign-in.")
    metadata_account_id = int(metadata["account_id"]) if str(metadata.get("account_id") or "").isdigit() else int(billing.get("account_id") or 0)
    if metadata_account_id and not customer_can_reach_account_id(str(customer_user["email"]), metadata_account_id):
        raise PermissionError("That checkout session is for an account this sign-in cannot reach.")
    plan_id = str(metadata.get("plan_id") or billing["plan_id"])
    return apply_checkout_session_to_billing(customer_user, session_obj, metadata_account_id, plan_id)


def apply_checkout_session_to_billing(
    customer_user: dict[str, object],
    session_obj: object,
    account_id: int,
    plan_id: str,
) -> dict[str, object]:
    target_session_id = normalize_stripe_id(session_obj)
    subscription_obj = extract_mapping_value(session_obj, "subscription")
    subscription_id = normalize_stripe_id(subscription_obj)
    subscription_status = str(extract_mapping_value(subscription_obj, "status") or "")
    payment_status = str(extract_mapping_value(session_obj, "payment_status") or "")
    billing_status = stripe_subscription_status_to_billing_status(subscription_status)
    if not subscription_status and payment_status in {"paid", "no_payment_required"}:
        billing_status = "active"
    current_period_end = normalize_stripe_timestamp(extract_mapping_value(subscription_obj, "current_period_end"))
    return upsert_customer_billing(
        int(customer_user["id"]),
        plan_id,
        billing_status,
        account_id=account_id,
        checkout_session_id=target_session_id,
        stripe_customer_id=normalize_stripe_id(extract_mapping_value(session_obj, "customer")),
        stripe_subscription_id=subscription_id,
        stripe_payment_intent_id=normalize_stripe_id(extract_mapping_value(session_obj, "payment_intent")),
        stripe_payment_reference=resolve_stripe_payment_reference(session_obj),
        stripe_receipt_url=extract_stripe_receipt_url(session_obj),
        stripe_amount_total=extract_stripe_amount_total(session_obj),
        stripe_currency=extract_stripe_currency(session_obj),
        current_period_end=current_period_end,
    )


def handle_stripe_event(event: object) -> None:
    event_type = str(extract_mapping_value(event, "type") or "")
    data = extract_mapping_value(event, "data") or {}
    event_object = extract_mapping_value(data, "object") if not isinstance(data, dict) else data.get("object")
    if event_object is None:
        return

    # A paid sign-up: create the account now, whether or not the customer's browser comes back.
    if signup_recovery.handle_event(sys.modules[__name__], event_type, event_object):
        return

    if event_type == "checkout.session.completed":
        metadata = read_checkout_metadata(event_object)
        customer_user_id = metadata.get("customer_user_id")
        if not customer_user_id:
            return
        plan_id = str(metadata.get("plan_id") or "home")
        account_id = int(metadata["account_id"]) if str(metadata.get("account_id") or "").isdigit() else None
        payment_status = str(extract_mapping_value(event_object, "payment_status") or "")
        status = "active" if payment_status in {"paid", "no_payment_required"} else "checkout_started"
        upsert_customer_billing(
            int(customer_user_id),
            plan_id,
            status,
            account_id=account_id,
            checkout_session_id=normalize_stripe_id(event_object),
            stripe_customer_id=normalize_stripe_id(extract_mapping_value(event_object, "customer")),
            stripe_subscription_id=normalize_stripe_id(extract_mapping_value(event_object, "subscription")),
            stripe_payment_intent_id=normalize_stripe_id(extract_mapping_value(event_object, "payment_intent")),
            stripe_payment_reference=resolve_stripe_payment_reference(event_object),
            stripe_amount_total=extract_stripe_amount_total(event_object),
            stripe_currency=extract_stripe_currency(event_object),
        )
        affiliate = get_affiliate_by_slug(str(metadata.get("affiliate_slug") or ""))
        amount = extract_stripe_amount_total(event_object)
        if affiliate is not None and amount is not None and str(extract_mapping_value(event_object, "payment_status") or "") in {"paid", "no_payment_required"}:
            record_affiliate_commission(
                affiliate,
                normalize_stripe_id(event_object),
                int(customer_user_id),
                affiliate_payments.session_base(sys.modules[__name__], event_object, amount),
                extract_stripe_currency(event_object) or "usd",
                resolve_stripe_payment_reference(event_object),
                source_tag=str(metadata.get("affiliate_tag") or ""),
                invoice_id=normalize_stripe_id(extract_mapping_value(event_object, "invoice")),
                subscription_id=normalize_stripe_id(extract_mapping_value(event_object, "subscription")),
                account_id=account_id,
                billing_reason="subscription_create" if extract_mapping_value(event_object, "subscription") else "",
            )
        return

    if event_type in {"customer.subscription.updated", "customer.subscription.deleted"}:
        metadata = read_subscription_metadata(event_object)
        customer_user_id = metadata.get("customer_user_id")
        if not customer_user_id:
            return
        plan_id = str(metadata.get("plan_id") or "home")
        account_id = int(metadata["account_id"]) if str(metadata.get("account_id") or "").isdigit() else None
        status = "canceled" if event_type == "customer.subscription.deleted" else stripe_subscription_status_to_billing_status(
            str(extract_mapping_value(event_object, "status") or "")
        )
        upsert_customer_billing(
            int(customer_user_id),
            plan_id,
            status,
            account_id=account_id,
            stripe_customer_id=normalize_stripe_id(extract_mapping_value(event_object, "customer")),
            stripe_subscription_id=normalize_stripe_id(event_object),
            current_period_end=normalize_stripe_timestamp(extract_mapping_value(event_object, "current_period_end")),
        )
        return

    # Renewals, refunds and disputes update the affiliate commission ledger.
    affiliate_payments.handle_event(sys.modules[__name__], event_type, event_object, event)
    affiliate_payouts.handle_event(sys.modules[__name__], event_type, event_object)


def stripe_event_created_epoch(event: object) -> int | None:
    value = extract_mapping_value(event, "created")
    try:
        return int(value) if value is not None and str(value).strip() != "" else None
    except (TypeError, ValueError):
        return None


def stripe_event_subscription_id(event: object) -> str:
    event_type = str(extract_mapping_value(event, "type") or "")
    data = extract_mapping_value(event, "data") or {}
    event_object = extract_mapping_value(data, "object") if not isinstance(data, dict) else data.get("object")
    if event_object is None:
        return ""
    if event_type.startswith("customer.subscription."):
        return normalize_stripe_id(event_object)
    if event_type == "checkout.session.completed":
        # A late checkout completion must not revive a subscription that was deleted since.
        return normalize_stripe_id(extract_mapping_value(event_object, "subscription"))
    return ""


def process_stripe_event(event: object) -> str:
    """Apply a verified Stripe event once and in order; returns processed, duplicate or stale."""
    event_id = str(extract_mapping_value(event, "id") or "").strip()
    event_type = str(extract_mapping_value(event, "type") or "")
    created = stripe_event_created_epoch(event)
    subscription_id = stripe_event_subscription_id(event)
    last_created = None
    if subscription_id and created is not None:
        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT MAX(created) AS last_created FROM processed_stripe_events WHERE subscription_id = ?",
                (subscription_id,),
            ).fetchone()
        last_created = row["last_created"] if row is not None else None
    outcome = "stale" if last_created is not None and created < int(last_created) else "processed"
    if event_id:
        # Claim the event first so two concurrent deliveries cannot both apply it.
        with get_db_connection() as conn:
            claimed = conn.execute(
                """
                INSERT INTO processed_stripe_events (event_id, event_type, created, subscription_id, processed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (event_id) DO NOTHING
                """,
                (
                    event_id,
                    event_type,
                    created,
                    # Stale events are recorded for idempotency but do not advance the watermark.
                    subscription_id or None if outcome == "processed" else None,
                    timestamp_now(),
                ),
            ).rowcount
            conn.commit()
        if not claimed:
            return "duplicate"
    if outcome in ("processed", "stale"):
        try:
            if outcome == "processed":
                handle_stripe_event(event)
            else:
                # Out of order for its subscription, so billing state is left alone. A paid sign-up still
                # has to be finished: that asks Stripe for the current truth and does not use this event's data.
                stale_data = extract_mapping_value(event, "data") or {}
                stale_object = stale_data.get("object") if isinstance(stale_data, dict) else extract_mapping_value(stale_data, "object")
                if stale_object is not None:
                    signup_recovery.handle_event(sys.modules[__name__], event_type, stale_object)
        except Exception:
            if event_id:
                # Release the claim so Stripe's retry can apply the event.
                with get_db_connection() as conn:
                    conn.execute("DELETE FROM processed_stripe_events WHERE event_id = ?", (event_id,))
                    conn.commit()
            raise
    return outcome


def verify_configured_stripe_account() -> None:
    expected_account_id = get_stripe_account_id()
    if not expected_account_id or not hasattr(stripe, "Account"):
        return
    account_obj = stripe.Account.retrieve()
    actual_account_id = normalize_stripe_id(account_obj)
    if actual_account_id and actual_account_id != expected_account_id:
        raise ValueError("Stripe account does not match the configured Home Energy Watch account.")


def extract_coupon_id_from_promotion_code(promotion_code_obj: object) -> str:
    promotion = extract_mapping_value(promotion_code_obj, "promotion")
    coupon_id = normalize_stripe_id(extract_mapping_value(promotion, "coupon"))
    if coupon_id:
        return coupon_id
    return normalize_stripe_id(extract_mapping_value(promotion_code_obj, "coupon"))


def find_existing_owner_free_play_promotion_code(code: str) -> dict[str, object] | None:
    configure_stripe()
    verify_configured_stripe_account()
    promotion_code = clean_promotion_code(code)
    result = stripe.PromotionCode.list(code=promotion_code, active=True, limit=10)
    candidates = extract_mapping_value(result, "data")
    if not isinstance(candidates, list):
        return None
    for candidate in candidates:
        coupon_id = extract_coupon_id_from_promotion_code(candidate)
        if not coupon_id or not hasattr(stripe, "Coupon"):
            continue
        coupon = stripe.Coupon.retrieve(coupon_id)
        percent_off = normalize_stripe_amount(extract_mapping_value(coupon, "percent_off"))
        duration = str(extract_mapping_value(coupon, "duration") or "")
        if percent_off != 100 or duration != "once":
            continue
        summary = candidate if isinstance(candidate, dict) else dict(candidate)
        summary["_coupon_summary"] = coupon
        return summary
    return None


def summarize_promotion_code(promotion_code_obj: object) -> dict[str, object]:
    summary = promotion_code_obj if isinstance(promotion_code_obj, dict) else dict(promotion_code_obj)
    coupon_id = extract_coupon_id_from_promotion_code(summary)
    coupon = extract_mapping_value(summary, "_coupon_summary") or {}
    if not coupon and coupon_id and hasattr(stripe, "Coupon"):
        coupon = stripe.Coupon.retrieve(coupon_id)
    expires_at = extract_mapping_value(summary, "expires_at")
    expiration = ""
    if expires_at not in {None, ""}:
        try:
            expiration = datetime.fromtimestamp(int(expires_at), tz=timezone.utc).isoformat().replace("+00:00", "Z")
        except (TypeError, ValueError, OSError):
            expiration = ""
    return {
        "promotion_code": str(extract_mapping_value(summary, "code") or ""),
        "promotion_code_id": normalize_stripe_id(summary),
        "active": bool(extract_mapping_value(summary, "active")),
        "mode": "live" if bool(extract_mapping_value(summary, "livemode")) else "test",
        "discount_percentage": normalize_stripe_amount(extract_mapping_value(coupon, "percent_off")),
        "redemption_limit": normalize_stripe_amount(extract_mapping_value(summary, "max_redemptions")),
        "redemptions_used": normalize_stripe_amount(extract_mapping_value(summary, "times_redeemed")) or 0,
        "expiration": expiration,
    }


def ensure_owner_free_play_promotion_code(
    code: str = DEFAULT_OWNER_FREE_PLAY_PROMOTION_CODE,
    *,
    max_redemptions: int = DEFAULT_OWNER_FREE_PLAY_MAX_REDEMPTIONS,
    valid_days: int = DEFAULT_OWNER_FREE_PLAY_VALID_DAYS,
) -> dict[str, object]:
    promotion_code = clean_promotion_code(code)
    if max_redemptions < 1:
        raise ValueError("Promotion max redemptions must be at least 1.")
    if valid_days < 1:
        raise ValueError("Promotion validity must be at least 1 day.")
    existing = find_existing_owner_free_play_promotion_code(promotion_code)
    if existing is not None:
        return summarize_promotion_code(existing)

    configure_stripe()
    verify_configured_stripe_account()
    environment = runtime_environment()
    expires_at = int((datetime.now(timezone.utc) + timedelta(days=valid_days)).timestamp())
    metadata = {
        "project": OWNER_FREE_PLAY_PROJECT,
        "purpose": OWNER_FREE_PLAY_PURPOSE,
        "environment": environment,
    }
    coupon = stripe.Coupon.create(
        percent_off=100,
        duration="once",
        name=OWNER_FREE_PLAY_COUPON_NAME,
        metadata=metadata,
        idempotency_key=f"{OWNER_FREE_PLAY_PROJECT}:free-play-coupon:{environment}:v1",
    )
    promotion = stripe.PromotionCode.create(
        promotion={
            "type": "coupon",
            "coupon": normalize_stripe_id(coupon),
        },
        code=promotion_code,
        max_redemptions=max_redemptions,
        expires_at=expires_at,
        metadata=metadata,
        idempotency_key=f"{OWNER_FREE_PLAY_PROJECT}:free-play-promotion:{environment}:{promotion_code}:v1",
    )
    return summarize_promotion_code(promotion)


def serialize_account_row(row: sqlite3.Row | tuple | None) -> dict[str, object] | None:
    if row is None:
        return None
    mapping = dict(row)
    return {
        "id": int(mapping["id"]),
        "account_number": mapping["account_number"],
        "display_name": mapping["display_name"],
        "energy_company": mapping.get("energy_company") or "",
        "baseline_date": mapping["baseline_date"],
        "meter_value": mapping.get("meter_value") or "",
        "address": mapping.get("address") or "",
        "disabled_at": mapping.get("disabled_at") or "",
    }


ACCOUNT_FIELD_UNSET = object()


class NoAccountChosen(ValueError):
    """Work was asked for without saying which electric account it is for."""


class AccountNotOnFile(NoAccountChosen):
    """An account number was given, but no account with that number has been saved."""


def set_account_disabled(account_number: str | None, disabled: bool) -> dict[str, object]:
    """Disabled accounts stay on file but customers cannot open them and they stop syncing."""
    normalized = normalize_account_number(account_number)
    with get_db_connection() as conn:
        changed = conn.execute(
            "UPDATE accounts SET disabled_at = ?, updated_at = ? WHERE account_number = ?",
            (timestamp_now() if disabled else None, timestamp_now(), normalized),
        ).rowcount
        conn.commit()
    if not changed:
        raise ValueError("That account was not found.")
    return find_account(normalized) or {}


def account_is_disabled(account_number: str | None) -> bool:
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT disabled_at FROM accounts WHERE account_number = ?",
            (normalize_account_number(account_number),),
        ).fetchone()
    return bool(row and row["disabled_at"])


def get_or_create_account(
    conn: sqlite3.Connection,
    account_number: str | None,
    display_name: str | None = None,
    energy_company: str | None = None,
    baseline_date: str | None = None,
    meter_value: str | None | object = ACCOUNT_FIELD_UNSET,
) -> dict[str, object]:
    normalized_number = normalize_account_number(account_number)
    if not normalized_number:
        # Nothing is filed under a made-up account. The caller has to say which account it means.
        raise NoAccountChosen("Choose an electric account first.")
    normalized_date = normalize_optional_date(baseline_date) if baseline_date is not None else None
    normalized_energy_company = clean_energy_company(energy_company)
    meter_value_supplied = meter_value is not ACCOUNT_FIELD_UNSET
    normalized_meter_value = clean_meter_value(meter_value) if meter_value_supplied else None
    existing = conn.execute(
        """
        SELECT id, account_number, display_name, energy_company, baseline_date, meter_value, disabled_at
        FROM accounts
        WHERE account_number = ?
        """,
        (normalized_number,),
    ).fetchone()
    if existing is not None:
        current = dict(existing)
        updates: list[str] = []
        values: list[object] = []
        normalized_name = clean_form_text(display_name, "home name", max_length=120) or ""
        if normalized_name and normalized_name != current["display_name"]:
            updates.append("display_name = ?")
            values.append(normalized_name)
        if energy_company is not None and normalized_energy_company != (current.get("energy_company") or ""):
            updates.append("energy_company = ?")
            values.append(normalized_energy_company)
        if baseline_date is not None and normalized_date != current["baseline_date"]:
            updates.append("baseline_date = ?")
            values.append(normalized_date)
        if meter_value_supplied and normalized_meter_value != (current.get("meter_value") or None):
            updates.append("meter_value = ?")
            values.append(normalized_meter_value)
        if updates:
            updates.append("updated_at = ?")
            values.append(timestamp_now())
            values.append(normalized_number)
            conn.execute(
                f"UPDATE accounts SET {', '.join(updates)} WHERE account_number = ?",
                values,
            )
            existing = conn.execute(
                """
                SELECT id, account_number, display_name, energy_company, baseline_date, meter_value, disabled_at
                FROM accounts
                WHERE account_number = ?
                """,
                (normalized_number,),
            ).fetchone()
        return serialize_account_row(existing) or {}

    timestamp = timestamp_now()
    account_label = clean_form_text(display_name, "home name", max_length=120) or normalized_energy_company or normalized_number
    conn.execute(
        """
        INSERT INTO accounts (account_number, display_name, energy_company, baseline_date, meter_value, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            normalized_number,
            account_label,
            normalized_energy_company,
            normalized_date,
            normalized_meter_value,
            timestamp,
            timestamp,
        ),
    )
    created = conn.execute(
        """
        SELECT id, account_number, display_name, energy_company, baseline_date, meter_value, disabled_at
        FROM accounts
        WHERE account_number = ?
        """,
        (normalized_number,),
    ).fetchone()
    return serialize_account_row(created) or {}


def rename_account_number(
    conn: sqlite3.Connection,
    current_account_number: str | None,
    replacement_account_number: str | None,
) -> dict[str, object]:
    current_normalized = clean_account_number(current_account_number)
    replacement_normalized = clean_account_number(replacement_account_number)
    current = conn.execute(
        """
        SELECT id, account_number, display_name, energy_company, baseline_date, meter_value, disabled_at
        FROM accounts
        WHERE account_number = ?
        """,
        (current_normalized,),
    ).fetchone()
    if current is None:
        raise ValueError("That account was not found.")
    if replacement_normalized == current_normalized:
        return serialize_account_row(current) or {}
    conflict = conn.execute(
        "SELECT id FROM accounts WHERE account_number = ? AND id <> ?",
        (replacement_normalized, int(current["id"])),
    ).fetchone()
    if conflict is not None:
        raise ValueError("That account number is already in use.")
    conn.execute(
        "UPDATE accounts SET account_number = ?, updated_at = ? WHERE id = ?",
        (replacement_normalized, timestamp_now(), int(current["id"])),
    )
    updated = conn.execute(
        """
        SELECT id, account_number, display_name, energy_company, baseline_date, meter_value, disabled_at
        FROM accounts
        WHERE id = ?
        """,
        (int(current["id"]),),
    ).fetchone()
    return serialize_account_row(updated) or {}


def list_accounts() -> list[dict[str, object]]:
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT accounts.id, accounts.account_number, accounts.display_name, accounts.energy_company, accounts.baseline_date, accounts.meter_value, accounts.disabled_at,
                   household_profiles.address
            FROM accounts
            LEFT JOIN household_profiles ON household_profiles.account_id = accounts.id
            ORDER BY display_name, account_number
            """
        ).fetchall()
    accounts: list[dict[str, object]] = []
    for row in rows:
        serialized = serialize_account_row(row)
        if serialized is not None:
            accounts.append(serialized)
    return accounts


def clean_search_text(value: str | None) -> str:
    return (value or "").strip()


def list_account_page(search: str | None = None, page: int = 1, per_page: int = 10) -> dict[str, object]:
    normalized_search = clean_search_text(search)
    safe_page = max(1, int(page or 1))
    safe_per_page = min(20, max(10, int(per_page or 10)))
    where_clause = ""
    params: list[object] = []
    if normalized_search:
        like_value = f"%{normalized_search.lower()}%"
        where_clause = """
            WHERE LOWER(accounts.display_name) LIKE ?
               OR LOWER(accounts.account_number) LIKE ?
               OR LOWER(COALESCE(accounts.energy_company, '')) LIKE ?
               OR LOWER(COALESCE(household_profiles.address, '')) LIKE ?
        """
        params.extend([like_value, like_value, like_value, like_value])

    with get_db_connection() as conn:
        total_row = conn.execute(
            f"""
            SELECT COUNT(*) AS count
            FROM accounts
            LEFT JOIN household_profiles ON household_profiles.account_id = accounts.id
            {where_clause}
            """,
            tuple(params),
        ).fetchone()
        total = 0 if total_row is None else int(total_row["count"])
        total_pages = max(1, (total + safe_per_page - 1) // safe_per_page)
        safe_page = min(safe_page, total_pages)
        offset = (safe_page - 1) * safe_per_page
        rows = conn.execute(
            f"""
            SELECT accounts.id, accounts.account_number, accounts.display_name, accounts.energy_company, accounts.baseline_date, accounts.meter_value, accounts.disabled_at,
                   household_profiles.address
            FROM accounts
            LEFT JOIN household_profiles ON household_profiles.account_id = accounts.id
            {where_clause}
            ORDER BY accounts.display_name, accounts.account_number
            LIMIT ? OFFSET ?
            """,
            tuple([*params, safe_per_page, offset]),
        ).fetchall()

    accounts: list[dict[str, object]] = []
    for row in rows:
        serialized = serialize_account_row(row)
        if serialized is not None:
            accounts.append(serialized)
    return {
        "accounts": accounts,
        "search": normalized_search,
        "page": safe_page,
        "per_page": safe_per_page,
        "total": total,
        "total_pages": total_pages,
        "has_previous": safe_page > 1,
        "has_next": safe_page < total_pages,
        "previous_page": safe_page - 1 if safe_page > 1 else None,
        "next_page": safe_page + 1 if safe_page < total_pages else None,
    }


def find_account(account_number: str | None) -> dict[str, object] | None:
    normalized = normalize_account_number(account_number)
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT accounts.id, accounts.account_number, accounts.display_name, accounts.energy_company, accounts.baseline_date, accounts.meter_value, accounts.disabled_at,
                   household_profiles.address
            FROM accounts
            LEFT JOIN household_profiles ON household_profiles.account_id = accounts.id
            WHERE accounts.account_number = ?
            """,
            (normalized,),
        ).fetchone()
    return serialize_account_row(row)


def list_customer_account_page(
    email: str,
    search: str | None = None,
    page: int = 1,
    per_page: int = 10,
) -> dict[str, object]:
    normalized_email = clean_email(email)
    normalized_search = clean_search_text(search)
    safe_page = max(1, int(page or 1))
    safe_per_page = min(20, max(10, int(per_page or 10)))
    search_clause = ""
    params: list[object] = [normalized_email]
    if normalized_search:
        like_value = f"%{normalized_search.lower()}%"
        search_clause = """
            AND (
                LOWER(accounts.display_name) LIKE ?
                OR LOWER(accounts.account_number) LIKE ?
                OR LOWER(COALESCE(accounts.energy_company, '')) LIKE ?
                OR LOWER(COALESCE(household_profiles.address, '')) LIKE ?
            )
        """
        params.extend([like_value, like_value, like_value, like_value])

    with get_db_connection() as conn:
        total_row = conn.execute(
            f"""
            SELECT COUNT(*) AS count
            FROM account_access_emails
            JOIN accounts ON accounts.id = account_access_emails.account_id
            LEFT JOIN household_profiles ON household_profiles.account_id = accounts.id
            WHERE accounts.disabled_at IS NULL AND account_access_emails.email = ?
            {search_clause}
            """,
            tuple(params),
        ).fetchone()
        total = 0 if total_row is None else int(total_row["count"])
        total_pages = max(1, (total + safe_per_page - 1) // safe_per_page)
        safe_page = min(safe_page, total_pages)
        offset = (safe_page - 1) * safe_per_page
        rows = conn.execute(
            f"""
            SELECT accounts.id, accounts.account_number, accounts.display_name, accounts.energy_company, accounts.baseline_date, accounts.meter_value, accounts.disabled_at,
                   household_profiles.address
            FROM account_access_emails
            JOIN accounts ON accounts.id = account_access_emails.account_id
            LEFT JOIN household_profiles ON household_profiles.account_id = accounts.id
            WHERE accounts.disabled_at IS NULL AND account_access_emails.email = ?
            {search_clause}
            ORDER BY accounts.display_name, accounts.account_number
            LIMIT ? OFFSET ?
            """,
            tuple([*params, safe_per_page, offset]),
        ).fetchall()

    accounts: list[dict[str, object]] = []
    for row in rows:
        serialized = serialize_account_row(row)
        if serialized is not None:
            accounts.append(serialized)
    return {
        "accounts": accounts,
        "search": normalized_search,
        "page": safe_page,
        "per_page": safe_per_page,
        "total": total,
        "total_pages": total_pages,
        "has_previous": safe_page > 1,
        "has_next": safe_page < total_pages,
        "previous_page": safe_page - 1 if safe_page > 1 else None,
        "next_page": safe_page + 1 if safe_page < total_pages else None,
    }


def customer_has_disabled_account(email: str) -> bool:
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM account_access_emails
            JOIN accounts ON accounts.id = account_access_emails.account_id
            WHERE account_access_emails.email = ? AND accounts.disabled_at IS NOT NULL
            """,
            (clean_email(email),),
        ).fetchone()
    return row is not None


def customer_has_account_access(email: str, account_number: str | None) -> bool:
    return get_customer_account_access(email, account_number) is not None


def get_customer_account_access(email: str, account_number: str | None) -> dict[str, object] | None:
    normalized_email = clean_email(email)
    normalized_account = normalize_account_number(account_number)
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT account_access_emails.id, account_access_emails.access_level
            FROM account_access_emails
            JOIN accounts ON accounts.id = account_access_emails.account_id
            WHERE account_access_emails.email = ? AND accounts.account_number = ?
              AND accounts.disabled_at IS NULL
            """,
            (normalized_email, normalized_account),
        ).fetchone()
    if row is None:
        return None
    return {"id": int(row["id"]), "access_level": str(row["access_level"])}


def remember_customer_account(email: str, account_number: str) -> None:
    """Keep the account a customer last opened, so their next sign-in starts there."""
    normalized_email = clean_email(email)
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT accounts.id AS account_id, customer_users.last_account_id
            FROM customer_users
            JOIN account_access_emails ON account_access_emails.email = customer_users.email
            JOIN accounts ON accounts.id = account_access_emails.account_id
            WHERE customer_users.email = ? AND accounts.account_number = ? AND accounts.disabled_at IS NULL
            """,
            (normalized_email, normalize_account_number(account_number)),
        ).fetchone()
        if row is None or row["last_account_id"] == row["account_id"]:
            return
        conn.execute(
            "UPDATE customer_users SET last_account_id = ? WHERE email = ?",
            (row["account_id"], normalized_email),
        )
        conn.commit()


def remembered_customer_account_number(email: str) -> str | None:
    """The last account this customer opened, if they can still open it."""
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT accounts.account_number
            FROM customer_users
            JOIN accounts ON accounts.id = customer_users.last_account_id
            JOIN account_access_emails
              ON account_access_emails.account_id = accounts.id AND account_access_emails.email = customer_users.email
            WHERE customer_users.email = ? AND accounts.disabled_at IS NULL
            """,
            (clean_email(email),),
        ).fetchone()
    return None if row is None else str(row["account_number"])


def best_customer_account_number(email: str) -> str | None:
    """Without a remembered choice, open an account that has readings before one that has none."""
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT accounts.account_number,
                   (SELECT COUNT(*) FROM interval_readings WHERE interval_readings.account_id = accounts.id) AS reading_count
            FROM account_access_emails
            JOIN accounts ON accounts.id = account_access_emails.account_id
            WHERE account_access_emails.email = ? AND accounts.disabled_at IS NULL
            ORDER BY
                CASE WHEN (SELECT COUNT(*) FROM interval_readings WHERE interval_readings.account_id = accounts.id) > 0 THEN 0 ELSE 1 END,
                accounts.display_name, accounts.account_number
            LIMIT 1
            """,
            (clean_email(email),),
        ).fetchone()
    return None if row is None else str(row["account_number"])


def choose_customer_account_number(email: str, requested_account_number: str | None = None) -> str | None:
    if requested_account_number and customer_has_account_access(email, requested_account_number):
        normalized = normalize_account_number(requested_account_number)
        remember_customer_account(email, normalized)
        return normalized
    return remembered_customer_account_number(email) or best_customer_account_number(email)


def load_account(account_number: str | None = None) -> dict[str, object]:
    """The account with this number, started if it is new. Use open_account to only look."""
    normalized = normalize_account_number(account_number)
    with get_db_connection() as conn:
        account = get_or_create_account(conn, normalized)
        conn.commit()
    return account


def open_account(account_number: str | None) -> dict[str, object]:
    """The saved account with this number. Looking at a page never starts an account."""
    normalized = normalize_account_number(account_number)
    if not normalized:
        raise NoAccountChosen("Choose an electric account first.")
    account = find_account(normalized)
    if account is None:
        raise AccountNotOnFile("No electric account with that number is on file.")
    return account


def save_account_profile(
    account_number: str | None,
    display_name: str | None = None,
    energy_company: str | None = None,
    baseline_date: str | None = None,
    meter_value: str | None | object = ACCOUNT_FIELD_UNSET,
    current_account_number: str | None = None,
) -> dict[str, object]:
    normalized_baseline_date = clean_baseline_date(baseline_date) if baseline_date is not None else None
    with get_db_connection() as conn:
        if current_account_number is not None and normalize_account_number(current_account_number) != normalize_account_number(account_number):
            rename_account_number(conn, current_account_number, account_number)
        account = get_or_create_account(
            conn,
            account_number,
            display_name=display_name,
            energy_company=energy_company,
            baseline_date=normalized_baseline_date,
            meter_value=meter_value,
        )
        conn.commit()
    return account


def serialize_account_access_row(row: sqlite3.Row | None) -> dict[str, object] | None:
    if row is None:
        return None
    mapping = dict(row)
    return {
        "id": int(mapping["id"]),
        "email": mapping["email"],
        "full_name": mapping.get("full_name") or "",
        "access_level": mapping.get("access_level") or "Viewer",
    }


def serialize_account_note_row(row: sqlite3.Row | None) -> dict[str, object] | None:
    if row is None:
        return None
    mapping = dict(row)
    return {
        "id": int(mapping["id"]),
        "account_id": int(mapping["account_id"]),
        "note_date": mapping["note_date"],
        "note_end_date": mapping.get("note_end_date"),
        "body": mapping["body"],
        "author_kind": mapping["author_kind"],
        "author_label": mapping.get("author_label") or "Homeowner",
        "customer_user_id": mapping.get("customer_user_id"),
        "staff_user_id": mapping.get("staff_user_id"),
        "created_at": mapping.get("created_at"),
        "updated_at": mapping.get("updated_at"),
        "can_delete": bool(mapping.get("can_delete")),
    }


def list_account_access_emails(account_number: str | None) -> list[dict[str, object]]:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        rows = conn.execute(
            """
            SELECT id, email, full_name, access_level
            FROM account_access_emails
            WHERE account_id = ?
            ORDER BY email
            """,
            (account["id"],),
        ).fetchall()
    access: list[dict[str, object]] = []
    for row in rows:
        serialized = serialize_account_access_row(row)
        if serialized is not None:
            access.append(serialized)
    return access


def add_account_access_email(
    account_number: str | None,
    email: str,
    full_name: str | None = None,
    access_level: str = "Viewer",
) -> dict[str, object]:
    normalized_email = clean_email(email)
    normalized_name = clean_form_text(full_name, "name", max_length=120)
    normalized_access = clean_optional_text(access_level) or "Viewer"
    if normalized_access not in CUSTOMER_ACCESS_LEVELS:
        raise ValueError("Choose a valid account access level.")
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        conn.execute(
            """
            INSERT INTO account_access_emails (
                account_id, email, full_name, access_level, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, email) DO UPDATE SET
                full_name = excluded.full_name,
                access_level = excluded.access_level,
                updated_at = excluded.updated_at
            """,
            (
                account["id"],
                normalized_email,
                normalized_name,
                normalized_access,
                timestamp,
                timestamp,
            ),
        )
        conn.commit()
    return next(item for item in list_account_access_emails(account_number) if item["email"] == normalized_email)


def list_account_notes(
    account_number: str | None,
    actor: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        rows = conn.execute(
            """
            SELECT id, account_id, note_date, note_end_date, body, author_kind, author_label,
                   customer_user_id, staff_user_id, created_at, updated_at
            FROM account_notes
            WHERE account_id = ?
            ORDER BY note_date DESC, created_at DESC, id DESC
            """,
            (account["id"],),
        ).fetchall()

    notes: list[dict[str, object]] = []
    customer_user_id = None
    if actor is not None and actor.get("kind") == "customer":
        customer_user_id = int(actor["user"]["id"])
    for row in rows:
        serialized = serialize_account_note_row(row)
        if serialized is None:
            continue
        serialized["can_delete"] = (
            customer_user_id is not None
            and serialized["author_kind"] == "customer"
            and serialized["customer_user_id"] is not None
            and int(serialized["customer_user_id"]) == customer_user_id
        )
        notes.append(serialized)
    return notes


def add_customer_account_note(
    account_number: str | None,
    customer_user: dict[str, object],
    note_date: str | None,
    body: str | None,
    note_end_date: str | None = None,
) -> dict[str, object]:
    return customer_notes.save(sys.modules[__name__], account_number,
                               {"kind": "customer", "user": customer_user}, note_date, note_end_date, body)


def delete_customer_account_note(account_number, note_id, customer_user):
    return customer_notes.delete(sys.modules[__name__], account_number,
                                 {"kind": "customer", "user": customer_user}, note_id)


def delete_account_access_email(account_number: str | None, access_id: int) -> dict[str, object]:
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        access_row = conn.execute(
            """
            SELECT account_access_emails.email, customer_users.id AS customer_user_id
            FROM account_access_emails
            LEFT JOIN customer_users ON customer_users.email = account_access_emails.email
            WHERE account_access_emails.account_id = ? AND account_access_emails.id = ?
            """,
            (account["id"], int(access_id)),
        ).fetchone()
        if access_row is None:
            raise ValueError("That account access record could not be found.")
        customer_user_id = access_row["customer_user_id"]
        revoked_ids: list[int] = []
        if customer_user_id is not None:
            active_rows = conn.execute(
                """
                SELECT id
                FROM account_data_authorizations
                WHERE account_id = ? AND customer_user_id = ? AND status = 'active'
                """,
                (account["id"], int(customer_user_id)),
            ).fetchall()
            revoked_ids = [int(row["id"]) for row in active_rows]
            if revoked_ids:
                conn.execute(
                    """
                    UPDATE account_data_authorizations
                    SET status = 'revoked_access_removed', revoked_at = ?, updated_at = ?
                    WHERE account_id = ? AND customer_user_id = ? AND status = 'active'
                    """,
                    (timestamp, timestamp, account["id"], int(customer_user_id)),
                )
        conn.execute(
            "DELETE FROM account_access_emails WHERE account_id = ? AND id = ?",
            (account["id"], int(access_id)),
        )
        credentials_cleared = clear_utility_access_if_unauthorized(
            conn,
            account_id=int(account["id"]),
            timestamp=timestamp,
            reason="The authorizing customer's account access was removed.",
        )
    return {
        "email": str(access_row["email"]),
        "authorization_ids": revoked_ids,
        "credentials_cleared": credentials_cleared,
    }


def record_customer_policy_acceptance(
    conn: DatabaseConnection,
    customer_user_id: int,
    *,
    accepted_at: str,
    remote_hash: str | None,
    user_agent_hash: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO customer_policy_acceptances (
            customer_user_id, terms_version, privacy_version, accepted_at,
            remote_hash, user_agent_hash
        )
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(customer_user_id, terms_version, privacy_version) DO UPDATE SET
            accepted_at = excluded.accepted_at,
            remote_hash = excluded.remote_hash,
            user_agent_hash = excluded.user_agent_hash
        """,
        (
            int(customer_user_id),
            CURRENT_TERMS_VERSION,
            CURRENT_PRIVACY_VERSION,
            accepted_at,
            remote_hash,
            user_agent_hash,
        ),
    )


def create_account_data_authorization(
    conn: DatabaseConnection,
    *,
    account_id: int,
    customer_user_id: int,
    granted_at: str,
    remote_hash: str | None,
    user_agent_hash: str | None,
) -> None:
    conn.execute(
        """
        UPDATE account_data_authorizations
        SET status = 'superseded', revoked_at = ?, updated_at = ?
        WHERE account_id = ? AND customer_user_id = ? AND status = 'active'
        """,
        (granted_at, granted_at, int(account_id), int(customer_user_id)),
    )
    conn.execute(
        """
        INSERT INTO account_data_authorizations (
            account_id, customer_user_id, authorization_version, authorization_scope,
            status, granted_at, revoked_at, remote_hash, user_agent_hash, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, 'active', ?, NULL, ?, ?, ?, ?)
        """,
        (
            int(account_id),
            int(customer_user_id),
            CURRENT_UTILITY_AUTHORIZATION_VERSION,
            UTILITY_AUTHORIZATION_SCOPE,
            granted_at,
            remote_hash,
            user_agent_hash,
            granted_at,
            granted_at,
        ),
    )


def serialize_account_data_authorization(row) -> dict[str, object] | None:
    if row is None:
        return None
    mapping = dict(row)
    return {
        "id": int(mapping["id"]),
        "customer_user_id": int(mapping["customer_user_id"]),
        "customer_email": mapping.get("customer_email") or "",
        "customer_name": mapping.get("customer_name") or "",
        "authorization_version": mapping["authorization_version"],
        "authorization_scope": mapping["authorization_scope"],
        "status": mapping["status"],
        "active": mapping["status"] == "active",
        "granted_at": mapping["granted_at"],
        "revoked_at": mapping.get("revoked_at"),
    }


def list_account_data_authorizations(account_number: str | None) -> list[dict[str, object]]:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        rows = conn.execute(
            """
            SELECT account_data_authorizations.id,
                   account_data_authorizations.customer_user_id,
                   customer_users.email AS customer_email,
                   customer_users.full_name AS customer_name,
                   account_data_authorizations.authorization_version,
                   account_data_authorizations.authorization_scope,
                   account_data_authorizations.status,
                   account_data_authorizations.granted_at,
                   account_data_authorizations.revoked_at
            FROM account_data_authorizations
            JOIN customer_users ON customer_users.id = account_data_authorizations.customer_user_id
            WHERE account_data_authorizations.account_id = ?
            ORDER BY account_data_authorizations.updated_at DESC, account_data_authorizations.id DESC
            """,
            (account["id"],),
        ).fetchall()
    return [
        authorization
        for row in rows
        if (authorization := serialize_account_data_authorization(row)) is not None
    ]


def account_has_active_data_authorization(account_number: str | None) -> bool:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        row = conn.execute(
            """
            SELECT id
            FROM account_data_authorizations
            WHERE account_id = ? AND status = 'active'
            LIMIT 1
            """,
            (account["id"],),
        ).fetchone()
    return row is not None


def get_customer_account_data_authorization(
    account_number: str | None,
    customer_user_id: int,
) -> dict[str, object] | None:
    return next(
        (
            authorization
            for authorization in list_account_data_authorizations(account_number)
            if int(authorization["customer_user_id"]) == int(customer_user_id)
        ),
        None,
    )


def customer_can_manage_own_history_without_data_permission(
    account_number: str | None,
    customer_user: dict[str, object] | None,
) -> bool:
    if customer_user is None:
        return False
    access = get_customer_account_access(str(customer_user["email"]), account_number)
    return bool(access and access.get("access_level") == "Manager")


def ensure_customer_manages_account(
    conn: DatabaseConnection,
    *,
    account_id: int,
    customer_user_id: int,
) -> None:
    row = conn.execute(
        """
        SELECT account_access_emails.id
        FROM account_access_emails
        JOIN customer_users ON customer_users.email = account_access_emails.email
        WHERE account_access_emails.account_id = ?
          AND customer_users.id = ?
          AND account_access_emails.access_level = 'Manager'
        """,
        (int(account_id), int(customer_user_id)),
    ).fetchone()
    if row is None:
        raise ValueError("Manager access is required to change data permission for this account.")


def clear_utility_access_if_unauthorized(
    conn: DatabaseConnection,
    *,
    account_id: int,
    timestamp: str,
    reason: str,
) -> bool:
    remaining = conn.execute(
        """
        SELECT COUNT(*) AS count
        FROM account_data_authorizations
        WHERE account_id = ? AND status = 'active'
        """,
        (int(account_id),),
    ).fetchone()
    if int(remaining["count"] if remaining is not None else 0) > 0:
        return False
    conn.execute("DELETE FROM xcel_oauth_states WHERE account_number = (SELECT account_number FROM accounts WHERE id = ?)", (int(account_id),))
    conn.execute("DELETE FROM coned_oru_oauth_states WHERE account_number = (SELECT account_number FROM accounts WHERE id = ?)", (int(account_id),))
    cursor = conn.execute(
        """
        UPDATE utility_connections
        SET access_identifier = NULL, secret_hash = NULL, secret_token = NULL,
            secret_last4 = NULL, status = 'Authorization withdrawn',
            last_sync_status = 'authorization_revoked',
            last_sync_error = ?, updated_at = ?
        WHERE account_id = ?
        """,
        (reason, timestamp, int(account_id)),
    )
    return int(cursor.rowcount or 0) > 0


def grant_account_data_authorization(
    account_number: str | None,
    customer_user_id: int,
    *,
    remote_hash: str | None = None,
    user_agent_hash: str | None = None,
) -> dict[str, object]:
    granted_at = timestamp_now()
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        ensure_customer_manages_account(
            conn,
            account_id=int(account["id"]),
            customer_user_id=int(customer_user_id),
        )
        create_account_data_authorization(
            conn,
            account_id=int(account["id"]),
            customer_user_id=int(customer_user_id),
            granted_at=granted_at,
            remote_hash=remote_hash,
            user_agent_hash=user_agent_hash,
        )
    authorization = get_customer_account_data_authorization(account_number, customer_user_id)
    if authorization is None:
        raise RuntimeError("The data permission could not be saved.")
    return authorization


def revoke_account_data_authorization(
    account_number: str | None,
    customer_user_id: int,
) -> dict[str, object]:
    revoked_at = timestamp_now()
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        ensure_customer_manages_account(
            conn,
            account_id=int(account["id"]),
            customer_user_id=int(customer_user_id),
        )
        active = conn.execute(
            """
            SELECT id
            FROM account_data_authorizations
            WHERE account_id = ? AND customer_user_id = ? AND status = 'active'
            """,
            (account["id"], int(customer_user_id)),
        ).fetchall()
        if not active:
            raise ValueError("Data permission is already withdrawn for this account.")
        conn.execute(
            """
            UPDATE account_data_authorizations
            SET status = 'revoked', revoked_at = ?, updated_at = ?
            WHERE account_id = ? AND customer_user_id = ? AND status = 'active'
            """,
            (revoked_at, revoked_at, account["id"], int(customer_user_id)),
        )
        clear_utility_access_if_unauthorized(
            conn,
            account_id=int(account["id"]),
            timestamp=revoked_at,
            reason="Customer authorization was withdrawn.",
        )
    authorization = get_customer_account_data_authorization(account_number, customer_user_id)
    if authorization is None:
        raise RuntimeError("The data permission could not be updated.")
    return authorization


DATA_REQUEST_STATUS_LABELS = {
    "pending": "Waiting for review",
    "approved": "Approved, awaiting deletion",
    "denied": "Not approved",
    "canceled": "Canceled",
    "completed": "Completed",
    "cleanup_required": "Completed with file cleanup required",
    "superseded_deletion": "Closed by account deletion",
}


def serialize_account_data_request(row) -> dict[str, object] | None:
    if row is None:
        return None
    mapping = dict(row)
    status = str(mapping["status"])
    return {
        "id": int(mapping["id"]),
        "account_id": int(mapping["account_id"]),
        "account_number": mapping.get("account_number") or "",
        "account_name": mapping.get("account_name") or "Deleted account",
        "customer_user_id": int(mapping["customer_user_id"]),
        "customer_email": mapping.get("customer_email") or "",
        "customer_name": mapping.get("customer_name") or "",
        "request_type": mapping["request_type"],
        "status": status,
        "status_label": DATA_REQUEST_STATUS_LABELS.get(status, status.replace("_", " ").title()),
        "requested_at": mapping["requested_at"],
        "canceled_at": mapping.get("canceled_at"),
        "reviewed_at": mapping.get("reviewed_at"),
        "reviewed_by_name": mapping.get("reviewed_by_name") or "",
        "review_note": mapping.get("review_note") or "",
        "completed_at": mapping.get("completed_at"),
        "completed_by_name": mapping.get("completed_by_name") or "",
        "policy_version": mapping.get("policy_version") or "",
        "completion_note": mapping.get("completion_note") or "",
        "legal_hold_active": mapping.get("legal_hold_id") is not None,
        "legal_hold_id": int(mapping["legal_hold_id"]) if mapping.get("legal_hold_id") is not None else None,
        "legal_hold_reason": mapping.get("legal_hold_reason") or "",
        "can_cancel": status in {"pending", "approved"},
        "can_review": status == "pending",
        "can_execute": status == "approved" and mapping.get("legal_hold_id") is None,
    }


DATA_REQUEST_SELECT = """
    SELECT account_data_requests.*,
           accounts.account_number,
           accounts.display_name AS account_name,
           customer_users.email AS customer_email,
           customer_users.full_name AS customer_name,
           reviewer.full_name AS reviewed_by_name,
           completer.full_name AS completed_by_name,
           active_hold.id AS legal_hold_id,
           active_hold.reason AS legal_hold_reason
    FROM account_data_requests
    JOIN accounts ON accounts.id = account_data_requests.account_id
    JOIN customer_users ON customer_users.id = account_data_requests.customer_user_id
    LEFT JOIN staff_users AS reviewer ON reviewer.id = account_data_requests.reviewed_by_staff_id
    LEFT JOIN staff_users AS completer ON completer.id = account_data_requests.completed_by_staff_id
    LEFT JOIN account_legal_holds AS active_hold
      ON active_hold.account_id = account_data_requests.account_id
     AND active_hold.status = 'active'
"""


def get_account_data_request(request_id: int) -> dict[str, object] | None:
    with get_db_connection() as conn:
        row = conn.execute(
            f"{DATA_REQUEST_SELECT} WHERE account_data_requests.id = ?",
            (int(request_id),),
        ).fetchone()
    return serialize_account_data_request(row)


def list_customer_data_requests(customer_user_id: int) -> list[dict[str, object]]:
    with get_db_connection() as conn:
        rows = conn.execute(
            f"""
            {DATA_REQUEST_SELECT}
            WHERE account_data_requests.customer_user_id = ?
            ORDER BY account_data_requests.id DESC
            """,
            (int(customer_user_id),),
        ).fetchall()
    return [item for row in rows if (item := serialize_account_data_request(row)) is not None]


def list_account_data_requests(status: str | None = None) -> list[dict[str, object]]:
    normalized_status = (status or "").strip().lower()
    params: tuple[object, ...] = ()
    where_clause = ""
    if normalized_status:
        if normalized_status not in DATA_REQUEST_STATUS_LABELS:
            raise ValueError("Choose a valid data-request status.")
        where_clause = "WHERE account_data_requests.status = ?"
        params = (normalized_status,)
    with get_db_connection() as conn:
        rows = conn.execute(
            f"""
            {DATA_REQUEST_SELECT}
            {where_clause}
            ORDER BY
                CASE account_data_requests.status
                    WHEN 'pending' THEN 0
                    WHEN 'approved' THEN 1
                    WHEN 'cleanup_required' THEN 2
                    ELSE 3
                END,
                account_data_requests.id DESC
            """,
            params,
        ).fetchall()
    return [item for row in rows if (item := serialize_account_data_request(row)) is not None]


def create_account_deletion_request(account_number: str | None, customer_user_id: int) -> dict[str, object]:
    requested_at = timestamp_now()
    with get_db_connection() as conn:
        account = conn.execute(
            "SELECT id FROM accounts WHERE account_number = ?",
            (normalize_account_number(account_number),),
        ).fetchone()
        if account is None:
            raise ValueError("That electric account could not be found.")
        account_id = int(account["id"])
        ensure_customer_manages_account(
            conn,
            account_id=account_id,
            customer_user_id=int(customer_user_id),
        )
        existing = conn.execute(
            """
            SELECT id
            FROM account_data_requests
            WHERE account_id = ? AND customer_user_id = ?
              AND request_type = 'delete_account_data'
              AND status IN ('pending', 'approved')
            """,
            (account_id, int(customer_user_id)),
        ).fetchone()
        if existing is not None:
            raise ValueError("A deletion request is already open for this account.")
        insert_sql = """
            INSERT INTO account_data_requests (
                account_id, customer_user_id, request_type, status,
                requested_at, created_at, updated_at
            )
            VALUES (?, ?, 'delete_account_data', 'pending', ?, ?, ?)
        """
        values = (account_id, int(customer_user_id), requested_at, requested_at, requested_at)
        if conn.kind == "postgres":
            row = conn.execute(f"{insert_sql} RETURNING id", values).fetchone()
            request_id = int(row["id"])
        else:
            cursor = conn.execute(insert_sql, values)
            request_id = int(cursor.lastrowid)
    saved = get_account_data_request(request_id)
    if saved is None:
        raise RuntimeError("The deletion request could not be saved.")
    return saved


def cancel_account_deletion_request(request_id: int, customer_user_id: int) -> dict[str, object]:
    canceled_at = timestamp_now()
    with get_db_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE account_data_requests
            SET status = 'canceled', canceled_at = ?, updated_at = ?
            WHERE id = ? AND customer_user_id = ? AND status IN ('pending', 'approved')
            """,
            (canceled_at, canceled_at, int(request_id), int(customer_user_id)),
        )
        if cursor.rowcount != 1:
            raise ValueError("That deletion request can no longer be canceled.")
    saved = get_account_data_request(request_id)
    if saved is None:
        raise RuntimeError("The deletion request could not be updated.")
    return saved


def review_account_deletion_request(
    request_id: int,
    staff_user_id: int,
    decision: str,
    review_note: str | None = None,
) -> dict[str, object]:
    normalized_decision = (decision or "").strip().lower()
    if normalized_decision not in {"approve", "deny"}:
        raise ValueError("Choose whether to approve or deny this request.")
    normalized_note = (review_note or "").strip()[:1000]
    if normalized_decision == "deny" and not normalized_note:
        raise ValueError("Explain why this request is not being approved.")
    reviewed_at = timestamp_now()
    with get_db_connection() as conn:
        request_row = conn.execute(
            "SELECT account_id, status FROM account_data_requests WHERE id = ?",
            (int(request_id),),
        ).fetchone()
        if request_row is None or request_row["status"] != "pending":
            raise ValueError("That deletion request is no longer waiting for review.")
        if normalized_decision == "approve":
            hold = conn.execute(
                "SELECT id FROM account_legal_holds WHERE account_id = ? AND status = 'active'",
                (int(request_row["account_id"]),),
            ).fetchone()
            if hold is not None:
                raise ValueError("Release the legal hold before approving deletion.")
        status = "approved" if normalized_decision == "approve" else "denied"
        conn.execute(
            """
            UPDATE account_data_requests
            SET status = ?, reviewed_at = ?, reviewed_by_staff_id = ?,
                review_note = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, reviewed_at, int(staff_user_id), normalized_note or None, reviewed_at, int(request_id)),
        )
    saved = get_account_data_request(request_id)
    if saved is None:
        raise RuntimeError("The deletion request could not be updated.")
    return saved


def serialize_account_legal_hold(row) -> dict[str, object] | None:
    if row is None:
        return None
    mapping = dict(row)
    return {
        "id": int(mapping["id"]),
        "account_id": int(mapping["account_id"]),
        "account_number": mapping.get("account_number") or "",
        "account_name": mapping.get("account_name") or "Deleted account",
        "status": mapping["status"],
        "reason": mapping["reason"],
        "placed_by_name": mapping.get("placed_by_name") or "",
        "placed_at": mapping["placed_at"],
        "released_by_name": mapping.get("released_by_name") or "",
        "released_at": mapping.get("released_at"),
    }


LEGAL_HOLD_SELECT = """
    SELECT account_legal_holds.*,
           accounts.account_number,
           accounts.display_name AS account_name,
           placer.full_name AS placed_by_name,
           releaser.full_name AS released_by_name
    FROM account_legal_holds
    JOIN accounts ON accounts.id = account_legal_holds.account_id
    JOIN staff_users AS placer ON placer.id = account_legal_holds.placed_by_staff_id
    LEFT JOIN staff_users AS releaser ON releaser.id = account_legal_holds.released_by_staff_id
"""


def list_account_legal_holds(*, active_only: bool = False) -> list[dict[str, object]]:
    where_clause = "WHERE account_legal_holds.status = 'active'" if active_only else ""
    with get_db_connection() as conn:
        rows = conn.execute(
            f"""
            {LEGAL_HOLD_SELECT}
            {where_clause}
            ORDER BY account_legal_holds.id DESC
            """
        ).fetchall()
    return [item for row in rows if (item := serialize_account_legal_hold(row)) is not None]


def place_account_legal_hold(account_number: str | None, staff_user_id: int, reason: str | None) -> dict[str, object]:
    normalized_reason = (reason or "").strip()[:1000]
    if len(normalized_reason) < 10:
        raise ValueError("Explain the legal or dispute reason for this hold.")
    placed_at = timestamp_now()
    with get_db_connection() as conn:
        account = conn.execute(
            "SELECT id FROM accounts WHERE account_number = ?",
            (normalize_account_number(account_number),),
        ).fetchone()
        if account is None:
            raise ValueError("That electric account could not be found.")
        existing = conn.execute(
            "SELECT id FROM account_legal_holds WHERE account_id = ? AND status = 'active'",
            (int(account["id"]),),
        ).fetchone()
        if existing is not None:
            raise ValueError("This account already has an active legal hold.")
        insert_sql = """
            INSERT INTO account_legal_holds (
                account_id, status, reason, placed_by_staff_id,
                placed_at, created_at, updated_at
            )
            VALUES (?, 'active', ?, ?, ?, ?, ?)
        """
        values = (int(account["id"]), normalized_reason, int(staff_user_id), placed_at, placed_at, placed_at)
        if conn.kind == "postgres":
            row = conn.execute(f"{insert_sql} RETURNING id", values).fetchone()
            hold_id = int(row["id"])
        else:
            cursor = conn.execute(insert_sql, values)
            hold_id = int(cursor.lastrowid)
    return next(hold for hold in list_account_legal_holds() if int(hold["id"]) == hold_id)


def release_account_legal_hold(hold_id: int, staff_user_id: int) -> dict[str, object]:
    released_at = timestamp_now()
    with get_db_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE account_legal_holds
            SET status = 'released', released_by_staff_id = ?, released_at = ?, updated_at = ?
            WHERE id = ? AND status = 'active'
            """,
            (int(staff_user_id), released_at, released_at, int(hold_id)),
        )
        if cursor.rowcount != 1:
            raise ValueError("That legal hold is no longer active.")
    return next(hold for hold in list_account_legal_holds() if int(hold["id"]) == int(hold_id))


def managed_account_file(base_dir: Path, raw_path: str | Path) -> Path | None:
    base = base_dir.resolve()
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = base / candidate
    resolved = candidate.resolve()
    if resolved == base or not resolved.is_relative_to(base):
        return None
    return resolved


def account_managed_files(conn: DatabaseConnection, account_id: int) -> list[Path]:
    paths: set[Path] = set()
    input_rows = conn.execute(
        """
        SELECT path AS managed_path FROM imported_files WHERE account_id = ?
        UNION
        SELECT source_path AS managed_path FROM interval_readings WHERE account_id = ?
        UNION
        SELECT source_path AS managed_path FROM interval_reading_sources WHERE account_id = ?
        UNION
        SELECT file_path AS managed_path FROM import_jobs WHERE account_id = ?
        """,
        (int(account_id), int(account_id), int(account_id), int(account_id)),
    ).fetchall()
    for row in input_rows:
        raw_path = str(row["managed_path"] or "")
        if not raw_path:
            continue
        other_reference = conn.execute(
            """
            SELECT (
                (SELECT COUNT(*) FROM imported_files WHERE account_id != ? AND path = ?)
                +
                (SELECT COUNT(*) FROM interval_readings WHERE account_id != ? AND source_path = ?)
                +
                (SELECT COUNT(*) FROM interval_reading_sources WHERE account_id != ? AND source_path = ?)
                +
                (SELECT COUNT(*) FROM import_jobs WHERE account_id != ? AND file_path = ?)
            ) AS count
            """,
            (int(account_id), raw_path, int(account_id), raw_path, int(account_id), raw_path, int(account_id), raw_path),
        ).fetchone()
        if int(other_reference["count"] if other_reference is not None else 0) == 0:
            path = managed_account_file(INPUT_DIR, raw_path)
            if path is not None:
                paths.add(path)
    report_rows = conn.execute(
        "SELECT filename FROM report_artifacts WHERE account_id = ?",
        (int(account_id),),
    ).fetchall()
    for row in report_rows:
        path = managed_account_file(OUTPUT_DIR, normalize_report_filename(str(row["filename"])))
        if path is not None:
            paths.add(path)
    return sorted(paths, key=lambda path: str(path))


def execute_account_data_deletion(request_id: int, staff_user_id: int) -> dict[str, object]:
    execution = data_deletion_execution_status()
    if not execution["enabled"]:
        raise ValueError("Data deletion remains paused until an approved retention policy is configured.")
    completed_at = timestamp_now()
    quarantined_files: list[tuple[Path, Path]] = []
    account_id = 0
    deleted_account_number = ""
    deleted_counts: dict[str, int] = {}
    try:
        with get_db_connection() as conn:
            request_row = conn.execute(
                """
                SELECT account_id, status
                FROM account_data_requests
                WHERE id = ?
                """,
                (int(request_id),),
            ).fetchone()
            if request_row is None or request_row["status"] != "approved":
                raise ValueError("That deletion request is not approved for execution.")
            account_id = int(request_row["account_id"])
            hold = conn.execute(
                "SELECT id FROM account_legal_holds WHERE account_id = ? AND status = 'active'",
                (account_id,),
            ).fetchone()
            if hold is not None:
                raise ValueError("This account cannot be deleted while a legal hold is active.")

            for original_path in account_managed_files(conn, account_id):
                if not original_path.is_file():
                    continue
                quarantine_path = original_path.with_name(
                    f".{original_path.name}.deleting-{int(request_id)}-{uuid4().hex[:8]}"
                )
                original_path.replace(quarantine_path)
                quarantined_files.append((original_path, quarantine_path))

            conn.execute("DELETE FROM xcel_oauth_states WHERE account_number = (SELECT account_number FROM accounts WHERE id = ?)", (account_id,))
            conn.execute("DELETE FROM coned_oru_oauth_states WHERE account_number = (SELECT account_number FROM accounts WHERE id = ?)", (account_id,))
            # An upload's staged readings are filed under its job, not under the account.
            conn.execute(
                "DELETE FROM import_staged_readings WHERE batch_key IN (SELECT batch_key FROM import_jobs WHERE account_id = ?)",
                (account_id,),
            )
            tables = (
                "import_jobs",
                "xcel_meter_bindings",
                "imported_files",
                "interval_reading_sources",
                "interval_readings",
                "account_load_items",
                "household_profiles",
                "weather_daily_cache",
                "account_access_emails",
                "utility_connections",
                "report_artifacts",
                "household_assistant_interactions",
                "account_notes",
                "account_equipment_history",
                "account_commission_access",
            )
            for table in tables:
                cursor = conn.execute(f"DELETE FROM {table} WHERE account_id = ?", (account_id,))
                deleted_counts[table] = int(cursor.rowcount or 0)
            conn.execute(
                """
                UPDATE account_data_authorizations
                SET status = CASE WHEN status = 'active' THEN 'revoked_deletion' ELSE status END,
                    revoked_at = CASE WHEN status = 'active' THEN ? ELSE revoked_at END,
                    remote_hash = NULL, user_agent_hash = NULL, updated_at = ?
                WHERE account_id = ?
                """,
                (completed_at, completed_at, account_id),
            )
            conn.execute(
                """
                UPDATE account_data_requests
                SET status = 'superseded_deletion', updated_at = ?
                WHERE account_id = ? AND id != ? AND status IN ('pending', 'approved')
                """,
                (completed_at, account_id, int(request_id)),
            )
            deleted_account_number = f"deleted-{account_id}-{secrets.token_hex(6)}"
            conn.execute(
                """
                UPDATE accounts
                SET account_number = ?, display_name = 'Deleted account',
                    energy_company = NULL, baseline_date = NULL, updated_at = ?
                WHERE id = ?
                """,
                (deleted_account_number, completed_at, account_id),
            )
            conn.execute(
                """
                UPDATE account_data_requests
                SET status = 'completed', completed_at = ?, completed_by_staff_id = ?,
                    policy_version = ?, completion_note = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    completed_at,
                    int(staff_user_id),
                    str(execution["policy_version"]),
                    "Account data was deleted and the retained compliance record was pseudonymized.",
                    completed_at,
                    int(request_id),
                ),
            )
    except Exception:
        for original_path, quarantine_path in reversed(quarantined_files):
            if quarantine_path.exists() and not original_path.exists():
                quarantine_path.replace(original_path)
        raise

    cleanup_failures = 0
    for _, quarantine_path in quarantined_files:
        try:
            quarantine_path.unlink(missing_ok=True)
        except OSError:
            cleanup_failures += 1
    if cleanup_failures:
        with get_db_connection() as conn:
            conn.execute(
                """
                UPDATE account_data_requests
                SET status = 'cleanup_required', completion_note = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    f"Account data was removed from the application; {cleanup_failures} quarantined file(s) need operator cleanup.",
                    timestamp_now(),
                    int(request_id),
                ),
            )
    result = get_account_data_request(request_id)
    if result is None:
        raise RuntimeError("The completed deletion record could not be loaded.")
    result["deleted_counts"] = deleted_counts
    result["deleted_account_number"] = deleted_account_number
    result["cleanup_failures"] = cleanup_failures
    return result


def build_secret_hash(value: str | None) -> str | None:
    secret_value = (value or "").strip()
    if not secret_value:
        return None
    return hmac.new(
        get_app_secret().encode("utf-8"),
        secret_value.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def build_legacy_secret_key_stream(length: int) -> bytes:
    salt = get_app_secret()
    digest = hashlib.sha256(salt.encode("utf-8")).digest()
    repeats = (length // len(digest)) + 1
    return (digest * repeats)[:length]


def seal_secret_value(value: str | None) -> str | None:
    secret_value = (value or "").strip()
    if not secret_value:
        return None
    sealed = get_data_encryption_cipher().encrypt(secret_value.encode("utf-8")).decode("ascii")
    return f"fernet:v1:{sealed}"


def unseal_secret_value(value: str | None) -> str | None:
    token = (value or "").strip()
    if not token:
        return None
    try:
        if token.startswith("fernet:v1:"):
            sealed_token = token.removeprefix("fernet:v1:")
            return get_data_encryption_cipher().decrypt(sealed_token.encode("ascii")).decode("utf-8")
        sealed = base64.urlsafe_b64decode(token.encode("ascii"))
        key_stream = build_legacy_secret_key_stream(len(sealed))
        payload = bytes(byte ^ key_stream[index] for index, byte in enumerate(sealed))
        legacy_value = payload.decode("utf-8")
        get_application_logger().warning(
            json.dumps(
                {"event": "secrets.legacy_unseal", "hint": "run --reseal-secrets to re-encrypt legacy values"},
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return legacy_value
    except (InvalidToken, UnicodeDecodeError, ValueError, TypeError) as exc:
        raise ValueError("The saved access key could not be read. Save the connection again.") from exc


SEALED_SECRET_COLUMNS = (
    ("utility_connections", "secret_token"),
    ("staff_users", "mfa_secret_token"),
    ("staff_users", "mfa_pending_secret_token"),
)


def reseal_secret_value(value: str | None) -> str | None:
    token = (value or "").strip()
    if not token:
        return None
    if token.startswith("fernet:v1:"):
        rotated = get_data_encryption_cipher().rotate(token.removeprefix("fernet:v1:").encode("ascii"))
        return f"fernet:v1:{rotated.decode('ascii')}"
    return seal_secret_value(unseal_secret_value(token))


def reseal_all_secrets() -> dict[str, int]:
    """Re-encrypt every sealed secret column with the current primary encryption key."""
    summary = {"resealed": 0, "failed": 0}
    with get_db_connection() as conn:
        for table_name, column_name in SEALED_SECRET_COLUMNS:
            if column_name not in table_columns(conn, table_name):
                continue
            rows = conn.execute(
                f"SELECT id, {column_name} AS sealed_value FROM {table_name} "
                f"WHERE {column_name} IS NOT NULL AND {column_name} != ''"
            ).fetchall()
            for row in rows:
                try:
                    resealed = reseal_secret_value(str(row["sealed_value"]))
                except (InvalidToken, ValueError, TypeError) as exc:
                    summary["failed"] += 1
                    log_handled_exception(f"secrets.reseal_failed.{table_name}.{column_name}", exc)
                    continue
                conn.execute(
                    f"UPDATE {table_name} SET {column_name} = ? WHERE id = ?",
                    (resealed, row["id"]),
                )
                summary["resealed"] += 1
        conn.commit()
    return summary


def staff_mfa_required() -> bool:
    """Team members and commission reviewers must use an authenticator app.

    On a production server this cannot be switched off. Anywhere else it is on unless
    POWER_STAFF_MFA_REQUIRED says false, so a development copy or a test can run without one.
    """
    if is_production_environment():
        return True
    return (os.getenv("POWER_STAFF_MFA_REQUIRED") or "true").strip().lower() not in {"0", "false", "no", "off"}


def normalize_mfa_code(value: str | None) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", value or "").upper()


def staff_mfa_recovery_code_hash(code: str | None) -> str:
    normalized = normalize_mfa_code(code)
    if not normalized:
        return ""
    key = f"{get_app_secret()}:staff-mfa-recovery".encode("utf-8")
    return hmac.new(key, normalized.encode("ascii"), hashlib.sha256).hexdigest()


def generate_staff_mfa_recovery_codes() -> list[str]:
    codes: list[str] = []
    while len(codes) < MFA_RECOVERY_CODE_COUNT:
        raw = "".join(secrets.choice(MFA_RECOVERY_CODE_ALPHABET) for _ in range(12))
        formatted = f"{raw[:4]}-{raw[4:8]}-{raw[8:]}"
        if formatted not in codes:
            codes.append(formatted)
    return codes


def save_staff_mfa_recovery_codes(
    conn: DatabaseConnection,
    staff_user_id: int,
    codes: list[str],
) -> None:
    conn.execute("DELETE FROM staff_mfa_recovery_codes WHERE staff_user_id = ?", (int(staff_user_id),))
    created_at = timestamp_now()
    for code in codes:
        conn.execute(
            """
            INSERT INTO staff_mfa_recovery_codes (
                staff_user_id, code_hash, consumed_at, created_at
            )
            VALUES (?, ?, NULL, ?)
            """,
            (int(staff_user_id), staff_mfa_recovery_code_hash(code), created_at),
        )


def count_staff_mfa_recovery_codes(staff_user_id: int) -> int:
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS count
            FROM staff_mfa_recovery_codes
            WHERE staff_user_id = ? AND consumed_at IS NULL
            """,
            (int(staff_user_id),),
        ).fetchone()
    return 0 if row is None else int(row["count"])


def build_staff_mfa_qr_data_uri(provisioning_uri: str) -> str:
    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=6,
        border=2,
    )
    qr.add_data(provisioning_uri)
    qr.make(fit=True)
    image = qr.make_image(fill_color="#111111", back_color="#ffffff")
    output = io.BytesIO()
    image.save(output, format="PNG")
    return f"data:image/png;base64,{base64.b64encode(output.getvalue()).decode('ascii')}"


def begin_staff_mfa_enrollment(staff_user_id: int) -> dict[str, object]:
    staff_user = get_staff_user_by_id(int(staff_user_id))
    if staff_user is None or not staff_user.get("is_active"):
        raise ValueError("That staff account is no longer available.")
    if staff_user.get("mfa_enabled"):
        raise ValueError("Authenticator protection is already on.")
    secret = pyotp.random_base32()
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        conn.execute(
            """
            UPDATE staff_users
            SET mfa_pending_secret_token = ?, mfa_pending_created_at = ?, updated_at = ?
            WHERE id = ? AND is_active = 1 AND mfa_enabled_at IS NULL
            """,
            (seal_secret_value(secret), timestamp, timestamp, int(staff_user_id)),
        )
        conn.commit()
    return load_staff_mfa_enrollment(int(staff_user_id)) or {}


def load_staff_mfa_enrollment(staff_user_id: int) -> dict[str, object] | None:
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT email, mfa_pending_secret_token, mfa_pending_created_at, mfa_enabled_at
            FROM staff_users
            WHERE id = ? AND is_active = 1
            """,
            (int(staff_user_id),),
        ).fetchone()
    if row is None or row["mfa_enabled_at"] or not row["mfa_pending_secret_token"]:
        return None
    created_at = datetime.fromisoformat(str(row["mfa_pending_created_at"]))
    if created_at + timedelta(minutes=MFA_ENROLLMENT_EXPIRY_MINUTES) <= datetime.now():
        cancel_staff_mfa_enrollment(int(staff_user_id))
        return None
    try:
        secret = unseal_secret_value(str(row["mfa_pending_secret_token"])) or ""
    except ValueError as exc:
        raise ValueError("The authenticator setup could not be read. Start again.") from exc
    provisioning_uri = pyotp.TOTP(secret).provisioning_uri(
        name=str(row["email"]),
        issuer_name=MFA_ISSUER,
    )
    return {
        "secret": secret,
        "display_secret": " ".join(secret[index : index + 4] for index in range(0, len(secret), 4)),
        "qr_data_uri": build_staff_mfa_qr_data_uri(provisioning_uri),
        "expires_at": (created_at + timedelta(minutes=MFA_ENROLLMENT_EXPIRY_MINUTES)).isoformat(timespec="seconds"),
    }


def cancel_staff_mfa_enrollment(staff_user_id: int) -> None:
    with get_db_connection() as conn:
        conn.execute(
            """
            UPDATE staff_users
            SET mfa_pending_secret_token = NULL, mfa_pending_created_at = NULL, updated_at = ?
            WHERE id = ?
            """,
            (timestamp_now(), int(staff_user_id)),
        )
        conn.commit()


def matching_totp_counter(secret: str, code: str | None, last_counter: int | None = None) -> int | None:
    normalized = normalize_mfa_code(code)
    if len(normalized) != 6 or not normalized.isdigit():
        return None
    totp = pyotp.TOTP(secret)
    current_counter = int(time.time()) // int(totp.interval)
    for counter in range(current_counter - 1, current_counter + 2):
        if last_counter is not None and counter <= int(last_counter):
            continue
        if hmac.compare_digest(totp.generate_otp(counter), normalized):
            return counter
    return None


def confirm_staff_mfa_enrollment(staff_user_id: int, code: str | None) -> dict[str, object]:
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        if conn.kind == "postgres":
            conn.execute("SELECT pg_advisory_xact_lock(?)", (POSTGRES_STAFF_LOCK_KEY,))
        else:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT mfa_pending_secret_token, mfa_pending_created_at, mfa_enabled_at
            FROM staff_users
            WHERE id = ? AND is_active = 1
            """,
            (int(staff_user_id),),
        ).fetchone()
        if row is None or row["mfa_enabled_at"] or not row["mfa_pending_secret_token"]:
            conn.rollback()
            raise ValueError("Start authenticator setup again.")
        created_at = datetime.fromisoformat(str(row["mfa_pending_created_at"]))
        if created_at + timedelta(minutes=MFA_ENROLLMENT_EXPIRY_MINUTES) <= datetime.now():
            conn.rollback()
            cancel_staff_mfa_enrollment(int(staff_user_id))
            raise ValueError("Authenticator setup expired. Start again.")
        try:
            secret = unseal_secret_value(str(row["mfa_pending_secret_token"])) or ""
        except ValueError as exc:
            conn.rollback()
            raise ValueError("The authenticator setup could not be read. Start again.") from exc
        counter = matching_totp_counter(secret, code)
        if counter is None:
            conn.rollback()
            raise ValueError("That authenticator code did not work.")
        recovery_codes = generate_staff_mfa_recovery_codes()
        conn.execute(
            """
            UPDATE staff_users
            SET mfa_secret_token = mfa_pending_secret_token,
                mfa_pending_secret_token = NULL,
                mfa_pending_created_at = NULL,
                mfa_enabled_at = ?,
                mfa_last_counter = ?,
                auth_version = auth_version + 1,
                updated_at = ?
            WHERE id = ?
            """,
            (timestamp, counter, timestamp, int(staff_user_id)),
        )
        save_staff_mfa_recovery_codes(conn, int(staff_user_id), recovery_codes)
        conn.commit()
    return {
        "staff_user": get_staff_user_by_id(int(staff_user_id)) or {},
        "recovery_codes": recovery_codes,
    }


def verify_staff_mfa_code(staff_user_id: int, code: str | None) -> str | None:
    normalized = normalize_mfa_code(code)
    if not normalized:
        return None
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        if conn.kind == "postgres":
            conn.execute("SELECT pg_advisory_xact_lock(?)", (POSTGRES_STAFF_LOCK_KEY,))
        else:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT mfa_secret_token, mfa_enabled_at, mfa_last_counter
            FROM staff_users
            WHERE id = ? AND is_active = 1
            """,
            (int(staff_user_id),),
        ).fetchone()
        if row is None or not row["mfa_enabled_at"] or not row["mfa_secret_token"]:
            conn.rollback()
            return None
        try:
            secret = unseal_secret_value(str(row["mfa_secret_token"])) or ""
        except ValueError:
            conn.rollback()
            return None
        counter = matching_totp_counter(secret, normalized, row["mfa_last_counter"])
        if counter is not None:
            conn.execute(
                "UPDATE staff_users SET mfa_last_counter = ?, updated_at = ? WHERE id = ?",
                (counter, timestamp, int(staff_user_id)),
            )
            conn.commit()
            return "authenticator"
        recovery_hash = staff_mfa_recovery_code_hash(normalized)
        recovery_row = conn.execute(
            """
            SELECT id
            FROM staff_mfa_recovery_codes
            WHERE staff_user_id = ? AND code_hash = ? AND consumed_at IS NULL
            """,
            (int(staff_user_id), recovery_hash),
        ).fetchone()
        if recovery_row is None:
            conn.rollback()
            return None
        cursor = conn.execute(
            """
            UPDATE staff_mfa_recovery_codes
            SET consumed_at = ?
            WHERE id = ? AND consumed_at IS NULL
            """,
            (timestamp, int(recovery_row["id"])),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return None
        conn.commit()
        return "recovery_code"


def verify_staff_password(staff_user_id: int, password: str | None) -> bool:
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT password_hash FROM staff_users WHERE id = ? AND is_active = 1",
            (int(staff_user_id),),
        ).fetchone()
    return bool(row is not None and row["password_hash"] and check_password_hash(row["password_hash"], password or ""))


def disable_staff_mfa(staff_user_id: int, password: str | None, code: str | None) -> dict[str, object]:
    if not verify_staff_password(int(staff_user_id), password):
        raise ValueError("That password did not work.")
    if verify_staff_mfa_code(int(staff_user_id), code) is None:
        raise ValueError("That authenticator or recovery code did not work.")
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        conn.execute(
            """
            UPDATE staff_users
            SET mfa_secret_token = NULL, mfa_pending_secret_token = NULL,
                mfa_pending_created_at = NULL, mfa_enabled_at = NULL,
                mfa_last_counter = NULL, auth_version = auth_version + 1,
                updated_at = ?
            WHERE id = ?
            """,
            (timestamp, int(staff_user_id)),
        )
        conn.execute("DELETE FROM staff_mfa_recovery_codes WHERE staff_user_id = ?", (int(staff_user_id),))
        conn.commit()
    return get_staff_user_by_id(int(staff_user_id)) or {}


def regenerate_staff_mfa_recovery_codes(staff_user_id: int, code: str | None) -> dict[str, object]:
    if verify_staff_mfa_code(int(staff_user_id), code) is None:
        raise ValueError("That authenticator or recovery code did not work.")
    recovery_codes = generate_staff_mfa_recovery_codes()
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        save_staff_mfa_recovery_codes(conn, int(staff_user_id), recovery_codes)
        conn.execute(
            "UPDATE staff_users SET auth_version = auth_version + 1, updated_at = ? WHERE id = ?",
            (timestamp, int(staff_user_id)),
        )
        conn.commit()
    return {
        "staff_user": get_staff_user_by_id(int(staff_user_id)) or {},
        "recovery_codes": recovery_codes,
    }


def reset_staff_mfa_by_commissioner(
    staff_user_id: int,
    *,
    acting_staff_user_id: int,
) -> dict[str, object]:
    target_id = int(staff_user_id)
    actor_id = int(acting_staff_user_id)
    if target_id == actor_id:
        raise ValueError("Another commissioner must reset your authenticator.")
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        if conn.kind == "postgres":
            conn.execute("SELECT pg_advisory_xact_lock(?)", (POSTGRES_STAFF_LOCK_KEY,))
        else:
            conn.execute("BEGIN IMMEDIATE")
        actor = conn.execute(
            "SELECT role, is_active FROM staff_users WHERE id = ?",
            (actor_id,),
        ).fetchone()
        target = conn.execute(
            """
            SELECT id, email, full_name, role, is_active, invite_token, invite_token_hash,
                   invite_expires_at, password_hash, auth_version, mfa_enabled_at, last_login_at
            FROM staff_users
            WHERE id = ?
            """,
            (target_id,),
        ).fetchone()
        if actor is None or not bool(actor["is_active"]) or actor["role"] not in STAFF_ADMIN_ROLES:
            conn.rollback()
            raise ValueError("Admin access is required for that action.")
        if target is None:
            conn.rollback()
            raise ValueError("That staff member is no longer available.")
        before = serialize_staff_user_row(target) or {}
        if not before.get("mfa_enabled"):
            conn.rollback()
            raise ValueError("Authenticator protection is already off for that staff member.")
        conn.execute(
            """
            UPDATE staff_users
            SET mfa_secret_token = NULL, mfa_pending_secret_token = NULL,
                mfa_pending_created_at = NULL, mfa_enabled_at = NULL,
                mfa_last_counter = NULL, auth_version = auth_version + 1,
                updated_at = ?
            WHERE id = ?
            """,
            (timestamp, target_id),
        )
        conn.execute("DELETE FROM staff_mfa_recovery_codes WHERE staff_user_id = ?", (target_id,))
        conn.commit()
    after = get_staff_user_by_id(target_id)
    if after is None:
        raise RuntimeError("The authenticator reset could not be confirmed.")
    return {"before": before, "after": after}


def build_secret_last4(value: str | None) -> str | None:
    secret_value = (value or "").strip()
    if not secret_value:
        return None
    return secret_value[-4:]


def normalize_duke_account_number(value: object) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", str(value or "")).upper()


def duke_account_numbers_match(left: object, right: object) -> bool:
    left_number = normalize_duke_account_number(left)
    right_number = normalize_duke_account_number(right)
    if not left_number or not right_number:
        return False
    if left_number.isdecimal() and right_number.isdecimal():
        return left_number.lstrip("0") == right_number.lstrip("0")
    return left_number == right_number


def mask_duke_account_number(value: object) -> str:
    normalized = normalize_duke_account_number(value)
    return f"Duke account ending {normalized[-4:]}" if normalized else "Duke account"


def select_duke_account(
    accounts: dict[str, dict[str, Any]],
    expected_account_number: str,
) -> tuple[str, dict[str, Any]]:
    matches = []
    for account_number, account in accounts.items():
        candidates = (
            account_number,
            account.get("accountNumber"),
            account.get("srcAcctId"),
            account.get("srcAcctId2"),
        )
        if any(duke_account_numbers_match(candidate, expected_account_number) for candidate in candidates if candidate):
            matches.append((str(account_number), account))
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError("More than one Duke account matches this account number. Check the account number on the Account page.")
    raise ValueError(
        "Duke did not return the selected Home Energy Watch account. Confirm the account number on the Account page, then try again."
    )


def duke_meter_account_number(meter: dict[str, Any]) -> str:
    account = meter.get("account") or {}
    return str(
        account.get("accountNumber")
        or account.get("srcAcctId")
        or account.get("srcAcctId2")
        or ""
    )


def select_duke_electric_meters(
    meters: dict[str, dict[str, Any]],
    duke_account_number: str,
) -> list[dict[str, Any]]:
    selected = [
        meter
        for meter in meters.values()
        if duke_account_numbers_match(duke_meter_account_number(meter), duke_account_number)
        and str(meter.get("serviceType") or "").upper() == "ELECTRIC"
        and str(meter.get("serialNum") or "").strip()
    ]
    if not selected:
        raise ValueError("Duke did not return an active electric meter for this account.")
    return selected


def serialize_duke_oauth_secret(token_data: dict[str, Any], duke_account_number: str) -> str:
    tokens = {
        "access_token": token_data.get("access_token"),
        "refresh_token": token_data.get("refresh_token"),
        "id_token": token_data.get("id_token"),
    }
    if not tokens["access_token"] or not tokens["refresh_token"] or not tokens["id_token"]:
        raise ValueError("Duke did not provide the credentials needed for automatic updates. Try connecting again.")
    return json.dumps(
        {
            "version": 1,
            "duke_account_number": str(duke_account_number),
            "tokens": tokens,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def parse_duke_oauth_secret(value: str) -> dict[str, Any]:
    try:
        payload = json.loads(value)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("The saved Duke connection could not be read. Connect Duke again.") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("tokens"), dict):
        raise ValueError("The saved Duke connection could not be read. Connect Duke again.")
    if not payload.get("duke_account_number"):
        raise ValueError("The saved Duke account is missing. Connect Duke again.")
    return payload


async def build_duke_authorization_flow_async() -> dict[str, str]:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as client_session:
        auth0_client = Auth0Client(client_session, timeout=30)
        authorization_url, state, code_verifier = auth0_client.get_authorization_url()
    return {
        "authorization_url": authorization_url,
        "state": state,
        "code_verifier": code_verifier,
    }


def build_duke_authorization_flow() -> dict[str, str]:
    return asyncio.run(build_duke_authorization_flow_async())


def reusable_duke_authorization_url(pending: object, account_number: str) -> str | None:
    if not isinstance(pending, dict):
        return None
    if normalize_account_number(str(pending.get("account_number") or "")) != normalize_account_number(account_number):
        return None
    try:
        started_at = datetime.fromisoformat(str(pending.get("started_at") or ""))
    except ValueError:
        return None
    if started_at.tzinfo is not None:
        return None
    if started_at + timedelta(minutes=DUKE_OAUTH_EXPIRY_MINUTES) <= datetime.now():
        return None
    authorization_url = str(pending.get("authorization_url") or "")
    try:
        parsed = urlsplit(authorization_url)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.netloc != "login.duke-energy.com":
        return None
    return authorization_url


async def exchange_duke_authorization_code_async(
    authorization_code: str,
    code_verifier: str,
    expected_account_number: str,
) -> dict[str, Any]:
    stage = "duke_sign_in"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as client_session:
            auth0_client = Auth0Client(client_session, timeout=30)
            auth = DukeEnergyAuth(client_session, auth0_client, timeout=30)
            await auth.authenticate_with_code(authorization_code, code_verifier)
            client = DukeEnergy(auth)
            stage = "account_lookup"
            accounts = await client.get_accounts(fresh=True)
            stage = "account_match"
            duke_account_number, _ = select_duke_account(accounts, expected_account_number)
            stage = "meter_lookup"
            meters = await client.get_meters(fresh=True)
            stage = "electric_meter_match"
            selected_meters = select_duke_electric_meters(meters, duke_account_number)
            token_data = auth.token or {}
    except Exception as exc:
        status = getattr(exc, "status", None)
        emit_application_log(
            "utility.duke_connection_failed",
            request_id=str(getattr(g, "request_id", "")) if has_request_context() else "",
            stage=stage,
            error_type=type(exc).__name__,
            http_status=status if isinstance(status, int) else None,
        )
        raise
    return {
        "duke_account_number": duke_account_number,
        "meter_count": len(selected_meters),
        "secret_payload": serialize_duke_oauth_secret(token_data, duke_account_number),
    }


def exchange_duke_authorization_code(
    authorization_code: str,
    code_verifier: str,
    expected_account_number: str,
) -> dict[str, Any]:
    return asyncio.run(
        exchange_duke_authorization_code_async(
            authorization_code,
            code_verifier,
            expected_account_number,
        )
    )


def save_duke_oauth_connection(
    account_number: str | None,
    secret_payload: str,
    duke_account_number: str,
) -> dict[str, object]:
    parsed = parse_duke_oauth_secret(secret_payload)
    if normalize_duke_account_number(parsed["duke_account_number"]) != normalize_duke_account_number(duke_account_number):
        raise ValueError("The Duke account and saved authorization do not match.")
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        provider_name = str(account.get("energy_company") or "Duke Energy")
        existing = conn.execute(
            """
            SELECT id
            FROM utility_connections
            WHERE account_id = ? AND access_method = ?
            ORDER BY id
            LIMIT 1
            """,
            (account["id"], DUKE_OAUTH_ACCESS_METHOD),
        ).fetchone()
        sealed_secret = seal_secret_value(secret_payload)
        secret_hash = build_secret_hash(secret_payload)
        if existing is None:
            insert_sql = """
                INSERT INTO utility_connections (
                    account_id, provider_name, connection_label, access_method, access_identifier,
                    secret_hash, secret_token, secret_last4, status, last_sync_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?, ?)
                """
            values = (
                account["id"],
                provider_name,
                DUKE_OAUTH_CONNECTION_LABEL,
                DUKE_OAUTH_ACCESS_METHOD,
                mask_duke_account_number(duke_account_number),
                secret_hash,
                sealed_secret,
                "Ready to sync",
                timestamp,
                timestamp,
            )
            if conn.kind == "postgres":
                row = conn.execute(f"{insert_sql} RETURNING id", values).fetchone()
                connection_id = int(row["id"])
            else:
                cursor = conn.execute(insert_sql, values)
                connection_id = int(cursor.lastrowid)
        else:
            connection_id = int(existing["id"])
            conn.execute(
                """
                UPDATE utility_connections
                SET provider_name = ?, connection_label = ?, access_identifier = ?,
                    secret_hash = ?, secret_token = ?, secret_last4 = NULL,
                    status = ?, last_sync_error = NULL, updated_at = ?
                WHERE account_id = ? AND id = ?
                """,
                (
                    provider_name,
                    DUKE_OAUTH_CONNECTION_LABEL,
                    mask_duke_account_number(duke_account_number),
                    secret_hash,
                    sealed_secret,
                    "Ready to sync",
                    timestamp,
                    account["id"],
                    connection_id,
                ),
            )
        conn.commit()
    return next(
        connection
        for connection in list_utility_connections(account_number)
        if int(connection["id"]) == connection_id
    )


def serialize_utility_connection_row(row: sqlite3.Row | None) -> dict[str, object] | None:
    if row is None:
        return None
    mapping = dict(row)
    return {
        "id": int(mapping["id"]),
        "provider_name": mapping["provider_name"],
        "connection_label": mapping["connection_label"],
        "access_method": mapping["access_method"],
        "access_identifier": mapping.get("access_identifier") or "",
        "secret_last4": mapping.get("secret_last4"),
        "status": mapping.get("status") or "Not connected",
        "last_sync_at": mapping.get("last_sync_at"),
        "last_sync_status": mapping.get("last_sync_status"),
        "last_sync_error": mapping.get("last_sync_error"),
        "last_sync_attempt_at": mapping.get("last_sync_attempt_at"),
    }


def list_utility_connections(account_number: str | None) -> list[dict[str, object]]:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        rows = conn.execute(
            """
            SELECT id, provider_name, connection_label, access_method, access_identifier,
                   secret_last4, status, last_sync_at, last_sync_status,
                   last_sync_error, last_sync_attempt_at
            FROM utility_connections
            WHERE account_id = ?
            ORDER BY provider_name, connection_label
            """,
            (account["id"],),
        ).fetchall()
    connections: list[dict[str, object]] = []
    for row in rows:
        serialized = serialize_utility_connection_row(row)
        if serialized is not None:
            connections.append(serialized)
    return connections


def list_saved_utility_connections_for_sync(account_number: str | None = None) -> list[dict[str, object]]:
    with get_db_connection() as conn:
        params: list[object] = []
        where_clause = ""
        if account_number:
            where_clause = "WHERE accounts.account_number = ?"
            params.append(normalize_account_number(account_number))
        rows = conn.execute(
            f"""
            SELECT utility_connections.id, accounts.account_number,
                   utility_connections.provider_name, utility_connections.connection_label,
                   utility_connections.access_method, utility_connections.access_identifier,
                   utility_connections.secret_last4, utility_connections.status,
                   utility_connections.last_sync_at, utility_connections.last_sync_status,
                   utility_connections.last_sync_error, utility_connections.last_sync_attempt_at
            FROM utility_connections
            JOIN accounts ON accounts.id = utility_connections.account_id
            {where_clause}
            {"AND" if where_clause else "WHERE"} accounts.disabled_at IS NULL
            ORDER BY accounts.account_number, utility_connections.provider_name, utility_connections.connection_label
            """,
            params,
        ).fetchall()
    connections: list[dict[str, object]] = []
    for row in rows:
        serialized = serialize_utility_connection_row(row)
        if serialized is None:
            continue
        serialized["account_number"] = dict(row)["account_number"]
        connections.append(serialized)
    return connections


MANUAL_CONNECTION_ACCESS_METHODS = ("utility_authorization", "customer_api_key", "customer_login")


def save_utility_connection(account_number: str | None, form_like) -> dict[str, object]:
    access_method = clean_optional_text(form_like.get("access_method")) or "customer_api_key"
    if access_method == DUKE_OAUTH_ACCESS_METHOD:
        raise ValueError("Use the Duke sign-in steps to create an automatic Duke connection.")
    if access_method == national_grid.METHOD:
        raise ValueError("Use National Grid sign-in to create this connection.")
    if access_method == xcel.METHOD:
        raise ValueError("Use Xcel sign-in to create this connection.")
    if access_method == coned_oru.METHOD:
        raise ValueError("Use the utility sign-in steps to create a Green Button connection.")
    if access_method not in MANUAL_CONNECTION_ACCESS_METHODS:
        raise ValueError("Choose an access type from the list.")
    provider_name = clean_form_text(form_like.get("provider_name"), "electric company", max_length=100, required=True)
    connection_label = clean_form_text(form_like.get("connection_label"), "connection name", max_length=100) or provider_name
    access_identifier = clean_form_text(form_like.get("access_identifier"), "export link", max_length=1000)
    if access_identifier and "://" in access_identifier:
        access_identifier = validate_utility_export_url(access_identifier)
    access_secret = form_like.get("access_secret")
    if access_secret is not None and len(str(access_secret)) > 4000:
        raise ValueError("The access key is too long.")
    secret_hash = build_secret_hash(access_secret)
    secret_token = seal_secret_value(access_secret)
    secret_last4 = build_secret_last4(access_secret)
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        existing = conn.execute(
            """
            SELECT id, secret_hash, secret_token, secret_last4
            FROM utility_connections
            WHERE account_id = ? AND provider_name = ? AND connection_label = ?
            """,
            (account["id"], provider_name, connection_label),
        ).fetchone()
        connection_id = None if existing is None else int(existing["id"])
        if existing is not None and secret_hash is None:
            secret_hash = existing["secret_hash"]
            secret_token = existing["secret_token"]
            secret_last4 = existing["secret_last4"]
        if connection_id is None:
            conn.execute(
                """
                INSERT INTO utility_connections (
                    account_id, provider_name, connection_label, access_method, access_identifier,
                    secret_hash, secret_token, secret_last4, status, last_sync_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    account["id"],
                    provider_name,
                    connection_label,
                    access_method,
                    access_identifier,
                    secret_hash,
                    secret_token,
                    secret_last4,
                    "Ready to sync" if secret_hash else "Needs access",
                    timestamp,
                    timestamp,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE utility_connections
                SET access_method = ?, access_identifier = ?, secret_hash = ?, secret_token = ?, secret_last4 = ?,
                    status = ?, updated_at = ?
                WHERE id = ? AND account_id = ?
                """,
                (
                    access_method,
                    access_identifier,
                    secret_hash,
                    secret_token,
                    secret_last4,
                    "Ready to sync" if secret_hash else "Needs access",
                    timestamp,
                    connection_id,
                    account["id"],
                ),
            )
        conn.commit()
    return list_utility_connections(account_number)[0]


def load_utility_connection_for_sync(account_number: str | None, connection_id: int) -> dict[str, object]:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        row = conn.execute(
            """
            SELECT id, provider_name, connection_label, access_method, access_identifier,
                   secret_token, secret_last4, status, last_sync_at
            FROM utility_connections
            WHERE account_id = ? AND id = ?
            """,
            (account["id"], int(connection_id)),
        ).fetchone()
    if row is None:
        raise ValueError("That utility connection could not be found.")
    mapping = dict(row)
    access_secret = unseal_secret_value(mapping.get("secret_token"))
    if not access_secret:
        if mapping.get("access_method") == DUKE_OAUTH_ACCESS_METHOD:
            raise ValueError("Connect Duke again before syncing.")
        raise ValueError("Save the customer-approved access key before syncing.")
    return {
        "id": int(mapping["id"]),
        "account_number": account["account_number"],
        "provider_name": mapping["provider_name"],
        "connection_label": mapping["connection_label"],
        "access_method": mapping["access_method"],
        "access_identifier": mapping.get("access_identifier") or "",
        "access_secret": access_secret,
        "_sealed_secret": mapping["secret_token"],
        "secret_last4": mapping.get("secret_last4"),
        "status": mapping.get("status") or "Not connected",
        "last_sync_at": mapping.get("last_sync_at"),
    }


class UtilityConnectionChanged(ValueError):
    """The fetched data no longer belongs to a currently permitted connection."""


def lock_authorized_utility_connection(
    conn: DatabaseConnection,
    account_number: str | None,
    guard: tuple[int, str] | dict[str, object],
):
    if conn.kind != "postgres":
        conn.execute("BEGIN IMMEDIATE")
    suffix = " FOR UPDATE" if conn.kind == "postgres" else ""
    # Parent first, matching connection creation. Do not recreate a deleted account.
    account = conn.execute("SELECT id FROM accounts WHERE account_number = ? AND disabled_at IS NULL" + suffix,
                           (normalize_account_number(account_number),)).fetchone()
    if account is None:
        raise UtilityConnectionChanged("The utility account is no longer available for import.")
    connection_id, expected_secret = ((guard["id"], guard["access_secret"]) if isinstance(guard, dict) else guard)
    row = conn.execute("""SELECT account_id, secret_token, access_method, access_identifier
        FROM utility_connections WHERE id = ? AND account_id = ?""" + suffix,
        (connection_id, account["id"])).fetchone()
    if row is None or not expected_secret or unseal_secret_value(row["secret_token"]) != expected_secret:
        raise UtilityConnectionChanged("The utility connection changed before import. Please sync again.")
    if isinstance(guard, dict) and (
        row["secret_token"] != guard["_sealed_secret"]
        or row["access_method"] != guard["access_method"]
        or (row["access_identifier"] or "") != (guard.get("access_identifier") or "")
    ):
        raise UtilityConnectionChanged("The utility connection changed before import. Please sync again.")
    permitted = conn.execute("SELECT 1 FROM account_data_authorizations WHERE account_id = ? AND status = 'active'",
                             (account["id"],)).fetchone()
    if permitted is None:
        raise UtilityConnectionChanged("Customer authorization was withdrawn before import.")
    return row


def update_duke_oauth_connection_secret(connection: dict[str, object], secret_payload: str) -> None:
    parsed = parse_duke_oauth_secret(secret_payload)
    original = parse_duke_oauth_secret(str(connection["access_secret"]))
    if normalize_duke_account_number(parsed["duke_account_number"]) != normalize_duke_account_number(original["duke_account_number"]):
        raise ValueError("The refreshed Duke authorization belongs to a different account.")
    sealed = seal_secret_value(secret_payload)
    with get_db_connection() as conn:
        row = lock_authorized_utility_connection(conn, str(connection["account_number"]), connection)
        if row["access_method"] != DUKE_OAUTH_ACCESS_METHOD:
            raise UtilityConnectionChanged("That Duke connection is no longer available.")
        conn.execute("""UPDATE utility_connections
            SET secret_hash = ?, secret_token = ?, secret_last4 = NULL, updated_at = ?
            WHERE account_id = ? AND id = ?""",
            (build_secret_hash(secret_payload), sealed, timestamp_now(), row["account_id"], connection["id"]))
        conn.commit()
    connection["access_secret"] = secret_payload
    connection["_sealed_secret"] = sealed


def build_duke_usage_frame(readings: dict[datetime, float]) -> pd.DataFrame:
    rows = [
        {
            "start_epoch": int(start.timestamp()),
            "duration_s": 3600,
            "wh": round(float(energy_kwh) * 1000.0, 9),
        }
        for start, energy_kwh in sorted(readings.items())
    ]
    return pd.DataFrame(rows, columns=["start_epoch", "duration_s", "wh"])


def merge_duke_meter_usage(
    readings_by_epoch: dict[int, tuple[datetime, float]],
    usage_data: dict[object, dict[str, object]],
    default_timezone,
) -> None:
    for reading_time, reading in usage_data.items():
        if not isinstance(reading_time, datetime):
            reading_time = pd.Timestamp(reading_time).to_pydatetime()
        if reading_time.tzinfo is None:
            reading_time = reading_time.replace(tzinfo=default_timezone)
        energy_kwh = float((reading or {}).get("energy") or 0.0)
        if energy_kwh < 0:
            continue
        reading_epoch = int(reading_time.timestamp())
        existing = readings_by_epoch.get(reading_epoch)
        combined_energy = energy_kwh + (existing[1] if existing is not None else 0.0)
        readings_by_epoch[reading_epoch] = (reading_time, combined_energy)


async def fetch_duke_usage_async(connection: dict[str, object]) -> dict[str, object]:
    payload = parse_duke_oauth_secret(str(connection.get("access_secret") or ""))
    token_data = payload["tokens"]
    configured_account_number = str(payload["duke_account_number"])
    duke_timezone = tz.gettz("America/New_York")
    if duke_timezone is None:  # pragma: no cover - system timezone data is required by the app.
        raise RuntimeError("The Duke service timezone is unavailable.")
    end_date = datetime.now(duke_timezone).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    start_date = end_date - timedelta(days=DUKE_SYNC_LOOKBACK_DAYS - 1)
    readings_by_epoch: dict[int, tuple[datetime, float]] = {}

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as client_session:
        auth0_client = Auth0Client(client_session, timeout=30)
        auth = DukeEnergyAuth(client_session, auth0_client, timeout=30)
        auth.restore_token(token_data)
        client = DukeEnergy(auth)
        accounts = await client.get_accounts(fresh=True)
        duke_account_number, _ = select_duke_account(accounts, configured_account_number)
        meters = await client.get_meters(fresh=True)
        selected_meters = select_duke_electric_meters(meters, duke_account_number)
        for meter in selected_meters:
            usage = await client.get_energy_usage(
                str(meter["serialNum"]),
                "HOURLY",
                "DAY",
                start_date,
                end_date,
                include_temperature=False,
            )
            merge_duke_meter_usage(readings_by_epoch, usage.get("data") or {}, duke_timezone)
        refreshed_tokens = auth.token or token_data

    readings = {reading_time: energy for reading_time, energy in readings_by_epoch.values()}
    return {
        "frame": build_duke_usage_frame(readings),
        "secret_payload": serialize_duke_oauth_secret(refreshed_tokens, duke_account_number),
        "duke_account_number": duke_account_number,
        "meter_count": len(selected_meters),
        "start_date": start_date,
        "end_date": end_date,
    }


def fetch_duke_usage(connection: dict[str, object]) -> dict[str, object]:
    return asyncio.run(fetch_duke_usage_async(connection))


def sync_duke_oauth_connection(connection: dict[str, object]) -> dict[str, object]:
    fetched = fetch_duke_usage(connection)
    update_duke_oauth_connection_secret(connection, str(fetched["secret_payload"]))
    frame = fetched["frame"]
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return {
            "path": f"duke-api://connection/{int(connection['id'])}",
            "imported": False,
            "interval_count": 0,
            "added_count": 0,
            "already_present_count": 0,
            "conflicts_skipped_count": 0,
            "account_number": connection["account_number"],
            "adapter_id": "duke_oauth",
            "adapter_name": "Duke automatic connection",
        }
    end_date = fetched["end_date"]
    source_path = f"duke-api://connection/{int(connection['id'])}"
    return import_interval_frame_to_db(
        frame,
        source_path=source_path,
        account_number=str(connection["account_number"]),
        energy_company=str(connection["provider_name"]),
        modified_time=end_date.timestamp(),
        adapter_id="duke_oauth",
        adapter_name="Duke automatic connection",
        connection_guard=connection,
    )


UTILITY_EXPORT_MAX_BYTES = int(os.environ.get("POWER_UTILITY_EXPORT_MAX_BYTES", str(50 * 1024 * 1024)))
UTILITY_EXPORT_BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain", "metadata", "metadata.google.internal"}


def utility_export_allowed_hosts() -> set[str]:
    raw = os.environ.get("POWER_UTILITY_EXPORT_HOSTS", "")
    return {item.strip().lower().rstrip(".") for item in raw.split(",") if item.strip()}


def is_public_ip_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        embedded = address.ipv4_mapped
        if embedded is None and (
            address in ipaddress.ip_network("64:ff9b::/96")  # NAT64 well-known prefix
            or address in ipaddress.ip_network("::/96")  # IPv4-compatible (deprecated)
        ):
            embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        if embedded is None and address in ipaddress.ip_network("64:ff9b:1::/48"):
            return False  # local-use NAT64 prefix
        if embedded is not None:
            address = embedded
    return address.is_global and not address.is_multicast


def validate_utility_export_url(url: str) -> str:
    """Check that a customer-supplied export URL is an https address on a public host.

    This runs when the connection is saved and again right before every fetch. The
    connected socket's peer address is also checked during the fetch, so a DNS answer
    that changes between the check and the connection still cannot reach a private
    network address such as the cloud metadata service.
    """
    candidate = str(url or "").strip()
    parts = urlsplit(candidate)
    if parts.scheme.lower() != "https":
        raise ValueError("The utility export URL must start with https://.")
    if parts.username or parts.password:
        raise ValueError("Remove the user name and password from the utility export URL.")
    hostname = (parts.hostname or "").lower().rstrip(".")
    if not hostname:
        raise ValueError("Add a valid utility export URL.")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("Add a valid utility export URL.") from exc
    if port not in (None, 443):
        raise ValueError("The utility export URL must use the standard https port.")
    if hostname in UTILITY_EXPORT_BLOCKED_HOSTNAMES or hostname.endswith((".localhost", ".internal", ".local")):
        raise ValueError("That utility export URL points to a private address.")
    try:
        ipaddress.ip_address(hostname.strip("[]"))
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False
    if is_ip_literal and not is_public_ip_address(hostname.strip("[]")):
        raise ValueError("That utility export URL points to a private address.")
    allowed_hosts = utility_export_allowed_hosts()
    if allowed_hosts and not any(hostname == host or hostname.endswith(f".{host}") for host in allowed_hosts):
        raise ValueError("That utility export host is not on the approved list.")
    return candidate


def resolve_public_utility_host(hostname: str) -> None:
    try:
        records = socket.getaddrinfo(hostname, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ValueError("The utility export host could not be found.") from exc
    addresses = {record[4][0] for record in records}
    if not addresses or not all(is_public_ip_address(address) for address in addresses):
        raise ValueError("That utility export URL points to a private address.")


class _PublicOnlyHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        peer_address = self.sock.getpeername()[0]
        if not is_public_ip_address(peer_address):
            self.sock.close()
            raise ValueError("That utility export URL points to a private address.")


class _PublicOnlyHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PublicOnlyHTTPSConnection, req, context=self._context)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("The utility export URL redirected to another address. Use the final export URL.")


def build_utility_export_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler(), _PublicOnlyHTTPSHandler())


def fetch_utility_connection_export(connection: dict[str, object]) -> dict[str, object]:
    access_identifier = str(connection.get("access_identifier") or "").strip()
    access_secret = str(connection.get("access_secret") or "").strip()
    if not access_identifier.lower().startswith(("http://", "https://")):
        raise ValueError("Add the utility export URL before syncing this connection.")
    access_identifier = validate_utility_export_url(access_identifier)
    resolve_public_utility_host((urlsplit(access_identifier).hostname or "").strip("[]"))
    request_headers = {
        "Accept": "application/xml,text/xml,text/csv,*/*",
        "Authorization": f"Bearer {access_secret}",
        "X-API-Key": access_secret,
    }
    request_obj = Request(access_identifier, headers=request_headers)
    with build_utility_export_opener().open(request_obj, timeout=30) as response:
        content = response.read(UTILITY_EXPORT_MAX_BYTES + 1)
    if len(content) > UTILITY_EXPORT_MAX_BYTES:
        raise ValueError("The utility export is larger than this connection allows.")
    filename = Path(unquote(urlsplit(access_identifier).path)).name or "utility-history.xml"
    return {"filename": filename, "content": content}


def clean_sync_error(error: Exception | str, max_length: int = 240) -> str:
    message = str(error).strip()
    if not message and isinstance(error, Exception):
        message = error.__class__.__name__
    if len(message) <= max_length:
        return message
    return f"{message[: max_length - 1].rstrip()}..."


def record_utility_connection_sync_success(connection: dict[str, object]) -> str:
    sync_time = timestamp_now()
    with get_db_connection() as conn:
        row = lock_authorized_utility_connection(conn, str(connection["account_number"]), connection)
        conn.execute("""UPDATE utility_connections
            SET status = ?, last_sync_at = ?, last_sync_status = ?, last_sync_error = ?,
                last_sync_attempt_at = ?, updated_at = ? WHERE account_id = ? AND id = ?""",
            ("Synced", sync_time, "success", None, sync_time, sync_time, row["account_id"], connection["id"]))
    return sync_time


def record_utility_connection_sync_failure(connection: dict[str, object], error: Exception | str) -> str:
    sync_time = timestamp_now()
    try:
        with get_db_connection() as conn:
            row = lock_authorized_utility_connection(conn, str(connection["account_number"]), connection)
            conn.execute("""UPDATE utility_connections
                SET status = ?, last_sync_status = ?, last_sync_error = ?,
                    last_sync_attempt_at = ?, updated_at = ? WHERE account_id = ? AND id = ?""",
                ("Sync failed", "failed", clean_sync_error(error), sync_time, sync_time, row["account_id"], connection["id"]))
    except UtilityConnectionChanged:
        pass  # Keep withdrawn, deleted and replacement connections untouched.
    return sync_time


def sync_utility_connection(account_number: str | None, connection_id: int) -> dict[str, object]:
    ensure_data_dirs()
    if not account_has_active_data_authorization(account_number):
        raise ValueError("Customer authorization is required before utility data can be synced.")
    connection = load_utility_connection_for_sync(account_number, connection_id)
    try:
        with get_db_connection() as conn:
            lock_authorized_utility_connection(conn, account_number, connection)
        if connection["access_method"] == DUKE_OAUTH_ACCESS_METHOD:
            imported = sync_duke_oauth_connection(connection)
        elif connection["access_method"] == national_grid.METHOD:
            imported = national_grid.sync(sys.modules[__name__], connection)
        elif connection["access_method"] == xcel.METHOD:
            imported = xcel.sync(sys.modules[__name__], connection)
        elif connection["access_method"] == coned_oru.METHOD:
            imported = coned_oru.sync(sys.modules[__name__], connection)
        else:
            exported = fetch_utility_connection_export(connection)
            filename = secure_filename(str(exported.get("filename") or "utility-history.xml")) or "utility-history.xml"
            if Path(filename).suffix.lower() not in ALLOWED_SUFFIXES:
                filename = f"{Path(filename).stem or 'utility-history'}.xml"
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            destination = INPUT_DIR / f"utility-sync-{connection_id}-{timestamp}-{uuid4().hex[:16]}-{filename}"
            content = exported.get("content") or b""
            if isinstance(content, str):
                content = content.encode("utf-8")
            # Exclusive creation means cleanup can remove only this attempt's file.
            download = destination.open("xb")
            try:
                with download:
                    download.write(content)
            except Exception:
                destination.unlink(missing_ok=True)
                raise
            try:
                imported = import_interval_file_to_db(destination, account_number=connection["account_number"],
                                                      connection_guard=connection)
            except Exception:
                destination.unlink(missing_ok=True)
                raise
        sync_time = record_utility_connection_sync_success(connection)
    except Exception as exc:
        try:
            record_utility_connection_sync_failure(connection, exc)
        except Exception as record_exc:
            log_handled_exception("utility.connection_sync_failure_record_failed", record_exc)
        raise
    return {**imported, "status": "Synced", "last_sync_at": sync_time}


def run_scheduled_utility_sync(account_number: str | None = None) -> dict[str, object]:
    ensure_database()
    with get_db_connection() as conn:
        conn.execute("DELETE FROM xcel_oauth_states WHERE expires_at < ?", (int(time.time()),))
        conn.execute("DELETE FROM coned_oru_oauth_states WHERE expires_at < ?", (int(time.time()),))
        conn.commit()
    connections = list_saved_utility_connections_for_sync(account_number=account_number)
    results: list[dict[str, object]] = []
    for connection in connections:
        connection_id = int(connection["id"])
        connection_account = str(connection["account_number"])
        result: dict[str, object] = {
            "id": connection_id,
            "account_number": connection_account,
            "provider_name": connection["provider_name"],
            "connection_label": connection["connection_label"],
        }
        try:
            synced = sync_utility_connection(connection_account, connection_id)
        except Exception as exc:
            attempt_at = timestamp_now()
            results.append(
                {
                    **result,
                    "success": False,
                    "error": clean_sync_error(exc),
                    "last_sync_attempt_at": attempt_at,
                }
            )
            continue
        results.append(
            {
                **result,
                "success": True,
                "interval_count": synced.get("interval_count", 0),
                "last_sync_at": synced.get("last_sync_at"),
                "last_sync_attempt_at": synced.get("last_sync_at"),
            }
        )
    succeeded = sum(1 for result in results if result["success"])
    failed = len(results) - succeeded
    return {
        "account_number": normalize_account_number(account_number) if account_number else None,
        "total": len(results),
        "succeeded": succeeded,
        "failed": failed,
        "connections": results,
    }


def delete_utility_connection(account_number: str | None, connection_id: int) -> None:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        conn.execute(
            "DELETE FROM utility_connections WHERE account_id = ? AND id = ?",
            (account["id"], int(connection_id)),
        )
        conn.commit()


def clean_optional_text(value: str | None) -> str | None:
    normalized = (value or "").strip()
    return normalized or None


def clean_form_text(
    value: str | None,
    field_label: str,
    *,
    max_length: int,
    required: bool = False,
) -> str | None:
    """Validate a browser text field again before it reaches persistent state."""
    normalized = clean_optional_text(value)
    if normalized is None:
        if required:
            raise ValueError(f"Enter the {field_label}.")
        return None
    if len(normalized) > max_length:
        raise ValueError(f"Keep the {field_label} under {max_length} characters.")
    if any(ord(character) < 32 or ord(character) == 127 for character in normalized):
        raise ValueError(f"Enter a valid {field_label}.")
    return normalized


SUPPORTED_TIMEZONES = (
    ("America/New_York", "Eastern"),
    ("America/Chicago", "Central"),
    ("America/Denver", "Mountain"),
    ("America/Phoenix", "Mountain, Arizona (no daylight saving)"),
    ("America/Los_Angeles", "Pacific"),
    ("America/Anchorage", "Alaska"),
    ("Pacific/Honolulu", "Hawaii"),
    ("America/Puerto_Rico", "Atlantic (Puerto Rico)"),
)


def clean_number(
    value: object,
    field_label: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    integer: bool = False,
    default: float | int | None = None,
) -> float | int:
    """Read a browser or API number: it must be a finite number in range, never NaN or infinity."""
    if isinstance(value, bool):
        raise ValueError(f"Enter a number for the {field_label}.")
    text = "" if value is None else str(value).strip()
    if not text:
        if default is not None:
            return default
        raise ValueError(f"Enter the {field_label}.")
    try:
        number = float(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Enter a number for the {field_label}.") from exc
    if not math.isfinite(number):
        raise ValueError(f"Enter a number for the {field_label}.")
    if integer:
        if not number.is_integer():
            raise ValueError(f"Enter a whole number for the {field_label}.")
        number = int(number)
    if minimum is not None and number < minimum:
        raise ValueError(f"The {field_label} must be at least {minimum:g}.")
    if maximum is not None and number > maximum:
        raise ValueError(f"The {field_label} must be no more than {maximum:g}.")
    return number


def clean_time_of_day(value: object, field_label: str, *, default: str | None = None) -> str:
    text = "" if value is None else str(value).strip()
    if not text and default is not None:
        return default
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?", text)
    if not match:
        raise ValueError(f"Enter the {field_label} as a time, like 02:00.")
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def clean_timezone(value: object) -> str:
    text = "" if value is None else str(value).strip()
    if not text:
        return DEFAULT_TZ
    allowed = {zone for zone, _ in SUPPORTED_TIMEZONES} | {DEFAULT_TZ}
    if text not in allowed:
        raise ValueError("Choose a time zone from the list.")
    return text


def clean_choice(value: object, field_label: str, choices, *, default: str | None = None) -> str:
    text = "" if value is None else str(value).strip()
    if not text and default is not None:
        return default
    allowed = {str(choice) for choice in choices}
    if text not in allowed:
        raise ValueError(f"Choose a {field_label} from the list.")
    return text


def clean_optional_iso_date(value: object, field_label: str) -> str | None:
    text = "" if value is None else str(value).strip()
    if not text:
        return None
    try:
        return ddate.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ValueError(f"Choose a valid {field_label}.") from exc


def clean_note_date(value: str | None) -> str:
    normalized = clean_optional_text(value)
    if not normalized:
        return ddate.today().isoformat()
    try:
        return ddate.fromisoformat(normalized).isoformat()
    except ValueError as exc:
        raise ValueError("Choose a valid note date.") from exc


def clean_note_body(value: str | None) -> str:
    normalized = clean_optional_text(value)
    if not normalized:
        raise ValueError("Enter a note.")
    if len(normalized) > 2000:
        raise ValueError("Keep notes under 2000 characters.")
    return normalized


def form_checkbox_checked(value: object) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def clean_optional_int(value: str | int | None, field_label: str) -> int | None:
    if value is None:
        return None
    normalized = str(value).strip()
    if not normalized:
        return None
    try:
        return int(normalized)
    except ValueError as exc:
        raise ValueError(f"Enter a whole number for the {field_label}.") from exc


def clean_household_profile_values(
    form_like,
    *,
    require_address: bool = False,
    require_zip: bool = False,
) -> dict[str, object]:
    address = clean_form_text(form_like.get("address"), "service address", max_length=300)
    if require_address and not address:
        raise ValueError("Enter the electric service address.")
    zip_was_provided = "zip_code" in form_like
    zip_code = clean_zip_code(form_like.get("zip_code"), required=require_zip) if zip_was_provided else ""
    if require_zip and not zip_was_provided:
        raise ValueError("Enter the ZIP code for the service address.")
    occupant_count = clean_optional_int(form_like.get("occupant_count"), "occupancy")
    year_built = clean_optional_int(form_like.get("year_built"), "year built")
    square_footage = clean_optional_int(form_like.get("square_footage"), "square footage")
    if occupant_count is not None and not 0 <= occupant_count <= 100:
        raise ValueError("Choose an occupancy between 0 and 100.")
    if year_built is not None and not 1 <= year_built <= datetime.now().year + 1:
        raise ValueError("Choose a valid year built.")
    if square_footage is not None and not 0 <= square_footage <= 1_000_000:
        raise ValueError("Choose square footage between 0 and 1,000,000.")
    return {
        "address": address,
        "zip_was_provided": zip_was_provided,
        "zip_code": zip_code,
        "occupant_count": occupant_count,
        "year_built": year_built,
        "square_footage": square_footage,
        "heating_system": clean_form_text(form_like.get("heating_system"), "heating system", max_length=120),
        "cooling_system": clean_form_text(form_like.get("cooling_system"), "cooling system", max_length=120),
        "water_heater": clean_form_text(form_like.get("water_heater"), "water heater", max_length=120),
        "notes": clean_form_text(form_like.get("notes"), "house notes", max_length=home_profile.ABOUT_LIMIT),
    }


def serialize_household_profile_row(row: sqlite3.Row | None) -> dict[str, object]:
    if row is None:
        return {
            "address": "",
            "zip_code": "",
            "jurisdiction_code": "",
            "occupant_count": None,
            "year_built": None,
            "square_footage": None,
            "heating_system": "",
            "cooling_system": "",
            "water_heater": "",
            "notes": "",
            "latitude": None,
            "longitude": None,
            "weather_location": "",
        }

    mapping = dict(row)
    return {
        "address": mapping.get("address") or "",
        "zip_code": mapping.get("zip_code") or "",
        "jurisdiction_code": mapping.get("jurisdiction_code") or "",
        "occupant_count": mapping.get("occupant_count"),
        "year_built": mapping.get("year_built"),
        "square_footage": mapping.get("square_footage"),
        "heating_system": mapping.get("heating_system") or "",
        "cooling_system": mapping.get("cooling_system") or "",
        "water_heater": mapping.get("water_heater") or "",
        "notes": mapping.get("notes") or "",
        "latitude": mapping.get("latitude"),
        "longitude": mapping.get("longitude"),
        "weather_location": mapping.get("weather_location") or "",
    }


def load_household_profile(account_number: str | None = None) -> dict[str, object]:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        row = conn.execute(
            """
            SELECT
                address,
                zip_code,
                occupant_count,
                year_built,
                square_footage,
                heating_system,
                cooling_system,
                water_heater,
                notes,
                latitude,
                longitude,
                weather_location,
                jurisdiction_code
            FROM household_profiles
            WHERE account_id = ?
            """,
            (account["id"],),
        ).fetchone()
    return serialize_household_profile_row(row)


def save_household_profile(account_number: str | None, form_like) -> dict[str, object]:
    values = clean_household_profile_values(form_like)
    address = values["address"]
    zip_was_provided = bool(values["zip_was_provided"])
    zip_code = str(values["zip_code"])

    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        existing = conn.execute(
            """
            SELECT address, zip_code, latitude, longitude, weather_location, jurisdiction_code
            FROM household_profiles
            WHERE account_id = ?
            """,
            (account["id"],),
        ).fetchone()
        existing_address = None if existing is None else (existing["address"] or None)
        if not zip_was_provided and existing is not None:
            zip_code = existing["zip_code"] or ""
        latitude = None if existing is None else existing["latitude"]
        longitude = None if existing is None else existing["longitude"]
        weather_location = None if existing is None else existing["weather_location"]
        jurisdiction_code = infer_jurisdiction_code(address, account.get("energy_company"))
        if not jurisdiction_code and existing is not None:
            jurisdiction_code = existing["jurisdiction_code"] or None
        existing_zip = "" if existing is None else (existing["zip_code"] or "")
        if existing_address != address or existing_zip != (zip_code or ""):
            # The place changed, so the saved map position no longer describes it.
            latitude = None
            longitude = None
            weather_location = None
        conn.execute(
            """
            INSERT INTO household_profiles (
                account_id, address, zip_code, jurisdiction_code, occupant_count, year_built, square_footage,
                heating_system, cooling_system, water_heater, notes, latitude, longitude, weather_location, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                address = excluded.address,
                zip_code = excluded.zip_code,
                jurisdiction_code = excluded.jurisdiction_code,
                occupant_count = excluded.occupant_count,
                year_built = excluded.year_built,
                square_footage = excluded.square_footage,
                heating_system = excluded.heating_system,
                cooling_system = excluded.cooling_system,
                water_heater = excluded.water_heater,
                notes = excluded.notes,
                latitude = excluded.latitude,
                longitude = excluded.longitude,
                weather_location = excluded.weather_location,
                updated_at = excluded.updated_at
            """,
            (
                account["id"],
                address,
                zip_code,
                jurisdiction_code,
                values["occupant_count"],
                values["year_built"],
                values["square_footage"],
                values["heating_system"],
                values["cooling_system"],
                values["water_heater"],
                values["notes"],
                latitude,
                longitude,
                weather_location,
                timestamp_now(),
            ),
        )
        conn.commit()

    return load_household_profile(account_number)


def record_signup_events(customer_user: dict[str, object], account: dict[str, object], billing: dict[str, object]) -> None:
    record_audit_event(
        "customer.signup",
        actor_type="customer",
        actor_id=int(customer_user["id"]),
        account_number=str(account["account_number"]),
        target_type="customer_user",
        target_id=customer_user["id"],
        metadata={
            "plan_id": str(billing["plan_id"]),
            "terms_version": CURRENT_TERMS_VERSION,
            "privacy_version": CURRENT_PRIVACY_VERSION,
            "utility_authorization_version": CURRENT_UTILITY_AUTHORIZATION_VERSION,
        },
    )
    record_audit_event(
        "customer.policy_accepted",
        actor_type="customer",
        actor_id=int(customer_user["id"]),
        account_number=str(account["account_number"]),
        target_type="policy_acceptance",
        target_id=f"{CURRENT_TERMS_VERSION}:{CURRENT_PRIVACY_VERSION}",
        metadata={
            "terms_version": CURRENT_TERMS_VERSION,
            "privacy_version": CURRENT_PRIVACY_VERSION,
        },
    )
    signup_authorization = get_customer_account_data_authorization(
        str(account["account_number"]),
        int(customer_user["id"]),
    )
    if signup_authorization is None:
        raise RuntimeError("The utility data permission record could not be confirmed.")
    record_audit_event(
        "utility.authorization_granted",
        actor_type="customer",
        actor_id=int(customer_user["id"]),
        account_number=str(account["account_number"]),
        target_type="account_data_authorization",
        target_id=signup_authorization["id"],
        metadata={
            "authorization_version": CURRENT_UTILITY_AUTHORIZATION_VERSION,
            "authorization_scope": UTILITY_AUTHORIZATION_SCOPE,
        },
    )


def check_customer_signup(
    *,
    email: str,
    account_number: str | None,
    energy_company: str,
    meter_value: str | None,
    household_form,
    plan_id: str | None,
    authenticated_customer_user_id: int | None = None,
) -> None:
    """Run the sign-up checks without writing anything."""
    normalized_email = clean_email(email)
    normalized_account_number = clean_account_number(account_number)
    if not clean_energy_company(energy_company):
        raise ValueError("Enter the service address so we can identify the energy company.")
    clean_meter_value(meter_value)
    get_billing_plan(plan_id)
    clean_household_profile_values(household_form, require_address=True, require_zip=True)
    with get_db_connection() as conn:
        existing_user = conn.execute(
            "SELECT id, is_active FROM customer_users WHERE email = ?",
            (normalized_email,),
        ).fetchone()
        if existing_user is not None and (
            authenticated_customer_user_id != int(existing_user["id"])
            or not bool(existing_user["is_active"])
        ):
            raise ValueError("Sign in with your email link before adding another electric account.")
        if conn.execute(
            "SELECT id FROM accounts WHERE account_number = ?",
            (normalized_account_number,),
        ).fetchone() is not None:
            raise ValueError("That electric account is already registered. Sign in or contact support for access.")


def create_customer_signup(
    *,
    email: str,
    full_name: str,
    password: str | None = None,
    account_number: str | None,
    energy_company: str,
    plan_id: str | None,
    household_form,
    accept_policies: bool,
    confirm_account_authority: bool,
    evidence_remote_hash: str | None = None,
    evidence_user_agent_hash: str | None = None,
    meter_value: str | None = None,
    authenticated_customer_user_id: int | None = None,
    accepted_at: str | None = None,
    pending_signup_reference: str | None = None,
) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    normalized_email = clean_email(email)
    normalized_name = clean_form_text(full_name, "name", max_length=120, required=True)
    if not accept_policies:
        raise ValueError("Agree to the Terms and Privacy Notice to create an account.")
    if not confirm_account_authority:
        raise ValueError("Confirm that you are allowed to manage this electric account.")
    normalized_account_number = clean_account_number(account_number)
    normalized_energy_company = clean_energy_company(energy_company)
    if not normalized_energy_company:
        raise ValueError("Enter the service address so we can identify the energy company.")
    normalized_meter_value = clean_meter_value(meter_value)
    plan = get_billing_plan(plan_id)
    profile = clean_household_profile_values(
        household_form,
        require_address=True,
        require_zip=True,
    )
    timestamp = timestamp_now()
    email_verified_at = None if email_verification_required() else timestamp

    with get_db_connection() as conn:
        existing_user = conn.execute(
            "SELECT id, email, full_name, is_active, email_verified_at, auth_version, last_login_at FROM customer_users WHERE email = ?",
            (normalized_email,),
        ).fetchone()
        if existing_user is not None and (
            authenticated_customer_user_id != int(existing_user["id"])
            or not bool(existing_user["is_active"])
        ):
            raise ValueError("Sign in with your email link before adding another electric account.")
        existing_account = conn.execute(
            "SELECT id FROM accounts WHERE account_number = ?",
            (normalized_account_number,),
        ).fetchone()
        if existing_account is not None:
            raise ValueError("That electric account is already registered. Sign in or contact support for access.")

        if existing_user is None:
            conn.execute(
                """
                INSERT INTO customer_users (
                    email, full_name, password_hash, is_active, email_verified_at, auth_version,
                    created_at, updated_at, last_login_at
                )
                VALUES (?, ?, '', 1, ?, 1, ?, ?, NULL)
                """,
                (normalized_email, normalized_name, email_verified_at, timestamp, timestamp),
            )
            customer_row = conn.execute(
                """
                SELECT id, email, full_name, is_active, email_verified_at, auth_version, last_login_at
                FROM customer_users
                WHERE email = ?
                """,
                (normalized_email,),
            ).fetchone()
        else:
            customer_row = existing_user
        customer_user = serialize_customer_user_row(customer_row) or {}
        account = get_or_create_account(
            conn,
            normalized_account_number,
            display_name=normalized_name,
            energy_company=normalized_energy_company,
            meter_value=normalized_meter_value,
        )
        conn.execute(
            """
            INSERT INTO household_profiles (
                account_id, address, zip_code, jurisdiction_code, occupant_count, year_built, square_footage,
                heating_system, cooling_system, water_heater, notes,
                latitude, longitude, weather_location, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?)
            """,
            (
                account["id"],
                profile["address"],
                profile["zip_code"],
                infer_jurisdiction_code(profile["address"], normalized_energy_company),
                profile["occupant_count"],
                profile["year_built"],
                profile["square_footage"],
                profile["heating_system"],
                profile["cooling_system"],
                profile["water_heater"],
                profile["notes"],
                timestamp,
            ),
        )
        conn.execute(
            """
            INSERT INTO account_access_emails (
                account_id, email, full_name, access_level, created_at, updated_at
            )
            VALUES (?, ?, ?, 'Manager', ?, ?)
            """,
            (account["id"], normalized_email, normalized_name, timestamp, timestamp),
        )
        record_customer_policy_acceptance(
            conn,
            int(customer_user["id"]),
            accepted_at=accepted_at or timestamp,
            remote_hash=evidence_remote_hash,
            user_agent_hash=evidence_user_agent_hash,
        )
        create_account_data_authorization(
            conn,
            account_id=int(account["id"]),
            customer_user_id=int(customer_user["id"]),
            granted_at=accepted_at or timestamp,
            remote_hash=evidence_remote_hash,
            user_agent_hash=evidence_user_agent_hash,
        )
        conn.execute(
            """
            INSERT INTO customer_billing (
                account_id, customer_user_id, plan_id, subscription_status, created_at, updated_at
            )
            VALUES (?, ?, ?, 'not_started', ?, ?)
            """,
            (account["id"], customer_user["id"], plan["id"], timestamp, timestamp),
        )
        billing_row = conn.execute(
            "SELECT * FROM customer_billing WHERE account_id = ?",
            (account["id"],),
        ).fetchone()
        if pending_signup_reference:
            # Same transaction as the account itself, so a paid sign-up can never create two accounts.
            conn.execute(
                "UPDATE pending_signups SET customer_user_id = ?, account_id = ?, updated_at = ? WHERE reference = ?",
                (customer_user["id"], account["id"], timestamp, pending_signup_reference),
            )

    return customer_user, account, serialize_customer_billing_row(billing_row, int(customer_user["id"]), int(account["id"]))


def fetch_json(url: str) -> dict[str, object]:
    with urlopen(url, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_public_json(url: str):
    """Read JSON from a government open-data service, saying who is asking as those services require."""
    contact = (os.getenv("POWER_WEATHER_CONTACT") or "support@homeenergywatch.com").strip()
    request = Request(url, headers={"User-Agent": f"(homeenergywatch.com, {contact})", "Accept": "application/geo+json, application/json"})
    with urlopen(request, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))


def geocode_electric_service_location(zip_code: str, address: str | None = None) -> dict[str, object] | None:
    """Find the service location anywhere in the United States."""
    normalized_zip = clean_zip_code(zip_code, required=True)
    address_text = clean_optional_text(address)
    search_text = ", ".join(part for part in (address_text, normalized_zip, "USA") if part)
    params = urlencode(
        {
            "SingleLine": search_text,
            "f": "json",
            "outFields": "Match_addr,Addr_type,Postal,Region,Country",
            "maxLocations": 5,
            "countryCode": "USA",
        }
    )
    payload = fetch_json(f"{ARCGIS_GEOCODER_URL}?{params}")
    for candidate in payload.get("candidates") or []:
        if float(candidate.get("score") or 0) < 80:
            continue
        attributes = candidate.get("attributes") or {}
        region = str(attributes.get("Region") or "").strip()
        match_address = str(candidate.get("address") or attributes.get("Match_addr") or "")
        country = str(attributes.get("Country") or "USA").strip().upper()
        if country not in {"USA", "US"}:
            continue
        postal = str(attributes.get("Postal") or "").strip()
        if postal and not postal.startswith(normalized_zip):
            continue
        location = candidate.get("location") or {}
        if location.get("x") is None or location.get("y") is None:
            continue
        return {
            "longitude": float(location["x"]),
            "latitude": float(location["y"]),
            "match_address": match_address,
            "in_north_carolina": region.lower() in {"nc", "north carolina"} or "north carolina" in match_address.lower(),
        }
    return None


# Legal names in the national territory map -> the names customers pick from our list.
NATIONAL_ENERGY_COMPANY_PATTERNS = (
    ("COMMONWEALTH EDISON", "ComEd"),
    ("CONSOLIDATED EDISON", "Con Edison"),
    ("PUBLIC SERVICE CO OF COLORADO", "Xcel Energy"),
    ("NORTHERN STATES POWER", "Xcel Energy"),
    ("SOUTHWESTERN PUBLIC SERVICE", "Xcel Energy"),
    ("PACIFIC GAS & ELECTRIC", "Pacific Gas & Electric"),
    ("SOUTHERN CALIFORNIA EDISON", "Southern California Edison"),
    ("SAN DIEGO GAS & ELECTRIC", "San Diego Gas & Electric"),
    ("PECO ENERGY", "PECO"),
    ("POTOMAC ELECTRIC POWER", "Pepco"),
    ("DELMARVA POWER", "Delmarva Power"),
    ("ATLANTIC CITY ELECTRIC", "Atlantic City Electric"),
    ("NEW YORK STATE ELEC", "NYSEG"),
    ("ROCHESTER GAS & ELEC", "RG&E"),
    ("CENTRAL HUDSON", "Central Hudson"),
    ("CENTRAL MAINE POWER", "Central Maine Power"),
    ("HAWAIIAN ELECTRIC", "Hawaiian Electric"),
    ("KENTUCKY UTILITIES", "Kentucky Utilities"),
    ("LOUISVILLE GAS & ELECTRIC", "Louisville Gas & Electric"),
    ("ORANGE & ROCKLAND", "Orange & Rockland"),
    ("LONG ISLAND POWER", "PSEG Long Island"),
    ("SOUTHWESTERN ELECTRIC POWER", "SWEPCO"),
    ("UNITED ILLUMINATING", "United Illuminating"),
    ("NIAGARA MOHAWK", "National Grid"),
    ("MASSACHUSETTS ELECTRIC", "National Grid"),
    ("DUKE ENERGY", "Duke Energy"),
)
NATIONAL_HOLDING_COMPANY_BRANDS = {"XCEL ENERGY": "Xcel Energy", "XCEL ENERGY INC": "Xcel Energy"}
# Wholesale-only or federal entities overlap service maps but do not bill homes.
NATIONAL_TERRITORY_SKIP_TYPES = {"FEDERAL"}


def tidy_utility_name(raw_name: str) -> str:
    cleaned = re.sub(r"\s+-\s+\([A-Z]{2}\)$", "", (raw_name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned.isupper():
        return cleaned
    words = []
    for word in cleaned.title().split(" "):
        upper = word.upper()
        if upper in {"OF", "AND", "THE"} and words:
            words.append(word.lower())
        elif upper in {"EMC", "LLC", "REA", "PUD", "TVA", "II"} or re.fullmatch(r"[A-Z]&[A-Z]", upper):
            words.append(upper)
        else:
            words.append(word)
    return " ".join(words)


def national_energy_company_name(attributes: dict[str, object], layer: dict[str, object]) -> tuple[str, bool]:
    """The name customers know, and whether it is one of the companies on our list."""
    utility_id = attributes.get(layer["utility_id_field"])
    raw_name = str(attributes.get(layer["owner_field"]) or "").strip()
    listed = {company.lower(): company for company in list_energy_companies()}
    canonical = canonical_energy_company_name(raw_name, utility_id)
    if canonical.lower() in listed:
        return listed[canonical.lower()], True
    upper_name = re.sub(r"\s+AND\s+", " & ", raw_name.upper())
    for pattern, brand in NATIONAL_ENERGY_COMPANY_PATTERNS:
        if pattern in upper_name and brand.lower() in listed:
            return listed[brand.lower()], True
    holding = str(attributes.get(layer["holding_company_field"]) or "").strip().upper()
    brand = NATIONAL_HOLDING_COMPANY_BRANDS.get(holding)
    if brand and brand.lower() in listed:
        return listed[brand.lower()], True
    return tidy_utility_name(raw_name), False


def pick_national_energy_company(candidates: list[dict[str, object]]) -> dict[str, object] | None:
    """Service maps overlap by county, so pick the one company most homes there use, if there is one."""
    if len(candidates) == 1:
        return candidates[0]
    listed = {str(c["energy_company"]).lower() for c in candidates if c["listed"]}
    if len(listed) == 1:
        return next(c for c in candidates if c["listed"])
    investor_owned = [c for c in candidates if c["type"] == "INVESTOR OWNED"]
    if len(investor_owned) == 1:
        return investor_owned[0]
    return None


def lookup_energy_company_by_zip(zip_code: str, address: str | None = None) -> dict[str, object]:
    normalized_zip = clean_zip_code(zip_code, required=True)
    location = geocode_electric_service_location(normalized_zip, address)
    if location is None:
        raise ValueError("We could not find that ZIP code. Check it, or choose your electric company from the list.")

    if not location.get("in_north_carolina"):
        return lookup_energy_company_nationally(normalized_zip, address, location)

    matches: dict[tuple[str, str], dict[str, object]] = {}
    for layer in NC_ELECTRIC_SERVICE_LAYERS:
        params = urlencode(
            {
                "geometry": f"{location['longitude']},{location['latitude']}",
                "geometryType": "esriGeometryPoint",
                "inSR": 4326,
                "spatialRel": "esriSpatialRelIntersects",
                "outFields": "*",
                "returnGeometry": "false",
                "f": "json",
            }
        )
        payload = fetch_json(f"{layer['url']}?{params}")
        if payload.get("error"):
            raise ValueError("The electric company lookup is unavailable right now. Please try again.")
        for feature in payload.get("features") or []:
            attributes = feature.get("attributes") or {}
            raw_name = str(attributes.get(layer["owner_field"]) or "").strip()
            utility_id = attributes.get(layer["utility_id_field"])
            if not raw_name:
                continue
            company_name = canonical_energy_company_name(raw_name, utility_id)
            normalized_id = ""
            if utility_id is not None:
                try:
                    normalized_id = str(int(float(str(utility_id))))
                except (TypeError, ValueError):
                    normalized_id = str(utility_id).strip()
            matches[(normalized_id, company_name.lower())] = {
                "energy_company": company_name,
                "eia_utility_id": normalized_id,
            }

    if not matches:
        raise ValueError("We couldn't match an electric company to that address. Choose yours from the list.")
    if len(matches) > 1:
        if not clean_optional_text(address):
            raise ValueError("More than one electric company serves that ZIP code. Add the street address, or choose your company from the list.")
        raise ValueError("That address is near the edge of two service areas. Choose your electric company from the list.")

    result = next(iter(matches.values()))
    return {
        **result,
        "zip_code": normalized_zip,
        "match_address": location["match_address"],
        "match_basis": "service address" if clean_optional_text(address) else "ZIP code",
        "candidates": [str(result["energy_company"])],
    }


def normalize_eia_utility_id(utility_id: object) -> str:
    if utility_id is None:
        return ""
    try:
        return str(int(float(str(utility_id))))
    except (TypeError, ValueError):
        return str(utility_id).strip()


def lookup_energy_company_nationally(normalized_zip: str, address: str | None, location: dict[str, object]) -> dict[str, object]:
    layer = US_ELECTRIC_SERVICE_LAYER
    params = urlencode(
        {
            "geometry": f"{location['longitude']},{location['latitude']}",
            "geometryType": "esriGeometryPoint",
            "inSR": 4326,
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "name,id,holding_co,type,state",
            "returnGeometry": "false",
            "f": "json",
        }
    )
    payload = fetch_json(f"{layer['url']}?{params}")
    if payload.get("error"):
        raise ValueError("The electric company lookup is unavailable right now. Please try again.")
    candidates: dict[str, dict[str, object]] = {}
    for feature in payload.get("features") or []:
        attributes = feature.get("attributes") or {}
        if not str(attributes.get(layer["owner_field"]) or "").strip():
            continue
        company_type = str(attributes.get("type") or "").strip().upper()
        if company_type in NATIONAL_TERRITORY_SKIP_TYPES:
            continue
        company_name, listed = national_energy_company_name(attributes, layer)
        candidates.setdefault(company_name.lower(), {
            "energy_company": company_name,
            "eia_utility_id": normalize_eia_utility_id(attributes.get(layer["utility_id_field"])),
            "listed": listed,
            "type": company_type,
        })
    if not candidates:
        raise ValueError("We couldn't match an electric company to that ZIP code. Choose yours from the list.")
    ordered = sorted(candidates.values(), key=lambda c: (not c["listed"], c["type"] != "INVESTOR OWNED", str(c["energy_company"]).lower()))
    picked = pick_national_energy_company(ordered)
    return {
        "energy_company": str(picked["energy_company"]) if picked else "",
        "eia_utility_id": str(picked["eia_utility_id"]) if picked else "",
        "zip_code": normalized_zip,
        "match_address": location["match_address"],
        "match_basis": "service address" if clean_optional_text(address) else "ZIP code",
        "candidates": [str(c["energy_company"]) for c in ordered][:12],
    }


def energy_company_from_lookup(match: dict[str, object]) -> str:
    company = str(match.get("energy_company") or "")
    if company:
        return company
    names = ", ".join(str(name) for name in (match.get("candidates") or [])[:6])
    raise ValueError(f"Several electric companies serve that area ({names}). Choose yours.")


def resolve_energy_company_for_form(
    form_like,
    *,
    existing_account: dict[str, object] | None = None,
    existing_profile: dict[str, object] | None = None,
    require_zip: bool = False,
) -> str:
    try:
        manual_energy_company = clean_selected_energy_company(
            form_like.get("energy_company"),
            allowed_current=(existing_account or {}).get("energy_company"),
        )
    except ValueError:
        # A company outside our list is fine when the territory lookup offered it for this ZIP code.
        manual_energy_company = lookup_candidate_energy_company(form_like)
    if manual_energy_company:
        return manual_energy_company
    zip_code = clean_zip_code(form_like.get("zip_code"), required=require_zip)
    if not zip_code:
        if existing_profile and existing_profile.get("zip_code"):
            zip_code = clean_zip_code(str(existing_profile.get("zip_code")), required=True)
            address = clean_optional_text(existing_profile.get("address"))
            return energy_company_from_lookup(lookup_energy_company_by_zip(zip_code, address))
        if existing_account and existing_account.get("energy_company"):
            return str(existing_account["energy_company"])
        raise ValueError("Enter the service ZIP code so we can identify the electric company.")

    address = clean_optional_text(form_like.get("address"))
    if (
        existing_account
        and existing_account.get("energy_company")
        and existing_profile
        and zip_code == existing_profile.get("zip_code")
        and (address or "") == (existing_profile.get("address") or "")
    ):
        return str(existing_account["energy_company"])
    return energy_company_from_lookup(lookup_energy_company_by_zip(zip_code, address))


def lookup_candidate_energy_company(form_like) -> str:
    chosen = clean_form_text(str(form_like.get("energy_company") or ""), "electric company", max_length=100)
    zip_code = clean_zip_code(form_like.get("zip_code"), required=False)
    if chosen and zip_code:
        try:
            match = lookup_energy_company_by_zip(zip_code, clean_optional_text(form_like.get("address")))
        except Exception:  # Lookup unavailable: fall back to the list-only rule.
            match = {}
        for candidate in match.get("candidates") or []:
            if str(candidate).lower() == chosen.lower():
                return str(candidate)
    raise ValueError("Choose your electric company from the list, or leave it blank to find it from your ZIP code.")


def save_household_weather_location(
    account_number: str | None,
    latitude: float,
    longitude: float,
    weather_location: str | None,
) -> dict[str, object]:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        conn.execute(
            """
            UPDATE household_profiles
            SET latitude = ?, longitude = ?, weather_location = ?, updated_at = ?
            WHERE account_id = ?
            """,
            (
                float(latitude),
                float(longitude),
                weather_location,
                timestamp_now(),
                account["id"],
            ),
        )
        conn.commit()
    return load_household_profile(account_number)


def resolve_household_weather_location(account_number: str | None) -> dict[str, object] | None:
    profile = load_household_profile(account_number)
    if profile["latitude"] is not None and profile["longitude"] is not None:
        return profile
    if not profile["address"] and not profile.get("zip_code"):
        return None

    resolved = weather_noaa.locate(sys.modules[__name__], profile.get("address") or "", profile.get("zip_code"))
    if resolved is None:
        return None
    if not resolved.get("save"):
        # Found by the map service whose free use does not allow keeping the answer: use it, do not store it.
        return {**profile, "latitude": float(resolved["latitude"]), "longitude": float(resolved["longitude"]),
                "weather_location": str(resolved["weather_location"])}
    return save_household_weather_location(
        account_number,
        latitude=float(resolved["latitude"]),
        longitude=float(resolved["longitude"]),
        weather_location=str(resolved["weather_location"]),
    )


def join_natural(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])}, and {items[-1]}"


def weather_value(summary: dict[str, object], key: str) -> float | None:
    value = summary.get(key)
    if value is None or pd.isna(value):
        return None
    return float(value)


def weather_metric_text(label: str, value: float | None, suffix: str) -> str | None:
    if value is None:
        return None
    return f"{label} {value:.1f}{suffix}"


def condition_suggests_storm(conditions: str) -> bool:
    normalized = conditions.lower()
    storm_terms = (
        "thunderstorm",
        "storm",
        "hail",
        "heavy rain",
        "rain shower",
        "freezing rain",
        "heavy snow",
        "snow shower",
    )
    return any(term in normalized for term in storm_terms)


def build_weather_context(weather: dict[str, object] | None) -> dict[str, object]:
    if not weather or not weather.get("available"):
        return {
            "available": False,
            "effect": "weather_unavailable",
            "signals": [],
            "summary": str((weather or {}).get("reason") or "Weather was not available for that day."),
            "location_name": (weather or {}).get("location_name"),
            "conditions": None,
            "high_temp_f": None,
            "low_temp_f": None,
            "high_apparent_f": None,
            "precipitation_in": None,
            "max_wind_mph": None,
        }

    summary = weather.get("summary") or {}
    if not isinstance(summary, dict):
        summary = {}
    conditions = str(summary.get("conditions") or "Weather")
    high_temp = round_value(weather_value(summary, "high_temp_f"), 1)
    low_temp = round_value(weather_value(summary, "low_temp_f"), 1)
    high_apparent = round_value(weather_value(summary, "high_apparent_f"), 1)
    precipitation = round_value(weather_value(summary, "precipitation_in"), 2)
    max_wind = round_value(weather_value(summary, "max_wind_mph"), 1)

    signals: list[str] = []
    phrases: list[str] = []
    if (
        (high_temp is not None and high_temp >= WEATHER_HEAT_HIGH_F)
        or (high_apparent is not None and high_apparent >= WEATHER_HEAT_APPARENT_F)
        or (low_temp is not None and low_temp >= WEATHER_HEAT_LOW_F)
    ):
        signals.append("unusual_heat")
        phrases.append("hot weather")
    if (
        (low_temp is not None and low_temp <= WEATHER_COLD_LOW_F)
        or (high_temp is not None and high_temp <= WEATHER_COLD_HIGH_F)
    ):
        signals.append("unusual_cold")
        phrases.append("cold weather")
    if (
        (precipitation is not None and precipitation >= WEATHER_STORM_PRECIP_IN)
        or (max_wind is not None and max_wind >= WEATHER_STORM_WIND_MPH)
        or condition_suggests_storm(conditions)
    ):
        signals.append("storm_conditions")
        phrases.append("storm conditions")

    metric_bits = [
        weather_metric_text("high", high_temp, " F"),
        weather_metric_text("feels like", high_apparent, " F"),
        weather_metric_text("low", low_temp, " F"),
        weather_metric_text("rain", precipitation, " in"),
        weather_metric_text("wind", max_wind, " mph"),
    ]
    metrics_text = "; ".join(bit for bit in metric_bits if bit)
    if signals:
        summary_text = f"{join_natural(phrases).capitalize()} could explain part of the overnight spike."
        if metrics_text:
            summary_text = f"{summary_text} {metrics_text}."
        effect = "plausible_explanation"
    else:
        summary_text = (
            "No unusual heat, cold, or storm signal appears in the available weather; "
            "that makes the spike stand out more."
        )
        if metrics_text:
            summary_text = f"{summary_text} {conditions}: {metrics_text}."
        effect = "makes_spike_stand_out"

    return {
        "available": True,
        "effect": effect,
        "signals": signals,
        "summary": summary_text,
        "location_name": weather.get("location_name"),
        "conditions": conditions,
        "high_temp_f": high_temp,
        "low_temp_f": low_temp,
        "high_apparent_f": high_apparent,
        "precipitation_in": precipitation,
        "max_wind_mph": max_wind,
    }


def weather_today(tz_name: str) -> ddate:
    """Today's date where the meter is, so "not yet" and "too recent" follow the customer's calendar."""
    try:
        return pd.Timestamp.now(tz=tz_name).date()
    except Exception:
        return datetime.now(timezone.utc).date()


def load_day_weather(account_number: str | None, weather_date: str | None, tz_name: str) -> dict[str, object]:
    """What the nearest official weather station recorded that day. See weather_noaa for the sources."""
    normalized_date = normalize_optional_date(weather_date)
    if normalized_date is None:
        return {"available": False, "reason": "Choose a day to load the weather."}
    today = weather_today(tz_name)
    weather_day = ddate.fromisoformat(normalized_date)
    if weather_day > today:
        return {"available": False, "reason": "That day has not happened yet, so there is no weather to show."}

    try:
        location = resolve_household_weather_location(account_number)
    except Exception as exc:
        log_handled_exception("weather.location_lookup_failed", exc)
        return {"available": False, "reason": "The service address could not be looked up right now. Try again in a few minutes."}
    if location is None:
        profile = load_household_profile(account_number)
        if profile.get("address") or profile.get("zip_code"):
            return {
                "available": False,
                "reason": "We could not find the saved service address on the map. Check the address and ZIP code in Account.",
            }
        return {"available": False, "reason": "Add the service address or ZIP code in Account to pull weather for that day."}
    latitude, longitude = float(location["latitude"]), float(location["longitude"])

    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        cached = conn.execute(
            "SELECT data_json, latitude, longitude FROM weather_daily_cache WHERE account_id = ? AND weather_date = ?",
            (account["id"], normalized_date),
        ).fetchone()
    if (
        cached is not None
        and round(float(cached["latitude"]), 4) == round(latitude, 4)
        and round(float(cached["longitude"]), 4) == round(longitude, 4)
    ):
        try:
            kept = json.loads(cached["data_json"])
        except ValueError:
            kept = {}
        # Only a station's own daily record is shown from what was kept. Anything else is looked up again.
        if weather_noaa.is_station_record(kept):
            return kept

    weather, failed = weather_noaa.day_record(sys.modules[__name__], latitude, longitude, weather_day, today, tz_name)
    if weather is None:
        if failed:
            return {"available": False, "reason": "The weather service could not be reached. Try again in a few minutes."}
        if (today - weather_day).days <= weather_noaa.RECENT_DAYS:
            return {"available": False, "reason": "No nearby weather station has published that day yet. It usually appears within a few days."}
        return {"available": False, "reason": "No weather station within 40 miles has a record for that day."}
    if not weather_noaa.can_keep(weather, weather_day, today):
        # Early readings and a newly published day can still be corrected, so they are asked for again next time.
        return weather

    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        conn.execute(
            """
            INSERT INTO weather_daily_cache (
                account_id, weather_date, latitude, longitude, timezone, location_name, data_json, fetched_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, weather_date) DO UPDATE SET
                latitude = excluded.latitude,
                longitude = excluded.longitude,
                timezone = excluded.timezone,
                location_name = excluded.location_name,
                data_json = excluded.data_json,
                fetched_at = excluded.fetched_at
            """,
            (account["id"], normalized_date, latitude, longitude, tz_name, weather["location_name"], json.dumps(weather), timestamp_now()),
        )
        conn.commit()
    return weather


def date_key(value: object) -> str:
    if isinstance(value, ddate):
        return value.isoformat()
    return str(value)


def load_weather_contexts_for_suspicious_days(
    summary: pd.DataFrame,
    account_number: str | None,
    tz_name: str,
) -> dict[str, dict[str, object]]:
    contexts: dict[str, dict[str, object]] = {}
    if summary.empty:
        return contexts

    for reading_date, row in summary.iterrows():
        if not bool(row.get("suspicious", False)):
            continue
        weather_date = date_key(reading_date)
        try:
            weather = load_day_weather(account_number, weather_date, tz_name)
        except Exception:
            weather = {"available": False, "reason": "Weather could not be loaded for that day."}
        contexts[weather_date] = build_weather_context(weather)
    return contexts


def attach_weather_context_to_summary(
    summary: pd.DataFrame,
    weather_contexts: dict[str, dict[str, object]],
) -> pd.DataFrame:
    enriched = summary.copy()
    default_columns: dict[str, object] = {
        "weather_context": "",
        "weather_effect": "",
        "weather_signals": "",
        "weather_location": "",
        "weather_conditions": "",
        "weather_high_temp_f": pd.NA,
        "weather_low_temp_f": pd.NA,
        "weather_high_apparent_f": pd.NA,
        "weather_precipitation_in": pd.NA,
        "weather_max_wind_mph": pd.NA,
    }
    for column, default_value in default_columns.items():
        if column not in enriched.columns:
            enriched[column] = default_value

    for reading_date, context in weather_contexts.items():
        try:
            index_value: object = ddate.fromisoformat(reading_date)
        except ValueError:
            index_value = reading_date
        if index_value not in enriched.index:
            continue
        enriched.loc[index_value, "weather_context"] = context.get("summary") or ""
        enriched.loc[index_value, "weather_effect"] = context.get("effect") or ""
        enriched.loc[index_value, "weather_signals"] = ",".join(str(signal) for signal in context.get("signals", []))
        enriched.loc[index_value, "weather_location"] = context.get("location_name") or ""
        enriched.loc[index_value, "weather_conditions"] = context.get("conditions") or ""
        enriched.loc[index_value, "weather_high_temp_f"] = context.get("high_temp_f")
        enriched.loc[index_value, "weather_low_temp_f"] = context.get("low_temp_f")
        enriched.loc[index_value, "weather_high_apparent_f"] = context.get("high_apparent_f")
        enriched.loc[index_value, "weather_precipitation_in"] = context.get("precipitation_in")
        enriched.loc[index_value, "weather_max_wind_mph"] = context.get("max_wind_mph")
    return enriched


def attach_weather_context_to_rows(
    rows: list[dict[str, object]],
    weather_contexts: dict[str, dict[str, object]],
) -> list[dict[str, object]]:
    for row in rows:
        context = weather_contexts.get(str(row.get("date")))
        if context is not None:
            row["weather_context"] = context
    return rows


def serialize_load_item_row(row: sqlite3.Row | None) -> dict[str, object] | None:
    if row is None:
        return None
    mapping = dict(row)
    total_watts = float(mapping["quantity"]) * float(mapping["watts_each"])
    kind = mapping.get("usage_kind") or None
    return equipment_use.enrich({
        "id": int(mapping["id"]),
        "label": mapping["label"],
        "quantity": int(mapping["quantity"]),
        "watts_each": round(float(mapping["watts_each"]), 1),
        "total_watts": round(total_watts, 1),
        # Runs with nobody using it. Once an item says how it runs, that decides this; the old tick box does not.
        "include_when_off": kind in ("steady", "cycles") if kind else bool(mapping["include_when_off"]),
        "notes": mapping["notes"] or "",
        "usage_kind": kind,
        "hours_per_day": mapping.get("hours_per_day"),
        "loads_per_week": mapping.get("loads_per_week"),
        "hours_per_load": mapping.get("hours_per_load"),
    })


LIGHTING_LOAD_TERMS = (
    "light",
    "lamp",
    "led",
    "fixture",
    "bulb",
    "sconce",
    "flood",
    "recessed",
)


# These are starting points for the inventory form, not measurements. The
# homeowner can replace any suggested wattage with the device label or a
# measured value.
def load_appliance_catalog() -> tuple[dict[str, object], ...]:
    """The household appliance list shared by the inventory form and the voice guide."""
    with (STATIC_DIR / "appliances.json").open(encoding="utf-8") as handle:
        items = json.load(handle)["items"]
    return tuple(
        {
            "label": str(item["label"]),
            "watts_each": int(item["watts_each"]),
            "include_when_off": bool(item["always_on"]),
            # How an appliance of this kind runs, and hours only where a published figure exists (equipment_use).
            "runs": item.get("runs"),
            "hours_per_day": item.get("hours_per_day"),
            "words": tuple(str(word).lower() for word in item.get("words", ())),
        }
        for item in items
    )


COMMON_LOAD_CATALOG = load_appliance_catalog()
APPLIANCE_LABELS = {item["label"].lower(): item["label"] for item in COMMON_LOAD_CATALOG}


def match_appliance(text: object) -> dict[str, object] | None:
    """Find the catalog appliance a phrase names, preferring the most specific wording."""
    phrase = " " + re.sub(r"[^a-z0-9/+.-]+", " ", str(text or "").lower()).strip() + " "
    if phrase.strip() in APPLIANCE_LABELS:
        label = APPLIANCE_LABELS[phrase.strip()]
        return next(item for item in COMMON_LOAD_CATALOG if item["label"] == label)
    best = None
    for item in COMMON_LOAD_CATALOG:
        for word in (item["label"].lower(), *item["words"]):
            if f" {word} " in phrase and (best is None or len(word) > best[0]):
                best = (len(word), item)
    return best[1] if best else None


def list_load_items(account_number: str | None = None) -> list[dict[str, object]]:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        rows = conn.execute(
            """
            SELECT id, label, quantity, watts_each, include_when_off, notes,
                   usage_kind, hours_per_day, loads_per_week, hours_per_load
            FROM account_load_items
            WHERE account_id = ?
            ORDER BY id ASC
            """,
            (account["id"],),
        ).fetchall()
    items: list[dict[str, object]] = []
    for row in rows:
        serialized = serialize_load_item_row(row)
        if serialized is not None:
            items.append(serialized)
    return items


def build_load_inventory_summary(load_items: list[dict[str, object]]) -> dict[str, object]:
    """Totals for a home's equipment list.

    Two different things, kept apart. `all_on_*` is every item that is used, switched on at the
    same moment: the most the list could draw at once, to set against a peak reading. It says
    nothing about a day. `typical_day_kwh` is watts x the hours each item really runs, for the
    items whose owner has said how they run. `off_*` is what the items that run by themselves
    draw on average, to set against the home's quiet level.
    """
    use = equipment_use.summary(load_items)
    lighting_items = [
        item
        for item in load_items
        if any(term in f"{item['label']} {item.get('notes') or ''}".lower() for term in LIGHTING_LOAD_TERMS)
    ]
    return {
        "all_on_watts": use["at_once_watts"],
        "all_on_kw": round(use["at_once_watts"] / 1000.0, 3),
        "off_watts": use["unattended_watts"],
        "off_kw": round(use["unattended_watts"] / 1000.0, 3),
        "item_count": len(load_items),
        "total_units": sum(int(item["quantity"]) for item in load_items),
        "always_on_units": sum(int(item["quantity"]) for item in load_items if item["include_when_off"]),
        "lighting_units": sum(int(item["quantity"]) for item in lighting_items),
        "lighting_watts": round(sum(float(item["total_watts"]) for item in lighting_items), 1),
        "typical_day_kwh": use["typical_day_kwh"],
        "described_count": use["described_count"],
        "undescribed_count": use["undescribed_count"],
        "undescribed": use["undescribed"],
        "unused_count": use["unused_count"],
        "usage_source": use["source"],
        "usage_source_url": use["source_url"],
    }


def build_load_overview(load_items: list[dict[str, object]]) -> dict[str, object]:
    top_loads = sorted(
        load_items,
        key=lambda item: (float(item["total_watts"]), float(item["watts_each"])),
        reverse=True,
    )[:5]
    return {
        "top_loads": top_loads,
    }


def list_equipment_history(account_number: str | None = None) -> list[dict[str, object]]:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        rows = conn.execute(
            """
            SELECT id, category, label, manufacturer, model, fuel_type, watts_each,
                   quantity, duty_cycle, annual_hours, active_from, active_until,
                   season_start, season_end, notes, source, confidence
            FROM account_equipment_history
            WHERE account_id = ?
            ORDER BY active_from ASC, id ASC
            """,
            (account["id"],),
        ).fetchall()
    return [dict(row) for row in rows]


def equipment_active_on(item: dict[str, object], target_date: str) -> bool:
    active_from = str(item.get("active_from") or "0001-01-01")
    active_until = str(item.get("active_until") or "9999-12-31")
    if not active_from <= target_date <= active_until:
        return False
    season_start = str(item.get("season_start") or "").strip()
    season_end = str(item.get("season_end") or "").strip()
    if not season_start or not season_end:
        return True
    try:
        month_day = datetime.fromisoformat(target_date).strftime("%m-%d")
        if season_start <= season_end:
            return season_start <= month_day <= season_end
        return month_day >= season_start or month_day <= season_end
    except ValueError:
        return True


def estimate_equipment_loads(
    equipment: list[dict[str, object]],
    target_date: str | None = None,
) -> dict[str, object]:
    selected_date = target_date or datetime.now().date().isoformat()
    active = [item for item in equipment if equipment_active_on(item, selected_date)]
    rows: list[dict[str, object]] = []
    theoretical_watts = 0.0
    expected_watts = 0.0
    annual_kwh = 0.0
    for item in active:
        quantity = max(1, int(item.get("quantity") or 1))
        watts = max(0.0, float(item.get("watts_each") or 0.0))
        duty_cycle = min(1.0, max(0.0, float(item.get("duty_cycle") or 0.0)))
        annual_hours = min(8760.0, max(0.0, float(item.get("annual_hours") or 0.0)))
        fuel_type = str(item.get("fuel_type") or "electric").lower()
        electric_factor = 0.0 if fuel_type not in {"electric", "dual"} else 1.0
        total_watts = watts * quantity * electric_factor
        item_kwh = total_watts * annual_hours * duty_cycle / 1000.0
        theoretical_watts += total_watts
        expected_watts += total_watts * duty_cycle
        annual_kwh += item_kwh
        rows.append(
            {
                "id": int(item["id"]),
                "label": item["label"],
                "category": item["category"],
                "fuel_type": fuel_type,
                "active_from": item["active_from"],
                "active_until": item.get("active_until"),
                "theoretical_watts": round(total_watts, 1),
                "expected_watts": round(total_watts * duty_cycle, 1),
                "annual_kwh": round(item_kwh, 1),
                "confidence": item.get("confidence") or "user_reported",
            }
        )
    return {
        "as_of": selected_date,
        "active_equipment": rows,
        "theoretical_max_kw": round(theoretical_watts / 1000.0, 3),
        "expected_peak_kw": round(expected_watts / 1000.0, 3),
        "annual_electric_kwh": round(annual_kwh, 1),
        "confidence": "estimated" if rows else "insufficient_data",
    }


EQUIPMENT_FUEL_TYPES = ("electric", "gas", "propane", "oil", "wood", "solar", "other")


def clean_season_day(value: object, field_label: str) -> str | None:
    """A recurring season boundary, written MM-DD."""
    text = "" if value is None else str(value).strip()
    if not text:
        return None
    match = re.fullmatch(r"(\d{2})-(\d{2})", text)
    if not match:
        raise ValueError(f"Enter the {field_label} as month and day, like 04-01.")
    try:
        ddate(2024, int(match.group(1)), int(match.group(2)))
    except ValueError as exc:
        raise ValueError(f"Enter a real calendar day for the {field_label}.") from exc
    return text


def add_equipment_history(
    account_number: str | None,
    *,
    category: str,
    label: str,
    active_from: str,
    active_until: str | None = None,
    manufacturer: str | None = None,
    model: str | None = None,
    fuel_type: str = "electric",
    watts_each: object = 0.0,
    quantity: object = 1,
    duty_cycle: object = 1.0,
    annual_hours: object = 8760.0,
    season_start: str | None = None,
    season_end: str | None = None,
    notes: str | None = None,
    source: str = "user",
    confidence: str = "user_reported",
) -> dict[str, object]:
    normalized_from = clean_optional_iso_date(active_from, "active date")
    if not normalized_from:
        raise ValueError("Choose when this equipment became active.")
    normalized_until = clean_optional_iso_date(active_until, "replacement date")
    if normalized_until and normalized_until < normalized_from:
        raise ValueError("The replacement date cannot be before the active date.")
    clean_label = clean_form_text(str(label or ""), "equipment name", max_length=120)
    if not clean_label:
        raise ValueError("Give this equipment a name.")
    category = clean_form_text(str(category or ""), "equipment category", max_length=60) or "other"
    fuel_type = clean_choice(str(fuel_type or "").lower(), "fuel type", EQUIPMENT_FUEL_TYPES, default="electric")
    watts_each = clean_number(watts_each, "wattage", minimum=0, maximum=1_000_000, default=0.0)
    quantity = clean_number(quantity, "quantity", minimum=1, maximum=1000, integer=True, default=1)
    duty_cycle = clean_number(duty_cycle, "share of time running", minimum=0, maximum=1, default=1.0)
    annual_hours = clean_number(annual_hours, "hours per year", minimum=0, maximum=8784, default=8760.0)
    season_start = clean_season_day(season_start, "season start")
    season_end = clean_season_day(season_end, "season end")
    manufacturer = clean_form_text(None if manufacturer is None else str(manufacturer), "manufacturer", max_length=120)
    model = clean_form_text(None if model is None else str(model), "model", max_length=120)
    notes = clean_form_text(None if notes is None else str(notes), "equipment notes", max_length=2000)
    source = clean_form_text(str(source or ""), "source", max_length=40) or "user"
    confidence = clean_form_text(str(confidence or ""), "confidence", max_length=40) or "user_reported"
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        timestamp = timestamp_now()
        row = conn.execute(
            """
            INSERT INTO account_equipment_history (
                account_id, category, label, manufacturer, model, fuel_type,
                watts_each, quantity, duty_cycle, annual_hours, active_from,
                active_until, season_start, season_end, notes, source, confidence,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (
                account["id"], category.strip() or "other", clean_label,
                (manufacturer or "").strip() or None, (model or "").strip() or None,
                (fuel_type or "electric").strip().lower(), float(watts_each),
                int(quantity), min(1.0, max(0.0, float(duty_cycle))),
                min(8760.0, max(0.0, float(annual_hours))), normalized_from,
                normalized_until, season_start, season_end, (notes or "").strip() or None,
                source, confidence, timestamp, timestamp,
            ),
        ).fetchone()
        conn.commit()
    return {"id": int(row["id"] if conn.kind == "postgres" else row[0])}


def add_load_item(
    account_number: str | None,
    label: str,
    quantity: object,
    watts_each: object,
    include_when_off: bool,
    notes: str | None = None,
    usage: dict[str, object] | None = None,
) -> dict[str, object]:
    clean_label = clean_form_text(label, "load name", max_length=120)
    if not clean_label:
        raise ValueError("Give this load a name.")
    quantity = clean_number(quantity, "quantity", minimum=1, maximum=1000, integer=True)
    watts_each = clean_number(watts_each, "wattage", minimum=0, maximum=1_000_000)
    if watts_each <= 0:
        raise ValueError("Wattage must be above 0.")
    notes = clean_form_text(notes, "load notes", max_length=1000)
    # How it runs: what was said on the form, or else where an appliance of this name starts.
    if usage is None or not usage.get("usage_kind"):
        usage = equipment_use.for_label(sys.modules[__name__], clean_label)
    if usage.get("usage_kind"):
        include_when_off = usage["usage_kind"] in ("steady", "cycles")

    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        timestamp = timestamp_now()
        conn.execute(
            """
            INSERT INTO account_load_items (
                account_id, label, quantity, watts_each, include_when_off, notes,
                usage_kind, hours_per_day, loads_per_week, hours_per_load, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account["id"],
                clean_label,
                int(quantity),
                float(watts_each),
                1 if include_when_off else 0,
                (notes or "").strip() or None,
                usage.get("usage_kind"),
                usage.get("hours_per_day"),
                usage.get("loads_per_week"),
                usage.get("hours_per_load"),
                timestamp,
                timestamp,
            ),
        )
        row = conn.execute(
            """
            SELECT id, label, quantity, watts_each, include_when_off, notes,
                   usage_kind, hours_per_day, loads_per_week, hours_per_load
            FROM account_load_items
            WHERE account_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (account["id"],),
        ).fetchone()
        conn.commit()
    return serialize_load_item_row(row) or {}


def set_load_item_usage(account_number: str | None, item_id: int, usage: dict[str, object]) -> dict[str, object]:
    """Record how one item on the list runs. The wattage and the count are not touched."""
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        kind = usage.get("usage_kind")
        # The old tick box follows the answer once there is one; with no answer it is left as it was.
        keep_flag = "include_when_off" if kind is None else ("1" if kind in ("steady", "cycles") else "0")
        changed = conn.execute(
            f"""
            UPDATE account_load_items
            SET usage_kind = ?, hours_per_day = ?, loads_per_week = ?, hours_per_load = ?,
                include_when_off = {keep_flag}, updated_at = ?
            WHERE account_id = ? AND id = ?
            """,
            (kind, usage.get("hours_per_day"), usage.get("loads_per_week"), usage.get("hours_per_load"),
             timestamp_now(), account["id"], int(item_id)),
        ).rowcount
        if changed != 1:
            raise ValueError("That item is not on this home's list.")
        row = conn.execute(
            """
            SELECT id, label, quantity, watts_each, include_when_off, notes,
                   usage_kind, hours_per_day, loads_per_week, hours_per_load
            FROM account_load_items WHERE account_id = ? AND id = ?
            """,
            (account["id"], int(item_id)),
        ).fetchone()
        conn.commit()
    return serialize_load_item_row(row) or {}


def delete_load_item(account_number: str | None, item_id: int) -> None:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        conn.execute(
            "DELETE FROM account_load_items WHERE account_id = ? AND id = ?",
            (account["id"], int(item_id)),
        )
        conn.commit()


def normalize_interval_value_to_kwh(value: float, unit_of_measure: str | None) -> float:
    if not unit_of_measure:
        return value / 1000.0

    normalized = unit_of_measure.strip().lower().replace("-", "").replace("_", "")
    if normalized in {"kwh", "kilowatthour", "kilowatthours"}:
        return value
    if normalized in {"wh", "watthour", "watthours"}:
        return value / 1000.0
    return value / 1000.0


@dataclass(frozen=True)
class UtilityFeedAdapterInfo:
    adapter_id: str
    display_name: str
    provider_label: str
    standard_label: str
    format_label: str
    file_types: tuple[str, ...]
    customer_label: str
    customer_note: str
    status: str = "supported"


@dataclass(frozen=True)
class ParsedIntervalData:
    frame: pd.DataFrame
    adapter: UtilityFeedAdapterInfo


class UtilityFeedAdapter:
    info: UtilityFeedAdapterInfo

    def detect_score(self, path: Path, source: Any) -> int:
        raise NotImplementedError

    def parse(self, path: Path, source: Any, tz_name: str = DEFAULT_TZ) -> pd.DataFrame:
        local_tz = tz.gettz(tz_name)
        if local_tz is None:
            raise ValueError(f"Unknown timezone: {tz_name}")
        if not isinstance(source, etree._ElementTree):
            raise ValueError("This adapter needs an XML interval source.")
        return build_interval_frame_from_tree(source, local_tz)


class GreenButtonESPIAdapter(UtilityFeedAdapter):
    info = UtilityFeedAdapterInfo(
        adapter_id="green_button_espi",
        display_name="Green Button ESPI XML",
        provider_label="Green Button utility exports",
        standard_label="NAESB REQ.21 ESPI / Green Button",
        format_label="Atom-wrapped ESPI XML",
        file_types=(".xml",),
        customer_label="Green Button history",
        customer_note="Utility account exports that include meter readings over time.",
    )

    def detect_score(self, path: Path, source: Any) -> int:
        if path.suffix.lower() not in self.info.file_types:
            return 0
        if not isinstance(source, etree._ElementTree):
            return 0
        has_espi = any(xml_namespace(element.tag) == "http://naesb.org/espi" for element in source.iter())
        if not has_espi:
            return 0
        root = source.getroot()
        has_atom_root = (
            xml_local_name(root.tag) in {"feed", "entry"}
            and xml_namespace(root.tag) == "http://www.w3.org/2005/Atom"
        )
        return 120 if has_atom_root else 100


class DukeStyleIntervalXmlAdapter(UtilityFeedAdapter):
    info = UtilityFeedAdapterInfo(
        adapter_id="duke_style_interval_xml",
        display_name="Interval XML",
        provider_label="Basic interval XML exports, including Duke Energy",
        standard_label="Utility-specific interval XML",
        format_label="IntervalBlock / IntervalReading XML",
        file_types=(".xml",),
        customer_label="Utility interval history",
        customer_note="Interval XML files from your utility account, such as Duke Energy's usage download.",
    )

    def detect_score(self, path: Path, source: Any) -> int:
        if path.suffix.lower() not in self.info.file_types:
            return 0
        if not isinstance(source, etree._ElementTree):
            return 0
        if any(xml_namespace(element.tag) == "http://naesb.org/espi" for element in source.iter()):
            return 0
        root = source.getroot()
        has_interval_reading = False
        has_interval_block = False
        for element in source.iter():
            name = xml_local_name(element.tag)
            if name == "IntervalReading":
                has_interval_reading = True
            elif name == "IntervalBlock":
                has_interval_block = True
        if not has_interval_reading:
            return 0
        if xml_local_name(root.tag) == "UsagePoint":
            return 80
        if has_interval_block:
            return 60
        return 40


CSV_START_FIELDS = ("interval_start", "start_time", "start", "interval_start_local")
CSV_END_FIELDS = ("interval_end", "end_time", "end", "interval_end_local")
CSV_USAGE_KWH_FIELDS = ("usage_kwh", "kwh", "energy_kwh")
CSV_USAGE_WH_FIELDS = ("usage_wh", "wh", "energy_wh")
CSV_DURATION_SECOND_FIELDS = ("duration_seconds", "duration_s", "seconds_per_interval", "interval_seconds")
CSV_DURATION_MINUTE_FIELDS = ("duration_minutes", "interval_minutes", "minutes_per_interval")


def normalize_feed_column_name(value: str) -> str:
    cleaned: list[str] = []
    previous_was_separator = False
    for char in value.strip().lower():
        if char.isalnum():
            cleaned.append(char)
            previous_was_separator = False
            continue
        if not previous_was_separator:
            cleaned.append("_")
        previous_was_separator = True
    return "".join(cleaned).strip("_")


def find_supported_csv_columns(headers: list[str]) -> dict[str, str] | None:
    normalized = {normalize_feed_column_name(header): header for header in headers if header}

    def find_column(*names: str) -> str | None:
        for name in names:
            if name in normalized:
                return normalized[name]
        return None

    mapping: dict[str, str] = {}
    start_column = find_column(*CSV_START_FIELDS)
    usage_kwh_column = find_column(*CSV_USAGE_KWH_FIELDS)
    usage_wh_column = find_column(*CSV_USAGE_WH_FIELDS)
    end_column = find_column(*CSV_END_FIELDS)
    duration_second_column = find_column(*CSV_DURATION_SECOND_FIELDS)
    duration_minute_column = find_column(*CSV_DURATION_MINUTE_FIELDS)

    if start_column:
        mapping["start"] = start_column
    if usage_kwh_column:
        mapping["usage_kwh"] = usage_kwh_column
    elif usage_wh_column:
        mapping["usage_wh"] = usage_wh_column
    if end_column:
        mapping["end"] = end_column
    elif duration_second_column:
        mapping["duration_s"] = duration_second_column
    elif duration_minute_column:
        mapping["duration_minutes"] = duration_minute_column

    if "start" not in mapping:
        return None
    if "usage_kwh" not in mapping and "usage_wh" not in mapping:
        return None
    if "end" not in mapping and "duration_s" not in mapping and "duration_minutes" not in mapping:
        return None
    return mapping


class UtilityIntervalCsvAdapter(UtilityFeedAdapter):
    info = UtilityFeedAdapterInfo(
        adapter_id="utility_interval_csv",
        display_name="Utility interval CSV",
        provider_label="Utility interval CSV exports",
        standard_label="Utility-specific interval CSV",
        format_label="Timestamped interval CSV",
        file_types=(".csv",),
        customer_label="Interval spreadsheet",
        customer_note="Rows with start time, usage, and either end time or duration.",
    )

    def detect_score(self, path: Path, source: Any) -> int:
        if path.suffix.lower() not in self.info.file_types:
            return 0
        if not isinstance(source, list):
            return 0
        return 90 if find_supported_csv_columns(source) else 0

    def parse(self, path: Path, source: Any, tz_name: str = DEFAULT_TZ) -> pd.DataFrame:
        local_tz = tz.gettz(tz_name)
        if local_tz is None:
            raise ValueError(f"Unknown timezone: {tz_name}")
        return build_interval_frame_from_csv(path, local_tz)


UTILITY_FEED_ADAPTERS: tuple[UtilityFeedAdapter, ...] = (
    GreenButtonESPIAdapter(),
    DukeStyleIntervalXmlAdapter(),
    UtilityIntervalCsvAdapter(),
)


def list_supported_utility_adapters() -> list[dict[str, object]]:
    return [
        {
            "adapter_id": adapter.info.adapter_id,
            "display_name": adapter.info.display_name,
            "provider_label": adapter.info.provider_label,
            "standard_label": adapter.info.standard_label,
            "format_label": adapter.info.format_label,
            "file_types": list(adapter.info.file_types),
            "customer_label": adapter.info.customer_label,
            "customer_note": adapter.info.customer_note,
            "status": adapter.info.status,
        }
        for adapter in UTILITY_FEED_ADAPTERS
    ]


def parse_interval_xml_tree(path: str | Path) -> etree._ElementTree:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False)
    with open(path, "rb") as handle:
        return etree.parse(handle, parser)


def load_interval_source(path: str | Path) -> Any:
    file_path = Path(path)
    suffix = file_path.suffix.lower()
    if suffix == ".xml":
        return parse_interval_xml_tree(file_path)
    if suffix == ".csv":
        with open(file_path, newline="", encoding="utf-8-sig") as handle:
            reader = csv.reader(handle)
            return next(reader, [])
    return None


def select_utility_feed_adapter(path: str | Path, source: Any) -> UtilityFeedAdapter:
    file_path = Path(path)
    best_adapter: UtilityFeedAdapter | None = None
    best_score = -1
    for adapter in UTILITY_FEED_ADAPTERS:
        score = int(adapter.detect_score(file_path, source))
        if score > best_score:
            best_adapter = adapter
            best_score = score
    if best_adapter is None or best_score <= 0:
        supported = ", ".join(adapter.info.display_name for adapter in UTILITY_FEED_ADAPTERS)
        raise ValueError(f"This file format is not supported yet. Supported feeds: {supported}.")
    return best_adapter


def detect_utility_feed_adapter(path: str | Path) -> dict[str, object]:
    source = load_interval_source(path)
    adapter = select_utility_feed_adapter(path, source)
    return {
        "adapter_id": adapter.info.adapter_id,
        "display_name": adapter.info.display_name,
        "provider_label": adapter.info.provider_label,
        "standard_label": adapter.info.standard_label,
        "format_label": adapter.info.format_label,
        "status": adapter.info.status,
    }


def xml_local_name(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def xml_namespace(tag: object) -> str:
    if not isinstance(tag, str) or not tag.startswith("{"):
        return ""
    return tag[1:].split("}", 1)[0]


def xml_child_text(element: etree._Element, child_name: str) -> str | None:
    for child in element:
        if xml_local_name(child.tag) == child_name:
            return child.text
    return None


def interval_reading_values(
    interval_reading: etree._Element,
) -> tuple[str | None, str | None, str | None]:
    start_text = None
    duration_text = None
    value_text = None
    for child in interval_reading:
        child_name = xml_local_name(child.tag)
        if child_name == "timePeriod":
            start_text = xml_child_text(child, "start")
            duration_text = xml_child_text(child, "duration")
        elif child_name == "value":
            value_text = child.text
    return start_text, duration_text, value_text


def build_interval_rows_from_tree(tree: etree._ElementTree, local_tz) -> list[dict[str, object]]:
    intervals: list[dict[str, object]] = []
    interval_blocks = [element for element in tree.iter() if xml_local_name(element.tag) == "IntervalBlock"]

    for block in interval_blocks:
        default_duration = None
        unit_of_measure = None
        metadata = next(
            (child for child in block if xml_local_name(child.tag) == "interval"),
            None,
        )
        if metadata is not None:
            seconds_per_interval = xml_child_text(metadata, "secondsPerInterval")
            unit_text = xml_child_text(metadata, "unitOfMeasure")
            try:
                default_duration = int(seconds_per_interval.strip()) if seconds_per_interval else None
            except (AttributeError, TypeError, ValueError):
                default_duration = None
            unit_of_measure = unit_text.strip() if unit_text else None

        for interval_reading in block:
            if xml_local_name(interval_reading.tag) != "IntervalReading":
                continue
            start_text, duration_text, value_text = interval_reading_values(interval_reading)
            if not (start_text and value_text):
                continue

            try:
                start_epoch = int(start_text.strip())
                duration_seconds = int(duration_text.strip()) if duration_text else default_duration
                raw_value = float(value_text.strip())
            except (AttributeError, TypeError, ValueError):
                continue

            if not duration_seconds:
                continue

            dt_utc = datetime.fromtimestamp(start_epoch, tz.UTC)
            dt_local = dt_utc.astimezone(local_tz)
            interval_kwh = normalize_interval_value_to_kwh(raw_value, unit_of_measure)
            watt_hours = interval_kwh * 1000.0
            kw = interval_kwh / (duration_seconds / 3600.0)

            intervals.append(
                {
                    "start_epoch": start_epoch,
                    "start": dt_local,
                    "duration_s": duration_seconds,
                    "wh": watt_hours,
                    "kw": kw,
                }
            )
    if not intervals:
        # Fallback for simpler XML variants that may not use IntervalBlock metadata.
        for interval_reading in tree.iter():
            if xml_local_name(interval_reading.tag) != "IntervalReading":
                continue
            start_text, duration_text, value_text = interval_reading_values(interval_reading)
            if not (start_text and duration_text and value_text):
                continue

            try:
                start_epoch = int(start_text.strip())
                duration_seconds = int(duration_text.strip())
                raw_value = float(value_text.strip())
            except (AttributeError, TypeError, ValueError):
                continue

            dt_utc = datetime.fromtimestamp(start_epoch, tz.UTC)
            dt_local = dt_utc.astimezone(local_tz)
            interval_kwh = normalize_interval_value_to_kwh(raw_value, None)
            watt_hours = interval_kwh * 1000.0
            kw = interval_kwh / (duration_seconds / 3600.0)

            intervals.append(
                {
                    "start_epoch": start_epoch,
                    "start": dt_local,
                    "duration_s": duration_seconds,
                    "wh": watt_hours,
                    "kw": kw,
                }
            )

    if not intervals:
        raise ValueError("No IntervalReading elements were found in this XML file.")

    return intervals


def build_interval_frame(intervals: list[dict[str, object]]) -> pd.DataFrame:
    frame = pd.DataFrame(intervals)
    frame = frame.sort_values("start").reset_index(drop=True)
    frame["date"] = frame["start"].dt.date
    frame["time"] = frame["start"].dt.time
    return frame


def build_interval_frame_from_tree(tree: etree._ElementTree, local_tz) -> pd.DataFrame:
    intervals = build_interval_rows_from_tree(tree, local_tz)
    return build_interval_frame(intervals)


def parse_interval_csv_timestamp(value: str, local_tz) -> datetime:
    parsed = datetime.fromisoformat(value.strip())
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=local_tz)
    return parsed.astimezone(local_tz)


def build_interval_frame_from_csv(path: str | Path, local_tz) -> pd.DataFrame:
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        headers = reader.fieldnames or []
        column_map = find_supported_csv_columns(headers)
        if column_map is None:
            raise ValueError("This CSV file format is not supported yet.")

        intervals: list[dict[str, object]] = []
        for row in reader:
            start_text = (row.get(column_map["start"]) or "").strip()
            if not start_text:
                continue

            try:
                start_local = parse_interval_csv_timestamp(start_text, local_tz)
                if "end" in column_map:
                    end_text = (row.get(column_map["end"]) or "").strip()
                    if not end_text:
                        continue
                    end_local = parse_interval_csv_timestamp(end_text, local_tz)
                    duration_seconds = int((end_local.astimezone(tz.UTC) - start_local.astimezone(tz.UTC)).total_seconds())
                elif "duration_s" in column_map:
                    duration_seconds = int(float((row.get(column_map["duration_s"]) or "").strip()))
                else:
                    duration_seconds = int(float((row.get(column_map["duration_minutes"]) or "").strip()) * 60)

                if duration_seconds <= 0:
                    continue

                if "usage_kwh" in column_map:
                    interval_kwh = float((row.get(column_map["usage_kwh"]) or "").strip())
                else:
                    interval_kwh = float((row.get(column_map["usage_wh"]) or "").strip()) / 1000.0
            except (TypeError, ValueError):
                continue

            start_epoch = int(start_local.astimezone(tz.UTC).timestamp())
            watt_hours = interval_kwh * 1000.0
            kw = interval_kwh / (duration_seconds / 3600.0)
            intervals.append(
                {
                    "start_epoch": start_epoch,
                    "start": start_local,
                    "duration_s": duration_seconds,
                    "wh": watt_hours,
                    "kw": kw,
                }
            )

    if not intervals:
        raise ValueError("No interval rows were found in this CSV file.")
    return build_interval_frame(intervals)


def parse_interval_file(path: str | Path, tz_name: str = DEFAULT_TZ) -> ParsedIntervalData:
    source = load_interval_source(path)
    adapter = select_utility_feed_adapter(path, source)
    frame = adapter.parse(Path(path), source, tz_name=tz_name)
    return ParsedIntervalData(frame=frame, adapter=adapter.info)


def parse_interval_xml(path: str | Path, tz_name: str = DEFAULT_TZ) -> ParsedIntervalData:
    return parse_interval_file(path, tz_name=tz_name)


def parse_duke_xml(path: str | Path, tz_name: str = DEFAULT_TZ) -> pd.DataFrame:
    """
    Backward-compatible wrapper around the utility feed adapter system.
    """
    return parse_interval_file(path, tz_name=tz_name).frame


def load_intervals_from_db(account_number: str | None = None, tz_name: str = DEFAULT_TZ) -> pd.DataFrame:
    local_tz = tz.gettz(tz_name)
    if local_tz is None:
        raise ValueError(f"Unknown timezone: {tz_name}")

    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        rows = conn.execute(
            """
            SELECT start_epoch, duration_s, wh
            FROM interval_readings
            WHERE account_id = ?
            ORDER BY start_epoch ASC
            """
            ,
            (account["id"],),
        ).fetchall()

    if not rows:
        return pd.DataFrame(columns=["start_epoch", "start", "duration_s", "wh", "kw", "date", "time"])

    frame = pd.DataFrame([dict(row) for row in rows])
    frame["start"] = pd.to_datetime(frame["start_epoch"], unit="s", utc=True).dt.tz_convert(tz_name)
    frame["kw"] = (frame["wh"] * 3600.0) / (frame["duration_s"] * 1000.0)
    frame["date"] = frame["start"].dt.date
    frame["time"] = frame["start"].dt.time
    return frame


def import_interval_frame_to_db(
    frame: pd.DataFrame,
    source_path: str,
    account_number: str | None = None,
    display_name: str | None = None,
    energy_company: str | None = None,
    baseline_date: str | None = None,
    modified_time: float | None = None,
    adapter_id: str = "interval_frame",
    adapter_name: str = "Interval readings",
    connection_guard: tuple[int, str] | dict[str, object] | None = None,
) -> dict[str, object]:
    if frame.empty:
        raise ValueError("No interval rows were found to import.")

    imported_at = timestamp_now()
    modified_time = modified_time if modified_time is not None else datetime.now(tz.UTC).timestamp()

    # The readings are compared and saved by the database in a few statements (history_import),
    # not one at a time, and the whole frame is saved or none of it.
    with get_db_connection() as conn:
        if connection_guard is not None:
            lock_authorized_utility_connection(conn, account_number, connection_guard)
        account = get_or_create_account(
            conn,
            account_number,
            display_name=display_name,
            energy_company=energy_company,
            baseline_date=baseline_date,
        )
        counts = history_import.import_frame(
            conn,
            frame,
            account_id=int(account["id"]),
            source_path=source_path,
            adapter_id=adapter_id,
            guarded_connection_id=(
                (connection_guard["id"] if isinstance(connection_guard, dict) else connection_guard[0])
                if connection_guard is not None
                else None
            ),
            imported_at=imported_at,
            modified_time=modified_time,
        )
        conn.commit()

    return {
        "path": source_path,
        "imported": bool(counts["added"]),
        "interval_count": int(frame.shape[0]),
        "added_count": counts["added"],
        "already_present_count": counts["present"],
        "conflicts_skipped_count": counts["conflicts"],
        "account_number": account["account_number"],
        "adapter_id": adapter_id,
        "adapter_name": adapter_name,
    }


def import_interval_file_to_db(
    path: str | Path,
    account_number: str | None = None,
    display_name: str | None = None,
    energy_company: str | None = None,
    baseline_date: str | None = None,
    connection_guard: tuple[int, str] | dict[str, object] | None = None,
) -> dict[str, object]:
    path = Path(path).resolve()
    stat = path.stat()
    modified_time = stat.st_mtime

    if connection_guard is None:
        with get_db_connection() as conn:
            account = get_or_create_account(
                conn,
                account_number,
                display_name=display_name,
                energy_company=energy_company,
                baseline_date=baseline_date,
            )
            existing = conn.execute(
                """
                SELECT modified_time, interval_count
                FROM imported_files
                WHERE account_id = ? AND path = ?
                """,
                (account["id"], path.as_posix()),
            ).fetchone()
            if existing and float(existing["modified_time"]) == modified_time:
                adapter = detect_utility_feed_adapter(path)
                conn.commit()
                return {
                    "path": path.as_posix(),
                    "imported": False,
                    "interval_count": int(existing["interval_count"]),
                    "added_count": 0,
                    "already_present_count": int(existing["interval_count"]),
                    "conflicts_skipped_count": 0,
                    "account_number": account["account_number"],
                    "adapter_id": adapter["adapter_id"],
                    "adapter_name": adapter["display_name"],
                }

    parsed = parse_interval_xml(path)
    frame = parsed.frame
    return import_interval_frame_to_db(
        frame,
        source_path=path.as_posix(),
        account_number=account_number,
        display_name=display_name,
        energy_company=energy_company,
        baseline_date=baseline_date,
        modified_time=modified_time,
        adapter_id=parsed.adapter.adapter_id,
        adapter_name=parsed.adapter.display_name,
        connection_guard=connection_guard,
    )


def count_imported_files(account_number: str | None = None) -> int:
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        row = conn.execute(
            "SELECT COUNT(*) AS count FROM imported_files WHERE account_id = ?",
            (account["id"],),
        ).fetchone()
    return 0 if row is None else int(row["count"])


def in_time_window(value: dtime, start: dtime, end: dtime) -> bool:
    if start <= end:
        return start <= value < end
    return value >= start or value < end


def compute_daily_summary(df: pd.DataFrame, night_start_str: str, night_end_str: str) -> pd.DataFrame:
    night_start = dtime.fromisoformat(night_start_str)
    night_end = dtime.fromisoformat(night_end_str)

    def classify(reading_time: dtime) -> str:
        return "night" if in_time_window(reading_time, night_start, night_end) else "other"

    working = df.copy()
    working["bucket"] = working["time"].map(classify)

    daily = working.groupby("date").agg(
        total_kwh=("wh", lambda values: values.sum() / 1000.0),
        avg_kw=("kw", "mean"),
        min_kw=("kw", "min"),
        max_kw=("kw", "max"),
    )

    night = working[working["bucket"] == "night"].groupby("date").agg(
        night_avg_kw=("kw", "mean"),
        night_min_kw=("kw", "min"),
        night_max_kw=("kw", "max"),
    )

    return daily.join(night, how="left")


def flag_suspicious_days(
    summary: pd.DataFrame,
    min_night_kw: float = DEFAULT_MIN_NIGHT_KW,
    night_multiplier: float = DEFAULT_NIGHT_MULTIPLIER,
    baseline_date: str | None = None,
) -> tuple[pd.DataFrame, float | None]:
    baseline = None
    normalized_baseline_date = normalize_optional_date(baseline_date)
    if normalized_baseline_date:
        try:
            baseline_row = summary.loc[ddate.fromisoformat(normalized_baseline_date)]
            baseline_value = baseline_row.get("night_avg_kw", float("nan"))
            if pd.notna(baseline_value):
                baseline = float(baseline_value)
        except KeyError:
            baseline = None

    if baseline is None:
        valid_nights = summary["night_avg_kw"].dropna()
        baseline = valid_nights.median() if not valid_nights.empty else None

    flags: list[dict[str, object]] = []
    for reading_date, row in summary.iterrows():
        night_avg = row.get("night_avg_kw", float("nan"))
        suspicious = False
        reasons: list[str] = []

        if pd.notna(night_avg):
            if night_avg >= min_night_kw:
                suspicious = True
                reasons.append(f"night average stays at or above {min_night_kw:.2f} kW")
            if baseline is not None and night_avg >= baseline * night_multiplier:
                suspicious = True
                reasons.append(
                    f"night average is at least {night_multiplier:.1f}x the overnight baseline ({baseline:.2f} kW)"
                )

        flags.append(
            {
                "date": reading_date,
                "suspicious": suspicious,
                "reasons": "; ".join(reasons),
            }
        )

    flags_df = pd.DataFrame(flags).set_index("date")
    summary_with_flags = summary.join(flags_df[["suspicious", "reasons"]], how="left")
    summary_with_flags["suspicious"] = summary_with_flags["suspicious"].fillna(False)
    summary_with_flags["reasons"] = summary_with_flags["reasons"].fillna("")
    return summary_with_flags, baseline


def compute_alert_events(
    df: pd.DataFrame,
    alert_start_str: str = DEFAULT_ALERT_WINDOW_START,
    alert_end_str: str = DEFAULT_ALERT_WINDOW_END,
    min_kw: float = DEFAULT_ALERT_MIN_KW,
    alert_multiplier: float = DEFAULT_ALERT_MULTIPLIER,
    jump_kw: float = DEFAULT_ALERT_JUMP_KW,
) -> list[dict[str, object]]:
    alert_start = dtime.fromisoformat(alert_start_str)
    alert_end = dtime.fromisoformat(alert_end_str)

    working = df.copy().sort_values("start").reset_index(drop=True)
    working["hour"] = working["start"].dt.hour
    working["prev_start"] = working["start"].shift(1)
    working["prev_kw"] = working["kw"].shift(1)
    working["delta_kw"] = working["kw"] - working["prev_kw"]

    overnight = working[working["time"].map(lambda value: in_time_window(value, alert_start, alert_end))].copy()
    if overnight.empty:
        return []

    overnight_baseline = float(overnight["kw"].median())
    hour_baselines = overnight.groupby("hour")["kw"].median().to_dict()
    hour_counts = overnight.groupby("hour")["kw"].count().to_dict()

    events: list[dict[str, object]] = []
    for row in overnight.itertuples(index=False):
        reasons: list[str] = []
        expected = overnight_baseline
        if int(hour_counts.get(row.hour, 0)) >= 3:
            expected = max(expected, float(hour_baselines.get(row.hour, overnight_baseline)))
        excess_kw = float(row.kw - expected)

        if row.kw >= max(min_kw, expected * alert_multiplier):
            reasons.append("overnight load is much higher than the normal pattern")

        if pd.notna(row.prev_kw) and row.delta_kw >= jump_kw and row.hour < 4:
            reasons.append("load jumps sharply around midnight")

        if not reasons:
            continue

        events.append(
            {
                "timestamp": row.start.isoformat(),
                "timestamp_label": format_event_timestamp(row.start),
                "previous_timestamp": (
                    None if pd.isna(row.prev_start) else row.prev_start.isoformat()
                ),
                "previous_timestamp_label": (
                    None if pd.isna(row.prev_start) else format_timestamp_label(row.prev_start)
                ),
                "previous_timestamp_full": (
                    None if pd.isna(row.prev_start) else format_event_timestamp(row.prev_start)
                ),
                "date": row.start.date().isoformat(),
                "kw": round(float(row.kw), 3),
                "previous_kw": None if pd.isna(row.prev_kw) else round(float(row.prev_kw), 3),
                "delta_kw": None if pd.isna(row.delta_kw) else round(float(row.delta_kw), 3),
                "is_spike": bool(pd.notna(row.delta_kw) and row.delta_kw > 0),
                "expected_kw": round(expected, 3),
                "excess_kw": round(excess_kw, 3),
                "reasons": "; ".join(reasons),
            }
        )

    events.sort(
        key=lambda event: (
            event["delta_kw"] if event["delta_kw"] is not None else 0,
            event["excess_kw"],
            event["kw"],
        ),
        reverse=True,
    )
    return events


def instant_of(value: object) -> float:
    """A reading's moment as a number, for putting readings in true time order across clock changes."""
    try:
        return pd.Timestamp(str(value)).timestamp()
    except (TypeError, ValueError):
        return float("-inf")


def label_hour(hour: int) -> str:
    suffix = "a" if hour < 12 else "p"
    normalized = hour % 12 or 12
    return f"{normalized}{suffix}"


def compute_hourly_profile(df: pd.DataFrame) -> list[dict[str, object]]:
    hourly = df.groupby(df["start"].dt.hour)["kw"].median()
    available = [float(value) for value in hourly.values if pd.notna(value)]
    max_kw = max(available) if available else 0.0

    profile: list[dict[str, object]] = []
    for hour in range(24):
        value = hourly.get(hour)
        kw = None if pd.isna(value) else round(float(value), 3)
        pct = 0.0 if kw is None or max_kw == 0 else round((kw / max_kw) * 100, 1)
        profile.append(
            {
                "hour": hour,
                "label": label_hour(hour),
                "kw": kw,
                "pct": pct,
                "overnight": 0 <= hour < 6,
            }
        )
    return profile


def round_value(value: float | int | None, digits: int = 3) -> float | None:
    if value is None or pd.isna(value):
        return None
    return round(float(value), digits)


def normalize_report_date(value: str | ddate | None) -> ddate | None:
    if value is None:
        return None
    if isinstance(value, ddate):
        return value
    normalized = normalize_optional_date(value)
    if normalized is None:
        return None
    return ddate.fromisoformat(normalized)


def format_timestamp_label(value: pd.Timestamp) -> str:
    hour = value.hour % 12 or 12
    suffix = "a.m." if value.hour < 12 else "p.m."
    return f"{hour}:{value.minute:02d} {suffix}"


def format_event_timestamp(value: str | pd.Timestamp | None) -> str:
    if value is None:
        return "Unknown time"
    try:
        timestamp = pd.Timestamp(value)
    except (TypeError, ValueError):
        return str(value)
    if pd.isna(timestamp):
        return "Unknown time"
    return f"{format_date_label(timestamp.date())} at {format_timestamp_label(timestamp)}"


def format_date_label(value: ddate | None) -> str | None:
    if value is None:
        return None
    return long_date(value)


def summarize_single_day(summary: pd.DataFrame, reading_date: ddate | None) -> dict[str, object] | None:
    if reading_date is None or reading_date not in summary.index:
        return None
    row = summary.loc[reading_date]
    return {
        "date": reading_date.isoformat(),
        "label": format_date_label(reading_date),
        "total_kwh": round(float(row["total_kwh"]), 3),
        "avg_kw": round(float(row["avg_kw"]), 3),
        "min_kw": round(float(row["min_kw"]), 3),
        "max_kw": round(float(row["max_kw"]), 3),
        "night_avg_kw": round_value(row["night_avg_kw"]),
        "night_min_kw": round_value(row["night_min_kw"]),
        "night_max_kw": round_value(row["night_max_kw"]),
        "suspicious": bool(row["suspicious"]),
        "reasons": row["reasons"],
    }


def summarize_delta(current: dict[str, object] | None, reference: dict[str, object] | None) -> dict[str, object] | None:
    if current is None or reference is None:
        return None
    return {
        "total_kwh": round_value(float(current["total_kwh"]) - float(reference["total_kwh"])),
        "night_avg_kw": None
        if current["night_avg_kw"] is None or reference["night_avg_kw"] is None
        else round_value(float(current["night_avg_kw"]) - float(reference["night_avg_kw"])),
        "max_kw": round_value(float(current["max_kw"]) - float(reference["max_kw"])),
    }


def build_day_series(df: pd.DataFrame, reading_date: ddate | None) -> list[dict[str, object]]:
    if reading_date is None:
        return []
    day_frame = df[df["date"] == reading_date].sort_values("start")
    if day_frame.empty:
        return []

    series: list[dict[str, object]] = []
    for row in day_frame.itertuples(index=False):
        series.append(
            {
                "minute": int(row.start.hour * 60 + row.start.minute),
                "label": format_timestamp_label(row.start),
                "kw": round(float(row.kw), 3),
            }
        )
    return series


def find_top_jumps(df: pd.DataFrame, reading_date: ddate) -> list[dict[str, object]]:
    if df.empty:
        return []
    working = df.sort_values("start").copy()
    working["previous_start"] = working["start"].shift(1)
    working["prev_kw"] = working["kw"].shift(1)
    working["delta_kw"] = working["kw"] - working["prev_kw"]
    top = working[
        (working["date"] == reading_date) & pd.notna(working["delta_kw"]) & (working["delta_kw"] > 0)
    ].sort_values("delta_kw", ascending=False)
    jumps: list[dict[str, object]] = []
    for row in top.head(5).itertuples(index=False):
        jumps.append(
            {
                "timestamp": row.start.isoformat(),
                "time": format_timestamp_label(row.start),
                "previous_time": (
                    None if pd.isna(row.previous_start) else format_timestamp_label(row.previous_start)
                ),
                "kw": round(float(row.kw), 3),
                "previous_kw": None if pd.isna(row.prev_kw) else round(float(row.prev_kw), 3),
                "delta_kw": round(float(row.delta_kw), 3),
            }
        )
    return jumps


def build_note_date_index(account_notes: list[dict[str, object]]) -> dict[str, list[dict[str, object]]]:
    return customer_notes.DateIndex(account_notes)


def summarize_note_preview(note_body: str, limit: int = 96) -> str:
    compact = " ".join(str(note_body or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 3].rstrip() + "..."


def attach_note_metadata_to_rows(
    rows: list[dict[str, object]],
    notes_by_date: dict[str, list[dict[str, object]]],
) -> list[dict[str, object]]:
    for row in rows:
        row_notes = notes_by_date.get(str(row.get("date")), [])
        row["note_count"] = len(row_notes)
        row["has_note"] = bool(row_notes)
        row["note_preview"] = summarize_note_preview(str(row_notes[0]["body"])) if row_notes else ""
    return rows


def attach_alert_counts_to_rows(
    rows: list[dict[str, object]],
    alert_events: list[dict[str, object]],
) -> list[dict[str, object]]:
    counts: dict[str, int] = {}
    for event in alert_events:
        event_date = str(event.get("date") or "")
        if not event_date:
            continue
        counts[event_date] = counts.get(event_date, 0) + 1
    for row in rows:
        row["alert_count"] = counts.get(str(row.get("date")), 0)
    return rows


def build_spike_intervals(alert_events: list[dict[str, object]]) -> list[dict[str, object]]:
    spike_intervals: list[dict[str, object]] = []
    for event in alert_events:
        previous_kw = event.get("previous_kw")
        delta_kw = event.get("delta_kw")
        if not event.get("is_spike") or previous_kw is None or delta_kw is None:
            continue
        try:
            if float(delta_kw) <= 0:
                continue
        except (TypeError, ValueError):
            continue

        spike_intervals.append(
            {
                "timestamp": event.get("timestamp"),
                "timestamp_label": event.get("timestamp_label"),
                "previous_timestamp": event.get("previous_timestamp"),
                "previous_timestamp_label": event.get("previous_timestamp_label"),
                "previous_timestamp_full": event.get("previous_timestamp_full"),
                "date": event.get("date"),
                "kw": event.get("kw"),
                "previous_kw": previous_kw,
                "delta_kw": delta_kw,
                "expected_kw": event.get("expected_kw"),
                "excess_kw": event.get("excess_kw"),
                "reasons": event.get("reasons", ""),
            }
        )

    # Newest first, by the moment of the reading. The page offers the other orders by name.
    spike_intervals.sort(key=lambda event: instant_of(event.get("timestamp")), reverse=True)
    return spike_intervals


def attach_ranked_metadata_to_rows(
    rows: list[dict[str, object]],
    ranked_rows: list[dict[str, object]],
) -> list[dict[str, object]]:
    ranked_by_date = {str(row.get("date")): row for row in ranked_rows}
    for row in rows:
        ranked = ranked_by_date.get(str(row.get("date")))
        row["severity_score"] = 0.0 if ranked is None else float(ranked.get("severity_score") or 0.0)
        row["severity_rank"] = None if ranked is None else ranked.get("severity_rank")
    return rows


def build_day_detail(
    df: pd.DataFrame,
    summary: pd.DataFrame,
    alert_events: list[dict[str, object]],
    target_date: str | ddate | None,
    baseline_date: str | None = None,
    notes_by_date: dict[str, list[dict[str, object]]] | None = None,
) -> dict[str, object] | None:
    focus_date = normalize_report_date(target_date)
    if focus_date is None:
        return None

    current_day = summarize_single_day(summary, focus_date)
    if current_day is None:
        return None

    previous_date = focus_date - timedelta(days=1)
    baseline_day_date = normalize_report_date(baseline_date)
    previous_day = summarize_single_day(summary, previous_date)
    baseline_day = summarize_single_day(summary, baseline_day_date)
    note_bucket = (notes_by_date or {}).get(focus_date.isoformat(), [])
    return {
        "date": focus_date.isoformat(),
        "label": format_date_label(focus_date),
        "current_day": current_day,
        "previous_day": previous_day,
        "baseline_day": baseline_day,
        "vs_previous_day": summarize_delta(current_day, previous_day),
        "vs_baseline_day": summarize_delta(current_day, baseline_day),
        "series": {
            "current": build_day_series(df, focus_date),
            "previous": build_day_series(df, previous_date),
            "baseline": build_day_series(df, baseline_day_date),
        },
        "alert_events": [event for event in alert_events if event["date"] == focus_date.isoformat()][:8],
        "top_jumps": find_top_jumps(df, focus_date),
        "notes": note_bucket,
        "note_count": len(note_bucket),
    }


def build_key_findings(
    df: pd.DataFrame,
    summary: pd.DataFrame,
    alert_events: list[dict[str, object]],
    baseline: float | None,
) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []

    suspicious_days = summary[summary["suspicious"]]
    if not suspicious_days.empty:
        top_day = suspicious_days.sort_values("night_avg_kw", ascending=False).iloc[0]
        baseline_text = "your overnight baseline" if baseline is None else f"the {baseline:.2f} kW overnight baseline"
        findings.append(
            {
                "title": "Highest overnight pull",
                "detail": (
                    f"{suspicious_days.sort_values('night_avg_kw', ascending=False).index[0]} "
                    f"averaged {top_day['night_avg_kw']:.2f} kW overnight, above {baseline_text}."
                ),
            }
        )

    if alert_events:
        top_event = alert_events[0]
        jump_text = ""
        if top_event["delta_kw"] is not None and top_event["delta_kw"] > 0:
            previous_time = top_event.get("previous_timestamp_label")
            previous_text = f" from the reading at {previous_time}" if previous_time else ""
            jump_text = f" after a {top_event['delta_kw']:.2f} kW jump{previous_text}"
        findings.append(
            {
                "title": "Sharpest alert moment",
                "detail": f"{top_event.get('timestamp_label', top_event['timestamp'])} reached {top_event['kw']:.2f} kW{jump_text}.",
            }
        )

    midnight_window = df[df["start"].dt.hour.isin([0, 1, 2])]["kw"]
    dawn_window = df[df["start"].dt.hour.isin([5, 6])]["kw"]
    if not midnight_window.empty and not dawn_window.empty:
        midnight_avg = float(midnight_window.mean())
        dawn_avg = float(dawn_window.mean())
        if dawn_avg > 0:
            ratio = midnight_avg / dawn_avg
            findings.append(
                {
                    "title": "Midnight versus pre-dawn",
                    "detail": (
                        f"Midnight to 3 a.m. averages {midnight_avg:.2f} kW. "
                        f"Five to 6 a.m. averages {dawn_avg:.2f} kW."
                        + (" That is an early spike." if ratio >= 1.2 else "")
                    ),
                }
            )

    if not findings and not df.empty:
        peak = df.sort_values("kw", ascending=False).iloc[0]
        findings.append(
            {
                "title": "Peak reading",
                "detail": f"{format_event_timestamp(peak['start'])} reached {peak['kw']:.2f} kW.",
            }
        )

    return findings[:3]


def analyze_interval_data(
    input_path: str | Path,
    tz_name: str = DEFAULT_TZ,
    night_start_str: str = DEFAULT_NIGHT_START,
    night_end_str: str = DEFAULT_NIGHT_END,
    min_night_kw: float = DEFAULT_MIN_NIGHT_KW,
    night_multiplier: float = DEFAULT_NIGHT_MULTIPLIER,
    baseline_date: str | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, float | None, list[dict[str, object]]]:
    df = parse_interval_xml(input_path, tz_name=tz_name).frame
    summary = compute_daily_summary(df, night_start_str=night_start_str, night_end_str=night_end_str)
    summary_with_flags, baseline = flag_suspicious_days(
        summary,
        min_night_kw=min_night_kw,
        night_multiplier=night_multiplier,
        baseline_date=baseline_date,
    )
    alert_events = compute_alert_events(df=df)
    return df, summary_with_flags, baseline, alert_events


def analyze_history_store(
    account_number: str | None = None,
    tz_name: str = DEFAULT_TZ,
    night_start_str: str = DEFAULT_NIGHT_START,
    night_end_str: str = DEFAULT_NIGHT_END,
    min_night_kw: float = DEFAULT_MIN_NIGHT_KW,
    night_multiplier: float = DEFAULT_NIGHT_MULTIPLIER,
    baseline_date: str | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, float | None, list[dict[str, object]]]:
    """A home's readings, its days, its baseline and its flagged readings.

    Worked out once and reused while the home's readings and these rules stay the same
    (see analysis_cache). Each caller gets its own copy.
    """
    return analysis_cache.analyse(
        sys.modules[__name__],
        lambda: analyze_history_store_now(account_number, tz_name, night_start_str, night_end_str, min_night_kw, night_multiplier, baseline_date),
        account_number, tz_name, night_start_str, night_end_str, min_night_kw, night_multiplier, baseline_date,
    )


def analyze_history_store_now(
    account_number: str | None = None,
    tz_name: str = DEFAULT_TZ,
    night_start_str: str = DEFAULT_NIGHT_START,
    night_end_str: str = DEFAULT_NIGHT_END,
    min_night_kw: float = DEFAULT_MIN_NIGHT_KW,
    night_multiplier: float = DEFAULT_NIGHT_MULTIPLIER,
    baseline_date: str | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, float | None, list[dict[str, object]]]:
    """The same, read from the database and worked out now."""
    df = load_intervals_from_db(account_number=account_number, tz_name=tz_name)
    if df.empty:
        empty_summary = pd.DataFrame(
            columns=[
                "total_kwh",
                "avg_kw",
                "min_kw",
                "max_kw",
                "night_avg_kw",
                "night_min_kw",
                "night_max_kw",
                "suspicious",
                "reasons",
            ]
        )
        return df, empty_summary, None, []

    summary = compute_daily_summary(df, night_start_str=night_start_str, night_end_str=night_end_str)
    summary_with_flags, baseline = flag_suspicious_days(
        summary,
        min_night_kw=min_night_kw,
        night_multiplier=night_multiplier,
        baseline_date=baseline_date,
    )
    alert_events = compute_alert_events(df=df)
    return df, summary_with_flags, baseline, alert_events


def analyze_history_range_comparison(
    account_number: str | None, left_start: str, left_end: str, right_start: str, right_end: str, *,
    tz_name: str = DEFAULT_TZ, night_start_str: str = DEFAULT_NIGHT_START,
    night_end_str: str = DEFAULT_NIGHT_END, min_night_kw: float = DEFAULT_MIN_NIGHT_KW,
    night_multiplier: float = DEFAULT_NIGHT_MULTIPLIER, baseline_date: str | None = None,
) -> dict[str, object]:
    df, summary, _, _ = analyze_history_store(account_number, tz_name, night_start_str, night_end_str, min_night_kw, night_multiplier, baseline_date)
    if summary.empty:
        raise ValueError("There is not enough saved history to compare yet.")
    def parse_date(value: str) -> pd.Timestamp:
        try:
            return pd.Timestamp(datetime.strptime(value, "%Y-%m-%d").date())
        except (TypeError, ValueError):
            raise ValueError("Choose valid start and end dates for both periods.")
    ranges = [(parse_date(left_start), parse_date(left_end)), (parse_date(right_start), parse_date(right_end))]
    if any(start > end for start, end in ranges):
        raise ValueError("Each comparison period must start before it ends.")
    summaries, baselines = [], []
    for start, end in ranges:
        selected_df = df[(df["start"].dt.date >= start.date()) & (df["start"].dt.date <= end.date())]
        if selected_df.empty:
            raise ValueError("One of those periods has no saved readings.")
        period_summary = compute_daily_summary(selected_df, night_start_str, night_end_str)
        period_summary, period_baseline = flag_suspicious_days(period_summary, min_night_kw, night_multiplier, baseline_date)
        summaries.append(period_summary)
        baselines.append(period_baseline)
    return build_interval_comparison(summaries[0], summaries[1], baselines[0], baselines[1], f"{long_date(left_start)} to {long_date(left_end)}", f"{long_date(right_start)} to {long_date(right_end)}")


def build_output_path(input_path: Path) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return OUTPUT_DIR / f"{input_path.stem}-{timestamp}-{uuid4().hex[:8]}.csv"


def build_compare_output_path(left_input_path: Path, right_input_path: Path) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return OUTPUT_DIR / (
        f"{left_input_path.stem}-vs-{right_input_path.stem}-{timestamp}-{uuid4().hex[:8]}.md"
    )


def build_json_report_path(report_path: Path) -> Path:
    return report_path.with_suffix(".json")


def normalize_report_filename(value: str | Path) -> str:
    filename = Path(value).name
    if filename != str(value) or Path(filename).suffix.lower() not in {".csv", ".json", ".md"}:
        raise ValueError("That report file is not available.")
    return filename


def register_report_artifacts(account_number: str | None, paths: list[Path]) -> None:
    filenames = [normalize_report_filename(path.name) for path in paths]
    timestamp = timestamp_now()
    with get_db_connection() as conn:
        account = get_or_create_account(conn, account_number)
        for filename in filenames:
            conn.execute(
                """
                INSERT INTO report_artifacts (filename, account_id, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(filename) DO UPDATE SET
                    account_id = excluded.account_id,
                    created_at = excluded.created_at
                """,
                (filename, account["id"], timestamp),
            )
        conn.commit()


def get_report_artifact_account_number(filename: str) -> str | None:
    normalized_filename = normalize_report_filename(filename)
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT accounts.account_number
            FROM report_artifacts
            JOIN accounts ON accounts.id = report_artifacts.account_id
            WHERE report_artifacts.filename = ?
            """,
            (normalized_filename,),
        ).fetchone()
    return None if row is None else str(row["account_number"])


def build_report_downloads(report_path: Path | None) -> list[dict[str, str]]:
    if report_path is None:
        return []

    downloads = [
        {
            "label": report_path.suffix.lstrip(".").upper() or "Report",
            "filename": report_path.name,
        }
    ]
    json_path = build_json_report_path(report_path)
    if json_path.name != report_path.name:
        downloads.append({"label": "JSON", "filename": json_path.name})
    return downloads


def build_analysis_settings_snapshot(settings: dict[str, object]) -> dict[str, object]:
    return {
        "tz": settings["tz"],
        "night_start": settings["night_start"],
        "night_end": settings["night_end"],
        "min_night_kw": float(settings["min_night_kw"]),
        "night_multiplier": float(settings["night_multiplier"]),
        "alert_window_start": DEFAULT_ALERT_WINDOW_START,
        "alert_window_end": DEFAULT_ALERT_WINDOW_END,
        "alert_min_kw": DEFAULT_ALERT_MIN_KW,
        "alert_multiplier": DEFAULT_ALERT_MULTIPLIER,
        "alert_jump_kw": DEFAULT_ALERT_JUMP_KW,
    }


def build_ranked_suspicious_days(
    summary_rows: list[dict[str, object]],
    alert_events: list[dict[str, object]],
    baseline: float | None,
    settings: dict[str, object],
) -> list[dict[str, object]]:
    alert_counts: dict[str, int] = {}
    for event in alert_events:
        reading_date = str(event["date"])
        alert_counts[reading_date] = alert_counts.get(reading_date, 0) + 1

    min_night_kw = float(settings["min_night_kw"])
    night_multiplier = float(settings["night_multiplier"])
    baseline_threshold = None if baseline is None else float(baseline) * night_multiplier

    ranked: list[dict[str, object]] = []
    for row in summary_rows:
        if not row["suspicious"]:
            continue

        night_avg = row["night_avg_kw"]
        alert_count = alert_counts.get(str(row["date"]), 0)
        baseline_ratio = None
        if night_avg is not None and baseline not in (None, 0):
            baseline_ratio = round(float(night_avg) / float(baseline), 3)

        threshold_gap_kw = None
        if night_avg is not None:
            threshold_gap_kw = round(max(0.0, float(night_avg) - min_night_kw), 3)

        baseline_gap_kw = None
        if night_avg is not None and baseline_threshold is not None:
            baseline_gap_kw = round(max(0.0, float(night_avg) - baseline_threshold), 3)

        severity_score = round(
            max(0.0, float(night_avg or 0.0) - min_night_kw)
            + max(0.0, float((baseline_ratio or 1.0) - 1.0))
            + (alert_count * 0.25)
            + (float(row["max_kw"]) * 0.1),
            3,
        )

        ranked.append(
            {
                **row,
                "alert_count": alert_count,
                "baseline_ratio": baseline_ratio,
                "threshold_gap_kw": threshold_gap_kw,
                "baseline_gap_kw": baseline_gap_kw,
                "severity_score": severity_score,
            }
        )

    ranked.sort(
        key=lambda row: (
            float(row["severity_score"]),
            float(row["baseline_ratio"] or 0.0),
            float(row["night_avg_kw"] or 0.0),
            float(row["max_kw"]),
            int(row["alert_count"]),
        ),
        reverse=True,
    )
    for index, row in enumerate(ranked, start=1):
        row["severity_rank"] = index
    return ranked


def build_analysis_snapshot(
    subject_name: str,
    df: pd.DataFrame,
    summary: pd.DataFrame,
    alert_events: list[dict[str, object]],
    baseline: float | None,
    report_path: Path | None,
    settings: dict[str, object],
    weather_contexts: dict[str, dict[str, object]] | None = None,
) -> dict[str, object]:
    rows = serialize_summary(summary)
    weather_contexts = weather_contexts or {}
    suspicious_rows = [row for row in rows if row["suspicious"]]
    ranked_suspicious_days = build_ranked_suspicious_days(rows, alert_events, baseline, settings)
    attach_weather_context_to_rows(suspicious_rows, weather_contexts)
    attach_weather_context_to_rows(ranked_suspicious_days, weather_contexts)
    coverage_start = df["date"].min().isoformat() if not df.empty else None
    coverage_end = df["date"].max().isoformat() if not df.empty else None
    focus_date = ranked_suspicious_days[0]["date"] if ranked_suspicious_days else choose_focus_date(rows)
    return {
        "input_file": subject_name,
        "report_file": None if report_path is None else report_path.name,
        "report_files": build_report_downloads(report_path),
        "analysis_generated_at": timestamp_now(),
        "baseline": None if baseline is None else round(float(baseline), 3),
        "summary_rows": rows,
        "suspicious_rows": suspicious_rows,
        "ranked_suspicious_days": ranked_suspicious_days,
        "alert_events": alert_events,
        "spike_intervals": build_spike_intervals(alert_events),
        "hourly_profile": compute_hourly_profile(df),
        "key_findings": build_key_findings(df, summary, alert_events, baseline),
        "days_analyzed": int(summary.shape[0]),
        "coverage_start": coverage_start,
        "coverage_end": coverage_end,
        "settings": build_analysis_settings_snapshot(settings),
        "focus_date": focus_date,
    }


def save_json_report(report_path: Path, payload: dict[str, object]) -> Path:
    json_path = build_json_report_path(report_path)
    json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return json_path


def analyze_interval_file(
    input_path: str | Path,
    output_path: str | Path | None = None,
    tz_name: str = DEFAULT_TZ,
    night_start_str: str = DEFAULT_NIGHT_START,
    night_end_str: str = DEFAULT_NIGHT_END,
    min_night_kw: float = DEFAULT_MIN_NIGHT_KW,
    night_multiplier: float = DEFAULT_NIGHT_MULTIPLIER,
    baseline_date: str | None = None,
    account_number: str | None = None,
) -> tuple[pd.DataFrame, float | None, Path]:
    ensure_data_dirs()

    input_path = Path(input_path)
    report_path = Path(output_path) if output_path else build_output_path(input_path)

    settings = {
        "tz": tz_name,
        "night_start": night_start_str,
        "night_end": night_end_str,
        "min_night_kw": min_night_kw,
        "night_multiplier": night_multiplier,
    }
    df, summary_with_flags, baseline, alert_events = analyze_interval_data(
        input_path=input_path,
        tz_name=tz_name,
        night_start_str=night_start_str,
        night_end_str=night_end_str,
        min_night_kw=min_night_kw,
        night_multiplier=night_multiplier,
        baseline_date=baseline_date,
    )
    weather_contexts = load_weather_contexts_for_suspicious_days(summary_with_flags, account_number, tz_name)
    report_summary = attach_weather_context_to_summary(summary_with_flags, weather_contexts)
    report_summary.to_csv(report_path, index=True)
    save_json_report(
        report_path,
        build_analysis_snapshot(
            input_path.name,
            df,
            report_summary,
            alert_events,
            baseline,
            report_path,
            settings,
            weather_contexts=weather_contexts,
        ),
    )
    return report_summary, baseline, report_path


def summarize_monthly_usage(summary: pd.DataFrame) -> pd.DataFrame:
    if summary.empty:
        return pd.DataFrame(
            columns=[
                "period_start",
                "period_end",
                "total_kwh",
                "overnight_baseline_kw",
                "flagged_nights",
                "days_in_period",
            ]
        )

    working = summary.reset_index()
    working = working.rename(columns={working.columns[0]: "date"})
    working["month"] = pd.to_datetime(working["date"]).dt.to_period("M")

    monthly = working.groupby("month").agg(
        period_start=("date", "min"),
        period_end=("date", "max"),
        total_kwh=("total_kwh", "sum"),
        overnight_baseline_kw=("night_avg_kw", "median"),
        flagged_nights=("suspicious", "sum"),
        days_in_period=("date", "count"),
    )
    monthly["flagged_nights"] = monthly["flagged_nights"].fillna(0).astype(int)
    return monthly


def format_month_period(period: pd.Period) -> str:
    return period.to_timestamp().strftime("%B %Y")


def calculate_delta(reference: float | int | None, current: float | int | None) -> float | None:
    if reference is None or current is None:
        return None
    if pd.isna(reference) or pd.isna(current):
        return None
    return float(current) - float(reference)


def calculate_percent_change(reference: float | int | None, current: float | int | None) -> float | None:
    if reference is None or current is None:
        return None
    if pd.isna(reference) or pd.isna(current):
        return None
    reference_value = float(reference)
    if reference_value == 0:
        return None
    return ((float(current) - reference_value) / reference_value) * 100.0


def count_month_matches(left_periods: list[pd.Period], right_periods: set[pd.Period], offset_months: int) -> int:
    return sum(1 for period in left_periods if period + offset_months in right_periods)


def select_best_month_offset(
    offsets: set[int],
    left_periods: list[pd.Period],
    right_periods: set[pd.Period],
) -> int | None:
    best_offset = None
    best_score: tuple[int, int, int] | None = None
    for offset in sorted(offsets):
        matches = count_month_matches(left_periods, right_periods, offset)
        if matches == 0:
            continue
        score = (matches, -abs(offset), 1 if offset >= 0 else 0)
        if best_score is None or score > best_score:
            best_offset = offset
            best_score = score
    return best_offset


def choose_comparison_alignment(left_monthly: pd.DataFrame, right_monthly: pd.DataFrame) -> dict[str, object]:
    left_periods = list(left_monthly.index)
    right_periods = list(right_monthly.index)
    right_period_set = set(right_periods)

    if not left_periods or not right_periods:
        raise ValueError("Both files need at least one month of interval data to compare.")

    year_offsets = {
        right.ordinal - left.ordinal
        for left in left_periods
        for right in right_periods
        if right.ordinal != left.ordinal and left.month == right.month and (right.ordinal - left.ordinal) % 12 == 0
    }
    year_offset = select_best_month_offset(year_offsets, left_periods, right_period_set)
    if year_offset is not None:
        return {
            "offset_months": year_offset,
            "alignment_mode": "year_over_year",
            "alignment_label": "year-over-year",
        }

    month_offsets = {-1, 1}
    month_offset = select_best_month_offset(month_offsets, left_periods, right_period_set)
    if month_offset is not None:
        return {
            "offset_months": month_offset,
            "alignment_mode": "month_over_month",
            "alignment_label": "month-over-month",
        }

    generic_offsets = {right.ordinal - left.ordinal for left in left_periods for right in right_periods}
    generic_offset = select_best_month_offset(generic_offsets, left_periods, right_period_set)
    if generic_offset is None:
        raise ValueError("The two files do not share any comparable monthly periods.")
    if generic_offset == 0:
        return {
            "offset_months": generic_offset,
            "alignment_mode": "same_period",
            "alignment_label": "same-period",
        }
    return {
        "offset_months": generic_offset,
        "alignment_mode": "period_shift",
        "alignment_label": f"{abs(generic_offset)}-month shift",
    }


def build_comparison_rows(
    left_monthly: pd.DataFrame,
    right_monthly: pd.DataFrame,
    offset_months: int,
) -> tuple[list[dict[str, object]], list[str], list[str]]:
    rows: list[dict[str, object]] = []
    matched_right_periods: set[pd.Period] = set()

    for left_period, left_row in left_monthly.iterrows():
        right_period = left_period + offset_months
        if right_period not in right_monthly.index:
            continue
        right_row = right_monthly.loc[right_period]
        matched_right_periods.add(right_period)
        rows.append(
            {
                "left_period": str(left_period),
                "right_period": str(right_period),
                "left_period_label": format_month_period(left_period),
                "right_period_label": format_month_period(right_period),
                "comparison_label": f"{format_month_period(left_period)} vs {format_month_period(right_period)}",
                "left_total_kwh": round(float(left_row["total_kwh"]), 3),
                "right_total_kwh": round(float(right_row["total_kwh"]), 3),
                "total_kwh_delta": round(float(right_row["total_kwh"] - left_row["total_kwh"]), 3),
                "total_kwh_delta_pct": calculate_percent_change(left_row["total_kwh"], right_row["total_kwh"]),
                "left_overnight_baseline_kw": None
                if pd.isna(left_row["overnight_baseline_kw"])
                else round(float(left_row["overnight_baseline_kw"]), 3),
                "right_overnight_baseline_kw": None
                if pd.isna(right_row["overnight_baseline_kw"])
                else round(float(right_row["overnight_baseline_kw"]), 3),
                "overnight_baseline_delta_kw": calculate_delta(
                    left_row["overnight_baseline_kw"], right_row["overnight_baseline_kw"]
                ),
                "overnight_baseline_delta_pct": calculate_percent_change(
                    left_row["overnight_baseline_kw"], right_row["overnight_baseline_kw"]
                ),
                "left_flagged_nights": int(left_row["flagged_nights"]),
                "right_flagged_nights": int(right_row["flagged_nights"]),
                "flagged_nights_delta": int(right_row["flagged_nights"] - left_row["flagged_nights"]),
                "left_period_start": left_row["period_start"].isoformat(),
                "left_period_end": left_row["period_end"].isoformat(),
                "right_period_start": right_row["period_start"].isoformat(),
                "right_period_end": right_row["period_end"].isoformat(),
            }
        )

    if not rows:
        raise ValueError("The two files do not share any comparable monthly periods.")

    left_only = [format_month_period(period) for period in left_monthly.index if period + offset_months not in right_monthly.index]
    right_only = [format_month_period(period) for period in right_monthly.index if period not in matched_right_periods]
    return rows, left_only, right_only


def build_comparison_overview(
    rows: list[dict[str, object]],
    left_baseline: float | None,
    right_baseline: float | None,
) -> dict[str, object]:
    left_total_kwh = round(sum(float(row["left_total_kwh"]) for row in rows), 3)
    right_total_kwh = round(sum(float(row["right_total_kwh"]) for row in rows), 3)
    left_flagged_nights = sum(int(row["left_flagged_nights"]) for row in rows)
    right_flagged_nights = sum(int(row["right_flagged_nights"]) for row in rows)
    baseline_delta_kw = calculate_delta(left_baseline, right_baseline)
    baseline_delta_pct = calculate_percent_change(left_baseline, right_baseline)
    return {
        "matched_periods": len(rows),
        "left_total_kwh": left_total_kwh,
        "right_total_kwh": right_total_kwh,
        "total_kwh_delta": round(right_total_kwh - left_total_kwh, 3),
        "total_kwh_delta_pct": calculate_percent_change(left_total_kwh, right_total_kwh),
        "left_flagged_nights": left_flagged_nights,
        "right_flagged_nights": right_flagged_nights,
        "flagged_nights_delta": right_flagged_nights - left_flagged_nights,
        "left_baseline_kw": None if left_baseline is None else round(float(left_baseline), 3),
        "right_baseline_kw": None if right_baseline is None else round(float(right_baseline), 3),
        "baseline_delta_kw": None if baseline_delta_kw is None else round(float(baseline_delta_kw), 3),
        "baseline_delta_pct": None if baseline_delta_pct is None else round(float(baseline_delta_pct), 1),
    }


def build_major_delta_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    candidates: list[tuple[float, dict[str, object]]] = []
    for row in rows:
        total_kwh_pct = row["total_kwh_delta_pct"]
        baseline_delta_kw = row["overnight_baseline_delta_kw"]
        flagged_delta = row["flagged_nights_delta"]

        exceeds_threshold = (
            (total_kwh_pct is not None and abs(float(total_kwh_pct)) >= COMPARE_MAJOR_DELTA_KWH_PCT)
            or (baseline_delta_kw is not None and abs(float(baseline_delta_kw)) >= COMPARE_MAJOR_DELTA_BASELINE_KW)
            or abs(int(flagged_delta)) >= COMPARE_MAJOR_DELTA_FLAGGED_NIGHTS
        )
        if not exceeds_threshold:
            continue

        score = 0.0
        if total_kwh_pct is not None:
            score += abs(float(total_kwh_pct)) / COMPARE_MAJOR_DELTA_KWH_PCT
        if baseline_delta_kw is not None:
            score += abs(float(baseline_delta_kw)) / COMPARE_MAJOR_DELTA_BASELINE_KW
        score += abs(int(flagged_delta)) / COMPARE_MAJOR_DELTA_FLAGGED_NIGHTS
        candidates.append((score, row))

    candidates.sort(key=lambda item: item[0], reverse=True)
    return [row for _, row in candidates[:5]]


def build_interval_comparison(
    left_summary: pd.DataFrame,
    right_summary: pd.DataFrame,
    left_baseline: float | None,
    right_baseline: float | None,
    left_label: str,
    right_label: str,
) -> dict[str, object]:
    left_monthly = summarize_monthly_usage(left_summary)
    right_monthly = summarize_monthly_usage(right_summary)
    alignment = choose_comparison_alignment(left_monthly, right_monthly)
    rows, left_only, right_only = build_comparison_rows(
        left_monthly,
        right_monthly,
        int(alignment["offset_months"]),
    )
    return {
        "left_label": left_label,
        "right_label": right_label,
        "alignment_mode": alignment["alignment_mode"],
        "alignment_label": alignment["alignment_label"],
        "offset_months": alignment["offset_months"],
        "rows": rows,
        "overview": build_comparison_overview(rows, left_baseline, right_baseline),
        "major_deltas": build_major_delta_rows(rows),
        "left_only_periods": left_only,
        "right_only_periods": right_only,
    }


def format_number(value: float | int | None, digits: int = 1, suffix: str = "") -> str:
    if value is None or pd.isna(value):
        return "n/a"
    return f"{float(value):,.{digits}f}{suffix}"


def format_signed_number(value: float | int | None, digits: int = 1, suffix: str = "") -> str:
    if value is None or pd.isna(value):
        return "n/a"
    return f"{float(value):+,.{digits}f}{suffix}"


def format_percent(value: float | int | None, digits: int = 1) -> str:
    if value is None or pd.isna(value):
        return "n/a"
    return f"{float(value):+,.{digits}f}%"


def render_comparison_markdown(comparison: dict[str, object]) -> str:
    overview = comparison["overview"]
    rows = comparison["rows"]
    lines = [
        "# Duke interval comparison",
        "",
        f"Compared `{comparison['left_label']}` to `{comparison['right_label']}` using {comparison['alignment_label']} monthly alignment.",
        "",
        f"- Matched months: {overview['matched_periods']}",
        (
            f"- Total kWh: {format_number(overview['left_total_kwh'], 1)} -> "
            f"{format_number(overview['right_total_kwh'], 1)} "
            f"({format_signed_number(overview['total_kwh_delta'], 1)} / {format_percent(overview['total_kwh_delta_pct'])})"
        ),
        (
            f"- Overnight baseline: {format_number(overview['left_baseline_kw'], 2, ' kW')} -> "
            f"{format_number(overview['right_baseline_kw'], 2, ' kW')} "
            f"({format_signed_number(overview['baseline_delta_kw'], 2, ' kW')} / {format_percent(overview['baseline_delta_pct'])})"
        ),
        (
            f"- Flagged nights: {overview['left_flagged_nights']} -> "
            f"{overview['right_flagged_nights']} "
            f"({overview['flagged_nights_delta']:+d})"
        ),
        "",
        "Biggest follow-up points:",
    ]

    major_deltas = comparison["major_deltas"]
    if major_deltas:
        for row in major_deltas:
            lines.append(
                (
                    f"- {row['comparison_label']}: total kWh {format_percent(row['total_kwh_delta_pct'])}, "
                    f"overnight baseline {format_signed_number(row['overnight_baseline_delta_kw'], 2, ' kW')}, "
                    f"flagged nights {int(row['flagged_nights_delta']):+d}"
                )
            )
    else:
        lines.append("- No monthly swings crossed the review thresholds.")

    if comparison["left_only_periods"] or comparison["right_only_periods"]:
        lines.extend(["", "Unmatched months left out of the side-by-side totals:"])
        if comparison["left_only_periods"]:
            lines.append(f"- Left file only: {', '.join(comparison['left_only_periods'])}")
        if comparison["right_only_periods"]:
            lines.append(f"- Right file only: {', '.join(comparison['right_only_periods'])}")

    lines.extend(
        [
            "",
            "| Left period | Right period | Total kWh | Delta | Overnight baseline | Delta | Flagged nights | Delta |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for row in rows:
        lines.append(
            (
                f"| {row['left_period_label']} | {row['right_period_label']} | "
                f"{format_number(row['left_total_kwh'], 1)} -> {format_number(row['right_total_kwh'], 1)} | "
                f"{format_signed_number(row['total_kwh_delta'], 1)} / {format_percent(row['total_kwh_delta_pct'])} | "
                f"{format_number(row['left_overnight_baseline_kw'], 2, ' kW')} -> "
                f"{format_number(row['right_overnight_baseline_kw'], 2, ' kW')} | "
                f"{format_signed_number(row['overnight_baseline_delta_kw'], 2, ' kW')} / "
                f"{format_percent(row['overnight_baseline_delta_pct'])} | "
                f"{row['left_flagged_nights']} -> {row['right_flagged_nights']} | "
                f"{int(row['flagged_nights_delta']):+d} |"
            )
        )

    return "\n".join(lines) + "\n"


def save_comparison_artifact(report_path: Path, comparison: dict[str, object]) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    if report_path.suffix.lower() == ".csv":
        pd.DataFrame(comparison["rows"]).to_csv(report_path, index=False)
        return
    report_path.write_text(render_comparison_markdown(comparison), encoding="utf-8")


def build_web_comparison_csv_path(report_path: Path) -> Path:
    return report_path.with_suffix(".csv")


def build_comparison_downloads(report_path: Path, csv_report_path: Path | None = None) -> list[dict[str, str]]:
    downloads = [
        {
            "label": "Markdown" if report_path.suffix.lower() == ".md" else report_path.suffix.lstrip(".").upper(),
            "filename": report_path.name,
        }
    ]
    if csv_report_path is not None:
        downloads.append({"label": "CSV", "filename": csv_report_path.name})
    return downloads


def build_comparison_packet_context(
    comparison: dict[str, object],
    report_path: Path,
    csv_report_path: Path | None = None,
) -> dict[str, object]:
    overview = comparison["overview"]
    total_kwh_detail = (
        f"{format_number(overview['left_total_kwh'], 1, ' kWh')} to "
        f"{format_number(overview['right_total_kwh'], 1, ' kWh')} "
        f"({format_percent(overview['total_kwh_delta_pct'])})."
    )
    baseline_detail = (
        f"{format_number(overview['left_baseline_kw'], 2, ' kW')} to "
        f"{format_number(overview['right_baseline_kw'], 2, ' kW')} "
        f"({format_percent(overview['baseline_delta_pct'])})."
    )
    flagged_delta = int(overview["flagged_nights_delta"])
    metrics = [
        {
            "label": "Matched months",
            "value": str(overview["matched_periods"]),
            "detail": f"Compared with {comparison['alignment_label']} matching.",
        },
        {
            "label": "Total kWh change",
            "value": format_signed_number(overview["total_kwh_delta"], 1, " kWh"),
            "detail": total_kwh_detail,
        },
        {
            "label": "Overnight baseline shift",
            "value": format_signed_number(overview["baseline_delta_kw"], 2, " kW"),
            "detail": baseline_detail,
        },
        {
            "label": "Flagged-night change",
            "value": f"{flagged_delta:+d}",
            "detail": (
                f"{overview['left_flagged_nights']} to {overview['right_flagged_nights']} flagged nights."
            ),
        },
    ]

    follow_up_points = [
        {
            "label": row["comparison_label"],
            "detail": (
                f"Total kWh {format_percent(row['total_kwh_delta_pct'])}, "
                f"overnight baseline {format_signed_number(row['overnight_baseline_delta_kw'], 2, ' kW')}, "
                f"flagged nights {int(row['flagged_nights_delta']):+d}."
            ),
        }
        for row in comparison["major_deltas"]
    ]
    if not follow_up_points:
        follow_up_points.append(
            {
                "label": "No large monthly swing",
                "detail": "The matched months stayed below the review thresholds for kWh, baseline, and flagged nights.",
            }
        )

    matched_rows = [
        {
            "label": row["comparison_label"],
            "total_kwh": (
                f"{format_number(row['left_total_kwh'], 1)} to "
                f"{format_number(row['right_total_kwh'], 1)}"
            ),
            "total_delta": (
                f"{format_signed_number(row['total_kwh_delta'], 1)} / "
                f"{format_percent(row['total_kwh_delta_pct'])}"
            ),
            "overnight_baseline": (
                f"{format_number(row['left_overnight_baseline_kw'], 2, ' kW')} to "
                f"{format_number(row['right_overnight_baseline_kw'], 2, ' kW')}"
            ),
            "baseline_delta": (
                f"{format_signed_number(row['overnight_baseline_delta_kw'], 2, ' kW')} / "
                f"{format_percent(row['overnight_baseline_delta_pct'])}"
            ),
            "flagged_nights": f"{row['left_flagged_nights']} to {row['right_flagged_nights']}",
            "flagged_delta": f"{int(row['flagged_nights_delta']):+d}",
        }
        for row in comparison["rows"]
    ]

    return {
        "report_file": report_path.name,
        "report_files": build_comparison_downloads(report_path, csv_report_path),
        "left_label": comparison["left_label"],
        "right_label": comparison["right_label"],
        "alignment_label": comparison["alignment_label"],
        "metrics": metrics,
        "follow_up_points": follow_up_points,
        "matched_rows": matched_rows,
        "left_only_periods": comparison["left_only_periods"],
        "right_only_periods": comparison["right_only_periods"],
    }


def analyze_interval_file_comparison(
    left_input_path: str | Path,
    right_input_path: str | Path,
    output_path: str | Path | None = None,
    tz_name: str = DEFAULT_TZ,
    night_start_str: str = DEFAULT_NIGHT_START,
    night_end_str: str = DEFAULT_NIGHT_END,
    min_night_kw: float = DEFAULT_MIN_NIGHT_KW,
    night_multiplier: float = DEFAULT_NIGHT_MULTIPLIER,
) -> tuple[dict[str, object], Path]:
    ensure_data_dirs()

    left_input_path = Path(left_input_path)
    right_input_path = Path(right_input_path)
    report_path = Path(output_path) if output_path else build_compare_output_path(left_input_path, right_input_path)

    _, left_summary, left_baseline, _ = analyze_interval_data(
        input_path=left_input_path,
        tz_name=tz_name,
        night_start_str=night_start_str,
        night_end_str=night_end_str,
        min_night_kw=min_night_kw,
        night_multiplier=night_multiplier,
    )
    _, right_summary, right_baseline, _ = analyze_interval_data(
        input_path=right_input_path,
        tz_name=tz_name,
        night_start_str=night_start_str,
        night_end_str=night_end_str,
        min_night_kw=min_night_kw,
        night_multiplier=night_multiplier,
    )

    comparison = build_interval_comparison(
        left_summary=left_summary,
        right_summary=right_summary,
        left_baseline=left_baseline,
        right_baseline=right_baseline,
        left_label=left_input_path.name,
        right_label=right_input_path.name,
    )
    save_comparison_artifact(report_path, comparison)
    return comparison, report_path


def print_human_report(summary: pd.DataFrame, baseline: float | None) -> None:
    print("")
    print("=== OVERNIGHT LOAD REPORT ===")
    print("")
    if baseline is None:
        print("No valid overnight intervals were found, so there is no baseline yet.")
    else:
        print(f"Estimated overnight baseline: {baseline:.2f} kW")
    print(FLAGGED_INTERVAL_CAVEAT)
    print("")

    suspicious_days = summary[summary["suspicious"]]
    if suspicious_days.empty:
        print("No days were flagged with the current thresholds.")
        return

    print("Days worth a closer look:")
    for reading_date, row in suspicious_days.iterrows():
        print(
            f"  {reading_date} | total_kWh={row['total_kwh']:.1f} | "
            f"night_avg_kw={row['night_avg_kw']:.2f} | min_kw={row['min_kw']:.2f} | max_kw={row['max_kw']:.2f}"
        )
        if row["reasons"]:
            print(f"    reasons: {row['reasons']}")
        weather_context = row.get("weather_context", "")
        if weather_context:
            print(f"    weather: {weather_context}")
    print("")


def print_comparison_report(comparison: dict[str, object], report_path: Path) -> None:
    overview = comparison["overview"]
    print("")
    print("=== UTILITY EXPORT COMPARISON ===")
    print(FLAGGED_INTERVAL_CAVEAT)
    print("")
    print(
        f"Aligned {overview['matched_periods']} month(s) using {comparison['alignment_label']} matching."
    )
    print(
        f"Total kWh: {format_number(overview['left_total_kwh'], 1)} -> "
        f"{format_number(overview['right_total_kwh'], 1)} "
        f"({format_signed_number(overview['total_kwh_delta'], 1)} / {format_percent(overview['total_kwh_delta_pct'])})"
    )
    print(
        f"Overnight baseline: {format_number(overview['left_baseline_kw'], 2, ' kW')} -> "
        f"{format_number(overview['right_baseline_kw'], 2, ' kW')} "
        f"({format_signed_number(overview['baseline_delta_kw'], 2, ' kW')} / {format_percent(overview['baseline_delta_pct'])})"
    )
    print(
        f"Flagged nights: {overview['left_flagged_nights']} -> "
        f"{overview['right_flagged_nights']} "
        f"({overview['flagged_nights_delta']:+d})"
    )
    if comparison["major_deltas"]:
        print("")
        print("Months worth a closer look:")
        for row in comparison["major_deltas"]:
            print(
                f"  {row['comparison_label']} | total_kWh={format_percent(row['total_kwh_delta_pct'])} | "
                f"baseline={format_signed_number(row['overnight_baseline_delta_kw'], 2, ' kW')} | "
                f"flagged_nights={int(row['flagged_nights_delta']):+d}"
            )
    if comparison["left_only_periods"] or comparison["right_only_periods"]:
        print("")
        if comparison["left_only_periods"]:
            print(f"Left-only months excluded: {', '.join(comparison['left_only_periods'])}")
        if comparison["right_only_periods"]:
            print(f"Right-only months excluded: {', '.join(comparison['right_only_periods'])}")
    print("")
    print(f"Comparison artifact saved to: {report_path}")


def list_input_files(limit: int = 100) -> list[str]:
    ensure_data_dirs()
    files = [path.relative_to(INPUT_DIR).as_posix() for path in INPUT_DIR.rglob("*.xml")]
    return sorted(files)[:limit]


REPORT_FILE_STAMP = re.compile(r"-(\d{8}-\d{6}-\d{6})-[0-9a-f]{8}(?:\.[a-z]+)+$")


def report_file_made_at(path: Path) -> str:
    """When a report was made, from the time written into its name, so a copied or restored file keeps its place."""
    stamp = REPORT_FILE_STAMP.search(path.name)
    if stamp:
        return stamp.group(1)
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y%m%d-%H%M%S-%f")


def list_report_files(limit: int = 20) -> list[str]:
    """Saved reports, newest first by when each was made, not by the alphabet of their names."""
    ensure_data_dirs()
    files = [
        path
        for path in OUTPUT_DIR.iterdir()
        if path.is_file() and path.suffix.lower() in {".csv", ".json", ".md"}
    ]
    files.sort(key=lambda path: (report_file_made_at(path), path.name), reverse=True)
    return [path.name for path in files[:limit]]


def resolve_input_file(relative_path: str) -> Path:
    candidate = (INPUT_DIR / relative_path).resolve()
    base = INPUT_DIR.resolve()
    if candidate == base or not candidate.is_relative_to(base):
        raise ValueError("That file is outside the saved history folder.")
    if not candidate.exists():
        raise FileNotFoundError("That file could not be found.")
    if candidate.suffix.lower() not in ALLOWED_SUFFIXES:
        raise ValueError("That file format is not supported yet.")
    return candidate


def save_uploaded_file(uploaded_file) -> Path:
    if uploaded_file is None or not uploaded_file.filename:
        raise ValueError("Choose a usage history file.")

    filename = secure_filename(uploaded_file.filename)
    if not filename:
        filename = f"interval-{uuid4().hex}.xml"
    if Path(filename).suffix.lower() not in ALLOWED_SUFFIXES:
        raise ValueError("That file format is not supported yet.")

    # Every stored upload gets an unguessable suffix so one customer's file name
    # can never be predicted or collide with another customer's upload.
    stem = Path(filename).stem[:80] or "interval"
    destination = INPUT_DIR / f"{stem}-{uuid4().hex}{Path(filename).suffix.lower()}"
    uploaded_file.save(destination)
    return destination


def serialize_summary(summary: pd.DataFrame) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for reading_date, row in summary.iterrows():
        rows.append(
            {
                "date": reading_date.isoformat(),
                "total_kwh": round(float(row["total_kwh"]), 3),
                "avg_kw": round(float(row["avg_kw"]), 3),
                "min_kw": round(float(row["min_kw"]), 3),
                "max_kw": round(float(row["max_kw"]), 3),
                "night_avg_kw": None if pd.isna(row["night_avg_kw"]) else round(float(row["night_avg_kw"]), 3),
                "night_min_kw": None if pd.isna(row["night_min_kw"]) else round(float(row["night_min_kw"]), 3),
                "night_max_kw": None if pd.isna(row["night_max_kw"]) else round(float(row["night_max_kw"]), 3),
                "suspicious": bool(row["suspicious"]),
                "reasons": row["reasons"],
            }
        )
    return rows


def choose_focus_date(summary_rows: list[dict[str, object]]) -> str | None:
    flagged = [row for row in summary_rows if row["suspicious"]]
    if flagged:
        return flagged[-1]["date"]
    if summary_rows:
        return summary_rows[-1]["date"]
    return None


def highest_reading_kw(account_number: str | None) -> float | None:
    """The highest reading saved for a home, in kW. One query; no analysis."""
    with get_db_connection() as conn:
        account = conn.execute("SELECT id FROM accounts WHERE account_number = ?", (normalize_account_number(account_number),)).fetchone()
        if account is None:
            return None
        row = conn.execute(
            "SELECT MAX(wh * 3600.0 / (duration_s * 1000.0)) AS peak FROM interval_readings WHERE account_id = ? AND duration_s > 0",
            (int(account["id"]),),
        ).fetchone()
    return None if row is None or row["peak"] is None else round(float(row["peak"]), 3)


def build_inventory_comparison(
    load_summary: dict[str, object],
    df: pd.DataFrame,
    baseline: float | None,
) -> dict[str, object]:
    peak_kw = None if df.empty else round(float(df["kw"].max()), 3)
    off_gap_kw = None
    all_on_gap_kw = None
    if baseline is not None:
        off_gap_kw = round(float(baseline) - float(load_summary["off_kw"]), 3)
    if peak_kw is not None:
        all_on_gap_kw = round(float(peak_kw) - float(load_summary["all_on_kw"]), 3)
    return {
        "peak_kw": peak_kw,
        "off_gap_kw": off_gap_kw,
        "all_on_gap_kw": all_on_gap_kw,
    }


def build_settings_defaults() -> dict[str, object]:
    return {
        "tz": DEFAULT_TZ,
        "night_start": DEFAULT_NIGHT_START,
        "night_end": DEFAULT_NIGHT_END,
        "min_night_kw": DEFAULT_MIN_NIGHT_KW,
        "night_multiplier": DEFAULT_NIGHT_MULTIPLIER,
    }


def build_report_context(
    subject_name: str,
    df: pd.DataFrame,
    summary: pd.DataFrame,
    alert_events: list[dict[str, object]],
    baseline: float | None,
    report_path: Path | None,
    settings: dict[str, object],
    account: dict[str, object],
    accounts: list[dict[str, object]],
    household_profile: dict[str, object],
    load_items: list[dict[str, object]],
    account_notes: list[dict[str, object]] | None = None,
    imported_files_count: int = 0,
    import_result: dict[str, object] | None = None,
    weather_contexts: dict[str, dict[str, object]] | None = None,
) -> dict[str, object]:
    snapshot = build_analysis_snapshot(
        subject_name,
        df,
        summary,
        alert_events,
        baseline,
        report_path,
        settings,
        weather_contexts=weather_contexts,
    )
    focus_date = snapshot["focus_date"]
    load_summary = build_load_inventory_summary(load_items)
    load_overview = build_load_overview(load_items)
    note_index = build_note_date_index(account_notes or [])
    attach_alert_counts_to_rows(snapshot["summary_rows"], alert_events)
    attach_ranked_metadata_to_rows(snapshot["summary_rows"], snapshot["ranked_suspicious_days"])
    attach_note_metadata_to_rows(snapshot["summary_rows"], note_index)
    attach_note_metadata_to_rows(snapshot["suspicious_rows"], note_index)
    attach_note_metadata_to_rows(snapshot["ranked_suspicious_days"], note_index)
    initial_day_detail = build_day_detail(
        df,
        summary,
        alert_events,
        focus_date,
        baseline_date=account.get("baseline_date"),
        notes_by_date=note_index,
    )
    if initial_day_detail is not None:
        initial_day_detail["load_summary"] = load_summary
        initial_day_detail["load_overview"] = load_overview
        initial_day_detail["inventory_alignment"] = {
            "off_gap_kw": None
            if initial_day_detail["current_day"]["night_avg_kw"] is None
            else round(
                float(initial_day_detail["current_day"]["night_avg_kw"]) - float(load_summary["off_kw"]),
                3,
            ),
            "all_on_gap_kw": round(
                float(initial_day_detail["current_day"]["max_kw"]) - float(load_summary["all_on_kw"]),
                3,
            ),
        }
        # Weather is deliberately loaded by /api/day-detail after the user
        # chooses a day. Do not make an upload wait on external weather APIs.
        initial_day_detail["weather"] = None
    return {
        **snapshot,
        "baseline_date": account.get("baseline_date"),
        "imported_files_count": imported_files_count,
        "import_result": import_result,
        "initial_day_detail": initial_day_detail,
        "account": account,
        "accounts": accounts,
        "household_profile": household_profile,
        "load_items": load_items,
        "load_summary": load_summary,
        "load_overview": load_overview,
        "inventory_comparison": build_inventory_comparison(load_summary, df, baseline),
        "account_notes": account_notes or [],
        "note_day_count": sum(bool(row.get("has_note")) for row in snapshot["summary_rows"]),
    }


def history_date_range(account_number: str | None) -> dict[str, str | None]:
    """First and last local dates with saved readings, for date pickers."""
    account = find_account(account_number) if account_number else None
    if account is None:
        return {"start": None, "end": None}
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT MIN(start_epoch) AS first_epoch, MAX(start_epoch) AS last_epoch FROM interval_readings WHERE account_id = ?",
            (account["id"],),
        ).fetchone()
    if row is None or row["first_epoch"] is None:
        return {"start": None, "end": None}
    local_tz = tz.gettz(DEFAULT_TZ)
    def to_date(epoch: object) -> str:
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc).astimezone(local_tz).date().isoformat()
    return {"start": to_date(row["first_epoch"]), "end": to_date(row["last_epoch"])}


def parse_settings(form_like) -> dict[str, object]:
    return {
        "tz": clean_timezone(form_like.get("tz")),
        "night_start": clean_time_of_day(form_like.get("night_start"), "night start", default=DEFAULT_NIGHT_START),
        "night_end": clean_time_of_day(form_like.get("night_end"), "night end", default=DEFAULT_NIGHT_END),
        "min_night_kw": clean_number(
            form_like.get("min_night_kw"), "minimum night kW", minimum=0, maximum=1000, default=DEFAULT_MIN_NIGHT_KW
        ),
        "night_multiplier": clean_number(
            form_like.get("night_multiplier"), "night multiplier", minimum=1, maximum=100, default=DEFAULT_NIGHT_MULTIPLIER
        ),
    }


def has_household_profile_fields(form_like) -> bool:
    keys = {
        "address",
        "zip_code",
        "occupant_count",
        "year_built",
        "square_footage",
        "heating_system",
        "cooling_system",
        "water_heater",
        "notes",
    }
    return any(form_like.get(key) is not None for key in keys)


def build_account_view(
    account_number: str | None,
    settings: dict[str, object],
    report_path: Path | None = None,
) -> tuple[dict[str, object], dict[str, object] | None]:
    account = open_account(account_number)
    accounts = list_accounts()
    household_profile = load_household_profile(account["account_number"])
    load_items = list_load_items(account["account_number"])
    account_notes = list_account_notes(account["account_number"])
    df, summary, baseline, alert_events = analyze_history_store(
        account_number=account["account_number"],
        tz_name=settings["tz"],
        night_start_str=settings["night_start"],
        night_end_str=settings["night_end"],
        min_night_kw=settings["min_night_kw"],
        night_multiplier=settings["night_multiplier"],
        baseline_date=account.get("baseline_date"),
    )
    if df.empty:
        return account, None

    return account, build_report_context(
        "Customer history",
        df,
        summary,
        alert_events,
        baseline,
        report_path,
        settings,
        account=account,
        accounts=accounts,
        household_profile=household_profile,
        load_items=load_items,
        account_notes=account_notes,
        imported_files_count=count_imported_files(account["account_number"]),
    )


def parse_positive_int(value: str | None, default: int = 1) -> int:
    try:
        return max(1, int(value or default))
    except (TypeError, ValueError):
        return default


STAFF_LAST_ACCOUNT_SESSION_KEY = "staff_last_account"


def busiest_account_number() -> str | None:
    """The enabled account with the newest readings, so staff land where there is something to see."""
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT accounts.account_number, MAX(interval_readings.start_epoch) AS latest
            FROM accounts
            JOIN interval_readings ON interval_readings.account_id = accounts.id
            WHERE accounts.disabled_at IS NULL
            GROUP BY accounts.account_number
            ORDER BY latest DESC
            LIMIT 1
            """
        ).fetchone()
    return None if row is None else str(row["account_number"])


def choose_staff_account_number(account_number: str | None) -> str | None:
    """An explicit choice wins and is remembered; otherwise reopen the last one, then the busiest."""
    requested = (account_number or "").strip()
    if requested:
        if has_request_context() and find_account(requested):
            session[STAFF_LAST_ACCOUNT_SESSION_KEY] = normalize_account_number(requested)
        return requested
    if has_request_context():
        remembered = session.get(STAFF_LAST_ACCOUNT_SESSION_KEY)
        if remembered and find_account(str(remembered)):
            return str(remembered)
    return busiest_account_number() or first_account_number()


def first_account_number() -> str | None:
    """With no readings anywhere yet, the first enabled account in the order the list shows them."""
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT account_number FROM accounts WHERE disabled_at IS NULL ORDER BY display_name, account_number LIMIT 1"
        ).fetchone()
    return None if row is None else str(row["account_number"])


def build_account_scaffold(
    account_number: str | None,
    account_search: str | None = None,
    account_page_number: int = 1,
) -> dict[str, object]:
    account_number = choose_staff_account_number(account_number)
    account = open_account(account_number)
    account_page = list_account_page(search=account_search, page=account_page_number, per_page=10)
    household_profile = load_household_profile(account["account_number"])
    load_items = list_load_items(account["account_number"])
    data_authorizations = list_account_data_authorizations(account["account_number"])
    return {
        "account": account,
        "accounts": account_page["accounts"],
        "account_page": account_page,
        "household_profile": household_profile,
        "load_items": load_items,
        "load_summary": build_load_inventory_summary(load_items),
        "account_access": list_account_access_emails(account["account_number"]),
        "utility_connections": list_utility_connections(account["account_number"]),
        "data_authorizations": data_authorizations,
        "has_active_data_authorization": any(item["active"] for item in data_authorizations),
    }


def build_customer_account_scaffold(
    customer_user: dict[str, object],
    account_number: str | None,
    account_search: str | None = None,
    account_page_number: int = 1,
) -> dict[str, object]:
    customer_email = str(customer_user["email"])
    selected_account_number = choose_customer_account_number(customer_email, account_number)
    account_page = list_customer_account_page(
        customer_email,
        search=account_search,
        page=account_page_number,
        per_page=10,
    )
    if selected_account_number is None:
        return {
            "account": None,
            "accounts": account_page["accounts"],
            "account_page": account_page,
            "household_profile": {},
            "load_items": [],
            "load_summary": build_load_inventory_summary([]),
            "account_access": [],
            "customer_account_access": None,
            "utility_connections": [],
            "data_authorizations": [],
            "customer_data_authorization": None,
            "has_active_data_authorization": False,
        }
    account = find_account(selected_account_number) or load_account(selected_account_number)
    household_profile = load_household_profile(account["account_number"])
    load_items = list_load_items(account["account_number"])
    data_authorizations = list_account_data_authorizations(account["account_number"])
    customer_data_authorization = next(
        (
            authorization
            for authorization in data_authorizations
            if int(authorization["customer_user_id"]) == int(customer_user["id"])
        ),
        None,
    )
    return {
        "account": account,
        "accounts": account_page["accounts"],
        "account_page": account_page,
        "household_profile": household_profile,
        "load_items": load_items,
        "load_summary": build_load_inventory_summary(load_items),
        "account_access": list_account_access_emails(account["account_number"]),
        "customer_account_access": get_customer_account_access(customer_email, account["account_number"]),
        "utility_connections": list_utility_connections(account["account_number"]),
        "data_authorizations": data_authorizations,
        "customer_data_authorization": customer_data_authorization,
        "has_active_data_authorization": any(item["active"] for item in data_authorizations),
    }


def create_web_app() -> Flask:
    validate_runtime_security()
    configure_application_logging()
    app = Flask(__name__)
    app.secret_key = get_app_secret()
    app.config.update(
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=is_production_environment(),
        SESSION_COOKIE_NAME="home_energy_watch_session",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=24),
        SESSION_REFRESH_EACH_REQUEST=False,
    )
    if (os.getenv("POWER_TRUST_PROXY") or "").strip().lower() in {"1", "true", "yes"}:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    marketing_endpoints = {
        "index",
        "xcel_notification",  # Registered with Xcel on the public domain; POSTs cannot be redirected.
        "pricing_page",
        "how_it_works_page",
        "for_homeowners_page",
        "utilities_page",
        "for_commissions_page",
        "features_page",
        "for_professionals_page",
        "about_page",
        "press_page",
        "contact_page",
        "favicon_ico",
        "terms_page",
        "privacy_page",
        "utility_data_authorization_page",
        "affiliate_page",
        # The application form lives on the marketing site, so it must be answered there:
        # bouncing the POST to the app host loses the form's session (and its CSRF token).
        "affiliate_apply",
        "affiliate_terms_page",
        "affiliate_share_kit",
        "robots_txt",
        "sitemap_xml",
        "health",
        "static",
    }

    def get_csrf_token() -> str:
        token = session.get("_csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["_csrf_token"] = token
        return str(token)

    def auth_request_identity(scope: str, email: str | None) -> str:
        return auth_rate_limit_identity(scope, email, request.remote_addr)

    def account_limit_blocked(scope: str, identifier: object, max_attempts: int, window_seconds: int) -> bool:
        """A second limit keyed only on the email, so rotating IP addresses cannot
        get around the per-address limit for one account."""
        normalized = str(identifier or "").strip().lower()
        if not normalized:
            return False
        blocked = not consume_rate_limit(f"{scope}.account", normalized, max_attempts, window_seconds)["allowed"]
        if blocked:
            # Someone can trip this on purpose to block a person's sign-in, so log it
            # for alerting. The email itself is not logged.
            emit_application_log("auth.account_limit_reached", scope=scope)
        return blocked

    STAFF_CONFIRMATION_BLOCKED_MESSAGE = "Too many attempts. Wait 15 minutes, then try again."

    def staff_confirmation_blocked(staff_user: dict[str, object]) -> bool:
        """A signed-in team member is asked for their authenticator code or password again
        before a sensitive change. Without a limit, someone at an unlocked screen (or with a
        stolen session) could keep guessing. Every try counts, right or wrong."""
        return account_limit_blocked(
            "staff_confirmation", f"staff:{staff_user['id']}",
            STAFF_CONFIRMATION_ATTEMPTS, STAFF_CONFIRMATION_WINDOW_SECONDS,
        )

    def auth_limit_message(retry_after: int) -> str:
        minutes = max(1, (int(retry_after) + 59) // 60)
        return f"Too many sign-in attempts. Try again in {minutes} minute{'s' if minutes != 1 else ''}."

    @app.before_request
    def establish_request_context():
        g.request_id = uuid4().hex
        g.request_started_at = time.perf_counter()

    @app.before_request
    def expire_authenticated_session():
        if not (session.get("staff_user_id") or session.get("customer_user_id")):
            return None
        try:
            age_seconds = int(time.time()) - int(session["authenticated_at"])
        except (KeyError, TypeError, ValueError):
            age_seconds = 24 * 60 * 60
        if age_seconds < 0 or age_seconds >= 24 * 60 * 60:
            session.clear()
        return None

    @app.before_request
    def enforce_csrf_protection():
        if request.method in {"GET", "HEAD", "OPTIONS", "TRACE"}:
            return None
        if request.endpoint in {"stripe_webhook", "stripe_connect_webhook", "xcel_notification"}:
            return None
        if app.config.get("TESTING") and not app.config.get("CSRF_ENFORCE_TESTS"):
            return None
        expected = session.get("_csrf_token")
        supplied = request.headers.get("X-CSRF-Token") or request.form.get("_csrf_token")
        if expected and supplied and secrets.compare_digest(str(expected), str(supplied)):
            return None
        message = "That form has expired. Refresh the page and try again."
        if request.path.startswith("/api/") or request.is_json:
            return jsonify({"error": message}), 400
        return message, 400

    def submission_session_snapshot() -> str:
        return json.dumps({name: session[name] for name in session if name != "_flashes"}, sort_keys=True, default=str)

    @app.before_request
    def answer_repeated_submissions():
        """A form submitted twice (double click, Enter twice, a re-sent request) is done once."""
        api = sys.modules[__name__]
        key = submit_guard.key_for(api, request, session)
        if key is None:
            return None
        state, result = submit_guard.begin(api, key, request.endpoint or "")
        if state == "running":
            state, result = submit_guard.wait(api, key)
            if state in ("gone", "expired"):
                # The first request ended without a result to replay (a validation error or a failure).
                state, result = submit_guard.begin(api, key, request.endpoint or "")
        if state == "new":
            g.submit_guard_key = key
            g.submit_guard_session = submission_session_snapshot()
            return None
        if state == "done" and result:
            # Answer exactly as the first request did: same destination, same messages.
            already_shown = [list(item) for item in session.get("_flashes", [])]
            for category, message in result.get("flashes") or []:
                if [category, message] not in already_shown:
                    flash(message, category)
            emit_application_log("request.repeat_submission_replayed", endpoint=request.endpoint or "")
            return redirect(str(result["location"]), code=303)
        message = "We are still working on your first click. Wait a moment, then reload the page to see the result. Nothing was done twice."
        if request.path.startswith("/api/") or request.is_json:
            return jsonify({"error": message}), 409
        return message, 409

    @app.after_request
    def remember_submission_result(response):
        key = g.pop("submit_guard_key", None)
        if key:
            api = sys.modules[__name__]
            location = response.headers.get("Location")
            # A result can be replayed only if a redirect and its messages are all of it. A request that
            # signed someone in, or otherwise changed the session or set a cookie, is not replayed: the
            # repeat would arrive without that state, so it is simply allowed to run.
            changed_state = (
                g.pop("submit_guard_session", None) != submission_session_snapshot()
                or any(not value.startswith(f"{app.config.get('SESSION_COOKIE_NAME', 'session')}=") for value in response.headers.getlist("Set-Cookie"))
            )
            try:
                if 300 <= response.status_code < 400 and location and not changed_state:
                    submit_guard.finish(api, key, location, [list(item) for item in session.get("_flashes", [])])
                else:
                    submit_guard.release(api, key)
            except Exception as exc:
                log_handled_exception("request.submit_guard_failed", exc)
        return response

    @app.teardown_request
    def forget_unfinished_submission(exc):
        key = g.pop("submit_guard_key", None)
        if key:
            try:
                submit_guard.release(sys.modules[__name__], key)
            except Exception as release_exc:
                log_handled_exception("request.submit_guard_failed", release_exc)

    # What a reviewer opened is recorded for the owner: who, which commission, which home, which page,
    # which dates, and whether it was shown or refused. Names and numbers only, never the readings.
    COMMISSION_REVIEW_SKIPPED = {"static", "health", "logout", "staff_logout", "favicon"}
    COMMISSION_REVIEW_DATE_FIELDS = ("date", "start", "end", "left_start", "left_end", "right_start", "right_end")

    @app.after_request
    def record_commission_review(response):
        try:
            if request.endpoint is None or request.endpoint in COMMISSION_REVIEW_SKIPPED or session.get("staff_user_id") is None:
                return response
            if request.path.startswith(("/login", "/logout", "/static/")):
                return response            # Signing in and out is already in the audit record; it is not a page of a home.
            staff_user = current_staff_user()
            commission = None if staff_user is None else get_staff_commission_access(int(staff_user["id"]))
            if commission is None or commission.get("preview"):
                return response            # The owner looking at the commission view is not a review.
            asked_for = str(request.values.get("account_number") or "").strip()[:80]
            shown = getattr(g, "commission_review_account", None) or asked_for
            status = int(response.status_code)
            if 200 <= status < 300:
                outcome = "shown"
            elif 300 <= status < 400:
                outcome = "redirected"
            elif status in (401, 403, 404, 405):
                outcome = "refused"
            else:
                outcome = f"error {status}"
            if outcome == "shown" and not commission_review.reviewer_ready(commission):
                outcome = "waiting for approval"
            elif outcome == "shown" and shown and not commission_can_view_account(int(staff_user["id"]), shown):
                outcome = "refused"          # The page came back empty: that home is not theirs to open.
            dates = getattr(g, "commission_review_dates", None)
            if not dates or not all(dates):
                given = {name: str(request.values.get(name) or "")[:10] for name in COMMISSION_REVIEW_DATE_FIELDS}
                given = {name: value for name, value in given.items() if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)}
                dates = (min(given.values()), max(given.values())) if given else None
            metadata = {
                "reviewer": str(staff_user["email"]),
                "commission_id": int(commission["id"]),
                "commission": str(commission.get("name") or ""),
                "page": request.endpoint,
                "path": request.path[:200],
                "method": request.method,
                "status": status,
                "outcome": outcome,
            }
            if dates:
                metadata["from"], metadata["to"] = dates
            if shown:
                metadata["account"] = shown
            if asked_for and asked_for != shown:
                metadata["asked_for"] = asked_for      # They named a home that is not theirs; this is what they got instead.
            homes = getattr(g, "commission_review_homes", None)
            if homes:
                metadata["homes"] = homes
            period = request.view_args.get("period") if request.view_args else None
            if period:
                metadata["period"] = str(period)[:20]
            record_audit_event(
                "commission.review", actor_type="commission", actor_id=int(staff_user["id"]),
                account_number=shown or None, target_type="page", target_id=request.endpoint, metadata=metadata,
            )
        except Exception as exc:
            log_handled_exception("commission.review_audit_failed", exc)
        return response

    # Pages that carry a one-time link, a code box or a half-finished sign-in. A browser or a
    # shared proxy must not keep a copy: the address or the page can hold a token that still works.
    SIGN_IN_PAGE_ENDPOINTS = {
        "login", "login_post", "login_token", "login_token_post",
        "customer_login", "customer_login_post",
        "staff_mfa_challenge", "staff_mfa_challenge_post",
        "accept_staff_invite_route", "accept_staff_invite_post",
        "forgot_password", "forgot_password_post",
        "staff_forgot_password", "staff_forgot_password_post",
        "staff_reset_password", "staff_reset_password_post",
        "customer_forgot_password", "customer_forgot_password_post",
        "customer_reset_password", "customer_reset_password_post",
        "customer_verify_email", "customer_verify_email_post", "customer_verification_sent",
        "first_run", "create_first_run_user",
        "affiliate_sign_in", "affiliate_sign_in_submit", "affiliate_sign_in_code", "affiliate_sign_in_code_submit",
        "affiliate_forgot", "affiliate_forgot_submit", "affiliate_setup", "affiliate_reset",
        "sign_in_passkey_start", "sign_in_passkey_finish", "customer_passkey_start", "customer_passkey_finish",
    }

    @app.after_request
    def add_security_headers(response):
        response.headers["X-Request-ID"] = str(getattr(g, "request_id", "") or uuid4().hex)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        voice_page = request.endpoint in {"customer_inventory_page", "inventory_page"} and voice_inventory_settings()["enabled"]
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(self), geolocation=()" if voice_page else "camera=(), microphone=(), geolocation=()",
        )
        connect_src = "connect-src 'self'" + (f" {voice_inventory_settings()['origin']}" if voice_page else "")
        form_action = "form-action 'self' https://app.homeenergywatch.com"
        if request.endpoint == "affiliate_payouts_page":
            form_action += " https://connect.stripe.com"  # Payout setup continues on Stripe's hosted page.
        if request.endpoint == "customer_utility_page":
            form_action += " https://login.duke-energy.com https://greenbuttonconnect.nationalgrid.com https://xe.planetecosystems.com"
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: https:; style-src 'self'; "
            f"script-src 'self'; {connect_src}; frame-ancestors 'none'; base-uri 'self'; "
            + form_action,
        )
        if session.get("staff_user_id") or session.get("customer_user_id"):
            response.headers["Cache-Control"] = "no-store, private"
        elif request.endpoint in SIGN_IN_PAGE_ENDPOINTS and "no-store" not in response.headers.get("Cache-Control", ""):
            response.headers["Cache-Control"] = "no-store, private"
        elif request.endpoint == "static" and response.status_code in (200, 304) and request.path.lower().endswith(STATIC_LONG_CACHE_SUFFIXES):
            # Images and fonts change rarely; let browsers keep them for a week instead of re-checking each visit.
            response.headers["Cache-Control"] = "public, max-age=604800"
        if is_production_environment():
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if request.endpoint != "static":
            started_at = getattr(g, "request_started_at", None)
            duration_ms = None
            if started_at is not None:
                duration_ms = round((time.perf_counter() - float(started_at)) * 1000, 1)
            emit_application_log(
                "request.completed",
                request_id=str(getattr(g, "request_id", "") or uuid4().hex),
                actor=summarize_request_actor(),
                method=request.method,
                route=summarize_request_route(),
                status_code=int(response.status_code),
                duration_ms=duration_ms,
            )
        return response

    @app.errorhandler(NoAccountChosen)
    def no_account_chosen(exc):
        """Something that needs an account was opened without one, or with a number that is not on file."""
        missing = isinstance(exc, AccountNotOnFile)
        if request.path.startswith("/api/") or request.is_json:
            return jsonify({"error": str(exc)}), 404 if missing else 400
        staff_user = current_staff_user()
        if request.method == "GET" and staff_user is not None:
            session.pop(STAFF_LAST_ACCOUNT_SESSION_KEY, None)
            return render_template(
                "staff_no_account.html",
                page_title="Accounts",
                active_account_number="",
                missing=missing,
                has_accounts=first_account_number() is not None,
                can_start_account=staff_user["role"] != "Commissioner" and get_staff_commission_access(int(staff_user["id"])) is None,
            ), 404 if missing else 200
        return str(exc), 404 if missing else 400

    @app.errorhandler(Exception)
    def log_unhandled_exception(exc):
        if isinstance(exc, HTTPException):
            return exc
        payload = {
            "event": "request.failed",
            "request_id": str(getattr(g, "request_id", "") or uuid4().hex),
            "actor": summarize_request_actor(),
            "method": request.method if has_request_context() else "",
            "route": summarize_request_route() if has_request_context() else "",
            "exception_type": exc.__class__.__name__,
        }
        message = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        get_application_logger().exception(message)
        if has_request_context() and (request.path.startswith("/api/") or request.is_json):
            return jsonify({"error": "An unexpected error occurred."}), 500
        return "An unexpected error occurred.", 500

    def current_staff_user() -> dict[str, object] | None:
        staff_user_id = session.get("staff_user_id")
        if staff_user_id is None:
            return None
        staff_user = get_staff_user_by_id(int(staff_user_id))
        if staff_user is None or not staff_user.get("is_active"):
            session.pop("staff_user_id", None)
            session.pop("staff_auth_version", None)
            return None
        session_auth_version = session.get("staff_auth_version")
        current_auth_version = int(staff_user.get("auth_version") or 1)
        # Every sign-in writes the version. A session without one is not trusted with
        # whatever the version is today: that would let it outlive a password change.
        if not str(session_auth_version or "").isdigit() or int(session_auth_version) != current_auth_version:
            session.pop("staff_user_id", None)
            session.pop("staff_auth_version", None)
            return None
        return staff_user

    def current_customer_user() -> dict[str, object] | None:
        customer_user_id = session.get("customer_user_id")
        if customer_user_id is None:
            return None
        customer_user = get_customer_user_by_id(int(customer_user_id))
        if customer_user is None or not customer_user.get("is_active"):
            session.pop("customer_user_id", None)
            session.pop("customer_auth_version", None)
            return None
        session_auth_version = session.get("customer_auth_version")
        current_auth_version = int(customer_user.get("auth_version") or 1)
        if not str(session_auth_version or "").isdigit() or int(session_auth_version) != current_auth_version:
            session.pop("customer_user_id", None)
            session.pop("customer_auth_version", None)
            return None
        return customer_user

    def establish_staff_session(staff_user: dict[str, object]) -> None:
        session.clear()
        session.permanent = True
        session["staff_user_id"] = int(staff_user["id"])
        session["staff_auth_version"] = int(staff_user.get("auth_version") or 1)
        session["authenticated_at"] = int(time.time())

    def establish_pending_staff_mfa_session(staff_user: dict[str, object], next_url: str) -> None:
        session.clear()
        session.permanent = True
        session["pending_staff_user_id"] = int(staff_user["id"])
        session["pending_staff_auth_version"] = int(staff_user.get("auth_version") or 1)
        session["pending_staff_mfa_at"] = timestamp_now()
        if is_safe_local_path(next_url):
            session["pending_staff_next"] = next_url

    def pending_staff_mfa_user() -> dict[str, object] | None:
        staff_user_id = session.get("pending_staff_user_id")
        started_at = session.get("pending_staff_mfa_at")
        if staff_user_id is None or not started_at:
            return None
        try:
            expired = datetime.fromisoformat(str(started_at)) + timedelta(
                minutes=MFA_CHALLENGE_EXPIRY_MINUTES
            ) <= datetime.now()
        except ValueError:
            expired = True
        staff_user = get_staff_user_by_id(int(staff_user_id))
        if (
            expired
            or staff_user is None
            or not staff_user.get("is_active")
            or not staff_user.get("mfa_enabled")
            or int(session.get("pending_staff_auth_version") or 0)
            != int(staff_user.get("auth_version") or 1)
        ):
            session.clear()
            return None
        return staff_user

    def staff_bootstrap_needed() -> bool:
        return count_staff_users() == 0

    def next_destination(default_endpoint: str = "index") -> str:
        next_url = request.args.get("next") or request.form.get("next")
        if next_url and is_safe_local_path(next_url):
            return next_url
        return url_for(default_endpoint)

    # Commission access is read-only for customer records, but every staff member
    # must still be able to protect their own sign-in.
    STAFF_OWN_SECURITY_ENDPOINTS = {
        "staff_mfa_start",
        "staff_mfa_confirm",
        "staff_mfa_cancel",
        "staff_mfa_recovery_codes",
        "staff_mfa_disable",
        "staff_passkey_enrollment_start",
        "staff_passkey_enrollment_finish",
        "staff_passkey_delete",
        "stop_commission_preview",
    }
    # These routes separately enforce current jurisdiction and note authorship.
    COMMISSION_NOTE_ENDPOINTS = {"create_account_note", "update_account_note", "delete_account_note"}

    def is_commission_staff(staff_user: dict[str, object] | None) -> bool:
        return bool(staff_user) and get_staff_commission_access(int(staff_user["id"])) is not None

    def visible_staff_team(staff_user: dict[str, object] | None) -> list[dict[str, object]]:
        """Commission reviewers see only their own entry, not the whole internal team."""
        team = list_staff_users()
        if is_commission_staff(staff_user):
            return [member for member in team if int(member["id"]) == int(staff_user["id"])]
        return team

    def require_staff_user(api: bool = False):
        if staff_bootstrap_needed():
            if api:
                return jsonify({"error": "Set up the first commission user to continue."}), 403
            return redirect(url_for("first_run"))

        staff_user = current_staff_user()
        if staff_user is None:
            if api:
                return jsonify({"error": "Sign in to continue."}), 401
            return redirect(url_for("login", next=request.full_path if request.query_string else request.path))
        if (
            get_staff_commission_access(int(staff_user["id"])) is not None
            and request.method == "POST"
            and request.endpoint not in STAFF_OWN_SECURITY_ENDPOINTS | COMMISSION_NOTE_ENDPOINTS
        ):
            message = "Commission access is read-only."
            if api:
                return jsonify({"error": message}), 403
            return message, 403
        return staff_user

    def require_customer_user(api: bool = False):
        customer_user = current_customer_user()
        if customer_user is None:
            if api:
                return jsonify({"error": "Sign in to continue."}), 401
            return redirect(url_for("login", next=request.full_path if request.query_string else request.path))
        return customer_user

    # Pages a commission reviewer is never shown: the people a home shared access with, how the
    # utility is connected, the upload and setup forms, the Household Guide and its history, and
    # the sharing switch itself. Hiding the links is not the control; this is.
    COMMISSION_CLOSED_ENDPOINTS = {
        "people_page", "utility_page", "history_page", "get_history_page", "home_setup_page", "ask_page",
        "setup_page", "commission_sharing_page", "api_household_assistant",
        "import_job_page", "import_job_status",
    }

    @app.before_request
    def keep_reviewers_to_review_pages():
        if request.endpoint not in COMMISSION_CLOSED_ENDPOINTS or session.get("staff_user_id") is None:
            return None
        staff_user = current_staff_user()
        if staff_user is None or get_staff_commission_access(int(staff_user["id"])) is None:
            return None
        message = "That page is not part of commission review."
        if request.path.startswith("/api/"):
            return jsonify({"error": message}), 403
        return message, 403

    @app.before_request
    def enforce_required_staff_mfa():
        if not staff_mfa_required() or session.get("staff_user_id") is None:
            return None
        allowed_endpoints = {
            "staff_security",
            "staff_mfa_start",
            "staff_mfa_confirm",
            "staff_mfa_cancel",
            "logout",
            "health",
            "static",
        }
        if request.endpoint in allowed_endpoints:
            return None
        staff_user = current_staff_user()
        if staff_user is not None and not staff_user.get("mfa_enabled"):
            if request.path.startswith("/api/") or request.is_json:
                return jsonify({"error": "Set up authenticator protection to continue."}), 403
            return redirect(url_for("staff_security"))
        return None

    def account_to_open_by_default() -> str | None:
        """The home a signed-in person lands on when an address does not name one."""
        staff_user = current_staff_user()
        if staff_user is not None:
            if get_staff_commission_access(int(staff_user["id"])) is not None:
                allowed = list_commission_accounts(int(staff_user["id"]))
                return str(allowed[0]["account_number"]) if allowed else None
            return choose_staff_account_number(None)
        customer_user = current_customer_user()
        if customer_user is not None:
            return choose_customer_account_number(str(customer_user["email"]), None)
        return None

    def require_account_actor(account_number: str | None, api: bool = False, write: bool = False):
        # A page opened without naming a home goes to the home this person would land on anyway,
        # with the account in the address. The request that follows is checked exactly like any
        # other, so this opens nothing that naming the account would not. Only pages are sent on:
        # never data requests, and never anything that changes something.
        if (
            not api and not write and request.method == "GET" and request.endpoint
            and not normalize_account_number(account_number) and not normalize_account_number(request.args.get("account_number"))
        ):
            chosen = account_to_open_by_default()
            if chosen:
                values = {**request.args.to_dict(flat=False), **(request.view_args or {}), "account_number": chosen}
                return redirect(url_for(request.endpoint, **values))
        staff_user = current_staff_user()
        if staff_user is not None:
            commission_access = get_staff_commission_access(int(staff_user["id"]))
            if commission_access is not None:
                if write:
                    message = "Commission access is read-only."
                    if api:
                        return jsonify({"error": message}), 403
                    return message, 403
                if not commission_can_view_account(int(staff_user["id"]), account_number):
                    message = "That account is outside this commission's jurisdiction."
                    if api:
                        return jsonify({"error": message}), 403
                    return message, 403
                return {"kind": "commission", "user": staff_user, "commission": commission_access}
            if write and staff_user["role"] == "Commissioner":
                message = "Commissioner access is review-only."
                if api:
                    return jsonify({"error": message}), 403
                return message, 403
            return {"kind": "staff", "user": staff_user}

        customer_user = current_customer_user()
        if customer_user is not None:
            account_access = get_customer_account_access(str(customer_user["email"]), account_number)
            if account_access is not None:
                if write and account_access["access_level"] != "Manager":
                    message = "Manager access is required to change this account."
                    if api:
                        return jsonify({"error": message}), 403
                    return message, 403
                return {"kind": "customer", "user": customer_user, "account_access": account_access}
            if api:
                return jsonify({"error": "That account is not available for this sign-in."}), 403
            flash("That account is not available for this sign-in.")
            return redirect(url_for("customer_dashboard"))

        if api:
            return jsonify({"error": "Sign in to continue."}), 401
        return redirect(url_for("login", next=request.full_path if request.query_string else request.path))

    def record_actor_event(
        actor: dict[str, object],
        action: str,
        *,
        account_number: str | None = None,
        target_type: str | None = None,
        target_id: object | None = None,
        metadata: dict[str, object] | None = None,
    ) -> int:
        user = actor["user"]
        return record_audit_event(
            action,
            actor_type=str(actor["kind"]),
            actor_id=int(user["id"]),
            account_number=account_number,
            target_type=target_type,
            target_id=target_id,
            metadata=metadata,
        )

    def signed_in_for_reports(api: bool = False):
        staff_user = current_staff_user()
        if staff_user is not None:
            return {"kind": "staff", "user": staff_user}
        customer_user = current_customer_user()
        if customer_user is not None:
            return {"kind": "customer", "user": customer_user}
        if api:
            return jsonify({"error": "Sign in to continue."}), 401
        return redirect(url_for("login", next=request.full_path if request.query_string else request.path))

    def actor_redirect(account_number: str | None = None):
        if current_customer_user() is not None and current_staff_user() is None:
            return redirect(url_for("customer_dashboard", account_number=normalize_account_number(account_number)))
        return redirect(url_for("index", account_number=normalize_account_number(account_number)))

    def redirect_back_or_account(account_number: str | None = None):
        return_to = (request.form.get("return_to") or "").strip()
        if is_safe_local_path(return_to):
            return redirect(return_to)
        return actor_redirect(account_number)

    def require_commissioner(api: bool = False):
        staff_user = require_staff_user(api=api)
        if not isinstance(staff_user, dict):
            return staff_user
        if staff_user["role"] not in STAFF_ADMIN_ROLES or is_commission_staff(staff_user):
            message = (
                "Exit the commission preview to use admin tools."
                if staff_user["role"] in STAFF_ADMIN_ROLES
                else "Admin access is required for that action."
            )
            if api:
                return jsonify({"error": message}), 403
            flash(message)
            return redirect(url_for("index"))
        return staff_user

    def consume_latest_invite_url() -> str | None:
        token = session.pop("latest_invite_token", None)
        if not token:
            return None
        return url_for("accept_staff_invite_route", token=token, _external=True)

    def build_marketing_page_context(
        *,
        page_title: str,
        page_description: str,
        active_page: str,
        share_image: tuple[str, int, int, str] | None = None,
    ) -> dict[str, object]:
        marketing_base_url = build_marketing_base_url(request.url_root)
        app_base_url = build_public_base_url(request.url_root)
        share_file, share_width, share_height, share_alt = share_image or DEFAULT_SHARE_IMAGE
        return {
            "share_image_url": build_absolute_url(marketing_base_url, url_for("static", filename=share_file)),
            "share_image_width": share_width,
            "share_image_height": share_height,
            "share_image_alt": share_alt,
            "press_url": build_absolute_url(marketing_base_url, "/press"),
            "page_title": page_title,
            "page_description": page_description,
            "active_page": active_page,
            "marketing_base_url": marketing_base_url,
            "app_base_url": app_base_url,
            "home_url": build_absolute_url(marketing_base_url, "/"),
            "pricing_url": build_absolute_url(marketing_base_url, "/pricing"),
            "how_it_works_url": build_absolute_url(marketing_base_url, "/how-it-works"),
            "for_homeowners_url": build_absolute_url(marketing_base_url, "/for-homeowners"),
            "utilities_url": build_absolute_url(marketing_base_url, "/utilities"),
            "for_commissions_url": build_absolute_url(marketing_base_url, "/for-commissions"),
            "features_url": build_absolute_url(marketing_base_url, "/features"),
            "for_professionals_url": build_absolute_url(marketing_base_url, "/for-professionals"),
            "about_url": build_absolute_url(marketing_base_url, "/about"),
            "contact_url": build_absolute_url(marketing_base_url, "/contact"),
            "support_email": SUPPORT_EMAIL,
            "public_plans": list_offered_billing_plans(),
            # Licensed photographs are optional; pages fall back to drawn artwork.
            # The homepage preview of My Home: the real menu and the real cards, with sample figures.
            "sample_home": my_home.SAMPLE,
            "sample_menu": [(entry["label"], entry["icon"]) for entry in customer_sections.SECTIONS if not entry.get("group")],
            "hero_photo_available": (STATIC_DIR / "img" / "hero-home.jpg").is_file(),
            "professional_photo_available": (STATIC_DIR / "img" / "professional.jpg").is_file(),
            "terms_url": build_absolute_url(marketing_base_url, "/terms"),
            "privacy_url": build_absolute_url(marketing_base_url, "/privacy"),
            "utility_authorization_url": build_absolute_url(marketing_base_url, "/utility-data-authorization"),
            "affiliate_url": build_absolute_url(marketing_base_url, "/affiliate"),
            "start_home_url": build_absolute_url(app_base_url, "/signup"),
            "home_login_url": build_absolute_url(app_base_url, "/login"),
            "commission_login_url": build_absolute_url(app_base_url, "/login"),
            "canonical_url": build_absolute_url(marketing_base_url, request.path),
            "robots_meta": "index,follow",
        }

    @app.get("/affiliate")
    def affiliate_page():
        return render_template(
            "marketing_affiliate.html",
            **build_marketing_page_context(
                page_title="Become a referral partner",
                page_description="Share Home Energy Watch with people who need a clearer record of their household energy use.",
                active_page="affiliate",
            ),
            affiliate_form_stamp=issue_affiliate_form_stamp(),
        )

    @app.post("/affiliate/apply")
    def affiliate_apply():
        thanks = "Thanks for applying. We review every application and will email your portal invite once you're approved."
        name = (request.form.get("name") or "").strip()
        email = (request.form.get("email") or "").strip()
        if not name or not email:
            flash("Please add your name and email.")
            return redirect(url_for("affiliate_page"))
        if request.form.get("agree_terms") != "yes":
            flash("Please read and agree to the affiliate terms to apply.")
            return redirect(url_for("affiliate_page"))
        spam_reason = affiliate_application_spam_reason(request.form)
        if spam_reason:
            # Look the same as a real submission so bots learn nothing.
            emit_application_log("affiliate.apply_blocked", reason=spam_reason)
            flash(thanks)
            return redirect(url_for("affiliate_page"))
        client = request.remote_addr or "unknown"
        hourly = consume_rate_limit("affiliate_apply_hour", client, AFFILIATE_APPLY_LIMIT_PER_HOUR, 60 * 60)
        daily = consume_rate_limit("affiliate_apply_day", client, AFFILIATE_APPLY_LIMIT_PER_DAY, 24 * 60 * 60)
        if not (hourly["allowed"] and daily["allowed"]):
            emit_application_log("affiliate.apply_blocked", reason="rate_limited")
            flash("We've received several applications from your network. Please try again later.")
            return redirect(url_for("affiliate_page"))
        try:
            if has_open_affiliate_application(clean_email(email)):
                emit_application_log("affiliate.apply_blocked", reason="duplicate_email")
                flash(thanks)
                return redirect(url_for("affiliate_page"))
        except Exception as exc:
            flash(user_facing_error_message(exc))
            return redirect(url_for("affiliate_page"))
        slug_base = re.sub(r"[^a-z0-9]+", "-", name.lower())[:40].strip("-") or "partner"
        slug = f"{slug_base}-{secrets.token_hex(3)}"
        try:
            clean_email(email)
            note = clean_form_text(request.form.get("note"), "note", max_length=500) or ""
            affiliate = create_affiliate_account(name, email, slug, "10", status="pending")
            with get_db_connection() as conn:
                conn.execute("UPDATE affiliate_accounts SET application_note = ? WHERE id = ?", (note, affiliate["id"]))
                conn.commit()
            record_affiliate_terms_agreement(int(affiliate["id"]))
        except Exception as exc:
            flash(user_facing_error_message(exc))
            return redirect(url_for("affiliate_page"))
        record_audit_event("affiliate.applied", actor_type="system", target_type="affiliate_account", target_id=affiliate["id"],
                           metadata={"terms_version": AFFILIATE_TERMS_VERSION})
        try:
            send_transactional_email(
                str(affiliate["email"]),
                "We got your Home Energy Watch affiliate application",
                f"Hi {affiliate['name']},\n\nThanks for applying to the Home Energy Watch affiliate program. "
                "We review every application. If you're approved, we'll email an invite to set up your affiliate portal.\n\n"
                f"If you didn't apply, you can ignore this email or tell us at {SUPPORT_EMAIL}.\n",
            )
        except Exception as exc:
            log_handled_exception("affiliate.application_receipt_failed", exc)
        try:
            # A burst of applications sends at most a handful of emails; the rest still wait in Admin.
            if consume_rate_limit("affiliate_notify", "admins", AFFILIATE_NOTIFY_LIMIT_PER_HOUR, 60 * 60)["allowed"]:
                review_url = build_absolute_url(build_public_base_url(request.url_root), url_for("admin_partners_page"))
                for recipient in affiliate_notification_recipients():
                    send_transactional_email(
                        recipient,
                        f"New affiliate application: {affiliate['name']}",
                        f"{affiliate['name']} <{affiliate['email']}> applied to be an affiliate.\n\n"
                        f"Where they'll share: {note or 'Not given'}\n\nReview it here: {review_url}\n",
                    )
        except Exception as exc:
            log_handled_exception("affiliate.application_notice_failed", exc)
        flash(thanks)
        return redirect(url_for("affiliate_page"))

    def referral_share_items(slug: str) -> list[dict[str, object]]:
        """Approved images and wording, each wrapped in the partner's own tracked link."""
        marketing_base_url = build_marketing_base_url(request.url_root)
        app_base_url = build_public_base_url(request.url_root)
        items = []
        for art in REFERRAL_ART:
            share_url = build_absolute_url(app_base_url, f"/r/{slug}/{art['slug']}")
            image_url = build_absolute_url(marketing_base_url, url_for("static", filename=art["image"]))
            post_text = f"{art['line']} {REFERRAL_POST_TAIL}"
            items.append({
                **art,
                "share_url": share_url,
                "image_url": image_url,
                "preview_url": url_for("static", filename=art["preview"]),
                "post_text": f"{post_text} {share_url}",
                "embed_html": (
                    f'<a href="{share_url}" target="_blank" rel="noopener">'
                    f'<img src="{image_url}" alt="{art["alt"]}" width="600" style="max-width:100%;height:auto;border:0">'
                    f"</a>"
                ),
                "facebook_url": "https://www.facebook.com/sharer/sharer.php?" + urlencode({"u": share_url}),
                "x_url": "https://twitter.com/intent/tweet?" + urlencode({"text": post_text, "url": share_url}),
                "linkedin_url": "https://www.linkedin.com/sharing/share-offsite/?" + urlencode({"url": share_url}),
                "pinterest_url": "https://www.pinterest.com/pin/create/button/?" + urlencode({"url": share_url, "media": image_url, "description": post_text}),
                "email_url": "mailto:?" + urlencode({"subject": art["title"], "body": f"{post_text}\n\n{share_url}"}, quote_via=quote),
            })
        return items

    # ---- Affiliate portal: its own sign-in, cookie and sessions ----------------------------
    # The portal never reads or writes the customer/staff session for authentication, and the
    # affiliate cookie is scoped to /affiliates, so it is never even sent to customer or admin pages.

    def affiliate_serializer():
        from itsdangerous import URLSafeTimedSerializer
        return URLSafeTimedSerializer(get_app_secret(), salt="hew-affiliate-session-v1")

    def current_affiliate_user() -> dict[str, object] | None:
        if hasattr(g, "affiliate_user"):
            return g.affiliate_user
        g.affiliate_user = None
        raw = request.cookies.get(AFFILIATE_SESSION_COOKIE)
        if raw:
            try:
                claims = affiliate_serializer().loads(raw, max_age=AFFILIATE_SESSION_SECONDS)
            except Exception:
                claims = None
            if isinstance(claims, dict):
                with get_db_connection() as conn:
                    row = conn.execute(
                        """SELECT affiliate_users.id, affiliate_users.username, affiliate_users.auth_version,
                                  affiliate_users.affiliate_id, affiliate_accounts.name, affiliate_accounts.email,
                                  affiliate_accounts.slug, affiliate_accounts.commission_percent, affiliate_accounts.status
                           FROM affiliate_users JOIN affiliate_accounts ON affiliate_accounts.id = affiliate_users.affiliate_id
                           WHERE affiliate_users.id = ?""",
                        (int(claims.get("uid") or 0),),
                    ).fetchone()
                if row is not None and int(row["auth_version"]) == int(claims.get("av") or 0) and row["status"] in ("active", "paused"):
                    g.affiliate_user = dict(row)
        return g.affiliate_user

    def affiliate_session_response(response, affiliate_user: dict[str, object] | None):
        if affiliate_user is None:
            response.delete_cookie(AFFILIATE_SESSION_COOKIE, path="/affiliates")
            return response
        token = affiliate_serializer().dumps({"uid": int(affiliate_user["id"]), "av": int(affiliate_user["auth_version"])})
        response.set_cookie(
            AFFILIATE_SESSION_COOKIE, token, max_age=AFFILIATE_SESSION_SECONDS, path="/affiliates",
            secure=bool(app.config.get("SESSION_COOKIE_SECURE")), httponly=True, samesite="Lax",
        )
        return response

    def require_affiliate_user():
        affiliate_user = current_affiliate_user()
        if affiliate_user is None:
            return redirect(url_for("affiliate_sign_in"))
        return affiliate_user

    def render_affiliate(template: str, **context):
        response = make_response(render_template(template, affiliate_user=current_affiliate_user(), **context))
        response.headers["Cache-Control"] = "no-store"
        return response

    def send_affiliate_link_email(affiliate: dict[str, object], purpose: str) -> None:
        if purpose == "invite":
            raw = issue_affiliate_token(int(affiliate["id"]), "invite", timedelta(hours=AFFILIATE_INVITE_HOURS))
            link = build_absolute_url(build_public_base_url(request.url_root), url_for("affiliate_setup", token=raw))
            subject = "Your Home Energy Watch affiliate portal invite"
            body = (
                f"Hi {affiliate['name']},\n\nYou're approved as a Home Energy Watch affiliate. "
                f"Choose your username and password here (the link works once, for {AFFILIATE_INVITE_HOURS} hours):\n\n{link}\n\n"
                "Your portal has your referral link, ready-to-post images, and every commission you earn.\n"
            )
        else:
            raw = issue_affiliate_token(int(affiliate["id"]), "reset", timedelta(minutes=AFFILIATE_RESET_MINUTES))
            link = build_absolute_url(build_public_base_url(request.url_root), url_for("affiliate_reset", token=raw))
            subject = "Reset your Home Energy Watch affiliate password"
            body = (
                f"Hi {affiliate['name']},\n\nUse this link to choose a new password for your affiliate portal. "
                f"It works once, for {AFFILIATE_RESET_MINUTES} minutes:\n\n{link}\n\n"
                "If you didn't ask for this, you can ignore this email.\n"
            )
        send_transactional_email(str(affiliate["email"]), subject, body)

    @app.get("/affiliates/sign-in")
    def affiliate_sign_in():
        if current_affiliate_user() is not None:
            return redirect(url_for("affiliate_dashboard_page"))
        return render_affiliate("affiliate_sign_in.html", page_title="Affiliate sign-in")

    def affiliate_code_serializer():
        from itsdangerous import URLSafeTimedSerializer
        return URLSafeTimedSerializer(get_app_secret(), salt="hew-affiliate-sign-in-code-v1")

    def affiliate_code_reference() -> str | None:
        raw = request.cookies.get(AFFILIATE_CODE_COOKIE)
        if not raw:
            return None
        try:
            return str(affiliate_code_serializer().loads(raw, max_age=sign_in_codes.CODE_SECONDS))
        except Exception:
            return None

    def affiliate_code_response(response, reference: str | None):
        if reference is None:
            response.delete_cookie(AFFILIATE_CODE_COOKIE, path="/affiliates")
            return response
        response.set_cookie(
            AFFILIATE_CODE_COOKIE, affiliate_code_serializer().dumps(reference),
            max_age=sign_in_codes.CODE_SECONDS, path="/affiliates",
            secure=bool(app.config.get("SESSION_COOKIE_SECURE")), httponly=True, samesite="Lax",
        )
        return response

    def affiliate_user_for_code(subject_id: int) -> dict[str, object] | None:
        """The affiliate sign-in a pending code belongs to, if it may still sign in."""
        with get_db_connection() as conn:
            row = conn.execute(
                """SELECT affiliate_users.*, affiliate_accounts.status FROM affiliate_users
                   JOIN affiliate_accounts ON affiliate_accounts.id = affiliate_users.affiliate_id
                   WHERE affiliate_users.id = ?""",
                (int(subject_id),),
            ).fetchone()
        return dict(row) if row is not None and row["status"] in ("active", "paused") else None

    def send_affiliate_sign_in_code(affiliate_user: dict[str, object], code: str) -> None:
        affiliate = get_affiliate(int(affiliate_user["affiliate_id"]))
        minutes = sign_in_codes.CODE_SECONDS // 60
        send_transactional_email(
            str(affiliate["email"]),
            f"{code} is your Home Energy Watch affiliate sign-in code",
            f"Hi {affiliate['name']},\n\nYour sign-in code is:\n\n    {code}\n\n"
            f"It works once, for {minutes} minutes. Enter it on the page where you just signed in.\n\n"
            "If you didn't try to sign in, someone has your password. Choose a new one from the affiliate sign-in page "
            "with \"Forgot your password?\". They cannot get in without this code.\n",
        )

    @app.post("/affiliates/sign-in")
    def affiliate_sign_in_submit():
        affiliate_user = authenticate_affiliate(request.form.get("username"), request.form.get("password") or "")
        if affiliate_user is None:
            flash("That username and password didn't match. After 5 tries, sign-in pauses for 15 minutes.")
            return redirect(url_for("affiliate_sign_in"))
        if not affiliate_sign_in_code_required():
            record_audit_event("affiliate.signed_in", actor_type="affiliate", actor_id=int(affiliate_user["id"]),
                               target_type="affiliate_account", target_id=affiliate_user["affiliate_id"])
            return affiliate_session_response(redirect(url_for("affiliate_dashboard_page")), affiliate_user)
        # The password was right. Nothing is signed in until the code from their email is too.
        reference, code, wait = sign_in_codes.start(sys.modules[__name__], "affiliate", int(affiliate_user["id"]))
        if code is None:
            # One code is emailed every ten minutes. Inside that time this browser carries on with
            # the code already sent, if it can still be entered; nothing new goes out.
            minutes = max(1, (int(wait) + 59) // 60)
            again = f"A new one can be sent in {minutes} minute{'s' if minutes != 1 else ''}."
            if reference is None:
                flash(f"A sign-in code was emailed in the last ten minutes and can no longer be used. {again}")
                return redirect(url_for("affiliate_sign_in"))
            flash(f"Your sign-in code was already emailed and still works. {again}")
            return affiliate_code_response(redirect(url_for("affiliate_sign_in_code")), reference)
        try:
            send_affiliate_sign_in_code(affiliate_user, code)
        except Exception as exc:
            log_handled_exception("affiliate.sign_in_code_email_failed", exc)
            sign_in_codes.forget(sys.modules[__name__], "affiliate", reference)
            flash("We couldn't email your sign-in code just now. Please try again in a few minutes.")
            return redirect(url_for("affiliate_sign_in"))
        record_audit_event("affiliate.sign_in_code_sent", actor_type="affiliate", actor_id=int(affiliate_user["id"]),
                           target_type="affiliate_account", target_id=affiliate_user["affiliate_id"])
        return affiliate_code_response(redirect(url_for("affiliate_sign_in_code")), reference)

    def affiliate_code_page(status: int = 200):
        reference = affiliate_code_reference()
        waiting = sign_in_codes.pending(sys.modules[__name__], "affiliate", reference)
        affiliate_user = None if waiting is None else affiliate_user_for_code(int(waiting["subject_id"]))
        if affiliate_user is None:
            flash("That sign-in ran out. Sign in again to get a new code.")
            return affiliate_code_response(redirect(url_for("affiliate_sign_in")), None)
        affiliate = get_affiliate(int(affiliate_user["affiliate_id"]))
        response = render_affiliate(
            "affiliate_sign_in_code.html",
            page_title="Enter your sign-in code",
            masked_email=mask_email_address(str(affiliate["email"])),
            minutes=sign_in_codes.CODE_SECONDS // 60,
            every_minutes=sign_in_codes.SEND_EVERY_SECONDS // 60,
        )
        response.status_code = status
        return response

    @app.get("/affiliates/sign-in/code")
    def affiliate_sign_in_code():
        if current_affiliate_user() is not None:
            return redirect(url_for("affiliate_dashboard_page"))
        return affiliate_code_page()

    @app.post("/affiliates/sign-in/code")
    def affiliate_sign_in_code_submit():
        reference = affiliate_code_reference()
        subject_id, outcome = sign_in_codes.check(sys.modules[__name__], "affiliate", reference, request.form.get("code"))
        if outcome == "wrong":
            flash("That code isn't right. Check the email and try again.")
            return affiliate_code_page(400)
        affiliate_user = None if subject_id is None else affiliate_user_for_code(subject_id)
        if affiliate_user is None:
            flash("That sign-in ran out. Sign in again to get a new code.")
            return affiliate_code_response(redirect(url_for("affiliate_sign_in")), None)
        record_audit_event("affiliate.signed_in", actor_type="affiliate", actor_id=int(affiliate_user["id"]),
                           target_type="affiliate_account", target_id=affiliate_user["affiliate_id"],
                           metadata={"second_step": "email_code"})
        response = affiliate_session_response(redirect(url_for("affiliate_dashboard_page")), affiliate_user)
        return affiliate_code_response(response, None)

    @app.post("/affiliates/sign-out")
    def affiliate_sign_out():
        return affiliate_session_response(redirect(url_for("affiliate_sign_in")), None)

    @app.get("/affiliates/forgot")
    def affiliate_forgot():
        return render_affiliate("affiliate_forgot.html", page_title="Reset your affiliate password")

    @app.post("/affiliates/forgot")
    def affiliate_forgot_submit():
        affiliate = find_affiliate_for_recovery(request.form.get("identifier"))
        if affiliate is not None:
            try:
                send_affiliate_link_email(affiliate, "reset")
            except Exception as exc:
                log_handled_exception("affiliate.reset_email_failed", exc)
        flash("If that matches an affiliate sign-in, we've emailed a reset link. It works for 60 minutes.")
        return redirect(url_for("affiliate_sign_in"))

    @app.route("/affiliates/setup/<token>", methods=["GET", "POST"])
    def affiliate_setup(token: str):
        invite = peek_affiliate_token(token, "invite")
        if invite is None:
            return render_affiliate("affiliate_link_expired.html", page_title="Invite expired"), 410
        needs_terms = str(dict(invite).get("terms_version") or "") != AFFILIATE_TERMS_VERSION
        if request.method == "POST":
            if needs_terms and request.form.get("agree_terms") != "yes":
                flash("Please read and agree to the affiliate terms to continue.")
                return redirect(url_for("affiliate_setup", token=token))
            if (request.form.get("password") or "") != (request.form.get("confirm_password") or ""):
                flash("The two passwords don't match.")
                return redirect(url_for("affiliate_setup", token=token))
            try:
                affiliate_user = complete_affiliate_setup(token, request.form.get("username"), request.form.get("password") or "")
            except ValueError as exc:
                flash(str(exc))
                return redirect(url_for("affiliate_setup", token=token))
            if needs_terms:
                record_affiliate_terms_agreement(int(affiliate_user["affiliate_id"]))
                record_audit_event("affiliate.terms_agreed", actor_type="affiliate", actor_id=int(affiliate_user["id"]),
                                   target_type="affiliate_account", target_id=affiliate_user["affiliate_id"], metadata={"version": AFFILIATE_TERMS_VERSION})
            record_audit_event("affiliate.portal_created", actor_type="affiliate", actor_id=int(affiliate_user["id"]),
                               target_type="affiliate_account", target_id=affiliate_user["affiliate_id"])
            flash("Your affiliate sign-in is ready.")
            return affiliate_session_response(redirect(url_for("affiliate_dashboard_page")), affiliate_user)
        return render_affiliate("affiliate_setup.html", invite=invite, page_title="Set up your affiliate sign-in", reset=False, needs_terms=needs_terms)

    @app.route("/affiliates/reset/<token>", methods=["GET", "POST"])
    def affiliate_reset(token: str):
        reset = peek_affiliate_token(token, "reset")
        if reset is None:
            return render_affiliate("affiliate_link_expired.html", page_title="Link expired"), 410
        if request.method == "POST":
            if (request.form.get("password") or "") != (request.form.get("confirm_password") or ""):
                flash("The two passwords don't match.")
                return redirect(url_for("affiliate_reset", token=token))
            try:
                affiliate_user = reset_affiliate_password(token, request.form.get("password") or "")
            except ValueError as exc:
                flash(str(exc))
                return redirect(url_for("affiliate_reset", token=token))
            record_audit_event("affiliate.password_reset", actor_type="affiliate", actor_id=int(affiliate_user["id"]),
                               target_type="affiliate_account", target_id=affiliate_user["affiliate_id"])
            flash("Your password is changed. Any other signed-in devices were signed out.")
            return affiliate_session_response(redirect(url_for("affiliate_dashboard_page")), affiliate_user)
        return render_affiliate("affiliate_setup.html", invite=reset, page_title="Choose a new password", reset=True)

    @app.get("/affiliate/terms")
    def affiliate_terms_page():
        return render_template(
            "marketing_affiliate_terms.html",
            effective_date=AFFILIATE_TERMS_EFFECTIVE,
            referral_days=REFERRAL_COOKIE_DAYS,
            **build_marketing_page_context(
                page_title="Affiliate terms",
                page_description="The terms for Home Energy Watch referral partners.",
                active_page="affiliate",
            ),
        )

    @app.post("/affiliates/agree")
    def affiliate_agree_terms():
        affiliate_user = require_affiliate_user()
        if not isinstance(affiliate_user, dict):
            return affiliate_user
        if request.form.get("agree_terms") != "yes":
            flash("Tick the box to agree to the affiliate terms.")
            return redirect(url_for("affiliate_dashboard_page"))
        record_affiliate_terms_agreement(int(affiliate_user["affiliate_id"]))
        record_audit_event("affiliate.terms_agreed", actor_type="affiliate", actor_id=int(affiliate_user["id"]),
                           target_type="affiliate_account", target_id=affiliate_user["affiliate_id"], metadata={"version": AFFILIATE_TERMS_VERSION})
        flash("Thanks. Your agreement is recorded.")
        return redirect(url_for("affiliate_dashboard_page"))

    @app.post("/affiliates/statement-emails")
    def affiliate_statement_preference():
        affiliate_user = require_affiliate_user()
        if not isinstance(affiliate_user, dict):
            return affiliate_user
        wanted = 1 if request.form.get("statement_emails") == "yes" else 0
        with get_db_connection() as conn:
            conn.execute("UPDATE affiliate_accounts SET statement_emails = ?, updated_at = ? WHERE id = ?", (wanted, timestamp_now(), int(affiliate_user["affiliate_id"])))
            conn.commit()
        flash("Monthly statement emails are on." if wanted else "Monthly statement emails are off.")
        return redirect(url_for("affiliate_account_page"))

    @app.get("/affiliates")
    def affiliate_dashboard_page():
        affiliate_user = require_affiliate_user()
        if not isinstance(affiliate_user, dict):
            return affiliate_user
        return render_affiliate(
            "affiliate_dashboard.html",
            page_title="Your affiliate dashboard",
            dashboard=affiliate_dashboard(int(affiliate_user["affiliate_id"])),
            statuses=AFFILIATE_COMMISSION_STATUSES,
            referral_url=build_absolute_url(build_public_base_url(request.url_root), f"/r/{affiliate_user['slug']}"),
            clicks=affiliate_click_summary(int(affiliate_user["affiliate_id"])),
            format_cents=format_cents,
            referral_days=REFERRAL_COOKIE_DAYS,
            needs_terms=str((get_affiliate(int(affiliate_user["affiliate_id"])) or {}).get("terms_version") or "") != AFFILIATE_TERMS_VERSION,
        )

    @app.get("/affiliates/share")
    def affiliate_share_page():
        affiliate_user = require_affiliate_user()
        if not isinstance(affiliate_user, dict):
            return affiliate_user
        link_landing = request.args.get("to") if request.args.get("to") in ("pricing", "signup") else "home"
        link_label = clean_referral_tag(request.args.get("label"))
        return render_affiliate(
            "affiliate_share.html",
            page_title="Share kit",
            referral_url=build_absolute_url(build_public_base_url(request.url_root), f"/r/{affiliate_user['slug']}"),
            share_items=referral_share_items(str(affiliate_user["slug"])),
            landings=REFERRAL_LANDINGS,
            link_landing=link_landing,
            link_label=link_label,
            built_link=build_referral_link(build_public_base_url(request.url_root), str(affiliate_user["slug"]), link_landing, link_label),
        )

    @app.get("/affiliates/qr.svg")
    def affiliate_qr_code():
        """A printable QR code for the partner's own link (optionally labelled, e.g. 'flyer')."""
        affiliate_user = require_affiliate_user()
        if not isinstance(affiliate_user, dict):
            return affiliate_user
        import qrcode.image.svg
        landing = request.args.get("to") if request.args.get("to") in ("pricing", "signup") else "home"
        link = build_referral_link(build_public_base_url(request.url_root), str(affiliate_user["slug"]), landing, clean_referral_tag(request.args.get("label")))
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=12, border=4)
        qr.add_data(link)
        qr.make(fit=True)
        buffer = io.BytesIO()
        qr.make_image(image_factory=qrcode.image.svg.SvgPathImage).save(buffer)
        response = make_response(buffer.getvalue())
        response.headers["Content-Type"] = "image/svg+xml"
        response.headers["Cache-Control"] = "no-store"
        if request.args.get("download"):
            response.headers["Content-Disposition"] = 'attachment; filename="home-energy-watch-referral-qr.svg"'
        return response

    @app.post("/affiliates/link-name")
    def affiliate_link_name():
        affiliate_user = require_affiliate_user()
        if not isinstance(affiliate_user, dict):
            return affiliate_user
        try:
            new_slug = rename_affiliate_slug(int(affiliate_user["affiliate_id"]), request.form.get("link_name") or "")
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("affiliate_account_page"))
        record_audit_event("affiliate.link_renamed", actor_type="affiliate", actor_id=int(affiliate_user["id"]),
                           target_type="affiliate_account", target_id=affiliate_user["affiliate_id"])
        flash(f"Your link is now /r/{new_slug}. Your earlier link still works.")
        return redirect(url_for("affiliate_account_page"))

    @app.get("/affiliates/payouts")
    def affiliate_payouts_page():
        affiliate_user = require_affiliate_user()
        if not isinstance(affiliate_user, dict):
            return affiliate_user
        api = sys.modules[__name__]
        affiliate_id = int(affiliate_user["affiliate_id"])
        account = affiliate_payouts.connect_account(api, affiliate_id)
        return render_affiliate(
            "affiliate_payouts.html", page_title="Payouts",
            balance=affiliate_payouts.balance(api, affiliate_id),
            payouts=[item for item in affiliate_payouts.list_payouts(api, affiliate_id) if item["status"] != "canceled"],
            connect_enabled=affiliate_payouts.connect_enabled(api),
            connect_account=account, connect_ready=affiliate_payouts.connect_ready(account),
            bank_payouts=affiliate_payouts.bank_payouts(api, affiliate_id),
            format_cents=format_cents,
        )

    def affiliate_setup_link(affiliate_user: dict[str, object]):
        base_url = build_public_base_url(request.url_root)
        try:
            url = affiliate_payouts.start_onboarding(
                sys.modules[__name__], get_affiliate(int(affiliate_user["affiliate_id"])),
                return_url=build_absolute_url(base_url, url_for("affiliate_payout_setup_return")),
                refresh_url=build_absolute_url(base_url, url_for("affiliate_payout_setup_refresh")),
            )
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("affiliate_payouts_page"))
        except Exception as exc:
            log_handled_exception("affiliate.payout_setup_failed", exc)
            flash("We couldn't reach Stripe to start payout setup. Please try again in a few minutes.")
            return redirect(url_for("affiliate_payouts_page"))
        record_audit_event("affiliate.payout_setup_started", actor_type="affiliate", actor_id=int(affiliate_user["id"]),
                           target_type="affiliate_account", target_id=affiliate_user["affiliate_id"])
        return redirect(url, code=303)

    @app.post("/affiliates/payouts/setup")
    def affiliate_payout_setup():
        affiliate_user = require_affiliate_user()
        if not isinstance(affiliate_user, dict):
            return affiliate_user
        return affiliate_setup_link(affiliate_user)

    @app.get("/affiliates/payouts/setup/refresh")
    def affiliate_payout_setup_refresh():
        """Stripe sends the partner here when a setup link expired; they get a fresh one."""
        affiliate_user = require_affiliate_user()
        if not isinstance(affiliate_user, dict):
            return affiliate_user
        return affiliate_setup_link(affiliate_user)

    @app.get("/affiliates/payouts/setup/return")
    def affiliate_payout_setup_return():
        affiliate_user = require_affiliate_user()
        if not isinstance(affiliate_user, dict):
            return affiliate_user
        try:
            # The Stripe account id always comes from our records for the signed-in partner, never from the URL.
            account = affiliate_payouts.refresh_account(sys.modules[__name__], int(affiliate_user["affiliate_id"]))
        except Exception as exc:
            log_handled_exception("affiliate.payout_setup_refresh_failed", exc)
            account = None
        if affiliate_payouts.connect_ready(account):
            flash("Payout setup is complete.")
        else:
            flash("Stripe still needs a few details before you can be paid. Use Continue setup to finish.")
        return redirect(url_for("affiliate_payouts_page"))

    @app.route("/affiliates/account", methods=["GET", "POST"])
    def affiliate_account_page():
        affiliate_user = require_affiliate_user()
        if not isinstance(affiliate_user, dict):
            return affiliate_user
        if request.method == "POST":
            if (request.form.get("new_password") or "") != (request.form.get("confirm_password") or ""):
                flash("The two new passwords don't match.")
                return redirect(url_for("affiliate_account_page"))
            try:
                updated = change_affiliate_password(int(affiliate_user["id"]), request.form.get("current_password") or "", request.form.get("new_password") or "")
            except ValueError as exc:
                flash(str(exc))
                return redirect(url_for("affiliate_account_page"))
            record_audit_event("affiliate.password_changed", actor_type="affiliate", actor_id=int(affiliate_user["id"]),
                               target_type="affiliate_account", target_id=affiliate_user["affiliate_id"])
            flash("Password changed. Other signed-in devices were signed out.")
            return affiliate_session_response(redirect(url_for("affiliate_account_page")), {**affiliate_user, "auth_version": updated["auth_version"]})
        account = get_affiliate(int(affiliate_user["affiliate_id"])) or {}
        return render_affiliate("affiliate_account.html", page_title="Your affiliate account",
                                statement_emails=bool(int(account.get("statement_emails", 1) or 0)))

    @app.get("/affiliate/kit/<slug>")
    def affiliate_share_kit(slug: str):
        affiliate = get_affiliate_by_slug(slug)
        if affiliate is None:
            abort(404)
        context = build_marketing_page_context(
            page_title="Your referral share kit",
            page_description="Approved images and posts with your referral link built in.",
            active_page="affiliate",
        )
        context["robots_meta"] = "noindex,nofollow"
        response = make_response(render_template(
            "marketing_share_kit.html",
            referral_url=build_absolute_url(build_public_base_url(request.url_root), f"/r/{affiliate['slug']}"),
            share_items=referral_share_items(str(affiliate["slug"])),
            **context,
        ))
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def note_referral_click(affiliate: dict[str, object]) -> str:
        """Remember the partner for this visitor and count the click. Returns the link's source label."""
        tag = clean_referral_tag(request.args.get("src"))
        session["affiliate_slug"] = str(affiliate["slug"])
        session["affiliate_tag"] = tag
        if request.method == "GET" and not REFERRAL_BOT_PATTERN.search(request.headers.get("User-Agent") or "bot"):
            try:
                record_affiliate_click(int(affiliate["id"]), tag)
            except Exception as exc:  # Counting must never break the link.
                log_handled_exception("affiliate.click_count_failed", exc)
        return tag

    @app.get("/r/<slug>/<art_slug>")
    def affiliate_referral_art(slug: str, art_slug: str):
        """A shared post: social sites read the image and wording; people continue to sign-up."""
        affiliate = get_affiliate_by_slug(slug)
        art = next((item for item in REFERRAL_ART if item["slug"] == art_slug), None)
        if affiliate is None or art is None:
            return redirect(url_for("customer_signup"))
        tag = note_referral_click(affiliate)
        marketing_base_url = build_marketing_base_url(request.url_root)
        response = make_response(render_template(
            "referral_landing.html",
            art=art,
            share_url=build_absolute_url(build_public_base_url(request.url_root), request.path),
            image_url=build_absolute_url(marketing_base_url, url_for("static", filename=art["image"])),
            continue_url=url_for("customer_signup"),
            post_description=f"{art['line']} {REFERRAL_POST_TAIL}",
        ))
        return set_referral_cookie(response, affiliate, tag)

    @app.get("/r/<slug>")
    def affiliate_referral(slug: str):
        landing = request.args.get("to") if request.args.get("to") in ("pricing", "signup") else "home"
        if landing == "signup":
            target = url_for("customer_signup")
        elif landing == "pricing":
            target = build_absolute_url(build_marketing_base_url(request.url_root), url_for("pricing_page"))
        else:
            target = build_marketing_base_url(request.url_root) + "/"
        response = redirect(target)
        affiliate = get_affiliate_by_slug(slug)
        if affiliate is not None:
            set_referral_cookie(response, affiliate, note_referral_click(affiliate))
        response.headers["Cache-Control"] = "no-store"
        return response

    def commission_wait_state(staff_user: dict[str, object]) -> dict[str, object]:
        """Why a reviewer has nothing to open: not approved yet, or no home has been shared."""
        commission = get_staff_commission_access(int(staff_user["id"])) or {}
        return {"name": commission.get("name") or "your commission",
                "approved": commission_review.reviewer_ready(commission)}

    def build_staff_account_context(page_title: str, setup_section: str | None = None) -> dict[str, object]:
        ensure_data_dirs()
        account_number = request.values.get("account_number")
        account_search = request.args.get("account_search")
        account_page_number = parse_positive_int(request.args.get("account_page"), default=1)
        staff_user = current_staff_user()
        commission_read_only = bool(staff_user and get_staff_commission_access(int(staff_user["id"])))
        commission_accounts: list[dict[str, object]] = []
        if commission_read_only:
            # Decide which account a commission user may see before anything is loaded,
            # so an unassigned account is never read (or created) on their behalf.
            commission_accounts = list_commission_accounts(int(staff_user["id"]))
            allowed_numbers = {str(item["account_number"]) for item in commission_accounts}
            if not commission_accounts:
                abort(make_response(render_template("customer_empty.html", page_title="Commission records", commission_wait=commission_wait_state(staff_user), active_account_number=""), 200))
            if account_number is None or normalize_account_number(account_number) not in allowed_numbers:
                account_number = str(commission_accounts[0]["account_number"])
            g.commission_review_account = normalize_account_number(account_number)
        scaffold = build_account_scaffold(account_number, account_search, account_page_number)
        if commission_read_only:
            scaffold["accounts"] = commission_accounts
        # The rules saved for the home being shown, not one standard set for every home.
        defaults = alert_rules.for_account(sys.modules[__name__], scaffold["account"]["account_number"])
        return {
            "defaults": defaults,
            "analysis": None,
            "account": scaffold["account"],
            "accounts": scaffold["accounts"],
            "account_page": scaffold["account_page"],
            "household_profile": scaffold["household_profile"],
            "load_items": scaffold["load_items"],
            "load_summary": scaffold["load_summary"],
            "common_load_catalog": COMMON_LOAD_CATALOG,
            "account_access": scaffold["account_access"],
            "utility_connections": scaffold["utility_connections"],
            "data_authorizations": scaffold["data_authorizations"],
            "has_active_data_authorization": scaffold["has_active_data_authorization"],
            "account_notes": list_account_notes(scaffold["account"]["account_number"], staff_user),
            "setup_section": setup_section,
            "active_account_number": scaffold["account"]["account_number"],
            "page_title": page_title,
            "commission_read_only": commission_read_only,
        }

    def build_customer_account_context(
        customer_user: dict[str, object],
        page_title: str,
        setup_section: str | None = None,
    ) -> dict[str, object] | None:
        ensure_data_dirs()
        account_number = request.values.get("account_number")
        account_search = request.args.get("account_search")
        account_page_number = parse_positive_int(request.args.get("account_page"), default=1)
        scaffold = build_customer_account_scaffold(customer_user, account_number, account_search, account_page_number)
        if scaffold["account"] is None:
            return None
        return {
            "defaults": build_settings_defaults(),
            "analysis": None,
            "account": scaffold["account"],
            "accounts": scaffold["accounts"],
            "account_page": scaffold["account_page"],
            "household_profile": scaffold["household_profile"],
            "load_items": scaffold["load_items"],
            "load_summary": scaffold["load_summary"],
            "common_load_catalog": COMMON_LOAD_CATALOG,
            "account_access": scaffold["account_access"],
            "customer_account_access": scaffold["customer_account_access"],
            "utility_connections": scaffold["utility_connections"],
            "data_authorizations": scaffold["data_authorizations"],
            "customer_data_authorization": scaffold["customer_data_authorization"],
            "has_active_data_authorization": scaffold["has_active_data_authorization"],
            "customer_passkeys": [row for row in list_passkey_credentials("customer", int(customer_user["id"])) if row["active"]],
            "usage_alert_emails": {
                "enabled": usage_alerts.enabled(sys.modules[__name__]),
                "preferences": usage_alerts.preferences(sys.modules[__name__], int(customer_user["id"]), int(scaffold["account"]["id"])),
                "stale_days": usage_alerts.stale_days(sys.modules[__name__]),
                "email": str(customer_user["email"]),
            },
            "account_notes": list_account_notes(
                scaffold["account"]["account_number"],
                {"kind": "customer", "user": customer_user},
            ),
            "setup_section": setup_section,
            "profile_equipment": (
                home_profile.profile_equipment(sys.modules[__name__], scaffold["account"], scaffold["load_items"])
                if setup_section == "inventory" else []
            ),
            "active_account_number": scaffold["account"]["account_number"],
            "customer_mode": True,
            "billing": load_customer_billing(
                int(customer_user["id"]),
                account_number=str(scaffold["account"]["account_number"]),
            ),
            "page_title": page_title,
        }

    def render_customer_setup_page(customer_user: dict[str, object], page_title: str, setup_section: str):
        context = build_customer_account_context(customer_user, page_title, setup_section)
        if context is None:
            return render_template("customer_empty.html", page_title="Your energy history", customer_mode=True, has_disabled_account=customer_has_disabled_account(str(customer_user["email"])))
        return render_template("setup_section.html", **context)

    def build_customer_signup_form_state(form_like=None) -> dict[str, str]:
        source = form_like or {}

        def value(name: str, default: str = "") -> str:
            raw = source.get(name, default)
            if raw is None:
                return default
            return str(raw)

        selected_plan_id = value("plan_id", DEFAULT_BILLING_PLAN_ID).strip().lower() or DEFAULT_BILLING_PLAN_ID
        return {
            "full_name": value("full_name"),
            "email": value("email"),
            "password": "",
            "account_number": value("account_number"),
            "energy_company": value("energy_company"),
            "meter_value": value("meter_value"),
            "address": value("address"),
            "zip_code": value("zip_code"),
            "plan_id": selected_plan_id,
            "accept_policies": "yes" if form_checkbox_checked(source.get("accept_policies")) else "",
            "confirm_account_authority": (
                "yes" if form_checkbox_checked(source.get("confirm_account_authority")) else ""
            ),
        }

    def signed_in_customer_adding_account() -> dict[str, object] | None:
        """A signed-in homeowner using sign-up to add (and pay for) another electric account."""
        if current_staff_user() is not None:
            return None
        return current_customer_user()

    def render_customer_signup_page(form_like=None):
        signup_form = build_customer_signup_form_state(form_like)
        adding_for = signed_in_customer_adding_account()
        if adding_for is not None:
            signup_form["email"] = str(adding_for["email"])
            signup_form["full_name"] = str(adding_for.get("full_name") or "")
        jurisdiction = infer_jurisdiction_code(signup_form["address"], signup_form["energy_company"])
        commission_notice = (
            "For a North Carolina service account, the North Carolina Utilities Commission may review the account record for regulatory work."
            if jurisdiction == "NC"
            else "Depending on the service location, the public utility commission with jurisdiction over the account may review the account record for regulatory work."
        )
        return render_template(
            "customer_signup.html",
            page_title="Add an Electric Account" if adding_for is not None else "Create Your Account",
            adding_for=adding_for,
            active_account_number=(
                choose_customer_account_number(str(adding_for["email"]), request.args.get("account_number")) or ""
            ) if adding_for else "",
            selected_plan_id=signup_form["plan_id"],
            signup_form=signup_form,
            commission_notice=commission_notice,
        )

    def start_customer_session(customer_user: dict[str, object]) -> None:
        session.clear()
        session.permanent = True
        session["customer_user_id"] = int(customer_user["id"])
        session["customer_auth_version"] = int(customer_user.get("auth_version") or 1)
        session["authenticated_at"] = int(time.time())

    def render_verification_notice(email: str | None = None):
        pending_email = (email or session.get("pending_verification_email") or "").strip()
        return render_template(
            "customer_verification_notice.html",
            page_title="Check Your Email",
            pending_email=pending_email,
            masked_email=mask_email_address(pending_email),
        )

    def continue_customer_after_verification(customer_user: dict[str, object], account_number: str | None = None):
        start_customer_session(customer_user)
        billing = load_customer_billing(int(customer_user["id"]), account_number=account_number)
        selected_plan = get_billing_plan(str(billing["plan_id"]))
        already_paid = str(billing.get("status") or "") in {"active", "trialing"}
        if selected_plan["payment_ready"] and not already_paid:
            try:
                session_obj = create_customer_checkout_session(
                    customer_user,
                    str(billing["plan_id"]),
                    build_public_base_url(request.url_root),
                    account_number or choose_customer_account_number(str(customer_user["email"])),
                )
                return redirect(str(session_obj["url"]))
            except Exception as exc:
                flash(user_facing_error_message(exc))
        if account_number:
            # Open the account they just added or confirmed, not the one they used last.
            remember_customer_account(str(customer_user["email"]), account_number)
        return redirect(url_for("customer_dashboard"))

    @app.context_processor
    def inject_affiliate_recurring():
        # Turn on only once renewal commissions are verified live (Stripe sends invoice events to this app).
        return {"affiliate_recurring_active": (os.getenv("POWER_AFFILIATE_RECURRING_ACTIVE") or "").strip() == "1"}

    app.jinja_env.filters["long_date"] = long_date
    app.jinja_env.filters["long_datetime"] = long_datetime

    @app.context_processor
    def inject_layout_context():
        layout_staff_user = current_staff_user()
        layout_commission = (
            get_staff_commission_access(int(layout_staff_user["id"])) if layout_staff_user is not None else None
        )
        layout_customer = current_customer_user()
        layout_homes = []
        if layout_customer is not None and layout_staff_user is None:
            try:
                layout_homes = list(list_customer_account_page(str(layout_customer["email"]), per_page=20)["accounts"])
            except Exception as exc:      # The menu must never be what stops a page from drawing.
                log_handled_exception("layout.customer_homes_failed", exc)
        return {
            "staff_user": layout_staff_user,
            "commission_read_only": layout_commission is not None
            or (layout_staff_user is not None and layout_staff_user.get("role") == "Commissioner"),
            "staff_admin_roles": STAFF_ADMIN_ROLES,
            "commission_preview": layout_commission if layout_commission and layout_commission.get("preview") else None,
            "commission_reviewer": layout_commission is not None,
            "household_guide": household_guide_enabled(),
            "commission_organizations": (
                list_commission_organizations()
                if layout_staff_user is not None and layout_staff_user.get("role") in STAFF_ADMIN_ROLES and layout_commission is None
                else []
            ),
            "customer_user": layout_customer,
            "customer_layout": customer_sections.layout(request.endpoint, request.view_args, request.args),
            "customer_homes": layout_homes,
            "staff_roles": STAFF_ROLES,
            "customer_access_levels": CUSTOMER_ACCESS_LEVELS,
            "billing_plans": list_offered_billing_plans(),
            "supported_feeds": list_supported_utility_adapters(),
            "utility_access_guides": list_utility_access_guides(),
            "utility_download_guides": UTILITY_DOWNLOAD_GUIDES,
            "get_utility_download_guide": get_utility_download_guide,
            "energy_company_choices": list_energy_companies(),
            "energy_company_option_groups": energy_company_option_groups,
            "supported_timezones": SUPPORTED_TIMEZONES,
            "history_date_range": history_date_range,
            "voice_inventory_available_for": voice_inventory_available_for,
            "duke_oauth_helper_download_url": DUKE_OAUTH_HELPER_DOWNLOAD_URL,
            "national_grid_available": national_grid.available(),
            "national_grid_provider_matches": national_grid.provider_matches,
            "xcel_available": xcel.available(),
            "xcel_provider_matches": xcel.provider_matches,
            "coned_oru_provider_key": coned_oru.provider_key,
            "coned_oru_available": coned_oru.available,
            "utility_provider_status": lambda account: provider_status.for_account(sys.modules[__name__], dict(account)),
            "csrf_token": get_csrf_token,
            "equipment_kinds": equipment_use.KINDS,
            "highest_reading_kw": highest_reading_kw,
            "recent_history_imports": lambda account: history_import.recent_for_account(sys.modules[__name__], str(account["account_number"])) if account and account.get("account_number") else [],
            "history_import_page_url": lambda item: url_for("import_job_page", public_id=item["id"]),
            "max_upload_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
            "today_iso": ddate.today().isoformat(),
            "explained_days": lambda account: set(day_insight.labels_by_date(sys.modules[__name__], account)) if account and account.get("id") else set(),
            "day_table": table_pages.days,
            "spike_table": lambda analysis, args: table_pages.spikes(sys.modules[__name__], analysis, args),
            "table_link": table_pages.link,
            "table_sort_link": table_pages.sort_link,
            "table_aria_sort": table_pages.aria_sort,
            "app_base_url": build_public_base_url(),
            "marketing_base_url": build_marketing_base_url(),
            "request_on_marketing_host": is_marketing_host(current_request_host()),
        }

    @app.before_request
    def send_marketing_host_app_routes_to_app_host():
        endpoint = request.endpoint or ""
        if not is_marketing_host(current_request_host()):
            return None
        if endpoint in marketing_endpoints:
            return None

        app_base_url = build_public_base_url(request.url_root)
        query_suffix = f"?{request.query_string.decode()}" if request.query_string else ""
        target = f"{app_base_url}{request.path}{query_suffix}"
        redirect_code = 307 if request.method not in {"GET", "HEAD", "OPTIONS"} else 302
        return redirect(target, code=redirect_code)

    def render_customer_dashboard(
        customer_user: dict[str, object],
        view: str = "overview",
        page_title: str = "Your energy history",
    ):
        ensure_data_dirs()
        account_number = request.values.get("account_number")
        account_search = request.args.get("account_search")
        account_page_number = parse_positive_int(request.args.get("account_page"), default=1)
        scaffold = build_customer_account_scaffold(customer_user, account_number, account_search, account_page_number)
        if scaffold["account"] is None:
            return render_template("customer_empty.html", page_title="Your energy history", customer_mode=True, has_disabled_account=customer_has_disabled_account(str(customer_user["email"])))

        latest_analysis = None
        account = scaffold["account"]
        defaults = alert_rules.for_account(sys.modules[__name__], account["account_number"])
        try:
            df, summary, baseline, alert_events = analyze_history_store(
                account_number=account["account_number"],
                tz_name=defaults["tz"],
                night_start_str=defaults["night_start"],
                night_end_str=defaults["night_end"],
                min_night_kw=defaults["min_night_kw"],
                night_multiplier=defaults["night_multiplier"],
                baseline_date=account.get("baseline_date"),
            )
            if not df.empty:
                latest_analysis = build_report_context(
                    "Customer history",
                    df,
                    summary,
                    alert_events,
                    baseline,
                    None,
                    defaults,
                    account=account,
                    accounts=scaffold["accounts"],
                    household_profile=scaffold["household_profile"],
                    load_items=scaffold["load_items"],
                    account_notes=list_account_notes(
                        account["account_number"],
                        {"kind": "customer", "user": customer_user},
                    ),
                    imported_files_count=count_imported_files(account["account_number"]),
                )
        except Exception:
            latest_analysis = None

        return render_template(
            "index.html",
            defaults=defaults,
            analysis=latest_analysis,
            account=account,
            accounts=scaffold["accounts"],
            account_page=scaffold["account_page"],
            household_profile=scaffold["household_profile"],
            load_items=scaffold["load_items"],
            load_summary=scaffold["load_summary"],
            account_access=scaffold["account_access"],
            customer_account_access=scaffold["customer_account_access"],
            utility_connections=scaffold["utility_connections"],
            data_authorizations=scaffold["data_authorizations"],
            customer_data_authorization=scaffold["customer_data_authorization"],
            has_active_data_authorization=scaffold["has_active_data_authorization"],
            staff_team=[],
            latest_invite_url=None,
            customer_mode=True,
            billing=load_customer_billing(
                int(customer_user["id"]),
                account_number=str(account["account_number"]),
            ),
            active_account_number=account["account_number"],
            page_title=page_title,
            analysis_view=view,
            my_home=(
                my_home.build(
                    sys.modules[__name__], latest_analysis, account,
                    setup_wizard.status(sys.modules[__name__], account),
                    provider_status.for_account(sys.modules[__name__], dict(account)),
                )
                if view == "overview" and latest_analysis else None
            ),
        )

    @app.get("/first-run")
    def first_run():
        if not staff_bootstrap_needed():
            if current_staff_user() is not None:
                return redirect(url_for("index"))
            return redirect(url_for("login"))
        return render_template(
            "first_run.html",
            page_title="Commission Setup",
            setup_token_required=bool((os.getenv("POWER_FIRST_RUN_TOKEN") or "").strip()) or is_production_environment(),
        )

    @app.post("/first-run")
    def create_first_run_user():
        if not staff_bootstrap_needed():
            return redirect(url_for("login"))
        expected_setup_token = (os.getenv("POWER_FIRST_RUN_TOKEN") or "").strip()
        if is_production_environment() and not expected_setup_token:
            flash("Set POWER_FIRST_RUN_TOKEN on the server before creating the first commissioner.")
            return redirect(url_for("first_run"))
        if expected_setup_token and not secrets.compare_digest(
            expected_setup_token.encode("utf-8"),
            (request.form.get("setup_token") or "").strip().encode("utf-8"),
        ):
            flash("That setup code is not correct.")
            return redirect(url_for("first_run"))
        try:
            staff_user = create_first_staff_user(
                request.form.get("email", ""),
                request.form.get("full_name", ""),
                request.form.get("password", ""),
            )
        except Exception as exc:
            flash(user_facing_error_message(exc))
            return redirect(url_for("first_run"))

        session.clear()
        session.permanent = True
        session["staff_user_id"] = int(staff_user["id"])
        session["staff_auth_version"] = int(staff_user.get("auth_version") or 1)
        session["authenticated_at"] = int(time.time())
        record_audit_event(
            "staff.first_run_completed",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="staff_user",
            target_id=staff_user["id"],
        )
        return redirect(url_for("index"))

    def load_pending_signup() -> dict[str, object] | None:
        sealed = session.get(PENDING_SIGNUP_SESSION_KEY)
        if not sealed:
            return None
        try:
            pending = json.loads(unseal_secret_value(str(sealed)) or "")
            if not isinstance(pending, dict) or not isinstance(pending.get("fields"), dict):
                raise ValueError("pending sign-up is malformed")
            if time.time() - float(pending.get("created_at") or 0) > PENDING_SIGNUP_MAX_AGE_SECONDS:
                raise ValueError("pending sign-up expired")
        except Exception:
            session.pop(PENDING_SIGNUP_SESSION_KEY, None)
            return None
        return pending

    def save_pending_signup(pending: dict[str, object]) -> None:
        sealed = seal_secret_value(json.dumps(pending, sort_keys=True, separators=(",", ":")))
        if not sealed or len(sealed) > PENDING_SIGNUP_MAX_SEALED_LENGTH:
            raise ValueError("Some details are too long to hold during payment. Shorten the house notes and try again.")
        session.permanent = True
        session[PENDING_SIGNUP_SESSION_KEY] = sealed

    def finish_signup_response(customer_user: dict[str, object], account: dict[str, object]):
        if not customer_user.get("email_verified"):
            session.clear()
            session.permanent = True
            session["pending_verification_email"] = str(customer_user["email"])
            try:
                send_customer_verification_email(
                    customer_user,
                    build_public_base_url(request.url_root),
                )
                record_audit_event(
                    "customer.email_verification_sent",
                    actor_type="customer",
                    actor_id=int(customer_user["id"]),
                    account_number=str(account["account_number"]),
                    target_type="customer_user",
                    target_id=customer_user["id"],
                )
            except Exception as exc:
                flash("We could not send the confirmation message. Try sending it again in a moment.")
                record_audit_event(
                    "customer.email_verification_delivery_failed",
                    actor_type="customer",
                    actor_id=int(customer_user["id"]),
                    account_number=str(account["account_number"]),
                    target_type="customer_user",
                    target_id=customer_user["id"],
                    metadata={"error_type": type(exc).__name__},
                )
            return render_verification_notice(str(customer_user["email"]))
        return continue_customer_after_verification(customer_user, str(account["account_number"]))

    @app.get("/accounts/add")
    def customer_add_account():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return redirect(url_for("customer_signup"))

    @app.get("/signup")
    def customer_signup():
        pending = load_pending_signup()
        if pending is None:
            return render_customer_signup_page(request.args)
        if request.args.get("resume") != "1" and pending.get("checkout_session_id"):
            # A customer who paid but never got back from Stripe can finish here.
            try:
                retrieve_paid_signup_checkout(str(pending["checkout_session_id"]), str(pending["reference"]))
                return redirect(url_for("customer_signup_complete", session_id=pending["checkout_session_id"]))
            except Exception:
                pass
        return render_customer_signup_page(pending["fields"])

    def start_paid_signup(energy_company: str, plan_id: str):
        authenticated_customer_user_id = (current_customer_user() or {}).get("id")
        check_customer_signup(
            email=request.form.get("email", ""),
            account_number=request.form.get("account_number"),
            energy_company=energy_company,
            meter_value=request.form.get("meter_value"),
            household_form=request.form,
            plan_id=plan_id,
            authenticated_customer_user_id=authenticated_customer_user_id,
        )
        fields = {name: str(request.form.get(name) or "")[:1000] for name in SIGNUP_FORM_FIELDS}
        previous = load_pending_signup()
        if previous is not None and previous.get("fields") == fields and previous.get("plan_id") == plan_id and previous.get("energy_company") == energy_company:
            # The same form again from this browser (a second click, another tab, or back from Stripe).
            # Send them to the payment page they already have instead of opening a second one.
            try:
                configure_stripe()
                earlier = stripe.checkout.Session.retrieve(str(previous.get("checkout_session_id") or ""))
                if str(extract_mapping_value(earlier, "client_reference_id") or "") == SIGNUP_CHECKOUT_REFERENCE_PREFIX + str(previous["reference"]):
                    if str(extract_mapping_value(earlier, "payment_status") or "") in PAID_CHECKOUT_PAYMENT_STATUSES:
                        return redirect(url_for("customer_signup_complete", session_id=previous["checkout_session_id"]))
                    earlier_url = str(extract_mapping_value(earlier, "url") or "")
                    if str(extract_mapping_value(earlier, "status") or "") == "open" and earlier_url:
                        return redirect(earlier_url)
            except Exception as exc:
                log_handled_exception("billing.previous_checkout_lookup_failed", exc)
        if signup_recovery.paid_for_account(sys.modules[__name__], str(request.form.get("account_number") or "")):
            raise ValueError(
                "A payment for this electric account has already been received and the account is being set up. "
                f"Check your email for a link to sign in, or contact {SUPPORT_EMAIL}."
            )
        reference = secrets.token_urlsafe(24)
        pending = {
            "version": 1,
            "reference": reference,
            "created_at": int(time.time()),
            "accepted_at": timestamp_now(),
            "fields": fields,
            "energy_company": energy_company,
            "plan_id": plan_id,
            "evidence_remote_hash": request_remote_hash(),
            "evidence_user_agent_hash": request_user_agent_hash(),
            "authenticated_customer_user_id": authenticated_customer_user_id,
            "affiliate_slug": current_referral()[0],
            "affiliate_tag": current_referral()[1],
            "checkout_session_id": "cs_" + "x" * 64,
        }
        save_pending_signup(pending)  # Size check before anything reaches Stripe.
        try:
            checkout = create_signup_checkout_session(
                str(pending["fields"]["email"]),
                plan_id,
                reference,
                build_public_base_url(request.url_root),
                affiliate_slug=str(pending["affiliate_slug"]) or None,
            )
        except Exception:
            session.pop(PENDING_SIGNUP_SESSION_KEY, None)
            raise
        pending["checkout_session_id"] = str(checkout["id"])
        save_pending_signup(pending)
        try:
            # Kept server-side too, encrypted, so the account can be finished if this browser never returns.
            signup_recovery.remember(sys.modules[__name__], pending, str(checkout["id"]))
        except Exception as exc:
            log_handled_exception("billing.signup_remember_failed", exc)
        return redirect(str(checkout["url"]))

    @app.post("/signup")
    def customer_signup_post():
        adding_for = signed_in_customer_adding_account()
        if adding_for is not None:
            # A signed-in customer can only add accounts to their own login.
            form = request.form.copy()
            form["email"] = str(adding_for["email"])
            form["full_name"] = str(adding_for.get("full_name") or form.get("full_name") or "")
            request.form = form
        selected_plan_id = request.form.get("plan_id") or DEFAULT_BILLING_PLAN_ID
        try:
            accept_policies = form_checkbox_checked(request.form.get("accept_policies"))
            confirm_account_authority = form_checkbox_checked(
                request.form.get("confirm_account_authority")
            )
            if not accept_policies:
                raise ValueError("Agree to the Terms and Privacy Notice to create an account.")
            if not confirm_account_authority:
                raise ValueError("Confirm that you are allowed to manage this electric account.")
            energy_company = resolve_energy_company_for_form(request.form, require_zip=True)
            if get_billing_plan(selected_plan_id).get("payment_ready"):
                return start_paid_signup(energy_company, selected_plan_id)
            customer_user, account, billing = create_customer_signup(
                email=request.form.get("email", ""),
                full_name=request.form.get("full_name", ""),
                password=request.form.get("password", ""),
                account_number=request.form.get("account_number"),
                energy_company=energy_company,
                meter_value=request.form.get("meter_value"),
                plan_id=selected_plan_id,
                household_form=request.form,
                accept_policies=accept_policies,
                confirm_account_authority=confirm_account_authority,
                evidence_remote_hash=request_remote_hash(),
                evidence_user_agent_hash=request_user_agent_hash(),
                authenticated_customer_user_id=(current_customer_user() or {}).get("id"),
            )
        except Exception as exc:
            flash(user_facing_error_message(exc))
            return render_customer_signup_page(request.form)

        record_signup_events(customer_user, account, billing)
        return finish_signup_response(customer_user, account)

    def finish_paid_signup_response(outcome: dict[str, object]):
        """Respond to the browser that started a paid sign-up, once its account exists."""
        customer_user, account = outcome["customer_user"], outcome["account"]
        if customer_user.get("email_verified"):
            return continue_customer_after_verification(customer_user, str(account["account_number"]))
        session.clear()
        session.permanent = True
        session["pending_verification_email"] = str(customer_user["email"])
        try:
            signup_recovery.send_verification_once(
                sys.modules[__name__], outcome["row"], customer_user, build_public_base_url(request.url_root)
            )
        except Exception as exc:
            flash("We could not send the confirmation message. Try sending it again in a moment.")
            record_audit_event(
                "customer.email_verification_delivery_failed",
                actor_type="customer",
                actor_id=int(customer_user["id"]),
                account_number=str(account["account_number"]),
                target_type="customer_user",
                target_id=customer_user["id"],
                metadata={"error_type": type(exc).__name__},
            )
        return render_verification_notice(str(customer_user["email"]))

    def finish_paid_signup(session_id: str, notify: bool) -> dict[str, object]:
        outcome = signup_recovery.finalize(sys.modules[__name__], session_id, notify=notify, base_url=build_public_base_url(request.url_root))
        if outcome["status"] == "busy":
            # The webhook is creating the account at this moment. Give it a few seconds.
            outcome = signup_recovery.wait_for(sys.modules[__name__], session_id)
        return outcome

    def paid_signup_problem_response(outcome: dict[str, object]):
        """Shared answers for a sign-up that is not finished. Never reveals anything about the account."""
        status = outcome["status"]
        paid = status == "busy" or (outcome.get("row") or {}).get("status") == "paid"
        if status == "unpaid":
            flash("Payment has not finished yet. Please wait a moment and try again.")
            return redirect(url_for("customer_signup", resume=1))
        if status == "failed" and not paid:
            flash(user_facing_error_message(outcome["error"]))
            return redirect(url_for("customer_signup", resume=1))
        if status == "busy":
            flash("Your payment went through and we are finishing your account now. Check your email in a few minutes for a link to sign in.")
        else:
            flash(
                "Your payment went through, but we could not finish setting up the account yet. "
                f"We have a record of your payment and will finish it. Contact {SUPPORT_EMAIL} if you do not hear from us."
            )
        return redirect(url_for("login"))

    @app.get("/signup/complete")
    def customer_signup_complete():
        pending = load_pending_signup()
        session_id = (request.args.get("session_id") or "").strip()
        if pending is None:
            # This browser no longer holds the sign-up (closed tab, another device, expired session).
            # The stored copy lets the account be finished, but nobody is signed in from here: the new
            # customer gets in through the link emailed to the address they typed.
            outcome = finish_paid_signup(session_id, notify=True) if session_id else signup_recovery.result("missing")
            if current_customer_user() is not None:
                return redirect(url_for("customer_dashboard"))
            if outcome["status"] == "missing":
                flash(
                    "Your payment went through, but this browser no longer has your sign-up details. "
                    f"Contact {SUPPORT_EMAIL} and we will finish setting up your account."
                )
                return redirect(url_for("login"))
            if outcome["status"] != "completed":
                return paid_signup_problem_response(outcome)
            flash(
                "Your payment went through and your account is ready. "
                "Use the link we emailed you to sign in, or ask for a new one below."
            )
            return redirect(url_for("login"))
        if not session_id or not secrets.compare_digest(session_id, str(pending.get("checkout_session_id") or "")):
            flash("That payment link does not match this sign-up. Please start again.")
            return redirect(url_for("customer_signup", resume=1))
        stored = signup_recovery.get_by_session(sys.modules[__name__], session_id)
        if stored is None:
            # Storing the sign-up failed when it started. This browser still has it, so store it now.
            signup_recovery.remember(sys.modules[__name__], pending, session_id)
        elif not secrets.compare_digest(str(stored["reference"]), str(pending.get("reference") or "")):
            flash("That payment link does not match this sign-up. Please start again.")
            return redirect(url_for("customer_signup", resume=1))
        outcome = finish_paid_signup(session_id, notify=False)
        if outcome["status"] != "completed":
            return paid_signup_problem_response(outcome)
        session.pop(PENDING_SIGNUP_SESSION_KEY, None)
        authenticated_customer_user_id = pending.get("authenticated_customer_user_id")
        if authenticated_customer_user_id and (current_customer_user() or {}).get("id") != authenticated_customer_user_id:
            flash("Your new electric account is ready. Sign in with the account that started this payment to see it.")
            return redirect(url_for("login"))
        return finish_paid_signup_response(outcome)

    @app.get("/customer/verification-sent")
    def customer_verification_sent():
        return render_verification_notice()

    @app.post("/customer/verification/resend")
    def customer_verification_resend():
        email = request.form.get("email") or session.get("pending_verification_email") or ""
        identity_hash = auth_request_identity("customer_verification_resend", str(email))
        limit_status = auth_rate_limit_status("customer_verification_resend", identity_hash)
        if limit_status["blocked"] or account_limit_blocked("customer_verification_resend", str(email), 10, 3600):
            flash("Please wait before asking for another confirmation message.")
            return render_verification_notice(str(email)), 429
        record_auth_failure("customer_verification_resend", identity_hash)
        customer_user = get_customer_user_by_email(str(email))
        if customer_user is not None and not customer_user.get("email_verified"):
            try:
                send_customer_verification_email(customer_user, build_public_base_url(request.url_root))
                record_audit_event(
                    "customer.email_verification_resent",
                    actor_type="customer",
                    actor_id=int(customer_user["id"]),
                    target_type="customer_user",
                    target_id=customer_user["id"],
                )
            except Exception as exc:
                record_audit_event(
                    "customer.email_verification_delivery_failed",
                    actor_type="customer",
                    actor_id=int(customer_user["id"]),
                    target_type="customer_user",
                    target_id=customer_user["id"],
                    metadata={"error_type": type(exc).__name__},
                )
        session["pending_verification_email"] = str(email).strip()
        flash("If that address still needs confirmation, a new message is on its way.")
        return render_verification_notice(str(email))

    @app.get("/customer/verify-email")
    def customer_verify_email():
        token = request.args.get("token", "")
        token_record = load_valid_customer_auth_token(token, "verify_email")
        return render_template(
            "customer_verify_email.html",
            page_title="Confirm Your Email",
            token=token,
            token_valid=token_record is not None,
            masked_email=(
                mask_email_address(str(token_record["customer_user"]["email"]))
                if token_record is not None
                else ""
            ),
        )

    @app.post("/customer/verify-email")
    def customer_verify_email_post():
        try:
            customer_user = verify_customer_email(request.form.get("token"))
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("customer_verification_sent"))
        session.pop("pending_verification_email", None)
        account_number = choose_customer_account_number(str(customer_user["email"]))
        record_audit_event(
            "customer.email_verified",
            actor_type="customer",
            actor_id=int(customer_user["id"]),
            account_number=account_number,
            target_type="customer_user",
            target_id=customer_user["id"],
        )
        flash("Your email address is confirmed.")
        return continue_customer_after_verification(customer_user, account_number)

    @app.get("/customer/forgot-password")
    def customer_forgot_password():
        return render_template(
            "customer_forgot_password.html",
            page_title="Reset Your Password",
            request_sent=False,
        )

    @app.post("/customer/forgot-password")
    def customer_forgot_password_post():
        email = request.form.get("email", "")
        identity_hash = auth_request_identity("customer_password_reset", email)
        limit_status = auth_rate_limit_status("customer_password_reset", identity_hash)
        if limit_status["blocked"] or account_limit_blocked("customer_password_reset", email, 10, 3600):
            return (
                render_template(
                    "customer_forgot_password.html",
                    page_title="Reset Your Password",
                    request_sent=True,
                    rate_limited=True,
                ),
                429,
            )
        record_auth_failure("customer_password_reset", identity_hash)
        customer_user = get_customer_user_by_email(email)
        delivered = False
        if customer_user is not None and customer_user.get("is_active"):
            try:
                send_customer_password_reset_email(customer_user, build_public_base_url(request.url_root))
                delivered = True
            except Exception:
                delivered = False
        record_audit_event(
            "customer.password_reset_requested",
            actor_type="customer" if customer_user is not None else "anonymous",
            actor_id=None if customer_user is None else int(customer_user["id"]),
            target_type="customer_user" if customer_user is not None else None,
            target_id=None if customer_user is None else customer_user["id"],
            metadata={"delivery_attempted": delivered},
        )
        return render_template(
            "customer_forgot_password.html",
            page_title="Reset Your Password",
            request_sent=True,
            rate_limited=False,
        )

    @app.get("/customer/reset-password")
    def customer_reset_password():
        token = request.args.get("token", "")
        token_record = load_valid_customer_auth_token(token, "password_reset")
        return render_template(
            "customer_reset_password.html",
            page_title="Choose a New Password",
            token=token,
            token_valid=token_record is not None,
        )

    @app.post("/customer/reset-password")
    def customer_reset_password_post():
        try:
            if request.form.get("password") != request.form.get("password_confirm"):
                raise ValueError("Enter the same new password twice.")
            customer_user = reset_customer_password(
                request.form.get("token"),
                request.form.get("password"),
            )
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("customer_forgot_password"))
        session.clear()
        record_audit_event(
            "customer.password_reset_completed",
            actor_type="customer",
            actor_id=int(customer_user["id"]),
            account_number=choose_customer_account_number(str(customer_user["email"])),
            target_type="customer_user",
            target_id=customer_user["id"],
        )
        flash("Your password has been changed. Sign in with the new password.")
        return redirect(url_for("login"))

    @app.get("/customer/login")
    def customer_login():
        if current_customer_user() is not None and current_staff_user() is None:
            return redirect(url_for("customer_dashboard"))
        return redirect(url_for("login", next=request.args.get("next", "")))

    @app.post("/customer/login")
    def customer_login_post():
        return login_post()

    @app.post("/customer/login/passkey/start")
    def customer_passkey_start():
        # Old address: sign-in now has one passkey flow that knows about every kind of login.
        return redirect(url_for("sign_in_passkey_start"), code=308)

    @app.post("/customer/login/passkey/finish")
    def customer_passkey_finish():
        return redirect(url_for("sign_in_passkey_finish"), code=308)

    @app.get("/pricing")
    def pricing_page():
        customer_user = current_customer_user()
        billing = None if customer_user is None else load_customer_billing(int(customer_user["id"]))
        return render_template(
            "marketing_pricing.html",
            billing=billing,
            **build_marketing_page_context(
                page_title="Pricing",
                page_description="Choose the Home Energy Watch plan that fits one household, a small review desk, or a commission pilot.",
                active_page="pricing",
            ),
        )

    @app.get("/how-it-works")
    def how_it_works_page():
        return render_template(
            "marketing_how_it_works.html",
            **build_marketing_page_context(
                page_title="How It Works",
                page_description="See how Home Energy Watch turns utility exports into a clear overnight-load review you can use at home or in a commission follow-up.",
                active_page="how-it-works",
            ),
        )

    @app.get("/for-homeowners")
    def for_homeowners_page():
        return render_template(
            "marketing_homeowners.html",
            **build_marketing_page_context(
                page_title="For Homeowners",
                page_description="Use Home Energy Watch to compare your overnight baseline, flagged nights, and utility export history without giving up your own records.",
                active_page="for-homeowners",
            ),
        )

    @app.get("/utilities")
    def utilities_page():
        return render_template(
            "marketing_utilities.html",
            guide_count=len(UTILITY_DOWNLOAD_GUIDES),
            **build_marketing_page_context(
                page_title="Supported Utilities",
                page_description="Download guidance for the electric utilities Home Energy Watch currently supports, plus compatible usage files from other providers.",
                active_page="utilities",
            ),
        )

    @app.get("/features")
    def features_page():
        return render_template(
            "marketing_features.html",
            **build_marketing_page_context(
                page_title="Features",
                page_description="Usage analytics, overnight baselines, flagged-night detection, appliance and weather context, reports and multi-account tools.",
                active_page="features",
            ),
        )

    @app.get("/for-professionals")
    def for_professionals_page():
        return render_template(
            "marketing_professionals.html",
            **build_marketing_page_context(
                page_title="For Professionals",
                page_description="Review many electric accounts in one workspace, with case notes, shared access and evidence-ready exports.",
                active_page="for-professionals",
            ),
        )

    @app.get("/about")
    def about_page():
        return render_template(
            "marketing_about.html",
            **build_marketing_page_context(
                page_title="About Us",
                page_description="Home Energy Watch turns the electricity readings your utility provides into a clear, organized record.",
                active_page="about",
            ),
        )

    @app.get("/press")
    def press_page():
        return render_template(
            "marketing_press.html",
            press_images=PRESS_IMAGES,
            **build_marketing_page_context(
                page_title="Press",
                page_description="Images, logos and background on Home Energy Watch for press and partners.",
                active_page="press",
            ),
        )

    @app.get("/favicon.ico")
    def favicon_ico():
        return send_from_directory(STATIC_DIR, "favicon.ico", mimetype="image/vnd.microsoft.icon", max_age=86400)

    @app.get("/contact")
    def contact_page():
        return render_template(
            "marketing_contact.html",
            **build_marketing_page_context(
                page_title="Contact",
                page_description="Questions about your account, your reports or Home Energy Watch? Get in touch with our team.",
                active_page="contact",
            ),
        )

    @app.get("/for-commissions")
    def for_commissions_page():
        return render_template(
            "marketing_commissions.html",
            **build_marketing_page_context(
                page_title="For Commissions",
                page_description="Review export files, compare periods, and keep a sharper record when an overnight-load question needs a regulator follow-up.",
                active_page="for-commissions",
            ),
        )

    @app.get("/terms")
    def terms_page():
        return render_template(
            "marketing_terms.html",
            effective_date=long_date(CURRENT_TERMS_VERSION),
            **build_marketing_page_context(
                page_title="Terms",
                page_description="The terms for using Home Energy Watch to store and review electric usage history.",
                active_page="terms",
            ),
        )

    @app.get("/privacy")
    def privacy_page():
        return render_template(
            "marketing_privacy.html",
            effective_date=long_date(CURRENT_PRIVACY_VERSION),
            **build_marketing_page_context(
                page_title="Privacy Notice",
                page_description="How Home Energy Watch handles account, household, usage, and billing information.",
                active_page="privacy",
            ),
        )

    @app.get("/utility-data-authorization")
    def utility_data_authorization_page():
        return render_template(
            "marketing_data_authorization.html",
            effective_date=long_date(CURRENT_UTILITY_AUTHORIZATION_VERSION),
            authorization_scope=UTILITY_AUTHORIZATION_SCOPE,
            **build_marketing_page_context(
                page_title="Utility Data Permission",
                page_description="What permission Home Energy Watch needs to import and analyze electric usage history.",
                active_page="utility-data-authorization",
            ),
        )

    @app.post("/billing/checkout")
    def billing_checkout():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        billing_account_number = resolve_billing_manager_account(
            customer_user,
            request.form.get("account_number") or request.args.get("account_number"),
        )
        if billing_account_number is None:
            flash("Manager access is required to manage billing for this account.")
            return redirect(url_for("pricing_page"))
        try:
            session_obj = create_customer_checkout_session(
                customer_user,
                request.form.get("plan_id"),
                build_public_base_url(request.url_root),
                billing_account_number,
            )
        except Exception as exc:
            flash(user_facing_error_message(exc))
            return redirect(url_for("pricing_page"))
        record_audit_event(
            "billing.checkout_started",
            actor_type="customer",
            actor_id=int(customer_user["id"]),
            account_number=billing_account_number,
            target_type="stripe_checkout_session",
            target_id=session_obj.get("id"),
            metadata={"plan_id": str(request.form.get("plan_id") or "")},
        )
        return redirect(str(session_obj["url"]))

    @app.get("/billing/success")
    def billing_success():
        customer_user = current_customer_user()
        if customer_user is None:
            return redirect(url_for("login"))
        try:
            billing = refresh_customer_billing_from_stripe(customer_user, request.args.get("session_id"))
            record_audit_event(
                "billing.status_refreshed",
                actor_type="customer",
                actor_id=int(customer_user["id"]),
                account_number=choose_customer_account_number(str(customer_user["email"])),
                target_type="customer_billing",
                target_id=customer_user["id"],
                metadata={"status": str(billing.get("status") or "")},
            )
        except Exception as exc:
            log_handled_exception("billing.status_refresh_failed", exc)
        flash("Billing is being confirmed.")
        return redirect(url_for("customer_dashboard"))

    @app.get("/billing/cancel")
    def billing_cancel():
        flash("Billing was not changed.")
        if current_customer_user() is not None:
            return redirect(url_for("customer_dashboard"))
        return redirect(url_for("pricing_page"))

    def resolve_billing_manager_account(customer_user: dict[str, object], requested_account_number: str | None) -> str | None:
        """Billing changes payment details for the whole account, so only Managers may open it."""
        account_number = choose_customer_account_number(str(customer_user["email"]), requested_account_number)
        if account_number is None:
            return None
        access = get_customer_account_access(str(customer_user["email"]), account_number)
        if access is None or access.get("access_level") != "Manager":
            return None
        return account_number

    @app.post("/billing/portal")
    def billing_portal():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        billing_account_number = resolve_billing_manager_account(
            customer_user,
            request.form.get("account_number") or request.args.get("account_number"),
        )
        if billing_account_number is None:
            flash("Manager access is required to manage billing for this account.")
            return redirect(url_for("customer_dashboard"))
        try:
            session_obj = create_customer_portal_session(
                customer_user,
                build_public_base_url(request.url_root),
                billing_account_number,
            )
        except Exception as exc:
            flash(user_facing_error_message(exc))
            return redirect(url_for("customer_dashboard"))
        record_audit_event(
            "billing.portal_opened",
            actor_type="customer",
            actor_id=int(customer_user["id"]),
            account_number=billing_account_number,
            target_type="customer_billing",
            target_id=customer_user["id"],
        )
        return redirect(str(session_obj["url"]))

    @app.post("/stripe/webhook")
    def stripe_webhook():
        event = None
        try:
            if stripe is None:
                return jsonify({"error": "Stripe is not available in this build."}), 400
            webhook_secret = get_stripe_webhook_secret()
            if not webhook_secret:
                return jsonify({"error": "Stripe webhook is not connected."}), 400
            payload = request.get_data()
            signature = request.headers.get("Stripe-Signature", "")
            event = stripe.Webhook.construct_event(payload, signature, webhook_secret)
            outcome = process_stripe_event(event)
            ops_queue.resolve(sys.modules[__name__], "stripe_event", str(event.get("id") or ""))
            if outcome != "processed":
                return jsonify({"received": True, "status": outcome})
            event_type = str(event.get("type") or "unknown")
            record_audit_event(
                "billing.webhook_processed",
                actor_type="system",
                target_type="stripe_event",
                target_id=event.get("id"),
                metadata={"event_type": event_type},
            )
        except Exception as exc:
            log_handled_exception("billing.webhook_failed", exc)
            if event is not None:
                # A genuine, signed event we could not apply. (A bad signature is not recorded: it is not ours.)
                ops_queue.note_stripe_event_failure(sys.modules[__name__], str(event.get("id") or ""), str(event.get("type") or ""), exc)
            return jsonify({"error": "Webhook could not be processed."}), 400
        return jsonify({"received": True})

    @app.post("/stripe/connect-webhook")
    def stripe_connect_webhook():
        """Events about partners' own Stripe accounts: setup status and Stripe's payments to their bank.

        This is a second Stripe endpoint with its own signing secret. It never moves money.
        """
        try:
            if stripe is None:
                return jsonify({"error": "Stripe is not available in this build."}), 400
            webhook_secret = get_stripe_connect_webhook_secret()
            if not webhook_secret:
                return jsonify({"error": "Stripe partner-account webhook is not connected."}), 400
            event = stripe.Webhook.construct_event(request.get_data(), request.headers.get("Stripe-Signature", ""), webhook_secret)
            outcome = process_stripe_connect_event(event)
            if outcome == "handled":
                record_audit_event(
                    "affiliate.connect_webhook_processed",
                    actor_type="system",
                    target_type="stripe_event",
                    target_id=event.get("id"),
                    metadata={"event_type": str(event.get("type") or "unknown")},
                )
        except Exception as exc:
            log_handled_exception("affiliate.connect_webhook_failed", exc)
            return jsonify({"error": "Webhook could not be processed."}), 400
        return jsonify({"received": True, "status": outcome})

    @app.get("/customer")
    def customer_dashboard():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_dashboard(customer_user)

    @app.get("/customer/alerts")
    def customer_alerts_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_dashboard(customer_user, "spikes", "Spike intervals")

    @app.get("/customer/home-setup")
    def customer_home_setup_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_dashboard(customer_user, "setup", "What's in your house")

    @app.get("/customer/hourly")
    def customer_hourly_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_dashboard(customer_user, "hourly", "Hourly pattern")

    @app.get("/customer/days")
    def customer_days_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_dashboard(customer_user, "days", "Days")

    @app.get("/customer/ask")
    def customer_ask_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        if not household_guide_enabled():
            return redirect(url_for("customer_dashboard", account_number=request.args.get("account_number")))
        return render_customer_dashboard(customer_user, "ask", "Household Guide")

    def render_customer_section(customer_user: dict[str, object], template: str, page_title: str):
        context = build_customer_account_context(customer_user, page_title)
        if context is None:
            return render_template("customer_empty.html", page_title=page_title, customer_mode=True, has_disabled_account=customer_has_disabled_account(str(customer_user["email"])))
        return render_template(template, **context)

    @app.get("/customer/compare")
    def customer_compare_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_section(customer_user, "compare_page.html", "Compare periods")

    @app.get("/customer/notes")
    def customer_notes_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_section(customer_user, "notes_page.html", "Notes")

    @app.get("/customer/get-history")
    def customer_get_history_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_section(customer_user, "get_history_page.html", "Get your history")

    @app.get("/customer/account")
    def customer_account_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        # Every home on this sign-in, with a search. A home's own details are on My House and
        # Utility account details.
        return render_customer_setup_page(customer_user, "Your homes", "account")

    def customer_home_page(write: bool = False):
        """The signed-in customer and the home a customer page is about, or the response to send instead."""
        account_number = request.values.get("account_number")
        if current_staff_user() is not None:
            return redirect(url_for("account_page", account_number=account_number)), None, None
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user, None, None
        if not normalize_account_number(account_number):
            # No home named: open the one this person last had open, as every other customer page does.
            account_number = choose_customer_account_number(str(customer_user["email"]))
            if not account_number:
                return render_template("customer_empty.html", page_title="Your energy history", customer_mode=True,
                                       has_disabled_account=customer_has_disabled_account(str(customer_user["email"]))), None, None
        actor = require_account_actor(account_number, write=write)
        if not isinstance(actor, dict):
            return actor, None, None
        account = find_account(account_number)
        if account is None:
            abort(404)
        return None, actor, account

    @app.route("/customer/house", methods=["GET", "POST"])
    def customer_house_page():
        """My House: the people, the year built, the size, and anything lasting about the building."""
        response, actor, account = customer_home_page(write=request.method == "POST")
        if response is not None:
            return response
        api = sys.modules[__name__]
        values = home_profile.house(api, account)
        if request.method == "POST":
            try:
                home_profile.save_house(api, account, request.form)
                record_actor_event(actor, "account.house_details_saved", account_number=account["account_number"],
                                   target_type="account", target_id=account["account_number"])
                flash("House details saved.")
                return redirect(url_for("customer_house_page", account_number=account["account_number"]))
            except ValueError as exc:
                flash(str(exc))
                # What was typed stays on the page so it can be corrected, not retyped.
                values = {"occupant_count": request.form.get("occupant_count", ""), "year_built": request.form.get("year_built", ""),
                          "square_footage": request.form.get("square_footage", ""), "about": request.form.get("about", "")}
        return render_template(
            "customer_house.html", house=values, people_choices=home_profile.people_choices(),
            about_limit=home_profile.ABOUT_LIMIT, this_year=datetime.now().year,
            can_edit=actor["account_access"]["access_level"] == "Manager",
            account=account, active_account_number=account["account_number"], customer_mode=True,
            page_title="My House",
        )

    @app.route("/customer/utility-account", methods=["GET", "POST"])
    def customer_utility_account_page():
        """Utility account details: the service address, the electric company, the account number and the meter ID."""
        response, actor, account = customer_home_page(write=request.method == "POST")
        if response is not None:
            return response
        api = sys.modules[__name__]
        values = home_profile.utility_account(api, account)
        needs_choice, reason = False, None
        if request.method == "POST":
            try:
                result = home_profile.save_utility_account(api, account, request.form)
                if result["needs_choice"]:
                    needs_choice, reason = True, result["reason"]
                    values = {**values, **result["values"]}
                else:
                    record_actor_event(actor, "account.utility_details_saved", account_number=account["account_number"],
                                       target_type="account", target_id=account["account_number"],
                                       metadata={"energy_company": result["energy_company"]})
                    flash("Utility account details saved.")
                    return redirect(url_for("customer_utility_account_page", account_number=account["account_number"]))
            except ValueError as exc:
                flash(str(exc))
                values = {**values, **{name: request.form.get(name, "") for name in ("street_address", "city", "state", "zip_code", "meter_id")}}
        return render_template(
            "customer_utility_account.html", details=values, states=commission_review.STATES,
            needs_choice=needs_choice, choice_reason=reason,
            can_edit=actor["account_access"]["access_level"] == "Manager",
            account=account, active_account_number=account["account_number"], customer_mode=True,
            page_title="Utility account details",
        )

    @app.get("/customer/security")
    def customer_security_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_setup_page(customer_user, "Sign-in & security", "security")

    @app.get("/customer/automatic-updates")
    def customer_automatic_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_setup_page(customer_user, "Automatic updates", "automatic")

    @app.get("/customer/import-permission")
    def customer_permission_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_setup_page(customer_user, "Import permission", "permission")

    @app.post("/customer/alerts")
    def customer_alert_preferences():
        """Turn email alerts on or off for one electric account. Each login chooses for itself."""
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        api = sys.modules[__name__]
        account_number = (request.form.get("account_number") or "").strip()
        account = find_account(account_number) if customer_has_account_access(str(customer_user["email"]), account_number) else None
        if account is None:
            abort(404)
        back = url_for("alert_rules_page", account_number=account_number) + "#email-alerts"
        if not usage_alerts.enabled(api):
            flash("Email alerts are not available yet.")
            return redirect(back)
        change = usage_alerts.save_preferences(
            api, int(customer_user["id"]), int(account["id"]),
            {kind: request.form.get(kind) == "yes" for kind in usage_alerts.KINDS},
        )
        record_audit_event(
            "customer.alert_preferences_updated",
            actor_type="customer",
            actor_id=int(customer_user["id"]),
            account_number=account_number,
            target_type="customer_user",
            target_id=customer_user["id"],
            metadata=change["after"],
        )
        flash("Email alerts saved." if any(change["after"].values()) else "Email alerts are off for this account.")
        return redirect(back)

    @app.route("/alerts/unsubscribe", methods=["GET", "POST"])
    def usage_alert_unsubscribe():
        """The link at the bottom of an alert email. Works without signing in, for that one kind of email only."""
        api = sys.modules[__name__]
        token = (request.values.get("token") or "").strip()
        target = usage_alerts.read_unsubscribe_token(api, token)
        done = False
        if request.method == "POST" and target is not None:
            usage_alerts.unsubscribe(api, token)
            record_audit_event(
                "customer.alert_unsubscribed", actor_type="customer", actor_id=int(target["customer_user_id"]),
                target_type="customer_user", target_id=int(target["customer_user_id"]), metadata={"kind": target["kind"]},
            )
            done = True
        return render_template(
            "alert_unsubscribe.html", page_title="Email alerts", token=token, valid=target is not None, done=done,
            kind_label={"unusual_usage": "unusual overnight use", "stale_data": "missing data"}.get((target or {}).get("kind", ""), ""),
        ), (200 if target is not None else 400)

    @app.get("/customer/admin")
    def customer_admin_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_setup_page(customer_user, "Administration", "admin")

    @app.post("/customer/passkeys/start")
    def customer_passkey_enrollment_start():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        try:
            options = start_passkey_enrollment(
                "customer",
                customer_user,
                nickname=request.form.get("nickname", ""),
                origin=build_public_base_url(request.url_root),
            )
        except Exception as exc:
            return jsonify({"error": user_facing_error_message(exc)}), 400
        record_audit_event(
            "customer.passkey_enrollment_started",
            actor_type="customer",
            actor_id=int(customer_user["id"]),
            account_number=choose_customer_account_number(str(customer_user["email"])),
            target_type="customer_user",
            target_id=customer_user["id"],
        )
        return jsonify({"publicKey": options})

    @app.post("/customer/passkeys/finish")
    def customer_passkey_enrollment_finish():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        payload = request.get_json(silent=True) or {}
        try:
            credential = complete_passkey_enrollment(
                "customer",
                customer_user,
                payload if isinstance(payload, dict) else {},
                origin=build_public_base_url(request.url_root),
            )
        except Exception as exc:
            return jsonify({"error": user_facing_error_message(exc)}), 400
        updated_user = get_customer_user_by_id(int(customer_user["id"])) or customer_user
        session["customer_auth_version"] = int(updated_user.get("auth_version") or 1)
        record_audit_event(
            "customer.passkey_enrolled",
            actor_type="customer",
            actor_id=int(customer_user["id"]),
            account_number=choose_customer_account_number(str(customer_user["email"])),
            target_type="passkey_credential",
            target_id=credential["id"],
        )
        return jsonify({"saved": True, "credential": credential})

    @app.post("/customer/passkeys/<int:credential_id>/delete")
    def customer_passkey_delete(credential_id: int):
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        try:
            removed = remove_passkey_credential("customer", int(customer_user["id"]), credential_id)
        except Exception as exc:
            flash(user_facing_error_message(exc))
            return redirect(url_for("customer_security_page"))
        updated_user = get_customer_user_by_id(int(customer_user["id"])) or customer_user
        session["customer_auth_version"] = int(updated_user.get("auth_version") or 1)
        record_audit_event(
            "customer.passkey_deleted",
            actor_type="customer",
            actor_id=int(customer_user["id"]),
            account_number=choose_customer_account_number(str(customer_user["email"])),
            target_type="passkey_credential",
            target_id=removed["id"],
        )
        flash("Passkey removed.")
        return redirect(url_for("customer_security_page"))

    @app.get("/customer/data-export.zip")
    def customer_data_export():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        # The whole archive is built in memory, so one sign-in may not ask for it over and over.
        export_limit = consume_rate_limit(
            "customer_data_export", f"customer:{customer_user['id']}",
            CUSTOMER_DATA_EXPORT_LIMIT, CUSTOMER_DATA_EXPORT_WINDOW_SECONDS,
        )
        if not export_limit["allowed"]:
            flash("You have downloaded your data several times in the last few minutes. Please wait a little, then try again.")
            return redirect(url_for("customer_data_requests_page"))
        archive, account_count = build_customer_data_archive(customer_user)
        record_audit_event(
            "customer.data_exported",
            actor_type="customer",
            actor_id=int(customer_user["id"]),
            target_type="customer_data",
            target_id=customer_user["id"],
            metadata={"account_count": account_count},
        )
        filename = f"home-energy-watch-data-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
        response = app.response_class(archive, mimetype="application/zip")
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/customer/data-requests")
    def customer_data_requests_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        data_requests = list_customer_data_requests(int(customer_user["id"]))
        open_by_account = {
            int(item["account_id"]): item
            for item in data_requests
            if item["status"] in {"pending", "approved"}
        }
        customer_accounts: list[dict[str, object]] = []
        for account in customer_export_accounts(str(customer_user["email"])):
            account_copy = dict(account)
            account_copy["open_data_request"] = open_by_account.get(int(account_copy["id"]))
            customer_accounts.append(account_copy)
        return render_template(
            "customer_data_requests.html",
            customer_accounts=customer_accounts,
            data_requests=data_requests,
            customer_mode=True,
            page_title="Data & privacy",
            active_account_number=choose_customer_account_number(str(customer_user["email"]), request.args.get("account_number")) or "",
        )

    @app.post("/customer/data-requests")
    def request_account_deletion():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        account_number = request.form.get("account_number")
        if not form_checkbox_checked(request.form.get("confirm_deletion_request")):
            flash("Confirm that you want this account's stored data reviewed for deletion.")
            return redirect(url_for("customer_data_requests_page"))
        try:
            saved = create_account_deletion_request(account_number, int(customer_user["id"]))
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("customer_data_requests_page"))
        record_audit_event(
            "customer.data_deletion_requested",
            actor_type="customer",
            actor_id=int(customer_user["id"]),
            account_number=str(saved["account_number"]),
            target_type="account_data_request",
            target_id=saved["id"],
            metadata={"request_type": saved["request_type"]},
        )
        flash("Your deletion request was submitted for review.")
        return redirect(url_for("customer_data_requests_page"))

    @app.post("/customer/data-requests/<int:request_id>/cancel")
    def cancel_account_deletion(request_id: int):
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        before = get_account_data_request(request_id)
        try:
            saved = cancel_account_deletion_request(request_id, int(customer_user["id"]))
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("customer_data_requests_page"))
        record_audit_event(
            "customer.data_deletion_canceled",
            actor_type="customer",
            actor_id=int(customer_user["id"]),
            account_number=str((before or saved)["account_number"]),
            target_type="account_data_request",
            target_id=saved["id"],
        )
        flash("The deletion request was canceled.")
        return redirect(url_for("customer_data_requests_page"))

    @app.get("/customer/utility")
    def customer_utility_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_setup_page(customer_user, "Utility & Data", "readings")

    @app.get("/customer/inventory")
    def customer_inventory_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_setup_page(customer_user, "Inventory", "inventory")

    @app.get("/customer/history")
    def customer_history_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        return render_customer_section(customer_user, "history_page.html", "Upload")

    @app.get("/customer/billing")
    def customer_billing_page():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        context = build_customer_account_context(customer_user, "Billing")
        if context is None:
            return render_template(
                "billing_page.html",
                billing=load_customer_billing(int(customer_user["id"])),
                customer_mode=True,
                page_title="Billing",
            )
        return render_template("billing_page.html", **context)

    @app.get("/login")
    def login():
        if current_staff_user() is not None:
            return redirect(url_for("index"))
        if current_customer_user() is not None:
            return redirect(url_for("customer_dashboard"))
        return render_template("login.html", page_title="Sign In", next_url=request.args.get("next", ""))

    @app.get("/login/token")
    def login_token():
        # Opening the emailed link only shows a confirmation button. The token is used
        # on the POST, so mail-security scanners that prefetch links cannot spend it,
        # and a forwarded link does not silently sign someone into another account.
        next_url = request.args.get("next") or ""
        token = request.args.get("token", "")
        # Look the token up without using it, so the page can name the account. A
        # person sent someone else's link sees whose account it would open.
        first = read_first_sign_in_token(token)
        record = None if first else load_valid_customer_auth_token(token, "login")
        account_email = first["email"] if first else (str(record["customer_user"]["email"]) if record else "")
        if not first and not record:
            staff_record = load_valid_staff_auth_token(token, "login")
            account_email = str(staff_record["staff_user"]["email"]) if staff_record else ""
        if not account_email:
            flash("That sign-in link is no longer available.")
            return redirect(url_for("login"))
        return render_template(
            "login_token_confirm.html",
            page_title="Finish Signing In",
            token=token,
            account_email=account_email,
            next_url=next_url if is_safe_local_path(next_url) else "",
        )

    @app.post("/login/token")
    def login_token_post():
        token = request.form.get("token", "")
        first = read_first_sign_in_token(token)
        if first is not None:
            # The first time someone with access signs in, their record is created here.
            if first["kind"] == "commission":
                staff_user = ensure_commission_staff_user(first["email"])
                if staff_user is None:
                    flash("That sign-in link is no longer available.")
                    return redirect(url_for("login"))
                establish_staff_session(staff_user)
                mark_staff_login_succeeded(int(staff_user["id"]))
                record_audit_event(
                    "staff.login_succeeded",
                    actor_type="staff",
                    actor_id=int(staff_user["id"]),
                    target_type="staff_user",
                    target_id=staff_user["id"],
                    metadata={"method": "first_email_link"},
                )
                return redirect(url_for("index"))
            customer_user = ensure_customer_user_for_email(first["email"])
            if customer_user is None:
                flash("That sign-in link is no longer available.")
                return redirect(url_for("login"))
            with get_db_connection() as conn:
                conn.execute(
                    "UPDATE customer_users SET email_verified_at = COALESCE(email_verified_at, ?) WHERE id = ?",
                    (timestamp_now(), int(customer_user["id"])),
                )
                conn.commit()
            customer_user = get_customer_user_by_id(int(customer_user["id"])) or customer_user
            start_customer_session(customer_user)
            record_audit_event(
                "customer.login_succeeded",
                actor_type="customer",
                actor_id=int(customer_user["id"]),
                account_number=choose_customer_account_number(str(customer_user["email"])),
                target_type="customer_user",
                target_id=customer_user["id"],
                metadata={"method": "first_email_link"},
            )
            return redirect(url_for("customer_dashboard"))
        try:
            customer_user = consume_customer_login_token(token)
        except ValueError:
            try:
                staff_user = consume_staff_login_token(token)
            except ValueError:
                flash("That sign-in link is no longer available.")
                return redirect(url_for("login"))
            if staff_user.get("mfa_enabled"):
                establish_pending_staff_mfa_session(staff_user, next_destination())
                record_audit_event(
                    "staff.email_token_verified",
                    actor_type="staff",
                    actor_id=int(staff_user["id"]),
                    target_type="staff_user",
                    target_id=staff_user["id"],
                    metadata={"method": "email_token"},
                )
                return redirect(url_for("staff_mfa_challenge"))
            establish_staff_session(staff_user)
            mark_staff_login_succeeded(int(staff_user["id"]))
            record_audit_event(
                "staff.login_succeeded",
                actor_type="staff",
                actor_id=int(staff_user["id"]),
                target_type="staff_user",
                target_id=staff_user["id"],
                metadata={"method": "email_token"},
            )
            return redirect(url_for("index"))
        start_customer_session(customer_user)
        record_audit_event(
            "customer.login_succeeded",
            actor_type="customer",
            actor_id=int(customer_user["id"]),
            account_number=choose_customer_account_number(str(customer_user["email"])),
            target_type="customer_user",
            target_id=customer_user["id"],
            metadata={"method": "email_token"},
        )
        return redirect(url_for("customer_dashboard"))

    @app.get("/forgot-password")
    def forgot_password():
        return render_template(
            "customer_forgot_password.html",
            page_title="Reset Your Password",
            request_sent=False,
        )

    @app.post("/forgot-password")
    def forgot_password_post():
        email = request.form.get("email", "")
        identity_hash = auth_request_identity("password_reset", email)
        limit_status = auth_rate_limit_status("password_reset", identity_hash)
        if limit_status["blocked"] or account_limit_blocked("password_reset", email, 10, 3600):
            return (
                render_template(
                    "customer_forgot_password.html",
                    page_title="Reset Your Password",
                    request_sent=True,
                    rate_limited=True,
                ),
                429,
            )

        record_auth_failure("password_reset", identity_hash)
        customer_user = get_customer_user_by_email(email)
        staff_user = None if customer_user is not None else get_staff_user_by_email(email)
        user_kind = None
        user = None
        if customer_user is not None and customer_user.get("is_active"):
            user_kind = "customer"
            user = customer_user
        elif staff_user is not None and staff_user.get("is_active") and not staff_user.get("invite_pending"):
            user_kind = "staff"
            user = staff_user

        delivered = False
        delivery_error = None
        if user is not None and user_kind is not None:
            try:
                if user_kind == "customer":
                    send_customer_password_reset_email(user, build_public_base_url(request.url_root))
                else:
                    send_staff_password_reset_email(user, build_public_base_url(request.url_root))
                delivered = True
            except Exception as exc:
                delivery_error = type(exc).__name__

        if user is not None:  # Nothing is recorded for an email that has no sign-in.
            record_audit_event(
                "password_reset_requested",
                actor_type=user_kind,
                actor_id=int(user["id"]),
                target_type=f"{user_kind}_user",
                target_id=user["id"],
                metadata={
                    "delivery_attempted": delivered,
                    "delivery_error": delivery_error,
                    "user_kind": user_kind,
                },
            )
        return render_template(
            "customer_forgot_password.html",
            page_title="Reset Your Password",
            request_sent=True,
            rate_limited=False,
        )

    @app.get("/staff/forgot-password")
    def staff_forgot_password():
        if staff_bootstrap_needed():
            return redirect(url_for("first_run"))
        return render_template(
            "staff_forgot_password.html",
            page_title="Reset Commission Password",
            request_sent=False,
        )

    @app.post("/staff/forgot-password")
    def staff_forgot_password_post():
        if staff_bootstrap_needed():
            return redirect(url_for("first_run"))
        email = request.form.get("email", "")
        identity_hash = auth_request_identity("staff_password_reset", email)
        limit_status = auth_rate_limit_status("staff_password_reset", identity_hash)
        if limit_status["blocked"] or account_limit_blocked("staff_password_reset", email, 10, 3600):
            return (
                render_template(
                    "staff_forgot_password.html",
                    page_title="Reset Commission Password",
                    request_sent=True,
                    rate_limited=True,
                ),
                429,
            )
        record_auth_failure("staff_password_reset", identity_hash)
        staff_user = get_staff_user_by_email(email)
        delivered = False
        if staff_user is not None and staff_user.get("is_active") and not staff_user.get("invite_pending"):
            try:
                send_staff_password_reset_email(staff_user, build_public_base_url(request.url_root))
                delivered = True
            except Exception:
                delivered = False
        record_audit_event(
            "staff.password_reset_requested",
            actor_type="staff" if staff_user is not None else "anonymous",
            actor_id=None if staff_user is None else int(staff_user["id"]),
            target_type="staff_user" if staff_user is not None else None,
            target_id=None if staff_user is None else staff_user["id"],
            metadata={"delivery_attempted": delivered},
        )
        return render_template(
            "staff_forgot_password.html",
            page_title="Reset Commission Password",
            request_sent=True,
            rate_limited=False,
        )

    @app.get("/staff/reset-password")
    def staff_reset_password():
        token = request.args.get("token", "")
        token_record = load_valid_staff_auth_token(token, "password_reset")
        return render_template(
            "staff_reset_password.html",
            page_title="Choose a Commission Password",
            token=token,
            token_valid=token_record is not None,
        )

    @app.post("/staff/reset-password")
    def staff_reset_password_post():
        token = request.form.get("token", "")
        try:
            if request.form.get("password") != request.form.get("password_confirm"):
                raise ValueError("Enter the same new password twice.")
            staff_user = reset_staff_password(
                token,
                request.form.get("password"),
            )
        except ValueError as exc:
            flash(str(exc))
            token_record = load_valid_staff_auth_token(token, "password_reset")
            return render_template(
                "staff_reset_password.html",
                page_title="Choose a Commission Password",
                token=token,
                token_valid=token_record is not None,
            ), 400
        session.clear()
        record_audit_event(
            "staff.password_reset_completed",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="staff_user",
            target_id=staff_user["id"],
        )
        flash("Your password has been changed. Sign in with the new password.")
        return redirect(url_for("login"))

    @app.post("/login")
    def login_post():
        email = request.form.get("email", "")
        identity_hash = auth_request_identity("sign_in", email)
        limit_status = auth_rate_limit_status("sign_in", identity_hash)
        if limit_status["blocked"]:
            return render_template("login_link_notice.html", page_title="Check Your Email"), 429
        # One link per address every ten minutes, wherever the request comes from. Every address
        # is counted the same way, connected to an account or not, so the answer does not say
        # which it is. Asking again too soon is answered here and counts toward nothing else:
        # nobody can lock an address out for longer by asking over and over.
        address = str(email or "").strip().lower()
        if address:
            link_limit = consume_rate_limit("sign_in_link", address, 1, SIGN_IN_LINK_SECONDS)
            if not link_limit["allowed"]:
                return render_template(
                    "login_link_notice.html",
                    page_title="Check Your Email",
                    wait_minutes=max(1, (int(link_limit["retry_after"]) + 59) // 60),
                ), 429
        if account_limit_blocked("sign_in", email, 20, 3600):
            return render_template("login_link_notice.html", page_title="Check Your Email"), 429
        record_auth_failure("sign_in", identity_hash)
        # The sign-in form never creates anything. Unknown emails get the same
        # notice and no message; people with access but no sign-in record yet get
        # a signed link, and their record is created only when they use it.
        # Staff identities win: a customer must never be able to turn a staff
        # member's sign-in into a customer session by listing their email.
        staff_user = get_staff_user_by_email(email)
        customer_user = None if staff_user is not None else get_customer_user_by_email(email)
        base_url = build_public_base_url(request.url_root)
        delivered = False
        try:
            if customer_user is not None and customer_user.get("is_active"):
                send_customer_login_link_email(customer_user, base_url)
                delivered = True
            elif staff_user is not None and staff_user.get("is_active"):
                send_staff_login_link_email(staff_user, base_url)
                delivered = True
            elif staff_user is None and customer_user is None:
                if get_commission_for_email(email) is not None:
                    send_first_sign_in_email(email, "commission", base_url)
                elif email_has_account_access(email):
                    send_first_sign_in_email(email, "customer", base_url)
        except Exception:
            delivered = False
            # A link that never left does not use up the ten minutes.
            if address:
                release_rate_limit("sign_in_link", address)
        if customer_user is not None or staff_user is not None:
            record_audit_event(
                "auth.login_link_requested",
                actor_type="customer" if customer_user is not None else "staff",
                actor_id=int((customer_user or staff_user)["id"]),
                metadata={"delivery_attempted": delivered},
            )
        return render_template("login_link_notice.html", page_title="Check Your Email")

    @app.post("/login/passkey/start")
    def sign_in_passkey_start():
        email = request.form.get("email", "")
        # Counted before the email is looked at, and the same for every email, so the
        # limit says nothing about which addresses have an account.
        by_address = consume_rate_limit(
            "passkey_start_address", request.remote_addr or "unknown",
            PASSKEY_START_LIMIT_PER_ADDRESS, PASSKEY_START_WINDOW_SECONDS,
        )
        by_email = consume_rate_limit(
            "passkey_start_email", email.strip().lower() or "blank",
            PASSKEY_START_LIMIT_PER_EMAIL, PASSKEY_START_WINDOW_SECONDS,
        )
        if not (by_address["allowed"] and by_email["allowed"]):
            emit_application_log("auth.passkey_start_limited")
            retry_after = max(int(by_address["retry_after"]), int(by_email["retry_after"]), 1)
            response = jsonify({"error": auth_limit_message(retry_after)})
            response.headers["Retry-After"] = str(retry_after)
            return response, 429
        resolved = resolve_passkey_login(email)
        if resolved is None:
            # Answer exactly like a real challenge so this endpoint cannot be used to
            # learn which emails have accounts. The decoy can never be completed.
            return jsonify({"publicKey": start_decoy_passkey_login(email, build_public_base_url(request.url_root))})
        kind, user = resolved
        try:
            options = start_passkey_login(
                kind,
                user,
                next_url=request.form.get("next", ""),
                origin=build_public_base_url(request.url_root),
            )
        except Exception as exc:
            log_handled_exception("passkey.login_start_failed", exc)
            return jsonify({"publicKey": start_decoy_passkey_login(email, build_public_base_url(request.url_root))})
        record_audit_event(
            f"{kind}.passkey_challenge_started",
            actor_type="anonymous",
            target_type=f"{kind}_user",
            target_id=user["id"],
        )
        return jsonify({"publicKey": options})

    @app.post("/login/passkey/finish")
    def sign_in_passkey_finish():
        payload = request.get_json(silent=True) or {}
        try:
            kind, signed_in_user, _, next_url = complete_sign_in_passkey(
                payload if isinstance(payload, dict) else {},
                origin=build_public_base_url(request.url_root),
            )
        except Exception as exc:
            return jsonify({"error": user_facing_error_message(exc)}), 400
        if kind == "customer":
            start_customer_session(signed_in_user)
            record_audit_event(
                "customer.login_succeeded",
                actor_type="customer",
                actor_id=int(signed_in_user["id"]),
                account_number=choose_customer_account_number(str(signed_in_user["email"])),
                target_type="customer_user",
                target_id=signed_in_user["id"],
                metadata={"mfa": "passkey", "entrypoint": "unified"},
            )
            safe_next = next_url if is_safe_local_path(next_url) else url_for("customer_dashboard")
            return jsonify({"redirect": safe_next})

        staff_user = signed_in_user
        establish_staff_session(staff_user)
        mark_staff_login_succeeded(int(staff_user["id"]))
        record_audit_event(
            "staff.login_succeeded",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="staff_user",
            target_id=staff_user["id"],
            metadata={"mfa": "passkey", "entrypoint": "unified"},
        )
        safe_next = next_url if is_safe_local_path(next_url) else url_for("index")
        return jsonify({"redirect": safe_next})

    @app.get("/staff/mfa/challenge")
    def staff_mfa_challenge():
        staff_user = pending_staff_mfa_user()
        if staff_user is None:
            flash("Sign in again to continue.")
            return redirect(url_for("login"))
        return render_template(
            "staff_mfa_challenge.html",
            page_title="Verify Commission Sign In",
            staff_email=mask_email_address(str(staff_user["email"])),
        )

    @app.post("/staff/mfa/challenge")
    def staff_mfa_challenge_post():
        staff_user = pending_staff_mfa_user()
        if staff_user is None:
            flash("Sign in again to continue.")
            return redirect(url_for("login"))
        identity_hash = auth_request_identity("staff_mfa", str(staff_user["email"]))
        limit_status = auth_rate_limit_status("staff_mfa", identity_hash)
        if limit_status["blocked"] or account_limit_blocked("staff_mfa", str(staff_user["email"]), 10, 900):
            flash(auth_limit_message(int(limit_status["retry_after"])))
            return (
                render_template(
                    "staff_mfa_challenge.html",
                    page_title="Verify Commission Sign In",
                    staff_email=mask_email_address(str(staff_user["email"])),
                ),
                429,
            )
        method = verify_staff_mfa_code(int(staff_user["id"]), request.form.get("code"))
        if method is None:
            failed_status = record_auth_failure("staff_mfa", identity_hash)
            record_audit_event(
                "staff.mfa_failed",
                actor_type="staff",
                actor_id=int(staff_user["id"]),
                target_type="staff_user",
                target_id=staff_user["id"],
                metadata={"rate_limited": bool(failed_status["blocked"])},
            )
            flash("That authenticator or recovery code did not work.")
            status_code = 429 if failed_status["blocked"] else 400
            if failed_status["blocked"]:
                flash(auth_limit_message(int(failed_status["retry_after"])))
            return (
                render_template(
                    "staff_mfa_challenge.html",
                    page_title="Verify Commission Sign In",
                    staff_email=mask_email_address(str(staff_user["email"])),
                ),
                status_code,
            )
        clear_auth_failures("staff_mfa", identity_hash)
        destination = str(session.get("pending_staff_next") or url_for("index"))
        establish_staff_session(staff_user)
        mark_staff_login_succeeded(int(staff_user["id"]))
        record_audit_event(
            "staff.login_succeeded",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="staff_user",
            target_id=staff_user["id"],
            metadata={"mfa": method},
        )
        return redirect(destination)

    @app.get("/staff/security")
    def staff_security():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_template(
            "staff_security.html",
            page_title="Sign-in Security",
            enrollment=load_staff_mfa_enrollment(int(staff_user["id"])),
            recovery_code_count=count_staff_mfa_recovery_codes(int(staff_user["id"])),
            mfa_required=staff_mfa_required(),
            passkeys=[row for row in list_passkey_credentials("staff", int(staff_user["id"])) if row["active"]],
        )

    @app.post("/staff/security/mfa/start")
    def staff_mfa_start():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        try:
            begin_staff_mfa_enrollment(int(staff_user["id"]))
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("staff_security"))
        record_audit_event(
            "staff.mfa_enrollment_started",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="staff_user",
            target_id=staff_user["id"],
        )
        return redirect(url_for("staff_security"))

    @app.post("/staff/security/mfa/confirm")
    def staff_mfa_confirm():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        try:
            result = confirm_staff_mfa_enrollment(
                int(staff_user["id"]),
                request.form.get("code"),
            )
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("staff_security"))
        updated_user = result["staff_user"]
        session["staff_auth_version"] = int(updated_user.get("auth_version") or 1)
        record_audit_event(
            "staff.mfa_enabled",
            actor_type="staff",
            actor_id=int(updated_user["id"]),
            target_type="staff_user",
            target_id=updated_user["id"],
        )
        return render_template(
            "staff_mfa_recovery_codes.html",
            page_title="Recovery Codes",
            recovery_codes=result["recovery_codes"],
        )

    @app.post("/staff/security/mfa/cancel")
    def staff_mfa_cancel():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        cancel_staff_mfa_enrollment(int(staff_user["id"]))
        record_audit_event(
            "staff.mfa_enrollment_cancelled",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="staff_user",
            target_id=staff_user["id"],
        )
        flash("Authenticator setup was cancelled.")
        return redirect(url_for("staff_security"))

    @app.post("/staff/security/mfa/recovery-codes")
    def staff_mfa_recovery_codes():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        if staff_confirmation_blocked(staff_user):
            flash(STAFF_CONFIRMATION_BLOCKED_MESSAGE)
            return redirect(url_for("staff_security"))
        try:
            result = regenerate_staff_mfa_recovery_codes(
                int(staff_user["id"]),
                request.form.get("code"),
            )
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("staff_security"))
        updated_user = result["staff_user"]
        session["staff_auth_version"] = int(updated_user.get("auth_version") or 1)
        record_audit_event(
            "staff.mfa_recovery_codes_replaced",
            actor_type="staff",
            actor_id=int(updated_user["id"]),
            target_type="staff_user",
            target_id=updated_user["id"],
        )
        return render_template(
            "staff_mfa_recovery_codes.html",
            page_title="Recovery Codes",
            recovery_codes=result["recovery_codes"],
            replaced=True,
        )

    @app.post("/staff/security/mfa/disable")
    def staff_mfa_disable():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        if staff_mfa_required():
            flash("Authenticator protection is required for commission access.")
            return redirect(url_for("staff_security"))
        if staff_confirmation_blocked(staff_user):
            flash(STAFF_CONFIRMATION_BLOCKED_MESSAGE)
            return redirect(url_for("staff_security"))
        try:
            updated_user = disable_staff_mfa(
                int(staff_user["id"]),
                request.form.get("password"),
                request.form.get("code"),
            )
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("staff_security"))
        session["staff_auth_version"] = int(updated_user.get("auth_version") or 1)
        record_audit_event(
            "staff.mfa_disabled",
            actor_type="staff",
            actor_id=int(updated_user["id"]),
            target_type="staff_user",
            target_id=updated_user["id"],
        )
        flash("Authenticator protection was turned off.")
        return redirect(url_for("staff_security"))

    @app.post("/staff/security/passkeys/start")
    def staff_passkey_enrollment_start():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        if staff_user.get("mfa_enabled"):
            if account_limit_blocked("staff_passkey_code", str(staff_user["email"]), 5, 900):
                return jsonify({"error": "Too many code attempts. Try again in 15 minutes."}), 429
            if verify_staff_mfa_code(int(staff_user["id"]), request.form.get("code")) is None:
                return jsonify({"error": "Enter a current authenticator code to add a passkey."}), 400
        try:
            options = start_passkey_enrollment(
                "staff",
                staff_user,
                nickname=request.form.get("nickname", ""),
                origin=build_public_base_url(request.url_root),
            )
        except Exception as exc:
            return jsonify({"error": user_facing_error_message(exc)}), 400
        record_audit_event(
            "staff.passkey_enrollment_started",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="staff_user",
            target_id=staff_user["id"],
        )
        return jsonify({"publicKey": options})

    @app.post("/staff/security/passkeys/finish")
    def staff_passkey_enrollment_finish():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        payload = request.get_json(silent=True) or {}
        try:
            credential = complete_passkey_enrollment(
                "staff",
                staff_user,
                payload if isinstance(payload, dict) else {},
                origin=build_public_base_url(request.url_root),
            )
        except Exception as exc:
            return jsonify({"error": user_facing_error_message(exc)}), 400
        updated_user = get_staff_user_by_id(int(staff_user["id"])) or staff_user
        session["staff_auth_version"] = int(updated_user.get("auth_version") or 1)
        record_audit_event(
            "staff.passkey_enrolled",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="passkey_credential",
            target_id=credential["id"],
        )
        return jsonify({"saved": True, "credential": credential})

    @app.post("/staff/security/passkeys/<int:credential_id>/delete")
    def staff_passkey_delete(credential_id: int):
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        try:
            removed = remove_passkey_credential("staff", int(staff_user["id"]), credential_id)
        except Exception as exc:
            flash(user_facing_error_message(exc))
            return redirect(url_for("staff_security"))
        updated_user = get_staff_user_by_id(int(staff_user["id"])) or staff_user
        session["staff_auth_version"] = int(updated_user.get("auth_version") or 1)
        record_audit_event(
            "staff.passkey_deleted",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="passkey_credential",
            target_id=removed["id"],
        )
        flash("Passkey removed.")
        return redirect(url_for("staff_security"))

    @app.post("/staff/commission-preview")
    def start_commission_preview():
        staff_user = require_commissioner()
        if not isinstance(staff_user, dict):
            return staff_user
        try:
            commission_id = clean_number(request.form.get("commission_id"), "commission", minimum=1, integer=True)
        except ValueError:
            commission_id = 0
        commission = get_commission_organization(commission_id)
        if commission is None:
            flash("Choose a commission to preview.")
            return redirect(url_for("admin_commission_preview_page"))
        session[COMMISSION_PREVIEW_SESSION_KEY] = {
            "staff_user_id": int(staff_user["id"]),
            "commission_id": int(commission["id"]),
        }
        record_audit_event(
            "staff.commission_preview_started",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="commission_organization",
            target_id=commission["id"],
            metadata={"commission": str(commission["name"])},
        )
        flash(f"You are now seeing Home Energy Watch the way {commission['name']} sees it. Everything is read-only.")
        return redirect(url_for("index"))

    @app.post("/staff/commission-preview/stop")
    def stop_commission_preview():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        preview = session.pop(COMMISSION_PREVIEW_SESSION_KEY, None)
        if preview:
            record_audit_event(
                "staff.commission_preview_ended",
                actor_type="staff",
                actor_id=int(staff_user["id"]),
                target_type="commission_organization",
                target_id=preview.get("commission_id") if isinstance(preview, dict) else None,
            )
            flash("Commission preview ended.")
        return redirect(url_for("staff_page"))

    @app.post("/logout")
    def logout():
        customer_user = current_customer_user()
        staff_user = current_staff_user()
        had_customer = customer_user is not None and staff_user is None
        if customer_user is not None:
            record_audit_event(
                "customer.logout",
                actor_type="customer",
                actor_id=int(customer_user["id"]),
                account_number=choose_customer_account_number(str(customer_user["email"])),
                target_type="customer_user",
                target_id=customer_user["id"],
            )
        elif staff_user is not None:
            record_audit_event(
                "staff.logout",
                actor_type="staff",
                actor_id=int(staff_user["id"]),
                target_type="staff_user",
                target_id=staff_user["id"],
            )
        session.clear()
        return redirect(url_for("login"))

    @app.get("/staff/setup/<token>")
    def accept_staff_invite_route(token: str):
        invited_user = load_invited_staff_user(token)
        if invited_user is None:
            flash("That setup link is no longer available.")
            return redirect(url_for("login"))
        return render_template(
            "staff_setup.html",
            page_title="Finish Sign In",
            invited_user=invited_user,
            invite_token=token,
        )

    @app.post("/staff/setup/<token>")
    def accept_staff_invite_post(token: str):
        try:
            staff_user = accept_staff_invite(
                token,
                request.form.get("password", ""),
                full_name=request.form.get("full_name"),
            )
        except Exception as exc:
            flash(user_facing_error_message(exc))
            return redirect(url_for("accept_staff_invite_route", token=token))

        session.clear()
        session.permanent = True
        session["staff_user_id"] = int(staff_user["id"])
        session["staff_auth_version"] = int(staff_user.get("auth_version") or 1)
        session["authenticated_at"] = int(time.time())
        record_audit_event(
            "staff.invite_accepted",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="staff_user",
            target_id=staff_user["id"],
        )
        return redirect(url_for("index"))

    @app.post("/staff/invite")
    def invite_staff():
        staff_user = require_commissioner()
        if not isinstance(staff_user, dict):
            return staff_user
        try:
            invite = invite_staff_user(
                request.form.get("email", ""),
                request.form.get("full_name", ""),
                request.form.get("role", "Analyst"),
                invited_by_id=int(staff_user["id"]),
            )
        except Exception as exc:
            flash(user_facing_error_message(exc))
            return redirect(url_for("index"))

        delivery = "manual"
        if email_delivery_backend() == "disabled":
            session["latest_invite_token"] = invite["token"]
        else:
            try:
                send_staff_invitation_email(invite, build_public_base_url(request.url_root))
                delivery = "email"
            except Exception:
                delivery = "failed"
        record_audit_event(
            "staff.invited",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="staff_user",
            target_id=invite["email"],
            metadata={"role": str(invite["role"]), "delivery": delivery},
        )
        if delivery == "email":
            flash(f"An invitation was sent to {invite['email']}.")
        elif delivery == "failed":
            flash("The invitation was saved, but the email could not be sent. Try inviting that address again.")
        else:
            flash(f"{invite['full_name']} is ready for setup.")
        return_to = (request.form.get("return_to") or "").strip()
        if is_safe_local_path(return_to):
            return redirect(return_to)
        return redirect(url_for("staff_page"))

    @app.post("/staff/<int:staff_user_id>/access")
    def update_staff_access(staff_user_id: int):
        staff_user = require_commissioner()
        if not isinstance(staff_user, dict):
            return staff_user
        try:
            change = update_staff_user_access(
                staff_user_id,
                role=request.form.get("role", ""),
                is_active=request.form.get("status") == "active",
                acting_staff_user_id=int(staff_user["id"]),
            )
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("staff_page"))
        before = change["before"]
        after = change["after"]
        record_audit_event(
            "staff.access_updated",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="staff_user",
            target_id=staff_user_id,
            metadata={
                "previous_role": before["role"],
                "role": after["role"],
                "previous_status": "active" if before["is_active"] else "inactive",
                "status": "active" if after["is_active"] else "inactive",
            },
        )
        flash(f"Access for {after['full_name']} was updated.")
        return redirect(url_for("staff_page"))

    @app.get("/staff/<int:staff_user_id>/mfa/reset")
    def staff_mfa_reset(staff_user_id: int):
        staff_user = require_commissioner()
        if not isinstance(staff_user, dict):
            return staff_user
        if int(staff_user_id) == int(staff_user["id"]):
            flash("Another commissioner must reset your authenticator.")
            return redirect(url_for("staff_page"))
        target_user = get_staff_user_by_id(staff_user_id)
        if target_user is None:
            flash("That staff member is no longer available.")
            return redirect(url_for("staff_page"))
        if not target_user.get("mfa_enabled"):
            flash("Authenticator protection is already off for that staff member.")
            return redirect(url_for("staff_page"))
        return render_template(
            "staff_mfa_reset.html",
            page_title="Reset Authenticator",
            target_user=target_user,
        )

    @app.post("/staff/<int:staff_user_id>/mfa/reset")
    def staff_mfa_reset_post(staff_user_id: int):
        staff_user = require_commissioner()
        if not isinstance(staff_user, dict):
            return staff_user
        try:
            change = reset_staff_mfa_by_commissioner(
                staff_user_id,
                acting_staff_user_id=int(staff_user["id"]),
            )
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("staff_page"))
        target_user = change["after"]
        record_audit_event(
            "staff.mfa_reset_by_commissioner",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="staff_user",
            target_id=staff_user_id,
            metadata={"target_role": str(target_user["role"])},
        )
        flash(f"Authenticator protection for {target_user['full_name']} was reset. They must set it up again.")
        return redirect(url_for("staff_page"))

    @app.get("/")
    def index():
        if is_marketing_host(current_request_host()):
            return render_template(
                "marketing_home.html",
                **build_marketing_page_context(
                    page_title="Home Energy Watch",
                    page_description="Read your utility export with a cleaner eye, compare suspicious overnight load, and keep one record for homeowners and commissions.",
                    active_page="home",
                ),
            )
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_staff_review(staff_user, "overview", "Commission Review")

    @app.get("/alerts")
    def alerts_page():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_staff_review(staff_user, "spikes", "Spike intervals")

    @app.get("/home-setup")
    def home_setup_page():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_staff_review(staff_user, "setup", "What's in the house")

    @app.get("/hourly")
    def hourly_page():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_staff_review(staff_user, "hourly", "Hourly pattern")

    @app.get("/days")
    def days_page():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_staff_review(staff_user, "days", "Daily report")

    @app.get("/ask")
    def ask_page():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        if not household_guide_enabled():
            return redirect(url_for("index", account_number=request.args.get("account_number")))
        return render_staff_review(staff_user, "ask", "Household Guide")

    @app.get("/compare")
    def compare_page():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_template("compare_page.html", **build_staff_account_context("Compare periods"))

    @app.get("/notes")
    def notes_page():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_template("notes_page.html", **build_staff_account_context("Notes"))

    @app.get("/get-history")
    def get_history_page():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_template("get_history_page.html", **build_staff_account_context("Get the history"))

    def render_staff_review(staff_user: dict[str, object], view: str, page_title: str):
        ensure_data_dirs()
        account_number = request.values.get("account_number")
        account_search = request.args.get("account_search")
        account_page_number = parse_positive_int(request.args.get("account_page"), default=1)
        commission_read_only = bool(get_staff_commission_access(int(staff_user["id"])))
        if commission_read_only:
            commission_accounts = list_commission_accounts(int(staff_user["id"]))
            allowed_numbers = {str(item["account_number"]) for item in commission_accounts}
            if not commission_accounts:
                return render_template("customer_empty.html", page_title="Commission records", commission_wait=commission_wait_state(staff_user), active_account_number="")
            if account_number not in allowed_numbers:
                account_number = str(commission_accounts[0]["account_number"])
            g.commission_review_account = account_number
        scaffold = build_account_scaffold(account_number, account_search, account_page_number)
        if commission_read_only:
            scaffold["accounts"] = commission_accounts
        # The rules saved for the home being shown, not one standard set for every home.
        defaults = alert_rules.for_account(sys.modules[__name__], scaffold["account"]["account_number"])
        latest_analysis = None
        try:
            _, latest_analysis = build_account_view(scaffold["account"]["account_number"], defaults)
        except Exception:
            latest_analysis = None

        return render_template(
            "index.html",
            defaults=defaults,
            analysis=latest_analysis,
            account=scaffold["account"],
            accounts=scaffold["accounts"],
            account_page=scaffold["account_page"],
            household_profile=scaffold["household_profile"],
            load_items=scaffold["load_items"],
            load_summary=scaffold["load_summary"],
            account_access=scaffold["account_access"],
            utility_connections=scaffold["utility_connections"],
            data_authorizations=scaffold["data_authorizations"],
            has_active_data_authorization=scaffold["has_active_data_authorization"],
            staff_team=visible_staff_team(staff_user),
            latest_invite_url=None if is_commission_staff(staff_user) else consume_latest_invite_url(),
            active_account_number=scaffold["account"]["account_number"],
            page_title=page_title,
            commission_read_only=commission_read_only,
            analysis_view=view,
        )

    @app.post("/accounts/manage")
    def manage_accounts():
        staff_user = require_commissioner()
        if not isinstance(staff_user, dict):
            return staff_user
        return_to = request.form.get("return_to") or ""
        if not is_safe_local_path(return_to):
            return_to = url_for("account_page")
        action = (request.form.get("action") or "").strip()
        numbers = list(dict.fromkeys(n.strip() for n in request.form.getlist("account_numbers") if n.strip()))
        try:
            if not numbers:
                raise ValueError("Choose at least one account first.")
            if action in {"disable", "enable"}:
                if staff_user["role"] != "Owner":
                    raise PermissionError("Only the owner can disable or enable accounts.")
                for number in numbers:
                    set_account_disabled(number, action == "disable")
                    record_audit_event(
                        f"account.{action}d",
                        actor_type="staff",
                        actor_id=int(staff_user["id"]),
                        account_number=number,
                        target_type="account",
                        target_id=number,
                    )
                flash(f"{'Disabled' if action == 'disable' else 'Enabled'} {len(numbers)} account{'' if len(numbers) == 1 else 's'}.")
            elif action == "delete":
                if (request.form.get("confirm_delete") or "").strip().upper() != "DELETE":
                    raise ValueError("Type DELETE in the box to confirm. Nothing was deleted.")
                summary = account_cleanup.purge_accounts(sys.modules[__name__], numbers, confirm=True)
                record_audit_event(
                    "account.deleted",
                    actor_type="staff",
                    actor_id=int(staff_user["id"]),
                    target_type="account",
                    metadata={"accounts": len(summary["accounts"]), "customers": len(summary["customers_removed"])},
                )
                flash(
                    f"Deleted {len(summary['accounts'])} account{'' if len(summary['accounts']) == 1 else 's'}"
                    f" and {len(summary['customers_removed'])} sign-in{'' if len(summary['customers_removed']) == 1 else 's'}."
                )
                if any(f"account_number={n}" in return_to for n in numbers):
                    return_to = url_for("account_page")
            else:
                raise ValueError("Choose Disable, Enable or Delete.")
        except Exception as exc:
            flash(user_facing_error_message(exc))
        return redirect(return_to)

    @app.get("/account")
    def account_page():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_template("setup_section.html", **build_staff_account_context("Customer", "account"))

    @app.get("/people")
    def people_page():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_template("setup_section.html", **build_staff_account_context("People", "people"))

    @app.get("/utility")
    def utility_page():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_template("setup_section.html", **build_staff_account_context("Utility", "utility"))

    @app.get("/inventory")
    def inventory_page():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_template("setup_section.html", **build_staff_account_context("Inventory", "inventory"))

    @app.get("/history")
    def history_page():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_template("history_page.html", **build_staff_account_context("Upload"))

    def note_actor(number, *, write=False):
        actor = require_account_actor(number)
        if not isinstance(actor, dict):
            return actor
        if write and not customer_notes.can_write(actor):
            abort(403, description="You cannot change notes for this account.")
        return actor

    def note_context(actor, title):
        if actor["kind"] == "customer":
            context = build_customer_account_context(actor["user"], title)
        else:
            context = build_staff_account_context(title)
        if context is None:
            abort(404)
        context["page_title"] = title
        context["notes_url"] = url_for("customer_notes_page" if actor["kind"] == "customer" else "notes_page",
                                       account_number=context["account"]["account_number"])
        return context

    @app.get("/notes/new")
    @app.get("/customer/notes/new")
    def customer_new_note_page():
        number = request.args.get("account_number")
        actor = note_actor(number, write=True)
        if not isinstance(actor, dict):
            return actor
        return render_template("note_form.html", **note_context(actor, "Add a note"), note={},
                               save_url=url_for("create_account_note"))

    # A named alias keeps the review desk's links separate from the customer's navigation.
    app.add_url_rule("/notes/new", "new_note_page", customer_new_note_page)

    @app.get("/notes/<int:note_id>")
    @app.get("/customer/notes/<int:note_id>")
    def customer_note_page(note_id):
        number = request.args.get("account_number")
        actor = note_actor(number)
        if not isinstance(actor, dict):
            return actor
        try:
            note = customer_notes.get(sys.modules[__name__], number, note_id)
        except LookupError:
            abort(404)
        can_edit = customer_notes.can_write(actor) and customer_notes.owns(note, actor)
        editing = request.args.get("edit") == "1"
        if editing and not can_edit:
            abort(403)
        context = note_context(actor, "Edit note" if editing else "Note")
        return render_template("note_form.html" if editing else "note_detail.html", **context, note=note,
                               can_edit=can_edit, edit_url=url_for("customer_note_page", account_number=number, note_id=note_id, edit=1),
                               save_url=url_for("update_account_note", note_id=note_id))

    app.add_url_rule("/notes/<int:note_id>", "note_page", customer_note_page)

    def save_note_response(note_id=None):
        number = request.form.get("account_number")
        actor = note_actor(number, write=True)
        if not isinstance(actor, dict):
            return actor
        try:
            if note_id is None and actor["kind"] == "customer":
                note = add_customer_account_note(number, actor["user"], request.form.get("note_date"),
                                                 request.form.get("body"), request.form.get("note_end_date"))
            else:
                note = customer_notes.save(sys.modules[__name__], number, actor,
                                           request.form.get("note_date"), request.form.get("note_end_date"),
                                           request.form.get("body"), note_id)
        except PermissionError:
            abort(403)
        except LookupError:
            abort(404)
        except ValueError as exc:
            # Keep the complete draft and dates visible if validation fails.
            context = note_context(actor, "Edit note" if note_id else "Add a note")
            return render_template("note_form.html", **context, note=dict(request.form), note_error=str(exc),
                                   save_url=url_for("update_account_note", note_id=note_id) if note_id else url_for("create_account_note")), 400
        except Exception as exc:
            message = user_facing_error_message(exc, "account.note_save_failed")
            context = note_context(actor, "Edit note" if note_id else "Add a note")
            return render_template("note_form.html", **context, note=dict(request.form), note_error=message,
                                   save_url=url_for("update_account_note", note_id=note_id) if note_id else url_for("create_account_note")), 500
        record_actor_event(actor, "account.note_updated" if note_id else "account.note_created",
                           account_number=number, target_type="account_note", target_id=note["id"],
                           metadata={"note_date": note["note_date"], "note_end_date": note["note_end_date"]})
        flash("Note saved.")
        if request.form.get("return_to"):
            return redirect_back_or_account(number)
        return redirect(url_for("customer_note_page" if actor["kind"] == "customer" else "note_page",
                                account_number=number, note_id=note["id"]))

    @app.post("/account/notes")
    def create_account_note():
        return save_note_response()

    @app.post("/account/notes/<int:note_id>/edit")
    def update_account_note(note_id):
        return save_note_response(note_id)

    @app.post("/account/notes/<int:note_id>/delete")
    def delete_account_note(note_id):
        number = request.form.get("account_number")
        actor = note_actor(number, write=True)
        if not isinstance(actor, dict):
            return actor
        try:
            note = customer_notes.delete(sys.modules[__name__], number, actor, note_id)
        except PermissionError as exc:
            flash(str(exc))
            return redirect_back_or_account(number)
        except LookupError:
            abort(404)
        record_actor_event(actor, "account.note_deleted", account_number=number,
                           target_type="account_note", target_id=note_id,
                           metadata={"note_date": note["note_date"], "note_end_date": note["note_end_date"]})
        flash("Note deleted.")
        if request.form.get("return_to"):
            return redirect_back_or_account(number)
        return redirect(url_for("customer_notes_page" if actor["kind"] == "customer" else "notes_page", account_number=number))

    def require_admin_area():
        """The Admin area is for the Owner and Admins only (never commission reviewers or previews)."""
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        if staff_user["role"] not in STAFF_ADMIN_ROLES:
            return redirect(url_for("staff_security"))
        return require_commissioner()

    @app.get("/admin")
    def admin_home():
        return redirect(url_for("staff_page"))

    @app.get("/staff")
    def legacy_staff_page():
        return redirect(url_for("staff_page"))

    @app.get("/admin/team")
    def staff_page():
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_template(
            "admin_team.html",
            staff_user=staff_user,
            staff_team=visible_staff_team(staff_user),
            latest_invite_url=consume_latest_invite_url(),
            page_title="Team",
        )

    @app.get("/admin/billing")
    def admin_billing_page():
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        search = (request.args.get("q") or "").strip()[:80]
        show = (request.args.get("show") or "").strip()
        try:
            page_number = int(request.args.get("page") or 1)
        except ValueError:
            page_number = 1
        return render_template(
            "admin_billing.html",
            page_title="Billing",
            unfinished_signups=signup_recovery.unfinished(sys.modules[__name__]),
            plan_names={str(plan["id"]): str(plan["name"]) for plan in list_billing_plans()},
            billing=billing_support.overview(sys.modules[__name__], search, show, page_number),
            billing_statuses=billing_support.STATUS_LABELS,
            search=search,
            show=show,
        )

    @app.post("/admin/billing/accounts/<int:account_id>/refresh")
    def admin_billing_refresh(account_id: int):
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        back = url_for("admin_billing_page", q=request.form.get("q") or None, show=request.form.get("show") or None, page=request.form.get("page") or None)
        try:
            change = billing_support.refresh(sys.modules[__name__], account_id)
        except ValueError as exc:
            flash(str(exc))
            return redirect(back)
        except Exception as exc:
            log_handled_exception("billing.admin_refresh_failed", exc)
            flash("We couldn't reach Stripe, so nothing was changed. Try again in a moment.")
            return redirect(back)
        record_audit_event(
            "billing.admin_refresh",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="customer_billing",
            target_id=account_id,
            metadata=change,
        )
        labels = billing_support.STATUS_LABELS
        if change["before"] == change["after"]:
            flash(f"Checked with Stripe. No change: {labels.get(change['after'], change['after'])}.")
        else:
            flash(f"Checked with Stripe. Changed from {labels.get(change['before'], change['before'])} to {labels.get(change['after'], change['after'])}.")
        return redirect(back)

    @app.post("/admin/billing/signups/<int:signup_id>/retry")
    def admin_billing_signup_retry(signup_id: int):
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        row = signup_recovery.get_by_id(sys.modules[__name__], signup_id)
        if row is None or row["status"] != "paid":
            flash("That sign-up is already finished or no longer on this list.")
            return redirect(url_for("admin_billing_page"))
        outcome = signup_recovery.finalize(
            sys.modules[__name__], str(row["checkout_session_id"]), base_url=build_public_base_url(request.url_root)
        )
        record_audit_event(
            "billing.signup_recovery_retry",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="stripe_checkout_session",
            target_id=str(row["checkout_session_id"]),
            metadata={"outcome": str(outcome["status"])},
        )
        flash({
            "completed": "The account is set up. The customer was emailed a link to confirm their address and sign in.",
            "busy": "Another request is finishing this sign-up right now. Reload in a minute.",
            "unpaid": "Stripe says this checkout is not paid, so no account was created.",
        }.get(str(outcome["status"]), "It still could not be finished. The reason is shown in the list."))
        return redirect(url_for("admin_billing_page"))

    @app.post("/admin/billing/signups/check")
    def admin_billing_signups_check():
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        counts = signup_recovery.reconcile(sys.modules[__name__], build_public_base_url(request.url_root))
        record_audit_event(
            "billing.signup_recovery_check", actor_type="staff", actor_id=int(staff_user["id"]),
            target_type="pending_signups", metadata=counts,
        )
        flash(
            f"Checked with Stripe. Finished {counts['finished']}, still stuck {counts['failed']}, "
            f"not paid {counts['unpaid']}, could not reach Stripe for {counts['unreachable']}, "
            f"confirmation emails sent {counts['emailed']}."
        )
        return redirect(url_for("admin_billing_page"))

    @app.get("/admin/problems")
    def admin_problems_page():
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_template("admin_problems.html", page_title="Problems", problems=ops_queue.overview(sys.modules[__name__]))

    @app.post("/admin/problems/utility/<int:connection_id>/retry")
    def admin_problem_retry_utility(connection_id: int):
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        outcome = "failed"
        try:
            ops_queue.retry_utility(sys.modules[__name__], connection_id)
            outcome = "synced"
            flash("The utility data was brought in. This item is cleared.")
        except ValueError as exc:
            flash(str(exc))
        except Exception as exc:
            log_handled_exception("operations.utility_retry_failed", exc)
            flash("It failed again. The latest reason is shown in the list.")
        record_audit_event(
            "operations.utility_retry", actor_type="staff", actor_id=int(staff_user["id"]),
            target_type="utility_connection", target_id=connection_id, metadata={"outcome": outcome},
        )
        return redirect(url_for("admin_problems_page"))

    @app.post("/admin/problems/<int:failure_id>/<action>")
    def admin_problem_action(failure_id: int, action: str):
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        if action not in ("retry", "dismiss"):
            abort(404)
        outcome = "failed"
        try:
            if action == "dismiss":
                outcome = "dismissed" if ops_queue.dismiss(sys.modules[__name__], failure_id, int(staff_user["id"])) else "unchanged"
                flash("Marked as handled." if outcome == "dismissed" else "That item is already handled.")
            else:
                outcome = ops_queue.retry_stripe_event(sys.modules[__name__], failure_id)
                flash("Stripe's event was applied. This item is cleared." if outcome == "processed" else "That event had already been applied. This item is cleared.")
        except ValueError as exc:
            flash(str(exc))
        except Exception as exc:
            log_handled_exception("operations.retry_failed", exc)
            flash("It failed again. Nothing was applied twice.")
        record_audit_event(
            f"operations.failure_{action}", actor_type="staff", actor_id=int(staff_user["id"]),
            target_type="operational_failure", target_id=failure_id, metadata={"outcome": outcome},
        )
        return redirect(url_for("admin_problems_page"))

    @app.get("/admin/partners")
    def admin_partners_page():
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        try:
            cleaned = cleanup_old_rejected_affiliates()
            if cleaned:
                record_audit_event("affiliate.old_rejected_deleted", actor_type="system", target_type="affiliate_account", metadata={"deleted": cleaned})
        except Exception as exc:
            log_handled_exception("affiliate.cleanup_failed", exc)
        affiliates = list_affiliates_for_admin()
        search = clean_form_text(request.args.get("q") or "", "search", max_length=80) or ""
        if search:
            needle = search.lower()
            affiliates = [item for item in affiliates if any(needle in str(item.get(field) or "").lower() for field in ("name", "email", "slug", "application_note", "username"))]
        recent_clicks = affiliate_recent_clicks_by_partner()
        for item in affiliates:
            item["recent_clicks"] = recent_clicks.get(int(item["id"]), 0)
        newest_first = lambda items: sorted(items, key=lambda item: (str(item.get("created_at") or ""), int(item["id"])), reverse=True)
        pending = newest_first([item for item in affiliates if item["status"] == "pending"])
        rejected = newest_first([item for item in affiliates if item["status"] == "rejected"])
        partners = [item for item in affiliates if item["status"] not in ("pending", "rejected")]
        return render_template(
            "admin_partners.html",
            staff_user=staff_user,
            pending_page=paginate_list(pending, parse_positive_int(request.args.get("waiting_page"), default=1)),
            rejected_page=paginate_list(rejected, parse_positive_int(request.args.get("rejected_page"), default=1)),
            partner_page=paginate_list(partners, parse_positive_int(request.args.get("partner_page"), default=1)),
            search=search,
            retention_days=affiliate_rejected_retention_days(),
            page_title="Affiliates",
        )

    @app.post("/admin/affiliates/statements")
    def admin_send_affiliate_statements():
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        try:
            result = send_affiliate_statements(portal_url=build_absolute_url(build_public_base_url(request.url_root), url_for("affiliate_dashboard_page")))
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("admin_partners_page"))
        record_audit_event("affiliate.statements_sent", actor_type="staff", actor_id=int(staff_user["id"]), target_type="affiliate_account", metadata=result)
        flash(f"Statements for last month: {result['sent']} sent, {result['skipped']} not needed"
              + (f", {result['failed']} failed" if result["failed"] else "") + ".")
        return redirect(url_for("admin_partners_page"))

    @app.get("/admin/affiliates/commissions.csv")
    def admin_affiliate_commissions_csv():
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        try:
            date_from = clean_optional_iso_date(request.args.get("from"), "start date")
            date_to = clean_optional_iso_date(request.args.get("to"), "end date")
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("admin_partners_page"))
        record_audit_event("affiliate.commissions_exported", actor_type="staff", actor_id=int(staff_user["id"]), target_type="affiliate_account")
        response = app.response_class(affiliate_commissions_csv(date_from, date_to), mimetype="text/csv")
        response.headers["Content-Disposition"] = 'attachment; filename="affiliate-commissions.csv"'
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/admin/affiliates/<int:affiliate_id>")
    def admin_affiliate_detail(affiliate_id: int):
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        affiliate = next((item for item in list_affiliates_for_admin() if int(item["id"]) == int(affiliate_id)), None)
        if affiliate is None:
            abort(404)
        return render_template(
            "admin_partner_detail.html",
            staff_user=staff_user,
            affiliate=affiliate,
            referral_url=build_absolute_url(build_public_base_url(request.url_root), f"/r/{affiliate['slug']}"),
            clicks=affiliate_click_summary(int(affiliate_id)),
            dashboard=affiliate_dashboard(int(affiliate_id)),
            history=affiliate_history(int(affiliate_id)),
            balance=affiliate_payouts.balance(sys.modules[__name__], int(affiliate_id)),
            payouts=affiliate_payouts.list_payouts(sys.modules[__name__], int(affiliate_id)),
            connect_account=affiliate_payouts.connect_account(sys.modules[__name__], int(affiliate_id)),
            bank_payouts=affiliate_payouts.bank_payouts(sys.modules[__name__], int(affiliate_id)),
            connect_ready=affiliate_payouts.connect_ready(affiliate_payouts.connect_account(sys.modules[__name__], int(affiliate_id))),
            sending_enabled=affiliate_payouts.sending_enabled(sys.modules[__name__]),
            is_owner=staff_user["role"] == "Owner",
            statuses=AFFILIATE_COMMISSION_STATUSES,
            format_cents=format_cents,
            page_title=str(affiliate["name"]),
        )

    def require_owner_for_payouts():
        """Only the Owner can approve or send money. Admins can look, not act."""
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        if staff_user["role"] != "Owner":
            flash("Only the Owner can approve or send payouts.")
            return redirect(url_for("admin_partners_page"))
        return staff_user

    @app.post("/admin/affiliates/<int:affiliate_id>/payouts/approve")
    def admin_approve_affiliate_payout(affiliate_id: int):
        owner = require_owner_for_payouts()
        if not isinstance(owner, dict):
            return owner
        try:
            payout = affiliate_payouts.approve_payout(sys.modules[__name__], affiliate_id, int(owner["id"]))
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("admin_affiliate_detail", affiliate_id=affiliate_id))
        record_audit_event("affiliate.payout_approved", actor_type="staff", actor_id=int(owner["id"]), target_type="affiliate_account",
                           target_id=affiliate_id, metadata={"payout_id": payout["id"], "amount": payout["amount"], "currency": payout["currency"]})
        flash(f"Approved a payout of {format_cents(payout['amount'], payout['currency'])}. Nothing has been sent yet.")
        return redirect(url_for("admin_affiliate_detail", affiliate_id=affiliate_id))

    @app.post("/admin/affiliates/reversals/decide")
    def admin_affiliate_reversal_decide():
        owner = require_owner_for_payouts()
        if not isinstance(owner, dict):
            return owner
        api = sys.modules[__name__]
        try:
            affiliate_id = int(request.form.get("affiliate_id") or 0)
        except ValueError:
            affiliate_id = 0
        back = url_for("admin_affiliate_detail", affiliate_id=affiliate_id) if affiliate_id else url_for("admin_partners_page")
        try:
            reversal = affiliate_payouts.decide_reversal(api, str(request.form.get("reversal_id") or ""), int(owner["id"]), str(request.form.get("decision") or ""))
        except ValueError as exc:
            flash(str(exc))
            return redirect(back)
        record_audit_event(
            "affiliate.transfer_reversal_decided",
            actor_type="staff",
            actor_id=int(owner["id"]),
            target_type="affiliate_payout",
            target_id=reversal["payout_id"],
            metadata={"reversal": str(reversal["stripe_reversal_id"]), "decision": str(reversal["decision"]), "amount": int(reversal["amount"])},
        )
        amount = format_cents(reversal["amount"], reversal["currency"])
        if reversal["decision"] == "payable_again":
            flash(f"{amount} is owed to this partner again and will be part of their next payout.")
        else:
            flash(f"Recorded: the {amount} take-back was intended. Nothing more is owed for it.")
        return redirect(back)

    @app.post("/admin/affiliates/payouts/<int:payout_id>/<action>")
    def admin_affiliate_payout_action(payout_id: int, action: str):
        owner = require_owner_for_payouts()
        if not isinstance(owner, dict):
            return owner
        api = sys.modules[__name__]
        payout = affiliate_payouts.get_payout(api, payout_id)
        if payout is None or action not in ("send", "cancel", "check", "retry", "not-sent"):
            abort(404)
        back = redirect(url_for("admin_affiliate_detail", affiliate_id=payout["affiliate_id"]))
        try:
            if action == "send":
                if request.form.get("confirm_send") != "yes":
                    flash("Tick the box to confirm you want to send this money. Nothing was sent.")
                    return back
                payout = affiliate_payouts.send_payout(api, payout_id, int(owner["id"]))
            elif action == "cancel":
                payout = affiliate_payouts.cancel_payout(api, payout_id)
            elif action == "retry":
                if request.form.get("confirm_send") != "yes":
                    flash("Tick the box to confirm you want to repeat the request to Stripe. Nothing was sent.")
                    return back
                payout = affiliate_payouts.retry_payout(api, payout_id, int(owner["id"]))
            elif action == "not-sent":
                payout = affiliate_payouts.confirm_not_sent(api, payout_id, int(owner["id"]), request.form.get("confirm_not_sent") == "yes")
            else:
                payout = affiliate_payouts.check_payout(api, payout_id, int(owner["id"]))
        except ValueError as exc:
            flash(str(exc))
            return back
        except Exception as exc:
            log_handled_exception("affiliate.payout_action_failed", exc)
            flash("We couldn't reach Stripe. The payout is unchanged and its money stays reserved. Check its status again shortly.")
            return back
        record_audit_event(f"affiliate.payout_{action.replace('-', '_')}", actor_type="staff", actor_id=int(owner["id"]), target_type="affiliate_account",
                           target_id=payout["affiliate_id"], metadata={"payout_id": payout["id"], "status": payout["status"], "amount": payout["amount"]})
        amount = format_cents(payout["amount"], payout["currency"])
        flash({
            "sent": f"{amount} was sent to the partner's Stripe balance. Stripe pays their bank on its own schedule.",
            "processing": "Stripe hasn't confirmed this payout yet. Its money stays reserved. Check its status in a couple of minutes.",
            "failed": f"Not sent. {payout.get('failure_message') or ''}".strip(),
            "canceled": "Payout canceled. Its commissions are back in the partner's ready balance.",
            "approved": "This payout is approved and has not been sent.",
        }[payout["status"]])
        return back

    @app.post("/admin/affiliates/<int:affiliate_id>/status")
    def admin_affiliate_status(affiliate_id: int):
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        move = request.form.get("move") or ""
        try:
            affiliate = set_affiliate_partner_status(affiliate_id, move)
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("admin_affiliate_detail", affiliate_id=affiliate_id))
        record_audit_event({"pause": "affiliate.paused", "resume": "affiliate.resumed", "end": "affiliate.ended"}[move],
                           actor_type="staff", actor_id=int(staff_user["id"]), target_type="affiliate_account", target_id=affiliate_id)
        flash({
            "pause": f"{affiliate['name']} is paused. Their link earns nothing until you resume them.",
            "resume": f"{affiliate['name']} is active again.",
            "end": f"{affiliate['name']} is ended and signed out. Their past commissions are kept.",
        }[move])
        return redirect(url_for("admin_affiliate_detail", affiliate_id=affiliate_id))

    @app.post("/admin/affiliates/<int:affiliate_id>/rate")
    def admin_affiliate_rate(affiliate_id: int):
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        try:
            affiliate = update_affiliate_rate(affiliate_id, request.form.get("commission_percent"))
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("admin_affiliate_detail", affiliate_id=affiliate_id))
        record_audit_event("affiliate.rate_changed", actor_type="staff", actor_id=int(staff_user["id"]), target_type="affiliate_account",
                           target_id=affiliate_id, metadata={"commission_percent": float(affiliate["commission_percent"])})
        flash(f"Rate is now {float(affiliate['commission_percent']):g}% for future payments. Earlier commissions keep their rate.")
        return redirect(url_for("admin_affiliate_detail", affiliate_id=affiliate_id))

    @app.post("/admin/affiliates/<int:affiliate_id>/approve")
    def admin_approve_affiliate(affiliate_id: int):
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        try:
            affiliate = approve_affiliate(affiliate_id, int(staff_user["id"]))
            send_affiliate_link_email(affiliate, "invite")
            record_audit_event("affiliate.approved", actor_type="staff", actor_id=int(staff_user["id"]),
                               target_type="affiliate_account", target_id=affiliate_id)
            flash(f"{affiliate['name']} is approved and their portal invite was emailed.")
        except Exception as exc:
            flash(user_facing_error_message(exc))
        return redirect(url_for("admin_partners_page"))

    @app.post("/admin/affiliates/reject")
    def admin_reject_affiliates():
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        selected = []
        for value in request.form.getlist("affiliate_id"):
            try:
                selected.append(int(value))
            except (TypeError, ValueError):
                continue
        if request.form.get("scope") == "all_pending":
            selected = [int(item["id"]) for item in list_affiliates_for_admin() if item["status"] == "pending"]
        if not selected:
            flash("Choose at least one application to reject.")
            return redirect(url_for("admin_partners_page"))
        notify = request.form.get("notify") == "yes" and request.form.get("scope") != "all_pending"
        to_email = [item for item in list_affiliates_for_admin() if int(item["id"]) in set(selected) and item["status"] == "pending"] if notify else []
        rejected = reject_affiliate_applications(selected, int(staff_user["id"]))
        emailed = 0
        for applicant in to_email:
            try:
                send_transactional_email(
                    str(applicant["email"]),
                    "Your Home Energy Watch affiliate application",
                    f"Hi {applicant['name']},\n\nThank you for applying to the Home Energy Watch affiliate program. "
                    "We aren't able to approve your application at this time.\n\n"
                    f"If you think we missed something, reply to {SUPPORT_EMAIL} and tell us a little more about where you'd share it.\n",
                )
                emailed += 1
            except Exception as exc:
                log_handled_exception("affiliate.rejection_email_failed", exc)
        record_audit_event("affiliate.rejected", actor_type="staff", actor_id=int(staff_user["id"]),
                           target_type="affiliate_account", metadata={"count": rejected, "emailed": emailed})
        flash(f"Rejected {rejected} application{'s' if rejected != 1 else ''}. They're kept under Rejected, not deleted."
              + (f" Emailed {emailed}." if notify else ""))
        return redirect(url_for("admin_partners_page"))

    @app.post("/admin/affiliates/delete")
    def admin_delete_affiliates():
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        back = redirect(url_for("admin_partners_page", rejected_page=request.form.get("rejected_page") or None,
                                waiting_page=request.form.get("waiting_page") or None))
        if request.form.get("confirm_delete") != "yes":
            flash("Tick \"Delete permanently\" first. Deleted applications can't be brought back.")
            return back
        scope = request.form.get("scope")
        if scope in ("all_rejected", "all_pending"):
            status = "rejected" if scope == "all_rejected" else "pending"
            selected = [int(item["id"]) for item in list_affiliates_for_admin() if item["status"] == status]
        else:
            selected = []
            for value in request.form.getlist("affiliate_id"):
                try:
                    selected.append(int(value))
                except (TypeError, ValueError):
                    continue
        if not selected:
            flash("Choose at least one application to delete.")
            return back
        result = delete_affiliate_applications(selected)
        record_audit_event("affiliate.applications_deleted", actor_type="staff", actor_id=int(staff_user["id"]),
                           target_type="affiliate_account", metadata=result)
        message = f"Deleted {result['deleted']} application{'s' if result['deleted'] != 1 else ''}."
        if result["skipped"]:
            message += f" Kept {result['skipped']} that already have a portal login or commissions."
        flash(message)
        return redirect(url_for("admin_partners_page"))

    @app.post("/admin/affiliates/<int:affiliate_id>/restore")
    def admin_restore_affiliate(affiliate_id: int):
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        if restore_affiliate_application(affiliate_id):
            record_audit_event("affiliate.restored", actor_type="staff", actor_id=int(staff_user["id"]),
                               target_type="affiliate_account", target_id=affiliate_id)
            flash("Moved back to Waiting for approval.")
        else:
            flash("Only a rejected application can be moved back.")
        return redirect(url_for("admin_partners_page"))

    @app.post("/admin/affiliates/<int:affiliate_id>/invite")
    def admin_invite_affiliate(affiliate_id: int):
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        affiliate = get_affiliate(affiliate_id)
        if affiliate is None or affiliate["status"] != "active":
            flash("Approve the affiliate before sending an invite.")
            return redirect(url_for("admin_partners_page"))
        with get_db_connection() as conn:
            has_sign_in = conn.execute("SELECT 1 FROM affiliate_users WHERE affiliate_id = ?", (affiliate_id,)).fetchone()
        try:
            send_affiliate_link_email(affiliate, "reset" if has_sign_in else "invite")
            record_audit_event("affiliate.invite_sent", actor_type="staff", actor_id=int(staff_user["id"]),
                               target_type="affiliate_account", target_id=affiliate_id)
            flash("Password reset link emailed." if has_sign_in else "Portal invite emailed.")
        except Exception as exc:
            flash(user_facing_error_message(exc))
        return redirect(url_for("admin_partners_page"))

    @app.get("/admin/commission-preview")
    def admin_commission_preview_page():
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_template(
            "admin_commission_preview.html", staff_user=staff_user, page_title="Commission view",
            reviewers=commission_review.reviewers(sys.modules[__name__]),
            directory=commission_directory.listing(sys.modules[__name__]),
            review_history=list_audit_events(action="commission.review", per_page=100)["events"],
        )

    @app.post("/admin/commission-reviewers/<int:reviewer_id>")
    def decide_commission_reviewer(reviewer_id: int):
        """Approve a person who asked to review for a commission, or take the approval back."""
        staff_user = require_admin_area()
        if not isinstance(staff_user, dict):
            return staff_user
        api = sys.modules[__name__]
        try:
            if request.form.get("action") == "withdraw":
                result = commission_review.withdraw(api, reviewer_id)
                record_audit_event("commission.reviewer_withdrawn", actor_type="staff", actor_id=int(staff_user["id"]),
                                   target_type="staff_user", target_id=reviewer_id)
                flash(f"{result['email']} can no longer open any home.")
            else:
                result = commission_review.approve(api, reviewer_id, by_email=str(staff_user["email"]))
                if result["changed"]:
                    record_audit_event("commission.reviewer_approved", actor_type="staff", actor_id=int(staff_user["id"]),
                                       target_type="staff_user", target_id=reviewer_id)
                flash(f"{result['email']} is approved. They see only homes whose owners allowed their commission.")
        except ValueError as exc:
            flash(str(exc))
        return redirect(url_for("admin_commission_preview_page"))

    @app.post("/staff/affiliates")
    def create_affiliate():
        staff_user = require_commissioner()
        if not isinstance(staff_user, dict):
            return staff_user
        try:
            affiliate = create_affiliate_account(
                request.form.get("name", ""), request.form.get("email", ""),
                request.form.get("slug", ""), request.form.get("commission_percent", "10"),
            )
            record_audit_event("affiliate.created", actor_type="staff", actor_id=int(staff_user["id"]), target_type="affiliate_account", target_id=affiliate["id"], metadata={"slug": affiliate["slug"]})
            flash("Referral partner created.")
        except Exception as exc:
            flash(user_facing_error_message(exc))
        return redirect(url_for("admin_partners_page"))

    @app.get("/audit")
    def audit_page():
        staff_user = require_commissioner()
        if not isinstance(staff_user, dict):
            return staff_user
        return render_template(
            "audit_page.html",
            audit_page=list_audit_events(
                account_number=request.args.get("account_number"),
                action=request.args.get("action"),
                page=parse_positive_int(request.args.get("page"), default=1),
            ),
            audit_integrity=verify_audit_chain(),
            page_title="Audit Record",
        )

    @app.get("/data-requests")
    def data_requests_page():
        staff_user = require_commissioner()
        if not isinstance(staff_user, dict):
            return staff_user
        selected_status = (request.args.get("status") or "").strip().lower()
        try:
            data_requests = list_account_data_requests(selected_status or None)
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("data_requests_page"))
        return render_template(
            "data_requests.html",
            data_requests=data_requests,
            data_request_statuses=DATA_REQUEST_STATUS_LABELS,
            selected_status=selected_status,
            legal_holds=list_account_legal_holds(active_only=True),
            deletion_execution=data_deletion_execution_status(),
            page_title="Data Requests",
        )

    @app.post("/data-requests/<int:request_id>/review")
    def review_data_request(request_id: int):
        staff_user = require_commissioner()
        if not isinstance(staff_user, dict):
            return staff_user
        before = get_account_data_request(request_id)
        try:
            saved = review_account_deletion_request(
                request_id,
                int(staff_user["id"]),
                request.form.get("decision") or "",
                request.form.get("review_note"),
            )
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("data_requests_page"))
        record_audit_event(
            f"customer.data_deletion_{saved['status']}",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            account_number=str((before or saved)["account_number"]),
            target_type="account_data_request",
            target_id=saved["id"],
            metadata={"status": saved["status"]},
        )
        flash(f"The deletion request is now {saved['status_label'].lower()}.")
        return redirect(url_for("data_requests_page"))

    @app.post("/data-requests/<int:request_id>/execute")
    def execute_data_request(request_id: int):
        staff_user = require_commissioner()
        if not isinstance(staff_user, dict):
            return staff_user
        if staff_confirmation_blocked(staff_user):
            flash(STAFF_CONFIRMATION_BLOCKED_MESSAGE)
            return redirect(url_for("data_requests_page"))
        if not verify_staff_password(int(staff_user["id"]), request.form.get("password")):
            flash("That password did not work.")
            return redirect(url_for("data_requests_page"))
        try:
            saved = execute_account_data_deletion(request_id, int(staff_user["id"]))
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("data_requests_page"))
        record_audit_event(
            "customer.data_deletion_completed",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            account_number=str(saved["deleted_account_number"]),
            target_type="account_data_request",
            target_id=saved["id"],
            metadata={
                "policy_version": saved["policy_version"],
                "cleanup_failures": saved["cleanup_failures"],
                "deleted_rows": sum(int(value) for value in saved["deleted_counts"].values()),
            },
        )
        flash("The approved account data was deleted.")
        return redirect(url_for("data_requests_page"))

    @app.post("/data-holds")
    def place_legal_hold():
        staff_user = require_commissioner()
        if not isinstance(staff_user, dict):
            return staff_user
        try:
            hold = place_account_legal_hold(
                request.form.get("account_number"),
                int(staff_user["id"]),
                request.form.get("reason"),
            )
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("data_requests_page"))
        record_audit_event(
            "account.legal_hold_placed",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            account_number=str(hold["account_number"]),
            target_type="account_legal_hold",
            target_id=hold["id"],
        )
        flash("The legal hold is active.")
        return redirect(url_for("data_requests_page"))

    @app.post("/data-holds/<int:hold_id>/release")
    def release_legal_hold(hold_id: int):
        staff_user = require_commissioner()
        if not isinstance(staff_user, dict):
            return staff_user
        before = next(
            (item for item in list_account_legal_holds() if int(item["id"]) == int(hold_id)),
            None,
        )
        try:
            hold = release_account_legal_hold(hold_id, int(staff_user["id"]))
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for("data_requests_page"))
        record_audit_event(
            "account.legal_hold_released",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            account_number=str((before or hold)["account_number"]),
            target_type="account_legal_hold",
            target_id=hold["id"],
        )
        flash("The legal hold was released.")
        return redirect(url_for("data_requests_page"))

    @app.get("/audit/export.csv")
    def audit_export():
        staff_user = require_commissioner()
        if not isinstance(staff_user, dict):
            return staff_user
        integrity = verify_audit_chain()
        if not integrity["valid"]:
            return app.response_class(
                "The audit record did not pass its integrity check.\n",
                status=409,
                mimetype="text/plain",
            )
        account_number = request.args.get("account_number")
        action = request.args.get("action")
        csv_body = build_audit_export_csv(account_number=account_number, action=action)
        record_audit_event(
            "audit.exported",
            actor_type="staff",
            actor_id=int(staff_user["id"]),
            target_type="audit_record",
            metadata={
                "account_number": normalize_account_number(account_number) if account_number else "",
                "action": (action or "").strip(),
            },
        )
        filename = f"home-energy-watch-audit-{datetime.now().strftime('%Y%m%d-%H%M%S')}.csv"
        response = app.response_class(csv_body, mimetype="text/csv")
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/health")
    def health():
        ensure_database()
        return jsonify({"status": "ok"})

    @app.get("/robots.txt")
    def robots_txt():
        if is_marketing_host(current_request_host()):
            sitemap_url = build_absolute_url(build_marketing_base_url(request.url_root), "/sitemap.xml")
            return app.response_class(
                f"User-agent: *\nAllow: /\nSitemap: {sitemap_url}\n",
                mimetype="text/plain",
            )

        return app.response_class("User-agent: *\nDisallow: /\n", mimetype="text/plain")

    @app.get("/sitemap.xml")
    def sitemap_xml():
        marketing_base_url = build_marketing_base_url(request.url_root)
        urls = [
            build_absolute_url(marketing_base_url, "/"),
            build_absolute_url(marketing_base_url, "/pricing"),
            build_absolute_url(marketing_base_url, "/how-it-works"),
            build_absolute_url(marketing_base_url, "/for-homeowners"),
            build_absolute_url(marketing_base_url, "/for-commissions"),
            build_absolute_url(marketing_base_url, "/features"),
            build_absolute_url(marketing_base_url, "/for-professionals"),
            build_absolute_url(marketing_base_url, "/about"),
            build_absolute_url(marketing_base_url, "/press"),
            build_absolute_url(marketing_base_url, "/contact"),
            build_absolute_url(marketing_base_url, "/terms"),
            build_absolute_url(marketing_base_url, "/privacy"),
            build_absolute_url(marketing_base_url, "/utility-data-authorization"),
        ]
        xml_lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
        ]
        xml_lines.extend(f"  <url><loc>{xml_escape(url)}</loc></url>" for url in urls)
        xml_lines.append("</urlset>")
        return app.response_class("\n".join(xml_lines) + "\n", mimetype="application/xml")

    @app.get("/reports/<path:filename>")
    def download_report(filename: str):
        staff_user = current_staff_user()
        if staff_user is not None:
            if get_staff_commission_access(int(staff_user["id"])) is not None:
                # A reviewer reads and prints the report pages. Files are not handed over.
                return "Report not found.", 404
            return send_from_directory(OUTPUT_DIR, normalize_report_filename(filename), as_attachment=True)

        customer_user = current_customer_user()
        if customer_user is None:
            return redirect(url_for("login", next=request.path))
        try:
            artifact_account_number = get_report_artifact_account_number(filename)
        except ValueError:
            artifact_account_number = None
        if artifact_account_number is None or not customer_has_account_access(
            str(customer_user["email"]),
            artifact_account_number,
        ):
            return "Report not found.", 404
        return send_from_directory(OUTPUT_DIR, normalize_report_filename(filename), as_attachment=True)

    @app.post("/compare")
    def compare_exports():
        ensure_data_dirs()
        account_number = request.form.get("account_number")
        actor = require_account_actor(account_number, write=True)
        if not isinstance(actor, dict):
            return actor
        try:
            settings = parse_settings(request.form)
        except ValueError as exc:
            flash(str(exc))
            return redirect_back_or_account(account_number)

        try:
            if not account_has_active_data_authorization(account_number) and not customer_can_manage_own_history_without_data_permission(
                account_number,
                actor["user"] if actor["kind"] == "customer" else None,
            ):
                raise ValueError("Customer data permission is required before exports can be compared.")
            if request.files.get("left_file") and request.files.get("right_file"):
                compare_upload_paths: list[Path] = []
                try:
                    left_path = save_uploaded_file(request.files.get("left_file"))
                    compare_upload_paths.append(left_path)
                    right_path = save_uploaded_file(request.files.get("right_file"))
                    compare_upload_paths.append(right_path)
                    comparison, report_path = analyze_interval_file_comparison(
                        left_path, right_path, tz_name=settings["tz"], night_start_str=settings["night_start"],
                        night_end_str=settings["night_end"], min_night_kw=settings["min_night_kw"],
                        night_multiplier=settings["night_multiplier"],
                    )
                finally:
                    # Compare uploads are never recorded against the account, so remove them once analyzed.
                    for compare_upload_path in compare_upload_paths:
                        compare_upload_path.unlink(missing_ok=True)
            else:
                comparison = analyze_history_range_comparison(
                    account_number=account_number,
                    left_start=request.form.get("left_start", ""), left_end=request.form.get("left_end", ""),
                    right_start=request.form.get("right_start", ""), right_end=request.form.get("right_end", ""),
                    tz_name=settings["tz"], night_start_str=settings["night_start"], night_end_str=settings["night_end"],
                    min_night_kw=settings["min_night_kw"], night_multiplier=settings["night_multiplier"],
                )
                report_path = build_compare_output_path(Path("saved-history-period"), Path("comparison"))
            csv_report_path = build_web_comparison_csv_path(report_path)
            save_comparison_artifact(csv_report_path, comparison)
            register_report_artifacts(account_number, [report_path, csv_report_path])
            record_actor_event(
                actor,
                "history.compared",
                account_number=account_number,
                target_type="comparison_report",
                target_id=report_path.name,
            )
        except Exception as exc:
            flash(user_facing_error_message(exc))
            endpoint = "customer_history_page" if actor["kind"] == "customer" else "history_page"
            return redirect(url_for(endpoint, account_number=normalize_account_number(account_number)))

        return render_template(
            "comparison_report.html",
            comparison_packet=build_comparison_packet_context(comparison, report_path, csv_report_path),
            account=open_account(account_number),
            active_account_number=normalize_account_number(account_number),
            customer_mode=actor["kind"] == "customer",
            page_title="Comparison packet",
        )

    @app.get("/api/files")
    def api_files():
        staff_user = require_staff_user(api=True)
        if not isinstance(staff_user, dict):
            return staff_user
        if get_staff_commission_access(int(staff_user["id"])) is not None:
            return jsonify({"error": "The shared file list is not available to commission access."}), 403
        return jsonify({"input_files": list_input_files(), "report_files": list_report_files()})

    @app.get("/api/supported-feeds")
    def api_supported_feeds():
        return jsonify({"supported_feeds": list_supported_utility_adapters()})

    @app.get("/api/utility-by-zip")
    def utility_lookup_api():
        try:
            match = lookup_energy_company_by_zip(
                request.args.get("zip_code", ""),
                request.args.get("address"),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            return jsonify({"error": "The electric company lookup is unavailable right now. Please try again."}), 503
        return jsonify(match)

    @app.get("/day-report")
    def day_report_page():
        """Everything held about one day on one printable page, stepped through in the reader's chosen order."""
        account_number = request.args.get("account_number")
        actor = require_account_actor(account_number)
        if not isinstance(actor, dict):
            return actor
        customer_mode = actor["kind"] == "customer"
        days_endpoint = "customer_days_page" if customer_mode else "days_page"
        account = find_account(account_number)
        if account is None:
            abort(404)
        try:
            settings = alert_rules.for_account(sys.modules[__name__], account["account_number"], request.args)
        except ValueError as exc:
            flash(str(exc))
            return redirect(url_for(days_endpoint, account_number=account["account_number"]))
        notes = (
            list_account_notes(account["account_number"], {"kind": "customer", "user": actor["user"]})
            if customer_mode
            else list_account_notes(account["account_number"])
        )
        report = day_report.build(
            sys.modules[__name__], account, request.args.get("date"), request.args.get("sort"), request.args.get("dir"), settings, notes,
        )
        if report is None:
            flash("There are no readings for that day on this account.")
            return redirect(url_for(days_endpoint, account_number=account["account_number"]))
        record_actor_event(actor, "report.day_viewed", account_number=account["account_number"], target_type="day", target_id=report["date"])
        g.commission_review_dates = (report["date"], report["date"])
        return render_template(
            "day_report.html",
            report=report,
            account=account,
            household_profile=load_household_profile(account["account_number"]),
            active_account_number=account["account_number"],
            customer_mode=customer_mode,
            commission_read_only=actor["kind"] == "commission",
            days_endpoint=days_endpoint,
            load_items=list_load_items(account["account_number"]),
            can_add_note=customer_mode and actor["account_access"]["access_level"] == "Manager",
            can_label=(actor["kind"] == "staff" and actor["user"]["role"] != "Commissioner")
            or (customer_mode and actor["account_access"]["access_level"] == "Manager"),
            label_kinds=day_insight.LABEL_KINDS,
            page_title="Day report",
        )

    @app.route("/setup", methods=["GET", "POST"])
    def setup_page():
        """First-time setup, one step per page. Progress is read from the home's record, so it can be left and resumed."""
        account_number = request.values.get("account_number")
        actor = require_account_actor(account_number, write=request.method == "POST")
        if not isinstance(actor, dict):
            return actor
        account = find_account(account_number)
        if account is None:
            abort(404)
        customer_mode = actor["kind"] == "customer"
        if request.method == "POST":                     # Only the first step saves here; the others use their own pages' forms.
            try:
                setup_wizard.save_home(sys.modules[__name__], account, request.form)
                record_actor_event(actor, "account.profile_updated", account_number=account["account_number"], target_type="account", target_id=account["account_number"])
                return redirect(url_for("setup_page", account_number=account["account_number"], step="rules"))
            except ValueError as exc:
                flash(str(exc))
                return redirect(url_for("setup_page", account_number=account["account_number"], step="home"))
        view = setup_wizard.step_view(sys.modules[__name__], account, request.args.get("step"))
        return render_template(
            "setup_wizard.html",
            setup=view,
            profile=load_household_profile(account["account_number"]),
            rules=alert_rules.for_account(sys.modules[__name__], account["account_number"]),
            panel=breaker_box.load(sys.modules[__name__], account, []),
            load_items=list_load_items(account["account_number"]),
            account=account,
            active_account_number=account["account_number"],
            customer_mode=customer_mode,
            commission_read_only=actor["kind"] == "commission",
            can_edit=(actor["kind"] == "staff" and actor["user"]["role"] != "Commissioner")
            or (customer_mode and actor["account_access"]["access_level"] == "Manager"),
            page_title="Set up this home",
        )

    @app.get("/period-report/<period>")
    def period_report_page(period: str):
        """Weekly, monthly or yearly totals from the same daily figures as the Daily report."""
        if period not in period_reports.PERIODS:
            abort(404)
        account_number = request.args.get("account_number")
        actor = require_account_actor(account_number)
        if not isinstance(actor, dict):
            return actor
        account = find_account(account_number)
        if account is None:
            abort(404)
        settings = alert_rules.for_account(sys.modules[__name__], account["account_number"])
        _frame, summary, _baseline, _events = analyze_history_store(
            account_number=account["account_number"], tz_name=settings["tz"], night_start_str=settings["night_start"],
            night_end_str=settings["night_end"], min_night_kw=settings["min_night_kw"],
            night_multiplier=settings["night_multiplier"], baseline_date=account.get("baseline_date"),
        )
        rows = [] if summary.empty else serialize_summary(summary)
        return render_template(
            "period_report.html",
            report=period_reports.build(rows, period, request.args.get("sort"), request.args.get("dir")),
            settings=settings,
            account=account,
            active_account_number=account["account_number"],
            customer_mode=actor["kind"] == "customer",
            commission_read_only=actor["kind"] == "commission",
            page_title=period_reports.PERIODS[period],
        )

    def visible_homes(actor: dict[str, object]) -> list[dict[str, object]]:
        """The homes this person may open, and no others: the list every comparison is chosen from."""
        if actor["kind"] == "commission":
            return list_commission_accounts(int(actor["user"]["id"]))
        if actor["kind"] == "customer":
            page = list_customer_account_page(str(actor["user"]["email"]), per_page=20)
            return list(page["accounts"])
        return [item for item in list_accounts() if not item.get("disabled_at")]

    @app.get("/compare-homes")
    def compare_homes_page():
        """Several homes over the same days, with a pin on the map for each one."""
        account_number = request.args.get("account_number")
        actor = require_account_actor(account_number)
        if not isinstance(actor, dict):
            return actor
        account = find_account(account_number)
        if account is None:
            abort(404)
        api = sys.modules[__name__]
        choices = visible_homes(actor)
        allowed = {str(item["account_number"]): item for item in choices}
        asked = [number for number in dict.fromkeys(request.args.getlist("home")) if number in allowed]
        if str(account["account_number"]) in allowed and str(account["account_number"]) not in asked:
            asked.insert(0, str(account["account_number"]))
        if len(asked) < 2 and not request.args.getlist("home") and actor["kind"] != "staff":
            # A reviewer or a household with a few homes sees them all to begin with.
            asked.extend(number for number in allowed if number not in asked)
        asked = asked[: home_compare.MAX_HOMES]

        homes = []
        for position, number in enumerate(asked, start=1):
            item = allowed[number]
            settings = alert_rules.for_account(api, number)
            _frame, summary, _baseline, _events = analyze_history_store(
                account_number=number, tz_name=settings["tz"], night_start_str=settings["night_start"],
                night_end_str=settings["night_end"], min_night_kw=settings["min_night_kw"],
                night_multiplier=settings["night_multiplier"], baseline_date=item.get("baseline_date"),
            )
            rows = [] if summary.empty else serialize_summary(summary)
            profile = load_household_profile(number)
            try:
                located = resolve_household_weather_location(number) or {}
            except Exception:
                located = {}
            homes.append({
                "n": position, "account_number": number, "name": item["display_name"] or number,
                "address": profile.get("address") or "", "energy_company": item.get("energy_company") or "",
                "occupant_count": profile.get("occupant_count"), "square_footage": profile.get("square_footage"),
                "latitude": located.get("latitude"), "longitude": located.get("longitude"),
                "rows": rows,
            })
        start, end = home_compare.shared_range(
            [[str(row["date"])[:10] for row in home["rows"]] for home in homes],
            request.args.get("start"), request.args.get("end"),
        )
        for home in homes:
            home["figures"] = home_compare.summarise(home.pop("rows"), start, end)
            area = home.get("square_footage")
            average = home["figures"]["average_kwh"]
            home["figures"]["per_1000_sqft"] = (
                round(float(average) / float(area) * 1000, 1) if average is not None and area else None
            )
        layer = home_compare.clean_layer(request.args.get("layer"))
        g.commission_review_dates = (start, end)
        g.commission_review_homes = [home["account_number"] for home in homes]
        if actor["kind"] == "commission" and len(homes) > 1:
            record_actor_event(actor, "commission.homes_compared", account_number=account["account_number"],
                               target_type="account", target_id=account["account_number"],
                               metadata={"homes": len(homes)})
        return render_template(
            "compare_homes.html",
            homes=homes,
            choices=choices[:60],
            more_choices=max(0, len(choices) - 60),
            chosen={home["account_number"] for home in homes},
            map=home_compare.build_map(homes, layer),
            map_layers=home_compare.LAYERS,
            pairs=home_compare.pairs(homes),
            unplaced=[home for home in homes if home["latitude"] is None or home["longitude"] is None],
            range_start=start, range_end=end, layer=layer,
            max_homes=home_compare.MAX_HOMES,
            account=account,
            active_account_number=account["account_number"],
            customer_mode=actor["kind"] == "customer",
            commission_read_only=actor["kind"] == "commission",
            page_title="Compare homes",
        )

    @app.get("/commission-review")
    def commission_sharing_page():
        """Tells the household which utility commission can read this home, and what it sees."""
        account_number = request.args.get("account_number")
        actor = require_account_actor(account_number)
        if not isinstance(actor, dict):
            return actor
        if actor["kind"] == "commission":
            return "That page is not part of commission review.", 403
        account = find_account(account_number)
        if account is None:
            abort(404)
        return render_template(
            "commission_sharing.html",
            sharing=commission_review.for_account(sys.modules[__name__], account["account_number"]),
            visible=commission_review.VISIBLE,
            hidden=[line for line in commission_review.HIDDEN if household_guide_enabled() or "Household Guide" not in line],
            account=account,
            active_account_number=account["account_number"],
            customer_mode=actor["kind"] == "customer",
            commission_read_only=False,
            page_title="Commission review",
        )

    @app.route("/alert-rules", methods=["GET", "POST"])
    def alert_rules_page():
        """The rules that decide what gets flagged for this home, kept with the home."""
        account_number = request.values.get("account_number")
        actor = require_account_actor(account_number, write=request.method == "POST")
        if not isinstance(actor, dict):
            return actor
        account = find_account(account_number)
        if account is None:
            abort(404)
        customer_mode = actor["kind"] == "customer"
        if request.method == "POST":
            try:
                if request.form.get("action") == "reset":
                    alert_rules.reset(sys.modules[__name__], account)
                    flash("This home is back on the standard rules.")
                else:
                    alert_rules.save(sys.modules[__name__], account, request.form)
                    if "baseline_date" in request.form:
                        save_account_profile(account["account_number"], baseline_date=request.form.get("baseline_date") or "")
                    flash("Rules saved. Every page for this home now uses them.")
                record_actor_event(actor, "account.alert_rules_saved", account_number=account["account_number"], target_type="account", target_id=account["account_number"])
                if is_safe_local_path(request.form.get("next")):
                    return redirect(str(request.form.get("next")))
            except ValueError as exc:
                flash(str(exc))
                if is_safe_local_path(request.form.get("back")):
                    return redirect(str(request.form.get("back")))
            return redirect(url_for("alert_rules_page", account_number=account["account_number"]))
        return render_template(
            "alert_rules.html",
            rules=alert_rules.for_account(sys.modules[__name__], account["account_number"]),
            uses_own_rules=bool(alert_rules.saved(sys.modules[__name__], account["account_number"])),
            standard=build_settings_defaults(),
            account=account,
            active_account_number=account["account_number"],
            customer_mode=customer_mode,
            commission_read_only=actor["kind"] == "commission",
            can_edit=(actor["kind"] == "staff" and actor["user"]["role"] != "Commissioner")
            or (customer_mode and actor["account_access"]["access_level"] == "Manager"),
            usage_alert_emails=(
                {
                    "enabled": usage_alerts.enabled(sys.modules[__name__]),
                    "preferences": usage_alerts.preferences(sys.modules[__name__], int(actor["user"]["id"]), int(account["id"])),
                    "stale_days": usage_alerts.stale_days(sys.modules[__name__]),
                    "email": str(actor["user"]["email"]),
                }
                if customer_mode else None
            ),
            page_title="Alert rules",
        )

    def breaker_box_actor(write: bool = False):
        account_number = request.values.get("account_number")
        actor = require_account_actor(account_number, write=write)
        if not isinstance(actor, dict):
            return actor, None
        account = find_account(account_number)
        if account is None:
            abort(404)
        return actor, account

    @app.get("/breaker-box")
    def breaker_box_page():
        """The home's electrical panel as a virtual breaker box."""
        actor, account = breaker_box_actor()
        if account is None:
            return actor
        customer_mode = actor["kind"] == "customer"
        load_items = list_load_items(account["account_number"])
        return render_template(
            "breaker_box.html",
            panel=breaker_box.load(sys.modules[__name__], account, load_items),
            load_items=load_items,
            account=account,
            active_account_number=account["account_number"],
            customer_mode=customer_mode,
            commission_read_only=actor["kind"] == "commission",
            can_edit=(actor["kind"] == "staff" and actor["user"]["role"] != "Commissioner")
            or (customer_mode and actor["account_access"]["access_level"] == "Manager"),
            inventory_endpoint="customer_inventory_page" if customer_mode else "inventory_page",
            page_title="Breaker box",
        )

    def breaker_box_change(action: str, work):
        actor, account = breaker_box_actor(write=True)
        if account is None:
            return actor
        try:
            message = work(account)
            record_actor_event(actor, f"panel.{action}", account_number=account["account_number"], target_type="panel", target_id=account["account_number"])
            flash(message)
            if is_safe_local_path(request.form.get("next")):
                return redirect(str(request.form.get("next")))
        except ValueError as exc:
            flash(str(exc))
            if is_safe_local_path(request.form.get("back")):
                return redirect(str(request.form.get("back")))
        return redirect(url_for("breaker_box_page", account_number=account["account_number"]))

    @app.post("/breaker-box/main")
    def save_breaker_box_main():
        def work(account):
            amps = breaker_box.save_main(sys.modules[__name__], account, request.form.get("main_amps"))
            return f"Main breaker saved as {amps} amps."
        return breaker_box_change("main_saved", work)

    @app.post("/breaker-box/breakers")
    def add_breaker_box_breaker():
        def work(account):
            saved = breaker_box.add_breaker(
                sys.modules[__name__], account, request.form.get("slot"), request.form.get("amps"), request.form.get("poles"), request.form.get("label"))
            return f"Added {saved['label']} in slot {saved['slot']}."
        return breaker_box_change("breaker_added", work)

    @app.post("/breaker-box/breakers/<int:breaker_id>/delete")
    def remove_breaker_box_breaker(breaker_id: int):
        def work(account):
            if not breaker_box.remove_breaker(sys.modules[__name__], account, breaker_id):
                raise ValueError("That breaker is no longer on the panel.")
            return "Breaker removed."
        return breaker_box_change("breaker_removed", work)

    @app.post("/breaker-box/breakers/<int:breaker_id>/loads")
    def set_breaker_box_loads(breaker_id: int):
        def work(account):
            count = breaker_box.set_loads(sys.modules[__name__], account, breaker_id, request.form.getlist("load_item_ids"))
            return f"Saved. {count} inventory item{'' if count == 1 else 's'} on this breaker."
        return breaker_box_change("loads_saved", work)

    @app.post("/day-report/labels")
    def add_day_label():
        """Someone who knows the home says what a day's usage was. Unlabelled flagged days stay Unknown."""
        account_number = request.form.get("account_number")
        actor = require_account_actor(account_number, write=True)
        if not isinstance(actor, dict):
            return actor
        account = find_account(account_number)
        if account is None:
            abort(404)
        back = url_for("day_report_page", account_number=account["account_number"], date=request.form.get("label_date"),
                       sort=request.form.get("sort"), dir=request.form.get("dir"))
        try:
            saved = day_insight.add_label(
                sys.modules[__name__], account, actor, request.form.get("label_date"), request.form.get("kind"),
                request.form.get("detail"), request.form.get("at_time"),
            )
            record_actor_event(actor, "day.label_added", account_number=account["account_number"], target_type="day",
                               target_id=saved["date"], metadata={"kind": saved["kind"]})
            flash("Saved. This day now shows what it was.")
        except ValueError as exc:
            flash(str(exc))
        return redirect(back + "#labels")

    @app.post("/day-report/labels/<int:label_id>/delete")
    def remove_day_label(label_id: int):
        account_number = request.form.get("account_number")
        actor = require_account_actor(account_number, write=True)
        if not isinstance(actor, dict):
            return actor
        account = find_account(account_number)
        if account is None:
            abort(404)
        if day_insight.remove_label(sys.modules[__name__], account, label_id):
            record_actor_event(actor, "day.label_removed", account_number=account["account_number"], target_type="day",
                               target_id=request.form.get("label_date"))
            flash("Removed. The day is back to Unknown unless another label explains it.")
        return redirect(url_for("day_report_page", account_number=account["account_number"], date=request.form.get("label_date"),
                                sort=request.form.get("sort"), dir=request.form.get("dir")) + "#labels")

    @app.get("/whats-normal")
    def whats_normal_page():
        """What homes of different sizes typically use, with the sources, beside this home's own average."""
        account_number = request.args.get("account_number")
        actor = require_account_actor(account_number)
        if not isinstance(actor, dict):
            return actor
        account = find_account(account_number)
        if account is None:
            abort(404)
        profile = load_household_profile(account["account_number"])
        own = None
        try:
            settings = alert_rules.for_account(sys.modules[__name__], account["account_number"], request.args)
            _frame, summary, _baseline, _events = analyze_history_store(
                account_number=account["account_number"], tz_name=settings["tz"], night_start_str=settings["night_start"],
                night_end_str=settings["night_end"], min_night_kw=settings["min_night_kw"],
                night_multiplier=settings["night_multiplier"], baseline_date=account.get("baseline_date"),
            )
            if not summary.empty:
                own = {
                    "days": int(len(summary)), "average_kwh": round(float(summary["total_kwh"].mean()), 1),
                    "highest_kwh": round(float(summary["total_kwh"].max()), 1), "highest_date": str(summary["total_kwh"].idxmax()),
                    "lowest_kwh": round(float(summary["total_kwh"].min()), 1),
                    "first": str(summary.index.min()), "last": str(summary.index.max()),
                }
        except ValueError:
            own = None
        sizes = [day_insight.typical_daily_kwh(count) for count in range(1, 7)]
        return render_template(
            "whats_normal.html",
            account=account,
            active_account_number=account["account_number"],
            customer_mode=actor["kind"] == "customer",
            commission_read_only=actor["kind"] == "commission",
            sizes=sizes,
            all_homes=day_insight.typical_daily_kwh(None),
            here=day_insight.typical_daily_kwh(profile.get("occupant_count")),
            homes=[{"label": label, "annual_kwh": annual, "daily_kwh": round(annual / 365, 1)} for label, annual in day_insight.TYPICAL_BY_HOME],
            state_range=day_insight.STATE_RANGE,
            insight=day_insight,
            own=own,
            big_loads=[item for item in COMMON_LOAD_CATALOG if item["label"] in day_insight.EVERYDAY_ITEMS + ("EV charger", "Central air conditioner", "Heat pump", "Electric heat strips", "Pool pump")],
            page_title="What's normal",
        )

    @app.get("/api/day-detail")
    def api_day_detail():
        actor = require_account_actor(request.args.get("account_number"), api=True)
        if not isinstance(actor, dict):
            return actor
        try:
            settings = alert_rules.for_account(sys.modules[__name__], request.args.get("account_number"), request.args)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        account = open_account(request.args.get("account_number"))
        load_items = list_load_items(account["account_number"])
        load_summary = build_load_inventory_summary(load_items)
        load_overview = build_load_overview(load_items)
        account_notes = (
            list_account_notes(account["account_number"], {"kind": "customer", "user": actor["user"]})
            if actor["kind"] == "customer"
            else list_account_notes(account["account_number"])
        )
        note_index = build_note_date_index(account_notes)
        df, summary, baseline, alert_events = analyze_history_store(
            account_number=account["account_number"],
            tz_name=settings["tz"],
            night_start_str=settings["night_start"],
            night_end_str=settings["night_end"],
            min_night_kw=settings["min_night_kw"],
            night_multiplier=settings["night_multiplier"],
            baseline_date=account.get("baseline_date"),
        )
        detail = build_day_detail(
            df,
            summary,
            alert_events,
            request.args.get("date"),
            baseline_date=account.get("baseline_date"),
            notes_by_date=note_index,
        )
        if detail is None:
            return jsonify({"error": "That day is not available for this account."}), 404

        detail["load_summary"] = load_summary
        detail["load_overview"] = load_overview
        detail["inventory_alignment"] = {
            "off_gap_kw": None
            if detail["current_day"]["night_avg_kw"] is None
            else round(float(detail["current_day"]["night_avg_kw"]) - float(load_summary["off_kw"]), 3),
            "all_on_gap_kw": round(float(detail["current_day"]["max_kw"]) - float(load_summary["all_on_kw"]), 3),
        }
        detail["baseline_kw"] = None if baseline is None else round(float(baseline), 3)
        detail["weather"] = load_day_weather(account["account_number"], detail["date"], settings["tz"])
        return jsonify(detail)

    @app.get("/api/equipment-history")
    def api_equipment_history():
        actor = require_account_actor(request.args.get("account_number"), api=True)
        if not isinstance(actor, dict):
            return actor
        account_number = request.args.get("account_number")
        history = list_equipment_history(account_number)
        target_date = request.args.get("date") or datetime.now().date().isoformat()
        return jsonify({"equipment": history, "estimate": estimate_equipment_loads(history, target_date)})

    @app.post("/api/equipment-history")
    def api_add_equipment_history():
        payload = request.get_json(silent=True) or request.form
        if not hasattr(payload, "get"):
            return jsonify({"error": "Send a JSON object."}), 400
        account_number = payload.get("account_number")
        actor = require_account_actor(account_number, write=True, api=True)
        if not isinstance(actor, dict):
            return actor
        try:
            saved = add_equipment_history(
                account_number,
                category=str(payload.get("category") or "other"),
                label=str(payload.get("label") or ""),
                active_from=str(payload.get("active_from") or ""),
                active_until=payload.get("active_until"),
                manufacturer=payload.get("manufacturer"),
                model=payload.get("model"),
                fuel_type=str(payload.get("fuel_type") or "electric"),
                watts_each=payload.get("watts_each"),
                quantity=payload.get("quantity"),
                duty_cycle=payload.get("duty_cycle"),
                annual_hours=payload.get("annual_hours"),
                season_start=payload.get("season_start"),
                season_end=payload.get("season_end"),
                notes=payload.get("notes"),
                source=str(payload.get("source") or "user"),
                confidence=str(payload.get("confidence") or "user_reported"),
            )
        except (TypeError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 400
        history = list_equipment_history(account_number)
        return jsonify({"saved": saved, "equipment": history, "estimate": estimate_equipment_loads(history)}), 201

    @app.post("/api/equipment-proposal")
    def api_equipment_proposal():
        payload = request.get_json(silent=True) or {}
        account_number = payload.get("account_number")
        actor = require_account_actor(account_number, write=True, api=True)
        if not isinstance(actor, dict):
            return actor
        statement = str(payload.get("statement") or "").strip()
        if not statement:
            return jsonify({"error": "Tell me about the equipment, appliances, and changes in the home."}), 400
        if len(statement) > EQUIPMENT_PROPOSAL_MAX_STATEMENT_CHARS:
            return jsonify(
                {"error": f"Please keep the description under {EQUIPMENT_PROPOSAL_MAX_STATEMENT_CHARS} characters."}
            ), 400
        proposal_limit = consume_rate_limit(
            "equipment_proposal",
            f"{actor.get('kind')}:{actor['user']['id']}",
            EQUIPMENT_PROPOSAL_RATE_LIMIT,
            EQUIPMENT_PROPOSAL_RATE_WINDOW_SECONDS,
        )
        if not proposal_limit["allowed"]:
            response = jsonify({"error": "You have sent a lot of descriptions recently. Please try again later."})
            response.headers["Retry-After"] = str(proposal_limit["retry_after"])
            return response, 429
        try:
            proposal = extract_equipment_proposal(statement)
        except Exception:
            proposal = []
        return jsonify({"statement": statement, "proposal": proposal, "requires_confirmation": True})

    @app.post("/api/voice/session")
    def api_voice_session():
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Send a JSON object."}), 400
        account_number = payload.get("account_number")
        actor = require_account_actor(account_number, write=True, api=True)
        if not isinstance(actor, dict):
            return actor
        email = str(actor["user"].get("email") or "")
        if not voice_inventory_available_for(email):
            return jsonify({"error": "Voice inventory is not turned on for this sign-in."}), 404
        account = find_account(account_number)
        if account is None:
            return jsonify({"error": "Choose an account first."}), 404
        subject = f"{actor['kind']}:{actor['user'].get('id')}"
        record_audit_event(
            "inventory.voice_session_started",
            actor_type="staff" if actor["kind"] in {"staff", "commission"} else "customer",
            actor_id=int(actor["user"]["id"]),
            account_number=str(account["account_number"]),
        )
        return jsonify({
            "url": voice_inventory_settings()["url"],
            "token": issue_voice_token(str(account["account_number"]), subject),
            "expires_in": VOICE_TOKEN_SECONDS,
            "appliances": [item["label"] for item in COMMON_LOAD_CATALOG],
            "inventory": [
                {"label": item["label"], "quantity": item["quantity"], "watts_each": item["watts_each"],
                 "always_on": bool(item["include_when_off"])}
                for item in list_load_items(str(account["account_number"]))
            ][:200],
        })

    @app.post("/api/load-items/confirm")
    def api_confirm_load_items():
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Send a JSON object."}), 400
        account_number = payload.get("account_number")
        actor = require_account_actor(account_number, write=True, api=True)
        if not isinstance(actor, dict):
            return actor
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            return jsonify({"error": "Choose at least one item to save."}), 400
        if len(items) > 100:
            return jsonify({"error": "Save up to 100 items at a time."}), 400
        cleaned = []
        try:
            for index, item in enumerate(items, start=1):
                if not isinstance(item, dict):
                    raise ValueError(f"Item {index} is not readable.")
                always_on = item.get("always_on", False)
                if not isinstance(always_on, bool):
                    raise ValueError(f"Choose yes or no for whether item {index} runs all the time.")
                label = clean_form_text(None if item.get("label") is None else str(item.get("label")), "load name", max_length=120, required=True)
                if label.lower() not in APPLIANCE_LABELS:
                    raise ValueError(f"Item {index} is not on the household appliance list. Choose an appliance from the list.")
                cleaned.append({
                    "label": APPLIANCE_LABELS[label.lower()],
                    "quantity": clean_number(item.get("quantity"), "quantity", minimum=1, maximum=1000, integer=True, default=1),
                    "watts_each": clean_number(item.get("watts_each"), "wattage", minimum=1, maximum=1_000_000),
                    "include_when_off": always_on,
                    "notes": clean_form_text(None if item.get("notes") is None else str(item.get("notes")), "notes", max_length=1000),
                })
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        saved = [
            add_load_item(account_number, item["label"], item["quantity"], item["watts_each"], item["include_when_off"], item["notes"])
            for item in cleaned
        ]
        record_audit_event(
            "inventory.voice_items_saved",
            actor_type="staff" if actor["kind"] in {"staff", "commission"} else "customer",
            actor_id=int(actor["user"]["id"]),
            account_number=str(account_number),
            metadata={"count": len(saved), "source": str(payload.get("source") or "")[:20]},
        )
        return jsonify({"saved": len(saved), "items": list_load_items(account_number)})

    @app.post("/api/equipment-proposal/confirm")
    def api_confirm_equipment_proposal():
        payload = request.get_json(silent=True) or {}
        account_number = payload.get("account_number")
        actor = require_account_actor(account_number, write=True, api=True)
        if not isinstance(actor, dict):
            return actor
        proposal = payload.get("proposal")
        if not isinstance(proposal, list) or not proposal:
            return jsonify({"error": "Confirm at least one equipment record."}), 400
        saved = []
        try:
            for item in proposal:
                if not isinstance(item, dict):
                    continue
                if not item.get("active_from"):
                    raise ValueError("Add an active date to each proposed equipment record before saving.")
                saved.append(add_equipment_history(
                    account_number,
                    category=str(item.get("category") or "other"),
                    label=str(item.get("label") or ""),
                    active_from=str(item.get("active_from")),
                    active_until=item.get("active_until"),
                    manufacturer=item.get("manufacturer"),
                    model=item.get("model"),
                    fuel_type=str(item.get("fuel_type") or "electric"),
                    watts_each=item.get("watts_each"),
                    quantity=item.get("quantity"),
                    duty_cycle=item.get("duty_cycle"),
                    annual_hours=item.get("annual_hours"),
                    season_start=item.get("season_start"),
                    season_end=item.get("season_end"),
                    notes=item.get("notes"),
                    source="conversation",
                    confidence=str(item.get("confidence") or "user_confirmed"),
                ))
        except (TypeError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 400
        history = list_equipment_history(account_number)
        return jsonify({"saved": saved, "equipment": history, "estimate": estimate_equipment_loads(history)})

    @app.post("/api/household-assistant")
    def api_household_assistant():
        if not household_guide_enabled():
            return jsonify({"error": "The Household Guide is not available."}), 404
        payload = request.get_json(silent=True) or {}
        account_number = payload.get("account_number")
        actor = require_account_actor(account_number, api=True)
        if not isinstance(actor, dict):
            return actor
        question = str(payload.get("question") or "").strip()
        if not question:
            return jsonify({"error": "Ask a question about the household or its usage history."}), 400
        if len(question) > HOUSEHOLD_ASSISTANT_MAX_QUESTION_CHARS:
            return jsonify(
                {"error": f"Please keep your question under {HOUSEHOLD_ASSISTANT_MAX_QUESTION_CHARS} characters."}
            ), 400
        assistant_limit = consume_rate_limit(
            "household_assistant",
            f"{actor.get('kind')}:{actor['user']['id']}",
            HOUSEHOLD_ASSISTANT_RATE_LIMIT,
            HOUSEHOLD_ASSISTANT_RATE_WINDOW_SECONDS,
        )
        if not assistant_limit["allowed"]:
            response = jsonify({"error": "You have asked a lot of questions recently. Please try again later."})
            response.headers["Retry-After"] = str(assistant_limit["retry_after"])
            return response, 429
        target_date = str(payload.get("date") or "").strip() or None
        context = build_household_question_context(str(account_number), question, target_date)
        used_bedrock = False
        try:
            bedrock_answer = invoke_bedrock_household_assistant(context)
            used_bedrock = bool(bedrock_answer)
            answer = bedrock_answer or deterministic_household_answer(context)
        except Exception:
            answer = deterministic_household_answer(context)
        interaction = save_household_assistant_interaction(
            str(account_number), question, target_date, answer, used_bedrock,
            int(actor["user"]["id"]) if actor.get("kind") == "customer" else None,
        )
        return jsonify({"answer": answer, "date": target_date, "estimate": context.get("estimate"), "bedrock": used_bedrock, "interaction": interaction})

    @app.get("/api/household-assistant/history")
    def api_household_assistant_history():
        if not household_guide_enabled():
            return jsonify({"error": "The Household Guide is not available."}), 404
        actor = require_account_actor(request.args.get("account_number"), api=True)
        if not isinstance(actor, dict):
            return actor
        return jsonify({"interactions": list_household_assistant_interactions(request.args.get("account_number"))})

    @app.post("/api/analyze")
    def api_analyze():
        ensure_data_dirs()
        payload = {}
        if request.is_json:
            payload = request.get_json(silent=True) or {}
            if not isinstance(payload, dict):
                return jsonify({"error": "Send a JSON object."}), 400
            try:
                settings = parse_settings(payload)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            account_number = payload.get("account_number")
            display_name = payload.get("display_name")
            energy_company = payload.get("energy_company")
            baseline_date = payload.get("baseline_date")
        else:
            try:
                settings = parse_settings(request.form)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            account_number = request.form.get("account_number")
            display_name = request.form.get("display_name")
            energy_company = request.form.get("energy_company")
            baseline_date = request.form.get("baseline_date")

        actor = require_account_actor(account_number, api=True, write=True)
        if not isinstance(actor, dict):
            return actor
        if not account_has_active_data_authorization(account_number):
            return jsonify({"error": "Customer data permission is required before new history can be added."}), 403
        existing_account = find_account(account_number)
        existing_profile = None if existing_account is None else load_household_profile(account_number)
        profile_source = payload if request.is_json else request.form
        try:
            energy_company = resolve_energy_company_for_form(
                profile_source,
                existing_account=existing_account,
                existing_profile=existing_profile,
                require_zip=existing_account is None,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if not request.is_json:
            input_path = save_uploaded_file(request.files.get("xml_file"))

        if request.is_json:
            mounted_name = payload.get("input_file")
            if mounted_name and actor.get("kind") != "staff":
                return jsonify({"error": "Upload the usage history file to add it to this account."}), 403
            if mounted_name:
                input_path = resolve_input_file(mounted_name)
                import_result = import_interval_file_to_db(
                    input_path,
                    account_number=account_number,
                    display_name=display_name,
                    energy_company=energy_company,
                    baseline_date=baseline_date,
                )
            else:
                import_result = None
        else:
            import_result = import_interval_file_to_db(
                input_path,
                account_number=account_number,
                display_name=display_name,
                energy_company=energy_company,
                baseline_date=baseline_date,
            )

        account = save_account_profile(
            account_number,
            display_name=display_name,
            energy_company=energy_company,
            baseline_date=baseline_date,
        )
        if has_household_profile_fields(profile_source):
            save_household_profile(account["account_number"], profile_source)
        df, summary, baseline, alert_events = analyze_history_store(
            account_number=account["account_number"],
            tz_name=settings["tz"],
            night_start_str=settings["night_start"],
            night_end_str=settings["night_end"],
            min_night_kw=settings["min_night_kw"],
            night_multiplier=settings["night_multiplier"],
            baseline_date=account.get("baseline_date"),
        )
        report_path = build_output_path(Path("combined-history.xml"))
        # Keep upload/import synchronous only for local meter data. Historical
        # weather is fetched on demand by the selected-day detail endpoint.
        weather_contexts = {}
        report_summary = attach_weather_context_to_summary(summary, weather_contexts)
        report_summary.to_csv(report_path, index=True)
        visible_accounts = list_accounts()
        if actor["kind"] == "customer":
            visible_accounts = list_customer_account_page(str(actor["user"]["email"]))["accounts"]
        analysis = build_report_context(
            "Customer history",
            df,
            report_summary,
            alert_events,
            baseline,
            report_path,
            settings,
            account=account,
            accounts=visible_accounts,
            household_profile=load_household_profile(account["account_number"]),
            load_items=list_load_items(account["account_number"]),
            account_notes=list_account_notes(
                account["account_number"],
                {"kind": "customer", "user": actor["user"]},
            )
            if actor["kind"] == "customer"
            else list_account_notes(account["account_number"]),
            imported_files_count=count_imported_files(account["account_number"]),
            weather_contexts=weather_contexts,
        )
        json_report_path = save_json_report(report_path, analysis)
        register_report_artifacts(account["account_number"], [report_path, json_report_path])
        record_actor_event(
            actor,
            "history.imported_and_analyzed",
            account_number=account["account_number"],
            target_type="imported_history",
            target_id=report_path.name,
            metadata={"interval_rows": int(len(df)), "flagged_days": int(report_summary["suspicious"].sum())},
        )
        return jsonify(analysis)

    @app.post("/account")
    def save_account():
        requested_account_number = clean_account_number(request.form.get("account_number"))
        current_account_number = clean_account_number(request.form.get("original_account_number") or request.form.get("account_number"))
        actor = require_account_actor(current_account_number, write=True)
        if not isinstance(actor, dict):
            return actor
        try:
            existing_account = find_account(current_account_number)
            existing_profile = None if existing_account is None else load_household_profile(current_account_number)
            energy_company = resolve_energy_company_for_form(
                request.form,
                existing_account=existing_account,
                existing_profile=existing_profile,
                require_zip=existing_account is None,
            )
            account = save_account_profile(
                requested_account_number,
                display_name=request.form.get("display_name"),
                energy_company=energy_company,
                baseline_date=request.form.get("baseline_date"),
                meter_value=request.form.get("meter_value"),
                current_account_number=current_account_number,
            )
            save_household_profile(account["account_number"], request.form)
            record_actor_event(
                actor,
                "account.profile_updated",
                account_number=account["account_number"],
                target_type="account",
                target_id=account["account_number"],
                metadata={"energy_company": str(account.get("energy_company") or "")},
            )
        except Exception as exc:
            flash(user_facing_error_message(exc))
            return redirect_back_or_account(current_account_number)

        if normalize_account_number(requested_account_number) != normalize_account_number(current_account_number):
            return actor_redirect(account["account_number"])
        return redirect_back_or_account(account["account_number"])

    @app.post("/account-access")
    def create_account_access():
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        account_number = request.form.get("account_number")
        try:
            access = add_account_access_email(
                account_number,
                request.form.get("email", ""),
                full_name=request.form.get("full_name"),
                access_level=request.form.get("access_level", "Viewer"),
            )
            record_actor_event(
                {"kind": "staff", "user": staff_user},
                "account.access_granted",
                account_number=account_number,
                target_type="account_access",
                target_id=access["id"],
                metadata={"access_level": str(access["access_level"])},
            )
        except Exception as exc:
            flash(user_facing_error_message(exc))
        return redirect_back_or_account(account_number)

    @app.post("/customer/account-access")
    def customer_create_account_access():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        account_number = request.form.get("account_number")
        manager_access = get_customer_account_access(str(customer_user["email"]), account_number)
        if manager_access is None or manager_access["access_level"] != "Manager":
            return "Manager access is required to change who can access this account.", 403
        try:
            access = add_account_access_email(
                account_number,
                request.form.get("email", ""),
                full_name=request.form.get("full_name"),
                access_level=request.form.get("access_level", "Viewer"),
            )
            record_audit_event(
                "account.access_granted",
                actor_type="customer",
                actor_id=int(customer_user["id"]),
                account_number=account_number,
                target_type="account_access",
                target_id=access["id"],
                metadata={"access_level": str(access["access_level"])},
            )
            try:
                send_account_access_email(
                    access,
                    added_by=str(customer_user.get("full_name") or customer_user["email"]),
                    account_number=str(account_number),
                    base_url=build_public_base_url(request.url_root),
                )
                flash("Account access was added. We emailed them how to sign in.")
            except Exception as exc:
                log_handled_exception("account.access_email_failed", exc)
                flash("Account access was added, but the email to them did not send. Let them know to sign in with that address.")
        except Exception as exc:
            flash(user_facing_error_message(exc))
        return redirect_back_or_account(account_number)

    @app.post("/account-access/<int:access_id>/delete")
    def remove_account_access(access_id: int):
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        account_number = request.form.get("account_number")
        removal = delete_account_access_email(account_number, access_id)
        record_actor_event(
            {"kind": "staff", "user": staff_user},
            "account.access_revoked",
            account_number=account_number,
            target_type="account_access",
            target_id=access_id,
            metadata={
                "authorization_count": len(removal["authorization_ids"]),
                "credentials_cleared": bool(removal["credentials_cleared"]),
            },
        )
        if removal["authorization_ids"]:
            record_actor_event(
                {"kind": "staff", "user": staff_user},
                "utility.authorization_revoked",
                account_number=account_number,
                target_type="account_access",
                target_id=access_id,
                metadata={
                    "reason": "account_access_removed",
                    "authorization_ids": removal["authorization_ids"],
                },
            )
        return redirect_back_or_account(account_number)

    @app.post("/customer/account-access/<int:access_id>/delete")
    def customer_remove_account_access(access_id: int):
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        account_number = request.form.get("account_number")
        manager_access = get_customer_account_access(str(customer_user["email"]), account_number)
        if manager_access is None or manager_access["access_level"] != "Manager":
            return "Manager access is required to change who can access this account.", 403
        try:
            access_rows = list_account_access_emails(account_number)
            target = next((item for item in access_rows if int(item["id"]) == int(access_id)), None)
            if target is None:
                raise ValueError("That account access record could not be found.")
            if clean_email(str(target["email"])) == clean_email(str(customer_user["email"])):
                raise ValueError("You cannot remove your own account access here.")
            removal = delete_account_access_email(account_number, access_id)
            record_audit_event(
                "account.access_revoked",
                actor_type="customer",
                actor_id=int(customer_user["id"]),
                account_number=account_number,
                target_type="account_access",
                target_id=access_id,
                metadata={
                    "authorization_count": len(removal["authorization_ids"]),
                    "credentials_cleared": bool(removal["credentials_cleared"]),
                },
            )
            flash("Account access was removed.")
        except Exception as exc:
            flash(user_facing_error_message(exc))
        return redirect_back_or_account(account_number)

    @app.post("/account/data-authorization")
    def grant_data_authorization():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        account_number = request.form.get("account_number")
        access = get_customer_account_access(str(customer_user["email"]), account_number)
        if access is None or access["access_level"] != "Manager":
            return "Manager access is required to change data permission for this account.", 403
        try:
            if not form_checkbox_checked(request.form.get("confirm_data_authorization")):
                raise ValueError("Confirm the data permission before authorizing access.")
            authorization = grant_account_data_authorization(
                account_number,
                int(customer_user["id"]),
                remote_hash=request_remote_hash(),
                user_agent_hash=request_user_agent_hash(),
            )
            record_audit_event(
                "utility.authorization_granted",
                actor_type="customer",
                actor_id=int(customer_user["id"]),
                account_number=account_number,
                target_type="account_data_authorization",
                target_id=authorization["id"],
                metadata={"authorization_version": str(authorization["authorization_version"])},
            )
            flash("Permission to use this account's utility data is active.")
        except Exception as exc:
            flash(user_facing_error_message(exc))
        return redirect_back_or_account(account_number)

    @app.post("/account/data-authorization/revoke")
    def revoke_data_authorization():
        customer_user = require_customer_user()
        if not isinstance(customer_user, dict):
            return customer_user
        account_number = request.form.get("account_number")
        access = get_customer_account_access(str(customer_user["email"]), account_number)
        if access is None or access["access_level"] != "Manager":
            return "Manager access is required to change data permission for this account.", 403
        try:
            authorization = revoke_account_data_authorization(
                account_number,
                int(customer_user["id"]),
            )
            record_audit_event(
                "utility.authorization_revoked",
                actor_type="customer",
                actor_id=int(customer_user["id"]),
                account_number=account_number,
                target_type="account_data_authorization",
                target_id=authorization["id"],
                metadata={"authorization_version": str(authorization["authorization_version"])},
            )
            flash("Permission was withdrawn. Saved utility access details were removed.")
        except Exception as exc:
            flash(user_facing_error_message(exc))
        return redirect_back_or_account(account_number)

    @app.post("/utility-connection/duke/start")
    def start_duke_connection():
        account_number = request.form.get("account_number")
        actor = require_account_actor(account_number, write=True)
        if not isinstance(actor, dict):
            return actor
        try:
            account = find_account(account_number)
            if account is None or "duke" not in str(account.get("energy_company") or "").lower():
                raise ValueError("Select a Duke Energy account before starting Duke sign-in.")
            if not account_has_active_data_authorization(account_number):
                raise ValueError("Customer authorization is required before connecting Duke.")
            existing_url = reusable_duke_authorization_url(session.get(DUKE_OAUTH_PENDING_SESSION_KEY), str(account["account_number"]))
            if existing_url:
                return redirect(existing_url)
            flow = build_duke_authorization_flow()
            return_to = (request.form.get("return_to") or "").strip()
            if not is_safe_local_path(return_to):
                return_to = ""
            session[DUKE_OAUTH_PENDING_SESSION_KEY] = {
                "account_number": str(account["account_number"]),
                "code_verifier": flow["code_verifier"],
                "state": flow["state"],
                "authorization_url": flow["authorization_url"],
                "started_at": timestamp_now(),
                "return_to": return_to,
            }
            record_actor_event(
                actor,
                "utility.duke_connection_started",
                account_number=account_number,
                target_type="utility_connection",
                metadata={"access_method": DUKE_OAUTH_ACCESS_METHOD},
            )
            return redirect(flow["authorization_url"])
        except Exception as exc:
            flash(user_facing_error_message(exc))
            return redirect_back_or_account(account_number)

    @app.post("/utility-connection/duke/complete")
    def complete_duke_connection():
        account_number = request.form.get("account_number")
        actor = require_account_actor(account_number, write=True)
        if not isinstance(actor, dict):
            return actor
        stage = "validation"
        try:
            account = find_account(account_number)
            if account is None or "duke" not in str(account.get("energy_company") or "").lower():
                raise ValueError("Select a Duke Energy account before connecting Duke.")
            if not account_has_active_data_authorization(account_number):
                raise ValueError("Customer authorization is required before connecting Duke.")
            pending = session.get(DUKE_OAUTH_PENDING_SESSION_KEY)
            if not isinstance(pending, dict):
                raise ValueError("Start Duke sign-in again before entering the one-time code.")
            if normalize_account_number(str(pending.get("account_number") or "")) != normalize_account_number(account_number):
                raise ValueError("The Duke sign-in was started for a different account. Start again.")
            try:
                expired = datetime.fromisoformat(str(pending.get("started_at") or "")) + timedelta(
                    minutes=DUKE_OAUTH_EXPIRY_MINUTES
                ) <= datetime.now()
            except ValueError:
                expired = True
            if expired:
                session.pop(DUKE_OAUTH_PENDING_SESSION_KEY, None)
                raise ValueError("The Duke sign-in code has expired. Start Duke sign-in again.")
            authorization_code = (request.form.get("authorization_code") or "").strip()
            if not 8 <= len(authorization_code) <= 4096:
                raise ValueError("Paste the complete one-time code shown by the Duke helper.")
            stage = "duke_exchange"
            completed = exchange_duke_authorization_code(
                authorization_code,
                str(pending.get("code_verifier") or ""),
                str(account["account_number"]),
            )
            stage = "save_connection"
            connection = save_duke_oauth_connection(
                account_number,
                str(completed["secret_payload"]),
                str(completed["duke_account_number"]),
            )
            session.pop(DUKE_OAUTH_PENDING_SESSION_KEY, None)
            record_actor_event(
                actor,
                "utility.duke_connection_completed",
                account_number=account_number,
                target_type="utility_connection",
                target_id=connection["id"],
                metadata={
                    "access_method": DUKE_OAUTH_ACCESS_METHOD,
                    "meter_count": int(completed["meter_count"]),
                },
            )
            flash("Duke is connected. Use Sync now for an immediate refresh; daily updates will continue automatically.")
        except Exception as exc:
            session.pop(DUKE_OAUTH_PENDING_SESSION_KEY, None)
            emit_application_log(
                "utility.duke_connection_completion_failed",
                request_id=str(getattr(g, "request_id", "")),
                stage=stage,
                error_type=type(exc).__name__,
            )
            if isinstance(exc, ValueError):
                flash(user_facing_error_message(exc))
            elif stage == "duke_exchange":
                flash("Duke could not complete this connection. Start Duke sign-in again and use the newest one-time code.")
            else:
                flash("Home Energy Watch could not save the Duke connection. Please try again.")
        return redirect_back_or_account(account_number)

    @app.post("/utility-connection")
    def save_connection():
        account_number = request.form.get("account_number")
        actor = require_account_actor(account_number, write=True)
        if not isinstance(actor, dict):
            return actor
        try:
            account = find_account(account_number)
            if account is None or not account.get("energy_company"):
                raise ValueError("Add the service ZIP code before saving a utility connection.")
            if not account_has_active_data_authorization(account_number):
                raise ValueError("Customer authorization is required before saving a utility connection.")
            connection_form = request.form.to_dict(flat=True)
            connection_form["provider_name"] = str(account["energy_company"])
            connection = save_utility_connection(account_number, connection_form)
            record_actor_event(
                actor,
                "utility.connection_saved",
                account_number=account_number,
                target_type="utility_connection",
                target_id=connection["id"],
                metadata={"access_method": str(connection["access_method"])},
            )
        except Exception as exc:
            flash(user_facing_error_message(exc))
        return redirect_back_or_account(account_number)

    @app.post("/utility-connection/<int:connection_id>/delete")
    def remove_connection(connection_id: int):
        account_number = request.form.get("account_number")
        actor = require_account_actor(account_number, write=True)
        if not isinstance(actor, dict):
            return actor
        delete_utility_connection(account_number, connection_id)
        record_actor_event(
            actor,
            "utility.connection_deleted",
            account_number=account_number,
            target_type="utility_connection",
            target_id=connection_id,
        )
        return redirect_back_or_account(account_number)

    @app.post("/utility-connection/<int:connection_id>/sync")
    def sync_connection(connection_id: int):
        account_number = request.form.get("account_number")
        actor = require_account_actor(account_number, write=True)
        if not isinstance(actor, dict):
            return actor
        try:
            sync_utility_connection(account_number, connection_id)
            record_actor_event(
                actor,
                "utility.connection_synced",
                account_number=account_number,
                target_type="utility_connection",
                target_id=connection_id,
            )
            flash("Utility history synced.")
        except Exception as exc:
            record_actor_event(
                actor,
                "utility.connection_sync_failed",
                account_number=account_number,
                target_type="utility_connection",
                target_id=connection_id,
                metadata={"error_type": type(exc).__name__},
            )
            flash(user_facing_error_message(exc))
        return redirect_back_or_account(account_number)

    @app.post("/load-items")
    def create_load_item():
        account_number = request.form.get("account_number")
        actor = require_account_actor(account_number, write=True)
        if not isinstance(actor, dict):
            return actor
        try:
            item = add_load_item(
                account_number=account_number,
                label=request.form.get("label", ""),
                quantity=request.form.get("quantity", "1"),
                watts_each=request.form.get("watts_each", ""),
                include_when_off=bool(request.form.get("include_when_off")),
                notes=request.form.get("notes"),
                usage=equipment_use.clean(request.form),
            )
            record_actor_event(
                actor,
                "inventory.item_saved",
                account_number=account_number,
                target_type="load_item",
                target_id=item["id"],
                metadata={"quantity": int(item["quantity"]), "watts_each": float(item["watts_each"])},
            )
        except Exception as exc:
            flash(user_facing_error_message(exc))
        return redirect_back_or_account(account_number)

    @app.post("/load-items/<int:item_id>/usage")
    def save_load_item_usage(item_id: int):
        """Say how one item on the list runs."""
        account_number = request.form.get("account_number")
        actor = require_account_actor(account_number, write=True)
        if not isinstance(actor, dict):
            return actor
        try:
            item = set_load_item_usage(account_number, item_id, equipment_use.clean(request.form))
            record_actor_event(
                actor,
                "inventory.item_usage_saved",
                account_number=account_number,
                target_type="load_item",
                target_id=item["id"],
                metadata={"usage_kind": item["usage_kind"] or "", "run_hours": item["run_hours"]},
            )
            flash(f"Saved how the {item['label']} runs.")
        except Exception as exc:
            flash(user_facing_error_message(exc))
        return redirect_back_or_account(account_number)

    @app.post("/load-items/<int:item_id>/delete")
    def remove_load_item(item_id: int):
        account_number = request.form.get("account_number")
        actor = require_account_actor(account_number, write=True)
        if not isinstance(actor, dict):
            return actor
        delete_load_item(account_number, item_id)
        record_actor_event(
            actor,
            "inventory.item_deleted",
            account_number=account_number,
            target_type="load_item",
            target_id=item_id,
        )
        return redirect_back_or_account(account_number)

    @app.get("/analyze")
    def analyze_page():
        account_number = request.args.get("account_number")
        if current_customer_user() is not None and current_staff_user() is None:
            return redirect(url_for("customer_dashboard", account_number=normalize_account_number(account_number)))
        staff_user = require_staff_user()
        if not isinstance(staff_user, dict):
            return staff_user
        return redirect(url_for("index", account_number=normalize_account_number(account_number)))

    def history_upload_page(actor: dict[str, object] | None, account_number: str | None) -> str:
        customer = actor is not None and actor["kind"] == "customer"
        return url_for("customer_history_page" if customer else "history_page", account_number=normalize_account_number(account_number))

    def history_import_state(job: dict[str, object]) -> dict[str, object]:
        """A job as a page or a script may see it: counts and a sentence, with the links that go with it."""
        state = history_import.view(job)
        state["url"] = url_for("import_job_page", public_id=state["id"])
        state["status_url"] = url_for("import_job_status", public_id=state["id"])
        state["advance_url"] = url_for("import_job_advance", public_id=state["id"])
        # Whether a process of its own carries the import, so the page knows to watch rather than push.
        state["background"] = history_import.runner_enabled()
        return state

    def history_import_for_request(public_id: str, *, api: bool, write: bool = False):
        job = history_import.find_job(sys.modules[__name__], public_id)
        if job is None:
            if api:
                return jsonify({"error": "That import was not found."}), 404
            abort(404)
        # The job belongs to one home. Whoever asks must be allowed on that home.
        actor = require_account_actor(str(job["account_number"]), api=api, write=write)
        if not isinstance(actor, dict):
            return actor
        return job, actor

    def start_history_import():
        """Take an uploaded usage file and answer at once. The file is read and added in stages afterwards."""
        ensure_data_dirs()
        account_number = request.form.get("account_number")
        display_name = request.form.get("display_name")
        baseline_date = request.form.get("baseline_date")
        wants_json = request.headers.get("Accept", "").startswith("application/json")
        actor = require_account_actor(account_number, api=wants_json, write=True)
        if not isinstance(actor, dict):
            return actor
        try:
            if not account_has_active_data_authorization(account_number) and not customer_can_manage_own_history_without_data_permission(
                account_number,
                actor["user"] if actor["kind"] == "customer" else None,
            ):
                raise ValueError("Customer data permission is required before new history can be added.")
            existing_account = find_account(account_number)
            existing_profile = None if existing_account is None else load_household_profile(account_number)
            energy_company = resolve_energy_company_for_form(
                request.form,
                existing_account=existing_account,
                existing_profile=existing_profile,
                require_zip=existing_account is None,
            )
            uploaded = request.files.get("xml_file")
            input_path = save_uploaded_file(uploaded)
            account = save_account_profile(
                account_number,
                display_name=display_name,
                energy_company=energy_company,
                baseline_date=baseline_date,
            )
            job, created = history_import.create_job(
                sys.modules[__name__],
                account=account,
                actor=actor,
                path=input_path,
                file_name=secure_filename(uploaded.filename) or "usage file",
            )
        except Exception as exc:
            message = user_facing_error_message(exc)
            if wants_json:
                return jsonify({"error": message}), 400
            flash(message)
            return redirect(history_upload_page(actor, account_number))
        if created:
            # From here the import no longer depends on this request, or on any page staying open.
            history_import.start_runner(sys.modules[__name__], str(job["public_id"]))
            record_actor_event(
                actor,
                "history.upload_received",
                account_number=account["account_number"],
                target_type="history_import",
                target_id=job["public_id"],
                metadata={"file_bytes": int(job["file_bytes"])},
            )
        if wants_json:
            return jsonify(history_import_state(job)), 202
        return redirect(url_for("import_job_page", public_id=job["public_id"]))

    @app.post("/imports")
    def start_import():
        return start_history_import()

    @app.post("/analyze")
    def analyze():
        # The older address for the same upload. It no longer analyses anything before answering.
        return start_history_import()

    @app.get("/imports/<public_id>")
    def import_job_page(public_id: str):
        found = history_import_for_request(public_id, api=False)
        if not isinstance(found, tuple) or not isinstance(found[0], dict):
            return found
        job, actor = found
        account = find_account(str(job["account_number"]))
        if account is None:
            abort(404)
        if normalize_account_number(request.args.get("account_number")) != account["account_number"]:
            # Keep the home in the address so the menu and the home chooser show the right one.
            return redirect(url_for("import_job_page", public_id=public_id, account_number=account["account_number"]))
        customer_mode = actor["kind"] == "customer"
        can_continue = actor["kind"] == "staff" and actor["user"]["role"] != "Commissioner"
        if customer_mode:
            can_continue = actor["account_access"]["access_level"] == "Manager"
        return render_template(
            "import_job.html",
            job=history_import_state(job),
            can_continue=can_continue,
            account=account,
            active_account_number=account["account_number"],
            household_profile=load_household_profile(account["account_number"]),
            customer_mode=customer_mode,
            upload_url=history_upload_page(actor, account["account_number"]),
            days_url=url_for("customer_days_page" if customer_mode else "days_page", account_number=account["account_number"]),
            home_url=url_for("customer_dashboard" if customer_mode else "index", account_number=account["account_number"]),
            page_title="Adding your file",
        )

    @app.get("/imports/<public_id>/status")
    def import_job_status(public_id: str):
        found = history_import_for_request(public_id, api=True)
        if not isinstance(found, tuple) or not isinstance(found[0], dict):
            return found
        return jsonify(history_import_state(found[0]))

    @app.post("/imports/<public_id>/advance")
    def import_job_advance(public_id: str):
        wants_json = request.headers.get("Accept", "").startswith("application/json")
        found = history_import_for_request(public_id, api=wants_json, write=True)
        if not isinstance(found, tuple) or not isinstance(found[0], dict):
            return found
        job, actor = found
        # The import runs in its own process. Start one if none is at work on this job; do the work
        # here only if that is not possible.
        at_work = history_import.view(job)["working"]
        if job["status"] in history_import.ACTIVE and not at_work and not history_import.start_runner(sys.modules[__name__], public_id):
            history_import.advance(sys.modules[__name__], public_id)
        if wants_json:
            return jsonify(history_import_state(history_import.find_job(sys.modules[__name__], public_id)))
        return redirect(url_for("import_job_page", public_id=public_id, account_number=str(job["account_number"])))

    @app.post("/history-report")
    def build_history_report():
        """Work out the report for everything saved on a home and offer it as files.

        This used to happen inside every upload. It is its own action now: adding a file is finished
        before this is asked for, and a problem here cannot make an upload look as if it failed.
        """
        ensure_data_dirs()
        account_number = request.form.get("account_number")
        actor = require_account_actor(account_number, write=True)
        if not isinstance(actor, dict):
            return actor
        account = find_account(account_number)
        if account is None:
            abort(404)
        try:
            settings = alert_rules.for_account(sys.modules[__name__], account["account_number"], request.form)
            df, summary, baseline, alert_events = analyze_history_store(
                account_number=account["account_number"],
                tz_name=settings["tz"],
                night_start_str=settings["night_start"],
                night_end_str=settings["night_end"],
                min_night_kw=settings["min_night_kw"],
                night_multiplier=settings["night_multiplier"],
                baseline_date=account.get("baseline_date"),
            )
            report_path = build_output_path(Path("combined-history.xml"))
            # Weather is fetched when a day is opened, not here.
            weather_contexts = {}
            report_summary = attach_weather_context_to_summary(summary, weather_contexts)
            report_summary.to_csv(report_path, index=True)
        except Exception as exc:
            flash(user_facing_error_message(exc))
            return redirect(history_upload_page(actor, account["account_number"]))

        customer_mode = actor["kind"] == "customer"
        analysis = build_report_context(
            "Customer history",
            df,
            report_summary,
            alert_events,
            baseline,
            report_path,
            settings,
            account=account,
            accounts=list_accounts(),
            household_profile=load_household_profile(account["account_number"]),
            load_items=list_load_items(account["account_number"]),
            account_notes=list_account_notes(account["account_number"], {"kind": "customer", "user": actor["user"]})
            if customer_mode
            else list_account_notes(account["account_number"]),
            imported_files_count=count_imported_files(account["account_number"]),
            weather_contexts=weather_contexts,
        )
        account_page = list_account_page()
        rendered_accounts = list_accounts()
        if customer_mode:
            account_page = list_customer_account_page(str(actor["user"]["email"]))
            rendered_accounts = account_page["accounts"]
            analysis["accounts"] = rendered_accounts
        json_report_path = save_json_report(report_path, analysis)
        register_report_artifacts(account["account_number"], [report_path, json_report_path])
        record_actor_event(
            actor,
            "history.report_built",
            account_number=account["account_number"],
            target_type="history_report",
            target_id=report_path.name,
            metadata={"interval_rows": int(len(df)), "flagged_days": int(report_summary["suspicious"].sum())},
        )
        return render_template(
            "report.html",
            analysis=analysis,
            defaults=settings,
            account=account,
            accounts=rendered_accounts,
            account_page=account_page,
            household_profile=load_household_profile(account["account_number"]),
            load_items=list_load_items(account["account_number"]),
            load_summary=build_load_inventory_summary(list_load_items(account["account_number"])),
            account_access=list_account_access_emails(account["account_number"]),
            utility_connections=list_utility_connections(account["account_number"]),
            data_authorizations=list_account_data_authorizations(account["account_number"]),
            has_active_data_authorization=account_has_active_data_authorization(account["account_number"]),
            staff_team=[] if customer_mode else visible_staff_team(actor["user"]),
            latest_invite_url=None if actor["kind"] in {"customer", "commission"} else consume_latest_invite_url(),
            customer_mode=customer_mode,
            page_title="Your energy history" if customer_mode else "Commission Review",
        )

    national_grid.register_routes(app, sys.modules[__name__], current_customer_user)
    xcel.register_routes(app, sys.modules[__name__], current_customer_user)
    coned_oru.register_routes(app, sys.modules[__name__], current_customer_user)
    utility_onboarding.register_routes(app, sys.modules[__name__], require_staff_user)
    utility_requirements.register_routes(app, sys.modules[__name__], require_staff_user)
    from security_checklist import register as register_security_checklist
    register_security_checklist(app, get_db_connection, require_commissioner, get_staff_commission_access, record_audit_event, lambda: OUTPUT_DIR / ".security" / "monitoring.json")

    return app


web_app = create_web_app()


def print_scheduled_utility_sync_report(summary: dict[str, object]) -> None:
    total = int(summary["total"])
    succeeded = int(summary["succeeded"])
    failed = int(summary["failed"])
    print(f"Utility sync: {succeeded}/{total} succeeded, {failed} failed")
    for connection in summary["connections"]:
        account_number = connection["account_number"]
        label = f"{account_number} {connection['provider_name']} - {connection['connection_label']}"
        if connection["success"]:
            interval_count = int(connection.get("interval_count") or 0)
            print(f"[ok] {label}: imported {interval_count} intervals")
        else:
            print(f"[failed] {label}: {connection['error']}")


def print_promotion_code_report(summary: dict[str, object]) -> None:
    print(f"Promotion code: {summary['promotion_code']}")
    print(f"Promotion code ID: {summary['promotion_code_id']}")
    print(f"Active: {summary['active']}")
    print(f"Mode: {summary['mode']}")
    print(f"Discount percentage: {summary['discount_percentage']}")
    print(f"Redemption limit: {summary['redemption_limit']}")
    print(f"Redemptions used: {summary['redemptions_used']}")
    print(f"Expiration: {summary['expiration'] or 'none'}")


def main() -> None:
    parser = build_cli_parser()
    args = parser.parse_args()

    if args.serve:
        ensure_data_dirs()
        web_app.run(host=args.host, port=args.port, debug=False)
        return

    if args.audit_chain_report:
        print(json.dumps(audit_repair.chain_report(sys.modules[__name__]), indent=2, sort_keys=True, default=str))
        return

    if args.audit_mark_removals:
        try:
            result = audit_repair.mark_removals(sys.modules[__name__], args.audit_mark_removals,
                                                confirm=args.confirm_audit_removals)
        except Exception as exc:
            print(f"Audit removal markers refused: {exc}", file=sys.stderr)
            sys.exit(1)
        print(json.dumps(result, sort_keys=True))
        if not args.confirm_audit_removals:
            print("Dry run only. Nothing was written. Add --confirm-audit-removals to write.")
        return

    if args.xcel_check_service:
        try:
            print(json.dumps(xcel.check_service(), indent=2, sort_keys=True))
        except Exception as exc:
            print(f"Xcel service check failed: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if args.xcel_process_queue:
        print(json.dumps(xcel.process_fetch_queue(sys.modules[__name__])))
        return

    if args.run_import:
        ensure_data_dirs()
        state = history_import.run_to_end(sys.modules[__name__], args.run_import, step_seconds=history_import.RUNNER_STEP_SECONDS)
        if state is None:
            print(f"Import {args.run_import} was not found.", file=sys.stderr)
            sys.exit(1)
        print(json.dumps({"event": "history_import.finished", "import": args.run_import, "status": state["status"],
                          "readings": state["total"], "added": state["added"], "already_saved": state["present"]}))
        return

    if args.finish_imports:
        # For an operator: uploads normally move forward from the page that shows them.
        ensure_data_dirs()
        for public_id in history_import.unfinished(sys.modules[__name__]):
            state = history_import.run_to_end(sys.modules[__name__], public_id)
            print(f"{public_id}: {state['status']} - {state['message']}")
        return

    if args.send_usage_alerts:
        try:
            ensure_data_dirs()
            alert_result = usage_alerts.run(sys.modules[__name__])
        except Exception as exc:
            print(f"Error sending usage alerts: {exc}", file=sys.stderr)
            sys.exit(1)
        print(json.dumps(alert_result, sort_keys=True))
        if alert_result["failed"]:
            sys.exit(1)
        return

    if args.finish_paid_signups:
        try:
            ensure_data_dirs()
            signup_result = signup_recovery.reconcile(sys.modules[__name__])
        except Exception as exc:
            print(f"Error finishing paid sign-ups: {exc}", file=sys.stderr)
            sys.exit(1)
        print(json.dumps(signup_result, sort_keys=True))
        if signup_result["failed"]:
            sys.exit(1)
        return

    if args.send_affiliate_statements:
        try:
            ensure_data_dirs()
            statement_result = send_affiliate_statements(args.statement_month)
        except Exception as exc:
            print(f"Error sending affiliate statements: {exc}", file=sys.stderr)
            sys.exit(1)
        print(json.dumps(statement_result, sort_keys=True))
        if statement_result["failed"]:
            sys.exit(1)
        return

    if args.sync_utilities:
        try:
            if not args.account_number:
                xcel.process_fetch_queue(sys.modules[__name__])  # Notification fetches first.
            sync_summary = run_scheduled_utility_sync(account_number=args.account_number)
        except Exception as exc:
            print(f"Error syncing utilities: {exc}", file=sys.stderr)
            sys.exit(1)
        print_scheduled_utility_sync_report(sync_summary)
        if sync_summary["failed"]:
            sys.exit(1)
        return

    if args.reseal_secrets:
        try:
            reseal_summary = reseal_all_secrets()
        except Exception as exc:
            print(f"Error resealing secrets: {type(exc).__name__}", file=sys.stderr)
            sys.exit(1)
        print(f"Resealed secrets: {reseal_summary['resealed']}")
        print(f"Unreadable secrets: {reseal_summary['failed']}")
        if reseal_summary["failed"]:
            sys.exit(1)
        return

    if args.list_accounts:
        for item in account_cleanup.list_accounts_for_review(sys.modules[__name__]):
            print(json.dumps(item, sort_keys=True))
        return

    if args.placeholder_account_report:
        with get_db_connection() as conn:
            placeholder = account_cleanup.placeholder_report(sys.modules[__name__], conn)
        print(json.dumps(placeholder or {"account_number": LEGACY_ACCOUNT_NUMBER, "present": False}, sort_keys=True))
        return

    if args.purge_accounts or args.purge_all_except is not None:
        try:
            if args.purge_all_except is not None:
                purge_summary = account_cleanup.purge_all_except(
                    sys.modules[__name__], args.purge_all_except, keep_emails=args.keep_email, confirm=args.confirm_purge
                )
            else:
                purge_summary = account_cleanup.purge_accounts(
                    sys.modules[__name__], args.purge_accounts, confirm=args.confirm_purge
                )
        except Exception as exc:
            print(f"Error purging accounts: {exc}", file=sys.stderr)
            sys.exit(1)
        print(json.dumps(purge_summary, sort_keys=True))
        if not args.confirm_purge:
            print("Dry run only. Nothing was deleted. Add --confirm-purge to delete.")
        return

    if args.ensure_owner_free_play_code:
        try:
            promotion_summary = ensure_owner_free_play_promotion_code(
                code=args.promotion_code,
                max_redemptions=args.promotion_max_redemptions,
                valid_days=args.promotion_valid_days,
            )
        except Exception as exc:
            print(f"Error ensuring promotion code: {exc}", file=sys.stderr)
            sys.exit(1)
        print_promotion_code_report(promotion_summary)
        return

    if not args.input:
        parser.error("--input is required unless --serve, --sync-utilities, --reseal-secrets, or --ensure-owner-free-play-code is used")

    try:
        if args.compare_to:
            output_path = None if args.output == DEFAULT_CLI_OUTPUT else args.output
            comparison, report_path = analyze_interval_file_comparison(
                left_input_path=args.input,
                right_input_path=args.compare_to,
                output_path=output_path,
                tz_name=args.tz,
                night_start_str=args.night_start,
                night_end_str=args.night_end,
                min_night_kw=args.min_night_kw,
                night_multiplier=args.night_multiplier,
            )
            print_comparison_report(comparison, report_path)
            return

        summary, baseline, report_path = analyze_interval_file(
            input_path=args.input,
            output_path=args.output,
            tz_name=args.tz,
            night_start_str=args.night_start,
            night_end_str=args.night_end,
            min_night_kw=args.min_night_kw,
            night_multiplier=args.night_multiplier,
            account_number=args.account_number,
        )
    except Exception as exc:
        print(f"Error analyzing XML: {exc}", file=sys.stderr)
        sys.exit(1)

    print(f"Daily summary saved to: {report_path}")
    print_human_report(summary, baseline)


if __name__ == "__main__":
    main()
