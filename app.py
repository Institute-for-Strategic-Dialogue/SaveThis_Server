import os
import logging
from typing import Optional, Dict, Any, List, Tuple
from urllib.parse import quote

import requests
from flask import Flask, request, jsonify
from flask_cors import CORS
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)

# --- CORS ---
# In production, lock to your extension origin (chrome-extension://<id>).
extension_origin = os.getenv("EXTENSION_ORIGIN", "").strip()
if extension_origin:
    CORS(app, resources={r"/save-item": {"origins": [extension_origin]}})
else:
    # Dev-friendly: allow all
    CORS(app, resources={r"/save-item": {"origins": "*"}})

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# --- Config ---
AIRTABLE_PAT = os.getenv("AIRTABLE_PAT")
AIRTABLE_BASE_ID = os.getenv("AIRTABLE_BASE_ID")

ENABLE_AIRTABLE = os.getenv("ENABLE_AIRTABLE", "true").lower() == "true"
ENABLE_ARCHIVING = os.getenv("ENABLE_ARCHIVING", "true").lower() == "true"
ENABLE_UPSERT = os.getenv("ENABLE_UPSERT", "true").lower() == "true"

if ENABLE_AIRTABLE and (not AIRTABLE_PAT or not AIRTABLE_BASE_ID):
    raise RuntimeError("ENABLE_AIRTABLE=true requires AIRTABLE_PAT and AIRTABLE_BASE_ID")

AIRTABLE_API_ROOT = f"https://api.airtable.com/v0/{AIRTABLE_BASE_ID}" if AIRTABLE_BASE_ID else None

# --- Table names (exactly as in your base) ---
TBL_TERMS = "Terms"
TBL_URLS = "URLs"
TBL_PROFILES = "Social Media Profiles"
TBL_PROJECTS = "Projects"
TBL_TAGS = "Tags"
TBL_COUNTRIES = "Countries"
TBL_LANGUAGES = "Languages"

# --- Primary field names for lookup/create ---
PRIMARY_FIELD = {
    TBL_TERMS: "Term",
    TBL_URLS: "URL",
    TBL_PROFILES: "Profile Name",
    TBL_PROJECTS: "Project Name",
    TBL_TAGS: "Tag Name",
    TBL_COUNTRIES: "Country Name",
    TBL_LANGUAGES: "Language Name",
}

# --- Airtable helpers ---
def airtable_headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {AIRTABLE_PAT}",
        "Content-Type": "application/json",
    }

def airtable_table_url(table_name: str) -> str:
    # Table names with spaces must be URL-encoded
    return f"{AIRTABLE_API_ROOT}/{quote(table_name, safe='')}"

def airtable_request(method: str, url: str, **kwargs) -> requests.Response:
    kwargs.setdefault("headers", airtable_headers())
    kwargs.setdefault("timeout", 20)
    return requests.request(method, url, **kwargs)

def airtable_escape_formula_string(s: str) -> str:
    # Airtable formula strings use single quotes; escape embedded single quotes
    return s.replace("\\", "\\\\").replace("'", "\\'")

def airtable_find_by_primary(table: str, value: str) -> Optional[str]:
    """
    Find first record whose primary field equals `value`.
    Returns record ID or None.
    """
    if not ENABLE_AIRTABLE:
        return None

    field = PRIMARY_FIELD[table]
    safe_value = airtable_escape_formula_string(value)
    formula = f"{{{field}}} = '{safe_value}'"

    url = airtable_table_url(table)
    resp = airtable_request("GET", url, params={"filterByFormula": formula, "maxRecords": 1})
    resp.raise_for_status()
    data = resp.json()
    records = data.get("records", [])
    if records:
        return records[0].get("id")
    return None

def airtable_create(table: str, fields: Dict[str, Any]) -> str:
    """
    Create record. Returns record ID.
    """
    if not ENABLE_AIRTABLE:
        logger.info("[Airtable disabled] Would create in %s: %s", table, fields)
        return "disabled"

    url = airtable_table_url(table)
    resp = airtable_request("POST", url, json={"fields": fields})
    resp.raise_for_status()
    return resp.json()["id"]

def airtable_update(table: str, record_id: str, fields: Dict[str, Any]) -> str:
    """
    Patch record fields. Returns record ID.
    """
    if not ENABLE_AIRTABLE:
        logger.info("[Airtable disabled] Would update %s %s: %s", table, record_id, fields)
        return "disabled"

    url = f"{airtable_table_url(table)}/{record_id}"
    resp = airtable_request("PATCH", url, json={"fields": fields})
    resp.raise_for_status()
    return resp.json()["id"]

