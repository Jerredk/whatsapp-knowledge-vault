"""Google Sheets client construction. API calls happen at write time."""

from typing import Any

import gspread
from google.auth.exceptions import GoogleAuthError
from google.oauth2.service_account import Credentials

from app.exceptions import ConfigurationError

_SCOPES = ("https://www.googleapis.com/auth/spreadsheets",)


def build_sheets_client(info: dict[str, Any]) -> gspread.Client:
    """Build a gspread client from service-account info. This does not call Google."""
    try:
        credentials = Credentials.from_service_account_info(info, scopes=_SCOPES)
    except (ValueError, GoogleAuthError) as exc:
        raise ConfigurationError(
            "The Google service account JSON could not be loaded. "
            "Check GOOGLE_SERVICE_ACCOUNT_JSON_B64 or GOOGLE_SERVICE_ACCOUNT_JSON_PATH."
        ) from exc
    return gspread.authorize(credentials)
