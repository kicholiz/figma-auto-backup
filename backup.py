import io
import json
import os
import re
import socket
import time
from datetime import datetime, timedelta, timezone

import requests
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload

# Large Figma downloads / Drive uploads can exceed default socket timeouts on Actions.
# Increased from 300s (5min) to 600s (10min) to handle large files/operations.
socket.setdefaulttimeout(600)

# Environment Variables (with .strip() to remove accidental newlines or spaces from GitHub Secrets)
FIGMA_TOKEN = os.environ.get("FIGMA_TOKEN", "").strip()
FIGMA_TEAM_IDS = [team_id.strip() for team_id in os.environ.get("FIGMA_TEAM_IDS", "").split(",") if team_id.strip()]
BASE_GDRIVE_FOLDER_ID = os.environ.get("GDRIVE_FOLDER_ID", "").strip()

CLIENT_ID = os.environ.get("GDRIVE_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("GDRIVE_CLIENT_SECRET", "").strip()
REFRESH_TOKEN = os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()

# Shared Drives / shared folders need these flags on every files.* call.
# Do NOT set corpora=allDrives — it often returns incomplete results for parent queries.
DRIVE_FLAGS = {
    "supportsAllDrives": True,
}
DRIVE_LIST_FLAGS = {
    **DRIVE_FLAGS,
    "includeItemsFromAllDrives": True,
}

# All backup timing uses GMT+8. The workflow cron is 0 12 * * * UTC (= 20:00 GMT+8).
TZ_GMT8 = timezone(timedelta(hours=8))
RECENT_HOURS = 24

def get_gdrive_service():
    missing = [
        name for name, value in [
            ("GDRIVE_CLIENT_ID", CLIENT_ID),
            ("GDRIVE_CLIENT_SECRET", CLIENT_SECRET),
            ("GDRIVE_REFRESH_TOKEN", REFRESH_TOKEN),
        ]
        if not value
    ]
    if missing:
        raise SystemExit(
            f"Missing required Google Drive secrets: {', '.join(missing)}. "
            "Set them as GitHub Actions secrets (or local env vars)."
        )

    creds = Credentials(
        None,
        refresh_token=REFRESH_TOKEN,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
    )
    return build("drive", "v3", credentials=creds)

def verify_gdrive_folder(service, folder_id):
    """Confirm the configured folder ID is reachable (incl. Shared Drives)."""
    if not folder_id:
        raise SystemExit("Missing required secret: GDRIVE_FOLDER_ID")

    try:
        meta = service.files().get(
            fileId=folder_id,
            fields="id, name, mimeType, driveId, capabilities",
            **DRIVE_FLAGS,
        ).execute()
    except Exception as e:
        raise SystemExit(
            f"Cannot access GDRIVE_FOLDER_ID={folder_id!r}. "
            f"Use the folder ID from the shared folder URL (not your My Drive root). "
            f"OAuth scope should be https://www.googleapis.com/auth/drive. "
            f"API error: {e}"
        )

    if meta.get("mimeType") != "application/vnd.google-apps.folder":
        raise SystemExit(
            f"GDRIVE_FOLDER_ID={folder_id!r} is not a folder (mimeType={meta.get('mimeType')})."
        )

    caps = meta.get("capabilities") or {}
    location = f"Shared Drive ({meta['driveId']})" if meta.get("driveId") else "My Drive / shared-with-me"
    print(f"Google Drive target: '{meta.get('name')}' [{location}]")
    if caps.get("canAddChildren") is False:
        raise SystemExit(
            f"Authenticated account cannot add files to '{meta.get('name')}'. "
            "Ask for Editor (or Content manager) access on that shared folder."
        )
    return meta

def get_or_create_gdrive_folder(service, folder_name, parent_id):
    """Search for an existing folder by name under a parent ID, or create it if missing."""
    query = (
        f"name = '{folder_name}' and mimeType = 'application/vnd.google-apps.folder' "
        f"and '{parent_id}' in parents and trashed = false"
    )
    response = service.files().list(
        q=query,
        spaces="drive",
        fields="files(id, name)",
        **DRIVE_LIST_FLAGS,
    ).execute()
    files = response.get("files", [])

    if files:
        return files[0]["id"]

    folder_metadata = {
        "name": folder_name,
        "mimeType": "application/vnd.google-apps.folder",
        "parents": [parent_id],
    }
    folder = service.files().create(
        body=folder_metadata,
        fields="id",
        **DRIVE_FLAGS,
    ).execute()
    return folder.get("id")

DATE_PREFIX_RE = re.compile(r"^(\d{2}-\d{2}-\d{4})_")
# Normalize legacy API dump suffixes so they still archive against .fig/.jam uploads.
LEGACY_SUFFIX_MAP = (
    (".fig.json", ".fig"),
    (".jam.json", ".jam"),
)

def strip_date_prefix(filename):
    """Remove leading dd-mm-yyyy_ so versions of the same Figma file can be matched."""
    return DATE_PREFIX_RE.sub("", filename, count=1)

def parse_backup_date(filename):
    """Return datetime for a dd-mm-yyyy_ prefix, or None if undated/invalid."""
    match = DATE_PREFIX_RE.match(filename)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%d-%m-%Y")
    except ValueError:
        return None

def logical_backup_name(filename):
    """Canonical name used to match older dated/legacy backups of the same file."""
    name = strip_date_prefix(filename)
    lower = name.lower()
    for legacy, modern in LEGACY_SUFFIX_MAP:
        if lower.endswith(legacy):
            return name[: -len(legacy)] + modern
    return name

def get_subpath_folder_id(service, root_folder_id, path_parts):
    """Traverse or create nested folders matching the given path parts."""
    current_parent_id = root_folder_id
    for part in path_parts:
        if part:
            current_parent_id = get_or_create_gdrive_folder(service, part, current_parent_id)
    return current_parent_id

def list_files_in_folder(service, folder_id):
    """List non-folder files directly inside a Drive folder (paginated)."""
    files = []
    page_token = None
    query = (
        f"'{folder_id}' in parents and trashed = false "
        f"and mimeType != 'application/vnd.google-apps.folder'"
    )
    while True:
        response = service.files().list(
            q=query,
            spaces="drive",
            fields="nextPageToken, files(id, name, parents)",
            pageToken=page_token,
            pageSize=1000,
            **DRIVE_LIST_FLAGS,
        ).execute()
        files.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return files

def list_child_folders(service, folder_id):
    """List immediate child folders under a Drive folder (paginated)."""
    folders = []
    page_token = None
    query = (
        f"'{folder_id}' in parents and trashed = false "
        f"and mimeType = 'application/vnd.google-apps.folder'"
    )
    while True:
        response = service.files().list(
            q=query,
            spaces="drive",
            fields="nextPageToken, files(id, name)",
            pageToken=page_token,
            pageSize=1000,
            **DRIVE_LIST_FLAGS,
        ).execute()
        folders.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return folders

def _is_not_found_error(error):
    return isinstance(error, HttpError) and error.resp.status == 404

def delete_json_files_under(service, folder_id, path_label="", seen_ids=None):
    """Recursively delete leftover *.json files under live folders and _Archive."""
    if seen_ids is None:
        seen_ids = set()

    deleted = 0
    for file in list_files_in_folder(service, folder_id):
        if not file["name"].lower().endswith(".json"):
            continue
        file_id = file["id"]
        if file_id in seen_ids:
            continue
        seen_ids.add(file_id)

        location = f"{path_label}/{file['name']}" if path_label else file["name"]
        print(f"   Deleting JSON leftover: {location}")
        try:
            service.files().delete(fileId=file_id, **DRIVE_FLAGS).execute()
            deleted += 1
        except HttpError as e:
            if _is_not_found_error(e):
                print(f"   Already gone (skipping): {location}")
                continue
            raise

    for child in list_child_folders(service, folder_id):
        child_path = f"{path_label}/{child['name']}" if path_label else child["name"]
        deleted += delete_json_files_under(service, child["id"], child_path, seen_ids)
    return deleted

def move_file_out_of_live(service, file_id, file_name, live_folder_id, archive_folder_id):
    """
    Ensure a file is no longer in the live folder and exists under _Archive.
    Handles prior 'copy' bugs where the same file had both parents.
    """
    try:
        meta = service.files().get(
            fileId=file_id,
            fields="id, name, parents",
            **DRIVE_FLAGS,
        ).execute()
    except HttpError as e:
        if _is_not_found_error(e):
            print(f"   Already gone (skipping move): {file_name}")
            return
        raise

    parents = set(meta.get("parents") or [])

    if live_folder_id not in parents:
        print(f"   Already out of live folder: {file_name}")
        return

    try:
        if archive_folder_id in parents:
            # Already linked into archive — only unlink live (avoids duplicate listing).
            print(f"   Removing live duplicate link: {file_name}")
            updated = service.files().update(
                fileId=file_id,
                removeParents=live_folder_id,
                fields="id, parents",
                **DRIVE_FLAGS,
            ).execute()
        else:
            print(f"   Moving to _Archive: {file_name}")
            updated = service.files().update(
                fileId=file_id,
                addParents=archive_folder_id,
                removeParents=live_folder_id,
                fields="id, parents",
                **DRIVE_FLAGS,
            ).execute()
    except HttpError as e:
        if _is_not_found_error(e):
            print(f"   Already gone during move (skipping): {file_name}")
            return
        raise

    if live_folder_id in (updated.get("parents") or []):
        raise RuntimeError(
            f"Failed to remove '{file_name}' from the live folder "
            f"(still has parent {live_folder_id})"
        )

def cleanup_live_folder(service, live_folder_id, archive_root_id, path_parts, keep_names=None):
    """
    Live folder policy:
    - Files without dd-mm-yyyy_ prefix → move to _Archive
    - Older dated versions of the same logical file → move to _Archive
    - Keep only the newest dated file per logical name (plus any keep_names from this run)
    Never leave the same file linked in both live and _Archive.
    """
    keep_names = set(keep_names or [])
    folder_files = list_files_in_folder(service, live_folder_id)
    if not folder_files:
        return

    groups = {}
    for f in folder_files:
        groups.setdefault(logical_backup_name(f["name"]), []).append(f)

    archive_folder_id = None
    for logical_name, versions in groups.items():
        dated = []
        undated = []
        for f in versions:
            backup_date = parse_backup_date(f["name"])
            if backup_date is None:
                undated.append(f)
            else:
                dated.append((backup_date, f))

        keep_ids = {f["id"] for f in versions if f["name"] in keep_names}
        if not keep_ids and dated:
            dated.sort(key=lambda item: item[0], reverse=True)
            keep_ids.add(dated[0][1]["id"])

        to_archive = [f for f in undated if f["id"] not in keep_ids]
        to_archive.extend(f for _, f in dated if f["id"] not in keep_ids)
        if not to_archive:
            continue

        if archive_folder_id is None:
            archive_folder_id = get_subpath_folder_id(service, archive_root_id, path_parts)

        for old_file in to_archive:
            reason = "undated" if parse_backup_date(old_file["name"]) is None else "older version"
            print(f"   Cleanup ({reason}): {old_file['name']}")
            move_file_out_of_live(
                service,
                old_file["id"],
                old_file["name"],
                live_folder_id,
                archive_folder_id,
            )

def handle_existing_file_archiving(service, target_folder_id, filename, archive_root_id, path_parts):
    """Before upload: clear undated + older dated matches for this file from the live folder."""
    logical_name = logical_backup_name(filename)
    folder_files = list_files_in_folder(service, target_folder_id)
    older_files = [
        f for f in folder_files
        if logical_backup_name(f["name"]) == logical_name
    ]

    print(
        f"   Archive check for '{logical_name}': "
        f"{len(folder_files)} file(s) in folder, {len(older_files)} to replace"
    )
    if not older_files:
        return

    archive_folder_id = get_subpath_folder_id(service, archive_root_id, path_parts)
    for old_file in older_files:
        move_file_out_of_live(
            service,
            old_file["id"],
            old_file["name"],
            target_folder_id,
            archive_folder_id,
        )

NETWORK_RETRY_ERRORS = (
    TimeoutError,
    socket.timeout,
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
)

def _retry_delay(attempt):
    return min(2 ** attempt, 30)

def upload_to_gdrive(service, filename, content, target_folder_id, archive_root_id, path_parts):
    """Archive older/undated versions, then upload the new dated backup file."""
    if filename.lower().endswith(".json"):
        raise RuntimeError(f"Refusing to upload JSON backup filename: {filename}")

    handle_existing_file_archiving(service, target_folder_id, filename, archive_root_id, path_parts)

    file_metadata = {
        "name": filename,
        "parents": [target_folder_id],
    }

    last_error = None
    for attempt in range(5):
        try:
            # Resumable upload is more reliable for large backups on GitHub Actions.
            media = MediaIoBaseUpload(
                io.BytesIO(content),
                mimetype="application/octet-stream",
                resumable=True,
                chunksize=1024 * 1024,
            )
            request = service.files().create(
                body=file_metadata,
                media_body=media,
                fields="id",
                **DRIVE_FLAGS,
            )
            response = None
            while response is None:
                _, response = request.next_chunk()
            print(f"   Successfully uploaded: {filename}")
            return
        except NETWORK_RETRY_ERRORS as e:
            last_error = e
        except HttpError as e:
            if e.resp.status not in (429, 500, 502, 503, 504):
                raise
            last_error = e
        print(
            f"   Upload retry {attempt + 1}/5 for {filename} "
            f"after {type(last_error).__name__}..."
        )
        # Retry delay: exponential backoff starting from 2s, max 30s
        time.sleep(_retry_delay(attempt))

    raise last_error

def _figma_response_detail(response):
    return response.text.strip() or response.reason

def _is_request_too_large(response):
    if response.status_code != 400:
        return False
    return "too large" in response.text.lower()

def figma_request(url, params=None):
    """GET a Figma API URL with timeout + 429/network retries."""
    headers = {"X-Figma-Token": FIGMA_TOKEN}
    # (connect timeout, read timeout) — large files need a long read window.
    # Increased from 300s (5min) to 600s (10min) to handle large file downloads.
    timeout = (30, 600)
    last_error = None

    for attempt in range(5):
        try:
            response = requests.get(url, headers=headers, params=params, timeout=timeout)
            if response.status_code != 429:
                return response
            retry_after = int(response.headers.get("Retry-After", "10"))
            time.sleep(min(retry_after, 60) + attempt)
            continue
        except NETWORK_RETRY_ERRORS as e:
            last_error = e
            print(
                f"   Figma request retry {attempt + 1}/5 "
                f"after {type(e).__name__}..."
            )
            time.sleep(_retry_delay(attempt))

    if last_error:
        raise last_error
    raise RuntimeError(f"Figma request failed after retries: {url}")

def figma_get(url, params=None):
    """GET a Figma API URL; raise with response body on HTTP errors."""
    response = figma_request(url, params=params)
    if not response.ok:
        raise requests.HTTPError(
            f"{response.status_code} Client Error: {_figma_response_detail(response)} for url: {url}",
            response=response,
        )
    return response.json()

def get_team_folders(team_id):
    # v1 /projects requires deprecated projects:read; new PATs use folders:read + v2
    return figma_get(f"https://api.figma.com/v2/teams/{team_id}/folders").get("folders", [])

def get_folder_subfolders(folder_id):
    return figma_get(f"https://api.figma.com/v2/folders/{folder_id}/folders").get("folders", [])

def get_folder_files(folder_id):
    return figma_get(
        f"https://api.figma.com/v2/folders/{folder_id}/files",
        params={"branch_data": "true"},
    ).get("files", [])

def now_gmt8():
    return datetime.now(TZ_GMT8)

def recent_modified_cutoff(now=None):
    """Files modified at/after this instant (now GMT+8 minus 24 hours) are backed up."""
    now = now or now_gmt8()
    return now - timedelta(hours=RECENT_HOURS)

def is_recently_modified(item, cutoff=None):
    """True if Figma last_modified is within the last 24 hours (GMT+8 clock)."""
    last_modified = item.get("last_modified")
    if not last_modified:
        return False
    try:
        modified_at = datetime.fromisoformat(last_modified.replace("Z", "+00:00"))
    except ValueError:
        return False
    if modified_at.tzinfo is None:
        modified_at = modified_at.replace(tzinfo=timezone.utc)
    return modified_at >= (cutoff or recent_modified_cutoff())

def iter_folder_file_entries(files, cutoff=None):
    """Yield recently modified main files and branches (file_key, name, branch_name)."""
    cutoff = cutoff or recent_modified_cutoff()
    for file in files:
        name = file["name"]
        key = file.get("key") or file.get("id")
        if key and is_recently_modified(file, cutoff=cutoff):
            yield key, name, None
        for branch in file.get("branches") or []:
            branch_key = branch.get("key")
            if branch_key and is_recently_modified(branch, cutoff=cutoff):
                yield branch_key, name, branch.get("name") or "unnamed"

# Only Design / FigJam have reliable REST content export; skip everything else.
SUPPORTED_EXTENSIONS = {
    "figma": "fig",
    "figjam": "jam",
}

def backup_filename(name, editor_type, branch_name=None):
    safe_name = name.replace("/", "_")
    if branch_name:
        safe_name = f"{safe_name} (branch {branch_name.replace('/', '_')})"
    date_stamp = now_gmt8().strftime("%d-%m-%Y")
    return f"{date_stamp}_{safe_name}.{SUPPORTED_EXTENSIONS[editor_type]}"

def _merge_node_maps(target, source):
    if source:
        target.update(source)

def _fetch_node_payload(file_key, node_id, depth=None):
    """Fetch one node via /nodes. Returns (payload_or_none, too_large)."""
    params = {"ids": node_id}
    if depth is not None:
        params["depth"] = depth
    response = figma_request(f"https://api.figma.com/v1/files/{file_key}/nodes", params=params)
    if response.ok:
        nodes = response.json().get("nodes") or {}
        payload = nodes.get(node_id)
        if payload is None:
            raise RuntimeError(f"Node {node_id} missing from /nodes response")
        return payload, False
    if _is_request_too_large(response):
        return None, True
    raise requests.HTTPError(
        f"{response.status_code} Client Error: {_figma_response_detail(response)} "
        f"for url: {response.url}",
        response=response,
    )

def _expand_node(file_key, node_id):
    """Return full /nodes payload; if too large, fetch depth=1 and recurse children."""
    payload, too_large = _fetch_node_payload(file_key, node_id)
    if not too_large:
        return payload

    shallow, shallow_too_large = _fetch_node_payload(file_key, node_id, depth=1)
    if shallow_too_large:
        raise RuntimeError(f"Node {node_id} is too large even at depth=1")

    document = shallow.get("document") or {}
    expanded_children = []
    for child in document.get("children") or []:
        child_id = child.get("id")
        if not child_id:
            expanded_children.append(child)
            continue
        print(f"      Chunking node {child.get('name', child_id)}...")
        child_payload = _expand_node(file_key, child_id)
        expanded_children.append(child_payload.get("document") or child)
        _merge_node_maps(shallow.setdefault("components", {}), child_payload.get("components"))
        _merge_node_maps(shallow.setdefault("componentSets", {}), child_payload.get("componentSets"))
        _merge_node_maps(shallow.setdefault("styles", {}), child_payload.get("styles"))

    document["children"] = expanded_children
    shallow["document"] = document
    return shallow

def download_figma_file_chunked(file_key):
    """Rebuild a large file JSON by fetching pages/nodes in chunks."""
    print("   File too large for a single request; downloading in chunks...")
    shallow = figma_get(f"https://api.figma.com/v1/files/{file_key}", params={"depth": 1})
    document = shallow.get("document") or {}
    components = dict(shallow.get("components") or {})
    component_sets = dict(shallow.get("componentSets") or {})
    styles = dict(shallow.get("styles") or {})
    expanded_pages = []

    for page in document.get("children") or []:
        page_id = page.get("id")
        print(f"   Fetching page: {page.get('name', page_id)}...")
        page_payload = _expand_node(file_key, page_id)
        expanded_pages.append(page_payload.get("document") or page)
        _merge_node_maps(components, page_payload.get("components"))
        _merge_node_maps(component_sets, page_payload.get("componentSets"))
        _merge_node_maps(styles, page_payload.get("styles"))

    document["children"] = expanded_pages
    shallow["document"] = document
    shallow["components"] = components
    shallow["componentSets"] = component_sets
    shallow["styles"] = styles
    return json.dumps(shallow).encode("utf-8")

def download_figma_file(file_key):
    """Download file JSON; chunk when Figma rejects an oversized single response."""
    url = f"https://api.figma.com/v1/files/{file_key}"
    response = figma_request(url)
    if response.ok:
        return response.content
    if _is_request_too_large(response):
        return download_figma_file_chunked(file_key)
    raise requests.HTTPError(
        f"{response.status_code} Client Error: {_figma_response_detail(response)} for url: {url}",
        response=response,
    )

def backup_figma_file(service, file_key, display_name, gdrive_folder_id, archive_root_id, path_parts, branch_name=None):
    """Download Design/FigJam content and upload to Drive. Skip unsupported types.

    Returns the uploaded filename, or None if skipped.
    """
    label = display_name if not branch_name else f"{display_name} (branch {branch_name})"
    print(f"   Downloading file: {label}...")

    try:
        file_content = download_figma_file(file_key)

        try:
            editor_type = (json.loads(file_content.decode("utf-8")).get("editorType") or "").lower()
        except (UnicodeDecodeError, json.JSONDecodeError):
            editor_type = ""

        if editor_type not in SUPPORTED_EXTENSIONS:
            print(f"   Skipping {label}: unsupported type {editor_type or 'unknown'}")
            return None

        filename = backup_filename(display_name, editor_type, branch_name)
        print(f"   Backing up as {filename} -> {'/'.join(path_parts)}...")
        upload_to_gdrive(
            service=service,
            filename=filename,
            content=file_content,
            target_folder_id=gdrive_folder_id,
            archive_root_id=archive_root_id,
            path_parts=path_parts,
        )
        return filename
    except NETWORK_RETRY_ERRORS as e:
        print(f"   Skipping {label}: network timeout/error after retries ({e})")
        return None
    except Exception as e:
        print(f"   Skipping {label}: {e}")
        return None

def backup_folder(service, folder, parent_gdrive_id, archive_root_id, path_parts, cutoff):
    """Backup recently modified files in a Figma folder (and nested subfolders) to Drive."""
    folder_id = folder["id"]
    folder_name = folder["name"].replace("/", "_")
    current_path = path_parts + [folder_name]
    print(f"-> Processing Folder: {'/'.join(current_path)}")

    gdrive_folder_id = get_or_create_gdrive_folder(service, folder_name, parent_gdrive_id)

    try:
        files = get_folder_files(folder_id)
    except Exception as e:
        print(f"   Error fetching files for folder {folder_name}: {e}")
        files = []

    uploaded_names = []
    for file_key, name, branch_name in iter_folder_file_entries(files, cutoff=cutoff):
        try:
            uploaded = backup_figma_file(
                service=service,
                file_key=file_key,
                display_name=name,
                gdrive_folder_id=gdrive_folder_id,
                archive_root_id=archive_root_id,
                path_parts=current_path,
                branch_name=branch_name,
            )
            if uploaded:
                uploaded_names.append(uploaded)
        except Exception as e:
            label = name if not branch_name else f"{name} (branch {branch_name})"
            print(f"   Failed to back up {label}: {e}")

    # Always clean undated + older dated leftovers, even when nothing new was uploaded.
    cleanup_live_folder(
        service,
        gdrive_folder_id,
        archive_root_id,
        current_path,
        keep_names=uploaded_names,
    )

    try:
        subfolders = get_folder_subfolders(folder_id)
    except Exception as e:
        print(f"   Error fetching subfolders for {folder_name}: {e}")
        return

    for subfolder in subfolders:
        backup_folder(service, subfolder, gdrive_folder_id, archive_root_id, current_path, cutoff)

def main():
    if not FIGMA_TOKEN:
        raise SystemExit("Missing required secret: FIGMA_TOKEN")
    if not FIGMA_TEAM_IDS:
        raise SystemExit("Missing required secret: FIGMA_TEAM_IDS")

    now = now_gmt8()
    cutoff = recent_modified_cutoff(now)
    print(
        f"Backup time (GMT+8): {now.strftime('%d-%m-%Y %H:%M:%S')} | "
        f"including files modified since {cutoff.strftime('%d-%m-%Y %H:%M:%S')} GMT+8"
    )

    service = get_gdrive_service()
    target_meta = verify_gdrive_folder(service, BASE_GDRIVE_FOLDER_ID)

    # If GDRIVE_FOLDER_ID already points at "Figma Auto Backup", use it directly.
    if target_meta.get("name") == "Figma Auto Backup":
        backup_root_id = BASE_GDRIVE_FOLDER_ID
    else:
        backup_root_id = get_or_create_gdrive_folder(service, "Figma Auto Backup", BASE_GDRIVE_FOLDER_ID)
    archive_root_id = get_or_create_gdrive_folder(service, "_Archive", backup_root_id)

    print("Removing leftover .json files under live folders and _Archive...")
    json_deleted = delete_json_files_under(service, backup_root_id)
    print(f"Deleted {json_deleted} .json file(s).")

    for team_id in FIGMA_TEAM_IDS:
        print(f"Scanning Team ID: {team_id}...")
        try:
            folders = get_team_folders(team_id)
        except Exception as e:
            print(f"Error fetching folders for team {team_id}: {e}")
            continue

        for folder in folders:
            backup_folder(service, folder, backup_root_id, archive_root_id, [], cutoff)

if __name__ == "__main__":
    main()