def airtable_get_or_create(table: str, primary_value: str) -> str:
    """
    Ensure linked record exists by primary field.
    Returns record ID.
    """
    if not primary_value:
        raise ValueError("Primary value cannot be empty")

    if ENABLE_UPSERT:
        existing = airtable_find_by_primary(table, primary_value)
        if existing:
            return existing

    field = PRIMARY_FIELD[table]
    return airtable_create(table, {field: primary_value})

def airtable_list_primary_values(table: str, max_records: int = 500) -> List[str]:
    """
    List primary field values from a table, up to max_records (pagination supported).
    """
    if not ENABLE_AIRTABLE:
        return []

    field = PRIMARY_FIELD[table]
    url = airtable_table_url(table)

    out: List[str] = []
    offset = None

    while True:
        params = {"pageSize": 100, "fields[]": field}
        if offset:
            params["offset"] = offset

        resp = airtable_request("GET", url, params=params)
        resp.raise_for_status()
        data = resp.json()

        for rec in data.get("records", []):
            val = (rec.get("fields", {}) or {}).get(field)
            if isinstance(val, str) and val.strip():
                out.append(val.strip())
                if len(out) >= max_records:
                    return sorted(list(set(out)), key=str.lower)

        offset = data.get("offset")
        if not offset:
            break

    return sorted(list(set(out)), key=str.lower)

def link_ids(table: str, values: List[str]) -> List[str]:
    """
    For a linked table, get-or-create each record and return record IDs.
    """
    ids: List[str] = []
    for v in values or []:
        v = (v or "").strip()
        if not v:
            continue
        rid = airtable_get_or_create(table, v)
        if rid:
            ids.append(rid)
    return ids

# --- Archive helper (Wayback "Save Page Now") ---
def archive_url(url: str) -> Optional[str]:
    if not ENABLE_ARCHIVING or not url:
        return None
    try:
        logger.info("Archiving via Wayback Save Page Now: %s", url)
        resp = requests.get(
            "https://web.archive.org/save/" + url,
            timeout=35,
            allow_redirects=True,
            headers={"User-Agent": "OSINT-Saver/1.0"}
        )
        resp.raise_for_status()
        # Often, the final redirected URL is the capture URL
        return resp.url
    except Exception as e:
        logger.warning("Archiving failed for %s: %s", url, e)
        return None

# --- Payload parsing ---
def normalize_list(x: Any) -> List[str]:
    if x is None:
        return []
    if isinstance(x, list):
        return [str(v).strip() for v in x if str(v).strip()]
    # If a comma-separated string sneaks in, accept it
    return [v.strip() for v in str(x).split(",") if v.strip()]

def build_description_with_archive(description: str, archived_url: Optional[str]) -> str:
    description = (description or "").strip()
    if not archived_url:
        return description
    suffix = f'Archived URL: {archived_url}'
    if not description:
        return suffix
    if suffix in description:
        return description
    return f"{description}\n{suffix}"

# --- Main save logic by kind ---
def save_term(payload: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    term = (payload.get("value") or "").strip()
    if not term:
        raise ValueError("Missing value")

    projects = link_ids(TBL_PROJECTS, normalize_list(payload.get("projects")))
    tags = link_ids(TBL_TAGS, normalize_list(payload.get("tags")))
    countries = link_ids(TBL_COUNTRIES, normalize_list(payload.get("countries")))
    languages = link_ids(TBL_LANGUAGES, normalize_list(payload.get("languages")))

    aliases_list = normalize_list(payload.get("aliases"))
    aliases_text = ", ".join(aliases_list) if aliases_list else ""

    fields: Dict[str, Any] = {
        "Term": term,
        "Description": (payload.get("notes") or "").strip(),
        "Aliases": aliases_text,
    }
    if projects:
        fields["Projects"] = projects
    if tags:
        fields["Tags"] = tags
    if countries:
        fields["Countries"] = countries
    if languages:
        fields["Languages"] = languages

    if ENABLE_UPSERT:
        existing_id = airtable_find_by_primary(TBL_TERMS, term)
        if existing_id and existing_id != "disabled":
            record_id = airtable_update(TBL_TERMS, existing_id, fields)
            return record_id, None

    record_id = airtable_create(TBL_TERMS, fields)
    return record_id, None

def save_url(payload: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    # Canonical URL
    url_value = (payload.get("url") or payload.get("value") or "").strip()
    if not url_value:
        raise ValueError("Missing url")

    # Archive first (best-effort)
    archived = archive_url(url_value)

    # Resolve linked records
    projects = link_ids(TBL_PROJECTS, normalize_list(payload.get("projects")))
    tags = link_ids(TBL_TAGS, normalize_list(payload.get("tags")))
    countries = link_ids(TBL_COUNTRIES, normalize_list(payload.get("countries")))
    languages = link_ids(TBL_LANGUAGES, normalize_list(payload.get("languages")))

    # Map frontend "name" → Airtable "Title"
    title = (payload.get("name") or "").strip() or None

    # Description comes from notes + archived URL
    description = build_description_with_archive(
        (payload.get("notes") or "").strip(),
        archived
    )

    fields: Dict[str, Any] = {
        "URL": url_value,          # Primary field
        "Title": title,            # ✅ explicit mapping
        "Description": description
    }

    if projects:
        fields["Projects"] = projects
    if tags:
        fields["Tags"] = tags
    if countries:
        fields["Countries"] = countries
    if languages:
        fields["Languages"] = languages

    # Upsert by URL primary field
    if ENABLE_UPSERT:
        existing_id = airtable_find_by_primary(TBL_URLS, url_value)
        if existing_id and existing_id != "disabled":
            record_id = airtable_update(TBL_URLS, existing_id, fields)
            return record_id, archived

    record_id = airtable_create(TBL_URLS, fields)
    return record_id, archived


def save_profile(payload: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    profile_url = (payload.get("profileUrl") or payload.get("url") or payload.get("value") or "").strip()
    if not profile_url:
        raise ValueError("Missing profileUrl/url")

    platform = (payload.get("platform") or "").strip() or "Generic"
    profile_name = (payload.get("profileHandle") or "").strip() or profile_url

    archived = archive_url(profile_url)

    projects = link_ids(TBL_PROJECTS, normalize_list(payload.get("projects")))
    tags = link_ids(TBL_TAGS, normalize_list(payload.get("tags")))
    countries = link_ids(TBL_COUNTRIES, normalize_list(payload.get("countries")))
    languages = link_ids(TBL_LANGUAGES, normalize_list(payload.get("languages")))

    aliases_list = normalize_list(payload.get("aliases"))
    aliases_text = ", ".join(aliases_list) if aliases_list else ""

    description = build_description_with_archive((payload.get("notes") or "").strip(), archived)

    fields: Dict[str, Any] = {
        "Profile Name": profile_name,
        "Platform": platform,
        "Profile URL": profile_url,
        "Description": description,
        "Aliases": aliases_text,
    }
    if projects:
        fields["Projects"] = projects
    if tags:
        fields["Tags"] = tags
    if countries:
        fields["Countries"] = countries
    if languages:
        fields["Languages"] = languages

    if ENABLE_UPSERT:
        existing_id = airtable_find_by_primary(TBL_PROFILES, profile_name)
        if existing_id and existing_id != "disabled":
            record_id = airtable_update(TBL_PROFILES, existing_id, fields)
            return record_id, archived

    record_id = airtable_create(TBL_PROFILES, fields)
    return record_id, archived

@app.get("/suggestions")
def suggestions():
    """
    Returns Airtable-backed suggestions for typeahead.
    """
    if not ENABLE_AIRTABLE:
        return jsonify({
            "ok": True,
            "projects": [],
            "tags": [],
            "countries": [],
            "languages": [],
            "airtableEnabled": False
        })

    try:
        projects = airtable_list_primary_values(TBL_PROJECTS)
        tags = airtable_list_primary_values(TBL_TAGS)
        countries = airtable_list_primary_values(TBL_COUNTRIES)
        languages = airtable_list_primary_values(TBL_LANGUAGES)

        return jsonify({
            "ok": True,
            "projects": projects,
            "tags": tags,
            "countries": countries,
            "languages": languages,
            "airtableEnabled": True
        })
    except requests.HTTPError as e:
        body = ""
        try:
            body = e.response.text
        except Exception:
            pass
        return jsonify({"ok": False, "error": f"HTTPError: {str(e)}", "details": body}), 502
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.post("/save-item")
def save_item():
    try:
        payload = request.get_json(force=True)
    except Exception:
        return jsonify({"ok": False, "error": "Invalid JSON"}), 400

    if not payload:
        return jsonify({"ok": False, "error": "Empty body"}), 400

    kind = (payload.get("kind") or "").strip().lower()
    if kind not in {"term", "url", "profile"}:
        return jsonify({"ok": False, "error": "Invalid kind"}), 400

    try:
        if kind == "term":
            record_id, archived = save_term(payload)
            table = TBL_TERMS
        elif kind == "url":
            record_id, archived = save_url(payload)
            table = TBL_URLS
        else:
            record_id, archived = save_profile(payload)
            table = TBL_PROFILES

        return jsonify({
            "ok": True,
            "table": table,
            "recordId": record_id,
            "archivedUrl": archived,
            "airtableEnabled": ENABLE_AIRTABLE,
        })
    except requests.HTTPError as e:
        # Airtable errors are often informative in response body
        body = ""
        try:
            body = e.response.text
        except Exception:
            pass
        return jsonify({"ok": False, "error": f"HTTPError: {str(e)}", "details": body}), 502
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=os.getenv("FLASK_DEBUG", "0") == "1")
